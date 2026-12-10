"""Server-rendered templates (Jinja, Django, Nunjucks, Twig style `{{ }}` / `{% %}`), parsed, no model.

- Which entry points show a template: the code line that names it as a string (`render_template("orders.html", ..)`),
  then the entries that reach that function; a template also shows where a template that extends, includes or
  imports it is shown.
- Arithmetic worked out in a template (`{{ (total / count)|round(2) }}`) is a value: a formula with its inputs
  (a macro's parameter and its default, a loop variable and what it loops over, a `set`), shown by those entries.
- A value of the code read in a template (`{% set due = g.order.due %}`) is shown there: reduce.py asks
  `refs` for the template lines.
"""

from __future__ import annotations

import os
import re

from .base import Source, entries_reaching
from .model import Map, at

EXTS = {".html", ".htm", ".j2", ".jinja", ".jinja2", ".njk", ".twig", ".xml", ".txt", ".jinja-html"}
SKIP = re.compile(r"(?:^|/)(?:node_modules|dist|build|vendor|static|public|coverage|\.next)/")
SEG_RX = re.compile(r"\{\{(.*?)\}\}|\{%-?(.*?)-?%\}", re.S)
USE_RX = re.compile(r"""\{%-?\s*(?:extends|include|import|from)\s+["']([^"']+)["']""")
MACRO_RX = re.compile(r"\{%-?\s*macro\s+(\w+)\s*\((.*?)\)\s*-?%\}")
FOR_RX = re.compile(r"\{%-?\s*for\s+\(?([\w\s,]+?)\)?\s+in\s+([^%]+?)(?:\s+if\s+[^%]*)?\s*-?%\}")
SET_RX = re.compile(r"\{%-?\s*set\s+(\w+)\s*=\s*(.+?)\s*-?%\}")
STR_RX = re.compile(r"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*\"""")
OP_RX = re.compile(r"[\w)\]]\s*[*/%]\s*[\w(]|[\w)\]]\s+[-+]\s+[\w(]")
NAME_RX = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
JINJA_WORDS = {"and", "or", "not", "in", "is", "if", "else", "true", "false", "none", "True", "False", "None", "loop"}


