"""SQLite sandbox adapter: an in-process database file, driven through Python's sqlite3. No container, no server.

The database is one file in a directory of its own under the run's work directory (`work_dir`, else the system's
temporary directory), removed when the sandbox closes. The application's own SQLite build, version, page size and
pragmas may differ from this one: the version measured is the library this Python links (`sqlite3.sqlite_version`),
and the run says so.

What is measured, and why
-------------------------
SQLite has no bytes-read counter and no EXPLAIN ANALYZE. It does count, per prepared statement and per connection,
what the C API reports through sqlite3_stmt_status and sqlite3_db_status. Python's sqlite3 module does not expose
them, so the measuring connection is opened on the same file through the same C library with ctypes (`Meter`). From
the last of `runs` timed executions (after one warm-up):

  read_bytes    pages the statement asked the pager for (SQLITE_DBSTATUS_CACHE_HIT + CACHE_MISS) x page size. The
                analogue of PostgreSQL's shared buffers hit + read: a page counts whether or not it was cached, so the
                number depends on the plan and the data, not on what happens to be in memory, and repeats exactly.
                This is what decides (`pages_decide`), as buffer pages do on PostgreSQL.
  read_rows     rows a full table scan stepped over (SQLITE_STMTSTATUS_FULLSCAN_STEP). An index search adds nothing
                here: a statement that only searches indexes reads 0 such rows however many pages it touches. Stated
                beside the pages, never deciding.
  vm_steps      virtual machine instructions the statement ran (SQLITE_STMTSTATUS_VM_STEP): the CPU side of the same
                work, exact and repeatable. Recorded, not deciding.
  sorts         sorts the statement ran (a temp B-tree for ORDER BY or GROUP BY: SQLITE_STMTSTATUS_SORT)
  autoindexes   rows inserted into automatic indexes SQLite built for the statement (SQLITE_STMTSTATUS_AUTOINDEX):
                a join with no usable index makes one on every run
  plan          EXPLAIN QUERY PLAN: every SCAN (a full pass over a table or a covering index) and SEARCH (a lookup
                through an index or the rowid), the index used, USE TEMP B-TREE for a sort.
  duration_ms   wall time of the fastest timed run, in this process: secondary.

`conn.set_progress_handler` was tried for the step count and set aside: it is called back at jump instructions only
once every N instructions, so the count is approximate unless N is 1, and with N = 1 a Python call per instruction
makes a full scan of a million rows take seconds. The C counters are exact and cost nothing. When the C library can not
be loaded (a Python whose sqlite3 module is linked statically and exports nothing), the sandbox can not measure and
says so before anything is loaded.

Data: the generator (datagen_sqlite.py) is set-based SQL with a few deterministic functions registered on the loading
connection (FUNCTIONS). Measured statements run on the measuring connection, which has none of them.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field

from .base import Measurement, QueryError, SandboxError, fill_resources, outside_quotes
from .pg_ddl import parse_table, split_statements, statement_kind, strip_constraints

PARAM = re.compile(r"\{(\w+)(?::([^{}]+))?\}")
MAX_QUERY_SECONDS = 180          # the same limit as the other sandboxes
# sqlite3_stmt_status and sqlite3_db_status codes (sqlite3.h)
STMT_FULLSCAN_STEP, STMT_SORT, STMT_AUTOINDEX, STMT_VM_STEP = 1, 2, 3, 4
DB_CACHE_HIT, DB_CACHE_MISS = 7, 8
SQLITE_ROW, SQLITE_DONE = 100, 101
_MASK62 = (1 << 62) - 1
_M64 = (1 << 64) - 1


# ---------------------------------------------------------------------------- the generator's functions

def _mix(n: int, seed: int) -> int:
    """splitmix64 of the row number and a seed: a non-negative 62-bit integer."""
    x = (int(n) * 0x9E3779B97F4A7C15 + (int(seed) + 1) * 0xBF58476D1CE4E5B9) & _M64
    x ^= x >> 30
    x = (x * 0xBF58476D1CE4E5B9) & _M64
    x ^= x >> 27
    x = (x * 0x94D049BB133111EB) & _M64
    x ^= x >> 31
    return x & _MASK62


def _uniform(n, seed) -> float:
    return (_mix(n, seed) % 1000000007) / 1000000007.0


def _skewed(n, seed, distinct) -> int:
    import math
    d = max(int(distinct), 1)
    return min(int(math.floor(math.exp(_uniform(n, seed) * math.log1p(d)))) - 1, d - 1)


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _text(n, seed, length) -> str:
    """`length` characters that depend only on the row number and the seed (a hash chain, base64 letters)."""
    length = max(int(length or 0), 0)
    out, i = [], 0
    while sum(map(len, out)) < length:
        block = hashlib.sha512(f"{n}/{seed}/{i}".encode()).digest()
        out.append("".join(_ALPHABET[b & 63] for b in block))
        i += 1
        if i >= 64 and length > 64 * 64:
            whole = "".join(out)
            return (whole * (length // len(whole) + 1))[:length]
    return "".join(out)[:length]


def _length(n, seed, median, sigma, scale, cap, most) -> int:
    import math
    u1 = _uniform(n, seed) + 1e-12
    u2 = _uniform(n, seed + 7919)
    z = min(math.sqrt(-2 * math.log(u1)) * math.cos(6.283185307179586 * u2), float(cap))
    value = float(median) * math.exp(float(sigma) * z) * float(scale or 1)
    return int(min(max(round(value), 1), int(most)))


FUNCTIONS = {"codecop_hash": (2, _mix), "codecop_u": (2, _uniform), "codecop_skewed": (3, _skewed), "codecop_text": (3, _text),
             "codecop_length": (7, _length)}


# ---------------------------------------------------------------------------- the C library's counters

def _library():
    """The C library Python's sqlite3 module runs on: its own extension module first (which resolves the symbols of the
    library it links), then the system's."""
    import _sqlite3
    tried = []
    for path in (getattr(_sqlite3, "__file__", None), ctypes.util.find_library("sqlite3")):
        if not path:
            continue
        try:
            lib = ctypes.CDLL(path)
            lib.sqlite3_libversion.restype = ctypes.c_char_p
            lib.sqlite3_stmt_status.restype = ctypes.c_int
            lib.sqlite3_db_status.restype = ctypes.c_int
            lib.sqlite3_errmsg.restype = ctypes.c_char_p
            return lib, lib.sqlite3_libversion().decode()
        except (OSError, AttributeError) as e:
            tried.append(f"{path}: {e}")
    raise SandboxError("SQLite sandbox: the SQLite C library this Python's sqlite3 module uses could not be loaded, so its page and "
                       "step counters can not be read (" + "; ".join(tried)[:300] + ")")


