"""ClickHouse locality (realdb/locality.py): the four statements counted on production, the advisor's states from them,
the sandbox's scaled granules and `codecop apply --trial`. No database: a fake reader stands in for the server."""

from __future__ import annotations

import pytest

from codecop import advisor_ch
from codecop.apply import trial as trial_mod
from codecop.engines.clickhouse import scaled_granularity, with_merge_settings
from codecop.realdb import DbError, Refused, check_statement, pull_settings
from codecop.realdb import locality as L
from codecop.writecost import settings_of as _wc

WC = _wc(None)

COLS = [{"name": n, "type": t} for n, t in (("tenant_id", "String"), ("ts", "DateTime"), ("user_id", "UInt32"), ("trace_id", "String"),
                                            ("status", "UInt16"), ("latency_ms", "UInt32"), ("body", "String"))]
TABLE = {"database": "prod", "name": "events", "engine": "MergeTree", "partition_key": "toYYYYMM(ts)", "sorting_key": "tenant_id, ts",
         "create_sql": "CREATE TABLE prod.events (...) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant_id, ts)",
         "rows": 4_000_000, "parts": 4, "partitions": 2, "columns": COLS,
         "partition_parts": {"ids": ["202611", "202610"], "parts": [2, 2], "rows": [2_000_000, 2_000_000], "marks": [246, 246],
                             "last_modified": [1_764_460_800, 1_761_955_200]}}
CATALOG = {"connections": {"clickhouse": {"engine": "clickhouse", "version": "26.6.8.7", "tables": [TABLE]}}}


def _plan(*stmts):
    return {"table": "events", "statements": [{"ref": f"query_log:{i}", "weight": w, "filters": f, "measured": {}} for i, (w, f) in enumerate(stmts)]}


def _sugg(i, kind, ed, refs, measurable=False):
    return {"id": f"TS-{i:03d}", "fingerprint": f"fp{i}", "kind": kind, "table": "events", "ddl": ["ALTER TABLE events ADD ..."],
            "serves": [{"statement": r, "weight": 100 - i} for r in refs], "read_gain": {"load_share": 0.5},
            "engine_detail": {**ed, "measurable": measurable}}


EQ = [{"column": "tenant_id", "op": "eq"}, {"column": "user_id", "op": "eq"}, {"column": "ts", "op": "range"}]
DOC = {"tables": [_plan((900, EQ), (800, [{"column": "trace_id", "op": "eq"}]), (700, [{"column": "tenant_id", "op": "eq"}, {"column": "latency_ms", "op": "range"}]),
                        (600, [{"column": "body", "op": "like_infix"}]))],
       "table_suggestions": [
           _sugg(1, "skip_index", {"column": "user_id", "expr": "user_id", "type": "bloom_filter(0.01)", "operators": ["eq"], "granularities": [1, 4]}, ["query_log:0"]),
           _sugg(2, "skip_index", {"column": "trace_id", "expr": "trace_id", "type": "bloom_filter(0.01)", "operators": ["eq"]}, ["query_log:1"]),
           _sugg(3, "skip_index", {"column": "latency_ms", "expr": "latency_ms", "type": "minmax", "operators": ["range"]}, ["query_log:2"]),
           _sugg(4, "skip_index", {"column": "body", "expr": "body", "type": "ngrambf_v1(3, 10240, 3, 0)", "operators": ["like_infix"]}, ["query_log:3"]),
           _sugg(5, "projection", {"order_by": ["tenant_id", "user_id", "ts"]}, ["query_log:0"]),
           _sugg(6, "projection", {"order_by": ["tenant_id", "latency_ms"]}, ["query_log:2"]),
           _sugg(7, "skip_index", {"column": "ts", "expr": "ts", "type": "minmax", "operators": ["range"]}, ["query_log:0"], measurable=True),
           _sugg(8, "skip_index", {"column": "status", "expr": "status", "type": "set(100)", "operators": ["eq"]}, ["query_log:0"]),
       ]}


def test_every_statement_is_a_single_read_with_identifiers_from_the_catalog_only():
    for sid in L.KINDS:
        for form in ("exact", "offset"):
            st = L.build(sid, database="prod", table="events", time_column="ts", key=["tenant_id"], column="user_id", old=["tenant_id"],
                         new=["tenant_id", "user_id"], form=form)
            check_statement(st)
            assert "@" not in st.sql and "`prod`.`events`" in st.sql
            assert ("_part_granule_offset" in st.sql) == (form == "exact")
            assert "{rows_per_mark:UInt32}" in st.sql or form == "exact"
    with pytest.raises(DbError):
        L.build("ch.locality.skip_eq", database="prod", table="events; DROP TABLE x", time_column="ts", column="user_id")
    with pytest.raises(DbError):
        L.build("ch.locality.skip_eq", database="prod", table="events", time_column="ts", column="a`b")
    check_statement(L.PARTS)
    check_statement(L.COST)
    check_statement(L.TRIAL_COMPARE)


def test_requests_are_the_advisors_candidates_that_can_be_counted_heaviest_first():
    reqs, aside = L.requests(DOC, CATALOG, L.DEFAULTS)
    by = {r["suggestion"]: r for r in reqs}
    assert [r["suggestion"] for r in reqs] == sorted(by, key=lambda s: -by[s]["weight"])
    assert by["TS-001"]["statement_id"] == "ch.locality.skip_eq" and by["TS-001"]["key"] == ["tenant_id"]
    assert by["TS-001"]["window_hours"] == 168 and "assumed" in by["TS-001"]["window_basis"]
    assert by["TS-002"]["key"] == [] and by["TS-002"]["window_hours"] == 0
    assert by["TS-003"]["statement_id"] == "ch.locality.skip_range"
    assert by["TS-008"]["statement_id"] == "ch.locality.skip_eq_ranked"
    assert by["TS-005"]["statement_id"] == "ch.locality.key_order" and by["TS-005"]["old"] == ["tenant_id"] and by["TS-005"]["new"] == ["tenant_id", "user_id"]
    assert "TS-007" not in by                         # the sandbox judges it (the column is the time column)
    why = {a["suggestion"]: a["reason"] for a in aside}
    assert why["TS-004"] == "like"                    # LIKE is not counted
    assert why["TS-006"] == "range_in_new_key"        # (tenant, latency > ?): rows per prefix would miss the gain
    assert by["TS-001"]["form"] == "exact"


