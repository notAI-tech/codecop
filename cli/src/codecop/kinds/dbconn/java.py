"""The dbconn kind for Java (docs/kinds.md 9a): where a JDBC connection or pool is made, read from the code (tree-sitter)
and from Spring's datasource configuration. Text and syntax only; nothing of the repository runs, `.env` files are never
read, and credentials in a URL or a call are cut out of what is kept.

  hikaricp            `new HikariDataSource(...)`: a pool. Built inside a method that is not a bean, a factory or a start-up
                      method, on a request or job path, it is a pool per call (`per_call`): every call opens a connection.
  jdbc                `DriverManager.getConnection(...)` inside a method: no pool, one connection per call (`per_call`).
  spring-datasource   `spring.datasource.url` (or a `jdbc-url` / `jdbcUrl` key) naming PostgreSQL or ClickHouse in an
                      `application*` / `bootstrap*` properties or YAML file: Spring Boot's HikariCP pool.

What the libraries do by default (general facts, not this repository's): HikariCP's pool is bounded (`maximumPoolSize` 10)
and waits at most `connectionTimeout` (30 s) for a free connection, so neither is a finding; `connectionTimeout` 0 means
"wait forever" (`pool_wait: forever`). pgjdbc has no statement or socket timeout unless one is set (`setQueryTimeout`,
`socketTimeout`, `options=-c statement_timeout`, a JPA `query.timeout`, a Spring transaction `default-timeout`, a MyBatis
`defaultStatementTimeout`): the kind's `no_statement_timeout` risk.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from ...discover.base import read_text

TRIGGER = re.compile(r"HikariDataSource|DriverManager")
# a bound on a statement or on the socket it waits on, in the words Java code and configuration use
TIMEOUT_WORDS = re.compile(r"setQueryTimeout|queryTimeout|query[._-]timeout|defaultStatementTimeout|default-statement-timeout|"
                           r"socketTimeout|socket-timeout|transaction\.default-timeout|@Transactional\([^)]*\btimeout\b")
TIMEOUT_FILES = (".java", ".kt", ".properties", ".xml", ".yml", ".yaml", ".gradle", ".kts")
CONFIG_EXT = (".properties", ".xml")
SPRING_CONFIG = re.compile(r"(^|/)(application|bootstrap)[\w.-]*\.(properties|ya?ml)$")
URL_KEY = re.compile(r"(?i)\b(?:jdbc-?url|url)\s*[:=]\s*\S*jdbc:(postgresql|clickhouse|ch):")
# a datasource URL taken from the environment (`spring.datasource.url=${DATABASE_URL}`): the build's one JDBC driver says the engine
ENV_URL_KEY = re.compile(r"(?i)^\s*(?:spring\.datasource\.(?:[\w-]+\.)?(?:jdbc-?url|url)\s*[:=]|(?:jdbc-?url|url)\s*:)\s*[\"']?\$\{[^}:]+\}")
POOL_LINE = re.compile(r"(?i)hikari|pool|timeout")
ENGINE_OF = {"postgresql": "postgres", "clickhouse": "clickhouse", "ch": "clickhouse"}
DRIVERS = {"postgres": re.compile(r"jdbc:postgresql:|org\.postgresql|PGSimpleDataSource|PGPoolingDataSource"),
           "clickhouse": re.compile(r"jdbc:(clickhouse|ch):|com\.clickhouse|ru\.yandex\.clickhouse"),
           "other": re.compile(r"jdbc:(mysql|mariadb|sqlserver|oracle|h2|hsqldb|sqlite|db2|derby):")}
BUILD_DRIVERS = {"postgres": re.compile(r"org\.postgresql"), "clickhouse": re.compile(r"com\.clickhouse|clickhouse-jdbc"),
                 "other": re.compile(r"mysql-connector|com\.mysql|mariadb-java-client|mssql-jdbc|ojdbc|com\.h2database|org\.hsqldb|"
                                     r"sqlite-jdbc|org\.xerial")}
BEAN = re.compile(r"@(Bean|PostConstruct|Produces|Provides|Singleton|ApplicationScoped|Startup)\b")
# a method that opens its own connection once or to look at the database, not per unit of work
ONE_OFF_METHOD = re.compile(r"(?i)^(main|init\w*|set_?up\w*|migrat\w*|health\w*|ping\w*|check\w*|is(Alive|Healthy|Up|Ready)\w*|"
                            r"wait(For|Until)\w*|test\w*|validate\w*)$")
POOL_FACTORY = re.compile(r"^(create\w*|build\w*|new\w*|make\w*|configure\w*|initialize\w*|start\w*|open\w*|\w*DataSource|"
                          r"\w*Pool|\w*Factory)$")


def redact(text: str) -> str:
    """The call or configuration text without what could be a credential: user and password in a URL or a parameter, and
    every string literal after a JDBC URL in `getConnection(url, user, password)`."""
    text = re.sub(r"://[^/\s:@\"']+:[^@\s\"']+@", "://", text)
    text = re.sub(r"(?i)\b(password|passwd|pwd|secret|token|user(?:name)?)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&;,)\"']+)", r"\1\2...", text)
    text = re.sub(r"(?i)(set(?:Password|Username)\s*\()\s*\"[^\"]*\"", r'\1"..."', text)
    return re.sub(r"(getConnection\s*\(\s*[^,()]+),.*\)", r"\1, ...)", text, flags=re.S)


def repo_engines(root: Path) -> set[str]:
    """The JDBC drivers the build files name (pom.xml, build.gradle, build.gradle.kts, at most three levels down)."""
    out: set[str] = set()
    root = Path(root)
    for pat in ("pom.xml", "build.gradle", "build.gradle.kts", "*/pom.xml", "*/build.gradle", "*/build.gradle.kts",
                "*/*/pom.xml", "*/*/build.gradle", "*/*/build.gradle.kts"):
        for p in list(root.glob(pat))[:50]:
            text = read_text(p) or ""
            out |= {eng for eng, rx in BUILD_DRIVERS.items() if rx.search(text)}
    return out


def _engine(call: str, src: str, repo: set[str]) -> str:
    """The engine a connection is to: the call's own URL, else the file's driver, else the build's when it names one."""
    for text in (call, src):
        hit = {eng for eng, rx in DRIVERS.items() if rx.search(text)}
        if len(hit) == 1:
            return hit.pop()
        if hit:
            return ""
    return next(iter(repo)) if len(repo) == 1 else ""


