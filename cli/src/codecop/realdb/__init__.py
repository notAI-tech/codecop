"""Reading a real database, read-only: connections, limits, the statement allowlist and the audit file.

This is the only package that connects to a database the developer runs for real.
The rules it is built around:

  * Credentials are read from an env file (or the environment) when a command runs. They live in
    `Connection` objects in memory, are sent to the database host and nowhere else, and are never
    printed, logged, written to a file, put in a process argument list or shown to an agent.
    Host, user and database names are treated the same way in everything that is printed or uploaded.
  * Read-only is enforced by the server on every request (ClickHouse `readonly`, Postgres
    `default_transaction_read_only`), together with time, row, byte and memory limits.
  * Only statements from the fixed tables in clickhouse.py and postgres.py run. Their text is constant;
    values go in as bound parameters. SQL written by an agent or found in a repository is never sent,
    and neither is a candidate's baseline or variant.
  * Every statement sent is appended to `db_audit.jsonl` in the out dir: its id and text, when, how
    long, how many rows came back and what the server says it read.

Tiers: A catalog (system tables), B workload (query log aggregates), C plans without execution,
D column statistics by sampling. D reads table data and runs only with an explicit flag.
"""

from __future__ import annotations

import json
import os
import re
import time
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

AUDIT_FILE = "db_audit.jsonl"
CATALOG_FILE = "db_catalog.json"
WORKLOAD_FILE = "db_workload.json"
SAMPLE_FILE = "db_sample.json"
MATCH_FILE = "db_match.json"
# Keys the local db files use for things that never leave the machine (see client.build_bundle).
LOCAL_ONLY_KEYS = ("text", "normalized_text", "create_sql", "create_table_query", "database", "databases", "query", "definition")


class DbError(RuntimeError):
    """Anything that went wrong talking to a real database. The text is already scrubbed of host, user and database."""


class Refused(DbError):
    """The server refused a statement (a limit, a missing privilege, a read-only violation)."""


class Secret:
    """A value that must not be shown. `repr` and `str` never reveal it; `.reveal()` is used only to authenticate."""
    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __eq__(self, other) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


@dataclass(eq=False)
class Connection:
    """Where one database is and how to sign in. Printing it shows the name and the env file, nothing else."""
    name: str                       # "clickhouse", "postgres", "clickhouse:REPORTING"
    engine: str                     # clickhouse | postgres
    host: str
    port: int
    user: str
    password: Secret
    database: str = ""
    secure: bool = True
    source: str = ""                # the env file's base name, for messages
    notes: list[str] = field(default_factory=list)
    # How the server's TLS certificate is checked (see tls_request): None = not set here (CODECOP_DB_TLS_NO_VERIFY decides)
    tls_no_verify: bool | None = None
    tls_ca_file: str = ""           # verify against this CA bundle instead of the system's
    tls_from: str = ""              # where the TLS choice came from: --tls-no-verify, codecop.toml [db.<name>], ...

    def __repr__(self) -> str:
        return f"<{self.engine} connection '{self.name}' from {self.source or 'the environment'}>"

    __str__ = __repr__

    @property
    def label(self) -> str:
        return f"{self.name} ({self.source})" if self.source else self.name

    def identity(self) -> tuple:
        return (self.engine, self.host.lower(), self.port, self.user)

    def local(self) -> bool:
        return self.host in ("127.0.0.1", "localhost", "::1")

    def mask_secret(self, text: str) -> str:
        """For statement text kept in the local db files (definitions, normalized queries): only the password is masked.

        The account and database names are not touched there. An account name can be an ordinary SQL word (an account
        called `default` would turn every DEFAULT clause into a marker), and the database name is part of the
        statement. Those files never leave the machine (see client.build_bundle)."""
        secret = self.password.reveal()
        return str(text).replace(secret, "<password>") if len(secret) >= 3 else str(text)

    def scrub(self, text: str, *, database: bool = True) -> str:
        """Remove this connection's host, user, password and database from a message before it is shown or stored.
        For errors and audit lines, never for statement text (see mask_secret)."""
        text = str(text)
        for value, mark in ((self.password.reveal(), "<password>"), (self.host, "<host>"), (self.user, "<user>"),
                            (self.database if database else "", "<database>")):
            if value and len(value) >= 3:
                text = re.sub(re.escape(value), mark, text, flags=re.I)
        return re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "<ip>", text) if not self.local() else text


# ---- limits --------------------------------------------------------------

