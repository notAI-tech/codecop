"""Why a ranked query was not fixed: one of four states, a reason code, and the numbers behind it (blockers.py).

Every reason path has a test here. Some shapes are modelled on open-source projects (on PostgreSQL and ClickHouse); the values are small and synthetic.
"""

import json
from pathlib import Path

from codecop import blockers, bench, report
from codecop.engines.base import Measurement

S = blockers.settings_of(None)


def base(**kw) -> dict:
    return {"ok": True, "read_rows": 100_000, "read_bytes": 10_000_000, "result_rows": 10, "memory_bytes": 1_000_000, "explain": "", **kw}


def var(verdict: str, rows=100_000, size=10_000_000, *, same=True, match=True, compared="rows, ignoring order", kind="rewrite", sql="", reason="",
        ok=True, result_rows=10, memory=1_000_000) -> dict:
    return {"kind": kind, "verdict": verdict, "same_results": same, "results_match": match if ok else None, "compared": compared, "sql": sql,
            "reason": reason, "var": {"ok": ok, "read_rows": rows, "read_bytes": size, "result_rows": result_rows, "memory_bytes": memory,
                                      "error": "" if ok else reason}}


CAND = {"finding": "Q-001", "id": "a1", "tables": ["events"], "baseline_sql": "SELECT count() FROM events WHERE status = 1"}


def judge(record: dict, variants: list[dict], engine: str = "clickhouse", cand: dict = CAND, access=(), rows=None, floors=(0, 0), load=None,
          definitions=None) -> dict:
    return blockers.candidate_outcome(engine, cand, record, variants, list(access), rows or {}, definitions or {}, S, floors, load)


# ---- fixed ------------------------------------------------------------------------------------------------------------


# ---- could not be judged ------------------------------------------------------------------------------------------------


def test_variants_that_all_failed_leave_the_query_not_judged():
    setup = var("failed", ok=False, kind="projection",
                reason="setup failed: Code: 344. DB::Exception: ADD PROJECTION is not supported in ReplacingMergeTree (SUPPORT_IS_DISABLED)")
    o = judge({"baseline": base()}, [setup])
    assert (o["state"], o["reason"]) == ("not_judged", "sandbox_could_not_run")
    assert o["evidence"]["stage"] == "variant_setup" and o["evidence"]["error_classes"] == ["clickhouse:344:SUPPORT_IS_DISABLED"]
    ran = judge({"baseline": base()}, [var("failed", ok=False, reason="Code: 241. DB::Exception: Memory limit exceeded (MEMORY_LIMIT_EXCEEDED)")])
    assert ran["evidence"]["stage"] == "variant"


def test_a_variant_that_reads_less_without_shown_sameness_is_not_judged():
    o = judge({"baseline": base()}, [var("mixed", rows=10_000, size=1_000_000, match=None,
                                         compared="not compared: the baseline returned different rows when it was run a second time, so ...")])
    assert (o["state"], o["reason"]) == ("not_judged", "sameness_not_shown") and o["evidence"]["why"] == "baseline_not_repeatable"
    empty = judge({"baseline": base(result_rows=0)}, [var("mixed", rows=10_000, size=1_000_000, result_rows=0)])
    assert empty["reason"] == "sameness_not_shown" and empty["evidence"]["why"] == "baseline_returned_nothing"


def test_cheap_in_a_sandbox_unlike_production_is_not_judged():
    o = judge({"baseline": base(read_rows=50, read_bytes=8192), "fidelity": {"grade": "off", "ratios": {"rows_read": 0.01}}},
              [var("no_change", rows=50, size=8192)], "postgres", floors=(131_072, 200))
    assert (o["state"], o["reason"]) == ("not_judged", "sandbox_unlike_production") and o["evidence"]["ratios"] == {"rows_read": 0.01}


# ---- nothing to gain -------------------------------------------------------------------------------------------------------


