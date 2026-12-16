"""Repeated work around database reads: the same reads run again and again across calls, requests or a timer, where no
single statement sits in a literal loop (the loops stage and the queries-in-loops kind see that case). Five classes:

- poll_requery: a timer (a front-end `refetchInterval`, `setInterval`, SWR/Apollo polling, an rxjs `interval` behind a
  server-sent stream, a Go ticker, a Rust interval, a worker loop that sleeps) whose callback reaches database reads;
  a front-end timer is followed through its hooks to the API path it calls and from there to the route and its reads.
  Also a broadcast of a refresh event to every connected client (each client fetches again).
- refill_loop: a conditional loop (`loop`, `while`, `for {}`) whose body calls a function that reaches reads, so every
  turn re-runs that function's whole read set ("load until N", re-run after a reset).
- fanout_reads: a loop over items (or a map/join over them) whose body calls a function that reaches reads or an outside
  call, one hop or more away (a helper per item: a whole catalog read per id, a per-card reload).
- per_request_rebuild: a request path that builds a full list from reads and then pages it in code (skip/take, slice,
  subList), so each page, sort or search rebuilds the whole set.
- search_fullscan: a request path that filters rows in code by a search term after reading them, or a statement that
  matches a term with LIKE / ILIKE / position() and no LIMIT.

All five walk discovery's call graph (finders/graph.py) and the inventory's statements. Each place cites its hops
(function, file:line, the line each is called on) so the question can be narrow.
"""

from __future__ import annotations

import ast
import re

from . import place
from .graph import API_PATH, Graph, fmt_hops
from .src import NOT_SERVER, Src, lang_of

FRONT_EXT = (".tsx", ".jsx", ".vue", ".svelte")
DEPTH = 6

# ---------------------------------------------------------------------------- shared


def graph_of(ctx) -> Graph | None:
    """The graph, built once per finders run; None (and a note) when there is no inventory or it cannot be built."""
    if not hasattr(ctx, "_repeat_graph"):
        g = None
        notes = getattr(ctx, "notes", None)
        if ctx.inventory is None:
            if notes is not None:
                notes["repeat"] = "repeated-work classes not listed: no inventory of statements in this out dir (run discovery)"
        else:
            try:
                g = Graph(ctx)
            except Exception as e:      # noqa: BLE001 -- no grammar or a graph that cannot be built: said, not silent
                if notes is not None:
                    notes["repeat"] = f"repeated-work classes not listed: call graph not built ({type(e).__name__})"
            if g is not None and g.missing and notes is not None:
                notes["repeat_languages"] = "not listed: no call graph for " + ", ".join(
                    f"{l} ({g.files_by_lang.get(l, 0)} files)" for l in g.missing)
        ctx._repeat_graph = g
    return ctx._repeat_graph


def src_any(ctx, rel: str) -> Src | None:
    """A server file through the finders' reader; a front-end component file read the same way as TypeScript."""
    if lang_of(rel):
        return ctx.src(rel)
    if not rel.endswith(FRONT_EXT):
        return None
    cache = ctx.__dict__.setdefault("_front_src", {})
    if rel not in cache:
        text = ctx.text(rel)
        cache[rel] = Src(rel, text, "typescript") if text and len(text) < 2_000_000 and max(map(len, text.splitlines() or [""])) < 4000 else None
    return cache[rel]


