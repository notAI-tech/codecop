"""Text reading shared by the resultset readers of the brace languages (node.py, go.py, java.py, rust.py). Nothing is
parsed by a compiler, imported or run: comments and string contents are blanked (same offsets), brackets are paired, and
what the function does with the rows is read from the text around every mention of them.

A language module gives a `Lang` (its words for a count, the first row, a loop, a return, a response) and a `fetches(f)`
generator of the reads it knows: `{pos, end, shape}` (`pos` the fetching call, `end` the offset after it), with `dest` when
the rows go into an argument (`Find(&rows)`), `member` when they are a field of the result (`res.rows`), `start` when the
read does not begin at the call's receiver chain (a rows loop). The uses and their words are extract.py's: count, first,
slice:n, loop, loop_io, filter, export, returned, test, value.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path

from ...discover.base import read_text
from .extract import _pattern

OPEN, CLOSE = "([{", ")]}"
IDENT = re.compile(r"[\w$]")
RUST_CHAR = re.compile(r"'(?:\\.[^'\n]{0,8}|[^'\\\n])'")
RUST_RAW = re.compile(r"\bb?r(#*)\"")
STOP_WORDS = {"return", "await", "yield", "in", "of", "range", "new", "case", "else", "typeof", "throw", "go", "defer", "let",
              "const", "var", "mut", "if", "while", "for", "match", "void", "delete", "final", "async", "move"}
LOOP_IO = re.compile(r"\bawait\b|\.await\b|\byield\b|\]\s*(?:[-+*/|&]?=)(?!=)|\b(?:append|go|defer)\b|<-|\b[\w$]+\.[\w$.]+\s*(?:[-+*/|&]?=)(?![=>])|"
                     r"\.(?:push|add|addAll|put|set|insert|append|extend|save|update|delete|remove|exec|execute|create|send|"
                     r"publish|write|emit|enqueue|entry|push_str|push_back|extend_from_slice|Save|Create|Update|Delete|Exec|"
                     r"Insert|Add|Put|Set|Send|Publish|Write|Push|Append|Store)\w*\s*\(")


def _blank(buf: list, a: int, b: int) -> None:
    for k in range(a, b):
        if buf[k] != "\n":
            buf[k] = " "


def mask(src: str, lang: str) -> tuple[str, str]:
    """(code, text): `code` has comments and the contents of strings blanked, `text` only the comments. Same offsets."""
    code, text = list(src), list(src)
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] in "/*":
            if src[i + 1] == "/":
                j = src.find("\n", i)
                j = n if j < 0 else j
            else:
                j = src.find("*/", i + 2)
                j = n if j < 0 else j + 2
            _blank(code, i, j)
            _blank(text, i, j)
            i = j
            continue
        if lang == "rust" and c in "rb":
            m = RUST_RAW.match(src, i) if (i == 0 or not IDENT.match(src[i - 1])) else None
            if m:
                j = src.find('"' + m.group(1), m.end())
                j = n if j < 0 else j
                _blank(code, m.end(), j)
                i = j + 1 + len(m.group(1))
                continue
        if c == '"':
            if lang == "java" and src.startswith('"""', i):
                j = src.find('"""', i + 3)
                j = n if j < 0 else j
                _blank(code, i + 3, j)
                i = j + 3
                continue
            j = i + 1
            while j < n and src[j] != '"' and (src[j] != "\n" or lang == "rust"):
                j += 2 if src[j] == "\\" else 1
            _blank(code, i + 1, min(j, n))
            i = j + 1
            continue
        if c == "'":
            if lang == "typescript":
                j = i + 1
                while j < n and src[j] not in "'\n":
                    j += 2 if src[j] == "\\" else 1
                _blank(code, i + 1, min(j, n))
                i = j + 1
                continue
            m = RUST_CHAR.match(src, i)
            if m:
                _blank(code, i + 1, m.end() - 1)
                i = m.end()
                continue
        if c == "`" and lang in ("typescript", "go"):
            j = i + 1
            while j < n and src[j] != "`":
                j += 2 if (src[j] == "\\" and lang == "typescript") else 1
            _blank(code, i + 1, min(j, n))
            i = j + 1
            continue
        i += 1
    return "".join(code), "".join(text)


