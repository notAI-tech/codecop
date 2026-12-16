"""SQLite lead replicas. Run a whole smoke test or measurement per throwaway
container. Only the two trusted harness modules and a JSON request cross the
boundary. No checkout, generated Python, database volume or network access.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path


class SQLiteSandbox:
    def __init__(self, root=None):
        self.root = root
        self.version = ""

    def isolated(self, action, spec, files, timeout, max_orders=24):
        from ... import exec as execution
        from ...families.isolate import pack
        from .replica import ReplicaError

        runtime = execution.runtime()
        if not runtime:
            raise ReplicaError("SQLite lead replicas require Podman or Docker")
        settings = execution.policy(self.root)["settings"]
        seconds = min(float(settings["timeout_s"]), timeout)
        # Replay only, including on fork scans. No generated Python is executed at any exec level.
        request = {"action": action, "spec": spec, "files": files, "timeout": seconds, "max_orders": max_orders}
        data = json.dumps(request).encode()
        if len(data) > 256_000:
            raise ReplicaError("SQLite replica exceeds 256 kB")
        payload = pack({"replica.py": Path(__file__).with_name("replica.py").read_bytes(),
                        "sqlite_replica.py": Path(__file__).read_bytes(), "input.json": data})
        encoded = base64.b64encode(payload).decode()
        args = execution.isolation_args(settings, "sqlite-replica")
        if settings.get("runtime"):
            args += ["--runtime", str(settings["runtime"])]
        chunks = {f"CODECOP_IN_{i}": encoded[i:i + 90_000] for i in range(0, len(encoded), 90_000)}
        for key in chunks:
            args.extend(["-e", key])
        script = "set -e; printf '%s' " + " ".join(f'"${key}"' for key in chunks)
        script += " | base64 -d | tar -xz; exec python3 -I -B sqlite_replica.py"
        args += [settings["image"], "sh", "-c", script]
        name = "codecop-exec-sqlite-" + uuid.uuid4().hex[:10]
        rc, logs, oom = execution._detached(runtime, args, name, seconds + 5, env=chunks)
        if rc or oom:
            reason = "out of memory" if oom else "timed out" if rc == 124 else f"container exit {rc}"
            raise ReplicaError(f"SQLite replica could not run ({reason})")
        try:
            reply = json.loads(logs)
            self.version = reply["version"]
            return reply["result"]
        except (ValueError, KeyError, TypeError) as e:
            raise ReplicaError("SQLite replica returned no valid result") from e


def _authorize(op, first, second, database, trigger):
    if op in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA,
              sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE):
        return sqlite3.SQLITE_DENY
    if op == sqlite3.SQLITE_FUNCTION and str(second).lower() == "load_extension":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _statements(text):
    """Keep quoted semicolons and trigger bodies intact. executescript cannot bind parameters."""
    start = 0
    for i, c in enumerate(text):
        if c == ";" and sqlite3.complete_statement(text[start:i + 1]):
            yield text[start:i + 1]
            start = i + 1
    if text[start:].strip():
        yield text[start:]


class SQLiteDriver:
    """Container-side implementation of the shared serial/concurrent harness."""

    def __init__(self, spec, failure):
        self.sessions, self.failure = spec["sessions"], failure

    def create(self):
        return tempfile.TemporaryDirectory(dir=".")

    def drop(self, db):
        db.cleanup()

    def barrier(self, db, delay):
        return threading.Barrier(self.sessions, timeout=10)

    def _connect(self, db, timeout, readonly=False):
        conn = sqlite3.connect(Path(db.name) / "db.sqlite", isolation_level=None, timeout=min(timeout, 5))
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(_authorize)
        conn.create_function("sleep", 1, lambda s: time.sleep(min(float(s), 5)))
        end = time.monotonic() + timeout
        conn.set_progress_handler(lambda: time.monotonic() >= end, 10000)
        return conn

    def read_one(self, db, text, var, timeout):
        try:
            with closing(self._connect(db, timeout, readonly=True)) as conn:
                rows = conn.execute(text, var).fetchmany(2)
                if len(rows) != 1:
                    raise self.failure("SQLite check and oracle must each return exactly one row")
                value = json.dumps(rows[0], ensure_ascii=False, allow_nan=False, default=lambda b: {"hex": b.hex()})
                if len(value) > 2000:
                    raise self.failure("SQLite check or oracle returned more than 2000 characters")
                return value
        except (sqlite3.Error, ValueError, OverflowError) as e:
            raise self.failure(f"SQLite check or oracle failed: {e}") from e

    def run(self, db, text, var, barrier, timeout):
        try:
            with closing(self._connect(db, timeout)) as conn:
                if barrier:
                    barrier.wait()
                for sql in _statements(text):
                    # Fully step each statement, including SQL invoking sleep() and RETURNING.
                    for _ in conn.execute(sql, var):
                        pass
                if conn.in_transaction:
                    raise self.failure("SQLite file leaves an open transaction. End it explicitly.")
                return {"state": "ok", "out": "", "err": ""}
        except (sqlite3.Error, ValueError, OverflowError, threading.BrokenBarrierError) as e:
            return {"state": getattr(e, "sqlite_errorname", "error"), "out": "", "err": str(e)}


if __name__ == "__main__":
    # -I excludes the working directory. Only the two packed harness files are here.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import replica

    req = json.loads(Path("input.json").read_text())
    spec, files, timeout = req["spec"], req["files"], req["timeout"]
    driver = SQLiteDriver(spec, replica.ReplicaError)
    if req["action"] == "smoke":
        result = replica.smoke(driver, spec, files, timeout)
    else:
        result = replica.measure(driver, spec, files, time.monotonic() + timeout, timeout, req["max_orders"])
    print(json.dumps({"version": sqlite3.sqlite_version, "result": result}))
