"""`codecop db grant-script`: the statements a database owner runs to give CodeCop a minimal read-only account.

It only prints. It never connects, never reads an env file, and holds no password: the owner fills in
`<password>`.

What is granted is derived from the statements this tool sends (realdb/clickhouse.py and
realdb/postgres.py), so the two cannot drift: a system table a statement starts to read shows up in the
ClickHouse script on its own, and a PostgreSQL relation nobody has classified here fails a test.
Tiers: check + A (catalog) + B (aggregated query log) always; D (sampling, reads table data) only on request.
"""

from __future__ import annotations

import re
from typing import Optional

import typer

from .realdb import Statement

DEFAULT_ACCOUNT = "codecop_reader"
PLACEHOLDER = "<password>"
TIERS = ("check", "A", "B")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
SYSTEM_TABLE = re.compile(r"\bsystem\.([a-z_][a-z0-9_]*)", re.I)
PG_RELATION = re.compile(r"\b(?:FROM|JOIN)\s+(pg_[a-z0-9_]+)\b", re.I)

# How the PostgreSQL relations the statements read become readable.
#   everyone      readable by any role, nothing to grant
#   all_stats     shows other roles' rows only to a member of pg_read_all_stats
#   table_select  shows a row only for a column the role may SELECT
PG_READS = {
    "pg_roles": "everyone", "pg_class": "everyone", "pg_namespace": "everyone", "pg_extension": "everyone", "pg_inherits": "everyone",
    "pg_attribute": "everyone", "pg_attrdef": "everyone", "pg_index": "everyone", "pg_constraint": "everyone", "pg_type": "everyone",
    "pg_enum": "everyone", "pg_database": "everyone", "pg_stat_user_tables": "everyone", "pg_stat_user_indexes": "everyone",
    "pg_stat_statements_info": "everyone",
    # the resource statements (pg.check.settings, pg.workload.temp): readable by every account
    "pg_settings": "everyone", "pg_stat_database": "everyone",
    # pg.workload.kcache: other accounts' statements, as pg_stat_statements (verified with pg_read_all_stats on 17 + kcache 2.3.2)
    "pg_stat_kcache": "all_stats",
    "pg_stat_statements": "all_stats",
    "pg_stats": "table_select",
}


class GrantError(ValueError):
    pass


def statements(engine: str, tiers: tuple[str, ...] = TIERS) -> list[Statement]:
    if engine == "clickhouse":
        from .realdb.clickhouse import STATEMENTS
    else:
        from .realdb.postgres import STATEMENTS
    return [s for s in STATEMENTS.values() if s.tier in tiers]


def clickhouse_needs(tiers: tuple[str, ...] = TIERS) -> dict:
    """What the ClickHouse statements read: system tables, whether any goes through every replica, and the largest limits."""
    stmts = statements("clickhouse", tiers)
    tables = sorted({t.lower() for s in stmts for t in SYSTEM_TABLE.findall(s.sql)})
    fields = ("seconds", "rows_to_read", "bytes_to_read", "result_rows", "memory_bytes", "threads")
    return {"system_tables": tables, "remote": any("clusterAllReplicas(" in s.sql for s in stmts),
            "limits": {f: max(getattr(s.limits, f) for s in stmts) for f in fields}}


def postgres_needs(tiers: tuple[str, ...] = TIERS) -> dict:
    """The catalog relations the PostgreSQL statements read, and what each kind asks for."""
    stmts = statements("postgres", tiers)
    relations = sorted({r.lower() for s in stmts for r in PG_RELATION.findall(s.sql)})
    unknown = [r for r in relations if r not in PG_READS]
    return {"relations": relations, "unknown": unknown,
            "all_stats": any(PG_READS.get(r) == "all_stats" for r in relations),
            "table_select": any(PG_READS.get(r) == "table_select" for r in relations),
            "seconds": max(s.limits.seconds for s in stmts)}


def _account(name: str) -> str:
    if not IDENT.match(name or ""):
        raise GrantError(f"Account name `{name}` must be a plain identifier (letters, digits, underscore).")
    return name


def _names(values: list[str], what: str) -> list[str]:
    for v in values:
        if not v or any(c in v for c in "`\"'\\;\n") or len(v) > 128:
            raise GrantError(f"{what} name `{v}` has characters this script will not quote.")
    return list(dict.fromkeys(values))


