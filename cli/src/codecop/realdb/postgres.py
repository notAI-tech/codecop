"""A real PostgreSQL, read-only, through pg8000 (pure Python; install with `pip install 'codecop[postgres]'`).

On connect the session is made read-only (`default_transaction_read_only = on`, checked by reading
`transaction_read_only` back) and given a statement timeout, a short lock timeout and an idle timeout.
The server then rejects any write, and a statement that would wait on a lock gives up after two seconds.
Nothing here takes more than an ACCESS SHARE lock: the statements read catalogs and statistics views.

`pg_stats` is read for `n_distinct`, `null_frac`, `avg_width` and `correlation` only. The columns that hold
data values (`most_common_vals`, `histogram_bounds`, ...) are never selected.

Tier C here is `EXPLAIN (GENERIC_PLAN)` (PostgreSQL 16+), which plans a parameterised statement and cannot
execute it. Its input is the server's own normalized text from pg_stat_statements, so it sits behind an
explicit flag and is not part of a default pull.
"""

from __future__ import annotations

import re
import ssl
import time

from . import (CATALOG_LIMITS, PULL_DEFAULTS, TLS_MODES, TLS_VERIFY_HINT, WORKLOAD_LIMITS, Audit, Connection, DbError, Limits, Refused,
               Statement, check_statement, tls_attempts)

_USER_SCHEMAS = "n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') AND n.nspname NOT LIKE 'pg_temp%' AND n.nspname NOT LIKE 'pg_toast_temp%'"
PLAN_LIMITS = Limits(seconds=5)
SESSION_SETUP = (
    "SET default_transaction_read_only = on",
    "SET lock_timeout = 2000",
    "SET idle_in_transaction_session_timeout = 60000",
    "SET application_name = 'codecop-db'",
)

