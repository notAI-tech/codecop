"""`codecop db pull --watch-locks`: the lock evidence statements are single reads of counts (no text, user or host), the
sampled watch aggregates client-side, --dry-run prints the plan. No container: a fake reader answers."""

import json
import re

from typer.testing import CliRunner

from codecop import realdb
from codecop.dbcli import db_app
from codecop.realdb import Refused, check_statement, locks

TEXT_COLUMNS = re.compile(r"\b(?:query|usename|usesysid|client_addr|client_hostname|client_port|application_name|datname\s+AS)\b(?!_)")


def all_statements():
    return list(locks.PG_STATEMENTS.values()) + list(locks.CH_STATEMENTS.values())


def test_every_statement_is_a_single_read_of_counts():
    assert len(locks.PG_STATEMENTS) == 9 and len(locks.CH_STATEMENTS) == 5
    for s in all_statements():
        check_statement(s)
        select_list = s.sql.split(" FROM ")[0]
        assert not TEXT_COLUMNS.search(select_list), (s.id, select_list)
        assert s.limits.seconds <= 60 and s.limits.result_rows <= 5_000, s.id
    # the per-sample statements must stay cheap: they run every interval
    for sid in ("pg.locks.activity", "pg.locks.blocking", "pg.locks.counters"):
        assert locks.PG_STATEMENTS[sid].limits.seconds <= 5
    assert "pg_advisory" not in " ".join(s.sql for s in all_statements())


def test_settings_have_defaults_and_can_be_changed():
    s = realdb.pull_settings(None)
    assert (s["watch_samples"], s["watch_interval_ms"], s["watch_days"]) == (60, 2000, 7)
    s = realdb.pull_settings({"db_pull": {"watch_samples": 5, "watch_interval_ms": 100}})
    assert (s["watch_samples"], s["watch_interval_ms"]) == (5, 100)
    assert "60 samples 2 s apart" in locks.plan_text(realdb.pull_settings(None))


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


def test_the_watch_aggregates_samples_and_asks_who_blocks_only_when_someone_waits():
    r = FakePg()
    got = watch(r)
    assert r.sent.count("pg.locks.activity") == 5 and r.sent.count("pg.locks.blocking") == 2      # samples 2 and 3 saw a wait
    assert r.sent.count("pg.locks.counters") == 2
    assert got["samples"] == 5 and got["lock_wait_samples"] == 2 and got["idle_in_tx_samples"] == 2
    assert got["longest_idle_in_tx_s"] == 6.0 and got["oldest_tx_s"] == 6.5 and got["form"] == "14+"
    lock = next(e for e in got["by_wait_event"] if e["wait_event_type"] == "Lock")
    assert lock["samples_seen"] == 2 and lock["max_sessions"] == 2 and lock["avg_sessions"] == 0.6
    pair = got["blocking_pairs"][0]
    assert (pair["waiting_queryid"], pair["blocking_queryid"], pair["samples"], pair["max_waiters"], pair["longest_wait_s"]) == ("11", "12", 2, 2, 1.5)
    assert got["counters_delta"]["deadlocks"] == 2 and got["counters_delta"]["xact_commit"] == 100
    assert got["settings"] == {"deadlock_timeout": "1000ms", "log_lock_waits": "off"}
    assert got["fk_without_index"][0]["parent_deletes"] == 12 and got["dead_rows"][0]["dead_rows"] == 400
    q = {x["queryid"]: x for x in got["by_query"]}
    assert q["11"]["lock_wait_samples"] == 2 and q["12"]["idle_in_tx_samples"] == 2 and "7" not in q      # idle sessions are not listed
    text = json.dumps(got)
    assert "UPDATE" not in text and "user" not in text


def test_postgres_13_gets_the_older_forms_and_a_refused_newer_form_falls_back():
    r = FakePg(version_num=130012)
    got = watch(r, samples=3)
    assert got["form"] == "13" and "pg.locks.activity" not in r.sent and "pg.locks.activity_v13" in r.sent
    assert "pg.locks.settings" in r.sent and any("PostgreSQL 14" in n for n in got["notes"])
    r = FakePg(refuse={"pg.locks.counters", "pg.locks.fk_without_index"})
    got = watch(r, samples=2)
    assert "pg.locks.counters_v13" in r.sent and got["counters_delta"]["deadlocks"] == 2
    assert got["fk_without_index"] == [] and any("foreign keys" in n for n in got["notes"])


