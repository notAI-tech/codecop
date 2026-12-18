"""The change a proof list is about: the working tree (or the checked-out commit) against a base, read with git.

`read` gives the changed files with their status and changed line ranges (lines of the head side), the commit the
files on disk are at and whether the tree has uncommitted edits. Nothing is written; files git ignores are not seen.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BASES = ("origin/HEAD", "origin/main", "origin/master", "main", "master")


class ChangeError(RuntimeError):
    pass


def git(root: Path, *args: str, ok: bool = False) -> str:
    if args[:1] == ("diff",) and "--no-textconv" not in args:
        args = ("diff", "--no-textconv", *args[1:])
    try:
        p = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=off", *args],
                           capture_output=True, text=True, errors="replace")
    except OSError as e:
        raise ChangeError(f"git is not available: {e}") from e
    if p.returncode != 0:
        if ok:
            return ""
        raise ChangeError(((p.stderr or p.stdout).strip().splitlines() or ["git failed"])[-1])
    return p.stdout


def sha_of(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", ok=True).strip()


def base_ref(root: Path, asked: str | None, setting: str = "") -> str:
    """The base named, else `[prove] base`, else the first of origin/HEAD, origin/main, origin/master, main, master that
    exists, else HEAD (only what is not committed yet)."""
    for ref in ([asked] if asked else [setting] if setting else list(BASES)):
        if ref and sha_of(root, ref):
            return ref
    if asked or setting:
        raise ChangeError(f"no commit named `{asked or setting}` here (is the base fetched?)")
    return "HEAD"


def file_sha(root: Path, rel: str) -> str:
    try:
        return hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()
    except OSError:
        return ""


def scratch_file(rel: str, globs: list[str] | tuple = ()) -> bool:
    """An untracked file an agent made to check its own work ([prove] scratch_globs): a glob without a slash matches the
    file's name, one with a slash the path."""
    low = rel.lower()
    name = os.path.basename(low)
    return any(fnmatch.fnmatch(low if "/" in g else name, g) for g in globs or ())


