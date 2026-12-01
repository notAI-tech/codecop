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


def test_raw_literal_after_context_and_symbol(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func (s *Store) FetchPage(ctx context.Context, tenant string) error {
	rows, err := s.pool.Query(ctx, ~
		SELECT id, name FROM users WHERE tenant_id = $1 LIMIT 10 OFFSET 20~, tenant)
	_ = rows
	return err
}

func (s Store) Count(ctx context.Context) error {
	return s.pool.QueryRow(ctx, "SELECT count(*) FROM users").Scan(nil)
}

func Ping(ctx context.Context, pool *pgxpool.Pool) {
	pool.Exec(ctx, "SELECT 1 FROM users")
}
''')})
    page, count, ping = sites(inv, kind="call")
    assert page["resolution"] == "literal" and page["known_sink"]
    assert page["sink"] == "s.pool.Query" and page["symbol"] == "(*Store).FetchPage"
    assert page["line"] == 11 and page["engine"] == "postgres" and page["statement"] == "select"
    assert page["tables"] == ["users"] and "offset_paging" in page["flags"]
    assert count["symbol"] == "Store.Count" and count["sql"] == "SELECT count(*) FROM users"
    assert ping["symbol"] == "Ping"
    assert not sites(inv, kind="sql_string")


def test_database_sql_without_context_and_escapes(tmp_path):
    inv = run(tmp_path, {"db.go": '''package main

import "database/sql"

func load(db *sql.DB) {
	db.Query("SELECT id,\\n\\t\\"name\\" FROM users WHERE note = 'a\\\\b'")
	db.ExecContext(ctx, "DELETE FROM users WHERE id = ?", 1)
	db.Exec("VACUUM")
	db.Exec("not sql at all")
}
'''})
    q, d, v = sites(inv, kind="call")
    assert q["sql"] == 'SELECT id,\n\t"name" FROM users WHERE note = \'a\\b\''
    assert d["sql"] == "DELETE FROM users WHERE id = ?" and d["statement"] == "delete"
    assert v["sql"] == "VACUUM"


def test_concatenation_and_package_constants(tmp_path):
    inv = run(tmp_path, {
        "store/names.go": "package store\n\nconst (\n\tTable   = \"app_logs\"\n\tcolumns = `request_id, ts`\n)\n\nvar order = \" ORDER BY ts\"\n",
        "store/store.go": go('''
const byTenant = "SELECT " + columns + " FROM " + Table + " WHERE tenant = $1"

func (s *Store) Latest(ctx context.Context, where string) {
	s.pool.Query(ctx, byTenant+order)
	s.pool.Query(ctx, "SELECT "+columns+" FROM "+Table+" WHERE "+where)
}
'''),
    })
    const, tmpl = sites(inv, kind="call")
    assert const["sql"] == "SELECT request_id, ts FROM app_logs WHERE tenant = $1 ORDER BY ts"
    assert const["resolution"] == "constant" and const["tables"] == ["app_logs"]
    assert tmpl["sql"] == "SELECT request_id, ts FROM app_logs WHERE «where»" and tmpl["resolution"] == "template"
    assert not sites(inv, kind="sql_string")   # the constant is reported at its use, not again at its definition


def test_constant_from_another_package(tmp_path):
    inv = run(tmp_path, {
        "go.mod": "module example.com/app\n\ngo 1.22\n",
        "internal/schema/tables.go": "package schema\n\nconst Events = \"events_archive\"\n\nconst ListSQL = `SELECT id FROM events_archive ORDER BY id`\n",
        "store/store.go": go('''
func (s *Store) Do(ctx context.Context) {
	s.pool.Exec(ctx, "TRUNCATE TABLE "+schema.Events)
	s.pool.Query(ctx, schema.ListSQL)
}
''', '"context"\n\t"example.com/app/internal/schema"\n\t"github.com/jackc/pgx/v5/pgxpool"'),
    })
    trunc, lst = sites(inv, kind="call")
    assert trunc["sql"] == "TRUNCATE TABLE events_archive" and trunc["resolution"] == "constant"
    assert lst["sql"] == "SELECT id FROM events_archive ORDER BY id"
    assert not sites(inv, kind="sql_string")


def test_sprintf_inlines_constants_and_marks_runtime_parts(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
const table = "audit_log"

func (s *Store) Search(ctx context.Context, col string, n int) {
	for i := 0; i < n; i++ {
		q := fmt.Sprintf("SELECT %s FROM %s WHERE msg LIKE '100%%' AND kind = %q LIMIT %d", col, table, "x", n)
		s.pool.Query(ctx, q)
	}
	s.pool.Exec(ctx, fmt.Sprintf(~ALTER TABLE %[1]s RENAME TO %[1]s_old~, table))
}
''', '"context"\n\t"fmt"\n\t"github.com/jackc/pgx/v5/pgxpool"')})
    q, alter = sites(inv, kind="call")
    assert q["sql"] == "SELECT «col» FROM audit_log WHERE msg LIKE '100%' AND kind = \"x\" LIMIT «n»"
    assert q["resolution"] == "template" and q["tables"] == ["audit_log"] and "in_loop" in q["flags"]
    assert alter["sql"] == "ALTER TABLE audit_log RENAME TO audit_log_old" and alter["resolution"] == "constant"


