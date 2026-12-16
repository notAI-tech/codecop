"""TypeScript and JavaScript call-site extractor (.ts .tsx .js .jsx .mjs .cjs, reported as language "typescript").

Finds where SQL reaches a driver and resolves the text statically:

* tagged templates: ``sql`...` `` (postgres.js, slonik, @vercel/postgres, Kysely, Drizzle), ``Prisma.sql`...` ``,
  ``prisma.$queryRaw`...` `` / ``$executeRaw``. A ``${value}`` in a tagged template is a bound parameter and becomes
  «value»; a nested SQL fragment (``${Prisma.sql`AND ...`}``, ``${sql.raw("...")}``, ``${sql.ref("a.b")}``) is inlined.
* calls: ``pool.query(text)`` / ``client.query({text})`` (pg), ``client.query({query, query_params})`` /
  ``.command`` / ``.exec`` / ``.insert({table, values})`` (@clickhouse/client), mysql2 ``execute``, better-sqlite3
  ``prepare`` / ``exec``, ``knex.raw``, ``$queryRawUnsafe`` / ``$executeRawUnsafe``, TypeORM ``.query``,
  Drizzle ``db.execute(sql`...`)``.
* the SQL argument through string and template literals, ``+`` concatenation, local variables (``const``, ``let``,
  ``q += ...``), module constants, object constants (``QUERIES.byId``), constants imported from other files
  (relative imports, tsconfig paths, workspace packages, barrel re-exports), ``[...].join()``, and helpers that
  return the SQL.

Functions that pass one of their own parameters (or a property of an options parameter) to a sink are found
automatically and treated as sinks: ``queryClickhouse({ query, params })``.

ORM calls and query builders are translated by ``orm_ts`` (resolution "orm", coverage in ``summary.orm``).
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from pathlib import Path

import tree_sitter_typescript
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from .base import LangRules, RawSite, is_test_path, looks_like_sql, part_text, read_text, trim
from .base import walk_tree
from .tsresolve import Resolver

LANG_TS = Language(tree_sitter_typescript.language_typescript())
LANG_TSX = Language(tree_sitter_typescript.language_tsx())
LANGUAGE = "typescript"


def _setting(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# Settings (environment variables, generous defaults). The file size limit is base.read_text's.
MAX_DEPTH = _setting("CODECOP_TS_RESOLVE_DEPTH", 8)                 # hops followed while resolving one SQL argument
MINIFIED_AVG_LINE = _setting("CODECOP_TS_MINIFIED_AVG_LINE", 1000)  # mean line length above which a file is a bundle
MINIFIED_MIN_BYTES = _setting("CODECOP_TS_MINIFIED_MIN_BYTES", 20_000)   # ...when it is at least this large
WRAPPER_ROUNDS = _setting("CODECOP_TS_WRAPPER_ROUNDS", 5)           # wrapper-of-wrapper passes
CONST_VALUE_LIMIT = _setting("CODECOP_TS_CONST_VALUE_LIMIT", 20_000)     # longest constant kept for cross-file lookup
MAX_ALTERNATIVES = _setting("CODECOP_TS_MAX_ALTERNATIVES", 8)       # statements reported for one call (if / else, ? :)

FUNC_TYPES = ("function_declaration", "generator_function_declaration", "function_expression", "function",
              "generator_function", "arrow_function", "method_definition")
INLINE_FUNCS = ("arrow_function", "function_expression", "function", "generator_function")
CLASS_TYPES = ("class_declaration", "class", "abstract_class_declaration")
LOOP_TYPES = ("for_statement", "for_in_statement", "while_statement", "do_statement")
LOOP_METHODS = {"map", "forEach", "flatMap", "filter", "reduce", "some", "every", "each", "eachSeries", "mapSeries",
                "eachLimit", "mapLimit", "pMap", "pmap", "forEachAsync", "mapAsync", "find", "findIndex", "reduceRight"}
UNWRAP_TYPES = ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
                "await_expression", "type_assertion", "instantiation_expression")
ASSIGN_TYPES = ("variable_declarator", "assignment_expression", "augmented_assignment_expression")
STRING_TYPES = ("string", "template_string")

SCAN_QUERY = """
    (call_expression) @call
    (string) @str
    (template_string) @str
    (import_statement) @imp
"""
SCAN = {id(LANG_TS): Query(LANG_TS, SCAN_QUERY), id(LANG_TSX): Query(LANG_TSX, SCAN_QUERY)}

CONST_NAME = re.compile(r"^_{0,2}[A-Z][A-Z0-9_]*$")
SQLISH_NAME = re.compile(r"(sql|query|stmt|statement|ddl)", re.I)
RECEIVER = re.compile(r"(client|\bch\b|conn|cursor|\bdb\b|Db\b|database|pool|session|clickhouse|prisma|knex|sql|\bpg\b|"
                      r"mysql|sqlite|\btx\b|trx|transaction|queryRunner|dataSource|manager|sequelize|kysely|drizzle)", re.I)
# What a string must start with to count as SQL when it is the argument of a database call.
STATEMENT_START = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|DROP|ALTER|TRUNCATE|BEGIN|COMMIT|"
    r"ROLLBACK|START\s+TRANSACTION|SAVEPOINT|RELEASE|SET|RESET|SHOW|EXPLAIN|DESCRIBE|DESC|OPTIMIZE|SYSTEM|EXISTS|GRANT|"
    r"REVOKE|LOCK|VACUUM|ANALYZE|CALL|COPY|MERGE|REFRESH|ATTACH|DETACH|RENAME|KILL|USE|UPSERT|REPLACE|VALUES|LISTEN|"
    r"NOTIFY|UNLISTEN|DO|REINDEX|CLUSTER|DISCARD|DEALLOCATE|PREPARE|EXECUTE|DECLARE|FETCH|COMMENT\s+ON|CHECK|EXCHANGE|"
    r"UNDROP|PRAGMA|BACKUP|RESTORE)(?:\s+[\w(\"'`*$«@-]|\s*;|\s*$)", re.I | re.S)
SQL_INSIDE = re.compile(
    r"\bSELECT\b[\s\S]+?\bFROM\b|\bINSERT\s+INTO\b|\bUPDATE\s+\S+\s+SET\b|\bDELETE\s+FROM\b|\b(?:CREATE|ALTER|DROP)\s+TABLE\b|"
    r"\bWHERE\b|\bORDER\s+BY\b|\bGROUP\s+BY\b|\bLIMIT\b", re.I)
SUBQUERY_START = re.compile(r"^\s*(?:\(|(?:NOT\s+)?EXISTS\s*\()", re.I)
LEAD_HOLES = re.compile(r"^(?:\s*«[^»]*»)+")
# Files that cannot hold a call site are not parsed: nothing that reads as SQL and no database-looking call.
RELEVANT = re.compile(
    rb"SELECT\b|INSERT\s+INTO\b|UPDATE\s|DELETE\s+FROM\b|\b(?:CREATE|ALTER|DROP|TRUNCATE|OPTIMIZE)\s|"
    rb"\bselect\s[^;`'\"]{0,600}\sfrom\s|\binsert\s+into\b|\bdelete\s+from\b|\bupdate\s+[\w.\"`]+\s+set\b|"
    rb"\b(?:create|alter|drop)\s+(?:table|index|materialized|view)\b|"
    rb"\$queryRaw|\$executeRaw|\.(?:query|execute|raw|unsafe|command|prepare|exec)\s*[(<`]|\bsql\s*[`<(.]")

# Template tags that are not SQL, and tags that only shape a string.
NON_SQL_TAGS = {"gql", "graphql", "css", "html", "svg", "styled", "keyframes", "createGlobalStyle", "tw", "cva", "md",
                "markdown", "msg", "t", "i18n", "chalk", "injectGlobal", "xml", "yaml", "json", "js", "ts", "glsl", "cypher"}
PASS_TAGS = {"dedent", "outdent", "stripIndent", "stripIndents", "oneLine", "oneLineTrim", "codeBlock", "trimIndent",
             "raw", "format", "endent", "heredoc", "source", "unindent"}
# Calls inside a tagged template that put text, not a value, into the SQL.
RAW_FUNCS = {"raw", "unsafe", "literalRaw"}
IDENT_FUNCS = {"ref", "table", "id", "identifier", "ident", "name"}
JOIN_FUNCS = {"join", "csv", "and", "or", "array", "unnest", "values", "valuesList", "json", "jsonb", "lit", "val", "literal",
              "empty", "param", "placeholder"}
# Properties of a compiled-query object that hold its text: `compiled.sql`, `query.text`.
SQL_PROPS = {"sql", "text", "query", "statement", "queryString", "rawSql"}
STRING_METHODS = {"trim", "trimStart", "trimEnd", "trimLeft", "trimRight", "toString", "valueOf", "normalize"}
REWRITE_METHODS = {"replace", "replaceAll", "format", "slice", "substring", "padEnd", "append", "setName", "concat"}
# A SQL literal passed to one of these is not a query: a log line, an assertion, an error.
NOT_A_SINK = re.compile(
    r"^(?:console\.\w+|\w*[lL]og(?:ger)?\.\w+|expect|assert\w*|describe|it|test|debug|\w*Error|includes|startsWith|endsWith|"
    r"indexOf|match|toBe|toEqual|toContain|toMatch\w*|toHaveBeenCalled\w*|toStrictEqual|toMatchInlineSnapshot|print\w*|"
    r"logger|warn|info|error|trace)$|"
    r"(?:^|\.)(?:log|debug|info|warn|error|trace|includes|startsWith|endsWith|indexOf|match|test|toBe|toEqual|toContain|"
    r"toMatch\w*|toHaveBeenCalled\w*|toStrictEqual|toMatchInlineSnapshot|toThrow\w*|addBreadcrumb|captureMessage|"
    r"setAttribute|setTag|span|startSpan)$")
NOT_WRAPPER_NAMES = {"then", "catch", "finally", "map", "forEach", "filter", "reduce", "constructor", "use", "call", "apply",
                     "bind", "push", "set", "has", "on", "emit", "log", "debug", "render", "default", "handler"}
RULE_OPTIONS = {"weak", "insert-table"}
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "`": "`", "$": "$", "\n": "", "0": "\0",
           "b": "\b", "f": "\f", "v": "\v", "/": "/"}

TS_TEST_PATH = re.compile(
    r"\.(?:test|spec|e2e-spec|e2e|integration-test|int-spec|stories|story|cy|bench|test-d)\.[cm]?[jt]sx?$|"
    r"(?:^|/)(?:e2e|spec|__mocks__|__fixtures__|cypress|playwright|test-utils|testing|mocks|__snapshots__|test-helpers)(?:/|$)")
# Build output, bundles and generated code: skipped by path. `list_files` already drops node_modules, .next and build output folders.
SKIP_PATH = re.compile(
    r"\.d\.[cm]?ts$|\.min\.[cm]?js$|[.-]bundle\.[cm]?js$|\.generated\.[cm]?[jt]sx?$|\.gen\.[cm]?[jt]sx?$|_pb\.[jt]s$|"
    r"(?:^|/)(?:out|coverage|\.turbo|\.output|\.nuxt|\.svelte-kit|\.vercel|\.cache|storybook-static|__generated__|"
    r"generated|bower_components|\.yarn|\.pnp\.[cm]?js|vendor|third_party|\.docusaurus)(?:/|$)")
GENERATED_HEAD = re.compile(rb"@generated|DO NOT EDIT|do not edit|This file was automatically generated|"
                            rb"This file is auto-?generated|Code generated by|eslint-disable \*/\s*//\s*@ts-nocheck")

# ORM and query-builder calls: counted, never turned into SQL.
PRISMA_METHODS = (r"findMany|findFirst|findFirstOrThrow|findUnique|findUniqueOrThrow|create|createMany|createManyAndReturn|"
                  r"update|updateMany|updateManyAndReturn|upsert|delete|deleteMany|count|aggregate|groupBy")
PRISMA_GENERIC = re.compile(
    rb"\.\s*[a-z]\w*\s*\.\s*(?:findMany|findFirstOrThrow|findUniqueOrThrow|findUnique|createManyAndReturn|deleteMany|"
    rb"updateMany|createMany|upsert|groupBy)\s*\(")
ORM_PATTERNS = {
    "typeorm": re.compile(
        rb"\bcreateQueryBuilder\s*\(|(?:[rR]epository|[rR]epo|[mM]anager)\s*\.\s*(?:find|findOne|findOneBy|"
        rb"findOneOrFail|findOneByOrFail|findBy|findAndCount|findAndCountBy|save|insert|update|delete|remove|softDelete|"
        rb"softRemove|restore|count|countBy|exists|existsBy|exist|upsert|increment|decrement|sum|average|minimum|maximum)\s*\("),
    "sequelize": re.compile(
        rb"\.\s*(?:findAll|findByPk|findOrCreate|findAndCountAll|bulkCreate|findOne|findCreateFind|findOrBuild)\s*\("),
    "kysely": re.compile(rb"\.\s*(?:selectFrom|insertInto|updateTable|deleteFrom|replaceInto|mergeInto)\s*\("),
    "drizzle": re.compile(
        rb"\.\s*(?:select|selectDistinct|selectDistinctOn)\s*\((?:[^()]|\([^()]*\))*\)\s*\.\s*from\s*\(|"
        rb"\.\s*insert\s*\(\s*[\w.]+\s*\)\s*\.\s*values\s*\(|\.\s*update\s*\(\s*[\w.]+\s*\)\s*\.\s*set\s*\(|"
        rb"\.\s*delete\s*\(\s*[\w.]+\s*\)|\.query\.\w+\.(?:findMany|findFirst)\s*\("),
    "knex": re.compile(rb"(?:\bknex|Knex|\btrx|\bdb)\(\s*['\"`][\w.]+['\"`]\s*\)"),
    "mikro-orm": re.compile(rb"(?:\bem|[rR]epository|[rR]epo)\s*\.\s*(?:find|findOne|findOneOrFail|findAll|findAndCount|"
                            rb"persistAndFlush|nativeInsert|nativeUpdate|nativeDelete|upsert|count)\s*\("),
}
ORM_PACKAGES = {"typeorm": ("typeorm", "@nestjs/typeorm"), "sequelize": ("sequelize", "sequelize-typescript"),
                "kysely": ("kysely",), "drizzle": ("drizzle-orm",), "knex": ("knex",), "mikro-orm": ("@mikro-orm/core",),
                "prisma": ("@prisma/client", "prisma")}
PRISMA_PROVIDERS = {"postgresql": "postgres", "postgres": "postgres", "cockroachdb": "postgres", "mysql": "mysql",
                    "sqlite": "sqlite", "sqlserver": "mssql"}


from .base import READ      # the run's size setting: a file over it is listed as skipped, never dropped silently


def read_bytes(path: Path) -> bytes | None:
    try:
        if READ.too_large(path, path.stat().st_size):
            return None
        return path.read_bytes()
    except OSError:
        return None


def is_ts_test(rel: str) -> bool:
    return is_test_path(rel) or bool(TS_TEST_PATH.search(rel))


def language_for(rel: str) -> Language:
    return LANG_TS if rel.endswith((".ts", ".mts", ".cts")) else LANG_TSX


class Res:
    """A resolved string: text with «expr» placeholders, and how it was reached."""

    __slots__ = ("text", "dynamic", "via_name", "frag")

    def __init__(self, text: str, dynamic: bool = False, via_name: bool = False, frag: bool = False):
        self.text = text
        self.dynamic = dynamic
        self.via_name = via_name
        self.frag = frag            # a SQL fragment object (``sql`...` ``, ``Prisma.raw()``): inlined into a tagged template

    @property
    def resolution(self) -> str:
        if self.dynamic:
            return "template"
        return "constant" if self.via_name else "literal"

    def named(self) -> "Res":
        return Res(self.text, self.dynamic, True, self.frag)

    def dyn(self) -> "Res":
        return Res(self.text, True, self.via_name, self.frag)


def _raw_fragment(call: Node) -> bool:
    """A `x.raw(..)` call that is an argument (or an array item, or an object value) of another call: a query builder's
    raw piece (a select column, a where clause), sent as part of the builder's statement, never on its own."""
    p = call.parent
    while p is not None and p.type in UNWRAP_TYPES:
        p = p.parent
    if p is not None and p.type == "pair":
        p = p.parent
    if p is not None and p.type in ("array", "object"):
        p = p.parent
    if p is None or p.type != "arguments" or p.parent is None:
        return False
    outer, _, _ = callee(p.parent.child_by_field_name("function"))
    return outer not in ("all", "allSettled", "race", "any", "push", "then", "resolve", "map", "run", "execute", "query")


