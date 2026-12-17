"""Local knowledge shared by scans, the terminal and coding agents on one machine."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

from . import statedir


# Explicit MCP local writes stay here on subsequent syncs too.
local_only = ContextVar("local_note_only", default=False)


class LocalNotes:
    def __init__(self, root: Path, *, personal: bool = False):
        from . import onboarding
        info = {} if personal else onboarding.state(root)
        self.team = {} if info.get("local") else info.get("team") or {}
        if info.get("sharing"):
            from . import teamsync
            prefs = teamsync.active(root, "learnings")
            self.team = teamsync.notes_team(prefs) if prefs else {}
        # Keep team data out of the pool offered when the user connects to a different organisation.
        self.repo = str(root.resolve())
        if self.team:
            self.repo = json.dumps([self.repo, self.team], sort_keys=True)
        self.path = statedir.base() / "codecop.db"
        self._seen: dict[str, str] = {}

    def load(self) -> dict[str, dict]:
        self._seen = {}
        if self.path.exists():
            with closing(sqlite3.connect(self.path)) as db:
                # Another feature may have created the database before the first note.
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learnings'").fetchone():
                    self._seen = dict(db.execute("SELECT id, doc FROM learnings WHERE repo=? ORDER BY rowid", (self.repo,)))
        return {eid: json.loads(doc) for eid, doc in self._seen.items()}

    def snapshot(self) -> tuple[dict[str, dict], dict[str, str]]:
        """A concurrent sync must never pair old text with a newly advanced revision."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS note_sync_revisions (
                repo TEXT, id TEXT, revision TEXT, PRIMARY KEY (repo, id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS learnings (
                repo TEXT NOT NULL, id TEXT NOT NULL, doc TEXT NOT NULL, PRIMARY KEY (repo, id))""")
            db.execute("BEGIN")
            self._seen = dict(db.execute("SELECT id,doc FROM learnings WHERE repo=?", (self.repo,)))
            bases = dict(db.execute("SELECT id,revision FROM note_sync_revisions WHERE repo=?", (self.repo,)))
            return {eid: json.loads(doc) for eid, doc in self._seen.items()}, bases

    def save(self, entry: dict, *, base: str | None = None) -> bool:
        """Compare the last read version in the same statement as the write, even for same-second edits."""
        eid = entry["id"]
        doc = json.dumps(entry, ensure_ascii=False)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS learnings (
                repo TEXT NOT NULL, id TEXT NOT NULL, doc TEXT NOT NULL, PRIMARY KEY (repo, id))""")
            if eid in self._seen:
                changed = db.execute("UPDATE learnings SET doc=? WHERE repo=? AND id=? AND doc=?",
                                     (doc, self.repo, eid, self._seen[eid]))
            else:
                changed = db.execute("INSERT INTO learnings(repo,id,doc) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                                     (self.repo, eid, doc))
            if not changed.rowcount:
                return False
            if local_only.get():
                db.execute("""CREATE TABLE IF NOT EXISTS note_sync_revisions (
                    repo TEXT, id TEXT, revision TEXT, PRIMARY KEY (repo, id))""")
                base = "local"
            if base is not None:
                db.execute("INSERT OR REPLACE INTO note_sync_revisions VALUES (?,?,?)", (self.repo, eid, base))
        self._seen[eid] = doc
        return True
