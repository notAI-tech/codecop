"""Discovery's speed and memory changes leave its output alone: the same run twice, the shared parse against the
loop tracker's own, the cursor walk against the walk it replaced, and the quick rule-outs against the plain rules."""

import copy
import re
from pathlib import Path

from tree_sitter import Language, Parser

from codecop.discover import discover, loops, origins, schema
from codecop.discover import python as py_extract
from codecop.discover.base import walk_tree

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


def test_the_loop_scan_reads_the_call_graphs_parse_and_finds_what_its_own_parse_finds(tmp_path, monkeypatch):
    root = write(tmp_path)
    seen: list[str] = []
    real_add = loops.Prescan.add

    def add(self, lang, language, rel, src, tree):
        seen.append(rel)
        real_add(self, lang, language, rel, src, tree)

    monkeypatch.setattr(loops.Prescan, "add", add)
    shared = discover(root)
    assert {"app/orders.py", "store/store.go", "web/src/users.ts", "svc/src/main/java/app/Repo.java", "crate/src/items.rs"} <= set(seen)
    assert origins.TREE_HOOK is None      # set for one run only

    # no reading handed over: the tracker parses every file itself, as it did before
    monkeypatch.setattr(loops.Prescan, "add", lambda self, *a: None)
    own = discover(root)
    assert any(s.get("loop_context") for s in own["call_sites"])
    assert untimed(shared) == untimed(own)

    # and with loops off nothing is read for them
    seen.clear()
    monkeypatch.setattr(loops.Prescan, "add", add)
    off = discover(root, settings={"origins": {"loops": 0}})
    assert seen == [] and not any(s.get("loop_context") for s in off["call_sites"])


def children_walk(node, stop=()):
    stack = list(reversed(node.children))
    while stack:
        n = stack.pop()
        yield n
        if n.type not in stop:
            stack.extend(reversed(n.children))


def test_the_cursor_walk_visits_what_the_walk_over_children_visited_in_the_same_order():
    tree = Parser(py_extract.LANG).parse(PY.encode())
    root = tree.root_node
    for stop in ((), ("function_definition", "lambda"), ("class_definition",), ("module",)):
        assert [(n.id, n.type) for n in walk_tree(root, stop)] == [(n.id, n.type) for n in children_walk(root, stop)]
    # from an inner node: its descendants only, never its siblings or itself
    func = next(n for n in walk_tree(root) if n.type == "function_definition")
    inner = [(n.id, n.type) for n in walk_tree(func)]
    assert inner == [(n.id, n.type) for n in children_walk(func)] and func.id not in [i for i, _ in inner]
    leaf = next(n for n in walk_tree(root) if n.child_count == 0)
    assert list(walk_tree(leaf)) == []


def test_a_python_files_index_is_what_walking_it_finds():
    src = (PY + "\n\ndef outer():\n    X = 'SELECT 1 FROM t'\n    import json\n    def inner():\n        Y = 2\n    return f(g(1))(2)\n").encode()
    pf = py_extract.PyFile("a.py", src, {})
    walked = list(children_walk(pf.root))
    assert [n.id for n in pf.calls] == [n.id for n in walked if n.type == "call"]
    assert [n.id for n in pf.strings] == [n.id for n in walked if n.type == "string"]
    funcs: dict[str, int] = {}
    for n in walked:
        if n.type == "function_definition":
            funcs.setdefault(n.child_by_field_name("name").text.decode(), n.id)
    assert [(k, v.id) for k, v in pf.funcs.items()] == list(funcs.items())
    assigns: dict[str, int] = {}
    imports: set[str] = set()
    for n in children_walk(pf.root, py_extract.FUNC_TYPES):
        if n.type == "assignment" and n.child_by_field_name("left").type == "identifier" and n.child_by_field_name("right") is not None:
            assigns.setdefault(n.child_by_field_name("left").text.decode(), n.child_by_field_name("right").id)
        elif n.type in ("import_statement", "import_from_statement"):
            imports.update(name.split(".")[0] for name in re.findall(r"[A-Za-z_][\w.]*", n.text.decode()))
    assert [(k, v.id) for k, v in pf.module_assigns.items()] == list(assigns.items())
    assert pf.imports == imports
    assert "X" not in pf.module_assigns and "json" not in pf.imports and "ORDERS_TABLE" in pf.module_assigns


def test_sites_with_the_same_sql_do_not_share_their_lists(tmp_path):
    body = 'def a(cur):\n    cur.execute("SELECT * FROM events")\n\n\ndef b(cur):\n    cur.execute("SELECT * FROM events")\n'
    inv = discover(write(tmp_path, {"app/q.py": "import psycopg2\n" + body}))
    one, two = [s for s in inv["call_sites"] if s["sql"] == "SELECT * FROM events"]
    assert one["tables"] == two["tables"] == ["events"] and one["flags"] == two["flags"] and one["id"] != two["id"]
    before = copy.deepcopy(two)
    one["tables"].append("x")
    one["flags"].append("y")
    assert two == before


def test_name_constants_are_found_the_same_with_the_quick_rule_out():
    texts = [
        PY, GO, TS, JAVA, RUST, "", "x = 1\n",
        'TABLE_NAME = "events"\n    INNER = "inner_table"\n',
        'pub const EVENTS: &str = "events";\nstatic OTHER: &\'static str = "other.t";\n',
        'const TABLE = "jobs";\nlet Q_TABLE: string = "queue"\n',
        'final String TABLE = "accounts";\n',
        'NAME\n    = "split_over_lines"\n',
        'lower = "nope"\nAB = "too_short_a_name"\nTHREE = "9starts_with_digit"\n',
        "SINGLE = 'quoted'\n",
    ]
    for text in texts:
        plain = {m.group(1): m.group(2) for m in schema.CONST_DEF.finditer(text)}
        assert schema.find_name_constants(text) == plain, text
    assert schema.find_name_constants(texts[7]) == {"TABLE_NAME": "events", "INNER": "inner_table"}
    assert schema.find_name_constants(texts[11]) == {"NAME": "split_over_lines"}
