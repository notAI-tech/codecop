"""Defects in agent selection, a focused rank that
replaced the ranking, a date generated for a numeric column, a read-nothing "fix", and a benchmark that did not fit
the sandbox's memory."""

from __future__ import annotations

import pytest
import typer

from codecop import agent as agent_mod


# ---- every agent-calling step resolves the agent the same way ----------------------------------------------------------

def _agent_options():
    from codecop.cli import app
    cmd = typer.main.get_command(app)
    found = []

    def walk(group, prefix=""):
        for name, sub in getattr(group, "commands", {}).items():
            if hasattr(sub, "commands"):
                walk(sub, f"{prefix}{name} ")
                continue
            for p in sub.params:
                if p.name == "agent":
                    found.append((prefix + name, p.default))
    walk(cmd)
    return found


def test_every_agent_option_defaults_to_the_one_default_agent():
    found = _agent_options()
    names = {n for n, _ in found}
    # the paid steps: rank (and its observed/scenario variants), profile, groups --agent-variants
    assert {"rank", "profile", "groups"} <= names, names
    assert all(default == agent_mod.DEFAULT_AGENT for _, default in found), found
    assert agent_mod.DEFAULT_AGENT in agent_mod.RUNNERS


def test_get_runner_resolves_the_old_default_and_an_empty_name(monkeypatch):
    monkeypatch.setattr(agent_mod.ClaudeRunner, "available", lambda self: True)
    for name in ("claude-code", "claude", "", None, "Claude-Code"):
        assert isinstance(agent_mod.get_runner(name), agent_mod.ClaudeRunner)
    try:
        agent_mod.get_runner("nope")
    except agent_mod.AgentError as e:
        assert "Unknown agent 'nope'" in str(e)
    else:
        raise AssertionError("an unknown agent must fail")


def test_groups_agent_variants_reaches_the_runner_with_the_default(monkeypatch, tmp_path):
    """`codecop groups --agent-variants` with no --agent: the runner it gets is the one rank and profile get."""
    seen = []
    monkeypatch.setattr(agent_mod, "get_runner", lambda name=None: seen.append(agent_mod.agent_name(name)) or object())
    from codecop import cli
    import inspect
    default = inspect.signature(cli.groups_cmd).parameters["agent"].default.default
    agent_mod.get_runner(default)
    assert seen == [agent_mod.DEFAULT_AGENT]


# ---- a focused rank adds to the ranking ----------------------------------------------------------------------------------

