"""Lock and contention evidence from a real database, read-only, aggregates only (`codecop db pull --watch-locks`).

PostgreSQL: pg_stat_activity and pg_locks are point-in-time views, so one look proves little: a lock wait of 150 ms is
almost never caught. The watch samples them: counters (pg_stat_database) at the start, then `watch_samples` looks
`watch_interval_ms` apart (one grouped activity statement each, and the blocking-pairs statement only in a sample that
saw a session waiting on a lock), counters again at the end. Everything is grouped on the server and aggregated here:
counts per wait event and state, per normalized statement id (query_id, PostgreSQL 14+ with compute_query_id), blocking
pairs by statement id and table. No statement text, user, host, client address or application name is selected.
Once each: the settings that decide how contention shows up, foreign keys without an index that starts with the key
(with the parent's delete and update counts), and the tables where dead rows pile up.

ClickHouse has no row locks; its contention is merges and mutations. Once each: mutations per table, merges running now,
active parts per partition (the "too many parts" limit is per partition), inserts and merges per hour from the part log,
and delayed or refused inserts by normalized_query_hash. Evidence only: there is no ClickHouse contention sandbox.

`db_locks.json` stays on this machine. Table names and numbers only.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from . import Limits, Refused, Statement, with_limits

LOCKS_FILE = "db_locks.json"
# one sample: a few catalog views of the server's memory, grouped; it must stay cheap because it runs every interval
SAMPLE_LIMITS = Limits(seconds=5, rows_to_read=1_000_000, bytes_to_read=200_000_000, result_rows=2_000, memory_bytes=200_000_000, threads=1)
ONCE_LIMITS = Limits(seconds=15, rows_to_read=5_000_000, bytes_to_read=1_000_000_000, result_rows=5_000, memory_bytes=500_000_000, threads=2)
CH_LOG_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000, memory_bytes=1_000_000_000, threads=2)

_ACT_COLS = ("a.wait_event_type, a.wait_event, a.state, a.backend_type")
_ACT_AGG = ("count(*) AS sessions, "
            "count(*) FILTER (WHERE a.xact_start < now() - interval '1 second') AS in_tx_over_1s, "
            "max(extract(epoch FROM now() - a.xact_start))::float8 AS oldest_tx_s, "
            "max(extract(epoch FROM now() - a.state_change)) FILTER (WHERE a.state = 'idle in transaction')::float8 AS longest_idle_in_tx_s, "
            "max(age(a.backend_xmin))::bigint AS oldest_xmin_age ")
_ACT_FROM = "FROM pg_stat_activity a WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() "


def _activity(query_id: bool) -> str:
    qid = "a.query_id::text AS query_id, " if query_id else ""
    return (f"SELECT {_ACT_COLS}, {qid}{_ACT_AGG}{_ACT_FROM}GROUP BY {_ACT_COLS}{', a.query_id' if query_id else ''}")


def _blocking(v14: bool) -> str:
    ids = "w.query_id::text AS waiting_queryid, b.query_id::text AS blocking_queryid, " if v14 else ""
    wait = "max(extract(epoch FROM now() - l.waitstart))::float8 AS longest_wait_s " if v14 else "NULL::float8 AS longest_wait_s "
    group = "w.query_id, b.query_id, " if v14 else ""
    return (f"SELECT {ids}b.state AS blocker_state, l.locktype, l.mode, l.relation::regclass::text AS relation, "
            f"count(DISTINCT w.pid) AS waiters, {wait}"
            "FROM pg_stat_activity w CROSS JOIN LATERAL unnest(pg_blocking_pids(w.pid)) AS bp(pid) "
            "JOIN pg_stat_activity b ON b.pid = bp.pid LEFT JOIN pg_locks l ON l.pid = w.pid AND NOT l.granted "
            "WHERE w.wait_event_type = 'Lock' AND w.datname = current_database() "
            f"GROUP BY {group}b.state, l.locktype, l.mode, l.relation")


def _counters(v14: bool) -> str:
    extra = ("active_time::float8 AS active_time_ms, idle_in_transaction_time::float8 AS idle_in_transaction_time_ms, sessions, "
             "sessions_abandoned, sessions_fatal, sessions_killed, ") if v14 else ""
    return ("SELECT deadlocks, conflicts, xact_commit, xact_rollback, temp_files, " + extra
            + "stats_reset::text AS stats_reset FROM pg_stat_database WHERE datname = current_database()")


PG_STATEMENTS: dict[str, Statement] = {s.id: s for s in [
    Statement("pg.locks.activity", "L", _activity(True),
              "One sample of the sessions of this database, grouped by wait event, state, backend type and normalized statement "
              "id (PostgreSQL 14+): counts, oldest transaction and longest idle-in-transaction age. No text, user or host.", SAMPLE_LIMITS),
    Statement("pg.locks.activity_v13", "L", _activity(False),
              "The same sample on PostgreSQL 13 (no statement id).", SAMPLE_LIMITS),
    Statement("pg.locks.blocking", "L", _blocking(True),
              "Who waits on whom in one sample: waiting and blocking statement ids, the holder's state, lock type, mode and "
              "table, counts and the longest wait (PostgreSQL 14+). Sent only in a sample that saw a session waiting on a lock.",
              SAMPLE_LIMITS),
    Statement("pg.locks.blocking_v13", "L", _blocking(False),
              "The same on PostgreSQL 13 (no statement ids, no wait start).", SAMPLE_LIMITS),
    Statement("pg.locks.counters", "L", _counters(True),
              "Deadlocks, conflicts, commits, rollbacks, session and idle-in-transaction time of this database (PostgreSQL 14+): "
              "read at the start and the end of the watch, the difference is kept.", SAMPLE_LIMITS),
    Statement("pg.locks.counters_v13", "L", _counters(False),
              "The same on PostgreSQL 13 (no session or idle-in-transaction time).", SAMPLE_LIMITS),
    Statement("pg.locks.settings", "L",
              "SELECT name, setting, unit FROM pg_settings WHERE name IN ('deadlock_timeout', 'lock_timeout', "
              "'idle_in_transaction_session_timeout', 'statement_timeout', 'log_lock_waits', 'max_connections', "
              "'default_transaction_isolation', 'compute_query_id', 'track_activities') ORDER BY name",
              "The settings that decide how contention shows up (timeouts, isolation, whether statement ids are computed).", ONCE_LIMITS),
    Statement("pg.locks.fk_without_index", "L",
              "SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent, c.conname::text AS constraint_name, "
              "c.confdeltype::text AS on_delete, c.confupdtype::text AS on_update, s.n_live_tup AS child_rows, "
              "p.n_tup_del AS parent_deletes, p.n_tup_upd AS parent_updates "
              "FROM pg_constraint c JOIN pg_stat_user_tables s ON s.relid = c.conrelid JOIN pg_stat_user_tables p ON p.relid = c.confrelid "
              "WHERE c.contype = 'f' AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indpred IS NULL "
              "AND i.indisvalid AND (string_to_array(i.indkey::text, ' ')::int2[])[1:cardinality(c.conkey)] @> c.conkey) "
              "ORDER BY p.n_tup_del DESC, s.n_live_tup DESC LIMIT 2000",
              "Foreign keys with no index that starts with the key, with the child's rows and the parent's deletes and updates: "
              "a parent delete or key update then scans the child under a lock.", ONCE_LIMITS),
    Statement("pg.locks.dead_rows", "L",
              "SELECT relid::regclass::text AS table_name, n_live_tup AS live_rows, n_dead_tup AS dead_rows, n_tup_upd AS updates, "
              "n_tup_hot_upd AS hot_updates, last_autovacuum::text AS last_autovacuum FROM pg_stat_user_tables "
              "ORDER BY n_dead_tup DESC LIMIT 20",
              "The 20 tables with the most dead rows (vacuum held back by long transactions).", ONCE_LIMITS),
]}

CH_STATEMENTS: dict[str, Statement] = {s.id: s for s in [
    Statement("ch.locks.mutations", "L",
              "SELECT database, table, count() AS mutations, countIf(NOT is_done) AS running, max(parts_to_do) AS parts_to_do, "
              "toString(min(create_time)) AS oldest, countIf(latest_fail_reason != '') AS failed FROM system.mutations "
              "WHERE create_time > now() - toIntervalDay({days:UInt32}) AND database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') "
              "GROUP BY database, table ORDER BY running DESC, mutations DESC LIMIT 2000",
              "Mutations (ALTER UPDATE/DELETE) per table over the last days: how many, still running, failed (counts, no text).",
              ONCE_LIMITS, optional=True),
    Statement("ch.locks.merges", "L",
              "SELECT database, table, count() AS merges, max(elapsed) AS longest_s, sum(total_size_bytes_compressed) AS bytes, "
              "countIf(is_mutation) AS mutation_merges FROM system.merges GROUP BY database, table ORDER BY merges DESC LIMIT 2000",
              "Merges running at this moment per table (point in time).", ONCE_LIMITS, optional=True),
    Statement("ch.locks.parts", "L",
              "SELECT database, table, partition_id, count() AS active_parts, sum(rows) AS rows FROM system.parts WHERE active "
              "AND database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') "
              "GROUP BY database, table, partition_id ORDER BY active_parts DESC LIMIT 50",
              "The 50 partitions with the most active parts (the too-many-parts limit is per partition).", ONCE_LIMITS),
    Statement("ch.locks.part_log", "L",
              "SELECT database, table, toString(toStartOfHour(event_time)) AS hour, countIf(event_type = 'NewPart') AS new_parts, "
              "quantileIf(0.5)(rows, event_type = 'NewPart') AS median_rows_per_insert, countIf(event_type = 'MergeParts') AS merges, "
              "sumIf(duration_ms, event_type = 'MergeParts') AS merge_ms, countIf(event_type = 'MutatePart') AS mutated_parts "
              "FROM system.part_log WHERE event_date >= today() - {days:UInt32} AND database NOT IN ('system') "
              "GROUP BY database, table, hour ORDER BY database, table, hour LIMIT 5000",
              "Inserts (new parts, median rows per insert) and merge work per table and hour (system.part_log, when enabled).",
              CH_LOG_LIMITS, optional=True),
    Statement("ch.locks.delayed_inserts", "L",
              "SELECT toString(normalized_query_hash) AS hash, count() AS calls, sum(query_duration_ms) AS ms, "
              "sum(ProfileEvents['DelayedInserts']) AS delayed_inserts, sum(ProfileEvents['DelayedInsertsMilliseconds']) AS delayed_ms, "
              "sum(ProfileEvents['RejectedInserts']) AS rejected_inserts, countIf(exception_code = 252) AS too_many_parts "
              "FROM system.query_log WHERE event_date >= today() - {days:UInt32} AND type IN ('QueryFinish', 'ExceptionWhileProcessing') "
              "AND query_kind = 'Insert' GROUP BY normalized_query_hash HAVING delayed_inserts > 0 OR too_many_parts > 0 OR rejected_inserts > 0 "
              "ORDER BY delayed_ms DESC LIMIT 50",
              "Inserts the server slowed down or refused for too many parts, by normalized statement hash (no text).",
              CH_LOG_LIMITS, optional=True),
]}

SAMPLE_IDS = ("pg.locks.activity", "pg.locks.blocking")


def pg_form(version_num: int) -> str:
    """'' on PostgreSQL 14+, '_v13' before (no query_id, waitstart or session counters)."""
    return "" if not version_num or version_num >= 140000 else "_v13"


def planned(engine: str, settings: dict | None = None) -> list[Statement]:
    """What --watch-locks may send, with the limits the settings give each (the newest forms; older servers get the _v13 ones)."""
    lim = (settings or {}).get("limits")
    if engine == "clickhouse":
        return [with_limits(s, lim) for s in CH_STATEMENTS.values()]
    return [with_limits(s, lim) for k, s in PG_STATEMENTS.items() if not k.endswith("_v13")]


def plan_text(settings: dict) -> str:
    n, every = int(settings["watch_samples"]), int(settings["watch_interval_ms"])
    return (f"--watch-locks: pg.locks.counters at the start and the end; {n:,} samples {every / 1000:g} s apart (about {n * every / 1000:g} s): "
            f"each sends pg.locks.activity, and pg.locks.blocking only when that sample saw a session waiting on a lock; then "
            f"pg.locks.settings, pg.locks.fk_without_index and pg.locks.dead_rows once. At most {2 * n + 5:,} statements, at least "
            f"{n + 5:,}. pg_stat_activity is point-in-time: a wait shorter than the interval is seen only by chance, and nothing "
            "outside the window is seen (db_pull.watch_samples, db_pull.watch_interval_ms). Counts only; no text, user, host "
            "or application name is read.")


def _f(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _run(reader, sid: str, form: str, **params) -> list[dict] | None:
    """Run the form of a statement for this server; on a refusal of the newer form, the older one once; None if refused."""
    lim = (getattr(reader, "settings", None) or {}).get("limits")
    first = sid + form if sid + form in PG_STATEMENTS else sid          # a statement with one form for every version
    ids = [first] + ([sid + "_v13"] if first == sid and sid + "_v13" in PG_STATEMENTS else [])
    for i, k in enumerate(ids):
        try:
            return reader.run_statement(with_limits(PG_STATEMENTS[k], lim), params)
        except Refused:
            if i == len(ids) - 1:
                return None
    return None


class Watch:
    """Aggregates samples client-side. `add_activity(rows)`, `add_blocking(rows)` per sample, then `result()`."""

    def __init__(self):
        self.samples = 0
        self.events: dict[tuple, dict] = {}
        self.queries: dict[str, dict] = {}
        self.pairs: dict[tuple, dict] = {}
        self.lock_wait_samples = 0
        self.idle_in_tx_samples = 0
        self.longest_idle = 0.0
        self.oldest_tx = 0.0
        self.oldest_xmin_age = 0
        self.failed = 0

    def add_activity(self, rows: list[dict]) -> bool:
        """One sample's grouped rows. Returns whether a session waited on a lock in it."""
        self.samples += 1
        seen: dict[tuple, int] = {}
        waiting = idle_tx = False
        for r in rows:
            key = (r.get("wait_event_type") or "", r.get("wait_event") or "", r.get("state") or "", r.get("backend_type") or "")
            n = int(r.get("sessions") or 0)
            seen[key] = seen.get(key, 0) + n
            if key[0] == "Lock" and n:
                waiting = True
            if key[2] == "idle in transaction" and n:
                idle_tx = True
            self.longest_idle = max(self.longest_idle, _f(r.get("longest_idle_in_tx_s")) or 0.0)
            self.oldest_tx = max(self.oldest_tx, _f(r.get("oldest_tx_s")) or 0.0)
            self.oldest_xmin_age = max(self.oldest_xmin_age, int(r.get("oldest_xmin_age") or 0))
            qid = r.get("query_id")
            if qid not in (None, "", "0") and (key[0] == "Lock" or key[2] in ("active", "idle in transaction")):
                q = self.queries.setdefault(str(qid), {"queryid": str(qid), "lock_wait_samples": 0, "idle_in_tx_samples": 0,
                                                       "active_samples": 0, "max_sessions": 0})
                q["lock_wait_samples" if key[0] == "Lock" else "idle_in_tx_samples" if key[2] == "idle in transaction" else "active_samples"] += 1
                q["max_sessions"] = max(q["max_sessions"], n)
        for key, n in seen.items():
            e = self.events.setdefault(key, {"wait_event_type": key[0], "wait_event": key[1], "state": key[2], "backend_type": key[3],
                                             "samples_seen": 0, "max_sessions": 0, "sum_sessions": 0})
            e["samples_seen"] += 1
            e["max_sessions"] = max(e["max_sessions"], n)
            e["sum_sessions"] += n
        self.lock_wait_samples += waiting
        self.idle_in_tx_samples += idle_tx
        return waiting

    def add_blocking(self, rows: list[dict]) -> None:
        seen = set()
        for r in rows:
            key = (str(r.get("waiting_queryid") or ""), str(r.get("blocking_queryid") or ""), r.get("blocker_state") or "",
                   r.get("locktype") or "", r.get("mode") or "", r.get("relation") or "")
            p = self.pairs.setdefault(key, {"waiting_queryid": key[0] or None, "blocking_queryid": key[1] or None, "blocker_state": key[2],
                                            "locktype": key[3], "mode": key[4], "relation": key[5] or None, "samples": 0,
                                            "max_waiters": 0, "longest_wait_s": None})
            if key not in seen:
                p["samples"] += 1
                seen.add(key)
            p["max_waiters"] = max(p["max_waiters"], int(r.get("waiters") or 0))
            w = _f(r.get("longest_wait_s"))
            if w is not None:
                p["longest_wait_s"] = round(max(p["longest_wait_s"] or 0.0, w), 3)

    def result(self) -> dict:
        n = max(self.samples, 1)
        events = sorted(({**{k: v for k, v in e.items() if k != "sum_sessions"}, "avg_sessions": round(e["sum_sessions"] / n, 3)}
                         for e in self.events.values()), key=lambda e: (-e["samples_seen"], -e["max_sessions"]))
        return {"samples": self.samples, "failed_samples": self.failed, "lock_wait_samples": self.lock_wait_samples,
                "idle_in_tx_samples": self.idle_in_tx_samples, "longest_idle_in_tx_s": round(self.longest_idle, 3),
                "oldest_tx_s": round(self.oldest_tx, 3), "oldest_xmin_age": self.oldest_xmin_age, "by_wait_event": events,
                "by_query": sorted(self.queries.values(), key=lambda q: (-q["lock_wait_samples"], -q["idle_in_tx_samples"]))[:200],
                "blocking_pairs": sorted(self.pairs.values(), key=lambda p: (-p["samples"], -p["max_waiters"]))[:200]}


