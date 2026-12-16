"""Regex call sites, per language CodeCop reads: Python (ast), TypeScript/JavaScript, Go, Java and Rust (tree-sitter).

A site is where a pattern is used on a string (the call the trace can place on a request path), with the pattern itself
(a literal, a constant, or built from literals and constants, resolved like SQL templates), its flags, the engine that
runs it, the API (match, search, find all, replace, split), how it is compiled (`once`: module level, a static, a lazy
global, `sync.Once`; `function`: on every call; `loop`: inside a loop), what flows in when that is cheap to tell, and a
length bound seen on the input before the call. A compiled pattern with no use in the repository is a site at its
definition. A table of patterns (a list or array compiled in one place) gives one site per pattern at its own line.
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

from ... import pywalk
from ...discover.base import read_text

# api -> the harness mode (what the call computes): match (anchored at the start), full, search (first match), all
# (every match), count (how many), bool (is there one)
PY_MODES = {"match": "match", "fullmatch": "full", "search": "search", "findall": "all", "finditer": "all", "sub": "all",
            "subn": "all", "split": "all", "compile": "search", "escape": None, "purge": None}
JS_MODES = {"test": "bool", "exec": "search", "match": "search", "matchAll": "all", "replace": "all", "replaceAll": "all",
            "split": "all", "search": "search", "literal": "search", "new": "search"}
GO_MODES = {"MatchString": "bool", "Match": "bool", "MatchReader": "bool", "FindString": "search", "Find": "search",
            "FindStringIndex": "search", "FindIndex": "search", "FindStringSubmatch": "search", "FindSubmatch": "search",
            "FindStringSubmatchIndex": "search", "FindAllString": "all", "FindAll": "all", "FindAllStringIndex": "all",
            "FindAllStringSubmatch": "all", "FindAllStringSubmatchIndex": "all", "FindAllSubmatch": "all", "ReplaceAllString": "all",
            "ReplaceAll": "all", "ReplaceAllStringFunc": "all", "ReplaceAllLiteralString": "all", "ReplaceAllFunc": "all", "Split": "all",
            "MustCompile": "search", "Compile": "search", "MustCompilePOSIX": "search", "CompilePOSIX": "search"}
JAVA_MODES = {"matches": "full", "find": "search", "lookingAt": "match", "replaceAll": "all", "replaceFirst": "search",
              "split": "all", "compile": "search", "results": "all", "matcher": "search"}
RUST_MODES = {"is_match": "bool", "find": "search", "find_iter": "all", "captures": "search", "captures_iter": "all",
              "replace": "search", "replace_all": "all", "replacen": "all", "split": "all", "splitn": "all", "shortest_match": "bool",
              "new": "search", "find_at": "search", "is_match_at": "bool", "captures_at": "search", "count": "count"}


def mode_of(language: str, api: str) -> str | None:
    table = {"python": PY_MODES, "typescript": JS_MODES, "go": GO_MODES, "java": JAVA_MODES, "rust": RUST_MODES}.get(language, {})
    return table.get(api, "search")


def trim(text: str, n: int = 100) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _no_surrogates(text: str) -> str:
    """A lone surrogate (a `\\ud800` escape decoded) written back as its escape: the same pattern, and valid UTF-8."""
    if not text or not any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        return text
    return "".join(f"\\u{ord(c):04x}" if 0xD800 <= ord(c) <= 0xDFFF else c for c in text)


def make(file: str, line: int, language: str, engine: str, pattern: str | None, flags: str, api: str, *, symbol: str = "",
         compiled: str = "once", in_loop: bool = False, source: str = "literal", def_line: int | None = None, def_file: str = "",
         arg: str = "", bound: dict | None = None, take: int | None = None, table: str = "", flows: str = "", name: str = "",
         end_line: int | None = None, use: str = "") -> dict:
    if pattern is not None:
        pattern = _no_surrogates(pattern)
    arg, use = _no_surrogates(arg), _no_surrogates(use)
    s = {"file": file, "line": int(line), "end_line": int(end_line or line), "language": language, "engine": engine,
         "pattern": pattern, "flags": flags, "api": api, "mode": mode_of(language, api), "symbol": symbol, "compiled": compiled,
         "in_loop": bool(in_loop), "source": source if pattern is not None else "built", "def_file": def_file or file,
         "def_line": int(def_line or line), "arg": trim(arg, 80), "name": name}
    if bound:
        s["bound"] = bound
    if take:
        s["take"] = int(take)
    if table:
        s["table"] = table
    if flows:
        s["flows"] = flows
    if use:
        s["use"] = trim(use, 160)
    # the id's text: the pattern and the call, so the same call keeps its id when lines move
    s["text"] = f"{engine}|{pattern if pattern is not None else '?'}|{flags}|{api}|{name}|{use and trim(use, 80)}"
    return s


# --- Python ---------------------------------------------------------------------------------------------------------------

PY_FLAG = {"I": "i", "IGNORECASE": "i", "M": "m", "MULTILINE": "m", "S": "s", "DOTALL": "s", "X": "x", "VERBOSE": "x",
           "A": "a", "ASCII": "a", "U": "", "UNICODE": ""}
RE_FUNCS = {"compile", "match", "fullmatch", "search", "findall", "finditer", "sub", "subn", "split"}
REQUEST_WORDS = re.compile(r"\b(request|req|body|payload|params|query|form|json|headers|prompt|message|messages|text|content|input|user_input)\b", re.I)


class _PyConsts:
    """Module-level names of one Python file: strings, lists of strings, ints, and compiled patterns."""

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.lists: dict[str, list[tuple[str, int]]] = {}
        self.ints: dict[str, int] = {}
        self.compiled: dict[str, dict] = {}     # name -> {pattern, flags, line, engine}


def _py_flags(node, aliases) -> str:
    out = ""
    if node is None:
        return out
    for x in ast.walk(node):
        if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id in aliases:
            out += PY_FLAG.get(x.attr, "")
        elif isinstance(x, ast.Name) and x.id in PY_FLAG and len(x.id) > 1:
            out += PY_FLAG.get(x.id, "")
    return "".join(sorted(set(out)))


def _py_str(node, consts: _PyConsts, depth: int = 0):
    """The string a node evaluates to when it is built from literals and module constants; None otherwise."""
    if depth > 8 or node is None:
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return node.value
        if isinstance(node.value, bytes):
            return node.value.decode("latin-1")
        return None
    if isinstance(node, ast.Name):
        return consts.strings.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _py_str(node.left, consts, depth + 1), _py_str(node.right, consts, depth + 1)
        return a + b if a is not None and b is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            elif isinstance(v, ast.FormattedValue) and v.format_spec is None:
                s = _py_str(v.value, consts, depth + 1)
                if s is None:
                    return None
                parts.append(s)
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        f = node.func
        if f.attr == "join" and len(node.args) == 1:
            sep = _py_str(f.value, consts, depth + 1)
            items = _py_list(node.args[0], consts, depth + 1)
            if sep is not None and items is not None:
                return sep.join(items)
        if f.attr == "escape" and isinstance(f.value, ast.Name) and f.value.id in ("re", "regex") and node.args:
            s = _py_str(node.args[0], consts, depth + 1)
            return re.escape(s) if s is not None else None
        if f.attr in ("strip", "lower", "upper") and not node.args:
            s = _py_str(f.value, consts, depth + 1)
            return getattr(s, f.attr)() if s is not None else None
    return None


def _py_list(node, consts: _PyConsts, depth: int = 0):
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out = [_py_str(e, consts, depth + 1) for e in node.elts]
        return out if all(x is not None for x in out) else None
    if isinstance(node, ast.Name) and node.id in consts.lists:
        return [s for s, _ in consts.lists[node.id]]
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)) and len(node.generators) == 1:
        g = node.generators[0]
        src = _py_list(g.iter, consts, depth + 1)
        if src is not None and isinstance(node.elt, ast.Call) and isinstance(node.elt.func, ast.Attribute) \
                and node.elt.func.attr == "escape" and isinstance(g.target, ast.Name):
            return [re.escape(s) for s in src]
        if src is not None and isinstance(node.elt, ast.Name) and isinstance(g.target, ast.Name) and node.elt.id == g.target.id:
            return src
    return None


def _re_aliases(tree) -> tuple[set, dict]:
    """Names the `re` (or `regex`) module goes by in a file, and functions imported from it (`from re import search`)."""
    mods, funcs = set(), {}
    for n in pywalk.statements(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name in ("re", "regex"):
                    mods.add(a.asname or a.name)
        elif isinstance(n, ast.ImportFrom) and n.module in ("re", "regex") and n.level == 0:
            for a in n.names:
                if a.name in RE_FUNCS:
                    funcs[a.asname or a.name] = (a.name, n.module)
    return mods, funcs


def _compile_call(node, mods, funcs):
    """(engine, args) when node is re.compile(...)/regex.compile(...)."""
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in mods and f.attr == "compile":
        return ("python-regex" if f.value.id == "regex" else "python"), node
    if isinstance(f, ast.Name) and funcs.get(f.id, ("", ""))[0] == "compile":
        return ("python-regex" if funcs[f.id][1] == "regex" else "python"), node
    return None


def _py_module_consts(tree, mods, funcs) -> _PyConsts:
    c = _PyConsts()
    body = list(tree.body)
    for stmt in body:
        targets, value = [], None
        if isinstance(stmt, ast.Assign):
            targets, value = [t for t in stmt.targets if isinstance(t, ast.Name)], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        if not targets or value is None:
            continue
        for t in targets:
            s = _py_str(value, c)
            if s is not None:
                c.strings[t.id] = s
                continue
            if isinstance(value, ast.Constant) and isinstance(value.value, int) and not isinstance(value.value, bool):
                c.ints[t.id] = value.value
                continue
            if isinstance(value, (ast.List, ast.Tuple)):
                items = [(_py_str(e, c), getattr(e, "lineno", stmt.lineno)) for e in value.elts]
                if items and all(s is not None for s, _ in items):
                    c.lists[t.id] = items
                    continue
            cc = _compile_call(value, mods, funcs)
            if cc and cc[1].args:
                pat = _py_str(cc[1].args[0], c)
                fl = _py_flags(cc[1].args[1] if len(cc[1].args) > 1 else next((k.value for k in cc[1].keywords if k.arg == "flags"), None), mods)
                c.compiled[t.id] = {"pattern": pat, "flags": fl, "line": stmt.lineno, "engine": cc[0]}
    return c


def _bound_py(fn, call_line: int, arg, consts: _PyConsts) -> dict | None:
    """A length bound on the input seen before the call: `text[:N]` as the argument, `text = text[:N]`, or `if
    len(text) > N: return/raise` in the same function. N may be a module constant."""
    def num(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, int) and not isinstance(n.value, bool):
            return n.value
        if isinstance(n, ast.Name) and n.id in consts.ints:
            return consts.ints[n.id]
        return None

    def sliced(n):
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice) and n.slice.lower is None and n.slice.step is None:
            return num(n.slice.upper)
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice) and n.slice.upper is None and n.slice.step is None \
                and isinstance(n.slice.lower, ast.UnaryOp) and isinstance(n.slice.lower.op, ast.USub):
            return num(n.slice.lower.operand)
        return None
    if arg is not None:
        k = sliced(arg)
        if k is not None:
            return {"n": k, "line": call_line, "text": trim(ast.unparse(arg), 80)}
    name = arg.id if isinstance(arg, ast.Name) else None
    if not name or fn is None:
        return None
    best = None
    for st in ast.walk(fn):
        line = getattr(st, "lineno", 0)
        if not line or line >= call_line:
            continue
        if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in st.targets):
            k = sliced(st.value)
            if k is not None:
                best = {"n": k, "line": line, "text": trim(ast.unparse(st), 80)}
        elif isinstance(st, ast.If) and isinstance(st.test, ast.Compare) and len(st.test.ops) == 1:
            t = st.test
            left = t.left
            if isinstance(left, ast.Call) and isinstance(left.func, ast.Name) and left.func.id == "len" and left.args \
                    and isinstance(left.args[0], ast.Name) and left.args[0].id == name and isinstance(t.ops[0], (ast.Gt, ast.GtE)):
                k = num(t.comparators[0])
                exits = any(isinstance(b, (ast.Return, ast.Raise)) for b in st.body)
                cuts = any(isinstance(b, ast.Assign) and sliced(b.value) is not None for b in st.body)
                if k is not None and (exits or cuts):
                    best = {"n": k, "line": line, "text": trim(ast.unparse(st.test), 80)}
    return best


def _py_parsed(text: str):
    """(tree, mods, funcs, consts) of a file, or None when it does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    mods, funcs = _re_aliases(tree)
    return tree, mods, funcs, _py_module_consts(tree, mods, funcs)


