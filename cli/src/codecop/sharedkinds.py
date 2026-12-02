"""The kinds of finding that do not depend on the engine, once per multi-engine scan.

Every engine of a multi-engine scan reads the same inventory, so the kinds whose sites, rules and sandboxes have nothing
to do with the engine under test (regex, calls, transaction, dbconn, loop, setup: every kind but those marked
`per_engine`, such as dbshape) would find and measure the same things in every engine's process. The first engine's
process (the owner) runs them; every other engine waits until the owner's are done and copies the owner's stage files
(kinds/<name>.json and kinds/<name>/) into its own out dir, so each engine's run still carries them where the report and
the console read them. A kind the owner did not finish (it failed, or was killed) is run by the engine itself, as before.

multi.py sets PLAN before the engine processes start (inherited by fork) and ROLE in each engine; a single-engine scan
leaves both empty and runs every kind itself.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

PLAN: dict = {}       # {"owner": engine name, "owner_dir": Path, "done": an Event set when the owner's kinds are done}
ROLE: dict = {}       # {"engine": this process's engine}


def begin(owner: str, owner_dir: Path, done) -> None:
    PLAN.clear()
    PLAN.update(owner=owner, owner_dir=Path(owner_dir), done=done)


def role(engine: str) -> None:
    ROLE.clear()
    ROLE["engine"] = engine


def end() -> None:
    PLAN.clear()
    ROLE.clear()


def _per_engine(name: str) -> bool:
    from . import kinds as kinds_mod
    k = kinds_mod.get(name)
    return bool(getattr(k, "per_engine", False))


def active() -> bool:
    return bool(PLAN) and bool(ROLE)


def owner() -> bool:
    return active() and ROLE.get("engine") == PLAN.get("owner")


def split(names: list[str]) -> tuple[list[str], list[str]]:
    """(kinds this process runs, kinds it takes from the owner)."""
    if not active() or owner():
        return list(names), []
    mine = [n for n in names if _per_engine(n)]
    return mine, [n for n in names if n not in mine]


def finished() -> None:
    """The owner's kinds (and their heat) are written: the other engines may copy them."""
    if owner():
        PLAN["done"].set()


def take(out_dir: Path, names: list[str], log=lambda t: None, wait_s: float | None = None) -> tuple[list[str], list[str]]:
    """Wait for the owner, then copy its stage files of `names` into `out_dir`. Returns (copied, missing): a missing kind
    (the owner did not write it) is the caller's to run."""
    if not names or not active():
        return [], list(names)
    began = time.monotonic()
    while not PLAN["done"].wait(5.0):
        if wait_s is not None and time.monotonic() - began > wait_s:
            break
    src, dst = PLAN["owner_dir"] / "kinds", Path(out_dir) / "kinds"
    copied, missing = [], []
    for n in names:
        if not (src / f"{n}.json").exists():
            missing.append(n)
            continue
        dst.mkdir(parents=True, exist_ok=True)
        # the stage file and the kind's own files beside it (kinds/<name>/, transaction_rules.json, regex-measure.json)
        for entry in src.iterdir():
            if re.split(r"[._-]", entry.name, maxsplit=1)[0] != n:
                continue
            if entry.is_dir():
                shutil.rmtree(dst / entry.name, ignore_errors=True)
                shutil.copytree(entry, dst / entry.name)
            else:
                shutil.copy2(entry, dst / entry.name)
        copied.append(n)
    waited = time.monotonic() - began
    if copied:
        log(f"{', '.join(copied)}: engine-independent, run once by the {PLAN['owner']} engine (waited {waited:.0f} s); its results copied here")
    return copied, missing