class Templates:
    def __init__(self, m: Map, inv: dict, src: Source):
        self.m, self.inv, self.src = m, inv, src
        self.files = [f for f in src.files if os.path.splitext(f)[1].lower() in EXTS and not SKIP.search(f)
                      and any("{{" in l or "{%" in l for l in src.lines(f)[:4000])]
        self.used_by: dict[str, set[str]] = {}         # template -> templates that extend, include or import it
        for f in self.files:
            for line in src.lines(f):
                for name in USE_RX.findall(line):
                    t = self.resolve(name)
                    if t and t != f:
                        self.used_by.setdefault(t, set()).add(f)
        self._entries: dict[str, set[str]] = {}

    def resolve(self, name: str) -> str:
        """A template named in code or another template -> its file (the longest path that ends with the name)."""
        hits = [f for f in self.files if f == name or f.endswith("/" + name)]
        return min(hits, key=len) if hits else ""

    def render_sites(self, tpl: str) -> list[tuple[str, int]]:
        """Code lines that name the template as a string."""
        keys = {tpl.split("templates/", 1)[-1], os.path.basename(tpl)}
        rx = re.compile("|".join(rf"""["'](?:[\w./-]*/)?{re.escape(k)}["']""" for k in keys))
        out = []
        for rel in self.src.code_files():
            for i, line in enumerate(self.src.lines(rel)):
                if rx.search(line):
                    out.append((rel, i + 1))
        return out

    def entries(self, tpl: str, seen: set | None = None) -> set[str]:
        """Entry points that show the template: those that render it, or a template that uses it."""
        if tpl in self._entries:
            return self._entries[tpl]
        seen = (seen or set()) | {tpl}
        out: set[str] = set()
        for rel, n in self.render_sites(tpl):
            fn, _ = self.src.enclosing(rel, n)
            if fn:
                out |= {eid for eid, _ in entries_reaching(self.m, self.inv, rel, fn, self.src)}
        for user in self.used_by.get(tpl, ()):
            if user not in seen:
                out |= self.entries(user, seen)
        self._entries[tpl] = out
        return out

    def refs(self, name: str) -> list[tuple[str, int]]:
        """Template lines that read `name` as a field or call it, inside `{{ }}` or `{% %}`; and the lines that read a
        render argument made of it (`render_template("t.html", stats=g.project.stats)`: `stats`, and `s.x` of
        `{% for s in stats %}`)."""
        rx = re.compile(rf"\.{re.escape(name)}\b|(?<![\w.]){re.escape(name)}\s*\(")
        out = []
        for f in self.files:
            for i, line in enumerate(self.src.lines(f)):
                if any(rx.search(STR_RX.sub(" ", a or b)) for a, b in SEG_RX.findall(line)):
                    out.append((f, i + 1))
        for tpl, arg in self.passed(name):
            lines = self.src.lines(tpl)
            names = {arg}
            for line in lines:
                for mm in FOR_RX.finditer(line):
                    if re.fullmatch(rf"{re.escape(arg)}(?:\.\w+\(\))?|{re.escape(arg)}\[[^\]]+\]", mm.group(2).strip()):
                        names |= {v.strip() for v in mm.group(1).split(",")}
            nrx = re.compile(r"(?<![\w.])(?:%s)\b" % "|".join(map(re.escape, sorted(names))))
            for i, line in enumerate(lines):
                if (tpl, i + 1) not in out and any(nrx.search(STR_RX.sub(" ", a or b)) for a, b in SEG_RX.findall(line)):
                    out.append((tpl, i + 1))
        return out

    def passed(self, name: str) -> list[tuple[str, str]]:
        """(template, argument) for each render call that passes something made of `name` by keyword."""
        if not hasattr(self, "_args"):
            self._args: list[tuple[str, str, str]] = []
            for tpl in self.files:
                for rel, n in self.render_sites(tpl):
                    lines = self.src.lines(rel)
                    call, depth = "", 0
                    for line in lines[n - 1:n + 40]:
                        call += line + "\n"
                        depth += line.count("(") - line.count(")")
                        if depth < 0 or (depth == 0 and "(" in call):
                            break
                    for k, v in re.findall(r"(?<![\w.])([A-Za-z_]\w*)\s*=\s*(?!=)([^,\n]+)", call):
                        self._args.append((tpl, k, v))
        rx = re.compile(rf"(?:\.|(?<![\w.])){re.escape(name)}\b")
        return list(dict.fromkeys((tpl, k) for tpl, k, v in self._args if rx.search(v)))


def _split_top(s: str, sep: str) -> list[str]:
    out, d, cur = [], 0, ""
    for ch in s:
        d += {"(": 1, "[": 1, ")": -1, "]": -1}.get(ch, 0)
        if ch == sep and d == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def _formulas(expr: str) -> list[str]:
    """Arithmetic in one `{{ }}` expression, with the filters applied to it: `(total / count)|round(2)` ->
    `round(total / count, 2)`."""
    holes: list[str] = []

    def keep(mm):
        holes.append(mm.group(0))
        return f"\x00{len(holes) - 1}\x00"
    s = STR_RX.sub(keep, expr)
    out = []
    i = 0
    while i < len(s):           # parenthesized groups holding an operator at their top level
        if s[i] == "(" and (i == 0 or not re.match(r"[\w\]]", s[i - 1])):
            d, j = 1, i + 1
            while j < len(s) and d:
                d += {"(": 1, ")": -1}.get(s[j], 0)
                j += 1
            inner = s[i + 1:j - 1]
            if OP_RX.search(inner) and len(_split_top(inner, "|")) == 1:
                out.append((inner, s[j:]))
            i = j
            continue
        i += 1
    if not out:
        head, *filters = _split_top(s, "|")
        if OP_RX.search(head) and "," not in head and not re.search(r"\b(?:if|else|for)\b", head):
            out.append((head, "|" + "|".join(filters) if filters else ""))
    res = []
    for inner, after in out:
        f = re.sub(r"\s*([*/%+-])\s*", r" \1 ", inner.strip())
        for flt in re.findall(r"^\s*\|\s*(\w+)(?:\(([^()]*)\))?", after) if after else []:
            f = f"{flt[0]}({f}{', ' + flt[1] if flt[1] else ''})"
        res.append(re.sub(r"\x00(\d+)\x00", lambda mm: holes[int(mm.group(1))], f))
    return res


