"""One run, one budget (budget.py, verdicts.py): the queue's order, the ledger and its stop, the per-statement verdicts
(hits, misses, invalidation, migration of per-batch stores), the single question, `--no-agent`, `--plan`, and output a
plain CI log can read. A fake agent throughout: no agent CLI, no network, no sandbox."""

import json
import pytest
from typer.testing import CliRunner
from codecop import budget, cli, rank, verdicts
from codecop.agent import AgentError, AgentResult
from test_rank_batches import FakeRunner, inventory, site


def settings(**kw):
    return {**budget.agent_settings(None), **kw}


def test_queue_is_in_value_order_and_the_budget_fits_the_most_valuable_first():
    est = budget.Estimator(settings())
    items = [budget.item("statement", "cold", score=9.0),                       # app code, no entry point found
             budget.item("statement", "path", path=True, score=1.0),            # on a request path: before any other app code
             budget.item("statement", "heavy", share=0.4),                      # measured: before everything unmeasured
             budget.item("statement", "light", share=0.01),
             budget.item("table_profile", "profile", units=2, group="profile"),  # the proof needs it: first
             budget.item("loop", "m1", path=True, group="loops"), budget.item("loop", "m2", path=True, group="loops")]
    p = budget.plan(items, None, est, concurrency=6, items_per_call=budget.ITEMS_PER_CALL)
    assert [i["ref"] for i in p["queue"]] == ["profile", "heavy", "light", "path", "m1", "m2", "cold"]
    assert not p["over_budget"] and p["fit_items"] == 7
    assert (p["est_low_usd"], p["est_high_usd"]) == (0.28, 0.89)       # 6 items x 0.03..0.06 + 2 tables x 0.05..0.25; the loop call at least 0.15

    # a budget below the estimate: the most valuable first; the loops are one call, they fit as a whole or not at all
    tight = budget.plan(items, 0.4, est, concurrency=6, items_per_call=budget.ITEMS_PER_CALL)
    assert tight["over_budget"] and [i["ref"] for i in tight["queue"] if i["fits"]] == ["profile", "heavy", "light"]
    assert [k["kind"] for k in tight["by_kind"]] == ["statement", "loop", "table_profile"]
    left = budget.not_asked([i for i in tight["queue"] if not i["fits"]])
    assert left["items"] == 4 and left["by_kind"]["loop"]["next_step"] == "ask_agent_for_loop_variant"
    assert left["on_request_paths"]["items"] == 3 and left["share_of_reads"] == 0


class Paid:
    name = "fake"

    def __init__(self, cost=0.4):
        self.cost, self.calls = cost, []

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        self.calls.append((max_budget_usd, timeout_s))
        return AgentResult(output={}, model="fake-1", cost_usd=self.cost, duration_s=1.5)


def test_every_call_is_in_one_ledger_and_the_budget_stops_cleanly(tmp_path):
    seen = []
    run = budget.Run(tmp_path, 1.0, settings=settings(min_call_usd=0.25, call_timeout_s=99), billing="plan",
                     on_call=lambda call, r: seen.append((call["step"], call["status"], round(r.spent, 2))))
    inner = Paid()
    wrapped = run.wrap(inner)
    run.tell("rank", 40, (1.2, 2.4))
    wrapped.run("p", {}, tmp_path)
    wrapped.tell("observed", 20)
    wrapped.run("p", {}, tmp_path)
    assert inner.calls == [(1.0, 99), (pytest.approx(0.6), 99)], "a call is capped at what is left; the timeout is the setting"
    with pytest.raises(AgentError, match="budget reached"):
        wrapped.run("p", {}, tmp_path)          # 0.2 left, a call needs 0.25: not started
    assert len(inner.calls) == 2 and run.stopped_by_budget and seen == [("rank", "done", 0.4), ("observed", "done", 0.8)]
    ledger = json.loads((tmp_path / budget.LEDGER_FILE).read_text())
    calls = ledger["runs"][-1]["calls"]
    assert [(c["step"], c["items"], c["status"]) for c in calls] == [("rank", 40, "done"), ("observed", 20, "done"), ("observed", 20, "not_started")]
    assert calls[0]["estimate_high_usd"] == 2.4 and calls[0]["cost_usd"] == 0.4 and calls[0]["duration_s"] == 1.5
    # the second call's estimate already learned from the first: $0.01 a query, 20 queries, 0.8x to 1.5x
    assert (calls[1]["estimate_low_usd"], calls[1]["estimate_high_usd"]) == (0.16, 0.3)
    # the next run learns the repository's own cost per item from the ledger
    again = budget.Run(tmp_path, None, settings=settings())
    lo, hi, basis = again.estimator.per_item("rank")
    assert basis == "learned" and lo == pytest.approx(0.4 / 40 * 0.8) and hi == pytest.approx(0.4 / 40 * 1.5)
    assert budget.ledger_total(again.ledger) == pytest.approx(0.8)


