"""Measurements on the engine: a growth curve (time against input size for an attack family), the same-matches check
of two patterns on a corpus, compile cost per call, and the fit that names the growth order.

Every number here comes from harness.Engines.call: the pattern ran on its own engine in a child process.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from pathlib import Path

from . import harness
from .syntax import attack

NOISE_MS = 0.02     # below this a timing is noise for the fit


def settings_of(cfg: dict | None) -> dict:
    """The `[kinds.regex]` settings with generous defaults: nothing here is a fixed limit."""
    c = dict(cfg or {})
    return {
        "max_input_bytes": int(c.get("max_input_bytes", 128 * 1024)),     # the largest attack string measured
        "min_input_bytes": int(c.get("min_input_bytes", 16)),
        "stall_ms": float(c.get("stall_ms", 100)),                        # what one match must take to count as a stall
        "budget_ms": float(c.get("budget_ms", 1000)),                     # one run slower than this stops the curve
        "timeout_s": float(c.get("timeout_s", 10)),                       # hard timeout of one child process
        "runs": int(c.get("runs", 5)),                                    # repeated runs per size (fewer once slow)
        "slow_ms": float(c.get("slow_ms", 100)),                          # verified slow: this long at the stated size
        "superlinear_slope": float(c.get("superlinear_slope", 1.5)),
        "max_pattern_chars": int(c.get("max_exp_chars", 64)),
        "corpus_size": int(c.get("corpus_size", 2000)),
        "families": int(c.get("families", 6)),
        "compile_calls": int(c.get("compile_calls", 200)),
        "typical_bytes": int(c.get("typical_bytes", 256 * 1024)),
        "workers": int(c.get("workers", 0)),
        "memory_mb": int(c.get("memory_mb", 2048)),
        "python": c.get("python") or "",
        "seed": int(c.get("seed", 7)),
        "bounded_ok_ms": float(c.get("bounded_ok_ms", c.get("slow_ms", 100))),
        "restart_skip": bool(c.get("restart_skip", True)),                # offer the scan helper where no pattern can fix a restart
        "typical_cost_ms": float(c.get("typical_cost_ms", 1.0)),          # what a fix may add on ordinary text before it is a trade-off
        "class_strings": int(c.get("class_strings", 20000)),              # strings with one character per alphabet class swapped in
        "table_sizes": [int(x) for x in (c.get("table_sizes") or [4096, 65536, 262144])],   # ordinary text a table or word loop runs on
        "plant_every": int(c.get("plant_every", 4096)),                   # one string a pattern matches every this many characters
        "min_gain_ms": float(c.get("min_gain_ms", 1.0)),                  # a saving smaller than this at the largest size is not a finding
        "literal_min": int(c.get("literal_min", 3)),                      # the shortest required literal worth looking for first
    }


class Cache:
    """Measurements kept between runs (`<out>/kinds/regex-measure.json`): the same pattern, engine version, request and
    harness version are never measured twice."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict = {}
        if path and path.exists():
            try:
                self.data = json.loads(path.read_text())
            except ValueError:
                self.data = {}
        self.dirty = False

    @staticmethod
    def key(*parts) -> str:
        return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]

    def get(self, k):
        return self.data.get(k)

    def put(self, k, v):
        self.data[k] = v
        self.dirty = True

    def save(self):
        if self.path and self.dirty:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data))
            self.dirty = False


