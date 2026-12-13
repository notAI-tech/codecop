"""Python call-site extractor.

Finds calls whose argument is SQL and resolves that argument statically:
string literals, f-strings, implicit and `+` concatenation, `.format()`, `%`
formatting, local variables (including `sql += ...`), module and class
constants, and constants imported from other files.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from .base import LangRules, RawSite, Sink, is_test_path, looks_like_sql, part_text, read_text, trim
from .base import walk_tree

LANG = Language(tree_sitter_python.language())
CONST_NAME = re.compile(r"^_{0,2}[A-Z][A-Z0-9_]*$")
# How many steps of indirection one SQL argument is followed through. A setting: `[discover] python_resolve_depth`.
DEFAULT_MAX_DEPTH = 6
MAX_DEPTH = DEFAULT_MAX_DEPTH
# The most complete statements one call site is split into when its SQL is assembled in mutually exclusive
# branches (if / elif / else). Past it the branches become one run-time part. A setting: `[discover] max_variants`.
DEFAULT_MAX_VARIANTS = 12
MAX_VARIANTS = DEFAULT_MAX_VARIANTS
FUNC_TYPES = ("function_definition", "lambda")
LOOP_TYPES = ("for_statement", "while_statement", "list_comprehension", "generator_expression",
              "set_comprehension", "dictionary_comprehension")
ESCAPES = {"\\n": "\n", "\\t": "\t", "\\\\": "\\", '\\"': '"', "\\'": "'", "\\\n": ""}
ESCAPE_RE = re.compile(r"\\(?:n|t|\\|\"|'|\n)")
# Every node a file's passes look for, found by one query instead of one walk of the whole tree per pass.
INDEX_QUERY = Query(LANG, "(call) @call (string) @string (function_definition) @func (lambda) @lambda "
                          "(assignment) @assign (import_statement) @import (import_from_statement) @import")


def _doc_order(nodes: list[Node]) -> list[Node]:
    """Nodes in the order a depth-first walk meets them: by start, an enclosing node before what it encloses."""
    return sorted(nodes, key=lambda n: (n.start_byte, -n.end_byte))


class Res:
    """A resolved string: text with «expr» placeholders, and how it was reached."""

    __slots__ = ("text", "dynamic", "via_name", "alts")

    def __init__(self, text: str, dynamic: bool = False, via_name: bool = False, alts: list[str] | None = None):
        self.text = text
        self.dynamic = dynamic
        self.via_name = via_name
        # complete alternative texts of this value, one per mutually exclusive branch; `text` then has a
        # run-time part where they differ
        self.alts = alts

    @property
    def resolution(self) -> str:
        if self.dynamic:
            return "template"
        return "constant" if self.via_name else "literal"


def _txt(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _ph(node: Node) -> Res:
    return Res("«" + part_text(_txt(node)).replace("»", ">") + "»", dynamic=True)


def _walk(node: Node, stop: tuple[str, ...] = ()):
    """Depth-first over descendants, not descending into node types in `stop`."""
    return walk_tree(node, stop)


class PyFile:
    def __init__(self, rel: str, src: bytes, global_consts: dict[str, set[str]]):
        self.rel = rel
        self.tree = Parser(LANG).parse(src)
        self.root = self.tree.root_node
        self.global_consts = global_consts
        self.module_assigns: dict[str, Node] = {}
        self.imports: set[str] = set()
        self.from_modules: list[tuple[int, str]] = []     # `from ..pkg.mod import x`: (dots, "pkg.mod")
        self.helper_engine = ""     # the one engine of the repository's own modules it imports from (extract)
        self.funcs: dict[str, Node] = {}
        self.consumed: set[int] = set()        # string nodes already attached to a reported site
        self.used_globals: set[str] = set()    # values of constants taken from other files
        self._resolving: set[int] = set()
        self._scope_cache: dict[int, dict[str, list[Node]]] = {}
        self._index_module()

    # ---- indexing -------------------------------------------------------
    def _index_module(self) -> None:
        caps = QueryCursor(INDEX_QUERY).captures(self.root)
        # every call and every string of the file in document order, for `wrappers` and `sites`
        self.calls: list[Node] = _doc_order(caps.get("call", []))
        self.strings: list[Node] = _doc_order(caps.get("string", []))
        funcs = _doc_order(caps.get("func", []))
        for n in funcs:
            nm = n.child_by_field_name("name")
            if nm is not None:
                self.funcs.setdefault(_txt(nm), n)
        # assignments and imports outside every function and lambda: spans of the outermost ones, then a lookup
        spans: list[tuple[int, int]] = []
        for n in _doc_order(funcs + caps.get("lambda", [])):
            if not spans or n.start_byte >= spans[-1][1]:
                spans.append((n.start_byte, n.end_byte))
        starts = [a for a, _ in spans]

        def at_module_level(n: Node) -> bool:
            i = bisect_right(starts, n.start_byte) - 1
            return i < 0 or n.start_byte >= spans[i][1]

        for n in _doc_order(caps.get("assign", [])):
            if at_module_level(n):
                left = n.child_by_field_name("left")
                right = n.child_by_field_name("right")
                if left is not None and right is not None and left.type == "identifier":
                    self.module_assigns.setdefault(_txt(left), right)
        for n in caps.get("import", []):
            if at_module_level(n):
                for name in re.findall(r"[A-Za-z_][\w.]*", _txt(n)):
                    self.imports.add(name.split(".")[0])
                m = FROM_IMPORT.match(_txt(n))
                if m:
                    self.from_modules.append((len(m.group(1)), m.group(2)))

    def module_constants(self) -> dict[str, str]:
        """Module- and class-level NAME = "..." values that resolve fully."""
        out = {}
        for name, node in self.module_assigns.items():
            if not CONST_NAME.match(name):
                continue
            r = self.resolve(node, None, 0)
            if r is not None and not r.dynamic and r.text:
                out[name] = r.text
        return out

    def _scope_assigns(self, func: Node) -> dict[str, list[Node]]:
        cached = self._scope_cache.get(func.id)
        if cached is None:
            cached = defaultdict(list)
            body = func.child_by_field_name("body") or func
            for n in _walk(body, stop=FUNC_TYPES):
                if n.type in ("assignment", "augmented_assignment"):
                    left = n.child_by_field_name("left")
                    if left is not None and left.type == "identifier":
                        cached[_txt(left)].append(n)
            self._scope_cache[func.id] = cached
        return cached

    # ---- resolution -----------------------------------------------------
    def resolve(self, node: Node | None, at: Node | None, depth: int) -> Res | None:
        """Resolve an expression to SQL text. `at` is the call it feeds, used to
        pick the assignments that precede it. Returns None when nothing is known."""
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t == "string":
            return self._string(node, at, depth)
        if t == "concatenated_string":
            return self._join([self.resolve(c, at, depth) or _ph(c) for c in node.named_children if c.type == "string"])
        if t == "parenthesized_expression":
            return self.resolve(node.named_children[0], at, depth) if node.named_children else None
        if t == "binary_operator":
            op = node.child_by_field_name("operator")
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if op is not None and _txt(op) == "+":
                l, r = self.resolve(left, at, depth), self.resolve(right, at, depth)
                if l is None and r is None:
                    return None
                return self._join([l or _ph(left), r or _ph(right)])
            if op is not None and _txt(op) == "%":
                l = self.resolve(left, at, depth)
                if l is None:
                    return None
                # %s / %d with a tuple on the right is Python formatting; %(name)s stays (driver params)
                return Res(re.sub(r"%[sdr]", "«%»", l.text), True, l.via_name) if re.search(r"%[sdr]", l.text) else l
            return None
        if t == "identifier":
            return self._name(node, at, depth)
        if t == "attribute":
            attr = node.child_by_field_name("attribute")
            if attr is not None and CONST_NAME.match(_txt(attr)):
                return self._global(_txt(attr))
            return None
        if t == "conditional_expression":
            for c in node.named_children:
                r = self.resolve(c, at, depth)
                if r is not None and len(r.text) > 8:
                    return Res(r.text, True, r.via_name)
            return None
        if t == "await":
            return self.resolve(node.named_children[0], at, depth) if node.named_children else None
        if t == "call":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "attribute":
                method = _txt(fn.child_by_field_name("attribute"))
                obj = fn.child_by_field_name("object")
                if method == "format":
                    base = self.resolve(obj, at, depth)
                    if base is None:
                        return None
                    text = re.sub(r"(?<!\{)\{(\w*)\}(?!\})", lambda m: "«" + (m.group(1) or "arg") + "»", base.text)
                    return Res(text.replace("{{", "{").replace("}}", "}"), True, base.via_name)
                if method in ("strip", "lstrip", "rstrip", "replace", "dedent", "lower", "upper"):
                    base = self.resolve(obj, at, depth)
                    if base is not None and method == "replace":
                        return Res(base.text, True, base.via_name)
                    return base
            # a helper defined in this file that returns the SQL: resolve its return value
            callee = _txt(fn) if fn is not None and fn.type == "identifier" else (
                _txt(fn.child_by_field_name("attribute")) if fn is not None and fn.type == "attribute"
                and _txt(fn.child_by_field_name("object")) in ("self", "cls") else "")
            target = self.funcs.get(callee) if callee else None
            if target is not None and target.id not in self._resolving:
                self._resolving.add(target.id)
                try:
                    found = []
                    body = target.child_by_field_name("body")
                    for n in (_walk(body, stop=FUNC_TYPES) if body is not None else ()):
                        if n.type == "return_statement" and n.named_children:
                            r = self.resolve(n.named_children[0], n, depth + 1)
                            if r is not None and looks_like_sql(r.text, any_case=True):
                                found.append(r)
                    if found:
                        return Res(found[-1].text, True, True)
                finally:
                    self._resolving.discard(target.id)
            # textwrap.dedent("..."), text("..."), wrap_sql(sql): unwrap a single SQL argument
            args = node.child_by_field_name("arguments")
            if args is not None and len(args.named_children) == 1:
                inner = self.resolve(args.named_children[0], at, depth + 1)
                if inner is not None and looks_like_sql(inner.text, any_case=True):
                    return inner
        return None

    def _join(self, parts: list[Res]) -> Res:
        return Res("".join(p.text for p in parts), any(p.dynamic for p in parts), any(p.via_name for p in parts))

    def _string(self, node: Node, at: Node | None, depth: int) -> Res:
        prefix = ""
        for c in node.children:
            if c.type == "string_start":
                prefix = _txt(c).rstrip("'\"").lower()
        is_f, is_raw = "f" in prefix, "r" in prefix
        parts: list[Res] = []
        for c in node.children:
            if c.type == "string_content":
                s = _txt(c)
                if not is_raw:
                    s = ESCAPE_RE.sub(lambda m: ESCAPES[m.group(0)], s)
                if is_f:
                    s = s.replace("{{", "{").replace("}}", "}")
                parts.append(Res(s))
            elif c.type == "interpolation":
                expr = c.child_by_field_name("expression") or (c.named_children[0] if c.named_children else None)
                r = None
                if expr is not None and expr.type in ("identifier", "attribute"):
                    r = self.resolve(expr, at, depth + 1)
                    if r is not None:
                        r = Res(r.text, r.dynamic, True)
                parts.append(r or _ph(expr or c))
        return self._join(parts) if parts else Res("")

    def _name(self, node: Node, at: Node | None, depth: int) -> Res | None:
        name = _txt(node)
        anchor = at or node
        func = self._enclosing(anchor, FUNC_TYPES)
        if func is not None:
            assigns = [a for a in self._scope_assigns(func).get(name, []) if a.end_byte <= anchor.start_byte]
            if assigns:
                last_plain = max((i for i, a in enumerate(assigns) if a.type == "assignment"), default=None)
                if last_plain is None:
                    return None
                key = assigns[last_plain].id
                if key in self._resolving:
                    return None
                self._resolving.add(key)
                try:
                    base = self.resolve(assigns[last_plain].child_by_field_name("right"), assigns[last_plain], depth + 1)
                    if base is None:
                        return None
                    # (append, its piece, its arm): `+=` in different arms of one if / elif / else are
                    # alternatives, never one text
                    pieces: list[tuple[Node, Res, tuple[int, int] | None]] = []
                    for a in assigns[last_plain + 1:]:
                        op = a.child_by_field_name("operator")
                        if a.type == "augmented_assignment" and op is not None and _txt(op) == "+=":
                            right = a.child_by_field_name("right")
                            pieces.append((a, self.resolve(right, a, depth + 1) or _ph(right), self._arm(a, anchor, func)))
                    groups: dict[int, list[int]] = {}
                    for _, _, arm in pieces:
                        if arm is not None and arm[1] not in groups.setdefault(arm[0], []):
                            groups[arm[0]].append(arm[1])
                    groups = {g: arms for g, arms in groups.items() if len(arms) > 1}

                    def read(choice: dict[int, int]) -> Res:
                        parts, held = [base], set()
                        for a, piece, arm in pieces:
                            if arm is not None and arm[0] in choice:
                                if choice[arm[0]] == -1:
                                    if arm[0] not in held:
                                        held.add(arm[0])
                                        gap = "" if not parts[-1].text or parts[-1].text[-1].isspace() else " "
                                        parts.append(Res(gap + "«one of the branches at line %d»" % (a.start_point[0] + 1), True))
                                    continue
                                if choice[arm[0]] != arm[1]:
                                    continue
                            parts.append(piece)
                        return self._join(parts)

                    # other assignments to the same name before the last one mean branches we did not follow
                    branched = last_plain > 0
                    r = read({g: -1 for g in groups})
                    alts: list[str] | None = None
                    total = 1
                    for arms in groups.values():
                        total *= len(arms)
                    if groups and total <= MAX_VARIANTS:
                        choices: list[dict[int, int]] = [{}]
                        for g, arms in groups.items():
                            choices = [{**c, g: arm} for c in choices for arm in arms]
                        alts = list(dict.fromkeys(read(c).text for c in choices))
                        alts = alts if len(alts) > 1 else None
                    for a in assigns[last_plain:]:
                        self._consume(a)
                    return Res(r.text, r.dynamic or branched or bool(groups), True, alts)
                finally:
                    self._resolving.discard(key)
            if self._is_param(func, name):
                return None
        target = self.module_assigns.get(name)
        if target is not None:
            if target.id in self._resolving:
                return None
            self._resolving.add(target.id)
            try:
                r = self.resolve(target, None, depth + 1)
            finally:
                self._resolving.discard(target.id)
            if r is not None:
                self._consume(target)
            return Res(r.text, r.dynamic, True) if r is not None else None
        return self._global(name)

    @staticmethod
    def _arm(node: Node, anchor: Node, func: Node) -> tuple[int, int] | None:
        """(if statement, arm) when `node` sits in one arm of an if / elif / else that `anchor` is outside of."""
        n = node.parent
        while n is not None and n.id != func.id:
            if n.type in LOOP_TYPES:
                return None
            if n.type == "block" and n.parent is not None and n.parent.type in ("if_statement", "elif_clause", "else_clause"):
                root = n.parent if n.parent.type == "if_statement" else n.parent.parent
                if root is not None and not (root.start_byte <= anchor.start_byte and anchor.end_byte <= root.end_byte):
                    return root.id, n.id
                return None
            n = n.parent
        return None

    def _consume(self, node: Node) -> None:
        if node.type == "string":
            self.consumed.add(node.id)
        for s in _walk(node):
            if s.type == "string":
                self.consumed.add(s.id)

    def _global(self, name: str) -> Res | None:
        values = self.global_consts.get(name)
        if values and len(values) == 1:
            value = next(iter(values))
            self.used_globals.add(value)
            return Res(value, False, True)
        return None

    @staticmethod
    def _is_param(func: Node, name: str) -> bool:
        params = func.child_by_field_name("parameters")
        return params is not None and bool(re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", _txt(params)))

    @staticmethod
    def _enclosing(node: Node, types: tuple[str, ...]) -> Node | None:
        n = node.parent
        while n is not None:
            if n.type in types:
                return n
            n = n.parent
        return None

    # ---- call sites -----------------------------------------------------
    def symbol(self, node: Node) -> str:
        names = []
        n = node.parent
        while n is not None:
            if n.type in ("function_definition", "class_definition"):
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.append(_txt(nm))
            n = n.parent
        return ".".join(reversed(names))

    def in_loop(self, node: Node) -> bool:
        n = node.parent
        while n is not None and n.type not in ("function_definition", "module"):
            if n.type in LOOP_TYPES:
                return True
            n = n.parent
        return False

    def file_engine(self, rules: LangRules) -> str:
        engines = {rules.imports[m] for m in self.imports if m in rules.imports}
        return next(iter(engines)) if len(engines) == 1 else ""

    def sites(self, rules: LangRules) -> list[RawSite]:
        out: list[RawSite] = []
        consumed = self.consumed
        consumed.clear()
        file_engine = self.file_engine(rules) or self.helper_engine
        test = is_test_path(self.rel)

        def site(call: Node, arg: Node, sink_text: str, engine: str, known: bool, res: Res | None) -> None:
            variants = [a for a in (res.alts or ()) if looks_like_sql(a, any_case=True)] if res is not None else []
            for text in (variants if len(variants) > 1 else [res.text if res is not None else None]):
                out.append(RawSite(
                    file=self.rel, line=call.start_point[0] + 1, end_line=call.end_point[0] + 1, language="python",
                    kind="call", sink=trim(sink_text, 80), symbol=self.symbol(call),
                    sql=text,
                    resolution=res.resolution if res is not None else ("parameter" if self._param_of(call, arg) else "unresolved"),
                    expr=trim(_txt(arg)), in_loop=self.in_loop(call), engine_hint=engine or file_engine,
                    is_test=test, known_sink=known,
                ))

        for call in self.calls:
            fn = call.child_by_field_name("function")
            args = call.child_by_field_name("arguments")
            if fn is None or args is None or args.type != "argument_list":
                continue
            name = _txt(fn.child_by_field_name("attribute")) if fn.type == "attribute" else _txt(fn) if fn.type == "identifier" else ""
            sink = rules.sink_for(name) if name else None
            if sink is None:
                continue
            positional = [a for a in args.named_children if a.type not in ("keyword_argument", "comment")]
            candidates = [positional[i] for i in sink.args if i < len(positional)]
            for a in args.named_children:
                if a.type == "keyword_argument" and _txt(a.child_by_field_name("name")) in sink.kwargs:
                    candidates.append(a.child_by_field_name("value"))
            for arg in candidates:
                res = self.resolve(arg, call, 0)
                if res is not None and not looks_like_sql(res.text, any_case=True):
                    continue   # resolved, and it is not SQL (dict.get("query"), requests, ...)
                if res is None and not self._param_of(call, arg) and not self._plausible_unresolved(fn, arg, file_engine):
                    continue
                if res is None and fn.type == "attribute" and _txt(fn.child_by_field_name("object")).replace(" ", "").startswith("super("):
                    continue   # `super().execute(context)` hands its argument to the parent's method: no SQL is sent here
                site(call, arg, _txt(fn), sink.engine, True, res)
                self._consume(arg)
                break

        # SQL strings not attached to a known sink: wrapper calls, fragments, constants.
        orphans: list[tuple[Node, Node, Res]] = []
        for s in self.strings:
            if s.id in consumed:
                continue
            if s.parent is not None and s.parent.type == "concatenated_string" and s.parent.named_children[0].id != s.id:
                continue
            node = s.parent if s.parent is not None and s.parent.type == "concatenated_string" else s
            if node.parent is not None and node.parent.type == "expression_statement":
                continue   # docstring
            res = self.resolve(node, node, 0)
            if res is None or not looks_like_sql(res.text):
                continue
            orphans.append((s, node, res))
        for s, node, res in orphans:
            if s.id in consumed:
                continue   # a larger SQL string was built from this one
            call, kw = self._owning_call(node)
            sink_text = _txt(call.child_by_field_name("function")) if call is not None else ""
            out.append(RawSite(
                file=self.rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="python",
                kind="call" if call is not None else "sql_string", sink=trim(sink_text, 80), symbol=self.symbol(node),
                sql=res.text, resolution=res.resolution, expr=trim(_txt(node)), in_loop=self.in_loop(node),
                engine_hint=file_engine, is_test=test, known_sink=False,
            ))
        return out

    def _param_of(self, call: Node, arg: Node) -> tuple[str, int] | None:
        """When `arg` is a parameter of the enclosing function, that function is a
        wrapper around the driver. Returns (function name, positional index)."""
        if arg.type != "identifier":
            return None
        func = self._enclosing(call, ("function_definition",))
        if func is None:
            return None
        name = _txt(arg)
        if self._scope_assigns(func).get(name):
            return None
        params = func.child_by_field_name("parameters")
        fname = func.child_by_field_name("name")
        if params is None or fname is None:
            return None
        names = []
        for p in params.named_children:
            ident = p if p.type == "identifier" else (p.child_by_field_name("name") or (p.named_children[0] if p.named_children else None))
            names.append(_txt(ident) if ident is not None else "")
        if names and names[0] in ("self", "cls"):
            names = names[1:]
        return (_txt(fname), names.index(name)) if name in names else None

    def wrappers(self, rules: LangRules) -> list[tuple[str, int, str, str]]:
        """Functions in this file that pass one of their own parameters to a sink:
        (function name, positional index, parameter name, engine)."""
        out = []
        for call in self.calls:
            fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
            if fn is None or args is None or args.type != "argument_list":
                continue
            name = _txt(fn.child_by_field_name("attribute")) if fn.type == "attribute" else _txt(fn) if fn.type == "identifier" else ""
            sink = rules.sink_for(name) if name else None
            if sink is None:
                continue
            positional = [a for a in args.named_children if a.type not in ("keyword_argument", "comment")]
            for i in sink.args:
                if i < len(positional):
                    hit = self._param_of(call, positional[i])
                    if hit and self.SQLISH_NAME.search(_txt(positional[i])):
                        out.append((hit[0], hit[1], _txt(positional[i]), sink.engine or self.file_engine(rules)))
        return out

    @staticmethod
    def _owning_call(node: Node) -> tuple[Node | None, str]:
        """The call this string is a direct argument of, if any."""
        n = node.parent
        kw = ""
        while n is not None and n.type in ("parenthesized_expression", "keyword_argument", "binary_operator", "concatenated_string"):
            if n.type == "keyword_argument":
                kw = _txt(n.child_by_field_name("name"))
            n = n.parent
        if n is not None and n.type == "argument_list" and n.parent is not None and n.parent.type == "call":
            return n.parent, kw
        return None, kw

    RECEIVER = re.compile(r"(client|ch|conn|cursor|cur|db|pool|session|clickhouse)", re.I)
    SQLISH_NAME = re.compile(r"(sql|query|stmt|statement|ddl)", re.I)

    def _plausible_unresolved(self, fn: Node, arg: Node, file_engine: str) -> bool:
        """Keep an unresolved call only when it plausibly is a database call."""
        if arg.type in ("dictionary", "list", "integer", "true", "false", "none", "lambda"):
            return False
        obj = fn.child_by_field_name("object") if fn.type == "attribute" else None
        receiver_ok = obj is not None and bool(self.RECEIVER.search(_txt(obj)[-40:]))
        arg_ok = bool(self.SQLISH_NAME.search(_txt(arg)[:80]))
        return (receiver_ok and (arg_ok or bool(file_engine))) or (arg_ok and bool(file_engine))


FROM_IMPORT = re.compile(r"\s*from\s+(\.*)([\w.]*)\s+import\b")


def _helper_engine(pf: "PyFile", engines: dict[str, str]) -> str:
    """A module that imports no driver but takes its connection from the repository's own module (`from .store import
    _conn`, where store.py opens `sqlite3.connect`): the engine of the modules it imports from, when they name one."""
    if not engines or not pf.from_modules:
        return ""
    here = pf.rel.split("/")[:-1]
    found = set()
    for dots, mod in pf.from_modules:
        parts = [p for p in mod.split(".") if p]
        if dots:
            base = here[: len(here) - (dots - 1)] if dots - 1 <= len(here) else None
            if base is None or not parts:
                continue
            paths = ["/".join(base + parts) + ".py", "/".join(base + parts) + "/__init__.py"]
        else:
            if not parts:
                continue
            tail = "/".join(parts)
            paths = [r for r in engines if r == tail + ".py" or r.endswith("/" + tail + ".py")]
        for p in paths:
            if p in engines:
                found.add(engines[p])
    return next(iter(found)) if len(found) == 1 else ""


def _first_pass(rel: str, src: bytes, rules: LangRules) -> dict:
    """What the second pass of every file needs of this one, from this file alone (and the sink rules of the settings): its
    driver engine, module constants, wrapper functions, imports. A RecursionError keeps what was read before it, as the
    loop over files always did."""
    got: dict = {"engine": "", "consts": [], "wrappers": [], "imports": None, "from_modules": None}
    try:
        pf = PyFile(rel, src, {})
        got["imports"], got["from_modules"] = sorted(pf.imports), [list(m) for m in pf.from_modules]
        if pf.file_engine(rules):        # rel -> the one driver engine the module imports (`import sqlite3`)
            got["engine"] = pf.file_engine(rules)
        for name, value in pf.module_constants().items():
            if len(value) < 20_000:
                got["consts"].append([name, value])
        for fname, index, param, engine in pf.wrappers(rules):
            got["wrappers"].append([fname, index, param, engine])
    except RecursionError:
        pass
    return got


class _Consts:
    """The repository's module constants as one file's second pass reads them: each name it looks up is a probe of the
    per-file cache (filecache.py), so a constant changed in another file reads this file again."""

    def __init__(self, values: dict[str, set[str]]):
        self.values = values

    def look(self, name: str) -> list[str]:
        return sorted(self.values.get(name) or ())

    def get(self, name: str):
        from .. import filecache
        return filecache.probe("python.const", self.look, name) or None


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    """Two passes: collect constants and wrapper functions from every file, then find call sites. Each pass of each file
    is kept in the per-file cache: the first from the file alone, the second keyed by the wrappers found in the repository
    and the engine of the modules it imports, with the constants it takes from other files as probes."""
    from types import SimpleNamespace
    from dataclasses import asdict
    from .. import filecache
    found_wrappers: dict[str, tuple[int, str, str]] = {}
    global_consts: dict[str, set[str]] = defaultdict(set)
    sources: dict[str, bytes] = {}
    texts: dict[str, str] = {}
    engines: dict[str, str] = {}
    first: dict[str, dict] = {}
    for rel in files:
        text = read_text(root / rel)
        if text is None:
            continue
        src = text.encode("utf-8")
        sources[rel], texts[rel] = src, text
        got = first[rel] = filecache.cached("python.first", rel, text, lambda rel=rel, src=src: _first_pass(rel, src, rules))
        if got["engine"]:
            engines[rel] = got["engine"]
        for name, value in got["consts"]:
            global_consts[name].add(value)
        for fname, index, param, engine in got["wrappers"]:
            if rules.sink_for(fname) is None and not fname.startswith("__"):
                found_wrappers.setdefault(fname, (index, param, engine))
    for fname, (index, param, engine) in found_wrappers.items():
        rules.sinks.append(Sink({fname}, engine, [index], {param}))
    wrappers_key = [[k, *v] for k, v in found_wrappers.items()]
    consts = _Consts(global_consts)
    probes = {"python.const": consts.look}
    out: list[RawSite] = []
    used_globals: set[str] = set()
    for rel, src in sources.items():
        f1 = first[rel]
        helper = None           # the engine of the repository's modules it imports from, or None: its own driver decides
        if f1["imports"] is not None and not any(m in rules.imports for m in f1["imports"]):
            helper = _helper_engine(SimpleNamespace(rel=rel, from_modules=[tuple(m) for m in f1["from_modules"]]), engines)

        def second(rel=rel, src=src, helper=helper) -> dict:
            try:
                pf = PyFile(rel, src, consts)
                if not any(m in rules.imports for m in pf.imports):     # a driver of its own (one or several) decides as before
                    pf.helper_engine = _helper_engine(pf, engines)
                return {"sites": [asdict(r) for r in pf.sites(rules)], "used": sorted(pf.used_globals)}
            except RecursionError:
                return {"sites": [], "used": []}
        got = filecache.cached("python.sites", rel, texts[rel], second, extra=[wrappers_key, helper], probes=probes) \
            if f1["imports"] is not None else second()
        out.extend(RawSite(**d) for d in got["sites"])
        used_globals.update(got["used"])
    # a constant used from another file is reported at its use sites, not again at its definition
    out = [s for s in out if not (s.kind == "sql_string" and s.sql in used_globals)]
    from . import orm_py       # ORM calls (Django, SQLAlchemy): sites whose SQL is synthesised from the call
    return out + orm_py.extract(root, sources, consume=True)


def summary_extras() -> dict:
    from . import orm_py
    return orm_py.summary_extras()
