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


