"""The child of the exec harness: the only process that runs repository code (a lifted snippet), inside the exec container.

Started by parent.py as `python -s child.py <fd>`, its stdout and stderr on /dev/null, the plan on stdin; it writes one JSON
answer to the pipe `<fd>` and nothing else. Before the snippet is imported it installs an audit hook (network calls,
writes outside /work, programs started: counted, reported; the container's own limits enforce them) and seeds the
operating system's randomness per call (`os.urandom`, `random.SystemRandom`), so a function that salts or makes ids gives
the same output for the same call in every mode.

ops (CodeCop's templates):
  setup_build  `_codecop_build()` (the constructor as the code writes it, around the lifted class or constant) called on
               every call against once, each followed by one use of the built object on a generated input
  loop_helper  the lifted sync helper called by `handlers` concurrent asyncio handlers on the loop (before), in a thread
               and in a process pool, with a heartbeat measuring the loop's lateness; one call alone timed apart
  diff_pair    one function as it was (codecop_snippet_old) and as it is (codecop_snippet), each called twice on every
               input of the plan (CodeCop's own, made outside); the outputs that are not the same go back as records with
               a short text of each
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(HERE, "paths.json")) as _fh:
        sys.path[:0] = [p for p in json.load(_fh) if isinstance(p, str)]
except OSError:
    sys.path.insert(0, HERE)

import asyncio  # noqa: E402
import hashlib  # noqa: E402
import importlib  # noqa: E402
import random  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from equal import exception_record, record  # noqa: E402

AUDIT = {"network_calls": 0, "writes_outside": 0, "programs": 0}
NET_EVENTS = {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto",
              "socket.sendmsg"}
PROC_EVENTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "pty.spawn"}
WRITE_OK = ("/work/", "/dev/null", "/tmp/")


def _hook(event, args):
    # HTTP clients probe IPv6 at import time. Refuse the ephemeral loopback
    # bind before it runs, allowing callers to handle offline operation.
    if event == "socket.bind" and len(args) == 2 and args[1] == ("::1", 0):
        raise PermissionError("IPv6 loopback unavailable in offline execution")
    try:
        if event in NET_EVENTS:
            AUDIT["network_calls"] += 1
        elif event in PROC_EVENTS:
            AUDIT["programs"] += 1
        elif event == "open" and args:
            path, mode = args[0], args[1] if len(args) > 1 else None
            if isinstance(path, bytes):
                path = path.decode("utf-8", "replace")
            if not isinstance(path, str):
                return
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                (isinstance(mode, int) and mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if writing and os.path.isabs(path) and not path.startswith(WRITE_OK):
                AUDIT["writes_outside"] += 1
    except Exception:       # noqa: BLE001
        pass


# --- the operating system's randomness, seeded per call ----------------------------------------------------------------
_TL = threading.local()
_DEFAULT = random.Random(20250101)


def _urandom(n):
    r = getattr(_TL, "rng", None) or _DEFAULT
    return r.randbytes(int(n))


os.urandom = _urandom
random._urandom = _urandom      # random.SystemRandom (and secrets) read it


def seeded(i):
    _TL.rng = random.Random(1_000_003 * (int(i) + 1) + 7)


def _seed_libraries():
    """Libraries that draw salts from the operating system in native code (not through os.urandom): their salt function
    drawn from the same seeded source. bcrypt's salt is 22 characters of its own base64 alphabet."""
    try:
        import bcrypt
    except Exception:       # noqa: BLE001 -- not installed: nothing to seed
        return
    alphabet = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"

    def gensalt(rounds=12, prefix=b"2b"):
        r = getattr(_TL, "rng", None) or _DEFAULT
        body = "".join(r.choice(alphabet) for _ in range(21)) + r.choice(".Oeu")
        return b"$" + prefix + b"$" + ("%02d" % int(rounds)).encode() + b"$" + body.encode()
    bcrypt.gensalt = gensalt


_seed_libraries()       # here, not in main(): a process-pool worker imports this file and runs the snippet too


def _snippet():
    return importlib.import_module("codecop_snippet")


def _payloads():
    return importlib.import_module("codecop_payloads")


class NotDeterministic(Exception):
    pass


class InputsNotGeneratable(Exception):
    pass


# --- loop_helper -----------------------------------------------------------------------------------------------------------

