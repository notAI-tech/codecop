"""Use a declared workspace's own root, manifests and sibling source during package checks.

Never walk above the selected repository or follow a member link. Workspace metadata is
read as data. Only code and the small runtime manifests go into the offline harness.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import tomllib
from pathlib import Path

_MANIFEST = {"python": "pyproject.toml", "node": "package.json", "go": "go.mod"}
_INDEX = "codecop-members.json"


def _read(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    if path.stat().st_size > 2 << 20:
        raise ValueError("Workspace manifest exceeds 2 MiB")
    return path.read_text(encoding="utf-8-sig")


def _node_patterns(root):
    package = json.loads(_read(root / "package.json") or "{}")
    patterns = package.get("workspaces", [])
    if isinstance(patterns, dict):
        patterns = patterns.get("packages", [])
    # Only the packages list is used from pnpm-workspace.yaml. No settings or hooks.
    yaml = _read(root / "pnpm-workspace.yaml")
    if m := re.search(r"(?m)^packages:[ \t]*([^\n]*)\n?((?:[ \t]+[^\n]*\n?)*)", yaml):
        inline = m[1].split("#", 1)[0].strip()
        lines = inline.strip("[]").split(",") if inline else re.findall(r"(?m)^\s*-\s*([^\n#]+)", m[2])
        patterns = [s.strip().strip("'\"") for s in lines]
    return patterns


def _patterns(root: Path, lang: str) -> list[str]:
    if lang == "node":
        patterns = _node_patterns(root)
    elif lang == "python":
        doc = tomllib.loads(_read(root / "pyproject.toml"))
        ws = doc.get("tool", {}).get("uv", {}).get("workspace", {})
        patterns = ws.get("members", []) + ["!" + p for p in ws.get("exclude", [])]
    elif lang == "go":
        patterns = []
        block = False
        for line in _read(root / "go.work").splitlines():
            line = line.partition("//")[0].strip()
            if line == "use (":
                block = True
            elif line == ")":
                block = False
            elif line and (block or line.startswith("use ")):
                patterns.append(line.removeprefix("use ").strip().strip('"'))
    else:
        return []
    if not isinstance(patterns, list) or len(patterns) > 512 or any(not isinstance(p, str) or len(p) > 512 for p in patterns):
        raise ValueError("Unsupported workspace declaration")
    return patterns


def _matches(parts, pattern):
    # Component-wise matching keeps packages/* from pulling in nested fixtures.
    paths = pattern.removeprefix("./").rstrip("/").split("/")
    positions = {0}
    for glob in paths:
        if not positions:
            return False
        if glob == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatch.fnmatchcase(parts[i], glob)}
    return len(parts) in positions


def _included(rel: Path, patterns: list[str]) -> bool:
    return any(_matches(rel.parts, p) for p in patterns if not p.startswith("!")) and not any(
        _matches(rel.parts, p[1:]) for p in patterns if p.startswith("!"))


def base(root: Path, member: Path, lang: str) -> Path:
    if not member.is_relative_to(root) or lang not in _MANIFEST:
        return member
    parent = member
    while parent != root:
        parent = parent.parent
        try:
            if _included(member.relative_to(parent), _patterns(parent, lang)):
                return parent
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            continue  # an invalid parent manifest must not disable a standalone package
    return member


def members(root: Path, lang: str) -> list[Path]:
    """Return declared member directories relative to root, excluding the root itself."""
    from .generalpackage import _regular, _safe, _SKIP
    try:
        patterns = _patterns(root, lang)
    except (ValueError, TypeError, AttributeError, RecursionError) as e:
        raise ValueError("Cannot parse workspace manifest") from e
    if not patterns:
        return []
    selected = []
    # Traverse only directories that could lead to a member. Reject symlinks before descent.
    for count, (d, dirs, _) in enumerate(os.walk(root)):
        if count >= 10000:
            raise ValueError("Too many workspace directories")
        rel = Path(d).relative_to(root)
        dirs[:] = [n for n in dirs if n not in _SKIP and _safe(n) and not (Path(d) / n).is_symlink()
                   and any("**" in p or _matches((rel / n).parts, "/".join(p.removeprefix("./").split("/")[:len(rel.parts)+1]))
                           for p in patterns if not p.startswith("!"))]
        if rel.parts and _included(rel, patterns) and _regular(Path(d) / _MANIFEST[lang]):
            selected.append(rel)
            if len(selected) > 128:
                raise ValueError("Workspace exceeds 128 members")
    return sorted(selected)


def sources(base: Path, lang: str, limit: int) -> dict[str, str] | None:
    """Preserve directory layout and metadata so the standard runtime resolves local imports."""
    from .generalpackage import _regular, _safe, _SKIP, _SUFFIXES
    if lang not in _MANIFEST:
        return None
    packages = members(base, lang)
    if not packages:
        return None
    files = {}
    metadata = {"node": {"package.json"}, "python": set(), "go": {"go.mod", "go.sum"}}[lang]
    at_root = _regular(base / _MANIFEST[lang])
    if lang == "go":
        metadata |= {"go.work", "go.work.sum", "vendor/modules.txt"}
    directories = set(packages) | {Path(".")}
    for d, dirs, names in os.walk(base):
        rel = Path(d).relative_to(base)
        inside = at_root or any(rel.is_relative_to(p) for p in packages)
        def include_dir(name):
            child = rel / name
            if name in _SKIP or not _safe(name) or (base / child).is_symlink():
                return False
            if any(p.is_relative_to(child) for p in packages):
                return True
            # Do not stage a neighbouring package just because it shares a parent.
            return inside and not _regular(base / child / _MANIFEST[lang])

        dirs[:] = sorted(n for n in dirs if include_dir(n))
        for name in sorted(names):
            path = Path(d) / name
            if not _safe(name) or not _regular(path):
                continue
            key = (rel / name).as_posix()
            if not ((rel in directories and name in metadata) or key in metadata or (inside and name.endswith(_SUFFIXES[lang]))):
                continue
            if name.endswith(("_test.go", ".d.ts", ".test.ts", ".test.js", ".spec.ts", ".spec.js")):
                continue
            limit -= path.stat().st_size
            if limit < 0 or len(files) >= 4000:
                raise ValueError("Workspace exceeds the exec input limit")
            files[key] = path.read_bytes().decode("utf-8")
    if lang != "go":
        files[_INDEX] = json.dumps([p.as_posix() for p in packages])
    return files


def go_target(rel: str, files: dict) -> tuple[str, str]:
    target = Path(rel)
    for parent in target.parents:
        name = (parent / "go.mod").as_posix()
        if name in files:
            return name, target.relative_to(parent).as_posix()
    raise ValueError("Go package has no module manifest")
