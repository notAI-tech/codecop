"""From what size a measured saving starts to matter: an estimate, never a verdict.

A saving judged negligible (worth.py, loopworth.py) or a variant that did not read less yet was measured at the sizes the
bench loaded. Where it was measured at two or more sizes, the growth of what it saves is fitted against the table's rows
(log-log, so y ~ rows^e) and the fit is solved for the size at which the saving reaches the threshold the worth checks
use (`negligible_saved_ms`, or `negligible_scheduled_s_per_day` for a statement only a schedule runs). The quantity fitted
is the one that scales: rows read saved, else bytes read saved, else time saved (ClickHouse times are whole ms and noisy).
A fit whose exponent is under `FLAT` does not grow with the table; a size past `projection_max_factor` times the measured
one is not estimated. A loop's saving is per item, so its estimate is linear in the items (threshold / per-item gain).

`evidence.matters_from` (statement findings) and `worth.matters_from` (loop members) hold
  {state, rows|items, fit, exponent, basis, sizes, measured_at, now_ms, target_ms, production?, words}
with state one of: estimate (a size past the measured one), matters_in_production (a production size, the real catalog's or
a person's `expect` note, is past the estimate: still an estimate, never a verified win), does_not_grow, beyond (past the
projection limit), one_size (growth not measured), not_faster (no saving at the measured size), not_size (a constant-factor
gain: size does not change it). When the table's production size is not known, an open question asks for it
(<out>/questions.json, kind "worth"; answered with `codecop learn expect`).
"""

from __future__ import annotations

import math

FLAT = 0.15             # an exponent under this: the saving does not grow with the table
CAP = 1.3               # an exponent over this (faster than n log n between two sizes) is solved as linear, and said
NOT_YET_REASONS = ("no_variant_reads_less", "no_gain_measured")


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def human(n: float) -> str:
    n = float(n)
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            v = n / size
            return f"{v:.3g}{unit}" if v < 100 else f"{v:,.0f}{unit}"
    return f"{n:,.0f}"


def fit(points: list[tuple[float, float]]) -> dict | None:
    """{exponent, fit, sizes} of y ~ x^e over the points (least squares on logs); None under two sizes 1.5x apart."""
    pts = sorted((x, y) for x, y in points if x > 0 and y > 0)
    if len(pts) < 2 or pts[-1][0] < pts[0][0] * 1.5:
        return None
    lx = [math.log(x) for x, _ in pts]
    ly = [math.log(y) for _, y in pts]
    mx, my = sum(lx) / len(lx), sum(ly) / len(ly)
    den = sum((a - mx) ** 2 for a in lx)
    if den <= 0:
        return None
    e = sum((a - mx) * (b - my) for a, b in zip(lx, ly)) / den
    return {"exponent": round(e, 3), "fit": label(e), "sizes": len(pts)}


def label(e: float) -> str:
    if e < FLAT:
        return "constant"
    if e < 0.85:
        return f"sub-linear (rows^{e:.2f})"
    if e <= 1.15:
        return "linear"
    return f"faster than linear (rows^{e:.2f}, n log n or worse)"


def solve(at: float, now: float, target: float, e: float) -> float | None:
    """The size at which now * (size/at)^e reaches target; None when it does not grow."""
    if now >= target:
        return at
    if e < FLAT or now <= 0:
        return None
    return at * (target / now) ** (1.0 / min(e, 2.0))


def _target(m: dict, settings: dict) -> tuple[float, str]:
    min_ms = _num(settings.get("negligible_saved_ms", 0.5)) or 0.5
    if m.get("why") == "rare_schedule" and m.get("runs_per_day"):
        per_day = _num(m["runs_per_day"])
        s_day = _num(settings.get("negligible_scheduled_s_per_day", 10)) or 10
        return round(s_day * 1000 / per_day, 3), f"{s_day:g} s a day at {per_day:g} runs a day"
    ep = m.get("endpoint") or {}
    if m.get("why") == "small_share_of_endpoint" and ep.get("endpoint_ms"):
        share = _num(settings.get("worth_endpoint_share", 0.1)) or 0.1
        return max(min_ms, round(share * _num(ep["endpoint_ms"]), 3)), f"{share:.0%} of the endpoint's {ep['basis']} database time"
    return min_ms, f"{min_ms:g} ms per run"


def _quantity(scales: list[dict]) -> tuple[str, list[float]] | None:
    """(basis, saved per scale) of the first measure that was saved at every scale."""
    for key, basis in (("read_rows", "rows read saved"), ("read_bytes", "bytes read saved"), ("duration_ms", "time saved")):
        got = [_num((s.get("baseline") or {}).get(key)) - _num((s.get("variant") or {}).get(key)) for s in scales]
        if got and all(g > 0 for g in got):
            return basis, got
    return None


