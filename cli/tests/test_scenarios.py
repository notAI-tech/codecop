"""Scenarios (codecop/scenarios.py, scenario_sql.py, scenario_bind.py, writecost.py): each rule with positives, negatives and
the false positives each rule avoids; the rule variants; the accounting; the four states; the insert-cost
rule; and what the bundle carries."""

import json
from pathlib import Path

from codecop import blockers, client, scenario_bind as B, scenario_sql as Q, scenarios as S, scenarios_view as V, writecost
from codecop.realdb.facts import Facts

ROOT = Path(__file__).parents[2]

EVENTS = ("CREATE TABLE events (tenant_id String, ts DateTime64(6), id String, kind LowCardinality(String), payload String, "
          "attrs Map(String, String), service_name String) ENGINE = ReplacingMergeTree ORDER BY (tenant_id, ts, id) PARTITION BY toYYYYMM(ts)")


def col(name, type_, rows=1_000_000, per_row=10):
    return {"name": name, "type": type_, "uncompressed_bytes": rows * per_row, "compressed_bytes": rows * per_row // 4}


def catalog(rows=1_000_000, payload_bytes=20_000, feeds=None, extra=None):
    cols = [col("tenant_id", "String", rows, 36), col("ts", "DateTime64(6)", rows, 8), col("id", "String", rows, 36),
            col("kind", "LowCardinality(String)", rows, 1), col("payload", "String", rows, payload_bytes),
            col("attrs", "Map(String, String)", rows, 200), col("service_name", "String", rows, 10)]
    t = {"database": "prod_x", "name": "events", "engine": "SharedReplacingMergeTree", "sorting_key": "tenant_id, ts, id",
         "partition_key": "toYYYYMM(ts)", "rows": rows, "uncompressed_bytes": sum(c["uncompressed_bytes"] for c in cols),
         "bytes_on_disk": rows * 100, "columns": cols, "create_sql": EVENTS.replace("CREATE TABLE events", "CREATE TABLE prod_x.events"),
         "feeds": feeds or [], "skip_indexes": [], "projections": []}
    return {"connections": {"clickhouse": {"engine": "clickhouse", "databases": [{"database": "prod_x"}], "tables": [t] + (extra or [])}}}


def shape(h, text, **kw):
    q = {"hash": h, "match": "none", "site_ids": [], "executions": 600, "read_bytes": 600 * 20_000_000, "rows_read_per_run": 1000,
         "rows_returned_per_run": 0.5, "bytes_read_per_run": 20_000_000, "tables": ["prod_x.events"], "aggregate": False}
    q.update(kw)
    return q


def facts_of(queries, texts, cat=None, window=10.0):
    total = sum(q["read_bytes"] for q in queries)
    match = {"engines": {"clickhouse": {"window_hours": window, "workload": {"read_bytes": total, "executions": 1}, "queries": queries,
                                        "sites": {}}}}
    workload = {"connections": {"c": {"engine": "clickhouse", "queries": [{"hash": h, "kind": "select", "text": t, "tables": ["prod_x.events"]}
                                                                           for h, t in texts.items()]}}}
    return Facts(cat or catalog(), match, {}, workload)


def code_site(sid, sql, symbol="List", file="app/repo.go", line=10, **kw):
    out = {"id": sid, "file": file, "line": line, "symbol": symbol, "statement": "select", "sql": sql, "engine": "clickhouse",
           "is_test": False, "role": "app", "tables": ["events"], "resolution": "literal", "origins": []}
    out.update(kw)
    return out


def inventory(*sites, tables=None):
    return {"call_sites": list(sites), "tables": tables if tables is not None else [
        {"name": "events", "engine": "ReplacingMergeTree", "order_by": "(tenant_id, ts, id)", "partition_by": "toYYYYMM(ts)",
         "columns": [{"name": n, "type": t} for n, t in (("tenant_id", "String"), ("ts", "DateTime64(6)"), ("id", "String"),
                                                         ("payload", "String"), ("attrs", "Map(String, String)"), ("service_name", "String"))]}]}


def rules(doc):
    return sorted({r for c in doc["candidates"] for r in c["rules"]})


EMPTY_SQL = "SELECT id, payload FROM prod_x.events FINAL WHERE tenant_id = ? AND ts >= ? AND ts < ? ORDER BY ts"
SPREAD = {"rows_read": [900, 1000, 3000], "bytes_read": [18_000_000, 20_000_000, 60_000_000], "rows_returned": [0, 0, 400]}


# ---- empty_reads ---------------------------------------------------------------------------------------------------

def test_empty_runs_fire_on_a_poll_that_mostly_returns_nothing_and_still_reads():
    f = facts_of([shape("h1", EMPTY_SQL, no_result_share=0.95, spread=SPREAD)], {"h1": EMPTY_SQL})
    doc = S.detect(inventory(), f, engine="clickhouse")
    [c] = [c for c in doc["candidates"] if c["scenario"] == "empty_reads"]
    ev = c["evidence"][0]
    assert ev["median_run_bytes"] == 18_000_000 and ev["median_basis"] == "median" and ev["no_result_share"] == 0.95
    assert ev["empty_runs_bytes_estimate"] == int(0.95 * 600 * 18_000_000) and "median run" in ev["estimate_assumption"]
    assert [x["change"] for x in c["changes"]] == ["filter_first_prewhere", "probe_before_wide_read", "narrow_columns", "skip_closed_buckets"]
    assert {x["change"]: x["proof"] for x in c["changes"]}["skip_closed_buckets"] == "evidence_only"
    assert c["statement"]["sql_from"] == "query_log" and c["statement"]["located"] == "none"


def test_empty_runs_need_every_threshold():
    for kw in ({"no_result_share": 0.5}, {"no_result_share": 0.95, "executions": 10}, {"no_result_share": 0.95, "spread": {**SPREAD, "bytes_read": [10, 10, 10]}}):
        q = shape("h1", EMPTY_SQL, **({"spread": SPREAD} | kw))
        f = facts_of([q], {"h1": EMPTY_SQL})
        assert "empty_runs" not in rules(S.detect(inventory(), f, engine="clickhouse")), kw
    # a setting moves the line
    f = facts_of([shape("h1", EMPTY_SQL, no_result_share=0.5, spread=SPREAD)], {"h1": EMPTY_SQL})
    assert "empty_runs" in rules(S.detect(inventory(), f, {"empty_min_share": 0.4}, engine="clickhouse"))


def test_filter_first_moves_only_sorting_key_predicates_and_only_under_final():
    info = Q.tables_from_inventory(inventory())["events"]
    sql = "SELECT id, payload FROM events FINAL WHERE tenant_id = {t:String} AND kind = 'a' AND ts >= {s:String} ORDER BY ts"
    got, _ = Q.prewhere_keys(sql, "clickhouse", info)
    assert "PREWHERE tenant_id = {t: String} AND ts >= {s: String}" in got and "WHERE kind = 'a'" in got
    assert Q.prewhere_keys(sql.replace(" FINAL", ""), "clickhouse", info) is None, "without FINAL ClickHouse moves it itself"
    assert Q.prewhere_keys("SELECT id FROM events FINAL PREWHERE tenant_id = 'x' WHERE kind = 'a'", "clickhouse", info) is None


def test_probe_first_reads_the_table_without_final_on_the_key_predicates():
    info = Q.tables_from_inventory(inventory())["events"]
    got, _ = Q.probe_first("SELECT id, payload FROM events FINAL WHERE tenant_id = {t:String} AND kind = 'a'", "clickhouse", info)
    assert "(SELECT COUNT(*) FROM (SELECT 1 FROM events WHERE tenant_id = {t: String} LIMIT 1)) > 0" in got


# ---- key_unusable ---------------------------------------------------------------------------------------------------

def run_code(sql, **kw):
    return S.detect(inventory(code_site("s1", sql, **kw)))


def test_a_key_column_inside_a_function_compared_with_a_parameter():
    doc = run_code("SELECT id FROM events WHERE toString(tenant_id) = toString({t:String}) AND ts >= now() - INTERVAL 1 DAY")
    [c] = [c for c in doc["candidates"] if "key_wrapped" in c["rules"]]
    assert c["evidence"][0]["column"] == "tenant_id" and c["evidence"][0]["unwrappable"] is True
    assert c["changes"][0] == {"change": "unwrap_key_column", "touches": "query", "proof": "sandbox"}
    info = Q.tables_from_inventory(inventory())["events"]
    got, _ = Q.unwrap_identity("SELECT id FROM events WHERE toString(tenant_id) = toString({t:String})", "clickhouse", info, set(S.settings_of(None)["key_safe_functions"]))
    assert "WHERE tenant_id = {t: String}" in got


def test_wrapped_key_negatives_a_constant_check_a_monotonic_function_and_a_column_outside_the_key():
    for sql in ("SELECT id FROM events WHERE length(tenant_id) = 64 AND ts >= now() - INTERVAL 1 DAY",     # a sanity check, not a lookup
                "SELECT id FROM events WHERE tenant_id = {t:String} AND toDate(ts) >= {d:Date}",          # the key sees through toDate
                "SELECT id FROM events WHERE lower(payload) = {p:String} AND ts >= now() - INTERVAL 1 DAY"):   # payload is in no key
        assert "key_wrapped" not in rules(run_code(sql)), sql
    doc = run_code("SELECT id FROM events WHERE lower(tenant_id) = {t:String} AND ts >= now() - INTERVAL 1 DAY")
    [c] = [c for c in doc["candidates"] if "key_wrapped" in c["rules"]]
    assert c["changes"][0]["change"] == "rewrite_wrapped_predicate" and c["proof"] == "needs_agent", "lower() changes the value"


def test_text_matching_is_not_the_rule_a_wrapper_in_a_string_or_comment_is_no_hit():
    sql = "SELECT id, 'toString(tenant_id) = x' AS note FROM events WHERE tenant_id = {t:String} AND ts >= now() - INTERVAL 1 DAY -- lower(tenant_id)"
    assert "key_wrapped" not in rules(run_code(sql))


def test_a_map_lookup_where_a_key_column_of_that_name_exists():
    tables = inventory()["tables"]
    tables[0]["order_by"] = "(service_name, tenant_id, ts, id)"
    doc = S.detect(inventory(code_site("s1", "SELECT id FROM events WHERE attrs['service.name'] = {s:String} AND ts >= {f:DateTime}"), tables=tables))
    [c] = [c for c in doc["candidates"] if "map_lookup" in c["rules"]]
    assert c["evidence"][0]["column"] == "service_name" and c["proof"] == "evidence_only", "equivalence is a data fact"
    doc = S.detect(inventory(code_site("s1", "SELECT id FROM events WHERE attrs['service.name'] = {s:String} AND ts >= {f:DateTime}")))
    assert "map_lookup" not in rules(doc), "service_name is in no key: not reported (setting map_lookup_requires_key_column)"


def test_no_time_bound_on_a_time_partitioned_table():
    doc = run_code("SELECT id, payload FROM events WHERE tenant_id = {t:String} AND id = {i:String}")
    [c] = [c for c in doc["candidates"] if "no_time_bound" in c["rules"]]
    assert c["evidence"][0]["time_columns"] == ["ts"] and c["changes"][0] == {"change": "add_time_bound", "touches": "query", "proof": "needs_agent"}
    assert "no_time_bound" not in rules(run_code("SELECT id FROM events WHERE tenant_id = {t:String} AND ts >= {f:DateTime}"))


def test_no_time_bound_negatives_a_run_time_filter_and_an_entity_lookup():
    # the bound may be in the run-time part: such hits were not useful
    assert "no_time_bound" not in rules(run_code("SELECT id FROM events WHERE tenant_id = {t:String} AND «filters»"))
    # a table not partitioned by time, keyed (trace_id, start): a lookup by one trace is bounded by the key
    tables = [{"name": "spans", "engine": "MergeTree", "order_by": "(trace_id, toUnixTimestamp(start))", "partition_by": "",
               "columns": [{"name": "trace_id", "type": "String"}, {"name": "start", "type": "DateTime"}]}]
    inv = inventory(code_site("s1", "SELECT min(start) FROM spans WHERE trace_id = {t:String}", tables=["spans"]), tables=tables)
    assert "no_time_bound" not in rules(S.detect(inv))
    # the same key under a scope column (a tenant) reads the tenant's whole range: reported
    tables[0]["order_by"] = "(tenant_id, toUnixTimestamp(start))"
    tables[0]["columns"].append({"name": "tenant_id", "type": "String"})
    inv = inventory(code_site("s1", "SELECT count() FROM spans WHERE tenant_id = {t:String}", tables=["spans"]), tables=tables)
    assert "no_time_bound" in rules(S.detect(inv))


def test_no_time_bound_drops_a_small_table_when_the_catalog_says_so_and_skips_tooling():
    f = facts_of([], {}, catalog(rows=5_000))
    assert "no_time_bound" not in rules(S.detect(inventory(code_site("s1", "SELECT id FROM events WHERE tenant_id = {t:String}")), f, engine="clickhouse"))
    assert "no_time_bound" not in rules(run_code("SELECT id FROM events WHERE tenant_id = {t:String}", role="tooling"))


def test_reads_far_above_returns_from_the_pull_with_table_variants():
    sql = "SELECT id FROM prod_x.events WHERE tenant_id = ? AND kind = ?"
    q = shape("h2", sql, rows_read_per_run=500_000, rows_returned_per_run=20, selected_marks_per_run=400, no_result_share=0.0)
    doc = S.detect(inventory(), facts_of([q], {"h2": sql}), engine="clickhouse")
    [c] = [c for c in doc["candidates"] if "reads_far_above_returns" in c["rules"]]
    assert {x["change"] for x in c["changes"]} >= {"skip_index", "projection", "sorting_key"}
    agg = shape("h3", sql, rows_read_per_run=500_000, rows_returned_per_run=20, selected_marks_per_run=400, aggregate=True)
    assert "reads_far_above_returns" not in rules(S.detect(inventory(), facts_of([agg], {"h3": sql}), engine="clickhouse"))


def test_table_variants_target_the_filter_the_key_does_not_serve():
    cand = {"finding": "Q-001", "tables": ["events"], "baseline_sql": "SELECT id FROM events WHERE tenant_id = {t:String} AND kind = {k:String}"}
    rank = {"table_definitions": [{"name": "events", "create_sql": EVENTS}]}
    c = {"fingerprint": "scn_x", "statement": {"engine": "clickhouse"}, "evidence": [{"rule": "reads_far_above_returns", "table": "events"}],
         "changes": [{"change": k, "proof": "sandbox"} for k in ("skip_index", "projection", "sorting_key")]}
    tables = Q.tables_from_inventory(inventory())
    tables["events"].columns["kind"] = "LowCardinality(String)"
    got = B.variants_for(c, cand, tables, rank, None, S.settings_of(None))
    kinds = [v["kind"] for v in got]
    assert kinds == ["skip_index", "projection", "ordering_key"] and all(v["table_level"] for v in got)
    assert "ADD INDEX codecop_scn_kind kind TYPE bloom_filter(0.01)" in got[0]["setup_sql"][0]
    assert "ORDER BY (tenant_id, kind)" in got[1]["setup_sql"][0]
    assert got[2]["setup_sql"][0].startswith("CREATE TABLE events__codecop_rk AS events ENGINE = ReplacingMergeTree") and "events__codecop_rk" in got[2]["sql"]


# ---- heavy_columns ---------------------------------------------------------------------------------------------------

def test_wide_columns_read_for_every_row_of_a_page():
    f = facts_of([], {}, catalog())
    inv = inventory(code_site("s1", "SELECT id, payload FROM events FINAL WHERE tenant_id = {t:String} AND ts >= {f:DateTime} ORDER BY ts DESC LIMIT 50"))
    [c] = [c for c in S.detect(inv, f, engine="clickhouse")["candidates"] if c["scenario"] == "heavy_columns"]
    assert c["evidence"][0]["wide_columns"] == ["payload"] and c["evidence"][0]["sized_by"] == ["measured"]
    info = Q.tables_from_catalog(f, "clickhouse")["events"]
    got, _ = Q.late_materialize("SELECT id, payload FROM events FINAL WHERE tenant_id = {t:String} ORDER BY ts DESC LIMIT 50", "clickhouse", info)
    assert "(tenant_id, ts, id) IN (SELECT tenant_id, ts, id FROM events FINAL WHERE tenant_id = {t: String} ORDER BY ts DESC LIMIT 50)" in got


def test_wide_column_negatives_narrow_measured_rows_no_page_a_star_in_a_subquery_and_a_row_store():
    f = facts_of([], {}, catalog(payload_bytes=100))
    inv = inventory(code_site("s1", "SELECT id, payload FROM events WHERE tenant_id = {t:String} ORDER BY ts LIMIT 50"))
    assert "wide_before_limit" not in rules(S.detect(inv, f, engine="clickhouse")), "the catalog says payload is narrow"
    assert "wide_before_limit" not in rules(run_code("SELECT id, payload FROM events WHERE tenant_id = {t:String} ORDER BY ts"))
    assert "wide_before_limit" not in rules(run_code("SELECT id, payload FROM events WHERE tenant_id = {t:String} ORDER BY ts LIMIT 1"))
    # SELECT * on a wide table is often not real (the star sat in a subquery the engine prunes)
    assert "wide_before_limit" not in rules(run_code("SELECT id FROM (SELECT * FROM events WHERE tenant_id = {t:String}) ORDER BY id LIMIT 10"))
    assert "wide_before_limit" not in rules(run_code("SELECT id, payload FROM events WHERE tenant_id = $1 ORDER BY ts LIMIT 50", engine="postgres"))
    assert not Q.tables_from_inventory(inventory())["events"].wide("request_id", 1024)[0], "an id is never a payload"


def view(name, target, select):
    return {"database": "prod_x", "name": name, "engine": "MaterializedView", "rows": 0,
            "create_sql": f"CREATE MATERIALIZED VIEW prod_x.{name} TO prod_x.{target} (`tenant_id` String) AS {select}", "columns": []}


def narrow(rows):
    return {"database": "prod_x", "name": "events_narrow", "engine": "SharedReplacingMergeTree", "sorting_key": "tenant_id, ts, id",
            "partition_key": "", "rows": rows, "columns": [col("tenant_id", "String"), col("ts", "DateTime64(6)"), col("id", "String")],
            "create_sql": "CREATE TABLE prod_x.events_narrow (tenant_id String, ts DateTime64(6), id String) ENGINE = SharedReplacingMergeTree ORDER BY (tenant_id, ts, id)"}


def test_a_narrow_copy_is_evidence_only_unless_the_catalog_shows_every_check():
    sql = "SELECT id, ts FROM events WHERE tenant_id = {t:String} AND ts >= {f:DateTime}"
    inv = inventory(code_site("s1", sql))
    keep = "SELECT tenant_id, ts, id FROM prod_x.events"
    f = facts_of([], {}, catalog(feeds=["prod_x.events_mv"], extra=[view("events_mv", "events_narrow", keep), narrow(400_000)]))
    [c] = [c for c in S.detect(inv, f, engine="clickhouse")["candidates"] if "narrow_copy" in c["rules"]]
    ev = c["evidence"][0]
    assert ev["copy"] == "events_narrow" and ev["not_verified"] == ["complete_copy"] and c["proof"] == "evidence_only"
    f = facts_of([], {}, catalog(feeds=["prod_x.events_mv"], extra=[view("events_mv", "events_narrow", keep), narrow(1_000_000)]))
    [c] = [c for c in S.detect(inv, f, engine="clickhouse")["candidates"] if "narrow_copy" in c["rules"]]
    assert c["evidence"][0]["not_verified"] == [] and c["proof"] == "sandbox"
    filtered = keep + " WHERE kind = 'a'"
    f = facts_of([], {}, catalog(feeds=["prod_x.events_mv"], extra=[view("events_mv", "events_narrow", filtered), narrow(1_000_000)]))
    [c] = [c for c in S.detect(inv, f, engine="clickhouse")["candidates"] if "narrow_copy" in c["rules"]]
    assert "keeps_every_row" in c["evidence"][0]["not_verified"] and c["proof"] == "evidence_only"


# ---- count_page --------------------------------------------------------------------------------------------------

def test_a_count_next_to_a_page_in_one_function():
    count = code_site("c1", "SELECT count() FROM events WHERE tenant_id = {t:String} AND kind = {k:String}", line=10)
    page = code_site("p1", "SELECT id, ts FROM events WHERE tenant_id = {t:String} AND kind = {k:String} ORDER BY ts LIMIT 50 OFFSET {o:UInt32}", line=20)
    doc = S.detect(inventory(count, page))
    [c] = [c for c in doc["candidates"] if c["scenario"] == "count_page"]
    assert c["evidence"][0]["page_line"] == 20 and {x["change"]: x["proof"] for x in c["changes"]} == {"count_over_window": "evidence_only", "totals_optional": "trade_off"}


def test_count_page_negatives_other_functions_statistics_counts_a_lookup_and_a_small_table():
    page = code_site("p1", "SELECT id FROM events WHERE tenant_id = {t:String} ORDER BY ts LIMIT 50", line=20)
    other = code_site("c1", "SELECT count() FROM events WHERE tenant_id = {t:String}", symbol="Count")
    assert not S.detect(inventory(other, page))["candidates"] or "count_next_to_page" not in rules(S.detect(inventory(other, page)))
    stats = code_site("c1", "SELECT count(), count(DISTINCT id) FROM events WHERE tenant_id = {t:String}")
    assert "count_next_to_page" not in rules(S.detect(inventory(stats, page)))
    lookup = code_site("p2", "SELECT id FROM events WHERE tenant_id = {t:String} ORDER BY ts LIMIT 1", line=30)
    count = code_site("c1", "SELECT count() FROM events WHERE tenant_id = {t:String}")
    assert "count_next_to_page" not in rules(S.detect(inventory(count, lookup)))
    f = facts_of([], {}, catalog(rows=2_000))
    assert "count_next_to_page" not in rules(S.detect(inventory(count, page), f, engine="clickhouse"))
    assert "count_next_to_page" in rules(S.detect(inventory(count, page), f, {"count_page_min_table_rows": 1000}, engine="clickhouse"))


def test_a_count_over_a_sorted_subquery_drops_the_order_and_a_run_time_inner_query_needs_the_agent():
    doc = run_code("SELECT count() FROM (SELECT id FROM events WHERE tenant_id = {t:String} ORDER BY ts)")
    [c] = [c for c in doc["candidates"] if "count_over_sorted_subquery" in c["rules"]]
    assert c["changes"][0]["proof"] == "sandbox"
    got, _ = Q.count_without_inner_order("SELECT count() FROM (SELECT id FROM events WHERE tenant_id = {t:String} ORDER BY ts)", "clickhouse")
    assert "ORDER BY" not in got
    assert Q.count_without_inner_order("SELECT count() FROM (SELECT id FROM events ORDER BY ts LIMIT 10)", "clickhouse") is None
    doc = run_code("select count(*) as num from («query») t", engine="postgres")
    [c] = [c for c in doc["candidates"] if "count_over_sorted_subquery" in c["rules"]]
    assert c["changes"][0]["proof"] == "needs_agent"
    assert "count_over_sorted_subquery" not in rules(run_code("SELECT count() FROM «db».«table» WHERE x = 1"))


# ---- one engine for every statement, one candidate per statement ---------------------------------------------------

def test_code_and_the_pulled_statement_it_matches_are_one_candidate_and_bytes_are_counted_once():
    sql = "SELECT id FROM events WHERE toString(tenant_id) = toString({t:String}) AND ts >= {f:DateTime}"
    norm = "SELECT id FROM prod_x.events WHERE toString(tenant_id) = toString(?) AND ts >= ?"
    q1 = shape("h1", norm, match="exact", site_ids=["s1"], no_result_share=0.95, spread=SPREAD)
    q2 = shape("h2", "SELECT 1 FROM prod_x.events WHERE id = ?", read_bytes=10, executions=1)
    f = facts_of([q1, q2], {"h1": norm, "h2": "SELECT 1 FROM prod_x.events WHERE id = ?"})
    doc = S.detect(inventory(code_site("s1", sql)), f, engine="clickhouse")
    key = [c for c in doc["candidates"] if "key_wrapped" in c["rules"]]
    assert len(key) == 1 and key[0]["statement"]["ref"] == "shape:h1" and key[0]["statement"]["file"] == "app/repo.go"
    assert key[0]["also_fires_on_code"] == ["s1"]
    [a] = doc["accounting"]
    first = {r["scenario"]: r for r in a["first_fit"]}
    # h1 fits both and is counted by the first (empty_reads); h2 (no time bound) fits key_unusable alone
    assert first["empty_reads"]["read_bytes"] == q1["read_bytes"] and first["key_unusable"]["read_bytes"] == 10, "each byte counted once"
    assert first["key_unusable"]["fits"]["read_bytes"] == q1["read_bytes"] + 10 and a["overlap_bytes"]["empty_reads"]["key_unusable"] == q1["read_bytes"]
    assert sum(r["read_bytes"] for r in a["first_fit"]) == a["read_bytes_in_shapes"]


# ---- outcomes and the insert-cost rule -----------------------------------------------------------------------------

def win(kind, ic=None):
    return {"kind": kind, "verdict": "win", "same_results": True, "results_match": True, "compared": "rows", "sql": "", "reason": "",
            "var": {"ok": True, "read_rows": 10, "read_bytes": 10, "memory_bytes": 0}, **({"insert_cost": ic} if ic is not None else {})}


def outcome_of(variants):
    record = {"baseline": {"ok": True, "read_rows": 1000, "read_bytes": 100_000, "result_rows": 5}, "variants": []}
    return blockers.candidate_outcome("clickhouse", {"tables": ["events"]}, record, variants, [], {}, {}, blockers.settings_of(None))


def test_a_table_level_win_is_fixed_only_within_its_measured_insert_cost():
    within = {"measured": True, "insert_time_ratio": 1.1, "storage_ratio": 1.2, "within": True}
    costly = {"measured": True, "insert_time_ratio": 1.1, "storage_ratio": 1.96, "within": False}
    assert outcome_of([win("projection", within)])["state"] == "fixed"
    o = outcome_of([win("projection", costly)])
    assert (o["state"], o["reason"], o["evidence"]["trade_off"]) == ("blocked", "fix_costs_inserts", True)
    o = outcome_of([win("skip_index", {"measured": False, "reason": "server_error"})])
    assert (o["state"], o["reason"]) == ("not_judged", "insert_cost_not_measured")
    o = outcome_of([win("projection")])        # an older bench: no insert side measured at all
    assert o["state"] == "fixed" and o["evidence"]["insert_cost"] == {"measured": False, "reason": "not_measured"}
    assert outcome_of([win("projection", costly), win("rewrite")])["evidence"]["kind"] == "rewrite", "a query-level win stands"


def test_the_insert_side_replays_an_index_a_projection_and_a_rekeyed_copy():
    create, alters = writecost.variant_setup(["ALTER TABLE events ADD INDEX i kind TYPE minmax GRANULARITY 1",
                                              "ALTER TABLE events MATERIALIZE INDEX i"], "events", "v")
    assert create is None and alters == ["ALTER TABLE v ADD INDEX i kind TYPE minmax GRANULARITY 1"]
    create, alters = writecost.variant_setup(["CREATE TABLE events__codecop_rk AS events ENGINE = ReplacingMergeTree ORDER BY (kind, ts)",
                                              "INSERT INTO events__codecop_rk SELECT * FROM events"], "events", "v")
    assert create == "CREATE TABLE v AS events ENGINE = ReplacingMergeTree ORDER BY (kind, ts)" and alters == []
    assert writecost.variant_setup(["OPTIMIZE TABLE events FINAL"], "events", "v") is None
    assert writecost.within({"measured": True, "insert_time_ratio": 2.0, "storage_ratio": 1.0}, writecost.settings_of(None)) is False


def scenario_doc(changes, finding=None, variants=None):
    return {"candidates": [{"id": "SC-001", "fingerprint": "scn_a", "scenario": "empty_reads", "rules": ["empty_runs"],
                            "statement": {"sql_from": "query_log", "located": "exact", "site_ids": [], "hash": "h"},
                            "changes": changes, "evidence": [], "variants": variants or [],
                            "bench": {"finding": finding, "built": False, "why_not": None if finding else "not_a_candidate"}}], "summary": {}}


def test_scenario_outcomes_without_a_variant_say_why():
    doc = B.outcomes(scenario_doc([{"change": "skip_closed_buckets", "touches": "application", "proof": "evidence_only"}]), None, None)
    assert doc["candidates"][0]["outcome"]["reason"] == "evidence_only"
    doc = B.outcomes(scenario_doc([{"change": "narrow_columns", "touches": "query", "proof": "needs_agent"}], "Q-001"), None, None)
    assert doc["candidates"][0]["outcome"]["reason"] == "variants_not_asked"
    assert doc["candidates"][0]["outcome"]["evidence"]["next_step"] == B.AGENT_NEXT_STEP


def test_a_scenario_outcome_reads_only_its_own_variants_on_both_runs():
    v = {"kind": "rewrite", "sql": "SELECT 2", "setup_sql": [], "same_results": True, "scenario": "scn_a", "change": "filter_first_prewhere"}
    rank = {"engine": "clickhouse", "table_definitions": [], "candidates": [{"finding": "Q-001", "tables": ["events"], "baseline_sql": "SELECT 1",
                                                                             "variants": [v, {"kind": "rewrite", "sql": "SELECT 3"}]}]}
    meas = {"ok": True, "read_rows": 10, "read_bytes": 100, "result_rows": 0, "memory_bytes": 0}
    rec = {"finding": "Q-001", "variants_on": "typical and heavy run", "baseline": {"ok": True, "read_rows": 1000, "read_bytes": 100_000, "result_rows": 0},
           "variants": [{"index": 0, "kind": "rewrite", "verdict": "win", "results_match": True, "compared": "on the heavy run: rows",
                         "scenario": "scn_a", "change": "filter_first_prewhere", "measurement": meas,
                         "typical": {"verdict": "win"}, "heavy": {"verdict": "win", "measurement": meas}},
                        {"index": 1, "kind": "rewrite", "verdict": "rejected", "measurement": meas}]}
    bench = {"engine": "clickhouse", "scales": [{"fraction": 1, "tables": [], "findings": [rec]}]}
    doc = B.outcomes(scenario_doc([{"change": "filter_first_prewhere", "touches": "query", "proof": "sandbox"}], "Q-001", [v]), rank, bench)
    c = doc["candidates"][0]
    assert c["outcome"]["state"] == "fixed" and c["outcome"]["evidence"]["variants_on"] == "typical and heavy run"
    assert c["measured_variants"][0]["typical"] == {"verdict": "win"} and len(c["measured_variants"]) == 1


def test_align_reads_each_bench_record_against_the_variant_it_measured():
    v = {"kind": "rewrite", "sql": "S", "setup_sql": [], "scenario": "scn_a", "change": "probe_before_wide_read"}
    doc = scenario_doc([], "Q-001", [v])
    rank = {"engine": "clickhouse", "candidates": [{"finding": "Q-001", "tables": [], "variants": [{"kind": "projection", "sql": "A"}]}]}
    bench = {"scales": [{"findings": [{"finding": "Q-001", "variants": [{"kind": "projection"}, {"kind": "rewrite", "scenario": "scn_a",
                                                                                                    "change": "probe_before_wide_read"}]}]}]}
    got = B.align(rank, doc, bench)["candidates"][0]["variants"]
    assert [x["sql"] for x in got] == ["A", "S"]
    old = {"scales": [{"findings": [{"finding": "Q-001", "variants": [{"kind": "projection"}]}]}]}
    assert [x["sql"] for x in B.align(rank, doc, old)["candidates"][0]["variants"]] == ["A"], "a bench without the scenario: not listed as untested"
    assert [x["sql"] for x in B.attach(rank, doc)["candidates"][0]["variants"]] == ["S", "A"]
    assert [x["sql"] for x in B.attach(rank, doc, scenarios_only=True)["candidates"][0]["variants"]] == ["S"]


# ---- what leaves the machine -----------------------------------------------------------------------------------------

def test_the_bundle_carries_scenarios_without_sql_values_or_names(tmp_path):
    norm = "SELECT id, payload FROM events FINAL WHERE tenant_id = ? AND ts >= ?"
    f = facts_of([shape("h1", EMPTY_SQL, no_result_share=0.95, spread=SPREAD)], {"h1": EMPTY_SQL})
    doc = S.detect(inventory(code_site("s1", "SELECT id FROM events WHERE toString(tenant_id) = toString({t:String})")), f, engine="clickhouse")
    doc["candidates"][0]["variants"] = [{"kind": "rewrite", "sql": "SELECT secret FROM prod_x.events", "setup_sql": []}]
    doc["candidates"][0]["evidence"][0]["host"] = "db.internal"
    doc["candidates"][0]["evidence"][0]["clients"] = ["clickhouse-go/2.48"]
    doc["candidates"][0]["params"] = {"tenant": "tenant-value-7"}
    doc["candidates"][0]["measured_variants"] = [{"change": "filter_first_prewhere", "kind": "rewrite", "verdict": "win", "sql": norm}]
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({"generated_at": "2026-11-28T00:00:00+00:00", "repo": {"name": "demo"},
                                                    "summary": {"sites": 1, "files_scanned": 1}, "call_sites": [], "tables": []}))
    (out / "scenarios.json").write_text(json.dumps(doc))
    bundle, _ = client.build_bundle(out)
    sent = json.dumps(bundle["scenarios"])
    for word in ("SELECT", "secret", "prod_x", "db.internal", "clickhouse-go", "tenant-value-7", "payload FROM"):
        assert word not in sent, word
    assert bundle["scenarios"]["candidates"][0]["scenario"] in S.SCENARIOS and client.find_forbidden(bundle) == []
    # the check itself refuses SQL, values and names anywhere under scenarios, whatever a newer file holds
    for key in ("sql", "setup_sql", "normalized_text", "params", "clients", "labels", "host", "database"):
        bad = {"scenarios": {"candidates": [{"variants": [{key: "x"}]}]}}
        assert client.find_forbidden(bad) == [f"scenarios.candidates[0].variants[0].{key}"], key
    jsonschema = __import__("pytest").importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    jsonschema.validate(bundle["scenarios"], {**schema["$defs"]["scenarios"], "$defs": schema["$defs"]})


def test_schema_and_api_document_every_scenario_rule_change_and_setting():
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    cand = schema["$defs"]["scenario_candidate"]["properties"]
    assert cand["scenario"]["enum"] == list(S.SCENARIOS) and cand["proof"]["enum"] == list(S.PROOFS)
    assert set(cand["changes"]["items"]["properties"]["change"]["enum"]) == set(S.CHANGES)


def test_the_report_section_and_cli_lines_say_estimate_and_never_blocked():
    f = facts_of([shape("h1", EMPTY_SQL, no_result_share=0.95, spread=SPREAD)], {"h1": EMPTY_SQL})
    doc = S.detect(inventory(), f, engine="clickhouse")
    B.outcomes(doc, None, None)
    page = V.html_section(doc)
    lines = "\n".join(V.summary_lines(doc))
    assert "Scenarios" in page and "est." in page and "Each measured byte counted once" in page
    import re
    words = re.sub(r"<[^>]+>", " ", page) + lines
    assert "estimate" in lines and "blocked" not in words.lower() and "blocker" not in words.lower()
