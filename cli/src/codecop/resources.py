"""CPU, memory, time, spill and result size of a variant against its baseline, measured in the sandbox.

What transfers from a sandbox to production is a ratio on the same sandbox, not an absolute:
a laptop's milliseconds are not a cluster's. So each variant is run beside its baseline `resource_runs` times
(`[bench]`, default 5) after both were measured once, and every measure is a ratio of medians with the range of the
runs:

    ratio = median(variant) / median(baseline)      low = min(variant) / median(baseline)      high = max(variant) / median(baseline)

The runs are interleaved (B V B V ...) when the variant needs no setup, so drift on a shared machine hits both. A
variant with a setup (an index, a projection) can not run beside a baseline that must not see it: its runs are taken
while the setup is there and the baseline's right after it is undone (`interleaved: false`).

Per engine (verified on ClickHouse 24.8, 25.8, 26.6 and PostgreSQL 15, 16, 17; see each engine's `sample`):

    ClickHouse   CPU = UserTimeMicroseconds + SystemTimeMicroseconds of the run (getrusage); memory = the memory tracker's
                 peak (memory_usage); threads pinned with max_threads ([bench] resource_threads); spill = External*
    PostgreSQL   CPU = user + system from log_statement_stats (getrusage of the backend), the plain statement, repeated in
                 one session below resource_min_cpu_ms; memory = the plan's sort and hash memory (EXPLAIN, one figure,
                 `plan_nodes`, never called peak memory); spill = temp blocks written x block size
    SQLite       CPU work = VM steps (exact); memory = the library's high-water mark during the run

CPU or memory never make a win. They can take one away: a variant that reads less and uses more than a limit is a
trade-off (`judge`): above `memory_trade_off_ratio` and at least `memory_trade_off_min_bytes` more, or above
`cpu_trade_off_ratio` and at least `cpu_trade_off_min_ms` more. A limit inside the range of the runs is
`near_limit` (also a trade-off). CPU measured beside other containers (`noisy`) is never judged.
"""

from __future__ import annotations

import time

from .engines.base import median

DEFAULTS: dict = {
    "resources": True,                      # measure the resource profile of every measured variant
    "resource_runs": 5,                     # runs of each side, after the measurement both already had
    "resource_threads": 4,                  # ClickHouse: max_threads of every measured run (0: the server's default)
    "resource_min_cpu_ms": 5.0,             # PostgreSQL: a statement under this CPU is repeated in one session and divided
    "resource_max_repeats": 50,             # ... at most this many times
    "resource_budget_s": 120.0,             # the runs of one variant on one run kind take at most about this long (fewer runs, at least 3)
    "resource_max_statements": 500,         # a group's or a loop's side of more statements than this: its CPU runs are not taken
    "pg_work_mem": "",                      # PostgreSQL: work_mem of measured statements ('' = production's when pulled, else the server's)
    "pg_hash_mem_multiplier": 0.0,          # ... and hash_mem_multiplier (0 = production's when pulled, else the server's)
    "machine_factor_min_candidates": 3,     # close-graded candidates needed before CPU is graded against production
    "memory_trade_off_ratio": 2.0,          # a win whose variant holds more than this times the memory ...
    "memory_trade_off_min_bytes": 64_000_000,   # ... and at least this much more, is a trade-off
    "cpu_trade_off_ratio": 1.5,             # a win whose variant burns more than this times the CPU ...
    "cpu_trade_off_min_ms": 50.0,           # ... and at least this much more per run, is a trade-off
}
MEASURES = ("cpu", "memory", "time", "spill", "result")
STATES = ("within", "over", "near_limit", "not_judged")
NEIGHBOUR_TTL_S = 60.0