def test_local_variable_with_appends(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func (s *Store) Search(ctx context.Context, status string) {
	var q string
	q = "SELECT id, name FROM users WHERE 1 = 1"
	if status != "" {
		q += " AND status = $1"
	}
	q += " ORDER BY id"
	s.pool.Query(ctx, q, status)
}

func (s *Store) Fixed(ctx context.Context) {
	q := "SELECT id FROM users"
	q = q + " WHERE active"
	const tail = " LIMIT 5"
	s.pool.Query(ctx, q+tail)
}
''')})
    dyn, fixed = sites(inv, kind="call")
    assert dyn["sql"] == "SELECT id, name FROM users WHERE 1 = 1 AND status = $1 ORDER BY id"
    assert dyn["resolution"] == "template" and dyn["expr"] == "q"   # an append inside `if` is a run-time choice
    assert fixed["sql"] == "SELECT id FROM users WHERE active LIMIT 5" and fixed["resolution"] == "constant"
    assert not sites(inv, kind="sql_string")


def test_block_scoped_variables_do_not_mix(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func (s *Store) Two(ctx context.Context, wide bool) {
	if wide {
		q := "SELECT * FROM wide_events"
		s.pool.Query(ctx, q)
	} else {
		q := "SELECT id FROM narrow_events"
		s.pool.Query(ctx, q)
	}
}
''')})
    wide, narrow = sites(inv, kind="call")
    assert wide["sql"] == "SELECT * FROM wide_events" and wide["resolution"] == "constant"
    assert narrow["sql"] == "SELECT id FROM narrow_events" and narrow["resolution"] == "constant"


def test_strings_builder_and_fprintf(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func (s *Store) Insert(ctx context.Context, rows []int) {
	var b strings.Builder
	b.WriteString("INSERT INTO points (x, y) VALUES ")
	for i := range rows {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, "($%d, $%d)", i*2+1, i*2+2)
	}
	b.WriteString(" ON CONFLICT DO NOTHING")
	s.pool.Exec(ctx, b.String())
}

func (s *Store) Plain(ctx context.Context) {
	buf := &bytes.Buffer{}
	buf.WriteString("SELECT x ")
	buf.WriteString("FROM points")
	s.pool.Query(ctx, buf.String())
}
''', '"bytes"\n\t"context"\n\t"fmt"\n\t"strings"\n\t"github.com/jackc/pgx/v5/pgxpool"')})
    ins, plain = sites(inv, kind="call")
    assert ins["sql"] == "INSERT INTO points (x, y) VALUES ($«i*2+1», $«i*2+2») ON CONFLICT DO NOTHING"
    assert ins["resolution"] == "template" and ins["statement"] == "insert"
    assert plain["sql"] == "SELECT x FROM points" and plain["resolution"] == "constant"
    assert not sites(inv, kind="sql_string")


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


def test_helper_function_returning_sql(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func listSQL() string {
	return "SELECT id FROM jobs WHERE state = 'queued'"
}

func build(table string) (string, []any) {
	q := "SELECT id FROM " + table + " WHERE done"
	return q, nil
}

var cached = func() string { return "SELECT 1 FROM jobs" }()

func (s *Store) Do(ctx context.Context, name string) {
	s.pool.Query(ctx, listSQL())
	q, args := build("tasks")
	s.pool.Query(ctx, q, args...)
	child := func(t string) string { return ~SELECT count(*) FROM ~ + t }
	s.pool.QueryRow(ctx, child(name))
	s.pool.Query(ctx, cached)
}
''')})
    lst, built, local, iife = sites(inv, kind="call")
    assert lst["sql"] == "SELECT id FROM jobs WHERE state = 'queued'" and lst["resolution"] == "constant"
    assert built["sql"] == "SELECT id FROM tasks WHERE done"
    assert local["sql"] == "SELECT count(*) FROM «name»" and local["resolution"] == "template"
    assert iife["sql"] == "SELECT 1 FROM jobs"
    assert not sites(inv, kind="sql_string")


