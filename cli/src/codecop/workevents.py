"""Compact, attributed work events. Never persist tool arguments, output, logs or prompt text."""
from __future__ import annotations

import json
import re
import time

KINDS = ("suggestion", "setup", "rework", "retry")
REVIEW_SUGGESTIONS = {
    "simplify": "Review code that could be smaller or reused",
    "maintainability": "Review how easy the changed code is to maintain",
    "customer_message": "Check that customer messages explain what happened and what to do",
}
STATUSES = ("open", "applied", "dismissed", "ignored", "resolved", "blocked")
TAG = r"[a-z][a-z0-9_-]{0,39}"
TURN_TYPES = ("initial", "clarification", "correction", "requirement", "testing", "other")
COUNT = {"type": "integer", "minimum": 0, "maximum": 1_000_000}
WORK_TAGS = ("bug_fix", "feature", "testing", "refactor", "documentation", "maintenance", "performance", "setup", "investigation", "review")
FIELDS = {
    "tags": {"type": "array", "items": {"enum": list(WORK_TAGS)}, "maxItems": len(WORK_TAGS),
             "description": "Work types for this session. Use bug_fix for a defect, including one found during feature work."},
    "developer_turns": {**COUNT, "description": "Total human messages in this session, if known. Observed turns take precedence."},
    "tests_added": {**COUNT, "description": "New automated test definitions, excluding runs and edits. Fallback when Git cannot measure."},
    "turns": {"type": "object", "additionalProperties": False, "properties": dict.fromkeys(TURN_TYPES, COUNT),
              "description": "Optional counts by primary intent. Do not include system or worker messages."},
    "events": {"type": "array", "maxItems": 20, "items": {
        "type": "object", "additionalProperties": False, "required": ["kind", "tag", "summary", "status"],
        "properties": {"kind": {"enum": list(KINDS)}, "tag": {"type": "string", "pattern": "^" + TAG + "$"},
                       "attempts": {**COUNT, "minimum": 1}, "summary": {"type": "string", "maxLength": 80}, "status": {"enum": list(STATUSES)}}},
        "description": "Short incident or suggestion summaries. Use an existing kind and tag to update its status. No logs or prompts."},
}


def merge(row, events, *, automatic=False):
    from .worklog import _label
    if not isinstance(events, list) or len(events) > 20:
        raise ValueError("Supply up to 20 tagged work events.")
    by_key = {(e["kind"], e["tag"]): e for e in row.get("events", [])}
    for e in events:
        if (not isinstance(e, dict) or set(e) - {"attempts"} != {"kind", "tag", "summary", "status"}
                or e["kind"] not in KINDS or e["status"] not in STATUSES
                or not isinstance(e["tag"], str) or not re.fullmatch(TAG, e["tag"])):
            raise ValueError("Supply a work event kind, short lowercase tag, summary and status.")
        if type(e.get("attempts", 1)) is not int or not 1 <= e.get("attempts", 1) <= 1_000_000:
            raise ValueError("Supply a positive total attempt count.")
        key = e["kind"], e["tag"]
        old = by_key.get(key)
        if automatic and old:
            if e["kind"] in ("retry", "setup") and old["source"] == "codecop":
                old["attempts"] = min(1_000_000, old.get("attempts", 1) + e.get("attempts", 1))
                old["status"] = "open"
            continue
        if automatic and len(by_key) >= 20:
            continue
        # Preserve CodeCop's original wording. Acceptance is always an agent claim.
        if old and old["source"] == "codecop":
            by_key[key] = {**old, "status": e["status"]}
        else:
            by_key[key] = {**(old or {}), **e, "summary": _label(e["summary"]), "source": "codecop" if automatic else "agent"}
    if len(by_key) > 20:
        raise ValueError("A work session holds at most 20 different event tags.")
    if by_key:
        row["events"] = list(by_key.values())


def event(kind, tag, summary):
    return dict(kind=kind, tag=tag, summary=summary, status="open")


