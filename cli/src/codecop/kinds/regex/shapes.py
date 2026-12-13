"""Call shapes around regexes that cost more than the patterns themselves: a table of patterns run one after another on
the same text (a required-literal prefilter, or the text folded once instead of a case-insensitive flag on each), and
one pattern per word built inside a loop (one alternation instead). Read from the code, never run.

A shape is a site like any other (discover traces it to its entry points); its `shape` names it and `members` carries
the patterns or words. Python (ast) and Go (tree-sitter) tables; Python word loops.
"""

from __future__ import annotations

import ast
import re

from ...discover.base import read_text
from .extract import (GO_MODES, PY_MODES, _compile_call, _go_fn, _go_str, _py_flags, _py_list, _py_module_consts, _py_str,
                      _re_aliases, _t, _walk, make, parser, trim)

TABLE_APIS = {"search", "match", "fullmatch", "finditer", "findall"}


def _site(rel, line, engine, api, members, *, symbol, name, use, shape, flags="", extra=None, language="python"):
    pat = members[0][0] if members else None
    s = make(rel, line, language, engine, pat, flags, api, symbol=symbol, compiled="once", source="table", name=name, use=use)
    s["shape"] = shape
    s["members"] = members
    s["text"] = f"{shape}|{engine}|{name}|{api}|{trim(use, 80)}"
    s.update(extra or {})
    return s


# --- Python ------------------------------------------------------------------------------------------------------------------

def _py_table(node, consts, mods, funcs) -> list | None:
    """[(pattern, flags, line, engine)] of a module-level collection of compiled patterns (a list, tuple or dict; an
    element may be a tuple holding one compile), or of pattern strings; None when it is something else."""
    if isinstance(node, ast.Dict):
        elts = list(node.values)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        elts = list(node.elts)
    else:
        return None
    out = []
    for e in elts:
        cc = _compile_call(e, mods, funcs)
        if cc is None and isinstance(e, ast.Tuple):
            cs = [x for x in (_compile_call(y, mods, funcs) for y in e.elts) if x]
            cc = cs[0] if len(cs) == 1 else None
        if cc is not None and cc[1].args:
            pat = _py_str(cc[1].args[0], consts)
            fl_node = cc[1].args[1] if len(cc[1].args) > 1 else next((k.value for k in cc[1].keywords if k.arg == "flags"), None)
            if pat is None:
                return None
            out.append((pat, _py_flags(fl_node, mods), getattr(e, "lineno", node.lineno), cc[0]))
        else:
            return None
    return out if len(out) >= 2 else None


