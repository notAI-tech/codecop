"""Rows the code only reduces to numbers: a distinct count or a tally (count or sum, per key or in all).

Read as text from a function's lines (resultuse.Body), for the name the rows are bound to:

  distinct   `new Set(rows.map(r => r.x)).size` (also `(rows ?? []).map((r: T) => r.x)`), `len({r.x for r in rows})`,
             `len(set(r.x for r in rows))`, `len({r["x"] for r in rows})`: the number of distinct values of x
  tally      a loop over the rows (`for (const r of rows) {...}`, `rows.forEach((r) => {...})`, `for r in rows:`) whose
             every statement adds 1 or a column of the row to a counter or to a map keyed by columns of the row
             (`m[r.k] = (m[r.k] ?? 0) + r.v`, `m[r.a][r.b]++`, `m.set(r.k, (m.get(r.k) ?? 0) + 1)`, `n++`, `t.sent += 1`,
             `if (r.c) t.c++`, `if (r.s === "x") t.x++`; Python `m[r.k] += 1`, `m[r.k] = m.get(r.k, 0) + r.v`); a map
             made ready for a key (`m[r.k] ??= {}`) is not a use. Also `rows.reduce((s, r) => s + r.v, 0)`,
             `sum(r.v for r in rows)`, `Counter(r.k for r in rows)`, `rows.filter(r => r.c).length`. Several such numbers
             over all of the rows (with `rows.length`) are one tally of several counters (resultuse._verdict).

Anything else in such a loop, any other mention of the row, a key or value that is not a plain column of the row: not a
reduction (the caller then sees the rows used). A tally is a list of entries {to, keys, agg: count|sum, value, when}:
`when` is {col, eq} (eq None: the column is truthy) for a counter under an `if`.
"""

from __future__ import annotations

import re

COL = r"(?:\.\s*([A-Za-z_$][\w$]*)|\[\s*[\"']([\w$]+)[\"']\s*\])"
OR_EMPTY = r"(?:\s*(?:\?\?|\|\|)\s*\[\s*\])?"
TYPE = r"(?:\s*:\s*[\w$<>\[\]|. ]+)?"


def _col(var: str, text: str) -> str | None:
    """The column `text` reads from the row `var` (`r.x`, `r["x"]`, `Number(r.x)`), None when it is anything else."""
    text = text.strip().rstrip(";").strip()
    m = re.fullmatch(rf"(?:Number|parseFloat|parseInt|float|int)\s*\((.*)\)", text, re.S)
    if m:
        text = m.group(1).strip()
    m = re.fullmatch(rf"{re.escape(var)}\s*{COL}", text)
    return (m.group(1) or m.group(2)) if m else None


def _name_expr(name: str) -> str:
    """The rows as written in a reduction: `rows`, `rows ?? []`, `(rows ?? [])`, `(rows || [])`."""
    return rf"(?:\(\s*{re.escape(name)}{OR_EMPTY}\s*\)|{re.escape(name)}(?![\w$]){OR_EMPTY})"


def distinct_at(line: str, name: str) -> list[str] | None:
    """The column of a distinct count of the rows on this line, None when there is none."""
    v = r"([A-Za-z_$][\w$]*)"
    m = re.search(rf"new\s+Set\s*(?:<[^>]*>)?\s*\(\s*{_name_expr(name)}\s*\.\s*map\s*\(\s*\(?\s*{v}{TYPE}\s*\)?\s*=>\s*(.+?)\)\s*\)\s*\.\s*size\b", line)
    if m:
        col = _col(m.group(1), m.group(2))
        return [col] if col else None
    m = re.search(rf"\blen\s*\(\s*(?:set\s*\(\s*|\{{\s*)(.+?)\s+for\s+{v}\s+in\s+{re.escape(name)}\s*(?:\)|\}})\s*\)", line)
    if m:
        col = _col(m.group(2), m.group(1))
        return [col] if col else None
    return None


