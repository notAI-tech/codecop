"""Live status: post run events to the server while a scan works.

A scan must never fail or wait because of this. `emit` only appends to a list;
a background thread posts the list in batches with a short timeout. The first
failure is logged, later ones are silent, and after a few in a row posting
stops for the rest of the run. Events carry short labels and counts: no SQL
text, no absolute paths.

The event shape is schemas/run_event.schema.json; the types are listed in
the console's API.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = "run.json"
SCAN_FILE = "scan.json"     # {"scan_id"}: the `codecop scan` invocation an out dir belongs to, reported or not
POST_TIMEOUT_S = 5          # one events request
FLUSH_INTERVAL_S = 2.0      # how often the background thread posts what has gathered
BATCH = 200                 # events per request
MAX_PENDING = 2000          # unsent events kept while the server is unreachable; the oldest go first
MAX_FAILURES = 3            # failed posts in a row before giving up for this run
HEARTBEAT_S = 30            # with nothing to post for this long, post an empty batch: "still here"
EVENTS_FILE_ENV = "CODECOP_EVENTS_FILE"    # set (a hosted job): every event is also one JSON line in this file
JOB_ENV = "CODECOP_JOB_ID"  # set (a hosted job): the job this process works for


def current_job() -> str:
    """The hosted job this scan works for ("" outside one). A hosted repository's out dir is shared by its jobs: a run
    another job left in run.json (cancelled, finished, the scan before a top-up) is that job's, and a new job starts its
    own run (the server links a run to the job that created it). Within one job (a retry after running out of memory)
    the run is continued."""
    return os.environ.get(JOB_ENV, "").strip()[:80]


def append_event_file(stage: str, status: str, type: str, message: str = "", data: dict | None = None) -> None:
    """With CODECOP_EVENTS_FILE set, append the event as one JSON line, whether or not a server run exists. The hosted
    runner tails the file: a --no-upload pull-request scan shows stage progress on the job page this way. Never
    raises: a scan does not fail because of it."""
    path = os.environ.get(EVENTS_FILE_ENV)
    if not path:
        return
    event = {"stage": stage, "status": status, "type": type, "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
    if message:
        event["message"] = message[:200]
    if data:
        event["data"] = data
    try:
        line = json.dumps(event, ensure_ascii=False, default=str)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, TypeError, ValueError):
        pass


def new_scan_id() -> str:
    """One per `codecop scan` invocation; every engine run of that scan carries it."""
    return "scan_" + secrets.token_hex(12)


def load_scan_id(out_dir: Path) -> str:
    """The scan id an out dir was written under: scan.json, else the live run's run.json. "" when neither has one."""
    for name in (SCAN_FILE, STATE_FILE):
        try:
            value = json.loads((out_dir / name).read_text()).get("scan_id")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, str) and value:
            return value
    return ""


def save_scan_id(out_dir: Path, scan_id: str) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / SCAN_FILE).write_text(json.dumps({"scan_id": scan_id}, indent=1))
    except OSError:
        pass        # a read-only out dir loses the grouping of a later `codecop push`, nothing else


def load_state(out_dir: Path) -> dict | None:
    """The run an out dir is attached to: {"server", "run_id", "url", "project", "next_seq"}."""
    path = out_dir / STATE_FILE
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and isinstance(state.get("run_id"), str) else None


def save_state(out_dir: Path, state: dict) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / STATE_FILE).write_text(json.dumps(state, indent=1))
    except OSError:
        pass        # a read-only out dir costs --resume its run id, nothing else


def forget_state(out_dir: Path) -> None:
    try:
        (out_dir / STATE_FILE).unlink()
    except OSError:
        pass


class NullRun:
    """Stands in when a scan is not being reported: every call is a no-op."""
    run_id = ""
    url = ""
    continued = False

    def emit(self, stage: str, status: str, type: str, message: str = "", data: dict | None = None) -> None:
        append_event_file(stage, status, type, message, data)

    def flush(self) -> bool:
        return True

    def beat(self) -> bool:
        return False

    def close(self) -> None:
        pass


