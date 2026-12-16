"""The census: an independent list of what each server file does, to measure discovery and the reading against.

Discovery's rules find what they know; coverage measured over their own list cannot show what they miss. The census asks
the fast tier to read every server file once (coverage_checked.server_files: tracked, not test, not client or built code)
and list, per file: entry points (routes, handlers, jobs, consumers, schedules, commands), statements sent to a data store
(SQL, ORM, query builders, document, key-value and search stores) and calls out to other services (HTTP, RPC, publish).

Solid on large repositories:
  - every answer is cached by the file's text (sha256 with the prompt's version and the tier), so a new commit re-reads
    only the files that changed; the cache is local (`[census] cache_dir`, default the user's cache folder);
  - files go in fixed-size chunks, several calls side by side, under a price cap (`usd_per_1000_files` of the server
    files, at least `min_usd`); what the cap leaves is listed as not read, never guessed;
  - a claim must quote a fragment of its own line: the fragment is looked up near the line it names and the claim is
    dropped when it is not there (counted as `dropped`), so a guess never enters the list.

What it adds to the coverage (`compare`): each census item is found and checked, found but not checked, or not found by
discovery. The reading plan takes the entry points discovery did not find (`plan_entries`), so their files are read too.
Kept in census.json in the out dir. Settings: `[census]` (SETTINGS).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

FILE = "census.json"
VERSION = 3             # the prompt's version: a new prompt reads every file again
KINDS = ("entry", "db", "outbound")
SETTINGS = {
    "on": True,
    "model": "fast",
    "usd_per_1000_files": 3.0,      # the price cap: this much per 1,000 server files ...
    "min_usd": 1.0,                 # ... and at least this
    "chunk_chars": 60_000,          # file text one call reads
    "workers": 6,                   # calls side by side
    "timeout_s": 600,
    "call_usd": 0.10,               # the most one call may spend before the calls so far say what one costs
    "near_lines": 3,                # a quoted fragment counts within this many lines of the line it names
    "cache_dir": "",                # "" : $XDG_CACHE_HOME/codecop/census or ~/.cache/codecop/census
}

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "file": {"type": "string"}, "line": {"type": "integer"},
            "kind": {"type": "string", "enum": list(KINDS)},
            "what": {"type": "string"},
            "op": {"type": "string"},
            "quote": {"type": "string"},
        },
        "required": ["file", "line", "kind", "what", "quote"]}}},
    "required": ["items"],
}

PROMPT = """You list what server source files do. The files are below, each line numbered. Use only this text: do not open \
other files and do not run tools.

List every one of these, one item each:
- kind "entry": a place where code starts from outside: an HTTP route or handler (the line that registers the route, or \
the handler when the framework routes by name or by file), a GraphQL or RPC operation, a queue or topic consumer, a \
background job's run method, a scheduled or periodic task, a CLI command, a websocket or event handler. `what`: the method \
and path, or the job, task or command name.
- kind "db": each statement the code sends to a data store: an ORM or query-builder call that runs a query or a write, raw \
SQL run, a document, key-value, cache or search store command. One item per call that runs it (a builder chain is one \
item, at the line that runs it). Only where the data-store library or driver itself is called (an ORM's or query \
builder's own methods, a driver, a client): not a call to the application's own function or method that sends the query \
in its body (that body is listed in its own file), even when it is passed a pool, connection or context. But a call \
that passes the query itself (SQL text, a query object or builder) to a helper that runs it, the application's own \
included, is a statement here, at that call. Not: model or \
schema declarations, migrations' table definitions, imports. `what`: the store or library and the table, collection or \
key; `op`: read or write.
- kind "outbound": a call to another service: an HTTP request, an RPC or SDK client call to a remote API, a message \
published to a queue or topic, an email or webhook sent. `what`: the target (host, client, topic); `op`: what it does.

