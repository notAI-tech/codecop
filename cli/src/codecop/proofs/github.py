"""Pull request evidence from current local proof records and logic reports."""

from __future__ import annotations

import base64
from collections import Counter
import hashlib
import os
from pathlib import Path
import re

from . import _list, brief, change, push, reproduced, store

API = "https://api.github.com"
MARKER = "<!-- codecop-local-evidence -->"
REVIEW_START = "<!-- codecop:review:start -->"
REVIEW_END = "<!-- codecop:review:end -->"
IMAGES = {".gif", ".png", ".jpg", ".jpeg", ".webp"}
LOGS = {".txt", ".log", ".json", ".xml"}
MEDIA = IMAGES | {".webm", ".mov", ".mp4"}
MAX_FILE = 25_000_000
MAX_TOTAL = 50_000_000


def _check(data: bytes, ext: str):
    if ext in LOGS:
        from ..learnings import refuse_reason
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ValueError("Logs must be UTF-8 text.") from None
        if "\x00" in text or refuse_reason(text):
            raise ValueError("A log may contain secrets or private data. Review it and attach a redacted copy.")
        return
    valid = {".gif": data.startswith((b"GIF87a", b"GIF89a")), ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
             ".jpeg": data.startswith(b"\xff\xd8\xff"), ".webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
             ".webm": data.startswith(b"\x1aE\xdf\xa3"), ".mp4": data[4:8] == b"ftyp", ".mov": data[4:8] in (b"ftyp", b"moov", b"mdat")}
    if not valid.get(".jpeg" if ext == ".jpg" else ext):
        raise ValueError("An attachment does not match its media format. Attach a new recording.")


def collect(root: Path, base: str | None, logs: bool, *, attachments: bool = True):
    """Re-apply normal freshness and supersession rules. Never resolve user paths from the record."""
    doc, found, _, _ = _list(root, base, None, all_rows=True, refine_agent=False)
    if doc["change"]["dirty"]:
        raise ValueError("Commit your changes and run from a clean checkout of the pull request head.")
    files, labels = {}, {}
    counts = Counter()
    directory = store.folder(root) / "files"
    total = 0
    for item in doc["items"]:
        for proof in item.get("proof", []):
            status = proof["status"]
            counts[brief.local_verdict(proof)] += 1
            f = (proof.get("evidence") or {}).get("file") or {}
            if not attachments or not f or status not in ("claimed", "shown", "not_shown", "trade_off"):
                continue
            ext = Path(str(f.get("stored") or "")).suffix.lower()
            if ext not in MEDIA and not (logs and ext in LOGS):
                continue
            sha = str(f.get("sha256"))
            if not re.fullmatch("[0-9a-f]{64}", sha):
                raise ValueError("An attachment has an invalid hash.")
            name = sha + ext
            if name not in files:
                path = directory / name
                if (directory.is_symlink() or path.is_symlink() or not path.is_file()
                        or path.stat().st_size > MAX_FILE or len(files) >= 20):
                    raise ValueError("Expected up to 20 regular evidence files, each at most 25 MB.")
                with path.open("rb") as stream:
                    data = stream.read(MAX_FILE + 1)
                total += len(data)
                if not data or len(data) > MAX_FILE or total > MAX_TOTAL:
                    raise ValueError("Keep evidence under 25 MB per attachment and 50 MB in total.")
                if hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError("Evidence changed after recording. Attach it again.")
                _check(data, ext)
                files[name] = data
            state = re.sub("[^a-zA-Z0-9 _-]", "", proof["state"])[:40]
            label = f"{item['kind'].title()} · {state} · {brief.local_verdict(proof)}"
            labels.setdefault(name, []).append(label)
    doc["scan_results"] = reproduced.collect(root, found["change"], files if attachments else None, labels)
    return doc, counts, files, labels


def review_stats(doc, counts):
    """Keep proof outcomes separate from nonblocking advice in both publication modes."""
    from .. import reproduction
    stats = [f"{n} {k.lower()}" for k, n in sorted(counts.items())]
    rows = doc.get("scan_results") or []
    failures = [r for r in rows if not r.get("question")]
    if failures:
        stats.append(reproduction.counts(failures))
    if len(rows) > len(failures):
        stats.append(f"{len(rows) - len(failures)} worth a look")
    if not stats:
        stats.append("No proof recorded")
    n = len(doc.get("review_suggestions") or [])
    if n:
        stats.append(f"{n} review suggestion{'s' if n != 1 else ''}")
    return " · ".join(stats)


