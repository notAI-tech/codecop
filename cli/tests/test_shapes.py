"""Statement shapes (shapes/): counts, substring search, keyset paging, bulk writes; result_use length / sample."""
from pathlib import Path

from codecop import shapes
from codecop.discover import discover
from codecop.shapes import bulkwrite, count, keyset, substring, together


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


REDUCES = {
    "package.json": '{"name": "x", "dependencies": {"pg": "^8"}}',
    "src/stats.ts": '''import { Pool } from "pg";
const pool = new Pool();

export async function unique(ws: string) {
  const { rows } = await pool.query("SELECT commenter_id FROM dm_log WHERE workspace_id = $1", [ws]);
  return new Set(rows.map((r) => r.commenter_id)).size;
}

export async function perDev(since: string) {
  const { rows: pulls } = await pool.query("SELECT developer_id, points FROM pulls WHERE pulled_at >= $1", [since]);
  const scores: Record<number, number> = {};
  for (const p of pulls ?? []) {
    scores[p.developer_id] = (scores[p.developer_id] ?? 0) + p.points;
  }
  return Object.entries(scores).sort((a, b) => b[1] - a[1]).slice(0, 20);
}

export async function both(ws: string) {
  const [{ rows: a }, { rows: b }] = await Promise.all([
    pool.query("SELECT status FROM sends WHERE workspace_id = $1", [ws]),
    pool.query("SELECT opened_at, status FROM opens WHERE workspace_id = $1", [ws]),
  ]);
  const t = { sent: 0, opened: 0, bounced: 0 };
  for (const r of b) {
    t.sent++;
    if (r.opened_at) t.opened++;
    if (r.status === "bounced") t.bounced++;
  }
  return { a, t };
}

export async function alsoLogged(ws: string) {
  const { rows } = await pool.query("SELECT user_id FROM visits WHERE workspace_id = $1", [ws]);
  const counts: Record<string, number> = {};
  for (const r of rows) {
    counts[r.user_id] = (counts[r.user_id] ?? 0) + 1;
    console.log(r);
  }
  return counts;
}

export async function alsoSpread(ws: string) {
  const { rows } = await pool.query("SELECT tag FROM labels WHERE workspace_id = $1", [ws]);
  const n = new Set(rows.map((r) => r.tag)).size;
  return { n, all: [...rows] };
}
''',
}


def test_rows_only_reduced(tmp_path):
    """A distinct count or a tally is a site only when it is the rows' only use; when in doubt the rows are used."""
    inv = run(tmp_path, REDUCES)
    from codecop.shapes import reduce
    want = {"FROM dm_log": ("distinct", {"keys": ["commenter_id"]}),
            "FROM pulls": ("tally", {"tallies": [{"to": "scores", "keys": ["developer_id"], "agg": "sum", "value": "points", "when": None}]}),
            "FROM opens": ("tally", None),
            "FROM sends": None,              # returned
            "FROM visits": None,             # the row is also logged
            "FROM labels": None}             # the rows are also spread into the response
    for needle, expect in want.items():
        got = reduce.code_use(site(inv, needle))
        if expect is None or expect[1] is not None:
            assert got == expect, needle
        else:
            assert got and got[0] == expect[0], needle
    t = reduce.code_use(site(inv, "FROM opens"))[1]["tallies"]
    assert [(e["to"], e["when"] and e["when"]["col"], e["when"] and e["when"]["eq"]) for e in t] == \
        [("t.sent", None, None), ("t.opened", "opened_at", None), ("t.bounced", "status", "bounced")]


