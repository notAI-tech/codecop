"""ClickHouse sandbox builds: each test is one case the builder must handle, on minimal data."""

from types import SimpleNamespace

from codecop import advisor_ch, catalog_profile, datagen, groupbench
from codecop.engines.clickhouse import PLAIN_COPY, copy_columns


def test_rekeyed_copy_maps_columns_by_name():
    # a re-keyed copy may list its columns in another order than the table: `INSERT INTO copy SELECT * FROM t` must map
    # them by name, not by position
    stmt = "INSERT INTO request_response_rmt__codecop_variant SELECT * FROM request_response_rmt"
    m = PLAIN_COPY.match(stmt)
    assert m and m.group(1) == "request_response_rmt__codecop_variant"
    source = {"status": "Int64", "request_id": "UUID", "request_created_at": "DateTime64(3)", "reasoning_tokens": "Int64"}
    target = {"reasoning_tokens": "Int64", "request_created_at": "DateTime64(3)", "request_id": "UUID", "status": "Int64"}
    got = copy_columns(target, source)
    assert got == "(`reasoning_tokens`, `request_created_at`, `request_id`, `status`) SELECT `reasoning_tokens`, `request_created_at`, `request_id`, `status`" \
        or got == "(reasoning_tokens, request_created_at, request_id, status) SELECT reasoning_tokens, request_created_at, request_id, status"
    # a column the copy adds as MATERIALIZED is not in either list (column_types leaves it out); one only the copy has is
    # not selected from the source
    assert "session_id" not in copy_columns({**target, "session_id": "String"}, source)
    assert copy_columns({"x": "String"}, {"y": "String"}) == "SELECT *"


def _info(columns: dict) -> SimpleNamespace:
    return SimpleNamespace(name="request_response_rmt", columns=columns, sorting_key=["organization_id"], skip_indexes=[])


def test_no_bloom_filter_on_a_bare_map_column():
    # a bloom_filter index is never put on a bare Map column; on its keys it is
    info = _info({"properties": "Map(LowCardinality(String), String)", "assets": "Array(String)"})
    cfg = advisor_ch.settings_of(None) if hasattr(advisor_ch, "settings_of") else {"bloom_fpr": 0.01}
    f = advisor_ch._has_filter("properties", info)
    assert f == {"column": "properties", "op": "map_key", "expr": "mapKeys(properties)"}
    assert advisor_ch.index_type(info, f, None, cfg, "24.8")[0][0].startswith("bloom_filter")
    assert advisor_ch.index_type(info, {"column": "properties", "op": "has"}, None, cfg, "24.8") == []
    assert advisor_ch._has_filter("assets", info) == {"column": "assets", "op": "has"}
    assert advisor_ch.index_type(info, {"column": "assets", "op": "has"}, None, cfg, "24.8")


def test_group_parameters_of_one_statement_stay_apart():
    # `organization_id = {val_0:String}` and `request_created_at > {val_1:DateTime}` are two bindings, not one ("val")
    cand = {"finding": "Q-001", "baseline_sql": "SELECT count() FROM t WHERE organization_id = {val_0: String} "
                                                "AND request_created_at > {val_1: DateTime} AND request_created_at < {val_2: DateTime}"}
    b = groupbench._bindings(cand)
    assert len(set(b.values())) == 3
    other = {"finding": "Q-002", "baseline_sql": "SELECT 1 FROM t WHERE organization_id = {val_0: String} AND x > {val_1: DateTime}"}
    b2 = groupbench._bindings(other)
    # across members the same name and type is the same parameter
    assert b2["val_0"] == b["val_0"] and b2["val_1"] == b["val_1"]


def test_map_column_values_are_generated_for_the_value_type():
    # events.category_counts Map(LowCardinality(String), UInt32) of kind key got
    # `category_counts_2` as its value: "Cannot parse string 'category_counts_2' as UInt32"
    t = "Map(LowCardinality(String), UInt32)"
    assert datagen.element_type(t) == "UInt32"
    assert datagen.element_type("Array(Nullable(Int64))") == "Nullable(Int64)"
    assert datagen.element_type("String") == "String"
    for kind in ("key", "unique"):
        expr = datagen.column_expr({"name": "category_counts", "kind": kind, "distinct": 20}, t, datagen._Seeds(1))
        assert "category_counts_" not in expr
        assert expr.startswith("CAST(") and "map(" in expr


def test_joined_fixture_rows_share_the_join_key():
    # a parent and a child table joined on a key: the child's fixture rows take the parent fixture's key, so the join of
    # the candidate's rows is not empty
    by_table = {
        "api_keys": {"name": "api_keys", "columns": [{"name": "key_hash", "kind": "unique"}], "relations": [],
                     "fixtures": [{"id": "Q-003", "values": [{"column": "revoked", "value": 7}, {"column": "provider", "value": "p"}]}]},
        "provider_configs": {
            "name": "provider_configs", "columns": [{"name": "key_hash", "kind": "key", "distinct": 20}],
            "relations": [{"column": "key_hash", "parent_table": "api_keys", "parent_column": "key_hash", "same_as_parent": []}],
            "fixtures": [{"id": "Q-003", "values": [{"column": "enabled", "value": 7}]}]},
    }
    cand = {"finding": "Q-003", "tables": ["api_keys", "provider_configs"]}
    types = {"api_keys": {"key_hash": "String"}, "provider_configs": {"key_hash": "String"}}
    notes = catalog_profile.pin_join_keys(by_table, cand, types)
    assert notes
    p = {v["column"]: v["value"] for v in by_table["api_keys"]["fixtures"][0]["values"]}
    c = {v["column"]: v["value"] for v in by_table["provider_configs"]["fixtures"][0]["values"]}
    assert p["key_hash"] == c["key_hash"] == "key_hash-q-003"
    # a second call adds nothing (the child's fixture now carries the key)
    assert catalog_profile.pin_join_keys(by_table, cand, types) == []
    assert catalog_profile.join_key_value(cand, "id", "UUID").count("-") == 4
    assert isinstance(catalog_profile.join_key_value(cand, "id", "UInt64"), int)
    assert catalog_profile.join_key_value(cand, "id", "DateTime") is None