def test_rank_stops_at_the_budget_and_lists_what_it_did_not_ask(tmp_path):
    inv = inventory([site(n) for n in range(12)])
    plan = rank.plan(inv, "clickhouse", depth="app", batch_size=4)
    run = budget.Run(tmp_path, 2.2, settings=settings(min_call_usd=0.5), billing="plan")
    runner = run.wrap(FakeRunner(cost=1.0))
    result = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1,
                           max_budget_usd=run.left(), tell=runner.tell)
    done = [b for b in result["batches"] if b["status"] == "done"]
    assert len(done) == 2 and run.spent == 2.0 and {b["reason"] for b in result["batches"] if b["status"] != "done"} == {"budget"}
    # the next run continues from the stored answers: only the batch that was not asked is asked
    again = FakeRunner()
    rank.run_plan(inv, tmp_path, again, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    assert len(again.prompts) == 1


def test_an_old_batch_store_is_migrated_per_statement_and_kept(tmp_path):
    inv = inventory([site(n) for n in range(4)])
    plan = rank.plan(inv, "clickhouse", depth="app", batch_size=4)
    store_dir = tmp_path / "rank_batches"
    store_dir.mkdir()
    old = {"schema_version": 1, "key": "abc", "status": "done", "ids": ["s000", "s001", "s002", "s003"],
           "sql_hashes": {"s000": "h000", "s001": "h001", "s002": "h002", "s003": "h003"}, "labels": {"s000": "Q-007"},
           "finished_at": "2026-11-20T10:00:00+00:00", "engine_version": "25.8", "question": {"engine": "clickhouse", "top": 10, "flavor": ""},
           "agent": {"cost_usd": 1.0}, "output": {
               "candidates": [{"id": "s000", "title": "slow", "severity": "high", "confidence": "high", "causes": [], "assumptions": [],
                               "baseline_sql": "SELECT a FROM t0", "params": [], "tables": ["t0"], "variants": []}],
               "table_definitions": [{"name": "t0", "create_sql": "CREATE TABLE t0 (a Int8) ENGINE = MergeTree ORDER BY a", "inferred": False, "basis": ""}],
               "rejected": [{"id": "s001", "code": "small_table", "detail": "tiny"}, {"id": "s002", "code": "one_off", "detail": "script"}]}}
    (store_dir / "batch-abc.json").write_text(json.dumps(old))
    runner = FakeRunner()
    got = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    asked = [line[4:] for p in runner.prompts for line in p.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")]
    assert asked == ["s003"], "the batch said nothing about s003 (it was capped at --top): only that one is asked"
    assert {c["id"]: c["finding"] for c in got["candidates"]}["s000"] == "Q-007", "the old label stays"
    assert {r["id"]: r["code"] for r in got["rejected"]}["s001"] == "small_table"
    assert any(d["name"] == "t0" for d in got["table_definitions"])
    assert (store_dir / "batch-abc.json").exists()
    migrated = [v for v in json.loads((tmp_path / verdicts.FILE).read_text())["verdicts"].values() if v.get("migrated_from") == "abc"]
    assert len(migrated) == 3


def test_the_only_question_is_asked_over_the_budget_on_a_terminal():
    p = {"over_budget": True, "est_low_usd": 190.0, "est_high_usd": 380.0, "budget_usd": 50.0, "fit_items": 830, "items": 6200}
    lines = []
    for answer, choice in (("", "budget"), ("a", "all"), ("n", "none"), ("x", "budget")):
        assert budget.over_budget_choice(p, "plan", ask=True, read=lambda _: answer, write=lines.append) == choice
    assert any("[Enter] spend $50.00 in value order: about 830 of 6,200 items" in x for x in lines) and any("usage $190.00–380.00" in x for x in lines)
    asked = []
    assert budget.over_budget_choice(p, "plan", ask=False, read=lambda _: asked.append(1) or "n") == "budget", "CI, --yes: never asked"
    assert budget.over_budget_choice({**p, "over_budget": False}, "plan", ask=True, read=lambda _: asked.append(1) or "n") == "budget"
    assert asked == []


def test_budget_settings_and_the_budget_flag():
    s = budget.agent_settings({"budget_usd": 20, "items_per_call": {"rank": 10}, "concurrency": 2})
    # a registered kind of finding (kinds/) adds its own step, `kind_<name>`, beside the built-in ones
    builtin = {k: v for k, v in s["items_per_call"].items() if not k.startswith("kind_")}
    assert s["budget_usd"] == 20.0 and builtin == {"rank": 10, "observed": 20, "scenario": 20, "assemble": 6, "loops": 12, "groups": 8} \
        and s["concurrency"] == 2
    assert budget.agent_settings(None)["budget_usd"] == 50.0 and budget.agent_settings(None)["pr_budget_usd"] == 5.0
    assert budget.agent_settings({"budget_usd": "none"})["budget_usd"] is None
    with pytest.raises(ValueError):
        budget.agent_settings({"concurrency": -1})
    assert budget.parse_budget("20") == (True, 20.0) and budget.parse_budget("none") == (True, None) and budget.parse_budget(None) == (False, None)
    with pytest.raises(ValueError):
        budget.parse_budget("lots")


def test_the_lines_say_usage_on_a_plan_login_and_cost_on_an_api_key_and_read_in_a_plain_log(tmp_path):
    est = budget.Estimator(settings())
    p = budget.plan([budget.item("statement", f"s{i}", path=i < 3) for i in range(10)], 50.0, est, concurrency=6,
                    items_per_call=budget.ITEMS_PER_CALL)
    before = "\n".join(budget.plan_lines(p, "plan", pulled=False, budget_basis="default", cached=4))
    assert "statements" in before and "$0.30–0.60" in before and "answered before       4" in before
    assert "plan login: usage, not billed per token" in before and "request paths first" in before
    assert "billed to the API key" in "\n".join(budget.plan_lines(p, "api_key", pulled=True))
    run = budget.Run(tmp_path, 50.0, billing="plan")
    run.add({"step": "rank", "items": 10, "status": "done", "cost_usd": 0.41})
    line = budget.progress_line(run, 10, 10)
    assert line == "Ask   1 call done   usage ≈ $0.41 of $50.00 · judged 10/10" and "\x1b" not in line
    findings = {"findings": [{"status": "verified", "measured": {"share_of_read_bytes": 0.724}}, {"status": "unverified"}]}
    left = [dict(i, est_low_usd=0.03, est_high_usd=0.06) for i in p["queue"][:2]]
    s = budget.summary(run, p, findings, left, pulled=True, reused_items=4)
    assert s["verified_fixes"] == 1 and s["cost_per_verified_fix_usd"] == 0.41 and s["cost_per_judged_item_usd"] == 0.041
    assert s["reads_covered_by_verified_fixes"] == 0.724 and s["not_asked"]["items"] == 2 and s["not_asked_items"][0]["next_step"] == "ask_agent_to_rank"
    after = "\n".join(budget.after_lines(s))
    assert "usage ≈ $0.41 of $50.00 (est. at API rates)" in after and "$0.41 per verified fix" in after
    assert "72.4% of measured database reads" in after and "not asked yet 2" in after
    api = budget.Run(tmp_path, 50.0, billing="api_key")
    api.add({"step": "rank", "items": 1, "status": "done", "cost_usd": 1.0})
    assert "cost $1.00 of $50.00 (billed to the API key)" in "\n".join(budget.after_lines(budget.summary(api, p, None, [], pulled=False)))
    assert "blocked" not in (before + after).lower()


def _repo(tmp_path, n=12):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    inv = {**inventory([site(i) for i in range(n)]), "repo": {"name": "demo", "commit": "abc"}, "version_evidence": [],
           "summary": {"files_scanned": 5, "sites": n, "sites_in_tests": 0, "tables_defined": 0, "by_engine": {"clickhouse": n},
                       "by_language": {"python": n}},
           "generated_at": "2026-11-29T10:00:00+00:00",
           "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": n}]}
    return out, inv