def test_aggregate_verdicts():
    """Same numbers and fewer rows sent: fixed; a client cap that cuts the code's number: a problem found, never fixed, and
    a question when the rows above the cap were made to match one key; another number: blocked."""
    from codecop.shapes import reduce
    spec = {"tallies": [{"to": "s", "keys": ["dev"], "agg": "sum", "value": "pts", "when": None}]}
    sql = 'SELECT "p"."dev", "p"."pts" FROM "p" LIMIT 1000'
    v, _ = reduce.variant(sql, "tally", spec, None, False, "postgres")
    assert v["sql"].startswith('SELECT "dev" AS codecop_k0, sum("pts") AS codecop_a0 FROM (SELECT') and v["sql"].endswith('GROUP BY "dev"')
    capped, _ = reduce.variant(sql, "tally", spec, 1000, False, "postgres")
    assert "LIMIT" not in capped["full_sql"] and capped["code_sql"].endswith("LIMIT 1000")
    ok = {"ok": True, "duration_ms": 5.0}
    base = {"before": ok, "after": ok, "replayed": True, "same_full": True, "same_code": True, "statement_rows": 900, "variant_rows": 20, "full_rows": 900}
    assert reduce.outcome({"variant": v}, base)["reason"] == "aggregate_in_database_verified"
    assert reduce.outcome({"variant": v}, {**base, "same_full": False})["state"] == "blocked"
    # MongoDB: documents + index keys examined decide whether the server's work moved, never whole-millisecond time
    from codecop.precision import kind_outcome
    for docs, keys, want in (([900, 900], [900, 900], "negligible_gain"), ([900, 0], [900, 900], None)):
        f = {"kind": "dbshape", "outcome": {"state": "fixed", "reason": "dbshape.aggregate_in_database_verified",
                                            "evidence": {"read_rows": docs, "keys_examined": keys, "duration_ms": [9, 3]}}}
        assert (kind_outcome(f) or {}).get("reason") == want, (docs, keys)
    cut = {**base, "same_code": False, "statement_rows": 1000, "full_rows": 2500}
    assert reduce.outcome({"variant": capped}, cut)["reason"] == "aggregate_client_cap_cuts_answer"
    assert reduce.outcome({"variant": capped}, {**cut, "forced": {"columns": ["dev"], "rows": 2500}})["state"] == "not_judged"
    assert reduce.outcome({"variant": capped}, {**cut, "same_code": True, "full_rows": 900})["state"] == "not_judged"
    # a read the client cuts, used whole (shapes/capped.py): never fixed, never "already fast"; a stated size decides
    from codecop.shapes import capped as C
    cv = {"variant": {"cap": 1000}}
    for got, full, size, want in ((1000, 9000, {}, "not_judged"), (800, 800, {}, "nothing_to_gain"),
                                  (1000, 9000, {"rows": 50_000, "known": True}, "blocked"), (1000, 9000, {"rows": 400, "known": True}, "nothing_to_gain"),
                                  (1000, 9000, {"rows": 50_000, "known": False}, "not_judged")):
        assert C.judged(C.outcome(cv, {"rows_code_gets": got, "rows_matching": full}), 1000, size)["state"] == want, (got, full, size)
    # the code's own LIMIT above the sandbox's rows: the cut is not shown, so a stated size never makes it a problem found
    lv, small = {"variant": {"cap": 5000, "form": "code_limit"}}, {"rows_code_gets": 4900, "rows_matching": 4900, "sandbox_table_rows": 4900}
    assert [C.judged(C.outcome(lv, small), 5000, size)["state"] for size in ({}, {"rows": 50_000, "known": True}, {"rows": 400, "known": True})] \
        == ["not_judged", "not_judged", "nothing_to_gain"]
    assert [C.client_cut({"expr": e, "orm": {"notes": "capped at max_rows 1000"}}) for e in
            ('t.select("*")', "t.limit(5000)", "t.limit(10)", "t.range(0, n)", 't.select("id", { count: "exact", head: true })', "t.maybeSingle()")] == \
        [1000, 1000, None, None, None, None]
    # the code's reduction replayed: JavaScript truthiness under an `if`, sums of integers exact
    t = {"use": "tally", "tallies": [{"to": "n", "keys": [], "agg": "count", "value": None, "when": {"col": "at", "eq": None, "js": True}}]}
    assert reduce.code_answer(t, [{"at": None}, {"at": "x"}, {"at": ""}, {"at": []}]) == {"0": {"": 2}}
    assert reduce.same({"0": {"a": 3}}, {"0": {"a": 3}}) == (True, False) and reduce.same({"0": {"a": 0.1 + 0.2}}, {"0": {"a": 0.3}}) == (True, True)


