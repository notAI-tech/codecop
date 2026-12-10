"""The dbconn kind: how the application connects to its database, and what it leaves unbounded.

Discovery finds where a database client or pool is built (SQLAlchemy `create_engine` / `create_async_engine`, asyncpg,
psycopg and its pools, Go `pgxpool` / `pgx.Connect` / `database/sql` (`sql.Open`, `sql.OpenDB` with bun's `pgdriver`),
node-postgres `Pool` / `Client`, postgres.js, Prisma, the ClickHouse JS client) and reads the call's own options. Then the
repository (code, SQL, YAML and TOML; never `.env` files) is searched for the settings that bound a statement or a
session: `statement_timeout` (or a driver's own: asyncpg `command_timeout`, node-postgres `query_timeout`), `lock_timeout`,
`idle_in_transaction_session_timeout`, ClickHouse `max_execution_time`.

  no_statement_timeout   a PostgreSQL client and no statement timeout anywhere: a slow statement (a lock wait, a plan
                         gone bad) holds its connection and its worker until it ends. harm: correctness ("can hang").
  no_max_execution_time  a ClickHouse client with no `max_execution_time` (a client `request_timeout` gives up on the
                         answer, the server keeps running the query). harm: correctness.
  unbounded_pool         Go `database/sql` with no `SetMaxOpenConns` in its file: every concurrent request opens a
                         connection, up to the server's limit. harm: correctness.
  connection_per_task    a SQLAlchemy `NullPool` engine (or a driver `connect` inside a function) on a job, consumer or
                         request path: a new connection, its handshake and its server process, for every task. harm:
                         speed. The only one measured: N statements each on a new connection against N on one connection,
                         in a PostgreSQL sandbox (the transaction kind's), per-call time beyond the spread. Also a
                         Django settings module with no CONN_MAX_AGE (django.py): a connection per request.

The first three are risk findings ("Needs another fix", nothing measured: the fix is a setting); they are never wins.
SQLite's busy timeout and WAL are the transaction kind's (`sqlite_no_wal_timeout`).
"""

from __future__ import annotations

import re
import statistics
import time
from pathlib import Path

from .. import Kind, finding, measure, outcome, proof, register, sameness

SCENARIOS = ("no_statement_timeout", "no_max_execution_time", "unbounded_pool", "connection_per_task", "no_pool_wait_timeout")
DEFAULTS = {"calls": 40, "runs": 5, "min_gain": 1.3, "max_sites": 2000, "max_call_lines": 40}
CLIENTS = [
    # (language, regex of the call, client, engine)
    ("python", re.compile(r"\b(create_async_engine|create_engine)\s*\("), "sqlalchemy", "sql"),
    ("python", re.compile(r"\basyncpg\.(create_pool|connect)\s*\("), "asyncpg", "postgres"),
    ("python", re.compile(r"\b(psycopg2?\.connect|psycopg\.AsyncConnection\.connect|(?:Async)?ConnectionPool)\s*\("), "psycopg", "postgres"),
    ("go", re.compile(r"\bpgxpool\.(New|NewWithConfig)\s*\("), "pgxpool", "postgres"),
    ("go", re.compile(r"\bpgx\.Connect(?:Config)?\s*\("), "pgx", "postgres"),
    ("go", re.compile(r"\bsql\.Open(?:DB)?\s*\("), "database/sql", "sql"),
    ("go", re.compile(r"\bgorm\.Open\s*\("), "gorm", "sql"),       # GORM keeps a database/sql pool underneath
    ("typescript", re.compile(r"\bnew\s+(?:pg\.)?(Pool|Client)\s*\("), "node-postgres", "postgres"),
    ("typescript", re.compile(r"\bnew\s+PrismaClient\s*\("), "prisma", "sql"),
    ("typescript", re.compile(r"\bcreateClient\s*\("), "clickhouse-js", "clickhouse"),
    ("typescript", re.compile(r"=\s*postgres\s*\("), "postgres.js", "postgres"),
]
LANG_OF = {"javascript": "typescript", "typescript": "typescript", "python": "python", "go": "go"}
TIMEOUT_WORDS = {"postgres": re.compile(r"statement_timeout|command_timeout|query_timeout|statementTimeout|StatementTimeout"),
                 "clickhouse": re.compile(r"max_execution_time")}
