"""The worker: slots, admission by the CPU and memory budgets, the claim loop, heartbeats, shutdown and recovery.

On start it removes every container, network and volume labelled codecop.runner=<this runner> except state volumes,
and releases each job it finds there (no work survives a worker restart; one recovery path).
A job is admitted only when its limits fit what is left of the budgets. With cap_to_share (default) a job's limits
are first capped to budget / max_jobs, so max_jobs jobs always fit together.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import threading
import traceback
import time

from . import agentenv, docker as dk
from .client import ProtocolError, RunnerClient
from .config import Config
from .events import RemoteSink
from .job import Job, JobOptions, Limits
from .redact import GLOBAL, Redactor, secret_values

log = logging.getLogger("codecop_runner.worker")
GIB = 2**30


def host_cpus() -> list[int]:
    import os
    try:
        return sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return list(range(os.cpu_count() or 0))


def slot_cpuset(cfg: Config, slot: int) -> str:
    """The CPUs of a job slot: block `slot` of sandbox_cpus_list (or this host's CPUs) cut into max_jobs blocks."""
    from .dockerfilter import cpu_set
    spec = str(getattr(cfg, "sandbox_cpus_list", "") or "").strip()
    if spec.lower() == "none":
        return ""
    cpus = sorted(cpu_set(spec)) if spec else host_cpus()
    n = max(1, cfg.max_jobs)
    per = len(cpus) // n
    if per < 1:
        return ""
    block = cpus[slot * per:(slot + 1) * per]
    return ",".join(str(c) for c in block)


class Admission:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.used_cpus = 0.0
        self.used_mem = 0
        self.running: dict[str, Limits] = {}
        self.slots: dict[str, int] = {}     # job -> its slot (which block of sandbox_cpus_list it is pinned to)

    def share(self) -> tuple[float, int]:
        n = max(1, self.cfg.max_jobs)
        return self.cfg.cpu_budget / n, int(self.cfg.memory_budget_gb * GIB / n)

    def fit(self, asked: Limits) -> Limits:
        if self.cfg.cap_to_share:
            cpus, mem = self.share()
            return asked.capped(cpus, mem)
        return asked.capped(self.cfg.cpu_budget, int(self.cfg.memory_budget_gb * GIB))

    def free_slots(self) -> int:
        with self.lock:
            if len(self.running) >= self.cfg.max_jobs:
                return 0
            # the smallest job the runner would take: the share (or what is left, when not capping)
            cpus, mem = self.share() if self.cfg.cap_to_share else (0.5, GIB)
            left_cpu = self.cfg.cpu_budget - self.used_cpus
            left_mem = self.cfg.memory_budget_gb * GIB - self.used_mem
            if left_cpu + 1e-6 < cpus or left_mem < mem:
                return 0
            return self.cfg.max_jobs - len(self.running)

    def take(self, job_id: str, limits: Limits) -> bool:
        with self.lock:
            if len(self.running) >= self.cfg.max_jobs:
                return False
            if self.used_cpus + limits.cpus > self.cfg.cpu_budget + 1e-6 or self.used_mem + limits.memory_bytes > self.cfg.memory_budget_gb * GIB:
                return False
            self.running[job_id] = limits
            slot = min(set(range(max(1, self.cfg.max_jobs))) - set(self.slots.values()), default=0)
            self.slots[job_id] = slot
            limits.sandbox_cpuset = slot_cpuset(self.cfg, slot)
            self.used_cpus += limits.cpus
            self.used_mem += limits.memory_bytes
            return True

    def give(self, job_id: str) -> None:
        with self.lock:
            lim = self.running.pop(job_id, None)
            self.slots.pop(job_id, None)
            if lim:
                self.used_cpus -= lim.cpus
                self.used_mem -= lim.memory_bytes


def resolve_io(cfg: Config, docker: dk.Docker) -> dict:
    """The I/O caps every job container and sandbox gets, as JobOptions fields."""
    wants_rate = bool(cfg.io_write_mbps or cfg.io_read_mbps)
    device = (docker.data_device() if cfg.io_device == "auto" else cfg.io_device) if wants_rate else ""
    if wants_rate:
        log.warning("byte-rate I/O caps are on (io_write_mbps/io_read_mbps): on some block devices a throttle "
                    "stalls writeback for the whole disk and wedges the Docker daemon; prefer io_weight and max_sandbox_loads")
    weight = cfg.io_weight if cfg.io_weight and docker.io_weight_supported(cfg.job_image) else 0
    if cfg.io_weight and not weight:
        log.info("blkio weight is not supported on this host (cgroup v2 without BFQ): per-device byte caps only")
    if (cfg.io_write_mbps or cfg.io_read_mbps) and not device:
        log.warning("no block device found for Docker's data root: set io_device for per-device I/O caps")
    return {"io_device": device, "io_weight": weight,
            "io_write_bps": int(cfg.io_write_mbps * 2**20) if device else 0,
            "io_read_bps": int(cfg.io_read_mbps * 2**20) if device else 0}


def recover(docker: dk.Docker, runner_id: str, client: RunnerClient | None) -> dict:
    """Remove what an earlier worker of this runner left (not state volumes) and release its jobs."""
    jobs: set[str] = set()
    for kind in ("container", "network", "volume"):
        for name in docker.labelled(kind, {dk.LABEL: "1", dk.RUNNER_LABEL: runner_id}):
            jid = docker.labels_of(kind, name).get(dk.JOB_LABEL)
            if jid:
                jobs.add(jid)
    removed = docker.remove_labelled({dk.RUNNER_LABEL: runner_id}, keep_roles=("state", "testdata"))
    released = []
    for jid in sorted(jobs):
        if client is None:
            continue
        try:
            client.release(jid)
            released.append(jid)
        except ProtocolError as e:
            log.warning("could not release %s: %s", jid, e)
    return {"removed": {k: len(v) for k, v in removed.items()}, "released": released}


_CPU_LAST: list = []


def cpu_busy() -> float | None:
    """Cores busy since the last call (from /proc/stat), the unit the console expects; the 1-minute load average
    where /proc/stat is not there."""
    try:
        with open("/proc/stat") as fh:
            parts = [int(x) for x in fh.readline().split()[1:]]
    except (OSError, ValueError):
        try:
            return round(os.getloadavg()[0], 2)
        except OSError:
            return None
    idle, total = parts[3] + (parts[4] if len(parts) > 4 else 0), sum(parts)
    prev = _CPU_LAST[:] if _CPU_LAST else None
    _CPU_LAST[:] = [idle, total]
    if not prev or total <= prev[1]:
        return None
    busy = 1 - (idle - prev[0]) / (total - prev[1])
    return round(max(0.0, busy) * (os.cpu_count() or 1), 2)


def host_load(work_dir) -> dict:
    """{cpu: cores busy, memory: bytes used, disk_free_bytes}."""
    load = {}
    cpu = cpu_busy()
    if cpu is not None:
        load["cpu"] = cpu
    try:
        with open("/proc/meminfo") as fh:
            info = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in fh if ":" in line}
        load["memory"] = info.get("MemTotal", 0) - info.get("MemAvailable", 0)
    except OSError:
        pass
    try:
        load["disk_free_bytes"] = shutil.disk_usage(work_dir if os.path.exists(work_dir) else "/").free
    except OSError:
        pass
    return load