def test_sql_assembled_at_run_time_splits_by_what_the_run_knows_and_names_one_next_step():
    """`sql_assembled_at_run_time` is five reasons, each with its own next step, decided in a fixed order."""
    fixed = {"id": "f", "sql": "SELECT " + "a, " * 1000 + "b FROM t", "resolution": "constant"}
    templ = {"id": "t", "sql": "SELECT a FROM t WHERE «where» " + "x" * 3000, "resolution": "template"}
    wrapper = {"id": "w", "sql": "", "resolution": "parameter"}
    gate = {"reason": "shape_differs", "detail": "the runnable text normalises to another shape"}

    def reason(site, **kw):
        kw.setdefault("sql_cut", 1800)
        kw.setdefault("pulled", False)
        return blockers.assembled_reason(site, **kw)

    assert reason(fixed, gate=gate) == ("assembled_shape_rejected", {"gate": gate}), "the gate's output comes first and is kept"
    assert reason(wrapper)[0] == "sql_from_outside_code"
    assert reason(fixed) == ("sql_too_long_for_agent", {"sql_chars": len(fixed["sql"]), "cut_at": 1800}), "fixed text the prompt cut"
    assert reason(fixed, sql_cut=60_000)[0] == "assembled_needs_pull", "once the prompt shows all of it, it is not the cut"
    assert reason(templ)[0] == "assembled_needs_pull", "a template with run-time parts is not 'too long': its text is not known"
    seen = reason(templ, pulled=True, window_hours=22.3, unlocated={"shapes": 4, "read_bytes": 10}, likely=1)
    assert seen == ("assembled_not_seen", {"window_hours": 22.3, "unlocated_on_its_tables": {"shapes": 4, "read_bytes": 10}, "likely_matches": 1,
                                           "sql_chars": len(templ["sql"]), "cut_at": 1800})
    for r in blockers.ASSEMBLED:
        o = blockers.rejection_outcome({"id": "x", "code": "unresolved_sql"}, None, S, assembled=(r, {}))
        assert (o["state"], o["reason"], o["evidence"]["next_step"]) == ("not_judged", r, blockers.NEXT_STEP[r])
    assert set(blockers.NEXT_STEP) == set(blockers.ASSEMBLED) and blockers.LEGACY_ASSEMBLED not in blockers.REASONS["not_judged"]
    from codecop import report
    assert all(blockers.NEXT_STEP[r] in report.NEXT_STEP_LABEL and r in report.REASON_LABEL for r in blockers.ASSEMBLED)


# ---- blocked -----------------------------------------------------------------------------------------------------------------


def test_only_a_fix_that_changes_results_or_returned_others_blocks():
    """Rewrites that by design return other rows, and indexes that returned other rows, block; nothing else does."""
    o = judge({"baseline": base()}, [var("mixed", rows=9_000, size=900_000, same=False, match=None, compared=bench.BY_DESIGN),
                                      var("rejected", match=False)])
    assert (o["state"], o["reason"]) == ("blocked", "fix_changes_results") and o["evidence"]["rows_ratio"] == 0.09
    d = judge({"baseline": base()}, [var("rejected", match=False, result_rows=7, kind="index")])
    assert (d["reason"], d["evidence"]["kind"], d["evidence"]["variant_result_rows"], d["evidence"]["compared"]) == ("fix_results_differ", "index", 7, "rows")


def test_a_count_that_counts_every_row_it_reads_is_no_problem():
    """A page's total reads every row it counts: no fix returns the number reading fewer. One that throws rows away does not."""
    cand = {**CAND, "baseline_sql": "SELECT count(t.id) FROM t WHERE TRUE"}
    scan = {"node": "Index Only Scan", "relation": "t", "rows": 9_900, "removed": 0, "loops": 1}
    rec = {"baseline": base(read_rows=9_900, result_rows=1, scans=[scan])}
    assert judge(rec, [], engine="postgres", cand=cand, rows={"t": 9_900})["state"] == "nothing_to_gain"
    rec = {"baseline": base(read_rows=9_900, result_rows=1, scans=[{**scan, "node": "Seq Scan", "removed": 9_800}])}
    assert judge(rec, [], engine="postgres", cand=cand, rows={"t": 9_900})["state"] == "blocked"


