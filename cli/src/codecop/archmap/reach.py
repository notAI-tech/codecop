"""What an entry point reaches, by text, where the inventory's trace does not: functions of Java, Go, JavaScript and
TypeScript, the calls in each, and a forward walk from a handler (parsed, no model).

A call is followed when its receiver names the definition: a variable whose declared type is a class (or one that
implements or extends it, an anonymous `new T() {...}` included), `new T(...).m()`, `this` or no receiver (the same
class, then the same file), a package or a required module; otherwise only when the name has at most `max_defs`
definitions. A lambda or closure is part of the function it is written in. A Go composite-literal key used as a field
(`e.ListEndpoint` -> `ListEndpoint: MakeListEndpoint(s)`) and a Java method reference are followed too.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field

from ..discover.base import is_test_path

LANGS = {".java": "java", ".kt": "java", ".go": "go", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js",
         ".cjs": "js", ".mts": "js", ".cts": "js"}
_COMMON = {"if", "for", "while", "switch", "catch", "return", "new", "else", "do", "try", "throw", "case", "super", "this"}
KW = {"java": _COMMON | {"synchronized", "assert"},
      "go": _COMMON | {"func", "go", "defer", "select", "range"},
      "js": _COMMON | {"function", "typeof", "await", "import", "require", "yield", "delete", "void", "instanceof", "in",
                       "of", "with", "constructor"}}
KEYWORDS = set().union(*KW.values())
MAX_FILE = 400_000


def blank(text: str, lang: str) -> tuple[str, str]:
    """(code, bare): comments blanked; and strings blanked too, keeping their quotes. Same length and lines as text."""
    code, bare = list(text), list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        two = text[i:i + 2]
        if two == "//" or (lang == "py" and c == "#"):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                code[k] = bare[k] = " "
            i = j
            continue
        if two == "/*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if text[k] != "\n":
                    code[k] = bare[k] = " "
            i = j
            continue
        if c in "\"'`":
            if c == "'" and lang in ("java", "go"):      # a char literal
                j = text.find("'", i + 1 + (text[i + 1] == "\\" if i + 1 < n else 0))
                j = n - 1 if j < 0 or j - i > 6 else j
            else:
                j = i + 1
                while j < n and text[j] != c:
                    if text[j] == "\\":
                        j += 1
                    elif text[j] == "\n" and c != "`":
                        break
                    j += 1
            for k in range(i + 1, min(j, n)):
                if text[k] != "\n":
                    bare[k] = " "
            i = j + 1
            continue
        i += 1
    return "".join(code), "".join(bare)


def match_close(s: str, i: int, op: str = "(", cl: str = ")") -> int:
    """Index of the bracket closing the one at i (in blanked text); -1 when none."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] == op:
            depth += 1
        elif s[j] == cl:
            depth -= 1
            if depth == 0:
                return j
    return -1


@dataclass
class Def:
    id: int
    name: str
    file: str
    start: int          # char offsets of the body (or the whole arrow expression)
    end: int
    line: int
    end_line: int
    owner: str = ""     # class, receiver type or anonymous `T$anon` of the definition
    params: list[str] = field(default_factory=list)
    ptypes: list[str] = field(default_factory=list)


@dataclass
class File:
    path: str
    lang: str
    text: str
    code: str
    bare: str
    starts: list[int]
    vars: dict[str, str] = field(default_factory=dict)       # name -> declared type (file wide)
    modules: dict[str, str] = field(default_factory=dict)    # JS: name -> required file

    def line_of(self, pos: int) -> int:
        lo, hi = 0, len(self.starts)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.starts[mid] <= pos:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def pos_of(self, line: int) -> int:
        return self.starts[line - 1] if 0 < line <= len(self.starts) else len(self.text)


JAVA_TYPE = re.compile(r"(?<![\w.])(?:final\s+)?([A-Z][\w]*)(?:<[^;=(){}]*?>)?(?:\[\])?\s+([a-z_$][\w$]*)\s*(?=[;=,)]|$)", re.M)
GO_VAR = re.compile(r"\b(\w+)\s+\*?((?:\w+\.)?[A-Z]\w*)\b|\b(\w+)\s*:?=\s*&?((?:\w+\.)?[A-Z]\w*)\s*\{")
TS_FIELD = re.compile(r"(?:\b(?:private|public|protected|readonly)\s+)+(\w+)\s*[!?]?\s*:\s*([A-Z]\w*)\b"
                      r"|\b(\w+)\s*(?::\s*[\w<>]+\s*)?=\s*inject\s*(?:<[^<>()]*>)?\s*\(\s*([A-Z]\w*)\b")
