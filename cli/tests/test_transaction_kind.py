"""The transaction kind (kinds/transaction): discovery per language, the rules, the binder, the schedule runner on SQLite
for every scenario SQLite can run (in-process, no container), the verdicts, and the contract. The PostgreSQL scenarios
run in the sandbox tests at the end (marker `sandbox`)."""

import pytest

from codecop import kinds
from codecop.kinds.transaction import bind, measure as M, rules, scenarios as S, shapes
from codecop.kinds.transaction.schedule import SqliteDb

# ---- discovery -------------------------------------------------------------------------------------------------------

PY = '''import requests
from django.db import transaction


def pay(order_id):
    with transaction.atomic():
        Order.objects.filter(id=order_id).update(state="paid")
        requests.post("https://bank.example/charge", json={})
    return True


def bump(pk):
    counter = Counter.objects.get(pk=pk)
    counter.hits += 1
    counter.save()
'''

GO = '''package store

func (s *Store) Move(ctx context.Context, id int) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "UPDATE accounts SET balance = balance - 1 WHERE id = $1", id); err != nil {
		return err
	}
	resp, err := http.Post(s.url, "application/json", nil)
	_ = resp
	return tx.Commit()
}
'''

RS = '''impl Repo {
    pub async fn save(&self, id: i64) -> Result<()> {
        let mut tx = self
            .pool
            .begin()
            .await?;
        sqlx::query("UPDATE jobs SET state = 'done' WHERE id = $1").bind(id).execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(())
    }
}
'''

TS = '''export async function transfer(a: string, b: string) {
  await prisma.$transaction(async (tx) => {
    await tx.account.update({ where: { id: a }, data: { balance: { decrement: 1 } } });
    await fetch("https://hooks.example/notify");
  });
}
'''

JAVA = '''public class Billing {
    @Transactional
    public void charge(long id) {
        repo.lock(id);
        restTemplate.postForObject(url, body, String.class);
    }
}
'''


def test_blocks_per_language_with_what_runs_inside():
    py = shapes.blocks(PY, "python")
    assert py[0]["form"] == "with_block" and py[0]["symbol"] == "pay" and py[0]["line"] == 6
    assert shapes.block_calls(PY, "python", py[0])[0]["what"] == "http"
    go = shapes.blocks(GO, "go")
    assert go[0]["form"] == "begin_commit" and go[0]["tx_var"] == "tx" and go[0]["line"] == 4 and go[0]["end_line"] == 13
    assert shapes.block_calls(GO, "go", go[0])[0]["what"] == "http"
    rs = shapes.blocks(RS, "rust")
    assert rs and rs[0]["tx_var"] == "tx" and rs[0]["symbol"] == "save", "a begin() over several lines is one statement"
    assert shapes.callees(RS, rs[0]) == [] or all(c["name"] for c in shapes.callees(RS, rs[0]))
    ts = shapes.blocks(TS, "typescript")
    assert ts[0]["form"] == "closure" and ts[0]["tx_var"] == "tx" and shapes.block_calls(TS, "typescript", ts[0])[0]["what"] == "http"
    jv = shapes.blocks(JAVA, "java")
    assert jv[0]["form"] == "annotation" and shapes.block_calls(JAVA, "java", jv[0])[0]["what"] == "http"


# ---- rules ---------------------------------------------------------------------------------------------------------------

def site(i, file, line, sql, stmt, tables, writes=(), symbol="f", engine="postgres"):
    return {"id": f"q{i}", "file": file, "line": line, "sql": sql, "statement": stmt, "tables": list(tables), "writes": list(writes),
            "symbol": symbol, "engine": engine, "is_test": False}


POLL = ("SELECT r.id, r.status FROM runs r JOIN schedules s ON s.id = r.schedule_id LEFT JOIN deliveries d ON d.run_id = r.id "
        "WHERE s.webhook_id = $1 AND d.run_id IS NULL AND r.status IN ('succeeded', 'failed') ORDER BY r.queued_at LIMIT $2")