def sizes(fam: dict, lo: int, hi: int) -> list[int]:
    """Pump counts that make the attack string about lo, 2lo, 4lo ... hi characters."""
    unit = max(1, len(fam["pump"]))
    fixed = len(fam["prefix"]) + len(fam["suffix"])
    out, L = [], lo
    while L <= hi:
        n = max(1, (L - fixed) // unit)
        if not out or n > out[-1]:
            out.append(n)
        L *= 2
    return out


def _median(xs):
    return statistics.median(xs) if xs else None


def time_inputs(eng: harness.Engines, engine: str, pattern: str, flags: str, mode: str, inputs: list[str], st: dict, *,
                take: int | None = None, runs: int | None = None, code: dict | None = None, op: dict | None = None) -> dict:
    """Times of one pattern on growing inputs: points [[len, median ms, min, max, runs]], `stopped` when a run passed
    the budget, `killed` when the hard timeout ended the child (the next size took at least that long). `code`: a fix
    written as a function ({code, entry}) runs in place of the pattern; `op`: another request (a table, a word loop)."""
    req = {"op": "time", "pattern": pattern, "flags": flags, "mode": mode, "inputs": inputs, "runs": runs or st["runs"],
           "budget_ms": st["budget_ms"], "take": take, **(code or {}), **(op or {})}
    lines, killed, took = eng.call(engine, req, timeout_s=st["timeout_s"])
    pts, err, stopped = [], None, None
    for ln in lines:
        if "error" in ln and "i" not in ln:
            err = ln.get("detail") or ln["error"]
        elif "stopped" in ln:
            stopped = ln["stopped"]
        elif "i" in ln:
            ms = [float(x) for x in ln.get("ms") or []]
            if ln.get("error"):
                err = ln["error"]
            pts.append([int(ln["len"]), _median(ms), min(ms), max(ms), len(ms)])
    out = {"points": pts, "killed": killed, "stopped": stopped is not None, "error": err}
    if killed:
        done = len(pts)
        if done < len(inputs):
            out["censored"] = [len(inputs[done]), round(took * 1000, 1)]      # at least this long at this size
    return out


def _regress(xs, ys):
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if not den:
        return 0.0, 0.0
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    ss = sum((y - my) ** 2 for y in ys)
    return b, (b * b * den / ss) if ss else 0.0


def fit(points: list[list]) -> dict:
    """The growth order of a curve: the slope of log time against log size over the top points above the noise floor
    (1 linear, 2 quadratic, ...); when log time is linear in the size itself and that slope is steep, exponential, with
    its factor per character."""
    pts = [(p[0], p[1]) for p in points if p[1] is not None and p[1] >= NOISE_MS and p[0] > 0]
    if len(pts) < 2:
        return {"order": "flat", "slope": None}
    top = pts[-min(len(pts), 5):]
    k, r2_poly = _regress([math.log(p[0]) for p in top], [math.log(p[1]) for p in top])
    b, r2_exp = _regress([float(p[0]) for p in top], [math.log(p[1]) for p in top])
    if len(top) >= 3 and k >= 2.6 and r2_exp >= 0.9 and (r2_exp >= r2_poly or k >= 4.5) and math.exp(b) >= 1.05:
        return {"order": "exponential", "slope": round(k, 2), "per_char": round(math.exp(b), 3)}
    if k >= 4.5:
        order = "exponential"
    elif k >= 2.6:
        order = "cubic"
    elif k >= 1.6:
        order = "quadratic"
    elif k >= 1.25:
        order = "super-linear"
    else:
        order = "linear"
    return {"order": order, "slope": round(k, 2)}


SUPER = ("exponential", "cubic", "quadratic", "super-linear")


def grow(eng: harness.Engines, engine: str, pattern: str, flags: str, mode: str, fam: dict, st: dict, cache: Cache | None = None,
         *, take: int | None = None, version: str = "", code: dict | None = None) -> dict:
    """The curve of one attack family: doubling sizes up to `max_input_bytes`; when it jumps (a doubling costs more
    than 16x) or the child is killed, the steps between the last two sizes are measured one pump at a time so an
    exponential curve shows its factor per character."""
    k = Cache.key("grow", harness.HARNESS_VERSION, engine, version, pattern, flags, mode, fam, take, st["max_input_bytes"],
                  st["min_input_bytes"], st["budget_ms"], st["runs"], *([code] if code else []))
    if cache is not None and cache.get(k):
        return cache.get(k)
    ns = sizes(fam, st["min_input_bytes"], st["max_input_bytes"])
    got = time_inputs(eng, engine, pattern, flags, mode, [attack(fam, n) for n in ns], st, take=take, code=code)
    pts = list(got["points"])
    censored = got.get("censored")
    killed, stopped, err = got["killed"], got["stopped"], got.get("error")
    # A curve that ran out of budget between two doublings: measure the steps between the last size that finished in
    # time and the one that did not, finer each round, so an exponential curve shows its factor per character.
    lo_i = max((i for i, p in enumerate(pts) if p[1] is not None and p[1] <= st["budget_ms"]), default=-1)
    a_ms = pts[lo_i][1] if lo_i >= 0 else 0.0
    b_ms = pts[lo_i + 1][1] if lo_i + 1 < len(pts) else (censored[1] if censored else None)
    jumped = (killed or stopped) and b_ms is not None and (a_ms or NOISE_MS) * 16 < b_ms
    if jumped:
        n_lo = ns[lo_i] if lo_i >= 0 else 0
        n_hi = ns[lo_i + 1] if lo_i + 1 < len(ns) else ns[-1]
        fine_st = {**st, "timeout_s": max(2.0, min(st["timeout_s"], 3 * st["budget_ms"] / 1000))}
        for _ in range(3):
            step = max(1, (n_hi - n_lo) // 8)
            seq = list(range(n_lo + step, n_hi, step))
            if not seq:
                break
            more = time_inputs(eng, engine, pattern, flags, mode, [attack(fam, n) for n in seq], fine_st, take=take, runs=min(st["runs"], 3),
                               code=code)
            pts += more["points"]
            if more.get("censored"):
                censored = more["censored"] if not censored or more["censored"][0] < censored[0] else censored
            fine = [i for i, p in enumerate(more["points"]) if p[1] is not None and p[1] <= st["budget_ms"]]
            if step == 1 or len(more["points"]) == len(seq) and not more["stopped"]:
                break
            last = fine[-1] if fine else -1
            n_lo = seq[last] if last >= 0 else n_lo
            n_hi = seq[last + 1] if last + 1 < len(seq) else n_hi
    pts = sorted({p[0]: p for p in pts}.values())
    g = fit(pts)
    out = {"family": fam, "points": pts, "fit": g, "killed": killed, "stopped": stopped, "censored": censored, "error": err}
    if cache is not None:
        cache.put(k, out)
    return out


def at(curve: dict, length: int) -> list | None:
    """The measured point at a length (exact), or None."""
    for p in curve.get("points") or []:
        if p[0] == length:
            return p
    return None


def results(eng: harness.Engines, engine: str, pattern: str, flags: str, mode: str, inputs: list[str], st: dict, *,
            take: int | None = None, code: dict | None = None, op: dict | None = None) -> list | None:
    req = {"op": "results", "pattern": pattern, "flags": flags, "mode": mode, "inputs": inputs, "take": take, **(code or {})}
    if op:
        req.update({**op, "results": True})
    lines, killed, _ = eng.call(engine, req, timeout_s=st["timeout_s"] * 2)
    for ln in lines:
        if "results" in ln:
            return ln["results"]
    return None


def same_matches(eng: harness.Engines, engine: str, before: str, after: str, flags: str, mode: str, corpus: list[str], st: dict, *,
                 take_before: int | None = None, take_after: int | None = None, cmp=None, code_after: dict | None = None,
                 op_before: dict | None = None, op_after: dict | None = None) -> dict:
    """Both sides on the same corpus on the engine: compared, differed, the first differing string (generated, never
    a customer's) or None when a side could not run. `cmp(a, b)` compares two results (default: equal). `code_after`:
    the after side is a fix written as a function; `op_before`/`op_after`: a table or word-loop request per side."""
    a = results(eng, engine, before, flags, mode, corpus, st, take=take_before, op=op_before)
    b = results(eng, engine, after, flags, mode, corpus, st, take=take_after, code=code_after, op=op_after)
    if a is None or b is None or len(a) != len(corpus) or len(b) != len(corpus):
        return {"held": None, "compared": 0, "differed": 0, "example": None, "matching": 0}
    eq = cmp or (lambda x, y: x == y)
    diff = [i for i in range(len(corpus)) if not eq(a[i], b[i])]
    matching = sum(1 for r in a if r not in (None, False, 0, []))
    return {"held": not diff, "compared": len(corpus), "differed": len(diff), "matching": matching,
            "example": (corpus[diff[0]][:80] if diff else None)}


def compile_cost(eng: harness.Engines, engine: str, pattern: str, flags: str, mode: str, sample: str, st: dict) -> dict | None:
    lines, _, _ = eng.call(engine, {"op": "compile", "pattern": pattern, "flags": flags, "mode": mode, "inputs": [sample],
                                    "n": st["compile_calls"], "runs": st["runs"]}, timeout_s=st["timeout_s"])
    for ln in lines:
        if "per_call_compiled_each_ms" in ln:
            return ln
        if "error" in ln:
            return {"error": ln.get("detail") or ln["error"]}
    return None


def spread_of(p: list | None) -> tuple | None:
    return (p[2], p[3]) if p else None


def gain_beyond_spread(before: list | None, after: list | None) -> bool:
    """A gain only when the slowest after-run is faster than the fastest before-run."""
    if not before or not after:
        return False
    return after[3] < before[2]