@dataclass
class Counted:
    pages: int = 0
    full_scan_rows: int = 0
    vm_steps: int = 0
    sorts: int = 0
    autoindexes: int = 0
    rows: int = 0
    ms: float = 0.0
    memory_bytes: int | None = None     # the library's memory high-water during the step loop, over what it held before


SQLITE_STATUS_MEMORY_USED = 0


class Meter:
    """A read-only connection to the sandbox file through the C API, which returns the counters of one execution."""

    def __init__(self, path: str):
        self.lib, self.version = _library()
        self.db = ctypes.c_void_p()
        # SQLITE_OPEN_READONLY = 1
        rc = self.lib.sqlite3_open_v2(path.encode(), ctypes.byref(self.db), 1, None)
        if rc != 0:
            raise SandboxError(f"SQLite sandbox: could not open the measuring connection (code {rc})")
        self._timer: threading.Timer | None = None

    def close(self) -> None:
        if self.db:
            self.lib.sqlite3_close_v2(self.db)
            self.db = ctypes.c_void_p()

    def _db_status(self, op: int) -> int:
        cur, hi = ctypes.c_int(), ctypes.c_int()
        self.lib.sqlite3_db_status(self.db, op, ctypes.byref(cur), ctypes.byref(hi), 1)
        return cur.value

    def _memory(self, reset: bool = False) -> tuple[int | None, int | None]:
        """(memory in use, its high-water mark) of the SQLite library, process-wide; `reset` starts a new mark. (None, None)
        where the library has no sqlite3_status64 or counts no memory (SQLITE_CONFIG_MEMSTATUS off)."""
        fn = getattr(self.lib, "sqlite3_status64", None)
        if fn is None:
            return None, None
        cur, hi = ctypes.c_int64(), ctypes.c_int64()
        if fn(SQLITE_STATUS_MEMORY_USED, ctypes.byref(cur), ctypes.byref(hi), 1 if reset else 0) != 0 or cur.value <= 0:
            return None, None
        return cur.value, hi.value

    def run(self, sql: str, timeout_s: float) -> Counted:
        stmt = ctypes.c_void_p()
        raw = sql.encode()
        rc = self.lib.sqlite3_prepare_v2(self.db, raw, len(raw), ctypes.byref(stmt), None)
        if rc != 0:
            raise QueryError(self.lib.sqlite3_errmsg(self.db).decode(errors="replace"))
        timer = threading.Timer(timeout_s, lambda: self.lib.sqlite3_interrupt(self.db))
        try:
            self._db_status(DB_CACHE_HIT)          # reset: what preparing the statement read is not the statement's
            self._db_status(DB_CACHE_MISS)
            held = self._memory(reset=True)        # the library's high-water mark from here (sqlite3_status64, process-wide)
            started = time.perf_counter()
            timer.start()
            rows = 0
            while True:
                rc = self.lib.sqlite3_step(stmt)
                if rc == SQLITE_ROW:
                    rows += 1
                    continue
                break
            elapsed = (time.perf_counter() - started) * 1000
            if rc != SQLITE_DONE:
                msg = self.lib.sqlite3_errmsg(self.db).decode(errors="replace")
                if msg == "interrupted":
                    msg = f"statement did not finish within {timeout_s:g}s (interrupted)"
                raise QueryError(msg)
            peak = self._memory()[1]
            return Counted(pages=self._db_status(DB_CACHE_HIT) + self._db_status(DB_CACHE_MISS),
                           full_scan_rows=self.lib.sqlite3_stmt_status(stmt, STMT_FULLSCAN_STEP, 0),
                           vm_steps=self.lib.sqlite3_stmt_status(stmt, STMT_VM_STEP, 0),
                           sorts=self.lib.sqlite3_stmt_status(stmt, STMT_SORT, 0),
                           autoindexes=self.lib.sqlite3_stmt_status(stmt, STMT_AUTOINDEX, 0), rows=rows, ms=elapsed,
                           memory_bytes=max(peak - held[0], 0) if peak is not None and held[0] is not None else None)
        finally:
            timer.cancel()
            self.lib.sqlite3_finalize(stmt)


