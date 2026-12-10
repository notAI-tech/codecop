"""Linking a statement to how its caller uses it: Effect layers, result use (yes/no reads), write loops."""
from pathlib import Path

from codecop import loopwrites, patterns, yesno
from codecop.discover import discover


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path)


def site(inv: dict, needle: str) -> dict:
    hits = [c for c in inv["call_sites"] if needle in (c["sql"] or "")]
    assert len(hits) == 1, f"{needle}: {len(hits)} sites"
    return hits[0]


EFFECT = {
    "package.json": '{"name": "shop", "dependencies": {"effect": "3.0.0", "pg": "8.0.0"}}',
    "src/ports/item-repository.ts": '''
import { Context, Effect } from "effect"
export class ItemRepository extends Context.Tag("ItemRepository")<ItemRepository, {
  save: (item: Item) => Effect.Effect<void>
  countByOwner: (owner: string) => Effect.Effect<number>
}>() {}
''',
    "src/db/item-repository-live.ts": '''
import { Effect, Layer } from "effect"
import { ItemRepository } from "../ports/item-repository"
import { pool } from "./pool"

export const ItemRepositoryLive = Layer.effect(
  ItemRepository,
  Effect.gen(function* () {
    const countByOwner = (owner: string) =>
      Effect.promise(() => pool.query("SELECT count(*) AS n FROM items WHERE owner = $1", [owner]).then((r) => r.rows[0].n))
    return {
      save: (item: Item) =>
        Effect.promise(() => pool.query("INSERT INTO items (id, owner) VALUES ($1, $2)", [item.id, item.owner])),
      countByOwner,
    }
  }),
)
''',
    "src/db/pool.ts": 'import { Pool } from "pg"\nexport const pool = new Pool()\n',
    "src/use-cases/import-items.ts": '''
import { Effect } from "effect"
import { ItemRepository } from "../ports/item-repository"

export const importItemsUseCase = Effect.fn("importItems")(function* (items: Item[]) {
  const repo = yield* ItemRepository
  for (const item of items) {
    yield* repo.save(item)
  }
})

export const hasItems = Effect.fn("hasItems")(function* (owner: string) {
  const repo = yield* ItemRepository
  const n = yield* repo.countByOwner(owner)
  return n > 0
})
''',
}


def test_effect_layer_links_service_calls_to_the_layer_and_its_loop(tmp_path):
    inv = run(tmp_path, EFFECT)
    ins = site(inv, "INSERT INTO items")
    loops = [(lp["file"], lp["line"], lp.get("uses_loop_var")) for lp in ins.get("loop_context") or []]
    assert ("src/use-cases/import-items.ts", 7, True) in loops
    cnt = site(inv, "count(*) AS n FROM items")
    uses = (cnt.get("result_use") or {}).get("callers") or []
    assert any(u["use"] == "exists" and u["file"] == "src/use-cases/import-items.ts" for u in uses), uses


GO = {
    "go.mod": "module example.com/shop\n\ngo 1.22\n\nrequire github.com/jackc/pgx/v5 v5.5.0\n",
    "store/orders.go": '''package store

import (
	"context"

	"github.com/jackc/pgx/v5/pgxpool"
)

type Orders struct{ db *pgxpool.Pool }

func (o *Orders) CountByCustomer(ctx context.Context, customerID string) (int, error) {
	row := o.db.QueryRow(ctx, "SELECT count(*) FROM orders WHERE customer_id = $1", customerID)
	var n int
	if err := row.Scan(&n); err != nil {
		return 0, err
	}
	return n, nil
}

func (o *Orders) CountByStatus(ctx context.Context, status string) (int, error) {
	row := o.db.QueryRow(ctx, "SELECT count(*) FROM orders WHERE status = $1", status)
	var n int
	if err := row.Scan(&n); err != nil {
		return 0, err
	}
	return n, nil
}
''',
    "service/customers.go": '''package service

import (
	"context"

	"example.com/shop/store"
)

type Customers struct{ orders *store.Orders }

// a thin wrapper: hands the count on unchanged
func (c *Customers) OrderCount(ctx context.Context, id string) (int, error) {
	var n int
	var err error
	err = withRetry(func() error {
		n, err = c.orders.CountByCustomer(ctx, id)
		return err
	})
	return n, err
}

func (c *Customers) HasOrders(ctx context.Context, id string) (bool, error) {
	n, err := c.OrderCount(ctx, id)
	if err != nil {
		return false, err
	}
	return n > 0, nil
}

func (c *Customers) Report(ctx context.Context, status string) (int, error) {
	n, err := c.orders.CountByStatus(ctx, status)
	if err != nil {
		return 0, err
	}
	total := n * 2
	return total, nil
}

func withRetry(f func() error) error { return f() }
''',
}


