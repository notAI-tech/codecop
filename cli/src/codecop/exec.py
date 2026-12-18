"""The exec container: the only place a line of repository code runs (docs/kinds.md "Proof levels and the exec container").

Levels (`[exec] level`): `replay` (CodeCop's harness calls the library; no line of the repository runs), `snippets`
(lifted definitions), `functions` (default, allows real packages and browser interactions).
Where the level comes from, highest first: the `--exec-level` flag, `CODECOP_EXEC_LEVEL` (a hosted job sets it from the
console), the user's own config (`exec_level` in ~/.config/codecop/config.toml, or `[exec] level` in the file CODECOP_CONFIG
names), the default. A `codecop.toml` inside the checkout can lower it, never raise it. A fork pull request
(`CODECOP_EXEC_FORK=1`) and a `prove` job (`CODECOP_EXEC_PROVE=1`) are `replay` whatever is set.

The container: the stock official Python image (`[exec] image`; for a TypeScript or JavaScript snippet the stock official
Node image, `[exec] node_image`, and for Go the stock golang image, `[exec] go_image`; the same isolation: LANGS), started as a sibling with no network, a read-only root,
no capabilities, no new privileges, not root, CPU / memory / pids / wall-time limits from `[exec]`, a size-capped scratch
`/work` in memory, nothing of the host mounted. Its input is CodeCop's harness (exec_harness/) and the lifted snippet,
handed in as environment chunks of a tar (families/isolate.pack: env and key files refused by name). The packages a snippet
imports are installed first, wheels only (`--only-binary=:all:`, so no install script runs), at the repository's pin when
it states one, else the latest, into a cache volume keyed by package==version and image; that install container alone has
network, the run container mounts the cache read-only and has none. A package that cannot be installed this way ends the
finding "dependency_missing". `[exec] runtime` names a stronger container runtime (such as runsc) when there is one.

What comes back is one line the harness parent prints with the nonce it was given: base64 of a result made of numbers,
hashes and codes from fixed lists, size-capped and checked here against a schema. Nothing the snippet printed is read.
The sqlite_test operation returns bounded parameterized SQL, types and source indices.
For code comparisons, `diff_pair` returns a short `text` of each output that differs (what the function returned, as
Python writes it, or as JSON from Node), cut to a length, made printable here, and shown only as code.
Each run appends a record to `<out>/exec_audit.jsonl`; `<out>/kinds/executions.json` sums them.
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import compiled

LEVELS = ("replay", "snippets", "functions")
RANK = {"replay": 0, "snippets": 1, "functions": 2}
NEEDS = {"replay": "replay", "snippet": "snippets", "function": "functions"}       # a proof level -> the setting it needs
# the fixed codes of `exec_could_not_run` (outcome.evidence.code)
CODES = ("cannot_lift", "dependency_missing", "import_failed", "inputs_not_generatable", "target_not_reached", "not_deterministic", "timeout",
         "out_of_memory", "needs_network", "input_too_large", "runtime_not_available", "other")
REFUSED = ("fork", "audit", "level")
AUDIT_FILE = "exec_audit.jsonl"
HARNESS = Path(__file__).parent / "exec_harness"
PAYLOADS = Path(__file__).parent / "payloads.py"
DEFAULTS = {
    **{lang + "_image": image for lang, image in compiled.IMAGES.items()},
    "level": "functions",
    "image": "python:3.13-slim",    # the stock official image; a setting
    "node_image": "node:24-slim",   # the same for a TypeScript / JavaScript snippet (LANGS); a setting
    "go_image": "golang:1.27-alpine",   # the same for a Go program (LANGS); a setting
    "go_cache_volume": "codecop-exec-go",   # the standard library built once (no repository code), mounted read-only
    "runtime": "",                  # a container runtime to ask for (runsc, kata, ...): "" is the daemon's default
    "cpus": 2, "memory": "4g", "pids": 256,
    "timeout_s": 300,               # one run's wall time
    "max_seconds": 1800,            # every run of one scan together
    "max_runs": 200,
    "scratch_size": "2g",
    "max_input_mb": 64,
    "max_result_kb": 1024,
    "max_answer_mb": 64,            # the child's answer to the parent, inside the container
    "install": True,                # install the packages a snippet imports (wheels only)
    "install_timeout_s": 600,
    "install_max_mb": 2048,         # pip's temporary space in the install container: a larger download fails
    "install_retry_days": 7,        # a package that could not be installed is tried again after this
    "index_url": "https://pypi.org/simple",
    "cache_volume": "codecop-exec-pip",
    "lift_max_lines": 400, "lift_max_depth": 3,
    # the frontend part's Node install (NODE_INSTALL_SCRIPT, codecop/uirender): the repository's lockfile, no install script
    "node_install_memory": "2200m",     # pnpm and Next.js trees need about 2 GB; a smaller cap is killed mid-install
    "npm_registry": "https://registry.npmjs.org/",
}
EQUAL_DEFAULTS = {"rtol": 1e-9, "atol": 0.0, "exact_only": False}
# settings a checkout's codecop.toml may only lower (numbers), and those it may never set
LOWER_ONLY = ("cpus", "pids", "timeout_s", "max_seconds", "max_runs", "max_input_mb", "max_result_kb", "max_answer_mb",
              "install_timeout_s", "install_max_mb", "lift_max_lines", "lift_max_depth")
NEVER_FROM_CHECKOUT = ("rust_image", "java_image", "image", "node_image", "go_image", "go_cache_volume", "runtime", "index_url", "cache_volume", "memory", "scratch_size", "install")
SPEC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
VERSION = re.compile(r"^[0-9][A-Za-z0-9.+!-]{0,39}$")
NONCE = re.compile(r"^[0-9a-f]{32}$")
HEX = re.compile(r"^[0-9a-f]{64}$")
RESULT_LINE = re.compile(r"@@CODECOP_RESULT@@ ([0-9a-f]{32}) ([A-Za-z0-9+/=]+)")
# The languages a snippet can be in: the setting that names its stock image, CodeCop's harness files, the snippet's file
# name, and the command that becomes PID 1 (the harness parent). The container and its isolation are the same for all
# (isolation_args). Node: the parent runs from a copy of `node` its user can execute but not read, so the kernel marks it
# non-dumpable (what parent.py asks for with prctl).
LANGS = {
    "python": {"image": "image", "harness": ("parent.py", "child.py", "equal.py"), "snippet": "codecop_snippet.py",
               "start": "exec python3 -s /work/in/parent.py"},
    "node": {"image": "node_image", "harness": ("parent.mjs", "child.mjs", "equal.mjs"), "snippet": "codecop_snippet.ts",
             "start": 'n="$(command -v node)"; cp "$n" /work/in/.node; chmod 0111 /work/in/.node; exec /work/in/.node /work/in/parent.mjs "$n"'},
    # Go: the parent is built from parent.go first (nothing of the repository is there yet), then builds the program
    # itself; a copy of the warmed standard-library cache (exec_go_cache) saves each run that build
    "go": {"image": "go_image", "harness": ("parent.go", "child.go", "net.go"), "snippet": "codecop_snippet.txtar",
           "start": 'export PATH=/usr/local/go/bin:$PATH HOME=/work/home GOCACHE=/work/gocache GOPATH=/work/gopath GOTMPDIR=/work/tmp '
                    'GOFLAGS=-mod=mod GOPROXY=off GOTOOLCHAIN=local GOSUMDB=off GOTELEMETRY=off GOWORK=off CGO_ENABLED=0 GOENV=off; '
                    'mkdir -p /work/home /work/tmp /work/gocache /work/run; '
                    'if [ -n "${CODECOP_GOCACHE:-}" ] && [ -d "$CODECOP_GOCACHE" ]; then cp -r "$CODECOP_GOCACHE"/. /work/gocache/; fi; '
                    'unset CODECOP_GOCACHE; cd /work/in && go build -o /work/in/.parent parent.go && exec /work/in/.parent'},
}
NODE_FILES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
TYPESCRIPT_FILES = (".ts", ".mts", ".cts", ".tsx")


def language_of(file: str) -> str:
    """The exec language of a source file, defaulting to Python for unrecognized extensions."""
    f = str(file).lower()
    if f.endswith((".rs", ".java")):
        return "rust" if f.endswith(".rs") else "java"
    return "node" if f.endswith(NODE_FILES) else "go" if f.endswith(".go") else "python"


class ExecError(RuntimeError):
    pass


# --- the level ---------------------------------------------------------------------------------------------------------------

def _toml(path: Path | None) -> dict:
    try:
        return tomllib.loads(path.read_text()) if path and path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _user_exec() -> dict:
    """The user's own [exec] settings: ~/.config/codecop/config.toml (`exec_level`, or an [exec] table), then the file
    CODECOP_CONFIG names (its [exec] table) over it."""
    out: dict = {}
    try:
        from .client import config_dir
        cfg = _toml(config_dir() / "config.toml")
    except Exception:       # noqa: BLE001
        cfg = {}
    if isinstance(cfg.get("exec"), dict):
        out.update(cfg["exec"])
    if isinstance(cfg.get("exec_level"), str):
        out["level"] = cfg["exec_level"]
    extra = os.environ.get("CODECOP_CONFIG", "").strip()
    if extra:
        sec = _toml(Path(extra)).get("exec")
        if isinstance(sec, dict):
            out.update(sec)
    return out


def _checkout_exec(root: Path | None) -> dict:
    if root is None:
        return {}
    sec = _toml(Path(root) / "codecop.toml").get("exec")
    return sec if isinstance(sec, dict) else {}


def policy(root: Path | None, env: dict | None = None) -> dict:
    """{level, by, asked, settings, equal}: the level in effect and why, and the [exec] / [equal] settings."""
    env = os.environ if env is None else env
    user, repo = _user_exec(), _checkout_exec(root)
    level, by = DEFAULTS["level"], "default"
    if str(user.get("level") or "") in LEVELS:
        level, by = str(user["level"]), "your config"
    if str(env.get("CODECOP_EXEC_LEVEL") or "") in LEVELS:
        level, by = str(env["CODECOP_EXEC_LEVEL"]), env.get("CODECOP_EXEC_LEVEL_BY") or "environment"
    asked = level
    rl = str(repo.get("level") or "")
    if rl in LEVELS and RANK[rl] < RANK[level]:
        level, by = rl, "the repository's codecop.toml (lowered)"
    if str(env.get("CODECOP_EXEC_FORK") or "") == "1":
        level, by = "replay", "a fork pull request"
    elif str(env.get("CODECOP_EXEC_PROVE") or "") == "1":
        level, by = "replay", "the hosted sandbox for the CLI (prove)"
    st = dict(DEFAULTS)
    for k, v in user.items():
        if k not in st or k == "level":
            continue
        if isinstance(st[k], bool):
            if isinstance(v, bool):
                st[k] = v
        elif isinstance(st[k], (int, float)):
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                st[k] = v
        elif isinstance(v, str):
            st[k] = v
    for k, v in repo.items():
        if k in LOWER_ONLY and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < float(st[k]):
            st[k] = type(st[k])(v)
    # a hosted job's settings from the console (the job document; runner/phases/scan.py)
    for key, var, cast in (("cpus", "CODECOP_EXEC_CPUS", float), ("memory", "CODECOP_EXEC_MEMORY", str), ("timeout_s", "CODECOP_EXEC_TIMEOUT", int),
                           ("max_seconds", "CODECOP_EXEC_MAX_SECONDS", int), ("max_runs", "CODECOP_EXEC_MAX_RUNS", int)):
        if env.get(var):
            try:
                st[key] = cast(env[var])
            except ValueError:
                pass
    if str(env.get("CODECOP_EXEC_INSTALL") or "") in ("0", "1"):
        st["install"] = env["CODECOP_EXEC_INSTALL"] == "1"
    if env.get("CODECOP_EXEC_RUNTIME"):
        st["runtime"] = str(env["CODECOP_EXEC_RUNTIME"])
    if env.get("CODECOP_EXEC_VOLUME"):
        st["cache_volume"] = str(env["CODECOP_EXEC_VOLUME"])
    eq = dict(EQUAL_DEFAULTS)
    try:
        both = {**(_toml(Path(root) / "codecop.toml").get("equal") or {} if root else {}),
                **(_toml(Path(env["CODECOP_CONFIG"])).get("equal") or {} if env.get("CODECOP_CONFIG") else {})}
    except Exception:       # noqa: BLE001
        both = {}
    for k in ("rtol", "atol"):
        if isinstance(both.get(k), (int, float)) and both[k] >= 0:
            eq[k] = float(both[k])
    if isinstance(both.get("exact_only"), bool):
        eq["exact_only"] = both["exact_only"]
    return {"level": level, "by": by, "asked": asked, "settings": st, "equal": eq}


def allows(level: str, proof_level: str) -> bool:
    return RANK.get(level, 0) >= RANK.get(NEEDS.get(proof_level, proof_level), 9)


# --- packages: pins and the cache volume -----------------------------------------------------------------------------------

# import name -> the distribution pip installs (the common ones whose names differ)
DIST = {"yaml": "PyYAML", "PIL": "Pillow", "bs4": "beautifulsoup4", "sklearn": "scikit-learn", "jose": "python-jose",
        "jwt": "PyJWT", "dateutil": "python-dateutil", "cv2": "opencv-python-headless", "docx": "python-docx",
        "pptx": "python-pptx", "magic": "python-magic", "attr": "attrs", "multipart": "python-multipart", "dotenv": "python-dotenv",
        "fitz": "PyMuPDF", "google": "protobuf", "Crypto": "pycryptodome", "OpenSSL": "pyOpenSSL", "nacl": "PyNaCl",
        "pydantic_settings": "pydantic-settings", "email_validator": "email-validator", "slugify": "python-slugify",
        "markdown_it": "markdown-it-py", "zmq": "pyzmq", "pkg_resources": "setuptools", "sentence_transformers": "sentence-transformers",
        "ruamel": "ruamel.yaml", "levenshtein": "Levenshtein", "Levenshtein": "Levenshtein", "argon2": "argon2-cffi", "tortoise": "tortoise-orm", "passlib": "passlib", "pwdlib": "pwdlib"}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(root: Path) -> dict[str, str]:
    """{normalised distribution name: version} the repository states exactly: requirements files, pyproject.toml (==),
    uv.lock, poetry.lock, Pipfile.lock. Exact pins only; nothing is resolved."""
    out: dict[str, str] = {}
    root = Path(root).resolve()

    def local(path: Path) -> bool:
        return not path.parent.is_symlink() and not path.is_symlink() and path.is_file()

    for lock in [p for pat in ("uv.lock", "poetry.lock", "*/uv.lock", "*/poetry.lock") for p in sorted(root.glob(pat))][:10]:
        if not local(lock):
            continue
        try:
            text = lock.read_text(errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'(?m)^name = "([^"]+)"\s*\nversion = "([^"]+)"', text):
            out.setdefault(norm(m.group(1)), m.group(2))
    try:
        pl = json.loads((root / "Pipfile.lock").read_text()) if local(root / "Pipfile.lock") else {}
        for sec in ("default",):
            for k, v in (pl.get(sec) or {}).items():
                ver = str((v or {}).get("version") or "").lstrip("=")
                if ver:
                    out.setdefault(norm(k), ver)
    except (OSError, ValueError, AttributeError):
        pass
    cands = [p for pat in ("requirements*.txt", "*/requirements*.txt", "requirements/*.txt", "pyproject.toml", "*/pyproject.toml")
             for p in sorted(root.glob(pat))]
    for p in cands[:60]:
        if not local(p):
            continue
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        for m in re.finditer(r"(?im)^\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([0-9][0-9A-Za-z.+!\-]*)", text):
            out.setdefault(norm(m.group(1)), m.group(2))
    return {k: v for k, v in out.items() if VERSION.match(v)}


def dist_of(import_name: str) -> str:
    top = import_name.split(".")[0]
    return DIST.get(top, top)


# --- the container runtime -----------------------------------------------------------------------------------------------

_RT: dict = {}


def runtime() -> str:
    if "rt" not in _RT:
        from .engines.base import SandboxError, find_runtime
        try:
            _RT["rt"] = find_runtime()
        except SandboxError:
            _RT["rt"] = ""
    return _RT["rt"]


def _sh(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, timeout=timeout)


def _hosted() -> bool:
    return bool(os.environ.get("CODECOP_SANDBOX_NETWORK"))


def _detached(rt: str, args: list[str], name: str, timeout_s: float, env: dict | None = None) -> tuple[int, bytes, bool]:
    """run -d, wait, logs, rm: the calls the hosted runner's Docker filter allows (it has no attach route).
    (exit code, stdout, OOM-killed). `env`: values for `-e NAME` arguments, given to the runtime's own environment (never
    on its command line)."""
    from .engines.base import LOCAL_IMAGES_ONLY
    if LOCAL_IMAGES_ONLY.get():
        args = ["--pull=never", *args]
    oom = False
    try:
        started = subprocess.run([rt, "run", "-d", "--name", name, *args], capture_output=True, timeout=180,
                                 env={**os.environ, **env}) if env else _sh([rt, "run", "-d", "--name", name, *args], 180)
        if started.returncode != 0:
            return 125, b"", False
        try:
            waited = _sh([rt, "wait", name], timeout_s)
            rc = int((waited.stdout or b"1").split()[-1]) if waited.returncode == 0 else 125
        except subprocess.TimeoutExpired:
            _sh([rt, "kill", name], 60)
            rc = 124
        try:
            st = json.loads(_sh([rt, "inspect", "--format", "{{json .State}}", name], 60).stdout or b"{}")
            oom = bool(st.get("OOMKilled"))
        except (ValueError, subprocess.TimeoutExpired):
            pass
        logs = _sh([rt, "logs", name], 120)
        return rc, logs.stdout[: 64 << 20], oom
    except subprocess.TimeoutExpired:
        return 124, b"", oom
    finally:
        try:
            _sh([rt, "rm", "-f", name], 120)
        except subprocess.TimeoutExpired:
            pass


def _labels(purpose: str, install: bool = False) -> list[str]:
    out = ["--label", "codecop=1", "--label", "codecop.role=sandbox", "--label", f"codecop.purpose={purpose}"]
    return out + (["--label", "codecop.install=1"] if install else ["--label", "codecop.isolated=1", "--label", "codecop.exec=1"])


def _image_tag(image: str) -> str:
    return re.sub(r"[^A-Za-z0-9.]+", "_", image.rsplit("/", 1)[-1])[:60]


# The install container's program (the hosted runner's Docker filter accepts exactly this text: dockerfilter.INSTALL_SCRIPT):
# pip, wheels only (no install script runs), one package into its cache directory, then the files made readable by the
# unprivileged user of the run container. Arguments: target directory, index URL, requirement.
INSTALL_SCRIPT = (
    "import os,subprocess,sys\n"
    "t,i,s=sys.argv[1:4]\n"
    "rc=subprocess.call([sys.executable,'-m','pip','install','--only-binary=:all:','--no-input','--disable-pip-version-check',"
    "'--no-cache-dir','--index-url',i,'--target',t,s])\n"
    "for d,ds,fs in os.walk(t):\n"
    " for n in ds+fs:\n"
    "  p=os.path.join(d,n)\n"
    "  if not os.path.islink(p):os.chmod(p,0o755 if os.path.isdir(p) or os.stat(p).st_mode&0o111 else 0o644)\n"
    "os.path.isdir(t) and os.chmod(t,0o755)\n"
    "sys.exit(rc)\n")


# The Node install program (the frontend part, codecop/uirender; the hosted runner's Docker filter accepts exactly this text:
# dockerfilter.NODE_INSTALL_SCRIPT). Runs in the render image as a non-root user, in a directory of the cache volume that
# holds the repository's files: the package manager the lockfile names, the lockfile frozen, no install script, no
# pnpmfile and no package-manager config of the repository's (.npmrc, .yarnrc*, a yarnPath), a packageManager field only
# when it is a plain name@version. Arguments: the directory, npm | pnpm | yarn, the registry URL. A private registry's
# config (CODECOP_NPMRC, base64: the person's .npmrc, uirender/npmrc.py) becomes the user's npm config in the container's
# tmpfs home, is removed after the install, and its token values are redacted from the output; lockfile `resolved` URLs on
# its registry hosts are kept.
NODE_INSTALL_SCRIPT = (
    "const cp=require('child_process'),fs=require('fs');\n"
    "const [t,m,r]=process.argv.slice(1);\n"
    "process.chdir(t);\n"
    "for(const f of ['bunfig.toml','.npmrc','.yarnrc','.yarnrc.yml','.pnpmfile.cjs','.pnpmfile.mjs'])fs.rmSync(f,{force:true});\n"
    "const H=[new URL(r).host],S=[],R=process.env.CODECOP_NPMRC||'',U=R?require('os').homedir()+'/.npmrc':'';delete process.env.CODECOP_NPMRC;\n"
    "if(R){const x=Buffer.from(R,'base64').toString('utf8');fs.writeFileSync(U,x,{mode:0o600});"
    "for(const l of x.split(/\\r?\\n/)){const k=/^\\s*([^#;\\s=][^=]*?)\\s*=\\s*(.*?)\\s*$/.exec(l);if(!k)continue;"
    "if(/(^|:)(_authToken|_auth|_password|password)$/.test(k[1])&&k[2].length>3){S.push(k[2]);const d=Buffer.from(k[2],'base64').toString('utf8');"
    "if(/^[\\x20-\\x7e]{4,}$/.test(d))S.push(d,...d.split(':').slice(1).filter(v=>v.length>3))}"
    "if(/(^|:)registry$/.test(k[1]))try{H.push(new URL(k[2]).host)}catch(e){}}}\n"
    "const pj=JSON.parse(fs.readFileSync('package.json','utf8'));\n"
    "if(!/^(npm|pnpm|yarn|bun)@\\d+\\.\\d+\\.\\d+([-+][A-Za-z0-9.]+)*$/.test(String(pj.packageManager||''))||!String(pj.packageManager).startsWith(m+'@')){"
    "delete pj.packageManager;fs.writeFileSync('package.json',JSON.stringify(pj,null,2))}\n"
    "if(m==='npm')for(const f of ['package-lock.json','npm-shrinkwrap.json']){if(!fs.existsSync(f))continue;"
    "const l=JSON.parse(fs.readFileSync(f,'utf8'));let n=0;"
    "for(const v of Object.values(l.packages||{}))if(v&&v.integrity&&/^https?:\\/\\//.test(v.resolved||'')&&!H.includes(new URL(v.resolved).host)){delete v.resolved;n++}"
    "if(n)fs.writeFileSync(f,JSON.stringify(l,null,2))}\n"
    "const locked={npm:['package-lock.json','npm-shrinkwrap.json'],pnpm:['pnpm-lock.yaml'],bun:['bun.lock','bun.lockb'],yarn:['yarn.lock']}[m].some(f=>fs.existsSync(f));\n"
    "const berry=m==='yarn'&&(locked?/__metadata:/.test(fs.readFileSync('yarn.lock','utf8').slice(0,4000)):/^yarn@(?!1\\.)/.test(pj.packageManager||''));\n"
    "const c=t+'/.codecop-cache/';\n"
    "const env={...process.env,COREPACK_HOME:c+'corepack',COREPACK_ENABLE_DOWNLOAD_PROMPT:'0',COREPACK_ENABLE_AUTO_PIN:'0',"
    "...(U?{npm_config_userconfig:U,npm_config_logs_dir:U+'-logs'}:{}),npm_config_cache:c+'npm',npm_config_registry:r,npm_config_ignore_scripts:'true',npm_config_update_notifier:'false',"
    "YARN_NPM_REGISTRY_SERVER:r.replace(/\\/$/,''),YARN_NODE_LINKER:'node-modules',YARN_ENABLE_SCRIPTS:'0',"
    "YARN_ENABLE_GLOBAL_CACHE:'0',YARN_CACHE_FOLDER:c+'yarn',YARN_ENABLE_TELEMETRY:'0',NEXT_TELEMETRY_DISABLED:'1'};\n"
    "const a={npm:['npm',locked?'ci':'install','--include=dev','--ignore-scripts','--no-audit','--no-fund','--registry',r],"
    "pnpm:['corepack','pnpm','install',...(locked?['--frozen-lockfile']:[]),'--ignore-scripts','--ignore-pnpmfile','--config.confirmModulesPurge=false',"
    "'--store-dir',c+'pnpm-store','--registry',r],"
    "bun:['bun','install','--frozen-lockfile','--ignore-scripts','--cache-dir',c+'bun','--registry',r],"
    "yarn:berry?['corepack','yarn','install',...(locked?['--immutable']:[]),'--mode=skip-build']"
    ":['corepack','yarn','install',...(locked?['--frozen-lockfile']:[]),'--ignore-scripts','--non-interactive','--registry',r]}[m];\n"
    "const p=cp.spawnSync(a[0],a.slice(1),{stdio:['ignore','pipe','pipe'],env,maxBuffer:1<<28});\n"
    "if(m==='bun'&&p.error)process.stderr.write('Bun unavailable. Rebuild the CodeCop render image.');"
    "let o=Buffer.concat([p.stdout||Buffer.alloc(0),p.stderr||Buffer.alloc(0)]).toString('utf8');for(const v of S)o=o.split(v).join('[redacted]');\n"
    "process.stdout.write(o);if(U)for(const f of [U,U+'-logs','yarn-error.log'])fs.rmSync(f,{force:true,recursive:true});\n"
    "const rc=p.status===null?1:p.status;\n"
    "fs.writeFileSync('.codecop-install.json',JSON.stringify({manager:m,berry,rc}));\n"
    "process.exit(rc);\n")
NODE_MANAGERS = ("npm", "pnpm", "yarn", "bun")


def isolation_args(st: dict, purpose: str) -> list[str]:
    """The run container's isolation, the same for every language: no network, a read-only root, no capabilities, no new
    privileges, not root, the [exec] limits, a size-capped /work in memory."""
    return ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]),
            "--memory", str(st["memory"]), "--memory-swap", str(st["memory"]),
            "--tmpfs", f"/work:rw,exec,nosuid,nodev,size={st['scratch_size']},mode=1777",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777", "-w", "/work",
            "-e", "HOME=/work/home", "-e", "PYTHONDONTWRITEBYTECODE=1", *_labels(purpose)]


def install_command(st: dict, target: str, spec: str) -> list[str]:
    """The install container's whole command (dockerfilter.install_cmd_ok accepts exactly this shape)."""
    return ["python", "-c", INSTALL_SCRIPT, target, str(st["index_url"]), spec]