def test_parameter_makes_the_function_a_sink(tmp_path):
    inv = run(tmp_path, {
        "go.mod": "module example.com/app\n",
        "store/store.go": go('''
func (s *Store) exec(ctx context.Context, q string, args ...any) error {
	_, err := s.pool.Exec(ctx, q, args...)
	return err
}

func (s *Store) run(ctx context.Context, sql string) error {
	return s.exec(ctx, sql+" RETURNING id")
}

func (s *Store) Do(ctx context.Context, id int) {
	s.exec(ctx, "UPDATE jobs SET state = 'done' WHERE id = $1", id)
	s.run(ctx, "DELETE FROM jobs WHERE id = 7")
	s.other(ctx, "tenant-1")
}

func (s *Store) other(ctx context.Context, tenant string) {
	s.pool.Exec(ctx, "DELETE FROM jobs WHERE tenant = $1", tenant)   // tenant is a bind value, not SQL
}
'''),
    })
    wrapper = sites(inv, resolution="parameter")
    assert [(w["symbol"], w["sink"], w["sql"]) for w in wrapper] == [
        ("(*Store).exec", "s.pool.Exec", None), ("(*Store).run", "s.exec", None)]
    upd = sites(inv, sink="s.exec", resolution="literal")
    assert len(upd) == 1 and upd[0]["known_sink"] and upd[0]["statement"] == "update"
    (dele,) = sites(inv, sink="s.run")
    assert dele["sql"] == "DELETE FROM jobs WHERE id = 7" and dele["known_sink"]
    assert not sites(inv, sink="s.other")


def test_http_client_wrapper_and_generic_call(tmp_path):
    inv = run(tmp_path, {
        "go.mod": "module example.com/app\n",
        "internal/clickhouse/client.go": '''package clickhouse

import (
	"context"
	"net/http"
	"strings"
)

type Client struct{ url string }

func All[T any](ctx context.Context, c *Client, database, sql string, limit int) ([]T, error) {
	return query[T](ctx, c, database, sql)
}

func query[T any](ctx context.Context, c *Client, database, sql string) ([]T, error) {
	req, _ := http.NewRequestWithContext(ctx, "POST", c.url, strings.NewReader(sql))
	_ = req
	return nil, nil
}
''',
        "dao/dao.go": '''package dao

import (
	"context"

	"example.com/app/internal/clickhouse"
)

type row struct{}

func Load(ctx context.Context, c *clickhouse.Client) {
	clickhouse.All[row](ctx, c, "main", `SELECT tenant_id, count() FROM events FINAL GROUP BY tenant_id`, 10)
}
''',
    })
    (s,) = sites(inv, file="dao/dao.go")
    assert s["sink"] == "clickhouse.All" and s["known_sink"] and s["resolution"] == "literal"
    assert s["engine"] == "clickhouse" and s["tables"] == ["events"] and "final" in s["flags"]
    assert {(w["symbol"], w["resolution"]) for w in sites(inv, file="internal/clickhouse/client.go")} == {("All", "parameter")}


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


def test_clickhouse_sinks_weak_names_and_non_sql(tmp_path):
    inv = run(tmp_path, {"ch/ch.go": '''package ch

import (
	"context"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
)

func load(ctx context.Context, conn driver.Conn, cache map[string]string, selector Selector) {
	var rows []struct{}
	work, cancel := context.WithTimeout(ctx, 0)
	defer cancel()
	conn.Select(work, &rows, "SELECT a FROM t1 PREWHERE a > 1")
	batch, _ := conn.PrepareBatch(ctx, "INSERT INTO t2 (a, b)")
	_ = batch
	conn.AsyncInsert(ctx, "INSERT INTO t3 VALUES (1)", false)
	conn.Exec(clickhouse.Context(ctx), "OPTIMIZE TABLE t4 FINAL")
	selector.Select(ctx)
	selector.Get(ctx, "some-key")
	cache.Get("query")
}
'''})
    got = [(s["sink"], s["tables"], s["engine"]) for s in sites(inv, kind="call")]
    assert got == [("conn.Select", ["t1"], "clickhouse"), ("conn.PrepareBatch", ["t2"], "clickhouse"),
                   ("conn.AsyncInsert", ["t3"], "clickhouse"), ("conn.Exec", ["t4"], "clickhouse")]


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


