"""What a scan step that died left behind: the full traceback in <out>/errors.log, and the steps that could not finish.

A stage that raises an unexpected exception used to leave only the exception text on the terminal. `record` appends
the whole traceback to errors.log in the out directory (one block per failure, newest last) and returns the path, so
the line printed for the failure can name it. `incomplete` keeps the steps of this run that could not finish in
incomplete.json, which the report reads to list them as "could not finish: <step>: <reason>" and the scan reads to
end non-zero.
"""

from __future__ import annotations

import json
import time
import traceback
from pathlib import Path

ERRORS_FILE = "errors.log"
INCOMPLETE_FILE = "incomplete.json"


def reason_of(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def record(out_dir: Path | None, step: str, exc: BaseException) -> Path | None:
    """Append the traceback of `exc` (raised in `step`) to <out_dir>/errors.log. Returns the path, None if unwritable."""
    if out_dir is None:
        return None
    path = Path(out_dir) / ERRORS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        with path.open("a") as fh:
            fh.write(f"==== {stamp} {step}: {reason_of(exc)}\n{tb}\n")
        return path
    except OSError:
        return None


def start(out_dir: Path) -> None:
    """A new run of the scan: the steps an earlier run could not finish are not this run's (they run again)."""
    try:
        (Path(out_dir) / INCOMPLETE_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def mark(out_dir: Path, step: str, reason: str) -> None:
    """Note that `step` of this run could not finish, and why."""
    items = load(out_dir)
    items = [i for i in items if i.get("step") != step] + [{"step": step, "reason": reason,
                                                            "at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}]
    try:
        (Path(out_dir) / INCOMPLETE_FILE).write_text(json.dumps({"steps": items}, indent=1))
    except OSError:
        pass


def load(out_dir: Path) -> list[dict]:
    try:
        return list((json.loads((Path(out_dir) / INCOMPLETE_FILE).read_text()) or {}).get("steps") or [])
    except (OSError, ValueError):
        return []


def lines(out_dir: Path) -> list[str]:
    """"could not finish: <step>: <reason>" for every step of the last run that could not finish."""
    return [f"could not finish: {i['step']}: {i['reason']}" for i in load(out_dir)]
