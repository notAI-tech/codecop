"""One gate for everything shown: rules, rank, the advisor and hunts propose and measure; what a person is shown as a
finding is decided here, at report time, by one rule.

A finding is shown (Fixed, Correctness bug, Fails at scale, Faster here, slower elsewhere, Problem found, no fix yet,
Reads less with the cost to writes not measured) only when it was measured and the seven-question review of its code
(sceptic.py) read it. Today's review ran on measured fixes only; the gate sends it every item headed for one of those
states:

  fix         a measured fix with the same output (would be Fixed): every question decides, as before
  trade_off   a fix measured faster with a cost elsewhere, or with the cost to writes not measured: every question decides,
              and a part not proven leaves it the trade-off it is (a trade-off is never counted as a fix)
  problem     a measured problem with no working fix (Problem found, no fix yet; a blocked correctness or scale harm): only
              the questions about whether the problem is real decide (already there, input not reachable, not server code,
              too small, the size unknown); the questions about a fix it does not have are not asked of it

No review answer (a free pass, no money left, the review off): not_judged / measured_not_reviewed, "Measured, not reviewed
yet", which is listed apart from the findings and counted in none of them. "Problem found, no fix yet" needs a measured
problem: a blocked item with nothing measured is proposed (not_judged), never shown. Owner questions (checks.py) are asked
only about an item that has a measurement.
"""

from __future__ import annotations

# "Measured, not reviewed yet" is listed with the leads, never among the findings or in their counts.
PENDING_IN_FINDINGS = False


def measured(f: dict) -> bool:
    """Something of this finding was measured (a sandbox or production number), not only read from the code."""
    if not isinstance(f, dict):
        return False
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    p = f.get("proof") if isinstance(f.get("proof"), dict) else {}
    if o.get("from") == "claimed" or p.get("source") == "claimed":
        return False
    if any(isinstance(m, dict) and m.get("before") is not None for m in p.get("measures") or []):
        return True
    if isinstance(f.get("scan"), dict) and f["scan"]:       # a statement the bench ran
        return True
    return o.get("from") in ("sandbox", "production")


def path_of(f: dict) -> str:
    """fix, trade_off or problem: which review an item headed for a shown state gets; '' for one that is not headed there."""
    from .fixgroups import display_state, proof_state
    if not isinstance(f, dict):
        return ""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    ps = proof_state(f)
    if ps in ("proven", "index"):      # an index to add is reviewed as a fix is (indexadd.py)
        return "fix"
    if ps in ("trade_off", "write_cost_unknown") or display_state(o) == "trade_off":
        return "trade_off"
    if o.get("state") == "blocked":
        return "problem"
    return ""


def unmeasured(f: dict) -> dict | None:
    """The outcome of a blocked item with nothing measured: proposed (not_judged), its reason kept; None when measured."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if o.get("state") != "blocked" or measured(f):
        return None
    return {**o, "state": "not_judged", "from": "claimed",
            "evidence": {**(o.get("evidence") or {}), "was": {"state": "blocked", "reason": o.get("reason") or ""}}}
