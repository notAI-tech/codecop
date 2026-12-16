"""Rust call-site extractor.

Finds calls whose argument is SQL and resolves that argument statically:
string and raw-string literals, `concat!`, `format!` (positional, indexed,
named and inline-captured arguments), `include_str!`, local `let` bindings
with later `push_str` / `+=` / `write!`, `const` and `static` items in this
file and in other files, `.replace("{k}", v)` chains, and calls to functions
that return a string (arguments are bound to the callee's parameters).

A function that passes one of its own parameters to a sink is a wrapper: its
call site is recorded with resolution "parameter" and the function becomes a
sink for its callers.

Sink names in the rules: a bare name ("query") is a method call
(`client.query(sql)`); a name with `::` ("sqlx::query_as") is a path call
matched on its trailing segments with any turbofish removed, after the first
segment is expanded through the file's `use` lines.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path

import tree_sitter_rust
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from .base import LangRules, RawSite, is_test_path, looks_like_sql, part_text, read_text, trim
from .base import walk_tree

LANG = Language(tree_sitter_rust.language())
MAX_DEPTH = 48
CONST_NAME = re.compile(r"^_{0,2}[A-Z][A-Z0-9_]*$")
FUNC_STOP = ("function_item",)
LOOP_TYPES = ("for_expression", "while_expression", "loop_expression")
ITER_METHODS = {"map", "for_each", "filter_map", "flat_map", "try_for_each", "fold", "filter", "then", "and_then"}
ITER_RECEIVER = re.compile(r"\b(iter|iter_mut|into_iter|chunks|windows|drain|stream|buffer_unordered|buffered|enumerate|zip|keys|values|lines)\b")
# Methods that return the same text (or a view of it).
PASS_METHODS = {
    "as_str", "to_string", "to_owned", "into", "clone", "as_ref", "borrow", "as_deref", "into_owned", "to_str",
    "into_boxed_str", "trim", "trim_start", "trim_end", "trim_matches", "trim_end_matches", "trim_start_matches",
    "unwrap", "expect", "unwrap_or_default", "into_string", "deref", "as_mut_str", "cloned", "copied", "leak",
}


class _PassMethods(set):
    """PASS_METHODS, plus the text conversions crates add (`sql.into_sql_str()`, `q.as_sql()`, `s.to_sql_string()`)."""

    def __contains__(self, name: object) -> bool:
        return set.__contains__(self, name) or (isinstance(name, str) and bool(PASS_CONVERSION.match(name)))


PASS_CONVERSION = re.compile(r"^(?:into|as|to)_\w*(?:str|string|sql)$")
PASS_METHODS = _PassMethods(PASS_METHODS)
PASS_PATHS = {
    "String::from", "str::to_string", "str::to_owned", "ToString::to_string", "ToOwned::to_owned", "Into::into",
    "From::from", "Cow::Borrowed", "Cow::Owned", "Cow::from", "Arc::from", "Box::from", "Rc::from", "Arc::new",
    "Box::new", "Some", "Ok", "std::convert::identity", "format_args", "String::from_str", "Into::<String>::into",
}
LAZY_PATHS = {"LazyLock::new", "Lazy::new", "LazyCell::new", "OnceLock::from", "OnceCell::from"}
FORMAT_MACROS = {"format", "formatdoc", "format_args", "indoc", "concat", "include_str", "concatcp", "formatcp",
                 "const_format::concatcp", "const_format::formatcp", "std::format", "std::concat", "std::include_str",
                 "indoc::indoc", "indoc::formatdoc", "write", "writeln"}
# A macro whose arguments contain something like a database call. Its `!` is blanked and the
# file parsed again, so `tokio::try_join!(a.query(..), ..)` is parsed as calls, not left as tokens.
SINKY = re.compile(rb"\bquery\w*\s*(?:::\s*<[^()]*>\s*)?\(|\bsqlx\s*::|QueryBuilder|\b\w*(?:sql|query|execute|fetch)\w*\s*\(", re.I)
# sqlx's compile-time checked macros (`sqlx::query!("..", binds)`, `sqlx::query_as!(Type, "..", binds)`): read as the call
SQLX_MACROS = {"query", "query_as", "query_scalar", "query_unchecked", "query_as_unchecked", "query_scalar_unchecked"}
KEEP_MACROS = {"format", "formatdoc", "format_args", "indoc", "concat", "include_str", "concatcp", "formatcp", "write",
               "writeln", "matches", "json", "println", "eprintln", "print", "eprint", "info", "debug", "warn", "error",
               "trace", "panic", "unreachable", "todo", "unimplemented", "macro_rules", "assert", "assert_eq",
               "assert_ne", "debug_assert", "debug_assert_eq", "debug_assert_ne", "stringify", "env", "cfg", "line",
               "file", "column", "module_path", "compile_error", "include", "include_bytes", "lazy_static",
               "thread_local", "task_local", "select", "html", "quote"}
# Calls whose string arguments are comparisons, not SQL that reaches a database.
NOT_A_SINK = re.compile(
    r"(^|[.:\s])(contains|starts_with|ends_with|find|rfind|matches|strip_prefix|strip_suffix|eq|ne|split|split_once|"
    r"assert|assert_eq|assert_ne|debug_assert|debug_assert_eq|eq_ignore_ascii_case|trim_start_matches|expect|"
    r"trim_end_matches|rsplit|position|any|all|count|is_match|insert|get|remove|contains_key|unwrap_or|"
    r"context|with_context|println|eprintln|panic|unreachable|info|debug|warn|error|trace|ensure|bail|anyhow)\s*$"
)
SQLX_DEP = re.compile(r'(?m)^sqlx\s*=\s*\{[^}]*\}|^\[(?:workspace\.)?dependencies\.sqlx\][^\[]*')
PARAMS_ARG = re.compile(r"(?:\w+\s*::\s*)*(?:params|named_params)\s*!")
STR_TYPE = re.compile(r"\b(str|String|Cow|Into|AsRef|Display|ToString|Arguments)\b")
RECEIVER = re.compile(r"(^|_)(client|clickhouse|ch|conn|connection|db|pool|tx|txn|transaction|session|pg|postgres|database|executor)$", re.I)
BUILDER_APPEND = re.compile(r"^(push|append|add|write|and_where|or_where|where_|and|or)")
SQLISH_NAME = re.compile(r"(sql|query|stmt|statement|ddl|template)", re.I)
DISTINCT_METHOD = re.compile(r"(sql|query|stmt|statement|ddl|exec|fetch|select|scalar|command)", re.I)
HTTP_CHAIN = re.compile(r"\.(get|post|put|patch|delete|head|request|uri|url|builder|form|json|header|bearer_auth)\s*\(")
STRING_ESC = re.compile(r"\\(?:\r?\n\s*|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]{1,8}\}|[\s\S])")
SIMPLE_ESC = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", '"': '"', "'": "'"}
FMT_FIELD = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
TOKEN_PATH = re.compile(
    r"^[&*\s]*((?:[A-Za-z_]\w*\s*::\s*)*[A-Za-z_]\w*)"
    r"((?:\s*\.\s*(?:as_str|to_string|to_owned|clone|into|as_ref|trim|to_str)\s*\(\s*\))*)$"
)
NUMBER = re.compile(r"^-?[0-9][0-9_]*(?:\.[0-9_]+)?")
# For the argument of a sink: any statement verb, any case. Wider than base.looks_like_sql,
# which also has to reject prose in strings that are not attached to a database call.
SINK_SQL = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*[\s\S]*?\*/\s*)*\(*\s*(?:SELECT|WITH|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|SET|SHOW|"
    r"EXPLAIN|DESCRIBE|DESC|OPTIMIZE|SYSTEM|GRANT|REVOKE|BEGIN|COMMIT|ROLLBACK|LOCK|ANALYZE|VACUUM|MERGE|REPLACE|"
    r"EXISTS|ATTACH|DETACH|RENAME|KILL|USE|CALL|DO|COPY|LISTEN|NOTIFY|UNLISTEN|REFRESH|REINDEX|SAVEPOINT|RELEASE|"
    r"PRAGMA|DECLARE|FETCH|CHECK|EXCHANGE|UNDROP|WATCH|VALUES|START|END|ABORT|RESET|DISCARD|CLUSTER|COMMENT|"
    r"PREPARE|EXECUTE|DEALLOCATE)\b", re.I)
SQL_WORDS = re.compile(r"\b(?:SELECT|FROM|WHERE|INSERT\s+INTO|UPDATE|DELETE|JOIN|GROUP\s+BY|ORDER\s+BY|LIMIT|SETTINGS|VALUES)\b")
# sqlx's database type named at one call (turbofish, the pool or connection handed to it) or in a whole file
SQLX_DB_CALL = (("sqlite", re.compile(r"<\s*(?:_\s*,\s*)?Sqlite\b|\bsqlite\w*(?:\.|\(\))|\bSqlite(?:Pool|Connection)\b")),
                ("postgres", re.compile(r"<\s*(?:_\s*,\s*)?Postgres\b|\bpg_?pool\b|\bPg(?:Pool|Connection)\b|\bpostgres\w*(?:\.|\(\))")),
                ("mysql", re.compile(r"<\s*(?:_\s*,\s*)?MySql\b|\bMySql(?:Pool|Connection)\b|\bmysql\w*(?:\.|\(\))")))
SQLX_DB_FILE = (("sqlite", re.compile(r"\bsqlx::sqlite\b|\bSqlite(?:Pool|Connection|Row|ConnectOptions|QueryResult|Arguments)?\b")),
                ("postgres", re.compile(r"\bsqlx::postgres\b|\bPg(?:Pool|Connection|Row|ConnectOptions|QueryResult|Arguments|Database)\b|\bPostgres\b")),
                ("mysql", re.compile(r"\bsqlx::mysql\b|\bMySql(?:Pool|Connection|Row|ConnectOptions|QueryResult|Arguments)?\b")))
TEXT_PARAM = re.compile(
    r"^(&('\w+)?(mut)?(str|String)|String|(std::borrow::)?Cow<('\w+,)?str>|impl(Into<String>|AsRef<str>|Into<Cow<('\w+,)?str>>|\w*Sql\w*Str\w*|Into<\w*Sql\w*>)"
    r"|Arc<str>|Box<str>|&Arc<str>|[A-Z]\w?)$"
)
TEST_FILE = re.compile(r"(^|/)(tests?|[^/]*_tests?|tests?_[^/]*|testing|test_support|test_helpers|bench[^/]*)\.rs$|(^|/)benches/")
TEST_ATTR = re.compile(r"#\[\s*(?:cfg\s*\(\s*(?:test\b|all\s*\(\s*test\b)|(?:\w+::)*test\b|rstest\b|test_case\b)")

INDEX_QUERY = Query(LANG, """
(const_item) @const
(static_item) @const
(function_item) @fn
(function_signature_item) @sig
(use_declaration) @use
(mod_item) @mod
(macro_definition) @macro
(inner_attribute_item) @inner
""")
STRING_QUERY = Query(LANG, "(string_literal) @s (raw_string_literal) @s")
MACRO_QUERY = Query(LANG, "(macro_invocation) @m")


STRING_MACRO_DEF = re.compile(rb"macro_rules!\s+(\w+)\s*\{\s*\([^)]*\)\s*=>\s*\{\s*(\w+)\s*!")


def string_macros(sources: list[bytes]) -> set[str]:
    """Names of `macro_rules!` macros that expand to `concat!` / `format!` (directly or through each other)."""
    inner: dict[str, str] = {}
    for src in sources:
        if b"macro_rules!" in src:
            for m in STRING_MACRO_DEF.finditer(src):
                inner[m.group(1).decode()] = m.group(2).decode()
    out = {"concat", "format", "concatcp", "formatcp", "indoc", "formatdoc", "include_str"}
    changed = True
    while changed:
        changed = False
        for name, first in inner.items():
            if first in out and name not in out:
                out.add(name)
                changed = True
    return out


def parse_rust(src: bytes, keep: set[str] | frozenset = frozenset()):
    """Parse, turning macros that hold database calls into plain calls (same byte offsets)."""
    parser = Parser(LANG)
    tree = parser.parse(src)
    if not SINKY.search(src) or b"!" not in src:
        return tree
    for _ in range(4):
        offsets = []
        for m in QueryCursor(MACRO_QUERY).captures(tree.root_node).get("m", []):
            mac = m.child_by_field_name("macro")
            name = mac.text.split(b"::")[-1].strip().decode("utf-8", "replace") if mac is not None else ""
            if not name or name in KEEP_MACROS or name in keep:
                continue
            kids = m.children
            tt = kids[-1] if kids else None
            if tt is None or tt.type != "token_tree" or not tt.children or tt.children[0].type != "(":
                continue
            if not SINKY.search(tt.text) and not (name in SQLX_MACROS and b"sqlx" in mac.text):
                continue
            bang = next((c for c in kids if c.type == "!"), None)
            if bang is not None:
                offsets.append(bang.start_byte)
        if not offsets:
            break
        buf = bytearray(src)
        for o in offsets:
            buf[o] = 0x20
        src = bytes(buf)
        tree = parser.parse(src)
    return tree


class Res:
    """A resolved string: text with «expr» placeholders, and how it was reached."""

    __slots__ = ("text", "dynamic", "via_name", "from_file", "param", "binder", "alts")

    def __init__(self, text: str, dynamic: bool = False, via_name: bool = False, from_file: bool = False,
                 param: str = "", binder: Node | None = None):
        self.alts: tuple = ()    # the whole statement of each if / else arm, when `text` names them as «or: ...»
        self.text = text
        self.dynamic = dynamic
        self.via_name = via_name
        self.from_file = from_file
        self.param = param       # set when the value is exactly a parameter of the enclosing function
        self.binder = binder     # the closure parameter list, when the parameter is a closure's

    @property
    def resolution(self) -> str:
        if self.param:
            return "parameter"
        if self.dynamic:
            return "template"
        if self.from_file:
            return "file"
        return "constant" if self.via_name else "literal"

    def named(self) -> "Res":
        out = Res(self.text, self.dynamic, True, self.from_file, self.param, self.binder)
        out.alts = self.alts
        return out


def _join(parts: list[Res]) -> Res:
    if len(parts) == 1:
        return parts[0]
    return Res("".join(p.text for p in parts), any(p.dynamic for p in parts), any(p.via_name for p in parts),
               any(p.from_file for p in parts))


def _txt(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _ph_text(text: str) -> Res:
    return Res("«" + part_text(text).replace("»", ">") + "»", dynamic=True)


def _ph(node: Node) -> Res:
    return _ph_text(_txt(node))


def _walk(node: Node, stop: tuple[str, ...] = ()):
    """Depth-first over descendants, not descending into node types in `stop`."""
    return walk_tree(node, stop)


def _unescape(m: re.Match) -> str:
    s = m.group(0)
    c = s[1]
    if c in SIMPLE_ESC:
        return SIMPLE_ESC[c]
    if c in "\r\n":
        return ""                       # line continuation: the newline and the indent after it are dropped
    try:
        if c == "x":
            return chr(int(s[2:], 16))
        if c == "u":
            return chr(int(s[3:-1].replace("_", ""), 16))
    except ValueError:
        pass
    return s


def decode_literal(text: str) -> str | None:
    """The value of a Rust string, raw string, byte string or char literal."""
    m = re.match(r'^b?r(#*)"', text)
    if m:
        end = len(text) - 1 - len(m.group(1))
        return text[m.end():end] if end >= m.end() else None
    if text.startswith("b"):
        text = text[1:]
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return STRING_ESC.sub(_unescape, text[1:-1])
    return None


def _split_top(text: str, sep: str = ",") -> list[str]:
    """Split on `sep` outside brackets."""
    out, depth, cur = [], 0, []
    for ch in text:
        if ch in "({[<":
            depth += 1
        elif ch in ")}]>":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def expand_use(text: str) -> dict[str, list[str]]:
    """`use a::{b, c::d as e};` -> {"b": [a, b], "e": [a, c, d]}."""
    text = re.sub(r"//[^\n]*", "", text)
    m = re.search(r"\buse\s+([\s\S]*?);?\s*$", text)
    out: dict[str, list[str]] = {}
    if not m:
        return out

    def go(prefix: list[str], body: str) -> None:
        body = body.strip()
        if not body:
            return
        brace = body.find("{")
        if brace >= 0 and body.endswith("}"):
            head = [s.strip() for s in body[:brace].split("::") if s.strip()]
            for part in _split_top(body[brace + 1:-1]):
                go(prefix + head, part)
            return
        alias = None
        if " as " in body:
            body, alias = (s.strip() for s in body.rsplit(" as ", 1))
        segs = [s.strip() for s in body.split("::") if s.strip()]
        if segs and segs[-1] == "*":
            out.setdefault("*", []).append(prefix + segs[:-1])       # glob imports, under the key "*"
            return
        if not segs:
            return
        full = prefix + segs
        if segs[-1] == "self":
            full = full[:-1]
        if full:
            out[alias or full[-1]] = full
    go([], m.group(1))
    return out


def _mod_path(rel: str) -> tuple[list[str], int]:
    """Module path of a file, and how many leading segments are the crate root.

    crates/my-crate/src/a/b.rs -> ([crates, my_crate, a, b], 2)"""
    parts = rel[:-3].replace("-", "_").split("/") if rel.endswith(".rs") else rel.split("/")
    root = parts.index("src") if "src" in parts else 0
    return [p for p in parts if p not in ("src", "mod", "lib", "main")], root


def _type_name(node: Node | None) -> str:
    """`Bar<T>` -> Bar, `a::Bar` -> Bar, `&mut Bar` -> Bar."""
    if node is None:
        return ""
    m = re.findall(r"[A-Za-z_]\w*", re.sub(r"<[\s\S]*$", "", _txt(node)))
    m = [x for x in m if x not in ("mut", "dyn", "impl")]
    return m[-1] if m else ""


class Callee:
    __slots__ = ("name", "is_method", "segs", "receiver", "text")

    def __init__(self, name: str, is_method: bool, segs: list[str], receiver: Node | None, text: str):
        self.name = name
        self.is_method = is_method
        self.segs = segs
        self.receiver = receiver
        self.text = text


def callee_of(call: Node) -> Callee | None:
    fn = call.child_by_field_name("function")
    if fn is None:
        return None
    text = _txt(fn)
    if fn.type == "generic_function":
        fn = fn.child_by_field_name("function")
        if fn is None:
            return None
    if fn.type == "field_expression":
        field = fn.child_by_field_name("field")
        if field is None or field.type != "field_identifier":
            return None
        return Callee(_txt(field), True, [_txt(field)], fn.child_by_field_name("value"), text)
    if fn.type in ("identifier", "scoped_identifier"):
        raw = re.sub(r"\s+", "", _txt(fn))
        prev = None
        while prev != raw:                      # drop turbofish and generic arguments, innermost first
            prev = raw
            raw = re.sub(r"(::)?<[^<>]*>", "", raw)
        segs = [s for s in raw.split("::") if s]
        if not segs or not all(re.match(r"^\w+$", s) for s in segs):
            return None
        return Callee(segs[-1], False, segs, None, text)
    return None


class Wrapper:
    __slots__ = ("name", "is_method", "index", "engine", "impl_type", "rel", "mod")

    def __init__(self, name: str, is_method: bool, index: int, engine: str, impl_type: str, rel: str):
        self.name, self.is_method, self.index = name, is_method, index
        self.engine, self.impl_type, self.rel = engine, impl_type, rel
        self.mod = _mod_path(rel)[0]


class Ctx:
    """State shared by every file of one run."""

    def __init__(self, root: Path, rules: LangRules):
        self.root = root
        self.rules = rules
        self.files: dict[str, "RsFile"] = {}
        self.consts: dict[str, list[tuple["RsFile", Node]]] = defaultdict(list)
        self.fns: dict[str, list[tuple["RsFile", Node]]] = defaultdict(list)
        self.macros: dict[str, list[tuple["RsFile", Node]]] = defaultdict(list)
        self.string_macros: set[str] = set()
        self.macro_binds: list[dict] = []
        self.wrappers: dict[str, list[Wrapper]] = defaultdict(list)
        self.field_sinks: set[tuple[str, str, str]] = set()      # (file, impl type, field) passed to a sink
        self.field_ctors: set[tuple[str, str]] = set()           # (type, constructor) that fills such a field
        self.builder_seen: set[tuple[str, int, str]] = set()      # (file, function, variable) a builder statement was read for
        self.inner_builders: set[str] = set()       # builder functions that are pieces of another one (_inner_builders)
        self.test_prefixes: set[str] = set()
        self.memo: dict[tuple[int, int], Res | None] = {}
        self.resolving: set[tuple[int, int]] = set()
        self.touched: list[tuple[str, int]] | None = None
        self.consumed: set[tuple[str, int]] = set()
        self.include_cache: dict[str, str | None] = {}
        self.budget = 0
        self.left_out = 0       # optional pieces a builder statement was read without (_apply_muts read=True)
        self._queries: dict[frozenset, tuple[re.Pattern, Query]] = {}
        self._sqlx_manifest: dict[str, str | None] = {}
        self.method_sinks: dict[str, str] = {}
        self.path_sinks: list[tuple[list[str], str]] = []
        for s in rules.sinks:
            for name in s.names:
                if "::" in name:
                    self.path_sinks.append((name.split("::"), s.engine))
                else:
                    self.method_sinks.setdefault(name, s.engine)
        self.sink_args = {name: s.args for s in rules.sinks for name in s.names}

    def sqlx_manifest_engine(self, rel: str) -> str:
        """The one database sqlx is built for (`features = ["sqlite", ..]`) in the nearest Cargo.toml that says, else ""."""
        d = Path(rel).parent
        while True:
            key = d.as_posix()
            if key not in self._sqlx_manifest:
                text = read_text(self.root / d / "Cargo.toml") or ""
                m = SQLX_DEP.search(text)
                found = {e for e in ("sqlite", "postgres", "mysql") if m and re.search(rf'"{e}"', m.group(0))}
                self._sqlx_manifest[key] = (found.pop() if len(found) == 1 else "") if m and found else None
            hit = self._sqlx_manifest[key]
            if hit is not None or d == d.parent:
                return hit or ""
            d = d.parent

    def call_query(self, names: set[str]) -> tuple[re.Pattern, Query]:
        """A byte pre-filter and a tree query for calls whose callee ends in one of `names`."""
        key = frozenset(names)
        hit = self._queries.get(key)
        if hit is None:
            ordered = sorted(names)
            pre = re.compile(rb"\b(?:" + b"|".join(re.escape(n.encode()) for n in ordered) + rb")\b")
            alts = " ".join('"' + n + '"' for n in ordered)
            query = Query(LANG, f"""
                (call_expression function: (field_expression field: (field_identifier) @n (#any-of? @n {alts}))) @c
                (call_expression function: (generic_function function: (field_expression field: (field_identifier) @n (#any-of? @n {alts})))) @c
                (call_expression function: (identifier) @n (#any-of? @n {alts})) @c
                (call_expression function: (scoped_identifier name: (identifier) @n (#any-of? @n {alts}))) @c
                (call_expression function: (generic_function function: (identifier) @n (#any-of? @n {alts}))) @c
                (call_expression function: (generic_function function: (scoped_identifier name: (identifier) @n (#any-of? @n {alts})))) @c
            """)
            hit = self._queries[key] = (pre, query)
        return hit

    @property
    def builder_types(self) -> set[str]:
        """Types that build one statement from pieces: a struct whose text field reaches a database call (`Sql` with
        `client.query(&self.text)`), and sqlx's QueryBuilder. Read by shape, not by name."""
        return {t for t, _ in self.field_ctors} | {"QueryBuilder"}

    def is_test_file(self, rel: str) -> bool:
        if is_test_path(rel) or TEST_FILE.search(rel):
            return True
        return any(rel == p + ".rs" or rel.startswith(p + "/") for p in self.test_prefixes)


class RsFile:
    def __init__(self, rel: str, src: bytes, ctx: Ctx):
        self.rel = rel
        self.ctx = ctx
        self.src = src
        self.tree = parse_rust(src, ctx.string_macros)
        self.root = self.tree.root_node
        self.mod_path, self.crate_len = _mod_path(rel)
        # `super` is relative to the module this file is: a/b.rs and a/b/mod.rs are both module a::b
        self.is_dir_mod = os.path.basename(rel) in ("mod.rs", "lib.rs", "main.rs")
        self.consts: dict[str, list[Node]] = defaultdict(list)
        self.fns: dict[str, list[Node]] = defaultdict(list)
        self.macros: dict[str, Node] = {}
        self.uses: dict[str, list[str]] = {}
        self.globs: list[list[str]] = []
        self._tuple_idx: dict[tuple[int, str], int] = {}
        self.crates: set[str] = set()
        self._sqlx_file: str | None = None
        self.cfg_test = False
        self._scope_cache: dict[int, tuple[dict, dict]] = {}
        self._test_cache: dict[int, bool] = {}
        self._index()

    # ---- indexing -------------------------------------------------------
    def _index(self) -> None:
        caps = QueryCursor(INDEX_QUERY).captures(self.root)
        for n in caps.get("const", []):
            name = n.child_by_field_name("name")
            if name is not None and n.child_by_field_name("value") is not None:
                self.consts[_txt(name)].append(n)
        for n in caps.get("fn", []):
            name = n.child_by_field_name("name")
            if name is not None:
                self.fns[_txt(name)].append(n)
        for n in caps.get("macro", []):
            name = n.child_by_field_name("name")
            if name is not None:
                self.macros.setdefault(_txt(name), n)
        for n in caps.get("use", []):
            for local, full in expand_use(_txt(n)).items():
                if local == "*":
                    self.globs.extend(g for g in full if g)
                    continue
                self.uses.setdefault(local, full)
                self.crates.add(full[0])
        for n in caps.get("inner", []):
            if n.parent is self.root and re.search(r"cfg\s*\(\s*test\b", _txt(n)):
                self.cfg_test = True
        base = os.path.dirname(self.rel)
        stem = os.path.basename(self.rel)[:-3]
        here = base if stem in ("mod", "lib", "main") else (base + "/" + stem if base else stem)
        for n in caps.get("mod", []):
            if n.child_by_field_name("body") is None and self._has_test_attr(n):
                name = n.child_by_field_name("name")
                if name is not None:
                    self.ctx.test_prefixes.add((here + "/" if here else "") + _txt(name))
        for m in re.finditer(rb"\b([a-z_][a-z0-9_]*)::", self.src):
            self.crates.add(m.group(1).decode())

    @staticmethod
    def _has_test_attr(item: Node) -> bool:
        p = item.prev_named_sibling
        while p is not None and p.type in ("attribute_item", "line_comment", "block_comment"):
            if p.type == "attribute_item" and TEST_ATTR.search(_txt(p)):
                return True
            p = p.prev_named_sibling
        return False

    def file_engine(self) -> str:
        imports = self.ctx.rules.imports
        engines = {imports[c] for c in self.crates if c in imports}
        one = next(iter(engines)) if len(engines) == 1 else ""
        return self.sqlx_engine(None, one)

    def sqlx_engine(self, node: Node | None, engine: str) -> str:
        """sqlx is generic over its database: `query::<Sqlite>(..)`, `.execute(db.sqlite.pool())`, or a file that only
        names SQLite (`SqlitePool`, `sqlx::sqlite`) or MySQL types decides instead of the sink's Postgres default."""
        if engine not in ("postgres", "") or b"sqlx" not in self.src and "sqlx" not in self.crates:
            return engine
        if node is not None:
            stmt = node
            while stmt.parent is not None and stmt.type not in ("expression_statement", "let_declaration", "block"):
                stmt = stmt.parent
            m = {e for e, rx in SQLX_DB_CALL if rx.search(_txt(stmt)[:2000])}
            if len(m) == 1:
                return m.pop()
        if self._sqlx_file is None:
            text = self.src.decode("utf-8", "replace")
            found = {e for e, rx in SQLX_DB_FILE if rx.search(text)}
            self._sqlx_file = found.pop() if len(found) == 1 else ""
        return self._sqlx_file or self.ctx.sqlx_manifest_engine(self.rel) or engine

    # ---- tree helpers ---------------------------------------------------
    @staticmethod
    def _enclosing(node: Node, types: tuple[str, ...]) -> Node | None:
        n = node.parent
        while n is not None:
            if n.type in types:
                return n
            n = n.parent
        return None

    def _impl_type(self, node: Node) -> str:
        impl = self._enclosing(node, ("impl_item", "trait_item"))
        if impl is None:
            return ""
        return _type_name(impl.child_by_field_name("type") or impl.child_by_field_name("name"))

    def symbol(self, node: Node) -> str:
        names: list[str] = []
        n = node.parent
        while n is not None:
            if n.type == "function_item":
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.append(_txt(nm))
            elif n.type in ("impl_item", "trait_item"):
                t = _type_name(n.child_by_field_name("type") or n.child_by_field_name("name"))
                if t:
                    names.append(t)
            elif n.type in ("const_item", "static_item") and not names:
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.append(_txt(nm))
            n = n.parent
        return "::".join(reversed(names))

    def in_loop(self, node: Node) -> bool:
        child, n = node, node.parent
        while n is not None and n.type != "function_item":
            if n.type in LOOP_TYPES:
                body = n.child_by_field_name("body")
                if body is not None and body.start_byte <= node.start_byte and node.end_byte <= body.end_byte:
                    return True
            elif n.type == "closure_expression":
                args = n.parent
                call = args.parent if args is not None else None
                if args is not None and args.type == "arguments" and call is not None:
                    c = callee_of(call)
                    if c is not None and c.is_method and c.name in ITER_METHODS and c.receiver is not None:
                        if c.name in ("for_each", "try_for_each", "flat_map", "filter_map", "fold") or \
                                ITER_RECEIVER.search(_txt(c.receiver)[-200:]):
                            return True
            child, n = n, n.parent
        return False

    def is_test_node(self, node: Node) -> bool:
        n = node.parent
        chain = []
        result = False
        while n is not None:
            if n.type in ("function_item", "mod_item"):
                cached = self._test_cache.get(n.id)
                if cached is not None:
                    result = cached
                    break
                chain.append(n)
                if self._has_test_attr(n):
                    result = True
                    break
            n = n.parent
        for c in chain:
            self._test_cache[c.id] = result
        return result

    # ---- scopes ---------------------------------------------------------
    def _scope(self, func: Node) -> tuple[dict[str, list[Node]], dict[str, list[tuple[Node, str, object]]]]:
        """Bindings and mutations inside one function body, by variable name.

        lets[name]  let declarations (and other binders, value unknown) in source order
        muts[name]  (node, kind, payload): push | bind | assign | write | opaque | clear
        """
        cached = self._scope_cache.get(func.id)
        if cached is not None:
            return cached
        lets: dict[str, list[Node]] = defaultdict(list)
        muts: dict[str, list[tuple[Node, str, object]]] = defaultdict(list)
        body = func.child_by_field_name("body") or func
        for n in _walk(body, stop=FUNC_STOP):
            t = n.type
            if t == "let_declaration":
                pat = n.child_by_field_name("pattern")
                if pat is None:
                    continue
                if pat.type == "identifier":
                    lets[_txt(pat)].append(n)
                elif pat.type == "tuple_pattern":
                    for idx, el in enumerate(pat.named_children):
                        if el.type == "mut_pattern" and el.named_children:
                            el = el.named_children[-1]
                        if el.type == "identifier":           # let (a, b) = (x, y): element idx of the value
                            lets[_txt(el)].append(n)
                            self._tuple_idx[(n.id, _txt(el))] = idx
                        else:
                            for i in _walk(el):
                                if i.type == "identifier":
                                    lets[_txt(i)].append(pat)
                else:
                    for i in _walk(pat):
                        if i.type == "identifier":
                            lets[_txt(i)].append(pat)        # a destructuring: bound, value unknown
            elif t in ("closure_parameters", "match_pattern", "for_expression", "let_condition"):
                pat = n if t in ("closure_parameters", "match_pattern") else n.child_by_field_name("pattern")
                if pat is not None:
                    if pat.type == "identifier":
                        lets[_txt(pat)].append(pat)
                    for i in _walk(pat):
                        if i.type == "identifier" and (i.parent is None or i.parent.type not in ("scoped_identifier", "field_expression")):
                            lets[_txt(i)].append(pat)
            elif t == "call_expression":
                c = callee_of(n)
                if c is None:
                    continue
                args = n.child_by_field_name("arguments")
                argv = args.named_children if args is not None else []
                if c.is_method:
                    root = c.receiver
                    while root is not None and root.type in ("call_expression", "field_expression", "reference_expression",
                                                              "parenthesized_expression", "try_expression", "await_expression"):
                        if root.type == "call_expression":
                            inner = callee_of(root)
                            root = inner.receiver if inner is not None and inner.is_method else None
                        elif root.type == "field_expression":
                            root = None           # a.b.push(..) mutates a field, not the variable
                        else:
                            root = root.named_children[0] if root.named_children else None
                    if root is not None and root.type == "identifier":
                        name = _txt(root)
                        m = c.name
                        if m in ("push_str", "push") and argv:
                            muts[name].append((n, "push", argv[0]))
                        elif m in ("push_bind", "push_bind_unseparated") and argv:
                            muts[name].append((n, "bind", argv[0]))
                        elif m in ("push_values", "push_tuples", "separated", "extend", "insert_str", "insert",
                                   "truncate", "replace_range", "pop", "retain", "drain", "push_fmt", "write_fmt"):
                            muts[name].append((n, "opaque", m))
                        elif m in ("clear", "reset"):
                            muts[name].append((n, "clear", None))
                        elif BUILDER_APPEND.match(m) and argv:
                            muts[name].append((n, "bpush", argv[0]))     # only read for builder objects
                for a in argv:                 # f(&mut sql, ...): the callee may append to it
                    if a.type == "reference_expression" and any(ch.type == "mutable_specifier" for ch in a.children):
                        v = a.child_by_field_name("value")
                        if v is not None and v.type == "identifier":
                            muts[_txt(v)].append((n, "opaque", c.text))
            elif t == "compound_assignment_expr":
                left, op, right = n.child_by_field_name("left"), n.child_by_field_name("operator"), n.child_by_field_name("right")
                if left is not None and left.type == "identifier" and op is not None and _txt(op) == "+=" and right is not None:
                    muts[_txt(left)].append((n, "push", right))
            elif t == "assignment_expression":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                if left is not None and left.type == "identifier" and right is not None:
                    muts[_txt(left)].append((n, "assign", right))
            elif t == "macro_invocation":
                mac = n.child_by_field_name("macro")
                if mac is not None and _txt(mac) in ("write", "writeln"):
                    tt = self._token_tree(n)
                    if tt is not None:
                        first = [c for c in tt.children[1:-1] if c.type not in ("&", "mutable_specifier")]
                        if first and first[0].type == "identifier":
                            muts[_txt(first[0])].append((n, "write", _txt(mac)))
        for v in muts.values():
            v.sort(key=lambda e: (e[0].start_byte, e[0].end_byte))
        self._scope_cache[func.id] = (lets, muts)
        return lets, muts

    @staticmethod
    def _token_tree(macro: Node) -> Node | None:
        for c in macro.children:
            if c.type == "token_tree":
                return c
        return None

    @staticmethod
    def _is_ancestor(anc: Node, node: Node) -> bool:
        return anc.start_byte <= node.start_byte and node.end_byte <= anc.end_byte

    def _branch_state(self, node: Node, top: Node | None) -> tuple[bool, bool]:
        """(conditional, skipped) for a statement relative to the block `top`.

        conditional: inside an if / match / loop / closure below `top`.
        skipped: inside an `else` branch or a match arm that is not the first,
        so appending it as well would join two alternatives."""
        cond = skip = False
        child, n = node, node.parent
        while n is not None and (top is None or n.id != top.id) and n.type != "function_item":
            t = n.type
            if t == "if_expression":
                c = n.child_by_field_name("condition")
                if c is None or child.id != c.id:
                    cond = True
            elif t == "else_clause":
                cond = skip = True
            elif t == "match_arm":
                cond = True
                block = n.parent
                if block is not None and block.named_children and block.named_children[0].id != n.id:
                    skip = True
            elif t in LOOP_TYPES or t == "closure_expression":
                cond = True
            child, n = n, n.parent
        return cond, skip

    def _optional_piece(self, node: Node, top: Node | None) -> str:
        """"closure" when `node` sits in a closure below `top`; "optional" in an `if` with no `else` (or a later arm of
        an if / else or a match); "" otherwise (loops and the first arm of an if / else are kept)."""
        child, n = node, node.parent
        found = ""
        while n is not None and (top is None or n.id != top.id) and n.type != "function_item":
            t = n.type
            if t == "closure_expression":
                return "closure"
            if t == "if_expression":
                c = n.child_by_field_name("condition")
                if (c is None or child.id != c.id) and n.child_by_field_name("alternative") is None:
                    found = found or "optional"
            elif t == "else_clause":
                found = found or "optional"
            elif t == "match_arm":
                block = n.parent
                if block is not None and block.named_children and block.named_children[0].id != n.id:
                    found = found or "optional"
            child, n = n, n.parent
        return found

    def _through_mut(self, call: Node, name: str, env: dict | None, depth: int) -> Res | None:
        """What `f(&mut sql, ..)` or a local closure `list(&mut sql, ..)` appends to `sql`, read from its body with the
        other arguments bound. None when the callee is not found here."""
        if depth > MAX_DEPTH - 4 or call.type != "call_expression":
            return None
        c = callee_of(call)
        if c is None or c.is_method:
            return None
        argv = self._args(call)
        idx = -1
        for i, a in enumerate(argv):
            if a.type == "reference_expression" and any(ch.type == "mutable_specifier" for ch in a.children):
                v = a.child_by_field_name("value")
                if v is not None and v.type == "identifier" and _txt(v) == name:
                    idx = i
        if idx < 0:
            return None
        closure = self._local_closure(c.segs[0], call) if len(c.segs) == 1 else None
        if closure is not None:
            params = closure.child_by_field_name("parameters")
            if params is None:
                return None
            pnames = []
            for p in params.named_children:
                inner = p.child_by_field_name("pattern") if p.type == "parameter" else p
                pnames.append(_txt(inner).split()[-1] if inner is not None else "")
            tfile, scope_func, body_end, fid = self, self._enclosing(closure, FUNC_STOP), closure.end_byte, params.id
        else:
            target = self._find_fn(c.name, c.segs[:-1], call)
            if target is None:
                return None
            tfile, tfunc = target
            params = tfunc.child_by_field_name("parameters")
            pnames, has_self = tfile._params(tfunc)
            if params is None or has_self:
                return None
            scope_func, body_end, fid = tfunc, tfunc.end_byte, tfunc.id
        if scope_func is None or idx >= len(pnames) or not pnames[idx]:
            return None
        key = (id(tfile), fid, "mut")
        if key in self.ctx.resolving:
            return None
        self.ctx.resolving.add(key)
        try:
            bound = {pn: (self, a, env) for pn, a in zip(pnames, argv) if pn and pn != pnames[idx]}
            r = tfile._apply_muts(pnames[idx], Res(""), None, scope_func, params, body_end, {"fn": fid, "args": bound, "parent": env},
                                  depth + 1, builder=True, read=True)
        finally:
            self.ctx.resolving.discard(key)
        return r if r is not None else Res("")

    LATER_ROUND = re.compile(r"^\(?\s*(?:[a-z_]\w*\s*(?:>|!=)\s*0|0\s*(?:<|!=)\s*[a-z_]\w*|!\s*(?:first|is_first)|![a-z_]\w*\.is_empty\(\))\s*\)?$")

    def _later_rounds(self, node: Node, top: Node | None) -> bool:
        """A push only a loop's later rounds make (a separator under `if i > 0`, `if !first`): not in the statement the
        first round builds."""
        n, child, cond_if = node.parent, node, None
        while n is not None and (top is None or n.id != top.id) and n.type != "function_item":
            if n.type == "if_expression" and cond_if is None:
                c = n.child_by_field_name("condition")
                cons = n.child_by_field_name("consequence")
                if c is not None and cons is not None and self._is_ancestor(cons, node) and self.LATER_ROUND.match(" ".join(_txt(c).split())):
                    cond_if = n
            elif n.type in LOOP_TYPES and cond_if is not None:
                c = cond_if.child_by_field_name("condition")
                t = _txt(c) if c is not None else ""
                # `!parts.is_empty()` only counts when `parts` is the very builder being pushed to (a separator)
                if ".is_empty()" not in t or t.strip("! ").split(".")[0] in _txt(node):
                    return True
                return False
            child, n = n, n.parent
        return False

    # ---- resolution -----------------------------------------------------
    def resolve(self, node: Node | None, env: dict | None = None, depth: int = 0) -> Res | None:
        """Resolve an expression to SQL text, or None when nothing is known.

        env binds the parameters of a function being resolved through:
        {"fn": function node id, "args": {name: (file, node, env)}}."""
        if node is None or depth > MAX_DEPTH:
            return None
        ctx = self.ctx
        ctx.budget -= 1
        if ctx.budget < 0:
            return None
        t = node.type
        if t in ("string_literal", "raw_string_literal", "char_literal"):
            s = decode_literal(_txt(node))
            if s is None:
                return None
            if ctx.touched is not None:
                ctx.touched.append((self.rel, node.id))
            return Res(s)
        if t == "identifier":
            return self._name(_txt(node), node, env, depth)
        if t == "metavariable":
            binds = ctx.macro_binds
            if not binds or _txt(node) not in binds[-1]:
                return None
            bfile, btoks, bat, benv = binds[-1][_txt(node)]
            saved = binds.pop()
            try:
                return bfile._tokens_opt(btoks, bat, benv, depth + 1)
            finally:
                binds.append(saved)
        if t == "scoped_identifier":
            segs = [s for s in re.sub(r"\s+", "", _txt(node)).split("::") if s]
            if segs and CONST_NAME.match(segs[-1]):
                return self._const(segs[-1], segs[:-1], node, depth)
            return None
        if t in ("reference_expression", "parenthesized_expression", "await_expression", "try_expression",
                 "type_cast_expression", "unary_expression"):
            if t == "unary_expression" and not _txt(node).startswith("*"):
                return None
            inner = node.child_by_field_name("value") or (node.named_children[0] if node.named_children else None)
            return self.resolve(inner, env, depth)
        if t == "macro_invocation":
            return self._macro(node, env, depth)
        if t == "call_expression":
            return self._call(node, env, depth)
        if t == "binary_expression":
            op = node.child_by_field_name("operator")
            if op is None or _txt(op) != "+":
                return None
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            l, r = self.resolve(left, env, depth + 1), self.resolve(right, env, depth + 1)
            if l is None and r is None:
                return None
            return _join([self._inline(l, left), self._inline(r, right)])
        if t in ("block", "unsafe_block", "async_block"):
            return self._block(node, env, depth)
        if t == "if_expression":
            for branch in (node.child_by_field_name("consequence"), node.child_by_field_name("alternative")):
                if branch is not None and branch.type == "else_clause":
                    branch = branch.named_children[0] if branch.named_children else None
                r = self.resolve(branch, env, depth + 1)
                if r is not None and not r.param:
                    return Res(r.text, True, r.via_name)
            return None
        if t == "match_expression":
            body = node.child_by_field_name("body")
            for arm in (body.named_children if body is not None else []):
                if arm.type != "match_arm":
                    continue
                r = self.resolve(arm.child_by_field_name("value"), env, depth + 1)
                if r is not None and not r.param:
                    return Res(r.text, True, r.via_name)
            return None
        if t == "closure_expression":
            return self.resolve(node.child_by_field_name("body"), env, depth + 1)
        if t in ("integer_literal", "float_literal"):
            m = NUMBER.match(_txt(node))
            return Res(m.group(0).replace("_", "")) if m else None
        if t == "return_expression":
            return self.resolve(node.named_children[0], env, depth) if node.named_children else None
        return None

    @staticmethod
    def _inline(r: Res | None, node: Node | None) -> Res:
        """A resolved part, or a placeholder for it. A bare parameter stays a placeholder."""
        if r is None:
            return _ph(node) if node is not None else Res("«?»", True)
        if r.param:
            return Res(r.text, True)
        return r

    @staticmethod
    def _tail(node: Node) -> Node | None:
        """The value of a block: its tail expression, or a final `return x;`."""
        kids = node.named_children
        while kids and kids[-1].type in ("line_comment", "block_comment"):
            kids = kids[:-1]
        if not kids:
            return None
        last = kids[-1]
        if last.type == "expression_statement":
            closed = _txt(last).rstrip().endswith(";")
            last = last.named_children[0] if last.named_children else None
            # `if c { a } else { b }` as the last line has no semicolon and is the block's value
            if last is None or (closed and last.type != "return_expression"):
                return None
            if not closed and last.type not in ("if_expression", "match_expression", "block", "unsafe_block", "return_expression"):
                return None
        elif last.type.endswith("_declaration") or last.type.endswith("_item"):
            return None
        return last

    def _block(self, node: Node, env: dict | None, depth: int) -> Res | None:
        last = self._tail(node)
        return self.resolve(last, env, depth + 1) if last is not None else None

    def _elem(self, node: Node | None, idx: int, env: dict | None, depth: int) -> Res | None:
        """Element `idx` of a tuple-valued expression: `(a, b)`, a branch, or a function returning a tuple."""
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t == "tuple_expression":
            kids = [k for k in node.named_children if k.type not in ("line_comment", "block_comment")]
            return self.resolve(kids[idx], env, depth + 1) if idx < len(kids) else None
        if t in ("parenthesized_expression", "await_expression", "try_expression", "reference_expression", "return_expression"):
            return self._elem(node.named_children[0], idx, env, depth) if node.named_children else None
        if t in ("block", "unsafe_block", "async_block"):
            return self._elem(self._tail(node), idx, env, depth + 1)
        if t == "if_expression":
            for branch in (node.child_by_field_name("consequence"), node.child_by_field_name("alternative")):
                if branch is not None and branch.type == "else_clause":
                    branch = branch.named_children[0] if branch.named_children else None
                r = self._elem(branch, idx, env, depth + 1)
                if r is not None and not r.param:
                    return Res(r.text, True, r.via_name)
            return None
        if t == "match_expression":
            body = node.child_by_field_name("body")
            for arm in (body.named_children if body is not None else []):
                if arm.type == "match_arm":
                    r = self._elem(arm.child_by_field_name("value"), idx, env, depth + 1)
                    if r is not None and not r.param:
                        return Res(r.text, True, r.via_name)
            return None
        if t == "call_expression":
            c = callee_of(node)
            if c is None:
                return None
            if c.is_method and c.name in ("unwrap", "expect", "unwrap_or_default", "clone"):
                return self._elem(c.receiver, idx, env, depth)
            if c.is_method and c.name in ("unwrap_or", "unwrap_or_else", "map_or"):
                for a in self._args(node):          # the default value: one of the possibilities
                    r = self._elem(a, idx, env, depth + 1)
                    if r is not None and not r.param:
                        return Res(r.text, True, r.via_name)
                return None
            if not c.is_method and "::".join(c.segs[-2:]) in ("Ok", "Some") and len(self._args(node)) == 1:
                return self._elem(self._args(node)[0], idx, env, depth)
            target = self._target(c, self._args(node), node, env)
            if target is None:
                return None
            tfile, tfunc, fenv = target
            key = (id(tfile), tfunc.id, idx)
            if key in self.ctx.resolving or tfunc.child_by_field_name("body") is None:
                return None
            self.ctx.resolving.add(key)
            try:
                r = tfile._elem(tfunc.child_by_field_name("body"), idx, fenv, depth + 1)
            finally:
                self.ctx.resolving.discard(key)
            if r is None:
                return None
            return Res(r.text, r.dynamic, True, r.from_file) if r.param else r.named()
        return None

    def _list(self, node: Node | None, env: dict | None, depth: int) -> tuple[list[Res], bool] | None:
        """The string elements of an array, `vec![..]`, a const array, or a local Vec built with push."""
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t in ("reference_expression", "parenthesized_expression"):
            return self._list(node.named_children[-1], env, depth) if node.named_children else None
        if t == "array_expression":
            return [self._inline(self.resolve(el, env, depth + 1), el) for el in node.named_children
                    if el.type not in ("line_comment", "block_comment")], False
        if t == "macro_invocation":
            mac, tt = node.child_by_field_name("macro"), self._token_tree(node)
            if mac is not None and _txt(mac) == "vec" and tt is not None:
                return [self._tokens(a, node, env, depth + 1) for a in self._tt_args(tt)], False
            return None
        if t == "call_expression":
            c = callee_of(node)
            if c is None:
                return None
            if c.is_method and c.name in ("iter", "into_iter", "to_vec", "clone", "as_slice", "copied", "cloned", "iter_mut"):
                return self._list(c.receiver, env, depth)
            if c.is_method and c.name == "chain" and len(self._args(node)) == 1:
                head = self._list(c.receiver, env, depth + 1)
                tail = self._list(self._args(node)[0], env, depth + 1)
                if head is None or tail is None:
                    return None
                return head[0] + tail[0], head[1] or tail[1]
            if not c.is_method and "::".join(c.segs[-2:]) in ("Vec::new", "Vec::with_capacity", "Vec::default"):
                return [], False
            return None
        if t in ("identifier", "scoped_identifier"):
            segs = [x for x in re.sub(r"\s+", "", _txt(node)).split("::") if x]
            name = segs[-1]
            if t == "identifier":
                func = self._scope_root(node)
                if func is not None:
                    lets, muts = self._scope(func)
                    best = None
                    for d in lets.get(name, ()):
                        if d.end_byte > node.start_byte:
                            break
                        if d.type == "let_declaration" and d.parent is not None and self._is_ancestor(d.parent, node):
                            best = d
                    if best is not None:
                        got = self._list(best.child_by_field_name("value"), env, depth + 1)
                        if got is None:
                            return None
                        items, dynamic = list(got[0]), got[1]
                        for n, kind, payload in muts.get(name, ()):
                            if n.start_byte < best.end_byte or n.end_byte > node.start_byte:
                                continue
                            if kind != "push":
                                return None
                            cond, _ = self._branch_state(n, best.parent)
                            dynamic = dynamic or cond
                            items.append(self._inline(self.resolve(payload, env, depth + 1), payload))
                        return items, dynamic
            if not CONST_NAME.match(name):
                return None
            local = self.consts.get(name)
            if local and len(segs) == 1:
                return self._list(local[0].child_by_field_name("value"), None, depth + 1)
            cands = self._narrow(self.ctx.consts.get(name, []), segs[:-1] or self.uses.get(name, [name])[:-1])
            if len(cands) == 1:
                return cands[0][0]._list(cands[0][1].child_by_field_name("value"), None, depth + 1)
        return None

    def _scope_root(self, node: Node) -> Node | None:
        """The enclosing function, or outside any function the outermost closure
        (`static X: LazyLock<String> = LazyLock::new(|| { let a = ..; a })`)."""
        n = node.parent
        top = None
        while n is not None:
            if n.type == "function_item":
                return n
            if n.type == "closure_expression":
                top = n
            n = n.parent
        return top

    @staticmethod
    def _lookup(env: dict | None, scope_id: int, name: str):
        while env is not None:
            if env["fn"] == scope_id and name in env["args"]:
                return env["args"][name]
            env = env.get("parent")
        return None

    def _bound(self, binding, depth: int) -> Res:
        if isinstance(binding, Res):               # an argument given as macro tokens, resolved at the call
            return binding
        bfile, bnode, benv = binding
        r = bfile.resolve(bnode, benv, depth + 1)
        if r is not None:
            return Res(r.text, r.dynamic, r.via_name, r.from_file) if r.param else r
        return _ph_text(_txt(bnode))

    def _name(self, name: str, at: Node, env: dict | None, depth: int) -> Res | None:
        func = self._scope_root(at)
        if func is not None:
            lets, muts = self._scope(func)
            best = None
            for d in lets.get(name, ()):
                if d.end_byte > at.start_byte:
                    break
                scope = d.parent if d.type == "let_declaration" else self._binder_scope(d)
                if scope is not None and self._is_ancestor(scope, at):
                    best = d
            if best is not None:
                if best.type == "closure_parameters":
                    binding = self._lookup(env, best.id, name)
                    if binding is not None:
                        return self._bound(binding, depth)
                    return Res("«" + name + "»", True, param=name, binder=best)
                if best.type != "let_declaration":
                    loop = best.parent
                    if loop is not None and loop.type == "for_expression" and loop.child_by_field_name("pattern") is not None \
                            and loop.child_by_field_name("pattern").id == best.id:
                        items = self._list(loop.child_by_field_name("value"), env, depth + 1)
                        if items:                 # `for statement in STATEMENTS`: every statement the loop runs
                            parts: list[Res] = []
                            for i, it in enumerate(items[0]):
                                if i:
                                    parts.append(Res(";\n"))
                                parts.append(it)
                            r = _join(parts)
                            result = Res(r.text, True, True)
                            # Preserve boundaries from the source list. Splitting SQL on
                            # semicolons would also split string literals and triggers.
                            if all(SINK_SQL.match(it.text) for it in items[0]):
                                result.alts = tuple(it.text for it in items[0])
                            return result
                    return None
                key = (id(self), best.id)
                if key in self.ctx.resolving:
                    return None
                self.ctx.resolving.add(key)
                try:
                    value = best.child_by_field_name("value")
                    idx = self._tuple_idx.get((best.id, name))
                    if idx is not None:
                        base = self._elem(value, idx, env, depth + 1)
                    else:
                        base = self.resolve(value, env, depth + 1) if value is not None else Res("")
                    if base is not None and base.param:
                        if any(best.end_byte <= e[0].start_byte and e[0].end_byte <= at.start_byte for e in muts.get(name, ())):
                            base = Res(base.text, True)
                        else:
                            return base
                    r = self._apply_muts(name, base, value, func, best, at.start_byte, env, depth,
                                         builder=self._builder_value(value), read=self._builder_value(value))
                    return r.named() if r is not None else None
                finally:
                    self.ctx.resolving.discard(key)
            if self._is_param(func, name):
                binding = self._lookup(env, func.id, name)
                if binding is not None:
                    return self._bound(binding, depth)
                return Res("«" + name + "»", True, param=name)
        if not CONST_NAME.match(name):
            return None
        return self._const(name, [], at, depth)

    def _binder_scope(self, d: Node) -> Node | None:
        """The region in which a non-`let` binding (closure, match arm, for, if-let) is visible."""
        n = d
        while n is not None:
            if n.type in ("closure_expression", "match_arm", "for_expression", "if_expression", "while_expression",
                          "let_declaration"):
                return n.parent if n.type == "let_declaration" else n
            n = n.parent
        return None

    def _apply_muts(self, name: str, base: Res | None, value: Node | None, func: Node, decl: Node, before: int,
                    env: dict | None, depth: int, after: int | None = None, builder: bool = False, read: bool = False) -> Res | None:
        """Append `name.push_str(..)`, `name += ..`, `write!(name, ..)` between a binding and a use.

        `read`: a statement builder read whole (builder_statement): a piece an `if` with no `else` adds is an optional
        filter and is left out (counted in ctx.left_out: bound to made-up values it would match nothing and hide what the
        statement reads); an `else` arm is another variant, left out the same way; a function or closure that takes the
        builder as `&mut` is read into it."""
        _, muts = self._scope(func)
        start = decl.end_byte if after is None else after
        events = [e for e in muts.get(name, ()) if e[0].start_byte >= start and e[0].end_byte <= before
                  and (builder or e[1] != "bpush")]
        if not events:
            return base
        top = decl.parent
        parts: list[Res] = [base] if base is not None else [_ph(value) if value is not None else Res("«?»", True)]
        dynamic = False
        from . import arms as arms_mod       # one statement per if / else arm, beside the text with «or: ...»
        arms = arms_mod.Arms(_join)
        arms.reset(_join(list(parts)))
        pend: list = []

        def flush() -> None:
            if not pend:
                return
            n0, pid, node, skip, else_piece, cond = pend.pop()
            if else_piece is not None:
                arms.append_else(arms_mod.arm_key(node, top, before), else_piece)
            elif skip:
                arms.kill()
            elif id(parts) != pid or len(parts) < n0:
                if cond:
                    arms.kill()
                else:
                    arms.reset(_join(list(parts)))
            elif len(parts) > n0:
                arms.then(arms_mod.then_keys(node, top, before))
                arms.append(_join(parts[n0:]))

        for node, kind, payload in events:
            if self._later_rounds(node, top):
                continue        # `if i > 0 { sql.push(" OR ") }` in a loop: the first round's statement has no separator
            if read:
                where = self._optional_piece(node, top)
                if where == "closure":
                    continue        # a closure's own parameter of the same name: read where the closure is called
                if where:
                    self.ctx.left_out += 1
                    continue
                if kind == "opaque":
                    got = self._through_mut(node, name, env, depth)
                    if got is not None:
                        if got.text:
                            parts.append(got)
                        continue
            flush()
            cond, skip = self._branch_state(node, top)
            dynamic = dynamic or cond
            pend.append([len(parts), id(parts), node, skip, None, cond])
            if skip:
                # An else branch or a later match arm appends something else: the statement keeps the first
                # arm's text, and a run-time part says there is an alternative, instead of dropping it silently.
                if kind in ("push", "bpush"):
                    r = self.resolve(payload, env, depth + 1)
                    text = " ".join((r.text if r is not None else _txt(payload)).split())
                    pend[-1][4] = self._inline(r, payload)
                    parts.append(Res(" «or: " + part_text(text).replace("»", ">") + "»", True))
                continue
            if kind in ("push", "bpush"):
                r = self.resolve(payload, env, depth + 1)
                parts.append(self._inline(r, payload))
            elif kind == "bind":
                n_binds = sum(1 for p in parts if p.text.startswith("$") and p.text[1:].isdigit()) + 1
                parts.append(Res(f"${n_binds}", False))
            elif kind == "write":
                r = self._format(self._token_tree(node), node, env, depth + 1, skip_first=True)
                parts.append(r if r is not None else _ph(node))
                if payload == "writeln":
                    parts.append(Res("\n"))
            elif kind == "assign":
                r = self.resolve(payload, env, depth + 1)
                if cond:
                    if len(parts) == 1 and not parts[0].text and r is not None:
                        parts = [r]            # `let sql; if c { sql = a } else { sql = b }`: keep the first
                    continue
                parts = [self._inline(r, payload)]
            elif kind == "clear":
                if not cond:
                    parts = [Res("")]
            else:
                dynamic = True
                if payload in ("push_values", "push_tuples"):
                    parts.append(Res("«values»", True))
                elif payload not in ("separated", "truncate", "pop", "retain", "drain", "insert", "insert_str",
                                     "replace_range", "extend", "push_fmt", "write_fmt"):
                    parts.append(Res("«" + trim(str(payload), 50) + "(…)»", True))
        flush()
        r = _join(parts)
        out = Res(r.text, r.dynamic or dynamic, r.via_name, r.from_file)
        out.alts = tuple(a.text for a in arms.result())
        return out

    @staticmethod
    def _params(func: Node) -> tuple[list[str], bool]:
        """Parameter names in order (None-pattern ones as ""), and whether there is a self parameter."""
        params = func.child_by_field_name("parameters")
        names, has_self = [], False
        if params is None:
            return names, has_self
        for p in params.named_children:
            if p.type == "self_parameter":
                has_self = True
            elif p.type == "parameter":
                pat = p.child_by_field_name("pattern")
                if pat is not None and pat.type == "mut_pattern" and pat.named_children:
                    pat = pat.named_children[-1]
                names.append(_txt(pat) if pat is not None and pat.type == "identifier" else "")
        return names, has_self

    @staticmethod
    def _param_is_text(func: Node, name: str) -> bool:
        """Whether a parameter has a string type (`&str`, `String`, `impl Into<String>`, `Cow<str>`, ...)."""
        params = func.child_by_field_name("parameters")
        for p in (params.named_children if params is not None else []):
            if p.type != "parameter":
                continue
            pat = p.child_by_field_name("pattern")
            if pat is not None and _txt(pat).split()[-1] == name:
                ty = p.child_by_field_name("type")
                if ty is None:
                    return False
                t = re.sub(r"\s+", "", _txt(ty))
                if re.match(r"^[A-Z]\w?$", t):       # a generic: text only when bounded like `S: Into<String>`
                    body = func.child_by_field_name("body")
                    head = _txt(func)[: (body.start_byte - func.start_byte) if body is not None else None]
                    return bool(re.search(rf"\b{t}\s*:\s*[^,{{]*(Into<String>|AsRef<str>|ToString|Display|Into<Cow)", head))
                return bool(TEXT_PARAM.match(t))
        return False

    def _is_param(self, func: Node, name: str) -> bool:
        return name in self._params(func)[0]

    # ---- constants ------------------------------------------------------
    def _const_value(self, item: Node, depth: int) -> Res | None:
        key = (id(self), item.id)
        memo = self.ctx.memo
        if key in memo:
            r = memo[key]
            if r is not None and self.ctx.touched is not None:
                self.ctx.touched.append((self.rel, -item.id))
            return r
        if key in self.ctx.resolving:
            return None
        self.ctx.resolving.add(key)
        saved = self.ctx.touched
        self.ctx.touched = []
        try:
            r = self.resolve(item.child_by_field_name("value"), None, depth + 1)
            if r is not None and r.param:
                r = None
            if r is not None:
                r = r.named()
            # only cache results that did not hit the depth limit on the way
            if depth <= 2 and self.ctx.budget > 0:
                memo[key] = r
                self._const_strings = getattr(self, "_const_strings", {})
                self._const_strings[item.id] = list(self.ctx.touched)
            touched_here = self.ctx.touched
        finally:
            self.ctx.resolving.discard(key)
            self.ctx.touched = saved
        if saved is not None and r is not None:
            saved.extend(touched_here)
        return r

    def _absolute(self, qual: list[str]) -> list[str] | None:
        """`super::sql` / `crate::a::sql` / `self::sql` as a full module path, or None for other paths."""
        if not qual or qual[0] not in ("crate", "self", "super"):
            return None
        if qual[0] == "crate":
            base = self.mod_path[:self.crate_len]
            rest = qual[1:]
        else:
            base = list(self.mod_path)
            rest = list(qual)
            if rest[0] == "self":
                rest = rest[1:]
            while rest and rest[0] == "super":
                base = base[:-1]
                rest = rest[1:]
        return base + [r for r in rest if r not in ("self", "super", "crate")]

    def _narrow(self, cands: list, qual: list[str]) -> list:
        """Candidates (file, item) that a qualifying path can refer to; all of them when it says nothing."""
        if not qual:
            return cands
        if qual[0] in self.uses and qual[0] not in ("crate", "self", "super"):
            qual = self.uses[qual[0]] + qual[1:]
        absolute = self._absolute(qual)
        if absolute is not None:
            exact = [(f, n) for f, n in cands if self._item_path(f, n) == absolute]
            if exact:
                return exact
        else:
            child = self.mod_path + qual                 # a child module of this file's module
            exact = [(f, n) for f, n in cands if self._item_path(f, n) == child]
            if exact:
                return exact
        plain = [q for q in qual if q not in ("crate", "self", "super")]
        if not plain:
            return cands
        matched = [(f, n) for f, n in cands if self._item_path(f, n)[-len(plain):] == plain]
        return matched or cands

    def _via_glob(self, cands: list) -> list:
        """Candidates reachable through `use path::*`, else the only candidate in this crate."""
        for g in self.globs:
            absolute = self._absolute(g)
            if absolute is None:
                continue
            exact = [(f, n) for f, n in cands if self._item_path(f, n) == absolute]
            if exact:
                return exact
        crate = self.mod_path[:self.crate_len]
        same = [(f, n) for f, n in cands if f.mod_path[:f.crate_len] == crate]
        return same if len(same) == 1 else []

    @staticmethod
    def _item_path(f: "RsFile", item: Node) -> list[str]:
        inner: list[str] = []
        n = item.parent
        while n is not None:
            if n.type == "mod_item":
                inner.append(_txt(n.child_by_field_name("name")))
            elif n.type in ("impl_item", "trait_item"):
                inner.append(_type_name(n.child_by_field_name("type") or n.child_by_field_name("name")))
            n = n.parent
        return f.mod_path + list(reversed(inner))

    def _const(self, name: str, qual: list[str], at: Node, depth: int) -> Res | None:
        full_qual = list(qual)
        qual = [q for q in qual if q not in ("crate", "self", "super")]
        if qual and qual[0] in self.uses:
            qual = [q for q in self.uses[qual[0]] if q not in ("crate", "self", "super")] + qual[1:]
        local = self.consts.get(name)
        if local and not (qual and qual[-1] != "Self" and self._qual_is_foreign(qual, local)):
            item = local[0]
            if len(local) > 1:
                # nearest definition: the one whose scope encloses the use, innermost first
                best_span = None
                for c in local:
                    scope = c.parent
                    if scope is not None and self._is_ancestor(scope, at):
                        span = scope.end_byte - scope.start_byte
                        if best_span is None or span < best_span:
                            best_span, item = span, c
                if best_span is None and qual:
                    for c in local:
                        if self._impl_type(c) == qual[-1]:
                            item = c
                            break
            r = self._const_value(item, depth)
            self._touch_const(self, item)
            return r
        if not full_qual and name in self.uses:
            full_qual = self.uses[name][:-1]
        cands = self.ctx.consts.get(name)
        if not cands:
            return None
        cands = self._narrow(cands, full_qual)
        if not full_qual and self.globs and len(cands) > 1:
            cands = self._via_glob(cands) or cands
        if len(cands) > 12:
            return None
        values: dict[str, tuple[Res, "RsFile", Node]] = {}
        for f, n in cands:
            r = f._const_value(n, depth)
            if r is None:
                return None if len(cands) == 1 else None
            values.setdefault(r.text, (r, f, n))
        if len(values) == 1:
            r, f, n = next(iter(values.values()))
            self._touch_const(f, n)
            return r
        # several values: prefer the definition nearest in the directory tree, when unique
        scored = sorted(((self._closeness(f.rel), f, n) for f, n in cands), key=lambda x: -x[0])
        if len(scored) >= 2 and scored[0][0] > scored[1][0]:
            _, f, n = scored[0]
            self._touch_const(f, n)
            return f._const_value(n, depth)
        return None

    def _touch_const(self, f: "RsFile", item: Node) -> None:
        if self.ctx.touched is not None:
            for t in getattr(f, "_const_strings", {}).get(item.id, ()):
                self.ctx.touched.append(t)

    def _qual_is_foreign(self, qual: list[str], local: list[Node]) -> bool:
        """`other_mod::NAME` where this file also defines NAME: use the other module's."""
        last = qual[-1]
        if last == "Self" or (self.mod_path and self.mod_path[-1] == last):
            return False
        if any(self._impl_type(c) == last for c in local):
            return False
        for c in local:                       # an inline `mod last { const NAME }`
            m = self._enclosing(c, ("mod_item",))
            if m is not None and _txt(m.child_by_field_name("name")) == last:
                return False
        return any(self._suffix_match(f, n, qual) for f, n in self.ctx.consts.get(_txt(local[0].child_by_field_name("name")), ()) if f is not self)

    @staticmethod
    def _suffix_match(f: "RsFile", item: Node, qual: list[str]) -> bool:
        path = RsFile._item_path(f, item)
        k = len(qual)
        return path[-k:] == qual if k <= len(path) else False

    def _closeness(self, other: str) -> int:
        a, b = self.rel.split("/"), other.split("/")
        n = 0
        for x, y in zip(a, b):
            if x != y:
                break
            n += 1
        return n

    # ---- macros ---------------------------------------------------------
    def _macro(self, node: Node, env: dict | None, depth: int) -> Res | None:
        mac = node.child_by_field_name("macro")
        tt = self._token_tree(node)
        if mac is None or tt is None:
            return None
        return self._macro_named(re.sub(r"\s+", "", _txt(mac)).split("::")[-1], tt, node, env, depth)

    def _macro_named(self, name: str, tt: Node, at: Node, env: dict | None, depth: int) -> Res | None:
        if name in ("format", "formatdoc", "format_args", "formatcp"):
            return self._format(tt, at, env, depth)
        if name in ("concat", "concatcp"):
            parts = []
            for toks in self._tt_args(tt):
                parts.append(self._tokens(toks, at, env, depth + 1))
            return _join(parts) if parts else Res("")
        if name == "indoc":
            args = self._tt_args(tt)
            if len(args) == 1 and len(args[0]) == 1:
                r = self.resolve(args[0][0], env, depth + 1)
                return Res(_dedent(r.text), r.dynamic, r.via_name) if r is not None else None
            return None
        if name == "include_str":
            args = self._tt_args(tt)
            if len(args) == 1 and len(args[0]) == 1:
                p = decode_literal(_txt(args[0][0]))
                if p is not None:
                    text = self._include(p)
                    if text is not None:
                        return Res(text, False, False, True)
            return None
        return self._user_macro(name, tt, at, env, depth)

    def _user_macro(self, name: str, tt: Node, at: Node, env: dict | None, depth: int) -> Res | None:
        """A `macro_rules!` macro whose rule is `($a:literal, ..) => { concat!(.., $a, ..) }`."""
        if depth > MAX_DEPTH - 2:
            return None
        if name in self.macros:
            tfile, definition = self, self.macros[name]
        else:
            cands = self.ctx.macros.get(name, ())
            if len(cands) != 1:
                return None
            tfile, definition = cands[0]
        args = self._tt_args(tt)
        for rule in definition.named_children:
            if rule.type != "macro_rule":
                continue
            left, right = rule.child_by_field_name("left"), rule.child_by_field_name("right")
            if left is None or right is None:
                continue
            metas = [_txt(b.child_by_field_name("name")) for b in left.named_children
                     if b.type == "token_binding_pattern" and b.child_by_field_name("name") is not None]
            if len(metas) != len(args) or len(left.named_children) != len(metas):
                continue
            body = [c for c in right.children[1:-1] if c.type not in ("line_comment", "block_comment", ";")]
            self.ctx.macro_binds.append({m: (self, toks, at, env) for m, toks in zip(metas, args)})
            try:
                r = tfile._tokens_opt(body, right, None, depth + 1)
            finally:
                self.ctx.macro_binds.pop()
            return r.named() if r is not None else None
        return None

    def _include(self, path: str) -> str | None:
        full = os.path.normpath(os.path.join(os.path.dirname(self.rel), path))
        cache = self.ctx.include_cache
        if full not in cache:
            cache[full] = None if full.startswith("..") else read_text(self.ctx.root / full)
        return cache[full]

    @staticmethod
    def _tt_args(tt: Node) -> list[list[Node]]:
        """The comma-separated arguments of a macro, each a list of token nodes."""
        out: list[list[Node]] = [[]]
        for c in tt.children[1:-1]:
            if c.type == ",":
                out.append([])
            elif c.type not in ("line_comment", "block_comment"):
                out[-1].append(c)
        if out and not out[-1]:
            out.pop()
        return out

    def _tokens(self, toks: list[Node], at: Node, env: dict | None, depth: int) -> Res:
        """Resolve one macro argument given as tokens; a placeholder when it is not a simple value."""
        if not toks:
            return Res("")
        r = self._tokens_opt(toks, at, env, depth)
        return self._inline(r, None) if r is not None else _ph_text(self.src_text(toks[0].start_byte, toks[-1].end_byte))

    def _tokens_opt(self, toks: list[Node], at: Node, env: dict | None, depth: int) -> Res | None:
        if not toks:
            return None
        text = self.src_text(toks[0].start_byte, toks[-1].end_byte)
        while len(toks) > 1 and toks[0].type in ("&", "*", "mutable_specifier"):
            toks = toks[1:]
        r: Res | None = None
        if len(toks) == 1 and toks[0].type != "token_tree":
            r = self.resolve(toks[0], env, depth)
        elif len(toks) == 3 and toks[1].type == "!" and toks[2].type == "token_tree":
            r = self._macro_named(_txt(toks[0]), toks[2], at, env, depth)
        elif len(toks) >= 4 and toks[-2].type == "!" and toks[-1].type == "token_tree" and toks[-3].type == "identifier":
            r = self._macro_named(_txt(toks[-3]), toks[-1], at, env, depth)
        else:
            m = TOKEN_PATH.match(text)
            if m:
                segs = [s.strip() for s in m.group(1).split("::")]
                if len(segs) == 1:
                    r = self._name(segs[0], toks[0], env, depth)
                elif CONST_NAME.match(segs[-1]):
                    r = self._const(segs[-1], segs[:-1], toks[0], depth)
            else:
                r = self._token_call(toks, at, env, depth)
        return r

    def _token_call(self, toks: list[Node], at: Node, env: dict | None, depth: int) -> Res | None:
        """A macro argument that is a call, `table_name(kind)` or `self.columns()`: resolve the function,
        binding its parameters to the arguments (which are tokens too)."""
        if depth > MAX_DEPTH - 2:
            return None
        toks = list(toks)
        # trailing .as_str() / .to_string() / ...
        while len(toks) >= 4 and toks[-1].type == "token_tree" and toks[-2].type == "identifier" and toks[-3].type == "." \
                and _txt(toks[-2]) in PASS_METHODS and _txt(toks[-1]).replace(" ", "") == "()":
            toks = toks[:-3]
        if len(toks) < 2 or toks[-1].type != "token_tree" or not _txt(toks[-1]).startswith("("):
            return None
        head = re.sub(r"\s+", "", self.src_text(toks[0].start_byte, toks[-2].end_byte))
        m = re.match(r"^(self\.)?((?:[A-Za-z_]\w*::)*)([a-z_]\w*)$", head)
        if not m:
            return None
        on_self = bool(m.group(1))
        quals = [x for x in m.group(2).split("::") if x]
        name = m.group(3)
        args = self._tt_args(toks[-1])
        if not on_self and not quals:
            closure = self._local_closure(name, at)
            if closure is not None:
                return None
        target = self._find_fn(name, [] if on_self else quals, at)
        if target is None:
            return None
        tfile, tfunc = target
        ret = tfunc.child_by_field_name("return_type")
        if ret is None or not (STR_TYPE.search(_txt(ret)) or self._builder_type(ret, tfile, tfunc)):
            return None
        names, has_self = self._params(tfunc)
        if has_self and not on_self:
            args = args[1:]
        bound = {}
        for nm, a in zip(names, args):
            if nm:
                bound[nm] = self._tokens(a, at, env, depth + 1)
        return tfile._fn_body(tfunc, {"fn": tfunc.id, "args": bound}, depth + 1)

    def src_text(self, start: int, end: int) -> str:
        return self.src[start:end].decode("utf-8", "replace")

    def _format(self, tt: Node | None, at: Node, env: dict | None, depth: int, skip_first: bool = False) -> Res | None:
        if tt is None:
            return None
        args = self._tt_args(tt)
        if skip_first:
            args = args[1:]
        if not args or len(args[0]) != 1 or args[0][0].type not in ("string_literal", "raw_string_literal"):
            if args and len(args[0]) >= 3:        # format!(concat!("a", "b"), x)
                head = self._tokens(args[0], at, env, depth + 1)
                if head.dynamic:
                    return None
                fmt = head.text
            else:
                return None
        else:
            fmt = decode_literal(_txt(args[0][0]))
            if fmt is None:
                return None
            if self.ctx.touched is not None:
                self.ctx.touched.append((self.rel, args[0][0].id))
        positional: list[list[Node]] = []
        named: dict[str, list[Node]] = {}
        for toks in args[1:]:
            if len(toks) >= 3 and toks[0].type == "identifier" and toks[1].type == "=" and toks[2].type != "=":
                named[_txt(toks[0])] = toks[2:]
            else:
                positional.append(toks)
        cache: dict[object, Res] = {}
        counter = [0]
        dynamic = [False]
        via = [False]

        def field(m: re.Match) -> str:
            s = m.group(0)
            if s == "{{":
                return "{"
            if s == "}}":
                return "}"
            spec = m.group(1)
            key, _, fmt_spec = spec.partition(":")
            key = key.strip()
            toks: list[Node] | None = None
            ident: object
            if key == "":
                ident = counter[0]
                counter[0] += 1
            elif key.isdigit():
                ident = int(key)
            else:
                ident = key
            if ident in cache:
                r = cache[ident]
            else:
                if isinstance(ident, int):
                    toks = positional[ident] if ident < len(positional) else None
                    r = self._tokens(toks, at, env, depth + 1) if toks else Res("«arg»", True)
                elif ident in named:
                    r = self._tokens(named[ident], at, env, depth + 1)
                else:
                    got = self._name(ident, at, env, depth + 1) if re.match(r"^[A-Za-z_]\w*$", ident) else None
                    r = self._inline(got, None) if got is not None else Res("«" + ident + "»", True)
                cache[ident] = r
            if "?" in fmt_spec and not r.dynamic:
                r = Res("«" + (str(ident) if not isinstance(ident, int) else "arg") + ":?»", True)
            dynamic[0] = dynamic[0] or r.dynamic
            via[0] = via[0] or r.via_name
            return r.text

        text = FMT_FIELD.sub(field, fmt)
        return Res(text, dynamic[0], via[0])

    # ---- calls ----------------------------------------------------------
    def _call(self, node: Node, env: dict | None, depth: int) -> Res | None:
        c = callee_of(node)
        if c is None:
            return None
        args = node.child_by_field_name("arguments")
        argv = [a for a in (args.named_children if args is not None else []) if a.type not in ("line_comment", "block_comment")]
        if c.is_method:
            m = c.name
            if m in PASS_METHODS:
                return self.resolve(c.receiver, env, depth)
            if m in ("replace", "replacen") and len(argv) >= 2:
                base = self.resolve(c.receiver, env, depth + 1)
                if base is None:
                    return None
                if base.param:
                    return base            # a parameter with a token swapped is still the caller's SQL
                key = self.resolve(argv[0], env, depth + 1)
                text = base.text
                via = base.via_name
                if key is not None and not key.dynamic and key.text and key.text in text:
                    val = self.resolve(argv[1], env, depth + 1)
                    if val is not None and not val.param:
                        sub = val.text
                        via = via or val.via_name
                    else:
                        sub = _ph(argv[1].child_by_field_name("value") if argv[1].type == "reference_expression" and argv[1].child_by_field_name("value") is not None else argv[1]).text
                    text = text.replace(key.text, sub, 1) if m == "replacen" else text.replace(key.text, sub)
                return Res(text, True, via, False, "")
            if m in ("unwrap_or", "unwrap_or_else", "map_or", "map_or_else", "get_or_insert_with", "unwrap_or_else"):
                base = self.resolve(c.receiver, env, depth + 1)
                if base is not None and not base.param:
                    return Res(base.text, True, base.via_name)
                for a in argv:
                    r = self.resolve(a, env, depth + 1)
                    if r is not None and not r.param:
                        return Res(r.text, True, r.via_name)
                return None
            if m in ("join", "concat"):
                got = self._list(c.receiver, env, depth + 1)
                sep = self.resolve(argv[0], env, depth + 1) if (m == "join" and argv) else Res("")
                if got is None or sep is None or not got[0]:
                    return None
                parts: list[Res] = []
                for i, el in enumerate(got[0]):
                    if i:
                        parts.append(sep)
                    parts.append(el)
                r = _join(parts)
                return Res(r.text, r.dynamic or got[1], r.via_name, r.from_file)
            if m in ("sql", "build", "into_sql") and not argv:
                return None
            # self.helper(...) defined in this file, or a method whose name is defined once in the repo
            return self._through_fn(c, argv, node, env, depth, method=True,
                                    on_self=c.receiver is not None and c.receiver.type == "self")
        path = "::".join(c.segs)
        tail2 = "::".join(c.segs[-2:])
        if tail2 in PASS_PATHS or path in PASS_PATHS:
            return self.resolve(argv[0], env, depth) if len(argv) == 1 else None
        if tail2 in ("String::new", "String::with_capacity", "String::default"):
            return Res("")
        if len(c.segs) >= 2 and (c.segs[-2] in self.ctx.builder_types or (c.segs[-2] == "Self" and self._impl_type(node) in self.ctx.builder_types)):
            if c.name in ("default", "new", "with_capacity") and not argv:
                return Res("")                  # an empty builder: its pushes follow (_name, _apply_muts)
            ty = c.segs[-2] if c.segs[-2] != "Self" else self._impl_type(node)
            if (ty, c.name) in self.ctx.field_ctors and argv:
                return self.resolve(argv[0], env, depth + 1)
        if len(c.segs) == 1 and not c.segs[0][:1].isupper():
            closure = self._local_closure(c.segs[0], node)
            if closure is not None:           # let build = |x: &str| format!(..); build(a)
                if depth > MAX_DEPTH - 2:
                    return None
                params = closure.child_by_field_name("parameters")
                bound = {}
                for p, a in zip(params.named_children if params is not None else [], argv):
                    inner = p.child_by_field_name("pattern") if p.type == "parameter" else p
                    if inner is not None:
                        bound[_txt(inner).split()[-1]] = (self, a, env)
                key = (id(self), closure.id)
                if key in self.ctx.resolving or params is None:
                    return None
                self.ctx.resolving.add(key)
                try:
                    r = self.resolve(closure.child_by_field_name("body"), {"fn": params.id, "args": bound, "parent": env}, depth + 1)
                finally:
                    self.ctx.resolving.discard(key)
                if r is None:
                    return None
                return Res(r.text, r.dynamic, True, r.from_file) if r.param else r.named()
        if tail2 in LAZY_PATHS and len(argv) == 1:
            a = argv[0]
            if a.type in ("identifier", "scoped_identifier") and not CONST_NAME.match(_txt(a).split("::")[-1]):
                segs = [x for x in re.sub(r"\s+", "", _txt(a)).split("::") if x]      # LazyLock::new(build_sql)
                return self._through_fn(Callee(segs[-1], False, segs, None, _txt(a)), [], node, env, depth, method=False)
            return self.resolve(a, env, depth + 1)
        return self._through_fn(c, argv, node, env, depth, method=False)

    def _local_closure(self, name: str, at: Node) -> Node | None:
        func = self._scope_root(at)
        if func is None:
            return None
        best = None
        for d in self._scope(func)[0].get(name, ()):
            if d.end_byte > at.start_byte:
                break
            best = d
        if best is None or best.type != "let_declaration":
            return None
        v = best.child_by_field_name("value")
        return v if v is not None and v.type == "closure_expression" else None

    def _find_fn(self, name: str, qual: list[str], at: Node) -> tuple["RsFile", Node] | None:
        full_qual = list(qual)
        qual = [q for q in qual if q not in ("crate", "self", "super")]
        local = self.fns.get(name)
        if local and (not qual or qual[-1] == "Self" or len(qual) == 1):
            if len(local) == 1:
                if not qual or qual[-1] == "Self" or self._impl_type(local[0]) == qual[-1] or \
                        (self.mod_path and self.mod_path[-1] == qual[-1]) or not self._foreign_fn(name, qual):
                    return self, local[0]
            else:
                mine = self._impl_type(at) if (not qual or qual[-1] == "Self") else qual[-1]
                same = [f for f in local if self._impl_type(f) == mine]
                if len(same) == 1:
                    return self, same[0]
                if not qual:
                    free = [f for f in local if not self._impl_type(f)]
                    if len(free) == 1:
                        return self, free[0]
                    # same name in sibling inline modules: the one sharing the innermost scope
                    for f in local:
                        scope = f.parent
                        if scope is not None and self._is_ancestor(scope, at) and scope.type != "source_file":
                            return self, f
                return None
        if not full_qual and name in self.uses:
            full_qual = self.uses[name][:-1]
        cands = self.ctx.fns.get(name)
        if not cands:
            return None
        if not full_qual:
            if local:
                return None
            cands = self._via_glob([(f, n) for f, n in cands if not f._impl_type(n)])   # `use super::*`
            return cands[0] if len(cands) == 1 else None
        if full_qual:
            narrowed = self._narrow(cands, full_qual)
            if narrowed is cands:
                last = [q for q in full_qual if q not in ("crate", "self", "super")][-1:]
                narrowed = [(f, n) for f, n in cands if last and self._suffix_match(f, n, last)]
            cands = narrowed
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            scored = sorted(((self._closeness(f.rel), i) for i, (f, n) in enumerate(cands)), key=lambda x: -x[0])
            if scored[0][0] > scored[1][0]:
                return cands[scored[0][1]]
        return None

    def _foreign_fn(self, name: str, qual: list[str]) -> bool:
        return any(self._suffix_match(f, n, qual) for f, n in self.ctx.fns.get(name, ()) if f is not self)

    def _recv_type(self, recv: Node | None) -> str:
        """The type name of a method receiver when it is a parameter or a local with an evident type."""
        if recv is None:
            return ""
        while recv.type in ("reference_expression", "parenthesized_expression") and recv.named_children:
            recv = recv.named_children[-1]
        if recv.type == "self":
            return self._impl_type(recv)
        if recv.type == "call_expression":
            c = callee_of(recv)                    # Type::new(..).method()
            if c is not None and not c.is_method and len(c.segs) >= 2 and c.segs[-2][:1].isupper():
                return self._impl_type(recv) if c.segs[-2] == "Self" else c.segs[-2]
            return ""
        if recv.type == "scoped_identifier":       # Enum::Variant.method()
            segs = [x for x in re.sub(r"\s+", "", _txt(recv)).split("::") if x]
            return segs[-2] if len(segs) >= 2 and segs[-2][:1].isupper() else ""
        if recv.type != "identifier":
            return ""
        name = _txt(recv)
        func = self._enclosing(recv, FUNC_STOP)
        if func is None:
            return ""
        lets, _ = self._scope(func)
        best = None
        for d in lets.get(name, ()):
            if d.end_byte > recv.start_byte:
                break
            best = d
        if best is not None:
            if best.type != "let_declaration":
                return ""
            ty = best.child_by_field_name("type")
            if ty is not None:
                return _type_name(ty)
            return self._recv_type(best.child_by_field_name("value"))
        params = func.child_by_field_name("parameters")
        for p in (params.named_children if params is not None else []):
            if p.type == "parameter":
                pat = p.child_by_field_name("pattern")
                if pat is not None and _txt(pat).split()[-1] == name:
                    return _type_name(p.child_by_field_name("type"))
        return ""

    def _target(self, c: Callee, argv: list[Node], call: Node, env: dict | None) -> tuple["RsFile", Node, dict] | None:
        """The function a call refers to, with its parameters bound to the call's arguments."""
        on_self = c.is_method and c.receiver is not None and c.receiver.type == "self"
        if c.is_method and not on_self:
            cands = [(f, n) for f, n in self.ctx.fns.get(c.name, ()) if self._params(n)[1]]
            target = None
            ty = self._recv_type(c.receiver)
            if ty:
                typed = [(f, n) for f, n in cands if f._impl_type(n) == ty]
                local = [(f, n) for f, n in typed if f is self]
                if len(local) == 1:
                    target = local[0]
                elif len(typed) == 1:
                    target = typed[0]
                elif len(typed) > 1:
                    scored = sorted(((self._closeness(f.rel), i) for i, (f, n) in enumerate(typed)), key=lambda x: -x[0])
                    target = typed[scored[0][1]] if scored[0][0] > scored[1][0] else None
            if target is None and not ty:
                # the receiver's type is unknown: only a method name with a single definition
                local = [(f, n) for f, n in cands if f is self]
                target = local[0] if len(local) == 1 else cands[0] if len(cands) == 1 else None
        else:
            target = self._find_fn(c.name, [] if c.is_method else c.segs[:-1], call)
        if target is None:
            return None
        tfile, tfunc = target
        ret = tfunc.child_by_field_name("return_type")
        if ret is None or not (STR_TYPE.search(_txt(ret)) or self._builder_type(ret, tfile, tfunc)):
            return None
        names, has_self = self._params(tfunc)
        if has_self and not c.is_method:
            argv = argv[1:]
        bound = {}
        for nm, a in zip(names, argv):
            if nm:
                bound[nm] = (self, a, env)
        return tfile, tfunc, {"fn": tfunc.id, "args": bound}

    def _builder_type(self, ret: Node | None, tfile: "RsFile", tfunc: Node) -> bool:
        """A function returning a statement builder (`-> Sql`, `-> Self` in its impl): its returned builder is read."""
        if ret is None:
            return False
        name = _type_name(ret)
        if name == "Self":
            name = tfile._impl_type(tfunc)
        return name in self.ctx.builder_types

    def _builder_value(self, value: Node | None) -> bool:
        """Whether a `let` value is a statement builder: `Sql::default()`, `Sql::new(..)`, or a call to a function that
        returns one (`filtered_rows(..)`, `span.rows(..)`)."""
        if value is None:
            return False
        while value.type in ("try_expression", "await_expression", "parenthesized_expression") and value.named_children:
            value = value.named_children[0]
        if value.type != "call_expression":
            return False
        c = callee_of(value)
        if c is None:
            return False
        types = self.ctx.builder_types
        if not c.is_method and len(c.segs) >= 2 and (c.segs[-2] in types or (c.segs[-2] == "Self" and self._impl_type(value) in types)):
            return True
        for f, fn in self.ctx.fns.get(c.name, ()):
            if self._builder_type(fn.child_by_field_name("return_type"), f, fn):
                return True
        return False

    def builder_statement(self, call: Node) -> tuple[Res, Node] | None:
        """The whole statement a local builder holds at the end of its function, when `call` appends to it
        (`sql.push_bound("SELECT ..", ..)` after `let mut sql = Sql::default()`): its value, then every push, append and
        call that takes it as `&mut`, in order; the pieces an `if` adds are kept (the fullest variant). None when `call`
        is not such a push."""
        c = callee_of(call)
        if c is None or not c.is_method or c.receiver is None or c.receiver.type != "identifier" or not BUILDER_APPEND.match(c.name):
            return None
        name = _txt(c.receiver)
        func = self._enclosing(call, FUNC_STOP)
        if func is None:
            return None
        lets, _ = self._scope(func)
        decl = None
        for d in lets.get(name, ()):
            if d.start_byte > call.start_byte:
                break
            decl = d
        if decl is None or decl.type != "let_declaration" or not self._builder_value(decl.child_by_field_name("value")):
            return None
        key = (self.rel, func.id, name)
        if key in self.ctx.builder_seen:
            return Res(""), decl
        self.ctx.builder_seen.add(key)
        end = func.end_byte
        for d in lets.get(name, ()):
            if d.start_byte > decl.end_byte:
                end = d.start_byte
                break
        value = decl.child_by_field_name("value")
        base = self.resolve(value, None, 1)
        r = self._apply_muts(name, self._inline(base, value), value, func, decl, end, None, 1, builder=True, read=True)
        return (r if r is not None else base), decl

    def _through_fn(self, c: Callee, argv: list[Node], call: Node, env: dict | None, depth: int, method: bool,
                    on_self: bool = False) -> Res | None:
        """Resolve a call to a function that returns a string, binding arguments to its parameters."""
        if depth > MAX_DEPTH - 2:
            return None
        target = self._target(c, argv, call, env)
        if target is None:
            return None
        tfile, tfunc, fenv = target
        return tfile._fn_body(tfunc, fenv, depth + 1)

    def _fn_body(self, func: Node, env: dict, depth: int) -> Res | None:
        key = (id(self), func.id)
        if key in self.ctx.resolving:
            return None
        self.ctx.resolving.add(key)
        try:
            r = self._block(func.child_by_field_name("body"), env, depth) if func.child_by_field_name("body") is not None else None
        finally:
            self.ctx.resolving.discard(key)
        if r is None:
            return None
        return Res(r.text, r.dynamic, True, r.from_file) if r.param else r.named()

    # ---- sinks ----------------------------------------------------------
    def match_sink(self, c: Callee) -> tuple[str, list[int], bool, bool] | None:
        """(engine, argument indexes, from the rules, is a path sink) for a callee, or None."""
        ctx = self.ctx
        if c.is_method:
            on_self = c.receiver is not None and c.receiver.type == "self"
            idxs: list[int] = []
            engine, from_rules, hit = "", False, False
            if c.name in ctx.method_sinks:
                engine, from_rules, hit = ctx.method_sinks[c.name], True, True
                idxs.extend(ctx.sink_args.get(c.name, [0]))
            for w in ctx.wrappers.get(c.name, ()):
                # A method wrapper is matched by name alone, so the name has to say "database"
                # (`fetch_rows`, `run_query`); any other name only counts for `self.name(..)` in its own file.
                if w.is_method and (DISTINCT_METHOD.search(c.name) or (on_self and w.rel == self.rel)):
                    if not hit:
                        engine, hit = w.engine, True
                    if w.index not in idxs:
                        idxs.append(w.index)
            return (engine, idxs, from_rules, False) if hit else None
        segs = c.segs
        full = self.uses.get(segs[0])
        expanded = (full + segs[1:]) if full else segs
        for rule, engine in ctx.path_sinks:
            k = len(rule)
            if expanded[-k:] == rule or (segs[-k:] == rule and len(segs) >= k):
                return engine, ctx.sink_args.get("::".join(rule), [0]), True, True
        for w in ctx.wrappers.get(c.name, ()):
            if w.impl_type:
                if len(segs) < 2 or segs[-2] not in (w.impl_type, "Self") or (segs[-2] == "Self" and w.rel != self.rel):
                    continue            # an associated function is called as Type::name or Self::name
            elif w.rel != self.rel:
                # a free function in another file: the call's path, or the `use` that imports it, must name its module
                path = (full + segs[1:]) if full else segs
                absolute = self._absolute(path)
                if absolute is not None:
                    if absolute[:-1] != w.mod:
                        continue
                elif len(path) > 1:
                    plain = path[:-1]
                    child = self.mod_path + plain
                    if w.mod[-len(plain):] != plain and child != w.mod:
                        continue
                elif not any(self._absolute(g) == w.mod for g in self.globs):
                    continue
            elif len(segs) > 1 and segs[-2][:1].isupper():
                continue
            return w.engine, [w.index + 1 if w.is_method else w.index], False, True
        return None

    def sink_calls(self, names: set[str]) -> list[tuple[Node, Callee]]:
        if not names:
            return []
        pre, query = self.ctx.call_query(names)
        if not pre.search(self.src):
            return []
        out = []
        seen = set()
        for call in QueryCursor(query).captures(self.root).get("c", []):
            if call.id in seen:
                continue
            seen.add(call.id)
            c = callee_of(call)
            if c is not None and c.name in names:
                out.append((call, c))
        out.sort(key=lambda x: x[0].start_byte)
        return out

    @staticmethod
    def _args(call: Node) -> list[Node]:
        args = call.child_by_field_name("arguments")
        return [a for a in (args.named_children if args is not None else []) if a.type not in ("line_comment", "block_comment")]

    def find_wrappers(self, names: set[str]) -> list[Wrapper]:
        """Functions in this file that pass one of their parameters to a sink named in `names`."""
        found = []
        for call, c in self.sink_calls(names):
            sink = self.match_sink(c)
            if sink is None:
                continue
            engine, idxs, _, _ = sink
            argv = self._args(call)
            for i in idxs:
                if i >= len(argv):
                    continue
                self.ctx.budget = 4000
                res = self.resolve(argv[i], None, 0)
                if res is None:
                    found.extend(self._field_wrappers(argv[i], engine))
                    continue
                if not res.param or res.binder is not None:
                    continue
                func = self._enclosing(call, FUNC_STOP)
                if func is None:
                    continue
                pnames, has_self = self._params(func)
                nm = func.child_by_field_name("name")
                if nm is None or res.param not in pnames or not self._param_is_text(func, res.param):
                    continue
                if not SQLISH_NAME.search(res.param) and not SQLISH_NAME.search(_txt(nm)):
                    continue        # `fn f(&self, tenant: &str) { other.bind(tenant) }` is not an SQL wrapper
                found.append(Wrapper(_txt(nm), has_self, pnames.index(res.param), engine, self._impl_type(func), self.rel))
        return found

    @staticmethod
    def _self_field(arg: Node) -> str:
        """`&self.text`, `self.text.as_str()` -> "text"."""
        m = re.match(r"^&?\s*self\s*\.\s*([a-z_]\w*)((?:\s*\.\s*(?:as_str|clone|to_string|as_ref|to_owned)\(\))*)$", _txt(arg))
        return m.group(1) if m else ""

    def _field_wrappers(self, arg: Node, engine: str) -> list[Wrapper]:
        """`client.query(&self.text)` in `impl Sql`: a constructor that stores its parameter in `text` is a sink."""
        field = self._self_field(arg)
        ty = self._impl_type(arg)
        if not field or not ty:
            return []
        found = []
        for name, items in self.fns.items():
            for func in items:
                if self._impl_type(func) != ty:
                    continue
                pnames, has_self = self._params(func)
                body = func.child_by_field_name("body")
                if body is None or has_self:
                    continue
                text = _txt(body)
                for i, pn in enumerate(pnames):
                    if not pn or not self._param_is_text(func, pn):
                        continue
                    stored = re.search(rf"\b{field}\s*:\s*{pn}\b\s*(?:\.\s*\w+\(\)\s*)*[,}}]", text) or \
                        (pn == field and re.search(rf"[{{,]\s*{field}\s*[,}}]", text))
                    if stored:
                        found.append(Wrapper(name, False, i, engine, ty, self.rel))
        if found:
            self.ctx.field_sinks.add((self.rel, ty, field))
            self.ctx.field_ctors.update((ty, w.name) for w in found)
        return found

    # ---- call sites -----------------------------------------------------
    def sites(self, names: set[str]) -> list[RawSite]:
        out: list[RawSite] = []
        ctx = self.ctx
        file_engine = self.file_engine()
        file_test = ctx.is_test_file(self.rel) or self.cfg_test
        has_db = any(c in ctx.rules.imports for c in self.crates)

        def emit(node: Node, end: Node, kind: str, sink_text: str, engine: str, known: bool, res: Res | None, expr: str,
                 resolution: str | None = None) -> None:
            left = ctx.left_out
            if res is not None and len(res.alts) > 1:       # one statement per branch or loop item
                for text in dict.fromkeys(res.alts):
                    one = Res(text, True, res.via_name, res.from_file)
                    emit(node, end, kind, sink_text, engine, known, one, expr, resolution)
                return
            out.append(RawSite(
                file=self.rel, line=node.start_point[0] + 1, end_line=end.end_point[0] + 1, language="rust",
                kind=kind, sink=trim(sink_text, 80), symbol=self.symbol(node),
                sql=res.text if res is not None else None,
                resolution=resolution or (res.resolution if res is not None else "unresolved"),
                expr=trim(expr), in_loop=self.in_loop(node),
                # a generic method name (`conn.query`) in a file whose crates name one other engine is that engine's
                engine_hint=self.sqlx_engine(node, (file_engine if engine == "clickhouse" and file_engine else engine) or file_engine),
                is_test=file_test or self.is_test_node(node), known_sink=known,
                built={"optional_left_out": left} if left else None,
            ))

        work: list[tuple[Node, Callee, str, list[int], bool, bool]] = []
        for call, c in self.sink_calls(names):
            sink = self.match_sink(c)
            if sink is not None:
                work.append((call, c, *sink))
        seen_closures: set[int] = set()
        while work:
            call, c, engine, idxs, from_rules, is_path = work.pop(0)
            argv = self._args(call)
            for i in idxs:
                if i >= len(argv):
                    continue
                arg = argv[i]
                ctx.touched = []
                ctx.budget = 20000
                ctx.left_out = 0
                res = self.resolve(arg, None, 0)
                if res is None and any(i < j < len(argv) for j in idxs):
                    continue                  # sqlx::query_as!(Type, "..", binds): the statement is the next argument
                if res is not None and not res.param and not c.is_method and len(c.segs) >= 2 and \
                        ((c.name == "new" and "QueryBuilder" in c.segs) or (c.segs[-2], c.name) in ctx.field_ctors):
                    if self._appended_elsewhere(call):
                        break           # a fragment another builder takes in (`sql.append(rows)`): read there, not sent alone
                    res = self._builder_pushes(call, res)
                touched, ctx.touched = ctx.touched, None
                line_node = call
                if c.is_method:                    # report the line of `.query(`, not the start of a long chain
                    fn = call.child_by_field_name("function")
                    f = fn.child_by_field_name("function") if fn is not None and fn.type == "generic_function" else fn
                    field = f.child_by_field_name("field") if f is not None else None
                    line_node = field or call
                sink_text = self._sink_text(c)
                if res is None and (self.rel, self._impl_type(arg), self._self_field(arg)) in ctx.field_sinks:
                    emit(line_node, call, "call", sink_text, engine, True, None, _txt(arg), "parameter")
                    break
                if res is not None and res.param:
                    if not self._text_param(arg, res) or not self._sqlish_param(arg, res):
                        continue              # the parameter is a client, a pool, a list of pairs: not SQL
                    emit(line_node, call, "call", sink_text, engine, True, None, _txt(arg), "parameter")
                    if res.binder is not None and res.binder.id not in seen_closures:
                        seen_closures.add(res.binder.id)
                        work.extend(self._closure_calls(res.binder, res.param, engine))
                    break
                if res is not None:
                    text = res.text
                    if not SINK_SQL.match(text):
                        if not text.lstrip().startswith("«"):
                            continue              # resolved, and it is not SQL
                        if not SQL_WORDS.search(text):
                            res = None            # begins with an unknown part and shows no SQL: unresolved
                if res is None and not self._plausible_unresolved(c, arg, is_path and from_rules, bool(engine), has_db):
                    continue
                emit(line_node, call, "call", sink_text, engine, True, res, _txt(arg))
                ctx.consumed.update(touched)
                for s in _walk(arg):
                    if s.type in ("string_literal", "raw_string_literal"):
                        ctx.consumed.add((self.rel, s.id))
                if arg.type in ("string_literal", "raw_string_literal"):
                    ctx.consumed.add((self.rel, arg.id))
                break
        out.sort(key=lambda r: (r.line, r.end_line))
        ctx.touched = None
        return out

    @staticmethod
    def _sink_text(c: Callee) -> str:
        """`state.db.query`, `sqlx::query_as`; for a long receiver chain only `.method`."""
        if not c.is_method:
            return "::".join(c.segs)
        recv = re.sub(r"\s+", "", _txt(c.receiver)) if c.receiver is not None else ""
        if recv and len(recv) <= 48 and re.match(r"^[\w.:&*]+$", recv):
            return recv.lstrip("&*") + "." + c.name
        tail = re.search(r"([A-Za-z_]\w*)$", recv)
        return (tail.group(1) + "." if tail else ".") + c.name

    def _text_param(self, arg: Node, res: Res) -> bool:
        """Whether the parameter an argument resolves to can hold SQL text."""
        if res.binder is not None:
            for p in res.binder.named_children:
                inner = p.child_by_field_name("pattern") if p.type == "parameter" else p
                if inner is not None and _txt(inner).split()[-1] == res.param:
                    ty = p.child_by_field_name("type") if p.type == "parameter" else None
                    if ty is not None:
                        return bool(TEXT_PARAM.match(re.sub(r"\s+", "", _txt(ty))))
                    return bool(SQLISH_NAME.search(res.param))
            return False
        func = self._enclosing(arg, FUNC_STOP)
        return func is not None and self._param_is_text(func, res.param)

    def _sqlish_param(self, arg: Node, res: Res) -> bool:
        """The parameter's name, or the function's, says SQL (`sql`, `query`, `statement`, `fetch_rows`)."""
        if SQLISH_NAME.search(res.param):
            return True
        func = self._enclosing(arg, FUNC_STOP)
        nm = func.child_by_field_name("name") if func is not None else None
        return res.binder is None and nm is not None and bool(SQLISH_NAME.search(_txt(nm)))

    def _closure_calls(self, params: Node, name: str, engine: str) -> list[tuple[Node, Callee, str, list[int], bool, bool]]:
        """`let run = |sql: &str| client.query(sql);` makes `run(..)` a sink inside the same function."""
        closure = params.parent
        let = closure.parent if closure is not None else None
        if let is None or let.type != "let_declaration":
            return []
        pat = let.child_by_field_name("pattern")
        func = self._enclosing(let, FUNC_STOP)
        if pat is None or pat.type != "identifier" or func is None:
            return []
        index = -1
        for i, p in enumerate(params.named_children):
            inner = p.child_by_field_name("pattern") if p.type == "parameter" else p
            if inner is not None and _txt(inner).split()[-1] == name:
                index = i
        if index < 0:
            return []
        local = _txt(pat)
        found = []
        for n in _walk(func.child_by_field_name("body") or func, stop=FUNC_STOP):
            if n.type == "call_expression" and n.start_byte > let.end_byte:
                c = callee_of(n)
                if c is not None and not c.is_method and c.segs == [local]:
                    found.append((n, c, engine, [index], False, False))
        return found

    def _builder_pushes(self, call: Node, base: Res) -> Res:
        """`let mut qb = QueryBuilder::new("..."); qb.push("...")`: append the pushed text."""
        n = call.parent
        while n is not None and n.type in ("try_expression", "await_expression", "parenthesized_expression"):
            n = n.parent
        if n is None or n.type != "let_declaration":
            return base
        pat = n.child_by_field_name("pattern")
        func = self._enclosing(n, FUNC_STOP)
        if pat is None or pat.type != "identifier" or func is None:
            return base
        name = _txt(pat)
        lets, _ = self._scope(func)
        end = func.end_byte
        for d in lets.get(name, ()):
            if d.start_byte > n.end_byte:
                end = d.start_byte           # the name is bound again: stop there
                break
        r = self._apply_muts(name, base, None, func, n, end, None, 1, builder=True, read=self._builder_value(n.child_by_field_name("value"))
                             and "QueryBuilder" not in _txt(n.child_by_field_name("value"))[:200])
        return r if r is not None else base

    def _appended_elsewhere(self, call: Node) -> bool:
        """`let mut rows = Sql::new(..)` whose builder is later appended to another one in the same function
        (`sql.append(rows)`, `sql.push(&rows.text)`), or built in a function that is itself a piece of another builder
        function (_inner_builders): a piece of that statement, not a statement of its own."""
        fn0 = self._enclosing(call, FUNC_STOP)
        nm0 = fn0.child_by_field_name("name") if fn0 is not None else None
        if nm0 is not None and _txt(nm0) in self.ctx.inner_builders and \
                self._builder_type(fn0.child_by_field_name("return_type"), self, fn0):
            return True
        n = call.parent
        while n is not None and n.type in ("try_expression", "await_expression", "parenthesized_expression"):
            n = n.parent
        if n is None or n.type != "let_declaration":
            return False
        pat = n.child_by_field_name("pattern")
        func = self._enclosing(n, FUNC_STOP)
        if pat is None or func is None:
            return False
        name = _txt(pat).split()[-1]
        rest = self.src[n.end_byte:func.end_byte].decode("utf-8", "replace")
        return bool(re.search(rf"\b(?!{re.escape(name)}\b)\w+\s*\.\s*(?:append|extend|push\w*)\s*\(\s*&?\s*(?:mut\s+)?{re.escape(name)}\b(?:\s*\)|\.text|\.as_str)", rest))

    def _plausible_unresolved(self, c: Callee, arg: Node, rule_path: bool, has_engine: bool, has_db: bool) -> bool:
        """Keep an unresolved call only when it plausibly is a database call."""
        inner = arg
        while inner.type in ("reference_expression", "parenthesized_expression") and inner.named_children:
            inner = inner.named_children[-1]
        if inner.type in ("array_expression", "tuple_expression", "integer_literal", "boolean_literal", "closure_expression",
                          "struct_expression", "float_literal", "unit_expression", "string_literal", "raw_string_literal"):
            return False
        if inner.type == "macro_invocation" and PARAMS_ARG.match(_txt(inner)):
            return False                       # `stmt.query_map(rusqlite::params![..], ..)`: values for a prepared statement
        if inner.type == "call_expression":
            ic = callee_of(inner)
            if ic is not None and ic.name == "params_from_iter":
                return False
            if ic is not None and self.match_sink(ic) is not None:
                return False                   # `.execute(Statement::with_args(sql, ..))`: the inner call is the site
        if inner.type == "identifier":
            func = self._enclosing(inner, FUNC_STOP)
            if func is not None:               # a local that is plainly a list of pairs, not text
                for d in self._scope(func)[0].get(_txt(inner), ()):
                    v = d.child_by_field_name("value") if d.type == "let_declaration" else None
                    if v is not None and d.end_byte <= inner.start_byte and re.match(r"(vec\s*!|\[|HashMap|BTreeMap|Vec::)", _txt(v)[:12]):
                        return False
                    vc = callee_of(v) if v is not None and v.type == "call_expression" else None
                    if vc is not None and self.match_sink(vc) is not None:
                        return False           # `let stmt = Statement::with_args(sql, ..)`: reported there
        if rule_path:
            return True
        text = _txt(arg)
        arg_ok = bool(SQLISH_NAME.search(text[:120]))
        if not c.is_method:
            return arg_ok
        recv = c.receiver
        if recv is None:
            return False
        if recv.type == "self" and any(w.is_method and w.rel == self.rel for w in self.ctx.wrappers.get(c.name, ())):
            return True                    # self.query(..) where this file defines `query` as a wrapper
        rtext = _txt(recv)
        if HTTP_CHAIN.search(rtext[-300:]):
            return False
        if recv.type == "call_expression":
            rc = callee_of(recv)
            if rc is not None and not rc.is_method:
                return False               # Builder::new(..).query(pairs): a request builder, not a client
        last = re.findall(r"[A-Za-z_]\w*", rtext[-60:])
        receiver_ok = bool(last) and not rtext.rstrip().endswith(")") and bool(RECEIVER.search(last[-1]))
        if has_engine:
            return arg_ok or receiver_ok
        return arg_ok and (receiver_ok or has_db)

    def builder_functions(self, have: set, inner: set) -> list[RawSite]:
        """A function that returns one whole statement built in a builder (`fn sessions_sql(..) -> Sql`, called by the code
        that sends it) and is not itself a piece of another builder function: its statement, read through the helpers it
        calls with their arguments bound. Only where no site of that function was found another way."""
        out: list[RawSite] = []
        ctx = self.ctx
        file_engine = self.file_engine()
        file_test = ctx.is_test_file(self.rel) or self.cfg_test
        for name, items in self.fns.items():
            if name in inner:
                continue
            for fn in items:
                if not self._builder_type(fn.child_by_field_name("return_type"), self, fn) or fn.child_by_field_name("body") is None:
                    continue
                pnames, has_self = self._params(fn)
                if has_self:
                    continue        # a method of a builder or a filter type: a piece, read where it is called
                sym = self.symbol(fn.child_by_field_name("body"))
                if (self.rel, sym) in have or (self.rel, name) in have:
                    continue
                ctx.budget = 20000
                ctx.left_out = 0
                r = self._fn_body(fn, {"fn": fn.id, "args": {}}, 0)
                if r is None or not SINK_SQL.match(r.text or ""):
                    continue
                left = ctx.left_out
                out.append(RawSite(
                    file=self.rel, line=fn.start_point[0] + 1, end_line=fn.end_point[0] + 1, language="rust", kind="call",
                    sink=name, symbol=sym or name, sql=r.text, resolution=r.resolution, expr=trim(name), in_loop=False,
                    engine_hint=file_engine, is_test=file_test or self.is_test_node(fn), known_sink=True,
                    built={"optional_left_out": left} if left else {"function": True}))
        return out

    # ---- SQL strings not attached to a known sink -----------------------
    def loose_strings(self) -> list[RawSite]:
        out: list[RawSite] = []
        if not re.search(rb"SELECT|INSERT|CREATE|ALTER|DELETE|UPDATE|DROP|WITH|OPTIMIZE|TRUNCATE|SHOW|EXPLAIN|DESCRIBE|SYSTEM|PRAGMA|EXISTS", self.src):
            return out
        ctx = self.ctx
        file_engine = self.file_engine()
        file_test = ctx.is_test_file(self.rel) or self.cfg_test
        for s in QueryCursor(STRING_QUERY).captures(self.root).get("s", []):
            if (self.rel, s.id) in ctx.consumed or s.end_byte - s.start_byte < 14:
                continue
            raw = decode_literal(_txt(s))
            # vec! stores migration constructor calls as nested token trees.
            # Only the first argument to a forward step is schema evidence.
            parent = s.parent
            if raw and "rusqlite_migration" in self.crates and parent and parent.type in ("token_tree", "arguments"):
                callee = parent.prev_named_sibling
                name = _txt(callee).split("::")[-1] if callee else ""
                if name in ("down", "down_with_hook"):
                    continue
                if name in ("up", "up_with_hook") and re.match(r"\s*(?:create|alter|drop)\b", raw, re.I) and next(
                        (n for n in parent.named_children if n.type not in ("line_comment", "block_comment")), None) == s:
                    out.append(RawSite(
                        file=self.rel, line=s.start_point[0] + 1, end_line=s.end_point[0] + 1, language="rust",
                        kind="call", sink="rusqlite_migration::" + name, symbol=self.symbol(s), sql=raw,
                        resolution="literal", expr=trim(raw), in_loop=False, engine_hint="sqlite",
                        is_test=file_test or self.is_test_node(s), known_sink=True))
                    continue
            if raw is None or not looks_like_sql(raw):
                continue
            node = s
            parent = s.parent
            if parent is not None and parent.type == "token_tree":
                mac = parent.parent
                if mac is None or mac.type != "macro_invocation":
                    continue
                name = re.sub(r"\s+", "", _txt(mac.child_by_field_name("macro"))).split("::")[-1] if mac.child_by_field_name("macro") is not None else ""
                first = self._tt_args(parent)
                if name in ("format", "formatdoc", "concat", "indoc", "format_args", "concatcp", "formatcp") and first and first[0] and first[0][0].id == s.id:
                    node = mac
                elif name in ("write", "writeln"):
                    continue          # a fragment appended to a string that did not reach a sink we resolved
                elif mac.parent is not None and mac.parent.type == "token_tree":
                    continue          # nested deeper in a macro: handled (or not) by the outer one
                elif name not in ("vec", "json", "lazy_static", "sql", "query", "query_as", "query_scalar"):
                    continue          # assert!, println!, log macros, ...
            ctx.budget = 20000
            res = self.resolve(node, None, 0)
            whole, left = None, 0
            if res is None or not looks_like_sql(res.text):
                continue
            # climb through conversions: "..".to_string(), String::from(".."), &"..", "..".replace(..)
            top = node
            while top.parent is not None:
                p = top.parent
                if p.type in ("reference_expression", "parenthesized_expression"):
                    top = p
                elif p.type == "field_expression" and p.parent is not None and p.parent.type == "call_expression" \
                        and p.child_by_field_name("value") is not None and p.child_by_field_name("value").id == top.id:
                    cc = callee_of(p.parent)
                    if cc is None or (cc.name not in PASS_METHODS and cc.name not in ("replace", "replacen")):
                        break
                    if cc.name in ("replace", "replacen"):
                        r2 = self.resolve(p.parent, None, 0)
                        if r2 is not None:
                            res = r2
                    top = p.parent
                elif p.type == "arguments" and p.parent is not None and p.parent.type == "call_expression":
                    cc = callee_of(p.parent)
                    if cc is None or cc.is_method or "::".join(cc.segs[-2:]) not in PASS_PATHS:
                        break
                    top = p.parent
                else:
                    break
            call = None
            if top.parent is not None and top.parent.type == "arguments" and top.parent.parent is not None \
                    and top.parent.parent.type == "call_expression":
                call = top.parent.parent
            sink_text = ""
            if call is not None:
                fn = call.child_by_field_name("function")
                sink_text = _txt(fn) if fn is not None else ""
                if NOT_A_SINK.search(sink_text.split("::<")[0]):
                    continue
                if self._appended_elsewhere(call):
                    continue          # a piece another builder takes in: read with that statement
                ctx.budget = 20000
                ctx.left_out = 0
                whole = self.builder_statement(call)
                left = ctx.left_out
                if whole is not None:
                    if not whole[0].text:
                        continue      # the builder's statement was read already, from an earlier piece of it
                    res = whole[0]
            out.append(RawSite(
                file=self.rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="rust",
                kind="call" if call is not None else "sql_string", sink=trim(sink_text, 80), symbol=self.symbol(node),
                sql=res.text, resolution=res.resolution, expr=trim(_txt(node)), in_loop=self.in_loop(node),
                engine_hint=file_engine, is_test=file_test or self.is_test_node(node), known_sink=False,
                built={"optional_left_out": left} if whole is not None and left else None,
            ))
        return out


def _inner_builders(ctx: Ctx) -> set[str]:
    """Names of functions that return a statement builder and are called inside another function that returns one: a
    piece of that statement (its base or an appended part), read there with its arguments, not a statement alone."""
    out: set[str] = set()
    names = {n for n, items in ctx.fns.items() if any(f._builder_type(fn.child_by_field_name("return_type"), f, fn) for f, fn in items)}
    if not names:
        return out
    pre = re.compile(rb"\b(" + b"|".join(re.escape(n.encode()) for n in sorted(names)) + rb")\s*\(")
    for f in ctx.files.values():
        if not pre.search(f.src):
            continue
        for items in f.fns.values():
            for fn in items:
                if not f._builder_type(fn.child_by_field_name("return_type"), f, fn):
                    continue
                body = fn.child_by_field_name("body")
                if body is None:
                    continue
                for m in pre.finditer(f.src[body.start_byte:body.end_byte]):
                    out.add(m.group(1).decode())
    return out


def _dedent(text: str) -> str:
    lines = text.split("\n")
    if lines and not lines[0].strip():
        lines = lines[1:]
    indent = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
    return "\n".join(l[indent:] for l in lines)


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    """Index every file, find wrapper functions, then find call sites and loose SQL strings."""
    ctx = Ctx(root, rules)
    sources: dict[str, bytes] = {}
    for rel in files:
        text = read_text(root / rel)
        if text is not None:
            sources[rel] = text.encode("utf-8")
    ctx.string_macros = string_macros(list(sources.values()))
    for rel, src in sources.items():
        try:
            f = RsFile(rel, src, ctx)
        except (RecursionError, ValueError):
            continue
        ctx.files[rel] = f
        for name, items in f.consts.items():
            for item in items:
                ctx.consts[name].append((f, item))
        for name, items in f.fns.items():
            for item in items:
                ctx.fns[name].append((f, item))
        for name, item in f.macros.items():
            ctx.macros[name].append((f, item))

    # Wrappers, to a fixed point: a function that passes its parameter to a sink is a sink.
    names = set(ctx.method_sinks) | {rule[-1] for rule, _ in ctx.path_sinks}
    frontier = set(names)
    for _ in range(5):
        new: set[str] = set()
        for f in ctx.files.values():
            try:
                found = f.find_wrappers(frontier)
            except RecursionError:
                continue
            for w in found:
                known = ctx.wrappers[w.name]
                if any(k.is_method == w.is_method and k.index == w.index and k.impl_type == w.impl_type and k.rel == w.rel for k in known):
                    continue
                known.append(w)
                if w.name not in names:
                    new.add(w.name)
        if not new:
            break
        names |= new
        frontier = new

    out: list[RawSite] = []
    ctx.inner_builders = _inner_builders(ctx) if ctx.builder_types - {"QueryBuilder"} else set()
    for f in ctx.files.values():
        try:
            out.extend(f.sites(names))
        except RecursionError:
            ctx.touched = None
            continue
    for f in ctx.files.values():
        try:
            out.extend(f.loose_strings())
        except RecursionError:
            continue
    if ctx.builder_types - {"QueryBuilder"}:
        have = {(r.file, r.symbol) for r in out}
        for f in ctx.files.values():
            try:
                out.extend(f.builder_functions(have, ctx.inner_builders))
            except RecursionError:
                continue
    from . import orm_rust      # Diesel: the table! schema and query DSL chains as SQL
    return orm_rust.extend(root, ctx, out)


def summary_extras() -> dict:
    from . import orm_rust
    return orm_rust.summary_extras()
