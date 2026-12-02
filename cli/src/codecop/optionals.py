"""Optional filters an ORM translation left as «optional: ...»: written as SQL, and which of them the measured statement keeps.

A filter the code adds under a condition (`if q: stmt = stmt.where(...)`, a ternary `where`) is one of the forms the
statement runs in. The form measured is the one that costs the most to run: a substring match (`LIKE '%' || q || '%'`,
`ILIKE`, a regular expression) reads every row the rest of the statement leaves, so when one is there it is measured,
and the optional filters that only narrow (an equality, a range) are left out. Without one, every optional filter is
measured in (the form with all of them written). An optional filter that is not written as SQL (an ORM call CodeCop does
not translate) is left out: the statement without it is one of its real forms. What was kept and left out is said on
the site (`optional_filters`), never dropped silently.
"""

from __future__ import annotations

import re

# where a value of the code stands: the right side of a comparison, a pattern, a concatenation or an array operator
_OPERATOR = re.compile(r"(?:<>|!=|>=|<=|=|>|<|\|\||&&|<@|@>|\bNOT\s+I?LIKE\b|\bI?LIKE\b)\s*", re.I)
_WRAP = re.compile(r"(?:LOWER|UPPER|TRIM)\s*\(\s*", re.I)
_IDENT = re.compile(r"[A-Za-z_][\w.]*")
_SQL_WORDS = {"NULL", "TRUE", "FALSE", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME", "LOCALTIMESTAMP", "ANY", "ALL",
              "NOW", "LOWER", "UPPER", "COALESCE", "CAST", "TRIM", "CONCAT", "SELECT", "EXISTS", "ARRAY"}
_STRING_PREFIX = {"f", "r", "b", "rb", "br", "fr", "rf", "u"}
SUBSTRING_MATCH = re.compile(r"\bI?LIKE\b|\bSIMILAR\s+TO\b|~\*?|\bREGEXP\b|\bMATCH\b", re.I)
_NARROWS = re.compile(r"<>|!=|>=|<=|=|>|<|&&|<@|@>|\bIN\b|\bIS\b|\bBETWEEN\b", re.I)
_NOT_SQL = re.compile(r"[A-Za-z_]\w*\.[A-Za-z_]\w*\.\w+\s*\(|\[|\b[frbu]'|\.c\.|\bself\.|\bawait\b|=>|\?\?|!==|===")
_ARRAY_OP = re.compile(r"&&|<@|@>")
LEFT_OUT = "__codecop_left_out__"


def _group_end(text: str, i: int) -> int:
    """The index after the bracket group starting at text[i] ('(' or '['), quotes respected; -1 when it does not close."""
    pairs = {"(": ")", "[": "]"}
    stack, q = [], ""
    j = i
    while j < len(text):
        c = text[j]
        if q:
            if c == q:
                q = ""
        elif c in "'\"":
            q = c
        elif c in pairs:
            stack.append(pairs[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return j + 1
        j += 1
    return -1


def _string_end(text: str, i: int) -> int:
    q = text[i]
    j = text.find(q, i + 1)
    return j + 1 if j > 0 else -1


def code_values(text: str, tables: list[str], value) -> str:
    """`text` with each value of the code (a name, `f(x)`, `d['k']`, `obj.attr`, an f-string) on the value side of an
    operator written as a parameter from `value()`. A column of one of `tables` (`t.col`) and SQL's own words stay."""
    names = {t.lower() for t in tables}
    out, last, pos = [], 0, 0
    while True:
        m = _OPERATOR.search(text, pos)
        if not m:
            break
        i = m.end()
        w = _WRAP.match(text, i)
        if w:
            i = w.end()
        idm = _IDENT.match(text, i)
        pos = m.end()
        if not idm or (i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_$")):
            continue
        ident, end = idm.group(0), idm.end()
        trailer = False
        while end < len(text):
            if text[end] in "([":
                e = _group_end(text, end)
                if e < 0:
                    break
                end, trailer = e, True
            elif text[end] in "'\"" and ident.lower() in _STRING_PREFIX and not trailer:
                e = _string_end(text, end)
                if e < 0:
                    break
                end, trailer = e, True
            else:
                break
        head = ident.split(".")[0].lower()
        if ident.upper() in _SQL_WORDS and (not trailer or text[idm.end():idm.end() + 1] == "("):
            continue
        if not trailer and "." in ident and head in names:
            continue
        if not trailer and re.fullmatch(r"\$\d+", ident):
            continue
        out.append(text[last:i] + value())
        last = pos = end
    out.append(text[last:])
    return "".join(out)


def is_sql(text: str) -> bool:
    """No ORM call, subscript, f-string or other source text of the code is left in it."""
    return not _NOT_SQL.search(text)


def choose(items: list[tuple[str, str | None]]) -> tuple[set[int], list[dict]]:
    """Which optional filters the measured statement keeps: (indexes kept, [{filter, why}] left out).
    `items`: (source text, SQL or None when it could not be written as SQL)."""
    expensive = [i for i, (_s, got) in enumerate(items) if got and SUBSTRING_MATCH.search(got)]
    kept, left = set(), []
    for i, (source, got) in enumerate(items):
        if got is None:
            left.append({"filter": source, "why": "not_written_as_sql"})
        elif _ARRAY_OP.search(got):
            # the baseline pass types a parameter by the column it is compared with, never an array operand
            left.append({"filter": got, "why": "array_operand_not_typed"})
        elif expensive and i not in expensive and _NARROWS.search(got):
            left.append({"filter": got, "why": "narrows_the_substring_match_measured"})
        else:
            kept.add(i)
    return kept, left


def drop_left_out(sql: str) -> str:
    """The statement with each left-out optional part (LEFT_OUT) taken out with its AND, and a WHERE / HAVING / ORDER BY
    left with nothing taken out too."""
    t = LEFT_OUT
    for _ in range(sql.count(t)):
        sql = re.sub(rf"\s+AND\s+{t}", "", sql, count=1, flags=re.I) if re.search(rf"\s+AND\s+{t}", sql, re.I) else \
            re.sub(rf"{t}\s+AND\s+", "", sql, count=1, flags=re.I)
    sql = re.sub(rf"\s*\b(?:WHERE|HAVING|ORDER\s+BY)\s+{t}(?=\s|\)|$)", "", sql, flags=re.I)
    return sql.replace(t, "TRUE")