def test_query_ids_are_linked_to_the_pulled_workload_by_number_only():
    doc = {"connections": {"postgres": watch(FakePg())}}
    locks.link_workload(doc, {"connections": {"postgres": {"queries": [{"hash": "11", "text": "UPDATE t SET a = $1"}]}}})
    c = doc["connections"]["postgres"]
    assert {q["queryid"]: q["in_workload"] for q in c["by_query"]} == {"11": True, "12": False}
    assert c["blocking_pairs"][0]["waiting_in_workload"] is True and c["blocking_pairs"][0]["blocking_in_workload"] is False
    assert "UPDATE" not in json.dumps(doc)


class FakeCh:
    def __init__(self):
        self.sent = []
        self.settings = realdb.pull_settings(None)

    def run_statement(self, stmt, params):
        check_statement(stmt)
        self.sent.append((stmt.id, params))
        if stmt.id == "ch.locks.part_log":
            raise Refused("UNKNOWN_TABLE")
        if stmt.id == "ch.locks.parts":
            return [{"database": "d", "table": "t", "partition_id": "202611", "active_parts": 290, "rows": 10}]
        return []


def test_clickhouse_statements_run_once_and_a_missing_part_log_is_a_note():
    r = FakeCh()
    got = locks.evidence_clickhouse(r, realdb.pull_settings(None))
    assert [s for s, _ in r.sent] == ["ch.locks.mutations", "ch.locks.merges", "ch.locks.parts", "ch.locks.part_log", "ch.locks.delayed_inserts"]
    assert dict(r.sent)["ch.locks.mutations"] == {"days": 7} and dict(r.sent)["ch.locks.merges"] == {}
    assert got["part_log"] is None and got["notes"] == ["ch.locks.part_log: not available"]
    assert got["max_active_parts_per_partition"] == 290


def test_dry_run_prints_the_lock_statements_and_the_sampling_plan(tmp_path):
    env = tmp_path / "local.env"
    env.write_text("DATABASE_URL=postgresql://app:pw@127.0.0.1:5999/app\nCLICKHOUSE_HOST=127.0.0.1\nCLICKHOUSE_PORT=8123\n")
    got = CliRunner().invoke(db_app, ["pull", str(tmp_path), "--env-file", str(env), "--dry-run", "--watch-locks"], env={"COLUMNS": "250"})
    assert got.exit_code == 0, got.output
    out = got.output
    for sid in ("pg.locks.activity", "pg.locks.blocking", "pg.locks.counters", "pg.locks.settings", "pg.locks.fk_without_index",
                "pg.locks.dead_rows", "ch.locks.mutations", "ch.locks.merges", "ch.locks.parts", "ch.locks.part_log", "ch.locks.delayed_inserts"):
        assert sid in out, sid
    assert "pg.locks.activity_v13" not in out and "_v13` forms" in out
    assert "60 samples 2 s apart (about 120 s)" in out and "At most 125 statements, at least 65" in out
    assert "point-in-time" in out and "over the last 7 days" in out
    assert "pw" not in out.replace("pw)", "")
    # without the flag nothing of it is printed
    plain = CliRunner().invoke(db_app, ["pull", str(tmp_path), "--env-file", str(env), "--dry-run"], env={"COLUMNS": "250"})
    assert "pg.locks." not in plain.output and "ch.locks." not in plain.output


def test_the_sampling_plan_follows_the_settings(tmp_path):
    (tmp_path / "codecop.toml").write_text("[db_pull]\nwatch_samples = 10\nwatch_interval_ms = 500\nwatch_days = 2\n")
    env = tmp_path / "local.env"
    env.write_text("DATABASE_URL=postgresql://app:pw@127.0.0.1:5999/app\n")
    got = CliRunner().invoke(db_app, ["pull", str(tmp_path), "--env-file", str(env), "--dry-run", "--watch-locks"], env={"COLUMNS": "250"})
    assert got.exit_code == 0, got.output
    assert "10 samples 0.5 s apart (about 5 s)" in got.output and "At most 25 statements" in got.output