@dataclass(frozen=True)
class Limits:
    """What one statement may cost the server. Sent with every request; the server enforces it."""
    seconds: int = 30
    rows_to_read: int = 5_000_000
    bytes_to_read: int = 2_000_000_000
    result_rows: int = 200_000
    memory_bytes: int = 1_000_000_000
    threads: int = 2


CATALOG_LIMITS = Limits()
WORKLOAD_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=8_000_000_000, result_rows=20_000,
                         memory_bytes=2_000_000_000, threads=2)
TEXT_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000,
                     memory_bytes=2_000_000_000, threads=2)
SAMPLE_LIMITS = Limits(seconds=20, rows_to_read=2_000_000, bytes_to_read=1_000_000_000, result_rows=1_000,
                       memory_bytes=1_000_000_000, threads=2)
# Per-partition catalog detail (system.parts, system.parts_columns): one row read per active part, or per active part and
# column. The result is cut on the server (`LIMIT n BY table` and a total), so it stays under result_rows.
PARTITION_LIMITS = Limits(seconds=30, rows_to_read=5_000_000, bytes_to_read=2_000_000_000, result_rows=200_000,
                          memory_bytes=1_000_000_000, threads=2)
# The spread per query shape: four integer columns of the query log, for the shapes already kept.
SPREAD_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000,
                       memory_bytes=2_000_000_000, threads=2)
# Parts and marks selected per run: reads the query log's ProfileEvents map, about a kilobyte a row, so the window it
# reads is cut to a number of log rows before it runs and it may read less than the other workload statements.
SELECTED_LIMITS = Limits(seconds=30, rows_to_read=5_000_000, bytes_to_read=3_000_000_000, result_rows=5_000,
                         memory_bytes=1_000_000_000, threads=2)
# Tags, labels and client names per query shape: one more column of the query log (log_comment, client_name...) over the
# rows the spread statement reads, for the shapes already kept. A shape can carry several tags: more result rows.
TAG_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=50_000,
                    memory_bytes=2_000_000_000, threads=2)
# Columns and projections per query shape: two array columns of the query log (names, few per row), for the shapes kept.
COLUMN_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000,
                       memory_bytes=2_000_000_000, threads=2)
# Executions per distinct full statement: reads the `query` column (the whole text of every run), so its window is cut to a
# number of log rows first, like the ProfileEvents statement, and its bytes are capped like the texts statement's.
REPEAT_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000,
                       memory_bytes=2_000_000_000, threads=2)
# Runs per minute for the heaviest shapes: small columns only, but one result row per shape and active minute.
MINUTE_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=200_000,
                       memory_bytes=1_000_000_000, threads=2)
# Inserts per target table: small columns of the INSERT rows of the query log, one result row per table.
INSERT_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=20_000,
                       memory_bytes=1_000_000_000, threads=2)
# CPU per shape and the CPU totals: they read the ProfileEvents map like ch.workload.selected, so their window is cut to a
# number of log rows first (db_pull.resources_max_log_rows) and they get that statement's limits.
RESOURCE_LIMITS = SELECTED_LIMITS
# Failed runs per shape: small columns of the failed rows of the query log (codes, never the exception text).
FAILURE_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=4_000_000_000, result_rows=5_000,
                        memory_bytes=1_000_000_000, threads=2)

