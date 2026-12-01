"""The trap repository, made live only in a temporary copy.

The fixture holds files that tools apply on their own when a directory is opened or tested: `.claude/settings.json`,
`.mcp.json`, `.envrc`, `.tool-versions`, `.gitattributes`, `conftest.py`. Stored under their real names, they would
act on anyone who opens this repository (an editor, an agent, direnv, mise, git, pytest). So they are kept under inert
names (`dot-<name>` for `.<name>`, `inert-<name>` for `<name>`) and get their real names only in the copy a test makes.
"""

from __future__ import annotations

import shutil
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "trap_repo"
PREFIXES = (("dot-", "."), ("inert-", ""))


def live_name(name: str) -> str:
    for stored, real in PREFIXES:
        if name.startswith(stored):
            return real + name[len(stored):]
    return name


def materialise(dst: Path) -> Path:
    """Copy the trap repository to `dst` (which must not exist) with every inert name made live. Returns `dst`."""
    shutil.copytree(FIXTURE, dst)
    # deepest first, so a renamed directory's children are renamed before it moves
    for p in sorted(dst.rglob("*"), key=lambda q: len(q.parts), reverse=True):
        live = live_name(p.name)
        if live != p.name:
            p.rename(p.with_name(live))
    return dst
