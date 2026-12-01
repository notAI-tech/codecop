"""The regex sandbox: run a pattern on its own engine in a child process with a hard timeout and resource limits.

One small program per engine lives in `engines/` (run_python.py, run_node.js, RegexHarness.java, run_go.go, run_rust.rs).
Each reads one JSON request on stdin and writes JSON lines, flushed as it goes, so a run that is killed at the timeout
keeps the sizes it measured. Go, Rust and Java programs are built once per toolchain into CodeCop's cache directory (Go and
Rust offline: no download; a Rust build needs the `regex` crate in the local cargo cache). An engine whose toolchain is
missing is reported as not available: its patterns are "could not be judged", never measured on another engine.

Nothing from the repository is run: the child gets the extracted pattern and strings CodeCop generated.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).parent / "engines"
HARNESS_VERSION = "1"
# engine name -> the flavor the parser reads it in, the program, and the module the program loads
ENGINES = {
    "python": {"flavor": "python", "label": "CPython re", "module": "re"},
    "python-regex": {"flavor": "python", "label": "Python regex module", "module": "regex"},
    "node": {"flavor": "js", "label": "Node (V8 irregexp)"},
    "java": {"flavor": "java", "label": "java.util.regex"},
    "go": {"flavor": "go", "label": "Go regexp"},
    "rust": {"flavor": "rust", "label": "Rust regex crate", "module": "regex"},
    "rust-fancy": {"flavor": "rust", "label": "Rust fancy-regex", "module": "fancy"},
}
LINEAR = {"go", "rust"}


def cache_dir() -> Path:
    base = os.environ.get("CODECOP_CACHE_DIR") or str(Path.home() / ".cache" / "codecop")
    return Path(base) / "regex-engines"


class Unavailable(RuntimeError):
    """The engine's toolchain is not on this machine (or its harness could not be built)."""


