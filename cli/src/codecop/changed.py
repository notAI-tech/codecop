"""`codecop scan --changed-since <ref>`: rank only what a change touches.

Discover still reads the whole repository: the inventory, the tables and the
call graph are only right when they are whole. What is narrowed is the rank
stage, to the call sites that are

  - in a file the change touches (`changed_file`), or
  - inside a function that is reached, through calls, from a function whose
    lines the change touches (`reached_from_changed_code`): a caller that now
    calls in a loop, or with another filter, changes what a query costs
    without touching the file the query is in, or
  - reading a table whose CREATE TABLE statement in the repository the change
    touches (`table_definition_changed`): a new sorting key or a dropped
    index changes the cost of every query on the table, with no query edited.

"The change" is everything between the merge base of HEAD and the ref and the
working tree: the commits of the branch plus what is not committed yet, in the
files git tracks (discover reads only those).

What this cannot see, and so does not claim: a query whose cost changes because
of a changed constant read in another file or a changed config value; a table
changed by an ALTER in a migration file (only the CREATE TABLE statement
discover found is tied to the table); and calls the call graph could not link
(reflection, dependency injection it has no rule for). Functions are followed
up to MAX_HOPS calls down from the changed one.

The scope is recorded in rank.json (`scope`), so coverage counts the call sites
it left out as `unchanged`, and a partial run can be told from a full one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import deque
from pathlib import Path

MAX_HOPS = 10
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

# The scope of the scan running in this process. Set by `codecop scan --changed-since`, read by the rank
# stage. Kept in memory, not in a file: a file left behind would silently narrow a later full run.
ACTIVE: dict | None = None
_CACHE: dict[tuple, dict] = {}


class ChangedError(RuntimeError):
    pass


def _git(root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    except OSError as exc:
        raise ChangedError(f"git is not available: {exc}") from exc
    if proc.returncode != 0:
        raise ChangedError((proc.stderr or proc.stdout).strip().splitlines()[-1] if (proc.stderr or proc.stdout).strip() else "git failed")
    return proc.stdout


def changed_lines(root: Path, ref: str) -> tuple[str, dict[str, list[tuple[int, int]]]]:
    """(merge base, {file: [(first line, last line)]}) for everything changed since the merge base with `ref`.

    Lines are those of the working tree. A place where lines were only removed counts as the line it
    happened at, so the function around a deletion is a changed function. Deleted files are left out
    (they hold no call site any more). A file git does not track yet is not here, and not in the
    inventory either: discover reads tracked files. Paths are relative to `root`, which may be a
    directory inside the git repository."""
    try:
        base = _git(root, "merge-base", ref, "HEAD").strip()
    except ChangedError as exc:
        raise ChangedError(
            f"no merge base between HEAD and `{ref}` ({exc}). Is the ref fetched? In CI, check out with full history "
            f"(actions/checkout `fetch-depth: 0`) or fetch the base branch first.") from exc
    files: dict[str, list[tuple[int, int]]] = {}
    current = None
    # --relative: paths as seen from `root`, and only what is under it
    body = 0        # lines of the current hunk still to skip: a changed line may itself start with `+++ ` or `@@`
    for line in _git(root, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--relative", "-M", base, "--", ".").splitlines():
        if body > 0:
            if not line.startswith("\\"):       # "\ No newline at end of file" is not one of the counted lines
                body -= 1
            continue
        if line.startswith("+++ "):
            name = line[4:].strip()
            current = None if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            if current is not None:
                files.setdefault(current, [])
            continue
        m = HUNK.match(line)
        if m:
            old_count = int(m.group(1)) if m.group(1) is not None else 1
            start, count = int(m.group(2)), int(m.group(3)) if m.group(3) is not None else 1
            body = old_count + count
            if current is not None:
                first = max(start, 1)
                files[current].append((first, first + max(count, 1) - 1))
    return base, files


_GRAPHS: dict[tuple, tuple] = {}


def graph(root: Path, files: list[str]):
    """(index, languages, callers by function id) of `files`, built once per process; raises when it cannot be built."""
    from .discover import LANG_BY_EXT
    from .discover import origins

    key = (str(root), tuple(files))
    if key not in _GRAPHS:
        by_lang: dict[str, list[str]] = {}
        for f in files:
            lang = LANG_BY_EXT.get(os.path.splitext(f)[1])
            if lang:
                by_lang.setdefault(lang, []).append(f)
        ix, langs, _entries, callers = origins.build(root, by_lang, origins.load_entry_rules())
        _GRAPHS.clear()
        _GRAPHS[key] = (ix, langs, callers)
    return _GRAPHS[key]


def last_graph():
    """The graph the scope was computed with (the hunts' scope reads it), then freed; None when none is kept."""
    got = next(iter(_GRAPHS.values()), None)
    _GRAPHS.clear()
    return got


def _reached(root: Path, files: list[str], changed: dict[str, list[tuple[int, int]]], sites: list[dict]) -> tuple[set[str], int, bool]:
    """(ids of sites inside functions reached from changed functions, changed functions, whether a graph was built)."""
    try:
        ix, langs, callers = graph(root, files)
    except Exception:       # no grammar, or a parse the graph cannot survive: fall back to changed files alone, and say so
        return set(), 0, False
    start: set[int] = set()
    for name, ranges in changed.items():
        for fn in ix.by_file.get(name, ()):
            if fn.module:
                continue        # the whole file as one pseudo function: its sites are in scope as `changed_file` already
            if any(fn.start <= last and fn.end >= first for first, last in ranges):
                start.add(fn.id)
    callees: dict[int, list[int]] = {}
    for callee, who in callers.items():
        for caller in who:
            callees.setdefault(caller, []).append(callee)
    depth = {fid: 0 for fid in start}
    todo = deque(start)
    while todo:
        fid = todo.popleft()
        if depth[fid] >= MAX_HOPS:
            continue
        for nxt in callees.get(fid, ()):
            if nxt not in depth:
                depth[nxt] = depth[fid] + 1
                todo.append(nxt)
    hit: set[str] = set()
    for s in sites:
        if s.get("language") not in langs or not s.get("id"):
            continue
        fn = ix.at_line(s["file"], s["line"])
        while fn is not None:           # a query in a closure belongs to the function around it too
            if fn.id in depth and not fn.module:
                hit.add(s["id"])
                break
            fn = fn.lex
    return hit, len(start), True


def tables_changed(inventory: dict, changed: dict[str, list[tuple[int, int]]]) -> set[str]:
    """Names (without database) of the tables whose definition the change touches. A definition runs from the
    line discover found it at to the line before the next definition in the same file."""
    by_file: dict[str, list[tuple[int, str]]] = {}
    for t in inventory.get("tables") or []:
        for at in t.get("defined_at") or []:
            file, _, line = str(at).rpartition(":")
            if file and line.isdigit():
                by_file.setdefault(file, []).append((int(line), str(t.get("name") or "").split(".")[-1]))
    hit: set[str] = set()
    for file, defs in by_file.items():
        ranges = changed.get(file)
        if not ranges:
            continue
        defs.sort()
        for i, (line, name) in enumerate(defs):
            end = defs[i + 1][0] - 1 if i + 1 < len(defs) else float("inf")
            if name and any(first <= end and last >= line for first, last in ranges):
                hit.add(name)
    return hit


REASONS = ("changed_file", "reached_from_changed_code", "table_definition_changed")


def compute(root: Path, inventory: dict, ref: str, include: list[str] | None = None) -> dict:
    """The scope of a change: which call sites of `inventory` it can affect, and why each is in."""
    from .discover import list_files

    root = root.resolve()
    base, changed = changed_lines(root, ref)
    sites = inventory.get("call_sites") or []
    # The second engine of a multi-engine scan asks the same question: answer it once per process.
    key = (str(root), ref, base, repr(sorted(changed.items())), inventory.get("generated_at"), len(sites), tuple(include or ()))
    if key in _CACHE:
        return _CACHE[key]
    in_files = {s["id"] for s in sites if s.get("id") and s["file"] in changed}
    files = list_files(root)
    if include:
        files = [f for f in files if any(f == p or f.startswith(p.rstrip("/") + "/") for p in include)]
    reached, functions, graph = _reached(root, files, changed, sites) if changed else (set(), 0, True)
    reasons = {i: "changed_file" for i in in_files}
    for i in reached - in_files:
        reasons[i] = "reached_from_changed_code"
    tables = tables_changed(inventory, changed)
    for s in sites:
        if s.get("id") and s["id"] not in reasons and any(str(t).split(".")[-1] in tables for t in s.get("tables") or []):
            reasons[s["id"]] = "table_definition_changed"
    head = ""
    try:
        head = _git(root, "rev-parse", "HEAD").strip()
    except ChangedError:
        pass
    scope = {
        "mode": "changed_since", "ref": ref, "base": base, "head": head,
        "files_changed": len(changed), "functions_changed": functions, "tables_changed": sorted(tables),
        "call_graph": graph, "max_hops": MAX_HOPS, "sites_total": len(sites), "sites": len(reasons),
        "by_reason": {r: sum(1 for v in reasons.values() if v == r) for r in REASONS},
        "site_ids": sorted(reasons), "reasons": reasons,
    }
    _CACHE[key] = scope
    return scope


def activate(root: Path, inventory: dict, ref: str, include: list[str] | None = None) -> dict:
    global ACTIVE
    ACTIVE = compute(root, inventory, ref, include)
    return ACTIVE


def clear() -> None:
    global ACTIVE
    ACTIVE = None
    _GRAPHS.clear()


def restrict(inventory: dict) -> dict:
    """The inventory the rank stage plans from: all of it, or, in a --changed-since scan, the call sites in scope.
    Tables and entry points stay whole: the agent still needs every definition."""
    if ACTIVE is None:
        return inventory
    keep = set(ACTIVE["site_ids"])
    return {**inventory, "call_sites": [s for s in inventory.get("call_sites") or [] if s.get("id") in keep]}


def keeps(site_id) -> bool:
    """Whether a call site is in this scan's scope: always, unless a --changed-since scan left it out."""
    return ACTIVE is None or site_id in set(ACTIVE["site_ids"])


def stamp(rank_result: dict) -> dict:
    """Record the scope in rank.json, so everything read from it later knows the run was partial."""
    if ACTIVE is not None:
        rank_result["scope"] = {k: v for k, v in ACTIVE.items() if k != "reasons"}
    return rank_result


SCOPE_FILE = "scope.json"


def record(out_dir: Path) -> None:
    """Write the active scope beside the scan's results (scope.json), or remove the one a scoped scan left when this scan
    is a full one. rank.json carries the scope only when the rank stage ran: a scan without the agent has no rank stage,
    and `codecop ci compare` must still know the scan was scoped to the change (and to what)."""
    path = out_dir / SCOPE_FILE
    if ACTIVE is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps(stamp({}), indent=1, ensure_ascii=False))


def scope_of(out_dir: Path) -> dict | None:
    """The scope recorded by the scan that wrote this out dir (or any engine directory under it); None for a full scan."""
    for path in [out_dir / "rank.json", *sorted(out_dir.glob("*/rank.json")), out_dir / SCOPE_FILE, *sorted(out_dir.glob("*/" + SCOPE_FILE))]:
        try:
            scope = json.loads(path.read_text()).get("scope")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(scope, dict) and scope.get("mode") == "changed_since":
            return scope
    return None


def describe(scope: dict) -> str:
    by = scope["by_reason"]
    text = (f"{scope['sites']:,} of {scope['sites_total']:,} call sites are in scope: {by['changed_file']:,} in the "
            f"{scope['files_changed']:,} changed files, {by['reached_from_changed_code']:,} reached from "
            f"{scope['functions_changed']:,} changed functions")
    if scope.get("tables_changed"):
        text += f", {by.get('table_definition_changed', 0):,} reading {len(scope['tables_changed']):,} tables whose definition changed"
    return text + ("" if scope["call_graph"] else " (the call graph could not be built: changed files only)")
