"""Representative runtime IN lists. Keep joined SQL literals distinct from driver binds."""
from __future__ import annotations

import re

from . import typedparams

_NUMBER = re.compile(r"^(?:u?int\d*|integer|bigint|smallint|serial\w*|numeric|decimal\d*|real|double|float\d*|bigserial|smallserial)\b", re.I)
_JOINED = re.compile(rf"(?P<col>{typedparams.QUALIFIED})\s+IN\s*\(\s*«joined-in-values»\s*\)", re.I)


def joined_values(site: dict, tables: list[str], types: dict) -> tuple[dict, list[str]]:
    """Only substitute unquoted, comma-joined str() values against a known numeric column."""
    built = site.get("built") or {}
    if built.get("basis") != "python_stringified_values":
        return site, []
    n = built.get("representative_value_count")
    sql = site.get("sql") or ""
    match = _JOINED.search(sql)
    if not match or sql.count("«joined-in-values»") != 1 or not isinstance(n, int) or not 1 <= n <= 1000:
        return site, []
    if not any(a <= match.start() and match.end() <= b for a, b in typedparams._spans_outside_quotes(sql)):
        return site, []
    target = typedparams._column_type(match["col"], typedparams.tables_of(sql), {t: types.get(t, {}) for t in tables})
    if not target or not _NUMBER.match(target[2]):
        return site, []
    values = ", ".join(str(i) for i in range(1, n + 1))
    return {**site, "sql": sql.replace("«joined-in-values»", values)}, [
        f"runtime IN list represented by {n} synthetic integer literals for {target[0]}.{target[1]}"]


_BIND = r"\{\w+\s*:[^{}]+\}"
_LIST = re.compile(rf"\bIN\s*\(\s*({_BIND}(?:\s*,\s*{_BIND})+)\s*\)", re.I)


def scalar_groups(text: str, token: re.Pattern) -> list[list[str]]:
    """Each list has its own positions. Repeated named binds keep one value."""
    if not _LIST.search(text):
        return []
    return [list(dict.fromkeys(token.findall(m[1]))) for start, end in typedparams._spans_outside_quotes(text)
            for m in _LIST.finditer(text, start, end)]


def bind_positions(bound: typedparams.Bound, token: re.Pattern) -> dict[str, int]:
    """Carry column evidence through long IN lists past the binder's local context window."""
    positions = {}
    for group in scalar_groups(bound.sql, token):
        first = group[0]
        if bound.ops.get(first) != "in" or first not in bound.columns:
            continue
        for i, name in enumerate(group, 1):
            positions.setdefault(name, i)
            if bound.ops.get(name) == "stand_in":
                bound.ops[name] = "in"
                bound.columns[name] = bound.columns[first]
                bound.types[name] = bound.types[first]
    return positions


def extra_values(cand: dict, token: re.Pattern):
    """Both array binds and single-value placeholders need fixtures beyond the first value."""
    params = cand.get("baseline_params") or {}
    for group in scalar_groups(cand.get("baseline_sql") or "", token):
        first = params.get(group[0], {})
        if first.get("op") == "in" and first.get("column"):
            more = [params[name]["value"] for name in group[1:] if name in params and
                    params[name].get("op") == "in" and params[name]["value"] != first["value"]]
            yield first, list(dict.fromkeys(more))
    for param in params.values():
        if param.get("op") == "in" and len(param.get("values") or []) > 1:
            yield param, param["values"][1:]
