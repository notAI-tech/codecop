"""Flagged: what is worth a look and is not a verified win, as a first-class list beside the verified fixes.

findings.json `flagged` = {counts: {total, <group>: n}, items: [...]}, items ordered by estimated impact at the size the
table plausibly reaches in production (not by state). Groups, each worded so it never reads as a win or a fix:

  risk                   can hang, runs out of connections, a lost update (harm correctness), a bulk write the engine has no
                         batched proof for, a loop whose item count is not known (sized by assumption)
  matters_in_production  negligible at the size measured, and a production size (real catalog, a person's note) is past the
                         size from which the saving would matter (mattersfrom.py): an estimate, still not verified
  measured_not_win       measured in the sandbox and not a win: a trade-off to accept or not, or a variant not faster yet whose
                         estimate grows toward a saving at a larger size
  low_value_fix         a verified fix whose saving is under the threshold at the plausible size ("Low value fix"), with the estimated size from which it would matter
  noticed                noticed by a rule and not proven (an engine with no proof here, a fact only production has)

Each item: {group, finding, kind, title, file, line, evidence, estimate, next_step: {code, words}, impact: {score, words}}.
impact.score = heat (log10 of calls a day, or the heat level's weight) + log10(1 + ms saved per run at the plausible size);
a correctness harm counts at least 1 (heat.py's rule), so a hang on a rare path is not buried.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

GROUPS = ("risk", "matters_in_production", "measured_not_win", "low_value_fix", "noticed")
GROUP_WORDS = {"risk": "Risk", "matters_in_production": "Matters in production (est.)", "measured_not_win": "Measured, not a win",
               "low_value_fix": "Low value fix", "noticed": "Noticed, not proven"}
TRADE_OFF = {"fix_costs_inserts", "insert_cost_near_limit", "fix_costs_memory", "fix_costs_cpu", "resource_cost_near_limit",
             "dbshape.count_capped_tradeoff", "dbshape.estimate_tradeoff", "dbshape.sample_tradeoff", "dbshape.trigram_costs_inserts",
             "dbshape.keyset_page_number_api"}
NOTICED_SUFFIX = ("_flag_only",)
NOTICED = {"needs_production_fact", "index_ignores_other_filters"}     # the latter: doubtful (worth.py), read less on one tenant
RISKY_BULK = {"dbshape.bulk_flag_only", "dbshape.bulk_no_share"}
UNKNOWN_HEAT = 1.95
DEFAULT_ITEMS = 1000        # expected.DEFAULTS["items"]: the size a loop with no known count is ordered at (said as assumed)


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _heat(f: dict) -> float:
    h = f.get("heat") or {}
    return _num(h.get("heat_log")) if h.get("heat_log") is not None else UNKNOWN_HEAT


def _impact(heat: float, ms: float, harm: str = "", basis: str = "") -> dict:
    g = math.log10(1 + max(ms, 0.0))
    if harm in ("correctness", "both"):
        g = max(g, 1.0)
    words = (f"about {ms:.2f} ms per run {basis}".strip() if ms > 0 else
             "correctness: what happens when it goes wrong" if harm in ("correctness", "both") else "not measured")
    return {"score": round(heat + g, 3), "ms_per_run": round(ms, 3) if ms > 0 else None, "words": words}


def _at_plausible(mf: dict) -> float:
    """ms per run at the production-plausible size along the estimate's fit."""
    prod = mf.get("production") or {}
    at, now, e = _num(mf.get("measured_at")), _num(mf.get("now_ms")), _num(mf.get("exponent"))
    if not prod.get("rows") or not at or now <= 0:
        return now
    return now * (prod["rows"] / at) ** min(max(e, 0.0), 2.0) if prod["rows"] > at else now


def _cmd_rows(table: str) -> str:
    return f"codecop learn expect --table {table} --rows <production rows>"


def _item(f: dict, group: str, evidence: str, estimate: str, step: tuple[str, str], impact: dict) -> dict:
    site = f.get("site") or {}
    from .kinds import family_of
    return {"group": group, "finding": f.get("finding") or f.get("id"), "kind": f.get("kind") or "query", "family": family_of(f),
            "title": (f.get("title") or "")[:160],
            "file": site.get("file") or "", "line": int(site.get("line") or 0), "state": (f.get("outcome") or {}).get("state"),
            "reason": (f.get("outcome") or {}).get("reason"), "evidence": evidence[:400], "estimate": estimate[:400],
            "next_step": {"code": step[0], "words": step[1][:240]}, "impact": impact}


