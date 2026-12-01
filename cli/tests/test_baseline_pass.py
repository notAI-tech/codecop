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


def test_typed_sql_clickhouse_question_marks_and_given_types():
    types = {"events": {"tenant_id": "LowCardinality(String)", "ts": "DateTime64(3)"}}
    sql = "SELECT count() FROM events WHERE tenant_id IN ? AND ts < {to:DateTime64(3)} AND tenant_id = ?"
    out, params, why = baseline.typed_sql(sql, ["events"], types, "clickhouse", CFG)
    assert why == ""
    assert "{p1:Array(String)}" in out and "{to:DateTime64(3)}" in out and "{p3:String}" in out
    assert params["p1"]["value"].startswith("[")


def test_orm_parts_written_as_sql():
    site = {"resolution": "orm", "sql": "SELECT trace.id FROM trace JOIN flow ON «col(TraceTable.flow_id) == col(Flow.id)» "
                                        "WHERE «col(TraceTable.id) == trace_id» AND «optional: flow.name = name»"}
    types = {"trace": {"id": "uuid", "flow_id": "uuid"}, "flow": {"id": "uuid", "name": "text"}}
    got = baseline.orm_parts(site, ["trace", "flow"], types)["sql"]
    assert "trace.flow_id = flow.id" in got and "trace.id = $9001" in got and "flow.name = $9002" in got
    assert "«" not in got


def test_is_null_columns_are_null_on_the_fixture_rows():
    cols = [{"name": "provider_id", "kind": "key", "distinct": 50}, {"name": "org_id", "kind": "key", "distinct": 50},
            {"name": "deleted_at", "kind": "timestamp"}]
    by_table = {"payments": {"name": "payments", "columns": cols}}
    cand = {"finding": "B-1", "baseline_sql": 'SELECT * FROM "payments" WHERE "payments"."provider_id" = {p1:text} AND '
                                              '"payments"."org_id" IS NULL AND deleted_at IS NULL AND x IS NOT NULL',
            "params": {"p1": "provider_id_1"}, "tables": ["payments"],
            "baseline_params": {"p1": {"op": "=", "column": "provider_id", "table": "payments", "type": "text"}}}
    baseline._fixtures(cand, by_table, {"fixture_share": 0.002, "fixture_min_rows": 20})
    assert by_table["payments"]["fixtures"][0]["values"] == [{"column": "provider_id", "value": "provider_id_1"},
                                                             {"column": "org_id", "value": None}, {"column": "deleted_at", "value": None}]
    assert cols[2]["null_fraction"] == 0.9 and "null_fraction" not in cols[1]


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


def test_literals_and_typed_functions_put_on_rows():
    by_table = {"job": {"columns": [{"name": "status"}, {"name": "kind"}]}}
    got = baseline.literal_equalities("SELECT 1 FROM job j WHERE j.status IN ('queued', 'x') AND kind = 3 AND status NOT IN ('z') "
                                      "AND kind <> 4", by_table, ["job"])
    assert sorted(got) == [("job", "kind", 3), ("job", "status", "queued")]
    types = {"g": {"tenant": "UUID", "at": "DateTime64(3)"}}
    out, params, _ = baseline.typed_sql("SELECT 1 FROM g WHERE tenant = toUUID(?) AND at >= fromUnixTimestamp64Milli(?) "
                                        "AND at < fromUnixTimestamp64Milli(?)", ["g"], types, "clickhouse", CFG)
    assert params["p1"]["value"].count("-") == 4 and params["p1"]["column"] == "tenant"
    assert params["p2"]["value"] == 0 and params["p3"]["value"] > 10 ** 12
