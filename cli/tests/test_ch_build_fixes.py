"""ClickHouse sandbox builds: each test is one case the builder must handle, on minimal data."""

from types import SimpleNamespace

from codecop import catalog_profile


def _info(columns: dict) -> SimpleNamespace:
    return SimpleNamespace(name="request_response_rmt", columns=columns, sorting_key=["organization_id"], skip_indexes=[])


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