def _match_close(code: str, i: int) -> int:
    """Offset of the bracket closing the one at `i` (or len)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[code[i]]]
    j = i + 1
    while j < len(code) and stack:
        c = code[j]
        if c in pairs:
            stack.append(pairs[c])
        elif c in ")]}":
            if stack and c == stack[-1]:
                stack.pop()
            else:
                return j
        j += 1
    return j - 1


def _open_before(code: str, i: int) -> int:
    """Offset of the innermost unclosed '(' before `i`, or -1."""
    depth = 0
    j = i - 1
    while j >= 0:
        c = code[j]
        if c in ")]}":
            depth += 1
        elif c in "([{":
            if depth == 0 and c == "(":
                return j
            depth = max(depth - 1, 0) if c != "(" or depth else depth
        j -= 1
    return -1


def _block(s: Src, line: int, pos: int | None = None) -> tuple[int, int]:
    """Lines of the block a loop header at `line` opens (braces; indentation in Python)."""
    if s.lang == "python":
        ln = s.line(line)
        ind = len(ln) - len(ln.lstrip())
        j = line + 1
        while j <= len(s.lines) and (not s.line(j).strip() or len(s.line(j)) - len(s.line(j).lstrip()) > ind):
            j += 1
        return line, j - 1
    code = s.code
    start = s._starts[line - 1] if pos is None else pos
    k = code.find("{", start)
    if k < 0 or s.line_of(k) > line + 3:
        return line, line
    return line, s.line_of(_match_close(code, k))


def _reads_line(hits, g: Graph, n: int = 3) -> list[str]:
    out = []
    seen = set()
    for site, path in hits:
        k = (site["file"], site["line"])
        if k in seen:
            continue
        seen.add(k)
        tabs = ",".join((site.get("tables") or [])[:3])
        out.append(f"read {site['file']}:{site['line']}" + (f" ({tabs})" if tabs else "") + (f" via {fmt_hops(path, g)}" if len(path) > 1 else ""))
        if len(out) >= n:
            break
    return out


def _server(rel: str) -> bool:
    return not NOT_SERVER.search(rel)


# ---------------------------------------------------------------------------- poll_requery

FRONT_TIMER = re.compile(r"\b(refetchInterval|refreshInterval|pollInterval|pollingInterval)\s*:\s*(?!false\b|0\b|undefined\b|null\b)"
                         r"([^,}\n]+)|\b(setInterval|useInterval|startPolling)\s*\(")
SERVER_TIMER = re.compile(r"\b(?:rxjs\.)?interval\s*\(\s*[\w.]+\s*\)\s*\.\s*pipe\s*\(|\btimer\s*\(\s*\d+\s*,\s*[\w.]+\s*\)\s*\.\s*pipe\s*\(|"
                          r"\bsetInterval\s*\(|\btime\.(?:NewTicker|Tick)\s*\(|\btokio::time::interval\w*\s*\(|\binterval\s*\(\s*Duration::|"
                          r"@Interval\s*\(|\bschedule\.every\s*\(|\bIntervalTrigger\b|add_job\s*\([^\n]*['\"]interval['\"]")
SLEEP = re.compile(r"\b(?:asyncio\.sleep|time\.sleep|time\.Sleep|tokio::time::sleep|thread::sleep|Thread\.sleep|setTimeout|sleep)\s*\(|"
                   r"\.tick\(\)|<-\s*\w*(?:ticker|Ticker|tick)\w*\.C\b|<-\s*time\.After\(")
RETRY = re.compile(r"(?i)\b(retr(y|ies)|attempts?|backoff)\b")
BROADCAST = re.compile(r"\b(?:io|server|wss|socketServer|ioRef|this\.server)\??\.(?:sockets\.)?emit\s*\(\s*['\"`]([\w:.\-]*(?:refresh|reload|invalidat|sync|changed|update)[\w:.\-]*)['\"`]", re.I)
PASS_THROUGH = re.compile(r"^\s*(?:options?|opts|props|args|params|config|cfg)\??\.\w+|^\s*\w*[Ii]nterval\w*\s*$")
METHOD = re.compile(r"\bmethod\s*:\s*['\"`](GET|POST|PUT|PATCH|DELETE)['\"`]|\b(?:axios|http|api|client)\.(get|post|put|patch|delete)\s*[(<]", re.I)


def _const(s: Src, name: str) -> str:
    m = re.search(rf"\b(?:const|let|var|static|final)?\s*{re.escape(name)}\s*(?::\s*[\w<>]+\s*)?=\s*([\w_.* ]+)", s.nocom)
    return m.group(1).strip()[:40] if m else ""


def _api_of(g: Graph, ctx, starts, depth: int = 5) -> list[tuple[object, object, list]]:
    """(route entry, function holding the path, path of functions) for every API path literal reached from `starts`."""
    out, seen = [], set()
    lines = ctx.__dict__.setdefault("_raw_lines", {})
    for f, path in g.reached_fns(starts, depth=depth, max_nodes=300):
        if f.file not in lines:     # generated API clients included: they hold the paths
            lines[f.file] = ctx.text(f.file).splitlines()
        body = "\n".join(lines[f.file][f.start - 1:f.end])
        for m in API_PATH.finditer(body):
            lit = m.group(1)
            if lit.count("/") < 2 or lit.endswith((".png", ".svg", ".css", ".js", ".json", ".html")):
                continue
            mh = METHOD.search(body)
            for h in reversed(path[:-1]):       # the method is often set by the caller of the URL helper
                if mh:
                    break
                mh = METHOD.search("\n".join(lines.get(h.file, [])[h.start - 1:h.end]))
            meth = (mh.group(1) or mh.group(2) or "").upper() if mh else ""
            e = g.route_for(lit, meth)
            if e is not None and id(e) not in seen:
                seen.add(id(e))
                out.append((e, f, path))
        for e in _rpc_routes(g, body) + _member_routes(g, ctx, f, body):
            if id(e) not in seen:
                seen.add(id(e))
                out.append((e, f, path))
    return out


# a typed RPC client call: `trpc.notices.unread.useQuery(`, `api.post.list.query(`, `utils.a.b.fetch(`
RPC_CALL = re.compile(r"\b[\w$]+((?:\.[\w$]+){2,4})\.(?:use\w*Query|query|mutate|useMutation|fetch|prefetch|ensureData)\s*\(")


def _rpc_routes(g: Graph, body: str) -> list:
    """Entry points named `TRPC <router>.<procedure>` (discovery's tRPC rule) that a typed client call in `body` names."""
    procs = getattr(g, "_rpc", None)
    if procs is None:
        procs = g._rpc = {e.name.split(" ", 1)[1]: e for e in g.entries if e.name.startswith("TRPC ")}
    out = []
    if not procs:
        return out
    for m in RPC_CALL.finditer(body):
        segs = m.group(1).strip(".").split(".")
        for k in range(len(segs)):
            e = procs.get(".".join(segs[k:]))
            if e is not None:
                out.append(e)
                break
    return out


IMPORT = re.compile(r"""import\s+(?:([\w$]+)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s*['"]([^'"]+)['"]""")


def _module_file(ctx, here: str, spec: str) -> str | None:
    """The repository file an import specifier names (relative, or an alias such as `@/` or `~/` read as a source root)."""
    import posixpath
    if spec.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(here), spec))
    elif spec[:2] in ("@/", "~/"):
        base = spec[2:]
    else:
        return None
    if "_file_set" not in ctx.__dict__:
        ctx._file_set = set(ctx.all_files)
    files = ctx._file_set
    for ext in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js", "/index.tsx"):
        cand = base + ext
        if cand in files:
            return cand
        hits = [f for f in files if f.endswith("/" + cand)]
        if len(hits) == 1:
            return hits[0]
    return None


