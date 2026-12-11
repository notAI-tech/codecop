"""One rule for a change that reads less and costs something elsewhere, and the words for its cost.

Used by the scan (worth.py, advisor_worth.py), the query check (assist_quick.py, local and hosted) and verify-one (which
runs the check), so the same index reads the same everywhere. The backend reads what is written here (`evidence.cost`,
an ask's `verdict.cost`); its own fallback for older records (plain.trade_off_label) words a cost the same way.

The precedence (`decide`):

  1. too small     the saving per run is under `[blockers] negligible_saved_ms` (1 ms by default): Nothing to fix, too small
                   to matter (`nothing_to_gain` / `negligible_gain`), whatever the cost. The cost the change would add is
                   still said with it (`side_note`: "this index would also make inserts 1.3× slower").
  2. writes        an index's insert side is judged with the limit for how its table is written (worth.write_class and
                   worth.reweigh_insert): a table the application never inserts into is a quietly written one, so its
                   inserts do not count against the index at the flat limit (the limit is loosened by
                   `insert_cost_rare_factor`).
  3. trade-off     what still reads less and costs inserts, memory or CPU over or near the limit is a trade-off, never a
                   win. Its label names the cost: "Faster · inserts 1.3× slower", "Faster · memory 2×", "Faster · CPU 1.6×".

A cost dict (`cost_of_*`): {what, table, ratio, limit, range, near_limit, over, writes_seen, storage_ratio, label, detail};
additive in the API (schemas/ask.schema.json `verdict.cost`).
"""

from __future__ import annotations

GENERIC = "Faster here, slower elsewhere"       # only where no cost is known
WHAT_WORDS = {"inserts": "inserts", "memory": "memory", "cpu": "CPU", "other_statements": "other statements"}
WRITES = {"quiet": "the application never or rarely inserts into it", "busy": "a busy table", "ordinary": ""}


def times(r) -> str:
    """A ratio to two significant figures, as the console writes it: 1.32 -> '1.3', 2.04 -> '2', 12.4 -> '12'."""
    if not isinstance(r, (int, float)):
        return "?"
    if r >= 100:
        digits = len(str(int(r))) - 2
        return f"{int(round(r / 10 ** digits) * 10 ** digits):,}"
    if r >= 10:
        return f"{round(r):,}"
    return f"{r:.1f}".removesuffix(".0")


