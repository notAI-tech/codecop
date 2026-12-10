"""Java call-site extractor.

Finds calls and annotations whose argument is a query and resolves that argument
statically: string literals and text blocks, `+` concatenation, `String.format` /
`.formatted`, `String.join`, `.concat`, `.replace("{{X}}", y)`, local variables
(including `sql += ...` and `StringBuilder.append` chains, also through same-class
helper methods that append to a builder they are given), fields of the same class,
`Other.NAME` constants in other files, and methods that return a query.

Queries that are not SQL are still inventoried, with an engine hint that says so:
"jpql" for JPQL/HQL sinks and "cypher" for Cypher text.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import tree_sitter_java
from tree_sitter import Language, Node, Parser

from .base import PLACEHOLDER, LangRules, RawSite, Sink, is_test_path, looks_like_sql, part_text, read_text, trim
from .base import walk_tree

LANG = Language(tree_sitter_java.language())
CONST_NAME = re.compile(r"^_?[A-Z][A-Z0-9_]*$")
MAX_DEPTH = 10
CLASS_TYPES = ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration",
               "annotation_type_declaration")
METHOD_TYPES = ("method_declaration", "constructor_declaration", "compact_constructor_declaration")
LOOP_TYPES = ("for_statement", "enhanced_for_statement", "while_statement", "do_statement")
COND_TYPES = LOOP_TYPES + ("if_statement", "switch_expression", "switch_statement", "catch_clause",
                           "ternary_expression", "lambda_expression")
LOOP_LAMBDA_CALLS = {"forEach", "forEachOrdered", "map", "flatMap", "mapToObj", "peek", "filter", "anyMatch",
                     "allMatch", "noneMatch", "computeIfAbsent", "replaceAll", "removeIf"}
COMMENTS = ("line_comment", "block_comment")
BUILDER_TYPE = re.compile(r"\b(StringBuilder|StringBuffer)\b")
ST_TYPE = re.compile(r"^(?:org\.stringtemplate\.v4\.)?ST$")
ST_FACTORY = re.compile(r"(?:^|[a-z])ST(?:[A-Z]|$)|^newST")


def _outer(text: str) -> str:
    return re.sub(r"<.*", "", text or "", flags=re.S).split(".")[-1].strip()
BUILDER_READS = {"toString", "length", "isEmpty", "indexOf", "lastIndexOf", "charAt", "substring", "capacity",
                 "chars", "equals", "hashCode", "compareTo", "subSequence", "isBlank"}
PASSTHROUGH = {"trim", "strip", "stripIndent", "stripLeading", "stripTrailing", "intern", "toLowerCase",
               "toUpperCase", "translateEscapes"}
LOGGERS = re.compile(r"^(log|logger|LOG|LOGGER|System\.out|System\.err)$")
# Sink names that are also everyday method names: an unresolved argument needs more evidence.
GENERIC_SINKS = {"query", "update", "execute", "fetch", "fetchOne", "fetchMany", "addBatch", "sql"}
RECEIVER = re.compile(r"(jdbc|template|conn|stmt|statement|client|db|dao|repo|session|entityManager|\bem\b|dsl|ctx|"
                      r"clickhouse|\bch\b|graph|neo4j|database|datasource|cursor)", re.I)
SQLISH_NAME = re.compile(r"(sql|query|stmt|statement|ddl|cypher|jpql|hql)", re.I)
NOT_SQL_ARG = re.compile(r"(criteria|\bcq\b|creator|callback|\bpsc\b)", re.I)
JPQL_START = re.compile(r"^\s*(select|from|update|delete|insert)\b", re.I)
CYPHER_START = re.compile(
    r"^\s*(?://[^\n]*\n\s*)*(?:(?:OPTIONAL\s+)?MATCH\s*[(«]|MERGE\s*\(|UNWIND\s+\S+\s+AS\b|CREATE\s*\(\w*:|"
    r"CALL\s+(?:db|apoc|dbms|gds)\.|CALL\s*\{|WITH\s+\$\w+\s+AS\b|WITH\s+[^\n]*\n?\s*(?:OPTIONAL\s+)?(?:MATCH|UNWIND|MERGE)\b)")
CYPHER_ANYCASE = re.compile(CYPHER_START.pattern, re.I)
TEST_FILE = re.compile(r"(^|/)src/(test|it|integration-?test)/|(Test|Tests|IT|TestCase)\.java$")
FORMAT_SPEC = re.compile(r"%(?:(\d+)\$)?[-#+ 0,(]*\d*(?:\.\d+)?([a-zA-Z%])")
SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "s": " ", "0": "\0", "\\": "\\",
                  '"': '"', "'": "'", "\n": ""}
ESCAPE_RE = re.compile(r"\\(u+[0-9a-fA-F]{4}|[0-3]?[0-7]{1,2}|[\s\S])")


class Res:
    """A resolved string: text with «expr» placeholders, and how it was reached.

    `src` lists the string literals the text was built from, as (file, node id): they are
    marked as used only when a site is reported, so nothing vanishes because of a lookup
    that led nowhere. `alts` holds other whole queries the same expression can be
    (switch arms, several returns, implementations of an abstract method)."""

    __slots__ = ("text", "dynamic", "via_name", "src", "alts", "arms")

    def __init__(self, text: str, dynamic: bool = False, via_name: bool = False, src: tuple = (), alts: tuple = ()):
        self.text = text
        self.dynamic = dynamic
        self.via_name = via_name
        self.src = src
        self.alts = alts
        self.arms: tuple = ()       # the whole statement of each if / else arm, when `text` names them as «or: ...»

    @property
    def resolution(self) -> str:
        if self.dynamic:
            return "template"
        return "constant" if self.via_name else "literal"

    def but(self, dynamic: bool | None = None, via: bool | None = None, fn=None, src: tuple = ()) -> "Res":
        out = Res(fn(self.text) if fn else self.text, self.dynamic if dynamic is None else dynamic,
                  self.via_name if via is None else via, self.src + src,
                  tuple(a.but(dynamic, via, fn, src) for a in self.alts))
        out.arms = tuple(a.but(dynamic, via, fn, src) for a in self.arms)
        return out

    def flat(self) -> list["Res"]:
        own = [Res(a.text, a.dynamic, a.via_name, self.src + a.src) for a in self.arms] if self.arms else \
            [Res(self.text, self.dynamic, self.via_name, self.src)]
        return own + [x for a in self.alts for x in a.flat()]


MAX_ALTS = 16


def _choice(options: list[Res]) -> Res | None:
    """One of several values, picked at run time. Whole queries stay as alternatives;
    anything else keeps only the first."""
    flat: list[Res] = []
    for o in options:
        for x in o.flat():
            same = next((y for y in flat if y.text == x.text), None)
            if same is None:
                flat.append(x)
            else:
                same.src += x.src       # the same text from two places: both are used
    if not flat:
        return None
    queries = [x for x in flat if _is_query(x.text)]
    first = queries[0] if queries else flat[0]
    rest = tuple(Res(x.text, True, x.via_name, x.src) for x in queries[1:MAX_ALTS])
    return Res(first.text, len(flat) > 1 or first.dynamic, first.via_name, first.src, rest)


def _txt(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _ph_text(text: str) -> Res:
    return Res("«" + part_text(text).replace("»", ">").replace("«", "<") + "»", dynamic=True)


def _ph(node: Node) -> Res:
    return _ph_text(_txt(node))


def _join(parts: list[Res], sep: str = "") -> Res:
    src: tuple = ()
    for p in parts:
        src += p.src
    out = Res(sep.join(p.text for p in parts), any(p.dynamic for p in parts), any(p.via_name for p in parts), src)
    with_alts = [i for i, p in enumerate(parts) if p.alts]
    if len(with_alts) == 1:     # "A or B" + suffix is "A + suffix" or "B + suffix"
        i = with_alts[0]
        out.alts = tuple(_join(parts[:i] + [a] + parts[i + 1:], sep) for a in parts[i].alts)
    with_arms = [i for i, p in enumerate(parts) if p.arms]
    if len(with_arms) == 1:     # the same for the arms of an if / else
        i = with_arms[0]
        out.arms = tuple(_join(parts[:i] + [Res(a.text, a.dynamic, a.via_name, a.src)] + parts[i + 1:], sep) for a in parts[i].arms)
    return out


def _walk(node: Node, stop: tuple[str, ...] = ()):
    """Depth-first over descendants, not descending into node types in `stop`."""
    return walk_tree(node, stop)


def _args(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if c.type not in COMMENTS] if node is not None else []


def _unescape(s: str) -> str:
    def sub(m: re.Match) -> str:
        e = m.group(1)
        if e[0] == "u":
            return chr(int(e.lstrip("u"), 16))
        if e[0] in "01234567" and e != "0":
            return chr(int(e, 8))
        return SIMPLE_ESCAPES.get(e, e)
    return ESCAPE_RE.sub(sub, s) if "\\" in s else s


def _text_block(raw: str) -> str:
    """Value of a Java text block: drop the opening line, strip the common indentation
    (the closing delimiter's line counts) and trailing blanks, then apply escapes."""
    body = raw[3:-3]
    nl = body.find("\n")
    if nl < 0:
        return _unescape(body)
    lines = body[nl + 1:].split("\n")
    significant = [ln for ln in lines[:-1] if ln.strip()] + [lines[-1]]
    indent = min(len(ln) - len(ln.lstrip(" \t")) for ln in significant)
    out = [ln[indent:].rstrip(" \t") if ln.strip() else "" for ln in lines]
    return _unescape("\n".join(out))


def _string_value(node: Node) -> str:
    raw = _txt(node)
    if raw.startswith('"""'):
        return _text_block(raw)
    return _unescape(raw[1:-1])


MYSQL_FULLTEXT = re.compile(r"\bMATCH\s*\((?:[^()]|\([^()]*\))*\)\s*AGAINST\s*\(", re.I)


def is_cypher(text: str, any_case: bool = True) -> bool:
    if MYSQL_FULLTEXT.search(text):
        return False      # MySQL full-text search, `MATCH (col, ...) AGAINST (...)`: SQL, not a Cypher pattern
    return bool((CYPHER_ANYCASE if any_case else CYPHER_START).match(text))


class Scope:
    """Assignments, builder calls and declarations inside one method body."""

    __slots__ = ("events", "declared", "types", "params")

    def __init__(self) -> None:
        self.events: dict[str, list[tuple[str, Node, object]]] = defaultdict(list)
        self.declared: set[str] = set()
        self.types: dict[str, str] = {}
        self.params: list[str] = []


class Wrapper:
    """A method that hands one of its parameters to a sink, as is or with text added around it."""

    __slots__ = ("jf", "method", "call", "arg", "index", "argc", "engine", "derived", "inner")

    def __init__(self, jf: "JavaFile", method: Node, call: Node, arg: Node, index: int, argc: int, engine: str,
                 derived: bool, inner: "Wrapper | None"):
        self.jf, self.method, self.call, self.arg = jf, method, call, arg
        self.index, self.argc, self.engine, self.derived, self.inner = index, argc, engine, derived, inner


class Repo:
    """Every parsed file, for constants and methods that live in another class."""

    def __init__(self) -> None:
        self.files: list[JavaFile] = []
        self.classes: dict[str, list[tuple[JavaFile, Node]]] = defaultdict(list)
        self.subclasses: dict[str, list[tuple[JavaFile, Node]]] = defaultdict(list)
        self.statics: dict[str, list[tuple[JavaFile, Node]]] = defaultdict(list)   # NAME -> value nodes
        self.named_queries: dict[str, tuple[Res, bool]] = {}                      # name -> (query, native)
        self.wrappers: dict[str, list[Wrapper]] = defaultdict(list)
        self._unique: dict[str, Res | None] = {}

    def add(self, jf: "JavaFile") -> None:
        self.files.append(jf)
        for name, nodes in jf.classes.items():
            for n in nodes:
                self.classes[name].append((jf, n))
                for sup in jf.supers(n):
                    self.subclasses[sup].append((jf, n))
        for name, value in jf.static_consts:
            self.statics[name].append((jf, value))

    def field(self, cls: str, name: str, depth: int = 0) -> Res | None:
        """`Cls.NAME`, following superclasses and interfaces. Needs one distinct value."""
        found: dict[str, Res] = {}
        for jf, node in self.classes.get(cls, ()):
            value = jf.class_fields.get(node.id, {}).get(name)
            r = jf.field_res(value) if value is not None else None
            if r is None and value is None and depth < 4:
                for sup in jf.supers(node):
                    r = self.field(sup, name, depth + 1)
                    if r is not None:
                        break
            if r is not None:
                found.setdefault(r.text, r)
        return next(iter(found.values())) if len(found) == 1 else None

    def unique(self, name: str) -> Res | None:
        """A static constant by bare name, when the whole repo has one distinct value for it."""
        if name in self._unique:
            return self._unique[name]
        self._unique[name] = None
        found: dict[str, Res] = {}
        for jf, value in self.statics.get(name, ()):
            r = jf.field_res(value)
            if r is None:
                found.clear()
                break
            found.setdefault(r.text, r)
        out = next(iter(found.values())) if len(found) == 1 else None
        self._unique[name] = out
        return out

    def methods(self, cls: str, name: str, argc: int, depth: int = 0) -> list[tuple["JavaFile", Node]]:
        """`cls.name(...)`: the method itself, an inherited one, or, when it is abstract,
        every implementation in a subclass."""
        owners = self.classes.get(cls, ())
        if len(owners) != 1 or depth > 4:
            return []
        jf, node = owners[0]
        hit = jf.own_method(node, name, argc)
        if hit is not None:
            if hit.child_by_field_name("body") is not None:
                return [(jf, hit)]
            return self.implementations(cls, name, argc)
        for sup in jf.supers(node):
            r = self.methods(sup, name, argc, depth + 1)
            if r:
                return r
        return []

    def implementations(self, cls: str, name: str, argc: int, depth: int = 0) -> list[tuple["JavaFile", Node]]:
        out = []
        for jf, node in self.subclasses.get(cls, ()):
            hit = jf.own_method(node, name, argc)
            if hit is not None and hit.child_by_field_name("body") is not None:
                out.append((jf, hit))
            elif depth < 3:
                nm = node.child_by_field_name("name")
                if nm is not None:
                    out.extend(self.implementations(_txt(nm), name, argc, depth + 1))
        return out[:MAX_ALTS]


class JavaFile:
    def __init__(self, rel: str, src: bytes, repo: Repo):
        self.rel = rel
        self.repo = repo
        self.tree = Parser(LANG).parse(src)
        self.root = self.tree.root_node
        self.imports: list[str] = []
        self.static_imports: dict[str, str] = {}       # member -> class
        self.static_wildcards: list[str] = []          # classes imported with `import static X.*`
        self.classes: dict[str, list[Node]] = defaultdict(list)
        self.class_fields: dict[int, dict[str, Node]] = {}
        self.ctor_fields: dict[int, dict[str, Node]] = {}  # class -> field set once in a constructor -> the value
        self.field_types: dict[str, str] = {}
        self.fields_flat: dict[str, Node] = {}
        self.static_consts: list[tuple[str, Node]] = []
        self.methods: dict[str, list[Node]] = defaultdict(list)
        self.annotations: list[Node] = []
        self.calls: list[Node] = []
        self.strings: list[Node] = []
        self.consumed: set[int] = set()                # string nodes already attached to a reported site
        self._resolving: set = set()
        self._scope_cache: dict[int, Scope] = {}
        self._field_cache: dict[int, Res | None] = {}
        self._event_cache: dict[tuple, Res | None] = {}
        self._helper_cache: dict[tuple, Res | None] = {}
        self._override: dict[str, Res] = {}            # parameter -> value bound by the caller being followed
        self._local: dict[str, Res] = {}               # variable -> value so far, while resolving `x = x + ...`
        self._index()

    # ---- indexing -------------------------------------------------------
    def _index(self) -> None:
        for n in _walk(self.root):
            t = n.type
            if t == "method_invocation":
                self.calls.append(n)
            elif t == "string_literal":
                self.strings.append(n)
            elif t == "annotation":
                self.annotations.append(n)
            elif t == "import_declaration":
                m = re.match(r"import\s+(static\s+)?([\w.]+)(\.\*)?\s*;", _txt(n))
                if not m:
                    continue
                self.imports.append(m.group(2))
                parts = m.group(2).split(".")
                if m.group(1) and m.group(3):
                    self.static_wildcards.append(parts[-1])
                elif m.group(1) and len(parts) >= 2:
                    self.static_imports[parts[-1]] = parts[-2]
            elif t in CLASS_TYPES:
                nm = n.child_by_field_name("name")
                if nm is not None:
                    self.classes[_txt(nm)].append(n)
                self._index_fields(n)
            elif t in ("method_declaration", "constructor_declaration"):
                nm = n.child_by_field_name("name")
                if nm is not None:
                    self.methods[_txt(nm)].append(n)

    def _index_fields(self, cls: Node) -> None:
        fields: dict[str, Node] = {}
        self.class_fields[cls.id] = fields
        body = cls.child_by_field_name("body")
        if body is None:
            return
        members = list(body.named_children)
        for m in list(members):
            if m.type == "enum_body_declarations":
                members.extend(m.named_children)
        unset: set[str] = set()
        for m in members:
            if m.type not in ("field_declaration", "constant_declaration"):
                continue
            mods = next((_txt(c) for c in m.children if c.type == "modifiers"), "")
            static = m.type == "constant_declaration" or cls.type == "interface_declaration" or \
                bool(re.search(r"\bstatic\b", mods))
            ftype = m.child_by_field_name("type")
            for d in m.named_children:
                if d.type != "variable_declarator":
                    continue
                nm, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                if nm is None:
                    continue
                name = _txt(nm)
                if ftype is not None:
                    self.field_types.setdefault(name, _txt(ftype))
                if value is None:
                    unset.add(name)
                    continue
                fields[name] = value
                self.fields_flat.setdefault(name, value)
                if static:
                    self.static_consts.append((name, value))
        # a field with no initializer that one constructor sets (`this.schemaSql = sb.toString();`, the RowMapper idiom
        # whose `schema()` returns it): its value is what the constructor assigns
        seen: dict[str, list[Node]] = defaultdict(list)
        for m in members:
            if m.type != "constructor_declaration" or not unset:
                continue
            for n in _walk(m, stop=("lambda_expression", "class_body")):
                if n.type != "assignment_expression":
                    continue
                left = n.child_by_field_name("left")
                if left is None:
                    continue
                if left.type == "field_access" and _txt(left.child_by_field_name("object")) == "this":
                    nm = _txt(left.child_by_field_name("field"))
                elif left.type == "identifier":
                    nm = _txt(left)
                else:
                    continue
                if nm in unset and n.child_by_field_name("right") is not None:
                    seen[nm].append(n.child_by_field_name("right"))
        got = {k: v[0] for k, v in seen.items() if len(v) == 1}
        if got:
            self.ctor_fields[cls.id] = got

    def supers(self, cls: Node) -> list[str]:
        out = []
        for c in cls.children:
            if c.type in ("superclass", "super_interfaces", "extends_interfaces"):
                text = _txt(c)
                while True:
                    stripped = re.sub(r"<[^<>]*>", "", text)
                    if stripped == text:
                        break
                    text = stripped
                out.extend(w for w in re.findall(r"\b([A-Z]\w*)\b", text))
        return out

    def own_method(self, cls: Node | None, name: str, argc: int) -> Node | None:
        cands = self.methods.get(name, ())
        if cls is not None:
            cands = [m for m in cands if cls.start_byte <= m.start_byte < cls.end_byte]
        exact = [m for m in cands if len(_args(m.child_by_field_name("parameters"))) == argc]
        return exact[0] if exact else None

    def scope(self, func: Node) -> Scope:
        sc = self._scope_cache.get(func.id)
        if sc is not None:
            return sc
        sc = Scope()
        self._scope_cache[func.id] = sc
        self._params(func, sc, record=True)
        for n in _walk(func):
            t = n.type
            if t == "variable_declarator":
                nm, value = n.child_by_field_name("name"), n.child_by_field_name("value")
                if nm is None or n.parent is None or n.parent.type != "local_variable_declaration":
                    continue
                name = _txt(nm)
                sc.declared.add(name)
                ftype = n.parent.child_by_field_name("type")
                if ftype is not None:
                    sc.types[name] = _txt(ftype)
                if value is not None:
                    if value.type == "object_creation_expression" and BUILDER_TYPE.search(_txt(value.child_by_field_name("type") or value)[:40]):
                        sc.types[name] = "StringBuilder"
                    sc.events[name].append(("set", n, value))
            elif t == "resource":
                nm, value = n.child_by_field_name("name"), n.child_by_field_name("value")
                if nm is not None:
                    sc.declared.add(_txt(nm))
                    if value is not None:
                        sc.events[_txt(nm)].append(("set", n, value))
            elif t == "assignment_expression":
                left, right, op = n.child_by_field_name("left"), n.child_by_field_name("right"), n.child_by_field_name("operator")
                if left is not None and right is not None and left.type == "identifier" and op is not None:
                    o = _txt(op)
                    if o in ("=", "+="):
                        sc.events[_txt(left)].append(("set" if o == "=" else "aug", n, right))
            elif t == "method_invocation":
                obj = n.child_by_field_name("object")
                p = n.parent
                p_obj = p.child_by_field_name("object") if p is not None and p.type == "method_invocation" else None
                outermost = p_obj is None or p_obj.id != n.id
                if outermost and obj is not None:
                    chain, cur = [], n
                    while cur is not None and cur.type == "method_invocation":
                        chain.append((_txt(cur.child_by_field_name("name")), _args(cur.child_by_field_name("arguments"))))
                        cur = cur.child_by_field_name("object")
                    if cur is not None and cur.type == "identifier":
                        chain.reverse()
                        sc.events[_txt(cur)].append(("chain", n, chain))
                for i, a in enumerate(_args(n.child_by_field_name("arguments"))):
                    if a.type == "identifier":
                        sc.events[_txt(a)].append(("opaque", n, i))
            elif t == "lambda_expression" and n.id != func.id:
                self._params(n, sc, record=False)
            elif t in ("enhanced_for_statement", "catch_formal_parameter"):
                nm = n.child_by_field_name("name")
                if nm is not None:
                    sc.declared.add(_txt(nm))
        return sc

    @staticmethod
    def _params(func: Node, sc: Scope, record: bool) -> None:
        params = func.child_by_field_name("parameters")
        if params is None:
            return
        if params.type == "identifier":
            sc.declared.add(_txt(params))
            return
        for p in _args(params):
            if p.type == "identifier":
                name, ptype = _txt(p), None
            else:
                nm = p.child_by_field_name("name")
                if nm is None:
                    d = next((c for c in p.named_children if c.type == "variable_declarator"), None)
                    nm = d.child_by_field_name("name") if d is not None else None
                if nm is None:
                    if record:
                        sc.params.append("")
                    continue
                name, ptype = _txt(nm), p.child_by_field_name("type")
            sc.declared.add(name)
            if record:
                sc.params.append(name)
                if ptype is not None:
                    sc.types[name] = _txt(ptype)

    # ---- resolution -----------------------------------------------------
    def _lit(self, node: Node) -> Res:
        return Res(_string_value(node), src=((self, node.id),))

    def resolve(self, node: Node | None, at: Node | None, depth: int) -> Res | None:
        """Resolve an expression to query text. `at` is the statement it feeds, used to
        pick the assignments that precede it. Returns None when nothing is known."""
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t == "string_literal":
            return self._lit(node)
        if t == "binary_expression":
            op = node.child_by_field_name("operator")
            if op is None or _txt(op) != "+":
                return None
            # left-deep chains ("a" + b + "c" + ...) can be hundreds long: flatten instead of recursing
            operands, cur = [], node
            while cur.type == "binary_expression" and _txt(cur.child_by_field_name("operator")) == "+":
                operands.append(cur.child_by_field_name("right"))
                cur = cur.child_by_field_name("left")
            operands.append(cur)
            operands.reverse()
            parts = [self.resolve(o, at, depth + 1) for o in operands]
            if all(p is None for p in parts):
                return None
            return _join([p or self._literal_or_ph(o) for p, o in zip(parts, operands)])
        if t == "parenthesized_expression":
            return self.resolve(node.named_children[0], at, depth) if node.named_children else None
        if t == "identifier":
            return self._name(node, at, depth)
        if t == "field_access":
            obj, field = node.child_by_field_name("object"), node.child_by_field_name("field")
            if obj is None or field is None:
                return None
            name = _txt(field)
            if obj.type == "this":
                return self._field(name, node, depth)
            owner = _txt(obj).split(".")[-1]
            r = self.repo.field(owner, name) if owner[:1].isupper() else None
            if r is None and CONST_NAME.match(name):
                r = self.repo.unique(name)
            return r.but(via=True) if r is not None else None
        if t == "ternary_expression":
            options = [self.resolve(node.child_by_field_name(f), at, depth + 1) for f in ("consequence", "alternative")]
            options = [o for o in options if o is not None and len(o.text) > 8]
            r = _choice(options)
            return r.but(dynamic=True) if r is not None else None
        if t == "switch_expression":
            options = []
            body = node.child_by_field_name("body")
            for rule in (body.named_children if body is not None else ()):
                if rule.type != "switch_rule":
                    continue
                value = rule.named_children[-1] if rule.named_children else None
                if value is not None and value.type == "expression_statement" and value.named_children:
                    r = self.resolve(value.named_children[0], at, depth + 1)
                    if r is not None:
                        options.append(r)
            r = _choice(options)
            return r.but(dynamic=True) if r is not None else None
        if t == "cast_expression":
            return self.resolve(node.child_by_field_name("value"), at, depth)
        if t == "object_creation_expression":
            ctype = node.child_by_field_name("type")
            if ctype is not None and ST_TYPE.match(_txt(ctype)):
                # StringTemplate: `new ST(template)`, `new ST(group, template)`, `new ST(template, '<', '>')`
                for a in _args(node.child_by_field_name("arguments")):
                    r = self.resolve(a, at, depth + 1)
                    if r is not None and r.text.strip():
                        return r
                return None
            if ctype is None or not BUILDER_TYPE.search(_txt(ctype)):
                return None
            args = _args(node.child_by_field_name("arguments"))
            if not args or args[0].type == "decimal_integer_literal":
                return Res("")
            return self.resolve(args[0], at, depth + 1)
        if t == "method_invocation":
            return self._invocation(node, at, depth)
        return None

    def _st_project(self) -> bool:
        """Does any file of the repository import StringTemplate (a DAO may hold its templates through a helper)?"""
        got = getattr(self.repo, "_st_project", None)
        if got is None:
            got = self.repo._st_project = any(i.startswith("org.stringtemplate") for f in self.repo.files for i in f.imports)
        return got

    def _template_obj(self, obj: Node, at: Node | None) -> bool:
        """Is this a StringTemplate object (declared `ST`, or made by `new ST(...)` / a call that returns one)?"""
        if obj.type == "identifier":
            declared = self._type_of(_txt(obj), at or obj)
            if declared in ("", "var"):
                return self._st_project()
            return bool(ST_TYPE.match(_outer(declared)))
        if obj.type == "object_creation_expression":
            return bool(ST_TYPE.match(_txt(obj.child_by_field_name("type"))))
        if obj.type == "method_invocation":
            return _txt(obj.child_by_field_name("name")) in ("add", "render") and self._template_obj(obj.child_by_field_name("object"), at) \
                or bool(ST_FACTORY.search(_txt(obj.child_by_field_name("name"))))
        return False

    @staticmethod
    def _literal_or_ph(node: Node) -> Res:
        if node.type == "character_literal":
            return Res(_unescape(_txt(node)[1:-1]))
        if node.type in ("decimal_integer_literal", "decimal_floating_point_literal"):
            return Res(_txt(node).rstrip("lLfFdD"))
        return _ph(node)

    def _invocation(self, node: Node, at: Node | None, depth: int) -> Res | None:
        name = _txt(node.child_by_field_name("name"))
        obj = node.child_by_field_name("object")
        args = _args(node.child_by_field_name("arguments"))
        obj_text = _txt(obj) if obj is not None and obj.type in ("identifier", "this", "field_access") else ""
        if name == "format" and obj_text in ("String", "MessageFormat") and args:
            if len(args) > 1 and _txt(args[0]).startswith("Locale"):
                args = args[1:]
            return self._format(args[0], args[1:], at, depth, braces=obj_text == "MessageFormat")
        if name == "formatted" and obj is not None:
            return self._format(obj, args, at, depth)
        if name == "join" and obj_text == "String" and len(args) >= 3:
            sep = self.resolve(args[0], at, depth + 1)
            if sep is None or sep.dynamic:
                return None
            return _join([self.resolve(a, at, depth + 1) or self._literal_or_ph(a) for a in args[1:]], sep.text)
        if name in ("concat", "append") and obj is not None and args:
            base = self.resolve(obj, at, depth)
            if base is None:
                return None
            return _join([base, self.resolve(args[0], at, depth + 1) or self._literal_or_ph(args[0])])
        if name == "toString" and obj is not None and not args:
            return self.resolve(obj, at, depth)
        if obj is not None and ((name == "render" and not args) or (name == "add" and len(args) == 2)) \
                and self._template_obj(obj, at):
            # StringTemplate: `template.render()` is the template's text; `.add(name, value)` sets an attribute.
            # The text keeps its <...> syntax, which orm_jdbi renders into statements with run-time parts.
            return self.resolve(obj, at, depth)
        if name in PASSTHROUGH and obj is not None:
            return self.resolve(obj, at, depth)
        if name in ("replace", "replaceAll", "replaceFirst") and obj is not None and len(args) == 2:
            base = self.resolve(obj, at, depth)
            if base is None:
                return None
            if name == "replace" and args[0].type == "string_literal":
                needle = _string_value(args[0])
                if needle and needle in base.text:
                    value = self.resolve(args[1], at, depth + 1) or _ph(args[1])
                    return base.but(dynamic=True, fn=lambda s: s.replace(needle, value.text), src=value.src)
            return base.but(dynamic=True)
        if name == "valueOf" and obj_text == "String" and len(args) == 1:
            return self.resolve(args[0], at, depth + 1)
        if name in TUPLE_ACCESSORS and obj is not None and obj.type == "identifier" and not args:
            return self._tuple_part(obj, TUPLE_ACCESSORS[name], at or node, depth)

        if ST_FACTORY.search(name) and args and self._st_project():
            # a helper that makes a StringTemplate from its query argument (`newST(SQL)`, `getSTWithLogComment(SQL, ...)`)
            for a in args:
                r = self.resolve(a, at, depth + 1)
                if r is not None and _is_query(r.text):
                    return r.but(via=True)
        # a method that returns the query: same class (or a superclass), `Other.build()`, or a typed helper field
        targets = self._targets(node, name, obj, len(args))
        if targets:
            given = [self.resolve(a, at, depth + 1) for a in args]
            shown = [g if g is not None else _ph(a) for g, a in zip(given, args)]
            options = [r for jf, m in targets if (r := jf.method_return(m, shown, depth + 1)) is not None]
            r = _choice(options)
            if r is not None:
                return r.but(dynamic=True if any(g is None for g in given) or len(targets) > 1 else None, via=True)
            return None
        if len(args) == 1:
            inner = self.resolve(args[0], at, depth + 1)
            if inner is not None and _is_query(inner.text):
                return inner
        return None

    def _targets(self, node: Node, name: str, obj: Node | None, argc: int) -> list[tuple["JavaFile", Node]]:
        if obj is None or obj.type == "this":
            cls = self._enclosing(node, CLASS_TYPES)
            hit = self.own_method(None, name, argc)
            if hit is not None:
                if hit.child_by_field_name("body") is not None:
                    return [(self, hit)]
                owner = self._enclosing(hit, CLASS_TYPES)
                nm = owner.child_by_field_name("name") if owner is not None else None
                return self.repo.implementations(_txt(nm), name, argc) if nm is not None else []
            while cls is not None:
                for sup in self.supers(cls):
                    r = self.repo.methods(sup, name, argc)
                    if r:
                        return r
                cls = self._enclosing(cls, CLASS_TYPES)
            return []
        if obj.type == "identifier":
            owner = _txt(obj)
            if not owner[:1].isupper():
                owner = self._type_of(owner, node)
            return self.repo.methods(owner, name, argc) if owner else []
        if obj.type == "field_access" and _txt(obj.child_by_field_name("object")) == "this":
            owner = self._type_of(_txt(obj.child_by_field_name("field")), node)     # `this.rowMapper.schema()`
            return self.repo.methods(owner, name, argc) if owner else []
        return []

    def _tuple_part(self, obj: Node, k: int, at: Node, depth: int) -> Res | None:
        """`pair.getT1()` where `pair` came from `Tuples.of(a, b)` here, or from a method that returns one."""
        name = _txt(obj)
        value = None
        for func in self._scopes(at):
            sets = [e for e in self.scope(func).events.get(name, ()) if e[0] == "set" and e[1].end_byte <= at.start_byte]
            if sets:
                value = sets[-1]
                break
        if value is None:
            return None
        made = self._tuple_make(value[2], k, value[1], depth)
        if made is not None or value[2].type != "method_invocation":
            return made
        call = value[2]
        cargs = _args(call.child_by_field_name("arguments"))
        targets = self._targets(call, _txt(call.child_by_field_name("name")), call.child_by_field_name("object"), len(cargs))
        given = [self.resolve(a, value[1], depth + 1) or _ph(a) for a in cargs] if targets else []
        options = [r for jf, m in targets if (r := jf.method_return(m, given, depth + 1, part=k)) is not None]
        r = _choice(options)
        return r.but(dynamic=True, via=True) if r is not None else None

    def _tuple_make(self, node: Node, k: int, at: Node, depth: int) -> Res | None:
        if node.type == "method_invocation" and _txt(node.child_by_field_name("name")) in ("of", "with", "entry", "pair", "immutableEntry"):
            args = _args(node.child_by_field_name("arguments"))
        elif node.type == "object_creation_expression" and not BUILDER_TYPE.search(_txt(node.child_by_field_name("type") or node)[:40]):
            args = _args(node.child_by_field_name("arguments"))
        else:
            return None
        return self.resolve(args[k], at, depth + 1) if k < len(args) else None

    def _format(self, fmt: Node, args: list[Node], at: Node | None, depth: int, braces: bool = False) -> Res | None:
        base = self.resolve(fmt, at, depth + 1)
        if base is None:
            return None
        state = {"i": 0, "dyn": base.dynamic, "via": base.via_name, "src": base.src}

        def arg_value(index: int, inline: bool) -> str:
            if index >= len(args):
                state["dyn"] = True
                return "«arg»"
            r = self.resolve(args[index], at, depth + 1) if inline else None
            if r is None:
                lit = self._literal_or_ph(args[index])
                state["dyn"] = state["dyn"] or lit.dynamic
                return lit.text
            state["dyn"] = state["dyn"] or r.dynamic
            state["via"] = True
            state["src"] = state["src"] + r.src
            return r.text

        if braces:
            text = re.sub(r"\{(\d+)[^}]*\}", lambda m: arg_value(int(m.group(1)), True), base.text).replace("''", "'")
            return Res(text, bool(state["dyn"]), bool(state["via"]), state["src"])

        def spec(m: re.Match) -> str:
            conv = m.group(2)
            if conv == "%":
                return "%"
            if conv == "n":
                return "\n"
            if m.group(1):
                index = int(m.group(1)) - 1
            else:
                index = state["i"]
                state["i"] += 1
            return arg_value(index, conv in "sS")

        text = FORMAT_SPEC.sub(spec, base.text)
        return Res(text, bool(state["dyn"]), bool(state["via"]), state["src"])

    def _type_of(self, name: str, at: Node) -> str:
        t = ""
        for func in self._scopes(at):
            t = self.scope(func).types.get(name, "")
            if t:
                break
        t = t or self.field_types.get(name, "")
        return re.sub(r"<.*", "", t, flags=re.S).split(".")[-1].strip()

    def method_return(self, method: Node, given: list[Res | None], depth: int, part: int | None = None) -> Res | None:
        """The query a method returns, with the call's arguments bound to its parameters.
        With `part`, the method returns a tuple and that component is wanted."""
        key = ("ret", method.id, part)
        body = method.child_by_field_name("body")
        if key in self._resolving or body is None or depth > MAX_DEPTH:
            return None
        sc = self.scope(method)
        saved, saved_local = self._override, self._local
        self._override = {p: g for p, g in zip(sc.params, given) if p and g is not None}
        self._local = {}
        self._resolving.add(key)
        try:
            found, returns, unknown = [], 0, 0
            for n in _walk(body, stop=("lambda_expression", "class_body")):
                if n.type == "return_statement" and n.named_children:
                    returns += 1
                    value = n.named_children[0]
                    if value.type == "null_literal":
                        continue
                    if part is None:
                        r = self.resolve(value, n, depth + 1)
                    else:
                        r = self._tuple_make(value, part, n, depth)
                    if r is None:
                        unknown += 1
                    elif r.text:
                        found.append(r)
            queries = [r for r in found if _is_query(r.text)] or [r for r in found if _leading_ph(r.text)]
            if not queries:
                # not a whole query: usable as a fragment (" AND x = :x") when every return is known
                if found and not unknown and part is None:
                    return found[-1].but(dynamic=True if returns > 1 else None, via=True)
                return None
            r = _choice(list(reversed(queries)))      # the last return is usually the main path
            return r.but(dynamic=True if returns > 1 else None, via=True) if r is not None else None
        finally:
            self._resolving.discard(key)
            self._override, self._local = saved, saved_local

    def _scopes(self, node: Node) -> list[Node]:
        out, lam = [], None
        n = node.parent
        while n is not None:
            if n.type in METHOD_TYPES or n.type == "static_initializer":
                out.append(n)
            elif n.type == "lambda_expression":
                lam = n
            n = n.parent
        if not out and lam is not None:
            out.append(lam)
        return out

    def _name(self, node: Node, at: Node | None, depth: int) -> Res | None:
        name = _txt(node)
        if name in self._local:
            return self._local[name]
        anchor = at or node
        for func in self._scopes(anchor):
            sc = self.scope(func)
            builder = bool(BUILDER_TYPE.search(sc.types.get(name, "")))
            if any(e[1].end_byte <= anchor.start_byte and (builder or e[0] in ("set", "aug")) for e in sc.events.get(name, ())):
                return self.run_events(func, name, anchor.start_byte, depth, self._override.get(name) if name in sc.params else None)
            if name in sc.declared:
                return self._override.get(name) if name in sc.params else None
        return self._field(name, node, depth)

    def _field(self, name: str, at: Node, depth: int) -> Res | None:
        cls = self._enclosing(at, CLASS_TYPES)
        first = cls
        while cls is not None:
            value = self.class_fields.get(cls.id, {}).get(name) or self.ctor_fields.get(cls.id, {}).get(name)
            if value is not None:
                return self.field_res(value)
            cls = self._enclosing(cls, CLASS_TYPES)
        value = self.fields_flat.get(name)
        if value is not None and CONST_NAME.match(name):
            return self.field_res(value)
        cls = first
        owners = []
        while cls is not None:
            owners.extend(self.supers(cls))
            cls = self._enclosing(cls, CLASS_TYPES)
        if name in self.static_imports:
            owners.append(self.static_imports[name])
        owners.extend(self.static_wildcards)
        for owner in owners:
            r = self.repo.field(owner, name)
            if r is not None:
                return r.but(via=True)
        if CONST_NAME.match(name):
            r = self.repo.unique(name)
            if r is not None:
                return r.but(via=True)
        return None

    def field_res(self, value: Node) -> Res | None:
        """A field initializer, resolved once."""
        if value.id in self._field_cache:
            return self._field_cache[value.id]
        self._field_cache[value.id] = None
        saved, saved_local = self._override, self._local
        self._override, self._local = {}, {}
        try:
            r = self.resolve(value, value, 1)
        finally:
            self._override, self._local = saved, saved_local
        if r is not None:
            r = r.but(via=True)
        self._field_cache[value.id] = r
        return r

    def _conditional(self, node: Node, func: Node, anchor: int) -> bool:
        n = node.parent
        while n is not None and n.id != func.id:
            if n.type in COND_TYPES and not (n.start_byte <= anchor < n.end_byte):
                return True
            n = n.parent
        return False

    def _else_branch(self, node: Node, func: Node, anchor: int, events: list) -> bool:
        """True when `node` sits in the else-part of an if whose then-part already
        contributed to the same variable: the two are alternatives, keep the first."""
        child, n = node, node.parent
        while n is not None and n.id != func.id:
            if n.type == "if_statement" and not (n.start_byte <= anchor < n.end_byte):
                alt, cons = n.child_by_field_name("alternative"), n.child_by_field_name("consequence")
                if alt is not None and cons is not None and alt.id == child.id and any(
                        cons.start_byte <= e[1].start_byte < cons.end_byte and e[0] != "opaque" for e in events):
                    return True
            child, n = n, n.parent
        return False

    def _strings_in(self, node: Node) -> tuple:
        if node.type == "string_literal":
            return ((self, node.id),)
        return tuple((self, s.id) for s in _walk(node) if s.type == "string_literal")

    def run_events(self, func: Node, name: str, anchor: int, depth: int, initial: Res | None) -> Res | None:
        """Replay what happens to a local variable before byte offset `anchor`."""
        key = (func.id, name, anchor)
        if key in self._resolving or depth > MAX_DEPTH:
            return None
        memo = key if initial is None and not self._override and not self._local else None
        if memo is not None and memo in self._event_cache:
            return self._event_cache[memo]
        sc = self.scope(func)
        events = [e for e in sc.events.get(name, ()) if e[1].end_byte <= anchor]
        is_builder = bool(BUILDER_TYPE.search(sc.types.get(name, "")))
        cur, dyn, pending = initial, False, None
        skipped: tuple = ()       # strings on branches we did not follow: part of this value's story

        def base() -> Res:
            return cur if cur is not None else (pending or _ph_text(name))

        from . import arms as arms_mod       # one statement per if / else arm, beside the text with «or: ...»
        arms = arms_mod.Arms(_join)
        arms.reset(initial)
        pend: list = []

        def flush() -> None:
            if not pend:
                return
            old, node, kind, other_branch, else_piece, cond = pend.pop()
            if else_piece is not None:
                arms.append_else(arms_mod.arm_key(node, func, anchor), else_piece)
            elif other_branch:
                arms.kill()
            elif cur is not old:
                if old is None or cur is None or arms.vs is None:
                    arms.reset(cur)
                elif len(cur.text) > len(old.text) and cur.text.startswith(old.text):
                    arms.then(arms_mod.then_keys(node, func, anchor))
                    arms.append(Res(cur.text[len(old.text):], cur.dynamic, cur.via_name))
                elif len(cur.text) > len(old.text) and cur.text.endswith(old.text):
                    arms.then(arms_mod.then_keys(node, func, anchor))
                    arms.append(Res(cur.text[: len(cur.text) - len(old.text)], cur.dynamic, cur.via_name), front=True)
                elif cond:
                    arms.kill()
                else:
                    arms.reset(cur)

        self._resolving.add(key)
        try:
            for kind, node, payload in events:
                if kind in ("opaque", "chain") and not is_builder:
                    continue
                flush()
                cond = self._conditional(node, func, anchor)
                other_branch = cond and self._else_branch(node, func, anchor, events)
                pend.append([cur, node, kind, other_branch, None, cond])
                if kind == "set":
                    selfref = (payload.type == "identifier" and _txt(payload) == name) or \
                        any(c.type == "identifier" and _txt(c) == name for c in _walk(payload))
                    if selfref and not other_branch:
                        saved = self._local
                        self._local = {**saved, name: base()}
                        try:
                            r = self.resolve(payload, node, depth + 1)
                        finally:
                            self._local = saved
                        if r is None:
                            dyn = True
                            continue
                        cur = r
                    elif cond and cur is not None and cur.text:
                        # another value on some branch: a different whole query is an alternative
                        r = self.resolve(payload, node, depth + 1) if not selfref else None
                        if r is not None and _is_query(r.text) and _is_query(cur.text) and len(cur.alts) < MAX_ALTS:
                            cur = Res(cur.text, True, cur.via_name, cur.src, cur.alts + tuple(
                                Res(x.text, True, True, x.src) for x in r.flat() if x.text != cur.text))
                        else:
                            skipped += self._strings_in(payload)
                        dyn = True
                        continue
                    else:
                        r = self.resolve(payload, node, depth + 1)
                        if r is None:
                            pending = None if payload.type == "null_literal" else _ph(payload)
                            if not cond:
                                cur = None
                            continue
                        cur = r
                    dyn = dyn or cond
                elif other_branch:
                    dyn = True
                    skipped += self._strings_in(node)
                    # The else-part appends something else: the statement keeps the then-part's text, and a
                    # run-time part says there is an alternative, instead of dropping it without a trace.
                    other = payload if kind == "aug" else next(
                        (margs[0] for mname, margs in payload if mname == "append" and margs), None) if kind == "chain" else None
                    if other is not None and cur is not None:
                        r = self.resolve(other, node, depth + 1)
                        text = " ".join((r.text if r is not None else _txt(other)).split())
                        pend[-1][4] = r if r is not None else self._literal_or_ph(other)
                        cur = _join([cur, Res(" "), _ph_text("or: " + text)])
                elif kind == "aug":
                    cur = _join([base(), self.resolve(payload, node, depth + 1) or self._literal_or_ph(payload)])
                    dyn = dyn or cond
                elif kind == "chain":
                    for mname, margs in payload:
                        if mname == "append" and margs:
                            cur = _join([base(), self.resolve(margs[0], node, depth + 1) or self._literal_or_ph(margs[0])])
                            dyn = dyn or cond
                        elif mname == "insert" and len(margs) == 2 and _txt(margs[0]) == "0":
                            cur = _join([self.resolve(margs[1], node, depth + 1) or self._literal_or_ph(margs[1]), base()])
                            dyn = dyn or cond
                        elif mname == "setLength" and margs and _txt(margs[0]) == "0":
                            if cond:
                                dyn = True
                            else:
                                cur = Res("")
                        elif mname in BUILDER_READS:
                            break
                        else:
                            dyn = True
                elif kind == "opaque":
                    part = self._inline_helper(node, int(payload), depth)
                    if part is not None:
                        cur = _join([base(), part])
                        dyn = True
            flush()
            out = cur.but(dynamic=True if dyn else None, via=True, src=skipped) if cur is not None else None
            if out is not None:
                out.arms = tuple(Res(a.text, True, True, a.src) for a in arms.result() if a is not None)
            if memo is not None and depth <= 2:
                self._event_cache[memo] = out
            return out
        finally:
            self._resolving.discard(key)

    def _inline_helper(self, call: Node, index: int, depth: int) -> Res | None:
        """A builder handed to another method. When that method is visible, replay what it
        appends; otherwise leave a placeholder so the template shows something was added here."""
        if call.type != "method_invocation":
            return None
        obj = call.child_by_field_name("object")
        cname = _txt(call.child_by_field_name("name"))
        if obj is not None and LOGGERS.match(_txt(obj)):
            return None
        if cname in ("valueOf", "println", "print", "isEmpty", "isBlank", "isNotBlank", "isNotEmpty", "length"):
            return None
        if obj is not None and cname in ("append", "format", "of", "add", "put", "equals"):
            return None
        args = _args(call.child_by_field_name("arguments"))
        targets = self._targets(call, cname, obj, len(args)) if depth < MAX_DEPTH else []
        parts = []
        for jf, method in targets[:1]:
            sc = jf.scope(method)
            if index >= len(sc.params) or not sc.params[index]:
                continue
            # bind the other arguments that are plain text (a clause, a column name); builders are not followed
            given = [(self.resolve(a, call, depth + 1) or _ph(a)) if i != index and self._cheap(a, call) else None
                     for i, a in enumerate(args)]
            bound = {p: g for p, g in zip(sc.params, given) if p and g is not None}
            hkey = (method.id, index, tuple(sorted((p, g.text) for p, g in bound.items())))
            if hkey in jf._helper_cache:
                r = jf._helper_cache[hkey]
            else:
                saved, saved_local = jf._override, jf._local
                jf._override, jf._local = bound, {}
                try:
                    r = jf.run_events(method, sc.params[index], method.end_byte, depth + 1, Res(""))
                finally:
                    jf._override, jf._local = saved, saved_local
                if depth <= 3:
                    jf._helper_cache[hkey] = r
            if r is not None and r.text:
                parts.append(Res(r.text, True, True, r.src))
            elif r is not None:
                return None     # the helper adds nothing we can see (it only reads the builder)
        return parts[0] if parts else _ph_text(cname + "(…)")

    def _cheap(self, node: Node, at: Node) -> bool:
        if node.type in ("string_literal", "field_access"):
            return True
        if node.type == "identifier":
            return not BUILDER_TYPE.search(self._type_of(_txt(node), at) or "")
        return node.type == "binary_expression" and len(node.text) < 400

    def bound(self, w: Wrapper, given: list[Res | None], depth: int) -> Res | None:
        """What a wrapper method sends to its sink when called with these arguments."""
        key = ("bound", w.call.id)
        if key in self._resolving or depth > 3:
            return None
        sc = self.scope(w.method)
        saved, saved_local = self._override, self._local
        self._override = {p: g for p, g in zip(sc.params, given) if p and g is not None}
        self._local = {}
        self._resolving.add(key)
        try:
            r = self.resolve(w.arg, w.call, depth + 1)
            if r is not None and w.inner is not None:
                inner_args = _args(w.call.child_by_field_name("arguments"))
                passed = [self.resolve(a, w.call, depth + 1) or _ph(a) for a in inner_args]
                passed[w.inner.index] = r
                r = w.inner.jf.bound(w.inner, passed, depth + 1) or r
            return r
        finally:
            self._resolving.discard(key)
            self._override, self._local = saved, saved_local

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
            if n.type in CLASS_TYPES or n.type in ("method_declaration", "constructor_declaration"):
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.append(_txt(nm))
            n = n.parent
        return ".".join(reversed(names))

    def in_loop(self, node: Node) -> bool:
        n = node.parent
        while n is not None and n.type not in METHOD_TYPES and n.type not in CLASS_TYPES:
            if n.type in LOOP_TYPES:
                return True
            if n.type == "lambda_expression":
                p = n.parent
                if p is not None and p.type == "argument_list" and p.parent is not None and p.parent.type == "method_invocation" \
                        and _txt(p.parent.child_by_field_name("name")) in LOOP_LAMBDA_CALLS:
                    return True
            n = n.parent
        return False

    def file_engine(self, rules: LangRules) -> tuple[str, bool]:
        """(engine implied by the imports, whether the file imports any database API)."""
        engines, db = set(), False
        for imp in self.imports:
            for prefix, engine in rules.imports.items():
                if imp == prefix or imp.startswith(prefix + "."):
                    db = True
                    if engine:
                        engines.add(engine)
        return (next(iter(engines)) if len(engines) == 1 else ""), db

    def _param_of(self, call: Node, arg: Node) -> tuple[str, int] | None:
        """When `arg` is a parameter of the enclosing method, that method is a wrapper
        around the driver. Returns (method name, positional index)."""
        if arg.type != "identifier":
            return None
        func = self._enclosing(call, ("method_declaration", "constructor_declaration"))
        if func is None:
            return None
        name = _txt(arg)
        sc = self.scope(func)
        if any(e[0] in ("set", "aug") for e in sc.events.get(name, ())) or name not in sc.params:
            return None
        fname = func.child_by_field_name("name")
        return (_txt(fname), sc.params.index(name)) if fname is not None else None

    def find_wrappers(self, rules: LangRules) -> list[tuple[str, Wrapper]]:
        """Methods in this file that pass one of their own parameters to a sink, as is
        (`run(String sql) { jdbc.query(sql) }`) or with text added (`jdbc.query(sql + where)`)."""
        out = []
        engine = self.file_engine(rules)[0]
        for call in self.calls:
            name = _txt(call.child_by_field_name("name"))
            sink = rules.sink_for(name)
            args = _args(call.child_by_field_name("arguments"))
            inner = [] if sink is not None else [w for w in self.repo.wrappers.get(name, ()) if w.argc == len(args)]
            if sink is None and not inner:
                continue
            func = self._enclosing(call, ("method_declaration", "constructor_declaration"))
            fname = func.child_by_field_name("name") if func is not None else None
            if fname is None:
                continue
            sc = self.scope(func)
            argc = len(sc.params)
            for i, w in ([(i, None) for i in sink.args] if sink is not None else [(w.index, w) for w in inner]):
                if i >= len(args):
                    continue
                arg = args[i]
                eng = (sink.engine if sink is not None else w.engine) or engine
                hit = self._param_of(call, arg)
                if hit:
                    if SQLISH_NAME.search(_txt(arg)) or w is not None:
                        out.append((hit[0], Wrapper(self, func, call, arg, hit[1], argc, eng, False, w)))
                    continue
                texts = [p for p in sc.params if p and STRING_TYPE.match(sc.types.get(p, ""))]
                if not texts or arg.type in ("string_literal", "lambda_expression"):
                    continue
                saved, saved_local = self._override, self._local
                self._override, self._local = {p: Res(f"«§{p}§»", True) for p in texts}, {}
                try:
                    r = self.resolve(arg, call, 0)
                finally:
                    self._override, self._local = saved, saved_local
                m = re.match(r"\s*«§(\w+)§»", r.text) if r is not None else None
                if m:
                    out.append((_txt(fname), Wrapper(self, func, call, arg, sc.params.index(m.group(1)), argc, eng, True, w)))
        return out

    def _plausible(self, generic: bool, obj: Node | None, arg: Node, db_file: bool) -> bool:
        """Keep an argument we could not read only when the call plausibly reaches a database."""
        if obj is not None and _txt(obj) == "super":
            return False     # `super.execute(x)` hands its argument to the parent's method: no SQL is sent here
        if arg.type in ("lambda_expression", "true", "false", "null_literal", "decimal_integer_literal",
                        "method_reference", "class_literal", "array_creation_expression", "string_literal"):
            return False
        text = _txt(arg)[:80]
        if arg.type == "object_creation_expression" and not BUILDER_TYPE.search(text):
            return False
        if NOT_SQL_ARG.search(text) and not SQLISH_NAME.search(text):
            return False
        if arg.type == "identifier":
            declared = self._type_of(text, arg)
            if declared and declared != "var" and not STRING_TYPE.match(declared) and declared != "Object":
                return False     # a Map, a DTO, a PreparedStatementCreator: not query text
        arg_ok = bool(SQLISH_NAME.search(text))
        receiver_ok = obj is not None and bool(RECEIVER.search(_txt(obj)[-40:]))
        if not generic:
            return arg_ok or receiver_ok or db_file
        return (receiver_ok and (arg_ok or db_file)) or (arg_ok and db_file)

    def _use(self, res: Res | None) -> None:
        for jf, node_id in (res.src if res is not None else ()):
            jf.consumed.add(node_id)

    def _site(self, node: Node, line_node: Node, arg: Node, sink_text: str, engine: str, res: Res | None,
              known: bool = True, kind: str = "call") -> RawSite:
        if res is not None and is_cypher(res.text):
            engine = "cypher"
        self._use(res)
        return RawSite(
            file=self.rel, line=line_node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="java",
            kind=kind, sink=trim(sink_text, 80), symbol=self.symbol(node),
            sql=res.text if res is not None else None,
            resolution=res.resolution if res is not None else ("parameter" if self._param_of(node, arg) else "unresolved"),
            expr=trim(_txt(arg)), in_loop=self.in_loop(node), engine_hint=engine,
            is_test=is_test_path(self.rel) or bool(TEST_FILE.search(self.rel)), known_sink=known,
        )

    def sites(self, rules: LangRules) -> list[RawSite]:
        out: list[RawSite] = []
        file_engine, db_file = self.file_engine(rules)

        for call in self.calls:
            name_node = call.child_by_field_name("name")
            name = _txt(name_node)
            sink = rules.sink_for(name)
            args = _args(call.child_by_field_name("arguments"))
            wraps = [] if sink is not None else [w for w in self.repo.wrappers.get(name, ()) if w.argc == len(args)]
            if sink is None and not wraps:
                continue
            obj = call.child_by_field_name("object")
            jpql = sink is not None and sink.engine == "jpql"
            generic = sink is None or name in GENERIC_SINKS
            sink_text = (_txt(obj) + "." if obj is not None else "") + name
            resolved: dict[int, Res | None] = {}
            seen: set[str | None] = set()
            for i, w in ([(i, None) for i in sink.args] if sink is not None else [(w.index, w) for w in wraps]):
                if i >= len(args):
                    continue
                arg = args[i]
                if i not in resolved:
                    r = self.resolve(arg, call, 0)
                    resolved[i] = None if r is not None and not PLACEHOLDER.sub("", r.text).strip() else r
                res = resolved[i]
                engine = (sink.engine if sink is not None else w.engine) or file_engine
                is_param = self._param_of(call, arg) is not None
                if res is not None and not res.dynamic and name == "createNamedQuery" and res.text in self.repo.named_queries:
                    named, native = self.repo.named_queries[res.text]
                    res, engine = named.but(via=True), ("" if native else "jpql")
                elif res is not None and not (_is_query(res.text) or (jpql and JPQL_START.match(res.text))):
                    # resolved and not a query (Map.get("query"), HTTP clients, ...). A template whose
                    # start is only known at run time cannot be judged by its text: judge the call.
                    if not _leading_ph(res.text) or not self._plausible(generic, obj, arg, db_file):
                        continue
                elif res is None and is_param:
                    if not (SQLISH_NAME.search(_txt(arg)) or self._plausible(generic, obj, arg, db_file)):
                        continue
                elif res is None and not self._plausible(generic, obj, arg, db_file):
                    continue
                if w is not None and res is not None and (w.derived or w.inner is not None):
                    given = [res if j == i else (self.resolve(a, call, 1) or _ph(a)) for j, a in enumerate(args)]
                    full = w.jf.bound(w, given, 0)
                    if full is not None and _is_query(full.text):
                        res = full.but(dynamic=True if full.text != res.text else None, via=True, src=res.src)
                for v in (res.flat() if res is not None else [None]):
                    key = v.text if v is not None else None
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(self._site(call, name_node, arg, sink_text, engine, v))
                if sink is not None:
                    break

        for ann in self.annotations:
            sink = rules.sink_for("@" + _txt(ann.child_by_field_name("name")).split(".")[-1])
            arglist = ann.child_by_field_name("arguments")
            if sink is None or arglist is None:
                continue
            native = False
            candidates: list[Node] = []
            for a in _args(arglist):
                if a.type == "element_value_pair":
                    key, value = _txt(a.child_by_field_name("key")), a.child_by_field_name("value")
                    if key == "nativeQuery" and value is not None and _txt(value) == "true":
                        native = True
                    elif key in sink.kwargs and value is not None:
                        candidates.append(value)
                elif 0 in sink.args:
                    candidates.append(a)
            engine = sink.engine
            if engine == "jpql" and native:
                engine = ""
            for arg in candidates:
                res = self._annotation_value(arg)
                if res is None or not res.text.strip():
                    continue
                if not (_is_query(res.text) or JPQL_START.match(res.text)):
                    continue
                out.append(self._site(ann, ann, arg, "@" + _txt(ann.child_by_field_name("name")), engine or file_engine, res))
        return out

    def _annotation_value(self, arg: Node) -> Res | None:
        if arg.type == "element_value_array_initializer":   # MyBatis: {"SELECT *", "FROM t"} is joined with spaces
            parts = [self.resolve(c, c, 0) or _ph(c) for c in _args(arg)]
            return _join(parts, " ") if parts else None
        return self.resolve(arg, arg, 0)

    def named_queries(self) -> dict[str, tuple[Res, bool]]:
        out = {}
        for ann in self.annotations:
            aname = _txt(ann.child_by_field_name("name")).split(".")[-1]
            if aname not in ("NamedQuery", "NamedNativeQuery"):
                continue
            pairs = {_txt(a.child_by_field_name("key")): a.child_by_field_name("value")
                     for a in _args(ann.child_by_field_name("arguments")) if a.type == "element_value_pair"}
            name = self.resolve(pairs.get("name"), None, 0)
            query = self.resolve(pairs.get("query"), None, 0)
            if name is not None and query is not None and not name.dynamic:
                out[name.text] = (query, aname == "NamedNativeQuery")
        return out

    def orphan_candidates(self) -> list[tuple["JavaFile", Node, Node, Res, Node | None]]:
        """Query strings not attached to a known sink: wrapper calls, builders that are
        returned to a caller, and constants nothing in the repo refers to."""
        found = []
        for s in self.strings:
            if s.id in self.consumed:
                continue
            top = s
            while top.parent is not None and (
                    (top.parent.type == "binary_expression" and _txt(top.parent.child_by_field_name("operator")) == "+")
                    or top.parent.type == "parenthesized_expression"):
                top = top.parent
            first = top
            while first.type in ("binary_expression", "parenthesized_expression"):
                first = first.child_by_field_name("left") if first.type == "binary_expression" else first.named_children[0]
            if first.id != s.id:
                continue
            value = _string_value(s)
            if not (looks_like_sql(value) or is_cypher(value, any_case=False) or ORPHAN_LEAD.match(value)):
                continue    # cheap check on the first literal; the whole expression is resolved below
            res: Res | None = None
            call: Node | None = None
            holder = top.parent
            ctor = None
            if holder is not None and holder.type == "argument_list" and holder.parent is not None:
                owner = holder.parent
                if owner.type == "object_creation_expression" and BUILDER_TYPE.search(_txt(owner.child_by_field_name("type") or owner)[:40]):
                    ctor = owner
                    holder = owner.parent
                elif owner.type == "method_invocation" and _txt(owner.child_by_field_name("name")) == "append":
                    root = owner
                    while root is not None and root.type == "method_invocation":
                        root = root.child_by_field_name("object")
                    if root is not None and root.type == "identifier":
                        res = self._at_scope_end(_txt(root), owner)
                elif owner.type in ("method_invocation", "object_creation_expression"):
                    call = owner
            if res is None and holder is not None and holder.type == "variable_declarator" and holder.parent is not None \
                    and holder.parent.type == "local_variable_declaration":
                nm = holder.child_by_field_name("name")
                if nm is not None:
                    res = self._at_scope_end(_txt(nm), holder)
            if res is None or (self, s.id) not in res.src:
                res = self.resolve(ctor or top, top, 0)
            if res is None or not (looks_like_sql(res.text) or is_cypher(res.text, any_case=False)):
                continue
            if len(res.text.split()) < 3:
                continue    # "CREATE TABLE" in a keyword list is not a statement
            found.append((self, s, top, Res(res.text, res.dynamic, res.via_name, res.src), call))
        return found

    def orphan_site(self, rules: LangRules, top: Node, res: Res, call: Node | None) -> RawSite:
        sink_text = ""
        if call is not None:
            obj = call.child_by_field_name("object")
            if call.type == "method_invocation":
                sink_text = (_txt(obj) + "." if obj is not None else "") + _txt(call.child_by_field_name("name"))
            else:
                sink_text = "new " + _txt(call.child_by_field_name("type") or call)
        return self._site(top, top, top, sink_text, self.file_engine(rules)[0], res, known=False,
                          kind="call" if call is not None else "sql_string")

    def _at_scope_end(self, name: str, at: Node) -> Res | None:
        """What a local variable holds when its method ends (for a builder that is returned)."""
        scopes = self._scopes(at)
        if not scopes:
            return None
        func = scopes[0]
        if name not in self.scope(func).events:
            return None
        return self.run_events(func, name, func.end_byte, 0, None)


STRING_TYPE = re.compile(r"^(?:final\s+)?(?:java\.lang\.)?(String|CharSequence|StringBuilder|StringBuffer)$")
ORPHAN_LEAD = re.compile(r"\s*(?:--|/\*|\(|//)")
TUPLE_ACCESSORS = {**{f"getT{i}": i - 1 for i in range(1, 9)}, "getLeft": 0, "getKey": 0, "getFirst": 0,
                   "getRight": 1, "getValue": 1, "getSecond": 1}


def _is_query(text: str) -> bool:
    return looks_like_sql(text, any_case=True) or is_cypher(text)


_SELECT_PH = re.compile(r"\s*select\s+(?:distinct\s+)?«", re.I)


def _leading_ph(text: str) -> bool:
    """A template whose start is a run-time part, or a SELECT whose column list is one (`"select " + mapper.schema()
    + " where ..."`): its text alone does not say it is a query, the call has to."""
    return text.lstrip().startswith("«") or bool(_SELECT_PH.match(text))


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    """Parse every file, find wrapper methods, then report sink calls and annotations,
    and last the query strings nothing claimed."""
    repo = Repo()
    for rel in files:
        text = read_text(root / rel)
        if text is None:
            continue
        try:
            repo.add(JavaFile(rel, text.encode("utf-8"), repo))
        except Exception:   # one unreadable file must not stop the inventory
            continue
    for jf in repo.files:
        try:
            repo.named_queries.update(jf.named_queries())
        except Exception:
            continue
    # a method that hands its parameter to a sink is a sink for its callers; repeat for wrappers of wrappers
    known: set[tuple] = set()
    for _ in range(3):
        fresh: list[tuple[str, Wrapper]] = []
        for jf in repo.files:
            try:
                fresh.extend(jf.find_wrappers(rules))
            except Exception:
                continue
        added = False
        for fname, w in fresh:
            key = (w.call.id, w.index, w.inner.call.id if w.inner is not None else 0)
            if key in known or rules.sink_for(fname) is not None:
                continue
            known.add(key)
            repo.wrappers[fname].append(w)
            added = True
        if not added:
            break
    out: list[RawSite] = []
    for jf in repo.files:
        try:
            out.extend(jf.sites(rules))
        except Exception:
            continue
    # After every file's sites, so a constant used from another file is reported at its use
    # sites only. Largest first: a query built from smaller query strings claims them.
    candidates = []
    for jf in repo.files:
        try:
            candidates.extend(jf.orphan_candidates())
        except Exception:
            continue
    candidates.sort(key=lambda c: -len(c[3].src))
    for jf, s, top, res, call in candidates:
        if s.id in jf.consumed:
            continue
        try:
            out.append(jf.orphan_site(rules, top, res, call))
        except Exception:
            continue
    from . import orm_java      # JPA / Spring Data / jOOQ / JDBI: JPQL to SQL, and sites for calls without a SQL string
    return orm_java.extend(root, repo, rules, out, files)


def summary_extras() -> dict:
    from . import orm_java
    return orm_java.summary_extras()