def _path_of(text: str) -> str:
    """A path from a `---`, `+++`, `rename from/to` line: git ends a name holding a space with a tab, and writes a name
    with a quote, a backslash or a control character in C quotes."""
    t = text[:-1] if text.endswith("\t") else text
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        try:
            t = t[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
        except (UnicodeError, ValueError):
            t = t[1:-1]
    return t


def _strip_side(text: str, side: str) -> str:
    """`a/x` or `b/x` (the side prefix inside the quotes too) -> `x`."""
    t = _path_of(text)
    return t[2:] if t.startswith(side + "/") else t


def regular(root: Path, rel: str) -> bool:
    """Never treat links, directories or special files as changed source text."""
    path = root / rel
    try:
        return (bool(rel) and not Path(rel).is_absolute() and ".." not in Path(rel).parts
                and not path.is_symlink() and path.parent.resolve() == path.parent and path.is_file())
    except (OSError, RuntimeError):
        return False


def read(root: Path, base: str | None = None, head: str | None = None, setting: str = "", scratch: list[str] | tuple = ()) -> dict:
    """{base, base_ref, head, commit, dirty, files: [{path, status, lines: [[first, last]], old_path?, binary?}], scratch}.
    head None: the working tree (the branch's commits, what is not committed, and new files git does not ignore, but the
    untracked ones `scratch` names: a harness or report the agent made to check its work; listed in `scratch`).
    head a ref: that commit against the base; it must be the commit checked out (the files are read from disk)."""
    root = Path(root).resolve()
    if not git(root, "rev-parse", "--is-inside-work-tree", ok=True).strip():
        raise ChangeError(f"{root} is not a git checkout: a change is read with git")
    commit = sha_of(root, "HEAD")
    ref = base_ref(root, base, setting) if commit else ""
    if not commit:
        raise ChangeError("this repository has no commit yet")
    head_sha = ""
    if head:
        head_sha = sha_of(root, head)
        if not head_sha:
            raise ChangeError(f"no commit named `{head}` here")
        if head_sha != commit:
            raise ChangeError(f"`{head}` is not the commit checked out ({commit[:12]}): check it out first, CodeCop reads the files on disk")
    base_sha = git(root, "merge-base", ref, head_sha or "HEAD", ok=True).strip() or sha_of(root, ref)
    args = ["diff", "--unified=0", "--no-color", "--no-ext-diff", "--relative", "-M", base_sha] + ([head_sha] if head_sha else []) + ["--", "."]
    files: dict[str, dict] = {}
    cur: dict | None = None
    body = 0
    for line in git(root, *args).splitlines():
        if body > 0:
            if not line.startswith("\\"):
                body -= 1
            continue
        if line.startswith("diff --git "):
            cur = {"path": "", "status": "modified", "lines": []}
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur["status"] = "added"
        elif line.startswith("deleted file mode"):
            cur["status"] = "deleted"
        elif line.startswith("rename from "):
            cur["old_path"], cur["status"] = _path_of(line[12:]), "renamed"
        elif line.startswith("rename to "):
            cur["path"] = _path_of(line[10:])
            files[cur["path"]] = cur
        elif line.startswith("--- "):
            if _path_of(line[4:]) != "/dev/null" and cur["status"] == "deleted":
                cur["path"] = _strip_side(line[4:], "a")
                files[cur["path"]] = cur
        elif line.startswith("+++ "):
            if _path_of(line[4:]) != "/dev/null":
                cur["path"] = _strip_side(line[4:], "b")
                files[cur["path"]] = cur
        elif line.startswith("Binary files "):
            m = re.match(r"Binary files (?:a/(.*?)|/dev/null) and (?:b/(.*?)|/dev/null) differ$", line)
            name = (m.group(2) or m.group(1)) if m else ""
            if name:
                cur.update(path=name, binary=True)
                files[name] = cur
        else:
            m = HUNK.match(line)
            if m:
                old = int(m.group(1)) if m.group(1) is not None else 1
                start, count = int(m.group(2)), int(m.group(3)) if m.group(3) is not None else 1
                body = old + count
                first = max(start, 1)
                cur["lines"].append([first, first + max(count, 1) - 1])
    dirty = bool(git(root, "status", "--porcelain", "--untracked-files=no", ok=True).strip())
    skipped: list[str] = []
    excluded = [p for p, entry in files.items() if entry["status"] != "deleted" and not regular(root, p)]
    for path in excluded:
        del files[path]
    if not head_sha:
        for rel in git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", ok=True).split("\0"):
            if not rel or rel in files:
                continue
            if not regular(root, rel):
                excluded.append(rel)
                dirty = True
                continue
            if scratch_file(rel, scratch):
                skipped.append(rel)
                continue
            try:
                data = (root / rel).read_bytes()
            except OSError:
                continue
            binary = b"\0" in data[:8000]
            files[rel] = {"path": rel, "status": "added", "lines": [] if binary else [[1, max(data.count(b"\n") + 1, 1)]],
                          **({"binary": True} if binary else {}), "untracked": True}
            dirty = True
    return {"base": base_sha, "base_ref": ref, "head": head_sha or "working tree", "commit": commit, "dirty": dirty,
            "files": [files[k] for k in sorted(files) if files[k].get("path")], "scratch": skipped, "excluded": excluded}


def base_text(root: Path, change: dict, f: dict) -> str | None:
    """The file as the base has it (None: it was not there, or is not text)."""
    if f.get("status") == "added":
        return None
    p = subprocess.run(["git", "-C", str(root), "show", f"{change['base']}:./{f.get('old_path') or f['path']}"], capture_output=True)
    if p.returncode != 0 or b"\0" in p.stdout[:8000]:
        return None
    return p.stdout.decode("utf-8", "replace")


def touched(f: dict, first: int, last: int) -> bool:
    return any(a <= last and b >= first for a, b in f.get("lines") or [])
