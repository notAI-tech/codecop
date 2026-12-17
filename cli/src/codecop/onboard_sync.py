"""Synchronise a checkout's knowledge. The SQLite documents are the durable outbox.

Each document has the hash of the console revision it came from. A local change does
not advance that hash until the console acknowledges the write.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from . import client, learnings, onboarding
from .localnotes import LocalNotes


def connected(root: Path, remote=None) -> dict:
    """Check the current credentials and origin before accessing any saved destination."""
    from .proofs.push import team_remote_name
    info = onboarding.state(root)
    team = info.get("team") or {}
    if info.get("local") or not team or team.get("server") != client.server_url(None):
        return {}
    if remote is not None and any(getattr(remote, key, None) not in (None, "", team.get(key))
                                  for key in ("server", "org", "project")):
        return {}
    if not team.get("org") or team["org"] != client.org_setting(client.load_settings()):
        return {}
    if not team.get("repo") or team_remote_name(root).lower() != team["repo"].lower():
        return {}
    return team if client.load_token(team["server"]) else {}


def knowledge_team(root, remote=None):
    from . import teamsync
    if onboarding.state(root).get("sharing"):
        prefs = teamsync.active(root, "learnings", remote)
        return teamsync.notes_team(prefs) if prefs else {}
    return connected(root, remote) if remote is not None else connected(root)


def _facts(note: dict):
    """Semantic keys for conflict detection. The console assigns authenticated authors."""
    value = note.get("value") or {}
    about = note.get("about") or []
    if note.get("kind") == "decision" and note.get("title") == "Product" and "area:project" in about:
        yield "product", note.get("text")
    if note.get("kind") != "expect":
        return
    if "rows" in value:
        for item in about:
            if item.startswith("table:"):
                yield "rows:" + item[6:].lower(), value["rows"]
    scope = value.get("scope") or {}
    if scope.get("table"):
        yield "scope:" + scope["table"].lower(), (scope.get("column"), scope.get("via"), scope.get("shared"))


def _confirmed(e):
    return e["basis"] in ("user", "production") or ((e.get("value") or {}).get("scope") or {}).get("source") == "user"


def _shareable(e):
    # A schema source may contain an absolute filesystem path or private checkout name.
    return not (e["title"] == "Schema source" or (e.get("source") or {}).get("ask", "").startswith("schema-"))


def _keyed(entries):
    keyed = {}
    for note in entries:
        if note["status"] == "active" and _confirmed(note):
            for key, value in _facts(note):
                if key not in keyed or note["updated"] > keyed[key][0]["updated"]:
                    keyed[key] = note, value
    return keyed


def _history(root, notes):
    previous, revisions = LocalNotes(root, personal=True).snapshot()
    return [n for k, n in previous.items() if k not in notes and revisions.get(k) != "local"
            and n["status"] == "active" and _shareable(n)]


def _body(note, before):
    by = note["by"].split(":", 1)[-1].split("@", 1)[0]
    body = {"entry": learnings.to_doc(note, 1), "base_hash": before, "client": by}
    body["entry"].pop("history")
    return body


def preview_history(root, team):
    local = LocalNotes(root)
    existing = local.load() if team and local.team == team else {}
    return [_body(note, "") for note in _history(root, existing)]


def _reconcile(root, team, confirm, upload, resolve):
    from .assist import config_of
    config = config_of(root)
    if isinstance(config.get("push"), dict) and config["push"].get("learnings") is False:
        upload = False
        confirm = None
    store = learnings.Store(root, None)
    local = store.local
    if not local or local.team != team or not store.settings["enabled"]:
        return ""
    notes, bases = local.snapshot()
    if confirm:
        candidates = _history(root, notes)
        if candidates and confirm(f"Share {len(candidates)} existing local notes and answers with "
                                  f"{team['org']}/{team['project']} on {team['server']}?"):
            for note in candidates:
                if local.save(note):
                    notes[note["id"]] = note

    server, org, project = (team[k] for k in ("server", "org", "project"))
    path = f"/api/v1/orgs/{quote(org, safe='')}/projects/{quote(project, safe='')}/learnings"
    token = client.load_token(server)
    if not token:
        return "Signed out. Using saved knowledge."
    api = client.Client(server, token)
    data = api.request("GET", path + "?status=all", timeout=4)["data"]
    remote = {}
    for raw in data:
        entry = learnings.entry_from_doc(raw, store.settings)
        if entry:
            remote[entry["id"]] = entry
    conflicts, sent, refused = [], 0, []
    team_values = _keyed(remote.values())
    for eid in sorted(set(notes) | set(remote)):
        note, current = notes.get(eid), remote.get(eid)
        before = bases.get(eid, "")
        if before == "local":
            continue
        here = learnings.content_hash(note) if note else ""
        there = learnings.content_hash(current) if current else ""
        if here == there == before and (not current or note["by"] == current["by"]):
            continue
        if current and (not note or here in (before, there) or (not _confirmed(note) and _confirmed(current))):
            # A replay can arrive after the server committed but the connection dropped.
            if note:
                current["history"] = note.get("history", [])
                if here != there:
                    current["history"] = [*current["history"], dict(at=current["updated"][:10], by=current["by"],
                        action="edited", why="Team revision", was={"text": note["text"]})][-20:]
            if not local.save(current, base=there):
                conflicts.append(eid)
            continue
        if not upload or not note or not _shareable(note):
            continue
        duplicate = False
        if not before and note["status"] == "active" and not current:
            for key, value in _facts(note):
                if key not in team_values:
                    continue
                other, confirmed = team_values[key]
                if confirmed == value or not _confirmed(note) or (resolve and resolve(key, note, other)):
                    # Keep the personal revision in history. Only the canonical team ID is active.
                    if not local.save(dict(note, status="retired", superseded_by=other["id"]), base="local"):
                        conflicts.append(eid)
                else:
                    conflicts.append(f"{key} ({eid} vs {other['id']})")
                duplicate = True
                break
        if duplicate:
            continue
        if before != there:
            if current and resolve and resolve(eid, note, current) and local.save(current, base=there):
                continue
            conflicts.append(eid)
            continue
        if knowledge_team(root) != team:
            return "Team changed. Pending notes kept locally."
        endpoint = path + "/sync"
        if "checkout" in team:
            endpoint += "?project_id=" + str(team["project_id"])
        try:
            raw = api.request("POST", endpoint, _body(note, before), timeout=5)
        except client.ApiError as exc:
            if exc.status == 409:
                conflicts.append(eid)
            elif exc.status == 422:
                refused.append(eid)
            else:
                raise
            continue
        saved = learnings.entry_from_doc(raw, store.settings)
        if not saved or saved["id"] != eid:
            raise ValueError("Unknown revision")
        saved["history"] = note["history"]
        if not local.save(saved, base=learnings.content_hash(saved)):
            conflicts.append(eid)
            continue
        sent += 1
        remote[eid] = saved
    facts = {k: dict(value=v, by=e["by"], updated=e["updated"]) for k, (e, v) in _keyed(remote.values()).items()}
    onboarding.update(root, cache={"team": team, "facts": facts, "conflicts": conflicts})
    summary = f"{len(facts)} confirmed team answers available. Shared {sent} changes."
    if conflicts:
        summary += " Conflicting answers kept separate: " + ", ".join(conflicts[:8]) + ". Run codecop learn sync --resolve."
    if refused:
        summary += " Console refused " + ", ".join(refused[:8]) + ". Kept locally."
    return summary


def sync(root, team, confirm=None, *, upload=True, resolve=None):
    """Personal notes require explicit confirmation before entering the team namespace."""
    try:
        if not team or knowledge_team(root) != team:
            return ""
        return _reconcile(root, team, confirm, upload, resolve)
    except (client.ApiError, KeyError, ValueError, TypeError, AttributeError, OSError, sqlite3.Error):
        return "Team knowledge unavailable. Changes kept locally. Retry with codecop learn sync."


def refresh(root, team):
    return sync(root, team, upload=False)
