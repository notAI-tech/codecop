"""PostgreSQL plans: an index, built without blocking writes.

The sandbox ran `CREATE INDEX`; production gets `CREATE INDEX CONCURRENTLY`, which takes a SHARE UPDATE EXCLUSIVE
lock (reads and writes go on), scans the table twice, and cannot run inside a transaction. If it fails it leaves an
INVALID index behind, so the plan checks `indisvalid` and says how to start over.
"""

from __future__ import annotations

import re

from ..engines.pg_ddl import parse_index, split_statements, statement_kind
from .clickhouse import PlanError, expected_read
from .common import estimate_label, estimates, normalize_sql, step

PARAM = re.compile(r"\{(\w+)(?::([^{}]+))?\}")


def concurrently(stmt: str) -> str:
    """`CREATE [UNIQUE] INDEX [CONCURRENTLY] [IF NOT EXISTS] name ...` in its online, re-runnable form."""
    m = re.match(r"\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(IF\s+NOT\s+EXISTS\s+)?", stmt, re.I)
    return f"CREATE {'UNIQUE ' if m.group(1) else ''}INDEX CONCURRENTLY IF NOT EXISTS " + stmt[m.end():]


def qualified(index_name: str, table: str) -> str:
    """An index lives in its table's schema; DROP INDEX needs that schema when it is not on the search path."""
    schema = table.replace('"', "").rpartition(".")[0]
    return f"{schema}.{index_name}" if schema and "." not in index_name else index_name


def explain_sql(sql: str, params: dict) -> str:
    from ..engines.postgres import render_params
    return "EXPLAIN (ANALYZE, BUFFERS) " + render_params(normalize_sql(sql), params)


