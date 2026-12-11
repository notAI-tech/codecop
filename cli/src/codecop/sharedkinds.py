"""The kinds of finding that do not depend on the engine, once per multi-engine scan.

Every engine of a multi-engine scan reads the same inventory, so the kinds whose sites, rules and sandboxes have nothing
to do with the engine under test (regex, calls, transaction, dbconn, loop, setup: every kind but those marked
`per_engine`, such as dbshape) would find and measure the same things in every engine's process. The first engine's
process (the owner) runs them; every other engine waits until the owner's are done and copies the owner's stage files
(kinds/<name>.json and kinds/<name>/) into its own out dir, so each engine's run still carries them where the report and
the console read them. A kind the owner did not finish (it failed, or was killed) is run by the engine itself, as before.

multi.py sets PLAN before the engine processes start (inherited by fork) and ROLE in each engine; a single-engine scan
leaves both empty and runs every kind itself.

Judged and reported once: when the owner's kinds are done, its stage files are stamped `shared` (owner, the scan's
engines), and the copies carry the stamp. Each finding of a stamped stage file has one home engine (`home`): the engine
it names when that engine is in the scan (a transaction finding proved on PostgreSQL), else the owner. Only the home
engine's findings.json lists it (kinds.pipeline.merge), so only that engine reviews it and the engines' findings add up
to distinct items; the others' kind section counts it under `elsewhere`.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

PLAN: dict = {}       # {"owner": engine name, "owner_dir": Path, "done": an Event set when the owner's kinds are done}
ROLE: dict = {}       # {"engine": this process's engine}


def begin(owner: str, owner_dir: Path, done, names: list[str] | None = None) -> None:
    PLAN.clear()
    PLAN.update(owner=owner, owner_dir=Path(owner_dir), done=done, names=list(names or [owner]))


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
    """The owner's kinds (and their heat) are written: stamped `shared`, then the other engines may copy them."""
    if owner():
        if not PLAN["done"].is_set():
            try:
                stamp(PLAN["owner_dir"], PLAN["owner"], PLAN.get("names") or [PLAN["owner"]])
            except Exception:       # noqa: BLE001 -- unstamped: every engine lists them, as before
                pass
        PLAN["done"].set()


SHARED = "shared"       # the stage file's stamp: {"owner": engine, "engines": [the scan's engines]}


def stamp(owner_dir: Path, owner_name: str, names: list[str]) -> list[str]:
    """Marks the owner's engine-independent stage files as run once for the scan's engines. Returns the kinds stamped."""
    import json
    from .kinds import all_kinds, pipeline
    done = []
    for k in all_kinds():
        if getattr(k, "per_engine", False):
            continue
        doc = pipeline.load(owner_dir, k.name)
        if doc is None:
            continue
        doc[SHARED] = {"owner": owner_name, "engines": list(names)}
        pipeline.stage_path(owner_dir, k.name).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        done.append(k.name)
    return done


def home(f: dict, shared: dict) -> str:
    """The one engine whose findings.json lists this finding of a shared stage file."""
    eng = str(f.get("engine") or "") if isinstance(f, dict) else ""
    return eng if eng in (shared.get("engines") or []) else str(shared.get("owner") or "")


def engine_of(data: dict, out_dir: Path) -> str:
    """The engine an out dir reports: findings.json's, else its directory's name (multi.py names it after the engine)."""
    return str(data.get("engine") or "") or Path(out_dir).resolve().name


def take(out_dir: Path, names: list[str], log=lambda t: None, wait_s: float | None = None) -> tuple[list[str], list[str]]:
    """Wait for the owner, then copy its stage files of `names` into `out_dir`. Returns (copied, missing): a missing kind
    (the owner did not write it) is the caller's to run."""
    if not names or not active():
        return [], list(names)
    began = time.monotonic()
    from . import livescan      # the scan page: a step while waiting, so its heartbeat says the run is alive
    waiting = not PLAN["done"].is_set()
    if waiting:
        from .advisor_view import ENGINE_LABEL
        livescan.start("database", "shared_wait",
                       f"Waiting for the {ENGINE_LABEL.get(PLAN['owner'], PLAN['owner'])} run's checks shared by every database")
    try:
        while not PLAN["done"].wait(5.0):
            if wait_s is not None and time.monotonic() - began > wait_s:
                break
    finally:
        if waiting:
            livescan.finish("database", "shared_wait")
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