def of_finding(f: dict) -> dict | None:
    o = f.get("outcome") or {}
    state, reason = o.get("state"), str(o.get("reason") or "")
    ev = o.get("evidence") or {}
    mf = ev.get("matters_from") or {}
    heat, harm = _heat(f), f.get("harm") or ""
    if state == "fixed":
        return None
    if ev.get("flag") in GROUPS:
        # a kind that says itself where its finding belongs (resultset: a use not shown equal is a risk; a saving below the
        # line is a low value fix), with its own "matters from" words and the time per run at the plausible size
        step = str(o.get("next_step") or "")
        return _item(f, ev["flag"], f.get("summary") or reason, mf.get("words") or "",
                     (step.replace(" ", "_")[:40] or "read_by_hand", step or "read it by hand"),
                     _impact(heat, _num(ev.get("ms_at_plausible") or ev.get("saved_ms")), harm,
                             basis="at the plausible size" + (" (assumed)" if ev.get("assumed") else "")))
    if reason == "negligible_gain" and mf.get("unit") == "characters":
        # a regex's Low value fix (kinds/regex/inputs.py): the text's plausible length, not a table's rows
        if mf.get("state") != "estimate":
            return None
        w = ev.get("worth") or {}
        return _item(f, "low_value_fix", w.get("words") or "", mf.get("words") or "",
                     ("none_now", f"nothing now; it matters only on texts from ~{int(mf.get('chars') or 0):,} characters"),
                     _impact(heat, _num(w.get("saved_ms")), basis=f"at {int(w.get('at_chars') or 0):,} characters"))
    if reason == "negligible_gain" and mf:
        if mf["state"] in ("does_not_grow", "not_faster", "not_size"):
            return None         # negligible and stays so: nothing to flag
        ms = _at_plausible(mf)
        table = mf.get("table") or ""
        if mf["state"] == "matters_in_production":
            return _item(f, "matters_in_production", (ev.get("worth") or {}).get("words") or "", mf["words"],
                         ("run_a_larger_check", f"run a larger check near {mf.get('rows'):,} rows to prove it (codecop scan --max-rows)"),
                         _impact(heat, ms, basis=f"at production's {int((mf.get('production') or {}).get('rows') or 0):,} rows (est.)"))
        if mf["state"] == "one_size":
            step = ("run_a_larger_check", "measure a second, larger size so the growth can be fitted (codecop scan --max-rows)")
        elif (mf.get("production") or {}).get("known"):
            step = ("none_now", f"nothing now: production is below the est. ~{int(mf.get('rows') or mf.get('limit') or 0):,} rows")
        else:
            step = ("add_a_size", f"say how large {table} is in production: {_cmd_rows(table)}")
        return _item(f, "low_value_fix", (ev.get("worth") or {}).get("words") or "", mf["words"], step,
                     _impact(heat, ms, basis="at the plausible size"))
    if state == "blocked" and (reason in TRADE_OFF or ev.get("trade_off") is True):
        return _item(f, "measured_not_win", f.get("summary") or reason, "",
                     ("accept_a_trade_off", "decide whether the measured cost is acceptable; a trade-off is never counted as a fix"),
                     _impact(heat, 0.0, harm))
    if state == "blocked" and mf and mf.get("state") in ("estimate", "matters_in_production", "beyond"):
        prod = mf.get("production") or {}
        rows = mf.get("rows")
        grows = mf["state"] != "beyond"
        step = (("run_a_larger_check", f"run a larger check near {rows:,} rows (codecop scan --max-rows)") if grows and prod.get("known")
                else ("add_a_size", f"say how large {mf.get('table')} is in production: {_cmd_rows(mf.get('table') or '<table>')}") if grows
                else ("none_now", "nothing now: the estimate is past the projection limit"))
        ms = 0.0
        if rows and prod.get("rows") and prod["rows"] >= rows:
            ms = _num(mf.get("target_ms"))
        return _item(f, "matters_in_production" if mf["state"] == "matters_in_production" else "measured_not_win",
                     f.get("summary") or reason, mf.get("words") or "", step, _impact(heat, ms, basis="at the production size (est.)"))
    if harm in ("correctness", "both") and state in ("blocked", "not_judged"):
        after = str((f.get("fix") or {}).get("after") or "").strip()
        nxt = (after.splitlines()[0][:160] if after and "\n" not in after[:160] else "") or str(o.get("next_step") or "").replace("_", " ")
        # a risk only once measured and reviewed (showgate.py); a claim, or a measurement not reviewed yet, is noticed
        return _item(f, "risk" if state == "blocked" else "noticed", f.get("summary") or reason, "",
                     (str(o.get("next_step") or "read_by_hand"), nxt or "read it by hand"),
                     _impact(heat, 0.0, harm))
    if reason in RISKY_BULK:
        return _item(f, "risk", f.get("summary") or reason, "", ("measure_by_hand", "a bulk write CodeCop could not prove batched here: "
                                                                 "measure it by hand on a copy of the table"), _impact(heat, 0.0, "correctness"))
    if state == "not_judged" and (reason.endswith(NOTICED_SUFFIX) or reason.split(".")[-1] in NOTICED):
        return _item(f, "noticed", f.get("summary") or reason, "", (str(o.get("next_step") or "measure_by_hand"),
                     str(o.get("next_step") or "measure by hand").replace("_", " ")), _impact(heat, 0.0, harm))
    return None


