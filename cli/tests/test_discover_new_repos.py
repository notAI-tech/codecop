"""Discovery of further framework and library shapes."""

from codecop import mechanism
from codecop.discover import probes as P
from codecop.sqlinfo import analyze

PR = {p["lib"]: p for p in P.PROBES}


def _drop(lib, src, models=frozenset()):
    m = PR[lib]["rx"].search(src)
    assert m is not None
    return P._not_a_statement(lib, m, src, set(models))


def test_probe_hits_that_send_no_statement_are_not_missed_sites():
    assert _drop("activerecord", "x = Plans::CreateService::LEGACY_FIELDS.find { params.key?(it) }")
    assert _drop("activerecord", "::Stripe::Checkout::Session.create(params)", {"Invoice"})
    assert _drop("activerecord", "Deduction.none", {"Deduction"})
    assert not _drop("activerecord", "BillableMetric.find_by(id: 1)", {"BillableMetric"})
    assert _drop("knex", "await knex.schema.alterTable(T, (t) => {})")
    assert _drop("knex", "this.database.raw(\n  'coalesce(sum(x), 0) as x')")
    assert not _drop("knex", "await knex.raw('select 1')")
    assert _drop("sqlalchemy", "ref = REFERENCE_CONNECTORS.get(kind, 'mysql')")
    assert not _drop("sqlalchemy", "self._session.get(Model, 1)")
    assert not _drop("sqlalchemy", "conn.execute(text(q))")


def test_rust_inline_test_modules_are_test_code_for_the_probes():
    src = 'fn a() { sqlx::query("select 1"); }\n#[cfg(test)]\nmod tests {\n  fn t() { sqlx::query("select 2"); }\n}\nfn b() {}\n'
    spans = P._rust_test_spans(src)
    assert len(spans) == 1
    a, b = spans[0]
    assert src.index("select 2") in range(a, b) and src.index("select 1") not in range(a, b)
    assert src.index("fn b") >= b


def test_sqlite_numbered_parameters_parse():
    info = analyze("SELECT value FROM meta WHERE key = ?1 AND n > ?2", "sqlite")
    assert info.parse_ok and info.kind == "select" and info.tables == ["meta"]


def test_value_helpers_of_sql_template_libraries_are_values():
    sql = "SELECT * FROM events WHERE project_id = «sql.string(projectId)» AND created_at BETWEEN toDateTime(«sql.string(a)») AND «sql.uint64(n)»"
    assert mechanism.obtained_of(sql) == "obtained"
    assert mechanism.obtained_of("SELECT * FROM «sql.id(table)» WHERE a = 1") == "partial"


def test_clickhouse_column_types_nest_and_quoted_keywords_are_columns():
    from codecop.discover.schema import find_tables
    ddl = """CREATE TABLE t (
    `id` UUID,
    `index` UInt64,
    `statuses` SimpleAggregateFunction(groupUniqArrayArray, Array(Enum8('a' = 1, 'b' = 2))),
    `data` String CODEC(ZSTD(3))
) ENGINE = AggregatingMergeTree ORDER BY id"""
    cols = {c["name"]: c["type"] for c in find_tables("m.sql", ddl)[0].columns}
    assert cols["index"] == "UInt64"
    assert cols["statuses"] == "SimpleAggregateFunction(groupUniqArrayArray, Array(Enum8('a' = 1, 'b' = 2)))"
    assert cols["data"] == "String"
