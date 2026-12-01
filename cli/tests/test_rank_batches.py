"""Rank depths and batches, with a fake agent: no agent CLI, no network."""

import json
import threading

import pytest
from typer.testing import CliRunner

from codecop import cli, coverage, rank
from codecop.agent import AgentError, AgentResult


def site(n: int, **kw) -> dict:
    base = dict(id=f"s{n:03d}", file=f"app/h{n % 5}.py", line=10 + n, symbol=f"f{n}", sink="client.query", resolution="literal",
                engine="clickhouse", statement="select", sql=f"SELECT a FROM t{n % 4} WHERE x = {n}", tables=[f"t{n % 4}"],
                flags=[], sql_hash=f"h{n:03d}", is_test=False, known_sink=True, kind="call", role="app", parse_ok=True,
                origins=[{"kind": "http", "name": f"GET /r{n}", "file": "app/routes.py", "line": n, "hops": 1}], origin_count=1)
    return {**base, **kw}


def inventory(sites: list[dict]) -> dict:
    eps = {(o["kind"], o["name"], o["file"], o["line"]) for s in sites for o in s["origins"]}
    return {"summary": {"files_scanned": 9}, "tables": [], "call_sites": sites,
            "entry_points": [{"kind": k, "name": n, "file": f, "line": ln, "symbol": "", "sites": 1} for k, n, f, ln in sorted(eps)]}


