"""How a query's filters line up with each table's sorting key.

Computed from the table definition and the benchmarked SQL, without the agent, so
the report can draw it: the ORDER BY columns in order, and for every filtered
column whether the filter can narrow the read.

A filter is `used` when its column is in the sorting key and every earlier key
column has an equality (or IN) filter, `skipped` when it is in the key but an
earlier key column is not pinned, `partition` when it only prunes partitions,
and `none` when the key does not contain it. This is the prefix rule: ClickHouse
can sometimes do a little better on a skipped column, never worse.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from .discover.schema import _split_top, find_tables

WORD = re.compile(r"[A-Za-z_]\w*")
OP_STRENGTH = {"eq": 0, "in": 1, "range": 2, "like": 3, "other": 4}
OPS = (
    (exp.EQ, "eq"), (exp.In, "in"), (exp.Between, "range"), (exp.GT, "range"), (exp.GTE, "range"), (exp.LT, "range"),
    (exp.LTE, "range"), (exp.Like, "like"), (exp.ILike, "like"), (exp.NEQ, "other"),
)


def _strip_outer(text: str) -> str:
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for i, c in enumerate(text):
            depth += c == "("
            depth -= c == ")"
            if depth == 0 and i < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def key_parts(order_by: str) -> list[str]:
    inner = _strip_outer(order_by or "")
    if not inner or inner.lower() == "tuple()":
        return []
    return [p.strip() for p in _split_top(inner) if p.strip()]


def query_filters(sql: str, table: str, columns: set[str], keyed: set[str] = frozenset()) -> dict[str, str]:
    """Column -> strongest filter operator, for WHERE and PREWHERE of every SELECT that reads `table`."""
    try:
        tree = sqlglot.parse_one(sql, read="clickhouse")
    except Exception:
        return {}
    short = table.split(".")[-1]
    found: dict[str, str] = {}
    for select in tree.find_all(exp.Select):
        tables = [t for t in select.find_all(exp.Table) if t.find_ancestor(exp.Select) is select]
        sources = [t.name for t in tables]
        if short not in sources and not any(s.startswith(short + "__") for s in sources):
            continue
        # the names this SELECT gives the table (its alias, or its own name), and every name it gives other sources: a
        # column qualified with another source's name (`t.scan_id` where t is the joined table) is not a filter on it
        mine = {(t.alias_or_name or "").lower() for t in tables if t.name == short or t.name.startswith(short + "__")}
        mine |= {t.name.lower() for t in tables if t.name == short or t.name.startswith(short + "__")}
        others = {(t.alias_or_name or "").lower() for t in tables} - mine
        others |= {(s.alias or "").lower() for s in select.find_all(exp.Subquery) if s.find_ancestor(exp.Select) is select and s.alias}

        def ours(col: exp.Column) -> bool:
            q = (col.table or "").lower()
            return not q or q in mine or q not in others
        for clause in (select.args.get("where"), select.args.get("prewhere")):
            if clause is None:
                continue
            for node in clause.walk():
                op = next((name for cls, name in OPS if isinstance(node, cls)), None)
                if op is None or node.find_ancestor(exp.Select) is not select:
                    continue
                if node.find_ancestor(exp.Or, exp.Not) is not None and op != "other":
                    op = "other"       # an OR or NOT branch cannot narrow a key range on its own
                # the filtered side is `this`; a column wrapped in a function still counts, weaker
                target = node.this
                names = [c.name for c in target.find_all(exp.Column) if ours(c)] if target is not None else []
                wrapped = not isinstance(target, exp.Column)
                for name in names:
                    if columns and name not in columns:
                        continue
                    # f(col) = x cannot use the key; f(col) >= x can when col is a key or partition column
                    kind = "other" if wrapped and (op in ("eq", "in") or name not in keyed) else op
                    if name not in found or OP_STRENGTH[kind] < OP_STRENGTH[found[name]]:
                        found[name] = kind
    return found


def table_access(create_sql: str, name: str, baseline_sql: str, rows_estimate: int | None = None) -> dict:
    tables = find_tables("", create_sql)
    t = tables[0] if tables else None
    columns = {c if isinstance(c, str) else c.get("name", "") for c in (t.columns if t else [])}
    order = key_parts(t.order_by if t else "")
    partition = (t.partition_by if t else "") or ""
    key_cols = [[w for w in WORD.findall(part) if not columns or w in columns] for part in order]
    partition_cols = {w for w in WORD.findall(partition) if not columns or w in columns}
    filters = query_filters(baseline_sql, name, columns, partition_cols | {c for cols in key_cols for c in cols})
    out, pinned = [], True
    state = {}
    for cols in key_cols:      # walk the key left to right; the usable prefix ends at the first unpinned column
        ops = [filters[c] for c in cols if c in filters]
        for c in cols:
            if c in filters:
                state.setdefault(c, "used" if pinned and filters[c] != "other" else "skipped")
        pinned = pinned and bool(ops) and all(o in ("eq", "in") for o in ops)
    for column, op in sorted(filters.items(), key=lambda kv: OP_STRENGTH[kv[1]]):
        key = state.get(column) or "none"
        if key != "used" and column in partition_cols and op != "other":
            key = "partition"
        out.append({"column": column, "op": op, "key": key})
    rank = {"used": 0, "partition": 1, "skipped": 2, "none": 3}
    out.sort(key=lambda f: rank[f["key"]])
    return {
        "table": name, "engine": (t.engine if t else "") or "", "order_by": order, "partition_by": partition,
        "rows_estimate": rows_estimate, "filters": out,
    }


def new_order_by(setup_sql: list[str]) -> list[str]:
    """The sorting key a variant introduces: a re-keyed copy's ORDER BY, or a projection's."""
    for stmt in setup_sql or []:
        if re.match(r"\s*CREATE\s+TABLE", stmt, re.I):
            tables = find_tables("", stmt)
            if tables and tables[0].order_by:
                return key_parts(tables[0].order_by)
            m = re.search(r"\bORDER\s+BY\s+(\(.*?\)|[\w.]+)\s*(?:SETTINGS\b.*|PRIMARY\s+KEY\b.*|TTL\b.*|AS\s+SELECT\b.*)?$", stmt.strip().rstrip(";"), re.I | re.S)
            if m:      # CREATE TABLE copy AS original ... ORDER BY (...)
                return key_parts(m.group(1))
        m = re.search(r"ADD\s+PROJECTION\b.*?\bORDER\s+BY\s+(.+?)\)\s*$", stmt, re.I | re.S)
        if m:
            return key_parts(m.group(1))
    return []
