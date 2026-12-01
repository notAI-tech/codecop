"""The names the product had before it was renamed (formerly qopt), still read in this one place during the switch.

A runner upgraded in place keeps its compose override, its runner.toml and the containers, networks and volumes it
labelled. Read here, never written:
  * environment: `CODECOP_X` is read; where it is unset or empty and `QOPT_X` is set, the old value is used (copied
    into os.environ once, at import of the package), and the log says once which old names are still in use;
  * runner.toml at the old default path (~/.config/qopt-runner/) when the new default does not exist;
  * Docker labels `qopt=1`, `qopt.runner=…`, `qopt.job=…`, …: objects carrying them are still found by recovery, gc
    and the job's cleanup, so none is orphaned; new objects get only the `codecop` labels;
  * a prove job's command `qopt bench` (from a console not yet upgraded) runs as `codecop bench`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping
from pathlib import Path

log = logging.getLogger("codecop_runner.formerly")

PREFIX = "CODECOP_"
OLD_PREFIX = "QOPT_"
OLD_DEFAULT_CONFIG = Path("~/.config/qopt-runner/runner.toml").expanduser()
LABEL, OLD_LABEL = "codecop", "qopt"
OLD_COMMAND = "qopt"
_warned: set[str] = set()


def environ(env: MutableMapping[str, str] | dict) -> MutableMapping[str, str]:
    """Fill each unset or empty `CODECOP_X` of `env` from `QOPT_X`, in place, and return it."""
    used = []
    for key, value in list(env.items()):
        if key.startswith(OLD_PREFIX) and value != "":
            new = PREFIX + key[len(OLD_PREFIX):]
            if not env.get(new):
                env[new] = value
                used.append(key)
    fresh = sorted(set(used) - _warned)
    if fresh:
        _warned.update(fresh)
        log.warning("deprecated environment variables (the product was renamed from qopt): %s; rename each to its "
                    "CODECOP_ name", ", ".join(fresh))
    return env


def config_path(default: Path) -> Path:
    """The default runner.toml, or the one at the old default path when only that exists."""
    if not default.exists() and OLD_DEFAULT_CONFIG.exists():
        log.warning("reading %s (written before the rename from qopt); `register` writes %s", OLD_DEFAULT_CONFIG, default)
        return OLD_DEFAULT_CONFIG
    return default


def old_labels(labels: dict[str, str]) -> dict[str, str] | None:
    """The same selector with the old label names (`codecop.runner` -> `qopt.runner`), or None when it names none."""
    out = {}
    for k, v in labels.items():
        if k == LABEL:
            out[OLD_LABEL] = v
        elif k.startswith(LABEL + "."):
            out[OLD_LABEL + k[len(LABEL):]] = v
        else:
            out[k] = v
    return out if out != labels else None


def with_new_labels(labels: dict[str, str]) -> dict[str, str]:
    """An object's labels with each old `qopt…` label also under its `codecop…` name (the new one wins)."""
    out = dict(labels)
    for k, v in labels.items():
        if k == OLD_LABEL or k.startswith(OLD_LABEL + "."):
            out.setdefault(LABEL + k[len(OLD_LABEL):], v)
    return out


def command(argv: list[str]) -> list[str]:
    """A prove command as an older console wrote it (`qopt bench …`), as the job image runs it now."""
    return ["codecop", *argv[1:]] if argv[:1] == [OLD_COMMAND] else argv