def _num(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _range(x) -> list[float] | None:
    if isinstance(x, (list, tuple)) and len(x) == 2 and all(_num(v) is not None for v in x):
        return [round(float(x[0]), 3), round(float(x[1]), 3)]
    return None


def label(cost: dict | None) -> str:
    """"Faster · inserts 1.3× slower"; GENERIC when no cost is known."""
    c = cost if isinstance(cost, dict) else {}
    r = _num(c.get("ratio"))
    what = c.get("what")
    if what == "inserts" and r is not None:
        return f"Faster · inserts {times(r)}× slower"
    if what in ("memory", "cpu") and r is not None:
        return f"Faster · {WHAT_WORDS[what]} {times(r)}×"
    if what == "other_statements":
        return "Faster · other statements slower"
    if what in WHAT_WORDS:
        return f"Faster · more {WHAT_WORDS[what]}" if what != "inserts" else "Faster · inserts slower"
    return GENERIC


def _ratio_words(c: dict) -> str:
    r, lim, rng = _num(c.get("ratio")), _num(c.get("limit")), _range(c.get("range"))
    out = f"{r:.2f}×" if r is not None else "more"
    if lim is not None:
        out += f" vs the {lim:g}× limit"
    if rng and rng[0] != rng[1]:
        out += f" (rounds {rng[0]:.2f}–{rng[1]:.2f}×{', near the limit' if c.get('near_limit') else ''})"
    elif c.get("near_limit"):
        out += " (near the limit)"
    return out


def detail(cost: dict | None, saved: dict | None = None) -> str:
    """The full cost in one or two sentences: what gets slower, the measured ratio against the limit, how the application
    writes that table, and what was saved."""
    c = cost if isinstance(cost, dict) else {}
    what = c.get("what")
    parts = []
    if what == "inserts":
        t = c.get("table")
        parts.append(f"Inserts{' into ' + t if t else ''} {_ratio_words(c)}"
                     + (f"; storage {times(c['storage_ratio'])}×" if _num(c.get("storage_ratio")) is not None else "") + ".")
        ws = c.get("writes_seen") if isinstance(c.get("writes_seen"), dict) else None
        if ws and ws.get("sites") == 0:
            parts.append(f"The application never inserts into {t or 'the table'}"
                         + (": the limit is loosened for that." if ws.get("class") == "quiet" else "."))
        elif ws and ws.get("words"):
            parts.append(f"Writes seen: {str(ws['words']).split(': ')[0]}" + ("; a busy table." if ws.get("class") == "busy" else "."))
    elif what in ("memory", "cpu"):
        parts.append(f"{'Peak memory' if what == 'memory' else 'CPU time'} {_ratio_words(c)}.")
    elif what == "other_statements":
        parts.append("Other statements on the table read more with the change.")
    s = saved if isinstance(saved, dict) else {}
    rr = _num(s.get("rows_read_ratio"))
    if rr is not None:
        parts.append(f"Saves: reads {100 * rr:.2g}% of the rows" + (f", {s['saved_ms']:g} ms a run here" if _num(s.get("saved_ms")) is not None else "") + ".")
    elif _num(s.get("saved_ms")) is not None:
        parts.append(f"Saves {s['saved_ms']:g} ms a run here.")
    return " ".join(parts)


def side_note(cost: dict | None) -> str:
    """What a change set aside as too small would also cost: "this index would also make inserts 1.3× slower"."""
    c = cost if isinstance(cost, dict) else {}
    r = _num(c.get("ratio"))
    if c.get("what") == "inserts" and r is not None and r > 1.05:
        return f"this index would also make inserts{' into ' + c['table'] if c.get('table') else ''} {times(r)}× slower"
    if c.get("what") in ("memory", "cpu") and r is not None and r > 1.05:
        return f"the change would also use {times(r)}× the {WHAT_WORDS[c['what']]}"
    return ""


def _finish(c: dict, saved: dict | None = None) -> dict:
    c["label"] = label(c)
    c["detail"] = detail(c, saved)
    if isinstance(saved, dict) and saved:
        c["saved"] = {k: saved[k] for k in ("saved_ms", "rows_read_ratio", "min_ms") if _num(saved.get(k)) is not None}
    return c


def cost_of_insert(ic: dict | None, table: str = "", saved: dict | None = None) -> dict | None:
    """The cost of an index's measured insert side (writecost.measure, reweighed by worth.reweigh_insert when the table's
    write class is known); None when it was not measured."""
    if not isinstance(ic, dict) or not ic.get("measured"):
        return None
    r = _num(ic.get("insert_time_ratio"))
    if r is None:
        r = _num(ic.get("time_ratio"))
    limit = _num(ic.get("weighed_limit")) or _num((ic.get("thresholds") or {}).get("insert_cost_max_time_ratio"))
    w = ic.get("write") if isinstance(ic.get("write"), dict) else None
    c = {"what": "inserts", "table": table or None, "ratio": round(r, 3) if r is not None else None, "limit": limit,
         "range": _range(ic.get("insert_time_ratio_range") or ic.get("time_range")), "near_limit": bool(ic.get("near_limit")),
         "over": ic.get("within") is False, "writes_seen": {k: w[k] for k in ("class", "sites", "words") if k in w} if w else None,
         "storage_ratio": _num(ic.get("storage_ratio"))}
    return _finish(c, saved)


def cost_of_resource(what: str, ratio, limit=None, rng=None, near: bool = False, over: bool = True, saved: dict | None = None) -> dict:
    return _finish({"what": what, "table": None, "ratio": round(float(ratio), 3) if _num(ratio) is not None else None,
                    "limit": _num(limit), "range": _range(rng), "near_limit": bool(near), "over": bool(over), "writes_seen": None,
                    "storage_ratio": None}, saved)


def cost_of_outcome(o: dict | None, table: str = "", saved: dict | None = None) -> dict | None:
    """The cost behind a stored outcome or verdict (blockers.candidate_outcome, advisor.verdict_of): its insert side, its
    CPU or memory, or other statements it slows; None when none is known."""
    o = o if isinstance(o, dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    if isinstance(ev.get("cost"), dict):
        return ev["cost"]
    reason = o.get("reason") or ""
    was = ev.get("was") if isinstance(ev.get("was"), str) else ""
    ic = ev.get("insert_cost") if isinstance(ev.get("insert_cost"), dict) else None
    if ic and ic.get("measured"):
        return cost_of_insert(ic, table or ev.get("index_table") or "", saved)
    rc = ev.get("resource_cost") if isinstance(ev.get("resource_cost"), dict) else {}
    th = ev.get("thresholds") if isinstance(ev.get("thresholds"), dict) else {}
    for what, key, lim in (("memory", "memory_ratio", "memory_trade_off_ratio"), ("cpu", "cpu_ratio", "cpu_trade_off_ratio")):
        state = rc.get(what)
        if reason == f"fix_costs_{what}" or state in ("over", "near_limit"):
            return cost_of_resource(what, ev.get(key), th.get(lim), rc.get(f"{what}_range"), near=state == "near_limit",
                                    over=state == "over" or reason == f"fix_costs_{what}", saved=saved)
    if reason == "fix_slows_other_statements" or was == "fix_slows_other_statements":
        return _finish({"what": "other_statements", "table": table or None, "ratio": None, "limit": None, "range": None,
                        "near_limit": False, "over": True, "writes_seen": None, "storage_ratio": None}, saved)
    return None


INDEX_WORDS = "Index to add"


def index_label(cost: dict | None) -> str:
    """"Index to add · inserts 1.3× slower": an added index (indexadd.py) is its own suggestion, paid for in write time and
    storage, never a trade-off for its insert side alone; its label names that price like a trade-off's does."""
    c = cost if isinstance(cost, dict) else {}
    r = _num(c.get("ratio"))
    if c.get("what") == "inserts" and r is not None:
        return f"{INDEX_WORDS} · inserts {times(r)}× slower"
    return INDEX_WORDS


def decide(saved_ms, min_ms: float, cost: dict | None) -> dict | None:
    """The shared precedence for a change that reads less with the same rows: {state, reason} or None (no change to the
    caller's verdict). Too small beats a trade-off; a cost over or near its (write-class weighed) limit is a trade-off."""
    s = _num(saved_ms)
    if s is not None and s < float(min_ms):
        return {"state": "nothing_to_gain", "reason": "negligible_gain"}
    if isinstance(cost, dict) and (cost.get("over") or cost.get("near_limit")):
        reason = {"inserts": "insert_cost_near_limit" if cost.get("near_limit") else "fix_costs_inserts",
                  "memory": "fix_costs_memory", "cpu": "fix_costs_cpu"}.get(cost.get("what") or "", "fix_slows_other_statements")
        return {"state": "trade_off", "reason": reason}
    return None
