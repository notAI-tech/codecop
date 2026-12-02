"""The engines of a multi-engine scan measuring at the same time, each sandbox on its own CPUs and memory.

By default the engines of a multi-engine scan run side by side but take one turn on the sandbox (cli._measuring with the
pool's lock): one engine's bench at a time, so one engine's load never shows in the other's timings. When the sandbox CPU
budget gives every engine at least `[scan] min_cpus_per_engine` cores, the turn is per engine instead: every engine's
sandbox gets its share of the budget (CPU quota and, when there is a budget, memory) pinned to CPUs of its own, and the
engines measure at the same time. A kind's own sandbox (transaction, dbconn) is started by an engine's process and gets
that engine's share; it takes that engine's turn, so it runs beside the other engines' benches, not beside its own.

The budget: CODECOP_SANDBOX_CPUS (a hosted job's sandbox share), else `[bench] sandbox_cpus`, else what one sandbox gets
by default (engines/base: half the cores), never more than the container runtime's CPUs. The CPUs to pin to:
CODECOP_SANDBOX_CPUSET (a hosted job's CPUs, given by the runner), else on this machine the runtime's CPUs 0..n-1; a
hosted job without a CPU set splits the quota only. Memory: CODECOP_SANDBOX_MEMORY, else `[bench] sandbox_memory`,
split; neither set: no memory cap, as before.
"""

from __future__ import annotations

import os
import re
import subprocess

PLAN: dict = {}         # {"together": bool, "why": str, "per_engine": {engine: {"cpus", "cpuset", "memory"}}} (set before fork)
MINE: dict = {}         # this engine process's share, when together

_UNITS = {"": 1, "b": 1, "k": 2**10, "m": 2**20, "g": 2**30, "t": 2**40}


def _bytes(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)b?\s*", str(text or "").lower())
    return int(float(m.group(1)) * _UNITS[m.group(2)]) if m else 0


def runtime_cpus(runtime: str | None) -> int:
    """The CPUs the container runtime's host (or VM) has; 0 when it does not say."""
    if not runtime:
        return 0
    fmt = "{{.Host.CPUs}}" if os.path.basename(runtime).startswith("podman") else "{{.NCPU}}"
    try:
        out = subprocess.run([runtime, "info", "--format", fmt], capture_output=True, text=True, timeout=30)
        return int(out.stdout.strip()) if out.returncode == 0 else 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def cpu_list(spec: str) -> list[int]:
    """"0-3,6" -> [0, 1, 2, 3, 6]; anything malformed -> []."""
    out: list[int] = []
    for part in str(spec or "").replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            return []
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if b < a:
            return []
        out += list(range(a, b + 1))
    return sorted(set(out))


def cpu_spec(cpus: list[int]) -> str:
    """[0, 1, 2, 5] -> "0-2,5"."""
    out, run = [], []
    for c in sorted(cpus):
        if run and c == run[-1] + 1:
            run.append(c)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [c]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out)


def plan(names: list[str], scan_cfg: dict, bench_cfg: dict | None, runtime: str | None, env=None) -> dict:
    """Whether the engines measure at the same time, and each one's share. Decided once, before the engines start."""
    env = os.environ if env is None else env
    bench_cfg = bench_cfg or {}
    n = len(names)
    out = {"together": False, "why": "", "per_engine": {}}
    if n < 2:
        out["why"] = "one engine"
        return out
    if not scan_cfg.get("engines_measure_together", True):
        out["why"] = "[scan] engines_measure_together = false: one engine's sandbox work at a time"
        return out
    from .engines import base
    host = runtime_cpus(runtime)
    asked = str(env.get("CODECOP_SANDBOX_CPUS") or bench_cfg.get("sandbox_cpus") or "").strip()
    try:
        budget = float(asked) if asked and asked not in ("0", "none") else float(base._default_cpus() or host or 0)
    except ValueError:
        budget = float(host or 0)
    if host:
        budget = min(budget, float(host)) if budget else float(host)
    least = float(scan_cfg.get("min_cpus_per_engine") or 0)
    each = budget / n if budget else 0.0
    if each < least:
        out["why"] = (f"the sandbox CPU budget ({budget:g} cores) gives each of {n} engines {each:.2g} cores, under "
                      f"[scan] min_cpus_per_engine ({least:g}): one engine's sandbox work at a time")
        return out
    given = env.get("CODECOP_SANDBOX_CPUSET", "")
    ids = cpu_list(given) if given else ([] if env.get("CODECOP_SANDBOX_NETWORK") else list(range(host)))
    memory = _bytes(env.get("CODECOP_SANDBOX_MEMORY") or bench_cfg.get("sandbox_memory") or "")
    per = max(len(ids) // n, 0)
    for i, name in enumerate(names):
        share = {"cpus": f"{each:.2f}".rstrip("0").rstrip("."), "cpuset": "", "memory": ""}
        if per >= 1:
            mine = ids[i * per:(i + 1) * per]
            share["cpuset"] = cpu_spec(mine)
            share["cpus"] = f"{min(each, float(len(mine))):.2f}".rstrip("0").rstrip(".")
        if memory:
            share["memory"] = f"{memory // n // 2**20}m"
        out["per_engine"][name] = share
    out.update(together=True, why=f"{budget:g} sandbox cores: {each:.2g} per engine (at least [scan] min_cpus_per_engine "
                                  f"{least:g}), each engine's sandbox on CPUs of its own")
    return out


def begin(p: dict) -> None:
    PLAN.clear()
    PLAN.update(p or {})
    MINE.clear()


def enter(engine: str) -> None:
    """In an engine's process (after the fork): its sandboxes take its share from now on."""
    MINE.clear()
    if not PLAN.get("together"):
        return
    share = (PLAN.get("per_engine") or {}).get(engine)
    if not share:
        return
    MINE.update(share, engine=engine)
    from .engines import base
    base.set_share(share.get("cpus") or "", share.get("memory") or "", share.get("cpuset") or "")


def together() -> bool:
    """This engine process measures without waiting for the other engines (its own turn only)."""
    return bool(MINE)


def end() -> None:
    PLAN.clear()
    MINE.clear()
    from .engines import base
    base.set_share()


def record() -> dict:
    """What timings.json says about it."""
    return {"together": bool(PLAN.get("together")), "why": PLAN.get("why", ""), "per_engine": PLAN.get("per_engine") or {}}
