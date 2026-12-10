"""Rows inserted through a ClickHouse client's insert call, where no SQL text names the table (parsed, no model).

`client.insert(table, rows, column_names=[..])` and `insert_df` / `insert_arrow` (clickhouse-connect, Python) and
`client.insert("table")` / `insert::<Row>("table")` (the Rust clickhouse crate) name the table as an argument. The
argument is read when it is a literal, a constant (discover/workflow_starts.resolve), or an attribute of a settings
object whose keyword arguments in the same file give it (`SyncSource(ch_table=TOOL_TABLE)` -> `source.ch_table`: each
value is a table written). Only files that name ClickHouse. The writer is the function the call is in; entry points
are not traced from it (the text call graph does not read Python or Rust), so it counts as code no entry point runs.
Tables a query sends along with itself (ClickHouse external data) are marked `query_time`: they are not stores.
"""

from __future__ import annotations

import re

from ..discover import workflow_starts as ws
from .base import Source, note_engine
from .model import Map, at, norm_name

PY = re.compile(r"""\.(insert|insert_df|insert_arrow)\s*\(""")
RS = re.compile(r"""\.(?:insert|inserter)(?:::<[^>]*>)?\s*\(\s*(?=["A-Za-z_&])""")      # one argument: the table


EXTERNAL = [re.compile(r"""ExternalTable\s*\{\s*Name\s*:\s*"(\w+)\""""),
            re.compile(r"""\bconst\s+\w*EXTERNAL\w*\s*:\s*&(?:'static\s+)?str\s*=\s*"(\w+)\"""")]


def external_tables(m: Map, src: Source) -> int:
    """Tables a query sends along with itself (ClickHouse external data: `ExternalTable{Name: "x"}`, a constant named
    EXTERNAL..): not stores of the database. Marked `query_time` so no one asks who writes them."""
    names: set[str] = set()
    for f in src.code_files():
        if f.endswith((".go", ".rs")):
            t = "\n".join(src.lines(f))
            if "xternal" in t or "XTERNAL" in t:
                for rx in EXTERNAL:
                    names |= set(rx.findall(t))
    n = 0
    for s in m.of_type("store"):
        if s["name"] in names and (not s.get("at") or "definition" in (s.get("unknown") or [])):
            s["query_time"] = True
            n += 1
    return n


def apply(m: Map, src: Source) -> dict:
    ext = external_tables(m, src)
    got = _inserts(m, src)
    listed = listed_tables(m, src)
    return {**got, **({"external_tables": ext} if ext else {}), **({"listed_table_statements": listed} if listed else {})}


# -- statements built from a constant list of table names -------------------------------------------------------------

VERB = r"(?i)\b(INSERT\s+INTO|ALTER\s+TABLE|DELETE\s+FROM|UPDATE|TRUNCATE\s+TABLE|OPTIMIZE\s+TABLE|FROM|JOIN)\s+"
STMT = [re.compile(VERB + r"""["'`]\s*\+\s*([A-Za-z_][\w.]*)"""),                  # "DELETE FROM " + spec.name
        re.compile(VERB + r"""\$?\{\s*([A-Za-z_][\w.]*)\s*\}""")]                    # f"DELETE FROM {spec.name}", `${t}`
HOW = {"insert": "insert", "alter": "alter", "delete": "delete", "update": "update", "truncate": "truncate", "optimize": "optimize"}


