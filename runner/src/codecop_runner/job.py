"""One job: prepare, the phases (fetch, [pull], scan), publish, cleanup; timeout and cancel.

prepare   networks qj-<id>-ctl, qj-<id>-sbx (and qj-<id>-db with stored connections), all --internal, plus
          qj-<id>-egr (the gateway's own way out, nothing else on it); volumes src and out (or the repository's
          state volume); the gateway, configured over stdin
fetch     phases/fetch.py          pull   phases/pull.py                           scan   phases/scan.py
publish   artifacts out of the out volume through the archive API, the job summary, the agent spend from the CLI's ledger
cleanup   every container, network and volume labelled codecop.job=<id>; the state volume stays

Every phase container: the job image, non-root, read-only root filesystem, all capabilities dropped,
no-new-privileges, pids/CPU/memory limits, tmpfs /tmp, $HOME and /work (the working directory: never /src).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import agentenv, docker as dk
from .events import EventsTail, Sink, now
from .phases import PhaseResult, load_phases
from .redact import Redactor, secret_values

log = logging.getLogger("codecop_runner.job")

GIB = 2**30


@dataclass
class Limits:
    job_cpus: float = 4.0
    job_memory_bytes: int = 10 * GIB
    sandbox_cpus: float = 6.0
    sandbox_memory_bytes: int = 10 * GIB
    timeout_seconds: int = 14400
    sandbox_cpuset: str = ""        # the CPUs the job's sandboxes are pinned to (the runner's slot, never the job document)

    @classmethod
    def from_doc(cls, doc: dict | None, default_timeout: int = 14400) -> "Limits":
        doc = doc or {}
        d = cls(timeout_seconds=default_timeout)
        return cls(job_cpus=float(doc.get("job_cpus") or d.job_cpus),
                   job_memory_bytes=int(doc.get("job_memory_bytes") or d.job_memory_bytes),
                   sandbox_cpus=float(doc.get("sandbox_cpus") or d.sandbox_cpus),
                   sandbox_memory_bytes=int(doc.get("sandbox_memory_bytes") or d.sandbox_memory_bytes),
                   timeout_seconds=int(doc.get("timeout_seconds") or d.timeout_seconds))

    @property
    def cpus(self) -> float:
        return self.job_cpus + self.sandbox_cpus

    @property
    def memory_bytes(self) -> int:
        return self.job_memory_bytes + self.sandbox_memory_bytes

    def capped(self, cpus: float, memory_bytes: int) -> "Limits":
        """Scaled down (job and sandbox alike) so the total fits in cpus / memory_bytes."""
        f_cpu = min(1.0, cpus / self.cpus) if self.cpus else 1.0
        f_mem = min(1.0, memory_bytes / self.memory_bytes) if self.memory_bytes else 1.0
        return Limits(job_cpus=round(self.job_cpus * f_cpu, 2), sandbox_cpus=round(self.sandbox_cpus * f_cpu, 2),
                      job_memory_bytes=int(self.job_memory_bytes * f_mem),
                      sandbox_memory_bytes=int(self.sandbox_memory_bytes * f_mem), timeout_seconds=self.timeout_seconds,
                      sandbox_cpuset=self.sandbox_cpuset)

    def to_dict(self) -> dict:
        # the job document's limits (schemas/job.schema.json): the CPU set is the runner's, never part of a document
        return {k: v for k, v in self.__dict__.items() if k != "sandbox_cpuset"}


def safe_name(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "-", text)[:n].strip("-.") or "x"


def state_volume_name(runner_key: str, repo_key: str) -> str:
    """A repository's state volume. A worker's is named by its runner key as well: repository ids are per console, so
    two consoles' runners on one host must never share `repository 1`'s state.
    `codecop-runner local` (runner key "local") keeps the plain name."""
    if not repo_key:
        return ""
    if runner_key and runner_key != "local":
        return f"qr-{safe_name(runner_key, 40)}-{safe_name(repo_key, 60)}-state"
    return f"qr-{safe_name(repo_key, 60)}-state"


class GatewayHandle:
    """The gateway container, attached over `docker start -a -i`: config on stdin, control lines after it."""

    def __init__(self, docker: dk.Docker, name: str, sink: Sink, phase_of):
        self.docker, self.name, self.sink, self.phase_of = docker, name, sink, phase_of
        self.proc: subprocess.Popen | None = None
        self.replies: queue.Queue = queue.Queue()
        self.stats: dict = {}
        self.lock = threading.Lock()

    def start(self, config: dict, timeout: float = 60) -> dict:
        self.proc = subprocess.Popen([self.docker.bin, "start", "-a", "-i", self.name], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._read, args=(self.proc.stdout, "stdout"), daemon=True).start()
        threading.Thread(target=self._read, args=(self.proc.stderr, "stderr"), daemon=True).start()
        self.proc.stdin.write(json.dumps(config) + "\n")
        self.proc.stdin.flush()
        return self.wait_for("ready", timeout)

    def _read(self, stream, kind: str) -> None:
        for line in stream:
            if kind == "stdout" and line.startswith("@gw "):
                try:
                    obj = json.loads(line[4:])
                except ValueError:
                    continue
                if "event" in obj:
                    ev = obj.pop("event")
                    self.sink.event(self.phase_of(), ev, status="failed", message=f"{obj.get('method', '')} {obj.get('path', '')}".strip(), data=obj)
                    continue
                if "stats" in obj:
                    self.stats = obj["stats"]
                self.replies.put(obj)
            else:
                self.sink.line(self.phase_of(), kind, line)

    def wait_for(self, key: str, timeout: float = 15) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                obj = self.replies.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            if key in obj:
                return obj
        raise RuntimeError(f"the gateway did not answer ({key})")

    def send(self, cmd: dict, reply: str | None = None, timeout: float = 15) -> dict:
        with self.lock:
            if not self.proc or self.proc.poll() is not None:
                raise RuntimeError("the gateway is not running")
            self.proc.stdin.write(json.dumps(cmd) + "\n")
            self.proc.stdin.flush()
            return self.wait_for(reply, timeout) if reply else {}

    def open(self, route: str) -> None:
        self.send({"cmd": "open", "route": route}, "ok")

    def close(self, route: str) -> None:
        try:
            self.send({"cmd": "close", "route": route}, "ok")
        except RuntimeError:
            pass

    def forward(self, name: str, network: str, listen_port: int, host: str, port: int) -> str:
        """A plain TCP forward to host:port, bound on the gateway's address in `network`. Returns that address
        (for --add-host <real host name>:<address> on the container that uses it)."""
        got = self.send({"cmd": "forward", "name": name, "network": network, "listen_port": listen_port, "host": host, "port": port},
                        "forward", timeout=30)
        if got.get("error"):
            raise RuntimeError(f"gateway forward failed: {got['error']}")
        return got["ip"]

    def final_stats(self) -> dict:
        try:
            self.send({"cmd": "stats"}, "stats", timeout=5)
        except RuntimeError:
            pass
        return self.stats

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


@dataclass
class JobOptions:
    job_image: str = "codecop-job:local"
    runner_image: str = "codecop-runner:local"
    runner_id: str = "local"
    console_url: str = ""               # overrides the job document's console.url for the gateway (runner config)
    docker_socket: str = "/var/run/docker.sock"
    sandbox_runtime: str = "runc"
    sandbox_allow: list[str] = field(default_factory=lambda: ["clickhouse/clickhouse-server", "postgres"])
    sandbox_max_containers: int = 4
    gateway_networks: list[str] = field(default_factory=list)
    gateway_security_opts: list[str] = field(default_factory=list)
    io_device: str = ""
    io_write_bps: int = 0
    io_read_bps: int = 0
    io_weight: int = 0
    sandbox_slots: object = None        # a threading.Semaphore shared by the runner's jobs (max_sandbox_loads)
    pids_limit: int = 4096
    stop_grace_seconds: int = 30
    audit_exec: bool = False
    local_source: str = ""              # `local --repo PATH`: bind-mounted read-only into fetch only
    artifacts_dir: Path | None = None   # `local`: the whole out dir is copied here
    use_state_volume: bool = True
    testdata_dir: str = ""              # the work directory: saved test data records live under it (testdata.Store)
    testdata_budget_bytes: int = 0      # the runner's own cap on all saved test data (runner.toml testdata_budget_gb)
    runner_name: str = ""
    attribution_depth: int = 0          # runner.toml attribution_depth: 0 the whole history, else a shallow fetch


class JobContext:
    FETCH_UID = "10002:10002"
    SCAN_UID = "10001:10001"

    def __init__(self, doc: dict, limits: Limits, opts: JobOptions, docker: dk.Docker, sink: Sink, redactor: Redactor):
        self.doc = doc
        self.job: dict = doc["job"]
        self.secrets: dict = doc.get("secrets") or {}
        self.limits, self.opts, self.docker, self.sink, self.redact = limits, opts, docker, sink, redactor
        self.id = safe_name(self.job["id"], 48)
        self.labels = {dk.LABEL: "1", dk.RUNNER_LABEL: opts.runner_id, dk.JOB_LABEL: self.job["id"],
                       dk.ORG_LABEL: str((self.job.get("org") or {}).get("id", ""))}
        self.networks: dict[str, str] = {}
        self.volumes: dict[str, str] = {}
        self.gateway: GatewayHandle | None = None
        self.local_source = opts.local_source
        self.seed_from = ""
        self.base_out = ""
        self.fetched: dict = {}
        self.package_sources: list = []          # the frontend part's package sources cloned by fetch (phases/fetch.py)
        self.audit_exec = opts.audit_exec
        # the console the gateway's /codecop route forwards to: the runner's override (a console on this host, as a
        # container reaches it), else the job document's console.url
        self.console_url = opts.console_url or (self.job.get("console") or {}).get("url") or ""
        self.console = bool(self.console_url and (self.secrets.get("console") or {}).get("token"))
        self.image = (doc.get("images") or {}).get("job") or opts.job_image
        has_key = agentenv.has_credentials(self.job, self.secrets.get("agent"))
        self.agent_mode = "agent" if self.job.get("agent_mode", "agent") == "agent" and has_key else "free"
        self.phase = "prepare"
        self.cancel_reason = ""
        self._cancel = threading.Event()
        self.timed_out = False
        self.deadline = time.monotonic() + limits.timeout_seconds
        self.containers: list[str] = []
        self.step_exits: dict = {}
        self.map_report: dict | None = None     # a map job: its mode, steps and spend per step (phases/archmap.py)
        self.oom_roles: list[str] = []      # phase containers the kernel stopped for memory (State.OOMKilled)
        self.out_is_state = False           # /out is the repository's state volume: it outlives the job
        self.input_bundle = None            # prove: a callable returning input.tar.gz (the worker downloads it)
        self.file_cache = None              # scan, pr_scan: a callable returning the repository's file_cache.json.gz
        self.assist_client = None           # assist: the RunnerClient for asks/next and the records (the worker sets it)
        self.testdata = None                # testdata.JobTestData: the repository's saved test data for this job
        if opts.testdata_dir and self.job.get("kind") in ("scan", "pr_scan", "assist") and self.job.get("repo"):
            from . import testdata as td
            self.testdata = td.JobTestData(self, td.Store(Path(opts.testdata_dir), opts.runner_id), opts.testdata_budget_bytes,
                                           opts.runner_name)
        self._cli_help: dict[str, bool] = {}

    # ---- cancel and timeout ------------------------------------------------------------------------------------
    def cancel(self, reason: str = "cancelled") -> None:
        self.cancel_reason = self.cancel_reason or reason
        self._cancel.set()

    def cancelled(self) -> bool:
        if not self._cancel.is_set() and time.monotonic() > self.deadline:
            self.timed_out = True
            self.cancel("timeout")
        return self._cancel.is_set()

    # ---- containers --------------------------------------------------------------------------------------------
    def cname(self, role: str) -> str:
        return f"qj-{self.id}-{safe_name(role, 24)}"

    def io_args(self) -> list[str]:
        o, out = self.opts, []
        if o.io_weight:
            out += ["--blkio-weight", str(o.io_weight)]
        if o.io_device and o.io_write_bps:
            out += ["--device-write-bps", f"{o.io_device}:{int(o.io_write_bps)}"]
        if o.io_device and o.io_read_bps:
            out += ["--device-read-bps", f"{o.io_device}:{int(o.io_read_bps)}"]
        return out

    def cli_has(self, words: str) -> bool:
        """Does the job image's CodeCop CLI have this subcommand? Asked once, in a container with no network."""
        if words not in self._cli_help:
            *group, leaf = words.split()
            proc = self.docker.run("run", "--rm", "--network", "none", "--label", "codecop=1", "--label",
                                   f"{dk.JOB_LABEL}={self.job['id']}", "--user", self.SCAN_UID, "--read-only",
                                   "--cap-drop", "ALL", "--cpus", "1", "--memory", "512m", "--pids-limit", "64",
                                   self.image, "codecop", *group, "--help", check=False)
            self._cli_help[words] = bool(re.search(rf"^\W*{re.escape(leaf)}\b", proc.stdout or "", re.M))
        return self._cli_help[words]

    def run_container(self, role: str, argv: list[str], *, env: dict | None = None, mounts: list | None = None,
                      networks: list[str] | None = None, user: str = "10001:10001", on_line=None,
                      tail_events: bool = False, audit: bool = False, extra_args: list[str] | None = None,
                      stdin: str | None = None, image: str | None = None, on_err=None) -> int:
        """Run one phase container to its end; its output goes to the job log (redacted). Returns the exit code
        (-1 when it could not start). The container is kept until cleanup, so its out volume can be read."""
        name = self.cname(role)
        self.docker.run("rm", "-f", "-v", name, check=False)
        lim = self.limits
        # the tmpfs owner: Docker takes uid=, Podman refuses it and chowns to the container's user with U
        own = ",U" if os.path.basename(self.docker.bin).startswith("podman") else ",uid=" + user.split(":")[0]
        args = ["create", "--name", name, "--user", user, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", str(self.opts.pids_limit), *self.io_args(),
                "--cpus", f"{lim.job_cpus:g}", "--memory", str(lim.job_memory_bytes), "--memory-swap", str(lim.job_memory_bytes),
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=2g", "--tmpfs", "/home/codecop:rw,nosuid,nodev,size=1g" + own,
                "--tmpfs", "/work:rw,noexec,nosuid,nodev,size=64m" + own, "-w", "/work",
                "--label", f"{dk.ROLE_LABEL}={role}"]
        for k, v in self.labels.items():
            args += ["--label", f"{k}={v}"]
        nets = list(networks or [])
        args += ["--network", nets[0] if nets else "none"]
        for k, v in (env or {}).items():
            args += ["-e", f"{k}={v}"]
        for src, dst, ro in mounts or []:
            args += ["-v", f"{src}:{dst}{':ro' if ro else ''}"]
        if audit:
            args += ["-v", f"{self.volumes['audit']}:/audit"]
            argv = ["strace", "-f", "-qq", "-e", "trace=execve", "-s", "256", "-o", f"/audit/{safe_name(role)}.trace", *argv]
        if stdin is not None:
            args += ["-i"]
        args += list(extra_args or [])
        args += [image or self.image, *argv]
        try:
            self.docker.run(*args)
            for net in nets[1:]:
                self.docker.run("network", "connect", net, name)
        except dk.DockerError as e:
            self.sink.line(self.phase, "runner", f"could not create {role}: {e}")
            return -1
        self.containers.append(name)
        tail = None
        if tail_events:
            # the out volume may be the repository's state volume: what an earlier scan wrote there is not this job's
            offset = len(self.docker.read_file(self.reader(), "/out/events.jsonl") or b"")
            tail = EventsTail(self.docker, self.sink, volume=self.volumes["out"], image=self.image, name=self.cname("events"),
                              labels={**self.labels, dk.ROLE_LABEL: "events"}, user=self.SCAN_UID, offset=offset,
                              phase=self.phase)
        cmd = [self.docker.bin, "start", "-a"] + (["-i"] if stdin is not None else []) + [name]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1, errors="replace")

        def pump(stream, kind):
            for line in stream:
                if on_line and kind == "stdout":
                    on_line(line.rstrip("\n"))
                if on_err and kind == "stderr":
                    on_err(line.rstrip("\n"))
                self.sink.line(self.phase, kind, line)

        readers = [threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True)]
        for t in readers:
            t.start()
        if stdin is not None:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except OSError:
                pass
        if tail:
            tail.start()
        stopped = False
        while proc.poll() is None:
            if not stopped and self.cancelled():
                stopped = True
                self.sink.event(self.phase, "phase.stopping", message=self.cancel_reason)
                self.docker.run("stop", "-t", str(self.opts.stop_grace_seconds), name, check=False,
                                timeout=self.opts.stop_grace_seconds + 60)
            time.sleep(0.5)
        for t in readers:
            t.join(10)
        if tail:
            tail.stop()
        state = (self.docker.inspect(name) or {}).get("State") or {}
        if state.get("OOMKilled"):
            self.oom_roles.append(role)
            self.sink.event(self.phase, "phase.oom", message=f"{role} ran out of memory ({lim.job_memory_bytes // 2**20} MB)")
        code = state.get("ExitCode")
        return int(code) if isinstance(code, int) else (proc.returncode if proc.returncode is not None else -1)

    # ---- prepare and cleanup -----------------------------------------------------------------------------------
    def prepare(self) -> None:
        jid = self.id
        labels = {**self.labels, dk.ROLE_LABEL: "network"}
        for key in ("ctl", "sbx"):
            self.networks[key] = f"qj-{jid}-{key}"
            self.docker.network_create(self.networks[key], labels, internal=True)
        if (self.job.get("db") or {}).get("connections"):
            self.networks["db"] = f"qj-{jid}-db"
            self.docker.network_create(self.networks["db"], labels, internal=True)
        self.networks["egr"] = f"qj-{jid}-egr"
        self.docker.network_create(self.networks["egr"], labels, internal=False)
        ex = self.job.get("exec") if isinstance(self.job.get("exec"), dict) else {}
        if self.job.get("kind") in ("scan", "pr_scan") and ex.get("level", "functions") in ("snippets", "functions") and ex.get("install", True) \
                and not ex.get("fork") and not (self.job.get("pr") or {}).get("fork"):
            # the exec container's install step (pip, wheels only, a command the Docker filter checks): the only container
            # of the job with a way out besides the gateway; the run container itself has no network
            self.networks["pip"] = f"qj-{jid}-pip"
            self.docker.network_create(self.networks["pip"], labels, internal=False)
        if (self.secrets.get("npmrc") or {}).get("text") and self.job.get("kind") in ("scan", "pr_scan") \
                and not (self.job.get("pr") or {}).get("fork"):
            # a private registry's .npmrc (the frontend part's Node install): an internal network whose only way out is
            # the gateway's proxy to the registry hosts the file names (gateway.py); the Docker filter adds the file
            self.networks["npm"] = f"qj-{jid}-npm"
            self.docker.network_create(self.networks["npm"], labels, internal=True)
        vlabels = {**self.labels}
        self.volumes["src"] = f"qj-{jid}-src"
        self.docker.volume_create(self.volumes["src"], {**vlabels, dk.ROLE_LABEL: "src"})
        if self.audit_exec:
            self.volumes["audit"] = f"qj-{jid}-audit"
            self.docker.volume_create(self.volumes["audit"], {**vlabels, dk.ROLE_LABEL: "audit"})
        repo = self.job.get("repo") or {}       # a prove job has none: no state volume, its own out volume
        key = repo.get("id") or repo.get("full_name") or repo.get("name")
        state = state_volume_name(self.opts.runner_id, str(key) if key else "")
        default_branch = repo.get("default_branch") or ""
        ref = self.job.get("ref") or ""
        on_default = ref in ("", "HEAD", default_branch, f"refs/heads/{default_branch}")
        # a scoped job (some folders only) never shares the repository's state: its stages would pass for the whole one's
        scoped = bool((self.job.get("scope") or {}).get("paths"))
        if scoped:
            state = ""
        if state and self.opts.use_state_volume and self.job.get("kind") == "scan" and on_default:
            if not self.docker.exists("volume", state):
                self.docker.volume_create(state, {dk.LABEL: "1", dk.RUNNER_LABEL: self.opts.runner_id,
                                                  dk.REPO_LABEL: str(repo.get("id") or repo.get("full_name") or ""),
                                                  dk.ROLE_LABEL: "state"})
            self.volumes["out"] = state
            self.out_is_state = True
        else:
            self.volumes["out"] = f"qj-{jid}-out"
            self.docker.volume_create(self.volumes["out"], {**vlabels, dk.ROLE_LABEL: "out"})
            # a scan of a branch or pull request reuses the default branch's state, a query check reads the last scan's
            # files from it (a copy); a build or proof job never reads it (and a seeded agent_ledger.json would hide its own spend)
            if state and self.opts.use_state_volume and self.job.get("kind") in ("scan", "pr_scan", "assist") \
                    and self.docker.exists("volume", state):
                self.seed_from = state
                if not self.console and self.job.get("kind") != "assist":
                    self.base_out = state       # no console to ask for the base run: the default branch's last local scan
        self.start_gateway()

    def start_gateway(self) -> None:
        name = self.cname("gateway")
        sock = self.opts.docker_socket
        try:
            gid = os.stat(sock).st_gid
        except OSError:
            gid = 0
        args = ["create", "--name", name, "-i", "--network", self.networks["egr"], "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--user", f"10001:{gid}", "--group-add", str(gid),
                "--pids-limit", "512", "--cpus", "1", "--memory", "512m", "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m",
                "--add-host", "host.docker.internal:host-gateway",
                "-v", f"{sock}:/var/run/docker.sock", "--label", f"{dk.ROLE_LABEL}=gateway"]
        for opt in self.opts.gateway_security_opts:
            args += ["--security-opt", opt]
        for k, v in self.labels.items():
            args += ["--label", f"{k}={v}"]
        args += [self.opts.runner_image, "codecop-runner", "gateway"]
        self.docker.run(*args)
        self.docker.run("network", "connect", "--alias", "gateway", self.networks["ctl"], name)
        if "db" in self.networks:
            self.docker.run("network", "connect", "--alias", "gateway", self.networks["db"], name)
        if "npm" in self.networks:
            self.docker.run("network", "connect", "--alias", "gateway", self.networks["npm"], name)
        for net in self.opts.gateway_networks:
            self.docker.run("network", "connect", net, name)
        self.containers.append(name)
        agent = dict(self.secrets.get("agent") or {})
        config = {
            "self": name, "ctl_network": self.networks["ctl"], "console_url": self.console_url if self.console else "",
            "secrets": {"git": self.secrets.get("git") or {}, "agent": agent if self.agent_mode == "agent" else {},
                        "console": self.secrets.get("console") or {},
                        "npmrc": self.secrets.get("npmrc") or {} if "npm" in self.networks else {},
                        "git_sources": self.secrets.get("git_sources") or []},
            "npm_proxy": {"network": self.networks["npm"], "port": 3128,
                          "hosts": list((((self.job.get("frontend") or {}).get("npmrc") or {}).get("hosts") or []))}
            if "npm" in self.networks else {},
            "routes": [],
            "docker": {"job_id": self.job["id"], "runner_id": self.opts.runner_id, "org_id": str(self.job.get("org_id", "")),
                       "network": self.networks["sbx"], "install_network": self.networks.get("pip", ""),
                       "sandbox_allow": (self.doc.get("images") or {}).get("sandbox_allow") or self.opts.sandbox_allow,
                       "nano_cpus": int(self.limits.sandbox_cpus * 1e9), "memory_bytes": int(self.limits.sandbox_memory_bytes),
                       "cpuset": self.limits.sandbox_cpuset,
                       "pids_limit": self.opts.pids_limit, "runtime": self.opts.sandbox_runtime,
                       "max_containers": self.opts.sandbox_max_containers,
                       "io_device": self.opts.io_device, "io_write_bps": self.opts.io_write_bps,
                       "io_read_bps": self.opts.io_read_bps, "io_weight": self.opts.io_weight},
        }
        self.gateway = GatewayHandle(self.docker, name, self.sink, lambda: self.phase)
        self.gateway.start(config)

    def cleanup(self) -> dict:
        if self.gateway:
            self.gateway.final_stats()
        removed = self.docker.remove_labelled({dk.JOB_LABEL: self.job["id"]}, keep_roles=("state",))
        if self.gateway:
            self.gateway.stop()
        return removed

    # ---- results -----------------------------------------------------------------------------------------------
    def reader(self) -> str:
        """A container that mounts the out (and audit) volume, created and never started: files are read from it with
        `docker cp` (the archive API) without running anything and without touching a container that runs or stops."""
        name = self.cname("reader")
        if name in self.containers:
            return name
        args = ["create", "--name", name, "--network", "none", "--label", f"{dk.ROLE_LABEL}=reader"]
        for k, v in self.labels.items():
            args += ["--label", f"{k}={v}"]
        args += ["-v", f"{self.volumes['out']}:/out:ro"]
        if "audit" in self.volumes:
            args += ["-v", f"{self.volumes['audit']}:/audit:ro"]
        self.docker.run("rm", "-f", name, check=False)
        self.docker.run(*args, self.image, "true")
        self.containers.append(name)
        return name

    def out_container(self) -> str:
        return self.reader() if "out" in self.volumes else ""