def test_parts_are_chosen_inside_the_row_budget_newest_first_or_spread():
    parts = [{"part": "a", "partition_id": "2", "rows": 3, "max_t": 100}, {"part": "b", "partition_id": "2", "rows": 5, "max_t": 90},
             {"part": "c", "partition_id": "1", "rows": 4, "max_t": 50}, {"part": "d", "partition_id": "1", "rows": 9, "max_t": 40}]
    names, how = L.choose_parts(parts, 8, 0)
    assert names == ["a", "c"] and how["rows"] == 7 and how["cut"]          # the newest of each partition first
    names, how = L.choose_parts(parts, 100, 30 / 3600)                     # a window reaching back 30 s from 100
    assert names == ["a", "b"] and not how["cut"]
    assert L.choose_parts(parts, 2, 0)[0] == []


def test_a_statement_opens_at_most_parts_per_statement_parts_and_says_what_cut_it():
    """Key_order statements over many small parts can be refused by a limit far inside the row cap. Memory and time grow with the parts a statement opens (on a local server: thousands of tiny parts
    take several times the memory of the same rows in a few parts)."""
    parts = [{"part": f"p{i}", "partition_id": str(i % 5), "rows": 200, "max_t": 10_000 - i} for i in range(2000)]
    names, how = L.choose_parts(parts, 5_000_000, 0, L.DEFAULTS["locality_parts_per_statement"])
    assert len(names) == 256 and how["rows"] == 51_200 and how["cut"] and "locality_parts_per_statement (256)" in how["cut_by"]
    assert len(L.choose_parts(parts, 5_000_000, 0)[0]) == 2000, "without the cap, rows alone decide"
    names, how = L.choose_parts(parts[:100], 5_000_000, 0, 256)
    assert len(names) == 100 and not how["cut"] and "cut_by" not in how


@pytest.mark.parametrize("error,named", [
    ("Code: 241. DB::Exception: Memory limit (for query) exceeded: would use 1.00 GiB, maximum: 953.67 MiB. (MEMORY_LIMIT_EXCEEDED)",
     "a limit stopped it: max_memory_usage (1,000,000,000)"),
    ("Code: 241. DB::Exception: (total) memory limit exceeded: would use 30 GiB (MEMORY_LIMIT_EXCEEDED)", "a limit stopped it: the server's own memory limit"),
    ("Code: 159. DB::Exception: Timeout exceeded: elapsed 60.1 seconds, maximum: 60. (TIMEOUT_EXCEEDED)", "a limit stopped it: max_execution_time (60)"),
    ("Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting) exceeded, max rows: 1.76 million (TOO_MANY_ROWS)",
     "a limit stopped it: max_rows_to_read (30,000,000)"),
    ("Code: 307. DB::Exception: Limit for rows or bytes to read exceeded, max bytes: 8.00 GB (TOO_MANY_BYTES)",
     "a limit stopped it: max_bytes_to_read (8,000,000,000)"),
    ("Code: 396. DB::Exception: Limit for result exceeded, max rows: 1.00 thousand (TOO_MANY_ROWS_OR_BYTES)", "a limit stopped it: max_result_rows (1,000)"),
    ("Code: 168. DB::Exception: AST is too big. Maximum: 50000. (TOO_BIG_AST)", "a limit stopped it: max_ast_elements / max_ast_depth"),
    ("Code: 62. DB::Exception: Max query size exceeded: 262145 bytes (SYNTAX_ERROR)", "a limit stopped it: max_query_size"),
    ("Code: 497. DB::Exception: user: Not enough privileges (ACCESS_DENIED)", "the server refused it (ACCESS_DENIED)"),
])
def test_a_refusal_names_the_limit_that_stopped_it_and_the_value_sent(error, named):
    from codecop.realdb.clickhouse import refusal_reason
    assert refusal_reason(error, L.LOCALITY_LIMITS) == named
    assert "db" not in refusal_reason(error) and "user:" not in refusal_reason(error)