def listed_tables(m: Map, src: Source) -> int:
    """A statement whose table is an element of a constant list (`for _, spec := range tables { .. "DELETE FROM " +
    spec.name }`, or a lookup that loops over the list) is read as one statement per listed table: the list's literal
    gives each element's field (or the element itself), as a literal or a constant."""
    files = [f for f in src.code_files() if f.endswith((".go", ".py", ".rs", ".ts", ".js"))]
    texts = {f: "\n".join(src.lines(f)) for f in files}
    texts = {f: t for f, t in texts.items() if re.search(VERB + r"""(?:["'`]\s*\+|\$?\{)""", t)}
    if not texts:
        return 0
    from collections import defaultdict as _dd
    all_texts: dict[str, str] = {}

    def text_of(f: str) -> str:
        if f not in all_texts:
            all_texts[f] = texts.get(f) or "\n".join(src.lines(f))
        return all_texts[f]
    by_lang = _dd(list)
    for f in files:
        by_lang[{"go": "go", "py": "python", "rs": "rust"}.get(f.rsplit(".", 1)[-1], "typescript")].append(f)
    index = ws.constants(src.root, dict(by_lang), {f: text_of(f) for f in files if "const" in text_of(f) or f.endswith(".py")})
    stores = {t["name"].lower(): t for t in m.of_type("store")}
    lists: dict[tuple[str, str], list[str]] = {}
    n = 0
    for f, text in texts.items():
        for rx in STMT:
            for s in rx.finditer(text):
                verb, expr = s.group(1).split()[0].lower(), s.group(2)
                root, _, field = expr.partition(".")
                pos = s.start()
                line = text.count("\n", 0, pos) + 1
                fn, first = src.enclosing(f, line)
                body = "\n".join(src.lines(f)[max(first - 1, 0):line]) if first else ""
                lst = _list_of(root, body, files, text_of)
                if not lst:
                    continue
                key = (lst, field)
                if key not in lists:
                    lists[key] = _listed(lst, field, f, files, text_of, index)
                names = lists[key]
                if not names:
                    continue
                n += 1
                for name in names:
                    sid = m.id("store", norm_name(name))
                    if name.lower() not in stores:
                        m.add({"id": sid, "type": "store", "kind": "table", "name": norm_name(name), "columns": [], "at": "",
                               "unknown": ["definition"], "found": "parsed"})
                        stores[name.lower()] = m.things[sid]
                    sid = stores[name.lower()]["id"]
                    if "clickhouse" in text.lower():
                        note_engine(m.things[sid], "clickhouse")
                    uid = m.id("unit", f"{f}#{fn or '?'}")
                    m.add({"id": uid, "type": "unit", "kind": "function", "name": fn or "", "at": at(f, first or line), "found": "parsed"})
                    write = verb in HOW
                    m.link({"type": "writes" if write else "reads", "from": uid, "to": sid, **({"how": HOW[verb]} if write else {}),
                            "at": at(f, line), "found": "parsed", "found_by": f"statement over the table list {lst}"})
    return n


def _list_of(root: str, body: str, files: list[str], text_of) -> str:
    """The constant list a statement's table variable runs over: a loop over it in the function, or a lookup whose
    body loops over it (`spec, ok := tableByName(t)`)."""
    r = re.escape(root)
    loop = re.search(r"\bfor\s+(?:_\s*,\s*|\w+\s*,\s*)?" + r + r"\s*(?::=\s*range|in|of)\s+&?([A-Za-z_][\w.]*)", body) or \
        re.search(r"\bfor\s*\(\s*(?:const|let|var)\s+" + r + r"\s+of\s+([A-Za-z_][\w.]*)", body)
    if loop:
        return loop.group(1).split(".")[-1] if not loop.group(1).endswith((".iter", ".items", ".values")) else loop.group(1).split(".")[-2]
    call = re.search(r"(?m)\b" + r + r"\s*(?:,\s*\w+\s*)?(?::=|=)\s*(?:self\.|\w+\.)?(\w+)\s*\(", body)
    if not call:
        return ""
    fn = call.group(1)
    for f in files:
        t = text_of(f)
        d = re.search(r"(?m)^\s*(?:func\s+(?:\([^)]*\)\s*)?|def\s+|fn\s+|(?:export\s+)?function\s+)" + re.escape(fn) + r"\s*\(", t)
        if d:
            nxt = re.search(r"(?m)^(?:func|def|fn|function|class)\b|^\}", t[d.end():])
            fbody = t[d.end(): d.end() + (nxt.start() + 2 if nxt else 3000)]
            loop = re.search(r"\bfor\s+(?:_\s*,\s*|\w+\s*,\s*)?(\w+)\s*(?::=\s*range|in|of)\s+&?([A-Za-z_][\w.]*)", fbody)
            # a lookup: it returns the element it found, not something built from the list
            if loop and re.search(r"\breturn\s+&?" + re.escape(loop.group(1)) + r"\b", fbody[loop.end():]):
                return loop.group(2).split(".")[-1]
            return ""
    return ""


def _listed(lst: str, field: str, here: str, files: list[str], text_of, index) -> list[str]:
    """Table names of a constant list's literal: each element's `field` (`name: X`, `name=X`, `"name": X`), or each
    element; literals and constants only."""
    from ..discover.outbound import _args
    for f in [here] + [x for x in files if x != here]:
        t = text_of(f)
        d = re.search(r"(?m)^\s*(?:(?:var|const|let|static|pub|export)\s+)*" + re.escape(lst)
                      + r"\b\s*(?::[^=\n]*)?(?::=|=)\s*&?(?:\[\][\w.]+\s*)?[\[{(]", t)
        if not d:
            continue
        opener = t[d.end() - 1]
        close = {"[": "]", "{": "}", "(": ")"}[opener]
        depth, i = 0, d.end() - 1
        while i < len(t):
            if t[i] == opener:
                depth += 1
            elif t[i] == close:
                depth -= 1
                if depth == 0:
                    break
            i += 1
        lit = t[d.end():i]
        if field:
            vals = [g.group(1) for g in re.finditer(r"""(?:\b|["'])""" + re.escape(field) + r"""["']?\s*[:=]\s*([^,\n}]+)""", lit)]
        else:
            vals = _args(lit + ")", 0)
        names = []
        for v in vals:
            r = ws.resolve(v.strip(), f, index)
            if r and re.fullmatch(r"[A-Za-z_][\w.]*", r) and r.split(".")[-1] not in names:
                names.append(r.split(".")[-1])
        return names
    return []