def _join(parts: list[Res]) -> Res:
    return Res("".join(p.text for p in parts), any(p.dynamic for p in parts), any(p.via_name for p in parts),
               any(p.frag for p in parts))


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _ph_text(text: str) -> Res:
    # long enough that a later stage can read a short conditional arm (`c ? "INNER JOIN x USING (id)" : ""`)
    return Res("«" + part_text(text).replace("»", ">") + "»", dynamic=True)


def _ph(node: Node) -> Res:
    return _ph_text(_txt(node))


def _walk(node: Node, stop: tuple[str, ...] = ()):
    """Depth-first over descendants, not descending into node types in `stop`."""
    return walk_tree(node, stop)


def _unescape(text: str) -> str:
    if len(text) == 2:
        return ESCAPES.get(text[1], text[1])
    try:
        if text[1] == "u":
            return chr(int(text[2:].strip("{}"), 16))
        if text[1] == "x":
            return chr(int(text[2:], 16))
    except ValueError:
        pass
    return text


def decode_string(node: Node) -> str:
    out = []
    for c in node.children:
        if c.type == "string_fragment":
            out.append(_txt(c))
        elif c.type == "escape_sequence":
            out.append(_unescape(_txt(c)))
    return "".join(out)


def _unwrap(node: Node | None) -> Node | None:
    while node is not None and node.type in UNWRAP_TYPES and node.named_children:
        node = node.named_children[-1] if node.type == "type_assertion" else node.named_children[0]
    return node


def callee(fn: Node | None) -> tuple[str, Node | None, str]:
    """(name, receiver, dotted text) of what a call calls. The name is the last segment."""
    fn = _unwrap(fn)
    if fn is None:
        return "", None, ""
    if fn.type == "identifier":
        return _txt(fn), None, _txt(fn)
    if fn.type == "member_expression":
        prop = fn.child_by_field_name("property")
        return _txt(prop), fn.child_by_field_name("object"), _txt(fn) if fn.end_byte - fn.start_byte < 200 else _txt(prop)
    if fn.type == "call_expression":        # sql.type(Row)`...`, sql<Row>`...`
        return callee(fn.child_by_field_name("function"))
    return "", None, ""


def call_args(call: Node) -> list[Node]:
    args = call.child_by_field_name("arguments")
    if args is None or args.type != "arguments":
        return []
    return [a for a in args.named_children if a.type != "comment"]


def object_pairs(obj: Node) -> dict[str, Node]:
    """Key -> value node of an object literal. A shorthand `{ query }` maps to the identifier itself."""
    out: dict[str, Node] = {}
    for c in obj.named_children:
        if c.type == "pair":
            k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
            if k is not None and v is not None:
                out[decode_string(k) if k.type == "string" else _txt(k)] = v
        elif c.type == "shorthand_property_identifier":
            out[_txt(c)] = c
    return out


def object_spreads(obj: Node) -> list[Node]:
    """The identifiers spread into an object literal: `{ ...opts, format }` -> [opts]."""
    out = []
    for c in obj.named_children:
        if c.type == "spread_element" and c.named_children and c.named_children[0].type == "identifier":
            out.append(c.named_children[0])
    return out


def func_name(func: Node) -> str:
    t = func.type
    if t in ("function_declaration", "generator_function_declaration", "method_definition"):
        return _txt(func.child_by_field_name("name"))
    p = func.parent
    while p is not None and p.type in UNWRAP_TYPES:
        p = p.parent
    if p is None:
        return ""
    if p.type == "variable_declarator":
        nm = p.child_by_field_name("name")
        return _txt(nm) if nm is not None and nm.type == "identifier" else ""
    if p.type == "pair":
        return _txt(p.child_by_field_name("key"))
    if p.type == "public_field_definition":
        return _txt(p.child_by_field_name("name"))
    if p.type == "assignment_expression":
        left = p.child_by_field_name("left")
        if left is not None and left.type == "member_expression":
            return _txt(left.child_by_field_name("property"))
        return _txt(left) if left is not None and left.type == "identifier" else ""
    return ""


def params_of(func: Node) -> list[Node]:
    params = func.child_by_field_name("parameters")
    if params is None:
        single = func.child_by_field_name("parameter")
        return [single] if single is not None else []
    out = []
    for p in params.named_children:
        if p.type in ("required_parameter", "optional_parameter"):
            pat = p.child_by_field_name("pattern") or (p.named_children[0] if p.named_children else None)
            if pat is not None and pat.type == "this":
                continue
            out.append(pat if pat is not None else p)
        elif p.type != "comment":
            out.append(p)
    return out


