"""What a pull-request comment shows, beside cicmd.render (owner rules for a PR check on a large change):

- only items on lines or functions the change touches; "already in the code this change touches" means a problem inside
  a function the change edits, never a finding elsewhere in a file or repository the change did not touch;
- likely-tier issues (likely.json, reviewed twice, not run) on changed code reach the comment, labelled as such;
- leads the reviews disagree on (worth a look) and leads never reviewed (budget) on changed code are counted in the heading
  and in one line, never as findings and never in the gate; "No new findings" is never said over them;
- one row per statement or place: a flag whose finding is also a new finding is not listed twice;
- low-impact items stay in the report: a new finding of low severity that nothing proved, a flag on such a finding, a loop
  flag whose run count is not known. The comment counts what it left out and why;
- one coverage line: changed files the passes read, changed statements measured, and why the rest was not looked at.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

LOW = ("low", "info")
LIKELY_LABEL = "Likely issue: reviewed, not run"


def fold(results: list[dict], flags: list[dict]) -> tuple[list[dict], Counter]:
    """Drop the low-impact rows from `results[*]["new"]` (in place) and from `flags`; returns (flags kept, left out by why).
    Proven findings and correctness bugs always stay."""
    left: Counter = Counter()
    low_ids = set()
    for r in results:
        keep = []
        for f in r["new"]:
            if f.get("proof") != "proven" and str(f.get("severity") or "") in LOW and f.get("harm") != "correctness":
                low_ids.add(f.get("finding"))
                left["low-impact statements"] += 1
                continue
            keep.append(f)
        r["new"] = keep
    listed = {f.get("finding") for r in results for f in r["new"]}
    kept = []
    for x in flags:
        if x.get("finding") in low_ids:
            continue                        # counted once, with its finding
        if x.get("finding") in listed:
            continue                        # the same statement is a row of the new findings: one row
        if x.get("what") == "loop" and not isinstance(x.get("runs"), int):
            left["loops with no known run count"] += 1
            continue
        kept.append(x)
    return kept, left


def touched_already(results: list[dict]) -> list[dict]:
    """The older problems inside functions the change edits; the rest of `already` is not this comment's."""
    return [f for r in results for f in r.get("already") or [] if f.get("in_touched_function")]


def _engine_dirs(scan_dir: Path) -> list[Path]:
    dirs = [scan_dir] + sorted(p for p in Path(scan_dir).iterdir() if p.is_dir()) if Path(scan_dir).is_dir() else []
    return [d for d in dirs if (d / "findings.json").exists() or (d / "hunt.json").exists()]


def likely_rows(scan_dir: Path, lines: dict | None, on_lines, left: Counter | None = None) -> list[dict]:
    """Likely issues on changed code: a lead both reviews called real, a line it cites changed by this change. One the
    hunt itself rated negligible is counted in `left` (the report has it), not listed."""
    if lines is None:
        return []
    out, seen = [], set()
    for d in _engine_dirs(scan_dir):
        try:
            doc = json.loads((d / "likely.json").read_text())
        except (OSError, ValueError):
            continue
        for it in doc.get("items") or []:
            if it.get("verdict") != "likely" or it.get("lead") in seen:
                continue
            cited = [str(c) for c in it.get("cited") or []] or [f"{it.get('file')}:{it.get('line')}"]
            hit = False
            for c in cited:
                file, _, n = c.rpartition(":")
                if n.isdigit() and on_lines(file, int(n), int(n), lines):
                    hit = True
                    break
            if hit and it.get("hunt_rating") == "negligible":
                seen.add(it.get("lead"))
                if left is not None:
                    left["likely issues rated negligible"] += 1
            elif hit:
                seen.add(it.get("lead"))
                out.append({"lead": it.get("lead"), "file": it.get("file") or "", "line": it.get("line") or 0,
                            "title": it.get("title") or "", "scenario": it.get("scenario") or ""})
    return out


def likely_lines(rows: list[dict], cell, code) -> list[str]:
    if not rows:
        return []
    out = ["", f"#### {LIKELY_LABEL} · {len(rows)}", "", "| Lead | Where | What |", "|---|---|---|"]
    for x in rows:
        where = f"{x['file']}:{x['line']}"
        out.append(f"| {cell(x['lead'])} | {code(where)} | {cell(x['title'][:400])} |")
    return out


def _hits(it: dict, lines: dict, on_lines) -> bool:
    cited = [str(c) for c in it.get("cited") or []] or [f"{it.get('file')}:{it.get('line')}"]
    for c in cited:
        file, _, n = c.rpartition(":")
        if n.isdigit() and on_lines(file, int(n), int(n), lines):
            return True
    return False


def _tier_rows(scan_dir: Path, lines: dict | None, on_lines, key: str, keep) -> list[dict]:
    if lines is None:
        return []
    out, seen = [], set()
    for d in _engine_dirs(scan_dir):
        try:
            doc = json.loads((d / "likely.json").read_text())
        except (OSError, ValueError):
            continue
        for it in doc.get(key) or []:
            if keep(it) and it.get("lead") not in seen and _hits(it, lines, on_lines):
                seen.add(it.get("lead"))
                out.append({"lead": it.get("lead"), "file": it.get("file") or "", "line": it.get("line") or 0,
                            "title": it.get("title") or "", "also": it.get("also") or [], "why": it.get("why") or "",
                            "reviews": [{k: r.get(k) for k in ("role", "real", "worth", "documented", "reason", "evidence")}
                                        for r in it.get("reviews") or []]})
    return out