def test_cheap_per_run_heavy_in_total_is_blocked():
    """Queries the agent sets aside as cheap can carry a measured share of all bytes read."""
    load = {"match": "exact", "share_of_read_bytes": 0.042, "read_bytes": 4_200_000_000, "executions": 90_000}
    o = blockers.rejection_outcome({"id": "x", "code": "already_cheap"}, load, S)
    assert (o["state"], o["reason"], o["from"]) == ("blocked", "heavy_by_count", "measured") and o["evidence"]["share_of_read_bytes"] == 0.042
    assert o["blockers"] == [{"code": "heavy_by_count", "table": None, "read": {"share_of_read_bytes": 0.042, "read_bytes": 4_200_000_000,
                                                                                "executions": 90_000, "threshold": 0.01},
                              "from": "measured", "removed_by": ["application"]}]
    assert blockers.rejection_outcome({"id": "x", "code": "duplicate"}, load, S)["reason"] == "same_as_another", "only a cheap claim turns"
    none = blockers.rejection_outcome({"id": "x", "code": "other", "detail": "No cheaper form: returns every row it reads"}, load, S)
    assert (none["state"], none["reason"]) == ("nothing_to_gain", "no_cheaper_form"), "'none exists' is an answer, not a problem"
    assert blockers.rejection_outcome({"id": "x", "code": "small_table"}, {**load, "match": "likely"}, S)["reason"] == "small_table", "a likely match is no load"
    light = blockers.rejection_outcome({"id": "x", "code": "small_table"}, {**load, "share_of_read_bytes": 0.002}, S)
    assert light["reason"] == "small_table"
    tuned = blockers.rejection_outcome({"id": "x", "code": "small_table"}, {**load, "share_of_read_bytes": 0.002},
                                       blockers.settings_of({"heavy_share_of_read_bytes": 0.001}))
    assert tuned["reason"] == "heavy_by_count", "the threshold is a setting"
    measured = judge({"baseline": base(read_rows=8192, selected_marks=1, total_marks=9)}, [var("no_change", rows=8192)], load=load)
    assert (measured["state"], measured["reason"]) == ("blocked", "heavy_by_count")


# ---- table-level evidence ------------------------------------------------------------------------------------------------------

EXPLAIN = """Expression ((Project names + Projection))
  Join (JOIN FillRightFirst)
    Filter
      ReadFromMergeTree (default.events)
      Indexes:
        MinMax
          Condition: true
          Parts: 24/24
          Granules: 240/240
        Partition
          Condition: true
          Parts: 24/24
          Granules: 240/240
        PrimaryKey
          Keys:
            tenant_id
            created_at
          Condition: true
          Parts: 24/24
          Granules: 230/240
          Search Algorithm: generic exclusion search
        Ranges: 24
    Expression
      ReadFromMergeTree (default.users)
        Indexes:
          PrimaryKey
            Keys:
              id
            Condition: true
            Parts: 2/2
            Granules: 12/12
          Skip
            Name: idx_status
            Description: set GRANULARITY 1
            Parts: 2/2
            Granules: 11/12"""


def test_explain_indexes_is_read_per_table():
    reads = blockers.ch_reads(EXPLAIN)
    assert reads["events"] == {"granules": [230, 240], "parts": [24, 24], "partition_parts": [24, 24]}
    assert reads["users"] == {"granules": [11, 12], "parts": [2, 2], "partition_parts": None}, "the last index step is what is read"
    assert blockers.ch_reads("") == {} and blockers.ch_reads("ReadFromMergeTree (default.t)\nExpression") == {}


