"""Recreate declared version modules for offline package imports.

Use only exact numeric release metadata with the default Hatch VCS or
setuptools-scm template. Never run a build backend or copy Git metadata.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tomllib

from . import pythondeps

_RELEASE = re.compile(r"v?(\d{1,8}(?:\.\d{1,8}){1,4})")


def _tag(base: Path) -> str:
    git = base / ".git"
    if git.is_symlink() or not git.is_dir():
        return ""
    tags = subprocess.run(
        ["git", "-C", str(base), "for-each-ref", "--points-at=HEAD", "--count=2", "--format=%(refname:strip=2)", "refs/tags"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, timeout=3, capture_output=True,
    )
    return "" if tags.returncode else tags.stdout.decode("ascii").strip()


def generated(base: Path, sources: dict) -> dict[str, str]:
    """Return additional in-container files only. Missing evidence leaves imports unchanged."""
    from .generalpackage import _safe
    try:
        doc = tomllib.loads(pythondeps._read(base, "pyproject.toml"))
        if "version" not in doc.get("project", {}).get("dynamic", []):
            return {}
        tool = doc.get("tool", {})
        if "setuptools_scm" in tool:
            scm = tool["setuptools_scm"]
            name = scm.get("version_file") or scm.get("write_to")
        else:
            hatch = tool.get("hatch", {})
            hook = hatch.get("build", {}).get("hooks", {}).get("vcs", {})
            config = hatch.get("version", {})
            if config.get("source") != "vcs" or "template" in hook or "tag-pattern" in config:
                return {}
            name, scm = hook.get("version-file"), config.get("raw-options", {})
        if not name or set(scm) - {"version_file", "write_to", "local_scheme", "fallback_version"}:
            return {}
        path = Path(name)
        if path.name not in ("_version.py", "version.py") or path.is_absolute() or path.as_posix() != name:
            return {}
        if (path.parent / "__init__.py").as_posix() not in sources or name in sources:
            return {}
        cursor = base
        for part in path.parts:
            cursor /= part
            if not _safe(part) or cursor.is_symlink():
                return {}
        if cursor.exists():
            return {}
        value = _tag(base) if (base / ".git").exists() else scm.get("fallback_version", "")
        match = _RELEASE.fullmatch(value)
        if not match:
            return {}
        parts = tuple(int(n) for n in match[1].split("."))
        version = ".".join(map(str, parts))
        return {name: f"__version__ = version = {version!r}\n__version_tuple__ = version_tuple = {parts!r}\n"}
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError):
        return {}