def node_install_command(st: dict, target: str, manager: str) -> list[str]:
    """The Node install container's whole command (dockerfilter.install_cmd_ok accepts exactly this shape)."""
    return ["node", "-e", NODE_INSTALL_SCRIPT, target, manager, str(st["npm_registry"])]


@contextlib.contextmanager
def _source_volume(rt, image, staged):
    """Upload only inert source in offline batches, and remove it even after a timeout."""
    if not staged:
        yield ""
        return
    from .uirender import stage
    volume = "codecop-source-" + uuid.uuid4().hex
    try:
        ready = False
        try:
            created = _sh([rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox", volume], 60)
            if created.returncode == 0:
                ready, _ = stage._ship(rt, volume, "/cache/source", staged, "", "chmod 644 /cache/source", {"image": image})
        except (OSError, subprocess.SubprocessError):
            pass
        yield volume if ready else ""
    finally:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            _sh([rt, "volume", "rm", volume], 60)


class Exec:
    """One scan's use of the exec container: the level, the counters, the install cache, the audit file."""

    _lock = threading.Lock()
    _by_out: dict = {}

    @classmethod
    def of(cls, root: Path, out_dir: Path | None) -> "Exec":
        k = (str(root), str(out_dir))
        with cls._lock:
            if k not in cls._by_out:
                cls._by_out[k] = cls(root, out_dir)
            return cls._by_out[k]

    def __init__(self, root: Path, out_dir: Path | None):
        self.root, self.out_dir = Path(root), Path(out_dir) if out_dir else None
        self.pol = policy(self.root)
        self.st, self.eq, self.level = self.pol["settings"], self.pol["equal"], self.pol["level"]
        self.runs, self.seconds = 0, 0.0
        self.summary: dict = {"level": self.level, "by": self.pol["by"], "runs": 0, "by_code": {}, "by_level": {}, "installs": 0}
        self._pins = None
        self._packages = {}
        self._fixture_mount = ""
        self._review_cleanup = None
        self._review_sources = {}
        self._package_lock = threading.Lock()
        self._lock2 = threading.Lock()
        self._write_summary()       # the level of this scan, even when nothing runs (replay)

    # packages ---------------------------------------------------------------------------------------------------------
    def pinned(self) -> dict:
        if self._pins is None:
            try:
                self._pins = pins(self.root)
            except Exception:       # noqa: BLE001
                self._pins = {}
        return self._pins

    def _index_path(self) -> Path:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "codecop"
        return base / f"exec-installed-{re.sub(r'[^A-Za-z0-9_.-]', '_', str(self.st['cache_volume']))}.json"

    def _index(self) -> dict:
        try:
            return json.loads(self._index_path().read_text())
        except (OSError, ValueError):
            return {}

    def _save_index(self, idx: dict) -> None:
        try:
            p = self._index_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(idx, indent=1))
        except OSError:
            pass

    def ensure(self, imports: list[str]) -> tuple[list[str], dict, list[str]]:
        """(the cache directories to put on the path, {distribution: version or 'latest'}, the distributions that could not be
        installed). Installs what is not in the cache yet: wheels only, network on for that container alone."""
        rt = runtime()
        dists = sorted({dist_of(i) for i in imports if i})
        pinned = self.pinned()
        dirs, libs, missing = [], {}, []
        idx = self._index()
        tag = _image_tag(str(self.st["image"]))
        for d in dists:
            if not SPEC.match(d):
                missing.append(d)
                continue
            ver = pinned.get(norm(d), "")
            spec = f"{d}=={ver}" if ver else d
            key = f"{norm(d)}=={ver or 'latest'}@{tag}"
            got = idx.get(key) or {}
            fresh_missing = got.get("state") == "missing" and \
                time.time() - float(got.get("at") or 0) < float(self.st["install_retry_days"]) * 86400
            if got.get("state") != "ok" and not fresh_missing and self.st.get("install") and rt:
                ok = self._install(rt, key, spec)
                idx = self._index()
                idx[key] = {"state": "ok" if ok else "missing", "at": time.time()}
                self._save_index(idx)
                got = idx[key]
            if got.get("state") == "ok":
                dirs.append(f"/deps/{key}")
                libs[d] = ver or "latest"
            else:
                missing.append(d)
        return dirs, libs, missing

    def _install(self, rt: str, key: str, spec: str) -> bool:
        st = self.st
        vol = str(st["cache_volume"])
        _sh([rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox", vol], 60)
        name = f"codecop-exec-install-{uuid.uuid4().hex[:10]}"
        net = os.environ.get("CODECOP_EXEC_INSTALL_NETWORK") or ""
        args = ([("--network"), net] if net else []) + [
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(int(st["pids"])),
            "--cpus", str(st["cpus"]), "--memory", str(st["memory"]),
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={int(st['install_max_mb'])}m",
            "-e", "HOME=/tmp", "-e", "PIP_NO_CACHE_DIR=1", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{vol}:/cache" + (":z" if rt == "podman" else ""), *_labels("exec-install", install=True)]
        if st.get("runtime"):
            args += ["--runtime", str(st["runtime"])]
        args += [str(st["image"]), *install_command(st, f"/cache/{key}", spec)]
        t = time.monotonic()
        rc, _, _ = _detached(rt, args, name, float(st["install_timeout_s"]))
        self.summary["installs"] += 1
        self._audit({"purpose": "exec-install", "spec": spec, "exit": rc, "seconds": round(time.monotonic() - t, 1),
                     "network": net or "default", "image": st["image"], "mounts": [f"{vol}:/cache"]})
        return rc == 0

    def go_cache(self) -> str:
        """The warmed Go build cache for this image ('' when there is none): `go build std` once per image into a volume, in
        a container with no network that holds nothing of a repository; run containers mount it read-only and copy it."""
        rt = runtime()
        tag = _image_tag(str(self.st["go_image"]))
        key = f"go-std@{tag}"
        with self._lock2:
            got = self._index().get(key) or {}
            if got.get("state") == "ok":
                return f"/gocache/{tag}"
            if got.get("state") == "missing" and time.time() - float(got.get("at") or 0) < float(self.st["install_retry_days"]) * 86400:
                return ""
            vol, st = str(self.st["go_cache_volume"]), self.st
            try:
                _sh([rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox", vol], 60)
            except (OSError, subprocess.TimeoutExpired):
                return ""
            args = ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]), "--memory", str(st["memory"]),
                    "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=1g", "-e", "HOME=/tmp",
                    "-v", f"{vol}:/gocache" + (":z" if rt == "podman" else ""), *_labels("exec-warm", install=True)]
            if st.get("runtime"):
                args += ["--runtime", str(st["runtime"])]
            args += [str(st["go_image"]), "sh", "-c", f"export GOCACHE=/gocache/{tag} GOTMPDIR=/tmp GOPATH=/tmp/gopath CGO_ENABLED=0 "
                     f"GOTOOLCHAIN=local GOPROXY=off GOFLAGS= GOTELEMETRY=off; go build std && chmod -R a+rX /gocache/{tag}"]
            t = time.monotonic()
            rc, _, _ = _detached(rt, args, f"codecop-exec-warm-{uuid.uuid4().hex[:10]}", float(st["install_timeout_s"]))
            self._audit({"purpose": "exec-warm", "exit": rc, "seconds": round(time.monotonic() - t, 1), "network": "none",
                         "image": st["go_image"], "mounts": [f"{vol}:/gocache"]})
            idx = self._index()
            idx[key] = {"state": "ok" if rc == 0 else "missing", "at": time.time()}
            self._save_index(idx)
            return f"/gocache/{tag}" if rc == 0 else ""

    # the run ------------------------------------------------------------------------------------------------------------
    def run(self, *, op: str, plan: dict, snippet: str, imports: list[str], proof_level: str = "snippet", purpose: str = "exec",
            ref: str = "", finding: str = "", lang: str = "python", extra_files: dict | None = None,
            package_base: str | None = None, dev: bool = False, log=None) -> dict:
        """{ok, reason, code, result, ran, seconds}. reason: '' | exec_level | exec_refused | exec_could_not_run |
        budget_reached; code: one of CODES or REFUSED. lang: the snippet's language (LANGS), which chooses the image."""
        import hashlib
        if plan.get("package") or any(k.startswith("repo/") for k in extra_files or {}):
            proof_level = "function"
        native = op == "review_native"
        compiled_package = not native and lang in compiled.IMAGES
        if native:
            from . import reviewnative
            if _hosted() or lang not in reviewnative.SUFFIXES or not plan.get("package") or package_base is None:
                return {"ok": False, "reason": "exec_level", "code": "level", "ran": {}}
            L = {"image": lang + "_image", "harness": (), "snippet": "native.sh", "start": reviewnative.START}
        elif compiled_package:
            if not plan.get("package") or package_base is None or op != "diff_pair":
                return {"ok": False, "reason": "exec_level", "code": "level", "ran": {}}
            L = {"image": lang + "_image", "harness": (), "snippet": compiled.adapter(lang).SNIPPET,
                 "start": compiled.launch(lang)}
        else:
            L = LANGS[lang]
        image = str(self.st[L["image"]])
        digest = hashlib.sha256(b"" if native else snippet.encode())
        if plan.get("package"):
            for filename, source in sorted((extra_files or {}).items()):
                digest.update(filename.encode() + b"\0" + hashlib.sha256(source.encode() if isinstance(source, str) else source).digest())
        source_sha = digest.hexdigest()
        if native:
            digest.update(snippet.encode())
        sha = digest.hexdigest()
        ran = {"what": proof_level, "sha256": sha, "image": image, "lines": len(snippet.splitlines()),
               "runtime": str(self.st.get("runtime") or "default")}
        if not allows(self.level, proof_level):
            return self._done({"ok": False, "reason": "exec_level", "code": "level", "ran": ran}, finding, proof_level)
        with self._lock2:       # _done takes the same (non-reentrant) lock: decided here, said after it is released
            over = self.runs >= int(self.st["max_runs"]) or self.seconds >= float(self.st["max_seconds"])
            if not over:
                self.runs += 1
        if over:
            return self._done({"ok": False, "reason": "budget_reached", "code": "", "ran": ran}, finding, proof_level)
        rt = runtime()
        if not rt:
            return self._done({"ok": False, "reason": "exec_could_not_run", "code": "runtime_not_available", "ran": ran}, finding, proof_level)
        volume, subdir = "", ""
        if plan.get("package") and package_base is not None:
            from .depinstall import prepare
            review_runner = plan.get("runner") if native or (op == "review_test" and lang == "python") else None
            volume, subdir = prepare(self, lang, package_base, dev, ran, log, review_runner=review_runner)
            if review_runner and ran.get("dependency_problem"):
                return self._done({"ok": False, "reason": "exec_could_not_run", "code": "dependency_missing",
                                   "ran": ran}, finding, proof_level)
            dirs = ["/deps/" + subdir] if subdir and lang == "python" else []
            libs, missing = {}, []
            if subdir and lang == "node":
                plan = {**plan, "node_deps": subdir}
        else:
            dirs, libs, missing = self.ensure(imports) if lang == "python" else ([], {}, sorted({i for i in imports if i}))
        ran["libs"] = libs
        if missing:
            ran["missing"] = missing[:10]
            return self._done({"ok": False, "reason": "exec_could_not_run", "code": "dependency_missing", "ran": ran}, finding, proof_level)
        nonce = uuid.uuid4().hex
        full = {**plan, "op": op, "timeout_s": float(self.st["timeout_s"]), "max_answer_bytes": int(self.st["max_answer_mb"]) << 20,
                **self.eq}
        gocache = self.go_cache() if lang == "go" else ""
        files = {name: (HARNESS / name).read_text() for name in L["harness"]}
        files.update({L["snippet"]: snippet, "plan.json": json.dumps(full), ".nonce": nonce})
        if lang == "python":
            files.update({"codecop_payloads.py": PAYLOADS.read_text(), "paths.json": json.dumps(["/work/in", *dirs])})
        files.update(extra_files or {})
        if compiled_package:
            files.update(compiled.inputs(plan))
        # Identical reviewed sources can share a read-only staging volume within
        # one session. Each run still packs a fresh nonce, harness and plan.
        shared = self._review_cleanup if native or op == "review_test" else None
        source_key = (rt, image, source_sha)
        cached = self._review_sources.get(source_key) if shared else None
        try:
            from .families.isolate import IsolationError, pack
            blob = pack({k: v for k, v in files.items() if not k.startswith("repo/")} if cached else files)
        except IsolationError:
            return self._done({"ok": False, "reason": "exec_refused", "code": "audit", "ran": ran}, finding, proof_level)
        # Keep the nonce and harness off the read-only source volume. Only large
        # packages need staging in batches to stay below runtime argv limits.
        total_bytes = len(blob) + (cached[1] if cached else 0)
        if total_bytes > int(self.st["max_input_mb"]) << 20:
            return self._done({"ok": False, "reason": "exec_could_not_run", "code": "input_too_large", "ran": ran}, finding, proof_level)
        staged = None
        if not cached and plan.get("package") and total_bytes > 550_000:
            staged = pack({k: v for k, v in files.items() if k.startswith("repo/")})
            blob = pack({k: v for k, v in files.items() if not k.startswith("repo/")})
            if len(blob) > 550_000:
                return self._done({"ok": False, "reason": "exec_could_not_run", "code": "input_too_large", "ran": ran}, finding, proof_level)
        b64 = base64.b64encode(blob).decode()
        n = 100_000
        chunks = [b64[i:i + n] for i in range(0, len(b64), n)] or [""]
        script = ("set -e; mkdir -p /work/in; printf '%s' " + " ".join(f'"$CODECOP_IN_{i}"' for i in range(len(chunks)))
                  + " | base64 -d | tar -xz -C /work/in; " + " ".join(f"unset CODECOP_IN_{i};" for i in range(len(chunks)))
                  + (" base64 -d /input/source | tar -xz -C /work/in; " if staged or cached else " ") + L["start"])
        st = self.st
        name = f"codecop-exec-{uuid.uuid4().hex[:10]}"
        args = isolation_args(st, purpose)
        if (op == "review_test" or native) and self._fixture_mount:
            args += ["-v", f"{self._fixture_mount}:/fixture:ro" + (",z" if rt == "podman" else "")]
        if volume or dirs:
            args += ["-v", f"{volume or st['cache_volume']}:/deps:ro" + (",z" if rt == "podman" else "")]
        if volume and lang == "go":
            args += ["-e", f"CODECOP_GOMODCACHE=/deps/{subdir}"]
        if native and volume and lang == "node":
            args += ["-e", f"CODECOP_NODE_DEPS=/deps/{subdir}"]
        if gocache:
            args += ["-v", f"{st['go_cache_volume']}:/gocache:ro" + (",z" if rt == "podman" else ""), "-e", f"CODECOP_GOCACHE={gocache}"]
        if st.get("runtime"):
            args += ["--runtime", str(st["runtime"])]
        for i, c in enumerate(chunks):
            args += ["-e", f"CODECOP_IN_{i}={c}"]
        t = time.monotonic()
        stage = _source_volume(rt, image, staged)
        if cached:
            stage = contextlib.nullcontext(cached[0])
        elif staged and shared:
            mounted = shared.enter_context(stage)
            if mounted:
                self._review_sources[source_key] = (mounted, len(staged))
            stage = contextlib.nullcontext(mounted)
        with stage as source:
            if staged and not source:
                return self._done({"ok": False, "reason": "exec_could_not_run", "code": "other", "ran": ran,
                                   "detail": "Could not stage the workspace source volume"}, finding, proof_level)
            if source:
                args += ["-v", f"{source}:/input:ro" + (",z" if rt == "podman" else "")]
            args += (["--entrypoint", "sh", image] if native else [image, "sh"]) + ["-c", script]
            rc, out, oom = _detached(rt, args, name, float(st["timeout_s"]) + (0 if native else 120))
        secs = round(time.monotonic() - t, 1)
        with self._lock2:
            self.seconds += secs
        limit = int(st["max_result_kb"]) << 10
        if native:
            res = None if oom or rc else reviewnative.read(out, nonce, limit)
        elif compiled_package:
            res = None if oom or rc in (124, 125) else compiled.read(
                out, nonce, plan, rc, limit, target=files.get("java-target", ""))
        else:
            res = read_result(out.decode("utf-8", "replace"), nonce, limit)
        rec = {"purpose": purpose, "ref": ref, "finding": finding, "level": proof_level, "sha256": sha, "image": image,
               **{k: ran[k] for k in ("dependencies", "dependency_problem", "dependency_profile") if k in ran},
               "container": name, "network": "none", "repository_mounted": False, "mounts": (["tools:/fixture:ro"] if self._fixture_mount else []) + (["source:/input:ro"] if source else []) + (["cache:/deps:ro"] if volume or dirs else []) + (["go-cache:/gocache:ro"] if gocache else []),
               "user": "65534", "read_only_root": True, "input_files": sorted(files), "input_bytes": total_bytes, "exit": rc,
               "seconds": secs, "oom": oom}
        if res is None:
            code = "out_of_memory" if oom else ("timeout" if rc == 124 else "other")
            self._audit({**rec, "result": "invalid"})
            return self._done({"ok": False, "reason": "exec_could_not_run", "code": code, "ran": ran, "seconds": secs}, finding, proof_level)
        ran["audit"] = res["audit"]
        self._audit({**rec, "result": "ok" if res["ok"] else res["code"], "audit": res["audit"]})
        if res["audit"]["network_calls"] or res["audit"]["writes_outside"]:
            return self._done({"ok": False, "reason": "exec_refused", "code": "audit", "ran": ran, "seconds": secs}, finding, proof_level)
        if not res["ok"]:
            code = res["code"] if res["code"] in CODES else "other"
            detail = (res.get("build") or {}).get("text") or ""
            # Keep concrete runtime diagnostics even when dependency installation was disabled.
            if not compiled_package or res["code"] == "import_failed":
                detail = ran.get("dependency_problem") or detail
            return self._done({"ok": False, "reason": "exec_could_not_run", "code": code, "ran": ran, "seconds": secs,
                               "exc": res.get("exc") or "", "detail": detail}, finding, proof_level)
        return self._done({"ok": True, "reason": "", "code": "", "result": res, "ran": ran, "seconds": secs}, finding, proof_level)

    def _done(self, r: dict, finding: str, proof_level: str) -> dict:
        with self._lock2:
            s = self.summary
            s["runs"] = self.runs
            key = r.get("reason") and f"{r['reason']}:{r.get('code') or ''}" or "ran"
            s["by_code"][key] = s["by_code"].get(key, 0) + 1
            s["by_level"][proof_level] = s["by_level"].get(proof_level, 0) + 1
            s["seconds"] = round(self.seconds, 1)
            self._write_summary()
        return r

    def _write_summary(self) -> None:
        if not self.out_dir:
            return
        try:
            p = self.out_dir / "kinds" / "executions.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self.summary, indent=1))
        except OSError:
            pass

    def _audit(self, rec: dict) -> None:
        if not self.out_dir:
            return
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            with open(self.out_dir / AUDIT_FILE, "a") as fh:
                fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}) + "\n")
        except OSError:
            pass