class Engines:
    """Which engines this machine has, their versions, and the call into each harness. `settings`: the `[kinds.regex]`
    table (python: an interpreter path; timeout_s; memory_mb)."""

    def __init__(self, settings: dict | None = None):
        self.settings = dict(settings or {})
        self._cmd: dict[str, list[str] | None] = {}
        self._why: dict[str, str] = {}
        self._version: dict[str, str] = {}
        self._lock = threading.Lock()

    # --- availability --------------------------------------------------------------------------------------------------
    def command(self, name: str) -> list[str]:
        with self._lock:
            if name not in self._cmd:
                try:
                    self._cmd[name] = self._build(name)
                except Unavailable as e:
                    self._cmd[name], self._why[name] = None, str(e)
                except (OSError, subprocess.SubprocessError) as e:
                    self._cmd[name], self._why[name] = None, f"{type(e).__name__}: {e}"[:200]
            cmd = self._cmd[name]
        if cmd is None:
            raise Unavailable(self._why.get(name) or f"{name} is not available")
        return cmd

    def available(self, name: str) -> tuple[bool, str]:
        try:
            self.command(name)
            return True, self.version(name)
        except Unavailable as e:
            return False, str(e)

    def version(self, name: str) -> str:
        if name not in self._version:
            v = ""
            try:
                lines, _, _ = self.call(name, {"op": "version"}, timeout_s=60)
                v = (lines[0] if lines else {}).get("version", "")
            except Unavailable:
                pass
            if name.startswith("rust"):
                v = self._rust_versions("fancy-regex" if name == "rust-fancy" else "regex") or v
            self._version[name] = v
        return self._version[name]

    def _build(self, name: str) -> list[str]:
        if name in ("python", "python-regex"):
            exe = self.settings.get("python") or sys.executable
            if not exe or not (Path(exe).exists() or shutil.which(exe)):
                raise Unavailable("no Python interpreter")
            if name == "python-regex":
                ok = subprocess.run([exe, "-I", "-c", "import regex"], capture_output=True, timeout=30).returncode == 0
                if not ok:
                    raise Unavailable("the Python `regex` module is not installed for this interpreter")
            return [exe, "-I", str(HERE / "run_python.py")]
        if name == "node":
            node = shutil.which(self.settings.get("node") or "node")
            if not node:
                raise Unavailable("node is not installed")
            return [node, "--stack-size=984", str(HERE / "run_node.js")]
        if name == "java":
            java, javac = shutil.which("java"), shutil.which("javac")
            if not java or not javac:
                raise Unavailable("a JDK (java and javac) is not installed")
            ver = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=60).stderr.splitlines()
            tag = hashlib.sha256(((ver[0] if ver else "") + HARNESS_VERSION + (HERE / "RegexHarness.java").read_text()).encode()).hexdigest()[:12]
            d = cache_dir() / f"java-{tag}"
            if not (d / "RegexHarness.class").exists():
                d.mkdir(parents=True, exist_ok=True)
                r = subprocess.run([javac, "-d", str(d), str(HERE / "RegexHarness.java")], capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    raise Unavailable("the Java harness did not compile: " + (r.stderr or r.stdout)[-200:])
            return [java, "-XX:-UsePerfData", "-XX:+UseSerialGC", "-Xshare:auto", "-cp", str(d), "RegexHarness"]
        if name == "go":
            go = shutil.which("go")
            if not go:
                raise Unavailable("go is not installed")
            ver = subprocess.run([go, "version"], capture_output=True, text=True, timeout=60).stdout.strip()
            src = (HERE / "run_go.go").read_text()
            tag = hashlib.sha256((ver + HARNESS_VERSION + src).encode()).hexdigest()[:12]
            d = cache_dir() / f"go-{tag}"
            exe = d / "harness"
            if not exe.exists():
                d.mkdir(parents=True, exist_ok=True)
                (d / "go.mod").write_text("module codecopregex\n\ngo 1.18\n")
                (d / "main.go").write_text(src)
                env = {**os.environ, "GOFLAGS": "-mod=mod", "GOPROXY": "off", "GOTOOLCHAIN": "local", "CGO_ENABLED": "0"}
                r = subprocess.run([go, "build", "-o", str(exe), "."], cwd=d, capture_output=True, text=True, timeout=600, env=env)
                if r.returncode != 0:
                    raise Unavailable("the Go harness did not build: " + (r.stderr or r.stdout)[-200:])
            return [str(exe)]
        if name in ("rust", "rust-fancy"):
            cargo = shutil.which("cargo")
            if not cargo:
                raise Unavailable("cargo is not installed")
            ver = subprocess.run([cargo, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
            src = (HERE / "run_rust.rs").read_text()
            tag = hashlib.sha256((ver + HARNESS_VERSION + src).encode()).hexdigest()[:12]
            d = cache_dir() / f"rust-{tag}"
            exe = d / "target" / "release" / "codecop-regex-harness"
            if not exe.exists():
                (d / "src").mkdir(parents=True, exist_ok=True)
                (d / "Cargo.toml").write_text('[package]\nname = "codecop-regex-harness"\nversion = "0.1.0"\nedition = "2021"\n\n'
                                              '[dependencies]\nregex = "1"\nfancy-regex = "0"\nserde_json = "1"\n\n'
                                              '[profile.release]\nopt-level = 3\n')
                (d / "src" / "main.rs").write_text(src)
                env = {**os.environ, "CARGO_NET_OFFLINE": "true"}
                r = subprocess.run([cargo, "build", "--release", "--offline", "--quiet"], cwd=d, capture_output=True, text=True,
                                   timeout=900, env=env)
                if r.returncode != 0:
                    raise Unavailable("the Rust harness did not build offline (the regex crate must be in the local cargo cache): "
                                      + (r.stderr or r.stdout)[-160:])
            self._rust_dir = d
            return [str(exe)]
        raise Unavailable(f"unknown engine {name}")

    def _rust_versions(self, only: str = "") -> str:
        d = getattr(self, "_rust_dir", None)
        if d is None or not (d / "Cargo.lock").exists():
            return ""
        text = (d / "Cargo.lock").read_text()
        out = []
        for crate in ((only,) if only else ("regex", "fancy-regex")):
            i = text.find(f'name = "{crate}"\nversion = "')
            if i >= 0:
                j = i + len(f'name = "{crate}"\nversion = "')
                out.append(f"{crate} {text[j:text.find(chr(34), j)]}")
        return ", ".join(out)

    # --- one call --------------------------------------------------------------------------------------------------------
    def call(self, name: str, request: dict, *, timeout_s: float | None = None) -> tuple[list[dict], bool, float]:
        """Run one request; returns (the JSON lines written, whether the hard timeout killed it, seconds taken)."""
        cmd = self.command(name)
        mod = ENGINES.get(name, {}).get("module")
        if mod and "module" not in request:
            request = {**request, "module": mod}
        timeout = float(timeout_s if timeout_s is not None else self.settings.get("timeout_s", 20))
        mem = int(self.settings.get("memory_mb", 2048))
        payload = json.dumps(request).encode()
        with tempfile.TemporaryDirectory(prefix="codecop-rx-") as tmp:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                   "TMPDIR": tmp, "GOGC": "off" if name == "go" else "100"}
            started = time.monotonic()
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=tmp, env=env,
                                 preexec_fn=_limits(timeout, mem, name) if os.name == "posix" else None)
            killed = False
            try:
                out, _ = p.communicate(payload, timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                out, _ = p.communicate()
                killed = True
            took = time.monotonic() - started
        lines = []
        for ln in out.decode("utf-8", "replace").splitlines():
            try:
                lines.append(json.loads(ln))
            except ValueError:
                continue
        return lines, killed, took


def _limits(timeout: float, mem_mb: int, name: str):
    def apply():
        import resource
        cpu = int(timeout) + 2
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
            if sys.platform.startswith("linux") and name in ("python", "python-regex", "rust", "rust-fancy"):
                resource.setrlimit(resource.RLIMIT_AS, (mem_mb << 20, mem_mb << 20))
        except (ValueError, OSError):
            pass
        os.setsid() if hasattr(os, "setsid") else None
    return apply


def doctor(settings: dict | None = None) -> list[tuple[bool, str, str]]:
    """(available, engine label, version or why not) for each engine, for `codecop doctor`."""
    e = Engines(settings)
    out = []
    for name in ("python", "node", "java", "go", "rust"):
        ok, detail = e.available(name)
        out.append((ok, ENGINES[name]["label"], detail))
    return out
