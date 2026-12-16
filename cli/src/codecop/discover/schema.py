"""Collect table definitions and engine-version evidence from any text file.

Language-agnostic on purpose: CREATE TABLE statements live in Python strings,
Rust raw strings, .sql files and test fixtures alike, so this scans raw text
instead of going through a language parser.
"""

from __future__ import annotations

import copy
import re
from dataclasses import asdict, dataclass, field

from .base import is_test_path

# A template token between the name and the column list (`CREATE TABLE logs @on_cluster (`,
# `CREATE TABLE logs {{ .OnCluster }} (`, `CREATE TABLE logs %s (`): the statement is still a definition.
_TEMPLATE_GAP = r"(?:@\w+|\{\{[^{}]*\}\}|\$\{[^{}]*\}|\{\w*\}|%s|«[^»]*»)"
CREATE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"((?:[\w`\"{}.$]|«[^»]*»|\{\{[^{}]*\}\})+)\s*(?:ON\s+CLUSTER\s+\S+\s*|" + _TEMPLATE_GAP + r"\s*)?(?:UUID\s+'[^']*'\s*)?\(",
    re.I,
)
_IDENT = r"((?:[\w`\"]+\.)?[\w`\"]+)"
# `ALTER TABLE a RENAME TO b` (Postgres, SQLite, MySQL), `RENAME TABLE a TO b` (ClickHouse, MySQL)
RENAME_TABLE = re.compile(
    rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_IDENT}\s+RENAME\s+TO\s+{_IDENT}|"
    rf"RENAME\s+TABLE\s+{_IDENT}\s+TO\s+{_IDENT}", re.I)
RENAME_COLUMN = re.compile(
    rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_IDENT}\s+RENAME\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?"
    r"[`\"]?(\w+)[`\"]?\s+TO\s+[`\"]?(\w+)[`\"]?", re.I)
# The longest column list read as one definition, in characters. A setting: `[discover] max_table_chars`.
DEFAULT_MAX_TABLE_CHARS = 2_000_000
MAX_TABLE_CHARS = DEFAULT_MAX_TABLE_CHARS
# How far past the column list the ENGINE, ORDER BY and PARTITION BY clauses are looked for, in characters.
# A setting: `[discover] max_table_tail_chars`.
DEFAULT_MAX_TABLE_TAIL_CHARS = 2500
MAX_TABLE_TAIL_CHARS = DEFAULT_MAX_TABLE_TAIL_CHARS
STRING_END = re.compile(r'"""|\'\'\'|"#|`\s*[;,)]|"\s*[;,)]\s*$|;\s*$', re.M)
# the engine name, or the template token that stands for it (`ENGINE @merge_tree`, `ENGINE = {{ .Engine }}`)
ENGINE = re.compile(r"\bENGINE\s*=?\s*(\w+|@\w+|\{\{[^{}]*\}\}|\$\{[^{}]*\}|«[^»]*»|%\(\w+\)s|\{\w+\})\s*(\([^)]*\))?", re.I)
CLAUSE = r"\b{kw}\s+(.+?)(?=\s+(?:PARTITION\s+BY|PRIMARY\s+KEY|ORDER\s+BY|SAMPLE\s+BY|TTL|SETTINGS|COMMENT)\b|$)"
# a quoted name may be a Nested subcolumn (`Events.Name`), and the quotes may be escaped inside a shell or YAML string
COLUMN = re.compile(r"^\s*\\?[`\"]?(\w+(?:\.\w+)*)\\?[`\"]?\s+((?:\w+)(?:\s*\((?:[^()]|\([^()]*\))*\))?)", re.S)
# Where the clauses after a column list stop when no `;` or string end does: a closing quote alone on its line (a
# shell `--query "..."` in a YAML or script file) or the next CREATE statement in the same text.
TAIL_END = re.compile(r"^\s*\\?[\"'`]\s*$|\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+)?"
                      r"(?:TABLE|DATABASE|VIEW|MATERIALIZED|DICTIONARY|INDEX|UNIQUE|FUNCTION)\b", re.M | re.I)
NOT_COLUMNS = {"index", "projection", "constraint", "primary", "foreign", "unique", "check", "key"}

# MySQL KEY idx (column) is an index. PostgreSQL and SQLite allow a column
# named key, including length-bearing types such as key VARCHAR(64).
KEY_INDEX = re.compile(r"^\s*KEY\s+(?:USING\b|\w+\s*(?:USING\s+\w+\s*)?\(\s*[^\s\d])", re.I)


def _is_column(part: str, match: re.Match) -> bool:
    name = match.group(1).lower()
    return (name not in NOT_COLUMNS or part.lstrip()[:1] in ('"', '`')
            or (name == "key" and not KEY_INDEX.match(part)))