def _patch(monkeypatch, out, inv, runner, calls):
    """discover writes the inventory; rank is real (with the fake agent); profile, bench and report write small files."""
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    monkeypatch.setattr(cli, "_require_sandbox", lambda root, inv, engine, option: {"version": "25.8", "requested": "", "source": "", "note": "",
                                                                                     "changed": False})
    runner.billing_note = lambda: "fake billing"

    def discover(**kw):
        calls.append("discover")
        (out / "inventory.json").write_text(json.dumps(inv))

    def profile(**kw):
        calls.append("profile")
        rank_data = json.loads((out / "rank.json").read_text())
        (out / "profile.json").write_text(json.dumps({"generated_at": "2026-11-29T10:01:00+00:00", "agent": {"cost_usd": 0},
                                                      "tables": [{"name": d["name"], "rows": 10, "basis": "agent"}
                                                                 for d in rank_data["table_definitions"]]}))

    def bench(**kw):
        calls.append("bench")
        (out / "bench.json").write_text(json.dumps({"generated_at": "2026-11-29T10:02:00+00:00", "engine": "clickhouse", "server_version": "25.8",
                                                    "scales": [], "summary": {"nothing_benchmarked": False}}))

    def report(**kw):
        calls.append("report")
        rank_data = json.loads((out / "rank.json").read_text()) if (out / "rank.json").exists() else {"candidates": []}
        after = cli._budget_after(out)         # as the real report does: the last summary goes into findings.json
        (out / "findings.json").write_text(json.dumps({"generated_at": "2026-11-29T10:03:00+00:00", "findings": [
            {"finding": c["finding"], "status": "verified" if i == 0 else "unverified"} for i, c in enumerate(rank_data["candidates"])],
            **({"agent_budget": after} if after else {})}))

    for name, fn in (("discover", discover), ("profile", profile), ("bench", bench), ("report", report)):
        monkeypatch.setattr(cli, name, fn)
    # the fake discover records its call in this process (the real one runs in a forked process of its own)
    from codecop import multi
    monkeypatch.setattr(multi, "_in_own_process", lambda fn, **kw: fn(**kw))