def test_result_use_through_a_wrapper_and_a_closure(tmp_path):
    inv = run(tmp_path, GO)
    by_customer = site(inv, "WHERE customer_id = $1")
    uses = by_customer["result_use"]["callers"]
    assert [u["use"] for u in uses] == ["exists"], uses
    assert uses[0]["file"] == "service/customers.go" and uses[0]["hop"] == 2
    by_status = site(inv, "WHERE status = $1")
    assert (by_status.get("result_use") or {}).get("exists_only", 0) == 0


PY = {
    "pyproject.toml": '[project]\nname = "shop"\ndependencies = ["psycopg"]\n',
    "app/repo.py": '''
class Repo:
    def __init__(self, conn):
        self.conn = conn

    def pending_count(self, owner):
        cur = self.conn.execute("SELECT count(*) FROM jobs WHERE owner = %s AND state = 'pending'", (owner,))
        return cur.fetchone()[0] == 0

    def recent(self, owner):
        rows = self.conn.execute("SELECT id, name FROM jobs WHERE owner = %s", (owner,)).fetchall()
        if not rows:
            return None
        return rows
''',
}


def test_write_loop_patterns_and_batch_rules():
    sites = [
        {"id": "w1", "file": "repo.go", "line": 10, "statement": "insert", "tables": ["items"], "writes": ["items"], "engine": "postgres",
         "role": "app", "loop_context": [{"hop": 1, "file": "svc.go", "line": 5, "function": "Import", "kind": "per-item",
                                          "form": "for-each", "uses_loop_var": True}]},
        {"id": "w2", "file": "repo.go", "line": 20, "statement": "update", "tables": ["counters"], "engine": "postgres", "role": "app",
         "loop_context": [{"hop": 1, "file": "svc.go", "line": 5, "function": "Import", "kind": "per-item", "uses_loop_var": False}]},
    ]
    doc = patterns.detect({"call_sites": sites})
    got = [p for p in doc["patterns"] if p["kind"] == loopwrites.KIND]
    assert len(got) == 1 and [m["site_id"] for m in got[0]["members"]] == ["w1"]
    rule, _ = loopwrites.batch_rule({"baseline_sql": "INSERT INTO t (id, name) VALUES ($1, $2) ON CONFLICT (id) DO UPDATE SET name = $2",
                                     "write": {"kind": "upsert", "slots": {"p1": {"role": "insert", "column": "id"},
                                                                         "p2": {"role": "insert", "column": "name"}}}})
    assert rule["rule"] == "multi_row_values" and 'EXCLUDED."name"' in rule["tail"]
    rule, why = loopwrites.batch_rule({"baseline_sql": "UPDATE t SET name = $1 WHERE id = $2",
                                       "write": {"kind": "update", "slots": {}}})
    assert rule is None and why


def test_yes_no_variants():
    v, _ = yesno.variant("SELECT count(*) FROM t WHERE a = {p1:int}", "postgres", 1)
    assert v["sql"] == "SELECT EXISTS (SELECT 1 FROM t WHERE a = {p1:int}) AS codecop_exists" and v["form"] == "count"
    v, _ = yesno.variant("SELECT id, name FROM t WHERE a = {p1:int} ORDER BY id", "postgres", 2)
    assert v["sql"].endswith("FROM t WHERE a = {p1:int} LIMIT 2) codecop_t") and v["form"] == "rows"
    assert yesno.variant("SELECT a, count(*) FROM t GROUP BY a", "postgres", 1)[0] is None
    assert yesno.variant("SELECT id FROM t WHERE a = {p1:int} FOR UPDATE", "postgres", 1)[0] is None      # never drop a row lock
    assert yesno.answer([{"count": 3}], "count", 1, False) is True
    assert yesno.answer([{"codecop_exists": False}], "count", 1, True) is False
    assert yesno.answer([], "rows", 1, False) is False