class FakeRunner:
    """Returns the first query of each batch as a candidate and rejects the rest. Records what it was asked."""
    name = "fake"

    def __init__(self, cost: float = 1.0, fail_on: set[str] | None = None):
        self.cost, self.fail_on = cost, fail_on or set()
        self.prompts: list[str] = []
        self.budgets: list[float | None] = []
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        ids = [line[4:] for line in prompt.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")]
        with self.lock:
            self.prompts.append(prompt)
            self.budgets.append(max_budget_usd)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.fail_on & set(ids):
                raise AgentError("claude run failed (error_during_execution): boom")
            if max_budget_usd is not None and max_budget_usd < self.cost:
                raise AgentError("claude run failed (error_max_budget_usd): budget")
            table = f"t{int(ids[0][1:]) % 4}"
            cand = {"id": ids[0], "title": f"slow {ids[0]}", "severity": "high", "confidence": "high", "causes": [], "assumptions": [],
                    "baseline_sql": f"SELECT a FROM {table}", "params": [], "tables": [table],
                    "variants": [{"kind": "rewrite", "sql": f"SELECT a FROM {table} LIMIT 1", "same_results": False}]}
            known = prompt.split("## Table definitions already established", 1)[1].split("## Shortlist", 1)[0]
            defs = [] if f"### {table}\n" in known else [
                {"name": table, "create_sql": f"CREATE TABLE {table} (a Int8) ENGINE = MergeTree ORDER BY a", "inferred": False, "basis": ""}]
            return AgentResult(output={"candidates": [cand], "table_definitions": defs,
                                       "rejected": [{"id": i, "code": "already_cheap", "detail": "pk prunes"} for i in ids[1:]]},
                               model="fake-1", cost_usd=self.cost, duration_s=2.0, turns=3, usage={"input_tokens": 10, "output_tokens": 5})
        finally:
            with self.lock:
                self.active -= 1


def test_depths_choose_what_the_agent_sees():
    sites = [site(n) for n in range(6)]
    sites.append(site(6, sql_hash="h000", file="app/other.py"))                                   # the same SQL as s000
    sites.append(site(7, origins=[], origin_count=0))                                             # no entry point traced
    sites.append(site(8, role="script", origins=[{"kind": "cli", "name": "python x.py", "file": "x.py", "line": 1, "hops": 0}]))
    sites.append(site(9, role="job", origins=[{"kind": "activity", "name": "Sync", "file": "w.go", "line": 3, "hops": 2}]))
    sites.append(site(10, role="script", origins=[{"kind": "http", "name": "GET /x", "file": "r.py", "line": 1, "hops": 1}]))  # a script stays out
    sites.append(site(11, is_test=True, role="test"))
    sites.append(site(12, engine="postgres"))
    inv = inventory(sites)

    paths = rank.plan(inv, "clickhouse", depth="paths")
    assert {c["id"] for c in paths.items} == {"s000", "s001", "s002", "s003", "s004", "s005", "s009"}
    assert (paths.select_sites, paths.unique_queries) == (11, 10)
    first = next(c for c in paths.items if c["id"] == "s000")
    assert first["same_sql_sites"] == 2 and [o["id"] for o in first["locations"]] == ["s006"]
    assert {c["id"] for c in rank.plan(inv, "clickhouse", depth="all").items} == {f"s{n:03d}" for n in (0, 1, 2, 3, 4, 5, 7, 8, 9, 10)}
    top = rank.plan(inv, "clickhouse", depth="top", shortlist_size=3)
    assert len(top.batches) == 1 and [c["id"] for c in top.items] == [c["id"] for c in rank.shortlist(inv, "clickhouse", 3)[0]]
    with pytest.raises(ValueError):
        rank.plan(inv, "clickhouse", depth="everything")

    # One query is shown once, with the other places that send it.
    prompt = rank.build_prompt(inv, [first], 11, "clickhouse", "25.8", 5, None, (1, 2))
    assert "also sent from:" in prompt and "app/other.py:16" in prompt and "batch 1 of 2" in prompt
    assert "must appear in `rejected`" in prompt and "(none yet)" in prompt and "{" + "known_definitions}" not in prompt


def test_batches_keep_tables_together_and_are_even():
    items, _ = rank.queries(inventory([site(n) for n in range(90)]), "clickhouse", None, "paths")
    batches = rank.make_batches(items, 40)
    assert [len(b) for b in batches] == [30, 30, 30]
    assert sorted(c["id"] for b in batches for c in b) == sorted(c["id"] for c in items)
    # 23 queries per table, 30 per batch: a table is split over two neighbouring batches at most
    for table in ("t0", "t1", "t2", "t3"):
        assert len([i for i, b in enumerate(batches) if any(table in c["tables"] for c in b)]) <= 2
    assert rank.make_batches([], 40) == []
    est = rank.Plan("paths", "clickhouse", [], batches, 90, 90).estimate(3)
    assert (est["queries"], est["batches"], est["cost_low_usd"], est["cost_high_usd"]) == (90, 3, 2.7, 5.4)


def test_run_plan_merges_batches_and_passes_known_definitions(tmp_path):
    inv = inventory([site(n) for n in range(12)])
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    assert len(plan.batches) == 3
    runner, events = FakeRunner(), []
    result = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1,
                           on_event=lambda name, label, counts: events.append((name, counts)))
    assert [c["finding"] for c in result["candidates"]] == ["Q-001", "Q-002", "Q-003"]
    assert len(result["rejected"]) == 9, "every query the agent did not return is kept, for every batch"
    assert {c["id"] for c in result["candidates"]} | {r["id"] for r in result["rejected"]} == {c["id"] for c in plan.items}
    assert [b["status"] for b in result["batches"]] == ["done"] * 3 and result["depth"] == "paths"
    assert result["agent"]["cost_usd"] == 3.0 and result["agent"]["turns"] == 9 and result["agent"]["usage"]["input_tokens"] == 30
    assert {s["batch"] for s in result["shortlist"]} == {0, 1, 2} and len(result["shortlist"]) == 12
    # One at a time: a later batch is told the definitions an earlier one returned, and does not return them again.
    assert "(none yet)" in runner.prompts[0] and "### t" in runner.prompts[1].split("## Table definitions already established")[1].split("## Shortlist")[0]
    names = [d["name"] for d in result["table_definitions"]]
    assert len(names) == len(set(names)) and set(names) == {c["tables"][0] for c in result["candidates"]}
    assert [n for n, _ in events] == ["batch_started", "batch_finished"] * 3
    assert events[-1][1]["cost_total_usd"] == 3.0 and events[-1][1]["done"] == 3 and events[1][1]["cost_usd"] == 1.0
    assert len(list((tmp_path / "rank_batches").glob("batch-*.json"))) == 3


def test_batches_run_concurrently():
    inv = inventory([site(n) for n in range(28)])
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    gate = threading.Barrier(3, timeout=5)
    alone = []

    class Waiting(FakeRunner):
        def run(self, prompt, *args, **kw):
            if not alone:
                alone.append(self.active)       # the first batch runs by itself
            else:
                gate.wait()                     # passes only when three calls are in flight together
            return super().run(prompt, *args, **kw)

    runner = Waiting()
    result = rank.run_plan(inv, None, runner, plan, engine_version="25.8", concurrency=3)
    assert len(result["candidates"]) == 7 and len({c["finding"] for c in result["candidates"]}) == 7
    assert alone == [0] and not gate.broken
    # Every batch after the first was told the first batch's table definitions, whatever ran beside it.
    seeded = result["candidates"][0]["tables"][0]
    assert all(f"### {seeded}\n" in p.split("## Table definitions already established")[1] for p in runner.prompts[1:])