SIGNALS = {1: "SIGHUP", 2: "SIGINT", 6: "SIGABRT", 9: "SIGKILL", 11: "SIGSEGV", 15: "SIGTERM"}


def exit_meaning(code, oom: bool = False) -> str:
    """What a phase container's exit code says: a signal (128+n), out of memory, or the CLI's own codes."""
    if oom:
        return "killed: out of memory"
    if not isinstance(code, int) or code == 0:
        return ""
    if code == -1:
        return "could not start"
    if code > 128 and code - 128 in SIGNALS:
        return f"killed by {SIGNALS[code - 128]}" + (" (often out of memory)" if code == 137 else "")
    return {1: "error", 2: "usage error", 4: "incomplete: nothing produced"}.get(code, "")


def ledger_spend(files: dict[str, bytes], before: dict[str, int]) -> float:
    """The agent spend of this job: the cost of the ledger runs added since `before` ({path: runs count}), read from
    the CLI's agent_ledger.json files (one per engine). An estimate, like the CLI's own figure."""
    total = 0.0
    for path, raw in files.items():
        if not path.endswith("agent_ledger.json"):
            continue
        try:
            runs = json.loads(raw).get("runs") or []
        except (ValueError, AttributeError):
            continue
        for r in runs[before.get(path, 0):]:
            total += sum(float(c.get("cost_usd") or 0) for c in r.get("calls") or [])
    return round(total, 4)


