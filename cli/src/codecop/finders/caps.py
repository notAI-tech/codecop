"""row_cap: a constant row cap (LIMIT n, take: n, .limit(n), a queryset slice) where the caller may treat the rows as
complete (an export, a total, a batch job, a matching run, a filter applied after the cut). quantity_cap: a per-line or
per-request cap on a quantity that another line, request or path can add to (the same item in two lines, an update path).

A cap of one row, and a cap next to a page, offset or cursor argument (a page the caller asks for), are not places.
"""

from __future__ import annotations

import re

from . import place
from .src import MIGRATION, Src

SQL_LIMIT = re.compile(r"\bLIMIT\s+(\d+)\b(?!\s*(?:OFFSET|,))", re.I)
SRC_CAP = re.compile(r"\btake\s*:\s*(\d+|[A-Z][A-Z0-9_]{2,}|[a-z]\w*(?:Limit|Max|Cap|Size)\w*)\b|"
                     r"\.(?:limit|Limit|top|Take|take|fetchFirst|first)\(\s*(\d+|[A-Z][A-Z0-9_]{2,}|[a-z]\w*(?:Limit|Max|Cap|Size)\w*)\s*\)|"
                     r"\b(?:\w*[Ll]imit|\w*_limit|max_results|MaxResults|page_size|per_page)\s*[:=]\s*(\d+|[A-Z][A-Z0-9_]{2,}|[a-z]\w*)\b|"
                     r"(?:\.objects\.[^\n]*?\)|\.all\(\)|\.filter\([^\n]*?\)|\.order_by\([^\n]*?\))\s*\[\s*:\s*(\d+|[A-Z][A-Z0-9_]{2,})\s*\]")
PAGED = re.compile(r"(?i)\b(skip|offset|cursor|page|after|before|startafter|start_after|keyset|next_?token|page_?token)\b")
QUERY_HINT = re.compile(r"(?i)\b(find\w*|select|query|objects|filter|where|scan|list\w*|fetch\w*|get\w*|search\w*|order_?by|from)\b")
CONST = r"(?:const|final|static|var|let)?\s*{name}\s*(?::\s*\w+\s*)?=\s*(\d+)"


def _value(s: Src, tok: str) -> int | None:
    if tok.isdigit():
        return int(tok)
    m = re.search(CONST.format(name=re.escape(tok)), s.nocom)
    return int(m.group(1)) if m else None


def find(ctx) -> list[dict]:
    out, seen = [], set()
    # the inventory's statements: a literal LIMIT n
    for st in ctx.statements():
        m = SQL_LIMIT.search(st.get("sql") or "")
        if not m or int(m.group(1)) <= 1 or re.search(r"\bOFFSET\b", st["sql"], re.I):
            continue
        s = ctx.src(st["file"])
        key = (st["file"], int(st["line"]))
        if s is None or key in seen:
            continue
        seen.add(key)
        out.append(place("row_cap", s, int(st["line"]), [f"statement capped at {m.group(1)} rows: {(st.get('sql') or '')[:200]}",
                                                         f"entry points: {', '.join(o.get('name', '') for o in (st.get('origins') or [])[:3])}"]))
    # query files outside migrations (sqlc and friends)
    for rel in ctx.schema:
        if not rel.endswith(".sql") or MIGRATION.search(rel):
            continue
        text = ctx.text(rel)
        s = Src(rel, text, "sql")
        for n, ln in enumerate(s.lines, 1):
            m = SQL_LIMIT.search(ln)
            if m and int(m.group(1)) > 1 and (rel, n) not in seen and not re.search(r"\bOFFSET\b", " ".join(s.lines[n - 1:n + 2]), re.I):
                name = next((re.search(r"--\s*name:\s*(\w+)", s.lines[k]) for k in range(n - 1, max(-1, n - 40), -1)
                             if re.search(r"--\s*name:\s*(\w+)", s.lines[k])), None)
                seen.add((rel, n))
                callers = []
                if name:
                    for cs in ctx.sources():
                        for k, cm in cs.finditer(re.compile(rf"\.{name.group(1)}\(")):
                            callers.append((cs, k))
                for cs, k in callers[:8]:
                    seen.add((cs.rel, k))
                    out.append(place("row_cap", cs, k, [f"calls query {name.group(1)} ({rel}:{n}), capped at {m.group(1)} rows"]))
                if not callers:
                    out.append(place("row_cap", s, n, [f"query {name.group(1) if name else ''} capped at {m.group(1)} rows"],
                                     function=name.group(1) if name else ""))
    # code: ORM caps and LIMIT in strings
    for s in ctx.sources():
        for n, m in s.finditer(SRC_CAP):
            tok = next(g for g in m.groups() if g)
            v = _value(s, tok)
            if (v is not None and v <= 1) or (v is None and tok[0].islower()):
                continue
            ln = s.line(n)
            window = " ".join(s.lines[max(0, n - 7):n + 3])
            if (s.rel, n) in seen or PAGED.search(window) or not QUERY_HINT.search(window):
                continue
            seen.add((s.rel, n))
            out.append(place("row_cap", s, n, [f"cap {tok}" + (f" = {v}" if v is not None and not tok.isdigit() else "") + f": {ln.strip()[:160]}"]))
        for n, m in s.finditer(SQL_LIMIT):
            if int(m.group(1)) <= 1 or (s.rel, n) in seen or PAGED.search(" ".join(s.lines[max(0, n - 3):n + 2])):
                continue
            seen.add((s.rel, n))
            out.append(place("row_cap", s, n, [f"SQL capped at {m.group(1)} rows: {s.line(n).strip()[:160]}"]))
    return out


QTY = r"(?:quantity|qty|count|amount|units|seats|tickets|items?_?count|guests|persons|people)"
QCAP = [re.compile(rf"\b{QTY}\s*:\s*z\.[^\n]*?\.max\(\s*(\d+)", re.I),                            # zod
        re.compile(rf"@Max\(\s*(\d+)\s*\)[^\n]*\n(?:\s*@\w+[^\n]*\n)*\s*(?:readonly\s+)?{QTY}\b", re.I),   # class-validator
        re.compile(rf"\b{QTY}\s*:\s*(?:con(?:int|float)|Annotated)\b[^\n]*\b(?:le|lt)\s*=\s*(\d+)", re.I),     # pydantic
        re.compile(rf"\b{QTY}\s*[:=][^\n]*Field\([^\n]*\b(?:le|lt)\s*=\s*(\d+)", re.I),
        re.compile(rf"\b{QTY}\w*\s*(?:>|>=)\s*(?:max\w*|MAX\w*|limit\w*|\d+)\b", re.I),              # a hand check
        re.compile(rf"`validate:\"[^\"]*\bmax=(\d+)[^`]*`[^\n]*", re.I)]                           # Go validator on a qty field


def find_quantity(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        for k, rx in enumerate(QCAP):
            for n, m in s.finditer(rx):
                if k == 1:
                    n = n + m.group(0).count("\n")
                ln = s.line(n)
                if k == 5 and not re.search(rf"(?i)^\s*\w*{QTY}\w*\s", ln):
                    continue
                if k == 4 and not re.search(r"\b(?:if|when|unless|assert|raise|throw)\b|\?", ln):
                    continue
                out.append(place("quantity_cap", s, n, [f"cap on a quantity: {ln.strip()[:160]}"]))
    return out
