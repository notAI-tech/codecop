"""The runner protocol between a runner and its console: register, heartbeat, claim, and per job heartbeat,
events, log, artifacts, complete, release. Outbound HTTPS only. The claim answer (the job document) is the one place
secrets arrive; it is never logged.
"""

from __future__ import annotations

import logging
import platform
import os

import httpx

from . import __version__

log = logging.getLogger("codecop_runner.client")
PREFIX = "/api/v1/runner"


class ProtocolError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.code = ""


class RunnerClient:
    def __init__(self, server: str, credential: str = "", *, timeout: float = 30.0, transport=None):
        self.server = server.rstrip("/")
        self.credential = credential
        self.http = httpx.Client(base_url=self.server, timeout=timeout, transport=transport,
                                 headers={"User-Agent": f"codecop-runner/{__version__}"})

    def _call(self, method: str, path: str, *, json=None, content=None, headers=None, timeout=None, ok=(200, 201, 204)):
        h = dict(headers or {})
        if self.credential:
            h["Authorization"] = f"Bearer {self.credential}"
        try:
            r = self.http.request(method, PREFIX + path, json=json, content=content, headers=h,
                                  timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT)
        except httpx.HTTPError as e:
            raise ProtocolError(0, f"cannot reach {self.server}: {type(e).__name__}") from None
        if r.status_code not in ok:
            body: dict = {}
            try:
                parsed = r.json()
                body = parsed if isinstance(parsed, dict) else {}
                msg = body.get("message") or body.get("detail") or body.get("error") or ""
            except ValueError:
                msg = r.text[:200]
            err = ProtocolError(r.status_code, str(msg)[:300])
            err.code = str(body.get("error", ""))
            raise err
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    # ---- runner -------------------------------------------------------------------------------------------------
    def register(self, token: str, *, name: str, max_jobs: int, capabilities: list[str]) -> dict:
        mem = 0
        try:
            mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            pass
        body = {"token": token, "name": name, "version": __version__, "os": platform.system().lower(),
                "arch": platform.machine(), "cpus": os.cpu_count(), "memory_bytes": mem, "max_jobs": max_jobs,
                "capabilities": capabilities}
        return self._call("POST", "/register", json=body)

    def heartbeat(self, running_jobs: list[str], load: dict, images: dict, test_data: list[dict] | None = None) -> dict:
        body = {"running_jobs": running_jobs, "load": load, "version": __version__, "images": images}
        if test_data is not None:
            body["test_data"] = test_data       # the saved test data this runner holds (metadata only)
        return self._call("POST", "/heartbeat", json=body) or {}

    def claim(self, slots: int, wait_seconds: int, capabilities: list[str] | None = None) -> dict | None:
        """The job document (schemas/runner_job.schema.json), or None (204: nothing to do)."""
        body = {"slots": slots, **({"capabilities": capabilities} if capabilities else {})}
        return self._call("POST", "/claim", json=body, timeout=wait_seconds + 15)

    # ---- one job ------------------------------------------------------------------------------------------------
    def job_heartbeat(self, job_id: str, phase: str) -> dict:
        return self._call("POST", f"/jobs/{job_id}/heartbeat", json={"phase": phase}) or {}

    def events(self, job_id: str, events: list[dict]) -> None:
        self._call("POST", f"/jobs/{job_id}/events", json={"events": events})

    def log(self, job_id: str, chunks: list[dict]) -> None:
        self._call("POST", f"/jobs/{job_id}/log", json={"chunks": chunks})

    def artifact(self, job_id: str, name: str, data: bytes, content_type: str = "application/json") -> None:
        import hashlib
        self._call("PUT", f"/jobs/{job_id}/artifacts/{name}", content=data, timeout=300,
                   headers={"Content-Type": content_type, "X-Content-Sha256": hashlib.sha256(data).hexdigest()})

    def get_artifact(self, job_id: str, name: str) -> bytes:
        """An input artifact (`input.tar.gz` of a prove job); its X-Content-Sha256 is checked."""
        import hashlib
        h = {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        r = self.http.get(f"{PREFIX}/jobs/{job_id}/artifacts/{name}", headers=h, timeout=300)
        if r.status_code != 200:
            raise ProtocolError(r.status_code, r.text[:200])
        want = r.headers.get("x-content-sha256", "")
        if want and hashlib.sha256(r.content).hexdigest() != want:
            raise ProtocolError(0, f"{name}: checksum mismatch")
        return r.content

    # ---- a query check (job kind assist, phases/assist.py) ------------------------------------------------------
    def asks_next(self, job_id: str, sandbox: dict | None = None, wait_seconds: int = 20) -> dict:
        """Long-poll: {asks: [{id, kind, inputs}], stop: "" | "yield" | "newer_scan" | "idle_cap" | "cancelled"}."""
        return self._call("POST", f"/jobs/{job_id}/asks/next", json={"sandbox": sandbox} if sandbox else {},
                          timeout=wait_seconds + 15) or {}

    def put_ask(self, job_id: str, ask_id: str, record: dict, sandbox: dict | None = None) -> dict:
        """The CLI's ask record (and sandbox.json); {state} of the ask after."""
        body = {"record": record, **({"sandbox": sandbox} if sandbox else {})}
        return self._call("PUT", f"/jobs/{job_id}/asks/{ask_id}", json=body) or {}

    def put_sandbox(self, job_id: str, sandbox: dict) -> None:
        self._call("PUT", f"/jobs/{job_id}/sandbox", json={"sandbox": sandbox})

    def complete(self, job_id: str, body: dict) -> dict:
        return self._call("POST", f"/jobs/{job_id}/complete", json=body) or {}

    def release(self, job_id: str, reason: str = "") -> dict:
        return self._call("POST", f"/jobs/{job_id}/release", json={"reason": reason} if reason else {}) or {}
