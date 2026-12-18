"""The repository's files into the render cache volume, and the Node install (the frontend part's sandbox, step 1).

A package a registry will not serve the sandbox (a private registry it cannot log in to) can be given as a folder of the
package already installed on the host (`[kinds.ui.render] local_packages`): the staged copy's package.json and npm lockfile
leave it out (the dependencies it brings become the app's own, so the install keeps them), and after the install its
folder is copied into the staged node_modules. The source folder is only read; no credential is involved. Two more ways
(both per repository): a private registry's .npmrc (npmrc.py: handed to the install container only), and a package's
source repository (`package_sources`: its files staged, its dependencies installed, built and packed in containers, the
packed package put in place of the registry's, left out of the lockfile the same way). An install that fails for a
package no registry served names it (`missing_packages`) and how to supply it.

One volume per repository (`<cache_volume_prefix>-<hash of the path>`), one directory in it per lockfile
(`/cache/w-<hash of the lockfile and the package.json files>`): the install runs once per lockfile, the files are copied
again when they change. The copy goes through environment variables into a container with no network (the hosted
runner's Docker filter allows no host path and no archive upload); the install is `exec.NODE_INSTALL_SCRIPT`, the only
container of the frontend part with a network.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

from .. import exec as X
from . import npmrc as N

LOCKFILES = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("package-lock.json", "npm"), ("npm-shrinkwrap.json", "npm"),
             ("bun.lock", "bun"), ("bun.lockb", "bun"))
# never copied: secrets, other checkouts' outputs, the package manager's own config (the install program removes it too)
SKIP_DIRS = {".git", "node_modules", ".next", ".turbo", ".vercel", ".svelte-kit", ".nuxt", ".output", ".cache", "coverage",
             ".yarn", ".pnpm-store"}
SKIP_FILES = {"bunfig.toml", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs", ".pnpmfile.mjs"}
SOURCE_EXT = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".css", ".scss", ".json"}
CHUNK = 100_000             # one environment variable (Linux caps one at 128 KiB)
PER_CONTAINER = 6           # chunks per copy container (macOS caps a command line at 1 MiB)


def _sh(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, timeout=timeout)


def lockfile(root: Path, app_dir: str = "") -> tuple[Path, str] | None:
    """(the directory with the lockfile, the package manager): the app's own directory and its parents up to the root."""
    root = Path(root).resolve()
    d = (root / app_dir).resolve() if app_dir else root
    while True:
        for name, manager in LOCKFILES:
            if (d / name).is_file() and (d / "package.json").is_file():
                return d, manager
        if d == root or root not in d.parents:
            return None
        d = d.parent


def _secret(name: str) -> bool:
    name = name.lower()
    return (name.startswith(".env") or name.endswith((".env", ".pem", ".key", ".p12")) or
            name in ("id_rsa", "id_ed25519", "credentials.json", "secrets.json"))


