"""Build a caller graph from selected blobs, without checking out either PR revision.

Git supplies the file manifest and a reverse-reference prefilter. Only the existing
origins linker can create an edge. A missing caller outside the slice is unknown.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .. import filecache
from ..discover import BUILD_NAMES, SKIP_DIRS, _drop_build_output
from . import change


def _manifest(root, sha):
    if sha:
        raw = change.git(root, "ls-tree", "-rz", sha)
        paths = {}
        for row in raw.split("\0"):
            info, _, path = row.partition("\t")
            if info.startswith("100"):
                paths[path] = info.split()[-1]
    else:
        names = change.git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        paths = {p: "" for p in names.split("\0") if p}
    keep = [p for p in paths if change.graph_reads(p) and not (set(Path(p).parts) & (SKIP_DIRS - BUILD_NAMES))]
    return {p: paths[p] for p in _drop_build_output(keep)}


def _copy(root, dest, paths, manifest, sha):
    """Use blob IDs, never checkout paths or Git filters, for committed code."""
    if not sha:
        for rel in paths:
            src = root / rel
            if src.resolve() == src and src.is_file():
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(src.read_bytes())
        return
    with subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for rel in paths:
            oid = manifest[rel]
            proc.stdin.write(oid.encode() + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise change.ChangeError("Failed to read a source blob")
            data = proc.stdout.read(int(header[2]))
            if proc.stdout.read(1) != b"\n":
                raise change.ChangeError("Incomplete source blob")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def _references(root, sha, names, files):
    """Fixed-word Git lookup only. A text match never counts as a caller."""
    if not names:
        return set()
    args = ["git", "-C", str(root), "grep", "-IlzwE", "-e", "|".join(sorted(names)), sha or "--untracked", "--"]
    args += sorted({"*" + Path(path).suffix for path in files})
    proc = subprocess.run(args, capture_output=True, timeout=2)
    if proc.returncode not in (0, 1):
        raise change.ChangeError("Caller search failed")
    prefix = sha + ":" if sha else ""
    return {p.removeprefix(prefix) for p in proc.stdout.decode(errors="replace").split("\0") if p}


def graph_at(root, sha, cache, repo, ranges, side, scope_files, settings):
    room = int(settings["max_resolve_files"])
    manifest = _manifest(root, sha)
    changed = {p for p in manifest if ranges.get(p, {}).get(side)}
    if not changed:
        return {"functions": [], "entries": [], "scope": {"parsed": 0, "omitted": 0}}
    selected = changed | (set(scope_files) & manifest.keys())
    target = cache / "slices" if cache and sha else None
    with tempfile.TemporaryDirectory(prefix="codecop-logic-") as tmp:
        dest = Path(tmp) / "repo"
        dest.mkdir()
        loaded = set()

        def build(paths):
            files = sorted(paths)
            if target:
                # An unrelated commit can reuse a slice. Never reuse numeric function IDs
                # across slices, or merge linked graphs from incompatible file sets.
                key = json.dumps([filecache.stamp(), repo, [(p, manifest[p]) for p in files]])
                saved = target / (hashlib.sha256(key.encode()).hexdigest() + ".json")
                if saved.exists():
                    try:
                        doc = json.loads(saved.read_text())
                        if isinstance(doc, dict) and all(isinstance(doc.get(k), list) for k in ("functions", "entries")):
                            return doc
                    except (ValueError, OSError):
                        pass
            _copy(root, dest, sorted(paths - loaded), manifest, sha)
            loaded.update(paths)
            doc = change._build(dest, repo, files)
            if target:
                target.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=target, delete=False) as out:
                    json.dump(doc, out)
                os.replace(out.name, saved)
            return doc

        doc = build(changed)
        # Search externally visible names of local callers too. An edit to
        # a private helper can reach another module through its public wrapper.
        functions = {f["id"]: f for f in doc["functions"]}
        frontier = [f["id"] for f in change.changed_functions(doc, ranges, side)]
        visited = set()
        names = set()
        while frontier:
            fid = frontier.pop()
            if fid in visited or fid not in functions:
                continue
            visited.add(fid)
            fn = functions[fid]
            if not fn["module"] and re.fullmatch(r"[A-Za-z_]\w*", fn["name"]):
                names.add(fn["name"])
            frontier.extend(fn["callers"])
        # Do not turn broad changes or common tokens into tree-wide content scans.
        # A selective lookup is supplemental to the proof and module scope.
        terms = {name for name in names if len(name) >= 7}
        reason = ""
        if len(terms) > 12:
            reason = "broad symbol set"
            terms = set()
        elif terms != names:
            reason = "short symbols"
        try:
            refs = _references(root, sha, terms, manifest) & manifest.keys()
        except (change.ChangeError, subprocess.TimeoutExpired):
            refs = set()
            reason = "symbol lookup stopped"
        folders = {Path(p).parent for p in changed}
        sizes = Counter(Path(p).parent for p in manifest)
        broad = set()
        for path in manifest:
            if path in selected:
                continue
            folder = Path(path).parent
            if folder in folders and folder != Path(".") and settings["resolve_siblings"]:
                if sizes[folder] <= int(settings["max_sibling_files"]):
                    refs.add(path)
                else:
                    broad.add(path)
            if Path(path).stem in ("index", "__init__", "mod", "main", "routes", "router", "lib"):
                if any(folder in d.parents or folder == d for d in folders):
                    refs.add(path)
        refs.difference_update(selected)
        selected.update(sorted(refs)[:max(0, room)])
        if selected != changed:
            doc = build(selected)
        doc["scope"] = {"parsed": len(selected), "omitted": len((refs | broad) - selected),
                        "candidates": len(manifest), "lookup_skipped": reason}
        return doc
