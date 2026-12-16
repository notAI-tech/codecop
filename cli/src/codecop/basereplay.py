"""Replay the same observations on an inert merge-base snapshot, without applying any repair."""
from __future__ import annotations

import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .observation import same


def snapshot(root: Path, revision: str, dest: Path) -> bool:
    """Extract only ordinary files. Never follow repository links or apply checkout hooks."""
    from .families.isolate import ENV_FILE
    if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
        return False
    with tempfile.TemporaryFile() as buf:
        proc = subprocess.run(["git", "archive", "--format=tar", revision, "--", "."], cwd=root,
                              stdout=buf, stderr=subprocess.DEVNULL, timeout=120)
        if proc.returncode or buf.tell() > 256 << 20:
            return False
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r:") as tf:
            for member in tf:
                rel = Path(member.name)
                if not member.isfile() or rel.is_absolute() or any(
                    part in ("..", ".git") or part.lower().startswith(".env") for part in rel.parts
                ) or ENV_FILE.search(member.name.lower()):
                    continue
                path = dest / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(tf.extractfile(member).read())
    return True


def classify(head: dict, base: dict) -> str:
    """Require matching controls. A different failure alone does not establish a regression."""
    rows = head.get("rows") or []
    previous = base.get("rows") or []
    if not rows or len(rows) != len(previous) or not all(
        m.get("ok") and not (m.get("verdict") or {}).get("too_long") for m in (head, base)
    ):
        return "unknown"
    new = old = controls = 0
    for row, prior in zip(rows, previous):
        if not all(same(row[k], prior[k]) for k in ("case", "control", "expected")):
            return "unknown"
        if row["control"]:
            controls += 1
            if not same(row["before"], prior["before"]):
                return "unknown"
        elif not same(row["before"], row["expected"]):
            if same(prior["before"], row["expected"]):
                new += 1
            elif same(prior["before"], row["before"]):
                old += 1
            else:
                return "unknown"
    if not controls:
        return "unknown"
    return ("worse" if old else "new") if new else ("pre_existing" if old else "unknown")


def _declaration(rel, current, prior, line):
    """Find a unique matching callable, including its owner and enclosing functions."""
    from .archmap.slice import functions

    head = functions(rel, current)
    base = functions(rel, prior)
    enclosing = [fn for fn in head if fn.lo <= line <= fn.hi]
    if not enclosing:
        return None
    target = min(enclosing, key=lambda fn: fn.hi - fn.lo)
    if sum(fn.lo == target.lo for fn in head) != 1:
        return None

    def key(fn, funcs):
        owners = tuple(f.qual for f in funcs if f.lo < fn.lo and fn.hi <= f.hi)
        return owners, fn.qual, fn.param_text

    wanted = key(target, head)
    if sum(key(fn, head) == wanted for fn in head if fn.qual == target.qual) != 1:
        return None
    matches = [fn for fn in base if fn.qual == target.qual and key(fn, base) == wanted]
    if len(matches) == 1 and sum(fn.lo == matches[0].lo for fn in base) == 1:
        return matches[0].lo
    return None


def relocate(root, previous, lead):
    """Reject a missing or ambiguous counterpart rather than testing a neighboring function."""
    from . import generalnode, generalpackage
    root = Path(root)
    key = "function_at" if lead.get("function_at") else "act_at"
    rel, _, raw = str(lead.get(key) or "").rpartition(":")
    current = generalpackage._base(root, lead)
    prior = generalpackage._base(previous, lead)
    if not current or not prior or current.relative_to(root) != prior.relative_to(previous):
        return None
    # The scan's Exec prepares dependencies from the checkout. Mixing those
    # with a different base manifest would misattribute dependency regressions.
    adapter = generalpackage._DEPENDENCIES[generalnode.lang_of(rel)]
    if adapter.identity(current) != adapter.identity(prior):
        return None
    paths = [root / rel, previous / rel]
    if any(path.stat().st_size > 10 << 20 for path in paths):
        return None
    head, base = (path.read_bytes() for path in paths)
    if head == base:
        return lead
    line = _declaration(rel, head, base, int(raw))
    return {**lead, key: f"{rel}:{line}"} if line else None


def compare(root, revision, ex, lead, rec, settings, log):
    from . import generalpackage
    result = {"base": revision, "origin": "unknown"}
    try:
        with tempfile.TemporaryDirectory(prefix="codecop-compare-") as tmp:
            if snapshot(root, revision, Path(tmp)):
                prior = relocate(root, Path(tmp), lead)
                if not prior:
                    result["why"] = "No unambiguous target with matching package dependencies on the base"
                    return result
                _, errors, measured = generalpackage.run(ex, Path(tmp), prior, {**rec["answer"], "fix": []}, settings, log)
                if not errors and measured.get("ok"):
                    result["target"] = prior.get("function_at") or prior.get("act_at")
                    result["origin"] = classify(rec["measured"], measured)
                    result["rows"] = measured["rows"]
    except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass  # a failed comparison must not discard the measured head
    return result
