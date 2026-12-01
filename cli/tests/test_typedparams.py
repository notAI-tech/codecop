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


def test_clickhouse_with_alias_typed_by_its_use():
    b = bind("WITH ? AS ids SELECT 1 FROM t x WHERE x.id = ? AND tenant_id IN ids", "clickhouse", CH)
    assert "{p1:Array(String)} AS ids" in b.sql and "x.id = {p2:UUID}" in b.sql


def test_postgres_cast_and_insert_columns():
    b = bind("INSERT INTO users (id, email, n) VALUES ($1, $2, $3::bigint)", "postgres", PG)
    assert b.sql == "INSERT INTO users (id, email, n) VALUES ({p1:uuid}, {p2:text}, {p3:bigint})"
    assert b.basis["p3"] == "cast"


def test_jsonb_question_mark_is_not_a_placeholder_next_to_dollar_binds():
    b = bind("SELECT * FROM users WHERE data ? 'k' AND id = $1", "postgres", PG)
    assert b.sql == "SELECT * FROM users WHERE data ? 'k' AND id = {p1:uuid}"


def test_runtime_parts_and_shared_ctes():
    assert has_runtime_part("SELECT a FROM t {scope} AND x")
    assert not has_runtime_part("SELECT jsonb_set(x, '{instructions}', y)") and not has_runtime_part("SELECT {a:String}")
    got = cte_bodies([{"sql": "ev AS (SELECT a FROM (SELECT 1) x)"}])
    assert got["ev"]["text"] == "ev AS (SELECT a FROM (SELECT 1) x)"