def _body(repo, doc, counts, files, labels, commit):
    head = doc["change"]["commit"]
    lines = [MARKER, f"### CodeCop · local evidence for `{head[:12]}`", "",
             review_stats(doc, counts)]
    lines += reproduced.lines(doc.get("scan_results") or [])
    from . import advice
    suggestions = advice.lines(doc)
    if suggestions:
        lines += ["", "**Review suggestions**", "", "- " + suggestions[0]]
        if len(suggestions) > 1:
            lines += ["", f"<details><summary>Show {len(suggestions) - 1} more</summary>", "",
                      *("- " + hint for hint in suggestions[1:]), "", "</details>"]
    detail = brief.local_details(doc["items"], doc.get("own"))
    if detail:
        lines += ["", detail]
    if files:
        lines += ["", f"<details><summary>Recordings and attachments ({len(files)})</summary>", "",
                  "Attachments marked Claimed were supplied by the author or agent."]
    for name, data in files.items():
        unique = list(dict.fromkeys(labels[name]))
        label = " / ".join(unique[:3]) + (f" and {len(unique)-3} more" if len(unique) > 3 else "")
        path = f"https://github.com/{repo}/blob/{commit}/{name}"
        lines += ["", f"[{label}]({path}) · {Path(name).suffix[1:].upper()} · {len(data):,} bytes"]
        if Path(name).suffix in IMAGES:
            lines += ["", f"![{label}]({path}?raw=true)"]
    if files:
        lines += ["", "</details>"]
    return "\n".join(lines)


def _upload(call, branch, files):
    """One parentless evidence branch per PR. Refuse unrelated branches and racing updates."""
    ref = f"refs/heads/{branch}"
    refs = call("GET", f"/git/matching-refs/heads/{branch}")
    previous = next((r["object"]["sha"] for r in refs if r["ref"] == ref), None)
    message = f"CodeCop evidence for {branch} [skip ci]"
    old_tree = None
    if previous:
        commit = call("GET", f"/git/commits/{previous}")
        if commit["message"] != message:
            raise ValueError("The evidence branch already exists and is managed outside CodeCop.")
        old_tree = commit["tree"]["sha"]
    tree = []
    for name, data in sorted(files.items()):
        blob = call("POST", "/git/blobs", {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
        tree.append({"path": name, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    tree_sha = call("POST", "/git/trees", {"tree": tree})["sha"]
    if tree_sha == old_tree:
        return previous
    sha = call("POST", "/git/commits", {"message": message, "tree": tree_sha, "parents": [previous] if previous else []})["sha"]
    if previous:
        call("PATCH", f"/git/refs/heads/{branch}", {"sha": sha, "force": False})
    else:
        call("POST", "/git/refs", {"ref": ref, "sha": sha})
    return sha


def available(root: Path, scan_dir: Path | None = None) -> bool:
    """Automatic evidence belongs only to a local checkout with its own proof records."""
    from .. import onboarding
    from ..archmap.change import local_dir
    if os.environ.get("CODECOP_HOSTED"):
        return False
    info = onboarding.state(root)
    if not info.get("local") and info.get("team"):
        return False
    if (store.folder(root) / "records.jsonl").is_file() or (scan_dir and (scan_dir / "logic.json").is_file()):
        return True
    if scan_dir and not scan_dir.is_symlink():
        from .. import reproduction, statedir
        if scan_dir.resolve() == statedir.out_dir(root, migrate=False).resolve():
            report = reproduced._read(scan_dir / "findings.json")
            if any(reproduction.result(f) for f in report.get("findings") or []):
                return True  # collect checks the exact base, head and changed lines before publication
    results = local_dir(root) / "results"
    return results.is_dir() and (results / f"{change.sha_of(root, 'HEAD')}.json").is_file()


def section(root: Path, repo: str, number: int, token: str, base: str | None, logs: bool,
            scan_dir: Path | None = None) -> str:
    from .. import cicmd
    from ..archmap.change import pr_details
    origin = push.team_remote_name(root)
    repo = repo or origin
    if not origin or repo.lower() != origin.lower() or number < 1:
        raise ValueError("Use the GitHub.com owner/name of this checkout's origin and a positive --pr number.")
    if change.git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("Run from the repository root.")
    doc, counts, files, labels = collect(root, base, logs)
    ch = doc["change"]

    def call(method, path, body=None):
        return cicmd._github(method, f"{API}/repos/{repo}{path}", token, body)

    pr = call("GET", f"/pulls/{number}")
    if any(marker in (pr.get("body") or "") for marker in (REVIEW_START, REVIEW_END)):
        raise ValueError(f"CodeCop manages the review in the PR description. Use codecop pr update {number}.")
    branch = f"codecop-evidence/pr-{number}"
    for part in ("head", "base"):
        side = pr.get(part) or {}
        if (side.get("repo") or {}).get("full_name", "").lower() != repo.lower() or side.get("ref") == branch:
            raise ValueError("Evidence requires a same-repository pull request, separate from the evidence branch.")
    if pr.get("state") != "open" or pr["head"]["sha"] != ch["commit"]:
        raise ValueError("Check out the latest head of the open pull request.")
    merge = change.git(root, "merge-base", pr["base"]["sha"], ch["commit"], ok=True).strip()
    if not merge or merge != ch["base"]:
        raise ValueError("Fetch the pull request base and pass --base with the correct reference.")
    logic = pr_details(root, ch["base"], ch["commit"], scan_dir)
    commit = _upload(call, branch, files) if files else None
    body = _body(repo, doc, counts, files, labels, commit)
    return body + ("\n\n" + logic if logic else "")
