"""The ClickHouse access-path advisor (codecop/advisor_ch.py): statements per table, candidates by operator and by load, the
re-key majority, FINAL rules and their soundness conditions, the skip-index honesty rule, the outcome of a proof record,
what findings and the bundle carry, the plan `codecop apply` writes; and the sandbox's engine mapping (Shared*/Replicated*
to the local engine) for every statement it runs."""

import json

from codecop import advisor_ch as A, advisor_view as V, client
from codecop.engines.clickhouse import local_engine_setup, plain_engine
from codecop.realdb.facts import Facts

CALLS = ("CREATE TABLE calls (region LowCardinality(String), tenant_id LowCardinality(String), started_at DateTime64(6), "
         "topic LowCardinality(String), source_id UInt64, request_id String, body String, tags Array(String), "
         "attrs Map(String, String), ingested_at DateTime64(6)) "
         "ENGINE = SharedReplacingMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}', ingested_at) "
         "PARTITION BY toYYYYMM(started_at) ORDER BY (region, tenant_id, started_at, topic, source_id)")
COLS = (("region", "LowCardinality(String)"), ("tenant_id", "LowCardinality(String)"), ("started_at", "DateTime64(6)"),
        ("topic", "LowCardinality(String)"), ("source_id", "UInt64"), ("request_id", "String"), ("body", "String"),
        ("tags", "Array(String)"), ("attrs", "Map(String, String)"), ("ingested_at", "DateTime64(6)"))


def catalog(rows=2_000_000, create=CALLS, sorting="region, tenant_id, started_at, topic, source_id", partition="toYYYYMM(started_at)",
            skip=None):
    t = {"database": "prod_x", "name": "calls", "engine": "SharedReplacingMergeTree", "sorting_key": sorting, "partition_key": partition,
         "rows": rows, "uncompressed_bytes": rows * 500, "bytes_on_disk": rows * 100,
         "columns": [{"name": n, "type": ty, "uncompressed_bytes": rows * 20} for n, ty in COLS],
         "create_sql": create.replace("CREATE TABLE calls", "CREATE TABLE prod_x.calls"), "feeds": [], "skip_indexes": skip or [], "projections": []}
    return {"connections": {"clickhouse": {"engine": "clickhouse", "version": "26.6.1", "databases": [{"database": "prod_x"}], "tables": [t]}}}