def ledger_bump(files: dict[str, bytes], before: dict[str, int]) -> dict | None:
    """What this job's runs spent past their budget by the CLI's bump (calls' past_budget_usd), and for which issues
    (the leads and findings those calls worked on): {used_usd, for}. None when nothing passed the budget."""
    used, refs = 0.0, []
    for path, raw in files.items():
        if not path.endswith("agent_ledger.json"):
            continue
        try:
            runs = json.loads(raw).get("runs") or []
        except (ValueError, AttributeError):
            continue
        for r in runs[before.get(path, 0):]:
            for c in r.get("calls") or []:
                past = c.get("past_budget_usd")
                if isinstance(past, (int, float)) and not isinstance(past, bool) and past > 0:
                    used += float(past)
                    refs += [x for x in str(c.get("about") or "").split(", ") if x and x not in refs]
    return {"used_usd": round(used, 4), "for": [x[:40] for x in refs[:50]]} if used > 0 else None


def budget_short(files: dict[str, bytes]) -> dict | None:
    """What the scan left because money ran out (the CLI's top-level budget_short.json: parts with their estimate), or None."""
    raw = files.get("budget_short.json")
    try:
        doc = json.loads(raw) if raw else None
    except ValueError:
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("parts"), list) and doc["parts"] else None


