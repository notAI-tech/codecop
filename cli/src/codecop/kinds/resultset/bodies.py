"""Uploads and downloads held in memory: a second family of the resultset kind (docs/kinds.md "bodies held in memory").

One shape only: a whole body is read into memory and then copied, unchanged, to a sink (a file, an object store, another
HTTP request). Only that use has a streamed form with the same output. A body that is parsed, hashed, returned or handed to
a library whole is not a site. Nothing is said about a missing size limit: limits live in middleware, routers and proxies
this module does not trace.

Sources, read from the framework's own types (never from a variable's name):

  Python  `x = await f.read()` where `f` is a parameter annotated `UploadFile` (FastAPI / Starlette); `r.content` where
          `r` comes from a `requests` or `httpx` call, or from a session or client made of them in the same function
  Node    `file.buffer` / `req.file.buffer` in a file that sets up multer with `memoryStorage()`;
          `Buffer.from(await x.arrayBuffer())`, `await x.arrayBuffer()` and `Buffer.concat(...)` bound to a name

The sink is a write, a put or a send that takes the value as it is: in the same function, or one call away in a function
of the same file (Python) or of the repository (Node, found by its name), also through `asyncio.to_thread`.

Proof level replay (`run_bodies.py`, `run_bodies.js`): a generated body of the plausible size, copied whole and in chunks,
each in its own process; the peak memory of the copy and a hash of what the sink received, at two sizes. The size is the
cap the code states (a limit named as an upload, file or body limit, or multer's `limits.fileSize`), or a person's note.
Without one the finding is Flagged with an open question, never a win. The framework has already received the upload
(spooled to disk, or in memory): the saving measured is the handler's own copy, a lower bound.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .. import finding, measure as kmeasure, outcome, proof, sameness
from ... import expected
from ...discover.base import read_text
from ..calls.harness import child_env
from ..calls.measure import Cache
from . import measure as M

HERE = Path(__file__).parent
VERSION = "1"
PY_TRIGGER = re.compile(r"UploadFile|\.content\b")
WRITE_METHODS = {"write": "file", "write_bytes": "file", "put_object": "object_store", "upload_fileobj": "object_store",
                 "upload_blob": "object_store", "upload_from_string": "object_store", "put": "object_store", "put_bytes": "object_store"}
HTTP_SEND = {"post", "put", "patch", "request"}
THREAD_CALLS = {"to_thread", "run_in_threadpool", "run_in_executor"}
FIX = {"upload_read": "copy in chunks: `while chunk := await file.read(1 << 20): out.write(chunk)` (or `shutil.copyfileobj(file.file, out)`)",
       "download_content": "ask for a stream (`stream=True` and `iter_content`, or `client.stream(...)` and `iter_bytes`) and write each chunk",
       "multer_memory": "for this route, an upload storage that streams to the sink instead of memoryStorage",
       "array_buffer": "pipe the request's body stream to the sink (`pipeline(stream, sink)`)",
       "buffer_concat": "pipe the stream to the sink instead of joining its chunks (`pipeline(stream, sink)`)"}


# --- Python ------------------------------------------------------------------------------------------------------------------

def _own(fn):
    stack = list(reversed(fn.body))
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(n))))


def _parents(fn) -> dict:
    return {c: p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}


def _http_clients(fn) -> set[str]:
    """Names bound in fn to a `requests` session or an `httpx` client."""
    out = {"requests", "httpx"}
    for n in _own(fn):
        pairs = []
        if isinstance(n, (ast.With, ast.AsyncWith)):
            pairs = [(i.optional_vars, i.context_expr) for i in n.items]
        elif isinstance(n, ast.Assign) and len(n.targets) == 1:
            pairs = [(n.targets[0], n.value)]
        for target, value in pairs:
            if isinstance(target, ast.Name) and isinstance(value, ast.Call) and \
                    re.fullmatch(r"(requests\.(Session|session)|httpx\.(Client|AsyncClient))", ast.unparse(value.func)):
                out.add(target.id)
    return out


def _sink_of_call(call: ast.Call, is_value) -> str:
    """The sink a call is when it takes the value as it is ('' when it is not one)."""
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    args_hit = any(is_value(a) for a in call.args)
    kw_hit = {k.arg for k in call.keywords if k.arg and is_value(k.value)}
    if name in WRITE_METHODS and isinstance(f, ast.Attribute) and (args_hit or kw_hit & {"Body", "data", "body", "Data"}):
        return WRITE_METHODS[name]
    if kw_hit & {"Body"}:
        return "object_store"
    if name in HTTP_SEND and isinstance(f, ast.Attribute) and kw_hit & {"data", "content"}:
        return "http"
    return ""


def _uses(fn, is_value, parents, helpers: dict, hop: bool = True) -> tuple[list[str], bool]:
    """(the sinks the value is copied to, whether every use of it is a copy or a length)."""
    sinks, clean = [], True
    for n in _own(fn):
        if not is_value(n):
            continue
        p = parents.get(n)
        if isinstance(p, ast.keyword):
            p = parents.get(p)
        if isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id == "len":
            continue
        if isinstance(p, ast.Call):
            s = _sink_of_call(p, is_value)
            if s:
                sinks.append(s)
                continue
            # one call away: a function of this file that only copies its parameter (also through a thread call)
            name, args = (p.func.id if isinstance(p.func, ast.Name) else p.func.attr if isinstance(p.func, ast.Attribute) else ""), list(p.args)
            if name in THREAD_CALLS and args:
                skip = 2 if name == "run_in_executor" else 1
                target = args[skip - 1]
                name, args = (target.id if isinstance(target, ast.Name) else ""), args[skip:]
            h = helpers.get(name) if hop else None
            if h is not None and any(a is n for a in args):
                params = [a.arg for a in h.args.posonlyargs + h.args.args]
                at = next(i for i, a in enumerate(args) if a is n)
                if at < len(params):
                    pname = params[at]
                    inner, ok = _uses(h, lambda x: isinstance(x, ast.Name) and x.id == pname and isinstance(x.ctx, ast.Load),
                                      _parents(h), helpers, hop=False)
                    if inner and ok:
                        sinks += inner
                        continue
        clean = False
    return sinks, clean


def python_sites(root: Path, files: list[str]) -> list[dict]:
    out = []
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not PY_TRIGGER.search(src):
            continue
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            continue
        lines = src.splitlines()
        helpers = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        limits = expected.file_limits(rel, tree, expected.module_constants(tree))
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            try:
                out.extend(_py_function(rel, fn, lines, helpers, limits))
            except RecursionError:
                continue
    return out


def _py_function(rel, fn, lines, helpers, limits) -> list[dict]:
    uploads = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
               if a.annotation is not None and "UploadFile" in ast.unparse(a.annotation)}
    clients = _http_clients(fn)
    parents = _parents(fn)
    responses: set[str] = set()
    found = []
    for n in _own(fn):
        if not isinstance(n, ast.Assign) or len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
            continue
        v = n.value.value if isinstance(n.value, ast.Await) else n.value
        var = n.targets[0].id
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute):
            recv = v.func.value
            if v.func.attr == "read" and not v.args and not v.keywords and isinstance(recv, ast.Name) and recv.id in uploads:
                found.append((n, var, "upload_read"))
            elif isinstance(recv, ast.Name) and recv.id in clients and v.func.attr in ("get", "post", "put", "request", "send"):
                responses.add(var)
        elif isinstance(v, ast.Attribute) and v.attr == "content" and isinstance(v.value, ast.Name) and v.value.id in responses:
            found.append((n, var, "download_content"))
    sites = []
    for node, var, shape in found:
        sinks, clean = _uses(fn, lambda x: isinstance(x, ast.Name) and x.id == var and isinstance(x.ctx, ast.Load)
                             and x.lineno >= node.lineno, parents, helpers)
        if sinks and clean:
            sites.append(_site(rel, node.lineno, fn.name, shape, sinks[0], var, lines, "python", limits, fn.lineno))
    # `out.write(response.content)`: the body used once, where it is read
    for r in sorted(responses):
        hits = [x for x in _own(fn) if isinstance(x, ast.Attribute) and x.attr == "content" and isinstance(x.value, ast.Name) and x.value.id == r]
        if len(hits) != 1 or any(v == r for _, v, _ in found):
            continue
        sinks, clean = _uses(fn, lambda x: x is hits[0], parents, helpers)
        if sinks and clean:
            sites.append(_site(rel, hits[0].lineno, fn.name, "download_content", sinks[0], r, lines, "python", limits, fn.lineno))
    return sites


def _site(rel, line, function, shape, sink, var, lines, language, limits, fn_line=0) -> dict:
    code = lines[line - 1].strip()[:160] if 0 < line <= len(lines) else ""
    return {"file": rel, "line": line, "end_line": line, "language": language, "symbol": function, "function": function,
            "in_function": True, "family": "body", "shape": shape, "sink": sink, "use": "copy", "uses": ["copy"], "bounded": False,
            "var": var, "code": code, "text": f"body:{shape}:{code}", "fn_line": fn_line or line, "code_limits": list(limits)[:4]}


def repo_limits(root: Path, files: list[str]) -> list[dict]:
    """Limits named as an upload, file or body limit anywhere in the repository's Python files (expected.file_limits)."""
    out = []
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not re.search(r"(?i)max|limit", src):
            continue
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            continue
        out += [x for x in expected.file_limits(rel, tree, expected.module_constants(tree)) if x["key"] in ("file_bytes", "body_bytes")]
    return sorted(out, key=lambda x: -x["value"])