MARK = ("INSERT INTO deliveries (run_id, webhook_id) SELECT r.id, $1 FROM runs r JOIN schedules s ON s.id = r.schedule_id "
        "WHERE r.id = $2 AND s.webhook_id = $1 ON CONFLICT (run_id) DO NOTHING")


def test_rules_find_each_scenario(tmp_path):
    inv = {"call_sites": [
        site(1, "repo.rs", 498, POLL, "select", ["runs", "schedules", "deliveries"], symbol="unsent_runs"),
        site(2, "repo.rs", 534, MARK, "insert", ["deliveries", "runs", "schedules"], ["deliveries"], symbol="mark_sent"),
        site(3, "q.go", 10, "SELECT id FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1 FOR UPDATE", "select", ["jobs"], symbol="claim"),
        site(4, "q.go", 14, "UPDATE jobs SET status = 'done' WHERE id = $1", "update", ["jobs"], ["jobs"], symbol="claim"),
        site(5, "w.py", 3, "SELECT balance FROM wallets WHERE id = %s", "select", ["wallets"], symbol="add"),
        site(6, "w.py", 5, "UPDATE wallets SET balance = %s WHERE id = %s", "update", ["wallets"], ["wallets"], symbol="add"),
        site(7, "safe.go", 3, "SELECT id FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED", "select", ["jobs"]),
        site(8, "pay.go", 8, "UPDATE accounts SET balance = balance - 1 WHERE id = $1", "update", ["accounts"], ["accounts"], symbol="Move"),
    ]}
    block = {"id": "b1", "shape": "tx", "file": "pay.go", "line": 4, "end_line": 13, "symbol": "Move", "form": "begin_commit", "tx_var": "tx",
             "calls": [{"line": 10, "what": "http", "text": "http.Post(...)"}], "callees": []}
    cands, counts = rules.classify([block], inv, tmp_path)
    by = {c["scenario"]: c for c in cands}
    assert by["poll_then_mark"]["mark_line"] == 534 and by["poll_then_mark"]["tables"] == ["runs", "deliveries"]
    assert by["queue_claim"]["done_sql"].startswith("UPDATE jobs")
    assert by["read_modify_write"]["column"] == "balance"
    assert by["call_in_transaction"]["id"] == "b1" and by["call_in_transaction"]["call"]["what"] == "http"
    assert counts["already_safe.claims_skip_locked"] == 1
    assert kinds.get("transaction").reasons, "registered"


def test_fk_without_index_from_the_repository_ddl(tmp_path):
    (tmp_path / "m.sql").write_text("CREATE TABLE parent (id bigint PRIMARY KEY);\n"
                                    "CREATE TABLE child (id bigint PRIMARY KEY, parent_id bigint NOT NULL REFERENCES parent (id) ON DELETE CASCADE);\n"
                                    "CREATE TABLE other (id bigint PRIMARY KEY, parent_id bigint REFERENCES parent (id));\n"
                                    "CREATE INDEX ON other (parent_id);\n")
    inv = {"tables": [{"name": n, "defined_at": ["m.sql:1"]} for n in ("parent", "child", "other")],
           "call_sites": [site(1, "a.py", 3, "DELETE FROM parent WHERE id = %s", "delete", ["parent"], ["parent"])]}
    cands, _ = rules.classify([], inv, tmp_path)
    fk = [c for c in cands if c["scenario"] == "fk_without_index"]
    assert len(fk) == 1 and fk[0]["fk"]["child"] == "child" and fk[0]["fk"]["on_delete"] == "CASCADE"


CHECKED = '''export async function POST(userId: string) {
  const open = await db.visit.findFirst({ where: { userId, endedAt: null } });
  if (open) return open;
  {lock}
  return db.visit.create({ data: { userId, note: 'x' } });
}
'''


