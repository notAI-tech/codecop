from pathlib import Path

from codecop.discover import discover

BT = "`"


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path)


def sites(inv: dict, **where) -> list[dict]:
    where.setdefault("language", "go")
    return [c for c in inv["call_sites"] if all(c[k] == v for k, v in where.items())]


def go(body: str, imports: str = '"context"\n\t"github.com/jackc/pgx/v5/pgxpool"') -> str:
    return "package store\n\nimport (\n\t" + imports + "\n)\n\ntype Store struct{ pool *pgxpool.Pool }\n" + body.replace("~", BT)


def test_strings_join_and_replace(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
const tmpl = "SELECT id FROM {{table}} WHERE tenant = $1"

func (s *Store) Do(ctx context.Context, since string, name string) {
	s.pool.Query(ctx, strings.Join([]string{"SELECT a, b", "FROM pairs", "ORDER BY a"}, " "))
	conds := []string{"tenant = $1"}
	if since != "" {
		conds = append(conds, "ts >= $2")
	}
	s.pool.Query(ctx, "SELECT id FROM events WHERE "+strings.Join(conds, " AND "))
	s.pool.Query(ctx, strings.ReplaceAll(tmpl, "{{table}}", "accounts"))
	s.pool.Query(ctx, strings.ReplaceAll(tmpl, "{{table}}", name))
}
''', '"context"\n\t"strings"\n\t"github.com/jackc/pgx/v5/pgxpool"')})
    joined, conds, swapped, dyn = sites(inv, kind="call")
    assert joined["sql"] == "SELECT a, b FROM pairs ORDER BY a" and joined["resolution"] == "literal"
    assert conds["sql"] == "SELECT id FROM events WHERE tenant = $1 AND ts >= $2" and conds["resolution"] == "template"
    assert swapped["sql"] == "SELECT id FROM accounts WHERE tenant = $1" and swapped["tables"] == ["accounts"]
    assert dyn["sql"] == "SELECT id FROM «name» WHERE tenant = $1" and dyn["resolution"] == "template"


def test_embedded_sql_files(tmp_path):
    inv = run(tmp_path, {
        "store/queries/page.sql": "SELECT id FROM pages WHERE tenant = $1\n",
        "store/queries/count.sql": "SELECT count(*) FROM pages\n",
        "store/store.go": go('''
//go:embed queries/page.sql
var pageSQL string

var (
	//go:embed queries/count.sql
	countSQL string
)

//go:embed queries/*.sql
var queries embed.FS

func mustQuery(name string) string {
	body, err := queries.ReadFile("queries/" + name)
	if err != nil {
		panic(err)
	}
	return string(body)
}

func (s *Store) Do(ctx context.Context) {
	s.pool.Query(ctx, pageSQL, 1)
	s.pool.QueryRow(ctx, countSQL)
	s.pool.Query(ctx, mustQuery("page.sql")+" LIMIT 5", 1)
}
''', '"context"\n\t"embed"\n\t"github.com/jackc/pgx/v5/pgxpool"'),
    })
    page, count, helper = sites(inv, kind="call")
    assert page["resolution"] == "file" and page["sql"].strip() == "SELECT id FROM pages WHERE tenant = $1"
    assert count["resolution"] == "file" and count["tables"] == ["pages"]
    assert helper["sql"] == "SELECT id FROM pages WHERE tenant = $1\n LIMIT 5"


def test_range_over_statements_and_struct_fields(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
var schemaDDL = []string{
	~CREATE TABLE IF NOT EXISTS a (id Int64) ENGINE = MergeTree ORDER BY id~,
	~CREATE TABLE IF NOT EXISTS b (id Int64) ENGINE = MergeTree ORDER BY id~,
}

type step struct{ name, insert string }

var steps = []step{
	{name: "one", insert: "INSERT INTO one SELECT * FROM staging_one"},
	{name: "two", insert: "INSERT INTO two SELECT * FROM staging_two"},
}

var byName = map[string]string{"n": "SELECT n FROM numbers_table"}

func (s *Store) Migrate(ctx context.Context, key string) {
	for _, stmt := range schemaDDL {
		s.pool.Exec(ctx, stmt)
	}
	for _, st := range steps {
		s.pool.Exec(ctx, st.insert)
	}
	q, ok := byName[key]
	if ok {
		s.pool.Query(ctx, q)
	}
}
''')})
    ddl = sites(inv, expr="stmt")
    assert [d["tables"] for d in ddl] == [["a"], ["b"]] and all(d["resolution"] == "constant" for d in ddl)
    assert all("in_loop" in d["flags"] and d["line"] == ddl[0]["line"] for d in ddl)
    assert sorted(t for d in sites(inv, expr="st.insert") for t in d["tables"] if not t.startswith("staging")) == ["one", "two"]
    assert [d["sql"] for d in sites(inv, expr="q")] == ["SELECT n FROM numbers_table"]
    assert not sites(inv, kind="sql_string")