@dataclass
class Lang:
    name: str                       # the inventory's language
    functions: list                 # [(regex on a block's header, group of the name or 0)]
    not_functions: re.Pattern | None
    bind: re.Pattern                # at the end of the text before the read: group 1 the names, group "type" optional
    passes: re.Pattern              # at the start of the text after the read: handed on unchanged (`.await?`, `.Error`)
    bounded: re.Pattern
    count: tuple                    # (before-end regex or None, after-start regex)
    test: list                      # [(before-end or None, after-start or None)]
    first: re.Pattern
    slice: re.Pattern               # group 1 the n
    filter: re.Pattern
    loop_before: re.Pattern
    loop_after: re.Pattern          # a method that loops (`.forEach(`)
    returned: list                  # [(before-end or None, after-start or None)]
    export: re.Pattern              # before-end
    statement_end: str = ";"
    iter_skip: re.Pattern | None = None     # after a loop's rows and before its body (`.iter()`, `)`)
    foreach_returns: bool = True    # a `return` in the method loop's callback only ends one row
    # (before-end, after-start): the rows handed to a helper whose result is at most an error (`if err := fill(ctx, xs);
    # err != nil`, `annotate(xs)`): the rows are filled in place and stay the same list; the other uses decide
    in_place: tuple | None = None