@pytest.mark.parametrize("read, insert, uniques, lock, candidate", [
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1', None, [], "", True),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1', None, [["userId"]], "", False),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1', None, [["userId", "note"]], "", False),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1',
     'INSERT INTO "Visit" ("userId", "note", "id") VALUES («userId», «x», «generated») ON CONFLICT DO NOTHING', [], "", True),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1',
     'INSERT INTO "Visit" ("userId", "note", "id") VALUES («userId», «x», «generated») ON CONFLICT DO NOTHING', [["userId"]], "", False),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» AND "endedAt" IS NULL LIMIT 1', None, [], "await advisoryLock(tx, userId);", False),
    ('SELECT "id" FROM "Visit" WHERE "userId" = «userId» LIMIT 1 FOR UPDATE', None, [], "", False),
    ('SELECT COUNT(*) FROM "Visit" WHERE "userId" = «userId»', None, [], "", False),
])
def test_check_then_insert_is_a_candidate_only_with_nothing_that_makes_the_key_unique(tmp_path, read, insert, uniques, lock, candidate):
    (tmp_path / "r.ts").write_text(CHECKED.replace("{lock}", lock))
    insert = insert or 'INSERT INTO "Visit" ("userId", "note", "id") VALUES («userId», «x», «generated») RETURNING "id"'
    inv = {"tables": [{"name": "Visit", "primary_key": "id", "columns": [{"name": c, "type": "String"} for c in ("id", "userId", "note", "endedAt")],
                       "indexes": [{"columns": u, "unique": True} for u in uniques], "defined_at": ["schema.prisma:1"]}],
           "call_sites": [site(1, "r.ts", 2, read, "select", ["Visit"], symbol="POST"),
                          site(2, "r.ts", 5, insert, "insert", ["Visit"], ["Visit"], symbol="POST")]}
    got = [c for c in rules.classify([], inv, tmp_path)[0] if c["scenario"] == "check_then_insert"]
    assert bool(got) == candidate
    if candidate:
        assert got[0]["key_columns"] == ["userId"] and S.HARM["check_then_insert"] == "correctness"


# ---- the binder ----------------------------------------------------------------------------------------------------------

def test_placeholders_are_named_and_analysed():
    sql, names = bind.named(POLL)
    assert names == ["p1", "p2"] and ":p1" in sql
    a = bind.analyze(sql, "postgres")
    assert a["main"] == "runs" and a["params"]["p2"] == {"limit": True}
    assert a["params"]["p1"]["table"] == "schedules" and a["params"]["p1"]["column"] == "webhook_id"
    assert a["anti"][0]["table"] == "deliveries"
    m = bind.analyze(bind.named(MARK)[0], "postgres")
    assert m["kind"] == "insert" and m["on_conflict"] and m["params"]["p2"]["column"] == "id"
    assert bind.named("SELECT 'a?b' FROM t WHERE x = ? AND y = ?")[1] == ["p1", "p2"], "a ? inside a literal is not a placeholder"
    assert S.add_skip_locked("SELECT id FROM j ORDER BY id LIMIT 1 FOR UPDATE") .endswith("FOR UPDATE SKIP LOCKED")


# ---- the schedule runner on SQLite: each scenario SQLite can run --------------------------------------------------------

def sqlite_db(st):
    return SqliteDb(**(st or {"journal_mode": "wal", "busy_timeout_ms": 5000}))


FAST = {"runs": 2, "workers": [1], "timeout_s": 60}