def _inserts(m: Map, src: Source) -> dict:
    files = [f for f in src.code_files() if f.endswith((".py", ".rs"))]
    texts = {}
    for f in files:
        t = "\n".join(src.lines(f))
        if "clickhouse" in t.lower() and ".insert" in t:
            texts[f] = t
    if not texts:
        return {}
    by_lang = {"python": [f for f in files if f.endswith(".py")], "rust": [f for f in files if f.endswith(".rs")]}
    index = ws.constants(src.root, by_lang, {f: "\n".join(src.lines(f)) for f in by_lang["python"] + by_lang["rust"]
                                             if "const" in "\n".join(src.lines(f)) or f.endswith(".py")})
    from ..discover.outbound import _args
    stores = {t["name"].lower(): t for t in m.of_type("store")}
    counts = {"inserts": 0, "tables": 0}
    fields = _ConfigFields(src, files)
    wrappers: dict[str, int] = {}       # function name -> index of the parameter it inserts into

    def add(names: list[str], f: str, line: int) -> None:
        fn, first_line = src.enclosing(f, line)
        for name in dict.fromkeys(n.split(".")[-1] for n in names if re.fullmatch(r"[\w.]+", n)):
            counts["inserts"] += 1
            sid = m.id("store", norm_name(name))
            if name.lower() not in stores:
                m.add({"id": sid, "type": "store", "kind": "table", "name": norm_name(name), "columns": [], "at": "",
                       "unknown": ["definition"], "found": "parsed"})
                stores[name.lower()] = m.things[sid]
                counts["tables"] += 1
            sid = stores[name.lower()]["id"]
            note_engine(m.things[sid], "clickhouse")
            uid = m.id("unit", f"{f}#{fn or '?'}")
            m.add({"id": uid, "type": "unit", "kind": "function", "name": fn or "", "at": at(f, first_line or line), "found": "parsed"})
            m.link({"type": "writes", "from": uid, "to": sid, "how": "insert", "at": at(f, line), "found": "parsed",
                    "found_by": "clickhouse insert call"})

    def names_of(expr: str, f: str, text: str, pos: int, depth: int = 0) -> list[str]:
        """Table names an argument stands for: a literal or constant, a settings object's field (its values in this file,
        else a config struct's field anywhere), a variable given one of those, a function returning config fields."""
        e = re.sub(r"\.(?:as_str|as_ref|clone|to_string|to_owned)\(\)$", "", expr.strip().lstrip("&").strip())
        v = ws.resolve(e, f, index)
        if v:
            return [v]
        a = re.fullmatch(r"(?:self\.)?[\w.]*?\.?(\w+)", e)
        if a and "." in e:
            got = []
            for kw in re.finditer(r"\b" + re.escape(a.group(1)) + r"\s*=\s*([^,)\n]+)", text):
                r = ws.resolve(kw.group(1).strip(), f, index)
                if r:
                    got.append(r)
            return got or fields.values(a.group(1))
        call = re.fullmatch(r"(?:self\.)?(\w+)\s*\(.*\)", e, re.S)
        if call:
            return fields.returned(call.group(1))
        if re.fullmatch(r"\w+", e) and depth < 3:
            fn, first = src.enclosing(f, text.count("\n", 0, pos) + 1)
            body = text[_pos_of_line(text, first):pos] if first else ""
            asg = list(re.finditer(r"\blet\s+(?:mut\s+)?" + re.escape(e) + r"\b[^=]*=\s*([^;]+);|^\s*" + re.escape(e) + r"\s*=\s*(.+)$", body, re.M))
            if asg:
                g = asg[-1]
                return names_of((g.group(1) or g.group(2)).strip(), f, text, pos, depth + 1)
        return []

    calls: list[tuple[str, str, int, str]] = []
    for f, text in texts.items():
        rx = PY if f.endswith(".py") else RS
        for c in rx.finditer(text):
            args = _args(text, c.end())
            recv = re.search(r"([\w()]+)\s*$", text[max(0, c.start() - 60):c.start()])
            client = bool(recv and re.search(r"(?i)client|clickhouse|\bch\b|_ch\b|conn", recv.group(1)))
            if f.endswith(".py") and (len(args) < 2 or not (client or any(a.startswith("column_names") for a in args))):
                continue
            if f.endswith(".rs") and (len(args) != 1 or not (client or "::<" in c.group(0))):
                continue        # a map's insert(key, value) is not a table
            calls.append((f, text, c.start(), args[0].strip()))
    for f, text, pos, first in calls:
        line = text.count("\n", 0, pos) + 1
        names = names_of(first, f, text, pos)
        if names:
            add(names, f, line)
            continue
        fn, first_line = src.enclosing(f, line)       # a wrapper: the table is one of its own parameters
        e = re.sub(r"\W.*$", "", first.lstrip("&").strip())
        params = _params(text, _pos_of_line(text, first_line)) if first_line else []
        if fn and e in params:
            wrappers[fn] = params.index(e)
        elif fn and first_line:     # `let t = helper(table)`: the parameter one step back
            body = text[_pos_of_line(text, first_line):pos]
            g = re.search(r"\blet\s+" + re.escape(e) + r"\b[^=]*=\s*\w+\(\s*&?(\w+)", body)
            if g and g.group(1) in params:
                wrappers[fn] = params.index(g.group(1))
    done: set[str] = set()
    for _ in range(4):          # a wrapper of a wrapper: the parameter passed on, up to four functions back
        todo = {w: k for w, k in wrappers.items() if w not in done}
        if not todo:
            break
        done |= set(todo)
        rxw = re.compile(r"(?<![\w.])(?:self\.|Self::)?(" + "|".join(re.escape(w) for w in todo) + r")\s*(?:::<[^>]*>)?\(")
        for f in files:
            text = "\n".join(src.lines(f))
            if not any(w in text for w in todo):
                continue
            for c in rxw.finditer(text):
                if re.search(r"\b(?:fn|def)\s+$", text[max(0, c.start() - 12):c.start()]):
                    continue        # the definition itself
                args = _args(text, c.end())
                k = todo[c.group(1)]
                if len(args) <= k:
                    continue
                line = text.count("\n", 0, c.start()) + 1
                names = names_of(args[k], f, text, c.start())
                if names:
                    add(names, f, line)
                    continue
                fn, first_line = src.enclosing(f, line)
                e = re.sub(r"\W.*$", "", args[k].strip().lstrip("&").strip())
                params = _params(text, _pos_of_line(text, first_line)) if first_line else []
                if fn and e in params and fn not in wrappers:
                    wrappers[fn] = params.index(e)
    return counts