def files(base: Path, st: dict) -> tuple[list[Path], int, list[str]]:
    """The files to copy (relative to base), their bytes, and what was left out over the size limit."""
    base = Path(base)
    try:
        out = subprocess.run(["git", "-C", str(base), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, timeout=120)
        listed = [Path(p) for p in out.stdout.decode("utf-8", "replace").split("\0") if p] if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        listed = None
    if listed is None:
        listed = []
        for d, ds, fs in os.walk(base):
            ds[:] = [x for x in ds if x not in SKIP_DIRS]
            listed += [Path(d, f).relative_to(base) for f in fs]
    keep, total, left_out = [], 0, []
    cap, src_cap = int(st["stage_file_max_kb"]) << 10, int(st.get("stage_source_max_kb") or st["stage_file_max_kb"]) << 10
    for rel in sorted(listed):
        if any(part in SKIP_DIRS or _secret(part) for part in rel.parts) or rel.name in SKIP_FILES:
            continue
        p = base / rel
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(base.resolve()):
            continue
        size = p.stat().st_size
        if size > (src_cap if rel.suffix.lower() in SOURCE_EXT else cap):
            left_out.append(str(rel))
            continue
        keep.append(rel)
        total += size
    return keep, total, left_out


def local_packages(st: dict) -> tuple[list[dict], list[str]]:
    """[{name, version, path}] of the `local_packages` setting (folders of installed packages on the host), and what was
    not usable, in words. Only each folder's package.json is read here."""
    out, bad = [], []
    for raw in st.get("local_packages") or []:
        d = Path(str(raw)).expanduser()
        try:
            doc = json.loads((d / "package.json").read_text("utf-8"))
            name = str(doc.get("name") or "")
        except (OSError, ValueError, AttributeError):
            bad.append(f"{raw}: no package.json")
            continue
        if not re.fullmatch(r"(@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*", name) or d.is_symlink() or not d.is_dir():
            bad.append(f"{raw}: not a package folder")
            continue
        out.append({"name": name, "version": str(doc.get("version") or ""), "path": str(d.resolve())})
    return out, bad


def omit_packages(base: Path, manager: str, names: list[str]) -> tuple[dict[str, bytes], str]:
    """The staged copy's package.json and npm lockfile without these packages: {relative path: new bytes}, and what could
    not be done (''). A dependency the package brought stays installed: it becomes the app's own dependency at the range
    the lockfile recorded (an entry the install would otherwise prune as unused); one installed under the package moves
    to the top when nothing is there. Only npm lockfiles are rewritten (pnpm and yarn: not yet)."""
    base = Path(base)
    if not names:
        return {}, ""
    if manager != "npm":
        return {}, f"local packages need an npm lockfile (this one is {manager}'s): not applied"
    lock_name = next((n for n in ("package-lock.json", "npm-shrinkwrap.json") if (base / n).is_file()), "")
    try:
        pj = json.loads((base / "package.json").read_text("utf-8"))
        lock = json.loads((base / lock_name).read_text("utf-8"))
    except (OSError, ValueError):
        return {}, "package.json or the lockfile could not be read: not applied"
    packs = lock.get("packages") if isinstance(lock.get("packages"), dict) else {}
    root = packs.setdefault("", {}) if packs else {}
    secs = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
    for name in names:
        top = f"node_modules/{name}"
        brought = dict((packs.get(top) or {}).get("dependencies") or {})
        dropped: list[str] = []
        for k in sorted([k for k in packs if k == top or k.startswith(top + "/")], key=len):
            entry = packs.pop(k)
            m = re.match(rf"{re.escape(top)}/node_modules/(.+)$", k)
            dest = f"node_modules/{m.group(1)}" if m else ""
            if dest and dest not in packs and not any(dest.startswith(x + "/") for x in dropped):
                packs[dest] = entry     # installed under the package: to the top, where the copied folder finds it
            elif dest:
                dropped.append(dest)
        for doc in (pj, root):
            for s in secs:
                if isinstance(doc.get(s), dict):
                    doc[s].pop(name, None)
        if isinstance(lock.get("dependencies"), dict):      # a lockfile v1 section
            lock["dependencies"].pop(name, None)
        declared = {d for s in secs for d in (pj.get(s) or {})}
        for dep, rng in brought.items():
            if dep not in declared and f"node_modules/{dep}" in packs:
                pj.setdefault("dependencies", {})[dep] = rng
                if packs:
                    root.setdefault("dependencies", {})[dep] = rng
    return {"package.json": (json.dumps(pj, indent=2) + "\n").encode(), lock_name: (json.dumps(lock, indent=2) + "\n").encode()}, ""


def lock_key(base: Path, manager: str, st: dict, keep: list[Path], extra: str = "") -> str:
    h = hashlib.sha256(f"{manager}|{st['image']}|{extra}".encode())
    for rel in keep:
        if rel.name in ("package.json", "pnpm-workspace.yaml") or rel.name in dict(LOCKFILES):
            h.update(str(rel).encode() + b"\0" + (Path(base) / rel).read_bytes())
    return h.hexdigest()[:12]


def volume_of(root: Path, st: dict) -> str:
    return f"{st['cache_volume_prefix']}-{hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:8]}"


def _index_path(vol: str) -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "codecop"
    return base / f"ui-installed-{re.sub(r'[^A-Za-z0-9_.-]', '_', vol)}.json"


def _index(vol: str) -> dict:
    try:
        return json.loads(_index_path(vol).read_text())
    except (OSError, ValueError):
        return {}


def _save_index(vol: str, idx: dict) -> None:
    try:
        p = _index_path(vol)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(idx, indent=1))
    except OSError:
        pass