def test_clickhouse_blockers_come_from_the_key_the_explain_and_final():
    events = {"table": "events", "engine": "ReplacingMergeTree", "order_by": ["tenant_id", "created_at"], "partition_by": "toYYYYMM(created_at)",
              "filters": [{"column": "status", "op": "eq", "key": "none"}, {"column": "created_at", "op": "range", "key": "skipped"}]}
    users = {"table": "users", "engine": "MergeTree", "order_by": ["id"], "partition_by": "", "filters": []}
    cand = {**CAND, "tables": ["events", "users"],
            "baseline_sql": "SELECT u.name, count() FROM events AS e FINAL JOIN users u ON u.id = e.user_id WHERE e.status = 1 GROUP BY u.name"}
    no_final = var("rejected", match=False, sql="SELECT u.name, count() FROM events AS e JOIN users u ON u.id = e.user_id WHERE e.status = 1 GROUP BY u.name")
    defs = {"events": {"name": "events", "source": "real catalog"}, "users": {"name": "users", "inferred": True}}
    o = judge({"baseline": base(explain=EXPLAIN)}, [no_final], cand=cand, access=[events, users], definitions=defs)
    assert (o["state"], o["reason"]) == ("blocked", "fix_results_differ")
    by = {(b["code"], b["table"]): b for b in o["blockers"]}
    assert set(by) == {("key_not_usable", "events"), ("dedup_read_required", "events"), ("full_partition_range_read", "events"),
                       ("join_side_unfiltered", "users")}
    key = by[("key_not_usable", "events")]
    assert key["columns"] == ["status", "created_at"] and key["wanted_key_prefix"] == ["status", "created_at"] and key["key"] == ["tenant_id", "created_at"]
    assert key["read"] == {"granules_read": 230, "granules_total": 240, "share": 0.9583, "partition_parts_read": 24, "partition_parts_total": 24,
                           "parts_total": 24}
    assert key["definition"] == "real catalog" and key["removed_by"] == ["table_key", "projection", "index"]
    assert by[("dedup_read_required", "events")]["confirmed"] is True, "a variant without FINAL returned other rows"
    assert by[("join_side_unfiltered", "users")]["definition"] == "assembled"
    # the key serves the filter: no key blocker; a read under the threshold is not a whole read
    served = {**events, "filters": [{"column": "tenant_id", "op": "eq", "key": "used"}]}
    o2 = judge({"baseline": base(explain=EXPLAIN)}, [var("no_change")], cand=cand, access=[served, users], definitions=defs)
    assert ("key_not_usable", "events") not in {(b["code"], b["table"]) for b in o2["blockers"]}
    strict = blockers.candidate_outcome("clickhouse", cand, {"baseline": base(explain=EXPLAIN)}, [var("no_change")], [events, users], {}, defs,
                                        blockers.settings_of({"full_read_share": 0.99}))
    # full_read_share is a setting: a read under it is not a whole read, so no problem was measured (never "no fix yet")
    assert (strict["state"], strict["reason"]) == ("nothing_to_gain", "already_cheap_measured") and strict["evidence"]["no_excess"]


def test_postgres_blockers_come_from_the_plans_scan_nodes():
    """A Seq Scan that fetches every row of a table no index covers for the filtered columns names those columns."""
    feeds = {"table": "feeds", "engine": "postgres", "order_by": [], "partition_by": "", "indexes": [{"name": "feeds_pkey", "columns": ["id"]}],
             "filters": [{"column": "next_check_at", "op": "range", "key": "none"}, {"column": "disabled", "op": "eq", "key": "none"}]}
    scans = [{"node": "Seq Scan", "relation": "feeds", "rows": 200_000, "removed": 181_364, "loops": 1},
             {"node": "Index Scan", "relation": "users", "rows": 0, "loops": 0}]
    cand = {**CAND, "tables": ["feeds"], "baseline_sql": "SELECT id FROM feeds WHERE disabled IS FALSE AND next_check_at < now()"}
    o = judge({"baseline": base(read_rows=200_000, scans=scans)}, [var("rejected", match=False, kind="index")], "postgres", cand=cand,
              access=[feeds], rows={"feeds": 200_000})
    (b,) = o["blockers"]
    assert b["code"] == "key_not_usable" and b["indexes"] == ["feeds_pkey"] and b["wanted_key_prefix"] == ["disabled", "next_check_at"]
    assert b["read"] == {"rows_fetched": 200_000, "table_rows": 200_000, "share": 1.0, "nodes": ["Seq Scan"]}
    assert blockers.pg_reads(scans) == {"feeds": {"rows_fetched": 200_000, "nodes": ["Seq Scan"]}}, "a node that never ran read nothing"


