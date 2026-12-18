"""Local, commit-scoped architecture learned during PR review.

A snapshot is a partial Map. It never replaces a full build. Read only snapshots
in HEAD's ancestry, and drop a whole observation if any of its cited files changed.
A merge therefore makes its reachable observations available without a second scan.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .. import statedir
from ..proofs import change
from .model import Map
from . import knowledge


def scope_files(doc):
    """Directly cited dependencies, not every file considered during discovery."""
    files = {it["file"] for it in doc.get("items", []) if it.get("file") and it.get("kind") in ("query", "loop", "model_call")}
    for row in (doc.get("ui_changes") or {}).get("elements", []):
        for path in row.get("lineage", []):
            files.update(s["file"] for s in path["steps"])
    for row in doc.get("behavior", []):
        files.update(loc.rsplit(":", 1)[0] for loc in row["after_at"])
    return sorted(files)


def _folder(root):
    return statedir.repo_dir(root) / "logic" / "slices"


def snapshot(root, doc, *, callers=()):
    """Persist cited routes as ordered alternatives. A UI element can read several queries."""
    ch = doc["change"]
    head = ch.get("commit")
    if ch.get("dirty") or not knowledge._SHA.fullmatch(head or "") or not knowledge._SHA.fullmatch(ch.get("base") or ""):
        return
    m = Map(repo=root.name, commit=head)
    m.product["partial"] = True

    def node(kind, label, at, found):
        key = hashlib.sha256(json.dumps([kind, label, at]).encode()).hexdigest()[:24]
        uid = m.id(kind, key)
        m.add(dict(id=uid, type=kind, name=label, at=at, found=found))
        return uid

    for entry, functions in callers:
        ids = [node("entry", entry["name"], f"{entry['file']}:{entry['line']}", "parsed")]
        for fn in functions:
            at = f"{fn['file']}:{fn['lines'][0]}"
            target = node("function", fn["name"], at, "parsed")
            m.link({"type": "calls", "from": ids[-1], "to": target, "at": at})
            ids.append(target)
        m.records.append(dict(ids=ids, gap="Only callers reached from this change", route=functions[-1]["name"]))
    for row in (doc.get("ui_changes") or {}).get("elements", []):
        if row["status"] == "removed":
            continue
        place = f"{row['file']}:{row['line']}"
        uid = node("element", row["label"], place, "parsed")
        for path in row.get("lineage") or []:
            ids = [uid]
            for s in path["steps"]:
                at = f"{s['file']}:{s['line']}"
                target = node(s["kind"], s["label"], at, s["confidence"])
                m.link({"type": "trace", "from": ids[-1], "to": target, "at": at})
                ids.append(target)
            m.records.append(dict(ids=ids, gap=path["stop"], route=path["route"]))
    # Parsed routes can follow their commit across worktrees. Agent notes may
    # contain private author context, so they never leave this checkout's state.
    if m.records:
        _save(m, knowledge.shared_dir(root) / "slices", ch["base"], "callers" if callers else "evidence")
    m = Map(repo=root.name, commit=head)
    m.product["partial"] = True
    for row in doc.get("behavior", []):
        ids = [node("behavior", row.get("element", "") + " · " + row["after"], loc, "agent")
               for loc in row["after_at"]]
        m.records.append(dict(ids=ids, gap=row.get("unresolved", ""), route=""))
    if m.records:
        _save(m, _folder(root), ch["base"], "notes")


def _save(m, folder, base, part):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{m.commit}-{base}-{part}.json"
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        tmp = Path(f.name)
    try:
        m.save(tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def context(root: Path, query: str) -> str:
    """Give compact navigational hints, never treat a previous trace as proof."""
    terms = set(re.findall(r"\w+", query.casefold())) if query != "overview" else set()
    seen, rows = set(), []
    try:
        folders = (_folder(root), knowledge.shared_dir(root) / "slices")
        snapshots = sorted((p for folder in folders for p in folder.glob("*.json")),
                           key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except (OSError, change.ChangeError):
        return ""
    for path in snapshots:
        try:
            m = Map.load(path)
            if not re.fullmatch("[a-f0-9]{40,64}", m.commit):
                continue
            changed = None
            for r in m.records:
                nodes = [m.things[i] for i in r["ids"]]
                first = nodes[0]
                words = " ".join(n["name"] + " " + n["at"] for n in nodes).casefold()
                if not all(t in words for t in terms):
                    continue
                if changed is None:
                    change.git(root, "merge-base", "--is-ancestor", m.commit, "HEAD")
                    changed = set(change.git(root, "diff", "--no-renames", "--name-only", "-z", m.commit, "--").split("\0"))
                if any(n["at"].rsplit(":", 1)[0] in changed for n in nodes):
                    continue
                key = (first["at"], first["name"], r["route"])
                if key in seen:
                    continue
                seen.add(key)
                if first["type"] == "entry":
                    text = first["name"] + " → " + nodes[-1]["name"] + " at " + nodes[-1]["at"]
                elif first["type"] == "behavior":
                    text = "Agent-reported · " + first["name"]
                else:
                    text = first["name"] + " → " + r["route"]
                    match = next((n for n in nodes if n["type"] == "query"), None)
                    if match:
                        text += " → SQL at " + match["at"]
                if r["gap"]:
                    text += " (partial)"
                rows.append(f"{text[:260]} · {first['at']} @ {m.commit[:8]}")
                if len(rows) == 6:  # constrain MCP answer length only
                    break
        except (ValueError, KeyError, OSError, TypeError, IndexError, change.ChangeError):
            continue
        if len(rows) == 6:
            break
    return ("PR architecture history · cited files unchanged. Recheck runtime choices and alternative sources.\n"
            + "\n".join(rows)) if rows else ""