def test_a_call_in_a_transaction_is_judged_on_the_lock_it_holds_not_on_the_machines_throughput():
    """On a busy machine the throughput gain can fall inside the spread, so the verdict would flip between runs. The hold is
    the mechanism (the call inside the transaction, then outside it), measured; the wait says someone paid for it."""
    from codecop.kinds.transaction.schedule import RunResult
    scn = S.build("call_in_transaction", {"engine": "sqlite", "sessions": 4, "operations": 5, "think_ms": 10, "begin_mode": "IMMEDIATE"})
    assert scn.verdict == "lock_hold_ms"

    def run(tput, hold, wait):
        return RunResult(elapsed_s=20 / tput, ops=20, errors={}, counters={"rows": 2}, state="same", held=None,
                         lock_hold_ms=[hold] * 20, lock_wait_ms=[wait] * 20)

    def judged(before, after):
        res = {"before": [run(*x) for x in before], "after": [run(*x) for x in after]}
        m = {"runs": {v: [M.metrics(scn, r, 4) for r in rs] for v, rs in res.items()}, "results": res, "cfg": M.DEFAULTS}
        return M.judge(scn, m)

    # a busy machine: throughput the same within the spread, the lock held across the call before the fix only
    v = judged([(60, 13.0, 25.0), (14, 38.0, 120.0)], [(240, 0.04, 0.1), (13, 2.0, 3.0)])
    assert (v["state"], v["reason"], v["held"]) == ("fixed", "verified", True), v
    # nobody waited for the lock: holding it longer cost nothing
    assert judged([(90, 11.0, 0.2)] * 2, [(95, 0.04, 0.1)] * 2)["reason"] == "transaction.not_reproduced"
    # the fix measured slower beyond the spread is not a win, whatever it holds
    assert judged([(100, 11.0, 25.0)] * 2, [(40, 0.04, 0.1)] * 2)["state"] == "blocked"


def test_sqlite_deferred_begin_counts_busy_errors():
    scn = S.build("sqlite_deferred_begin", {"operations": 60})
    m = M.measure(scn, sqlite_db, {**FAST, "runs": 1})
    b, a = m["runs"]["before"][0], m["runs"]["after"][0]
    assert b["busy_errors"] > 0 and a["busy_errors"] == 0


def test_no_collision_is_nothing_to_gain():
    scn = S.build("read_modify_write", {"engine": "sqlite", "sessions": 1, "operations": 30})
    v = M.judge(scn, M.measure(scn, sqlite_db, {**FAST, "workers": []}))
    assert (v["state"], v["reason"]) == ("nothing_to_gain", "transaction.not_reproduced")


# ---- the contract --------------------------------------------------------------------------------------------------------


# ---- the scan, end to end, on a SQLite repository (in-process: no container) ---------------------------------------------

STORE = '''import sqlite3

db = sqlite3.connect("app.db", isolation_level=None)


def pending():
    return db.execute("SELECT id, body FROM outbox WHERE sent_at IS NULL ORDER BY id LIMIT 20").fetchall()


def mark(item_id):
    db.execute("UPDATE outbox SET sent_at = 'now' WHERE id = ?", (item_id,))


def add_hit(pk):
    v = db.execute("SELECT hits FROM counters WHERE id = ?", (pk,)).fetchone()[0]
    db.execute("UPDATE counters SET hits = ? WHERE id = ?", (v + 1, pk))
'''
SCHEMA = '''CREATE TABLE outbox (id INTEGER PRIMARY KEY, body TEXT NOT NULL DEFAULT '', sent_at TEXT);
CREATE TABLE counters (id INTEGER PRIMARY KEY, hits INTEGER NOT NULL DEFAULT 0);
'''


