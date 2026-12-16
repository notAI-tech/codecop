"""Discovery of the loop kind (Python, `ast`; nothing is imported or run): a call from the codec table (codecs.py) inside an
`async def` whose argument holds what a request carries, in the same function: a parameter of the handler, `await
request.body()` / `.json()` / `.read()` / `.form()`, a field or an item of one, or a value assigned from those; per item
when the call is inside a loop over such a value (`in_loop`).

Bytes that came from elsewhere count too (`source`): what an awaited download hands back (the awaited call, or the function
it hands to a thread runner, is named for a download, an attachment, a blob, media or a file's content) and a file read
(`.read_bytes()` / `.read_text()`). Their size is not a request's: it is the cap the code states (`bound`), else unknown.

Set aside here (counted by the rules): a call inside a lambda or nested function (run elsewhere: `to_thread`,
`run_in_executor`, `run_in_threadpool`; "already offloaded"), a start-up function. A length check of the same value before
the call (`if len(data) > MAX: raise ...`) is kept as the site's `bound` with its line.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ... import pywalk
from ...discover.base import read_text
from ... import expected
from ..calls.extract import STARTUP_NAMES, _Aliases, _canon, _literal
from .codecs import ADAPTER_METHODS, CODECS, PASSLIB_METHODS, PYDANTIC_METHODS, size_key

TRIGGER = re.compile(r"base64|json|hashlib|hmac|zlib|gzip|bz2|lzma|csv|yaml|xml\.etree|ElementTree|model_validate|TypeAdapter|bcrypt|"
                     r"passlib|binascii|fromhex|PIL|pypdf|BeautifulSoup|read_csv|tiktoken|openpyxl")
REQUEST_READS = {"body", "json", "read", "form", "text", "content", "receive_text", "receive_bytes", "receive_json", "receive"}
# parameter markers (the framework's own): injected values, request objects read through their methods, small values
INJECTED_MARKS = {"Depends", "Security", "BackgroundTasks", "Response", "Session", "AsyncSession", "Connection", "AsyncConnection",
                  "HTTPAuthorizationCredentials", "SecurityScopes", "Provide", "Inject", "State"}
REQUEST_OBJECTS = {"Request", "WebSocket", "UploadFile", "HTTPConnection", "BaseRequest", "StreamReader", "FormData"}
SMALL_MARKS = {"Header", "Cookie", "Path", "int", "float", "bool", "UUID", "datetime", "date"}
# work in a helper the loop kind follows from a handler: a codec, a key-derivation or password hash, a loop over the argument
HELPER_CALLS = {"hashlib.pbkdf2_hmac", "hashlib.scrypt", "bcrypt.hashpw", "bcrypt.checkpw", "bcrypt.kdf", "argon2.PasswordHasher.hash"}
PW_OBJECTS = ("CryptContext", "PasswordHash", "PasswordHasher", "BcryptHasher", "Argon2Hasher")
DOWNLOAD = re.compile(r"(?i)download|attachment|blob|media|read_file|file_content|file_bytes|content_bytes|get_object|get_file")
RUNNER = re.compile(r"(?i)(to_thread|run_in_executor|run_in_threadpool|run_sync|^run_\w+|_call)$")
FILE_READS = {"read_bytes", "read_text"}
OFFLOAD = re.compile(r"(^|\.)(to_thread|run_in_executor|run_in_threadpool|run_sync|submit|map|defer_to_thread|sync_to_async)$")
SKIP_PARAMS = {"self", "cls"}


def upstream(e) -> str:
    """'downloaded bytes' | 'a file read' | '' : what a call hands back, by its own name or the function it hands to a runner."""
    if not isinstance(e, ast.Call):
        return ""
    last = _func_name(e)
    if last in FILE_READS:
        return "a file read"
    refs = [last]
    if RUNNER.search(last):
        refs += [a.attr if isinstance(a, ast.Attribute) else a.id for a in e.args[:2] if isinstance(a, (ast.Attribute, ast.Name))]
    return "downloaded bytes" if any(DOWNLOAD.search(r) for r in refs) else ""


def _func_name(n) -> str:
    f = n.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def python_sites(root: Path, files: list[str], helpers: bool = True) -> list[dict]:
    from ... import filecache
    out: list[dict] = []
    hx = Helpers(Path(root)) if helpers else None
    # what a file's sites read of other files (a helper it calls, a constant it imports): looked up again before a kept
    # entry is used
    probes = {"loop.helper": lambda rel, name: _helper_info(hx, rel, name), "loop.constant": lambda rel, name: hx.constant(rel, name)}

    def one(rel: str, src: str) -> list[dict]:
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            return []
        try:
            return _file(rel, src, tree, hx)
        except RecursionError:
            return []

    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not (TRIGGER.search(src) or (hx is not None and "async def" in src)):
            continue
        out.extend(filecache.cached("loop.py.file", rel, src, lambda rel=rel, src=src: one(rel, src), extra=bool(helpers),
                                    probes=probes))
    return out


def _helper_info(hx, rel: str, name: str) -> dict | None:
    """The sync helper `name` as `rel` sees it and the CPU work its body does on its one argument: {name, file, line, work,
    family}, or None (not a helper of the repository, more than one required argument, no work)."""
    found = hx.find(rel, name)
    if not found:
        return None
    f, fn2 = found
    req = [a for a in fn2.args.posonlyargs + fn2.args.args if a.arg not in SKIP_PARAMS]
    if len(req) - len(fn2.args.defaults) != 1 or fn2.args.kwonlyargs and len([d for d in fn2.args.kw_defaults if d is None]):
        return None
    work = hx.work(f, fn2)
    if not work:
        return None
    return {"name": fn2.name, "file": f, "line": fn2.lineno, "work": work[:80], "family": _helper_family(fn2, work)}


PASSWORD_NAME = re.compile(r"pass|pwd|secret", re.I)


def _helper_family(fn2, work: str) -> str:
    a = next((a for a in fn2.args.posonlyargs + fn2.args.args if a.arg not in SKIP_PARAMS), None)
    ann = ast.unparse(a.annotation) if a is not None and a.annotation is not None else ""
    if (a is not None and PASSWORD_NAME.search(a.arg)) or re.search(r"pbkdf2|scrypt|bcrypt|hash|verify|checkpw", work) and "a loop" not in work \
            and not work.startswith(("hashlib.sha", "hashlib.md5", "hashlib.blake")):
        return "password"
    if ann in ("bytes", "bytearray"):
        return "bytes"
    if ann.startswith(("dict", "list", "Dict", "List")):
        return "json"
    if ann == "str":
        return "text"
    return "bytes"


def _file(rel: str, src: str, tree, hx=None) -> list[dict]:
    functions = [n for n in pywalk.statements(tree) if isinstance(n, ast.AsyncFunctionDef)]
    if not functions:
        return []
    al = _Aliases(tree)
    lines = src.splitlines()
    consts = expected.module_constants(tree)
    limits = expected.file_limits(rel, tree, consts)
    parents = pywalk.parents(tree)
    imports_pydantic = "pydantic" in src
    # module-level objects whose methods are codecs: a passlib context with bcrypt, a pydantic TypeAdapter
    passlib_ctx, adapters, ctx_rounds = set(), set(), {}
    for st in tree.body:
        if isinstance(st, ast.Assign) and isinstance(st.value, ast.Call):
            name = _canon(al.resolve(st.value.func))
            tg = [t.id for t in st.targets if isinstance(t, ast.Name)]
            if name.endswith("CryptContext") and "bcrypt" in ast.unparse(st.value):
                passlib_ctx |= set(tg)
                for k in st.value.keywords:
                    if k.arg == "bcrypt__rounds":
                        try:
                            ctx_rounds.update({t: int(_literal(k.value)) for t in tg})
                        except (ValueError, TypeError, SyntaxError):
                            pass
            elif name in ("pydantic.TypeAdapter",):
                adapters |= set(tg)
    from ... import filecache

    def helper_of(n):
        if hx is None or not isinstance(n.func, ast.Name) or len(n.args) != 1 or n.keywords:
            return None
        info = filecache.probe("loop.helper", lambda r, name: _helper_info(hx, r, name), rel, n.func.id)
        return {**info, "arg": n.args[0]} if info else None

    out: list[dict] = []
    for fn in functions:
        out.extend(_function(rel, fn, al, lines, parents, consts, limits, passlib_ctx, adapters, ctx_rounds, imports_pydantic,
                             helper_of if hx is not None else None, (lambda name: filecache.probe("loop.constant", hx.constant, rel, name)) if hx is not None else None))
    return out


def _symbol(fn, parents) -> str:
    names = [fn.name]
    p = parents.get(fn)
    while p is not None:
        if isinstance(p, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(p.name)
            break
        p = parents.get(p)
    return ".".join(reversed(names))


def _own_nodes(fn):
    """The nodes of fn's body, not descending into nested functions, lambdas or classes (yielded with a flag)."""
    stack = [(c, False) for c in reversed(fn.body)]
    while stack:
        n, nested = stack.pop()
        yield n, nested
        inner = nested or isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef))
        for c in reversed(list(ast.iter_child_nodes(n))):
            stack.append((c, inner))


