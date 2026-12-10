"""Node / TypeScript reads whose rows their function returns, followed to the request that responds with them. Text; nothing
is run.

A helper (`listOrders()`) returns every row and an HTTP handler one or two calls up hands them out in one response.
The site's own use is `returned`, so the rules pass would set it aside as the caller's. Here (`expand`, at the rules pass)
the query inventory's `result_use.callers` (the calls that hand the rows on unchanged, at most `result_use_hops` up) are
read where the rows arrive. When the caller is an HTTP entry the trace found for the read (same hops; same file, or the
entry's method is the caller's name) and the rows, or a branch or a `.map(..)` / `.sort(..)` of them, go into a response
(`Response.json(..)`, `res.json(..)`, `.send(..)`: braces.py's export), the site becomes that call: use `export`, the entry
at hops 0, `stmt_file` / `stmt_line` naming the statement. One site per statement, whatever the number of routes.

Not a site: a caller that only slices, filters, counts or takes the first row before responding (`rows.slice(0, 20)`,
`rows.filter(..)`), a call that hands in a limit, a page or a cursor, a caller that is not a traced HTTP entry.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from .. import site_id
from . import braces as B, node

CALL = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(")
NOT_HELPER = {"if", "for", "while", "switch", "return", "await", "catch", "function", "typeof", "new", "json", "Response", "NextResponse",
              "String", "Number", "Boolean", "Date", "parseInt", "parseFloat", "JSON", "Array", "Object", "Promise", "send", "apiError",
              "map", "filter"}
PAGED = re.compile(r"(?i)\b(?:limit|take|page|pageSize|perPage|cursor|offset|skip|first|last)\b\s*[:,)=]")
WHOLE_BEFORE = re.compile(r"(?:[=?:]|\?\?|\|\|)\s*(?:await\s+)?$")
# what may follow the rows and still be every row: a map or a sort (skipped whole), then the end of the expression
WHOLE_CALL = re.compile(r"\s*(?:\?\.|\.)\s*(?:map|sort|toSorted|reverse|toReversed|concat)\s*\(")
WHOLE_END = re.compile(r"\s*(?:[;:\n)}]|$)")
ASSIGN = re.compile(r"(?:\b(?:const|let|var)\s+|(?<![\w$.]))([\w$]+)\s*(?::\s*[^=;]+?)?\s*=(?![=>])")


def _helper_call(f: B.File, line: int, name: str) -> re.Match | None:
    """The call of the function that returned the rows on `line` (its name when known, else the first call that is not a
    response or a keyword)."""
    lo = f.lines[line - 1] if 0 < line <= len(f.lines) else -1
    if lo < 0:
        return None
    hi = f.lines[line] if line < len(f.lines) else len(f.code)
    for m in CALL.finditer(f.code, lo, hi):
        if (name and m.group(1) == name) or (not name and m.group(1) not in NOT_HELPER):
            return m
    return None


def _assigned_to(f: B.File, a: int, b: int, lo: int) -> str:
    """The name an assignment gives the rows at [a, b) when they are its whole value or one branch of it (`x = rows`,
    `x = cond ? rows : rows.filter(..)`, `x = rows.map(..)`), else ''."""
    code = f.code
    if not WHOLE_BEFORE.search(code[max(lo, a - 80):a]):
        return ""
    e = b
    while True:
        m = WHOLE_CALL.match(code, e)
        if not m:
            break
        e = f.pairs.get(m.end() - 1, m.end() - 1) + 1
    if not WHOLE_END.match(code, e):
        return ""
    # the statement around the mention, and the last assignment in it whose right-hand side is not inside a call
    start = max(code.rfind(";", lo, a), code.rfind("{", lo, a), code.rfind("}", lo, a)) + 1
    head = code[start:a]
    for am in reversed(list(ASSIGN.finditer(head))):
        rhs = head[am.end():]
        if rhs.count("(") == rhs.count(")") and rhs.count("[") == rhs.count("]"):
            return am.group(1)
    return ""


def responds(f: B.File, var: str, pos: int, hi: int, lo: int, depth: int = 0) -> bool:
    """Whether the rows in `var` (from pos on, in the function ending at hi) reach a response whole."""
    for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}(?![\w$])", f.code[pos:hi]):
        a, b = pos + m.start(), pos + m.end()
        if re.match(r"\s*:(?!:)", f.code[b:b + 4]) and re.search(r"[{,]\s*$", f.code[max(0, a - 80):a]):
            continue                # an object's key of the same name, not the rows
        if re.match(r"\s*(?::=|=(?![=>]))", f.code[b:b + 6]):
            return False            # assigned again: no longer the rows
        use = B.use_at(f, a, b)
        if use == "export":
            return True
        if use == "value" and depth < 3:
            to = _assigned_to(f, a, b, lo)
            if to and to != var and responds(f, to, b, hi, lo, depth + 1):
                return True
    return False


def _caller_use(f: B.File, m: re.Match) -> tuple[bool, str]:
    """(the rows of the call at m reach a response whole, the variable they are bound to)."""
    end = B.call_end(f, m)
    if PAGED.search(f.code[m.end():end]) or node.LANG.bounded.search(f.code[end:B.chain_end(f, end)]):
        return False, ""
    fn = f.function(m.start())
    if not fn:
        return False, ""
    lo, hi = fn[2] + 1, fn[3]
    s = B.site(f, {"pos": m.start(), "end": end, "shape": "helper"})
    if not s:
        return False, ""
    var = s.get("var") or ""
    if not var:
        return s.get("use") == "export", ""
    return responds(f, var, end, hi, lo), var


def _entries(origins, caller: dict) -> list[dict]:
    """The traced HTTP entries that the caller is: same hops, and the same file or a route whose method is its name."""
    out = []
    for o in origins or []:
        if not isinstance(o, dict) or o.get("kind") != "http" or int(o.get("hops") or 0) != int(caller.get("hop") or 0):
            continue
        if o.get("file") == caller.get("file") or str(o.get("name") or "").split(" ")[0] == str(caller.get("function") or ""):
            out.append({**o, "hops": 0})
    return out


def _executed(f: B.File | None, s: dict) -> bool:
    """The site's function returns rows, not a query builder its callers may still narrow (`function base() { return
    db.select().from(t) }` then `base().where(..).limit(n)`): the function is async, or the read is awaited."""
    if f is None:
        return False
    ln = int(s.get("line") or 0)
    if not 0 < ln <= len(f.lines):
        return False
    pos = f.lines[ln - 1]
    fn = f.function(pos + len(f.src[pos:].split("\n", 1)[0]) // 2)
    if fn and re.search(r"\basync\b", f.code[max(0, fn[1] - 20):fn[2]]):
        return True
    return bool(re.search(r"\bawait\b", f.code[max(0, (fn[2] if fn else pos)):pos + len(f.src[pos:].split("\n", 1)[0])]))


def expand(root: Path, sites: list[dict], statement_for) -> list[dict]:
    """The rules pass: a TypeScript read whose rows its function returns is replaced by the HTTP handler's call that responds
    with them whole (see the module text). Every other site is kept as it is. `statement_for(site)` gives the inventory's
    read site (its `result_use` and origins)."""
    files: dict[str, B.File | None] = {}

    def file_of(rel: str) -> B.File | None:
        if rel not in files:
            src = read_text(Path(root) / rel)
            files[rel] = B.File(rel, src, node.LANG) if src else None
        return files[rel]

    out = []
    for s in sites:
        if s.get("language") != "typescript" or s.get("use") != "returned" or s.get("is_test") or s.get("bounded") or s.get("family"):
            out.append(s)
            continue
        if not _executed(file_of(s["file"]), s):
            out.append(s)
            continue
        q = statement_for(s) or {}
        ru = q.get("result_use") or {}
        made = None
        for c in ru.get("callers") or []:
            if not isinstance(c, dict) or int(c.get("hop") or 0) < 1:
                continue
            entries = _entries(q.get("origins") or s.get("origins"), c)
            cf = file_of(str(c.get("file") or "")) if entries else None
            if cf is None:
                continue
            m = _helper_call(cf, int(c.get("call_line") or c.get("line") or 0), s.get("function") if int(c["hop"]) == 1 else "")
            if m is None:
                continue
            try:
                whole, var = _caller_use(cf, m)
            except (ValueError, IndexError, RecursionError):
                continue
            if not whole:
                continue
            if made is not None:      # one site per statement: another route that responds with the same rows
                made["origins"] += [o for o in entries if o not in made["origins"]]
                continue
            ln = cf.line(m.start())
            code = cf.line_text(m.start())
            fn = cf.function(m.start())
            text = f"resultset:{s.get('shape')}:{s['file']}:{s.get('function')}:{code}"
            made = {**s, "id": site_id("resultset", cf.rel, str(c.get("function") or ""), text), "file": cf.rel, "line": ln, "end_line": ln,
                    "symbol": c.get("function") or "", "function": c.get("function") or "", "in_function": True, "use": "export",
                    "uses": ["export"], "var": var, "code": code, "text": text, "fn_line": cf.line(fn[1]) if fn else max(1, ln - 30),
                    "origins": entries, "stmt_file": s["file"], "stmt_line": s["line"], "stmt_fn_line": s.get("fn_line"),
                    "via": s.get("function"), "hops": int(c["hop"])}
        out.append(made or s)
    return out
