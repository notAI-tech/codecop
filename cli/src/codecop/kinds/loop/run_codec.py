"""CodeCop's harness for the loop and setup kinds (a child: `python -I run_codec.py`, one JSON request on stdin, one JSON
line out). It calls a library on generated inputs (payloads.py, loaded by its path): nothing of the repository is imported
or run, and no string of the repository is an input.

ops:
  version                      the interpreter and the libraries it has
  codec  {call, sizes[], handlers, heartbeat_ms, runs, modes[], workers, rounds, payloads, seed}
                               per size: `handlers` concurrent asyncio handlers each doing the call on a payload of that
                               size, on the loop (before), in a thread (thread) or in a process pool made once and warmed
                               (process); a heartbeat task measures how late the loop runs. Returns per size and mode the
                               longest lateness (stall), its p99, the handlers' wall time and the results' hash; and one call
                               alone (call_ms).
  setup  {what, shape, calls, runs, payloads, size, family, seed}
                               `calls` calls building the object on every call (per_call) against building it once (once;
                               for a file: parsed once, `os.stat` per call to see a change). Time per call, peak traced
                               allocation of one call, and the outputs' hash.
"""

import asyncio
import hashlib
import importlib
import importlib.util
import json
import os
import platform
import sys
import tempfile
import time

LIBS = ("pydantic", "bcrypt", "yaml", "jinja2", "jsonschema")
_P = None           # payloads.py, loaded by path


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def payloads(path):
    global _P
    if _P is None:
        spec = importlib.util.spec_from_file_location("codecop_payloads", path)
        _P = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_P)
    return _P


def version():
    libs = {}
    for name in LIBS:
        try:
            m = importlib.import_module(name)
            libs[name] = str(getattr(m, "__version__", "") or "?")
        except Exception:       # noqa: BLE001
            pass
    out({"python": platform.python_version(), "implementation": platform.python_implementation(), "libs": libs,
         "cpus": os.cpu_count()})


# --- a stand-in pydantic model of a body: records like payloads.records (the repository's model is never run) ----------

def _models():
    g = globals()
    if "Body" not in g:
        from pydantic import BaseModel

        class Rec(BaseModel):
            id: int
            name: str
            active: bool
            score: float
            tags: list[str]
            attrs: dict[str, str]
            note: str

        class Body(BaseModel):
            items: list[Rec]
        main = sys.modules.get("__main__")
        for c in (Rec, Body):
            c.__module__ = "__main__"       # pickled from a pool worker, read back in the parent
            c.__qualname__ = c.__name__
            if main is not None:
                setattr(main, c.__name__, c)    # a spawned worker's __main__ is not this file's globals
        g["Rec"], g["Body"] = Rec, Body
    return g["Body"]


def _adapter():
    g = globals()
    if "_ADAPTER" not in g:
        from pydantic import TypeAdapter
        g["_ADAPTER"] = TypeAdapter(_models())
    return g["_ADAPTER"]


# --- the codec call: input preparation, the call, the output's digest --------------------------------------------------

def prepare(call, size, seed, ppath, rounds):
    """(the argument the call takes, extra) for a payload of `size`."""
    P = payloads(ppath)
    import zlib
    import gzip
    import bz2
    import lzma
    if call in ("json.dumps", "pydantic.BaseModel.model_validate", "pydantic.TypeAdapter.validate_python"):
        return json.loads(P.make("json", size, seed)), None
    if call in ("json.loads", "json.load", "pydantic.BaseModel.model_validate_json", "pydantic.TypeAdapter.validate_json"):
        return P.make("json", size, seed), None
    if call.endswith(("b64decode", "decodebytes", "a2b_base64")):
        return P.make("base64", size, seed).encode("ascii"), None
    if call in ("bytes.fromhex", "binascii.unhexlify"):
        return P.make("hex", size, seed), None
    if call.endswith("decompress"):
        b = P.make("bytes", size, seed)
        mod = {"zlib": zlib, "gzip": gzip, "bz2": bz2, "lzma": lzma}[call.split(".")[0]]
        return mod.compress(b), None
    if call in ("csv.reader", "csv.DictReader"):
        return P.make("csv", size, seed), None
    if call.startswith("yaml."):
        return P.make("yaml", size, seed), None
    if call.startswith("xml."):
        return P.make("xml", size, seed), None
    if call.startswith(("bcrypt.", "passlib.")):
        import bcrypt
        pw = P.make("password", 0, seed)
        salt = bcrypt.gensalt(rounds=int(rounds or 12))
        return pw, {"salt": salt, "hashed": bcrypt.hashpw(pw, salt)}
    return P.make("bytes", size, seed), None


