"""Local product observations. Git establishes visibility and freshness, never execution.

A review may be read on its own branch immediately. Other branches inherit it
through ancestry or a matching integration on the default branch. No team writes.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .. import statedir
from ..learnings import refuse_reason
from ..proofs.change import ChangeError, base_ref, git, sha_of
from . import change


_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_FIELDS = {"id", "area", "area_id", "rule", "before", "after", "source", "unresolved"}
_LISTS = {"before_at", "after_at", "paths", "tests", "control_keys", "entries"}


def shared_dir(root: Path) -> Path:
    """Only derived knowledge belongs here. Keep reviews and permissions checkout-local."""
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", ok=True).rstrip("\n")
    return statedir.repo_dir(Path(common) if common else root) / "logic"


def _safe(path):
    return (path and not path.startswith("-") and "\\" not in path
            and all(s not in ("", ".", "..", ".git") for s in path.split("/")))


def _clean(row):
    if not isinstance(row, dict) or row.get("source") not in ("parsed", "logic", "agent", "control"):
        return None
    if row["source"] == "agent" and row.get("publish") is False:
        return None
    clean = {k: v for k, v in row.items() if k in _FIELDS | _LISTS}
    if any(not isinstance(clean[k], list) for k in clean.keys() & _LISTS):
        return None
    values = [v for k, v in clean.items() if k in _FIELDS]
    values += [v for k in clean.keys() & _LISTS for v in clean[k]]
    if any(not isinstance(v, str) or not v.isprintable() or refuse_reason(v) for v in values):
        return None
    if not clean.get("id") or not (clean.get("after_at") or clean.get("before_at")):
        return None
    for ref in clean.get("after_at", []) + clean.get("before_at", []):
        path, _, span = ref.rpartition(":")
        if not _safe(path) or not re.fullmatch(r"[1-9]\d{0,7}(-[1-9]\d{0,7})?", span):
            return None
    if not all(_safe(p) for p in clean.get("paths", [])):
        return None
    if "tests" in clean:
        clean["tests"] = [s for s in clean["tests"] if re.fullmatch(r"[^:]+\.py(?:::[a-zA-Z_]\w*)+", s)
                          and _safe(s.split("::")[0])]
    return clean


def _files(row):
    return {ref.rsplit(":", 1)[0] for ref in row.get("after_at", [])}


def _tests(row):
    return {s.split("::")[0] for s in row.get("tests", [])}


def _related(row):
    return _files(row) | _tests(row) | set(row.get("paths", []))


def _blobs(root, revision, paths):
    """Regular files only, including mode in the fingerprint. Batch Git path arguments."""
    blobs = {}
    names = sorted(paths)
    for start in range(0, len(names), 100):
        data = git(root, "--literal-pathspecs", "ls-tree", "-z", revision, "--", *names[start:start + 100])
        for entry in data.split("\0"):
            meta, _, path = entry.partition("\t")
            if meta.startswith(("100644 blob ", "100755 blob ")):
                blobs[path] = meta
    return blobs


def _delta(root, base, head):
    """Full old/new object and mode pairs. Include deleted files and both sides of renames."""
    fields = git(root, "diff", "--raw", "--no-ext-diff", "--no-abbrev", "--no-renames",
                 "-z", base, head, "--").split("\0")
    return {path: hashlib.sha256(meta.encode()).hexdigest() for meta, path in zip(fields[::2], fields[1::2])}


def remember(root, base, head, rows, *, previous=None):
    """Store a clean review, never its commands, results, or private review metadata."""
    from ..changereview import _save

    if not (_SHA.fullmatch(base or "") and _SHA.fullmatch(head or "")) or base == head or sha_of(root, "HEAD") != head:
        return
    if git(root, "status", "--porcelain", "-z", "--untracked-files=all"):
        return
    if git(root, "merge-base", base, head).strip() != base:
        return
    delta = _delta(root, base, head)
    if not delta:
        return
    rows = [row for raw in rows if (row := _clean(raw))]
    if previous is None:
        previous = recall(root, base, delta.keys())
    # Only the parser can carry a rule forward across edits to its source.
    # No previous claims or test outcomes are reused as current observations.
    seen = {row["id"] for row in rows}
    prior = [r for r in previous if r["source"] == "parsed" and r["id"] not in seen and _files(r) & delta.keys()]
    if prior:
        from . import product
        rows.extend(row for raw in product.reaffirm(root, base, head, prior) if (row := _clean(raw)))
    if not rows:
        return
    paths = set()
    for row in rows:
        paths.update(_related(row))
    blobs = _blobs(root, head, paths)
    lines = {}
    valid = []
    for row in rows:
        if not _files(row) <= blobs.keys():
            continue
        for ref in row.get("after_at", []):
            path, span = ref.rsplit(":", 1)
            code = change.lines_at(root, head, path, lines) or []
            first, last = int(span.split("-")[0]), int(span.split("-")[-1])
            if last < first or last > len(code) or not code[first - 1].strip():
                break
        else:
            valid.append(row)
    if valid:
        _save(shared_dir(root) / "knowledge" / f"{head}-{base}.json",
              dict(base=base, head=head, rows=valid, delta=delta, blobs=blobs))


def _integrated(root, revision, base, delta):
    """A sibling with identical files is not a merge. Require the whole reviewed
    change on the default branch *and* in the requested revision's ancestry."""
    default = base_ref(root, None)
    if default == "HEAD" or not delta:
        return ""
    common = git(root, "merge-base", revision, default, ok=True).strip()
    if not common or common == base or git(root, "merge-base", common, base, ok=True).strip() != base:
        return ""
    # A later test edit must not erase an earlier integration. Only examine
    # commits touching the patch, newest first, on the target's first-parent line.
    commits = git(root, "--literal-pathspecs", "log", "--first-parent", "--no-show-signature",
                  "--format=%H", common, "^" + base, "--", *sorted(delta))
    for commit in commits.splitlines():
        if delta.items() <= _delta(root, base, commit).items():
            return commit
    return ""