@pytest.mark.sandbox
@pytest.mark.parametrize("version", ["25.8", "26.6"])
def test_key_order_over_two_thousand_small_parts_is_answered_inside_its_memory_cap(version):
    """2,000 parts of 200 rows (merges stopped), a projection candidate's key_order through run(). A local server's
    memory per part is lower than a busy server's, so the cap here is scaled down with it (300 MB for 1 GB): every part in one statement is refused and named; the default parts
    per statement is answered."""
    from codecop.engines import find_runtime
    from codecop.engines.base import SandboxError
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.realdb import Audit, Connection, Secret, open_reader
    try:
        find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    with ClickHouseSandbox(version) as sb:
        sb.execute("CREATE DATABASE prod")
        sb.execute("CREATE TABLE prod.events (tenant_id String, ts DateTime, user_id UInt32, status UInt16) ENGINE = MergeTree "
                   "PARTITION BY toYYYYMMDD(ts) ORDER BY (tenant_id, ts) SETTINGS parts_to_throw_insert = 100000, parts_to_delay_insert = 100000")
        sb.execute("SYSTEM STOP MERGES prod.events")
        sb.execute("INSERT INTO prod.events SELECT concat('t', toString(cityHash64(number) % 20)), toDateTime('2026-11-01 00:00:00') + number, "
                   "cityHash64(number, 3) % 100000, 200 FROM numbers(400000)",
                   settings={"max_insert_block_size": 200, "min_insert_block_size_rows": 0, "min_insert_block_size_bytes": 0,
                             "max_block_size": 200, "max_threads": 1})
        assert sb.rows("SELECT count() AS n FROM system.parts WHERE active AND table = 'events'")[0]["n"] in (2000, "2000")
        version_full = sb.rows("SELECT version() AS v")[0]["v"]
        cols = [{"name": n, "type": t} for n, t in (("tenant_id", "String"), ("ts", "DateTime"), ("user_id", "UInt32"), ("status", "UInt16"))]
        table = {**TABLE, "partition_key": "toYYYYMMDD(ts)", "rows": 400_000, "parts": 2000, "partitions": 5, "columns": cols,
                 "create_sql": "CREATE TABLE prod.events (...) ENGINE = MergeTree PARTITION BY toYYYYMMDD(ts) ORDER BY (tenant_id, ts)"}
        table.pop("partition_parts")
        catalog = {"connections": {"clickhouse": {"engine": "clickhouse", "version": version_full, "tables": [table]}}}
        doc = {"tables": [_plan((900, EQ))], "table_suggestions": [_sugg(5, "projection", {"order_by": ["tenant_id", "user_id", "ts"]}, ["query_log:0"])]}
        conn = Connection("clickhouse", "clickhouse", "127.0.0.1", sb.port, "default", Secret(""), "prod", False, "test")
        got = {}
        for cap in (100_000, None):
            db_pull = {"limits": {"ch.locality": {"memory_bytes": 300_000_000}}, "locality_log_wait_s": 1}
            if cap:
                db_pull["locality_parts_per_statement"] = cap
            s = pull_settings({"db_pull": db_pull})
            with open_reader(conn, Audit(None, conn), settings=s) as reader:
                got[cap] = L.run(reader, doc, catalog, s)["results"][0]
        before, after = got[100_000], got[None]
        assert before["statement_id"] == "ch.locality.key_order" and before["status"] == "refused", before
        assert before["reason"] == "a limit stopped it: max_memory_usage (300,000,000), over 2000 part(s) of 400,000 rows"
        assert after["status"] == "answered" and after["parts"]["parts"] == 256 and after["parts"]["cut_by"], after


def test_answers_read_as_ratios_with_their_spread_and_floor_and_nothing_else_is_kept():
    res = {"status": "answered", "statement_id": "ch.locality.skip_eq", "index_type": "bloom_filter(0.01)",
           "answer": L._clean({"granules": 500, "rows_scanned": 4_000_000, "probes": 6, "key_granules": ["10", "10", "10", "10", "10", "10"],
                               "index_granules": [1, 1, 2, 2, 10, 10], "set_granules": [10] * 6, "needed_granules": [1, 1, 2, 2, 9, 9],
                               "distinct_per_granule": [3.0, 7.5], "secret": "tenant-acme"})}
    assert "secret" not in res["answer"]
    r = L.read(res, draws=3)
    assert r["before"] == 60 and r["floor"] == pytest.approx(24 / 60, abs=1e-4)
    assert r["ratio"] == pytest.approx((26 + 0.01 * 34) / 60, abs=1e-3)
    assert r["spread"]["draws"] == [pytest.approx(0.109, abs=1e-3), pytest.approx(0.208, abs=1e-3), 1.0]
    ranked = {"status": "answered", "statement_id": "ch.locality.skip_eq_ranked", "index_type": "set(100)",
              "answer": {"probes": 4, "key_granules": [4, 4, 4, 4], "index_granules": [4, 4, 1, 1], "set_granules": [4, 4, 1, 1],
                         "needed_granules": [4, 4, 1, 1], "value_rank": [1, 1, 2, 2], "value_share": [0.9, 0.9, 0.1, 0.1]}}
    r = L.read(ranked)
    assert [x["ratio"] for x in r["by_rank"]] == [1.0, 0.25] and r["spread"]["over"] == "value ranks"
    minmax_eq = {**res, "index_type": "minmax"}
    r = L.read(minmax_eq)
    assert r["ratio"] is None and r["floor"] is not None          # not simulated: the floor only
    agg = {"status": "answered", "statement_id": "ch.locality.key_order", "aggregating": True,
           "answer": {"probes": 2, "parts": 4, "parts_in_scope": 2, "present_granules": [10, 10], "new_granules": [1.5, 1.5]}}
    assert L.read(agg)["ratio"] == 0.2                            # one granule a part in scope


class FakeReader:
    """Answers like the server: parts, then each statement; refuses statement ids in `refuse`."""

    def __init__(self, refuse=(), dry_run=False):
        self.sent, self.refuse, self.dry_run, self.extra_settings = [], set(refuse), dry_run, {}

    def run_statement(self, st, params):
        self.sent.append((st, params, dict(self.extra_settings)))
        if self.dry_run:
            return []
        if st.id == "ch.locality.parts":
            return [{"part": f"p{i}", "partition_id": "202611", "rows": 1_000_000, "marks": 123, "max_t": 1000 - i, "modified": 1000 - i} for i in range(4)]
        if st.id == "ch.locality.cost":
            return [{"query_id": q, "cpu_us": 1_500_000, "memory": 10, "read_rows": 3, "ms": 1} for q in params["ids"]]
        if st.id in self.refuse:
            raise Refused("Code: 497. Not enough privileges (ACCESS_DENIED)")
        return [{"granules": 10, "probes": 2, "key_granules": [5, 5], "index_granules": [1, 1], "set_granules": [5, 5],
                 "needed_granules": [1, 1], "present_granules": [5, 5], "new_granules": [1, 1], "parts": 4, "parts_in_scope": 4}]


