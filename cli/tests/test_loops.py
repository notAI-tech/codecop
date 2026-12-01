"""loop_context: the loops a query's callers run it in, what kind each is, and whether the query depends on it."""

from pathlib import Path

from codecop.discover import discover

BT = "`"


def run(tmp_path: Path, files: dict[str, str], settings: dict | None = None) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT))
    return discover(tmp_path, settings=settings)


def site(inv: dict, needle: str) -> dict:
    hits = [c for c in inv["call_sites"] if needle in (c["sql"] or "")]
    assert len(hits) == 1, [(c["file"], c["line"], c["sql"]) for c in hits]
    return hits[0]


def ctx(s: dict) -> list[dict]:
    return s.get("loop_context") or []


def by_line(s: dict, line: int) -> dict:
    hits = [c for c in ctx(s) if c["line"] == line]
    assert len(hits) == 1, [(c["file"], c["line"], c["kind"]) for c in ctx(s)]
    return hits[0]


def line_of(text: str, needle: str) -> int:
    return next(i for i, row in enumerate(text.split("\n"), 1) if needle in row)


# --------------------------------------------------------------------------- Go

GO = '''package jobs

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

type Store struct{ db *sql.DB }

func (s *Store) ListTenants(ctx context.Context) ([]string, error) {
	rows, err := s.db.QueryContext(ctx, "SELECT id FROM tenants WHERE active")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []string
	for rows.Next() {
		var id string
		rows.Scan(&id)
		out = append(out, id)
	}
	return out, nil
}

func (s *Store) CountEvents(ctx context.Context, tenant string, from time.Time) (int, error) {
	var n int
	err := s.db.QueryRowContext(ctx, "SELECT count(*) FROM events WHERE tenant_id = $1 AND ts >= $2", tenant, from).Scan(&n)
	return n, err
}

func (s *Store) Settings(ctx context.Context) (string, error) {
	var v string
	err := s.db.QueryRowContext(ctx, "SELECT value FROM settings LIMIT 1").Scan(&v)
	return v, err
}

func (s *Store) LoadByIDs(ctx context.Context, ids []string) error {
	_, err := s.db.QueryContext(ctx, "SELECT id, name FROM users WHERE id = ANY($1)", ids)
	return err
}

type Service struct{ store *Store }

func (svc *Service) handleBatch(ctx context.Context, tenant string, bucket time.Time) error {
	if _, err := svc.store.Settings(ctx); err != nil {
		return err
	}
	_, err := svc.store.CountEvents(ctx, tenant, bucket)
	return err
}

func (svc *Service) runAccount(ctx context.Context, tenant string, start, closed time.Time) error {
	for bucket := start; bucket.Before(closed); bucket = bucket.Add(6 * time.Hour) {
		if err := svc.handleBatch(ctx, tenant, bucket); err != nil {
			return err
		}
	}
	return nil
}

func (svc *Service) RunAll(ctx context.Context) error {
	tenants, err := svc.store.ListTenants(ctx)
	if err != nil {
		return err
	}
	for _, tenant := range tenants {
		if err := svc.runAccount(ctx, tenant, time.Now().Add(-24*time.Hour), time.Now()); err != nil {
			return err
		}
	}
	return nil
}

func (svc *Service) Backfill(ctx context.Context, ids []string) error {
	for i := 0; i < len(ids); i += 500 {
		end := i + 500
		if end > len(ids) {
			end = len(ids)
		}
		if err := svc.store.LoadByIDs(ctx, ids[i:end]); err != nil {
			return err
		}
	}
	for _, region := range []string{"us", "eu", "ap"} {
		_ = region
		svc.store.Settings(ctx)
	}
	return nil
}

func (svc *Service) Handle(w http.ResponseWriter, r *http.Request) {
	svc.RunAll(r.Context())
	svc.Backfill(r.Context(), nil)
}

func Register(svc *Service) {
	http.HandleFunc("/run", svc.Handle)
}
'''