def _int(rx: str, text: str) -> int | None:
    m = re.search(rx, text)
    try:
        return int(m.group(1).replace("_", "")) if m else None
    except ValueError:
        return None


def code_sites(root: Path, files: list[str], cfg: dict, test_path, pool_guard) -> list[dict]:
    from ..calls.extract import _java_chain_top, _java_creation, _java_method
    from ..regex.extract import _ancestors, _line, _t, _walk, parser
    out: list[dict] = []
    repo = None
    for rel in files:
        if test_path.search(rel):
            continue
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        if repo is None:
            repo = repo_engines(root)
        tree = parser("java").parse(src.encode())
        lines = src.splitlines()
        for n in _walk(tree.root_node):
            made = _java_creation(n) if n.type in ("object_creation_expression", "method_invocation") else ""
            if re.fullmatch(r"new (?:[\w.]+\.)?HikariDataSource", made):
                client = "hikaricp"
            elif made == "DriverManager.getConnection" or made.endswith(".DriverManager.getConnection"):
                client = "jdbc"
            else:
                continue
            ln = _line(n)
            call = "\n".join(lines[ln - 1: min(n.end_point[0] + 1, ln - 1 + int(cfg["max_call_lines"]))])
            eng = _engine(call, src, repo)
            if eng not in ("postgres", "clickhouse"):
                continue
            m = _java_method(n)
            in_method = m is not None and m.type == "method_declaration"
            name = _t(m.child_by_field_name("name")) if in_method else ""
            head = _t(m)[: max(0, _t(m).find("{"))] if in_method else ""
            once = not in_method or bool(BEAN.search(head)) or bool(ONE_OFF_METHOD.match(name))
            if client == "hikaricp" and not once:
                # a pool handed back, kept on the object or built behind a null check is built once by its owner
                top = _java_chain_top(n)
                for a in _ancestors(top):
                    if a == m:
                        break
                    if a.type == "return_statement" or (a.type == "if_statement" and "null" in _t(a.child_by_field_name("condition"))) or \
                            (a.type == "assignment_expression" and re.match(r"(this\.)?\w+$", _t(a.child_by_field_name("left")))
                             and not re.search(rf"\b[\w<>.]+\s+{re.escape(_t(a.child_by_field_name('left')))}\s*=", _t(m))):
                        once = True
                        break
                once = once or bool(POOL_FACTORY.match(name))
            scope = _t(m) if in_method else src            # the pool's settings are set where it is built
            settings = {k: v for k, v in (("maximum_pool_size", _int(r"setMaximumPoolSize\(\s*([\d_]+)", scope)),
                                          ("connection_timeout_ms", _int(r"setConnectionTimeout\(\s*([\d_]+)", scope))) if v is not None}
            out.append({"file": rel, "line": ln, "language": "java", "client": client, "engine": eng, "call": redact(call)[:3000],
                        "nullpool": False, "in_function": in_method, "function": name, "file_sets_max_open": True, "file_has_tasks": False,
                        "indented": True, "pool_guard": pool_guard(src, client, call), "own_timeout": bool(TIMEOUT_WORDS.search(call)),
                        "per_call": not once, "settings": settings,
                        "per_call_how": ("DriverManager.getConnection in the method: no pool" if client == "jdbc"
                                         else "a HikariCP pool built in the method"),
                        "pool_wait": "forever" if client == "hikaricp" and settings.get("connection_timeout_ms") == 0 else ""})
    return out


