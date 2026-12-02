"""Whether a verified saving matters for the endpoint it runs on (worth.judge_statement asks this).

A fix is worth doing when its saving per run is at least `worth_endpoint_share` of the estimated database time of an
endpoint that runs it, or one of its endpoints is among the repository's slowest (`worth_slowest_share` of endpoints by
that time); never under `negligible_saved_ms` (the floor). An endpoint is an entry point of the findings' origins (a
route, a job, a consumer); a statement no entry point reaches is its own endpoint.

The database time of a statement is estimated without production data: the sandbox baseline at the largest measured
scale, carried to the size its biggest table plausibly reaches along the growth measured between the scales (never past
`projection_max_factor`). Labelled "est.". Production's average time per run (`load.avg_ms`) replaces it when the run
pulled one ("production"). An endpoint's time is the sum over the distinct statements it reaches, once each.
"""

from __future__ import annotations

import math


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _short(name) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def endpoints_of(f: dict) -> list[str]:
    eps = [f"{e.get('kind') or ''} {e.get('name') or ''}".strip() for e in (f.get("origin") or {}).get("entry_points") or []
           if isinstance(e, dict) and e.get("name")]
    return list(dict.fromkeys(eps)) or [f"statement {f.get('finding')}"]


def statement_ms(f: dict, timings: list[tuple[dict, float]], plausible: dict, cap: float) -> tuple[float, str]:
    """(estimated ms per run at the plausible size, basis). `timings`: per measured scale, (table rows, baseline ms)."""
    avg = _num((f.get("load") or {}).get("avg_ms"))
    if avg > 0:
        return avg, "production"
    pts = [(rows, ms) for rows, ms in timings if ms > 0]
    if not pts:
        return 0.0, ""
    tables = [_short(t) for t in f.get("tables") or []]
    rows_l, ms_l = pts[-1]
    biggest = max(tables, key=lambda t: rows_l.get(t, 0), default="")
    at = rows_l.get(biggest, 0)
    size = (plausible.get(biggest) or (0, ""))[0]
    if not (biggest and at and size > at and len(pts) >= 2):
        return ms_l, "est."
    r0, m0 = pts[0][0].get(biggest, 0), pts[0][1]
    if not r0 or at < r0 * 1.5:
        return ms_l, "est."
    e = max(0.0, min(1.0, math.log(ms_l / m0) / math.log(at / r0))) if m0 > 0 else 1.0
    return ms_l * min((size / at) ** e, cap), "est."


def table(findings: list[dict], scales: list[dict], plausible: dict, settings: dict) -> dict:
    """{"by_finding": {label: (ms, basis)}, "endpoints": {key: {ms, statements, basis, slowest}}}."""
    from .blockers import table_rows_of
    rows = [table_rows_of(s) for s in scales]
    timing: dict[str, list[tuple[dict, float]]] = {}
    for rows_s, s in zip(rows, scales):
        for x in s.get("findings") or []:
            b = x.get("baseline") or {}
            if b.get("ok") and x.get("finding"):
                timing.setdefault(x["finding"], []).append((rows_s, _num(b.get("duration_ms"))))
    cap = float(settings.get("projection_max_factor", 1000))
    by_finding: dict[str, tuple[float, str]] = {}
    ends: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    for f in findings:
        label = str(f.get("finding") or "")
        ms, basis = statement_ms(f, timing.get(label) or [], plausible, cap)
        by_finding[label] = (ms, basis)
        sql = str((f.get("site") or {}).get("sql_hash") or label)
        for ep in endpoints_of(f):
            e = ends.setdefault(ep, {"ms": 0.0, "statements": 0, "basis": "est.", "production": 0})
            if (ep, sql) in seen or not ms:
                continue
            seen.add((ep, sql))
            e["ms"] += ms
            e["statements"] += 1
            e["production"] += basis == "production"
            e["basis"] = "production" if e["production"] == e["statements"] else "est."
    timed = sorted((k for k in ends if ends[k]["ms"] > 0), key=lambda k: -ends[k]["ms"])
    top = math.ceil(len(timed) * float(settings.get("worth_slowest_share", 0.1))) if timed else 0
    for i, k in enumerate(timed):
        ends[k]["slowest"] = i < top
        ends[k]["rank"] = i + 1
    for k in ends:
        ends[k]["ms"] = round(ends[k]["ms"], 3)
        ends[k].setdefault("slowest", False)
    return {"by_finding": by_finding, "endpoints": ends, "endpoints_timed": len(timed)}


def judge(f: dict, saved: float, ctx: dict | None, settings: dict) -> dict | None:
    """The relative rule for one verified saving: {worth, endpoint, endpoint_ms, share, slowest, basis}; None without
    an endpoint table."""
    if not ctx:
        return None
    share_min = float(settings.get("worth_endpoint_share", 0.1))
    best = None
    for ep in endpoints_of(f):
        e = ctx["endpoints"].get(ep)
        if not e or e["ms"] <= 0:
            continue
        share = saved / e["ms"]
        ok = share >= share_min or e.get("slowest")
        cand = {"worth": bool(ok), "endpoint": ep, "endpoint_ms": e["ms"], "share": round(share, 4), "slowest": bool(e.get("slowest")),
                "basis": e["basis"], "endpoints_timed": ctx.get("endpoints_timed", 0)}
        if best is None or (cand["worth"], cand["share"]) > (best["worth"], best["share"]):
            best = cand
    if best is None:
        own, basis = ctx["by_finding"].get(str(f.get("finding") or ""), (0.0, ""))
        if own <= 0:
            return None
        best = {"worth": saved / own >= share_min, "endpoint": "", "endpoint_ms": round(own, 3), "share": round(saved / own, 4),
                "slowest": False, "basis": basis or "est.", "endpoints_timed": ctx.get("endpoints_timed", 0)}
    return best


def words(r: dict) -> str:
    if not r:
        return ""
    where = r["endpoint"] or "the statement"
    return (f"{r['share']:.0%} of {where}'s {r['endpoint_ms']:g} ms {r['basis']} database time"
            + (" (one of the slowest endpoints)" if r["slowest"] else ""))
