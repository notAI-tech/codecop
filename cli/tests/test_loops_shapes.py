"""loop_context: shapes of loops (paging, backwards, drains), collections filled from a query, test code."""

from test_loops import ctx, line_of, run, site

GO_SHAPES = '''package work

import (
	"context"
	"database/sql"
)

type Repo struct{ db *sql.DB }

func (r *Repo) One(ctx context.Context, id string) error {
	_, err := r.db.ExecContext(ctx, "UPDATE jobs SET seen = true WHERE id = $1", id)
	return err
}

func (r *Repo) Page(ctx context.Context, after string) ([]string, error) {
	rows, err := r.db.QueryContext(ctx, "SELECT id FROM jobs WHERE id > $1 ORDER BY id LIMIT 100", after)
	if err != nil {
		return nil, err
	}
	var ids []string
	for rows.Next() {
		var id string
		rows.Scan(&id)
		ids = append(ids, id)
	}
	return ids, nil
}

func (r *Repo) Sweep(ctx context.Context) error {
	var afterID string
	for {
		page, err := r.Page(ctx, afterID)
		if err != nil {
			return err
		}
		for _, id := range page {
			r.One(ctx, id)
		}
		if len(page) < 100 {
			break
		}
		afterID = page[len(page)-1]
	}
	return nil
}

func (r *Repo) Backwards(ctx context.Context, ids []string) {
	for i := len(ids) - 1; i >= 0; i-- {
		r.One(ctx, ids[i])
	}
}

func (r *Repo) Drain(ctx context.Context, queue []string) {
	for len(queue) > 0 {
		id := queue[0]
		queue = queue[1:]
		r.One(ctx, id)
	}
}
'''

GO_SHAPES_TEST = '''package work

import (
	"context"
	"testing"
)

func TestOne(t *testing.T) {
	r := &Repo{}
	for _, id := range []string{"a", "b"} {
		r.One(context.Background(), id)
	}
}
'''


def test_paging_loop_filled_collection_backwards_and_drain_and_no_loops_from_tests(tmp_path):
    inv = run(tmp_path, {"work/repo.go": GO_SHAPES, "work/repo_test.go": GO_SHAPES_TEST, "go.mod": "module example.com/w\n"})
    one = site(inv, "UPDATE jobs")
    kinds = {c["line"]: c for c in ctx(one)}
    paging = kinds[line_of(GO_SHAPES, "\tfor {")]
    assert paging["kind"] == "chunk" and paging["hop"] == 1
    item = kinds[line_of(GO_SHAPES, "for _, id := range page")]
    # the page comes from the paging query one call down
    assert item["kind"] == "per-item" and item["source"] == "query" and item["uses_loop_var"] is True
    assert item["driver"]["site_ids"] == [site(inv, "FROM jobs WHERE id >")["id"]]
    assert paging["inner"] == [f"work/repo.go:{item['line']}"]
    back = kinds[line_of(GO_SHAPES, "i := len(ids) - 1")]
    assert back["kind"] == "per-item" and back["over"] == "ids" and back["source"] == "parameter"
    drain = kinds[line_of(GO_SHAPES, "for len(queue) > 0")]
    assert drain["kind"] == "per-item" and drain["kind_basis"] == "drains a queue" and drain["uses_loop_var"] is True
    # the loop in the test file is not how the application runs the query
    assert all(not c["file"].endswith("_test.go") for c in ctx(one))
    assert one["loop_count"] == 4 and one["loop_depth"] == 2
    # rows.Next() walks the result of the paging query: that query is not inside that loop
    page = site(inv, "FROM jobs WHERE id >")
    assert all(c["hop"] > 0 for c in ctx(page))


PY_COLLECTION = '''
def names(conn):
    return [r[0] for r in conn.execute("SELECT name FROM plugins")]


def each(conn):
    for row in conn.execute("SELECT id FROM plugins"):
        conn.execute("SELECT count(*) FROM plugin_runs WHERE plugin_id = %s", (row[0],))
'''