def test_run_keeps_inside_its_budgets_and_a_refusal_is_not_judged(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    s = pull_settings({"db_pull": {"locality_max_statements": 3, "locality_rows_per_statement": 2_500_000}})
    reader = FakeReader(refuse={"ch.locality.skip_range"})
    doc = L.run(reader, DOC, CATALOG, s)
    status = {r["suggestion"]: r["status"] for r in doc["results"]}
    assert sum(1 for v in status.values() if v in ("answered", "refused")) == 3
    assert "over_budget" in status.values()
    refused = next(r for r in doc["results"] if r["status"] == "refused")
    assert refused["reason"] == "the server refused it (ACCESS_DENIED)"
    sent = [(st, p, x) for st, p, x in reader.sent if st.id.startswith("ch.locality.skip") or st.id == "ch.locality.key_order"]
    assert all(len(p["parts"]) == 2 and x["query_id"].startswith("codecop-locality-") for _, p, x in sent)     # 2 x 1 M rows fit 2.5 M
    # the cap: every pass of the statement over 2 M rows of parts, the draws' re-reads, a margin; never the 30 M default
    assert all(2_000_000 * len(L.SCANS[st.id]) < st.limits.rows_to_read <= 2_000_000 * (len(L.SCANS[st.id]) + 1) * 1.1 + L.ROWS_SLACK
               and st.limits.threads == 2 for st, _, _ in sent)
    answered = [r for r in doc["results"] if r["status"] == "answered"]
    assert all(r["cost"]["cpu_s_server"] == 1.5 and "query_id_local" not in r["cost"] for r in answered)
    assert doc["spent"]["cpu_s_server"] == 1.5 * len(answered)
    # a CPU budget stops the plan too (wall time x threads, or the server's own figure)
    dry = L.run(FakeReader(dry_run=True), DOC, CATALOG, pull_settings({"db_pull": {"locality_cpu_seconds_total": 1}}))
    assert [r["status"] for r in dry["results"]].count("planned") == 1 and dry["dry_run"]


def _prod(ratio, floor, **more):
    return {"status": "answered", "ratio": ratio, "floor": floor, "spread": {"draws": [ratio]}, "probes": 63, **more}


def _ic(ratio):
    return {"measured": True, "insert_time_ratio": ratio, "storage_ratio": 1.01, "parts_ratio": 1.0}


@pytest.mark.parametrize("prod, rec, state, reason", [
    (_prod(0.95, 0.97), None, "nothing_to_gain", "production_floor"),
    (_prod(0.95, 0.5), None, "blocked", "no_variant_reads_less"),
    (_prod(0.1, 0.05), {"statements": [], "insert_cost": _ic(1.05)}, "blocked", "measured_on_production"),
    (_prod(0.1, 0.05), {"statements": [], "insert_cost": _ic(3.0)}, "blocked", "fix_costs_inserts"),
    (_prod(0.1, 0.05), {"statements": []}, "not_judged", "insert_cost_not_measured"),
    (_prod(0.1, 0.05), None, "not_judged", "bench_not_run"),
])
def test_a_skip_index_counted_on_production_is_judged_but_never_fixed_by_itself(prod, rec, state, reason):
    s = _sugg(1, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": prod}, ["q"])
    s["serves"][0]["finding"] = "AB-001"
    out = advisor_ch.judge(s, rec, advisor_ch.settings_of(None), WC)
    assert (out["state"], out["reason"]) == (state, reason)
    assert out["state"] != "fixed"
    assert out["evidence"]["basis"] == "production_simulation"
    if reason == "measured_on_production":
        assert out["words"] == "Read side measured on production (simulated), insert side verified"
        assert advisor_ch.VERDICT_OF[reason] == "measured_on_production"


def test_a_trial_on_one_partition_makes_it_fixed_and_no_production_answer_leaves_it_not_judged():
    s = _sugg(1, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": _prod(0.1, 0.05),
                                "production_trial": {"status": "answered", "ratio": 0.4, "runs_trial": 50, "runs_neighbour": 60}}, ["q"])
    out = advisor_ch.judge(s, {"statements": [], "insert_cost": _ic(1.05)}, advisor_ch.settings_of(None), WC)
    assert (out["state"], out["reason"], out["evidence"]["basis"]) == ("fixed", "verified", "production_trial")
    s = _sugg(1, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": {"status": "over_budget", "reason": "budget"},
                                "locality_basis": "unknown"}, ["q"])
    rec = {"statements": [{"finding": "AB-1", "serves": True, "weight": 1, "verdict": "win", "results_match": True,
                           "typical": {"before": {"read_bytes": 100}, "after": {"read_bytes": 10, "ok": True}}}]}
    out = advisor_ch.judge(s, rec, advisor_ch.settings_of(None), WC)
    assert out["reason"] == "skip_index_locality_unknown" and out["evidence"]["production"]["status"] == "over_budget"


def _key_rec(marks_after, bytes_after=90):
    return {"granularity": {"index_granularity": 82, "rows_per_mark_real": 8192, "share": 0.01, "floor_hit": False},
            "insert_cost": _ic(1.05),
            "statements": [{"finding": "AB-1", "serves": True, "weight": 1, "verdict": "no_change", "results_match": True, "engine_used": True,
                            "typical": {"before": {"read_bytes": 100, "selected_marks": 100},
                                        "after": {"read_bytes": bytes_after, "selected_marks": marks_after, "ok": True}}}]}