def _production(table: str, known: dict, plausible: tuple[int, str] | None) -> dict | None:
    if table in known:
        rows, basis = known[table]
        return {"rows": int(rows), "from": basis, "known": True}
    if plausible and plausible[0]:
        return {"rows": int(plausible[0]), "from": plausible[1] or "profile estimate", "known": False}
    return None


def _finish(out: dict, unit: str = "rows") -> dict:
    """The production comparison and the words."""
    n = out.get(unit)
    prod = out.get("production")
    if out["state"] == "estimate" and prod and prod.get("known") and n and prod["rows"] >= n:
        out["state"] = "matters_in_production"
    out["words"] = words(out, unit)
    return out


def words(mf: dict, unit: str = "rows") -> str:
    """'low value fix now (0.27 ms at 100K rows); est. matters from ~4.1M rows (linear fit of rows read saved on 2 sizes)'"""
    if not mf:
        return ""
    now = f"{mf['now_ms']:.2f} ms at {human(mf['measured_at'])} {unit}" if mf.get("measured_at") else f"{mf.get('now_ms', 0):.2f} ms"
    head = mf.get("head") or f"low value fix now ({now})"
    basis = f"{mf.get('fit') or 'linear'} fit of {mf.get('basis') or 'the saving'} on {mf.get('sizes') or 1} size{'s' if (mf.get('sizes') or 1) != 1 else ''}"
    if mf.get("fit") == "linear in items":
        basis = f"linear in items; {mf.get('basis')}"
    if "a day" in str(mf.get("target") or ""):
        basis += f"; threshold {mf['target']}"
    st = mf["state"]
    n = mf.get(unit)
    prod = mf.get("production") or {}
    if st == "does_not_grow":
        text = f"{head}; does not grow with the table ({basis})"
    elif st == "beyond":
        text = f"{head}; est. matters only past {human(mf.get('limit') or 0)} {unit}, over the projection limit ({basis})"
    elif st == "one_size":
        text = f"{head}; growth not measured (one size): no estimate; a larger check would give one"
    elif st == "not_faster":
        text = f"{head}; not faster at the measured size: no estimate"
    elif st == "not_size":
        text = f"{head}; a constant-factor gain, which a larger table does not change"
    elif st == "matters_in_production":
        text = f"matters in production (est.): {human(prod['rows'])} {unit} ({prod['from']}) is past the est. ~{human(n)} ({basis}); {head}"
    else:
        text = f"{head}; est. matters from ~{human(n)} {unit} ({basis})"
        if prod:
            text += (f"; production {human(prod['rows'])} ({prod['from']}) is below it" if prod.get("known")
                     else f"; production size not known (the {prod['from']} is {human(prod['rows'])})")
    return text


def for_statement(f: dict, settings: dict, known: dict, plausible: dict) -> dict | None:
    """The estimate of a statement finding judged negligible (evidence.worth) or whose variant did not read less yet."""
    o = f.get("outcome") or {}
    ev = o.get("evidence") or {}
    if o.get("reason") == "negligible_gain" and isinstance(ev.get("worth"), dict):
        return _negligible(f, ev["worth"], settings, known, plausible)
    if o.get("state") == "blocked" and o.get("reason") in NOT_YET_REASONS:
        return _not_yet(f, settings, known, plausible)
    return None


def _win_scales(f: dict) -> list[dict]:
    v = next((v for v in f.get("variants") or [] if isinstance(v, dict) and v.get("verdict") == "win"), None)
    return [s for s in (v or {}).get("scales") or [] if (s.get("baseline") or {}).get("ok") and (s.get("variant") or {}).get("ok")]


def _negligible(f: dict, m: dict, settings: dict, known: dict, plausible: dict) -> dict:
    table = m.get("table") or ""
    target, target_why = _target(m, settings)
    now = _num(m.get("saved_ms"))
    out = {"state": "estimate", "table": table, "measured_at": int(m.get("at_rows") or 0), "now_ms": round(now, 3),
           "target_ms": target, "target": target_why, "production": _production(table, known, plausible.get(table))}
    if m.get("why") == "rare_schedule":
        out["head"] = f"low value fix now ({now:.2f} ms at {human(out['measured_at'])} rows, {_num(m.get('saved_s_per_day')):.1f} s a day on its schedule)"
    if m.get("why") == "constant_factor":
        out["state"] = "not_size"
        return _finish(out)
    if now <= 0:
        out["state"] = "not_faster"
        return _finish(out)
    scales = _win_scales(f)
    rows = ((m.get("growth") or {}).get("table_rows") or [])
    xs = rows if len(rows) == len(scales) and len(rows) >= 2 else ([rows[0], rows[-1]] if len(rows) >= 2 and len(scales) >= 2 else [])
    use = scales if len(xs) == len(scales) else ([scales[0], scales[-1]] if len(scales) >= 2 and len(xs) == 2 else [])
    q = _quantity(use) if use else None
    if q is None and use:
        q = ("time saved", [max(_num((s.get("baseline") or {}).get("duration_ms")) - _num((s.get("variant") or {}).get("duration_ms")), 0.0) for s in use])
    g = fit(list(zip(xs, q[1]))) if q else None
    if g is None:
        out["state"] = "one_size"
        return _finish(out)
    out.update(basis=q[0], **g)
    if g["exponent"] > CAP:
        # two sizes that grew a saving faster than any one statement's reads plausibly do (generated data, a fixture's share):
        # solved as linear, and said
        out.update(fit=f"linear (fitted rows^{g['exponent']:.2f}, capped)", fitted_exponent=g["exponent"], exponent=1.0)
    return _solve_into(out, now, target, out["exponent"], settings)


