"""Transaction shapes in source code (discovery, text only: nothing is run).

What is found per file, by language (Python, Go, Rust, TypeScript/JavaScript, Java/Kotlin):

- transaction blocks: explicit begin .. commit (`tx, err := db.BeginTx(..)` .. `tx.Commit()`, `let mut tx = pool.begin()`
  .. `tx.commit()`, `execute("BEGIN IMMEDIATE")` .. `commit()`), `with`/closure forms (`with transaction.atomic():`,
  `async with conn.transaction():`, `db.Transaction(func(tx *gorm.DB) error {..})`, `prisma.$transaction(async (tx) =>
  {..})`, `knex.transaction(async trx => {..})`, `conn.transaction(|c| {..})`), annotations (`@transaction.atomic`,
  `@Transactional`). Each with its first and last line, form, SQLite begin mode, isolation level, the enclosing function,
  and what else happens inside (an HTTP/RPC/LLM call, a sleep, a publish, a subprocess), directly or one call away in
  the same file;
- SQLite opens: where a SQLite database is opened and whether WAL, a busy timeout or an immediate transaction lock are
  set in that file;
- read-modify-write through an ORM object: `obj = Model.objects.get(..)`, `obj.n += 1`, `obj.save()` with no
  `select_for_update`.

The statements inside a block are not parsed here: the rules link the block to the query call sites discovery already
found (same file and lines, or a function the block calls with its transaction).
"""

from __future__ import annotations

import re

LANGS = ("python", "go", "rust", "typescript", "javascript", "java", "kotlin")

# --- what else happens inside a transaction ------------------------------------------------------------------------------
CALLS = [
    ("llm", re.compile(r"\b(?:openai|anthropic|litellm)\.|\.chat\.completions\.create\(|\.messages\.create\(|\bacompletion\(|\bcompletion\(")),
    ("http", re.compile(r"\brequests\.(?:get|post|put|patch|delete|request|head)\(|\bhttpx\.(?:get|post|put|patch|delete|request|AsyncClient|Client)\b|"
                        r"\baiohttp\.|\burlopen\(|\bfetch\(\s*[`'\"a-zA-Z]|\baxios(?:\.\w+)?\(|\bgot\(|\bhttp\.(?:Get|Post|Head|NewRequest\w*)\(|"
                        r"\.Do\(\s*req|\breqwest::|\.send\(\)\s*\.await|\bhttp_client\.|\bRestTemplate\b|\b[rR]estTemplate\.\w+\(|\b[wW]ebClient\.\w+\(|\bWebClient\b|\bHttpClient\b|"
                        r"\bOkHttpClient\b|\bsession\.(?:get|post|put|patch|delete)\(\s*(?:url|f?['\"]https?:)")),
    ("rpc", re.compile(r"\bgrpc\.|\.Invoke\(ctx|\bstub\.\w+\(")),
    ("sleep", re.compile(r"\btime\.sleep\(|\basyncio\.sleep\(|\btime\.Sleep\(|\btokio::time::sleep\(|\bthread::sleep\(|\bThread\.sleep\(|"
                         r"\bsetTimeout\(|\bawait\s+sleep\(")),
    ("publish", re.compile(r"\.publish\(|\.Publish\(|\bsend_message\(|\.SendMessage\(|\.produce\(|\.WriteMessages\(|\bsend_mail\(|"
                           r"\bsmtplib\.|\.apply_async\(|\.delay\(\s*\w|\bsqs\.|\bsns\.|\bkafka\w*\.(?:send|produce)")),
    ("subprocess", re.compile(r"\bsubprocess\.|\bexec\.Command\(|\bCommand::new\(|\bchild_process\.|\bProcessBuilder\(")),
    ("storage", re.compile(r"\bboto3\.|\bs3(?:_client)?\.(?:put_object|upload_\w+|get_object)\(|\.PutObject\(|\.upload_file\(")),
]
COMMENT = {"python": re.compile(r"^\s*#"), "default": re.compile(r"^\s*(?://|\*|/\*)")}

# --- transaction blocks --------------------------------------------------------------------------------------------------
PY_WITH = re.compile(r"^(\s*)(?:async\s+)?with\s+(.*?(?:\btransaction\.atomic\b|\.atomic\(|\bdb\.atomic\(|\.begin\(|\.begin_nested\(|"
                     r"\.transaction\(|\.transaction\b(?!_)|\bSession\.begin\(|\bsession_scope\(|\btransaction\(\)).*):\s*(?:#.*)?$")
PY_DECOR = re.compile(r"^(\s*)@(?:transaction\.atomic|atomic|db_session|transactional|in_transaction)\b")
PY_BEGIN = re.compile(r"\.execute\(\s*[rbuf]?['\"]\s*BEGIN(\s+(?:IMMEDIATE|EXCLUSIVE|DEFERRED|TRANSACTION))?", re.I)
PY_COMMIT = re.compile(r"\.commit\(\)|\.execute\(\s*[rbuf]?['\"]\s*(?:COMMIT|END)\b", re.I)
GO_BEGIN = re.compile(r"(\w+)\s*,\s*\w+\s*:?=\s*[\w.\[\]()]+\.(?:Begin|BeginTx|Beginx|BeginTxx|MustBegin|MustBeginTx)\(")
GO_CLOSURE = re.compile(r"\.(?:Transaction|RunInTx|InTx|WithTx|WithTransaction|ExecTx|BeginFunc|BeginTxFunc|RunInTransaction|"
                        r"WithinTransaction|Tx|InTransaction|DoTx)\(\s*[^{]*?func\s*\(\s*(\w+)")
