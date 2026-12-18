"""Compare source-level configuration reads on two committed PR revisions.

Never load a working tree, environment file or deployment. Names and safe scalar
defaults are evidence about particular reads, not the running configuration.
"""
from collections import defaultdict
from pathlib import Path
import re
import subprocess

from . import change, control_compose, control_python, control_web
from ..learnings import refuse_reason

_WEB = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".rs"}
_IGNORE = {"node_modules", "vendor", "dist", "build", "fixtures", "__tests__", "testdata", ".git"}


def _reader(path):
    file = Path(path)
    if (not re.fullmatch(r"[\w./() -]{1,400}", path) or set(file.parts) & _IGNORE
            or change.kind_of(path) in ("other", "test") or refuse_reason(path)):
        return None
    if control_compose._FILE.fullmatch(file.name):
        return control_compose.extract
    if file.suffix == ".py":
        return control_python.extract
    if file.suffix in _WEB:
        return control_web.extract


def _blob(proc, oid):
    if not oid.strip("0"):
        return b""
    proc.stdin.write(oid.encode() + b"\n")
    proc.stdin.flush()
    header = proc.stdout.readline().split()
    if len(header) != 3 or header[1] != b"blob":
        raise change.ChangeError("Missing configuration source.")
    data = proc.stdout.read(int(header[2]))
    if proc.stdout.read(1) != b"\n":
        raise change.ChangeError("Incomplete configuration source.")
    if b"\0" in data:
        raise ValueError("Binary source")
    return data


def _read(data, reader, path, opaque):
    result = defaultdict(dict)
    for kind, key, value, line in reader(path, data.decode(), opaque=opaque, strict=True):
        if len(key) > 128 or len(kind) > 100 or refuse_reason(key) or refuse_reason(kind):
            continue
        if kind == "env" and reader != control_compose.extract and key in {"PATH", "PWD", "HOME", "SHELL", "USER"}:
            continue
        service = ""
        if reader == control_compose.extract:
            service, kind = kind, "compose"
        result[kind, service, key].setdefault(value, f"{path}:{line}")
    return result


def compare(root, base, head):
    """Compare each service/file separately. Cancel unchanged reads moved between files."""
    raw = change.git(root, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, head, "--")
    entries = iter(raw.rstrip("\0").split("\0"))
    # Compare redacted literals by equality only. These tokens never leave this function.
    private = {}

    def opaque(value):
        return private.setdefault(str(value), f"custom:{len(private)}")

    rows, skipped = [], 0
    with subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for info, path in zip(entries, entries):
            reader = _reader(path)
            if not reader:
                continue
            old_mode, new_mode, old, new, _ = info[1:].split()
            if not {old_mode, new_mode} <= {"000000", "100644", "100755"}:
                continue
            try:
                pair = [_blob(proc, oid) for oid in (old, new)]
                if reader != control_compose.extract and not any(re.search(rb"env|FEATURE_FLAGS", data) for data in pair):
                    continue
                a, b = (_read(data, reader, path, opaque) for data in pair)
            except (ValueError, RecursionError, SyntaxError):
                skipped += 1
                continue
            for kind, service, key in sorted(a.keys() | b.keys()):
                left, right = a.get((kind, service, key), {}), b.get((kind, service, key), {})
                if left.keys() == right.keys():
                    continue
                # Multiple fallbacks for one name in one source are ambiguous.
                if max(len(left), len(right)) > 1:
                    skipped += 1
                    continue
                rows.append(dict(kind=kind, service=service, key=key,
                                 before=next(iter(left), ""), after=next(iter(right), ""),
                                 before_at=next(iter(left.values()), ""), after_at=next(iter(right.values()), "")))
        proc.stdin.close()
    if proc.returncode:
        raise change.ChangeError("Could not compare configuration.")
    remaining = _without_moves(rows)
    for row in remaining:
        for side in ("before", "after"):
            if row[side].startswith("custom:"):
                row[side] = "custom"
    if not _previous_names(root, base, remaining):
        skipped += 1
    return remaining, skipped


def _without_moves(rows):
    unmatched = defaultdict(list)
    moved = set()
    for i, row in enumerate(rows):
        if row["service"] or (row["before"] and row["after"]):
            continue
        key = row["kind"], row["key"], row["before"] or row["after"]
        added = bool(row["after"])
        if unmatched[key, not added]:
            moved.update([i, unmatched[key, not added].pop()])
        else:
            unmatched[key, added].append(i)
    return [r for i, r in enumerate(rows) if i not in moved]


def _previous_names(root, base, remaining):
    # A fresh read can use a name that already occurs outside the diff.
    # This lookup is only a hint, never proof of a previously active setting.
    names = {r["key"] for r in remaining if not r["before"] and r["kind"] == "env"}
    if names:
        search = subprocess.run(
            ["git", "-C", str(root), "grep", "-h", "-IwoF", "-f", "-", base, "--",
             "*.py", "*.rs", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs", "*.mts", "*.cts"],
            input="\n".join(sorted(names)) + "\n", capture_output=True, text=True, errors="replace")
        if search.returncode not in (0, 1):
            return False
        known = set(search.stdout.splitlines())
        for row in remaining:
            if row["key"] in known and not row["before"] and row["kind"] == "env":
                row["seen_before"] = True
    return True


def collect(root, doc):
    ch = doc["change"]
    if ch.get("dirty") or not ch.get("base") or not ch.get("commit"):
        return
    try:
        rows, skipped = compare(root, ch["base"], ch["commit"])
    except (OSError, change.ChangeError, UnicodeError):
        doc["_control_gap"] = "Configuration comparison unavailable."
        return
    if rows:
        doc["_controls"] = rows
    if skipped:
        doc["_control_gap"] = "Configuration comparison incomplete. Some sources or defaults were ambiguous."
