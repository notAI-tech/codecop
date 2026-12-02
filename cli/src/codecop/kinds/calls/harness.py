"""The runtimes a call shape is replayed on: CPython (with the HTTP library the repository names), Node and Go. Each
harness is a small program of CodeCop's own (`runners/`) run in a child process with a hard timeout; it gets one JSON
request and answers one JSON line. Nothing of the repository is run.

- Python: the interpreter in `[kinds.calls] python`, else CodeCop's own. A library the interpreter lacks (requests, httpx,
  aiohttp, redis) is installed once into a venv in CodeCop's cache when `provision` is on (the default), at the version
  the repository pins when it pins one; otherwise the library is "not available" and its sites are "could not be
  judged: runtime not available".
- Node: `node` on PATH (built-in modules only).
- Go: the local toolchain builds `run_go.go` once into the cache (standard library only, offline).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .standin import cache_dir

HERE = Path(__file__).parent / "runners"
HARNESS_VERSION = "1"
PY_LIBS = ("requests", "httpx", "aiohttp", "redis", "boto3")
# libraries the loop and setup kinds replay (import name); their pins are read too, and provisioned like the HTTP ones
PY_CODEC_LIBS = ("pydantic", "bcrypt", "yaml", "jinja2", "jsonschema")
PIP_NAME = {"yaml": "pyyaml"}         # import name -> the package pip installs and lockfiles pin
NODE_PKGS = ("axios", "ioredis")


class Unavailable(RuntimeError):
    """The runtime or library is not on this machine."""


# The only variables of the caller's environment a harness child sees: never the shell's keys, tokens or cloud
# credentials (ANTHROPIC_API_KEY, AWS_*, CODECOP_TOKEN, ...). HOME is CodeCop's cache, not the user's.
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SYSTEMROOT", "TZ")


def child_env(extra: dict | None = None) -> dict:
    """The environment of a harness child: an allowlist of the caller's, HOME set to CodeCop's cache, plus the harness's
    own variables (`extra`)."""
    env = {k: os.environ[k] for k in ENV_ALLOW if os.environ.get(k)}
    home = cache_dir() / "home"
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    env["HOME"] = str(home)
    env.setdefault("LANG", "C.UTF-8")
    env.update({k: str(v) for k, v in (extra or {}).items()})
    return env


def pinned_versions(root: Path) -> dict[str, str]:
    """The versions the repository pins for the replayed libraries ({name: version}), from requirements files, uv.lock,
    poetry.lock or pyproject.toml. Exact pins only."""
    out: dict[str, str] = {}
    names = "|".join(list(PY_LIBS) + [PIP_NAME.get(n, n) for n in PY_CODEC_LIBS])
    root = Path(root)
    cands = [p for pat in ("requirements*.txt", "*/requirements*.txt", "pyproject.toml", "*/pyproject.toml") for p in root.glob(pat)]
    for p in cands[:40]:
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        for m in re.finditer(rf"(?im)^\s*[\"']?({names})(?:\[[^\]]*\])?\s*==\s*([0-9][0-9A-Za-z.\-]*)", text):
            out.setdefault(_import_name(m.group(1)), m.group(2))
    for lock in ("uv.lock", "poetry.lock"):
        p = root / lock
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        for m in re.finditer(rf'(?m)^name = "({names})"\s*\nversion = "([^"]+)"', text):
            out.setdefault(_import_name(m.group(1)), m.group(2))
    return out


def _import_name(pkg: str) -> str:
    low = pkg.lower()
    return next((k for k, v in PIP_NAME.items() if v == low), low)


RUST_TOML = ('[package]\nname = "codecop-calls-harness"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n'
             'reqwest = { version = "0.12", default-features = false, features = ["rustls-tls"] }\n'
             'tokio = { version = "1", features = ["full"] }\nredis = { version = "0.32", default-features = false }\n'
             'serde_json = "1"\n\n[profile.release]\nopt-level = 2\n')


def node_pins(root: Path) -> dict[str, str]:
    """The version ranges package.json files name for the replayed Node packages."""
    out: dict[str, str] = {}
    for p in [Path(root) / "package.json"] + list(Path(root).glob("*/package.json"))[:20]:
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for sec in ("dependencies", "devDependencies"):
            for name in NODE_PKGS:
                v = (doc.get(sec) or {}).get(name)
                if isinstance(v, str) and re.fullmatch(r"[\^~]?\d[\w.\-]*", v):
                    out.setdefault(name, v)
    return out


class Runtimes:
    """Which runtimes and libraries this machine has, and the call into each harness."""

    def __init__(self, settings: dict | None = None, root: Path | None = None):
        self.settings = dict(settings or {})
        self.root = root
        self._lock = threading.Lock()
        self._py: dict[str, tuple[str | None, str]] = {}     # lib -> (interpreter, why not / version)
        self._go: tuple[list[str] | None, str] | None = None
        self._node: tuple[list[str] | None, str] | None = None
        self.pins = pinned_versions(root) if root else {}
        self.node_pins = node_pins(root) if root else {}
        self._rust: tuple[list[str] | None, str] | None = None
        self._java: tuple[list[str] | None, str] | None = None
        self._npm: dict[str, tuple[str | None, str]] = {}
        self.rust_versions: dict[str, str] = {}

    # --- Python ----------------------------------------------------------------------------------------------------------
    def _base_python(self) -> str:
        exe = self.settings.get("python") or sys.executable
        if not exe or not (Path(exe).exists() or shutil.which(exe)):
            raise Unavailable("no Python interpreter")
        return exe

    @staticmethod
    def _has(exe: str, lib: str) -> str | None:
        try:
            r = subprocess.run([exe, "-I", "-c", f"import {lib}; print(getattr({lib}, '__version__', '?'))"], capture_output=True,
                               text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    def python_for(self, lib: str) -> tuple[str, str]:
        """(interpreter, library version) that can replay `lib` ('' for the standard library). Raises Unavailable."""
        with self._lock:
            if lib not in self._py:
                try:
                    self._py[lib] = (*self._find_python(lib),)
                except Unavailable as e:
                    self._py[lib] = (None, str(e))
            exe, detail = self._py[lib]
        if exe is None:
            raise Unavailable(detail)
        return exe, detail

    def _find_python(self, lib: str) -> tuple[str, str]:
        base = self._base_python()
        if not lib:
            return base, ""
        want = self.pins.get(lib)
        have = self._has(base, lib)
        if have and (not want or have == want):
            return base, have
        if not self.settings.get("provision", True):
            if have:
                return base, have
            # nothing is installed with provision off; a library CodeCop's cache already holds is used (the pinned one first)
            pkg = PIP_NAME.get(lib, lib)
            d = cache_dir() / "python"
            for p in ([d.glob(f"*-{pkg}-{want}")] if want else []) + [d.glob(f"*-{pkg}"), d.glob(f"*-{pkg}-*")]:
                for venv in sorted(p, reverse=True):
                    got = self._has(str(venv / "bin" / "python"), lib)
                    if got:
                        return str(venv / "bin" / "python"), got
            raise Unavailable(f"the Python library `{lib}` is not installed for {base} (setting provision is off)")
        ver = subprocess.run([base, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True,
                             timeout=60).stdout.strip() or "py"
        pkg = PIP_NAME.get(lib, lib)
        for spec in ([f"{pkg}=={want}"] if want else []) + [pkg]:
            d = cache_dir() / "python" / f"{ver}-{spec.replace('==', '-')}"
            exe = d / "bin" / "python"
            if not exe.exists():
                try:
                    subprocess.run([base, "-m", "venv", str(d)], capture_output=True, timeout=300, check=True)
                    r = subprocess.run([str(exe), "-m", "pip", "install", "-q", "--disable-pip-version-check", spec], capture_output=True,
                                       text=True, timeout=600)
                    if r.returncode != 0:
                        shutil.rmtree(d, ignore_errors=True)
                        continue
                except (OSError, subprocess.SubprocessError):
                    shutil.rmtree(d, ignore_errors=True)
                    continue
            got = self._has(str(exe), lib)
            if got:
                return str(exe), got
        if have:
            return base, have
        raise Unavailable(f"the Python library `{lib}` is not installed and could not be installed into CodeCop's cache")

    # --- Node and Go -----------------------------------------------------------------------------------------------------
    def node(self) -> list[str]:
        with self._lock:
            if self._node is None:
                exe = shutil.which(self.settings.get("node") or "node")
                self._node = ([exe, str(HERE / "run_node.js")], "") if exe else (None, "node is not installed")
            cmd, why = self._node
        if cmd is None:
            raise Unavailable(why)
        return cmd

    def go(self) -> list[str]:
        with self._lock:
            if self._go is None:
                try:
                    self._go = (self._build_go(), "")
                except Unavailable as e:
                    self._go = (None, str(e))
                except (OSError, subprocess.SubprocessError) as e:
                    self._go = (None, f"{type(e).__name__}: {e}"[:200])
            cmd, why = self._go
        if cmd is None:
            raise Unavailable(why)
        return cmd

    def _build_go(self) -> list[str]:
        go = shutil.which(self.settings.get("go") or "go")
        if not go:
            raise Unavailable("the Go toolchain is not installed")
        v = subprocess.run([go, "version"], capture_output=True, text=True, timeout=60).stdout.strip()
        src = (HERE / "run_go.go").read_text()
        tag = hashlib.sha256((v + HARNESS_VERSION + src).encode()).hexdigest()[:12]
        d = cache_dir() / f"go-{tag}"
        exe = d / "run_go"
        if not exe.exists():
            d.mkdir(parents=True, exist_ok=True)
            (d / "main.go").write_text(src)
            (d / "go.mod").write_text("module codecopcalls\n\ngo 1.21\n")
            env = {**os.environ, "GOFLAGS": "-mod=mod", "GOPROXY": "off", "GOTOOLCHAIN": "local", "CGO_ENABLED": "0"}
            r = subprocess.run([go, "build", "-o", str(exe), "."], cwd=d, capture_output=True, text=True, timeout=600, env=env)
            if r.returncode != 0:
                raise Unavailable(f"the Go harness did not build: {r.stderr.strip()[:200]}")
        return [str(exe)]

    def node_package(self, pkg: str) -> tuple[str, str]:
        """(a node_modules directory holding `pkg`, its version): installed once into CodeCop's cache with npm, at the
        version range the repository's package.json names, when `provision` is on. Raises Unavailable."""
        with self._lock:
            if pkg not in self._npm:
                self._npm[pkg] = self._find_npm(pkg)
            d, why = self._npm[pkg]
        if d is None:
            raise Unavailable(why)
        return d, why

    def _find_npm(self, pkg: str) -> tuple[str | None, str]:
        spec = self.node_pins.get(pkg) or "latest"
        safe = re.sub(r"[^A-Za-z0-9.]+", "_", spec)
        d = cache_dir() / "node" / f"{pkg}-{safe}"
        mod = d / "node_modules" / pkg / "package.json"
        if not mod.exists():
            npm = shutil.which("npm")
            if not npm:
                return None, f"the Node package `{pkg}` is not available (npm is not installed)"
            if not self.settings.get("provision", True):
                return None, f"the Node package `{pkg}` is not installed in CodeCop's cache (setting provision is off)"
            d.mkdir(parents=True, exist_ok=True)
            try:
                r = subprocess.run([npm, "install", "--prefix", str(d), f"{pkg}@{spec}", "--no-audit", "--no-fund", "--silent",
                                    "--ignore-scripts"], capture_output=True, text=True, timeout=600)
            except (OSError, subprocess.SubprocessError) as e:
                return None, f"the Node package `{pkg}` could not be installed ({type(e).__name__})"
            if r.returncode != 0 or not mod.exists():
                return None, f"the Node package `{pkg}` could not be installed into CodeCop's cache"
        try:
            ver = json.loads(mod.read_text()).get("version", "?")
        except (OSError, ValueError):
            ver = "?"
        return str(d / "node_modules"), ver

    def rust(self) -> list[str]:
        with self._lock:
            if self._rust is None:
                try:
                    self._rust = (self._build_rust(), "")
                except Unavailable as e:
                    self._rust = (None, str(e))
                except (OSError, subprocess.SubprocessError) as e:
                    self._rust = (None, f"{type(e).__name__}: {e}"[:200])
            cmd, why = self._rust
        if cmd is None:
            raise Unavailable(why)
        return cmd

    def _build_rust(self) -> list[str]:
        cargo = shutil.which(self.settings.get("cargo") or "cargo")
        if not cargo:
            raise Unavailable("cargo is not installed")
        ver = subprocess.run([cargo, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
        src = (HERE / "run_rust.rs").read_text()
        tag = hashlib.sha256((ver + HARNESS_VERSION + RUST_TOML + src).encode()).hexdigest()[:12]
        d = cache_dir() / f"rust-{tag}"
        exe = d / "target" / "release" / "codecop-calls-harness"
        if not exe.exists():
            (d / "src").mkdir(parents=True, exist_ok=True)
            (d / "Cargo.toml").write_text(RUST_TOML)
            (d / "src" / "main.rs").write_text(src)
            env = {**os.environ, "CARGO_NET_OFFLINE": "true"}
            r = subprocess.run([cargo, "build", "--release", "--offline", "--quiet"], cwd=d, capture_output=True, text=True,
                               timeout=1800, env=env)
            if r.returncode != 0:
                raise Unavailable("the Rust harness did not build offline (reqwest, tokio and redis must be in the local cargo "
                                  "cache): " + (r.stderr or r.stdout)[-160:])
        try:
            lock = (d / "Cargo.lock").read_text()
            for name in ("reqwest", "tokio", "redis"):
                m = re.search(rf'name = "{name}"\nversion = "([^"]+)"', lock)
                if m:
                    self.rust_versions[name] = m.group(1)
        except OSError:
            pass
        return [str(exe)]

    def java(self) -> list[str]:
        with self._lock:
            if self._java is None:
                try:
                    self._java = (self._build_java(), "")
                except Unavailable as e:
                    self._java = (None, str(e))
                except (OSError, subprocess.SubprocessError) as e:
                    self._java = (None, f"{type(e).__name__}: {e}"[:200])
            cmd, why = self._java
        if cmd is None:
            raise Unavailable(why)
        return cmd

    def _build_java(self) -> list[str]:
        java, javac = shutil.which(self.settings.get("java") or "java"), shutil.which("javac")
        if not java or not javac:
            raise Unavailable("a JDK (java and javac, 11 or newer) is not installed")
        v = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=60).stderr.splitlines()
        src = (HERE / "RunCalls.java").read_text()
        tag = hashlib.sha256(((v[0] if v else "") + HARNESS_VERSION + src).encode()).hexdigest()[:12]
        d = cache_dir() / f"java-{tag}"
        if not (d / "RunCalls.class").exists():
            d.mkdir(parents=True, exist_ok=True)
            r = subprocess.run([javac, "-d", str(d), str(HERE / "RunCalls.java")], capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                raise Unavailable("the Java harness did not compile: " + (r.stderr or "")[-160:])
        pool = int(self.settings.get("java_pool") or 4)
        return [java, "-XX:+UseSerialGC", f"-Djava.util.concurrent.ForkJoinPool.common.parallelism={pool}", "-cp", str(d), "RunCalls"]

    # --- availability ----------------------------------------------------------------------------------------------------
    def command(self, runtime: str, lib: str = "") -> list[str]:
        if runtime == "python":
            exe, _ = self.python_for(lib)
            return [exe, "-I", str(HERE / "run_python.py")]
        if runtime == "node":
            return self.node()
        if runtime == "go":
            return self.go()
        if runtime == "rust":
            return self.rust()
        if runtime == "java":
            return self.java()
        raise Unavailable(f"no harness for {runtime}")

    def env_for(self, runtime: str, lib: str) -> dict:
        """Environment of a harness child: a provisioned Node package's directory on NODE_PATH."""
        if runtime == "node" and lib in NODE_PKGS:
            return {"NODE_PATH": self.node_package(lib)[0]}
        return {}

    def available(self, runtime: str, lib: str = "") -> tuple[bool, str]:
        try:
            self.command(runtime, lib)
            self.env_for(runtime, lib)
            return True, self.version(runtime, lib)
        except Unavailable as e:
            return False, str(e)

    def version(self, runtime: str, lib: str = "") -> str:
        try:
            got, _, _ = self.call(runtime, {"op": "version"}, lib=lib, timeout_s=60)
        except Unavailable:
            return ""
        if runtime == "python":
            v = f"CPython {got.get('python', '')}"
            if lib:
                v += f", {lib} {(got.get('libs') or {}).get(lib, '?')}"
            return v
        if runtime == "node":
            return f"Node {got.get('node', '')}" + (f", {lib} {self.node_package(lib)[1]}" if lib in NODE_PKGS else "")
        if runtime == "rust":
            return "Rust, " + ", ".join(f"{k} {v}" for k, v in self.rust_versions.items()) if self.rust_versions else "Rust"
        if runtime == "java":
            return f"Java {got.get('java', '')} (java.net.http, common pool {got.get('common_pool', '?')})"
        return str(got.get("go") or "")

    # --- one call --------------------------------------------------------------------------------------------------------
    def call(self, runtime: str, req: dict, *, lib: str = "", timeout_s: float = 120, env: dict | None = None) -> tuple[dict, float, bool]:
        """(the harness's answer, seconds the child ran, whether it was stopped at the timeout). A child stopped at the
        timeout answers {} : the caller reads that as "still waiting"."""
        cmd = self.command(runtime, lib)
        env = {**self.env_for(runtime, lib), **(env or {})}
        t = time.perf_counter()
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=child_env(env), start_new_session=True)
        try:
            so, se = p.communicate(json.dumps(req), timeout=timeout_s)
            killed = False
        except subprocess.TimeoutExpired:
            p.kill()
            so, se = p.communicate()
            killed = True
        secs = time.perf_counter() - t
        lines = [ln for ln in (so or "").splitlines() if ln.strip().startswith("{")]
        try:
            got = json.loads(lines[-1]) if lines else {}
        except ValueError:
            got = {}
        if not killed and not got:
            got = {"error": (se or "").strip()[-300:] or f"exit {p.returncode}"}
        return got, secs, killed


def doctor(settings: dict | None = None) -> list[tuple[bool, str, str]]:
    """(available, runtime, version or why not) per runtime, for `codecop doctor`. Python libraries are checked, never
    installed here."""
    r = Runtimes({**(settings or {}), "provision": False})
    out = []
    try:
        base = r._base_python()
        libs = [f"{lib} {v}" for lib in PY_LIBS if (v := Runtimes._has(base, lib))]
        out.append((True, "CPython", (r.version("python") or "CPython") + (f" ({', '.join(libs)})" if libs else
                                                                         " (HTTP libraries are installed into CodeCop's cache when first needed)")))
    except Unavailable as e:
        out.append((False, "CPython", str(e)))
    for name, label in (("node", "Node"), ("go", "Go"), ("rust", "Rust (cargo, offline)"), ("java", "Java (JDK)")):
        ok, detail = r.available(name)
        out.append((ok, label, detail))
    return out
