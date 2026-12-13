"""The same read on every turn of a loop: shown not to take the loop's item, and proven by running it again.

`same_input` patterns (patterns.py) are held back by the loop benchmark (loopbench.qualify): checked by hand most were
wrong. This module opens one narrow case and nothing else.

Whether the item reaches the statement (`item_never_reaches`). discover/loops.py follows the item down the call path;
when, below the loop's own call, none of the names it follows is handed on, it says "not known" (the item may travel in a
field or a callback). Here the question is asked the other way round, from the statement up: the values the statement
takes (its call's arguments; a local is followed to what it was assigned from) are mapped through every hop to the
arguments the caller passes, up to the call in the loop's body. The item does not reach the statement when every one
of those ends in something the loop body does not assign: a literal, a constant or package name, a parameter or local of
the loop's function set before the loop, a receiver field the hops never assign. A name the code cannot place, a hop
whose function is defined more than once, a call that cannot be found, a destructured parameter: not known (None).

Which patterns qualify (`assess`), all of:
  - every hop resolved (the inventory's own `verified`, no hop that only names the function), and the item shown not
    to reach the statement (by discover or here);
  - none of patterns.py's doubts (a branch that runs it for one item, a return right after it);
  - no statement under the loop writes a table the member reads (`loop_writes`). When one does, the pattern stays
    "the same query every turn" with that reason (`loop_writes_what_it_reads`), never a proof: the next turn may have to
    see what this one wrote;
  - no memo between the turns in any hop (`sync.Once`, a cache decorator, a field tested for nil before it is loaded).

The proof (`Hook`, at `codecop bench`): the member's statement run `runs` times against once on the sandbox's data, with
the same parameters. Same rows every time shows nothing between the runs changed its answer there; the saving is (N - 1)
runs of it. N comes from what the code or data says, else the gain is shown per turn and at 10, 100 and 1,000 turns and
the member is "sized by assumption", never Fixed. The words and states are the loop benchmark's (no new labels).

When the member reads a table with no WHERE at all and a sibling read of that table in the same file filters by a tenant
or parent column, that is one evidence line (`sibling_read`). It makes no claim about which rows a caller may see.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

FILE = "hoist.json"
DEFAULTS = {"runs": 10, "max_depth": 4, "max_files": 4000}
SIZES_SHOWN = (10, 100, 1000)
EXT = {"go": (".go",), "ts": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"), "py": (".py",)}
SKIP_DIRS = {"node_modules", "vendor", ".git", "dist", "build", ".next", "__pycache__", "target", "testdata"}
KEYWORDS = {"return", "await", "async", "const", "let", "var", "new", "nil", "null", "undefined", "true", "false", "None", "True",
            "False", "this", "self", "func", "function", "if", "else", "for", "range", "in", "of", "not", "and", "or", "is",
            "typeof", "as", "go", "defer", "yield", "lambda", "make", "len", "cap", "append", "string", "int", "int64", "any",
            "interface", "struct", "map", "chan", "void", "delete", "instanceof", "satisfies"}
CTX = re.compile(r"^(?:ctx|context|c|cx|_ctx|reqCtx)$")
MEMO = re.compile(r"\bsync\.Once\b|\.Do\(\s*func\b|@(?:functools\.)?(?:lru_)?cache\b|@cached\b|\bmemoize\w*\(|\buseMemo\(|"
                  r"\bif\s+\w+\.\w+\s*!?=\s*nil\b|\bif\s*\(\s*!\s*this\.\w+\s*\)|\bif\s+(?:not\s+)?self\.\w+(?:\s+is\s+(?:not\s+)?None)?\s*:")
TENANT = re.compile(r"[\"`]?(\w*(?:company|tenant|org|organization|workspace|account|team|owner|project|parent|user)\w*)[\"`]?\s*(?:=|IN\b)", re.I)


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, int) and not isinstance(v, bool) and v > 0:
            out[k] = v
    return out


def _lang(rel: str) -> str:
    for lang, exts in EXT.items():
        if rel.endswith(exts):
            return lang
    return ""


def _strip(text: str) -> str:
    """Code with comments and string contents blanked; a template literal keeps its `${..}` parts."""
    def tpl(m):
        return " ".join(re.findall(r"\$\{([^}]*)\}", m.group(0))) or '""'
    text = re.sub(r"`(?:[^`\\]|\\.)*`", tpl, text)
    text = re.sub(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'", '""', text)
    return re.sub(r"//[^\n]*|#(?![\[!])[^\n]*", "", text)


def _args_of(text: str, start: int) -> list[str] | None:
    """Top-level arguments of the call whose `(` is at `start`; None when it does not close."""
    depth, cur, out = 0, [], []
    for ch in text[start:]:
        if ch in "([{":
            depth += 1
            if depth == 1:
                continue
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                out.append("".join(cur).strip())
                return [a for a in out if a]
        if depth == 1 and ch == ",":
            out.append("".join(cur).strip())
            cur = []
        elif depth >= 1:
            cur.append(ch)
    return None


def _names(expr: str) -> set[str]:
    """Identifiers an expression reads: not a member after `.`, not an object or struct key, not a function's name, not a
    keyword."""
    code = _strip(expr)
    out = set()
    for m in re.finditer(r"(?:(?<![\w$.])|(?<=\.\.\.))([A-Za-z_$][\w$]*)", code):     # `...x` spreads x: it is read
        name, after = m.group(1), code[m.end():]
        before = code[:m.start()].rstrip()
        if name in KEYWORDS:
            continue
        if re.match(r"\s*:(?![:=])", after) and before[-1:] in ("{", ","):
            continue            # a key of an object or struct literal
        if re.match(r"\s*\(", after):
            continue            # a function it calls (its arguments are read)
        out.add(name)
    return out


class Code:
    """Functions of the repository, found by name, with their parameters and body."""

    def __init__(self, root, cfg: dict):
        self.root = Path(root) if root else None
        self.cfg = cfg
        self._files: dict[str, list[str]] = {}
        self._by_lang: dict[str, list[str]] = {}
        self._found: dict[tuple, dict | None] = {}

    def lines(self, rel: str) -> list[str] | None:
        if self.root is None:
            return None
        if rel not in self._files:
            try:
                p = (self.root / rel).resolve()
                self._files[rel] = p.read_text(errors="replace").splitlines() if self.root.resolve() in p.parents else []
            except OSError:
                self._files[rel] = []
        return self._files[rel] or None

    def files(self, lang: str) -> list[str]:
        if lang not in self._by_lang:
            out = []
            if self.root is not None:
                for p in self.root.rglob("*"):
                    if len(out) >= self.cfg["max_files"]:
                        break
                    if p.suffix in EXT.get(lang, ()) and not (set(p.relative_to(self.root).parts[:-1]) & SKIP_DIRS) and p.is_file():
                        out.append(str(p.relative_to(self.root)))
            self._by_lang[lang] = out
        return self._by_lang[lang]

    @staticmethod
    def _def(symbol: str, lang: str) -> re.Pattern | None:
        sym = str(symbol or "")
        m = re.match(r"^\(\*?(\w+)\)\.(\w+)$", sym)
        recv, name = (m.group(1), m.group(2)) if m else ("", re.split(r"[.:]", sym)[-1])
        if not re.fullmatch(r"[\w$]+", name or ""):
            return None
        n = re.escape(name)
        if lang == "go":
            r = rf"\(\s*\w*\s*\*?\s*{re.escape(recv)}\b[^)]*\)\s*" if recv else ""
            return re.compile(rf"^func\s+{r}{n}\s*(?:\[[^\]]*\])?\(")
        if lang == "py":
            return re.compile(rf"^\s*(?:async\s+)?def\s+{n}\s*\(")
        return re.compile(rf"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*{n}\s*[<(]|"
                          rf"^\s*(?:export\s+)?(?:const|let|var)\s+{n}\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\(|\w+\s*=>)|"
                          rf"^\s*(?:(?:public|private|protected|static|async|readonly|override)\s+)*{n}\s*(?:<[^>]*>)?\([^;]*\)\s*(?::[^{{;]+)?\{{\s*$")

    def find(self, symbol: str, lang: str, prefer: str = "") -> dict | None:
        """{file, start, end (0-based lines), params: [[names] per position], variadic, recv, text}; None when it is not
        found once (defined in several places, or nowhere)."""
        key = (symbol, lang, prefer)
        if key not in self._found:
            self._found[key] = self._find(symbol, lang, prefer)
        return self._found[key]

    def _find(self, symbol: str, lang: str, prefer: str = "") -> dict | None:
        pat = self._def(symbol, lang)
        if pat is None:
            return None
        hits = []
        m = re.match(r"^\(\*?(\w+)\)\.(\w+)$", str(symbol or ""))
        name = m.group(2) if m else re.split(r"[.:]", str(symbol or ""))[-1]       # the name `_def` wrote into the pattern
        for rel in ([prefer] if prefer else []) + [f for f in self.files(lang) if f != prefer]:
            ls = self.lines(rel) or []
            hits += [(rel, i) for i, t in enumerate(ls) if name in t and pat.search(t)]     # a line without the name cannot match
            if prefer and rel == prefer and hits:
                break               # a symbol of the statement's own file is that one
        if len(hits) != 1:
            return None
        rel, i = hits[0]
        ls = self.lines(rel) or []
        end = _body_end(ls, i, lang)
        if end is None:
            return None
        head = "\n".join(ls[i:min(len(ls), i + 30)])
        name = re.split(r"[.:]", str(symbol))[-1]
        recv = ""
        if lang == "go":
            rm = re.match(r"^func\s+\(\s*(\w+)\s", head)
            recv = rm.group(1) if rm else ""
        at = re.search(rf"\b{re.escape(name)}\s*(?:\[[^\]]*\]|<[^>]*>)?\s*(?:=\s*(?:async\s+)?(?:function\s*\w*)?\s*)?(?::[^=(]+=\s*(?:async\s*)?)?\(", head)
        if at is None:
            return None
        raw = _args_of(head, at.end() - 1)
        if raw is None:
            return None
        params, variadic = [], False
        for piece in raw:
            piece = piece.strip()
            if lang == "py" and piece.split(":")[0].split("=")[0].strip() in ("self", "cls", "/", "*"):
                continue
            if piece.startswith(("{", "[")):
                return None         # a destructured parameter: not followed
            if "..." in piece or piece.startswith("*"):
                variadic = True
            nm = re.match(r"\s*(?:\.\.\.|\*\*?)?\s*(?:readonly\s+|public\s+|private\s+|protected\s+)?([A-Za-z_$][\w$]*)", piece)
            params.append([nm.group(1)] if nm else [])
        if lang == "go":            # `a, b string`: each name is a position of its own already
            params = [p for p in params if p]
        return {"file": rel, "start": i, "end": end, "params": params, "variadic": variadic, "recv": recv,
                "text": "\n".join(ls[i:end + 1])}


def _body_end(ls: list[str], i: int, lang: str) -> int | None:
    if lang == "py":
        ind = len(ls[i]) - len(ls[i].lstrip())
        j = i + 1
        while j < len(ls) and (not ls[j].strip() or len(ls[j]) - len(ls[j].lstrip()) > ind):
            j += 1
        return j - 1
    depth, opened = 0, False
    for k in range(i, min(len(ls), i + 3000)):
        for ch in _strip(ls[k]):
            if ch == "{":
                depth, opened = depth + 1, True
            elif ch == "}":
                depth -= 1
        if opened and depth <= 0:
            return k
    return None


def _assignments(body: str, name: str) -> list[str] | None:
    """What a local is assigned from in a function's text (the rest of each assigning statement); None when the name
    is not assigned there."""
    n = re.escape(name)
    pat = re.compile(rf"(?:^|[\s;(])(?:const|let|var)\s+(?:\{{[^}}]*\b{n}\b[^}}]*\}}|\[[^\]]*\b{n}\b[^\]]*\]|{n}\b)\s*(?::[^=\n]+)?=(?!=)|"
                     rf"(?:^|[\s;(,])(?:[\w$]+\s*,\s*)*{n}(?:\s*,\s*[\w$]+)*\s*(?::=|(?<![=!<>+\-*/%&|^])=(?!=))|"
                     rf"\bfor\s+(?:[\w$]+\s*,\s*)?{n}\s*(?:,\s*[\w$]+\s*)?:=\s*range\b|"
                     rf"\bfor\s*\(\s*(?:const|let|var)\s+{n}\s+(?:of|in)\b|\bfor\s+(?:[\w$]+\s*,\s*)?{n}\s+in\b|"
                     rf"\bvar\s+{n}\b", re.M)
    out = []
    for m in pat.finditer(body):
        rest = body[m.end():]
        stop = re.search(r"\n(?!\s*[.+\-*/|&?:,)\]}])", rest)
        out.append(rest[:stop.start() if stop else len(rest)][:600])
    return out or None


def _place(names: set[str], fn: dict, lang: str, depth: int, seen: set[str]) -> tuple[set[str], bool]:
    """(parameters of `fn` the names come from, known): a local is followed to what it was assigned from; a receiver or
    `this`/`self` field is fixed when the function does not assign the receiver's fields; anything else is a constant, a
    package or a module name. Not known: a local followed too deep."""
    params = {n for ps in fn["params"] for n in ps}
    body = _strip(fn["text"])
    need, ok = set(), True
    for n in names:
        if n in seen or CTX.match(n) and n in params:
            continue
        seen.add(n)
        if n in params:
            need.add(n)
            continue
        if n == fn.get("recv"):
            continue
        if re.search(rf"&\s*{re.escape(n)}\b|\b{re.escape(n)}\s*\.\s*(?:push|append|add|update|set|extend)\s*\(", body):
            return set(), False     # filled in place (`Scan(&id)`, `xs.push(..)`): what it holds is not its assignment
        rhs = _assignments(body, n)
        if rhs is None:
            continue                # not a local: a constant, a package-level name, an import
        if all(not r.strip() or re.fullmatch(r"\s*[\w.*\[\]]+\s*", r) and re.search(rf"\bvar\s+{re.escape(n)}\b", body) for r in rhs) \
                and len(rhs) == 1:
            return set(), False     # declared with no value and never assigned here: set some other way
        if depth <= 0:
            return set(), False
        sub = set()
        for r in rhs:
            sub |= _names(r)
        got, ok2 = _place(sub, fn, lang, depth - 1, seen)
        if not ok2:
            return set(), False
        need |= got
    return need, ok


def _statement_text(lines: list[str], line: int) -> str:
    """The statement's call from its line on: what is assigned or returned is left out, the call is read to its last
    parenthesis."""
    text = "\n".join(lines[line - 1:line + 40])
    first = text.split("\n", 1)[0]
    m = re.match(r"^\s*(?:return\s+|(?:const|let|var)\s+[^=]+?=(?!=)\s*|[\w$\s,.*\[\]]+?(?::=|(?<![=!<>])=(?!=))\s*)", first)
    body = text[m.end():] if m else text
    p = body.find("(")
    if p < 0:
        return first
    depth = 0
    for k, ch in enumerate(body[p:], p):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0:
            return body[:k + 1]
    return body[:2000]


def _calls(text: str, callee: str) -> list[list[str]]:
    name = re.escape(re.split(r"[.:]", str(callee))[-1].replace("(*", "").replace(")", ""))
    out = []
    for m in re.finditer(rf"(?<![\w$])(?:\.\s*)?{name}\s*(?:<[^>()]*>)?\(", text):
        before = text[:m.start()].rstrip()
        if re.search(r"\b(?:func|function|def)\s*$", before):
            continue                # its own definition
        args = _args_of(text, m.end() - 1)
        if args is None:
            return []
        out.append(args)
    return out


def _arg_for(args: list[str], index: int, variadic: bool, nparams: int) -> list[str]:
    if index < len(args):
        return args[index:] if variadic and index == nparams - 1 else [args[index]]
    return []                       # not passed: the parameter's default


def item_never_reaches(root, site: dict, loop: dict, code: Code | None = None, cfg: dict | None = None) -> bool | None:
    """True when every value the member's statement takes is shown not to come from the loop's item or from anything the
    loop body assigns; False when one does; None when it cannot be told."""
    cfg = cfg or settings_of(None)
    code = code or Code(root, cfg)
    lang = _lang(str(site.get("file") or ""))
    path = [str(p) for p in loop.get("path") or []]
    hop = int(loop.get("hop") or 0)
    if not lang or root is None or hop < 1 or len(path) != hop + 1 or loop.get("verified") is False or loop.get("named_not_called_at_hop"):
        return None
    lines = code.lines(str(site["file"]))
    if not lines or not (1 <= int(site.get("line") or 0) <= len(lines)):
        return None
    fn = code.find(path[0], lang, prefer=str(site["file"]))
    if fn is None or not (fn["start"] < int(site["line"]) <= fn["end"] + 1):
        return None
    need, ok = _place(_names(_statement_text(lines, int(site["line"]))), fn, lang, cfg["max_depth"], set())
    if not ok:
        return None
    fields = re.compile(r"(?m)^\s*(?:this|self%s)\.[\w$.]+\s*(?:=|\+=|-=)(?!=)" % (("|" + re.escape(fn["recv"])) if fn.get("recv") else ""))
    if fields.search(_strip(fn["text"])):
        return None
    for k in range(1, hop):
        if not need:
            return True
        caller = code.find(path[k], lang)
        if caller is None:
            return None
        if re.search(r"(?m)^\s*(?:this|self%s)\.[\w$.]+\s*(?:=|\+=|-=)(?!=)" % (("|" + re.escape(caller["recv"])) if caller.get("recv") else ""),
                     _strip(caller["text"])):
            return None             # the hop sets its receiver's state: a later read may depend on it
        calls = _calls(_strip(caller["text"]), path[k - 1])
        if not calls:
            return None
        names: set[str] = set()
        for args in calls:
            for i, ps in enumerate(fn["params"]):
                if set(ps) & need:
                    for a in _arg_for(args, i, fn["variadic"] and i == len(fn["params"]) - 1, len(fn["params"])):
                        names |= _names(a)
        need, ok = _place(names, caller, lang, cfg["max_depth"], set())
        if not ok:
            return None
        fn = caller
    if not need:
        return True
    # the loop's own call: an argument the loop body assigns, or the item itself, reaches the statement
    got = _loop_text(code, loop)
    if got is None:
        return None
    body = _strip(got)
    calls = _calls(body, path[-2])
    if not calls:
        return None
    names = set()
    for args in calls:
        for i, ps in enumerate(fn["params"]):
            if set(ps) & need:
                for a in _arg_for(args, i, fn["variadic"] and i == len(fn["params"]) - 1, len(fn["params"])):
                    names |= _names(a)
    vars_ = {v for v in loop.get("vars") or [] if v and v != "_"}
    if names & vars_:
        return False
    for n in names:
        if _assignments("\n".join(body.splitlines()[1:]), n) is not None:
            return False            # set on each turn
        if re.search(rf"(?m)^\s*{re.escape(n)}\.[\w$.]+\s*(?:=|\+=|-=)(?!=)", body):
            return False            # a field of it is set on each turn
    return True


def _loop_text(code: Code, loop: dict) -> str | None:
    ls = code.lines(str(loop.get("file") or ""))
    line = int(loop.get("line") or 0)
    if not ls or not (1 <= line <= len(ls)):
        return None
    end = _body_end(ls, line - 1, _lang(str(loop.get("file"))))
    return "\n".join(ls[line - 1:end + 1]) if end is not None else None


# --------------------------------------------------------------------------- which patterns qualify

def _memo(body: str) -> bool:
    """A build-once guard or a cache between turns: MEMO, or one map both read (`.get(k)`) and filled (`.set(k, ..)`)."""
    if MEMO.search(body):
        return True
    got = {m.group(1) for m in re.finditer(r"\b([\w$]+)\.get\(", body)}
    return any(re.search(rf"\b{re.escape(g)}\.set\(", body) for g in got)


def sibling_read(site: dict, sites: list[dict]) -> dict | None:
    """A read of the member's table in the same file that filters by a tenant or parent column, when the member reads
    the table with no WHERE at all: {site_id, file, line, symbol, columns}."""
    sql = str(site.get("sql") or "")
    tables = {str(t).lower() for t in site.get("tables") or []}
    if not sql or re.search(r"\bWHERE\b", sql, re.I) or len(tables) != 1:
        return None
    same = lambda s: {str(t).lower() for t in s.get("tables") or []} == tables      # noqa: E731
    for s in sorted(sites, key=lambda s: not same(s)):      # a read of that table alone first
        if s is site or s.get("file") != site.get("file") or s.get("statement") != "select" or s.get("is_test"):
            continue
        if {str(t).lower() for t in s.get("tables") or []} & tables:
            where = re.split(r"\bWHERE\b", str(s.get("sql") or ""), 1, flags=re.I)
            cols = sorted({m.group(1) for m in TENANT.finditer(where[1])}) if len(where) == 2 else []
            if cols:
                return {"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol"), "columns": cols[:4]}
    return None


def assess(p: dict, sites_by_id: dict, code: Code | None) -> dict:
    """`hoist` of a same_input pattern: {qualifies, why_not?, members, sibling_read?}."""
    out: dict = {"qualifies": False}
    members = p.get("members") or []
    if p.get("kind") != "same_input" or not members:
        out["why_not"] = "not_same_input"
        return out
    sib = next((x for x in (sibling_read(sites_by_id.get(m["site_id"]) or {}, list(sites_by_id.values())) for m in members) if x), None)
    if sib:
        out["sibling_read"] = sib
    if p.get("loop_writes"):
        out.update(why_not="loop_writes_what_it_reads", tables=list(p["loop_writes"]))
        return out
    if not all(m.get("verified") is True and m.get("depends_on_loop_var") is False for m in members):
        out["why_not"] = "loop_not_traced"
        return out
    if not all((lp.get("verified", True) is not False) for lp in p.get("loops") or []):
        out["why_not"] = "loop_not_traced"
        return out
    if code is not None:
        head = [t.strip() for t in (code.lines(str((p.get("loops") or [{}])[0].get("file") or "")) or [])[:5] if t.strip()]
        if head and re.match(r"""^["']use client["'];?$""", head[0]):
            # a browser component's loop: each turn is a request to the server, which reads again for that request
            out["why_not"] = "loop_in_browser_code"
            return out
        loop = (p.get("loops") or [{}])[0]
        for m in members:
            # discover's "does not take the item" read again from the statement up: a member it reaches is not this case
            if item_never_reaches(code.root, sites_by_id.get(m["site_id"]) or {}, {**loop, "path": m.get("path") or [], "hop": m.get("hop")},
                                  code, code.cfg) is False:
                out.update(why_not="item_reaches", where=f"{m.get('file')}:{m.get('line')}")
                return out
        lang = _lang(str(members[0].get("file") or ""))
        for m in members:
            syms = [str(x) for x in m.get("path") or [m.get("symbol")] if x]
            syms += [x.split(".")[0] for x in syms if "." in x and not x.startswith("(")]     # `outer.inner`: the outer function too
            for sym in syms:
                fn = code.find(sym, lang)
                if fn is not None and _memo(_strip(fn["text"])):
                    out.update(why_not="memo_between_turns", where=f"{fn['file']}:{fn['start'] + 1}")
                    return out
    out["qualifies"] = True
    out["members"] = [m["site_id"] for m in members]
    return out


# --------------------------------------------------------------------------- the proof, at `codecop bench`

def prepare(patterns_doc: dict, rank: dict | None) -> list[dict]:
    """One plan per member of a qualifying pattern: its candidate's statement and parameters, or why it cannot run."""
    by_site = {}
    for c in (rank or {}).get("candidates") or []:
        for sid in [c.get("id")] + list((c.get("observed") or {}).get("places") or []):
            if sid and c.get("baseline_sql") and not isinstance(c.get("write"), dict):
                by_site.setdefault(str(sid), c)
    plans = []
    for p in patterns_doc.get("patterns") or []:
        h = p.get("hoist") or {}
        if not h.get("qualifies"):
            continue
        for i, m in enumerate(p.get("members") or []):
            plan = {"id": f"{p.get('id')}.{i + 1}", "fingerprint": p["fingerprint"], "pattern": p.get("id"), "site_id": m["site_id"],
                    "file": m.get("file"), "line": m.get("line"), "tables": m.get("tables") or []}
            c = by_site.get(str(m["site_id"]))
            if c is None:
                plan["skip"] = "loop_member_not_runnable"
            elif c.get("synthesized") and not c.get("params") or _runtime_left(c):
                plan["skip"] = "statement_known_at_run_time"
            else:
                plan.update(finding=c.get("finding"), sql=c["baseline_sql"], params=dict(c.get("params") or {}),
                            cand_tables=list(c.get("tables") or []))
            plans.append(plan)
    return plans


def _runtime_left(cand: dict) -> list[str]:
    """Parts of the statement only known at run time (loopbench.runtime_left): it cannot be run as it is."""
    from .loopbench import runtime_left
    try:
        return runtime_left(cand, None)
    except Exception:       # noqa: BLE001 -- a text the reader does not take is not runnable either
        return ["unreadable"]


class Hook:
    """bench's `after_scale` hook: each plan's statement run `runs` times against once, same rows, at every scale."""

    def __init__(self, plans: list[dict], settings: dict | None = None, log=lambda msg: None):
        self.plans, self.cfg, self.log = plans, settings_of(settings), log
        self.by_scale: dict[float, list[dict]] = {}

    def __call__(self, sb, tables, profile, fraction, findings=None):
        from . import loopbench
        loaded = {t["name"] for t in tables or [] if t.get("ok")}
        out = self.by_scale.setdefault(fraction, [])
        seen = {r["id"] for r in out}
        todo = [p for p in self.plans if not p.get("skip") and p["id"] not in seen and (findings is None or p.get("finding") in set(findings))]
        if todo:
            self.log(f"{len(todo)} loop member(s) run again on every turn: N runs against one, same rows")
        for p in todo:
            r = {"id": p["id"], "site_id": p["site_id"], "fingerprint": p["fingerprint"]}
            if any(t not in loaded for t in p.get("cand_tables") or []):
                r["skip"] = "sandbox_table_not_loaded"
                out.append(r)
                continue
            try:
                n = int(self.cfg["runs"])
                rows = loopbench.rows_many(sb, p["sql"], [p["params"]] * n)
                first = loopbench._bag(rows[0]) if rows else []
                r["runs"] = n
                r["same_rows_every_run"] = bool(rows) and all(loopbench._bag(x) == first for x in rows[1:])
                r["result_rows"] = len(rows[0]) if rows else 0
                t0 = time.monotonic()
                m = loopbench.measure_many(sb, p["sql"], [p["params"]] * n)
                r["wall_ms"] = round((time.monotonic() - t0) * 1000, 2)
                r["measured"] = {"ok": m.ok, "read_rows": m.read_rows, "read_bytes": m.read_bytes, "duration_ms": round(m.duration_ms, 3),
                                 **({"error": str(m.error)[:200]} if not m.ok else {})}
            except Exception as e:      # noqa: BLE001 -- one statement the sandbox refused is its own result
                r["skip"], r["error"] = "sandbox_could_not_run", f"{type(e).__name__}: {e}"[:300]
            out.append(r)
        return None

    def last(self) -> list[dict]:
        return self.by_scale[max(self.by_scale)] if self.by_scale else []


def member_outcome(plan: dict, r: dict | None) -> dict:
    """In the loop benchmark's words: sized by assumption at best (no count of the turns is read here), never Fixed."""
    from .loopbench import NEXT_STEP

    def done(state, reason, **ev):
        return {"state": state, "reason": reason, "next_step": NEXT_STEP.get(reason, "read_the_loop_by_hand"), **({"evidence": ev} if ev else {})}
    if plan.get("skip"):
        return done("not_judged", plan["skip"])
    if r is None:
        return done("not_judged", "bench_not_run")
    if r.get("skip"):
        return done("not_judged", r["skip"], **({"error": r["error"]} if r.get("error") else {}))
    if not r.get("result_rows"):
        return done("not_judged", "parameters_match_no_rows", runs=r.get("runs"))
    if not r.get("same_rows_every_run"):
        return done("not_judged", "sameness_not_shown", runs=r.get("runs"))
    m = r.get("measured") or {}
    per = (m.get("duration_ms") or 0) / max(int(r.get("runs") or 1), 1) if m.get("ok") else None
    worth = {"items_basis": "not known", "sized_by_assumption": True, "proof": "same_rows_every_run", "runs": r.get("runs"),
             "rows_per_run": r.get("result_rows")}
    if per is not None:
        worth.update(saved_per_item_ms=round(per, 4), saved_ms_at={str(n): round(per * (n - 1), 3) for n in SIZES_SHOWN},
                     read_rows_per_run=(m.get("read_rows") or 0) // max(int(r.get("runs") or 1), 1))
    return done("not_judged", "loop_sized_by_assumption", worth=worth)


def results_doc(patterns_doc: dict, plans: list[dict], results: list[dict]) -> dict:
    by_id = {r["id"]: r for r in results}
    out = []
    for p in patterns_doc.get("patterns") or []:
        mine = [x for x in plans if x["fingerprint"] == p["fingerprint"]]
        if not mine:
            continue
        members = [{"site_id": x["site_id"], "file": x.get("file"), "line": x.get("line"), "finding": x.get("finding"),
                    "result": by_id.get(x["id"]), "outcome": member_outcome(x, by_id.get(x["id"]))} for x in mine]
        # a member that did not repeat its rows speaks for the pattern; else the one that was run again (the others keep
        # their own reason, per member); else the first reason it could not run
        order = ("sameness_not_shown", "loop_sized_by_assumption", "sandbox_could_not_run", "parameters_match_no_rows",
                 "statement_known_at_run_time", "loop_member_not_runnable", "sandbox_table_not_loaded", "bench_not_run")
        best = min((m["outcome"] for m in members), key=lambda o: order.index(o["reason"]) if o["reason"] in order else len(order))
        best = {**best, "evidence": {**(best.get("evidence") or {}), "members_run_again": sum(
            1 for m in members if m["outcome"]["reason"] == "loop_sized_by_assumption"), "members": len(members)}}
        out.append({"fingerprint": p["fingerprint"], "id": p.get("id"), "members": members, "outcome": best})
    return {"schema_version": 1, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "patterns": out}


def save(out_dir, doc: dict) -> None:
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))


