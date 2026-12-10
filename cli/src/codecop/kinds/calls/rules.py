"""Rules over the discovered call sites: what is set aside (and why), what is a candidate, and for each candidate the gate
its verdict needs: whether the code shows the call repeats (client per call) or shares its event loop with other work
(blocking in async). What the code cannot show is one agent question per site (`ask`).

Free and cheap: no agent, no harness.
"""

from __future__ import annotations

import re
from collections import Counter

from .. import clientcode

SET_ASIDE_ROLES = {"test", "script", "tooling", "migration"}
REPEAT_ENTRY = {"http", "consumer", "job", "workflow", "activity"}      # an entry point that runs many times
SHARED_LOOP_ENTRY = {"http", "consumer", "activity", "workflow", "job"}  # async code that shares its loop with other work
ONE_OFF_PATH = re.compile(r"(^|/)[\w-]*(examples?|samples?|demos?)(/|$)|(^|/)(scripts?|migrations?|alembic|benchmarks?|bench|docs?|notebooks?|tools?|"
                          r"hack|dev|devtools|fixtures?|e2e|__tests__|__mocks__|tests?|testdata|testing|seeds?|seeders?|playground|"
                          r"sandbox|demo|demos|cli|bin|cmd/tools?|evals?|load_?tests?|locust|dev[-_][\w-]+|local[-_]dev)(/|$)|(^|/)(test_[^/]*|[^/]*_test|conftest|"
                          r"setup|manage|noxfile|fabfile|tasks)\.py$|_test\.go$|\.(test|spec|stories)\.[jt]sx?$", re.I)
TEST_DOUBLE = re.compile(r"(^|/)(testFixtures|test-fixtures|test_fixtures|[\w-]*-testing|testing-[\w-]+|testutils?|test-utils?|"
                         r"test_utils?|testkit|test-support|mocks?|fakes?)(/|$)", re.I)
NODE_SERVER_PATH = re.compile(r"(^|/)(server|servers|backend|api|routes|functions|lambdas?|workers?|services?|jobs|handlers|"
                              r"pages/api|app/api)/|(^|/)route\.[jt]s$|\.server\.[jt]sx?$|(^|/)server\.[cm]?[jt]s$", re.I)
# replayed on the stand-in: (runtime, call) -> the harness's name for the shape
REPLAY_CLIENT = {
    ("python", "httpx.Client"): "httpx.Client", ("python", "httpx.AsyncClient"): "httpx.AsyncClient",
    ("python", "aiohttp.ClientSession"): "aiohttp.ClientSession", ("python", "requests.Session"): "requests.Session",
    ("python", "requests.session"): "requests.Session", ("python", "redis.Redis"): "redis.Redis",
    ("python", "redis.StrictRedis"): "redis.Redis", ("python", "redis.from_url"): "redis.Redis",
    ("python", "redis.Redis.from_url"): "redis.Redis",
    ("node", "https.Agent"): "agent", ("node", "http.Agent"): "agent", ("go", "http.Transport"): "transport_per_call",
    ("python", "boto3.client"): "boto3.client", ("node", "axios.create"): "axios", ("node", "ioredis"): "ioredis",
    ("rust", "reqwest::Client"): "reqwest", ("rust", "reqwest::get"): "reqwest", ("rust", "redis::Client"): "redis",
    ("java", "java.net.http.HttpClient"): "http_client",
    # LLM SDK clients are replayed as the httpx client each one builds inside (the SDK's own set-up not counted: a lower bound)
    ("python", "openai.OpenAI"): "httpx.Client", ("python", "openai.AzureOpenAI"): "httpx.Client",
    ("python", "anthropic.Anthropic"): "httpx.Client", ("python", "openai.AsyncOpenAI"): "httpx.AsyncClient",
    ("python", "openai.AsyncAzureOpenAI"): "httpx.AsyncClient", ("python", "anthropic.AsyncAnthropic"): "httpx.AsyncClient",
    ("python", "boto3.Session"): "boto3.build", ("python", "boto3.session.Session"): "boto3.build",
}
# a mail connection is replayed with the standard library's client against the stand-in's IMAP or SMTP server, without TLS
MAIL = {"aioimaplib.IMAP4_SSL": "mail.imap", "aioimaplib.IMAP4": "mail.imap", "imaplib.IMAP4_SSL": "mail.imap", "imaplib.IMAP4": "mail.imap",
        "smtplib.SMTP": "mail.smtp", "smtplib.SMTP_SSL": "mail.smtp", "aiosmtplib.SMTP": "mail.smtp"}
