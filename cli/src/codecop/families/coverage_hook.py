"""How a statement family moves its call site down the coverage funnel (coverage.repository calls this).

A run-time-built site counts as `obtained` once its family holds a statement, and passes `plans` when a variant plans
(a family whose every variant was planned and failed stops there, `does_not_plan`). The site then stands for its best
variant (the most-run exact one that plans, else any that plans, else the first): its text and sql_hash are that
variant's, so an outcome the baseline pass recorded for the variant is the site's. A family roll-up that is judged
(improved, needs another fix, nothing to gain) judges the site.
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import coverage_reasons as R
from . import model

R.register("family_not_benchmarked", "runs", "Family variants not benchmarked yet", "run the baseline pass on the family's variants",
           "baseline_pass")
STATE_OF = {"improved": "fixed", "needs_another_fix": "blocked", "nothing_to_gain": "nothing_to_gain"}


def load(out_dir: Path) -> dict | None:
    """site id -> family, from families.json in the out dir (None when there is none)."""
    try:
        doc = json.loads((Path(out_dir) / "families.json").read_text())
    except (OSError, ValueError):
        return None
    return {f["site"]["id"]: f for f in doc.get("families") or [] if f.get("site", {}).get("kind") == "site"}


def best(fam: dict) -> dict | None:
    vs = fam.get("variants") or []
    planned = [v for v in vs if (v.get("valid") or {}).get("planned")]
    for group in ([v for v in planned if v.get("exact")], planned, vs):
        if group:
            return group[0]          # build.py ordered them: most-run, strongest basis, exact first
    return None


def apply(site: dict, got: str, fam: dict) -> tuple[dict, str, str, bool, str]:
    """(the site as coverage sees it, obtained, judged state or '', whether a variant's baseline ran, where the judging
    outcomes came from: `sandbox` when any judged variant was measured, else `catalog` or the outcome's own `from`)."""
    v = best(fam)
    state = STATE_OF.get((fam.get("rollup") or {}).get("state"), "")
    froms = {(x.get("outcome") or {}).get("from") for x in fam.get("variants") or [] if (x.get("outcome") or {}).get("state")}
    frm = "sandbox" if froms & {"sandbox", "measured"} else next(iter(sorted(f for f in froms if f)), "")
    if v is None:
        return site, got, state, False, frm
    from ..sqlinfo import analyze
    info = analyze(v["sql"], site.get("engine") or "", bool(site.get("in_loop")))
    s = {**site, "sql": v["sql"], "sql_hash": info.sql_hash or site.get("sql_hash"), "parse_ok": True,
         "statement": site.get("statement") if site.get("statement") not in (None, "unknown") else info.kind,
         "family_variant": v["id"], "family_basis": v["basis"]}
    valid = [x.get("valid") for x in fam.get("variants") or [] if x.get("valid")]
    if valid and not any(x.get("planned") for x in valid):
        s["plan"] = {"ok": False, "reason": "does_not_plan"}
    ran = bool(froms & {"sandbox", "measured"})
    return s, "obtained", state, ran, frm


_ = model