def config_sites(root: Path, cfg: dict, test_path, skip_dirs) -> list[dict]:
    """Spring datasource configuration: one site per JDBC URL of PostgreSQL or ClickHouse, with the pool lines of its file."""
    out: list[dict] = []
    root = Path(root)
    repo = repo_engines(root)
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
        for f in files:
            rel = str((Path(dirpath) / f).relative_to(root))
            if not SPRING_CONFIG.search(rel) or test_path.search(rel):
                continue
            try:
                if (root / rel).stat().st_size > 2_000_000:
                    continue
            except OSError:
                continue
            text = read_text(root / rel) or ""
            lines = text.splitlines()
            pool = [ln.strip() for ln in lines if POOL_LINE.search(ln) and not ln.lstrip().startswith("#")][:12]
            for i, line in enumerate(lines):
                m = URL_KEY.search(line)
                if line.lstrip().startswith("#"):
                    continue
                if m:
                    eng = ENGINE_OF[m.group(1)]
                elif ENV_URL_KEY.search(line) and len(repo) == 1 and "datasource" in text and "jdbc:" not in line:
                    eng = next(iter(repo))
                else:
                    continue
                if eng not in ("postgres", "clickhouse"):
                    continue
                settings = {k: v for k, v in (("maximum_pool_size", _int(r"(?i)maximum-?pool-?size\s*[:=]\s*([\d_]+)", text)),
                                              ("connection_timeout_ms", _int(r"(?i)connection-?timeout\s*[:=]\s*([\d_]+)", text))) if v is not None}
                call = redact("\n".join([line.strip()] + [p for p in pool if p != line.strip()]))
                out.append({"file": rel, "line": i + 1, "language": "java", "client": "spring-datasource", "engine": eng,
                            "call": call[:3000], "nullpool": False, "in_function": False, "function": "", "file_sets_max_open": True,
                            "file_has_tasks": False, "indented": False, "pool_guard": None, "per_call": False, "settings": settings,
                            "own_timeout": bool(TIMEOUT_WORDS.search(text) or re.search(r"statement_timeout", text)),
                            "pool_wait": "forever" if settings.get("connection_timeout_ms") == 0 else ""})
    return out


def sites(root: Path, by_lang: dict, cfg: dict, test_path, pool_guard, skip_dirs) -> list[dict]:
    files = list((by_lang or {}).get("java") or [])
    if not files:
        return []
    return code_sites(Path(root), files, cfg, test_path, pool_guard) + config_sites(Path(root), cfg, test_path, skip_dirs)


__all__ = ["sites", "redact", "TIMEOUT_WORDS", "TIMEOUT_FILES", "CONFIG_EXT"]