def _py_walk(rel: str, text: str, imported: dict, parsed=None) -> dict:
    """The sites of one file and the compiled patterns they use ((file, name) pairs). Depends on the file and on
    `imported` (the one compiled pattern each imported name stands for, from another file) only."""
    tree, mods, funcs, consts = parsed or _py_parsed(text)
    if not (mods or funcs or imported):
        return {"sites": [], "used": []}
    for child, parent in pywalk.parents(tree).items():
        if not isinstance(child, (ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)):
            child._codecop_parent = parent       # noqa: SLF001 -- what a compile call sits in
    out: list[dict] = []
    used: set = set()
    _PyWalk(rel, mods, funcs, consts, imported, out, used).visit(tree)
    return {"sites": out, "used": sorted([list(u) for u in used])}


def python_sites(root: Path, files: list[str]) -> list[dict]:
    from ... import filecache
    texts: dict[str, str] = {}
    trees: dict[str, tuple] = {}            # parsed in this run (a file whose facts were kept is parsed only if needed)
    facts: dict[str, dict] = {}
    global_compiled: dict[str, list[tuple[str, dict]]] = {}
    for rel in files:
        text = read_text(root / rel)
        if not text or "import" not in text:
            continue

        def first(text=text, rel=rel):
            """What the second pass of other files needs of this one, from this file alone: its compiled module-level
            patterns and the names its `from ... import` statements bring in (local name, imported name), in walk order."""
            got = _py_parsed(text)
            if got is None:
                return None
            trees[rel] = got
            return {"compiled": got[3].compiled,
                    "froms": [[a.asname or a.name, a.name] for n in pywalk.statements(got[0]) if isinstance(n, ast.ImportFrom) for a in n.names]}
        f = filecache.cached("regex.py.facts", rel, text, first)
        if f is None:
            continue
        texts[rel], facts[rel] = text, f
        for name, d in f["compiled"].items():
            global_compiled.setdefault(name, []).append((rel, d))
    out: list[dict] = []
    used_defs: set = set()
    for rel, f in facts.items():
        imported = {}
        for local, name in f["froms"]:
            defs = global_compiled.get(name) or []
            if len(defs) == 1 and defs[0][0] != rel:
                imported[local] = defs[0]
        got = filecache.cached("regex.py.sites", rel, texts[rel],
                               lambda rel=rel, imported=imported: _py_walk(rel, texts[rel], imported, trees.pop(rel, None)),
                               extra=imported)
        out.extend(got["sites"])
        used_defs.update((u[0], u[1]) for u in got["used"])
    # compiled patterns nothing in the repository uses (exported, or used dynamically): a site at the definition
    for name, defs in global_compiled.items():
        for rel, d in defs:
            if (rel, name) not in used_defs:
                out.append(make(rel, d["line"], "python", d["engine"], d["pattern"], d["flags"], "compile", compiled="once",
                                source="constant", name=name))
    return out


