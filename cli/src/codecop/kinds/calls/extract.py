"""Discovery of outbound call shapes, per language (text and syntax only; nothing is imported or run).

Three scenarios:

- `client_per_call`: a network client (HTTP client or session, connection pool, transport, Redis or database client)
  built inside a function, so every call of that function builds it again; and, in Python, `requests.<verb>()` inside a
  per-item loop (each call is a new session and a new connection).
- `blocking_in_async`: a blocking call (sleep, synchronous HTTP, a child process, a synchronous key derivation) inside an
  async function, where it stops the event loop for every other task.
- `no_timeout`: an outbound HTTP call that can wait forever (requests and urllib without `timeout`, Go's default client
  or a client without `Timeout`, Node `fetch` without an abort signal, `http.request` without `timeout`).

Each site carries the facts the rules need: the canonical call (`httpx.AsyncClient`), the runtime that replays it, the
literal keyword arguments (only literals are replayed), and static set-asides found in the code itself (`aside`: built
on the object or behind a guard, a factory, a start-up function, a retry loop, a timeout set process-wide, ...).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ...discover.base import read_text
from .. import clientcode
from ..regex.extract import _ancestors, _line, _t, _walk, browser_path, parser, vendored
from . import guards

HTTP_VERBS = {"get", "post", "put", "delete", "patch", "head", "options", "request"}
# Python client constructors: canonical name -> (library, replayable on the stand-in)
PY_CLIENTS = {
    "httpx.Client": ("httpx", True), "httpx.AsyncClient": ("httpx", True), "aiohttp.ClientSession": ("aiohttp", True),
    "requests.Session": ("requests", True), "requests.session": ("requests", True),
    "redis.Redis": ("redis", True), "redis.StrictRedis": ("redis", True), "redis.from_url": ("redis", True),
    "redis.Redis.from_url": ("redis", True), "redis.asyncio.Redis": ("redis", False), "redis.asyncio.from_url": ("redis", False),
    "urllib3.PoolManager": ("urllib3", False), "boto3.client": ("boto3", False), "boto3.resource": ("boto3", False),
    "pymongo.MongoClient": ("pymongo", False), "motor.motor_asyncio.AsyncIOMotorClient": ("motor", False),
    "psycopg2.connect": ("psycopg2", False), "psycopg.connect": ("psycopg", False), "psycopg.AsyncConnection.connect": ("psycopg", False),
    "sqlalchemy.create_engine": ("sqlalchemy", False), "sqlalchemy.ext.asyncio.create_async_engine": ("sqlalchemy", False),
    "asyncpg.create_pool": ("asyncpg", False), "elasticsearch.Elasticsearch": ("elasticsearch", False),
    "elasticsearch.AsyncElasticsearch": ("elasticsearch", False), "clickhouse_connect.get_client": ("clickhouse_connect", False),
    # LLM SDK clients: each builds its own httpx connection pool (replayed as that httpx client: a lower bound)
    "openai.OpenAI": ("openai", True), "openai.AsyncOpenAI": ("openai", True), "openai.AzureOpenAI": ("openai", True),
    "openai.AsyncAzureOpenAI": ("openai", True), "anthropic.Anthropic": ("anthropic", True), "anthropic.AsyncAnthropic": ("anthropic", True),
    # a boto3 session per call: its client loads the service model again (build time, no network)
    "boto3.Session": ("boto3", True), "boto3.session.Session": ("boto3", True),
    # pools: a new pool per call opens a new database connection per call (the dbconn kind's PostgreSQL sandbox measures it)
    "psycopg_pool.ConnectionPool": ("psycopg_pool", False), "psycopg_pool.AsyncConnectionPool": ("psycopg_pool", False),
}
# database pools and engines a call builds: measured as a connection per call in the PostgreSQL sandbox (dbconn)
DB_POOLS = {"sqlalchemy.create_engine", "sqlalchemy.ext.asyncio.create_async_engine", "asyncpg.create_pool",
            "psycopg_pool.ConnectionPool", "psycopg_pool.AsyncConnectionPool"}
DB_ONE_CONNECTION = {"psycopg2.connect", "psycopg.connect", "psycopg.AsyncConnection.connect"}
# keyword arguments that make a client per caller when they come from the function's parameters (a tenant's key or URL)
TENANT_KW = {"api_key", "base_url", "azure_endpoint", "api_version", "organization", "project", "default_headers", "aws_access_key_id",
             "aws_secret_access_key", "aws_session_token", "endpoint_url", "region_name", "url", "dsn", "host", "password",
             "profile_name", "auth_token", "token", "headers"}
# a comment that states the client is built per call on purpose (with a reason), or says so outright
PURPOSE = re.compile(r"(?i)\b(on purpose|deliberately|intentional(ly)?|by design)\b")
PER_CALL_WORDS = re.compile(r"(?i)\b(per[- ](request|call|tenant|user|task|job)|each (request|call|tenant|task)|every (request|call)|"
                            r"fresh (client|session|engine|pool)|new (client|session|engine|pool))\b")
WHY_WORDS = re.compile(r"(?i)\b(because|so that|avoid(s|ing)?|instead of|otherwise|would (break|leak|share)|not (thread|fork)[- ]safe|"
                       r"different (event )?loop|bound to)\b")
PY_BLOCKING = {"time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call", "subprocess.check_call",
               "subprocess.check_output", "os.system"} | {f"requests.{v}" for v in HTTP_VERBS} | \
              {f"httpx.{v}" for v in HTTP_VERBS - {"options"}} | {"httpx.stream"}
STARTUP_NAMES = re.compile(r"^(__init__|__aenter__|__enter__|__post_init__|setup|set_up|setUp|startup|on_startup|start_up|lifespan|"
                           r"init|init_app|initialize|initialise|create_app|make_app|build_app|main|run_main|cli|configure|bootstrap|"
                           r"app_lifespan|on_event|connect|open|start)$|(^|_)(lifespan|startup)$")
CACHE_DECORATORS = re.compile(r"(^|\.)(lru_cache|cache|cached|cached_property|cachedmethod|memoize|alru_cache|singleton)$")
SECRET_KW = {"password", "passwd", "dsn", "secret", "token", "api_key", "secret_key", "access_key", "private_key"}
PER_CALL_KW = {"cookies", "auth", "cert", "proxies", "proxy", "proxy_auth", "trust_env", "transport", "connector"}
RETRY_NAMES = re.compile(r"(?i)retr|attempt|tries|backoff|poll|page|cursor|offset|next_|token")


def _literal(node):
    """A Python literal value (numbers, strings, bools, None, flat lists and dicts of those), else raise ValueError."""
    v = ast.literal_eval(node)
    if isinstance(v, (int, float, str, bool, type(None))):
        return v
    if isinstance(v, (list, tuple, dict)) and len(repr(v)) < 400:
        return v
    raise ValueError("not a short literal")


class _Aliases:
    """Local names of imported modules and objects -> dotted canonical names."""

    def __init__(self, tree):
        # read once per parsed file: the kinds' passes build it for the same tree many times (never changed after)
        known = getattr(tree, "_codecop_aliases", None)
        if known is not None:
            self.names = known
            return
        self.names: dict[str, str] = {}
        try:
            tree._codecop_aliases = self.names
        except AttributeError:
            pass
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.asname:
                        self.names[a.asname] = a.name
                    else:
                        self.names[a.name.split(".")[0]] = a.name.split(".")[0]
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                for a in n.names:
                    self.names[a.asname or a.name] = f"{n.module}.{a.name}"

    def resolve(self, func) -> str:
        parts = []
        n = func
        while isinstance(n, ast.Attribute):
            parts.append(n.attr)
            n = n.value
        if not isinstance(n, ast.Name):
            return ""
        head = self.names.get(n.id)
        if head is None:
            return ""
        return ".".join([head] + list(reversed(parts)))


def _canon(name: str) -> str:
    """Normalise a resolved import path to the names the tables use (aiohttp.client.ClientSession -> aiohttp.ClientSession)."""
    name = re.sub(r"^redis\.client\.", "redis.", name)
    name = re.sub(r"^aiohttp\.client\.", "aiohttp.", name)
    name = re.sub(r"^httpx\._client\.", "httpx.", name)
    name = re.sub(r"^requests\.(sessions|api)\.", "requests.", name)
    name = re.sub(r"^sqlalchemy\.engine\.", "sqlalchemy.", name)
    name = re.sub(r"^openai\._client\.", "openai.", name)
    name = re.sub(r"^anthropic\._client\.", "anthropic.", name)
    return name


def _ends_on_success(stmts) -> bool:
    """A loop body whose every turn that does not raise leaves the loop: a `return` or `break` reached without a condition
    (directly, or in a `with` or `try` body). A failover or retry over endpoints, not one turn per item."""
    for st in stmts:
        if isinstance(st, (ast.Return, ast.Break)):
            return True
        if isinstance(st, (ast.With, ast.AsyncWith)) and _ends_on_success(st.body):
            return True
        if isinstance(st, ast.Try) and (_ends_on_success(st.body) or _ends_on_success(st.orelse)):
            return True
    return False


def _first_success(stmts) -> bool:
    """A body that returns a value from inside a `try` whose handlers swallow the error (no raise, no return): the first
    turn that succeeds ends the loop and a failure moves on to the next turn, a fallback chain over endpoints or models,
    not one turn per item."""
    for st in stmts:
        if isinstance(st, ast.Try) and st.handlers \
                and any(isinstance(n, ast.Return) and n.value is not None for b in st.body for n in ast.walk(b)) \
                and not any(isinstance(n, (ast.Raise, ast.Return)) for h in st.handlers for n in ast.walk(h)):
            return True
    return False


def _py_loop_kind(node) -> str:
    """'retry' for a while loop, a loop over range(retries) or one that sleeps or breaks on success; 'each' for a loop
    over a collection; 'comprehension'."""
    if isinstance(node, ast.While):
        return "retry"
    if isinstance(node, (ast.For, ast.AsyncFor)) and (_ends_on_success(node.body) or _first_success(node.body)):
        return "retry"
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        return "each"
    names = " ".join(n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)) + " " + ast.unparse(node.iter)[:120]
    if RETRY_NAMES.search(names):
        return "retry"
    it = node.iter
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and it.args and \
            all(isinstance(a, ast.Constant) for a in it.args) and max(int(a.value) for a in it.args if isinstance(a.value, int)) <= 5:
        return "retry"
    for b in ast.walk(node):
        if isinstance(b, ast.Call):
            f = ast.unparse(b.func)
            if f.endswith("sleep"):
                return "retry"
    return "each"


class _Trees:
    """The Python files of a run, parsed on first use: a file whose every result comes from the per-file cache is never
    parsed. `get` is None for a file that does not parse."""

    def __init__(self, texts: dict[str, str]):
        self.texts, self.trees = texts, {}

    def get(self, rel: str):
        if rel not in self.trees:
            try:
                self.trees[rel] = ast.parse(self.texts[rel]) if rel in self.texts else None
            except (SyntaxError, ValueError, RecursionError):
                self.trees[rel] = None
        return self.trees[rel]

    def with_aliases(self, rel: str):
        tree = self.get(rel)
        return tree, _Aliases(tree)


def python_sites(root: Path, files: list[str]) -> list[dict]:
    from ... import filecache
    out: list[dict] = []
    process_timeout = None          # socket.setdefaulttimeout anywhere: every requests/urllib call has a deadline
    adapters_with_timeout = None
    parsed, sources = [], []
    trees = _Trees({})
    for rel in files:
        src = read_text(root / rel)
        if src:
            sources.append((rel, src))
            trees.texts[rel] = src
        if not src or not any(k in src for k in ("requests", "httpx", "aiohttp", "redis", "urllib", "subprocess", "sleep", "boto3",
                                                   "psycopg", "create_engine", "Mongo", "asyncpg", "Elasticsearch", "os.system",
                                                   "clickhouse", "openai", "anthropic", "OpenAI", "Anthropic", "imaplib", "smtplib",
                                                   "to_thread", "run_in_executor", "await ")):
            if src and "setdefaulttimeout" in src:
                pass
            else:
                continue
        if not filecache.cached("calls.py.parses", rel, src, lambda rel=rel: trees.get(rel) is not None):
            continue
        if "setdefaulttimeout(" in src and process_timeout is None:
            for n in ast.walk(trees.get(rel)):
                if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("setdefaulttimeout") and n.args and \
                        not (isinstance(n.args[0], ast.Constant) and n.args[0].value is None):
                    process_timeout = f"{rel}:{n.lineno}"
                    break
        if "HTTPAdapter" in src and "timeout" in src and adapters_with_timeout is None:
            for n in ast.walk(trees.get(rel)):
                if isinstance(n, ast.ClassDef) and any("HTTPAdapter" in ast.unparse(b) for b in n.bases) and "timeout" in ast.unparse(n):
                    adapters_with_timeout = f"{rel}:{n.lineno}"
        parsed.append((rel, src))
    from .inloop import py_loop_sites
    from .onehop import py_onehop_sites
    from .syncinasync import py_sync_sites
    for rel, src in parsed:
        def one(rel=rel, src=src):
            """The sites read from this file alone (and the two repository-wide timeout settings, part of the key)."""
            tree = trees.get(rel)
            return [_py_file(rel, src, tree, process_timeout, adapters_with_timeout), py_loop_sites(rel, src, tree),
                    py_sync_sites(rel, src, tree, _Aliases(tree))]      # the last: a sync SDK or HTTP client's call inside async def
        got = filecache.cached("calls.py.file", rel, src, one, extra=[process_timeout, adapters_with_timeout])
        for part in got:
            out.extend(part)
    out.extend(py_onehop_sites(parsed, trees.with_aliases))        # a loop whose helper makes the call or opens the connection
    from .unlisted import py_unlisted_sites
    out.extend(py_unlisted_sites(sources, trees, {p for f in files for p in f.removesuffix(".py").split("/")[:2]}))
    from .sdkloop import py_sdk_loop_sites
    out.extend(py_sdk_loop_sites(sources, trees))     # a call per item on an external SDK object
    return out


def _py_file(rel: str, src: str, tree, process_timeout, adapters_with_timeout) -> list[dict]:
    al = _Aliases(tree)
    lines = src.splitlines()
    out: list[dict] = []
    parents: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parents[c] = p
    # module-level names bound to a requests.Session(): their verb calls are session calls
    module_sessions = set()
    for st in tree.body:
        if isinstance(st, ast.Assign) and isinstance(st.value, ast.Call) and _canon(al.resolve(st.value.func)) in ("requests.Session", "requests.session"):
            module_sessions |= {t.id for t in st.targets if isinstance(t, ast.Name)}

    def chain(n):
        p = parents.get(n)
        while p is not None:
            yield p
            p = parents.get(p)

    def func_of(n):
        """(innermost def, its qualified name, whether a lambda or nested sync def stands between)."""
        names, fn, through = [], None, False
        for a in chain(n):
            if isinstance(a, ast.Lambda) and fn is None:
                through = True
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if fn is None:
                    fn = a
                names.append(a.name)
            elif isinstance(a, ast.ClassDef):
                names.append(a.name)
        return fn, ".".join(reversed(names[:2])), through

    def text_of(n) -> str:
        ln = getattr(n, "lineno", 0)
        return lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""

    def loop_of(n, fn):
        for a in chain(n):
            if a is fn:
                return ""
            if isinstance(a, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                return _py_loop_kind(a)
        return ""

    def site(n, scenario, call, fn, sym, **kw):
        ln = n.lineno
        d = {"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
             "symbol": sym, "scenario": scenario, "call": call, "text": f"{scenario}:{call}:{text_of(n)}", "code": text_of(n),
             "in_async": isinstance(fn, ast.AsyncFunctionDef), "function": getattr(fn, "name", ""), "in_function": fn is not None}
        d.update(kw)
        out.append(d)

    sessions_by_fn: dict = {}
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = _canon(al.resolve(n.func))
        fn, sym, through = func_of(n)
        kws = {k.arg for k in n.keywords if k.arg}
        starstar = any(k.arg is None for k in n.keywords)
        # --- a session variable's verb call (s = requests.Session(); s.get(...)) --------------------------------------
        if not name and isinstance(n.func, ast.Attribute) and n.func.attr in HTTP_VERBS and isinstance(n.func.value, ast.Name):
            var = n.func.value.id
            if fn is not None and fn not in sessions_by_fn:
                sess = {}
                for a in ast.walk(fn):
                    if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call):
                        c = _canon(al.resolve(a.value.func))
                        if c in ("requests.Session", "requests.session", "httpx.Client"):
                            for t in a.targets:
                                if isinstance(t, ast.Name):
                                    sess[t.id] = c
                    if isinstance(a, ast.withitem) and isinstance(a.context_expr, ast.Call) and isinstance(a.optional_vars, ast.Name):
                        c = _canon(al.resolve(a.context_expr.func))
                        if c in ("requests.Session", "requests.session", "httpx.Client"):
                            sess[a.optional_vars.id] = c
                sessions_by_fn[fn] = sess
            kind = (sessions_by_fn.get(fn) or {}).get(var) or ("requests.Session" if var in module_sessions else None)
            if kind:
                verb = n.func.attr
                if kind.startswith("requests") and "timeout" not in kws:
                    aside = "keyword arguments passed through (may carry a timeout)" if starstar else \
                        f"a process-wide socket timeout is set at {process_timeout}" if process_timeout else \
                        f"a session adapter with a timeout is defined at {adapters_with_timeout}" if adapters_with_timeout else \
                        _py_caller_timeout(n, fn, chain, src)
                    site(n, "no_timeout", f"requests.{verb}", fn, sym, lib="requests", verb=verb, aside=aside, via="session")
                if fn is not None and isinstance(fn, ast.AsyncFunctionDef) and not through:
                    site(n, "blocking_in_async", f"{'requests' if kind.startswith('requests') else 'httpx'}.{verb}", fn, sym,
                         lib=kind.split(".")[0], verb=verb, aside="", via="session")
            continue
        if not name:
            continue
        # --- client per call -------------------------------------------------------------------------------------------
        if name in PY_CLIENTS and fn is not None:
            lib, replay = PY_CLIENTS[name]
            literal, dynamic = {}, []
            for k in n.keywords:
                if not k.arg:
                    dynamic.append("**")
                    continue
                if k.arg.lower() in SECRET_KW:
                    continue        # a credential literal (a test password) is never kept: upload refuses the key
                try:
                    literal[k.arg] = _literal(k.value)
                except (ValueError, SyntaxError, TypeError, RecursionError):
                    dynamic.append(k.arg)
            aside = _py_client_aside(n, fn, parents, chain, al)
            # a connector or transport built inline from literals (`connector=aiohttp.TCPConnector(ssl=False)`) is the same
            # every call: a pool built per call too, not a per-call setting
            inline = {k.arg for k in n.keywords if k.arg in ("connector", "transport") and isinstance(k.value, ast.Call)
                      and all(isinstance(x, ast.Constant) for x in list(k.value.args) + [kw.value for kw in k.value.keywords])}
            if not aside and (set(dynamic) - inline) & PER_CALL_KW:
                aside = f"built with per-call {', '.join(sorted((set(dynamic) - inline) & PER_CALL_KW))}"
            shared = next((k.arg for k in n.keywords if k.arg in ("connection_pool", "http_client", "pool", "session")
                           and isinstance(k.value, (ast.Name, ast.Attribute))), None)
            if not aside and shared:
                aside = f"wraps a shared pool or client passed in ({shared}=): its connections are reused"
            if not aside:
                aside = _py_tenant_aside(n, fn, name)
            if not aside:
                aside = _py_task_aside(src, name)
            if not aside and lib in ("httpx", "aiohttp", "requests"):
                aside = _py_caller_url_aside(n, fn, parents)
            purpose = "" if aside else _py_purpose(lines, n)
            service = n.args[0].value if n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) else \
                next((k.value.value for k in n.keywords if k.arg == "service_name" and isinstance(k.value, ast.Constant)), None)
            if name == "boto3.client":
                replay = service == "s3"        # the stand-in answers S3 object reads; other services are not stood in for
            site(n, "client_per_call", name, fn, sym, lib=lib, replay=replay, kwargs=literal, dynamic=dynamic, aside=aside,
                 loop=loop_of(n, fn), service=service, on_purpose=purpose)
            continue
        # --- requests.<verb> in a per-item loop: a new session and connection per item ----------------------------------
        if name.startswith("requests.") and name.split(".")[-1] in HTTP_VERBS and fn is not None:
            loop = loop_of(n, fn)
            if loop:
                site(n, "client_per_call", name, fn, sym, lib="requests", replay=True, kwargs={}, dynamic=[], loop=loop,
                     aside="a retry, poll or pagination loop" if loop == "retry" else "", verb=name.split(".")[-1], implicit=True)
        # --- no timeout --------------------------------------------------------------------------------------------------
        if (name.startswith("requests.") and name.split(".")[-1] in HTTP_VERBS) or name == "urllib.request.urlopen":
            has = "timeout" in kws or (name == "urllib.request.urlopen" and len(n.args) >= 3)
            if not has:
                aside = "keyword arguments passed through (may carry a timeout)" if starstar else \
                    f"a process-wide socket timeout is set at {process_timeout}" if process_timeout else \
                    _py_caller_timeout(n, fn, chain, src)
                site(n, "no_timeout", name, fn, sym, lib="requests" if name.startswith("requests") else "", verb=name.split(".")[-1],
                     aside=aside, via="module", stream=bool(guards.PY_STREAM.search(ast.unparse(fn) if fn is not None else text_of(n))))
        # --- blocking in async -------------------------------------------------------------------------------------------
        if name in PY_BLOCKING and fn is not None and isinstance(fn, ast.AsyncFunctionDef):
            aside = ""
            if through:
                aside = "inside a lambda (run elsewhere)"
            elif name == "time.sleep" and n.args and isinstance(n.args[0], ast.Constant) and not n.args[0].value:
                aside = "sleep(0)"
            sleep_s = None
            if name == "time.sleep" and n.args:
                try:
                    sleep_s = float(_literal(n.args[0]))
                except (ValueError, TypeError, SyntaxError):
                    sleep_s = None
            site(n, "blocking_in_async", name, fn, sym, lib=name.split(".")[0] if name.split(".")[0] in ("requests", "httpx") else "",
                 verb=name.split(".")[-1], aside=aside, sleep_s=sleep_s)
    return out


def _py_caller_timeout(n, fn, chain, src: str) -> str:
    """A blocking call whose wait the caller bounds: it runs in a thread (or an executor) awaited under `asyncio.wait_for`,
    written around the call or around the function that makes it (same file)."""
    for a in chain(n):
        if isinstance(a, ast.Call) and ast.unparse(a.func).split(".")[-1] == "wait_for":
            return "the caller bounds the wait (asyncio.wait_for)"
    name = getattr(fn, "name", "")
    if name and re.search(rf"\bwait_for\(\s*(?:\w+\.)*(?:to_thread|run_in_executor)\(\s*(?:None\s*,\s*)?(?:\w+\.)*{re.escape(name)}\b", src):
        return f"the caller bounds the wait (asyncio.wait_for around {name})"
    return ""


def _py_tenant_aside(n, fn, name: str) -> str:
    """Why a client built per call is so on purpose by its arguments: an SQLite file (no server connection to reuse), one
    connection (the dbconn kind's connection per task), or a key, URL or credential taken from the function's parameters
    (a client per tenant or per caller)."""
    if name in DB_POOLS or name in DB_ONE_CONNECTION:
        first = ast.unparse(n.args[0]) if n.args else next((ast.unparse(k.value) for k in n.keywords if k.arg in ("url", "dsn")), "")
        if re.search(r"(?i)sqlite", first):
            return "an SQLite database file: no server connection to reuse"
    if name in DB_ONE_CONNECTION:
        return "one connection, not a pool (the dbconn kind's connection per task)"
    if name in DB_POOLS:
        var = next((t.id for a in ast.walk(fn) if isinstance(a, ast.Assign) and a.value is n for t in a.targets if isinstance(t, ast.Name)), "")
        if var and any(isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute) and a.func.attr == "dispose"
                       and isinstance(a.func.value, ast.Name) and a.func.value.id == var for a in ast.walk(fn)):
            return "built and disposed in the same function: a short-lived engine with its own lifetime, not one to share"
    own = sorted({k.arg for k in n.keywords if k.arg in TENANT_KW and any(
        isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "self" for x in ast.walk(k.value))})
    if own:
        return f"built from the object's own settings ({', '.join(own)}): one process-wide client would mix them"
    params = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs if a.arg not in ("self", "cls")}
    if fn.args.vararg:
        params.add(fn.args.vararg.arg)
    if not params:
        return ""
    used = [k.arg for k in n.keywords if k.arg in TENANT_KW and any(isinstance(x, ast.Name) and x.id in params for x in ast.walk(k.value))]
    if not used and n.args and (name in DB_POOLS or name.startswith("redis.")) and \
            any(isinstance(x, ast.Name) and x.id in params for x in ast.walk(n.args[0])):
        used = ["url"]
    return f"built per caller: its {', '.join(sorted(set(used)))} come from the function's parameters (a tenant's or caller's)" if used else ""


URL_PARAM = re.compile(r"(?i)(^|_)(url|uri|link|href)s?($|_)")
URL_SECOND = {"request", "stream", "build_request"}        # (method, url, ...)


def _py_caller_url_aside(n, fn, parents) -> str:
    """A fetcher of the caller's URL: the client has no base URL and every request it sends goes to a URL that is the
    function's own parameter (named as one), or a value made from it without any text of this code (parsed, validated,
    rebuilt). Each call may go to another host, so one shared client is not shown to reuse a connection."""
    if any(k.arg == "base_url" for k in n.keywords):
        return ""
    p = parents.get(n)
    while isinstance(p, ast.Await):
        p = parents.get(p)
    var = p.optional_vars.id if isinstance(p, ast.withitem) and isinstance(p.optional_vars, ast.Name) else \
        p.targets[0].id if isinstance(p, ast.Assign) and len(p.targets) == 1 and isinstance(p.targets[0], ast.Name) else ""
    given = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs if URL_PARAM.search(a.arg)}
    if not var or not given:
        return ""

    def from_url(e) -> bool:
        names = {x.id for x in ast.walk(e) if isinstance(x, ast.Name)}
        text = any(isinstance(x, ast.JoinedStr) or (isinstance(x, ast.Constant) and isinstance(x.value, str)) for x in ast.walk(e))
        return bool(names & given) and not text

    for _ in range(3):          # a value made from the URL is the URL still: parsed, validated, the loop's turn
        for a in ast.walk(fn):
            if isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None and from_url(a.value):
                for t in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                    given |= {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
            elif isinstance(a, (ast.For, ast.AsyncFor)) and from_url(a.iter):
                given |= {x.id for x in ast.walk(a.target) if isinstance(x, ast.Name)}
    urls = []
    for a in ast.walk(fn):
        if isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute) and isinstance(a.func.value, ast.Name) and a.func.value.id == var \
                and (a.func.attr in HTTP_VERBS or a.func.attr in URL_SECOND):
            i = 1 if a.func.attr in URL_SECOND else 0
            urls.append(next((k.value for k in a.keywords if k.arg == "url"), a.args[i] if len(a.args) > i else None))
    if urls and all(u is not None and from_url(u) for u in urls):
        return "a fetcher of the caller's URL (another host each call): one shared client is not shown to reuse a connection"
    return ""


ASYNC_BOUND = {"httpx.AsyncClient", "aiohttp.ClientSession", "openai.AsyncOpenAI", "openai.AsyncAzureOpenAI", "anthropic.AsyncAnthropic",
               "sqlalchemy.ext.asyncio.create_async_engine", "asyncpg.create_pool", "psycopg_pool.AsyncConnectionPool", "redis.asyncio.Redis",
               "redis.asyncio.from_url"}


def _py_task_aside(src: str, name: str) -> str:
    """A client one process or one event loop cannot keep: an async client (bound to the loop that made it) in a file that
    starts an event loop per task, or a database pool in a file that runs a process per task (the dbconn kind's pool guard)."""
    from ..dbconn import LOOP_PER_TASK, PROCESS_PER_TASK
    if name in ASYNC_BOUND and LOOP_PER_TASK.search(src):
        return "each task runs its own event loop (asyncio.run): an async client stays bound to the loop that made it"
    if name in DB_POOLS and PROCESS_PER_TASK.search(src):
        return "each task runs in its own process: a pool would not outlive the task"
    return ""


def _py_purpose(lines: list[str], n) -> str:
    """The comment, on the line or up to three lines above, that states the client is built per call on purpose."""
    lo, hi = max(0, n.lineno - 4), min(len(lines), n.lineno)
    for ln in lines[lo:hi]:
        i = ln.find("#")
        if i < 0:
            continue
        c = ln[i + 1:].strip()
        if PURPOSE.search(c) or (PER_CALL_WORDS.search(c) and WHY_WORDS.search(c)):
            return c[:200]
    return ""


def _py_client_aside(n, fn, parents, chain, al) -> str:
    """Why a client built inside a function is still built once (or is not this function's to reuse): kept on the object
    or the module, returned or yielded by a factory, behind a guard, in a start-up or cached function."""
    if STARTUP_NAMES.search(fn.name or ""):
        return f"built in a start-up function ({fn.name})"
    for d in fn.decorator_list:
        if CACHE_DECORATORS.search(ast.unparse(d).split("(")[0]):
            return "built in a cached function"
    p = parents.get(n)
    while isinstance(p, (ast.Await, ast.Tuple, ast.List, ast.Starred, ast.IfExp)):
        p = parents.get(p)
    target = None
    if isinstance(p, (ast.Assign, ast.AnnAssign)):
        tgts = p.targets if isinstance(p, ast.Assign) else [p.target]
        for t in tgts:
            if isinstance(t, ast.Attribute):
                return "kept on the object (built once per object)"
            if isinstance(t, ast.Subscript):
                return "kept in a table (built once per key)"
            if isinstance(t, ast.Name):
                target = t.id
        if target and any(isinstance(g, ast.Global) and target in g.names for g in ast.walk(fn)):
            return "kept in a module global"
    if isinstance(p, (ast.Return, ast.Yield, ast.YieldFrom)):
        return "a factory: its callers decide how often it is built"
    if isinstance(p, ast.withitem):
        w = parents.get(p)
        if w is not None and any(isinstance(b, (ast.Yield, ast.YieldFrom)) for b in ast.walk(w)):
            return "a factory: its callers decide how often it is built"
    if target:
        # `return client` later in the function, or a value wrapping it (`return sessionmaker(engine)`): a factory
        for a in ast.walk(fn):
            if isinstance(a, (ast.Return, ast.Yield)) and a.value is not None and \
                    any(isinstance(x, ast.Name) and x.id == target for x in ast.walk(a.value)) and \
                    not any(isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == target for x in ast.walk(a.value)):
                return "a factory: its callers decide how often it is built"
    for st in fn.body:          # `if cached: return cached` before the client: it is built only on a cache miss
        if getattr(st, "lineno", 10 ** 9) >= n.lineno:
            break
        if isinstance(st, ast.If) and re.search(r"(?i)cache", ast.unparse(st.test)) and any(isinstance(b, ast.Return) for b in st.body):
            return "built only on a cache miss"
    for a in chain(n):
        if a is fn:
            break
        if isinstance(a, ast.If):
            test = ast.unparse(a.test)
            if re.search(r"\bis None\b|\bnot\s+[\w.]+$|^not\s|\bnot in\b|_client|_session|_pool|_conn", test):     # `if key not in cache:` too
                return "built once behind a guard"
    return ""


# --- TypeScript / JavaScript ------------------------------------------------------------------------------------------------

TS_CLIENTS = {  # (module, exported name) -> (canonical, replayable on the stand-in)
    ("https", "Agent"): ("https.Agent", True), ("http", "Agent"): ("http.Agent", True),
    ("node:https", "Agent"): ("https.Agent", True), ("node:http", "Agent"): ("http.Agent", True),
    ("undici", "Agent"): ("undici.Agent", False), ("undici", "Pool"): ("undici.Pool", False),
    ("@prisma/client", "PrismaClient"): ("PrismaClient", False), ("ioredis", "default"): ("ioredis", True),
    ("ioredis", "Redis"): ("ioredis", True), ("redis", "createClient"): ("redis.createClient", False),
    ("pg", "Pool"): ("pg.Pool", False), ("pg", "Client"): ("pg.Client", False), ("mongodb", "MongoClient"): ("MongoClient", False),
    ("axios", "create"): ("axios.create", True),
}
# a front-end tree (its `api/` folder is the browser's client of the server, not the server), unless a server file
BROWSER_TREE = re.compile(r"(^|/)(frontend|front-end|web-ui|webui|webapp|client|ui|dashboard|extension|chrome-extension|renderer|templates|static|public|assets|apis)/|(^|/)src/lib/", re.I)
SERVER_FILE = re.compile(r"(^|/)(pages/api|app/api|server|backend|workers?)/|(^|/)route\.[jt]s$|\.server\.[jt]sx?$|"
                         r"(^|/)(middleware|server)\.[jt]s$", re.I)
TS_BLOCKING = {("child_process", "execSync"), ("child_process", "execFileSync"), ("child_process", "spawnSync"),
               ("crypto", "pbkdf2Sync"), ("crypto", "scryptSync")}


def _ts_imports(tree) -> dict[str, tuple[str, str]]:
    """Local name -> (module, exported name; 'default' / '*' for a default or namespace import)."""
    out: dict[str, tuple[str, str]] = {}
    for n in _walk(tree.root_node):
        if n.type == "import_statement":
            src = n.child_by_field_name("source")
            mod = _t(src).strip("'\"`") if src is not None else ""
            for c in _walk(n):
                if c.type == "import_specifier":
                    nm, al = c.child_by_field_name("name"), c.child_by_field_name("alias")
                    out[_t(al or nm)] = (mod, _t(nm))
                elif c.type == "namespace_import":
                    ids = [x for x in c.named_children if x.type == "identifier"]
                    if ids:
                        out[_t(ids[-1])] = (mod, "*")
                elif c.type == "import_clause":
                    for x in c.named_children:
                        if x.type == "identifier":
                            out[_t(x)] = (mod, "default")
        elif n.type == "variable_declarator":
            v = n.child_by_field_name("value")
            if v is not None and v.type == "call_expression" and _t(v.child_by_field_name("function")) == "require":
                args = v.child_by_field_name("arguments")
                mod = _t(args.named_children[0]).strip("'\"`") if args is not None and args.named_children else ""
                nm = n.child_by_field_name("name")
                if nm is not None and nm.type == "identifier":
                    out[_t(nm)] = (mod, "*")
                elif nm is not None and nm.type == "object_pattern":
                    for c in nm.named_children:
                        if c.type == "shorthand_property_identifier_pattern":
                            out[_t(c)] = (mod, _t(c))
                        elif c.type == "pair_pattern":
                            out[_t(c.child_by_field_name("value"))] = (mod, _t(c.child_by_field_name("key")))
    return out


def _ts_resolve(node, imports) -> tuple[str, str] | None:
    """(module, name) a callee or constructor expression refers to: `Agent` imported from https, `https.Agent`,
    `cp.execSync` with cp = require('child_process')."""
    if node is None:
        return None
    if node.type == "identifier":
        return imports.get(_t(node))
    if node.type == "member_expression":
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        if obj is not None and obj.type == "identifier":
            got = imports.get(_t(obj))
            if got and got[1] in ("*", "default"):
                return got[0], _t(prop)
            if _t(obj) in ("http", "https", "crypto", "child_process") and not got:
                return _t(obj), _t(prop)
    return None


def _ts_fn(n):
    names, fn = [], None
    for a in _ancestors(n):
        if a.type in ("function_declaration", "method_definition", "function_expression", "arrow_function", "function",
                      "generator_function_declaration"):
            if fn is None:
                fn = a
            nm = a.child_by_field_name("name")
            if nm is not None:
                names.append(_t(nm))
            elif a.parent is not None and a.parent.type == "variable_declarator":
                names.append(_t(a.parent.child_by_field_name("name")))
        if a.type in ("class_declaration", "class"):
            nm = a.child_by_field_name("name")
            if nm is not None:
                names.append(_t(nm))
    return fn, ".".join(reversed(names[:2]))


def _ts_async(fn) -> bool:
    return fn is not None and any(c.type == "async" for c in fn.children)


def _ts_name(fn) -> str:
    if fn is None:
        return ""
    nm = fn.child_by_field_name("name")
    if nm is not None:
        return _t(nm)
    if fn.parent is not None and fn.parent.type == "variable_declarator":
        return _t(fn.parent.child_by_field_name("name"))
    return ""


TS_TIMEOUT_WRAPPER = re.compile(r"(?i)(^|\.)\w*timeout\w*$")


def _ts_caller_timeout(n, fn, src: str) -> str:
    """A call whose wait the caller bounds: it is an argument of a timeout wrapper (`withTimeout(fetch(...), ms)`, `pTimeout`,
    a `Promise.race` against a timer), or the function that makes it is called that way in the same file."""
    for a in _ancestors(n):
        if fn is not None and a.id == fn.id:
            break
        if a.type == "call_expression":
            callee = _t(a.child_by_field_name("function"))
            if TS_TIMEOUT_WRAPPER.search(callee) or (callee == "Promise.race" and re.search(r"(?i)timeout", _t(a))):
                return f"the caller bounds the wait ({callee})"
    name = _ts_name(fn)
    if not name or name == "constructor":
        return ""
    m = re.search(rf"\b(\w*[tT]imeout\w*)\s*(?:<[^;(){{}}]*>)?\s*\(\s*(?:await\s+)?(?:this\.)?{re.escape(name)}\s*\(", src)
    if m and m.group(1) != name:
        return f"the caller bounds the wait ({m.group(1)} around {name}, line {src.count(chr(10), 0, m.start()) + 1})"
    m = re.search(rf"\bPromise\.race\(\s*\[\s*(?:await\s+)?(?:this\.)?{re.escape(name)}\s*\([^\]]*?(?:[tT]imeout|setTimeout)", src, re.S)
    if m:
        return f"the caller bounds the wait (Promise.race against a timer around {name}, line {src.count(chr(10), 0, m.start()) + 1})"
    return ""


def _ts_client_aside(n, fn) -> str:
    name = _ts_name(fn)
    if name == "constructor" or STARTUP_NAMES.search(name):
        return f"built in a start-up function ({name})"
    p = n.parent
    while p is not None and p.type in ("await_expression", "parenthesized_expression", "as_expression", "non_null_expression", "ternary_expression"):
        p = p.parent
    if p is not None and p.type == "assignment_expression":
        left = p.child_by_field_name("left")
        if left is not None and left.type in ("member_expression", "subscript_expression"):
            return "kept on the object (built once per object)"
        if left is not None and left.type == "identifier":
            return "kept in a module variable (built once)"
    if p is not None and p.type in ("return_statement", "arrow_function"):
        return "a factory: its callers decide how often it is built"
    if p is not None and p.type == "variable_declarator":
        var = _t(p.child_by_field_name("name"))
        body = fn.child_by_field_name("body") if fn is not None else None
        if body is not None and re.search(rf"\breturn\s+{re.escape(var)}\b", _t(body)):
            return "a factory: its callers decide how often it is built"
    for a in _ancestors(n):
        if a == fn:
            break
        if a.type == "if_statement":
            cond = _t(a.child_by_field_name("condition"))
            if re.search(r"!\s*[\w.]+|=== ?(null|undefined)|== ?null", cond):
                return "built once behind a guard"
    return ""


def ts_sites(root: Path, files: list[str]) -> list[dict]:
    out: list[dict] = []
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel:
            continue
        src = read_text(root / rel)
        if not src or not (re.search(r"Agent|PrismaClient|Redis|createClient|Pool|MongoClient|axios|fetch\(|Sync\(|\.request\(|\.get\(", src)
                           or ("await " in src and re.search(r"\bfor\s*\(", src))):      # an awaited call in a loop (inloop_node.py)
            continue
        if vendored(rel, src):
            continue
        tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
        imports = _ts_imports(tree)
        browser = (browser_path(rel) or bool(re.match(r"\s*['\"]use client['\"]", src)) or bool(BROWSER_TREE.search(rel))) \
            and not SERVER_FILE.search(rel) or bool(clientcode.browser_source(src))
        lines = src.splitlines()
        from .inloop import ts_loop_sites
        out.extend(ts_loop_sites(rel, src, tree, imports, browser))

        def site(n, scenario, call, fn, sym, **kw):
            ln = _line(n)
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            d = {"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "typescript", "runtime": "node", "symbol": sym,
                 "scenario": scenario, "call": call, "text": f"{scenario}:{call}:{code}", "code": code, "in_async": _ts_async(fn),
                 "function": _ts_name(fn) or (sym or "an inline handler" if fn is not None else ""), "browser": browser,
                 "in_function": fn is not None}
            d.update(kw)
            out.append(d)

        for n in _walk(tree.root_node):
            if n.type not in ("new_expression", "call_expression"):
                continue
            callee = n.child_by_field_name("constructor") or n.child_by_field_name("function")
            ref = _ts_resolve(callee, imports)
            fn, sym = _ts_fn(n)
            args = n.child_by_field_name("arguments")
            a = args.named_children if args is not None else []
            if ref is not None and fn is not None:
                mod = ref[0].replace("node:", "")
                key = (ref[0], ref[1]) if (ref[0], ref[1]) in TS_CLIENTS else (mod, ref[1])
                if ref[0] in ("ioredis",) and ref[1] in ("*", "default"):
                    key = ("ioredis", "default")
                if key in TS_CLIENTS and (n.type == "new_expression" or ref[1] in ("create", "createClient")):
                    canon, replay = TS_CLIENTS[key]
                    opts = {}
                    if a and a[0].type == "object":
                        for pr in a[0].named_children:
                            if pr.type == "pair":
                                v = pr.child_by_field_name("value")
                                if v is not None and v.type in ("number", "true", "false"):
                                    opts[_t(pr.child_by_field_name("key"))] = float(_t(v)) if v.type == "number" else v.type == "true"
                    deliberate = opts.get("keepAlive") is False or opts.get("maxCachedSessions") == 0
                    site(n, "client_per_call", canon, fn, sym, lib=canon.split(".")[0], replay=replay, kwargs=opts, dynamic=[],
                         aside="built not to reuse connections, on purpose (keepAlive false or maxCachedSessions 0)" if deliberate
                         else guards.ts_per_call_options(n, fn) or _ts_client_aside(n, fn), loop="")
                    continue
                if (mod, ref[1]) in TS_BLOCKING and _ts_async(fn):
                    extra = {}
                    if ref[1] == "pbkdf2Sync" and len(a) >= 4:
                        try:
                            extra = {"iterations": int(_t(a[2]).replace("_", "")), "keylen": int(_t(a[3]).replace("_", ""))}
                            if len(a) >= 5 and a[4].type == "string":
                                extra["digest"] = _t(a[4]).strip("'\"")
                        except ValueError:
                            extra = {}
                    site(n, "blocking_in_async", ref[1], fn, sym, lib="", aside="", **extra)
                    continue
                if mod == "axios" and ref[1] in HTTP_VERBS:
                    pos = {"get": 1, "delete": 1, "head": 1, "options": 1, "request": 0}.get(ref[1], 2)
                    cfg = a[pos] if len(a) > pos else None
                    has = cfg is not None and cfg.type == "object" and any(
                        pr.type == "pair" and _t(pr.child_by_field_name("key")) in ("timeout", "signal") for pr in cfg.named_children)
                    opaque = cfg is not None and (cfg.type != "object" or any(pr.type == "spread_element" for pr in cfg.named_children))
                    if not has:
                        site(n, "no_timeout", "axios", fn, sym, lib="axios",
                             aside="a default timeout is set in this file" if "defaults.timeout" in src
                             else "options built elsewhere" if opaque else _ts_caller_timeout(n, fn, src))
                    continue
                if mod in ("http", "https") and ref[1] in ("get", "request"):
                    has = any(pr.type == "pair" and _t(pr.child_by_field_name("key")) in ("timeout", "signal")
                              for x in a if x.type == "object" for pr in x.named_children)
                    opaque = any(x.type in ("identifier", "member_expression", "spread_element") for x in a[1:2]) and not \
                        any(x.type == "arrow_function" for x in a[1:2])
                    if not has:
                        site(n, "no_timeout", f"{mod}.{ref[1]}", fn, sym, lib="",
                             aside="options built elsewhere" if opaque else _ts_caller_timeout(n, fn, src))
                    continue
            if n.type == "call_expression" and callee is not None and callee.type == "identifier" and _t(callee) == "fetch" \
                    and "fetch" not in imports:
                has = any(pr.type in ("pair", "shorthand_property_identifier") and
                          (_t(pr.child_by_field_name("key")) if pr.type == "pair" else _t(pr)) == "signal"
                          for x in a[1:2] if x.type == "object" for pr in x.named_children)
                opaque = len(a) > 1 and (a[1].type != "object" or any(pr.type == "spread_element" for pr in a[1].named_children))
                if not has and not guards.ts_bound(n, "fetch", src) and not guards.bundled_asset(a):
                    site(n, "no_timeout", "fetch", fn, sym, lib="", aside="options built elsewhere" if opaque else _ts_caller_timeout(n, fn, src),
                         stream=guards.ts_stream(n, fn))
    callers = guards.Callers(root, files)
    for s in out:
        if s.get("scenario") == "no_timeout" and not s.get("aside") and not s.get("browser"):
            s["aside"] = callers.bounded(s.get("function") or "")
    return out


# --- Go ---------------------------------------------------------------------------------------------------------------------

GO_DEFAULT_CLIENT = {"http.Get", "http.Post", "http.Head", "http.PostForm", "http.DefaultClient.Do", "http.DefaultClient.Get",
                     "http.DefaultClient.Post", "http.DefaultClient.Head", "http.DefaultClient.PostForm"}
GO_OTHER_CLIENTS = {"redis.NewClient": "go-redis", "redis.NewClusterClient": "go-redis", "sql.Open": "database/sql",
                    "pgxpool.New": "pgx", "pgxpool.Connect": "pgx", "pgx.Connect": "pgx", "mongo.Connect": "mongo-driver",
                    "grpc.Dial": "grpc", "grpc.NewClient": "grpc", "grpc.DialContext": "grpc"}


def _go_fn(n):
    for a in _ancestors(n):
        if a.type in ("function_declaration", "method_declaration"):
            nm = a.child_by_field_name("name")
            return a, _t(nm)
        if a.type == "func_literal":
            continue
    return None, ""


def _go_aside_client(n, fn, name) -> str:
    if name in ("init", "main") or re.match(r"^(New|new|Make|make|Setup|setup|Init|init|Open|open|Connect|connect|Start|start)", name):
        return f"built in a constructor or start-up function ({name})"
    p = n.parent
    while p is not None and p.type in ("unary_expression", "parenthesized_expression", "expression_list", "literal_element",
                                       "keyed_element", "literal_value", "composite_literal"):
        if p.type == "composite_literal" and p != n and _t(p.child_by_field_name("type")) != "http.Client":
            return "part of a larger value (its owner decides)"
        p = p.parent
    if p is not None and p.type == "return_statement":
        return "a factory: its callers decide how often it is built"
    if p is not None and p.type == "assignment_statement":
        left = p.child_by_field_name("left")
        if left is not None and "." in _t(left):
            return "kept on a struct (built once per value)"
    for a in _ancestors(n):
        if a == fn:
            break
        if a.type == "if_statement" and re.search(r"==\s*nil", _t(a.child_by_field_name("condition"))):
            return "built once behind a guard"
        if a.type == "call_expression" and re.search(r"\.Do$|once\.Do", _t(a.child_by_field_name("function"))):
            return "built once (sync.Once)"
    return ""


def go_sites(root: Path, files: list[str]) -> list[dict]:
    out: list[dict] = []
    for rel in files:
        src = read_text(root / rel)
        if not src or "net/http" not in src and not re.search(r"redis\.NewClient|sql\.Open|pgx|mongo\.Connect|grpc\.|go-resty", src):
            continue
        tree = parser("go").parse(src.encode())
        lines = src.splitlines()
        from .inloop_go import go_loop_sites
        out.extend(go_loop_sites(rel, src, tree, lines))
        deadline_in_file = bool(re.search(r"context\.With(Timeout|Deadline)|NewRequestWithContext|\.WithContext\(", src))

        def site(n, scenario, call, fn, sym, **kw):
            ln = _line(n)
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            d = {"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "go", "runtime": "go", "symbol": sym,
                 "scenario": scenario, "call": call, "text": f"{scenario}:{call}:{code}", "code": code, "in_async": False, "function": sym,
                 "in_function": fn is not None}
            d.update(kw)
            out.append(d)

        for n in _walk(tree.root_node):
            if n.type == "composite_literal":
                ty = _t(n.child_by_field_name("type"))
                body = n.child_by_field_name("body")
                fields = {}
                if body is not None:
                    for el in body.named_children:
                        if el.type == "keyed_element" and el.named_children:
                            fields[_t(el.named_children[0])] = el.named_children[-1]
                fn, name = _go_fn(n)
                if ty == "http.Transport" and fn is not None:
                    site(n, "client_per_call", "http.Transport", fn, name, lib="net/http", replay=True, kwargs={},
                         dynamic=sorted(fields), aside=_go_aside_client(n, fn, name), loop="")
                elif ty == "http.Client":
                    tr = fields.get("Transport")
                    has_timeout = "Timeout" in fields
                    rh = tr is not None and "ResponseHeaderTimeout" in _t(tr)
                    if not has_timeout:
                        aside = "its transport has a response header timeout" if rh else \
                            "a request context may carry a deadline (context.WithTimeout or NewRequestWithContext in this file)" if deadline_in_file else ""
                        site(n, "no_timeout", "http.Client{}", fn, name, lib="net/http", aside=aside)
            elif n.type == "call_expression":
                f = _t(n.child_by_field_name("function"))
                fn, name = _go_fn(n)
                if f in GO_DEFAULT_CLIENT:
                    site(n, "no_timeout", f, fn, name, lib="net/http", aside="")
                elif f.endswith("DefaultTransport.(*http.Transport).Clone") and fn is not None:
                    site(n, "client_per_call", "http.Transport", fn, name, lib="net/http", replay=True, kwargs={}, dynamic=["Clone"],
                         aside=_go_aside_client(n, fn, name), loop="")
                elif f in GO_OTHER_CLIENTS and fn is not None:
                    site(n, "client_per_call", f, fn, name, lib=GO_OTHER_CLIENTS[f], replay=False, kwargs={}, dynamic=[],
                         aside=_go_aside_client(n, fn, name), loop="")
    return out


# --- Rust -------------------------------------------------------------------------------------------------------------------

RUST_START = re.compile(r"^(new|default|main|init|setup|build|builder|create|open|connect|start|from_\w+|with_\w+|try_new|new_\w+|"
                        r"make_\w+|init_\w+|setup_\w+|build_\w+|create_\w+)$")
RUST_ONCE_CALL = re.compile(r"(get_or_init|get_or_try_init|call_once|get_or_insert_with|or_insert_with)$")


def _rust_uses(src: str) -> dict[str, str]:
    """Imported last segments -> full paths (`use reqwest::{Client, ClientBuilder}`; `use redis::Client as R`)."""
    out: dict[str, str] = {}
    for m in re.finditer(r"(?m)^\s*(?:pub\s+)?use\s+([\w:]+)::\{([^}]*)\}\s*;", src):
        for part in m.group(2).split(","):
            bits = part.strip().split(" as ")
            if bits[0].strip() and re.fullmatch(r"[\w:]+", bits[0].strip()):
                out[(bits[-1] if len(bits) > 1 else bits[0].split("::")[-1]).strip()] = f"{m.group(1)}::{bits[0].strip()}"
    for m in re.finditer(r"(?m)^\s*(?:pub\s+)?use\s+([\w:]+?)(?:\s+as\s+(\w+))?\s*;", src):
        out[m.group(2) or m.group(1).split("::")[-1]] = m.group(1)
    return out


def _rust_path(text: str, uses: dict) -> str:
    """`Client::new` with `use reqwest::Client` -> `reqwest::Client::new`."""
    head = text.split("::")[0]
    if head in uses and not text.startswith(uses[head]):
        return uses[head] + text[len(head):]
    return text


def _rust_fn(n):
    """(innermost fn item, its name, whether an async fn or async block holds the node (before any closure), whether a
    closure handed to spawn_blocking / block_in_place stands between)."""
    fn, name, is_async, offloaded, seen_closure = None, "", False, False, False
    for a in _ancestors(n):
        if a.type == "closure_expression" and fn is None:
            p = a.parent.parent if a.parent is not None and a.parent.type == "arguments" else None
            if p is not None and p.type == "call_expression" and re.search(r"(spawn_blocking|block_in_place|thread::spawn|spawn)$",
                                                                           _t(p.child_by_field_name("function"))):
                offloaded = True
            seen_closure = True
        if a.type == "async_block" and fn is None:
            is_async = True
        if a.type == "function_item":
            fn = a
            name = _t(a.child_by_field_name("name"))
            mods = next((c for c in a.children if c.type == "function_modifiers"), None)
            if mods is not None and "async" in _t(mods):
                is_async = True
            break
    return fn, name, is_async, offloaded


def _rust_chain_top(n):
    """The outermost call of a method chain starting at `n` (Client::builder().timeout(..).build())."""
    top = n
    while top.parent is not None and top.parent.type == "field_expression" and top.parent.parent is not None \
            and top.parent.parent.type == "call_expression":
        top = top.parent.parent
    return top


def _rust_client_aside(top, fn, name) -> str:
    if RUST_START.match(name or ""):
        return f"built in a constructor or start-up function ({name})"
    for a in _ancestors(top):
        if a == fn:
            break
        if a.type == "call_expression" and RUST_ONCE_CALL.search(_t(a.child_by_field_name("function"))):
            return "built once (OnceCell, OnceLock or a map entry)"
        if a.type == "field_initializer" or a.type == "shorthand_field_initializer":
            return "kept on a struct (built once per value)"
        if a.type == "assignment_expression" and _t(a.child_by_field_name("left")).startswith("self."):
            return "kept on a struct (built once per value)"
        if a.type == "return_expression":
            return "a factory: its callers decide how often it is built"
    body = fn.child_by_field_name("body") if fn is not None else None
    if body is not None and body.named_children:
        last = body.named_children[-1]
        if last.type not in ("expression_statement", "let_declaration") and any(x == last for x in _ancestors(top)) or last == top:
            return "a factory: its callers decide how often it is built"
    return ""


def _rust_loop(n, fn) -> str:
    for a in _ancestors(n):
        if a == fn:
            return ""
        if a.type in ("while_expression", "loop_expression"):
            return "retry"
        if a.type == "for_expression":
            return "retry" if RETRY_NAMES.search(_t(a.child_by_field_name("pattern")) + " " + _t(a.child_by_field_name("value"))[:80]) \
                else "each"
    return ""


def _crate_of(root: Path, rel: str) -> str:
    p = Path(rel).parent
    while str(p) not in ("", "."):
        if (Path(root) / p / "Cargo.toml").exists():
            return str(p)
        p = p.parent
    return ""


def rust_sites(root: Path, files: list[str]) -> list[dict]:
    out: list[dict] = []
    # a crate whose requests set `.timeout(...)` anywhere: a client built without one may be used only with per-request
    # deadlines (the client is handed to code in other files), so its "no timeout" is set aside, not claimed
    timed_crates = set()
    for rel in files:
        txt = read_text(root / rel) or ""
        if re.search(r"\.timeout\(|tokio::time::timeout|time::timeout\(", txt):
            timed_crates.add(_crate_of(root, rel))
    for rel in files:
        src = read_text(root / rel)
        if not src or not re.search(r"reqwest|redis|hyper|ureq|thread::sleep|Command|sleep\(", src):
            continue
        tree = parser("rust").parse(src.encode())
        uses = _rust_uses(src)
        lines = src.splitlines()
        request_timeout = bool(re.search(r"\.timeout\(|tokio::time::timeout|time::timeout\(|\btimeout\(Duration", src)) or \
            bool(timed_crates)
        std_command = "std::process::Command" in src and "tokio::process::Command" not in src

        def site(n, scenario, call, fn, name, **kw):
            ln = _line(n)
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            d = {"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "rust", "runtime": "rust", "symbol": name,
                 "scenario": scenario, "call": call, "text": f"{scenario}:{call}:{code}", "code": code, "function": name,
                 "in_function": fn is not None}
            d.update(kw)
            out.append(d)

        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            f = n.child_by_field_name("function")
            ftext = _t(f)
            path = _rust_path(ftext, uses) if f is not None and f.type in ("scoped_identifier", "identifier") else ""
            fn, name, is_async, offloaded = _rust_fn(n)
            if path in ("reqwest::Client::new", "reqwest::Client::builder", "reqwest::ClientBuilder::new"):
                top = _rust_chain_top(n)
                chain = _t(top)
                if fn is not None:
                    site(n, "client_per_call", "reqwest::Client", fn, name, lib="reqwest", replay=True, kwargs={}, dynamic=[],
                         aside=_rust_client_aside(top, fn, name), loop=_rust_loop(n, fn))
                if not re.search(r"\.(timeout|read_timeout)\(", chain):
                    site(n, "no_timeout", "reqwest::Client", fn, name, lib="reqwest",
                         aside="requests in this repository set timeouts per call (the client may be used only with them)" if request_timeout else "")
            elif path == "reqwest::get":
                if fn is not None and _rust_loop(n, fn):
                    loop = _rust_loop(n, fn)
                    site(n, "client_per_call", "reqwest::get", fn, name, lib="reqwest", replay=True, kwargs={}, dynamic=[], loop=loop,
                         implicit=True, aside="a retry, poll or pagination loop" if loop == "retry" else "")
                site(n, "no_timeout", "reqwest::get", fn, name, lib="reqwest",
                     aside="a wrapper in this file sets a timeout" if re.search(r"tokio::time::timeout|time::timeout\(", src) else "")
            elif path in ("redis::Client::open",) and fn is not None:
                site(n, "client_per_call", "redis::Client", fn, name, lib="redis", replay=True, kwargs={}, dynamic=[],
                     aside=_rust_client_aside(_rust_chain_top(n), fn, name), loop=_rust_loop(n, fn))
            elif re.match(r"^(hyper::Client::(new|builder)|hyper_util::client::legacy::Client::builder|ureq::(agent|AgentBuilder::new))$", path) \
                    and fn is not None:
                site(n, "client_per_call", path.rsplit("::", 1)[0], fn, name, lib=path.split("::")[0], replay=False, kwargs={},
                     dynamic=[], aside=_rust_client_aside(_rust_chain_top(n), fn, name), loop=_rust_loop(n, fn))
            # --- blocking inside async code -----------------------------------------------------------------------------
            elif is_async and fn is not None:
                call = ""
                if path in ("std::thread::sleep", "thread::sleep") or (ftext == "sleep" and uses.get("sleep") == "std::thread::sleep"):
                    call = "std::thread::sleep"
                elif f is not None and f.type == "field_expression" and _t(f.child_by_field_name("field")) in ("output", "status") \
                        and "Command::new" in _t(f.child_by_field_name("value")) and std_command:
                    call = "std::process::Command.output"
                if call:
                    site(n, "blocking_in_async", call, fn, name, lib="",
                         aside="inside spawn_blocking or block_in_place" if offloaded else "")
    return out


# --- Java and Kotlin ------------------------------------------------------------------------------------------------------------

JAVA_CLIENT = {  # creation text -> (canonical, replayable)
    "HttpClient.newHttpClient": ("java.net.http.HttpClient", True), "HttpClient.newBuilder": ("java.net.http.HttpClient", True),
    "new OkHttpClient": ("OkHttpClient", False), "new OkHttpClient.Builder": ("OkHttpClient", False),
    "HttpClients.createDefault": ("Apache HttpClient", False), "HttpClients.custom": ("Apache HttpClient", False),
    "HttpClientBuilder.create": ("Apache HttpClient", False), "new RestTemplate": ("RestTemplate", False),
    "WebClient.create": ("WebClient", False), "WebClient.builder": ("WebClient", False),
}
JAVA_START = re.compile(r"^(main|init|setup|setUp|create\w*|build\w*|new\w*|make\w*|configure\w*|get\w*Client|\w*[Cc]lient|"
                        r"\w*Template|\w*Factory|initialize\w*|start\w*|open\w*)$")
JAVA_BEAN = re.compile(r"@(Bean|PostConstruct|Produces|Provides|Singleton|ApplicationScoped|Startup)\b")
JAVA_BLOCKING = re.compile(r"\bThread\.sleep\(|\.openConnection\(|\.getInputStream\(|\brestTemplate\.\w+\(|\.send\(|\.execute\(\)|"
                           r"\.block\(\)|\.executeQuery\(|TimeUnit\.\w+\.sleep\(")


def _java_creation(n) -> str:
    if n.type == "object_creation_expression":
        return "new " + _t(n.child_by_field_name("type"))
    if n.type == "method_invocation":
        obj, nm = n.child_by_field_name("object"), n.child_by_field_name("name")
        return f"{_t(obj)}.{_t(nm)}" if obj is not None else _t(nm)
    return ""


def _java_method(n):
    for a in _ancestors(n):
        if a.type in ("method_declaration", "constructor_declaration", "field_declaration", "static_initializer",
                      "class_body", "enum_body"):
            return a
    return None


def _java_chain_top(n):
    top = n
    while top.parent is not None and top.parent.type == "method_invocation" and top.parent.child_by_field_name("object") == top:
        top = top.parent
    return top


def _java_client_aside(top, m) -> str:
    if m is None or m.type != "method_declaration":
        return "built once (a field, a constructor or a static block)"
    head = _t(m)[: max(0, _t(m).find("{"))] if "{" in _t(m) else _t(m)
    if JAVA_BEAN.search(head):
        return "built once (a bean or start-up method)"
    name = _t(m.child_by_field_name("name"))
    if JAVA_START.match(name):
        return f"built in a constructor, factory or start-up method ({name})"
    for a in _ancestors(top):
        if a == m:
            break
        if a.type == "return_statement":
            return "a factory: its callers decide how often it is built"
        if a.type == "assignment_expression" and (_t(a.child_by_field_name("left")).startswith("this.") or
                                                   "." not in _t(a.child_by_field_name("left"))):
            left = _t(a.child_by_field_name("left"))
            if left.startswith("this.") or re.search(rf"\b(private|protected|public)?\s*[\w<>.,\s]+\s+{re.escape(left)}\s*[;=]",
                                                     _t(m.parent) if m.parent is not None else ""):
                return "kept on the object (built once per object)"
        if a.type == "if_statement" and re.search(r"==\s*null", _t(a.child_by_field_name("condition"))):
            return "built once behind a guard"
    return ""


def _java_loop(n, m) -> str:
    for a in _ancestors(n):
        if a == m:
            return ""
        if a.type in ("while_statement", "do_statement"):
            return "retry"
        if a.type in ("for_statement", "enhanced_for_statement"):
            return "retry" if RETRY_NAMES.search(_t(a)[:120]) else "each"
    return ""


def java_sites(root: Path, files: list[str]) -> list[dict]:
    out: list[dict] = []
    for rel in files:
        src = read_text(root / rel)
        if not src or not re.search(r"HttpClient|OkHttp|RestTemplate|WebClient|openConnection|CompletableFuture|Mono|Flux", src):
            continue
        tree = parser("java").parse(src.encode())
        lines = src.splitlines()
        virtual = bool(re.search(r"newVirtualThreadPerTaskExecutor|Thread\.ofVirtual|virtual\.enabled", src))
        reactor = "reactor.core.publisher" in src

        def site(n, scenario, call, m, **kw):
            ln = _line(n)
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            name = _t(m.child_by_field_name("name")) if m is not None and m.type in ("method_declaration", "constructor_declaration") else ""
            cls = next((_t(a.child_by_field_name("name")) for a in _ancestors(n) if a.type in ("class_declaration", "record_declaration",
                                                                                                "enum_declaration")), "")
            d = {"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "java", "runtime": "java",
                 "symbol": f"{cls}.{name}".strip("."), "scenario": scenario, "call": call, "text": f"{scenario}:{call}:{code}",
                 "code": code, "function": name, "in_function": m is not None and m.type == "method_declaration"}
            d.update(kw)
            out.append(d)

        for n in _walk(tree.root_node):
            if n.type not in ("object_creation_expression", "method_invocation"):
                continue
            created = _java_creation(n)
            m = _java_method(n)
            if created in JAVA_CLIENT:
                canon, replay = JAVA_CLIENT[created]
                top = _java_chain_top(n)
                chain = _t(top)
                site(n, "client_per_call", canon, m, lib=canon, replay=replay, kwargs={}, dynamic=[], aside=_java_client_aside(top, m),
                     loop=_java_loop(n, m))
                if canon == "RestTemplate" and not n.child_by_field_name("arguments").named_children \
                        and not re.search(r"setReadTimeout|RequestFactory|RestTemplateBuilder|setConnectTimeout", src):
                    site(n, "no_timeout", "RestTemplate", m, lib="RestTemplate", aside="")
                elif canon == "Apache HttpClient" and not re.search(r"RequestConfig|setResponseTimeout|setSocketTimeout|ConnectionConfig", src):
                    site(n, "no_timeout", "Apache HttpClient", m, lib="Apache HttpClient", aside="")
                elif canon == "WebClient" and not re.search(r"responseTimeout|\.timeout\(|ReadTimeoutHandler", src):
                    site(n, "no_timeout", "WebClient", m, lib="WebClient", aside="")
                continue
            if created == "HttpRequest.newBuilder" and m is not None:
                chain = _t(_java_chain_top(n))
                if ".timeout(" not in chain:
                    site(n, "no_timeout", "HttpRequest.newBuilder", m, lib="java.net.http",
                         aside="the response is awaited with a deadline in this file" if re.search(r"orTimeout\(|\.get\(\s*\d+\s*,\s*TimeUnit", src)
                         else "")
                continue
            if n.type == "method_invocation" and _t(n.child_by_field_name("name")) == "openConnection" and m is not None:
                if "setReadTimeout" not in _t(m):
                    site(n, "no_timeout", "HttpURLConnection", m, lib="java.net",
                         aside="a process-wide default read timeout is set" if "sun.net.client.defaultReadTimeout" in src else "")
                continue
            # --- blocking work on the common pool or in a reactive chain ------------------------------------------------------
            nm = _t(n.child_by_field_name("name"))
            if nm in ("supplyAsync", "runAsync") and "CompletableFuture" in _t(n.child_by_field_name("object")):
                args = n.child_by_field_name("arguments")
                if args is not None and len(args.named_children) == 1:
                    body = _t(args.named_children[0])
                    hit = JAVA_BLOCKING.search(body)
                    if hit:
                        call = "Thread.sleep" if "sleep" in hit.group(0) else "blocking I/O (" + hit.group(0).strip(".(") + ")"
                        site(n, "blocking_in_async", call, m, lib="", pool="common",
                             aside="runs on virtual threads" if virtual else "")
            elif reactor and nm in ("map", "flatMap", "doOnNext", "filter", "handle", "concatMap") and m is not None:
                args = n.child_by_field_name("arguments")
                body = _t(args) if args is not None else ""
                hit = JAVA_BLOCKING.search(body)
                if hit and "publishOn" not in _t(_java_chain_top(n)) and "subscribeOn" not in _t(_java_chain_top(n)):
                    site(n, "blocking_in_async", "reactor: " + hit.group(0).strip(".("), m, lib="reactor", aside="")
    return out


KT_FUN = re.compile(r"(?m)^\s*(?:(?:private|public|internal|protected|override|open|inline)\s+)*(suspend\s+)?fun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)\s*\(")


def kotlin_sites(root: Path, files: list[str]) -> list[dict]:
    """Kotlin by text (no Kotlin grammar is installed): a client built inside a `fun`, java.net.http requests without a
    timeout, and blocking calls in a `suspend fun` outside `withContext(Dispatchers.IO)`. Brace-counted function bodies."""
    out: list[dict] = []
    for rel in files:
        src = read_text(root / rel)
        if not src or not re.search(r"HttpClient|OkHttpClient|RestTemplate|WebClient|Thread\.sleep|\.execute\(\)", src):
            continue
        lines = src.splitlines()
        for fm in KT_FUN.finditer(src):
            start = src.find("{", fm.end())
            eq = src.find("=", fm.end())
            if start < 0 or (0 <= eq < start and src[fm.end():eq].count("(") <= src[fm.end():eq].count(")")):
                continue
            depth, i = 0, start
            while i < len(src):
                depth += {"{": 1, "}": -1}.get(src[i], 0)
                if depth == 0:
                    break
                i += 1
            body = src[start:i]
            name, suspend = fm.group(2), bool(fm.group(1))

            def at(off):
                return src.count("\n", 0, start + off) + 1

            def site(off, scenario, call, **kw):
                ln = at(off)
                code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
                d = {"file": rel, "line": ln, "end_line": ln, "language": "kotlin", "runtime": "java", "symbol": name, "scenario": scenario,
                     "call": call, "text": f"{scenario}:{call}:{code}", "code": code, "function": name, "in_function": True}
                d.update(kw)
                out.append(d)
            for cm in re.finditer(r"HttpClient\.newHttpClient\(\)|HttpClient\.newBuilder\(\)|\bOkHttpClient\(\)|OkHttpClient\.Builder\(\)|"
                                  r"\bRestTemplate\(\)|WebClient\.(create|builder)\(", body):
                text = cm.group(0)
                canon = "java.net.http.HttpClient" if "newHttpClient" in text or "newBuilder" in text else \
                    "OkHttpClient" if "OkHttp" in text else "RestTemplate" if "RestTemplate" in text else "WebClient"
                before = body[max(0, cm.start() - 80):cm.start()]
                aside = f"built in a factory or start-up function ({name})" if JAVA_START.match(name) else \
                    "kept on the object (built once per object)" if re.search(r"this\.\w+\s*=\s*$|by lazy", before) else \
                    "a factory: its callers decide how often it is built" if re.search(r"return\s*$", before) else ""
                site(cm.start(), "client_per_call", canon, lib=canon, replay=canon == "java.net.http.HttpClient", kwargs={}, dynamic=[],
                     aside=aside, loop="")
            for cm in re.finditer(r"HttpRequest\.newBuilder\(", body):
                stmt = body[cm.start():body.find("build()", cm.start()) + 7] if "build()" in body[cm.start():] else body[cm.start():cm.start() + 300]
                if ".timeout(" not in stmt:
                    site(cm.start(), "no_timeout", "HttpRequest.newBuilder", lib="java.net.http", aside="")
            if suspend:
                for cm in re.finditer(r"\bThread\.sleep\(|\.execute\(\)", body):
                    pre = body[:cm.start()]
                    wrapped = pre.count("withContext(Dispatchers.IO") > 0 and pre.rfind("withContext(Dispatchers.IO") > pre.rfind("}")
                    site(cm.start(), "blocking_in_async", "suspend: " + cm.group(0).strip(".("), lib="coroutines",
                         aside="inside withContext(Dispatchers.IO)" if wrapped else "")
    return out


EXTRACTORS = {"python": python_sites, "typescript": ts_sites, "go": go_sites, "rust": rust_sites, "java": java_sites}


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    out: list[dict] = []
    for lang, files in sorted((by_lang or {}).items()):
        fx = EXTRACTORS.get(lang)
        if fx is None:
            continue
        try:
            out.extend(fx(Path(root), list(files)))
        except Exception as e:      # noqa: BLE001 -- one language must not lose the others
            if log:
                log(f"calls: {lang} extraction stopped ({type(e).__name__}: {e})")
    # Kotlin is not one of discovery's languages: its tracked .kt files are read here (sources only, never .env files)
    kt = list((by_lang or {}).get("kotlin") or [])
    if not kt:
        try:
            from ...discover import list_files
            kt = [f for f in list_files(Path(root)) if f.endswith(".kt")]
        except Exception:       # noqa: BLE001
            kt = []
    if kt:
        try:
            out.extend(kotlin_sites(Path(root), kt))
        except Exception as e:      # noqa: BLE001
            if log:
                log(f"calls: kotlin extraction stopped ({type(e).__name__}: {e})")
    return out
