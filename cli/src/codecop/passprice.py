"""What a hunt pass costs (the database hunt, the general hunt, the checklist pass), priced from what finished passes cost.

A pass reads files until its tool calls run out, so its cost follows the size of what it will read: its reading plan
(huntplan: the files that serve every entry point once) plus about `pass_base_files` more (the schema, routes, shared
modules), and at most about `pass_max_files` within its tool calls; a pull request's pass reads its scope's code files.
The price of one pass is that size times a rate per file, taken from, in order:
1. this repository's finished passes of the step (ledger calls that recorded their size): the rate, and half again;
2. this machine's finished passes of any repository (STORE, one row per pass: step, cost, size; written when a pass
   finishes, kept to the last `pass_store_rows`): their median and 90th percentile, once there are `pass_min_rows`;
3. the shipped prior (SEED: the median and 90th percentile of finished whole-repository passes).
Both ends are at least min_call_usd (a pass priced under one call's floor would be planned and then never start). The
plan keeps the middle of the range, so a pass that costs what most passes cost fits what was kept; one that costs more
takes it from what is not kept. This is an estimate for the plan only: a pass's call keeps its own cap ([hunt]
budget_usd, general_budget_usd, checklist_budget_usd) and the run's holds keep the budget a hard limit.
The store holds no names, paths or code: a step, a cost and a file count. CODECOP_PASS_COSTS names another file, or
`off` for none.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

STEPS = ("hunt", "hunt_general", "hunt_checklist")
# (median, 90th percentile) dollars per file of size, from finished whole-repository passes (2026-12-04..07: 29 database
# hunts, 16 general hunts, 2 checklist passes; size = base 12 + plan files, at most 36). The old prior priced every pass
# at 1.85 (0.7-3.0) while these passes cost 0.24-2.4.
SEED = {"hunt": (0.029, 0.052), "hunt_general": (0.044, 0.056), "hunt_checklist": (0.041, 0.056)}
# a pull request's passes read only its places (huntscope), far less per file of size: 9 finished pull-request scans
# (2026-12-06..07, size = code places + 2) cost 0.05-0.52 a pass. Their rows are kept apart (scope "pr")
SEED_PR = {"hunt": (0.019, 0.03), "hunt_general": (0.025, 0.035), "hunt_checklist": (0.025, 0.035)}
ENV = "CODECOP_PASS_COSTS"


def store_path() -> Path | None:
    raw = os.environ.get(ENV, "").strip()
    if raw.lower() in ("off", "none", "0"):
        return None
    if raw:
        return Path(raw)
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "codecop" / "pass_costs.json"


def _rows() -> list[dict]:
    p = store_path()
    try:
        doc = json.loads(p.read_text()) if p is not None and p.exists() else {}
    except (OSError, ValueError):
        return []
    return [r for r in (doc.get("passes") or []) if isinstance(r, dict)] if isinstance(doc, dict) else []


def scope_of(out_dir: Path | None) -> str:
    """"pr" for a pull request's scan (its passes read only the change's places), else "repo"."""
    from . import huntscope
    return "pr" if out_dir is not None and huntscope.load(Path(out_dir)) is not None else "repo"


def record(step: str, cost: float, size: float, keep: int = 60, scope: str = "repo") -> None:
    """One finished pass into the store (the last `keep` of each step and scope stay). Never fails a scan."""
    p = store_path()
    if p is None or step not in STEPS or size <= 0 or cost <= 0:
        return
    try:
        rows = _rows() + [{"step": step, "cost_usd": round(float(cost), 4), "size": round(float(size), 2), "scope": scope,
                           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}]
        same = lambda r: r.get("step") == step and r.get("scope", "repo") == scope     # noqa: E731
        rows = [r for r in rows if not same(r)] + [r for r in rows if same(r)][-max(int(keep), 1):]
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"schema_version": 1, "passes": rows}, indent=0))
        os.replace(tmp, p)
    except OSError:
        pass


_SIZES: dict[tuple, float] = {}
_WATCH = ("inventory.json", "hunt_scope.json", "hunt.json", "hunt_general.json", "hunt_checklist.json", "area_scope.json")


def size(out_dir: Path | None, settings: dict, step: str = "hunt") -> float:
    """Files one pass is expected to read: a pull request's code places, else base + the reading plan's files, at most
    pass_max_files. Only the database hunt's continuation (a top-up, once a database hunt of this commit is stored) counts
    just the plan files no pass opened: the general and checklist passes skip what the passes before them opened but read
    as deep (the shipped rates were measured against the whole plan). No inventory: the most (an unknown repository is
    priced as a large one). Kept while the files it reads do not change."""
    base, most = float(settings.get("pass_base_files") or 0), float(settings.get("pass_max_files") or 1)
    if out_dir is None:
        return most
    stamp = []
    for name in _WATCH:
        try:
            stamp.append((Path(out_dir) / name).stat().st_mtime_ns)
        except OSError:
            stamp.append(0)
    key = (str(Path(out_dir).resolve()), step == "hunt", base, most, *stamp)
    if key not in _SIZES:
        _SIZES[key] = _size(Path(out_dir), base, most, step == "hunt")
    return _SIZES[key]


def _size(out_dir: Path, base: float, most: float, continued: bool) -> float:
    from . import huntplan, huntscope
    scope = huntscope.load(Path(out_dir))
    if scope is not None:
        return max(min(float(scope.get("code_places") or scope.get("files") or 0) + 2, most), 1.0)
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        return most
    try:
        files = len(huntplan.plan(inv, huntplan._area_keys(out_dir)))
        if continued and "hunt" in huntplan.pass_reads(Path(out_dir), _commit(out_dir)):
            files = len(huntplan.unread(Path(out_dir))["rows"])
    except Exception:       # noqa: BLE001 -- an inventory the plan cannot read: priced as a large repository
        return most
    return max(min(base + files, most), 1.0)


def _commit(out_dir: Path) -> str | None:
    from . import hunt
    try:
        return hunt.commit_of(out_dir)
    except Exception:       # noqa: BLE001
        return None


def _quantile(v: list[float], q: float) -> float:
    v = sorted(v)
    return v[min(int(len(v) * q), len(v) - 1)]


def rates(step: str, ledger: dict | None, settings: dict, scope: str = "repo") -> tuple[float, float, str]:
    """(low, high) dollars per file of size for `step` in `scope` (repo or pr), and where they come from: learned (this
    repository), measured (this machine's finished passes) or prior (SEED, SEED_PR)."""
    own_cost = own_size = 0.0
    for r in (ledger or {}).get("runs") or []:
        for c in r.get("calls") or []:
            if c.get("step") == step and c.get("status") == "done" and float(c.get("size") or 0) > 0 \
                    and c.get("scope", "repo") == scope and float(c.get("cost_usd") or 0) > 0:
                own_cost += float(c["cost_usd"])
                own_size += float(c["size"])
    if own_size:
        rate = own_cost / own_size
        return rate, rate * 1.5, "learned"
    got = [float(r["cost_usd"]) / float(r["size"]) for r in _rows()
           if r.get("step") == step and r.get("scope", "repo") == scope and float(r.get("size") or 0) > 0
           and float(r.get("cost_usd") or 0) > 0]
    if len(got) >= int(settings.get("pass_min_rows") or 1):
        return _quantile(got, 0.5), _quantile(got, 0.9), "measured"
    seed = SEED_PR if scope == "pr" else SEED
    lo, hi = seed.get(step, seed["hunt"])
    return lo, hi, "prior"


def price(step: str, out_dir: Path | None, ledger: dict | None, settings: dict) -> tuple[float, float, str, float]:
    """(low, high, basis, size) of one pass of `step`; both ends at least min_call_usd."""
    n = size(out_dir, settings, step)
    lo_rate, hi_rate, basis = rates(step, ledger, settings, scope_of(out_dir))
    floor = float(settings.get("min_call_usd") or 0.0)
    lo = round(max(lo_rate * n, floor), 2)
    return lo, round(max(hi_rate * n, lo), 2), basis, n