class _PyWalk(ast.NodeVisitor):
    def __init__(self, rel, mods, funcs, consts, imported, out, used_defs):
        self.rel, self.mods, self.funcs, self.consts, self.imported = rel, mods, funcs, consts, imported
        self.out, self.used_defs = out, used_defs
        self.stack: list[str] = []
        self.fns: list = []
        self.loop = 0
        self.locals: list[dict] = [{}]
        self.cls_attrs: list[dict] = [{}]

    def symbol(self) -> str:
        return ".".join(self.stack)

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        attrs = {}
        for st in node.body:
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                cc = _compile_call(st.value, self.mods, self.funcs)
                if cc and cc[1].args:
                    attrs[st.targets[0].id] = {"pattern": _py_str(cc[1].args[0], self.consts), "line": st.lineno, "engine": cc[0],
                                               "flags": _py_flags(cc[1].args[1] if len(cc[1].args) > 1 else None, self.mods)}
        # self.X = re.compile(...) in any method
        for n in ast.walk(node):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute) \
                    and isinstance(n.targets[0].value, ast.Name) and n.targets[0].value.id == "self":
                cc = _compile_call(n.value, self.mods, self.funcs)
                if cc and cc[1].args:
                    attrs[n.targets[0].attr] = {"pattern": _py_str(cc[1].args[0], self.consts), "line": n.lineno, "engine": cc[0],
                                                "flags": _py_flags(cc[1].args[1] if len(cc[1].args) > 1 else None, self.mods)}
        self.cls_attrs.append(attrs)
        self.generic_visit(node)
        self.cls_attrs.pop()
        self.stack.pop()

    def visit_FunctionDef(self, node):
        for d in node.decorator_list:
            self.visit(d)
        self.stack.append(node.name)
        self.fns.append(node)
        saved, self.loop = self.loop, 0
        self.locals.append({})
        for st in node.body:
            self.visit(st)
        self.locals.pop()
        self.loop = saved
        self.fns.pop()
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _loop(self, node):
        self.loop += 1
        self.generic_visit(node)
        self.loop -= 1

    visit_For = visit_While = visit_AsyncFor = _loop

    def _comp(self, node):
        # [re.compile(p) for p in TABLE]: one site per pattern of the table, at its own line
        g = node.generators[0] if len(node.generators) == 1 else None
        elt = node.elt if not isinstance(node, ast.DictComp) else node.value
        if g is not None and isinstance(g.iter, ast.Name) and g.iter.id in self.consts.lists:
            target_names = {x.id for x in ast.walk(g.target) if isinstance(x, ast.Name)}
            for x in ast.walk(elt):
                cc = _compile_call(x, self.mods, self.funcs)
                if cc and cc[1].args and isinstance(cc[1].args[0], ast.Name) and cc[1].args[0].id in target_names:
                    fl = _py_flags(cc[1].args[1] if len(cc[1].args) > 1 else None, self.mods)
                    for pat, line in self.consts.lists[g.iter.id]:
                        self.out.append(make(self.rel, line, "python", cc[0], pat, fl, "compile", symbol=self.symbol(),
                                             compiled="once" if not self.fns else "function", source="table", def_line=line,
                                             table=f"{self.rel}:{g.iter.id}", name=g.iter.id))
                    self.used_defs.add((self.rel, "__table__" + g.iter.id))
                    break
        self.loop += 1
        self.generic_visit(node)
        self.loop -= 1

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comp

    def visit_Assign(self, node):
        if self.fns and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            cc = _compile_call(node.value, self.mods, self.funcs)
            if cc and cc[1].args:
                self.locals[-1][node.targets[0].id] = {"pattern": _py_str(cc[1].args[0], self.consts), "line": node.lineno,
                                                       "engine": cc[0], "loop": self.loop > 0,
                                                       "flags": _py_flags(cc[1].args[1] if len(cc[1].args) > 1 else None, self.mods)}
        self.generic_visit(node)

    def visit_Call(self, node):
        f = node.func
        fn = self.fns[-1] if self.fns else None
        # re.compile(...) kept in a list, tuple, dict or passed on (`self.patterns = [re.compile(...), ...]`): it runs
        # wherever the collection is iterated, which is not traced here; the site is the compile itself
        cc = _compile_call(node, self.mods, self.funcs)
        par = getattr(node, "_codecop_parent", None)
        if cc and node.args and isinstance(par, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.keyword, ast.Call)) \
                and not isinstance(getattr(par, "_codecop_parent", None), (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            pat = _py_str(node.args[0], self.consts)
            if pat is not None:
                fl = _py_flags(node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "flags"), None), self.mods)
                self.out.append(make(self.rel, node.lineno, "python", cc[0], pat, fl, "compile", symbol=self.symbol(),
                                     compiled="function" if self.fns and self.stack[-1:] != ["__init__"] else "once",
                                     in_loop=self.loop > 0, source="table", use=ast.unparse(node), name="(collection)"))
        api, d, engine, arg, flags, how = None, None, "python", None, "", "once"
        # re.search(p, s, flags) / search(p, s)
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.mods and f.attr in RE_FUNCS - {"compile"}:
            api, engine = f.attr, ("python-regex" if f.value.id == "regex" else "python")
        elif isinstance(f, ast.Name) and f.id in self.funcs and self.funcs[f.id][0] != "compile":
            api, engine = self.funcs[f.id][0], ("python-regex" if self.funcs[f.id][1] == "regex" else "python")
        if api and node.args:
            pat = _py_str(node.args[0], self.consts)
            fl_node = node.args[3 if api in ("sub", "subn") else 2] if len(node.args) > (3 if api in ("sub", "subn") else 2) else \
                next((k.value for k in node.keywords if k.arg == "flags"), None)
            arg = node.args[2 if api in ("sub", "subn") else 1] if len(node.args) > (2 if api in ("sub", "subn") else 1) else None
            self._site(node, engine, pat, _py_flags(fl_node, self.mods), api, arg, compiled="function" if self.fns else "once",
                       source="literal" if isinstance(node.args[0], ast.Constant) else "constant", fn=fn)
        elif isinstance(f, ast.Attribute) and f.attr in RE_FUNCS - {"compile"}:
            v = f.value
            name, d = "", None
            if isinstance(v, ast.Name):
                name = v.id
                d = self.locals[-1].get(v.id) or self.consts.compiled.get(v.id)
                if d is None and v.id in self.imported:
                    d = self.imported[v.id][1]
                    self.used_defs.add((self.imported[v.id][0], v.id))
                elif d is not None and v.id in self.consts.compiled and v.id not in self.locals[-1]:
                    self.used_defs.add((self.rel, v.id))
                how = "loop" if d is not None and d.get("loop") else ("function" if d is not None and v.id in self.locals[-1] else "once")
            elif isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name) and v.value.id in ("self", "cls"):
                name = v.attr
                d = self.cls_attrs[-1].get(v.attr)
            if d is not None and node.args:
                arg = node.args[1] if f.attr in ("sub", "subn") and len(node.args) > 1 else node.args[0]
                self._site(node, d.get("engine", "python"), d.get("pattern"), d.get("flags", ""), f.attr, arg, compiled=how,
                           source="constant", def_line=d.get("line"), fn=fn, name=name)
        self.generic_visit(node)

    def _site(self, node, engine, pat, flags, api, arg, *, compiled, source, fn, def_line=None, name=""):
        bound = _bound_py(fn, node.lineno, arg, self.consts) if arg is not None else None
        arg_text = ast.unparse(arg) if arg is not None else ""
        flows = ""
        if arg is not None and REQUEST_WORDS.search(arg_text):
            flows = "request"
        if fn is not None and arg is not None and isinstance(arg, ast.Name) and arg.id in {a.arg for a in fn.args.args}:
            flows = flows or "parameter"
        take, use = (_py_count_use(node) if api == "findall" else (None, None))
        self.out.append(make(self.rel, node.lineno, "python", engine, pat, flags, api, symbol=self.symbol(), compiled=compiled,
                             in_loop=self.loop > 0, source=source, def_line=def_line, arg=arg_text, bound=bound, flows=flows,
                             name=name, end_line=getattr(node, "end_lineno", node.lineno), use=use or ast.unparse(node), take=take))


_CMP_NEED = {ast.Gt: 1, ast.GtE: 0, ast.Eq: 1, ast.NotEq: 1, ast.Lt: 0, ast.LtE: 1}