def test_a_query_that_is_the_collection_of_a_loop_runs_once(tmp_path):
    inv = run(tmp_path, {"app/plugins.py": PY_COLLECTION})
    for needle in ("SELECT name FROM plugins", "SELECT id FROM plugins"):
        s = site(inv, needle)
        assert ctx(s) == []
        assert s.get("loop_collection", False) is s["in_loop"]      # where in_loop was set, it was this
    inner = site(inv, "FROM plugin_runs")
    own = ctx(inner)[0]
    assert own["hop"] == 0 and own["kind"] == "per-item" and own["source"] == "query" and own["uses_loop_var"] is True
    assert own["driver"]["site_ids"] == [site(inv, "SELECT id FROM plugins")["id"]]


TS_TABLE = '''
import express from "express";
import { pool } from "./db";

const app = express();

async function loadA(tenant: string) {
  return pool.query("SELECT 1 FROM table_a WHERE tenant = $1", [tenant]);
}

async function loadConst() {
  return pool.query("SELECT 1 FROM table_c");
}

async function all(tenants: string[]) {
  await Promise.all(tenants.map(loadA));
  for (let attempt = 0; attempt < 3; attempt++) {
    await loadConst();
  }
}

app.post("/all", async (req, res) => {
  res.json(await all(req.body.tenants));
});
'''


def test_a_function_handed_to_map_by_name_and_a_retry_loop(tmp_path):
    inv = run(tmp_path, {"src/db.ts": 'import { Pool } from "pg";\nexport const pool = new Pool();\n', "src/all.ts": TS_TABLE})
    a = ctx(site(inv, "FROM table_a"))
    assert [(c["hop"], c["form"], c["kind"], c["uses_loop_var"]) for c in a] == [(1, "callback", "per-item", True)]
    assert a[0]["line"] == line_of(TS_TABLE, "tenants.map(loadA)") and a[0]["source"] == "parameter"
    assert "verified" not in a[0]       # handed to map by name: the iterator calls it once per item
    c = ctx(site(inv, "FROM table_c"))
    assert [(x["hop"], x["kind"], x["uses_loop_var"]) for x in c] == [(1, "retry-poll", False)]


RUST_CURSOR = '''
use sqlx::PgPool;
use tokio::sync::mpsc::Receiver;

pub async fn load_item(pool: &PgPool, id: i64) -> Result<(), sqlx::Error> {
    sqlx::query("SELECT name FROM items WHERE id = $1").bind(id).fetch_one(pool).await?;
    Ok(())
}

pub async fn drain(pool: &PgPool, mut rx: Receiver<i64>, n: usize) {
    while let Some(id) = rx.recv().await {
        load_item(pool, id).await.ok();
    }
    for _i in 0..n {
        load_item(pool, 1).await.ok();
    }
}
'''

PY_CTOR = '''
class Flags:
    def __init__(self, conn):
        self.rows = conn.execute("SELECT name FROM flags").fetchall()


def build_all(conn, names):
    return [Flags(conn) for name in names]
'''


def test_cursor_loop_count_to_a_number_constructor_path_and_max_loops(tmp_path):
    inv = run(tmp_path, {"src/items.rs": RUST_CURSOR, "Cargo.toml": "[package]\nname = 'x'\n", "app/flags.py": PY_CTOR})
    item = {c["line"]: c for c in ctx(site(inv, "FROM items"))}
    cursor = item[line_of(RUST_CURSOR, "while let Some(id)")]
    assert (cursor["kind"], cursor["kind_basis"], cursor["uses_loop_var"]) == ("per-item", "walks a cursor or iterator", True)
    counted = item[line_of(RUST_CURSOR, "for _i in 0..n")]
    assert counted["kind"] == "unknown" and counted["uses_loop_var"] is False
    flags = ctx(site(inv, "FROM flags"))
    assert [(c["hop"], c["kind"], c["uses_loop_var"]) for c in flags] == [(1, "per-item", False)]
    assert "constructor" in flags[0]["note"]
    one = run(tmp_path, {}, settings={"origins": {"max_loops": 1}})
    s = site(one, "FROM items")
    assert len(ctx(s)) == 1 and s["loop_count"] == 2