For every item: `file` exactly as named in its header, `line` the line number, and `quote` a short fragment (up to 60 \
characters) copied exactly from that line. An item without a fragment of its own line is wrong: leave it out. List \
nothing you are not sure of. Return {"items": []} when a file has none.
"""


def settings_of(cfg: dict | None) -> dict:
    return {**SETTINGS, **((cfg or {}).get("census") or {})}


def cache_dir(st: dict) -> Path:
    d = str(st.get("cache_dir") or "")
    if d:
        return Path(d).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "codecop" / "census"


def _key(text: str, tier: str) -> str:
    return hashlib.sha256(f"v{VERSION}\0{tier}\0".encode() + text.encode("utf-8", "replace")).hexdigest()


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def check(lines: list[str], item: dict, near: int) -> int | None:
    """The line the item's quote is on (1-based), the nearest to the line it names within `near`, or None."""
    q = _norm(item.get("quote"))
    if len(q) < 3:
        return None
    try:
        at = int(item.get("line") or 0)
    except (TypeError, ValueError):
        return None
    best = None
    for n in range(max(at - near, 1), min(at + near, len(lines)) + 1):
        if q in _norm(lines[n - 1]) and (best is None or abs(n - at) < abs(best - at)):
            best = n
    if best is None and at >= 1:        # a quote spread over the named line and the next
        joined = _norm("".join(lines[max(at - 1, 0):at + 1]))
        if q in joined:
            best = at
    return best


def _parts(rel: str, text: str, size: int) -> list[tuple[str, int, int, str]]:
    """A file as (rel, first line, last line, numbered text) pieces of at most `size` characters."""
    lines = text.splitlines()
    out, buf, first, n = [], [], 1, 0
    for i, ln in enumerate(lines, 1):
        row = f"{i}| {ln[:400]}\n"
        if buf and n + len(row) > size:
            out.append((rel, first, i - 1, "".join(buf)))
            buf, first, n = [], i, 0
        buf.append(row)
        n += len(row)
    if buf or not out:
        out.append((rel, first, len(lines), "".join(buf)))
    return out


def _chunks(pieces: list[tuple[str, int, int, str]], size: int) -> list[list[tuple[str, int, int, str]]]:
    out, cur, n = [], [], 0
    for p in pieces:
        if cur and n + len(p[3]) > size:
            out.append(cur)
            cur, n = [], 0
        cur.append(p)
        n += len(p[3])
    if cur:
        out.append(cur)
    # Fill gaps between whole files without increasing context size or splitting
    # additional files. Keep the original ordering whenever it costs no extra calls.
    if len(out) <= 1 or (len(out) - 1) * size < sum(len(p[3]) for p in pieces):
        return out
    from bisect import bisect_left, insort
    bins, free = [], []
    for index, piece in sorted(enumerate(pieces), key=lambda pair: -len(pair[1][3])):
        length = len(piece[3])
        slot = bisect_left(free, (length,))
        if slot == len(free):
            remaining, bucket = size, len(bins)
            bins.append([])
        else:
            remaining, bucket = free.pop(slot)
        bins[bucket].append((index, piece))
        if remaining > length:
            insort(free, (remaining - length, bucket))
    if len(bins) >= len(out):
        return out
    return [[p for _, p in chunk] for chunk in sorted(sorted(bucket) for bucket in bins)]


def _prompt(chunk) -> str:
    body = []
    for rel, a, b, text in chunk:
        span = f" (lines {a}-{b})" if a > 1 else ""
        body.append(f"\n===== FILE {rel}{span} =====\n{text}")
    return PROMPT + "".join(body)


def files_of(root: Path, inventory: dict) -> list[str] | None:
    from .coverage_checked import server_files
    sf = server_files(root, inventory)
    return None if sf is None else sorted(sf["files"])