def _labels(purpose: str, install: bool = False) -> list[str]:
    out = ["--label", "codecop=1", "--label", "codecop.role=sandbox", "--label", f"codecop.purpose={purpose}"]
    return out + (["--label", "codecop.install=1"] if install else ["--label", "codecop.isolated=1"])


def _vol_arg(rt: str, vol: str, ro: bool = False) -> str:
    opts = [o for o in ("ro" if ro else "", "z" if rt == "podman" else "") if o]
    return f"{vol}:/cache" + (":" + ",".join(opts) if opts else "")


def _tar(base: Path, keep: list[Path], rewrite: dict[str, bytes] | None = None, prefix: str = "") -> bytes:
    """The files (relative to base) as a gzip tar; `rewrite` replaces a file's bytes in the tar (the source is not
    touched); `prefix` goes before every name."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
        for rel in keep:
            info = tf.gettarinfo(str(Path(base) / rel), arcname=prefix + str(rel))
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if info.mode & 0o111 else 0o644
            new = (rewrite or {}).get(str(rel))
            if new is not None:
                info.size = len(new)
                tf.addfile(info, io.BytesIO(new))
                continue
            with open(Path(base) / rel, "rb") as fh:
                tf.addfile(info, fh)
    return buf.getvalue()


def _ship(rt: str, vol: str, part: str, data: bytes, first: str, last: str, st: dict, user: str = "0:0") -> tuple[bool, str]:
    """A gzip tar into the volume through environment variables (a container with no network): `first` runs before the
    first chunk, `last` after the last one (the tar is at `part`)."""
    b64 = base64.b64encode(data).decode()
    chunks = [b64[i:i + CHUNK] for i in range(0, len(b64), CHUNK)] or [""]
    groups = [chunks[i:i + PER_CONTAINER] for i in range(0, len(chunks), PER_CONTAINER)]
    for n, group in enumerate(groups):
        script = "set -e; exec 2>&1; "        # the reason of a failed copy into the log the caller keeps
        if n == 0:
            script += first + f" : > {part}; "
        script += f"printf '%s' " + " ".join(f'"$CODECOP_IN_{i}"' for i in range(len(group))) + f" >> {part}; "
        if n == len(groups) - 1:
            script += last
        args = ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", user, "--pids-limit", "64", "--memory", "256m", "--tmpfs", "/tmp:rw,size=16m",
                "-v", _vol_arg(rt, vol), *_labels("ui-stage")]
        for i, c in enumerate(group):
            args += ["-e", f"CODECOP_IN_{i}={c}"]
        args += [str(st["image"]), "sh", "-c", script]
        rc, out, _ = X._detached(rt, args, f"codecop-ui-stage-{uuid.uuid4().hex[:10]}", 300)
        if rc != 0:
            return False, out.decode("utf-8", "replace")[-2000:]
    return True, ""


def copy(rt: str, vol: str, key: str, base: Path, keep: list[Path], st: dict,
         rewrite: dict[str, bytes] | None = None) -> tuple[bool, str]:
    """The files into /cache/w-<key> (files of an earlier copy removed, node_modules and the package cache kept)."""
    d, part = f"/cache/w-{key}", f"/cache/.in-{key}"
    first = (f"mkdir -p {d}/.codecop-cache; chmod 777 {d} {d}/.codecop-cache; "
             f"find {d} -mindepth 1 \\( -name node_modules -o -name .codecop-cache \\) -prune -o -type f -exec rm -f {{}} + "
             f"2>/dev/null || true;")
    last = (f"base64 -d {part} | tar -xz -C {d} --no-same-owner --no-same-permissions; rm -f {part}; "
            f"find {d} \\( -name node_modules -o -name .codecop-cache -o -name .codecop-harness \\) -prune -o -exec chmod a+rwX {{}} + ; "
            f"echo staged")      # .codecop-harness: the render's own files (its user's), not this copy's
    return _ship(rt, vol, part, _tar(base, keep, rewrite), first, last, st)


def package_files(path: Path) -> list[Path]:
    """A package folder's files (relative to it): regular files only, no link followed."""
    out = []
    for d, ds, fs in os.walk(path):
        ds[:] = [x for x in ds if not Path(d, x).is_symlink()]
        out += [Path(d, f).relative_to(path) for f in fs if Path(d, f).is_file() and not Path(d, f).is_symlink()]
    return sorted(out)