def param_kinds(fn) -> dict[str, str]:
    """What each parameter of a handler is, by the framework's own markers (FastAPI/Starlette/Litestar/aiohttp shapes):
    `request` (a body, form, file, query value: what a client sends), `request_object` (a Request, WebSocket or
    UploadFile: request data only through its reads), `injected` (Depends, Security, a session, background tasks),
    `small` (a header, cookie or path value; an int, float or bool)."""
    out: dict[str, str] = {}
    args = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
    defaults = [None] * (len(fn.args.posonlyargs + fn.args.args) - len(fn.args.defaults)) + list(fn.args.defaults) + list(fn.args.kw_defaults)
    for a, d in zip(args, defaults):
        if a.arg in SKIP_PARAMS:
            continue
        ann = a.annotation
        marks = set()
        for x in ([d] if d is not None else []) + ([ann] if ann is not None else []):
            for c in ast.walk(x):
                if isinstance(c, ast.Call):
                    marks.add(_func_name(c))
                elif isinstance(c, ast.Name):
                    marks.add(c.id)
                elif isinstance(c, ast.Attribute):
                    marks.add(c.attr)
        if marks & INJECTED_MARKS:
            out[a.arg] = "injected"
        elif marks & REQUEST_OBJECTS:
            out[a.arg] = "request_object"
        elif marks & SMALL_MARKS:
            out[a.arg] = "small"
        else:
            out[a.arg] = "request"
    if fn.args.vararg:
        out[fn.args.vararg.arg] = "request"
    return out