def warning_count(files: dict) -> int:
    """The items and steps a scan that produced results could not judge or finish (the CLI's incomplete.json, per engine)."""
    n = 0
    for k, v in files.items():
        if k.rsplit("/", 1)[-1] == "incomplete.json" and k.count("/") <= 1:
            try:
                n += len(json.loads(v).get("steps") or [])
            except (ValueError, AttributeError):
                pass
    return n


def ledger_counts(files: dict[str, bytes]) -> dict[str, int]:
    out = {}
    for path, raw in files.items():
        if path.endswith("agent_ledger.json"):
            try:
                out[path] = len(json.loads(raw).get("runs") or [])
            except (ValueError, AttributeError):
                pass
    return out


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Job:
    """Runs one job document to its end and returns the completion body for POST /jobs/{id}/complete."""

    def __init__(self, doc: dict, limits: Limits, opts: JobOptions, docker: dk.Docker, sink: Sink, redactor: Redactor | None = None):
        self.redactor = redactor or Redactor(secret_values(doc.get("secrets")))
        sink.redact = self.redactor
        self.ctx = JobContext(doc, limits, opts, docker, sink, self.redactor)
        self.sink = sink
        self.phases: list[dict] = []
        self.artifacts: dict[str, bytes] = {}
        self.out_files: dict[str, bytes] = {}

    def _phase(self, name: str, fn) -> PhaseResult:
        self.ctx.phase = name
        rec = {"name": name, "state": "running", "started_at": utc(), "finished_at": None, "exit_code": None, "message": ""}
        self.phases.append(rec)
        self.sink.event(name, "phase.started", status="started")
        try:
            res = fn()
        except Exception as e:      # noqa: BLE001 - a phase's own failure ends the job, it does not crash the worker
            log.exception("phase %s", name)
            res = PhaseResult(False, None, self.redactor(f"{type(e).__name__}: {e}")[:300],
                              state_reason="image_failed" if name == "prepare" else "scan_failed")
        rec.update(state="succeeded" if res.ok else "failed", finished_at=utc(), exit_code=res.exit_code,
                   message=self.redactor(res.message)[:300])
        self.sink.event(name, "phase.finished" if res.ok else "phase.failed", status="finished" if res.ok else "failed",
                        message=rec["message"],
                        data={"exit_code": res.exit_code})
        return res

    def run(self) -> dict:
        ctx = self.ctx
        state, reason, exit_code = "succeeded", "", 0
        spent = 0.0
        before: dict[str, int] = {}
        try:
            res = self._phase("prepare", lambda: (ctx.prepare(), PhaseResult(True, message=f"limits {ctx.limits.to_dict()}"))[1])
            if not res.ok:
                return self._finish("failed", res.state_reason or "image_failed", None, 0.0)
            for phase in load_phases():
                if ctx.cancelled():
                    break
                if not phase.applies(ctx):
                    continue
                if phase.name == "scan":
                    oc = ctx.out_container()
                    if oc:
                        before = ledger_counts(self.docker_out(oc, ledgers_only=True))
                res = self._phase(phase.name, lambda p=phase: p.run(ctx))
                self.artifacts.update(res.artifacts)
                if not res.ok:
                    state, reason, exit_code = "failed", res.state_reason or f"{phase.name}_failed", res.exit_code
                    self.retry = res.retry
                    break
            if ctx.cancelled():
                if ctx.timed_out:
                    state, reason = "failed", "timeout"
                elif ctx.cancel_reason:
                    state = "superseded" if ctx.cancel_reason == "superseded" else "cancelled"
                    reason = ctx.cancel_reason
            res = self._phase("publish", self.publish)
            spent = ledger_spend(self.out_files, before)
            self.bump = ledger_bump(self.out_files, before)
            self.short = budget_short(self.out_files) if state == "succeeded" else None
            warnings = warning_count(getattr(self, "out_files", None) or {})
            if state == "succeeded" and warnings:
                reason = f"{warnings} warning(s): internal errors"[:40]     # the items in incomplete.json, tracebacks in errors.log
            exit_code = exit_code if exit_code is not None else 0
        finally:
            # _phase turns a cleanup failure into a failed phase; whatever it leaves, the next worker start removes
            self._phase("cleanup", lambda: PhaseResult(True, message=json.dumps({k: len(v) for k, v in ctx.cleanup().items()})))
        return self._finish(state, reason, exit_code, spent)

    def docker_out(self, container: str, ledgers_only: bool = False) -> dict[str, bytes]:
        files = self.ctx.docker.copy_out(container, "/out")
        if ledgers_only:
            return {k: v for k, v in files.items() if k.endswith("agent_ledger.json")}
        return files

    def publish(self) -> PhaseResult:
        ctx = self.ctx
        oc = ctx.out_container()
        if not oc:
            return PhaseResult(True, message="nothing to publish")
        self.out_files = self.docker_out(oc)
        for name in ("compare.json", "comment.md", "suggestions.json", "db_audit.jsonl", "db_check.json", "verify.json", "proofs.json"):
            if name in self.out_files:
                self.artifacts[name] = self.out_files[name]
        # a full scan's fix-history mining state (the CLI's history.py), for the console to send with the next one
        from .phases.scan import HISTORY_STATE_PATH, history_state
        if ctx.job.get("kind") == "scan" and self.out_files.get(HISTORY_STATE_PATH) is not None:
            if history_state(self.out_files[HISTORY_STATE_PATH]) is not None:
                self.artifacts["history_state.json"] = self.out_files[HISTORY_STATE_PATH]
        # a scan's per-file discovery cache, after a scan step that finished: the console keeps the one of the default branch
        # (it ignores the others), so a pull request never returns its own
        from .phases.scan import FILE_CACHE_PATH, file_cache
        if ctx.job.get("kind") == "scan" and (getattr(ctx, "step_exits", None) or {}).get("scan") == 0 \
                and file_cache(self.out_files.get(FILE_CACHE_PATH)) is not None:
            self.artifacts["file_cache.json.gz"] = self.out_files[FILE_CACHE_PATH]
        # the recordings CodeCop made for the change's proof (proofs/files/<sha256><ext>, named by proofs.json's records)
        shots = {k.rsplit("/", 1)[-1]: v for k, v in self.out_files.items() if k.startswith("proofs/files/") and k.count("/") == 2}
        if shots:
            self.artifacts["proof_files.tar.gz"] = tar_gz(shots)
        # the CLI's own tracebacks (crashlog.py: out/errors.log, <engine>/errors.log), redacted, the newest end kept
        logs = [(k, v) for k, v in sorted(self.out_files.items()) if k.rsplit("/", 1)[-1] == "errors.log" and k.count("/") <= 1]
        if logs:
            text = "".join(f"## {k}\n{v.decode('utf-8', 'replace')}\n" for k, v in logs)
            self.artifacts["errors.log"] = self.redactor(text)[-1_000_000:].encode()
        if ctx.audit_exec:
            audit = self._audit_files()
            self.artifacts["exec_audit.json"] = json.dumps(audit_report(audit, self.out_files)).encode()
        if ctx.opts.artifacts_dir:
            d = Path(ctx.opts.artifacts_dir)
            for rel, data in self.out_files.items():
                p = (d / "out" / rel).resolve()
                if not str(p).startswith(str((d / "out").resolve())):
                    continue
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
        return PhaseResult(True, message=f"{len(self.out_files)} files in out, artifacts: {', '.join(sorted(self.artifacts)) or 'none'}")

    def _audit_files(self) -> dict[str, bytes]:
        return self.ctx.docker.copy_out(self.ctx.reader(), "/audit") if "audit" in self.ctx.volumes else {}

    def _finish(self, state: str, reason: str, exit_code, spent: float) -> dict:
        summary = {"state": state, "state_reason": reason, "phases": self.phases, "spent_usd": spent,
                   **({"bump": self.bump} if getattr(self, "bump", None) else {}),
                   **({"budget_short": self.short} if getattr(self, "short", None) else {}),
                   **({"retry": True} if getattr(self, "retry", False) and state == "failed" else {}),
                   **({"spent_on": spent_on(spent, getattr(self, "out_files", None) or {})} if self.ctx.job.get("kind") == "pr_scan" else {}),
                   "exit_code": exit_code, "fetched": self.ctx.fetched, "agent_mode": self.ctx.agent_mode,
                   "limits": self.ctx.limits.to_dict(), "steps": self.ctx.step_exits,
                   "warnings": warning_count(getattr(self, "out_files", None) or {}),
                   **({"test_data": self.ctx.testdata.report} if self.ctx.testdata and self.ctx.testdata.report else {}),
                   **({"map": self.ctx.map_report} if self.ctx.map_report else {}),
                   "gateway": (self.ctx.gateway.stats if self.ctx.gateway else {})}
        self.artifacts["summary.json"] = json.dumps(summary, indent=1).encode()
        self.sink.event("publish", f"job.{state}", message=reason)
        return summary


