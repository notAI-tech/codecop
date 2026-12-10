"""Measuring one scenario: before and with the fix, repeated runs interleaved, the counts and the throughput of each run,
the spread, the final-state check, the worker curve, and the verdict. Counts and throughput ratios decide; tail
latencies and lock-wait shares are shown with `verdict: False`.

A call inside a transaction is judged on the time each transaction holds its lock (`lock_hold_ms`, median per committed
transaction), not on throughput: on a busy machine the throughput gain can fall inside the spread of two runs, so the
same code would be called "no gain" one run and "fixed" the next, a state that follows the machine's load. The hold is the mechanism itself, measured on each side (the call's wall time inside it before the fix,
the commit only after), and the other sessions' measured wait for the lock (`lock_wait_ms`) says whether holding it
cost anyone anything: no wait before the fix is nothing to gain. Throughput is still measured and shown; a fix measured
slower beyond the spread is still not a win."""

from __future__ import annotations

import statistics
import time
from typing import Callable

from .. import measure as k_measure, outcome as k_outcome, proof as k_proof, sameness as k_sameness
from .scenarios import VERDICT, WORKER_SENSITIVE, Scenario
from .schedule import WAIT_FLOOR_MS, RunResult, mark_duplicates, run_once

CORRECTNESS = ("duplicates", "lost_updates", "deadlocks", "busy_errors", "failed_writes", "over_limit")
class OverTime(Exception):
    """The kind's time bound (`max_seconds`) was reached before this scenario's next run: it is not judged, not cut short."""


DEFAULTS = {"runs": 3, "workers": [1, 2], "min_gain": 1.2, "sample_ms": 20.0, "timeout_s": 120.0, "seed": 1}


def metrics(scn: Scenario, r: RunResult, sessions: int) -> dict:
    """The numbers of one run, by measure code."""
    out: dict = {}
    c = r.counters
    if scn.code == "queue_claim":
        out["throughput"] = (c.get("done") or 0) / r.elapsed_s if r.elapsed_s else 0
        out["duplicates"] = c.get("duplicates", 0)
    elif scn.code in ("poll_then_mark", "act_without_claim"):
        out["duplicates"] = c.get("duplicates", 0)
        out["throughput"] = (c.get("items") or 0) / r.elapsed_s if r.elapsed_s else 0
    elif scn.code == "fk_without_index":
        out["delete_ms"] = r.p50_wait_ms or 0
        out["throughput"] = r.throughput
    elif scn.code == "call_in_transaction":
        out["throughput"] = r.throughput
        out["failed_writes"] = sum(v for v in r.errors.values() if isinstance(v, int))
        if r.lock_hold_ms:
            out["lock_hold_ms"] = round(statistics.median(r.lock_hold_ms), 3)
            out["lock_wait_ms"] = round(statistics.fmean(r.lock_wait_ms), 3)
    elif scn.code == "read_modify_write":
        applied = int(c.get("sum") or 0)
        out["lost_updates"] = max(0, r.ops - applied)
        out["throughput"] = r.throughput
    elif scn.code == "check_then_insert":
        out["duplicates"] = c.get("duplicates", 0)
        out["throughput"] = r.throughput
    elif scn.code == "check_then_debit":
        out["over_limit"] = c.get("over_limit", 0)
        out["throughput"] = r.throughput
    elif scn.code in ("next_number", "next_number_cliff"):
        # a create that failed on the unique key, or a row that shares its number with another
        out["failed_writes"] = int(r.errors.get("unique", 0)) + int(c.get("duplicates") or 0)
        out["throughput"] = r.throughput
    elif scn.code in ("lock_order", "row_lock_order"):
        out["deadlocks"] = r.errors.get("deadlock", 0)
        out["throughput"] = r.throughput
    elif scn.code == "sqlite_deferred_begin":
        out["busy_errors"] = r.errors.get("busy", 0)
        out["throughput"] = (c.get("sum") or 0) / r.elapsed_s if r.elapsed_s else 0
    elif scn.code == "sqlite_no_wal_timeout":
        out["failed_writes"] = max(0, int(c.get("expected") or 0) - int(c.get("landed") or 0))
        out["throughput"] = (c.get("landed") or 0) / r.elapsed_s if r.elapsed_s else 0
    if r.samples:
        out["lock_wait_share"] = round(100.0 * r.lock_wait_samples / r.samples, 1)
        out["idle_in_tx_share"] = round(100.0 * r.idle_in_tx_samples / r.samples, 1)
    if r.p95_wait_ms is not None and scn.code in ("queue_claim", "fk_without_index"):
        out["p95_wait_ms"] = r.p95_wait_ms
    return out


