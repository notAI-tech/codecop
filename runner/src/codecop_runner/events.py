"""Job events and the job log: batched, redacted, sent to the console (or written to a directory with no console).

The scan's stage progress comes from the CLI itself: with CODECOP_EVENTS_FILE=/out/events.jsonl every LIVE.emit is
also a line there (cli/src/codecop/live.py). EventsTail reads that file out of the scan container through the archive
API (nothing runs inside the container) and forwards new lines as job events.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .redact import Redactor

log = logging.getLogger("codecop_runner.events")

FLUSH_SECONDS = 2.0
LOG_CHUNK_BYTES = 60 * 1024      # UTF-8 bytes of one chunk's text: under the console's limit per chunk (64 KB)
STREAMS = {"stdout": 1, "stderr": 2, "runner": 3}
PHASES = ("prepare", "fetch", "pull", "scan", "publish", "cleanup")
STAGES = ("discover", "rank", "profile", "bench", "report", "run")
STATUSES = ("started", "progress", "finished", "failed")
TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){0,2}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def pieces(text: str, limit: int = LOG_CHUNK_BYTES) -> list[str]:
    """`text` in order, each piece at most `limit` bytes of UTF-8: cut after a line end where there is one, and never
    inside a character."""
    data, out, at = text.encode("utf-8", "replace"), [], 0
    while len(data) - at > limit:
        cut = data.rfind(b"\n", at, at + limit) + 1
        if cut <= at:
            cut = at + limit
            while cut > at + 1 and data[cut] & 0xC0 == 0x80:
                cut -= 1
        out.append(data[at:cut].decode("utf-8"))
        at = cut
    return out + ([data[at:].decode("utf-8")] if at < len(data) else [])


class Sink:
    """Collects events and log lines of one job. Subclasses decide where they go."""

    def __init__(self, redactor: Redactor):
        self.redact = redactor
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.chunks: list[dict] = []
        self.event_seq = 0
        self.log_seq = 0
        self.pending_text: dict[tuple[str, int], list[str]] = {}
        self.all_events: list[dict] = []        # what was sent, for the job summary and tests
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "Sink":
        self._thread = threading.Thread(target=self._loop, name="codecop-sink", daemon=True)
        self._thread.start()
        return self

    def event(self, phase: str, type: str, *, stage: str = "", status: str = "", message: str = "",
              data: dict | None = None, at: str | None = None) -> None:
        # the shape the console accepts for job events: known phases, stages and statuses, a short
        # dotted type, data at most 16 KB without dsn/password keys. Anything else is folded in, never sent as is.
        extra = {}
        if phase not in PHASES:
            extra["phase_was"], phase = phase, "scan" if phase.startswith("scan") else "prepare"
        if stage and stage not in STAGES:
            extra["stage"], stage = stage, ""
        if status and status not in STATUSES:
            extra["status"], status = status, "progress"
        if not TYPE.fullmatch(type or ""):
            extra["type"], type = str(type)[:80], "runner.event"
        ev = {"phase": phase, "stage": stage, "status": status, "type": type, "at": at or now(),
              "message": self.redact(message)[:500]}
        if data or extra:
            clean = {k: v for k, v in (data or {}).items() if k.lower() not in ("dsn", "password")}
            clean.update(extra)
            text = self.redact(json.dumps(clean, default=str))
            ev["data"] = json.loads(text) if len(text) <= 16000 else {"truncated": True, "keys": sorted(clean)[:50], **extra}
        with self.lock:
            ev["seq"] = self.event_seq
            self.event_seq += 1
            self.events.append(ev)
            self.all_events.append(ev)

    def line(self, phase: str, stream: str, text: str) -> None:
        text = self.redact(text.rstrip("\n")) + "\n"
        key = (phase, STREAMS.get(stream, 3))
        with self.lock:
            buf = self.pending_text.setdefault(key, [])
            buf.append(text)
            if sum(len(x) for x in buf) >= LOG_CHUNK_BYTES:
                self._cut(key)

    def _cut(self, key) -> None:
        buf = self.pending_text.pop(key, [])
        for piece in pieces("".join(buf)):       # already redacted, line by line
            self.chunks.append({"seq": self.log_seq, "phase": key[0], "stream": key[1], "at": now(), "text": piece})
            self.log_seq += 1

    def flush(self) -> None:
        with self.lock:
            for key in list(self.pending_text):
                self._cut(key)
            events, self.events = self.events, []
            chunks, self.chunks = self.chunks, []
        if not events and not chunks:
            return
        try:
            self.send(events, chunks)
        except Exception as e:      # noqa: BLE001 - kept and retried at the next flush
            status = getattr(e, "status", 0)
            if 400 <= status < 500 and status not in (408, 429):
                # the server refuses this batch as it is: sending it again cannot help, and would hold back the rest
                log.warning("job events/log refused (%s); %d events and %d log chunks dropped", e, len(events), len(chunks))
                return
            log.warning("could not send job events/log (%s); will retry", e)
            with self.lock:
                self.events[:0] = events
                self.chunks[:0] = chunks
                del self.events[:-20000], self.chunks[:-2000]      # a long outage keeps the newest

    def send(self, events: list[dict], chunks: list[dict]) -> None:
        raise NotImplementedError

    def _loop(self) -> None:
        while not self._stop.wait(FLUSH_SECONDS):
            self.flush()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(5)
        self.flush()


class RemoteSink(Sink):
    def __init__(self, redactor: Redactor, client, job_id: str):
        super().__init__(redactor)
        self.client, self.job_id = client, job_id

        self.lost = False           # 409 not_leased: the job is no longer ours; nothing more is sent
        self.on_lost = None

    def send(self, events, chunks):
        from .client import ProtocolError
        if self.lost:
            return
        try:
            for i in range(0, len(events), 200):
                self.client.events(self.job_id, events[i:i + 200])
            for i in range(0, len(chunks), 16):
                self.client.log(self.job_id, chunks[i:i + 16])
        except ProtocolError as e:
            if e.status != 409:
                raise
            self.lost = True
            if self.on_lost:
                self.on_lost()


class LocalSink(Sink):
    """No console: events.jsonl and job.log in a directory. Also echoes to the terminal when `echo`."""

    def __init__(self, redactor: Redactor, directory: Path, echo: bool = True):
        super().__init__(redactor)
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.echo = echo

    def send(self, events, chunks):
        with open(self.dir / "job_events.jsonl", "a") as fh:
            for e in events:
                fh.write(json.dumps(e) + "\n")
        with open(self.dir / "job.log", "a") as fh:
            for c in chunks:
                fh.write(c["text"])
        if self.echo:
            for e in events:
                if e["type"].startswith(("phase.", "security.", "job.")) or e.get("status") in ("finished", "failed"):
                    print(f"[{e['phase']}] {e['type']} {e.get('stage', '')} {e.get('message', '')}".rstrip(), flush=True)


class EventsTail:
    """Forward new lines of the out volume's events.jsonl as job events.

    The file is followed by a sidecar container (the job image, `tail -F`, the out volume read-only, no network, the
    scan user), whose output the worker reads as a stream. Nothing is copied out of the scan container while it runs:
    `docker cp` racing a container that is being stopped can leave the daemon's copy waiting for good."""

    def __init__(self, docker, sink: Sink, *, volume: str, image: str, name: str, labels: dict, user: str,
                 offset: int = 0, path: str = "/out/events.jsonl", phase: str = "scan"):
        self.docker, self.sink, self.phase = docker, sink, phase
        self.volume, self.image, self.name, self.labels, self.user = volume, image, name, labels, user
        self.offset, self.path = offset, path
        self.last: dict = {}
        self.count = 0
        self.proc = None
        self._thread: threading.Thread | None = None

    def handle(self, raw: str) -> None:
        try:
            e = json.loads(raw)
        except ValueError:
            return
        if not isinstance(e, dict):
            return
        self.last = e
        self.count += 1
        self.sink.event(self.phase, str(e.get("type", ""))[:80], stage=str(e.get("stage", ""))[:40],
                        status=str(e.get("status", ""))[:20], message=str(e.get("message", ""))[:200],
                        data=e.get("data") if isinstance(e.get("data"), dict) else None, at=e.get("at"))

    def start(self) -> "EventsTail":
        import subprocess
        self.docker.run("rm", "-f", self.name, check=False)
        args = [self.docker.bin, "run", "--rm", "--name", self.name, "--network", "none", "--user", self.user, "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "16", "--memory", "64m", "--cpus", "0.25",
                "-v", f"{self.volume}:/out:ro"]
        for k, v in self.labels.items():
            args += ["--label", f"{k}={v}"]
        args += [self.image, "tail", "-c", f"+{self.offset + 1}", "-F", self.path]
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                     errors="replace")

        def loop():
            for line in self.proc.stdout:
                if line.endswith("\n"):
                    self.handle(line)
        self._thread = threading.Thread(target=loop, name="codecop-events-tail", daemon=True)
        self._thread.start()
        return self

    def stop(self, linger: float = 2.5) -> None:
        """After the writer has exited: give tail -F a moment for its last lines, then remove the sidecar."""
        time.sleep(linger)
        self.docker.run("rm", "-f", self.name, check=False)
        if self.proc:
            try:
                self.proc.wait(10)
            except Exception:       # noqa: BLE001
                self.proc.kill()
        if self._thread:
            self._thread.join(5)


def wait_until(pred, timeout: float, every: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(every)
    return pred()
