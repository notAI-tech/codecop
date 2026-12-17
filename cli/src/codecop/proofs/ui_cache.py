"""Reuse clean UI reports and Git prefilters across pushes without retaining syntax trees.

A new commit invalidates the report. For each search, keep its complete candidate list
at the last revision. Recheck only paths added or changed since then, including paths
that did not previously match. A missing revision or dirty checkout uses fresh search.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
import re
import subprocess

from .. import filecache
from . import change, store

_active = ContextVar("ui_search", default=None)
_last = ContextVar("ui_cache_stats", default=None)


def stats():
    """Local diagnostics from the last inspection in this context, never published."""
    return dict(_last.get() or {})


def _clean(root, ch):
    if ch.get("dirty") is not False or not ch.get("commit"):
        return False
    try:
        return (change.sha_of(root, "HEAD") == ch["commit"] and
                not change.git(root, "status", "--porcelain", "--untracked-files=all"))
    except change.ChangeError:
        return False


def inspect(root, ch, build):
    counts = dict(hits=0, misses=0, reports=0, frontend_hits=0, full_searches=0, delta_searches=0, delta_files=0)
    _last.set(counts)
    suffixes = (".tsx", ".jsx", ".sql", ".rs")
    if not any(f["path"].endswith(suffixes) or (f["path"].endswith(".ts") and
               any((root / base).is_dir() for base in ("app/api", "src/app/api"))) for f in ch["files"]):
        return {}
    cache = None
    if not filecache.disabled() and _clean(root, ch):
        cache = filecache.Store(store.folder(root) / "ui-traces.json.gz", "ui-v1")
        key = cache.key("ui-report", ch["base"], ch["commit"], ch["files"])
        prior = cache.get(key)
        if isinstance(prior, dict):
            counts.update(hits=1, reports=1)
            return prior

    @lru_cache(None)
    def diff(old, new, globs):
        # Both sides of a rename have to be invalidated, even with identical bytes.
        return set(change.git(root, "diff", "--no-renames", "--name-only", "-z", old, new,
                              "--", *globs).split("\0")) - {""}

    token = _active.set((root, ch.get("commit"), cache, diff, counts))
    try:
        result = build(root, ch)
        if cache and _clean(root, ch):
            if not result.get("skipped"):
                cache.put(key, result)
            cache.save()
            counts.update(hits=cache.hits, misses=cache.misses)
        return result
    finally:
        _active.reset(token)


def consumer_rows(root, extract, skipped, discover):
    """Reuse reverse candidates, never their backend steps. Any frontend edit invalidates
    this slice because new imports or alternative parent components can change a binding.
    """
    state = _active.get()
    if not state or state[0] != root or not state[2]:
        return discover(root, extract, skipped)
    _, head, cache, diff, counts = state
    key = cache.key("ui-consumers", "", "")
    prior = cache.get(key)
    if (isinstance(prior, dict) and re.fullmatch(r"[0-9a-f]{40,64}", str(prior.get("sha")))
            and isinstance(prior.get("rows"), list)):
        try:
            if not diff(prior["sha"], head, ("*.tsx", "*.jsx", "*.ts", "tsconfig.json")):
                counts["frontend_hits"] += 1
                return prior["rows"]
        except change.ChangeError:
            pass
    rows = list(discover(root, extract, skipped))
    if not skipped:
        cache.put(key, dict(sha=head, rows=rows))
    return rows


def _grep(root, args, globs, rev, patterns, files=None):
    if files is not None and not files:
        return []
    scope = [rev] if rev else ["--untracked"]
    paths = globs if files is None else [":(literal)" + path for path in files]
    cmd = ["git", "-C", str(root), "grep", *args, *scope, "--", *paths]
    proc = subprocess.run(cmd, input=patterns, capture_output=True)
    if proc.returncode not in (0, 1):
        raise change.ChangeError("UI dependency search failed")
    return [item.removeprefix(rev + ":") if rev else item
            for item in proc.stdout.decode("utf-8", "replace").split("\0") if item]


def search(root, args, globs, *, revision="", patterns=None):
    active = _active.get()
    if active is None or active[0] != root:
        return _grep(root, args, globs, revision, patterns)
    _, head, cache, diff, counts = active
    if not cache:
        counts["full_searches"] += 1
        return _grep(root, args, globs, revision, patterns)
    rev = revision or head
    key = cache.key("ui-grep", "base" if revision and rev != head else "head", filecache.digest([args, globs, patterns]))
    prior = cache.get(key)
    if (isinstance(prior, dict) and re.fullmatch(r"[0-9a-f]{40,64}", str(prior.get("sha")))
            and isinstance(prior.get("matches"), list) and all(isinstance(p, str) for p in prior["matches"])):
        try:
            changed = sorted(diff(prior["sha"], rev, tuple(globs))) if prior["sha"] != rev else []
            matches = set(prior["matches"]).difference(changed)
            # Chunk pathspecs to fit the operating system's command line limit.
            for start in range(0, len(changed), 100):
                matches.update(_grep(root, args, globs, rev, patterns, changed[start:start + 100]))
            counts["delta_searches"] += 1
            counts["delta_files"] += len(changed)
            found = sorted(matches)
        except (change.ChangeError, OSError):
            found = None
    else:
        found = None
    if found is None:
        counts["full_searches"] += 1
        found = _grep(root, args, globs, rev, patterns)
    cache.put(key, dict(sha=rev, matches=found))
    return found
