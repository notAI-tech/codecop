"""Expected values ("Expected"): what CodeCop knows about the size of the things a change adds, and what it should ask.

    recorded(entries, files)              the expected values recorded for these files (or tables)
    major_items(root, ch)                 the major items a change adds: a new table, route, job, consumer, outbound call
                                          or client, cache or background refresh, or list screen
    missing(root, ch, entries, items)     at most 3 lines naming what to ask the user, with what was read from the code
    expected_for(entries, it, driver)     the expected value a query row is sized by (rules.limit_of's spec.expected)
    load_lines(root, items, entries)      "limit vs load": a recorded load against a limit the code has, on a row

An expected value is an ordinary `expect` note whose value is {"expected": {item, kind, where, lines}} (rules.py). It lives
in CodeCop's store, never in the repository's code: the local store is CodeCop's state dir; the server keeps its own.
Nothing here runs repository code: the changed files are read as text.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import change as CH, rules

STOP = {"per", "row", "rows", "in", "the", "of", "a", "an", "at", "most", "up", "to", "each", "call", "calls", "value", "values",
        "list", "item", "items", "one", "by", "for", "and", "or", "how", "many", "much", "size"}
TEST = re.compile(r"(?i)(^|/)(tests?|__tests__|spec|specs|e2e|fixtures?|examples?|scripts?|docs?)/|[._-](test|spec)\.\w+$|_test\.\w+$")
SOURCE = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".sql", ".prisma",
          ".vue", ".svelte", ".scala", ".ex", ".exs")
UI = (".tsx", ".jsx", ".vue", ".svelte")

TABLE_NEW = re.compile(r"""(?ix)
    \bcreate\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w."`]+)
  | \b(?:op|schema|knex\.schema|queryRunner|migrator)\s*\.\s*create_?[Tt]able\s*\(\s*['"]?([\w.]+)
  | \bnew\s+Table\s*\(\s*\{\s*name:\s*['"](\w+)
  | __tablename__\s*=\s*['"](\w+)
  | ^\s*model\s+(\w+)\s*\{
  | @Entity\(\s*(?:['"](\w+)['"])?
  | \bclass\s+(\w+)\s*\(\s*models\.Model\s*\)
  | \b(?:pgTable|sqliteTable|mysqlTable)\s*\(\s*['"](\w+)
""")
ROUTE_NEW = re.compile(r"""(?x)
    @(?:app|router|api|bp|blueprint|\w+_router)\.(?:get|post|put|patch|delete|route|api_route)\s*\(\s*['"]([^'"]+)
  | @(?:Get|Post|Put|Patch|Delete|All|RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping)\s*\(\s*(?:['"]([^'"]*)['"])?
  | \b(?:app|router|server|api|mux|r|e|g)\.(?:get|post|put|patch|delete|GET|POST|PUT|PATCH|DELETE|HandleFunc|Handle)\s*\(\s*['"`]([^'"`]+)
  | \bpath\(\s*['"]([^'"]*)['"]\s*,\s*\w*views?\.
""")
JOB_NEW = re.compile(r"""(?x)
    @(?:shared_task|app\.task|celery\.task|workflow\.defn|activity\.defn|dramatiq\.actor|huey\.task|job|rq_job)\b
  | @(?:Cron|Interval|Timeout|Scheduled|Processor)\s*\(
  | \b(?:cron\.schedule|schedule\.every|scheduler\.add_job|add_job|BackgroundScheduler|new\s+CronJob|new\s+Worker|Queue\.process|\.process)\s*\(
  | \bworkflow\.(?:RegisterWorkflow|RegisterActivity|ExecuteActivity)\b
""")
QUEUE_NEW = re.compile(r"""(?x)
    @(?:KafkaListener|RabbitListener|SqsListener|EventPattern|MessagePattern|JmsListener|StreamListener)\b
  | \.(?:subscribe|queue_subscribe|pull_subscribe|consume|on_message|basic_consume|create_consumer|add_consumer|consumer)\s*\(
  | \bnew\s+(?:Consumer|KafkaConsumer)\b | \bConsumer\s*\(\s*\{ | \bStreamConsumer\b
""")
# a new outbound call or client: an HTTP client built, or a request sent to a URL written in the code
OUTBOUND_NEW = re.compile(r"""(?x)
    \b(?:reqwest::)?Client::(?:new|builder)\s*\( | \breqwest::(?:get|Client)\b | \bhttpx\.(?:Async)?Client\s*\(
  | \brequests\.(?:Session|get|post|put|patch|delete)\s*\( | \bhttpx\.(?:get|post|put|patch|delete)\s*\(
  | \baiohttp\.ClientSession\s*\( | \baxios\.create\s*\( | \bnew\s+HttpClient\b | \bhttp\.NewRequest(?:WithContext)?\s*\(
  | \bfetch\s*\(\s*[`'"]https?:// | \bgrpc\.(?:insecure_channel|secure_channel|Dial|NewClient)\s*\( | \bWebClient\.(?:create|builder)\s*\(
""")
# a new cache or a background refresh: a cache built, or work that runs on a timer
CACHE_NEW = re.compile(r"""(?x)
    \b(?:moka::\w+::)?Cache(?:::<[^>]*>)?::(?:new|builder)\s*\( | \bLruCache::new\s*\( | \bnew\s+(?:LRUCache|LRU|NodeCache|Map)\s*\(\s*\{?\s*max
  | @(?:lru_cache|cache|cached|Cacheable)\b | \bTTLCache\s*\( | \bcachetools\. | \bcreateCache\s*\(
  | \btokio::time::interval\s*\( | \bsetInterval\s*\( | \btime\.NewTicker\s*\( | @Scheduled\s*\(\s*fixed(?:Rate|Delay)
""")
LIST_DATA = re.compile(r"\b(?:useQuery|useInfiniteQuery|useSWR|useFetch|fetch\(|axios\.|trpc\.|api\.\w+\(|useLoaderData|loader\b|\$fetch|getServerSideProps)")
FN_NAME = re.compile(r"(?:def|function|func|fn|async\s+def)\s+(\w+)|(?:const|let|var)\s+(\w+)\s*=|(\w+)\s*\([^)]*\)\s*[:{]")

# limits the code states: what CodeCop pre-fills before asking
LIMITS = (
    ("time limit", re.compile(r"(?i)\b(\w*timeout\w*|deadline|time_?limit|statement_timeout)\b\s*[:=(,]\s*['\"]?(\d[\d_.,]*)\s*(ms|s|sec|seconds|m|min|minutes)?\b"), "time"),
    ("page size", re.compile(r"(?i)\b(page_?size|per_?page|limit|take|first|max_?results|batch_?size|chunk_?size)\b\s*(?::\s*\w+\s*)?[:=]\s*(\d[\d_]*)\b"), "cap"),
    ("cap", re.compile(r"(?i)\b(max_?\w*|\w*_max|\w*limit\w*)\b\s*(?::\s*\w+\s*)?[:=]\s*(\d[\d_]*)\b"), "cap"),
    ("rows at most", re.compile(r"(?i)\blimit\s+(\d+)\b()"), "sqlcap"),
    ("at once", re.compile(r"(?i)\b(concurrency|max_?workers|pool_?size|max_?concurrent\w*|parallelism|Semaphore|pLimit|p_limit)\b\s*[:=(]\s*(\d+)"), "conc"),
    ("memory limit", re.compile(r"(?i)\b(memory|mem_limit|heap)\b\s*[:=]\s*['\"]?(\d+)\s*(Mi|Gi|M|G|MB|GB)\b"), "mem"),
)


def _words(text: str) -> set:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(text or "")).lower())
            if w not in STOP and len(w) > 1}


def entries_of(root: Path | None, out: Path | None = None) -> list[dict]:
    """The active expect notes holding expected lines: the repository's store as CodeCop reads it (its state dir when no
    out dir is given)."""
    if root is None:
        return []
    try:
        from .. import learnings as L, statedir
        st = L.Store(root, out if out is not None else statedir.out_dir(Path(root), migrate=False))
        st.load()
        return [e for e in st.entries() if e.get("status") == "active" and e.get("kind") == "expect" and rules.clean_expected(e.get("value"))]
    except Exception:       # noqa: BLE001 -- no store: nothing recorded
        return []


def _key(e: dict) -> tuple:
    ex = (e.get("value") or {}).get("expected") or {}
    return str(ex.get("item") or "").lower(), str(ex.get("where") or "").lower()


def with_console(local: list[dict], console: list[dict]) -> list[dict]:
    """The local notes and the console's for the same repository, one note per item: a line of the same `what` is taken
    from here, unless the console's is confirmed (said by a person, or confirmed in the console) and this one is a guess.
    So a value your user confirmed here wins over a console guess, a confirmed console value wins over a guess here.
    Lines from the console keep `from: console`, and a note only the console has is added as it is."""
    if not console:
        return local
    theirs = {_key(e): e for e in console}
    out, used = [], set()
    for e in local:
        c = theirs.get(_key(e))
        if c is None:
            out.append(e)
            continue
        used.add(_key(e))
        value, _ = rules.merge_expected(c["value"], e["value"])
        out.append({**e, "value": value})
    return out + [e for e in console if _key(e) not in used]


def entries_with_console(root: Path | None, out: Path | None = None, notes: list | None = None) -> list[dict]:
    """entries_of, and the console's expected values when the MCP server for this checkout is connected to one
    (expectremote.attach). A console that cannot be read changes nothing; its reason goes to `notes` once."""
    local = entries_of(root, out)
    from . import expectremote
    con = expectremote.of(root)
    if con is None:
        return local
    got = con.entries()
    said = con.note()
    if said and notes is not None:
        notes.append(said)
    return with_console(local, got)


def _where_of(e: dict) -> list[str]:
    ex = (e.get("value") or {}).get("expected") or {}
    out = [str(ex.get("where") or "").split("#")[0].split(":")[0].strip()]
    for a in e.get("about") or []:
        k, _, v = str(a).partition(":")
        if k in ("file", "symbol", "dir"):
            out.append(v.split("#")[0])
    return [x.strip("/") for x in out if x]


def _tables_of(e: dict) -> list[str]:
    ex = (e.get("value") or {}).get("expected") or {}
    out = [str(a).split(":", 1)[1].lower() for a in e.get("about") or [] if str(a).startswith("table:")]
    if ex.get("kind") == "table":
        out.append(str(ex.get("item") or "").lower())
    return [t.split(".")[-1] for t in out if t]


def covers(e: dict, path: str) -> bool:
    path = str(path).strip("/")
    return any(path == w or path.startswith(w.rstrip("/") + "/") or w.endswith("/" + path) for w in _where_of(e))


def recorded(entries: list[dict], files: list[str] | None = None, tables: list[str] | None = None) -> list[dict]:
    """The expected notes about these files (or tables); every one when neither is given."""
    want_t = {str(t).split(".")[-1].lower() for t in tables or []}
    out = []
    for e in entries:
        if (not files and not tables) or any(covers(e, f) for f in files or []) or (want_t & set(_tables_of(e))):
            out.append(e)
    return out


def note_lines(entries: list[dict]) -> list[str]:
    """One line per note: "<item> (<where>): line; line [L-id]" with each line's source (a guess said so), and which
    lines came from the console when it is connected."""
    return [rules.expected_text(e["value"], e.get("basis") or "") + f" [{e['id']}]" + _from_words(e) for e in entries]


def _from_words(e: dict) -> str:
    lines = ((e.get("value") or {}).get("expected") or {}).get("lines") or []
    theirs = [ln.get("what") for ln in lines if ln.get("from") == "console"]
    if not theirs:
        return ""
    return " (from the console)" if len(theirs) == len(lines) else f" (from the console: {', '.join(map(str, theirs))})"


_PER_DAY = re.compile(r"\b(per|a|each) day\b|\bdaily\b", re.I)
_RANGE = re.compile(r"\b(range|window|period|span|lookback|picked)\b", re.I)


def _window_days(e: dict) -> float:
    """The longest time range a note states for what is read ("time range: mostly 24 h, sometimes 7 or 30 days" -> 30), in
    days; 0 when it states none."""
    days = 0.0
    for ln in ((e.get("value") or {}).get("expected") or {}).get("lines") or []:
        text = f"{ln.get('what') or ''} {ln.get('unit') or ''}"
        if ln.get("kind") != "time" or not _RANGE.search(str(ln.get("what") or "")):
            continue
        days = max(days, float(ln.get("n") or 0) / 86_400_000)
        for n, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(day|week|month)s?\b", text, re.I):
            days = max(days, float(n) * {"day": 1, "week": 7, "month": 30}[unit.lower()])
    return days


def expected_for(entries: list[dict], it: dict, driver: dict | None = None, change_files: set | None = None) -> dict | None:
    """The expected value a query row is sized by: the how-much line of a note on its file or tables whose words meet what
    grows (or the note's only how-much line, when the note is about this file). {n, words, guess, id, what, fits_in_ms?}."""
    driver = driver or {}
    tables = {str(t).split(".")[-1].lower() for t in (it.get("detail") or {}).get("tables") or []}
    want = _words(" ".join(str(driver.get(k) or "") for k in ("grows", "unit", "table")))
    if driver.get("kind") == "list":        # a list's length: "names per call", "ids in the list", "items per request"
        want |= {"call", "request", "list", "batch", "filter"}
    best, best_score = None, 0
    fits = None
    for e in entries:
        on_file = covers(e, it.get("file") or "")
        on_table = bool(tables & set(_tables_of(e)))
        ex_where = str(((e.get("value") or {}).get("expected") or {}).get("where") or "")
        on_symbol = bool(it.get("symbol")) and ex_where.endswith("#" + str(it.get("symbol")))
        if not (on_file or on_table):
            if change_files and any(covers(e, f) for f in change_files):
                for ln in ((e.get("value") or {}).get("expected") or {}).get("lines") or []:
                    if ln.get("dim") == "fits_in" and ln.get("kind") == "time":
                        fits = min(fits, float(ln["n"])) if fits else float(ln["n"])
            continue
        lines = ((e.get("value") or {}).get("expected") or {}).get("lines") or []
        how = [ln for ln in lines if ln.get("dim") == "how_much" and ln.get("kind") == "count"]
        # a time the user stated for this change's item (its API, its screen) is this read's budget too: the read is
        # part of answering it. Notes on another file of the change count, not only the query's own file.
        in_change = on_file or on_table or any(covers(e, f) for f in change_files or ())
        for ln in lines:
            if ln.get("dim") == "fits_in" and ln.get("kind") == "time" and in_change:
                fits = min(fits, float(ln["n"])) if fits else float(ln["n"])    # the tightest budget, never the last line
        for i, ln in enumerate(how):
            words = _words((ln.get("what") or "") + " " + (ln.get("unit") or ""))
            score = len(want & words) * 4 + (1 if on_file else 0) + (1 if on_table else 0)
            if on_symbol:       # a note about this very function: its first how-much line, unless another one names what grows
                score += 2 if i == 0 and not (want & words) else 1 if want & words else 0
            elif score == 1 and len(how) > 1:
                score = 0
            if score > best_score or (score == best_score and best is not None and score and float(ln["n"]) > float(best[1]["n"])):
                best, best_score = (e, ln), score       # a tie: the larger number (a 30-day window over a day), the worst case
    if best is None:
        return {"fits_in_ms": fits} if fits else None
    e, ln = best
    out = {"n": float(ln["n"]), "words": rules.line_words(ln, e.get("basis") or "") + (" from the console" if ln.get("from") == "console" else ""), "guess": rules.is_guess(ln, e.get("basis") or ""),
           "id": e["id"], "what": ln.get("what") or ""}
    days = _window_days(e) if _PER_DAY.search(f"{ln.get('what') or ''} {ln.get('unit') or ''}") else 0
    if days > 1:
        # "requests per tenant per day: 5,000,000" with "time range: 24 h, sometimes 7 or 30 days": a read over the range
        # reads up to 30 days of them (a real run held "4.3x the expected size" for a read that misses 2 s at 30 days)
        out["n"] = float(ln["n"]) * days
        out["words"] += f" × a time range of up to {days:g} days = {out['n']:,.0f}"
    if fits:
        out["fits_in_ms"] = fits
    return out


# ---- what the code says: limits read from text ----------------------------------------------------------------------------

def code_limits(text: str, rel: str, lines: tuple | None = None, most: int = 4) -> list[dict]:
    """Limits the code states (a timeout, a page size or cap, a LIMIT, a concurrency, a memory limit): [{what, n, kind:
    time|cap|conc|mem, where, words}], from `lines` (first, last) of the file when given."""
    out, seen = [], set()
    rows = text.splitlines()
    lo, hi = (lines or (1, len(rows)))
    for i in range(max(lo, 1), min(hi, len(rows)) + 1):
        ln = rows[i - 1]
        if len(ln) > 400:
            continue
        for what, rx, kind in LIMITS:
            for m in rx.finditer(ln):
                name, raw = m.group(1), (m.group(2) if m.lastindex and m.lastindex >= 2 else "")
                if kind == "sqlcap":
                    raw, name = m.group(1), "LIMIT"
                try:
                    n = float(str(raw).replace("_", "").replace(",", ""))
                except ValueError:
                    continue
                if n <= 0:
                    continue
                if kind == "time":
                    unit = (m.group(3) or "").lower() if m.lastindex and m.lastindex >= 3 else ""
                    if unit in ("s", "sec", "seconds"):
                        n *= 1000
                    elif unit in ("m", "min", "minutes"):
                        n *= 60000
                    elif not unit:
                        n = n if re.search(r"(?i)ms|millis", name) or n >= 1000 else n * 1000     # a bare small number is seconds
                if kind == "mem":
                    unit = (m.group(3) or "").lower()
                    n *= {"mi": 1024 ** 2, "gi": 1024 ** 3, "m": 1e6, "g": 1e9, "mb": 1e6, "gb": 1e9}.get(unit, 1)
                if kind in ("cap", "sqlcap") and (n < 2 or n > 10_000_000 or re.search(r"(?i)retr|attempt|len|length|char|byte|size_kb", name)):
                    continue
                key = (kind, n)
                if key in seen:
                    continue
                seen.add(key)
                words = (f"{what} {rules.ms_words(n)}" if kind == "time" else f"{what} {rules.bytes_words(n)}" if kind == "mem"
                         else f"{name} = {rules.num_words(n)}" if kind != "sqlcap" else f"LIMIT {rules.num_words(n)}")
                out.append({"what": what, "name": name, "n": n, "kind": kind, "where": f"{rel}:{i}", "words": f"{words} ({rel}:{i})"})
                if len(out) >= most:
                    return out
    return out


# ---- the major items a change adds ---------------------------------------------------------------------------------------

def _added(root: Path, f: dict) -> list[tuple[int, str]]:
    """(line, text) of the lines a changed file adds (every line of an added file)."""
    try:
        text = (Path(root) / f["path"]).read_text(errors="replace")
    except OSError:
        return []
    rows = text.splitlines()
    if f.get("status") == "added" or not f.get("lines"):
        return list(enumerate(rows, 1)) if f.get("status") == "added" else []
    out = []
    for a, b in f.get("lines") or []:
        out += [(i, rows[i - 1]) for i in range(max(a, 1), min(b, len(rows)) + 1)]
    return out


def _fn_after(rows: list[tuple[int, str]], k: int) -> str:
    for _, t in rows[k:k + 4]:
        m = FN_NAME.search(t)
        if m:
            name = next(g for g in m.groups() if g)
            if name not in ("if", "for", "while", "return", "switch", "catch"):
                return name
    return ""


def major_items(root: Path, ch: dict, most: int = 12) -> list[dict]:
    """The major items a change adds: [{kind, name, file, line, where}], a new table (a CREATE TABLE, a migration's
    create_table, a new model or entity), a new route, a new job or consumer, a new list screen (a new UI file that maps
    over data it loads). Tests, examples, scripts and docs are not read."""
    out, seen = [], set()

    def add(kind, name, f, line):
        name = (name or "").strip("\"'`/ ") or os.path.splitext(os.path.basename(f["path"]))[0]
        key = (kind, name.lower())
        if key in seen:
            return
        seen.add(key)
        out.append({"kind": kind, "name": name[:80], "file": f["path"], "line": line, "where": f"{f['path']}:{line}"})

    for f in ch.get("files") or []:
        p = f.get("path") or ""
        if f.get("status") == "deleted" or f.get("binary") or not p.endswith(SOURCE) or TEST.search(p):
            continue
        rows = _added(root, f)
        if not rows:
            continue
        for k, (i, t) in enumerate(rows):
            if len(t) > 500:
                continue
            m = TABLE_NEW.search(t)
            if m:
                add("table", next((g for g in m.groups() if g), ""), f, i)
                continue
            m = ROUTE_NEW.search(t)
            if m:
                path = next((g for g in m.groups() if g), "")
                add("api", path if path and path != "/" else _fn_after(rows, k + 1), f, i)
                continue
            if JOB_NEW.search(t):
                add("job", _fn_after(rows, k + 1) or _fn_after(rows, k), f, i)
                continue
            if QUEUE_NEW.search(t):
                add("queue", _fn_after(rows, k + 1) or _fn_after(rows, k), f, i)
                continue
            if OUTBOUND_NEW.search(t):
                host = re.search(r"https?://([\w.-]+)", t)
                add("outbound", host.group(1) if host else (_fn_after(rows, k) or _fn_after(rows, k + 1)), f, i)
                continue
            if CACHE_NEW.search(t):
                add("cache", _fn_after(rows, k) or _fn_after(rows, k + 1), f, i)
        if p.endswith(UI) and f.get("status") == "added":
            text = "\n".join(t for _, t in rows)
            if ".map(" in text and LIST_DATA.search(text):
                add("list", os.path.splitext(os.path.basename(p))[0], f, next((i for i, t in rows if ".map(" in t), 1))
        if len(out) >= most:
            break
    return out


def _covered(entries: list[dict], kind: str, name: str, path: str) -> bool:
    low = name.lower().split(".")[-1]
    for e in entries:
        ex = (e.get("value") or {}).get("expected") or {}
        if covers(e, path) and (ex.get("kind") in (kind, "other") or str(ex.get("item") or "").lower() == low):
            return True
        if kind == "table" and low in _tables_of(e):
            return True
        if str(ex.get("item") or "").lower() == low:
            return True
    return False


def missing(root: Path, ch: dict, entries: list[dict], items: list[dict] | None = None, config: dict | None = None,
            most: int = rules.EXPECTED_MISSING_MAX) -> list[dict]:
    """At most `most` missing expected values for the major items the change adds, in this order: a table, a route, a
    job or consumer, a new query whose limit has no expected value, a list screen. Each {kind, name, where, ask, read,
    line}: `read` is what CodeCop read in the code (limits near the item; a table's stated size)."""
    found = major_items(root, ch)
    for it in items or []:      # a new read with no expected value to size it by
        spec = (it.get("detail") or {}).get("limit") or {}
        if it.get("kind") == "query" and spec.get("ask") and not spec.get("nothing"):
            found.append({"kind": "query", "name": spec.get("name") or it.get("symbol") or "query", "file": it["file"], "line": it["line"],
                          # what grows not read: "how many the size of what grows at most?" read as nonsense in a real comment
                          "where": it["where"], "driver": (spec.get("unit") if spec.get("read", True) else "")
                          or ("rows does it read (per tenant, per user or per call)" if spec.get("gap") else "rows per call")})
    order = {"table": 0, "api": 1, "job": 2, "queue": 2, "query": 3, "outbound": 3, "cache": 3, "list": 4}
    found.sort(key=lambda x: order.get(x["kind"], 5))
    try:
        from .. import statedsizes
        sizes = statedsizes.load(Path(root), None, config or {})
    except Exception:       # noqa: BLE001
        sizes = {}
    out = []
    for x in found:
        if _covered(entries, x["kind"], x["name"], x["file"]):
            continue
        try:
            text = (Path(root) / x["file"]).read_text(errors="replace")
        except OSError:
            text = ""
        near = code_limits(text, x["file"], (max(1, x["line"] - 30), x["line"] + 60), most=3)
        read = [r["words"] for r in near]
        if x["kind"] == "table" and sizes.get(x["name"].split(".")[-1].lower()):
            n, basis = sizes[x["name"].split(".")[-1].lower()]
            read.insert(0, f"{x['name']} holds {n:,} rows now ({basis})")
        ask = rules.ask_words(x["kind"], x["name"], x.get("driver") or "")
        out.append({**x, "ask": ask, "read": read, "line": rules.missing_words(x["kind"], x["name"], x["where"], ask, read)})
        if len(out) >= most:
            break
    return out


RECORD_HOW = ("Record what your user says with note {kind: \"expect\", item: \"<name>\", item_kind: \"<table|api|job|query|list|...>\", "
              "path: \"<file or file#symbol>\", expected: [\"<what>: <number with unit>\", ...], source: \"user\"}; a number "
              "you work out yourself is source \"developer\" (kept as a guess until a person confirms it). Ask once, for all of "
              "them together.")


def section(root: Path, ch: dict | None, entries: list[dict], files: list[str] | None = None, items: list[dict] | None = None,
            config: dict | None = None) -> dict:
    """{recorded: [line], missing: [{..., line}], how}: what `context` and what_to_prove say about expected values."""
    rec = recorded(entries, files) if files else recorded(entries, sorted({f["path"] for f in (ch or {}).get("files") or []})) if ch else []
    miss = missing(root, ch, entries, items, config) if ch else []
    if files and miss:
        miss = [m for m in miss if any(m["file"] == f or m["file"].startswith(f.rstrip("/") + "/") for f in files)] or miss
    return {"recorded": note_lines(rec), "missing": miss, "how": RECORD_HOW if miss else ""}


def text(sec: dict) -> str:
    """The Expected part as lines."""
    out = []
    if sec.get("recorded"):
        out += ["Recorded:", *(f"- {x}" for x in sec["recorded"])]
    if sec.get("missing"):
        out += [f"Missing ({len(sec['missing'])}):", *(f"- {m['line']}" for m in sec["missing"]), sec.get("how") or ""]
    return "\n".join(x for x in out if x)


# ---- limit vs load on a row -----------------------------------------------------------------------------------------------

def load_lines(root: Path, items: list[dict], entries: list[dict]) -> None:
    """A row in a file with a recorded load and a limit the code has gets `detail.load`: the pair in one line (rules.load_line).
    Only where both numbers are known."""
    for it in items:
        if it["kind"] not in ("loop", "model_call", "query", "code") or (it.get("detail") or {}).get("load"):
            continue
        mine = [e for e in entries if covers(e, it.get("file") or "")]
        if not mine:
            continue
        load: dict = {}
        for e in mine:
            for ln in ((e.get("value") or {}).get("expected") or {}).get("lines") or []:
                if ln.get("dim") == "how_much" and ln.get("kind") == "count" and not load.get("items"):
                    load.update(items=float(ln["n"]), what=re.sub(r"(?i)\bper\b.*$", "", ln.get("what") or "items").strip() or "items")
                elif ln.get("dim") == "fits_in" and ln.get("kind") == "time" and ln.get("each"):
                    load["each_ms"] = float(ln["n"])
                elif ln.get("dim") == "how_often" and re.search(r"(?i)at once|parallel|concurren|in flight", (ln.get("unit") or "") + " " + (ln.get("what") or "")):
                    load["at_once"] = float(ln["n"])
        if not load.get("items"):
            continue
        try:
            text_ = (Path(root) / it["file"]).read_text(errors="replace")
        except OSError:
            continue
        line = int(it.get("line") or 1)
        lims = code_limits(text_, it["file"], (max(1, line - 40), line + 80), most=6)
        limit: dict = {}
        for lm in lims:
            if lm["kind"] == "time" and "time_ms" not in limit:
                limit.update(time_ms=lm["n"], where=lm["where"])
            elif lm["kind"] in ("cap", "sqlcap") and "cap" not in limit:
                limit.setdefault("where", lm["where"])
                limit["cap"] = lm["n"]
            elif lm["kind"] == "conc" and not load.get("at_once"):
                load["at_once"] = lm["n"]
        words = rules.load_line(load, limit)
        if words:
            it.setdefault("detail", {})["load"] = words


# ---- a Long run question's two numbers: how many items in one run, how long one item takes --------------------------------

RUN_ASKS = (("items", "how many items does one run of `{name}` handle at most (the most `{over}` in one run)?", "items per run: <number>"),
            ("each_ms", "how long can one item take at most, with retries?", "time per item: <number with unit> each"))
_EACH_WORDS = re.compile(r"(?i)\b(?:items?|each|per|one|single|calls?|rows?|records?|messages?|pages?|files?|documents?|requests?)\b")


def _run_notes(entries: list[dict], run: dict) -> list[dict]:
    """The expected notes about a Long run's unit: on its file, naming the unit (its item, or `file#unit`) or naming no
    function at all."""
    path = str(run.get("where") or "").split(":")[0]
    unit = str(run.get("unit") or "").lower()
    out = []
    for e in entries:
        ex = (e.get("value") or {}).get("expected") or {}
        where = str(ex.get("where") or "")
        if not covers(e, path):
            continue
        sym = where.split("#", 1)[1].split(":")[0].lower() if "#" in where else ""
        if str(ex.get("item") or "").lower() == unit or sym == unit or not sym:
            out.append(e)
    return out


def run_load(entries: list[dict], run: dict) -> dict:
    """{items, each_ms, at_once, what} recorded for a Long run's unit (only what is recorded)."""
    load: dict = {}
    for e in _run_notes(entries, run):
        for ln in ((e.get("value") or {}).get("expected") or {}).get("lines") or []:
            words = f"{ln.get('what') or ''} {ln.get('unit') or ''}"
            if ln.get("kind") == "count" and ln.get("dim") == "how_much" and "items" not in load:
                load.update(items=float(ln["n"]), what=re.sub(r"(?i)\bper\b.*$", "", ln.get("what") or "items").strip() or "items")
            elif ln.get("kind") == "time" and ln.get("dim") == "fits_in" and "each_ms" not in load and (ln.get("each") or _EACH_WORDS.search(words)):
                load["each_ms"] = float(ln["n"])
            elif ln.get("dim") == "how_often" and re.search(r"(?i)at once|parallel|concurren|in flight", words) and "at_once" not in load:
                load["at_once"] = float(ln["n"])
    return load


def close_runs(rows: list[dict], entries: list[dict]) -> None:
    """A Long run row with both numbers recorded gets `detail.load` (the limit-vs-load line) and `detail.closed`: Shown
    when the worst case fits under its limit, Problem found when it does not (rules.run_closed). Only then may the row
    read as a problem."""
    for it in rows:
        run = (it.get("detail") or {}).get("run")
        if it.get("check") != "long_run" or not isinstance(run, dict):
            continue
        got = rules.run_closed(run_load(entries, run), run.get("limit_s"), str(run.get("limit_at") or ""))
        if got:
            it["detail"]["load"] = got["result"]
            it["detail"]["closed"] = {"status": got["status"], "result": got["result"]}


def run_missing(rows: list[dict], entries: list[dict]) -> list[dict]:
    """The two numbers a Long run row needs that nobody recorded: one missing line each (the same shape as missing())."""
    out = []
    for it in rows:
        run = (it.get("detail") or {}).get("run") if isinstance(it.get("detail"), dict) else it.get("run")
        if it.get("check") != "long_run" or not isinstance(run, dict):
            continue
        have = run_load(entries, run)
        lim = run.get("limit_s")
        head = (f"`{run.get('unit')}` ({run.get('where')}) runs under a {_limw(lim)} limit ({run.get('limit_at')})" if lim
                else f"`{run.get('unit')}` ({run.get('where')}) runs under a time limit ({run.get('limit_at')})")
        for key, ask, example in RUN_ASKS:
            if have.get(key):
                continue
            q = ask.format(name=run.get("unit"), over=run.get("over") or "items")
            out.append({"kind": "job", "name": str(run.get("unit") or ""), "file": str(run.get("where") or "").split(":")[0],
                        "where": f"{str(run.get('where') or '').split(':')[0]}#{run.get('unit')}", "ask": q, "read": [],
                        "line": f"No expected value: {head}. Ask your user: {q} Record it as `{example}`."})
    return out


def _limw(seconds) -> str:
    from ..kinds.scale import limits as LIM
    return LIM.dur_words(seconds)


def with_runs(sec: dict, rows: list[dict], entries: list[dict], most: int = rules.EXPECTED_MISSING_MAX) -> dict:
    """The Expected part with a Long run's two asks first (they belong to a question on the list): at most `most` missing
    lines in all; the plain job ask for the same unit is left out."""
    runs = run_missing(rows, entries)
    if not runs:
        return sec
    names = {r["name"].lower() for r in runs}
    rest = [m for m in sec.get("missing") or [] if not (m.get("kind") == "job" and str(m.get("name") or "").lower() in names)]
    out = dict(sec)
    out["missing"] = (runs + rest)[:most]
    out["how"] = out.get("how") or RECORD_HOW
    return out


def cached_runs(root: Path, ch: dict) -> list[dict]:
    """The Long run questions raised on this very change by the last list (the candidates cached for its diff): `context`
    asks their two numbers without building the call graph again. [] when the list was not made for this change yet."""
    try:
        from . import refine as RF
        got = RF.cands_cached(root, RF.change_key(root, ch)) or {}
    except Exception:       # noqa: BLE001
        return []
    return [{"check": "long_run", "detail": {"run": c["run"]}} for c in got.get("candidates") or [] if c.get("check") == "long_run" and c.get("run")]