def test_definitions_of_one_table_from_several_batches_become_one():
    a = {"name": "default.events", "inferred": True, "basis": "queries", "create_sql":
         "CREATE TABLE default.events (\n  tenant UUID,\n  ts DateTime,\n  kind LowCardinality(String),\n  region String,\n  user_id String,\n  INDEX i kind TYPE set(10) GRANULARITY 4\n) "
         "ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts)"}
    b = {"name": "events", "inferred": True, "basis": "other queries", "create_sql":
         "CREATE TABLE events (tenant String, ts DateTime, payload String, score Decimal(10, 2)) ENGINE = MergeTree ORDER BY ts"}
    c = {"name": "users", "inferred": False, "basis": "schema.sql:3", "create_sql": "CREATE TABLE users (id UUID) ENGINE = MergeTree ORDER BY id"}
    merged = rank.merge_definitions([b, c, a])
    assert [d["name"] for d in merged] == ["events", "users"], "default.events and events are one table in the sandbox"
    events = merged[0]
    assert events["create_sql"].startswith("CREATE TABLE default.events") and "ORDER BY (tenant, ts)" in events["create_sql"], "most columns wins"
    cols = rank._columns(events["create_sql"])[1]
    assert list(cols) == ["tenant", "ts", "kind", "region", "user_id", "payload", "score"] and cols["tenant"] == "tenant UUID", "a shared column keeps the winner's type"
    assert cols["score"] == "score Decimal(10, 2)" and "INDEX i kind TYPE set(10)" in events["create_sql"]
    assert events["inferred"] and "2 columns added" in events["basis"] and merged[1] == c
    # A definition copied from code beats a larger assembled one; one that cannot be parsed is kept as it is.
    real = {"name": "events", "inferred": False, "basis": "ddl", "create_sql": "CREATE TABLE events (tenant String) ENGINE = MergeTree ORDER BY tenant"}
    assert rank._columns(rank.merge_definitions([a, real])[0]["create_sql"])[1]["tenant"] == "tenant String"
    odd = {"name": "v", "inferred": True, "basis": "", "create_sql": "CREATE VIEW v AS SELECT 1"}
    assert rank.merge_definitions([odd, odd]) == [odd]
    assert rank.merge_definitions([]) == []


def test_resume_runs_only_missing_batches_and_keeps_finding_ids(tmp_path):
    inv = inventory([site(n) for n in range(12)])
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    broken = plan.batches[1][0]["id"]
    first = rank.run_plan(inv, tmp_path, FakeRunner(fail_on={broken}), plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    assert [b["status"] for b in first["batches"]] == ["done", "failed", "done"]
    assert first["batches"][1]["reason"] == "agent_error" and "boom" in first["batches"][1]["error"]
    assert [c["finding"] for c in first["candidates"]] == ["Q-001", "Q-002"]
    labels = {c["id"]: c["finding"] for c in first["candidates"]}

    runner, events = FakeRunner(), []
    again = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1,
                          on_event=lambda name, label, counts: events.append((name, counts.get("reused"))))
    assert len(runner.prompts) == 1, "only the queries of the batch that failed are asked again (reuse is the default)"
    assert [(b["key"] == "stored-verdicts", b["reused"]) for b in again["batches"]] == [(False, False), (True, True)]
    assert {c["id"]: c["finding"] for c in again["candidates"]} == {**labels, broken: "Q-003"}, "earlier ids are not renumbered"
    assert again["agent"]["cost_usd"] == 1.0 and again["agent"]["cost_this_invocation_usd"] == 1.0
    assert again["agent"]["cost_total_usd"] == 3.0 and again["agent"]["answered_before"] == 8
    assert ("batch_finished", True) in events
    # The definitions the stored answers returned are known to the batch that runs now.
    assert "(none yet)" not in runner.prompts[0]

    # A third run asks nothing: every query has a stored verdict, whatever --top or --resume say.
    for kw in ({}, {"top": 3}, {"resume": True}):
        idle = FakeRunner()
        same = rank.run_plan(inv, tmp_path, idle, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1, **kw)
        assert idle.prompts == [] and {c["id"]: c["finding"] for c in same["candidates"]} == {**labels, broken: "Q-003"}
    # --fresh asks again about every query.
    fresh = FakeRunner()
    rank.run_plan(inv, tmp_path, fresh, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1, fresh=True)
    assert len(fresh.prompts) == 3