class _Tables(ast.NodeVisitor):
    def __init__(self, rel, tree, mods, funcs, consts, out):
        self.rel, self.mods, self.funcs, self.consts, self.out = rel, mods, funcs, consts, out
        self.tables: dict[str, list] = {}
        self.table_line: dict[str, int] = {}
        for st in tree.body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)):
                tg = st.targets if isinstance(st, ast.Assign) else [st.target]
                val = st.value
                if val is None:
                    continue
                t = _py_table(val, consts, mods, funcs)
                for x in tg:
                    if isinstance(x, ast.Name) and t:
                        self.tables[x.id] = t
                        self.table_line[x.id] = st.lineno
        self.stack: list[str] = []

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _iter_table(self, it):
        """The table a loop iterates, and how its element is unpacked: NAME, NAME.items(), NAME.values()."""
        if isinstance(it, ast.Name) and it.id in self.tables:
            return it.id, "elts"
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and isinstance(it.func.value, ast.Name) \
                and it.func.value.id in self.tables and it.func.attr in ("items", "values") and not it.args:
            return it.func.value.id, it.func.attr
        return None, None

    def _uses(self, body_nodes, names: set) -> list:
        """Calls X.search(arg) / re.search(X, arg) on a loop element; [(api, arg node, call)]."""
        got = []
        for b in body_nodes:
            for n in ast.walk(b):
                if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                    continue
                f = n.func
                if f.attr in TABLE_APIS and isinstance(f.value, ast.Name) and f.value.id in names and n.args:
                    got.append((f.attr, n.args[0], n))
                elif f.attr in TABLE_APIS and isinstance(f.value, ast.Name) and f.value.id in self.mods and len(n.args) >= 2 \
                        and isinstance(n.args[0], ast.Name) and n.args[0].id in names:
                    got.append((f.attr, n.args[1], n))
        return got

    def _emit(self, node, target, it, body, kind):
        name, how = self._iter_table(it)
        if name is None:
            return
        names = {x.id for x in ast.walk(target) if isinstance(x, ast.Name)}
        uses = self._uses(body, names)
        if not uses:
            return
        api, arg, call = uses[0]
        if not isinstance(arg, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
            return
        arg_text = ast.unparse(arg)
        # the text must be the same for every pattern: not assigned in the loop body
        for b in body:
            for n in ast.walk(b):
                if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    tg = n.targets if isinstance(n, ast.Assign) else [n.target]
                    if any(ast.unparse(t) == arg_text for t in tg):
                        return
        members = [[p, f, line, eng] for p, f, line, eng in self.tables[name]]
        engines = {m[3] for m in members}
        if len(engines) != 1:
            return
        self.out.append(_site(self.rel, node.lineno, engines.pop(), api, members, symbol=".".join(self.stack), name=name,
                              use=f"{kind} over {name}: {ast.unparse(call)}", shape="table",
                              extra={"arg": trim(arg_text, 80), "def_line": self.table_line.get(name, node.lineno)}))

    def visit_For(self, node):
        self._emit(node, node.target, node.iter, node.body, "for")
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def _comp(self, node):
        if len(node.generators) == 1:
            g = node.generators[0]
            elt = node.elt if not isinstance(node, ast.DictComp) else node.value
            self._emit(node, g.target, g.iter, [elt] + list(g.ifs), "comprehension")
        self.generic_visit(node)

    visit_GeneratorExp = visit_ListComp = visit_SetComp = visit_DictComp = _comp


def _word_template(node, var: str, consts) -> tuple | None:
    """(pre, post) when the pattern argument is an f-string or a concatenation with the loop variable exactly once and
    constants around it: rf"\\b{w}\\b", r"\\b" + w + r"\\b"."""
    if isinstance(node, ast.JoinedStr):
        parts, at = [], None
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            elif isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name) and v.value.id == var and v.format_spec is None \
                    and v.conversion == -1 and at is None:
                at = len(parts)
                parts.append(None)
            else:
                s = _py_str(v.value, consts) if isinstance(v, ast.FormattedValue) and v.format_spec is None else None
                if s is None:
                    return None
                parts.append(s)
        if at is None:
            return None
        return "".join(parts[:at]), "".join(parts[at + 1:])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        flat = []

        def go(n):
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                go(n.left)
                go(n.right)
            else:
                flat.append(n)
        go(node)
        at = [i for i, x in enumerate(flat) if isinstance(x, ast.Name) and x.id == var]
        if len(at) != 1:
            return None
        pre = [_py_str(x, consts) for x in flat[:at[0]]]
        post = [_py_str(x, consts) for x in flat[at[0] + 1:]]
        if any(x is None for x in pre + post):
            return None
        return "".join(pre), "".join(post)
    return None


def _word_list(it, consts) -> list | None:
    """[(word, other)] of a loop over constant strings, or over constant pairs (a tuple of tuples, or dict.items())."""
    node = it
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr == "items" and not it.args:
        node = it.func.value
        if isinstance(node, ast.Name):
            return None
        if isinstance(node, ast.Dict):
            out = []
            for k, v in zip(node.keys, node.values):
                a, b = _py_str(k, consts), _py_str(v, consts)
                if a is None or b is None:
                    return None
                out.append((a, b))
            return out
        return None
    if isinstance(node, (ast.List, ast.Tuple)):
        out = []
        for e in node.elts:
            if isinstance(e, ast.Tuple) and len(e.elts) == 2:
                a, b = _py_str(e.elts[0], consts), _py_str(e.elts[1], consts)
                if a is None or b is None:
                    return None
                out.append((a, b))
            else:
                a = _py_str(e, consts)
                if a is None:
                    return None
                out.append((a, None))
        return out
    lst = _py_list(node, consts)
    return [(a, None) for a in lst] if lst else None