def apply(call, x, extra):
    """The library call as the code makes it (the result is returned whole: a process pool sends it back)."""
    if call in ("base64.b64decode", "base64.urlsafe_b64decode", "base64.decodebytes", "base64.b64encode", "base64.urlsafe_b64encode",
                "base64.encodebytes"):
        import base64
        return getattr(base64, call.split(".")[1])(x)
    if call.startswith("binascii."):
        import binascii
        return getattr(binascii, call.split(".")[1])(x)
    if call == "bytes.fromhex":
        return bytes.fromhex(x)
    if call in ("json.loads", "json.load"):
        return json.loads(x)
    if call == "json.dumps":
        return json.dumps(x)
    if call.startswith("hashlib."):
        return hashlib.new(call.split(".")[1], x).hexdigest()
    if call == "hmac.new":
        import hmac
        return hmac.new(b"codecop-key", x, hashlib.sha256).hexdigest()
    if call.split(".")[0] in ("zlib", "gzip", "bz2", "lzma"):
        mod = importlib.import_module(call.split(".")[0])
        return getattr(mod, call.split(".")[1])(x)
    if call in ("csv.reader", "csv.DictReader"):
        import csv
        import io
        return [list(r.values()) if isinstance(r, dict) else r for r in getattr(csv, call.split(".")[1])(io.StringIO(x))]
    if call.startswith("yaml."):
        import yaml
        return yaml.safe_load(x)
    if call.startswith("xml."):
        import xml.etree.ElementTree as ET
        return ET.tostring(ET.fromstring(x))
    if call == "pydantic.BaseModel.model_validate":
        return _models().model_validate(x)
    if call == "pydantic.BaseModel.model_validate_json":
        return _models().model_validate_json(x)
    if call == "pydantic.TypeAdapter.validate_python":
        return _adapter().validate_python(x)
    if call == "pydantic.TypeAdapter.validate_json":
        return _adapter().validate_json(x)
    if call in ("bcrypt.hashpw", "passlib.bcrypt.hash"):
        import bcrypt
        return bcrypt.hashpw(x, extra["salt"])
    if call in ("bcrypt.checkpw", "passlib.bcrypt.verify"):
        import bcrypt
        return bcrypt.checkpw(x, extra["hashed"])
    raise ValueError(f"no replay for {call}")


def digest(v):
    h = hashlib.sha256()
    if isinstance(v, (bytes, bytearray)):
        h.update(bytes(v))
    elif isinstance(v, str):
        h.update(v.encode("utf-8", "surrogatepass"))
    elif hasattr(v, "model_dump_json"):
        h.update(v.model_dump_json().encode())
    elif isinstance(v, list) and v and hasattr(v[0], "model_dump_json"):
        h.update("|".join(x.model_dump_json() for x in v).encode())
    else:
        h.update(json.dumps(v, sort_keys=True, default=repr).encode())
    return h.hexdigest()


def _work(call, x, extra):
    """A process pool worker's task (module level: picklable)."""
    return apply(call, x, extra)


def _warm(call, x, extra):
    apply(call, x, extra)
    return os.getpid()


# --- the heartbeat -------------------------------------------------------------------------------------------------------