def test_focused_rank_keeps_the_candidates_it_did_not_ask_about(tmp_path):
    """`codecop rank --focus join` asks about the join statements only: the candidates of the full run it did not ask
    about stay in rank.json, looked up in the whole inventory, not in the one scoped to the join statements."""
    import json
    from codecop import rank
    from test_rank_batches import FakeRunner, inventory, site
    full = inventory([site(n) for n in range(12)])
    plan = rank.plan(full, "clickhouse", depth="paths", batch_size=4)
    first = rank.run_plan(full, tmp_path, FakeRunner(), plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    (tmp_path / "rank.json").write_text(json.dumps(first))
    before = {c["id"]: c["finding"] for c in first["candidates"]}
    assert len(before) == 3
    asked = [b[0]["id"] for b in plan.batches][1]      # a candidate already (the second batch's first query)
    other = plan.batches[1][1]["id"]                    # rejected before, asked again
    # the focus: two queries of the second batch
    scoped = {**full, "call_sites": [s for s in full["call_sites"] if s["id"] in (asked, other)]}
    focused = rank.plan(scoped, "clickhouse", depth="paths", batch_size=4)
    focused.focus = "join"
    runner = FakeRunner()
    got = rank.run_plan(scoped, tmp_path, runner, focused, engine_version="25.8", out_dir=tmp_path, concurrency=1, full_inventory=full)
    after = {c["id"]: c["finding"] for c in got["candidates"]}
    assert len(runner.prompts) == 1
    assert {k: after[k] for k in before} == before, "every earlier candidate is still there with its finding id"
    untouched = next(c for c in first["candidates"] if c["id"] not in (asked, other))
    kept = next(c for c in got["candidates"] if c["id"] == untouched["id"])
    assert "carried_from" not in kept and kept["variants"] == untouched["variants"]
    assert got["carried"]["unasked"] == 2
    # the earlier batches and shortlist are kept; this run's batch comes after them
    assert len(got["batches"]) == len(first["batches"]) + 1 and got["batches"][-1]["focus"] == "join"
    assert {s["id"] for s in got["shortlist"]} == {s["id"] for s in first["shortlist"]}
    assert all(s["batch"] == len(first["batches"]) for s in got["shortlist"] if s["id"] in (asked, other))
    assert got["depth"] == first["depth"] and got["focus_runs"][-1]["focus"] == "join"
    # the earlier rejections of queries not asked about stay; the batches of other queries stay on disk
    assert {r["id"] for r in first["rejected"]} - {asked, other} <= {r["id"] for r in got["rejected"]}
    assert len(list((tmp_path / "rank_batches").glob("batch-*.json"))) == len(first["batches"]) + 1, \
        "stored answers are never deleted: the focused batch is stored beside the earlier ones"


# ---- a day generated for a numeric column ------------------------------------------------------------------------------

def test_a_time_parameter_on_an_expression_of_a_numeric_column_is_not_pinned_on_it():
    """`toDate(fromUnixTimestamp64Milli(toInt64(event_time))) IN ({p_event_time:String})` on a
    UInt64 column of epoch ms. The fixture pinned the day '2026-11-29' on event_time, and the load failed with
    "Cannot parse string '2026-11-29' as UInt64"."""
    from codecop import catalog_profile
    cand = {"finding": "O-001", "baseline_sql": "SELECT 1 FROM events WHERE tenant = {tenant:String} AND "
            "toDate(fromUnixTimestamp64Milli(toInt64(event_time), 'UTC')) IN ({p_event_time:String}) AND kind = 'x' AND n = 'abc'",
            "params": {"tenant": "t-1", "p_event_time": "2026-11-29"},
            "observed": {"params": {"tenant": {"type": "String", "column": "tenant", "op": "=", "clause": "where"},
                                    "p_event_time": {"type": "String", "column": "event_time", "op": "in", "clause": "where",
                                                     "time": {"at": "mid", "form": "fmt", "fmt": "%Y-%m-%d"}, "epoch_unit": "ms"}},
                         "rows_read_per_run": 100}}
    columns = [{"name": "tenant", "type": "String"}, {"name": "event_time", "type": "UInt64"}, {"name": "kind", "type": "String"},
               {"name": "n", "type": "Nullable(Int32)"}]
    fx = catalog_profile.fixture_for(cand, 10_000, columns)
    pinned = {v["column"]: v["value"] for v in fx["values"]}
    assert "event_time" not in pinned and "n" not in pinned, "neither the day nor a text literal goes into a numeric column"
    assert pinned["tenant"] == "t-1" and pinned["kind"] == "x"


def test_a_fix_measured_on_data_unlike_production_stays_fixed_and_is_counted_apart():
    """The typical run in the workload returns nothing; the probe variant reads nothing on that run (rows ratio 0.0) and
    returns the same rows on the candidate's own values while reading more there. Legitimate by the rules; the
    baseline's fidelity is off, so the Fixed outcome says so, and how much more it read on the run with rows."""
    from codecop import blockers
    S = blockers.settings_of(None)
    cand = {"finding": "Q-001", "id": "q1", "tables": ["groups"], "baseline_sql": "SELECT 1", "sql_from": "query_log"}
    record = {"baseline": {"ok": True, "read_rows": 2000, "read_bytes": 250_000, "result_rows": 0, "memory_bytes": 1_250_000},
              "fidelity": {"grade": "off", "ratios": {"rows_read": 1.1, "bytes_read": 0.1, "rows_returned": None}},
              "profile_basis": {"groups": "catalog only"}}
    variants = [{"kind": "rewrite", "verdict": "win", "same_results": True, "results_match": True, "compared": "on the heavy run: rows, ignoring order",
                 "sql": "", "reason": "", "var": {"ok": True, "read_rows": 0, "read_bytes": 0, "result_rows": 0, "memory_bytes": 1_500_000},
                 "heavy": {"verdict": "no_change", "reason": "reads 190% of the rows and 110% of the bytes", "results_match": True}}]
    o = blockers.candidate_outcome("clickhouse", cand, record, variants, [], {}, {}, S)
    assert (o["state"], o["reason"]) == ("fixed", "verified")
    unlike = o["evidence"]["data_unlike_production"]
    assert unlike["label"] == "measured on data that does not resemble production"
    assert unlike["catalog_only_tables"] == ["groups"] and unlike["ratios"] == {"rows_read": 1.1, "bytes_read": 0.1}
    assert o["evidence"]["other_run"]["reason"].startswith("reads 190% of the rows")
    roll = blockers.rollup([{"outcome": o, "sql_from": "query_log"},
                            {"outcome": blockers.candidate_outcome("clickhouse", cand, {**record, "fidelity": {"grade": "close"}}, variants, [], {}, {}, S)}], S)
    assert roll["states"]["fixed"] == 2 and roll["fixed_on_unlike_data"] == 1
    # a close grade carries no qualifier
    assert "data_unlike_production" not in roll and blockers.unlike_production({"fidelity": {"grade": "near"}}) == {}


def test_a_variant_that_reads_nothing_on_an_empty_run_without_sameness_on_a_run_with_rows_is_not_a_win():
    from codecop import bench
    from codecop.engines.base import Measurement
    base = Measurement(ok=True, read_rows=2000, read_bytes=250_000, result_rows=0, result_hash="a")
    var = Measurement(ok=True, read_rows=0, read_bytes=0, result_rows=0, result_hash="a")
    v, why = bench.verdict(base, var, True, typical_empty=True)
    assert v == "mixed" and "sameness not shown" in why
    assert bench.verdict(base, var, True, typical_empty=True, empty_shown=True)[0] == "win"


# ---- the benchmark fits the sandbox's memory ---------------------------------------------------------------------------

def test_a_table_that_passes_the_memory_limit_is_loaded_again_with_less():
    from codecop import bench
    from codecop.engines.base import QueryError

    class Sb:
        insert_block_bytes, copy_block_bytes, load_workers = 64_000_000, 64_000_000, 4

        def __init__(self):
            self.events, self.loads = [], []

        def wait_idle(self):
            pass

        def bound_memory(self, stage, force=False):
            self.events.append((stage, force))
            return {"why": stage, "resident_before": 5_000_000_000, "resident_after": 700_000_000}

        def create_table(self, definition):
            pass

    sb = Sb()

    def run_all(name, statements):
        sb.loads.append((statements[0], sb.insert_block_bytes, sb.load_workers))
        if statements[0] > 250:
            raise QueryError("Code: 241. DB::Exception: (total) memory limit exceeded: would use 4.4 GiB, current RSS: 5.4 GiB")

    rows, attempts = bench._load_within_memory(sb, {"name": "t"}, "t", 1000, 100, run_all, lambda m: None, lambda n: [n], 4)
    assert [a["action"] for a in attempts] == ["restart", "smaller_blocks", "fewer_rows", "fewer_rows"] and rows == 250
    assert sb.events == [("t: code 241 on the load", True)] * 4, "every attempt starts on a restarted server"
    assert sb.loads[2][1] == 16_000_000 and sb.loads[2][2] == 1, "a quarter of the block, one cut at a time"
    assert (sb.insert_block_bytes, sb.load_workers) == (64_000_000, 4), "the sandbox's settings are put back"
    try:
        bench._load_within_memory(Sb(), {"name": "t"}, "t", 1000, 900, lambda n, s: (_ for _ in ()).throw(QueryError("Code: 241. memory limit")),
                                  lambda m: None, lambda n: [n], 4)
    except QueryError:
        pass
    else:
        raise AssertionError("below the least rows the error stands")
    other = QueryError("Code: 6. Cannot parse string")
    try:
        bench._load_within_memory(Sb(), {"name": "t"}, "t", 1000, 10, lambda n, s: (_ for _ in ()).throw(other), lambda m: None, lambda n: [n], 4)
    except QueryError as e:
        assert e is other, "any other error is not retried"


def test_the_server_is_restarted_when_it_holds_memory_it_does_not_give_back():
    from codecop.engines.clickhouse import ClickHouseSandbox
    sb = ClickHouseSandbox.__new__(ClickHouseSandbox)
    sb.fresh_resident, sb.restarts = 700_000_000, []
    state = {"resident": 5_400_000_000, "limit": 5_600_000_000, "available": 0, "tracked": 1_000_000_000}
    sb.memory_state = lambda: dict(state)
    sb.drop_caches = lambda: None
    done = []
    sb.restart_server = lambda why: done.append(why) or {"why": why}
    assert sb.bound_memory("before events")["why"].startswith("before events: the server held 5,400 MB")
    state["resident"] = 900_000_000
    assert sb.bound_memory("before x") is None and len(done) == 1, "a server near its fresh size is left alone"
    assert sb.bound_memory("x", force=True) is not None


def test_neighbours_count_other_containers_and_their_memory(monkeypatch):
    import subprocess
    from codecop.engines.clickhouse import ClickHouseSandbox
    sb = ClickHouseSandbox.__new__(ClickHouseSandbox)
    sb.runtime, sb.name = "podman", "codecop-ch-me"
    out = "codecop-ch-me\t1.2GB / 8.292GB\ncodecop-pg-x\t736.9MB / 8.292GB\nother\t2.854GiB / 8GB\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr=""))
    got = sb.neighbours()
    assert got["containers"] == 2 and got["memory_bytes"] == int(736.9e6) + int(2.854 * 2 ** 30)


def test_units_keep_a_scan_groups_members_together_and_carry_their_parents():
    from codecop import bench
    defs = [{"name": n, "create_sql": ""} for n in ("p", "c", "x", "y")]
    rank = {"table_definitions": defs, "candidates": [
        {"finding": "A", "tables": ["c"]}, {"finding": "B", "tables": ["c", "x"]}, {"finding": "C", "tables": ["x"]},
        {"finding": "D", "tables": ["x", "y"]}, {"finding": "E", "tables": ["y"]}]}
    related = {"relations": [{"table": "c", "parent": "p"}]}
    by_name = {n: {"name": n, "rows": 10, "columns": [{"name": "a", "kind": "text", "avg_len": 10}]} for n in "pcxy"}
    groups = bench.plan_groups(rank, related, {n: 10 for n in "pcxy"}, by_name, {}, (), {}, together=[{"C", "E"}])
    assert len(groups) == 1, "every candidate is tied to the next: one group of four tables"
    units = groups[0]["units"]
    assert {frozenset(u["findings"]): frozenset(u["tables"]) for u in units} == {
        frozenset({"A"}): frozenset({"c", "p"}), frozenset({"B"}): frozenset({"c", "p", "x"}),
        frozenset({"C", "E"}): frozenset({"x", "y"}), frozenset({"D"}): frozenset({"x", "y"})}


# ---- no volume outlives its sandbox ------------------------------------------------------------------------------------

def _runtime():
    import pytest
    from codecop.engines.base import SandboxError, find_runtime
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime")


def _volumes(runtime, name):
    import subprocess
    vols = subprocess.run([runtime, "volume", "ls", "--format", "{{.Name}}"], capture_output=True, text=True).stdout.split()
    return [v for v in vols if v.startswith(name)]


def _container(runtime, name):
    import subprocess
    return subprocess.run([runtime, "ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()


def _anonymous_volumes(runtime, name):
    import json
    import subprocess
    text = subprocess.run([runtime, "inspect", "--format", "{{json .Mounts}}", name], capture_output=True, text=True).stdout.strip()
    return [m["Name"] for m in json.loads(text or "[]") if m.get("Type") == "volume" and m.get("Name")]


@pytest.mark.sandbox
def test_a_closed_sandbox_leaves_no_volume():
    """A host's disk can fill with the anonymous data volumes of removed sandboxes (no container left)."""
    import subprocess
    import uuid
    import pytest
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.engines.base import SandboxError
    runtime = _runtime()
    name = f"codecop-ch-voltest-{uuid.uuid4().hex[:6]}"
    sb = ClickHouseSandbox("25.8", name=name, runtime=runtime)
    try:
        with sb:
            mounts = _anonymous_volumes(runtime, name)
            assert f"{name}-data" in mounts, mounts
            sb.execute("CREATE TABLE t (a UInt64) ENGINE = MergeTree ORDER BY a")
            sb.execute("INSERT INTO t SELECT number FROM numbers(1000)")
    except SandboxError as e:
        pytest.skip(f"sandbox could not start: {e}")
    assert not _container(runtime, name)
    left = [v for v in mounts if v in subprocess.run([runtime, "volume", "ls", "--format", "{{.Name}}"], capture_output=True, text=True).stdout.split()]
    assert left == [], "every volume the container had is removed with it"


@pytest.mark.sandbox
def test_a_sandbox_of_a_killed_run_is_removed_with_its_volume_and_sigterm_closes_it():
    import os
    import signal
    import subprocess
    import sys
    import time
    import uuid
    from codecop.engines.base import reap_orphans
    runtime = _runtime()
    name = f"codecop-ch-killtest-{uuid.uuid4().hex[:6]}"
    code = ("import sys, time; from codecop.engines.clickhouse import ClickHouseSandbox\n"
            f"sb = ClickHouseSandbox('25.8', name='{name}', runtime='{runtime}')\n"
            "with sb:\n    print('ready', flush=True)\n    time.sleep(600)\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    # SIGTERM while the sandbox is open: the with block closes it
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    line = proc.stdout.readline()
    if "ready" not in line:
        proc.kill()
        import pytest
        pytest.skip("sandbox could not start")
    proc.send_signal(signal.SIGTERM)
    proc.wait(120)
    assert not _container(runtime, name) and not _volumes(runtime, name)
    # SIGKILL: nothing in the process can close it; the next sandbox's start removes it, and only it
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    assert "ready" in proc.stdout.readline()
    proc.kill()
    proc.wait(30)
    assert _container(runtime, name) and _volumes(runtime, name), "left behind by the killed run"
    others = set(subprocess.run([runtime, "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()) - {name}
    got = reap_orphans(runtime)
    assert got["containers"] >= 1 and not _container(runtime, name) and not _volumes(runtime, name)
    still = set(subprocess.run([runtime, "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split())
    assert others - still <= {n for n in others if n.startswith("codecop-")}, "nothing but CodeCop's own sandboxes is ever removed"
    time.sleep(0)


def test_a_skewed_relation_gives_least_two_floats():
    """A Join table: `least(floor(...) - 1, n - 1)` with n a Join table's count() (UInt64, so n - 1 is Int64): 26.6
    refuses Float64 beside Int64 in least() (Code 43), reproduced on the sandbox server."""
    import re
    from codecop import datagen
    rel = {"column": "run_id", "group": "org", "skewed": True, "total": 50, "always": True, "same": [("org", "x")],
           "tables": {"k": "default.m_k", "a": "default.m_a", "g": "default.m_g", "n": "default.m_n"}}
    sql = datagen._relation_layer("SELECT number, 1 AS run_id, 'a' AS org FROM numbers(10)", ["run_id", "org"],
                                  {"run_id": "UInt64", "org": "String"}, rel, 9100, 0)
    calls = re.findall(r"least\(floor\(exp\([^;]*?\)\)\) - 1, ([^)]*\)?[^)]*?)\)", sql)
    assert calls and all(c.startswith("toFloat64(") for c in calls), calls


def test_a_projection_that_reads_more_says_why():
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.engines.base import Measurement
    sb = ClickHouseSandbox.__new__(ClickHouseSandbox)
    answers = iter([[{"rows": 30000, "marks": 32, "parts": 16}], [{"rows": 30000, "marks": 200, "parts": 16}]])
    sb.rows = lambda sql, params=None: next(answers)
    setup = ["ALTER TABLE app.runs ADD PROJECTION p_org (SELECT id ORDER BY account_id)",
             "ALTER TABLE app.runs MATERIALIZE PROJECTION p_org SETTINGS mutations_sync = 2"]
    used = sb.projection_note(Measurement(ok=True, projections=["app.runs.p_org"]), setup)
    assert "used projection p_org" in used and "a sandbox part is about one projection granule" in used
    assert "did not use projection p_org" in sb.projection_note(Measurement(ok=True), setup)
    assert sb.projection_note(Measurement(ok=True), ["CREATE INDEX x"]) == ""


def test_a_candidate_lost_with_the_sandbox_is_not_judged_with_its_reason():
    from codecop import bench, blockers
    rec = bench.lost_record("Q-004", "Sandbox connection lost: ConnectionResetError")
    o = blockers.candidate_outcome("clickhouse", {"finding": "Q-004", "tables": ["t"]}, rec, [], [], {}, {}, blockers.settings_of(None))
    assert (o["state"], o["reason"]) == ("not_judged", "sandbox_lost") and "ConnectionResetError" in o["evidence"]["detail"]
    assert bench.summary({"scales": [{"findings": [rec], "tables": []}]})["not_benchmarked"] == 1


def test_value_fits():
    from codecop.catalog_profile import value_fits
    assert value_fits("12", "UInt64") and value_fits(3, "Nullable(Int32)") and value_fits("1.5e3", "Float64")
    assert not value_fits("2026-11-29", "UInt64") and not value_fits("abc", "LowCardinality(Nullable(Int8))")
    assert value_fits("2026-11-29", "String") and value_fits(["1", "2"], "Array(UInt8)") and not value_fits(["a"], "Array(UInt8)")
