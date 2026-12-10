"""The names the product had before it was renamed (formerly qopt), still read in this one place during the switch.

Read here, never written:
  * environment: `CODECOP_X` is read; where it is unset or empty and `QOPT_X` is set, the old value is used (copied
    into os.environ once, when the package is imported), and stderr says once which old names are still in use;
  * a repository's `qopt.toml` when it has no `codecop.toml`;
  * ~/.config/qopt (settings, credentials.json) when ~/.config/codecop does not exist yet, and a token stored in the
    OS keychain under the old service name `qopt`. `logout` also removes that old token, so it cannot come back.
An old out dir (`.qopt/`) is skipped by discovery like `.codecop/` (an earlier version's out dir; statedir.py).
"""

from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping
from pathlib import Path

log = logging.getLogger("codecop.formerly")

PREFIX = "CODECOP_"
OLD_PREFIX = "QOPT_"
OLD_CONFIG_FILE = "qopt.toml"
OLD_CONFIG_DIR = Path.home() / ".config" / "qopt"
OLD_KEYRING_SERVICE = "qopt"
OLD_OUT_DIR = ".qopt"
_warned: set[str] = set()


def _once(key: str, message: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message, *args)


def environ(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Fill each unset or empty `CODECOP_X` of `env` from `QOPT_X`, in place, and return it."""
    used = []
    for key, value in list(env.items()):
        if key.startswith(OLD_PREFIX) and value != "":
            new = PREFIX + key[len(OLD_PREFIX):]
            if not env.get(new):
                env[new] = value
                used.append(key)
    if used:
        _once("env:" + ",".join(sorted(used)), "codecop: deprecated environment variables (the product was renamed "
              "from qopt): %s; rename each to its CODECOP_ name", ", ".join(sorted(used)))
    return env


def repo_config(root: Path) -> Path:
    """The repository's codecop.toml, or its qopt.toml when only that exists."""
    path = Path(root) / "codecop.toml"
    old = Path(root) / OLD_CONFIG_FILE
    if not path.exists() and old.exists():
        _once("toml:" + str(old), "codecop: reading %s; rename it to codecop.toml (the product was renamed from qopt)", old)
        return old
    return path


def config_file_to_read(directory: Path, name: str) -> Path:
    """`directory/name`, or the same file in ~/.config/qopt when only that one exists (the default directory only)."""
    path = directory / name
    old = OLD_CONFIG_DIR / name
    if not path.exists() and not os.environ.get("CODECOP_CONFIG_DIR") and old.is_file():
        return old
    return path


def old_credentials(directory: Path) -> Path | None:
    """The credentials file of ~/.config/qopt, when the default directory is in use and it exists (logout removes a
    server from it, so a token stored before the rename does not come back; nothing is ever added to it)."""
    old = OLD_CONFIG_DIR / "credentials.json"
    return old if not os.environ.get("CODECOP_CONFIG_DIR") and old.is_file() and old != directory / "credentials.json" else None


# Stored codes written before the rename. Out dirs and uploads made then still hold them; whatever reads a next step
# or a variant's source maps it here, so an old file reads like a new one.
OLD_CODES = {"none_qopt_side": "none_codecop_side", "run_qopt_bench": "run_codecop_bench",
             "run_qopt_bench_for_that_engine": "run_codecop_bench_for_that_engine"}
OLD_SOURCES = {"qopt": "codecop"}


def code(value):
    """A stored next-step code as it is written now (an old one mapped, anything else unchanged)."""
    return OLD_CODES.get(value, value) if isinstance(value, str) else value


def source(value):
    """A stored variant source as it is written now (`qopt` -> `codecop`)."""
    return OLD_SOURCES.get(value, value) if isinstance(value, str) else value
