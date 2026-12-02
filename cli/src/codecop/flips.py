"""A verdict that flips between identical scans ends in the cautious state.

Two scans of the same code on the same saved test data (every table the statement reads reused from the saved copy: the
same load key, so the same rows, the same data clock) measure the same rows and pages, but a verdict that also rests on
time (a variant slower by a few microseconds, an insert cost at the edge of its limit, a negligible saving) can come out
a win in one scan and not in the next. Such a win is not shown as one: when the previous scan of this out dir judged the
same statement (same id, same statement text, same fix) on the same data and did not call it a win, this scan keeps that
outcome and says so (`evidence.flipped`). A later scan does the same, so the verdict stays the cautious one until the
statement, the fix or the data changes; then it is judged afresh.

The previous scan's findings.json is kept as findings.previous.json when a scan starts (`keep_previous`).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

PREVIOUS = "findings.previous.json"
WIN = "fixed"


def keep_previous(out_dir: Path) -> None:
    """A new scan starts in this out dir: the last scan's findings become the previous ones (a `--continue` keeps them)."""
    src = Path(out_dir) / "findings.json"
    if src.exists():
        try:
            shutil.copy2(src, Path(out_dir) / PREVIOUS)
        except OSError:
            pass


def load_previous(out_dir: Path) -> dict | None:
    p = Path(out_dir) / PREVIOUS
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except (OSError, ValueError):
        return None


def same_data_tables(bench: dict | None) -> set[str]:
    """Tables every load of this run took from the saved test data (reused_from_saved), short lower-case names."""
    seen: dict[str, bool] = {}
    for sc in (bench or {}).get("scales") or []:
        for t in sc.get("tables") or []:
            name = str(t.get("name") or "").replace('"', "").split(".")[-1].lower()
            if name:
                seen[name] = seen.get(name, True) and bool(t.get("reused_from_saved"))
    return {n for n, ok in seen.items() if ok}


def _tables(f: dict) -> set[str]:
    return {str(t).replace('"', "").replace("`", "").split(".")[-1].lower() for t in f.get("tables") or [] if t}


def _fix(f: dict) -> list:
    return sorted(str(v.get("sql") or v.get("change") or "") for v in f.get("variants") or [] if v.get("verdict") == "win")


def cautious(findings: list[dict], previous: dict | None, bench: dict | None) -> int:
    """In place: each statement finding this run calls a win that the previous scan, on the same data, did not. Returns how
    many were kept at the previous outcome."""
    if not previous:
        return 0
    same = same_data_tables(bench)
    before = {(p.get("finding"), p.get("baseline_sql")): p for p in previous.get("findings") or [] if p.get("finding")}
    kept = 0
    for f in findings:
        o = f.get("outcome") or {}
        if o.get("state") != WIN or not f.get("tables") or not _tables(f) <= same:
            continue
        p = before.get((f.get("finding"), f.get("baseline_sql")))
        po = (p or {}).get("outcome") or {}
        if not p or po.get("state") not in ("blocked", "nothing_to_gain") or po.get("from") != "sandbox" or _fix(p) != _fix(f):
            continue
        evidence = {**(po.get("evidence") or {}),
                    "flipped": {"this_scan": {"state": o.get("state"), "reason": o.get("reason")},
                                "kept": {"state": po.get("state"), "reason": po.get("reason")},
                                "why": "the previous scan judged the same statement and fix on the same saved data otherwise: "
                                       "a verdict that moves between identical scans is not shown as a win"}}
        f["outcome"] = {**po, "evidence": evidence}
        if p.get("status"):
            f["status"] = p["status"]
        kept += 1
    return kept