def facts_of(statements, cat=None):
    """statements: [(hash, text, read_bytes)]"""
    queries = [{"hash": h, "match": "none", "site_ids": [], "executions": 100, "read_bytes": b, "rows_read_per_run": 100_000,
                "rows_returned_per_run": 10, "bytes_read_per_run": b // 100, "tables": ["prod_x.calls"], "aggregate": False}
               for h, _, b in statements]
    total = sum(q["read_bytes"] for q in queries)
    match = {"engines": {"clickhouse": {"window_hours": 10.0, "workload": {"read_bytes": total, "executions": 1}, "queries": queries, "sites": {}}}}
    workload = {"connections": {"c": {"engine": "clickhouse", "queries": [{"hash": h, "kind": "select", "text": t, "tables": ["prod_x.calls"]}
                                                                           for h, t, _ in statements]}}}
    return Facts(cat or catalog(), match, {}, workload)


def detect(statements, cat=None, profile=None, settings=None):
    # the statements' bytes are small numbers here: the re-key's table-load floor is off unless a test sets it
    return A.detect({"call_sites": [], "tables": []}, facts_of(statements, cat), None, profile, {"rekey_min_read_bytes": 0, **(settings or {})})


def test_a_rekey_needs_the_table_to_be_read_enough():
    doc = A.detect({"call_sites": [], "tables": []}, facts_of([("1", TENANT_RANGE, 900), ("2", TENANT_RANGE.replace("body", "topic"), 100)]),
                   None, None, None)
    assert not kinds(doc, "ordering_key")      # 1 kB in the window: below rekey_min_read_bytes


def test_a_candidate_whose_statements_read_nothing_is_not_judged():
    s = {"kind": "dedup_on_read", "fingerprint": "f", "id": "TS-001", "table": "calls", "serves": [{"statement": "shape:1", "finding": "O-001"}],
         "engine_detail": {"rule": "prewhere_keys"}}
    got = A.judge(s, record(s, [stmt("shape:1", True, 0, 0, "no_change")]), A.settings_of(None), {})
    assert got["state"] == "not_judged" and got["reason"] == "parameters_match_no_rows"


def kinds(doc, kind):
    return [s for s in doc["table_suggestions"] if s["kind"] == kind]


TENANT_RANGE = "SELECT source_id, body FROM calls FINAL WHERE tenant_id = ? AND started_at >= ? AND started_at < ? ORDER BY started_at"


# ---- the sandbox's engine mapping ---------------------------------------------------------------------------------

def test_every_cluster_engine_becomes_its_local_equivalent():
    cases = {
        "ENGINE = SharedReplacingMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}', ingested_at) ORDER BY a": "ENGINE = ReplacingMergeTree(ingested_at)",
        "ENGINE = ReplicatedReplacingMergeTree('/p/{shard}/t', '{replica}', ver, is_deleted) ORDER BY a": "ENGINE = ReplacingMergeTree(ver, is_deleted)",
        "ENGINE = ReplicatedMergeTree('/p/t', '{replica}') ORDER BY a": "ENGINE = MergeTree()",
        "ENGINE = SharedMergeTree ORDER BY a": "ENGINE = MergeTree() ORDER BY a",
        "ENGINE = ReplicatedReplacingMergeTree ORDER BY a": "ENGINE = ReplacingMergeTree() ORDER BY a",
        "ENGINE = SharedMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}') ORDER BY a": "ENGINE = MergeTree()",
        "ENGINE = ReplicatedVersionedCollapsingMergeTree('/p', '{r}', sign, ver) ORDER BY a": "ENGINE = VersionedCollapsingMergeTree(sign, ver)",
        "ENGINE = ReplicatedSummingMergeTree('/p', '{r}', (a, b)) ORDER BY a": "ENGINE = SummingMergeTree((a, b))",
        "ENGINE = ReplacingMergeTree(ver) ORDER BY a": "ENGINE = ReplacingMergeTree(ver) ORDER BY a",
    }
    for before, after in cases.items():
        assert after in plain_engine("CREATE TABLE t (a Int8) " + before), before


def test_a_setup_statement_is_mapped_before_the_sandbox_runs_it():
    """A CREATE in a variant's setup goes through the same engine mapping as the table's own definition, whoever wrote it
    (`SharedReplacingMergeTree` is not a local engine)."""
    agent = "CREATE TABLE calls__codecop_variant AS calls ENGINE = SharedReplacingMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}', v) ORDER BY (a)"
    assert "ENGINE = ReplacingMergeTree(v)" in local_engine_setup(agent)
    assert local_engine_setup("ALTER TABLE calls ADD INDEX i a TYPE minmax GRANULARITY 1") == "ALTER TABLE calls ADD INDEX i a TYPE minmax GRANULARITY 1"
    doc = detect([("1", TENANT_RANGE, 900), ("2", TENANT_RANGE.replace("body", "topic"), 100)])
    rk = kinds(doc, "ordering_key")[0]
    assert "Shared" not in rk["ddl"][0] and "ENGINE = ReplacingMergeTree(ingested_at)" in rk["ddl"][0]


# ---- the re-key majority -----------------------------------------------------------------------------------------

def test_the_known_rekey_is_found_when_the_load_wants_tenant_first():
    """A key that leads with a column the statements never pin (region), then the tenant they always pin."""
    doc = detect([("1", TENANT_RANGE, 900), ("2", "SELECT count() FROM calls WHERE tenant_id = ? AND started_at >= ?", 80),
                  ("3", "SELECT body FROM calls WHERE region = ? AND tenant_id = ? AND started_at >= ?", 20)])
    rk = kinds(doc, "ordering_key")
    assert len(rk) == 1
    ed = rk[0]["engine_detail"]
    assert ed["new_key"] == ["tenant_id", "started_at", "region", "topic", "source_id"]
    assert ed["dedup_identity_kept"] and ed["served_share_new"] == 0.9933 and ed["served_share_old"] == 0.02
    assert {sv["statement"] for sv in rk[0]["serves"]} == {"shape:1", "shape:2"}


def test_no_rekey_when_the_majority_of_the_load_is_served_already():
    doc = detect([("1", "SELECT body FROM calls WHERE region = ? AND tenant_id = ? AND started_at >= ?", 900), ("2", TENANT_RANGE, 100)])
    assert not kinds(doc, "ordering_key")


def test_a_deduplicating_table_is_never_rekeyed_onto_new_columns():
    """ReplacingMergeTree collapses rows by the whole sorting key: a key with request_id in it keeps other rows."""
    doc = detect([("1", "SELECT body FROM calls WHERE request_id = ?", 1000)])
    assert not kinds(doc, "ordering_key")


# ---- index types by operator ---------------------------------------------------------------------------------------

def test_index_type_follows_the_operator():
    sql = ("SELECT source_id FROM calls WHERE tenant_id = ? AND body LIKE '%timeout%' AND hasToken(body, 'error') AND has(tags, ?) "
           "AND attrs['region'] = ? AND request_id = ? AND ingested_at >= ?")
    profile = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [{"name": "tenant_id", "kind": "key", "distinct": 30}]}]}
    doc = detect([("1", sql, 100)], profile=profile)
    got = {(s["engine_detail"]["expr"], s["engine_detail"]["type"].split("(")[0]) for s in kinds(doc, "skip_index")}
    assert ("body", "ngrambf_v1") in got and ("body", "tokenbf_v1") in got and ("body", "text") in got      # 26.6: a text index too
    assert ("tags", "bloom_filter") in got and ("mapKeys(attrs)", "bloom_filter") in got and ("mapValues(attrs)", "bloom_filter") in got
    assert ("request_id", "bloom_filter") in got and ("ingested_at", "minmax") in got
    assert ("tenant_id", "set") in got
    tenant = next(s for s in kinds(doc, "skip_index") if s["engine_detail"]["expr"] == "tenant_id")
    assert tenant["engine_detail"]["type"] == "set(30)"
    assert [t["granularity"] for t in tenant["engine_detail"]["trials"]] == [1, 4, 8]
    assert all("GRANULARITY" in t["ddl"][0] and "MATERIALIZE INDEX" in t["ddl"][1] for t in tenant["engine_detail"]["trials"])


