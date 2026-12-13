"""Blocking work on the event loop that is not a codec (Python `ast`; nothing is imported or run): inside `async def`, a
call that is not awaited and waits or computes on the loop's own thread, written there or reached through synchronous
functions of the repository (`blocking_max_depth` calls down).

What blocks (the sink), by family:

  sleep     `time.sleep`                                                              (the calls kind replays it)
  process   `subprocess.run` / `check_output` / `call`, `os.system`, `Popen(...).communicate()` / `.wait()`   (calls kind)
  http      `requests.*` / `httpx.*` / `urlopen`, a verb on a held `requests.Session` / `httpx.Client`         (calls kind)
  db        `sqlite3.connect` and a statement on its connection, a DB-API `connect`, a sync SQLAlchemy `Session`
  file      `open(path)` of a path that is not a literal, `Path.read_text` / `read_bytes` / `write_*`, `shutil.copy*`
  tree      `os.walk`, `glob.glob`, `Path.rglob`, `shutil.copytree` / `rmtree`
  lock      a blocking `acquire()` on a `threading` lock, `with lock:` held across an `await`, `queue.Queue.get()`,
            `threading.Event.wait()`
  threads   `concurrent.futures.as_completed` / `wait`, `with ThreadPoolExecutor(...)`, `Thread.join()`
  cpu       an image, PDF or document library's entry call, recognised by its import (HEAVY)
  hash      a password hash: `bcrypt.checkpw` / `hashpw`, `hashlib.pbkdf2_hmac` / `scrypt`, an argon2 `PasswordHasher` or a
            passlib context's `verify` / `hash`
  parse     an HTML or XML parse (`bs4.BeautifulSoup`, `lxml`), `gzip.open` of a path
  compute   a numeric fit (`scipy.optimize`, `lmfit`), a local embedding model's `encode`

A database connection is also one a function of the repository hands out, read one call down: a `contextmanager` or a
getter whose body opens a DB-API connection or takes one from a sync pool (`psycopg_pool.ConnectionPool(...).connection()`,
`psycopg2.pool.*.getconn()`), the pool built there or by a getter whose return type or value is the pool; a cursor of such a
connection is the same connection.

How a call is tied to a function of the repository: a name of the same file or imported from a module of the repository;
`self.m()` / `Class.m()`; a receiver whose class the code states (`x = Class(...)`, a parameter's annotation, `self.x =
Class(...)`); a method only one class of the repository defines (never a built-in type's method name, never on a call's
result or on a receiver a package built: `Path(x).resolve()` is not the repository's `resolve`), for `self.m()` anywhere
and for another receiver only at the async function's own call; and, there only, a receiver named for the class
(`self.store.read()` and a class `StoreClient` that defines `read`).

Not a site: an awaited call, a call inside a lambda or nested function (run elsewhere), a call under a build-once guard
(`if x is None:`), in an `except` branch, in a cached or start-up function or one that returns early on a time check (at
most once per interval), `time.sleep` of under 10 ms, a parse, fit or compressed read of a constant (a literal, or a name
only ever given literals): there is no work in it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ...discover.base import is_test_path, read_text
from ..calls.extract import CACHE_DECORATORS, HTTP_VERBS, STARTUP_NAMES, _Aliases, _canon, _literal, _py_loop_kind
from ..calls.inloop_py import _annotation
from ..calls.pyclients import Clients, value_canon
from ..calls.rules import SAMPLE_PATH

CALLS_FAMILIES = {"sleep", "process", "http"}       # replayed by the calls kind (scenario blocking_in_async)
FAMILY_WORDS = {"sleep": "sleeps", "process": "runs a child process and waits for it", "http": "makes a synchronous HTTP call",
                "db": "makes a synchronous database call", "file": "reads or writes a file", "tree": "walks a directory tree",
                "lock": "waits for a thread lock", "threads": "waits for other threads", "cpu": "does CPU work in a heavy library",
                "hash": "hashes a password", "parse": "parses or decompresses a document", "compute": "runs a numeric fit or a model"}
ORDER = ("process", "http", "sleep", "db", "lock", "threads", "tree", "cpu", "hash", "parse", "compute", "file")
INPUT_FAMILIES = {"parse", "compute"}      # work only when the input is not a constant
FUNCS = {
    "time.sleep": "sleep",
    **{f"subprocess.{f}": "process" for f in ("run", "call", "check_call", "check_output", "getoutput", "getstatusoutput")},
    "os.system": "process", "os.popen": "process",
    "urllib.request.urlopen": "http", **{f"requests.{v}": "http" for v in HTTP_VERBS}, **{f"httpx.{v}": "http" for v in HTTP_VERBS},
    **{f"{m}.connect": "db" for m in ("sqlite3", "psycopg2", "psycopg", "pymysql", "MySQLdb", "duckdb")},
    "os.walk": "tree", "glob.glob": "tree", "glob.iglob": "tree", "shutil.copytree": "tree", "shutil.rmtree": "tree",
    "shutil.make_archive": "tree", "shutil.unpack_archive": "tree",
    **{f"shutil.{f}": "file" for f in ("copy", "copy2", "copyfile", "move")},
    "concurrent.futures.as_completed": "threads", "concurrent.futures.wait": "threads",
    **{f"bcrypt.{f}": "hash" for f in ("checkpw", "hashpw", "kdf")}, "hashlib.pbkdf2_hmac": "hash", "hashlib.scrypt": "hash",
    **{f"passlib.hash.{h}.{f}": "hash" for h in ("bcrypt", "argon2", "pbkdf2_sha256", "sha256_crypt", "sha512_crypt") for f in ("verify", "hash")},
    "bs4.BeautifulSoup": "parse", "gzip.open": "parse",
    **{f"lxml.{m}": "parse" for m in ("html.fromstring", "html.parse", "html.document_fromstring", "etree.parse", "etree.fromstring", "etree.XML", "etree.HTML")},
    **{f"scipy.optimize.{f}": "compute" for f in ("curve_fit", "minimize", "least_squares", "differential_evolution", "basinhopping")},
    "lmfit.minimize": "compute",
}
# image, PDF and document libraries: the entry call that decodes or parses a whole file
HEAVY = {"PIL.Image.open", "pypdf.PdfReader", "PyPDF2.PdfReader", "fitz.open", "pymupdf.open", "pdfplumber.open",
         "pdfminer.high_level.extract_text", "pdf2image.convert_from_path", "pdf2image.convert_from_bytes", "cv2.imread",
         "cv2.imdecode", "pytesseract.image_to_string", "pandas.read_csv", "pandas.read_excel", "pandas.read_parquet",
         "openpyxl.load_workbook", "docx.Document", "pptx.Presentation"}
LOCKS = {"threading.Lock", "threading.RLock", "threading.Semaphore", "threading.BoundedSemaphore", "threading.Condition",
         "multiprocessing.Lock"}
OBJECTS = {
    **{k: ("lock", {"acquire"}) for k in LOCKS},
    "threading.Event": ("lock", {"wait"}),
    **{k: ("lock", {"get", "join"}) for k in ("queue.Queue", "queue.LifoQueue", "queue.PriorityQueue", "queue.SimpleQueue", "multiprocessing.Queue")},
    **{f"{m}.connect": ("db", {"execute", "executemany", "executescript", "commit"})
       for m in ("sqlite3", "psycopg2", "psycopg", "pymysql", "MySQLdb", "duckdb")},
    **{k: ("db", {"execute", "query", "scalars", "scalar", "get", "commit", "flush"})
       for k in ("sqlalchemy.orm.Session", "sqlalchemy.orm.session.Session", "sqlmodel.Session")},
    **{k: ("http", set(HTTP_VERBS) | {"send"}) for k in ("requests.Session", "requests.session", "httpx.Client")},
    "argon2.PasswordHasher": ("hash", {"verify", "hash"}), "passlib.context.CryptContext": ("hash", {"verify", "hash", "verify_and_update"}),
    "lmfit.Model": ("compute", {"fit"}), "lmfit.Minimizer": ("compute", {"minimize"}),
    "sentence_transformers.SentenceTransformer": ("compute", {"encode"}),
    "subprocess.Popen": ("process", {"communicate", "wait"}),
    "threading.Thread": ("threads", {"join"}),
    **{k: ("threads", {"map", "shutdown"}) for k in ("concurrent.futures.ThreadPoolExecutor", "concurrent.futures.ProcessPoolExecutor")},
}
# sync connection pools and the method that hands out a connection; a connection so taken runs statements like a DB-API one
POOLS = {"psycopg_pool.ConnectionPool": "connection", "psycopg_pool.NullConnectionPool": "connection",
         **{f"psycopg2.pool.{c}": "getconn" for c in ("SimpleConnectionPool", "ThreadedConnectionPool", "PersistentConnectionPool")}}
OBJECTS.update({f"{p}.{m}": ("db", {"execute", "executemany", "commit"}) for p, m in POOLS.items()})
CONNECTS = {k for k, v in OBJECTS.items() if v[0] == "db"}
EXECUTORS = {"concurrent.futures.ThreadPoolExecutor", "concurrent.futures.ProcessPoolExecutor"}
PATH_METHODS = {"read_text": "file", "read_bytes": "file", "write_text": "file", "write_bytes": "file", "rglob": "tree"}
TRIGGER = re.compile(r"\basync\s+def\b")
BUILTIN = set().union(*(dir(t) for t in (list, dict, set, str, bytes, tuple, int, float, object)))     # `items.append(x)` is nobody's helper
GENERIC = set(HTTP_VERBS) | BUILTIN | \
    {"read", "write", "close", "open", "run", "start", "stop", "send", "call", "execute", "process", "handle", "load", "save"}
MIN_SLEEP_S = 0.01


def _name(node) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _named_for(receiver: str, cls: str) -> bool:
    """The receiver's name is the class's words, or a run of them: `store`, `session_store` and `SessionStoreClient`;
    not a part of a word (`sessions` is not `SessionStore`)."""
    rn = _squash(receiver)
    words = [w.lower() for w in re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z]+", cls)]
    return len(rn) >= 3 and any("".join(words[i:j]) == rn for i in range(len(words)) for j in range(i + 1, len(words) + 1))


class _Mod:
    def __init__(self, rel: str, src: str, tree):
        self.rel, self.src, self.tree = rel, src, tree
        self.lines = src.splitlines()
        self.al = _Aliases(tree)
        self.cl = Clients(tree, self.al, set(OBJECTS) | set(POOLS), _canon)
        self.repo = None            # the Repo that read it: a connection handed out by a function of the repository
        self.parents = self.cl.parents
        self.funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.classes: dict[str, ast.ClassDef] = {}
        self.by_name: dict[str, list] = {}
        self.attr_known: dict[str, str] = {}
        for a in self.parents:
            if isinstance(a, ast.ClassDef):
                self.classes[a.name] = a
            elif isinstance(a, ast.FunctionDef):
                self.by_name.setdefault(a.name, []).append(a)
            elif isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None:
                c = value_canon(a.value, self.al, self.cl.known, _canon)
                for t in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                    if c and isinstance(t, (ast.Attribute, ast.Name)):
                        self.attr_known.setdefault(_name(t), c)
        self._assigned: dict = {}
        self._withs: dict = {}
        self._conns: dict = {}

    def assigned(self, scope) -> tuple[dict, dict, dict]:
        """What a function, a class or the module assigns: ({name: [Assign]}, {self attribute: [Assign]}, {annotated name
        or attribute: annotation}). The module's are its top-level statements only."""
        got = self._assigned.get(scope)
        if got is None:
            names, attrs, anns = {}, {}, {}
            for a in (ast.walk(scope) if scope is not self.tree else self.tree.body):
                if isinstance(a, ast.Assign):
                    for t in a.targets:
                        if isinstance(t, ast.Name):
                            names.setdefault(t.id, []).append(a)
                        elif isinstance(t, ast.Attribute) and _name(t.value) == "self":
                            attrs.setdefault(t.attr, []).append(a)
                elif isinstance(a, ast.AnnAssign):
                    anns.setdefault(_name(a.target), a.annotation)
            got = self._assigned[scope] = (names, attrs, anns)
        return got

    def code(self, ln: int) -> str:
        return self.lines[ln - 1].strip()[:160] if 0 < ln <= len(self.lines) else ""

    def class_of(self, fn):
        return self.cl.class_of(fn)

    def qual(self, fn) -> str:
        cls = self.class_of(fn)
        return f"{cls.name}.{fn.name}" if cls is not None else fn.name

    def known(self, recv, fn) -> str:
        """The blocking object a receiver is ('' when the code does not say)."""
        if isinstance(recv, ast.Call):
            return value_canon(recv, self.al, self.cl.known, _canon)
        c = self.cl.resolve(recv, fn)
        if c:
            return c
        if isinstance(recv, ast.Attribute):
            return self.attr_known.get(recv.attr, "")
        if isinstance(recv, ast.Name):
            # a local taken from a function of this file that returns such an object (`lock = cls._the_lock()`)
            for a in self.assigned(fn)[0].get(recv.id, []):
                if isinstance(a.value, ast.Call):
                    for d in self.by_name.get(_name(a.value.func), []):
                        for r in (x for x in ast.walk(d) if isinstance(x, ast.Return) and isinstance(x.value, (ast.Attribute, ast.Name))):
                            got = self.attr_known.get(_name(r.value), "")
                            if got:
                                return got
            return self.conn_of(recv.id, fn)
        return ""

    def bound(self, name: str, fn) -> list:
        """The values a local of fn is given: `x = v` and `with v as x`."""
        withs = self._withs.get(fn)
        if withs is None:
            withs = self._withs[fn] = {}
            for n, _ in _own(fn):
                if isinstance(n, ast.With):
                    for it in n.items:
                        if isinstance(it.optional_vars, ast.Name):
                            withs.setdefault(it.optional_vars.id, []).append(it.context_expr)
        return [a.value for a in self.assigned(fn)[0].get(name, [])] + withs.get(name, [])

    def conn_of(self, name: str, fn, depth: int = 2, helpers: bool = True) -> str:
        """The database connection a local is ('' for none): a cursor of one, one a sync pool hands out, or one a function
        of the repository opens or takes from a pool and hands back (read one call down)."""
        key = (name, fn, depth, helpers)
        if key not in self._conns:
            self._conns[key] = ""
            self._conns[key] = self._conn_of(name, fn, depth, helpers)
        return self._conns[key]

    def _conn_of(self, name: str, fn, depth: int, helpers: bool) -> str:
        for v in self.bound(name, fn):
            got = self.conn_value(v, fn, True)
            if got:
                return got
            if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr == "cursor" and isinstance(v.func.value, ast.Name) \
                    and depth > 0:
                got = self.cl.resolve(v.func.value, fn) or self.conn_of(v.func.value.id, fn, depth - 1, helpers)
                if got in CONNECTS:
                    return got
            if isinstance(v, ast.Call) and helpers and self.repo is not None:
                for m2, d2, _ in self.repo.targets(self, fn, v, False, getter=True):
                    got = self.repo.hands_out(m2, d2)
                    if got:
                        return got
        return ""

    def conn_value(self, v, fn, deep: bool) -> str:
        """A connection a value is: a DB-API connect, a sync pool's `connection()` / `getconn()`."""
        if not isinstance(v, ast.Call):
            return ""
        c = value_canon(v, self.al, self.cl.known, _canon)
        if c in CONNECTS:
            return c
        if isinstance(v.func, ast.Attribute) and v.func.attr in POOLS.values():
            p = self.pool_of(v.func.value, fn, deep)
            if p and POOLS[p] == v.func.attr:
                return f"{p}.{v.func.attr}"
        return ""

    def pool_of(self, e, fn, deep: bool) -> str:
        """The sync pool an expression is: built there, held in a name the code types or builds as one, or (deep) the
        return of a function of the repository whose return type or returned value is one."""
        c = value_canon(e, self.al, self.cl.known, _canon) if isinstance(e, ast.Call) else self.cl.resolve(e, fn)
        if c in POOLS:
            return c
        if isinstance(e, ast.Name):
            for st in self.tree.body:
                if isinstance(st, ast.AnnAssign) and _name(st.target) == e.id:
                    got = _annotation(st.annotation, self.al, set(POOLS), _canon)
                    if got:
                        return got
                if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None and any(_name(t) == e.id for t in (
                        st.targets if isinstance(st, ast.Assign) else [st.target])):
                    got = value_canon(st.value, self.al, set(POOLS), _canon)
                    if got:
                        return got
            for v in self.bound(e.id, fn):
                got = value_canon(v, self.al, set(POOLS), _canon)
                if got:
                    return got
        if deep and isinstance(e, ast.Call) and self.repo is not None:
            for m2, d2, _ in self.repo.targets(self, fn, e, False, getter=True):
                got = _annotation(d2.returns, m2.al, set(POOLS), _canon)
                if got:
                    return got
                for r in (x for x in ast.walk(d2) if isinstance(x, ast.Return) and x.value is not None):
                    got = m2.pool_of(r.value, d2, False)
                    if got:
                        return got
        return ""

    def method(self, cls_name: str, m: str, repo=None, depth: int = 3):
        """(module, def) of method `m` of a class of this file, looking through its bases (same file or imported)."""
        cls = self.classes.get(cls_name)
        if cls is None or depth <= 0:
            return None
        for st in cls.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and st.name == m:
                return (self, st)
        for b in cls.bases:
            name = _name(b)
            got = self.method(name, m, repo, depth - 1) if name in self.classes else \
                (repo.class_method(self, name, m, depth - 1) if repo is not None and name else None)
            if got:
                return got
        return None