def test_scan_plan_spends_nothing(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path)
    runner, calls = FakeRunner(), []
    _patch(monkeypatch, out, inv, runner, calls)
    got = CliRunner().invoke(cli.app, ["scan", str(tmp_path), "--out", str(out), "--plan"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert runner.prompts == [] and calls == ["discover"] and not (out / budget.LEDGER_FILE).exists()
    assert "Plan   what rules cannot judge" in got.output and "statements" in got.output and "Nothing was spent" in got.output
    plan = json.loads((out / budget.PLAN_FILE).read_text())
    assert plan["items"] == 13 and [i["kind"] for i in plan["queue"]] == ["table_profile"] + ["statement"] * 12
    assert all(i["next_step"] == "ask_agent_to_rank" for i in plan["queue"][1:])


def test_scan_no_agent_is_a_free_look_that_lists_every_item_with_its_estimate(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path)
    runner, calls = FakeRunner(), []
    _patch(monkeypatch, out, inv, runner, calls)
    got = CliRunner().invoke(cli.app, ["scan", str(tmp_path), "--out", str(out), "--no-agent", "--no-upload"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert runner.prompts == [] and "rank" not in calls and "profile" not in calls and calls[-1] == "report"
    after = json.loads((out / budget.PLAN_FILE).read_text())["after"]
    assert after["no_agent"] and after["spent_usd"] == 0 and after["not_asked"]["items"] == 13
    assert after["not_asked"]["by_kind"]["statement"] == {"items": 12, "est_low_usd": 0.36, "est_high_usd": 0.72, "next_step": "ask_agent_to_rank"}
    assert "not asked yet 13" in got.output


def test_scan_spends_the_budget_in_value_order_then_the_next_scan_asks_nothing(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path, 12)
    runner, calls = FakeRunner(cost=0.3), []
    _patch(monkeypatch, out, inv, runner, calls)
    args = ["scan", str(tmp_path), "--out", str(out), "--no-upload", "--budget", "0.6"]
    got = CliRunner().invoke(cli.app, args, env={"COLUMNS": "200"})          # no terminal: never asked, the budget is spent
    assert got.exit_code == 0, got.output
    assert "the budget covers about" in got.output and "Ask   1 call done" in got.output
    data = json.loads((out / "rank.json").read_text())
    not_asked = [b for b in data["batches"] if b.get("key") == "not-asked"]
    assert not_asked and not_asked[0]["reason"] == "budget"
    after = json.loads((out / "findings.json").read_text())["agent_budget"]
    assert after["spent_usd"] <= 0.6 and after["not_asked"]["items"] > 0
    left = [i for i in after["not_asked_items"] if i["kind"] == "statement"]
    assert left and all(i["next_step"] == "ask_agent_to_rank" and i["est_high_usd"] == 0.06 for i in left)
    asked_first = len(runner.prompts)

    # within a budget that covers the rest: only the queries not asked yet are asked
    got = CliRunner().invoke(cli.app, args[:-2], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert len(runner.prompts) > asked_first
    total = len(runner.prompts)
    # unchanged: nothing is asked, nothing is paid
    got = CliRunner().invoke(cli.app, args[:-2], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert len(runner.prompts) == total and "not asked 0" in got.output
    ledger = json.loads((out / budget.LEDGER_FILE).read_text())
    assert sum(c.get("cost_usd", 0) for c in ledger["runs"][-1]["calls"]) == 0
    # the bundle carries the budget's summary for the console
    from codecop import client
    bundle, _ = client.build_bundle(out)
    assert bundle["agent"]["budget"]["spent_usd"] == 0 and "agent_budget" not in (bundle.get("findings") or {})


def _bench(findings, generated="2026-11-29T10:00:00+00:00", **extra):
    return {"generated_at": generated, "engine": "postgres", "scales": [{"fraction": 1.0, "findings": findings,
                                                                          "tables": [{"name": "t", "ok": True}]}], **extra}


def _finding(name, bytes_, verdicts=()):
    return {"finding": name, "baseline": {"ok": True, "read_bytes": bytes_}, "variants": [{"verdict": v} for v in verdicts]}


# ---- from test_budget_topup -----------------------------------------------------------------------------------


def _plan(n_statements=10, fit=4, loops=2):
    items = [budget.item("statement", f"s{i}", label=f"f.py:{i}") for i in range(n_statements)]
    items += [budget.item("loop", f"l{i}", label=f"g.py:{i}") for i in range(loops)]
    for i, it in enumerate(items):
        it.update(est_low_usd=0.30, est_high_usd=0.60, order=i, fits=(it["kind"] == "loop" or i < fit))
    return {"queue": items, "over_budget": True, "fit_low_usd": 1.8, "fit_high_usd": 3.6, "est_low_usd": 3.6, "est_high_usd": 7.2}


class _Run:
    def __init__(self, calls):
        self.calls = calls

    def spent_by_step(self):
        out = {}
        for c in self.calls:
            out[c["step"]] = out.get(c["step"], 0.0) + c["cost_usd"]
        return out


def test_top_up_prices_at_what_batches_cost_and_keeps_room_for_the_rest():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}])   # $0.10 a statement, not $0.45
    # $2.00 left: the 2 loops expect $0.90 and one call's overhead $0.15 is kept: $0.95 buys 9 statements at $0.10, 6 are left
    got = budget.top_up(p, run, 2.00, settings={"call_usd_high": 0.15})
    assert [it["ref"] for it in got] == ["s4", "s5", "s6", "s7", "s8", "s9"]
    assert all(it["fits"] and it["topped_up"] for it in got)
    assert budget.top_up(p, run, 2.00, settings={"call_usd_high": 0.15}) == []      # nothing left to ask


def test_top_up_without_room_asks_nothing():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}])
    assert budget.top_up(p, run, 0.9, settings={"call_usd_high": 0.15}) == []
    assert budget.top_up(p, run, None) == []