def test_no_text_index_on_an_older_server_and_no_index_the_table_has():
    cat = catalog(skip=[{"name": "idx", "type": "bloom_filter(0.01)", "expr": "request_id", "granularity": "4"}])
    cat["connections"]["clickhouse"]["version"] = "24.8.4"
    doc = detect([("1", "SELECT 1 FROM calls WHERE hasToken(body, 'x') AND request_id = ?", 1)], cat=cat)
    types = {(s["engine_detail"]["expr"], s["engine_detail"]["type"].split("(")[0]) for s in kinds(doc, "skip_index")}
    assert ("body", "text") not in types and ("body", "tokenbf_v1") in types
    assert not any(e == "request_id" for e, _ in types)


# ---- the skip-index honesty rule -----------------------------------------------------------------------------------

def test_locality_basis_says_whether_generated_data_can_judge_a_skip_index():
    doc = detect([("1", "SELECT 1 FROM calls WHERE started_at >= ? AND request_id = ? AND body = ?", 1)],
                 profile={"tables": [{"name": "calls", "rows": 2_000_000, "basis": "catalog, no agent", "columns": [
                     {"name": "request_id", "kind": "unique"}, {"name": "body", "kind": "text", "evidence": "real catalog"}]}]})
    basis = {s["engine_detail"]["expr"]: (s["engine_detail"]["locality_basis"], s["engine_detail"]["measurable"]) for s in kinds(doc, "skip_index")}
    assert basis["started_at"] == ("sorting_key", True)
    assert basis["request_id"] == ("unique_values", True)
    assert basis["body"] == ("catalog_only", False)


