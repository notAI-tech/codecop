"""Postgres sandbox adapter: a throwaway server in a container, driven through psql inside it.

No port is published and no driver is needed: every statement goes through
`<runtime> exec -i <container> psql`. This module never connects to anything but
the container it started.

What is measured
----------------
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of the query, one warm-up and then
`runs` timed executions. From the plan of the fastest timed run:

  read_rows     rows the scan nodes fetched: rows returned plus rows removed by a
                filter or an index recheck, times the node's loops. A sequential
                scan of a 2M-row table that keeps 40 rows reads 2M.
  read_bytes    shared buffers touched during execution (hit + read) x block size.
                The analogue of ClickHouse's bytes read. Hit and read are added
                because which of the two a page counts as depends only on what
                happens to be cached.
  result_rows   rows the top node returned.

These two are the primary evidence: they depend on the plan and the data, not on
the machine, and repeat exactly from run to run. Execution and planning time are
recorded and secondary. Also kept: rows removed by filters, temp blocks (a sort or
hash that spilled), every scan node with its relation, index and conditions, and
an order-insensitive hash of the result for the same-results check.

Measurement settings: parallel query off and JIT off, so buffers and rows are not
split across workers and timings do not include compilation. Parameters written
`{name:type}` are sent as typed literals, so the planner sees the value (a custom
plan), as it does for the first executions of a prepared statement.

What the sandbox cannot honour is stripped and reported, never silently dropped:
extensions the image does not ship (their types become text, their indexes are
left out), foreign keys, CHECK and EXCLUDE constraints, triggers, policies,
grants, tablespaces.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field

from .base import Measurement, QueryError, SandboxError, find_runtime, outside_quotes
from .pg_ddl import check_constraints, check_domain, parse_table, split_statements, statement_kind, strip_constraints, unquote

IMAGE = "docker.io/library/postgres"
MARK = "@@codecop@@"
MAX_QUERY_SECONDS = 180     # the same limit as the ClickHouse sandbox
PARAM = re.compile(r"\{(\w+)(?::([^{}]+))?\}")
SCAN_NODES = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan", "Sample Scan", "Foreign Scan")
# a type or function that comes from an extension -> the extension to try
TYPE_EXTENSION = {"citext": "citext", "vector": "vector", "halfvec": "vector", "sparsevec": "vector", "ltree": "ltree", "lquery": "ltree",
                  "hstore": "hstore", "geometry": "postgis", "geography": "postgis", "cube": "cube", "isn": "isn"}
FUNCTION_EXTENSION = {"uuid_generate_v4": "uuid-ossp", "uuid_generate_v1": "uuid-ossp", "uuid_generate_v1mc": "uuid-ossp",
                      "gen_random_bytes": "pgcrypto", "crypt": "pgcrypto", "digest": "pgcrypto", "similarity": "pg_trgm",
                      "unaccent": "unaccent", "uuid_generate_v7": "pg_uuidv7"}
OPCLASS_EXTENSION = {"gin_trgm_ops": "pg_trgm", "gist_trgm_ops": "pg_trgm", "vector_cosine_ops": "vector", "vector_l2_ops": "vector",
                     "vector_ip_ops": "vector", "gist_ltree_ops": "ltree"}


PSQL_WAITS = re.compile(r"\\(?:watch|prompt)\b")
CLOCK_CALL = re.compile(r"\b(?:now|transaction_timestamp|statement_timestamp|clock_timestamp)\s*\(\s*\)|\bCURRENT_TIMESTAMP\b(?:\s*\(\s*\d+\s*\))?", re.I)


def quoted(name: str) -> str:
    """A table or column name exactly as given, quoted: Event -> "Event", audit.Log -> "audit"."Log"."""
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


@dataclass
class PgMeasurement(Measurement):
    shared_hit_blocks: int = 0
    shared_read_blocks: int = 0
    temp_blocks: int = 0                  # temp blocks read + written: a sort or hash that spilled to disk
    rows_removed: int = 0                 # rows fetched and then thrown away by a filter or recheck
    local_blocks: int = 0                 # local buffers (temporary tables) hit + read
    planning_ms: float = 0.0
    execution_ms: float = 0.0
    node_types: list[str] = field(default_factory=list)      # distinct scan node types, e.g. ["Index Only Scan", "Seq Scan"]
    scans: list[dict] = field(default_factory=list)          # every scan node: node, relation, index, rows, removed, loops, cond, filter
    block_size: int = 8192


_DOLLAR_TAG = re.compile(r"\$([A-Za-z_]\w*)?\$")


def open_quote(script: str) -> bool:
    """Whether the SQL text ends inside a quoted string, a quoted identifier, a dollar-quoted body or a block comment
    (what psql would wait on for more input). Line comments and psql's backslash lines outside quotes are skipped."""
    i, n = 0, len(script or "")
    s = script or ""
    while i < n:
        c = s[i]
        if c == "-" and s.startswith("--", i):
            j = s.find("\n", i)
            i = n if j < 0 else j + 1
        elif c == "/" and s.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if s.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif s.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                return True
        elif c in ("'", '"'):
            j = i + 1
            while True:
                j = s.find(c, j)
                if j < 0:
                    return True
                if s.startswith(c * 2, j):
                    j += 2
                    continue
                break
            i = j + 1
        elif c == "$":
            m = _DOLLAR_TAG.match(s, i)
            if m and (i == 0 or not (s[i - 1].isalnum() or s[i - 1] == "_")):
                j = s.find(m.group(0), m.end())
                if j < 0:
                    return True
                i = j + len(m.group(0))
            else:
                i += 1
        else:
            nxt = _SPECIAL.search(s, i + 1)
            i = nxt.start() if nxt else n
    return False


_SPECIAL = re.compile(r"[-/'\"$]")


SESSION_ERROR = re.compile(r"^(?:psql:<stdin>:\d+:\s*)?ERROR:", re.M)
SET_STATEMENT = re.compile(r"^\s*SET\s", re.I)


def one_statement(script: str) -> bool:
    """One statement, after SET statements, and no psql command: its error can be read without ending the session."""
    if len(script) > 20_000 or "\\" in script:
        return False
    try:
        parts = [p for p in split_statements(script) if p.strip()]
    except Exception:       # noqa: BLE001 -- not sure what it is: a session of its own, as before
        return False
    return bool(parts) and all(SET_STATEMENT.match(p) for p in parts[:-1])


def render_params(sql: str, params: dict | None) -> str:
    """{name:type} -> CAST('value' AS type). A parameter with no value is left as written, so the server names it in its error."""
    params = params or {}

    def one(m: re.Match) -> str:
        name, typ = m.group(1), m.group(2)
        if name not in params:
            return m.group(0)
        value = params[name]
        if value is None or str(value).upper() == "NULL":
            return f"CAST(NULL AS {typ})" if typ else "NULL"
        lit = "'" + str(value).replace("'", "''") + "'"
        return f"CAST({lit} AS {typ.strip()})" if typ else lit
    return PARAM.sub(one, sql)


def _total(node: dict, key: str) -> float:
    return float(node.get(key) or 0) * float(node.get("Actual Loops") or 0)