# ---- settings ------------------------------------------------------------
# `[db_pull]` in codecop.toml. Each is a cap on what a pull asks for or keeps; `[db_pull.limits.<statement id>]` changes what
# one statement (or every statement whose id starts with that text) may cost the server.
PULL_DEFAULTS: dict = {
    "partition_detail": True,              # the two per-partition catalog statements
    "partitions_per_table": 1000,          # parts per partition: partitions kept per table, the highest partition ids first
    "column_partitions_per_table": 120,    # column sizes per partition: partitions kept per table, the highest ids first
    "partition_rows": 150_000,             # rows either per-partition statement may return in all
    "spread": "auto",                      # quantiles per query shape: auto | exact | tdigest | off
    "spread_exact_max_runs": 10_000_000,   # auto: runs of the kept shapes up to which the exact form is used
    "selected": True,                      # average parts and marks selected per run (reads ProfileEvents)
    "selected_shapes": 400,                # ... for this many of the heaviest shapes
    "selected_max_log_rows": 500_000,      # ... over the most recent hours in which about this many queries finished
    "text_max_chars": 100_000,             # a normalized query text is cut at this many characters (was 20,000 in the statement)
    "tags": True,                          # call-site tags from log_comment (ch.workload.tags): only text matching codecop:<tag>
    "comments": True,                      # the application's own log_comment labels (ch.workload.comments): stay on this machine
    "clients": True,                       # driver and tool names (ch.workload.clients): stay on this machine
    "columns": True,                       # columns read and projections used per shape (ch.workload.columns)
    "columns_per_shape": 200,              # ... at most this many distinct column names (and projection names) per shape
    "repeats": True,                       # runs per distinct full statement and minutes active per shape (ch.workload.repeats)
    "repeats_max_log_rows": 500_000,       # ... over the most recent hours in which about this many queries finished
    "minutes": True,                       # runs per minute of the heaviest shapes (ch.workload.minutes): stays on this machine
    "minutes_shapes": 200,                 # ... for this many of the heaviest shapes by bytes read
    "minutes_max_rows": 500_000,           # ... and at most this many (shape, minute) rows in all
    "inserts": True,                       # inserts per target table (ch.workload.inserts)
    "inserts_tables": 5_000,               # ... at most this many tables, the most bytes written first
    # the resource profile per shape: each is optional, a refusal is a note and the fact reads "not in this pull"
    "memory": True,                        # peak memory quantiles, memory held, time quantiles, threads (ch.workload.memory)
    "cpu": True,                           # CPU per shape and its totals (ch.workload.resources, .resource_totals; PostgreSQL pg.workload.resources)
    "resources_max_log_rows": 500_000,     # ... ClickHouse: over the most recent hours in which about this many queries finished
    "failures": True,                      # runs that failed per shape, by code (ch.workload.failures): memory limit, time limit
    "failures_shapes": 5_000,              # ... at most this many shapes, those stopped at the memory limit most first
    "pressure": True,                      # how much runs at once, per minute (ch.workload.pressure)
    "capacity": True,                      # the server's memory, limit and cores (ch.check.capacity); PostgreSQL pg.check.settings
    "kcache": True,                        # PostgreSQL: CPU per statement from pg_stat_kcache, when the extension is there
    # --watch-locks (realdb/locks.py): the sampled watch of pg_stat_activity and pg_locks, and the ClickHouse window
    "watch_samples": 60,                   # samples of the sessions (one grouped statement each, plus one when a session waits)
    "watch_interval_ms": 2000,             # ... this far apart (60 x 2 s: a two-minute window)
    "watch_days": 7,                       # ClickHouse: mutations, part log and refused inserts over the last N days
    # ClickHouse locality (realdb/locality.py): skip indexes, projections and re-keys counted on production by aggregates.
    # Reads table data (counts only leave the server): `codecop db pull --locality`, or a scan given a pull (--env-file).
    "locality": True,                      # a scan with a configured pull counts the advisor's candidates (false: never)
    "locality_rows_per_statement": 5_000_000,  # rows of parts one statement may read (it reads them three or four times)
    # simulation statements per pull, most valuable first (load of the statements served x table rows); the CPU cap below
    # is the guard
    "locality_max_statements": 200,
    "locality_cpu_seconds_total": 120,     # server CPU seconds they may take in all, per pull
    "locality_min_table_rows": 32_768,     # a table with fewer rows (4 granules of 8192) is nothing to gain: no statement sent
    "locality_probes": 63,                 # values drawn from rows per statement (at most 63)
    "locality_draws": 3,                   # the probes split in this many draws: the spread of the answer
    "locality_window_hours": 168,          # a statement bounded by time whose bound is a parameter: the window assumed
    "locality_cpu_ns_per_row": 1_000,      # planned CPU per row of parts, for --dry-run (an estimate)
    "locality_max_parts": 2_000,           # active parts listed per table to choose from
    "locality_parts_per_statement": 256,   # parts one statement may read: its memory and time grow with the parts it opens
    "locality_log_wait_s": 10,             # seconds to wait for the query log before reading each statement's own cost
}
SPREAD_FORMS = ("auto", "exact", "tdigest", "off")
LIMIT_FIELDS = ("seconds", "rows_to_read", "bytes_to_read", "result_rows", "memory_bytes", "threads")


