"""The real database in an ask (decision 2, laptop side): the baseline statement planned, or run read-only, on a connection
the user opted in, with counts and timings coming back and never a row value.

Off unless a connection is opted in under `[assist.real_db.<connection name>]` in codecop.toml:

    [assist.real_db.postgres]          # the connection's name as `codecop db check` lists it
    mode = "plan"                      # off (default) | plan (EXPLAIN, never executed) | execute (read-only execution)
    env_file = ".env.readonly"         # where `codecop db` reads the connection from (optional: else the environment)

What reaches the server, and how (each one a guardrail of its own):

  1. One statement, parsed with the SQL parser (sqlglot), never matched as text: its root is a SELECT (or UNION /
     INTERSECT / EXCEPT of SELECTs) or an EXPLAIN of one; no node anywhere in it writes, locks, sets, copies, creates or
     calls (INSERT / UPDATE / DELETE / MERGE in a CTE, SELECT INTO, FOR UPDATE / SHARE, ...); every function is one the
     parser knows as a built-in or one of a short list of built-ins, and none of the functions that act outside the
     statement (pg_sleep, pg_read_file, dblink, lo_*, set_config, nextval, advisory locks, ...).
  2. The text sent is re-rendered from the syntax tree, then wrapped by CodeCop: `EXPLAIN (FORMAT JSON)` for plan, and
     for execute `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)` over the statement capped at the row cap. A
     statement with parameters is never executed: it gets the generic plan (PostgreSQL 16+), or nothing.
  3. A read-only session (realdb.postgres SESSION_SETUP, confirmed by the server) and a READ ONLY transaction that is
     rolled back, with `statement_timeout` and `lock_timeout` from `[assist] real_statement_timeout_s` and
     `real_lock_timeout_s`; the second lock of realdb.check_statement on the statement text.
  4. What comes back: plan node types, table and index names, row counts, buffers, the server's execution time. Never a
     row, never a predicate's text, never a value. Every statement sent is in the connection's audit file (db_audit.jsonl)
     with the ask id.

PostgreSQL only in this slice. Never run against a real database while it was built: tested on a local container.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

MODES = ("off", "plan", "execute")
ALLOWED_ROOTS = ("Select", "Union", "Intersect", "Except")
FORBIDDEN_NODES = ("Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Command", "Into", "Lock", "Transaction",
                   "Commit", "Rollback", "Set", "Copy", "Use", "TruncateTable", "Grant", "Pragma", "LoadData", "Kill", "Analyze",
                   "Refresh", "Cache", "Uncache", "Describe")
# functions that act outside the statement: time, files, other servers, settings, sequences, locks, signals, large objects
FORBIDDEN_FUNC = re.compile(
    r"^(?:pg_sleep\w*|pg_read_\w+|pg_ls_\w+|pg_stat_file|pg_file_\w+|pg_write\w*|lo_\w+|dblink\w*|set_config|current_setting|nextval|"
    r"setval|currval|lastval|pg_advisory\w*|pg_try_advisory\w*|pg_terminate_backend|pg_cancel_backend|pg_reload_conf|"
    r"pg_rotate_logfile\w*|pg_switch_\w+|pg_promote|pg_notify|pg_logical_\w+|pg_replication_\w+|pg_create_\w+|pg_drop_\w+|"
    r"pg_stat_reset\w*|query_to_xml\w*|table_to_xml\w*|cursor_to_xml\w*|database_to_xml\w*|schema_to_xml\w*|txid_\w+|"
    r"pg_current_\w+|pg_export_snapshot|pg_import_\w+|pg_backup_\w+|pg_wal_\w+|pg_xact_\w+|copy\w*|system|exec\w*)$", re.I)
# built-ins the parser does not model as their own expression (they come out as Anonymous): allowed by name
BUILTIN_ANON = re.compile(
    r"^(?:date_trunc|date_part|to_char|to_date|to_timestamp|to_number|age|justify_\w+|make_\w+|extract|"
    r"jsonb?_\w+|row_to_json|to_jsonb?|array_\w+|cardinality|unnest|string_to_array|regexp_\w+|split_part|left|right|"
    r"btrim|ltrim|rtrim|lpad|rpad|initcap|translate|replace|repeat|reverse|strpos|position|format|concat_ws|md5|"
    r"encode|decode|octet_length|bit_length|char_length|character_length|greatest|least|nullif|width_bucket|"
    r"abs|ceil|ceiling|floor|round|trunc|sign|mod|div|power|sqrt|ln|log|exp|percentile_\w+|mode|bool_and|bool_or|every|"
    r"string_agg|array_agg|count|sum|avg|min|max|stddev\w*|variance|var_\w+|corr|covar_\w+|regr_\w+|"
    r"row_number|rank|dense_rank|percent_rank|cume_dist|ntile|lag|lead|first_value|last_value|nth_value|"
    r"generate_series|now|statement_timestamp|transaction_timestamp|clock_timestamp|timezone|gen_random_uuid|uuid_\w+|"
    r"lower|upper|length|substr|substring|trim|coalesce|concat|starts_with|ts_\w+|to_tsvector|to_tsquery|plainto_tsquery|"
    r"phraseto_tsquery|websearch_to_tsquery|setweight|similarity|word_similarity|isfinite|date_bin|any_value)$", re.I)
PARAMS = re.compile(r"\$\d+|\{\w+\s*:[^{}]+\}|(?<![\w:]):[A-Za-z_]\w*|(?<![\w?])\?(?![\w?|&-])|%\(\w+\)s|(?<!%)%s\b")


class Refused(ValueError):
    """The statement is not one the guardrail lets reach a real database. The text says why."""


def guard(sql: str) -> dict:
    """{sql: the re-rendered statement, has_params} for an allowed statement; Refused otherwise. Parser, not text checks."""
    import sqlglot
    from sqlglot import exp
    text = (sql or "").strip()
    if not text:
        raise Refused("no statement")
    m = re.match(r"^\s*EXPLAIN\b(?:\s*\((?:[^()]|\([^()]*\))*\))?(?:\s+(?:ANALYZE|VERBOSE))*\s+", text, re.I)
    if m:
        text = text[m.end():]           # an EXPLAIN of a SELECT: CodeCop wraps the SELECT itself
    has_params = bool(PARAMS.search(re.sub(r"'(?:[^']|'')*'", "''", text)))
    parse_text = text
    if has_params:
        # placeholders become typed NULLs only to parse: the statement with parameters is never executed
        parse_text = re.sub(r"\{(\w+)\s*:[^{}]+\}", r"$9999", parse_text)
        parse_text = re.sub(r"%\(\w+\)s|(?<!%)%s\b|(?<![\w?])\?(?![\w?|&-])", "$9999", parse_text)
    try:
        trees = [t for t in sqlglot.parse(parse_text, read="postgres") if t is not None]
    except Exception as e:      # noqa: BLE001 -- sqlglot's several error types
        raise Refused(f"does not parse: {str(e).splitlines()[0][:160]}") from None
    if len(trees) != 1:
        raise Refused(f"{len(trees)} statements: one statement only")
    tree = trees[0]
    root = tree.this if isinstance(tree, exp.With) else tree
    if type(root).__name__ not in ALLOWED_ROOTS:
        raise Refused(f"a {type(root).__name__.upper()} statement: only SELECT (or EXPLAIN of a SELECT) is allowed")
    for node in tree.walk():
        name = type(node).__name__
        if name in FORBIDDEN_NODES:
            raise Refused(f"it contains {name.upper()}: only reads are allowed")
        if isinstance(node, exp.Select) and node.args.get("locks"):
            raise Refused("FOR UPDATE / FOR SHARE takes row locks: not allowed")
        if isinstance(node, exp.Func):
            fname = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if FORBIDDEN_FUNC.match(fname) or (isinstance(node, exp.Anonymous) and FORBIDDEN_FUNC.match(str(node.this or ""))):
                raise Refused(f"function {fname} acts outside the statement: not allowed")
            if isinstance(node, exp.Anonymous) and not BUILTIN_ANON.match(fname):
                raise Refused(f"function {fname} is not a built-in on the allow-list: not allowed")
        if isinstance(node, exp.Table) and node.args.get("db") and str(node.args["db"]).lower() in ("pg_catalog", "information_schema") \
                and node.name.lower().startswith(("pg_authid", "pg_shadow", "pg_user_mapping")):
            raise Refused("reads a system table of credentials: not allowed")
    rendered = tree.sql(dialect="postgres")
    if has_params:
        rendered = rendered.replace("$9999", "$1")      # only planned (generic plan), never executed
    return {"sql": rendered, "has_params": has_params}


# ---- the plan, counts only ---------------------------------------------------------------------------------------------

KEEP_NODE = ("Node Type", "Relation Name", "Index Name", "Plan Rows", "Actual Rows", "Actual Loops", "Shared Hit Blocks",
             "Shared Read Blocks", "Rows Removed by Filter", "Join Type", "Strategy", "Parallel Aware")


def counts_only(plan: dict) -> dict:
    """A plan node with its counts and names, its children likewise: no predicate, no output list, no value."""
    out = {k: plan[k] for k in KEEP_NODE if k in plan}
    kids = [counts_only(c) for c in plan.get("Plans") or []]
    if kids:
        out["Plans"] = kids
    return out


def summary_of(doc: dict, mode: str) -> dict:
    root = doc.get("Plan") or {}
    nodes: list[dict] = []

    def walk(n: dict) -> None:
        nodes.append(n)
        for c in n.get("Plans") or []:
            walk(c)
    walk(root)
    scans = [{"node": n.get("Node Type"), "table": n.get("Relation Name"), **({"index": n["Index Name"]} if n.get("Index Name") else {}),
              **({"rows": n.get("Actual Rows")} if mode == "execute" else {"estimated_rows": n.get("Plan Rows")})}
             for n in nodes if n.get("Relation Name")]
    out = {"scans": scans, "estimated_rows": root.get("Plan Rows"), "estimated_cost": root.get("Total Cost")}
    if mode == "execute":
        out.update(rows_returned=root.get("Actual Rows"), buffers=int(root.get("Shared Hit Blocks") or 0) + int(root.get("Shared Read Blocks") or 0),
                   execution_ms=doc.get("Execution Time"), planning_ms=doc.get("Planning Time"),
                   rows_read=sum(int(n.get("Actual Rows") or 0) * int(n.get("Actual Loops") or 1) + int(n.get("Rows Removed by Filter") or 0)
                                 for n in nodes if n.get("Relation Name")))
    return out


def run_guarded(con, sql: str, mode: str, *, statement_timeout_s: float, lock_timeout_s: float, row_cap: int, audit=None,
                ask_id: str = "", version_num: int = 0) -> dict:
    """Send the guarded statement on an open pg8000 connection (read-only session). Returns counts and timings only."""
    from .realdb import Statement, check_statement, Limits
    if mode not in ("plan", "execute"):
        raise Refused("mode is plan or execute")
    g = guard(sql)
    body = g["sql"]
    check_statement(Statement("assist.read", "C", body, "the ask's statement, guarded"))       # the second lock: a single read
    if g["has_params"]:
        if mode == "execute":
            mode = "plan"               # a statement with parameters is never executed: its generic plan only
        if version_num and version_num < 160000:
            raise Refused("a statement with parameters gets a generic plan only on PostgreSQL 16 or later")
        wrapped = f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) {body}"
    elif mode == "plan":
        wrapped = f"EXPLAIN (FORMAT JSON) {body}"
    else:
        wrapped = f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) SELECT * FROM ({body}) codecop_q LIMIT {int(row_cap)}"
    stmt = Statement(f"assist.{mode}", "C", wrapped, f"assist ask {ask_id}: {mode} of the baseline statement",
                     Limits(seconds=max(int(statement_timeout_s), 1), result_rows=1))
    started = time.monotonic()
    try:
        con.run("BEGIN TRANSACTION READ ONLY")
        con.run(f"SET LOCAL statement_timeout = {int(statement_timeout_s * 1000)}")
        con.run(f"SET LOCAL lock_timeout = {int(lock_timeout_s * 1000)}")
        state = con.run("SHOW transaction_read_only")[0][0]
        if state != "on":
            raise Refused("the server did not confirm a read-only transaction: nothing was sent")
        rows = con.run(wrapped)
    except Refused:
        _rollback(con)
        raise
    except Exception as e:      # noqa: BLE001 -- the driver's own error types
        _rollback(con)
        if audit is not None:
            audit.record(stmt, {"ask": ask_id}, started=started, error=str(e)[:300])
        raise Refused(f"the server refused it: {_code(e)}") from None
    _rollback(con)
    doc = rows[0][0]
    doc = json.loads(doc) if isinstance(doc, str) else doc
    doc = doc[0] if isinstance(doc, list) else doc
    out = {"mode": mode, "summary_of": summary_of(doc, mode), "plan": counts_only(doc.get("Plan") or {}),
           "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "row_cap": int(row_cap), "values_returned": False}
    if audit is not None:
        audit.record(stmt, {"ask": ask_id}, started=started, rows=1)
    return out


def _rollback(con) -> None:
    try:
        con.run("ROLLBACK")
    except Exception:       # noqa: BLE001
        pass


def _code(e: Exception) -> str:
    text = str(e)
    m = re.search(r"'C': '([0-9A-Z]{5})'", text) or re.search(r"\b([0-9A-Z]{5})\b", text)
    return f"SQLSTATE {m.group(1)}" if m else type(e).__name__


# ---- for an ask --------------------------------------------------------------------------------------------------------

def opted_in(settings: dict, engine: str = "postgres") -> dict[str, dict]:
    """connection name -> its [assist.real_db.<name>] table, for the connections whose mode is not off."""
    out = {}
    for name, table in (settings.get("real_db") or {}).items():
        if isinstance(table, dict) and str(table.get("mode") or "off") in ("plan", "execute"):
            out[str(name)] = table
    return out


def for_ask(ctx, rec: dict, config: dict, settings: dict) -> dict | None:
    """The real-database part of an ask, for the first opted-in connection of the ask's engine; None when none is."""
    from . import realdb
    from .realdb.postgres import SESSION_SETUP
    if ctx.engine != "postgres":
        return None
    chosen = opted_in(settings)
    if not chosen:
        return None
    name, table = next(iter(chosen.items()))
    mode = str(table.get("mode"))
    env_file = table.get("env_file")
    conns = realdb.load_connections(Path(env_file) if env_file else None, config=config, use_environment=not env_file)
    conn = next((c for c in conns if c.name == name and c.engine == "postgres"), None)
    if conn is None:
        return {"mode": mode, "connection": name, "refused": f"no connection named {name} ({len(conns)} found)"}
    sql = (rec.get("resolved") or {}).get("sql") or ""
    try:
        guard(sql)
    except Refused as e:
        return {"mode": mode, "connection": name, "refused": f"not sent: {e}"}
    from .realdb.postgres import PostgresReader
    audit = realdb.Audit(ctx.out, conn)
    with PostgresReader(conn, audit) as reader:
        con = reader.con
        version = int(con.run("SHOW server_version_num")[0][0])
        try:
            got = run_guarded(con, sql, mode, statement_timeout_s=float(settings["real_statement_timeout_s"]),
                              lock_timeout_s=float(settings["real_lock_timeout_s"]), row_cap=int(settings["real_row_cap"]),
                              audit=audit, ask_id=rec.get("id", ""), version_num=version)
        except Refused as e:
            return {"mode": mode, "connection": name, "refused": f"not sent: {e}"}
    s = got["summary_of"]
    words = (f"{got['mode']}: " + ", ".join(f"{x['node']} on {x['table']}" + (f" using {x['index']}" if x.get("index") else "") for x in s["scans"][:6])
             + (f"; {s.get('rows_returned')} rows returned (cap {got['row_cap']}), {s.get('buffers')} buffers, {s.get('execution_ms')} ms on the server"
                if got["mode"] == "execute" else f"; estimated {s.get('estimated_rows')} rows"))
    _ = SESSION_SETUP
    return {"mode": got["mode"], "connection": name, "summary": words, "facts": s, "basis": "production " + got["mode"],
            "values_returned": False}