def _own(fn):
    """(node, in an except branch) of fn's own body: not inside nested functions, lambdas or classes. Listed once per
    function and kept on its node: every call of a function asks for them again."""
    got = fn.__dict__.get("_own_nodes")
    if got is None:
        got = fn._own_nodes = tuple(_own_walk(fn))
    return got


def _own_walk(fn):
    stack = [(c, False) for c in reversed(fn.body)]
    while stack:
        n, exc = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield n, exc
        for c in reversed(list(ast.iter_child_nodes(n))):
            stack.append((c, exc or isinstance(n, ast.ExceptHandler)))


def _once(mod: _Mod, n, fn) -> bool:
    """Under a build-once guard: `if x is None:` / `if not x:` / `if k not in cache:` whose branch holds the call."""
    c, p = n, mod.parents.get(n)
    while p is not None and p is not fn:
        if isinstance(p, ast.If) and c in p.body:
            t = p.test
            if (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.Is, ast.NotIn))) or \
                    (isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not)):
                return True
        c, p = p, mod.parents.get(p)
    return False


def _looped(mod: _Mod, n, fn) -> bool:
    """Once per item of a loop over a collection: not in the expression the loop iterates (evaluated once), not in a
    `while` (a message or retry loop), not in a loop that leaves at its first turn (a search)."""
    c, p, first_iter = n, mod.parents.get(n), None
    while p is not None and p is not fn:
        if isinstance(p, ast.comprehension) and c is p.iter:
            first_iter = p
        elif isinstance(p, (ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
            if p.generators[0] is not first_iter:
                return True
        elif isinstance(p, (ast.For, ast.AsyncFor)) and c is not p.iter and _py_loop_kind(p) == "each":
            return True
        c, p = p, mod.parents.get(p)
    return False


TEARDOWN = re.compile(r"(?i)^_*(a?close|stop|shutdown|shut_down|cleanup|clean_up|teardown|tear_down|dispose|destroy|__aexit__|__exit__)$")
THROTTLE = re.compile(r"(?i)time\(|monotonic\(|perf_counter\(|now\(|interval|elapsed|next_\w+|last_\w+")


def _skip_fn(fn) -> bool:
    if STARTUP_NAMES.search(fn.name or "") or (fn.name.startswith("__") and fn.name.endswith("__")):
        return True
    # `if now < self._next_run: return` at the top: the work runs at most once per interval, by design
    for st in fn.body[:4]:
        if isinstance(st, ast.If) and any(isinstance(b, ast.Return) for b in st.body) and \
                any(isinstance(x, ast.Compare) for x in ast.walk(st.test)) and THROTTLE.search(ast.unparse(st.test)):
            return True
    return any(CACHE_DECORATORS.search(ast.unparse(d.func if isinstance(d, ast.Call) else d)) for d in fn.decorator_list)


def _no_wait(call) -> bool:
    """`acquire(blocking=False)`, `acquire(False)`, `get(block=False)`, `get_nowait`-like: returns at once."""
    if call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value is False:
        return True
    return any(k.arg in ("blocking", "block") and isinstance(k.value, ast.Constant) and k.value.value is False for k in call.keywords) or \
        any(k.arg == "timeout" and isinstance(k.value, ast.Constant) and k.value.value == 0 for k in call.keywords)


def _literal_value(e) -> bool:
    return isinstance(e, ast.Constant) or (isinstance(e, ast.JoinedStr) and all(isinstance(v, ast.Constant) for v in e.values))


def _constant(mod: _Mod, call, fn) -> bool:
    """The call's input is a constant: none, a literal, or a local or module name only ever given literals."""
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg in ("markup", "filename", "source", "text", "sentences")), None)
    if arg is None or _literal_value(arg):
        return True
    if isinstance(arg, ast.Name) and arg.id not in {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}:
        vals = mod.bound(arg.id, fn) or [a.value for a in mod.assigned(mod.tree)[0].get(arg.id, [])]
        return bool(vals) and all(_literal_value(v) for v in vals)
    return False