def walk_plan(node: dict, scans: list[dict], extra: dict) -> None:
    kind = node.get("Node Type", "")
    if kind in SCAN_NODES:
        returned = _total(node, "Actual Rows")
        removed = _total(node, "Rows Removed by Filter") + _total(node, "Rows Removed by Index Recheck")
        scans.append({
            "node": kind, "relation": node.get("Relation Name", ""), "index": node.get("Index Name", ""),
            "rows": int(round(returned + removed)), "returned": int(round(returned)), "removed": int(round(removed)),
            "loops": int(node.get("Actual Loops") or 0), "heap_fetches": int(_total(node, "Heap Fetches")),
            "cond": str(node.get("Index Cond") or node.get("Recheck Cond") or "")[:200], "filter": str(node.get("Filter") or "")[:200],
        })
    if kind == "Bitmap Index Scan":
        extra.setdefault("bitmap_indexes", []).append(node.get("Index Name", ""))
    # sort and hash memory of the plan nodes (Hash, HashAggregate, Memoize: Peak Memory Usage; a Sort in memory; PostgreSQL
    # 17's WindowAgg, Material and CTE Scan: Maximum Storage in memory). What went to disk is counted apart (spill_kb).
    extra["memory_kb"] = extra.get("memory_kb", 0) + int(node.get("Peak Memory Usage") or 0) + (
        int(node.get("Sort Space Used") or 0) if node.get("Sort Space Type") == "Memory" else 0) + (
        int(node.get("Maximum Storage") or 0) if node.get("Storage Type") == "Memory" else 0)
    extra["spill_kb"] = extra.get("spill_kb", 0) + int(node.get("Disk Usage") or 0) + (
        int(node.get("Sort Space Used") or 0) if node.get("Sort Space Type") == "Disk" else 0) + (
        int(node.get("Maximum Storage") or 0) if node.get("Storage Type") == "Disk" else 0)
    for child in node.get("Plans") or []:
        walk_plan(child, scans, extra)


def plan_text(node: dict, depth: int = 0) -> str:
    """A compact, stable text plan: one line per node with what it read."""
    bits = [node.get("Node Type", "?")]
    if node.get("Index Name"):
        bits.append(f"using {node['Index Name']}")
    if node.get("Relation Name"):
        bits.append(f"on {node['Relation Name']}")
    loops = int(node.get("Actual Loops") or 0)
    facts = [f"rows={float(node.get('Actual Rows') or 0):g}" + (f" x{loops}" if loops != 1 else "")]
    for key, label in (("Rows Removed by Filter", "removed"), ("Rows Removed by Index Recheck", "rechecked"), ("Heap Fetches", "heap fetches")):
        if node.get(key):
            facts.append(f"{label}={float(node[key]):g}")
    buffers = int(node.get("Shared Hit Blocks") or 0) + int(node.get("Shared Read Blocks") or 0)
    if buffers:
        facts.append(f"buffers={buffers}")
    if node.get("Sort Method"):
        facts.append(f"{node['Sort Method']} {node.get('Sort Space Used', 0)}kB {str(node.get('Sort Space Type', '')).lower()}")
    line = "  " * depth + ("-> " if depth else "") + " ".join(bits) + "  (" + ", ".join(facts) + ")"
    for key in ("Index Cond", "Recheck Cond", "Filter", "Join Filter", "Hash Cond", "Merge Cond", "Sort Key", "Group Key"):
        if node.get(key):
            value = node[key] if isinstance(node[key], str) else ", ".join(map(str, node[key]))
            line += "\n" + "  " * (depth + 2) + f"{key}: {value[:240]}"
    return "\n".join([line] + [plan_text(c, depth + 1) for c in node.get("Plans") or []])


VACUUM_RE = re.compile(r"^\s*VACUUM\b", re.I | re.M)


