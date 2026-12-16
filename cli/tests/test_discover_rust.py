"""Rust extractor: each way the SQL argument of a database call is resolved."""

from __future__ import annotations

from pathlib import Path

from codecop.discover.base import load_rules
from codecop.discover.rust import extract


def run(tmp_path: Path, files: dict[str, str]):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    rels = sorted(r for r in files if r.endswith(".rs"))
    return extract(tmp_path, rels, load_rules("rust"))


def one(tmp_path: Path, src: str, **more: str):
    files = {"src/lib.rs": src}
    files.update(more)
    sites = [s for s in run(tmp_path, files) if s.known_sink and s.resolution != "parameter"]
    assert len(sites) == 1, [(s.line, s.sink, s.resolution, s.sql) for s in sites]
    return sites[0]


# ---- literals -------------------------------------------------------------


# ---- format! --------------------------------------------------------------


def test_format_argument_is_function_call(tmp_path):
    s = one(tmp_path, '''
fn table(kind: &str) -> String { format!("logs_{kind}") }
fn a(client: &Client) { client.query(&format!("SELECT 1 FROM {} WHERE x = ?", table("app"))); }
''')
    assert s.sql == "SELECT 1 FROM logs_app WHERE x = ?"


# ---- identifiers ----------------------------------------------------------


def test_push_str_plus_eq_write(tmp_path):
    arms = run(tmp_path, {"src/lib.rs": '''
use std::fmt::Write;
fn a(client: &Client, tenant: Option<&str>, n: usize) {
    let mut sql = String::from("SELECT a FROM t WHERE 1 = 1");
    sql.push_str(" AND b = 2");
    if tenant.is_some() {
        sql.push_str(" AND tenant = ?");
    } else {
        sql.push_str(" AND tenant IS NULL");
    }
    sql += " ORDER BY a";
    write!(sql, " LIMIT {}", n).unwrap();
    sql.push(';');
    client.query(&sql);
    sql.push_str(" never part of the query");
}
'''})
    arms = [s for s in arms if s.known_sink]
    # one statement per arm of the if / else; what is pushed after the if belongs to both
    assert sorted(s.sql for s in arms) == [
        "SELECT a FROM t WHERE 1 = 1 AND b = 2 AND tenant = ? ORDER BY a LIMIT «n»;",
        "SELECT a FROM t WHERE 1 = 1 AND b = 2 AND tenant IS NULL ORDER BY a LIMIT «n»;"]
    assert {s.resolution for s in arms} == {"template"} and len({s.line for s in arms}) == 1


def test_constant_from_another_file(tmp_path):
    sites = run(tmp_path, {
        "src/a/mod.rs": '''
use super::b::sql;
use crate::c::OTHER_SQL;
fn a(c: &Client) {
    c.query(sql::ROWS_SQL);
    c.query(OTHER_SQL);
    c.query(UNIQUE_SQL);
    c.query(AMBIGUOUS_SQL);
}
''',
        "src/b/sql.rs": 'pub const ROWS_SQL: &str = "SELECT rows FROM b";\npub const AMBIGUOUS_SQL: &str = "SELECT 1 FROM b";\n',
        "src/c.rs": 'pub const OTHER_SQL: &str = "SELECT other FROM c";\npub const ROWS_SQL: &str = "SELECT rows FROM c";\n'
                    'pub const AMBIGUOUS_SQL: &str = "SELECT 1 FROM c";\n',
        "src/d.rs": 'pub const UNIQUE_SQL: &str = "SELECT uniq FROM d";\n',
    })
    by_expr = {s.expr: s for s in sites}
    assert by_expr["sql::ROWS_SQL"].sql == "SELECT rows FROM b"          # the module named in the path
    assert by_expr["OTHER_SQL"].sql == "SELECT other FROM c"            # the `use` line
    assert by_expr["UNIQUE_SQL"].sql == "SELECT uniq FROM d"            # one value in the repo
    assert by_expr["AMBIGUOUS_SQL"].sql is None and by_expr["AMBIGUOUS_SQL"].resolution == "unresolved"