def of_loops(out_dir: Path | None) -> list[dict]:
    """One item per loop pattern sized by assumption or negligible (loopworth.py): its best member's numbers."""
    if not out_dir:
        return []
    try:
        loops = json.loads((Path(out_dir) / "loops.json").read_text())
    except (OSError, ValueError):
        return []
    try:
        pats = {p.get("fingerprint"): p for p in json.loads((Path(out_dir) / "patterns.json").read_text()).get("patterns") or []}
    except (OSError, ValueError):
        pats = {}
    out = []
    from .loopcount import REASONS as SET_ASIDE
    for e in loops.get("patterns") or []:
        if (e.get("outcome") or {}).get("reason") in SET_ASIDE:     # bounded small or a script by hand: low value as a whole
            continue
        best = None
        for m in e.get("members") or []:
            o = m.get("outcome") or {}
            w = (o.get("evidence") or {}).get("worth") or {}
            if o.get("reason") in ("loop_sized_by_assumption", "negligible_gain") and w.get("saved_per_item_ms") is not None:
                if best is None or _num(w["saved_per_item_ms"]) > _num(best[1]["saved_per_item_ms"]):
                    best = (m, w, o)
        if best is None:
            continue
        m, w, o = best
        p = pats.get(e.get("fingerprint")) or {}
        loop = (p.get("loops") or [{}])[0]
        mf = w.get("matters_from") or {}
        f = {"finding": e.get("id"), "kind": "loop", "title": f"{(p.get('kind') or e.get('kind') or 'loop').replace('_', ' ')} in "
             f"{loop.get('function') or m.get('symbol') or ''}".strip(), "site": {"file": loop.get("file") or m.get("file"), "line": loop.get("line") or m.get("line")},
             "outcome": o}
        per = _num(w.get("saved_per_item_ms"))
        if o.get("reason") == "loop_sized_by_assumption":
            about = f"file:{loop.get('file') or m.get('file')}"
            f["question"] = {"key": "items", "about": about}
            out.append(_item(f, "risk", (o.get("evidence") or {}).get("words") or "", mf.get("words") or "",
                             ("add_a_size", f"say how many items the loop sees: codecop learn expect --about '{about}' --items <typical>"),
                             _impact(UNKNOWN_HEAT, per * DEFAULT_ITEMS, basis=f"at {DEFAULT_ITEMS:,} items (assumed)")))
            out[-1]["question"] = f["question"]
            from . import precision
            if precision.is_possible(o):    # same rows per item measured, item count unknown: a "Possible fix"
                out[-1]["proof"] = "possible"
        elif mf and mf.get("state") not in ("not_faster",):
            out.append(_item(f, "low_value_fix", (o.get("evidence") or {}).get("words") or f"saves {per:.4f} ms per item", mf.get("words") or "",
                             ("none_now", f"nothing now; it matters from ~{int(mf.get('items') or 0):,} items"),
                             _impact(UNKNOWN_HEAT, _num(w.get("saved_ms")), basis=f"at {int(w.get('items') or 0):,} items")))
    return out


STRENGTH = ("measured", "assumed size", "not measured", "low value", "read by hand")


def _strength(i: dict) -> int:
    imp, step = i["impact"], i["next_step"]
    if step["code"] in ("read_by_hand", "measure_by_hand") or i["group"] == "noticed" or "by hand" in step["words"].lower():
        return 4
    if i["group"] == "low_value_fix":
        return 3
    if not imp.get("ms_per_run"):
        return 2
    return 1 if "assum" in (imp.get("words") or "").lower() else 0


# Sample and demo code is not the application: left out of Flagged by default. `[report] flagged_skip_dirs` (a list of
# directory names; [] keeps everything).
SKIP_DIRS = ("examples", "example", "samples", "sample", "demo", "demos", "playground", "prototypes", "concept-prototypes")