REPLAY_CLIENT.update({("python", k): v for k, v in MAIL.items()})
SDK_AS_HTTPX = {c for (rt, c), v in REPLAY_CLIENT.items() if rt == "python" and c.split(".")[0] in ("openai", "anthropic")}
# a pool or engine per call: one new database connection per call, measured in the PostgreSQL sandbox (dbconn's)
DB_POOL_CALLS = {"sqlalchemy.create_engine", "sqlalchemy.ext.asyncio.create_async_engine", "asyncpg.create_pool",
                 "psycopg_pool.ConnectionPool", "psycopg_pool.AsyncConnectionPool"}
LOOP_REPLAY = {"python": {"httpx", "aiohttp", "requests", "openai", "anthropic"}, "node": {"fetch", "axios"}, "go": {"net/http", "resty"}}
REPLAY_BLOCK = {("python", c) for c in ("time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call", "subprocess.check_call",
                                        "subprocess.check_output", "os.system")} | {("node", c) for c in ("execSync", "execFileSync", "spawnSync",
                                                                                                          "pbkdf2Sync", "scryptSync")} | \
    {("rust", "std::thread::sleep"), ("rust", "std::process::Command.output"), ("java", "Thread.sleep")}
REPLAY_HANG = {"python": {"urllib.request.urlopen"}, "node": {"fetch", "http.get", "http.request", "https.get", "https.request", "axios"},
               "rust": {"reqwest::Client", "reqwest::get"}, "java": {"HttpRequest.newBuilder", "HttpURLConnection"},
               "go": {"http.Get", "http.Post", "http.Head", "http.PostForm", "http.DefaultClient.Do", "http.DefaultClient.Get",
                      "http.DefaultClient.Post", "http.DefaultClient.Head", "http.DefaultClient.PostForm", "http.Client{}"}}


# What a runtime does by itself with a call that sets no timeout, where its documentation states a limit: (seconds, words).
# Never measured here (the harness watches to its deadline, far below these), so the words say "documented".
OWN_LIMIT = {("node", "fetch"): (300, "Node's fetch (undici) gives up after 300 s without headers or between body chunks (documented defaults)")}


def own_limit(s: dict) -> tuple[int, str] | None:
    return OWN_LIMIT.get((s.get("runtime"), s.get("call")))


def replayable(s: dict) -> bool:
    rt, call, sc = s.get("runtime"), s.get("call") or "", s.get("scenario")
    if sc == "calls_in_loop":
        return s.get("lib") in LOOP_REPLAY.get(rt, set())
    if sc == "client_per_call":
        if call == "boto3.client":
            return True             # S3: object reads on the stand-in; another service: the client's build time (no network)
        if rt == "python" and call in DB_POOL_CALLS:
            return True
        return (rt, call) in REPLAY_CLIENT or bool(rt == "python" and s.get("implicit") and call.startswith("requests."))
    if sc == "blocking_in_async":
        return bool(s.get("replay_as")) or (rt, call) in REPLAY_BLOCK or (rt == "python" and call.split(".")[0] in ("requests", "httpx")) or \
            (rt == "java" and call.startswith("blocking I/O"))
    if sc == "no_timeout":
        return call in REPLAY_HANG.get(rt, set()) or (rt == "python" and call.startswith("requests."))
    return False


TOOLS_DIR = re.compile(r"(^|/)tools?(?=/)", re.I)
# directory names that say "tool" and nothing more: one-off only while no server, tool or worker entry reaches the code
TOOL_SHAPED = re.compile(r"(^|/)(scripts?|tools?|cli|bin|hack|dev|devtools|sandbox|dev[-_][\w-]+|local[-_]dev)(?=/|$)", re.I)
# sample code: an example, a demo, a test or a benchmark shows one way to call the code, not how it runs
SAMPLE_PATH = re.compile(r"(^|/)[\w-]*(examples?|samples?|demos?)(/|$)|(^|/)(docs?|notebooks?|playground|benchmarks?|bench|fixtures?|e2e|"
                         r"__tests__|tests?|testing|evals?|reproduce)(/|$)", re.I)