def scenario(call, x, extra, C, beat_ms, mode, pool):
    async def main():
        late, stop = [], False
        t0 = time.perf_counter()

        async def beat():
            while not stop:
                t = time.perf_counter()
                await asyncio.sleep(beat_ms / 1000)
                late.append(((t - t0) * 1000, (time.perf_counter() - t - beat_ms / 1000) * 1000))

        async def handler(i):
            if mode == "before":
                return apply(call, x, extra)
            if mode == "thread":
                return await asyncio.to_thread(apply, call, x, extra)
            return await asyncio.get_running_loop().run_in_executor(pool, _work, call, x, extra)
        b = asyncio.create_task(beat())
        await asyncio.sleep(max(0.02, 4 * beat_ms / 1000))
        ts = (time.perf_counter() - t0) * 1000
        s = time.perf_counter()
        outs = await asyncio.gather(*[handler(i) for i in range(C)])
        wall = (time.perf_counter() - s) * 1000
        te = (time.perf_counter() - t0) * 1000
        await asyncio.sleep(max(0.02, 4 * beat_ms / 1000))
        stop = True
        await b
        inside = sorted(x[1] for x in late if ts - beat_ms <= x[0] <= te + beat_ms) or [0.0]
        p99 = inside[min(len(inside) - 1, int(round(0.99 * (len(inside) - 1))))]
        return {"stall_ms": round(max(inside), 3), "p99_ms": round(p99, 3), "wall_ms": round(wall, 3), "beats": len(inside),
                "stalls": [[round(a, 1), round(b_, 1)] for a, b_ in late if b_ > 2 * beat_ms][:64],
                "hash": hashlib.sha256("".join(digest(o) for o in outs).encode()).hexdigest()}
    return asyncio.run(main())


def codec(req):
    call, C, beat, runs = req["call"], int(req["handlers"]), float(req["heartbeat_ms"]), int(req["runs"])
    modes = list(req.get("modes") or ["before", "thread", "process"])
    pool = None
    res = {"sizes": [], "cpus": os.cpu_count()}
    try:
        for size in req["sizes"]:
            x, extra = prepare(call, int(size), int(req.get("seed") or 0), req["payloads"], req.get("rounds"))
            if "process" in modes and pool is None:
                import concurrent.futures
                import multiprocessing
                pool = concurrent.futures.ProcessPoolExecutor(max_workers=int(req.get("workers") or 4),
                                                              mp_context=multiprocessing.get_context("spawn"))
                list(pool.map(_warm, [call] * int(req.get("workers") or 4), [x] * int(req.get("workers") or 4),
                              [extra] * int(req.get("workers") or 4)))
            alone = []         # one call alone: the fastest of a few (the work's own cost, not the machine's load)
            for _ in range(5):
                t = time.perf_counter()
                apply(call, x, extra)
                alone.append((time.perf_counter() - t) * 1000)
            Cs = int((req.get("handlers_by_size") or {}).get(str(size)) or C)
            row = {"size": int(size), "call_ms": round(min(alone), 4), "input_len": len(x) if hasattr(x, "__len__") else None,
                   "handlers": Cs, "modes": {m: [] for m in modes}}
            for _ in range(runs):
                for m in modes:
                    row["modes"][m].append(scenario(call, x, extra, Cs, beat, m, pool))
            res["sizes"].append(row)
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    out(res)


# --- per-call set-up -----------------------------------------------------------------------------------------------------

def _type_of(spec):
    """A type from its checked structure (["list", ["dict", "str", "int"]]): never evaluated from text."""
    import typing
    base = {"int": int, "str": str, "float": float, "bool": bool, "bytes": bytes, "Any": typing.Any, "None": type(None)}
    if isinstance(spec, str):
        return base[spec]
    head, args = spec[0], [_type_of(a) for a in spec[1:]]
    if head in ("list", "List", "Sequence"):
        return list[args[0]] if args else list
    if head in ("dict", "Dict", "Mapping"):
        return dict[args[0], args[1]] if len(args) == 2 else dict
    if head in ("tuple", "Tuple"):
        return tuple[tuple(args)] if args else tuple
    if head in ("set", "Set"):
        return set[args[0]] if args else set
    if head == "Optional":
        return typing.Optional[args[0]]
    if head == "Union":
        return typing.Union[tuple(args)]
    raise ValueError(f"type {head}")