RS_BEGIN = re.compile(r"let\s+(?:mut\s+)?(\w+)\s*=\s*[^;]*?\.begin\(\)")
RS_CLOSURE = re.compile(r"\.(?:transaction|build_transaction\(\)\.run|transaction_async)\w*(?:::<[^>]*>)?\(\s*(?:move\s*)?\|\s*(?:mut\s+)?(\w+)")
TS_CLOSURE = re.compile(r"(?:\$transaction|\.transaction|\.transactionAsync|\.withTransaction)\(\s*(?:\{[^}]*\}\s*,\s*)?(?:async\s*)?"
                        r"(?:\(\s*(\w+)?[^)]*\)|(\w+))\s*=>")
TS_ARRAY = re.compile(r"\$transaction\(\s*\[")
# `prisma.$transaction(items.map((x) => prisma.t.upsert(..)))`: an array of statements built by a map, one transaction
TS_MAPPED = re.compile(r"\$transaction\(\s*(?:$|[\w.]+\.map\()")
TS_BEGIN = re.compile(r"\.(?:query|execute|raw|exec)\(\s*[`'\"]\s*BEGIN(\s+(?:IMMEDIATE|EXCLUSIVE|DEFERRED|TRANSACTION))?", re.I)
TS_COMMIT = re.compile(r"\.(?:query|execute|raw|exec)\(\s*[`'\"]\s*COMMIT|\.commit\(\)", re.I)
JAVA_ANN = re.compile(r"^\s*@Transactional\b(?:\(([^)]*)\))?")
JAVA_TEMPLATE = re.compile(r"\b\w*[tT]ransactionTemplate\.(?:execute|executeWithoutResult)\(")
JAVA_BEGIN = re.compile(r"\.setAutoCommit\(\s*false\s*\)")
JAVA_COMMIT = re.compile(r"\.commit\(\)")
GENERIC_COMMIT = re.compile(r"\.(?:Commit|commit)\(\)")

ISOLATION = re.compile(r"\b(SERIALIZABLE|REPEATABLE[ _]READ|READ[ _]COMMITTED|READ[ _]UNCOMMITTED|LevelSerializable|LevelRepeatableRead|"
                       r"LevelReadCommitted|Isolation\.\w+)\b", re.I)
SQLITE_MODE = re.compile(r"\bBEGIN\s+(IMMEDIATE|EXCLUSIVE|DEFERRED)\b|_txlock=(immediate|exclusive|deferred)|isolation_level\s*=\s*['\"](IMMEDIATE|EXCLUSIVE|DEFERRED)['\"]", re.I)

# --- SQLite opens and settings --------------------------------------------------------------------------------------------
SQLITE_OPEN = re.compile(r"\bsqlite3\.connect\(|\baiosqlite\.connect\(|sql\.Open\(\s*\"(?:sqlite3?|sqlite)\"|\bgorm\.Open\(\s*sqlite\.Open\(|"
                         r"\bSqlitePool(?:Options::new|::connect\w*)\(|\bSqliteConnectOptions::(?:new|from_str)\(|\bSqliteConnection::connect\w*\(|"
                         r"\brusqlite::Connection::open\w*\(|\bConnection::open(?:_with_flags)?\(|"
                         r"new\s+(?:Database|sqlite3\.Database)\(|\bcreate_engine\(\s*f?['\"]sqlite|\bdrizzle\(\s*new\s+Database|"
                         r"\bsqlite\+aiosqlite://|\bjdbc:sqlite:")
SQLITE_WAL = re.compile(r"journal_mode\s*[=(:]\s*['\"]?WAL|_journal_mode=WAL|_journal=WAL|journal_mode\(\s*\w*::Wal|\.journal_mode\(|pragma\(\s*['\"]journal_mode\s*=\s*WAL", re.I)
SQLITE_NOT_WAL = re.compile(r"journal_mode\s*=\s*['\"]?(DELETE|TRUNCATE|PERSIST|MEMORY|OFF)\b", re.I)
SQLITE_BUSY = re.compile(r"busy_timeout\s*[=(:]\s*['\"]?(\d+)|_busy_timeout=(\d+)|_timeout=(\d+)|\.busy_timeout\(\s*(?:Duration::from_(secs|millis)\(\s*)?(\d+)|"
                         r"sqlite3\.connect\([^)]*timeout\s*=\s*([\d.]+)|\btimeout\s*:\s*(\d+)", re.I)