def test_budget_is_a_total_across_batches(tmp_path):
    inv = inventory([site(n) for n in range(24)])
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    runner = FakeRunner(cost=1.0)
    result = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", max_budget_usd=3.2, out_dir=tmp_path, concurrency=2)
    done = [b for b in result["batches"] if b["status"] == "done"]
    skipped = [b for b in result["batches"] if b["status"] != "done"]
    assert result["agent"]["cost_usd"] <= 3.2 and len(done) == 3 and len(skipped) == 3
    assert {b["reason"] for b in skipped} == {"budget"}
    assert all(b is not None and b <= 3.2 for b in runner.budgets) and runner.budgets[0] == pytest.approx(1.6)
    # What was not examined is on record, and coverage says why.
    cov = coverage.compute(inv, result)
    assert cov["ranked"]["batches"] == {"total": 6, "done": 3, "failed": sum(b["status"] == "failed" for b in skipped),
                                        "skipped": sum(b["status"] == "skipped" for b in skipped)}
    assert cov["ranked"]["planned"] == 24 and cov["ranked"]["examined"] == 12
    assert [(r["reason"], r["sites"]) for r in cov["not_examined"]] == [("budget_reached", 12)]

    # No batch could run at all for the budget: a clean stop, every query not asked yet; a run that fails is an error.
    idle = rank.run_plan(inv, None, FakeRunner(cost=1.0), plan, engine_version="25.8", max_budget_usd=0.2, concurrency=2)
    assert idle["candidates"] == [] and {b["reason"] for b in idle["batches"]} == {"budget"}
    with pytest.raises(AgentError):
        rank.run_plan(inv, None, FakeRunner(fail_on={c["id"] for c in plan.items}), plan, engine_version="25.8", concurrency=2)


def test_rank_command_prints_the_plan_and_asks(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    inv = {**inventory([site(n) for n in range(12)]), "repo": {"name": "demo"}, "version_evidence": [],
           "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": 12}]}
    (out / "inventory.json").write_text(json.dumps(inv))
    runner = FakeRunner()
    runner.billing_note = lambda: "fake billing"
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    args = ["rank", str(tmp_path), "--out", str(out), "--engine-version", "25.8", "--batch-size", "4", "--max-budget-usd", "25"]

    dry = CliRunner().invoke(cli.app, args + ["--dry-run"], env={"COLUMNS": "220"})
    assert dry.exit_code == 0 and "12 distinct queries" in dry.output and "3 agent batches" in dry.output
    assert "Est. cost at API rates $0.36 to $0.72" in dry.output and "Limit: $25.00" in dry.output and not runner.prompts
    assert not (out / "agent_ledger.json").exists(), "--dry-run never spends and keeps no ledger"

    # within the budget: no question at all, whatever the number of batches
    ran = CliRunner().invoke(cli.app, args)
    assert ran.exit_code == 0, ran.output
    data = json.loads((out / "rank.json").read_text())
    assert len(data["candidates"]) == 3 and data["depth"] == "app" and len(data["batches"]) == 3 and len(runner.prompts) == 3
    ledger = json.loads((out / "agent_ledger.json").read_text())
    assert [(c["step"], c["items"], c["status"]) for c in ledger["runs"][-1]["calls"]] == [("rank", 4, "done")] * 3

    # again: every query was answered before, nothing is asked
    again = CliRunner().invoke(cli.app, args)
    assert again.exit_code == 0 and len(runner.prompts) == 3 and "12 answered before" in again.output
    assert len(json.loads((out / "rank.json").read_text())["candidates"]) == 3

    one = CliRunner().invoke(cli.app, args + ["--depth", "top", "--shortlist", "5", "--fresh"])       # debugging depth, asked again
    assert one.exit_code == 0 and len(json.loads((out / "rank.json").read_text())["shortlist"]) == 5
    assert CliRunner().invoke(cli.app, args + ["--depth", "deep"]).exit_code == 2
