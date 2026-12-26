"""Read safe working files or pinned blobs for inventory, context and learning."""
import os
import re
import subprocess

from . import scope as git

_GENERATED = re.compile(rb"Code generated .*?DO NOT[ ]EDIT|@[g]enerated|<auto-[g]enerated|auto[g]enerated by", re.I)  # [ ]: not itself


def paths(rt, scope, changed=None):
    if changed is not None and (not changed or scope.mode == "working"):
        return dict.fromkeys(sorted(changed))
    if scope.mode == "working":
        names = git._git(rt.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return dict.fromkeys(sorted(set(os.fsdecode(names).split("\0")) - {""}))
    result = {}
    for entry in git._git(rt.root, "ls-tree", "-rz", "-l", scope.head, "--", *sorted(changed or ())).split(b"\0"):
        if entry:
            info, path = entry.split(b"\t", 1)
            mode, _, oid, size = info.split()
            result[os.fsdecode(path)] = (oid, int(size)) if mode.startswith(b"100") else ()
    return result


def excluded(path):
    if not git._safe(path):
        return "private or unsafe path"
    if set(path.split("/")[:-1]) & {"vendor", "node_modules", ".venv", "venv", "__pycache__", "third_party"}:
        return "vendored"
    if path.endswith((".min.js", ".min.css", ".map", ".pb.go", ".generated.ts")):
        return "generated"
    return ""


def reason(data):
    if len(data) > git.LIMIT:
        return "large file"
    if b"\0" in data:
        return "binary file"
    if _GENERATED.search(data[:512]):
        return "generated"
    try:
        data.decode()
    except UnicodeError:
        return "non-UTF8"
    return ""


def contents(rt, files, skipped):
    """Batch pinned blobs by object ID. Never ask git to expand a symlink."""
    with subprocess.Popen(["git", "-C", rt.root, "cat-file", "--batch"],
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as pipe:
        for path, entry in files.items():
            why = excluded(path)
            if not why:
                try:
                    if entry is None:
                        data = git.read(rt.root, path)
                    elif not entry:
                        why = "non-regular file"
                    elif entry[1] > git.LIMIT:
                        why = "large file"
                    else:
                        oid, size = entry
                        pipe.stdin.write(oid + b"\n")
                        pipe.stdin.flush()
                        if pipe.stdout.readline().split() != [oid, b"blob", str(size).encode()]:
                            raise ValueError("unavailable blob")
                        data = pipe.stdout.read(size)
                        if pipe.stdout.read(1) != b"\n":
                            raise ValueError("incomplete blob")
                    why = why or reason(data)
                except (OSError, ValueError) as exc:
                    why = str(exc) if isinstance(exc, ValueError) else "unreadable file"
            if why:
                skipped.append(f"{path}: {why}")
            else:
                yield path, data
