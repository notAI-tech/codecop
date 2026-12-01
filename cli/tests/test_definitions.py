"""Table definitions a benchmark is built from: merged per table, complete for what the candidates read, with the
schema's indexes (definitions.py, rank.merge_definitions), and the schema discover reads them from (ent, ALTER TABLE,
CREATE INDEX)."""

from pathlib import Path

from codecop import bench, blockers, definitions, rank
from codecop.discover import discover
from codecop.discover import schema as schema_mod
from codecop.discover import schema_ent

# batch 2 trimmed `orders` to what its own queries read; batch 3 kept every column, but its script began with a
# two-column `customers`, which the merge read as the definition of `orders`
BATCH_2 = [{"name": "orders", "inferred": True, "basis": "schema.go (columns trimmed)",
            "create_sql": "CREATE TABLE orders (id uuid PRIMARY KEY, customer_id uuid, status varchar, created_at timestamptz); "
                          "CREATE INDEX orders_customer ON orders (customer_id)"},
           {"name": "customers", "inferred": True, "basis": "",
            "create_sql": "CREATE TABLE customers (id uuid PRIMARY KEY, name varchar NOT NULL, slug varchar)"}]
BATCH_3 = [{"name": "orders", "inferred": True, "basis": "schema.go, all columns",
            "create_sql": "CREATE TABLE customers (id uuid PRIMARY KEY, name varchar NOT NULL DEFAULT '');\n"
                          "CREATE TABLE orders (\n id uuid PRIMARY KEY,\n customer_id uuid REFERENCES customers(id),\n status varchar,\n"
                          " created_at timestamptz,\n item_count bigint NOT NULL DEFAULT 0,\n total_cents bigint NOT NULL DEFAULT 0\n);\n"
                          "CREATE INDEX orders_customer ON orders (customer_id)"}]


def test_a_script_that_creates_two_tables_is_merged_by_the_table_it_is_named_for():
    merged = {d["name"]: d for d in rank.merge_definitions(BATCH_2 + BATCH_3, "postgres")}
    cols = rank._columns(merged["orders"]["create_sql"], "orders")[1]
    assert {"item_count", "total_cents"} <= set(cols), "the full definition of orders was dropped for the customers it began with"
    assert "CREATE TABLE customers" not in merged["orders"]["create_sql"]
    # customers keeps the definition a batch gave it as its own, not the two columns split out of orders' script
    assert "slug" in merged["customers"]["create_sql"]
    # the column list of the named table, not of the first CREATE TABLE in the script
    assert set(rank._columns(BATCH_3[0]["create_sql"], "orders")[1]) >= {"item_count"}
    assert set(rank._columns(BATCH_3[0]["create_sql"], "customers")[1]) == {"id", "name"}


def _rank(defs, sql, variants=()):
    return {"engine": "postgres", "engine_version": "17", "table_definitions": defs,
            "candidates": [{"finding": "Q-001", "id": "s1", "tables": ["orders"], "baseline_sql": sql, "params": {},
                            "variants": list(variants), "site": {"file": "a.go", "line": 1}}]}


INVENTORY = {"tables": [{"name": "orders", "engine": "", "test_only": False, "defined_at": ["app/ent/migrate/schema.go:10"],
                         "columns": [{"name": "id", "type": "uuid"}, {"name": "customer_id", "type": "uuid"},
                                     {"name": "status", "type": "varchar"}, {"name": "created_at", "type": "timestamptz"},
                                     {"name": "item_count", "type": "bigint"}, {"name": "total_cents", "type": "bigint"}],
                         "indexes": [{"name": "orders_customer", "columns": ["customer_id"], "unique": False},
                                     {"name": "order_status_created", "columns": ["status", "created_at"], "unique": False},
                                     {"name": "order_live", "columns": ["customer_id"], "unique": True, "where": "status = 'open'"}]}]}


def test_a_column_a_candidate_reads_is_taken_from_the_repositorys_schema():
    r = _rank(BATCH_2[:1], "SELECT COALESCE(SUM(total_cents), 0), COALESCE(SUM(item_count), 0) FROM orders WHERE customer_id = {c:uuid}")
    done, report = definitions.complete(r, INVENTORY)
    cols = rank._columns(done["table_definitions"][0]["create_sql"], "orders")[1]
    assert {"total_cents", "item_count"} <= set(cols)
    assert {(c["column"], c["type"]) for c in report["columns_added"]} == {("total_cents", "bigint"), ("item_count", "bigint")}
    assert "held_back" not in done["candidates"][0]
    # the schema's indexes the agent's copy left out are built too; a unique one as a plain index
    sql = done["table_definitions"][0]["create_sql"]
    assert "CREATE INDEX order_status_created ON orders (status, created_at)" in sql
    assert "CREATE INDEX order_live ON orders (customer_id) WHERE status = 'open'" in sql
    assert sql.count("orders_customer") == 1