def run(root: Path, out_dir: Path, runner, inventory: dict, settings: dict | None = None, log=print,
        files: list[str] | None = None) -> dict:
    """Read the server files (or `files`) and write census.json. `runner`: an agent runner (a budget-wrapped one in a scan)."""
    st = {**SETTINGS, **(settings or {})}
    root, out_dir = Path(root), Path(out_dir)
    listed = files if files is not None else files_of(root, inventory)
    if listed is None:
        raise ValueError("the repository is not on this machine: no census")
    tier = str(st["model"])
    cdir = cache_dir(st)
    cdir.mkdir(parents=True, exist_ok=True)
    cap = round(max(float(st["min_usd"]), len(listed) / 1000 * float(st["usd_per_1000_files"])), 2)
    texts, keys, results = {}, {}, {}
    for rel in listed:
        try:
            texts[rel] = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        keys[rel] = _key(texts[rel], tier)
        hit = cdir / f"{keys[rel]}.json"
        if hit.is_file():
            try:
                results[rel] = json.loads(hit.read_text())["items"]
            except (OSError, ValueError, KeyError):
                pass
    cached = len(results)
    todo = [rel for rel in listed if rel in texts and rel not in results]
    pieces = [p for rel in todo for p in _parts(rel, texts[rel], int(st["chunk_chars"]))]
    chunks = _chunks(pieces, int(st["chunk_chars"]))
    log(f"census: {len(listed)} server files, {cached} from the cache, {len(todo)} to read in {len(chunks)} call(s); "
        f"cap ${cap:,.2f}")
    lock = threading.Lock()
    spent, chars_done, calls, failed = [0.0], [0], [0], [0]
    got: dict[str, list] = {rel: [] for rel in todo}
    parts_left = {rel: sum(1 for p in pieces if p[0] == rel) for rel in todo}
    stopped = [""]
    total_chars = sum(len(p[3]) for p in pieces) or 1

    def one(chunk):
        size = sum(len(p[3]) for p in chunk)
        with lock:
            if stopped[0]:
                return
            # the next call's price from the calls so far (per character); none yet: no check
            per = spent[0] / chars_done[0] if chars_done[0] else 0.0
            if spent[0] + per * size > cap:
                stopped[0] = "cap"
                return
            # what this call may spend: a few times what the calls so far cost a character, not the whole cap (a scan's
            # budget refuses a call that asks for more than is left)
            call_cap = round(min(cap - spent[0], max(3 * per * size, float(st["call_usd"]))), 2)
        t0 = time.time()
        try:
            res = runner.run(_prompt(chunk), SCHEMA, root, model=tier, timeout_s=int(st["timeout_s"]),
                             max_budget_usd=max(call_cap, 0.02))
        except Exception as e:  # noqa: BLE001 - a failed call leaves its files unread, the others go on
            with lock:
                failed[0] += 1
                spent[0] += float(getattr(e, "cost_usd", 0.0) or 0.0)
                if "budget" in str(e).lower() or "limit" in type(e).__name__.lower():
                    stopped[0] = stopped[0] or "budget"     # the run's budget or the plan's limit: no call after it
            log(f"census: a call failed ({type(e).__name__}: {str(e)[:160]})")
            return
        names = {p[0] for p in chunk}
        with lock:
            spent[0] += float(res.cost_usd or 0.0)
            chars_done[0] += size
            calls[0] += 1
            for it in (res.output or {}).get("items") or []:
                f = str(it.get("file") or "").strip().lstrip("./")
                if f in names:
                    got[f].append(it)
            for rel, a, b, _t in chunk:
                parts_left[rel] -= 1
                if not parts_left[rel]:
                    results[rel] = got[rel]
                    (cdir / f"{keys[rel]}.json").write_text(json.dumps({"items": got[rel]}))
            n = calls[0]
        if n % 10 == 0 or n == len(chunks):
            log(f"census: {n}/{len(chunks)} calls, ${spent[0]:,.2f} ({chars_done[0] / total_chars:.0%} of the text), "
                f"last {time.time() - t0:.0f}s")

    with ThreadPoolExecutor(max_workers=max(int(st["workers"]), 1)) as pool:
        for f in as_completed([pool.submit(one, c) for c in chunks]):
            f.result()
    near = int(st["near_lines"])
    items, dropped = [], 0
    for rel in listed:
        if rel not in results:
            continue
        lines = texts[rel].splitlines()
        seen = set()
        for it in results[rel]:
            kind = it.get("kind")
            ln = check(lines, it, near) if kind in KINDS else None
            if ln is None:
                dropped += 1
                continue
            k = (kind, ln)
            if k in seen:
                continue
            seen.add(k)
            items.append({"file": rel, "line": ln, "kind": kind, "what": str(it.get("what") or "")[:160],
                          "op": str(it.get("op") or "")[:40], "quote": str(it.get("quote") or "")[:80]})
    _mark_own_calls(items, texts)
    unread = [rel for rel in listed if rel not in results]
    doc = {"schema_version": 1, "version": VERSION, "tier": tier, "files": len(listed), "read": len(listed) - len(unread),
           "cached": cached, "unread": unread, "cap_usd": cap, "spent_usd": round(spent[0], 4), "calls": calls[0],
           "failed_calls": failed[0], "stopped": stopped[0] or ("failed" if unread else ""), "dropped": dropped,
           "items": items}
    (out_dir / FILE).write_text(json.dumps(doc, indent=1))
    by = {k: sum(1 for i in items if i["kind"] == k and not i.get("via")) for k in KINDS}
    log(f"census: read {doc['read']} of {doc['files']} server files (${doc['spent_usd']:,.2f}); "
        f"{by['entry']} entry points, {by['db']} data-store statements, {by['outbound']} calls out; {dropped} claims dropped")
    return doc


