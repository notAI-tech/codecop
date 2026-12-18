"""Prepare a Node package's declared dependencies before offline verification.

Share the frontend installer and private-registry handling, but stage only manifests.
The isolated child sees a read-only dependency tree separate from the tested source.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from . import exec as X
from . import depvolume, uirender, workspaces
from .uirender import npmrc, stage

_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_LOCK = threading.Lock()


def _inputs(base: Path) -> tuple[str, dict, list[Path]]:
    files = []
    for name in ("package.json", *dict(stage.LOCKFILES)):
        p = base / name
        if p.is_symlink() or (p.is_file() and p.stat().st_size > 16 << 20):
            raise ValueError("Node dependency file is a link or exceeds 16 MiB")
        if p.is_file():
            files.append(Path(name))
    members = workspaces.members(base, "node")
    have_root = Path("package.json") in files
    if not have_root and not members:
        return "", {}, []
    try:
        package = json.loads((base / "package.json").read_bytes()) if have_root else {"private": True}
    except (ValueError, RecursionError) as e:
        raise ValueError("Cannot read package.json") from e
    if not isinstance(package, dict):
        raise ValueError("Invalid package.json")
    requested = str(package.get("packageManager", "")).split("@")[0]
    managers = dict(stage.LOCKFILES)
    locks = [p for p in files if p.name in managers]
    manager = managers[locks[0].name] if locks else "npm"
    if requested in X.NODE_MANAGERS and (not locks or any(managers[p.name] == requested for p in locks)):
        manager = requested
    inputs = [p for p in files if p.name == "package.json" or managers[p.name] == manager]
    if members and (base / "pnpm-workspace.yaml").is_file() and not (base / "pnpm-workspace.yaml").is_symlink():
        if not locks and not requested:
            manager = "pnpm"
        if manager == "pnpm":
            inputs.append(Path("pnpm-workspace.yaml"))
    inputs.extend(rel / "package.json" for rel in members)
    if sum((base / p).stat().st_size for p in inputs) > 32 << 20:
        raise ValueError("Node workspace manifests exceed 32 MiB")
    return manager, package, inputs


def identity(base: Path) -> str:
    manager, _, files = _inputs(base)
    rc = npmrc.load({})
    h = hashlib.sha256(json.dumps([manager, X.NODE_INSTALL_SCRIPT, rc["meta"]], sort_keys=True).encode())
    for p in files:
        h.update(p.as_posix().encode() + b"\0" + (base / p).read_bytes())
    return h.hexdigest()


def _manifest(package: dict, local=(), members=()) -> bytes:
    # No scripts, registry configuration or executable package manager plugins.
    doc = {k: package[k] for k in ("name", "version", "private", "packageManager", *_FIELDS, "peerDependenciesMeta",
                                    "overrides", "resolutions", "pnpm") if k in package}
    if members:
        doc["workspaces"] = list(members)
    if "pnpm" in doc:
        config = doc.pop("pnpm")
        if isinstance(config, dict) and "overrides" in config:
            doc["pnpm"] = {"overrides": config["overrides"]}
    tables = [doc.get(k, {}) for k in (*_FIELDS, "overrides", "resolutions")]
    tables.append(doc.get("pnpm", {}).get("overrides", {}))
    while tables:
        deps = tables.pop()
        if not isinstance(deps, dict):
            raise ValueError("Invalid dependencies in package.json")
        for name, spec in deps.items():
            if name in local and isinstance(spec, str) and re.fullmatch(r"workspace:[\d .^~|*+<>=-]+", spec):
                continue
            if isinstance(spec, dict):  # npm nested overrides
                tables.append(spec)
            elif not isinstance(spec, str) or not re.fullmatch(r"(?:npm:(?:@[\w.-]+/)?[\w.-]+@)?[$\w .^~|*+<>=-]*", spec):
                raise ValueError("Node package needs a workspace, path or non-registry dependency")
    try:
        return json.dumps(doc).encode()
    except RecursionError as e:
        raise ValueError("Invalid dependencies in package.json") from e


def _packages(base, package, files):
    packages = {"package.json": package}
    for path in files:
        if len(path.parts) == 1:
            continue
        try:
            doc = json.loads((base / path).read_bytes())
        except (ValueError, RecursionError) as e:
            raise ValueError("Cannot read workspace package.json") from e
        if not isinstance(doc, dict):
            raise ValueError("Invalid workspace package.json")
        packages[path.as_posix()] = doc
    return packages


def _staged(packages, files):
    members = [Path(name).parent.as_posix() for name in packages if name != "package.json"]
    local = {p["name"] for p in packages.values() if isinstance(p.get("name"), str)}
    staged = {name: _manifest(doc, local if members else (), members if name == "package.json" else ())
              for name, doc in packages.items()}
    if Path("pnpm-workspace.yaml") in files:
        # Reconstruct the package list without copying arbitrary manager configuration.
        staged["pnpm-workspace.yaml"] = ("packages:\n" + "".join("  - " + json.dumps(m) + "\n" for m in members)).encode()
    return staged


def _locked(files):
    return any(p.name in dict(stage.LOCKFILES) for p in files)


def _install(ex, base, manager, packages, files):
    prefix = ex.st["cache_volume"] + "-node" if X._hosted() else "codecop-node"
    st = uirender.settings({**ex.st, "image": ex.st["node_image"], "cache_volume_prefix": prefix})
    rc = npmrc.load(st)
    if rc.get("problem"):
        raise ValueError(rc["problem"])
    registry = json.dumps([ex.st["npm_registry"], rc["meta"], X.NODE_INSTALL_SCRIPT], sort_keys=True)
    staged = _staged(packages, files)
    digest = hashlib.sha256(b"\0".join(staged.values())).hexdigest()
    key = stage.lock_key(base, manager, st, files, registry + digest)
    vol = stage.volume_of(base, st)
    rt = X.runtime()
    if not rt:
        raise ValueError("Node dependencies require Docker or Podman")
    exists, generation = depvolume.inspect(rt, vol, stage._sh)
    idx = stage._index(vol) if exists else {}
    if not isinstance(idx, dict):
        idx = {}
    record = idx.get(key)
    if not isinstance(record, dict) or record.get("state") != "ok" or record.get("generation") != generation:
        if not ex.st["install"]:
            raise ValueError("Node dependency installation is disabled")
        if not exists:
            if stage._sh(depvolume.create_args(rt, vol), 60).returncode:
                raise ValueError("Could not create the Node dependency volume")
            _, generation = depvolume.inspect(rt, vol, stage._sh)
        if Path("package.json") in files:
            copied, _ = stage.copy(rt, vol, key, base, files, st, staged)
        else:
            # pnpm allows a workspace with only pnpm-workspace.yaml at its root.
            # Give the fixed installer a private root manifest outside the checkout.
            with tempfile.TemporaryDirectory() as scratch:
                for rel in [*files, Path("package.json")]:
                    dest = Path(scratch) / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(staged.get(str(rel)) or (base / rel).read_bytes())
                copied, _ = stage.copy(rt, vol, key, Path(scratch), [*files, Path("package.json")], st, staged)
        if not copied:
            raise ValueError("Could not stage Node manifests in the dependency volume")
        ok, detail, seconds = stage.install(rt, vol, key, manager, st, ex.st, rc)
        ex.summary["installs"] += 1
        ex._audit({"purpose": "node-install", "manager": manager, "exit": 0 if ok else 1, "seconds": seconds,
                   "network": os.environ.get("CODECOP_EXEC_INSTALL_NETWORK") or "default", "image": st["image"],
                   "mounts": [f"{vol}:/cache"], "npmrc": rc.get("source") or "none"})
        if not ok:
            why = "check registry access via CODECOP_NPMRC_FILE" if npmrc.STATUS.search(detail) else "check the lockfile and dependency versions"
            raise ValueError(f"{manager} install failed, {why}")
        idx[key] = {"state": "ok", "generation": generation}
        stage._save_index(vol, idx)
    return vol, f"w-{key}"


def _runtime_empty(packages):
    return not any(doc.get(field) for doc in packages.values() for field in _FIELDS if field != "devDependencies")


def runtime_empty(base: Path) -> bool:
    """A native node:test suite can skip a locked development-only toolchain."""
    _, package, files = _inputs(base)
    return _runtime_empty(_packages(base, package, files))


def needs_dev_retry(base: Path, *, native=False) -> bool:
    try:
        _, package, files = _inputs(base)
        packages = _packages(base, package, files)
        skipped_dev = not _locked(files) or (native and _runtime_empty(packages))
        return skipped_dev and any(p.get("devDependencies") for p in packages.values())
    except (OSError, ValueError):
        return False


def prepare(ex, base: Path, *, dev: bool = False) -> tuple[str, str]:
    """Return the volume and directory to mount, or two empty strings for no dependencies."""
    try:
        manager, package, files = _inputs(base)
        # A frozen lock requires the original declarations. Without a lock, start
        # small and let the caller retry with development tools on missing imports.
        packages = _packages(base, package, files)
        if not dev and not _locked(files):
            for p in packages.values():
                p.pop("devDependencies", None)
        if not any(p.get(k) for p in packages.values() for k in _FIELDS):
            return "", ""
        if not X.allows(ex.level, "function"):
            raise ValueError("Node package installation needs functions execution")
        with _LOCK:
            return _install(ex, base, manager, packages, files)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError("Could not stage Node dependencies, check Docker or Podman") from e
