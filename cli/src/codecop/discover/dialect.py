"""Which database a project talks to, from evidence outside any one statement.

A statement whose text and call site say nothing about the engine (`SELECT id FROM users WHERE id = ?`)
still runs on some database. This module collects what the repository says about that: the database
drivers it depends on and imports, the images its compose files start, the connection URLs in its
configuration. When that evidence names one engine, discovery uses it as the project's engine for the
statements nothing else decides, and records the basis as `inferred`. A project that sets
`[discover] default_engine` in codecop.toml (or `--default-engine`) gets basis `default` instead.
Neither is ever a per-statement guess, and the inventory says how many sites got their engine this way.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict

# Engines that run inside the process: a project that also has a server database uses these for tests,
# local development or a cache, so they do not make the project's engine unclear.
EMBEDDED = {"sqlite", "h2"}
# With several drivers, the schema statements decide when at least this many name an engine by their syntax
# and at least this share of them name the same one. Settings: `[discover] min_migration_statements`,
# `migration_share`.
MIN_MIGRATION_STATEMENTS = 5
MIGRATION_SHARE = 0.95
KNOWN = ("postgres", "clickhouse", "mysql", "sqlite", "mssql", "oracle", "h2")

# Dependency manifests: the driver a project ships with.
MANIFEST = re.compile(
    r"(^|/)(go\.mod|package\.json|deno\.jsonc?|requirements[^/]*\.(?:txt|in)|pyproject\.toml|setup\.py|setup\.cfg|Pipfile|Cargo\.toml|pom\.xml|"
    r"build\.gradle(?:\.kts)?|[^/]*\.gradle(?:\.kts)?|libs\.versions\.toml|constraints[^/]*\.txt)$")
DRIVERS = {
    "postgres": re.compile(
        r"github\.com/lib/pq\b|github\.com/jackc/pgx|gorm\.io/driver/postgres|bun/driver/pgdriver|\bpsycopg|\basyncpg\b|\bpg8000\b|"
        r"org\.postgresql|<artifactId>postgresql</artifactId>|\btokio-postgres\b|\bdeadpool-postgres\b|"
        r"\b(?:sqlx|diesel|sea-orm|diesel-async)\b[^\n]*\bpostgres|\bpostgres\s*=\s*[\"{]|\bpgdialect\b|"
        r"\"(?:pg|postgres|pg-promise|@neondatabase/serverless|@vercel/postgres|@supabase/supabase-js)\"\s*:|^\s*supabase\b", re.I | re.M),
    "mysql": re.compile(
        r"github\.com/go-sql-driver/mysql|gorm\.io/driver/mysql|\bpymysql\b|\bmysqlclient\b|\bmysql-connector|\baiomysql\b|"
        r"mariadb-java-client|com\.mysql|<artifactId>mysql-connector|\b(?:sqlx|diesel|sea-orm)\b[^\n]*\bmysql|\bmysql_async\b|"
        r"\"(?:mysql2?|mariadb|@planetscale/database)\"\s*:", re.I),
    "clickhouse": re.compile(
        r"github\.com/ClickHouse/(?:clickhouse-go|ch-go)|gorm\.io/driver/clickhouse|\bclickhouse[-_]connect\b|\bclickhouse[-_]driver\b|"
        r"clickhouse-jdbc|com\.clickhouse|ru\.yandex\.clickhouse|\bclickhouse\s*=\s*[\"{]|\bclickhouse-rs\b|\bklickhouse\b|"
        r"\"@clickhouse/client(?:-web)?\"\s*:", re.I),
    "sqlite": re.compile(
        r"github\.com/mattn/go-sqlite3|modernc\.org/sqlite|gorm\.io/driver/sqlite|\baiosqlite\b|\brusqlite\b|sqlite-jdbc|"
        r"\b(?:sqlx|diesel|sea-orm)\b[^\n]*\bsqlite|\"(?:better-sqlite3|sqlite3|@libsql/client)\"\s*:|\blibsql[-_](?:client|experimental)\b|"
        r"^\s*libsql\s*=", re.I | re.M),
    "mssql": re.compile(r"go-mssqldb|mssql-jdbc|\bpymssql\b|\bpyodbc\b|com\.microsoft\.sqlserver|\btiberius\b|\"(?:mssql|tedious)\"\s*:", re.I),
    "oracle": re.compile(r"\bojdbc\d*\b|\bcx_Oracle\b|\boracledb\b|github\.com/godror/godror|com\.oracle\.database", re.I),
    "h2": re.compile(r"com\.h2database", re.I),
}
# The dependency blocks of a package.json, where an npm driver is named (devDependencies: tooling and test databases).
NPM_DEPS = re.compile(r'"(?:dependencies|peerDependencies|optionalDependencies)"\s*:\s*(\{[^{}]*\})', re.S)
# Driver imports in source code, by language.
IMPORTS = {
    ".py": [
        ("postgres", re.compile(r"^\s*(?:import|from)\s+(?:psycopg2?|psycopg_pool|asyncpg|pg8000)\b", re.M)),
        ("mysql", re.compile(r"^\s*(?:import|from)\s+(?:pymysql|MySQLdb|aiomysql|mysql\.connector)\b", re.M)),
        ("clickhouse", re.compile(r"^\s*(?:import|from)\s+(?:clickhouse_connect|clickhouse_driver|chdb)\b", re.M)),
        ("sqlite", re.compile(r"^\s*(?:import|from)\s+(?:sqlite3|aiosqlite|libsql_client|libsql_experimental|libsql)\b", re.M)),
        ("mssql", re.compile(r"^\s*(?:import|from)\s+(?:pymssql|pyodbc)\b", re.M)),
        ("oracle", re.compile(r"^\s*(?:import|from)\s+(?:cx_Oracle|oracledb)\b", re.M)),
    ],
    ".go": [
        ("postgres", re.compile(r'"github\.com/(?:lib/pq|jackc/pgx[^"]*|jackc/pgconn|uptrace/bun/driver/pgdriver)"|"gorm\.io/driver/postgres"')),
        ("mysql", re.compile(r'"github\.com/go-sql-driver/mysql"|"gorm\.io/driver/mysql"')),
        ("clickhouse", re.compile(r'"github\.com/ClickHouse/(?:clickhouse-go|ch-go)[^"]*"|"gorm\.io/driver/clickhouse"')),
        ("sqlite", re.compile(r'"github\.com/mattn/go-sqlite3"|"modernc\.org/sqlite"|"gorm\.io/driver/sqlite"')),
        ("mssql", re.compile(r'"github\.com/(?:denisenkom|microsoft)/go-mssqldb"')),
    ],
    ".java": [
        ("postgres", re.compile(r"^\s*import\s+org\.postgresql\.", re.M)),
        ("mysql", re.compile(r"^\s*import\s+(?:com\.mysql|org\.mariadb)\.", re.M)),
        ("clickhouse", re.compile(r"^\s*import\s+(?:com\.clickhouse|ru\.yandex\.clickhouse)\.", re.M)),
        ("sqlite", re.compile(r"^\s*import\s+org\.sqlite\.", re.M)),
        ("mssql", re.compile(r"^\s*import\s+com\.microsoft\.sqlserver\.", re.M)),
        ("oracle", re.compile(r"^\s*import\s+oracle\.jdbc\.", re.M)),
        ("h2", re.compile(r"^\s*import\s+org\.h2\.", re.M)),
    ],
    ".rs": [
        ("postgres", re.compile(r"\b(?:tokio_postgres|deadpool_postgres|sqlx::(?:postgres|Postgres|PgPool)|diesel::pg|sea_orm::DbBackend::Postgres)\b")),
        ("mysql", re.compile(r"\b(?:mysql_async|sqlx::(?:mysql|MySql|MySqlPool)|diesel::mysql)\b")),
        ("clickhouse", re.compile(r"^\s*use\s+(?:clickhouse|klickhouse|clickhouse_rs)\b", re.M)),
        ("sqlite", re.compile(r"\b(?:rusqlite|libsql|libsql_client|sqlx::(?:sqlite|Sqlite|SqlitePool)|diesel::sqlite)\b")),
    ],
}
# Services a compose file or Dockerfile starts.
COMPOSE_FILE = re.compile(r"(^|/)(docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|Dockerfile[^/]*)$")
IMAGES = [
    ("postgres", re.compile(r"(?:image:\s*|FROM\s+)[\"']?(?:[\w.-]+/)*(?:postgres|postgresql|postgis|timescaledb(?:-ha)?|pgvector)[:@\"'\s]", re.I)),
    ("mysql", re.compile(r"(?:image:\s*|FROM\s+)[\"']?(?:[\w.-]+/)*(?:mysql|mariadb|percona)[:@\"'\s]", re.I)),
    ("clickhouse", re.compile(r"(?:image:\s*|FROM\s+)[\"']?(?:[\w.-]+/)*clickhouse(?:-server)?[:@\"'\s]", re.I)),
    ("mssql", re.compile(r"(?:image:\s*|FROM\s+)[\"']?mcr\.microsoft\.com/mssql", re.I)),
]
# Connection settings in configuration and code.
CONFIG_EXTS = {".py", ".go", ".rs", ".java", ".yml", ".yaml", ".toml", ".properties", ".conf", ".ini", ".cfg", ".kt"}
URLS = [
    ("postgres", re.compile(r"\bpostgres(?:ql)?(?:\+\w+)?://|jdbc:postgresql:|django\.db\.backends\.postgresql|django\.contrib\.gis\.db\.backends\.postgis")),
    ("mysql", re.compile(r"\bmysql(?:\+\w+)?://|jdbc:(?:mysql|mariadb):|django\.db\.backends\.mysql")),
    ("clickhouse", re.compile(r"\bclickhouse(?:\+\w+)?://|jdbc:(?:clickhouse|ch):")),
    ("sqlite", re.compile(r"\bsqlite(?:\+\w+)?://|jdbc:sqlite:|django\.db\.backends\.sqlite3")),
    ("mssql", re.compile(r"jdbc:sqlserver:|\bmssql(?:\+\w+)?://|\bsqlserver://")),
    ("oracle", re.compile(r"jdbc:oracle:|django\.db\.backends\.oracle")),
    ("h2", re.compile(r"jdbc:h2:")),
]
URL_HINT = re.compile(r"://|jdbc:|django\.db\.backends|django\.contrib\.gis")
# Services a CI definition starts for the project's own test jobs.
CI_FILE = re.compile(r"(^|/)(\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.ya?ml|\.circleci/config\.ya?ml|\.drone\.ya?ml|"
                     r"\.woodpecker(?:/[^/]+)?\.ya?ml|azure-pipelines\.ya?ml|bitbucket-pipelines\.ya?ml)$")
# What an ORM or query builder is told to talk to: its dialect setting, the driver name it opens, its dialect import.
_ORM_NAMES = {
    "postgres": r"postgres(?:ql)?|pgsql|pgx|PostgreSQL\w*|Postgres\w*|Cockroach\w*",
    "mysql": r"mysql|mariadb|MySQL\w*|MariaDB\w*",
    "sqlite": r"sqlite3?|SQLite\w*",
    "mssql": r"mssql|sqlserver|SQLServer\w*",
    "oracle": r"oracle|Oracle\w*",
    "h2": r"h2|H2\w*",
    "clickhouse": r"clickhouse|ClickHouse\w*",
}
_ORM_SHAPES = (
    # Hibernate / Spring / Quarkus / Micronaut: the dialect class or the database kind
    r"(?:hibernate\.dialect|database-platform|databasePlatform|db-kind|spring\.jpa\.database|jpa\.database)[\"']?\s*[=:>]\s*[\"']?(?:[\w.]*\.)?(?:{n})(?:Dialect)?\b",
    r"\borg\.hibernate\.dialect\.(?:{n})Dialect\b",
    r"\bSQLDialect\.(?:{n})\b",                                                # jOOQ
    # Go: the driver name an ORM or database/sql opens
    r"\b(?:xorm\.NewEngine|sql\.Open|sqlx\.(?:Open|Connect|MustConnect)|gorm\.Open|ent\.Open)\(\s*(?:\"(?:{n})\"|(?:{n})\.(?:Open|New)\b)",
    r"\bcreate_(?:async_)?engine\(\s*f?[\"'](?:{n})(?:\+\w+)?://",                 # SQLAlchemy
    r"\b(?:sql_alchemy_conn|sqlalchemy\.url|SQLALCHEMY_DATABASE_URI)[\"']?\s*[=:]\s*[\"']?(?:{n})(?:\+\w+)?://",
    r"\b(?:dialect|client)\s*:\s*[\"'](?:{n})[\"']",                               # Drizzle, Knex, Sequelize options
    r"\bnew\s+(?:{n})Dialect\(",                                                 # Kysely
)
ORM_CONFIG = [(engine, re.compile("|".join(shape.replace("{n}", names) for shape in _ORM_SHAPES)))
              for engine, names in _ORM_NAMES.items()]
ORM_HINT = re.compile(r"[Dd]ialect|database-platform|databasePlatform|db-kind|jpa\.database|NewEngine\(|\.Open\(|\.Connect\(|"
                      r"create_(?:async_)?engine\(|sql_alchemy_conn|sqlalchemy\.url|SQLALCHEMY_DATABASE_URI|\bclient\s*:")
ORM_EXTS = CONFIG_EXTS | {".ts", ".js", ".xml", ".kts", ".gradle"}


# Files that are not the application, whatever drivers they name: coding-agent tooling and its skills (`.claude/`,
# `.agents/skills/x/scripts/check.py`), and instrumentation or telemetry packages that wrap other programs' drivers
# (`instrumentation/psycopg/`). They say nothing about the database the project itself keeps data in.
NOT_APP_PATH = re.compile(
    r"(^|/)(?:\.agents?|\.claude|\.cursor|\.codex|\.windsurf|\.gemini|\.continue|\.roo|\.cline|\.kiro|\.aider[^/]*|"
    r"\.github/(?:copilot[^/]*|prompts|agents|instructions)|instrumentations?|telemetry)(/|$)", re.I)


def skill_roots(files: list[str]) -> set[str]:
    """Directories of agent skills: a folder that holds a SKILL.md, with everything under it."""
    return {os.path.dirname(f) for f in files if os.path.basename(f).lower() == "skill.md"}


def not_app(rel: str, roots: set[str] | frozenset = frozenset()) -> bool:
    if NOT_APP_PATH.search(rel):
        return True
    d = os.path.dirname(rel)
    while d:
        if d in roots:
            return True
        d = os.path.dirname(d)
    return False


class Evidence:
    """What the repository says about its databases: engine -> source -> the files that say it."""

    SOURCES = ("driver", "import", "compose", "config", "ci", "orm")

    def __init__(self, skip_roots: set[str] | None = None) -> None:
        self.found: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        self.skip_roots = skip_roots or set()

    def note(self, engine: str, source: str, rel: str) -> None:
        files = self.found[engine][source]
        if rel not in files:
            files.append(rel)

    def scan(self, rel: str, text: str, is_test: bool) -> None:
        """Read one text file for evidence. Test code is skipped: a test suite brings its own databases. So are agent
        tooling and instrumentation packages (not_app)."""
        if is_test or not_app(rel, self.skip_roots):
            return
        ext = os.path.splitext(rel)[1]
        if MANIFEST.search(rel):
            if rel.endswith("go.mod"):      # a driver another module pulls in is not one this project uses
                text = "\n".join(line for line in text.split("\n") if "// indirect" not in line)
            if rel.endswith("package.json"):    # the npm packages it depends on, not its scripts or settings
                text = "\n".join(m.group(1) for m in NPM_DEPS.finditer(text))
            for engine, rx in DRIVERS.items():
                if rx.search(text):
                    self.note(engine, "driver", rel)
        for engine, rx in IMPORTS.get(ext, ()):
            if rx.search(text):
                self.note(engine, "import", rel)
        if COMPOSE_FILE.search(rel):
            for engine, rx in IMAGES:
                if rx.search(text):
                    self.note(engine, "compose", rel)
        if ext in CONFIG_EXTS and URL_HINT.search(text):
            for engine, rx in URLS:
                if rx.search(text):
                    self.note(engine, "config", rel)
        if CI_FILE.search(rel):
            for engine, rx in IMAGES:
                if rx.search(text):
                    self.note(engine, "ci", rel)
        if ext in ORM_EXTS and ORM_HINT.search(text):
            for engine, rx in ORM_CONFIG:
                if rx.search(text):
                    self.note(engine, "orm", rel)

    def engines(self, *sources: str) -> set[str]:
        return {e for e, by in self.found.items() if any(by.get(s) for s in sources)}

    def to_dict(self, sample: int = 5) -> dict:
        return {e: {s: {"files": len(f), "examples": f[:sample]} for s, f in sorted(by.items())}
                for e, by in sorted(self.found.items())}


# An embedded engine is a store of its own, not the test or fallback database, when the application leans on
# it: at least this share of the application statements with direct engine evidence are written for it, and
# at least this share of the source files that import a database driver import its driver. A setting:
# `[discover] embedded_store_share`.
EMBEDDED_STORE_SHARE = 0.2


def _servers(engines: set[str], usage: dict[str, int] | None = None, evidence: "Evidence | None" = None) -> set[str]:
    """Server engines when there are any: an embedded engine next to one is the test or fallback database,
    unless the application's own statements and imports lean on it."""
    total = sum((usage or {}).values())
    real = {e for e in engines & EMBEDDED if total and (usage or {}).get(e, 0) >= total * EMBEDDED_STORE_SHARE}
    if evidence is not None and real:
        importing = {e: len(by.get("import") or ()) for e, by in evidence.found.items()}
        files = sum(importing.values())
        real = {e for e in real if files and importing.get(e, 0) >= files * EMBEDDED_STORE_SHARE}
    servers = (engines - EMBEDDED) | real
    return servers or engines


