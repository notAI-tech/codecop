"""Current scan evidence for the merge request. No agent notes or raw probes leave the machine."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .. import reproduction, statedir
from ..learnings import clean_text, refuse_reason
from . import advice, change


def _read(path: Path) -> dict:
    try:
        if path.is_symlink():
            return {}
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def collect(root: Path, ch: dict, files: dict | None, labels: dict) -> list[dict]:
    """Only scan outputs in this checkout's CodeCop state, for these exact revisions and changed lines."""
    out = statedir.out_dir(root, migrate=False)
    if not out.is_dir() or out.is_symlink() or out.resolve().is_relative_to(root.resolve()):
        return []
    touched = {f["path"]: f for f in ch["files"]}
    rows = {}
    # Do not follow arbitrary paths named by an engine index.
    for folder in [out, *sorted(d for d in out.iterdir() if d.is_dir() and not d.is_symlink())]:
        scope = _read(folder / "scope.json").get("scope")
        if not isinstance(scope, dict) or scope.get("head") != ch["commit"] or scope.get("base") != ch["base"]:
            continue
        report = _read(folder / "findings.json")
        if not isinstance(report.get("repo"), dict) or report["repo"].get("commit") != ch["commit"]:
            continue
        for f in report.get("findings") or []:
            status = reproduction.result(f)
            outcome = f.get("outcome") or {}
            ev = outcome.get("evidence") or {}
            origin = ev.get("change_origin", "unknown")
            question = outcome.get("reason") in ("transaction.test_pins_it", "transaction.intent_not_stated") and ev.get("check")
            if f.get("kind") == "ui" and outcome.get("state") == "blocked" and f.get("shown"):
                status = {"reproduced": True, "repair_verified": False}
            if not (status or question) or not isinstance(f.get("site"), dict) or not isinstance(f.get("id"), str):
                continue
            site = f["site"]
            line = site.get("line")
            path = site.get("file")
            if not isinstance(path, str) or path not in touched or type(line) is not int or not change.touched(touched[path], line, line):
                continue
            title = f.get("title")
            words = clean_text(title, 140)[0] if title and not refuse_reason(title) else "Code check"
            key = (path, line, f.get("id"))
            if question:
                # Never publish raw trigger values or agent text in the question.
                rows[key] = {"question": True, "title": words, "where": advice._location(site)}
                continue
            rows[key] = {**status, "title": words, "where": advice._location(site), "origin": origin,
                         "method": "Browser" if f.get("kind") == "ui" else reproduction.method(f)}
            if files is not None:
                for art in reproduction.artifacts(f):
                    if art["kind"] == "screenshot":
                        _attach(folder, art, files, labels, line)
    return list(rows.values())


def _attach(folder: Path, art: dict, files: dict, labels: dict, line: int) -> None:
    from .github import MAX_FILE, MAX_TOTAL
    path = folder / art["path"]
    try:
        if path.resolve() != folder.resolve() / art["path"] or not path.is_file() or path.stat().st_size > MAX_FILE:
            return
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE + 1)
    except (OSError, RuntimeError):
        return
    sha = hashlib.sha256(data).hexdigest()
    if sha != art.get("sha256") or not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) > MAX_FILE:
        return
    name = sha + ".png"
    if name not in files and (len(files) >= 20 or sum(map(len, files.values())) + len(data) > MAX_TOTAL):
        return
    files[name] = data
    labels.setdefault(name, []).append(f"Failure reproduced in browser · line {line}")


def lines(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    out = []
    shown = [r for r in rows if not r.get("question")]
    questions = [r for r in rows if r.get("question")]
    if shown:
        out += ["", "**Failures reproduced on changed lines**", ""]
    for r in shown[:8]:
        repair = "Repair verified" if r["repair_verified"] else "No verified repair"
        label = {"new": "New", "pre_existing": "Pre-existing", "worse": "Worsened"}.get(r.get("origin"), "Origin unconfirmed")
        out.append(f'- **{label}** · `{r["where"]}` · `{r["title"]}` · {r["method"]} · {repair}')
    if questions:
        out += ["", "**Worth a look · questions for the coding agent**", ""]
        for r in questions[:3]:
            out.append(f'- `{r["where"]}` · `{r["title"]}` · Which behavior is intended? Check the test and cite the expected result.')
    extra = max(0, len(shown) - 8) + max(0, len(questions) - 3)
    if extra:
        out.append(f"- {extra} more in the scan report")
    return out