def _member_routes(g: Graph, ctx, f, body: str) -> list:
    """`chatAPI.listRooms()` where `chatAPI` is an imported object of API helpers (`listRooms: () => api.get('/x/y/')`): the
    helper's path literal, a call the graph does not follow through an object member."""
    calls = set(re.findall(r"\b([\w$]+)\.([\w$]+)\s*\(", body))
    if not calls:
        return []
    text = ctx.text(f.file)
    names = {}
    for m in IMPORT.finditer(text):
        for nm in ([m.group(1)] if m.group(1) else []) + [x.split(" as ")[-1].strip() for x in (m.group(2) or "").split(",") if x.strip()]:
            names[nm] = m.group(3)
    out = []
    for obj, member in calls:
        if obj not in names:
            continue
        mod = _module_file(ctx, f.file, names[obj])
        if not mod:
            continue
        mt = ctx.text(mod)
        m = re.search(rf"\b{re.escape(member)}\s*:\s*(?:async\s*)?(?:\([^)]*\)|[\w$]+)\s*(?::\s*[^=]+)?=>", mt)
        if not m:
            continue
        chunk = mt[m.start():m.start() + 400]
        mh = METHOD.search(chunk)
        meth = (mh.group(1) or mh.group(2) or "").upper() if mh else ""
        for lit in API_PATH.findall(chunk)[:1]:
            e = g.route_for(lit, meth)
            if e is not None:
                out.append(e)
    return out


SCHEDULE_WORDS = re.compile(r"(?i)beat_schedule|crontab\s*\(|\bschedule\b|\bcron\b|\binterval\b|\bevery\b|repeat\s*:|timedelta\s*\(")


def _scheduled(ctx, name: str) -> bool:
    """A job a schedule names: its name within a few lines of schedule words (a beat schedule, a cron table, a repeat
    option) in a source or config file."""
    short = name.rsplit(".", 1)[-1].split(" ")[-1]
    if len(short) < 4:
        return False
    if "_sched_texts" not in ctx.__dict__:     # read once: the files that hold any schedule word
        ctx._sched_texts = []
        for rel in ctx.all_files:
            if not rel.endswith((".py", ".ts", ".js", ".go", ".java", ".kt", ".rb", ".json", ".yml", ".yaml", ".toml")) or "node_modules/" in rel:
                continue
            text = ctx.text(rel)
            if len(text) < 1_000_000 and SCHEDULE_WORDS.search(text):
                ctx._sched_texts.append(text)
    for text in ctx._sched_texts:
        if short not in text:
            continue
        for m in re.finditer(re.escape(short), text):
            near = text[max(0, m.start() - 300):m.end() + 300]
            if SCHEDULE_WORDS.search(near) and not re.search(r"\bdef\s+" + re.escape(short) + r"\b", text[max(0, m.start() - 4):m.end()]):
                return True
    return False


def _class_methods(g: Graph, targets) -> list:
    """The methods of a handler's class: a view class whose list action the framework runs (`get_queryset`, the
    serializer) reaches its reads through methods no source line calls."""
    out = []
    for t in targets:
        if t.container:
            out += [f for f in g.ix.by_file.get(t.file, ()) if f.container == t.container and f.id != t.id]
    return out


