"""Measurements of one call shape on its runtime against the stand-in, and the verdict each rests on.

- client per call: `calls` calls with the client built on every call (as written) and built once (the fix), runs
  interleaved, at a simulated round trip (`rtt_ms`, TLS when available) and on bare loopback (shown, not judged). The
  verdict rests on counts the stand-in keeps (connections opened, TLS handshakes) and on the time ratio only when the
  runs' spreads do not overlap and the ratio clears `min_gain`.
- blocking in async: `handlers` concurrent handlers doing the call on the event loop (as written) and off it (the fix),
  with a heartbeat; the verdict rests on the longest event-loop stall (the calls ran one after another, or overlapped).
- no timeout: one call against a listener that never answers, without and with a timeout; the verdict is whether the
  call returned by the deadline (`deadline_s`).

Measurements are cached per shape, runtime version and settings in `<out>/kinds/calls-measure.json`.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import threading
from pathlib import Path

from .harness import Runtimes, Unavailable
from .standin import StandIn

MEASURE_VERSION = "1"
SETTINGS = {
    "python": "",               # the interpreter that replays Python shapes ("" = CodeCop's own)
    "node": "", "go": "",       # executables ("" = on PATH)
    "provision": True,          # install a missing Python HTTP library into CodeCop's cache (at the repository's pinned version)
    "calls": 20,                # calls per client run
    "runs": 5,                  # repeated runs per side, interleaved (client)
    "rtt_ms": 20,               # the simulated round trip the client verdict is measured at
    "loopback_runs": 3,         # runs on bare loopback (shown, not judged); 0 skips them
    "tls": True,                # measure clients over TLS (the stand-in's own certificate)
    "handlers": 20,             # concurrent handlers sharing the event loop (blocking in async)
    "call_ms": 50,              # how long a replayed blocking call takes (sleep, upstream answer, child process)
    "heartbeat_ms": 5,          # the event loop's heartbeat
    "block_runs": 3,
    "deadline_s": 10,           # how long a call against an upstream that never answers is given
    "fix_timeout_s": 3,         # the timeout the fix sets when measured
    "hang_runs": 1,
    "min_gain": 1.3,            # a time ratio below this is not a gain, even beyond the spread
    "client_matters_ms": 10.0,  # one client built per call (not per item of a loop): a saving under this, measured without the
                                # simulated round trip (the loopback runs), is too small to matter
    "child_timeout_s": 600,     # one harness child's hard limit
    "max_sites": 50000,
    "max_loop_hops": 3,
    "rust_workers": 4,          # tokio worker threads of the blocking-in-async replay (a service's runtime has a few)
    "java_pool": 4,             # the JVM common pool's parallelism in the replay (CompletableFuture without an executor)         # a caller's per-item loop this many calls up shows the call repeats; further is not counted
    "loop_items": 20,           # calls in a loop: the items replayed (the verdict's size; the item count judged at is a note, the code or a default)
    "loop_bound": 8,            # calls in a loop: at most this many in flight in the fix (a bounded gather, a thread pool)
    "loop_max_rise": 2.0,       # calls in a loop: a fix whose calls in flight or connections opened rise more than this many times is a trade-off
    "loop_runs": 3,             # calls in a loop: runs per side, interleaved
    "embed_item_ms": 1.0,       # the stand-in embeddings API's server time per input (batching saves round trips, not this)
    "batch_max": 2048,          # inputs per batched embeddings call in the fix (the API's own limit)
}


REDIS_SHAPES = ("redis.Redis", "ioredis", "redis")


def settings_of(cfg: dict | None) -> dict:
    return {**SETTINGS, **{k: v for k, v in (cfg or {}).items() if k in SETTINGS}}


class Cache:
    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict = {}
        self.lock = threading.Lock()
        if path and path.exists():
            try:
                self.data = json.loads(path.read_text())
            except ValueError:
                self.data = {}

    @staticmethod
    def key(*parts) -> str:
        return hashlib.sha256(json.dumps([MEASURE_VERSION, *parts], sort_keys=True, default=str).encode()).hexdigest()[:24]

    def get(self, k):
        with self.lock:
            return self.data.get(k)

    def put(self, k, v):
        with self.lock:
            self.data[k] = v
        self.save()

    def save(self):
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.lock:
                    self.path.write_text(json.dumps(self.data, indent=1))
            except OSError:
                pass


def med(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.median(xs), 4) if xs else None


def spread(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return [round(min(xs), 4), round(max(xs), 4)] if xs else None


# replayed keyword arguments per Python client: what changes the measured cost, never a host, a credential or verify
PY_KW = {"httpx": {"timeout", "follow_redirects", "http1", "headers", "max_redirects", "trust_env"},
         "aiohttp": {"headers", "raise_for_status", "auto_decompress", "trust_env"},
         "requests": set(), "redis": {"decode_responses", "db", "socket_timeout", "socket_connect_timeout", "health_check_interval"}}


def replay_kwargs(lib: str, kwargs: dict) -> tuple[dict, list[str]]:
    keep = PY_KW.get(lib, set())
    got = {k: v for k, v in (kwargs or {}).items() if k in keep and not (k == "headers" and not isinstance(v, dict))}
    return got, sorted(k for k in (kwargs or {}) if k not in got)


class Measurer:
    """One measurement session: the runtimes, the stand-in (started on first use) and the cache."""

    def __init__(self, settings: dict, root: Path | None, out_dir: Path | None):
        self.st = settings_of(settings)
        self.rt = Runtimes(self.st, root)
        self.cache = Cache(Path(out_dir) / "kinds" / "calls-measure.json" if out_dir else None)
        self._standin: StandIn | None = None
        self._lock = threading.Lock()       # one measurement at a time: two would load each other's timings

    def standin(self) -> StandIn:
        if self._standin is None:
            self._standin = StandIn(tls=bool(self.st["tls"]))
            self._standin.start()
        return self._standin

    def close(self):
        if self._standin is not None:
            self._standin.stop()
            self._standin = None

    def runtime_label(self, runtime: str, lib: str = "") -> str:
        return self.rt.version(runtime, lib)

    # --- client per call -------------------------------------------------------------------------------------------------
    def client(self, c: dict) -> dict:
        rt, st = c["runtime"], self.st
        lib = c.get("lib") or ""
        if rt == "python":
            shape = "requests.module" if c.get("implicit") else c["shape"]
            pylib = shape.split(".")[0]
            kwargs, dropped = replay_kwargs(pylib, c.get("kwargs") or {})
            label_lib = "" if pylib == "mail" else pylib        # the standard library's imaplib / smtplib
        else:
            shape, kwargs, dropped = c["shape"], {}, []
            label_lib = shape if rt == "node" and shape in ("axios", "ioredis") else ""
        ok, version = self.rt.available(rt, label_lib)
        if not ok:
            raise Unavailable(version)
        tls = bool(st["tls"]) and self.standin().tls_ok and shape not in REDIS_SHAPES and not shape.startswith("mail.")
        key = Cache.key("client", rt, shape, kwargs, c.get("verb") or "get", version, tls,
                        {k: st[k] for k in ("calls", "runs", "rtt_ms", "loopback_runs")}, self.rt.pins.get(label_lib))
        got = self.cache.get(key)
        if got:
            return got
        with self._lock:
            s = self.standin()
            res = {"shape": shape, "runtime": version, "tls": tls, "kwargs": kwargs, "not_replayed": dropped, "calls": int(st["calls"]),
                   "rtt_ms": float(st["rtt_ms"])}
            for label, rtt, runs in (("rtt", float(st["rtt_ms"]), int(st["runs"])), ("loopback", 0.0, int(st["loopback_runs"]))):
                if runs <= 0:
                    continue
                sides = {"before": {"ms": [], "conns": [], "tls": [], "hash": set()}, "after": {"ms": [], "conns": [], "tls": [], "hash": set()}}
                for _ in range(runs):
                    for side in ("before", "after"):
                        req = self._client_req(rt, shape, kwargs, c, side, tls, rtt)
                        a = s.counts()
                        out, _, killed = self.rt.call(rt, req, lib=label_lib, timeout_s=float(st["child_timeout_s"]))
                        d = s.delta(a, s.counts())
                        if killed or out.get("error"):
                            raise RuntimeError(f"harness: {out.get('error') or 'stopped at the timeout'}"[:200])
                        sd = sides[side]
                        sd["ms"].append(float(out["ms_per_call"]))
                        sd["conns"].append(d["redis_connections"] if shape in REDIS_SHAPES else
                                           d["mail_connections"] if shape.startswith("mail.") else d["connections"])
                        sd["tls"].append(d["tls_handshakes"])
                        sd["hash"].add(out.get("hash"))
                res[label] = {side: {"ms": med(v["ms"]), "spread": spread(v["ms"]), "runs": len(v["ms"]), "connections": med(v["conns"]),
                                     "tls_handshakes": med(v["tls"]), "hashes": len(v["hash"])} for side, v in sides.items()}
                res[label]["same"] = sides["before"]["hash"] == sides["after"]["hash"]
            self.cache.put(key, res)
            return res

    def _client_req(self, rt, shape, kwargs, c, side, tls, rtt):
        s, st = self.standin(), self.st
        if rt == "python":
            req = {"op": "client", "lib": shape, "kwargs": kwargs, "verb": c.get("verb") or "get", "calls": int(st["calls"]),
                   "mode": "per_call" if side == "before" else "shared", "cafile": s.cafile if tls else ""}
            if shape == "redis.Redis":
                req["redis"] = list(s.redis(rtt))
                req["base"] = ""
            elif shape.startswith("mail."):
                req["mail"] = list(s.mail(shape.split(".")[1], rtt))
                req["base"] = ""
            else:
                req["base"] = s.http(tls=tls, rtt_ms=rtt)
            return req
        mode = "per_call" if side == "before" else "shared"
        if rt == "node":
            return {"op": "client", "lib": shape if shape in ("axios", "ioredis") else "agent", "base": s.http(tls=tls, rtt_ms=rtt),
                    "redis": list(s.redis(rtt)), "calls": int(st["calls"]), "mode": mode, "cafile": s.cafile if tls else "",
                    "agent_options": {k: v for k, v in (c.get("kwargs") or {}).items()
                                      if k in ("keepAlive", "maxSockets", "maxFreeSockets", "timeout")}}
        if rt == "rust":
            return {"op": "client", "lib": "redis" if shape == "redis" else "reqwest", "base": s.http(tls=tls, rtt_ms=rtt),
                    "redis": list(s.redis(rtt)), "calls": int(st["calls"]), "mode": mode, "cafile": s.cafile if tls else ""}
        if rt == "java":
            return {"op": "client", "base": s.http(tls=tls, rtt_ms=rtt), "calls": int(st["calls"]), "mode": mode, "cafile": s.cafile if tls else ""}
        return {"op": "client", "base": s.http(tls=tls, rtt_ms=rtt), "calls": int(st["calls"]),
                "mode": "transport_per_call" if side == "before" else "shared", "cafile": s.cafile if tls else ""}

    # --- blocking in async -----------------------------------------------------------------------------------------------
    def block(self, c: dict) -> dict:
        rt, st, call = c["runtime"], self.st, c.get("replay_as") or c["call"]
        lib = call.split(".")[0] if rt == "python" and call.split(".")[0] in ("requests", "httpx") else ""
        ok, version = self.rt.available(rt, lib)
        if not ok:
            raise Unavailable(version)
        params = {"call_ms": float(st["call_ms"]), "handlers": int(st["handlers"]), "heartbeat_ms": float(st["heartbeat_ms"])}
        if rt == "rust":
            call = "command_output" if "Command" in call or call.endswith(("output", "status")) else "thread_sleep"
            params["workers"] = int(st["rust_workers"])
        elif rt == "java":
            call = "thread_sleep" if "sleep" in call.lower() else "url_connection"
            params["pool"] = int(st["java_pool"])
        if call == "time.sleep" and isinstance(c.get("sleep_s"), (int, float)) and 0 < float(c["sleep_s"]) <= 5:
            params["sleep_s"] = float(c["sleep_s"])
        for k in ("iterations", "keylen", "digest"):
            if c.get(k):
                params[k] = c[k]
        key = Cache.key("block", rt, call, version, params, int(st["block_runs"]))
        got = self.cache.get(key)
        if got:
            return got
        with self._lock:
            s = self.standin()
            sides = {"before": [], "after": []}
            for _ in range(int(st["block_runs"])):
                for side in ("before", "after"):
                    req = {"op": "block", "call": call, "mode": side, "base": s.http(server_ms=float(st["call_ms"])),
                           "use_async": call == "time.sleep", **params}
                    out, _, killed = self.rt.call(rt, req, lib=lib, timeout_s=float(st["child_timeout_s"]))
                    if killed or out.get("error"):
                        raise RuntimeError(f"harness: {out.get('error') or 'stopped at the timeout'}"[:200])
                    sides[side].append(out)
            res = {"call": call, "runtime": version, **params, "runs": int(st["block_runs"]),
                   "same": {o.get("hash") for o in sides["before"]} == {o.get("hash") for o in sides["after"]}}
            for side, outs in sides.items():
                mid = sorted(outs, key=lambda o: o["wall_ms"])[len(outs) // 2]
                res[side] = {"stall_ms": med([o["stall_ms"] for o in outs]), "stall_spread": spread([o["stall_ms"] for o in outs]),
                             "wall_ms": med([o["wall_ms"] for o in outs]), "wall_spread": spread([o["wall_ms"] for o in outs]),
                             "timeline": {"start_ms": mid.get("start_ms"), "wall_ms": round(mid["wall_ms"], 2), "spans": mid.get("spans") or [],
                                          "stalls": mid.get("stalls") or []}}
            self.cache.put(key, res)
            return res

    # --- no timeout ------------------------------------------------------------------------------------------------------
    def hang(self, c: dict) -> dict:
        rt, st, call = c["runtime"], self.st, c["call"]
        lib = "requests" if rt == "python" and call.startswith("requests.") else ""
        ok, version = self.rt.available(rt, lib)
        if not ok:
            raise Unavailable(version)
        if rt == "python":
            hcall = "requests.get" if call.startswith("requests.") else call
        elif rt == "node":
            hcall = call if call in ("fetch", "axios") else "http.request"
            lib = "axios" if call == "axios" else ""
        elif rt == "rust":
            hcall = "reqwest"
        elif rt == "java":
            hcall = "url_connection" if "URLConnection" in call or "openConnection" in call else "http_client"
        else:
            hcall = "default_client" if call != "http.Client{}" else "client"
        deadline, fix = float(st["deadline_s"]), float(st["fix_timeout_s"])
        key = Cache.key("hang", rt, hcall, version, deadline, fix, int(st["hang_runs"]))
        got = self.cache.get(key)
        if got:
            return got
        with self._lock:
            s = self.standin()
            sides = {"before": [], "after": []}
            for _ in range(int(st["hang_runs"])):
                for side in ("before", "after"):
                    to = None if side == "before" else fix
                    if rt == "python":
                        req = {"op": "hang", "call": hcall, "url": s.hang(), "timeout_s": to}
                    elif rt in ("node", "rust", "java"):
                        req = {"op": "hang", "call": hcall, "url": s.hang(), "timeout_ms": (to or 0) * 1000}
                    else:
                        req = {"op": "hang", "url": s.hang(), "mode": hcall if side == "before" else "client", "timeout_ms": (to or 0) * 1000}
                    out, secs, killed = self.rt.call(rt, req, lib=lib, timeout_s=deadline)
                    if not killed and out.get("error") and not out.get("returned"):
                        raise RuntimeError(f"harness: {out.get('error')}"[:200])
                    sides[side].append({"returned": not killed, "seconds": round(min(secs, deadline) if killed else float(out.get("seconds") or secs), 3),
                                        "error": "" if killed else str(out.get("error") or "")})
            res = {"call": hcall, "runtime": version, "deadline_s": deadline, "fix_timeout_s": fix, "runs": int(st["hang_runs"])}
            for side, outs in sides.items():
                res[side] = {"returned": sum(1 for o in outs if o["returned"]), "of": len(outs), "seconds": med([o["seconds"] for o in outs]),
                             "spread": spread([o["seconds"] for o in outs]), "error": outs[-1]["error"] if outs else ""}
            self.cache.put(key, res)
            return res


    # --- a database pool or engine per call (the dbconn kind's sandbox) ------------------------------------------------------
    def db(self, c: dict, say=None) -> dict:
        """A pool built per call opens a new connection per call: `SELECT 1` on a new connection each time against one reused
        connection, in the PostgreSQL sandbox (dbconn's measurement, once per scan)."""
        key = Cache.key("db_pool")
        got = self.cache.get(key)
        if got:
            return got
        from ..dbconn import _measure_connections, settings_of as db_settings
        with self._lock:
            m = _measure_connections(db_settings({}), say or (lambda t: None))
        if m.get("error"):
            raise RuntimeError(f"sandbox: {m['error']}"[:200])
        self.cache.put(key, m)
        return m

    # --- calls in a loop -------------------------------------------------------------------------------------------------
    def inloop(self, c: dict) -> dict:
        """`loop_items` calls one after another (as written) against at most `loop_bound` in flight (or one batched
        embeddings call), at the simulated round trip; the stand-in counts requests, the most in flight at once and
        connections, the harness the most calls in flight at once; answers hashed in item order."""
        rt, st = c["runtime"], self.st
        lib = c.get("lib") or ""
        pylib = "httpx" if lib in ("openai", "anthropic") else lib
        label_lib = pylib if rt == "python" else ""
        ok, version = self.rt.available(rt, label_lib)
        if not ok:
            raise Unavailable(version)
        tls = bool(st["tls"]) and self.standin().tls_ok
        items, bound = int(st["loop_items"]), int(st["loop_bound"])
        batch = bool(c.get("batch"))
        key = Cache.key("inloop", rt, pylib, c.get("verb") or "get", c.get("sdk") or "", c.get("mode") or "await", batch, version, tls,
                        {k: st[k] for k in ("loop_items", "loop_bound", "loop_runs", "rtt_ms", "embed_item_ms", "batch_max")})
        got = self.cache.get(key)
        if got:
            return got
        with self._lock:
            s = self.standin()
            sides = {"before": {"ms": [], "peak": [], "requests": [], "conns": [], "hash": set()},
                     "after": {"ms": [], "peak": [], "requests": [], "conns": [], "hash": set()}}
            for _ in range(int(st["loop_runs"])):
                for side in ("before", "after"):
                    base = s.http(tls=tls, rtt_ms=float(st["rtt_ms"]))
                    req = {"op": "inloop", "lib": pylib if rt == "python" else "fetch", "verb": c.get("verb") or "get", "sdk": c.get("sdk") or "",
                           "base": base, "items": items, "bound": bound, "mode": "as_written" if side == "before" else "fix", "batch": batch,
                           "item_ms": float(st["embed_item_ms"]), "batch_max": int(st["batch_max"]), "cafile": s.cafile if tls else "",
                           "async": c.get("mode") != "sync"}
                    a = s.counts()
                    env = {"NODE_EXTRA_CA_CERTS": s.cafile} if rt == "node" and tls else None
                    out, _, killed = self.rt.call(rt, req, lib=label_lib, timeout_s=float(st["child_timeout_s"]), env=env)
                    b = s.counts()
                    d = s.delta(a, b)
                    if killed or out.get("error") or out.get("answered") != items:
                        raise RuntimeError(f"harness: {out.get('error') or 'stopped at the timeout or answered too few'}"[:200])
                    sd = sides[side]
                    sd["ms"].append(float(out["wall_ms"]))
                    sd["peak"].append(int(out.get("peak_in_flight") or 0))
                    sd["requests"].append(d["requests"])
                    sd["conns"].append(d["connections"])
                    sd["hash"].add(out.get("hash"))
            res = {"runtime": version, "tls": tls, "items": items, "bound": bound, "batch": batch, "rtt_ms": float(st["rtt_ms"]),
                   "item_ms": float(st["embed_item_ms"]) if c.get("sdk") == "embeddings" else 0.0, "runs": int(st["loop_runs"]),
                   "same": sides["before"]["hash"] == sides["after"]["hash"] and len(sides["before"]["hash"]) == 1,
                   **{side: {"ms": med(v["ms"]), "spread": spread(v["ms"]), "peak_in_flight": max(v["peak"]), "requests": med(v["requests"]),
                             "connections": med(v["conns"])} for side, v in sides.items()}}
            self.cache.put(key, res)
            return res


# --- verdicts ----------------------------------------------------------------------------------------------------------------

def time_verdict(m: dict, min_gain: float) -> str:
    """'gain' when the fix is `min_gain` times faster with the runs' spreads apart, 'shared' when as fast (the library
    shares it already), 'no_gain' between, 'differs' when the outputs differ."""
    b, a = m.get("before") or {}, m.get("after") or {}
    if not m.get("same", True):
        return "differs"
    sb, sa = b.get("spread") or [0, 0], a.get("spread") or [0, 0]
    if a.get("ms") and b.get("ms") and b["ms"] / a["ms"] >= min_gain and sb[0] > sa[1]:
        return "gain"
    if a.get("ms") and b.get("ms") and b["ms"] / a["ms"] < 1.1:
        return "shared"
    return "no_gain"


def db_verdict(m: dict, min_gain: float) -> str:
    b, a = m.get("new_connection_ms") or [], m.get("pooled_ms") or []
    if not b or not a:
        return "no_gain"
    return "gain" if min(b) > max(a) and statistics.median(b) / max(statistics.median(a), 1e-6) >= min_gain else "no_gain"

def client_verdict(m: dict, min_gain: float) -> str:
    """'gain' | 'shared' (connections already reused: nothing to gain) | 'no_gain' | 'differs'."""
    r = m.get("rtt") or {}
    b, a = r.get("before") or {}, r.get("after") or {}
    if not r.get("same", True):
        return "differs"
    if (b.get("connections") or 0) <= (a.get("connections") or 0):
        return "shared"
    sb, sa = b.get("spread") or [0, 0], a.get("spread") or [0, 0]
    if a.get("ms") and b.get("ms") and b["ms"] / a["ms"] >= min_gain and sb[0] > sa[1]:
        return "gain"
    return "no_gain"


def block_verdict(m: dict) -> str:
    """'gain' when the calls stalled the loop one after another before and overlapped after (beyond the spread, at least
    handlers/2 times shorter), 'no_gain', or 'differs'."""
    b, a = m.get("before") or {}, m.get("after") or {}
    if not m.get("same", True):
        return "differs"
    sb, sa = b.get("stall_spread") or [0, 0], a.get("stall_spread") or [0, 0]
    need = max(2.0, float(m.get("handlers") or 2) / 2)
    if a.get("stall_ms") is not None and b.get("stall_ms") and sb[0] > sa[1] and b["stall_ms"] >= need * max(a["stall_ms"], 0.001):
        return "gain"
    return "no_gain"


def hang_verdict(m: dict) -> str:
    """'gain' when the call as written was still waiting at the deadline on every run and the fixed call returned on every
    run within its timeout (plus one second); 'has_default' when the call as written returned by itself; 'no_gain'."""
    b, a = m.get("before") or {}, m.get("after") or {}
    if b.get("returned"):
        return "has_default"
    if a.get("returned") == a.get("of") and (a.get("seconds") or 1e9) <= float(m.get("fix_timeout_s") or 0) + 1.0:
        return "gain"
    return "no_gain"