# ---------------------------------------------------------------------------- statements

def render_params(sql: str, params: dict | None) -> str:
    """{name:type} -> a literal the way a driver binds it: a number bare for a numeric type, else a quoted string. A
    parameter with no value is left as written, so SQLite names it in its error."""
    from ..datagen_sqlite import affinity
    params = params or {}

    def one(m: re.Match) -> str:
        name, typ = m.group(1), (m.group(2) or "").strip()
        if name not in params:
            return m.group(0)
        value = params[name]
        if value is None or str(value).upper() == "NULL":
            return "NULL"
        if isinstance(value, bool):
            return "1" if value else "0"
        text = str(value)
        if (affinity(typ) in ("INTEGER", "REAL", "NUMERIC") or not typ) and re.fullmatch(r"-?\d+(\.\d+)?([eE][-+]?\d+)?", text) \
                and not re.search(r"DATE|TIME|CHAR|TEXT|CLOB|UUID", typ, re.I):
            return text
        if re.match(r"^\s*BOOL", typ, re.I) and text.lower() in ("true", "false"):
            return "1" if text.lower() == "true" else "0"
        return "'" + text.replace("'", "''") + "'"
    return PARAM.sub(one, sql)


_SQLITE_OBJECT = re.compile(
    r"^(CREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?(?:TABLE|(?:UNIQUE\s+)?INDEX)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?)'([A-Za-z_]\w*)'(?=\s|\()", re.I)
_SQLITE_INDEX_TABLE = re.compile(
    r"""^(CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"\w+"|\w+)\s+ON\s+)'([A-Za-z_]\w*)'(?=\s|\()""", re.I)


def sqlite_object_names(script: str) -> str:
    """SQLite accepts single quotes in identifier positions. Keep defaults and literal values intact."""
    if "'" not in script or not re.search(r"\bCREATE\s+", script, re.I):
        return script
    statements = split_statements(script)
    normalized = [_SQLITE_INDEX_TABLE.sub(r'\1"\2"', _SQLITE_OBJECT.sub(r'\1"\2"', s)) for s in statements]
    return ";\n".join(normalized) if normalized != statements else script


def normalize_ddl(stmt: str) -> str:
    """`name` and [name] quoting as "name", outside strings: the DDL reader speaks double quotes only."""
    def change(text: str) -> str:
        return re.sub(r"\[([^\]\n]+)\]", lambda m: '"' + m.group(1) + '"', text)
    stmt = re.sub(r"`([^`\n]+)`", lambda m: '"' + m.group(1) + '"', stmt)
    return sqlite_object_names(outside_quotes(stmt, change))


CLOCK_WORDS = re.compile(r"\bCURRENT_TIMESTAMP\b|\bCURRENT_DATE\b|\bCURRENT_TIME\b", re.I)
NOW_ARG = re.compile(r"(\b(?:datetime|date|time|julianday|strftime|unixepoch|timediff)\s*\((?:\s*'[^']*'\s*,)?\s*)'now'", re.I)
UNIXEPOCH_NOW = re.compile(r"\bunixepoch\s*\(\s*\)", re.I)