def test_a_column_no_schema_has_holds_the_candidate_back_before_the_sandbox():
    r = _rank(BATCH_2[:1], "SELECT o.status, o.discount FROM orders o WHERE o.customer_id = {c:uuid}",
              variants=[{"kind": "index", "sql": "SELECT o.status FROM orders o WHERE o.customer_id = {c:uuid}",
                         "setup_sql": ["CREATE INDEX x ON orders (customer_id, refunded_at DESC)"]}])
    done, report = definitions.complete(r, INVENTORY)
    c = done["candidates"][0]
    assert c["held_back"]["reason"] == "definition_incomplete" and "orders.discount" in c["held_back"]["detail"]
    assert c["variants"][0]["held_back"]["columns"] == ["orders.refunded_at"]
    blocked = bench.blocked_by(c, [{"name": "orders", "ok": True}])
    assert blocked["reason"] == "definition_incomplete" and "orders.discount" in blocked["detail"]
    got = blockers.candidate_outcome("postgres", c, {"not_benchmarked": blocked, "baseline": {"ok": False}}, [], [], {}, {}, {})
    assert (got["state"], got["reason"]) == ("not_judged", "definition_incomplete")


def test_names_the_statement_defines_are_not_columns():
    sql = ("SELECT x AS total, arrayFilter(t -> t > 1, tags) FROM events WHERE total > 0 ORDER BY (a, b) DESC "
           "SETTINGS max_threads = 1, do_not_merge_across_partitions_select_final = 1")
    sure, either = definitions.columns_read(sql, "clickhouse")
    assert either == {frozenset({"events"}): {"x", "tags", "a", "b"}} and not sure
    sure, either = definitions.columns_read("WITH f AS (SELECT a FROM t1) SELECT f.a, t2.b FROM f JOIN t2 ON t2.id = f.a", "postgres")
    assert sure == {"t2": {"b", "id"}} and either == {frozenset({"t1"}): {"a"}}


def test_baseline_timeout_is_judged_at_the_scale_below():
    ok = {"finding": "Q-001", "baseline": {"ok": True, "read_rows": 10, "read_bytes": 8192, "result_rows": 1}, "variants": []}
    out = {"finding": "Q-001", "baseline": {"ok": False, "error": "ERROR:  canceling statement due to statement timeout"}, "variants": []}
    result = {"statement_timeout_s": 180.0, "scales": [
        {"fraction": 0.1, "tables": [{"name": "t", "ok": True, "rows": 200_000}], "findings": [ok]},
        {"fraction": 1.0, "tables": [{"name": "t", "ok": True, "rows": 2_000_000}], "findings": [out]}]}
    bench.judge_timeouts(result)
    rec = result["scales"][-1]["findings"][0]
    assert rec["baseline"]["ok"] and rec["judged_at"] == {"fraction": 0.1, "largest_table_rows": 200_000}
    assert rec["timed_out"]["largest_table_rows"] == 2_000_000 and rec["timed_out"]["statement_timeout_s"] == 180.0
    assert bench.summary(result)["benchmarked"] == 1
    # timed out at every scale: a fact, never a server error
    only = {"statement_timeout_s": 5.0, "scales": [{"fraction": 1.0, "tables": [{"name": "t", "ok": True, "rows": 9}],
                                                   "findings": [dict(out)]}]}
    bench.judge_timeouts(only)
    rec = only["scales"][0]["findings"][0]
    got = blockers.candidate_outcome("postgres", {"finding": "Q-001"}, rec, [], [], {}, {}, {})
    assert (got["state"], got["reason"]) == ("not_judged", "baseline_timed_out") and got["evidence"]["timed_out"]["fraction"] == 1.0