def _value_of(spec, n, i=0):
    if isinstance(spec, str):
        return {"int": i, "str": f"v{i}", "float": i + 0.5, "bool": bool(i % 2), "bytes": b"v", "Any": i, "None": None}[spec]
    head, args = spec[0], spec[1:]
    if head in ("list", "List", "Sequence", "set", "Set"):
        return [_value_of(args[0] if args else "Any", n, j) for j in range(n)]
    if head in ("dict", "Dict", "Mapping"):
        return {str(_value_of(args[0], n, j)) if args and args[0] == "str" else _value_of(args[0] if args else "str", n, j):
                _value_of(args[1] if len(args) > 1 else "Any", n, j) for j in range(n)}
    if head in ("tuple", "Tuple"):
        return [_value_of(a, n, i) for a in args]
    if head in ("Optional", "Union"):
        return _value_of(args[0], n, i)
    return i


def _template_text(shape, seed):
    """A stand-in Jinja2 / string.Template source of the code's length with the same count of variable and block tags."""
    P = payloads(shape["payloads"])
    chars, vars_, blocks, kind = int(shape.get("chars") or 200), int(shape.get("vars") or 1), int(shape.get("blocks") or 0), shape["kind"]
    parts = []
    for i in range(vars_):
        parts.append("{{ v%d }}" % i if kind == "jinja2" else "${v%d}" % i)
    for i in range(blocks):
        parts.append("{%% for x in rows%d %%}<li>{{ x }}</li>{%% endfor %%}" % i if kind == "jinja2" else "")
    used = sum(len(p) for p in parts)
    filler = P.text(max(chars - used, 0), seed).replace("{", "(").replace("}", ")").replace("$", "S").replace("%", "pct")
    step = max(1, len(filler) // (len(parts) + 1))
    out_, j = [], 0
    for p in parts:
        out_.append(filler[j:j + step])
        out_.append(p)
        j += step
    out_.append(filler[j:])
    return "".join(out_)


def _schema(shape):
    """A stand-in JSON schema with the code's count of properties and nesting depth (no $ref: nothing is fetched)."""
    props, depth = int(shape.get("props") or 4), int(shape.get("depth") or 1)

    def level(d):
        p = {f"p{i}": ({"type": "string", "maxLength": 200} if i % 3 else {"type": "integer", "minimum": 0}) for i in range(props)}
        if d > 1:
            p["child"] = level(d - 1)
        return {"type": "object", "properties": p, "required": [f"p{i}" for i in range(0, props, 2)]}
    return level(depth)


def _instance(shape, i):
    props, depth = int(shape.get("props") or 4), int(shape.get("depth") or 1)

    def level(d):
        o = {f"p{k}": (f"value {i} {k}" if k % 3 else i + k) for k in range(props)}
        if d > 1:
            o["child"] = level(d - 1)
        return o
    return level(depth)


def setup(req):
    what, shape, N, runs = req["what"], dict(req.get("shape") or {}), int(req["calls"]), int(req["runs"])
    shape["payloads"] = req["payloads"]
    seed = int(req.get("seed") or 0)
    tmp = tempfile.mkdtemp(prefix="codecop-setup-")
    path = ""
    if what.startswith("file."):
        fam = what.split(".", 1)[1]
        text_ = payloads(req["payloads"]).make({"json": "json", "yaml": "yaml", "toml": "toml", "ini": "ini"}[fam], int(shape.get("bytes") or 1000), seed)
        path = os.path.join(tmp, "config." + fam)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text_)

    def build():
        if what in ("jinja2.Template", "jinja2.Environment.from_string"):
            import jinja2
            src = _template_text({**shape, "kind": "jinja2"}, seed)
            return jinja2.Template(src) if what == "jinja2.Template" else jinja2.Environment().from_string(src)
        if what == "string.Template":
            import string
            return string.Template(_template_text({**shape, "kind": "string"}, seed))
        if what == "jsonschema.validator":
            import jsonschema
            s = _schema(shape)
            return jsonschema.validators.validator_for(s)(s)
        if what == "pydantic.TypeAdapter":
            from pydantic import TypeAdapter
            return TypeAdapter(_type_of(shape["type"]))
        if what == "file.json":
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        if what == "file.yaml":
            import yaml
            with open(path, encoding="utf-8") as fh:
                return yaml.safe_load(fh)
        if what == "file.toml":
            import tomllib
            with open(path, "rb") as fh:
                return tomllib.load(fh)
        if what == "file.ini":
            import configparser
            c = configparser.ConfigParser()
            c.read(path)
            return {s: dict(c[s]) for s in c.sections()}
        raise ValueError(f"no replay for {what}")

    def use(obj, i):
        if what.startswith("jinja2"):
            return obj.render(**{f"v{k}": f"value {i}" for k in range(int(shape.get("vars") or 1))},
                              **{f"rows{k}": [i, i + 1] for k in range(int(shape.get("blocks") or 0))})
        if what == "string.Template":
            return obj.safe_substitute({f"v{k}": f"value {i}" for k in range(int(shape.get("vars") or 1))})
        if what == "jsonschema.validator":
            return sorted(e.message for e in obj.iter_errors(_instance(shape, i)))
        if what == "pydantic.TypeAdapter":
            return obj.validate_python(_value_of(shape["type"], int(shape.get("items") or 20), i))
        return obj      # a parsed file: the value is the output

    cache = {}

    def once(i):
        if what.startswith("file."):
            st = os.stat(path)          # the fix sees a changed file: one stat per call
            key = (st.st_mtime_ns, st.st_size)
            if cache.get("key") != key:
                cache["key"], cache["obj"] = key, build()
            return use(cache["obj"], i)
        if "obj" not in cache:
            cache["obj"] = build()
        return use(cache["obj"], i)

    def per_call(i):
        return use(build(), i)

    per_call(0)
    once(0)             # imports and first build outside the timing
    sides = {"per_call": {"ms": [], "hash": set()}, "once": {"ms": [], "hash": set()}}
    for _ in range(runs):
        for side, fn in (("per_call", per_call), ("once", once)):
            t = time.perf_counter()
            for i in range(N):
                fn(i)
            sides[side]["ms"].append((time.perf_counter() - t) * 1000 / N)
    # the same-output check, outside the timing (hashing a parsed file would cost more than parsing it)
    for side, fn in (("per_call", per_call), ("once", once)):
        h = hashlib.sha256()
        for i in range(min(N, 20)):
            h.update(digest(_plain(fn(i))).encode())
        sides[side]["hash"].add(h.hexdigest())
    import tracemalloc
    alloc = {}
    for side, fn in (("per_call", per_call), ("once", once)):
        tracemalloc.start()
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        fn(1)
        alloc[side] = max(tracemalloc.get_traced_memory()[1] - base, 0)
        tracemalloc.stop()
    out({side: {"ms": v["ms"], "hashes": sorted(v["hash"]), "peak_bytes": alloc[side]} for side, v in sides.items()}
        | {"same": sides["per_call"]["hash"] == sides["once"]["hash"], "calls": N, "runs": runs})


def _plain(v):
    if hasattr(v, "model_dump"):
        return v.model_dump()
    if isinstance(v, list) and v and hasattr(v[0], "model_dump"):
        return [x.model_dump() for x in v]
    return v


def main():
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("op")
    try:
        if op == "version":
            version()
        elif op == "codec":
            codec(req)
        elif op == "setup":
            setup(req)
        else:
            out({"error": f"unknown op {op}"})
    except Exception as e:      # noqa: BLE001 -- the type only, never the text of something the inputs made
        out({"error": type(e).__name__})


if __name__ == "__main__":
    main()