def _function(rel, fn, al, lines, parents, consts, limits, passlib_ctx, adapters, ctx_rounds, imports_pydantic, helpers=None,
              imported=None) -> list[dict]:
    kinds_ = param_kinds(fn)
    params = {p for p, k in kinds_.items() if k in ("request", "request_object")}
    typed = {p for p, k in kinds_.items() if k == "request_object" and fn.args}
    flows: dict[str, str] = {p: f"parameter {p}" for p, k in kinds_.items() if k == "request"}
    from_param: dict[str, tuple[str, bool]] = {p: (p, False) for p in flows}
    in_loop: set[str] = set()
    srcs: dict[str, str] = {}       # names holding bytes from elsewhere: "download" | "file"

    def src_of(e) -> str:
        for c in ast.walk(e):
            if isinstance(c, ast.Name) and c.id in srcs:
                return srcs[c.id]
            up = upstream(c)
            if up:
                return "download" if up == "downloaded bytes" else "file"
        return ""

    def origin(e) -> str:
        """What request-held value an expression is ('' when none)."""
        if isinstance(e, ast.Await):
            e = e.value
            if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in REQUEST_READS:
                base = e.func.value
                if isinstance(base, ast.Name) and (base.id in params or base.id in flows):
                    return f"await {ast.unparse(e)[:60]}"
            up = upstream(e)
            return f"{up} ({ast.unparse(e)[:50]})" if up else ""
        if isinstance(e, ast.Name):
            return flows.get(e.id, "")
        if isinstance(e, (ast.Attribute, ast.Subscript)):
            return origin(e.value) and f"{ast.unparse(e)[:60]}"
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("encode", "decode", "strip", "get",
                                                                                             "model_dump", "dict", "model_dump_json", "json"):
            return origin(e.func.value) and f"{ast.unparse(e)[:60]}"
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "pop" and src_of(e.func.value):
            return origin(e.func.value) and f"{ast.unparse(e)[:60]}"
        if isinstance(e, ast.Call) and _func_name(e) in FILE_READS:
            return f"a file read ({ast.unparse(e)[:50]})"
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in ("bytes", "str") and e.args:
            return origin(e.args[0])
        if isinstance(e, ast.Call):
            # what a codec makes of a request-held value is request-sized too (decoded bytes, a parsed document)
            name, inner = _codec(e, al, passlib_ctx, adapters, imports_pydantic)
            if name and inner is not None and (codecs_out := origin(inner)):
                return f"{name} of {codecs_out}"[:80]
            if isinstance(e.func, ast.Attribute) and e.func.attr in ("hexdigest", "digest") and isinstance(e.func.value, ast.Call):
                return ""
        return ""

    # one pass in source order: names assigned from request-held values; loop variables over them
    for n, nested in sorted(((n, nested) for n, nested in _own_nodes(fn) if not nested),
                            key=lambda x: getattr(x[0], "lineno", getattr(x[0].iter, "lineno", 0) if isinstance(x[0], ast.comprehension) else 0)):
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and getattr(n, "value", None) is not None:
            o = origin(n.value)
            if o:
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    if isinstance(t, ast.Name):
                        flows[t.id] = o
                        from_param[t.id] = _param_of(n.value, from_param, params, typed)
                        if src_of(n.value):
                            srcs[t.id], from_param[t.id] = src_of(n.value), ("", False)
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            o = origin(n.iter)
            if o:
                for t in ast.walk(n.target):
                    if isinstance(t, ast.Name):
                        flows[t.id] = f"each item of {o}"[:80]
                        from_param[t.id] = _param_of(n.iter, from_param, params, typed)
                        if src_of(n.iter):
                            srcs[t.id], from_param[t.id] = src_of(n.iter), ("", False)
                        in_loop.add(t.id)
    out = []
    sym = None
    for n, nested in _own_nodes(fn):
        if not isinstance(n, ast.Call):
            continue
        call, arg = _codec(n, al, passlib_ctx, adapters, imports_pydantic)
        helper = None
        if (not call or arg is None) and helpers is not None and not nested:
            helper = helpers(n)
            if helper:
                call, arg = "helper", helper["arg"]
        if not call or arg is None:
            continue
        o = origin(arg)
        if not o:
            continue
        src_kind = src_of(arg)
        if src_kind and (helper or CODECS[call]["input"] == "object"):
            continue        # what a download call hands back is only taken as bytes where a codec reads bytes or text
        pfrom = ("", False) if src_kind else _param_of(arg, from_param, params, typed)
        sym = sym or _symbol(fn, parents)
        aside = ""
        if nested:
            aside = "already offloaded (inside a function passed elsewhere)" if _offloaded(n, fn, parents) else "inside a nested function"
        elif STARTUP_NAMES.search(fn.name or ""):
            aside = f"in a start-up function ({fn.name})"
        base = _base_name(arg)
        looped = base in in_loop or _inside_loop(n, fn, parents, flows)
        bound = _bound(fn, n, base, consts, imported)
        if not bound and src_kind and isinstance(arg, ast.Subscript) and isinstance(arg.slice, ast.Slice) and arg.slice.lower is None \
                and isinstance(arg.slice.upper, ast.Constant) and isinstance(arg.slice.upper.value, int) and arg.slice.upper.value > 0:
            bound = (arg.slice.upper.value, n.lineno)       # `data[:N]`: the code cuts it
        rounds = None
        if call.startswith(("bcrypt.", "passlib.")):
            rounds = _rounds(n, al, fn, ctx_rounds)
        ln = n.lineno
        key = size_key(call) if not helper else helper_size_key(o, helper)
        if src_kind and key == "body_bytes":
            key = "file_bytes"
        code_limits = ([{"key": key, "value": bound[0], "ref": f"{rel}:{bound[1]}", "name": "length check"}] if bound and key else []) \
            + [x for x in limits if x["key"] == key]
        out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                    "symbol": sym, "function": fn.name, "scenario": "loop_codec",
                    "call": call if not helper else f"{helper['name']}()", "lib": CODECS[call]["lib"] if not helper else "",
                    "light": CODECS[call]["light"] if not helper else False, "helper": {k: v for k, v in (helper or {}).items() if k != "arg"} or None,
                    "param": pfrom[0], "typed_request": pfrom[1], "size_key": key, "text": f"loop:{call}:{(lines[ln - 1].strip() if 0 < ln <= len(lines) else '')[:160]}",
                    "code": (lines[ln - 1].strip() if 0 < ln <= len(lines) else "")[:160], "in_async": True, "in_function": True,
                    "arg": o[:80], "source": src_kind, "in_loop": bool(looped), "bound": bound[0] if bound else None,
                    "bound_line": f"{rel}:{bound[1]}" if bound else "", "rounds": rounds, "aside": aside, "code_limits": code_limits[:4]})
    return out


