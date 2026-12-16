"""Go call-site extractor.

Finds calls whose argument is SQL and resolves that argument statically:
interpreted and raw string literals, `+` concatenation, `fmt.Sprintf`, local
variables (`:=`, `=`, `var`, `q += ...`), `strings.Builder` / `bytes.Buffer`
writes, `strings.Join` over a slice, `strings.ReplaceAll`, package constants
(same package first, then repo-wide when a name has one value), `//go:embed`
files, `embed.FS.ReadFile`, and same-package helpers that return the SQL.

Go drivers take the context first, so a sink rule lists several positional
indexes: the first one that resolves to SQL wins.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path

import tree_sitter_go
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from .base import LangRules, RawSite, is_test_path, looks_like_sql, part_text, read_text, trim
from .base import walk_tree

LANG = Language(tree_sitter_go.language())
# How many steps of indirection (variables, helpers, constants) one SQL argument is followed through, and the
# longest package constant kept for use from other packages. Settings: `[discover] go_resolve_depth`,
# `max_const_chars`.
DEFAULT_MAX_DEPTH = 8
MAX_DEPTH = DEFAULT_MAX_DEPTH
DEFAULT_MAX_CONST_CHARS = 20_000
MAX_CONST_CHARS = DEFAULT_MAX_CONST_CHARS
# The most complete statements one call site is split into when its SQL is assembled from mutually
# exclusive branches. Past it the branches become one run-time part. A setting: `[discover] max_variants`.
DEFAULT_MAX_VARIANTS = 12
MAX_VARIANTS = DEFAULT_MAX_VARIANTS
# The most statements a `stmt.field` argument may stand for (one per struct literal that sets the field).
DEFAULT_MAX_FIELD_VALUES = 60
MAX_FIELD_VALUES = DEFAULT_MAX_FIELD_VALUES
FUNC_DECL = ("function_declaration", "method_declaration")
FUNC_TYPES = FUNC_DECL + ("func_literal",)
CASE_TYPES = ("expression_case", "default_case", "type_case", "communication_case")
SCOPE_TYPES = ("block", "if_statement", "for_statement", "expression_switch_statement", "type_switch_statement",
               "select_statement") + CASE_TYPES + FUNC_TYPES
COND_TYPES = ("block", "func_literal") + CASE_TYPES
STRING_TYPES = ("interpreted_string_literal", "raw_string_literal")

SCAN = Query(LANG, """
    (call_expression) @call
    [(interpreted_string_literal) (raw_string_literal)] @str
""")

KEYED = QueryCursor(Query(LANG, "(keyed_element) @k"))

SIMPLE_ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
ESC_RE = re.compile(r"\\(?:[abfnrtv\\'\"]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[0-7]{3})")
VERB_RE = re.compile(r"%(?:\[(\d+)\])?[-+# 0]*(?:\d+|\*)?(?:\.(?:\d+|\*))?([a-zA-Z%])")
SQLISH_NAME = re.compile(r"(sql|query|stmt|statement|ddl|dml|cypher)", re.I)
CTX_NAME = re.compile(r"^\w*(?:[cC]tx|[cC]ontext)\w*$")
CTX_CALL = re.compile(r"(?:\bcontext\.(?:Background|TODO)|\.Context|\b\w*[cC]tx)\(\)$")

# What a string must start with to count as SQL when it is the argument of a database call. Looser than
# base.looks_like_sql, which also has to reject prose in free-standing strings.
STATEMENT_START = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|DROP|ALTER|TRUNCATE|BEGIN|COMMIT|"
    r"ROLLBACK|START\s+TRANSACTION|SAVEPOINT|RELEASE|SET|RESET|SHOW|EXPLAIN|DESCRIBE|DESC|OPTIMIZE|SYSTEM|EXISTS|GRANT|"
    r"REVOKE|LOCK|VACUUM|ANALYZE|CALL|COPY|MERGE|REFRESH|ATTACH|DETACH|RENAME|KILL|USE|UPSERT|REPLACE|VALUES|LISTEN|"
    r"NOTIFY|UNLISTEN|DO|REINDEX|CLUSTER|DISCARD|DEALLOCATE|PREPARE|EXECUTE|DECLARE|FETCH|COMMENT\s+ON|CHECK|EXCHANGE|"
    r"UNDROP|PRAGMA|BACKUP|RESTORE)(?:\s+[\w(\"'`*$«@-]|\s*;|\s*$)", re.I | re.S)
SQL_INSIDE = re.compile(
    r"\bSELECT\b[\s\S]+?\bFROM\b|\bINSERT\s+INTO\b|\bUPDATE\s+\S+\s+SET\b|\bDELETE\s+FROM\b|\b(?:CREATE|ALTER|DROP)\s+TABLE\b", re.I)
CYPHER_START = re.compile(r"^\s*(?:MATCH|OPTIONAL\s+MATCH|MERGE|UNWIND|CREATE|CALL|RETURN|WITH)\b[\s\S]*[(\[]", re.I)
LEAD_HOLES = re.compile(r"^(?:\s*«[^»]*»)+")
PKG_ENGINES = {"clickhouse": "clickhouse", "ch": "clickhouse", "postgres": "postgres", "pg": "postgres",
               "postgresql": "postgres", "sqlite": "sqlite", "mysql": "mysql", "neo4j": "cypher"}
# Calls that only shape a string: a SQL literal inside one belongs to whatever the result is passed to.
PASS_CALLS = {"fmt.Sprintf", "strings.TrimSpace", "strings.Join", "strings.ReplaceAll", "strings.Replace", "strings.Trim",
              "strings.TrimLeft", "strings.TrimRight", "strings.TrimPrefix", "strings.TrimSuffix", "string", "fmt.Sprint"}
UNWRAP_CALLS = {"strings.TrimSpace", "strings.Trim", "strings.TrimLeft", "strings.TrimRight", "strings.TrimPrefix",
                "strings.TrimSuffix", "strings.ToValidUTF8", "string", "strings.Clone"}
NOT_A_SINK = re.compile(
    r"^(?:strings\.(?:Has\w+|Contains\w*|Index\w*|LastIndex\w*|Cut\w*|Count|EqualFold|Split\w*|Fields\w*)|regexp\.\w+|"
    r"errors\.\w+|fmt\.(?:Errorf|Print\w*|Fprint\w*)|log\.\w+|slog\.\w+|(?:require|assert)\.\w+|t\.\w+|panic)$|"
    r"(?:^|\.)(?:Errorf|Fatalf|Logf|Infof|Debugf|Warnf|Contains|NotContains|Equal|NotEqual|HasPrefix)$")
SEPARATORS = {",", "AND", "OR", "UNION ALL", "UNION"}
BUILDER_WRITES = {"WriteString", "WriteByte", "WriteRune", "Write", "Reset"}
FPRINT = {"Fprintf", "Fprint", "Fprintln"}
STRONG_SKIP_ARG = ("composite_literal", "int_literal", "float_literal", "nil", "true", "false", "func_literal", "unary_expression",
                   "rune_literal")
PREPARE = {"Prepare", "PrepareContext", "PrepareNamed", "PrepareNamedContext", "Preparex", "PreparexContext"}
STMT_METHODS = {name + suffix for name in ("Exec", "MustExec", "Get", "Select", "Query", "QueryRow", "Queryx", "QueryRowx")
                for suffix in ("", "Context")}


class Res:
    """A resolved string: text with «expr» placeholders, and how it was reached."""

    __slots__ = ("text", "dynamic", "via_name", "from_file", "alts")

    def __init__(self, text: str, dynamic: bool = False, via_name: bool = False, from_file: bool = False,
                 alts: list[str] | None = None):
        self.text = text
        self.dynamic = dynamic
        self.via_name = via_name
        self.from_file = from_file
        # Complete alternative texts of this same value, one per mutually exclusive branch (if / else,
        # switch cases). `text` then holds a run-time part where the branches differ.
        self.alts = alts

    @property
    def resolution(self) -> str:
        if self.dynamic:
            return "template"
        if self.from_file:
            return "file"
        return "constant" if self.via_name else "literal"

    def named(self) -> "Res":
        return Res(self.text, self.dynamic, True, self.from_file, self.alts)

    def dyn(self) -> "Res":
        return Res(self.text, True, self.via_name, self.from_file, self.alts)


def _join(parts: list[Res]) -> Res:
    """Concatenate. Alternatives of a part carry over: each combination is one alternative of the whole,
    up to MAX_VARIANTS; past that only the text with run-time parts is kept."""
    alts: list[str] | None = None
    if any(p.alts for p in parts):
        alts = [""]
        for p in parts:
            options = p.alts or [p.text]
            if len(alts) * len(options) > MAX_VARIANTS:
                alts = None
                break
            alts = [a + o for a in alts for o in options]
    return Res("".join(p.text for p in parts), any(p.dynamic for p in parts), any(p.via_name for p in parts),
               any(p.from_file for p in parts), alts)


def _txt(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _ph_text(text: str) -> Res:
    return Res("«" + part_text(text).replace("»", ">") + "»", dynamic=True)


def _ph(node: Node) -> Res:
    return _ph_text(_txt(node))


def _walk(node: Node, stop: tuple[str, ...] = ()):
    """Depth-first over descendants, not descending into node types in `stop`."""
    return walk_tree(node, stop)


def _within(inner: Node, outer: Node) -> bool:
    return outer.start_byte <= inner.start_byte and inner.end_byte <= outer.end_byte


def _unescape(m: re.Match) -> str:
    s = m.group(0)[1:]
    if s in SIMPLE_ESC:
        return SIMPLE_ESC[s]
    try:
        return chr(int(s[1:], 16)) if s[0] in "xuU" else chr(int(s, 8))
    except ValueError:
        return m.group(0)


def decode_string(node: Node) -> str:
    text = _txt(node)
    if node.type == "raw_string_literal":
        return text[1:-1].replace("\r", "")
    return ESC_RE.sub(_unescape, text[1:-1])


def _strip_parens(node: Node | None) -> Node | None:
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    return node


def callee_name(fn: Node | None) -> tuple[str, Node | None, str]:
    """(last segment, receiver node, dotted text) of a call's function; generic instantiation ignored."""
    while fn is not None and fn.type in ("index_expression", "type_instantiation_expression", "parenthesized_expression"):
        fn = fn.child_by_field_name("operand") or (fn.named_children[0] if fn.named_children else None)
    if fn is None:
        return "", None, ""
    if fn.type == "identifier":
        name = _txt(fn)
        return name, None, name
    if fn.type == "selector_expression":
        field, operand = fn.child_by_field_name("field"), fn.child_by_field_name("operand")
        if field is None:
            return "", None, ""
        name = _txt(field)
        dotted = (_txt(operand) + "." + name) if operand is not None and operand.type == "identifier" else name
        return name, operand, dotted
    return "", None, ""


def call_args(call: Node) -> list[Node]:
    args = call.child_by_field_name("arguments")
    return [a for a in args.named_children if a.type != "comment"] if args is not None else []


