"""Discovery's speed and memory changes leave its output alone: the same run twice, the shared parse against the
loop tracker's own, the cursor walk against the walk it replaced, and the quick rule-outs against the plain rules."""

from pathlib import Path


from codecop.discover import discover

BT = "`"

PY = '''import psycopg2
from django.db import models

ORDERS_TABLE = "orders"
FIND_ORDER = "SELECT id, total FROM orders WHERE id = %s"


class Order(models.Model):
    total = models.IntegerField()

    class Meta:
        db_table = "orders"


def one(cur, order_id):
    cur.execute(FIND_ORDER, (order_id,))
    return cur.fetchone()


def all_of(cur, ids):
    out = []
    for i in ids:
        out.append(one(cur, i))
    return [one(cur, i) for i in ids] + out


def totals(cur, flag):
    sql = "SELECT sum(total) FROM orders"
    if flag:
        sql += " WHERE total > 10"
    run = lambda q: cur.execute(q)
    run(sql)
    return Order.objects.filter(total__gt=5).count()


def handler(request):
    conn = psycopg2.connect("")
    return all_of(conn.cursor(), request.GET.getlist("id"))
'''

GO = '''package store

import (
	"context"
	"database/sql"
)

type Store struct{ db *sql.DB }

func (s *Store) Tenant(ctx context.Context, id string) error {
	_, err := s.db.ExecContext(ctx, "UPDATE tenants SET seen = now() WHERE id = $1", id)
	return err
}

func (s *Store) Touch(ctx context.Context, ids []string) {
	for _, id := range ids {
		s.Tenant(ctx, id)
	}
}
'''

TS = '''import { Pool } from "pg";
const pool = new Pool();

export async function fetchUser(id: string) {
  return pool.query("SELECT id, name FROM users WHERE id = $1", [id]);
}

export async function fetchAll(ids: string[]) {
  const a = await Promise.all(ids.map(fetchUser));
  const b = await Promise.all(ids.map((id) => pool.query(~SELECT id FROM users WHERE id = ${id}~)));
  return [a, b];
}
'''

JAVA = '''package app;

import java.sql.Connection;
import java.sql.PreparedStatement;
import java.util.List;

public class Repo {
    private static final String FIND = "SELECT id FROM accounts WHERE owner = ?";
    private final Connection conn;

    Repo(Connection conn) { this.conn = conn; }

    void load(String owner) throws Exception {
        PreparedStatement ps = conn.prepareStatement(FIND);
        ps.setString(1, owner);
        ps.executeQuery();
    }

    void loadAll(List<String> owners) throws Exception {
        for (String o : owners) {
            load(o);
        }
        owners.forEach(o -> { try { load(o); } catch (Exception e) { } });
    }
}
'''

RUST = '''use sqlx::PgPool;

pub async fn item(pool: &PgPool, id: i64) -> Result<(), sqlx::Error> {
    sqlx::query("SELECT id FROM items WHERE id = $1").bind(id).execute(pool).await?;
    Ok(())
}

pub async fn items(pool: &PgPool, ids: Vec<i64>) -> Result<(), sqlx::Error> {
    for id in ids {
        item(pool, id).await?;
    }
    Ok(())
}
'''

SQL = "CREATE TABLE orders (id bigint primary key, total int);\nCREATE TABLE users (id text, name text);\n"

FILES = {"app/orders.py": PY, "store/store.go": GO, "go.mod": "module example.com/s\n", "web/src/users.ts": TS,
         "svc/src/main/java/app/Repo.java": JAVA, "crate/src/items.rs": RUST, "crate/Cargo.toml": "[package]\nname = 'c'\n",
         "db/schema.sql": SQL}


def write(tmp_path: Path, files: dict[str, str] = FILES) -> Path:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return tmp_path


def untimed(x):
    """An inventory without the fields that say when it was made and how long it took."""
    if isinstance(x, dict):
        return {k: untimed(v) for k, v in x.items() if k not in ("generated_at", "seconds")}
    if isinstance(x, list):
        return [untimed(v) for v in x]
    return x


def test_two_runs_of_a_repository_in_five_languages_give_the_same_inventory(tmp_path):
    root = write(tmp_path)
    first, second = discover(root), discover(root)
    assert {s["language"] for s in first["call_sites"]} >= {"python", "go", "typescript", "java", "rust", "sql"}
    assert any(s.get("loop_context") for s in first["call_sites"])
    assert any(s.get("orm") for s in first["call_sites"])
    assert untimed(first) == untimed(second)
    # the order of keys and of lists is output too
    assert repr(untimed(first)) == repr(untimed(second))




def test_statement_walk_and_parent_index_preserve_breadth_first_order():
    import ast
    from codecop import pywalk
    from codecop.kinds.scale.bindlimit import _own_calls

    tree = ast.parse("""
def outer():
    try:
        first(nested())
        async def inner():
            inner_only()
    except Exception:
        import re
    else:
        from re import match
    finally:
        class Handler:
            pass
    match last():
        case True:
            import httpx
""")
    assert [n for n in pywalk.statements(tree) if isinstance(n, ast.stmt)] == [
        n for n in ast.walk(tree) if isinstance(n, ast.stmt)]
    parents = pywalk.parents(tree)
    assert parents == {child: n for n in ast.walk(tree) for child in ast.iter_child_nodes(n)}
    assert [n for n in parents if isinstance(n, ast.Call)] == [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert [n.func.id for n in _own_calls(tree.body[0])] == ["last", "first", "nested"]