LONG_RUN = re.compile(r"while\s+True\b|while\s*\(\s*true\s*\)|for\s*\(\s*;\s*;\s*\)|serve_forever|run_forever|run_polling\(|"
                      r"for\s+\w+\s+in\s+sys\.stdin|sys\.stdin\.readline|stdio_server|uvicorn\.run|web\.run_app|\.listen\(|"
                      r"setInterval\(|process\.stdin\.on\(|createInterface\(")
# a directory that holds what requests run: a tool-shaped directory inside one (`routes/tools/`) is the server's own code
REQUEST_DIR = re.compile(r"(^|/)(routes?|routers?|api|handlers?|controllers?|endpoints?|pages/api|app/api)/", re.I)
_LONG: dict = {}


def request_path(file: str) -> bool:
    return bool(REQUEST_DIR.search(str(file or "")) or re.search(r"(^|/)route\.[jt]s$|\.server\.[jt]sx?$", str(file or "")))


def request_tools(file: str) -> bool:
    """A tool-shaped directory inside a request-path directory, and nothing else in the path says one-off or tooling."""
    m = REQUEST_DIR.search(file)
    if not m or not TOOL_SHAPED.search(file[m.end() - 1:]):
        return False
    plain = TOOL_SHAPED.sub(r"\1_", file)
    return not ONE_OFF_PATH.search(plain) and not _path_role(plain)
_ROLES: list = []


def served(origins) -> bool:
    """An entry point that runs many times (a route, an MCP tool, a consumer, a job) reaches the code, traced without a
    guess and not itself sample code."""
    return any(isinstance(o, dict) and (o.get("kind") in REPEAT_ENTRY or str(o.get("name") or "").startswith("MCP ")) and o.get("verified", True)
               and not SAMPLE_PATH.search(str(o.get("file") or "")) for o in origins or [])


def one_off_path(file: str, origins=None) -> bool:
    """A script, migration, example or tool path. A `tools/` directory that an MCP tool's entry point reaches (or holds) is
    where the server keeps its tool handlers: not tooling. A directory only named like tooling (`tools`, `scripts`, `cli`,
    `bin`) is not one-off for code a server, tool or worker entry reaches; build scripts, migrations, examples, benchmarks
    and tests stay one-off whatever reaches them."""
    file = str(file or "")
    if any(str((o or {}).get("name") or "").startswith("MCP ") for o in origins or []):
        file = TOOLS_DIR.sub(r"\1_", file)
    if not ONE_OFF_PATH.search(file):
        return False
    return not (served(origins) and not ONE_OFF_PATH.search(TOOL_SHAPED.sub(r"\1_", file)))


def long_running(repo, origins) -> str:
    """`file:line` of a program's start (a `main`, a command) that reaches the site and whose own code serves in a loop
    (`while True`, reading stdin line by line, `serve_forever`, a listener): a server written by hand, not a one-off."""
    if not repo:
        return ""
    for o in origins or []:
        if not isinstance(o, dict) or o.get("kind") not in ("main", "cli") or SAMPLE_PATH.search(str(o.get("file") or "")):
            continue
        key = (str(repo), o.get("file"), o.get("line"))
        if key not in _LONG:
            _LONG[key] = bool(LONG_RUN.search(_entry_text(repo, str(o.get("file") or ""), int(o.get("line") or 0))))
        if _LONG[key]:
            return f"{o.get('file')}:{o.get('line')}"
    return ""


def _entry_text(repo, file: str, line: int) -> str:
    """The text of the program's start: the function at the line, or the `if __name__` block there with the functions
    of the same file it names (Python); the 150 lines from it (other languages)."""
    from pathlib import Path
    from ...discover.base import read_text
    src = read_text(Path(repo) / file) or ""
    if not file.endswith(".py"):
        return "\n".join(src.splitlines()[max(line - 1, 0): line + 150])
    import ast
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    tops = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    start = [n for n in tree.body if getattr(n, "lineno", 0) <= line <= getattr(n, "end_lineno", 0)] or \
        [n for n in tree.body if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)]
    out = [ast.unparse(n) for n in start]
    if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in start):
        # `if __name__ == "__main__": main()`: the function it names, and no further (a command's own loop is not a server)
        names = {c.id for n in start for c in ast.walk(n) if isinstance(c, ast.Name)}
        out += [ast.unparse(tops[k]) for k in sorted(names) if k in tops]
    return "\n".join(out)