def param_index(func: Node, name: str) -> tuple[int, str] | None:
    """(positional index, key) when `name` is a parameter of `func`; key is set for `({ name })` destructuring."""
    for i, p in enumerate(params_of(func)):
        if p.type == "assignment_pattern":
            p = p.child_by_field_name("left") or p
        if p.type == "identifier" and _txt(p) == name:
            return i, ""
        if p.type == "object_pattern":
            for c in p.named_children:
                if c.type == "shorthand_property_identifier_pattern" and _txt(c) == name:
                    return i, name
                if c.type == "object_assignment_pattern":
                    left = c.child_by_field_name("left")
                    if left is not None and _txt(left) == name:
                        return i, name
                if c.type == "pair_pattern":
                    v = c.child_by_field_name("value")
                    if v is not None and v.type == "assignment_pattern":
                        v = v.child_by_field_name("left")
                    if v is not None and v.type == "identifier" and _txt(v) == name:
                        return i, _txt(c.child_by_field_name("key"))
    return None


def sinkish_sql(text: str, db: bool) -> bool:
    """Is a resolved sink argument SQL? A full statement always; a bare keyword start only in database code."""
    if not text or len(text) < 6:
        return False
    if looks_like_sql(text, any_case=True):
        return True
    return db and bool(STATEMENT_START.match(text))


class Wrapper:
    __slots__ = ("name", "index", "key", "engine", "db", "list_marker")

    def __init__(self, name: str, index: int, key: str, engine: str, db: bool):
        self.name, self.index, self.key, self.engine, self.db = name, index, key, engine, db
        self.list_marker = ""

    def expand_list(self, res: Res) -> Res:
        """One IN-list bind for baseline's configured list size. The source expression stays intact."""
        if self.list_marker and res.text.count(self.list_marker) == 1 \
                and re.search(r"\bIN\s*\(\s*" + re.escape(self.list_marker) + r"\s*\)", res.text, re.I):
            return Res(res.text.replace(self.list_marker, "?"), dynamic=True, via_name=True)
        return res


class Ctx:
    """Everything shared across files: rules, module resolution, wrappers, constants, statistics."""

    def __init__(self, root: Path, files: list[str], rules: LangRules):
        self.root = root
        self.rules = rules
        self.resolver = Resolver(root, files)
        self.sources: dict[str, bytes] = {}
        self.parsed: dict[str, "TsFile | None"] = {}
        self.sink_rules: dict[str, tuple[str, list[int], set[str]]] = {}     # callee name -> (engine, args, options)
        self.tag_rules: dict[str, str] = {}                                    # template tag -> engine
        for s in rules.sinks:
            for name in s.names:
                if name.startswith("`"):
                    self.tag_rules[name[1:]] = s.engine
                else:
                    self.sink_rules[name] = (s.engine, s.args, s.kwargs)
        self.wrappers: dict[str, list[Wrapper]] = defaultdict(list)
        self.global_consts: dict[str, set[str]] = defaultdict(set)
        self.used_globals: set[str] = set()
        self.fragments = 0
        self.prisma_engine: dict[str, str] = {}       # directory of a schema.prisma -> engine
        self.prisma_models: set[str] = set()
        self._pkg_engine: dict[tuple[str, bool], str] = {}
        self.used_drivers: dict[str, set[str]] = defaultdict(set)
        self._find_prisma()

    # ---- files ------------------------------------------------------------------
    def file(self, rel: str) -> "TsFile | None":
        if rel not in self.parsed:
            self.parsed[rel] = None
            src = self.sources.get(rel)
            if src is None:
                src = read_bytes(self.root / rel) if rel in self.resolver.files else None
            if src is not None:
                try:
                    self.parsed[rel] = TsFile(rel, src, self)
                except Exception:       # one odd file must not stop the inventory
                    self.parsed[rel] = None
        return self.parsed[rel]

    # ---- engines ------------------------------------------------------------------
    def import_engine(self, spec: str) -> str | None:
        """Engine of an imported module ("" for a database API that names none), or None when it is not one."""
        imports = self.rules.imports
        # A scoped driver fork (or an explicit Knex dialect) names its underlying engine.
        m = re.fullmatch(r"(?:@[^/]+/|knex/lib/dialects/)(sqlite3|better-sqlite3|mysql2|postgres)(?:/.*)?", spec)
        if m:
            return imports.get(m[1])
        while spec:
            if spec in imports:
                return imports[spec]
            spec = spec.rpartition("/")[0]
        return None

    def _find_prisma(self) -> None:
        seen: set[str] = set()
        for d in sorted(self.resolver.dirs):
            pkg = self.resolver.package_json(d)
            cands = [f"{d}/schema.prisma" if d else "schema.prisma"]
            if pkg is not None or not d:
                cands += [os.path.join(d, "prisma", "schema.prisma"), os.path.join(d, "prisma", "schema"),
                          os.path.join(d, "prisma")]
                conf = (pkg or {}).get("prisma")
                if isinstance(conf, dict) and isinstance(conf.get("schema"), str):
                    cands.append(os.path.normpath(os.path.join(d, conf["schema"])))
            for c in cands:
                p = self.root / c
                paths = sorted(p.glob("**/*.prisma")) if p.is_dir() else [p] if p.is_file() else []
                for path in paths:
                    if str(path) in seen:
                        continue
                    seen.add(str(path))
                    text = read_text(path)
                    if text is None:
                        continue
                    m = re.search(r"datasource\s+\w+\s*\{[^}]*?provider\s*=\s*\"(\w+)\"", text, re.S)
                    if m:
                        self.prisma_engine[os.path.dirname(c) if p.is_file() else c] = PRISMA_PROVIDERS.get(m.group(1), "")
                    for mm in re.finditer(r"(?m)^\s*model\s+(\w+)\s*\{", text):
                        self.prisma_models.add(mm.group(1))

    def prisma_provider(self, rel: str) -> str:
        """Engine of the Prisma schema nearest to a file; the only one in the repo when there is one."""
        if not self.prisma_engine:
            return ""
        best, best_len = "", -1
        d = os.path.dirname(rel)
        for sdir, engine in self.prisma_engine.items():
            parts = sdir.split("/")
            base = "/".join(parts[: len(parts) - 1 - parts[::-1].index("prisma")]) if "prisma" in parts else os.path.dirname(sdir)
            if (d == base or d.startswith(base + "/") or not base) and len(base) > best_len:
                best, best_len = engine, len(base)
        if best_len >= 0:
            return best
        engines = set(self.prisma_engine.values())
        return next(iter(engines)) if len(engines) == 1 else ""

    def package_engine(self, rel: str, relational: bool = False) -> str:
        """The one engine the nearest package depends on, when a file's own imports name none. With
        `relational` (the file uses TypeORM, Knex, Kysely, Drizzle or Sequelize, none of which speaks
        ClickHouse) a ClickHouse client beside one relational driver does not make it ambiguous."""
        near = self.resolver.nearest_package(rel)
        if near is None:
            return ""
        d, pkg = near
        got = self._pkg_engine.get((d, relational))
        if got is None:
            engines: set[str] = set()
            for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                deps = pkg.get(key)
                for dep in (deps if isinstance(deps, dict) else {}):
                    e = self.import_engine(dep)
                    if e == "prisma":
                        e = self.prisma_provider(os.path.join(d, "x"))
                    if e:
                        engines.add(e)
            if relational:
                engines.discard("clickhouse")
            if len(engines) > 1 and len(self.used_drivers[d]) == 1 and self.used_drivers[d] <= engines:
                engines = self.used_drivers[d]
            got = next(iter(engines)) if len(engines) == 1 else ""
            self._pkg_engine[(d, relational)] = got
        return got