ENT = '''// Code generated by ent, DO NOT EDIT.

package migrate

import (
	"entgo.io/ent/dialect/entsql"
	"entgo.io/ent/dialect/sql/schema"
	"entgo.io/ent/schema/field"
)

var (
	// OrdersColumns holds the columns for the "orders" table.
	OrdersColumns = []*schema.Column{
		{Name: "id", Type: field.TypeUUID},
		{Name: "created_at", Type: field.TypeTime},
		{Name: "status", Type: field.TypeEnum, Enums: []string{"open", "done"}},
		{Name: "note", Type: field.TypeString, Nullable: true, Size: 2048},
		{Name: "body", Type: field.TypeString, Nullable: true, Size: 2147483647},
		{Name: "item_count", Type: field.TypeInt, Default: 0},
		{Name: "price", Type: field.TypeFloat64},
		{Name: "meta", Type: field.TypeJSON, Nullable: true},
		{Name: "token", Type: field.TypeString, Unique: true},
		{Name: "customer_id", Type: field.TypeUUID, Nullable: true},
	}
	// OrdersTable holds the schema information for the "orders" table.
	OrdersTable = &schema.Table{
		Name:       "orders",
		Columns:    OrdersColumns,
		PrimaryKey: []*schema.Column{OrdersColumns[0]},
		Indexes: []*schema.Index{
			{
				Name:    "order_customer_id_status",
				Unique:  false,
				Columns: []*schema.Column{OrdersColumns[9], OrdersColumns[2]},
			},
			{
				Name:    "order_open",
				Unique:  true,
				Columns: []*schema.Column{OrdersColumns[9]},
				Annotation: &entsql.IndexAnnotation{
					Where: "status = 'open'",
				},
			},
		},
	}
)
'''


def test_ent_migrate_schema_is_read_with_types_and_indexes():
    assert schema_ent.is_ent_schema("app/ent/migrate/schema.go", ENT)
    (t,) = schema_ent.find_tables("app/ent/migrate/schema.go", ENT)
    types = {c["name"]: c["type"] for c in t.columns}
    assert types == {"id": "uuid", "created_at": "timestamptz", "status": "varchar", "note": "varchar(2048)", "body": "varchar",
                     "item_count": "bigint", "price": "double precision", "meta": "jsonb", "token": "varchar", "customer_id": "uuid"}
    assert t.primary_key == "id" and t.types_for == "postgres"
    assert t.indexes == [{"name": "order_customer_id_status", "columns": ["customer_id", "status"], "unique": False},
                         {"name": "order_open", "columns": ["customer_id"], "unique": True, "where": "status = 'open'"},
                         {"name": "orders_token_key", "columns": ["token"], "unique": True}]


def test_discover_reads_ent_alter_table_and_create_index(tmp_path: Path):
    files = {
        "app/ent/migrate/schema.go": ENT,
        "app/migrations/V002__more.sql": "ALTER TABLE orders ADD COLUMN IF NOT EXISTS refunded_at timestamptz;\n"
                                         "ALTER TABLE orders ADD COLUMN discount numeric(10,2), ADD CONSTRAINT x CHECK (discount >= 0);\n"
                                         "CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_refunded ON orders (refunded_at DESC) WHERE refunded_at IS NOT NULL;\n",
        "app/main.go": "package main\n\nimport _ \"github.com/lib/pq\"\n\nfunc main() {}\n",
    }
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    inv = discover(tmp_path)
    t = next(t for t in inv["tables"] if t["name"] == "orders")
    names = [c["name"] for c in t["columns"]]
    assert names[-2:] == ["refunded_at", "discount"] and t["added_columns"]
    assert {"name": "orders_refunded", "columns": ["refunded_at"], "unique": False, "where": "refunded_at IS NOT NULL",
            "at": "app/migrations/V002__more.sql:3"} in t["indexes"]
    assert t["defined_at"][0] == "app/ent/migrate/schema.go:26"


def test_sql_index_and_added_column_finders():
    ix = schema_mod.find_indexes("m.sql", "CREATE UNIQUE INDEX u ON public.users USING btree (email) INCLUDE (name);\n"
                                          "CREATE INDEX e ON users ((lower(email)));")
    assert ix[0] == {"table": "public.users", "name": "u", "unique": True, "columns": ["email"], "include": ["name"], "at": "m.sql:1"}
    assert ix[1]["expr"] == "(lower(email))" and "columns" not in ix[1]
    added = schema_mod.find_added_columns("m.sql", "ALTER TABLE t ADD COLUMN a double precision, ADD b text[], ADD PRIMARY KEY (a);")
    assert [(a["column"], a["type"]) for a in added] == [("a", "double precision"), ("b", "text[]")]


def test_the_statement_timeout_is_a_setting():
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.engines.postgres import PostgresSandbox
    pg = PostgresSandbox.__new__(PostgresSandbox)
    assert "statement_timeout = '180000ms'" in pg.SESSION
    pg.set_statement_timeout(2.5)
    assert "statement_timeout = '2500ms'" in pg.SESSION
    ch = ClickHouseSandbox.__new__(ClickHouseSandbox)
    ch.query_limits = {"max_execution_time": 180}
    ch.set_statement_timeout(30)
    assert ch.query_limits["max_execution_time"] == 30.0