def _matches(row, paths):
    names = _related(row)
    return any(p == "." or name == p or name.startswith(p.rstrip("/") + "/") for p in paths for name in names)


def recall(root, revision, paths):
    """Newest observation per id, as of the requested commit. Suppress superseded
    rows before checking freshness so deletions and later edits cannot resurrect them."""
    folder = shared_dir(root) / "knowledge"
    if not folder.is_dir() or not (revision := sha_of(root, revision)):
        return []
    snapshots = sorted(folder.glob("*.json"))
    # Walk only the history spanned by the saved comparisons when possible.
    bases = {p.stem.split("-")[-1] for p in snapshots if _SHA.fullmatch(p.stem.split("-")[-1])}
    start = git(root, "merge-base", "--octopus", revision, *sorted(bases), ok=True).strip() if bases else ""
    exclude = ["--not", start + "^@"] if start else []
    history = git(root, "rev-list", "--topo-order", revision, *exclude)
    order = {sha: i for i, sha in enumerate(history.splitlines())}
    latest = {}
    for path in snapshots:
        try:
            doc = json.loads(path.read_text())
            base, head = doc["base"], doc["head"]
            if not _SHA.fullmatch(head) or not _SHA.fullmatch(base) or base not in order or path.stem != f"{head}-{base}":
                continue
            landed = head if head in order else _integrated(root, revision, base, doc["delta"])
            if landed not in order:
                continue
            for raw in doc["rows"]:
                if not (row := _clean(raw)):
                    continue
                key = row["id"]
                rank = (order[landed], head != landed, order[base])
                if key not in latest or rank < latest[key][0]:
                    latest[key] = (rank, row, doc["blobs"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ChangeError):
            continue
    selected = [(row, blobs) for _, row, blobs in sorted(latest.values(), key=lambda r: r[0])
                if row.get("after_at") and (not paths or _matches(row, paths))]
    current = _blobs(root, revision, {p for row, _ in selected for p in _related(row)})
    results = []
    for row, blobs in selected:
        if not isinstance(blobs, dict):
            continue
        stale = {p for p in _related(row) if p not in current or blobs.get(p) != current[p]}
        if stale & _files(row):
            continue
        if "tests" in row:
            row["tests"] = [s for s in row["tests"] if s.split("::")[0] not in stale]
        if stale.intersection(row.get("paths", [])):
            row["paths"] = [p for p in row["paths"] if p not in stale]
            row.pop("entries", None)
        if not paths or _matches(row, paths):
            results.append(row)
    return results


def context(root, paths, goal):
    """Prefer direct references, then matching goals and the rest of each product area."""
    try:
        rows = recall(root, "HEAD", [])
        if not rows:
            return []
        edited = set(git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", "--").split("\0"))
    except ChangeError:
        return []
    rows = [row for row in rows if not _files(row) & edited]
    areas = {row["area_id"] for row in rows if row.get("area_id") and _matches(row, paths)}
    terms = set(re.findall(r"\w{3,}", goal.casefold())) - {"the", "and", "for", "with", "how", "what", "change"}
    ranked = []
    for row in rows:
        direct = _matches(row, paths)
        text = " ".join([*(row.get(k, "") for k in ("area", "rule", "after")),
                         *row.get("control_keys", []), *row.get("entries", []), *_files(row)])
        hits = len(terms.intersection(re.findall(r"\w+", text.casefold())))
        if (paths or goal) and not (direct or hits or row.get("area_id") in areas):
            continue
        parts = [row.get("area"), row.get("rule"), row.get("after"), row["after_at"][0]]
        if row["source"] == "agent":
            parts.insert(0, "Agent interpretation")
        if row.get("unresolved"):
            parts.append("Unresolved · " + row["unresolved"])
        tests = [s for s in row.get("tests", []) if s.split("::")[0] not in edited]
        if tests:
            parts.append("Related tests · " + ", ".join(tests))
        ranked.append(((not direct, -hits), " · ".join(filter(None, parts))))
    return [line for _, line in sorted(ranked, key=lambda item: item[0])]