def test_expected_spend_is_the_middle_not_the_high_end():
    assert budget.expected_spend(_plan()) == 2.7
    assert budget.expected_spend({"over_budget": False, "est_low_usd": 2.94, "est_high_usd": 6.38}) == 4.66


def test_pool_room_counts_what_other_engines_committed_and_have_not_spent():
    pool = budget.Pool(7.0, 2)
    pool.commit(4.0)            # engine A expects $4
    pool.add(spent=1.0)         # A spent $1 of it
    pool.commit(1.5)            # engine B expects $1.50
    # B's room: 7 - 1 spent - A's 3 still to spend = 3
    assert pool.room_for(1.5, 0.0) == 3.0
    pool.release(4.0)           # A asked everything: its unspent commitment is free
    assert pool.room_for(1.5, 0.0) == 6.0


def test_top_up_keeps_nothing_back_for_finished_steps():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}, {"step": "loops", "status": "done", "items": 2, "cost_usd": 0.1}])
    # $0.70 left: the loops' $0.90 middle less $0.10 spent would keep $0.80 back; finished, they keep nothing
    assert budget.top_up(p, run, 0.70, settings={"call_usd_high": 0.15}) == []
    assert len(budget.top_up(p, run, 0.70, settings={"call_usd_high": 0.15}, finished={"loops"})) == 5
