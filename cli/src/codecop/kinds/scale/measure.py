"""The sandbox run of the bind-parameter ceiling: one throwaway PostgreSQL (the transaction kind's sandbox), Neon's
open-source HTTP proxy beside it when a Neon HTTP driver is measured, and CodeCop's own program per runtime
(runners/bind_py.py, runners/bind_node.mjs) with the driver at the version the repository names, installed into CodeCop's
cache. Nothing of the repository runs.

Each measurement seeds two tenants whose read returns ceiling - k and ceiling - k + 1 ids (k: the statement's other
values), and a third past both (`above_rows`), then runs the read with no limit and the id list as the library sends it,
as written and in the fixed forms, and hashes the rows each returns.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from ...engines.base import OWNER_LABEL, SANDBOX_LABEL, SandboxError, remove_sandbox, sandbox_network
from ..calls.harness import child_env
from ..calls.standin import cache_dir
from . import bindlimit

HERE = Path(__file__).parent / "runners"
DEFAULTS = {"provision": True, "python": "", "node": "", "above_rows": 100_000, "timeout_s": 180, "max_sites": 200,
            "neon_image": "ghcr.io/timowilhelm/local-neon-http-proxy:main", "pg_version": "17", "memory": "1g"}
PASSWORD = "codecop"        # the sandbox role's password: the Neon proxy reads it from the server; nothing else uses one
SPEC = re.compile(r"[\^~]?\d[\w.\-]*")


class Unavailable(RuntimeError):
    """The runtime or a driver package could not be had."""


def settings_of(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (cfg or {}).items() if k in DEFAULTS})
    return out


def python_pins(root: Path, names: list[str]) -> dict[str, str]:
    """Exact versions the repository pins for these Python packages (requirements, uv.lock, poetry.lock)."""
    out: dict[str, str] = {}
    root = Path(root)
    alt = "|".join(re.escape(n.split("[")[0]) for n in names)
    for p in bindlimit._manifests(root, ("requirements.txt", "requirements-prod.txt", "pyproject.toml")):
        for m in re.finditer(rf"(?im)^\s*[\"']?({alt})(?:\[[^\]]*\])?\s*==\s*([0-9][0-9A-Za-z.\-]*)", bindlimit._read(p)):
            out.setdefault(m.group(1).lower(), m.group(2))
    for p in bindlimit._manifests(root, ("uv.lock", "poetry.lock")):
        for m in re.finditer(rf'(?m)^name = "({alt})"\s*\nversion = "([^"]+)"', bindlimit._read(p, 5_000_000)):
            out.setdefault(m.group(1).lower(), m.group(2))
    return out


class Runtimes:
    """The interpreter (Python) or node_modules (Node) holding one driver row's packages, provisioned once per spec."""

    def __init__(self, st: dict, root: Path, log=None):
        self.st, self.root, self.log = st, Path(root), log or (lambda _t: None)
        self._memo: dict[str, tuple] = {}

    def specs(self, drow: dict) -> list[str]:
        pkgs = list(drow.get("packages") or [])
        if drow.get("runtime") == "python":
            pins = python_pins(self.root, pkgs)
            return [f"{p}=={pins[p.split('[')[0].lower()]}" if p.split("[")[0].lower() in pins else p for p in pkgs]
        deps = bindlimit.node_deps(self.root)
        return [f"{p}@{deps[p]}" if SPEC.fullmatch(str(deps.get(p) or "")) else p for p in pkgs]

    def get(self, drow: dict) -> tuple[list[str], dict, list[str]]:
        """(command, environment, specs installed). Raises Unavailable."""
        specs = self.specs(drow)
        key = drow["runtime"] + ":" + ",".join(specs)
        if key not in self._memo:
            try:
                self._memo[key] = (*self._provision(drow["runtime"], specs), "")
            except Unavailable as e:
                self._memo[key] = (None, None, str(e))
        cmd, env, why = self._memo[key]
        if cmd is None:
            raise Unavailable(why)
        return cmd, env, specs

    def _provision(self, runtime: str, specs: list[str]) -> tuple[list[str], dict]:
        safe = re.sub(r"[^A-Za-z0-9.@=+-]+", "_", "+".join(specs))[:180]
        if runtime == "python":
            base = self.st.get("python") or sys.executable
            ver = subprocess.run([base, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True,
                                 timeout=60).stdout.strip() or "py"
            d = cache_dir().parent / "scale" / f"py{ver}-{safe}"
            exe = d / "bin" / "python"
            if not (d / ".ok").exists():
                if not self.st.get("provision", True):
                    raise Unavailable(f"{', '.join(specs)} not installed in CodeCop's cache (setting provision is off)")
                self.log(f"scale: installing {', '.join(specs)} into CodeCop's cache")
                shutil.rmtree(d, ignore_errors=True)
                try:
                    subprocess.run([base, "-m", "venv", str(d)], capture_output=True, timeout=300, check=True)
                    r = subprocess.run([str(exe), "-m", "pip", "install", "-q", "--disable-pip-version-check", *specs], capture_output=True,
                                       text=True, timeout=900)
                except (OSError, subprocess.SubprocessError) as e:
                    raise Unavailable(f"{', '.join(specs)} could not be installed ({type(e).__name__})") from e
                if r.returncode != 0:
                    raise Unavailable(f"{', '.join(specs)} could not be installed: {(r.stderr or '').strip()[-160:]}")
                (d / ".ok").write_text("ok")
            return [str(exe), "-I", str(HERE / "bind_py.py")], {}
        node = shutil.which(self.st.get("node") or "node")
        if not node:
            raise Unavailable("node is not installed")
        d = cache_dir().parent / "scale" / f"node-{safe}"
        if not (d / ".ok").exists():
            npm = shutil.which("npm")
            if not npm or not self.st.get("provision", True):
                raise Unavailable(f"{', '.join(specs)} not installed in CodeCop's cache (npm missing or provision off)")
            self.log(f"scale: installing {', '.join(specs)} into CodeCop's cache")
            d.mkdir(parents=True, exist_ok=True)
            try:
                r = subprocess.run([npm, "install", "--prefix", str(d), *specs, "--no-audit", "--no-fund", "--silent", "--ignore-scripts"],
                                   capture_output=True, text=True, timeout=900)
            except (OSError, subprocess.SubprocessError) as e:
                raise Unavailable(f"{', '.join(specs)} could not be installed ({type(e).__name__})") from e
            if r.returncode != 0:
                raise Unavailable(f"{', '.join(specs)} could not be installed: {(r.stderr or '').strip()[-160:]}")
            (d / ".ok").write_text("ok")
        return [node, str(HERE / "bind_node.mjs")], {"CODECOP_NODE_MODULES": str(d / "node_modules")}


class Sandbox:
    """The PostgreSQL sandbox (started on first use) and, when asked, Neon's HTTP proxy in its network."""

    def __init__(self, st: dict, neon: bool, log=None):
        from ..transaction.sandbox import PgSandbox
        self.st, self.neon, self.log = st, neon, log or (lambda _t: None)
        self.pg = PgSandbox({"pg_version": st["pg_version"], "memory": st["memory"]}, log=log)
        if neon:
            self.pg.extra_ports = (4444,)
        self.proxy = ""
        self.started = False

    def start(self) -> None:
        if self.started:
            return
        self.pg.start()
        self.started = True
        c = self.pg.db("postgres").admin()
        try:
            c.run(f"ALTER ROLE postgres PASSWORD '{PASSWORD}'")
        finally:
            c.close()
        if self.neon:
            self.proxy = f"codecop-neon-{uuid.uuid4().hex[:8]}"
            r = subprocess.run([self.pg.runtime, "run", "-d", "--name", self.proxy, "--label", SANDBOX_LABEL, "--label",
                                f"{OWNER_LABEL}={os.getpid()}", "--network", f"container:{self.pg.name}", "-e",
                                f"PG_CONNECTION_STRING=postgres://postgres:{PASSWORD}@localhost:5432/postgres", str(self.st["neon_image"])],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.proxy = ""
                self.log(f"scale: Neon's HTTP proxy did not start ({(r.stderr or '').strip()[:160]})")

    def neon_endpoint(self) -> str:
        if not self.proxy:
            return ""
        host = self.pg.host if sandbox_network() else "127.0.0.1"
        port = 4444 if sandbox_network() else self.pg.ports.get(4444)
        return f"http://{host}:{port}/sql" if port else ""

    def seed(self, sizes: list[int]):
        """A fresh database with the source and target tables: tenant g = i + 1 holds sizes[i] rows."""
        db = self.pg.database()
        c = db.admin()
        try:
            c.run("CREATE TABLE codecop_bind_src (id uuid PRIMARY KEY, g int NOT NULL)")
            c.run("CREATE TABLE codecop_bind_tgt (id uuid PRIMARY KEY, ref uuid NOT NULL, g int NOT NULL)")
            for i, n in enumerate(sizes):
                c.run(f"INSERT INTO codecop_bind_src SELECT gen_random_uuid(), {i + 1} FROM generate_series(1, {int(n)})")
            c.run("INSERT INTO codecop_bind_tgt SELECT gen_random_uuid(), id, g FROM codecop_bind_src")
            c.run("CREATE INDEX ON codecop_bind_src (g)")
            c.run("CREATE INDEX ON codecop_bind_tgt (ref)")
            c.run("ANALYZE")
        finally:
            c.close()
        return db

    def stop(self) -> None:
        if self.proxy and self.pg.runtime:
            remove_sandbox(self.pg.runtime, self.proxy)
        if self.started:
            self.pg.stop()


class Measurer:
    """One measurement per (driver row, other values k): memoised, since every site of a driver hits the same ceiling."""

    def __init__(self, st: dict, root: Path, sandbox: Sandbox, log=None):
        self.st, self.sb, self.log = st, sandbox, log or (lambda _t: None)
        self.rt = Runtimes(st, root, log)
        self._memo: dict[tuple, dict] = {}

    def run(self, drow: dict, k: int) -> dict:
        key = (drow["id"], int(k))
        if key not in self._memo:
            self._memo[key] = self._run(drow, int(k))
        return self._memo[key]

    def _run(self, drow: dict, k: int) -> dict:
        ceiling = int(drow["ceiling"])
        n_ok, n_fail = ceiling - k, ceiling - k + 1
        above = int(self.st["above_rows"])
        sizes = [n_ok, n_fail] + ([above] if above > n_fail else [])
        try:
            cmd, env, specs = self.rt.get(drow)
        except Unavailable as e:
            return {"error": "runtime", "detail": str(e)}
        try:
            self.sb.start()
        except SandboxError as e:
            return {"error": "sandbox", "detail": str(e)[:300]}
        t = time.perf_counter()
        db = self.sb.seed(sizes)
        try:
            req = {"construct": drow["program"], "dsn": f"postgres://postgres:{PASSWORD}@{db.host}:{db.port}/{db.database}",
                   "groups": [{"g": i + 1, "n": n} for i, n in enumerate(sizes)], "extra": k, "forms": ["as_written", *drow.get("fixes", [])],
                   "timeout_s": int(self.st["timeout_s"])}
            if "neon" in drow["id"]:
                ep = self.sb.neon_endpoint()
                if not ep:
                    return {"error": "sandbox", "detail": "Neon's HTTP proxy is not running"}
                req["neon"] = {"endpoint": ep, "url": f"postgres://postgres:{PASSWORD}@db.localtest.me:5432/{db.database}"}
            try:
                p = subprocess.run(cmd, input=json.dumps(req), capture_output=True, text=True, timeout=int(self.st["timeout_s"]) * 8,
                                   env=child_env(env), start_new_session=True)
            except subprocess.TimeoutExpired:
                return {"error": "timeout", "detail": f"the program ran past {int(self.st['timeout_s']) * 8} s"}
            lines = [x for x in (p.stdout or "").splitlines() if x.strip().startswith("{")]
            try:
                got = json.loads(lines[-1]) if lines else {}
            except ValueError:
                got = {}
            if not got.get("results"):
                return {"error": "program", "detail": (got.get("error") or (p.stderr or "").strip()[-300:] or f"exit {p.returncode}")}
            return {**got, "sizes": sizes, "n_ok": n_ok, "n_fail": n_fail, "k": k, "specs": specs, "seconds": round(time.perf_counter() - t, 1),
                    "engine_version": self.sb.pg.version}
        finally:
            self.sb.pg.drop(db)