def test_sqlx_gorm_bun_and_pgx_batch(tmp_path):
    inv = run(tmp_path, {"orm/orm.go": '''package orm

import (
	"github.com/jackc/pgx/v5"
	"github.com/jmoiron/sqlx"
	"github.com/uptrace/bun"
	"gorm.io/gorm"
)

func load(ctx context.Context, db *sqlx.DB, g *gorm.DB, b *bun.DB, batch *pgx.Batch) {
	var u User
	db.Get(&u, "SELECT * FROM users WHERE id = $1", 1)
	db.SelectContext(ctx, &u, "SELECT * FROM users WHERE org = $1", 1)
	db.NamedExec("INSERT INTO users (name) VALUES (:name)", u)
	g.Raw("SELECT id FROM orders WHERE total > ?", 10).Scan(&u)
	g.Exec("UPDATE orders SET total = 0 WHERE id = ?", 1)
	b.NewRaw("SELECT id FROM items WHERE sku = ?", "x").Scan(ctx, &u)
	batch.Queue("INSERT INTO audit (msg) VALUES ($1)", "m")
	batch.Queue("COMMIT")
}
'''})
    got = [(s["sink"], s["statement"]) for s in sites(inv, kind="call")]
    assert got == [("db.Get", "select"), ("db.SelectContext", "select"), ("db.NamedExec", "insert"), ("g.Raw", "select"),
                   ("g.Exec", "update"), ("b.NewRaw", "select"), ("batch.Queue", "insert"), ("batch.Queue", "other")]
    assert all(s["known_sink"] for s in sites(inv, kind="call"))


def test_sqlc_generated_constant_is_found_once_in_go(tmp_path):
    inv = run(tmp_path, {
        "db/query.sql": "-- name: GetAuthor :one\nSELECT id, name FROM authors WHERE id = $1 LIMIT 1;\n",
        "db/query.sql.go": '''// Code generated by sqlc. DO NOT EDIT.
package db

import "context"

const getAuthor = `-- name: GetAuthor :one
SELECT id, name FROM authors WHERE id = $1 LIMIT 1
`

func (q *Queries) GetAuthor(ctx context.Context, id int64) (Author, error) {
	row := q.db.QueryRowContext(ctx, getAuthor, id)
	var i Author
	err := row.Scan(&i.ID, &i.Name)
	return i, err
}
''',
    })
    (s,) = sites(inv)
    assert s["kind"] == "call" and s["resolution"] == "constant" and s["symbol"] == "(*Queries).GetAuthor"
    assert s["tables"] == ["authors"] and s["sql"].startswith("-- name: GetAuthor :one")




def test_field_driver_variants_beat_callers_single_driver_import(tmp_path):
    inv = run(tmp_path, {
        "store/query.go": go('''
type statements struct{ byID, shared, single string }
func (s *Store) Load(ctx context.Context, q statements) {
    s.pool.Query(ctx, q.byID, 1)
    s.pool.Query(ctx, q.shared)
    s.pool.Query(ctx, q.single)
}
'''),
        "store/query_postgres.go": '''package store
const postgresRead = "SELECT title FROM items WHERE id = $1"
const postgresAll = "SELECT title FROM items"
var a = statements{byID: postgresRead, shared: postgresAll}
''',
        "store/query_sqlite.go": '''package store
const sqliteRead = "SELECT title FROM items WHERE id = ?"
const sqliteAll = "SELECT title FROM items"
var b = statements{byID: sqliteRead, shared: sqliteAll, single: sqliteAll}
''',
    })
    assert {(s["sql"], s["engine"]) for s in sites(inv, expr="q.byID")} == {
        ("SELECT title FROM items WHERE id = $1", "postgres"),
        ("SELECT title FROM items WHERE id = ?", "sqlite"),
    }
    assert len(sites(inv, expr="q.shared")) == 1
    assert sites(inv, expr="q.single")[0]["engine"] == "postgres"


