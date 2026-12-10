"""One stage runner for the scan: only discover is required; every other stage may fail without ending the scan.

`run(name, call)` is the one place a stage's failure is handled. KeyboardInterrupt goes through. Anything else a stage
raises, a typer.Exit with a non-zero code included (a step's call cap, no sandbox image, a refused setting), makes the
stage "could not finish": the reason goes to incomplete.json (crashlog.mark, which the report lists), a crash's
traceback to errors.log, and the stage to stages.json; the scan goes on to the report with what the other stages
finished. A required stage (discover: nothing can follow without its inventory) is recorded the same way and raised.

Settings are read once before the first stage (`check_settings`), so a bad value is refused before anything is spent,
not halfway through a scan.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

FILE = "stages.json"
REQUIRED = ("discover",)


def _exit_code(e: BaseException) -> int | None:
    """The exit code of a typer/click Exit, else None."""
    if type(e).__module__.startswith(("click", "typer")):
        return int(getattr(e, "exit_code", 1) or 0)
    return None


_CAUSE = threading.local()     # why a stage is about to stop with a bare exit code (say), read once by run()


def say(cause: str) -> None:
    """The words of a failure that ends its stage with a bare typer.Exit (a lost sandbox, say), so stages.json and
    incomplete.json carry them instead of "stopped (exit 1)". Called right before the raise, in the stage's thread."""
    _CAUSE.text = str(cause or "")[:300]


def _said() -> str:
    text = getattr(_CAUSE, "text", "")
    _CAUSE.text = ""
    return text


_LOCK = threading.Lock()     # stages side by side (scan steps_side_by_side) each add their row: one at a time


def _write(out_dir: Path, row: dict) -> None:
    """Add or replace `row`. Read-modify-write under one lock, and the file replaced whole: a stage finishing beside
    another once read the other's half-written file, took it for none and dropped every row before its own."""
    path = Path(out_dir) / FILE
    with _LOCK:
        try:
            doc = json.loads(path.read_text())
            # one row per stage: several stages share a name (bench), so the title tells them apart when both have one
            rows = [r for r in doc.get("stages") or [] if r.get("name") != row["name"]
                    or (r.get("title") and row.get("title") and r["title"] != row["title"])]
        except (OSError, ValueError):
            rows = []
        try:
            tmp = path.with_name(f".{FILE}.{threading.get_ident()}")
            tmp.write_text(json.dumps({"schema_version": 1, "stages": rows + [row]}, indent=1))
            tmp.replace(path)
        except OSError:
            pass


def start(out_dir: Path) -> None:
    """A new scan: the stages of an earlier one are not this one's."""
    try:
        (Path(out_dir) / FILE).unlink(missing_ok=True)
    except OSError:
        pass


def failed(out_dir: Path, label: str, e: BaseException, cause: str = "") -> str:
    """Record that `label` could not finish because of `e` (incomplete.json; a crash's traceback in errors.log): the reason."""
    from . import crashlog
    code = _exit_code(e)
    if code is None:
        return f"internal error {crashlog.fault(label, e, out_dir)}: {crashlog.reason_of(e)}"
    reason = f"stopped (exit {code})" + (f": {cause}" if cause else "")
    crashlog.mark(out_dir, label, reason)
    return reason


def run(name: str, call, *, out_dir: Path, required: bool | None = None, title: str = "", on_fail=None) -> bool:
    """call() as stage `name`. True when it finished; False when it could not finish (recorded, the scan goes on).
    `required` defaults to REQUIRED; `on_fail(reason, exit_code)` is told before a failure is raised."""
    required = name in REQUIRED if required is None else required
    started = time.monotonic()
    label = title or name
    _said()     # a word left by a stage before this one is not this stage's
    try:
        call()
    except KeyboardInterrupt:
        _write(out_dir, {"name": name, "title": label, "state": "interrupted", "seconds": round(time.monotonic() - started, 1)})
        raise
    except BaseException as e:      # noqa: BLE001 -- the one place a stage's failure is handled
        code = _exit_code(e)
        if code == 0:
            _write(out_dir, {"name": name, "title": label, "state": "finished", "seconds": round(time.monotonic() - started, 1)})
            return True
        cause = _said()
        reason = failed(out_dir, label, e, cause)
        _write(out_dir, {"name": name, "title": label, "state": "could_not_finish", "reason": reason, "required": required,
                         **({"cause": cause} if cause else {}),
                         **({"exit_code": code} if code is not None else {}), "seconds": round(time.monotonic() - started, 1)})
        if on_fail is not None:
            on_fail(reason, code)
        if required:
            raise
        return False
    _write(out_dir, {"name": name, "title": label, "state": "finished", "seconds": round(time.monotonic() - started, 1)})
    return True


def could_not_finish(out_dir: Path) -> list[dict]:
    """The stages of the last scan that could not finish (stages.json)."""
    try:
        return [r for r in json.loads((Path(out_dir) / FILE).read_text()).get("stages") or [] if r.get("state") == "could_not_finish"]
    except (OSError, ValueError):
        return []


def check_settings(config: dict | None) -> list[str]:
    """Every setting the scan's stages read, read once now: the errors (empty when every value is valid)."""
    from . import baseline, blockers, checklist, generalhunt, groupbench, hunt, joins, likely, loopbench, observed, rank, sceptic
    cfg = config or {}
    checks = (("review", sceptic.settings_of, cfg), ("hunt", hunt.settings_of, cfg), ("hunt", generalhunt.settings_of, cfg),
              ("hunt", checklist.settings_of, cfg), ("likely", likely.settings_of, cfg),
              ("blockers", blockers.settings_of, cfg.get("blockers")), ("dynamic", observed.settings_of, cfg.get("dynamic")),
              ("joins", joins.settings_of, cfg.get("joins")), ("rank", rank.rank_settings, cfg.get("rank")),
              ("loops", loopbench.settings_of, cfg.get("loops")), ("groupbench", groupbench.settings_of, cfg.get("groupbench")),
              ("baseline", baseline.settings_of, cfg.get("baseline")))
    errors = []
    for section, fn, value in checks:
        try:
            fn(value)
        except ValueError as e:
            errors.append(f"[{section}] {e}")
    return errors