def test_key_order_is_judged_on_marks_with_production_counts_as_a_second_opinion():
    cfg = advisor_ch.settings_of(None)
    s = _sugg(5, "ordering_key", {"new_key": ["tenant_id", "user_id"], "production": _prod(0.06, None)}, ["q"])
    out = advisor_ch.judge(s, _key_rec(6), cfg, WC)        # bytes x0.9 (no win on bytes), marks x0.06: verified on marks
    assert (out["state"], out["reason"]) == ("fixed", "verified")
    assert out["evidence"]["judged_on"] == "selected_marks" and out["evidence"]["read_ratio_bytes"] == 0.9
    s["engine_detail"]["production"] = _prod(0.5, None)
    out = advisor_ch.judge(s, _key_rec(6), cfg, WC)
    assert (out["state"], out["reason"]) == ("not_judged", "production_counts_disagree")
    assert out["evidence"]["sandbox_ratio"] == 0.06 and out["evidence"]["production_ratio"] == 0.5
    # without scaled granules the sandbox's bytes judge, as before
    rec = _key_rec(6)
    rec.pop("granularity")
    s["engine_detail"].pop("production")
    assert advisor_ch.judge(s, rec, cfg, WC)["reason"] == "no_variant_reads_less"


def test_sandbox_granules_are_scaled_to_production_and_a_copy_keeps_them():
    got = scaled_granularity("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a", 8192, 0.01)
    assert got["index_granularity"] == 82 and got["index_granularity_bytes"] == 104858 and not got["floor_hit"]
    assert scaled_granularity("x", 8192, 0.001)["index_granularity"] == 64          # the floor
    assert scaled_granularity("x", 8192, 1.0) is None
    sql = with_merge_settings("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a SETTINGS index_granularity = 8192, x = 1",
                              {"index_granularity": 82, "index_granularity_bytes": 1024})
    assert "index_granularity = 82" in sql and "index_granularity_bytes = 1024," in sql and "x = 1" in sql
    assert with_merge_settings("CREATE TABLE t AS s ENGINE = MergeTree ORDER BY b", {"index_granularity": 82}).endswith("SETTINGS index_granularity = 82")


def test_a_literal_time_window_is_read_from_the_statement():
    assert advisor_ch.window_hours("WHERE ts >= now() - INTERVAL 7 DAY AND x = 1") == 168
    assert advisor_ch.window_hours("WHERE ts >= subtractDays(now(), 30)") == 720
    assert advisor_ch.window_hours("WHERE ts >= now() - INTERVAL ? DAY") is None


def test_the_trial_is_text_with_add_materialize_in_one_partition_compare_and_drop():
    s = _sugg(1, "skip_index", {"index": "codecop_adv_user_id_bloom_filter", "expr": "user_id", "type": "bloom_filter(0.01)",
                                "granularities": [1], "setup_s_sandbox": 2.0}, ["shape:123"])
    s["serves"][0]["sql_from"] = "query_log"
    s["outcome"] = {"reason": "measured_on_production"}
    s["size"] = {"bytes_sandbox": 1_000_000, "table_bytes_sandbox": 10_000_000}
    TABLE["bytes_on_disk"] = 400_000_000
    t = trial_mod.plan(s, {"table_suggestions": [s]}, CATALOG)
    text = trial_mod.text(t)
    assert "ADD INDEX codecop_adv_user_id_bloom_filter user_id TYPE bloom_filter(0.01) GRANULARITY 1;" in text
    assert "MATERIALIZE INDEX codecop_adv_user_id_bloom_filter IN PARTITION ID '202610'" in text       # the closed partition
    assert "--trial-compare TS-001" in text and "-- ALTER TABLE prod.events DROP INDEX" in text
    assert t["estimate"]["seconds"] == 40.0 and t["hashes"] == ["123"]
    assert trial_mod.chosen({"table_suggestions": [s]}, []) == [s]


# ---- caps that hold on every type and size ----------------------------------------------------------------------------

TYPES_UNDER_TEST = {"ts64": "DateTime64(3, 'UTC')", "d": "Date", "d32": "Date32", "dt": "DateTime", "amount": "Decimal(18, 4)",
             "nts": "Nullable(DateTime64(6, 'UTC'))", "lcd": "LowCardinality(Nullable(Date))", "latency_ms": "UInt32"}