class _Words(ast.NodeVisitor):
    """for w in WORDS: s = re.sub(rf"\\b{w}\\b", repl, s)  /  if re.search(rf"\\b{w}\\b", s): ..."""

    def __init__(self, rel, mods, funcs, consts, out):
        self.rel, self.mods, self.funcs, self.consts, self.out = rel, mods, funcs, consts, out
        self.stack: list[str] = []

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_For(self, node):
        self.generic_visit(node)
        words = _word_list(node.iter, self.consts)
        if not words or len(words) < 2:
            return
        t = node.target
        if isinstance(t, ast.Name):
            wvar, rvar = t.id, None
        elif isinstance(t, ast.Tuple) and len(t.elts) == 2 and all(isinstance(x, ast.Name) for x in t.elts):
            wvar, rvar = t.elts[0].id, t.elts[1].id
            if any(b is None for _, b in words):
                return
        else:
            return
        for st in node.body:
            for n in ast.walk(st):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                        and n.func.value.id in self.mods and n.func.attr in ("sub", "search") and n.args):
                    continue
                tpl = _word_template(n.args[0], wvar, self.consts)
                if tpl is None:
                    continue
                api = n.func.attr
                fl_i = 3 if api == "sub" else 2
                fl_node = n.args[fl_i] if len(n.args) > fl_i else next((k.value for k in n.keywords if k.arg == "flags"), None)
                if any(k.arg == "count" for k in n.keywords) or api == "sub" and len(n.args) > 3 and fl_i != 3:
                    continue
                flags = _py_flags(fl_node, self.mods)
                if api == "sub":
                    if len(n.args) < 3:
                        continue
                    repl, text = n.args[1], n.args[2]
                    # the result must feed the next word: s = re.sub(..., s)
                    par = getattr(n, "_codecop_parent", None)
                    if not (isinstance(st, ast.Assign) and st.value is n and len(st.targets) == 1
                            and ast.unparse(st.targets[0]) == ast.unparse(text)):
                        continue
                    if isinstance(repl, ast.Name) and repl.id == rvar:
                        pairs = [[w, r] for w, r in words]
                    else:
                        r = _py_str(repl, self.consts)
                        if r is None:
                            continue
                        pairs = [[w, r] for w, _ in words]
                    kind = "sub"
                    arg = ast.unparse(text)
                    del par
                else:
                    if len(n.args) < 2:
                        continue
                    # one alternation answers only "does any word match": the search must be an `if` test and nothing else
                    # may read the word or the match (a group kept per word is not a yes or no)
                    in_pattern = {id(x) for x in ast.walk(n.args[0])}
                    if not (isinstance(st, ast.If) and any(x is n for x in ast.walk(st.test))) or any(
                            isinstance(x, ast.Name) and x.id == wvar and id(x) not in in_pattern for b in node.body for x in ast.walk(b)):
                        continue
                    pairs = [[w, None] for w, _ in words]
                    kind = "bool"
                    arg = ast.unparse(n.args[1])
                self.out.append(_site(self.rel, node.lineno, "python-regex" if n.func.value.id == "regex" else "python", api,
                                      [[w, r] for w, r in pairs], symbol=".".join(self.stack), name=wvar,
                                      use=f"for {wvar} in …: {ast.unparse(n)}", shape="words", flags=flags,
                                      extra={"pre": tpl[0], "post": tpl[1], "word_kind": kind, "end_line": node.end_lineno or node.lineno,
                                             "arg": trim(arg, 80)}))
                return

    visit_AsyncFor = visit_For