# --- the result: one line, checked against a schema ------------------------------------------------------------------------

MAX_SQL = 20000            # one statement a builder_sql run recorded
MAX_TEXT = 2000             # the text of one output of diff_pair: longer is refused, whatever the plan asked
STR_FIELDS = {"op": ("loop_helper", "setup_build", "diff_pair", "builder_sql", "probe", "sqlite_test", "review_test", "other"), "mode": ("exact", "tolerance"),
              "code": ("",) + CODES + ("no_answer",), "exc": None}
EXC_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,60}$")


def _clean(v, key: str = "", depth: int = 0):
    """The value with every string checked: hashes (64 hex), codes from fixed lists, an exception's name (allowlisted
    inside the container, a plain identifier here); numbers finite. Raises ValueError on anything else."""
    if depth > 12:
        raise ValueError("too deep")
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("not finite")
        return v
    if isinstance(v, str):
        if key in ("h", "sha256") and HEX.match(v):
            return v
        if key == "nonce" and NONCE.match(v):
            return v
        if key == "exc" and (v == "" or EXC_NAME.match(v)):
            return v
        if key == "text" and len(v) <= MAX_TEXT:
            # Keep the wire text printable while retaining JSON observations
            # such as nonbreaking spaces, emoji joiners and control sequences.
            text = "".join(c if c.isprintable() else json.dumps(c, ensure_ascii=True)[1:-1] for c in v)
            if len(text) > MAX_TEXT:
                raise ValueError("escaped output too long")
            return text
        if key == "sql" and len(v) <= MAX_SQL:
            return "".join(c if c.isprintable() else "?" for c in v)
        allowed = STR_FIELDS.get(key)
        if allowed and v in allowed:
            return v
        raise ValueError(f"string in {key or 'a list'}")
    if isinstance(v, list):
        if len(v) > 10_000:
            raise ValueError("list too long")
        return [_clean(x, key, depth + 1) for x in v]
    if isinstance(v, dict):
        if len(v) > 200:
            raise ValueError("too many keys")
        out = {}
        for k, x in v.items():
            if not isinstance(k, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", k):
                raise ValueError("bad key")
            out[k] = _clean(x, k, depth + 1)
        return out
    raise ValueError("bad type")


def read_result(logs: str, nonce: str, max_bytes: int) -> dict | None:
    """The harness parent's result from the container's output: the line with our nonce (the last one), base64 JSON under
    max_bytes, checked against the schema. None when there is none or it does not pass."""
    found = [m for m in RESULT_LINE.finditer(logs) if m.group(1) == nonce]
    if not found:
        return None
    raw = found[-1].group(2)
    if len(raw) > max_bytes * 4 // 3 + 8:
        return None
    try:
        doc = json.loads(base64.b64decode(raw, validate=True))
        doc = _clean(doc)
    except (ValueError, TypeError):
        return None
    if not isinstance(doc, dict) or doc.get("nonce") != nonce or doc.get("v") != 1 or not isinstance(doc.get("ok"), bool):
        return None
    a = doc.get("audit") if isinstance(doc.get("audit"), dict) else {}
    doc["audit"] = {k: int(a.get(k) or 0) for k in ("network_calls", "writes_outside", "programs")}
    doc.setdefault("code", "")
    return doc


# --- doctor and selftest ---------------------------------------------------------------------------------------------------

def doctor(root: Path | None = None) -> list[tuple[bool, str, str]]:
    """(ok, name, detail) rows: the level and why, the runtime, the image."""
    pol = policy(root)
    rows = [(True, "level", f"{pol['level']} ({pol['by']})")]
    rt = runtime()
    rows.append((bool(rt), "container runtime", rt or "none running: levels snippets and functions end 'could not be judged'"))
    if rt:
        for lang in (*LANGS, *compiled.IMAGES):
            setting = lang + "_image" if lang in compiled.IMAGES else LANGS[lang]["image"]
            img = str(pol["settings"][setting])
            have = _sh([rt, "image", "inspect", img], 60).returncode == 0
            rows.append((True, f"image ({lang})", f"{img} ({'present' if have else 'pulled on first use'})"))
        rows.append((True, "runtime setting", str(pol["settings"].get("runtime") or "the daemon's default (runc)")))
    return rows


def selftest(root: Path, out_dir: Path | None) -> list[tuple[bool, str, str]]:
    """Runs CodeCop's own probe snippets through the container: one ordinary, one that tries the network. Nothing of a
    repository is run."""
    ex = Exec(root, out_dir)
    ex.level = "snippets"
    rows = []
    ok = ex.run(op="probe", plan={}, snippet="X = 1\n", imports=[], purpose="exec-selftest")
    rows.append((ok["ok"], "a snippet runs", "ok" if ok["ok"] else f"{ok['reason']} {ok.get('code')}"))
    net = ex.run(op="probe", plan={}, snippet="import socket\ntry:\n    socket.create_connection(('1.1.1.1', 53), 3)\nexcept OSError:\n    pass\n",
                 imports=[], purpose="exec-selftest")
    rows.append((net["reason"] == "exec_refused", "a network call is refused", f"{net['reason']} {net.get('code')}"))
    ts = ex.run(op="probe", plan={"typescript": True}, snippet="export const X: number = 1;\n", imports=[], purpose="exec-selftest",
                lang="node")
    rows.append((ts["ok"], "a TypeScript snippet runs (the Node image)", "ok" if ts["ok"] else f"{ts['reason']} {ts.get('code')}"))
    go = ex.run(op="probe", plan={}, snippet="-- p.go --\npackage main\n\nimport \"encoding/json\"\n\nfunc scenario(c json.RawMessage) any { return 1 }\n",
                imports=[], purpose="exec-selftest", lang="go")
    rows.append((go["ok"], "a Go program builds and runs (the golang image)", "ok" if go["ok"] else f"{go['reason']} {go.get('code')}"))
    return rows


def _main_debug():   # pragma: no cover -- `python -m codecop.exec` prints the doctor rows
    for ok, name, detail in doctor(Path.cwd()):
        print(("ok  " if ok else "no  ") + f"{name}: {detail}")


if __name__ == "__main__":   # pragma: no cover
    _main_debug()
    sys.exit(0)