OTHER_WORDS = {"lock_timeout": re.compile(r"lock_timeout"), "idle_in_transaction_session_timeout": re.compile(r"idle_in_transaction_session_timeout")}
CONFIG_EXT = (".sql", ".yaml", ".yml", ".toml", ".ini", ".conf", ".json", ".prisma")
ONE_OFF_PATH = re.compile(r"/(?:migrations?|scripts?|seeds?|seeders?|tools?|bin|examples?|benchmarks?|health-?checks?)/|/cmd/(?!server|api|app|web)[\w-]+/"
                          r"|/(?:seeds?|seeders?|seed[_-][\w-]*|fixtures?)\.(?:[cm]?[jt]s|py|rb)$", re.I)
SKIP_DIRS = {"node_modules", "vendor", ".git", "dist", "build", "target", ".venv", "venv", "__pycache__", ".next"}
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|testdata|fixtures|e2e|examples?|scripts?|testservice|testutils?|testing|testhelpers?|mocks?)(/|$)"
                       r"|_test\.go$|\.(test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$|(^|/)conftest\.py$")


def settings_of(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (cfg or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            out[k] = type(DEFAULTS[k])(v)
    return out


def _call_text(lines: list[str], i: int, max_lines: int) -> str:
    """The call starting on line i, up to its closing parenthesis (at most max_lines lines)."""
    depth, out = 0, []
    started = False
    for line in lines[i:i + max_lines]:
        out.append(line)
        for c in line:
            if c == "(":
                depth += 1
                started = True
            elif c == ")":
                depth -= 1
        if started and depth <= 0:
            break
    return "\n".join(out)


def _engine_of(client: str, text: str, file_text: str) -> str:
    if client == "gorm":
        # the dialector is often chosen above the call (`dialector = postgres.Open(dsn)`): the file's PostgreSQL driver says so
        return "postgres" if re.search(r"gorm\.io/driver/postgres|\bpostgres\.(?:Open|New)\(", file_text) else "other"
    if client == "database/sql":
        # the driver named in the call decides; the file's other drivers do not (one file often opens several)
        if re.search(r"sql\.Open\(\s*\"(?:mysql|sqlite3?|sqlserver|mssql|clickhouse)\"", text) or re.search(r"sqlite|mysql", text, re.I):
            return "other"
        if re.search(r"pgdriver|\"pgx\"|\"postgres\"|pq\.|stdlib\.", text):
            return "postgres"
    if client == "sqlalchemy" or client == "database/sql" or client == "prisma":
        if re.search(r"postgres|asyncpg|psycopg|pgdriver|\"pgx\"|lib/pq|pgdialect", text + file_text[:20000], re.I):
            return "postgres"
        if re.search(r"sqlite", text, re.I):
            return "sqlite"
        if re.search(r"mysql", text, re.I):
            return "mysql"
        return "postgres" if client != "database/sql" else ""
    return dict((c[2], c[3]) for c in CLIENTS)[client]


def discover_sites(root: Path, by_lang: dict, cfg: dict) -> list[dict]:
    out = []
    for lang, files in (by_lang or {}).items():
        lk = LANG_OF.get(lang)
        if not lk:
            continue
        for rel in files:
            if TEST_PATH.search(rel):
                continue
            try:
                text = (Path(root) / rel).read_text(errors="replace")
            except OSError:
                continue
            if lk == "typescript" and "createClient" in text and "@clickhouse/client" not in text:
                text_ch = False
            else:
                text_ch = True
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.lstrip().startswith(("#", "//", "*")):
                    continue
                for l2, rx, client, _eng in CLIENTS:
                    if l2 != lk or not rx.search(line):
                        continue
                    if client == "clickhouse-js" and not text_ch:
                        continue
                    if client == "node-postgres" and not re.search(r"from\s+['\"]pg['\"]|require\(['\"]pg['\"]\)", text):
                        continue
                    if client == "postgres.js" and not re.search(r"from\s+['\"]postgres['\"]", text):
                        continue
                    call = _call_text(lines, i, int(cfg["max_call_lines"]))
                    eng = _engine_of(client, call, text)
                    if eng not in ("postgres", "clickhouse"):
                        continue
                    # a connection opened and closed by the same function (a health check of another database, a
                    # one-off tool): not the application's pool; its deadline is its context's
                    after = "\n".join(lines[i:i + 12])
                    if re.search(r"\bdefer\s+\w+\.Close\(\)|\bawait\s+\w+\.(?:end|close)\(\)|\.close\(\)\s*$", after, re.M) and lk != "python":
                        continue
                    fn_level = bool(re.match(r"^\s+", line)) and lk != "go" or (lk == "go")
                    out.append({"file": rel, "line": i + 1, "language": lang, "client": client, "engine": eng, "call": call[:3000],
                                "nullpool": bool(re.search(r"\bNullPool\b", call)),
                                "in_function": _in_function(lines, i, lk), "file_sets_max_open": "SetMaxOpenConns" in text,
                                "file_has_tasks": bool(re.search(r"@(?:\w+\.)?(?:task|shared_task)\b|\bcelery\b|@router\.|@app\.(?:get|post)", text)),
                                "indented": fn_level, "pool_guard": pool_guard(text, client, call)})
                    break
    # Java and Rust: a module per language (java.py: HikariCP, Spring datasource config, JDBC; rust.py: sqlx, deadpool, bb8)
    from . import django, java, rust
    out += java.sites(Path(root), by_lang, cfg, TEST_PATH, pool_guard, SKIP_DIRS)
    out += rust.sites(Path(root), by_lang, cfg, TEST_PATH, pool_guard)
    out += django.sites(Path(root), by_lang, cfg, TEST_PATH)      # django.py: DATABASES with no connection kept between requests
    return out[: int(cfg["max_sites"])]


# what makes "reuse a pool" the wrong fix for a client built per task or with no pool on purpose
LOOP_PER_TASK = re.compile(r"\basyncio\.run\s*\(|\bnew_event_loop\s*\(|\brun_until_complete\s*\(")
PROCESS_PER_TASK = re.compile(r"\bos\.fork\s*\(|\bmultiprocessing\.(?:get_context\([^)]*\)\.)?Process\s*\(|\bProcessPoolExecutor\s*\("
                              r"|max_tasks_per_child\s*=\s*1\b|maxtasksperchild\s*=\s*1\b|worker_max_tasks_per_child\s*=\s*1\b")
ASYNC_CLIENT = re.compile(r"create_async_engine|asyncpg|AsyncConnection|AsyncConnectionPool|\+asyncpg|\+psycopg_async")
POOL_WORD = re.compile(r"\bNullPool\b|\bpool(?:ing|ed|s)?\b|\bconnection per\b", re.I)
WHY_WORD = re.compile(r"\bwhy\b|\bbecause\b|\bavoid(?:s|ing)?\b|\bso that\b|\bon purpose\b|\bdeliberately\b|\binstead of\b"
                      r"|\bwould break\b|\bbreaks?\b|\bdifferent (?:event )?loop\b", re.I)


def _comments(text: str) -> list[str]:
    """The file's comment lines and docstring / block-comment texts (where code states its choices)."""
    out = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(("#", "//", "*"))]
    out += [m.group(2) for m in re.finditer(r'("""|\'\'\'|/\*)(.*?)(\1|\*/)', text, re.S)]
    return out


def pool_guard(text: str, client: str, call: str) -> dict | None:
    """Why a shared pool would be the wrong fix for this client, or None. `loop_per_task`: an async client in a file that
    starts an event loop per task (asyncio.run): a pooled connection stays bound to the loop that made it and the next
    task's loop cannot use it. `process_per_task`: a process per task (fork, a process pool, one task per child): the
    pool dies with the task. `stated`: a comment or docstring of the file explains its pool choice (the authors decided)."""
    out: dict = {}
    if LOOP_PER_TASK.search(text) and (ASYNC_CLIENT.search(call) or ASYNC_CLIENT.search(text[:20000]) or client == "asyncpg"):
        out["loop_per_task"] = True
    if PROCESS_PER_TASK.search(text):
        out["process_per_task"] = True
    for c in _comments(text):
        for part in re.split(r"(?<=[.!?])\s+|\n\s*\n", c):
            if POOL_WORD.search(part) and WHY_WORD.search(part):
                out["stated"] = " ".join(part.split())[:240]
                break
        if out.get("stated"):
            break
    return out or None


def pool_guard_words(g: dict) -> str:
    parts = []
    if g.get("loop_per_task"):
        parts.append("each task runs its own event loop (asyncio.run): a pooled connection stays bound to the loop that opened it")
    if g.get("process_per_task"):
        parts.append("each task runs in its own process: a pool would not outlive the task")
    if g.get("stated"):
        parts.append(f"the code states its choice: \"{g['stated']}\"")
    return "; ".join(parts)


def _in_function(lines: list[str], i: int, lang: str) -> bool:
    """The call is inside a function body (not built once at module level)."""
    if lang == "python":
        indent = len(lines[i]) - len(lines[i].lstrip())
        if indent == 0:
            return False
        for j in range(i - 1, -1, -1):
            s = lines[j]
            if s.strip() and len(s) - len(s.lstrip()) < indent:
                return bool(re.match(r"\s*(async\s+)?def\b", s))
        return False
    return True


def evidence(root: Path, by_lang: dict) -> dict:
    """Where the repository sets each bounding setting: {setting: [file:line, ...]} (code, SQL, config; never .env)."""
    found: dict[str, list[str]] = {"postgres": [], "clickhouse": [], **{k: [] for k in OTHER_WORDS}}
    files = [f for fs in (by_lang or {}).values() for f in fs]
    root = Path(root)
    from . import java
    has_java = bool((by_lang or {}).get("java"))
    for p in _config_files(root, CONFIG_EXT + java.CONFIG_EXT if has_java else CONFIG_EXT):
        files.append(str(p.relative_to(root)))
    for rel in dict.fromkeys(files):
        if "/.env" in "/" + rel or rel.startswith(".env"):
            continue
        try:
            text = (root / rel).read_text(errors="replace")
        except OSError:
            continue
        if not re.search(r"timeout|max_execution_time", text):
            continue
        for i, line in enumerate(text.splitlines()):
            for key, rx in list(TIMEOUT_WORDS.items()) + list(OTHER_WORDS.items()):
                if rx.search(line) and len(found[key]) < 20:
                    found[key].append(f"{rel}:{i + 1}")
            if has_java and rel.endswith(java.TIMEOUT_FILES) and java.TIMEOUT_WORDS.search(line) and len(found["postgres"]) < 20 \
                    and f"{rel}:{i + 1}" not in found["postgres"]:
                found["postgres"].append(f"{rel}:{i + 1}")       # setQueryTimeout, socketTimeout, a JPA or Spring timeout
    return found


def _config_files(root: Path, exts=CONFIG_EXT):
    import os
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.endswith(exts) and not f.startswith(".env"):
                p = Path(dirpath) / f
                try:
                    if p.stat().st_size <= 2_000_000:
                        yield p
                except OSError:
                    continue


def classify(sites: list[dict], ev: dict) -> list[dict]:
    out = []
    for s in sites:
        call = s.get("call") or ""
        if s["engine"] == "postgres":
            own = bool(TIMEOUT_WORDS["postgres"].search(call)) or bool(s.get("own_timeout"))
            if not own and not ev.get("postgres") and not s.get("per_request"):
                missing = ["statement_timeout"] + [k for k in OTHER_WORDS if not ev.get(k)]
                out.append({**s, "scenario": "no_statement_timeout", "missing": missing})
            if s["client"] in ("database/sql", "gorm") and not s.get("file_sets_max_open"):
                out.append({**s, "scenario": "unbounded_pool"})
            per_task = (s["client"] == "sqlalchemy" and s.get("nullpool") and s.get("file_has_tasks")) or \
                       (s["client"] in ("asyncpg", "psycopg", "pgx", "node-postgres") and s.get("in_function")
                        and not re.search(r"pool", call, re.I) and s.get("on_path")) or \
                       bool(s.get("per_call") and s.get("on_path")) or \
                       bool(s.get("per_request"))      # java.py, rust.py: built in a function that runs per task; django.py: per request
            if per_task:
                out.append({**s, "scenario": "connection_per_task"})
            if s.get("pool_wait") == "forever":
                out.append({**s, "scenario": "no_pool_wait_timeout"})
        elif s["engine"] == "clickhouse":
            if not TIMEOUT_WORDS["clickhouse"].search(call) and not ev.get("clickhouse"):
                out.append({**s, "scenario": "no_max_execution_time",
                            "client_timeout": bool(re.search(r"request_timeout", call))})
    return out


@register
class DbConn(Kind):
    name = "dbconn"
    label = "Database connections"
    one = "database connection"
    prefix = "DC"
    items_per_call = 6
    # one harm for every scenario of the kind: the finding's reason says which bound is missing (a statement timeout, a
    # pool limit, a connection per task); a bounded pool is never called unbounded here
    harm_is_bug = False
    harm_words = {"correctness": "can hang or run out of connections: a statement, the pool or a connection per task is not bounded (the reason says which)"}
    reasons = {
        # read from the code, never measured: worth a look (flagged as a risk), not "Problem found, no fix yet"
        "dbconn.no_statement_timeout": ("not_judged", "can hang: no statement timeout is set in the code, the connection options or the SQL"),
        "dbconn.no_max_execution_time": ("not_judged", "can hang: no max_execution_time; a client timeout leaves the server running"),
        "dbconn.unbounded_pool": ("not_judged", "no limit on open connections (database/sql's default)"),
        "dbconn.no_pool_wait_timeout": ("not_judged", "can hang: a task waits for a free pooled connection with no time limit"),
        "dbconn.connection_measured": ("not_judged", "connection cost measured; the sandbox could not show a gain beyond the spread"),
        "dbconn.pool_breaks_task": ("blocked", "a new connection per task costs time, and a shared pool is the wrong fix here: "
                                              "the task's event loop or process does not outlive it, or the code states why it has none"),
    }
    measures = {"time_per_call": ("time per statement, connection included", "ms"),
                "connections_opened": ("connections opened", "count")}

    def discover(self, ctx):
        cfg = settings_of(ctx.settings)
        sites = discover_sites(ctx.root, ctx.by_lang, cfg)
        ev = {k: v[:5] for k, v in evidence(ctx.root, ctx.by_lang).items()}
        for s in sites:
            from .. import site_id
            s["id"] = site_id(self.name, s["file"], s["client"], f"{s['line']}:{s['call'][:200]}")
            s["repo_settings"] = ev      # where the repository sets each bounding setting (discovery writes no file of its own)
        return sites

    def rules(self, ctx, sites):
        ev = next((s["repo_settings"] for s in sites if isinstance(s.get("repo_settings"), dict)), None)
        if ev is None:
            ev = evidence(ctx.root, {})
        for s in sites:
            s["on_path"] = any((o or {}).get("kind") in ("http", "consumer", "job", "workflow", "activity") for o in s.get("origins") or [])
        out = []
        # the application's own connections: command-line tools, scripts and migrations are set aside
        # by path, not by the traced role: a client built at module level has no caller of its own, so its traced role
        # says nothing about the code that imports it
        sites = [s for s in sites if not ONE_OFF_PATH.search("/" + (s.get("file") or ""))]
        for c in classify(sites, ev):
            c = dict(c)
            c["site_id"] = c["id"]
            c["id"] = c["id"]
            c["ask"] = False
            c["evidence"] = {k: v[:5] for k, v in ev.items() if v}
            out.append(c)
        # one finding per site and scenario: the pipeline keys on `id`
        seen, uniq = set(), []
        for c in out:
            key = (c["id"], c["scenario"])
            if key in seen:
                continue
            seen.add(key)
            uniq.append(c)
        return uniq

    def verify(self, ctx, cands):
        cfg = settings_of(ctx.settings)
        found = []
        measured = None
        if any(c["scenario"] == "connection_per_task" for c in cands):
            measured = _measure_connections(cfg, ctx.say)
        for c in cands:
            sc = c["scenario"]
            site = {"file": c["file"], "line": c["line"], "symbol": c.get("client")}
            fid = c["id"] + {"unbounded_pool": "p", "no_pool_wait_timeout": "w"}.get(sc, "c" if sc == "connection_per_task" and c.get("per_call") else "")
            if sc == "connection_per_task":
                found.append(self._per_task(c, measured, cfg, site, fid))
                continue
            reason = f"dbconn.{sc}"
            title = {"no_statement_timeout": f"Can hang: no statement timeout ({c['client']})",
                     "no_max_execution_time": "Can hang: no max_execution_time (ClickHouse client)",
                     "unbounded_pool": "No limit on open database connections (database/sql)",
                     "no_pool_wait_timeout": f"Can hang: no time limit on waiting for a pooled connection ({c['client']})"}[sc]
            ev = {"client": c["client"], **({"missing": c["missing"]} if c.get("missing") else {}),
                  **({"client_timeout_only": True} if c.get("client_timeout") else {}),
                  "searched": "code, connection options, SQL, YAML/TOML (no .env)"}
            fix = {"no_statement_timeout": "statement_timeout (and lock_timeout, idle_in_transaction_session_timeout) on the connection or the role",
                   "no_max_execution_time": "clickhouse_settings: { max_execution_time: <seconds> }",
                   "unbounded_pool": "db.SetMaxOpenConns(n); db.SetMaxIdleConns(n)",
                   "no_pool_wait_timeout": ("a positive connectionTimeout (HikariCP's default is 30 s; 0 waits forever)" if c.get("language") == "java"
                                            else "Pool::builder(..).wait_timeout(Some(..)).runtime(..) (deadpool sets no timeout by default)")}[sc]
            found.append(finding(self.name, id=fid, title=title, site=site,
                                 outcome=outcome(self.name, "not_judged", reason, source="claimed", evidence=ev, next_step="set_connection_limit"),
                                 harm="correctness", severity="medium", confidence="medium",
                                 summary=self.reasons[reason][1], fix={"change": sc, "before": c["call"][:600], "after": fix},
                                 extra={"scenario": sc, "client": c["client"], "engine": c["engine"],
                                        **({"settings": c["settings"]} if c.get("settings") else {})}))
        return found

    def _per_task(self, c, m, cfg, site, fid):
        guard = c.get("pool_guard")
        if guard and (not m or m.get("error")):
            # not measured, and the fix would be wrong anyway: said as the risk it is, with the reason
            oc = outcome(self.name, "not_judged", "sandbox_could_not_run", source="claimed",
                         evidence={"pool_guard": guard, "why": pool_guard_words(guard), "error": (m or {}).get("error", "")[:200]},
                         next_step="read_the_code_choice")
            return finding(self.name, id=fid, title="A new database connection per task", site=site, outcome=oc, harm="speed",
                           severity="low", confidence="medium", summary=self.reasons["dbconn.pool_breaks_task"][1],
                           fix={"change": "reuse_a_pool", "before": c["call"][:600], "after": "not a shared pool: " + pool_guard_words(guard)},
                           extra={"scenario": "connection_per_task", "client": c["client"], "pool_guard": guard})
        if not m or m.get("error"):
            oc = outcome(self.name, "not_judged", "sandbox_could_not_run", source="claimed", evidence={"error": (m or {}).get("error", "")[:200]})
            return finding(self.name, id=fid, title="A new database connection per task", site=site, outcome=oc, harm="speed",
                           extra={"scenario": "connection_per_task", "client": c["client"]})
        b, a = m["new_connection_ms"], m["pooled_ms"]
        gain = statistics.median(b) / max(statistics.median(a), 1e-6)
        win = min(b) > max(a) and gain >= float(cfg["min_gain"])
        ev = {"calls": m["calls"], "median_ms": [round(statistics.median(b), 3), round(statistics.median(a), 3)]}
        if guard and not win:
            oc = outcome(self.name, "not_judged", "dbconn.connection_measured", source="sandbox", evidence={**ev, "pool_guard": guard})
        elif guard:
            # measured, and the fix it measures (one pool per worker) would break this code: a risk, never Fixed
            oc = outcome(self.name, "blocked", "dbconn.pool_breaks_task", source="sandbox",
                         evidence={**ev, "pool_guard": guard, "why": pool_guard_words(guard)},
                         next_step="read_the_code_choice")
            win = False
        else:
            oc = outcome(self.name, "fixed" if win else "not_judged", "verified" if win else "dbconn.connection_measured", source="sandbox",
                         evidence=ev, next_step="reuse_a_pool" if win else "")
        p = proof(source="sandbox", measures=[
            measure("time_per_call", "ms", round(statistics.median(b), 3), round(statistics.median(a), 3), spread_before=(min(b), max(b)),
                    spread_after=(min(a), max(a)), runs=len(b)),
            measure("connections_opened", "count", m["calls"], 1)],
            same=sameness("same_output", True, compared=m["calls"], basis="SELECT 1 per call, the same answer"),
            runtime={"engine": "postgres", "version": m.get("version", ""), "settings": {"auth": "trust (no password, no TLS): a lower bound",
                                                                                      "network": m.get("network") or "loopback"}})
        return finding(self.name, id=fid, title="A new database connection per task", site=site, outcome=oc, proof=p, harm="speed",
                       severity="medium" if win else "low", confidence="medium",
                       summary=f"each task opens its own connection ({c['client']}, {c.get('per_call_how') or 'NullPool or connect in the function'}): "
                               f"{statistics.median(b):.2f} ms per statement against {statistics.median(a):.2f} ms on a reused connection"
                               + (f"; a shared pool is the wrong fix here: {pool_guard_words(guard)}" if guard else ""),
                       fix={"change": "reuse_a_pool", "before": c["call"][:600],
                            "after": ("not a shared pool: " + pool_guard_words(guard)) if guard else c.get("fix_after") or "one engine with a bounded pool per worker process"},
                       extra={"scenario": "connection_per_task", "client": c["client"], **({"pool_guard": guard} if guard else {})})


def _measure_connections(cfg: dict, say) -> dict:
    """ms per call of `SELECT 1` on a new connection each time against the same on one connection (pg8000, loopback)."""
    try:
        from ..transaction.sandbox import PgSandbox
    except Exception as e:      # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    n, runs = int(cfg["calls"]), int(cfg["runs"])
    try:
        with PgSandbox({"memory": "256m"}) as sb:
            db = sb.db("postgres")
            fresh, pooled = [], []
            for _ in range(runs):
                t0 = time.perf_counter()
                for _ in range(n):
                    c = db._raw()
                    c.run("SELECT 1")
                    c.close()
                fresh.append((time.perf_counter() - t0) * 1000 / n)
                c = db._raw()
                t0 = time.perf_counter()
                for _ in range(n):
                    c.run("SELECT 1")
                pooled.append((time.perf_counter() - t0) * 1000 / n)
                c.close()
            return {"calls": n, "new_connection_ms": [round(x, 3) for x in fresh], "pooled_ms": [round(x, 3) for x in pooled], "version": sb.version,
                    "network": "loopback" if sb.host == "127.0.0.1" else "a container network (hosted job)"}
    except Exception as e:      # noqa: BLE001 -- no runtime, no image: said, not guessed
        say(f"dbconn: the connection sandbox did not start ({type(e).__name__}: {e})")
        return {"error": f"{type(e).__name__}: {e}"[:300]}
