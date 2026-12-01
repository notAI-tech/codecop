"""How much a query reads against what it returns: two ratios that say which kind of waste a heavy read is.

  rows_read_per_row_returned   rows read / rows returned. High: the query looks at many rows to keep few
                               (a filter the key cannot use, a scan behind a LIMIT).
  bytes_read_per_row_read      bytes read / rows read. High: each row is expensive (wide or heavy columns).

Bytes read alone hides which of the two it is. Both are per run, from totals over the runs.

Reading many rows to return few is the whole point of an aggregate (GROUP BY, count()). `classify` marks
those from the SQL shape alone, so the first ratio is not read as waste there. The ratios rank and explain;
nothing here changes a severity.
"""

from __future__ import annotations

import re

STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'")
COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
AGGREGATE = re.compile(
    r"\b(?:count|sum|avg|min|max|any|anyLast|uniq\w*|argMax|argMin|groupArray\w*|groupUniqArray\w*|quantiles?\w*|median\w*|"
    r"topK\w*|stddev\w*|var(?:Pop|Samp)\w*|corr|covar\w*|sumMap|minMap|maxMap|array_agg|string_agg|json_agg|jsonb_agg|bool_and|bool_or|every|"
    r"count_big|percentile_\w+)(?:If|State|Merge|OrNull|OrDefault|Distinct|Array)*\s*\(\)", re.I)
COUNT_ONLY = re.compile(r"^\s*count(?:If)?\s*\(\)(?:\s*(?:as\s+)?[\w`\"]+)?\s*$", re.I)


def flatten(sql: str) -> str:
    """The statement at depth 0: every parenthesised group, subqueries and CTE bodies included, reduced to `()`."""
    s = STRING.sub("?", COMMENT.sub(" ", sql or ""))
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\([^()]*\)", "\u0001", s)
    return s.replace("\u0001", "()")


def classify(sql: str) -> dict:
    """Is the statement an aggregate by its shape? {"aggregate": bool, "aggregate_kind": "" | count | aggregate | group_by}.

    Looks at the outermost SELECT only (after any WITH list): a subquery that aggregates does not make the statement
    one. A window function (`... OVER ()`) is not an aggregate: it returns a row per row."""
    flat = flatten(sql)
    m = re.search(r"\bselect\b(.*)", flat, re.I | re.S)
    if not m:
        return {"aggregate": False, "aggregate_kind": ""}
    body = m.group(1)
    select_list = re.split(r"\bfrom\b", body, maxsplit=1, flags=re.I)[0]
    select_list = re.sub(r"^\s*distinct\b", "", select_list, flags=re.I)
    calls = [c for c in AGGREGATE.finditer(select_list) if not re.match(r"\s*over\b", select_list[c.end():], re.I)]
    if re.search(r"\bgroup\s+by\b", body, re.I):
        return {"aggregate": True, "aggregate_kind": "group_by"}
    if calls:
        return {"aggregate": True, "aggregate_kind": "count" if COUNT_ONLY.match(select_list) else "aggregate"}
    return {"aggregate": False, "aggregate_kind": ""}


def ratios(read_rows, read_bytes, result_rows, executions: int = 1, result_bytes=None) -> dict:
    """Per-run volumes and the two ratios. A ratio is None when its denominator is zero or unknown."""
    n = max(int(executions or 0), 1)
    read_rows, read_bytes = int(read_rows or 0), int(read_bytes or 0)
    known_result = result_rows is not None
    result_rows = int(result_rows or 0)
    out = {
        "rows_read_per_run": round(read_rows / n, 1), "bytes_read_per_run": round(read_bytes / n, 1),
        "rows_returned_per_run": round(result_rows / n, 1) if known_result else None,
        "rows_read_per_row_returned": round(read_rows / result_rows, 2) if result_rows else None,
        "bytes_read_per_row_read": round(read_bytes / read_rows, 1) if read_rows else None,
    }
    if result_bytes is not None:
        result_bytes = int(result_bytes or 0)
        out["bytes_returned_per_run"] = round(result_bytes / n, 1)
        out["bytes_read_per_byte_returned"] = round(read_bytes / result_bytes, 2) if result_bytes else None
    return out


RATIO_KEYS = ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "rows_read_per_row_returned", "bytes_read_per_row_read",
              "bytes_returned_per_run", "bytes_read_per_byte_returned", "aggregate", "aggregate_kind")