def _solve_into(out: dict, now: float, target: float, e: float, settings: dict, unit: str = "rows") -> dict:
    at = out["measured_at"]
    n = solve(at, now, target, e)
    if n is None:
        out["state"] = "does_not_grow"
        return _finish(out, unit)
    limit = at * _num(settings.get("projection_max_factor", 1000) or 1000)
    if n > limit:
        out.update(state="beyond", limit=int(limit))
        return _finish(out, unit)
    out[unit] = int(round(n, -max(0, len(str(int(n))) - 3)))
    return _finish(out, unit)


def _not_yet(f: dict, settings: dict, known: dict, plausible: dict) -> dict | None:
    """A variant measured at two or more sizes that did not read less or was not faster: from what size the statement's
    growth would leave it behind by the threshold (time at the largest size carried along each side's own growth)."""
    min_ms = _num(settings.get("negligible_saved_ms", 0.5)) or 0.5
    best = None
    for v in f.get("variants") or []:
        sc = [s for s in v.get("scales") or [] if (s.get("baseline") or {}).get("ok") and (s.get("variant") or {}).get("ok")]
        if len(sc) < 2 or not sc[-1].get("rows"):
            continue
        last = sc[-1]
        ratio = _num(last["variant"].get("duration_ms")) / max(_num(last["baseline"].get("duration_ms")), 1e-6)
        if best is None or ratio < best[0]:
            best = (ratio, v, sc)
    if best is None:
        return None
    _, v, sc = best
    xs = [_num(s.get("rows")) for s in sc]
    for key, basis in (("read_rows", "rows read"), ("read_bytes", "bytes read"), ("duration_ms", "time")):
        gb = fit([(x, _num((s.get("baseline") or {}).get(key))) for x, s in zip(xs, sc)])
        gv = fit([(x, _num((s.get("variant") or {}).get(key))) for x, s in zip(xs, sc)])
        if gb and gv:
            break
    else:
        return None
    b_ms, v_ms = _num(sc[-1]["baseline"].get("duration_ms")), _num(sc[-1]["variant"].get("duration_ms"))
    table = _biggest_table(f)
    at = int(xs[-1])
    out = {"state": "estimate", "table": table, "measured_at": at, "now_ms": round(max(b_ms - v_ms, 0.0), 3), "target_ms": min_ms,
           "target": f"{min_ms:g} ms per run", "basis": f"{basis} of the statement (rows^{gb['exponent']:.2f}) and of the {v.get('kind') or 'variant'} "
           f"(rows^{gv['exponent']:.2f})", "fit": "two power-law", "exponent": gb["exponent"], "variant_exponent": gv["exponent"],
           "sizes": min(gb["sizes"], gv["sizes"]), "production": _production(table, known, plausible.get(table)),
           "head": f"not faster yet ({b_ms:g} -> {v_ms:g} ms at {human(at)} rows)"}
    eb, evx = min(gb["exponent"], CAP), min(gv["exponent"], CAP)
    if eb - evx < FLAT:
        out["state"] = "does_not_grow"
        out["words"] = f"{out['head']}; the variant's {basis} grow as the statement's: does not grow toward a saving"
        return out
    limit = at * _num(settings.get("projection_max_factor", 1000) or 1000)
    lo, hi = float(at), float(limit)

    def gap(n: float) -> float:
        return b_ms * (n / at) ** eb - v_ms * (n / at) ** evx
    if gap(hi) < min_ms:
        out.update(state="beyond", limit=int(limit))
        out["words"] = f"{out['head']}; est. saves {min_ms:g} ms only past {human(limit)} rows, over the projection limit ({out['basis']})"
        return out
    for _ in range(60):
        mid = math.sqrt(lo * hi)
        lo, hi = (mid, hi) if gap(mid) < min_ms else (lo, mid)
    n = int(round(hi, -max(0, len(str(int(hi))) - 3)))
    out["rows"] = n
    prod = out.get("production") or {}
    if prod.get("known") and prod["rows"] >= n:
        out["state"] = "matters_in_production"
    out["words"] = (f"{out['head']}; est. saves {min_ms:g} ms per run from ~{human(n)} rows ({out['basis']}, {out['sizes']} sizes)"
                    + (f"; production {human(prod['rows'])} ({prod['from']}) is {'past' if prod['rows'] >= n else 'below'} it" if prod.get("known")
                       else f"; production size not known (the {prod['from']} is {human(prod['rows'])})" if prod else ""))
    return out


