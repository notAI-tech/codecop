"""One bounded repair for a missing Git fixture in local Python reviews.

Only the stock image is eligible. The installer sees no checkout, test code
or model output. Use Debian's signed archives and extract files without
running package scripts. Test processes get a read-only mount, offline.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import exec as isolated, reviewprofile, reviewtools, wheelset


def _git(ex):
    """Python fixtures may indirectly invoke Git from a helper outside the selected test."""
    if not hasattr(ex, "_fixture_git"):
        setting = ex.st
        try:
            ex.st = ex.pol["settings"]
            ex._fixture_git = reviewtools.prepare(ex, "python", ex._review_image_id, ["git"])
        finally:
            ex.st = setting
    return ex._fixture_git


def _profile(ex, base, check):
    from .archmap.knowledge import shared_dir
    key = (base, check["path"], check["runner"])
    if key not in ex._review_profiles:
        settings = ex.pol["settings"]
        scope = [check["path"], check["runner"], base.relative_to(ex.root).as_posix(),
                 ex._review_image_id, settings["runtime"], settings["index_url"], wheelset.identity(base), "git"]
        name = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        ex._review_profiles[key] = shared_dir(ex.root) / "review-setups" / name
    return ex._review_profiles[key]


def run(ex, base, check, attempt):
    """Cache a successful setup choice only. Always re-run the selected test."""
    if (not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", ex._review_image_id)
            or ex.st["image"] != "python:3.13-slim" or isolated._hosted()
            or not isolated.allows(ex.level, "function")):
        return attempt()
    try:
        profile = _profile(ex, base, check)
        learned = profile.is_file()
    except (OSError, ValueError, RecursionError):
        profile, learned = None, False
    first = None
    if not learned:
        first = attempt()
        if first.get("code") != "missing_git":
            return first
    if ex.runs >= ex.st["max_runs"] or ex.seconds >= ex.st["max_seconds"]:
        return first or attempt()
    volume = _git(ex)
    if not volume:
        return first or attempt()
    ex._fixture_mount = volume
    try:
        result = attempt()
    finally:
        ex._fixture_mount = ""
    if (profile and result.get("state") == "test_passed" and not learned
            and not check.get("_substitute") and reviewprofile._clean(ex.root)):
        try:
            profile.parent.mkdir(parents=True, exist_ok=True)
            profile.touch(exist_ok=False)
        except OSError:
            pass
    return result
