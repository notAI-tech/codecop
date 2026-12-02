"""Statement shapes (shapes/): counts, substring search, keyset paging, bulk writes; result_use length / sample."""
from pathlib import Path

from codecop import shapes
from codecop.discover import discover
from codecop.shapes import bulkwrite, count, keyset, substring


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


SAMPLER = {
    "pyproject.toml": '[project]\nname = "x"\ndependencies = ["psycopg>=3"]\n',
    "app/repo.py": '''
import random


class Repo:
    def __init__(self, conn):
        self.conn = conn

    def active_ids(self):
        rows = self.conn.execute("SELECT id FROM orgs WHERE status = %s", ("active",)).fetchall()
        return [r[0] for r in rows]

    def trace_ids(self, project_id):
        rows = self.conn.execute("SELECT id FROM traces WHERE project_id = %s", (project_id,)).fetchall()
        return [r[0] for r in rows]

    def label_ids(self, project_id):
        rows = self.conn.execute("SELECT id FROM labels WHERE project_id = %s", (project_id,)).fetchall()
        return [r[0] for r in rows]


def dispatch(repo, send):
    ids = repo.active_ids()
    for i in ids:
        send(i)
    print("done", len(ids))
    return {"count": len(ids)}


def pick(repo, project_id, rate, run):
    ids = repo.trace_ids(project_id)
    if not ids:
        raise ValueError("none")
    if rate < 1.0:
        k = max(1, int(len(ids) * rate))
        ids = random.sample(ids, k)
    run(ids)


def how_many(repo, project_id):
    labels = repo.label_ids(project_id)
    total = len(labels)
    return {"labels": total}
''',
}


CFG = shapes.settings_of(None)


def test_count_variants():
    v, _ = count.variant("SELECT count(*) FROM t WHERE a = {p1:int}", "postgres", "total", CFG)
    assert v["sql"] == "SELECT count(*) AS codecop_n FROM (SELECT 1 FROM t WHERE a = {p1:int} LIMIT 1001) codecop_c"
    v, _ = count.variant("SELECT COUNT(*) FROM (SELECT t.user_id FROM t WHERE t.p = {p1:uuid} GROUP BY t.user_id) AS anon_1", "postgres", "total", CFG)
    assert v["sql"].startswith("SELECT count(*) AS codecop_n FROM (SELECT t.user_id FROM t WHERE t.p = {p1:uuid} GROUP BY t.user_id LIMIT 1001)")
    v, _ = count.variant("SELECT COUNT(DISTINCT risk_id) FROM e WHERE tenant = {p1:text}", "postgres", "distinct", CFG)
    assert "SELECT DISTINCT risk_id AS codecop_v FROM e WHERE tenant = {p1:text}" in v["sql"] and "codecop_v IS NOT NULL" in v["sql"]
    v, _ = count.variant("SELECT country, count(distinct userId) as users FROM ev WHERE p = {p1:String} GROUP BY country ORDER BY users DESC LIMIT 10",
                         "clickhouse", "uniq", CFG)
    assert v["sql"] == "SELECT country, uniq(userId) as users FROM ev WHERE p = {p1:String} GROUP BY country ORDER BY users DESC LIMIT 10"
    v, _ = count.variant("SELECT id FROM traces WHERE project_id = {p1:uuid}", "postgres", "sample", CFG)
    assert "row_number() OVER (ORDER BY random())" in v["sql"] and "floor(codecop_total * 0.1)" in v["sql"]
    # the subset and size check of a sample: every row is one of the statement's, as many as the code keeps
    ok = {"ok": True}
    assert count.outcome({"variant": v}, {"before": ok, "after": ok, "statement_rows": 50, "variant_rows": 5,
                                           "code_k": 5, "subset": True})["reason"] == "sample_in_database_verified"
    # a capped count is never fixed: above the cap it is a trade-off, within it nothing to gain
    cap = {"variant": {"form": "capped", "cap": 1000}}
    m = {"ok": True, "read_bytes": 100_000, "read_rows": 5000}
    assert count.outcome(cap, {"before": m, "after": {**m, "read_bytes": 10_000}, "statement_number": 5000, "variant_number": 1001,
                               "pages": True})["state"] == "blocked"
    assert count.outcome(cap, {"before": m, "after": m, "statement_number": 40, "variant_number": 40, "pages": True})["state"] == "nothing_to_gain"


DEFS = {"readings": {"name": "readings", "create_sql": "CREATE TABLE readings (id bigint PRIMARY KEY, sensor_id text NOT NULL, "
                                                       "time timestamptz NOT NULL, msg text)"}}