def pull_settings(config: dict | None, **given) -> dict:
    """The pull's settings: the defaults, `[db_pull]` from codecop.toml on top, then what the command line gave (not None)."""
    table = (config or {}).get("db_pull") or {}
    out = dict(PULL_DEFAULTS)
    for key, default in PULL_DEFAULTS.items():
        for value in (table.get(key), given.get(key)):
            if value is None:
                continue
            if isinstance(default, bool):
                out[key] = bool(value)
            elif isinstance(default, int):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                    raise DbError(f"db_pull.{key} must be a number of zero or more.")
                out[key] = int(value)
            else:
                out[key] = str(value)
    if out["spread"] not in SPREAD_FORMS:
        raise DbError(f"db_pull.spread must be one of {', '.join(SPREAD_FORMS)}.")
    limits = {}
    for name, fields in (table.get("limits") or {}).items():
        if not isinstance(fields, dict):
            continue
        unknown = [k for k in fields if k not in LIMIT_FIELDS]
        if unknown or not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in fields.values()):
            raise DbError(f"db_pull.limits.{name}: takes whole numbers above zero for {', '.join(LIMIT_FIELDS)}.")
        limits[str(name)] = dict(fields)
    out["limits"] = limits
    return out


def compact_json(data, indent: int = 1) -> str:
    """JSON as the db files are written: one key a line, but a list of numbers (or of such lists) on one line.

    The per-partition detail is tens of thousands of short rows of numbers; one number a line would make the file
    several times larger for nothing. Lists of text stay one item a line, as before."""
    def number(x) -> bool:
        return x is None or (isinstance(x, (int, float)) and not isinstance(x, bool))

    def flat(v: list) -> bool:
        return all(number(x) or (isinstance(x, list) and all(number(y) for y in x)) for x in v)

    def walk(v, depth: int) -> str:
        pad, inner = " " * (indent * depth), " " * (indent * (depth + 1))
        if isinstance(v, dict):
            if not v:
                return "{}"
            return "{\n" + ",\n".join(f"{inner}{json.dumps(str(k), ensure_ascii=False)}: {walk(x, depth + 1)}" for k, x in v.items()) + f"\n{pad}}}"
        if isinstance(v, (list, tuple)):
            if not v:
                return "[]"
            if flat(list(v)):
                return json.dumps(v, separators=(",", ":"))
            return "[\n" + ",\n".join(f"{inner}{walk(x, depth + 1)}" for x in v) + f"\n{pad}]"
        return json.dumps(v, ensure_ascii=False, default=str)
    return walk(data, 0)


# ---- statements ----------------------------------------------------------

@dataclass(frozen=True)
class Statement:
    """One allowed statement. `sql` is constant text; `{name:Type}` (ClickHouse) or `%(name)s` (Postgres) are bound values."""
    id: str
    tier: str                       # A | B | C | D | check
    sql: str
    purpose: str
    limits: Limits = CATALOG_LIMITS
    optional: bool = False          # a system table an account may not see, or a version may not have


def with_limits(stmt: Statement, overrides: dict | None) -> Statement:
    """The statement with the limits a setting gives it: the entry named by its id, else by the longest prefix of it.
    Only the limits change; the text stays the allowlist's."""
    names = [n for n in (overrides or {}) if stmt.id == n or stmt.id.startswith(n)]
    if not names:
        return stmt
    return replace(stmt, limits=replace(stmt.limits, **overrides[max(names, key=len)]))


READ_ONLY_START = re.compile(r"^\s*(?:SELECT|WITH|SHOW|EXPLAIN)\b", re.I)
FORBIDDEN_WORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|TRUNCATE|RENAME|ATTACH|DETACH|OPTIMIZE|SYSTEM\s+\w+|GRANT|REVOKE|KILL|SET\s+\w+\s*=|"
    r"(?<![.])SETTINGS|COPY|VACUUM|ANALYZE|pg_sleep\w*|pg_terminate_backend|pg_cancel_backend|pg_advisory\w*|nextval|setval|REINDEX|CLUSTER|LOCK|CALL|DO|EXECUTE|PREPARE|INTO\s+OUTFILE|REFRESH|EXCHANGE|MOVE|BACKUP|RESTORE)\b", re.I)


def check_statement(stmt: Statement) -> None:
    """A second lock behind the allowlist: the text of a statement this tool sends is a single read."""
    text = re.sub(r"'(?:[^'\\]|\\.|'')*'", "''", stmt.sql)          # words inside string literals do not count
    text = re.sub(r"--[^\n]*", " ", text)
    if not READ_ONLY_START.match(text) or ";" in text.rstrip().rstrip(";"):
        raise DbError(f"Statement {stmt.id} is not a single read: refused before sending.")
    hit = FORBIDDEN_WORDS.search(text)
    if hit:
        raise DbError(f"Statement {stmt.id} contains `{hit.group(0)}`: refused before sending.")