def sinks(mod: _Mod, fn) -> list[dict]:
    """What blocks in fn's own body: [{family, name, line, note, ...}]."""
    out = []
    is_async = isinstance(fn, ast.AsyncFunctionDef)
    for n, exc in _own(fn):
        if isinstance(n, ast.With) and not exc:
            for it in n.items:
                e = it.context_expr
                c = mod.known(e, fn) if not isinstance(e, ast.Call) else value_canon(e, mod.al, mod.cl.known, _canon)
                if c in EXECUTORS and isinstance(e, ast.Call):
                    out.append({"family": "threads", "name": f"with {c.split('.')[-1]}(...)", "line": n.lineno,
                                "note": "leaving the block waits for its threads"})
                elif c in LOCKS and is_async and not isinstance(e, ast.Call) and \
                        any(isinstance(x, ast.Await) for b in n.body for x in ast.walk(b)):
                    out.append({"family": "lock", "name": f"with {ast.unparse(e)[:40]} ({c})", "line": n.lineno,
                                "note": "a thread lock held across an await: another task that wants it stops the loop"})
            continue
        if not isinstance(n, ast.Call) or exc or isinstance(mod.parents.get(n), ast.Await) or _once(mod, n, fn):
            continue
        name = _canon(mod.al.resolve(n.func))
        fam = FUNCS.get(name) or ("cpu" if name in HEAVY else "")
        if name == "gzip.open":     # a compressed write is file work
            mode = n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "mode"), None)
            if isinstance(mode, ast.Constant) and set(str(mode.value)) & set("wax"):
                fam = "file"
        d = {"name": name, "line": n.lineno}
        if name == "time.sleep":
            try:
                d["sleep_s"] = float(_literal(n.args[0])) if n.args else None
            except (ValueError, TypeError, SyntaxError):
                d["sleep_s"] = None
            if d["sleep_s"] is not None and d["sleep_s"] < MIN_SLEEP_S:
                continue
        if not fam and isinstance(n.func, ast.Attribute):
            m, recv = n.func.attr, n.func.value
            c = mod.known(recv, fn)
            if c in OBJECTS and m in OBJECTS[c][1] and not _no_wait(n):
                fam = OBJECTS[c][0]
                d.update(name=f"{c}.{m}", verb=m, client=c)
            elif m in PATH_METHODS or (m == "glob" and n.args and isinstance(n.args[0], ast.Constant) and "**" in str(n.args[0].value)):
                fam, d["name"] = PATH_METHODS.get(m, "tree"), f"Path.{m}"
        if not fam and isinstance(n.func, ast.Name) and n.func.id == "open" and "open" not in mod.al.names and n.args \
                and not isinstance(n.args[0], ast.Constant):
            fam, d["name"] = "file", "open"
        if fam in INPUT_FAMILIES and _constant(mod, n, fn):
            continue
        if fam:
            out.append({**d, "family": fam, "note": "", "looped": _looped(mod, n, fn)})
    return sorted(out, key=lambda s: (ORDER.index(s["family"]), s["line"]))


