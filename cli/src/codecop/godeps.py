"""Download Go modules using only go.mod and go.sum, then build offline."""
from __future__ import annotations

import base64
import gzip
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import exec as X
from . import workspaces
from .depinstall import install
from .depvolume import package_name

GO_SCRIPT = r"""
set -eu
if test -d /cache/modules; then echo cached; exit 0; fi
mkdir /tmp/project
cd /tmp/project
printf %s "$1" | base64 -d | gzip -dc >go.mod
printf %s "$2" | base64 -d | gzip -dc >go.sum
export HOME=/tmp GOENV=off GOWORK=off GOTOOLCHAIN=local GOTELEMETRY=off GOVCS='*:off'
export GOPROXY="${CODECOP_GO_PROXY:-https://proxy.golang.org}"
export GONOSUMDB="${CODECOP_GO_NOSUMDB:-}"
export GOMODCACHE="$(mktemp -d /cache/stage.XXXXXXXX)"
trap 'rm -rf "$GOMODCACHE"' EXIT
go mod download
go mod verify
chmod 755 "$GOMODCACHE"
mv -T "$GOMODCACHE" /cache/modules || test -d /cache/modules
"""


def _module(base):
    data = []
    for name in ("go.mod", "go.sum"):
        p = base / name
        if p.is_symlink() or not p.is_file():
            data.append(b"")
        elif p.stat().st_size > 2 << 20:
            raise ValueError("Go module metadata exceeds the installer input limit")
        else:
            data.append(p.read_bytes())
    return data


def _metadata(base):
    """A plain download manifest for the external modules of all go.work members.

    Keep each original go.mod and go.work intact for compilation. Do not ask the
    networked installer to read local replacement paths or fetch a member remotely.
    """
    members = workspaces.members(base, "go")
    if not members:
        return _module(base)
    modules = []
    size = 0
    for member in [Path("."), *members]:
        data = _module(base / member)
        size += sum(map(len, data))
        if size > 16 << 20:
            raise ValueError("Go workspace metadata exceeds 16 MiB")
        modules.append(data)
    names = {match[1] for mod, _ in modules if (match := re.search(rb'(?m)^module\s+"?([^"\s]+)', mod))}
    requirements, sums = {}, set()
    for mod, checksum in modules:
        sums.update(checksum.splitlines())
        group = False
        for raw in mod.splitlines():
            line = raw.partition(b"//")[0].strip()
            if line == b"require (":
                group = True
            elif line == b")":
                group = False
            elif group or line.startswith(b"require "):
                parts = line.removeprefix(b"require ").split()
                if len(parts) == 2 and parts[0].strip(b'"') not in names:
                    name, version = parts[0].strip(b'"'), parts[1]
                    if re.fullmatch(rb"[\w.~/+-]+", name) and re.fullmatch(rb"v[\w.+-]+", version):
                        requirements.setdefault(name, set()).add(version)
    work_sum = workspaces._read(base / "go.work.sum")
    sums.update(work_sum.encode().splitlines())
    manifest = b"module codecop.local/workspace\n\ngo 1.22\n"
    for name, versions in sorted(requirements.items()):
        # The workspace build uses Go's minimum version selection. Download the
        # newest declared semver for a module shared by multiple members.
        def key(version):
            release, _, pre = version[1:].partition(b"-")
            return tuple(int(n) for n in release.split(b"+")[0].split(b".") if n.isdigit()), not pre, pre
        manifest += b"require " + name + b" " + max(versions, key=key) + b"\n"
    return manifest, b"\n".join(sorted(sums)) + b"\n"


def _settings():
    if X._hosted():
        return {}
    proxy = os.getenv("CODECOP_EXEC_GO_PROXY", "https://proxy.golang.org")
    if not proxy.startswith("https://") or not urlsplit(proxy).hostname or re.search(r"[,|\s]", proxy):
        raise ValueError("Configure a single HTTPS Go module proxy")
    return {"CODECOP_GO_PROXY": proxy, "CODECOP_GO_NOSUMDB": os.getenv("CODECOP_EXEC_GO_NOSUMDB", "")}


def identity(base: Path) -> str:
    return hashlib.sha256((GO_SCRIPT + str(_settings())).encode() + b"\0".join(_metadata(base))).hexdigest()


def prepare(ex, base: Path):
    mod, sums = _metadata(base)
    if not re.search(rb"(?m)^\s*require\s", mod) or (base / "vendor/modules.txt").is_file():
        return "", ""
    st = ex.st
    key = hashlib.sha256((identity(base) + st["go_image"]).encode()).hexdigest()[:32]
    volume = package_name(f"{st['cache_volume']}-mod-{key}")
    env = _settings()
    encoded = [base64.b64encode(gzip.compress(data, mtime=0)).decode() for data in (mod, sums)]
    if any(len(value) > 120000 for value in encoded):
        raise ValueError("Compressed Go metadata exceeds the installer input limit")
    cmd = ["sh", "-c", GO_SCRIPT, "modules", *encoded]
    rc, _, _ = install(ex, volume, st["go_image"], cmd, env, "go")
    if rc:
        raise ValueError("Go module download failed, check proxy access, go.sum and the sandbox Go version")
    return volume, "modules"
