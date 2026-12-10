"""A pull request's budget scales with its change, up to a cap.

A `--changed-since` scan with no `--budget` gets what its own plan says reading the whole change once and one proof after
it need (the figure budget.plan_lines prints: "Reading the change comes first (about $X); one proof after it needs about
$Y in all"), at least `[agent] pr_budget_usd` (a small change keeps it) and at most `[agent] pr_budget_cap_usd`.
`pr_budget_scale = false` keeps pr_budget_usd whatever the change. An explicit `--budget` always wins. A hosted job sends
the console's figures in the environment (ENV_*), never the repository's own codecop.toml.

The engine that reads the change (the hunts' owner) decides once, at its plan, from a plan made at the floor. The other
engines of the scan share the raised total: side by side through the pool's shared budget (budget.Pool), one after the
other through `take_raised()` (multi.py adds it to what is left). The plan, the scan's first lines, findings.json
`agent_budget.pr_budget` and the pull-request comment say which budget was chosen and why, and, when the cap cuts it, how
much of the change's reading fits.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

ENV_FLOOR, ENV_CAP, ENV_SCALE = "CODECOP_PR_BUDGET_USD", "CODECOP_PR_BUDGET_CAP_USD", "CODECOP_PR_BUDGET_SCALE"
RULE: dict | None = None        # a multi-engine scan's rule, set before its engines start (inherited by forked engines)
_RAISED = [0.0]                 # what the owner engine added to the scan's budget, for the engines after it (one process)


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    try:
        return max(float(raw), 0.0) if raw else None
    except ValueError:
        return None


def floor_of(agent_cfg: dict) -> float:
    """The pull-request budget: a hosted job's (ENV_FLOOR), else `[agent] pr_budget_usd`."""
    got = _env_float(ENV_FLOOR)
    return got if got is not None else float(agent_cfg.get("pr_budget_usd") or 0.0)


def rule(agent_cfg: dict, *, typed: bool, changed: bool) -> dict | None:
    """{floor, cap} when a `--changed-since` scan's budget scales with its change; None when it does not (a typed
    `--budget`, not a pull request, or the switch off)."""
    if not changed or typed:
        return None
    raw = os.environ.get(ENV_SCALE, "").strip().lower()
    scale = (raw not in ("0", "false", "off", "no")) if raw else bool(agent_cfg.get("pr_budget_scale", True))
    if not scale:
        return None
    floor = floor_of(agent_cfg)
    cap = _env_float(ENV_CAP)
    cap = float(agent_cfg.get("pr_budget_cap_usd") or 0.0) if cap is None else cap
    return {"floor_usd": round(floor, 2), "cap_usd": round(max(cap, floor), 2)}


def choose(need: float | None, floor: float, cap: float, scale: bool = True) -> dict:
    """The budget for a change whose reading once plus one proof needs `need` (None: nothing to read), clamped to
    [floor, cap]. Pure."""
    cap = max(float(cap), float(floor))
    if not scale or need is None:
        budget = float(floor)
    else:
        budget = min(max(round(float(need), 2), float(floor)), cap)
    return {"budget_usd": round(budget, 2), "need_usd": None if need is None else round(float(need), 2),
            "floor_usd": round(float(floor), 2), "cap_usd": round(cap, 2),
            "capped": bool(scale and need is not None and need > cap + 1e-9), "raised": budget > float(floor) + 1e-9}


def need_of(plan: dict) -> float | None:
    """From a plan made at the floor: what reading the whole change once and one proof after it need, with the review's
    reserve (the figure plan_lines prints). None when the plan reads nothing of the change."""
    from .budget import READING
    first = plan.get("kept_first") or {}
    reading = sum(float((first.get(k) or {}).get("all_usd") or 0.0) for k in READING)
    if not reading:
        return None
    proof = float((first.get("proofs") or {}).get("per_item_usd") or 0.0)
    return round(reading + proof + float(plan.get("reserve_low_usd") or 0.0), 2)


def reading_fit(plan: dict) -> tuple[float, float, int, int]:
    """(usd of the change's reading the plan fits, usd of all of it, reading items fit, reading items)."""
    from .budget import READING
    first = plan.get("kept_first") or {}
    got = [first[k] for k in READING if isinstance(first.get(k), dict)]
    return (round(sum(float(v.get("usd") or 0.0) for v in got), 2), round(sum(float(v.get("all_usd") or 0.0) for v in got), 2),
            sum(int(v.get("fit_items") or 0) for v in got), sum(int(v.get("items") or 0) for v in got))


def change_size(out_dir: Path) -> dict:
    """{places, files} of the change's reading (hunt_scope.json): the places a pass reads and the code files holding them."""
    try:
        scope = json.loads((Path(out_dir) / "hunt_scope.json").read_text())
    except (OSError, ValueError):
        return {}
    places = scope.get("places") or {}
    changed = sum(1 for v in places.values() if any(p[2] in ("changed", "changed file") for p in v if len(p) > 2))
    return {"places": sum(len(v) for v in places.values()), "files": int(scope.get("code_places") or 0), "changed": changed}


def why(choice: dict, size: dict) -> str:
    """Why this budget, after its figure: "this change has 669 places to read in 218 files (62 changed); ...; cap $15"."""
    what = (f"this change has {size['places']:,} places to read in {size['files']:,} files ({size.get('changed', 0):,} changed)"
            if size.get("files") else "this change")
    if choice.get("need_usd") is None:
        return f"{what}, nothing of it to read: the pull-request budget"
    head = f"{what}; reading it once and one proof need about ${choice['need_usd']:,.2f}"
    if choice.get("capped"):
        return f"{head}; cut to the cap ${choice['cap_usd']:g}"
    if not choice.get("raised"):
        return f"{head}; the pull-request budget ${choice['floor_usd']:g} covers it"
    return f"{head}; cap ${choice['cap_usd']:g}"


def reads_text(plan: dict) -> str:
    """How much of the change's reading the plan fits: '' when it reads nothing of a change."""
    fit, total, n_fit, n = reading_fit(plan)
    if not total:
        return ""
    if fit + 1e-9 >= total:
        return f"the plan reads the whole change ({n_fit} of {n} reading passes)"
    return f"the plan reads about {fit / total:.0%} of the change ({n_fit} of {n} reading passes)"


def plan_line(choice: dict | None, plan: dict) -> str:
    """After the plan: which budget a pull request got and why (None: a typed --budget or the switch off), and how much
    of the change's reading it fits."""
    reads = reads_text(plan)
    if choice is None:
        return f"  pull-request budget ${plan['budget_usd']:,.2f}: {reads}" if reads and plan.get("budget_usd") is not None else ""
    words = f"  pull-request budget ${choice['budget_usd']:,.2f}: {choice.get('why') or ''} (pr_budget_scale; --budget wins)"
    return words + (f"; {reads}" if reads else "")


def raise_by(amount: float) -> None:
    _RAISED[0] += max(float(amount or 0.0), 0.0)


def take_raised() -> float:
    """What the owner engine added to the scan's budget since the last call (once)."""
    got, _RAISED[0] = _RAISED[0], 0.0
    return got