def test_keyset_keys_and_forms():
    k, why = keyset.keys("SELECT h.id, h.msg FROM readings AS h WHERE h.sensor_id = {p1:text} ORDER BY time DESC LIMIT {p2:int} OFFSET {p3:int}", DEFS)
    assert k["order"] == ["time", "id"] and k["desc"] and k["added"] == ["id"] and not k["nullable"]
    off, ks = keyset._forms("SELECT h.id, h.msg FROM readings AS h WHERE h.sensor_id = 'm' ORDER BY time DESC LIMIT 50 OFFSET 100", k, 50)
    assert off.endswith('ORDER BY h."time" DESC, h."id" DESC LIMIT 50 OFFSET @@off@@')
    assert 'WHERE (h.sensor_id = \'m\') AND (h."time", h."id") < (@@after@@)' in ks
    assert keyset.keys("SELECT a, count(*) FROM readings GROUP BY a ORDER BY a LIMIT 5 OFFSET 10", DEFS)[0] is None
    assert keyset.keys("SELECT * FROM readings ORDER BY time DESC, id ASC LIMIT 5 OFFSET 10", DEFS)[1] == "mixed directions"


def test_bulk_write_qualifies():
    w = {"kind": "delete", "key": {"eq": ["sensor_id"], "range": [], "in": []}, "unique": ["id"], "where": "sensor_id = %(codecop_p1)s"}
    assert bulkwrite._qualifies(w, "DELETE FROM readings WHERE sensor_id = $1") == "parent_key"
    assert bulkwrite._qualifies({**w, "key": {"eq": ["id"], "range": [], "in": []}}, "DELETE FROM readings WHERE id = $1") is None
    assert bulkwrite._qualifies({**w, "key": {"eq": [], "range": ["created_at"], "in": []}, "where": "created_at < %(codecop_p1)s"},
                                "DELETE FROM h WHERE created_at < $1") == "range"
    assert bulkwrite._qualifies({**w, "key": {"eq": [], "range": [], "in": ["id"]}}, "DELETE FROM h WHERE id IN ($1)") is None
    assert bulkwrite._bind("DELETE FROM h WHERE a = $1 AND b < $2", {"p1": "x'y", "p2": 3}) == "DELETE FROM h WHERE a = 'x''y' AND b < '3'"


SEARCH = {
    "pyproject.toml": '[project]\nname = "x"\ndependencies = ["sqlalchemy>=2", "asyncpg"]\n',
    "app/repo.py": '''
from sqlalchemy import select


def filters(stmt, t, name=None, q=None):
    if name:
        stmt = stmt.where(t.c.name.ilike(f"%{name}%"))
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(t.c.session_id.ilike(pattern))
    return stmt


def by_prefix(t, p):
    return select(t).where(t.c.name.like(p + "%"))
''',
    "app/store.go": '''package app

const searchUsers = `SELECT id FROM users WHERE lower(email) LIKE '%' || $1 || '%'`
''',
}


CONNECT = {
    "app/db.py": '''
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

engine = create_async_engine("postgresql+asyncpg://db/app", pool_size=5)
worker_engine = create_async_engine("postgresql+asyncpg://db/app", poolclass=NullPool)


@celery.task
def process(item_id):
    return item_id
''',
    "cmd/main.go": '''package main

import (
\t"database/sql"
\t_ "github.com/lib/pq"
)

func open(dsn string) *sql.DB {
\tdb, _ := sql.Open("postgres", dsn)
\treturn db
}
''',
    "web/ch.ts": '''import { createClient } from "@clickhouse/client";
export const ch = createClient({ host: "http://localhost:8123", request_timeout: 60000 });
''',
}


def test_dbconn_rules(tmp_path):
    from codecop.kinds import dbconn
    for name, body in CONNECT.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    by_lang = {"python": ["app/db.py"], "go": ["cmd/main.go"], "typescript": ["web/ch.ts"]}
    sites = dbconn.discover_sites(tmp_path, by_lang, dbconn.settings_of(None))
    got = {(s["client"], c["scenario"]) for s in sites for c in dbconn.classify([s], dbconn.evidence(tmp_path, by_lang))}
    assert got == {("sqlalchemy", "no_statement_timeout"), ("sqlalchemy", "connection_per_task"), ("database/sql", "no_statement_timeout"),
                   ("database/sql", "unbounded_pool"), ("clickhouse-js", "no_max_execution_time")}
    # a statement timeout set anywhere (here a migration) answers the timeout findings
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.sql").write_text("ALTER ROLE app SET statement_timeout = '30s';\n")
    got = {c["scenario"] for s in sites for c in dbconn.classify([s], dbconn.evidence(tmp_path, by_lang))}
    assert "no_statement_timeout" not in got and "unbounded_pool" in got


def test_substring_scan(tmp_path):
    for name, body in SEARCH.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    got = {(h["column"], h["op"], h["lower"]) for h in substring.scan(tmp_path, {"call_sites": []})}
    # a prefix search (`p + "%"`) can use a btree index: not a substring search
    assert got == {("name", "ILIKE", False), ("session_id", "ILIKE", False), ("email", "LIKE", True)}