def _path_role(file: str) -> str:
    """The role the path itself states (discovery's role rules), '' when the path says nothing."""
    if not _ROLES:
        try:
            from ...discover.origins import PathRoles, load_entry_rules
            _ROLES.append(PathRoles(load_entry_rules()))
        except Exception:       # noqa: BLE001 -- without the rules the role stands as discovery gave it
            _ROLES.append(None)
    return _ROLES[0].of(file) if _ROLES[0] is not None else "?"


def set_aside(s: dict, root=None, repo=None) -> str:
    """Why a site is not a candidate ('' when it is one). `root`: the repository, for the client-code rules that read a
    file's head, the ignore files and the nearest package.json (clientcode.py); `repo`: the repository, to read a
    program's start (a kind that does not want the client-code rules passes only this)."""
    if s.get("is_test") or s.get("role") == "test":
        return "test code"
    file = str(s.get("file") or "")
    # a role taken from what reaches the code (only programs in a scripts or examples directory), in a file whose own
    # path says nothing: library or pipeline code, decided below from its entries
    by_reach = s.get("role") in ("script", "tooling") and not ONE_OFF_PATH.search(file) and not _path_role(file)
    nested = s.get("role") != "migration" and request_tools(file)
    if s.get("role") in SET_ASIDE_ROLES and not by_reach and not nested:
        return f"not on a server or job path ({s['role']})"
    if not nested and one_off_path(s.get("file"), s.get("origins")):
        return "script, migration, example or tool path"
    if TEST_DOUBLE.search(s.get("file") or "") or re.search(r"(?i)(^|_)(mock|fake|stub)s?(_|$)|Mock|Fake|Stub", s.get("function") or ""):
        return "test support code (fixtures, mocks, test harnesses)"
    client = clientcode.reason(root, s.get("file") or "")
    if client:                    # built output, a static file, a client app: never a server's worker
        return client
    if s.get("browser"):          # a front-end tree: an entry point traced into it is a guess across the network
        return "browser code"
    live = [o for o in s.get("origins") or [] if isinstance(o, dict) and not SAMPLE_PATH.search(str(o.get("file") or ""))]
    kinds = {o.get("kind") for o in (live if by_reach else s.get("origins") or []) if isinstance(o, dict)}
    if s.get("runtime") == "node" and not (kinds & REPEAT_ENTRY) and not NODE_SERVER_PATH.search(s.get("file") or ""):
        # JS/TS runs in browsers as often as on servers: without a traced server entry or a server path it is not judged
        return "not shown to run on a server (no server entry point traced)"
    # reached only from programs: a command-line tool's code is a one-off; a service's `main` (role app) is not decided
    if (kinds and kinds <= {"cli", "test"} or (kinds and kinds <= {"main", "cli", "test"} and s.get("role") != "app")) \
            and not long_running(repo or root, live):
        return "reached only from a program's start (main or a CLI command)"
    if not s.get("in_function", bool(s.get("function"))) and s.get("scenario") != "client_per_call" and s.get("call") != "http.Client{}":
        return "runs once at import"
    if s.get("aside"):
        return s["aside"]
    return ""


def _entry_words(o: dict) -> str:
    via = o.get("via") or {}
    few = f" (through one of {via.get('implementations')} implementations of {via.get('method')})" if not o.get("verified", True) else ""
    return f"{o.get('kind')} entry {o.get('name') or ''} at {o.get('file')}:{o.get('line')}".replace("  ", " ") + few


def _reached(o: dict, s: dict) -> bool:
    """An entry point the code shows reaching the site: traced without a guess, or (Python) through one call on a base
    class's method that few classes of the repository implement (`[discover.origins] max_abstract_overrides`)."""
    if o.get("verified", True):
        return True
    via = o.get("via") or {}
    if s.get("runtime") != "python" or via.get("kind") != "interface" or via.get("guessed_hops") != 1:
        return False
    from ...discover import origins
    return 0 < int(via.get("implementations") or 0) <= origins.SETTINGS.max_abstract_overrides