@dataclass
class File:
    rel: str
    src: str
    lang: Lang
    code: str = ""
    text: str = ""
    pairs: dict = field(default_factory=dict)
    back: dict = field(default_factory=dict)
    opens: list = field(default_factory=list)       # `{` offsets, ascending
    parent: dict = field(default_factory=dict)
    lines: list = field(default_factory=list)

    def __post_init__(self):
        self.code, self.text = mask(self.src, self.lang.name)
        stack, braces = [], []
        for i, ch in enumerate(self.code):
            if ch in OPEN:
                stack.append(i)
                if ch == "{":
                    self.parent[i] = braces[-1] if braces else -1
                    braces.append(i)
                    self.opens.append(i)
            elif ch in CLOSE:
                want = OPEN[CLOSE.index(ch)]
                while stack and self.code[stack[-1]] != want:       # a bracket the masking lost: drop the unmatched opens
                    if self.code[stack.pop()] == "{" and braces:
                        braces.pop()
                if stack:
                    o = stack.pop()
                    self.pairs[o], self.back[i] = i, o
                    if ch == "}" and braces:
                        braces.pop()
        self.lines = [0] + [m.end() for m in re.finditer(r"\n", self.src)]

    def line(self, pos: int) -> int:
        return bisect.bisect_right(self.lines, pos)

    def line_text(self, pos: int) -> str:
        ln = self.line(pos)
        end = self.lines[ln] if ln < len(self.lines) else len(self.src)
        return self.src[self.lines[ln - 1]:end].strip()[:160]

    def header(self, o: int) -> str:
        """The text that opens the block at `{` offset o, back to the statement before it."""
        i, lo = o - 1, max(0, o - 700)
        while i >= lo:
            ch = self.code[i]
            if ch in ")]" and i in self.back:
                i = self.back[i] - 1
                continue
            if ch in ";{}" or ch in "([":
                break
            i -= 1
        return self.code[i + 1:o]

    def function(self, pos: int):
        """(name, header offset, `{` offset, `}` offset) of the innermost function around pos, or None."""
        k = bisect.bisect_left(self.opens, pos) - 1
        o = self.opens[k] if k >= 0 else -1
        inner, name = None, ""
        while o >= 0:
            if self.pairs.get(o, -1) >= pos:
                h = self.header(o)
                hs = h.strip()
                if not (self.lang.not_functions and self.lang.not_functions.search(hs)):
                    for rx, g in self.lang.functions:
                        m = rx.search(hs)
                        if m:
                            nm = (m.group(g) if g else "") or ""
                            if inner is None:
                                inner = (nm, o - len(h) + (len(h) - len(h.lstrip())), o, self.pairs[o])
                            name = name or nm
                            break
                if inner is not None and (name or inner[0]):
                    break
            o = self.parent.get(o, -1)
        if inner is None:
            return None
        return (inner[0] or name, *inner[1:])

    def chain_start(self, p: int) -> int:
        """The offset where the receiver chain that ends at p (the `.` of the fetching call, or its name) begins."""
        code, i, want_sep = self.code, p, False
        while i > 0:
            j = i
            while j > 0 and code[j - 1].isspace():
                j -= 1
            if j == 0:
                break
            ch = code[j - 1]
            if ch == "." or (ch == ":" and j > 1 and code[j - 2] == ":"):
                i, want_sep = j - (1 if ch == "." else 2), False
                if i > 0 and code[i - 1] == "?":
                    i -= 1
                continue
            if want_sep:
                break
            if ch in ")]" and (j - 1) in self.back:
                i = self.back[j - 1]
                k = i
                while k > 0 and code[k - 1].isspace():
                    k -= 1
                if k > 0 and code[k - 1] == ">" and self.lang.name == "rust":       # a turbofish: `::<T>(`
                    lt = code.rfind("::<", max(0, k - 120), k)
                    if lt >= 0:
                        i = lt
                        continue
                if k > 1 and code[k - 1] == "!" and self.lang.name == "rust":       # a macro: `sqlx::query!(`
                    k -= 1
                if k > 0 and IDENT.match(code[k - 1]) and ch == ")":
                    e = k
                    while k > 0 and IDENT.match(code[k - 1]):
                        k -= 1
                    if code[k:e] in STOP_WORDS:
                        break
                    i, want_sep = k, True
                    continue
                if ch == "]":
                    want_sep = False
                    continue
                break
            if ch == "!" and self.lang.name in ("typescript", "rust"):
                i = j - 1
                continue
            if IDENT.match(ch):
                k = j
                while k > 0 and IDENT.match(code[k - 1]):
                    k -= 1
                if code[k:j] in STOP_WORDS:
                    break
                i, want_sep = k, True
                continue
            break
        while i < p and code[i].isspace():
            i += 1
        return i

    def statement_end(self, pos: int, limit: int) -> int:
        code, i = self.code, pos
        while i < limit:
            ch = code[i]
            if ch in OPEN:
                i = self.pairs.get(i, i) + 1
                continue
            if ch in CLOSE or ch == ";":
                return i
            if ch == "\n":
                nxt = code[i:i + 200].lstrip()
                prev = code[max(0, i - 200):i].rstrip()
                if not (nxt[:1] in (".", "?") or prev[-1:] in tuple("(,.=+|&:?")):
                    return i
            i += 1
        return limit

    def expand(self, names: set, lo: int, hi: int, rounds: int = 2) -> str:
        """The statements of [lo, hi) that assign or continue one of the names (a builder kept in a variable, the SQL text)."""
        out, seen = [], set()
        for _ in range(rounds):
            more = set()
            for nm in sorted(names - seen):
                seen.add(nm)
                for m in re.finditer(rf"(?m)^[^\n=]*(?<![\w$.]){re.escape(nm)}\s*(?:[,:][^=\n]*)?(?::=|=(?![=>])|\.\s*\w)", self.code[lo:hi]):
                    a = lo + m.start()
                    b = self.statement_end(lo + m.end(), hi)
                    out.append(self.text[a:b])
                    more |= set(re.findall(r"[A-Za-z_$][\w$]*", self.code[lo + m.end():b]))
            names = more
        return "\n".join(out)


def _at(rx, s: str) -> re.Match | None:
    return rx.search(s) if rx is not None else None


def _pair(pairs, before: str, after: str) -> bool:
    for b, a in pairs:
        if (b is None or b.search(before)) and (a is None or a.match(after)):
            return True
    return False


def _loop_body(f: File, pos: int, method: bool) -> str:
    """The body of the loop whose rows end at pos: the block, the callback, or the one statement."""
    code = f.code
    i = pos
    if method:
        o = code.find("(", pos)
        return code[o:f.pairs.get(o, o) + 1] if o >= 0 else ""
    if f.lang.iter_skip is not None:
        m = f.lang.iter_skip.match(code, i)
        i = m.end() if m else i
    while i < len(code) and (code[i].isspace() or code[i] == ")"):
        i += 1
    if i < len(code) and code[i] == "{":
        return code[i:f.pairs.get(i, i) + 1]
    return code[i:f.statement_end(i, len(code))]