def find_poll(ctx) -> list[dict]:
    g = graph_of(ctx)
    if g is None:
        return []
    out, timed = [], set()
    files = [f for f in ctx.all_files if (lang_of(f) or f.endswith(FRONT_EXT)) and "node_modules/" not in f]
    from ..discover.base import is_test_path
    for rel in files:
        if is_test_path(rel):
            continue
        s = src_any(ctx, rel)
        if s is None:
            continue
        front = not _server(rel) or rel.endswith(FRONT_EXT)
        rx = FRONT_TIMER if s.lang == "typescript" else None
        hits = []
        if rx is not None and ("Interval" in s.text or "setInterval" in s.text or "startPolling" in s.text):
            for n, m in s.finditer(rx):
                if m.group(1):
                    val = m.group(2).strip()
                    if PASS_THROUGH.search(val) or val.startswith(("options", "opts", "props")):
                        continue        # handed through: the caller with the value is the place
                    every = val if re.match(r"^[\d_]+", val) else (f"{val} = {_const(s, val)}" if _const(s, val) else val)
                else:
                    every = ""
                hits.append((n, m, every, m.group(1) or m.group(3)))
        if not front and s.lang:
            for n, m in s.finditer(SERVER_TIMER):
                hits.append((n, m, "", m.group(0).strip()[:40]))
        for n, m, every, kind in hits:
            fn = g.at(rel, n)
            if fn is None:
                continue
            code = s.code
            pos = m.start()
            if kind in ("refetchInterval", "refreshInterval", "pollInterval", "pollingInterval"):
                o = _open_before(code, pos)
                while o > 0 and not re.search(r"[\w$>]\s*$", code[max(0, o - 40):o]):
                    o = _open_before(code, o)       # a grouping or spread `...(live ? {...} : {})`: the call is further out
                if o < 0:
                    continue
                a, b = s.line_of(o), s.line_of(_match_close(code, o))
                while fn.lex is not None and not fn.lex.module and fn.start >= a:
                    fn = fn.lex     # the interval is a callback (`refetchInterval: q => ...`): the call is its parent's
                callee = re.search(r"([\w$]+)\s*(?:<[^>]*>)?\s*$", code[max(0, o - 80):o])
                starts = g.calls_in(fn, a, b)
                rpc = _rpc_routes(g, s.nocom[max(0, o - 160):o + 1])
                if callee:
                    starts += [f for f in g.calls_in(fn, a, a) if f.name == callee.group(1)]
            else:
                rpc = []
            if kind in ("refetchInterval", "refreshInterval", "pollInterval", "pollingInterval"):
                pass
            elif s.lang == "python" or "Ticker" in kind or "Tick" in kind or "tokio" in kind or "Duration" in kind:
                a, b = n, fn.end
                starts = g.calls_in(fn, a, b)
            else:
                k = code.find("(", pos)
                a, b = n, s.line_of(_match_close(code, k)) if k >= 0 else n
                if "pipe" in m.group(0) or "@Interval" in kind:
                    b = max(b, min(fn.end, n + 12)) if "@Interval" not in kind else fn.end
                    if "@Interval" in kind:
                        nxt = [f for f in g.ix.by_file.get(rel, ()) if f.start >= n and f.start <= n + 3]
                        starts = nxt
                        a, b = (nxt[0].start, nxt[0].end) if nxt else (n, n)
                starts = g.calls_in(fn, a, b) if "@Interval" not in kind else starts
            if not starts and not rpc:
                continue
            facts = [f"timer: {kind}" + (f" every {every}" if every else "") + f" at {rel}:{n}"]
            reads = g.reach(starts, depth=DEPTH) if not front else []
            routes = [(e, fn, [fn]) for e in rpc] + (_api_of(g, ctx, starts) if (front or not reads) and starts else [])
            for e, holder, path in routes[:2]:
                rr = g.reach(e.targets, depth=DEPTH) or g.reach(_class_methods(g, e.targets), depth=DEPTH)
                if not rr:
                    continue
                facts.append(f"calls {e.name} via {fmt_hops(path, g)}; handler {e.file}:{e.line}")
                facts.append(f"the route reaches {len({(x['file'], x['line']) for x, _ in rr})} read statement(s)")
                facts += _reads_line(rr, g, 2)
                reads = reads or rr
            if not reads:
                continue
            if not routes:
                facts.append(f"callback reaches {len({(x['file'], x['line']) for x, _ in reads})} read statement(s)")
                facts += _reads_line(reads, g, 3)
            out.append(place("poll_requery", s, n, facts))
            timed.add((rel, fn.id))
    # server worker loops that sleep or tick between turns
    for s, fn, n, a, b, head in _cond_loops(ctx, g):
        body = s.span(a, b, "code")
        if not SLEEP.search(body) or RETRY.search(body) or (s.rel, fn.id) in timed:
            continue
        starts = g.calls_in(fn, a, b)
        reads = g.reach(starts, depth=DEPTH)
        if not reads:
            continue
        out.append(place("poll_requery", s, n, [f"worker loop that waits between turns ({head.strip()[:60]}), lines {a}-{b}",
                                                f"each turn reaches {len({(x['file'], x['line']) for x, _ in reads})} read statement(s)"]
                         + _reads_line(reads, g, 3)))
    # scheduled jobs (discovery's job entry points, and routes a cron calls) that reach reads: each run re-reads them
    for e in g.entries:
        if not (e.kind == "job" or (e.kind == "http" and re.search(r"(?i)/(?:cron|crons|jobs?|tasks?|schedule\w*)(?:/|$)", e.name))):
            continue
        if e.kind == "job" and not _scheduled(ctx, e.name):
            continue        # a queued task runs per event; only a task a schedule names re-runs by itself
        hits = g.reach(e.targets, depth=DEPTH)
        if not hits or not e.targets:
            continue
        t0 = e.targets[0]
        s = src_any(ctx, t0.file)
        if s is None or (s.rel, t0.id) in timed:
            continue
        timed.add((s.rel, t0.id))
        out.append(place("poll_requery", s, t0.start, [f"scheduled job {e.name} ({e.file}:{e.line})",
                                                       f"each run reaches {len({(x['file'], x['line']) for x, _ in hits})} read statement(s)"]
                         + _reads_line(hits, g, 3)))
    # a refresh event broadcast to every connected client
    for s in ctx.sources(("typescript", "python", "go")):
        for n, m in s.finditer(BROADCAST, "nocom"):
            fn = g.at(s.rel, n)
            e, path = g.entry_above(fn) if fn is not None else (None, [])
            facts = [f"broadcast of '{m.group(1)}' to every connected client at {s.rel}:{n}"]
            if e is not None:
                facts.append(f"sent from {e.name} ({e.file}:{e.line}) via {fmt_hops(list(reversed(path)), g)}")
            out.append(place("poll_requery", s, n, facts))
    return out