def test_together_verdicts():
    # several reads merged into one: fixed only with the same values and on a hot path; elsewhere a Low value fix
    ok = {"ok": True, "read_bytes": 100, "duration_ms": 0.2}
    r = {"before": ok, "after": ok, "same_values": True, "round_trips": [3, 1]}
    for plan, result, reason in (({"path": "every_request"}, r, "together_verified"),
                                 ({"path": ""}, r, "negligible_gain"),
                                 ({"path": "per_item"}, {**r, "same_values": False}, "together_values_differ")):
        assert together.outcome(plan, result)["reason"] == reason
    # a write to the table between the reads is not judged
    assert shapes.outcome({"rule": "together", "skip": "together_write_between"}, None)["state"] == "not_judged"


DEFS = {"readings": {"name": "readings", "create_sql": "CREATE TABLE readings (id bigint PRIMARY KEY, sensor_id text NOT NULL, "
                                                       "time timestamptz NOT NULL, msg text)"}}


def test_keyset_keys_and_forms():
    k, why = keyset.keys("SELECT h.id, h.msg FROM readings AS h WHERE h.sensor_id = {p1:text} ORDER BY time DESC LIMIT {p2:int} OFFSET {p3:int}", DEFS)
    assert k["order"] == ["time", "id"] and k["desc"] and k["added"] == ["id"] and not k["nullable"]
    off, ks, _first = keyset._forms("SELECT h.id, h.msg FROM readings AS h WHERE h.sensor_id = 'm' ORDER BY time DESC LIMIT 50 OFFSET 100", k, 50)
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
    "app/files.js": '''
const inUse = db.prepare('SELECT 1 FROM notes WHERE instr(body, ?) > 0 LIMIT 1');
const word = '%' + name + '%';
const recent = db.prepare('SELECT n.id FROM (SELECT id, body FROM notes ORDER BY id DESC LIMIT 1000) n WHERE lower(n.body) LIKE ?');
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


JAVA_RUST = {
    "svc/src/main/java/app/Db.java": '''package app;
import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import java.sql.Connection;
import java.sql.DriverManager;

public class Db {
    private static final String URL = "jdbc:postgresql://db/app";

    @Bean
    public HikariDataSource dataSource() {
        HikariConfig cfg = new HikariConfig();
        cfg.setJdbcUrl(URL);
        cfg.setConnectionTimeout(0);
        return new HikariDataSource(cfg);
    }

    public int countOrders(String user) throws Exception {
        try (Connection c = DriverManager.getConnection("jdbc:postgresql://db/app", "app", "s3cret")) {
            return 1;
        }
    }

    public boolean healthCheck() throws Exception {
        try (Connection c = DriverManager.getConnection(URL)) { return true; }
    }

    public void report() {
        HikariDataSource ds = new HikariDataSource(config());
        ds.close();
    }
}
''',
    "svc/src/main/resources/application.yml": "spring:\n  datasource:\n    url: jdbc:postgresql://db:5432/app\n    password: s3cret\n"
                                              "    hikari:\n      maximum-pool-size: 20\n",
    "svc/src/main/resources/application-mysql.properties": "spring.datasource.url=jdbc:mysql://db/app\n",
    "svc/src/test/resources/application.properties": "spring.datasource.url=jdbc:postgresql://localhost/test\n",
    "svc/pom.xml": "<dependency><groupId>org.postgresql</groupId><artifactId>postgresql</artifactId></dependency>\n",
    "api/src/db.rs": '''use sqlx::postgres::{PgPool, PgPoolOptions};
use sqlx::{Connection, PgConnection};

pub async fn connect(url: &str) -> PgPool {
    PgPoolOptions::new().max_connections(20).connect(url).await.unwrap()
}

pub async fn list_orders(url: &str) -> Vec<i64> {
    let mut conn = PgConnection::connect(url).await.unwrap();
    vec![]
}

pub async fn export_all(url: &str) {
    let pool = PgPoolOptions::new()
        .max_connections(2)
        .connect(url)
        .await
        .unwrap();
    let _ = pool;
}

#[cfg(test)]
mod tests {
    use super::*;
    async fn t() { let _ = PgConnection::connect("postgres://localhost/test").await; }
}
''',
    "api/src/pool.rs": '''use deadpool_postgres::{Manager, Pool};

