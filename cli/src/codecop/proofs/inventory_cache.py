"""Reuse PR discovery, never the verdicts computed from it.

Only a clean Git checkout can share an inventory across processes. Discovery
reads manifests and other context beyond its include list, so a new commit,
even one changing only an indirect dependency, invalidates the whole entry.
"""
from __future__ import annotations

import os
from pathlib import Path

from .. import filecache
from . import change, store

# SQL, schema and call-site records may contain source. Keep them private
# and local. Omit discovery diagnostics, probes and connection information.
_FIELDS = ("repo", "generated_at", "tables", "call_sites", "entry_points",
           "views", "sql_functions", "kinds", "areas", "outbound_calls")


def clean(root, revision):
    try:
        return (change.sha_of(root, "HEAD") == revision and
                not change.git(root, "status", "--porcelain", "--untracked-files=all"))
    except change.ChangeError:
        return False


def reuse(root: Path, revision: str, inputs: tuple, build) -> dict:
    """The shared store checks parser and CodeCop versions and limits storage."""
    try:
        folder = store.folder(root) / "discovery"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and folder.stat().st_mode & 0o077:
            raise PermissionError("proof discovery cache directory is not private")
        cache = filecache.Store(folder / "inventory.json.gz", filecache.digest(inputs))
        key = cache.key("proof-inventory", "", revision)
        prior = cache.get(key)
    except (OSError, ValueError, TypeError):
        return build()
    if isinstance(prior, dict) and isinstance(prior.get("call_sites"), list) and isinstance(prior.get("tables"), list):
        return prior
    inv = build()
    if not inv.get("skipped_files") and clean(root, revision):
        cache.put(key, {k: inv[k] for k in _FIELDS if k in inv})
        cache.save()
    return inv