def look_rows(scan_dir: Path, lines: dict | None, on_lines) -> list[dict]:
    """Worth a look on changed code: leads the hunt and the confirming review call worth doing and the sceptic does not."""
    return _tier_rows(scan_dir, lines, on_lines, "look", lambda it: it.get("verdict") == "worth_a_look")


def unreviewed_rows(scan_dir: Path, lines: dict | None, on_lines) -> list[dict]:
    """Leads on changed code that no review settled (no money left, or not asked)."""
    return _tier_rows(scan_dir, lines, on_lines, "held", lambda it: it.get("verdict") == "not_reviewed")


def head_with(head: str, look: list[dict], unreviewed: int) -> str:
    """The heading with the worth-a-look and not-reviewed counts: never "No new findings" over either."""
    bits = ([f"{len(look)} worth a look"] if look else []) + ([f"{unreviewed} not reviewed"] if unreviewed else [])
    if not bits:
        return head
    word = " · ".join(bits)
    return head.replace("No new findings", word) if head.endswith("No new findings") else f"{head} · {word}"


def look_line(look: list[dict], unreviewed: list[dict]) -> str:
    """One short line; the reasons are on the console and in the report."""
    bits = []
    if look:
        bits.append(f"{len(look)} worth a look (two reviews disagree on worth: " + ", ".join(str(x["lead"]) for x in look[:5]) + ")")
    if unreviewed:
        bits.append(f"{len(unreviewed)} lead{'s' if len(unreviewed) != 1 else ''} not reviewed: budget")
    return ("Leads, not findings: " + " · ".join(bits) + " · [view](codecop:change#leads)") if bits else ""


def coverage(scan_dir: Path, lines: dict | None, scope: dict | None) -> dict | None:
    """{files_changed, files_read, sites, measured, not_read}: what of the change the scan looked at."""
    if lines is None:
        return None
    changed = set(lines)
    read: set = set()
    not_read = []
    for d in _engine_dirs(scan_dir):
        for name in ("hunt.json", "hunt_general.json", "hunt_checklist.json"):
            try:
                doc = json.loads((d / name).read_text())
            except (OSError, ValueError):
                continue
            read |= set((doc.get("deps") or {}).get("files") or []) | set(doc.get("read_files") or [])
            if doc.get("skipped"):
                not_read.append(str(doc.get("skipped")))
    ids = set((scope or {}).get("site_ids") or [])
    measured = set()
    for d in _engine_dirs(scan_dir):
        try:
            fs = json.loads((d / "findings.json").read_text()).get("findings") or []
        except (OSError, ValueError):
            continue
        for f in fs:
            ev = (f.get("outcome") or {}).get("evidence") or {}
            if f.get("id") in ids and (f.get("proof") or ev.get("read_rows") is not None or ev.get("duration_ms") is not None):
                measured.add(f.get("id"))
    return {"files_changed": len(changed), "files_read": len(changed & read), "sites": len(ids), "measured": len(measured)}


def coverage_text(cov: dict | None, budget_short: bool) -> str:
    if not cov:
        return ""
    bits = [f"read {cov['files_read']:,} of {cov['files_changed']:,} changed files"]
    if cov["sites"]:
        bits.append(f"{cov['measured']:,} of {cov['sites']:,} statements in scope measured")
    rest = cov["files_read"] < cov["files_changed"] or cov["measured"] < cov["sites"]
    return "Coverage: " + "; ".join(bits) + (f"; not looked at: {'budget' if budget_short else 'out of the passes reach'}" if rest else "") + "."


def mostly_unread(cov: dict | None) -> bool:
    return bool(cov) and cov["files_changed"] > 0 and cov["files_read"] * 2 < cov["files_changed"]


def budget_line(runs: list[dict]) -> str:
    """The pull request's budget, when it scaled with the change (prbudget.py, findings.json agent_budget.pr_budget): which
    budget was chosen and why, and how much of the change's reading it fitted when that was not all of it."""
    for r in runs:
        pb = ((r.get("findings") or {}).get("agent_budget") or {}).get("pr_budget")
        if not isinstance(pb, dict) or not pb.get("why"):
            continue
        reads = pb.get("reads") or {}
        whole, fit = float(reads.get("all_usd") or 0.0), float(reads.get("fit_usd") or 0.0)
        tail = f"; the plan fitted about {fit / whole:.0%} of the change's reading" if whole and fit + 1e-9 < whole else ""
        return f"Pull-request budget ${float(pb.get('budget_usd') or 0):,.2f}: {pb['why']}{tail} (est.)."
    return ""


def incomplete(runs: list[dict], scan_dir: Path) -> list[dict]:
    """The steps of the scan that could not finish (crashlog's incomplete.json, the scan's own and each engine's): a check
    whose step stopped (a full disk, a crash) must say so, not read as a clean result."""
    from . import crashlog
    seen, out = set(), []
    for d in dict.fromkeys([Path(scan_dir), *(Path(r["dir"]) for r in runs if r.get("dir"))]):
        for item in crashlog.load(d):
            key = (str(item.get("step") or ""), str(item.get("reason") or ""))
            if key[0] and key not in seen:
                seen.add(key)
                out.append({"step": key[0], "reason": key[1][:200], **({"engine": d.name} if d != Path(scan_dir) else {})})
    return out


def incomplete_line(items: list[dict]) -> str:
    """One line for the comment when a step could not finish: what may be missing from it, and the first reason."""
    if not items:
        return ""
    first = items[0]
    more = f" and {len(items) - 1} more" if len(items) > 1 else ""
    return (f"**Not complete:** {len(items)} step{'s' if len(items) != 1 else ''} of the scan could not finish "
            f"({first['step']}: {first['reason']}{more}). What {'they' if len(items) != 1 else 'it'} would have found is "
            f"missing from this comment.")