STATEMENTS: dict[str, Statement] = {s.id: s for s in [
    Statement("pg.check.server", "check",
              "SELECT current_setting('server_version') AS version, current_setting('server_version_num')::int AS version_num, "
              "current_setting('transaction_read_only') AS transaction_read_only, current_setting('statement_timeout') AS statement_timeout, "
              "current_setting('lock_timeout') AS lock_timeout, pg_is_in_recovery() AS is_replica",
              "Server version, and the read-only state and timeouts of this session as the server reports them."),
    Statement("pg.check.role", "check",
              "SELECT r.rolsuper AS superuser, r.rolcreatedb AS createdb, r.rolcreaterole AS createrole, r.rolreplication AS replication, "
              "pg_has_role(current_user, 'pg_read_all_stats', 'USAGE') AS read_all_stats, "
              "pg_has_role(current_user, 'pg_monitor', 'USAGE') AS monitor, "
              "has_database_privilege(current_database(), 'CREATE') AS can_create_schema "
              "FROM pg_roles r WHERE r.rolname = current_user",
              "What the account is allowed to do (to report whether it could write without this tool's read-only session)."),
    Statement("pg.check.write_access", "check",
              "SELECT count(*) AS tables, count(*) FILTER (WHERE has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE') "
              "OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE')) AS writable, "
              "count(*) FILTER (WHERE has_table_privilege(c.oid, 'SELECT')) AS readable "
              f"FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND {_USER_SCHEMAS}",
              "How many tables the account may read and how many it may write."),
    Statement("pg.check.extensions", "check",
              "SELECT extname AS name, extversion AS version FROM pg_extension ORDER BY extname",
              "Installed extensions (is pg_stat_statements there)."),
    Statement("pg.check.statements_visible", "check",
              "SELECT count(*) AS statements, count(*) FILTER (WHERE query = '<insufficient privilege>') AS hidden FROM pg_stat_statements",
              "Whether pg_stat_statements can be read and how much of it the account may see.", optional=True),
    Statement("pg.catalog.tables", "A",
              "SELECT n.nspname AS schema, c.relname AS name, c.relkind::text AS kind, c.reltuples::bigint AS estimated_rows, "
              "c.relpages::bigint AS pages, c.relispartition AS is_partition, "
              "CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END AS partition_key, "
              "(SELECT pn.nspname || '.' || pc.relname FROM pg_inherits i JOIN pg_class pc ON pc.oid = i.inhparent "
              "JOIN pg_namespace pn ON pn.oid = pc.relnamespace WHERE i.inhrelid = c.oid LIMIT 1) AS parent, "
              "pg_table_size(c.oid) AS table_bytes, pg_indexes_size(c.oid) AS index_bytes, pg_total_relation_size(c.oid) AS total_bytes, "
              "s.n_live_tup AS live_rows, s.n_dead_tup AS dead_rows, s.seq_scan, s.seq_tup_read, s.idx_scan, s.idx_tup_fetch, "
              "s.n_tup_ins AS inserted, s.n_tup_upd AS updated, s.n_tup_del AS deleted, s.last_analyze::text AS last_analyze, "
              "s.last_autoanalyze::text AS last_autoanalyze, s.last_autovacuum::text AS last_autovacuum "
              "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
              f"WHERE c.relkind IN ('r', 'p', 'm') AND {_USER_SCHEMAS} ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 5000",
              "Tables with their sizes, estimated rows and how they are read (sequential scans against index scans)."),
    Statement("pg.catalog.columns", "A",
              "SELECT n.nspname AS schema, c.relname AS table, a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, "
              "a.attnotnull AS not_null, a.attnum AS position, pg_get_expr(d.adbin, d.adrelid) AS default_expr, a.attidentity::text AS identity, "
              "a.attgenerated::text AS generated, st.n_distinct, st.null_frac, st.avg_width, st.correlation "
              "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
              "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
              "LEFT JOIN pg_stats st ON st.schemaname = n.nspname AND st.tablename = c.relname AND st.attname = a.attname AND st.inherited = (c.relkind = 'p') "
              f"WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'm') AND NOT c.relispartition AND {_USER_SCHEMAS} "
              "ORDER BY n.nspname, c.relname, a.attnum LIMIT 200000",
              "Columns with their types and four planner statistics: distinct count, null fraction, width, correlation. No data values."),
    Statement("pg.catalog.indexes", "A",
              "SELECT n.nspname AS schema, t.relname AS table, i.relname AS name, pg_get_indexdef(x.indexrelid) AS definition, "
              "x.indisunique AS is_unique, x.indisprimary AS is_primary, x.indisvalid AS is_valid, pg_relation_size(x.indexrelid) AS bytes, "
              "s.idx_scan AS scans, s.idx_tup_read AS tuples_read, s.idx_tup_fetch AS tuples_fetched "
              "FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid "
              "JOIN pg_namespace n ON n.oid = t.relnamespace LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = x.indexrelid "
              f"WHERE NOT t.relispartition AND {_USER_SCHEMAS} ORDER BY n.nspname, t.relname, i.relname LIMIT 50000",
              "Indexes with their definitions, sizes and how often each is used."),
    Statement("pg.catalog.constraints", "A",
              "SELECT n.nspname AS schema, c.relname AS table, k.conname AS name, k.contype::text AS type, pg_get_constraintdef(k.oid) AS definition "
              "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
              f"WHERE NOT c.relispartition AND {_USER_SCHEMAS} ORDER BY n.nspname, c.relname, k.conname LIMIT 50000",
              "Primary keys, unique, foreign-key and check constraints."),
    Statement("pg.catalog.enums", "A",
              "SELECT n.nspname AS schema, t.typname AS name, array_agg(e.enumlabel::text ORDER BY e.enumsortorder) AS labels "
              f"FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid JOIN pg_namespace n ON n.oid = t.typnamespace WHERE {_USER_SCHEMAS} "
              "GROUP BY n.nspname, t.typname ORDER BY 1, 2 LIMIT 2000",
              "Enum types, needed to rebuild a table definition."),
    Statement("pg.workload.info", "B",
              "SELECT stats_reset::text AS since, dealloc AS evictions FROM pg_stat_statements_info",
              "Since when pg_stat_statements has been counting.", WORKLOAD_LIMITS, optional=True),
    Statement("pg.workload.totals", "B",
              "SELECT count(*) AS shapes, sum(calls)::bigint AS executions, sum(total_exec_time) AS total_ms, sum(rows)::bigint AS rows, "
              "sum(shared_blks_hit + shared_blks_read)::bigint AS blocks FROM pg_stat_statements "
              "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())",
              "Totals, so each query's share of the load can be stated.", WORKLOAD_LIMITS),
    Statement("pg.workload.top", "B",
              "SELECT * FROM (SELECT queryid::text AS hash, calls AS executions, total_exec_time AS total_ms, mean_exec_time AS avg_ms, "
              "max_exec_time AS max_ms, rows AS result_rows, shared_blks_hit AS blocks_hit, shared_blks_read AS blocks_read, "
              "temp_blks_written AS temp_blocks, query AS text, "
              "row_number() OVER (ORDER BY shared_blks_hit + shared_blks_read DESC) AS by_bytes, "
              "row_number() OVER (ORDER BY calls DESC) AS by_executions, row_number() OVER (ORDER BY total_exec_time DESC) AS by_time "
              "FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
              "AND query ~* '^\\s*(/\\*.*?\\*/\\s*)?(select|with|insert|update|delete)\\M' AND query <> '<insufficient privilege>') q "
              "WHERE by_bytes <= :top OR by_executions <= :top OR by_time <= :top ORDER BY by_bytes",
              "The heaviest and the most frequent statements. pg_stat_statements stores them already normalized ($1, $2 for every "
              "constant); utility statements, which are stored as written, are left out.", WORKLOAD_LIMITS),
]}

# ---- the resource profile per statement --------------------------------------------------------
# pg_stat_statements has no CPU and no memory column. What it has beyond pg.workload.top: plan time, max and stddev of
# the run time, time waiting on reads and writes (track_io_timing), blocks from disk and dirtied, temp blocks, WAL bytes.
# Its columns follow the extension's version, which follows the server's (verified on 13, 14, 15, 16 and 17):
#   13, 14   blk_read_time, blk_write_time; wal_bytes
#   15, 16   + temp_blk_read_time, temp_blk_write_time, jit_*_time
#   17+      blk_read_time and blk_write_time are named shared_blk_read_time, shared_blk_write_time
# The form is chosen by server_version_num and, when the server says a column does not exist (an extension not
# updated after an upgrade), the next older form is tried.
_PGSS_DB = "dbid = (SELECT oid FROM pg_database WHERE datname = current_database())"