def run_variant(scn: Scenario, variant: str, make_db: Callable, *, sessions: int, cfg: dict, seed: int, left: int = 1) -> RunResult:
    if cfg.get("until") is not None and time.monotonic() >= float(cfg["until"]):
        raise OverTime(f"the transaction kind's time bound ({cfg.get('max_seconds')} s, setting max_seconds) was reached")
    db = make_db(scn.db_settings.get(variant) or scn.db_settings.get("before") or {})
    try:
        timeout_s = float(cfg["timeout_s"])
        if cfg.get("cut_at_until") and cfg.get("until") is not None:
            # a modelled schedule (shown, never judged): its runs end at the modelled share's bound instead of running past
            # it into a result the bound then throws away; the runs still to make in this round (`left`) share what is
            # left, so a run with the fix is made too and the schedule is shown, not cut to nothing
            timeout_s = max(min(timeout_s, (float(cfg["until"]) - time.monotonic()) / max(int(left), 1)), 1.0)
        return run_once(db, scn.variants[variant], sessions=sessions, operations=scn.operations, seed=seed,
                        sample_ms=float(cfg["sample_ms"]), timeout_s=timeout_s)
    finally:
        db.close()


def measure(scn: Scenario, make_db: Callable, settings: dict | None = None, log=None) -> dict:
    """Run the scenario. Returns {runs: {variant: [metrics...]}, results: {variant: [RunResult]}, lanes, workers, state,
    held, ...}. `make_db(settings)` gives a fresh database for one run (SqliteDb, or PgDb in the sandbox)."""
    cfg = {**DEFAULTS, **(settings or {})}
    runs = max(1, int(cfg["runs"]))
    by: dict[str, list[dict]] = {v: [] for v in scn.variants}
    raw: dict[str, list[RunResult]] = {v: [] for v in scn.variants}
    broken = False
    cut = False
    for rep in range(runs):
        names = list(scn.variants)
        for i, v in enumerate(names):             # interleaved: before, after, before, after ...
            try:
                r = run_variant(scn, v, make_db, sessions=scn.sessions, cfg=cfg, seed=int(cfg["seed"]) + rep, left=len(names) - i)
            except OverTime:
                if not (cfg.get("cut_at_until") and all(by[x] for x in scn.variants)):
                    raise
                cut = True          # a modelled schedule (shown, never judged) at its share's bound: shown with the runs it made
                break
            raw[v].append(r)
            by[v].append(metrics(scn, r, scn.sessions))
            if log:
                log(f"    {scn.code} {v} run {rep + 1}: " + ", ".join(f"{k} {round(x, 2)}" for k, x in by[v][-1].items())
                    + (f"; {r.sessions_cut} session(s) still running when its time ran out: stopped, their unfinished work not counted"
                       if getattr(r, "sessions_cut", 0) else ""))
            if (r.ops == 0 and r.errors.get("first_error")) or r.errors.get("internal"):
                broken = True       # every operation failed on an error no contention explains: the caller says why; no more runs
                break
        if broken or cut:
            break
    workers = []
    if scn.code in WORKER_SENSITIVE and not broken and not cut:
        for n in sorted({int(x) for x in cfg["workers"] if int(x) >= 1 and int(x) < scn.sessions}):
            point = {"n": n}
            for v in ("before", "after"):
                r = run_variant(scn, v, make_db, sessions=n, cfg=cfg, seed=int(cfg["seed"]))
                point[v] = round(metrics(scn, r, n).get(scn.verdict, 0), 3)
            workers.append(point)
        workers.append({"n": scn.sessions, "before": median(by["before"], scn.verdict), "after": median(by["after"], scn.verdict)})
    lanes = {}
    for v in ("before", "after"):
        if raw[v]:
            lanes[v] = mark_duplicates(raw[v][0].lanes) if scn.code in ("poll_then_mark", "queue_claim", "act_without_claim") else _strip(raw[v][0].lanes)
    late = sum(int(getattr(r, "sessions_cut", 0) or 0) for rs in raw.values() for r in rs)
    return {"runs": by, "results": raw, "workers": workers, "lanes": lanes, "cfg": cfg, **({"cut_by_bound": True} if cut else {}),
            **({"sessions_cut": late} if late else {})}


def _strip(lanes: dict) -> dict:
    for segs in lanes.get("sessions") or []:
        for seg in segs:
            del seg[3:]
    return lanes


def values(rows: list[dict], key: str) -> list[float]:
    return [float(r[key]) for r in rows if r.get(key) is not None]


def median(rows: list[dict], key: str) -> float:
    xs = values(rows, key)
    return round(statistics.median(xs), 3) if xs else 0.0