def copy_packages(rt: str, vol: str, key: str, pkgs: list[dict], st: dict) -> tuple[bool, str]:
    """Each local package's folder into /cache/w-<key>/node_modules/<name> (an earlier copy of it replaced)."""
    nm, part = f"/cache/w-{key}/node_modules", f"/cache/w-{key}/.codecop-cache/.in-pkg"
    for p in pkgs:
        src = Path(p["path"])
        data = _tar(src, package_files(src), prefix=p["name"] + "/")
        dest = f"{nm}/{p['name']}"
        first = f"mkdir -p {nm}; rm -rf '{dest}';"
        last = (f"base64 -d {part} | tar -xz -C {nm} --no-same-owner --no-same-permissions; rm -f {part}; "
                f"chmod -R a+rX '{dest}'; echo copied")
        # as the install's user: node_modules is its (the copy's root has no capability to write there)
        ok, detail = _ship(rt, vol, part, data, first, last, st, user="1000:1000")
        if not ok:
            return False, f"{p['name']}: {detail}"
    return True, ""


def install(rt: str, vol: str, key: str, manager: str, st: dict, xst: dict, rc: dict | None = None) -> tuple[bool, str, float]:
    """exec.NODE_INSTALL_SCRIPT in /cache/w-<key>: a non-root user, a read-only root, no capabilities, the install memory.
    `rc` (npmrc.load): a local .npmrc goes to this container only, in its environment (CODECOP_NPMRC, the value given to
    the runtime's own environment, never its command line); its default registry replaces the public one. Hosted, the
    runner's Docker filter adds the file; only its registry is known here."""
    net = os.environ.get("CODECOP_EXEC_INSTALL_NETWORK") or ""
    rc = rc or {}
    reg = str((rc.get("meta") or {}).get("registry") or "")
    if reg.startswith(("https://", "http://")):
        xst = {**xst, "npm_registry": reg if reg.endswith("/") else reg + "/"}
    env = {"CODECOP_NPMRC": base64.b64encode(rc["text"].encode()).decode()} if rc.get("text") else None
    args = ([("--network"), net] if net else []) + [
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "1000:1000",
        "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]),
        "--memory", str(xst["node_install_memory"]), "--memory-swap", str(xst["node_install_memory"]),
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m", "-e", "HOME=/tmp", *(["-e", "CODECOP_NPMRC"] if env else []),
        "-v", _vol_arg(rt, vol), *_labels("ui-install", install=True)]
    if xst.get("runtime"):
        args += ["--runtime", str(xst["runtime"])]
    args += [str(st["image"]), *X.node_install_command(xst, f"/cache/w-{key}", manager)]
    t = time.monotonic()
    code, out, oom = X._detached(rt, args, f"codecop-ui-install-{uuid.uuid4().hex[:10]}", float(st["install_timeout_s"]), env=env)
    text = N.redact(out.decode("utf-8", "replace"), N.secret_values(rc.get("text") or ""))[-3000:]
    if oom:
        text += f"\n(out of memory at {xst.get('node_install_memory')}: [exec] node_install_memory)"
    return code == 0, text, round(time.monotonic() - t, 1)


# --- a package built from its source repository (`package_sources`) ------------------------------------------------------
SHA = re.compile(r"^[0-9a-f]{7,40}$")