SQLITE_BUSY_VAR = re.compile(r"\.busy_timeout\(\s*[A-Za-z_]")          # sqlx connect options, the value from the code
SQLX_OPEN = re.compile(r"\bSqlite(?:Pool|ConnectOptions|Connection)\b")  # sqlx's connect options default the busy timeout to 5 s
# a setting SQLite keeps per connection (journal_mode is stored in the file: never one of these)
CONN_PRAGMA = re.compile(r"PRAGMA\s+(synchronous|busy_timeout|foreign_keys|cache_size|temp_store|mmap_size)\b\s*(?:=\s*|\(\s*)?([\w-]*)", re.I)
RS_EXEC_ON = re.compile(r"\.(?:execute|fetch\w*)\(\s*(&\s*mut\b|&)?\s*\**\s*([\w.]+)\s*\)")
GO_EXEC_ON = re.compile(r"\b([\w.]+)\.(?:Exec|ExecContext|Query|QueryContext|QueryRow|QueryRowContext)\(")
RS_POOL_OPEN = re.compile(r"\bSqlitePool(?:Options::new|::connect\w*)\(")
RS_POOL_PARAM = re.compile(r"\b(\w+)\s*:\s*&?\s*(?:SqlitePool|Pool<\s*Sqlite\s*>)\b")
GO_POOL_PARAM = re.compile(r"\b(\w+)\s+\*(?:sql|sqlx|gorm)\.DB\b")
RS_MODEL = re.compile(r"SqliteConnectOptions\b.*\.(?:busy_timeout|pragma|synchronous|foreign_keys|journal_mode)\(|\.after_connect\(")
GO_MODEL = re.compile(r"_pragma=|_busy_timeout=|_foreign_keys=|_synchronous=|_fk=")
# Go SQLite drivers read DSN keys of their own and ignore the other driver's without an error. modernc.org/sqlite (and
# glebarez's wrapper of it) reads `_pragma=name(value)`; mattn/go-sqlite3 (under gorm.io/driver/sqlite too) reads
# `_journal_mode=`, `_busy_timeout=` and the rest. Both read `_txlock`.
GO_SQLITE_DRIVER = {"modernc.org/sqlite": re.compile(r'"(?:modernc\.org/sqlite|github\.com/glebarez/(?:go-)?sqlite)"'),
                    "mattn/go-sqlite3": re.compile(r'"(?:github\.com/mattn/go-sqlite3|gorm\.io/driver/sqlite)"')}
GO_DSN_KEYS = {
    "modernc.org/sqlite": {"_pragma", "_time_format", "_time_integer_format", "_inttotime", "_texttotime"},
    "mattn/go-sqlite3": {"_journal_mode", "_journal", "_busy_timeout", "_timeout", "_synchronous", "_sync", "_foreign_keys", "_fk",
                         "_cache_size", "_locking_mode", "_locking", "_auto_vacuum", "_vacuum", "_recursive_triggers", "_rt",
                         "_secure_delete", "_defer_foreign_keys", "_defer_fk", "_case_sensitive_like", "_cslike",
                         "_ignore_check_constraints", "_query_only", "_writable_schema", "_loc", "_mutex"},
}
GO_DSN_KEY = re.compile(r"(?<![\w.])(_[a-z_]+)=([^&\"'`\s]*)")
GO_OPEN_NAMED = re.compile(r"\bsqlx?\.Open\(\s*([A-Za-z_]\w*)\s*,")


def go_sqlite_driver(text: str) -> str:
    """The one SQLite driver a Go file imports; "" for none or both."""
    found = [name for name, rx in GO_SQLITE_DRIVER.items() if rx.search(text)]
    return found[0] if len(found) == 1 else ""


def go_ignored_keys(text: str, driver: str) -> list[str]:
    """`key=value` DSN settings in this file that the driver does not read (the other driver's dialect)."""
    other = next((keys for name, keys in GO_DSN_KEYS.items() if name != driver), set()) if driver in GO_DSN_KEYS else set()
    com = COMMENT["default"]
    return list(dict.fromkeys(m.group(0) for ln in text.splitlines() if not com.match(ln)
                              for m in GO_DSN_KEY.finditer(ln) if m.group(1) in other))


def _go_named_opens(text: str) -> set[str]:
    """Names of this file's constants that hold a SQLite driver name: `sql.Open(DriverName, dsn)` opens SQLite."""
    return {m.group(1) for m in re.finditer(r"\b(?!const\b|var\b)(\w+)(?:\s+\w+)?\s*=\s*\"sqlite3?\"", text)}


def _is_open(ln: str, named: set[str]) -> bool:
    if SQLITE_OPEN.search(ln):
        return True
    m = GO_OPEN_NAMED.search(ln) if named else None
    return bool(m and m.group(1) in named)


# --- ORM read-modify-write (Python) --------------------------------------------------------------------------------------
PY_GET = re.compile(r"^\s*(\w+)\s*=\s*(?:await\s+)?([\w.]+)\.objects(?:\.\w+\([^)]*\))*?\.(?:get|first|last|aget|afirst)\(")
PY_INC = re.compile(r"^\s*(\w+)\.(\w+)\s*(\+=|-=|=\s*\1\.\2\s*[+-])")
PY_SAVE = re.compile(r"^\s*(?:await\s+)?(\w+)\.a?save\(")
PY_SFU = re.compile(r"select_for_update\(|with_for_update\(|F\(\s*['\"]")
# SQLAlchemy: session.get(Model, key), or a query/select of Model ending in one row; then the session commits
SA_GET = re.compile(r"^\s*(\w+)\s*=\s*\(?\s*(?:await\s+)?[\w.]+\.(?:get\(\s*([A-Z]\w*)\s*,|(?:query|execute|scalars?)\(\s*(?:select\(\s*)?([A-Z]\w*)\b)")
SA_ONE = re.compile(r"\.(?:first|one|one_or_none|scalar_one|scalar_one_or_none|scalar|get)\(")
SA_COMMIT = re.compile(r"^\s*(?:await\s+)?[\w.]*\b(?:session|db|sess|s)\.(?:commit|flush)\(", re.I)
PY_FROM = re.compile(r"^\s*(\w+)\s*=\s*(?!.*\bF\()(.*)$")          # new = obj.f + amount (then obj.f = new)