def build(data: dict, out_dir: Path | None = None, skip_dirs: list[str] | None = None) -> dict:
    skip = {d.lower() for d in (SKIP_DIRS if skip_dirs is None else skip_dirs)}
    items = []
    for f in data.get("findings") or []:
        try:
            it = of_finding(f)
        except (ArithmeticError, ValueError, TypeError, KeyError):
            it = None
        if it:
            items.append(it)
    items += of_loops(out_dir)
    left_out = [i for i in items if skip & {p.lower() for p in str(i.get("file") or "").split("/")[:-1]}]
    items = [i for i in items if i not in left_out]
    for i in items:
        i["impact"]["evidence"] = STRENGTH[_strength(i)]
    # strongest evidence first (a measured saving, one sized by assumption, not measured, a low value fix, read by hand), then
    # the estimated impact, then the time per run (scores of one heat bunch)
    items.sort(key=lambda i: (STRENGTH.index(i["impact"]["evidence"]), -i["impact"]["score"], -(i["impact"].get("ms_per_run") or 0),
                              GROUPS.index(i["group"]), str(i["finding"])))
    counts = {g: sum(1 for i in items if i["group"] == g) for g in GROUPS}
    return {"schema_version": 1, "counts": {"total": len(items), **counts}, "items": items, "sample_dirs_left_out": len(left_out)}


def headline(fl: dict | None) -> str:
    """'Flagged 12: 3 risk · 1 matters in production (est.) · ...' ('' when nothing is flagged)."""
    c = (fl or {}).get("counts") or {}
    if not c.get("total"):
        return ""
    parts = [f"{c[g]} {GROUP_WORDS[g].lower()}" for g in GROUPS if c.get(g)]
    return f"Flagged {c['total']} (worth a look, not verified wins): " + " · ".join(parts)


def loop_questions(fl: dict, out_dir: Path | None) -> int:
    """Open questions for the loops sized by assumption: how many items (expected.py's questions.json, kind "worth-loops")."""
    if not out_dir:
        return 0
    from . import expected
    asked: dict[str, dict] = {}
    for i in fl.get("items") or []:
        q = i.get("question")
        if not q:
            continue
        qid = expected.question_id(q["key"], q["about"])
        asked.setdefault(qid, {"id": qid, "key": q["key"], "about": q["about"], "default": DEFAULT_ITEMS, "findings": [],
                               "why_code": "when the batch's saving matters depends on how many items the loop sees, which nothing gave"}
                         )["findings"].append(i["finding"])
    r = expected.Resolver(None, out_dir)
    r.questions = asked
    r.save("worth-loops")
    return len(asked)


def html(data: dict) -> str:
    """The report's Flagged section: counts as chips, then one dense row per item (impact order)."""
    from .report import e, tag
    from .fixgroups import STATE_LABEL
    fl = data.get("flagged") or {}
    items = fl.get("items") or []
    if not items:
        return ""
    c = fl.get("counts") or {}
    cls = {"risk": "blocked", "matters_in_production": "blocked", "measured_not_win": "not_judged", "low_value_fix": "nothing_to_gain",
           "noticed": "not_judged"}
    chips = "".join(tag(f"{c.get(g, 0)} {GROUP_WORDS[g].lower()}", cls[g]) for g in GROUPS if c.get(g))
    rows = "".join(
        f"<tr><td>{tag(STATE_LABEL['possible'] if i.get('proof') == 'possible' else GROUP_WORDS[i['group']], cls[i['group']])}</td><td><b>{e(i['finding'])}</b> {e(i['title'][:90])}"
        f"<div class=muted><code>{e(str(i['file']).split('/')[-1])}:{i['line']}</code> · {e(i.get('family') or i['kind'])}</div></td>"
        f"<td class=muted>{e(i['estimate'] or i['evidence'])}</td><td>{e(i['next_step']['words'])}</td>"
        f"<td class=num title='{e(i['impact']['words'])}'>{i['impact']['score']:.1f}</td></tr>" for i in items[:200])
    return (f"<h2>Flagged · {c.get('total', 0)}</h2><p class=muted>Worth a look and not verified wins: risks, savings that matter "
            f"only at a larger size (estimates), trade-offs, and what a rule noticed but did not prove. Ordered by estimated impact at "
            f"the size production plausibly reaches.</p><div class=chips>{chips}</div><p></p><div class=wrap><table><tr><th>Group</th>"
            f"<th>Finding</th><th>Evidence / estimate</th><th>Next step</th><th class=num>Impact</th></tr>{rows}</table></div>")