@dataclass
class Table:
    name: str
    engine: str = ""             # MergeTree family name, or "" for a plain SQL table (Postgres, SQLite)
    engine_args: str = ""
    order_by: str = ""
    partition_by: str = ""
    primary_key: str = ""
    ttl: str = ""
    columns: list[dict] = field(default_factory=list)
    defined_at: list[str] = field(default_factory=list)   # file:line, every place a definition was seen
    name_basis: str = "sql"      # sql | constant | file_name | unresolved (the name is built at run time)
    test_only: bool = False      # every definition seen lives in test code or fixtures: never preferred
    renamed_from: list[str] = field(default_factory=list)   # earlier names, when a later statement renamed it
    # secondary indexes the repository creates: {name, columns, unique, where?, include?, method?, at?}. Columns are
    # names; an index on an expression keeps its text in `expr` and no columns.
    indexes: list[dict] = field(default_factory=list)
    # the dialect the column types are written for when they were translated (ent's schema.go: postgres), else ""
    types_for: str = ""
    added_columns: list[str] = field(default_factory=list)  # file:line of each ALTER TABLE ... ADD COLUMN applied
    # "test_fixtures": the application never defines this table (it creates it at run time, from migrations run in code), so
    # the definition is the one its test fixtures hold: schema from the repository's test fixtures
    schema_source: str = ""

    def to_dict(self) -> dict:
        out = asdict(self)
        for key in ("indexes", "types_for", "added_columns", "schema_source"):      # only when there is something to say
            if not out[key]:
                out.pop(key)
        return out


def _balanced(text: str, start: int) -> int:
    """Index just past the parenthesis that closes the one at `start`, or -1."""
    depth, i, n, quote = 0, start, len(text), ""
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c == "-" and text.startswith("--", i):     # a comment's apostrophe ("the user's id") opens no string
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue
        elif c == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        elif c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _split_top(text: str) -> list[str]:
    parts, depth, cur, quote = [], 0, [], ""
    for c in text:
        if quote:
            cur.append(c)
            if c == quote:
                quote = ""
            continue
        if c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if cur:
        parts.append("".join(cur))
    return parts


def _clause(tail: str, kw: str) -> str:
    m = re.search(CLAUSE.format(kw=kw), tail, re.I | re.S)
    return " ".join(m.group(1).split()).rstrip(";") if m else ""


QUOTED_NAME = re.compile(r'(?:(?:"[^".]+"|`[^`.]+`|\w+)\.){0,2}(?:"[^".]+"|`[^`.]+`|\w+)')


def unquote_name(raw: str) -> str:
    """`"app"."orders"` -> `app.orders`, `` `db`.`t` `` -> `db.t`, `"orders"` -> `orders`: each dotted part loses its
    quotes. A name that is not plain dotted identifiers (a template part in it) only loses the quotes at its ends."""
    if QUOTED_NAME.fullmatch(raw):
        return raw.replace('"', "").replace("`", "")
    return raw.strip("`\"")


# a CREATE TABLE in a string of application code, run at start-up: labelled "defined in code" (schema_source "code")
CODE_EXTS = {"py", "go", "ts", "tsx", "js", "mjs", "cjs", "rs", "java", "kt", "scala", "rb", "php", "cs", "ex", "exs"}


def _string_opener(text: str, start: int) -> str:
    """The quote that opens the string literal a CREATE at `start` begins: `"`, `'`, a backtick, or a triple quote right
    before it (blanks between), else ""."""
    m = re.search(r'(?:"""|\'\'\'|[`"\'])\s*$', text[max(0, start - 200): start])
    return m.group(0).strip() if m else ""


