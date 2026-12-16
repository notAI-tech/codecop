"""What a paid map run would ask, per step, before anything is paid: calls and a cost range at API rates (estimates).

`codecop arch build --estimate` writes it beside the map as estimate.json (a free build only: nothing is asked). Stored
answers (agent_verdicts.json) are taken into account, so a refresh of a map whose answers were kept estimates little.

Steps (`arch build --agent --steps`):
  areas    the entry points grouped by purpose, one call per repository              (areas.py)
  lines    one line per entry point that does work, in batches per area             (entrylines.py)
  values   the values worked out in code: steps read, claims re-read, then in words (reduce.py, summarize.py)
  pages    what is on each page, in words, each line checked                         (summarize.py blocks; not estimated)
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from .model import Map

STEPS = ("areas", "lines", "values", "pages")
ESTIMATED = ("areas", "lines", "values")
LABEL = {"areas": "Purpose areas", "lines": "Entry lines", "values": "Values worked out in code", "pages": "Pages in words"}
# the ledger's step names (budget.register_queue_kind) that belong to each map step: spend per step is read from the ledger
LEDGER_STEPS = {"areas": ("arch_areas",), "lines": ("arch_entry_line",),
                "values": ("arch_reduce", "arch_read", "arch_summary"),
                "pages": ("arch_page_line", "arch_block_trace", "arch_line_check")}
FILE = "estimate.json"


def _agent_error():
    from ..agent import AgentError
    return AgentError


class NotAsked(Exception):
    """A paid step's question with no stored answer, in a build that asks nothing (`--stored-only`)."""


class StoredOnly:
    """A runner that asks nothing: the paid steps use the answers stored for unchanged code and leave the rest unanswered,
    as a budget would. A refresh of a map after a paid build keeps what was paid for at no cost."""
    name = "stored"

    def tell(self, *args, **kwargs) -> None:
        return None

    def run(self, *args, **kwargs):
        raise _not_asked()("not asked: stored answers only")

    def billing_note(self) -> str:
        return "Stored answers only: nothing is asked, nothing is paid."


def _not_asked():
    """NotAsked as an AgentError, so the steps that stop on a failed call (areas, lines, values in words) treat it as one."""
    global _NA
    if _NA is None:
        _NA = type("NotAsked", (NotAsked, _agent_error()), {})
    return _NA


_NA = None


def parse_steps(text: str | None) -> list[str]:
    """`areas,lines,values` -> the steps in order; empty or None: every step. ValueError names an unknown one."""
    if not text:
        return list(STEPS)
    names = [s.strip().lower() for s in text.split(",") if s.strip()]
    bad = [s for s in names if s not in STEPS]
    if bad:
        raise ValueError(f"unknown step {bad[0]!r}: one of {', '.join(STEPS)}")
    return [s for s in STEPS if s in names]


def _cost(step: str, items: int) -> tuple[float, float]:
    from .. import budget
    lo, hi = budget.STEP_COST.get(step, (0.0, 0.0))
    return round(lo * items, 4), round(hi * items, 4)


def values_run(m: Map, inv: dict, src, settings: dict, runner=None, answers=None, log=print, select=None) -> dict:
    """In place of reduce.run in build_map (ladder["run"]): the functions and steps whose answer is not stored, nothing
    asked and nothing written to the map. Returned as m.product["ladder"]; build_cmd moves it to the estimate."""
    from . import reduce
    lad = reduce.Ladder(m, inv, src, settings, None, answers, lambda *_: None, select=list(select or []))
    lad.index()
    lad.collect()
    funcs = steps = reused = values = 0
    for k, (f, todo, names) in lad._todo_by_func().items():
        text = lad._numbered(f) + "\n" + json.dumps(sorted(todo), ensure_ascii=False) + json.dumps({}, sort_keys=True)
        ck = answers.key(reduce.STEP_REDUCE, text, [], reduce.PROMPT_VERSION, "sonnet") if answers is not None else ""
        if answers is not None and answers.get(ck) is not None:
            reused += 1
            continue
        funcs += 1
        steps += len(todo)
        values += len(set(names))
    from .. import access_review, db_topology, file_roles
    return {"_estimate": True, "file_role_calls": int(bool(file_roles.pending(inv) or db_topology.pending(inv) or access_review.pending(inv))), "functions": funcs, "steps": steps, "values": values, "reused": reused}


def build(m: Map, values: dict | None, *, roots: dict[str, Path], answers, settings: dict) -> dict:
    """estimate.json's content: per step its calls, what is reused and the cost range; the total."""
    from . import areas, entrylines, reduce, summarize
    areas.register()
    entrylines.register()
    summarize.register()
    quiet = lambda *_: None      # noqa: E731
    out: dict = {}
    a = areas.run(m, None, answers, quiet, estimate=True, settings=settings)
    lo, hi = _cost(areas.STEP, a["calls"])
    out["areas"] = {"calls": a["calls"], "reused": a["cached"], "low_usd": lo, "high_usd": hi}
    ln = entrylines.run(m, None, answers, quiet, roots=roots, estimate=True, settings=settings)
    lo, hi = _cost(entrylines.STEP, ln.get("todo_calls", 0))
    out["lines"] = {"calls": ln.get("todo_calls", 0), "entries": ln.get("todo_entries", 0), "reused": ln.get("reused", 0),
                    "low_usd": lo, "high_usd": hi}
    # join.merge keeps one estimate per checkout. Each one gets its own batches.
    parts = list(values.values()) if values and len(roots) > 1 else [values or {}]
    checks = sum(part.get("file_role_calls", 0) for part in parts)
    if checks:
        lo, hi = _cost("areas", checks)
        out["areas"]["calls"] += checks
        out["areas"]["low_usd"] += lo
        out["areas"]["high_usd"] += hi
    v = {k: sum(part.get(k, 0) for part in parts) for k in ("functions", "steps", "values", "reused")}
    per = int(settings.get("steps_per_call") or 30)
    batches = sum(math.ceil(part.get("steps", 0) / per) for part in parts)
    steps = v["steps"]
    rl, rh = _cost(reduce.STEP_REDUCE, steps)
    cl, ch = _cost(reduce.STEP_READ, steps)       # the claims re-read: about one per step answered
    wl, wh = _cost(summarize.STEP, int(v.get("values") or 0))
    out["values"] = {"calls": batches * 2 + v["values"] if steps else 0, "steps": steps,
                     "values": int(v.get("values") or 0), "functions": int(v.get("functions") or 0),
                     "reused": int(v.get("reused") or 0), "low_usd": round(rl + cl + wl, 4), "high_usd": round(rh + ch + wh, 4)}
    for k in out:
        out[k]["label"] = LABEL[k]
    return {"version": 1, "steps": out, "low_usd": round(sum(x["low_usd"] for x in out.values()), 4),
            "high_usd": round(sum(x["high_usd"] for x in out.values()), 4), "is_estimate": True,
            "not_estimated": ["pages"]}


def spent_by_step(ledger: dict) -> dict[str, float]:
    """The map steps' spend from an agent_ledger.json (every run of it), by map step; other steps under `other`."""
    of = {s: k for k, ss in LEDGER_STEPS.items() for s in ss}
    out: dict[str, float] = {}
    for r in ledger.get("runs") or []:
        for c in r.get("calls") or []:
            k = of.get(str(c.get("step") or ""), "other")
            out[k] = round(out.get(k, 0.0) + float(c.get("cost_usd") or 0), 6)
    return out