@pytest.mark.sandbox
@pytest.mark.parametrize("version", ["25.8", "26.6"])
def test_every_statement_runs_under_its_cap_on_a_real_server_on_every_type_and_size(version):
    """Refusals a cap could cause, reproduced: tables of 6, 130 and 200,000 rows; every statement shape with
    the cap run() sends; skip_range on each time, date and decimal type and their wrappers. None refused; the server's
    read_rows within 2x of the plan's estimate."""
    from dataclasses import replace

    from codecop.engines import find_runtime
    from codecop.engines.base import SandboxError
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.realdb import Audit, Connection, Secret, open_reader
    try:
        find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    cols = ", ".join(f"{n} {t}" for n, t in TYPES_UNDER_TEST.items())
    with ClickHouseSandbox(version) as sb:
        sb.execute("CREATE DATABASE prod")
        for name, rows, inserts in (("tiny", 6, 1), ("small", 130, 2), ("mid", 200_000, 3)):
            sb.execute(f"CREATE TABLE prod.{name} (tenant_id String, ts DateTime, user_id UInt32, status UInt16, {cols}) ENGINE = MergeTree "
                       "PARTITION BY toYYYYMM(ts) ORDER BY (tenant_id, ts)", settings={"allow_suspicious_low_cardinality_types": 1})
            for i in range(inserts):
                sb.execute(f"INSERT INTO prod.{name} SELECT concat('t', toString(cityHash64(number, {i}) % 20)), "
                           f"toDateTime('2026-11-01 00:00:00') + cityHash64(number, {i}, 2) % (29 * 86400) AS t, cityHash64(number, {i}, 3) % 100000, "
                           "if(number % 50 = 0, 500, 200), toDateTime64(t, 3, 'UTC'), toDate(t), toDate32(t), t, toDecimal64(number % 997, 4), "
                           f"if(number % 7 = 0, NULL, toDateTime64(t, 6, 'UTC')), if(number % 5 = 0, NULL, toDate(t)), number % 5000 FROM numbers({rows // inserts})")
        conn = Connection("clickhouse", "clickhouse", "127.0.0.1", sb.port, "default", Secret(""), "prod", False, "test")
        audit = Audit(None, conn)
        with open_reader(conn, audit) as reader:
            v = reader.run("ch.check.server")[0]["version"]
            shapes = [("ch.locality.skip_eq", dict(column="user_id", index_type="bloom_filter(0.01)", index_granularity=1, set_values=0)),
                      ("ch.locality.skip_eq_ranked", dict(column="status", index_type="set(100)", index_granularity=1, set_values=100)),
                      ("ch.locality.key_order", dict(new=["tenant_id", "user_id"], new_granule_rows=8192))]
            shapes += [("ch.locality.skip_range", dict(column=c, index_type="minmax")) for c in TYPES_UNDER_TEST]
            for name in ("tiny", "small", "mid"):
                parts = reader.run_statement(L.PARTS, {"db": "prod", "table": name, "max_parts": 100})
                for wh in (0, 24):
                    for sid, extra in shapes:
                        for key in ([], ["tenant_id"]):
                            req = {"statement_id": sid, "database": "prod", "table_name": name, "time_column": "ts", "window_hours": wh,
                                   "form": L.granule_form(v), "version": v, "time_in_partition": True, "rows_per_mark": 8192,
                                   "index_granularity_table": 8192, **extra, ("old" if sid == "ch.locality.key_order" else "key"): key}
                            chosen, how = L.choose_parts(parts, 5_000_000, wh)
                            p = L.params_of(req, chosen, L.DEFAULTS, 1)
                            plan = L.planned_cost(how["rows"], L.DEFAULTS, req, p)
                            st = L.statement_of(req)
                            reader.run_statement(replace(st, limits=replace(st.limits, rows_to_read=plan["rows_limit"])), p)
                            got = audit.entries[-1]["read_rows"]
                            assert got <= plan["rows_limit"] and (name == "tiny" or 0.5 <= got / plan["rows_read"] <= 2), (name, sid, key, wh, got, plan)

def test_the_cap_counts_every_pass_the_draws_reread_and_the_estimate_the_likely_ones():
    """Statements refused by our own max_rows_to_read (rows x 3 x 1.2) when the cap left out passes. skip_eq_ranked and
    skip_range read their parts four times, 26.x re-reads the drawn rows' granules (lazy materialization), a 6-row table
    adds the rows of system.one. Measured on 24.8, 25.8, 26.6: 168 shapes each, none over this cap, the
    estimate within 2x of the server's read_rows."""
    base = {"time_column": "ts", "window_hours": 0, "rows_per_mark": 8192, "index_granularity_table": 8192, "version": "26.6.8.7"}
    for sid, passes in (("ch.locality.skip_eq", 3), ("ch.locality.skip_eq_ranked", 4), ("ch.locality.skip_range", 4), ("ch.locality.key_order", 3)):
        c = L.planned_cost(2_000_000, L.DEFAULTS, {**base, "statement_id": sid}, {"window_s": 0, "probes": 63, "keys": 15})
        assert c["passes"] == passes and c["rows_limit"] > 2_000_000 * passes * 1.1
    tiny = L.planned_cost(6, L.DEFAULTS, {**base, "statement_id": "ch.locality.skip_eq_ranked"}, {"window_s": 0, "keys": 15})
    assert tiny["rows_limit"] >= 6 * 4 + 5 + 100          # 23 rows read on 25.8 (3 passes + 5 of system.one), 29 on 26.6
    # the estimate: the newest time comes from the partition's min-max when the time column cuts the parts; a pass
    # bounded by the window reads about half; 26.x re-reads the draws (63 granules here)
    old = L.planned_cost(2_000_000, L.DEFAULTS, {**base, "statement_id": "ch.locality.skip_eq", "version": "25.8.1",
                                                 "time_in_partition": True}, {"window_s": 86400, "probes": 63})
    assert old["rows_read"] == 3_000_000                  # 25.8 reads a little less
    new = L.planned_cost(2_000_000, L.DEFAULTS, {**base, "statement_id": "ch.locality.skip_eq"}, {"window_s": 0, "probes": 63})
    assert new["rows_read"] == 6_000_000 + 63 * 8192     # no partition time, no window, 26.6 reads several times more


@pytest.mark.parametrize("typ", ["DateTime64(3, 'UTC')", "Nullable(DateTime64(6, 'UTC'))", "Date", "Date32", "DateTime", "DateTime('UTC')",
                                 "Decimal(18, 4)", "Decimal64(4)", "LowCardinality(Nullable(Date))", "Nullable(Decimal(9, 2))", "UInt32", "Float64"])
def test_a_range_is_simulated_on_time_decimal_and_wrapped_columns(typ):
    """quantilesTDigest refuses DateTime64, Date32 and Decimal (refused on 24.8, 25.8, 26.6): the range statement
    compares the column as Float64, which every one of these converts to in order. Run on each type."""
    st = L.build("ch.locality.skip_range", database="prod", table="events", time_column="ts", key=["tenant_id"], column="at")
    assert "quantilesTDigest(0.999, 0.99, 0.9)(toFloat64(`at`))" in st.sql and "max(toFloat64(`at`))" in st.sql and "`at` >=" not in st.sql
    check_statement(st)
    t = {**TABLE, "columns": COLS + [{"name": "at", "type": typ}]}
    doc = {"tables": [_plan((900, [{"column": "tenant_id", "op": "eq"}, {"column": "at", "op": "range"}]))],
           "table_suggestions": [_sugg(1, "skip_index", {"column": "at", "expr": "at", "type": "minmax", "operators": ["range"]}, ["query_log:0"])]}
    reqs, aside = L.requests(doc, {"connections": {"c": {"engine": "clickhouse", "version": "26.6", "tables": [t]}}}, L.DEFAULTS)
    assert [r["statement_id"] for r in reqs] == ["ch.locality.skip_range"] and not aside
    assert not L.NUMERIC.match("String") and not L.NUMERIC.match("LowCardinality(String)")


