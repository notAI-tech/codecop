"""Local lifecycle events. Only hashed identifiers, provider, model ID, event kind and time reach disk.

Use a separate journal so finishing a report can read events inside a codecop.db write transaction.
No network or client calls. Hook registration is in the plugins and skillcli.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import statedir
from .workrollup import GAP_FIELDS, INTERRUPTION, MODEL_PATTERN

EVENTS = ("UserPromptSubmit", "Stop")
CLAUDE_MODEL_EVENTS = ("SessionStart", "PostModelSwitch")
RETENTION = 7 * 86400
MAX_TURN = 3600  # a missing Stop must not keep a checkout active overnight


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _root(path):
    path = Path(path).resolve()
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), None)


def _enabled():
    return not os.environ.get("CODECOP_HOSTED") and os.getenv("CODECOP_ACTIVITY", "").lower() not in ("0", "off", "false")


def valid_model(value):
    from .learnings import refuse_reason
    return isinstance(value, str) and re.fullmatch(MODEL_PATTERN, value) is not None and not refuse_reason(value)


def record(event, now):
    if not _enabled() or not isinstance(event, dict) or event.get("agent_id"):
        return
    kind = event.get("hook_event_name")
    session, turn = event.get("session_id"), event.get("turn_id")
    if (kind not in EVENTS + CLAUDE_MODEL_EVENTS or not isinstance(session, str) or not session
            or not isinstance(event.get("cwd"), str) or not Path(event["cwd"]).is_absolute()):
        return
    root = _root(event["cwd"])
    if not root:
        return
    # Codex documents a turn ID for both events. Claude Code can send
    # scheduled and agent-generated prompts with no human-source indicator.
    provider = "codex" if isinstance(turn, str) and turn else "claude"
    key = _hash(turn) if provider == "codex" else ""
    model = event.get("to_model" if kind == "PostModelSwitch" else "model")
    base = statedir.base()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(base / "activity.db", timeout=0.3)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS events (repo TEXT, provider TEXT, session TEXT, turn TEXT, kind TEXT, at INTEGER)")
        db.execute("CREATE INDEX IF NOT EXISTS activity_repo ON events(repo, provider, at)")
        db.execute("DELETE FROM events WHERE at < ?", (now - RETENTION,))
        identity = (_hash(str(root)), provider, _hash(session))
        # Claude sends the model separately from its prompt events. Keep only
        # the latest ID for this conversation, scoped to the checkout.
        db.execute("CREATE TABLE IF NOT EXISTS session_models (repo TEXT, provider TEXT, session TEXT, "
                   "model TEXT, at INTEGER, PRIMARY KEY(repo, provider, session))")
        db.execute("DELETE FROM session_models WHERE at < ?", (now - RETENTION,))
        if model is not None or kind in CLAUDE_MODEL_EVENTS:
            db.execute("INSERT INTO session_models VALUES (?,?,?,?,?) ON CONFLICT(repo, provider, session) "
                       "DO UPDATE SET model=excluded.model, at=excluded.at WHERE excluded.at>=session_models.at",
                       (*identity, model if valid_model(model) else None, now))
        if kind in CLAUDE_MODEL_EVENTS:
            return
        values = (*identity, key, kind)
        # Plugins and manually installed hooks can both fire on one event.
        if db.execute("SELECT 1 FROM events WHERE repo=? AND provider=? AND session=? AND turn=? AND kind=? AND at>=?",
                      (*values, now - (RETENTION if key else 1))).fetchone():
            return
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (*values, now))


def main():
    """Silent, fail-open command hook. Never emit submitted content or errors to the host."""
    try:
        record(json.loads(sys.stdin.buffer.read(2**20)), int(time.time()))
    except Exception:
        pass


def metrics(root: Path, started: int, updated: int, agent: str) -> dict:
    """Clip prompt-to-stop intervals to this work window. Skip overlapping conversations.

    Reports usually close during a turn, before Stop. The open tail ends at report time.
    Only a Stop followed by another submission in this session can establish a gap.
    A long or abandoned turn makes active time and pauses unknown.
    """
    path = statedir.base() / "activity.db"
    provider = "codex" if "codex" in agent.lower() else "claude" if "claude" in agent.lower() else None
    if not provider or not _enabled() or not path.is_file() or not 0 <= updated - started < RETENTION - MAX_TURN:
        return {}
    try:
        repo = _root(root)
        if repo is None:
            return {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
            repo_id = _hash(str(repo))
            events = db.execute("SELECT session, turn, kind, at FROM events WHERE repo=? AND provider=? "
                                "AND at BETWEEN ? AND ? ORDER BY at, rowid LIMIT 10001",
                                (repo_id, provider, started - MAX_TURN, updated)).fetchall()
            models = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_models'").fetchone():
                models = dict(db.execute("SELECT session, model FROM session_models WHERE repo=? AND provider=? "
                                         "AND at BETWEEN ? AND ?", (repo_id, provider, updated - RETENTION, updated)))
    except (sqlite3.Error, ValueError, OSError, RuntimeError):
        return {}
    if len(events) > 10000:
        return {}
    pending, intervals = {}, []
    complete = True
    for session, turn, kind, at in events:
        key = (session, turn)
        if kind == "UserPromptSubmit":
            # Without a turn ID, a second start may be a missing Stop. Do not
            # silently bridge idle time between two unrelated requests.
            if key in pending:
                complete = False
            pending.setdefault(key, at)
        elif key in pending:
            begin = pending.pop(key)
            if at > started or begin == started:
                intervals.append((session, begin, at))
        elif at > started:
            return {}  # missing prompt
    intervals.extend((session, begin, updated) for (session, _), begin in pending.items())
    if len({s for s, _, _ in intervals}) != 1 or min(a for _, a, _ in intervals) > started:
        return {}
    result = {}
    model = models.get(intervals[0][0])
    if model and valid_model(model):
        result["model"] = model
    if provider == "codex":
        result["developer_turns"] = len(intervals)
    # Only the latest turn can safely be treated as the still-open tail.
    # An older unmatched submit may have lost its Stop before the next turn.
    open_tail = not pending or (len(pending) == 1 and next(iter(pending.values())) == max(a for _, a, _ in intervals))
    if complete and open_tail and all(b - a <= MAX_TURN for _, a, b in intervals):
        total, end = 0, started
        gaps = dict.fromkeys(GAP_FIELDS, 0)
        for _, a, b in sorted(intervals):
            # Sweep the union of turns. Only the end of the last active
            # interval can start a pause, even if several turns overlap.
            gap = a - end
            if gap >= INTERRUPTION:
                gaps["interruption_seconds"] += gap
                gaps["interruption_count"] += 1
            elif gap > 0:
                gaps["pause_seconds"] += gap
                gaps["pause_count"] += 1
                gaps["longest_pause_seconds"] = max(gaps["longest_pause_seconds"], gap)
            total += max(0, b - max(a, end))
            end = max(end, b)
        result.update(active_seconds=total, **gaps)
    if "active_seconds" in result or "developer_turns" in result:
        result["activity_basis"] = "hooks"
    return result