class Worker:
    def __init__(self, cfg: Config, client: RunnerClient | None = None, docker: dk.Docker | None = None,
                 job_factory=None, audit_exec: bool = False):
        self.cfg = cfg
        self.client = client or RunnerClient(cfg.server, cfg.credential)
        self.docker = docker or dk.Docker(cfg.docker_bin)
        self.admission = Admission(cfg)
        self.stop = threading.Event()
        self.jobs: dict[str, Job] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.paused = False
        self.audit_exec = audit_exec
        self.job_factory = job_factory or Job
        self.done: list[dict] = []
        self.sandbox_slots = threading.BoundedSemaphore(max(1, cfg.max_sandbox_loads))
        self._io: dict | None = None

    @property
    def io(self) -> dict:
        if self._io is None:
            self._io = resolve_io(self.cfg, self.docker)
        return self._io

    def options(self) -> JobOptions:
        return JobOptions(job_image=self.cfg.job_image, runner_image=self.cfg.runner_image, runner_id=self.cfg.runner_key,
                          console_url=self.cfg.gateway_console_url, docker_socket=self.cfg.docker_socket,
                          sandbox_runtime=self.cfg.sandbox_runtime, sandbox_allow=self.cfg.sandbox_allow,
                          sandbox_max_containers=self.cfg.sandbox_max_containers, pids_limit=self.cfg.pids_limit,
                          gateway_networks=self.cfg.gateway_networks,
                          gateway_security_opts=self.cfg.gateway_security_opts, sandbox_slots=self.sandbox_slots,
                          **self.io,
                          stop_grace_seconds=self.cfg.stop_grace_seconds, audit_exec=self.audit_exec,
                          testdata_dir=str(self.cfg.work_path) if self.cfg.testdata else "",
                          testdata_budget_bytes=int(self.cfg.testdata_budget_gb * 2**30), runner_name=self.cfg.name,
                          attribution_depth=max(0, int(self.cfg.attribution_depth)))

    # ---- loops -------------------------------------------------------------------------------------------------
    def heartbeat_loop(self) -> None:
        while not self.stop.wait(self.cfg.heartbeat_seconds):
            try:
                ans = self.client.heartbeat(sorted(self.jobs), host_load(str(self.cfg.work_path)), {"job": self.cfg.job_image},
                                            test_data=self.testdata_inventory())
                self.paused = bool(ans.get("paused"))
                self.testdata_sweep((ans.get("test_data") or {}).get("remove") or [])
                wait = (ans.get("settings") or {}).get("claim_wait_seconds")
                if wait:
                    self.cfg.claim_wait_seconds = int(wait)
            except ProtocolError as e:
                log.warning("heartbeat failed: %s", e)

    def testdata_inventory(self) -> list[dict] | None:
        if not self.cfg.testdata:
            return None
        from . import testdata as td
        return td.inventory(td.Store(self.cfg.work_path, self.cfg.runner_key))

    def testdata_sweep(self, remove_ids=(), force: bool = False) -> list[dict]:
        """Saved test data: what the console asked to remove now; idle and over-budget copies every ten minutes."""
        if not self.cfg.testdata:
            return []
        if not remove_ids and not force and time.monotonic() - getattr(self, "_swept", 0.0) < 600:
            return []
        self._swept = time.monotonic()
        from . import testdata as td
        busy = {td.safe(str((j.ctx.job.get("repo") or {}).get("id") or (j.ctx.job.get("repo") or {}).get("full_name") or ""))
                for j in list(self.jobs.values())}
        try:
            gone = td.sweep(self.docker, td.Store(self.cfg.work_path, self.cfg.runner_key),
                            runner_budget_bytes=int(self.cfg.testdata_budget_gb * 2**30), remove_ids=remove_ids, busy=busy)
        except Exception:       # noqa: BLE001 - a sweep that failed is tried again later
            log.exception("saved test data sweep")
            return []
        for g in gone:
            log.info("saved test data removed: %s (%s)", g.get("id") or "-", g.get("why"))
        return gone

    def job_heartbeat_loop(self, job: Job) -> None:
        ctx = job.ctx
        # Heartbeats go on until the job's thread is done, through a cancel or a shutdown: stopping, cleanup and the
        # final calls all happen under the lease (and the job token stays valid for them).
        every = int(ctx.job.get("heartbeat_seconds") or self.cfg.heartbeat_seconds)
        while job.ctx.job["id"] in self.jobs and ctx.cancel_reason != "lease_lost":
            try:
                ans = self.client.job_heartbeat(ctx.job["id"], ctx.phase)
                if ans.get("cancel"):
                    ctx.cancel(ans.get("cancel_reason") or "cancelled")
            except ProtocolError as e:
                log.warning("job heartbeat %s failed: %s", ctx.job["id"], e)
                if e.status in (404, 409, 410):     # not_leased: taken back or cleaned up; stop, clean up, report nothing
                    ctx.cancel("lease_lost")
            for _ in range(every * 4):
                if job.ctx.job["id"] not in self.jobs:
                    return
                time.sleep(0.25)

    def with_runner_key(self, doc: dict) -> dict:
        """billing_source runner_key: the job document carries no key; the runner's own (agent_key_env) is used."""
        job, sec = doc["job"], doc.setdefault("secrets", {})
        if (job.get("agent_mode") == "agent" and not sec.get("agent") and job.get("billing_source") == "runner_key"
                and agentenv.provider(job) == "anthropic"):       # the runner's own key is an Anthropic key
            key = os.environ.get(self.cfg.agent_key_env, "") if self.cfg.agent_key_env else ""
            if key:
                sec["agent"] = {"source": "runner", "provider": "anthropic", "upstream": self.cfg.anthropic_upstream, "key": key}
        return doc

    def run_job(self, doc: dict, limits: Limits) -> None:
        doc = self.with_runner_key(doc)
        jid = doc["job"]["id"]
        redactor = Redactor(secret_values(doc.get("secrets")))
        GLOBAL.add(*redactor.values)
        sink = RemoteSink(redactor, self.client, jid).start()
        job = self.job_factory(doc, limits, self.options(), self.docker, sink, redactor)
        sink.on_lost = lambda: job.ctx.cancel("lease_lost")
        if doc["job"].get("kind") in ("prove", "build") or (doc["job"].get("kind") == "map" and doc["job"].get("input")):
            job.ctx.input_bundle = lambda: self.client.get_artifact(jid, "input.tar.gz")
        if doc["job"].get("kind") in ("scan", "pr_scan") and isinstance(doc["job"].get("file_cache"), dict):
            job.ctx.file_cache = lambda: self.client.get_artifact(jid, "file_cache.json.gz")
        if doc["job"].get("kind") == "assist":
            job.ctx.assist_client = self.client         # asks in, records out (phases/assist.py)
        self.jobs[jid] = job
        hb = threading.Thread(target=self.job_heartbeat_loop, args=(job,), daemon=True)
        hb.start()
        summary = None
        try:
            summary = job.run()
        except Exception as e:      # noqa: BLE001
            log.exception("job %s crashed", jid)
            sink.line(getattr(job.ctx, "phase", "") or "cleanup", "runner",
                      redactor("the runner's job code crashed:\n" + traceback.format_exc()[-8000:]))
            summary = {"state": "failed", "state_reason": "image_failed", "phases": [], "spent_usd": 0, "exit_code": None,
                       "message": redactor(str(e))[:300]}
        finally:
            sink.close()
            self.jobs.pop(jid, None)
            self.admission.give(jid)
        if job.ctx.cancel_reason == "lease_lost" or (self.stop.is_set() and job.ctx.cancel_reason == "shutdown"):
            try:
                if job.ctx.cancel_reason != "lease_lost":
                    self.client.release(jid)
            except ProtocolError:
                pass
            return
        for name, data in job.artifacts.items():
            try:
                kind = ("text/markdown" if name.endswith(".md") else "text/plain" if name.endswith(".log") else "application/gzip" if name.endswith(".gz")
                        else "application/json")
                self.client.artifact(jid, name, data, kind)
            except ProtocolError as e:
                log.warning("artifact %s of %s: %s", name, jid, e)
        body = {k: summary.get(k) for k in ("state", "state_reason", "phases", "spent_usd", "exit_code")}
        if summary.get("test_data"):
            body["test_data"] = summary["test_data"]
        if summary.get("bump"):
            body["bump"] = summary["bump"]          # spent past the budget to finish found issues (job.ledger_bump)
        if summary.get("budget_short"):
            body["budget_short"] = summary["budget_short"]      # what money left undone, with its estimate (a top-up)
        if summary.get("retry"):
            body["retry"] = True
        try:
            self.client.complete(jid, body)
        except ProtocolError as e:
            log.error("complete %s failed: %s", jid, e)
        self.done.append({"id": jid, **body})

    def claim_once(self) -> bool:
        slots = self.admission.free_slots()
        if slots <= 0 or self.paused:
            return False
        try:
            doc = self.client.claim(slots, self.cfg.claim_wait_seconds)
        except ProtocolError as e:
            log.warning("claim failed: %s", e)
            self.stop.wait(5)
            return False
        if not doc:
            return False
        if self.stop.is_set():
            # the long poll answered after shutdown began: the job goes straight back to the queue
            try:
                self.client.release(doc["job"]["id"], "shutdown")
            except ProtocolError:
                pass
            return False
        if doc.get("schema_version") != 1:
            log.error("job document schema_version %s is not supported; released", doc.get("schema_version"))
            try:
                self.client.release(doc["job"]["id"])
            except ProtocolError:
                pass
            return False
        jid = doc["job"]["id"]
        asked = Limits.from_doc(doc["job"].get("limits"), self.cfg.timeout_seconds)
        limits = self.admission.fit(asked)
        if not self.admission.take(jid, limits):
            log.info("job %s does not fit now; released", jid)
            try:
                self.client.release(jid)
            except ProtocolError:
                pass
            return False
        t = threading.Thread(target=self.run_job, args=(doc, limits), name=f"job-{jid}", daemon=True)
        self.threads[jid] = t
        t.start()
        return True

    def lock(self):
        """One worker per runner: a second one would take the first one's containers for leftovers and remove them."""
        import fcntl
        self.cfg.work_path.mkdir(parents=True, exist_ok=True)
        fh = open(self.cfg.work_path / f"worker-{self.cfg.runner_key}.lock", "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return None
        return fh

    def run(self, once: bool = False) -> int:
        self._lock = self.lock()
        if self._lock is None:
            log.error("another worker of runner %s is running on this host (lock in %s); not starting",
                      self.cfg.runner_key, self.cfg.work_path)
            return 3
        rec = recover(self.docker, self.cfg.runner_key, self.client)
        if rec["released"] or any(rec["removed"].values()):
            log.info("recovered: %s", rec)
        self.testdata_sweep(force=True)
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()

        def shutdown(signum, frame):
            log.info("stopping: running jobs are stopped and released")
            self.stop.set()
            for job in list(self.jobs.values()):
                job.ctx.cancel("shutdown")
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        while not self.stop.is_set():
            took = self.claim_once()
            if once and took:
                break
            if not took:
                self.stop.wait(1)
        for t in list(self.threads.values()):
            t.join()
        return 0
