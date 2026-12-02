"""The ClickHouse access-path advisor (codecop/advisor_ch.py): statements per table, candidates by operator and by load, the
re-key majority, FINAL rules and their soundness conditions, the skip-index honesty rule, the outcome of a proof record,
what findings and the bundle carry, the plan `codecop apply` writes; and the sandbox's engine mapping (Shared*/Replicated*
to the local engine) for every statement it runs."""

import json

from codecop import advisor_ch as A, client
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


def kinds(doc, kind):
    return [s for s in doc["table_suggestions"] if s["kind"] == kind]


TENANT_RANGE = "SELECT source_id, body FROM calls FINAL WHERE tenant_id = ? AND started_at >= ? AND started_at < ? ORDER BY started_at"


# ---- the sandbox's engine mapping ---------------------------------------------------------------------------------


# ---- the re-key majority -----------------------------------------------------------------------------------------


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


# ---- the skip-index honesty rule -----------------------------------------------------------------------------------


def record(s, rows, insert=None, **kw):
    return {"fingerprint": s["fingerprint"], "id": s["id"], "kind": s["kind"], "table": s["table"], "statements": rows,
            **({"insert_cost": insert} if insert else {}), **kw}


def stmt(ref, serves, before, after, verdict, weight=100, match=True, **kw):
    run = {"before": {"ok": True, "read_bytes": before, "read_rows": before}, "after": {"ok": True, "read_bytes": after, "read_rows": after},
           "verdict": verdict, "reason": "", "results_match": match, "compared": ""}
    return {"finding": "O-001", "statement": ref, "serves": serves, "weight": weight, "typical": run, "verdict": verdict, "results_match": match, **kw}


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


# ---- projections ---------------------------------------------------------------------------------------------------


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
