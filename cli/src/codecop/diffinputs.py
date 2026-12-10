"""Inputs for the refactor question (changequestions.py): the arguments one function is called with, as it was and as it
is, to see whether a change gives a different result.

Made here, outside the container, from two things only: the declared parameter types, and the values both versions of
the lifted code write down. Nothing of the repository is imported or run.

What is read from the code (both versions, the helpers they call included):

  key paths        `order.get("customer")`, `customer["email"]`, `for line in order.get("lines")`, followed through assignments
                   and into helpers: a dictionary argument is built with those keys at those depths
  comparisons      `status == "paid"`, `unit in {"kg", "lb"}`, a module constant on either side: the value
                   at that path takes each literal, and every other key is varied under each of them
  lengths          `len(x) > N`, `x[:N]`, an integer constant: texts of N - 1, N and N + 1 characters
  regexes          `re.match(P, x)`, a compiled constant: members of the pattern and near misses (the regex kind's corpus)
  string variants  each literal lower, upper and title case, padded, and joined to digit runs with the separators the
                   code writes (a literal `.XY` also as `1234.xy`)

An input holding a value of a type nothing declares or uses (a list where only an untyped dictionary value is known) is
marked a guess (`g`): a difference on it counts only when both versions returned.

Limits a reader should know: a value that must satisfy two conditions computed from each other, an object of the
repository's own class, and anything behind I/O are not built. No difference found on these inputs is not a statement
that there is none, and is never reported as one.
"""

from __future__ import annotations

import ast
import json
import random
import string

DEFAULTS = {"max_inputs": 20000, "max_text_chars": 200_000, "max_plan_mb": 24, "seed": 20261203}
STR_METHODS = {"strip", "lstrip", "rstrip", "lower", "upper", "casefold", "title", "capitalize", "swapcase", "replace", "split",
               "rsplit", "splitlines", "partition", "rpartition", "startswith", "endswith", "removeprefix", "removesuffix",
               "find", "rfind", "isdigit", "isalpha", "isalnum", "isupper", "islower", "isspace", "isnumeric", "isdecimal",
               "encode", "format", "join", "zfill", "ljust", "rjust", "center", "expandtabs", "translate"}
SAME_STR = {"strip", "lstrip", "rstrip", "lower", "upper", "casefold", "title", "capitalize", "swapcase", "replace",
            "removeprefix", "removesuffix", "zfill", "expandtabs"}       # the result is still "that text" for a comparison
AFFIX_METHODS = {"startswith", "endswith", "find", "rfind", "split", "rsplit", "partition", "rpartition", "removeprefix",
                 "removesuffix", "replace", "strip", "lstrip", "rstrip", "count", "index"}