def gate(s: dict, max_hops: int = 3) -> dict:
    """What the code itself shows about how often the site runs (client per call) or whether its event loop is shared
    (blocking in async): {known: bool, basis: words, repeat/shared: bool}."""
    sc = s.get("scenario")
    origins = [o for o in s.get("origins") or [] if isinstance(o, dict)]
    loop = s.get("loop_summary") or {}
    if sc == "calls_in_loop":
        # one run already waits for every call in turn: the gain is per run, whatever how often the function runs
        hit = next((o for o in origins if o.get("kind") in REPEAT_ENTRY and o.get("verified", True)), None)
        return {"known": True, "repeat": True, "basis": "every run waits for the calls one after another"
                + (f"; runs on every call of the {_entry_words(hit)}" if hit else "")}
    if sc == "client_per_call":
        if s.get("loop") == "each":
            h = s.get("helper") or {}
            return {"known": True, "repeat": True, "per_item": True, "basis": f"opened once per item of the loop, through helper {h.get('name')} "
                                                            f"({h.get('file')}:{h.get('at')})" if h else
                    "built inside a loop over items in the same function"}
        # a per-item loop of the caller counts when it is near (the setting `max_loop_hops`), traced without a guess and
        # not in a script: a loop six calls up in a helper script says nothing about the service
        if loop.get("kind") in ("per-item", "chunk") and s.get("loop") != "retry" and int(loop.get("hop") or 0) <= max_hops \
                and loop.get("verified", True) and not ONE_OFF_PATH.search(str(loop.get("file") or "")):
            return {"known": True, "repeat": True, "per_item": True, "basis": f"called from a per-item loop at {loop.get('file')}:{loop.get('line')}"
                    + (f" ({loop.get('hop')} calls up)" if loop.get("hop") else "")}
        hit = next((o for o in origins if o.get("kind") in REPEAT_ENTRY and _reached(o, s)), None)
        if hit:
            return {"known": True, "repeat": True, "per_item": False, "basis": f"runs on every call of the {_entry_words(hit)}"}
        return {"known": False, "per_item": False, "basis": "how often the function runs is not in the code: asked"}
    if sc == "blocking_in_async":
        if s.get("pool") == "common":
            return {"known": True, "shared": True, "basis": "CompletableFuture without an executor runs on the JVM's common pool, "
                                                            "shared by every such task and parallel stream in the process"}
        hit = next((o for o in origins if o.get("kind") in SHARED_LOOP_ENTRY and _reached(o, s)), None)
        if hit:
            return {"known": True, "shared": True, "basis": f"the event loop serves the {_entry_words(hit)}"}
        return {"known": False, "basis": "whether other work shares this event loop is not in the code: asked"}
    own = own_limit(s)
    if own:
        return {"known": True, "basis": f"{own[1]}; the request that made the call waits until then"}
    return {"known": True, "basis": "nothing bounds the wait: the request or job that made the call waits with it"}


def classify(sites: list[dict], max_hops: int = 3, root=None) -> tuple[list[dict], dict]:
    """(candidates, counts{sites, set_aside{reason: n}, by_scenario{...}})."""
    cands, aside = [], Counter()
    for s in sites:
        why = set_aside(s, root)
        if why:
            aside[f"{s.get('scenario')}: {why}"] += 1
            continue
        g = gate(s, max_hops)
        if not g.get("known") and s.get("scenario") == "client_per_call" and s.get("unlisted"):
            lr = long_running(root, s.get("origins"))
            if lr:
                g = {**g, "long_running": lr, "basis": f"reached from the long-running program at {lr}; how often it runs there is not in the code"}
        cands.append({"id": s["id"], "scenario": s["scenario"], "call": s.get("call"), "runtime": s.get("runtime"),
                      "language": s.get("language"), "lib": s.get("lib") or "", "verb": s.get("verb") or "", "kwargs": s.get("kwargs") or {},
                      "dynamic": s.get("dynamic") or [], "code": s.get("code") or "", "function": s.get("function") or "",
                      "in_async": s.get("in_async"), "loop": s.get("loop") or "", "implicit": bool(s.get("implicit")),
                      "sleep_s": s.get("sleep_s"), "iterations": s.get("iterations"), "keylen": s.get("keylen"), "digest": s.get("digest"),
                      "via": s.get("via") or "", "service": s.get("service"), "replay": replayable(s), "gate": g, "ask": not g.get("known"),
                      **{k: s.get(k) for k in ("sdk", "mode", "batch", "independent", "dependent_why", "items_code", "items_from", "loop_line", "on_purpose",
                                               "purpose_note", "replay_as", "helper", "stream", "reached", "also", "unlisted") if s.get(k) is not None},
                      "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol") or ""})
    counts = {"sites": len(sites), "set_aside": dict(aside.most_common()), "candidates": len(cands),
              "by_scenario": dict(Counter(s.get("scenario") for s in sites)),
              "candidates_by_scenario": dict(Counter(c["scenario"] for c in cands))}
    return cands, counts
