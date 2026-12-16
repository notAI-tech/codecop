"""Derive integer windows from bound SQLite reads when the schema provides no distribution.

Keep the units as written. An integer epoch may represent seconds, milliseconds or
microseconds even when the declaration and the column name are identical.
"""
from __future__ import annotations

import re
from collections import defaultdict

import sqlglot
from sqlglot import exp

from .matchrow import PLACEHOLDER


def _bounds(sql: str, params: dict, tables: dict):
    try:
        tree = sqlglot.parse_one(PLACEHOLDER.sub(r":\1", sql), read="sqlite")
    except Exception:  # A statement SQLite accepts need not parse in sqlglot.
        return
    if not isinstance(tree, exp.Select) or tree.find(exp.Subquery, exp.CTE) or not tree.args.get("where"):
        return
    aliases = {t.alias_or_name.lower(): t.name.lower() for t in tree.find_all(exp.Table)}
    bounds = defaultdict(lambda: (set(), set()))

    def bind(col, val, lower):
        if not isinstance(col, exp.Column) or not isinstance(val, exp.Placeholder):
            return
        raw = str(params.get(val.name))
        if not re.fullmatch(r"\d{1,16}", raw):
            return
        name = col.name.lower()
        owners = [alias for alias, table in aliases.items() if (not col.table or alias == col.table.lower())
                  and any(c.get("name", "").lower() == name for c in tables.get(table, {}).get("columns", []))]
        if len(owners) == 1:
            bounds[owners[0], name][0 if lower else 1].add(int(raw))

    where = tree.args["where"]
    for test in where.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
        if test.find_ancestor(exp.Not) or test.find_ancestor(exp.Select) is not tree:
            continue
        if isinstance(test, exp.Between):
            bind(test.this, test.args["low"], True)
            bind(test.this, test.args["high"], False)
        else:
            lower = isinstance(test, (exp.GT, exp.GTE))
            bind(test.left, test.right, lower)
            bind(test.right, test.left, not lower)
    for (alias, name), (lows, highs) in bounds.items():
        for lo in lows:
            if above := [hi for hi in highs if hi > lo]:
                yield (aliases[alias], name), (lo, min(above))


def fit_windows(tables: dict, candidates: list[dict], types: dict | None = None) -> list[dict]:
    """Include one window of controls on either side. Never override an agent or catalog profile."""
    wanted = defaultdict(set)
    for c in candidates:
        sql, params = c.get("baseline_sql") or "", c.get("params") or {}
        if not params or c.get("sql_from") == "query_log" or not re.search(r"[<>]|\bbetween\b", sql, re.I):
            continue
        for key, window in _bounds(sql, params, tables):
            wanted[key].add(window)
    changes = []
    for (table, name), windows in sorted(wanted.items()):
        t = tables[table]
        col = next(c for c in t["columns"] if c["name"].lower() == name)
        # Integer fields with date-like names can be guessed as rolling epoch seconds,
        # even if the query binds milliseconds or a fixed historical window.
        epoch = col.get("kind") == "timestamp" and "int" in (types or {}).get(table, {}).get(name, "").lower()
        if t.get("basis") != "schema only, no agent" or (col.get("kind") != "int" and not epoch) or col.get("pinned"):
            continue
        lo, hi = min(a for a, b in windows), max(b for a, b in windows)
        if lo < col.get("max", 1000) or hi > 2**53 or hi - lo > 100 * min(b - a for a, b in windows):
            continue  # already covered, precision loss, or competing units / widely separated windows
        width = hi - lo
        col.pop("days_back", None)
        col.update(kind="int", min=max(0, lo - width), max=hi + width, source="schema only: bound integer query window")
        changes.append({"table": t["name"], "column": col["name"], "min": col["min"], "max": col["max"]})
    return changes


def empty_aggregate(sb, sql: str, params: dict) -> bool | None:
    """A top-level ungrouped aggregate can emit a scalar even when its filters rejected every row."""
    if not re.search(r"\b(?:count|sum|min|max|avg|total|group_concat)\s*\(", sql, re.I):
        return False
    try:
        from .engines.sqlite import render_params
        tree = sqlglot.parse_one(render_params(sql, params), read="sqlite")
        aggregates = [a for a in tree.find_all(exp.AggFunc) if a.find_ancestor(exp.Select) is tree]
        if not isinstance(tree, exp.Select) or tree.args.get("group") or tree.args.get("having") or tree.find(exp.Window) or not aggregates:
            # Keep derived tables intact. Only an aggregate in this SELECT
            # can turn an empty input into a misleading scalar result.
            return False
        # Removing the projection also drops FILTER. Probe the union of
        # contributing rows only when every outer aggregate has a filter.
        if all(isinstance(a.parent, exp.Filter) for a in aggregates):
            filters = [a.parent.expression.this for a in aggregates]
            tree = tree.where(exp.or_(*filters))
        for k in ("order", "offset", "distinct"):
            tree.set(k, None)
        tree.set("expressions", [exp.Literal.number(1)])
        return not sb.rows(tree.limit(1).sql(dialect="sqlite"))
    except Exception:  # A failed diagnostic cannot establish whether a filter matched rows.
        return None


def search_terms(sql: str, params: dict, tables: dict):
    """A simple LIKE pattern over a single known text field, including concatenated wildcards."""
    if not re.search(r"\blike\b", sql, re.I):
        return
    try:
        tree = sqlglot.parse_one(PLACEHOLDER.sub(r":\1", sql), read="sqlite")
    except Exception:
        return
    for like in tree.find_all(exp.Like):
        names = {col.name.lower() for col in like.this.find_all(exp.Column)}
        if len(names) != 1 or like.args.get("negate") or like.find_ancestor(exp.Not):
            continue
        owners = [(t, c) for t, table in tables.items() for c in table.get("columns", []) if c["name"].lower() in names]
        if len(owners) != 1:
            continue
        t, col = owners[0]
        if col.get("kind") not in ("key", "text"):
            continue
        pattern = like.expression
        if any(not isinstance(n, (exp.Paren, exp.DPipe, exp.Placeholder)) and
               not (isinstance(n, exp.Literal) and n.this == "%") for n in pattern.walk()):
            continue
        keys = list(pattern.find_all(exp.Placeholder))
        if len(keys) == 1:
            term = str(params.get(keys[0].name) or "").strip("%")
            if re.fullmatch(r"[\w .-]{1,80}", term):
                yield t, col["name"], term