def record(s, rows, insert=None, **kw):
    return {"fingerprint": s["fingerprint"], "id": s["id"], "kind": s["kind"], "table": s["table"], "statements": rows,
            **({"insert_cost": insert} if insert else {}), **kw}


def stmt(ref, serves, before, after, verdict, weight=100, match=True, **kw):
    run = {"before": {"ok": True, "read_bytes": before, "read_rows": before}, "after": {"ok": True, "read_bytes": after, "read_rows": after},
           "verdict": verdict, "reason": "", "results_match": match, "compared": ""}
    return {"finding": "O-001", "statement": ref, "serves": serves, "weight": weight, "typical": run, "verdict": verdict, "results_match": match, **kw}


def test_a_skip_index_on_randomly_placed_values_is_evidence_only_either_way():
    s = {"kind": "skip_index", "fingerprint": "f", "id": "TS-001", "table": "calls", "serves": [{"statement": "shape:1", "finding": "O-001"}],
         "engine_detail": {"measurable": False, "locality_basis": "catalog_only"}}
    cfg, ic = A.settings_of(None), {"insert_cost_max_time_ratio": 1.5, "insert_cost_max_storage_ratio": 1.5}
    same = A.judge(s, record(s, [stmt("shape:1", True, 100, 100, "no_change")]), cfg, ic)
    assert same["state"] == "not_judged" and same["reason"] == "skip_index_locality_unknown" and same["evidence"]["measured_gain"] is False
    less = A.judge(s, record(s, [stmt("shape:1", True, 100, 20, "win")]), cfg, ic)
    assert less["reason"] == "skip_index_locality_unknown" and less["evidence"]["measured_gain"] is True
    s["engine_detail"] = {"measurable": True, "locality_basis": "sorting_key"}
    assert A.judge(s, record(s, [stmt("shape:1", True, 100, 100, "no_change")]), cfg, ic)["reason"] == "no_variant_reads_less"


# ---- outcomes ------------------------------------------------------------------------------------------------------

def test_outcome_of_a_proof_record():
    cfg, ic = A.settings_of(None), {"insert_cost_max_time_ratio": 1.5, "insert_cost_max_storage_ratio": 1.5}
    s = {"kind": "ordering_key", "fingerprint": "f", "id": "TS-001", "table": "calls", "serves": [{"statement": "shape:1", "finding": "O-001"}],
         "engine_detail": {}}
    ok = {"measured": True, "insert_time_ratio": 1.1, "storage_ratio": 1.0, "parts_ratio": 1.0, "within": True}
    win = [stmt("shape:1", True, 100, 28, "win"), stmt("shape:2", False, 50, 50, "no_change")]
    assert A.judge(s, record(s, win, ok), cfg, ic)["state"] == "fixed"
    costly = A.judge(s, record(s, win, {**ok, "insert_time_ratio": 2.0}), cfg, ic)
    assert costly["state"] == "blocked" and costly["reason"] == "fix_costs_inserts" and costly["evidence"]["trade_off"]
    assert A.judge(s, record(s, win, {"measured": False, "reason": "server_error"}), cfg, ic)["reason"] == "insert_cost_not_measured"
    worse = [stmt("shape:1", True, 100, 28, "win"), stmt("shape:2", False, 50, 90, "slower")]
    assert A.judge(s, record(s, worse, ok), cfg, ic)["reason"] == "regresses_other_statements"
    differ = [stmt("shape:1", True, 100, 28, "rejected", match=False)]
    assert A.judge(s, record(s, differ, ok), cfg, ic)["reason"] == "fix_results_differ"
    assert A.judge(s, record(s, [], skip="no_runnable_statement"), cfg, ic)["reason"] == "claimed_not_measured"
    assert A.judge(s, None, cfg, ic)["reason"] == "bench_not_run"
    assert A.judge({**s, "serves": [{"statement": "site:x", "finding": None}]}, None, cfg, ic)["reason"] == "claimed_not_measured"
    assert A.judge(s, record(s, [], setup_error="Code: 241. DB::Exception: (total) memory limit exceeded"), cfg, ic)["state"] == "not_judged"
    p = {**s, "kind": "projection", "engine_detail": {"projection": "p"}}
    assert A.judge(p, record(p, [stmt("shape:1", True, 100, 100, "no_change", engine_used=False)], ok), cfg, ic)["reason"] == "engine_did_not_use_it"
    assert A.judge(p, record(p, [stmt("shape:1", True, 100, 30, "win", engine_used=True)], ok), cfg, ic)["state"] == "fixed"