def make_input(family, size, seed):
    if family == "snippet":         # a replay program of CodeCop's own makes its input (an image of `size` pixels)
        return _snippet().codecop_input(size, seed)
    P = _payloads()
    if family == "json":
        return json.loads(P.make("json", size, seed))
    if family == "password":
        return P.make("password", 0, seed).decode()
    if family == "password_bytes":
        return P.make("password", 0, seed)
    if family == "text":
        return P.make("text", size, seed)
    return P.make("bytes", size, seed)


def call_helper(name, x, i):
    """One call of the helper, its randomness seeded by the call's index (module level: a pool worker runs it)."""
    seeded(i)
    return getattr(_snippet(), name)(x)


def _call_safe(name, x, i):
    try:
        return ("ok", call_helper(name, x, i))
    except Exception as e:      # noqa: BLE001
        return ("exc", type(e).__name__)


def _rec(r):
    return record(r[1]) if r[0] == "ok" else exception_record(r[1])


def _warm(name, x):
    _call_safe(name, x, 0)
    return os.getpid()


def scenario(name, x, C, beat_ms, mode, pool):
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
                return _call_safe(name, x, i)
            if mode == "thread":
                return await asyncio.to_thread(_call_safe, name, x, i)
            return await asyncio.get_running_loop().run_in_executor(pool, _call_safe, name, x, i)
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
        inside = sorted(v[1] for v in late if ts - beat_ms <= v[0] <= te + beat_ms) or [0.0]
        p99 = inside[min(len(inside) - 1, int(round(0.99 * (len(inside) - 1))))]
        return {"stall_ms": round(max(inside), 3), "p99_ms": round(p99, 3), "wall_ms": round(wall, 3),
                "stalls": [[round(a, 1), round(b_, 1)] for a, b_ in late if b_ > 2 * beat_ms][:64]}, [_rec(o) for o in outs]
    return asyncio.run(main())


def op_loop_helper(plan):
    name, family = plan["func"], plan["family"]
    C, beat, runs = int(plan["handlers"]), float(plan["heartbeat_ms"]), int(plan["runs"])
    modes = list(plan.get("modes") or ["before", "thread", "process"])
    workers = int(plan.get("workers") or 4)
    pool = None
    res = {"sizes": [], "cpus": os.cpu_count() or 1, "outs": {}}
    try:
        for size in plan["sizes"]:
            x = make_input(family, int(size), int(plan.get("seed") or 1))
            first, again = _call_safe(name, x, 0), _call_safe(name, x, 0)
            if first[0] == "exc":
                raise InputsNotGeneratable()
            if _rec(first)["h"] != _rec(again)["h"]:
                raise NotDeterministic()
            if "process" in modes and pool is None:
                import concurrent.futures
                import multiprocessing
                pool = concurrent.futures.ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))
                list(pool.map(_warm, [name] * workers, [x] * workers))
            alone = []
            for _ in range(5):
                t = time.perf_counter()
                call_helper(name, x, 0)
                alone.append((time.perf_counter() - t) * 1000)
            Cs = int((plan.get("handlers_by_size") or {}).get(str(size)) or C)
            row = {"size": int(size), "call_ms": round(min(alone), 4), "handlers": Cs, "modes": {m: [] for m in modes}}
            for _ in range(runs):
                for m in modes:
                    try:
                        stats, recs = scenario(name, x, Cs, beat, m, pool)
                    except Exception:       # noqa: BLE001 -- a result that does not travel back from a pool worker
                        if m != "process":
                            raise
                        row["modes"].pop("process", None)
                        modes = [k for k in modes if k != "process"]
                        break
                    stats["outs"] = len(res["outs"].setdefault(f"{size}:{m}", recs))
                    stats["h"] = hashlib.sha256("".join(r["h"] for r in recs).encode()).hexdigest()
                    row["modes"][m].append(stats)
            res["sizes"].append(row)
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    return res


# --- setup_build -----------------------------------------------------------------------------------------------------------