class TsFile:
    def __init__(self, rel: str, src: bytes, ctx: Ctx):
        self.rel = rel
        self.src = src
        self.ctx = ctx
        self.lang = language_for(rel)
        self.tree = Parser(self.lang).parse(src)
        self.root = self.tree.root_node
        self.test = is_ts_test(rel)
        caps = QueryCursor(SCAN[id(self.lang)]).captures(self.root)
        self.calls: list[Node] = caps.get("call", [])
        self.strings: list[Node] = caps.get("str", [])
        self.imports: dict[str, tuple[str, str]] = {}      # local name -> (module specifier, imported name or "*" / "default")
        self.modules: set[str] = set()
        self.funcs: dict[str, Node] = {}
        self.consumed: set[int] = set()
        self._resolving: set[int] = set()
        self._scope_cache: dict[int, dict[str, list[Node]]] = {}
        self._funcs_done = False
        self._engine: str | None = None
        self.has_db = False
        self._index(caps.get("imp", []))

    # ---- indexing -------------------------------------------------------------------
    def _index(self, import_nodes: list[Node]) -> None:
        for n in import_nodes:
            source = n.child_by_field_name("source")
            if source is None:
                continue
            spec = decode_string(source)
            self.modules.add(spec)
            for c in n.named_children:
                if c.type != "import_clause":
                    continue
                for part in c.named_children:
                    if part.type == "identifier":
                        self.imports[_txt(part)] = (spec, "default")
                    elif part.type == "namespace_import":
                        ident = next((x for x in part.named_children if x.type == "identifier"), None)
                        if ident is not None:
                            self.imports[_txt(ident)] = (spec, "*")
                    elif part.type == "named_imports":
                        for spec_node in part.named_children:
                            if spec_node.type != "import_specifier":
                                continue
                            name = spec_node.child_by_field_name("name")
                            alias = spec_node.child_by_field_name("alias")
                            if name is not None:
                                self.imports[_txt(alias or name)] = (spec, _txt(name))
        # const x = require("y"), const { a, b: c } = require("y")
        for call in self.calls:
            fn = call.child_by_field_name("function")
            if fn is None or fn.type != "identifier" or fn.text != b"require":
                continue
            args = call_args(call)
            if len(args) != 1 or args[0].type != "string":
                continue
            spec = decode_string(args[0])
            self.modules.add(spec)
            decl = call.parent
            if decl is None or decl.type != "variable_declarator":
                continue
            name = decl.child_by_field_name("name")
            if name is None:
                continue
            if name.type == "identifier":
                self.imports[_txt(name)] = (spec, "*")
            elif name.type == "object_pattern":
                for c in name.named_children:
                    if c.type == "shorthand_property_identifier_pattern":
                        self.imports[_txt(c)] = (spec, _txt(c))
                    elif c.type == "pair_pattern":
                        v = c.child_by_field_name("value")
                        if v is not None and v.type == "identifier":
                            self.imports[_txt(v)] = (spec, _txt(c.child_by_field_name("key")))
        engines = set()
        self.generic_db = False
        for spec in self.modules:
            e = self.ctx.import_engine(spec)
            if e is None:
                continue
            self.has_db = True
            self.generic_db = self.generic_db or e == ""
            if e == "prisma":
                e = self.ctx.prisma_provider(self.rel)
            if e:
                engines.add(e)
        self._import_engines = engines

    def file_engine(self) -> str:
        if self._engine is None:
            engines = self._import_engines
            self._engine = next(iter(engines)) if len(engines) == 1 else "" if engines else \
                self.ctx.package_engine(self.rel, relational=self.generic_db)
        return self._engine

    def _index_funcs(self) -> None:
        if self._funcs_done:
            return
        self._funcs_done = True
        for n in _walk(self.root):
            if n.type in FUNC_TYPES:
                name = func_name(n)
                if name:
                    self.funcs.setdefault(name, n)

    def _assigns(self, scope: Node) -> dict[str, list[Node]]:
        """Assignments to plain names directly in a function body (or at module level), in source order."""
        cached = self._scope_cache.get(scope.id)
        if cached is None:
            cached = defaultdict(list)
            body = scope.child_by_field_name("body") or scope
            for n in _walk(body, stop=FUNC_TYPES):
                if n.type == "variable_declarator":
                    name = n.child_by_field_name("name")
                    if name is not None and name.type == "identifier" and n.child_by_field_name("value") is not None:
                        cached[_txt(name)].append(n)
                elif n.type in ("assignment_expression", "augmented_assignment_expression"):
                    left = n.child_by_field_name("left")
                    if left is not None and left.type == "identifier":
                        cached[_txt(left)].append(n)
            self._scope_cache[scope.id] = cached
        return cached

    @staticmethod
    def _enclosing(node: Node, types: tuple[str, ...]) -> Node | None:
        n = node.parent
        while n is not None:
            if n.type in types:
                return n
            n = n.parent
        return None

    def _scopes(self, node: Node):
        """Enclosing functions, innermost first."""
        n = node.parent
        while n is not None:
            if n.type in FUNC_TYPES:
                yield n
            n = n.parent

    # ---- resolution -------------------------------------------------------------------
    def resolve(self, node: Node | None, at: Node | None, depth: int = 0) -> Res | None:
        """Resolve an expression to SQL text. `at` is the call it feeds, used to pick the assignments
        that precede it. Returns None when nothing is known."""
        node = _unwrap(node)
        if node is None or depth > MAX_DEPTH:
            return None
        t = node.type
        if t == "string":
            return Res(decode_string(node))
        if t == "template_string":
            return self._template(node, at, depth, tagged=False)
        if t == "number" and depth > 0:         # `${EVENT_TYPE.pageView}` where the constant is a number
            return Res(_txt(node))
        if t == "binary_expression":
            op = _txt(node.child_by_field_name("operator"))
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if op == "+":
                l, r = self.resolve(left, at, depth), self.resolve(right, at, depth)
                if l is None and r is None:
                    return None
                return _join([l or _ph(left), r or _ph(right)])
            if op in ("||", "??"):
                for side in (left, right):
                    r = self.resolve(side, at, depth)
                    if r is not None and len(r.text) > 8:
                        return r.dyn()
            return None
        if t in ("identifier", "shorthand_property_identifier"):
            return self._name(node, at, depth)
        if t == "member_expression":
            return self._member(node, at, depth)
        if t == "ternary_expression":
            for key in ("consequence", "alternative"):
                r = self.resolve(node.child_by_field_name(key), at, depth)
                if r is not None and len(r.text) > 8:
                    return r.dyn()
            return None
        if t == "call_expression":
            return self._call(node, at, depth)
        return None

    def _template(self, node: Node, at: Node | None, depth: int, tagged: bool) -> Res:
        parts: list[Res] = []
        for c in node.children:
            if c.type == "string_fragment":
                parts.append(Res(_txt(c)))
            elif c.type == "escape_sequence":
                parts.append(Res(_unescape(_txt(c))))
            elif c.type == "template_substitution":
                expr = _unwrap(c.named_children[0]) if c.named_children else None
                if expr is None:
                    parts.append(_ph(c))
                    continue
                r = None
                # `${cond ? "AND x = 1" : ""}` stays a run-time part: which arm runs is not known here
                if expr.type in ("identifier", "member_expression", "call_expression", "template_string", "string",
                                 "binary_expression"):
                    r = self.resolve(expr, at, depth + 1)
                if r is not None and tagged and not r.frag:
                    r = None            # a value bound as a parameter, not text
                parts.append(r.named() if r is not None and expr.type in ("identifier", "member_expression")
                             else r if r is not None else _ph(expr))
        return _join(parts) if parts else Res("")

    def _decl(self, name: str, anchor: Node | None) -> tuple[Node, list[Node], bool] | None:
        """(last plain assignment, the `+=` after it, branched) for a local or module-level name."""
        scopes = list(self._scopes(anchor)) if anchor is not None else []
        for func in scopes:
            assigns = [a for a in self._assigns(func).get(name, ()) if a.end_byte <= anchor.start_byte]
            if assigns:
                last = max((i for i, a in enumerate(assigns) if a.type != "augmented_assignment_expression"), default=None)
                if last is None:
                    return None
                return assigns[last], assigns[last + 1:], last > 0
            if param_index(func, name) is not None:
                return None
        assigns = self._assigns(self.root).get(name)
        if assigns:
            if anchor is not None and not scopes:
                before = [a for a in assigns if a.end_byte <= anchor.start_byte]
                assigns = before or assigns[:1]
            last = max((i for i, a in enumerate(assigns) if a.type != "augmented_assignment_expression"), default=None)
            if last is not None:
                return assigns[last], assigns[last + 1:] if not scopes else [], last > 0
        return None

    @staticmethod
    def _value(assign: Node) -> Node | None:
        return assign.child_by_field_name("value" if assign.type == "variable_declarator" else "right")

    def _name(self, node: Node, at: Node | None, depth: int) -> Res | None:
        name = _txt(node)
        anchor = at or node
        if name == "undefined":
            return None
        for func in self._scopes(anchor):
            if self._assigns(func).get(name):
                break
            if param_index(func, name) is not None:
                return None
        decl = self._decl(name, anchor)
        if decl is not None:
            first, later, branched = decl
            if first.id in self._resolving:
                return None
            self._resolving.add(first.id)
            try:
                base = self.resolve(self._value(first), first, depth + 1)
                if base is None:
                    return None
                parts = [base]
                for a in later:
                    if _txt(a.child_by_field_name("operator")) == "+=":
                        right = a.child_by_field_name("right")
                        parts.append(self.resolve(right, a, depth + 1) or _ph(right))
                r = _join(parts)
                for a in [first] + later:
                    self._consume(a)
                return Res(r.text, r.dynamic or branched, True, r.frag)
            finally:
                self._resolving.discard(first.id)
        imported = self._imported(name, depth)
        if imported is not None:
            return imported
        return self._global(name)

    def _imported(self, name: str, depth: int) -> Res | None:
        imp = self.imports.get(name)
        if imp is None or imp[1] == "*":
            return None
        target = self.ctx.resolver.resolve(self.rel, imp[0])
        if target is None:
            return None
        r = self.ctx.exported_value(target, imp[1], depth + 1)
        if r is not None and r.text:
            self.ctx.used_globals.add(r.text)
            return r.named()
        return None

    def export_value(self, name: str, depth: int) -> Res | None:
        """Value of a module-level name of this file, for a file that imports it."""
        decl = self._decl(name, None)
        if decl is None:
            return None
        first, later, branched = decl
        if first.id in self._resolving or depth > MAX_DEPTH:
            return None
        self._resolving.add(first.id)
        try:
            r = self.resolve(self._value(first), first, depth + 1)
        finally:
            self._resolving.discard(first.id)
        return r.dyn() if r is not None and branched else r

    def _global(self, name: str) -> Res | None:
        if not CONST_NAME.match(name):
            return None
        values = self.ctx.global_consts.get(name)
        if values and len(values) == 1:
            value = next(iter(values))
            self.ctx.used_globals.add(value)
            return Res(value, False, True)
        return None

    def _object_node(self, name: str, anchor: Node | None, depth: int) -> tuple["TsFile", Node] | None:
        """The object literal a name is bound to, here or in the file it is imported from."""
        decl = self._decl(name, anchor)
        if decl is not None:
            value = _unwrap(self._value(decl[0]))
            if value is not None and value.type == "call_expression" and len(call_args(value)) == 1 and \
                    _txt(value.child_by_field_name("function")) in ("Object.freeze", "Object.seal"):
                value = _unwrap(call_args(value)[0])        # const STATES = Object.freeze({ active: "active" })
            if value is not None and value.type == "object":
                return self, value
            return None
        imp = self.imports.get(name)
        if imp is None or depth > 3:
            return None
        if imp[1] == "*":
            return None
        hit = self.ctx.declaring(self.ctx.resolver.resolve(self.rel, imp[0]), imp[1])
        other = self.ctx.file(hit[0]) if hit is not None else None
        if other is None or other is self:
            return None
        return other._object_node(hit[1], None, depth + 1)

    def _member(self, node: Node, at: Node | None, depth: int) -> Res | None:
        obj = _unwrap(node.child_by_field_name("object"))
        prop = _txt(node.child_by_field_name("property"))
        if obj is None or not prop:
            return None
        if obj.type == "identifier":
            oname = _txt(obj)
            hit = self._object_node(oname, at or node, depth)
            if hit is not None:
                owner, literal = hit
                value = object_pairs(literal).get(prop)
                if value is not None and value.id not in owner._resolving:
                    owner._resolving.add(value.id)
                    try:
                        r = owner.resolve(value, value, depth + 1)
                    finally:
                        owner._resolving.discard(value.id)
                    if r is not None:
                        if owner is self:
                            self._consume(value)
                        elif r.text:
                            self.ctx.used_globals.add(r.text)
                        return r.named()
                return None
            if prop in SQL_PROPS:           # const q = chSql`SELECT ...`; client.query({ query: q.sql, query_params: q.params })
                r = self._name(obj, at, depth + 1)
                if r is not None and (r.frag or looks_like_sql(r.text, any_case=True)):
                    return r
            imp = self.imports.get(oname)
            if imp is not None and imp[1] == "*":           # import * as queries from "./queries"
                target = self.ctx.resolver.resolve(self.rel, imp[0])
                if target is not None:
                    r = self.ctx.exported_value(target, prop, depth + 1)
                    if r is not None and r.text:
                        self.ctx.used_globals.add(r.text)
                        return r.named()
                return None
        if obj.type == "this" or (obj.type == "identifier" and _txt(obj)[:1].isupper()):
            cls = self._enclosing(node, CLASS_TYPES) if obj.type == "this" else self._class_named(_txt(obj))
            body = cls.child_by_field_name("body") if cls is not None else None
            for member in (body.named_children if body is not None else ()):
                if member.type == "public_field_definition" and _txt(member.child_by_field_name("name")) == prop:
                    value = member.child_by_field_name("value")
                    if value is not None and value.id not in self._resolving:
                        self._resolving.add(value.id)
                        try:
                            r = self.resolve(value, value, depth + 1)
                        finally:
                            self._resolving.discard(value.id)
                        if r is not None:
                            self._consume(value)
                            return r.named()
        return self._global(prop)

    def _class_named(self, name: str) -> Node | None:
        for n in self.root.named_children:
            decl = n.child_by_field_name("declaration") if n.type == "export_statement" else n
            if decl is not None and decl.type in CLASS_TYPES and _txt(decl.child_by_field_name("name")) == name:
                return decl
        return None

    def _call(self, node: Node, at: Node | None, depth: int) -> Res | None:
        fn = node.child_by_field_name("function")
        args_node = node.child_by_field_name("arguments")
        name, recv, _ = callee(fn)
        if args_node is None:
            return None
        if args_node.type == "template_string":             # a tagged template
            if name in NON_SQL_TAGS or (recv is not None and _txt(recv).split(".")[0] in NON_SQL_TAGS):
                return None
            if name in PASS_TAGS and name not in self.ctx.tag_rules or (name == "raw" and _txt(recv) == "String"):
                return self._template(args_node, at, depth, tagged=False)
            r = self._template(args_node, at, depth, tagged=True)
            return Res(r.text, r.dynamic, r.via_name, True)
        args = call_args(node)
        fn_node = _unwrap(fn)
        if fn_node is not None and fn_node.type == "member_expression" and recv is not None:
            if name in STRING_METHODS or name in REWRITE_METHODS:
                base = self.resolve(recv, at, depth)
                if base is not None:
                    if name == "concat":
                        return _join([base] + [self.resolve(a, at, depth + 1) or _ph(a) for a in args])
                    return base.dyn() if name in REWRITE_METHODS else base
                if name in REWRITE_METHODS and name not in ("format", "append"):
                    return None
            if name == "join" and _unwrap(recv) is not None and _unwrap(recv).type == "array":
                sep = self.resolve(args[0], at, depth + 1) if args else Res(",")
                items = [self.resolve(e, at, depth + 1) or _ph(e) for e in _unwrap(recv).named_children if e.type != "comment"]
                if sep is not None and items and any(not i.text.startswith("«") for i in items):
                    out: list[Res] = []
                    for i, item in enumerate(items):
                        if i:
                            out.append(sep)
                        out.append(item)
                    return _join(out)
                return None
            # inside a tagged template: raw text, identifiers, lists
            if name in RAW_FUNCS and len(args) >= 1:
                inner = self.resolve(args[0], at, depth + 1)
                r = inner if inner is not None else _ph(args[0])
                return Res(r.text, r.dynamic, r.via_name, True)
            if name in IDENT_FUNCS and args:
                parts = []
                for a in (args[0].named_children if args[0].type == "array" else args):
                    r = self.resolve(a, at, depth + 1) if a.type in ("string", "template_string", "identifier", "member_expression") else None
                    parts.append(r.text if r is not None and re.fullmatch(r"[\w.$\"]+", r.text) else _ph(a).text)
                return Res(".".join(parts), any("«" in p for p in parts), False, True)
            if name in JOIN_FUNCS and _txt(recv).split(".")[-1] in ("sql", "Prisma", "SQL", "db", "knex", "eb"):
                if name == "empty":
                    return Res("", False, False, True)
                r = _ph(node)
                return Res(r.text, True, False, True)
        if fn_node is not None and fn_node.type == "identifier" and name in self.ctx.tag_rules:
            # postgres.js helpers: sql("table"), sql(columns), sql(rows, "a", "b")
            if len(args) == 1 and args[0].type == "string" and re.fullmatch(r"[\w.$]+", decode_string(args[0])):
                return Res(decode_string(args[0]), False, False, True)
            r = _ph(node)
            return Res(r.text, True, False, True)
        # a helper that returns the SQL: here, or in the file it is imported from
        target = self._find_func(fn_node, name)
        if target is not None:
            owner, func = target
            if func.id not in owner._resolving:
                owner._resolving.add(func.id)
                try:
                    r = owner._func_return(func, depth + 1)
                finally:
                    owner._resolving.discard(func.id)
                if r is not None:
                    if owner is not self and r.text:
                        self.ctx.used_globals.add(r.text)
                    return Res(r.text, True, True, r.frag)
        # dedent("..."), format("..."): unwrap a single SQL argument
        if len(args) == 1:
            inner = self.resolve(args[0], at, depth + 1)
            if inner is not None and looks_like_sql(inner.text, any_case=True):
                return inner
        return None

    def _find_func(self, fn: Node | None, name: str) -> tuple["TsFile", Node] | None:
        if fn is None or not name:
            return None
        if fn.type == "member_expression":
            obj = _unwrap(fn.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                imp = self.imports.get(_txt(obj))
                if imp is not None and imp[1] == "*":           # import * as plans from "./plans"; plans.fetchJobs(schema)
                    hit = self.ctx.declaring(self.ctx.resolver.resolve(self.rel, imp[0]), name)
                    other = self.ctx.file(hit[0]) if hit is not None else None
                    func = other.funcs.get(hit[1]) if other is not None else None
                    return (other, func) if func is not None else None
                literal = self._object_node(_txt(obj), fn, 0)   # const queries = { byId: (id) => `SELECT ...` }
                if literal is not None:
                    value = _unwrap(object_pairs(literal[1]).get(name))
                    if value is not None and value.type in FUNC_TYPES:
                        return literal[0], value
                    for m in literal[1].named_children:
                        if m.type == "method_definition" and _txt(m.child_by_field_name("name")) == name:
                            return literal[0], m
                return None
            if obj is None or obj.type != "this":
                return None
        elif fn.type != "identifier":
            return None
        self._index_funcs()
        func = self.funcs.get(name)
        if func is not None:
            return self, func
        imp = self.imports.get(name) if fn.type == "identifier" else None
        if imp is None or imp[1] == "*":
            return None
        hit = self.ctx.declaring(self.ctx.resolver.resolve(self.rel, imp[0]), imp[1])
        other = self.ctx.file(hit[0]) if hit is not None else None
        if other is None or other is self:
            return None
        func = other.funcs.get(hit[1])
        return (other, func) if func is not None else None

    def _func_return(self, func: Node, depth: int) -> Res | None:
        if depth > MAX_DEPTH:
            return None
        body = func.child_by_field_name("body")
        if body is None:
            return None
        if body.type != "statement_block":          # arrow function with an expression body
            r = self.resolve(body, body, depth)
            return r if r is not None and (r.frag or sinkish_sql(r.text, True) or SQL_INSIDE.search(r.text)) else None
        found = []
        for n in _walk(body, stop=FUNC_TYPES):
            if n.type == "return_statement" and n.named_children:
                r = self.resolve(n.named_children[0], n, depth)
                if r is not None and (r.frag or sinkish_sql(r.text, True) or SQL_INSIDE.search(r.text)):
                    found.append(r)
        return found[-1] if found else None

    def _consume(self, node: Node) -> None:
        if node.type in STRING_TYPES:
            self.consumed.add(node.id)
        for s in _walk(node):
            if s.type in STRING_TYPES:
                self.consumed.add(s.id)

    # ---- call sites -------------------------------------------------------------------
    def symbol(self, node: Node) -> str:
        """Enclosing named scopes: `Class.method`, `fn`, `const x = () =>` as x, `{ key: () => }` as key."""
        names: list[str] = []
        pending = False
        n = node.parent
        while n is not None:
            t = n.type
            if t in ("function_declaration", "generator_function_declaration", "method_definition"):
                nm = _txt(n.child_by_field_name("name"))
                if nm:
                    names.append(nm)
                pending = t == "method_definition"       # a method of an object literal: `const repo = { find() {} }`
            elif t in INLINE_FUNCS:
                pending = True
            elif t in CLASS_TYPES:
                nm = _txt(n.child_by_field_name("name"))
                if nm:
                    names.append(nm)
                pending = False
            elif pending and t == "pair":
                nm = _txt(n.child_by_field_name("key")).strip("'\"`")
                if nm:
                    names.append(nm)
            elif pending and t in ("variable_declarator", "public_field_definition"):
                nm = n.child_by_field_name("name")
                if nm is not None and nm.type in ("identifier", "property_identifier", "private_property_identifier"):
                    names.append(_txt(nm))
                pending = False
            elif pending and t == "assignment_expression":
                left = n.child_by_field_name("left")
                if left is not None and left.type in ("member_expression", "identifier"):
                    names.append(_txt(left).removeprefix("module.exports.").removeprefix("exports.").removeprefix("this."))
                pending = False
            elif pending and t == "export_statement" and any(c.type == "default" for c in n.children):
                names.append("default")
                pending = False
            elif t in ("expression_statement", "lexical_declaration", "variable_declaration", "return_statement"):
                if pending and t == "return_statement":
                    pass
                elif t != "return_statement":
                    pending = False
            n = n.parent
        return ".".join(reversed(names))

    def in_loop(self, node: Node) -> bool:
        """Inside a loop of the same function: for / for-of / while, or a callback of map / forEach /
        Promise.all(xs.map(...)). An inline callback does not end the function; a named function does."""
        n = node.parent
        child = node
        while n is not None:
            t = n.type
            if t in LOOP_TYPES:
                body = n.child_by_field_name("body")
                if body is None or (body.start_byte <= child.start_byte and child.end_byte <= body.end_byte):
                    return True
            elif t in ("function_declaration", "generator_function_declaration", "method_definition", "program") or t in CLASS_TYPES:
                return False
            elif t in INLINE_FUNCS:
                p = n.parent
                while p is not None and p.type in UNWRAP_TYPES:
                    p = p.parent
                if p is None or p.type != "arguments" or p.parent is None or p.parent.type != "call_expression":
                    return False        # a function bound to a name: its own function
                name, _, _ = callee(p.parent.child_by_field_name("function"))
                if name in LOOP_METHODS:
                    return True
            child = n
            n = n.parent
        return False

    def _param_root(self, arg: Node | None, at: Node, depth: int = 0) -> tuple[Node, int, str] | None:
        """(function, positional index, key) when `arg` is a parameter of an enclosing function, also through
        `const q = param.replace(...)`, `opts.query` and `` `${param}` ``."""
        arg = _unwrap(arg)
        if arg is None or depth > 4:
            return None
        t = arg.type
        if t in ("identifier", "shorthand_property_identifier"):
            name = _txt(arg)
            for func in self._scopes(at):
                assigns = [a for a in self._assigns(func).get(name, ()) if a.end_byte <= at.start_byte]
                plain = [a for a in assigns if a.type != "augmented_assignment_expression"]
                if plain:
                    return self._param_root(self._value(plain[-1]), plain[-1], depth + 1)
                hit = param_index(func, name)
                if hit is not None:
                    return func, hit[0], hit[1]
            return None
        if t == "member_expression":
            obj = _unwrap(arg.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                for func in self._scopes(at):
                    if self._assigns(func).get(_txt(obj)):
                        return None
                    hit = param_index(func, _txt(obj))
                    if hit is not None and not hit[1]:
                        return func, hit[0], _txt(arg.child_by_field_name("property"))
            return None
        if t == "call_expression":
            name, recv, _ = callee(arg.child_by_field_name("function"))
            if recv is not None and (name in STRING_METHODS or name in REWRITE_METHODS):
                return self._param_root(recv, at, depth + 1)
            args = call_args(arg)
            if recv is None and 1 <= len(args) <= 2:
                return self._param_root(args[0], at, depth + 1)
            return None
        if t == "template_string":
            subs = [c for c in arg.children if c.type == "template_substitution"]
            text = "".join(_txt(c) for c in arg.children if c.type == "string_fragment").strip()
            if len(subs) == 1 and len(text) < 40 and subs[0].named_children:
                return self._param_root(subs[0].named_children[0], at, depth + 1)
            for sub in subs[:8]:                # `select count(*) from (${query}) t`: the parameter named like SQL
                inner = _unwrap(sub.named_children[0]) if sub.named_children else None
                if inner is not None and inner.type == "identifier" and SQLISH_NAME.search(_txt(inner)):
                    root = self._param_root(inner, at, depth + 1)
                    if root is not None:
                        return root
            return None
        if t == "binary_expression" and _txt(arg.child_by_field_name("operator")) == "+":
            return self._param_root(arg.child_by_field_name("left"), at, depth + 1)
        if t == "ternary_expression":
            for key in ("consequence", "alternative"):
                root = self._param_root(arg.child_by_field_name(key), at, depth + 1)
                if root is not None:
                    return root
        return None

    def _alternatives(self, node: Node | None, at: Node, depth: int = 0) -> list[Res]:
        """Every statement an argument may hold: both arms of `a ? x : y`, each branch that assigns the variable."""
        node = _unwrap(node)
        if node is None or depth > 3:
            return []
        if node.type == "ternary_expression":
            out: list[Res] = []
            for key in ("consequence", "alternative"):
                out += self._alternatives(node.child_by_field_name(key), at, depth + 1)
            return [r.dyn() for r in out]
        if node.type == "member_expression" and _txt(node.child_by_field_name("property")) in SQL_PROPS:
            obj = _unwrap(node.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                node = obj                  # compiled.sql: the alternatives of `compiled`
        if node.type in ("identifier", "shorthand_property_identifier"):
            name = _txt(node)
            for func in self._scopes(at):
                assigns = [a for a in self._assigns(func).get(name, ()) if a.end_byte <= at.start_byte]
                plain = [a for a in assigns if a.type != "augmented_assignment_expression"]
                if not assigns:
                    if param_index(func, name) is not None:
                        break
                    continue
                value = _unwrap(self._value(plain[-1])) if plain else None
                if len(plain) > 1 or (value is not None and value.type == "ternary_expression"):
                    out = []
                    for a in plain:
                        if a.id in self._resolving:
                            continue
                        self._resolving.add(a.id)
                        try:
                            out += self._alternatives(self._value(a), a, depth + 1)
                        finally:
                            self._resolving.discard(a.id)
                    return [r.dyn().named() for r in out]
                break
        r = self.resolve(node, at, 0)
        return [r] if r is not None else []

    def _candidates(self, call: Node, name: str, recv: Node | None, spread: bool = False):
        """[(argument node, engine, sure, wrapper, keys)] that may hold the SQL of this call. With `spread`,
        an options object passed on as `{ ...opts }` is a candidate too: `keys` are the keys it may carry."""
        args = call_args(call)
        if not args:
            return []
        out = []
        rule = self.ctx.sink_rules.get(name)
        if rule is not None:
            engine, indexes, options = rule
            weak = "weak" in options
            for i in indexes:
                if i >= len(args):
                    continue
                arg = _unwrap(args[i])
                if arg is None:
                    continue
                if arg.type == "object":
                    pairs = object_pairs(arg)
                    if "insert-table" in options:
                        if "table" in pairs and "values" in pairs:
                            out.append((arg, engine, True, "insert", ()))
                        continue
                    keys = sorted(k for k in options if k not in RULE_OPTIONS)
                    hit = next((pairs[k] for k in keys if k in pairs), None)
                    if hit is None:
                        if spread:
                            out.extend((sp, engine, not weak, "", tuple(keys)) for sp in object_spreads(arg))
                        continue
                    if not engine and (pairs.keys() & {"query_params", "clickhouse_settings", "format"}):
                        engine = "clickhouse"
                    out.append((hit, engine, not weak, "", ()))
                elif "insert-table" not in options:
                    out.append((arg, engine, not weak, "", ()))
        for w in self.ctx.wrappers.get(name, ()):
            if w.index >= len(args):
                continue
            arg = _unwrap(args[w.index])
            if arg is None:
                continue
            if w.key:
                if arg.type != "object":
                    continue
                hit = object_pairs(arg).get(w.key)
                if hit is not None:
                    out.append((hit, w.engine, True, w, ()))
                elif spread:
                    out.extend((sp, w.engine, True, w, (w.key,)) for sp in object_spreads(arg))
            elif arg.type != "object":
                out.append((arg, w.engine, True, w, ()))
        return out

    def _db_receiver(self, recv: Node | None) -> bool:
        recv = _unwrap(recv)
        if recv is None or recv.type not in ("identifier", "member_expression", "this", "call_expression"):
            return False
        return bool(RECEIVER.search(_txt(recv)[-60:]))

    def wrappers(self, names: set[str] | None) -> list[Wrapper]:
        """Functions in this file that pass one of their own parameters to a sink (or to a wrapper in `names`)."""
        out = []
        for call in self.calls:
            args_node = call.child_by_field_name("arguments")
            if args_node is None or args_node.type != "arguments":
                continue
            name, recv, _ = callee(call.child_by_field_name("function"))
            if not name or (names is not None and name not in names):
                continue
            if names is None and name not in self.ctx.sink_rules:
                continue
            for arg, engine, sure, via, keys in self._candidates(call, name, recv, spread=True):
                if via == "insert":
                    continue
                root = self._param_root(arg, call)
                if root is None:
                    continue
                func, index, key = root
                if keys:                        # f(opts) { sink({ ...opts }) }: opts carries the SQL under the sink's key
                    if key:
                        continue
                    fname = func_name(func)
                    db = self.has_db or (isinstance(via, Wrapper) and via.db) or self._db_receiver(recv)
                    if fname and fname not in NOT_WRAPPER_NAMES and len(fname) >= 3 and fname not in self.ctx.sink_rules \
                            and (db or isinstance(via, Wrapper)):
                        out.extend(Wrapper(fname, index, k, engine or self.file_engine(), db) for k in keys)
                    continue
                fname = func_name(func)
                label = key or _txt(params_of(func)[index]) if index < len(params_of(func)) else key
                named = bool(SQLISH_NAME.search(label[:60]))
                db = self.has_db or (isinstance(via, Wrapper) and via.db) or self._db_receiver(recv)
                if not fname or fname in NOT_WRAPPER_NAMES or len(fname) < 3 or fname in self.ctx.sink_rules:
                    continue
                if not (named and (db or sure)) and not (engine and db and sure):
                    continue
                wrapper = Wrapper(fname, index, key, engine or self.file_engine(), db)
                if not key and b".replace" in self.src:
                    wrapper.list_marker = self._list_marker(arg, call)
                out.append(wrapper)
        return out

    def const_value(self, node: Node, at: Node) -> Node | None:
        """Unwrap one const alias. Mutable or multiply assigned names are not fixed SQL fragments."""
        node = _unwrap(node)
        if node is None or node.type != "identifier":
            return node
        decl = self._decl(_txt(node), at)
        if not decl or decl[1] or decl[2] or _txt(decl[0].parent.child_by_field_name("kind")) != "const":
            return None
        return _unwrap(self._value(decl[0]))

    def _list_marker(self, arg: Node, call: Node) -> str:
        """Recognise a wrapper replacing a custom list marker with comma-joined bind placeholders.
        Require the replacement itself to reach the sink. A join of actual values is not a bind."""
        rewrite = self.const_value(arg, call)
        if rewrite is None or rewrite.type != "call_expression":
            return ""
        name, recv, _ = callee(rewrite.child_by_field_name("function"))
        args = call_args(rewrite)
        if name != "replace" or recv is None or recv.type != "identifier" or len(args) != 2:
            return ""
        token = _txt(args[0])
        if re.fullmatch(r"/(?:\\\?){2,8}/g?", token):
            marker = "?" * token.count("?")
        elif args[0].type == "string" and re.fullmatch(r"\?{2,8}", decode_string(args[0])):
            marker = decode_string(args[0])
        else:
            return ""
        replacement = self.const_value(args[1], rewrite)
        if replacement is None or replacement.end_byte - replacement.start_byte > 300:
            return ""
        pattern = (r"""\w+\.map\(\s*\(\s*\)\s*=>\s*(?:['"]\?['"]|`:\w+\$\{\w+\+\+\}`)"""
                   r"""\s*\)\.join\(\s*['"], *['"]\s*\)""")
        return marker if re.fullmatch(pattern, _txt(replacement)) else ""

    def _table_choices(self, expr: Node) -> list[str]:
        """A single table slot selected by a conditional or a local zero-argument selector.
        Keep both real arms. Never multiply independent holes or interpolate a tagged bind."""
        if expr.type != "template_string" or expr.parent is None or expr.parent.type != "arguments" or MAX_ALTERNATIVES < 2:
            return []
        holes = [c for c in expr.named_children if c.type == "template_substitution"]
        if len(holes) != 1 or not holes[0].named_children:
            return []
        hole = holes[0]
        before = expr.text[1:hole.start_byte - expr.start_byte].decode("utf-8", "replace")
        after = expr.text[hole.end_byte - expr.start_byte:-1].decode("utf-8", "replace")
        if "\\" in before + after or not re.search(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+$", before, re.I) \
                or not re.match(r"(?:$|[\s,();])", after):
            return []
        choice = self.const_value(hole.named_children[0], expr)
        if choice is not None and choice.type == "call_expression":
            fn = choice.child_by_field_name("function")
            if fn is None or fn.type != "identifier" or call_args(choice) or self._decl(_txt(fn), choice) \
                    or any(param_index(scope, _txt(fn)) is not None for scope in self._scopes(choice)):
                return []
            self._index_funcs()
            func = self.funcs.get(_txt(fn))
            if func is None or func.type != "function_declaration" or params_of(func) \
                    or func.parent.type not in ("program", "export_statement") or any(c.type == "async" for c in func.children):
                return []
            body = func.child_by_field_name("body")
            statements = [s for s in body.named_children if s.type != "comment"] if body else []
            if len(statements) != 1 or statements[0].type != "return_statement" or not statements[0].named_children:
                return []
            choice = _unwrap(statements[0].named_children[0])
        if choice is None or choice.type != "ternary_expression":
            return []
        arms = [_unwrap(choice.child_by_field_name(key)) for key in ("consequence", "alternative")]
        if not all(a is not None and a.type == "string" and re.fullmatch(r"[A-Za-z_]\w*", decode_string(a)) for a in arms):
            return [before + _ph(hole.named_children[0]).text + after]
        return list(dict.fromkeys(before + decode_string(arm) + after for arm in arms))

    def _emit(self, out: list[RawSite], node: Node, sink_text: str, engine: str, res: Res | None, resolution: str,
              expr: Node, known: bool = True, kind: str = "call") -> None:
        choices = self._table_choices(expr) if res is not None and res.dynamic else []
        out.extend(RawSite(
            file=self.rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language=LANGUAGE,
            kind=kind, sink=trim(re.sub(r"\s+", "", sink_text), 80), symbol=self.symbol(node),
            sql=sql, resolution=resolution,
            expr=trim(_txt(expr)), in_loop=self.in_loop(node),
            engine_hint=(self.ctx.prisma_provider(self.rel) if engine == "prisma" else engine) or self.file_engine(),
            is_test=self.test, known_sink=known,
        ) for sql in choices or [res.text if res is not None else None])

    def sites(self) -> list[RawSite]:
        out: list[RawSite] = []
        ctx = self.ctx
        tagged: list[Node] = []
        for call in self.calls:
            args_node = call.child_by_field_name("arguments")
            if args_node is None:
                continue
            if args_node.type == "template_string":
                tagged.append(call)
                continue
            name, recv, dotted = callee(call.child_by_field_name("function"))
            if not name or (name not in ctx.sink_rules and name not in ctx.wrappers):
                continue
            if name == "raw" and _raw_fragment(call):
                continue        # `knex.raw('(select ..) as x')` handed to select()/where()/orderBy(): a piece of that statement
            db = self.has_db or self._db_receiver(recv)
            fallback = None
            for arg, engine, sure, via, _keys in self._candidates(call, name, recv):
                if via == "insert":
                    table = self.resolve(object_pairs(arg).get("table"), call, 0)
                    if not (self.has_db or self._db_receiver(recv)):
                        continue
                    name_res = table if table is not None and re.fullmatch(r"[\w.«» \"`$-]+", table.text) else _ph_text("table")
                    res = Res(f"INSERT INTO {name_res.text} FORMAT JSONEachRow", name_res.dynamic or table is None, name_res.via_name)
                    self._emit(out, call, dotted, engine, res, res.resolution, arg)
                    fallback = None
                    break
                if arg.type in ("object", "array", "number", "true", "false", "null", "arrow_function", "function_expression",
                                "undefined", "regex", "new_expression"):
                    continue
                wrapper_db = isinstance(via, Wrapper) and via.db
                res = self.resolve(arg, call, 0)
                root = self._param_root(arg, call)
                if res is not None and sinkish_sql(res.text, db or wrapper_db):
                    seen_text = {res.text}
                    if isinstance(via, Wrapper):
                        res = via.expand_list(res)
                    self._emit(out, call, dotted, engine, res, res.resolution, arg)
                    for alt in self._alternatives(arg, call)[:MAX_ALTERNATIVES]:      # the other branches
                        if alt.text not in seen_text and sinkish_sql(alt.text, db or wrapper_db):
                            seen_text.add(alt.text)
                            if isinstance(via, Wrapper):
                                alt = via.expand_list(alt)
                            self._emit(out, call, dotted, engine, alt, "template", arg)
                    self._consume(arg)
                    holder = arg
                    if arg.type == "member_expression" and _txt(arg.child_by_field_name("property")) in SQL_PROPS:
                        holder = _unwrap(arg.child_by_field_name("object")) or arg
                    for name_node in ([holder] if holder.type in ("identifier", "shorthand_property_identifier") else []):
                        for func in self._scopes(call):
                            for a in self._assigns(func).get(_txt(name_node), ()):
                                if a.end_byte <= call.start_byte:
                                    self._consume(a)
                    fallback = None
                    break
                if res is not None and res.dynamic and (db or wrapper_db) and sure and LEAD_HOLES.match(res.text) \
                        and SQL_INSIDE.search(res.text):
                    self._emit(out, call, dotted, engine, res, "template", arg)     # `${base} WHERE ...`
                    self._consume(arg)
                    fallback = None
                    break
                if res is not None and not (root is not None and res.dynamic):
                    continue        # resolved, and it is not SQL
                if fallback is not None:
                    continue
                label = _txt(arg)[:80]
                named = bool(SQLISH_NAME.search(label))
                if root is not None:
                    # a wrapper found by name (`select`, `execute`) is trusted for SQL-named arguments only
                    if (named and (db or wrapper_db or sure)) or (sure and engine and db and not isinstance(via, Wrapper)):
                        fallback = (arg, engine, "parameter")
                elif res is None and sure and named and (db or wrapper_db) and arg.type in (
                        "identifier", "member_expression", "call_expression", "shorthand_property_identifier",
                        "template_string", "binary_expression", "ternary_expression", "subscript_expression"):
                    fallback = (arg, engine, "unresolved")
            if fallback is not None:
                self._emit(out, call, dotted, fallback[1], None, fallback[2], fallback[0])

        # tagged templates that no call above took as its argument
        for call in tagged:
            tpl = call.child_by_field_name("arguments")
            if tpl.id in self.consumed:
                continue
            fn = call.child_by_field_name("function")
            name, recv, dotted = callee(fn)
            head = _txt(recv).split(".")[0].split("(")[0] if recv is not None else ""
            if name in NON_SQL_TAGS or head in NON_SQL_TAGS:
                continue
            is_tag = name in ctx.tag_rules or (_unwrap(fn) is not None and _unwrap(fn).type == "call_expression"
                                               and head in ctx.tag_rules)
            if not is_tag:
                continue            # left to the loose-string pass below
            res = self.resolve(call, call, 0)
            if res is None:
                continue
            db = self.has_db or self._db_receiver(recv) or name.startswith("$")
            # sql`(SELECT ...)` and sql`EXISTS (...)` are expressions for a query builder, not statements
            if sinkish_sql(res.text, db) and not (SUBQUERY_START.match(res.text) and not name.startswith("$")):
                engine = ctx.tag_rules.get(name) or ctx.tag_rules.get(head) or ("prisma" if head == "Prisma" else "")
                self._emit(out, call, dotted.split("<")[0], engine, res, res.resolution, tpl)
                self._consume(tpl)
            else:
                ctx.fragments += 1
        # sql<boolean>`...`: with a bare type argument the grammar reads `sql < boolean > template`
        for s in self.strings:
            if s.type != "template_string" or s.id in self.consumed:
                continue
            top = s             # sql<Row>`...`.execute(db): the template is the receiver of a call chain
            while top.parent is not None and (
                    (top.parent.type == "member_expression" and top.parent.child_by_field_name("object").id == top.id) or
                    (top.parent.type == "call_expression" and top.parent.child_by_field_name("function").id == top.id)):
                top = top.parent
            p = top.parent
            if p is None or p.type != "binary_expression" or _txt(p.child_by_field_name("operator")) != ">":
                continue
            left = p.child_by_field_name("left")
            if left is None or left.type != "binary_expression" or _txt(left.child_by_field_name("operator")) != "<":
                continue
            name, recv, dotted = callee(left.child_by_field_name("left"))
            if name not in ctx.tag_rules:
                continue
            res = self._template(s, s, 0, tagged=True)
            if sinkish_sql(res.text, self.has_db or self._db_receiver(recv)):
                self._emit(out, p, dotted, ctx.tag_rules.get(name) or "", res, res.resolution, s)
            else:
                ctx.fragments += 1
            self._consume(s)
        out.extend(self._loose_strings())
        return out

    def _loose_strings(self) -> list[RawSite]:
        """SQL strings not attached to a known sink: wrapper calls, fragments, constants."""
        out: list[RawSite] = []
        found: list[tuple[Node, Node, Res]] = []
        for s in self.strings:
            if s.id in self.consumed or s.end_byte - s.start_byte < 14:
                continue
            parent = s.parent
            if parent is None or parent.type in ("import_statement", "export_statement", "expression_statement",
                                                 "literal_type", "jsx_attribute"):
                continue
            if parent.type == "pair" and parent.child_by_field_name("key") is not None \
                    and parent.child_by_field_name("key").id == s.id:
                continue
            top = s
            if parent.type == "call_expression" and parent.child_by_field_name("arguments") is not None \
                    and parent.child_by_field_name("arguments").id == s.id:
                name, recv, _ = callee(parent.child_by_field_name("function"))
                if name in NON_SQL_TAGS or (recv is not None and _txt(recv).split(".")[0] in NON_SQL_TAGS):
                    continue
                top = parent            # a tagged template: resolved with its tag
            while top.parent is not None and (top.parent.type in UNWRAP_TYPES or (
                    top.parent.type == "binary_expression" and _txt(top.parent.child_by_field_name("operator")) == "+")):
                top = top.parent
            if top.id != s.id and top.type == "binary_expression":
                first = next((n for n in _walk(top) if n.type in STRING_TYPES), None)
                if first is None or first.id != s.id:
                    continue
            res = self.resolve(top, top, 0)
            if res is None or not looks_like_sql(res.text):
                continue
            found.append((s, top, res))
        for s, top, res in found:
            if s.id in self.consumed:
                continue        # a larger SQL string was built from this one
            # `SELECT ...`.trim(), dedent(`SELECT ...`): report the built string
            while top.parent is not None:
                p = top.parent
                if p.type == "member_expression" and p.parent is not None and p.parent.type == "call_expression" and \
                        _txt(p.child_by_field_name("property")) in STRING_METHODS | REWRITE_METHODS:
                    top = p.parent
                elif p.type in UNWRAP_TYPES:
                    top = p
                else:
                    break
            call = None
            if top.parent is not None and top.parent.type == "arguments" and top.parent.parent is not None \
                    and top.parent.parent.type == "call_expression":
                call = top.parent.parent
            sink_text = ""
            if call is not None:
                name, _, dotted = callee(call.child_by_field_name("function"))
                sink_text = dotted
                if NOT_A_SINK.search(dotted) or NOT_A_SINK.search(name):
                    continue        # a test on the text, a log line or an error message, not a query
            elif top.parent is not None and top.parent.type in ("new_expression", "throw_statement"):
                continue
            self._consume(top)
            self._emit(out, top, sink_text.split("<")[0], "", res, res.resolution, top, known=False,
                       kind="call" if call is not None else "sql_string")
        return out

    def module_constants(self) -> dict[str, str]:
        """Module-level NAME = "..." values that resolve fully."""
        out = {}
        for name in list(self._assigns(self.root)):
            if not CONST_NAME.match(name):
                continue
            r = self.export_value(name, 0)
            if r is not None and not r.dynamic and r.text and len(r.text) < CONST_VALUE_LIMIT:
                out[name] = r.text
        return out


def _ctx_exported_value(self: Ctx, rel: str, name: str, depth: int) -> Res | None:
    """Value of an exported name, following `export { x } from "./y"` and `export * from "./y"`."""
    hit = self.declaring(rel, name)
    f = self.file(hit[0]) if hit is not None else None
    if f is None or depth > MAX_DEPTH:
        return None
    return f.export_value(hit[1], depth)


_REEXPORT = re.compile(rb"export\s+(?:type\s+)?(\*(?:\s+as\s+\w+)?|\{[^}]*\})\s*from\s*['\"]([^'\"]+)['\"]")


def _ctx_declaring(self: Ctx, rel: str | None, name: str, depth: int = 0) -> tuple[str, str] | None:
    """(file, local name) that declares an exported name: this file, or the one a barrel re-exports it from."""
    f = self.file(rel) if rel is not None and depth <= 5 else None
    if f is None:
        return None
    f._index_funcs()
    if name in f.funcs or name in f._assigns(f.root):
        return rel, name
    imp = f.imports.get(name)
    if imp is not None and imp[1] != "*":           # import { x } from "./y"; export { x }
        return self.declaring(self.resolver.resolve(rel, imp[0]), imp[1], depth + 1)
    stars = []
    for m in _REEXPORT.finditer(f.src):
        what, spec = m.group(1).decode("utf-8", "replace"), m.group(2).decode("utf-8", "replace")
        if what.startswith("*"):
            if " as " not in what:
                stars.append(spec)
            continue
        for part in what.strip("{}").split(","):
            bits = part.split()
            if bits[:1] == ["type"]:
                bits = bits[1:]
            if bits and bits[-1] == name:           # `a as b` exports b, defined as a
                return self.declaring(self.resolver.resolve(rel, spec), bits[0], depth + 1)
    for spec in stars:
        hit = self.declaring(self.resolver.resolve(rel, spec), name, depth + 1)
        if hit is not None:
            return hit
    return None


Ctx.exported_value = _ctx_exported_value
Ctx.declaring = _ctx_declaring


# --------------------------------------------------------------------------------------- driver

LAST_SUMMARY: dict = {}


def summary_extras() -> dict:
    """Counts from the last `extract` call, merged into the inventory summary by discover()."""
    return dict(LAST_SUMMARY)


def _is_minified(src: bytes) -> bool:
    if len(src) < MINIFIED_MIN_BYTES:
        return False
    return len(src) / (src.count(b"\n") + 1) > MINIFIED_AVG_LINE


def _deps(ctx: Ctx, rel: str, cache: dict[str, frozenset[str]]) -> frozenset[str]:
    """Dependencies of the nearest package and of the repo root package."""
    near = ctx.resolver.nearest_package(rel)
    d = near[0] if near else ""
    got = cache.get(d)
    if got is None:
        names: set[str] = set()
        for pkg in (near[1] if near else None, ctx.resolver.package_json("")):
            for key in ("dependencies", "devDependencies", "peerDependencies"):
                deps = (pkg or {}).get(key)
                names.update(deps if isinstance(deps, dict) else ())
        got = cache[d] = frozenset(names)
    return got


DRIVER_IMPORT = re.compile(rb"""(?m)^[ \t]*(?:import\s+(?:[^;'"]{0,200}?\s+from\s+)?|(?:const|let|var)[^;\n]{1,120}?=\s*require\(\s*)["']([^"']{1,160})["']""")


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    """Index the files that can hold SQL, find wrapper functions, then find call sites and loose SQL strings."""
    ctx = Ctx(root, files, rules)
    skipped: Counter[str] = Counter()
    orm: Counter[str] = Counter()
    orm_tests: Counter[str] = Counter()
    deps_cache: dict[str, frozenset[str]] = {}
    driver_imports = set()
    from . import orm_ts             # ORM and builder calls as SQL sites (orm_ts_*.py)
    orm_scan = orm_ts.Scan(ctx, root, files)
    prisma_re = None
    if ctx.prisma_models:
        models = "|".join(sorted({re.escape(m[0].lower() + m[1:]) for m in ctx.prisma_models}, key=len, reverse=True))
        prisma_re = re.compile(rb"\.\s*(?:" + models.encode() + rb")\s*\.\s*(?:" + PRISMA_METHODS.encode() + rb")\s*\(")
    relevant: list[str] = []
    quiet: list[str] = []
    strong = sorted((n for n, (_, _, options) in ctx.sink_rules.items() if "weak" not in options and len(n) >= 5),
                    key=len, reverse=True)
    sink_re = re.compile(rb"(?:" + b"|".join(re.escape(n.encode()) for n in strong) + rb")\s*[(<`]") if strong else None
    for rel in files:
        if SKIP_PATH.search(rel):
            skipped["generated_or_build_path"] += 1
            continue
        src = read_bytes(root / rel)
        if src is None:
            skipped["too_large_or_unreadable"] += 1
            continue
        if _is_minified(src):
            skipped["minified"] += 1
            continue
        if GENERATED_HEAD.search(src[:600]):
            skipped["generated_header"] += 1
            continue
        # When several drivers are installed, prefer a single driver imported by application
        # code in this same package. Collect before asking any file for its fallback engine.
        if not is_ts_test(rel):
            for match in DRIVER_IMPORT.finditer(src):
                e = ctx.import_engine(match[1].decode(errors="replace"))
                if e and e != "prisma":
                    package = ctx.resolver.nearest_package(rel)
                    if package:
                        ctx.used_drivers[package[0]].add(e)
                        driver_imports.add((e, rel))
        # ORM and query-builder calls: counted only
        deps = _deps(ctx, rel, deps_cache)
        bucket = orm_tests if is_ts_test(rel) else orm
        orm_scan.offer(rel, src, deps)
        if prisma_re is not None:
            n = len(prisma_re.findall(src))
        elif any(p in deps for p in ORM_PACKAGES["prisma"]):
            n = len(PRISMA_GENERIC.findall(src))
        else:
            n = 0
        if n:
            bucket["prisma"] += n
        for lib, pattern in ORM_PATTERNS.items():
            if any(p in deps for p in ORM_PACKAGES[lib]):
                n = len(pattern.findall(src))
                if n:
                    bucket[lib] += n
        if RELEVANT.search(src) or (sink_re is not None and sink_re.search(src)):
            ctx.sources[rel] = src
            relevant.append(rel)
        else:
            quiet.append(rel)

    def guarded(fn, default):
        try:
            return fn()
        except Exception:   # one odd file must not stop the inventory
            return default

    # module-level string constants, for names used from a file whose import cannot be followed
    for rel in relevant:
        f = ctx.file(rel)
        if f is None:
            continue
        for name, value in guarded(f.module_constants, {}).items():
            ctx.global_consts[name].add(value)
    # wrappers, to a fixed point: a function that passes its parameter to a wrapper is a wrapper too
    names: set[str] | None = None
    for _ in range(WRAPPER_ROUNDS):
        fresh: set[str] = set()
        for rel in relevant:
            f = ctx.parsed.get(rel)
            if f is None:
                continue
            for w in guarded(lambda: f.wrappers(names), []):
                known = ctx.wrappers[w.name]
                prior = next((k for k in known if k.index == w.index and k.key == w.key), None)
                if prior is None:
                    known.append(w)
                    fresh.add(w.name)
                elif prior.list_marker != w.list_marker:
                    prior.list_marker = ""   # same name, different wrappers: no evidence which rewrites this bind
        if not fresh:
            break
        names = fresh
    # a file with no SQL text of its own can still call a wrapper with SQL built elsewhere
    if ctx.wrappers:
        distinct = sorted((n for n in ctx.wrappers if len(n) >= 5), key=len, reverse=True)
        if distinct:
            wrapper_re = re.compile(rb"\b(?:" + b"|".join(re.escape(n.encode()) for n in distinct) + rb")\s*[(<]")
            for rel in quiet:
                src = read_bytes(root / rel)
                if src is not None and wrapper_re.search(src):
                    ctx.sources[rel] = src
                    relevant.append(rel)
    for f in ctx.parsed.values():
        if f is not None:
            f.consumed.clear()
    ctx.used_globals.clear()
    ctx.fragments = 0

    out: list[RawSite] = []
    for rel in relevant:
        f = ctx.file(rel)
        if f is not None:
            out.extend(guarded(f.sites, []))
    out.extend(guarded(orm_scan.sites, []))
    LAST_SUMMARY.clear()
    LAST_SUMMARY.update(orm_scan.summary())
    LAST_SUMMARY.update({
        "_driver_imports": sorted(driver_imports),
        "orm_calls": dict(orm.most_common()),
        "orm_calls_in_tests": dict(orm_tests.most_common()),
        "typescript": {
            "files": len(files), "files_parsed": len(relevant), "files_skipped": dict(skipped.most_common()),
            "sql_fragments": ctx.fragments,
            "wrappers": sorted(ctx.wrappers),
        },
    })
    # a constant used from another file is reported at its use sites, not again at its definition
    return [s for s in out if not (s.kind == "sql_string" and s.sql in ctx.used_globals)]