def test_a_rekey_a_projection_matches_is_not_needed():
    doc = {"settings": A.settings_of(None), "tables": [], "table_suggestions": [
        {"id": "TS-1", "kind": "ordering_key", "table": "t", "verdict": "verified", "read_gain": {"read_ratio_typical": 0.3},
         "serves": [{"weight": 10}], "engine_detail": {"new_key": ["tenant_id", "ts", "id"]}, "outcome": {}},
        {"id": "TS-2", "kind": "projection", "table": "t", "verdict": "verified", "read_gain": {"read_ratio_typical": 0.32},
         "serves": [{"weight": 10}], "engine_detail": {"order_by": ["tenant_id", "ts"]}, "outcome": {}}]}
    A._supersede(doc, doc["settings"])
    assert doc["table_suggestions"][0]["outcome"]["reason"] == "a_projection_serves_it"
    assert doc["table_suggestions"][0]["outcome"]["state"] == "nothing_to_gain"


# ---- projections ---------------------------------------------------------------------------------------------------

def test_a_projection_holds_only_the_columns_its_statements_read_and_skips_final_reads():
    doc = detect([("1", "SELECT source_id, topic FROM calls WHERE tenant_id = ? AND started_at >= ?", 500),
                  ("2", "SELECT count() FROM calls WHERE tenant_id = ?", 100), ("3", TENANT_RANGE, 400)])
    p = kinds(doc, "projection")
    assert len(p) == 1
    ed = p[0]["engine_detail"]
    assert ed["order_by"] == ["tenant_id", "started_at"] and ed["columns"] == ["source_id", "started_at", "tenant_id", "topic"]
    assert "SELECT *" not in p[0]["ddl"][0] and {sv["statement"] for sv in p[0]["serves"]} == {"shape:1", "shape:2"}
    assert ed["needs_setting"].startswith("deduplicate_merge_projection_mode")


def test_aggregating_projection_by_rule():
    ok = "SELECT topic, toStartOfHour(started_at) AS h, count() AS n, uniq(request_id) FROM calls WHERE tenant_id = ? GROUP BY topic, h"
    raw = "SELECT toStartOfHour(started_at) AS h, countIf(topic = 'x') FROM calls WHERE tenant_id = ? AND started_at >= ? GROUP BY h"
    doc = detect([("1", ok, 500), ("2", raw, 100)])
    agg = {tuple(s["engine_detail"]["group_by"]): s for s in kinds(doc, "aggregating_projection")}
    usable = agg[("tenant_id", "topic", "toStartOfHour(started_at)")]
    assert usable["engine_detail"]["usable"] and "count()" in usable["engine_detail"]["aggregates"]
    assert usable["ddl"][0].startswith("ALTER TABLE calls ADD PROJECTION codecop_adv_agg_") and "GROUP BY tenant_id, topic, toStartOfHour(started_at)" in usable["ddl"][0]
    unusable = agg[("tenant_id", "toStartOfHour(started_at)")]
    assert not unusable["engine_detail"]["usable"] and unusable["engine_detail"]["raw_time_columns"] == ["started_at"]
    assert A.judge(unusable, None, A.settings_of(None), {})["reason"] == "not_usable_as_written"