def inline_tally(line: str, name: str) -> list[dict] | None:
    """`rows.reduce((s, r) => s + r.v, 0)`, `sum(r.v for r in rows)`, `Counter(r.k for r in rows)` on this line."""
    v = r"([A-Za-z_$][\w$]*)"
    m = re.search(rf"{_name_expr(name)}\s*\.\s*reduce\s*\(\s*\(\s*{v}{TYPE}\s*,\s*{v}{TYPE}\s*\)\s*=>\s*\1\s*\+\s*(.+?)\s*,\s*0\s*\)", line)
    if m:
        col = _col(m.group(2), m.group(3))
        return [{"to": "", "keys": [], "agg": "sum", "value": col, "when": None}] if col else None
    m = re.search(rf"\bsum\s*\(\s*(.+?)\s+for\s+{v}\s+in\s+{re.escape(name)}\s*\)", line)
    if m:
        col = _col(m.group(2), m.group(1))
        return [{"to": "", "keys": [], "agg": "sum", "value": col, "when": None}] if col else None
    m = re.search(rf"\bCounter\s*\(\s*(.+?)\s+for\s+{v}\s+in\s+{re.escape(name)}\s*\)", line)
    if m:
        col = _col(m.group(2), m.group(1))
        return [{"to": "", "keys": [col], "agg": "count", "value": None, "when": None}] if col else None
    return None


def filter_count(text: str, name: str) -> list[dict] | None:
    """`rows.filter(r => r.c).length`, `rows.filter((r: T) => r.s === "x").length` at the start of `text`: a counter of
    the rows that pass a test of one column."""
    m = re.match(rf"{re.escape(name)}\s*\.\s*filter\s*\(", text)
    if not m:
        return None
    from .resultuse import _close
    close = _close(text, m.end() - 1)
    if close < 0 or not re.match(r"\s*\.\s*length\b", text[close + 1:]):
        return None
    f = re.fullmatch(rf"\s*\(?\s*([A-Za-z_$][\w$]*){TYPE}\s*\)?\s*=>\s*(.+?)\s*", text[m.end():close], re.S)
    when = _when(f.group(1), f.group(2)) if f else None
    return [{"to": "", "keys": [], "agg": "count", "value": None, "when": {**when, "js": True}}] if when else None


def _target(var: str, lhs: str) -> tuple[str, list[str]] | None:
    """`m[r.a][r.b]` -> ("m", ["a", "b"]); `t.sent` -> ("t.sent", []). None when a key is not a column of the row or the
    target itself mentions the row."""
    lhs = lhs.strip()
    m = re.match(r"^([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*)", lhs)
    if not m:
        return None
    base, rest, keys = m.group(1), lhs[m.end():].strip(), []
    while rest:
        if not rest.startswith("["):
            return None
        depth, i = 0, 0
        for i, c in enumerate(rest):
            depth += c == "["
            depth -= c == "]"
            if depth == 0:
                break
        col = _col(var, rest[1:i])
        if not col:
            return None
        keys.append(col)
        rest = rest[i + 1:].strip()
    if re.search(rf"(?<![\w$.]){re.escape(var)}\b", base):
        return None
    return re.sub(r"\s+", "", base), keys


def _increment(var: str, text: str) -> tuple[str, str | None] | None:
    text = text.strip()
    if text == "1":
        return "count", None
    col = _col(var, text)
    return ("sum", col) if col else None


def _when(var: str, cond: str) -> dict | None:
    cond = cond.strip()
    col = _col(var, cond)
    if col:
        return {"col": col, "eq": None}
    m = re.fullmatch(rf"(.+?)\s*(?:===|==)\s*(\"[^\"]*\"|'[^']*'|-?\d+)", cond)
    if m and _col(var, m.group(1)):
        lit = m.group(2)
        return {"col": _col(var, m.group(1)), "eq": lit[1:-1] if lit[:1] in "\"'" else int(lit)}
    return None


