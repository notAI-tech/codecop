"""The concurrency schedule: N sessions of CodeCop's own, each running the same short program (the extracted statements in
the transaction's order, a think time standing in for the external call), against a sandbox database built from the
repository's schema with generated rows. No repository code runs here.

Two databases: PostgreSQL in a throwaway container (`PgDb`, pg8000 sessions over a port published on 127.0.0.1) and
SQLite in-process (`SqliteDb`, one connection per thread on a temporary file). A run records, per session, what each
statement did (lanes: run, wait, call, error, dup), errors by class (deadlock, busy, serialization, lock timeout,
unique), the scenario's own counters (duplicates, lost updates), and on PostgreSQL a sampler that reads
pg_stat_activity inside the sandbox (sessions waiting on a lock, idle in a transaction). Verdicts rest on counts and
throughput ratios; tail latencies and lock-wait shares are shown, never judged (they move several times over from run to run).
"""

from __future__ import annotations

import os
import random
import shutil
import sqlite3
import statistics
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# lanes kept for the console drawing: the first sessions, a bounded number of segments each
LANE_SESSIONS = 6
LANE_SEGMENTS = 80
# a statement that took this much longer than its program's quickest run of the same statement waited (SQLite has no
# wait sampler; its busy handler sleeps inside the statement)
WAIT_FLOOR_MS = 2.0
# a session stops after this many operations in a row failed with an error contention does not explain
STUCK_AFTER = 25


class DbError(Exception):
    """A statement failed in the sandbox; `cls` is its class (deadlock, busy, serialization, lock_timeout, unique, fk, other)."""

    def __init__(self, cls: str, message: str):
        super().__init__(message)
        self.cls = cls


# --- databases -----------------------------------------------------------------------------------------------------------

