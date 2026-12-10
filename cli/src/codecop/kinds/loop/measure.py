"""Measurements of the loop and setup kinds in CodeCop's own child (run_codec.py), and the verdicts they rest on.

- loop: per size, `handlers` concurrent handlers doing the library call on a generated payload on the event loop (as
  written), in a thread and in a process pool (the fixes); a heartbeat measures the loop's lateness. The verdict is at the
  largest known size: the per-request stall (one call alone) must reach `stall_matters_ms`, and a fix must cut the longest
  stall at least handlers/2 times beyond the spread with the same results' hash. A thread that does not cut it is kept
  and said; the process pool is then the fix.
- setup: `calls` calls building the object every call against once, runs interleaved; time per call beyond the spread.

Cached per call, sizes, runtime and settings in `<out>/kinds/loop-measure.json` (setup: `setup-measure.json`).
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from ..calls.harness import Runtimes, Unavailable, child_env
from ..calls.measure import Cache, med, spread

MEASURE_VERSION = "1"
HERE = Path(__file__).parent
PAYLOADS = HERE.parent.parent / "payloads.py"
LOOP_SETTINGS = {
    "python": "", "provision": True,
    "stall_matters_ms": 10.0,   # a per-request stall below this at the largest known size is nothing to gain
    "sizes": 4,                 # sizes on the curve: small, typical, between, largest
    "runs": 3,                  # runs per mode and size, interleaved
    "heartbeat_ms": 5.0,
    "process_pool": True,       # measure the process pool too (a thread does not cut a stall of a call that holds the GIL)
    "wall_cost_max": 2.0,       # the fix's handlers' wall time over this times the original's: the hand-off costs more (a trade-off)
    "bcrypt_rounds": 12,        # the library default, when the code names no cost factor
    "child_timeout_s": 900,
    "max_sites": 50000,
    "max_loop_hops": 3,
    "max_size_bytes": 64_000_000,   # the largest payload generated, whatever a note or the code says
    "max_image_pixels": 100_000_000,    # the largest image generated for a heavy library's replay (heavy.py), whatever is stated
    "max_inflight_bytes": 64_000_000,   # handlers x payload size at one size: fewer handlers above it (parsed results take several times that)
    "blocking_max_depth": 3,    # calls followed from an async function into sync functions of the repository, to a blocking call
    "flag_single_file": False,  # one file read or written outside any loop is set aside (its size is not in the code); true flags it
    "flag_per_file": True,      # the flags of one file are one finding that lists its sites (line, function, what blocks, code)
    "flag_sites_max": 200,      # sites listed on that finding; the rest are counted (sites_total)
    "flag_sites_listed": 50,    # of those, listed in text (the pull-request comment, the MCP and hand-off text); then "+N more"
}
SETUP_SETTINGS = {
    "python": "", "provision": True,
    "calls": 200, "runs": 5,
    "model_calls": 20,          # builds per run of a model, tokenizer or SDK client stand-in (each takes milliseconds or more)
    "min_saved_ms": 0.2,        # a saving per call below this is already cheap (measured)
    "min_gain": 1.3,            # a ratio below this is as cheap as one build: already shared (the library caches)
    "child_timeout_s": 600,
    "max_sites": 50000,
    "max_loop_hops": 3,
}


def settings_of(cfg: dict | None, defaults: dict) -> dict:
    return {**defaults, **{k: v for k, v in (cfg or {}).items() if k in defaults}}


class Child:
    """CodeCop's interpreter with the library the call needs (provisioned into CodeCop's cache at the repository's pin),
    and one call into run_codec.py with the allowlisted environment."""

    def __init__(self, settings: dict, root: Path | None):
        self.rt = Runtimes({"python": settings.get("python") or "", "provision": settings.get("provision", True)}, root)
        self._versions: dict[str, str] = {}

    def call(self, req: dict, lib: str, timeout_s: float) -> dict:
        exe, _ = self.rt.python_for(lib)
        p = subprocess.Popen([exe, "-I", str(HERE / "run_codec.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, env=child_env(), start_new_session=True,
                             cwd=str(child_env()["HOME"]))
        try:
            so, _ = p.communicate(json.dumps(req), timeout=timeout_s)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise RuntimeError("the harness child was stopped at its timeout") from None
        lines = [ln for ln in (so or "").splitlines() if ln.strip().startswith("{")]
        try:
            got = json.loads(lines[-1]) if lines else {}
        except ValueError:
            got = {}
        if not got or got.get("error"):
            raise RuntimeError(f"harness: {got.get('error') or 'no answer'}"[:120])
        return got

    def version(self, lib: str) -> str:
        if lib not in self._versions:
            try:
                got = self.call({"op": "version"}, lib, 120)
                v = f"CPython {got.get('python', '')}"
                if lib:
                    v += f", {lib} {(got.get('libs') or {}).get(lib, '?')}"
                self._versions[lib] = v
            except (RuntimeError, Unavailable) as e:
                raise Unavailable(str(e)) from None
        return self._versions[lib]

    def available(self, lib: str) -> tuple[bool, str]:
        try:
            self.rt.python_for(lib)
            return True, self.version(lib)
        except Unavailable as e:
            return False, str(e)


class LoopMeasurer:
    def __init__(self, settings: dict, root: Path | None, out_dir: Path | None):
        self.st = settings_of(settings, LOOP_SETTINGS)
        self.child = Child(self.st, root)
        self.cache = Cache(Path(out_dir) / "kinds" / "loop-measure.json" if out_dir else None)

    def codec(self, call: str, lib: str, sizes: list[int], handlers: int, workers: int, rounds: int | None = None) -> dict:
        """The raw curve: per size {size, call_ms, modes{before|thread|process: [runs]}}, summarised per mode."""
        ok, version = self.child.available(lib)
        if not ok:
            raise Unavailable(version)
        st = self.st
        modes = ["before", "thread"] + (["process"] if st["process_pool"] else [])
        sizes = sorted({max(1, min(int(s), int(st["max_size_bytes"]))) for s in sizes})
        key = Cache.key(MEASURE_VERSION, "codec", call, version, sizes, handlers, workers, rounds, modes,
                        {k: st[k] for k in ("runs", "heartbeat_ms", "max_inflight_bytes")})
        got = self.cache.get(key)
        if got:
            return got
        t = time.monotonic()
        by_size = {str(x): max(2, min(int(handlers), int(st["max_inflight_bytes"]) // max(x, 1))) for x in sizes}
        raw = self.child.call({"op": "codec", "call": call, "sizes": sizes, "handlers": int(handlers), "handlers_by_size": by_size,
                               "heartbeat_ms": float(st["heartbeat_ms"]),
                               "runs": int(st["runs"]), "modes": modes, "workers": int(workers), "rounds": rounds,
                               "payloads": str(PAYLOADS), "seed": 1}, lib, float(st["child_timeout_s"]))
        res = {"call": call, "runtime": version, "handlers": int(handlers), "workers": int(workers), "rounds": rounds,
               "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]), "cpus": raw.get("cpus"),
               "seconds": round(time.monotonic() - t, 1), "sizes": []}
        res["sizes"] = curve(raw.get("sizes") or [], int(handlers))
        self.cache.put(key, res)
        return res

    def close(self):
        pass


def curve(raw_sizes: list[dict], handlers: int) -> list[dict]:
    """Per size: the one-call time and, per mode, the median and spread of the runs (the harness's raw rows; the exec
    harness's rows carry `h` where CodeCop's child carries `hash`)."""
    out = []
    for row in raw_sizes:
        s = {"size": row["size"], "call_ms": row["call_ms"], "handlers": row.get("handlers") or int(handlers), "modes": {}}
        for m, runs in (row.get("modes") or {}).items():
            if not runs:
                continue
            s["modes"][m] = {"stall_ms": med([r["stall_ms"] for r in runs]), "stall_spread": spread([r["stall_ms"] for r in runs]),
                             "p99_ms": med([r["p99_ms"] for r in runs]), "p99_spread": spread([r["p99_ms"] for r in runs]),
                             "wall_ms": med([r["wall_ms"] for r in runs]), "wall_spread": spread([r["wall_ms"] for r in runs]),
                             "hashes": sorted({r.get("hash") or r.get("h") or "" for r in runs}),
                             "stalls": (runs[len(runs) // 2].get("stalls") or [])[:32]}
        out.append(s)
    return out


def exec_codec(ex, st: dict, *, call: str, code: str, imports: list[str], func: str, sizes: list[int], handlers: int,
               workers: int, unit_bytes: int, ref: str, finding: str) -> dict:
    """A heavy library's entry call in the exec container (heavy.py): CodeCop's own program `code` (proof level replay: no
    line of the repository) through the loop_helper template, on its own generated input of each size, on the loop, in a
    thread and in a process pool, with the heartbeat. `unit_bytes`: memory per unit of size in flight (a decoded pixel is
    3 bytes), for the handlers per size. {m, ran, same} or {error: exec, r}."""
    modes = ["before", "thread"] + (["process"] if st["process_pool"] else [])
    by_size = {str(x): max(2, min(int(handlers), int(st["max_inflight_bytes"]) // max(x * unit_bytes, 1))) for x in sizes}
    r = ex.run(op="loop_helper", lang="python", proof_level="replay", purpose="exec-loop-codec", ref=ref, finding=finding,
               plan={"func": func, "family": "snippet", "sizes": list(sizes), "handlers": int(handlers), "handlers_by_size": by_size,
                     "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]), "modes": modes, "workers": int(workers),
                     "seed": 1}, snippet=code, imports=imports)
    if not r["ok"]:
        return {"error": "exec", "r": r}
    res = r["result"]
    data, same = res.get("data") or {}, res.get("same") or {}
    rows = curve(data.get("sizes") or [], int(handlers))
    if same.get("held"):
        for row in rows:        # the parent compared every handler's output, size by size
            for mode in row["modes"].values():
                mode["hashes"] = (row["modes"].get("before") or {}).get("hashes") or mode["hashes"]
    libs = (r.get("ran") or {}).get("libs") or {}
    m = {"call": call, "runtime": "CPython (exec container)" + "".join(f", {k} {v}" for k, v in sorted(libs.items())),
         "handlers": int(handlers), "workers": int(workers), "rounds": None, "heartbeat_ms": float(st["heartbeat_ms"]),
         "runs": int(st["runs"]), "cpus": data.get("cpus"), "sizes": rows, "seconds": r.get("seconds")}
    return {"m": m, "ran": r, "same": same}


def cuts(before: dict, after: dict, handlers: int) -> bool:
    """A fix cuts the stall: beyond the spread and at least handlers/2 times shorter (the calls kind's block verdict)."""
    sb, sa = before.get("stall_spread") or [0, 0], after.get("stall_spread") or [0, 0]
    need = max(2.0, float(handlers or 2) / 2)
    return bool(before.get("stall_ms")) and after.get("stall_ms") is not None and sb[0] > sa[1] \
        and before["stall_ms"] >= need * max(after["stall_ms"], 0.001)


def loop_verdict(m: dict, judged: int, st: dict) -> dict:
    """{verdict: gain | below | differs | costs_more | no_gain, fix: thread | process | '', at: the judged row, thread_cut: bool,
    matters_from: size or None}. The per-request stall (one call alone) at the judged size decides "below"."""
    rows = m.get("sizes") or []
    row = next((r for r in rows if r["size"] == judged), rows[-1] if rows else None)
    out = {"verdict": "no_gain", "fix": "", "at": row, "thread_cut": False, "matters_from": matters_from(rows, float(st["stall_matters_ms"]))}
    if not row:
        return out
    modes = row["modes"]
    b = modes.get("before") or {}
    # the floor is judged beyond the runs' own spread: a call a few percent over it on a loaded machine is still below
    sb = b.get("stall_spread") or [0, 0]
    noise = min(max((sb[1] - sb[0]) / max(b.get("stall_ms") or 0, 0.001), 0.0), 0.9) if b.get("stall_ms") else 0.0
    if (row.get("call_ms") or 0) * (1 - noise) < float(st["stall_matters_ms"]):
        out["verdict"] = "below"
        return out
    h = int(row.get("handlers") or m.get("handlers") or 2)
    th = modes.get("thread") or {}
    out["thread_cut"] = cuts(b, th, h)
    # Python: a thread, then a process pool; Node: the API's asynchronous form, then a worker_threads pool
    for name in m.get("fixes") or ("thread", "process"):
        side = modes.get(name) or {}
        if not side or not cuts(b, side, h):
            continue
        if side.get("hashes") != b.get("hashes"):
            out.update(verdict="differs", fix=name)
            return out
        if (side.get("wall_ms") or 0) > float(st["wall_cost_max"]) * max(b.get("wall_ms") or 0, 0.001):
            out.update(verdict="costs_more", fix=name)
            continue
        out.update(verdict="gain", fix=name)
        return out
    return out


def matters_from(rows: list[dict], threshold: float) -> dict | None:
    """The smallest measured size whose one call alone reaches the threshold; else an estimate past the largest (the call's
    time taken as growing in proportion to the size). {size, measured: bool} or None."""
    for r in rows:
        if (r.get("call_ms") or 0) >= threshold:
            return {"size": r["size"], "measured": True}
    big = rows[-1] if rows else None
    if big and big.get("call_ms") and big["call_ms"] > 0 and big["size"] > 0:
        return {"size": int(big["size"] * threshold / big["call_ms"]), "measured": False}
    return None


class SetupMeasurer:
    def __init__(self, settings: dict, root: Path | None, out_dir: Path | None):
        self.st = settings_of(settings, SETUP_SETTINGS)
        self.child = Child(self.st, root)
        self.cache = Cache(Path(out_dir) / "kinds" / "setup-measure.json" if out_dir else None)

    def build(self, what: str, shape: dict, lib: str) -> dict:
        ok, version = self.child.available(lib)
        if not ok:
            raise Unavailable(version)
        st = self.st
        key = Cache.key(MEASURE_VERSION, "setup", what, shape, version, int(st["calls"]), int(st["runs"]))
        got = self.cache.get(key)
        if got:
            return got
        raw = self.child.call({"op": "setup", "what": what, "shape": shape, "calls": int(st["calls"]), "runs": int(st["runs"]),
                               "payloads": str(PAYLOADS), "seed": 1}, lib, float(st["child_timeout_s"]))
        res = {"what": what, "runtime": version, "calls": raw.get("calls"), "runs": raw.get("runs"), "same": bool(raw.get("same"))}
        for side in ("per_call", "once"):
            v = raw.get(side) or {}
            res[side] = {"ms": med(v.get("ms") or []), "spread": spread(v.get("ms") or []), "peak_bytes": v.get("peak_bytes")}
        self.cache.put(key, res)
        return res


def setup_verdict(m: dict, st: dict) -> str:
    """'gain' | 'shared' (as cheap as one build: the library caches) | 'cheap' (saving under min_saved_ms) | 'no_gain' | 'differs'."""
    b, a = m.get("per_call") or {}, m.get("once") or {}
    if not m.get("same", True):
        return "differs"
    if not b.get("ms") or a.get("ms") is None:
        return "no_gain"
    sb, sa = b.get("spread") or [0, 0], a.get("spread") or [0, 0]
    ratio = b["ms"] / max(a["ms"], 1e-6)
    if ratio < float(st["min_gain"]):
        return "shared"
    if b["ms"] - a["ms"] < float(st["min_saved_ms"]):
        return "cheap"
    if sb[0] <= sa[1]:
        return "no_gain"
    return "gain"


__all__ = ["LoopMeasurer", "SetupMeasurer", "loop_verdict", "setup_verdict", "matters_from", "LOOP_SETTINGS", "SETUP_SETTINGS"]