# ---------------------------------------------------------------------------- loops

COND_LOOP = {
    "rust": re.compile(r"^\s*(?:'\w+\s*:\s*)?(loop\s*\{|while\s+(?!let\s+Some\s*\(\s*\w+\s*\)\s*=\s*\w+\.(?:next|recv|pop)))"),
    "go": re.compile(r"^\s*for\s*(?:\{|[^{;]*?[<>!=]=?[^{;]*\{)(?![^\n]*\brange\b)"),
    "python": re.compile(r"^\s*while\b"),
    "typescript": re.compile(r"^\s*(?:while\s*\(|do\s*\{|for\s*\(\s*;\s*;)"),
    "java": re.compile(r"^\s*(?:while\s*\(|do\s*\{|for\s*\(\s*;\s*;)"),
}
EACH_LOOP = {
    "rust": re.compile(r"^\s*for\s+[\w(),\s&]+\s+in\s+|\.(?:iter|into_iter|chunks)\(\)?[^\n]*\.(?:map|for_each|then)\s*\(\s*(?:async\s+)?(?:move\s+)?\||\bjoin_all\s*\(|\bstream::iter\s*\("),
    "go": re.compile(r"^\s*for\s+[^\n]*\brange\b"),
    "python": re.compile(r"^\s*(?:async\s+)?for\s+\w[\w, ()]*\s+in\s+|\basyncio\.gather\s*\(\s*\*"),
    "typescript": re.compile(r"^\s*for\s*\(\s*(?:const|let|var)\s+[^;]*?\s+(?:of|in)\s+|\.(?:forEach|map|flatMap)\s*\(\s*(?:async\s*)?(?:\(?[\w{}\[\], ]*\)?\s*=>|function)|\bPromise\.(?:all|allSettled)\s*\(\s*[\w.]+\.map\s*\("),
    "java": re.compile(r"^\s*for\s*\([^;]*:\s*|\.(?:forEach|map)\s*\(\s*\w+\s*->"),
}


STMT_EACH = re.compile(r"^\s*(?:async\s+)?for\b")


def _loops(ctx, g: Graph, table: dict):
    for s in ctx.sources(tuple(table)):
        rx = table.get(s.lang)
        if rx is None:
            continue
        for n, ln in enumerate(s.code.splitlines(), 1):
            m = rx.search(ln)
            if not m:
                continue
            fn = g.at(s.rel, n)
            if fn is None or fn.test:
                continue
            pos = s._starts[n - 1] + m.end() - 1 if s.lang != "python" else None
            a, b = _block(s, n, pos)
            if b <= a and s.lang != "python":
                # a one-line callback: the call's parentheses
                o = s.code.find("(", s._starts[n - 1] + m.start())
                if o >= 0:
                    b = s.line_of(_match_close(s.code, o))
            yield s, fn, n, a, b, s.line(n)


def _cond_loops(ctx, g):
    yield from _loops(ctx, g, COND_LOOP)


def _direct(g: Graph, fn, a: int, b: int) -> set:
    return {(x["file"], x["line"]) for x in g.reads.get(fn.id, ()) if a <= int(x["line"]) <= b}


def find_refill(ctx) -> list[dict]:
    g = graph_of(ctx)
    if g is None:
        return []
    out = []
    for s, fn, n, a, b, head in _cond_loops(ctx, g):
        body = s.span(a, b, "code")
        if SLEEP.search(body) or RETRY.search(body) or b - a < 2:
            continue
        starts = [f for f in g.calls_in(fn, a, b) if f.id != fn.id]
        hits = [(x, p) for x, p in g.reach(starts, depth=DEPTH) if (x["file"], x["line"]) not in _direct(g, fn, a, b)]
        if not hits:
            continue
        stop = re.search(r"(?:break|return)[^\n]*|\b(?:len|count|size|length)\b[^\n]*", body)
        facts = [f"loop at {s.rel}:{a}-{b} ({head.strip()[:60]}); each turn calls {', '.join(sorted({f.name for f in starts})[:4])}",
                 f"one turn reaches {len({(x['file'], x['line']) for x, _ in hits})} read statement(s)"] + _reads_line(hits, g, 3)
        if stop:
            facts.append(f"exit: {stop.group(0).strip()[:100]}")
        out.append(place("refill_loop", s, n, facts))
    out += _reruns(ctx, g)
    return out


