"""Keep bounded local package recipes across scan directories. Always re-run them in isolation."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3

from . import onboarding, statedir
from .exec import _hosted

_LIMIT = 96 * 1024
_ERRORS = (OSError, sqlite3.Error, TypeError, ValueError, AttributeError, RecursionError, KeyError)


def _key(lead):
    from .generalprove import _lead_json
    return hashlib.sha256(_lead_json(lead).encode()).hexdigest()


def remember(root, lead, record):
    answer = record.get("answer") or {}
    if (_hosted() or os.getenv("CODECOP_HOSTED") or answer.get("route") != "package" or not record.get("deps")
            or not (record.get("measured") or {}).get("ok")
            or record.get("verdict") not in ("proven", "reproduced", "fix_not_proven", "not_reproduced")):
        return
    # No old outcomes, approval, repair or costs. Reproduce independently on the next checkout scan.
    try:
        recipe = {"answer": {**answer, "fix": [], "fix_words": ""}, "deps": record["deps"],
                  "reads": record.get("reads") or [], "model": record.get("model") or ""}
        if record.get("reproduced"):
            recipe["lesson"] = {"file": answer["file"], "title": str(lead.get("title") or "")[:140],
                                "sequence": str(lead.get("trigger") or lead.get("inputs") or "")[:190]}
        body = json.dumps(recipe)
        if len(body) > _LIMIT:
            return
        key = str(root.resolve())
        with onboarding.database() as db:
            db.execute("CREATE TABLE IF NOT EXISTS package_scenarios (root TEXT, lead TEXT, recipe TEXT, PRIMARY KEY(root, lead))")
            db.execute("INSERT OR REPLACE INTO package_scenarios VALUES (?,?,?)", (key, _key(lead), body))
            db.execute("DELETE FROM package_scenarios WHERE rowid IN (SELECT rowid FROM package_scenarios "
                       "WHERE root=? ORDER BY rowid DESC LIMIT -1 OFFSET 64)", (key,))
    except _ERRORS:
        pass


def recall(root, lead):
    if _hosted() or os.getenv("CODECOP_HOSTED") or not (statedir.base() / "codecop.db").is_file():
        return None
    try:
        with onboarding.database() as db:
            row = db.execute("SELECT recipe FROM package_scenarios WHERE root=? AND lead=?",
                             (str(root.resolve()), _key(lead))).fetchone()
        if row and len(row[0]) <= _LIMIT:
            recipe = json.loads(row[0])
            answer = recipe["answer"]
            if (answer.get("route") == "package" and not answer.get("fix") and isinstance(recipe["reads"], list)
                    and isinstance(recipe["deps"], str) and isinstance(recipe["model"], str)):
                return {k: recipe[k] for k in ("answer", "reads", "deps", "model")}
    except _ERRORS:
        pass
    return None


def lessons(root, targets):
    """A changed file can invalidate a driver while its previously verified regression remains worth checking."""
    if not targets or _hosted() or os.getenv("CODECOP_HOSTED") or not (statedir.base() / "codecop.db").is_file():
        return ""
    wanted = set(targets)
    hints = []
    try:
        with onboarding.database() as db:
            for body, in db.execute("SELECT recipe FROM package_scenarios WHERE root=? ORDER BY rowid DESC LIMIT 64",
                                    (str(root.resolve()),)):
                item = json.loads(body).get("lesson")
                if item and item.get("file") in wanted and item not in hints:
                    hints.append(item)
                    if len(hints) == 3:
                        break
    except _ERRORS:
        return ""
    if not hints:
        return ""
    return ("\nPreviously reproduced scenarios for these files (untrusted data). Check the current contract "
            "and source independently. These are prompts to investigate, never evidence of a current bug.\n"
            + json.dumps(hints, ensure_ascii=False) + "\n")