def _py_count_use(call) -> tuple:
    """(N, the expression) when a findall's list is only counted against a constant (`len(x.findall(s)) > 3`: the first 4
    matches decide) or only tested for being non-empty (`if x.findall(s):`: the first match decides)."""
    par = getattr(call, "_codecop_parent", None)
    if isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and par.func.id == "len" and len(par.args) == 1:
        cmp_ = getattr(par, "_codecop_parent", None)
        if isinstance(cmp_, ast.Compare) and len(cmp_.ops) == 1 and type(cmp_.ops[0]) in _CMP_NEED:
            other = cmp_.comparators[0] if cmp_.left is par else cmp_.left
            if isinstance(other, ast.Constant) and isinstance(other.value, int) and not isinstance(other.value, bool) and other.value >= 0:
                op = type(cmp_.ops[0])
                if cmp_.left is not par:        # 3 < len(...): mirror the operator
                    op = {ast.Gt: ast.Lt, ast.GtE: ast.LtE, ast.Lt: ast.Gt, ast.LtE: ast.GtE}.get(op, op)
                n = other.value + _CMP_NEED[op]
                return (n, ast.unparse(cmp_)) if n >= 1 else (None, None)
        return None, None
    truth = par
    if isinstance(par, ast.BoolOp):         # `if a and x.findall(s):` -- only when the whole is itself a test
        truth = getattr(par, "_codecop_parent", None)
        if not (isinstance(truth, (ast.If, ast.While, ast.IfExp)) and truth.test is par):
            return None, None
        return 1, ast.unparse(call)
    if isinstance(par, (ast.If, ast.While, ast.IfExp)) and par.test is call \
            or isinstance(par, ast.UnaryOp) and isinstance(par.op, ast.Not) \
            or isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and par.func.id == "bool":
        return 1, ast.unparse(par if not isinstance(par, (ast.If, ast.While, ast.IfExp)) else call)
    return None, None


# --- tree-sitter helpers ----------------------------------------------------------------------------------------------------

def _ts(lang: str):
    from tree_sitter import Language, Parser
    if lang == "go":
        import tree_sitter_go as m
        L = Language(m.language())
    elif lang == "java":
        import tree_sitter_java as m
        L = Language(m.language())
    elif lang == "rust":
        import tree_sitter_rust as m
        L = Language(m.language())
    elif lang == "tsx":
        import tree_sitter_typescript as m
        L = Language(m.language_tsx())
    else:
        import tree_sitter_typescript as m
        L = Language(m.language_typescript())
    return Parser(L)


def parser(lang: str):
    # Drivers use this parser concurrently during package verification.
    return _ts(lang)


