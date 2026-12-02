"""`codecop db pull --watch-locks`: the lock evidence statements are single reads of counts (no text, user or host), the
sampled watch aggregates client-side, --dry-run prints the plan. No container: a fake reader answers."""

import json

from typer.testing import CliRunner

from codecop import realdb
from codecop.dbcli import db_app
from codecop.realdb import Refused, check_statement, locks


def all_statements():
    return list(locks.PG_STATEMENTS.values()) + list(locks.CH_STATEMENTS.values())


class FakePg:
    """Answers the lock statements by id; sessions wait on a lock in samples 2 and 3 only."""

    def __init__(self, version_num=170000, refuse=()):
        self.version_num, self.refuse = version_num, set(refuse)
        self.sent: list[str] = []
        self.settings = realdb.pull_settings(None)
        self.counters = 0

    def run_statement(self, stmt, params):
        check_statement(stmt)
        self.sent.append(stmt.id)
        if stmt.id in self.refuse:
            raise Refused("42703 column does not exist")
        if stmt.id.startswith("pg.locks.counters"):
            self.counters += 1
            return [{"deadlocks": 3 if self.counters == 1 else 5, "conflicts": 0, "xact_commit": 100 * self.counters, "xact_rollback": 1,
                     "temp_files": 0, "stats_reset": "2026-11-01"}]
        if stmt.id.startswith("pg.locks.activity"):
            n = sum(1 for x in self.sent if x.startswith("pg.locks.activity"))
            rows = [{"wait_event_type": "Client", "wait_event": "ClientRead", "state": "idle", "backend_type": "client backend",
                     "query_id": "7", "sessions": 4, "oldest_tx_s": None, "longest_idle_in_tx_s": None, "oldest_xmin_age": None}]
            if n in (2, 3):
                rows += [{"wait_event_type": "Lock", "wait_event": "transactionid", "state": "active", "backend_type": "client backend",
                          "query_id": "11", "sessions": n - 1, "oldest_tx_s": 4.0, "longest_idle_in_tx_s": None, "oldest_xmin_age": 9},
                         {"wait_event_type": "Client", "wait_event": "ClientRead", "state": "idle in transaction",
                          "backend_type": "client backend", "query_id": "12", "sessions": 1, "oldest_tx_s": 6.5,
                          "longest_idle_in_tx_s": 6.0, "oldest_xmin_age": 9}]
            return rows
        if stmt.id.startswith("pg.locks.blocking"):
            return [{"waiting_queryid": "11", "blocking_queryid": "12", "blocker_state": "idle in transaction", "locktype": "transactionid",
                     "mode": "ShareLock", "relation": None, "waiters": 2, "longest_wait_s": 1.5}]
        if stmt.id == "pg.locks.settings":
            return [{"name": "deadlock_timeout", "setting": "1000", "unit": "ms"}, {"name": "log_lock_waits", "setting": "off", "unit": None}]
        if stmt.id == "pg.locks.fk_without_index":
            return [{"child": "child", "parent": "parent", "constraint_name": "child_parent_fkey", "on_delete": "c", "on_update": "a",
                     "child_rows": 300000, "parent_deletes": 12, "parent_updates": 0}]
        if stmt.id == "pg.locks.dead_rows":
            return [{"table_name": "jobs", "live_rows": 10, "dead_rows": 400, "updates": 900, "hot_updates": 800, "last_autovacuum": None}]
        raise AssertionError(stmt.id)


def watch(reader, samples=5):
    settings = {**realdb.pull_settings(None), "watch_samples": samples, "watch_interval_ms": 10}
    clock = iter(range(1000))
    return locks.watch_postgres(reader, settings, sleep=lambda s: None, clock=lambda: next(clock) * 0.01)


def test_query_ids_are_linked_to_the_pulled_workload_by_number_only():
    doc = {"connections": {"postgres": watch(FakePg())}}
    locks.link_workload(doc, {"connections": {"postgres": {"queries": [{"hash": "11", "text": "UPDATE t SET a = $1"}]}}})
    c = doc["connections"]["postgres"]
    assert {q["queryid"]: q["in_workload"] for q in c["by_query"]} == {"11": True, "12": False}
    assert c["blocking_pairs"][0]["waiting_in_workload"] is True and c["blocking_pairs"][0]["blocking_in_workload"] is False
    assert "UPDATE" not in json.dumps(doc)


def test_the_sampling_plan_follows_the_settings(tmp_path):
    (tmp_path / "codecop.toml").write_text("[db_pull]\nwatch_samples = 10\nwatch_interval_ms = 500\nwatch_days = 2\n")
    env = tmp_path / "local.env"
    env.write_text("DATABASE_URL=postgresql://app:pw@127.0.0.1:5999/app\n")
    got = CliRunner().invoke(db_app, ["pull", str(tmp_path), "--env-file", str(env), "--dry-run", "--watch-locks"], env={"COLUMNS": "250"})
    assert got.exit_code == 0, got.output
    assert "10 samples 0.5 s apart (about 5 s)" in got.output and "At most 25 statements" in got.output