def _call_args(line: str, name: str) -> str | None:
    """The call's whole text, receiver path included (`llm::prepare(a, b)`), or None; None in a match or case arm."""
    m = re.search(rf"([\w:.$]*\b{re.escape(name)})\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)", line)
    if not m or re.search(r"=>|\bcase\b|^\s*(?:\}\s*)?else\b", line[:m.start()]):
        return None
    return m.group(1) + "(" + " ".join(m.group(2).split()) + ")"


BRANCH = re.compile(r"^\s*(?:\}\s*)?(?:else\b|elif\b|except\b|case\b|default\s*:)|=>\s*\{?\s*$|^\s*[\w:]+(?:\([^)]*\))?\s*=>")


def _reruns(ctx, g: Graph) -> list[dict]:
    """The same read set run again in one function: a call repeated with the same arguments (after a reset, an
    expansion, a second pass), whose callee reaches two reads or more."""
    out = []
    for s in ctx.sources():
        for fn in g.ix.by_file.get(s.rel, ()):
            if fn.module or fn.test or not fn.calls:
                continue
            by: dict[str, list[int]] = {}
            for c in fn.calls:
                if c[0] == "c":
                    by.setdefault(c[1], []).append(int(c[3]))
            for name, lines in by.items():
                lines = sorted(set(lines))
                if len(lines) < 2:
                    continue
                args = [_call_args(s.line(k), name) for k in lines]
                same = [k for k, a in zip(lines, args) if a is not None and args.count(a) >= 2]
                if len(same) < 2 or any(BRANCH.search(s.line(k)) for k in range(same[0] + 1, same[1] + 1)):
                    continue        # two branches of one choice run one call, not two
                callee = [f for f in g.calls_in(fn, same[0], same[0]) if f.name == name]
                hits = g.reach(callee, depth=DEPTH) if callee else []
                if len({(x["file"], x["line"]) for x, _ in hits}) < 2:
                    continue
                out.append(place("refill_loop", s, same[1], [
                    f"{_call_args(s.line(same[0]), name)} called again with the same arguments at lines "
                    + ", ".join(str(k) for k in same) + f" of {fn.name}",
                    f"one call reaches {len({(x['file'], x['line']) for x, _ in hits})} read statement(s)"] + _reads_line(hits, g, 3)))
    return out


OUT_IO = re.compile(r"\.send\(\)\s*\.await|\breqwest::|\bhttp\.(?:Get|Post|NewRequest\w*)\s*\(|\b\w*[Cc]lient\.Do\s*\(|\bfetch\s*\(|"
                    r"\baxios\.\w+\s*\(|\brequests\.(?:get|post|put)\s*\(|\bhttpx\.|\baiohttp\.|\bRestTemplate\b|\bWebClient\b|\bgrpc\.")


def _io_fns(g: Graph, ctx, starts, depth: int = 4) -> list[tuple[object, list, str]]:
    out = []
    for f, path in g.reached_fns(starts, depth=depth, max_nodes=200):
        s = ctx.src(f.file) if lang_of(f.file) else None
        if s is None or not _server(f.file):
            continue
        m = OUT_IO.search(s.span(f.start, f.end, "code"))
        if m:
            out.append((f, path, m.group(0)))
    return out


def find_fanout(ctx) -> list[dict]:
    g = graph_of(ctx)
    if g is None:
        return []
    looped = set()
    for st in ctx.statements():
        for lc in st.get("loop_context") or []:
            looped.add((lc.get("file"), int(lc.get("line") or 0)))
    out = []
    for s, fn, n, a, b, head in _loops(ctx, g, EACH_LOOP):
        if not _server(s.rel):
            continue
        # a statement loop (`for x in xs()`): the header's call runs once; a callback (`xs.map(|x| f(x))`) is all body
        body_from = a + 1 if b > a and STMT_EACH.search(head) else a
        starts = [f for f in g.calls_in(fn, body_from, b) if f.id != fn.id]
        if not starts:
            continue
        direct = _direct(g, fn, a, b)
        hits = [(x, p) for x, p in g.reach(starts, depth=DEPTH) if (x["file"], x["line"]) not in direct]
        if hits and any((s.rel, k) in looped for k in range(n - 1, n + 2)):
            hits = []       # the loops stage already holds these reads under this loop (the queries-in-loops kind)
        io = [] if hits else _io_fns(g, ctx, starts)
        if not hits and not io:
            continue
        facts = [f"loop over items at {s.rel}:{a}-{b} ({head.strip()[:60]}); each item calls {', '.join(sorted({f.name for f in starts})[:4])}"]
        if hits:
            facts.append(f"one item reaches {len({(x['file'], x['line']) for x, _ in hits})} read statement(s)")
            facts += _reads_line(hits, g, 3)
        for f, path, what in io[:2]:
            facts.append(f"one item reaches an outside call `{what}` in {f.name} ({f.file}:{f.start}) via {fmt_hops(path, g)}")
        out.append(place("fanout_reads", s, n, facts))
    return out


# ---------------------------------------------------------------------------- per_request_rebuild

