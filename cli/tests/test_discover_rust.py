"""Rust extractor: each way the SQL argument of a database call is resolved."""

from __future__ import annotations

from pathlib import Path

from codecop.discover.base import load_rules
from codecop.discover.rust import decode_literal, expand_use, extract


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

def test_decode_literal():
    assert decode_literal('"a\\n\\"b\\""') == 'a\n"b"'
    assert decode_literal('r#"a "b" \\n"#') == 'a "b" \\n'
    assert decode_literal('"SELECT a \\\n         FROM t"') == "SELECT a FROM t"
    assert decode_literal('"\\u{41}\\x42"') == "AB"


def test_expand_use():
    assert expand_use("use a::{b, c::d as e, f::*};") == {"b": ["a", "b"], "e": ["a", "c", "d"], "*": [["a", "f"]]}
    assert expand_use("pub(crate) use super::sql;") == {"sql": ["super", "sql"]}


def test_string_literal_method_sink(tmp_path):
    s = one(tmp_path, '''
struct Repo { client: Client }
impl Repo {
    async fn count(&self) -> u64 {
        self.client.query("SELECT count() FROM events WHERE tenant = ?").bind(1).fetch_one().await
    }
}
''')
    assert s.sql == "SELECT count() FROM events WHERE tenant = ?"
    assert (s.resolution, s.symbol, s.engine_hint, s.line) == ("literal", "Repo::count", "clickhouse", 5)
    assert s.sink == "self.client.query" and s.language == "rust" and s.kind == "call"
    assert not s.in_loop and not s.is_test