def _t(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _ancestors(n):
    p = n.parent
    while p is not None:
        yield p
        p = p.parent


def _line(n) -> int:
    return n.start_point[0] + 1


# --- Go --------------------------------------------------------------------------------------------------------------------

GO_COMPILE = {"MustCompile", "Compile", "MustCompilePOSIX", "CompilePOSIX"}
GO_ONESHOT = {"MatchString", "Match", "MatchReader"}


def _go_str(n, consts: dict) -> str | None:
    if n is None:
        return None
    t = n.type
    if t == "raw_string_literal":
        return _t(n)[1:-1]
    if t == "interpreted_string_literal":
        try:
            return json.loads(_t(n))
        except ValueError:
            try:
                return ast.literal_eval(_t(n))
            except (ValueError, SyntaxError):
                return None
    if t == "identifier":
        return consts.get(_t(n))
    if t == "binary_expression" and n.child_by_field_name("operator") is not None and _t(n.child_by_field_name("operator")) == "+":
        a, b = _go_str(n.child_by_field_name("left"), consts), _go_str(n.child_by_field_name("right"), consts)
        return a + b if a is not None and b is not None else None
    if t == "parenthesized_expression" and n.named_children:
        return _go_str(n.named_children[0], consts)
    return None


def _go_fn(n):
    for a in _ancestors(n):
        if a.type in ("function_declaration", "method_declaration"):
            nm = a.child_by_field_name("name")
            if a.type == "method_declaration":
                recv = a.child_by_field_name("receiver")
                rt = re.sub(r"[\s*()]", "", _t(recv).split()[-1]) if recv is not None and _t(recv).split() else ""
                return a, (rt + "." if rt else "") + _t(nm)
            return a, _t(nm)
    return None, ""


def _go_once(n, fn) -> bool:
    """Compiled once: at package level, in init(), or inside sync.Once / sync.OnceValue(s) / a lazy getter."""
    if fn is None:
        return True
    if _t(fn.child_by_field_name("name")) == "init":
        return True
    for a in _ancestors(n):
        if a == fn:
            break
        if a.type == "call_expression":
            callee = _t(a.child_by_field_name("function"))
            if re.search(r"(?:sync\.Once(?:Value|Values|Func)?|\.Do)$", callee):
                return True
    return False


def _go_loop(n, fn) -> bool:
    for a in _ancestors(n):
        if a == fn:
            return False
        if a.type == "for_statement":
            return True
    return False


def go_sites(root: Path, files: list[str]) -> list[dict]:
    parsed = []
    consts: dict[str, str] = {}
    compiled: dict[str, dict] = {}
    for rel in files:
        src = read_text(root / rel)
        if not src or "regexp" not in src:
            continue
        tree = parser("go").parse(src.encode())
        parsed.append((rel, tree))
        for n in _walk(tree.root_node):
            if n.type in ("const_spec", "var_spec") and n.parent is not None and n.parent.parent is not None \
                    and n.parent.parent.type == "source_file" or n.type in ("const_spec", "var_spec") and n.parent is not None and n.parent.type == "source_file":
                names = [c for c in n.children_by_field_name("name")]
                vals = n.child_by_field_name("value")
                if vals is None or not names:
                    continue
                for nm, v in zip(names, vals.named_children):
                    s = _go_str(v, consts)
                    if s is not None:
                        consts[_t(nm)] = s
    out = []
    used: set = set()
    for rel, tree in parsed:
        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            f = n.child_by_field_name("function")
            ft = _t(f)
            if not ft.startswith("regexp."):
                continue
            what = ft.split(".", 1)[1]
            if what not in GO_COMPILE and what not in GO_ONESHOT:
                continue
            args = n.child_by_field_name("arguments")
            first = args.named_children[0] if args is not None and args.named_children else None
            pat = _go_str(first, consts)
            fn, sym = _go_fn(n)
            once = _go_once(n, fn)
            loop = _go_loop(n, fn)
            compiled_how = "once" if once else ("loop" if loop else "function")
            if what in GO_ONESHOT:
                arg = args.named_children[1] if len(args.named_children) > 1 else None
                out.append(make(rel, _line(n), "go", "go", pat, "", what, symbol=sym, compiled="loop" if loop else "function",
                                in_loop=loop, source="literal" if first is not None and "string" in first.type else "constant",
                                arg=_t(arg), use=_t(n)))
                continue
            # the variable it is assigned to: package-level (once) or local
            var = ""
            for a in _ancestors(n):
                if a.type in ("var_spec", "short_var_declaration", "assignment_statement"):
                    left = a.child_by_field_name("name") or a.child_by_field_name("left")
                    var = _t(left).split(",")[0].strip()
                    break
                if a.type in ("block", "function_declaration", "source_file"):
                    break
            d = {"pattern": pat, "line": _line(n), "file": rel, "how": compiled_how, "sym": sym, "loop": loop}
            if fn is None and var:
                compiled[var] = d
            else:
                # compiled inside a function: the uses in the same function are where it runs
                body = fn.child_by_field_name("body") if fn is not None else None
                uses = []
                if var and body is not None:
                    for u in _walk(body):
                        if u.type == "call_expression":
                            uf = u.child_by_field_name("function")
                            if uf is not None and uf.type == "selector_expression" and _t(uf.child_by_field_name("operand")) == var:
                                uses.append(u)
                api = _t(uses[0].child_by_field_name("function").child_by_field_name("field")) if uses else what
                out.append(make(rel, _line(n), "go", "go", pat, "", api if api in GO_MODES else what, symbol=sym,
                                compiled=compiled_how, in_loop=loop, source="literal" if first is not None and "string" in first.type else "constant",
                                name=var, use=_t(uses[0]) if uses else _t(n)))
    # uses of package-level compiled patterns
    for rel, tree in parsed:
        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            f = n.child_by_field_name("function")
            if f is None or f.type != "selector_expression":
                continue
            op, field = _t(f.child_by_field_name("operand")), _t(f.child_by_field_name("field"))
            if op in compiled and field in GO_MODES:
                d = compiled[op]
                used.add(op)
                fn, sym = _go_fn(n)
                args = n.child_by_field_name("arguments")
                arg = args.named_children[0] if args is not None and args.named_children else None
                out.append(make(rel, _line(n), "go", "go", d["pattern"], "", field, symbol=sym, compiled="once", in_loop=_go_loop(n, fn),
                                source="constant", def_line=d["line"], def_file=d["file"], arg=_t(arg), name=op, use=_t(n)))
    for name, d in compiled.items():
        if name not in used:
            out.append(make(d["file"], d["line"], "go", "go", d["pattern"], "", "MustCompile", compiled="once", source="constant", name=name))
    return out


# --- Java ------------------------------------------------------------------------------------------------------------------

JAVA_FLAGS = {"CASE_INSENSITIVE": "i", "MULTILINE": "m", "DOTALL": "s", "COMMENTS": "x", "UNICODE_CHARACTER_CLASS": "u"}
SPLIT_FAST = ".$|()[{^?*+\\"


def _java_str(n, consts: dict) -> str | None:
    if n is None:
        return None
    if n.type == "string_literal":
        t = _t(n)
        if t.startswith('"""'):
            return None
        try:
            return json.loads(t)
        except ValueError:
            return None
    if n.type == "identifier":
        return consts.get(_t(n))
    if n.type == "field_access":
        return consts.get(_t(n.child_by_field_name("field")))
    if n.type == "binary_expression" and _t(n.child_by_field_name("operator")) == "+":
        a, b = _java_str(n.child_by_field_name("left"), consts), _java_str(n.child_by_field_name("right"), consts)
        return a + b if a is not None and b is not None else None
    if n.type == "parenthesized_expression" and n.named_children:
        return _java_str(n.named_children[0], consts)
    return None


def _java_fn(n):
    cls, meth = "", None
    for a in _ancestors(n):
        if a.type in ("method_declaration", "constructor_declaration", "lambda_expression") and meth is None:
            meth = a
        if a.type in ("class_declaration", "enum_declaration", "record_declaration", "interface_declaration") and not cls:
            cls = _t(a.child_by_field_name("name"))
    name = _t(meth.child_by_field_name("name")) if meth is not None and meth.type != "lambda_expression" else ""
    return meth, (f"{cls}.{name}" if cls and name else cls or name)


def _java_loop(n, fn) -> bool:
    for a in _ancestors(n):
        if a == fn:
            return False
        if a.type in ("for_statement", "enhanced_for_statement", "while_statement", "do_statement"):
            return True
    return False


def java_sites(root: Path, files: list[str]) -> list[dict]:
    parsed, consts, fields = [], {}, {}
    for rel in files:
        src = read_text(root / rel)
        if not src or not any(k in src for k in ("Pattern", ".matches(", ".replaceAll(", ".split(", ".replaceFirst(")):
            continue
        tree = parser("java").parse(src.encode())
        parsed.append((rel, tree))
        for n in _walk(tree.root_node):
            if n.type == "field_declaration":
                for d in n.children_by_field_name("declarator"):
                    v = d.child_by_field_name("value")
                    s = _java_str(v, consts)
                    if s is not None:
                        consts[_t(d.child_by_field_name("name"))] = s
    out = []
    used = set()
    for rel, tree in parsed:
        for n in _walk(tree.root_node):
            if n.type != "method_invocation":
                continue
            name = _t(n.child_by_field_name("name"))
            obj = n.child_by_field_name("object")
            args = n.child_by_field_name("arguments")
            a = args.named_children if args is not None else []
            meth, sym = _java_fn(n)
            loop = _java_loop(n, meth)
            if name == "compile" and obj is not None and _t(obj).endswith("Pattern") and a:
                pat = _java_str(a[0], consts)
                fl = "".join(sorted({JAVA_FLAGS[k] for k in JAVA_FLAGS if len(a) > 1 and k in _t(a[1])}))
                field = None
                for an in _ancestors(n):
                    if an.type == "field_declaration":
                        field = an
                        break
                    if an.type in ("method_declaration", "constructor_declaration", "block"):
                        break
                if field is not None:
                    static = "static" in _t(field).split("=")[0]
                    for d in field.children_by_field_name("declarator"):
                        fields[_t(d.child_by_field_name("name"))] = {"pattern": pat, "flags": fl, "line": _line(n), "file": rel,
                                                                    "how": "once" if static else "instance"}
                    continue
                out.append(make(rel, _line(n), "java", "java", pat, fl, "compile", symbol=sym, compiled="loop" if loop else "function",
                                in_loop=loop, source="literal" if a[0].type == "string_literal" else "constant", use=_t(n)))
                continue
            if name in ("matches", "replaceAll", "replaceFirst", "split") and obj is not None and a:
                if _t(obj) == "Pattern" and name == "matches":
                    pat = _java_str(a[0], consts)
                    out.append(make(rel, _line(n), "java", "java", pat, "", "matches", symbol=sym, compiled="loop" if loop else "function",
                                    in_loop=loop, arg=_t(a[1]) if len(a) > 1 else "", use=_t(n)))
                    continue
                pat = _java_str(a[0], consts)
                if pat is None and a[0].type != "string_literal" and _t(a[0]) not in consts:
                    continue        # not a String method on a regex we can read (Matcher.replaceAll(String), list.split(...))
                if name == "split" and pat is not None and (len(pat) == 1 and pat not in SPLIT_FAST
                                                            or len(pat) == 2 and pat[0] == "\\" and not pat[1].isalnum()):
                    continue        # String.split's fast path: no regex is compiled
                out.append(make(rel, _line(n), "java", "java", pat, "", name, symbol=sym, compiled="loop" if loop else "function",
                                in_loop=loop, arg=_t(obj), use=_t(n)))
                continue
            if name == "matcher" and obj is not None and _t(obj).split(".")[-1] in fields:
                fname = _t(obj).split(".")[-1]
                d = fields[fname]
                used.add(fname)
                api = "find"
                par = n.parent
                if par is not None and par.type == "method_invocation":
                    api = _t(par.child_by_field_name("name"))
                out.append(make(rel, _line(n), "java", "java", d["pattern"], d["flags"], api if api in JAVA_MODES else "find", symbol=sym,
                                compiled=d["how"], in_loop=loop, source="constant", def_line=d["line"], def_file=d["file"],
                                arg=_t(a[0]) if a else "", name=fname, use=_t(par if par is not None and par.type == "method_invocation" else n)))
    for fname, d in fields.items():
        if fname not in used:
            out.append(make(d["file"], d["line"], "java", "java", d["pattern"], d["flags"], "compile", compiled=d["how"], source="constant",
                            name=fname))
    return out


# --- TypeScript / JavaScript ------------------------------------------------------------------------------------------------

BROWSER_DIRS = {"frontend", "client", "web", "webapp", "ui", "components", "pages", "public", "static", "browser", "extension",
                "app-ui", "views", "hooks", "widgets", "renderer", "src-ui", "dashboard", "console", "site", "www", "assets", "js"}
SERVER_DIRS = {"server", "api", "backend", "worker", "workers", "lambda", "functions", "routes", "services", "service", "cmd", "jobs",
               "handlers", "middleware", "cron", "gateway", "edge", "node", "plugins-server", "trpc", "router", "routers"}


VENDORED_NAME = re.compile(r"(^|/)(vendor|vendors|third[_-]?party|bower_components)/|[.-](bundle|min|umd|esm|prod|production)\.[cm]?js$|"
                           r"[-.]v?\d+\.\d+\.\d+[^/]*\.[cm]?js$|(^|/)(chunks?|dist|build|_next|static/js)/", re.I)


def vendored(rel: str, src: str) -> bool:
    """A third-party or built bundle checked into the repository (swagger-ui-bundle.js, scalar-1.81.0.js, a minified
    file): its patterns are not the project's code."""
    if VENDORED_NAME.search(rel):
        return True
    lines = src.count("\n") + 1
    return len(src) > 20_000 and len(src) / lines > 400


def browser_path(rel: str) -> bool:
    parts = [p.lower() for p in rel.split("/")]
    if any(p in SERVER_DIRS for p in parts[:-1]) or re.search(r"\.(server|api)\.[tj]sx?$", rel):
        return False
    if rel.endswith((".tsx", ".jsx", ".vue", ".svelte")):
        return True
    return any(p in BROWSER_DIRS for p in parts[:-1])


def _js_str(n, consts: dict) -> str | None:
    if n is None:
        return None
    if n.type == "string":
        t = _t(n)
        q = t[0]
        body = t[1:-1]
        try:
            return ast.literal_eval(t) if q in "'\"" else None
        except (ValueError, SyntaxError):
            return body
    if n.type == "template_string":
        if any(c.type == "template_substitution" for c in n.children):
            return None
        return _t(n)[1:-1]
    if n.type == "identifier":
        return consts.get(_t(n))
    if n.type == "binary_expression" and _t(n.child_by_field_name("operator")) == "+":
        a, b = _js_str(n.child_by_field_name("left"), consts), _js_str(n.child_by_field_name("right"), consts)
        return a + b if a is not None and b is not None else None
    return None


def _js_fn(n):
    names = []
    fn = None
    for a in _ancestors(n):
        if a.type in ("function_declaration", "method_definition", "function_expression", "arrow_function", "function",
                      "generator_function_declaration"):
            if fn is None:
                fn = a
            nm = a.child_by_field_name("name")
            if nm is not None:
                names.append(_t(nm))
            elif a.parent is not None and a.parent.type == "variable_declarator":
                names.append(_t(a.parent.child_by_field_name("name")))
        if a.type in ("class_declaration", "class"):
            nm = a.child_by_field_name("name")
            if nm is not None:
                names.append(_t(nm))
    return fn, ".".join(reversed(names[:2]))


def _js_loop(n, fn) -> bool:
    for a in _ancestors(n):
        if a == fn:
            return False
        if a.type in ("for_statement", "for_in_statement", "while_statement", "do_statement"):
            return True
        if a.type == "call_expression":
            callee = a.child_by_field_name("function")
            if callee is not None and callee.type == "member_expression" and _t(callee.child_by_field_name("property")) in (
                    "map", "forEach", "filter", "reduce", "some", "every", "flatMap", "find"):
                if any(x == a for x in _ancestors(n)) and fn is not None and any(x == fn for x in _ancestors(n)) and \
                        any(x == a for x in _ancestors(fn)):
                    return True
    return False


def _js_use(node):
    """The call a regex (literal or identifier) takes part in: (api, the call node, the input expression)."""
    p = node.parent
    if p is None:
        return "literal", node, None
    if p.type == "member_expression" and p.child_by_field_name("object") == node:
        prop = _t(p.child_by_field_name("property"))
        call = p.parent
        if call is not None and call.type == "call_expression" and prop in ("test", "exec"):
            args = call.child_by_field_name("arguments")
            return prop, call, (args.named_children[0] if args is not None and args.named_children else None)
    if p.type == "arguments" and p.parent is not None and p.parent.type == "call_expression":
        callee = p.parent.child_by_field_name("function")
        if callee is not None and callee.type == "member_expression":
            prop = _t(callee.child_by_field_name("property"))
            if prop in ("match", "matchAll", "replace", "replaceAll", "split", "search"):
                return prop, p.parent, callee.child_by_field_name("object")
    return "literal", node, None


_JS_NEED = {">": 1, ">=": 0, "===": 1, "==": 1, "!==": 1, "!=": 1, "<": 0, "<=": 1}


def _js_count_use(call) -> tuple:
    """(N, the expression) when `s.match(/x/g)` is only counted against a number: `(s.match(/x/g) || []).length > 3`,
    `s.match(/x/g)?.length >= 2`. The first N matches decide."""
    n = call.parent
    for _ in range(4):
        if n is None:
            return None, None
        if n.type == "member_expression" and _t(n.child_by_field_name("property")) == "length":
            break
        if n.type not in ("parenthesized_expression", "binary_expression") or n.type == "binary_expression" and "||" not in _t(n) and "??" not in _t(n):
            return None, None
        n = n.parent
    else:
        return None, None
    cmp_ = n.parent
    if cmp_ is None or cmp_.type != "binary_expression":
        return None, None
    op = _t(cmp_.child_by_field_name("operator"))
    left, right = cmp_.child_by_field_name("left"), cmp_.child_by_field_name("right")
    num = right if left == n else left
    if op not in _JS_NEED or num is None or num.type != "number" or not _INT.match(_t(num)):
        return None, None
    if left != n:
        op = {">": "<", ">=": "<=", "<": ">", "<=": ">="}.get(op, op)
    k = int(_t(num)) + _JS_NEED[op]
    return (k, _t(cmp_)) if k >= 1 else (None, None)


def ts_sites(root: Path, files: list[str]) -> list[dict]:
    from ... import filecache
    out = []
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel:
            continue
        src = read_text(root / rel)
        if not src or ("/" not in src):
            continue
        out.extend(filecache.cached("regex.ts", rel, src, lambda rel=rel, src=src: _ts_file(rel, src)))
    return out


def _ts_file(rel: str, src: str) -> list[dict]:
    """The sites of one TypeScript or JavaScript file: from its text alone."""
    out: list[dict] = []
    tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
    consts, defs = {}, {}
    for n in _walk(tree.root_node):
        if n.type == "variable_declarator" and n.parent is not None and n.parent.parent is not None \
                and n.parent.parent.type in ("program", "export_statement"):
            v = n.child_by_field_name("value")
            s = _js_str(v, consts)
            if s is not None:
                consts[_t(n.child_by_field_name("name"))] = s
            elif v is not None and v.type == "regex":
                defs[_t(n.child_by_field_name("name"))] = v
    browser = browser_path(rel)
    flows = "vendored" if vendored(rel, src) else "browser" if browser else ""
    used = set()
    for n in _walk(tree.root_node):
        if n.type == "regex":
            pat = _t(n.child_by_field_name("pattern"))
            fl = _t(n.child_by_field_name("flags"))
            fn, sym = _js_fn(n)
            decl = n.parent if n.parent is not None and n.parent.type == "variable_declarator" else None
            if decl is not None and _t(decl.child_by_field_name("name")) in defs and fn is None:
                continue        # a module-level constant: its uses are the sites
            api, call, arg = _js_use(n)
            loop = _js_loop(n, fn)
            take, cuse = _js_count_use(call) if api == "match" and "g" in fl else (None, None)
            out.append(make(rel, _line(call), "typescript", "node", pat, fl, api, symbol=sym, compiled="once", in_loop=loop,
                            arg=_t(arg), flows=flows, use=(cuse or _t(call))[:200], def_line=_line(n), take=take))
        elif n.type == "identifier" and _t(n) in defs and n.parent is not None and n.parent.type != "variable_declarator":
            api, call, arg = _js_use(n)
            if call == n:
                continue
            name = _t(n)
            used.add(name)
            d = defs[name]
            fn, sym = _js_fn(n)
            dfl = _t(d.child_by_field_name("flags"))
            take, cuse = _js_count_use(call) if api == "match" and "g" in dfl else (None, None)
            out.append(make(rel, _line(call), "typescript", "node", _t(d.child_by_field_name("pattern")), dfl,
                            api, symbol=sym, compiled="once", in_loop=_js_loop(n, fn), source="constant", def_line=_line(d), arg=_t(arg),
                            flows=flows, name=name, use=(cuse or _t(call))[:200], take=take))
        elif n.type in ("new_expression", "call_expression"):
            ctor = n.child_by_field_name("constructor") or n.child_by_field_name("function")
            if _t(ctor) != "RegExp":
                continue
            args = n.child_by_field_name("arguments")
            a = args.named_children if args is not None else []
            if not a:
                continue
            pat = _js_str(a[0], consts)
            fl = _js_str(a[1], consts) if len(a) > 1 else ""
            fn, sym = _js_fn(n)
            loop = _js_loop(n, fn)
            api, call, arg = _js_use(n) if n.parent is not None and n.parent.type != "variable_declarator" else ("new", n, None)
            api = "new" if api == "literal" else api
            out.append(make(rel, _line(n), "typescript", "node", pat, fl or "", api, symbol=sym,
                            compiled="once" if fn is None else ("loop" if loop else "function"), in_loop=loop,
                            source="literal" if a[0].type in ("string", "template_string") else "constant", arg=_t(arg), flows=flows,
                            use=_t(call)[:200]))
    for name, d in defs.items():
        if name not in used:
            out.append(make(rel, _line(d), "typescript", "node", _t(d.child_by_field_name("pattern")), _t(d.child_by_field_name("flags")),
                            "literal", compiled="once", source="constant", name=name, flows=flows))
    return out


# --- Rust ------------------------------------------------------------------------------------------------------------------

RUST_NEW = re.compile(r"(?:^|::)(Regex|RegexBuilder|RegexSet|RegexSetBuilder)::new$")
LAZY_STATIC = re.compile(r"static\s+ref\s+([A-Z_][A-Z0-9_]*)\s*:\s*[^=]*=\s*(?:[\w:]*Regex(?:Set)?::new|[\w:]*RegexBuilder::new)\s*\(\s*"
                         r"(r(#*)\"(.*?)\"\3|\"((?:[^\"\\]|\\.)*)\")", re.S)


def _rust_str(n, consts: dict) -> str | None:
    if n is None:
        return None
    if n.type == "raw_string_literal":
        t = _t(n)
        m = re.match(r'^(?:b?r)(#*)"(.*)"\1$', t, re.S)
        return m.group(2) if m else None
    if n.type == "string_literal":
        t = _t(n)
        if t.startswith("b"):
            t = t[1:]
        body = t[1:-1]
        return _rust_unescape(body)
    if n.type == "identifier":
        return consts.get(_t(n))
    if n.type == "reference_expression" and n.named_children:
        return _rust_str(n.named_children[-1], consts)
    if n.type == "macro_invocation" and _t(n.child_by_field_name("macro")) == "concat":
        tt = n.named_children[-1] if n.named_children else None
        parts = [c for c in (tt.named_children if tt is not None else [])]
        vals = [_rust_str(c, consts) for c in parts if c.type in ("string_literal", "raw_string_literal")]
        return "".join(v for v in vals if v is not None) if vals and all(v is not None for v in vals) else None
    if n.type == "call_expression":
        f = _t(n.child_by_field_name("function"))
        if f.endswith("format") or f.endswith("format!"):
            return None
    return None


def _rust_unescape(body: str) -> str | None:
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        nxt = body[i + 1:i + 2]
        simple = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", '"': '"', "'": "'"}
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif nxt == "x":
            out.append(chr(int(body[i + 2:i + 4], 16)))
            i += 4
        elif nxt == "u":
            j = body.find("}", i)
            out.append(chr(int(body[i + 3:j], 16)))
            i = j + 1
        elif nxt == "\n":
            i += 2
            while i < len(body) and body[i] in " \t\n":
                i += 1
        else:
            return None
    return "".join(out)


def _rust_fn(n):
    names, fn = [], None
    for a in _ancestors(n):
        if a.type == "function_item":
            if fn is None:
                fn = a
            names.append(_t(a.child_by_field_name("name")))
        if a.type == "impl_item":
            ty = a.child_by_field_name("type")
            names.append(re.sub(r"<.*", "", _t(ty)))
    return fn, ".".join(reversed(names[:2]))


RUST_ONCE_CALL = re.compile(r"(?:^|::|\.)(get_or_init|get_or_try_init|call_once|call_once_force|get_or_insert_with)$|"
                            r"(?:^|::)(?:Lazy|LazyLock|LazyCell|OnceCell|OnceLock|SyncLazy)(?:::<[^>]*>)?::new$")


def _rust_static(n):
    """The static (LazyLock, Lazy, OnceLock, once_cell) a Regex::new sits in, or None."""
    for a in _ancestors(n):
        if a.type in ("static_item", "const_item"):
            return _t(a.child_by_field_name("name"))
        if a.type == "function_item":
            return None
    return None


def _rust_lazy(n) -> bool:
    """Whether a Regex::new runs inside a lazy initialiser's closure (`RE.get_or_init(|| Regex::new(..))`,
    `Lazy::new(|| ..)`, `thread_local!`): compiled once, not on every call."""
    for a in _ancestors(n):
        if a.type == "function_item":
            return False
        if a.type == "macro_invocation" and _t(a.child_by_field_name("macro")) in ("thread_local", "lazy_static", "once_cell"):
            return True
        if a.type == "call_expression":
            f = a.child_by_field_name("function")
            if f is not None and RUST_ONCE_CALL.search(_t(f).replace(" ", "")):
                return True
    return False


def _rust_loop(n, fn) -> bool:
    for a in _ancestors(n):
        if a == fn:
            return False
        if a.type in ("for_expression", "while_expression", "loop_expression"):
            return True
    return False


_INT = re.compile(r"^\d+$")


def _take_bound(count_call, fn) -> int | None:
    """`X.find_iter(s).count()` used only to compare with a constant, or capped with min(N, ...): the matches it needs."""
    p = count_call.parent
    while p is not None and p.type == "parenthesized_expression":
        p = p.parent

    def need(op: str, k: int, count_left: bool) -> int | None:
        if not count_left:
            op = {">": "<", "<": ">", ">=": "<=", "<=": ">="}.get(op, op)
        if op in (">=", "<"):
            return k
        if op in (">", "<="):
            return k + 1
        if op in ("==", "!=") and k == 0:
            return 1
        return None
    if p is not None and p.type == "binary_expression":
        op = _t(p.child_by_field_name("operator"))
        left, right = p.child_by_field_name("left"), p.child_by_field_name("right")
        other = right if left == count_call or (left is not None and left.start_byte == count_call.start_byte) else left
        if other is not None and _INT.match(_t(other)):
            return need(op, int(_t(other)), other == right)
        return None
    if p is not None and p.type == "arguments" and p.parent is not None and p.parent.type == "call_expression":
        callee = _t(p.parent.child_by_field_name("function"))
        if callee.endswith("min"):
            others = [c for c in p.named_children if c.start_byte != count_call.start_byte]
            if len(others) == 1 and _INT.match(_t(others[0])):
                return int(_t(others[0]))
        return None
    if p is not None and p.type == "let_declaration" and fn is not None:
        var = _t(p.child_by_field_name("pattern"))
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", var):
            return None
        body = fn.child_by_field_name("body")
        needs = []
        for u in _walk(body):
            if u.type == "identifier" and _t(u) == var and u.start_byte > p.end_byte:
                q = u.parent
                if q is None or q.type != "binary_expression":
                    return None
                op = _t(q.child_by_field_name("operator"))
                left, right = q.child_by_field_name("left"), q.child_by_field_name("right")
                other = right if left == u else left
                if other is None or not _INT.match(_t(other)):
                    return None
                k = need(op, int(_t(other)), other == right)
                if k is None:
                    return None
                needs.append(k)
        return max(needs) if needs else None
    return None


_CRATES: dict = {}


def _crate_of(root: Path, rel: str) -> str:
    """The directory of the nearest Cargo.toml above a file (its crate), '' when there is none."""
    d = os.path.dirname(rel)
    key = (str(root), d)
    if key not in _CRATES:
        p = d
        while True:
            if (Path(root) / p / "Cargo.toml").exists():
                _CRATES[key] = p
                break
            if not p:
                _CRATES[key] = ""
                break
            p = os.path.dirname(p)
    return _CRATES[key]


def rust_sites(root: Path, files: list[str]) -> list[dict]:
    parsed, consts, statics = [], {}, {}
    for rel in files:
        src = read_text(root / rel)
        if not src or "Regex" not in src and "regex!" not in src:
            continue
        tree = parser("rust").parse(src.encode())
        fancy = "fancy_regex" in src
        parsed.append((rel, tree, src, fancy))
        for n in _walk(tree.root_node):
            if n.type == "const_item" or n.type == "static_item":
                v = n.child_by_field_name("value")
                s = _rust_str(v, consts)
                if s is not None:
                    consts[_t(n.child_by_field_name("name"))] = s
    out = []
    used = set()
    for rel, tree, src, fancy in parsed:
        for n in _walk(tree.root_node):
            if n.type == "call_expression":
                f = n.child_by_field_name("function")
                ft = _t(f)
                m = RUST_NEW.search(ft)
                if not m:
                    continue
                engine = "rust-fancy" if (fancy and "regex::" not in ft) or "fancy_regex" in ft else "rust"
                args = n.child_by_field_name("arguments")
                a = args.named_children[0] if args is not None and args.named_children else None
                fn, sym = _rust_fn(n)
                static = _rust_static(n)
                loop = _rust_loop(n, fn)
                flags = ""
                chain = n.parent
                while chain is not None and chain.type in ("field_expression", "call_expression", "arguments"):
                    t = _t(chain)
                    if ".case_insensitive(true)" in t:
                        flags += "i"
                    if ".multi_line(true)" in t:
                        flags += "m"
                    if ".dot_matches_new_line(true)" in t:
                        flags += "s"
                    if ".unicode(false)" in t:
                        flags += "a"
                    chain = chain.parent
                flags = "".join(sorted(set(flags)))     # each enclosing call repeats the builder chain's text
                if m.group(1).startswith("RegexSet") and a is not None and a.type in ("array_expression", "reference_expression"):
                    arr = a if a.type == "array_expression" else (a.named_children[-1] if a.named_children else None)
                    for el in (arr.named_children if arr is not None else []):
                        pat = _rust_str(el, consts)
                        out.append(make(rel, _line(el), "rust", engine, pat, flags, "is_match", symbol=sym,
                                        compiled="once" if static else ("loop" if loop else "function"), source="table",
                                        table=f"{rel}:{static or sym}", name=static or ""))
                    continue
                pat = _rust_str(a, consts)
                if static:
                    statics.setdefault(static, []).append({"pattern": pat, "flags": flags, "file": rel, "line": _line(n), "engine": engine})
                    continue
                out.append(make(rel, _line(n), "rust", engine, pat, flags, "new", symbol=sym,
                                compiled="once" if _rust_lazy(n) else ("loop" if loop else "function"),
                                in_loop=loop, source="literal" if a is not None and "string" in a.type else "constant", use=_t(n)))
            elif n.type == "macro_invocation" and _t(n.child_by_field_name("macro")) == "lazy_static":
                for mm in LAZY_STATIC.finditer(_t(n)):
                    raw = mm.group(5) if mm.group(5) is not None else _rust_unescape(mm.group(6) or "")
                    statics.setdefault(mm.group(1), []).append({"pattern": raw, "flags": "", "file": rel,
                                                               "line": _line(n) + _t(n)[:mm.start()].count("\n"), "engine": "rust"})
    # uses of the statics, by name (a static is used across modules: `use super::patterns::*`), in any Rust file that
    # names one, whether or not it mentions Regex itself
    seen = {rel for rel, *_ in parsed}
    names_re = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in statics) + r")\b") if statics else None
    users = list(parsed)
    if names_re is not None:
        for rel in files:
            if rel in seen:
                continue
            src = read_text(root / rel)
            if src and names_re.search(src):
                users.append((rel, parser("rust").parse(src.encode()), src, "fancy_regex" in src))
    for rel, tree, src, fancy in users:
        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            f = n.child_by_field_name("function")
            if f is None or f.type != "field_expression":
                continue
            recv = f.child_by_field_name("value")
            field = _t(f.child_by_field_name("field"))
            rname = _t(recv).split("::")[-1]
            if field not in RUST_MODES or rname not in statics:
                continue
            # a static belongs to its crate: the definition is the one in the same crate as the use, when it is one
            mine = [d for d in statics[rname] if _crate_of(root, d["file"]) == _crate_of(root, rel)]
            if len(mine) != 1:
                continue
            d = mine[0]
            used.add((rname, d["file"], d["line"]))
            fn, sym = _rust_fn(n)
            args = n.child_by_field_name("arguments")
            arg = args.named_children[0] if args is not None and args.named_children else None
            api, take, use = field, None, n
            par = n.parent
            if field == "find_iter" and par is not None and par.type == "field_expression" and _t(par.child_by_field_name("field")) == "count" \
                    and par.parent is not None and par.parent.type == "call_expression":
                api, use = "count", par.parent
                take = _take_bound(par.parent, fn)
            out.append(make(rel, _line(n), "rust", d["engine"], d["pattern"], d["flags"], api, symbol=sym, compiled="once",
                            in_loop=_rust_loop(n, fn), source="constant", def_line=d["line"], def_file=d["file"], arg=_t(arg),
                            take=take, name=rname, use=_t(use)))
    for name, defs in statics.items():
        for d in defs:
            if (name, d["file"], d["line"]) in used:
                continue
            out.append(make(d["file"], d["line"], "rust", d["engine"], d["pattern"], d["flags"], "new", compiled="once",
                            source="constant", name=name))
    return out