# ---- audit ---------------------------------------------------------------

class Audit:
    """Appends one line per statement sent to a real database. No credentials, host, user or password ever reach it."""

    def __init__(self, out_dir: Path | None, connection: Connection, dry_run: bool = False):
        self.path = (out_dir / AUDIT_FILE) if out_dir else None
        self.connection, self.dry_run = connection, dry_run
        self.entries: list[dict] = []
        self.tls = ""           # the TLS mode the reader connected with (tls_attempts), written on every line

    def record(self, stmt: Statement, params: dict, *, started: float, rows: int = 0, read_rows: int | None = None,
               read_bytes: int | None = None, error: str = "", sent: bool = True) -> dict:
        entry = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "connection": self.connection.name,
            "source": self.connection.source, "engine": self.connection.engine, "tier": stmt.tier, "id": stmt.id,
            "sent": sent, "tls": self.tls or "not connected", "statement": " ".join(stmt.sql.split()),
            "params": {k: (f"<{len(v)} values>" if isinstance(v, (list, tuple)) and len(v) > 8 else v) for k, v in params.items()},
            "limits": dict(stmt.limits.__dict__),
            "duration_ms": round((time.monotonic() - started) * 1000, 1), "rows": rows,
            "read_rows": read_rows, "read_bytes": read_bytes, "ok": not error, "error": self.connection.scrub(error)[:300],
        }
        self.entries.append(entry)
        if self.path is not None and sent:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def summary(self) -> dict:
        sent = [e for e in self.entries if e["sent"]]
        return {"statements": len(sent), "failed": sum(1 for e in sent if not e["ok"]),
                "duration_ms": round(sum(e["duration_ms"] for e in sent), 1), "rows_returned": sum(e["rows"] for e in sent),
                "read_rows": sum(e["read_rows"] or 0 for e in sent), "read_bytes": sum(e["read_bytes"] or 0 for e in sent),
                "by_tier": {t: sum(1 for e in sent if e["tier"] == t) for t in sorted({e["tier"] for e in sent})}}


