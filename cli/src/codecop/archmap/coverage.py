"""Coverage of the map: how much of each repository the map read, as "read N of M", and what it did not read and why.

Every line counts M on its own wherever it can: source files by extension, and plain-text searches for the lines that
register a route, a main function, a schedule, a worker, a consumer, an HTTP call, a workflow start, a queue send or
an SQL string (`independent`: true). Those searches are a second reader, deliberately simple: a line the search finds
and the map has no entry point, call or statement at is listed with its place, so a reader that is missing shows up
as a count. Lines the map alone can count (reach, writes tied to an entry point, calls whose other end was found,
values with a record) say so (`independent`: false).

Two steps: `scan` runs per repository while the build still has its inventory and files (build_map); `finish` adds the
lines that need the whole joined map and the sum over repositories, at `product.coverage`:

    {"version": 1, "repos": [{"repo", "files": {...}, "entries": {kind: n}, "lines": [LINE, ...]}],
     "whole": {"files": {...}, "entries": {...}, "lines": [...]}, "basis": {...}}
    LINE = {"key", "label", "read", "of", "independent", "basis", "why": {reason: n},
            "items": [{"at", "what", "why"}], "items_total", "by": {group: [read, of]}}
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict

from ..discover import LANG_BY_EXT, SKIP_DIRS
from ..discover.base import is_test_path
from .model import Map

VERSION = 1

# extension -> (language or file kind, reader). Readers: "parsed" (statements, routes, calls, call graph), "database
# calls only", or a narrower reader named by what it reads; None: no reader at all.
_FULL = "parsed"
KINDS: dict[str, tuple[str, str | None]] = {
    ".py": ("Python", _FULL), ".go": ("Go", _FULL), ".java": ("Java", _FULL), ".rs": ("Rust", _FULL),
    **dict.fromkeys((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"), ("TypeScript/JavaScript", _FULL)),
    ".rb": ("Ruby", "database calls only"), ".ex": ("Elixir", "database calls only"), ".exs": ("Elixir", "database calls only"),
    ".kt": ("Kotlin", "database calls only"),
    ".sql": ("SQL", "statements"), ".prisma": ("Prisma schema", "schema"),
    ".html": ("HTML", "pages and page values"), ".htm": ("HTML", "pages and page values"),
    **dict.fromkeys((".j2", ".jinja", ".jinja2", ".njk", ".twig"), ("templates", "page values")),
    ".sh": ("shell", "process starts (scripts a container runs)"), ".bash": ("shell", "process starts (scripts a container runs)"),
    **dict.fromkeys((".hbs", ".handlebars", ".ejs", ".pug", ".erb", ".mustache", ".liquid", ".haml"), ("templates", None)),
    ".vue": ("Vue", None), ".svelte": ("Svelte", None), ".astro": ("Astro", None),
    ".scala": ("Scala", None), ".cs": ("C#", None), ".php": ("PHP", None), ".swift": ("Swift", None),
    ".c": ("C", None), ".h": ("C", None), **dict.fromkeys((".cc", ".cpp", ".cxx", ".hpp", ".hh"), ("C++", None)),
    ".dart": ("Dart", None), ".lua": ("Lua", None), ".clj": ("Clojure", None), ".erl": ("Erlang", None),
    ".hs": ("Haskell", None), ".groovy": ("Groovy", None), ".fs": ("F#", None), ".m": ("Objective-C", None),
    ".graphql": ("GraphQL", None), ".gql": ("GraphQL", None), ".proto": ("Protocol Buffers", None),
}
DOCKERFILE = ("Dockerfile", "process starts")


def kind_of(rel: str) -> tuple[str, str | None] | None:
    base = os.path.basename(rel).lower()
    if base == "dockerfile" or base.startswith("dockerfile.") or base.endswith(".dockerfile"):
        return DOCKERFILE
    return KINDS.get(os.path.splitext(rel)[1].lower())


# -- the second reader: plain-text searches ----------------------------------------------------------------------------
# (group, family, extensions, pattern, style, context). style "call": the entry point is on the line; "decorator": on
# the next definition below it. context: a word the file must contain (keeps generic names such as subscribe() honest).
JS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
PY, GO, JAVA, RS, RB, PHP, CS = (".py",), (".go",), (".java", ".kt"), (".rs",), (".rb",), (".php",), (".cs",)
_R = re.compile
GQL_OP = _R(r"^\s*(?:query|mutation|subscription)(?:\s+[A-Za-z_]\w*\s*[({@]|\s*\{)")
FINDERS = [
    # routes
    ("routes", "Express-style router", JS, _R(r"""\b(?:app|router|\w+Router|server|fastify|routes?)\.(?:get|post|put|patch|delete|all|head|options)\(\s*['"`]/"""), "call", ""),
    ("routes", "NestJS decorator", JS, _R(r"^\s*@(?:Get|Post|Put|Patch|Delete|All|Head|Options)\("), "decorator", ""),
    ("routes", "Next.js route handler", JS, _R(r"^export\s+(?:async\s+)?function\s+(?:GET|POST|PUT|PATCH|DELETE)\b|^export\s+const\s+(?:GET|POST|PUT|PATCH|DELETE)\s*="), "call", ""),
    ("routes", "tRPC procedure", JS, _R(r"^\s*\w+\s*:\s*\w*[pP]rocedure\b"), "call", ""),
    ("routes", "Python route decorator", PY, _R(r"^\s*@\w+(?:\.\w+)*\.(?:route|get|post|put|patch|delete|api_route|websocket)\("), "decorator", ""),
    ("routes", "Django urls", PY, _R(r"""^\s*(?:re_path|path|url)\(\s*r?['"]"""), "call", "urlpatterns"),
    ("routes", "add_url_rule / add_route", PY, _R(r"\.(?:add_url_rule|add_route|add_api_route|add_resource)\("), "call", ""),
    ("routes", "Spring mapping", JAVA, _R(r"^\s*@(?:Get|Post|Put|Patch|Delete|Request)Mapping\b"), "decorator", ""),
    ("routes", "JAX-RS method", JAVA, _R(r"^\s*@(?:GET|POST|PUT|PATCH|DELETE)\b"), "decorator", ""),
    ("routes", "Go router", GO, _R(r"""\.(?:HandleFunc|Handle|GET|POST|PUT|PATCH|DELETE|Get|Post|Put|Patch|Delete|Any|Match)\(\s*"/[^"]*"\s*,|\.Methods\([^)]*\)\.Path(?:Prefix)?\(\s*"/|\.Path\(\s*"/[^"]*"\s*\)\.Methods\("""), "call", ""),
    ("routes", "axum / actix route", RS, _R(r"""\.route\(\s*"/|web::resource\(\s*"/"""), "call", ""),
    ("routes", "actix attribute", RS, _R(r"""^\s*#\[(?:get|post|put|patch|delete|route)\(\s*"/"""), "decorator", ""),
    ("routes", "Rails routes", RB, _R(r"""^\s*(?:get|post|put|patch|delete|resources?|match)\s+['":]"""), "call", "routes.draw"),
    ("routes", "Laravel route", PHP, _R(r"Route::(?:get|post|put|patch|delete|any|match|resource)\("), "call", ""),
    ("routes", "ASP.NET route", CS, _R(r"\[Http(?:Get|Post|Put|Patch|Delete)\b|\.Map(?:Get|Post|Put|Patch|Delete)\("), "call", ""),
    # process mains
    ("mains", "Go main", GO, _R(r"^func main\(\)"), "file", ""),
    ("mains", "Python __main__", PY, _R(r"""^if\s+__name__\s*==\s*['"]__main__['"]"""), "file", ""),
    ("mains", "Rust main", RS, _R(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+main\s*\("), "file", ""),
    ("mains", "Java main", JAVA, _R(r"\bpublic\s+static\s+void\s+main\s*\("), "file", ""),
    # schedules
    ("jobs", "NestJS schedule", JS, _R(r"^\s*@(?:Cron|Interval|Timeout)\("), "decorator", ""),
    ("jobs", "node cron", JS, _R(r"\bcron\.schedule\(|\bnew\s+CronJob\(|\bschedule\.scheduleJob\("), "call", ""),
    ("jobs", "Spring @Scheduled", JAVA, _R(r"^\s*@Scheduled\b"), "decorator", ""),
    ("jobs", "Go cron", GO, _R(r"\.(?:AddFunc|AddJob)\(|\bgocron\b.*\.Do\("), "call", ""),
    ("jobs", "Python scheduler", PY, _R(r"\bschedule\.every\(|\.add_job\(|@\w*periodic_task\b|\bcrontab\("), "call", ""),
    ("jobs", "Rust cron job", RS, _R(r"""\bJob::new(?:_async)?\(\s*"|\bJob::new_repeated"""), "call", ""),
    # workers: workflow and activity registrations
    ("workers", "Temporal registration (Go)", GO, _R(r"\.Register(?:Workflow|Activity)(?:WithOptions)?\("), "call", ""),
    ("workers", "Temporal definition (Python)", PY, _R(r"^\s*@(?:workflow|activity)\.defn\b"), "decorator", ""),
    ("workers", "Celery task", PY, _R(r"^\s*@(?:\w+\.)?(?:task|shared_task)\b"), "decorator", ""),
    # consumers
    ("consumers", "listener annotation", JAVA, _R(r"^\s*@(?:KafkaListener|RabbitListener|JmsListener|SqsListener|StreamListener)\b"), "decorator", ""),
    ("consumers", "NestJS event or queue handler", JS, _R(r"^\s*@(?:EventPattern|MessagePattern|OnEvent|Process)\("), "decorator", ""),
    ("consumers", "subscribe to a subject (JS)", JS, _R(r"""\.subscribe\(\s*['"`]"""), "call", ""),
    ("consumers", "NATS subscribe (Go)", GO, _R(r"\.(?:Subscribe|QueueSubscribe|PullSubscribe|ChanSubscribe|QueueSubscribeSync|SubscribeSync)\("), "call", "nats"),
    ("consumers", "subscribe (Python)", PY, _R(r"\.(?:subscribe|pull_subscribe)\(|\bbasic_consume\("), "call", "nats|kafka|pika|amqp"),
    ("consumers", "subscribe (Rust)", RS, _R(r"\.(?:subscribe|queue_subscribe)\(|\.create_consumer\("), "call", "nats|kafka|lapin"),
    ("consumers", "AMQP consume", JS + GO, _R(r"\b\w*(?:channel|ch)\.(?:consume|Consume)\("), "call", "amqp"),
    # calls out
    ("http", "fetch / axios (JS)", JS, _R(r"(?<![.\w$])(?<!function )(?<!async )fetch\(|\baxios(?:\.(?:get|post|put|patch|delete|request))?\(|\$\.(?:ajax|get|post|getJSON)\("), "line", ""),
    ("http", "Angular HttpClient", JS, _R(r"\bthis\.http\.(?:get|post|put|patch|delete|request)\b"), "line", ""),
    ("http", "node request", JS, _R(r"""\brequest(?:\.(?:get|post|put|patch|del|delete))?\(\s*(?:\{|['"`]|\w*[Uu]rl\b|endpoints\.)"""), "line", ""),
    ("http", "requests / httpx (Python)", PY, _R(r"\b(?:requests|httpx)\.(?:get|post|put|patch|delete|request)\(|\b(?:session|client|http)\.(?:get|post|put|patch|delete)\(\s*(?:f?['\"](?:https?:|/)|\w*url\b)"), "line", ""),
    ("http", "net/http (Go)", GO, _R(r"\bhttp\.(?:Get|Post|PostForm|Head|NewRequest|NewRequestWithContext)\("), "line", ""),
    ("http", "RestTemplate / HttpClient (Java)", JAVA, _R(r"\.(?:getForObject|getForEntity|postForObject|postForEntity|exchange|patchForObject)\(|\bHttpRequest\.newBuilder\("), "line", ""),
    ("http", "reqwest (Rust)", RS, _R(r"""\.(?:get|post|put|patch|delete)\(\s*(?:&?format!\(|&?\w*url\b|&?self\.\w*url|"https?://)"""), "line", "reqwest"),
    # a GraphQL operation a client sends (a front end's documents: gql`..` / graphql(`..`) tags, .graphql files);
    # fragments are parts of an operation, not calls
    ("graphql", "GraphQL operation (tagged template)", JS, GQL_OP, "line", r"\bgql\b|graphql"),
    ("graphql", "GraphQL operation (.graphql file)", (".graphql", ".gql"), GQL_OP, "line", ""),
    ("starts", "Temporal start (Go)", GO, _R(r"\.(?:ExecuteWorkflow|ExecuteChildWorkflow|SignalWithStartWorkflow)\("), "line", ""),
    ("starts", "Temporal start (Python / Rust / TS)", PY + RS + JS, _R(r"\b(?:start_workflow|execute_workflow|execute_child_workflow|start_child_workflow)\(|\.workflow\.(?:start|execute)\("), "line", ""),
    ("sends", "publish (NATS / AMQP / Kafka)", JS + GO + PY + RS + JAVA,
     _R(r"""\.(?:Publish|PublishMsg|PublishAsync|publish|basic_publish|sendToQueue|convertAndSend|produce)\(|\bproducer\.send\(|\b\w*[Qq]ueue\w*\.add\(\s*['"`]"""), "line", "nats|amqp|kafka|pika|rabbit|bull|jetstream|pubsub"),
]
GROUP_LABEL = {"routes": "route registrations with an entry point", "mains": "main functions with an entry point",
               "jobs": "schedules with an entry point", "workers": "workflow, activity and task registrations with an entry point",
               "consumers": "consumer registrations with an entry point", "http": "HTTP client calls in the map",
               "graphql": "GraphQL operations linked to the backend code serving them",
               "starts": "workflow starts in the map", "sends": "queue sends in the map", "sql": "SQL strings in code read as a statement"}
SQLISH = re.compile(r"""["'`]\s*((?:SELECT\s[^"'`]{0,200}?\sFROM|INSERT\s+INTO|UPDATE\s+\w[\w."]*\s+SET|DELETE\s+FROM|WITH\s+\w+\s+AS)\b[^"'`]{0,60})""", re.I)
DEFINES = re.compile(r"^\s*(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?(?:fn|def|func|function)\s")
COMMENT = re.compile(r"^\s*(?://|/\*|\*|--|#(?!\[)|<!--)")
DECORATOR_REACH = 40        # lines from a decorator to the definition it marks
NEAR = 3                    # lines between a searched line and the map's line for the same call
CLASS_LINE = re.compile(r"^\s*(?:public\s+|abstract\s+|final\s+)*(?:class|interface|@interface|object)\b")
WORD = re.compile(r"[A-Za-z_]\w{3,}")
STR_LIT = re.compile(r"""["'`]([^"'`\s]+)["'`]""")
RESOURCE_SYM = re.compile(r"^\s*(?:resources?|get|post|put|patch|delete|match)\s+:(\w+)")
PATH_LIT = re.compile(r"""["'`](/[^"'`\s]*)["'`]""")


def _ts_reader_skips(rel: str, head: str) -> bool:
    from ..discover.typescript import GENERATED_HEAD, SKIP_PATH
    return bool(SKIP_PATH.search(rel)) or bool(GENERATED_HEAD.search(head.encode("utf-8", "replace")))


def _is_test(rel: str) -> bool:
    if is_test_path(rel):
        return True
    if rel.endswith(JS):
        from ..discover.typescript import TS_TEST_PATH
        return bool(TS_TEST_PATH.search(rel))
    return False


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\"'`;]", "", text or "")).strip().lower()


def _places(at_text: str) -> tuple[str, int, int] | None:
    mm = re.match(r"^(?:(?P<repo>[^:]+):(?=[^:]+:\d))?(?P<file>.+?):(?P<a>\d+)(?:-(?P<b>\d+))?$", at_text or "")
    if not mm:
        return None
    a = int(mm["a"])
    return mm["file"], a, int(mm["b"] or a)


class _Index:
    """Lines of one repository's map: entry points, calls, queue sends, workflow starts, by file."""

    def __init__(self, m: Map, repo: str = ""):
        self.entries: dict[str, list[tuple[int, dict]]] = defaultdict(list)
        self.names: dict[str, set[str]] = defaultdict(set)      # word -> entry kinds
        self.routes: dict[str, list[str]] = defaultdict(list)   # file -> route paths of its endpoints
        self.all_routes: set[str] = set()                         # every endpoint's path, wherever the map placed it
        self.calls: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.starts: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.sends: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.call_text: list[str] | None = None
        mine = (lambda tid: tid.split(":", 1)[-1].split("/", 1)[0] == repo) if repo else (lambda tid: True)

        def strip(p):
            return p[0].split(":", 1)[-1] if repo and p and p[0].startswith(repo + ":") else p[0] if p else ""
        for e in m.of_type("entry"):
            if not mine(e["id"]):
                continue
            trig = e.get("trigger") or {}
            ats = [e.get("at"), trig.get("at"), trig.get("schedule_at")] + [s.get("at") for s in trig.get("starts") or []]
            for a in ats:
                p = _places(a or "")
                if p:
                    f = p[0].split(":", 1)[-1] if repo and (a or "").startswith(repo + ":") else p[0]
                    self.entries[f].append((p[1], e))
            for n in [e.get("name") or ""] + list(e.get("names") or []):
                for w in WORD.findall(n):
                    self.names[w].add(e["kind"])
            p = _places(e.get("at") or "")
            if e["kind"] == "endpoint" and p:
                f = p[0].split(":", 1)[-1] if repo and e["at"].startswith(repo + ":") else p[0]
                self.routes[f].append(e["name"].split(" ", 1)[-1])
                self.all_routes.add(e["name"].split(" ", 1)[-1].lower().rstrip("/"))
        queues = {t["id"] for t in m.of_type("store") if t.get("kind") == "queue"}
        for l in m.links:
            if not mine(l["from"]):
                continue
            p = _places(l.get("at") or "")
            if not p:
                continue
            f = p[0].split(":", 1)[-1] if repo and l["at"].startswith(repo + ":") else p[0]
            kind = (l.get("call") or {}).get("kind") or ""
            if l["type"] == "calls" and kind in ("workflow", "child_workflow", "activity", "task", "signal"):
                self.starts[f].append(p[1:])
            elif l["type"] == "calls":
                self.calls[f].append(p[1:])
            elif l["type"] == "writes" and l["to"] in queues:
                self.sends[f].append(p[1:])
            if l["type"] == "calls" and (l.get("call") or {}).get("kind") == "publish":
                self.sends[f].append(p[1:])

    def entry_near(self, f: str, lo: int, hi: int) -> bool:
        return any(lo <= n <= hi for n, _ in self.entries.get(f, ()))

    def line_near(self, table: dict, f: str, n: int) -> bool:
        return any(a - NEAR <= n <= b + NEAR for a, b in table.get(f, ()))


def _matched(hit: dict, ix: _Index, next_hit: int) -> bool:
    f, n, style, group = hit["file"], hit["line"], hit["style"], hit["group"]
    if group in ("http", "calls", "graphql"):
        return ix.line_near(ix.calls, f, n)
    if group == "starts":
        return ix.line_near(ix.starts, f, n) or ix.line_near(ix.calls, f, n)
    if group == "sends":
        return ix.line_near(ix.sends, f, n) or ix.line_near(ix.calls, f, n)
    if style == "file":
        return bool(ix.entries.get(f))
    hi = n + 1 if style == "call" else min(n + DECORATOR_REACH, next_hit - 1 if next_hit > n else n + DECORATOR_REACH)
    if ix.entry_near(f, n - 1, max(hi, n)):
        return True
    if group == "routes":       # the route's path literal names an endpoint the map placed elsewhere in the file
        lit = PATH_LIT.search(hit["text"]) or (STR_LIT.search(hit["text"]) if style == "decorator" else None)
        if lit and len(lit.group(1).strip("/")) > 0:
            want = "/" + lit.group(1).strip("/").lower()
            if any(r.lower().rstrip("/").endswith(want) for r in ix.routes.get(f, ())):
                return True
        else:
            want = ""
        # a route table (Rails routes.rb, Django urls.py, a Laravel routes file): the map places its endpoints at their
        # handlers, in other files; the path, or a resource's or action's name as a segment of one, is matched there
        if style == "call" and not ix.routes.get(f):
            if want and any(r.endswith(want) for r in ix.all_routes):
                return True
            sym = RESOURCE_SYM.search(hit["text"])
            if sym:
                seg = sym.group(1).lower()
                return any(seg in r.split("/") for r in ix.all_routes)
        return False
    names = {w for w in WORD.findall(hit["text"])} - {"Register", "RegisterWorkflow", "RegisterActivity", "Workflow", "Activity",
                                                       "subscribe", "Subscribe", "workflow", "activity", "defn", "task"}
    return any(w in ix.names for w in names)


DEF_LINE = re.compile(r"^\s*(?:(?:public|private|protected|static|async|final|synchronized|export|default|override|"
                      r"pub(?:\(crate\))?|def|func|fn|function)\s+)+(?:<[^>]*>\s*)?(?:\([^)]*\)\s*)?"
                      r"(?:[\w<>\[\],.?]+(?:<[^()]*>)?\s+)*(\w+)\s*(?:<[^>]*>)?\s*\(")


JS_DEF = re.compile(r"^\s*(?:[\w$.]+\.)?(\w+)\s*[:=]\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)|^\s{2,}(?:async\s+)?(\w+)\s*\([^)]*\)\s*(?::\s*[^{]+)?\{\s*$")


def _through_wrapper(hit: dict, ix: _Index, src) -> bool:
    """A client call inside a small helper: the map cites the helper's callers, not the helper's own line."""
    name = ""
    for i in range(hit["line"] - 1, max(0, hit["line"] - 80), -1):
        mm = DEF_LINE.match(src.line(hit["file"], i)) or JS_DEF.match(src.line(hit["file"], i))
        if mm and (mm.group(1) or mm.lastindex and mm.group(mm.lastindex)) not in (None, "if", "for", "while", "switch", "catch", "return"):
            name = mm.group(1) or mm.group(mm.lastindex)
            break
    if not name:
        name = (src.enclosing(hit["file"], hit["line"])[0] or "").split(".")[-1]
    if len(name) < 3:
        return False
    if ix.call_text is None:
        ix.call_text = [src.line(f, n) for table in (ix.calls, ix.starts, ix.sends) for f, spans in table.items()
                        for a, b in spans for n in range(a, min(b, a + 3) + 1)]
    rx = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
    return any(rx.search(t) for t in ix.call_text)


def _cap(items: list[dict], most: int) -> list[dict]:
    return items[:most]


def _line(key: str, read: int, of: int, independent: bool, basis: str, why: Counter | dict | None = None,
          items: list[dict] | None = None, most: int = 20, by: dict | None = None, label: str = "") -> dict:
    out = {"key": key, "label": label or GROUP_LABEL.get(key, key), "read": read, "of": of, "independent": independent,
           "basis": basis, "why": dict(Counter(why or {}).most_common()), "items": _cap(items or [], most),
           "items_total": len(items or [])}
    if by:
        out["by"] = by
    return out


# -- step 1: per repository, while the inventory and the files are at hand ----------------------------------------------

def scan(m: Map, root, src, inv: dict, st: dict) -> dict:
    """Files by kind, the text searches matched to this repository's map, and the inventory's statements."""
    most = int(st.get("coverage_items", 20))
    too_large = {s["file"] for s in inv.get("skipped_files") or []}
    files: dict[str, dict] = {}
    tests = generated = 0
    hits: list[dict] = []
    sql_lines: list[dict] = []
    for rel in src.files:
        k = kind_of(rel)
        if not k:
            continue
        lang, reader = k
        if _is_test(rel):
            tests += 1
            continue
        path = os.path.join(str(root), rel)
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        text = raw.decode("utf-8", "replace")
        ext = os.path.splitext(rel)[1].lower()
        if ext in JS and _ts_reader_skips(rel, text[:600]):
            generated += 1
            continue
        row = files.setdefault(lang, {"language": lang, "reader": reader or "none", "files": 0, "read": 0, "lines": 0, "not_read": []})
        row["files"] += 1
        row["lines"] += raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        if reader and rel not in too_large:
            row["read"] += 1
        else:
            row["not_read"].append({"at": rel, "what": lang, "why": "too large" if rel in too_large else f"no reader for {lang}"})
        finders = [x for x in FINDERS if ext in x[2]]
        code = ext in LANG_BY_EXT
        if not finders and not code:
            continue
        low = text.lower()
        finders = [x for x in finders if not x[5] or re.search(x[5], low)]
        file_hits = []
        for i, ln in enumerate(text.splitlines(), 1):
            if COMMENT.match(ln):
                continue
            defines = bool(DEFINES.match(ln))      # `fn start_workflow(` defines a call, it is not one
            for group, fam, _exts, rx, style, _ctx in finders:
                if style == "line" and defines:
                    continue
                if rx.search(ln):
                    file_hits.append({"group": group, "family": fam, "file": rel, "line": i, "style": style, "text": ln.strip()[:120]})
            if code:
                for mm in SQLISH.finditer(ln):
                    word = mm.group(1).split()[0]
                    if not (word.isupper() or word.islower()):      # "Select the rows from" is prose
                        continue
                    sql_lines.append({"file": rel, "line": i, "sql": _norm(mm.group(1))[:80], "text": ln.strip()[:120]})
        # a class-level Spring mapping is a prefix, not a route
        lines = text.splitlines()
        for h in file_hits:
            if h["family"] == "Spring mapping":
                nxt = next((x for x in lines[h["line"]:h["line"] + 8] if x.strip() and not x.strip().startswith("@")), "")
                if CLASS_LINE.match(nxt):
                    h["drop"] = True
        hits += [h for h in file_hits if not h.get("drop")]
    ix = _Index(m)
    lines_out = []
    lang_rows = sorted(files.values(), key=lambda r: -r["files"])
    present = sum(r["files"] for r in lang_rows)
    read = sum(r["read"] for r in lang_rows)
    nr = [x for r in lang_rows for x in r.pop("not_read")]
    lines_out.append(_line("files", read, present, True,
                           "files tracked outside skipped folders, by extension; tests and generated code apart",
                           Counter(x["why"] for x in nr), nr, most,
                           {r["language"]: [r["read"], r["files"]] for r in lang_rows}, "source files with a reader"))
    by_group: dict[str, list[dict]] = defaultdict(list)
    for h in hits:
        by_group[h["group"]].append(h)
    for group in ("routes", "mains", "jobs", "workers", "consumers", "http", "graphql", "starts", "sends"):
        hs = sorted(by_group.get(group, []), key=lambda h: (h["file"], h["line"]))
        if not hs:
            continue
        got, miss, by = 0, [], defaultdict(lambda: [0, 0])
        for i, h in enumerate(hs):
            nxt = hs[i + 1]["line"] if i + 1 < len(hs) and hs[i + 1]["file"] == h["file"] else 0
            ok = _matched(h, ix, nxt) or (group in ("http", "starts", "sends") and _through_wrapper(h, ix, src))
            by[h["family"]][1] += 1
            if ok:
                got += 1
                by[h["family"]][0] += 1
            else:
                miss.append({"at": f"{h['file']}:{h['line']}", "what": h["text"], "why": h["family"]})
        lines_out.append(_line(group, got, len(hs), True, "lines found by a plain-text search (" + ", ".join(sorted(by)) + ")",
                               Counter(x["why"] for x in miss), miss, most, dict(by)))
        if group == "graphql":      # read once the joined map links them (finish): every place kept until then
            lines_out[-1]["places"] = [[f"{h['file']}:{h['line']}", h["family"], h["text"]] for h in hs]
    # SQL strings in code: found as a statement, and read
    sites = [s for s in inv.get("call_sites") or [] if not s.get("is_test")]
    read_sql = "\x00".join(_norm(s.get("sql") or "") for s in sites if s.get("tables"))
    any_sql = "\x00".join(_norm(s.get("sql") or "") for s in sites)
    if sql_lines:
        miss = []
        got = 0
        for x in sql_lines:
            if x["sql"] and x["sql"] in read_sql:
                got += 1
            else:
                miss.append({"at": f"{x['file']}:{x['line']}", "what": x["text"],
                             "why": "found as a statement, not read" if x["sql"] and x["sql"] in any_sql else "not found as a statement"})
        lines_out.append(_line("sql", got, len(sql_lines), True, "string literals that start like SQL, in code files",
                               Counter(x["why"] for x in miss), miss, most))
    # statements the inventory found: read (tables named) or not, and why
    from .base import SKIP_ROLES, site_at
    app = [s for s in sites if s.get("role") not in SKIP_ROLES]
    miss = []
    for s in app:
        tables = [t for t in s.get("tables") or [] if re.fullmatch(r"[\w.\"`$]+", t) and re.search(r"\w", t)]
        if tables:
            continue
        if s.get("statement") == "unknown" or not (s.get("sql") or "").strip():
            why = {"parameter": "SQL arrives as a parameter of a wrapper", "unresolved": "SQL built at run time"}.get(
                s.get("resolution") or "", f"SQL not resolved ({s.get('resolution') or 'unknown'})")
        elif not s.get("parse_ok", True):
            why = "SQL did not parse"
        elif s.get("tables"):
            why = "table name built at run time"
        else:
            why = "names no table"
        miss.append({"at": site_at(s), "what": (s.get("expr") or s.get("sql") or "")[:80], "why": why})
    skipped = len(sites) - len(app)
    lines_out.append(_line("statements", len(app) - len(miss), len(app), False,
                           f"database statements the inventory found in application code ({skipped} in migrations not counted)",
                           Counter(x["why"] for x in miss), miss, most, label="database statements read"))
    libs = [{"name": x.get("name") or x.get("library") or "", "kind": x.get("kind") or "", "sites": x.get("sites", 0),
             "files": x.get("files", 0)} for x in (inv.get("summary") or {}).get("unread_libraries") or [] if isinstance(x, dict)]
    return {"files": {"present": present, "read": read, "tests": tests, "generated": generated, "too_large": len(too_large),
                      "lines": sum(r["lines"] for r in lang_rows), "by_language": lang_rows,
                      "no_reader": {"files": sum(r["files"] for r in lang_rows if r["reader"] == "none"),
                                    "lines": sum(r["lines"] for r in lang_rows if r["reader"] == "none"),
                                    "languages": [r["language"] for r in lang_rows if r["reader"] == "none"]},
                      "libraries_without_reader": libs},
            "lines": lines_out}


# -- step 2: the joined map ---------------------------------------------------------------------------------------------

STARTS = {"workflow", "child_workflow", "activity", "task", "signal"}
NOT_A_FILL = {"ddl", "create", "alter", "drop", "truncate", "schema", "create_table", "comment"}


def _repo(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0]


def map_lines(m: Map, repo: str | None, most: int) -> tuple[dict, list[dict]]:
    """Lines the map alone can count, for one repository (None: the whole map)."""
    mine = (lambda tid: _repo(tid) == repo) if repo else (lambda tid: True)
    entries = [e for e in m.of_type("entry") if mine(e["id"])]
    kinds = dict(Counter(e["kind"] for e in entries).most_common())
    out_links: dict[str, list[dict]] = defaultdict(list)
    for l in m.links:
        out_links[l["from"]].append(l)
    lines = []
    # reach: entry points with at least one traced effect
    none = [e for e in entries if not (e.get("reads") or e.get("effects") or
                                       any(l["type"] in ("reads", "writes", "calls", "renders") for l in out_links.get(e["id"], ())))]
    lines.append(_line("reach", len(entries) - len(none), len(entries), False,
                       "entry points with at least one read, write, call or shown value traced from them",
                       Counter(f"{e['kind']} with nothing traced" for e in none),
                       [{"at": e.get("at") or "", "what": e["name"], "why": f"{e['kind']} with nothing traced"} for e in none], most,
                       {k: [kinds[k] - sum(1 for e in none if e["kind"] == k), kinds[k]] for k in kinds}, "entry points that reach something"))
    stores = {t["id"]: t for t in m.of_type("store")}
    for typ, label in (("writes", "writes tied to an entry point"), ("reads", "reads tied to an entry point")):
        ls = [l for l in m.links if l["type"] == typ and l["to"] in stores and mine(l["from"])
              and not (typ == "writes" and str(l.get("how") or "").lower() in NOT_A_FILL)]
        loose = [l for l in ls if not l["from"].startswith("entry:")]
        lines.append(_line(typ, len(ls) - len(loose), len(ls), False,
                           f"{typ} links to stores; the rest sit in code no entry point is seen running",
                           Counter("no entry point runs this code" for _ in loose),
                           [{"at": l.get("at") or "", "what": f"{l['from'].split('/', 1)[-1]} -> {stores[l['to']]['name']}",
                             "why": "no entry point runs this code"} for l in loose], most, label=label))
    from .loose import _catalogue
    mystores = [s for s in stores.values() if mine(s["id"]) and s.get("kind") not in ("queue",) and not _catalogue(s)]
    w = {l["to"] for l in m.links if l["type"] == "writes" and str(l.get("how") or "").lower() not in NOT_A_FILL}
    r = {l["to"] for l in m.links if l["type"] == "reads"}
    for key, have, label, why in (("stores_written", w, "stores with a writer in these repositories", "no writer here"),
                                  ("stores_read", r, "stores with a reader in these repositories", "no reader here")):
        miss = [s for s in mystores if s["id"] not in have and not (key == "stores_written" and s.get("kind") == "file")]
        of = len(mystores) - (sum(1 for s in mystores if s.get("kind") == "file") if key == "stores_written" else 0)
        lines.append(_line(key, of - len(miss), of, False, "tables, collections, caches and files the map names (queues apart)",
                           Counter(f"{s.get('kind') or 'store'}: {why}" for s in miss),
                           [{"at": s.get("at") or "", "what": s["name"], "why": f"{s.get('kind') or 'store'}: {why}"} for s in miss], most,
                           label=label))
    # calls: other end found; path only; outside services
    from .loose import HOST
    calls = [l for l in m.links if l["type"] == "calls" and mine(l["from"]) and l["to"].split(":", 1)[0] in ("entry", "external")
             and ((l.get("call") or {}).get("kind") or "http") not in STARTS | {"publish", "graphql"}]
    found = [l for l in calls if l["to"].startswith("entry:")]
    miss, by = [], {"across repositories": [0, 0], "path only": [0, 0]}
    for l in found:
        if l.get("across_repos") or _repo(l["to"]) != _repo(l["from"]):
            by["across repositories"][0] += 1
        if l.get("confidence") == "path only" or "path only" in str(l.get("match") or ""):
            by["path only"][0] += 1
    for l in calls:
        if l["to"].startswith("entry:"):
            continue
        host = (l.get("call") or {}).get("host_hint") or ""
        outside = bool(HOST.fullmatch(host)) and not host.lower().startswith(("localhost", "127.", "0.0.0.0"))
        why = "outside service (a public host)" if outside else "address set at run time" if host else "no route here fits the path"
        miss.append({"at": l.get("at") or "", "what": l.get("op") or "", "why": why})
    by = {k: [v[0], len(found)] for k, v in by.items()}
    lines.append(_line("calls", len(found), len(calls), False, "HTTP calls the readers saw, the other end an entry point of this map",
                       Counter(x["why"] for x in miss), miss, most, by, "HTTP calls whose other end was found"))
    starts = [l for l in m.links if l["type"] == "calls" and mine(l["from"]) and (l.get("call") or {}).get("kind") in STARTS]
    if starts:
        workers = {n.lower() for e in m.of_type("entry") if e["kind"] == "workflow" for n in (e.get("names") or [e["name"], e["name"].split(".")[-1]])}
        miss = [l for l in starts if not (l["to"].startswith("entry:") or ((l.get("call") or {}).get("path") or "").lower() in workers)]
        lines.append(_line("workflow_starts", len(starts) - len(miss), len(starts), False,
                           "workflow, child workflow and activity starts; found: a worker in this map registers the name",
                           Counter("no worker here registers it" for _ in miss),
                           [{"at": l.get("at") or "", "what": (l.get("call") or {}).get("path") or l.get("op") or "", "why": "no worker here registers it"}
                            for l in miss], most, label="workflow starts whose worker was found"))
    queues = [s for s in stores.values() if s.get("kind") == "queue" and mine(s["id"])]
    if queues:
        ends = defaultdict(lambda: [0, 0])
        for l in m.links:
            if l["to"] in stores and stores[l["to"]].get("kind") == "queue":
                ends[l["to"]][0 if l["type"] == "writes" else 1] += 1 if l["type"] in ("writes", "reads") else 0
        miss = [q for q in queues if not (ends[q["id"]][0] and ends[q["id"]][1])]
        lines.append(_line("queues", len(queues) - len(miss), len(queues), False, "queues and subjects the map names",
                           Counter("no consumer here" if ends[q["id"]][0] else "no sender here" for q in miss),
                           [{"at": q.get("at") or "", "what": q["name"], "why": "no consumer here" if ends[q["id"]][0] else "no sender here"}
                            for q in miss], most, label="queues with a sender and a consumer here"))
    values = [v for v in m.of_type("value") if mine(v["id"])]
    if values:
        rung: dict[str, str] = {}
        for rec in m.records:
            if rec.get("of"):
                k = str(rec.get("rung", 1))
                if rec["of"] not in rung or k < rung[rec["of"]]:
                    rung[rec["of"]] = k
        miss = [v for v in values if v["id"] not in rung]
        by = {f"rung {k}": [n, len(values)] for k, n in sorted(Counter(rung[v["id"]] for v in values if v["id"] in rung).items())}
        lines.append(_line("values", len(values) - len(miss), len(values), False, "values the map names, with a worked-out record (best rung)",
                           Counter("no record" for _ in miss), [{"at": v.get("at") or "", "what": v.get("name") or "", "why": "no record"} for v in miss],
                           most, by, "values with a worked-out record"))
    return {"total": len(entries), "by_kind": kinds}, lines


def _prefix_items(block: dict, repo: str) -> dict:
    for ln in block.get("lines") or []:
        for it in ln.get("items") or []:
            if it.get("at") and not it["at"].startswith(repo + ":"):
                it["at"] = f"{repo}:{it['at']}"
    return block


def _sum(blocks: list[dict], most: int) -> dict:
    files = {"present": 0, "read": 0, "tests": 0, "generated": 0, "too_large": 0, "lines": 0}
    langs: dict[str, dict] = {}
    libs = []
    for b in blocks:
        f = b.get("files") or {}
        for k in files:
            files[k] += f.get(k, 0)
        for r in f.get("by_language") or []:
            row = langs.setdefault(r["language"], {"language": r["language"], "reader": r["reader"], "files": 0, "read": 0, "lines": 0})
            for k in ("files", "read", "lines"):
                row[k] += r[k]
        libs += f.get("libraries_without_reader") or []
    rows = sorted(langs.values(), key=lambda r: -r["files"])
    files.update(by_language=rows, libraries_without_reader=libs,
                 no_reader={"files": sum(r["files"] for r in rows if r["reader"] == "none"),
                            "lines": sum(r["lines"] for r in rows if r["reader"] == "none"),
                            "languages": [r["language"] for r in rows if r["reader"] == "none"]})
    order, acc = [], {}
    for b in blocks:
        for ln in b.get("lines") or []:
            k = ln["key"]
            if k not in acc:
                order.append(k)
                acc[k] = {**ln, "read": 0, "of": 0, "why": Counter(), "items": [], "items_total": 0, "by": {}}
            a = acc[k]
            a["read"] += ln["read"]
            a["of"] += ln["of"]
            a["why"].update(ln.get("why") or {})
            a["items"] += ln.get("items") or []
            a["items_total"] += ln.get("items_total", 0)
            for g, (x, y) in (ln.get("by") or {}).items():
                cur = a["by"].setdefault(g, [0, 0])
                cur[0] += x
                cur[1] += y
            if a["basis"] != ln["basis"] and k in ("routes", "mains", "jobs", "workers", "consumers", "http", "graphql", "starts", "sends"):
                a["basis"] = "lines found by a plain-text search"
    out = []
    for k in order:
        a = acc[k]
        a["why"] = dict(a["why"].most_common())
        a["items"] = a["items"][:most]
        if not a["by"]:
            a.pop("by")
        out.append(a)
    entries = Counter()
    for b in blocks:
        entries.update((b.get("entries") or {}).get("by_kind") or {})
    return {"files": files, "entries": {"total": sum(entries.values()), "by_kind": dict(entries.most_common())}, "lines": out}


SUMMARY = (("files", ("files",), "source files with a reader"),
           ("entries", ("routes", "mains", "jobs", "workers", "consumers"), "entry points registered in code, found by the map"),
           ("out", ("http", "graphql", "starts", "sends"), "calls out (HTTP, GraphQL operations), workflow starts and queue sends in the map"),
           ("sql", ("sql",), "SQL strings in code read as a statement"))


def summary(lines: list[dict]) -> list[dict]:
    """The few figures a page shows in one line: each counted independently of the readers (file extensions, text search)."""
    by = {ln["key"]: ln for ln in lines}
    out = []
    for key, parts, label in SUMMARY:
        have = [by[p] for p in parts if p in by]
        if have:
            out.append({"key": key, "label": label, "read": sum(x["read"] for x in have), "of": sum(x["of"] for x in have),
                        "lines": [x["key"] for x in have]})
    return out


def _graphql_line(lines: list[dict], m: Map, repo: str, most: int) -> None:
    """The GraphQL operations the text search found: read when the joined map linked every root field to the entry
    point serving it (gqllink.py); otherwise the linker's reason, or that no operation was read at that line."""
    from .gqllink import NOT_AN_OP, outcome_of
    ln = next((x for x in lines if x["key"] == "graphql" and "places" in x), None)
    if ln is None:
        return
    places = ln.pop("places")
    got = outcome_of(m, repo)
    if got is None:         # a map built before the linker: the scan's own count stands
        return
    miss, by = [], defaultdict(lambda: [0, 0])
    for place, fam, text in places:
        why = got.get(place, NOT_AN_OP)
        by[fam][1] += 1
        if why:
            miss.append({"at": place, "what": text, "why": why})
        else:
            by[fam][0] += 1
    ln.update(_line("graphql", len(places) - len(miss), len(places), True, ln["basis"], Counter(x["why"] for x in miss),
                    miss, most, dict(by)))


def finish(m: Map, st: dict | None = None) -> dict:
    """product.coverage of a built (and joined) map. A map built before this module has no scan: its map lines only."""
    most = int((st or {}).get("coverage_items", 20))
    repos = m.product.get("repos")
    if repos:
        names = [r["repo"] for r in repos]
        scans = {r["repo"]: r.pop("coverage", None) or {} for r in repos}
    else:
        names = [m.repo]
        old = m.product.get("coverage") or {}
        scans = {m.repo: old if "lines" in old and "repos" not in old else {}}
    blocks = []
    for name in names:
        s = scans.get(name) or {}
        _graphql_line(s.get("lines") or [], m, name, most)
        entries, lines = map_lines(m, name if repos else None, most)
        b = {"repo": name, "files": s.get("files") or {}, "entries": entries,
             "lines": [x for x in (s.get("lines") or []) + lines if x["of"]]}
        if repos:
            _prefix_items(b, name)
        blocks.append(b)
    for b in blocks:
        b["summary"] = summary(b["lines"])
    whole = _sum(blocks, most) if len(blocks) > 1 else {k: v for k, v in blocks[0].items() if k != "repo"}
    whole["summary"] = summary(whole["lines"])
    cov = {"version": VERSION, "repos": blocks, "whole": whole,
           "basis": {"skipped_folders": sorted(SKIP_DIRS), "tests": "test files and test code are not read for the map",
                     "generated": "generated JavaScript/TypeScript (by path or header) is skipped by the database reader",
                     "independent": "M counted by a plain-text search or by file extension, not by the readers"}}
    m.product["coverage"] = cov
    return cov


# -- text ---------------------------------------------------------------------------------------------------------------

def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "-"


def table(cov: dict, repo: str = "") -> list[str]:
    """One short table: a row per repository (and the whole map), the summary figures as read/of."""
    blocks = [b for b in cov.get("repos") or [] if not repo or b["repo"] == repo]
    if len(blocks) > 1 and not repo:
        blocks = blocks + [{"repo": "whole map", **cov.get("whole", {})}]
    heads = ["files", "entry points", "calls out", "SQL strings"]
    width = max([len(b["repo"]) for b in blocks] + [10])
    out = ["coverage (read of found; found by file extension and plain-text search, not by the readers):",
           "  " + "".ljust(width) + "".join(h.rjust(20) for h in heads)]
    for b in blocks:
        got = {x["key"]: x for x in b.get("summary") or []}
        cells = [f"{got[k]['read']}/{got[k]['of']} {_pct(got[k]['read'], got[k]['of'])}" if k in got else "-" for k, _, _ in SUMMARY]
        out.append("  " + b["repo"].ljust(width) + "".join(c.rjust(20) for c in cells))
    return out


def detail(cov: dict, repo: str = "") -> list[str]:
    """Every line of one repository (or the whole map): read N of M, the reasons for the rest."""
    b = next((x for x in cov.get("repos") or [] if x["repo"] == repo), None) if repo else cov.get("whole") or {}
    out = []
    for ln in (b or {}).get("lines") or []:
        why = "; ".join(f"{k} {v}" for k, v in list((ln.get("why") or {}).items())[:3])
        out.append(f"  {ln['label']:<62} {ln['read']:>6} of {ln['of']:<6} {_pct(ln['read'], ln['of']):>4}"
                   f"{' *' if ln.get('independent') else '  '}" + (f"  not: {why}" if why else ""))
    return out


def lines_md(cov: dict) -> list[str]:
    """Markdown for `arch export`: the whole table, then each repository's, then the first unread items per line."""
    out = ["## Coverage", "```"] + table(cov) + ["", "whole map (* counted apart from the readers):"] + detail(cov)
    if len(cov.get("repos") or []) > 1:
        for b in cov["repos"]:
            out += ["", b["repo"] + ":"] + detail(cov, b["repo"])
    out.append("```")
    for ln in (cov.get("whole") or {}).get("lines") or []:
        if ln.get("items"):
            out.append(f"### Not read: {ln['label']} ({ln['items_total']})")
            out += [f"- {it['at']}  {it['what'][:100]}  ({it['why']})" for it in ln["items"]]
    return out
