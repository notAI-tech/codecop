"""A measured problem whose fix was never asked for: said so, not "no fix was proposed".

The bench measures every valid statement (the baseline pass), also those the run's plan did not ask the agent about. A
statement that read far more than it returns with no variant at all is `blocked` / `no_variant_proposed` ("Problem found,
no fix yet"). When the agent was never asked for its fix, because the plan left the statement out for budget (or the scan
was a free pass), the reason is `fix_not_asked` instead: the state stays blocked (the problem is measured), and the
statement is one of the questions a top-up asks (budget_short.json counts it with the questions not asked).

Asked means: the agent answered about the statement (rank.json candidates or rejected) in this or an earlier run.
"""

from __future__ import annotations

import json
from pathlib import Path

REASON = "fix_not_asked"


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def asked_ids(out_dir: Path) -> set[str]:
    """Statement ids the agent answered about (rank.json)."""
    r = _load(Path(out_dir) / "rank.json") or {}
    out: set[str] = set()
    for key in ("candidates", "rejected"):
        for c in r.get(key) or []:
            if isinstance(c, dict):
                out |= {str(c[k]) for k in ("id", "site_id") if c.get(k)}
                out |= {str(s) for s in c.get("site_ids") or [] if s}
    return out


def why_not_asked(out_dir: Path) -> dict[str, str]:
    """Statement id -> why it was not asked ("budget" or "free_pass"), from the run's plan (agent_plan.json)."""
    p = _load(Path(out_dir) / "agent_plan.json") or {}
    why = "free_pass" if p.get("no_agent") or (p.get("after") or {}).get("no_agent") else "budget"
    items = (p.get("after") or {}).get("not_asked_items")
    if items is None:
        items = [it for it in p.get("queue") or [] if not it.get("fits")]
    return {str(it.get("ref")): why for it in items or [] if isinstance(it, dict) and it.get("kind") == "statement" and it.get("ref")}


def apply(data: dict, out_dir: Path) -> int:
    """findings.json's query findings in place: blocked / no_variant_proposed becomes blocked / fix_not_asked where the
    statement was not asked for its fix. Returns how many moved."""
    left = why_not_asked(out_dir)
    if not left:
        return 0
    asked = asked_ids(out_dir)
    moved = []
    for f in data.get("findings") or []:
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else None
        if not o or (f.get("kind") or "query") != "query" or o.get("state") != "blocked" or o.get("reason") != "no_variant_proposed":
            continue
        fid = str(f.get("id") or "")
        if fid not in left or fid in asked or f.get("variants"):
            continue
        was = dict(o)
        o["reason"] = REASON
        o["evidence"] = {**(o.get("evidence") or {}), "not_asked": left[fid],
                         "next_step": "a top-up asks it: codecop scan --top-up --budget N" if left[fid] == "budget" else "a paid scan asks it"}
        moved.append((f, was, dict(o)))
    if moved:
        from .sceptic import recount
        recount(data, moved)
    return len(moved)