def test_go_loops_in_callers_kinds_driver_and_dependence(tmp_path):
    inv = run(tmp_path, {"jobs/jobs.go": GO, "go.mod": "module example.com/x\n"})
    count = site(inv, "FROM events")
    assert count["in_loop"] is False                     # the meaning of in_loop does not change
    window = by_line(count, line_of(GO, "for bucket := start"))
    assert window["hop"] == 2 and window["kind"] == "time-window" and window["form"] == "counted"
    assert window["uses_loop_var"] is True
    assert window["function"].endswith("runAccount")
    tenants = by_line(count, line_of(GO, "for _, tenant := range tenants"))
    assert tenants["hop"] == 3 and tenants["kind"] == "per-item" and tenants["source"] == "query"
    assert tenants["driver"]["site_ids"] == [site(inv, "FROM tenants")["id"]]
    assert tenants["uses_loop_var"] is True
    assert tenants["inner"] == [f"jobs/jobs.go:{window['line']}"]      # buckets x tenants
    assert count["loop_depth"] == 2 and count["loop_count"] == 2
    # the same loops, on the path of the origin that goes through them
    origin = next(o for o in count["origins"] if o["kind"] == "http")
    # most relevant first: the per-item loop a query drives, then the time window nearer to the query
    assert [(c["hop"], c["kind"]) for c in origin["loop_context"]] == [(3, "per-item"), (2, "time-window")]
    assert [(c["hop"], c["kind"]) for c in count["loop_context"]] == [(3, "per-item"), (2, "time-window")]
    assert count["loop_summary"] == {
        "kind": "per-item", "hop": 3, "file": "jobs/jobs.go", "line": tenants["line"], "driver": tenants["driver"],
        "uses_loop_var": True, "verified": True, "query_per_item": True, "loops": 2, "driven_by_query": 1,
        "by_kind": {"per-item": 1, "time-window": 1}}

    # a query that ignores what the loops iterate over is the same query every time
    settings = site(inv, "FROM settings")
    # two calls below the loop the tool no longer claims it: the bucket was handed down and then not used
    assert by_line(settings, window["line"])["uses_loop_var"] is None
    fixed = by_line(settings, line_of(GO, 'range []string{"us"'))
    assert fixed["kind"] == "fixed" and fixed["count"] == 3 and fixed["uses_loop_var"] is False and fixed["hop"] == 1

    chunk = by_line(site(inv, "FROM users"), line_of(GO, "i += 500"))
    assert chunk["kind"] == "chunk" and chunk["uses_loop_var"] is True and chunk["hop"] == 1

    # the query that feeds the tenants loop is itself in no loop (rows.Next is below it, not around it)
    assert ctx(site(inv, "FROM tenants")) == []
    loops = inv["summary"]["origins"]["loops"]
    assert loops["sites_with_loop_context"] == 3 and loops["by_loop_depth"]["2"] == 2
    assert loops["by_nearest_kind"] == {"time-window": 1, "fixed": 1, "chunk": 1} or loops["by_nearest_kind"]["time-window"] >= 1


def test_loop_depth_is_a_setting_and_the_pass_can_be_turned_off(tmp_path):
    inv = run(tmp_path, {"jobs/jobs.go": GO, "go.mod": "module example.com/x\n"}, settings={"origins": {"loop_depth": 2}})
    count = site(inv, "FROM events")
    assert [c["kind"] for c in ctx(count)] == ["time-window"]
    off = run(tmp_path, {}, settings={"origins": {"loops": 0}})
    assert "loop_context" not in site(off, "FROM events")
    assert off["summary"]["origins"]["loops"] == {"enabled": False}


# --------------------------------------------------------------------------- Python

PY = '''
import time
from fastapi import APIRouter

router = APIRouter()
REGIONS = ["us", "eu"]


def fetch_orders(conn, user_id):
    return conn.execute("SELECT id, total FROM orders WHERE user_id = %s", (user_id,)).fetchall()


def fetch_flags(conn):
    return conn.execute("SELECT name FROM feature_flags").fetchall()


def load_users(conn):
    return conn.execute("SELECT id FROM users WHERE active").fetchall()


def enrich(conn, user):
    user["orders"] = fetch_orders(conn, user["id"])
    return user


@router.get("/report")
def report(conn):
    users = load_users(conn)
    out = [enrich(conn, u) for u in users]
    for region in REGIONS:
        fetch_flags(conn)
    return out


def wait_for_flags(conn):
    while True:
        if fetch_flags(conn):
            break
        time.sleep(1)


def page_orders(conn):
    offset = 0
    while True:
        rows = conn.execute("SELECT id FROM orders ORDER BY id LIMIT 100 OFFSET %s", (offset,)).fetchall()
        if not rows:
            break
        offset += len(rows)
'''


def test_python_comprehension_in_caller_constant_list_retry_and_paging(tmp_path):
    inv = run(tmp_path, {"app/report.py": PY})
    orders = site(inv, "FROM orders WHERE user_id")
    comp = by_line(orders, line_of(PY, "for u in users]"))
    assert comp["hop"] == 2 and comp["kind"] == "per-item" and comp["uses_loop_var"] is True
    assert comp["source"] == "query" and comp["driver"]["site_ids"] == [site(inv, "FROM users WHERE active")["id"]]
    flags = site(inv, "FROM feature_flags")
    fixed = by_line(flags, line_of(PY, "for region in REGIONS"))
    assert fixed["kind"] == "fixed" and fixed["count"] == 2 and fixed["uses_loop_var"] is False
    assert by_line(flags, line_of(PY, "while True:"))["kind"] == "retry-poll"
    paging = site(inv, "LIMIT 100 OFFSET")
    own = ctx(paging)[0]
    assert paging["in_loop"] is True and own["hop"] == 0 and own["kind"] == "chunk" and own["uses_loop_var"] is True
    # the query that is the collection of a loop is not inside that loop
    assert all(c["hop"] > 0 for c in ctx(site(inv, "FROM users WHERE active"))) or ctx(site(inv, "FROM users WHERE active")) == []


