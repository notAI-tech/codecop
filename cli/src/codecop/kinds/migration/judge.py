"""The migration kind's verdict, from numbers only (no database here).

The verdict rests on how long writers and readers of the table wait while the migration runs, never on the migration's
own time (the safe form takes longer in total: shown, not judged). There is no fixed pass or fail on one size: the wait
is measured at two or more generated sizes, its growth is fitted, and the fit is solved for the row count at which the
wait reaches the threshold (`blocked_threshold_ms`): "a problem from about N rows". Whether it is a problem now needs
the table's real size (the catalog, or a person's answer):

  size known, the wait measured at that size reaches the threshold  -> a problem now: Fixed when the safe form ran,
                                                                       left the same schema and cut the wait
  size known, under the threshold                                   -> nothing to gain (said with both numbers)
  size not known                                                    -> flagged, with the estimate and a question
"""

from __future__ import annotations

import statistics

from ... import mattersfrom as M


def ms_words(ms: float) -> str:
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms:,.0f} ms" if ms >= 1 else "under 1 ms"


def _median(xs: list[float]) -> float:
    return float(statistics.median(xs)) if xs else 0.0


def estimate(table: str, points: list[dict], threshold_ms: float, size: dict | None, max_factor: float = 1000.0) -> dict:
    """The shared `matters_from` object (mattersfrom.py) for a wait: {state, table, measured_at, now_ms, target_ms, rows?,
    fit, exponent, sizes, points, production}. `points`: [{rows, written: [ms per run]}], smallest first."""
    pts = [(float(p["rows"]), _median(p["written"])) for p in points]
    at, now = pts[-1]
    out = {"state": "estimate", "table": table, "measured_at": int(at), "now_ms": round(now, 1), "target_ms": float(threshold_ms),
           "target": f"{ms_words(threshold_ms)} of waiting", "basis": "longest wait of a write", "unit": "rows",
           "points": [[int(x), round(y, 1)] for x, y in pts],
           "production": ({"rows": int(size["rows"]), "from": size.get("from") or "", "known": bool(size.get("known"))}
                          if size and size.get("rows") else None)}
    g = M.fit(pts)
    if g is None:
        out["state"] = "one_size"
        if now >= threshold_ms:
            out["rows"] = int(at)
        return out
    e = g["exponent"]
    out.update(g)
    if e > M.CAP:
        out.update(fit=f"linear (fitted rows^{e:.2f}, capped)", fitted_exponent=e, exponent=1.0)
        e = 1.0
    if e < M.FLAT:
        out["state"] = "does_not_grow"
        return out
    n = at * (threshold_ms / now) ** (1.0 / e) if now > 0 else None
    if n is None or n > at * max_factor:
        out.update(state="beyond", limit=int(at * max_factor))
        return out
    out["rows"] = int(float(f"{n:.2g}"))
    return out


def words(mf: dict, who: str, tables: int = 1) -> str:
    """'writes wait about 250 ms at 1M rows; a problem from about 4M rows (est., 2 sizes; threshold 1.0 s)'"""
    # a file's tables are locked together to the end of its transaction, so one table's wait holds the others' work too
    head = (f"{who} wait about {ms_words(mf['now_ms'])} at {M.human(mf['measured_at'])} rows"
            + (f" (the migration's {tables - 1} other table{'s' if tables > 2 else ''} filled too)" if tables > 1 else ""))
    st = mf["state"]
    if st == "does_not_grow":
        text = f"{head}, and the wait does not grow with the table"
    elif st == "beyond":
        text = f"{head}; a problem only past {M.human(mf.get('limit') or 0)} rows"
    elif st == "one_size":
        text = f"{head}; growth not measured (one size)"
    else:
        text = (f"{head}; a problem from about {M.human(mf['rows'])} rows (est., {mf.get('sizes')} sizes; "
                f"threshold {ms_words(mf['target_ms'])})")
    prod = mf.get("production") or {}
    if prod.get("known"):
        text += f"; the table holds {M.human(prod['rows'])} rows ({prod['from']})"
    elif st in ("estimate", "one_size"):
        text += "; the table's size is not known"
    return text


def verdict(points: list[dict], mf: dict, size: dict | None, safe: dict, st: dict) -> dict:
    """{state, reason, flag}. `safe`: {available, ran, held, needs_no_tx, tool_known}; `size`: {rows, known}.
    points: [{rows, written: [ms], safe: [ms]}]."""
    thr = float(st["blocked_threshold_ms"])
    top = points[-1]
    now = _median(top["written"])
    problem = now >= thr
    if not problem and mf["state"] in ("does_not_grow", "beyond"):
        return {"state": "nothing_to_gain", "reason": "migration.wait_stays_short", "flag": ""}
    if not (size and size.get("known")):
        return {"state": "not_judged", "reason": "migration.size_not_known", "flag": "risk"}
    if not problem:
        if size["rows"] > top["rows"] and mf.get("rows") and size["rows"] >= mf["rows"]:
            return {"state": "not_judged", "reason": "migration.larger_than_measured", "flag": "matters_in_production"}
        return {"state": "nothing_to_gain", "reason": "migration.small_table", "flag": ""}
    if not safe.get("available"):
        return {"state": "blocked", "reason": "migration.no_safe_form", "flag": ""}
    if not safe.get("ran") or not top.get("safe"):
        return {"state": "blocked", "reason": "migration.safe_form_failed", "flag": ""}
    if safe.get("held") is False:
        return {"state": "blocked", "reason": "fix_results_differ", "flag": ""}
    if safe.get("held") is not True:
        return {"state": "blocked", "reason": "migration.schema_not_compared", "flag": ""}
    # medians of the repeated runs: the longest wait of one run is what a stall of the sandbox itself moves most
    if _median(top["safe"]) >= _median(top["written"]) * (1.0 - float(st["min_gain"])) or _median(top["safe"]) >= thr:
        return {"state": "blocked", "reason": "no_gain_measured", "flag": ""}
    if safe.get("needs_no_tx") and not safe.get("tool_known"):
        return {"state": "blocked", "reason": "migration.tool_unknown", "flag": ""}
    return {"state": "fixed", "reason": "verified", "flag": ""}