# --- Node (text) -------------------------------------------------------------------------------------------------------------

MEMORY_STORAGE = re.compile(r"\bmemoryStorage\s*\(\s*\)")
FILE_SIZE = re.compile(r"\bfileSize\s*:\s*([^,}\n]+)")
BUFFER_ARG = re.compile(r"(?<![\w.])((?:await\s+)?[\w.]+)\s*\(([^()]*?(?<![\w.])((?:req\.)?file\.buffer)\b[^()]*)\)")
BODY_VAR = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:Buffer\.from\(\s*await\s+[\w.]+\.arrayBuffer\(\)\s*\)|await\s+[\w.]+\.arrayBuffer\(\)|"
                      r"Buffer\.concat\([^()]*\))\s*;?")
NODE_SINK = re.compile(r"(?i)^(?:await\s+)?(?:[\w.]+\.)?(putObject|upload|uploadData|writeFile|writeFileSync|write|put|send|fPutObject)$")
SINK_BODY = r"(?:putObject|upload|uploadData|writeFile|writeFileSync|\.write|\.put|Body\s*:)"


def _js_number(expr: str, consts: dict, depth: int = 0) -> int | None:
    """A whole number from a literal expression of numbers and named constants (10 * 1024 * 1024, MAX_MB * 1024 * 1024)."""
    e = expr.strip().rstrip(",;")
    if depth > 4 or not e or not re.fullmatch(r"[\w\s*+()._]+", e):
        return None

    def sub(m):
        name = m.group(0)
        if re.fullmatch(r"\d[\d_]*", name):
            return name.replace("_", "")
        v = _js_number(consts[name], consts, depth + 1) if name in consts else None
        return str(v) if v is not None else "?"
    text = re.sub(r"[A-Za-z_]\w*|\d[\d_]*", sub, e)
    if "?" in text or not re.fullmatch(r"[\d\s*+()]+", text):
        return None
    try:
        v = int(eval(text, {"__builtins__": {}}, {}))     # noqa: S307 -- digits, *, + and brackets only (checked above)
    except Exception:       # noqa: BLE001
        return None
    return v if 0 < v < 10 ** 13 else None