pub fn make_pool(mgr: Manager) -> Pool {
    Pool::builder(mgr).max_size(16).build().unwrap()
}
''',
}
# (client, function) -> scenarios when every site is on a request path and the repository sets no statement timeout
JAVA_RUST_TABLE = {
    ("hikaricp", "dataSource"): {"no_statement_timeout", "no_pool_wait_timeout"},          # a bean: built once; connectionTimeout 0 waits forever
    ("jdbc", "countOrders"): {"no_statement_timeout", "connection_per_task"},
    ("jdbc", "healthCheck"): {"no_statement_timeout"},                                     # a health check opens its own, on purpose
    ("hikaricp", "report"): {"no_statement_timeout", "connection_per_task"},               # a pool built in the method
    ("spring-datasource", ""): {"no_statement_timeout"},                                   # Spring's Hikari pool: bounded by default
    ("sqlx", "connect"): {"no_statement_timeout"},                                         # a start-up function: built once
    ("sqlx-connection", "list_orders"): {"no_statement_timeout", "connection_per_task"},
    ("sqlx", "export_all"): {"no_statement_timeout", "connection_per_task"},               # a pool built in the function
    ("deadpool", "make_pool"): {"no_statement_timeout", "no_pool_wait_timeout"},           # deadpool sets no wait timeout by default
}


def test_dbconn_java_and_rust_table(tmp_path):
    """Java (HikariCP, Spring datasource, JDBC) and Rust (sqlx, deadpool): which site ends in which scenario. Only a
    connection per task is ever measured; timeouts and pool waits are risks. Test code, another engine and credentials stay out."""
    from codecop.kinds import dbconn
    for name, body in JAVA_RUST.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    by_lang = {"java": ["svc/src/main/java/app/Db.java"], "rust": ["api/src/db.rs", "api/src/pool.rs"]}
    sites = dbconn.discover_sites(tmp_path, by_lang, dbconn.settings_of(None))
    for s in sites:
        s["on_path"] = True
    assert not any("s3cret" in s["call"] for s in sites), "credentials are never kept"
    got: dict = {}
    for c in dbconn.classify(sites, dbconn.evidence(tmp_path, by_lang)):
        got.setdefault((c["client"], c.get("function") or ""), set()).add(c["scenario"])
    assert got == JAVA_RUST_TABLE
    # a statement bound in Java's own words (a JPA query timeout in a properties file) answers the timeout risk
    (tmp_path / "svc/src/main/resources/application.properties").write_text("spring.jpa.properties.jakarta.persistence.query.timeout=5000\n")
    left = {c["scenario"] for c in dbconn.classify(sites, dbconn.evidence(tmp_path, by_lang))}
    assert "no_statement_timeout" not in left and {"connection_per_task", "no_pool_wait_timeout"} <= left
    # off a request or job path nothing is a connection per task
    for s in sites:
        s["on_path"] = False
    assert "connection_per_task" not in {c["scenario"] for c in dbconn.classify(sites, dbconn.evidence(tmp_path, by_lang))}


def test_substring_scan(tmp_path):
    for name, body in SEARCH.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    got = {(h["column"], h["op"], h["lower"]) for h in substring.scan(tmp_path, {"call_sites": []})}
    # a prefix search (`p + "%"`) can use a btree index: not a substring search
    # a search over a subquery capped by its own LIMIT is not a site; instr is the same finding as LIKE
    assert got == {("name", "ILIKE", False), ("session_id", "ILIKE", False), ("email", "LIKE", True), ("body", "INSTR", False)}
    # verdict rule: a substring test no index answers (instr, strpos, position, GLOB) is flagged, never measured, on any engine
    rank = {"engine": "postgres", "table_definitions": [{"name": "notes", "create_sql": "CREATE TABLE notes (id bigint PRIMARY KEY, body text)"}]}
    flags = [p for p in substring.plans({"call_sites": []}, rank, CFG, tmp_path) if p.get("form") == "not_like"]
    assert flags and all(p["skip"] == "substring_flag_only" and p.get("check") for p in flags)
