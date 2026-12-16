"""Shared types for discovery.

A language extractor turns source files into RawSite records. It does no SQL
analysis: it only finds where SQL reaches a driver and resolves the SQL text as
far as it can statically.

SQL templates use «expr» for a part that is only known at run time, where expr
is the source expression (for example «table» or «", ".join(cols)»).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

PLACEHOLDER = re.compile(r"«[^»]*»")

# A string that starts like a full statement. Case-sensitive on purpose: prose such
# as "Select a file from the list" must not match. Lower-case SQL is still found
# when it is the argument of a known sink.
SQL_START = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(?:"
    r"SELECT\b[\s\S]+?\bFROM\b|SELECT\s+[\w(*]|WITH\s+[\s\S]+?\bAS\b\s*\(?|INSERT\s+(?:OR\s+\w+\s+)?INTO\b|"
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+)?(?:TABLE|MATERIALIZED|VIEW|DICTIONARY|INDEX|UNIQUE)\b|"
    r"ALTER\s+TABLE\b|DELETE\s+FROM\b|UPDATE\s+[\w.«»\"`]+\s+SET\b|DROP\s+(?:TABLE|VIEW|INDEX)\b|"
    r"OPTIMIZE\s+TABLE\b|TRUNCATE\s+TABLE\b|SHOW\s+(?:CREATE|TABLES|DATABASES)\b|EXPLAIN\s|"
    r"DESCRIBE\s+TABLE\b|SYSTEM\s+[A-Z]+|PRAGMA\s+\w+|EXISTS\s+TABLE\b)"
)
SQL_START_ANYCASE = re.compile(SQL_START.pattern, re.IGNORECASE)
# The words of a DDL statement with nothing after them ("ALTER TABLE ", "CREATE VIEW"): a fragment that code
# appends a name to, or a keyword in a list. A statement names the thing it changes. Checked on the text a
# site ends up with, not in looks_like_sql: the extractors use that on the first literal of a concatenation
# (`"ALTER TABLE " + name + " ADD ..."`), where the words alone are how a real statement starts.
BARE_DDL = re.compile(
    r"^\s*(?:CREATE(?:\s+OR\s+REPLACE)?(?:\s+TEMPORARY)?(?:\s+UNIQUE)?(?:\s+MATERIALIZED)?|ALTER|DROP|TRUNCATE|OPTIMIZE|RENAME)"
    r"(?:\s+(?:TABLE|VIEW|INDEX|DICTIONARY|DATABASE|SCHEMA|SEQUENCE|TYPE|FUNCTION|TRIGGER))?"
    r"(?:\s+IF\s+(?:NOT\s+)?EXISTS)?\s*;?\s*$", re.I)


def looks_like_sql(text: str, *, any_case: bool = False) -> bool:
    if not text or len(text) < 12:
        return False
    return bool((SQL_START_ANYCASE if any_case else SQL_START).match(text))


@dataclass
class RawSite:
    file: str                 # path relative to the repo root
    line: int                 # 1-based line of the call (or of the string for sql_string)
    end_line: int
    language: str             # python | rust | go | java | sql
    kind: str                 # call | sql_string | sql_file
    sink: str                 # callee text, e.g. "client.query"; "" when not attached to a call
    symbol: str               # enclosing function, e.g. "UserStore.fetch_page"; "" at module level
    sql: str | None           # resolved template, or None when unresolved
    resolution: str           # literal | constant | template | file | unresolved
    expr: str = ""            # source text of the SQL argument, trimmed
    in_loop: bool = False
    engine_hint: str = ""     # from the sink rule or the file's imports; "" when unknown
    is_test: bool = False
    known_sink: bool = True   # False when the callee is not in the sink rules (a likely wrapper)
    orm: dict | None = None   # resolution "orm": {library, model_or_table, operation, confidence, notes?}
    # where engine_hint came from when it was not the file's own imports: {basis: handle | package, detail?},
    # {unsure: why no engine was given} when the evidence names two, {binds: "qmark"} for `?` placeholders (Go)
    engine_evidence: dict | None = None
    # a statement read whole from a builder (rust.builder_statement): {"optional_left_out": n} pieces an `if` adds
    built: dict | None = None


@dataclass
class Sink:
    names: set[str]
    engine: str
    args: list[int]
    kwargs: set[str]


@dataclass
class LangRules:
    sinks: list[Sink] = field(default_factory=list)
    imports: dict[str, str] = field(default_factory=dict)

    def sink_for(self, name: str) -> Sink | None:
        for s in self.sinks:
            if name in s.names:
                return s
        return None


def load_rules(language: str, extra_wrappers: list[dict] | None = None) -> LangRules:
    """Load the packaged sink rules for a language, plus wrappers from codecop.toml."""
    text = resources.files("codecop.rules").joinpath("sinks.toml").read_text()
    data = tomllib.loads(text).get(language, {})
    rules = LangRules(imports=dict(data.get("imports", {})))
    for raw in list(data.get("sink", [])) + [w for w in (extra_wrappers or []) if w.get("language", language) == language]:
        names = raw.get("names") or [raw["name"]]
        rules.sinks.append(
            Sink(set(names), raw.get("engine", ""), list(raw.get("args", [0])), set(raw.get("kwargs", [])))
        )
    return rules


def walk_tree(node, stop: tuple[str, ...] = ()):
    """Depth-first over a tree-sitter node's descendants in document order, not descending into node types in
    `stop`. A cursor does the walking: asking each node for `.children` instead makes the binding keep a list of
    child objects on every node visited, so one node held afterwards (a file's root, a call kept for later) keeps
    an object for every node of its subtree alive, several times the size of the tree itself."""
    cursor = node.walk()
    if not cursor.goto_first_child():
        return
    depth = 1
    while True:
        n = cursor.node
        yield n
        if n.type not in stop and cursor.goto_first_child():
            depth += 1
            continue
        while not cursor.goto_next_sibling():
            cursor.goto_parent()
            depth -= 1
            if depth == 0:
                return


TEST_PATH = re.compile(r"(^|/)(tests?|testdata|__tests__|page_tests|fixtures|testutils?|test_utils?|testhelpers?|test_helpers?|testing)(/|$)|(^|/)test_[^/]*$|_test\.[a-z]+$|(^|/)(?:conftest|tests?)\.py$|_tests\.py$|(^|/)tests\.rs$|_tests\.rs$|"
                       r"[.-](?:test|spec|e2e|integration-test|integration|smoke|mock|mocks|fixture|fixtures)\.[cm]?[jt]sx?$|_spec\.rb$")


def is_test_path(rel: str) -> bool:
    return bool(TEST_PATH.search(rel))


def trim(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


# The longest source text kept inside one «run-time part» of raw SQL (`[discover] part_text_chars`). Later stages read
# that text as code: the filler resolves a literal or an optional arm from it, the agents read it. A part longer than
# this ends in `…` (sqlcut.part_was_cut), and nothing writes a cut part into a statement that runs.
DEFAULT_PART_TEXT_CHARS = 2000
PART_TEXT_CHARS = DEFAULT_PART_TEXT_CHARS


def part_text(text: str) -> str:
    """The text of a run-time part: whitespace folded, comment markers broken so no SQL scan reads past the part."""
    return trim(text, PART_TEXT_CHARS).replace("--", "- -").replace("/*", "/ *").replace("*/", "* /")


# The largest file discovery reads, in bytes. A setting, not a constant: `[discover] max_file_bytes` in
# codecop.toml or `codecop discover --max-file-bytes`. Generated query code (sqlc) runs to several megabytes, so the
# default is generous; a file over the limit is never dropped silently, it is listed in the inventory.
DEFAULT_MAX_FILE_BYTES = 64_000_000


class ReadState:
    """The file-size limit of the current run and every file it kept out, with its size."""

    def __init__(self) -> None:
        self.max_file_bytes = DEFAULT_MAX_FILE_BYTES
        self.skipped: dict[str, int] = {}     # absolute path -> size in bytes

    def begin(self, max_file_bytes: int | None = None) -> None:
        self.max_file_bytes = int(max_file_bytes) if max_file_bytes else DEFAULT_MAX_FILE_BYTES
        self.skipped = {}

    def too_large(self, path: Path, size: int | None = None) -> bool:
        """True (and noted) when the file is over the limit. Every reader of repository files asks here."""
        if size is None:
            size = path.stat().st_size
        if size > self.max_file_bytes:
            self.skipped[str(path)] = size
            return True
        return False


READ = ReadState()


def read_text(path: Path, limit: int | None = None) -> str | None:
    """The file's text, or None when it cannot be read or is over the size limit (noted in READ.skipped).
    `limit` is accepted for old callers and ignored: there is one limit, the run's setting."""
    try:
        if READ.too_large(path):
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# ---- engine evidence outside the SQL text ------------------------------------------------------------------
_ENGINE_WORDS = {
    "clickhouse": "clickhouse", "click_house": "clickhouse", "chconn": "clickhouse", "chclient": "clickhouse",
    "chdb": "clickhouse", "chpool": "clickhouse",
    "postgres": "postgres", "postgresql": "postgres", "pgsql": "postgres", "psql": "postgres", "pg": "postgres",
    "pgx": "postgres", "pgpool": "postgres", "pgconn": "postgres", "pgdb": "postgres", "pgclient": "postgres",
    "mysql": "mysql", "mariadb": "mysql",
    "sqlite": "sqlite", "sqlite3": "sqlite",
    "mssql": "mssql", "sqlserver": "mssql",
}
_WORD_SPLIT = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])")
DURABLE_OBJECT_SQL = re.compile(r"(?:^|\.)storage\.sql$")
MIGRATION_DIR = re.compile(r"^v?\d{3,}[_.-]")