def _resource_sums(form: str) -> str:
    wait_read, wait_write = ("shared_blk_read_time", "shared_blk_write_time") if form == "v17" else ("blk_read_time", "blk_write_time")
    newer = (", sum(temp_blk_read_time + temp_blk_write_time) AS temp_wait_ms, "
             "sum(jit_generation_time + jit_inlining_time + jit_optimization_time + jit_emission_time) AS jit_ms") if form in ("v15", "v17") else ""
    return (f"sum(calls)::bigint AS executions, sum(total_exec_time) AS total_ms, sum(total_plan_time) AS plan_ms, "
            f"sum({wait_read}) AS read_wait_ms, sum({wait_write}) AS write_wait_ms, "
            "sum(shared_blks_read)::bigint AS blocks_from_disk, sum(shared_blks_dirtied)::bigint AS blocks_dirtied, "
            "sum(local_blks_hit + local_blks_read)::bigint AS local_blocks, "
            "sum(temp_blks_read)::bigint AS temp_blocks_read, sum(temp_blks_written)::bigint AS temp_blocks_written, "
            f"sum(wal_bytes)::bigint AS wal_bytes{newer}")


RESOURCE_FORMS = ("v17", "v15", "")          # newest first; "" is the 13 and 14 form
for _form in RESOURCE_FORMS:
    _sfx = f".{_form}" if _form else ""
    STATEMENTS[f"pg.workload.resources{_sfx}"] = Statement(
        f"pg.workload.resources{_sfx}", "B",
        f"SELECT queryid::text AS hash, {_resource_sums(_form)}, max(max_exec_time) AS max_ms, max(stddev_exec_time) AS stddev_ms "
        f"FROM pg_stat_statements WHERE {_PGSS_DB} AND queryid = ANY(:hashes::bigint[]) GROUP BY queryid",
        "Per kept statement, summed over the accounts that ran it: plan time, max and standard deviation of the run time, time "
        "waiting on reads and writes (with track_io_timing), blocks read from disk and dirtied, temp blocks, WAL bytes"
        + (", temp wait and JIT time" if _form else "") + f" (PostgreSQL {'17 and later' if _form == 'v17' else '15 and 16' if _form else '13 and 14'}). "
        "Numbers only.", WORKLOAD_LIMITS, optional=True)
    STATEMENTS[f"pg.workload.resource_totals{_sfx}"] = Statement(
        f"pg.workload.resource_totals{_sfx}", "B",
        f"SELECT {_resource_sums(_form)} FROM pg_stat_statements WHERE {_PGSS_DB}",
        "The same sums over every statement of this database, one row, so a statement's share of the time, the waits and the "
        "spill can be stated.", WORKLOAD_LIMITS, optional=True)
STATEMENTS.update({s.id: s for s in [
    Statement("pg.check.settings", "check",
              "SELECT name, setting, unit FROM pg_settings WHERE name IN ('work_mem', 'hash_mem_multiplier', 'shared_buffers', "
              "'max_connections', 'max_parallel_workers_per_gather', 'track_io_timing', 'pg_stat_statements.track_planning', 'jit', "
              "'temp_file_limit', 'block_size')",
              "Ten server settings by name: the memory a sort or hash may use, whether disk waits and planning are timed, the block "
              "size, so a figure can be said for what it is and the sandbox can sort in the memory production gives.", optional=True),
    Statement("pg.workload.temp", "B",
              "SELECT temp_files, temp_bytes, blk_read_time, blk_write_time FROM pg_stat_database WHERE datname = current_database()",
              "Temp files and bytes and the time waiting on reads and writes of this database since the statistics reset, to state a "
              "statement's share of all spill. One row.", WORKLOAD_LIMITS, optional=True),
    # pg_stat_kcache: the one source of CPU per statement on PostgreSQL. Only when pg.check.extensions lists it.
    Statement("pg.workload.kcache", "B",
              "SELECT queryid::text AS hash, sum(exec_user_time) AS user_s, sum(exec_system_time) AS system_s, "
              "sum(exec_reads)::bigint AS disk_read_bytes, sum(exec_writes)::bigint AS disk_write_bytes, "
              "sum(exec_majflts)::bigint AS major_faults, sum(exec_nivcsws)::bigint AS involuntary_switches "
              f"FROM pg_stat_kcache() WHERE {_PGSS_DB} AND queryid = ANY(:hashes::bigint[]) GROUP BY queryid",
              "CPU per kept statement from pg_stat_kcache (2.2 and later): user and system CPU seconds of execution, bytes really "
              "read from and written to disk, major page faults, involuntary context switches. Numbers only.", WORKLOAD_LIMITS, optional=True),
    Statement("pg.workload.kcache.v21", "B",
              "SELECT queryid::text AS hash, sum(user_time) AS user_s, sum(system_time) AS system_s, "
              "sum(reads)::bigint AS disk_read_bytes, sum(writes)::bigint AS disk_write_bytes, "
              "sum(majflts)::bigint AS major_faults, sum(nivcsws)::bigint AS involuntary_switches "
              f"FROM pg_stat_kcache() WHERE {_PGSS_DB} AND queryid = ANY(:hashes::bigint[]) GROUP BY queryid",
              "The same for pg_stat_kcache before 2.2.", WORKLOAD_LIMITS, optional=True),
]})
KCACHE = "pg_stat_kcache"
SETTING_UNITS = {"kB": 1024, "8kB": 8192, "MB": 1024 ** 2, "B": 1}


def setting_value(row: dict):
    """A pg_settings row as a number in bytes (memory settings), a number, or on/off as a boolean."""
    text, unit = str(row.get("setting") or ""), str(row.get("unit") or "")
    if text in ("on", "off"):
        return text == "on"
    try:
        value = float(text)
    except ValueError:
        return text[:40]
    return int(value * SETTING_UNITS[unit]) if unit in SETTING_UNITS and value >= 0 else (int(value) if value.is_integer() else value)


