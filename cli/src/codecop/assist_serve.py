"""`codecop assist serve`: the warm sandbox and the asks of one out dir in one process, for a runner's assist job.

The runner seeds an out dir with the last scan's files, writes asks into an inbox and reads the records back:

  <dir>/assist/inbox/<ask id>.json   in:  {"id": "ask_<12 hex>", "kind": "check" | "plan", "inputs": {...}}
                                          check inputs: sql, at, candidates, effort; plan inputs: intent, spec, candidates,
                                          effort. Or {"id": ..., "cancel": true} to cancel an ask. A file is removed once
                                          its ask record exists; a file that is not an ask is moved to inbox/bad/.
  <dir>/assist/asks/<ask id>.json    out: the ask record (schemas/ask.schema.json), written as it moves from queued to
                                          running to done, failed or cancelled
  <dir>/assist/sandbox.json          out: the warm sandbox's state (assist_sandbox.status reads it)
  <dir>/assist/stop                  in:  stops it (the container is removed; asks not yet measured fail, said)

<dir> is --out, or --out/<engine> when the scan wrote one out dir per engine.

`--sizes` (a runner's sizes job, no scan): <dir> is --out and the inbox takes asks of kind `sizes` only, one at a time,
each measured in a fresh sandbox of its own (proofs/sizes.measure: the request is data, checked and capped by the
[assist] sizes_* keys). Their records are {schema_version, id, kind: sizes, status, answer | cannot | error}; the
process ends once no ask came for [assist] sandbox_idle_s seconds, or at the stop file.

The main thread is the sandbox keeper (assist_sandbox.keep, in this process: no second process is spawned). A thread
answers each inbox ask at once with the instant level and queues the measured one for the keeper (wait_s 0).
`[assist] sandbox_idle_s = 0` means: answer once, then stop (when every ask taken is final). Settings come from the
file CODECOP_CONFIG names (the runner writes it), not from a repository. CodeCop's writer (agent spend) is off here: a
plan ask with writer "codecop" is answered with the refusal (reason codecop_writer_not_allowed).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import typer

from . import assist, assist_sandbox

INBOX = "inbox"

assist_app = typer.Typer(add_completion=False, no_args_is_help=True, help="The assist on a runner (`codecop assist serve`).")


def out_for(out: Path, engine: str = "") -> Path:
    """The out dir of the engine: --out itself, or --out/<engine> when the scan wrote one per engine."""
    from . import engines
    out = Path(out)

    def engine_of(d: Path) -> str:
        try:
            return str(json.loads((d / "findings.json").read_text()).get("engine") or "")
        except (OSError, ValueError):
            return ""
    if engine:
        if (out / engine / "findings.json").exists():
            return out / engine
        if engine_of(out) == engine:
            return out
        raise ValueError(f"no scan for engine {engine} in {out}")
    if (out / "findings.json").exists():
        return out
    for e in engines.supported():
        if (out / e / "findings.json").exists():
            return out / e
    raise ValueError(f"no scan in {out} (findings.json)")


def settings() -> dict:
    s = assist.settings_of(assist.config_of(None))
    s["codecop_writer_allowed"] = False      # no agent spend in a runner's assist job
    return s


def take(out: Path, path: Path, ctx: assist.Context, s: dict) -> str | None:
    """Answer one inbox file at the instant level and queue it; the ask id, or None when the file is not ready yet."""
    from . import assist_plan
    try:
        doc = json.loads(path.read_text())
    except OSError:
        return None
    except ValueError:
        if time.time() - path.stat().st_mtime < 10:
            return None         # still being written
        doc = None
    ask_id = str((doc or {}).get("id") or "") if isinstance(doc, dict) else ""
    if not assist.ID_RE.match(ask_id) or (not doc.get("cancel") and doc.get("kind") not in ("check", "plan")):
        bad = path.parent / "bad"
        bad.mkdir(exist_ok=True)
        os.replace(path, bad / path.name)
        print(f"{time.strftime('%H:%M:%S')} inbox: {path.name} is not an ask (id ask_ + 12 hex, kind check or plan): moved to bad/",
              flush=True)
        return None
    if doc.get("cancel"):
        assist.cancel(out, ask_id)
        path.unlink(missing_ok=True)
        return ask_id
    if assist.load(out, ask_id) is not None:
        path.unlink(missing_ok=True)        # sent again: the record stands
        return ask_id
    i = doc.get("inputs") if isinstance(doc.get("inputs"), dict) else {}
    status = lambda: assist_sandbox.status(out)     # noqa: E731 -- this process is the keeper: never start another
    try:
        if doc["kind"] == "plan":
            assist_plan.plan(ctx, intent=str(i.get("intent") or ""), spec=i.get("spec"), candidates=i.get("candidates"),
                             writer=str(i.get("writer") or "caller"), effort=i.get("effort"), wait_s=0, settings=s, session="hosted", ensure_sandbox=status,
                             spend={"usd": 0.0}, ask_id=ask_id)
        else:
            assist.check(ctx, sql=str(i.get("sql") or ""), at=str(i.get("at") or ""), candidates=i.get("candidates"), effort=i.get("effort"),
                         wait_s=0, settings=s, session="hosted", ensure_sandbox=status, ask_id=ask_id)
    except Exception as e:      # noqa: BLE001 -- a bad ask is said on its record; the next one is still answered
        rec = assist.start_record(ctx, doc["kind"], dict(i), "instant", s, "hosted", ask_id)
        rec.update(status="failed", error=f"{type(e).__name__}: {str(e)[:300]}", finished_at=assist.now())
        assist.save(out, rec)
    path.unlink(missing_ok=True)
    return ask_id


def watch(out: Path, s: dict, done: threading.Event) -> None:
    """The inbox thread: each ask answered at once and queued; with sandbox_idle_s 0, the stop file after the first answers."""
    inbox = out / assist.DIR / INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    ctx = assist.Context(out, None)
    poll = float(s["sandbox_poll_s"]) or 0.2
    taken: list[str] = []
    while not done.is_set():
        try:
            files = sorted((p for p in inbox.glob("*.json") if p.is_file()), key=lambda p: p.stat().st_mtime)
        except OSError:
            files = []
        for p in files:
            try:
                got = take(out, p, ctx, s)
            except Exception as e:      # noqa: BLE001 -- the watcher keeps going
                print(f"{time.strftime('%H:%M:%S')} inbox: {p.name}: {type(e).__name__}: {e}", flush=True)
                got = None
            if got:
                taken.append(got)
        if float(s["sandbox_idle_s"]) == 0 and taken:
            recs = [assist.load(out, a) for a in taken]
            if all(r is None or r.get("status") in ("done", "failed", "cancelled") for r in recs) and not any(inbox.glob("*.json")):
                (out / assist.DIR / assist_sandbox.STOP).write_text(assist.now())
                return
        done.wait(poll)


def serve(out: Path, engine: str = "") -> int:
    d = out_for(out, engine)
    s = settings()
    (d / assist.DIR).mkdir(parents=True, exist_ok=True)
    try:
        (d / assist.DIR / assist_sandbox.STOP).unlink()     # a stop file of an earlier job is not this one's
    except OSError:
        pass
    print(f"{time.strftime('%H:%M:%S')} serving {d} (inbox {d / assist.DIR / INBOX})", flush=True)
    done = threading.Event()
    t = threading.Thread(target=watch, args=(d, s, done), name="assist-inbox", daemon=True)
    t.start()
    try:
        code = assist_sandbox.keep(d, None)
        return 1 if assist_sandbox.read_state(d).get("state") == "failed" else code
    finally:
        done.set()
        t.join(timeout=5)


# ---- sizes asks: a new read's three sizes in a fresh sandbox (no scan, no repository) -------------------------------------

SIZES_KEYS = ("sizes_max_rows", "sizes_max_gb", "sizes_max_s", "sizes_timeout_s", "sizes_threads")
SIZES_IDLE_S = 60


def sizes_caps() -> dict:
    """The [assist] keys a sizes job runs under (the runner writes them from the console's settings)."""
    table = (assist.config_of(None).get("assist") or {})
    out = {k: table[k] for k in SIZES_KEYS if isinstance(table.get(k), (int, float)) and not isinstance(table.get(k), bool)}
    idle = table.get("sandbox_idle_s")
    out["idle_s"] = float(idle) if isinstance(idle, (int, float)) and not isinstance(idle, bool) and idle > 0 else SIZES_IDLE_S
    return out


def _sizes_record(ask_id: str, status: str, created: str, **kw) -> dict:
    return {"schema_version": 1, "id": ask_id, "kind": "sizes", "status": status, "created_at": created, **kw}


def take_sizes(out: Path, path: Path, caps: dict) -> str | None:
    """Measure one sizes ask of the inbox; the ask id, or None when the file is not one (moved to inbox/bad/)."""
    from .proofs import sizes as SZ
    try:
        doc = json.loads(path.read_text())
    except OSError:
        return None
    except ValueError:
        if time.time() - path.stat().st_mtime < 10:
            return None
        doc = None
    ask_id = str((doc or {}).get("id") or "") if isinstance(doc, dict) else ""
    if not assist.ID_RE.match(ask_id) or (not doc.get("cancel") and doc.get("kind") != "sizes"):
        bad = path.parent / "bad"
        bad.mkdir(exist_ok=True)
        os.replace(path, bad / path.name)
        print(f"{time.strftime('%H:%M:%S')} inbox: {path.name} is not a sizes ask: moved to bad/", flush=True)
        return None
    created = assist.now()
    if doc.get("cancel") or assist.load(out, ask_id) is not None:
        if doc.get("cancel") and assist.load(out, ask_id) is None:
            assist.save(out, _sizes_record(ask_id, "cancelled", created, finished_at=created))
        path.unlink(missing_ok=True)
        return ask_id
    req = (doc.get("inputs") or {}).get("request") if isinstance(doc.get("inputs"), dict) else None
    assist.save(out, _sizes_record(ask_id, "running", created))
    path.unlink(missing_ok=True)
    print(f"{time.strftime('%H:%M:%S')} sizes {ask_id}: measuring", flush=True)
    t0 = time.monotonic()
    try:
        got = SZ.measure(req, lambda line: print(f"{time.strftime('%H:%M:%S')} {ask_id} {line}", flush=True), caps)
        rec = _sizes_record(ask_id, "done", created, answer=got)
    except SZ.Cannot as e:
        rec = _sizes_record(ask_id, "failed", created, cannot=str(e)[:600])
    except Exception as e:      # noqa: BLE001 -- said on its record; the next ask is still measured
        rec = _sizes_record(ask_id, "failed", created, error=f"{type(e).__name__}: {str(e)[:300]}")
    rec.update(finished_at=assist.now(), seconds=round(time.monotonic() - t0, 1))
    assist.save(out, rec)
    print(f"{time.strftime('%H:%M:%S')} sizes {ask_id}: {rec['status']} in {rec['seconds']}s", flush=True)
    return ask_id


def serve_sizes(out: Path) -> int:
    """The sizes inbox of a runner's sizes job, until it is idle or stopped. 0."""
    caps = sizes_caps()
    d = Path(out)
    adir = d / assist.DIR
    inbox = adir / INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    stop = adir / assist_sandbox.STOP
    stop.unlink(missing_ok=True)
    started = assist.now()

    def state(st: str, why: str = "") -> None:
        doc = {"state": st, "engine": "", "started_at": started, "warm_at": started, "tables": [],
               **({"stopped_at": assist.now(), "stopped_reason": why} if why else {})}
        tmp = adir / f"{assist_sandbox.STATE}.tmp"
        tmp.write_text(json.dumps(doc))
        os.replace(tmp, adir / assist_sandbox.STATE)
    state("warm")       # nothing is kept warm: each ask has a fresh sandbox of its own
    print(f"{time.strftime('%H:%M:%S')} serving {d} (inbox {inbox}; sizes asks)", flush=True)
    last = time.monotonic()
    why = "idle"
    while True:
        if stop.exists():
            why = "stopped"
            break
        try:
            files = sorted((p for p in inbox.glob("*.json") if p.is_file()), key=lambda p: p.stat().st_mtime)
        except OSError:
            files = []
        for p in files:
            if stop.exists():
                break
            if take_sizes(d, p, caps):
                last = time.monotonic()
        if not files and time.monotonic() - last > float(caps["idle_s"]):
            break
        time.sleep(0.2)
    state("stopped", why)
    return 0


@assist_app.command("serve")
def serve_cmd(out: Path = typer.Option(..., "--out", help="The out dir holding the last scan's files."),
              engine: Optional[str] = typer.Option(None, "--engine", help="The engine to serve (default: the scan's first)."),
              sizes: bool = typer.Option(False, "--sizes", help="Answer sizes asks only, each in a fresh sandbox (no scan needed).")) -> None:
    """Keep the last scan's tables warm and answer the asks written to <out>/assist/inbox (a runner's assist job)."""
    try:
        code = serve_sizes(out.resolve()) if sizes else serve(out.resolve(), engine or "")
    except ValueError as e:
        print(f"CodeCop: {e}", file=sys.stderr)
        raise typer.Exit(2)
    raise typer.Exit(code)


def register(app) -> None:
    app.add_typer(assist_app, name="assist")