def test_raw_string_and_line_continuation(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
async fn a(pool: &PgPool) {
    sqlx::query_as::<_, Row>(r#"SELECT "id" FROM users WHERE id = $1"#).fetch_one(pool).await;
    sqlx::query("UPDATE users AS u \\
                 SET name = $1 \\
                 WHERE u.id = $2").execute(pool).await;
}
'''})
    assert [s.sql for s in sites] == ['SELECT "id" FROM users WHERE id = $1', "UPDATE users AS u SET name = $1 WHERE u.id = $2"]
    assert [s.sink for s in sites] == ["sqlx::query_as", "sqlx::query"]
    assert all(s.engine_hint == "postgres" and s.resolution == "literal" for s in sites)


def test_path_sink_through_use_and_short_statements(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
use sqlx::{query, query_scalar};
async fn a(pool: &PgPool) {
    query("SELECT 1").execute(pool).await;
    query_scalar::<_, i64>("SET LOCAL lock_timeout = '2s'").fetch_one(pool).await;
    other::query("SELECT 2");
}
'''})
    assert [s.sql for s in sites] == ["SELECT 1", "SET LOCAL lock_timeout = '2s'"]


def test_concat(tmp_path):
    s = one(tmp_path, '''
const TAIL: &str = " WHERE id = $1";
fn a() { sqlx::query(concat!("SELECT a ", "FROM t", TAIL)); }
''')
    assert s.sql == "SELECT a FROM t WHERE id = $1"
    assert s.resolution == "constant"


# ---- format! --------------------------------------------------------------

def test_format_positional_indexed_named_inline(tmp_path):
    s = one(tmp_path, '''
const TABLE: &str = "events_archive";
fn a(client: &Client, limit: usize, cols: &[String]) {
    let window = 30;
    client.query(&format!(
        "SELECT {} FROM {TABLE} WHERE a = {0:?} AND b IN ({list}) AND day > {window} AND m = '{{}}' LIMIT {limit}",
        cols.join(", "),
        list = build_list(cols),
    ));
}
''')
    assert s.sql == ("SELECT «cols.join(\", \")» FROM events_archive WHERE a = «cols.join(\", \")» AND b IN («build_list(cols)») "
                     "AND day > 30 AND m = '{}' LIMIT «limit»")
    assert s.resolution == "template"


def test_format_all_constant_is_constant(tmp_path):
    s = one(tmp_path, '''
const COLUMNS: &str = "id, name";
const LIMIT: usize = 1_000;
fn a(pool: &PgPool) { sqlx::query(&format!("SELECT {COLUMNS} FROM users LIMIT {}", LIMIT)); }
''')
    assert s.sql == "SELECT id, name FROM users LIMIT 1000"
    assert s.resolution == "constant"


def test_format_argument_is_function_call(tmp_path):
    s = one(tmp_path, '''
fn table(kind: &str) -> String { format!("logs_{kind}") }
fn a(client: &Client) { client.query(&format!("SELECT 1 FROM {} WHERE x = ?", table("app"))); }
''')
    assert s.sql == "SELECT 1 FROM logs_app WHERE x = ?"


# ---- identifiers ----------------------------------------------------------

def test_let_binding_and_conversions(tmp_path):
    s = one(tmp_path, '''
fn a(client: &Client) {
    let sql = String::from("SELECT a FROM t");
    let sql = sql.as_str().to_owned().clone();
    client.query(&*sql.to_string());
}
''')
    assert (s.sql, s.resolution, s.expr) == ("SELECT a FROM t", "constant", "&*sql.to_string()")


def test_let_scopes_are_respected(tmp_path):
    s = one(tmp_path, '''
fn a(client: &Client, flag: bool) {
    let sql = "SELECT outer_col FROM t";
    if flag {
        let sql = "SELECT inner_col FROM t";
        drop(sql);
    }
    client.query(sql);
}
''')
    assert s.sql == "SELECT outer_col FROM t"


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


def test_unconditional_pushes_stay_constant(tmp_path):
    s = one(tmp_path, '''
fn a(client: &Client) {
    let mut sql = String::new();
    sql.push_str("SELECT a");
    sql.push_str(" FROM t");
    client.query(&sql);
}
''')
    assert (s.sql, s.resolution) == ("SELECT a FROM t", "constant")


def test_helper_taking_mut_reference_is_marked(tmp_path):
    s = one(tmp_path, '''
fn a(client: &Client, f: &Filter) {
    let mut sql = String::from("SELECT a FROM t WHERE x = 1");
    push_filters(&mut sql, f);
    client.query(&sql);
}
''')
    assert s.sql == "SELECT a FROM t WHERE x = 1«push_filters(…)»"
    assert s.resolution == "template"


def test_const_static_in_file_impl_and_fn(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
const TOP_SQL: &str = "SELECT top FROM t";
static LAZY_SQL: LazyLock<String> = LazyLock::new(|| format!("{TOP_SQL} WHERE x = 1"));
struct R;
impl R {
    const OWN_SQL: &'static str = "SELECT own FROM t";
    fn a(&self, c: &Client) {
        const LOCAL_SQL: &str = "SELECT local FROM t";
        c.query(TOP_SQL);
        c.query(&LAZY_SQL);
        c.query(Self::OWN_SQL);
        c.query(LOCAL_SQL);
    }
}
'''})
    assert [s.sql for s in sites] == ["SELECT top FROM t", "SELECT top FROM t WHERE x = 1", "SELECT own FROM t", "SELECT local FROM t"]
    assert {s.resolution for s in sites} == {"constant"}
    assert {s.symbol for s in sites} == {"R::a"}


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


def test_replace_chain(tmp_path):
    s = one(tmp_path, '''
const TEMPLATE: &str = "SELECT {columns} FROM {table} WHERE {filter}";
const TABLE: &str = "events";
fn a(c: &Client, filter: &str, cols: &[&str]) {
    let sql = TEMPLATE
        .replace("{table}", TABLE)
        .replace("{filter}", filter)
        .replace("{columns}", &cols.join(","))
        .replace("{absent}", "x");
    c.query(&sql);
}
''')
    assert s.sql == 'SELECT «cols.join(",")» FROM events WHERE «filter»'
    assert s.resolution == "template"


def test_same_file_function_with_bound_arguments(tmp_path):
    s = one(tmp_path, '''
const BASE: &str = "SELECT a FROM t WHERE {scope}";
fn scoped(template: &str, scope: &str, limit: usize) -> String {
    let body = template.replace("{scope}", scope);
    format!("{body} LIMIT {limit}")
}
struct R;
impl R {
    fn tail(&self) -> &'static str { " SETTINGS max_threads = 2" }
    fn a(&self, c: &Client, n: usize) {
        let sql = scoped(BASE, "tenant = ?", n) + self.tail();
        c.query(&sql);
    }
}
''')
    assert s.sql == "SELECT a FROM t WHERE tenant = ? LIMIT «n» SETTINGS max_threads = 2"
    assert s.resolution == "template"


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
    assert sites[1].sql == "CREATE TABLE a (x Int8);\nCREATE TABLE b (y Int8)" and sites[1].in_loop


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

def test_query_builder_pushes(tmp_path):
    s = one(tmp_path, '''
use sqlx::{Postgres, QueryBuilder};
async fn a(pool: &PgPool, tenant: &str, ids: &[i64], limit: i64) {
    let mut qb = QueryBuilder::<Postgres>::new("SELECT id FROM items WHERE tenant = ");
    qb.push_bind(tenant);
    if !ids.is_empty() {
        qb.push(" AND id = ANY(").push_bind(ids).push(")");
    }
    qb.push(" LIMIT ").push_bind(limit);
    qb.build().fetch_all(pool).await;
}
''')
    assert s.sql == "SELECT id FROM items WHERE tenant = $1 AND id = ANY($2) LIMIT $3"
    assert (s.resolution, s.engine_hint, s.sink) == ("template", "postgres", "QueryBuilder::new")


# ---- site fields ----------------------------------------------------------

def test_in_loop_and_tests(tmp_path):
    sites = run(tmp_path, {
        "src/lib.rs": '''
async fn a(c: &Client, ids: &[u8]) {
    for id in ids { c.query("SELECT a FROM in_for WHERE id = ?").bind(id); }
    let all = ids.iter().map(|id| c.query("SELECT a FROM in_map WHERE id = ?").bind(id));
    let one = Some(1).map(|id| c.query("SELECT a FROM in_option WHERE id = ?"));
    while more() { loop { c.query("SELECT a FROM in_loop"); } }
    c.query("SELECT a FROM straight");
}
#[cfg(test)]
mod tests {
    #[tokio::test]
    async fn t() { client().query("SELECT a FROM in_test_mod"); }
}
#[test]
fn bare() { client().query("SELECT a FROM in_test_fn"); }
mod prod { fn p(c: &Client) { c.query("SELECT a FROM prod_mod"); } }
#[cfg(test)]
mod more_tests;
''',
        "src/more_tests.rs": 'fn x(c: &Client) { c.query("SELECT a FROM declared_test_mod"); }\n',
        "tests/it.rs": 'fn y(c: &Client) { c.query("SELECT a FROM tests_dir"); }\n',
    })
    by_table = {s.sql.split(" FROM ")[1].split()[0]: s for s in sites}
    assert {k for k, s in by_table.items() if s.in_loop} == {"in_for", "in_map", "in_loop"}
    assert {k for k, s in by_table.items() if s.is_test} == {"in_test_mod", "in_test_fn", "declared_test_mod", "tests_dir"}
    assert by_table["in_test_mod"].symbol == "t" and by_table["prod_mod"].symbol == "p"


def test_calls_inside_macros_are_found(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
async fn a(c: &Client, pool: &PgPool) {
    let (x, y) = tokio::try_join!(
        c.query("SELECT a FROM in_join").fetch_all::<Row>(),
        async { sqlx::query("SELECT b FROM in_join_block").fetch_all(pool).await },
    )?;
}
'''})
    assert [s.sql for s in sites] == ["SELECT a FROM in_join", "SELECT b FROM in_join_block"]