def _js_consts(root: Path, files: list[str]) -> dict:
    out = {}
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src:
            continue
        for m in re.finditer(r"(?m)^\s*(?:export\s+)?const\s+([A-Z][A-Z0-9_]+)\s*(?::\s*number\s*)?=\s*([^;\n]+)", src):
            out.setdefault(m.group(1), m.group(2))
    return out


def _js_function(root: Path, files: list[str], name: str) -> tuple[list[str], str] | None:
    """(parameter names, body text) of the repository's function `name`, found by its definition."""
    pat = re.compile(r"(?:function\s+" + re.escape(name) + r"\s*\(|\b" + re.escape(name) + r"\s*=\s*(?:async\s*)?\()")
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or name not in src:
            continue
        m = pat.search(src)
        if not m:
            continue
        i = src.index("(", m.end() - 1)
        depth, j = 1, i + 1
        while j < len(src) and depth:
            depth += {"(": 1, ")": -1}.get(src[j], 0)
            j += 1
        params = [re.split(r"[:=]", p)[0].strip() for p in _split_args(src[i + 1:j - 1])]
        k = src.find("{", j)
        if k < 0:
            return None
        depth, e = 1, k + 1
        while e < len(src) and depth:
            depth += {"{": 1, "}": -1}.get(src[e], 0)
            e += 1
        return params, src[k:e]
    return None