def package_sources(st: dict) -> tuple[list[dict], list[str]]:
    """[{name, repo, subdir, ref, shown}] of the `package_sources` setting (hosted: CODECOP_UI_PACKAGE_SOURCES, the
    runner's clones of connected repositories), and what was not usable, in words."""
    raw = st.get("package_sources") or []
    env = os.environ.get("CODECOP_UI_PACKAGE_SOURCES", "").strip()
    if env:
        try:
            raw = json.loads(env)
        except ValueError:
            raw = []
    out, bad = [], []
    for s in raw if isinstance(raw, list) else []:
        if not isinstance(s, dict):
            continue
        name, repo = str(s.get("name") or "").strip(), str(s.get("repo") or "").strip()
        sub = str(s.get("subdir") or "").strip().strip("/")
        shown = str(s.get("shown") or re.sub(r"//[^/@]*@", "//", repo))[:200]       # no credential of a URL in words
        if s.get("unavailable"):
            bad.append(f"{name or '?'} from {shown}: {str(s['unavailable'])[:200]}")
            continue
        if not re.fullmatch(r"(@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*", name) or not repo or ".." in sub.split("/"):
            bad.append(f"{name or '?'}: a package source needs a package name, a repository and a plain subdirectory")
            continue
        out.append({"name": name, "repo": repo, "subdir": sub, "ref": str(s.get("ref") or "").strip(), "shown": shown})
    return out, bad


def _git(args: list[str], timeout: float = 300) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                          capture_output=True, timeout=timeout, env=env)


def source_tree(src: dict, into: Path) -> tuple[str, str]:
    """The source's files at its ref into `into` (no code of it runs here: `git archive`, or a plain copy of a folder
    without git). (commit or "", problem in words or "")."""
    import shutil
    import tempfile
    repo, ref = src["repo"], src.get("ref") or ""
    clone = None
    try:
        if re.match(r"^(https://|ssh://|git@)", repo):
            clone = Path(tempfile.mkdtemp(prefix="codecop-pkgsrc-"))
            args = ["clone", "--quiet", "--no-tags", "--no-recurse-submodules"]
            if ref and not SHA.match(ref):
                args += ["--depth", "1", "--branch", ref]
            r = _git([*args, repo, str(clone / "r")], 900)
            if r.returncode != 0:
                return "", "could not be cloned: " + (r.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1][:200]
            repo = str(clone / "r")
        d = Path(repo).expanduser()
        if not d.is_dir():
            return "", "not a folder or a git URL"
        top = _git(["-C", str(d), "rev-parse", "--show-toplevel"], 60)
        if top.returncode != 0:     # a folder without git: its files as they are
            keep, _, _ = files(d, {"stage_file_max_kb": 4096, "stage_source_max_kb": 32768})
            for rel in keep:
                (into / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(d / rel, into / rel)
            return "", ""
        sha = _git(["-C", str(d), "rev-parse", "--verify", f"{ref or 'HEAD'}^{{commit}}"], 60)
        if sha.returncode != 0:
            return "", f"has no ref {ref or 'HEAD'}"
        commit = sha.stdout.decode().strip()
        arc = _git(["-C", str(d), "archive", "--format=tar", commit], 600)
        if arc.returncode != 0:
            return commit, "git archive failed"
        with tarfile.open(fileobj=io.BytesIO(arc.stdout)) as tf:
            tf.extractall(into, filter="data")
        return commit, ""
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError) as e:
        return "", f"could not be read ({type(e).__name__})"
    finally:
        if clone is not None:
            shutil.rmtree(clone, ignore_errors=True)


PACK_SCRIPT = (
    "set -e; exec 2>&1; cd '{dir}'; mkdir -p '{out}'; rm -f '{out}'/*.tgz; "
    "if node -e \"const s=require('./package.json').scripts||{{}};process.exit(s.build?0:1)\"; then npm run build; fi; "
    "npm pack --ignore-scripts --pack-destination '{out}' --json > /tmp/pack.json; "
    "node -e \"const j=require('/tmp/pack.json')[0];console.log('@pack '+j.filename+' '+j.version)\"")