def _engine_words(text: str) -> list[str]:
    found = []
    for part in re.split(r"[^A-Za-z0-9_]+", text):
        low = part.lower().strip("_")
        if low in _ENGINE_WORDS:
            found.append(_ENGINE_WORDS[low])
            continue
        for word in _WORD_SPLIT.split(part):
            eng = _ENGINE_WORDS.get(word.lower())
            if eng:
                found.append(eng)
    return found


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def receiver_engine(sink: str, tables: list[str] | tuple = ()) -> str:
    """The engine a call's receiver names: `s.chConn.Select` -> clickhouse, `self.pg_pool.fetch` -> postgres.
    Empty when the receiver names no engine or more than one. A Cloudflare Durable Object's own storage
    (`this.ctx.storage.sql.exec`, `state.storage.sql.exec`) is SQLite, whatever the project's other database is.
    A part that is the statement's own table or model (`prisma.clickhouseSyncState.findMany`) names no engine."""
    receiver = sink.rsplit(".", 1)[0] if "." in sink else ""
    if DURABLE_OBJECT_SQL.search(receiver):
        return "sqlite"
    own = {_norm(t.split(".")[-1]) for t in tables}
    if own:
        receiver = ".".join(p for p in receiver.split(".") if _norm(p) not in own and _norm(p).rstrip("s") not in own)
    found = set(_engine_words(receiver))
    return next(iter(found)) if len(found) == 1 else ""


def path_engine(rel: str) -> str:
    """The engine a directory stands for: `sqlplugin/sqlite/admin.go`, `migrations/postgres/001.sql`,
    `jdbc-mysql/src/...`. The deepest directory that names one wins; a name that says two says nothing.
    A file counts only when its whole name is the engine (`postgres.go`): `clickhouse_cache.py` may
    be a SQLite cache in front of ClickHouse."""
    parts = rel.split("/")
    stem = parts.pop().rsplit(".", 1)[0].lower()
    if stem in _ENGINE_WORDS:
        return _ENGINE_WORDS[stem]
    for part in reversed(parts):
        if MIGRATION_DIR.match(part):
            continue        # `20240101_add_clickhouse_sync/`: a migration's name says what it changes, not its engine
        found = set(_engine_words(part))
        if len(found) == 1:
            return next(iter(found))
        if found:
            return ""
    return ""