def find_tables(rel: str, text: str, consts: dict[str, set[str]] | None = None) -> list[Table]:
    out: list[Table] = []
    local = find_name_constants(text) if "CREATE" in text.upper() else {}
    for m in CREATE.finditer(text):
        open_paren = m.end() - 1
        close = _balanced(text, open_paren)
        if close < 0 or close - open_paren > MAX_TABLE_CHARS:
            continue
        name = unquote_name(m.group(1))
        basis = "sql"
        # `{db}.events` / `«DB».events`: a run-time database prefix does not hide the table name
        prefixed = re.fullmatch(r"(?:\{\{[^{}]*\}\}|\{\w*\}|«[^»]*»|\$\{?\w+\}?)\.([A-Za-z_]\w*)", name)
        if prefixed:
            name = prefixed.group(1)
        const = re.fullmatch(r"\{(\w+)\}|«(\w+)»|\$\{?(\w+)\}?", name)
        if const:
            key = next(g for g in const.groups() if g)
            # the constant defined in this file wins over same-named constants elsewhere
            values = {local[key]} if key in local else (consts or {}).get(key, set())
            if len(values) == 1:
                name, basis = next(iter(values)), "constant"
        names = [name]
        if const and basis != "constant":
            key = next(g for g in const.groups() if g)
            names = _param_names(text, m.start(), key, local, consts) or [name]
            if names != [name]:
                basis = "constant"
        if not re.fullmatch(r"[A-Za-z_][\w.]*", names[0]):
            basis = "unresolved"
        tail = text[close: close + MAX_TABLE_TAIL_CHARS]
        opener = _string_opener(text, m.start()) if rel.rsplit(".", 1)[-1].lower() in CODE_EXTS else ""
        if opener:
            # DDL in a string literal of application code: the clauses after the column list end where the string does,
            # never in the host code after it (`...ORDER BY id")) require.NoError(t, conn.Exec(ctx, "INSERT ...`)
            shut = re.search(r"(?<!\\)" + re.escape(opener), tail)
            if shut:
                tail = tail[: shut.start()]
        end = STRING_END.search(tail)
        if end:
            tail = tail[: end.start()]
        end = TAIL_END.search(tail)
        if end:
            tail = tail[: end.start()]
        tail = re.sub(r"--[^\n]*", " ", tail)
        table = Table(name=name, name_basis=basis, defined_at=[f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"],
                      schema_source="code" if rel.rsplit(".", 1)[-1].lower() in CODE_EXTS else "")
        eng = ENGINE.search(tail)
        if eng:
            table.engine = eng.group(1)
            table.engine_args = (eng.group(2) or "").strip("()")
            table.order_by = _clause(tail, r"ORDER\s+BY")
            table.partition_by = _clause(tail, r"PARTITION\s+BY")
            table.primary_key = _clause(tail, r"PRIMARY\s+KEY")
            table.ttl = _clause(tail, "TTL")
        body = re.sub(r"--[^\n]*", "", text[open_paren + 1: close - 1])
        for part in _split_top(body):
            if not table.engine:
                table.indexes.extend(_unique_constraint(part, name, table.defined_at[0]))
                pk = TABLE_PRIMARY.match(part)      # a key declared as a table constraint is an index like any other
                if pk and not table.primary_key:
                    table.primary_key = ", ".join(_bare(c.strip()) for c in pk.group(1).split(",") if c.strip())
            cm = COLUMN.match(part)
            # a quoted name is a column even when it is a keyword (`index` UInt64)
            if cm and _is_column(part, cm):
                ctype = cm.group(2)
                op =part.find("(", cm.start(2))
                if op >= 0 and part[cm.start(2):op].strip().isidentifier():
                    end = _balanced(part, op)        # nested types: SimpleAggregateFunction(f, Array(Enum8('a' = 1)))
                    if end > 0:
                        ctype = part[cm.start(2):end]
                table.columns.append({"name": cm.group(1), "type": " ".join(ctype.split())}
                                     | ({"default": True} if not table.engine and re.search(
                                         r"\bDEFAULT\b|\bAS\s+IDENTITY\b|^\s*(?:big|small)?serial\b", part[cm.start(2):], re.I) else {}))
                if not table.engine and not table.primary_key and re.search(r"\bPRIMARY\s+KEY\b(?!\s*\()", part[cm.end():], re.I):
                    table.primary_key = cm.group(1)      # `id uuid PRIMARY KEY`: the column's own key is the table's
        if table.columns:
            out.append(table)
            for other in names[1:]:
                out.append(copy.deepcopy(table))
                out[-1].name = other
            if names[0] != name:
                table.name = names[0]
    return out


# `export const NAME =\n  "value"` (TypeScript) as well as `pub const NAME: &str = "value"` (Rust), `NAME = 'value'` (Python)
CONST_DEF = re.compile(
    r"^[ \t]*(?:export\s+)?(?:declare\s+)?(?:pub(?:\([a-z]+\))?\s+)?(?:const|static|final|var|let|readonly)?\s*([A-Z_][A-Z0-9_]{2,})"
    r"\s*(?::\s*&?\s*(?:'static\s+)?[sS]tr(?:ing)?)?"
    r"\s*:?=\s*[rfb]?#?([\"'`])([A-Za-z_][\w.]{1,80})\2",
    re.M,
)


# CONST_DEF from the name on, without the line start and the keywords before it: every match of CONST_DEF holds
# a match of this, and this one is quick to rule out (CONST_DEF retries each indented line once per space).
CONST_DEF_TAIL = re.compile(CONST_DEF.pattern[CONST_DEF.pattern.index("([A-Z_]"):])
CONST_DEF_VALUE = re.compile(r"=\s*[rfb]?#?[\"'`][A-Za-z_]")      # and the end of that: `= "name`, the cheapest to look for


def find_name_constants(text: str) -> dict[str, str]:
    """NAME = "identifier_like_value" in any language: enough to resolve table-name constants."""
    if not CONST_DEF_VALUE.search(text) or not CONST_DEF_TAIL.search(text):
        return {}
    out = {m.group(1): m.group(3) for m in CONST_DEF.finditer(text)}
    for m in CONST_PAREN.finditer(text):      # NAME = (\n    "value"\n)
        out.setdefault(m.group(1), m.group(3))
    return out


CONST_PAREN = re.compile(r"^[ \t]*([A-Z_][A-Z0-9_]{2,})\s*(?::\s*\w+\s*)?=\s*\(\s*([\"'])([A-Za-z_][\w.]{1,80})\2\s*,?\s*\)", re.M)
_DEF = re.compile(r"^[ \t]*(?:async\s+)?(?:def|func|fn|function)\s+(\w+)\s*\(([^)]*)\)", re.M)


def _loop_values(text: str, var: str, at: int) -> list[str]:
    """`for k, var in NAME.items():` / `for var in NAME:` (the nearest before `at`) over a literal dict or list of names."""
    m = None
    for m in re.finditer(rf"\bfor\s+(?:\w+\s*,\s*)?{re.escape(var)}\s+in\s+(\w+)(\.items\(\)|\.values\(\))?", text[:at]):
        pass
    if not m:
        return []
    d = re.search(rf"^[ \t]*{re.escape(m.group(1))}\s*(?::[^=\n]*)?=\s*([\[{{(])", text, re.M)
    if not d:
        return []
    opener = d.group(1)
    closer, depth, i = {"[": "]", "{": "}", "(": ")"}[opener], 1, d.end()
    while i < len(text) and depth and i - d.end() < 20000:
        depth += (text[i] == opener) - (text[i] == closer)
        i += 1
    body = text[d.end(): i - 1] if not depth else ""
    pat = r":\s*[\"']([A-Za-z_][\w.]*)[\"']" if m.group(2) else r"[\"']([A-Za-z_][\w.]*)[\"']"
    return re.findall(pat, body)


def _param_names(text: str, at: int, param: str, local: dict[str, str], consts: dict[str, set[str]] | None) -> list[str]:
    """A CREATE TABLE written in a function whose table name is a parameter (`def ddl(table): ... {table}`): the names
    the file's calls of that function pass (a literal, a constant, or f"{CONST}_suffix")."""
    fn = None
    for m in _DEF.finditer(text[:at]):
        fn = m
    params = [p.strip().split(":")[0].split("=")[0].split()[0].lstrip("*") if p.strip() else "" for p in (fn.group(2) if fn else "").split(",")]
    params = [p for p in params if p not in ("self", "cls")]
    if fn is None or param not in params:
        return []
    idx = params.index(param)
    out = []
    for c in re.finditer(rf"(?<![\w.]){re.escape(fn.group(1))}\s*\(", text):
        if c.start() == fn.start(1) or text[max(0, c.start() - 4): c.start()].strip().endswith(("def", "func", "fn")):
            continue
        close = _balanced(text, c.end() - 1)
        if close < 0 or close - c.end() > 2000:
            continue
        args = _split_top(text[c.end(): close - 1])
        if idx >= len(args):
            continue
        a = args[idx].strip()
        lit = re.fullmatch(r"[\"']([A-Za-z_][\w.]*)[\"']", a)
        f = re.fullmatch(r"f[\"']\{(\w+)\}([\w.]*)[\"']", a)
        loop = re.fullmatch(r"(?:f[\"']\{)?(\w+)(?:\}([\w.]*)[\"'])?", a)
        if lit:
            out.append(lit.group(1))
        elif loop and not re.fullmatch(r"[A-Z_][A-Z0-9_]+", loop.group(1)) and _loop_values(text, loop.group(1), c.start()):
            out += [v + (loop.group(2) or "") for v in _loop_values(text, loop.group(1), c.start())]
        elif f or re.fullmatch(r"[A-Z_][A-Z0-9_]+", a):
            key, rest = (f.group(1), f.group(2)) if f else (a, "")
            vals = {local[key]} if key in local else (consts or {}).get(key, set())
            if len(vals) == 1:
                out.append(next(iter(vals)) + rest)
    return list(dict.fromkeys(out))


def _source_rank(location: str) -> int:
    """Application code beats tests, tests beat docs and fixtures."""
    path = location.rsplit(":", 1)[0]
    if path.endswith((".md", ".json", ".txt")) or DOCS_DIR.search(path):
        return 0        # a definition in documentation (a doc's shell or SQL example) is never the application's
    return 1 if _in_tests(path) else 2


DOCS_DIR = re.compile(r"(^|/)(docs?|documentation)/")
TEST_HINT = re.compile(r"(^|/)(tests?|testdata|fixtures|page_tests)(/|$)|(^|/)test_|_test\.")


def _in_tests(path: str) -> bool:
    return bool(TEST_HINT.search(path)) or is_test_path(path)


def _order_key(location: str) -> tuple:
    """Migrations run in name order: 0002_x before 0010_y, and a statement before the ones below it."""
    path, _, line = location.rpartition(":")
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"(\d+)", path)), int(line or 0)


