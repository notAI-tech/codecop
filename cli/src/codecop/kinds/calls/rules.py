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
SDK_AS_HTTPX = {c for (rt, c), v in REPLAY_CLIENT.items() if rt == "python" and c.split(".")[0] in ("openai", "anthropic")}
# a pool or engine per call: one new database connection per call, measured in the PostgreSQL sandbox (dbconn's)
DB_POOL_CALLS = {"sqlalchemy.create_engine", "sqlalchemy.ext.asyncio.create_async_engine", "asyncpg.create_pool",
                 "psycopg_pool.ConnectionPool", "psycopg_pool.AsyncConnectionPool"}
LOOP_REPLAY = {"python": {"httpx", "aiohttp", "requests", "openai", "anthropic"}, "node": {"fetch", "axios"}}
REPLAY_BLOCK = {("python", c) for c in ("time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call", "subprocess.check_call",
                                        "subprocess.check_output", "os.system")} | {("node", c) for c in ("execSync", "execFileSync", "spawnSync",
                                                                                                          "pbkdf2Sync", "scryptSync")} | \
    {("rust", "std::thread::sleep"), ("rust", "std::process::Command.output"), ("java", "Thread.sleep")}
REPLAY_HANG = {"python": {"urllib.request.urlopen"}, "node": {"fetch", "http.get", "http.request", "https.get", "https.request", "axios"},
               "rust": {"reqwest::Client", "reqwest::get"}, "java": {"HttpRequest.newBuilder", "HttpURLConnection"},
               "go": {"http.Get", "http.Post", "http.Head", "http.PostForm", "http.DefaultClient.Do", "http.DefaultClient.Get",
                      "http.DefaultClient.Post", "http.DefaultClient.Head", "http.DefaultClient.PostForm", "http.Client{}"}}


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
        return (rt, call) in REPLAY_BLOCK or (rt == "python" and call.split(".")[0] in ("requests", "httpx")) or \
            (rt == "java" and call.startswith("blocking I/O"))
    if sc == "no_timeout":
        return call in REPLAY_HANG.get(rt, set()) or (rt == "python" and call.startswith("requests."))
    return False


def set_aside(s: dict, root=None) -> str:
    """Why a site is not a candidate ('' when it is one). `root`: the repository, for the client-code rules that read a
    file's head, the ignore files and the nearest package.json (clientcode.py)."""
    if s.get("is_test") or s.get("role") == "test":
        return "test code"
    if s.get("role") in SET_ASIDE_ROLES:
        return f"not on a server or job path ({s['role']})"
    if ONE_OFF_PATH.search(s.get("file") or ""):
        return "script, migration, example or tool path"
    if TEST_DOUBLE.search(s.get("file") or "") or re.search(r"(?i)(^|_)(mock|fake|stub)s?(_|$)|Mock|Fake|Stub", s.get("function") or ""):
        return "test support code (fixtures, mocks, test harnesses)"
    client = clientcode.reason(root, s.get("file") or "")
    if client:                    # built output, a static file, a client app: never a server's worker
        return client
    if s.get("browser"):          # a front-end tree: an entry point traced into it is a guess across the network
        return "browser code"
    kinds = {(o or {}).get("kind") for o in s.get("origins") or []}
    if s.get("runtime") == "node" and not (kinds & REPEAT_ENTRY) and not NODE_SERVER_PATH.search(s.get("file") or ""):
        # JS/TS runs in browsers as often as on servers: without a traced server entry or a server path it is not judged
        return "not shown to run on a server (no server entry point traced)"
    # reached only from programs: a command-line tool's code is a one-off; a service's `main` (role app) is not decided
    if kinds and kinds <= {"cli", "test"} or (kinds and kinds <= {"main", "cli", "test"} and s.get("role") != "app"):
        return "reached only from a program's start (main or a CLI command)"
    if not s.get("in_function", bool(s.get("function"))) and s.get("scenario") != "client_per_call" and s.get("call") != "http.Client{}":
        return "runs once at import"
    if s.get("aside"):
        return s["aside"]
    return ""


def _entry_words(o: dict) -> str:
    return f"{o.get('kind')} entry {o.get('name') or ''} at {o.get('file')}:{o.get('line')}".replace("  ", " ")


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
            return {"known": True, "repeat": True, "basis": "built inside a loop over items in the same function"}
        # a per-item loop of the caller counts when it is near (the setting `max_loop_hops`), traced without a guess and
        # not in a script: a loop six calls up in a helper script says nothing about the service
        if loop.get("kind") in ("per-item", "chunk") and s.get("loop") != "retry" and int(loop.get("hop") or 0) <= max_hops \
                and loop.get("verified", True) and not ONE_OFF_PATH.search(str(loop.get("file") or "")):
            return {"known": True, "repeat": True, "basis": f"called from a per-item loop at {loop.get('file')}:{loop.get('line')}"
                    + (f" ({loop.get('hop')} calls up)" if loop.get("hop") else "")}
        hit = next((o for o in origins if o.get("kind") in REPEAT_ENTRY and o.get("verified", True)), None)
        if hit:
            return {"known": True, "repeat": True, "basis": f"runs on every call of the {_entry_words(hit)}"}
        return {"known": False, "basis": "how often the function runs is not in the code: asked"}
    if sc == "blocking_in_async":
        if s.get("pool") == "common":
            return {"known": True, "shared": True, "basis": "CompletableFuture without an executor runs on the JVM's common pool, "
                                                            "shared by every such task and parallel stream in the process"}
        hit = next((o for o in origins if o.get("kind") in SHARED_LOOP_ENTRY and o.get("verified", True)), None)
        if hit:
            return {"known": True, "shared": True, "basis": f"the event loop serves the {_entry_words(hit)}"}
        return {"known": False, "basis": "whether other work shares this event loop is not in the code: asked"}
    return {"known": True, "basis": "a call that can wait forever holds its worker; frequency does not change that"}


def classify(sites: list[dict], max_hops: int = 3, root=None) -> tuple[list[dict], dict]:
    """(candidates, counts{sites, set_aside{reason: n}, by_scenario{...}})."""
    cands, aside = [], Counter()
    for s in sites:
        why = set_aside(s, root)
        if why:
            aside[f"{s.get('scenario')}: {why}"] += 1
            continue
        g = gate(s, max_hops)
        cands.append({"id": s["id"], "scenario": s["scenario"], "call": s.get("call"), "runtime": s.get("runtime"),
                      "language": s.get("language"), "lib": s.get("lib") or "", "verb": s.get("verb") or "", "kwargs": s.get("kwargs") or {},
                      "dynamic": s.get("dynamic") or [], "code": s.get("code") or "", "function": s.get("function") or "",
                      "in_async": s.get("in_async"), "loop": s.get("loop") or "", "implicit": bool(s.get("implicit")),
                      "sleep_s": s.get("sleep_s"), "iterations": s.get("iterations"), "keylen": s.get("keylen"), "digest": s.get("digest"),
                      "via": s.get("via") or "", "service": s.get("service"), "replay": replayable(s), "gate": g, "ask": not g.get("known"),
                      **{k: s.get(k) for k in ("sdk", "mode", "batch", "independent", "dependent_why", "items_code", "loop_line", "on_purpose",
                                               "purpose_note") if s.get(k) is not None},
                      "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol") or ""})
    counts = {"sites": len(sites), "set_aside": dict(aside.most_common()), "candidates": len(cands),
              "by_scenario": dict(Counter(s.get("scenario") for s in sites)),
              "candidates_by_scenario": dict(Counter(c["scenario"] for c in cands))}
    return cands, counts
