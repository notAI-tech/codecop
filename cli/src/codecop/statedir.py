"""Where CodeCop keeps what it writes about a repository on this machine: never inside the repository it scans.

A scanner must not change the repository it reads. The default out dir (the stage files, the report) and the files
kept across scans of one repository (the coverage ledger, a confirmed budget) live in CodeCop's state dir, one folder
per repository keyed by its path on this machine:

  $CODECOP_STATE_DIR, else $XDG_STATE_HOME/codecop, else ~/.local/state/codecop
    repos/<name>-<hash of the resolved path>/
      repo.json       the repository's path (what the folder is of)
      out/            the default out dir (`--out` elsewhere wins)
      coverage_ledger.json, agent_budget.json

Writing into the repository is an explicit choice: `--out <repo>/.codecop`, `[ledger] dir = ".codecop"`.

Earlier versions wrote all of it to `<repo>/.codecop/`. That folder is read, never written or deleted: the first time a
repository's default out dir is needed and it does not exist yet, an earlier `<repo>/.codecop/` scan is copied into it
(stderr says so once); the ledger and the confirmed budget are read from it while the state dir has none of their own.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

LEGACY = ".codecop"     # the in-repository out dir of earlier versions: read, never written
KEPT = ("coverage_ledger.json", "agent_budget.json")     # kept per repository, not per out dir: read from the old folder, not copied
_said: set[str] = set()


def base() -> Path:
    env = os.environ.get("CODECOP_STATE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    return (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state") / "codecop"


def repo_dir(root: Path) -> Path:
    """This repository's folder in the state dir (made on first write, not here)."""
    r = Path(root).resolve()
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", r.name or "root")[:40]
    return base() / "repos" / f"{name}-{hashlib.sha256(str(r).encode()).hexdigest()[:12]}"


def legacy(root: Path) -> Path:
    return Path(root).resolve() / LEGACY


def _mark(d: Path, root: Path) -> None:
    try:
        d.mkdir(parents=True, exist_ok=True)
        if not (d / "repo.json").exists():
            (d / "repo.json").write_text(json.dumps({"root": str(Path(root).resolve())}))
    except OSError:
        pass


def out_dir(root: Path, migrate: bool = True) -> Path:
    """The default out dir of `root`. When it does not exist yet and an earlier version left a scan in `<repo>/.codecop/`,
    that scan is copied here first (the old folder is left as it was). `migrate=False`: only the path."""
    d = repo_dir(root) / "out"
    if not migrate or d.exists():
        return d
    old = legacy(root)
    try:
        earlier = old.is_dir() and any(p.name not in KEPT for p in old.iterdir())
    except OSError:
        earlier = False
    if earlier:
        try:
            _mark(d.parent, root)
            shutil.copytree(old, d, symlinks=True, ignore=shutil.ignore_patterns(*KEPT))
            _say(str(old), f"codecop: an earlier scan of this repository is in {old}; copied to {d}, CodeCop's out dir for "
                           f"it now. {old} is left as it was (delete it yourself, or pass --out {old} to keep using it).")
        except OSError as e:
            shutil.rmtree(d, ignore_errors=True)
            _say(str(old), f"codecop: could not copy the earlier scan in {old} ({e.strerror or e}); pass --out {old} to use it.")
    return d


def default_out(root: Path) -> Path:
    """The default out dir, made with its repo.json, for a command about to write it."""
    d = out_dir(root)
    _mark(d.parent, root)
    return d


def file(root: Path, name: str) -> Path:
    """A file kept across scans of `root` (the ledger, the confirmed budget), in its state folder."""
    return repo_dir(root) / name


def legacy_file(root: Path, name: str) -> Path:
    """The same file where an earlier version kept it (`<repo>/.codecop/<name>`): read when the state dir has none."""
    return legacy(root) / name


def root_of(out: Path) -> Path | None:
    """The repository a default out dir is of (its repo.json), or the parent of an in-repository `.codecop`."""
    out = Path(out)
    if out.name == LEGACY:
        return out.parent
    try:
        r = json.loads((out.parent / "repo.json").read_text()).get("root") if out.name == "out" else None
    except (OSError, ValueError, AttributeError):
        return None
    return Path(r) if r and Path(r).is_dir() else None


def _say(key: str, text: str) -> None:
    if key not in _said:
        _said.add(key)
        sys.stderr.write(text + "\n")