def stores(evidence: Evidence, usage: dict[str, int] | None = None) -> set[str]:
    """The engines the project's drivers say it keeps data in."""
    return _servers(evidence.engines("driver", "import"), usage, evidence)


def infer(evidence: Evidence, migrations: dict[str, int] | None = None, usage: dict[str, int] | None = None) -> tuple[str, str]:
    """(engine, reason) when the evidence names one engine, else ("", why not).

    Drivers decide: what the project depends on or imports is what it can talk to. Compose files and
    connection settings only count when there is no driver evidence at all. With several drivers, the
    dialect of the project's own schema statements settles it when they are all written for one of them
    (`migrations`: engine -> DDL and .sql statements whose syntax names it). Never with ClickHouse among
    the drivers: such a project has two stores, and ClickHouse DDL is the only kind that always shows."""
    drivers = stores(evidence, usage)
    if len(drivers) > 1 and "clickhouse" not in drivers and migrations:
        total = sum(migrations.values())
        engine, n = max(migrations.items(), key=lambda kv: kv[1])
        if engine in drivers and n >= MIN_MIGRATION_STATEMENTS and n >= total * MIGRATION_SHARE:
            return engine, (f"several database drivers ({', '.join(sorted(drivers))}), and the schema statements are "
                            f"written for {engine} ({n} of {total} with dialect syntax)")
    if len(drivers) == 1:
        engine = next(iter(drivers))
        embedded = sorted(evidence.engines("driver", "import") - drivers)
        files = (evidence.found[engine].get("driver") or evidence.found[engine].get("import") or [])[:2]
        reason = f"the only server database driver is {engine} ({', '.join(files)})"
        if embedded:
            reason += f"; {', '.join(embedded)} is embedded and taken as the test or local store"
        return engine, reason
    if len(drivers) > 1:
        return "", ("several database drivers: " + ", ".join(sorted(drivers))
                    + ". Set default_engine under [discover] in codecop.toml, or pass --default-engine, to choose")
    hints = _servers(evidence.engines("compose", "config"))
    if len(hints) == 1:
        engine = next(iter(hints))
        by = evidence.found[engine]
        files = (by.get("compose") or by.get("config") or [])[:2]
        return engine, f"no driver found; compose files and connection settings only name {engine} ({', '.join(files)})"
    if hints:
        return "", "no driver found, and compose files and connection settings name several engines: " + ", ".join(sorted(hints))
    return "", "no database driver, compose service or connection setting found"