def suggestions(name, result):
    """Allowlisted categories only, independent of the model's or repository's words."""
    data = result.get("structuredContent") or {}
    if not isinstance(data, dict):
        return
    if name in ("what_to_prove", "create_pr", "update_pr"):
        hints = data.get("review_suggestions")
        categories = set()
        if isinstance(hints, list):
            for hint in hints:
                if isinstance(hint, dict) and isinstance(hint.get("category"), str):
                    categories.add(hint["category"])
        if name == "what_to_prove" and data.get("could_be_smaller") and not hints:
            categories.add("simplify")
        for tag, summary in REVIEW_SUGGESTIONS.items():
            if tag in categories:
                yield event("suggestion", tag, summary)
    if name == "what_to_prove":
        if data.get("regression_cases"):
            yield event("suggestion", "regression", "Check a regression scenario from past fixes")
        if data.get("checks"):
            yield event("suggestion", "verification", "Verify changed behavior with evidence")
        if (data.get("questions") or {}).get("rows"):
            yield event("suggestion", "review", "Investigate potential problems on changed lines")
        if (data.get("expected") or {}).get("missing"):
            yield event("suggestion", "expectation", "Confirm missing operating assumptions")
        if data.get("also_worth_a_look"):
            yield event("suggestion", "follow_up", "Review additional change hints")
    if name == "check_query" and data.get("use"):
        yield event("suggestion", "query", "Review a suggested query alternative")
    if name == "context":
        text = "\n".join(c.get("text", "") for c in result.get("content", []))
        if "This went wrong here before:" in text:
            yield event("suggestion", "past_fix", "Review previous fixes in this area")
        if "Offer CodeCop setup once." in text:
            yield event("suggestion", "onboarding", "Complete project discovery")


def observe(server, name, result):
    """Only a session started or explicitly updated on this MCP connection receives tool events."""
    session = getattr(server, "work_session", None)
    if not session:
        return
    if result.get("isError"):
        # Count failed calls by operation. Never inspect errors, SQL or tool arguments.
        if name not in ("check_query", "what_to_prove", "prove", "request_review", "scan", "create_pr", "update_pr"):
            return
        events = [event("retry", name, "Failed CodeCop calls for " + name.replace("_", " "))]
    else:
        events = list(suggestions(name, result))
    if not events:
        return
    from . import onboarding
    repo, key = session
    with onboarding.database() as db:
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute("SELECT data FROM agent_work WHERE repo=? AND id=?", (repo, key)).fetchone()
        if saved:
            row = json.loads(saved[0])
            if row["status"] == "open":
                merge(row, events, automatic=True)
                db.execute("UPDATE agent_work SET data=? WHERE repo=? AND id=?", (json.dumps(row), repo, key))


def setup_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS work_setup (repo TEXT, target TEXT, tag TEXT, at INTEGER, summary TEXT, attempts INTEGER,"
               " PRIMARY KEY(repo,target,tag))")


def setup_issue(root, tag, summary):
    """Only fixed diagnostic labels. Bind to this checkout and team even before the agent starts work."""
    from . import onboarding, onboard_sync
    try:
        team = onboard_sync.connected(root)
        dest = json.dumps([team[k] for k in ("server", "org", "project", "repo")]) if team else ""
        with onboarding.database() as db:
            setup_table(db)
            db.execute("DELETE FROM work_setup WHERE at<?", (int(time.time()) - 86400,))
            db.execute("INSERT INTO work_setup VALUES (?,?,?,?,?,1) ON CONFLICT(repo,target,tag) DO UPDATE SET "
                       "at=excluded.at, attempts=min(attempts+1,1000000)",
                       (str(root.resolve()), dest, tag, int(time.time()), summary))
    except Exception:  # diagnosis must still work with broken configuration or an unwritable state directory
        pass


def collect_setup(db, repo, dest, row, now):
    setup_table(db)
    pending = db.execute("SELECT tag,summary,attempts FROM work_setup WHERE repo=? AND target=? AND at BETWEEN ? AND ? ORDER BY at",
                         (repo, dest, max(row["started"] - 86400, now - 86400), now)).fetchall()
    for tag, summary, attempts in pending:
        merge(row, [dict(event("setup", tag, summary), attempts=attempts)], automatic=True)
        if any(e["kind"] == "setup" and e["tag"] == tag for e in row.get("events", [])):
            db.execute("DELETE FROM work_setup WHERE repo=? AND target=? AND tag=?", (repo, dest, tag))
