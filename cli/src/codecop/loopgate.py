"""The gate for loop batches (loops.json): a verified batch is a fix headed for "Fixed", so it gets the same review as
every other shown item (showgate.py, sceptic.py) before it is shown. Without a review answer it is "Measured, not
reviewed yet"; a review that sets it aside, finds it too small or not proven moves it as it moves a finding. Before
the review, a loop in a module that runs in the browser is set aside with the line that says so (ctxgate.py).

What the gate changed keeps what was measured (`evidence.gate_was`), so every report judges the batch again from the
measurement (loopworth._verified_again), with the review answers stored by the batch's fix and file.
"""

from __future__ import annotations

import json
from pathlib import Path

# the review's reasons, between the loop benchmark's own reasons and "Fixed"
REVIEW_REASONS = ("review_not_a_finding", "review_fix_not_proven", "needs_production_fact", "measured_not_reviewed")
WORDS = {
    "measured_not_reviewed": "Measured, not reviewed yet: the batch was verified; nobody has read the code behind it yet",
    "review_not_a_finding": "Set aside: the review of the code says this is not a problem here",
    "review_fix_not_proven": "Not proven: the review of the code names a part the batch did not measure",
    "needs_production_fact": "Not judged: the review of the code says the size depends on production",
    "context.runs_in_client": "Set aside: the loop runs in the browser (a \"use client\" module), not on the server",
}


def register() -> None:
    from . import loopbench as L
    L.REASONS["not_judged"] = tuple(dict.fromkeys(tuple(L.REASONS.get("not_judged", ())) + ("measured_not_reviewed", "needs_production_fact")))
    L.REASONS["blocked"] = tuple(dict.fromkeys(tuple(L.REASONS.get("blocked", ())) + ("review_fix_not_proven",)))
    L.REASONS["nothing_to_gain"] = tuple(dict.fromkeys(tuple(L.REASONS.get("nothing_to_gain", ())) + ("review_not_a_finding", "context.runs_in_client")))
    L.WORDS.update(WORDS)
    L.NEXT_STEP.update({"measured_not_reviewed": "review_the_measured_fix", "review_not_a_finding": "none",
                        "review_fix_not_proven": "measure_the_other_variant", "needs_production_fact": "say_how_large_it_gets",
                        "context.runs_in_client": "none"})
    if "measured_not_reviewed" not in L.ORDER:
        i = L.ORDER.index("batch_verified")
        L.ORDER = tuple(L.ORDER[:i]) + ("context.runs_in_client",) + REVIEW_REASONS + tuple(L.ORDER[i:])