# ---- a project that supports several engines with one code base --------------------------------------------
# The evidence that says which engine a project itself runs on by default, in the order it is reported.
CHOICE_SOURCES = ("orm", "config", "compose", "ci")
# Engines the rank stage can examine: among engines the evidence does not tell apart, one of these is taken.
RANKED = ("postgres", "clickhouse")
# Libraries that write SQL for whatever connection they are handed, ClickHouse included: in a project with
# ClickHouse and another store their statements are not given to the other store.
BUILDERS = {"squirrel", "sqlbuilder", "goqu", "kysely", "knex", "bun"}


def choose(evidence: Evidence, usage: dict[str, int] | None = None) -> dict:
    """The engine to read portable statements as in a project whose drivers name several engines.

    A code base that ships drivers for PostgreSQL, MySQL and SQLite sends one statement to whichever is
    configured, so a statement with no dialect of its own is valid on each of them. The rule, in order:
    1. the candidates are the server engines among the project's drivers (an embedded engine only when the
       application leans on it), without ClickHouse: that is a second store, not an alternative;
    2. each candidate is scored by the files outside tests that favour it: ORM and builder settings (`orm`),
       connection settings (`config`), compose services (`compose`) and CI services (`ci`);
    3. the highest score wins; among equals an engine the rank stage examines (postgres) wins, then the
       first by name.
    Returns {engine, alternatives, scores, reason, rule}; engine is "" when there is no candidate. `rule` is
    only (one candidate) | evidence | tie."""
    candidates = sorted(stores(evidence, usage) - {"clickhouse"})
    if not candidates:
        return {"engine": "", "alternatives": [], "scores": {}, "reason": "no server database driver found", "rule": ""}
    scores = {e: {s: len(evidence.found[e].get(s) or ()) for s in CHOICE_SOURCES if evidence.found[e].get(s)} for e in candidates}
    total = {e: sum(by.values()) for e, by in scores.items()}
    # an embedded engine the application leans on is listed as an alternative, and is taken only when there is no server engine
    pool = [e for e in candidates if e not in EMBEDDED] or candidates
    best = min(pool, key=lambda e: (-total[e], RANKED.index(e) if e in RANKED else len(RANKED), e))
    tied = [e for e in pool if total[e] == total[best]]
    if len(candidates) == 1:
        rule, reason = "only", f"{best} is the only server engine among the drivers besides ClickHouse"
    elif len(pool) == 1:
        rule = "evidence"
        reason = f"{best} is the only server engine; {', '.join(e for e in candidates if e != best)} runs inside the process"
    elif len(tied) == 1:
        rule = "evidence"
        said = ", ".join(f"{s} in {n} file{'s' if n != 1 else ''}" for s, n in scores[best].items())
        reason = (f"the project's own settings favour {best} ({said}; "
                  + ", ".join(f"{e} {total[e]}" for e in candidates if e != best) + ")")
    else:
        rule = "tie"
        reason = ((f"the project's settings favour {' and '.join(tied)} equally ({total[best]} file{'s' if total[best] != 1 else ''} each)"
                   if total[best] else "no setting, compose file or CI service favours one engine")
                  + f"; {best} is taken because " + ("the rank stage examines it" if best in RANKED else "it is first by name"))
    return {"engine": best, "alternatives": [e for e in candidates if e != best], "scores": scores, "reason": reason, "rule": rule}