def use_at(f: File, a: int, b: int) -> str:
    """The use of the rows at [a, b) (a mention of their variable, or the fetching expression itself)."""
    lang, code = f.lang, f.code
    before, after = code[max(0, a - 260):a], code[b:b + 260]
    cut = max(before.rfind(";"), before.rfind("\n\n"))
    before = before[cut + 1:]
    if lang.in_place is not None and _pair([lang.in_place], before, after):
        return "in_place"
    if _pair(lang.test, before, after):
        return "test"
    cb, ca = lang.count
    m = ca.match(after)
    if m and (cb is None or cb.search(before)):
        rest = after[m.end():]
        if re.match(r"\s*(?:[=!]==?|[<>]=?)\s*[01]\b", rest) or (re.search(r"(?:!|\b(?:if|while)\s*\(?|&&|\|\|)\s*$", before if cb is None else cb.sub("", before))
                                                                    and re.match(r"\s*(?:[)&|?{]|$)", rest)):
            return "test"
        return "count"
    if lang.first.match(after):
        return "first"
    m = lang.slice.match(after)
    if m:
        return f"slice:{int(next(g for g in m.groups() if g))}"
    if lang.filter.match(after):
        return "filter"
    method = bool(lang.loop_after.match(after))
    if method or lang.loop_before.search(before):
        body = _loop_body(f, b, method)
        if re.search(r"\bbreak\b", body) or (re.search(r"\breturn\b", body) and not (method and lang.foreach_returns)):
            return "filter"
        return "loop_io" if LOOP_IO.search(body) else "loop"
    if lang.export.search(before):
        return "export"
    if _pair(lang.returned, before, after):
        return "returned"
    return "value"


def site(f: File, fx: dict) -> dict | None:
    lang, code = f.lang, f.code
    pos, end = int(fx["pos"]), int(fx["end"])
    fn = f.function(pos)
    lo, hi = (fn[2] + 1, fn[3]) if fn else (0, len(code))
    start = int(fx["start"]) if fx.get("start") is not None else f.chain_start(pos)
    # what is handed on unchanged after the call (`.await?`, `.Error`), then a parenthesis around an awaited read
    e = end
    while True:
        m = lang.passes.match(code, e)
        if not m:
            break
        e = m.end()
        if e < len(code) and code[e] == "(" and m.group(0).rstrip()[-1:].isalnum():
            e = f.pairs.get(e, e) + 1
    before = code[max(lo, start - 260):start]
    m = re.search(r"\(\s*(?:await\s+)?$", before)
    if m and re.match(r"\s*\)\s*[.\[]", code[e:e + 40]) and "await" in m.group(0):
        start -= len(m.group(0))
        e = code.index(")", e) + 1
        before = code[max(lo, start - 260):start]
    member = fx.get("member") or ""
    if member and re.match(rf"\s*\.{member}\b", code[e:e + 40]):
        e += re.match(rf"\s*\.{member}\b", code[e:e + 40]).end()
        member = ""
    names = set(re.findall(r"[A-Za-z_$][\w$]*", code[start:end])) - STOP_WORDS
    stmt = f.text[start:end] + "\n" + f.expand(names | set(fx.get("names") or ()), lo, start)
    bounded = bool(lang.bounded.search(stmt)) or bool(fx.get("bounded"))
    var, typ = fx.get("dest") or "", ""
    stmt_level = bool(re.match(rf"\s*(?:{re.escape(lang.statement_end)}|\n|$|\}}|\{{)", code[e:e + 80]))
    if not var and stmt_level:
        m = lang.bind.search(before)
        if m:
            spec = (m.groupdict().get("v") or m.group(1)).strip()
            typ = (m.groupdict().get("type") or "").strip()
            if spec[:1] in "[{":
                parts = [p.strip() for p in spec[1:-1].split(",") if p.strip()]
                if spec[0] == "{" and member:
                    hit = next((p for p in parts if re.match(rf"{member}\b", p)), "")
                    var, member = (hit.split(":")[-1].strip() if hit else ""), ""
                    if not hit:
                        return None                 # the rows are not taken (`{ rowCount }`)
                elif spec[0] == "[" and parts:
                    var, member = parts[0], ""
            else:
                var = spec.split(",")[0].strip()
    if fx.get("need_type") is not None and not (typ and fx["need_type"].search(typ)) and not fx.get("dest"):
        direct_loop = lang.loop_before.search(before)
        if not direct_loop:
            return None
    uses: list[str] = []
    if var and re.fullmatch(r"[\w$.]+", var) and var not in ("_", "err"):
        tail = max(e, int(fx.get("after") or 0))
        for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}(?![\w$])", code[tail:hi]):
            a, b = tail + m.start(), tail + m.end()
            if member:
                mm = re.match(rf"\s*(?:\?\.|\.)\s*(\w+)", code[b:b + 40])
                if mm and mm.group(1) == member:
                    b += mm.end()
                elif mm and mm.group(1) == "rowCount":
                    uses.append("count")
                    continue
                else:
                    uses.append("value")
                    continue
            if re.match(r"\s*(?::=|=(?![=>]))", code[b:b + 6]):       # assigned again: no longer the rows (unless appended to)
                if not re.match(rf"\s*:?=\s*append\(\s*{re.escape(var)}\b", code[b:b + 80]):
                    break
                uses.append("value")
                continue
            uses.append(use_at(f, a, b))
        real = [u for u in uses if u != "in_place"]
        use = (_pattern(real) if real else "value") if uses else "unused"
    else:
        var = ""
        uses = [use_at(f, start, e)]
        use = _pattern(uses)
    ln = f.line(pos)
    name = fn[0] if fn else ""
    line_text = f.line_text(pos)
    return {"file": f.rel, "line": ln, "end_line": max(ln, f.line(max(pos, end - 1))), "language": lang.name, "symbol": name, "function": name,
            "in_function": fn is not None, "shape": fx["shape"], "use": use, "uses": uses[:12], "bounded": bounded, "var": var,
            "code": line_text, "text": f"resultset:{fx['shape']}:{line_text}", "fn_line": f.line(fn[1]) if fn else max(1, ln - 30),
            "stmt": stmt[:600]}