def resource_form(version_num: int) -> str:
    return "v17" if version_num >= 170000 else "v15" if version_num >= 150000 else ""

EXPLAINABLE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.I)


def explain_statement(text: str) -> Statement:
    """Tier C: plan a normalized statement without running it. Only a single SELECT is accepted."""
    body = text.strip().rstrip(";")
    if not EXPLAINABLE.match(body) or ";" in body or re.search(r"\bINTO\b|\bFOR\s+(?:UPDATE|SHARE|NO\s+KEY)\b|\bnextval\s*\(|\bsetval\s*\(|\bpg_\w*(?:sleep|terminate|cancel|advisory|reload|rotate|switch|promote|read_file|ls_dir|stat_reset)\w*\s*\(|\blo_\w+\s*\(|\bdblink\w*\s*\(|\bcopy\b", body, re.I):
        raise DbError("Only a plain SELECT is explained.")
    return Statement("pg.plan.generic", "C", f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) {body}",
                     "The plan the server would choose for a statement from its own workload, without executing it.", PLAN_LIMITS)


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# PostgreSQL's reserved key words and the ones that can not be a table name unquoted (Appendix C, "reserved" and
# "reserved (can be function or type)"): a table named `user` or `order` is written quoted, or CREATE TABLE fails
RESERVED = frozenset("""all analyse analyze and any array as asc asymmetric authorization binary both case cast check collate
collation column concurrently constraint create cross current_catalog current_date current_role current_schema current_time
current_timestamp current_user default deferrable desc distinct do else end except false fetch for foreign freeze from full
grant group having ilike in initially inner intersect into is isnull join lateral leading left like limit localtime
localtimestamp natural not notnull null offset on only or order outer overlaps placing primary references returning right
select session_user similar some symmetric system_user table tablesample then to trailing true union unique user using
variadic verbose when where window with""".split())


def name_sql(name: str) -> str:
    """A table name as SQL: bare when PostgreSQL reads it back as written (lower case, a plain word, not reserved),
    quoted otherwise. `schema.table` is quoted part by part."""
    return ".".join(p if re.fullmatch(r"[a-z_][a-z0-9_$]*", p) and p not in RESERVED else quote_ident(p) for p in name.split("."))


def quote_created_table(create_sql: str) -> str:
    """The CREATE TABLE of a pulled script with its table name quoted where it must be (a catalog file pulled before
    name_sql wrote `CREATE TABLE user (`)."""
    def one(m: re.Match) -> str:
        return m.group(1) + name_sql(m.group(2))
    return re.sub(r"(?im)^(\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)((?:[A-Za-z_][\w$]*\.)?[A-Za-z_][\w$]*)(?=\s*\()", one, create_sql or "")


def table_script(table: dict, enums: dict[tuple[str, str], list[str]]) -> str:
    """A CREATE script for one table from the catalog rows: types it needs, the table, then its indexes."""
    lines = []
    used = {c["type"].split("[")[0] for c in table["columns"]}
    for (schema, name), labels in enums.items():
        if name in used or f"{schema}.{name}" in used:
            values = ", ".join("'" + v.replace("'", "''") + "'" for v in labels)
            lines.append(f"CREATE TYPE {quote_ident(name)} AS ENUM ({values})")
    cols = []
    for c in table["columns"]:
        text = f"  {quote_ident(c['name'])} {c['type']}"
        if c.get("generated") == "s" and c.get("default_expr"):
            text += f" GENERATED ALWAYS AS ({c['default_expr']}) STORED"
        elif c.get("identity") in ("a", "d"):
            text += " GENERATED " + ("ALWAYS" if c["identity"] == "a" else "BY DEFAULT") + " AS IDENTITY"
        elif c.get("default_expr"):
            text += f" DEFAULT {c['default_expr']}"
        if c.get("not_null"):
            text += " NOT NULL"
        cols.append(text)
    for k in table.get("constraints") or []:
        if k["type"] in ("p", "u"):
            cols.append(f"  CONSTRAINT {quote_ident(k['name'])} {k['definition']}")
    name = name_sql(table["name"] if table["schema"] == "public" else f"{table['schema']}.{table['name']}")
    create = f"CREATE TABLE {name} (\n" + ",\n".join(cols) + "\n)"
    if table.get("partition_key"):
        create += f" PARTITION BY {table['partition_key']}"
    lines.append(create)
    backing = {k["name"] for k in table.get("constraints") or [] if k["type"] in ("p", "u")}
    lines += [ix["definition"] for ix in table.get("indexes") or [] if ix["name"] not in backing and ix.get("is_valid", True)]
    return ";\n".join(lines)


