"""Agent calls side by side (budget.py Pool / SharedGate / Run, cli._lane, multi._side_by_side, verdicts.Store): steps and
engines that do not need each other's answers run at once under one gate and one budget. The budget is never exceeded, a
call waits for budget other calls hold instead of being refused, no stored answer is lost, a failing engine keeps the
other's answers, and the files do not depend on which call finished first. A fake agent throughout."""

import json
import multiprocessing as mp
import threading
import time

import pytest
import typer
from typer.testing import CliRunner

from codecop import budget, cli, multi, verdicts
from codecop.agent import AgentError, AgentResult

from test_budget import _patch, _repo
from test_rank_batches import FakeRunner
from test_scan_crashes import _Console, _inventory


def settings(**kw):
    return {**budget.agent_settings(None), **kw}


class Slow:
    """Takes `wait` seconds, costs `cost`, and counts how many calls run at once (`counter`: shared between processes)."""
    name = "fake"

    def __init__(self, cost=0.5, wait=0.3, counter=None):
        self.cost, self.wait = cost, wait
        self.counter = counter if counter is not None else {"now": 0, "peak": 0}
        self.lock = threading.Lock()
        self.caps = []

    def billing_mode(self):
        return "plan"

    def _bump(self, d):
        if isinstance(self.counter, dict):
            with self.lock:
                self.counter["now"] += d
                self.counter["peak"] = max(self.counter["peak"], self.counter["now"])
        else:
            now, peak = self.counter
            with now.get_lock():
                now.value += d
                peak.value = max(peak.value, now.value)

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        self.caps.append(max_budget_usd)
        self._bump(1)
        try:
            time.sleep(self.wait)
        finally:
            self._bump(-1)
        if max_budget_usd is not None and max_budget_usd < self.cost:
            raise AgentError("claude run failed (error_max_budget_usd): budget")
        return AgentResult(output={}, model="fake-1", cost_usd=self.cost, duration_s=self.wait)


def _call(run, runner, step, out, errors):
    run.tell(step, 1)
    try:
        run.wrap(runner).run("p", {}, ".")
        out.append(step)
    except AgentError as e:
        errors.append(str(e))


def test_a_call_waits_for_budget_held_beside_it_instead_of_being_refused(tmp_path):
    # $2: the first call holds it all (alone, max_call_usd 5); before calls ran beside each other the second was refused
    run = budget.Run(tmp_path, 2.0, settings=settings(concurrency=4, min_call_usd=0.5, max_call_usd=5.0))
    slow = Slow(cost=0.6, wait=0.3)
    done, errors = [], []
    first = threading.Thread(target=_call, args=(run, slow, "profile", done, errors))
    first.start()
    time.sleep(0.1)
    _call(run, slow, "kind_regex", done, errors)
    first.join()
    assert not errors and done == ["profile", "kind_regex"] and not run.stopped_by_budget
    assert run.spent == pytest.approx(1.2) and run.spent <= 2.0
    # the budget is still a hard stop: what spending leaves (not what is held) decides
    _call(run, slow, "kind_heat", done, errors)        # 0.8 left: runs
    _call(run, slow, "kind_heat", done, errors)        # 0.2 left: budget reached
    assert len(errors) == 1 and "budget reached" in errors[0] and run.stopped_by_budget and run.spent <= 2.0
    # a step with no cap of its own waits for its low estimate (40 tables), not only the floor: it never starts short
    run = budget.Run(tmp_path / "b", 1.6, settings=settings(concurrency=4, min_call_usd=0.5, max_call_usd=5.0))
    done, errors = [], []
    beside = threading.Thread(target=_call, args=(run, Slow(cost=0.3, wait=0.3), "loops", done, errors))
    beside.start()
    time.sleep(0.1)
    sizes = run.wrap(Slow(cost=1.0, wait=0.05))
    sizes.tell("profile", 40)
    try:
        sizes.run("p", {}, ".")
    except AgentError as e:
        errors.append(str(e))
    beside.join()
    assert not errors and run.spent == pytest.approx(1.3)


def _engine(pool, counter, steps, out_dir, cost):
    run = budget.Run(out_dir, 3.0, settings=settings(concurrency=2, min_call_usd=0.4, max_call_usd=1.0), pool=pool)
    slow = Slow(cost=cost, wait=0.25, counter=counter)
    done, errors = [], []
    threads = [threading.Thread(target=_call, args=(run, slow, s, done, errors)) for s in steps]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (out_dir / "result.json").write_text(json.dumps({"done": len(done), "errors": errors, "spent": run.spent}))