class LiveRun(NullRun):
    def __init__(self, client, run_id: str, *, url: str = "", out_dir: Path | None = None, state: dict | None = None,
                 seq: int = 0, continued: bool = False, background: bool = True, interval: float = FLUSH_INTERVAL_S,
                 timeout: int = POST_TIMEOUT_S, log=None, heartbeat: float = HEARTBEAT_S, clock=time.monotonic):
        self.client, self.run_id, self.url, self.continued = client, run_id, url, continued
        self.out_dir, self.state = out_dir, dict(state or {})
        self.timeout, self.interval, self.log = timeout, interval, log
        self.heartbeat, self.clock = heartbeat, clock
        self.last_post = self.last_try = clock()    # the run was just created or continued: the server heard from us
        self.seq = seq
        self.pending: list[dict] = []
        self.failures = 0
        self.warned = False
        self.disabled = False
        self.lock = threading.Lock()        # guards seq and pending
        self.posting = threading.Lock()     # one request at a time, so batches arrive in order
        self.wake = threading.Event()
        self.stop = False
        self.thread = None
        self._save()
        if background:
            self.thread = threading.Thread(target=self._loop, name="codecop-live", daemon=True)
            self.thread.start()

    def emit(self, stage: str, status: str, type: str, message: str = "", data: dict | None = None) -> None:
        """Queue one event. Never blocks on the network and never raises."""
        append_event_file(stage, status, type, message, data)
        if self.disabled:
            return
        event = {"stage": stage, "status": status, "type": type,
                 "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
        if message:
            event["message"] = message[:200]
        if data:
            event["data"] = data
        with self.lock:
            event["seq"] = self.seq
            self.seq += 1
            self.pending.append(event)
            if len(self.pending) > MAX_PENDING:
                del self.pending[:len(self.pending) - MAX_PENDING]

    def flush(self) -> bool:
        """Post what is queued, one batch per request. False when a post failed."""
        with self.posting:
            while not self.disabled:
                with self.lock:
                    batch = self.pending[:BATCH]
                if not batch:
                    return True
                self.last_try = self.clock()
                try:
                    self.client.send_events(self.run_id, batch, timeout=self.timeout)
                except Exception as exc:    # the server being down, slow or wrong must not reach the scan
                    self.failures += 1
                    if not self.warned and self.log:
                        self.log(f"Could not report progress to the server ({str(exc)[:160]}). The scan continues.")
                    self.warned = True
                    if self.failures >= MAX_FAILURES:
                        self.disabled = True
                        with self.lock:
                            self.pending.clear()
                    return False
                self.failures = 0
                self.last_post = self.clock()
                with self.lock:
                    sent = {e["seq"] for e in batch}
                    self.pending = [e for e in self.pending if e["seq"] not in sent]
                self._save()
            return False

    def beat(self) -> bool:
        """The heartbeat: when nothing was posted (or tried) for `heartbeat` seconds, post an empty batch, so
        the server can tell a long agent call from a CLI that was killed. Events that are flowing are the
        heartbeat already: this adds a request only to a silence. True when one was sent.

        It goes on after event posting was given up on, without logging, and a heartbeat that gets through
        turns event posting back on: the server is reachable again."""
        if self.clock() - max(self.last_post, self.last_try) < self.heartbeat:
            return False
        send = getattr(self.client, "heartbeat", None)
        if send is None:
            return False
        with self.posting:
            self.last_try = self.clock()
            try:
                send(self.run_id, int(self.heartbeat), timeout=self.timeout)
            except Exception:       # same rule as events: nothing here may reach the scan
                return False
            self.last_post = self.clock()
            self.failures = 0
            self.disabled = False
        return True

    def close(self) -> None:
        """Post the rest and stop the thread. Waits at most a little over one request timeout."""
        self.stop = True
        self.wake.set()
        if self.thread is not None:
            self.thread.join(self.timeout + 2)
            self.thread = None
        else:
            self.flush()

    def _loop(self) -> None:
        while not self.stop:
            self.wake.wait(self.interval)
            self.flush()
            if not self.stop:
                self.beat()
        self.flush()

    def _save(self) -> None:
        if self.out_dir is not None:
            save_state(self.out_dir, {**self.state, "run_id": self.run_id, "url": self.url, "next_seq": self.seq})