MEASURE_META = {
    # code: (unit, better, verdict)
    "throughput": ("ops/s", "higher", True), "duplicates": ("count", "lower", True), "lost_updates": ("count", "lower", True),
    "deadlocks": ("count", "lower", True), "busy_errors": ("count", "lower", True), "failed_writes": ("count", "lower", True),
    "over_limit": ("count", "lower", True), "delete_ms": ("ms", "lower", True), "lock_wait_share": ("%", "lower", False), "idle_in_tx_share": ("%", "lower", False),
    "p95_wait_ms": ("ms", "lower", False), "lock_hold_ms": ("ms", "lower", True), "lock_wait_ms": ("ms", "lower", False),
}


def build_measures(scn: Scenario, m: dict, fix_variant: str = "after") -> list[dict]:
    """The proof's measures, the verdict's first."""
    before, after = m["runs"]["before"], m["runs"][fix_variant]
    keys = [scn.verdict] + [k for k in ("throughput", "duplicates", "lost_updates", "deadlocks", "busy_errors", "failed_writes",
                                        "over_limit", "delete_ms", "p95_wait_ms", "lock_wait_ms", "lock_wait_share", "idle_in_tx_share")
                            if k != scn.verdict and any(k in r for r in before + after)]
    out = []
    for k in keys:
        b, a = values(before, k), values(after, k)
        if not b or not a:
            continue
        unit, better, verdict = MEASURE_META[k]
        if (k in CORRECTNESS or not verdict) and k != scn.verdict and not any(b) and not any(a):
            continue                                  # an error class that never happened, a share that stayed 0: not a measure
        judged = verdict and (k == scn.verdict or k == "throughput")
        out.append(k_measure(k, unit, statistics.median(b), statistics.median(a), better=better,
                             of=scn.of if k in CORRECTNESS and scn.of else None,
                             spread_before=(min(b), max(b)), spread_after=(min(a), max(a)), runs=len(b), verdict=judged))
    return out


def judge(scn: Scenario, m: dict, kind: str = "transaction") -> dict:
    """{fix_variant, state, reason, held, evidence}: counts first; throughput only beyond the spread; a fix whose final
    state differs from a serial execution is a trade-off; a correctness fix that costs throughput is a trade-off."""
    cfg = m["cfg"]
    gain_min = float(cfg["min_gain"])
    best = None
    for v in [x for x in scn.variants if x != "before"]:
        res = _judge_one(scn, m, v, gain_min)
        rank = {"fixed": 0, "blocked": 1, "nothing_to_gain": 2, "not_judged": 3}[res["state"]]
        if best is None or rank < best[0]:
            best = (rank, res)
    return best[1]


def _held(scn: Scenario, m: dict, variant: str) -> tuple[bool | None, str]:
    """Did the fix leave the state a serial execution leaves? Scenarios with an invariant say so per run; the others
    compare the fix's final state with the run before the fix (same seed, same operations)."""
    rs = m["results"][variant]
    if scn.code == "read_modify_write":
        ok = all(int(r.counters.get("sum") or 0) == r.ops for r in rs)
        return ok, f"{len(rs)} runs: sum equals the updates made" if ok else "the sum differs from the updates made"
    if scn.code in ("fk_without_index", "call_in_transaction"):
        b = [r.state for r in m["results"]["before"]]
        ok = all(r.state == b[i] for i, r in enumerate(rs) if i < len(b))
        return ok, f"{len(rs)} runs: final rows equal to the run without the fix, per seed"
    if scn.code in ("lock_order", "row_lock_order") and any(r.held is None for r in rs):
        want = scn.sessions * scn.operations
        ok = all(r.ops == want for r in rs)
        return ok, f"{len(rs)} runs: every transaction committed once (after retries)"
    held = [r.held for r in rs]
    if any(h is None for h in held):
        return None, ""
    return all(held), f"{len(rs)} runs: {scn.invariant}"