FN = {
    "python": re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\("),
    "go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\("),
    "rust": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)"),
    "typescript": re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*(\w+)|(?:public|private|protected|static|readonly|\s)*"
                             r"(?:async\s+)?(\w+)\s*\([^)]*\)\s*(?::\s*[^{=]+)?\{|(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::\s*[^=]+)?=>)"),
    "java": re.compile(r"^\s*(?:(?:public|private|protected|static|final|synchronized|abstract|override|suspend|open|internal)\s+)*"
                       r"(?:fun\s+(\w+)|[\w<>\[\],.? ]+\s+(\w+)\s*\([^;]*$)"),
}
FN["javascript"] = FN["typescript"]
FN["kotlin"] = FN["java"]
CONTROL = {"if", "for", "while", "switch", "catch", "return", "function", "else", "new", "await", "do", "try", "constructor"}


def strip_strings(line: str) -> str:
    """The line with string literal contents blanked (braces inside strings must not count)."""
    return re.sub(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`", lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], line)


def match_brace(lines: list[str], start_line: int, start_col: int = 0, open_ch: str = "{", close_ch: str = "}") -> int | None:
    """The line (0-based) of the bracket closing the first `open_ch` at or after (start_line, start_col)."""
    depth, opened = 0, False
    in_block = False
    for i in range(start_line, min(len(lines), start_line + 3000)):
        text = strip_strings(lines[i])
        if i == start_line:
            text = " " * start_col + text[start_col:]
        j = 0
        while j < len(text):
            two = text[j:j + 2]
            if in_block:
                if two == "*/":
                    in_block, j = False, j + 2
                    continue
                j += 1
                continue
            if two == "//":
                break
            if two == "/*":
                in_block, j = True, j + 2
                continue
            ch = text[j]
            if ch == open_ch:
                depth, opened = depth + 1, True
            elif ch == close_ch and opened:
                depth -= 1
                if depth == 0:
                    return i
            j += 1
    return None


def functions(lines: list[str], lang: str) -> list[dict]:
    """[{name, start, end}] (0-based lines) of the functions of a file: by indentation (Python), by braces (others)."""
    out = []
    pat = FN.get(lang)
    if not pat:
        return out
    if lang == "python":
        for i, ln in enumerate(lines):
            m = pat.match(ln)
            if not m:
                continue
            ind = len(m.group(1))
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > ind or lines[j].lstrip().startswith(")")):
                j += 1
            out.append({"name": m.group(2), "start": i, "end": j - 1})
        return out
    for i, ln in enumerate(lines):
        m = pat.match(ln)
        if not m:
            continue
        name = next((g for g in m.groups() if g), None)
        if not name or name in CONTROL:
            continue
        # the body: the first `{` on this line or the next few (a signature can wrap)
        for k in range(i, min(len(lines), i + 40)):
            col = strip_strings(lines[k]).find("{")
            if col >= 0:
                end = match_brace(lines, k, col)
                if end is not None:
                    out.append({"name": name, "start": i, "end": end})
                break
            if strip_strings(lines[k]).rstrip().endswith(";"):
                break
    return out


def enclosing(funcs: list[dict], line0: int) -> dict | None:
    best = None
    for f in funcs:
        if f["start"] <= line0 <= f["end"] and (best is None or f["start"] >= best["start"]):
            best = f
    return best


def calls_in(lines: list[str], a: int, b: int, lang: str) -> list[dict]:
    """External work between lines a and b (0-based, inclusive): [{line (1-based), what, text}]."""
    com = COMMENT.get(lang, COMMENT["default"])
    out = []
    for i in range(a, min(b, len(lines) - 1) + 1):
        ln = lines[i]
        if com.match(ln):
            continue
        for what, pat in CALLS:
            if pat.search(ln):
                out.append({"line": i + 1, "what": what, "text": ln.strip()[:100]})
                break
    return out


def _block(form: str, a: int, b: int, lines: list[str], lang: str, funcs: list[dict], tx_var: str = "", head: str = "") -> dict:
    fn = enclosing(funcs, a)
    body = "\n".join(lines[a:b + 1])
    mode = SQLITE_MODE.search(head or lines[a]) or SQLITE_MODE.search(body[:2000])
    iso = ISOLATION.search(lines[a]) or ISOLATION.search(body[:800])
    return {"line": a + 1, "end_line": b + 1, "form": form, "symbol": fn["name"] if fn else "", "tx_var": tx_var,
            "begin_mode": next((g for g in mode.groups() if g), "").upper() if mode else "",
            "isolation": iso.group(1).replace("_", " ").upper() if iso else ""}


def blocks(text: str, lang: str) -> list[dict]:
    """The transaction blocks of one file (1-based lines)."""
    lines = text.splitlines()
    funcs = functions(lines, lang)
    out: list[dict] = []
    com = COMMENT.get(lang, COMMENT["default"])

    def fn_end(i: int) -> int:
        f = enclosing(funcs, i)
        return f["end"] if f else min(len(lines) - 1, i + 150)

    def until(i: int, pat: re.Pattern, var: str = "") -> int:
        end = fn_end(i)
        for j in range(i + 1, end + 1):
            if com.match(lines[j]):
                continue
            if pat.search(lines[j]) and (not var or var in lines[j] or not re.search(r"\w+\.(?:Commit|commit)\(", lines[j])):
                return j
        return end

    for i, ln in enumerate(lines):
        if com.match(ln):
            continue
        if lang in ("rust", "go") and re.search(r"(?:let\s+(?:mut\s+)?\w+\s*=|:?=)\s*[\w.&*]*\s*$", ln) and i + 1 < len(lines) \
                and (ln.rstrip().endswith("=") or lines[i + 1].lstrip().startswith(".")):
            # `let mut tx = self` / `.pool` / `.begin()`: one statement over several lines
            ln = ln + " " + " ".join(x.strip() for x in lines[i + 1:i + 5])
        if lang == "python":
            m = PY_WITH.match(ln)
            if m and not re.search(r"\bopen\(|\block\b|\bLock\(", m.group(2)):
                ind = len(m.group(1))
                j = i + 1
                while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > ind):
                    j += 1
                out.append(_block("with_block", i, j - 1, lines, lang, funcs, head=ln))
                continue
            m = PY_DECOR.match(ln)
            if m:
                for k in range(i + 1, min(len(lines), i + 6)):
                    if FN["python"].match(lines[k]):
                        f = next((x for x in funcs if x["start"] == k), None)
                        if f:
                            out.append(_block("annotation", k, f["end"], lines, lang, funcs, head=ln))
                        break
                continue
            if PY_BEGIN.search(ln):
                out.append(_block("begin_commit", i, until(i, PY_COMMIT), lines, lang, funcs, head=ln))
        elif lang == "go":
            m = GO_BEGIN.search(ln)
            if m:
                var = m.group(1)
                out.append(_block("begin_commit", i, until(i, re.compile(rf"\b{re.escape(var)}\.Commit\("), var), lines, lang, funcs, tx_var=var, head=ln))
                continue
            m = GO_CLOSURE.search(ln)
            if m:
                col = strip_strings(ln).find("{", m.end())
                end = match_brace(lines, i, col) if col >= 0 else None
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, tx_var=m.group(1), head=ln))
        elif lang == "rust":
            m = RS_BEGIN.search(ln)
            if m and not re.search(r"\bfn\b", ln):
                var = m.group(1)
                out.append(_block("begin_commit", i, until(i, re.compile(rf"\b{re.escape(var)}\s*\.\s*commit\(\)"), var), lines, lang, funcs,
                                  tx_var=var, head=ln))
                continue
            m = RS_CLOSURE.search(ln)
            if m:
                k, col = i, strip_strings(ln).find("{", m.end())
                while col < 0 and k + 1 < len(lines) and k < i + 3:
                    k += 1
                    col = strip_strings(lines[k]).find("{")
                end = match_brace(lines, k, col) if col >= 0 else None
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, tx_var=m.group(1), head=ln))
        elif lang in ("typescript", "javascript"):
            m = TS_CLOSURE.search(ln)
            if m:
                col = strip_strings(ln).find("{", m.end())
                end = match_brace(lines, i, col) if col >= 0 else None
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, tx_var=m.group(1) or m.group(2) or "", head=ln))
                continue
            if TS_ARRAY.search(ln):
                col = strip_strings(ln).find("[")
                end = match_brace(lines, i, col, "[", "]")
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, head=ln))
                continue
            if TS_MAPPED.search(strip_strings(ln)):
                end = match_brace(lines, i, strip_strings(ln).find("$transaction(") + len("$transaction"), "(", ")")
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, head=ln))
                continue
            if TS_BEGIN.search(ln):
                out.append(_block("begin_commit", i, until(i, TS_COMMIT), lines, lang, funcs, head=ln))
        elif lang in ("java", "kotlin"):
            m = JAVA_ANN.match(ln)
            if m and not re.search(r"\b(?:class|interface)\b", " ".join(lines[i + 1:i + 3])):
                for k in range(i + 1, min(len(lines), i + 8)):
                    f = next((x for x in funcs if x["start"] == k), None)
                    if f:
                        b = _block("annotation", k, f["end"], lines, lang, funcs, head=ln)
                        if m.group(1) and "readOnly = true" in m.group(1).replace(" ", " "):
                            b["read_only"] = True
                        out.append(b)
                        break
                continue
            if JAVA_TEMPLATE.search(ln):
                col = strip_strings(ln).find("{")
                end = match_brace(lines, i, col) if col >= 0 else None
                if end is not None:
                    out.append(_block("closure", i, end, lines, lang, funcs, head=ln))
                continue
            if JAVA_BEGIN.search(ln):
                out.append(_block("begin_commit", i, until(i, JAVA_COMMIT), lines, lang, funcs, head=ln))
    # nested duplicates (a with-block inside an annotated function): keep both, the inner is the narrower shape
    seen, uniq = set(), []
    for b in out:
        key = (b["line"], b["end_line"])
        if key not in seen:
            seen.add(key)
            uniq.append(b)
    return uniq


def block_calls(text: str, lang: str, block: dict) -> list[dict]:
    """External work inside a block: on its own lines, or one call away in a function of the same file."""
    lines = text.splitlines()
    a, b = block["line"] - 1, block["end_line"] - 1
    found = calls_in(lines, a, b, lang)
    funcs = {f["name"]: f for f in functions(lines, lang)}
    own = enclosing(list(funcs.values()), a)
    for i in range(a, min(b, len(lines) - 1) + 1):
        for name in set(re.findall(r"\b(\w+)\s*\(", strip_strings(lines[i]))):
            f = funcs.get(name)
            if not f or (own and f["name"] == own["name"]) or name in CONTROL:
                continue
            inner = calls_in(lines, f["start"], f["end"], lang)
            if inner:
                found.append({"line": i + 1, "what": inner[0]["what"], "text": lines[i].strip()[:100], "via": name})
    found.sort(key=lambda c: c["line"])
    return found[:12]


def callees(text: str, block: dict) -> list[dict]:
    """Calls inside a block that pass the transaction on (`repo.save(&mut tx, ..)`, `insert(tx, ..)`): [{line, name}]."""
    var = block.get("tx_var") or ""
    lines = text.splitlines()
    out = []
    for i in range(block["line"] - 1, min(block["end_line"], len(lines))):
        ln = strip_strings(lines[i])
        for m in re.finditer(r"\b(\w+)\s*\(([^()]*)", ln):
            args = m.group(2)
            if var and re.search(rf"(?:&mut\s+\*?|&|\*)?\b{re.escape(var)}\b", args) or re.search(r"&mut \*?(?:tx|txn|trx|transaction)\b", args):
                if m.group(1) not in CONTROL and m.group(1) != var:
                    out.append({"line": i + 1, "name": m.group(1)})
    return out


def _chain(lines: list[str], i: int, cap: int = 15) -> str:
    """An open's statement from line i to its end (`;`), a Rust builder chain or a Go call."""
    out = []
    for k in range(i, min(len(lines), i + cap)):
        out.append(lines[k])
        if strip_strings(lines[k]).rstrip().endswith(";") or (k > i and not lines[k].strip().startswith(".")):
            break
    return "\n".join(out)


def _test_ranges(lines: list[str], lang: str) -> list[tuple[int, int]]:
    out = []
    if lang != "rust":
        return out
    for i, ln in enumerate(lines):
        if ln.strip().startswith("#[cfg(test)]"):
            k = next((k for k in range(i + 1, min(len(lines), i + 4)) if lines[k].strip()), None)
            if k is not None and re.match(r"\s*(?:pub\s+)?mod\s+\w+\s*\{", lines[k]):
                end = match_brace(lines, k, strip_strings(lines[k]).find("{"))
                out.append((i, end if end is not None else len(lines) - 1))
    return out


def pool_settings(text: str, lang: str) -> list[dict]:
    """Per-connection PRAGMAs (synchronous, busy_timeout, foreign_keys, cache_size, temp_store, mmap_size) executed once
    through a pool handle (sqlx `.execute(&pool)`, Go `db.Exec("PRAGMA ..")` on a *sql.DB) of a pool that can hold more
    than one connection: one connection gets the setting, the others and every one the pool opens later do not.
    [{line, setting, value, open_line (the open the setting belongs to), pool_size (0: no limit), size_basis,
    model_line/model_text (a setting this open applies the right way: connect options, a DSN, an after-connect hook)}].
    Not a site: a pool of one, an acquired connection (`&mut *conn`), a single connection object, an in-memory database,
    a test module, a pool whose size is a variable."""
    if lang not in ("rust", "go"):
        return []
    lines = text.splitlines()
    com = COMMENT["default"]
    funcs = functions(lines, lang)
    tests = _test_ranges(lines, lang)
    in_test = lambda i: any(a <= i <= b for a, b in tests)       # noqa: E731
    opens = []                    # {line0, var, size, basis, func, pool, chain}
    named = _go_named_opens(text) if lang == "go" else set()
    for i, ln in enumerate(lines):
        if com.match(ln) or not _is_open(ln, named) or in_test(i):
            continue
        f = enclosing(funcs, i)
        chain = _chain(lines, i)
        bind = re.search(r"\blet\s+(?:mut\s+)?(\w+)\b[^=]*=" if lang == "rust" else r"\b(\w+)\s*,\s*\w+\s*:?=", ln)
        o = {"line0": i, "var": bind.group(1) if bind else "", "func": f, "chain": chain, "size": 1, "basis": "one connection", "pool": False}
        if re.search(r":memory:|mode=memory", chain):
            o["basis"] = "in memory"
        elif lang == "rust" and RS_POOL_OPEN.search(ln):
            m = re.search(r"max_connections\(\s*([^)]*)\)", chain)
            o["pool"] = True
            if not m:
                o.update(size=10, basis="sqlx's default (10)")
            elif m.group(1).isdigit():
                o.update(size=int(m.group(1)), basis=f"max_connections({m.group(1)})")
            else:
                o.update(size=None, basis="set from a variable")
        elif lang == "go" and re.search(r"\bsqlx?\.Open\(", ln):
            body = "\n".join(lines[f["start"]:f["end"] + 1]) if f else chain
            m = re.search(r"\.SetMaxOpenConns\(\s*([^)]*)\)", body)
            o["pool"] = True
            if not m:
                o.update(size=0, basis="database/sql's default (no limit)")
            elif m.group(1).strip().isdigit():
                n = int(m.group(1))
                o.update(size=n, basis=f"SetMaxOpenConns({n})" if n > 0 else "SetMaxOpenConns(0): no limit")
            else:
                o.update(size=None, basis="set from a variable")
        opens.append(o)
    pools = [o for o in opens if o["pool"]]
    out = []
    for i, ln in enumerate(lines):
        pm = CONN_PRAGMA.search(ln)
        if not pm or com.match(ln) or in_test(i) or not re.search(r"[\"'`]\s*PRAGMA", ln, re.I):
            continue
        f = enclosing(funcs, i)
        if not f:
            continue
        head = "\n".join(lines[f["start"]:min(f["start"] + 4, f["end"] + 1)])
        if lang == "rust":
            em = RS_EXEC_ON.search(" ".join(x.strip() for x in lines[i:i + 4]))
            if not em or (em.group(1) or "").startswith("&") and "mut" in em.group(1):
                continue
            handle = em.group(2)
            params = {m.group(1) for m in RS_POOL_PARAM.finditer(head)}
            if not em.group(1) and handle not in params and "pool" not in handle.rsplit(".", 1)[-1].lower():
                continue
        else:
            em = GO_EXEC_ON.search(ln)
            if not em:
                continue
            handle = em.group(1)
            params = {m.group(1) for m in GO_POOL_PARAM.finditer(head)}
        mine = [o for o in pools if o["func"] is f and o["var"] == handle and o["line0"] < i]
        if mine:
            cands = [mine[-1]]
        elif handle in params:            # a helper given the pool: the opens of its callers in this file
            call = re.compile(rf"\b{re.escape(f['name'])}\(")
            cands = [o for o in pools if o["func"] and o["func"] is not f
                     and any(call.search(lines[k]) for k in range(o["func"]["start"], o["func"]["end"] + 1))]
        elif "." in handle and "pool" in handle.rsplit(".", 1)[-1].lower():     # self.pool: the file's pools
            cands = pools
        else:
            continue
        if not cands or any(o["size"] is None for o in cands) or all(o["size"] == 1 for o in cands):
            continue
        o = next(o for o in cands if o["size"] != 1)
        anchor = o["line0"]
        cw = re.search(r"\.connect_with\(\s*&?(\w+)", o["chain"])
        if cw:                             # the pool is built from options bound earlier in the function: they are the open
            opt = next((p for p in opens if p["func"] is o["func"] and p["var"] == cw.group(1) and p["line0"] < o["line0"]), None)
            anchor = opt["line0"] if opt else anchor
        rng = range(o["func"]["start"], o["func"]["end"] + 1) if o["func"] else range(len(lines))
        model = GO_MODEL if lang == "go" else RS_MODEL
        mk = next((k for k in rng if model.search(lines[k]) and not com.match(lines[k])), None)
        if mk is None and lang == "go" and model.search(text):       # a DSN constant elsewhere in the file
            mk = next((k for k, x in enumerate(lines) if model.search(x) and not com.match(x)), None)
        out.append({"line": i + 1, "setting": pm.group(1).lower(), "value": pm.group(2), "open_line": anchor + 1,
                    "pool_size": o["size"], "size_basis": o["basis"], "text": ln.strip()[:120],
                    "model_line": mk + 1 if mk is not None else None, "model_text": lines[mk].strip()[:120] if mk is not None else ""})
    return out


def sqlite_opens(text: str, lang: str, driver: str = "") -> list[dict]:
    """Where a SQLite database is opened, with the settings this file gives it: wal (True/False/None), busy timeout in
    ms (None when not set), the transaction lock of a Go DSN (_txlock), and the per-connection settings executed on one
    connection of its pool (`pool_settings`). A busy timeout set only that way counts as not set. Go: a DSN key of the
    other driver's dialect is not a setting (`ignored_keys`, with `driver`: the file's import, else `driver` given,
    the only SQLite driver of the module); a file that imports both drivers is read as before."""
    lines = text.splitlines()
    ignored: list[str] = []
    if lang == "go":
        imported = [name for name, rx in GO_SQLITE_DRIVER.items() if rx.search(text)]
        driver = imported[0] if len(imported) == 1 else ("" if imported else driver)
        ignored = go_ignored_keys(text, driver) if driver else []
        for key in ignored:
            text = text.replace(key, " " * len(key))
    wal = True if SQLITE_WAL.search(text) else (False if SQLITE_NOT_WAL.search(text) else None)
    pooled = pool_settings(text, lang)
    on_pool = {p["line"] for p in pooled if p["setting"] == "busy_timeout"}
    busy = None
    m = next((m for m in SQLITE_BUSY.finditer(text) if text.count("\n", 0, m.start()) + 1 not in on_pool), None)
    busy_set = bool(SQLITE_BUSY_VAR.search(text))
    if m:
        g = list(m.groups())        # busy_timeout=, _busy_timeout=, _timeout=, secs|millis, its number, connect(timeout=s), timeout:
        if g[5]:                                         # sqlite3.connect(timeout=seconds)
            busy = int(float(g[5]) * 1000)
        elif g[3] and g[4]:
            busy = int(g[4]) * (1000 if g[3] == "secs" else 1)
        else:
            val = next((x for x in (g[0], g[1], g[2], g[4], g[6]) if x), None)
            busy = int(val) if val else None
    txlock = re.search(r"_txlock=(\w+)", text)
    out = []
    com = COMMENT.get(lang, COMMENT["default"])
    named = _go_named_opens(text) if lang == "go" else set()
    for i, ln in enumerate(lines):
        if com.match(ln) or not _is_open(ln, named):
            continue
        default_timeout, default_why = None, ""
        if busy is None and lang == "python" and "sqlite3.connect(" in ln:
            default_timeout, default_why = 5000, "Python sqlite3 default (5 s)"
        elif busy is None and lang == "rust" and SQLX_OPEN.search(ln):
            default_timeout, default_why = 5000, "sqlx default (5 s)"
        basis = ("set in this file" if busy is not None else "set in connect options" if busy_set else default_why or "not set (0)")
        chain = _chain(lines, i)
        cw = re.search(r"\.connect_with\(\s*&?(\w+)", chain)
        if cw:                    # a pool built from options bound just before: their settings are this open's
            k = next((k for k in range(i - 1, max(-1, i - 20), -1) if re.search(rf"\blet\s+(?:mut\s+)?{cw.group(1)}\b", lines[k])), None)
            chain += "\n" + (_chain(lines, k) if k is not None else "")
        out.append({"line": i + 1, "wal": wal, "busy_timeout_ms": busy if busy is not None else default_timeout,
                    "busy_set": busy is not None or busy_set or default_timeout is not None, "busy_basis": basis,
                    "txlock": txlock.group(1).lower() if txlock else "", "text": ln.strip()[:100],
                    "read_only": bool(re.search(r"mode=ro\b|read_?only\(\s*true|SQLITE_OPEN_READ_?ONLY|immutable=1", chain, re.I)),
                    "pool_settings": [p for p in pooled if p["open_line"] == i + 1],
                    **({"driver": driver, "ignored_keys": ignored} if ignored else {})})
    return out


def orm_rmw(text: str, lang: str) -> list[dict]:
    """Python ORM read-modify-write: an object read (Django `get`, SQLAlchemy `session.get` or a one-row query), a field
    changed from its own value (directly or through a variable computed from it), saved or committed; no lock
    (select_for_update, with_for_update) and no F() expression in the function."""
    if lang != "python" or not re.search(r"\.save\(|\.commit\(|\.flush\(", text):
        return []
    lines = text.splitlines()
    out = []
    for f in functions(lines, lang):
        body = lines[f["start"]:f["end"] + 1]
        joined = "\n".join(body)
        if PY_SFU.search(joined):
            continue
        got: dict = {}
        derived: dict = {}           # a local computed from obj.f: {local: (obj, f)}
        for k, ln in enumerate(body):
            m = PY_GET.match(ln)
            sa = None if m else SA_GET.match(ln)
            if sa and not SA_ONE.search(" ".join(body[k:k + 4])):
                sa = None
            if m or sa:
                got[(m or sa).group(1)] = (k, m.group(2) if m else (sa.group(2) or sa.group(3)), bool(sa))
                continue
            m = PY_INC.match(ln)
            if not m:
                a = re.match(r"^\s*(\w+)\.(\w+)\s*=\s*(\w+)\s*$", ln)
                if a and derived.get(a.group(3)) == (a.group(1), a.group(2)):
                    m = a
            if not m:
                d = PY_FROM.match(ln)
                src = d and re.search(r"\b(\w+)\.(\w+)\b\s*[-+]|[-+]\s*\b(\w+)\.(\w+)\b", d.group(2))
                if src:
                    obj, fld = (src.group(1), src.group(2)) if src.group(1) else (src.group(3), src.group(4))
                    if obj in got:
                        derived[d.group(1)] = (obj, fld)
                continue
            if m.group(1) in got:
                var, field = m.group(1), m.group(2)
                orm_sa = got[var][2]
                save = next((j for j in range(k + 1, len(body))
                             if (SA_COMMIT.match(body[j]) if orm_sa else (s := PY_SAVE.match(body[j])) and s.group(1) == var)), None)
                if save is not None:
                    out.append({"line": f["start"] + got[var][0] + 1, "end_line": f["start"] + save + 1, "symbol": f["name"],
                                "model": got[var][1].split(".")[-1], "field": field, "var": var, "inc_line": f["start"] + k + 1})
                    got.pop(var, None)
    return out