def param_names(func: Node) -> list[str]:
    """Flattened parameter names in positional order ("" for an unnamed one)."""
    out: list[str] = []
    params = func.child_by_field_name("parameters")
    if params is None:
        return out
    for p in params.named_children:
        if p.type not in ("parameter_declaration", "variadic_parameter_declaration"):
            continue
        names = [_txt(c) for c in p.children_by_field_name("name")]
        out.extend(names or [""])
    return out


def is_ctx(arg: Node) -> bool:  # noqa: C901
    """A context.Context argument, judged by its text."""
    if arg.type == "identifier":
        return bool(CTX_NAME.match(_txt(arg)))
    if arg.type == "selector_expression":
        field = arg.child_by_field_name("field")
        return field is not None and bool(CTX_NAME.match(_txt(field)))
    if arg.type != "call_expression":
        return False
    name = callee_name(arg.child_by_field_name("function"))[0]
    return bool(CTX_NAME.match(name)) or bool(CTX_CALL.search(_txt(arg))) or \
        (name.startswith("With") and any(is_ctx(a) for a in call_args(arg)[:1]))


def leading_ctx(arg: Node) -> bool:
    """A first argument that is a context, or derives one: `ctx`, `withTimeout(ctx)`, `clickhouse.Context(ctx, ...)`."""
    if is_ctx(arg):
        return True
    if arg.type != "call_expression":
        return False
    inner = call_args(arg)
    return bool(inner) and is_ctx(inner[0])


def param_type(func: Node, name: str) -> str:
    params = func.child_by_field_name("parameters")
    for p in (params.named_children if params is not None else ()):
        if p.type in ("parameter_declaration", "variadic_parameter_declaration") \
                and any(_txt(c) == name for c in p.children_by_field_name("name")):
            typ = p.child_by_field_name("type")
            return ("..." if p.type.startswith("variadic") else "") + (_txt(typ) if typ is not None else "")
    return ""


def bare_type(text: str) -> str:
    """`*pkg.Store[T]` -> `Store`."""
    text = text.lstrip("*.").split("[")[0]
    return text.rsplit(".", 1)[-1]


def recv_type(func: Node) -> str:
    recv = func.child_by_field_name("receiver")
    if recv is None:
        return ""
    for p in recv.named_children:
        typ = p.child_by_field_name("type")
        if typ is not None:
            return bare_type(_txt(typ))
    return ""


def sinkish_sql(text: str, engine: str = "", strict: bool = False) -> bool:
    """Is this resolved sink argument SQL?"""
    if not text or len(text.strip()) < 5:
        return False
    if looks_like_sql(text, any_case=True):
        return True
    body = LEAD_HOLES.sub("", text)
    if body != text and (looks_like_sql(body, any_case=True) or SQL_INSIDE.search(body)):
        return True
    if engine == "cypher" and CYPHER_START.match(text):
        return True
    if strict:
        return False
    return bool(STATEMENT_START.match(body))


class Event:
    __slots__ = ("kind", "node", "value", "index", "scope")

    def __init__(self, kind: str, node: Node, value: Node | None, index: int, scope: Node):
        self.kind = kind      # decl | assign | append | param | range | write
        self.node = node      # the statement (or the declaring function / range clause)
        self.value = value    # right-hand expression, range operand or write call
        self.index = index    # which result of a multi-value right-hand side; -1 for one-to-one
        self.scope = scope    # where a declaration is visible


class Wrapper:
    __slots__ = ("name", "index", "engine", "dir", "method", "param", "nparams", "variadic", "recv", "test")

    def __init__(self, name: str, index: int, engine: str, dir: str, method: bool, param: str, nparams: int, variadic: bool,
                 recv: str = "", test: bool = False):
        self.name, self.index, self.engine, self.dir, self.method, self.param = name, index, engine, dir, method, param
        self.nparams, self.variadic, self.recv, self.test = nparams, variadic, recv, test


class Ctx:
    """State shared by every file of one run."""

    def __init__(self, root: Path, rules: LangRules):
        self.root = root
        self.rules = rules
        self.files: dict[str, GoFile] = {}
        self.dir_files: dict[str, list[GoFile]] = defaultdict(list)
        self.pkg_decls: dict[str, dict[str, tuple[GoFile, str]]] = defaultdict(dict)
        self.pkg_funcs: dict[str, dict[str, list[tuple[GoFile, Node]]]] = defaultdict(lambda: defaultdict(list))
        self.pkg_engines: dict[str, set[str]] = defaultdict(set)
        self.pkg_db: set[str] = set()
        self.global_consts: dict[str, set[str]] = defaultdict(set)
        self.used_globals: set[str] = set()
        self.wrappers: dict[str, list[Wrapper]] = defaultdict(list)
        self.env: dict[int, dict[str, Res | None]] = {}
        self.resolving: set[tuple] = set()
        self.file_cache: dict[str, str | None] = {}
        self.modules: dict[str, tuple[str, str] | None] = {}
        self.sink_args: dict[str, list[int]] = {}
        self.sink_engine: dict[str, str] = {}
        self._repo_modules: dict[str, str] | None = None
        self._modules_for = -1
        self._handles = None
        self.weak: set[str] = set()
        self.passthrough: set[str] = set()
        for s in rules.sinks:
            for name in s.names:
                if "passthrough" in s.kwargs:
                    self.passthrough.add(name)
                elif "weak" in s.kwargs:
                    self.weak.add(name)
                self.sink_args.setdefault(name, s.args)
                self.sink_engine.setdefault(name, s.engine)

    def import_engine(self, path: str) -> str | None:
        """Engine for an import path by longest rule prefix; None when the path is not a database package."""
        best = None
        for prefix, engine in self.rules.imports.items():
            if (path == prefix or path.startswith(prefix + "/")) and (best is None or len(prefix) > len(best[0])):
                best = (prefix, engine)
        return best[1] if best is not None else None

    def module_of(self, dir: str) -> tuple[str, str] | None:
        """(module path, module dir) from the nearest go.mod at or above `dir`."""
        if dir in self.modules:
            return self.modules[dir]
        found = None
        text = read_text(self.root / dir / "go.mod")
        if text is not None:
            m = re.search(r"^module\s+(\S+)", text, re.M)
            if m:
                found = (m.group(1).strip('"'), dir)
        if found is None and dir:
            found = self.module_of(os.path.dirname(dir))
        self.modules[dir] = found
        return found

    def import_dir(self, from_dir: str, path: str) -> str | None:
        mod = self.module_of(from_dir)
        if mod is not None:
            module, mdir = mod
            if path == module:
                return mdir
            if path.startswith(module + "/"):
                return os.path.normpath(os.path.join(mdir, path[len(module) + 1:]))
        # another module of the same repository (a go.work workspace, or a `replace` to a sibling directory):
        # the module whose path is the longest prefix of the import path
        best = None
        for module, mdir in self.repo_modules().items():
            if (path == module or path.startswith(module + "/")) and (best is None or len(module) > len(best[0])):
                best = (module, mdir)
        if best is None or (mod is not None and best[0] == mod[0]):
            return None
        rest = path[len(best[0]) + 1:] if path != best[0] else ""
        found = os.path.normpath(os.path.join(best[1], rest)) if rest else best[1]
        return found if found in self.dir_files else None

    def repo_modules(self) -> dict[str, str]:
        """Module path -> directory of every go.mod above a directory with Go files."""
        if self._repo_modules is None or self._modules_for != len(self.dir_files):
            self._repo_modules, self._modules_for = {}, len(self.dir_files)
            for d in list(self.dir_files):
                mod = self.module_of(d)
                if mod is not None:
                    self._repo_modules.setdefault(mod[0], mod[1])
        return self._repo_modules

    @property
    def handles(self):
        """Where each call's handle comes from (engine_go.Handles), built on first use."""
        if self._handles is None:
            from .engine_go import Handles
            self._handles = Handles(self)
        return self._handles

    def read_file(self, rel: str) -> str | None:
        if rel not in self.file_cache:
            p = (self.root / rel)
            try:
                inside = p.resolve().is_relative_to(self.root) and p.is_file()
            except OSError:
                inside = False
            self.file_cache[rel] = read_text(p) if inside else None
        return self.file_cache[rel]


GENERIC_CONVERSION = Query(LANG, "(type_conversion_expression type: (generic_type type_arguments: (type_arguments) @args))")
METHOD_PARAMS = re.compile(rb"func[ \t]+\([^()\n]+\)[ \t]+\w+(\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\])(?=\()")


def _parse(src: bytes):
    """Recover generic method declarations and calls misparsed by older tree-sitter grammars.

    A single-argument f[T](x) is syntactically ambiguous with a conversion. Treat it
    as a candidate call, still requiring the usual receiver and sink evidence. Keep
    offsets and line numbers intact, including inside multiline signatures.
    """
    parser = Parser(LANG)
    tree = parser.parse(src)
    if b"[" not in src:
        return tree
    spans = []
    if tree.root_node.has_error:
        for n in tree.root_node.named_children:
            if n.has_error and (match := METHOD_PARAMS.match(src, n.start_byte)):
                spans.append(match.span(1))
    for args in QueryCursor(GENERIC_CONVERSION).captures(tree.root_node).get("args", ()):
        spans.append((args.start_byte, args.end_byte))
    if not spans:
        return tree
    repaired = bytearray(src)
    for start, end in spans:
        repaired[start:end] = re.sub(rb"[^\r\n]", b" ", src[start:end])
    return parser.parse(bytes(repaired))