def _inputs(src: Source, tpl: str, n: int, formula: str) -> list[dict]:
    """Where each name of a template formula comes from: a macro parameter (its default, else the arguments of the
    macro's calls), a loop variable (what it loops over), a `set` above it."""
    lines = src.lines(tpl)
    bare = re.sub(r"[A-Za-z_]\w*\s*\(", "(", STR_RX.sub(" ", formula))       # a filter applied is not an input
    names = [x for x in dict.fromkeys(NAME_RX.findall(bare)) if x.split(".")[0] not in JINJA_WORDS]
    out = []
    macro = None
    for i in range(n - 1, -1, -1):
        mm = MACRO_RX.search(lines[i])
        if mm:
            macro = (mm.group(1), [p.strip() for p in _split_top(mm.group(2), ",")], i + 1)
            break
        if re.search(r"\{%-?\s*endmacro", lines[i]) and i + 1 < n:
            break
    for name in names:
        root = name.split(".")[0]
        got = None
        if macro:
            for pos, p in enumerate(macro[1]):
                pn, _, default = p.partition("=")
                if pn.strip() != root:
                    continue
                calls = [(j + 1, c) for j, line in enumerate(lines) for c in re.findall(rf"(?<![\w.]){macro[0]}\(([^()]*(?:\([^()]*\))*[^()]*)\)", line)
                         if not MACRO_RX.search(line)]
                args = sorted({_split_top(c, ",")[pos].strip() for _, c in calls if len(_split_top(c, ",")) > pos and "=" not in _split_top(c, ",")[pos]})
                got = {"name": root, "from": default.strip() or ", ".join(args) or "argument", "at": at(tpl, macro[2])}
                if not default.strip() and calls:
                    loop = _loop_of(lines, calls[0][0], args[0] if args else root)
                    got = {"name": root, "from": loop[0] if loop else ", ".join(args), "at": at(tpl, loop[1] if loop else calls[0][0])}
        if got is None:
            loop = _loop_of(lines, n, root)
            if loop:
                got = {"name": root, "from": loop[0], "at": at(tpl, loop[1])}
        if got is None:
            for i in range(n - 1, -1, -1):
                mm = SET_RX.search(lines[i])
                if mm and mm.group(1) == root:
                    got = {"name": root, "from": mm.group(2).strip(), "at": at(tpl, i + 1)}
                    break
        out.append(got or {"name": root, "from": "template context", "at": at(tpl, n)})
    return list({d["name"]: d for d in out}.values())


def _loop_of(lines: list[str], n: int, var: str) -> tuple[str, int] | None:
    for i in range(n - 1, -1, -1):
        mm = FOR_RX.search(lines[i])
        if mm and var in [v.strip() for v in mm.group(1).split(",")]:
            return f"{mm.group(2).strip()} ({mm.group(1).strip()})", i + 1
    return None


def add(m: Map, inv: dict, src: Source) -> int:
    t = Templates(m, inv, src)
    src._templates = t          # reduce.py reads it to attach values read in templates
    n = 0
    for tpl in t.files:
        lines = src.lines(tpl)
        macro = ""
        for i, line in enumerate(lines):
            mm = MACRO_RX.search(line)
            if mm:
                macro = mm.group(1)
            if re.search(r"\{%-?\s*endmacro", line):
                macro = ""
            for a, _ in SEG_RX.findall(line):
                for formula in _formulas(a or ""):
                    name = macro or os.path.splitext(os.path.basename(tpl))[0]
                    vid = m.id("value", f"{tpl}#{name}")
                    k = 2
                    while vid in m.things:
                        vid = m.id("value", f"{tpl}#{name}.{k}")
                        k += 1
                    where = at(tpl, i + 1)
                    m.add({"id": vid, "type": "value", "kind": "money", "name": name, "name_at": where, "rung": 1, "at": where,
                           "found": "parsed", "template": True})
                    m.records.append({"form": "money", "of": vid, "rung": 1, "formula": formula, "at": where, "found": "parsed",
                                      "inputs": _inputs(src, tpl, i + 1, formula), "clauses": []})
                    for eid in sorted(t.entries(tpl)):
                        if eid in m.things:
                            logic = m.things[eid]["logic"]
                            if vid not in logic:
                                logic.append(vid)
                            m.link({"type": "renders", "from": eid, "to": vid, "at": where, "found": "parsed"})
                    n += 1
    return n


