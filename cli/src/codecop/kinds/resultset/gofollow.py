"""Go reads of the resultset kind (golang.py finds them) followed to where their rows are used. Text; nothing is run.

A Go store method almost always returns the slice, so the use is read where the slice arrives (`expand`, at the rules
pass): the shared trace gives each site the functions between it and its entry points (`origins[].path`, calls the call
graph resolved); the slice is followed up that chain, at most `MAX_HOPS` calls, through functions that only hand it on, to
the function that uses it. The candidate is that call, with the entry points that reach it; `stmt_file` / `stmt_line` say
where the statement is. Paths the call graph only guessed are not followed.

Uses, as in extract.py: count (`len(xs)` only), first (`xs[0]`), slice (`xs[:n]`), export (handed to a response or an
encoder: `c.JSON(200, xs)`, `json.NewEncoder(w).Encode(xs)`, `writeJSON(w, xs)`, also wrapped in a literal), returned,
test, value. A loop over the slice that appends one item per row to another slice hands the use on to that slice.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from .. import site_id
from .extract import _pattern

MAX_HOPS = 3
FUNC = re.compile(r"(?m)^func\s*(?:\(\s*(?:\w+\s+)?\*?\s*([\w.]+)(?:\[[^\]]*\])?\s*\)\s*)?(\w+)\s*(?:\[[^\]]*\]\s*)?\(")
APPEND = re.compile(r"(?<![\w.])([\w.]+)\s*=\s*append\(\s*([\w.]+)\s*,")
EXPORT = re.compile(r"(?i)(json|encode|respond|response|render|write|send|success|reply)\w*$|(?:^|\.)(?:OK|XML|YAML|HTML|Blob)$")
BLOCK_HEAD = re.compile(r"^\s*(?:\}\s*)?(?:if|for|switch|select|else|case|go|defer)\b|\bfunc\b")
PATH_FN = re.compile(r"^(.*):(\d+)-(\d+) (.*)$")


def mask(src: str) -> str:
    """The source with comments and the contents of string and rune literals blanked, same length and lines."""
    out, i, n = list(src), 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] in "/*":
            j = src.find("\n", i) if src[i + 1] == "/" else src.find("*/", i + 2)
            j = n if j < 0 else (j if src[i + 1] == "/" else j + 2)
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif c in "\"`'":
            j = i + 1
            while j < n and src[j] != c:
                if src[j] == "\\" and c != "`":
                    j += 1
                if c != "`" and src[j] == "\n":
                    break
                j += 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 1
        else:
            i += 1
    return "".join(out)


def _close(text: str, i: int, open_: str = "(", close: str = ")") -> int:
    """Index just past the bracket that closes the one at `i` (len(text) when it never closes)."""
    depth = 0
    for j in range(i, len(text)):
        ch = text[j]
        if ch == open_:
            depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0:
                return j + 1
    return len(text)


class Fn:
    __slots__ = ("file", "name", "recv", "start", "end", "sb", "eb", "results")

    def __init__(self, file, name, recv, start, end, sb, eb, results):
        self.file, self.name, self.recv, self.start, self.end, self.sb, self.eb, self.results = file, name, recv, start, end, sb, eb, results

    @property
    def symbol(self) -> str:
        return f"(*{self.recv}).{self.name}" if self.recv else self.name


class File:
    def __init__(self, rel: str, src: str):
        self.rel, self.src, self.text = rel, src, mask(src)
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", src)]
        self.fns: list[Fn] = []
        for m in FUNC.finditer(self.text):
            pe = _close(self.text, m.end() - 1)
            j = pe
            while True:     # the body's brace: not the one of `interface{}` / `struct{}` in the results
                j = self.text.find("{", j)
                if j < 0 or not re.search(r"(interface|struct)\s*$", self.text[pe:j]):
                    break
                j = _close(self.text, j, "{", "}")
            nl = self.text.find("\nfunc ", m.end())
            if j < 0 or (0 <= nl < j):
                continue
            eb = _close(self.text, j, "{", "}")
            results = re.findall(r"(\w+)\s+\[\]", self.text[pe:j])
            self.fns.append(Fn(rel, m.group(2), (m.group(1) or "").split(".")[-1], self.line(m.start()), self.line(eb - 1), j, eb, results))

    def line(self, pos: int) -> int:
        lo, hi = 0, len(self.line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.line_starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def line_text(self, ln: int) -> str:
        a = self.line_starts[ln - 1]
        b = self.line_starts[ln] if ln < len(self.line_starts) else len(self.src)
        return self.src[a:b].strip()

    def bol(self, pos: int) -> int:
        return self.text.rfind("\n", 0, pos) + 1

    def span(self, start: int, end: int, name: str) -> Fn:
        """The function of lines start..end (one the call graph named: a declaration or a closure)."""
        for fn in self.fns:
            if fn.start == start:
                return fn
        sb = self.line_starts[min(start, len(self.line_starts)) - 1]
        eb = self.line_starts[end] if end < len(self.line_starts) else len(self.text)
        return Fn(self.rel, name, "", start, end, sb, eb, [])


def _callees(text: str, lo: int, pos: int) -> list[str]:
    """Names of the calls whose argument lists enclose `pos`, innermost first; read back to the enclosing block."""
    out, par, br, i = [], 0, 0, pos - 1
    lo = max(lo, pos - 2000)
    while i >= lo and len(out) < 4:
        ch = text[i]
        if ch == ")":
            par += 1
        elif ch == "(":
            if par:
                par -= 1
            else:
                m = re.search(r"([\w.]+)\s*$", text[max(lo, i - 80):i])
                out.append(m.group(1) if m else "")
        elif ch == "}":
            br += 1
        elif ch == "{":
            if br:
                br -= 1
            else:       # an open brace: a literal's (go on) or a block's (stop)
                head = text[text.rfind("\n", 0, i) + 1:i]
                if BLOCK_HEAD.search(head) or head.rstrip().endswith(")"):
                    break
        i -= 1
    return out


def _uses(f: File, fn: Fn, var: str, after: int, depth: int = 0, export_only: bool = False) -> list[str]:
    """The uses of slice `var` in `fn` from byte `after` on."""
    text, uses = f.text, []
    pos = after
    rx = re.compile(rf"(?<![\w.]){re.escape(var)}\b")
    while True:
        m = rx.search(text, pos, fn.eb)
        if not m:
            break
        pos = m.end()
        a = f.bol(m.start())
        b = text.find("\n", m.start())
        b = fn.eb if b < 0 else b
        line, before, rest = text[a:b], text[a:m.start()], text[m.end():b]
        if re.match(r"\s*(=[^=]|:=)", rest) and not before.strip():
            if re.match(r"\s*:?=\s*(\[\]|make\(|append\(\s*" + re.escape(var) + r"\b|nil\b)", rest):
                continue        # normalising an empty slice, or still building it
            break               # assigned again: no longer the read's rows
        if export_only:
            if any(EXPORT.search(c) for c in _callees(text, fn.sb, m.start()) if c):
                uses.append("export")
            elif re.match(r"\s*return\b", before):
                uses.append("returned")
            else:
                uses.append("value")
            continue
        if re.match(r"\s*(==|!=)\s*nil\b", rest):
            uses.append("test")
            continue
        if before.rstrip().endswith("len(") and rest.startswith(")"):
            tail, head = rest[1:], before.rstrip()[:-4]
            if re.search(r"\bmake\(\s*[^()]*$", head):
                continue        # `make([]T, 0, len(xs))`: room for a copy, not a count
            if re.match(r"\s*(==|!=|>|<=?|>=)\s*[01]\b", tail) or re.search(r"\b[01]\s*(==|!=|<|>=?|<=)\s*$", head):
                uses.append("test")
            else:
                uses.append("count")
            continue
        if re.match(r"\s*return\s+$", before) and re.match(r"\s*(,|$)", rest):
            uses.append("returned")
            continue
        ix = re.match(r"\[\s*([^\]]*)\]", rest)
        if ix:
            sl = re.fullmatch(r"(?:0\s*)?:\s*(\d+)", ix.group(1).strip())
            uses.append("first" if ix.group(1).strip() == "0" else f"slice:{sl.group(1)}" if sl else "value")
            continue
        loop = re.match(r"\s*for\s+[\w\s,]*:?=\s*range\s+$", before)
        if loop and re.match(r"\s*\{", rest):
            lb = text.find("{", m.end())
            le = _close(text, lb, "{", "}")
            body = text[lb + 1:le - 1]
            # one item appended per row, at the loop's own level, and no row skipped (a return inside an `if` gives up
            # the whole list, an error): the new slice carries the use
            flat, d = [], 0
            for ch in body:
                d += ch == "{"
                d -= ch == "}"
                flat.append(ch if d == 0 or ch == "\n" else " ")
            flat = "".join(flat)
            ap = APPEND.search(flat)
            if ap and ap.group(1) == ap.group(2) and "." not in ap.group(1) and ap.group(1) != var and depth < 2 \
                    and not re.search(r"\b(continue|break)\b", body) and not re.search(r"\breturn\b", flat):
                uses.extend(_uses(f, fn, ap.group(1), le, depth + 1) or ["unused"])
            else:
                uses.append("value")
            pos = max(pos, le)
            continue
        cs = [c for c in _callees(text, fn.sb, m.start()) if c]
        if any(EXPORT.search(c) for c in cs):
            uses.append("export")
            continue
        wrap = re.match(r"\s*(\w+)\s*:=\s*&?[\w.\[\]]*\{", line)
        if wrap and not cs and wrap.group(1) != var and depth < 2:      # `resp := listResponse{Items: xs}`: written later
            end = _close(text, text.find("{", a), "{", "}")
            got = _uses(f, fn, wrap.group(1), end, depth + 1, export_only=True)
            uses.extend(got or ["value"])
            pos = max(pos, end)
            continue
        uses.append("value")
    if var in fn.results and re.search(r"(?m)^\s*return\s*$", text[after:fn.eb]):
        uses.append("returned")
    return uses


def _call_uses(f: File, fn: Fn, name: str) -> list[tuple[int, str, list[str], str]]:
    """(position, use, uses, variable) per call of `name` in `fn`: what the caller does with the slice it gets."""
    out, text = [], f.text
    for m in re.finditer(rf"(?<![\w.])((?:\w+\.)*){re.escape(name)}\(", text[fn.sb:fn.eb]):
        pos = fn.sb + m.start()
        if re.match(r"\s*func\b", text[f.bol(pos):pos]):
            continue
        head = text[f.bol(pos):pos]
        end = _close(text, fn.sb + m.end() - 1)
        var = ""
        got = re.match(r"\s*(?:if\s+)?(\w+)\s*(?:,\s*[\w.]+)*\s*:?=\s*$", head)
        if got:
            var = got.group(1)
            uses = ["unused"] if var == "_" else _uses(f, fn, var, end)
        elif re.match(r"\s*return\s+$", head):
            uses = ["returned"]
        else:
            cs = [c for c in _callees(text, fn.sb, pos) if c]
            uses = ["count" if cs[:1] == ["len"] else "export" if any(EXPORT.search(c) for c in cs) else "value"]
        out.append((pos, _pattern(uses) if uses else "unused", uses, var))
    return out


def expand(root: Path, sites: list[dict]) -> list[dict]:
    """The rules pass: a Go read whose slice its function returns is replaced by the calls that receive it, where the traced
    paths lead to one (see the module text). Every other site is kept as it is."""
    files: dict[str, File | None] = {}

    def file_of(rel: str) -> File | None:
        if rel not in files:
            src = read_text(Path(root) / rel)
            files[rel] = File(rel, src) if src else None
        return files[rel]

    out, made = [], {}
    for s in sites:
        if s.get("language") != "go" or s.get("use") != "returned" or s.get("is_test"):
            out.append(s)
            continue
        found = False
        for o in s.get("origins") or []:
            if not isinstance(o, dict) or o.get("verified") is False:
                continue
            path = [PATH_FN.match(p) for p in o.get("path") or []]
            if not path or not all(path):
                continue
            path = [(p.group(1), int(p.group(2)), int(p.group(3)), p.group(4)) for p in path]
            # the declared function around the read (a read inside a closure belongs to the function it is written in)
            i = max((k for k, p in enumerate(path) if p[0] == s["file"] and p[1] <= int(s["line"]) <= p[2]), default=0)
            pending = [(i, s["function"], 0)]
            while pending:
                i, below, hops = pending.pop()
                if i + 1 >= len(path) or hops >= MAX_HOPS:
                    continue
                cfile, cstart, cend, csym = path[i + 1]
                cf = file_of(cfile)
                if cf is None:
                    continue
                cfn = cf.span(cstart, cend, csym.rpartition(".")[2])
                for pos, use, uses, var in _call_uses(cf, cfn, below):
                    if use == "returned" and i + 2 < len(path) and hops + 1 < MAX_HOPS:
                        pending.append((i + 1, cfn.name, hops + 1))
                        continue
                    found = True
                    ln = cf.line(pos)
                    code = cf.line_text(ln)[:160]
                    left = len(path) - 2 - i        # calls between the entry point and the function that uses the slice
                    key = (cfile, ln, s["id"])
                    origin = {**o, "hops": left, "path": o["path"][i + 1:]}
                    if key in made:
                        made[key]["origins"].append(origin)
                        continue
                    text = f"resultset:{s.get('shape')}:{s['file']}:{s['function']}:{code}"
                    # a limit the caller hands in (`r.list(ctx, "WHERE ... LIMIT 1")`) bounds the read
                    call = cf.src[pos:_close(cf.text, cf.text.find("(", pos))]
                    made[key] = {**s, "id": site_id("resultset", cfile, csym, text), "file": cfile, "line": ln, "end_line": ln,
                                 "bounded": bool(s.get("bounded") or re.search(r"\bLIMIT\b", call, re.I)),
                                 "symbol": csym, "function": cfn.name, "use": use, "uses": uses[:12], "var": var, "code": code,
                                 "text": text, "fn_line": cstart, "origins": [origin], "stmt_file": s["file"],
                                 "stmt_line": s["line"], "stmt_fn_line": s.get("fn_line"), "via": s["function"], "hops": hops + 1}
                    out.append(made[key])
        if not found:
            out.append(s)
    return out
