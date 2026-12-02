"""CodeCop's child of the resultset kind: one JSON request on stdin, one JSON line on stdout. It fills a generated table of
the read's row shape in the sandbox (PostgreSQL through pg8000, or SQLite through sqlite3), then reads it the way the code
does (every row fetched, then the caller's use) and the way the fix does (a count, LIMIT 1 or n in the database, or a
server-side cursor read in batches), measuring per mode: rows and bytes the client received, the reading process's peak
memory (tracemalloc), the time, and a hash of what the caller ends with. No string of the repository is used."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import sqlite3
import sys
import tempfile
import time
import tracemalloc

T = "codecop_rs"


def _value(kind: str, width: int, i: int, r: random.Random):
    if kind == "int":
        return i * 7 + r.randint(0, 6)
    if kind == "float":
        return round(r.random() * 1000, 3)
    if kind == "bool":
        return r.random() > 0.5
    if kind == "time":
        return (dt.datetime(2025, 1, 1) + dt.timedelta(seconds=i * 37)).isoformat(sep=" ")
    s = "".join(r.choice("abcdefghijklmnopqrstuvwxyz0123456789 ") for _ in range(max(1, width)))
    return s


def _sqltype(kind: str, engine: str) -> str:
    return {"int": "BIGINT", "float": "DOUBLE PRECISION" if engine == "postgres" else "REAL", "bool": "BOOLEAN",
            "time": "TIMESTAMP" if engine == "postgres" else "TEXT"}.get(kind, "TEXT")


def _size_of(v) -> int:
    if v is None:
        return 1
    if isinstance(v, (bytes, bytearray, memoryview)):
        return len(v)
    if isinstance(v, str):
        return len(v.encode())
    if isinstance(v, bool):
        return 1
    if isinstance(v, (int, float)):
        return 8
    return len(str(v))


def _h(x) -> str:
    return hashlib.sha256(repr(x).encode()).hexdigest()[:16]


class Db:
    def __init__(self, req: dict):
        self.engine = req["engine"]
        self.tmp = None
        if self.engine == "postgres":
            import pg8000.native
            d = req["dsn"]
            self.c = pg8000.native.Connection(user=d.get("user", "postgres"), host=d["host"], port=int(d["port"]), database=d["database"], timeout=600)
        else:
            self.tmp = tempfile.mkdtemp(prefix="codecop-rs-")
            self.c = sqlite3.connect(os.path.join(self.tmp, "rs.db"))

    def run(self, sql: str, params=None):
        if self.engine == "postgres":
            return self.c.run(sql) if params is None else self.c.run(sql, **params)
        cur = self.c.execute(sql, params or ())
        return cur.fetchall()

    def fill(self, cols: list[dict], n: int, seed: int):
        r = random.Random(seed)
        self.run(f"DROP TABLE IF EXISTS {T}")
        defs = ", ".join(f"c{i} {_sqltype(c['kind'], self.engine)}" for i, c in enumerate(cols))
        self.run(f"CREATE TABLE {T} (id BIGINT PRIMARY KEY{', ' + defs if defs else ''})")
        rows = ([i] + [_value(c["kind"], int(c.get("width") or 16), i, r) for c in cols] for i in range(n))
        if self.engine == "postgres":
            import io
            import csv
            batch = 50_000
            while True:
                buf = io.StringIO()
                w = csv.writer(buf)
                k = 0
                for row in rows:
                    w.writerow(row)
                    k += 1
                    if k >= batch:
                        break
                if not k:
                    break
                buf.seek(0)
                self.c.run(f"COPY {T} FROM STDIN WITH (FORMAT csv)", stream=buf)
                if k < batch:
                    break
            self.run(f"ANALYZE {T}")
        else:
            ph = ", ".join("?" for _ in range(len(cols) + 1))
            self.c.executemany(f"INSERT INTO {T} VALUES ({ph})", rows)
            self.c.commit()

    def all_rows(self, sql: str):
        return self.run(sql)

    def stream(self, sql: str, batch: int):
        """A server-side cursor read in batches (PostgreSQL: DECLARE/FETCH, as a named cursor or yield_per does; SQLite:
        stepping the cursor with fetchmany)."""
        if self.engine == "postgres":
            self.c.run("BEGIN")
            self.c.run(f"DECLARE codecop_c NO SCROLL CURSOR FOR {sql}")
            try:
                while True:
                    part = self.c.run(f"FETCH {int(batch)} FROM codecop_c")
                    if not part:
                        break
                    yield from part
            finally:
                self.c.run("CLOSE codecop_c")
                self.c.run("COMMIT")
        else:
            cur = self.c.execute(sql)
            while True:
                part = cur.fetchmany(batch)
                if not part:
                    break
                yield from part

    def version(self) -> str:
        if self.engine == "postgres":
            return "PostgreSQL " + str(self.run("SHOW server_version")[0][0]).split()[0]
        return "SQLite " + sqlite3.sqlite_version

    def close(self):
        try:
            self.c.close()
        except Exception:       # noqa: BLE001
            pass
        if self.tmp:
            import shutil
            shutil.rmtree(self.tmp, ignore_errors=True)


def modes_for(use: str, n: int, batch: int):
    """name -> function(db) returning (caller-visible result, rows received, bytes received)."""
    whole = f"SELECT * FROM {T} ORDER BY id"

    def fetch_all(db):
        rows = db.all_rows(whole)
        return rows, len(rows), sum(_size_of(v) for row in rows for v in row)

    def before(db):
        rows, k, b = fetch_all(db)
        if use == "count":
            return len(rows), k, b
        if use == "first":
            return (tuple(rows[0]) if rows else None), k, b
        if use == "slice":
            return [tuple(x) for x in rows[:n]], k, b
        if use == "loop":
            h = hashlib.sha256()
            for row in rows:
                h.update(repr(tuple(row)).encode())
            return h.hexdigest()[:16], k, b
        return len(rows), k, b      # risk: the whole list, as the code keeps it

    def after(db):
        if use == "count":
            v = db.run(f"SELECT count(*) FROM {T}")[0][0]
            return int(v), 1, 8
        if use == "first":
            rows = db.run(whole + " LIMIT 1")
            return (tuple(rows[0]) if rows else None), len(rows), sum(_size_of(v) for row in rows for v in row)
        if use == "slice":
            rows = db.run(whole + f" LIMIT {int(n)}")
            return [tuple(x) for x in rows], len(rows), sum(_size_of(v) for row in rows for v in row)
        h, k, b = hashlib.sha256(), 0, 0
        for row in db.stream(whole, batch):
            h.update(repr(tuple(row)).encode())
            k += 1
            b += sum(_size_of(v) for v in row)
        return h.hexdigest()[:16], k, b

    return {"before": before} if use not in ("count", "first", "slice", "loop") else {"before": before, "after": after}


def measure(db, fn, runs: int) -> dict:
    times, peaks, out = [], [], None
    for _ in range(runs):
        t = time.perf_counter()
        res, k, b = fn(db)
        times.append((time.perf_counter() - t) * 1000)
        tracemalloc.start()
        tracemalloc.reset_peak()
        res2, _, _ = fn(db)
        peaks.append(tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
        del res2
        out = (res, k, b)
    res, k, b = out
    return {"ms": [round(x, 3) for x in times], "peak_bytes": sorted(peaks)[len(peaks) // 2], "rows": k, "bytes": b, "hash": _h(res)}


def main():
    req = json.loads(sys.stdin.read() or "{}")
    db = Db(req)
    try:
        out = {"engine": db.version(), "sizes": []}
        for n_rows in req["sizes"]:
            db.fill(req["columns"], int(n_rows), int(req.get("seed") or 1))
            row = {"rows": int(n_rows), "modes": {}}
            for name, fn in modes_for(req["use"], int(req.get("n") or 1), int(req.get("batch") or 2000)).items():
                row["modes"][name] = measure(db, fn, int(req.get("runs") or 3))
            out["sizes"].append(row)
        db.run(f"DROP TABLE IF EXISTS {T}")
    finally:
        db.close()
    print(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:      # noqa: BLE001
        print(json.dumps({"error": f"{type(e).__name__}: {e}"[:300]}))
