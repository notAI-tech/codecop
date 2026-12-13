"""ClickHouse sandbox adapter: a throwaway server in a container, driven over HTTP.

Everything that builds, loads or alters a table happens here and only here. This
module never connects to anything but the container it started.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from ..datagen import ident
from .base import Measurement, QueryError, SandboxError, fill_resources, find_runtime, list_sandboxes, outside_quotes  # noqa: F401  (re-exported)
from .base import Activity, StopOnSignal, publish_args, reap_orphans, remove_sandbox, sandbox_network, sandbox_run_args, start_container, statement_kind

IMAGE = "docker.io/clickhouse/clickhouse-server"
MAX_QUERY_SECONDS = 180     # a measured query that runs longer on sandbox-sized data is recorded as failed
CLUSTER_ENGINE = re.compile(r"\b(Replicated|Shared)(\w*MergeTree)\b(?:\s*\(((?:[^()']|'[^']*'|\([^()]*\))*)\))?", re.I)


CREATED = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(MATERIALIZED\s+VIEW|VIEW|TABLE|DICTIONARY)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)", re.I)
PLAIN_COPY = re.compile(r"^\s*INSERT\s+INTO\s+([`\"\w.]+)\s+SELECT\s+\*\s+FROM\s+([`\"\w.]+)\s*;?\s*$", re.I)
DEDUPLICATING = re.compile(r"\b(?:Replicated|Shared)?(Replacing|Coalescing)MergeTree\b", re.I)
# Unknown without a sample of the real table: the share of rows that exist in more than one version (not yet merged away).
DEFAULT_DUPLICATE_SHARE = 0.1
DEFAULT_PARTS_PER_PARTITION = 4.0
MAX_PARTS_PER_PARTITION = 12
STAGE_SUFFIX = "__codecop_stage"
ROWS_SUFFIX = "__codecop_rows"
MAX_CUT_PARTITIONS = 500
FULL_SUFFIX = "__codecop_full"      # a sample of rows with full content when unread columns hold filler (full_width_sample)
KEYS_SUFFIX = "__codecop_keys"      # row numbers and their time, partitioned like the table (_load_time_ranged_direct)
MERGE_WORKERS = 4
# statements about the server itself, safe to send twice (ClickHouseSandbox._http repeats them once after a revive)
SERVER_STATEMENT = re.compile(r"\s*(?:SELECT\b[^;]*?\bFROM\s+system\.\w+|SELECT\s+(?:toString\(now64\(\d[^)]*\)\)|version\(\))\s*(?:FORMAT\s+\w+)?\s*$"
                              r"|SYSTEM\s+(?:FLUSH\s+LOGS|DROP\s+\w+(?:\s+\w+)?\s+CACHE|JEMALLOC\s+PURGE)\b)", re.I | re.S)
GENERATED_FILL = re.compile(r"^\((?P<cols>[^()]*)\) (?P<body>(?:WITH .*? )?SELECT .*? FROM numbers\(\d+, \d+\))(?P<tail>(?: SETTINGS [\w ,.=]+)?)$", re.S)


def _direct_body(fill: str) -> tuple[str, str] | None:
    """(the SELECT, its SETTINGS clause) of a generating INSERT's text after `INSERT INTO t `, when every value in it
    comes from the row number alone (one `numbers(o, n)`, no relation lookups); else None."""
    m = GENERATED_FILL.match(fill)
    if not m or fill.count("numbers(") != 1 or "joinGet" in fill:
        return None
    return m.group("body"), m.group("tail")
# A merge may not produce a part larger than this, so no merge is ever chosen and the loaded parts stay as they are.
# Mutations (a variant's ADD INDEX or projection) still run, which SYSTEM STOP MERGES would block.
KEEP_PARTS = "max_bytes_to_merge_at_max_space_in_pool = 1"
ADDED = re.compile(r"^\s*ALTER\s+TABLE\s+([`\"\w.]+)\s+ADD\s+(PROJECTION|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w]+)", re.I)


quote_ident = ident         # one column or table name, backquoted (datagen.ident); every name the sandbox writes goes through it


def quote_table(name: str) -> str:
    """A table name, possibly `database.table`, with each part backquoted. A name that already carries quotes is taken as
    written (a variant's own setup statement names its tables itself)."""
    n = str(name)
    if "`" in n or '"' in n:
        return n
    return ".".join(quote_ident(p) for p in n.split(".", 1))


def undo_statements(setup_sql: list[str]) -> list[str]:
    """Statements that remove what a variant's setup created, newest first."""
    undo = []
    for stmt in setup_sql:
        m = CREATED.match(stmt)
        if m:
            kind = "VIEW" if "VIEW" in m.group(1).upper() else m.group(1).upper()
            undo.append(f"DROP {kind} IF EXISTS {m.group(2)} SYNC")
            continue
        m = ADDED.match(stmt)
        if m:
            undo.append(f"ALTER TABLE {m.group(1)} DROP {m.group(2).upper()} IF EXISTS {m.group(3)} SETTINGS mutations_sync = 2")
    return list(reversed(undo))


def plain_engine(create_sql: str) -> str:
    """Replicated*/Shared* engines need a cluster (or ClickHouse Cloud); the sandbox is one server, so every such engine
    becomes its local equivalent: ReplicatedReplacingMergeTree('/path', '{replica}', ver) and
    SharedReplacingMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}', ver) become ReplacingMergeTree(ver); the
    forms with no arguments (SharedMergeTree, ReplicatedMergeTree with the server's default path) become MergeTree().
    Only the leading quoted arguments are cluster paths: an engine's own string argument after a column name stays."""
    def swap(m: re.Match) -> str:
        args = [a.strip() for a in _engine_args(m.group(3) or "")]
        if len(args) >= 2 and all(a.startswith(("'", '"')) for a in args[:2]):
            rest = args[2:]
        elif args and args[0].startswith(("'", '"')) and m.group(1).lower() == "shared":
            rest = args[1:]
        else:
            rest = args
        return f"{m.group(2)}({', '.join(rest)})"
    return CLUSTER_ENGINE.sub(swap, create_sql or "")


def _engine_args(text: str) -> list[str]:
    out, depth, cur, quote = [], 0, "", ""
    for c in text:
        if quote:
            cur += c
            if c == quote:
                quote = ""
            continue
        if c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += c
    if cur.strip():
        out.append(cur)
    return [a for a in out if a.strip()]


def copy_columns(into: dict[str, str], have: dict[str, str]) -> str:
    """`(a, b) SELECT a, b` for a copy from a table with columns `have` into one with columns `into`, matched by name (both
    the columns a row can be written to, in table order). `SELECT *` when no column is shared."""
    names = [n for n in into if n in have]
    if not names:
        return "SELECT *"
    listed = ", ".join(quote_ident(n) for n in names)
    return f"({listed}) SELECT {listed}"


COPY_AS = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\w.]+\s+AS\s+([`\"\w.]+)\s+ENGINE\b", re.I)
MIN_GRANULARITY = 64              # `[bench] min_index_granularity`: the smallest scaled granule (rows)
DEFAULT_GRANULARITY_BYTES = 10_485_760
MIN_GRANULARITY_BYTES = 1024      # the server refuses an adaptive granule limit below min_index_granularity_bytes


def with_merge_settings(create_sql: str, wanted: dict[str, int]) -> str:
    """The CREATE statement with these MergeTree settings set: replaced where its SETTINGS clause has them, added to it
    otherwise, or a SETTINGS clause appended (before a trailing COMMENT)."""
    sql = create_sql.rstrip().rstrip(";")
    m = re.search(r"\bSETTINGS\b", sql, re.I)
    if m:
        for k, v in wanted.items():
            sql, n = re.subn(rf"\b{k}\s*=\s*\d+", f"{k} = {int(v)}", sql, flags=re.I)
            if not n:
                at = re.search(r"\bSETTINGS\b", sql, re.I).end()
                sql = f"{sql[:at]} {k} = {int(v)},{sql[at:]}"
        return sql
    clause = " SETTINGS " + ", ".join(f"{k} = {int(v)}" for k, v in wanted.items())
    c = re.search(r"\s+COMMENT\s+'(?:[^'\\]|\\.)*'\s*$", sql, re.I)
    return sql[:c.start()] + clause + sql[c.start():] if c else sql + clause


def _partitions_guess(create_sql: str) -> float:
    """How many partitions a generated table about spans (datagen.TIME_SPAN_MIN_DAYS of time): by month, by day or by
    week of a time column; 1 with no PARTITION BY; 4 for a partition key of another kind. Only sizes granules."""
    m = re.search(r"\bPARTITION\s+BY\s+(.+?)(?:\bORDER\s+BY\b|\bPRIMARY\s+KEY\b|\bSETTINGS\b|\bTTL\b|$)", create_sql or "", re.I | re.S)
    if not m:
        return 1.0
    from ..datagen import TIME_SPAN_MIN_DAYS
    key, days = m.group(1), max(float(TIME_SPAN_MIN_DAYS), 30.0)
    if re.search(r"toYYYYMMDD|toDate\b|toStartOfDay", key, re.I):
        return days
    if re.search(r"toMonday|toStartOfWeek", key, re.I):
        return days / 7 + 1
    if re.search(r"toYYYYMM|toStartOfMonth", key, re.I):
        return days / 30 + 1
    return 4.0


def scaled_granularity(create_sql: str, rows_per_mark: float, share: float, least: int = MIN_GRANULARITY) -> dict | None:
    """The index granularity that gives a sandbox table at `share` of production's rows as many granules a part as
    production has (rows per mark x share, at least `least`), and the adaptive byte limit scaled with it. None when no
    scaling is needed (share 1 or more, or nothing known). Re-keys and projections are judged on the marks this gives;
    skip indexes never are: small granules hold a scattered value less often."""
    if not rows_per_mark or not share or share >= 1:
        return None
    g = max(int(least), int(round(rows_per_mark * share)))
    current = int((re.search(r"\bindex_granularity\s*=\s*(\d+)", create_sql or "", re.I) or [0, 8192])[1])
    if g >= current:
        return None
    gb = re.search(r"\bindex_granularity_bytes\s*=\s*(\d+)", create_sql or "", re.I)
    real_bytes = int(gb.group(1)) if gb else DEFAULT_GRANULARITY_BYTES
    out = {"index_granularity": g, "rows_per_mark_real": round(float(rows_per_mark), 1), "share": round(float(share), 6),
           "floor_hit": g == int(least) and rows_per_mark * share < least}
    if real_bytes:              # 0 turns adaptive granules off: kept off
        out["index_granularity_bytes"] = max(MIN_GRANULARITY_BYTES, int(round(real_bytes * share)))
    return out


def local_engine_setup(statement: str) -> str:
    """A variant's setup statement as the one-server sandbox can run it: a CREATE TABLE (a re-keyed copy, a twin) with
    its engine mapped to the local equivalent (plain_engine). Anything else is returned as written."""
    return plain_engine(statement) if CREATED.match(statement or "") and CLUSTER_ENGINE.search(statement or "") else statement


def inline_aggregate_params(sql: str, params: dict) -> str:
    """A parameter in a parametric aggregate's parameters (`groupArraySorted({p1:String})(..)`) as a number literal: the
    server takes only a constant there (the app's driver binds `?` into the text, so it never sees a parameter)."""
    def swap(m: re.Match) -> str:
        v = params.get(m.group(2))
        num = v if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()) else 100
        return f"{m.group(1)}({num})("
    return re.sub(r"(\b[A-Za-z_]\w*)\(\s*\{(p\d+):[^}]+\}\s*\)\s*\(", swap, sql)

class ClickHouseSandbox:
    engine = "clickhouse"
    label = "ClickHouse"
    copy_kinds = ("ordering_key", "column_type")     # variants that copy the whole table once

    @property
    def activity(self) -> Activity:
        """Seconds of this sandbox's statements by kind (engines/base.Activity), for bench.json `timing.statements`."""
        got = self.__dict__.get("_activity")
        if got is None:
            got = self.__dict__["_activity"] = Activity()
        return got
    floor_bytes = 0
    floor_rows = 0

    def __init__(self, version: str, name: str | None = None, runtime: str | None = None, port: int = 0):
        self.version = version
        self.runtime = runtime or find_runtime()
        self.name = name or f"codecop-ch-{uuid.uuid4().hex[:8]}"
        self.port = port
        self.database = "default"
        # Per-query limits for measured queries, set once the server is up: a query that would exhaust the
        # sandbox fails with the server's own message instead of taking the server down.
        self.query_limits: dict = {}
        # Which parts of data realism are on (datagen.REALISM). bench.run sets it; any other user of the sandbox
        # (the migration check, a test) gets a plain server: no merge settings changed, no staged loads.
        self.realism: tuple = ()
        self.parts_plan: dict[str, int] = {}  # table -> parts per partition to build (plan_parts)
        self.sign_columns: dict[str, str] = {}  # table -> the sign column of its (Versioned)CollapsingMergeTree engine
        self.layout_plan: dict[str, dict] = {}  # table -> the real parts per partition by age, when a pull has them (plan_parts)
        self.time_plan: dict[str, dict] = {}    # table -> the time column its parts are cut by, and their shape (plan_time_ranges)
        self.max_parts_per_partition = MAX_PARTS_PER_PARTITION   # setting bench.max_parts_per_partition
        self.load_workers = MERGE_WORKERS     # setting bench.load_workers: partitions loaded side by side
        # setting bench.max_cut_partitions: a load that writes more partitions than this is not cut into parts one
        # partition at a time (each is several statements); its rows go in with one INSERT, said in the table's record.
        # A partition key on generated ids (tenant, user, day) can make thousands of tiny partitions, each cut a slow load.
        self.max_cut_partitions = MAX_CUT_PARTITIONS
        self.uncut: dict[str, int] = {}       # table -> partitions it had when loaded with one INSERT
        self.insert_block_bytes = 64_000_000    # setting bench.insert_block_bytes: uncompressed bytes per block a generating INSERT may hold
        self.copy_block_bytes = 64_000_000      # setting bench.copy_block_bytes: the same for a copy whose rows all go to one partition
        self.load_memory_share = 0.6            # setting bench.load_memory_share: of the server's memory limit, what cuts side by side may hold
        self._maps: dict[tuple, dict] = {}    # a parent's key and shared columns -> its lookup tables (relation_maps)
        self.max_relation_parents = 5_000_000  # setting bench.max_relation_parents: parent keys a relation chooses among
        self.clock: str | None = None         # the instant now() stands for in measured queries (freeze_clock)
        self._projection_mode: set[str] = set()   # tables given deduplicate_merge_projection_mode for a variant's projection
        self.session_settings: dict = {}      # settings a table definition needed (create_table), sent with every statement
        self.granularity_plan: dict[str, dict] = {}   # table -> its granules scaled to production's (scale_granularity)
        self.full_width: dict[str, str] = {}          # table -> its sample of rows with full content (full_width_sample)
        self.filled_columns: dict[str, set] = {}      # table -> its columns that hold filler (bench.ReadColumns); filled_reads
        self.min_granularity = MIN_GRANULARITY        # setting bench.min_index_granularity

    # ---- lifecycle ------------------------------------------------------
    def start(self, timeout_s: int = 90) -> None:
        import os as _os
        # a busy host (disk wait) can take longer to start a server: CODECOP_SANDBOX_START_TIMEOUT_S raises the wait
        timeout_s = int(_os.environ.get("CODECOP_SANDBOX_START_TIMEOUT_S") or timeout_s)
        image = f"{IMAGE}:{self.version}"
        self.reaped = reap_orphans(self.runtime)       # sandboxes of runs that were killed: their disk comes back first
        from . import clickhouse_server
        args = sandbox_run_args(self.runtime, self.name, "/var/lib/clickhouse", image)
        # a memory cap and a server sized to it (clickhouse_server.py): the server refuses, the host does not kill it
        cap, self.memory_cap = clickhouse_server.cap_args(args, self.runtime)
        cmd = [self.runtime, "create", "--name", self.name, *args, *cap,
               *publish_args(8123, self.port), "-e", "CLICKHOUSE_SKIP_USER_SETUP=1",
               "--ulimit", "nofile=262144:262144", image]
        proc = start_container(cmd)          # with the caps (engines/base.limit_args); without an I/O cap the runtime refuses
        if proc.returncode == 0:
            self.config_note = clickhouse_server.install_config(self.runtime, self.name, self.memory_cap)
            proc = subprocess.run([self.runtime, "start", self.name], capture_output=True, text=True)
        if proc.returncode != 0:
            self.stop()
            raise SandboxError(f"Could not start {image}: {proc.stderr.strip()[:400]}")
        if not self._wait_ready(timeout_s):
            self.stop()
            raise SandboxError(f"ClickHouse {self.version} did not become ready in {timeout_s}s.")
        try:
            # the host's memory, or the container's cap when it has one (clickhouse_server.py): a query gets half
            got = [int(float(v)) for v in self._http("SELECT value FROM system.asynchronous_metrics WHERE metric IN "
                                                     "('OSMemoryTotal', 'CGroupMemoryTotal')").split() if v.strip()]
            total = min([v for v in got if v > 0], default=0)
        except (QueryError, SandboxError, ValueError):
            total = 0
        self.query_limits = {"max_execution_time": self.statement_timeout_s, **({"max_memory_usage": total // 2} if total else {})}
        try:
            # the server's own default max_threads is its processors: 'auto(4)' (NumberOfCPUCores is not on 24.8)
            self.cores = int((re.search(r"\d+", self._http("SELECT value FROM system.settings WHERE name = 'max_threads'")) or [0])[0])
        except (QueryError, SandboxError, ValueError, TypeError):
            self.cores = 0
        time.sleep(1.0)
        self.fresh_resident = self.memory_state()["resident"]     # what a server holds before any load (bound_memory)
        self.restarts = []

    statement_timeout_s: float = MAX_QUERY_SECONDS      # `[bench] statement_timeout_s` (set_statement_timeout)

    def set_statement_timeout(self, seconds: float) -> None:
        """The longest a measured statement may run before the server cancels it (`[bench] statement_timeout_s`)."""
        self.statement_timeout_s = max(float(seconds), 0.001)
        if self.query_limits:
            self.query_limits["max_execution_time"] = self.statement_timeout_s

    def _wait_ready(self, timeout_s: int) -> bool:
        """Find the published port (it can change when the container is started again) and wait for the server.
        On a sandbox network (a hosted job) there is no published port: the server is <container name>:8123."""
        if sandbox_network():
            self.port = 8123
            return self._poll_ready(timeout_s)
        port = subprocess.run([self.runtime, "port", self.name, "8123/tcp"], capture_output=True, text=True).stdout
        m = re.search(r":(\d+)\s*$", port.strip().splitlines()[0]) if port.strip() else None
        if not m:
            return False
        self.port = int(m.group(1))
        return self._poll_ready(timeout_s)

    def _poll_ready(self, timeout_s: int) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if self._http("SELECT 1", timeout=5).strip() == "1":
                    return True
            except (SandboxError, OSError):
                time.sleep(0.4)
        return False

    def revive(self, timeout_s: int = 90) -> str:
        """After a lost connection: start the container again if the server stopped. The data is still there.

        Returns why it had stopped ('' when it was still running). Raises SandboxError when it does not come back."""
        try:
            if self._http("SELECT 1", timeout=5).strip() == "1":
                return ""
        except (SandboxError, QueryError):
            pass
        state = subprocess.run([self.runtime, "inspect", "-f", "{{.State.ExitCode}} {{.State.OOMKilled}}", self.name],
                               capture_output=True, text=True).stdout.split()
        why = "out of memory" if state[1:] == ["true"] or state[:1] == ["137"] else f"exit code {state[0]}" if state else "unknown"
        subprocess.run([self.runtime, "start", self.name], capture_output=True)
        if not self._wait_ready(timeout_s):
            raise SandboxError(f"The sandbox server stopped ({why}) and did not start again.")
        return why

    def _answers(self) -> bool:
        """A kept sandbox (bench._Kept) is reused only when it answers: one that stopped since the last pass (the host
        killed it) is started again on its data, else the pass gets a fresh one instead of failing on its first statement."""
        try:
            if self._http("SELECT 1", timeout=10).strip() == "1":
                return True
        except (SandboxError, QueryError):
            pass
        try:
            why = self.revive()
        except SandboxError:
            return False
        self.revivals = getattr(self, "revivals", []) + [{"why": why or "did not answer", "statement": "kept sandbox, next pass"}]
        return True

    def stop(self) -> None:
        remove_sandbox(self.runtime, self.name)     # the container, its anonymous volumes and its data volume

    def __enter__(self) -> "ClickHouseSandbox":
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
    def _http(self, sql: str, params: dict | None = None, settings: dict | None = None, timeout: int = 600) -> str:
        query = {"database": self.database, **getattr(self, "session_settings", {}), **(settings or {})}
        if params:
            sql = inline_aggregate_params(sql, params)
        for k, v in (params or {}).items():
            query[f"param_{k}"] = v
        url = f"{self.base_url()}/?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, data=sql.encode("utf-8"), method="POST")
        began = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
            kind = statement_kind(sql)
            self.activity.add(kind, began, time.monotonic())
            if kind == "measure" and getattr(self, "filled_columns", None):
                self._note_filled_read(sql)
            return text
        except urllib.error.HTTPError as e:
            raise QueryError(e.read().decode("utf-8", "replace").strip()[:1500]) from e
        except urllib.error.URLError as e:
            lost = SandboxError(f"Sandbox not reachable: {e.reason}")
            lost.__cause__ = e
        except (http.client.HTTPException, OSError) as e:      # the server went away in the middle of a request
            lost = SandboxError(f"Sandbox connection lost: {type(e).__name__}")
            lost.__cause__ = e
        # a statement about the server (its metrics, logs, settings, caches, clock) is safe to send again: the server is
        # started again when it stopped (revive) and the statement repeated once, so a lost connection between loads
        # (memory planning, a group's peak) does not end the pass. Loads and measured statements keep their own handling.
        if not getattr(self, "_reviving", False) and SERVER_STATEMENT.match(sql):
            self._reviving = True
            try:
                why = self.revive()
                self.revivals = getattr(self, "revivals", []) + [{"why": why or "connection lost, server still up",
                                                                  "error": str(lost)[:200], "statement": sql.strip()[:80]}]
                return self._http(sql, params, settings, timeout)
            except SandboxError:
                pass
            finally:
                self._reviving = False
        raise lost

    def base_url(self) -> str:
        """Where the server answers: a published port on 127.0.0.1, or the container by name on a sandbox network."""
        return f"http://{self.name}:8123" if sandbox_network() else f"http://127.0.0.1:{self.port}"

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> str:
        if sql.lstrip()[:6].upper() == "INSERT":
            # A real table partitioned by day takes generated rows for hundreds of partitions in one block, and a variant
            # copy does the same. The server's default cap of 100 partitions per block is for production inserts.
            # The generated statement carries a vocabulary of phrases, so it is longer than the default query size limit.
            settings = {"max_partitions_per_insert_block": 0, "max_query_size": 16_000_000, **(settings or {})}
        return self._http(sql, params, settings)

    def rows(self, sql: str, params: dict | None = None) -> list[dict]:
        text = self._http(sql.rstrip().rstrip(";") + " FORMAT JSONEachRow", params)
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def server_version(self) -> str:
        return self._http("SELECT version()").strip()

    def create_table(self, definition: dict | str) -> list[str]:
        """Drop and rebuild one table. Accepts the agent's definition, or a bare CREATE statement."""
        if isinstance(definition, str):
            self.execute(plain_engine(definition))
            return []
        name = definition["name"]
        if "." in name:
            self.execute(f"CREATE DATABASE IF NOT EXISTS `{name.split('.')[0]}`")
        self.execute(f"DROP TABLE IF EXISTS {quote_table(name)} SYNC")
        self._drop_full_width(name)
        sign = re.search(r"CollapsingMergeTree\s*\(\s*(?:'[^']*'\s*,\s*'[^']*'\s*,\s*)?[`\"]?(\w+)", definition.get("create_sql") or "", re.I)
        if sign:
            self.sign_columns[name] = sign.group(1)
        else:
            self.sign_columns.pop(name, None)
        notes: list[str] = []
        for _ in range(6):
            try:
                self.execute(plain_engine(definition["create_sql"]))
                break
            except QueryError as e:
                # A type the server holds behind a switch ("Set setting allow_experimental_json_type = 1 in order to
                # allow it"): the repository's own server has it on, or the table would not exist there. Turned on for
                # every statement the sandbox sends from here on, and said.
                gate = re.search(r"[Ss]et (?:setting )?[`']?(allow_\w+)[`']? ?= ?1", str(e))
                if not gate or gate.group(1) in self.session_settings:
                    raise
                self.session_settings[gate.group(1)] = 1
                notes.append(f"the server allows this definition only with {gate.group(1)} = 1: set for the sandbox session")
        if "physical" in self.realism:
            self._keep_parts(name)      # no background merges: each load step is merged in a staging table and attached (load)
        return notes

    def scale_granularity(self, definition: dict, rows_per_mark: float | None, share: float | None) -> dict:
        """The definition with its granules scaled to production's (scaled_granularity): a sandbox part then has as many
        granules as the real part of its age, and a statement selects as many marks as it does on production. Its
        projections inherit the table's granularity (checked on 26.6); a re-keyed copy gets it in apply_setup. Recorded
        in `granularity_plan`. Without physical realism, or when nothing is known, the definition is returned as is."""
        name = definition.get("name") or ""
        self.granularity_plan.pop(name, None)
        if "physical" not in self.realism or not re.search(r"MergeTree", definition.get("create_sql") or "", re.I):
            return definition
        got = scaled_granularity(definition.get("create_sql") or "", rows_per_mark or 0, share or 0, self.min_granularity)
        if not got:
            return definition
        wanted = {k: got[k] for k in ("index_granularity", "index_granularity_bytes") if k in got}
        self.granularity_plan[name] = got
        return {**definition, "create_sql": with_merge_settings(definition["create_sql"], wanted)}

    def aim_granularity(self, definition: dict, planned_rows: float, granules_per_part: int) -> dict:
        """With no production granularity known: the definition with granules small enough that each sandbox part holds
        about `granules_per_part` of them (rows / (parts a partition x granules), at least min_granularity), so a key
        or a skip index can prune at all; one granule a part reads "8 of 8" whatever the filter. `[bench]
        target_granules_per_part`, 0 = off. Recorded in `granularity_plan` with basis `target_granules`."""
        name = definition.get("name") or ""
        sql = definition.get("create_sql") or ""
        if granules_per_part <= 0 or not planned_rows or not re.search(r"MergeTree", sql, re.I):
            return definition
        parts = float(DEFAULT_PARTS_PER_PARTITION)      # plan_parts default; the real layout may give more or fewer
        parts *= _partitions_guess(sql)
        g = max(int(self.min_granularity), int(planned_rows // (parts * granules_per_part)))
        current = int((re.search(r"\bindex_granularity\s*=\s*(\d+)", sql, re.I) or [0, 8192])[1])
        if g >= current:
            return definition
        self.granularity_plan[name] = {"index_granularity": g, "basis": "target_granules", "granules_per_part": int(granules_per_part),
                                       "planned_rows": int(planned_rows)}
        return {**definition, "create_sql": with_merge_settings(sql, {"index_granularity": g, "index_granularity_bytes": 0})}

    def _granularity_of(self, table: str) -> dict | None:
        bare = table.replace("`", "").replace('"', "")
        return self.granularity_plan.get(bare) or next((v for k, v in self.granularity_plan.items() if k.split(".")[-1] == bare.split(".")[-1]), None)

    def _keep_parts(self, name: str) -> None:
        """Parts stay as they are: the measurement does not depend on how far background merges got, and row
        versions that a merge would remove are still there, as on a table that is written to all day."""
        try:
            self.execute(f"ALTER TABLE {quote_table(name)} MODIFY SETTING {KEEP_PARTS}")
        except QueryError:
            pass                    # not a MergeTree table

    def column_types(self, name: str) -> dict[str, str]:
        """Columns a row can be written to: a MATERIALIZED or ALIAS column is computed, never inserted."""
        return {r["name"]: r["type"] for r in self.rows(
            "SELECT name, type FROM system.columns WHERE table = {t:String} AND database = {d:String} "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')",
            {"t": name.split(".")[-1], "d": name.split(".")[0] if "." in name else self.database})}

    def plan_parts(self, definition: dict, per_partition: float | None, duplicate_share: float | None = None,
                   layout: dict | None = None) -> int:
        """How many load steps this table gets.

        Without a layout each step is one part per partition, and the parts wanted in each partition are the real table's
        average when known, else the default. With the real layout (`layout`: facts.part_layout, parts per partition by
        age) the steps are as many as the fullest partition has parts, and `load` gives each partition the count of the
        real partition of its age: many small parts in the newest ones, one or two in the old ones.
        On a deduplicating table one part is the part of duplicate versions that `add_versions` writes, so the load makes
        one fewer."""
        name = definition["name"]
        most = int(self.max_parts_per_partition)
        versions = bool(DEDUPLICATING.search(definition.get("create_sql") or "")) and (duplicate_share is None or duplicate_share > 0)
        # parts cut by time write the duplicate versions into the parts themselves (_load_time_ranged): no part of their own
        less = 1 if versions and "physical" in self.realism and name not in self.time_plan else 0
        known = [p for p in (layout or {}).get("parts") or [] if p] + [p for p in [(layout or {}).get("older")] if p]
        self.layout_plan.pop(name, None)
        if known and "physical" in self.realism:
            wanted = int(min(max(round(max(known)), 1), most))
            self.layout_plan[name] = {**layout, "less": less}
        else:
            wanted = int(min(max(round(per_partition or DEFAULT_PARTS_PER_PARTITION), 1), most))
        self.parts_plan[name] = max(wanted - less, 1)
        if name in self.time_plan:
            self.time_plan[name].update(parts=self.parts_plan[name], layout=name in self.layout_plan,
                                        layout_basis="real parts per partition, by age" if name in self.layout_plan
                                        else "real table average" if per_partition else "default")
        return self.parts_plan[name]

    def plan_time_ranges(self, definition: dict, types: dict[str, str], filtered: set[str] | None, ratio: float,
                         ratio_basis: str, duplicate_share: float | None = None) -> dict | None:
        """Decide whether this table's parts are cut by time (parts.py) and how: {column, basis, ratio, ratio_basis}.
        None when it has no time column the partition key or the sorting key (and the queries) depend on, without
        physical realism, or on an engine that is not a MergeTree. Call before plan_parts."""
        from .. import parts
        name = definition["name"]
        self.time_plan.pop(name, None)
        if "physical" not in self.realism:
            return None
        found = self.rows("SELECT engine, partition_key, sorting_key FROM system.tables WHERE database = {d:String} AND name = {t:String}",
                          {"t": name.split(".")[-1], "d": name.split(".")[0] if "." in name else self.database})
        if not found or not found[0]["engine"].endswith("MergeTree"):
            return None
        chosen = parts.time_column(found[0]["partition_key"], found[0]["sorting_key"], types, filtered)
        if not chosen:
            return None
        versions = bool(DEDUPLICATING.search(definition.get("create_sql") or ""))
        share = (DEFAULT_DUPLICATE_SHARE if duplicate_share is None else min(max(float(duplicate_share), 0.0), 0.9)) if versions else 0.0
        self.time_plan[name] = {"column": chosen[0], "basis": chosen[1], "ratio": parts.clamp_ratio(ratio), "ratio_basis": ratio_basis,
                                "partition_key": found[0]["partition_key"], "nullable": types[chosen[0]].startswith("Nullable"),
                                "duplicate_share": share, "duplicate_share_basis": "default" if duplicate_share is None else "profile"}
        return self.time_plan[name]

    def _parts_wanted(self, plan: dict, back: int) -> int:
        """Parts the partition `back` periods before the newest should hold after the load, from the real layout."""
        parts = plan.get("parts") or []
        real = parts[back] if back < len(parts) and parts[back] else None
        if real is None:
            # no real partition of that age: an older one (`older`), else the nearest real one before it in time
            real = plan.get("older") if back >= len(parts) and plan.get("older") else next(
                (p for p in reversed(parts[:back + 1]) if p), None) or next((p for p in parts[back:] if p), None) or 1
        return max(int(min(max(round(real), 1), int(self.max_parts_per_partition))) - int(plan.get("less") or 0), 1)

    def insert_statements(self, name: str, rows: int, columns: list[dict], types: dict[str, str], *,
                          fixtures: list[dict] | None = None, placed: dict | None = None,
                          relations: list[dict] | None = None, filler: set[str] | None = None) -> list[str]:
        from ..datagen import insert_statements
        short = name.split(".")[-1]
        batches = {"batches": self.parts_plan[name]} if "physical" in self.realism and name in self.parts_plan else {}
        sign = self.sign_columns.get(name)
        if sign and sign in types:
            # a Collapsing engine refuses a row whose sign is not 1 or -1 ("Incorrect data: Sign = 31"): every generated
            # row is a state row (1); duplicate versions, when wanted, are added after the load (add_versions)
            columns = [c for c in columns if c.get("name") != sign] + [{"name": sign, "kind": "constant", "value": 1}]
            fixtures = [{**f, "values": [v for v in f.get("values") or [] if v.get("column") != sign or str(v.get("value")) in ("1", "-1")]}
                        for f in fixtures or []]
        return [s.replace(f"INSERT INTO {quote_ident(short)}", f"INSERT INTO {quote_table(name)}", 1)
                for s in insert_statements(short, rows, columns, types, fixtures=fixtures, placed=placed, realism=self.realism,
                                           relations=relations, insert_block_bytes=self.insert_block_bytes, filler=filler, **batches)]

    # ---- relations (relations.py) ---------------------------------------
    def relation_maps(self, name: str, relations: list[dict]) -> list[dict]:
        """Prepare this table's relations against its loaded parents: the parent's keys in Join-engine tables, which an
        INSERT ... SELECT can look up row by row (joinGet). Returns the relations as datagen wants them."""
        from ..datagen import as_text
        out = []
        for rel in relations:
            parent, key = rel["parent"], rel["parent_column"]
            shared = [s["parent_column"] for s in rel.get("same_as_parent") or []]
            mark = (parent, key, tuple(shared))
            if mark not in self._maps:
                base = f"codecop_rel_{len(self._maps) + 1}"
                names = ["x"] + [f"d{i}" for i in range(1, len(shared))]
                # one row per key: the smallest tuple of shared values, so duplicate versions of a row give one answer
                packed = f"min(tuple({', '.join(as_text(quote_ident(c)) for c in shared)})) AS t" if shared else "'' AS t"
                unpack = ", ".join(f"t.{i + 1} AS {n}" for i, n in enumerate(names)) if shared else "'' AS x"
                self._drop_maps(base)
                self.execute(
                    f"CREATE TABLE {base} ENGINE = MergeTree ORDER BY rn AS SELECT toUInt64(row_number() OVER (ORDER BY k) - 1) AS rn, k, "
                    f"{', '.join(names) if shared else 'x'}, toUInt64(row_number() OVER (PARTITION BY x ORDER BY k) - 1) AS grn FROM ("
                    f"SELECT k, {unpack} FROM (SELECT {as_text(quote_ident(key))} AS k, {packed} FROM {quote_table(parent)} WHERE isNotNull({quote_ident(key)}) "
                    f"GROUP BY k ORDER BY k LIMIT {int(self.max_relation_parents)}))")
                cols = ", ".join(names) if shared else "x"
                self.execute(f"CREATE TABLE {base}_k ENGINE = Join(ANY, LEFT, k) AS SELECT k, toUInt8(1) AS one, {cols} FROM {base}")
                self.execute(f"CREATE TABLE {base}_a ENGINE = Join(ANY, LEFT, rn) AS SELECT rn, k FROM {base}")
                if shared:
                    self.execute(f"CREATE TABLE {base}_g ENGINE = Join(ANY, LEFT, x, grn) AS SELECT x, grn, k FROM {base}")
                    self.execute(f"CREATE TABLE {base}_n ENGINE = Join(ANY, LEFT, x) AS SELECT x, count() AS n FROM {base} GROUP BY x")
                total = int(self._http(f"SELECT count() FROM {base}").strip() or 0)
                self.execute(f"DROP TABLE IF EXISTS {base} SYNC")
                db = self.database
                self._maps[mark] = {"base": base, "total": total,
                                    "tables": {s: f"{db}.{base}_{s}" for s in ("k", "a") + (("g", "n") if shared else ())}}
            m = self._maps[mark]
            same = [(s["column"], "x" if i == 0 else f"d{i}") for i, s in enumerate(rel.get("same_as_parent") or [])]
            out.append({"relation": rel, "column": rel["column"], "group": same[0][0] if same else None, "same": same,
                        "skewed": rel.get("distribution") == "skewed", "tables": m["tables"], "total": m["total"]})
        return out

    def relation_check(self, name: str, prepared: list[dict]) -> list[dict]:
        """Count, in the loaded table, the rows that break each relation: a key with no parent row, a shared column
        that differs from the parent's."""
        from ..datagen import as_text
        out = []
        for p in prepared:
            key = as_text(quote_ident(p['column']))
            t = p["tables"]["k"]
            differs = " OR ".join(f"joinGet('{t}', '{lookup}', {key}) != {as_text(quote_ident(col))}" for col, lookup in p["same"]) or "0"
            row = self.rows(f"SELECT countIf(joinGet('{t}', 'one', {key}) = 0) AS orphans, "
                            f"countIf(joinGet('{t}', 'one', {key}) = 1 AND ({differs})) AS mismatched, count() AS checked "
                            f"FROM {quote_table(name)} WHERE isNotNull({quote_ident(p['column'])})")[0]
            out.append({"orphans": int(row["orphans"]), "mismatched": int(row["mismatched"]), "checked": int(row["checked"]),
                        "parents": p["total"]})
        return out

    def _drop_maps(self, base: str) -> None:
        for suffix in ("", "_k", "_a", "_g", "_n"):
            try:
                self.execute(f"DROP TABLE IF EXISTS {base}{suffix} SYNC")
            except QueryError:
                pass

    def drop_relation_maps(self) -> None:
        for m in self._maps.values():
            self._drop_maps(m["base"])
        self._maps = {}

    def finish_table(self, definition: dict) -> dict:
        return {}

    # ---- physical state ---------------------------------------------------
    def _merging_stage(self, stage: str) -> None:
        """A staging table merges (its copy of the target's settings blocks merges), and merges column by column.

        A horizontal merge reads every column of every source part at once: on a wide table one merge of a partition can
        hold most of a GB, and several side by side (with the copies) pass the server's memory limit. A vertical merge,
        which the server uses only from 131,072 rows and 11 columns on, holds a small fraction of that. The merged
        part is the same."""
        self.execute(f"ALTER TABLE {quote_table(stage)} RESET SETTING max_bytes_to_merge_at_max_space_in_pool")
        try:
            self.execute(f"ALTER TABLE {quote_table(stage)} MODIFY SETTING vertical_merge_algorithm_min_rows_to_activate = 1, "
                         "vertical_merge_algorithm_min_columns_to_activate = 1")
        except QueryError:
            pass                    # an engine or a server without these settings merges as it does

    def _too_many_partitions(self, name: str, n: int) -> bool:
        cap = int(getattr(self, "max_cut_partitions", MAX_CUT_PARTITIONS) or 0)
        if cap and n > cap:
            self.uncut[name] = n
            return True
        return False

    def _as_one_part_each(self, name: str, fill: str, params: dict | None = None, settings: dict | None = None) -> None:
        """Run `fill` (an INSERT whose target is written `{stage}`) and add its rows to `name` as exactly one part per partition.

        A wide-row insert is cut into many blocks, each a part, and background merges would then combine them at their
        own pace. Here the rows go to a staging table first, are merged there into one part per partition, and those parts
        are attached to the table. So every load step adds one part to each partition, like one day's merged inserts."""
        stage = f"{name}{STAGE_SUFFIX}"
        qs, qn = quote_table(stage), quote_table(name)
        self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
        self.execute(f"CREATE TABLE {qs} AS {qn}")
        try:
            self._merging_stage(stage)
            self.execute(fill.replace("{stage}", qs), params, settings=settings)
            table = stage.split(".")[-1]
            written = self.rows("SELECT partition_id, count() AS parts FROM system.parts WHERE database = {d:String} "
                                "AND table = {t:String} AND active GROUP BY partition_id ORDER BY partition_id", self._where(stage))
            if self._too_many_partitions(name, len(written)):
                self.execute(f"INSERT INTO {qn} SELECT * FROM {qs}")
                return
            several = [r["partition_id"] for r in written if int(r["parts"]) > 1]

            def merge(partition_id: str) -> None:
                self.execute(f"OPTIMIZE TABLE {qs} PARTITION ID {{p:String}} FINAL", {"p": partition_id},
                             settings={"alter_sync": 2, "optimize_throw_if_noop": 0})

            if several:         # partitions merge side by side: a merge is one thread, and compression is most of its work
                with ThreadPoolExecutor(max_workers=MERGE_WORKERS) as pool:
                    list(pool.map(merge, several))
            for r in written:
                self.execute(f"ALTER TABLE {qn} ATTACH PARTITION ID {{p:String}} FROM {qs}", {"p": r["partition_id"]})
        finally:
            self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")

    def load(self, name: str, statements: list[str]) -> None:
        """Run a table's generated INSERTs. With physical realism each one becomes one part per partition."""
        if "physical" not in self.realism or not self._is_merge_tree(name):
            for stmt in statements:
                self.execute(stmt)
            return
        head = f"INSERT INTO {quote_table(name)} "
        if name in self.time_plan and all(stmt.startswith(head) for stmt in statements):
            fills = [stmt[len(head):] for stmt in statements]
            direct = getattr(self, "ranged_load", "direct") == "direct" and all(_direct_body(f) is not None for f in fills)
            if not (direct and self._load_time_ranged_direct(name, fills, self.time_plan[name])):
                self._load_time_ranged(name, fills, self.time_plan[name])
            return
        if name in self.layout_plan and all(stmt.startswith(head) for stmt in statements):
            self._load_by_layout(name, [stmt[len(head):] for stmt in statements], self.layout_plan[name])
            return
        for stmt in statements:
            if not stmt.startswith(head):
                self.execute(stmt)
                continue
            self._as_one_part_each(name, "INSERT INTO {stage} " + stmt[len(head):])

    def _load_by_layout(self, name: str, fills: list[str], plan: dict) -> None:
        """Load a table so that each partition holds as many parts as the real partition of its age.

        Every load step goes to a staging table that is kept between the steps. A partition that should end with k parts
        is merged there and moved to the table k times, evenly spaced over the steps: the newest partitions after every
        step (many small parts), an old one once, at the end (one part). The age of a partition is counted in the real
        table's periods back from today. A partition whose id is not a period is moved after every step, as before."""
        from .. import sizes
        stage = f"{name}{STAGE_SUFFIX}"
        table = stage.split(".")[-1]
        qs, qn = quote_table(stage), quote_table(name)
        self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
        self.execute(f"CREATE TABLE {qs} AS {qn}")
        today = self._today()
        steps = len(fills)
        try:
            self._merging_stage(stage)
            for step, fill in enumerate(fills):
                self.execute(f"INSERT INTO {qs} {fill}")
                written = self.rows("SELECT partition_id, count() AS parts FROM system.parts WHERE database = {d:String} "
                                    "AND table = {t:String} AND active GROUP BY partition_id ORDER BY partition_id", self._where(stage))
                if self._too_many_partitions(name, len(written)):
                    continue                    # the rows stay in the stage; one INSERT after the last step
                due = []
                for r in written:
                    day = sizes.partition_day(r["partition_id"])
                    wanted = self._parts_wanted(plan, sizes.periods_back(plan["unit"], today, day)) if day else steps
                    if (step + 1) * wanted // steps > step * wanted // steps:
                        due.append(r)

                def merge(partition_id: str) -> None:
                    self.execute(f"OPTIMIZE TABLE {qs} PARTITION ID {{p:String}} FINAL", {"p": partition_id},
                                 settings={"alter_sync": 2, "optimize_throw_if_noop": 0})

                several = [r["partition_id"] for r in due if int(r["parts"]) > 1]
                if several:
                    with ThreadPoolExecutor(max_workers=MERGE_WORKERS) as pool:
                        list(pool.map(merge, several))
                for r in due:
                    self.execute(f"ALTER TABLE {qn} ATTACH PARTITION ID {{p:String}} FROM {qs}", {"p": r["partition_id"]})
                    self.execute(f"ALTER TABLE {qs} DROP PARTITION ID {{p:String}}", {"p": r["partition_id"]})
            if name in self.uncut:
                self.execute(f"INSERT INTO {qn} SELECT * FROM {qs}")
        finally:
            self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")

    def _load_time_ranged(self, name: str, fills: list[str], plan: dict) -> None:
        """Load a table so that each part of a partition holds one contiguous range of its time column (parts.py).

        The generated rows go first to a table of their own, partitioned as the target and sorted by the time column, so
        one range of time is one run of granules there. Then each partition is cut: k parts (the real count of the
        partition of its age, else the table's average, else the default), the oldest covering the largest share of the
        partition's time and each newer one `ratio` times the one before. Each range is copied to a staging table,
        merged there into one part and attached, oldest first, so the parts' block numbers follow time as in
        production. On a deduplicating table the newer versions of a share of a range's rows are copied with the next
        range. A partition is dropped from the rows table once it is cut, so the disk holds the table about once."""
        from .. import parts, sizes
        rows_table = quote_table(f"{name}{ROWS_SUFFIX}")
        qn = quote_table(name)
        col = plan["column"]
        key = f"assumeNotNull({quote_ident(col)})" if plan.get("nullable") else quote_ident(col)
        # a table with no partition key (its parts are cut by the sorting key's time column) is one partition: tuple()
        partition_by = (plan.get("partition_key") or "").strip() or "tuple()"
        self.execute(f"DROP TABLE IF EXISTS {rows_table} SYNC")
        self.execute(f"CREATE TABLE {rows_table} AS {qn} ENGINE = MergeTree PARTITION BY {partition_by} ORDER BY {key} "
                     f"SETTINGS {KEEP_PARTS}")
        today = self._today()
        layout = self.layout_plan.get(name)
        cut: dict = {"partitions": 0, "parts": 0, "duplicate_rows": 0}
        try:
            for fill in fills:
                self.execute(f"INSERT INTO {rows_table} {fill}")
            micros = f"toUnixTimestamp64Micro(toDateTime64({{f}}({quote_ident(col)}), 6, 'UTC'))"
            spans = self.rows(f"SELECT _partition_id AS p, count() AS rows, {micros.format(f='min')} AS lo, {micros.format(f='max')} AS hi "
                              f"FROM {rows_table} GROUP BY p ORDER BY p")
            share = float(plan.get("duplicate_share") or 0)
            if self._too_many_partitions(name, len(spans)):
                self.execute(f"INSERT INTO {qn} SELECT * FROM {rows_table}")
                cut.update(partitions=len(spans), parts=None, uncut="too_many_partitions")
                plan["built"] = cut
                return

            def between(lo: int | None, hi: int | None) -> str:
                said = ([f"{key} >= fromUnixTimestamp64Micro({int(lo)}, 'UTC')"] if lo is not None else []) \
                    + ([f"{key} < fromUnixTimestamp64Micro({int(hi)}, 'UTC')"] if hi is not None else [])
                return " AND ".join(said) or "1"

            def cut_partition(span: dict) -> tuple[int, int, int]:
                pid = str(span["p"])
                tag = f"codecop-cut-{uuid.uuid4().hex[:10]}"
                n_stmt = iter(range(1_000_000))
                copy = self._copy_settings(rows_table, pid)      # the width of this partition's rows
                day = sizes.partition_day(pid)
                if layout and day:
                    k = self._parts_wanted(layout, sizes.periods_back(layout["unit"], today, day))
                else:
                    k = int(plan.get("parts") or self.parts_plan.get(name) or 1)
                lo, hi = int(span["lo"] or 0), int(span["hi"] or 0)
                inner = parts.boundaries(lo, hi, min(k, max(int(span["rows"]), 1)), plan["ratio"])
                ranges = list(zip([None] + inner, inner + [None]))
                stage = f"{name}{STAGE_SUFFIX}{tag[-10:]}"
                qs = quote_table(stage)
                self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
                self.execute(f"CREATE TABLE {qs} AS {qn}")
                dups = 0
                try:
                    self._merging_stage(stage)
                    where = "_partition_id = {p:String}"
                    for j, (a, b) in enumerate(ranges):
                        self.execute(f"INSERT INTO {qs} SELECT * FROM {rows_table} WHERE {where} AND {between(a, b)}", {"p": pid},
                                     settings={**copy, "query_id": f"{tag}-{next(n_stmt)}"})
                        if j and share > 0:
                            # a newer version of some of the previous range's rows, written with this later part
                            pa, pb = ranges[j - 1]
                            self.execute(f"INSERT INTO {qs} SELECT * FROM {rows_table} WHERE {where} AND {between(pa, pb)} "
                                         f"AND cityHash64(_part, _part_offset) % 100000 < {int(share * 100000)}", {"p": pid},
                                         settings={**copy, "query_id": f"{tag}-{next(n_stmt)}"})
                        written = self.rows("SELECT count() AS parts, sum(rows) AS rows FROM system.parts WHERE database = {d:String} "
                                            "AND table = {t:String} AND active AND partition_id = {p:String}", {**self._where(stage), "p": pid})
                        if not written or not int(written[0]["parts"]):
                            continue
                        if int(written[0]["parts"]) > 1:
                            self.execute(f"OPTIMIZE TABLE {qs} PARTITION ID {{p:String}} FINAL", {"p": pid},
                                         settings={"alter_sync": 2, "optimize_throw_if_noop": 0})
                        self.execute(f"ALTER TABLE {qn} ATTACH PARTITION ID {{p:String}} FROM {qs}", {"p": pid})
                        self.execute(f"ALTER TABLE {qs} DROP PARTITION ID {{p:String}}", {"p": pid})
                    if share > 0:
                        dups = int(self._http(f"SELECT count() FROM {qn} WHERE _partition_id = {{p:String}}", {"p": pid}).strip() or 0) - int(span["rows"])
                    peak = self._peak_memory(tag, stage)
                finally:
                    self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
                self.execute(f"ALTER TABLE {rows_table} DROP PARTITION ID {{p:String}}", {"p": pid})
                return len(ranges), max(dups, 0), peak

            # the largest partition is cut alone first and what it held is measured: as many cuts then run side by
            # side as the server's memory holds (at most load_workers). A table of many wide columns can hold GBs per
            # cut, a narrow one a few hundred MB: a fixed number of workers is wrong for one or the other.
            spans = sorted(spans, key=lambda x: -int(x["rows"]))
            done = [cut_partition(spans[0])] if spans else []
            peak = max((d[2] for d in done), default=0)
            budget = self._load_memory_budget()
            most = max(int(self.load_workers or 1), 1)
            workers = max(min(most, int(budget // peak)), 1) if peak and budget else most
            with ThreadPoolExecutor(max_workers=workers) as pool:
                done += list(pool.map(cut_partition, spans[1:]))
            cut.update(workers=workers, peak_bytes=peak, memory_budget_bytes=budget)
            cut.update(partitions=len(done), parts=sum(d[0] for d in done), duplicate_rows=sum(d[1] for d in done))
        finally:
            self.execute(f"DROP TABLE IF EXISTS {rows_table} SYNC")
        plan["built"] = cut

    def _load_time_ranged_direct(self, name: str, fills: list[str], plan: dict) -> bool:
        """_load_time_ranged without the table of generated rows (`[bench] ranged_load = "direct"`). False when this
        table can not take it (its partition key reads more than the time column): then nothing was written.

        The copy path writes every generated row once to a table sorted by time, then reads each range of it back into a
        staging table: the whole table is written, compressed and read twice before the merge, and with wide rows each
        range read also takes the boundary granules of every unmerged part of that table (several times the copied bytes read
        in a large load). Here only each row's number and time go first to a narrow table partitioned like the target (so
        its partition ids are the target's); then each range is generated straight into the staging table from its row
        numbers. A value depends on its row number only (datagen) and the clock is fixed for the whole load, so every
        row is the one the copy path writes. Ranges, merges, attaches and duplicate versions are as in _load_time_ranged."""
        from .. import parts, sizes
        body, tail = _direct_body(fills[0])
        cols = fills[0][:fills[0].index(") ") + 1]
        keys_table = quote_table(f"{name}{KEYS_SUFFIX}")
        qn = quote_table(name)
        col = plan["column"]
        key = f"assumeNotNull({quote_ident(col)})" if plan.get("nullable") else quote_ident(col)
        partition_by = (plan.get("partition_key") or "").strip() or "tuple()"
        saved, self.clock = self.clock, self._now64()
        try:
            body = self.frozen(body)          # one instant for the whole load: a row's time is the same in every statement
        finally:
            self.clock = saved
        generated = re.search(r"\bnumbers\(\d+, \d+\)", body).group(0)
        numbered = re.sub(r"\bSELECT\s", "SELECT number AS codecop_n, ", body, count=1)
        self.execute(f"DROP TABLE IF EXISTS {keys_table} SYNC")
        try:
            self.execute(f"CREATE TABLE {keys_table} ENGINE = MergeTree PARTITION BY {partition_by} ORDER BY {key} "
                         f"AS SELECT codecop_n, {quote_ident(col)} FROM ({numbered}) WHERE 0")
        except QueryError:
            return False            # the partition key reads other columns: the copy path
        micros = f"toUnixTimestamp64Micro(toDateTime64({{f}}({quote_ident(col)}), 6, 'UTC'))"
        today = self._today()
        layout = self.layout_plan.get(name)
        cut: dict = {"partitions": 0, "parts": 0, "duplicate_rows": 0, "path": "direct"}
        share = float(plan.get("duplicate_share") or 0)
        try:
            for fill in fills:
                m = re.search(r"\bnumbers\(\d+, \d+\)", fill)
                if m:
                    self.execute(f"INSERT INTO {keys_table} SELECT codecop_n, {quote_ident(col)} FROM ({numbered.replace(generated, m.group(0), 1)})")
            spans = self.rows(f"SELECT _partition_id AS p, count() AS rows, {micros.format(f='min')} AS lo, {micros.format(f='max')} AS hi "
                              f"FROM {keys_table} GROUP BY p ORDER BY p")

            def between(lo: int | None, hi: int | None) -> str:
                said = ([f"{key} >= fromUnixTimestamp64Micro({int(lo)}, 'UTC')"] if lo is not None else []) \
                    + ([f"{key} < fromUnixTimestamp64Micro({int(hi)}, 'UTC')"] if hi is not None else [])
                return " AND ".join(said) or "1"

            def rows_of(pid: str, cond: str) -> str:
                return body.replace(generated, f"(SELECT codecop_n AS number FROM {keys_table} WHERE _partition_id = '{pid}' AND {cond})", 1)

            def plan_of(span: dict) -> list:
                """The partition's ranges of time, oldest first (as _load_time_ranged cuts them)."""
                pid = str(span["p"])
                day = sizes.partition_day(pid)
                if layout and day:
                    k = self._parts_wanted(layout, sizes.periods_back(layout["unit"], today, day))
                else:
                    k = int(plan.get("parts") or self.parts_plan.get(name) or 1)
                lo, hi = int(span["lo"] or 0), int(span["hi"] or 0)
                inner = parts.boundaries(lo, hi, min(k, max(int(span["rows"]), 1)), plan["ratio"])
                return list(zip([None] + inner, inner + [None]))

            def prepare(task: tuple) -> tuple[str, int]:
                """One range of one partition made into one part, in a staging table of its own: (the table, the most
                memory one of its statements held). Ranges are independent until they are attached, so they are made
                side by side: a generating INSERT and a merge each run on about one core."""
                pid, j, ranges = task
                a, b = ranges[j]
                tag = f"codecop-cut-{uuid.uuid4().hex[:10]}"
                stage = f"{name}{STAGE_SUFFIX}{tag[-10:]}"
                qs = quote_table(stage)
                self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
                self.execute(f"CREATE TABLE {qs} AS {qn}")
                try:
                    # the stage keeps the table's no-merge setting while it is written: a background merge of the
                    # blocks still coming in is work the final merge does again (on one copy path a third of
                    # the merge time); merges are allowed, column by column, just before that merge
                    # the generating INSERT carries its block sizes, from the profile's row width (tail)
                    self.execute(f"INSERT INTO {qs} {cols} {rows_of(pid, between(a, b))}{tail}", settings={"query_id": f"{tag}-0"})
                    if j and share > 0:
                        # a newer version of some of the previous range's rows (the same rows: the same numbers)
                        pa, pb = ranges[j - 1]
                        self.execute(f"INSERT INTO {qs} {cols} {rows_of(pid, between(pa, pb) + f' AND cityHash64(codecop_n) % 100000 < {int(share * 100000)}')}{tail}",
                                     settings={"query_id": f"{tag}-1"})
                    written = self.rows("SELECT count() AS parts FROM system.parts WHERE database = {d:String} "
                                        "AND table = {t:String} AND active AND partition_id = {p:String}", {**self._where(stage), "p": pid})
                    if written and int(written[0]["parts"]) > 1:
                        self._merging_stage(stage)
                        self.execute(f"OPTIMIZE TABLE {qs} PARTITION ID {{p:String}} FINAL", {"p": pid},
                                     settings={"alter_sync": 2, "optimize_throw_if_noop": 0})
                    return stage, self._peak_memory(tag, stage)
                except BaseException:
                    self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")
                    raise

            def attach(pid: str, stage: str) -> None:
                qs = quote_table(stage)
                try:
                    if self.rows("SELECT count() AS n FROM system.parts WHERE database = {d:String} AND table = {t:String} AND active",
                                 self._where(stage))[0]["n"]:
                        self.execute(f"ALTER TABLE {qn} ATTACH PARTITION ID {{p:String}} FROM {qs}", {"p": pid})
                finally:
                    self.execute(f"DROP TABLE IF EXISTS {qs} SYNC")

            spans = sorted(spans, key=lambda x: -int(x["rows"]))
            ranges_of = {str(s["p"]): plan_of(s) for s in spans}
            tasks = [(str(s["p"]), j, ranges_of[str(s["p"])]) for s in spans for j in range(len(ranges_of[str(s["p"])]))]
            # the first range alone: what it held decides how many run side by side (the memory budget, at most
            # load_workers), as the copy path measures its first partition
            made: dict = {}
            peak = 0
            if tasks:
                made[tasks[0][:2]] = prepare(tasks[0])
                peak = made[tasks[0][:2]][1]
            budget = self._load_memory_budget()
            most = max(int(self.load_workers or 1), 1)
            workers = max(min(most, int(budget // peak)), 1) if peak and budget else most
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {t[:2]: pool.submit(prepare, t) for t in tasks[1:]}
                try:
                    for s in spans:
                        pid = str(s["p"])
                        # oldest range first, so block numbers follow time as in production
                        for j in range(len(ranges_of[pid])):
                            stage, held = made.pop((pid, j)) if (pid, j) in made else futures.pop((pid, j)).result()
                            peak = max(peak, held)
                            attach(pid, stage)
                finally:
                    for f in futures.values():       # a failure: what the others made is dropped, not left behind
                        try:
                            self.execute(f"DROP TABLE IF EXISTS {quote_table(f.result()[0])} SYNC")
                        except BaseException:        # noqa: BLE001
                            pass
            dups = 0
            if share > 0:
                dups = int(self._http(f"SELECT count() FROM {qn}").strip() or 0) - sum(int(s["rows"]) for s in spans)
            cut.update(workers=workers, peak_bytes=peak, memory_budget_bytes=budget, partitions=len(spans), parts=len(tasks),
                       duplicate_rows=max(dups, 0))
        finally:
            self.execute(f"DROP TABLE IF EXISTS {keys_table} SYNC")
        plan["built"] = cut
        return True

    def _peak_memory(self, tag: str, stage: str) -> int:
        """The most memory one statement of a cut held: its copies (query_log, by query id) and its merges (part_log)."""
        try:
            self._http("SYSTEM FLUSH LOGS")
            r = self.rows("SELECT greatest(ifNull((SELECT max(memory_usage) FROM system.query_log WHERE query_id LIKE {q:String} "
                          "AND type != 'QueryStart'), 0), ifNull((SELECT max(peak_memory_usage) FROM system.part_log WHERE database = {d:String} "
                          "AND table = {t:String} AND event_type = 'MergeParts'), 0)) AS peak", {"q": f"{tag}-%", **self._where(stage)})
            return int(r[0]["peak"] or 0) if r else 0
        except (QueryError, ValueError, TypeError):
            return 0

    def server_now(self) -> str:
        """The server's time, for memory_peak_since."""
        return self._http("SELECT toString(now64(6))").strip()

    def memory_peak_since(self, since: str) -> int:
        """The most memory the server held since `since` (server_now): the largest statement (query_log), the largest
        merge (part_log), and what it holds now (MemoryTracking). 0 when the logs can not be read."""
        try:
            self._http("SYSTEM FLUSH LOGS")
        except QueryError:
            pass
        peak = 0
        # each source on its own: a server without part_log (or with another column) still gives the others
        for sql in ("SELECT max(memory_usage) AS v FROM system.query_log WHERE event_time >= toDateTime(left({s:String}, 19)) AND type != 'QueryStart'",
                    "SELECT max(peak_memory_usage) AS v FROM system.part_log WHERE event_time >= toDateTime(left({s:String}, 19))",
                    "SELECT value AS v FROM system.metrics WHERE metric = 'MemoryTracking'",
                    # the RSS the server's limit check reads, sampled each second (what the tracker above does not count)
                    "SELECT max(value) AS v FROM system.asynchronous_metric_log WHERE metric = 'MemoryResident' "
                    "AND event_time >= toDateTime(left({s:String}, 19))"):
            try:
                r = self.rows(sql, {"s": since})
                peak = max(peak, int(float(r[0]["v"] or 0)) if r else 0)
            except (QueryError, ValueError, TypeError, KeyError):
                continue
        return peak

    def release(self, tables: list[str]) -> None:
        """Drop tables no later group reads, and the caches that hold their marks and blocks: their disk and memory go to
        the next group (bench.run, groups)."""
        for name in tables:
            try:
                self.execute(f"DROP TABLE IF EXISTS {quote_table(name)} SYNC")
            except QueryError:
                pass
            self._drop_full_width(name)
        self.restarted_resident = 0         # the tables a restarted server held are gone: a fresh server is the floor again
        self.drop_caches()

    def full_width_sample(self, name: str, statements: list[str]) -> str:
        """Run `statements` (the table's generating INSERTs without filler) into a table of their own beside `name`: rows
        with full content for the insert-side measurements (writecost.measure) of a table whose unread columns hold
        filler. Returns the sample's name."""
        sample = f"{name}{FULL_SUFFIX}"
        qs, head = quote_table(sample), f"INSERT INTO {quote_table(name)} "
        self._drop_full_width(name)
        self.execute(f"CREATE TABLE {qs} AS {quote_table(name)}")
        for stmt in statements:
            if stmt.startswith(head):
                self.execute(f"INSERT INTO {qs} " + stmt[len(head):])
        self.full_width[name] = sample
        return sample

    def _note_filled_read(self, sql: str) -> None:
        """A measured statement that names a column holding filler (bench.ReadColumns missed it): recorded, once per
        statement, in `filled_reads`. Its rows and bytes read are those of the full table (the filler has the column's
        length); the values it compares are not."""
        if "system." in sql[:400]:
            return
        words = None
        for table, cols in self.filled_columns.items():
            short = table.split(".")[-1]
            if short not in sql:
                continue
            if words is None:
                words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", sql)}
            hit = sorted(c for c in cols if c.lower() in words)
            if hit:
                mark = hashlib.sha1(sql.encode()).hexdigest()[:12]
                seen = self.__dict__.setdefault("filled_reads", [])
                if not any(r["statement"] == mark for r in seen):
                    seen.append({"table": table, "columns": hit, "statement": mark, "sql_head": re.sub(r"\s+", " ", sql[:160])})

    def _drop_full_width(self, name: str) -> None:
        (getattr(self, "filled_columns", None) or {}).pop(name, None)
        sample = (getattr(self, "full_width", None) or {}).pop(name, None)
        if sample:
            try:
                self.execute(f"DROP TABLE IF EXISTS {quote_table(sample)} SYNC")
            except QueryError:
                pass

    # ---- memory held by the server between loads -------------------------------------------------
    # After a load the server's RSS stays well above a fresh server's, after every table is dropped and after SYSTEM DROP
    # MARK / UNCOMPRESSED / QUERY / PRIMARY INDEX / QUERY CONDITION / PAGE / MMAP / COMPILED EXPRESSION CACHE and SYSTEM
    # JEMALLOC PURGE: jemalloc keeps the memory allocated while MemoryTracking reports far less, so it is not a cache and
    # not freed pages, and only a restart gives it back. The server's limit check reads that RSS ("would use ... current
    # RSS: ..."), so after a few wide tables a load can fail with code 241 whatever it needs itself. max_server_memory_usage
    # is not fixed either: it follows the memory the host has free, which moves while other containers run.
    restart_rss_share = 0.4          # setting bench.restart_rss_share: restart when RSS is above this share of the limit ...
    restart_rss_growth = 300_000_000  # ... and this many bytes above a fresh server's (setting bench.restart_rss_growth_bytes)

    def memory_state(self) -> dict:
        """{resident, limit, available, tracked}: the server's RSS, its memory limit now, the memory the host has
        available, and what the server's own tracker counts. Zeros when they can not be read."""
        out = {"resident": 0, "limit": 0, "available": 0, "tracked": 0}
        try:
            for r in self.rows("SELECT metric, value FROM system.asynchronous_metrics WHERE metric IN ('MemoryResident', 'OSMemoryAvailable')"):
                out["resident" if r["metric"] == "MemoryResident" else "available"] = int(float(r["value"]))
            r = self.rows("SELECT value FROM system.metrics WHERE metric = 'MemoryTracking'")
            out["tracked"] = int(float(r[0]["value"])) if r else 0
            r = self.rows("SELECT value FROM system.server_settings WHERE name = 'max_server_memory_usage'")
            out["limit"] = int(float(r[0]["value"])) if r else 0
            self.limit_seen = max(int(getattr(self, "limit_seen", 0) or 0), out["limit"])
        except QueryError as e:
            # a server at its limit refuses even this query ("memory limit exceeded"): that is the state to act on
            out["refused"] = "memory limit" in str(e).lower() or "241" in str(e)
        except SandboxError:
            pass            # not up even after a revive (_http): zeros; the next load or measure says it was lost
        except (ValueError, KeyError, IndexError):
            pass
        return out

    def restart_server(self, why: str) -> dict:
        """Restart the server in its container: the tables on disk stay, the memory it held is given back. A recorded
        event ({why, resident_before, resident_after, seconds}), not a failure; `restarts` lists them."""
        before = self.memory_state()
        started = time.monotonic()
        subprocess.run([self.runtime, "restart", "-t", "30", self.name], capture_output=True)
        if not self._wait_ready(120):
            raise SandboxError(f"The sandbox server did not come back after a restart ({why}).")
        time.sleep(1.5)         # the asynchronous metrics are read once a second
        if not self._wait_ready(60):
            raise SandboxError(f"The sandbox server did not stay up after a restart ({why}).")
        after = self.memory_state()
        event = {"why": why, "resident_before": before["resident"], "resident_after": after["resident"],
                 "limit_before": before["limit"], "limit_after": after["limit"], "seconds": round(time.monotonic() - started, 1)}
        self.restarts = getattr(self, "restarts", []) + [event]
        # what a restarted server holds with the tables now loaded: the floor a later restart must be well above to help
        # (a restart can give back almost nothing: the loaded tables' own memory, not memory kept from earlier loads)
        self.restarted_resident = after["resident"]
        return event

    def bound_memory(self, stage: str, force: bool = False) -> dict | None:
        """Give memory back before a load: the caches and the allocator's free pages, then, when the server still holds
        more than `restart_rss_share` of its limit and `restart_rss_growth` over a fresh server, a restart. Returns the
        restart event, or None when none was needed."""
        self.drop_caches()
        state = self.memory_state()
        fresh = max(getattr(self, "fresh_resident", 0) or 0, getattr(self, "restarted_resident", 0) or 0)
        if state.get("refused"):
            return self.restart_server(f"{stage}: the server refused a metrics query, it is at its memory limit")
        if not state["resident"] or not state["limit"]:
            return self.restart_server(f"{stage}: forced") if force else None
        high = state["resident"] > state["limit"] * float(self.restart_rss_share) and state["resident"] > fresh + int(self.restart_rss_growth)
        if force or high:
            why = (f"{stage}: the server held {state['resident'] / 1e6:,.0f} MB of {state['limit'] / 1e6:,.0f} MB allowed "
                   f"({state['tracked'] / 1e6:,.0f} MB in use by its tracker)")
            return self.restart_server(why)
        return None

    wait_memory_s = 180              # setting bench.wait_for_memory_s: after code 241, how long to wait for the host's memory
    wait_memory_bytes = 1_500_000_000  # ... until the server's limit is this far above what it holds (bench.wait_for_memory_bytes)

    def wait_for_memory(self) -> dict:
        """After a load passed the limit: wait (at most `wait_memory_s`) until the limit, which follows the host's free memory,
        is `wait_memory_bytes` above what the server holds. Returns {waited_s, headroom}."""
        started = time.monotonic()
        state = self.memory_state()
        if getattr(self, "memory_cap", 0):
            # a capped container (clickhouse_server.py): its limit is fixed, other containers' memory does not move it
            return {"waited_s": 0.0, "headroom": state["limit"] - state["resident"]}
        while state["limit"] and state["limit"] - state["resident"] < int(self.wait_memory_bytes) and time.monotonic() - started < float(self.wait_memory_s):
            time.sleep(5)
            state = self.memory_state()
        return {"waited_s": round(time.monotonic() - started, 1), "headroom": state["limit"] - state["resident"]}

    def drop_caches(self) -> None:
        for statement in ("SYSTEM DROP MARK CACHE", "SYSTEM DROP UNCOMPRESSED CACHE", "SYSTEM DROP QUERY CACHE",
                          "SYSTEM JEMALLOC PURGE"):     # the allocator keeps freed memory as the server's RSS until purged
            try:
                self.execute(statement)
            except (QueryError, SandboxError):
                pass

    def neighbours(self) -> dict:
        """Other containers running on the same host (a shared host): {containers, memory_bytes}. Counts only, no
        names: the memory they hold is memory the server's limit (it follows the host's free memory) does not have."""
        try:
            text = subprocess.run([self.runtime, "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
                                  capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            return {"containers": 0, "memory_bytes": 0, "known": False}
        count, held = 0, 0
        units = {"b": 1, "kb": 1e3, "kib": 1024, "mb": 1e6, "mib": 2 ** 20, "gb": 1e9, "gib": 2 ** 30}
        for line in text.splitlines():
            name, _, usage = line.partition("\t")
            if not name.strip() or name.strip() == self.name:
                continue
            count += 1
            m = re.match(r"\s*([\d.]+)\s*([a-zA-Z]+)", usage)
            if m:
                held += int(float(m.group(1)) * units.get(m.group(2).lower(), 1))
        return {"containers": count, "memory_bytes": held, "known": True}

    def plan_memory_budget(self) -> int:
        """The budget a load group is planned against: `load_memory_share` of the largest limit the server had this run.
        The limit follows the host's free memory: planned on a moment when other containers hold most of the host,
        every table of a scale would be cut to a few rows. A load that then passes the momentary limit is retried (bench)."""
        now = self._load_memory_budget()
        seen = int(getattr(self, "limit_seen", 0) or 0)
        return max(now, int(seen * self.load_memory_share))

    def _load_memory_budget(self) -> int:
        """Bytes the cuts may hold side by side: `load_memory_share` of the server's own memory limit (0 when unknown)."""
        try:
            r = self.rows("SELECT value FROM system.server_settings WHERE name = 'max_server_memory_usage'")
            limit = int(float(r[0]["value"])) if r else 0
        except (QueryError, SandboxError, ValueError):
            limit = 0
        if not limit:
            limit = int((self.query_limits or {}).get("max_memory_usage") or 0) * 2
        return int(limit * self.load_memory_share)

    def _copy_settings(self, source: str, partition: str | None = None) -> dict:
        """Block sizes for an INSERT ... SELECT that copies rows of `source`, from its real row width: a block holds about
        `copy_block_bytes` of uncompressed data (bench.copy_block_bytes) whatever the width of a row.

        A copy writes all its rows to one partition, so each part written gets the whole block; a generating INSERT
        spreads a block over a dozen partitions. Measured on a wide table (over a hundred columns, rows of several kB): one copy
        of a partition held GBs at the server's defaults and at 64 MB blocks, about a hundred MB at 4 MB. Smaller blocks are not
        the answer: the merged part keeps granules no larger than the copied blocks (rows per mark fell from about 250
        to under 100 at 4 MB), and rows read follow granules. So the blocks stay at 64 MB and the number of cuts run
        side by side is measured instead (_load_time_ranged). The width is that of `partition`, or of the widest
        partition (rows grow with the width of their age, sizes.py)."""
        r = self.rows("SELECT max(w) AS w FROM (SELECT sum(data_uncompressed_bytes) / greatest(sum(rows), 1) AS w FROM system.parts "
                      "WHERE database = {d:String} AND table = {t:String} AND active AND (partition_id = {p:String} OR {p:String} = '') "
                      "GROUP BY partition_id)", {**self._where(source), "p": partition or ""})
        from ..datagen import block_settings
        return block_settings(float(r[0]["w"] or 0) if r else 0, self.copy_block_bytes)

    def _is_merge_tree(self, name: str) -> bool:
        r = self.rows("SELECT engine FROM system.tables WHERE database = {d:String} AND name = {t:String}", self._where(name))
        return bool(r) and r[0]["engine"].endswith("MergeTree")

    def add_versions(self, definition: dict, share: float | None) -> dict:
        """Physical state of a deduplicating table: write a share of its rows a second time, as newer versions.

        A ReplacingMergeTree in production always holds rows that exist in several parts until a merge removes them.
        FINAL has to merge those at read time, and a query without FINAL sees them. A freshly generated table has none,
        so FINAL there is nearly free. `share` None means the stated default. Returns what was done, for the bench record."""
        name = definition["name"]
        if "physical" not in self.realism or not self._is_merge_tree(name):
            return {}
        done: dict = {}
        timed = self.time_plan.get(name) or {}
        if DEDUPLICATING.search(definition.get("create_sql") or "") and timed.get("built"):
            # the versions were written with the parts cut by time (_load_time_ranged): one part later than the row
            done = {"duplicate_share": timed["duplicate_share"], "duplicate_share_basis": timed["duplicate_share_basis"],
                    "duplicate_rows": timed["built"]["duplicate_rows"], "duplicate_placement": "the next newer part of the same partition"}
        elif DEDUPLICATING.search(definition.get("create_sql") or ""):
            used = DEFAULT_DUPLICATE_SHARE if share is None else min(max(float(share), 0.0), 0.9)
            if used > 0:
                self._as_one_part_each(name, f"INSERT INTO {{stage}} SELECT * FROM {quote_table(name)} WHERE rand(7) % 100000 < {int(used * 100000)}",
                                       settings=self._copy_settings(name))
            done = {"duplicate_share": used, "duplicate_share_basis": "default" if share is None else "profile"}
        layout = self.rows("SELECT count() / greatest(uniqExact(partition_id), 1) AS per_partition FROM system.parts "
                           "WHERE database = {d:String} AND table = {t:String} AND active", self._where(name))
        return {**done, "parts_per_partition": round(float(layout[0]["per_partition"]), 1) if layout else 0, **self._layout_built(name)}

    def _layout_built(self, name: str) -> dict:
        """What the load made of the real part layout, for the bench record: the sandbox's parts in its newest and in
        its oldest partition beside the real table's, and rows per mark. Counts only; no partition is named."""
        plan = self.layout_plan.get(name)
        timed = self.time_plan.get(name) or {}
        if not plan and not timed.get("built"):
            return {}
        built = self.rows("SELECT partition_id, count() AS parts, sum(rows) AS rows, sum(marks) AS marks FROM system.parts "
                          "WHERE database = {d:String} AND table = {t:String} AND active GROUP BY partition_id "
                          "ORDER BY partition_id DESC", self._where(name))
        if not built:
            return {}
        rows, marks = sum(int(r["rows"]) for r in built), sum(int(r["marks"]) for r in built)
        out = {"partitions": len(built), "newest_parts": int(built[0]["parts"]), "oldest_parts": int(built[-1]["parts"]),
               "most_parts_built": int(self.max_parts_per_partition), "rows_per_mark": round(rows / marks, 1) if marks else None}
        if plan:
            real = [p for p in plan.get("parts") or [] if p]
            out = {"basis": "real parts per partition, by age", "unit": plan["unit"], **out,
                   "real_newest_parts": real[0] if real else None, "real_oldest_parts": plan.get("older") or (real[-1] if real else None),
                   "real_rows_per_mark": plan.get("rows_per_mark")}
        else:
            out = {"basis": timed.get("layout_basis") or "default", **out}
        if timed.get("built"):
            # each part holds one range of the time column (parts.py): the shape it was cut to, and the newest partition's
            # parts as built, oldest first, as shares of its rows (counts only; no partition is named)
            newest = self.rows("SELECT rows FROM system.parts WHERE database = {d:String} AND table = {t:String} AND active "
                               "AND partition_id = {p:String} ORDER BY min_block_number", {**self._where(name), "p": built[0]["partition_id"]})
            total = sum(int(r["rows"]) for r in newest) or 1
            out.update(parts_hold="time ranges", time_column=timed["column"], time_column_basis=timed["basis"],
                       part_size_ratio=round(float(timed["ratio"]), 4), part_size_basis=timed.get("ratio_basis") or "default",
                       newest_part_shares=[round(int(r["rows"]) / total, 4) for r in newest],
                       cut_workers=timed["built"].get("workers"), cut_peak_bytes=timed["built"].get("peak_bytes"))
        return {"part_layout": out}

    def apply_setup(self, statements: list[str]) -> list[str]:
        """Run a variant's setup. Returns notes on what the sandbox had to add for it to run.

        A projection on a ReplacingMergeTree (or another deduplicating engine) is refused until the table says what a
        merge does with it: `deduplicate_merge_projection_mode`. The sandbox sets it to `rebuild`, the mode that keeps
        the projection correct, and says so: production needs the same setting before the migration."""
        notes: list[str] = []
        for stmt in statements:
            stmt = local_engine_setup(stmt.strip().rstrip(";"))      # a Shared*/Replicated* engine has no cluster here
            source = COPY_AS.match(stmt)
            scaled = self._granularity_of(source.group(1)) if source else None
            if scaled:
                # CREATE TABLE copy AS t ENGINE = ... takes the columns, not t's settings: the copy gets t's scaled granules
                stmt = with_merge_settings(stmt, {k: scaled[k] for k in ("index_granularity", "index_granularity_bytes") if k in scaled})
            copy = PLAIN_COPY.match(stmt)
            if copy and "physical" in self.realism and self._is_merge_tree(copy.group(1).strip("`\"")) \
                    and self._is_merge_tree(copy.group(2).strip("`\"")):
                self._copy_by_part(copy.group(1), copy.group(2))
                continue
            if copy:
                # a re-keyed copy whose columns the agent wrote in another order: SELECT * maps them by position
                stmt = f"INSERT INTO {copy.group(1)} {self._copy_columns(copy.group(1), copy.group(2))} FROM {copy.group(2)}"
            try:
                self.execute(stmt, settings={"mutations_sync": 2})
            except QueryError as e:
                added = ADDED.match(stmt)
                gate = re.search(r"[Ss]et (?:setting )?[`']?(allow_\w+)[`']? ?= ?1", str(e))
                if gate and gate.group(1) not in self.session_settings:
                    # an index type the server holds behind a switch (a text index): on for the session, and said
                    self.session_settings[gate.group(1)] = 1
                    notes.append(f"the server allows this setup only with {gate.group(1)} = 1: set for the sandbox session; production needs it too")
                    self.execute(stmt, settings={"mutations_sync": 2})
                    continue
                if not (added and "deduplicate_merge_projection_mode" in str(e) and added.group(1) not in self._projection_mode):
                    raise
                table = added.group(1)
                self.execute(f"ALTER TABLE {table} MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild'")
                self._projection_mode.add(table)
                notes.append(f"needs the table setting deduplicate_merge_projection_mode = 'rebuild' on {table.strip('`')}: a "
                             "deduplicating engine refuses a projection without it. Set in the sandbox; the migration must set it too")
                self.execute(stmt, settings={"mutations_sync": 2})
            created = CREATED.match(stmt)
            if created and created.group(1).upper() == "TABLE" and "physical" in self.realism:
                self._keep_parts(created.group(2))
        return notes

    def undo_setup(self, statements: list[str]) -> None:
        for stmt in undo_statements(statements):
            try:
                self.execute(stmt)
            except QueryError:
                pass
        for table in sorted(getattr(self, "_projection_mode", ())):
            try:
                self.execute(f"ALTER TABLE {table} RESET SETTING deduplicate_merge_projection_mode")
            except QueryError:
                pass
        self._projection_mode = set()

    def _copy_columns(self, target: str, source: str) -> str:
        """`(a, b) SELECT a, b`: the columns of `target` a row can be written to that `source` has, by name. A copy written
        SELECT * maps columns by position, and a re-keyed copy whose definition lists them in another order fails (UUID
        into DateTime64) or, worse, loads the wrong values. Falls back to `SELECT *` when the columns can not be read."""
        try:
            into = self.column_types(target.strip("`\""))
            have = self.column_types(source.strip("`\""))
        except QueryError:
            return "SELECT *"
        return copy_columns(into, have)

    def _copy_by_part(self, target: str, source: str) -> None:
        """Copy a table so that the copy has as many parts per partition as the original, duplicate versions included.

        One INSERT ... SELECT * would leave the copy to background merges, which combine its parts and remove every
        duplicate version: a re-keyed copy would then win under FINAL only because it is tidier than the table it
        replaces. The n-th part of every partition is copied together and becomes the n-th part of the copy."""
        table = source.strip("`\"").split(".")[-1]
        parts = self.rows("SELECT name, row_number() OVER (PARTITION BY partition_id ORDER BY min_block_number, name) AS n FROM system.parts "
                          "WHERE database = {d:String} AND table = {t:String} AND active", self._where(source))
        rounds: dict[int, list[str]] = {}
        for r in parts:
            rounds.setdefault(int(r["n"]), []).append(r["name"])
        if not rounds or len(rounds) > 4 * MAX_PARTS_PER_PARTITION:
            self.execute(f"INSERT INTO {target} {self._copy_columns(target, source)} FROM {source}", settings={"mutations_sync": 2})
            return
        cols = self._copy_columns(target, source)
        copy = self._copy_settings(table)
        for n in sorted(rounds):
            names = ", ".join("'" + x.replace("'", "") + "'" for x in rounds[n])
            self._as_one_part_each(target.strip("`\""), f"INSERT INTO {{stage}} {cols} FROM {source} WHERE _part IN ({names})", settings=copy)

    def wait_idle(self, timeout_s: int = 60) -> None:
        """Wait for background merges to finish: they hold memory an insert may need."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if self._http("SELECT count() FROM system.merges").strip() == "0":
                    return
            except QueryError:
                return
            time.sleep(1.0)

    def storage_bytes(self, tables: list[str], setup_sql: list[str]) -> int:
        created = [m.group(2).replace("`", "").replace('"', "") for s in setup_sql if (m := CREATED.match(s))]
        return sum(self.table_stats(t).get("bytes_on_disk", 0) for t in list(tables) + created)

    def _where(self, name: str) -> dict:
        """The `d` (database) and `t` (table) parameters of a system-table lookup for `name`: a database-qualified
        name (`app.runs`) lives in its own database, not in the session's."""
        bare = name.replace("`", "").replace('"', "")
        db, _, table = bare.rpartition(".")
        return {"d": db or self.database, "t": table}

    def table_stats(self, table: str) -> dict:
        r = self.rows(
            "SELECT sum(rows) AS rows, sum(bytes_on_disk) AS bytes_on_disk, sum(data_uncompressed_bytes) AS uncompressed, "
            "count() AS parts FROM system.parts WHERE database = {d:String} AND table = {t:String} AND active",
            self._where(table))
        return {k: int(v) for k, v in r[0].items()} if r else {}

    def free_bytes(self) -> int:
        r = self.rows("SELECT free_space FROM system.disks WHERE name = 'default'")
        return int(r[0]["free_space"]) if r else 0

    # ---- measurement ----------------------------------------------------
    def freeze_clock(self) -> str:
        """Fix the instant `now()` stands for in every measured query from here on, and return it.

        A baseline and its variant run seconds apart; with `created_at >= now() - INTERVAL 1 DAY` the window moves
        between the two and rows fall out of it, so a projection that can not change a result seems to."""
        self.clock = self._now64()
        return self.clock

    def _now64(self) -> str:
        """The server's now, or the data clock of saved test data (testdata.py): the instant the data is generated against."""
        data_clock = getattr(self, "data_clock", "")
        return f"{data_clock}.000000" if data_clock else self._http("SELECT toString(now64(6, 'UTC'))").strip()

    def _today(self) -> date:
        data_clock = getattr(self, "data_clock", "")
        return date.fromisoformat(data_clock[:10]) if data_clock else date.fromisoformat(self._http("SELECT toString(today())").strip())

    def frozen(self, sql: str) -> str:
        """The statement with every reading of the clock replaced by the frozen instant (see freeze_clock)."""
        if not self.clock:
            return sql
        seconds = self.clock.split(".")[0]

        def change(text: str) -> str:
            text = re.sub(r"\bnow64\s*\(\s*(\d+)?\s*(?:,\s*'[^']*'\s*)?\)", lambda m: f"toDateTime64('{self.clock}', {m.group(1) or 3}, 'UTC')",
                          text, flags=re.I)
            text = re.sub(r"\b(?:now|current_timestamp)\s*\(\s*\)|\bCURRENT_TIMESTAMP\b(?!\s*\()", f"toDateTime('{seconds}', 'UTC')", text, flags=re.I)
            text = re.sub(r"\b(?:today|curdate|current_date)\s*\(\s*\)|\bCURRENT_DATE\b(?!\s*\()", f"toDate('{seconds[:10]}')", text, flags=re.I)
            return re.sub(r"\byesterday\s*\(\s*\)", f"(toDate('{seconds[:10]}') - 1)", text, flags=re.I)
        return outside_quotes(sql, change)

    # ---- the resource profile of a run -----------------------------------------------------------------------------
    # Read from the server's query log per run (verified on 24.8, 25.8 and 26.6): user and system CPU from getrusage
    # (UserTimeMicroseconds, SystemTimeMicroseconds: counted on every server), the memory tracker's peak (memory_usage:
    # what the query asked for, never the server's RSS), threads (peak_threads_usage, threads at
    # once, where the server has it; else length(thread_ids), threads ever used), the disk a sort or an aggregation
    # spilled (External*), and OS counters that need the kernel's task statistics (absent in many containers: 0 then).
    resource_threads: int | None = 4      # `[bench] resource_threads`: max_threads of every measured run (None: the server's)
    cores: int = 0                        # the sandbox's processors (NumberOfCPUCores), the most threads a run is given
    _thread_column: str | None = None     # peak_threads_usage where the server has it, else length(thread_ids)

    def run_settings(self) -> dict:
        """The settings every measured run is sent with: no query cache, the limits, and max_threads pinned (memory and wall
        time follow the thread count; CPU time does not, much)."""
        threads = self.threads_for_run()
        return {"use_query_cache": 0, **self.query_limits, **({"max_threads": threads} if threads else {})}

    thread_override: int | None = None    # production's average threads for the shape being measured (bench_candidate)

    def threads_for_run(self) -> int | None:
        wanted = self.thread_override or self.resource_threads
        if not wanted:
            return None
        return max(min(int(wanted), self.cores), 1) if self.cores else int(wanted)

    def _threads_expr(self) -> str:
        if self._thread_column is None:
            try:
                has = self.rows("SELECT count() AS n FROM system.columns WHERE database = 'system' AND table = 'query_log' "
                                "AND name = 'peak_threads_usage'")
                self._thread_column = "peak_threads_usage" if has and int(has[0]["n"]) else "length(thread_ids)"
            except QueryError:
                self._thread_column = "length(thread_ids)"
        return self._thread_column

    def _logged_runs(self, pattern: str) -> list[dict]:
        pe = lambda e: f"ProfileEvents['{e}']"      # noqa: E731
        return self.rows(
            "SELECT query_id, read_rows, read_bytes, result_rows, result_bytes, memory_usage, query_duration_ms, "
            f"{pe('SelectedParts')} AS parts, {pe('SelectedMarks')} AS marks, {pe('SelectedMarksTotal')} AS marks_total, "
            f"{pe('RealTimeMicroseconds')} AS real_us, {pe('UserTimeMicroseconds')} AS user_us, {pe('SystemTimeMicroseconds')} AS system_us, "
            f"{pe('OSIOWaitMicroseconds')} AS io_wait_us, mapContains(ProfileEvents, 'OSIOWaitMicroseconds') AS counts_io_wait, "
            f"{pe('ExternalSortUncompressedBytes')} + {pe('ExternalAggregationUncompressedBytes')} AS spill_bytes, "
            f"{pe('ExternalSortWritePart')} + {pe('ExternalAggregationWritePart')} AS spill_parts, "
            f"{self._threads_expr()} AS threads, projections "
            "FROM system.query_log WHERE type = 'QueryFinish' AND query_id LIKE {p:String} ORDER BY query_id", {"p": pattern})

    @staticmethod
    def run_resources(r: dict) -> dict:
        """One logged run as the bench's resource sample: {cpu_ms, cpu_user_ms, cpu_system_ms, memory_bytes, duration_ms,
        threads, spill_bytes, result_bytes, io_wait_ms}."""
        user, system = int(r.get("user_us") or 0) / 1000, int(r.get("system_us") or 0) / 1000
        return {"cpu_ms": round(user + system, 3), "cpu_user_ms": round(user, 3), "cpu_system_ms": round(system, 3),
                "memory_bytes": int(r.get("memory_usage") or 0), "duration_ms": float(r.get("query_duration_ms") or 0),
                "threads": int(r.get("threads") or 0) or None, "spill_bytes": int(r.get("spill_bytes") or 0),
                # FORMAT Null sends nothing: the server counts no result bytes then (0 is "not counted", not "empty")
                "result_bytes": int(r["result_bytes"]) if int(r.get("result_bytes") or 0) > 0 else None,
                "io_wait_ms": round(int(r.get("io_wait_us") or 0) / 1000, 3) if int(r.get("counts_io_wait") or 0) else None}

    def sample(self, statements: list[tuple[str, dict | None]]) -> list[dict]:
        """Run each statement once, in the order given (baseline and variant interleaved by the caller), and return each
        run's resources (run_resources) in that order. No warm-up: the caller has measured both already. One log flush."""
        tag = uuid.uuid4().hex[:12]
        for i, (sql, params) in enumerate(statements):
            self._http(self.frozen(sql.strip().rstrip(";")) + " FORMAT Null", params,
                       {"query_id": f"codecop-{tag}-{i:04d}", "log_queries": 1, **self.run_settings()})
        self._http("SYSTEM FLUSH LOGS")
        found = {r["query_id"]: r for r in self._logged_runs(f"codecop-{tag}-%")}
        out = []
        for i in range(len(statements)):
            r = found.get(f"codecop-{tag}-{i:04d}")
            out.append(self.run_resources(r) if r else {})
        return out

    def measure(self, sql: str, params: dict | None = None, runs: int = 3) -> Measurement:
        """Run a SELECT and report what it read. The first run is a warm-up and is not timed."""
        sql = self.frozen(sql.strip().rstrip(";"))
        m = Measurement(ok=False)
        tag = uuid.uuid4().hex[:12]
        try:
            for i in range(runs + 1):
                self._http(sql + " FORMAT Null", params,
                           {"query_id": f"codecop-{tag}-{i}", "log_queries": 1, **self.run_settings()})
            self._http("SYSTEM FLUSH LOGS")
            logged = self._logged_runs(f"codecop-{tag}-%")
            if not logged:
                m.error = "query did not appear in system.query_log"
                return m
            timed = [r for r in logged if not r["query_id"].endswith("-0")] or logged
            best = min(timed, key=lambda r: int(r["query_duration_ms"]))
            m.read_rows, m.read_bytes = int(best["read_rows"]), int(best["read_bytes"])
            m.result_rows, m.memory_bytes = int(best["result_rows"]), max(int(r["memory_usage"]) for r in timed)
            m.duration_ms = float(best["query_duration_ms"])
            m.runs = [float(r["query_duration_ms"]) for r in timed]
            m.selected_parts, m.selected_marks, m.total_marks = int(best["parts"]), int(best["marks"]), int(best["marks_total"])
            m.projections = sorted({str(x) for x in best.get("projections") or []})
            fill_resources(m, [self.run_resources(r) for r in timed], "rusage", "tracker")
            m.threads_setting = self.threads_for_run()
            m.result_hash = self.result_hash(sql, params)
            try:
                m.explain = self._http(f"EXPLAIN indexes = 1 {sql}", params).strip()
            except QueryError as e:
                m.explain = f"(EXPLAIN failed: {str(e)[:200]})"
            m.ok = True
        except QueryError as e:
            m.error = str(e)
        return m

    def projection_note(self, m: Measurement, setup_sql: list[str]) -> str:
        """Why a projection variant read what it read, read while its projection is still there: whether the server used
        it (query_log `projections`) and, when it did, the rows per granule of its parts beside the table's own.

        On a wide table a projection can be used and read more rows than the table does without it: a projection of narrow columns keeps
        the default 8,192 rows per granule, while the table's wide rows make granules of a few hundred rows (adaptive
        granularity). A sandbox part smaller than one projection granule is read whole through the projection while the
        table prunes inside it: real reads, and an effect of the sandbox's small parts."""
        added = [a for a in (ADDED.match(s.strip()) for s in setup_sql or []) if a and a.group(2).upper() == "PROJECTION"]
        if not added:
            return ""
        table, name = added[0].group(1).strip("`\""), added[0].group(3).strip("`\"")
        used = [p for p in m.projections if p.split(".")[-1].strip("`") == name]
        if not used:
            return ("the server did not use projection " + name + " (system.query_log lists "
                    + (", ".join(m.projections) if m.projections else "no projection") + " for the variant's run)")
        short = table.split(".")[-1]
        try:
            proj = self.rows("SELECT sum(rows) AS rows, sum(marks) AS marks, count() AS parts FROM system.projection_parts WHERE active "
                             "AND table = {t:String} AND name = {n:String}", {"t": short, "n": name})[0]
            base = self.rows("SELECT sum(rows) AS rows, sum(marks) AS marks, count() AS parts FROM system.parts WHERE active "
                             "AND table = {t:String}", {"t": short})[0]
        except (QueryError, IndexError, KeyError):
            return f"the server used projection {name}"
        p_per = int(proj["rows"] or 0) / max(int(proj["marks"] or 0), 1)
        b_per = int(base["rows"] or 0) / max(int(base["marks"] or 0), 1)
        per_part = int(base["rows"] or 0) / max(int(base["parts"] or 0), 1)
        text = (f"the server used projection {name}; its granules hold {p_per:,.0f} rows, the table's {b_per:,.0f}, "
                f"and a part holds {per_part:,.0f} rows")
        if p_per > b_per * 1.5 and per_part <= p_per * 2:
            text += (": a sandbox part is about one projection granule, so the projection reads each part it touches whole while "
                     "the table prunes inside parts; production's larger parts would not read like this")
        return text

    def result_hash(self, sql: str, params: dict | None = None) -> str:
        """Hash of the result as a multiset of rows: the row count plus two sums of per-row hashes.

        Each row is first written out as text (`formatRowNoNewline('JSONCompactEachRow', *)`): values only, no column
        names, NULL as `null`, and any type including JSON. Hashing the columns directly (`cityHash64(*)`) gives NULL
        for a row that holds a NULL, and `sum` skips it, so rows with a NULL in them were not compared at all.
        Summing keeps duplicates (a row twice counts twice) and ignores order; two independent hashes make a
        cancelling collision between different sets of rows implausible."""
        sql = self.frozen(sql.strip().rstrip(";"))
        text = self._http(
            "SELECT count(), sum(cityHash64(codecop_row)), sum(sipHash64(codecop_row)) FROM "
            f"(SELECT formatRowNoNewline('JSONCompactEachRow', *) AS codecop_row FROM ({sql})) FORMAT TSV", params,
            {"use_query_cache": 0, **self.query_limits}).strip()
        return hashlib.sha1(text.encode()).hexdigest()[:16]
