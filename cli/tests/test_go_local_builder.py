"""A local builder with no dependencies on known Go SQL libraries."""
from codecop.discover import discover


def read_sites(root, app):
    (root / "go.mod").write_text("module example.org/app\n")
    package = root / "rel"
    package.mkdir()
    (package / "builder.go").write_text('''package rel
import (
    "database/sql"
    "strings"
    "strconv"
)
type RowSet struct{ table, cols, filter, limit string }
type Predicate interface{ ToSQL() string }
type Eq map[string]any
func (eq Eq) ToSQL() string {
    for k := range eq { return k + " = ?" }
    return ""
}
func Select(cols ...string) RowSet { return RowSet{cols:strings.Join(cols, ", ")} }
func (q RowSet) From(t string) RowSet { q.table = t; return q }
func (q RowSet) Where(p Predicate) RowSet { q.filter = " WHERE " + p.ToSQL(); return q }
func (q RowSet) Limit(n int) RowSet { q.limit = " LIMIT " + strconv.Itoa(n); return q }
func (q RowSet) ToSQL() string { return "SELECT " + q.cols + " FROM " + q.table + q.filter + q.limit }
func (q RowSet) Fetch[T any](db *sql.DB) { issue(db, q) }
func (q RowSet) Debug() string { return q.ToSQL() }
func issue(db *sql.DB, query Predicate) { db.Query(query.ToSQL()) }
''')
    (root / "repo.go").write_text(app)
    return [s for s in discover(root)["call_sites"] if s["file"] == "repo.go"]


def test_embedded_receiver_and_method_params(tmp_path):
    sites = read_sites(tmp_path, '''package app
import . "example.org/app/rel"
type base struct { table string }
type store struct { base }
func newBase[T any](t string) base { return base{table:t} }
func newStore() store { return store{newBase[int]("jobs")} }
func (b base) send[T any](q RowSet) { q.Fetch[T](db) }
func (b base) load(cond Predicate) {
    b.send[int](Select("id").From(b.table).Where(cond).Limit(1))
}
func (s store) first(id int) { s.load(Eq{"key":id}) }
func (s store) log() { Select("id").From(s.table).Debug() }
''')
    site, = sites
    assert site["line"] == 11
    assert site["sql"] == "SELECT id FROM jobs WHERE key = ? LIMIT 1"
    assert site["mechanism"] == "query_builder"


def test_named_package_and_cross_function_builder_return(tmp_path):
    sites = read_sites(tmp_path, '''package app
import q "example.org/app/rel"
func build() q.RowSet { return q.Select("id").From("records") }
func active(query q.RowSet) q.RowSet { return query.Where(q.Eq{"active": true}) }
func run() {
    filtered := active(build())
    filtered.Fetch[int](db)
    q.Select("value").From("discarded").Debug()
}
''')
    site, = sites
    assert site["line"] == 7
    assert site["sql"] == "SELECT id FROM records WHERE active = ?"


def test_unknown_fields_and_unused_calls_do_not_invent_a_table(tmp_path):
    sites = read_sites(tmp_path, '''package app
import . "example.org/app/rel"
type store struct { table string }
func first() store { return store{table:"jobs"} }
func other(table string) store { return store{table:table} }
func (s store) all() {
    Select("id").From(s.table).Fetch[int](db)
    Select("id").From("never_run").Debug()
}
''')
    assert not sites


def test_rendered_text_is_reported_at_driver_once(tmp_path):
    sites = read_sites(tmp_path, '''package app
import q "example.org/app/rel"
import "database/sql"
func read(db *sql.DB) {
    stmt := q.Select("id").From("items").Where(q.Eq{"a": 42})
    sqlText := stmt.ToSQL()
    db.Query(sqlText)
}
''')
    site, = sites
    assert site["line"] == 7 and site["sql"] == "SELECT id FROM items WHERE a = ?"


def test_wrappers_do_not_duplicate_independent_queries(tmp_path):
    sites = read_sites(tmp_path, '''package app
import . "example.org/app/rel"
func run(query RowSet) {
    Select("id").From("control").Fetch[int](db)
    query.Fetch[int](db)
}
func start() {
    run(Select("id").From("jobs"))
}
''')
    assert [(s["line"], s["sql"]) for s in sites] == [
        (4, "SELECT id FROM control"), (8, "SELECT id FROM jobs"),
    ]