def clickhouse_script(account: str = DEFAULT_ACCOUNT, databases: list[str] | None = None, *, sample: bool = False,
                      profile: bool = True, cluster: bool = True, on_cluster: str = "") -> str:
    account = _account(account)
    dbs = _names(databases or [], "Database")
    if on_cluster and not IDENT.match(on_cluster):
        raise GrantError(f"Cluster name `{on_cluster}` must be a plain identifier.")
    need = clickhouse_needs()
    oc = f" ON CLUSTER {on_cluster}" if on_cluster else ""
    scopes = [f"`{d}`.*" for d in dbs] or ["*.*"]
    lim = need["limits"]
    out = [
        "-- CodeCop read-only account for ClickHouse. Printed by `codecop db grant-script`: nothing was connected to or run.",
        "-- Run as an account with access management. Replace <password> before running.",
        f"-- Allows: the capability check, the catalog (tier A) and the aggregated query log (tier B){', and sampling (tier D)' if sample else ''}.",
        "",
    ]
    if profile:
        out += [
            "-- readonly = 2: the server refuses every write for this account, whatever the client sends, and readonly cannot be",
            "-- switched off. A session may lower a limit, never raise it past MAX. The limits are the largest any CodeCop statement asks for.",
            "-- (Not readonly = 1: that refuses every setting, and CodeCop sets a time limit on each request.)",
            f"CREATE SETTINGS PROFILE IF NOT EXISTS {account}_profile{oc} SETTINGS",
            "    readonly = 2,",
            f"    max_execution_time = {lim['seconds']} MAX {lim['seconds']},",
            f"    max_rows_to_read = {lim['rows_to_read']} MAX {lim['rows_to_read']},",
            f"    max_bytes_to_read = {lim['bytes_to_read']} MAX {lim['bytes_to_read']},",
            f"    max_result_rows = {lim['result_rows']} MAX {lim['result_rows']},",
            f"    max_memory_usage = {lim['memory_bytes']} MAX {lim['memory_bytes']},",
            f"    max_threads = {lim['threads']} MAX {lim['threads']};",
            "",
        ]
    out += [
        f"CREATE USER IF NOT EXISTS {account}{oc} IDENTIFIED WITH sha256_password BY '{PLACEHOLDER}'"
        + (f" SETTINGS PROFILE '{account}_profile'" if profile else "") + ";",
        "-- Optional: add `HOST IP '<address>'` to the statement above to accept this account from one address only.",
        "",
        "-- Tier A. SHOW makes names, definitions and columns visible in system.tables and system.columns. It reads no table data.",
    ]
    out += [f"GRANT{oc} SHOW DATABASES, SHOW TABLES, SHOW COLUMNS, SHOW DICTIONARIES ON {scope} TO {account};" for scope in scopes]
    out += ["", "-- The system tables CodeCop's statements read (each lists only what the SHOW grants above make visible)."]
    out += [f"GRANT{oc} SELECT ON system.{t} TO {account};" for t in need["system_tables"]]
    if need["remote"] and cluster:
        out += ["", "-- Tier B on a cluster: the query log is read from every replica with clusterAllReplicas().",
                "-- On a single server leave this out (--single-server). Servers before 25.7: GRANT REMOTE ON *.* instead.",
                f"GRANT{oc} READ ON REMOTE TO {account};"]
    if sample:
        out += ["", "-- Tier D (`codecop db pull --sample`): reads table data, capped, for column statistics.",
                *(["-- With the read-only profile CodeCop cannot send its own smaller row cap: a table larger than max_rows_to_read is refused."]
                  if profile else [])]
        out += [f"GRANT{oc} SELECT ON {scope} TO {account};" for scope in scopes]
    else:
        out += ["", "-- No SELECT on your tables: this account cannot read a row of data. `--sample` adds that grant."]
    out += ["", "-- To remove it all:",
            f"-- DROP USER IF EXISTS {account}{oc};" + (f" DROP SETTINGS PROFILE IF EXISTS {account}_profile{oc};" if profile else "")]
    return "\n".join(out) + "\n"