def index_plan(findings: dict, finding: dict, variant: dict, catalog_sizes, setup_seconds: float | None) -> dict:
    statements = [s.strip().rstrip(";") for script in variant.get("setup_sql") or [] for s in split_statements(script)]
    indexes = [(s, parse_index(s)) for s in statements if statement_kind(s) in ("index", "unique_index")]
    indexes = [(s, ix) for s, ix in indexes if ix]
    if not indexes:
        raise PlanError("the variant's setup has no CREATE INDEX")
    steps, warnings, rollback_sql, first_sizes = [], [], [], None
    names = [qualified(ix.name, ix.table) for _, ix in indexes]
    tables = list(dict.fromkeys(ix.table for _, ix in indexes))
    steps.append(step("precheck", "Look for long transactions and leftovers", "prepare", [
        "SELECT count(*) AS long_transactions FROM pg_stat_activity WHERE xact_start < now() - interval '5 minutes' AND pid <> pg_backend_pid()",
        "SELECT c.relname AS invalid_index FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE NOT i.indisvalid AND c.relname IN ("
        + ", ".join("'" + ix.name.split(".")[-1].replace("'", "''") + "'" for _, ix in indexes) + ")",
    ], effect="read", expect={"statement": 1, "max_rows": 0},
        chips=["the build waits for every transaction older than itself: a long one stalls it", "an invalid index of this name is a failed earlier build: drop it first"]))
    total = {"extra_disk_bytes": 0, "low": 0, "high": 0}
    for stmt, ix in indexes:
        table = next((t for t in finding["tables"] if t.replace('"', "") == ix.table.replace('"', "")), ix.table)
        sizes = catalog_sizes(table)
        first_sizes = first_sizes or sizes
        est = estimates(findings, finding, {**variant, "storage_delta_bytes": int((variant.get("storage_delta_bytes") or 0) / len(indexes))}, table, sizes,
                        setup_seconds / len(indexes) if setup_seconds else None, slower=3.0)
        if est["duration_s"]:
            est["basis"].append("time: CONCURRENTLY scans the table twice and waits for open transactions; counted as 3x a plain build")
        est["label"] = estimate_label(est)
        for k, v in (("extra_disk_bytes", est["extra_disk_bytes"] or 0), ("low", (est["duration_s"] or {}).get("low", 0)),
                     ("high", (est["duration_s"] or {}).get("high", 0))):
            total[k] += v
        total.setdefault("basis", []).extend(b for b in est["basis"] if b not in total.get("basis", []))
        name = qualified(ix.name, ix.table)
        drop = f"DROP INDEX CONCURRENTLY IF EXISTS {name}"
        rollback_sql.insert(0, drop)
        chips = ["reads and writes continue", "cannot run inside a transaction block", "other schema changes and VACUUM on the table wait until it ends"]
        if sizes.get("kind") == "partitioned table":
            chips.append("the table is partitioned: CONCURRENTLY is not allowed on the parent; build it on each partition, then on the parent")
            warnings.append({"code": "partitioned", "detail": f"{table} is partitioned: build the index on each partition first"})
        steps.append(step(f"create_{ix.name.split('.')[-1]}", f"Build {ix.name.split('.')[-1]} without blocking writes", "build", [concurrently(stmt)],
                          undo=[drop], locks="SHARE UPDATE EXCLUSIVE on " + ix.table,
                          estimate={k: est[k] for k in ("is_estimate", "duration_s", "extra_disk_bytes", "basis", "label", "sizes_from")}, chips=chips))
        steps.append(step(f"verify_{ix.name.split('.')[-1]}", "Check the index is valid", "verify", [
            f"SELECT i.indisvalid AS valid, i.indisready AS ready, pg_relation_size(i.indexrelid) AS bytes FROM pg_index i "
            f"WHERE i.indexrelid = '{name}'::regclass"], effect="read", expect={"min_rows": 1, "every": {"valid": True, "ready": True}},
            chips=[f"not valid: {drop}, then build again"]))
    for stmt in statements:
        if statement_kind(stmt) not in ("index", "unique_index"):
            steps.insert(1, step("setup_other", " ".join(stmt.split()[:3])[:60], "build", [stmt], reversible=False, chips=["as the sandbox ran it; no automatic undo"]))
            warnings.append({"code": "manual", "detail": "one setup statement is not a CREATE INDEX: it is run as written"})
    steps.append(step("analyze", "Refresh planner statistics", "build", [f"ANALYZE {t}" for t in tables], locks="SHARE UPDATE EXCLUSIVE, brief",
                      chips=["an index on an expression has no statistics until the table is analyzed", "changes statistics only"]))
    first = indexes[0][1]
    steps.append(step("confirm", "Confirm the query uses the index", "confirm", [explain_sql(variant["sql"], finding.get("params") or {})], effect="read",
                      chips=["parameter values are the sandbox's: use real ones", f"the plan should show an index scan on {first.name.split('.')[-1]}",
                             "EXPLAIN ANALYZE runs the query"],
                      expect={"measure": {"sql": variant["sql"], "params": finding.get("params") or {}, **(expected_read(variant) or {})}}))
    est_all = {"is_estimate": True, "extra_disk_bytes": total["extra_disk_bytes"] or None,
               "duration_s": {"low": total["low"], "high": total["high"]} if total["high"] else None, "sizes_from": first_sizes["source"], "basis": total.get("basis", [])}
    est_all["label"] = estimate_label(est_all)
    same_query = normalize_sql(variant.get("sql", "")) == normalize_sql(finding["baseline_sql"])
    return {
        "recipe": "index", "table": tables[0], "tables": tables, "indexes": names, "sizes": first_sizes, "estimates": est_all, "warnings": warnings,
        "steps": steps,
        "rollback": [{"when": "at any point", "possible": True, "loses": "nothing: the table's data is not touched", "sql": rollback_sql}],
        "code": {"needs_patch": not same_query, "call_sites": [{
            "file": finding["site"]["file"], "line": finding["site"]["line"], "symbol": finding["site"].get("symbol") or "",
            "change": "none: the query is unchanged" if same_query else "the query changes too: see the patch"}],
            "other_readers": [], "reader_counts": {}, "writers": []},
    }