DICT_METHODS = {"get", "items", "keys", "values", "pop", "setdefault", "update"}
PASS_THROUGH = {"str", "dict", "list", "tuple", "sorted", "reversed", "set", "frozenset", "iter", "deepcopy", "copy"}
REGEX_FUNCS = {"match", "search", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
BASE_STRINGS = ["", "a", " ", "A", "abc", " x ", "0", "1", "a b", "ABC", "Abc", "é", "a.b", "a/b", "-1", "1e3", "\n", "中文",
                "http://h", "https://h/v1/", "a,b", "a=b", "a_b", "A-B", "12", "1.5"]
PADDED = ["  hello  ", "\thello\n", "hello ", " hello", "Hello World", "hello\nworld", "  ", "hello\r\n", "  Hello  World  "]
_NO = object()


class Node:
    """What is known about one place in the arguments: a parameter, a key under it, an item of a list there."""

    __slots__ = ("keys", "item", "values", "affixes", "lens", "regexes", "kinds", "contains", "required")

    def __init__(self):
        self.keys: dict[str, Node] = {}
        self.item: Node | None = None
        self.values: list = []
        self.affixes: list[str] = []
        self.lens: list[int] = []
        self.regexes: list[str] = []
        self.kinds: set[str] = set()
        self.contains: list[str] = []
        self.required: set[str] = set()     # keys read as `x["k"]`: the code itself says they are there

    def child(self, k: str) -> "Node":
        return self.keys.setdefault(k, Node())

    def elem(self) -> "Node":
        if self.item is None:
            self.item = Node()
        return self.item


class _Const:
    def __init__(self, value):
        self.value = value


def _add(lst: list, v) -> None:
    if not any(type(x) is type(v) and x == v for x in lst):
        lst.append(v)


# --- what the code writes down ---------------------------------------------------------------------------------------------

class Module:
    def __init__(self, code: str):
        self.tree = ast.parse(code)
        self.funcs = {n.name: n for n in self.tree.body if isinstance(n, ast.FunctionDef)}
        self.consts: dict[str, object] = {}
        self.patterns: dict[str, str] = {}
        self.strings: list[str] = []
        self.ints: list[int] = []
        self.len_ints: list[int] = []
        self.regexes: list[str] = []
        for st in self.tree.body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None:
                targets = st.targets if isinstance(st, ast.Assign) else [st.target]
                if len(targets) == 1 and isinstance(targets[0], ast.Name):
                    v = self.literal(st.value)
                    if v is not _NO:
                        self.consts[targets[0].id] = v
                        if isinstance(v, int) and not isinstance(v, bool):
                            _add(self.len_ints, v)
                    p = self.regex_of(st.value)
                    if p is not None:
                        self.patterns[targets[0].id] = p
        docs = {id(n.body[0].value) for n in ast.walk(self.tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Constant) and id(n) not in docs:
                if isinstance(n.value, str) and 0 < len(n.value) <= 64:
                    _add(self.strings, n.value)
                elif isinstance(n.value, int) and not isinstance(n.value, bool) and abs(n.value) < 10 ** 9:
                    _add(self.ints, n.value)
            elif isinstance(n, ast.Call):
                p = self.regex_of(n)
                if p is not None:
                    _add(self.regexes, p)
                elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "re" \
                        and n.func.attr in REGEX_FUNCS and n.args:
                    p = self.literal(n.args[0])
                    if isinstance(p, str):
                        _add(self.regexes, p)
            elif isinstance(n, ast.Slice):
                for b in (n.lower, n.upper):
                    v = self.literal(b) if b is not None else _NO
                    if isinstance(v, int) and not isinstance(v, bool):
                        _add(self.len_ints, v)
            elif isinstance(n, ast.Compare) and any(isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == "len"
                                                    for x in [n.left, *n.comparators]):
                for x in [n.left, *n.comparators]:
                    v = self.literal(x)
                    if isinstance(v, int) and not isinstance(v, bool):
                        _add(self.len_ints, v)

    def literal(self, e):
        if isinstance(e, ast.Name):
            return self.consts.get(e.id, _NO)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in ("frozenset", "set", "tuple", "list") and len(e.args) == 1:
            return self.literal(e.args[0])
        if isinstance(e, (ast.Tuple, ast.List, ast.Set)):
            vals = [self.literal(x) for x in e.elts]
            return _NO if any(v is _NO for v in vals) else tuple(vals)
        try:
            return ast.literal_eval(e)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return _NO

    def regex_of(self, e) -> str | None:
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "compile" \
                and isinstance(e.func.value, ast.Name) and e.func.value.id in ("re", "regex") and e.args:
            p = self.literal(e.args[0])
            return p if isinstance(p, str) else None
        return None


class Flow:
    """Follows the parameters of one function through assignments, loops and helper calls, and writes on each place
    (Node) what the code does with it."""

    def __init__(self, mod: Module):
        self.mod = mod
        self.memo: dict = {}
        self.depth = 0
        self.loose_regex_targets = 0

    def run(self, fn: ast.FunctionDef, binds: dict):
        env = dict(binds)
        rets: list = []
        for st in fn.body:
            self.visit(st, env, rets)
        return next((r for r in rets if isinstance(r, Node)), None)

    def const(self, e, env):
        if isinstance(e, ast.Name) and isinstance(env.get(e.id), _Const):
            return env[e.id].value
        if isinstance(e, ast.Name) and e.id in env:
            return _NO
        return self.mod.literal(e)

    def resolve(self, e, env):
        if isinstance(e, ast.Name):
            v = env.get(e.id)
            return v if isinstance(v, Node) else None
        if isinstance(e, ast.Await):
            return self.resolve(e.value, env)
        if isinstance(e, ast.NamedExpr):
            r = self.resolve(e.value, env)
            if isinstance(e.target, ast.Name) and r is not None:
                env[e.target.id] = r
            return r
        if isinstance(e, ast.BoolOp):
            return next((r for r in (self.resolve(v, env) for v in e.values) if r is not None), None)
        if isinstance(e, ast.IfExp):
            return self.resolve(e.body, env) or self.resolve(e.orelse, env)
        if isinstance(e, ast.Subscript):
            base = self.resolve(e.value, env)
            if base is None:
                return None
            if isinstance(e.slice, ast.Slice):
                return base
            k = self.const(e.slice, env)
            if isinstance(k, str):
                base.kinds.add("dict")
                if isinstance(e.ctx, ast.Load):
                    base.required.add(k)
                return base.child(k)
            return base.elem()
        if isinstance(e, ast.Call):
            f = e.func
            if isinstance(f, ast.Attribute):
                base = self.resolve(f.value, env)
                if base is None:
                    return None
                if f.attr in ("get", "pop", "setdefault") and e.args:
                    k = self.const(e.args[0], env)
                    if isinstance(k, str):
                        base.kinds.add("dict")
                        return base.child(k)
                    return None
                if f.attr in SAME_STR or f.attr == "copy":
                    return base
                if f.attr == "values":
                    return base      # iterated: its items are the dictionary's values
                return None
            if isinstance(f, ast.Name):
                if f.id in PASS_THROUGH and len(e.args) == 1:
                    return self.resolve(e.args[0], env)
                if f.id == "cast" and len(e.args) == 2:
                    return self.resolve(e.args[1], env)
                if f.id in self.mod.funcs:
                    return self.helper(e, env)
        return None

    def helper(self, call: ast.Call, env):
        fn = self.mod.funcs[call.func.id]
        params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
        binds = {}
        pairs = list(zip(params, call.args)) + [(k.arg, k.value) for k in call.keywords if k.arg]
        for p, a in pairs:
            r = self.resolve(a, env)
            if r is None:
                c = self.const(a, env)
                r = _Const(c) if c is not _NO else None
            if r is not None:
                binds[p] = r
        if not any(isinstance(v, Node) for v in binds.values()):
            return None
        key = (fn.name, tuple(sorted((k, id(v) if isinstance(v, Node) else repr(v.value)) for k, v in binds.items())))
        if key in self.memo:
            return self.memo[key]
        if self.depth >= 5:
            return None
        self.memo[key] = None
        self.depth += 1
        try:
            self.memo[key] = self.run(fn, binds)
        finally:
            self.depth -= 1
        return self.memo[key]

    def bind_iter(self, target, it, env) -> None:
        """`for target in it`: the names of target are items of what `it` is."""
        inner = it
        second = False
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate" and it.args:
            inner, second = it.args[0], True
        elif isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr == "items":
            inner, second = it.func.value, True
        base = self.resolve(inner, env)
        if base is None:
            return
        if second:
            if isinstance(target, ast.Tuple) and len(target.elts) == 2 and isinstance(target.elts[1], ast.Name):
                env[target.elts[1].id] = base.elem()
        elif isinstance(target, ast.Name):
            env[target.id] = base.elem()

    def visit(self, n, env, rets) -> None:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            if n.value is None:
                return
            self.visit(n.value, env, rets)
            r = self.resolve(n.value, env)
            c = self.const(n.value, env) if r is None else _NO
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(t, ast.Name):
                    if r is not None:
                        env[t.id] = r
                    elif c is not _NO:
                        env[t.id] = _Const(c)
                    else:
                        env.pop(t.id, None)
                else:
                    self.visit(t, env, rets)
            return
        if isinstance(n, (ast.For, ast.AsyncFor)):
            self.visit(n.iter, env, rets)
            self.bind_iter(n.target, n.iter, env)
            for s in n.body + n.orelse:
                self.visit(s, env, rets)
            return
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for g in n.generators:
                self.visit(g.iter, env, rets)
                self.bind_iter(g.target, g.iter, env)
                for c in g.ifs:
                    self.visit(c, env, rets)
            for part in ([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]):
                self.visit(part, env, rets)
            return
        if isinstance(n, ast.Return) and n.value is not None:
            self.visit(n.value, env, rets)
            rets.append(self.resolve(n.value, env))
            return
        if isinstance(n, ast.Compare):
            self.compare(n, env)
        elif isinstance(n, ast.Call):
            self.call(n, env)
        elif isinstance(n, ast.Subscript):
            base = self.resolve(n.value, env)
            if base is not None and isinstance(n.slice, ast.Slice):
                for b in (n.slice.lower, n.slice.upper):
                    v = self.const(b, env) if b is not None else _NO
                    if isinstance(v, int) and not isinstance(v, bool):
                        _add(base.lens, abs(v))
            else:
                self.resolve(n, env)
        elif isinstance(n, ast.BinOp):
            for x, y in ((n.left, n.right), (n.right, n.left)):
                v = self.const(y, env)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    r = self.resolve(x, env)
                    if r is not None:
                        r.kinds.add("number")
        for c in ast.iter_child_nodes(n):
            self.visit(c, env, rets)

    def compare(self, n: ast.Compare, env) -> None:
        sides = [n.left, *n.comparators]
        for (a, b), op in zip(zip(sides, sides[1:]), n.ops):
            for x, y, left in ((a, b, True), (b, a, False)):
                if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == "len" and x.args:
                    r, c = self.resolve(x.args[0], env), self.const(y, env)
                    if r is not None:
                        r.kinds.add("sized")
                        if isinstance(c, int) and not isinstance(c, bool):
                            _add(r.lens, c)
                    continue
                r = self.resolve(x, env)
                if r is None:
                    continue
                c = self.const(y, env)
                if c is _NO:
                    continue
                if isinstance(op, (ast.In, ast.NotIn)):
                    if left:
                        if isinstance(c, str):
                            _add(r.affixes, c)
                        elif isinstance(c, (tuple, list, set, frozenset, dict)):
                            for v in sorted(c, key=repr):
                                _add(r.values, v)
                    elif isinstance(c, str):
                        _add(r.contains, c)
                elif isinstance(c, (str, int, float, bool)) or c is None:
                    _add(r.values, c)

    def call(self, n: ast.Call, env) -> None:
        f = n.func
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and (f.value.id in self.mod.patterns or f.value.id == "re") and f.attr in REGEX_FUNCS:
                compiled = f.value.id in self.mod.patterns
                pat = self.mod.patterns[f.value.id] if compiled else (self.const(n.args[0], env) if n.args else _NO)
                at = (1 if f.attr in ("sub", "subn") else 0) + (0 if compiled else 1)
                r = self.resolve(n.args[at], env) if len(n.args) > at else None
                if isinstance(pat, str) and r is not None:
                    r.kinds.add("str")
                    _add(r.regexes, pat)
                return
            base = self.resolve(f.value, env)
            if base is None:
                # a local list the argument's items are put into: its items are those items (`batch.append(message)`)
                if f.attr == "append" and isinstance(f.value, ast.Name) and len(n.args) == 1:
                    item = self.resolve(n.args[0], env)
                    if item is not None:
                        box = Node()
                        box.item = item
                        env[f.value.id] = box
                return
            if f.attr in STR_METHODS:
                base.kinds.add("str")
                if f.attr in AFFIX_METHODS:
                    for a in n.args:
                        c = self.const(a, env)
                        for v in (c if isinstance(c, tuple) else [c]):
                            if isinstance(v, str) and v:
                                _add(base.affixes, v)
            elif f.attr in DICT_METHODS:
                base.kinds.add("dict")
            elif f.attr in ("append", "extend", "insert"):
                base.kinds.add("list")
        elif isinstance(f, ast.Name):
            if f.id == "isinstance" and len(n.args) == 2:
                r = self.resolve(n.args[0], env)
                if r is not None:
                    names = [x.id for x in ([n.args[1]] if isinstance(n.args[1], ast.Name) else getattr(n.args[1], "elts", []))
                             if isinstance(x, ast.Name)]
                    r.kinds.update(k for k in names if k in ("str", "dict", "list", "int", "float", "bool", "tuple"))
            elif f.id == "len" and n.args:
                r = self.resolve(n.args[0], env)
                if r is not None:
                    r.kinds.add("sized")
            elif f.id in ("int", "float") and n.args:
                r = self.resolve(n.args[0], env)
                if r is not None:
                    r.kinds.add("numeric_text")
            elif f.id in self.mod.funcs:
                self.helper(n, env)


def _merge(a: Node, b: Node) -> Node:
    for k, v in b.keys.items():
        if k in a.keys:
            _merge(a.keys[k], v)
        else:
            a.keys[k] = v
    if b.item is not None:
        a.item = _merge(a.item, b.item) if a.item is not None else b.item
    for name in ("values", "affixes", "lens", "regexes", "contains"):
        for v in getattr(b, name):
            _add(getattr(a, name), v)
    a.kinds |= b.kinds
    a.required |= b.required
    return a


def _settle(n: Node, seen: set | None = None) -> None:
    """`"k" in x`: a key when x is used as a dictionary, else a piece of text."""
    seen = seen if seen is not None else set()
    if id(n) in seen:
        return
    seen.add(id(n))
    for c in n.contains:
        if n.keys or "dict" in n.kinds:
            n.child(c)
        else:
            _add(n.affixes, c)
    for k in list(n.keys.values()) + ([n.item] if n.item is not None else []):
        _settle(k, seen)


# --- values ------------------------------------------------------------------------------------------------------------------

def interleave(*lists) -> list:
    """Round robin over the lists, the first of each first: a cut keeps something of every kind."""
    out, seen = [], set()
    its = [iter(x) for x in lists]
    while its:
        alive = []
        for it in its:
            v = next(it, _NO)
            if v is _NO:
                continue
            alive.append(it)
            k = _key(v)
            if k not in seen:
                seen.add(k)
                out.append(v)
        its = alive
    return out


def _key(v) -> str:
    try:
        return json.dumps(v, sort_keys=True, default=repr)
    except (TypeError, ValueError):
        return repr(v)


class Gen:
    def __init__(self, mods: list[Module], cfg: dict):
        self.cfg = cfg
        self.rng = random.Random(int(cfg["seed"]))
        self.max_text = int(cfg["max_text_chars"])
        self.lits: list[str] = []
        self.regexes: list[str] = []
        lens: list[int] = []
        ints: list[int] = []
        for m in mods:
            for s in m.strings:
                _add(self.lits, s)
            for r in list(m.patterns.values()) + m.regexes:
                _add(self.regexes, r)
            for i in m.len_ints:
                _add(lens, i)
            for i in m.ints:
                _add(ints, i)
        self.ints = ints
        self.len_ints = [i for i in lens if 2 <= i <= self.max_text] + [i for i in ints if 2 <= i <= self.max_text and i not in lens]
        self._regex_cache: dict[str, list[str]] = {}
        small = sorted({i + d for i in ints if 1 <= i <= 12 for d in (-1, 0, 1)} | {1, 2, 3, 4, 5, 6, 8})
        digit_lits = [s for s in self.lits if s.isdigit()][:6]
        self.stems = list(dict.fromkeys(["1234567890123456"[:k] for k in small if 1 <= k <= 16] + digit_lits + ["a", "AB"]))
        punct = [c for s in self.lits for c in s if c in ".-_:/@#$ ,;=+"]
        self.seps = list(dict.fromkeys(["."] + sorted(set(punct), key=lambda c: -punct.count(c))[:3] + [""]))

    # text -----------------------------------------------------------------------------------------------------------------
    def lengths(self, own: list[int], few: bool) -> list[str]:
        out = []
        ns = list(dict.fromkeys([i for i in own if 2 <= i <= self.max_text] + self.len_ints))[: 6 if few else 16]
        for n in ns:
            out += ["a" * (n + 1), "a" * n, "a" * (n - 1)]
            if not few:
                out.append(("ab " * (n // 3 + 2))[: n + 1])
                if n <= 16:
                    out += ["1" * n, "1" * (n + 1)]
        return out

    def members(self, pattern: str) -> list[str]:
        if pattern not in self._regex_cache:
            got: list[str] = []
            try:
                from .kinds.regex import syntax
                got = [s for s in syntax.corpus(syntax.parse(pattern, "python"), self.rng, 80) if isinstance(s, str)]
            except Exception:       # noqa: BLE001 -- a pattern the regex kind does not read: no members, the other inputs stay
                got = []
            self._regex_cache[pattern] = got
        return self._regex_cache[pattern]

    def variants(self, lits: list[str]) -> list[str]:
        out = []
        for fn in (str.lower, str.upper, lambda s: " " + s + " ", str.title, lambda s: s + "x", lambda s: "x" + s, str.swapcase,
                   lambda s: s + " ", lambda s: s + s):
            out += [fn(s) for s in lits]
        return out

    def joined(self, lits: list[str]) -> list[str]:
        """Each short literal, in each case, joined to a digit run or a short stem with the separators the code writes."""
        short = [s for s in lits if len(s) <= 10 and any(c.isalnum() for c in s)]
        out = []
        for case in (str.lower, str.upper, lambda s: s, str.title):
            for sep in self.seps:
                for stem in self.stems:
                    for s in short:
                        v = case(s)
                        glue = "" if v[:1] in string.punctuation else sep
                        out.append(stem + glue + v)
                        if sep == self.seps[0]:
                            out.append(v + ("" if v[-1:] in string.punctuation else sep) + stem)
        return out

    def strings(self, node: Node | None, few: bool = False) -> list[str]:
        own = [v for v in (node.values if node else []) if isinstance(v, str)] + (node.affixes if node else [])
        lits = list(dict.fromkeys(own + (self.lits[:12] if few else self.lits)))
        pats = list(dict.fromkeys((node.regexes if node else []) + ([] if few and node and node.regexes else self.regexes)))[: 4 if few else 12]
        regex = interleave(*[self.members(p) for p in pats])
        regex += [f(s) for f in (str.lower, str.upper, str.swapcase) for s in regex[:40]]
        numeric = ["1", "12", "-3", "1.5", "0", "1e3", " 7 ", "abc"] if node and "numeric_text" in node.kinds else []
        glue = []
        if lits and not few:
            for _ in range(300):
                a, b = self.rng.choice(lits), self.rng.choice(lits)
                glue.append(a + self.rng.choice(["", ".", " ", "-", self.rng.choice(self.stems)]) + b)
        out = interleave(BASE_STRINGS[: 8 if few else None], own, numeric, lits, self.lengths(node.lens if node else [], few), PADDED,
                         self.variants(own or lits[:6]) if few else self.variants(lits), regex, self.joined(own if few else lits), glue)
        return out[:60] if few else out

    # numbers --------------------------------------------------------------------------------------------------------------
    def ints_for(self, node: Node | None) -> list[int]:
        own = [v for v in (node.values if node else []) if isinstance(v, int) and not isinstance(v, bool)]
        near = [i + d for i in own + self.ints[:40] for d in (0, -1, 1)]
        return list(dict.fromkeys([0, 1, -1, 2, *near, 7, 10, 100, 255, 2 ** 31, -2 ** 31]))

    # places -----------------------------------------------------------------------------------------------------------------
    def leaf(self, node: Node, vtype=None, depth: int = 0) -> list[tuple]:
        """[(value, guess)] for one place whose type comes from use (or from `vtype`, a declared value type)."""
        if vtype is not None and not _is_any(vtype):
            got = self.typed(vtype, node, depth + 1)
            if got is not None:
                return got
        if depth > 6:
            return [("a", False)]
        if node.keys or "dict" in node.kinds:
            return self.dicts(node, depth=depth + 1)
        if node.item is not None or "list" in node.kinds or "tuple" in node.kinds:
            return self.lists(node, None, depth + 1)
        lit = [(v, False) for v in node.values if not isinstance(v, str)]
        nums = [(v, False) for v in self.ints_for(node)[:12]] if "number" in node.kinds or "int" in node.kinds or \
            any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in node.values) else []
        texty = bool({"str", "sized", "numeric_text"} & node.kinds or node.affixes or node.regexes
                     or any(isinstance(v, str) for v in node.values))
        strs = [(s, False) for s in self.strings(node, few=True)] if texty or not nums else []
        guesses = [(None, "str" in node.kinds), (0, True), (True, True), ([], True), ({}, True), (["a"], True), ({"a": 1}, True), (1.5, True)]
        return interleave(strs[:6], lit, nums, strs[6:], [(v, g) for v, g in guesses])

    def dicts(self, node: Node, vtype=None, depth: int = 0, cap: int = 400) -> list[tuple]:
        kids = list(node.keys.items())
        if not kids:
            if vtype is not None and not _is_any(vtype):
                vals = (self.typed(vtype, Node(), depth + 1) or [("a", False)])[:8]
                return [({}, False)] + [({"a": v}, g) for v, g in vals] + [({"a": vals[0][0], "b": vals[-1][0]}, False)]
            return [({}, False), ({"a": "b"}, False), ({"a": 1}, True), ({"k": " v "}, False), ({"a": None}, True), ({"a": {"b": "c"}}, True)]
        vals = {k: self.leaf(c, vtype, depth) for k, c in kids}
        gates = [k for k, c in kids if c.values and not c.keys and c.item is None]
        gate_vals = {k: [v for v in node.keys[k].values] for k in gates}
        base = {k: (gate_vals[k][0] if k in gates else vals[k][0][0]) for k, _ in kids}
        single = interleave(*[[({**base, k: v}, g) for v, g in vals[k]] for k, _ in kids])
        missing = [({x: y for x, y in base.items() if x != k}, False) for k, _ in kids]
        under = []
        for g in gates:
            for lit in gate_vals[g][1:]:
                rows = [[({**base, g: lit, k: v}, gs) for v, gs in vals[k]] for k, _ in kids if k != g]
                under.append(interleave(*rows))
        only = [({k: v}, g) for k, _ in kids for v, g in vals[k][:4]]
        out = interleave([({}, False), (base, False)], single, interleave(*under), missing, only)
        # a dictionary without a key the code reads as `x["k"]` is a guess: the code says the key is always there
        return [(d, g or bool(node.required - d.keys())) for d, g in out[:cap]]

    def lists(self, node: Node, etype, depth: int = 0, cap: int = 300) -> list[tuple]:
        item = node.item if node.item is not None else Node()
        iv = (self.typed(etype, item, depth + 1) if etype is not None and not _is_any(etype) else None) or self.leaf(item, None, depth)
        iv = iv[:cap]
        one = [([v], g) for v, g in iv]
        two = [([a[0], b[0]], a[1] or b[1]) for a, b in zip(iv[:40], iv[1:41])] + [([v, v], g) for v, g in iv[:20]]
        return interleave([([], False)], one, two, [([v[0] for v in iv[:3]], any(v[1] for v in iv[:3]))])[:cap * 2]

    def typed(self, ann, node: Node, depth: int = 0) -> list[tuple] | None:
        """[(value, guess)] for a declared type, or None when values of it cannot be made."""
        if depth > 8:
            return None
        if ann is None:
            return self.inferred(node, depth)
        if isinstance(ann, ast.Constant):
            if ann.value is None:
                return [(None, False)]
            if isinstance(ann.value, str):
                try:
                    return self.typed(ast.parse(ann.value, mode="eval").body, node, depth)
                except SyntaxError:
                    return None
            return None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            parts = [self.typed(x, node, depth + 1) for x in (ann.left, ann.right)]
            return None if any(p is None for p in parts) else interleave(*parts)
        name = _ann_name(ann)
        args = []
        if isinstance(ann, ast.Subscript):
            args = list(ann.slice.elts) if isinstance(ann.slice, ast.Tuple) else [ann.slice]
        if name == "Optional" and args:
            inner = self.typed(args[0], node, depth + 1)
            return None if inner is None else interleave(inner[:3], [(None, False)], inner[3:])
        if name == "Union" and args:
            parts = [self.typed(x, node, depth + 1) for x in args]
            return None if any(p is None for p in parts) else interleave(*parts)
        if name == "Literal" and args:
            vals = [self.mod_literal(x) for x in args]
            return None if any(v is _NO for v in vals) else [(v, False) for v in vals]
        if name == "Annotated" and args:
            return self.typed(args[0], node, depth + 1)
        if name == "str":
            return [(s, False) for s in self.strings(node, few=depth > 1)]
        if name == "int":
            return [(v, False) for v in self.ints_for(node)]
        if name == "float":
            return [(v, False) for v in dict.fromkeys([0.0, 1.0, -1.0, 0.5, 1e-9, 1e12, *[float(i) for i in self.ints_for(node)[:30]], 0.1, 99.99])]
        if name == "bool":
            return [(True, False), (False, False)]
        if name in ("dict", "Dict", "Mapping", "MutableMapping"):
            return self.dicts(node, args[1] if len(args) == 2 else None, depth, cap=10 ** 9 if depth == 0 else 400)
        if name in ("list", "List", "Sequence", "Iterable", "Collection", "MutableSequence", "set", "Set", "frozenset", "FrozenSet",
                    "tuple", "Tuple", "AbstractSet"):
            return self.lists(node, args[0] if args else None, depth)
        if name in ("Any", "object"):
            return self.inferred(node, depth)
        return None

    @staticmethod
    def mod_literal(e):
        try:
            return ast.literal_eval(e)
        except (ValueError, TypeError, SyntaxError):
            return _NO

    def inferred(self, node: Node, depth: int) -> list[tuple]:
        """No declared type: the type the code uses the value as; with no use at all every value is a guess."""
        if node.keys or "dict" in node.kinds:
            return self.dicts(node, depth=depth, cap=10 ** 9 if depth == 0 else 400)
        if node.item is not None or "list" in node.kinds:
            return self.lists(node, None, depth)
        known = bool(node.kinds or node.values or node.affixes or node.regexes)
        if "number" in node.kinds or (node.values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in node.values)):
            return [(v, False) for v in self.ints_for(node)]
        strs = [(s, not known) for s in self.strings(node, few=depth > 1)]
        other = [(None, True), (0, True), (1, True), ([], True), ({}, True), (1.5, True), (True, True)]
        return interleave(strs[:10], other, strs[10:])


def _ann_name(ann) -> str:
    if isinstance(ann, ast.Subscript):
        return _ann_name(ann.value)
    if isinstance(ann, ast.Attribute):
        return ann.attr
    return ann.id if isinstance(ann, ast.Name) else ""


def _is_any(ann) -> bool:
    return _ann_name(ann) in ("Any", "object")


def _conv(ann) -> str:
    if isinstance(ann, ast.Subscript) and _ann_name(ann) == "Optional":
        s = ann.slice
        return _conv(s.elts[0] if isinstance(s, ast.Tuple) and s.elts else s)
    name = _ann_name(ann) if ann is not None else ""
    return {"tuple": "tuple", "Tuple": "tuple", "set": "set", "Set": "set", "frozenset": "frozenset", "FrozenSet": "frozenset",
            "AbstractSet": "set"}.get(name, "")


def plan(old_code: str, new_code: str, func: str, settings: dict | None = None) -> dict:
    """{func, params: [{name, kw, conv}], inputs: [{a: [...], g: 0|1}]} or {cannot: code, why}."""
    cfg = {**DEFAULTS, **{k: v for k, v in (settings or {}).items() if k in DEFAULTS and v}}
    try:
        mods = [Module(old_code), Module(new_code)]
    except SyntaxError:
        return {"cannot": "cannot_lift", "why": "syntax"}
    fn = mods[1].funcs.get(func)
    if fn is None or func not in mods[0].funcs:
        return {"cannot": "cannot_lift", "why": func}
    a = fn.args
    named = [(x, False) for x in a.posonlyargs + a.args] + [(x, True) for x in a.kwonlyargs]
    if not named:
        return {"cannot": "inputs_not_generatable", "why": "no parameters"}
    roots = {x.arg: Node() for x, _ in named}
    for m in mods:
        f = m.funcs[func]
        own = {x.arg: Node() for x in f.args.posonlyargs + f.args.args + f.args.kwonlyargs}
        Flow(m).run(f, dict(own))
        for k, n in own.items():
            if k in roots:
                _merge(roots[k], n)
    for n in roots.values():
        _settle(n)
    gen = Gen(mods, cfg)
    cols, params = [], []
    for x, kw in named:
        vals = gen.typed(x.annotation, roots[x.arg])
        if not vals:
            return {"cannot": "inputs_not_generatable", "why": f"{x.arg}: {ast.unparse(x.annotation) if x.annotation else 'no type'}"[:80]}
        cols.append(vals)
        params.append({"name": x.arg, "kw": kw, "conv": _conv(x.annotation)})
    limit = int(cfg["max_inputs"])
    if len(cols) == 1:
        rows = [([v], g) for v, g in cols[0]]
    else:
        first = [c[0] for c in cols]
        one_at = interleave(*[[([*[f[0] for f in first[:i]], v, *[f[0] for f in first[i + 1:]]], g or any(f[1] for f in first))
                               for v, g in c] for i, c in enumerate(cols)])
        k = max(2, int(limit ** (1 / len(cols))) // 2)
        import itertools
        prod = [([v for v, _ in combo], any(g for _, g in combo)) for combo in itertools.islice(itertools.product(*[c[:k] for c in cols]), limit)]
        rows = interleave(one_at, prod)
    inputs, size, room = [], 0, int(cfg["max_plan_mb"]) << 20
    for args, g in rows:
        if len(inputs) >= limit:
            break
        try:
            n = len(json.dumps(args))
        except (TypeError, ValueError):
            continue
        if size + n > room:
            continue
        size += n
        inputs.append({"a": args, "g": 1 if g else 0})
    if not inputs:
        return {"cannot": "inputs_not_generatable", "why": "no inputs"}
    return {"func": func, "params": params, "inputs": inputs}


__all__ = ["plan", "DEFAULTS"]