# ---- FINAL / dedup on read -----------------------------------------------------------------------------------------

def info(partition="toYYYYMM(started_at)", engine_args="ingested_at"):
    create = CALLS.replace("ingested_at) \nPARTITION", "").replace("'{replica}', ingested_at)", f"'{{replica}}', {engine_args})" if engine_args else "'{replica}')")
    create = create.replace("PARTITION BY toYYYYMM(started_at)", f"PARTITION BY {partition}" if partition else "")
    from codecop import scenario_sql as Q
    cols = dict(COLS)
    return Q.TableInfo(name="calls", engine="SharedReplacingMergeTree", columns=cols, sorting_key=["region", "tenant_id", "started_at", "topic", "source_id"],
                       sorting_expr="region, tenant_id, started_at, topic, source_id", partition_expr=partition or "",
                       partition_cols=[w for w in ("started_at", "ingested_at") if w in (partition or "")], create_sql=create)


def test_per_partition_final_only_when_every_version_is_in_one_partition():
    assert A.partition_aligned(info("toYYYYMM(started_at)"))
    assert not A.partition_aligned(info("toYYYYMM(ingested_at)"))      # a newer version can land in another month
    assert A.partition_aligned(info(""))


def test_latest_version_rewrites_keep_the_partition_and_need_a_version_column():
    sql = "SELECT source_id, body FROM calls FINAL WHERE tenant_id = 't' AND started_at >= '2026-01-01' AND body != ''"
    got = A.dedup_rewrite_limit_by(sql, info(), "limit_by")
    assert got and "LIMIT 1 BY region, tenant_id, started_at, topic, source_id, _partition_id" in got[0]
    assert "ORDER BY region, tenant_id, started_at, topic, source_id, ingested_at DESC" in got[0]
    assert "FINAL" not in got[0] and "body <> ''" in got[0].split(") AS calls")[1]        # a non-key filter stays after the dedup
    am = A.dedup_rewrite_limit_by(sql, info(), "argmax")
    assert am and "argMax(tuple(source_id, body)" not in am[0] and "argMax(tuple(body), ingested_at) AS codecop_latest" in am[0] and "codecop_latest.1 AS body" in am[0] and "GROUP BY region, tenant_id, started_at, topic, source_id, _partition_id" in am[0]
    assert A.dedup_rewrite_limit_by(sql, info(engine_args=""), "limit_by") is None                # no version: FINAL keeps the last insert
    assert A.dedup_rewrite_limit_by(sql, info(engine_args="ingested_at, deleted"), "limit_by") is None


def test_final_is_dropped_only_under_aggregates_duplicates_cannot_change():
    i = info()
    assert A.drop_final("SELECT uniqExact(source_id) FROM calls FINAL WHERE tenant_id = 't'", i, A.settings_of(None))
    assert A.drop_final("SELECT DISTINCT topic FROM calls FINAL WHERE tenant_id = 't'", i, A.settings_of(None))
    assert A.drop_final("SELECT topic, max(started_at) FROM calls FINAL WHERE tenant_id = 't' GROUP BY topic", i, A.settings_of(None))
    assert A.drop_final("SELECT count() FROM calls FINAL WHERE tenant_id = 't'", i, A.settings_of(None)) is None          # duplicates count
    assert A.drop_final("SELECT max(ingested_at) FROM calls FINAL", i, A.settings_of(None)) is None                       # not a key column
    assert A.drop_final("SELECT uniqExact(source_id) FROM calls FINAL WHERE body = 'x'", i, A.settings_of(None)) is None  # non-key filter
    assert A.drop_final("SELECT source_id FROM calls FINAL", i, A.settings_of(None)) is None                              # rows, not a set