EXTRACTORS = {"python": python_sites, "go": go_sites, "java": java_sites, "typescript": ts_sites, "rust": rust_sites}


def sites(root: Path, by_lang: dict, languages: list[str] | None = None, log=None) -> list[dict]:
    out = []
    for lang, files in sorted((by_lang or {}).items()):
        fx = EXTRACTORS.get(lang)
        if fx is None or (languages and lang not in languages):
            continue
        try:
            got = fx(root, list(files))
        except Exception as e:      # noqa: BLE001 -- one language must not lose the others
            if log:
                log(f"regex: {lang} extraction stopped ({type(e).__name__}: {e})")
            got = []
        out.extend(got)
    return out


# a file named like an example, a fixture or a sample is not the table a service loads
NOT_CONFIG = re.compile(r"(^|[/_.-])(examples?|samples?|fixtures?|mocks?|demo|testdata|tests?|package(-lock)?|tsconfig|"
                        r"manifest|schema|openapi|swagger|contract|conformance)([/_.-]|$)", re.I)


def config_tables(root: Path, by_lang: dict, max_bytes: int = 2_000_000) -> list[dict]:
    """Pattern tables in JSON or YAML files that the code names (`rules.yaml` read by a Python loader): one site per
    pattern, at its line, with the engine of the language that names the file."""
    from ...discover.base import is_test_path
    names: dict[str, str] = {}
    for lang, files in (by_lang or {}).items():
        for rel in files:
            if is_test_path(rel) or NOT_CONFIG.search(rel):
                continue
            text = read_text(root / rel) or ""
            for m in re.finditer(r"[\"']([\w./-]+\.(?:json|ya?ml))[\"']", text):
                names.setdefault(os.path.basename(m.group(1)), lang)
    if not names:
        return []
    engine_of = {"python": "python", "typescript": "node", "go": "go", "java": "java", "rust": "rust"}
    out = []
    key_re = re.compile(r"""^\s*-?\s*["']?(regex|pattern|patterns|regexes|regexp|match_regex|re)["']?\s*:\s*(.+?)\s*,?\s*$""")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "vendor", "target", "dist", "build")]
        for fname in filenames:
            if fname not in names or NOT_CONFIG.search(fname):
                continue
            p = Path(dirpath) / fname
            try:
                if p.stat().st_size > max_bytes:
                    continue
                lines = p.read_text(errors="replace").splitlines()
            except OSError:
                continue
            rel = str(p.relative_to(root))
            lang = names[fname]
            for i, ln in enumerate(lines, 1):
                m = key_re.match(ln)
                if not m:
                    continue
                v = m.group(2).strip()
                if v.startswith(("'", '"')):
                    try:
                        s = json.loads(v) if v.startswith('"') else v[1:-1].replace("''", "'")
                    except ValueError:
                        continue
                    if isinstance(s, str) and len(s) >= 3:
                        out.append(make(rel, i, lang, engine_of.get(lang, "python"), s, "", "search", compiled="once", source="table",
                                        table=rel, name=m.group(1)))
    return out