def build_source(rt: str, vol: str, src: dict, st: dict, xst: dict, rc: dict, audit=None) -> dict:
    """A package source staged (/cache/w-src<hash>), its dependencies installed (its own lockfile, the same install
    program and .npmrc), then built and packed in a container with no network (its code runs only there). Cached by the
    commit (or the files' hash) and the subdirectory. {ok, name, version, commit, tgz (in the container), why}."""
    import shutil
    import tempfile
    rec = {"name": src["name"], "repo": src["shown"], "subdir": src["subdir"], "ref": src.get("ref") or "", "commit": "",
           "version": "", "ok": False, "why": ""}
    tmp = Path(tempfile.mkdtemp(prefix="codecop-pkgsrc-"))
    try:
        commit, why = source_tree(src, tmp)
        rec["commit"] = commit
        if why:
            return {**rec, "why": why}
        pkg_dir = tmp / src["subdir"] if src["subdir"] else tmp
        if not (pkg_dir / "package.json").is_file():
            return {**rec, "why": f"no package.json in {src['subdir'] or 'the repository root'}"}
        found = lockfile(tmp, src["subdir"])
        base, manager = found if found else (pkg_dir, "")
        keep, total, _ = files(base, st)
        if total > int(st["stage_max_mb"]) << 20:
            return {**rec, "why": f"{total >> 20} MB of files, the stage limit is {st['stage_max_mb']} MB"}
        h = hashlib.sha256(f"{src['name']}|{src['subdir']}|{st['image']}|{commit}".encode())
        if not commit:
            for rel in keep:
                h.update(str(rel).encode() + b"\0" + (base / rel).read_bytes())
        key = "src" + h.hexdigest()[:12]
        rel = str(pkg_dir.resolve().relative_to(base.resolve()))
        idx = _index(vol)
        got = idx.get(key) or {}
        if got.get("state") == "ok":
            return {**rec, "ok": True, "version": got.get("version", ""), "tgz": got["tgz"], "key": key}
        ok, detail = copy(rt, vol, key, base, keep, st)
        if not ok:
            return {**rec, "why": "could not be staged: " + detail[-300:]}
        if manager:
            ok, detail, secs = install(rt, vol, key, manager, st, xst, rc)
            if audit:
                audit({"purpose": "ui-source-install", "package": src["name"], "manager": manager, "exit": 0 if ok else 1,
                       "seconds": secs, "image": st["image"], "mounts": [f"{vol}:/cache"]})
            if not ok:
                miss = N.missing(detail, manager)
                return {**rec, "why": "its dependencies did not install" + (f": {N.words(miss)}" if miss else ""),
                        "missing_packages": miss}
        d = f"/cache/w-{key}" + ("" if rel == "." else f"/{rel}")
        outd = f"/cache/w-{key}/.codecop-pack"
        args = ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", "1000:1000", "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]),
                "--memory", str(st["memory"]), "--memory-swap", str(st["memory"]),
                "--tmpfs", f"/tmp:rw,nosuid,nodev,size={st['tmp_size']},mode=1777", "-e", "HOME=/tmp",
                "-e", "NEXT_TELEMETRY_DISABLED=1", "-v", _vol_arg(rt, vol), *_labels("ui-pack"),
                str(st["image"]), "sh", "-c", PACK_SCRIPT.format(dir=d, out=outd)]
        t = time.monotonic()
        code, out, oom = X._detached(rt, args, f"codecop-ui-pack-{uuid.uuid4().hex[:10]}", float(st["source_build_timeout_s"]))
        text = out.decode("utf-8", "replace")
        if audit:
            audit({"purpose": "ui-pack", "package": src["name"], "exit": code, "seconds": round(time.monotonic() - t, 1),
                   "oom": oom, "network": "none", "image": st["image"], "user": "1000", "mounts": [f"{vol}:/cache"]})
        m = re.search(r"^@pack (\S+\.tgz) (\S*)$", text, re.M)
        if code != 0 or not m:
            return {**rec, "why": "the build or pack failed" + (" (out of memory)" if oom else "") + ": " + text.strip()[-400:]}
        tgz = f"{outd}/{m.group(1)}"
        idx = _index(vol)
        idx[key] = {"state": "ok", "tgz": tgz, "version": m.group(2), "at": time.time()}
        _save_index(vol, idx)
        return {**rec, "ok": True, "version": m.group(2), "tgz": tgz, "key": key}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def place_sources(rt: str, vol: str, key: str, built: list[dict], st: dict) -> tuple[bool, str]:
    """Each packed source package unpacked into /cache/w-<key>/node_modules/<name>, as the install's user (no network)."""
    nm = f"/cache/w-{key}/node_modules"
    for b in built:
        dest = f"{nm}/{b['name']}"
        script = (f"set -e; exec 2>&1; mkdir -p '{nm}'; rm -rf '{dest}'; mkdir -p '{dest}'; "
                  f"tar -xzf '{b['tgz']}' -C '{dest}' --strip-components=1 --no-same-owner --no-same-permissions; "
                  f"chmod -R a+rX '{dest}'; echo placed")
        args = ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", "1000:1000", "--pids-limit", "64", "--memory", "256m", "--tmpfs", "/tmp:rw,size=16m",
                "-v", _vol_arg(rt, vol), *_labels("ui-stage"), str(st["image"]), "sh", "-c", script]
        code, out, _ = X._detached(rt, args, f"codecop-ui-stage-{uuid.uuid4().hex[:10]}", 300)
        if code != 0:
            return False, f"{b['name']}: {out.decode('utf-8', 'replace')[-500:]}"
    return True, ""