def settings_of(bench: dict | None) -> dict:
    """The resource settings of `[bench]` over the defaults. A value of the wrong type is ignored."""
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = (bench or {}).get(key)
        if value is None:
            continue
        if isinstance(default, bool):
            out[key] = bool(value)
        elif isinstance(default, (int, float)) and isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            out[key] = type(default)(value)
        elif isinstance(default, str) and isinstance(value, (str, int)):
            out[key] = str(value)
    return out


def configure(sb, cfg: dict, production_settings: dict | None = None) -> dict:
    """Give the sandbox the run settings the profile needs, and return what was set (recorded in bench.json `resources`).
    `production_settings`: PostgreSQL's pulled pg.check.settings ({work_mem_kb, hash_mem_multiplier}) when there are."""
    said: dict = {"runs": int(cfg["resource_runs"])}
    if hasattr(sb, "resource_threads"):
        sb.resource_threads = int(cfg["resource_threads"]) or None
        said["threads"] = sb.threads_for_run() if hasattr(sb, "threads_for_run") else sb.resource_threads
    if hasattr(sb, "resource_min_cpu_ms"):
        sb.resource_min_cpu_ms = float(cfg["resource_min_cpu_ms"])
        sb.resource_max_repeats = max(int(cfg["resource_max_repeats"]), 1)
    if hasattr(sb, "set_work_mem"):
        prod = production_settings or {}
        work_mem = cfg["pg_work_mem"] or (prod.get("work_mem_kb") and int(prod["work_mem_kb"])) or None
        multiplier = cfg["pg_hash_mem_multiplier"] or prod.get("hash_mem_multiplier") or None
        sb.set_work_mem(work_mem, multiplier)
        said["work_mem"] = getattr(sb, "work_mem", None) or "server default"
        said["work_mem_from"] = "[bench] pg_work_mem" if cfg["pg_work_mem"] else "production (pg.check.settings)" if work_mem else "server"
        if getattr(sb, "hash_mem_multiplier", None):
            said["hash_mem_multiplier"] = sb.hash_mem_multiplier
    return said