class GoFile:
    def __init__(self, rel: str, src: bytes, ctx: Ctx):
        self.rel = rel
        self.dir = os.path.dirname(rel)
        self.ctx = ctx
        self.tree = _parse(src)
        self.root = self.tree.root_node
        self.imports: dict[str, str] = {}          # alias -> import path
        self.side_imports: list[str] = []          # every `_` and `.` import (one alias, several paths)
        self.decls: dict[str, tuple[Node | None, str, int]] = {}   # package-level name -> (value, embed path, result index)
        self.embed_fs: set[str] = set()
        self.package = ""
        self.consumed: set[int] = set()            # string nodes already attached to a reported site
        self._events_cache: dict[int, dict[str, list[Event]]] = {}
        self._decl_cache: dict[str, Res | None] = {}
        self._decl_used: set[str] = set()
        self._ovr: dict[tuple[int, str], Res | None] = {}
        self._keyed: dict[str, list[tuple[Node, str]]] | None = None
        self.test = is_test_path(rel)
        self.closures: dict[tuple[int, str], int] = {}   # (enclosing function, local name) -> SQL index of a closure
        self.src = src
        caps = QueryCursor(SCAN).captures(self.root)
        self.calls: list[Node] = sorted(caps.get("call", []), key=lambda n: n.start_byte)
        self.strings: list[Node] = sorted(caps.get("str", []), key=lambda n: n.start_byte)
        self._index()
        engines = {e for e in (ctx.import_engine(p) for p in [*self.imports.values(), *self.side_imports]) if e is not None}
        self.has_db = bool(engines)
        self.engines = {e for e in engines if e}
        if self.has_db:
            ctx.pkg_db.add(self.dir)
        ctx.pkg_engines[self.dir] |= self.engines

    # ---- indexing -------------------------------------------------------
    def _index(self) -> None:
        prev = None
        for n in self.root.named_children:
            t = n.type
            if t == "package_clause":
                self.package = _txt(n.named_children[0]) if n.named_children else ""
            elif t == "import_declaration":
                for spec in _walk(n):
                    if spec.type != "import_spec":
                        continue
                    path = spec.child_by_field_name("path")
                    if path is None:
                        continue
                    p = _txt(path).strip('"`')
                    name = spec.child_by_field_name("name")
                    alias = _txt(name) if name is not None else re.sub(r"^go-|\.go$|-go$", "", self._last_seg(p))
                    if alias in ("_", "."):
                        self.side_imports.append(p)     # several driver registrations share the alias `_`
                    self.imports[alias] = p
            elif t in ("const_declaration", "var_declaration"):
                embed = ""
                if prev is not None and prev.type == "comment" and prev.end_point[0] + 1 == n.start_point[0]:
                    m = re.match(r"//go:embed\s+(\S+)", _txt(prev))
                    embed = m.group(1).strip('"`') if m else ""
                group_embed = embed
                for spec in _walk(n, stop=("const_spec", "var_spec")):
                    if spec.type not in ("const_spec", "var_spec"):
                        continue
                    embed = group_embed
                    before = spec.prev_named_sibling   # //go:embed inside a `var ( ... )` block
                    if before is not None and before.type == "comment" and before.end_point[0] + 1 == spec.start_point[0]:
                        m = re.match(r"//go:embed\s+(\S+)", _txt(before))
                        embed = m.group(1).strip('"`') if m else ""
                    names = spec.children_by_field_name("name")
                    value = spec.child_by_field_name("value")
                    values = value.named_children if value is not None else []
                    typ = spec.child_by_field_name("type")
                    for i, nm in enumerate(names):
                        name = _txt(nm)
                        if embed and typ is not None and _txt(typ).endswith("FS"):
                            self.embed_fs.add(name)
                            continue
                        if len(values) == len(names):
                            self.decls.setdefault(name, (values[i], "", -1))
                        elif len(values) == 1:
                            self.decls.setdefault(name, (values[0], "", i))
                        else:
                            self.decls.setdefault(name, (None, embed, -1))
                        self.ctx.pkg_decls[self.dir].setdefault(name, (self, name))
            elif t in FUNC_DECL:
                nm = n.child_by_field_name("name")
                if nm is not None:
                    self.ctx.pkg_funcs[self.dir][_txt(nm)].append((self, n))
            prev = n

    @staticmethod
    def _last_seg(path: str) -> str:
        segs = path.split("/")
        if len(segs) > 1 and re.fullmatch(r"v\d+", segs[-1]):
            return segs[-2]
        return segs[-1]

    def file_engine(self) -> str:
        return self.engine_source()[0]

    def engine_source(self) -> tuple[str, str, str]:
        """(engine, basis, unsure) the file's own imports or its package give its calls: basis `file` for the file's
        driver imports, `package` for the package's (engine_go.Handles.package), `package_name` for a package
        named after an engine. `unsure` says why there is none when the evidence names two engines."""
        if len(self.engines) == 1:
            return next(iter(self.engines)), "file", ""
        if self.engines:
            return "", "", f"the file imports drivers for {' and '.join(sorted(self.engines))}"
        try:
            eng, unsure = self.ctx.handles.package(self.dir)
        except Exception:       # the package evidence is an aid: without it, the file says nothing
            eng, unsure = "", ""
        if eng:
            return eng, "package", ""
        if unsure:
            return "", "", unsure
        named = PKG_ENGINES.get(self.package, "")
        return named, "package_name" if named else "", ""

    def reset(self) -> None:
        """Forget which strings were used: the passes before call-site extraction only collect."""
        self.consumed.clear()
        self._decl_used.clear()
        self.closures.clear()

    # ---- scopes ---------------------------------------------------------
    @staticmethod
    def _enclosing(node: Node, types: tuple[str, ...]) -> Node | None:
        n = node.parent
        while n is not None:
            if n.type in types:
                return n
            n = n.parent
        return None

    @staticmethod
    def _top_func(node: Node) -> Node | None:
        top, n = None, node.parent
        while n is not None:
            if n.type in FUNC_TYPES:
                top = n
            n = n.parent
        return top

    def _events(self, top: Node) -> dict[str, list[Event]]:
        cached = self._events_cache.get(top.id)
        if cached is not None:
            return cached
        ev: dict[str, list[Event]] = defaultdict(list)

        def scope_of(n: Node) -> Node:
            return self._enclosing(n, SCOPE_TYPES) or top

        def add_params(func: Node) -> None:
            for name in param_names(func):
                if name and name != "_":
                    ev[name].append(Event("param", func, None, -1, func))
            recv = func.child_by_field_name("receiver")
            if recv is not None:
                for p in recv.named_children:
                    for c in p.children_by_field_name("name"):
                        ev[_txt(c)].append(Event("param", func, None, -1, func))

        def pairs(lefts: list[Node], rights: list[Node]):
            for i, left in enumerate(lefts):
                if left.type != "identifier" or _txt(left) == "_":
                    continue
                if len(rights) == len(lefts):
                    yield _txt(left), rights[i], -1
                elif len(rights) == 1:
                    yield _txt(left), rights[0], i
                else:
                    yield _txt(left), None, -1

        add_params(top)
        for n in _walk(top):
            t = n.type
            if t == "short_var_declaration" or t == "assignment_statement":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                if left is None:
                    continue
                rights = right.named_children if right is not None else []
                if t == "short_var_declaration":
                    kind = "decl"
                else:
                    op = n.child_by_field_name("operator")
                    optxt = _txt(op) if op is not None else "="
                    kind = "assign" if optxt == "=" else "append" if optxt == "+=" else ""
                    if not kind:
                        continue
                for name, value, index in pairs(left.named_children, rights):
                    ev[name].append(Event(kind, n, value, index, scope_of(n)))
            elif t in ("var_spec", "const_spec"):
                value = n.child_by_field_name("value")
                rights = value.named_children if value is not None else []
                names = n.children_by_field_name("name")
                for i, nm in enumerate(names):
                    v, index = (rights[i], -1) if len(rights) == len(names) else (rights[0], i) if len(rights) == 1 else (None, -1)
                    ev[_txt(nm)].append(Event("decl", n, v, index, scope_of(n)))
            elif t == "range_clause":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                loop = n.parent if n.parent is not None else n
                declares = any(c.type == ":=" for c in n.children)
                if left is not None and declares:
                    idents = [c for c in left.named_children if c.type == "identifier"]
                    for i, c in enumerate(idents):
                        if _txt(c) != "_":
                            ev[_txt(c)].append(Event("range", n, right if i == len(left.named_children) - 1 and i > 0 else None, i, loop))
            elif t == "func_literal":
                add_params(n)
            elif t == "call_expression":
                name, recv, _ = callee_name(n.child_by_field_name("function"))
                if name in BUILDER_WRITES and recv is not None and recv.type == "identifier":
                    ev[_txt(recv)].append(Event("write", n, n, -1, scope_of(n)))
                elif name in FPRINT and recv is not None and _txt(recv) == "fmt":
                    args = call_args(n)
                    target = args[0] if args else None
                    if target is not None and target.type == "unary_expression" and target.named_children:
                        target = target.named_children[0]
                    if target is not None and target.type == "identifier":
                        ev[_txt(target)].append(Event("write", n, n, -1, scope_of(n)))
        for lst in ev.values():
            lst.sort(key=lambda e: (e.node.start_byte, e.kind != "param"))
        self._events_cache[top.id] = ev
        return ev

    def _conditional(self, node: Node, anchor: Node, top: Node) -> bool:
        """True when `node` sits in a branch or loop body that `anchor` is not part of."""
        n = node.parent
        while n is not None and n.id != top.id:
            if n.type in COND_TYPES and not _within(anchor, n):
                return True
            n = n.parent
        return False

    def _local(self, name: str, anchor: Node) -> tuple[Node, Event, list[Event]] | None:
        """The declaration of `name` visible at `anchor`, and the later events that precede the anchor."""
        top = self._top_func(anchor)
        if top is None:
            return None
        events = self._events(top).get(name)
        if not events:
            return None
        decl_at = None
        for i, e in enumerate(events):
            if e.kind in ("param", "range"):
                if _within(anchor, e.scope):
                    decl_at = i
            elif e.kind == "decl" and e.node.end_byte <= anchor.start_byte and _within(anchor, e.scope):
                decl_at = i
        if decl_at is None:
            return None
        later = [e for e in events[decl_at + 1:] if e.node.end_byte <= anchor.start_byte and e.kind not in ("param", "range", "decl")]
        return top, events[decl_at], later

    # ---- resolution -----------------------------------------------------
    def resolve(self, node: Node | None, at: Node | None, depth: int = 0) -> Res | None:
        """Resolve an expression to SQL text. `at` is the statement it feeds, used to
        pick the assignments that precede it. Returns None when nothing is known."""
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t in STRING_TYPES:
            return Res(decode_string(node))
        if t == "parenthesized_expression":
            return self.resolve(node.named_children[0], at, depth) if node.named_children else None
        if t == "binary_expression":
            op = node.child_by_field_name("operator")
            if op is None or _txt(op) != "+":
                return None
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            l, r = self.resolve(left, at, depth), self.resolve(right, at, depth)
            if l is None and r is None:
                return None
            return _join([l or _ph(left), r or _ph(right)])
        if t == "identifier":
            return self._name(node, at, depth)
        if t == "selector_expression":
            return self._selector(node, depth)
        if t == "type_conversion_expression":
            return self.resolve(node.child_by_field_name("operand"), at, depth)
        if t == "call_expression":
            return self._call(node, at, depth)
        if t == "slice_expression":
            # Go string slices count bytes. Preserve the query prefix when
            # trimming a known ASCII separator after a dynamic list.
            src = node.child_by_field_name("operand")
            if src is None or src.type != "identifier":
                return None
            name = re.escape(_txt(src))
            trim = re.fullmatch(rf"{name}\s*\[\s*0?\s*:\s*len\(\s*{name}\s*\)\s*-\s*([1-9]\d?)\s*\]", _txt(node))
            if trim:
                size = int(trim[1])
                value = self.resolve(src, at, depth + 1)
                if value and not value.alts and len(value.text) >= size and re.fullmatch(r"[,; \t\r\n]+", value.text[-size:]):
                    return Res(value.text[:-size], value.dynamic, value.via_name, value.from_file)
            return None
        if t == "index_expression":
            index = node.child_by_field_name("index")
            if index is not None and index.type == "int_literal" and _txt(index).isdigit():
                items = self._list(node.child_by_field_name("operand"), at, depth + 1)
                if items is not None and int(_txt(index)) < len(items[0]):
                    return items[0][int(_txt(index))].named()
        return None

    def _selector(self, node: Node, depth: int) -> Res | None:
        operand, field = node.child_by_field_name("operand"), node.child_by_field_name("field")
        if operand is None or field is None or operand.type != "identifier":
            return None
        path = self.imports.get(_txt(operand))
        if path is None:
            return None
        name = _txt(field)
        target = self.ctx.import_dir(self.dir, path)
        if target is not None:
            hit = self.ctx.pkg_decls.get(target, {}).get(name)
            if hit is not None:
                return hit[0].decl_value(name, depth + 1)
            return None
        return self._global(name)

    def _global(self, name: str) -> Res | None:
        values = self.ctx.global_consts.get(name)
        if values and len(values) == 1:
            value = next(iter(values))
            self.ctx.used_globals.add(value)
            return Res(value, False, True)
        return None

    def decl_value(self, name: str, depth: int = 0) -> Res | None:
        """Value of a package-level const or var of this file."""
        if name in self._decl_cache:
            res = self._decl_cache[name]
            if res is not None and name not in self._decl_used:
                self._decl_used.add(name)
                value = self.decls[name][0]
                if value is not None:
                    self._consume(value)
            return res
        entry = self.decls.get(name)
        if entry is None:
            return None
        key = ("decl", self.rel, name)
        if key in self.ctx.resolving:
            return None
        self.ctx.resolving.add(key)
        try:
            value, embed, index = entry
            res = None
            if embed:
                text = self.ctx.read_file(os.path.normpath(os.path.join(self.dir, embed)))
                res = Res(text, False, True, True) if text is not None else None
            elif value is not None:
                v = _strip_parens(value)
                if index >= 0:
                    r = self._call(v, None, depth, index) if v is not None and v.type == "call_expression" else None
                else:
                    r = self.resolve(value, None, depth)
                if r is not None:
                    self._consume(value)
                    res = r.named()
        finally:
            self.ctx.resolving.discard(key)
        if depth <= 2:
            self._decl_cache[name] = res
            if res is not None:
                self._decl_used.add(name)
        return res

    def _name(self, node: Node, at: Node | None, depth: int) -> Res | None:
        name = _txt(node)
        anchor = at or node
        if (anchor.id, name) in self._ovr:
            return self._ovr[(anchor.id, name)]
        local = self._local(name, anchor)
        if local is not None:
            top, decl, later = local
            if decl.kind == "param":
                env = self.ctx.env.get(decl.node.id)
                return env.get(name) if env else None
            if decl.kind == "range":
                return None
            key = ("name", decl.node.id, name, anchor.id)
            if key in self.ctx.resolving:
                return None
            self.ctx.resolving.add(key)
            try:
                return self._fold(name, anchor, top, decl, later, depth)
            finally:
                self.ctx.resolving.discard(key)
        return self._package_name(name, depth)

    def _package_name(self, name: str, depth: int) -> Res | None:
        if name in self.decls:
            return self.decl_value(name, depth + 1)
        hit = self.ctx.pkg_decls.get(self.dir, {}).get(name)
        if hit is not None:
            return hit[0].decl_value(name, depth + 1)
        if name in ("nil", "true", "false", "err"):
            return None
        return self._global(name)

    def _event_value(self, e: Event, depth: int) -> Res | None:
        if e.value is None:
            return None
        if e.index >= 0:
            v = _strip_parens(e.value)
            return self._call(v, e.node, depth + 1, e.index) if v is not None and v.type == "call_expression" else None
        return self.resolve(e.value, e.node, depth + 1)

    def _arm(self, node: Node, anchor: Node, top: Node) -> tuple[int, int] | None:
        """(branching statement, arm) when `node` sits directly in one arm of an if / else chain or of a
        switch that `anchor` is not part of: two events in different arms of one statement never both run."""
        n = node.parent
        while n is not None and n.id != top.id:
            if n.type in COND_TYPES and not _within(anchor, n):
                parent = n.parent
                if n.type == "block" and parent is not None and parent.type == "if_statement":
                    root = parent        # `else if` chains hang off the first `if`
                    while root.parent is not None and root.parent.type == "if_statement":
                        alt = root.parent.child_by_field_name("alternative")
                        if alt is None or alt.id != root.id:
                            break
                        root = root.parent
                    return (root.id, n.id) if not _within(anchor, root) else None
                if n.type in ("expression_case", "default_case", "type_case") and parent is not None:
                    return (parent.id, n.id) if not _within(anchor, parent) else None
                return None      # a loop body or a closure: not an alternative
            n = n.parent
        return None

    def _fold(self, name: str, anchor: Node, top: Node, decl: Event, later: list[Event], depth: int) -> Res | None:
        """Value of a local string at `anchor`: its declaration, then `=` and `+=` in order.

        `+=` in different arms of one if / else or switch are alternatives, never one text: the value
        gets one complete variant per arm (`alts`), and a run-time part in their place in `text`."""
        arms: dict[int, tuple[int, int]] = {}
        for e in later:
            if e.kind == "append":
                arm = self._arm(e.node, anchor, top)
                if arm is not None:
                    arms[e.node.id] = arm
        groups: dict[int, list[int]] = {}     # branching statement -> its arms that append, in order
        for e in later:
            arm = arms.get(e.node.id)
            if arm is not None and arm[1] not in groups.setdefault(arm[0], []):
                groups[arm[0]].append(arm[1])
        groups = {g: a for g, a in groups.items() if len(a) > 1}
        if not groups:
            return self._fold_once(name, anchor, top, decl, later, depth, arms, None)
        merged = self._fold_once(name, anchor, top, decl, later, depth, arms, {g: -1 for g in groups})
        if merged is None:
            return None
        total = 1
        for a in groups.values():
            total *= len(a)
        if total > MAX_VARIANTS:
            return merged
        choices: list[dict[int, int]] = [{}]
        for g, a in groups.items():
            choices = [{**c, g: arm} for c in choices for arm in a]
        alts: list[str] = []
        for choice in choices:
            r = self._fold_once(name, anchor, top, decl, later, depth, arms, choice)
            for text in ((r.alts or [r.text]) if r is not None else ()):
                if text not in alts:
                    alts.append(text)
        merged.alts = alts if 1 < len(alts) <= MAX_VARIANTS else None
        return merged

    def _fold_once(self, name: str, anchor: Node, top: Node, decl: Event, later: list[Event], depth: int,
                   arms: dict[int, tuple[int, int]], choice: dict[int, int] | None) -> Res | None:
        """One reading of the events. `choice` picks an arm per branching statement with alternatives
        (-1: a run-time part stands for all of its arms); None means there are none."""
        if decl.value is None and decl.node.type == "var_spec":
            typ = decl.node.child_by_field_name("type")
            state: Res | None = Res("") if typ is not None and _txt(typ) == "string" else None
        else:
            state = self._event_value(decl, depth)
        used = [decl]
        branched = False
        held: set[int] = set()
        for e in later:
            if e.kind == "write":
                continue
            arm = arms.get(e.node.id) if choice else None
            if arm is not None and arm[0] in choice:
                picked = choice[arm[0]]
                used.append(e)
                if picked == -1:
                    if arm[0] not in held and state is not None:
                        held.add(arm[0])
                        gap = "" if not state.text or state.text[-1].isspace() else " "
                        state = _join([state, Res(gap), _ph_text("one of the branches at line %d" % (e.node.start_point[0] + 1))])
                    branched = True
                    continue
                if picked != arm[1]:
                    continue
                branched = True
            cond = self._conditional(e.node, anchor, top)
            self._ovr[(e.node.id, name)] = state
            try:
                if e.kind == "assign":
                    value = self._event_value(e, depth)
                    if cond:
                        branched = True
                        if state is None or (not state.text and value is not None):
                            state = value
                    else:
                        state, branched = value, False
                else:
                    piece = self._event_value(e, depth) or (_ph(e.value) if e.value is not None else _ph_text("…"))
                    if cond and piece.text.strip().upper() in SEPARATORS:
                        branched = True
                    elif state is not None:
                        state = _join([state, piece])
                        branched = branched or cond
            finally:
                self._ovr.pop((e.node.id, name), None)
            used.append(e)
        if state is None:
            return None
        for e in used:
            if e.value is not None:
                self._consume(e.value)
        return Res(state.text, state.dynamic or branched, True, state.from_file, state.alts)

    def _builder(self, name: str, at: Node, depth: int) -> Res | None:
        """Text written to a strings.Builder / bytes.Buffer before `at`."""
        local = self._local(name, at)
        if local is None:
            return None
        top, decl, later = local
        if decl.kind != "decl":
            return None
        parts: list[Res] = []
        dynamic = False
        if decl.value is not None:
            v = _strip_parens(decl.value)
            if v is not None and v.type == "call_expression":
                cname, _, dotted = callee_name(v.child_by_field_name("function"))
                args = call_args(v)
                if dotted in ("bytes.NewBufferString", "bytes.NewBuffer") and args:
                    parts.append(self.resolve(args[0], decl.node, depth + 1) or _ph(args[0]))
                elif cname != "new":
                    return None
        seen_write = False
        for e in later:
            if e.kind != "write":
                if e.kind == "assign":
                    return None
                continue
            call = e.node
            cname, recv, _ = callee_name(call.child_by_field_name("function"))
            args = call_args(call)
            cond = self._conditional(call, at, top)
            piece: Res | None = None
            if cname == "Reset":
                if not cond:
                    parts, dynamic = [], False
                continue
            if cname in FPRINT:
                rest = args[1:]
                if cname == "Fprintf":
                    piece = self._sprintf(rest, call, depth + 1) if rest else None
                else:
                    piece = _join([self.resolve(a, call, depth + 1) or _ph(a) for a in rest]) if rest else Res("")
                    if cname == "Fprintln":
                        piece = _join([piece, Res("\n")])
            elif cname == "WriteString" or cname == "Write":
                piece = self.resolve(args[0], call, depth + 1) if args else None
            elif cname in ("WriteByte", "WriteRune") and args and args[0].type == "rune_literal":
                piece = Res(ESC_RE.sub(_unescape, _txt(args[0])[1:-1]))
            if piece is None:
                piece = _ph(args[-1]) if args else _ph_text("…")
            for a in args:
                self._consume(a)
            seen_write = True
            dynamic = dynamic or cond
            if cond and piece.text.strip().upper() in SEPARATORS:
                continue   # `if i > 0 { b.WriteString(", ") }`: joins repeated parts, not part of one statement
            parts.append(piece)
        if not seen_write and not parts:
            return None
        r = _join(parts)
        return Res(r.text, r.dynamic or dynamic, True, r.from_file)

    def _list(self, node: Node | None, at: Node | None, depth: int, ret_index: int = 0,
              *, skip: set[int] | None = None) -> tuple[list[Res], bool] | None:
        """Elements of a []string expression, and whether the list depends on run-time branches."""
        node = _strip_parens(node)
        if node is None or depth > MAX_DEPTH:
            return None
        if node.type == "composite_literal":
            typ, body = node.child_by_field_name("type"), node.child_by_field_name("body")
            if typ is None or body is None or typ.type not in ("slice_type", "array_type", "implicit_length_array_type", "map_type"):
                return None
            items = []
            for el in body.named_children:
                if el.type == "keyed_element":     # map[string]string{"name": `SELECT ...`}: the values
                    el = el.child_by_field_name("value") or el
                if el.type != "literal_element" or not el.named_children:
                    return None
                items.append(self.resolve(el.named_children[0], at or node, depth + 1) or _ph(el.named_children[0]))
            return items, False
        if node.type == "call_expression":
            name, recv, dotted = callee_name(node.child_by_field_name("function"))
            args = call_args(node)
            if dotted == "slices.Concat" and args:
                out: list[Res] = []
                dyn = False
                for a in args:
                    part = self._list(a, at, depth + 1)
                    if part is None:
                        return None
                    out.extend(part[0])
                    dyn = dyn or part[1]
                return out, dyn
            if name == "append" and recv is None and args:
                base = self._list(args[0], at, depth + 1)
                if base is None:
                    return None
                items, dyn = list(base[0]), base[1]
                for a in args[1:]:
                    if a.type == "variadic_argument":
                        more = self._list(a.named_children[0], at, depth + 1) if a.named_children else None
                        if more is None:
                            items.append(_ph(a))
                            dyn = True
                        else:
                            items.extend(more[0])
                            dyn = dyn or more[1]
                    else:
                        items.append(self.resolve(a, at, depth + 1) or _ph(a))
                return items, dyn
            # A filter helper may return both a []string and its []any. Follow only
            # a unique return and the requested slot, never guess between paths.
            if recv is not None or self._local(name, at or node):
                return None
            hit = self._find_fn(name, recv)
            if hit is None:
                return None
            owner, func = hit
            body = func.child_by_field_name("body")
            if body is None:
                return None
            returns = [n for n in _walk(body, stop=("func_literal",)) if n.type == "return_statement"]
            if len(returns) != 1 or not returns[0].named_children:
                return None
            exprs = returns[0].named_children[0].named_children
            if len(exprs) <= ret_index:
                return None
            return owner._list(exprs[ret_index], returns[0], depth + 1)
        if node.type != "identifier":
            return None
        name = _txt(node)
        anchor = at or node
        if (anchor.id, "[]" + name) in self._ovr:
            return self._ovr[(anchor.id, "[]" + name)]   # type: ignore[return-value]
        local = self._local(name, anchor)
        if local is None:
            entry = self.decls.get(name)
            owner = self
            if entry is None:
                hit = self.ctx.pkg_decls.get(self.dir, {}).get(name)
                if hit is None:
                    return None
                owner, entry = hit[0], hit[0].decls.get(name)
            if entry is None or entry[0] is None or entry[2] >= 0:
                return None
            found = owner._list(entry[0], None, depth + 1)
            if found is not None:
                owner._consume(entry[0])
            return found
        top, decl, later = local
        if decl.kind != "decl":
            return None
        if decl.value is None:
            state: tuple[list[Res], bool] | None = ([], False) if decl.node.type == "var_spec" else None
        else:
            v = _strip_parens(decl.value)
            if v is not None and v.type == "nil":
                state = ([], False)
            elif v is not None and v.type == "call_expression" and callee_name(v.child_by_field_name("function"))[0] == "make":
                size = call_args(v)[1:2]   # make([]string, n) is filled by index: not followed
                state = ([], False) if not size or _txt(size[0]) == "0" else None
            else:
                state = self._list(decl.value, decl.node, depth + 1, max(0, decl.index))
        if decl.value is not None:
            self._consume(decl.value)
        for e in later:
            if e.kind != "assign" or e.value is None or (skip and e.node.id in skip):
                continue
            cond = self._conditional(e.node, anchor, top)
            self._ovr[(e.node.id, "[]" + name)] = state   # type: ignore[assignment]
            try:
                value = self._list(e.value, e.node, depth + 1, max(0, e.index))
            finally:
                self._ovr.pop((e.node.id, "[]" + name), None)
            self._consume(e.value)
            if value is None:
                state = (state[0] + [_ph(e.value)], True) if state is not None and cond else None
            elif cond:
                state = (value[0], True)
            else:
                state = value
        return state

    def _sprintf(self, args: list[Node], at: Node | None, depth: int) -> Res | None:
        """fmt.Sprintf: inline arguments that resolve, leave «arg» for the rest."""
        if not args:
            return None
        base = self.resolve(args[0], at, depth)
        if base is None:
            return None
        rest = args[1:]
        out: list[Res] = []
        pos, nxt = 0, 0
        for m in VERB_RE.finditer(base.text):
            out.append(Res(base.text[pos:m.start()]))
            pos = m.end()
            verb = m.group(2)
            if verb == "%":
                out.append(Res("%"))
                continue
            if m.group(1):
                nxt = int(m.group(1)) - 1
            nxt += m.group(0).count("*")
            arg = rest[nxt] if 0 <= nxt < len(rest) else None
            nxt += 1
            if arg is None:
                out.append(_ph_text("arg"))
                continue
            r = self.resolve(arg, at, depth + 1) if verb in "svq" else None
            if r is None and verb == "d" and arg.type == "int_literal":
                r = Res(_txt(arg))
            if r is None:
                out.append(_ph(arg))
            elif verb == "q":
                out.append(_join([Res('"'), r, Res('"')]).named())
            else:
                out.append(r.named() if arg.type not in STRING_TYPES else r)
        out.append(Res(base.text[pos:]))
        joined = _join(out)
        return Res(joined.text, joined.dynamic or base.dynamic, joined.via_name or base.via_name, base.from_file, joined.alts)

    def _call(self, node: Node, at: Node | None, depth: int, ret_index: int = 0) -> Res | None:
        fn = _strip_parens(node.child_by_field_name("function"))
        if fn is not None and fn.type == "func_literal":     # func() string { ... }()
            key = ("fn", fn.id)
            if key in self.ctx.resolving:
                return None
            self.ctx.resolving.add(key)
            try:
                return self._fn_return(fn, depth + 1, ret_index)
            finally:
                self.ctx.resolving.discard(key)
        name, recv, dotted = callee_name(fn)
        args = call_args(node)
        if not name:
            return None
        if ret_index == 0:
            if dotted == "fmt.Sprintf":
                return self._sprintf(args, at, depth)
            if dotted == "fmt.Sprint" and args:
                return _join([self.resolve(a, at, depth + 1) or _ph(a) for a in args])
            if dotted in UNWRAP_CALLS and args:
                return self.resolve(args[0], at, depth + 1)
            if dotted == "strings.Join" and len(args) == 2:
                from .go_fragments import joined
                sep = self.resolve(args[1], at, depth + 1)
                return joined(self, args[0], sep, at, depth + 1) if sep is not None else None
            if dotted in ("strings.ReplaceAll", "strings.Replace") and len(args) >= 3:
                base = self.resolve(args[0], at, depth + 1)
                if base is None:
                    return None
                old, new = self.resolve(args[1], at, depth + 1), self.resolve(args[2], at, depth + 1)
                if old is not None and not old.dynamic and old.text and old.text in base.text:
                    sub = new if new is not None else _ph(args[2])
                    return Res(base.text.replace(old.text, sub.text), base.dynamic or sub.dynamic, True,
                               base.from_file and not sub.dynamic)
                return base.dyn()
            if name == "String" and not args and recv is not None and recv.type == "identifier":
                return self._builder(_txt(recv), at or node, depth + 1)
            if name == "Replace" and len(args) == 1 and recv is not None:
                base = self.resolve(args[0], at, depth + 1)
                return base.dyn() if base is not None else None
        if name == "ReadFile" and len(args) == 1 and recv is not None and recv.type == "identifier":
            owner = _txt(recv)
            if owner in ("os", "ioutil") or owner in self.embed_fs or self._pkg_embed_fs(owner):
                path = self.resolve(args[0], at, depth + 1)
                if path is not None and not path.dynamic and path.text:
                    text = self.ctx.read_file(os.path.normpath(os.path.join(self.dir, path.text)))
                    if text is not None:
                        return Res(text, False, True, True)
                return None
        through = self._through_fn(node, name, recv, args, at, depth, ret_index)
        if through is not None:
            # a helper that computes its result (quote(x), escape(x)) is a run-time part, not a template
            if not through.dynamic or sinkish_sql(through.text):
                return through
            if ret_index == 0:
                from .go_fragments import numeric_fragment
                fragment = numeric_fragment(self, node, name, recv, args)
                if fragment is not None:
                    return fragment
            if recv is None and ret_index == 0 and through.text.startswith(("(", "«")):
                from .go_binds import joined_binds
                binds = joined_binds(self, name, args, at or node, depth, through.text)
                if binds is not None:
                    return Res(binds, dynamic=True, via_name=True)
            # a helper that appends filters, each under its own condition (buildFilterSQL(f): `if f.From != "" { AND
            # created_at >= ... }`): an optional part. Its text is kept, so a rule can tell what it may add
            if ret_index == 0 and re.match(r"\s*(?:AND|OR|WHERE)\b", through.text, re.I) and self._all_writes_conditional(name, recv):
                from .orm_jdbi import MARKER_CHARS
                text = trim(through.text.replace("«", "‹").replace("»", "›"), MARKER_CHARS)
                return Res("«if(" + trim(_txt(node), 40).replace(")", "]").replace("(", "[") + "): " + text + "»", dynamic=True)
            return None
        # scope.SQLFragment() on an interface or struct value: the constant text(s) its implementations return
        if ret_index == 0 and recv is not None:
            from .go_methods import method_text
            text = method_text(self, node, name, recv, args, at, depth)
            if text is not None:
                return text
        # rebind(sql), dedent(sql), ...: a call whose only argument is SQL passes it on
        if ret_index == 0 and len(args) == 1 and self._find_fn(name, recv) is None:
            inner = self.resolve(args[0], at, depth + 1)
            if inner is not None and looks_like_sql(inner.text, any_case=True):
                return inner
        return None

    def _all_writes_conditional(self, name: str, recv: Node | None) -> bool:
        """True when the helper `name` builds its result only from writes and appends that each sit in an if: called with
        nothing set, it returns nothing."""
        hit = self._find_fn(name, recv)
        if hit is None:
            return False
        _, func = hit
        body = func.child_by_field_name("body")
        if body is None:
            return False
        writes = 0
        for n in _walk(body, stop=("func_literal",)):
            grows = (n.type == "call_expression" and callee_name(n.child_by_field_name("function"))[0] in ("WriteString", "Fprintf", "Write")) \
                or (n.type == "assignment_statement" and _txt(n).split("=", 1)[0].rstrip().endswith("+")) \
                or (n.type == "call_expression" and callee_name(n.child_by_field_name("function"))[0] == "append")
            if not grows:
                continue
            writes += 1
            up = n.parent
            while up is not None and up.id != body.id and up.type != "if_statement":
                up = up.parent
            if up is None or up.id == body.id:
                return False
        return writes > 0

    def _pkg_embed_fs(self, name: str) -> bool:
        return any(name in f.embed_fs for f in self.ctx.files.values() if f.dir == self.dir) if name not in self.imports else False

    def _find_fn(self, name: str, recv: Node | None) -> tuple["GoFile", Node] | None:
        """The one function or method this call can mean, looked up by name in the package it names."""
        target = self.dir
        want_method = recv is not None
        if recv is not None and recv.type == "identifier" and _txt(recv) in self.imports:
            found = self.ctx.import_dir(self.dir, self.imports[_txt(recv)])
            if found is None:
                return None
            target, want_method = found, False
        cands = [(f, n) for f, n in self.ctx.pkg_funcs.get(target, {}).get(name, ())
                 if (n.type == "method_declaration") == want_method]
        return cands[0] if len(cands) == 1 else None

    def _through_fn(self, call: Node, name: str, recv: Node | None, args: list[Node], at: Node | None, depth: int,
                    ret_index: int) -> Res | None:
        """A helper in this repo that returns the SQL: resolve its return value with the arguments bound."""
        hit = self._find_fn(name, recv)
        if recv is None and at is not None:
            local = self._local(name, at)      # child := func(table string) string { return `SELECT ...` + table }
            if local is not None:
                v = _strip_parens(local[1].value) if local[1].kind == "decl" and local[1].value is not None else None
                hit = (self, v) if v is not None and v.type == "func_literal" else None
        if hit is None or depth + 1 > MAX_DEPTH:
            return None
        owner, func = hit
        key = ("fn", func.id)
        if key in self.ctx.resolving:
            return None
        names = param_names(func)
        env: dict[str, Res | None] = {}
        for i, pname in enumerate(names):
            if pname and i < len(args) and args[i].type != "variadic_argument":
                env[pname] = self.resolve(args[i], at, depth + 1) or _ph(args[i])
        self.ctx.resolving.add(key)
        saved = self.ctx.env.get(func.id)
        self.ctx.env[func.id] = env
        try:
            return owner._fn_return(func, depth + 1, ret_index)
        finally:
            self.ctx.resolving.discard(key)
            if saved is None:
                self.ctx.env.pop(func.id, None)
            else:
                self.ctx.env[func.id] = saved

    def _fn_return(self, func: Node, depth: int, ret_index: int) -> Res | None:
        body = func.child_by_field_name("body")
        if body is None:
            return None
        found: list[Res] = []
        missing = False
        nodes = []
        for n in _walk(body, stop=("func_literal",)):
            if n.type != "return_statement" or not n.named_children:
                continue
            exprs = n.named_children[0].named_children if n.named_children[0].type == "expression_list" else n.named_children
            if ret_index >= len(exprs):
                continue
            r = self.resolve(exprs[ret_index], n, depth)
            if r is None:
                missing = True
            elif r.text:
                found.append(r)
                nodes.append(exprs[ret_index])
        if not found:
            return None
        sqlish = [r for r in found if sinkish_sql(r.text)]
        pick = (sqlish or found)[-1]
        for n in nodes:
            self._consume(n)
        several = len({r.text for r in found}) > 1 or missing
        return Res(pick.text, pick.dynamic or several, True, pick.from_file, pick.alts)

    def _consume(self, node: Node) -> None:
        if node.type in STRING_TYPES:
            self.consumed.add(node.id)
            return
        if node.child_count == 0:
            return
        for s in _walk(node):
            if s.type in STRING_TYPES:
                self.consumed.add(s.id)

    # ---- call sites -----------------------------------------------------
    def symbol(self, node: Node) -> str:
        """`(*Store).FetchPage` for a pointer receiver, `Store.FetchPage` for a value receiver, `FetchPage` for a function."""
        func = node if node.type in FUNC_DECL else self._enclosing(node, FUNC_DECL)
        if func is None:
            return ""
        nm = func.child_by_field_name("name")
        name = _txt(nm) if nm is not None else ""
        recv = func.child_by_field_name("receiver")
        if recv is None:
            return name
        typ = None
        for p in recv.named_children:
            typ = p.child_by_field_name("type") or typ
        if typ is None:
            return name
        pointer = typ.type == "pointer_type"
        if pointer and typ.named_children:
            typ = typ.named_children[0]
        if typ.type == "generic_type":
            typ = typ.child_by_field_name("type") or typ
        base = _txt(typ)
        return f"(*{base}).{name}" if pointer else f"{base}.{name}"

    def in_loop(self, node: Node) -> bool:
        n = node.parent
        while n is not None and n.type not in FUNC_DECL:
            if n.type == "for_statement":
                return True
            n = n.parent
        return False

    def _param_root(self, arg: Node | None, at: Node, depth: int = 0) -> tuple[Node, str] | None:
        """When `arg` is (a light rewrite of) a parameter of the enclosing named function,
        that function is a wrapper around the driver. Returns (function, parameter name)."""
        arg = _strip_parens(arg)
        if arg is None or depth > 4:
            return None
        t = arg.type
        if t == "identifier":
            name = _txt(arg)
            local = self._local(name, at)
            if local is None:
                return None
            _, decl, later = local
            if decl.kind == "param":
                if decl.node.type not in FUNC_DECL or any(e.kind == "assign" and not self._self_ref(e, name) for e in later):
                    return None
                if param_type(decl.node, name) not in ("string", "[]byte"):
                    return None
                return decl.node, name
            if decl.kind == "decl" and decl.value is not None and decl.index < 0 and not any(e.kind == "assign" for e in later):
                return self._param_root(decl.value, decl.node, depth + 1)
            return None
        if t == "binary_expression":
            # `sql + " FORMAT JSON"`: the parameter leads. `"... FROM " + table` only counts when named like SQL.
            hit = self._param_root(arg.child_by_field_name("left"), at, depth + 1)
            if hit is None:
                hit = self._param_root(arg.child_by_field_name("right"), at, depth + 1)
                if hit is not None and not SQLISH_NAME.search(hit[1]):
                    return None
            return hit
        if t == "type_conversion_expression":
            return self._param_root(arg.child_by_field_name("operand"), at, depth + 1)
        if t == "call_expression":
            _, _, dotted = callee_name(arg.child_by_field_name("function"))
            args = call_args(arg)
            if dotted in UNWRAP_CALLS and args:
                return self._param_root(args[0], at, depth + 1)
        return None

    @staticmethod
    def _self_ref(e: Event, name: str) -> bool:
        return e.value is not None and bool(re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", _txt(e.value)))

    def _ident_type(self, node: Node) -> str:
        """Declared type of a parameter or method receiver used as a call's receiver; "" when unknown."""
        if node.type != "identifier":
            return ""
        name = _txt(node)
        local = self._local(name, node)
        if local is None or local[1].kind != "param":
            return ""
        func = local[1].node
        typ = param_type(func, name)
        if typ:
            return bare_type(typ)
        recv = func.child_by_field_name("receiver")
        if recv is not None and any(_txt(c) == name for p in recv.named_children for c in p.children_by_field_name("name")):
            return recv_type(func)
        return ""

    def _closure_root(self, arg: Node, at: Node) -> tuple[int, str, int] | None:
        """`run := func(sql string) { db.Exec(ctx, sql) }`: (enclosing function id, "run", index of sql)."""
        if arg.type != "identifier":
            return None
        name = _txt(arg)
        local = self._local(name, at)
        if local is None or local[1].kind != "param" or local[1].node.type != "func_literal":
            return None
        lit = local[1].node
        if any(e.kind == "assign" for e in local[2]) or param_type(lit, name) != "string":
            return None
        holder = lit.parent
        if holder is not None and holder.type == "expression_list":
            holder = holder.parent
        if holder is None or holder.type not in ("short_var_declaration", "var_spec", "assignment_statement"):
            return None
        left = holder.child_by_field_name("left") or holder.child_by_field_name("name")
        target = left.named_children[0] if left is not None and left.type == "expression_list" and left.named_children else left
        if target is None or target.type != "identifier":
            return None
        return local[0].id, _txt(target), param_names(lit).index(name)

    def _ctx_first(self, args: list[Node]) -> bool:
        """Is the first argument a context.Context? By its text, else by how the variable was declared."""
        if not args:
            return False
        arg = args[0]
        if leading_ctx(arg):
            return True
        if arg.type != "identifier":
            return False
        local = self._local(_txt(arg), arg)
        if local is None:
            return False
        decl = local[1]
        if decl.kind == "param":
            return "Context" in param_type(decl.node, _txt(arg))
        v = _strip_parens(decl.value) if decl.kind == "decl" else None
        if v is None or v.type != "call_expression":
            return False
        _, _, dotted = callee_name(v.child_by_field_name("function"))
        return dotted.startswith("context.") or leading_ctx(v)

    def _candidates(self, args: list[Node], name: str, recv: Node | None) -> tuple[list[tuple[int, bool]], str, bool] | None:
        """Positional indexes that may hold SQL for this callee, each with whether it is certain (a wrapper of the
        package the call names, or a rule for a name that is not "weak"), the engine the callee implies, and
        whether that engine is certain: False when it is only what same-named methods of other packages talk
        to (`Exec` of the MySQL plugin says nothing sure about `Exec` called in the SQLite one).
        Rule indexes are counted after a leading context argument; wrapper indexes are absolute."""
        ctx = self.ctx
        indexes: list[tuple[int, bool]] = []
        engine = ""
        engine_sure = True
        wrappers = ctx.wrappers.get(name)
        if wrappers:
            target = self.dir
            qualified = recv is not None and recv.type == "identifier" and _txt(recv) in self.imports
            if qualified:
                target = ctx.import_dir(self.dir, self.imports[_txt(recv)]) or ""
            rtype = self._ident_type(recv) if recv is not None and not qualified else ""
            fits = [w for w in wrappers if (w.nparams == len(args) or (w.variadic and len(args) >= w.nparams - 1))
                    and (self.test or not w.test) and not (rtype and w.recv and rtype != w.recv)]
            near = [w for w in fits if w.dir == target and w.method == (recv is not None and not qualified)]
            sure = bool(near)
            if not near and recv is not None and not qualified and name[:1].isupper():
                near = [w for w in fits if w.method]   # an exported method of another package: receiver type unknown
            for w in near:
                if not any(i == w.index for i, _ in indexes):
                    indexes.append((w.index, sure))
            engines = {w.engine for w in near if w.engine}
            engine = next(iter(engines)) if len(engines) == 1 else ""
            engine_sure = sure or not engine
        ruled = name in ctx.sink_args and name not in ctx.passthrough
        if ruled:
            rule_engine = ctx.sink_engine.get(name, "")
            if rule_engine == "cypher" and "cypher" not in self.engines and "cypher" not in ctx.pkg_engines.get(self.dir, ()):
                ruled = False
            else:
                skip = 1 if self._ctx_first(args) else 0
                strong = name not in ctx.weak and len(ctx.sink_args[name]) == 1
                for i in ctx.sink_args[name]:
                    at = next((k for k, (j, _) in enumerate(indexes) if j == i + skip), None)
                    if at is None:
                        indexes.append((i + skip, strong))
                    elif strong:
                        indexes[at] = (i + skip, True)
                if not engine or (rule_engine and not engine_sure):
                    engine, engine_sure = rule_engine, True
        if not indexes:
            return None
        return indexes, engine, engine_sure

    def wrappers(self, names: set[str] | None) -> list[Wrapper]:
        """Functions in this file that pass one of their own parameters to a sink."""
        out = []
        ctx = self.ctx
        for call in self.calls:
            name, recv, dotted = callee_name(call.child_by_field_name("function"))
            if not name or (names is not None and name not in names):
                continue
            passthrough = name in ctx.passthrough
            args = call_args(call)
            if passthrough:
                indexes, engine = [(i, False) for i in ctx.sink_args[name]], ""
            else:
                cand = self._candidates(args, name, recv)
                if cand is None:
                    continue
                indexes, engine, engine_sure = cand
                if not engine_sure:
                    # a wrapper does not inherit the engine of a same-named method somewhere else: with three
                    # database plugins that each define `Exec`, the first one found would name all three
                    engine = ""
            for i, sure in indexes:
                if i >= len(args):
                    continue
                hit = self._param_root(args[i], call)
                if hit is None:
                    continue
                func, pname = hit
                if not sure and not SQLISH_NAME.search(pname):
                    continue
                if not SQLISH_NAME.search(pname) and not (self.has_db or self.dir in ctx.pkg_db):
                    continue
                fname = func.child_by_field_name("name")
                params = param_names(func)
                if fname is None or pname not in params:
                    continue
                plist = func.child_by_field_name("parameters")
                variadic = plist is not None and any(c.type == "variadic_parameter_declaration" for c in plist.named_children)
                out.append(Wrapper(_txt(fname), params.index(pname), engine or self.file_engine(), self.dir,
                                   func.type == "method_declaration", pname, len(params), variadic, recv_type(func),
                                   self.test))
                break
        return out

    def _range_items(self, arg: Node, call: Node) -> list[Res] | None:
        """`for _, stmt := range statements { db.Exec(ctx, stmt) }`: the statements."""
        def indexed(node: Node | None) -> Node | None:
            node = _strip_parens(node)
            if node is None or node.type != "index_expression":
                return None
            index = node.child_by_field_name("index")
            return node.child_by_field_name("operand") if index is not None and index.type != "int_literal" else None

        source, at = indexed(arg), call          # queries[name]: any of the map's values
        if source is None and arg.type == "identifier":
            local = self._local(_txt(arg), call)
            if local is None or local[1].value is None:
                return None
            decl = local[1]
            if decl.kind == "range":
                source, at = decl.value, decl.node
            elif decl.kind == "decl" and not any(e.kind == "assign" for e in local[2]):
                source, at = indexed(decl.value), decl.node   # query, ok := queries[name]
        if source is None:
            return None
        found = self._list(source, at, 1)
        if found is None:
            return None
        self._consume(source)
        return found[0]

    def _field_values(self, arg: Node) -> list[tuple[Res, str]] | None:
        """SQL supplied by struct literals, plus any corroborated engine for each variant."""
        if arg.type != "selector_expression":
            return None
        operand, field = arg.child_by_field_name("operand"), arg.child_by_field_name("field")
        if operand is None or field is None or (operand.type == "identifier" and _txt(operand) in self.imports):
            return None
        name = _txt(field)
        want = self._expr_type(operand, arg)
        out: dict[str, Res] = {}
        sources: dict[str, set[str]] = defaultdict(set)
        pool = self.ctx.dir_files.get(self.dir, ())
        # Without the variable's type, the field name alone decides. That is only safe when the package
        # gives that field name to one struct type: `Query:` in three unrelated literals is three things.
        known = {typ for f in pool if self.test or not f.test for _, typ in f.keyed_values().get(name, ())}
        if not want and len(known) != 1:
            return None
        for f in pool:
            if f.test and not self.test:
                continue      # a literal that exists only in test code never explains an application call
            for value, typ in f.keyed_values().get(name, ()):
                if want and typ and want != typ:
                    continue
                r = f.resolve(value, value, 1)
                if r is not None and looks_like_sql(r.text, any_case=True):
                    f._consume(value)
                    out.setdefault(r.text, r.named())
                    # The same caller may use either driver. Corroborate manager_postgres.go
                    # with postgresSelect... AND another driver's definition of the same field.
                    suffix = Path(f.rel).stem.rsplit("_", 1)[-1].lower()
                    engine = PKG_ENGINES.get(suffix, "")
                    if value.type != "identifier" or not re.match(re.escape(suffix) + r"[A-Z_]", _txt(value)):
                        engine = ""
                    sources[r.text].add(engine)
        if not 0 < len(out) <= MAX_FIELD_VALUES:
            return None
        paired = len(set().union(*sources.values()) - {""}) >= 2
        return [(r, next(iter(sources[sql])) if paired and len(sources[sql]) == 1 else "")
                for sql, r in out.items()]

    def _value_type(self, value: Node | None, at: Node | None, depth: int = 0) -> str:
        value = _strip_parens(value)
        if value is None or depth > 3:
            return ""
        if value.type == "unary_expression" and value.named_children:
            value = value.named_children[0]
        if value.type == "composite_literal":
            typ = value.child_by_field_name("type")
            return bare_type(_txt(typ)) if typ is not None and typ.type in ("type_identifier", "qualified_type", "generic_type") else ""
        if value.type == "call_expression":
            name, recv, _ = callee_name(value.child_by_field_name("function"))
            hit = self._find_fn(name, recv) if name else None
            if hit is not None:
                result = hit[1].child_by_field_name("result")
                if result is not None and result.type != "parameter_list":
                    return bare_type(_txt(result))
        if value.type == "identifier" and at is not None:
            return self._expr_type(value, at, depth + 1)
        return ""

    def _expr_type(self, node: Node, at: Node, depth: int = 0) -> str:
        """Struct type of an identifier, as far as its declaration says; "" when unknown."""
        if node.type != "identifier":
            return ""
        name = _txt(node)
        local = self._local(name, at)
        if local is not None:
            decl = local[1]
            if decl.kind == "param":
                return self._ident_type(node)
            if decl.kind == "decl" and decl.index < 0:
                return self._value_type(decl.value, decl.node, depth)
            return ""
        owner = self if name in self.decls else (self.ctx.pkg_decls.get(self.dir, {}).get(name) or (None,))[0]
        if owner is None:
            return ""
        value, _, index = owner.decls[name]
        return owner._value_type(value, None, depth) if index < 0 else ""

    @staticmethod
    def _literal_type(keyed: Node) -> str:
        """Type name of the struct literal a `name: value` element belongs to; "" for an elided type."""
        lit = keyed.parent
        comp = lit.parent if lit is not None else None
        if comp is None:
            return ""
        if comp.type == "composite_literal":
            typ = comp.child_by_field_name("type")
            return bare_type(_txt(typ)) if typ is not None and typ.type in ("type_identifier", "qualified_type", "generic_type") else ""
        n = comp   # an element of []T{{...}} or map[K]T{k: {...}}
        while n is not None and n.type != "composite_literal":
            n = n.parent
        typ = n.child_by_field_name("type") if n is not None else None
        if typ is None:
            return ""
        inner = typ.child_by_field_name("element") or typ.child_by_field_name("value")
        return bare_type(_txt(inner)) if inner is not None and inner.type in ("type_identifier", "qualified_type", "pointer_type") else ""

    def keyed_values(self) -> dict[str, list[tuple[Node, str]]]:
        """Field name -> (value expression, struct type) of `name: value` elements in struct literals of this file."""
        if self._keyed is None:
            self._keyed = defaultdict(list)
            if b"`" in self.src or b'"' in self.src:
                for n in KEYED.captures(self.root).get("k", []):
                    key, value = n.child_by_field_name("key"), n.child_by_field_name("value")
                    if key is None or value is None or not key.named_children or not value.named_children:
                        continue
                    k = key.named_children[0]
                    if k.type == "identifier":
                        self._keyed[_txt(k)].append((value.named_children[0], self._literal_type(n)))
        return self._keyed

    def call_engine(self, call: Node, rule_engine: str, file_engine: str, file_basis: str, file_unsure: str,
                    sql: str | None) -> tuple[str, dict | None]:
        """(engine hint, evidence) of one database call: the sink rule's engine, else the handle's (engine_go), else
        the file's or its package's. A statement written with `?` placeholders is never sent to PostgreSQL on the
        file's or the package's word alone: no database/sql driver for it takes `?` (unless the package uses a
        library that rewrites them)."""
        from .engine_go import qmark_binds
        if rule_engine:
            return rule_engine, None
        try:
            eng, how = self.ctx.handles.site(self, call)
        except Exception:       # a handle that can not be followed says nothing
            eng, how = "", ""
        if eng:
            return eng, {"basis": "handle", "detail": how}
        qmark = qmark_binds(sql) and not self.ctx.handles.rebinds(self)
        evidence: dict = {"binds": "qmark"} if qmark else {}
        if file_engine == "postgres" and qmark:
            return "", {**evidence, "unsure": f"the statement takes `?` placeholders, which no PostgreSQL driver for database/sql "
                                              f"accepts; the {'file' if file_basis == 'file' else 'package'} also opens postgres"}
        if file_engine:
            if file_basis in ("package", "package_name"):
                evidence["basis"] = "package"
            return file_engine, evidence or None
        if qmark:
            # a package that opens PostgreSQL and one other engine: `?` placeholders leave the other one
            left = (self.engines or self.ctx.handles.package_engines(self.dir)) - {"postgres"}
            if len(left) == 1 and "postgres" in (self.engines or self.ctx.handles.package_engines(self.dir)):
                eng = next(iter(left))
                return eng, {**evidence, "basis": "package",
                             "detail": f"{file_unsure}; the statement's `?` placeholders rule out postgres"}
        if file_unsure:
            evidence["unsure"] = file_unsure
            evidence["engines"] = sorted(self.engines or self.ctx.handles.package_engines(self.dir))
            if self.engines == {"postgres", "sqlite"} and self.ctx.handles.shared_store_call(self, call):
                evidence["shared_store"] = True
        return "", evidence or None

    def _db_package(self, name: str) -> bool:
        """Does this package talk to a database: a driver import, or its own wrapper around one."""
        return self.has_db or self.dir in self.ctx.pkg_db or name in self.ctx.wrappers

    def _plausible_unresolved(self, name: str, recv: Node | None, arg: Node, sure: bool) -> bool:
        """Keep an unresolved call only when it plausibly is a database call."""
        if arg.type in STRONG_SKIP_ARG or arg.type in STRING_TYPES:
            return False
        text = _txt(arg)
        if is_ctx(arg):
            return False
        db = self._db_package(name) if sure else (self.has_db or self.dir in self.ctx.pkg_db)
        named = bool(SQLISH_NAME.search(text[:80]))
        if not sure:
            return named and db and recv is not None
        return db and (named or arg.type in ("identifier", "call_expression", "selector_expression", "binary_expression"))

    def _prepared(self, recv: Node | None, call: Node, prepared: dict[int, list[RawSite]]) -> list[RawSite]:
        """Follow local statement handles back to the exact Prepare call. No guesses by variable name."""
        for _ in range(MAX_DEPTH):
            if recv is None or recv.type != "identifier":
                break
            local = self._local(_txt(recv), call)
            if not local:
                break
            top, decl, later = local
            source = later[-1] if later else decl
            if source.index > 0 or self._conditional(source.node, call, top):
                break
            recv = _strip_parens(source.value)
            if recv is not None and recv.type == "call_expression":
                return prepared.get(recv.id, [])
            call = source.node
        return []

    def sites(self) -> list[RawSite]:
        out: list[RawSite] = []
        prepared: dict[int, list[RawSite]] = defaultdict(list)
        ctx = self.ctx
        test = self.test
        file_engine, file_basis, file_unsure = self.engine_source()

        def emit(call: Node, arg: Node, sink_text: str, engine: str, res: Res | None, resolution: str) -> None:
            hint, evidence = self.call_engine(call, engine, file_engine, file_basis, file_unsure, res.text if res is not None else None)
            out.append(RawSite(
                file=self.rel, line=call.start_point[0] + 1, end_line=call.end_point[0] + 1, language="go",
                kind="call", sink=trim(sink_text, 80), symbol=self.symbol(call),
                sql=res.text if res is not None else None, resolution=resolution,
                expr=trim(_txt(arg)), in_loop=self.in_loop(call), engine_hint=hint,
                is_test=test, known_sink=True, engine_evidence=evidence,
            ))
            if name in PREPARE:
                prepared[call.id].append(out[-1])

        for call in self.calls:
            fn = call.child_by_field_name("function")
            name, recv, dotted = callee_name(fn)
            if not name:
                continue
            if prepared and name in STMT_METHODS:
                handles = self._prepared(recv, call, prepared)
                if handles:
                    # The arguments here are bind values or destinations, never SQL. Preserve the
                    # execution locations for the independent probe and the loop evidence.
                    for handle in handles:
                        handle.built = handle.built or {}
                        handle.built.setdefault("execution_lines", []).append(call.start_point[0] + 1)
                        handle.in_loop |= self.in_loop(call)
                    for arg in call_args(call):
                        if arg.type in STRING_TYPES:
                            self._consume(arg)
                    continue
            args = call_args(call)
            closure = None
            if recv is None and self.closures:
                top = self._top_func(call)
                closure = self.closures.get((top.id, name)) if top is not None else None
            if closure is not None:
                cand = ([(closure, True)], "", True)
            elif name not in ctx.sink_args and name not in ctx.wrappers:
                continue
            else:
                cand = self._candidates(args, name, recv)
            if cand is None:
                continue
            indexes, engine, engine_sure = cand
            if not engine_sure and file_engine:
                engine = ""      # what this file's own imports and package say beats a same-named method elsewhere
            sink_text = _txt(fn).split("[")[0] if fn is not None else name
            fallback: tuple[Node, str] | None = None
            done = False
            for i, sure in indexes:
                strict = not sure
                if i >= len(args):
                    continue
                arg = args[i]
                if arg.type in STRONG_SKIP_ARG or is_ctx(arg) or (i == 0 and self._ctx_first(args)):
                    continue
                items = self._range_items(arg, call)
                if items is not None:
                    hits = [r for r in items if sinkish_sql(r.text, engine, strict)]
                    for r in hits:
                        emit(call, arg, sink_text, engine, r, "template" if r.dynamic else "constant")
                    if hits:
                        done = True
                        break
                    continue
                res = self.resolve(arg, call, 0)
                root = self._param_root(arg, call)
                if res is not None and sinkish_sql(res.text, engine, strict):
                    variants = [a for a in (res.alts or ()) if sinkish_sql(a, engine, strict)]
                    if len(variants) > 1:      # one complete statement per mutually exclusive branch
                        for text in variants:
                            emit(call, arg, sink_text, engine, Res(text, True, res.via_name, res.from_file), "template")
                    else:
                        emit(call, arg, sink_text, engine, res, res.resolution)
                    self._consume(arg)
                    done = True
                    break
                if res is not None and not (root is not None and res.dynamic):
                    continue   # resolved, and it is not SQL
                fields = self._field_values(arg) if res is None else None
                if fields:
                    field_hits = [(r, eng) for r, eng in fields if sinkish_sql(r.text, engine, True)]
                    for r, eng in field_hits:
                        emit(call, arg, sink_text, engine or eng, r, "template" if r.dynamic else "constant")
                    if field_hits:
                        done = True
                        break
                if fallback is None:
                    local_fn = self._closure_root(arg, call) if root is None and sure else None
                    if local_fn is not None:
                        self.closures[(local_fn[0], local_fn[1])] = local_fn[2]
                        fallback = (arg, "parameter")
                    elif root is not None and (SQLISH_NAME.search(root[1]) or (sure and self._db_package(name))):
                        fallback = (arg, "parameter")
                    elif res is None and self._plausible_unresolved(name, recv, arg, sure):
                        fallback = (arg, "unresolved")
            if not done and fallback is not None:
                emit(call, fallback[0], sink_text, engine, None, fallback[1])
        return out

    def loose_strings(self) -> list[RawSite]:
        """SQL strings not attached to a known sink: wrapper calls, fragments, constants."""
        out: list[RawSite] = []
        test = is_test_path(self.rel)
        file_engine = self.file_engine()
        found: list[tuple[Node, Node, Res]] = []
        for s in self.strings:
            if s.id in self.consumed or s.end_byte - s.start_byte < 14:
                continue
            parent = s.parent
            if parent is None or parent.type in ("import_spec", "field_declaration"):
                continue
            top = s
            while top.parent is not None and top.parent.type in ("binary_expression", "parenthesized_expression"):
                top = top.parent
            if top.id != s.id:
                first = next((n for n in _walk(top) if n.type in STRING_TYPES), None)
                if first is None or first.id != s.id:
                    continue
            res = self.resolve(top, top, 0)
            if res is None or not looks_like_sql(res.text):
                continue
            found.append((s, top, res))
        for s, top, res in found:
            if s.id in self.consumed:
                continue   # a larger SQL string was built from this one
            # fmt.Sprintf(`SELECT ... %s`, table) and friends: report the built string
            while top.parent is not None and top.parent.type == "argument_list" and top.parent.parent is not None:
                outer = top.parent.parent
                _, _, dotted = callee_name(outer.child_by_field_name("function"))
                if dotted not in PASS_CALLS or call_args(outer)[0].id != top.id:
                    break
                r2 = self.resolve(outer, outer, 0)
                if r2 is None or not looks_like_sql(r2.text):
                    break
                top, res = outer, r2
                while top.parent is not None and top.parent.type in ("binary_expression", "parenthesized_expression"):
                    top = top.parent
                    res = self.resolve(top, top, 0) or res
            call = None
            if top.parent is not None and top.parent.type == "argument_list" and top.parent.parent is not None \
                    and top.parent.parent.type == "call_expression":
                call = top.parent.parent
            sink_text = ""
            if call is not None:
                fn = call.child_by_field_name("function")
                sink_text = _txt(fn).split("[")[0] if fn is not None else ""
                if NOT_A_SINK.search(sink_text):
                    continue   # a test on the text, a log line or an error message, not a query
            self._consume(top)
            variants = [a for a in (res.alts or ()) if looks_like_sql(a)]
            for text in (variants if len(variants) > 1 else [res.text]):      # one statement per exclusive branch
                out.append(RawSite(
                    file=self.rel, line=top.start_point[0] + 1, end_line=top.end_point[0] + 1, language="go",
                    kind="call" if call is not None else "sql_string", sink=trim(sink_text, 80), symbol=self.symbol(top),
                    sql=text, resolution="template" if len(variants) > 1 else res.resolution, expr=trim(_txt(top)),
                    in_loop=self.in_loop(top), engine_hint=file_engine, is_test=test, known_sink=False,
                ))
        return out


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    """Index every file, find wrapper functions, then find call sites and loose SQL strings."""
    ctx = Ctx(root, rules)
    for rel in files:
        text = read_text(root / rel)
        if text is None:
            continue
        try:
            ctx.files[rel] = gf = GoFile(rel, text.encode("utf-8"), ctx)
            ctx.dir_files[gf.dir].append(gf)
        except Exception:   # one odd file must not stop the inventory
            continue

    def guarded(fn, default):
        try:
            return fn()
        except Exception:   # one odd file must not stop the inventory
            return default

    # package-level string constants, for names used from a package we cannot map to a directory
    for f in ctx.files.values():
        for name in list(f.decls):
            r = guarded(lambda: f.decl_value(name), None)
            if r is not None and not r.dynamic and not r.from_file and r.text and len(r.text) < MAX_CONST_CHARS:
                ctx.global_consts[name].add(r.text)
        f.reset()
    ctx.used_globals.clear()

    # wrappers, to a fixed point: a function that passes its parameter to a wrapper is a wrapper too
    names: set[str] | None = None
    for _ in range(6):
        fresh: set[str] = set()
        for f in ctx.files.values():
            for w in guarded(lambda: f.wrappers(names), []):
                known = ctx.wrappers[w.name]
                # the receiver is part of a method's identity: two repository types of one package can each have
                # their own `query` wrapper, and a call is matched to the one of its receiver's type
                if not any(k.dir == w.dir and k.index == w.index and k.method == w.method and k.recv == w.recv for k in known):
                    known.append(w)
                    fresh.add(w.name)
        if not fresh:
            break
        names = fresh
    for f in ctx.files.values():
        f.reset()
    ctx.used_globals.clear()

    out: list[RawSite] = []
    for f in ctx.files.values():
        out.extend(guarded(f.sites, []))
    for f in ctx.files.values():
        out.extend(guarded(f.loose_strings, []))
    from . import orm_go_run       # ORMs and query builders: statements with no SQL string (orm_go.py)
    out = guarded(lambda: orm_go_run.extract(ctx, out), out)
    from . import named_go         # queries loaded from .sql files by name (named_go.py)
    out = guarded(lambda: named_go.extract(ctx, out), out)
    # a constant used from another package is reported at its use sites, not again at its definition
    return [s for s in out if not (s.kind == "sql_string" and s.sql in ctx.used_globals)]


def replaced_sites() -> list:
    """(raw site, the builder's site that replaced it) of the last `extract`: the raw site stays in the list
    so that discover can give its id to the replacement (`previous_ids`) without renumbering its neighbours."""
    from . import orm_go_run
    return list(orm_go_run.LAST.get("replaced") or ())


def summary_extras() -> dict:
    """Counts the ORM pass reports beside its sites (`summary.orm_calls`, `summary.orm`)."""
    from . import orm_go_run
    return orm_go_run.summary_extras()
