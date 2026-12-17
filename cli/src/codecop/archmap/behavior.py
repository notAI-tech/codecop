"""Cited behavior notes supplied by the current coding agent.

No runner, automated model calls or agent budget. A citation check establishes
location and freshness only. These claims never satisfy a proof requirement.
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from .. import statedir
from ..learnings import refuse_reason
from ..proofs import change as git
from . import change


_TEXT = {"before": 500, "after": 500, "element": 120, "unresolved": 240, "rule": 120}
_REFS = ("before_at", "after_at")
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "description": "Agent-reported behavior change. Cite repository-relative file:line or file:start-end on each side. Include an edited source line in after_at. Tests can support a source citation.",
    "properties": {
        **{k: {"type": "string", "maxLength": n} for k, n in _TEXT.items()},
        "rule": {"type": "string", "maxLength": _TEXT["rule"],
                 "description": "Prefer one named calculation, condition or counterexample. Put the changed outcomes in before and after. Include units and fallbacks."},
        "example": {"type": "object", "additionalProperties": False,
                    "description": "Optional worked values for this rule, supported by a cited fixture. Never invent measurements.",
                    "properties": {"before": {"type": "string", "maxLength": 80},
                                   "after": {"type": "string", "maxLength": 80},
                                   "at": {"type": "string", "description": "A fixture reference in after_at."}},
                    "required": ["before", "after", "at"]},
        "publish": {"type": "boolean", "description": "Only true if the whole report was explicitly cleared for GitHub when connected. Default false."},
        **{k: {"type": "array", "items": {"type": "string"}, "maxItems": 12} for k in _REFS},
    },
    "required": ["after", "after_at"],
}


def _span(value):
    match = re.fullmatch(r"([\w./()\[\] -]{1,400}):([1-9]\d{0,7})(?:-([1-9]\d{0,7}))?", value) if isinstance(value, str) else None
    if not match or refuse_reason(value):
        raise ValueError("Cite a repository-relative file:line or file:start-end.")
    path, first, last = match[1], int(match[2]), int(match[3] or match[2])
    if last < first or any(not part or part in (".", "..", ".git") for part in path.split("/")):
        raise ValueError("Use an ascending range within one repository source file.")
    kind = change.kind_of(path)
    if kind != "code" and not (kind == "test" and change.kind_of("source" + Path(path).suffix) == "code"):
        raise ValueError("Cite source code or a source test in the repository.")
    return path, first, last


def _cite(value):
    """Automated trace steps still require one precise source line."""
    path, first, last = _span(value)
    if first != last or change.kind_of(path) != "code":
        raise ValueError("Cite a single source line.")
    return path, first


def _covers(note, file, line):
    return any(path == file and first <= line <= last for path, first, last in map(_span, note["after_at"]))


def _payload(payload):
    if not isinstance(payload, dict) or payload.keys() - SCHEMA["properties"].keys():
        raise ValueError("Use the behavior fields from the note schema.")
    row = {}
    for key, limit in _TEXT.items():
        value = payload.get(key, "")
        if not isinstance(value, str) or len(value) > limit or refuse_reason(value):
            raise ValueError(f"Use safe plain text up to {limit} characters for {key}.")
        if value.strip():
            row[key] = " ".join(value.split())
    for key in _REFS:
        refs = payload.get(key, [])
        if not isinstance(refs, list) or len(refs) > 12:
            raise ValueError(f"Use a list of at most 12 citations for {key}.")
        for ref in refs:
            _span(ref)
        if refs:
            row[key] = list(dict.fromkeys(refs))
    if not row.get("after") or not row.get("after_at") or bool(row.get("before")) != bool(row.get("before_at")):
        raise ValueError("Give after and after_at. Include both before and before_at for existing behavior.")
    if type(payload.get("publish", False)) is not bool:
        raise ValueError("publish requires an explicit boolean.")
    if payload.get("publish"):
        row["publish"] = True
    if "example" in payload:
        example = payload["example"]
        if (not row.get("rule") or not row.get("before") or not isinstance(example, dict)
                or set(example) != {"before", "after", "at"} or example["at"] not in row["after_at"]):
            raise ValueError("Include a rule, both outcomes and example.at matching an after_at reference.")
        if any(not isinstance(v, str) or not v.strip() or len(v) > 80 or refuse_reason(v)
               for v in (example["before"], example["after"])):
            raise ValueError("Use safe example values up to 80 characters per side.")
        row["example"] = {k: " ".join(v.split()) if k != "at" else v for k, v in example.items()}
    return row


def _file(root, base):
    # A base and even the exact cited files can be identical across sibling PRs.
    # Detached checkouts have no branch continuity, so bind to the commit.
    branch = git.git(root, "symbolic-ref", "--quiet", "HEAD", ok=True).strip() or git.sha_of(root, "HEAD")
    key = sha256((branch + "@" + base).encode()).hexdigest()
    return statedir.repo_dir(root) / "logic" / "behavior" / (key + ".jsonl")


def _sources(root, row, base, head, cache):
    """Hash whole cited files. Edits outside a cited line can change its meaning."""
    hashes = {}
    for key, rev in (("before_at", base), ("after_at", head)):
        for ref in row.get(key, []):
            path, line, last = _span(ref)
            if (rev, path) not in cache:
                if rev:
                    info = git.git(root, "--literal-pathspecs", "ls-tree", rev, "--", path)
                    if not info.startswith(("100644 blob ", "100755 blob ")):
                        raise ValueError("Cite a regular source file at the requested revision.")
                else:
                    tracked = git.git(root, "--literal-pathspecs", "ls-files", "--cached", "--others",
                                      "--exclude-standard", "--", path)
                    if not tracked or (root / path).resolve() != root / path:
                        raise ValueError("Cite a tracked or non-ignored regular source file.")
                lines = change.lines_at(root, rev, path)
                if not lines:
                    raise ValueError("No source found for citation.")
                cache[rev, path] = lines, sha256("\n".join(lines).encode()).hexdigest()
            lines, digest = cache[rev, path]
            if last > len(lines) or not lines[line - 1].strip() or not lines[last - 1].strip():
                raise ValueError("Citations must identify nonblank source lines.")
            hashes[key + ":" + path] = digest
    return hashes


def submit(root: Path, payload: dict, *, base: str = "", by: str = "agent") -> dict:
    """Validate against the current checkout, including non-ignored new source files."""
    return submit_many(root, [payload], base=base, by=by)[0]


def submit_many(root: Path, payloads: list[dict], *, base: str = "", by: str = "agent") -> list[dict]:
    """Validate the whole PR batch against one diff before recording any note."""
    if not isinstance(payloads, list):
        raise ValueError("Use an array of behavior notes.")
    rows = [_payload(payload) for payload in payloads]
    if not rows:
        return []
    if len({row.get("element") or row["after_at"][0] for row in rows}) != len(rows):
        raise ValueError("Use a distinct element name for each behavior note.")
    root = Path(root).resolve()
    base = git.sha_of(root, base or git.base_ref(root, None))
    if not base:
        raise ValueError("A commit base is required for behavior notes.")
    cache = {}
    hashes = [_sources(root, row, base, None, cache) for row in rows]
    paths = sorted({_span(ref)[0] for row in rows for ref in row["after_at"]})
    exact = change.exact_of(change.diff(root, base, None, paths=paths))
    new_files = set(git.git(root, "--literal-pathspecs", "ls-files", "-z", "--others", "--exclude-standard",
                            "--", *paths).split("\0"))
    records = []
    for row, sources in zip(rows, hashes):
        for ref in row["after_at"]:
            path, line, last = _span(ref)
            if change.kind_of(path) != "code":
                continue
            if path in new_files or any(a <= last and b >= line for a, b in exact.get(path, {}).get("new", [])):
                break
        else:
            raise ValueError("Cite at least one added or edited line in after_at.")
        records.append(json.dumps({"row": row, "sources": sources, "by": by[:120]}))
    target = _file(root, base)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf8") as stream:
        stream.write("\n".join(records) + "\n")
    return rows


def current(root: Path, base: str, head: str | None = None) -> list[dict]:
    """Only the latest statement per element and only while all cited files match."""
    root = Path(root).resolve()
    # The common path has no notes and does no git or model work.
    if not (statedir.repo_dir(root) / "logic" / "behavior").is_dir():
        return []
    base = git.sha_of(root, base)
    revision = git.sha_of(root, head) if head and head != "working tree" else None
    target = _file(root, base)
    if not base or not target.is_file():
        return []
    if revision is not None and (not revision or revision != git.sha_of(root, "HEAD")):
        return []
    latest = {}
    for line in target.read_text(encoding="utf8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
            row = _payload(rec["row"])
            latest[row.get("element") or row["after_at"][0]] = row, rec["sources"]
        except (ValueError, TypeError, KeyError):
            continue
    out, cache = [], {}
    for row, sources in latest.values():
        try:
            if sources == _sources(root, row, base, revision, cache):
                out.append(row)
        except (ValueError, OSError, git.ChangeError):
            continue
    return out


def matching(row: dict, notes: list[dict], widgets: list[dict]) -> list[dict]:
    """Prefer an exact citation. Older notes may name a widget and cite only its changed provider."""
    exact = [note for note in notes if _covers(note, row["file"], row["line"])]
    label = row.get("label")
    same_site = [w for w in widgets if w.get("file") == row.get("file") and w.get("line") == row.get("line")]
    if len(same_site) > 1:
        if not label or sum(w.get("label") == label for w in same_site) != 1:
            return []
        exact = [note for note in exact if note.get("element") == label]
    if exact or not label or sum(w.get("label") == label for w in widgets) != 1:
        return exact
    return [note for note in notes if note.get("element") == label]


def guidance(root: Path, doc: dict) -> str:
    """Give the coding agent one pass over missing sites. Leave partial notes for follow-up."""
    ch = doc.get("change") or {}
    if not ch.get("base"):
        return ""
    widgets = (doc.get("ui_changes") or {}).get("elements", [])
    candidates = []
    for element in widgets:
        if element.get("status") == "removed":
            continue
        paths = element.get("lineage") or []
        if paths and not any(path.get("stop") for path in paths):
            continue
        where = f"{element.get('file')}:{element.get('line')}"
        queries = [s for p in paths for s in p.get("steps", []) if s.get("kind") == "query"]
        if not element.get("routes"):
            action = "trace the displayed value to its data call"
        elif queries:
            action = "check which filters and query branches affect the value"
        else:
            action = "trace the response field through the handler"
        # Give one concrete starting point, even when several SQL branches are possible.
        sources = queries or [s for p in paths for s in p.get("steps", []) if s.get("kind") == "handler"]
        hint = next((f"{s['file']}:{s['line']}" for s in sources if s.get("file") and s.get("line")), None)
        if hint:
            try:
                _cite(hint)
                action += f" (candidate at {hint})"
            except ValueError:
                pass
        candidates.append((where, element, action))
    if not widgets:
        for item in doc.get("items") or doc.get("checks") or []:
            if item.get("kind") in ("query", "loop", "model_call"):
                candidates.append((item.get("where"), None, "check how inputs, filters or outputs changed"))
    if not candidates:
        return ""
    kept = doc.get("behavior")
    if kept is None:
        try:
            kept = current(root, ch["base"], ch.get("head"))
        except (OSError, git.ChangeError):
            return ""
    missing = {}
    for where, widget, action in candidates:
        try:
            _cite(where)
        except ValueError:
            continue
        if widget:
            if matching(widget, kept, widgets):
                continue
        elif any(_covers(r, *_cite(where)) for r in kept):
            continue
        missing.setdefault(where, action)
    if not missing:
        return ""
    sites = "\n".join(f"Behavior gap at {where} · {action}" for where, action in missing.items())
    return (sites + '\nUse PR behavior or note kind="logic". Give a rule, before_at, after_at (site + edited line), '
            'unresolved gaps and a cited example if available.')


def render(rows: list[dict], *, compact=False, repo="", base="", head="", summary="") -> str:
    """Render validated reports. Connected descriptions need explicit publication clearance."""
    from .review_rules import describe
    return describe(rows, compact=compact, repo=repo, base=base, head=head, summary=summary)