class PostgresSandbox:
    engine = "postgres"
    label = "PostgreSQL"
    copy_kinds = ("column_type", "partitioning")       # variants that copy the whole table once

    @property
    def activity(self):
        """Seconds of this sandbox's scripts by kind (engines/base.Activity), for bench.json `timing.statements`."""
        from .base import Activity
        got = self.__dict__.get("_activity")
        if got is None:
            got = self.__dict__["_activity"] = Activity()
        return got
    # A baseline that touches no more than this is already cheap: one index descent is 3 to 5 pages,
    # so "reads 60% of the bytes" down there is noise. Both must hold for the floor to apply.
    floor_bytes = 16 * 8192
    pages_decide = True      # buffer pages touched are the cost; rows scanned are stated beside them (bench.verdict)
    floor_rows = 200

    def __init__(self, version: str, name: str | None = None, runtime: str | None = None):
        self.version = version
        self.runtime = runtime or find_runtime()
        self.name = name or f"codecop-pg-{uuid.uuid4().hex[:8]}"
        self.database = "postgres"
        self.stripped: list[str] = []                   # everything left out, as "<table>: <what>"
        self._deferred: dict[str, list[str]] = {}       # table -> index statements to run after the load
        self._notes: dict[str, list[str]] = {}
        self._meta: dict[str, dict[str, dict]] = {}
        self._before: set[tuple[str, str]] | None = None
        self._tried: set[str] = set()
        self.block_size = 8192
        self._real: dict[str, str] = {}                 # a table's name without quotes, lower case -> its name as created
        self._checks: dict[str, list[str]] = {}         # table -> the CHECK expressions its definition declares
        self._load_notes: dict[str, list[str]] = {}     # table -> what the generator changed to respect the definition
        self._maps: dict[tuple, dict] = {}              # a parent's key and shared columns -> its lookup tables
        self.clock: str | None = None                   # the instant now() stands for in measured queries (freeze_clock)
        self.max_relation_parents = 5_000_000           # setting bench.max_relation_parents: parent keys a relation chooses among

    # ---- lifecycle ------------------------------------------------------
    def start(self, timeout_s: int = 120) -> None:
        import os as _os
        # a busy host (disk wait) can take longer to start a server: CODECOP_SANDBOX_START_TIMEOUT_S raises the wait
        timeout_s = int(_os.environ.get("CODECOP_SANDBOX_START_TIMEOUT_S") or timeout_s)
        image = f"{IMAGE}:{self.version}"
        from .base import reap_orphans, sandbox_run_args, start_container
        self.reaped = reap_orphans(self.runtime)       # sandboxes of runs that were killed: their disk comes back first
        cmd = [self.runtime, "run", "-d", "--name", self.name, *sandbox_run_args(self.runtime, self.name, "/var/lib/postgresql/data", image),
               "--shm-size", "1g",
               "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image,
               # durability off: the data is disposable and loads are several times faster. None of these change a plan.
               # max_wal_size: the log a load leaves behind is disk the tables can not use. A large one beside a table
               # sized to the free disk can fill the disk; with fsync off a checkpoint every 2GB costs little.
               "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off", "-c", "max_wal_size=2GB",
               "-c", "checkpoint_timeout=30min", "-c", "shared_buffers=512MB", "-c", "maintenance_work_mem=512MB",
               "-c", "listen_addresses=localhost", "-c", "autovacuum=off"]
        proc = start_container(cmd)          # with the caps (engines/base.limit_args); without an I/O cap the runtime refuses
        if proc.returncode != 0:
            self.stop()
            raise SandboxError(f"Could not start {image}: {proc.stderr.strip()[:400]}")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            # the image first runs a temporary server on the socket only; TCP on localhost answers once the real one is up
            ready = subprocess.run([self.runtime, "exec", self.name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"], capture_output=True)
            if ready.returncode == 0:
                try:
                    if self._psql("SELECT 1").strip() == "1":
                        self.block_size = int(self._psql("SHOW block_size").strip() or 8192)
                        return
                except SandboxError:
                    pass
            time.sleep(0.5)
        logs = subprocess.run([self.runtime, "logs", "--tail", "5", self.name], capture_output=True, text=True)
        self.stop()
        raise SandboxError(f"Postgres {self.version} did not become ready in {timeout_s}s. {(logs.stderr or logs.stdout).strip()[-300:]}")

    def stop(self) -> None:
        from .base import remove_sandbox
        self._session_close()
        remove_sandbox(self.runtime, self.name)     # the container, its anonymous volumes and its data volume

    def _answers(self) -> bool:
        try:
            return self._psql("SELECT 1", timeout=10).strip() == "1"
        except SandboxError:
            return False

    def revive(self, timeout_s: int = 90) -> str:
        """After a lost connection: wait out crash recovery, or start the container again if it stopped. The data is still there.

        Returns why it had stopped ('' when it was still running). Raises SandboxError when it does not come back.
        A backend killed for memory makes the postmaster restart itself, so the container is usually still up
        and only needs a few seconds; a stopped container is started again with the same data volume."""
        if self._answers():
            return ""
        state = subprocess.run([self.runtime, "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}", self.name],
                               capture_output=True, text=True).stdout.split()
        running = state[:1] == ["true"]
        if running:
            why = "a server process crashed and the server recovered"
        else:
            why = "out of memory" if state[2:] == ["true"] or state[1:2] == ["137"] else f"exit code {state[1]}" if len(state) > 1 else "unknown"
            subprocess.run([self.runtime, "start", self.name], capture_output=True)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._answers():
                return why
            time.sleep(0.5)
        raise SandboxError(f"The sandbox server stopped ({why}) and did not start again.")

    def __enter__(self) -> "PostgresSandbox":
        from .base import StopOnSignal
        self._signals = StopOnSignal().__enter__()   # SIGTERM ends the run through __exit__, not around it
        try:
            self.start()
        except BaseException:
            self.stop()
            self._signals.__exit__()
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            if getattr(self, "_signals", None):
                self._signals.__exit__()

    # ---- statements -----------------------------------------------------
    def _psql(self, script: str, timeout: int = 1800) -> str:
        return self._psql_both(script, timeout)[0]

    # One psql process kept open for the run (`[bench] pg_persistent_session`, default on): a `podman exec` costs a noticeable
    # fraction of a second, and a bench sends thousands of scripts: on a large repository most of its time.
    # Each script still behaves as in a session of its own: the script stops at its first error (ON_ERROR_STOP, which ends
    # the process; the next script starts a new one), and after it every setting, temporary table and prepared statement
    # is discarded (DISCARD ALL) and the output reset. What is measured is the server's own figures (EXPLAIN ANALYZE,
    # log_statement_stats, the WAL position): the client round trip it saves was never part of them.
    persistent: bool = True

    def _session_start(self):
        import queue
        import threading
        cmd = [self.runtime, "exec", "-i", self.name, "psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", self.database]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        qo: queue.Queue = queue.Queue()
        qe: queue.Queue = queue.Queue()

        def pump(stream, q):
            for line in stream:
                q.put(line)
            q.put(None)
        threading.Thread(target=pump, args=(proc.stdout, qo), daemon=True).start()
        threading.Thread(target=pump, args=(proc.stderr, qe), daemon=True).start()
        self._sess = (proc, qo, qe)
        return self._sess

    def _session_close(self) -> None:
        sess, self._sess = getattr(self, "_sess", None), None
        if sess is not None:
            try:
                sess[0].stdin.close()
            except Exception:       # noqa: BLE001
                pass
            try:
                sess[0].kill()
                sess[0].wait(5)
            except Exception:       # noqa: BLE001
                pass

    def _session_run(self, script: str, timeout: int, keep_on_error: bool = False) -> tuple[str, str]:
        """`keep_on_error`: the script is one statement (after SETs): it runs with ON_ERROR_STOP off, and its error is read
        from the server's message, so the session is kept instead of ended (a new session is a `podman exec` of its own)."""
        import queue
        lock = getattr(self, "_sess_lock", None)
        if lock is None:
            import threading
            lock = self._sess_lock = threading.Lock()
        with lock:
            sess = getattr(self, "_sess", None)
            if sess is None or sess[0].poll() is not None:
                sess = self._session_start()
            proc, qo, qe = sess
            token = f"codecop-end-{uuid.uuid4().hex}"
            # `;` first: a script whose last statement has no semicolon runs it, as psql does at the end of its input. Then
            # `\r`: a statement psql still holds as unfinished (more `(` than `)`: psql does not end a statement on a `;`
            # inside parentheses) is dropped, else every later script of the session is appended to it and never runs
            tail = (f"\n;\n\\r\n\\set ON_ERROR_STOP 0\nROLLBACK;\nDISCARD ALL;\n\\set ON_ERROR_STOP 1\n\\o\n\\echo {token}\n\\warn {token}\n")
            head = "\\set ON_ERROR_STOP 0\n" if keep_on_error else ""
            try:
                proc.stdin.write(head + script.rstrip("\n") + tail)
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._session_close()           # the server or the container went away between scripts: a new session
                proc, qo, qe = self._session_start()
                proc.stdin.write(head + script.rstrip("\n") + tail)
                proc.stdin.flush()
            deadline = time.monotonic() + timeout
            out: list[str] = []
            err: list[str] = []
            ended = False
            try:
                for q, acc in ((qo, out), (qe, err)):
                    while True:
                        line = q.get(timeout=max(deadline - time.monotonic(), 0.01))
                        if line is None:
                            ended = True
                            break
                        if line.strip() == token:
                            break
                        acc.append(line)
                    if ended:
                        break
            except queue.Empty:
                self._session_close()
                raise QueryError(f"statement did not finish within {timeout}s")
            if ended:
                # the script stopped at an error (psql exits on it) or the connection was lost: as a session of its own did
                while True:
                    try:
                        line = qe.get(timeout=5)
                    except queue.Empty:
                        break
                    if line is None:
                        break
                    if line.strip() != token:
                        err.append(line)
                try:
                    code = proc.wait(10)
                except subprocess.TimeoutExpired:
                    code = -1
                self._session_close()
                message = re.sub(r"^psql:<stdin>:\d+:\s*", "", "".join(err).strip(), flags=re.M)
                if code == 3 or "ERROR:" in message:
                    raise QueryError(message[:1500])
                raise SandboxError(f"Sandbox not reachable: {message[:400]}")
            text = "".join(err)
            text = re.sub(r"^(?:psql:<stdin>:\d+:\s*)?WARNING:\s+there is no transaction in progress\n?", "", text, flags=re.M)
            if keep_on_error and SESSION_ERROR.search(text):
                # the statement failed and the session goes on: the same error a session of its own would have raised
                raise QueryError(re.sub(r"^psql:<stdin>:\d+:\s*", "", text.strip(), flags=re.M)[:1500])
            return "".join(out), text

    def _psql_both(self, script: str, timeout: int = 1800) -> tuple[str, str]:
        """(stdout, stderr) of one psql session. The server's LOG messages (log_statement_stats) arrive on stderr."""
        if VACUUM_RE.search(script) and not script.lstrip().upper().startswith("CHECKPOINT"):
            # A VACUUM right after the rows were written marked their pages all-visible or not by luck: with
            # synchronous_commit and fsync off, the commits are not yet flushed and VACUUM may not set the hint bits
            # it needs (measured: 0, 616 or all of 1,870 pages for the same table and script; a CHECKPOINT first, all of
            # them every time). The visibility map decides index-only scans (heap fetches) and plans: verdicts of index
            # variants flipped between runs. A CHECKPOINT first makes it the same every run.
            script = "CHECKPOINT;\n" + script
        from .base import statement_kind
        began = time.monotonic()
        out = self._psql_run(script, timeout)
        self.activity.add(statement_kind(script), began, time.monotonic())
        return out

    def _psql_run(self, script: str, timeout: int) -> tuple[str, str]:
        if PSQL_WAITS.search(script):
            # a repository's string can hold a psql command (a sampler's `\watch 1`): psql would repeat it until the timeout
            raise QueryError("the statement holds a psql command that repeats or waits for input (\\watch, \\prompt): not SQL")
        if self.persistent and not open_quote(script):
            # (a script that leaves a quote open would swallow the session's end marker: psql waits for the rest of the
            # string until the timeout, 30 minutes. Run on its own, psql reaches the end of its input and says so.)
            return self._session_run(script, timeout, keep_on_error=one_statement(script))
        cmd = [self.runtime, "exec", "-i", self.name, "psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", self.database]
        try:
            proc = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise QueryError(f"statement did not finish within {timeout}s") from e
        if proc.returncode != 0:
            message = re.sub(r"^psql:<stdin>:\d+:\s*", "", proc.stderr.strip(), flags=re.M)
            if proc.returncode == 3 or "ERROR:" in message:
                raise QueryError(message[:1500])
            raise SandboxError(f"Sandbox not reachable: {message[:400]}")
        return proc.stdout, proc.stderr

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> str:
        prefix = "".join(f"SET {k} = {v};\n" for k, v in (settings or {}).items())
        return self._psql(prefix + render_params(sql.strip().rstrip(";"), params) + ";")

    def rows(self, sql: str, params: dict | None = None) -> list[dict]:
        # under the query time limit: callers pass statements built from the project's SQL (a write's rows, the parts of a
        # statement that returns nothing), and one with tables joined without a condition can otherwise run for hours
        text = self._psql(f"SET statement_timeout = '{int(self.statement_timeout_s * 1000)}ms';\n"
                          f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({render_params(sql.strip().rstrip(';'), params)}) t;")
        return json.loads(text) if text.strip() else []

    def server_version(self) -> str:
        return self._psql("SHOW server_version").strip().split()[0]

    def _try(self, sql: str) -> str:
        """Run a statement; return the server's error text, or "" when it worked."""
        try:
            self._psql(sql.strip().rstrip(";") + ";")
            return ""
        except QueryError as e:
            return str(e)

    def _extension(self, name: str) -> bool:
        return not self._try(f'CREATE EXTENSION IF NOT EXISTS "{name}" CASCADE')

    def _note(self, table: str, text: str) -> None:
        self._notes.setdefault(table, [])
        if text not in self._notes[table]:
            self._notes[table].append(text)
        self.stripped.append(f"{table}: {text}")

    # ---- tables ---------------------------------------------------------
    def _repair(self, stmt: str, error: str, table: str) -> str | None:
        """One fix for a statement the bare server rejected, or None when there is nothing to try.

        Installs the extension when the image ships it; otherwise rewrites the statement and records what was lost."""
        m = re.search(r'type "?([\w.]+)"? does not exist', error)
        if m:
            typ = m.group(1).split(".")[-1]
            ext = TYPE_EXTENSION.get(typ.lower())
            if ext and self._extension(ext):
                return stmt
            new = re.sub(rf'(?<![\w.])(?:\w+\.)?"?{re.escape(typ)}"?(?:\s*\([^)]*\))?(?=\s*(?:\[\]|,|\)|\s|$))', "text", stmt, flags=re.I)
            if new != stmt:
                self._note(table, f"type {typ} not available{' (extension ' + ext + ' not installed)' if ext else ''}: stored as text")
                return new
            return None
        m = re.search(r"function ([\w.]+)\(.*?\) does not exist", error)
        if m:
            fn = m.group(1).split(".")[-1]
            ext = FUNCTION_EXTENSION.get(fn.lower())
            if ext and self._extension(ext):
                return stmt
            new = re.sub(rf"\s+DEFAULT\s+\(?(?:\w+\.)?{re.escape(fn)}\s*\([^)]*\)\)?(?:::\w+)?", "", stmt, flags=re.I)
            if new != stmt:
                self._note(table, f"default {fn}() not available{' (extension ' + ext + ' not installed)' if ext else ''}: default left out")
                return new
            return None
        m = re.search(r'operator class "([\w.]+)" does not exist', error)
        if m:
            ext = OPCLASS_EXTENSION.get(m.group(1).lower())
            return stmt if ext and self._extension(ext) else None
        if re.search(r"has no default operator class for access method \"gin\"", error):
            if "btree_gin" in self._tried:
                return None
            self._tried.add("btree_gin")
            return stmt if self._extension("btree_gin") else None
        m = re.search(r'relation "([\w.]+)" does not exist', error)
        if m and re.search(r"nextval\(", stmt, re.I):
            new = re.sub(r"\s+DEFAULT\s+nextval\([^)]*\)(?:::\w+)?", "", stmt, flags=re.I)
            if new != stmt:
                self._note(table, f"sequence {m.group(1)} not defined: default left out")
                return new
        m = re.search(r'collation "([^"]+)"', error)
        if m:
            new = re.sub(r'\s+COLLATE\s+(?:"[^"]+"|\S+)', "", stmt, flags=re.I)
            if new != stmt:
                self._note(table, f"collation {m.group(1)} not available: default collation used")
                return new
        m = re.search(r'tablespace "([^"]+)" does not exist', error)
        if m:
            new = re.sub(r"\s+(?:USING\s+INDEX\s+)?TABLESPACE\s+\S+", "", stmt, flags=re.I)
            return new if new != stmt else None
        m = re.search(r'schema "([^"]+)" does not exist', error)
        if m and not self._try(f'CREATE SCHEMA IF NOT EXISTS "{m.group(1)}"'):
            return stmt
        return None

    def _run_ddl(self, stmt: str, table: str) -> str:
        """Run one DDL statement, repairing it while a repair exists. Returns "" or the last error."""
        for _ in range(12):
            error = self._try(stmt)
            if not error:
                return ""
            fixed = self._repair(stmt, error, table)
            if fixed is None:
                return error
            stmt = fixed
        return error

    def create_table(self, definition: dict | str) -> list[str]:
        """Drop and rebuild one table from the agent's definition: CREATE TABLE plus its indexes, `;`-separated.

        Unique indexes are built now (they deduplicate the load); the others are kept for finish_table, after the data is in.
        Returns what was stripped."""
        if isinstance(definition, str):
            definition = {"name": parse_table(split_statements(definition)[0]).name, "create_sql": definition}
        name = self._register(definition)
        self._notes[name], self._deferred[name] = [], []
        self._checks[name] = [c["expr"] for c in check_constraints(definition["create_sql"])
                              if c["table"].split(".")[-1].lower() == name.split(".")[-1].lower()]
        if "." in name:
            self._psql(f'CREATE SCHEMA IF NOT EXISTS "{name.split(".")[0]}";')
        self._psql(f"DROP TABLE IF EXISTS {self._q(name)} CASCADE;")
        created = False
        for stmt in split_statements(definition["create_sql"]):
            kind = statement_kind(stmt)
            head = re.sub(r"\s+", " ", stmt[:70])
            if kind == "comment":
                continue
            if kind == "extension":
                ext = re.search(r'EXTENSION\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([\w-]+)"?', stmt, re.I)
                if ext and not self._extension(ext.group(1)):
                    self._note(name, f"extension {ext.group(1)} not installed in the sandbox image")
            elif kind in ("schema", "type", "sequence", "function"):    # a function: a LANGUAGE sql one of the repository (definitions.complete)
                error = self._try(stmt)
                if error and "already exists" not in error:
                    self._note(name, f"could not run `{head}`: {error.splitlines()[0][:160]}")
            elif kind == "table":
                stmt, notes = strip_constraints(stmt)
                for n in notes:
                    self._note(name, n)
                stmt = re.sub(r"^(\s*CREATE\s+)(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?", r"\1TABLE IF NOT EXISTS ", stmt, count=1, flags=re.I)
                error = self._run_ddl(stmt, name)
                if error:
                    raise QueryError(error)
                created = True
            elif kind == "unique_index":
                error = self._run_ddl(re.sub(r"\bCONCURRENTLY\s+", "", stmt, count=1, flags=re.I), name)
                if error:
                    self._note(name, f"index left out (`{head}`): {error.splitlines()[0][:160]}")
            elif kind == "index":
                self._deferred[name].append(re.sub(r"\bCONCURRENTLY\s+", "", stmt, count=1, flags=re.I))
            elif kind == "alter":
                if re.search(r"\bFOREIGN\s+KEY\b|\bCHECK\s*\(|\bROW\s+LEVEL\s+SECURITY\b|\bOWNER\s+TO\b|\bVALIDATE\s+CONSTRAINT\b", stmt, re.I):
                    self._note(name, f"left out `{head}`")
                elif (error := self._run_ddl(stmt, name)):
                    self._note(name, f"could not run `{head}`: {error.splitlines()[0][:160]}")
            else:
                self._note(name, f"left out `{head}` (not a table, index or type)")
        if not created:
            raise QueryError(f"no CREATE TABLE statement for {name} in its definition")
        # a partitioned table with no partition rejects every row
        partitioned = self._psql(
            f"SELECT c.relkind = 'p' AND NOT EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhparent = c.oid) "
            f"FROM pg_class c WHERE c.oid = '{self._q(name)}'::regclass;").strip()
        if partitioned == "t":
            self._psql(f"CREATE TABLE {quoted(name + '_codecop_default')} PARTITION OF {self._q(name)} DEFAULT;")
            self._note(name, "no partitions defined: one DEFAULT partition holds all rows, so partition pruning cannot show")
        return list(self._notes[name])

    # ---- names ----------------------------------------------------------
    # A definition's name reaches the sandbox without its quotes ("Event" arrives as Event), and Postgres folds an
    # unquoted name to lower case. The name as the CREATE TABLE statement wrote it is the table's name: it is read
    # from the definition once and used, quoted, in every statement the sandbox writes.
    def _register(self, definition: dict) -> str:
        given = definition["name"].replace('"', "")
        want = given.split(".")[-1].lower()
        real = None
        for stmt in split_statements(definition.get("create_sql") or ""):
            if statement_kind(stmt) == "table":
                t = parse_table(stmt)
                if t and not t.partition_of and t.name.split(".")[-1].lower() == want:
                    real = t.name
                    break
        real = real or unquote(definition["name"])
        if real.startswith("public."):
            real = real[len("public."):] if "." not in given else real
        for key in {given.lower(), real.lower(), real.split(".")[-1].lower(), "public." + real.split(".")[-1].lower()}:
            self._real[key] = real
        return real

    def _name(self, name: str) -> str:
        """The table's name as it was created (see _register); a name the sandbox was never given is read as SQL writes it."""
        return self._real.get(name.replace('"', "").lower()) or unquote(name)

    def _q(self, name: str) -> str:
        return quoted(self._name(name))

    def column_types(self, name: str) -> dict[str, str]:
        name = self._name(name)
        cols = self.rows(
            "SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull AS notnull, a.atthasdef AS has_default, "
            "a.attidentity <> '' AS identity, a.attgenerated <> '' AS generated, "
            "(SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d WHERE d.adrelid = a.attrelid AND d.adnum = a.attnum) AS default, "
            "EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = a.attrelid AND i.indisunique AND i.indnkeyatts = 1 AND i.indkey[0] = a.attnum "
            "AND i.indpred IS NULL AND i.indexprs IS NULL) AS unique_alone, "
            "(SELECT json_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_enum e WHERE e.enumtypid = a.atttypid) AS enum "
            f"FROM pg_attribute a WHERE a.attrelid = '{self._q(name)}'::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum")
        self._meta[name] = {c["name"]: c for c in cols}
        return {c["name"]: c["type"] for c in cols}

    def insert_statements(self, name: str, rows: int, columns: list[dict], types: dict[str, str], *,
                          fixtures: list[dict] | None = None, placed: dict | None = None,
                          relations: list[dict] | None = None) -> list[str]:
        from ..datagen_postgres import insert_statements
        name = self._name(name)
        from ..datagen import REALISM
        domains: dict[str, list[dict]] = {}
        for expr in self._checks.get(name) or []:
            d = check_domain(expr)
            if d and d["column"] in types:
                domains.setdefault(d["column"], []).append(d)
        notes: list[str] = []
        out = insert_statements(name, rows, columns, types, fixtures=fixtures, placed=placed, meta=self._meta.get(name),
                                realism=tuple(getattr(self, "realism", REALISM)), relations=relations, domains=domains, notes=notes)
        self._load_notes[name] = notes
        return out

    def load(self, name: str, statements: list[str]) -> None:
        """Run a table's generated INSERTs. A profile expression that calls an integer function with the row number
        (a bigint: `repeat(md5(...), number % 4)`) is given the overload it needs and the statement is run again."""
        name = self._name(name)
        for stmt in statements:
            for _ in range(8):
                try:
                    self._psql(stmt.strip().rstrip(";") + ";")
                    break
                except QueryError as e:
                    if not self._overload(str(e), name):
                        raise

    def _overload(self, error: str, table: str) -> bool:
        """`function f(text, bigint) does not exist`: when pg_catalog has f(text, integer), make public.f(text, bigint)
        that casts and calls it. True when a function was made. `number` is a bigint so that products of it do not
        overflow, and the built-in text functions (repeat, lpad, left, substr, chr) take an integer."""
        m = re.search(r"function ((?:\w+\.)?\w+)\(([^)]*)\) does not exist", error)
        if not m or "bigint" not in m.group(2):
            return False
        fn = m.group(1).split(".")[-1]
        args = [a.strip() for a in m.group(2).split(",")]
        if f"{fn}({', '.join(args)})" in self._tried:
            return False
        self._tried.add(f"{fn}({', '.join(args)})")
        found = self.rows(
            "SELECT oidvectortypes(p.proargtypes) AS args, pg_get_function_result(p.oid) AS result FROM pg_proc p "
            f"WHERE p.proname = '{fn}' AND p.pronamespace = 'pg_catalog'::regnamespace AND p.pronargs = {len(args)} "
            "AND p.prokind = 'f' AND NOT p.proretset")
        for cand in found:
            theirs = [a.strip() for a in cand["args"].split(",")]
            if all(a == b or (a == "bigint" and b == "integer") or a == "unknown" for a, b in zip(args, theirs)):
                mine = [b if a == "unknown" else a for a, b in zip(args, theirs)]
                call = ", ".join(f"${i + 1}::integer" if a == "bigint" and b == "integer" else f"${i + 1}"
                                 for i, (a, b) in enumerate(zip(args, theirs)))
                if self._try(f"CREATE OR REPLACE FUNCTION public.{fn}({', '.join(mine)}) RETURNS {cand['result']} LANGUAGE sql IMMUTABLE "
                             f"AS $codecop$ SELECT pg_catalog.{fn}({call}) $codecop$"):
                    return False
                self._note(table, f"{fn}({', '.join(args)}): the profile passes the row number (a bigint) where {fn} takes an integer; "
                                  "the sandbox casts it")
                return True
        return False

    # ---- relations (relations.py) ---------------------------------------
    def relation_maps(self, name: str, relations: list[dict]) -> list[dict]:
        """Prepare this table's relations against its loaded parents: one lookup table of the parent's keys per relation.

        Returns the relations as datagen_postgres wants them ({column, group, same, map, counts, total, skewed}) with
        the relation itself under `relation`. A relation whose parent holds no rows is returned with `total` 0 and is
        not applied."""
        out = []
        for rel in relations:
            parent, key = self._name(rel["parent"]), rel["parent_column"]
            shared = [s["parent_column"] for s in rel.get("same_as_parent") or []]
            mark = (parent, key, tuple(shared))
            if mark not in self._maps:
                n = len(self._maps) + 1
                table = f"codecop_rel_{n}"
                extra = "".join(f", ({quoted(c)})::text AS {'x' if i == 0 else f'd{i}'}" for i, c in enumerate(shared))
                names = "".join(f", {'x' if i == 0 else f'd{i}'}" for i in range(len(shared)))
                group = "x" if shared else "NULL::text"
                self._psql(
                    f"DROP TABLE IF EXISTS {table}, {table}_n;\n"
                    f"CREATE UNLOGGED TABLE {table} AS SELECT (row_number() OVER (ORDER BY k)) - 1 AS rn, k{names}, "
                    f"(row_number() OVER (PARTITION BY {group} ORDER BY k)) - 1 AS grn FROM ("
                    f"SELECT DISTINCT ON (({quoted(key)})::text) ({quoted(key)})::text AS k{extra} FROM {quoted(parent)} "
                    f"WHERE {quoted(key)} IS NOT NULL ORDER BY ({quoted(key)})::text LIMIT {int(self.max_relation_parents)}) s;\n"
                    f"CREATE INDEX ON {table} (rn);\nCREATE UNIQUE INDEX ON {table} (k);\n"
                    + (f"CREATE INDEX ON {table} (x, grn);\nCREATE UNLOGGED TABLE {table}_n AS SELECT x, count(*) AS n FROM {table} "
                       f"WHERE x IS NOT NULL GROUP BY x;\nCREATE UNIQUE INDEX ON {table}_n (x);\nANALYZE {table}_n;\n" if shared else "")
                    + f"ANALYZE {table};")
                total = int(self._psql(f"SELECT count(*) FROM {table};").strip() or 0)
                self._maps[mark] = {"map": table, "counts": f"{table}_n" if shared else "", "total": total}
            m = self._maps[mark]
            same = [(s["column"], "x" if i == 0 else f"d{i}") for i, s in enumerate(rel.get("same_as_parent") or [])]
            out.append({"relation": rel, "column": rel["column"], "group": same[0][0] if same else None, "same": same,
                        "skewed": rel.get("distribution") == "skewed", **m})
        return out

    def relation_check(self, name: str, prepared: list[dict]) -> list[dict]:
        """Count, in the loaded table, the rows that break each relation: a key with no parent row, a shared column
        that differs from the parent's. Both are 0 when the relation was applied."""
        out = []
        for p in prepared:
            fk = quoted(p["column"])
            differs = " OR ".join(f"(c.{quoted(col)})::text IS DISTINCT FROM m.{mc}" for col, mc in p["same"]) or "false"
            row = self.rows(f"SELECT count(*) FILTER (WHERE m.k IS NULL) AS orphans, count(*) FILTER (WHERE m.k IS NOT NULL AND ({differs})) "
                            f"AS mismatched, count(*) AS checked FROM {self._q(name)} c LEFT JOIN {p['map']} m ON m.k = (c.{fk})::text "
                            f"WHERE c.{fk} IS NOT NULL")[0]
            out.append({"orphans": int(row["orphans"]), "mismatched": int(row["mismatched"]), "checked": int(row["checked"]),
                        "parents": p["total"]})
        return out

    def drop_relation_maps(self) -> None:
        for m in self._maps.values():
            self._try(f"DROP TABLE IF EXISTS {m['map']}, {m['map']}_n")
        self._maps = {}

    def check_violations(self, name: str) -> list[dict]:
        """Every CHECK the definition declares, with the number of loaded rows that break it. The constraints are not
        on the sandbox table (a row that broke one would fail the whole load); this says how far the data respects them."""
        out = []
        for expr in self._checks.get(self._name(name)) or []:
            rec = {"check": expr[:300], "generated_for": bool(check_domain(expr))}
            try:
                rec["violations"] = int(self._psql(f"SELECT count(*) FROM {self._q(name)} WHERE NOT ({expr});").strip() or 0)
            except QueryError as e:
                rec["error"] = str(e).splitlines()[0][:200]
            out.append(rec)
        return out

    def finish_table(self, definition: dict) -> dict:
        """After the load: build the remaining indexes, then VACUUM ANALYZE so plans see real statistics and a visibility map."""
        name = self._name(definition["name"])
        built = 0
        for stmt in self._deferred.pop(name, []):
            error = self._run_ddl(stmt, name)
            if error:
                head = re.sub(r"\s+", " ", stmt[:70])
                self._note(name, f"index left out (`{head}`): {error.splitlines()[0][:160]}")
            else:
                built += 1
        self._psql(f"VACUUM (ANALYZE) {self._q(name)};")
        # The sandbox runs without fsync and with asynchronous commit. A checkpoint puts the loaded
        # table on disk, so a server that a later query takes down comes back with its data.
        self._psql("CHECKPOINT;")
        out: dict = {"indexes_built_after_load": built}
        if self._notes.get(name):
            out["stripped"] = list(self._notes[name])
        # an index the definition has and the sandbox table does not: a variant that adds it back would "win"
        missing = [n for n in self._notes.get(name) or [] if n.startswith("index left out")]
        if missing:
            out["indexes_left_out"] = missing
        if self._load_notes.get(name):
            out["generator_notes"] = list(self._load_notes[name])
        checks = self.check_violations(name)
        if checks:
            out["checks"] = checks
        return out

    def table_stats(self, table: str) -> dict:
        q = self._q(table)
        # a partitioned parent has no storage of its own: add up the tree. A plain table is its own tree.
        tree = f"(SELECT '{q}'::regclass AS relid UNION SELECT relid FROM pg_partition_tree('{q}'::regclass)) parts"
        r = self.rows(
            f"SELECT (SELECT count(*) FROM {q}) AS rows, "
            f"(SELECT coalesce(sum(pg_total_relation_size(relid)), 0) FROM {tree}) AS bytes_on_disk, "
            f"(SELECT coalesce(sum(pg_table_size(relid)), 0) FROM {tree}) AS heap_bytes, "
            f"(SELECT coalesce(sum(pg_indexes_size(relid)), 0) FROM {tree}) AS index_bytes, "
            # counted by the table's oid: building a name from pg_indexes and casting it folds "Event" to event
            f"(SELECT count(*) FROM pg_index WHERE indrelid = '{q}'::regclass) AS indexes")
        return {k: int(v) for k, v in r[0].items()} if r else {}

    def free_bytes(self) -> int:
        if self.persistent:
            # through the kept session (a `podman exec` costs a round trip of its own, about half a second, on every table
            # loaded): the server runs df itself, as the superuser the sandbox connects as
            try:
                text = self._psql("CREATE TEMP TABLE codecop_df (line text);\n"
                                  "COPY codecop_df FROM PROGRAM 'df -Pk /var/lib/postgresql';\n"
                                  "SELECT line FROM codecop_df;\nDROP TABLE codecop_df;")
                return int(text.strip().splitlines()[-1].split()[3]) * 1024
            except (QueryError, IndexError, ValueError):
                pass
        df = subprocess.run([self.runtime, "exec", self.name, "df", "-Pk", "/var/lib/postgresql"], capture_output=True, text=True)
        try:
            return int(df.stdout.strip().splitlines()[-1].split()[3]) * 1024
        except (IndexError, ValueError):
            return 0

    # ---- variants -------------------------------------------------------
    def _relations(self) -> set[tuple[str, str]]:
        text = self._psql(
            "SELECT c.relkind::text || '|' || c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' "
            "AND c.relkind IN ('r', 'p', 'm', 'v', 'i', 'I', 'S') "
            "UNION ALL SELECT 'X|' || s.stxnamespace::regnamespace::text || '.' || quote_ident(s.stxname) FROM pg_statistic_ext s;")
        return {tuple(line.split("|", 1)) for line in text.splitlines() if "|" in line}

    def storage_bytes(self, tables: list[str], setup_sql: list[str]) -> int:
        return int(self._psql("SELECT pg_database_size(current_database());").strip() or 0)

    def apply_setup(self, statements: list[str]) -> None:
        """Run a variant's setup, then refresh statistics on what it touched. Whatever it creates is found by diffing the catalog."""
        self._before = self._relations()
        if not statements:
            return
        for script in statements:
            for stmt in split_statements(script):
                kind = statement_kind(stmt)
                stmt = re.sub(r"\bCONCURRENTLY\s+", "", stmt, count=1, flags=re.I)
                if kind == "extension":
                    ext = re.search(r'EXTENSION\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([\w-]+)"?', stmt, re.I)
                    if ext and not self._extension(ext.group(1)):
                        raise QueryError(f"extension {ext.group(1)} is not installed in the sandbox image")
                    continue
                error = self._run_ddl(stmt, "variant") if kind in ("table", "index", "unique_index", "type") else self._try(stmt)
                if error:
                    raise QueryError(error)
        new = self._relations() - self._before
        fresh = [n for k, n in new if k in ("r", "m")]
        # tables that got a new expression index or new statistics need ANALYZE (statistics on the expression), new tables a
        # visibility map too. A plain column index adds no statistics: ANALYZE again only drew a new random sample, so the
        # variant was planned on other statistics than its baseline (and on a large table it took seconds per index).
        touched = self._psql(
            "SELECT DISTINCT i.indrelid::regclass::text FROM pg_index i WHERE i.indexrelid::regclass::text = ANY(%s) "
            "AND i.indexprs IS NOT NULL "
            "UNION SELECT DISTINCT s.stxrelid::regclass::text FROM pg_statistic_ext s "
            "WHERE s.stxnamespace::regnamespace::text || '.' || quote_ident(s.stxname) = ANY(%s);"
            % (self._array([n for k, n in new if k in ("i", "I")]), self._array([n for k, n in new if k == "X"]))
        ).split("\n") if new else []
        script = "".join(f"VACUUM (ANALYZE) {n};\n" for n in sorted(fresh))
        script += "".join(f"ANALYZE {n};\n" for n in sorted(set(t for t in touched if t.strip()) - set(fresh)))
        script += "".join(f"ANALYZE {n};\n" for k, n in sorted(new) if k == "p")
        if script:
            self._psql(script)

    @staticmethod
    def _array(names: list[str]) -> str:
        return "ARRAY[" + ", ".join("'" + n.replace("'", "''") + "'" for n in names) + "]::text[]"

    def undo_setup(self, statements: list[str]) -> None:
        """Drop everything that exists now and did not before the setup."""
        if self._before is None:
            return
        new = self._relations() - self._before
        self._before = None
        word = {"v": "VIEW", "m": "MATERIALIZED VIEW", "i": "INDEX", "I": "INDEX", "r": "TABLE", "p": "TABLE", "S": "SEQUENCE", "X": "STATISTICS"}
        order = {"X": 0, "v": 1, "m": 2, "i": 3, "I": 3, "p": 4, "r": 5, "S": 6}
        for kind, name in sorted(new, key=lambda kn: order.get(kn[0], 9)):
            self._try(f"DROP {word[kind]} IF EXISTS {name}" + ("" if kind == "X" else " CASCADE"))

    # ---- measurement ----------------------------------------------------
    # statement_timeout is the query time limit: a measured query that runs longer on sandbox-sized data is recorded
    # as failed with the server's own message. Memory is bounded by work_mem per sort or hash; what still takes the
    # server down is handled by revive().
    statement_timeout_s: float = MAX_QUERY_SECONDS      # `[bench] statement_timeout_s` (set_statement_timeout)

    # `[bench] pg_work_mem` / `pg_hash_mem_multiplier`, or production's (pg.check.settings): sorts and hashes get the memory
    # production gives them, so the sandbox spills where production does and not where it does not. None: the server's.
    work_mem: str | None = None
    hash_mem_multiplier: float | None = None
    resource_min_cpu_ms: float = 5.0     # `[bench] resource_min_cpu_ms`: a statement under this is repeated in one session and divided
    resource_max_repeats: int = 50       # `[bench] resource_max_repeats`: ... at most this many times

    @property
    def SESSION(self) -> str:
        return (f"SET max_parallel_workers_per_gather = 0;\nSET jit = off;\nSET statement_timeout = '{int(self.statement_timeout_s * 1000)}ms';\n"
                "SET extra_float_digits = 0;\n"
                + (f"SET work_mem = '{self.work_mem}';\n" if self.work_mem else "")
                + (f"SET hash_mem_multiplier = {float(self.hash_mem_multiplier):g};\n" if self.hash_mem_multiplier else ""))

    def set_work_mem(self, work_mem: str | int | None, hash_mem_multiplier: float | None = None) -> None:
        """Sorts and hashes of every measured statement get this work_mem (a number of kB, or text such as '64MB')."""
        if work_mem:
            text = f"{int(work_mem)}kB" if isinstance(work_mem, (int, float)) or str(work_mem).isdigit() else str(work_mem)
            if re.fullmatch(r"\d+\s*(kB|MB|GB)?", text.strip()):
                self.work_mem = text.replace(" ", "")
        if hash_mem_multiplier:
            self.hash_mem_multiplier = float(hash_mem_multiplier)

    # ---- CPU of a statement --------------------------------------------------------------------------------------
    # log_statement_stats = on makes the server report getrusage() of the backend for each statement (user and system
    # CPU, elapsed); client_min_messages = log sends that report to this session (stderr of psql). The plain statement
    # runs, output discarded inside the container (\o /dev/null): EXPLAIN ANALYZE's instrumentation would inflate CPU.
    # One backend (parallel query off), so one process's figures are the statement's. Verified on 15, 16 and 17.
    STATS = re.compile(r"!\s*([\d.]+) s user, ([\d.]+) s system, ([\d.]+) s elapsed")

    def _cpu_runs(self, statements: list[str]) -> list[tuple[float, float, float]]:
        """(user ms, system ms, elapsed ms) of each statement, in order, from one session."""
        body = "".join(f"{s};\n" for s in statements)
        _, err = self._psql_both(self.SESSION + "SET client_min_messages = log;\n\\o /dev/null\nSET log_statement_stats = on;\n" + body
                                 + "SET log_statement_stats = off;\n")
        found = [(float(u) * 1000, float(sy) * 1000, float(el) * 1000) for u, sy, el in self.STATS.findall(err)]
        # a statement is reported when the setting was on as it started: not the SET that switches it on, but the SET that
        # switches it off (the last block). Measured on 15.6 and 17: n statements give n + 1 blocks.
        return found[:len(statements)] if len(found) >= len(statements) else []

    def sample(self, statements: list[tuple[str, dict | None]]) -> list[dict]:
        """Run each statement once, in the order given, and return each run's CPU and time (user + system from the server's
        statement statistics). A statement whose CPU is under resource_min_cpu_ms is repeated in the same session until
        its total passes it (at most resource_max_repeats times) and divided. Memory is not here: on PostgreSQL it is the
        plan's sort and hash memory, which only EXPLAIN reports (measure)."""
        texts = [self.frozen(render_params(sql.strip().rstrip(";"), params)) for sql, params in statements]
        reps: dict[str, int] = {}
        for text in dict.fromkeys(texts):
            probe = self._cpu_runs([text])
            cpu = (probe[0][0] + probe[0][1]) if probe else 0.0
            reps[text] = max(1, min(int(self.resource_max_repeats), int(self.resource_min_cpu_ms / cpu) + 1 if cpu > 0 else int(self.resource_max_repeats)))
            if cpu >= self.resource_min_cpu_ms:
                reps[text] = 1
        order = [t for t in texts for _ in range(reps[t])]
        got = self._cpu_runs(order)
        if len(got) != len(order):
            return [{} for _ in statements]
        out, i = [], 0
        for t in texts:
            chunk = got[i:i + reps[t]]
            i += reps[t]
            user, system, elapsed = (sum(x[k] for x in chunk) / len(chunk) for k in range(3))
            out.append({"cpu_ms": round(user + system, 3), "cpu_user_ms": round(user, 3), "cpu_system_ms": round(system, 3),
                        "duration_ms": round(elapsed, 3), "repeats": reps[t]})
        return out

    def set_statement_timeout(self, seconds: float) -> None:
        """The longest a measured statement may run before the server cancels it (`[bench] statement_timeout_s`)."""
        self.statement_timeout_s = max(float(seconds), 0.001)

    def freeze_clock(self) -> str:
        """Fix the instant `now()` stands for in every measured query from here on, and return it.

        A baseline and its variant run seconds apart. A query with `created_at >= now() - interval '1 day'` then
        sees a window that has moved, a few rows fall out of it, and an index that can not change a result is
        reported as changing it. The data is generated relative to the load's own now(), so the instant is taken
        after the load."""
        data_clock = getattr(self, "data_clock", "")
        # saved test data (testdata.py): the data was generated against a stored instant; measured statements read it too
        self.clock = f"{data_clock}+00" if data_clock else self._psql("SELECT now()::text;").strip()
        return self.clock

    def frozen(self, sql: str) -> str:
        """The statement with every reading of the clock replaced by the frozen instant (see freeze_clock)."""
        if not self.clock:
            return sql
        ts = f"'{self.clock}'::timestamptz"

        def change(text: str) -> str:
            text = CLOCK_CALL.sub(f"({ts})", text)
            text = re.sub(r"\bCURRENT_DATE\b", f"(({ts})::date)", text, flags=re.I)
            text = re.sub(r"\bLOCALTIMESTAMP\b(?:\s*\(\s*\d+\s*\))?", f"(({ts})::timestamp)", text, flags=re.I)
            text = re.sub(r"\bCURRENT_TIME\b(?:\s*\(\s*\d+\s*\))?", f"(({ts})::timetz)", text, flags=re.I)
            return re.sub(r"\bLOCALTIME\b(?:\s*\(\s*\d+\s*\))?", f"(({ts})::time)", text, flags=re.I)
        return outside_quotes(sql, change)

    def measure(self, sql: str, params: dict | None = None, runs: int = 3) -> PgMeasurement:
        """Run a SELECT under EXPLAIN (ANALYZE, BUFFERS) and report what it read. The first run is a warm-up and is not timed."""
        sql = self.frozen(render_params(sql.strip().rstrip(";"), params))
        m = PgMeasurement(ok=False, block_size=self.block_size)
        script = self.SESSION + "".join(
            f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {sql};\n" for _ in range(runs + 1))
        try:
            chunks = [c.strip() for c in self._psql(script).split(MARK)[1:]]
            plans = [json.loads(c)[0] for c in chunks if c]
            if not plans:
                m.error = "EXPLAIN returned no plan"
                return m
            timed = plans[1:] or plans
            best = min(timed, key=lambda p: float(p.get("Execution Time") or 0))
            root = best["Plan"]
            scans: list[dict] = []
            extra: dict = {}
            walk_plan(root, scans, extra)
            m.scans = scans
            m.node_types = sorted({s["node"] for s in scans})
            m.read_rows = sum(s["rows"] for s in scans)
            m.rows_removed = sum(s["removed"] for s in scans)
            m.shared_hit_blocks = int(root.get("Shared Hit Blocks") or 0)
            m.shared_read_blocks = int(root.get("Shared Read Blocks") or 0)
            m.temp_blocks = int(root.get("Temp Read Blocks") or 0) + int(root.get("Temp Written Blocks") or 0)
            m.local_blocks = int(root.get("Local Hit Blocks") or 0) + int(root.get("Local Read Blocks") or 0)
            m.read_bytes = (m.shared_hit_blocks + m.shared_read_blocks) * self.block_size
            m.result_rows = int(round(_total(root, "Actual Rows")))
            m.memory_bytes = int(extra.get("memory_kb", 0)) * 1024
            m.execution_ms = float(best.get("Execution Time") or 0)
            m.planning_ms = float(best.get("Planning Time") or 0)
            m.duration_ms = m.execution_ms
            m.runs = [float(p.get("Execution Time") or 0) for p in timed]
            m.explain = plan_text(root)
            m.result_hash = self.result_hash(sql)
            m.ok = True
            m.memory_kind = "plan_nodes"
            m.spill_bytes = int(root.get("Temp Written Blocks") or 0) * self.block_size
            m.runs_detail = {"cpu_ms": [None] * len(timed), "memory_bytes": [m.memory_bytes] * len(timed), "duration_ms": list(m.runs)}
        except QueryError as e:
            m.error = str(e)
        except (json.JSONDecodeError, KeyError, IndexError) as e:
            m.error = f"could not read the EXPLAIN output: {e}"
        return m

    def result_hash(self, sql: str, params: dict | None = None) -> str:
        """Hash of the result ignoring row order: the row count plus a sum of per-row hashes."""
        sql = self.frozen(render_params(sql.strip().rstrip(";"), params))
        text = self._psql(self.SESSION + f"SELECT count(*), coalesce(sum(hashtextextended(codecop_row::text, 0)), 0) FROM ({sql}) codecop_row;").strip()
        return hashlib.sha1(text.encode()).hexdigest()[:16]