def _load(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def item(e: dict, p: dict, sites: dict) -> dict | None:
    """One loop pattern with a verified batch as the review reads a finding: the loop's place, the per-item statement,
    the batched one and what was measured; None when no member is verified."""
    fixed = [m for m in e.get("members") or [] if (m.get("outcome") or {}).get("state") == "fixed"]
    if not fixed or not e.get("id"):
        return None
    best = max(fixed, key=lambda m: float(((m["outcome"].get("evidence") or {}).get("worth") or {}).get("saved_ms") or 0))
    o = best["outcome"]
    loop = (p.get("loops") or [{}])[0]
    worth = (o.get("evidence") or {}).get("worth") or {}
    v = (best.get("variants") or [{}])[int((o.get("evidence") or {}).get("variant") or 0)] if best.get("variants") else {}
    per_item = str((sites.get(str(best.get("site_id"))) or {}).get("sql") or "")
    write = o.get("reason") != "batch_verified"
    where = ", ".join(f"{m.get('file')}:{m.get('line')}" for m in fixed[:6])
    measures = []
    if worth.get("before_ms") is not None:
        measures.append({"name": f"time for {worth.get('items_measured') or '?'} items", "before": worth.get("before_ms"),
                         "after": worth.get("after_ms"), "unit": "ms"})
    return {"id": e["id"], "finding": e["id"], "kind": "loop", "status": "verified", "harm": "performance",
            "title": f"{(p.get('kind') or e.get('kind') or 'loop').replace('_', ' ')} in {loop.get('function') or best.get('symbol') or ''}: "
                     f"{loop.get('kind_basis') or ''}",
            "site": {"file": loop.get("file") or best.get("file"), "line": loop.get("line") or best.get("line"),
                     "symbol": loop.get("function") or best.get("symbol") or ""},
            # its tables are not `tables`: each loop is its own fix, never "the same fix" as another one on the table
            "loop_tables": sorted({t for m in fixed for t in m.get("tables") or []}),
            "baseline_sql": per_item,
            "fix": {"change": ("one batched write for every item of the loop" if write else "one batched statement for every item of "
                               "the loop") + f" (per-item statements at {where})",
                    "before": per_item or f"one statement per item at {where}", "after": str(v.get("sql") or "")},
            "proof": {"measures": measures, **({"scale": {"name": "a loop of", "at": worth["items"], "unit": "items"}} if worth.get("items") else {})},
            "assumptions": [f"items the loop sees: {worth.get('items_basis')}"] if worth.get("items_basis") else [],
            "outcome": o, "members": [m.get("site_id") for m in fixed]}


def apply(out_dir: Path, root, config: dict | None = None, runner=None, concurrency: int = 1, fresh=False, log=None) -> dict | None:
    """loops.json in `out_dir` through the gate, in place: the review of every verified batch
    (stored answers, or `runner`'s). Returns the review's summary (None: no loops.json, or the review is off)."""
    from . import ctxgate, loopbench, loopworth, sceptic
    out_dir = Path(out_dir)
    doc = loopbench.load(out_dir)
    if not doc or not doc.get("patterns"):
        return None
    register()
    pats = {p.get("fingerprint"): p for p in (_load(out_dir / "patterns.json") or {}).get("patterns") or []}
    sites = {str(s.get("id")): s for s in (_load(out_dir / "inventory.json") or {}).get("call_sites") or []}
    ctx = ctxgate.context_of(root, out_dir)
    for e in doc["patterns"]:       # a loop in a module that runs in the browser: set aside, nothing asked (ctxgate.py)
        loop = ((pats.get(e.get("fingerprint")) or {}).get("loops") or [{}])[0]
        fact = ctxgate.runs_in_client(ctx, loop.get("file"))
        for m in e.get("members") or [] if fact else []:
            o = m.get("outcome") or {}
            if o.get("state") == "fixed" or (o.get("evidence") or {}).get("worth") is not None:
                m["outcome"] = {"state": "nothing_to_gain", "reason": "context.runs_in_client", "next_step": "none", "from": "context",
                                "evidence": {"context": {k: fact.get(k) for k in ("check", "value", "basis", "at", "reader")}, "gate_was": o}}
    items = [it for e in doc["patterns"] for it in [item(e, pats.get(e.get("fingerprint")) or {}, sites)] if it]
    summary = None
    if items:
        before = {it["id"]: it["outcome"] for it in items}
        summary = sceptic.apply({"findings": items}, Path(root) if root else out_dir, out_dir, config, runner, concurrency, fresh, log)
        by = {it["id"]: it for it in items}
        for e in doc["patterns"]:
            it = by.get(e.get("id"))
            if it is None or it["outcome"] is before[it["id"]]:
                continue
            for m in e.get("members") or []:
                if m.get("site_id") in it["members"] and (m.get("outcome") or {}).get("state") == "fixed":
                    m["outcome"] = {**it["outcome"], "evidence": {**(it["outcome"].get("evidence") or {}), "gate_was": m["outcome"]}}
            if it.get("review"):
                e["review"] = it["review"]
    cfg = loopworth._settings((config or {}).get("blockers"))
    from . import loopcount
    inv = _load(out_dir / "inventory.json")
    for e in doc["patterns"]:
        p = pats.get(e.get("fingerprint")) or {}
        if p:
            e["outcome"] = loopworth._pattern_outcome(e, p, cfg)
            loopcount.set_aside(e, p, root, out_dir, inv, (config or {}).get("blockers"))     # bounded small: low value
    doc["outcomes"] = loopbench.summarize(doc["patterns"])
    if summary is not None:
        doc["review"] = summary
    (out_dir / loopbench.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    return summary


def headed(out_dir: Path) -> int:
    """Loop patterns with a verified batch so far: what the review reserve counts besides the findings."""
    from . import loopbench
    doc = loopbench.load(Path(out_dir)) or {}
    return sum(1 for e in doc.get("patterns") or [] if any((m.get("outcome") or {}).get("state") == "fixed" for m in e.get("members") or []))
