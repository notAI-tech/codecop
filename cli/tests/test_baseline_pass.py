"""The baseline pass's placeholder typing and ORM-expression translation (baseline.py): the parts with real logic."""

from codecop import baseline

CFG = baseline.settings_of(None)


def test_typed_sql_postgres_columns_limit_and_any():
    types = {"orders": {"id": "uuid", "tenant_id": "text", "created_at": "timestamp with time zone"}}
    sql = "SELECT id FROM orders o WHERE o.tenant_id = $1 AND created_at >= $2 AND id = ANY($3) LIMIT $4"
    out, params, why = baseline.typed_sql(sql, ["orders"], types, "postgres", CFG)
    assert why == ""
    assert "{p1:text}" in out and "{p2:timestamptz}" in out and "{p3:uuid[]}" in out and "{p4:bigint}" in out
    assert params["p1"]["op"] == "=" and params["p1"]["column"] == "tenant_id"
    assert params["p2"]["value"] == CFG["time_low"]          # a lower bound under every generated row
    assert params["p4"]["value"] == CFG["limit_value"]


def test_join_keys_are_one_value_on_both_sides():
    by_table = {"items": {"columns": [{"name": "id", "kind": "unique"}, {"name": "flow_id", "kind": "key"}]},
                "flows": {"columns": [{"name": "id", "kind": "unique"}, {"name": "user_id", "kind": "key"}]}}
    assert baseline.join_pairs("SELECT 1 FROM items i JOIN flows f ON i.flow_id = f.id WHERE f.user_id = {p1:uuid}", by_table,
                               ["items", "flows"]) == [(("items", "flow_id"), ("flows", "id"))]
    cand = {"finding": "B-j", "baseline_sql": "SELECT 1 FROM items JOIN flows ON items.flow_id = flows.id", "params": {},
            "tables": ["items", "flows"], "_column_types": {"items": {"flow_id": "uuid"}, "flows": {"id": "uuid"}}}
    baseline._fixtures(cand, by_table, {"fixture_share": 0.002, "fixture_min_rows": 20})
    assert by_table["items"]["fixtures"][0]["values"] == [{"column": "flow_id", "value": "00000000-0000-4000-8000-000000000001"}]
    assert "fixtures" not in by_table["flows"], "a unique key is not set on fixture rows: its first generated row holds the value"




def test_table_no_repository_defines_is_inferred_from_its_statements_and_labelled():
    def site(i, sql, engine="clickhouse"):
        from codecop.sqlinfo import analyze
        info = analyze(sql, engine)
        return {"id": f"s{i}", "file": f"app/q{i}.rs", "line": 1, "sql": sql, "engine": engine, "statement": info.kind,
                "tables": info.tables, "parse_ok": info.parse_ok, "sql_hash": f"h{i}", "resolution": "literal", "kind": "call"}
    inv = {"tables": [], "call_sites": [
        site(1, "SELECT id, payload.kind AS k FROM events FINAL WHERE tenant = {t:UUID} AND ts >= now() - INTERVAL 1 DAY"),
        site(2, "SELECT count() FROM events FINAL WHERE tenant = {t:UUID} AND has(tags, 'x') AND sum_ms > 3"),
        site(3, "SELECT id FROM accounts WHERE org_id = $1::uuid AND created_at > now()", "postgres")]}
    rank, _, doc = baseline.extend(None, None, inv, "clickhouse")
    d = next(x for x in rank["table_definitions"] if x["name"] == "events")
    assert d["inferred"] and d["from_usage"] and d["inferred_from"] == 2
    assert "ReplacingMergeTree" in d["create_sql"] and "ORDER BY (`tenant`, `ts`, `id`)" in d["create_sql"]
    for col, typ in (("tenant", "UUID"), ("ts", "DateTime64(3)"), ("tags", "Array(String)"), ("payload", "JSON"), ("sum_ms", "Int64")):
        assert f"`{col}` {typ}" in d["create_sql"], col
    assert all(e["state"] == "candidate" for e in doc["statements"])
    rank, _, _ = baseline.extend(None, None, inv, "postgres")
    d = next(x for x in rank["table_definitions"] if x["name"] == "accounts")
    assert '"org_id" uuid' in d["create_sql"] and 'CREATE INDEX ON "accounts" ("org_id", "created_at")' in d["create_sql"]
    off = baseline.settings_of({"usage_definitions": False})
    _, _, doc = baseline.extend(None, None, inv, "clickhouse", settings=off)
    assert {e["reason"] for e in doc["statements"]} == {"table_not_pulled"}