PAGE_WORD = r"\w*(?:page|offset|start|skip|from|per_?page|page_?size|limit|first)\w*"
PAGE_CUT = {
    "rust": re.compile(rf"\.skip\(\s*{PAGE_WORD}[^)]*\)\s*\.take\(|\.skip\([^)]*\)\s*\.take\(\s*{PAGE_WORD}", re.I),
    "typescript": re.compile(rf"\.slice\(\s*(?:{PAGE_WORD}|\(\s*{PAGE_WORD})[^)]*,", re.I),
    "python": re.compile(rf"\[\s*{PAGE_WORD}\s*:\s*[^\]\n]*\]|\[\s*\(\s*{PAGE_WORD}[^\]\n]*:\s*[^\]\n]*\]", re.I),
    "go": re.compile(rf"\[\s*{PAGE_WORD}\s*:\s*\w*(?:end|to|hi|stop|limit)\w*\s*\]", re.I),
    "java": re.compile(rf"\.subList\(\s*{PAGE_WORD}|\.skip\(\s*{PAGE_WORD}", re.I),
}


# a grouping, a sum-like aggregate, or a correlated aggregate subquery (a bare paginator COUNT(*) is not one)
AGG_SQL = re.compile(r"\bGROUP\s+BY\b|\b(?:SUM|AVG|MAX|MIN)\s*\(|\(\s*SELECT\s+(?:SUM|COUNT|AVG|MAX|MIN)\s*\(", re.I)
PAGED_HANDLER = re.compile(r"(?i)\b(?:paginat\w*|page(?:_?size)?|offset|per_page|cursor)\b")


def _aggregate_pages(ctx, g: Graph) -> list[dict]:
    """A read that groups or aggregates (or holds a correlated subquery) on a paginated route: every page, search term and
    the paginator's count re-run the whole aggregate, only the page is cut."""
    out, seen = [], set()
    for st in ctx.statements():
        sql = st.get("sql") or ""
        if (st.get("statement") or "") != "select" or not AGG_SQL.search(sql):
            continue
        if not any(o.get("kind") == "http" for o in st.get("origins") or []):
            continue
        fn = g.at(st["file"], int(st["line"]))
        s = ctx.src(st["file"])
        if fn is None or s is None or (st["file"], fn.id) in seen:
            continue
        e, path = g.entry_above(fn, depth=3)
        if e is None:
            continue
        handler = path[0] if path else fn
        hs = src_any(ctx, handler.file)
        if hs is None or not PAGED_HANDLER.search(hs.span(handler.start, handler.end, "code") + " " + e.name):
            continue
        seen.add((st["file"], fn.id))
        what = "GROUP BY" if re.search(r"GROUP\s+BY", sql, re.I) else ("subquery" if re.search(r"\(\s*SELECT", sql, re.I) else "aggregate")
        out.append(place("per_request_rebuild", s, int(st["line"]), [
            f"{what} read on a paginated route: {' '.join(sql.split())[:160]}",
            f"request {e.name} ({e.file}:{e.line}) -> {fmt_hops(list(reversed(path)), g)}"]))
    return out


def find_rebuild(ctx) -> list[dict]:
    g = graph_of(ctx)
    if g is None:
        return []
    out = _aggregate_pages(ctx, g)
    for s in ctx.sources(tuple(PAGE_CUT)):
        rx = PAGE_CUT.get(s.lang)
        if rx is None:
            continue
        for n, m in s.finditer(rx, "code"):
            fn = g.at(s.rel, n)
            if fn is None or fn.test:
                continue
            before = [f for f in g.calls_in(fn, fn.start, n) if f.id != fn.id]
            hits = g.reach([fn] + before, depth=DEPTH)
            if not hits:
                continue
            e, path = g.entry_above(fn)
            if e is None:
                continue
            facts = [f"page cut in code: {s.line(n).strip()[:120]}",
                     f"request {e.name} ({e.file}:{e.line}) -> {fmt_hops(list(reversed(path)), g)}",
                     f"the list is built from {len({(x['file'], x['line']) for x, _ in hits})} read statement(s) before the cut"] + _reads_line(hits, g, 3)
            out.append(place("per_request_rebuild", s, n, facts))
    return out


# ---------------------------------------------------------------------------- search_fullscan

TERM = r"&?\s*(?:\w+\.)?(\w*(?:term|query|search|needle|keyword)\w*|q)\b"
# a row scored or matched against the term by a helper: score(&entry.name, term), fuzzy_match(x, query)
SCORE = rf"\b\w*(?:score|fuzzy|similarity|matches_?term|match_?score)\w*\(\s*[^,\n()]*,\s*{TERM}\s*\)"
CODE_MATCH = {
    "rust": re.compile(rf"\.(?:contains|starts_with|find)\(\s*{TERM}|{SCORE}", re.I),
    "typescript": re.compile(rf"\.(?:includes|startsWith|indexOf|search|match)\(\s*{TERM}|{SCORE}", re.I),
    "python": re.compile(rf"\b{TERM[5:]}\s+in\s+[\w.\[\]'\"]+(?:\.lower\(\)|\.casefold\(\))|{SCORE}", re.I),
    "go": re.compile(rf"\bstrings\.(?:Contains|HasPrefix|EqualFold)\([^,\n]+,\s*{TERM}|{SCORE}", re.I),
    "java": re.compile(rf"\.(?:contains|startsWith)\(\s*{TERM}", re.I),
}
SQL_MATCH = re.compile(r"\b(?:I?LIKE|positionCaseInsensitive\w*|position\w*|hasToken\w*|multiSearch\w*|ilike|match)\s*\(?[^,\n]*?"
                       r"(?:\?|\$\d+|%s|:\w+|@\w+|\{)", re.I)


