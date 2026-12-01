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
                         r"\bSqlitePool(?:Options)?\b|\bSqliteConnectOptions\b|\brusqlite::Connection::open\w*\(|\bConnection::open(?:_with_flags)?\(|"
                         r"new\s+(?:Database|sqlite3\.Database)\(|\bcreate_engine\(\s*f?['\"]sqlite|\bdrizzle\(\s*new\s+Database|"
                         r"\bsqlite\+aiosqlite://|\bjdbc:sqlite:")
SQLITE_WAL = re.compile(r"journal_mode\s*[=(:]\s*['\"]?WAL|_journal_mode=WAL|_journal=WAL|journal_mode\(\s*\w*::Wal|\.journal_mode\(|pragma\(\s*['\"]journal_mode\s*=\s*WAL", re.I)
SQLITE_NOT_WAL = re.compile(r"journal_mode\s*=\s*['\"]?(DELETE|TRUNCATE|PERSIST|MEMORY|OFF)\b", re.I)
SQLITE_BUSY = re.compile(r"busy_timeout\s*[=(:]\s*['\"]?(\d+)|_busy_timeout=(\d+)|_timeout=(\d+)|\.busy_timeout\(\s*(?:Duration::from_(secs|millis)\(\s*)?(\d+)|"
                         r"sqlite3\.connect\([^)]*timeout\s*=\s*([\d.]+)|\btimeout\s*:\s*(\d+)", re.I)

# --- ORM read-modify-write (Python) --------------------------------------------------------------------------------------
PY_GET = re.compile(r"^\s*(\w+)\s*=\s*(?:await\s+)?([\w.]+)\.objects(?:\.\w+\([^)]*\))*?\.(?:get|first|last|aget|afirst)\(")
PY_INC = re.compile(r"^\s*(\w+)\.(\w+)\s*(\+=|-=|=\s*\1\.\2\s*[+-])")
PY_SAVE = re.compile(r"^\s*(?:await\s+)?(\w+)\.a?save\(")
PY_SFU = re.compile(r"select_for_update\(|F\(\s*['\"]")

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


def sqlite_opens(text: str, lang: str) -> list[dict]:
    """Where a SQLite database is opened, with the settings this file gives it: wal (True/False/None), busy timeout in
    ms (None when not set), the transaction lock of a Go DSN (_txlock)."""
    lines = text.splitlines()
    wal = True if SQLITE_WAL.search(text) else (False if SQLITE_NOT_WAL.search(text) else None)
    busy = None
    m = SQLITE_BUSY.search(text)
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
    for i, ln in enumerate(lines):
        if com.match(ln) or not SQLITE_OPEN.search(ln):
            continue
        default_timeout = 5000 if lang == "python" and "sqlite3.connect(" in ln and busy is None else None
        out.append({"line": i + 1, "wal": wal, "busy_timeout_ms": busy if busy is not None else default_timeout,
                    "busy_basis": "set in this file" if busy is not None else ("Python sqlite3 default (5 s)" if default_timeout else "not set (0)"),
                    "txlock": txlock.group(1).lower() if txlock else "", "text": ln.strip()[:100]})
    return out


def orm_rmw(text: str, lang: str) -> list[dict]:
    """Python ORM read-modify-write: an object read, a field changed from its own value, saved; no select_for_update and
    no F() expression in the function."""
    if lang != "python" or ".save(" not in text:
        return []
    lines = text.splitlines()
    out = []
    for f in functions(lines, lang):
        body = lines[f["start"]:f["end"] + 1]
        joined = "\n".join(body)
        if PY_SFU.search(joined):
            continue
        got = {}
        for k, ln in enumerate(body):
            m = PY_GET.match(ln)
            if m:
                got[m.group(1)] = (k, m.group(2))
                continue
            m = PY_INC.match(ln)
            if m and m.group(1) in got:
                var, field = m.group(1), m.group(2)
                save = next((j for j in range(k + 1, len(body)) if (s := PY_SAVE.match(body[j])) and s.group(1) == var), None)
                if save is not None:
                    out.append({"line": f["start"] + got[var][0] + 1, "end_line": f["start"] + save + 1, "symbol": f["name"],
                                "model": got[var][1].split(".")[-1], "field": field, "var": var, "inc_line": f["start"] + k + 1})
                    got.pop(var, None)
    return out
