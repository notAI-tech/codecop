"""Reviewer evidence derived only from the current proof list.

Count expectations, not tests. Multiple expectations can concern one scenario,
and one sandbox run can prove both result equality and changed read volume.
Never copy proof text, paths from evidence, query data or agent prose.
"""
from __future__ import annotations

from collections import Counter
import re

from . import rules


def _n(n, noun, plural=None):
    return f"{n:,} {noun if n == 1 else plural or noun + 's'}"


def _category(p):
    status = p.get("status")
    trusted = p.get("by") == "codecop" and p.get("basis") in ("read", "shown")
    if status == "shown":
        if not trusted:
            return "claimed"
        return "inspected" if p["basis"] == "read" else "ran"
    if status == "not_shown":
        return "failed" if trusted else "reported_problem"
    if status == "blocked" and p.get("words") == rules.SKIPPED:
        return "skipped"
    if status == "trade_off" and not trusted:
        return "reported_problem"
    return status if status in rules.STATUSES else "missing"


def _pair(data, metric):
    a, b = data.get(metric + "_before"), data.get(metric + "_after")
    if a is not None and b is not None:
        return a, b
    return None


def _location(item):
    loc = item.get("where") or ""
    if re.fullmatch(r"[\w./()\[\] -]{1,160}:[1-9]\d{0,7}", loc) and not loc.startswith("/") and ".." not in loc.split("/"):
        return f" · `{loc}`"
    return ""


def _comparison(item):
    """One result per query. Do not pair readings across runs or reward cheaper wrong results."""
    records = []
    for p in item["proof"]:
        if (p.get("state") not in ("same rows", "reads no more") or p.get("basis") != "shown"
                or _category(p) not in ("ran", "trade_off", "failed")):
            continue
        data = (p.get("evidence") or {}).get("comparison")
        data = rules.clean_comparison(data)
        rows = _pair(data, "rows_returned")
        if data.get("same_rows") is False or (p.get("state") == "same rows" and p["status"] == "not_shown"):
            line = "Sandbox result mismatch" if data.get("same_rows") is False else "Sandbox could not confirm equivalent results"
            if rows and rows[0] != rows[1]:
                line += f" · Returned rows {rows[0]:,} → {rows[1]:,}"
            return True, line
        if data.get("same_rows") is not True or (rows and (rows[0] == 0 or rows[0] != rows[1])):
            continue
        line = "Sandbox · Same " + (_n(rows[0], "row") if rows else "rows")
        reads = _pair(data, "rows_read")
        if reads:
            line += f" · Rows read {reads[0]:,} → {reads[1]:,}"
        records.append((p["status"] != "shown", line))
    if records and len({line for _, line in records}) == 1:
        return any(alert for alert, _ in records), records[0][1]
    return None


_GAPS = {
    "query": ("query", "queries"), "screen": ("screen", "screens"),
    "model_call": ("model call", "model calls"), "check": ("question", "questions"),
    "loop": ("loop", "loops"), "code": ("code change", "code changes"),
}
_STATES = {
    "same rows": "result equivalence", "reads no more": "rows read", "figures": "load limits",
    "reads no more than it needs": "read volume", rules.TENANT_STATE: "tenant isolation",
    "timeout": "timeouts", "bounded retries": "retry limits", "output size bounded": "output limits",
    "touches only the rows it should": "row selection", "writes once, not per item": "write count",
    "works": "normal case", "empty": "empty state", "long text": "long text", "error": "error state",
    "loading": "loading state", "insert cost": "insert cost",
}


def summarize(doc, *, compact=False):
    """Return safe Markdown lines and counts. Compact mode publishes aggregate labels only."""
    counts, groups, labels = Counter(), Counter(), {}
    attention, verification, details = [], [], []
    comparisons = []
    tenant = 0
    compared = 0
    for item in doc.get("items") or []:
        kind = item.get("kind")
        gaps = []
        for p in item.get("proof") or []:
            key = _category(p)
            counts[key] += 1
            if key == "inspected" and p.get("state") == rules.TENANT_STATE:
                tenant += 1
            if key in ("missing", "not_checked"):
                gaps.append(p.get("state"))
        if compact:
            continue
        if gaps and kind in _GAPS:
            groups[kind] += 1
            labels.setdefault(kind, set()).update(gaps)
        if kind == "query" and item.get("proof"):
            if row := _comparison(item):
                comparisons.append((*row, _location(item)))
                compared += sum(_category(p) == "ran" and p.get("state") in ("same rows", "reads no more")
                                for p in item["proof"])

    # Keep CI counts intact. Missing expectations are coverage context, not a verification result.
    pending = Counter({k: counts[k] for k in ("missing", "not_checked", "claimed")})
    alerts, evidence = rules.review_outcomes(counts - pending, compared=compared, tenant=0 if compact else tenant)
    _, coverage = rules.review_outcomes(pending)
    details.extend(coverage)
    if alerts:
        attention.append(" · ".join(alerts))
    if comparisons:
        comparisons.sort(key=lambda row: (not row[0], not row[1].startswith("Sandbox result mismatch")))
        for i, (alert, line, loc) in enumerate(comparisons):
            if i == 0:
                (attention if alert else verification).append(line + (loc if len(comparisons) > 1 else ""))
            elif i < 4:
                details.append(line + loc)
        if len(comparisons) > 4:
            details.append(_n(len(comparisons) - 4, "additional query comparison") + " omitted.")

    if evidence:
        verification.append(" · ".join(evidence))
    for kind, nouns in _GAPS.items():
        if groups[kind]:
            checks = [name for state, name in _STATES.items() if state in labels[kind]]
            details.append("Unverified across " + _n(groups[kind], *nouns) + (" · " + ", ".join(checks) if checks else ""))
    return dict(attention=attention, verification=verification, details=details, counts=dict(counts))