def _entry(var: str, stmt: str, lang: str) -> dict | str | None:
    """One statement of a tally loop: an entry, "init" (a map made ready for a key), None when it is anything else."""
    s = stmt.strip().rstrip(";").strip()
    if not s:
        return "init"
    when = None
    m = re.match(r"^if\s*\((.+)\)\s*(.+)$", s) if lang != "python" else re.match(r"^if\s+(.+?)\s*:\s*(.+)$", s)
    if m:
        when = _when(var, m.group(1))
        if when is None:
            return None
        when["js"] = lang != "python"
        s = m.group(2).strip().rstrip(";").strip()
        if s.startswith("{") and s.endswith("}"):
            s = s[1:-1].strip().rstrip(";").strip()
    # a map made ready for a key: `m[r.k] ??= {}`, `m[r.k] = m[r.k] || {}`, `m.setdefault(r.k, {})`
    m = re.fullmatch(r"(.+?)\s*(?:\?\?=|\|\|=)\s*(?:\{\s*\}|new\s+Map\s*\(\s*\))", s) or \
        re.fullmatch(r"(.+?)\s*=\s*(.+?)\s*(?:\?\?|\|\|)\s*\{\s*\}", s)
    if m and when is None:
        t = _target(var, m.group(1))
        return "init" if t and t[1] else None
    inc = None
    m = re.fullmatch(r"(.+?)\s*\+\+", s) or re.fullmatch(r"\+\+\s*(.+)", s)
    if m:
        lhs, inc = m.group(1), ("count", None)
    else:
        m = re.fullmatch(r"(.+?)\s*\+=\s*(.+)", s)
        if m:
            lhs, inc = m.group(1), _increment(var, m.group(2))
        else:
            m = re.fullmatch(r"(.+?)\s*=\s*\(?\s*(.+?)\s*(?:\?\?|\|\|)\s*0\s*\)?\s*\+\s*(.+)", s) or \
                re.fullmatch(r"(.+?)\s*=\s*(.+?)\.get\s*\(\s*(.+?)\s*,\s*0\s*\)\s*\+\s*(.+)", s)
            if m and len(m.groups()) == 3 and re.sub(r"\s+", "", m.group(1)) == re.sub(r"\s+", "", m.group(2)):
                lhs, inc = m.group(1), _increment(var, m.group(3))
            elif m and len(m.groups()) == 4:
                t = _target(var, m.group(1))
                if t is None or len(t[1]) != 1 or re.sub(r"\s+", "", m.group(2)) != t[0] or _col(var, m.group(3)) != t[1][0]:
                    return None
                lhs, inc = m.group(1), _increment(var, m.group(4))
            else:
                m = re.fullmatch(r"([\w$.]+)\s*\.\s*set\s*\(\s*(.+?)\s*,\s*\(?\s*\1\s*\.\s*get\s*\(\s*(.+?)\s*\)\s*(?:\?\?|\|\|)\s*0\s*\)?\s*\+\s*(.+)\)", s)
                if not m or re.sub(r"\s+", "", m.group(2)) != re.sub(r"\s+", "", m.group(3)) or not _col(var, m.group(2)):
                    return None
                lhs, inc = f"{m.group(1)}[{m.group(2)}]", _increment(var, m.group(4))
    if inc is None:
        return None
    t = _target(var, lhs)
    if t is None:
        return None
    return {"to": t[0], "keys": t[1], "agg": inc[0], "value": inc[1], "when": when}


def _statements(text: str) -> list[str]:
    """Statements of a block's text: split at `;` and line ends at the top level (an `if (...) x` stays one)."""
    out, depth, cur = [], 0, ""
    for c in text:
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if depth == 0 and c in ";\n":
            out.append(cur)
            cur = ""
            continue
        cur += c
    out.append(cur)
    return [s for s in (x.strip() for x in out) if s]


