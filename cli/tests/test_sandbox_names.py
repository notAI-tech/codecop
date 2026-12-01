"""Names the sandbox writes into its own statements, and arrays that must have one length.

Two table shapes: one whose sorting key is `(tenant_id, hour)` and that has no partition key (its parts are cut by
`hour`, so the cut's table must not be created with an empty `PARTITION BY`), and one with a Nested column whose
arrays must be generated with one length."""

import re

import pytest

from codecop import bench, datagen
from codecop.engines.base import SandboxError, find_runtime
from codecop.engines.clickhouse import quote_ident, quote_table


def test_every_name_is_backquoted_and_escaped():
    assert quote_ident("hour") == "`hour`" and quote_ident("order") == "`order`" and quote_ident("my col") == "`my col`"
    assert quote_ident("a`b") == "`a\\`b`" and quote_ident("line_items.item_ref") == "`line_items.item_ref`"
    assert quote_table("events") == "`events`" and quote_table("analytics.events") == "`analytics`.`events`"
    assert quote_table("`already`.`quoted`") == "`already`.`quoted`", "a name the variant wrote itself is kept as written"


def test_a_generated_insert_names_every_column_as_a_name():
    types = {"hour": "DateTime", "order": "String", "key": "UInt64", "my col": "String", "a`b": "String"}
    cols = [{"name": "hour", "kind": "timestamp", "days_back": 3}, {"name": "order", "kind": "key", "distinct": 5},
            {"name": "key", "kind": "unique"}, {"name": "my col", "kind": "text", "avg_len": 5}, {"name": "a`b", "kind": "constant", "value": "x"}]
    stmt = datagen.insert_statements("select", 10, cols, types, batches=1, realism=())[0]
    assert stmt.startswith("INSERT INTO `select` (`hour`, `order`, `key`, `my col`, `a\\`b`) SELECT ")
    for name in ("`hour`", "`order`", "`key`", "`my col`", "`a\\`b`"):
        assert f" AS {name}" in stmt


def test_the_arrays_of_one_nested_structure_get_one_length():
    types = {"id": "UInt64", "line_items.item_index": "Array(UInt32)", "line_items.item_ref": "Array(String)",
             "line_items.weight": "Array(Float32)", "tags": "Array(String)"}
    # only one member is described (a wide column the catalog sizes): the others are written too, at its length
    cols = [{"name": "id", "kind": "unique"}, {"name": "line_items.item_ref", "kind": "text", "avg_len": 8},
            {"name": "tags", "kind": "text", "avg_len": 4}]
    assert datagen.nested_groups(types) == {"line_items": ["line_items.item_index", "line_items.item_ref", "line_items.weight"]}
    stmt = datagen.insert_statements("t", 10, cols, types, batches=1, realism=())[0]
    head = re.match(r"INSERT INTO `t` \(([^)]*)\)", stmt).group(1)
    assert "`line_items.item_index`" in head and "`line_items.weight`" in head
    assert stmt.count("length(`line_items.item_ref`)") == 2, "both other members follow the first one written"
    assert "length(`tags`)" not in stmt, "an array outside a Nested structure keeps its own length"


def runtime_or_skip():
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


@pytest.mark.sandbox
def test_a_table_cut_by_its_sorting_keys_hour_and_a_nested_table_load():
    runtime_or_skip()
    from codecop.engines.clickhouse import ClickHouseSandbox
    hours = {"name": "hourly_rollup", "source": "real catalog", "create_sql": (
        "CREATE TABLE hourly_rollup (tenant_id String, `hour` DateTime, `order` String, `my col` UInt8, _version UInt64) "
        "ENGINE = ReplacingMergeTree(_version) ORDER BY (tenant_id, `hour`) SETTINGS index_granularity = 256")}
    nested = {"name": "baskets", "source": "real catalog", "create_sql": (
        "CREATE TABLE baskets (id UInt64, ts DateTime, line_items Nested(item_index UInt32, item_ref String)) "
        "ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY id")}
    profile = {"tables": [
        {"name": "hourly_rollup", "rows": 5000, "columns": [
            {"name": "tenant_id", "kind": "key", "distinct": 5}, {"name": "hour", "kind": "timestamp", "days_back": 20},
            {"name": "order", "kind": "key", "distinct": 3}, {"name": "my col", "kind": "int", "min": 0, "max": 1},
            {"name": "_version", "kind": "int", "min": 0, "max": 100}], "fixtures": []},
        {"name": "baskets", "rows": 3000, "columns": [
            {"name": "id", "kind": "unique"}, {"name": "ts", "kind": "timestamp", "days_back": 60},
            {"name": "line_items.item_ref", "kind": "text", "avg_len": 12}], "fixtures": []}]}
    window = "SELECT count() FROM hourly_rollup FINAL WHERE tenant_id = {t:String} AND hour >= now() - INTERVAL 2 DAY"
    rank = {"engine": "clickhouse", "table_definitions": [hours, nested], "candidates": [
        {"finding": "Q-001", "tables": ["hourly_rollup"], "variants": [], "baseline_sql": window, "params": {"t": "tenant_id_1"}}]}
    with ClickHouseSandbox("25.8") as sb:
        sb.realism = datagen.REALISM
        loaded = {t["name"]: t for t in bench.load_tables(sb, rank, profile, 5000, 1.0, lambda m: None)}
        assert loaded["hourly_rollup"]["ok"], loaded["hourly_rollup"].get("error")
        assert loaded["hourly_rollup"]["part_layout"]["parts_hold"] == "time ranges", "cut by the sorting key's `hour`, with no partition key"
        assert loaded["baskets"]["ok"], loaded["baskets"].get("error")
        same = sb.rows("SELECT countIf(length(line_items.item_index) != length(line_items.item_ref)) AS differ, count() AS n FROM baskets")[0]
        assert int(same["differ"]) == 0 and int(same["n"]) == 3000
        m = sb.measure(window, {"t": "tenant_id_1"}, 1)
        assert m.ok, m.error