def test_scan_only_transaction_on_a_sqlite_store(tmp_path):
    import json
    from typer.testing import CliRunner
    from codecop import cli
    root = tmp_path / "r"
    (root / "app").mkdir(parents=True)
    (root / "app" / "store.py").write_text(STORE)
    (root / "schema.sql").write_text(SCHEMA)
    (root / "codecop.toml").write_text('[kinds.transaction]\nruns = 2\nworkers = [1]\nitems = 30\nthink_ms = 5\n[review]\nenabled = false\n')
    out = tmp_path / "out"
    got = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "transaction", "--no-agent"],
                             env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    data = json.loads((out / "findings.json").read_text())
    by = {f["scenario"]: f for f in data["findings"] if f.get("kind") == "transaction"}
    poll = by["poll_then_mark"]
    assert poll["finding"].startswith("T-") and poll["harm"] == "correctness" and poll["statements"] == "extracted", poll
    assert poll["outcome"]["state"] == "fixed" and poll["proof"]["measures"][0]["name"] == "duplicates"
    assert poll["proof"]["sameness"]["check"] == "same_final_state" and poll["proof"]["sameness"]["held"] is True
    assert poll["workers"]["points"][0] == {"n": 1, "before": 0, "after": 0} and poll["lanes"]["before"]["sessions"]
    rmw = by["read_modify_write"]
    # lost updates go to 0; on SQLite throughput follows its busy handler's sleeps and the machine's load, so it is
    # neither a speed claim nor a trade-off: the verdict is the count's
    lost = rmw["proof"]["measures"][0]
    assert lost["name"] == "lost_updates" and lost["before"] > 0 and lost["after"] == 0, rmw["outcome"]
    assert (rmw["outcome"]["state"], rmw["outcome"]["reason"]) == ("fixed", "verified")
    assert data["kinds"]["transaction"]["harm"]["correctness"] >= 2
    text = kinds.get("transaction").handoff(poll)
    assert "Invariant:" in text and "Assumption:" in text


def test_schedules_stop_at_the_kinds_time_bound(tmp_path):
    # `max_seconds`: a schedule not started by then is not judged and says so; nothing runs past the bound
    import json
    from typer.testing import CliRunner
    from codecop import cli
    root = tmp_path / "r"
    (root / "app").mkdir(parents=True)
    (root / "app" / "store.py").write_text(STORE)
    (root / "schema.sql").write_text(SCHEMA)
    (root / "codecop.toml").write_text('[kinds.transaction]\nruns = 2\nworkers = [1]\nitems = 30\nthink_ms = 5\nmax_seconds = 0.000001\n')
    out = tmp_path / "out"
    got = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "transaction", "--no-agent"],
                             env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    data = json.loads((out / "findings.json").read_text())
    tx = [f for f in data["findings"] if f.get("kind") == "transaction" and f["outcome"]["reason"] != "not_asked"]
    assert tx and all((f["outcome"]["state"], f["outcome"]["reason"]) == ("not_judged", "transaction.not_run") for f in tx), \
        [f["outcome"] for f in tx]
    assert all(f["outcome"]["evidence"].get("time_bound") == "reached" for f in tx)


@pytest.mark.parametrize("own_error", [False, True])
def test_a_broken_schedule_stops_after_its_first_failing_run(own_error):
    # every operation failing on an error no contention explains: no more runs (the caller says it could not replay).
    # CodeCop's own error (a placeholder left unbound) stops the session and is counted, never read as no collision
    from codecop.kinds.transaction.schedule import Program
    calls = []

    def step(s, i, k):
        calls.append(k)
        if own_error:
            raise KeyError("placeholder 'codecop_v4' has no matching keyword argument")
        s.q("SELECT * FROM no_such_table")
        return True
    prog = Program(setup=["CREATE TABLE t (id INTEGER PRIMARY KEY)"], step=step, check=lambda c, s: ({}, 0, None))
    scn = S.Scenario("read_modify_write", "sqlite", {"before": prog, "after": prog}, invariant="", statements="extracted",
                     sessions=2, operations=3, think_ms=0.0, hot_rows=1, of=6, fix={}, tradeoff="", compared="")
    m = M.measure(scn, lambda st: SqliteDb(**(st or {"journal_mode": "wal", "busy_timeout_ms": 5000})), {"runs": 3, "workers": [1]})
    assert len(m["results"]["before"]) == 1 and m["results"]["after"] == [] and m["workers"] == []
    assert bool(m["results"]["before"][0].errors.get("internal")) == own_error
