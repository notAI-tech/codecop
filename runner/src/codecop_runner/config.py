"""Runner configuration: runner.toml, overridden by CODECOP_RUNNER_<NAME> environment variables.

Every capacity figure is a setting with a default, never a constant in code. Defaults: 12 cores, 36 GB, 200 GB disk, 2 jobs;
set them to the share of your host the runner may use.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import formerly

DEFAULT_PATH = Path(os.environ.get("CODECOP_RUNNER_CONFIG", "~/.config/codecop-runner/runner.toml")).expanduser()


@dataclass
class Config:
    server: str = ""                    # the console, e.g. https://codecop.example.com
    credential: str = ""                # codecop_rn_…: written by `register`, file mode 0600
    runner_id: str = ""
    # A random id made once per runner installation (register writes it to runner.toml). Together with the console's
    # URL and the runner id it is the codecop.runner label: never the bare database id, which another console reuses.
    install_id: str = ""
    name: str = ""
    max_jobs: int = 2
    cpu_budget: float = 12.0            # cores all running jobs may use together (job + sandbox limits)
    memory_budget_gb: float = 36.0
    disk_budget_gb: float = 200.0
    # When the job document asks for more than budget / max_jobs, the job's limits are scaled down to that share, so
    # max_jobs jobs always fit. False: limits are taken as asked and admission waits until a job fits.
    cap_to_share: bool = True
    # The CPUs the jobs' sandboxes are pinned to, split into max_jobs blocks: a job's sandboxes use its block only (and
    # within it, the engines of a scan measuring at the same time each take CPUs of their own). "" : the CPUs this
    # process may run on; "none": no pinning (CPU quota only).
    sandbox_cpus_list: str = ""
    work_dir: str = "~/.local/share/codecop-runner"
    job_image: str = "codecop-job:local"   # the job document's image wins when it names one
    runner_image: str = "codecop-runner:local"   # the gateway runs from it
    sandbox_runtime: str = "runc"       # runsc when gVisor is installed on the host
    sandbox_allow: list[str] = field(default_factory=lambda: ["clickhouse/clickhouse-server", "postgres"])
    sandbox_max_containers: int = 4     # sandbox containers one job may have at once (every engine of a multi-engine scan, the transaction or connection sandbox, a throwaway run)
    agent_key_env: str = ""             # a self-hosted runner's own Anthropic key: the NAME of the variable holding it
    docker_bin: str = "docker"          # or podman
    docker_socket: str = "/var/run/docker.sock"   # what the gateway's Docker filter forwards to
    heartbeat_seconds: int = 20
    claim_wait_seconds: int = 25
    stop_grace_seconds: int = 30
    timeout_seconds: int = 14400        # used when the job document says nothing
    pids_limit: int = 4096
    # The console as the gateway reaches it. Empty: `server`. A console on the runner host itself is reached from a
    # container as http://host.docker.internal:<port> (the gateway is started with host-gateway mapped).
    gateway_console_url: str = ""
    anthropic_upstream: str = "https://api.anthropic.com"
    # Extra networks the gateway joins (never a job container): where a console running on this same host in a
    # container is reachable when the host's firewall keeps containers from the host's own ports.
    gateway_networks: list[str] = field(default_factory=list)
    # Extra `--security-opt` values for the gateway container only (never a job container). On an SELinux host (Fedora,
    # RHEL, a Podman machine) the gateway cannot reach the Docker socket without `label=disable`.
    gateway_security_opts: list[str] = field(default_factory=list)
    # I/O: every job container and sandbox database gets a blkio weight (a share, never a stall). Hard byte-rate caps
    # (io_write_mbps / io_read_mbps) are OFF by default and should stay off: a write throttle can
    # stall writeback for the whole disk. A sandbox's load is limited instead by max_sandbox_loads. io_device: the block
    # device under Docker's data root, used only when a byte-rate cap is set ("auto": found from `docker info`).
    io_device: str = "auto"
    io_write_mbps: float = 0.0          # per container; 0: no cap (the default; see above)
    io_read_mbps: float = 0.0           # per container; 0: no cap
    io_weight: int = 100                # blkio weight 10..1000 (where the kernel's I/O scheduler supports it); 0: not set
    # Jobs whose scan (the phase that loads sandbox databases) may run at the same time on this runner. Other jobs
    # wait at the start of their scan, after fetch.
    max_sandbox_loads: int = 1
    # Saved test data (testdata.py): the sandbox databases scans generated, kept per repository and engine and copied
    # into each job. All of them together on this runner; over it the least recently used go first. 0: no runner cap
    # (the console's organisation and repository budgets still apply). testdata = false turns the saving off here.
    testdata_budget_gb: float = 80.0
    testdata: bool = True
    # Commits fetched for "which coding agent wrote this line" (attribution, best effort). 0: the whole history (the
    # default); a number: a shallow fetch of that many commits, older lines read as not known.
    attribution_depth: int = 0

    @property
    def runner_key(self) -> str:
        """The value of the codecop.runner label on everything this runner creates, and the only thing recovery, gc and
        the one-worker lock select by: `<runner id>.<digest of install id and console URL>`. A runner id is unique
        only within its console and two installs may share a console's id space, so neither alone is used."""
        import hashlib
        if not self.runner_id:
            return "local"
        digest = hashlib.sha256(f"{self.install_id}|{self.server.rstrip('/')}".encode()).hexdigest()[:12]
        return f"{self.runner_id}.{digest}"

    def ensure_install_id(self, path: Path | None = None) -> str:
        """Make the install id once and keep it in runner.toml (a runner registered before install ids gets one now)."""
        import secrets
        if not self.install_id:
            self.install_id = "ri_" + secrets.token_hex(8)
            if self.credential:
                save(self, path)
        return self.install_id

    @property
    def work_path(self) -> Path:
        return Path(self.work_dir).expanduser()


def _coerce(kind, value):
    if kind in (int, "int"):
        return int(value)
    if kind in (float, "float"):
        return float(value)
    if kind in (bool, "bool"):
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind in ("list[str]",) or str(kind).startswith("list"):
        return value if isinstance(value, list) else [x.strip() for x in str(value).split(",") if x.strip()]
    return str(value)


def load(path: Path | None = None, env: dict | None = None) -> Config:
    path = path or formerly.config_path(DEFAULT_PATH)
    env = formerly.environ(dict(os.environ if env is None else env))
    data: dict = {}
    if path.exists():
        data = tomllib.loads(path.read_text())
    cfg = Config()
    for f in fields(Config):
        if f.name in data:
            setattr(cfg, f.name, _coerce(f.type, data[f.name]))
        key = f"CODECOP_RUNNER_{f.name.upper()}"
        if key in env and env[key] != "":
            setattr(cfg, f.name, _coerce(f.type, env[key]))
    return cfg


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def save(cfg: Config, path: Path | None = None) -> Path:
    """Write runner.toml with mode 0600 (it holds the runner credential)."""
    path = path or DEFAULT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# codecop-runner configuration. Holds the runner credential: keep it 0600."]
    defaults = Config()
    for f in fields(Config):
        value = getattr(cfg, f.name)
        if value != getattr(defaults, f.name) or f.name in ("server", "credential", "runner_id", "name", "install_id"):
            lines.append(f"{f.name} = {_toml_value(value)}")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    return path
