"""The order bench work runs in, and the scan's time budget.

Order: hottest first. A statement's heat is how often its code path runs: executions a day measured in production when
a workload was pulled, else what the code says (an entry point that serves requests before a job, a job before a script;
inside a loop; how many call sites send it). Load groups are measured hottest group first, and in a group the hottest
statement first, so a run stopped or reported early has measured what matters most.

Time budget (`[scan] time_budget_min`): when it is reached the scan writes its report with everything measured so far
(the rest says "not measured yet: time budget") and, by default, goes on measuring the rest and writes the report again
at the end (`[scan] after_time_budget = "continue"`); with "stop" it ends there and `codecop scan --continue` measures
the rest later, from the bench checkpoint, without paying the agent again.
"""

from __future__ import annotations

import math
import time

REQUEST_KINDS = ("http", "route", "handler", "api", "rpc", "graphql", "grpc", "websocket", "ws", "server", "endpoint")
JOB_KINDS = ("job", "cron", "worker", "queue", "task", "consumer", "schedule", "scheduler", "celery", "event")
TIME_BUDGET = "time_budget"         # the outcome code of a statement the time budget left for later (blockers.py)
TIME_BUDGET_TEXT = "not measured yet: time budget"
TIME_BUDGET_NEXT = "continue: codecop scan --continue"


def site_scores(inventory: dict | None, measured_per_day: dict[str, float] | None = None) -> dict[str, float]:
    """call-site id -> heat score (higher is hotter)."""
    out: dict[str, float] = {}
    measured_per_day = measured_per_day or {}
    for s in (inventory or {}).get("call_sites") or []:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        out[str(s["id"])] = site_score(s, measured_per_day.get(str(s["id"])))
    return out


def site_score(site: dict, per_day: float | None = None) -> float:
    if per_day:
        return 100.0 + math.log10(1.0 + float(per_day))     # measured beats any reading of the code
    if site.get("is_test") or site.get("role") in ("test", "migration", "seed"):
        return -1.0
    kinds = {str(o.get("kind") or "").lower() for o in site.get("origins") or [] if isinstance(o, dict)}
    score = 0.0
    if kinds & set(REQUEST_KINDS):
        score += 3.0
    elif kinds & set(JOB_KINDS):
        score += 2.0
    elif kinds - {"test", "cli", "main"}:
        score += 1.0
    if site.get("loop_count") or site.get("in_loop"):
        score += 1.0
    score += 0.25 * math.log2(1.0 + float(site.get("origin_count") or 0))
    return score


def candidate_score(c: dict, sites: dict[str, float], production: dict | None = None) -> float:
    """A candidate's heat: its call site's (or its origin's when the site is not in the inventory), production first."""
    if production and c.get("finding") in production:
        p = production[c["finding"]] or {}
        return 200.0 + math.log10(1.0 + float(p.get("executions") or p.get("calls") or 1))
    s = sites.get(str(c.get("id") or c.get("site_id") or ""))
    if s is None:
        o = c.get("origin") or {}
        s = site_score({"origins": o.get("entry_points") or [], "role": o.get("role")}) if o else 0.0
    if not c.get("baseline_pass") and not isinstance(c.get("write"), dict):
        s += 2.0        # a statement the agent was asked about (and paid for)
    return s + 0.25 * math.log2(1.0 + float(c.get("same_sql_sites") or 1))


def order_candidates(candidates: list[dict], scores: dict[str, float]) -> list[dict]:
    """Hottest first; a stable sort, so equal ones keep their order."""
    return sorted(candidates, key=lambda c: -float(scores.get(c["finding"], 0.0)))


def order_groups(groups: list[dict], scores: dict[str, float]) -> list[dict]:
    """Load groups hottest first (their hottest statement); a group with no statement keeps its place at the end."""
    return sorted(groups, key=lambda g: -max((float(scores.get(f, 0.0)) for f in g.get("findings") or ()), default=-1e9))


class Deadline:
    """The scan's time budget: `at` (time.monotonic) or None for none. `fired` once its report so far was written."""

    def __init__(self, at: float | None, mode: str = "continue", minutes: float | None = None):
        self.at, self.mode, self.fired = at, (mode if mode in ("continue", "stop") else "continue"), False
        self.minutes = minutes

    @classmethod
    def after(cls, minutes: float | None, mode: str = "continue", start: float | None = None) -> "Deadline":
        if not minutes or float(minutes) <= 0:
            return cls(None, mode)
        return cls((start if start is not None else time.monotonic()) + float(minutes) * 60.0, mode, float(minutes))

    def said(self, started: float) -> str:
        """What stopped the measuring, for the log: the scan's time budget, reached before or during this step."""
        of = f"the scan's time budget ({self.minutes:g} min)" if self.minutes else "the scan's time budget"
        if self.at is not None and self.at <= started:
            return f"{of} had passed before this measuring started (the steps before it took the time)"
        return f"{of} was reached {(time.monotonic() - started) / 60:.1f} min into this measuring"

    def due(self) -> bool:
        return self.at is not None and time.monotonic() >= self.at

    def left_s(self) -> float | None:
        return None if self.at is None else max(self.at - time.monotonic(), 0.0)


# The running bench's heat (finding -> score) and its time-budget check, for the work bench.run hands to its hooks
# (groups, loops, yes/no reads, shapes, the advisor): they take their items hottest first and call checkpoint() between
# items, so the report so far is written on time even inside a long hook. Set by bench.run, None/empty outside it.
HEAT: dict[str, float] = {}
CHECK = None


def checkpoint() -> bool:
    """The time budget's check between two items of a hook: writes the report so far when it is due; True when the run
    stops there (mode "stop"), so the hook leaves its remaining items unmeasured."""
    try:
        return bool(CHECK()) if CHECK is not None else False
    except Exception:       # noqa: BLE001 -- the report so far is a convenience: the hook goes on
        return False


def hottest(items: list, finding_of) -> list:
    """`items` hottest first by the heat of their finding (stable: equal ones keep their order)."""
    if not HEAT:
        return list(items)
    return sorted(items, key=lambda x: -float(HEAT.get(finding_of(x) or "", 0.0)))


def not_measured(finding: str) -> dict:
    """The bench record of a candidate the time budget left for later."""
    return {"finding": finding, "not_benchmarked": {"reason": TIME_BUDGET, "detail": f"{TIME_BUDGET_TEXT}; {TIME_BUDGET_NEXT}"},
            "baseline": {"ok": False, "error": TIME_BUDGET_TEXT}, "variants": []}
