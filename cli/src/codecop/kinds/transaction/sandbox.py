"""The PostgreSQL sandbox of the transaction kind: one throwaway container per scan, labelled like every CodeCop sandbox
(engines/base: removed with its volume when the run ends, reaped if the run is killed), its port published on
127.0.0.1 only so CodeCop's own sessions can reach it (in a hosted job: no port, the container joins the job's sandbox
network and is reached by its name, as the engine sandboxes are: engines/base.publish_args), one database per scenario. Small by default (memory and buffers
are settings). The settings that flatter the numbers (fsync off, synchronous_commit off) are printed on every finding."""

from __future__ import annotations

import subprocess
import time
import uuid

from ...engines.base import SandboxError, find_runtime, publish_args, reap_orphans, remove_sandbox, sandbox_network, sandbox_run_args
from .schedule import PgDb

IMAGE = "docker.io/library/postgres"
DEFAULTS = {"pg_version": "17", "memory": "512m", "shared_buffers": "64MB", "max_connections": 80, "deadlock_timeout": "100ms"}


DRIVER_MISSING = ("not run: the PostgreSQL driver pg8000 is not installed (pip install 'codecop[postgres]'); "
                  "the transaction and connection sandboxes need it")


class DriverMissing(SandboxError):
    """pg8000 is not importable: the sandbox is not started at all (no container, no wait)."""


def driver_missing() -> str:
    """DRIVER_MISSING when pg8000 cannot be imported, else ""."""
    try:
        import pg8000.native  # noqa: F401
    except ImportError:
        return DRIVER_MISSING
    return ""


class PgSandbox:
    def __init__(self, settings: dict | None = None, log=None):
        self.cfg = {**DEFAULTS, **{k: v for k, v in (settings or {}).items() if k in DEFAULTS}}
        self.runtime = None
        self.name = f"codecop-tx-{uuid.uuid4().hex[:8]}"
        self.host = "127.0.0.1"
        self.port = 0
        self.version = ""
        self.dbs = 0
        self.log = log
        # more container ports to publish (a companion that shares the server's network, such as an HTTP proxy): their
        # host ports land in self.ports once started
        self.extra_ports: tuple[int, ...] = ()
        self.ports: dict[int, int] = {}

    @property
    def server_settings(self) -> dict:
        return {"fsync": "off", "synchronous_commit": "off", "deadlock_timeout": self.cfg["deadlock_timeout"],
                "shared_buffers": self.cfg["shared_buffers"]}

    def start(self, timeout_s: int = 120) -> None:
        # without the driver no session can reach the server: said at once, before a container is started (the readiness
        # loop below would otherwise swallow the ImportError and wait the whole timeout)
        missing = driver_missing()
        if missing:
            raise DriverMissing(missing)
        self.runtime = find_runtime()
        reap_orphans(self.runtime)
        image = f"{IMAGE}:{self.cfg['pg_version']}"
        cmd = [self.runtime, "run", "-d", "--name", self.name, *sandbox_run_args(self.runtime, self.name, "/var/lib/postgresql/data", image),
               "--memory", str(self.cfg["memory"]), *publish_args(5432),
               *[a for p in (() if sandbox_network() else self.extra_ports) for a in publish_args(p)], "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image,
               "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off", "-c", f"shared_buffers={self.cfg['shared_buffers']}",
               "-c", f"max_connections={int(self.cfg['max_connections'])}", "-c", f"deadlock_timeout={self.cfg['deadlock_timeout']}",
               "-c", "listen_addresses=*", "-c", "autovacuum=off", "-c", "log_min_messages=fatal"]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            self.stop()
            raise SandboxError(f"Could not start {image}: {proc.stderr.strip()[:300]}")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            ready = subprocess.run([self.runtime, "exec", self.name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"], capture_output=True)
            if ready.returncode == 0:
                if sandbox_network():
                    # a hosted job: nothing is published (the job's Docker filter drops port bindings); the scan container
                    # shares the sandbox network and reaches the server by its container name
                    out, self.host = f"{self.name}:5432", self.name
                else:
                    out = subprocess.run([self.runtime, "port", self.name, "5432/tcp"], capture_output=True, text=True).stdout.strip()
                if out:
                    self.port = int(out.splitlines()[0].rsplit(":", 1)[1])
                    for p in () if sandbox_network() else self.extra_ports:
                        got = subprocess.run([self.runtime, "port", self.name, f"{p}/tcp"], capture_output=True, text=True).stdout.strip()
                        if got:
                            self.ports[p] = int(got.splitlines()[0].rsplit(":", 1)[1])
                    try:
                        c = self.db("postgres").admin()
                        self.version = c.run("SHOW server_version")[0][0].split()[0]
                        c.close()
                        return
                    except Exception:      # noqa: BLE001 -- the published port can answer a moment after the server
                        pass
            time.sleep(0.5)
        self.stop()
        raise SandboxError(f"PostgreSQL {self.cfg['pg_version']} did not become reachable in {timeout_s}s")

    def db(self, name: str, version: str = "", server_settings: dict | None = None) -> PgDb:
        """A database of this server as CodeCop's sessions reach it."""
        return PgDb(self.port, name, version, server_settings, host=self.host)

    def database(self) -> PgDb:
        """A fresh database for one scenario."""
        self.dbs += 1
        name = f"tx{self.dbs}"
        c = self.db("postgres").admin()
        try:
            c.run(f"DROP DATABASE IF EXISTS {name}")
            c.run(f"CREATE DATABASE {name}")
        finally:
            c.close()
        return self.db(name, self.version, self.server_settings)

    def drop(self, db: PgDb) -> None:
        try:
            c = self.db("postgres").admin()
            c.run(f"DROP DATABASE IF EXISTS {db.database} WITH (FORCE)")
            c.close()
        except Exception:       # noqa: BLE001
            pass

    def stop(self) -> None:
        if self.runtime:
            remove_sandbox(self.runtime, self.name)

    def __enter__(self) -> "PgSandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