def test_include_str(tmp_path):
    files = {
        "src/q/mod.rs": '''
const USERS_SQL: &str = include_str!("sql/users.sql");
fn a(c: &Client) {
    c.query(USERS_SQL);
    c.query(include_str!("sql/users.sql"));
    c.query(&USERS_SQL.replace("{tenant_filter}", "tenant = ?"));
}
''',
        "src/q/sql/users.sql": "-- users\nSELECT id FROM users WHERE {tenant_filter}\n",
    }
    sites = run(tmp_path, files)
    assert [s.resolution for s in sites] == ["file", "file", "template"]
    assert sites[0].sql == "-- users\nSELECT id FROM users WHERE {tenant_filter}\n"
    assert sites[2].sql == "-- users\nSELECT id FROM users WHERE tenant = ?\n"


def test_function_in_another_file_and_tail_if(tmp_path):
    s = one(tmp_path, '''
mod sql;
fn a(c: &Client, keyed: bool) { c.query(&sql::rows_sql(keyed)); }
''', **{"src/sql.rs": '''
pub fn rows_sql(keyed: bool) -> String {
    if keyed {
        "SELECT k FROM t WHERE key = ?".to_string()
    } else {
        "SELECT k FROM t".to_string()
    }
}
'''})
    assert s.sql == "SELECT k FROM t WHERE key = ?"
    assert s.resolution == "template"       # one of two branches


def test_tuple_let_and_closure(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
fn pair() -> (String, usize) { ("SELECT p FROM t".to_string(), 2) }
fn a(c: &Client) {
    let wrap = |body: &str| format!("SELECT * FROM ({body}) LIMIT 5");
    let (first, second) = ("SELECT 1 FROM a", wrap("SELECT 2 FROM b"));
    let (third, _n) = pair();
    c.query(first);
    c.query(&second);
    c.query(&third);
}
'''})
    assert [s.sql for s in sites] == ["SELECT 1 FROM a", "SELECT * FROM (SELECT 2 FROM b) LIMIT 5", "SELECT p FROM t"]


def test_macro_rules_concat(tmp_path):
    s = one(tmp_path, '''
macro_rules! scoped_sql {
    ($filter:literal) => {
        concat!("SELECT a FROM t WHERE tenant = ?", $filter, " ORDER BY a")
    };
}
const BY_EMAIL_SQL: &str = scoped_sql!(" AND email = ?");
fn a(c: &Client) { c.query(BY_EMAIL_SQL); }
''')
    assert s.sql == "SELECT a FROM t WHERE tenant = ? AND email = ? ORDER BY a"


def test_join_and_for_over_statements(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
const CREATE: [&str; 2] = ["CREATE TABLE a (x Int8)", "CREATE TABLE b (y Int8)"];
async fn a(c: &Client, both: bool) {
    let mut branches = vec!["SELECT 1 FROM a"];
    if both { branches.push("SELECT 2 FROM b"); }
    c.query(&branches.join(" UNION ALL "));
    for statement in CREATE {
        c.query(statement).execute().await;
    }
}
'''})
    assert sites[0].sql == "SELECT 1 FROM a UNION ALL SELECT 2 FROM b" and sites[0].resolution == "template"
    assert [s.sql for s in sites[1:]] == ["CREATE TABLE a (x Int8)", "CREATE TABLE b (y Int8)"]
    assert all(s.in_loop for s in sites[1:])