DEF = re.compile(r"\b(?:fn|def|function|func)\s+(?:self\.)?(\w+)|^\s*(?:(?:public|private|protected|static|async|override)\s+)*"
                 r"(\w+)\s*\([^)]*\)\s*(?::\s*[^={]+)?\{\s*$")
TYPE_DEF = re.compile(r"\b(?:struct|class|enum|impl(?:<[^>]*>)?(?:\s+\w+(?:<[^>]*>)?\s+for)?|module|object|interface|type)\s+(\w+)")
SQL_TEXT = re.compile(r"""[`'"]\s*(?:SELECT|INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM|WITH\s+\w+\s+AS|MERGE|UPSERT)\b""", re.I)
CALLS = re.compile(r"\b([A-Z]\w*)(?:::|\.)(\w+)\s*[(!]|(?<![.\w:])([a-z_]\w{4,})\s*\(")


def _mark_own_calls(items: list[dict], texts: dict[str, str]) -> None:
    """A data-store item whose line calls the application's own function that holds data-store items in its body is a
    call through the app (`via`: that function), not a statement: `Type::name(` / `Type.name(` with `Type` defined in the
    repository, or a bare `name(` call; `name` a function of the repository holding a data-store item of the census."""
    types, holders = set(), set()
    for rel, text in texts.items():
        types.update(TYPE_DEF.findall(text))
    for it in items:
        if it["kind"] != "db":
            continue
        lines = texts[it["file"]].splitlines()
        for n in range(it["line"] - 1, max(it["line"] - 200, 0) - 1, -1):
            m = DEF.search(lines[n])
            if m:
                holders.add(m.group(1) or m.group(2))
                break
    for it in items:
        if it["kind"] != "db":
            continue
        lines = texts[it["file"]].splitlines()
        ln = lines[it["line"] - 1]
        if DEF.search(ln) or SQL_TEXT.search("\n".join(lines[it["line"] - 1:it["line"] + 3])):
            continue        # a definition, or a call handed the query's text: the statement is here
        for t, name, bare in CALLS.findall(ln):
            if (t and t in types and name in holders) or (bare and bare in holders):
                it["via"] = f"{t}::{name}" if t else bare
                break


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


# ---- against discovery and the reading -------------------------------------------------------------------------------

def _sites_by_file(inventory: dict) -> dict[str, list[tuple[int, int, dict]]]:
    out: dict[str, list] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or not s.get("file"):
            continue
        a = int(s.get("line") or 0)
        out.setdefault(s["file"], []).append((a, int(s.get("end_line") or a), s))
    return out


def _eps_by_file(inventory: dict) -> dict[str, list[dict]]:
    out: dict[str, list] = {}
    for e in inventory.get("entry_points") or []:
        if e.get("kind") != "test" and e.get("file"):
            out.setdefault(e["file"], []).append(e)
    return out