class PostgresReader:
    engine = "postgres"

    def __init__(self, connection: Connection, audit: Audit, *, timeout: int = 30, dry_run: bool = False, allow_plaintext: bool = False,
                 settings: dict | None = None):
        self.connection, self.audit, self.timeout, self.dry_run = connection, audit, timeout, dry_run
        self.allow_plaintext = allow_plaintext
        self.settings = {**PULL_DEFAULTS, **(settings or {})}      # of the pull settings only the resource switches apply here
        self.extensions: dict[str, str] = {}
        self.last_refusal = ""
        self.con = None
        self.notes: list[str] = []
        self.version_num = 0
        self.tls_mode = ""

    # ---- session ---------------------------------------------------------
    def _connect(self):
        try:
            import pg8000.native
        except ImportError:
            raise DbError("PostgreSQL needs the pg8000 driver: pip install 'codecop[postgres]'") from None
        c = self.connection
        args = dict(user=c.user, host=c.host, port=c.port, database=c.database or c.user, password=c.password.reveal(),
                    timeout=self.timeout, application_name="codecop-db")
        # never silently: the mode connected with is in the check output and on every audit line (realdb.tls_attempts)
        attempts = list(tls_attempts(c))
        if not c.secure or c.local() or self.allow_plaintext:
            attempts.append((None, TLS_MODES["plain"] + (" (a local server)" if c.local() and c.secure else "")))
        last = None
        for context, mode in attempts:
            try:
                con = pg8000.native.Connection(ssl_context=context, **args)
                self.tls_mode = mode
                self.audit.tls = mode
                return con
            except Exception as e:        # the driver raises its own types, ssl errors and OSError
                last = e
                if not isinstance(e, (ssl.SSLError, OSError)) and "SSL" not in str(e).upper():
                    break
        hint = ""
        if isinstance(last, ssl.SSLCertVerificationError):
            hint = TLS_VERIFY_HINT
        raise DbError(c.scrub(f"Could not connect: {type(last).__name__}: {str(last)[:200]}") + hint) from None

    def __enter__(self) -> "PostgresReader":
        if not self.dry_run:
            self.con = self._connect()
            try:
                for stmt in SESSION_SETUP:
                    self.con.run(stmt)
                state = self.con.run("SHOW transaction_read_only")[0][0]
            except Exception as e:
                self.close()
                raise DbError(self.connection.scrub(f"Could not make the session read-only: {str(e)[:200]}")) from None
            if state != "on":
                self.close()
                raise DbError("The server did not confirm a read-only session; nothing was sent.")
        return self

    def close(self) -> None:
        if self.con is not None:
            try:
                self.con.close()
            except Exception:
                pass
            self.con = None

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- one statement ---------------------------------------------------
    def run(self, statement_id: str, **params) -> list[dict]:
        return self.run_statement(STATEMENTS[statement_id], params)

    def run_statement(self, stmt: Statement, params: dict) -> list[dict]:
        check_statement(stmt)
        started = time.monotonic()
        if self.dry_run:
            self.audit.record(stmt, params, started=started, sent=False)
            return []
        try:
            self.con.run(f"SET statement_timeout = {int(stmt.limits.seconds) * 1000}")
            rows = self.con.run(stmt.sql, **params)
            names = [c["name"] for c in self.con.columns or []]
        except Exception as e:
            text = self.connection.scrub(_message(e))
            self.audit.record(stmt, params, started=started, error=text)
            try:
                self.con.run("ROLLBACK")
            except Exception:
                pass
            raise Refused(text) from None
        out = [dict(zip(names, row)) for row in (rows or [])][:stmt.limits.result_rows]
        self.audit.record(stmt, params, started=started, rows=len(out))
        return out

    def try_run(self, statement_id: str, **params) -> list[dict] | None:
        try:
            return self.run(statement_id, **params)
        except Refused as e:
            # the server's code and nothing else (the message can name a table or an account): 42703 a column that does not
            # exist, 42883 a function that does not, 42501 a privilege
            code = re.match(r"([0-9A-Z]{5})\b", str(e))
            self.last_refusal = f"the server refused it ({code.group(1)})" if code else "the server refused it"
            return None

    # ---- check -----------------------------------------------------------
    def check(self) -> dict:
        server = self.run("pg.check.server")[0]
        self.version_num = int(server["version_num"])
        role = (self.run("pg.check.role") or [{}])[0]
        access = self.run("pg.check.write_access")[0]
        extensions = {e["name"]: e["version"] for e in self.run("pg.check.extensions")}
        self.extensions = extensions
        visible = self.try_run("pg.check.statements_visible") if "pg_stat_statements" in extensions else None
        workload = "pg_stat_statements" if visible is not None and self.version_num >= 130000 else \
            "pg_stat_statements needs PostgreSQL 13 or later" if visible is not None else \
            "pg_stat_statements is installed but not readable by this account" if "pg_stat_statements" in extensions else \
            "pg_stat_statements is not installed in this database"
        return {
            "engine": "postgres", "version": server["version"],
            "read_only_enforced": server["transaction_read_only"] == "on",
            "read_only_how": "default_transaction_read_only = on for the session, confirmed by the server",
            "limits_applied": {"statement_timeout": server["statement_timeout"], "lock_timeout": server["lock_timeout"]},
            "limits_refused": [], "transport": [self.tls_mode] if self.tls_mode else [], "tls": self.tls_mode,
            "is_replica": bool(server["is_replica"]),
            "catalog": int(access["readable"] or 0) > 0 or int(access["tables"] or 0) == 0,
            "tables_visible": int(access["tables"] or 0), "tables_readable": int(access["readable"] or 0),
            "workload": visible is not None and self.version_num >= 130000, "workload_source": workload,
            "workload_hidden_statements": int(visible[0]["hidden"]) if visible else None,
            "plans": "EXPLAIN (GENERIC_PLAN), behind --plans" if self.version_num >= 160000 else "needs PostgreSQL 16 for EXPLAIN (GENERIC_PLAN)",
            "account_can_write": bool(role.get("superuser")) or int(access["writable"] or 0) > 0 or bool(role.get("can_create_schema")),
            "write_access_kinds": [k for k, v in (("superuser", role.get("superuser")), ("create role", role.get("createrole")),
                                                  ("create database", role.get("createdb")), ("create schema", role.get("can_create_schema")),
                                                  (f"write to {int(access['writable'] or 0)} of {int(access['tables'] or 0)} tables",
                                                   int(access["writable"] or 0) > 0)) if v],
            "read_all_stats": bool(role.get("read_all_stats")),
        }

    # ---- tier A ----------------------------------------------------------
    def catalog(self, databases: list[str] | None = None, max_databases: int = 20) -> dict:
        tables = self.run("pg.catalog.tables")
        columns = self.run("pg.catalog.columns")
        indexes = self.run("pg.catalog.indexes")
        constraints = self.run("pg.catalog.constraints")
        enums = {(e["schema"], e["name"]): list(e["labels"] or []) for e in self.run("pg.catalog.enums")}
        group = lambda rows: _group(rows, lambda r: (r["schema"], r["table"]))   # noqa: E731
        cols, idx, cons = group(columns), group(indexes), group(constraints)
        out = []
        for t in tables:
            key = (t["schema"], t["name"])
            entry = {
                "schema": t["schema"], "name": t["name"], "kind": {"r": "table", "p": "partitioned table", "m": "materialized view"}.get(t["kind"], t["kind"]),
                "engine": "postgres", "rows": max(int(t["live_rows"] or 0), int(t["estimated_rows"] or 0), 0),
                "estimated_rows": int(t["estimated_rows"] or 0), "live_rows": int(t["live_rows"] or 0), "dead_rows": int(t["dead_rows"] or 0),
                "bytes_on_disk": int(t["total_bytes"] or 0), "table_bytes": int(t["table_bytes"] or 0), "index_bytes": int(t["index_bytes"] or 0),
                "is_partition": bool(t["is_partition"]), "parent": t["parent"] or "", "partition_key": t["partition_key"] or "",
                "seq_scans": int(t["seq_scan"] or 0), "seq_rows_read": int(t["seq_tup_read"] or 0), "index_scans": int(t["idx_scan"] or 0),
                "index_rows_fetched": int(t["idx_tup_fetch"] or 0), "inserted": int(t["inserted"] or 0), "updated": int(t["updated"] or 0),
                "deleted": int(t["deleted"] or 0), "last_analyze": t["last_analyze"] or t["last_autoanalyze"] or "",
                "columns": [{"name": c["name"], "type": c["type"], "not_null": bool(c["not_null"]), "default_expr": c["default_expr"] or "",
                             "identity": c["identity"] or "", "generated": c["generated"] or "",
                             "n_distinct": _num(c["n_distinct"]), "null_frac": _num(c["null_frac"]), "avg_width": _num(c["avg_width"]),
                             "correlation": _num(c["correlation"])} for c in cols.get(key, [])],
                "indexes": [{"name": i["name"], "definition": i["definition"], "is_unique": bool(i["is_unique"]), "is_primary": bool(i["is_primary"]),
                             "is_valid": bool(i["is_valid"]), "bytes": int(i["bytes"] or 0), "scans": int(i["scans"] or 0),
                             "tuples_read": int(i["tuples_read"] or 0)} for i in idx.get(key, [])],
                "constraints": [{"name": k["name"], "type": k["type"], "definition": k["definition"]} for k in cons.get(key, [])],
            }
            # partitions inherit their parent's columns: the parent is the table a query names
            if not entry["is_partition"]:
                entry["create_sql"] = table_script(entry, enums)
            out.append(entry)
        parents = {f"{t['schema']}.{t['name']}": t for t in out if t["kind"] == "partitioned table"}
        summed = ("rows", "bytes_on_disk", "table_bytes", "index_bytes", "live_rows", "seq_scans", "seq_rows_read", "index_scans")
        for t in out:                         # a partitioned table holds nothing itself: it gets its partitions' totals
            p = parents.get(t["parent"])
            if p is not None:
                if "partitions" not in p:
                    p.update(dict.fromkeys(summed, 0), partitions=0)
                for k in summed:
                    p[k] += t[k]
                p["partitions"] += 1
        return {"engine": "postgres", "databases_described": [self.connection.database], "databases": [],
                "tables": [t for t in out if not t["is_partition"]],
                "partitions": [{"schema": t["schema"], "name": t["name"], "parent": t["parent"], "rows": t["rows"], "bytes_on_disk": t["bytes_on_disk"]}
                               for t in out if t["is_partition"]],
                "dictionaries": []}

    # ---- tier B ----------------------------------------------------------
    def workload(self, *, hours: int = 24, top: int = 500, **_) -> dict:
        if not self.version_num:
            self.version_num = int(self.run("pg.check.server")[0]["version_num"])
        if self.version_num < 130000:
            return {"engine": "postgres", "available": False, "reason": "pg_stat_statements needs PostgreSQL 13 or later for this", "queries": []}
        try:
            totals = self.run("pg.workload.totals")[0]
        except Refused as e:
            return {"engine": "postgres", "available": False, "queries": [],
                    "reason": "pg_stat_statements is not installed or not readable by this account" if re.search(r"does not exist|permission|must be loaded", str(e)) else str(e)[:200]}
        info = self.try_run("pg.workload.info") or [{}]
        rows = self.run("pg.workload.top", top=top)
        block = 8192
        notes = ["counters are cumulative since the last statistics reset, not a time window",
                 "read bytes are shared buffers touched (hit + read) x 8 kB"]
        per, resource_facts = self.resources(rows, notes)
        return {
            "engine": "postgres", "available": True, "source": "pg_stat_statements",
            "since": (info[0] or {}).get("since") or "", "window_hours": None, "top": top,
            "notes": notes,
            # resources {shapes, totals}, settings, temp, facts; absent when not pulled
            **resource_facts,
            "totals": {"select": {"executions": int(totals["executions"] or 0), "shapes": int(totals["shapes"] or 0),
                                  "read_rows": int(totals["rows"] or 0), "read_bytes": int(totals["blocks"] or 0) * block,
                                  "total_ms": int(float(totals["total_ms"] or 0))}, "by_kind": []},
            "queries": [{
                "hash": r["hash"], "kind": (r["text"] or "").lstrip().split(None, 1)[0].lower() if r["text"] else "",
                "executions": int(r["executions"]), "total_ms": int(float(r["total_ms"])), "avg_ms": round(float(r["avg_ms"]), 2),
                "p95_ms": None, "max_ms": round(float(r["max_ms"]), 1), "read_rows": int(r["result_rows"]),
                "read_bytes": (int(r["blocks_hit"]) + int(r["blocks_read"])) * block, "result_rows": int(r["result_rows"]),
                "temp_blocks": int(r["temp_blocks"]), "users": None, "tables": [],
                "rank_by_bytes": int(r["by_bytes"]), "rank_by_executions": int(r["by_executions"]), "rank_by_time": int(r["by_time"]),
                "text": self.connection.mask_secret((r["text"] or "")[:20000]), "text_truncated": len(r["text"] or "") > 20000,
                **per.get(str(r["hash"]), {}),
            } for r in rows],
        }

    def _formed(self, base: str, params: dict, notes: list[str], what: str) -> list[dict] | None:
        """The resource statement in the form this server's version has, else the next older one (an extension not updated
        after the server was). None, with a note, when no form is answered."""
        forms = list(RESOURCE_FORMS[RESOURCE_FORMS.index(resource_form(self.version_num)):])
        for form in forms:
            rows = self.try_run(f"{base}.{form}" if form else base, **params)
            if rows is not None:
                return rows
            if "42703" not in self.last_refusal:          # not a missing column: an older form will not help
                break
        notes.append(f"{what} is not available ({self.last_refusal}): not in this pull")
        return None

    def resources(self, rows: list[dict], notes: list[str]) -> tuple[dict[str, dict], dict]:
        """(hash -> {plan_ms, max_ms, stddev_ms, read_wait_ms, write_wait_ms, busy_ms, temp_bytes, wal_bytes, ...; cpu when
        pg_stat_kcache is there}, top-level {resources, settings, temp, facts}). pg_stat_statements has no CPU and no memory:
        busy time (run time minus read and write waits) is an upper bound of CPU that includes lock waits, said so, and only
        when track_io_timing is on; real CPU only from pg_stat_kcache. Every statement is optional."""
        s = self.settings
        per: dict[str, dict] = {}
        top: dict = {}
        conf: dict = {}
        if s.get("capacity"):
            got = self.try_run("pg.check.settings")
            if got is None:
                notes.append(f"the server's memory settings are not available ({self.last_refusal})")
            else:
                conf = {str(r["name"]): setting_value(r) for r in got}
                top["settings"] = {k2: conf[k1] for k1, k2 in (
                    ("work_mem", "work_mem_bytes"), ("hash_mem_multiplier", "hash_mem_multiplier"), ("shared_buffers", "shared_buffers_bytes"),
                    ("max_connections", "max_connections"), ("max_parallel_workers_per_gather", "max_parallel_workers_per_gather"),
                    ("track_io_timing", "track_io_timing"), ("pg_stat_statements.track_planning", "track_planning"), ("jit", "jit"),
                    ("temp_file_limit", "temp_file_limit_bytes"), ("block_size", "block_size")) if k1 in conf}
        block = int(conf.get("block_size") or 8192)
        timed = conf.get("track_io_timing") is True
        hashes = [int(r["hash"]) for r in rows if str(r.get("hash") or "").lstrip("-").isdigit()]
        if s.get("cpu") and hashes:
            got = self._formed("pg.workload.resources", {"hashes": hashes}, notes, "run time detail per statement")
            for r in got or []:
                f = lambda k: float(r.get(k) or 0)     # noqa: E731
                execs = max(int(r.get("executions") or 0), 1)
                per[str(r["hash"])] = {
                    "plan_ms": round(f("plan_ms"), 1), "max_ms": round(f("max_ms"), 1), "stddev_ms": round(f("stddev_ms"), 2),
                    "read_wait_ms": round(f("read_wait_ms"), 1) if timed else None, "write_wait_ms": round(f("write_wait_ms"), 1) if timed else None,
                    # an upper bound of CPU: run time minus disk waits still holds lock waits and time spent sending rows
                    "busy_ms": round(max(f("total_ms") - f("read_wait_ms") - f("write_wait_ms"), 0), 1) if timed else None,
                    "blocks_from_disk": int(f("blocks_from_disk")), "blocks_dirtied": int(f("blocks_dirtied")), "local_blocks": int(f("local_blocks")),
                    "temp_bytes": int(f("temp_blocks_written")) * block, "temp_read_bytes": int(f("temp_blocks_read")) * block,
                    "wal_bytes": int(f("wal_bytes")), "executions_summed": execs,
                    **({"temp_wait_ms": round(f("temp_wait_ms"), 1) if timed else None, "jit_ms": round(f("jit_ms"), 1)} if "jit_ms" in r else {})}
            if got is not None:
                totals = self._formed("pg.workload.resource_totals", {}, notes, "the totals of those figures")
                t = (totals or [{}])[0] if totals else None
                top["resources"] = {"shapes": len(per), "since_reset": True,
                                    **({"totals": {"executions": int(t.get("executions") or 0), "total_ms": round(float(t.get("total_ms") or 0), 1),
                                                   "read_wait_ms": round(float(t.get("read_wait_ms") or 0), 1) if timed else None,
                                                   "write_wait_ms": round(float(t.get("write_wait_ms") or 0), 1) if timed else None,
                                                   "temp_bytes": int(t.get("temp_blocks_written") or 0) * block,
                                                   "wal_bytes": int(t.get("wal_bytes") or 0)}} if t else {})}
            temp = self.try_run("pg.workload.temp")
            if temp:
                r = temp[0]
                top["temp"] = {"temp_files": int(r.get("temp_files") or 0), "temp_bytes": int(r.get("temp_bytes") or 0),
                               "read_wait_ms": round(float(r.get("blk_read_time") or 0), 1) if timed else None,
                               "write_wait_ms": round(float(r.get("blk_write_time") or 0), 1) if timed else None}
        kcache = self.extensions.get(KCACHE)
        cpu_source = "none"
        if s.get("kcache") and kcache and hashes:
            old = [int(x) for x in re.findall(r"\d+", kcache)[:2]] < [2, 2]
            got = self.try_run("pg.workload.kcache.v21" if old else "pg.workload.kcache", hashes=hashes)
            if got is None:
                notes.append(f"pg_stat_kcache is installed but not readable ({self.last_refusal}): no CPU per statement")
            else:
                cpu_source = KCACHE
                for r in got:
                    per.setdefault(str(r["hash"]), {}).update({
                        "cpu": {"user_us": int(float(r.get("user_s") or 0) * 1e6), "system_us": int(float(r.get("system_s") or 0) * 1e6),
                                "counted": True, "source": KCACHE},
                        "disk_read_bytes": int(r.get("disk_read_bytes") or 0), "disk_write_bytes": int(r.get("disk_write_bytes") or 0),
                        "major_faults": int(r.get("major_faults") or 0), "involuntary_switches": int(r.get("involuntary_switches") or 0)})
        elif s.get("kcache") and not kcache:
            notes.append("CPU per statement is not counted by this server: it needs the pg_stat_kcache extension")
        top["facts"] = {"cpu": cpu_source, "memory": "none", "io_wait": timed}
        return per, top

    # ---- tier C ----------------------------------------------------------
    def plans(self, workload: dict, limit: int = 50) -> dict:
        """EXPLAIN (GENERIC_PLAN) for the heaviest SELECTs of the workload. Never ANALYZE: nothing is executed."""
        if not self.version_num:
            self.version_num = int(self.run("pg.check.server")[0]["version_num"])
        if self.version_num < 160000:
            return {"engine": "postgres", "available": False, "plans": [], "reason": "EXPLAIN (GENERIC_PLAN) needs PostgreSQL 16 or later."}
        plans, skipped = [], 0
        for q in (workload.get("queries") or [])[:limit]:
            try:
                stmt = explain_statement(q.get("text") or "")
            except DbError:
                skipped += 1
                continue
            try:
                rows = self.run_statement(stmt, {})
            except Refused as e:
                plans.append({"hash": q["hash"], "ok": False, "error": str(e)[:200]})
                continue
            plan = rows[0][next(iter(rows[0]))] if rows else None
            plan = plan[0]["Plan"] if isinstance(plan, list) and plan else None
            plans.append({"hash": q["hash"], "ok": plan is not None, "nodes": _plan_nodes(plan) if plan else [],
                          "total_cost": plan.get("Total Cost") if plan else None, "plan_rows": plan.get("Plan Rows") if plan else None})
        return {"engine": "postgres", "available": True, "plans": plans, "skipped": skipped,
                "reason": "EXPLAIN (GENERIC_PLAN, FORMAT JSON): planned, never executed."}


def _plan_nodes(node: dict, depth: int = 0) -> list[dict]:
    out = [{"depth": depth, "node": node.get("Node Type", ""), "relation": node.get("Relation Name", ""), "index": node.get("Index Name", ""),
            "rows": node.get("Plan Rows"), "cost": node.get("Total Cost"),
            "cond": str(node.get("Index Cond") or node.get("Recheck Cond") or "")[:200], "filter": str(node.get("Filter") or "")[:200]}]
    for child in node.get("Plans") or []:
        out += _plan_nodes(child, depth + 1)
    return out


def _group(rows: list[dict], key) -> dict:
    out: dict = {}
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return out


def _num(value):
    return None if value is None else round(float(value), 4)


def _message(e: Exception) -> str:
    arg = e.args[0] if e.args else ""
    if isinstance(arg, dict):         # pg8000 DatabaseError carries the server's fields: M message, C code
        return f"{arg.get('C', '')} {arg.get('M', '')}".strip()
    return f"{type(e).__name__}: {str(e)[:300]}"