def loop_tally(body, ln: int, name: str) -> tuple[list[dict] | None, int] | None:
    """A loop over the rows starting on line `ln`: (its tally or None when the loop does anything else, the loop's last
    line). None when the line opens no loop over `name`."""
    line = body.code.get(ln, "")
    v = r"([A-Za-z_$][\w$]*)"
    if body.lang == "python":
        m = re.match(rf"^(\s*)for\s+{v}\s+in\s+{re.escape(name)}\s*:\s*$", line)
        if not m:
            return None
        ind, var, last, stmts = len(m.group(1)), m.group(2), ln, []
        for i in range(ln + 1, body.last + 1):
            t = body.code.get(i, "")
            if not t.strip():
                continue
            if len(t) - len(t.lstrip()) <= ind:
                break
            last = i
            stmts.append(body.lines.get(i, "").strip())
        return _tally(var, stmts, "python"), last
    m = re.match(rf"^\s*for\s*\(\s*(?:const|let|var)\s+{v}{TYPE}\s+of\s+{_name_expr(name)}\s*\)\s*\{{?", line) or \
        re.match(rf"^\s*{_name_expr(name)}\s*\.\s*forEach\s*\(\s*\(?\s*{v}{TYPE}\s*\)?\s*=>\s*\{{", line)
    if not m:
        return None
    var = m.group(1)
    text = body.text(ln, body.last)
    # the same lines with the strings' text kept (string literals are blanked in `code`; offsets are the same)
    raw = "\n".join(body.lines.get(i, "") for i in range(ln, body.last + 1))
    open_at = text.find("{", m.end() - 1 if m.group(0).endswith("{") else m.end())
    if open_at < 0 or text[m.end():open_at].strip():
        return [], ln     # a loop without a block: one statement on the same line is not read here
    depth, close = 0, -1
    for i in range(open_at, len(text)):
        depth += text[i] == "{"
        depth -= text[i] == "}"
        if depth == 0:
            close = i
            break
    if close < 0:
        return None, body.last
    last = ln + text[:close].count("\n")
    return _tally(var, _statements(raw[open_at + 1:close]), "ts"), last


def _tally(var: str, stmts: list[str], lang: str) -> list[dict] | None:
    out = []
    for s in stmts:
        e = _entry(var, s, lang)
        if e is None:
            return None
        if e != "init":
            out.append(e)
    return out or None


def _split_top(text: str) -> list[tuple[int, int]]:
    """(start, end) of the comma-separated parts of `text` at the top level."""
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append((start, i))
            start = i + 1
    if text[start:].strip():
        parts.append((start, len(text)))
    return parts


PROMISE_ALL = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+\[(?P<pat>.*?)\]\s*(?::[^=]+)?=\s*await\s+Promise\.all\s*\(\s*\[", re.S)


def promise_all(body, st: int, ln: int, col: int) -> tuple[str, str] | None:
    """For `const [a, { data: b }] = await Promise.all([x, y])` starting on line `st`: (the pattern the element holding
    line `ln`, column `col` is bound to ('' when none), that element's text). None when `st` starts no such statement."""
    end = body.tail(st)
    text = body.text(st, end)
    m = PROMISE_ALL.match(text)
    if not m:
        return None
    from .resultuse import _close
    open_at = m.end() - 1
    close = _close(text, open_at)
    off = sum(len(body.code.get(i, "")) + 1 for i in range(st, ln)) + col
    if close < 0 or not open_at < off < close:
        return None
    inner = text[open_at + 1:close]
    elems = _split_top(inner)
    at = off - open_at - 1
    idx = next((i for i, (a, b) in enumerate(elems) if a <= at <= b), None)
    if idx is None:
        return None
    pats = _split_top(m.group("pat"))
    pat = m.group("pat")[pats[idx][0]:pats[idx][1]].strip() if idx < len(pats) else ""
    return pat, inner[elems[idx][0]:elems[idx][1]].strip()