def _words(s: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", s or "")}


def _by_symbol(inventory: dict) -> dict[str, list[dict]]:
    """An entry point's handler name (the last part of its symbol) -> the entry points with it."""
    seen: dict[str, list] = {}
    for e in inventory.get("entry_points") or []:
        parts = re.split(r"[#.:/]+", str(e.get("symbol") or ""))
        name = parts[-1].lower() if parts else ""
        if e.get("kind") != "test" and len(name) > 3:
            seen.setdefault(name, []).append(e)
    return seen


DEF_NAME = re.compile(r"\b(?:def|fn|func|function)\s+(\w+)|^\s*(?:(?:public|private|protected|static|async|final)\s+)+[\w<>\[\],.?\s]*?\b(\w+)\s*\(")


def _one_of(cands: list[dict], f: str) -> dict | None:
    """One entry point of several with the same handler name: the only one, or the one registered beside the handler's
    file (Django's views.py and its urls.py), else the one whose file shares the longest leading path, when one does."""
    if len(cands) == 1:
        return cands[0]
    d = os.path.dirname(f)
    same = [e for e in cands if os.path.dirname(str(e.get("file") or "")) == d]
    if same:
        return min(same, key=lambda e: int(e.get("line") or 0))
    depth = [(len(os.path.commonpath([f, str(e.get("file") or "")]).split("/")) if e.get("file") and os.path.commonpath([f, str(e["file"])]) else 0, e)
             for e in cands]
    best = max(n for n, _ in depth)
    top = [e for n, e in depth if n == best]
    return top[0] if best and len(top) == 1 else None


def _by_name(it: dict, sym: dict[str, list[dict]], f: str) -> dict | None:
    """The entry point of a handler whose route is registered elsewhere: the function the census quote defines, by name
    (of several with that name, the one beside the handler's file); else a word of `what` only one entry point has."""
    m = DEF_NAME.search(it.get("quote") or "")
    first = (m.group(1) or m.group(2)).lower() if m else ""
    if first in sym:
        hit = _one_of(sym[first], f)
        if hit:
            return hit
    return next((sym[w][0] for w in sorted(_words(it.get("what"))) if w != first and len(sym.get(w) or ()) == 1), None)


RECEIVER_CALL = re.compile(r"(?:\bthis\.|\bself\.)?(\w+)\s*\.\s*(\w+)\s*(?:\(|$)")


def _by_method(inventory: dict) -> dict[str, list[dict]]:
    """A call site's method name -> sites, for sites inside a declared method of a type (`Type.name`): a Spring Data
    `@Query` on a repository interface, called from a service elsewhere."""
    out: dict[str, list] = {}
    for s in inventory.get("call_sites") or []:
        sym = str(s.get("symbol") or "")
        if s.get("is_test") or "." not in sym:
            continue
        out.setdefault(sym.rsplit(".", 1)[-1].lower(), []).append(s)
    return out


def _declared(quote: str, methods: dict[str, list[dict]], op: str = "") -> dict | None:
    """The site of the declared method a call names, when its receiver names one type: `this.userRepository.
    findActive(` -> UserRepository.findActive; `repository.findByX(` when one type ending in Repository declares findByX.
    Of the same kind (read or write): a model's own save() holding another query is not the save."""
    for recv, name in RECEIVER_CALL.findall(quote or ""):
        cands = [s for s in methods.get(name.lower()) or () if not op or bool(s.get("writes")) == (op == "write")]
        r = recv.lower().lstrip("_")
        if not cands or len(name) < 4 or len(r) < 4:
            continue
        types = {str(s["symbol"]).rsplit(".", 1)[0].rsplit(".", 1)[-1].lower() for s in cands}
        fit = [t for t in types if t == r or t.endswith(r)]
        if len(fit) == 1:
            return next(s for s in cands if str(s["symbol"]).rsplit(".", 1)[0].rsplit(".", 1)[-1].lower() == fit[0])
    return None


EVAL_NAME = re.compile(r"(?:\bfor\s+\w+(?:\s*,\s*\w+)*\s+in\s+|\b(?:list|len|tuple|set|bool)\(\s*|\(\s*)(\w+)\b|(\w+)\s*\.\s*\w+\s*\(")
BUILD_REACH = 40      # lines from a query's build (`qs = Model.objects.filter(..)`, `String sql = "..."`) to its use


def _built_above(f: str, ln: int, quote: str, sites: list[tuple[int, int, dict]], text_of) -> dict | None:
    """A statement built in a name and run later: the census names the line that runs it (`list(qs)`, `q.update(..)`,
    `jdbcTemplate.query(sql, ..)`), discovery the line that builds it. The site whose lines hold the last assignment
    to a name the quote uses, within BUILD_REACH lines above, both reads (the caller keeps writes out: `obj = get(..)`
    then `obj.save()` are two statements)."""
    lines = text_of(f)
    if not lines:
        return None
    names = [a or b for a, b in EVAL_NAME.findall(quote or "")]
    for name in [n for n in names if len(n) > 1 and n not in ("self", "this", "cls", "super")][:4]:
        # an assignment that starts a statement (`String sql =`, `const qs =`, `qs = (`), not a keyword argument
        assign = re.compile(rf"^\s*(?:(?:final|const|let|var|val)\s+)?(?:[\w<>\[\],.?]+\s+)?{re.escape(name)}\s*(?::[^=]+)?=(?!=)")
        for i in range(ln - 1, max(0, ln - 1 - BUILD_REACH), -1):
            text = lines[i - 1] if i - 1 < len(lines) else ""
            if assign.search(text) and not text.rstrip().endswith(","):
                opens = text.rstrip().endswith(("(", "[", "{", "\\", "="))     # the statement goes on below
                hit = next((s for a, b, s in sites if (a <= i <= b or opens and i < a <= i + 4) and not s.get("writes")), None)
                if hit:
                    return hit
                break
    return None


PATH = re.compile(r"(/[\w/:{}<>\[\].*-]*)")
ACTION = re.compile(r"([\w/]+#\w+)")
RESOURCE = re.compile(r"\bresources?\s+:?(\w+)")


def _path(text: str) -> str:
    """A route's path with its parameters as `:`: `/api/v1/customers/{id}` and `/api/v1/customers/:id` the same."""
    m = PATH.search(text or "")
    if not m:
        return ""
    p = re.sub(r"\{[^}]*\}|<[^>]*>|\[[^\]]*\]|:\w+|\*\w*", ":", m.group(1).lower()).rstrip("/")
    return p if p.strip("/:") else ""


def _by_path(what: str, paths: dict[str, dict], actions: dict[str, dict]) -> dict | None:
    """The entry point whose path the route table's line names: its `controller#action`, the same path, a path it
    ends, or for a resource line (`resources :customers`) one with that segment."""
    for a in ACTION.findall(what):
        if a.lower().rsplit("/", 1)[-1] in actions:
            return actions[a.lower().rsplit("/", 1)[-1]]
    m = RESOURCE.search(what)
    if m:
        seg = m.group(1).lower()
        hit = next((e for q, e in paths.items() if seg in q.split("/")), None)
        if hit:
            return hit
    p = _path(what)
    if p:
        if p in paths:
            return paths[p]
        return next((e for q, e in paths.items() if q.endswith(p) and len(p) > 3), None)
    return None


def match(inventory: dict, census: dict, near: int = 3, root: Path | None = None) -> list[dict]:
    """Each census item with what discovery has for it: `site` (a call site id) or `entry` (an entry point key).
    `root`: the repository, to tie a statement built in a name to the line that runs it (_built_above)."""
    sites, eps, sym = _sites_by_file(inventory), _eps_by_file(inventory), _by_symbol(inventory)
    methods = _by_method(inventory)
    texts: dict[str, list[str]] = {}

    def text_of(f: str) -> list[str]:
        if root is None:
            return []
        if f not in texts:
            try:
                texts[f] = (Path(root) / f).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                texts[f] = []
        return texts[f]
    paths: dict[str, dict] = {}
    actions = {}        # `controller#action` (a Rails route named by its handler) -> the entry point
    for e in inventory.get("entry_points") or []:
        for a in ACTION.findall(f"{e.get('name') or ''} {e.get('symbol') or ''}"):
            actions.setdefault(a.lower().rsplit("/", 1)[-1], e)
        p = _path(str(e.get("name") or ""))
        if p and e.get("kind") != "test":
            paths.setdefault(p, e)
    out = []
    for it in census.get("items") or []:
        f, ln = it["file"], int(it["line"])
        hit = None
        if it["kind"] == "outbound":    # discovery keeps no outbound call sites (the Architecture map counts them)
            pass
        elif it["kind"] == "db":
            for a, b, s in sites.get(f, ()):
                if a - near <= ln <= b + near:
                    hit = s.get("id")
                    break
            if hit is None:
                op = str(it.get("op") or "")
                s = _declared(it.get("quote") or "", methods, op) or (
                    _built_above(f, ln, it.get("quote") or "", sites.get(f, ()), text_of) if op != "write" else None)
                hit = s.get("id") if s else None
        else:
            cand = eps.get(f, ())
            best = min(cand, key=lambda e: abs(int(e.get("line") or 0) - ln), default=None)
            if best is not None and abs(int(best.get("line") or 0) - ln) <= near:
                hit = best
            else:       # a route table names its handler elsewhere: the same name of the same file
                w = _words(it.get("what"))
                hit = next((e for e in cand if _words(str(e.get("name") or "")) & w), None)
            if hit is None:     # a handler whose route is registered in another file: its name, beside the handler's file
                hit = _by_name(it, sym, f)
            if hit is None and not cand:    # a route table: its routes are placed at their handlers, in other files
                hit = _by_path(f"{it.get('what') or ''} {it.get('quote') or ''}", paths, actions)
            hit = (hit.get("kind"), hit.get("name"), hit.get("file"), hit.get("line")) if hit else None
        out.append({**it, "found": hit})
    return out


def compare(inventory: dict, census: dict, judged_ids: set[str], read_files: set[str] | None, near: int = 3,
            root: Path | None = None) -> dict:
    """{files: {read, total}, by kind: {total, found_checked, found, not_found}, not_found_files: top files}.
    Checked: a data-store statement judged; an entry point or a call out whose file a hunt read."""
    rows = match(inventory, census, near, root)
    out = {"files": {"read": int(census.get("read") or 0), "total": int(census.get("files") or 0)},
           "spent_usd": census.get("spent_usd"), "dropped": census.get("dropped")}
    nf: dict[str, int] = {}
    for k in KINDS:
        mine = [r for r in rows if r["kind"] == k]
        if k == "db":
            via = [r for r in mine if r.get("via")]
            mine = [r for r in mine if not r.get("via")]
            out["db_via_app"] = len(via)
            ok = [r for r in mine if r["found"] and r["found"] in judged_ids]
        elif read_files is None:
            ok = []
        else:
            ok = [r for r in mine if (r["found"] or k == "outbound") and r["file"] in read_files]
        if k == "outbound":     # not compared with discovery: read by a hunt or not
            out[k] = {"total": len(mine), "read": len(ok)}
            continue
        miss = [r for r in mine if not r["found"]]
        for r in miss:
            nf[r["file"]] = nf.get(r["file"], 0) + 1
        out[k] = {"total": len(mine), "found_checked": len(ok), "found": len(mine) - len(miss), "not_found": len(miss)}
    out["not_found_files"] = [{"file": f, "items": n} for f, n in sorted(nf.items(), key=lambda x: (-x[1], x[0]))[:20]]
    if census.get("unread"):
        out["unread_files"] = len(census["unread"])
    return out


def line(c: dict) -> str:
    """The one compact line of the coverage."""
    e, d = c.get("entry") or {}, c.get("db") or {}
    f = c.get("files") or {}
    return (f"Census (an independent read of {f.get('read', 0):,} of {f.get('total', 0):,} server files): "
            f"entry points {e.get('found', 0)}/{e.get('total', 0)} found by discovery, "
            f"data-store statements {d.get('found', 0)}/{d.get('total', 0)} found, {d.get('found_checked', 0)} judged")


def plan_entries(inventory: dict, census: dict | None) -> dict:
    """The inventory with the census's entry points discovery did not find added (kind `census`), for the reading plan."""
    if not census:
        return inventory
    extra = [{"kind": "census", "name": r.get("what") or f"{r['file']}:{r['line']}", "file": r["file"], "line": r["line"]}
             for r in match(inventory, census) if r["kind"] == "entry" and not r["found"]]
    if not extra:
        return inventory
    return {**inventory, "entry_points": list(inventory.get("entry_points") or []) + extra}