def _from_schema(s, rng, defs, depth=0):
    """A value for a JSON schema (pydantic's or a validator's): required properties, by type; seeded."""
    if depth > 40 or not isinstance(s, dict):
        return None
    if "$ref" in s:
        ref = str(s["$ref"]).rsplit("/", 1)[-1]
        return _from_schema(defs.get(ref) or {}, rng, defs, depth + 1)
    if "const" in s:
        return s["const"]
    if s.get("enum"):
        return s["enum"][rng.randrange(len(s["enum"]))]
    for key in ("anyOf", "oneOf", "allOf"):
        if s.get(key):
            opts = [o for o in s[key] if isinstance(o, dict) and o.get("type") != "null"] or s[key]
            return _from_schema(opts[0], rng, defs, depth + 1)
    if "default" in s:
        return s["default"]
    t = s.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "null")
    if t == "object" or "properties" in s:
        props = s.get("properties") or {}
        out = {}
        for k in props:
            if k in (s.get("required") or []) or rng.random() < 0.5:
                out[k] = _from_schema(props[k], rng, defs, depth + 1)
        return out
    if t == "array":
        n = max(int(s.get("minItems") or 0), 3)
        return [_from_schema(s.get("items") or {}, rng, defs, depth + 1) for _ in range(n)]
    if t == "integer":
        lo = int(s.get("minimum", s.get("exclusiveMinimum", -1) + 1 if "exclusiveMinimum" in s else 0))
        return lo + rng.randrange(100)
    if t == "number":
        lo = float(s.get("minimum", 0))
        return round(lo + rng.random() * 100, 3)
    if t == "boolean":
        return rng.random() < 0.5
    if t == "null":
        return None
    if t == "string":
        fmt = s.get("format") or ""
        if fmt == "date-time":
            return "2025-01-0%dT10:00:00Z" % (1 + rng.randrange(9))
        if fmt == "date":
            return "2025-01-0%d" % (1 + rng.randrange(9))
        if fmt == "email":
            return "user%d@example.com" % rng.randrange(1000)
        if fmt in ("uri", "url"):
            return "https://example.com/p/%d" % rng.randrange(1000)
        if fmt == "uuid":
            return "12345678-1234-5678-1234-%012d" % rng.randrange(10**6)
        n = max(int(s.get("minLength") or 0), min(int(s.get("maxLength") or 12), 12))
        return ("value%d" % rng.randrange(10**6)).ljust(n, "x")[: max(n, 1)]
    return "value"


class _V:
    """A template variable: prints as text, iterates as three of itself, any attribute or item is one too."""

    def __init__(self, i):
        self.i = i

    def __str__(self):
        return "value %d" % self.i

    def __iter__(self):
        return iter([_V(self.i * 3 + k) for k in range(3)])

    def __len__(self):
        return 3

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _V(self.i + len(name))

    def __getitem__(self, k):
        return _V(self.i + 1)

    def __bool__(self):
        return True


def setup_use(what, obj, mod, n, seed):
    """(use(obj, i), inputs): one use of the built object per call, on generated inputs."""
    rng = random.Random(seed)
    if callable(getattr(mod, "_codecop_use", None)):
        # a stand-in of CodeCop's own (kinds/standin_builds.py) says how its object is used
        return (lambda o, i: mod._codecop_use(o, i)), list(range(n))
    if what == "pydantic.TypeAdapter":
        sch = obj.json_schema()
        defs = sch.get("$defs") or {}
        ins = [_from_schema(sch, rng, defs) for _ in range(n)]
        return (lambda o, i: o.validate_python(ins[i])), ins
    if what.startswith("jsonschema"):
        sch = getattr(obj, "schema", None) or {}
        ins = [_from_schema(sch, rng, sch.get("definitions") or sch.get("$defs") or {}) for _ in range(n)]
        return (lambda o, i: sorted(e.message for e in o.iter_errors(ins[i]))), ins
    if what.startswith("jinja2"):
        names = []
        src = getattr(mod, "_codecop_source", None)
        if callable(src):
            import jinja2
            import jinja2.meta
            names = sorted(jinja2.meta.find_undeclared_variables(jinja2.Environment().parse(src())))
        return (lambda o, i: o.render(**{k: _V(i) for k in names})), list(range(n))
    if what == "string.Template":
        ids = obj.get_identifiers() if hasattr(obj, "get_identifiers") else []
        return (lambda o, i: o.safe_substitute({k: "value %d" % i for k in ids})), list(range(n))
    if what == "settings":
        return (lambda o, i: o.model_dump() if hasattr(o, "model_dump") else vars(o)), list(range(n))
    return (lambda o, i: o), list(range(n))


