"""Tier D: column statistics by sampling. Reads table data, so it runs only when asked for (`--sample`).

What comes back per column: an approximate distinct count, the share of rows held by the ten most
common values (the share only, never a value), and for date and time columns the oldest and newest
value. No other column value leaves the database.

Statements are built from identifiers the catalog returned, each checked against a strict pattern and
quoted. The read is capped: ClickHouse stops after `rows` rows (`read_overflow_mode = 'break'`, the
first rows in key order, so a skewed leading key column skews the sample); Postgres reads a
block sample sized to about `rows` rows (`TABLESAMPLE SYSTEM`).
"""

from __future__ import annotations

import re

from . import SAMPLE_LIMITS, DbError, Limits, Refused, Statement

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
TIME_TYPE = re.compile(r"^(?:Nullable\()?(?:Date|DateTime)|^(?:date|timestamp)", re.I)
SKIP_TYPE = re.compile(r"^(?:Array|Map|Tuple|Nested|JSON|Object|AggregateFunction|json|jsonb|bytea|xml|tsvector|.*\[\])", re.I)
MAX_COLUMNS = 30
TOP_SHARE_COLUMNS = 6


def _columns(table: dict) -> list[dict]:
    return [c for c in table.get("columns") or [] if IDENT.match(c["name"]) and not SKIP_TYPE.match(c["type"])][:MAX_COLUMNS]


def _check(*names: str) -> None:
    for name in names:
        if not IDENT.match(name or ""):
            raise DbError(f"`{name}` is not a plain identifier: not sampled.")


def clickhouse_statements(table: dict, rows: int) -> list[Statement]:
    """The statements `--sample` would send for one ClickHouse table."""
    _check(table["database"], table["name"])
    cols = _columns(table)
    if not cols:
        return []
    limits = Limits(seconds=SAMPLE_LIMITS.seconds, rows_to_read=rows, bytes_to_read=SAMPLE_LIMITS.bytes_to_read,
                    result_rows=SAMPLE_LIMITS.result_rows, memory_bytes=SAMPLE_LIMITS.memory_bytes, threads=SAMPLE_LIMITS.threads)
    target = f"`{table['database']}`.`{table['name']}`"
    parts = ["count() AS sampled_rows"]
    for i, c in enumerate(cols):
        parts.append(f"uniqCombined(12)(`{c['name']}`) AS d{i}")
        if TIME_TYPE.match(c["type"]):
            parts += [f"toString(min(`{c['name']}`)) AS lo{i}", f"toString(max(`{c['name']}`)) AS hi{i}"]
    out = [Statement(f"ch.sample.columns:{table['name']}", "D", f"SELECT {', '.join(parts)} FROM {target}",
                     "Approximate distinct counts, and the time range of date columns, over a capped read.", limits)]
    for i, c in enumerate(cols[:TOP_SHARE_COLUMNS * 3]):
        if TIME_TYPE.match(c["type"]) or len(out) > TOP_SHARE_COLUMNS:
            continue
        out.append(Statement(
            f"ch.sample.top_share:{table['name']}.{c['name']}", "D",
            f"SELECT sum(n) AS sampled_rows, count() AS values_seen, arraySum(arraySlice(arrayReverseSort(groupArray(n)), 1, 10)) AS top10_rows "
            f"FROM (SELECT count() AS n FROM {target} GROUP BY `{c['name']}`)",
            "How concentrated a column is: the share of rows in its ten most common values. No value is returned.", limits))
    return out


def postgres_statements(table: dict, rows: int) -> list[Statement]:
    _check(table["schema"], table["name"])
    cols = _columns(table)[:12]
    if not cols:
        return []
    percent = min(100.0, max(0.001, round(100.0 * rows / max(table.get("rows") or 1, 1), 4)))
    target = f"\"{table['schema']}\".\"{table['name']}\" TABLESAMPLE SYSTEM ({percent}) REPEATABLE (1)"
    parts = ["count(*) AS sampled_rows"]
    for i, c in enumerate(cols):
        parts.append(f"count(DISTINCT \"{c['name']}\") AS d{i}")
        if TIME_TYPE.match(c["type"]):
            parts += [f"min(\"{c['name']}\")::text AS lo{i}", f"max(\"{c['name']}\")::text AS hi{i}"]
    return [Statement(f"pg.sample.columns:{table['name']}", "D", f"SELECT {', '.join(parts)} FROM {target}",
                      "Distinct counts, and the time range of date columns, over a block sample.", SAMPLE_LIMITS)]


def statements(engine: str, table: dict, rows: int) -> list[Statement]:
    return clickhouse_statements(table, rows) if engine == "clickhouse" else postgres_statements(table, rows)


def run(reader, catalog: dict, *, tables: list[str] | None = None, rows: int = 1_000_000, max_tables: int = 10) -> dict:
    """Sample the named tables (or the largest ones). Returns per-column statistics; raises nothing for one refused table."""
    wanted = {t.split(".")[-1] for t in tables or []}
    chosen = [t for t in catalog.get("tables") or [] if (not wanted or t["name"] in wanted) and t.get("columns")
              and (t.get("engine") == "postgres" or "MergeTree" in t.get("engine", ""))]
    chosen = sorted(chosen, key=lambda t: -(t.get("rows") or 0))[:max_tables]
    out = []
    for table in chosen:
        try:
            stmts = statements(reader.engine, table, rows)
        except DbError as e:
            out.append({"table": table["name"], "ok": False, "error": str(e)})
            continue
        cols = _columns(table) if reader.engine == "clickhouse" else _columns(table)[:12]
        entry = {"table": table["name"], "ok": True, "sampled_rows": 0, "table_rows": table.get("rows") or 0, "columns": {},
                 "basis": "first rows in key order" if reader.engine == "clickhouse" else "block sample"}
        for stmt in stmts:
            try:
                if reader.engine == "clickhouse":
                    reader.extra_settings = {"read_overflow_mode": "break"}
                rows_back = reader.run_statement(stmt, {})
            except Refused as e:
                entry.setdefault("refused", []).append(str(e)[:160])
                continue
            finally:
                if reader.engine == "clickhouse":
                    reader.extra_settings = {}
            if not rows_back:
                continue
            r = rows_back[0]
            if ".columns:" in stmt.id:
                entry["sampled_rows"] = int(r["sampled_rows"] or 0)
                for i, c in enumerate(cols):
                    if f"d{i}" in r:
                        col = entry["columns"].setdefault(c["name"], {})
                        col["distinct_in_sample"] = int(r[f"d{i}"] or 0)
                        if f"lo{i}" in r:
                            col["min"], col["max"] = r[f"lo{i}"], r[f"hi{i}"]
            else:
                name = stmt.id.rsplit(".", 1)[-1]
                total = int(r["sampled_rows"] or 0)
                entry["columns"].setdefault(name, {})["top10_share"] = round(int(r["top10_rows"] or 0) / total, 4) if total else None
        out.append(entry)
    return {"engine": reader.engine, "rows_cap": rows, "tables": out}