# ---- env files -----------------------------------------------------------

ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines. Quotes are removed, `#` comments are ignored. Values are never logged."""
    env: dict[str, str] = {}
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = ENV_LINE.match(line)
        if not m:
            continue
        value = m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        env[m.group(1)] = value
    return env


CH_FAMILY = ("CH", "CLICKHOUSE")
PG_FAMILY = ("PG", "POSTGRES", "POSTGRESQL")
FIELDS = {
    "host": ("HOST", "HOSTNAME", "SERVER"),
    "port": ("HTTPS_PORT", "HTTP_PORT", "PORT"),
    "user": ("USERNAME", "USER"),
    "password": ("PASSWORD", "PASS", "KEY"),
    "database": ("DATABASE", "DB", "DBNAME", "DB_NAME"),
    "secure": ("SECURE", "SSL", "TLS", "USE_SSL"),
}
NATIVE_TO_HTTP = {9000: 8123, 9440: 8443}
TRUE = ("1", "true", "yes", "on", "require", "required")


def _pick(env: dict[str, str], prefix: str, family: tuple[str, ...], names: tuple[str, ...]) -> str:
    for fam in family:
        for name in names:
            value = env.get(f"{prefix}{fam}_{name}")
            if value:
                return value
    return ""


def _from_url(name: str, engine: str, url: str, source: str) -> Connection | None:
    parts = urlsplit(url)
    if not parts.hostname:
        return None
    default = 5432 if engine == "postgres" else (8443 if parts.scheme in ("https", "clickhouses") else 8123)
    secure = parts.scheme in ("https", "clickhouses") or "sslmode=require" in parts.query or "sslmode=verify" in parts.query \
        or (engine == "postgres" and parts.hostname not in ("127.0.0.1", "localhost"))
    return Connection(name, engine, parts.hostname, parts.port or default, unquote(parts.username or ""),
                      Secret(unquote(parts.password or "")), unquote(parts.path.lstrip("/")), secure, source)


def find_connections(env: dict[str, str], source: str = "") -> list[Connection]:
    """Every database an env file describes, from the usual variable names.

    ClickHouse: [PREFIX_]CH_* or [PREFIX_]CLICKHOUSE_* (HOST, PORT, USERNAME/USER, PASSWORD, DATABASE/DB, SECURE), or
    CLICKHOUSE_URL. Postgres: [PREFIX_]PG_* / POSTGRES_* (HOST, PORT, USER, PASSWORD, DB/DATABASE), libpq's PGHOST...,
    or DATABASE_URL. Two sets that point at the same server with the same user become one connection."""
    found: list[Connection] = []
    for family, engine in ((CH_FAMILY, "clickhouse"), (PG_FAMILY, "postgres")):
        prefixes = []
        for key in env:
            for fam in family:
                m = re.fullmatch(rf"(.*?){fam}_(?:HOST|HOSTNAME|SERVER)", key)
                if m and (not m.group(1) or m.group(1).endswith("_")) and m.group(1) not in prefixes:
                    prefixes.append(m.group(1))
        for prefix in sorted(prefixes, key=len):
            host = _pick(env, prefix, family, FIELDS["host"])
            if not host:
                continue
            notes = []
            if "://" in host:
                parts = urlsplit(host)
                host, url_port, url_secure = parts.hostname or "", parts.port, parts.scheme == "https"
            else:
                url_port, url_secure = None, False
            raw_port = _pick(env, prefix, family, FIELDS["port"])
            port = url_port or (int(raw_port) if raw_port.isdigit() else (5432 if engine == "postgres" else 8123))
            if engine == "clickhouse" and port in NATIVE_TO_HTTP:
                notes.append(f"port {port} is the native protocol; using the HTTP interface on {NATIVE_TO_HTTP[port]}")
                port = NATIVE_TO_HTTP[port]
            flag = _pick(env, prefix, family, FIELDS["secure"]).lower()
            local = host in ("127.0.0.1", "localhost", "::1")
            secure = url_secure or flag in TRUE or (engine == "clickhouse" and port in (8443, 443)) or (engine == "postgres" and not local)
            database = _pick(env, prefix, family, FIELDS["database"])
            if not database and engine == "postgres":       # PG_AUTH_DB, PG_APP_DB: any *_DB under the same prefix
                database = next((v for k, v in env.items() if re.fullmatch(rf"{prefix}(?:{'|'.join(family)})_\w*DB(?:NAME)?", k) and v), "")
            name = engine if not prefix else f"{engine}:{prefix.rstrip('_')}"
            found.append(Connection(name, engine, host, port, _pick(env, prefix, family, FIELDS["user"]),
                                    Secret(_pick(env, prefix, family, FIELDS["password"])), database, secure, source, notes))
    if env.get("PGHOST") and not any(c.engine == "postgres" for c in found):
        port = env.get("PGPORT", "5432")
        found.append(Connection("postgres", "postgres", env["PGHOST"], int(port) if port.isdigit() else 5432, env.get("PGUSER", ""),
                                Secret(env.get("PGPASSWORD", "")), env.get("PGDATABASE", ""), env["PGHOST"] not in ("127.0.0.1", "localhost"), source))
    for key, value in env.items():
        scheme = value.split("://", 1)[0].lower() if "://" in value else ""
        engine = "postgres" if scheme in ("postgres", "postgresql") else "clickhouse" if scheme in ("clickhouse", "clickhouses") or \
            (key.upper().endswith(("CLICKHOUSE_URL", "CH_URL")) and scheme in ("http", "https")) else ""
        if engine:
            base = re.sub(r"_?(DATABASE_URL|CLICKHOUSE_URL|CH_URL|POSTGRES_URL|PG_URL|URL|DSN)$", "", key).rstrip("_")
            conn = _from_url(engine if not base else f"{engine}:{base}", engine, value, source)
            if conn:
                found.append(conn)
    unique: list[Connection] = []
    for conn in found:
        same = next((u for u in unique if u.identity() == conn.identity()), None)
        if same is None:
            unique.append(conn)
        elif conn.database and conn.database != same.database:
            same.notes.append(f"{conn.name} is the same server and user with another database")
        else:
            same.notes.append(f"{conn.name} is the same server and user")
    return unique


def connection_from_mapping(name: str, mapping: dict[str, str], env: dict[str, str], source: str = "") -> Connection:
    """A connection whose fields are named explicitly: {"engine": "clickhouse", "host_env": "MY_CH", ...}.

    Used for `--map name.host=VAR` and for `[db.<name>]` in codecop.toml. A mapping names variables; it never holds a value."""
    engine = (mapping.get("engine") or name.split(":")[0]).lower()
    if engine in ("pg", "postgresql"):
        engine = "postgres"
    if engine not in ("clickhouse", "postgres"):
        raise DbError(f"Connection '{name}': engine must be clickhouse or postgres.")

    def value(field_name: str) -> str:
        var = mapping.get(f"{field_name}_env") or mapping.get(field_name)
        if field_name != "engine" and var and var not in env and field_name in ("host", "user", "password") and mapping.get(f"{field_name}_env"):
            raise DbError(f"Connection '{name}': the variable {var} is not set.")
        return env.get(var, "") if var else ""

    url = value("url")
    if url:
        conn = _from_url(name, engine, url, source)
        if conn is None:
            raise DbError(f"Connection '{name}': the URL variable does not hold a database URL.")
        return conn
    host = value("host")
    if not host:
        raise DbError(f"Connection '{name}': no host variable is mapped or it is empty.")
    port = value("port")
    number = int(port) if port.isdigit() else (5432 if engine == "postgres" else 8443)
    local = host in ("127.0.0.1", "localhost", "::1")
    secure_flag = value("secure").lower()
    secure = secure_flag in TRUE if secure_flag else (number in (8443, 443) if engine == "clickhouse" else not local)
    return Connection(name, engine, host, number, value("user"), Secret(value("password")), value("database"), secure, source)


# ---- TLS -----------------------------------------------------------------
#
# How a server's certificate is checked, per connection. The first that is set wins:
#   1. --tls-ca-file PATH / --tls-no-verify on `codecop db check` and `codecop db pull`
#   2. tls_ca_file / tls_no_verify under [db.<connection name>] in codecop.toml
#   3. tls_ca_file / tls_no_verify under [db] in codecop.toml (every connection)
#   4. the environment variable CODECOP_DB_TLS_NO_VERIFY=1 (kept from before the options existed)
# Otherwise the certificate is verified against the system's CAs. A CA file is the preferred way to reach a server
# with a self-signed or private certificate: it is still verified. Without verification any machine between here and
# the server could pose as it and receive the password, so that mode is said on every run.

TLS_KEYS = ("tls_no_verify", "tls_ca_file")
TLS_ENV = "CODECOP_DB_TLS_NO_VERIFY"
TLS_MODES = {
    "system": "TLS, certificate verified against the system's CAs",
    "ca_file": "TLS, certificate verified against the CA file {path}",
    "unverified": "TLS, certificate NOT verified ({why})",
    "plain": "no TLS",
}
TLS_VERIFY_HINT = (" The server's certificate could not be verified. Give the CA that signed it with --tls-ca-file PATH (or tls_ca_file "
                   "under [db.<connection>] in codecop.toml); --tls-no-verify connects without verifying.")


def _tls_bool(value, where: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    raise DbError(f"{where}: tls_no_verify must be true or false.")


def apply_tls(conns: list[Connection], config: dict | None = None, *, root: Path | None = None, no_verify: bool = False,
              ca_file: Path | str | None = None) -> None:
    """Set each connection's TLS choice by the order above. A CA file must exist; a CA file and no verification for one
    connection at one level is refused (they contradict each other)."""
    db = (config or {}).get("db") or {}
    base = root or Path.cwd()

    def ca_path(value: str, where: str, relative_to: Path) -> str:
        p = Path(str(value)).expanduser()
        p = p if p.is_absolute() else relative_to / p
        if not p.is_file():
            raise DbError(f"{where}: no CA file at {p}.")
        return str(p.resolve())

    if no_verify and ca_file:
        raise DbError("--tls-ca-file and --tls-no-verify contradict each other: give one.")
    for conn in conns:
        levels = []
        if no_verify or ca_file:
            levels.append(("--tls-ca-file" if ca_file else "--tls-no-verify", {"tls_ca_file": str(ca_file)} if ca_file else {"tls_no_verify": True},
                           Path.cwd()))
        own = db.get(conn.name)
        if isinstance(own, dict) and any(k in own for k in TLS_KEYS):
            levels.append((f"codecop.toml [db.{conn.name}]", own, base))
        if any(k in db and not isinstance(db.get(k), dict) for k in TLS_KEYS):
            levels.append(("codecop.toml [db]", {k: db[k] for k in TLS_KEYS if k in db}, base))
        for where, table, rel in levels:
            ca = table.get("tls_ca_file")
            nv = _tls_bool(table["tls_no_verify"], where) if "tls_no_verify" in table else None
            if ca and nv:
                raise DbError(f"{where}: tls_ca_file and tls_no_verify = true contradict each other: give one.")
            conn.tls_ca_file = ca_path(ca, where, rel) if ca else ""
            conn.tls_no_verify = False if ca else nv
            conn.tls_from = where
            break


def tls_request(conn: Connection) -> tuple[str, str]:
    """What the connection asks for: ("ca_file" | "unverified" | "system" | "plain", where it came from)."""
    if not conn.secure:
        return "plain", ""
    if conn.tls_ca_file:
        return "ca_file", conn.tls_from
    if conn.tls_no_verify:
        return "unverified", conn.tls_from
    if conn.tls_no_verify is None and os.environ.get(TLS_ENV) == "1":
        return "unverified", f"{TLS_ENV}=1"
    return "system", ""


def tls_mode_text(kind: str, conn: Connection, why: str = "") -> str:
    return TLS_MODES[kind].format(path=conn.tls_ca_file, why=why)


def tls_warning(conn: Connection) -> str:
    """The one line said on every run that connects without verifying the certificate, or ''."""
    kind, why = tls_request(conn)
    if kind != "unverified":
        return ""
    return (f"Warning: {conn.label}: the server's TLS certificate is not verified ({why}); a machine between here and the server "
            "could pose as it and receive the password. Prefer --tls-ca-file with the server's CA.")


def tls_attempts(conn: Connection):
    """The SSL contexts to try in order, each with the mode it stands for: [(ssl.SSLContext, mode text)]. Empty for a
    connection without TLS. A local server (localhost) may fall back to no verification when nothing was asked for."""
    import ssl
    kind, why = tls_request(conn)
    if kind == "plain":
        return []
    if kind == "ca_file":
        return [(ssl.create_default_context(cafile=conn.tls_ca_file), tls_mode_text("ca_file", conn))]
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    if kind == "unverified":
        return [(unverified, tls_mode_text("unverified", conn, why))]
    out = [(ssl.create_default_context(), tls_mode_text("system", conn))]
    if conn.local():
        out.append((unverified, tls_mode_text("unverified", conn, "a local server")))
    return out


def load_connections(env_file: Path | None, *, maps: list[str] | None = None, config: dict | None = None,
                     use_environment: bool = False) -> list[Connection]:
    """Connections from an env file, plus explicit mappings from --map and from `[db.*]` in codecop.toml. The TLS keys of a
    `[db.<name>]` table (tls_no_verify, tls_ca_file) are not a mapping: a table holding only them names a connection found
    in the env file (apply_tls reads them)."""
    env: dict[str, str] = dict(os.environ) if use_environment or env_file is None else {}
    source = ""
    if env_file is not None:
        if not env_file.is_file():
            raise DbError(f"No env file at {env_file}.")
        env.update(read_env_file(env_file))
        source = env_file.name
    explicit: dict[str, dict[str, str]] = {}
    for name, table in ((config or {}).get("db") or {}).items():
        if isinstance(table, dict):
            fields_ = {k: str(v) for k, v in table.items() if k not in TLS_KEYS}
            if fields_:
                explicit[name] = fields_
    for item in maps or []:
        m = re.fullmatch(r"([\w:.-]+)\.(engine|host|port|user|password|database|secure|url)=(\w+)", item.strip())
        if not m:
            raise DbError(f"--map takes name.field=VARIABLE (fields: engine, host, port, user, password, database, secure, url); got `{item}`.")
        explicit.setdefault(m.group(1), {})[m.group(2) if m.group(2) == "engine" else f"{m.group(2)}_env"] = m.group(3)
    mapped = [connection_from_mapping(name, mapping, env, source) for name, mapping in explicit.items()]
    auto = [] if mapped and not env_file else find_connections(env, source)
    names = {c.name for c in mapped}
    return mapped + [c for c in auto if c.name not in names and not any(c.identity() == m.identity() for m in mapped)]


def load_toml_db(root: Path) -> dict:
    from .. import formerly
    path = formerly.repo_config(root)
    return tomllib.loads(path.read_text()) if path.exists() else {}


def open_reader(connection: Connection, audit: Audit, **options):
    """The read-only client for a connection."""
    if connection.engine == "clickhouse":
        from .clickhouse import ClickHouseReader
        return ClickHouseReader(connection, audit, **options)
    from .postgres import PostgresReader
    return PostgresReader(connection, audit, **options)      # of the pull settings PostgreSQL reads the resource switches only