def test_engines_side_by_side_share_one_gate_and_one_budget_across_processes(tmp_path):
    ctx = mp.get_context("fork")
    pool = budget.Pool(3.0, 2, ctx=ctx)
    counter = (ctx.Value("i", 0), ctx.Value("i", 0))
    dirs = [tmp_path / "a", tmp_path / "b"]
    for d in dirs:
        d.mkdir()
    procs = [ctx.Process(target=_engine, args=(pool, counter, ["profile", "kind_regex", "areas", "kind_heat"], d, 0.45)) for d in dirs]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    got = [json.loads((d / "result.json").read_text()) for d in dirs]
    assert counter[1].value == 2, "two calls at a time across both engines: the one gate"
    assert pool.spent == pytest.approx(sum(g["spent"] for g in got)) and pool.spent <= 3.0 + 1e-9, "one budget for both"
    assert sum(g["done"] for g in got) == 6 and sum(len(g["errors"]) for g in got) == 2
    assert all("budget reached" in e for g in got for e in g["errors"]) and pool.reserved == pytest.approx(0.0)
    # every engine's ledger has its own calls, refusals included
    calls = [c for d in dirs for c in json.loads((d / budget.LEDGER_FILE).read_text())["runs"][-1]["calls"]]
    assert sum(1 for c in calls if c["status"] == "done") == 6 and sum(1 for c in calls if c.get("reason") == "budget") == 2


def test_engines_side_by_side_plan_against_the_scans_one_budget():
    # --budget is the scan's total: the second engine plans with what the first engine's plan left, not the whole budget
    pool = budget.Pool(10.0, 2, ctx=mp.get_context("fork"))
    assert pool.plan_share() == pytest.approx(10.0)
    pool.commit(6.0)
    assert pool.plan_share() == pytest.approx(4.0)
    pool.add(spent=7.5)             # spent more than planned: what was spent counts
    assert pool.plan_share() == pytest.approx(2.5)
    pool.commit(5.0)                # plans add up past the budget: nothing is left to plan with, never a negative share
    assert pool.plan_share() == 0.0
    assert budget.Pool(None, 2, ctx=mp.get_context("fork")).plan_share() is None
    s = {"billing": "api_key", "spent_usd": 1.0, "budget_usd": 4.0, "scan_budget_usd": 10.0, "scan_spent_usd": 7.5, "judged_items": 1,
         "verified_fixes": 0, "not_asked": {"items": 0, "est_low_usd": 0.0, "est_high_usd": 0.0}}
    assert "of the scan's $10.00" in budget.after_lines(s)[0]


def _fake_engine(**kw):
    sub = kw["out"]
    if kw["engine"] == "postgres":
        time.sleep(0.4)                  # finishes last: the index is still in the engines' order
        raise RuntimeError("postgres broke")
    (sub / "rank.json").write_text(json.dumps({"engine_version": "25.8", "candidates": [{"finding": "Q-001"}]}))
    (sub / "kw.json").write_text(json.dumps({k: kw[k] for k in ("engine", "resume", "scan_id", "over_choice")}))


def test_engines_side_by_side_keep_their_order_and_one_failing_keeps_the_others(tmp_path, monkeypatch):
    out = tmp_path / "out"
    _inventory(out)
    monkeypatch.setattr(multi, "pick", lambda spec, inv, include=None, settings=None: (["postgres", "clickhouse"], {"postgres": 1, "clickhouse": 2}))
    pool = budget.Pool(5.0, 6)
    pool.chose("budget")
    with pytest.raises(typer.Exit) as ex:
        multi.scan_engines(_fake_engine, lambda **kw: None, path=tmp_path, out=out, out_dir=out, engine="auto", engine_version=None,
                           include=[], resume=True, offline=False, console=_Console(), options={"over_choice": None}, pool=pool)
    assert ex.value.exit_code == multi.INCOMPLETE
    index = json.loads((out / "engines.json").read_text())
    assert [(e["engine"], e["status"]) for e in index["engines"]] == [("postgres", "failed"), ("clickhouse", "ok")]
    kw = json.loads((out / "clickhouse" / "kw.json").read_text())
    # every engine starts at once (no question can be asked here); a later engine reads the first one's answer from the
    # pool where it plans (cli: POOL.planned / POOL.choice), not from its arguments
    assert kw["resume"] is True and kw["scan_id"] == index["scan_id"] and kw["over_choice"] is None
    assert "postgres broke" in (out / "postgres" / "errors.log").read_text()
    assert json.loads((out / "timings.json").read_text())["side_by_side"] is True


def _scan(tmp_path, name, beside, monkeypatch):
    base = tmp_path / name
    base.mkdir()
    out, inv = _repo(base)
    runner, calls = FakeRunner(cost=0.3), []
    _patch(monkeypatch, out, inv, runner, calls)
    cfg = base / "side.toml"
    cfg.write_text(f"[scan]\nsteps_side_by_side = {'true' if beside else 'false'}\n")
    got = CliRunner().invoke(cli.app, ["scan", str(base), "--out", str(out), "--no-upload", "--engine", "clickhouse"],
                             env={"COLUMNS": "200", "CODECOP_CONFIG": str(cfg)})
    assert got.exit_code == 0, got.output
    rank_data = json.loads((out / "rank.json").read_text())
    return calls, sorted((c["finding"], c["baseline_sql"]) for c in rank_data["candidates"]), \
        sorted(json.loads((out / verdicts.FILE).read_text())["verdicts"]), len(runner.prompts)