def test_join_follows_return_slot_and_keeps_callers_appends(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func filters(name string) ([]any, []string) {
    parts := []string{"active = true"}
    if name != "" { parts = append(parts, "name = $1") }
    return []any{name}, parts
}
func ambiguous(x bool) []string {
    if x { return []string{"type = 'a'"} }
    return []string{"type = 'b'"}
}
func (s *Store) List(ctx context.Context, name string, flag bool) {
    args, parts := filters(name)
    parts = append(parts, "archived = false")
    s.pool.Query(ctx, "SELECT id FROM things WHERE " + strings.Join(parts, " AND "), args...)
    s.pool.Query(ctx, "SELECT id FROM other WHERE " + strings.Join(ambiguous(flag), " AND "))
}
''')})
    ok, unknown = sites(inv, kind="call")
    assert ok["sql"] == "SELECT id FROM things WHERE active = true AND name = $1 AND archived = false"
    assert ok["resolution"] == "template"
    assert "«strings.Join(" in unknown["sql"]


def test_generated_placeholder_lists_keep_the_arity_and_parentheses(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func bind(i int) string { return "$" + strconv.Itoa(i) }
func binds(n int) string {
    ps := []string{}
    for i := range n {
        ps = append(ps, bind(i + 1))
    }
    return strings.Join(ps, ", ")
}
func in(start int, ids []int) string {
    ps := []string{}
    for i := range ids { ps = append(ps, bind(start+i)) }
    return "(" + strings.Join(ps, ", ") + ")"
}
func (s *Store) Save(ctx context.Context, name string, ids []int, n int) {
    args := []any{name, 2}
    s.pool.Exec(ctx, "INSERT INTO t (name, id) VALUES (" + binds(len(args)) + ")", args...)
    s.pool.Exec(ctx, "INSERT INTO t (a, b, c) VALUES (" + binds(3) + ")", 1, 2, 3)
    s.pool.Exec(ctx, "DELETE FROM t WHERE id IN " + in(1, ids), ids...)
    s.pool.Exec(ctx, "INSERT INTO t VALUES (" + binds(n) + ")")
}
''')})
    first, second, third, unknown = sites(inv, kind="call")
    assert first["sql"] == "INSERT INTO t (name, id) VALUES ($1, $2)"
    assert second["sql"] == "INSERT INTO t (a, b, c) VALUES ($1, $2, $3)"
    assert third["sql"] == "DELETE FROM t WHERE id IN («bind(start+i)»)"
    assert all(s["resolution"] == "template" for s in [first, second, third])
    assert "«binds(n)»" in unknown["sql"]


def test_only_proven_bind_shapes_are_expanded(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func bind(i int) string { return "$" + fmt.Sprint(i) }
func wrong(n int) string {
    ps := []string{}
    for i := range n { ps = append(ps, bind(i+2)) }
    return strings.Join(ps, ", ")
}
func marks(ids []int) string {
    ps := []string{}
    for range ids { ps = append(ps, "?") }
    return "(" + strings.Join(ps, ",") + ")"
}
func remove(ids []int) {
    db.Exec("DELETE FROM t WHERE id IN " + marks(ids), ids...)
    db.Exec("INSERT INTO t VALUES (" + wrong(2) + ")")
}
''', '"database/sql"\n "strings"\n "fmt"')})
    delete, insert = sites(inv, kind="call")
    assert delete["sql"] == "DELETE FROM t WHERE id IN (?)" and delete["resolution"] == "template"
    assert insert["sql"] == "INSERT INTO t VALUES («wrong(2)»)"