def _param_of(e, from_param: dict, params: set, typed: set) -> tuple[str, bool]:
    """(the handler parameter an expression's value comes from, whether that parameter is a typed request object)."""
    for c in ast.walk(e):
        if isinstance(c, ast.Name):
            if c.id in from_param:
                return from_param[c.id]
            if c.id in params:
                return c.id, c.id in typed
    return "", False


def helper_size_key(origin: str, helper: dict) -> str:
    if helper.get("family") == "password":
        return ""
    if helper.get("family") == "json":
        return "body_bytes"
    if helper.get("family") == "text":
        return "text_chars"
    return "file_bytes" if "file" in origin or "read" in origin else "body_bytes"


class Helpers:
    """Sync helpers of the repository an async handler calls with request data: same-file functions and functions imported
    from another module of the repository (resolved by lift.Lifter's module rules; nothing is imported)."""

    def __init__(self, root: Path):
        from ...lift import Lifter
        self.lf = Lifter(root)
        self.memo: dict = {}

    def find(self, rel: str, name: str):
        """(file, FunctionDef) of a top-level sync function `name` as seen from `rel`, or None."""
        key = (rel, name)
        if key in self.memo:
            return self.memo[key]
        out = None
        try:
            m = self.lf.mod(rel)
            node = m.defs.get(name)
            if isinstance(node, ast.FunctionDef):
                out = (rel, node)
            elif name in m.imports:
                mod_, attr, lvl = m.imports[name]
                if attr and (lvl or self.lf.is_repo_top((mod_ or "").split(".")[0], rel)):
                    f = self.lf.repo_file(mod_, lvl, rel)
                    if f and attr == name:
                        n2 = self.lf.mod(f).defs.get(attr)
                        if isinstance(n2, ast.FunctionDef):
                            out = (f, n2)
        except Exception:       # noqa: BLE001 -- a module that does not parse: no helper
            out = None
        self.memo[key] = out
        return out

    def constant(self, rel: str, name: str) -> int | None:
        """The whole-number value of a constant `rel` imports by name from another module of the repository."""
        try:
            got = self.lf.mod(rel).imports.get(name)
            if not got or not got[1]:
                return None
            mod_, attr, lvl = got
            f = self.lf.repo_file(mod_, lvl, rel) if (lvl or self.lf.is_repo_top((mod_ or "").split(".")[0], rel)) else None
            v = expected.module_constants(self.lf.mod(f).tree).get(attr) if f else None
            return v[0] if v else None
        except Exception:       # noqa: BLE001 -- a module that does not parse: no constant
            return None

    def work(self, f: str, fn) -> str:
        """What CPU work the helper's body does on its first parameter ('' when none)."""
        try:
            m = self.lf.mod(f)
        except Exception:       # noqa: BLE001
            return ""
        al = _Aliases(m.tree)
        pw = {t.id for st in m.tree.body if isinstance(st, ast.Assign) and isinstance(st.value, ast.Call)
              and _func_name(st.value).endswith(PW_OBJECTS) for t in st.targets if isinstance(t, ast.Name)}
        pw |= {st.target.id for st in m.tree.body if isinstance(st, ast.AnnAssign) and isinstance(st.value, ast.Call)
               and isinstance(st.target, ast.Name) and _func_name(st.value).endswith(PW_OBJECTS)}
        first = next((a.arg for a in fn.args.posonlyargs + fn.args.args if a.arg not in SKIP_PARAMS), "")
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                name = _canon(al.resolve(c.func))
                if name in CODECS or name in HELPER_CALLS:
                    return name
                f_ = c.func
                if isinstance(f_, ast.Attribute) and f_.attr in ("hash", "verify", "hashpw", "checkpw") and isinstance(f_.value, ast.Name) \
                        and (f_.value.id in pw or _func_name_of(f_.value.id, m).endswith(PW_OBJECTS)):
                    return f"{f_.value.id}.{f_.attr}"
            if isinstance(c, (ast.For, ast.comprehension)) and first and _base_name(c.iter) == first:
                return "a loop over the argument"
        return ""


