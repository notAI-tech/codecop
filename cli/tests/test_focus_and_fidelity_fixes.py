"""Defects in agent selection, a focused rank that
replaced the ranking, a date generated for a numeric column, a read-nothing "fix", and a benchmark that did not fit
the sandbox's memory."""

from __future__ import annotations

import pytest


# ---- every agent-calling step resolves the agent the same way ----------------------------------------------------------


# ---- a focused rank adds to the ranking ----------------------------------------------------------------------------------


# ---- a day generated for a numeric column ------------------------------------------------------------------------------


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


# ---- no volume outlives its sandbox ------------------------------------------------------------------------------------

def _runtime():
    from codecop.engines.base import SandboxError, find_runtime
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime")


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