def _biggest_table(f: dict) -> str:
    from .worth import short
    acc = sorted(((a.get("rows_estimate") or 0, short(a.get("table"))) for a in f.get("access") or []), reverse=True)
    return acc[0][1] if acc else (short((f.get("tables") or [""])[0]) if f.get("tables") else "")


def for_loop(worth: dict, settings: dict, known_items: bool) -> dict | None:
    """The item count from which a verified batch saves the threshold: linear in the items (the per-item gain measured on
    the benchmark's items)."""
    per = _num(worth.get("saved_per_item_ms"))
    target = _num(settings.get("negligible_saved_ms", 0.5)) or 0.5
    items = worth.get("items")
    out = {"state": "estimate", "measured_at": int(items or 0), "now_ms": round(_num(worth.get("saved_ms")), 3), "target_ms": target,
           "target": f"{target:g} ms per run", "basis": f"per-item gain {per:.4f} ms measured on {worth.get('items_measured') or '?'} items",
           "fit": "linear in items", "exponent": 1.0, "sizes": 1}
    if items is None:
        out["head"] = f"sized by assumption ({per:.4f} ms per item; how many items the loop sees is not known)"
    else:
        out["head"] = f"low value fix now ({out['now_ms']:.2f} ms at {human(items)} items, {worth.get('items_basis') or ''})"
        if known_items:
            out["production"] = {"rows": int(items), "from": worth.get("items_basis") or "", "known": True}
    if per <= 0:
        out["state"] = "not_faster"
        return _finish(out, "items")
    n = math.ceil(target / per)
    out["items"] = int(n)
    if n <= 1:
        out["state"] = "from_first_item"
        out["words"] = f"{out['head']}; matters from the first item ({per:.2f} ms per item is over {target:g} ms)"
        return out
    return _finish(out, "items")


# --- the pass over findings.json and the open questions -------------------------------------------------------------------

def known_sizes(profile: list[dict] | None, definitions: list[dict] | None) -> dict:
    """table -> (rows, where from) of production sizes somebody read or gave: the real catalog, a person's expect note."""
    from .worth import short
    out = {}
    for d in definitions or []:
        if d.get("source") == "real catalog" and d.get("rows"):
            out[short(d.get("name"))] = (int(d["rows"]), "real catalog")
    for t in profile or []:
        if t.get("rows") and t.get("rows_evidence") == "user":
            out.setdefault(short(t.get("name")), (int(t["rows"]), "given by you"))
    return out


def attach(findings: list[dict], settings: dict, known: dict, plausible: dict) -> dict:
    """`outcome.evidence.matters_from` on every negligible or not-yet statement finding. Returns counts per state."""
    counts: dict[str, int] = {}
    for f in findings:
        try:
            mf = for_statement(f, settings, known, plausible)
        except (ArithmeticError, ValueError, TypeError, KeyError):
            mf = None
        if mf:
            f["outcome"].setdefault("evidence", {})["matters_from"] = mf
            counts[mf["state"]] = counts.get(mf["state"], 0) + 1
    return counts


def questions(findings: list[dict], known: dict, out_dir) -> int:
    """An open question per table whose production size an estimate needs and nobody gave (expected.py's questions.json)."""
    if not out_dir:
        return 0
    from . import expected
    asked: dict[str, dict] = {}
    for f in findings:
        mf = ((f.get("outcome") or {}).get("evidence") or {}).get("matters_from") or {}
        if not isinstance(mf, dict):
            continue        # the loop kind keeps an item count there, not a size estimate
        t = mf.get("table")
        if not t or t in known or mf.get("state") not in ("estimate", "beyond"):
            continue
        about = f"table:{t}"
        qid = expected.question_id("rows", about)
        q = asked.setdefault(qid, {"id": qid, "key": "rows", "about": about, "default": (mf.get("production") or {}).get("rows"),
                                   "findings": [], "why_code": f"when its saving matters (est. ~{human(mf.get('rows') or mf.get('limit') or 0)} rows) "
                                                               "depends on the table's production size, which nobody gave"})
        q["findings"].append(f.get("finding"))
    r = expected.Resolver(None, out_dir)
    r.questions = asked
    r.save("worth")
    return len(asked)
