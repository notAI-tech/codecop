"""Distinguish a product's commands from scripts run by a developer."""
from __future__ import annotations

import hashlib
import json
import tomllib
from collections import defaultdict
from pathlib import Path


def _data(root: Path, rel: Path) -> bytes:
    path = root / rel
    try:
        if any(part.startswith(".env") or part.endswith((".key", ".pem")) for part in rel.parts):
            return b""
        if path.resolve() == path and path.is_relative_to(root) and path.is_file() and path.stat().st_size <= 1_000_000:
            return path.read_bytes()
    except (OSError, RuntimeError):
        pass
    return b""


def _targets(manifest: str, data: bytes) -> set[str]:
    try:
        if manifest == "package.json":
            bins = json.loads(data).get("bin", {})
            paths = bins.values() if isinstance(bins, dict) else [bins]
            return {Path(p).as_posix() for p in paths if isinstance(p, str)}
        cfg = tomllib.loads(data.decode())
        project = cfg.get("project", {})
        poetry = cfg.get("tool", {}).get("poetry", {})
        targets = set()
        for commands in [project.get("scripts"), project.get("gui-scripts"), poetry.get("scripts")]:
            for entry in (commands or {}).values():
                if isinstance(entry, dict):
                    entry = entry.get("reference")
                if isinstance(entry, str) and ":" in entry:
                    module = entry.split(":")[0].strip().replace(".", "/")
                    targets.update(prefix + module + suffix for prefix in ("", "src/") for suffix in (".py", "/__init__.py"))
        return targets
    except (ValueError, AttributeError, RecursionError):
        return set()


def _installed_commands(root: Path) -> set[str]:
    """Exact package source-to-bin mappings only. Never expand globs or run packaging scripts."""
    folder = root / "debian"
    if not folder.is_dir() or folder.is_symlink():
        return set()
    result = set()
    for manifest in [folder / "install", *sorted(folder.glob("*.install"))[:128]]:
        for line in _data(root, manifest.relative_to(root)).decode(errors="replace").splitlines():
            fields = line.partition("#")[0].split()
            if len(fields) < 2 or fields[-1].strip("/") not in {"usr/bin", "usr/sbin", "bin", "sbin"}:
                continue
            result.update(source.removeprefix("./") for source in fields[:-1])
    return result


def published(root: Path, starts: set[str]) -> set[str]:
    """Match traced command modules to their nearest package, including packages in a monorepo."""
    root = root.resolve()
    targets = {}
    result = starts & _installed_commands(root) if starts else set()
    for file in starts:
        path = Path(file)
        if path.suffix not in {".py", ".js", ".cjs", ".mjs", ".ts", ".cts", ".mts"}:
            continue
        manifest = "pyproject.toml" if path.suffix == ".py" else "package.json"
        for folder in path.parents:
            rel = folder / manifest
            if rel not in targets:
                data = _data(root, rel)
                targets[rel] = _targets(manifest, data) if data else None
            if targets[rel] is not None:
                if path.relative_to(folder).as_posix() in targets[rel]:
                    result.add(file)
                break
    return result


def questions(root: Path, sites: list[dict]) -> dict:
    """Unpublished CLI paths need evidence from documentation or packaging. Ask once per query file."""
    rows = defaultdict(set)
    for site in sites:
        if site.get("role") != "script" or site.get("role_basis") != "entry_point":
            continue
        for o in site.get("origins") or []:
            # Discovery also assigns a synthetic CLI to arbitrary Python
            # module-level statements. Only ask about traced commands here.
            if o.get("kind") == "cli" and o.get("file") and o.get("name") != f"python {o['file']}":
                rows[site["file"]].add((o["file"], o.get("line") or 0, str(o.get("name") or "")[:80]))
    if not rows:
        return {}
    root = root.resolve()
    hashes = {}

    def digest(path):
        if path not in hashes:
            hashes[path] = hashlib.sha256(_data(root, path)).hexdigest()
        return hashes[path]

    out = {}
    for file in sorted(rows)[:32]:
        entries = sorted(rows[file])
        commands = [f"{path}:{line} {name}" for path, line, name in entries[:5]]
        deps = {Path(file), *(Path(e[0]) for e in entries)}
        for folder in {d for p in deps for d in p.parents}:
            deps.update(folder / name for name in ("README.md", "pyproject.toml", "package.json", "setup.cfg", "Cargo.toml"))
        key = hashlib.sha256(json.dumps([entries, [digest(p) for p in sorted(deps)]]).encode()).hexdigest()
        out[file] = {"commands": commands, "key": key}
    return out