def _pos_of_line(text: str, line: int) -> int:
    pos = 0
    for _ in range(max(line - 1, 0)):
        pos = text.find("\n", pos) + 1
        if pos <= 0:
            return len(text)
    return pos


def _params(text: str, pos: int) -> list[str]:
    """Parameter names of the function defined at pos (Rust `fn f(a: T, b: &str)`, Python `def f(self, a, b=1)`)."""
    m = re.search(r"\b(?:fn|def)\s+\w+\s*(?:<[^>]*>)?\s*\(", text[pos:pos + 400])
    if not m:
        return []
    from ..discover.outbound import _args
    out = []
    for a in _args(text, pos + m.end()):
        n = re.match(r"\s*(?:mut\s+)?&?\*{0,2}(\w+)", a)
        if n and n.group(1) not in ("self", "cls"):
            out.append(n.group(1))
    return out


class _ConfigFields:
    """Table names a configuration struct or settings object gives a field: `FIELD: format!("{db}.name")`,
    `FIELD: "name".to_string()`, `FIELD="name"` (Python keyword), anywhere in the repository's Rust and Python."""

    def __init__(self, src: Source, files: list[str]):
        self.src, self.files = src, files
        self._cache: dict[str, list[str]] = {}

    def values(self, field: str) -> list[str]:
        got = self._cache.get(field)
        if got is None:
            rx = re.compile(r"\b" + re.escape(field) + r"""\s*[:=]\s*(?:format!\(\s*|f)?["']([^"'\n]+)["']""")
            got = []
            for f in self.files:
                for line in self.src.lines(f):
                    for mm in rx.finditer(line):
                        v = re.sub(r"\{[^{}]*\}\.?", "", mm.group(1)).split(".")[-1]
                        if re.fullmatch(r"[A-Za-z_]\w*", v) and v not in got:
                            got.append(v)
            self._cache[field] = got
        return got

    def returned(self, fn: str) -> list[str]:
        """Table names a function returns: config fields named in its body (`Kind::A => self.tables.a.clone()`)."""
        out: list[str] = []
        for f in self.files:
            lines = self.src.lines(f)
            for i, line in enumerate(lines):
                if re.search(r"\b(?:fn|def)\s+" + re.escape(fn) + r"\b", line):
                    body = "\n".join(lines[i:i + 80])
                    end = re.search(r"\n(?:    |\t)?\}\s*\n|\n\S", body[1:])
                    body = body[: end.start() + 1] if end else body
                    for fm in re.finditer(r"\b\w*(?:tables?|config|cfg|settings|conf)\w*\.(\w+)\b", body, re.I):
                        for v in self.values(fm.group(1)):
                            if v not in out:
                                out.append(v)
        return out