def test_key_filters_move_into_the_final_subquery():
    got = A.push_into_final("SELECT x FROM (SELECT tenant_id, source_id AS x FROM calls FINAL) WHERE tenant_id = 't'", info())
    assert got and "PREWHERE tenant_id = 't'" in got[0]
    assert A.push_into_final("SELECT x FROM (SELECT body AS x FROM calls FINAL) WHERE x = 't'", info()) is None


def test_final_rules_are_proposed_per_statement_on_a_replacing_table():
    doc = detect([("1", TENANT_RANGE, 1000)])
    rules = {s["engine_detail"]["rule"] for s in kinds(doc, "dedup_on_read")}
    assert {"prewhere_keys", "per_partition_final", "limit_1_by", "argmax"} <= rules and "drop_final" not in rules


# ---- what goes out ---------------------------------------------------------------------------------------------------

def test_the_shared_shape_and_the_upload_carry_no_statement_text():
    doc = detect([("1", TENANT_RANGE, 900), ("2", "SELECT count() FROM calls WHERE tenant_id = ? AND started_at >= ?", 100)])
    A.outcomes(doc, None)
    rows = A.for_findings(doc)
    for k in ("engine", "kind", "table", "ddl", "serves", "read_gain", "write_cost", "size", "verdict", "basis", "engine_detail"):
        assert all(k in r for r in rows), k
    assert all(r["verdict"] in ("claimed",) for r in rows)
    up = A.for_upload(doc)
    assert not client.find_forbidden({"table_suggestions": up})
    text = json.dumps(up)
    assert "rewrite_sql" not in text and "started_at >= ?" not in text and "prod_x" not in text
    assert any(s["kind"] == "dedup_on_read" for s in up)


def test_cli_lines_and_report_section():
    doc = detect([("1", TENANT_RANGE, 900), ("2", "SELECT count() FROM calls WHERE tenant_id = ? AND started_at >= ?", 100)])
    A.outcomes(doc, None)
    lines = "\n".join(V.summary_lines(doc))
    assert "calls" in lines and "new sorting key" in lines and "claimed, not measured" in lines
    html = V.html_section(doc)
    assert "Access paths, per table" in html and "adv-bar claimed" in html and "blocked" not in html.replace("class='tag blocked'", "")


def test_apply_plans_a_verified_index_with_its_mutation():
    from codecop.apply import plan_suggestion
    s = {"id": "TS-001", "fingerprint": "f", "kind": "skip_index", "table": "calls", "verdict": "verified",
         "ddl": ["ALTER TABLE calls ADD INDEX codecop_adv_topic_set topic TYPE set(400) GRANULARITY 4", "ALTER TABLE calls MATERIALIZE INDEX codecop_adv_topic_set"],
         "serves": [{"statement": "shape:1", "finding": "O-001", "claimed": False, "weight": 10}], "size": {"bytes_sandbox": 1_000_000},
         "write_cost": {"measured": True, "insert_time_ratio": 1.05, "storage_ratio": 1.01, "parts_ratio": 1.0},
         "engine_detail": {"setup_s_sandbox": 2.0}, "outcome": {"words": "reads less"}}
    findings = {"engine": "clickhouse", "findings": [{"finding": "O-001", "baseline_sql": "SELECT 1 FROM calls WHERE topic = {p:String}", "params": {"p": "x"},
                                                      "site": {"file": "a.go", "line": 3}}],
                "table_definitions": [], "sandbox_tables": [{"name": "calls", "rows": 1000, "bytes_on_disk": 10_000_000, "uncompressed": 50_000_000}]}
    plan = plan_suggestion(findings, s, None, catalog=None, inventory=None, definition=None)
    assert plan["status"] == "planned" and plan["recipe"] == "skip_index"
    ids = [st["id"] for st in plan["steps"]]
    assert "add_codecop_adv_topic_set" in ids and "materialize_codecop_adv_topic_set" in ids and ids[-1] == "confirm"
    assert any(w["code"] == "insert_cost" for w in plan["warnings"])