def noisy(sb) -> bool:
    """Whether other containers run beside the sandbox now (bench.memory.neighbours): CPU and time are then not the
    sandbox's own. Asked at most once a minute."""
    if not hasattr(sb, "neighbours") and not (getattr(sb, "runtime", None) and getattr(sb, "name", None)):
        return False            # in-process (SQLite): no container, nothing beside it to tell
    seen = getattr(sb, "_noisy_seen", None)
    if seen and time.monotonic() - seen[0] < NEIGHBOUR_TTL_S:
        return seen[1]
    try:
        if hasattr(sb, "neighbours"):
            value = bool((sb.neighbours() or {}).get("containers"))
        else:                   # a container sandbox without its own count: the other running containers, names not kept
            import subprocess
            names = subprocess.run([sb.runtime, "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=60).stdout.split()
            value = any(n != sb.name for n in names)
    except Exception:          # a runtime that can not list containers is no evidence either way
        value = False
    sb._noisy_seen = (time.monotonic(), value)
    return value


def runs_for(cfg: dict, base_ms: float, var_ms: float) -> int:
    """How many runs of each side fit the budget: resource_runs, fewer for slow statements, never under 3."""
    wanted = max(int(cfg["resource_runs"]), 1)
    per_pair = max(float(base_ms or 0) + float(var_ms or 0), 1.0)
    fit = int(float(cfg["resource_budget_s"]) * 1000 / per_pair)
    return max(min(wanted, fit), min(3, wanted))


def interleaved(sb, base_sql: str, var_sql: str, params: dict | None, n: int) -> tuple[list[dict], list[dict]]:
    got = sb.sample([pair for _ in range(n) for pair in ((base_sql, params), (var_sql, params))])
    return got[0::2], got[1::2]


def alone(sb, sql: str, params: dict | None, n: int) -> list[dict]:
    return sb.sample([(sql, params)] * n)


def many_vs_one(sb, before: list[tuple[str, dict | None]], after: list[tuple[str, dict | None]], base_m: dict, var_m: dict,
                cfg: dict | None = None) -> dict:
    """The resource profile of a group's members (or a loop's per-item statements) against the statement(s) that replace
    them: each run is every `before` statement then every `after` one, interleaved run by run, CPU and time summed per
    side; memory is the measurements' (the largest a side held). Judged like a candidate's (`judge`), never a win of its
    own. Not taken (`{measured: False, why}`) when the sandbox has no CPU sampling or a side has more statements than
    `resource_max_statements`."""
    cfg = cfg or getattr(sb, "resource_cfg", None) or {}
    if not cfg or not hasattr(sb, "sample"):
        return {"measured": False, "why": "no_cpu_sampling"}
    cap = int(cfg.get("resource_max_statements") or DEFAULTS["resource_max_statements"])
    if len(before) > cap or len(after) > cap:
        return {"measured": False, "why": "too_many_statements", "statements": max(len(before), len(after)), "resource_max_statements": cap}
    n = runs_for(cfg, float(base_m.get("duration_ms") or 0), float(var_m.get("duration_ms") or 0))
    got = sb.sample([s for _ in range(n) for s in list(before) + list(after)])
    if not got or not all(g for g in got):
        return {"measured": False, "why": "sampling_failed"}
    per = len(before) + len(after)

    def side(run: list[dict], kind: str) -> dict:
        return {"cpu_ms": round(sum(float(x.get("cpu_ms") or 0) for x in run), 3), "duration_ms": round(sum(float(x.get("duration_ms") or 0) for x in run), 3),
                "cpu_kind": kind}
    kind = "rusage" if getattr(sb, "engine", "") == "postgres" else ""
    base_runs = [side(got[i * per:i * per + len(before)], kind) for i in range(n)]
    var_runs = [side(got[i * per + len(before):(i + 1) * per], kind) for i in range(n)]
    res = profile(base_runs, var_runs, base_m, var_m, interleave=True, is_noisy=noisy(sb))
    res["judged"] = judge(res, cfg)
    res["statements"] = {"before": len(before), "after": len(after)}
    return res


def _measure_key(cpu_kind: str) -> str:
    return "vm_steps" if cpu_kind == "vm_steps" else "cpu_ms"


def pair(base_runs: list[dict], var_runs: list[dict], key: str, base_m: dict | None = None, var_m: dict | None = None,
         fallback: str = "") -> dict | None:
    """{ratio, low, high, runs, before, after} of one measure: medians of the runs (or the two measurements' `fallback`
    field when no run counts it: one figure each, `runs` 1). None when neither side counts it."""
    b = [float(r[key]) for r in base_runs if r.get(key) is not None]
    v = [float(r[key]) for r in var_runs if r.get(key) is not None]
    if not b or not v:
        if fallback and base_m and var_m and base_m.get(fallback) is not None and var_m.get(fallback) is not None:
            b, v = [float(base_m[fallback])], [float(var_m[fallback])]
        else:
            return None
    before, after = median(b), median(v)
    out = {"before": round(before, 3), "after": round(after, 3), "runs": min(len(b), len(v))}
    if before > 0:
        out.update(ratio=round(after / before, 4), low=round(min(v) / before, 4), high=round(max(v) / before, 4))
    else:
        out.update(ratio=None if after > 0 else 1.0, low=None if after > 0 else 1.0, high=None if after > 0 else 1.0)
    out["before_low"], out["before_high"] = round(min(b), 3), round(max(b), 3)
    return out


def profile(base_runs: list[dict], var_runs: list[dict], base_m: dict, var_m: dict, *, interleave: bool, is_noisy: bool) -> dict:
    """The resource profile of one variant on one run kind (typical or heavy)."""
    # PostgreSQL's measurement (EXPLAIN) counts no CPU; its resource runs do (log_statement_stats): CPU time then
    cpu_kind = var_m.get("cpu_kind") or base_m.get("cpu_kind") or ("rusage" if any(r.get("cpu_ms") is not None for r in base_runs) else "")
    out: dict = {"runs": min(len(base_runs), len(var_runs)), "interleaved": interleave, "noisy": is_noisy,
                 "cpu_kind": cpu_kind, "memory_kind": var_m.get("memory_kind") or base_m.get("memory_kind") or ""}
    for name, key, fallback in (("cpu", _measure_key(cpu_kind), ""), ("memory", "memory_bytes", "memory_bytes"),
                                ("time", "duration_ms", ""), ("spill", "spill_bytes", "spill_bytes"), ("result", "result_bytes", "result_bytes")):
        got = pair(base_runs, var_runs, key, base_m, var_m, fallback)
        if got is not None:
            out[name] = got
    if "spill" in out:
        out["spill"]["spills_before"] = out["spill"]["before"] > 0
        out["spill"]["spills_after"] = out["spill"]["after"] > 0
    threads = [r["threads"] for r in var_runs if r.get("threads")]
    if threads:
        out["threads"] = max(threads)
    return out


def _state(m: dict | None, limit: float, floor: float) -> str:
    """within | over | near_limit for one measure against (ratio limit, absolute floor of the increase)."""
    if not m or m.get("ratio") is None or m.get("low") is None:
        return "not_judged"
    before = float(m["before"])
    if m["low"] > limit and float(m["after"]) - before >= floor:
        return "over"
    if m["high"] > limit and m["high"] * before - before >= floor:
        return "near_limit"
    return "within"


def judge(res: dict, cfg: dict) -> dict:
    """Whether a variant's memory or CPU takes a read-side win away: per measure within | over | near_limit |
    not_judged, the worse of the typical and the heavy run, with the thresholds used."""
    out: dict = {}
    for name, limit, floor in (("memory", "memory_trade_off_ratio", "memory_trade_off_min_bytes"),
                               ("cpu", "cpu_trade_off_ratio", "cpu_trade_off_min_ms")):
        states = []
        for run in (res, res.get("heavy")):
            if not run:
                continue
            if name == "cpu" and (run.get("noisy") or run.get("cpu_kind") != "rusage"):
                states.append("not_judged")      # beside other containers, or VM steps: not a CPU time to judge
                continue
            states.append(_state(run.get(name), float(cfg[limit]), float(cfg[floor])))
        decided = [s for s in states if s != "not_judged"]
        out[name] = max(decided, key=("within", "near_limit", "over").index) if decided else "not_judged"
    out["thresholds"] = {k: cfg[k] for k in ("memory_trade_off_ratio", "memory_trade_off_min_bytes", "cpu_trade_off_ratio",
                                              "cpu_trade_off_min_ms")}
    return out


def fact(res: dict, cfg: dict) -> str:
    """A stated fact for a variant that read the same: it holds less memory or burns less CPU than the baseline by
    the trade-off ratio, over every run, and by at least the floor. `less_memory`, `less_cpu`, `less_memory_and_cpu` or ''.
    Never a win."""
    got = []
    for name, limit, floor in (("memory", "memory_trade_off_ratio", "memory_trade_off_min_bytes"),
                               ("cpu", "cpu_trade_off_ratio", "cpu_trade_off_min_ms")):
        m = res.get(name)
        if not m or m.get("high") is None or (name == "cpu" and (res.get("noisy") or res.get("cpu_kind") != "rusage")):
            continue
        if m["high"] * float(cfg[limit]) < 1.0 and float(m["before"]) - float(m["after"]) >= float(cfg[floor]):
            got.append(name)
    return "less_" + "_and_".join(got) if got else ""


def baseline_fields(runs: list[dict], cpu_kind: str) -> dict:
    """The baseline measurement's resource fields from every run it had beside its variants (pooled)."""
    runs = [r for r in runs if r]
    if not runs:
        return {}
    out: dict = {}
    for key in ("cpu_ms", "cpu_user_ms", "cpu_system_ms", "io_wait_ms"):
        value = median([r.get(key) for r in runs])
        if value is not None:
            out[key] = round(value, 3)
    out["runs_detail"] = {k: [r.get(k) for r in runs] for k in ("cpu_ms", "memory_bytes", "duration_ms")}
    cpu_kind = cpu_kind or ("rusage" if "cpu_ms" in out else "")
    if cpu_kind:
        out["cpu_kind"] = cpu_kind
    return out


# ---- what findings.json and an upload carry ----------------------------------------------------------------------
CPU_KINDS = ("rusage", "vm_steps")
MEMORY_KINDS = ("tracker", "plan_nodes", "highwater")
FACTS = ("less_memory", "less_cpu", "less_memory_and_cpu")
PAIR_KEYS = ("ratio", "low", "high", "runs", "before", "after", "before_low", "before_high")


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def for_upload(res: dict | None) -> dict | None:
    """A variant's resource profile as findings.json and an upload carry it: numbers and fixed words, rebuilt field by
    field (an error text from the sandbox, or anything else under these keys, is not passed through)."""
    if not isinstance(res, dict) or res.get("error"):
        return {"measured": False} if isinstance(res, dict) else None
    if res.get("skipped"):
        # the variant read no less than its baseline: its CPU and memory runs could change no verdict (bench.py)
        return {"measured": False, "skipped": "reads_no_less" if res.get("skipped") == "reads_no_less" else "other"}

    def one(run: dict) -> dict:
        out: dict = {"runs": _num(run.get("runs")), "interleaved": bool(run.get("interleaved")), "noisy": bool(run.get("noisy")),
                     "cpu_kind": run.get("cpu_kind") if run.get("cpu_kind") in CPU_KINDS else "",
                     "memory_kind": run.get("memory_kind") if run.get("memory_kind") in MEMORY_KINDS else ""}
        for name in MEASURES:
            m = run.get(name)
            if isinstance(m, dict):
                out[name] = {k: _num(m.get(k)) for k in PAIR_KEYS if k in m}
                if name == "spill":
                    out[name].update({k: bool(m.get(k)) for k in ("spills_before", "spills_after") if k in m})
        if _num(run.get("threads")) is not None:
            out["threads"] = run["threads"]
        return out

    out = {"measured": True, **one(res)}
    if isinstance(res.get("heavy"), dict):
        out["heavy"] = one(res["heavy"])
    judged = res.get("judged")
    if isinstance(judged, dict):
        out["judged"] = {k: judged[k] for k in ("memory", "cpu") if judged.get(k) in STATES}
        if isinstance(judged.get("thresholds"), dict):
            out["judged"]["thresholds"] = {k: _num(v) for k, v in judged["thresholds"].items() if k in DEFAULTS}
    if res.get("fact") in FACTS:
        out["fact"] = res["fact"]
    return out


def cost_of(res: dict) -> dict:
    """`variants[].resource_cost` {within, near_limit, reason, memory, cpu}: whether the variant's memory and CPU stay
    within the trade-off limits; `reason` is the outcome code a read-side win would get from them (blockers.py), '' when
    within. `within` is null when neither measure could be judged."""
    j = res.get("judged") or {}
    states = [j.get(k) for k in ("memory", "cpu") if j.get(k) in STATES and j.get(k) != "not_judged"]
    reason = "fix_costs_memory" if j.get("memory") == "over" else "fix_costs_cpu" if j.get("cpu") == "over" \
        else "resource_cost_near_limit" if "near_limit" in states else ""
    return {"within": (not reason) if states else None, "near_limit": "near_limit" in states, "reason": reason,
            "memory": j.get("memory") or "not_judged", "cpu": j.get("cpu") or "not_judged",
            **({"thresholds": j["thresholds"]} if j.get("thresholds") else {})}