class Repo:
    """The repository's synchronous functions, tied to calls by the rules in the module's text."""

    def __init__(self, root: Path, files: list[str], depth: int = 3):
        from .extract import Helpers
        self.root, self.depth = Path(root), depth
        self.files = [f for f in files if not is_test_path(f)]
        self.hx = Helpers(self.root)
        self.mods: dict[str, _Mod | None] = {}
        self._index = None
        self._reach: dict = {}

    def mod(self, rel: str) -> _Mod | None:
        if rel not in self.mods:
            self.mods[rel] = None
            src = read_text(self.root / rel)
            if src:
                try:
                    self.mods[rel] = _Mod(rel, src, ast.parse(src))
                    self.mods[rel].repo = self
                except (SyntaxError, ValueError, RecursionError):
                    pass
        return self.mods[rel]

    def hands_out(self, mod: _Mod, d) -> str:
        """The database connection a sync function of the repository returns or yields ('' for none): one it opens or
        takes from a pool, named or handed back as it is."""
        key = ("conn", mod.rel, d.lineno)
        if key not in self._reach:
            self._reach[key] = ""
            for n, _ in _own(d):
                if isinstance(n, (ast.Return, ast.Yield)) and n.value is not None:
                    v = n.value
                    got = mod.conn_value(v, d, True) or (mod.conn_of(v.id, d, helpers=False) if isinstance(v, ast.Name) else "")
                    if got:
                        self._reach[key] = got
                        break
        return self._reach[key]

    def index(self) -> tuple[dict, dict]:
        """(method name -> [(file, class)], class name -> [file]) over the repository's files, tests aside (by text)."""
        if self._index is None:
            methods, classes = {}, {}
            for rel in self.files:
                cls = ""
                for line in (read_text(self.root / rel) or "").splitlines():
                    if line[:1] not in (" ", "\t", "", "#", ")"):
                        m = re.match(r"class\s+(\w+)", line)
                        cls = m.group(1) if m else ""
                        if cls:
                            classes.setdefault(cls, []).append(rel)
                    elif cls:
                        m = re.match(r"(?: {4}|\t)def\s+(\w+)\s*\(", line)
                        if m:
                            methods.setdefault(m.group(1), []).append((rel, cls))
            self._index = (methods, classes)
        return self._index

    def _imported(self, mod: _Mod, name: str):
        """The file of the repository a name of `mod` is imported from, and the name there: (file, attr) or None."""
        try:
            got = self.hx.lf.mod(mod.rel).imports.get(name)
            if not got:
                return None
            module, attr, lvl = got
            if not (lvl or self.hx.lf.is_repo_top((module or "").split(".")[0], mod.rel)):
                return None
            f = self.hx.lf.repo_file(module, lvl, mod.rel)
            if f and attr and f.endswith("__init__.py"):
                sub = self.hx.lf.repo_file(f"{module}.{attr}" if module else attr, lvl, mod.rel)
                if sub:
                    return (sub, None)
            return (f, attr) if f else None
        except Exception:       # noqa: BLE001 -- a module that does not resolve: no tie
            return None

    def class_method(self, mod: _Mod, cls_name: str, m: str, depth: int = 3):
        """(module, def) of `Class.m` for a class `mod` names: its own, an imported one, or the only one of that name."""
        got = mod.method(cls_name, m, self, depth)
        if got:
            return got
        imp = self._imported(mod, cls_name)
        if imp is None and cls_name in mod.al.names:
            return None             # imported from a package: not a class of the repository
        files =[imp[0]] if imp and imp[1] else [f for f in self.index()[1].get(cls_name, [])][:2]
        if len(files) != 1 or files[0] == mod.rel:
            return None
        m2 = self.mod(files[0])
        return m2.method(imp[1] if imp and imp[1] else cls_name, m, self, depth) if m2 is not None else None

    def _type(self, mod: _Mod, recv, fn) -> str:
        """The class the code states for a receiver: `x = Class(...)`, a parameter's annotation, `self.x = Class(...)` or
        `self.x = param` with an annotated parameter, a class-level `x: Class`."""
        def ann(a) -> str:
            if a is None:
                return ""
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                return a.value.strip("'\" ").split("[")[-1].rstrip("]").split(".")[-1]
            if isinstance(a, ast.Subscript):
                return ann(a.slice)
            if isinstance(a, ast.BinOp):
                return ann(a.left) or ann(a.right)
            n = _name(a)
            return n if n[:1].isupper() and n not in ("Any", "Optional", "None") else ""

        def built(v) -> str:
            if isinstance(v, ast.Call):
                n = _name(v.func)
                return n if n[:1].isupper() else ""
            return ""

        def param(f, name) -> str:
            for a in f.args.posonlyargs + f.args.args + f.args.kwonlyargs:
                if a.arg == name:
                    return ann(a.annotation)
            return ""
        if isinstance(recv, ast.Name):
            for a in mod.assigned(fn)[0].get(recv.id, []):
                if built(a.value):
                    return built(a.value)
            return param(fn, recv.id)
        cls = mod.class_of(fn)
        if isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self" and cls is not None:
            _, attrs, anns = mod.assigned(cls)
            if ann(anns.get(recv.attr)):
                return ann(anns[recv.attr])
            for a in attrs.get(recv.attr, []):
                if built(a.value):
                    return built(a.value)
                if isinstance(a.value, ast.Name):
                    f = next((p for p in mod.cl.chain(a) if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
                    got = param(f, a.value.id) if f is not None else ""
                    if got:
                        return got
        return ""

    def _foreign(self, mod: _Mod, recv, fn) -> bool:
        """The receiver is built by a call of an imported package (`log = logging.getLogger()`, `self.db = pkg.Client()`):
        its methods are not the repository's, whatever their names."""
        if isinstance(recv, ast.Name):
            found = mod.assigned(fn)[0].get(recv.id, []) + mod.assigned(mod.tree)[0].get(recv.id, [])
            for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
                if a.arg == recv.id and a.annotation is not None and any(
                        isinstance(x, ast.Name) and x.id in mod.al.names and self._imported(mod, x.id) is None for x in ast.walk(a.annotation)):
                    return True         # a parameter typed as a package's class
        elif isinstance(recv, ast.Attribute) and _name(recv.value) == "self" and mod.class_of(fn) is not None:
            found = mod.assigned(mod.class_of(fn))[1].get(recv.attr, [])
        else:
            return False
        for a in found:
            head = a.value.func if isinstance(a.value, ast.Call) else None
            while isinstance(head, (ast.Attribute, ast.Call)):
                head = head.value if isinstance(head, ast.Attribute) else head.func
            if isinstance(head, ast.Name) and head.id in mod.al.names and self._imported(mod, head.id) is None:
                return True
        return False

    def _local_import(self, mod: _Mod, fn, name: str):
        """(file, def) of a function fn imports in its own body from a module of the repository (`from app.x import f`
        inside a method, the usual way round an import cycle)."""
        froms = fn.__dict__.get("_own_froms")
        if froms is None:
            froms = fn._own_froms = [n for n, _ in _own(fn) if isinstance(n, ast.ImportFrom)]
        for n in froms:
            if any((a.asname or a.name) == name for a in n.names):
                attr = next(a.name for a in n.names if (a.asname or a.name) == name)
                try:
                    if not (n.level or self.hx.lf.is_repo_top((n.module or "").split(".")[0], mod.rel)):
                        return None
                    f = self.hx.lf.repo_file(n.module, n.level, mod.rel)
                except Exception:       # noqa: BLE001 -- a module that does not resolve: no tie
                    return None
                m2 = self.mod(f) if f else None
                d = m2.funcs.get(attr) if m2 is not None else None
                return (f, d) if isinstance(d, ast.FunctionDef) else None
        return None

    def targets(self, mod: _Mod, fn, call, first: bool, getter: bool = False) -> list[tuple]:
        """[(module, sync def, how it was tied)] for a call in fn. `getter`: read for what it hands back, so a cached or
        start-up-named function (`connect()`, a cached pool getter) counts too."""
        f = call.func
        out = []
        if isinstance(f, ast.Name):
            got = self.hx.find(mod.rel, f.id) or self._local_import(mod, fn, f.id)
            if got:
                out.append((self.mod(got[0]), got[1], "a function of the repository"))
        elif isinstance(f, ast.Attribute):
            m, recv = f.attr, f.value
            base = recv.id if isinstance(recv, ast.Name) else ""
            cls = mod.class_of(fn)
            if base in ("self", "cls") and cls is not None:
                got = mod.method(cls.name, m, self)
                if got:
                    out.append((*got, "a method of the same class"))
            elif base and (base in mod.classes or base[:1].isupper()):
                got = self.class_method(mod, base, m)
                if got:
                    out.append((*got, f"a method of {base}"))
            elif base and (imp := self._imported(mod, base)) and not imp[1]:
                m2 = self.mod(imp[0])
                if m2 is not None and isinstance(m2.funcs.get(m), ast.FunctionDef):
                    out.append((m2, m2.funcs[m], "a function of the repository"))
            if not out and base not in ("self", "cls"):
                t = self._type(mod, recv, fn)
                got = self.class_method(mod, t, m) if t else None
                if got:
                    out.append((*got, f"the receiver is a {t}"))
            # by name alone: `self.m()` anywhere (the method is some class's of the repository); another receiver only for
            # the async function's own call, never a call's result (`Path(x).resolve()` is not the repository's `resolve`)
            by_name = base in ("self", "cls") or (first and isinstance(recv, (ast.Name, ast.Attribute)))
            if not out and by_name and not (base and (base in mod.al.names)) and not self._foreign(mod, recv, fn):
                owners = self.index()[0].get(m, [])
                if m not in GENERIC and len(owners) == 1:
                    m2 = self.mod(owners[0][0])
                    got = m2.method(owners[0][1], m, self) if m2 is not None else None
                    if got:
                        out.append((*got, f"only {owners[0][1]} defines {m}()"))
                elif first and owners and m not in BUILTIN and base not in ("self", "cls") and not self._type(mod, recv, fn) and \
                        (isinstance(recv, ast.Name) or _name(getattr(recv, "value", None)) == "self"):
                    # `store.read()` / `self.store.read()`, never `response.file.read()`; sample code's classes aside
                    named = [(r, c) for r, c in owners if _named_for(_name(recv), c) and not SAMPLE_PATH.search(r)]
                    for r, c in named if len(named) <= 3 else []:
                        m2 = self.mod(r)
                        got = m2.method(c, m, self) if m2 is not None else None
                        if got:
                            out.append((*got, f"the receiver is named for {c}"))
        return [(m2, d, via) for m2, d, via in out if m2 is not None and isinstance(d, ast.FunctionDef) and (getter or not _skip_fn(d))]

    def reach(self, mod: _Mod, d, depth: int) -> dict | None:
        """The first blocking call a sync function reaches: {sink, at: (file, line), path: [functions called on the way]}."""
        key = (mod.rel, d.lineno, depth)
        if key in self._reach:
            return self._reach[key]
        self._reach[key] = None          # a cycle ends here
        got = sinks(mod, d)
        if got:
            res = {"sink": got[0], "file": mod.rel, "path": []}
        else:
            res = None
            if depth > 1:
                for n, exc in _own(d):
                    if not isinstance(n, ast.Call) or exc or _once(mod, n, d):
                        continue
                    for m2, d2, _ in self.targets(mod, d, n, False):
                        r = self.reach(m2, d2, depth - 1)
                        if r:
                            res = {**r, "path": [f"{m2.qual(d2)} ({m2.rel}:{d2.lineno})"] + r["path"]}
                            break
                    if res:
                        break
        self._reach[key] = res
        return res


def _twin(mod: _Mod, d) -> str:
    """An async form of the same function next to it (`x_async`, `ax`, `async_x`)."""
    cls = mod.class_of(d)
    scope = cls.body if cls is not None else mod.tree.body
    names = {st.name for st in scope if isinstance(st, ast.AsyncFunctionDef)}
    return next((n for n in (f"{d.name}_async", f"a{d.name}", f"async_{d.name}", f"{d.name}_a") if n in names), "")


def _idiom(src: str) -> str:
    """How this file already moves work off the loop (the fix is worded the same way)."""
    for word in ("run_in_threadpool", "to_thread", "run_in_executor"):
        if word in src:
            return word
    return "to_thread"


_MEMO: dict = {}


def python_sites(root: Path, files: list[str], depth: int = 3) -> list[dict]:
    """Sites of both kinds: `kind` is `calls` when the sink is one the calls kind replays (always through a helper: the
    direct ones are its own), else `loop`."""
    key = (str(root), len(files), hash(tuple(files)), depth)
    if key in _MEMO:
        return _MEMO[key]
    repo = Repo(Path(root), list(files), depth)
    out: list[dict] = []
    for rel in repo.files:
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        mod = repo.mod(rel)
        if mod is None:
            continue
        groups: dict = {}
        for fn in (n for n in ast.walk(mod.tree) if isinstance(n, ast.AsyncFunctionDef)):
            aside = f"in a start-up function ({fn.name})" if STARTUP_NAMES.search(fn.name or "") else \
                f"in a shut-down function ({fn.name})" if TEARDOWN.search(fn.name or "") else ""
            hits = []
            direct = sinks(mod, fn)
            for s in direct:
                if s["family"] in CALLS_FAMILIES and (s["name"] in FUNCS or s["family"] == "http"):
                    continue            # written in the async function itself: the calls kind's own site
                hits.append((s["line"], {"sink": s, "file": rel, "path": [], "target": None, "via": "", "looped": bool(s.get("looped"))}))
            taken = {s["line"] for s in direct}
            for n, exc in _own(fn):
                if not isinstance(n, ast.Call) or exc or n.lineno in taken or isinstance(mod.parents.get(n), ast.Await) or _once(mod, n, fn):
                    continue
                got = [(m2, d2, via, repo.reach(m2, d2, depth)) for m2, d2, via in repo.targets(mod, fn, n, True)]
                if any(via.startswith("the receiver is named") for _, _, via, _ in got) and not all(r for _, _, _, r in got):
                    continue            # several classes are named so and not every one blocks: the code does not say which
                for m2, d2, via, r in got:
                    if r:
                        hits.append((n.lineno, {**r, "target": (m2, d2), "via": via, "looped": _looped(mod, n, fn), "callee": ast.unparse(n.func)[:60]}))
                        taken.add(n.lineno)
                        break
            for ln, hit in sorted(hits, key=lambda h: h[0]):
                s = hit["sink"]
                tgt = hit["target"]
                # one finding per file and cause: the class whose methods block, else the blocking line itself
                tcls = tgt[0].class_of(tgt[1]) if tgt else None
                gkey = (s["family"] in CALLS_FAMILIES, (tgt[0].rel, tcls.name) if tcls is not None else (hit["file"], s["line"]) if tgt
                        else ("", s["name"]), aside)
                if gkey in groups:
                    groups[gkey]["also"].append({"line": ln, "function": fn.name, "code": mod.code(ln)})
                    continue
                cls = mod.class_of(fn)
                smod = repo.mod(hit["file"])
                through = None
                if tgt:
                    through = {"name": tgt[0].qual(tgt[1]), "file": tgt[0].rel, "line": tgt[1].lineno, "at": tgt[1].lineno, "via": hit["via"],
                               "twin": _twin(tgt[0], tgt[1])}
                site = {"file": rel, "line": ln, "end_line": ln, "language": "python",
                        "runtime": "python", "symbol": f"{cls.name}.{fn.name}" if cls is not None else fn.name, "function": fn.name,
                        "kind": "calls" if s["family"] in CALLS_FAMILIES else "loop", "scenario": "loop_blocking", "family": s["family"],
                        "call": s["name"], "code": mod.code(ln), "text": f"loop_blocking:{s['name']}:{mod.code(ln)}",
                        "in_async": True, "in_function": True, "aside": aside, "in_loop": bool(hit.get("looped")),
                        "through": through, "path": hit["path"][:6],
                        "sink": {"name": s["name"], "file": hit["file"], "line": s["line"], "code": smod.code(s["line"]) if smod else "",
                                 "note": s.get("note") or "", **{k: s[k] for k in ("sleep_s", "verb", "client") if s.get(k) is not None}},
                        "idiom": _idiom(src), "callee": hit.get("callee") or "", "also": []}
                groups[gkey] = site
                out.append(site)
    _MEMO.clear()
    _MEMO[key] = out
    return out


def fix_words(s: dict) -> str:
    """The change, in the code's own idiom."""
    t, fam = s.get("through") or {}, s.get("family")
    name = (t.get("name") or (s.get("sink") or {}).get("name") or "the call").split(".")[-1]
    if t.get("twin"):
        recv = ".".join(str(s.get("callee") or "").split(".")[:-1])
        return f"await {recv + '.' if recv else ''}{t['twin']}(...): the async form is already there, next to {name}()"
    if fam == "lock":
        return ("take the lock without stopping the loop: `await asyncio.to_thread(lock.acquire)`, or poll "
                "`lock.acquire(blocking=False)` with `await asyncio.sleep(...)`; an `asyncio.Lock` when one loop owns it")
    if fam == "sleep" and not t:
        return "await asyncio.sleep(...)"
    sink = (s.get("sink") or {}).get("name") or ""
    # what to hand to the thread: the helper as the code calls it, a module function by its name, else the call itself
    what = f"{s['callee']}, ..." if t and s.get("callee") else f"{sink}, ..." if sink in FUNCS or sink in HEAVY else "lambda: <this call>"
    how = {"run_in_threadpool": f"await run_in_threadpool({what})", "run_in_executor": f"await loop.run_in_executor(None, {what})"}.get(
        s.get("idiom") or "", f"await asyncio.to_thread({what})")
    if fam == "db":
        return ("the library's async session or driver (an AsyncSession, an async pool); never hand a sync session or "
                "connection to another thread")
    if fam == "http":
        how += ", or an async client (httpx.AsyncClient)"
    elif fam == "process":
        how += ", or asyncio.create_subprocess_exec(...)"
    elif fam in ("cpu", "parse", "compute"):
        how += " (a process pool if the library holds the GIL)"
    return how


def evidence_words(s: dict) -> str:
    """Where the blocking call is and how the async function reaches it."""
    sk, t = s.get("sink") or {}, s.get("through") or {}
    at = f"{sk.get('name')} at {sk.get('file')}:{sk.get('line')}"
    if not t:
        return at
    steps = [f"{t.get('name')}() ({t.get('file')}:{t.get('line')}; {t.get('via')})"] + list(s.get("path") or [])
    return f"{' -> '.join(steps)} -> {at}"


__all__ = ["python_sites", "fix_words", "evidence_words", "FAMILY_WORDS", "CALLS_FAMILIES"]