def op_setup_build(plan):
    mod = _snippet()
    build = getattr(mod, "_codecop_build")
    what, N, runs = plan["what"], int(plan["calls"]), int(plan["runs"])
    seeded(0)
    first = build()
    use, _ = setup_use(what, first, mod, N, int(plan.get("seed") or 1))
    cache = {}

    def once(i):
        seeded(i)
        if "obj" not in cache:
            cache["obj"] = build()
        return use(cache["obj"], i)

    def per_call(i):
        seeded(i)
        return use(build(), i)

    def safe(fn, i):
        try:
            return ("ok", fn(i))
        except Exception as e:      # noqa: BLE001
            return ("exc", type(e).__name__)
    probe = [safe(per_call, i) for i in range(min(N, 20))]
    ok = sum(1 for r in probe if r[0] == "ok")
    if ok * 2 < len(probe):
        raise InputsNotGeneratable()
    if _rec(safe(per_call, 0))["h"] != _rec(safe(per_call, 0))["h"]:
        raise NotDeterministic()
    sides = {"per_call": {"ms": []}, "once": {"ms": []}}
    for _ in range(runs):
        for side, fn in (("per_call", per_call), ("once", once)):
            t = time.perf_counter()
            for i in range(N):
                safe(fn, i)
            sides[side]["ms"].append((time.perf_counter() - t) * 1000 / N)
    outs = {side: [_rec(safe(fn, i)) for i in range(min(N, 50))] for side, fn in (("per_call", per_call), ("once", once))}
    import tracemalloc
    for side, fn in (("per_call", per_call), ("once", once)):
        tracemalloc.start()
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        safe(fn, 1)
        sides[side]["peak_bytes"] = max(tracemalloc.get_traced_memory()[1] - base, 0)
        tracemalloc.stop()
    return {"sides": sides, "outs": outs, "calls": N, "runs": runs, "ok_share": round(ok / max(len(probe), 1), 3)}


# --- diff_pair -------------------------------------------------------------------------------------------------------------

CONV = {"tuple": tuple, "set": set, "frozenset": frozenset}
NOW = 1_767_225_600.0       # 2026-01-01T00:00:00Z: the one moment every call of diff_pair sees


def freeze_clock():
    """Both versions of a function read the same clock on every call: a time in an output is not a difference, and a
    clock that ticks between two calls cannot look like one. Before the snippet is imported."""
    import datetime as dt
    time.time = lambda: NOW
    time.time_ns = lambda: int(NOW * 1e9)
    for name in ("monotonic", "perf_counter", "process_time"):
        setattr(time, name, lambda: 1000.0)
        setattr(time, name + "_ns", lambda: 1000 * 10 ** 9)
    real_dt, real_date = dt.datetime, dt.date

    def _utc():
        return real_dt.fromtimestamp(NOW, dt.timezone.utc).replace(tzinfo=None)

    class datetime(real_dt):       # noqa: N801 -- stands where datetime.datetime stood
        @classmethod
        def now(cls, tz=None):
            return real_dt.fromtimestamp(NOW, tz) if tz is not None else _utc()

        @classmethod
        def utcnow(cls):
            return _utc()

        @classmethod
        def today(cls):
            return _utc()

    class date(real_date):       # noqa: N801
        @classmethod
        def today(cls):
            return _utc().date()
    dt.datetime, dt.date = datetime, date


