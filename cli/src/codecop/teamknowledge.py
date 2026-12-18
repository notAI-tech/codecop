"""Read recent team PR observations for context only. No local cache or evidence writes."""
from http.client import HTTPException
import sqlite3
import time
from urllib.parse import quote, urlencode

from . import client, mcpremote, onboard_sync, teamsync
from .archmap import behavior, change, knowledge
from .learnings import clean_text
from .proofs.change import ChangeError, git


def _connected(root, remote):
    from .cli import load_config

    saved = teamsync.active(root, "testing", None if remote is True else remote)
    if not saved or mcpremote.settings_of(load_config(root)).get("remote") is not True:
        return None
    team = onboard_sync.connected(root, None if remote is True else remote)
    if not team or any(team[k] != saved[k] for k in ("org", "server", "project")):
        return None
    repo = getattr(remote, "repo_name", None)
    return team if not repo or repo.lower() == team["repo"].lower() else None


def _matches(doc, team):
    return (doc["repo"]["full_name"].lower() == team["repo"].lower()
            and doc["project"] == team["project"] and type(doc["id"]) is int and doc["id"] > 0)


def _eligible(root, ch, scope, paths):
    base, head = ch.get("base"), ch.get("head")
    if (not isinstance(base, str) or not isinstance(head, str)
            or ch.get("dirty") is not False or type(ch.get("pr_number")) is not int or ch["pr_number"] < 1
            or not knowledge._SHA.fullmatch(base) or not knowledge._SHA.fullmatch(head) or base == head):
        return False
    # Proof state says nothing about merging. Require actual ancestry on both
    # sides of the requested comparison, even if another branch has identical files.
    for older, newer in ((base, head), (head, scope["base_sha"]), (head, scope["head"])):
        if git(root, "merge-base", older, newer, ok=True).strip() != older:
            return False
    return bool(git(root, "--literal-pathspecs", "diff", "--name-only", "--no-renames", "--no-ext-diff",
                    "--no-textconv", base, head, "--", *paths))


def _observations(root, doc, scope, paths):
    ch = doc["change"]
    base, head = ch["base"], ch["head"]
    notes, files = [], set()
    for raw in doc.get("behavior", [])[:50]:
        try:
            row = behavior._payload(raw)
        except (ValueError, TypeError, AttributeError):
            continue
        if not knowledge._matches(row, paths):
            continue
        files.update(knowledge._files(row))
        notes.append(row)
    if not notes:
        return
    original = knowledge._blobs(root, head, files)
    current = knowledge._blobs(root, scope["head"], files)
    target = knowledge._blobs(root, scope["base_sha"], files)
    fresh = {p for p in original if original[p] == current.get(p) == target.get(p)} - set(scope["local_files"])
    if not fresh:
        return
    edits = change.exact_of(change.diff(root, base, head, paths=sorted(fresh)))
    cache = {}
    for row in notes:
        if not knowledge._files(row) <= fresh:
            continue
        for ref in row["after_at"]:
            path, first, last = behavior._span(ref)
            if (knowledge._matches({"after_at": [ref]}, paths) and
                    any(a <= last and b >= first for a, b in edits.get(path, {}).get("new", []))):
                break
        else:
            continue
        try:
            behavior._sources(root, row, base, head, cache)
        except (ValueError, ChangeError):
            continue
        parts = [row.get("element"), row.get("rule"), row["after"]]
        if row.get("unresolved"):
            parts.insert(0, "Unresolved")
            parts.append(row["unresolved"])
        text = " · ".join(dict.fromkeys(filter(None, parts)))
        yield f"PR #{ch['pr_number']} · {ref} · " + clean_text(text, 220)[0]


def context(root, scope, paths, remote):
    """One scoped index and up to two relevant details under a shared timeout.
    The server gets existing identifiers only. Match user paths and goals locally.
    """
    if not remote or not paths or not scope["base"]:
        return []
    lines = []
    try:
        team = _connected(root, remote)
        if not team or not (token := client.load_token(team["server"])):
            return []
        api = client.Client(team["server"], token)
        endpoint = "/api/v1/orgs/" + quote(team["org"], safe="") + "/proofs"
        query = urlencode(dict(project=team["project"], repo=team["repo"], with_list=1, limit=12))
        deadline = time.monotonic() + 3
        index = api.request("GET", endpoint + "?" + query, timeout=2)
        reads = 0
        for item in index["data"][:12]:
            if reads == 2 or time.monotonic() >= deadline:
                break
            if not _matches(item, team) or not _eligible(root, item["change"], scope, paths):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            reads += 1
            detail = api.request("GET", f"{endpoint}/{item['id']}", timeout=min(remaining, 2))
            if (_matches(detail, team) and detail["id"] == item["id"] and detail["change"] == item["change"]):
                lines.extend(_observations(root, detail, scope, paths))
    except (client.ApiError, HTTPException, ChangeError, change.ChangeError, OSError, sqlite3.Error,
            AttributeError, KeyError, ValueError, TypeError):
        lines.append("Recent team PR observations unavailable.")
    return list(dict.fromkeys(lines))