def test_engine_hint_from_use_lines(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
use rusqlite::Connection;
fn a(conn: &Connection) { conn.execute("DELETE FROM t WHERE id = ?1", [1]); }
'''})
    assert [(s.engine_hint, s.sql) for s in sites] == [("sqlite", "DELETE FROM t WHERE id = ?1")]


# ---- what is not recorded -------------------------------------------------

def test_non_sql_and_implausible_calls_are_dropped(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
fn a(http: &reqwest::Client, url: &Url, map: &Map, c: &Client, pairs: &[(String, String)]) {
    http.get("https://x").query(&[("limit", "10")]);
    let q = url.query();
    map.query("not sql at all");
    Request::new(Method::GET).query(pairs);
    let query = vec![("a", "b")];
    c.query(&query);
    task.execute(&mut conn);
    assert!(text.contains("SELECT a FROM t WHERE b"));
}
'''})
    assert sites == []


def test_unresolved_plausible_call_is_kept(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
fn a(state: &State, plan: &Plan, pool: &PgPool) {
    state.clickhouse.query(&plan.sql);
    sqlx::query(&plan.statement).execute(pool);
}
'''})
    assert [(s.resolution, s.sql, s.expr) for s in sites] == [
        ("unresolved", None, "&plan.sql"), ("unresolved", None, "&plan.statement")]
    assert all(s.known_sink for s in sites)


def test_loose_sql_strings(tmp_path):
    sites = run(tmp_path, {"src/lib.rs": '''
const UNUSED_SQL: &str = "SELECT a FROM unused";
const HELP: &str = "Select a file from the list";
fn a(r: &Runner, kind: &str) -> String {
    r.run_named("SELECT a FROM wrapped WHERE k = ?", kind);
    format!("SELECT a FROM built_{kind}")
}
'''})
    assert [(s.kind, s.known_sink, s.sink, s.sql, s.symbol) for s in sites] == [
        ("sql_string", False, "", "SELECT a FROM unused", "UNUSED_SQL"),
        ("call", False, "r.run_named", "SELECT a FROM wrapped WHERE k = ?", "a"),
        ("sql_string", False, "", "SELECT a FROM built_«kind»", "a"),
    ]


def test_broken_file_does_not_crash(tmp_path):
    sites = run(tmp_path, {
        "src/bad.rs": 'fn a( { c.query("SELECT a FROM broken" ; }}}} impl <',
        "src/ok.rs": 'fn a(c: &Client) { c.query("SELECT a FROM fine"); }',
    })
    assert "SELECT a FROM fine" in [s.sql for s in sites]