def prepare(root: Path, st: dict, app_dir: str = "", audit=None) -> dict:
    """The repository staged and installed: {ok, reason, volume, key, dir (in the container), app (in the container),
    manager, installed (this call ran the install), seconds, detail, left_out}. reason is a REASONS code."""
    rt = X.runtime()
    if not rt:
        return {"ok": False, "reason": "runtime_not_available"}
    if st.get("cache_only"):
        app = root.resolve() / app_dir
        if app.resolve() != app or not app.is_relative_to(root.resolve()):
            return {"ok": False, "reason": "no_lockfile"}
    found = lockfile(root, app_dir)
    if not found:
        return {"ok": False, "reason": "no_lockfile"}
    base, manager = found
    keep, total, left_out = files(base, st)
    if total > int(st["stage_max_mb"]) << 20:
        return {"ok": False, "reason": "too_large", "detail": f"{total >> 20} MB of files, the limit is {st['stage_max_mb']} MB"}
    if st.get("cache_only"):
        pkgs, bad, srcs, rc = [], [], [], {}
    else:
        pkgs, bad = local_packages(st)
        srcs, sbad = package_sources(st)
        bad += sbad
        rc = N.load(st)
    for why in (rc.get("problem"), N.checkout_named(st)):
        if why:
            bad.append(why)
    rewrite, why_not = omit_packages(base, manager, [p["name"] for p in pkgs] + [s["name"] for s in srcs])
    if why_not:
        bad.append(why_not)
        pkgs, srcs = [], []
    meta = rc.get("meta") or {}
    local = {"local_packages": [{k: p[k] for k in ("name", "version")} for p in pkgs], **({"local_not_used": bad} if bad else {}),
             **({"npmrc": {"source": rc["source"], **{k: meta.get(k) for k in ("registry", "scopes", "hosts", "env")}}} if meta else {})}
    # a new .npmrc or package source is a new install directory: an install that failed without it is tried again
    extra = ",".join(sorted(p["name"] for p in pkgs)) + "|" + ",".join(f"{s['name']}={s['repo']}#{s['ref']}:{s['subdir']}" for s in srcs) \
        + "|" + json.dumps({k: meta.get(k) for k in ("registry", "scopes", "hosts")}, sort_keys=True)
    key = lock_key(base, manager, st, keep, extra if srcs or meta else ",".join(sorted(p["name"] for p in pkgs)))
    vol = volume_of(root, st)
    rel_app = str((Path(root).resolve() / app_dir).resolve().relative_to(base)) if app_dir else "."
    out = {"volume": vol, "key": key, "dir": f"/cache/w-{key}", "app": f"/cache/w-{key}/{rel_app}".rstrip("/."),
           "manager": manager, "installed": False, "left_out": left_out[:20], "files": len(keep), "bytes": total, **local}
    if rel_app == ".":
        out["app"] = f"/cache/w-{key}"
    if st.get("cache_only") and ((_index(vol).get(key) or {}).get("state") != "ok"
                                 or _sh([rt, "image", "inspect", st["image"]], 60).returncode):
        return {"ok": False, "reason": "dependencies_not_cached"}
    if _sh([rt, "volume", "inspect", vol], 60).returncode != 0:
        if st.get("cache_only"):
            return {"ok": False, "reason": "dependencies_not_cached"}
        # a new (or removed) volume: nothing staged in it
        _sh([rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox", vol], 60)
        _save_index(vol, {})
    xst = X.policy(Path(root))["settings"]
    t = time.monotonic()
    src_hash = hashlib.sha256(b"".join(str(r).encode() + b"\0" + str((base / r).stat().st_mtime_ns).encode() + b"\0"
                                       + str((base / r).stat().st_size).encode() for r in keep)).hexdigest()[:16]
    idx = _index(vol)
    got = idx.get(key) or {}
    if got.get("src") != src_hash:
        ok, detail = copy(rt, vol, key, base, keep, st, rewrite)
        if not ok:
            return {**out, "ok": False, "reason": "stage_failed", "detail": detail}
        got = {**got, "src": src_hash}
        idx[key] = got
        _save_index(vol, idx)
    if got.get("state") != "ok":
        if st.get("cache_only"):
            return {"ok": False, "reason": "dependencies_not_cached"}
        ok, detail, secs = install(rt, vol, key, manager, st, xst, rc)
        if audit:
            audit({"purpose": "ui-install", "manager": manager, "exit": 0 if ok else 1, "seconds": secs, "image": st["image"],
                   "network": os.environ.get("CODECOP_EXEC_INSTALL_NETWORK") or "default", "mounts": [f"{vol}:/cache"],
                   "npmrc": rc.get("source") or "none"})
        idx = _index(vol)
        idx[key] = {**(idx.get(key) or got), "state": "ok" if ok else "failed", "at": time.time(), "seconds": secs}
        _save_index(vol, idx)
        out["installed"] = True
        if not ok:
            miss = N.missing(detail, manager)
            return {**out, "ok": False, "reason": "install_failed", "detail": detail, "seconds": round(time.monotonic() - t, 1),
                    **({"missing_packages": miss} if miss else {})}
    if srcs:        # built once per commit; unpacked into node_modules after each install
        built = [build_source(rt, vol, sx, st, xst, rc, audit) for sx in srcs]
        out["package_sources"] = [{k: b.get(k) for k in ("name", "repo", "subdir", "ref", "commit", "version", "ok", "why")} for b in built]
        good = [b for b in built if b["ok"]]
        sh = ",".join(b["key"] for b in good)
        idx = _index(vol)
        if good and (out["installed"] or (idx.get(key) or {}).get("sources") != sh):
            ok, detail = place_sources(rt, vol, key, good, st)
            if not ok:
                return {**out, "ok": False, "reason": "stage_failed", "detail": detail, "seconds": round(time.monotonic() - t, 1)}
            idx[key] = {**(idx.get(key) or {}), "sources": sh}
            _save_index(vol, idx)
    if pkgs:        # after the install (it empties node_modules); again when a folder changed
        lh = hashlib.sha256(json.dumps([[p["path"], [[str(r), (Path(p["path"]) / r).stat().st_mtime_ns, (Path(p["path"]) / r).stat().st_size]
                                                      for r in package_files(Path(p["path"]))]] for p in pkgs]).encode()).hexdigest()[:16]
        idx = _index(vol)
        if out["installed"] or (idx.get(key) or {}).get("local") != lh:
            ok, detail = copy_packages(rt, vol, key, pkgs, st)
            if not ok:
                return {**out, "ok": False, "reason": "stage_failed", "detail": detail, "seconds": round(time.monotonic() - t, 1)}
            idx[key] = {**(idx.get(key) or {}), "local": lh}
            _save_index(vol, idx)
    return {**out, "ok": True, "reason": "", "seconds": round(time.monotonic() - t, 1)}


def setup_key(st: dict) -> str:
    """What decides whether an install can succeed besides the repository's files: the .npmrc's hosts and scopes (never
    its content) and the package sources. A stored "cannot install" profile with another key is built again."""
    meta = N.load(st).get("meta") or {}
    srcs, _ = package_sources(st)
    pk, _ = local_packages(st)
    return hashlib.sha256(json.dumps([{k: meta.get(k) for k in ("registry", "scopes", "hosts")},
                                      [[s["name"], s["repo"], s["subdir"], s["ref"]] for s in srcs],
                                      sorted(p["name"] for p in pk)], sort_keys=True).encode()).hexdigest()[:12]