@dataclass
class SqliteMeasurement(Measurement):
    vm_steps: int = 0
    pages: int = 0
    full_scan_rows: int = 0
    sorts: int = 0
    autoindexes: int = 0
    page_size: int = 4096
    plan: list[dict] = field(default_factory=list)       # EXPLAIN QUERY PLAN: [{id, parent, detail}]
    scans: list[dict] = field(default_factory=list)      # each SCAN / SEARCH: {node, relation, index, detail}
    node_types: list[str] = field(default_factory=list)  # distinct: SCAN, SEARCH, TEMP B-TREE, AUTOMATIC INDEX
    repeatable: bool = True                              # the pages of every timed run were the same


PLAN_LINE = re.compile(r"^(SCAN|SEARCH)\s+(?:TABLE\s+)?(\S+)(?:\s+AS\s+\S+)?(?:\s+USING\s+(?:(COVERING|INTEGER PRIMARY KEY|PRIMARY KEY|AUTOMATIC(?:\s+PARTIAL)?(?:\s+COVERING)?)\s+)?(?:INDEX\s+([^\s(]+))?)?", re.I)


def read_plan(rows: list[tuple]) -> tuple[list[dict], list[dict], list[str]]:
    plan = [{"id": r[0], "parent": r[1], "detail": r[3]} for r in rows]
    scans, kinds = [], set()
    for p in plan:
        d = p["detail"]
        m = PLAN_LINE.match(d)
        if m:
            how = (m.group(3) or "").upper()
            index = m.group(4) or ("rowid" if "PRIMARY KEY" in how else "")
            scans.append({"node": m.group(1).upper(), "relation": m.group(2), "index": index, "covering": "COVERING" in how,
                          "automatic": how.startswith("AUTOMATIC"), "detail": d[:200]})
            kinds.add(m.group(1).upper())
            if how.startswith("AUTOMATIC"):
                kinds.add("AUTOMATIC INDEX")
        if "TEMP B-TREE" in d.upper():
            kinds.add("TEMP B-TREE")
    return plan, scans, sorted(kinds)


def _head(stmt: str) -> str:
    return re.sub(r"\s+", " ", stmt[:70])


def plan_text(plan: list[dict]) -> str:
    depth = {0: -1}
    lines = []
    for p in plan:
        d = depth.get(p["parent"], -1) + 1
        depth[p["id"]] = d
        lines.append("  " * d + ("-> " if d else "") + p["detail"])
    return "\n".join(lines)