def _func_name_of(name: str, m) -> str:
    node = m.defs.get(name)
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
        return _func_name(node.value)
    return ""


def _codec(n, al, passlib_ctx, adapters, imports_pydantic) -> tuple[str, object]:
    """(the codec's table name, the argument expression that carries the data) or ('', None)."""
    name = _canon(al.resolve(n.func))
    f = n.func
    if name in CODECS:
        if name == "hmac.new":
            return name, (n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "msg"), None))
        return name, (n.args[0] if n.args else next((k.value for k in n.keywords if k.arg in ("s", "data", "string", "obj", "stream")), None))
    if isinstance(f, ast.Attribute):
        if f.attr == "fromhex" and isinstance(f.value, ast.Name) and f.value.id == "bytes":
            return "bytes.fromhex", (n.args[0] if n.args else None)
        if f.attr in PYDANTIC_METHODS and imports_pydantic and isinstance(f.value, (ast.Name, ast.Attribute)):
            return PYDANTIC_METHODS[f.attr], (n.args[0] if n.args else None)
        if f.attr in ADAPTER_METHODS and isinstance(f.value, ast.Name) and f.value.id in adapters:
            return ADAPTER_METHODS[f.attr], (n.args[0] if n.args else None)
        if f.attr in PASSLIB_METHODS and isinstance(f.value, ast.Name) and f.value.id in passlib_ctx:
            return PASSLIB_METHODS[f.attr], (n.args[0] if n.args else None)
    return "", None