def find_search(ctx) -> list[dict]:
    g = graph_of(ctx)
    if g is None:
        return []
    out, seen = [], set()
    for s in ctx.sources(tuple(CODE_MATCH)):
        rx = CODE_MATCH[s.lang]
        for n, m in s.finditer(rx, "code"):
            fn = g.at(s.rel, n)
            if fn is None or fn.test or (s.rel, fn.id) in seen:
                continue
            e, path = g.entry_above(fn, depth=4)
            if e is None:
                continue
            hits = g.reach(e.targets, depth=DEPTH)
            if not hits:
                continue
            seen.add((s.rel, fn.id))
            out.append(place("search_fullscan", s, n, [
                f"rows filtered in code by `{next((x for x in m.groups() if x), 'the term')}`: {s.line(n).strip()[:120]}",
                f"request {e.name} ({e.file}:{e.line}) -> {fmt_hops(list(reversed(path)), g)}",
                f"that request reaches {len({(x['file'], x['line']) for x, _ in hits})} read statement(s)"] + _reads_line(hits, g, 3)))
    for st in ctx.statements():
        sql = st.get("sql") or ""
        wild = "leading_wildcard_like" in (st.get("flags") or []) or re.search(r"'%'\s*\|\||%\s*\{|\bI?LIKE\s+'%", sql, re.I)
        if (st.get("statement") or "") != "select" or not SQL_MATCH.search(sql) or (
                re.search(r"\bLIMIT\b|\bTOP\s*\(|\bFETCH\s+FIRST\b", sql, re.I) and not wild):
            continue
        if not any(o.get("kind") == "http" for o in st.get("origins") or []):
            continue
        s = ctx.src(st["file"])
        if s is None:
            continue
        o = next(o for o in st["origins"] if o.get("kind") == "http")
        out.append(place("search_fullscan", s, int(st["line"]), [
            f"statement matches a term with no LIMIT: {' '.join(sql.split())[:180]}",
            f"request {o.get('name')} ({o.get('file')}:{o.get('line')}), {o.get('hops')} hop(s) above"]))
    return out


# ---------------------------------------------------------------------------- serializer fields that query per row

def _detail_only(sources):
    """Skip getters only when all known uses are single-object DRF views."""
    from .misc import _classes

    detail, other = set(), set()
    for _, cls in _classes(sources, "serializer_class"):
        for node in cls.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Name):
                continue
            if not any(isinstance(t, ast.Name) and t.id == "serializer_class" for t in node.targets):
                continue
            base = cls.bases[0] if len(cls.bases) == 1 else None
            name = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
            single = name in {"RetrieveAPIView", "RetrieveUpdateAPIView", "RetrieveDestroyAPIView", "RetrieveUpdateDestroyAPIView"}
            (detail if single else other).add(node.value.id)
    for s in sources:
        if "many" in s.text:
            other.update(re.findall(r"\b(\w+Serializer)\s*\([^)]{0,500}\bmany\s*=\s*True\b", s.code))
    return detail - other


def find_serializer(ctx) -> list[dict]:
    """A getter that queries a related manager or filters a model by its row argument.
    Static evidence only: view-level prefetching or a bounded result can make this cheap."""
    from .misc import _classes

    sources = list(ctx.sources(("python",)))
    single = _detail_only(sources)
    out = []
    for s, cls in _classes(sources, "rest_framework"):
        if cls.name in single or not ("Serializer" in cls.name or any(
                "Serializer" in getattr(base, "attr", getattr(base, "id", "")) for base in cls.bases)):
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or not method.name.startswith("get_") or len(method.args.args) != 2:
                continue
            obj = re.escape(method.args.args[1].arg)
            body = s.span(method.lineno, method.end_lineno, "code")
            q = re.search(rf"\b{obj}\.\w+\.(?:all|filter|count|exists|first|last|aggregate|get(?=\s*\(\s*\w+\s*=)|values\w*|order_by|exclude|annotate)\s*\(", body) \
                or re.search(rf"\b{obj}\.\w+\.\w+\.\w+", body) \
                or re.search(rf"\b\w+\.objects\.(?:get|filter|exclude)\s*\([^)]{{0,500}}\b\w+\s*=\s*{obj}\b", body)
            if q:
                k = method.lineno + body[:q.start()].count("\n")
                out.append(place("per_row_display", s, k, [f"serializer field {method.name} reads a relation per object: {s.line(k).strip()[:120]}"]))
    return out