def test_error_classes_carry_no_names_or_values():
    assert blockers.error_class("ERROR:  column \"tenant\" does not exist\nLINE 1: SELECT tenant") == "postgres:column ? does not exist"
    assert blockers.error_class("Code: 53. DB::Exception: Unsupported types to CAST AS Map") == "clickhouse:53"
    assert blockers.error_class("the load produced no rows: every generated row was rejected") == "load_produced_no_rows"
    assert blockers.error_class("the load kept 12 of 10,000 generated rows: a unique constraint") == "unique_key_kept_few_rows"
    assert blockers.error_class("statement did not finish within 180s") == "timeout" and blockers.error_class("") == "unknown"


# ---- the run: every ranked query, the roll-up, the report, old out dirs ----------------------------------------------------

def _candidate(n: int, tables: list[str], variants: list[dict]) -> dict:
    return {"finding": f"Q-{n:03d}", "id": f"s{n}", "title": f"query {n}", "severity": "high", "confidence": "high", "original_sql": "",
            "site": {"file": "app.py", "line": n, "symbol": "f", "same_sql_sites": 1}, "tables": tables, "params": {}, "causes": [],
            "baseline_sql": f"SELECT count() FROM {tables[0]} WHERE status = 1",
            "variants": [{"kind": "rewrite", "sql": f"SELECT count() FROM {tables[0]}", "setup_sql": [], "same_results": True, **v} for v in variants]}


def _record(finding: str, baseline: Measurement, verdicts: list[tuple[str, Measurement, bool | None]]) -> dict:
    return {"finding": finding, "baseline": baseline.to_dict(),
            "variants": [{"index": i, "kind": "rewrite", "verdict": v, "reason": "", "compared": "rows, ignoring order", "results_match": match,
                          "measurement": m.to_dict(), "storage_delta_bytes": 0} for i, (v, m, match) in enumerate(verdicts)]}


def _run():
    m = lambda **kw: Measurement(ok=True, **{"read_rows": 100_000, "read_bytes": 10_000_000, "result_rows": 5, "result_hash": "h", **kw})  # noqa: E731
    cands = [_candidate(1, ["events"], [{}]), _candidate(2, ["events"], [{}]), _candidate(3, ["missing"], [{}])]
    definition = "CREATE TABLE events (tenant_id UInt64, status UInt8, ts DateTime) ENGINE = MergeTree ORDER BY (tenant_id, ts)"
    rank = {"engine": "clickhouse", "engine_version": "25.8", "agent": {}, "depth": "top",
            "table_definitions": [{"name": "events", "create_sql": definition}], "candidates": cands,
            "batches": [{"index": 0, "status": "done"}, {"index": 1, "status": "skipped", "reason": "budget"}],
            "shortlist": [{"id": f"s{n}", "file": "app.py", "line": n, "batch": 0} for n in range(1, 8)] + [{"id": "s9", "file": "app.py", "line": 9, "batch": 1}],
            "rejected": [{"id": "s4", "code": "small_table", "detail": "lookup"}, {"id": "s5", "code": "unresolved_sql", "detail": ""},
                         {"id": "s6", "code": "other", "detail": "prose only"}]}
    explain = "ReadFromMergeTree (default.events)\nIndexes:\n  PrimaryKey\n    Keys:\n      tenant_id\n    Condition: true\n    Parts: 4/4\n    Granules: 12/12"
    bench_result = {"engine": "clickhouse", "realism": [], "scales": [{"fraction": 1.0,
                    "tables": [{"name": "events", "ok": True, "rows": 100_000}, {"name": "missing", "ok": False, "error": "no data profile for this table: left empty"}],
                    "findings": [_record("Q-001", m(), [("win", m(read_rows=10_000, read_bytes=1_000_000), True)]),
                                 _record("Q-002", m(explain=explain), [("no_change", m(), True)]),
                                 {"finding": "Q-003", "not_benchmarked": {"reason": "table_not_built", "tables": [
                                     {"table": "missing", "error": "no data profile for this table: left empty"}], "detail": "Not benchmarked"},
                                  "baseline": Measurement(ok=False, error="Not benchmarked").to_dict(), "variants": []}]}]}
    inventory = {"repo": {"name": "demo"}, "summary": {}, "tables": [], "entry_points": [], "call_sites": [
        {"id": f"s{n}", "file": "app.py", "line": n, "engine": "clickhouse", "statement": "select", "sql": "SELECT 1 FROM events",
         "sql_hash": "same" if n in (4, 10, 11) else f"h{n}", "tables": ["events"], "is_test": False, "role": "app", "flags": [],
         "resolution": "literal", "parse_ok": True, "origins": []} for n in list(range(1, 10)) + [10, 11]]}
    return rank, bench_result, inventory