def sites(root: Path, files: list[str], lang: Lang, trigger: re.Pattern, fetches, skip=None) -> list[dict]:
    out = []
    for rel in files:
        if skip is not None and skip.search(rel):
            continue
        src = read_text(Path(root) / rel)
        if not src or not trigger.search(src):
            continue
        f = File(rel, src, lang)
        seen = set()
        for fx in fetches(f):
            try:
                s = site(f, fx)
            except (ValueError, IndexError, RecursionError):
                continue
            if s and (s["line"], s["shape"]) not in seen:
                seen.add((s["line"], s["shape"]))
                out.append(s)
    return out


def call_end(f: File, m: re.Match) -> int:
    """The offset after the `)` of the call whose `(` ends the match."""
    return f.pairs.get(m.end() - 1, m.end() - 1) + 1


def args_of(f: File, m: re.Match) -> tuple[str, str]:
    """(masked, with strings) text between the brackets of the call whose `(` ends the match."""
    a, b = m.end(), f.pairs.get(m.end() - 1, m.end())
    return f.code[a:b], f.text[a:b]


def chain(f: File, m: re.Match) -> tuple[int, str]:
    """(start, masked text) of the receiver chain before the match."""
    s = f.chain_start(m.start())
    return s, f.code[s:m.start()]


def chain_end(f: File, e: int) -> int:
    """The offset where the call chain that continues at e stops (`.where(..).limit(..)`)."""
    code = f.code
    while True:
        m = re.compile(r"\s*(?:\?\.|\.)\s*[\w$]+\s*(?:<[^<>()]*>)?").match(code, e)
        if not m:
            return e
        e = m.end()
        if e < len(code) and code[e] == "(":
            e = f.pairs.get(e, e) + 1


def declared_slice(f: File, name: str, pos: int) -> bool | None:
    """Go: whether `name` is declared a slice in the function before pos (None: not declared there)."""
    fn = f.function(pos)
    if not fn:
        return None
    body = f.code[fn[1]:pos]
    nm = re.escape(name.split(".")[0])
    m = None
    for m in re.finditer(rf"\bvar\s+{nm}\s+([^\n=]+)|\b{nm}\s*:=\s*([^\n]+)|[(,]\s*{nm}\s+([^,)\n]+)[,)]", body):
        pass
    if m is None:
        return None
    t = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    return t.startswith("[]") or t.startswith("make([]") or t.startswith("*[]") or t.startswith("&[]")
