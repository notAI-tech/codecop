"""Pin Git changes without checking out the reviewed branch or following links."""
import fnmatch
import os
import re
import stat
import subprocess
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from .contracts import File, Mode, Ref, Scope, digest

_PRIVATE = (".env*", ".git", ".ssh", ".aws", ".netrc", ".npmrc", ".pypirc",
            "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
            "*credential*", "*secret*", "token*", "*.token", "keys", "*.crt", "*.der",
            ".gnupg", ".docker", ".kube", ".yarnrc*", "*password*", "*private_key*",
            "*token.json", "*token.txt", "*key.json", "*key.txt", "*.jks")


def _safe(path: str) -> bool:
    return path.isprintable() and all(part not in ("", ".", "..") and
               not any(fnmatch.fnmatchcase(part.lower(), p) for p in _PRIVATE)
               for part in path.split("/"))


def _git(root, *args, data=None, literal=True):
    """literal=False only where the pathspecs are CodeCop's own constants: it lets them exclude by pattern."""
    return subprocess.check_output(
        ["git", *(["--literal-pathspecs"] if literal else []), "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", root, *args],
        input=data, stderr=subprocess.PIPE, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})


def _read(root, name):
    """Open each component relative to its parent, refusing symlinks."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = name.split("/")
        for part in parts[:-1]:
            parent = fd
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=fd), "rb") as f:
            mode = os.fstat(f.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("not a regular file")
            return ("100755" if mode & stat.S_IXUSR else "100644"), f.read(LIMIT + 1)
    finally:
        os.close(fd)


LIMIT = 2 * 1024 * 1024
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")


def _pin(root, name):
    return _git(root, "rev-parse", "--verify", "--end-of-options", name + "^{commit}").decode().strip()


def default_base(root: Path) -> str:
    remotes = _git(root, "remote").decode().splitlines()
    defaults = [f"refs/remotes/{r}/HEAD" for r in sorted(remotes, key=lambda r: r != "origin")]
    for name in (*defaults, "main", "master"):
        try:
            return _pin(root, name)
        except subprocess.CalledProcessError:
            pass
    # The parent of the first commit unique to this branch is the fork.
    branch = _git(root, "branch", "--show-current").decode().strip()
    if branch:
        history = _git(root, "rev-list", "--first-parent", "--boundary", "HEAD", "--not",
                       "--exclude=" + branch, "--branches", "--remotes")
        for line in history.splitlines():
            if line.startswith(b"-"):
                return line[1:].decode()
    try:
        return _pin(root, "HEAD^")
    except subprocess.CalledProcessError:
        return _pin(root, "HEAD")


def _status(root):
    return _git(root, "status", "--porcelain", "-z", "-uall", "--no-renames",
                "--ignore-submodules=all")


def fingerprint(root: Path) -> str:
    head = _pin(root, "HEAD")
    raw = _status(root)
    stats = []
    for row in raw.split(b"\0"):
        if row and _safe(name := os.fsdecode(row[3:])):
            try:
                info = (Path(root) / name).lstat()
                stats.append((info.st_size, info.st_mtime_ns))
            except OSError:
                stats.append(None)
    return head + "+" + digest((sha256(raw).hexdigest(), stats))


def _entry(root, revision, path):
    raw = _git(root, "ls-tree", "-lz", revision, "--", path)
    if not raw:
        raise FileNotFoundError(path)
    mode, kind, oid, size = raw.split(b"\t", 1)[0].split()
    if kind != b"blob" or not mode.startswith(b"100"):
        raise ValueError("unreadable or non-regular file")
    if int(size) > LIMIT:
        raise ValueError("large file")
    return oid


def read(root: Path, path: str, revision: str | None = None) -> bytes:
    """Supply scope.head for pinned reads or scope.merge_base for before refs."""
    if not _safe(path):
        raise ValueError("private or unsafe path")
    if revision:
        return _git(root, "cat-file", "blob", _entry(root, revision, path))
    data = _read(root, path)[1]
    if len(data) > LIMIT:
        raise ValueError("large file")
    return data


def ref(root: Path, path: str, line: int, revision: str | None = None) -> Ref:
    data = read(root, path, revision)
    # Zero denotes a citation to the whole file.
    if not 1 <= line <= data.count(b"\n") + bool(data and not data.endswith(b"\n")):
        line = 0
    return Ref(path, line, sha256(data).hexdigest())


def _file(root, revisions, path, status):
    new, deleted = status in ("A", "??"), status == "D"
    fingerprint_ = ""
    try:
        if not _safe(path):
            raise ValueError("private or unsafe path")
        if deleted:
            if b"\0" in read(root, path, revisions[0]):
                raise ValueError("binary file")
            return File(path, "", deleted=True)
        if not new:
            _entry(root, revisions[0], path)
        data = read(root, path, revisions[1] if len(revisions) == 2 else None)
        fingerprint_ = sha256(data).hexdigest()
        if b"\0" in data:
            raise ValueError("binary file")
        if new:
            count = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
            ranges = ((1, count),) if count else ()
        else:
            ranges = ()
        return File(path, fingerprint_, ranges, new)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "unreadable or non-regular file"
        if reason == "large file":  # git's object id, so a later round knows whether it changed; never read here
            try:
                fingerprint_ = "git:" + _git(root, *(("rev-parse", f"{revisions[1]}:{path}") if len(revisions) == 2
                                                    else ("hash-object", "--no-filters", "--", path))).decode().strip()
            except subprocess.CalledProcessError:
                pass
        return File(path, fingerprint_, (), new, deleted, reason)


def _ranges(root, revisions, files):
    """Batch bounded inputs. Git emits raw paths in patch order, even for quoted names."""
    selected = [f.path for f in files if not (f.new or f.deleted or f.skipped)]
    hunk = rb"^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@"
    updated = {}
    for offset in range(0, len(selected), 8):
        paths = selected[offset:offset + 8]
        raw = _git(root, *_DIFF, "--patch-with-raw", "-z", "-U0", *revisions, "--", *paths)
        if not raw:
            continue
        header, patches = raw.split(b"\0\0", 1)
        names = header.split(b"\0")[1::2]
        for name, patch in zip(names, re.split(rb"^diff --git ", patches, flags=re.M)[1:], strict=True):
            ranges = tuple((int(start), int(start) + int(n or 1) - 1)
                           for start, n in re.findall(hunk, patch, re.M)
                           if n != b"0")
            updated[os.fsdecode(name)] = (ranges, "binary file" if b"\nBinary files " in patch else "")
    for file in files:
        if file.path in updated:
            ranges, reason = updated[file.path]
            file = replace(file, ranges=ranges, skipped=reason)
        yield file


def snapshot(root: Path, base: str, mode: Mode, head: str | None = None, *,
             project: str = "", destination: str = "local", repo: str = "",
             branch: str = "") -> Scope:
    from .home import repository

    root = Path(root).resolve()
    if _git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("expected repository root")
    if mode == "working" and head is not None:
        raise ValueError("working mode follows HEAD")
    if not branch and head in (None, "HEAD"):
        branch = _git(root, "branch", "--show-current").decode().strip()
    if not branch.strip() or branch == "pinned":
        raise ValueError("supply the PR number or head branch")
    target, tip = _pin(root, base), _pin(root, head or "HEAD")
    merge = _git(root, "merge-base", target, tip).decode().strip()
    repo = repo or repository(root)
    revisions = (merge, tip) if mode == "committed" else (merge,)
    raw = _git(root, *_DIFF, "--name-status", "-z", *revisions, "--")
    fields = iter(os.fsdecode(raw).split("\0")[:-1])
    changes = {path: status for status, path in zip(fields, fields)}
    status = _status(root) if mode == "working" else b""
    dirty = {}
    for entry in status.split(b"\0"):
        if not entry:
            continue
        code, name = entry[:2], os.fsdecode(entry[3:])
        if b"U" in code or code in (b"AA", b"DD"):
            raise ValueError("resolve index conflicts before snapshot")
        if code == b"??":
            changes[name] = "M" if changes.get(name) == "D" else "??"
        dirty[name] = code.decode()
    files = tuple(_file(root, revisions, p, changes[p]) for p in sorted(changes))
    files = tuple(_ranges(root, revisions, files))
    tree = _git(root, "rev-parse", tip + "^{tree}").decode().strip()
    if dirty:
        hashes = {f.path: f.sha256 for f in files}
        states = []
        for path in sorted(dirty):
            try:
                if not _safe(path):
                    raise ValueError
                info = (root / path).lstat()
                value = hashes.get(path) or (info.st_size, info.st_mtime_ns)
                states.append((path, info.st_mode, value))
            except (ValueError, OSError):
                states.append((path, dirty[path]))
        tree = digest((tree, states))
    return Scope(project or repo, destination, repo, str(root), branch, target, merge,
                 tip, mode, tree, files, bool(dirty))
