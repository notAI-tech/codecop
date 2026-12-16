"""Typed parameters: each placeholder spelling is typed from the column it is compared with."""

from codecop.typedparams import bind
from codecop.sandboxschema import has_runtime_part, cte_bodies

CH = {"t": {"id": "UUID", "ts": "DateTime64(3)", "tags": "Array(String)", "n": "UInt32", "tenant_id": "LowCardinality(String)"}}
PG = {"users": {"id": "uuid", "email": "text", "n": "integer"}}


def test_clickhouse_positional_typed_by_column_and_context():
    b = bind("SELECT * FROM t WHERE tenant_id = ? AND id IN ? AND has(tags, ?) AND ts >= toDateTime(?) LIMIT ? OFFSET ?", "clickhouse", CH)
    assert b.sql == ("SELECT * FROM t WHERE tenant_id = {p1:String} AND id IN {p2:Array(UUID)} AND has(tags, {p3:String}) "
                     "AND ts >= toDateTime({p4:String}) LIMIT {p5:UInt64} OFFSET {p6:UInt64}")
    assert b.params["p5"] == 100 and b.params["p6"] == 0 and not b.untyped


def test_runtime_parts_and_shared_ctes():
    assert has_runtime_part("SELECT a FROM t {scope} AND x")
    assert not has_runtime_part("SELECT jsonb_set(x, '{instructions}', y)") and not has_runtime_part("SELECT {a:String}")
    got = cte_bodies([{"sql": "ev AS (SELECT a FROM (SELECT 1) x)"}])
    assert got["ev"]["text"] == "ev AS (SELECT a FROM (SELECT 1) x)"


def test_sqlite_is_uses_matching_column_for_nullable_equality():
    b = bind("SELECT * FROM users u WHERE (:all_profiles OR u.email IS :email) AND n IS NOT :n", "sqlite", PG)
    assert b.columns == {"email": ("users", "email")}
    assert b.ops["email"] == "=" and "u.email IS " in b.sql