JS_REQUIRE = re.compile(r"""(?:\b|,\s*)(\w+)\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)|import\s+(?:\*\s+as\s+)?(\w+)\s+from\s+['"]([^'"]+)['"]""")


class Index:
    """Definitions, classes and the calls of every function of one repository."""

    def __init__(self, root, files: list[str], settings: dict | None = None):
        st = settings or {}
        self.max_defs = int(st.get("reach_max_defs", 4))
        self.depth = int(st.get("reach_depth", 12))
        self.root = root
        self.files: dict[str, File] = {}
        self.defs: list[Def] = []
        self.by_name: dict[str, list[int]] = defaultdict(list)
        self.by_file: dict[str, list[int]] = defaultdict(list)
        self.impl: dict[str, set[str]] = defaultdict(set)        # type -> classes implementing or extending it
        self.keys: dict[str, list[tuple[str, int]]] = defaultdict(list)   # Go composite-literal key -> (file, pos)
        self.pkg: dict[str, set[str]] = defaultdict(set)         # Go package dir name -> files
        self.declared: dict[str, str] = {}      # JS/TS: capitalised name -> what declares it (class, interface, const, ...)
        self.base: dict[str, str] = {}          # JS/TS: class -> the class it extends
        for f in files:
            ext = os.path.splitext(f)[1]
            lang = LANGS.get(ext)
            if not lang or f.endswith(".min.js") or "/vendor/" in f or "node_modules/" in f or is_test_path(f):
                continue
            try:
                p = root / f
                if p.stat().st_size > MAX_FILE:
                    continue
                text = p.read_text(errors="replace")
            except OSError:
                continue
            code, bare = blank(text, lang)
            starts = [0] + [m.end() for m in re.finditer("\n", text)]
            fo = File(f, lang, text, code, bare, starts)
            self.files[f] = fo
            self._index(fo)
        for k in self.impl:
            self.impl[k] = self._closure(k)

    def _closure(self, t: str) -> set[str]:
        out, todo = set(), [t]
        while todo:
            x = todo.pop()
            for y in self.impl.get(x, ()):
                if y not in out:
                    out.add(y)
                    todo.append(y)
        return out

    # -- indexing ------------------------------------------------------------------------------------------------------
    def _add(self, fo: File, name: str, body_open: int, owner: str, params: str = "") -> None:
        close = match_close(fo.bare, body_open, "{", "}")
        if close < 0:
            return
        ps, ts = _params(params, fo.lang)
        d = Def(len(self.defs), name, fo.path, body_open, close, fo.line_of(body_open), fo.line_of(close), owner, ps, ts)
        self.defs.append(d)
        if name:
            self.by_name[name].append(d.id)
        self.by_file[fo.path].append(d.id)

    def _owners(self, fo: File) -> list[tuple[int, int, str]]:
        out = []
        if fo.lang == "java":
            named = []
            for m in re.finditer(r"\b(?:class|interface|enum|record)\s+(\w+)([^{;]*)\{", fo.bare):
                close = match_close(fo.bare, m.end() - 1, "{", "}")
                named.append((m.end() - 1, close if close > 0 else len(fo.bare), m.group(1), m.group(2)))
            for a, b, name, sups in named:      # a nested class is `Outer.Inner`: two nested `Fake`s stay apart
                outer = [x[2] for x in named if x[0] < a and b <= x[1]]
                q = ".".join(outer + [name])
                out.append((a, b, q))
                for sup in re.findall(r"\b(?:extends|implements)\s+([\w.<>,\s]+?)(?=\bimplements\b|\bextends\b|$)", sups):
                    for t in re.split(r"\s*,\s*", re.sub(r"<[^<>]*>", "", sup).strip()):
                        if t:
                            self.impl[t.split(".")[-1]].add(q)
            for m in re.finditer(r"\bnew\s+([\w.]+)(?:<[^>]*>)?\s*\(", fo.bare):
                close = match_close(fo.bare, m.end() - 1)
                j = close + 1
                while 0 < j < len(fo.bare) and fo.bare[j] in " \t\r\n":
                    j += 1
                if close > 0 and j < len(fo.bare) and fo.bare[j] == "{":
                    t = m.group(1).split(".")[-1]
                    name = f"{t}$anon{fo.line_of(j)}"
                    self.impl[t].add(name)
                    end = match_close(fo.bare, j, "{", "}")
                    out.append((j, end if end > 0 else len(fo.bare), name))
        elif fo.lang == "js":
            for m in re.finditer(r"\bclass\s+(\w+)(?:\s+extends\s+([\w.]+))?([^{]*)\{", fo.bare):
                close = match_close(fo.bare, m.end() - 1, "{", "}")
                out.append((m.end() - 1, close if close > 0 else len(fo.bare), m.group(1)))
                if m.group(2):
                    self.impl[m.group(2).split(".")[-1]].add(m.group(1))
                    self.base[m.group(1)] = m.group(2).split(".")[-1]
                im = re.search(r"\bimplements\s+([\w.,\s<>]+)", m.group(3))
                for t in re.split(r"\s*,\s*", re.sub(r"<[^<>]*>", "", im.group(1)).strip()) if im else ():
                    if t:
                        self.impl[t.split(".")[-1]].add(m.group(1))
            for m in re.finditer(r"\b(class|interface|type|enum|const|let|var|function|namespace)\s+([A-Z]\w*)", fo.bare):
                if self.declared.get(m.group(2)) not in ("class", "interface"):
                    self.declared[m.group(2)] = m.group(1)
        return out

    def _index(self, fo: File) -> None:
        owners = self._owners(fo)

        def owner_at(pos: int) -> str:
            best = None
            for a, b, name in owners:
                if a <= pos <= b and (best is None or a > best[0]):
                    best = (a, name)
            return best[1] if best else ""

        s = fo.bare
        if fo.lang == "go":
            d = os.path.dirname(fo.path)
            self.pkg[os.path.basename(d) if d else ""].add(fo.path)
            for m in re.finditer(r"(?m)^func\s*(?:\(\s*\w*\s*\*?\s*([\w.]+)[^)]*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\s*\(", s):
                pe = match_close(s, m.end() - 1)
                if pe < 0:
                    continue
                body = _go_body(s, pe + 1)
                if body > 0:
                    self._add(fo, m.group(2), body, (m.group(1) or "").split(".")[-1], s[m.end():pe])
            for m in re.finditer(r"(?m)^\s*([A-Z]\w*)\s*:\s*\S", fo.code):
                self.keys[m.group(1)].append((fo.path, m.end() - 1))
            for m in GO_VAR.finditer(s):
                name, typ = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                if name and name not in KEYWORDS:
                    fo.vars.setdefault(name, typ.split(".")[-1])
        elif fo.lang == "java":
            for m in re.finditer(r"(?<![\w.$])([A-Za-z_]\w*)\s*\(", s):
                name = m.group(1)
                if name in KW["java"]:
                    continue
                before = s[max(0, m.start() - 40):m.start()].rstrip()
                if not before or before[-1] in ".=(,!&|+-*/?:;{}" or re.search(r"\b(?:new|return|throw|else)$", before):
                    continue
                pe = match_close(s, m.end() - 1)
                if pe < 0:
                    continue
                tail = re.match(r"\s*(?:throws\s+[\w.,\s]+?)?\s*\{", s[pe + 1:pe + 400])
                if tail:
                    self._add(fo, name, pe + tail.end(), owner_at(m.start()), s[m.end():pe])
            for m in JAVA_TYPE.finditer(s):
                if m.group(1) not in ("String", "Integer", "Long", "Boolean", "Object", "Override"):
                    fo.vars.setdefault(m.group(2), m.group(1))
        else:
            for m in JS_REQUIRE.finditer(fo.code):
                name, path = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                if path.startswith("."):
                    fo.modules[name] = path
            for m in TS_FIELD.finditer(s):      # typed fields and injected services: `private x: T`, `x = inject(T)`
                name, typ = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                if name not in KEYWORDS:
                    fo.vars.setdefault(name, typ)
            pats = [      # named forms first: `x = function (` is the function x, not an anonymous one
                (r"(?:\b|\.)(\w+)\s*[:=]\s*(?:async\s+)?function\s*\*?\s*\w*\s*\(", 1),        # x = function( / x: function(
                (r"(?:\b|\.)(\w+)\s*[:=]\s*(?:async\s*)?(?:\([^()]*\)|\w+)\s*(?::\s*[^=]+?)?=>\s*\{", 1),
                (r"\bfunction\s*\*?\s*(\w*)\s*\(", 1),                                         # function x( / function (
                (r"(?m)^\s*(?:(?:public|private|protected|static|async|get|set|override)\s+)*(\w+)\s*\((?:[^()]|\([^()]*\))*\)\s*(?::\s*[^{;]+)?\{", 1),
                (r"(?:\(|,)\s*(?:async\s*)?\(([^()]*)\)\s*=>\s*\{", 0),                         # anonymous arrow argument
            ]
            seen = set()
            for rx, named in pats:
                for m in re.finditer(rx, s):
                    name = m.group(1) if named else ""
                    if name in KW["js"] and name != "constructor":
                        continue
                    if not named:
                        params, i = m.group(1), m.end() - 1
                    else:
                        po = s.find("(", m.start(1) + len(name)) if name else s.find("(", m.start())
                        pe = match_close(s, po) if 0 <= po < m.end() else -1
                        params = s[po + 1:pe] if pe > 0 else ""
                        i = m.end() - 1 if s[m.end() - 1] == "{" else s.find("{", pe if pe > 0 else m.end())
                        for _ in range(3):      # `): Promise<T & { a: b }> {`: an object type in the return type
                            close = match_close(s, i, "{", "}") if i >= 0 else -1
                            after = s[close + 1:close + 40].lstrip()[:1] if close > 0 else ""
                            if not after or after not in ">|&[" or pe < 0 or ":" not in s[pe + 1:i]:
                                break
                            i = s.find("{", close + 1)
                    if i < 0 or i in seen:
                        continue
                    seen.add(i)
                    self._add(fo, name, i, owner_at(m.start()), params)

    # -- lookups -------------------------------------------------------------------------------------------------------
    def def_at(self, file: str, line: int, named: bool = False) -> Def | None:
        """The innermost definition holding the line (the innermost named one with `named`)."""
        best = None
        for i in self.by_file.get(file, ()):
            d = self.defs[i]
            if d.line <= line <= d.end_line and (not named or d.name) and (best is None or d.start > best.start):
                best = d
        return best

    def chain(self, file: str, line: int) -> list[Def]:
        """Definitions holding the line, innermost first, up to and including the first named one."""
        out = sorted((self.defs[i] for i in self.by_file.get(file, ()) if self.defs[i].line <= line <= self.defs[i].end_line),
                     key=lambda d: -d.start)
        cut = []
        for d in out:
            cut.append(d)
            if d.name:
                break
        return cut

    def def_near(self, file: str, line: int, name: str = "", span: int = 8) -> Def | None:
        """A definition starting on the line or just below (an annotated method, a route's handler function)."""
        cands = [self.defs[i] for i in self.by_file.get(file, ()) if line <= self.defs[i].line <= line + (span if not name else max(span, 40))
                 and (not name or self.defs[i].name == name)]
        if cands:
            return min(cands, key=lambda d: (d.line, d.start))
        d = self.def_at(file, line)
        return d if d and (not name or d.name == name) else None

    def var_type(self, d: Def, var: str) -> str:
        fo = self.files[d.file]
        if var in d.params:
            t = d.ptypes[d.params.index(var)]
            if t:
                return t
        body = fo.bare[d.start:d.end]
        if fo.lang == "java":
            m = re.search(rf"(?<![\w.])([A-Z]\w*)(?:<[^;=(){{}}]*?>)?\s+{re.escape(var)}\s*[=;:]", body)
            if m:
                return m.group(1)
        elif fo.lang == "go":
            m = re.search(rf"\b{re.escape(var)}\s*:?=\s*&?((?:\w+\.)?[A-Za-z_]\w*)\s*\{{|\bvar\s+{re.escape(var)}\s+\*?((?:\w+\.)?\w+)", body)
            if m:
                return (m.group(1) or m.group(2)).split(".")[-1]
        elif var not in d.params:       # a closure: a typed parameter of the function it is written in
            for i in self.by_file.get(d.file, ()):
                o = self.defs[i]
                if o.start < d.start and d.end <= o.end and var in o.params and o.ptypes[o.params.index(var)]:
                    return o.ptypes[o.params.index(var)]
        return fo.vars.get(var, "")

    def calls(self, d: Def) -> list[tuple[str, str, int]]:
        """(receiver, name, char offset) of each call in the definition's text; receiver '' (none), 'new:T', 'type:T',
        a variable or module name, or '?' (a call result)."""
        fo = self.files[d.file]
        s = fo.bare
        out = []
        for m in re.finditer(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\s*\(", s[d.start:d.end]):
            name = m.group(1)
            pos = d.start + m.start()
            j = pos - 1
            while j > d.start and s[j] in " \t\r\n":
                j -= 1
            if name in KW[fo.lang] and s[j] != ".":
                continue
            if s[j] == ".":
                k = j - 1
                while k > d.start and s[k] in " \t\r\n":
                    k -= 1
                if s[k] == ")":
                    open_ = _match_open(s, k)
                    nm = re.search(r"\bnew\s+([\w.]+)\s*(?:<[^<>]*>)?\s*$", s[max(0, open_ - 80):open_]) if open_ > 0 else None
                    out.append((f"new:{nm.group(1).split('.')[-1]}" if nm else "?", name, pos))
                else:
                    r = re.search(r"([A-Za-z_$][\w$]*)\s*$", s[max(0, k - 80):k + 1])
                    recv = r.group(1) if r else "?"
                    if r and fo.lang == "js":       # `a.b.m()`: a property of a property, not a variable of this scope
                        head = s[max(0, k - 80):k + 1][:r.start()].rstrip()
                        if head.endswith(".") and not re.search(r"(?<![\w$])(?:this|self)\s*\.$", head):
                            recv = "chain:" + recv
                    out.append((recv, name, pos))
            elif re.search(r"\bnew\s*$", s[max(0, j - 4):j + 1]):
                out.append(("new", name, pos))
            else:
                out.append(("", name, pos))
        for m in re.finditer(r"::\s*(\w+)", s[d.start:d.end]):
            out.append(("", m.group(1), d.start + m.start()))
        if fo.lang == "go":
            for m in re.finditer(r"\.\s*([A-Z]\w*)\b(?!\s*\()", s[d.start:d.end]):
                if m.group(1) in self.keys:
                    out.append(("key", m.group(1), d.start + m.start()))
        return out

    def targets(self, d: Def, recv: str, name: str) -> list[Def]:
        if recv.startswith("chain:"):       # JS `x.field.m()`: followed only when the field's type is known
            recv = recv[6:]
            if not self.var_type(d, recv):
                return []
        cands = [self.defs[i] for i in self.by_name.get(name, ())]
        if recv == "new" and self.files[d.file].lang == "js":      # `new T(...)` runs T's constructor and its base's
            return [c for c in cands if _last(c.owner) == name] + [
                self.defs[i] for i in self.by_name.get("constructor", ())
                if _last(self.defs[i].owner) == name or name in self.impl.get(_last(self.defs[i].owner), ())]
        if not cands and recv != "key":
            return []
        fo = self.files[d.file]
        if recv == "key":
            out = []
            for f, pos in self.keys.get(name, ()):
                fk = self.files[f]
                end = fk.bare.find("\n", pos)
                seg = fk.bare[pos:end if end > 0 else len(fk.bare)]
                for m in re.finditer(r"(?<![\w$.])([A-Za-z_]\w*)\s*\(", seg):
                    out += [self.defs[i] for i in self.by_name.get(m.group(1), ()) if self.defs[i].file in self.pkg_files(f)]
            return out
        if recv.startswith("new:"):
            t = recv[4:]
            return [c for c in cands if _last(c.owner) == t or c.owner in self.impl.get(t, ())]
        if recv == "new":
            return [c for c in cands if _last(c.owner) == name]
        if recv in ("", "this", "self", "super"):
            same = [c for c in cands if c.owner and c.owner == d.owner]
            if same:
                return same
            here = [c for c in cands if c.file == d.file]
            if here:
                return here
            if fo.lang == "go":
                pk = [c for c in cands if c.file in self.pkg_files(d.file)]
                if pk:
                    return pk
            return cands if len(cands) <= self.max_defs else []
        if recv == "?":
            return cands if len(cands) <= min(2, self.max_defs) else []
        if fo.lang == "js" and recv in fo.modules:
            want = os.path.normpath(os.path.join(os.path.dirname(d.file), fo.modules[recv]))
            mod = [c for c in cands if os.path.splitext(c.file)[0] in (want, os.path.join(want, "index"))]
            return mod
        if fo.lang == "go" and recv in self.pkg and recv not in fo.vars and not self.var_type(d, recv):
            return [c for c in cands if c.file in self.pkg[recv] and not c.owner]
        t = self.var_type(d, recv) or (recv if recv[:1].isupper() else "")
        if t:
            typed = [c for c in cands if _last(c.owner) == t or c.owner in self.impl.get(t, ())]
            if typed or fo.lang == "java":
                return typed
            if fo.lang == "go":      # an interface: the methods of that name (Go types implement it without saying so)
                methods = [c for c in cands if c.owner]
                return methods if len(methods) <= 2 * self.max_defs else []
            if fo.lang == "js" and self.declared.get(t) not in ("const", "let", "var", "function", "namespace"):
                # a type the repository does not declare (a library's), an interface no class implements (a function
                # field: the caller passes the function in), or a class: its own and its bases' methods only
                sup, seen = self.base.get(t), {t}
                while sup and sup not in seen:
                    seen.add(sup)
                    own = [c for c in cands if _last(c.owner) == sup]
                    if own:
                        return own
                    sup = self.base.get(sup)
                return []
        return cands if len(cands) <= self.max_defs else []

    def pkg_files(self, f: str) -> set[str]:
        d = os.path.dirname(f)
        return self.pkg.get(os.path.basename(d) if d else "", {f})

    def walk(self, start: list[Def]) -> dict[int, int]:
        """Definitions reached from `start`: id -> the id it was reached from (-1 for a start)."""
        parent = {d.id: -1 for d in start}
        todo = deque((d, 0) for d in start)
        while todo:
            d, depth = todo.popleft()
            if depth >= self.depth:
                continue
            for recv, name, _ in self.calls(d):
                for t in self.targets(d, recv, name):
                    if t.id not in parent:
                        parent[t.id] = d.id
                        todo.append((t, depth + 1))
            for i in self.by_file.get(d.file, ()):     # anonymous functions written inside a reached definition
                n = self.defs[i]
                if not n.name and d.start < n.start < d.end and n.id not in parent:
                    parent[n.id] = d.id
                    todo.append((n, depth))
        return parent

    def path(self, parent: dict[int, int], did: int) -> list[Def]:
        out = []
        while did >= 0 and len(out) < 30:
            out.append(self.defs[did])
            did = parent.get(did, -1)
        return list(reversed(out))

    def reached_by(self, parent: dict[int, int], file: str, line: int) -> int | None:
        """The reached definition a line runs in, if any (an anonymous function counts as the one it is written in)."""
        for d in self.chain(file, line):
            if d.id in parent:
                return d.id
        return None


def _last(owner: str) -> str:
    return owner.rsplit(".", 1)[-1]


def _match_open(s: str, close: int) -> int:
    depth = 0
    for j in range(close, -1, -1):
        if s[j] == ")":
            depth += 1
        elif s[j] == "(":
            depth -= 1
            if depth == 0:
                return j
    return -1


def _go_body(s: str, i: int) -> int:
    """The `{` opening a Go function body after its parameters (return types may hold `interface{}`)."""
    depth = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "{" and depth == 0:
            if re.search(r"\b(?:interface|struct)\s*$", s[max(0, i - 12):i]):
                i = match_close(s, i, "{", "}")
                if i < 0:
                    return -1
            else:
                return i
        elif c == "\n" and depth == 0 and not s[max(0, i - 2):i].strip().endswith((",", "(")):
            return -1
        i += 1
    return -1


def _params(text: str, lang: str) -> tuple[list[str], list[str]]:
    names, types = [], []
    depth, cur, parts = 0, [], []
    for c in text:
        if c in "<([{":
            depth += 1
        elif c in ">)]}":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if "".join(cur).strip():
        parts.append("".join(cur))
    for p in parts:
        p = re.sub(r"@\w+(?:\([^)]*\))?", "", p).strip()
        p = re.sub(r"=.*$", "", p).strip()
        if not p:
            continue
        if lang == "java":
            m = re.match(r"(?:final\s+)?([\w.]+)(?:<.*>)?(?:\[\]|\.\.\.)?\s+(\w+)$", p)
            if m:
                names.append(m.group(2))
                types.append(m.group(1).split(".")[-1])
        elif lang == "go":
            bits = p.split()
            names.append(bits[0])
            types.append(re.sub(r"^[\*\[\]\.]+", "", bits[-1]).split(".")[-1] if len(bits) > 1 else "")
        else:
            m = re.match(r"(?:(?:private|public|protected|readonly|override)\s+)*(?:\.\.\.)?\s*([\w$]+)\s*\??(?::\s*([\w.]+))?", p)
            if m:
                names.append(m.group(1))
                types.append((m.group(2) or "").split(".")[-1])
    if lang == "go":      # `a, b string`: a name without a type takes the next one's
        for i in range(len(types) - 2, -1, -1):
            if not types[i]:
                types[i] = types[i + 1]
    return names, types