def tar_gz(files: dict[str, bytes]) -> bytes:
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def spent_on(spent: float, out_files: dict[str, bytes]) -> dict:
    """What a pull-request job spent on what, of the ledgers' total `spent` (an estimate): the proof step (the model's
    pick of the questions, when one ran: proofs.json `summary.ran.spent_usd`; else 0) and the agent's review (the
    rest); `proof` null when no proof list was built."""
    try:
        summary = json.loads(out_files["proofs.json"]).get("summary") or {}
        ran = summary.get("ran")
    except (KeyError, ValueError, AttributeError):
        summary, ran = {}, None
    if not isinstance(ran, dict):
        return {"review_usd": spent, "proof_usd": None, "proof": None}
    pick = ran.get("spent_usd")
    pick = min(float(pick), spent) if isinstance(pick, (int, float)) and not isinstance(pick, bool) and pick > 0 else 0.0
    picked = summary.get("picked") if isinstance(summary.get("picked"), dict) else {}
    return {"review_usd": round(spent - pick, 4), "proof_usd": round(pick, 4),
            "proof": {**{k: ran.get(k) for k in ("rows", "records", "seconds", "agent_calls")},
                      **({"picked_by": str(picked.get("by") or "")[:20]} if picked else {})}}


EXEC_LINE = re.compile(r'execve\("([^"]*)"')


def audit_report(traces: dict[str, bytes], out_files: dict[str, bytes]) -> dict:
    """From strace's execve trace of the scan containers: every program executed, and whether any came from the
    repository (/src) or the out dir (/out), or named a trap canary. Plus any CANARY file in the out dir."""
    executed: dict[str, int] = {}
    bad: list[str] = []
    for name, raw in traces.items():
        for line in raw.decode("utf-8", "replace").splitlines():
            if "execve(" not in line:
                continue
            m = EXEC_LINE.search(line)
            if not m:
                continue
            path = m.group(1)
            executed[path] = executed.get(path, 0) + 1
            if path.startswith(("/src", "/out", "/work", "/tmp")) or "CANARY" in line.upper():
                bad.append(line.strip()[:300])
    canaries = sorted(p for p in out_files if "canary" in p.lower())
    return {"executed": dict(sorted(executed.items())), "violations": bad[:200], "canary_files": canaries,
            "ok": not bad and not canaries, "traces": sorted(traces)}
