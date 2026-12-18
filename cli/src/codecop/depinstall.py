"""Common container limits and audit for Python and Go project downloads."""
import os
import subprocess
from pathlib import Path
import time
import uuid

from . import depvolume, exec as X


def install(ex, volume, image, command, env, manager, **metadata):
    st, rt = ex.st, X.runtime()
    if not rt or not X.allows(ex.level, "function"):
        raise ValueError("Package installation requires Docker or Podman and functions execution")
    net = os.environ.get("CODECOP_EXEC_INSTALL_NETWORK")
    args = (["--network", net] if net else []) + [
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]), "--memory", str(st["memory"]),
        "--tmpfs", f"/tmp:rw,nosuid,nodev,size={int(st['install_max_mb'])}m", "-e", "HOME=/tmp",
        "-v", f"{volume}:/cache" + (":z" if rt == "podman" else ""), *X._labels("exec-install", install=True)]
    if st.get("runtime"):
        args += ["--runtime", str(st["runtime"])]
    for var in env:
        args.extend(["-e", var])
    exists, generation = (False, "") if X._hosted() else depvolume.inspect(rt, volume, X._sh)
    if depvolume.ready(volume, generation):
        ex._audit({"purpose": "exec-install", "manager": manager, "cached": True, "exit": 0, **metadata,
                   "seconds": 0, "image": image, "network": "none", "mounts": []})
        return 0, b"cached", False
    if not st["install"]:
        raise ValueError("Dependency installation disabled by exec.install")
    if not exists:
        X._sh(depvolume.create_args(rt, volume), 60)
        if not X._hosted():
            _, generation = depvolume.inspect(rt, volume, X._sh)
    t = time.monotonic()
    rc, output, oom = X._detached(rt, [*args, image, *command], "codecop-deps-" + uuid.uuid4().hex[:12],
                                  float(st["install_timeout_s"]), env=env)
    if rc == 0:
        depvolume.remember(volume, generation)
    cached = rc == 0 and output.strip().splitlines()[-1:] == [b"cached"]
    ex.summary["installs"] += int(not cached)
    ex._audit({"purpose": "exec-install", "manager": manager, "cached": cached, "exit": rc, **metadata,
               "seconds": round(time.monotonic() - t, 1), "image": image, "network": net or "default",
               "mounts": [volume + ":/cache"]})
    return rc, output, oom


def prepare(ex, lang, package_base, dev, ran, log, *, review_runner=None):
    """Resolve once per manifest and scan, after the execution level and budget gates."""
    from .generalpackage import _DEPENDENCIES
    if not ex.st["install"] and not review_runner:
        ran["dependency_problem"] = "Dependency installation disabled by exec.install"
        return "", ""
    try:
        base = ex.root
        rel = Path(package_base)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("Package must be inside the repository")
        for part in rel.parts:
            base /= part
            if base.is_symlink():
                raise ValueError("Package directory cannot be a symbolic link")
        manager = _DEPENDENCIES[lang]
        ran["dependency_profile"] = "development" if dev else "runtime"
        if review_runner and lang == "node" and not dev and manager.runtime_empty(base):
            return "", ""
        key = (base, lang, manager.identity(base), dev, review_runner)
        with ex._package_lock:
            if key not in ex._packages:
                if log:
                    log(f"Preparing {lang} {'development' if dev else 'runtime'} dependencies")
                kwargs = {} if lang == "go" else {"dev": dev}
                if review_runner == "pytest":
                    kwargs["with_pytest"] = True
                ex._packages[key] = manager.prepare(ex, base, **kwargs)
            volume, subdir = ex._packages[key]
        if subdir:
            ran["dependencies"] = subdir
        return volume, subdir
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        problem = str(error) if type(error) is ValueError else "Check the container runtime and dependency manifests"
        ran["dependency_problem"] = problem[:200]
        if log:
            log(f"{problem[:200]}. Trying the package offline")
        return "", ""