def _split_args(text: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in text:
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [a.strip() for a in out + [cur] if a.strip()]


def _only_copied(body: str, name: str) -> bool:
    """Every use of `name` in the text is an argument of a sink, or its length."""
    uses = list(re.finditer(r"(?<![\w.])" + re.escape(name) + r"\b(\.\w+)?", body))
    if not uses:
        return False
    sunk = False
    for u in uses:
        if u.group(1) in (".length", ".byteLength", ".size"):
            continue
        if u.group(1):
            return False
        line = body[body.rfind("\n", 0, u.start()) + 1:body.find("\n", u.end()) if body.find("\n", u.end()) >= 0 else len(body)]
        before = body[max(0, u.start() - 240):u.start()]
        if re.search(SINK_BODY + r"[^;]*$", before) or re.search(SINK_BODY, line):
            sunk = True
            continue
        return False
    return sunk


def node_sites(root: Path, files: list[str]) -> list[dict]:
    files = [f for f in files if not f.endswith(".d.ts") and ".min." not in f and "node_modules/" not in f]
    out, consts = [], None
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not re.search(r"memoryStorage|arrayBuffer\(|Buffer\.concat", src):
            continue
        lines = src.splitlines()
        limits = []
        if MEMORY_STORAGE.search(src):
            m = FILE_SIZE.search(src)
            if m:
                consts = consts if consts is not None else _js_consts(root, files)
                v = _js_number(m.group(1), consts)
                if v:
                    limits = [{"key": "file_bytes", "value": v, "ref": f"{rel}:{src.count(chr(10), 0, m.start()) + 1}", "name": "limits.fileSize"}]
            for c in BUFFER_ARG.finditer(src):
                callee = c.group(1).replace("await ", "").strip()
                args = _split_args(c.group(2))
                at = next((i for i, a in enumerate(args) if re.fullmatch(r"(?:req\.)?file\.buffer", a)), None)
                if at is None:
                    continue        # the buffer inside an expression: changed, wrapped or parsed on the way
                short = callee.rsplit(".", 1)[-1]
                sink = "object_store" if NODE_SINK.match(short) and short not in ("write", "writeFile", "writeFileSync") else \
                    "file" if NODE_SINK.match(short) else ""
                if not sink:
                    got = _js_function(root, files, short)
                    if got and at < len(got[0]) and _only_copied(got[1], got[0][at]):
                        sink = "file" if re.search(r"writeFile|\.write\(", got[1]) and not re.search(r"putObject|upload|Body\s*:", got[1]) else "object_store"
                if sink:
                    ln = src.count("\n", 0, c.start(3)) + 1
                    out.append(_site(rel, ln, short, "multer_memory", sink, "file.buffer", lines, "typescript", limits))
        for m in BODY_VAR.finditer(src):
            end = src.find("\n}", m.end())
            body = src[m.end():end if end >= 0 else m.end() + 4000]
            if _only_copied(body, m.group(1)):
                ln = src.count("\n", 0, m.start()) + 1
                shape = "buffer_concat" if "Buffer.concat" in m.group(0) else "array_buffer"
                sink = "file" if re.search(r"writeFile|\.write\(", body) and not re.search(r"putObject|upload|Body\s*:", body) else "object_store"
                out.append(_site(rel, ln, "", shape, sink, m.group(1), lines, "typescript", limits))
    return out


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    out: list[dict] = []
    py = list((by_lang or {}).get("python") or [])
    js = [f for lang in ("typescript", "javascript") for f in (by_lang or {}).get(lang) or []]
    try:
        found = python_sites(Path(root), py)
        if found:
            wide = repo_limits(Path(root), py)
            for s in found:
                s["code_limits"] = (s["code_limits"] + [x for x in wide if x not in s["code_limits"]])[:4]
        out += found
    except Exception as e:      # noqa: BLE001 -- one language must not lose the other
        if log:
            log(f"resultset: bodies (python) stopped ({type(e).__name__}: {e})")
    try:
        out += node_sites(Path(root), js)
    except Exception as e:      # noqa: BLE001
        if log:
            log(f"resultset: bodies (node) stopped ({type(e).__name__}: {e})")
    return out


# --- measure and judge -------------------------------------------------------------------------------------------------------

def candidate(s: dict) -> dict:
    return {**{k: s.get(k) for k in ("id", "file", "line", "symbol", "function", "shape", "code", "var", "origins", "role", "language",
                                     "family", "sink", "code_limits")}, "use": "copy", "ask": False}


class Measurer:
    def __init__(self, settings: dict, out_dir: Path | None):
        self.st = settings
        self.cache = Cache(Path(out_dir) / "kinds" / "resultset-measure.json" if out_dir else None)

    def _one(self, runtime: str, req: dict) -> dict:
        if runtime == "node":
            exe = str(self.st.get("node") or "") or shutil.which("node")
            if not exe:
                raise RuntimeError("node is not installed")
            cmd = [exe, str(HERE / "run_bodies.js")]
        else:
            cmd = [sys.executable, "-I", str(HERE / "run_bodies.py")]
        try:
            p = subprocess.run(cmd, input=json.dumps(req), capture_output=True, text=True, env=child_env(),
                               timeout=float(self.st["child_timeout_s"]), start_new_session=True)
        except subprocess.TimeoutExpired:
            raise RuntimeError("the harness child was stopped at its timeout") from None
        rows = [x for x in (p.stdout or "").splitlines() if x.startswith("{")]
        got = json.loads(rows[-1]) if rows else {"error": "no answer"}
        if got.get("error"):
            raise RuntimeError(str(got["error"])[:200])
        return got

    def run(self, runtime: str, sizes: list[int]) -> dict:
        key = Cache.key(VERSION, "bodies", runtime, sizes, self.st["runs"], self.st["body_chunk_bytes"])
        got = self.cache.get(key)
        if got:
            return got
        t = time.monotonic()
        res = {"runtime": runtime, "sizes": []}
        for n in sizes:
            row = {"bytes": n, "modes": {}}
            for mode, name in (("whole", "before"), ("stream", "after")):
                runs = [self._one(runtime, {"bytes": n, "mode": mode, "chunk": int(self.st["body_chunk_bytes"])})
                        for _ in range(max(1, int(self.st["runs"])))]
                peaks = sorted(r["peak_bytes"] for r in runs)
                ms = sorted(r["ms"] for r in runs if r.get("ms") is not None)
                row["modes"][name] = {"peak_bytes": peaks[len(peaks) // 2], "ms": ms[len(ms) // 2] if ms else None,
                                      "hash": runs[0]["hash"] if len({r["hash"] for r in runs}) == 1 else "", "bytes": runs[0]["out_bytes"]}
            res["sizes"].append(row)
        res["seconds"] = round(time.monotonic() - t, 1)
        self.cache.put(key, res)
        return res


def title(c: dict) -> str:
    what = {"upload_read": "an upload read whole", "download_content": "a download read whole", "multer_memory": "an upload held in memory",
            "array_buffer": "a body read whole", "buffer_concat": "a stream joined in memory"}.get(c.get("shape"), "a body read whole")
    to = {"file": "a file", "object_store": "object storage", "http": "another request"}.get(c.get("sink"), "a sink")
    return f"{what}, then copied to {to}" + (f" in {c['function']}" if c.get("function") else "")


def judge(kind: str, ctx, c: dict, st: dict, resolver, me: Measurer) -> dict:
    site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
    runtime = "python" if c.get("language") == "python" else "node"
    size = resolver.resolve("file_bytes", [f"symbol:{c.get('file')}#{c.get('function')}" if c.get("function") else f"file:{c.get('file')}"],
                            [{**x, "key": "file_bytes"} for x in c.get("code_limits") or [] if x.get("key") in ("file_bytes", "body_bytes")])
    if size.get("question"):
        resolver.depends(size, c["id"])
    plausible = int(size["max"])
    top = max(1_000_000, min(plausible, int(st["body_max_bytes"])))
    pts = sorted({max(1_000_000, top // 10), top})
    m = me.run(runtime, pts)
    rows = m["sizes"]
    scale = plausible / top if plausible > top else 1.0
    b, a = rows[-1]["modes"]["before"], rows[-1]["modes"]["after"]
    same = all(r["modes"]["before"]["hash"] and r["modes"]["before"]["hash"] == r["modes"]["after"]["hash"] for r in rows)
    held, saved = b["peak_bytes"] * scale, b["peak_bytes"] * scale - a["peak_bytes"]
    assumed = size.get("source") == "default"
    sb = {"key": "file_bytes", "typical": size["typical"], "max": plausible, "judged_at": plausible, "source": size["source"],
          "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
    ms = [kmeasure("peak_client_bytes", "bytes", held, a["peak_bytes"]),
          kmeasure("bytes_received", "bytes", b["bytes"] * scale, a["bytes"] * scale, verdict=False)]
    if b.get("ms") is not None and a.get("ms") is not None:
        ms.append(kmeasure("client_ms", "ms", b["ms"] * scale, a["ms"] * scale, runs=int(st["runs"]), verdict=False))
    pr = proof(source="sandbox", measures=ms,
               same=sameness("same_output", same, compared=len(rows), mode="exact", basis=f"the bytes the sink received, hashed at {len(rows)} sizes"),
               runtime={"engine": "Python" if runtime == "python" else "Node", "version": "",
                        "settings": {"chunk": int(st["body_chunk_bytes"]), **({"scaled from": f"{top:,} bytes"} if scale > 1 else {}),
                                     **({"peak": "live memory after a forced collection"} if runtime == "node" else {})}},
               scale={"name": "body size", "unit": "bytes", "points": [r["bytes"] for r in rows], "at": top},
               series=[{"name": f"peak memory, {k}", "x_unit": "bytes", "y_unit": "bytes", "points": [[r["bytes"], r["modes"][k]["peak_bytes"]] for r in rows]}
                       for k in ("before", "after")],
               inputs={"family": "a generated body copied whole and in chunks (the handler's own copy: a lower bound)",
                       "typical": f"{plausible:,} bytes ({ {'note': 'your note', 'code': 'the cap the code states', 'default': 'an assumption'}.get(size['source'], size['source'])})"},
               level="replay", sized_by=sb)
    where = {"note": "your note", "code": f"the cap the code states, {size.get('ref')}", "default": "an assumption: no cap found in the code"}.get(size["source"], size["source"])
    summary = (f"At {M.mb(plausible)} ({where}): {M.mb(held)} held in memory per request while the body is copied; "
               f"copied in chunks it holds {M.mb(a['peak_bytes'])}, same bytes")
    extra = {"resultset": {"use": "copy", "family": "body", "shape": c.get("shape"), "sink": c.get("sink"), "bytes_plausible": plausible,
                           "measured_bytes": top, "scaled": round(scale, 3) if scale > 1 else None,
                           "curve": [{"bytes": r["bytes"], **{f"{k}_peak_bytes": v["peak_bytes"] for k, v in r["modes"].items()}} for r in rows]}}
    fix = {"change": "stream", "before": c.get("code") or "", "after": FIX.get(c.get("shape"), FIX["array_buffer"])}
    common = dict(id=c["id"], title=title(c)[:200], site=site, proof=pr, extra=extra)
    if not same:
        return finding(kind, outcome=outcome(kind, "blocked", "fix_results_differ"), severity="low", confidence="medium", **common)
    if assumed:
        # no cap stated: a question, never a win (and nothing is claimed about a missing limit)
        o = outcome(kind, "not_judged", "needs_production_fact", source="sandbox",
                    evidence={"flag": "risk", "peak_bytes": int(held), "assumed": True, "question": size.get("question") or "",
                              "matters_from": {"words": f"matters from ~{M.mb(st['min_saved_bytes'] * (plausible / max(saved, 1)))} bodies"}},
                    next_step="say how large these bodies get (the open question), or point to the limit that applies")
        return finding(kind, outcome=o, severity="low", confidence="low", summary=(summary + ".")[:300], fix=fix, **common)
    if saved < st["min_saved_bytes"]:
        o = outcome(kind, "nothing_to_gain", "resultset.saving_below_line",
                    evidence={"flag": "low_value_fix", "saved_bytes": int(saved), "assumed": False,
                              "matters_from": {"words": f"matters from ~{M.mb(st['min_saved_bytes'] * (plausible / max(saved, 1)))} bodies"}})
        return finding(kind, outcome=o, severity="low", confidence="medium", summary=(summary + ".")[:300], fix=fix, **common)
    o = outcome(kind, "fixed", "verified", evidence={"saved_bytes": int(saved), "assumed": False})
    sev = "medium" if saved < 10 * st["min_saved_bytes"] else "high"
    return finding(kind, outcome=o, severity=sev, confidence="high", summary=(summary + ".")[:300], fix=fix, **common)


__all__ = ["sites", "candidate", "judge", "Measurer", "title"]
