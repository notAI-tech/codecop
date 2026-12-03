"""What a scan step that died left behind: the full traceback in <out>/errors.log, and the steps that could not finish.

A stage that raises an unexpected exception used to leave only the exception text on the terminal. `record` appends
the whole traceback to errors.log in the out directory (one block per failure, newest last) and returns the path, so
the line printed for the failure can name it. `incomplete` keeps the steps of this run that could not finish in
incomplete.json, which the report reads to list them as "could not finish: <step>: <reason>". `fault`/`guard`/`isolate`
keep a failure local to one item or section ("internal error <id>"); the scan ends non-zero only when nothing was produced.
"""

from __future__ import annotations

import atexit
import functools
import json
import os
import signal
import sys
import time
import traceback
import uuid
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


OUT: Path | None = None        # the out dir of the command running now (cli._stage_dir sets it): where a guard writes


def _exit(exc: BaseException) -> bool:
    """typer/click's Exit and Abort are how a command ends, not a failure: a guard lets them through."""
    return type(exc).__module__.startswith(("click", "typer"))


def fault(step: str, exc: BaseException, out_dir: Path | None = None) -> str:
    """One item or section that raised: its traceback in errors.log under a short id, the item named in incomplete.json
    as "internal error <id>". Returns the id. The scan goes on."""
    out_dir = out_dir or OUT
    fid = uuid.uuid4().hex[:8]
    record(out_dir, f"{step} [{fid}]", exc)
    if out_dir is not None:
        mark(out_dir, step, f"internal error {fid}: {reason_of(exc)}")
    return fid


def guard(step: str, fn, default=None, out_dir: Path | None = None):
    """fn() or, when it raises, `default` with the fault recorded (fault)."""
    try:
        return fn()
    except Exception as e:      # noqa: BLE001 -- one section must not lose the rest
        if _exit(e):
            raise
        fault(step, e, out_dir)
        return default


def isolate(step: str, run, items: list, key, out_dir: Path | None = None) -> tuple[list, list]:
    """run(items) raised: each item is tried alone. Returns (the items that run alone, [(item, fault id)] for the rest)."""
    good, bad = [], []
    for it in items:
        try:
            run([it])
            good.append(it)
        except Exception as e:      # noqa: BLE001
            if _exit(e):
                raise
            bad.append((it, fault(f"{step} {key(it)}", e, out_dir)))
    return good, bad


PHASE = ""                     # the stage running now (cli.run_stage sets it): named by the last-chance records
_DONE = {"done": False, "said": False}


def last_words(what: str, exc: BaseException | None = None) -> None:
    """The last-chance record of why the process is ending: one block in errors.log (with the traceback when there is
    one) and one line on stderr, so it reaches a hosted job's log. Never environment values."""
    if _DONE["said"]:
        return
    _DONE["said"] = True
    line = f"codecop: {what}" + (f" during {PHASE}" if PHASE else "")
    try:
        sys.stderr.write(line + (f": {reason_of(exc)}" if exc is not None else "") + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    if OUT is None:
        return
    try:
        Path(OUT).mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc is not None else \
            "".join(traceback.format_stack(limit=12))
        with (Path(OUT) / ERRORS_FILE).open("a") as fh:
            fh.write(f"==== {stamp} {line}{(': ' + reason_of(exc)) if exc is not None else ''}\n{tb}\n")
    except OSError:
        pass


def watched(fn):
    """A command whose end is always explained: an uncaught exception, a non-zero exit (with where it was raised), a
    signal, or an exit nobody announced is written by last_words. Installs the hooks on the first call."""
    @functools.wraps(fn)
    def run(*a, **kw):
        _install()
        try:
            result = fn(*a, **kw)
        except KeyboardInterrupt as e:
            last_words("interrupted", e)
            raise
        except BaseException as e:
            code = getattr(e, "exit_code", getattr(e, "code", 1))
            if code not in (0, None):
                last_words(f"exited {code}", e)
            else:
                _DONE["said"] = True
            raise
        _DONE["done"] = True
        return result
    return run


def _install() -> None:
    if _DONE.get("installed"):
        return
    _DONE["installed"] = True
    before = sys.excepthook

    def hook(kind, value, tb):
        last_words("crashed", value)
        before(kind, value, tb)
    sys.excepthook = hook
    atexit.register(lambda: None if _DONE["done"] or _DONE["said"] else last_words("ended before it finished"))
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous = signal.getsignal(sig)

            def on_signal(signum, frame, previous=previous, name=name):
                last_words(f"stopped by {name}")
                if callable(previous):
                    previous(signum, frame)
                    return
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)
            signal.signal(sig, on_signal)
        except (ValueError, OSError):       # not the main thread
            pass


def internal_count(out_dir: Path) -> int:
    return sum(1 for i in load(out_dir) if str(i.get("reason", "")).startswith("internal error"))