def test_tables_with_measured_load_rank_first():
    def q(table: str, sites: int, load=None, sandbox=0) -> dict:
        return {"id": table, "finding": table, "sites": sites, "load_read_bytes": load, "sandbox_read_bytes": sandbox,
                "outcome": {"state": "blocked", "reason": "no_variant_reads_less", "blockers": [{"code": "key_not_usable", "table": table}]}}
    r = blockers.rollup([q("wide", 30, sandbox=9e9), q("light", 1, load=10), q("heavy", 1, load=10_000), q("small", 2)], S, 24)
    assert [t["table"] for t in r["tables"]] == ["heavy", "light", "wide", "small"]
    assert r["tables"][2]["measured_read_bytes"] is None and r["window_hours"] == 24


def test_an_old_out_dir_still_loads_and_an_old_findings_json_still_renders():
    rank, bench_result, inventory = _run()
    old_rank = {k: v for k, v in rank.items() if k not in ("batches", "shortlist")}
    data = report.build_findings(old_rank, None, None, None)
    assert {f["outcome"]["reason"] for f in data["findings"]} == {"bench_not_run"}
    assert data["outcomes"]["ranked"] == 6 and data["outcomes"]["unanswered"] == []
    # a findings.json written before outcomes existed: the page renders, and says the state is unknown
    current = report.build_findings(rank, {"tables": []}, bench_result, inventory)
    old = {k: v for k, v in current.items() if k != "outcomes"}
    old["findings"] = [{k: v for k, v in f.items() if k != "outcome"} for f in current["findings"]]
    old["rejected_by_agent"] = [{k: v for k, v in r.items() if k != "outcome"} for r in current["rejected_by_agent"]]
    page = report.render_html(old)
    assert "state unknown" in page and "Every ranked query" not in page
    assert blockers.rollup([{"id": "x", "outcome": None}], S)["unknown"] == 1


def test_the_bundle_schema_documents_every_code():
    schema = json.loads((Path(__file__).parents[2] / "schemas" / "run_bundle.schema.json").read_text())
    outcome = schema["$defs"]["outcome"]["properties"]
    assert outcome["state"]["enum"] == list(blockers.STATES)
    for state, reasons in blockers.REASONS.items():
        assert all(r in outcome["reason"]["description"] for r in reasons), state
    assert all(c in outcome["blockers"]["items"]["properties"]["code"]["description"] for c in blockers.BLOCKERS)
    assert schema["$defs"]["finding"]["properties"]["outcome"] == {"$ref": "#/$defs/outcome"}
    assert schema["properties"]["findings"]["properties"]["outcomes"] == {"$ref": "#/$defs/outcomes"}
    assert "outcome" not in schema["$defs"]["finding"].get("required", []), "older bundles stay valid"