COUNTER_KEYS = ("deadlocks", "conflicts", "xact_commit", "xact_rollback", "temp_files", "active_time_ms", "idle_in_transaction_time_ms",
                "sessions", "sessions_abandoned", "sessions_fatal", "sessions_killed")


def counters_delta(start: dict | None, end: dict | None) -> dict:
    if not start or not end:
        return {}
    out = {}
    for k in COUNTER_KEYS:
        a, b = _f(start.get(k)), _f(end.get(k))
        if a is not None and b is not None:
            d = b - a
            out[k] = round(d, 1) if k.endswith("_ms") else int(d)
    if start.get("stats_reset") != end.get("stats_reset"):
        out["stats_reset_during_watch"] = True
    return out


def watch_postgres(reader, settings: dict, *, sleep=time.sleep, clock=time.monotonic, log=None) -> dict:
    """The sampled watch on one PostgreSQL connection (reader: realdb.postgres.PostgresReader after check())."""
    form = pg_form(getattr(reader, "version_num", 0))
    n, every = int(settings["watch_samples"]), int(settings["watch_interval_ms"]) / 1000.0
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    start = (_run(reader, "pg.locks.counters", form) or [None])[0]
    w = Watch()
    t0 = clock()
    for i in range(n):
        due = t0 + i * every
        wait = due - clock()
        if wait > 0:
            sleep(wait)
        rows = _run(reader, "pg.locks.activity", form)
        if rows is None:
            w.failed += 1
            continue
        if w.add_activity(rows):
            pairs = _run(reader, "pg.locks.blocking", form)
            if pairs:
                w.add_blocking(pairs)
        if log and n >= 10 and (i + 1) % max(1, n // 4) == 0:
            log(f"{i + 1} of {n} samples")
    window = clock() - t0
    end = (_run(reader, "pg.locks.counters", form) or [None])[0]
    settings_rows = _run(reader, "pg.locks.settings", form) or []
    fks = _run(reader, "pg.locks.fk_without_index", form)
    dead = _run(reader, "pg.locks.dead_rows", form)
    return {"engine": "postgres", "started_at": started_at, "interval_s": every, "window_s": round(window, 1),
            "form": "14+" if not form else "13", **w.result(),
            "counters_delta": counters_delta(start, end),
            "settings": {r["name"]: (f"{r['setting']}{r.get('unit') or ''}" if r.get("unit") not in (None, "") else r["setting"])
                         for r in settings_rows},
            "fk_without_index": [{"child": r["child"], "parent": r["parent"], "constraint": r["constraint_name"],
                                  "on_delete": r["on_delete"], "on_update": r["on_update"], "child_rows": int(r["child_rows"] or 0),
                                  "parent_deletes": int(r["parent_deletes"] or 0), "parent_updates": int(r["parent_updates"] or 0)}
                                 for r in fks or []],
            "dead_rows": [{"table": r["table_name"], "live_rows": int(r["live_rows"] or 0), "dead_rows": int(r["dead_rows"] or 0),
                           "updates": int(r["updates"] or 0), "hot_updates": int(r["hot_updates"] or 0)} for r in dead or []],
            "notes": [x for x in (
                "" if fks is not None else "foreign keys without an index: refused",
                "" if settings_rows else "settings: refused",
                "statement ids need PostgreSQL 14 and compute_query_id" if form else "") if x]}


def evidence_clickhouse(reader, settings: dict) -> dict:
    """The ClickHouse statements, once each. A refused optional one (no part_log) is a note."""
    days = int(settings.get("watch_days") or 7)
    out: dict = {"engine": "clickhouse", "notes": []}
    lim = (settings or {}).get("limits")
    for sid, key in (("ch.locks.mutations", "mutations"), ("ch.locks.merges", "merges"), ("ch.locks.parts", "parts"),
                     ("ch.locks.part_log", "part_log"), ("ch.locks.delayed_inserts", "delayed_inserts")):
        stmt = with_limits(CH_STATEMENTS[sid], lim)
        params = {"days": days} if "{days:" in stmt.sql else {}
        try:
            out[key] = reader.run_statement(stmt, params)
        except Refused as e:
            out[key] = None
            out["notes"].append(f"{sid}: the server refused it ({str(e)[:80]})" if not stmt.optional else f"{sid}: not available")
    parts = out.get("parts") or []
    out["max_active_parts_per_partition"] = max((int(p.get("active_parts") or 0) for p in parts), default=0)
    out["days"] = days
    return out


def link_workload(locks: dict, workload: dict | None) -> None:
    """Mark the statement ids the watch saw that the pulled workload also holds (`in_workload`): numbers only."""
    known = {}
    for name, c in ((workload or {}).get("connections") or {}).items():
        known[name] = {str(q.get("hash")) for q in c.get("queries") or [] if q.get("hash") is not None}
    for name, c in (locks.get("connections") or {}).items():
        ids = known.get(name) or set()
        for q in c.get("by_query") or []:
            q["in_workload"] = q["queryid"] in ids
        for p in c.get("blocking_pairs") or []:
            p["waiting_in_workload"] = bool(p.get("waiting_queryid")) and p["waiting_queryid"] in ids
            p["blocking_in_workload"] = bool(p.get("blocking_queryid")) and p["blocking_queryid"] in ids
