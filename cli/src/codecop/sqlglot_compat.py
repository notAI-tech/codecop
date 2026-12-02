"""ClickHouse syntax the sqlglot parser misreads, made readable for analysis only (the statement that runs is never changed).

  parametric aggregates   sqlglot knows a fixed list of ClickHouse aggregate functions; one missing from it
                          (`groupArraySorted(10)(x)`, `groupArraySortedIf(20)(t, cond)`) is read as `name(10) AS (x)`,
                          and fails once its argument is not a bare name. The missing names are added to the list
                          sqlglot resolves combinators from (`register`), when that list exists in the installed version.
  LIMIT n BY .. LIMIT m   ClickHouse's per-group limit followed by the statement's own limit: sqlglot stops at the
                          second LIMIT ("Found multiple 'LIMIT' clauses"). `parsable` drops the LIMIT BY clause from the
                          text the parser reads; the tables, columns and filters the analysis looks at are all still there.
"""

from __future__ import annotations

import re

# ClickHouse aggregate functions that take parameters, missing from some sqlglot versions' list
MISSING_AGGREGATES = ("groupArraySorted", "groupArrayIntersect", "approx_top_k", "approx_top_sum", "flameGraph", "argAndMin",
                      "argAndMax", "estimateCompressionRatio", "sumMapFiltered", "sumMapFilteredWithOverflow",
                      "groupArrayLast", "quantileGK", "quantilesGK", "largestTriangleThreeBuckets")
_done = False


def register() -> None:
    """Add the missing aggregate names (and their combinator forms) to sqlglot's ClickHouse parser. Idempotent; a
    sqlglot without these module tables is left as it is."""
    global _done
    if _done:
        return
    _done = True
    try:
        from sqlglot.parsers import clickhouse as ch
    except Exception:       # noqa: BLE001 - another sqlglot layout: nothing to add
        try:
            from sqlglot.dialects import clickhouse as ch
        except Exception:   # noqa: BLE001
            return
    funcs = getattr(ch, "_AGG_FUNCTIONS", None)
    mapping = getattr(ch, "_AGG_FUNC_MAPPING", None)
    suffixes = getattr(ch, "_AGG_FUNCTIONS_SUFFIXES", None)
    if not isinstance(funcs, set) or not isinstance(mapping, dict) or suffixes is None:
        return
    for f in MISSING_AGGREGATES:
        if f in funcs:
            continue
        funcs.add(f)
        mapping[f] = (f, None)
        for sfx in suffixes:
            mapping.setdefault(f"{f}{sfx}", (f, sfx))


_WORD = re.compile(r"'(?:[^'\\]|\\.|'')*'|--[^\n]*|/\*.*?\*/|[()]|\bLIMIT\b|\bSELECT\b", re.I | re.S)
_V = r"[\w?{}:$.]+"
LIMIT_BY = re.compile(rf"LIMIT\s+{_V}(?:\s*,\s*{_V}|\s+OFFSET\s+{_V})?\s+BY\b", re.I)


def parsable(sql: str) -> str:
    """The ClickHouse statement as sqlglot reads it: a `LIMIT n BY ...` clause followed by another LIMIT at the same
    depth is left out. Unchanged when there is none."""
    if not re.search(r"\bLIMIT\b[^;]*?\bBY\b[^;]*?\bLIMIT\b", sql or "", re.I | re.S):
        return sql
    depth = 0
    open_limit: dict[int, tuple[int, bool]] = {}      # depth -> (start of its last LIMIT, a LIMIT n BY)
    cuts: list[tuple[int, int]] = []
    for m in _WORD.finditer(sql):
        w = m.group(0)
        if w[0] in "'-/":
            continue
        if w == "(":
            depth += 1
        elif w == ")":
            open_limit.pop(depth, None)
            depth = max(depth - 1, 0)
        elif w.upper() == "SELECT":
            open_limit.pop(depth, None)         # another SELECT of a UNION: its LIMIT is its own
        else:   # LIMIT
            prev = open_limit.get(depth)
            if prev and prev[1]:
                cuts.append((prev[0], m.start()))
            open_limit[depth] = (m.start(), bool(LIMIT_BY.match(sql, m.start())))
    for a, b in reversed(cuts):
        sql = sql[:a] + sql[b:]
    return sql


register()