def test_loop_over_queries_preserves_boundaries(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
use rusqlite::Connection;
fn purge(tx: &Connection) {
    let statements = ["DELETE FROM a WHERE name = 'x;y'", "DELETE FROM b", "DELETE FROM b"];
    for statement in statements { tx.prepare(statement).unwrap(); }
}
'''})
    assert [s.sql for s in sites] == ["DELETE FROM a WHERE name = 'x;y'", "DELETE FROM b"]


# ---- wrappers -------------------------------------------------------------

WRAPPER = '''
pub struct Observed { inner: clickhouse::Client }
impl Observed {
    pub fn query_redacted(&self, sql: &str) -> Query { self.inner.query(sql) }
    pub fn run_query(&self, label: &str, sql: impl Into<String>) -> Query {
        let sql = sql.into();
        self.inner.query(&sql)
    }
    pub fn url(&self, tenant: &str) -> Query { self.http.query(tenant) }
}
pub fn fetch_rows(client: &Observed, sql: &str) -> Query { client.query_redacted(sql) }
'''


def test_wrapper_site_is_parameter_and_becomes_a_sink(tmp_path):
    sites = run(tmp_path, {
        "src/observed.rs": WRAPPER,
        "src/lib.rs": '''
use crate::observed::fetch_rows;
fn a(o: &Observed) {
    o.query_redacted("SELECT a FROM t");
    o.run_query("label", "SELECT b FROM t");
    fetch_rows(o, "SELECT c FROM t");
    o.url("SELECT not_a_wrapper FROM t");
}
''',
    })
    wrappers = [s for s in sites if s.resolution == "parameter"]
    assert sorted(s.symbol for s in wrappers) == ["Observed::query_redacted", "Observed::run_query", "fetch_rows"]
    assert all(s.sql is None and s.known_sink for s in wrappers)
    callers = {s.sink: s for s in sites if s.file == "src/lib.rs" and s.known_sink}
    assert callers["o.query_redacted"].sql == "SELECT a FROM t"
    assert callers["o.run_query"].sql == "SELECT b FROM t"         # second argument, found from the wrapper
    assert callers["fetch_rows"].sql == "SELECT c FROM t"
    assert all(s.engine_hint == "clickhouse" for s in callers.values())
    # `url` passes a parameter that is not SQL by name: not a wrapper, the string is still reported
    loose = [s for s in sites if not s.known_sink]
    assert [(s.kind, s.sink, s.sql) for s in loose] == [("call", "o.url", "SELECT not_a_wrapper FROM t")]


def test_local_closure_wrapper(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
fn a(state: &State) {
    let scoped = |sql: &str| state.clickhouse.query(sql).bind(1);
    let rows = scoped("SELECT a FROM t");
    let more = scoped(&format!("SELECT b FROM {}", "u"));
}
'''})
    assert [(s.resolution, s.sql, s.sink) for s in sites] == [
        ("parameter", None, "state.clickhouse.query"),
        ("literal", "SELECT a FROM t", "scoped"),
        ("literal", "SELECT b FROM u", "scoped"),
    ]


def test_struct_field_builder(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
pub struct Sql { text: String, values: Vec<Value> }
impl Sql {
    pub fn new(text: impl Into<String>) -> Self { Self { text: text.into(), values: Vec::new() } }
    pub fn push(&mut self, text: &str) -> &mut Self { self.text.push_str(text); self }
    pub fn query(&self, client: &Client) -> Query { client.query(&self.text) }
}
fn a(filter: Sql) -> Sql {
    let mut sql = Sql::new("SELECT a FROM t");
    sql.push(" WHERE b = ?");
    sql.append(filter);
    sql
}
'''})
    assert [(s.symbol, s.resolution) for s in sites] == [("Sql::query", "parameter"), ("a", "template")]
    assert sites[1].sql == "SELECT a FROM t WHERE b = ?«filter»" and sites[1].sink == "Sql::new"


# ---- QueryBuilder ---------------------------------------------------------


# ---- site fields ----------------------------------------------------------


# ---- what is not recorded -------------------------------------------------




def test_forward_migrations_inside_macro_keep_references_and_additions(tmp_path):
    from codecop.discover import discover
    from codecop.loopschema import sqlite_definition

    (tmp_path / "migrations.rs").write_text('''
use rusqlite_migration::{Migrations, M};
fn db() {
    Migrations::new(vec![
        M::up("CREATE TABLE owners (id INTEGER PRIMARY KEY)"),
        M::up_with_hook(
            // stored with the parent
            "CREATE TABLE items (id INTEGER PRIMARY KEY, owner INTEGER REFERENCES owners(id))", populate),
        M::up("ALTER TABLE items ADD COLUMN note TEXT").down("ALTER TABLE items DROP COLUMN note")
    ]);
}
''')
    inv = discover(tmp_path)
    definition = sqlite_definition(inv, "items")
    assert "REFERENCES owners" in definition["create_sql"] and "note TEXT" in definition["create_sql"]
    assert not definition["inferred"]
    assert not any("DROP COLUMN" in (s.get("sql") or "") for s in inv["call_sites"])