def _bare(name: str) -> str:
    return name.replace("`", "").replace('"', "")


CREATE_VIEW = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:RECURSIVE\s+)?(MATERIALIZED\s+)?VIEW\s+"
                         r"(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)(?:\s+TO\s+([`\"\w.]+))?", re.I)


def find_views(rel: str, text: str) -> list[dict]:
    """`CREATE [MATERIALIZED] VIEW name [TO target]` in any text: a definition the statements that read it have."""
    return [{"name": _bare(m.group(2)), "materialized": bool(m.group(1)), **({"to": _bare(m.group(3))} if m.group(3) else {}),
             "at": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"}
            for m in CREATE_VIEW.finditer(text) if _bare(m.group(2)).split(".")[-1].upper() not in ("AS", "IF")]


def find_renames(rel: str, text: str) -> list[dict]:
    """Table and column renames in any text, in file order."""
    out: list[dict] = []
    if "RENAME" not in text and "rename" not in text:
        return out
    for m in RENAME_TABLE.finditer(text):
        old, new = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        out.append({"kind": "table", "table": _bare(old), "to": _bare(new),
                    "at": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"})
    for m in RENAME_COLUMN.finditer(text):
        if m.group(2).upper() in ("TO", "COLUMN", "CONSTRAINT", "INDEX"):
            continue
        out.append({"kind": "column", "table": _bare(m.group(1)), "column": m.group(2), "to": m.group(3),
                    "at": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"})
    return out


CREATE_INDEX = re.compile(
    r"\bCREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+\s+)?ON\s+(?:ONLY\s+)?([`\"\w.]+)\s*"
    r"(?:USING\s+(\w+)\s*)?\(", re.I)
ALTER_TABLE = re.compile(rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_IDENT}\s+(?=ADD\b)", re.I)
ADD_COLUMN = re.compile(
    r"(?:^|,)\s*ADD\s+(?!CONSTRAINT\b|INDEX\b|PRIMARY\b|UNIQUE\b|FOREIGN\b|CHECK\b|PROJECTION\b|PARTITION\b|STATISTICS\b|KEY\b)"
    r"(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)[`\"]?\s+((?:\w+)(?:\s+(?:precision|varying|with(?:out)?\s+time\s+zone))?"
    r"(?:\s*\((?:[^()]|\([^()]*\))*\))?(?:\s*\[\])?)", re.I)
PLAIN_COLUMN = re.compile(r"^[`\"]?(\w+)[`\"]?(?:\s+\w+_ops)?(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?$", re.I)


def _statement_end(text: str, start: int, sql_file: bool = False) -> int:
    """Where the statement that starts at `start` ends: its `;`, or the end of the string literal holding it. In a .sql
    file there is no host string: only the `;` ends it (a quoted identifier before it, `"live_revision";`, is not
    the end of a string literal: cutting there leaves an unclosed quote, and psql waits for more input)."""
    if sql_file:
        semi = text.find(";", start)
        return semi if semi >= 0 else len(text)
    end = STRING_END.search(text, start)
    semi = text.find(";", start)
    candidates = [p for p in (end.start() if end else -1, semi) if p >= 0]
    return min(candidates) if candidates else len(text)


CREATE_FUNCTION = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+((?:\"?\w+\"?\.)?\"?\w+\"?)\s*\(", re.I)
DOLLAR = re.compile(r"\$(\w*)\$")
MAX_FUNCTION_CHARS = 20_000


def find_sql_functions(rel: str, text: str) -> list[dict]:
    """`CREATE [OR REPLACE] FUNCTION name(...) ... LANGUAGE sql ... AS $tag$ body $tag$;` in a .sql file: {name, sql,
    defined_at}. Only LANGUAGE sql functions that return no trigger: a plpgsql body or a trigger function is not what
    a read calls, and the sandbox should not run procedural code it does not need. The statement ends at the `;` after
    the closing dollar quote."""
    out = []
    for m in CREATE_FUNCTION.finditer(text):
        start = m.start()
        q = DOLLAR.search(text, m.end())
        if not q:
            continue
        close = text.find(q.group(0), q.end())
        if close < 0:
            continue
        semi = text.find(";", close + len(q.group(0)))
        end = semi if semi >= 0 else len(text)
        stmt = text[start:end].strip()
        head = (text[m.end():q.start()] + " " + text[close + len(q.group(0)):end]).lower()
        if len(stmt) > MAX_FUNCTION_CHARS or "returns trigger" in head or not re.search(r"\blanguage\s+'?sql'?\b", head):
            continue
        out.append({"name": m.group(1).replace('"', "").lower(), "sql": stmt,
                    "defined_at": f"{rel}:{text.count(chr(10), 0, start) + 1}"})
    return out


def last_functions(found: list[dict]) -> list[dict]:
    """One definition per function name: the last one found (migrations are read in file order)."""
    by_name: dict[str, dict] = {}
    for f in sorted(found, key=lambda f: _order_key(f["defined_at"])):
        by_name[f["name"]] = f
    return list(by_name.values())


TEMPLATED_SCHEMA = re.compile(r"(\bON\s+(?:ONLY\s+)?)(?:\{\{[^{}\n]*\}\}|%(?:\[\d+\])?[qsvI]|[$#]\{[^{}\n]*\}|\{\w*\})\.", re.I)


def find_indexes(rel: str, text: str) -> list[dict]:
    """`CREATE [UNIQUE] INDEX name ON table [USING m] (columns) [INCLUDE (...)] [WHERE ...]` in any text, in file order:
    {table, name, columns | expr, unique, where?, include?, method?, at}."""
    out = []
    if "INDEX" not in text.upper():
        return out
    # a schema written as a template part (`ON {{ .Namespace }}.t`, `ON %q.t`, `ON ${schema}.t`) names the table all the same
    text = TEMPLATED_SCHEMA.sub(r"\1", text)
    for m in CREATE_INDEX.finditer(text):
        close = _balanced(text, m.end() - 1)
        if close < 0:
            continue
        parts = [" ".join(p.split()) for p in _split_top(text[m.end(): close - 1])]
        plain = [PLAIN_COLUMN.match(p) for p in parts]
        rec = {"table": _bare(m.group(3)), "name": _bare((m.group(2) or "").strip()), "unique": bool(m.group(1))}
        if all(plain) and parts:
            rec["columns"] = [p.group(1) for p in plain]
        else:
            rec["expr"] = ", ".join(parts)
        if m.group(4) and m.group(4).lower() != "btree":
            rec["method"] = m.group(4).lower()
        tail = text[close: _statement_end(text, close, rel.lower().endswith(".sql"))]
        inc = re.match(r"\s*INCLUDE\s*\(([^)]*)\)", tail, re.I)
        if inc:
            rec["include"] = [_bare(c.strip()) for c in inc.group(1).split(",") if c.strip()]
        where = re.search(r"\bWHERE\s+(.+)$", tail, re.I | re.S)
        if where:
            rec["where"] = " ".join(where.group(1).split())
            if rec["where"].count('"') % 2:
                # a quoted identifier cut at the string-literal heuristic: the predicate is not kept half-quoted
                stop = close + len(tail)
                if text[stop:stop + 1] == '"':
                    rec["where"] += '"'
                else:
                    rec.pop("where")
        rec["at"] = f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"
        out.append(rec)
    return out


TABLE_UNIQUE = re.compile(r"^\s*(?:CONSTRAINT\s+[`\"]?(\w+)[`\"]?\s+)?UNIQUE\s*(?:KEY|INDEX)?\s*[`\"]?\w*[`\"]?\s*\(([^()]*)\)", re.I)
TABLE_PRIMARY = re.compile(r"^\s*(?:CONSTRAINT\s+[`\"]?\w+[`\"]?\s+)?PRIMARY\s+KEY\s*\(([^()]*)\)", re.I)
COLUMN_UNIQUE = re.compile(r"\bUNIQUE\b(?!\s*\()", re.I)
DROP_INDEX = re.compile(r"\bDROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?((?:[`\"\w.]+\s*,\s*)*[`\"\w.]+)", re.I)
# a migration's down side (`x.down.sql`, `down.sql`, `.../down/...`): what it creates is what an up migration dropped
DOWN_MIGRATION = re.compile(r"(?:^|[/_.-])down(?:\.[a-z]+)*\.sql$|(?:^|/)down/", re.I)


def is_down_migration(path: str) -> bool:
    return bool(DOWN_MIGRATION.search(path))


def _unique_constraint(part: str, table: str, at: str) -> list[dict]:
    """A UNIQUE constraint of a CREATE TABLE column list as the index PostgreSQL builds for it: `UNIQUE (a, b)` (named or
    not) and a column's own `UNIQUE`. Named as PostgreSQL names them (`<table>_<cols>_key`) when the text does not."""
    m = TABLE_UNIQUE.match(part)
    if m:
        cols = [_bare(c.strip()) for c in m.group(2).split(",") if c.strip()]
        if cols and all(re.fullmatch(r"\w+", c) for c in cols):
            return [{"name": m.group(1) or f"{table.split('.')[-1]}_{'_'.join(cols)}_key", "unique": True, "columns": cols,
                     "at": at, "constraint": True}]
        return []
    cm = COLUMN.match(part)
    if cm and _is_column(part, cm) and COLUMN_UNIQUE.search(part[cm.end():]) \
            and not re.search(r"\bCHECK\s*\(", part, re.I):
        return [{"name": f"{table.split('.')[-1]}_{cm.group(1)}_key", "unique": True, "columns": [cm.group(1)], "at": at, "constraint": True}]
    return []


def find_dropped_indexes(rel: str, text: str) -> list[dict]:
    """`DROP INDEX [CONCURRENTLY] [IF EXISTS] a[, b]` in any text, in file order: {name, at}."""
    out = []
    if "DROP" not in text.upper():
        return out
    for m in DROP_INDEX.finditer(text):
        at = f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"
        for n in m.group(1).split(","):
            out.append({"name": _bare(n.strip()).split(".")[-1], "at": at})
    return out


def find_added_columns(rel: str, text: str) -> list[dict]:
    """`ALTER TABLE t ADD [COLUMN] [IF NOT EXISTS] c type` in any text, in file order: {table, column, type, at}."""
    out = []
    if "ADD" not in text.upper():
        return out
    for m in ALTER_TABLE.finditer(text):
        body = text[m.end(): _statement_end(text, m.end())]
        at = f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"
        for a in ADD_COLUMN.finditer(body):
            out.append({"table": _bare(m.group(1)), "column": a.group(1), "type": " ".join(a.group(2).split()), "at": at})
    return out


def _top_dir(location: str) -> str:
    path = location.rsplit(":", 1)[0]
    return path.split("/", 1)[0] if "/" in path else ""


def superseded(source: str | None, location: str, candidate: str) -> bool:
    """A complete schema supersedes the upgrade chain beside it, not a different service's migrations."""
    if source != "declaration":
        return False
    folder = location.rpartition("/")[0]
    prefix = folder + "/" if folder else ""
    return candidate.startswith(prefix) and candidate[len(prefix):].partition("/")[0] in {"upgrades", "migrations"}


def apply_alters(found: list[Table], indexes: list[dict], added: list[dict], several: dict[str, set[str]],
                 dropped: list[dict] | None = None) -> None:
    """Columns that later migrations add, then the secondary indexes the repository creates, onto the merged tables.

    A table name defined in several top-level directories (two services, each with its own database) takes a
    statement only from the directory of the definition that was kept. An index is kept only when every column it
    names is a column of the table, and not when a later statement drops it (`dropped`: DROP INDEX, in migration order).
    Two tables whose names differ only in case (a test fixture's `Users`, the application's `users`) are two tables: a
    statement goes to the one of its own directory, application code first."""
    by_name: dict[str, list[Table]] = {}
    for t in found:
        if t.name_basis != "unresolved":
            by_name.setdefault(t.name.split(".")[-1].lower(), []).append(t)

    def target(table: str, at: str) -> Table | None:
        cands = by_name.get(table.split(".")[-1].lower()) or []
        exact = [c for c in cands if c.name.split(".")[-1] == table.split(".")[-1]]
        cands = sorted(exact or cands, key=lambda c: (_top_dir(c.defined_at[0]) != _top_dir(at), c.test_only))
        t = cands[0] if cands else None
        if t is None or t.engine:          # a ClickHouse table's skip indexes are part of its definition
            return None
        if superseded(t.schema_source, t.defined_at[0], at):
            return None
        # ... unless the kept table merged a definition from the statement's own directory (a model and its migrations)
        if len(several.get(t.name.split(".")[-1].lower(), ())) > 1 and _top_dir(at) not in {_top_dir(d) for d in t.defined_at}:
            return None
        if _in_tests(at.rsplit(":", 1)[0]) and not t.test_only and not (
                # the table's schema is its test fixtures' (merge's "test_fixtures"): the statements beside the fixture
                # definition (its indexes, its later columns) are part of that same schema
                t.schema_source == "test_fixtures"
                and at.rsplit(":", 1)[0].rpartition("/")[0] in {d.rsplit(":", 1)[0].rpartition("/")[0] for d in t.defined_at}):
            return None
        return t
    for a in sorted(added, key=lambda r: _order_key(r["at"])):
        t = target(a["table"], a["at"])
        if t is not None and not any(c["name"].lower() == a["column"].lower() for c in t.columns):
            t.columns.append({"name": a["column"], "type": a["type"]})
            t.added_columns.append(a["at"])
    drops: dict[str, list[str]] = {}
    for d in dropped or []:
        drops.setdefault(d["name"].lower(), []).append(d["at"])

    def later_drop(table: Table, ix: dict) -> bool:
        if not ix.get("name") or not ix.get("at"):
            return False
        return any(not superseded(table.schema_source, table.defined_at[0], at) and _order_key(at) > _order_key(ix["at"])
                   for at in drops.get(ix["name"].lower(), []))

    for ix in indexes:
        t = target(ix["table"], ix["at"])
        if t is None:
            continue
        if later_drop(t, ix):
            continue            # a later migration drops it
        have = {c["name"].lower() for c in t.columns}
        if ix.get("columns") and not all(c.lower() in have for c in ix["columns"]):
            continue
        rec = {k: v for k, v in ix.items() if k != "table"}
        same = [i for i in t.indexes if (i.get("name") and i.get("name") == rec.get("name"))
                or (i.get("columns") and i.get("columns") == rec.get("columns") and i.get("where") == rec.get("where"))]
        if not same:
            t.indexes.append(rec)
    if drops:
        for t in found:
            t.indexes = [i for i in t.indexes if not later_drop(t, i)]


# Migration tools that give each migration a folder of its own with a fixed file name (`<stamp>_<name>/migration.sql`:
# Drizzle, Prisma; `<stamp>_<name>/up.sql`: Diesel): the migrations directory is the folder above.
MIGRATION_FILE_NAMES = {"migration.sql", "up.sql"}


def _migration_dir(path: str) -> str:
    d = path.rpartition("/")[0]
    if path.rpartition("/")[2].lower() in MIGRATION_FILE_NAMES:
        d = d.rpartition("/")[0]
    return d


def apply_renames(found: list[Table], renames: list[dict]) -> list[Table]:
    """Follow renames in migration order: a table created as `job` and renamed to `v2_job` is `v2_job`.

    A rename applies to the definitions that come before it in the same migrations directory: migration files run in
    name order, and a statement after the ones above it. The same name created again later is a new table, and
    a rename in one module says nothing about a definition in another (two services that each migrate their
    own copy). The schema part of a name is kept from the new name, or from the old one when the new has none."""
    if not renames:
        return found
    events = sorted(renames, key=lambda r: _order_key(r["at"]))
    for r in events:
        at = _order_key(r["at"])
        r_dir = _migration_dir(r["at"].rsplit(":", 1)[0])
        r_test = _in_tests(r["at"].rsplit(":", 1)[0])
        old = r["table"].split(".")[-1]
        for t in found:
            if t.name_basis == "unresolved" or t.name.split(".")[-1] != old or _order_key(t.defined_at[0]) >= at:
                continue
            if "." in r["table"] and "." in t.name and r["table"] != t.name:
                continue
            if _migration_dir(t.defined_at[0].rsplit(":", 1)[0]) != r_dir:
                continue
            if r_test and not _in_tests(t.defined_at[0].rsplit(":", 1)[0]):
                continue      # a test that renames a table does not rename the application's
            if r["kind"] == "table":
                new = r["to"]
                if "." not in new and "." in t.name:
                    new = t.name.rsplit(".", 1)[0] + "." + new
                if new != t.name:
                    t.renamed_from.append(t.name)
                    t.name = new
            else:
                for c in t.columns:
                    if c["name"] == r["column"]:
                        c["name"] = r["to"]
    return found


def _is_ch(t: "Table") -> bool:
    return bool(t.engine) and t.engine.lower() not in ("innodb", "myisam", "aria", "ndb", "ndbcluster", "tokudb")


def merge_tables(found: list[Table], referenced: set[str] | None = None, renames: list[dict] | None = None,
                 indexes: list[dict] | None = None, added: list[dict] | None = None, app_reads: set[str] | None = None,
                 dropped: list[dict] | None = None) -> list[Table]:
    """One entry per table name: prefer application code, then the fullest
    definition, and remember every location. A definition whose name is built at
    run time stays separate; it takes its file's name when that is a table the
    queries use (events.rs defines events).

    Renames are followed first, in migration order. A table whose every definition
    is in test code or fixtures is marked `test_only`: it never beats a definition
    from application code, and callers must not treat it as the real schema."""
    found = apply_renames(found, renames or [])
    several: dict[str, set[str]] = {}       # bare name -> the top-level directories that define it
    for t in found:
        if t.name_basis != "unresolved":
            several.setdefault(t.name.split(".")[-1].lower(), set()).add(_top_dir(t.defined_at[0]))
    by_name: dict[str, Table] = {}
    for t in found:
        if t.name_basis == "unresolved":
            stem = t.defined_at[0].rsplit(":", 1)[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]
            if referenced and stem in referenced:
                t.name, t.name_basis = stem, "file_name"
            else:
                by_name[f"?{t.defined_at[0]}"] = t
                t.name = f"?{t.defined_at[0]}"
                continue
        # a ClickHouse table and a plain SQL table of the same name are two tables (two stores), not two definitions
        key = t.name + ("\x00ch" if _is_ch(t) else "")
        cur = by_name.get(key)
        if cur is None:
            by_name[key] = t
            continue
        locations = cur.defined_at + [d for d in t.defined_at if d not in cur.defined_at]
        locations.sort(key=lambda d: -_source_rank(d))
        if superseded(cur.schema_source, cur.defined_at[0], t.defined_at[0]):
            cur.defined_at = locations
            continue
        if superseded(t.schema_source, t.defined_at[0], cur.defined_at[0]):
            t.defined_at = [t.defined_at[0]] + [d for d in locations if d != t.defined_at[0]]
            by_name[key] = t
            continue
        better = (_source_rank(t.defined_at[0]), bool(t.engine), len(t.columns)) > (
            _source_rank(cur.defined_at[0]), bool(cur.engine), len(cur.columns))
        keep = t if better else cur
        other = cur if better else t
        keep.defined_at = [keep.defined_at[0]] + [d for d in locations if d != keep.defined_at[0]]
        keep.renamed_from = keep.renamed_from + [n for n in other.renamed_from if n not in keep.renamed_from]
        if other.indexes and _top_dir(other.defined_at[0]) == _top_dir(keep.defined_at[0]):
            known = {i.get("name") for i in keep.indexes}
            keep.indexes = keep.indexes + [i for i in other.indexes if i.get("name") not in known]
        by_name[key] = keep
    for t in by_name.values():
        t.test_only = all(_source_rank(d) < 2 for d in t.defined_at)
        # the application reads it and defines it nowhere (created at run time by migrations run in code): the test fixture's
        # DDL is the best schema there is, and it says so
        if t.test_only and app_reads and t.name.split(".")[-1] in app_reads and \
                any(_source_rank(d) == 1 for d in t.defined_at):
            t.test_only, t.schema_source = False, "test_fixtures"
        elif t.test_only and app_reads and t.name.split(".")[-1] in app_reads and \
                any(DOCS_DIR.search(d.rsplit(":", 1)[0]) and not d.rsplit(":", 1)[0].endswith((".md", ".json", ".txt")) for d in t.defined_at):
            # defined only in the documentation's scripts: still the repository's own words, better than a guess
            t.test_only, t.schema_source = False, "docs"
    merged = sorted(by_name.values(), key=lambda t: t.name)
    if indexes or added or dropped:
        apply_alters(merged, indexes or [], added or [], several, dropped)
    return merged


VERSION_PATTERNS = [
    ("clickhouse", "strong", re.compile(r"clickhouse(?:/clickhouse)?-server:v?(\d+\.\d+(?:\.\d+)*)")),
    ("clickhouse", "medium", re.compile(r"\bClickHouse\s+(?:server\s+)?(?:version\s+)?v?(\d{2}\.\d+(?:\.\d+)*)", re.I)),
    ("postgres", "strong", re.compile(r"(?:image:\s*|FROM\s+|docker\.io/library/)postgres:v?(\d+(?:\.\d+)?)")),
    ("valkey", "strong", re.compile(r"valkey/valkey:v?(\d+(?:\.\d+)*)")),
    ("redis", "strong", re.compile(r"(?:image:\s*|FROM\s+)redis:v?(\d+(?:\.\d+)*)")),
]
INFRA_FILE = re.compile(r"(docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|Dockerfile[^/]*|\.github/workflows/[^/]+\.ya?ml|Jenkinsfile|\.tf|values[^/]*\.ya?ml|k8s/[^/]+\.ya?ml)$")


def find_versions(rel: str, text: str) -> list[dict]:
    out = []
    infra = bool(INFRA_FILE.search(rel))
    for engine, strength, pattern in VERSION_PATTERNS:
        for m in pattern.finditer(text):
            out.append({
                "engine": engine, "version": m.group(1),
                "strength": strength if infra or strength == "medium" else "medium",
                "source": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}",
            })
    return out