def _base_name(e) -> str:
    while isinstance(e, (ast.Attribute, ast.Subscript, ast.Call, ast.Await)):
        e = e.func.value if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) else \
            (e.args[0] if isinstance(e, ast.Call) and e.args else getattr(e, "value", None))
        if e is None:
            return ""
    return e.id if isinstance(e, ast.Name) else ""


def _offloaded(n, fn, parents) -> bool:
    """The nested function or lambda holding n is passed to to_thread / run_in_executor / ... (or named and passed)."""
    p, holder = parents.get(n), None
    while p is not None and p is not fn:
        if isinstance(p, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
            holder = p
        p = parents.get(p)
    if holder is None:
        return False
    for c in ast.walk(fn):
        if isinstance(c, ast.Call) and OFFLOAD.search(ast.unparse(c.func)):
            for a in list(c.args) + [k.value for k in c.keywords]:
                if a is holder or (isinstance(a, ast.Name) and getattr(holder, "name", None) == a.id):
                    return True
                if isinstance(a, ast.Call) and getattr(a.func, "id", "") == "partial" and a.args and isinstance(a.args[0], ast.Name) \
                        and getattr(holder, "name", None) == a.args[0].id:
                    return True
    return False


def _inside_loop(n, fn, parents, flows) -> bool:
    p = parents.get(n)
    while p is not None and p is not fn:
        if isinstance(p, (ast.For, ast.AsyncFor, ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
            it = p.iter if isinstance(p, (ast.For, ast.AsyncFor)) else p.generators[0].iter
            if _base_name(it) in flows:
                return True
        p = parents.get(p)
    return False


def _bound(fn, call, base: str, consts: dict, imported=None) -> tuple[int, int] | None:
    """A length check of the same value before the call that stops the request (or skips the item): `if len(x) > N:
    raise|return|continue`, `if x.size > N`, `if len(x) >= MAX`. (N, line) with N a literal, a module constant, or a
    constant imported by name from another module of the repository (`imported`: name -> value)."""
    if not base:
        return None
    for st in ast.walk(fn):
        if not isinstance(st, ast.If) or st.lineno >= call.lineno:
            continue
        if not any(isinstance(b, (ast.Raise, ast.Return, ast.Continue)) for b in ast.walk(ast.Module(body=st.body, type_ignores=[]))):
            continue
        t = st.test
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.Gt, ast.GtE)):
            left, right = t.left, t.comparators[0]
            measured = (isinstance(left, ast.Call) and getattr(left.func, "id", "") == "len" and left.args and _base_name(left.args[0]) == base) \
                or (isinstance(left, ast.Attribute) and left.attr in ("size", "length", "content_length") and _base_name(left) == base)
            if not measured:
                continue
            v = expected.evaluate(right)
            if v is None and isinstance(right, ast.Name) and right.id in consts:
                v = consts[right.id][0]
            if v is None and isinstance(right, ast.Attribute) and right.attr in consts:
                v = consts[right.attr][0]
            if v is None and isinstance(right, ast.Name) and imported is not None:
                v = imported(right.id)
            if v is not None and v > 0:
                return v, st.lineno
    return None


def _rounds(n, al, fn, ctx_rounds) -> int | None:
    """bcrypt's cost factor when the code names one: gensalt(rounds=N) / gensalt(N) in the call or the function, or the
    passlib context's bcrypt__rounds."""
    f = n.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ctx_rounds:
        return ctx_rounds[f.value.id]
    for c in ast.walk(fn):
        if isinstance(c, ast.Call) and _canon(al.resolve(c.func)) == "bcrypt.gensalt":
            for a in list(c.args[:1]) + [k.value for k in c.keywords if k.arg == "rounds"]:
                try:
                    v = int(_literal(a))
                    if 4 <= v <= 20:
                        return v
                except (ValueError, TypeError, SyntaxError):
                    pass
    return None


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    files = list((by_lang or {}).get("python") or [])
    try:
        return python_sites(Path(root), files)
    except Exception as e:      # noqa: BLE001
        if log:
            log(f"loop: python extraction stopped ({type(e).__name__}: {e})")
        return []
