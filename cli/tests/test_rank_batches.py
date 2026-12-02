"""Rank depths and batches, with a fake agent: no agent CLI, no network."""

import threading

import pytest

from codecop import coverage, rank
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