def test_unresolved_only_for_plausible_database_calls(tmp_path):
    inv = run(tmp_path, {
        "store/store.go": go('''
type plan struct{ sql string }

func (s *Store) Do(ctx context.Context, p plan, u *url.URL) {
	s.pool.Query(ctx, p.sql)
	s.pool.Query(ctx, render(p))
	_ = u.Query()
}
''', '"context"\n\t"net/url"\n\t"github.com/jackc/pgx/v5/pgxpool"'),
        "web/web.go": '''package web

func handle(cmd Runner, name string) {
	cmd.Exec(name)
	cmd.Query(name)
}
''',
    })
    got = sites(inv)
    assert [(s["expr"], s["resolution"], s["sql"]) for s in got] == [("p.sql", "unresolved", None), ("render(p)", "unresolved", None)]
    assert all(s["engine"] == "postgres" and s["file"] == "store/store.go" for s in got)


def test_loose_sql_strings_and_unknown_wrappers(tmp_path):
    inv = run(tmp_path, {"store/q_test.go": go('''
const orphanSQL = ~SELECT id FROM orphans WHERE parent IS NULL~

type T struct {
	Name string ~json:"SELECT name FROM tags"~
}

func TestIt(t *testing.T) {
	helper.Fetch(ctx, ~SELECT id FROM things WHERE id = $1~, 1)
	q := fmt.Sprintf(~SELECT id FROM %s WHERE x = 1~, "things")
	_ = q
	if strings.Contains(q, "SELECT id FROM things") {
		t.Fatal("Select a file from the list")
	}
}
''', '"fmt"\n\t"strings"\n\t"testing"')})
    got = sorted((s["kind"], s["sink"], s["sql"], s["known_sink"], s["is_test"], s["symbol"]) for s in sites(inv))
    assert got == [
        ("call", "helper.Fetch", "SELECT id FROM things WHERE id = $1", False, True, "TestIt"),
        ("sql_string", "", "SELECT id FROM orphans WHERE parent IS NULL", False, True, ""),
        ("sql_string", "", "SELECT id FROM things WHERE x = 1", False, True, "TestIt"),
    ]


def test_closure_wrapper_and_in_loop(tmp_path):
    inv = run(tmp_path, {"store/store.go": go('''
func (s *Store) Prune(ctx context.Context, tenants []string) {
	exec := func(op string, sql string, args ...any) error {
		_, err := s.pool.Exec(ctx, sql, args...)
		return err
	}
	for _, t := range tenants {
		exec("jobs", "DELETE FROM jobs WHERE tenant = $1", t)
	}
	exec("runs", "DELETE FROM runs WHERE stale")
}
''')})
    inner, jobs, runs = sites(inv, kind="call")
    assert inner["resolution"] == "parameter" and inner["sink"] == "s.pool.Exec"
    assert jobs["sink"] == "exec" and jobs["known_sink"] and jobs["tables"] == ["jobs"] and "in_loop" in jobs["flags"]
    assert runs["tables"] == ["runs"] and "in_loop" not in runs["flags"]


def test_neo4j_only_where_the_driver_is_imported(tmp_path):
    inv = run(tmp_path, {
        "graph/graph.go": '''package graph

import "github.com/neo4j/neo4j-go-driver/v5/neo4j"

func read(ctx context.Context, tx neo4j.ManagedTransaction) {
	tx.Run(ctx, "MATCH (u:User {id: $id}) RETURN u.email", nil)
}
''',
        "jobs/jobs.go": '''package jobs

func start(ctx context.Context, w Worker) {
	w.Run(ctx, "MATCH (n) RETURN n")
}
''',
    })
    (s,) = sites(inv)
    assert s["file"] == "graph/graph.go" and s["engine"] == "cypher" and s["sink"] == "tx.Run"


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


def test_broken_file_does_not_stop_the_run(tmp_path):
    inv = run(tmp_path, {
        "bad/bad.go": "package bad\n\nfunc (((( {\n\tdb.Query(\"SELECT 1 FROM\n",
        "good/good.go": go('''
func (s *Store) Ok(ctx context.Context) {
	s.pool.Query(ctx, "SELECT id FROM fine")
}
'''),
    })
    assert [s["tables"] for s in sites(inv, file="good/good.go")] == [["fine"]]