# --------------------------------------------------------------------------- TypeScript

TS_REPO = '''
import { pool } from "./db";

export class BookingRepository {
  async findByUser(userId: number, start: Date) {
    return pool.query("SELECT id FROM bookings WHERE user_id = $1 AND start_time >= $2", [userId, start]);
  }
  async teamMembers(teamId: number) {
    const res = await pool.query("SELECT user_id FROM memberships WHERE team_id = $1", [teamId]);
    return res.rows;
  }
}
'''
TS_SLOTS = '''
import express from "express";
import { BookingRepository } from "./repo";

const app = express();
const repo = new BookingRepository();

async function busyTimes(userId: number, start: Date) {
  return repo.findByUser(userId, start);
}

export async function availableSlots(teamId: number, start: Date) {
  const members = await repo.teamMembers(teamId);
  const all = await Promise.all(members.map(async (m) => busyTimes(m.user_id, start)));
  for (const batch of chunk(members, 50)) {
    await busyTimes(batch[0].user_id, start);
  }
  return all;
}

app.get("/slots/:team", async (req, res) => {
  res.json(await availableSlots(Number(req.params.team), new Date()));
});
'''


def test_typescript_map_callback_in_caller_is_a_loop_with_its_driver(tmp_path):
    inv = run(tmp_path, {"src/db.ts": 'import { Pool } from "pg";\nexport const pool = new Pool();\n',
                         "src/repo.ts": TS_REPO, "src/slots.ts": TS_SLOTS})
    s = site(inv, "FROM bookings")
    assert s["in_loop"] is False
    cb = by_line(s, line_of(TS_SLOTS, "members.map("))
    assert cb["hop"] == 2 and cb["form"] == "callback" and cb["kind"] == "per-item" and cb["uses_loop_var"] is True
    assert cb["source"] == "query" and cb["driver"]["site_ids"] == [site(inv, "FROM memberships")["id"]]
    assert by_line(s, line_of(TS_SLOTS, "of chunk(members"))["kind"] == "chunk"
    origin = next(o for o in s["origins"] if o["kind"] == "http")
    assert {c["line"] for c in origin["loop_context"]} >= {cb["line"]}


# --------------------------------------------------------------------------- Rust and Java

RUST = '''
use sqlx::PgPool;

pub async fn load_item(pool: &PgPool, id: i64) -> Result<(), sqlx::Error> {
    sqlx::query("SELECT name FROM items WHERE id = $1").bind(id).fetch_one(pool).await?;
    Ok(())
}

pub async fn load_all(pool: &PgPool, ids: Vec<i64>) -> Result<(), sqlx::Error> {
    for id in ids.iter() {
        load_item(pool, *id).await?;
    }
    for attempt in 0..3 {
        load_item(pool, 7).await?;
    }
    Ok(())
}
'''

JAVA = '''
package app;

import java.util.List;
import org.springframework.jdbc.core.JdbcTemplate;

public class Reports {
    private final JdbcTemplate jdbc;

    public Reports(JdbcTemplate jdbc) { this.jdbc = jdbc; }

    public Integer total(long accountId) {
        return jdbc.queryForObject("SELECT sum(amount) FROM payments WHERE account_id = ?", Integer.class, accountId);
    }

    public List<Long> accounts() {
        return jdbc.queryForList("SELECT id FROM accounts", Long.class);
    }

    public void all() {
        List<Long> ids = accounts();
        for (Long id : ids) {
            total(id);
        }
        ids.forEach(x -> total(x));
    }
}
'''


def test_rust_and_java_loops_in_the_caller(tmp_path):
    inv = run(tmp_path, {"src/items.rs": RUST, "Cargo.toml": "[package]\nname = 'x'\n",
                         "src/main/java/app/Reports.java": JAVA})
    item = site(inv, "FROM items")
    each = by_line(item, line_of(RUST, "for id in ids.iter()"))
    assert each["hop"] == 1 and each["kind"] == "per-item" and each["uses_loop_var"] is True and each["source"] == "parameter"
    retry = by_line(item, line_of(RUST, "for attempt in 0..3"))
    assert retry["kind"] == "retry-poll" and retry["uses_loop_var"] is False

    pay = site(inv, "FROM payments")
    loop = by_line(pay, line_of(JAVA, "for (Long id : ids)"))
    assert loop["hop"] == 1 and loop["kind"] == "per-item" and loop["uses_loop_var"] is True
    assert loop["source"] == "query" and loop["driver"]["site_ids"] == [site(inv, "FROM accounts")["id"]]
    lam = by_line(pay, line_of(JAVA, "ids.forEach("))
    assert lam["form"] == "callback" and lam["uses_loop_var"] is True