class SqliteDb:
    """In-process SQLite on a temporary file. `journal_mode` and `busy_timeout_ms` are the settings under test."""

    engine = "sqlite"

    def __init__(self, journal_mode: str = "delete", busy_timeout_ms: int = 0, synchronous: str = "normal"):
        self.journal_mode, self.busy_timeout_ms, self.synchronous = journal_mode, int(busy_timeout_ms), synchronous
        self.dir = tempfile.mkdtemp(prefix="codecop-tx-")
        self.path = os.path.join(self.dir, "t.db")
        self.version = sqlite3.sqlite_version

    def settings(self) -> dict:
        return {"journal_mode": self.journal_mode, "busy_timeout_ms": self.busy_timeout_ms, "synchronous": self.synchronous}

    def reset(self, setup: list[str]) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass
        c = sqlite3.connect(self.path, isolation_level=None)
        c.execute(f"PRAGMA journal_mode={self.journal_mode}")
        for stmt in setup:
            c.execute(stmt)
        c.close()

    def connect(self) -> "SqliteConn":
        return SqliteConn(self)

    def close(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class SqliteConn:
    def __init__(self, db: SqliteDb):
        self.c = sqlite3.connect(db.path, timeout=db.busy_timeout_ms / 1000.0, isolation_level=None, check_same_thread=False)
        self.rowcount = 0
        for pragma in (f"PRAGMA busy_timeout={db.busy_timeout_ms}", f"PRAGMA synchronous={db.synchronous}"):
            for _ in range(100):
                try:
                    self.c.execute(pragma)
                    break
                except sqlite3.OperationalError:
                    time.sleep(0.005)

    def run(self, sql: str, params: dict | None = None) -> list[tuple]:
        try:
            cur = self.c.execute(sql, params or {})
            rows = cur.fetchall()
            self.rowcount = cur.rowcount
            return rows
        except sqlite3.IntegrityError as e:
            raise DbError("unique" if "UNIQUE" in str(e) else "fk" if "FOREIGN" in str(e) else "other", str(e)) from None
        except sqlite3.OperationalError as e:
            text = str(e)
            raise DbError("busy" if "locked" in text or "busy" in text else "other", text) from None

    def begin(self, mode: str = "") -> None:
        self.run(f"BEGIN {mode}".strip())

    def commit(self) -> None:
        self.run("COMMIT")

    def rollback(self) -> None:
        try:
            self.c.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass

    def close(self) -> None:
        self.c.close()


PG_CODES = {"40P01": "deadlock", "40001": "serialization", "55P03": "lock_timeout", "23505": "unique", "23503": "fk",
            "57014": "timeout"}


class PgDb:
    """A database in the sandbox PostgreSQL container, reached with pg8000 on 127.0.0.1:<port>."""

    engine = "postgres"

    def __init__(self, port: int, database: str, version: str = "", server_settings: dict | None = None, host: str = "127.0.0.1"):
        self.host, self.port, self.database, self.version = host, int(port), database, version
        self.server_settings = dict(server_settings or {})

    def settings(self) -> dict:
        return dict(self.server_settings)

    def _raw(self, database: str | None = None):
        import pg8000.native
        return pg8000.native.Connection(user="postgres", host=self.host, port=self.port, database=database or self.database, timeout=60)

    def reset(self, setup: list[str]) -> None:
        c = self._raw()
        try:
            c.run("DROP SCHEMA IF EXISTS public CASCADE")
            c.run("CREATE SCHEMA public")
            for stmt in setup:
                c.run(stmt)
        finally:
            c.close()

    def connect(self) -> "PgConn":
        return PgConn(self)

    def admin(self):
        return self._raw()

    def close(self) -> None:
        return None


class PgConn:
    def __init__(self, db: PgDb):
        self.c = db._raw()
        self.rowcount = 0
        self.pid = self.c.run("SELECT pg_backend_pid()")[0][0]
        self.c.run("SET application_name = 'codecop-tx'")

    def run(self, sql: str, params: dict | None = None) -> list:
        import pg8000.exceptions
        try:
            rows = self.c.run(sql, **(params or {}))
            self.rowcount = self.c.row_count
            return rows or []
        except pg8000.exceptions.DatabaseError as e:
            info = e.args[0] if e.args and isinstance(e.args[0], dict) else {}
            code = info.get("C", "")
            raise DbError(PG_CODES.get(code, "other"), f"{code} {info.get('M', str(e))[:200]}") from None

    def begin(self, mode: str = "") -> None:
        self.run(f"BEGIN {mode}".strip())

    def commit(self) -> None:
        self.run("COMMIT")

    def rollback(self) -> None:
        try:
            self.c.run("ROLLBACK")
        except Exception:       # noqa: BLE001
            pass

    def close(self) -> None:
        try:
            self.c.close()
        except Exception:       # noqa: BLE001
            pass


# --- a session and its recording -----------------------------------------------------------------------------------------

class Session:
    """One of CodeCop's sessions in a run. Statements and calls are recorded as lane segments (ms since the run's start)."""

    def __init__(self, db, idx: int, t0: float, keep: bool, rng: random.Random):
        self.conn = db.connect()
        self.idx, self.t0, self.keep, self.rng = idx, t0, keep, rng
        self.segments: list[list] = []
        self.stmt_ms: list[float] = []
        self.acts: list[Any] = []                  # what this session acted on (a claimed job, a posted run)
        self.waits_ms: list[float] = []            # time to the first row of a claim, when the program says so
        self.pid = getattr(self.conn, "pid", None)
        # lock accounting per committed transaction: `lock_wait_ms`, from BEGIN to the end of its first statement (the
        # wait for the lock a write takes, on SQLite inside BEGIN IMMEDIATE or the busy handler, on PostgreSQL inside the
        # statement); `lock_hold_ms`, from the end of that statement to the end of COMMIT (what the transaction holds the
        # lock across: the rest of its statements and any call inside it). Wall-clock intervals of one session's own
        # program, so a busy machine stretches both sides alike and cannot move a call out of a transaction.
        self.lock_wait_ms: list[float] = []
        self.lock_hold_ms: list[float] = []
        self._tx_begin: float | None = None
        self._tx_locked: float | None = None

    def _seg(self, a: float, b: float, state: str, tag: Any = None) -> None:
        if self.keep and len(self.segments) < LANE_SEGMENTS:
            seg = [round((a - self.t0) * 1000, 2), round((b - self.t0) * 1000, 2), state]
            if tag is not None:
                seg.append(tag)
            self.segments.append(seg)

    def q(self, sql: str, params: dict | None = None) -> list:
        a = time.perf_counter()
        try:
            rows = self.conn.run(sql, params)
        except DbError:
            self._seg(a, time.perf_counter(), "error")
            raise
        b = time.perf_counter()
        self.stmt_ms.append((b - a) * 1000)
        self._seg(a, b, "run")
        if self._tx_begin is not None and self._tx_locked is None:
            self._tx_locked = b
        return rows

    @property
    def rowcount(self) -> int:
        return self.conn.rowcount

    def begin(self, mode: str = "") -> None:
        self._tx_begin, self._tx_locked = time.perf_counter(), None
        self.conn.begin(mode)

    def commit(self) -> None:
        a = time.perf_counter()
        try:
            self.conn.commit()
        except DbError:
            self._seg(a, time.perf_counter(), "error")
            self._tx_begin = self._tx_locked = None
            raise
        b = time.perf_counter()
        if self._tx_begin is not None and self._tx_locked is not None:
            self.lock_wait_ms.append((self._tx_locked - self._tx_begin) * 1000)
            self.lock_hold_ms.append((b - self._tx_locked) * 1000)
        self._tx_begin = self._tx_locked = None

    def rollback(self) -> None:
        self._tx_begin = self._tx_locked = None
        self.conn.rollback()

    def call(self, ms: float, act: Any = None) -> None:
        """The external call's stand-in (a sleep of the think time). `act`: what the call acts on (a run posted)."""
        a = time.perf_counter()
        if ms > 0:
            time.sleep(ms / 1000.0)
        self._seg(a, time.perf_counter(), "call", act)
        if act is not None:
            self.acts.append(act)

    def close(self) -> None:
        self.conn.close()


class Sampler(threading.Thread):
    """PostgreSQL only: every `every_ms`, the sandbox's client sessions waiting on a lock and idle in a transaction
    (by pid). One cheap read of pg_stat_activity inside the sandbox; nothing leaves the machine."""

    def __init__(self, db: PgDb, every_ms: float):
        super().__init__(daemon=True)
        self.db, self.every = db, every_ms / 1000.0
        self.stop_ev = threading.Event()
        self.samples = 0
        self.lock_wait_samples = 0
        self.idle_in_tx_samples = 0
        self.waiting: list[tuple[float, set]] = []      # (perf_counter, pids waiting on a lock)

    def run(self) -> None:
        try:
            c = self.db.admin()
        except Exception:       # noqa: BLE001
            return
        try:
            while not self.stop_ev.is_set():
                rows = c.run("SELECT pid, wait_event_type = 'Lock', state = 'idle in transaction' FROM pg_stat_activity "
                             "WHERE application_name = 'codecop-tx' AND pid <> pg_backend_pid()")
                now = time.perf_counter()
                self.samples += 1
                waits = {r[0] for r in rows if r[1]}
                self.lock_wait_samples += 1 if waits else 0
                self.idle_in_tx_samples += 1 if any(r[2] for r in rows) else 0
                self.waiting.append((now, waits))
                self.stop_ev.wait(self.every)
        finally:
            c.close()

    def stop(self) -> None:
        self.stop_ev.set()
        self.join(timeout=5)


# --- one run -------------------------------------------------------------------------------------------------------------

@dataclass
class Program:
    """A scenario variant: `setup` statements (tables and generated rows), the per-operation `step(session, i, k)`, the
    `check(conn, sessions)` that reads the final state (counters and the invariant), and how errors are handled."""
    setup: list[str]
    step: Callable
    check: Callable
    on_error: str = "count"            # count: the operation fails and the session goes on; retry: run it again
    max_retries: int = 20
    until_empty: bool = False          # step returns False when there is nothing left (a drained queue)
    before_run: Callable | None = None  # extra statements on a fresh database (the fix's index)


@dataclass
class RunResult:
    elapsed_s: float
    ops: int
    errors: dict
    counters: dict
    state: Any
    held: bool | None
    samples: int = 0
    lock_wait_samples: int = 0
    idle_in_tx_samples: int = 0
    p95_wait_ms: float | None = None
    p50_wait_ms: float | None = None
    lanes: dict = field(default_factory=dict)
    lock_wait_ms: list = field(default_factory=list)    # per committed transaction (Session.lock_wait_ms)
    lock_hold_ms: list = field(default_factory=list)    # per committed transaction (Session.lock_hold_ms)
    # sessions still running when the run's time ran out: stopped (their backends cancelled) before their connection was
    # closed; their unfinished work is not counted, and the run says so (measure.py, the finding's evidence)
    sessions_cut: int = 0

    @property
    def throughput(self) -> float:
        return self.ops / self.elapsed_s if self.elapsed_s > 0 else 0.0


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def run_once(db, program: Program, *, sessions: int, operations: int, seed: int = 1, sample_ms: float = 20.0,
             timeout_s: float = 120.0) -> RunResult:
    """Run `program` with `sessions` sessions of `operations` operations each (or until the queue is empty)."""
    db.reset(program.setup)
    if program.before_run:
        program.before_run(db)
    errors: dict[str, int] = {}
    lock = threading.Lock()
    done = [0]
    t0 = time.perf_counter()
    deadline = t0 + timeout_s
    opened = [Session(db, i, t0, i < LANE_SESSIONS, random.Random(seed * 1000 + i)) for i in range(sessions)]
    sampler = Sampler(db, sample_ms) if isinstance(db, PgDb) else None
    go = threading.Barrier(sessions + 1)
    stop = threading.Event()        # set when the run's time is up: a session still running stops at its next statement

    def body(s: Session) -> None:
        go.wait()
        mine, errs = 0, {}
        k = 0
        failing = 0                  # operations in a row that failed with an error no contention explains: a broken statement
        while (program.until_empty or k < operations) and time.perf_counter() < deadline and not stop.is_set():
            tries = 0
            more = None
            while True:
                if stop.is_set():
                    more = False
                    break
                try:
                    more = program.step(s, s.idx, k)
                    failing = 0
                    if more is False:
                        break
                    mine += 1
                    break
                except DbError as e:
                    if stop.is_set():
                        more = False        # cancelled at the run's end: not an error of the program
                        break
                    s.rollback()
                    errs[e.cls] = errs.get(e.cls, 0) + 1
                    failing = failing + 1 if e.cls in ("other", "unique", "fk") else 0
                    if e.cls == "other" and "first_error" not in errs:
                        errs["first_error"] = str(e)[:200]
                    tries += 1
                    if program.on_error != "retry" or tries > program.max_retries or failing >= STUCK_AFTER:
                        break
                except Exception as e:      # noqa: BLE001 -- the connection went away under a session the run had stopped
                    if not stop.is_set():
                        # not the database's answer: CodeCop's own error (a placeholder left unbound, a driver that
                        # refused the call). The session stops and the run says so: never read as "nothing collided"
                        errs["internal"] = errs.get("internal", 0) + 1
                        errs.setdefault("internal_error", f"{type(e).__name__}: {str(e)[:200]}")
                    more = False
                    break
            if more is False or failing >= STUCK_AFTER:
                break
            k += 1
        with lock:
            done[0] += mine
            for c, n in errs.items():
                if c in ("first_error", "internal_error"):
                    errors.setdefault(c, n)
                else:
                    errors[c] = errors.get(c, 0) + n

    threads = [threading.Thread(target=body, args=(s,), daemon=True) for s in opened]
    for t in threads:
        t.start()
    if sampler:
        sampler.start()
    t0 = time.perf_counter()
    for s in opened:
        s.t0 = t0
    go.wait()
    for t in threads:
        t.join(timeout=max(1.0, deadline - time.perf_counter() + 5))
    elapsed = time.perf_counter() - t0
    late = [s for s, t in zip(opened, threads) if t.is_alive()]
    if late:
        # time is up and these sessions are still inside a statement (a lock wait, a retry): stop them, cancel what their
        # backends run, and wait for them before their connections are closed (closing a connection under a running
        # session crashed its thread before)
        stop.set()
        _cancel(db, [s.pid for s in late if s.pid])
        for s, t in zip(opened, threads):
            if t.is_alive():
                t.join(timeout=10)
    if sampler:
        sampler.stop()
    for s, t in zip(opened, threads):
        if not t.is_alive():
            s.close()
    c = db.connect()
    try:
        counters, state, held = program.check(c, opened)
    finally:
        c.close()
    waits = [w for s in opened for w in s.waits_ms]
    lanes = _lanes(opened, sampler, t0)
    return RunResult(elapsed_s=round(elapsed, 4), ops=done[0], errors=errors, counters=counters, state=state, held=held,
                     samples=sampler.samples if sampler else 0, lock_wait_samples=sampler.lock_wait_samples if sampler else 0,
                     idle_in_tx_samples=sampler.idle_in_tx_samples if sampler else 0,
                     p95_wait_ms=round(pct(waits, 95), 2) if waits else None,
                     p50_wait_ms=round(pct(waits, 50), 3) if waits else None, lanes=lanes,
                     lock_wait_ms=[x for s in opened for x in s.lock_wait_ms], lock_hold_ms=[x for s in opened for x in s.lock_hold_ms],
                     sessions_cut=len(late))


def _cancel(db, pids: list) -> None:
    """Cancel the statements the given backends run (PostgreSQL); nothing on SQLite, whose statements end by themselves."""
    if not pids or not isinstance(db, PgDb):
        return
    try:
        c = db.admin()
    except Exception:       # noqa: BLE001 -- a server that is gone has nothing left to cancel
        return
    try:
        for pid in pids:
            try:
                c.run("SELECT pg_cancel_backend(:p)", p=int(pid))
            except Exception:       # noqa: BLE001
                pass
    finally:
        try:
            c.close()
        except Exception:       # noqa: BLE001
            pass


def _lanes(sessions: list[Session], sampler: Sampler | None, t0: float) -> dict:
    """The drawing's lanes: each kept session's segments; a statement is `wait` when the sampler saw its session waiting
    on a lock during it (PostgreSQL) or when it took WAIT_FLOOR_MS longer than the session's quickest statement (SQLite,
    whose busy handler sleeps inside the statement)."""
    out = []
    span = 0.0
    for s in sessions[:LANE_SESSIONS]:
        quickest = min(s.stmt_ms) if s.stmt_ms else 0.0
        segs = []
        for seg in s.segments:
            a, b, state = seg[0], seg[1], seg[2]
            if state == "run":
                if sampler is not None:
                    hit = any(s.pid in pids and a <= (at - t0) * 1000 <= b for at, pids in sampler.waiting)
                    state = "wait" if hit else "run"
                elif (b - a) > quickest + WAIT_FLOOR_MS:
                    state = "wait"
            segs.append([a, b, state] + seg[3:])
            span = max(span, b)
        out.append(segs)
    return {"span_ms": round(span, 1), "sessions": out}


def mark_duplicates(lanes: dict) -> dict:
    """Calls that acted on something another call already acted on become `dup` (a run posted twice)."""
    seen: set = set()
    calls = sorted((seg[0], si, gi) for si, segs in enumerate(lanes.get("sessions") or []) for gi, seg in enumerate(segs)
                   if seg[2] == "call" and len(seg) > 3)
    for _, si, gi in calls:
        seg = lanes["sessions"][si][gi]
        if seg[3] in seen:
            seg[2] = "dup"
        seen.add(seg[3])
    for segs in lanes.get("sessions") or []:
        for seg in segs:
            del seg[3:]
    return lanes


def spread(values: list[float]) -> tuple[float, float, float]:
    """(median, low, high) of the repeated runs."""
    return (statistics.median(values), min(values), max(values)) if values else (0.0, 0.0, 0.0)