def _judge_one(scn: Scenario, m: dict, variant: str, gain_min: float) -> dict:
    before, after = m["runs"]["before"], m["runs"][variant]
    held, basis = _held(scn, m, variant)
    key = scn.verdict
    b, a = values(before, key), values(after, key)
    tb, ta = values(before, "throughput"), values(after, "throughput")
    ev = {"verdict_measure": key, "before": round(statistics.median(b), 3) if b else None,
          "after": round(statistics.median(a), 3) if a else None}
    if key in CORRECTNESS:
        if not any(b):
            return {"variant": variant, "state": "nothing_to_gain", "reason": "transaction.not_reproduced", "held": held, "basis": basis, "evidence": ev}
        if any(a):
            return {"variant": variant, "state": "blocked", "reason": "no_gain_measured", "held": held, "basis": basis, "evidence": ev}
        if not all(b):
            # it collided in some runs only: a fix whose runs show none may just have drawn the quiet ones
            ev["runs_with_problem"] = f"{sum(1 for x in b if x)} of {len(b)}"
            return {"variant": variant, "state": "not_judged", "reason": "transaction.not_repeated", "held": held, "basis": basis, "evidence": ev}
        if held is False:
            return {"variant": variant, "state": "blocked", "reason": "fix_results_differ", "held": held, "basis": basis, "evidence": ev}
        # the same work done on both sides (every update or act ran; errors would make the side before the fix finish
        # early on less work): only then can a slower fix be called a trade-off on throughput. Not on SQLite: there the
        # throughput of both sides is set by its busy handler's sleeps (the ratio of
        # the two sides moves with the machine's load, so the same SQLite correctness fix can read "fixed" one run and a
        # trade-off the next), so a SQLite throughput ratio is never a claim either way.
        same_work = key in ("lost_updates", "duplicates") and scn.engine != "sqlite"
        if same_work and tb and ta and max(ta) < min(tb) and statistics.median(ta) * gain_min < statistics.median(tb):
            ev["throughput_ratio"] = round(statistics.median(ta) / statistics.median(tb), 3)
            return {"variant": variant, "state": "blocked", "reason": "transaction.fix_costs_throughput", "held": held, "basis": basis, "evidence": ev}
        return {"variant": variant, "state": "fixed", "reason": "verified", "held": held, "basis": basis, "evidence": ev}
    # a speed measure: beyond the spread and by at least min_gain
    better_higher = key == "throughput"
    if not b or not a:
        return {"variant": variant, "state": "not_judged", "reason": "sandbox_could_not_run", "held": held, "basis": basis, "evidence": ev}
    mb, ma = statistics.median(b), statistics.median(a)
    if key == "lock_hold_ms":
        # holding the lock longer costs only when another session waited for it; a fix measured slower is no win
        waits = values(before, "lock_wait_ms")
        ev["lock_wait_ms_before"] = round(statistics.median(waits), 3) if waits else None
        if not waits or max(waits) <= WAIT_FLOOR_MS:
            return {"variant": variant, "state": "nothing_to_gain", "reason": "transaction.not_reproduced", "held": held, "basis": basis, "evidence": ev}
        if tb and ta and max(ta) < min(tb) and statistics.median(ta) * gain_min < statistics.median(tb):
            ev["throughput_ratio"] = round(statistics.median(ta) / statistics.median(tb), 3)
            return {"variant": variant, "state": "blocked", "reason": "no_gain_measured", "held": held, "basis": basis, "evidence": ev}
    if better_higher:
        gained = min(a) > max(b) and ma >= mb * gain_min
    else:
        gained = max(a) < min(b) and ma * gain_min <= mb
    ev["ratio"] = round(ma / mb, 4) if mb else None
    if not gained:
        waits = values(before, "lock_wait_share")
        quiet = waits and max(waits) == 0
        return {"variant": variant, "state": "nothing_to_gain" if quiet else "blocked",
                "reason": "transaction.not_reproduced" if quiet else "no_gain_measured", "held": held, "basis": basis, "evidence": ev}
    if held is False:
        return {"variant": variant, "state": "blocked", "reason": "fix_results_differ", "held": held, "basis": basis, "evidence": ev}
    return {"variant": variant, "state": "fixed", "reason": "verified", "held": held, "basis": basis, "evidence": ev}


def proof_of(scn: Scenario, m: dict, verdict: dict, runtime: dict, inputs: dict | None = None) -> dict:
    v = verdict["variant"]
    rs = m["results"][v]
    same = k_sameness("same_final_state", verdict.get("held"), compared=len(rs), differed=0 if verdict.get("held") else
                      (len(rs) if verdict.get("held") is False else None), basis=(verdict.get("basis") or scn.compared)[:120])
    sched = {"sessions": scn.sessions, "think_ms": scn.think_ms, "on_error": scn.variants[v].on_error,
             "invariant": scn.invariant[:60], "statements": scn.statements, "runs": len(rs)}
    if scn.items:
        sched["operations"] = scn.items
    else:
        sched["operations"] = scn.sessions * scn.operations
    if scn.hot_rows:
        sched["hot_rows"] = scn.hot_rows
    if scn.batch:
        sched["batch"] = scn.batch
    if m.get("workers"):
        sched["workers"] = ", ".join(str(p["n"]) for p in m["workers"])
    return k_proof(source="sandbox", measures=build_measures(scn, m, v), same=same, runtime=runtime, schedule=sched,
                   inputs=inputs or {"family": "generated rows", "typical": scn.compared[:60], "observed": "not measured"})


def outcome_of(verdict: dict, kind: str = "transaction") -> dict:
    return k_outcome(kind, verdict["state"], verdict["reason"], source="sandbox", evidence=verdict.get("evidence") or {})


__all__ = ["measure", "judge", "proof_of", "outcome_of", "build_measures", "VERDICT"]