def _window(a, b, cap):
    """The two texts cut to `cap` characters around the first place they differ."""
    if len(a) <= cap and len(b) <= cap:
        return a, b
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    start = max(0, min(i - cap // 4, max(len(a), len(b)) - cap))
    return tuple(("…" if start else "") + t[start:start + cap] + ("…" if len(t) > start + cap else "") for t in (a, b))


class TargetNotReached(Exception):
    pass


def _target_call(fn, pos, kw, target, marker):
    """Trace only the scenario invocation. Loading the module earns no coverage."""
    reached = False

    def observe(frame, event, arg):
        nonlocal reached
        if event == "call" and frame.f_code.co_filename == target:
            code = frame.f_code
            if code.co_name != "<module>" and (not marker or code.co_firstlineno == marker):
                reached = True
                sys.setprofile(None)

    sys.setprofile(observe)
    try:
        return fn(*pos, **kw)
    finally:
        sys.setprofile(None)
        if not reached and not isinstance(sys.exc_info()[1], ImportError):
            if not any(getattr(m, "__file__", None) == target for m in list(sys.modules.values())):
                raise ImportError("target not loaded")
            raise TargetNotReached()


def op_diff_pair(plan):
    import copy
    name, params, cap = plan["func"], plan["params"], int(plan.get("text_chars") or 160)
    sides = (getattr(importlib.import_module("codecop_snippet_old"), name), getattr(_snippet(), name))

    def call(fn, args, i):
        pos, kw = [], {}
        for p, v in zip(params, copy.deepcopy(args)):
            v = CONV[p["conv"]](v) if p.get("conv") in CONV and isinstance(v, list) else v
            if p.get("kw"):
                kw[p["name"]] = v
            else:
                pos.append(v)
        seeded(i)
        try:
            if plan.get("package") and fn is sides[0]:
                return ("ok", _target_call(fn, pos, kw, "/work/in/repo/" + plan["target"], plan.get("target_marker")))
            return ("ok", fn(*pos, **kw))
        except (ImportError, TargetNotReached):
            raise
        except (Exception, SystemExit) as e:      # noqa: BLE001 -- the exception's type is the output
            return ("exc", type(e).__name__)

    def text(r):
        try:
            return repr(r[1]) if r[0] == "ok" else r[1]
        except Exception:       # noqa: BLE001
            return "<%s>" % type(r[1]).__name__
    rows, n, returned = [], 0, 0
    for i, inp in enumerate(plan["inputs"]):
        outs = [call(fn, inp["a"], i) for fn in sides for _ in (0, 1)]
        recs = [_rec(o) for o in outs]
        if recs[0]["h"] != recs[1]["h"] or recs[2]["h"] != recs[3]["h"]:
            raise NotDeterministic()
        n += 1
        returned += outs[0][0] == "ok" or outs[2][0] == "ok"
        if recs[0]["h"] != recs[2]["h"]:
            ta, tb = text(outs[0]), text(outs[2])
            a, b = _window(ta, tb, cap)
            rows.append({"i": i, "old": recs[0], "new": recs[2], "old_ok": outs[0][0] == "ok", "new_ok": outs[2][0] == "ok",
                         "old_text": a, "new_text": b, "old_chars": len(ta), "new_chars": len(tb)})
    if returned * 10 < n:           # nearly every call raised on both sides: these inputs do not reach the function's work
        raise InputsNotGeneratable()
    return {"compared": n, "rows": rows}


OPS = {"loop_helper": op_loop_helper, "setup_build": op_setup_build, "diff_pair": op_diff_pair, "probe": lambda plan: {"probe": 1}}


def main():
    fd = int(sys.argv[1])
    plan = json.loads(sys.stdin.read() or "{}")
    sys.addaudithook(_hook)
    answer = {}
    try:
        if plan.get("op") == "diff_pair":
            import warnings
            warnings.simplefilter("ignore")
            freeze_clock()
        if plan.get("package"):
            root = "/work/in/repo"
            members = []
            if os.path.isfile(root + "/codecop-members.json"):
                with open(root + "/codecop-members.json") as f:
                    members = [root + "/" + rel for rel in json.load(f)]
                target = root + "/" + plan["target"]
                members.sort(key=lambda path: -len(path) if target.startswith(path + "/") else 0)
            sys.path[:0] = [p for folder in [*members, root] for p in (folder + "/src", folder)]
        _snippet()          # the snippet's own module-level code runs here, after the hook
        if plan["op"] == "review_test":
            answer = _snippet().review_test(root, plan["selector"], plan["runner"], plan["site"])
        elif plan["op"] == "sqlite_test":
            answer = _snippet().capture(root, plan["selectors"], plan["runner"], plan["sites"])
        else:
            answer = OPS[plan["op"]](plan)
        if plan.get("package") and plan["op"] not in ("sqlite_test", "review_test"):
            target = "/work/in/repo/" + plan["target"]
            if not any(getattr(m, "__file__", None) == target for m in list(sys.modules.values())):
                raise ImportError("target not loaded")
    except TargetNotReached:
        answer = {"error": "target_not_reached"}
    except NotDeterministic:
        answer = {"error": "not_deterministic"}
    except InputsNotGeneratable:
        answer = {"error": "inputs_not_generatable"}
    except MemoryError:
        answer = {"error": "out_of_memory"}
    except ImportError as e:
        answer = {"error": "dependency_missing" if isinstance(e, ModuleNotFoundError) else "import_failed", "exc": type(e).__name__}
    except BaseException as e:      # noqa: BLE001 -- the type's name only (the parent maps it to its allowlist)
        answer = {"error": "other", "exc": type(e).__name__}
    answer["audit"] = dict(AUDIT)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(answer, default=str))


if __name__ == "__main__":
    main()