def load(out_dir) -> dict | None:
    f = Path(out_dir) / FILE
    try:
        return json.loads(f.read_text()) if f.exists() else None
    except (OSError, ValueError):
        return None


def merge(patterns_doc: dict, doc: dict | None) -> dict:
    """patterns.json: a qualifying same_input pattern's `batch` says what the proof found (or that it has not run); one
    that the loop's writes block keeps the loop benchmark's "held back" with that reason and the sibling read."""
    entries = {e["fingerprint"]: e for e in (doc or {}).get("patterns") or []}
    for p in patterns_doc.get("patterns") or []:
        h = p.get("hoist")
        if not h:
            continue
        b = p.setdefault("batch", {})
        if h.get("qualifies"):
            e = entries.get(p["fingerprint"])
            b.update(qualifies=True, members_qualifying=len(h.get("members") or []))
            b.pop("why_not", None)
            b["outcome"] = (e or {}).get("outcome") or {"state": "not_judged", "reason": "bench_not_run", "next_step": "run_codecop_bench"}
            if e:
                b["members"] = [{"site_id": m["site_id"], "file": m.get("file"), "line": m.get("line"),
                                 "state": m["outcome"]["state"], "reason": m["outcome"]["reason"],
                                 **({"sizing": m["outcome"]["evidence"]["worth"]} if (m["outcome"].get("evidence") or {}).get("worth") else {})}
                                for m in e["members"]]
        elif b.get("outcome"):
            ev = {k: h[k] for k in ("why_not", "tables", "sibling_read", "where") if h.get(k)}
            b["outcome"] = {**b["outcome"], "evidence": {**(b["outcome"].get("evidence") or {}), **ev}}
    return patterns_doc