def _python_file(rel: str, text: str) -> list[dict]:
    """The shapes of one file: from its text alone."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    mods, funcs = _re_aliases(tree)
    if not mods and not funcs:
        return []
    out: list[dict] = []
    consts = _py_module_consts(tree, mods, funcs)
    _Tables(rel, tree, mods, funcs, consts, out).visit(tree)
    _Words(rel, mods, funcs, consts, out).visit(tree)
    return out


def python(root, files: list[str]) -> list[dict]:
    from ... import filecache
    out: list[dict] = []
    for rel in files:
        text = read_text(root / rel)
        if not text or "re" not in text or "import" not in text:
            continue
        out.extend(filecache.cached("regex.shapes.py", rel, text, lambda rel=rel, text=text: _python_file(rel, text)))
    return out


# --- Go -------------------------------------------------------------------------------------------------------------------

GO_TABLE_USE = re.compile(r"\b(\w+)(?:\.\w+)?\.(MatchString|FindString|FindStringIndex|FindStringSubmatch|FindStringSubmatchIndex|"
                          r"FindAllString|FindAllStringIndex|FindAllStringSubmatch|FindAllStringSubmatchIndex|Match|FindAllIndex)\(\s*([\w.\[\]]+)")


def go(root, files: list[str]) -> list[dict]:
    """for _, r := range RULES { r.re.MatchString(text) } over a package-level slice or map literal whose elements hold
    regexp.MustCompile(<constant>) (one per element)."""
    out: list[dict] = []
    for rel in files:
        src = read_text(root / rel)
        if not src or "regexp" not in src or "range" not in src:
            continue
        tree = parser("go").parse(src.encode())
        consts: dict[str, str] = {}
        tables: dict[str, list] = {}
        for n in _walk(tree.root_node):
            if n.type in ("const_spec", "var_spec") and n.parent is not None and (n.parent.type == "source_file" or n.parent.parent is not None
                                                                                  and n.parent.parent.type == "source_file"):
                names = list(n.children_by_field_name("name"))
                vals = n.child_by_field_name("value")
                if vals is None or not names:
                    continue
                for nm, v in zip(names, vals.named_children):
                    s = _go_str(v, consts)
                    if s is not None:
                        consts[_t(nm)] = s
                    elif v.type == "composite_literal":
                        pats = []
                        body = v.child_by_field_name("body")
                        for el in (body.named_children if body is not None else []):
                            calls = [c for c in _walk(el) if c.type == "call_expression"
                                     and _t(c.child_by_field_name("function")) in ("regexp.MustCompile", "regexp.MustCompilePOSIX")]
                            if len(calls) != 1:
                                pats = None
                                break
                            a = calls[0].child_by_field_name("arguments")
                            p = _go_str(a.named_children[0] if a is not None and a.named_children else None, consts)
                            if p is None:
                                pats = None
                                break
                            pats.append([p, "", calls[0].start_point[0] + 1, "go"])
                        if pats and len(pats) >= 2:
                            tables[_t(nm)] = pats
        if not tables:
            continue
        for n in _walk(tree.root_node):
            if n.type != "for_statement":
                continue
            rc = next((c for c in n.named_children if c.type == "range_clause"), None)
            if rc is None:
                continue
            right = rc.child_by_field_name("right")
            left = rc.child_by_field_name("left")
            name = _t(right)
            if name not in tables or left is None:
                continue
            var = _t(left).split(",")[-1].strip()
            body = n.child_by_field_name("body")
            m = None
            for u in GO_TABLE_USE.finditer(_t(body) if body is not None else ""):
                if u.group(1) == var:
                    m = u
                    break
            if m is None or m.group(2) not in GO_MODES:
                continue
            arg = m.group(3)
            if re.search(r"\b" + re.escape(arg.split(".")[0]) + r"\s*(?:=|:=)", _t(body)):
                continue
            fn, sym = _go_fn(n)
            out.append(_site(rel, n.start_point[0] + 1, "go", m.group(2), tables[name], symbol=sym, name=name,
                             use=f"range {name}: {m.group(0)})", shape="table", language="go",
                             extra={"arg": arg, "def_line": tables[name][0][2]}))
    return out


def sites(root, by_lang: dict) -> list[dict]:
    out = []
    if by_lang.get("python"):
        out += python(root, by_lang["python"])
    if by_lang.get("go"):
        out += go(root, by_lang["go"])
    return out


__all__ = ["sites", "python", "go", "PY_MODES"]