class SqliteSandbox:
    engine = "sqlite"
    label = "SQLite"
    copy_kinds = ("column_type",)
    pages_decide = True        # pages asked of the pager decide; full-scan rows are stated beside them (bench.verdict)
    floor_rows = 200
    floor_bytes = 16 * 4096    # set again from the page size on start
    statement_timeout_s: float = MAX_QUERY_SECONDS
    runtime = "in-process"

    def __init__(self, version: str = "", name: str | None = None, runtime: str | None = None, work_dir: str | None = None):
        self.requested_version = version
        self.work_dir = work_dir
        self.dir = ""
        self.path = ""
        self.conn: sqlite3.Connection | None = None
        self.meter: Meter | None = None
        self.page_size = 4096
        self.floor_bytes = 16 * 4096
        self.stripped: list[str] = []
        self._deferred: dict[str, list[str]] = {}
        self._notes: dict[str, list[str]] = {}
        self._meta: dict[str, dict[str, dict]] = {}
        self._load_notes: dict[str, list[str]] = {}
        self._real: dict[str, str] = {}
        self.max_relation_parents = 500_000
        self._maps: list[str] = []
        self._before: set[tuple[str, str]] | None = None
        self.clock: str | None = None
        self.started_epoch = int(time.time())

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        base = self.work_dir or None
        if base:
            os.makedirs(base, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="codecop-sqlite-", dir=base)
        self.path = os.path.join(self.dir, "sandbox.db")
        try:
            self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            self.conn.execute(f"PRAGMA page_size = {self.page_size}")
            # durability off while loading: the data is disposable. None of these change a plan.
            self.conn.execute("PRAGMA journal_mode = OFF")
            self.conn.execute("PRAGMA synchronous = OFF")
            self.conn.execute("PRAGMA temp_store = MEMORY")
            for fname, (n, fn) in FUNCTIONS.items():
                self.conn.create_function(fname, n, fn, deterministic=True)
            self.conn.execute("CREATE TABLE IF NOT EXISTS codecop_probe (x)")
            self.conn.execute("DROP TABLE codecop_probe")
            self.page_size = int(self.conn.execute("PRAGMA page_size").fetchone()[0])
            self.floor_bytes = 16 * self.page_size
            self.meter = Meter(self.path)
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        if self.meter is not None:
            self.meter.close()
            self.meter = None
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None
        if self.dir and os.path.isdir(self.dir):
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self) -> "SqliteSandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def revive(self, timeout_s: int = 0) -> str:
        """Nothing to bring back: the database is a file in this process."""
        return ""

    def server_version(self) -> str:
        return self.meter.version if self.meter else sqlite3.sqlite_version

    def set_statement_timeout(self, seconds: float) -> None:
        self.statement_timeout_s = max(float(seconds), 0.001)

    # ---- statements -----------------------------------------------------
    def _run(self, sql: str, fetch: bool = False):
        deadline = time.monotonic() + self.statement_timeout_s * 10        # loads get ten times a query's time
        self.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100_000)
        try:
            cur = self.conn.execute(sql)
            return cur.fetchall() if fetch else None
        except sqlite3.OperationalError as e:
            raise QueryError(str(e)) from e
        except (sqlite3.DatabaseError, sqlite3.Warning, sqlite3.ProgrammingError) as e:
            raise QueryError(str(e)) from e
        finally:
            self.conn.set_progress_handler(None, 0)

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> str:
        self._run(self.frozen(render_params(sql.strip().rstrip(";"), params)))
        return ""

    def rows(self, sql: str, params: dict | None = None) -> list[dict]:
        text = self.frozen(render_params(sql.strip().rstrip(";"), params))
        deadline = time.monotonic() + self.statement_timeout_s
        self.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100_000)
        try:
            cur = self.conn.execute(text)
            names = [d[0] for d in cur.description or []]
            return [dict(zip(names, r)) for r in cur.fetchall()]
        except sqlite3.Error as e:
            raise QueryError(str(e)) from e
        finally:
            self.conn.set_progress_handler(None, 0)

    def _try(self, sql: str) -> str:
        try:
            self._run(sql)
            return ""
        except QueryError as e:
            return str(e)

    def _note(self, table: str, text: str) -> None:
        self._notes.setdefault(table, [])
        if text not in self._notes[table]:
            self._notes[table].append(text)
        self.stripped.append(f"{table}: {text}")

    def _name(self, name: str) -> str:
        bare = name.replace('"', "").replace("`", "").split(".")[-1]
        return self._real.get(bare.lower(), bare)

    def _q(self, name: str) -> str:
        return '"' + self._name(name).replace('"', '""') + '"'

    # ---- tables ---------------------------------------------------------
    def create_table(self, definition: dict | str) -> list[str]:
        """Drop and rebuild one table: its CREATE TABLE, then its unique indexes; other indexes wait for finish_table.

        Kept as written: types, defaults, NOT NULL, primary keys, unique constraints, WITHOUT ROWID, STRICT. Left out and
        said: FOREIGN KEY and REFERENCES (the sandbox keeps PRAGMA foreign_keys off, as SQLite does by default) and CHECK
        constraints (generated data does not honour them, and with INSERT OR IGNORE a row that broke one would be
        dropped without a word), triggers. A view the definition creates is created after the table."""
        if isinstance(definition, str):
            first = parse_table(normalize_ddl(split_statements(definition)[0]))
            definition = {"name": first.name if first else "t", "create_sql": definition}
        given = definition["name"].replace('"', "").replace("`", "").split(".")[-1]
        name = given
        script = normalize_ddl(definition.get("create_sql") or "")
        statements = split_statements(script)
        for stmt in statements:
            if statement_kind(stmt) == "table":
                t = parse_table(stmt)
                if t and t.name.split(".")[-1].lower() == given.lower():
                    name = t.name.split(".")[-1]
                    break
        self._real[given.lower()] = name
        self._real[name.lower()] = name
        self._notes[name], self._deferred[name] = [], []
        self._run(f"DROP TABLE IF EXISTS {self._q(name)}")
        created = False
        later: list[str] = []
        for stmt in statements:
            kind = statement_kind(stmt)
            head = re.sub(r"\s+", " ", stmt[:70])
            low = stmt.lstrip().upper()
            if kind == "comment" or low.startswith("PRAGMA"):
                continue
            if kind == "table":
                t = parse_table(stmt)
                if t and t.name.split(".")[-1].lower() != name.lower():
                    self._note(name, f"left out `{head}` (another table)")
                    continue
                stmt, notes = strip_constraints(stmt)
                for n in notes:
                    self._note(name, n + " (SQLite does not enforce foreign keys unless the application turns them on)"
                               if n.startswith(tuple("0123456789")) and "foreign key" in n else n)
                stmt = re.sub(r"^(\s*CREATE\s+)(?:(?:TEMP|TEMPORARY)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"?\w+\"?\.)?",
                              r"\1TABLE IF NOT EXISTS ", stmt, count=1, flags=re.I)
                error = self._try(stmt)
                if error:
                    raise QueryError(error)
                created = True
            elif kind == "unique_index":
                error = self._try(self._index_on_main(stmt))
                if error:
                    self._note(name, f"index left out (`{head}`): {error.splitlines()[0][:160]}")
            elif kind == "index":
                self._deferred[name].append(self._index_on_main(stmt))
            elif re.match(r"CREATE\s+VIRTUAL\s+TABLE\b", low):
                error = self._try(stmt)
                if error:
                    self._note(name, f"could not run `{head}`: {error[:160]}")
                created = created or not error
            elif created and low.startswith("INSERT") and re.fullmatch(
                rf"INSERT\s+INTO\s+{re.escape(name)}\s*\(\s*{re.escape(name)}\s*,\s*rank\s*\)\s*"
                r"VALUES\s*\(\s*'rank'\s*,\s*'bm25\([0-9., +\-]+\)'\s*\)", stmt.strip(), re.I
            ):
                # The FTS5 command changes the meaning of rank, not the document contents.
                # Only the current virtual table's numeric bm25 weights may pass.
                from ..definitions import fts5_columns
                if fts5_columns(definition):
                    self._run(stmt)
                else:
                    self._note(name, f"left out `{head}` (not an FTS5 table)")
            elif re.match(r"CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?VIEW\b", low):
                later.append(stmt)
            elif re.match(r"CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TRIGGER\b", low):
                self._note(name, f"left out `{head}` (a trigger)")
            elif kind == "alter":
                error = self._try(stmt)
                if error:
                    self._note(name, f"could not run `{head}`: {error[:160]}")
            else:
                self._note(name, f"left out `{head}` (not a table, index or view)")
        if not created:
            raise QueryError(f"no CREATE TABLE statement for {name} in its definition")
        for stmt in later:
            error = self._try(re.sub(r"^(\s*CREATE\s+)(?:TEMP\s+|TEMPORARY\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?", r"\1VIEW IF NOT EXISTS ",
                                     stmt, count=1, flags=re.I))
            if error:
                self._note(name, f"view left out (`{_head(stmt)}`): {error[:160]}")
        return list(self._notes[name])

    @staticmethod
    def _index_on_main(stmt: str) -> str:
        """A schema qualifier (temp., main.) on the index or table name is dropped: the sandbox has one database."""
        stmt = re.sub(r"(\bINDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?)\"?(?:temp|main)\"?\.", r"\1", stmt, count=1, flags=re.I)
        return re.sub(r"(\bON\s+)\"?(?:temp|main)\"?\.", r"\1", stmt, count=1, flags=re.I)

    def column_types(self, name: str) -> dict[str, str]:
        name = self._name(name)
        cols = self._run(f"PRAGMA table_xinfo({self._q(name)})", fetch=True) or []
        pks = [c for c in cols if c[5]]
        without_rowid = bool(self._run(f"SELECT 1 FROM sqlite_master WHERE name = '{name}' AND sql LIKE '%WITHOUT%ROWID%'", fetch=True))
        uniques = set()
        compound = []
        for ix in self._run(f"PRAGMA index_list({self._q(name)})", fetch=True) or []:
            # (seq, name, unique, origin, partial)
            if ix[2] and not ix[4]:
                index = ix[1].replace('"', '""')
                info = self._run(f'PRAGMA index_info("{index}")', fetch=True) or []
                if len(info) == 1 and info[0][2]:
                    uniques.add(info[0][2])
                elif len(info) > 1 and all(row[2] for row in info):
                    compound.append(tuple(row[2] for row in info))
        meta = {}
        for cid, col, typ, notnull, default, pk, hidden in cols:
            meta[col] = {"name": col, "type": typ or "", "notnull": bool(notnull) or (bool(pk) and without_rowid),
                         "has_default": default is not None, "default": default or "",
                         "rowid": bool(pk) and len(pks) == 1 and (typ or "").upper() == "INTEGER" and not without_rowid,
                         "generated": hidden in (2, 3), "unique_alone": col in uniques or (bool(pk) and len(pks) == 1)}
        for key in compound:
            meta[key[0]].setdefault("compound_keys", []).append(key)
        self._meta[name] = meta
        return {c[1]: c[2] or "" for c in cols if c[6] in (0, 2, 3)}

    def relation_maps(self, name: str, relations: list[dict]) -> list[dict]:
        from ..sqlite_state import prepare
        self.drop_relation_maps()
        return prepare(self, self._meta[self._name(name)], relations)

    def drop_relation_maps(self) -> None:
        for table in self._maps:
            self._try(f"DROP TABLE IF EXISTS temp.{table}")
        self._maps.clear()

    def relation_check(self, name: str, prepared: list[dict]) -> list[dict]:
        from ..sqlite_state import check
        return [check(self, name, p) for p in prepared]

    def insert_statements(self, name: str, rows: int, columns: list[dict], types: dict[str, str], *,
                          fixtures: list[dict] | None = None, placed: dict | None = None, relations: list[dict] | None = None) -> list[str]:
        from ..datagen import REALISM
        from ..datagen_sqlite import insert_statements, series_columns
        name = self._name(name)
        notes: list[str] = []
        if any(c.get("kind") == "expr" for c in columns):
            tables = {obj for kind, obj in self._objects() if kind in ("table", "view")}
            columns = series_columns(columns, rows, tables, notes)
        out = insert_statements(name, rows, columns, types, clock=self.started_epoch, fixtures=fixtures, placed=placed,
                                meta=self._meta.get(name), relations=relations, realism=tuple(getattr(self, "realism", REALISM)), notes=notes)
        self._load_notes[name] = notes
        return out

    def load(self, name: str, statements: list[str]) -> None:
        for stmt in statements:
            self._run("BEGIN")
            try:
                self._run(stmt)
                self._run("COMMIT")
            except QueryError:
                self._try("ROLLBACK")
                raise

    def finish_table(self, definition: dict) -> dict:
        """After the load: build the remaining indexes. No ANALYZE: an application rarely runs it, and without
        sqlite_stat1 the planner uses its own estimates, as it does there (said in the engine's limits)."""
        name = self._name(definition["name"])
        built = 0
        for stmt in self._deferred.pop(name, []):
            error = self._try(stmt)
            if error:
                self._note(name, f"index left out (`{_head(stmt)}`): {error[:160]}")
            else:
                built += 1
        out: dict = {"indexes_built_after_load": built}
        if self._notes.get(name):
            out["stripped"] = list(self._notes[name])
        missing = [n for n in self._notes.get(name) or [] if n.startswith("index left out")]
        if missing:
            out["indexes_left_out"] = missing
        if self._load_notes.get(name):
            out["generator_notes"] = list(self._load_notes[name])
        return out

    def _objects(self) -> set[tuple[str, str]]:
        return {(r[0], r[1]) for r in self._run("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'", fetch=True) or []}

    def table_stats(self, table: str) -> dict:
        name = self._name(table)
        rows = int((self._run(f"SELECT count(*) FROM {self._q(name)}", fetch=True) or [[0]])[0][0])
        indexes = [r[0] for r in self._run(f"SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = '{name}'", fetch=True) or []]
        out = {"rows": rows, "indexes": len(indexes), "page_size": self.page_size}
        try:
            heap = int((self._run(f"SELECT coalesce(sum(pgsize), 0) FROM dbstat WHERE name = '{name}'", fetch=True) or [[0]])[0][0])
            idx = int((self._run("SELECT coalesce(sum(pgsize), 0) FROM dbstat WHERE name IN (SELECT name FROM sqlite_master "
                                 f"WHERE type = 'index' AND tbl_name = '{name}')", fetch=True) or [[0]])[0][0])
            out.update(bytes_on_disk=heap + idx, heap_bytes=heap, index_bytes=idx)
        except QueryError:                  # a library built without the dbstat table
            out["bytes_on_disk"] = self.storage_bytes([], [])
        return out

    def free_bytes(self) -> int:
        try:
            return int(shutil.disk_usage(self.dir or tempfile.gettempdir()).free)
        except OSError:
            return 0

    # ---- variants -------------------------------------------------------
    def storage_bytes(self, tables: list[str], setup_sql: list[str]) -> int:
        pages = int(self._run("PRAGMA page_count", fetch=True)[0][0]) - int(self._run("PRAGMA freelist_count", fetch=True)[0][0])
        return pages * self.page_size

    def apply_setup(self, statements: list[str]) -> None:
        self._before = self._objects()
        for script in statements or []:
            for stmt in split_statements(normalize_ddl(script)):
                if not stmt.strip():
                    continue
                error = self._try(re.sub(r"\bCONCURRENTLY\s+", "", self._index_on_main(stmt), count=1, flags=re.I))
                if error:
                    raise QueryError(error)

    def undo_setup(self, statements: list[str]) -> None:
        if self._before is None:
            return
        new = self._objects() - self._before
        self._before = None
        order = {"trigger": 0, "view": 1, "index": 2, "table": 3}
        for kind, name in sorted(new, key=lambda kn: order.get(kn[0], 9)):
            self._try(f'DROP {kind.upper()} IF EXISTS "{name}"')

    # ---- the clock ------------------------------------------------------
    def freeze_clock(self) -> str:
        """Every reading of the clock in a measured statement ('now', CURRENT_TIMESTAMP, unixepoch()) is one instant from
        here on: the one the data was generated against."""
        self.clock = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.started_epoch))
        return self.clock

    def frozen(self, sql: str) -> str:
        if not self.clock:
            return sql
        ts, day, tod = self.clock, self.clock[:10], self.clock[11:]
        sql = NOW_ARG.sub(lambda m: m.group(1) + f"'{ts}'", sql)

        def change(text: str) -> str:
            text = UNIXEPOCH_NOW.sub(str(self.started_epoch), text)
            return CLOCK_WORDS.sub(lambda m: {"CURRENT_TIMESTAMP": f"'{ts}'", "CURRENT_DATE": f"'{day}'",
                                              "CURRENT_TIME": f"'{tod}'"}[m.group(0).upper()], text)
        return outside_quotes(sql, change)

    # ---- measurement ----------------------------------------------------
    def measure(self, sql: str, params: dict | None = None, runs: int = 3) -> SqliteMeasurement:
        """Run a SELECT on the measuring connection: one warm-up, then `runs` timed runs. The counters are the last run's."""
        text = self.frozen(render_params(sql.strip().rstrip(";"), params))
        m = SqliteMeasurement(ok=False, page_size=self.page_size)
        try:
            plan_rows = self._run(f"EXPLAIN QUERY PLAN {text}", fetch=True) or []
            m.plan, m.scans, m.node_types = read_plan(plan_rows)
            self.meter.run(text, self.statement_timeout_s)
            timed = [self.meter.run(text, self.statement_timeout_s) for _ in range(max(runs, 1))]
            last = timed[-1]
            m.repeatable = len({t.pages for t in timed}) == 1
            m.pages, m.full_scan_rows, m.vm_steps, m.sorts, m.autoindexes = last.pages, last.full_scan_rows, last.vm_steps, last.sorts, last.autoindexes
            m.read_bytes = last.pages * self.page_size
            m.read_rows = last.full_scan_rows
            m.result_rows = last.rows
            m.runs = [round(t.ms, 3) for t in timed]
            m.duration_ms = min(m.runs)
            # SQLite's CPU work is its VM steps (exact, repeats); its memory the library's high-water mark during the run
            fill_resources(m, [{"memory_bytes": t.memory_bytes, "duration_ms": round(t.ms, 3)} for t in timed], "vm_steps", "highwater")
            m.cpu_kind = "vm_steps"
            highs = sorted(t.memory_bytes for t in timed if t.memory_bytes is not None)
            if highs:
                m.memory_bytes = highs[len(highs) // 2]
            m.explain = plan_text(m.plan) + (f"\n(pages {m.pages}, full-scan rows {m.full_scan_rows}, vm steps {m.vm_steps}, "
                                             f"sorts {m.sorts}, automatic index rows {m.autoindexes})")
            m.result_hash = self.result_hash(text)
            m.ok = True
        except QueryError as e:
            m.error = str(e)
        return m

    def sample(self, statements: list[tuple[str, dict | None]]) -> list[dict]:
        """Run each statement once, in the order given: its VM steps (SQLite's CPU work), memory high-water and time."""
        out = []
        for sql, params in statements:
            got = self.meter.run(self.frozen(render_params(sql.strip().rstrip(";"), params)), self.statement_timeout_s)
            out.append({"vm_steps": got.vm_steps, "memory_bytes": got.memory_bytes, "duration_ms": round(got.ms, 3)})
        return out

    def measure_many(self, sql: str, plist: list[dict]) -> Measurement:
        """One statement run once per parameter set (a loop's N statements), its counters summed. No warm-up: the
        counters do not depend on what is cached."""
        m = SqliteMeasurement(ok=True, page_size=self.page_size)
        try:
            for p in plist:
                got = self.meter.run(self.frozen(render_params(sql.strip().rstrip(";"), p)), self.statement_timeout_s)
                m.pages += got.pages
                m.full_scan_rows += got.full_scan_rows
                m.vm_steps += got.vm_steps
                m.sorts += got.sorts
                m.autoindexes += got.autoindexes
                m.result_rows += got.rows
                m.duration_ms += got.ms
        except QueryError as e:
            m.ok, m.error = False, str(e)
        m.read_bytes, m.read_rows = m.pages * self.page_size, m.full_scan_rows
        return m

    def result_hash(self, sql: str, params: dict | None = None) -> str:
        """Hash of the result ignoring row order: the row count plus a sum of per-row hashes."""
        text = self.frozen(render_params(sql.strip().rstrip(";"), params))
        deadline = time.monotonic() + self.statement_timeout_s
        self.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100_000)
        try:
            n, total = 0, 0
            for row in self.conn.execute(text):
                n += 1
                total = (total + int.from_bytes(hashlib.sha1(json.dumps(list(row), default=repr).encode()).digest()[:8], "big")) & _M64
        except sqlite3.Error as e:
            raise QueryError(str(e)) from e
        finally:
            self.conn.set_progress_handler(None, 0)
        return hashlib.sha1(f"{n}|{total}".encode()).hexdigest()[:16]