def of(src: Source) -> Templates | None:
    return getattr(src, "_templates", None)


# --- arithmetic a page shows: page scripts and JSX markup (parsed, no model) -------------------------------------------
# A page script writes a worked-out number into the page (`$('#total').text('$' + (sum + fee).toFixed(2))`,
# `el.textContent = a * b`); JSX markup shows one (`<td>{(share * 100).toFixed(0)}%</td>`). Each is a value of the page:
# a formula with its inputs, each input traced in the same script or component (a literal, a running sum, a response
# field of a call with a URL, an item of a loop, a prop).

DOM_WRITE = {"text", "html", "val", "append", "prepend"}
DOM_PROPS = {"textContent", "innerText", "innerHTML", "value"}
SCRIPT_RX = re.compile(r"<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)
ARITH = {"*", "/", "-", "+", "%"}
PAGE_SKIP = re.compile(r"(?:^|/)(?:node_modules|dist|build|vendor|coverage|\.next)/|\.min\.")


def _js():
    from .slice import parser
    return parser("tsx")


def _is_str(n) -> bool:
    return n.type in ("string", "template_string")


def _arith(n, t) -> bool:
    """The expression works a number out: arithmetic between non-strings, a rounding, a Math call."""
    for x in _walk_nodes(n):
        if x.type == "binary_expression":
            op = x.child_by_field_name("operator")
            l, r = x.child_by_field_name("left"), x.child_by_field_name("right")
            if op is not None and t(op) in ARITH and l is not None and r is not None and not _is_str(l) and not _is_str(r) \
                    and not (t(op) == "+" and (_has_str(l) or _has_str(r))):
                return True
        if x.type == "call_expression" and re.match(r"Math\.(?:round|floor|ceil|abs|min|max)$", t(x.child_by_field_name("function")) if x.child_by_field_name("function") is not None else ""):
            return True
    return False


def _has_str(n) -> bool:
    if _is_str(n):
        return True
    if n.type == "binary_expression":
        return any(_has_str(c) for c in (n.child_by_field_name("left"), n.child_by_field_name("right")) if c is not None)
    if n.type == "parenthesized_expression" and n.named_children:
        return _has_str(n.named_children[0])
    return False


def _walk_nodes(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _number_parts(n, t) -> list:
    """`'$' + x.toFixed(2) + ' each'` -> [x.toFixed(2)]: the parts of a string concatenation that are not text."""
    if n.type == "parenthesized_expression" and n.named_children and _has_str(n.named_children[0]):
        return _number_parts(n.named_children[0], t)
    if n.type == "binary_expression" and t(n.child_by_field_name("operator")) == "+" and _has_str(n):
        return [p for c in (n.child_by_field_name("left"), n.child_by_field_name("right")) if c is not None for p in _number_parts(c, t)]
    return [] if _is_str(n) else [n]


def _formula(text_: str) -> str:
    f = re.sub(r"\s+", " ", text_).strip()
    for _ in range(3):        # `(a + b).toFixed(2)` -> ROUND(a + b, 2); `Math.round(x)` -> ROUND(x)
        f = re.sub(r"\(([^()]*)\)\.toFixed\((\d*)\)", lambda mm: f"ROUND({mm.group(1)}, {mm.group(2) or 0})", f)
        f = re.sub(r"([\w$.\[\]]+)\.toFixed\((\d*)\)", lambda mm: f"ROUND({mm.group(1)}, {mm.group(2) or 0})", f)
    f = re.sub(r"Math\.(round|floor|ceil|abs|min|max)\(", lambda mm: mm.group(1).upper() + "(", f)
    return f


class _Script:
    """One script block (or a component file) with its offset in the file."""

    def __init__(self, rel: str, code: str, first_line: int):
        self.rel, self.code, self.first = rel, code.encode(), first_line
        self.tree = _js().parse(self.code)

    def t(self, n) -> str:
        return self.code[n.start_byte:n.end_byte].decode("utf-8", "replace") if n is not None else ""

    def line(self, n) -> int:
        return self.first + n.start_point[0]

    def end(self, n) -> int:
        return self.first + n.end_point[0]

    def where(self, n) -> str:
        return at(self.rel, self.line(n), self.end(n))

    def names(self, n) -> list[str]:
        out: dict[str, None] = {}
        for x in _walk_nodes(n):
            if x.type == "member_expression" and x.parent is not None and x.parent.type == "call_expression" \
                    and x.parent.child_by_field_name("function").id == x.id:
                o = x.child_by_field_name("object")         # `total.toFixed(2)`: total is read
                if o is not None and o.type == "identifier" and self.t(o) not in ("Math", "Number", "JSON", "console", "$"):
                    out[self.t(o)] = None
            elif x.type == "member_expression" and (x.parent is None or x.parent.type != "member_expression"):
                d = re.sub(r"\s+", "", self.t(x)).replace("?.", ".")
                if re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+", d) and d.split(".")[0] not in ("Math", "Number", "JSON", "console"):
                    out[".".join(d.split(".")[:2])] = None
            elif x.type == "identifier" and (x.parent is None or x.parent.type not in ("member_expression", "call_expression")
                                             or (x.parent.type == "call_expression" and x.parent.child_by_field_name("function").id != x.id)):
                if self.t(x) not in ("undefined", "Math", "Number", "String", "parseInt", "parseFloat"):
                    out[self.t(x)] = None
        return list(out)

    def origin(self, name: str, near) -> dict:
        """Where a name of a formula comes from, in this script: a literal or an expression set to it, a running sum
        (`t = t + x`, `t += x`), a parameter of a callback given to a call with a URL (a response field), an item of a
        loop over something."""
        root = name.split(".")[0]
        sets, acc, start = [], [], None
        for x in _walk_nodes(self.tree.root_node):
            if x.type == "variable_declarator" and self.t(x.child_by_field_name("name")) == root and x.child_by_field_name("value") is not None:
                sets.append((x, x.child_by_field_name("value")))
            elif x.type in ("assignment_expression", "augmented_assignment_expression") and self.t(x.child_by_field_name("left")) == root:
                right = x.child_by_field_name("right")
                op = self.t(x.child_by_field_name("operator")) if x.child_by_field_name("operator") is not None else "="
                rt = self.t(right)
                mm = re.fullmatch(rf"\s*{re.escape(root)}\s*([-+])\s*(.+)", rt, re.S) if op == "=" else None
                if (op in ("+=", "-=") or mm) and not _has_str(right):
                    acc.append((x, ("-" if (op == "-=" or (mm and mm.group(1) == "-")) else "") + (mm.group(2) if mm else rt)))
                else:
                    sets.append((x, right))
        if acc:
            init = [v for _, v in sets if re.fullmatch(r"0(?:\.0+)?", self.t(v).strip())]
            parts = " + ".join(re.sub(r"\s+", " ", e).strip() for _, e in acc)
            loop = self._loop_of(acc[0][0])
            conds = self.conds(acc[0][0])
            return {"name": root, "from": f"SUM({parts})" + (f" over {loop}" if loop else "") + (f" WHERE {' AND '.join(conds)}" if conds else "")
                    + (" from 0" if init else ""),
                    "at": self.where(acc[0][0]), "node": acc[0][0]}
        if len(sets) == 1:
            v = sets[0][1]
            return {"name": root, "from": _formula(self.t(v))[:160], "at": self.where(sets[0][0]), "node": sets[0][0]}
        cb = self._param_of(near, root)
        if cb:
            return {"name": root, "from": cb[0], "at": cb[1], "node": near}
        return {"name": root, "from": "page context" if not sets else "set in several places", "at": self.where(near), "node": near}

    def conds(self, n) -> list[str]:
        """The branches `n` is in, in SQL words, and the calls whose success callback holds it."""
        from .slice import cond_sql, negate
        out, child, p = [], n, n.parent
        while p is not None:
            if p.type == "if_statement":
                c = p.child_by_field_name("condition")
                cons = p.child_by_field_name("consequence")
                if c is not None:
                    out.insert(0, cond_sql(self.t(c)) if cons is not None and cons.id == child.id else negate(cond_sql(self.t(c))))
            elif p.type in ("function_expression", "arrow_function") and p.parent is not None and p.parent.type == "arguments":
                call = p.parent.parent
                fn = self.t(call.child_by_field_name("function"))
                args = list(p.parent.named_children)
                if re.search(r"(?:get|post|put|ajax|fetch|JSON|request)", fn, re.I) and args and args[0].id != p.id:
                    out.insert(0, f"{fn} {re.sub(r'\s+', ' ', self.t(args[0]))} succeeds")
            child, p = p, p.parent
        return out

    def _loop_of(self, n) -> str:
        p = n.parent
        while p is not None:
            if p.type in ("function_expression", "arrow_function") and p.parent is not None and p.parent.type == "arguments":
                call = p.parent.parent
                fn = self.t(call.child_by_field_name("function"))
                args = [a for a in p.parent.named_children]
                if re.search(r"(?:^|\.)(?:each|forEach|map)$", fn):
                    params = [self.t(i) for i in _walk_nodes(p.child_by_field_name("parameters") or p) if i.type == "identifier"]
                    what = self.t(args[0]) if fn.endswith("each") and args and args[0].id != p.id else re.sub(r"\.(?:forEach|map)$", "", fn)
                    return f"{params[-1] if params else 'item'} in {what}"
            p = p.parent
        return ""

    def _param_of(self, near, root: str) -> tuple[str, str] | None:
        p = near
        while p is not None:
            if p.type in ("function_expression", "arrow_function", "function_declaration"):
                params = [self.t(i) for i in _walk_nodes(p.child_by_field_name("parameters") or p.child_by_field_name("parameter") or p)
                          if i.type in ("identifier", "shorthand_property_identifier_pattern")] \
                    if (p.child_by_field_name("parameters") or p.child_by_field_name("parameter")) else []
                if root in params:
                    if p.parent is not None and p.parent.type == "arguments":
                        call = p.parent.parent
                        args = list(p.parent.named_children)
                        fn = self.t(call.child_by_field_name("function"))
                        url = next((a for a in args if a.id != p.id and _has_str(a)), None) or \
                            (args[0] if args and args[0].id != p.id and args[0].type in ("identifier", "member_expression") else None)
                        if url is not None and re.search(r"(?:get|post|put|ajax|fetch|load|JSON|request)", fn, re.I) and not re.search(r"(?:^|\.)(?:each|forEach|map)$", fn):
                            return "response of " + fn + " " + re.sub(r"\s+", " ", self.t(url)), self.where(call)
                        if re.search(r"(?:^|\.)(?:each|forEach|map)$", fn):
                            what = self.t(args[0]) if fn.endswith("each") and args and args[0].id != p.id else re.sub(r"\.(?:forEach|map)$", "", fn)
                            up = self._param_of(call.parent, what.split(".")[0]) if call.parent is not None else None
                            return f"each item of {what}" + (f" ({up[0]})" if up and up[0].startswith("response") else ""), self.where(call)
                    return "parameter", self.where(p)
            p = p.parent
        return None


def _target(s: _Script, call) -> str:
    """`$('#grandTotal').text(..)` -> grandTotal; `document.getElementById('x').textContent = ..` -> x."""
    obj = call
    for x in _walk_nodes(obj):
        if x.type == "string":
            mm = re.fullmatch(r"""['"][#.]?([\w-]+)['"]""", s.t(x))
            if mm:
                return mm.group(1)
    return ""


def _value(m: Map, s: _Script, name: str, expr, shown_by: list[str], kind: str) -> str:
    parts = _number_parts(expr, s.t)
    if not parts or not any(_arith(p, s.t) for p in parts) and not any(
            s.origin(nm, expr)["from"].startswith("SUM(") for p in parts for nm in s.names(p)):
        return ""
    formula = " || ".join(_formula(s.t(p)) for p in parts)
    vid = m.id("value", f"{s.rel}#{name}")
    k = 2
    while vid in m.things:
        vid = m.id("value", f"{s.rel}#{name}.{k}")
        k += 1
    where = s.where(expr)
    inputs = []
    seen = set()
    for p in parts:
        for nm in s.names(p):
            o = s.origin(nm, expr)
            if o["name"] in seen:
                continue
            seen.add(o["name"])
            near = o.pop("node")
            inputs.append(o)
            for nm2 in re.findall(r"[A-Za-z_$][\w$]*", o["from"]) if o["from"].startswith("SUM(") else []:
                if nm2 not in seen and nm2 not in ("SUM", "over", "in", "from") and re.search(rf"(?<![\w$.]){nm2}\.", o["from"]):
                    o2 = s.origin(nm2, near)
                    o2.pop("node")
                    if o2["from"] not in ("page context",):
                        seen.add(nm2)
                        inputs.append(o2)
    m.add({"id": vid, "type": "value", "kind": "money", "name": name, "name_at": where, "rung": 1, "at": where,
           "found": "parsed", kind: True})
    m.records.append({"form": "money", "of": vid, "rung": 1, "formula": formula, "at": where, "found": "parsed",
                      "inputs": inputs, "clauses": []})
    for eid in shown_by:
        if eid in m.things:
            logic = m.things[eid].setdefault("logic", [])
            if vid not in logic:
                logic.append(vid)
            m.link({"type": "renders", "from": eid, "to": vid, "at": where, "found": "parsed"})
    return vid


def _pages_of(m: Map, rel: str) -> list[str]:
    return [t["id"] for t in m.of_type("entry") if t.get("kind") == "page" and (t.get("at") or "").split(":")[0] == rel]


def page_values(m: Map, src: Source) -> dict:
    """Numbers a page works out in its own scripts or markup (after the pages are known)."""
    n_script = n_jsx = 0
    for rel in src.files:
        ext = os.path.splitext(rel)[1].lower()
        if PAGE_SKIP.search(rel) or (ext not in (".html", ".htm") and SKIP.search(rel)):
            continue
        if ext in (".html", ".htm"):
            text_ = "\n".join(src.lines(rel))
            if "<script" not in text_:
                continue
            for mm in SCRIPT_RX.finditer(text_):
                first = text_[:mm.start(1)].count("\n") + 1
                s = _Script(rel, mm.group(1), first)
                for x in _walk_nodes(s.tree.root_node):
                    expr, name = None, ""
                    if x.type == "call_expression":
                        fn = x.child_by_field_name("function")
                        args = x.child_by_field_name("arguments")
                        if fn is not None and fn.type == "member_expression" and s.t(fn.child_by_field_name("property")) in DOM_WRITE \
                                and args is not None and len(args.named_children) == 1 and len(s.t(args)) < 300:
                            expr, name = args.named_children[0], _target(s, fn.child_by_field_name("object"))
                    elif x.type == "assignment_expression":
                        left = x.child_by_field_name("left")
                        if left is not None and left.type == "member_expression" and s.t(left.child_by_field_name("property")) in DOM_PROPS:
                            expr, name = x.child_by_field_name("right"), _target(s, left.child_by_field_name("object"))
                    if expr is not None and name and _value(m, s, name, expr, _pages_of(m, rel), "script"):
                        n_script += 1
        elif ext in (".tsx", ".jsx") and "/test" not in rel and ".test." not in rel and ".stories." not in rel:
            s = _Script(rel, "\n".join(src.lines(rel)), 1)
            for x in _walk_nodes(s.tree.root_node):
                if x.type != "jsx_expression" or x.parent is None or x.parent.type not in ("jsx_element", "jsx_fragment"):
                    continue
                inner = x.named_children[0] if x.named_children else None
                if inner is None or not _arith(inner, s.t) or any(
                        y.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment", "arrow_function", "function_expression")
                        for y in _walk_nodes(inner)):
                    continue          # markup or a callback inside: a list or a branch of the page, not a number it shows
                comp = x.parent
                while comp is not None and comp.type not in ("function_declaration", "arrow_function", "function_expression"):
                    comp = comp.parent
                name = ""
                if comp is not None:
                    nm = comp.child_by_field_name("name") or (comp.parent.child_by_field_name("name") if comp.parent is not None and comp.parent.type == "variable_declarator" else None)
                    name = s.t(nm) if nm is not None else ""
                if _value(m, s, f"{name or 'markup'}@{s.line(x)}", inner, _pages_of(m, rel), "markup"):
                    n_jsx += 1
    return {"script": n_script, "markup": n_jsx}