def _table(name, rows, db="prod"):
    return {**TABLE, "name": name, "database": db, "rows": rows,
            "create_sql": TABLE["create_sql"].replace("prod.events", f"{db}.{name}")}


def _many(n_big=6, per_table=40):
    """A table set of more than 200 candidates: big tables with light and heavy load, small tables whose statements
    carry a join's whole load (a run can spend its statements there)."""
    tables, plans, suggs, i = [], [], [], 0
    sizes = [("tiny", 6, 10 ** 12), ("t130", 130, 10 ** 12)] + [(f"big{k}", 4_000_000 * (k + 1), 10 ** 9 * (k + 1)) for k in range(n_big)]
    for name, rows, load in sizes:
        tables.append(_table(name, rows))
        stmts = []
        for j in range(per_table // 2):
            stmts.append({"ref": f"{name}:{j}", "weight": load // (j + 1), "measured": {},
                          "filters": [{"column": "tenant_id", "op": "eq"}, {"column": "user_id" if j % 2 else "trace_id", "op": "eq"}]})
        plans.append({"table": name, "statements": stmts})
        for j in range(per_table // 2):
            col = "user_id" if j % 2 else "trace_id"
            i += 1
            suggs.append({"id": f"TS-{i:03d}", "fingerprint": f"fp-{name}-{j}-i", "kind": "skip_index", "table": name, "ddl": [f"ADD INDEX i{j}"],
                          "serves": [{"statement": f"{name}:{j}", "weight": load // (j + 1)}], "read_gain": {"load_share": 1.0},
                          "engine_detail": {"column": col, "expr": col, "type": "bloom_filter(0.01)", "operators": ["eq"],
                                            "granularities": [1 + j], "measurable": False}})
            i += 1
            suggs.append({"id": f"TS-{i:03d}", "fingerprint": f"fp-{name}-{j}-p", "kind": "projection", "table": name, "ddl": [f"ADD PROJECTION p{j}"],
                          "serves": [{"statement": f"{name}:{j}", "weight": load // (j + 1)}], "read_gain": {"load_share": 1.0},
                          "engine_detail": {"order_by": ["tenant_id", col, f"c{j}"]}})
    return {"tables": plans, "table_suggestions": suggs}, {"connections": {"c": {"engine": "clickhouse", "version": "26.6.8.7", "tables": tables}}}


def test_the_budget_goes_to_the_most_valuable_candidates_and_small_tables_cost_no_statement(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    doc, cat = _many()
    assert len(doc["table_suggestions"]) >= 200
    reader = FakeReader()
    out = L.run(reader, doc, cat, pull_settings({"db_pull": {"locality_max_statements": 24}}))
    sent = [st.id for st, _, _ in reader.sent if st.id not in ("ch.locality.parts", "ch.locality.cost")]
    assert len(sent) == 24
    small = [r for r in out["results"] if r["table"] in ("tiny", "t130")]
    assert len(small) == 80 and all(r["status"] == "nothing_to_gain" and "locality_min_table_rows" in r["reason"] for r in small)
    assert not any(p["table"] in ("tiny", "t130") for st, p, _ in reader.sent if st.id == "ch.locality.parts")
    answered = [r for r in out["results"] if r["status"] == "answered" and not r.get("shared_with")]
    skipped = [r for r in out["results"] if r["status"] == "over_budget"]
    # value = load of the statements served x table rows: every one answered is worth at least every one not sent
    rows = {t["name"]: t["rows"] for t in cat["connections"]["c"]["tables"]}
    value = {s["id"]: sum(sv["weight"] for sv in s["serves"]) * rows[s["table"]] for s in doc["table_suggestions"]}
    assert len(answered) == 24 and skipped
    assert min(value[r["suggestion"]] for r in answered) >= max(value[r["suggestion"]] for r in skipped)
    assert answered[0]["table"] == "big5"
    assert L.DEFAULTS["locality_max_statements"] == 200 and L.DEFAULTS["locality_min_table_rows"] == 4 * 8192


def test_candidates_that_need_the_same_count_share_one_statement(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    t = {**TABLE, "partition_parts": {**TABLE["partition_parts"], "marks": [250, 250]}}       # 8000 rows a mark: a re-key's own granules
    cat = {"connections": {"c": {"engine": "clickhouse", "version": "26.6.8.7", "tables": [t]}}}
    doc = {"tables": [_plan((900, EQ))], "table_suggestions": [
        _sugg(1, "ordering_key", {"new_key": ["tenant_id", "user_id", "ts"]}, ["query_log:0"]),
        _sugg(2, "projection", {"order_by": ["tenant_id", "user_id", "status"]}, ["query_log:0"]),
        _sugg(3, "skip_index", {"column": "user_id", "expr": "user_id", "type": "bloom_filter(0.01)", "operators": ["eq"]}, ["query_log:0"]),
        _sugg(4, "skip_index", {"column": "user_id", "expr": "user_id", "type": "minmax", "operators": ["eq"]}, ["query_log:0"])]}
    reader = FakeReader()
    out = L.run(reader, doc, cat, pull_settings(None))
    sent = [st.id for st, _, _ in reader.sent if st.id not in ("ch.locality.parts", "ch.locality.cost")]
    assert sorted(sent) == ["ch.locality.key_order", "ch.locality.skip_eq"]           # four candidates, two statements
    by = {r["suggestion"]: r for r in out["results"]}
    assert by["TS-002"]["shared_with"] == "TS-001" and "shared_with" not in by["TS-001"]
    assert by["TS-004"]["shared_with"] == "TS-003" and by["TS-004"]["status"] == "answered" and "cost" not in by["TS-004"]
    assert out["spent"]["statements"] == 2
    # a re-key's own granules (8000 rows a mark) from the count made at the table's 8192: parts in scope + rows / granule
    assert by["TS-001"]["sent_granule_rows"] == 8192 and by["TS-001"]["new_granule_rows"] == 8000
    res = {"status": "answered", "statement_id": "ch.locality.key_order", "sent_granule_rows": 8192, "new_granule_rows": 4096,
           "answer": {"probes": 1, "parts_in_scope": 2, "present_granules": [100], "new_granules": [12]}}
    assert L.read(res)["after"] == 2 + 10 * 2


def test_ids_stay_across_a_re_advise_and_every_production_result_joins_its_suggestion(monkeypatch, tmp_path):
    import copy
    import json
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    pulled = L.run(FakeReader(), DOC, CATALOG, pull_settings(None))
    (tmp_path / L.FILE).write_text(json.dumps(pulled))
    first = copy.deepcopy(DOC["table_suggestions"])
    reg = advisor_ch.keep_ids(first, None)
    assert [s["id"] for s in first] == [s["id"] for s in DOC["table_suggestions"]]
    # a later pull: more statements, so new candidates rank first and the old ones' positions move
    later = [_sugg(20 + k, "skip_index", {"column": "status", "expr": "status", "type": f"set({10 + k})", "operators": ["eq"]}, ["query_log:0"])
             for k in range(3)] + copy.deepcopy(DOC["table_suggestions"])
    # one projection's DDL changed after its pinned prefix: a new fingerprint, the same count
    proj = next(s for s in later if s["id"] == "TS-005")
    proj["fingerprint"], proj["engine_detail"]["order_by"] = "fp5-v2", ["tenant_id", "user_id", "latency_ms"]
    for s in later:
        s["id"] = None
    advisor_ch.keep_ids(later, {"table_suggestions": first, "id_registry": reg})
    ids = {s["fingerprint"]: s["id"] for s in later}
    assert all(ids[s["fingerprint"]] == s["id"] for s in first if s["fingerprint"] != "fp5")      # unchanged: same id
    assert sorted(ids[f"fp{20 + k}"] for k in range(3)) == ["TS-009", "TS-010", "TS-011"] and ids["fp5-v2"] == "TS-012"
    facts = type("F", (), {"out_dir": tmp_path, "catalog": CATALOG})()
    advisor_ch.attach_production(later, facts, advisor_ch.settings_of(None), DOC["tables"])
    counted = {r["fingerprint"] for r in pulled["results"]}
    joined = {s["fingerprint"] for s in later if s["engine_detail"].get("production")}
    assert counted - {"fp5"} <= joined and "fp5-v2" in joined
    assert next(s for s in later if s["fingerprint"] == "fp5-v2")["engine_detail"]["production"]["joined_by"] == "count_key"


def _exact(ratio):
    return _prod(ratio, None, granule_basis="exact (the server's own granule numbers)")


def test_exact_production_counts_carry_the_read_side_when_the_sandbox_only_proved_the_same_rows():
    """Measured locally (8 M rows, a projection on (tenant_id, user_id)): the true ratio x0.075, the exact count x0.070; a sandbox
    at 1% agrees (x0.063), at 0.1% with its granules at the floor x0.32, with 20 parts as well x0.86. Production's exact count carries the read side; never fixed by itself."""
    cfg = advisor_ch.settings_of(None)
    rec = _key_rec(95)                                     # sandbox marks x0.95: no gain on generated data at the floor
    rec["granularity"]["floor_hit"] = True
    rec["statements"][0]["engine_used"] = True
    s = _sugg(5, "projection", {"order_by": ["tenant_id", "user_id"], "production": _exact(0.086)}, ["q"])
    out = advisor_ch.judge(s, rec, cfg, WC)
    assert (out["state"], out["reason"]) == ("blocked", "measured_on_production")
    ev = out["evidence"]
    assert ev["basis"] == "production_counts_sandbox_rows" and ev["sandbox_ratio"] == 0.95 and ev["production_ratio"] == 0.086
    assert "same_rows" in ev["verified_where"] and "sandbox_granularity_floor" in ev["why_they_may_differ"]
    # the same rows not shown on the sandbox: nothing to stand on
    rec["statements"][0]["results_match"] = None
    assert advisor_ch.judge(s, rec, cfg, WC)["reason"] == "production_counts_disagree"
    # an estimate (a server before 25.8, wide rows) is not exact: not judged, as before
    s["engine_detail"]["production"] = {**_exact(0.086), "estimate": True}
    rec["statements"][0]["results_match"] = True
    assert advisor_ch.judge(s, rec, cfg, WC)["reason"] == "production_counts_disagree"
    # both read less, by different amounts: the sandbox's verified win stands, production's size beside it
    s2 = _sugg(5, "ordering_key", {"new_key": ["tenant_id", "user_id"], "production": _exact(0.086)}, ["q"])
    out = advisor_ch.judge(s2, _key_rec(60), cfg, WC)
    assert (out["state"], out["reason"]) == ("fixed", "verified") and out["evidence"]["production_ratio"] == 0.086
    # production's exact count says no gain where the sandbox saw one: not a win
    s2["engine_detail"]["production"] = _exact(0.97)
    assert advisor_ch.judge(s2, _key_rec(6), cfg, WC)["reason"] == "no_variant_reads_less"
    # a table too small for any index: nothing to gain, said without a statement
    s3 = _sugg(9, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": {"status": "nothing_to_gain", "reason": "6 rows"}}, ["q"])
    assert (advisor_ch.judge(s3, None, cfg, WC)["state"], advisor_ch.judge(s3, None, cfg, WC)["reason"]) == ("nothing_to_gain", "table_too_small")