def postgres_script(account: str = DEFAULT_ACCOUNT, databases: list[str] | None = None, schemas: list[str] | None = None, *,
                    sample: bool = False) -> str:
    account = _account(account)
    dbs = _names(databases or [], "Database")
    schema_names = _names(schemas or ["public"], "Schema")
    need = postgres_needs()
    if need["unknown"]:
        raise GrantError("A statement reads " + ", ".join(need["unknown"]) + ", which grantscript.PG_READS does not classify yet.")
    q = lambda name: '"' + name + '"'      # noqa: E731
    out = [
        "-- CodeCop read-only account for PostgreSQL. Printed by `codecop db grant-script`: nothing was connected to or run.",
        "-- Run with psql as a role that may create roles and owns (or may grant on) the schemas below. Replace <password>.",
        f"-- Allows: the capability check, the catalog (tier A) and pg_stat_statements (tier B){', and sampling (tier D)' if sample else ''}.",
        "",
        f"CREATE ROLE {account} LOGIN PASSWORD '{PLACEHOLDER}'",
        "    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 3;",
        "",
        "-- Defaults for every session of this account. A session can change them; the missing privileges below are the guard.",
        f"ALTER ROLE {account} SET default_transaction_read_only = on;",
        f"ALTER ROLE {account} SET statement_timeout = '{need['seconds']}s';",
        f"ALTER ROLE {account} SET lock_timeout = '2s';",
        f"ALTER ROLE {account} SET idle_in_transaction_session_timeout = '60s';",
    ]
    if need["all_stats"]:
        out += ["",
                "-- Tier B. pg_read_all_stats, not pg_monitor: pg_stat_statements hides other roles' statements without it.",
                "-- pg_monitor adds pg_read_all_settings and pg_stat_scan_tables (functions that lock and scan tables); CodeCop uses neither.",
                f"GRANT pg_read_all_stats TO {account};"]
    for db in dbs or [""]:
        out += ["", f"\\connect {q(db)}" if db else "-- Run what follows in each database CodeCop should read (grants on schemas are per database)."]
        if db:
            out.append(f"GRANT CONNECT ON DATABASE {q(db)} TO {account};")
        if need["table_select"]:
            out += ["-- Tier A. pg_stats shows planner statistics only for columns the role may SELECT; no predefined role lifts that.",
                    "-- CodeCop selects n_distinct, null_frac, avg_width and correlation, never the columns that hold sample values."]
            if not sample:
                out.append("-- No USAGE on the schema is granted, so its rows stay unreadable. The exception is `public`: every role has "
                           "USAGE there by default.")
        for s in schema_names:
            if sample:
                out.append(f"GRANT USAGE ON SCHEMA {q(s)} TO {account};")
            if need["table_select"] or sample:
                out.append(f"GRANT SELECT ON ALL TABLES IN SCHEMA {q(s)} TO {account};")
                out.append(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {q(s)} GRANT SELECT ON TABLES TO {account};  "
                           "-- tables the role running this creates later")
        if need["all_stats"]:
            out.append("-- pg_stat_statements must be installed here: CREATE EXTENSION IF NOT EXISTS pg_stat_statements; "
                       "(and listed in shared_preload_libraries)")
    if sample:
        out += ["", "-- Tier D (`codecop db pull --sample`) reads table rows: that is what USAGE on the schema adds above."]
    out += ["",
            "-- Not changed here because it would change every role: PUBLIC may create temporary tables in a database by default.",
            "-- To close that too: REVOKE TEMPORARY ON DATABASE <database> FROM PUBLIC;",
            "-- PostgreSQL 14 and older also let PUBLIC create objects in schema public: REVOKE CREATE ON SCHEMA public FROM PUBLIC;",
            "",
            "-- To remove it all (in each database, then once):",
            f"-- DROP OWNED BY {account}; DROP ROLE IF EXISTS {account};"]
    return "\n".join(out) + "\n"


def script(engine: str, **options) -> str:
    key = {"pg": "postgres", "postgresql": "postgres", "ch": "clickhouse"}.get((engine or "").lower(), (engine or "").lower())
    if key == "clickhouse":
        options.pop("schemas", None)
        return clickhouse_script(**options)
    if key == "postgres":
        for k in ("profile", "cluster", "on_cluster"):
            options.pop(k, None)
        return postgres_script(**options)
    raise GrantError("--engine must be clickhouse or postgres.")


def hint(rows) -> str:
    """One line for `codecop db check`, when an account it looked at could write. `rows`: (connection, capabilities, error)."""
    writable = sorted({conn.engine for conn, cap, _ in rows if cap and cap.get("account_can_write")})
    if not writable:
        return ""
    return ("An account here could write. A read-only one: " +
            " / ".join(f"`codecop db grant-script --engine {e}`" for e in writable) + " (prints the statements, runs nothing).")


def print_hint(rows, console) -> None:
    text = hint(rows)
    if text:
        console.print(text, highlight=False)


def grant_script(
    engine: str = typer.Option(..., "--engine", help="clickhouse or postgres."),
    account: str = typer.Option(DEFAULT_ACCOUNT, "--account", help="Name of the account to create."),
    database: list[str] = typer.Option([], "--database", help="Database CodeCop may read. Repeatable. Default: all (ClickHouse), "
                                       "or 'the one you run it in' (PostgreSQL)."),
    schema: list[str] = typer.Option([], "--schema", help="PostgreSQL schema whose tables CodeCop may describe. Repeatable. Default: public."),
    sample: bool = typer.Option(False, "--sample/--no-sample", help="Also grant what the optional sampling tier (`db pull --sample`) needs: "
                                "reading table data."),
    profile: bool = typer.Option(True, "--profile/--no-profile", help="ClickHouse: create a read-only settings profile with limits for the account."),
    cluster: bool = typer.Option(True, "--cluster/--single-server", help="ClickHouse: allow reading the query log from every replica."),
    on_cluster: Optional[str] = typer.Option(None, "--on-cluster", help="ClickHouse: add ON CLUSTER <name> to every statement."),
) -> None:
    """Print the statements that create a minimal read-only account for CodeCop. Connects to nothing, runs nothing."""
    try:
        text = script(engine, account=account, databases=database, schemas=schema, sample=sample, profile=profile, cluster=cluster,
                      on_cluster=on_cluster or "")
    except GrantError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    typer.echo(text, nl=False)
