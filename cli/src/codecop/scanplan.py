"""One budget plan per scan, across engines, and what is measured is paid for first.

A multi-engine scan runs one pipeline per engine, each in its own process, under one budget (budget.Pool). Before this
module the first engine to plan took what its plan wanted and the next planned with the rest: on a large two-engine
repository the first engine took all of it and the other engine's measured wins were never reviewed.

Now every engine, after its free first look, says what it measured (`demand`): the measured improvements whose
same-output check passed (wins, with their value: the share of reads the fix removes), the measured problems with no
fix yet, and its weight (measured candidates plus statements on request paths). Once every engine has said it, one
split is made (`split`), the same in every process:

1. the reviews of the wins of every engine come first, best value first across engines, while they fit the budget
   (a win the money does not reach stays "measured, not reviewed yet: budget" and is first in a top-up);
2. the rest of the budget is shared by weight;
3. an engine's share is what it plans with; what an engine does not spend is given back when it finishes (Pool).

The split is written to <scan out>/budget_split.json and shown in the run summary. No network, no agent here.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

FILE = "budget_split.json"
GAIN_UNKNOWN = 0.5      # a win whose evidence carries no ratio (a kind's measured fix): valued at half its reads


def _gain(ev: dict) -> float:
    ratios = [float(ev[k]) for k in ("rows_ratio", "bytes_ratio") if isinstance(ev.get(k), (int, float))]
    return round(max(1.0 - min(ratios), 0.0), 4) if ratios else GAIN_UNKNOWN


def is_win(o: dict) -> bool:
    """A measured improvement whose same-output check passed: fixed, a trade-off, or reads verified with the write side
    not measured (the review reads it as a fix)."""
    from .fixgroups import TRADE_OFF_REASONS, WRITE_COST_UNKNOWN_REASONS
    if not isinstance(o, dict):
        return False
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    same = ev.get("sameness") if isinstance(ev.get("sameness"), dict) else {}
    if same.get("held") is False:
        return False
    state, reason = o.get("state"), o.get("reason")
    if state == "fixed":
        return True
    if state == "not_judged" and reason in WRITE_COST_UNKNOWN_REASONS:
        return True
    return state == "blocked" and (reason in TRADE_OFF_REASONS or ev.get("trade_off") is True)


def measured(out_dir: Path, shared_kinds: bool = True) -> dict:
    """{"wins": [value, ...] best first, "problems": n}: what the first look measured in one engine's out dir. The
    engine-independent kinds count only where they run (`shared_kinds`: the owner engine)."""
    out_dir = Path(out_dir)
    wins: list[float] = []
    problems = 0
    try:
        outcomes = (json.loads((out_dir / "bench.json").read_text()).get("outcomes") or {}).values()
    except (OSError, ValueError, AttributeError):
        outcomes = []
    for o in outcomes:
        if is_win(o):
            wins.append(_gain(o.get("evidence") or {}))
        elif isinstance(o, dict) and o.get("state") == "blocked":
            problems += 1
    try:
        from . import sharedkinds
        from .kinds import all_kinds, pipeline
        taken = set(sharedkinds.split([k.name for k in all_kinds()])[1]) if not shared_kinds else set()
        for k in all_kinds():
            if k.name in taken:
                continue
            for f in (pipeline.load(out_dir, k.name) or {}).get("findings") or []:
                o = f.get("outcome") if isinstance(f, dict) else None
                if is_win(o):
                    wins.append(_gain(o.get("evidence") or {}))
                elif isinstance(o, dict) and o.get("state") == "blocked":
                    problems += 1
    except Exception:       # noqa: BLE001 -- the kinds' files are optional here
        pass
    try:
        from .loopgate import headed
        wins += [GAIN_UNKNOWN] * headed(out_dir)
    except Exception:       # noqa: BLE001
        pass
    return {"wins": sorted(wins, reverse=True), "problems": problems}


def demand(out_dir: Path, queue: list[dict], per_review: float, shared_kinds: bool = True, reviewed: int = 0) -> dict:
    """What one engine says before the split: its wins (values), problems, the cost of one review, and its weight.
    `reviewed`: wins whose review is stored (a top-up, sceptic.stored_reviews): not paid again, so not kept for; the
    best ones, as the review reads the wins best first."""
    m = measured(out_dir, shared_kinds)
    if reviewed > 0:
        m = {**m, "wins": m["wins"][reviewed:]}
    from . import sizeplan
    if not sizeplan.wins_in_scope(out_dir):     # `--area N`: the wins' reviews were their own step (sizeplan.py)
        m = {**m, "wins": []}
    hot = sum(1 for it in queue or [] if it.get("kind") == "statement" and (it.get("path") or (it.get("share") or 0) > 0))
    return {**m, "per_review": round(float(per_review or 0.0), 4), "weight": len(m["wins"]) + m["problems"] + hot, "hot": hot}


def split(budget: float, demands: dict[str, dict | None], floor: float = 0.0) -> dict[str, dict]:
    """engine -> {"share", "review_first", "wins", "wins_reviewed", "wins_left"}. Wins first across engines by value while
    their reviews fit the budget; the rest by weight. `floor`: one call, the least a win's review may start with (the
    first win an engine reviews costs at least that)."""
    budget = max(float(budget or 0.0), 0.0)
    ds = {e: (d or {}) for e, d in demands.items()}
    pool = sorted(((v, e) for e, d in ds.items() for v in d.get("wins") or []), key=lambda x: -x[0])
    first = {e: 0.0 for e in ds}
    picked = {e: 0 for e in ds}
    used = 0.0
    for _v, e in pool:
        per = float(ds[e].get("per_review") or 0.0)
        cost = max(per, floor) if not picked[e] else per        # an engine's first review call costs a call
        if used + cost > budget + 1e-9:
            continue        # a cheaper review (another engine's) may still fit
        first[e] += cost
        picked[e] += 1
        used += cost
    read_first = {e: 0.0 for e in ds}
    for e, d in ds.items():     # a pull request: the engine that reads the change gets that reading next (budget.READING)
        want = min(float(d.get("reading") or 0.0), max(budget - used, 0.0))
        read_first[e] = want
        used += want
    rest = max(budget - used, 0.0)
    weights = {e: float(d.get("weight") or 0.0) for e, d in ds.items()}
    total = sum(weights.values())
    out = {}
    for e, d in ds.items():
        part = rest * (weights[e] / total if total else 1.0 / max(len(ds), 1))
        out[e] = {"share": round(first[e] + read_first[e] + part, 4), "review_first": round(first[e], 4), "reading_first": round(read_first[e], 4), "wins": len(d.get("wins") or []),
                  "wins_reviewed": picked[e], "wins_left": len(d.get("wins") or []) - picked[e],
                  "problems": int(d.get("problems") or 0), "weight": weights[e]}
    return out


def path_of(pool) -> Path | None:
    p = getattr(pool, "split_path", None)
    return Path(p) if p else None


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def exchange(pool, engine: str, d: dict | None, floor: float, wait_s: float, log=None) -> dict | None:
    """Say this engine's demand to the pool and wait until every engine of the scan said its own (an engine that ended
    before saying it counts as none), at most `wait_s`. Returns this engine's part of the split, or None when the pool
    has no split (one engine, no budget)."""
    path = path_of(pool)
    names = list(getattr(pool, "names", None) or [])
    if path is None or engine not in names or pool.budget is None:
        return None
    with pool.cond:
        doc = _read(path)
        doc.setdefault("demands", {})[engine] = d
        doc["engines"] = names
        if all(n in doc["demands"] for n in names) and "split" not in doc:
            doc["split"] = split(pool.budget, {n: doc["demands"][n] for n in names}, floor)
            doc["budget_usd"] = pool.budget
        path.write_text(json.dumps(doc, indent=1))
        pool.cond.notify_all()
    began, said = time.monotonic(), False
    while True:
        with pool.cond:
            doc = _read(path)
            if "split" in doc:
                return doc["split"].get(engine)
            if time.monotonic() - began > wait_s:
                # the others are still measuring: this engine plans with the part its weight alone gives, and says so
                guess = split(pool.budget, {**{n: {"weight": 1} for n in names}, **doc.get("demands", {})}, floor).get(engine)
                return {**(guess or {}), "waited_out": True}
            if not said and log:
                log(f"budget: waiting for the other engines' first look to share the scan's budget ({', '.join(n for n in names if n not in doc.get('demands', {}))})")
                said = True
            pool.cond.wait(5.0)


def gone(pool, engine: str) -> None:
    """An engine that ended without saying its demand (failed, free): it asks for nothing."""
    path = path_of(pool)
    if path is None or engine not in (getattr(pool, "names", None) or []):
        return
    with pool.cond:
        doc = _read(path)
        if engine in (doc.get("demands") or {}):
            return
    exchange(pool, engine, None, 0.0, 0.0)


def note(pool, engine: str, **facts) -> None:
    """What an engine did with its share (spent, given back): kept beside the split for the run summary."""
    path = path_of(pool)
    if path is None:
        return
    with pool.cond:
        doc = _read(path)
        doc.setdefault("after", {}).setdefault(engine, {}).update(facts)
        path.write_text(json.dumps(doc, indent=1))


def lines(out_dir: Path) -> list[str]:
    """The split for the run summary, one line per engine."""
    doc = _read(Path(out_dir) / FILE)
    sp = doc.get("split") or {}
    if not sp:
        return []
    out = [f"  budget split of the scan's ${float(doc.get('budget_usd') or 0):,.2f} (measured gains reviewed first, then by measured candidates and request paths):"]
    for e, s in sp.items():
        after = (doc.get("after") or {}).get(e) or {}
        # the share the engine planned with: the size plan re-allots the split by the cost of the areas it chose (sizescan)
        share = float(after["share_usd"]) if after.get("share_usd") is not None else float(s["share"])
        moved = f"; split ${float(s['share']):,.2f}, moved by the size plan's areas" if abs(share - float(s["share"])) >= 0.005 else ""
        out.append(f"     {e:<11} share ${share:,.2f} (reviews of measured gains ${s['review_first']:,.2f} for {s['wins_reviewed']} of {s['wins']}"
                   + (f", {s['wins_left']} left: budget" if s.get("wins_left") else "") + f"; {s['problems']} problem(s) with no fix yet{moved})"
                   + (f" · {spent_of(share, after)}" if "spent_usd" in after else ""))
    return out


def spent_of(share: float, after: dict) -> str:
    """What an engine spent, said so it adds up: its share, what the other engines left of theirs (Pool.room_for gives it
    once they are done), and the bump (past the scan's budget, Run.bumped_usd); or what it left for the others."""
    spent, bump = float(after.get("spent_usd") or 0.0), float(after.get("bumped_usd") or 0.0)
    if spent - share < 0.005 and bump < 0.005:
        left = share - spent
        return f"spent ${spent:,.2f}" + (f", ${left:,.2f} left for the other engines" if left >= 0.005 else "")
    own = min(spent - bump, share)
    others = max(spent - bump - share, 0.0)
    return (f"spent ${spent:,.2f} = ${own:,.2f} of its share" + (f" + ${others:,.2f} the other engines left" if others >= 0.005 else "")
            + (f" + ${bump:,.2f} bump" if bump >= 0.005 else ""))
