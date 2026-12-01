"""The isolation contract for running builder code: a pure slice or an agent-written driver.

  - a container (the sandbox runtime CodeCop already uses: engines/base.find_runtime), labelled `codecop=1`,
    `codecop.role=sandbox` and `codecop.isolated=1` (the hosted runner's Docker filter forces no network for it), removed after the run;
  - no network (`--network none`; the hosted runner's Docker filter forces `none` for this role);
  - the repository is never mounted: the only input is the copied program (the slice or the driver), handed in as
    environment chunks of a gzip'd tar, so no host path is mounted at all (the hosted runner's filter refuses host paths);
  - env files are never present: the input is built from an explicit file list that refuses any `.env*` / `envs/` path;
  - read-only root file system, no capabilities, no new privileges, pid/CPU/memory caps; the working directory is a
    scratch tmpfs `/work`, and every tool's cache and temp directory points inside it;
  - every side effect is logged: the run is traced with strace (`%network`, `%file`, `%process`), and the trace is
    reduced to an audit record: network calls, writes outside the scratch directory, programs started. A run whose audit
    shows a network call or a write outside the scratch directory is refused: its output is not used.

Each run appends one line to `families_audit.jsonl` in the out dir.
"""

from __future__ import annotations

import base64
import io
import json
import re
import subprocess
import tarfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

AUDIT_FILE = "families_audit.jsonl"
SCRATCH = "/work"
DEFAULTS = {
    "cpus": "2",
    "memory": "2g",
    "pids": 512,
    "timeout_s": 600,
    "scratch_size": "2g",
    "env_chunk": 100_000,          # bytes of base64 per environment variable (the kernel's limit per string is 128 KiB)
    "max_input_bytes": 8_000_000,
    "max_output_bytes": 32_000_000,
    "images": {"go": "codecop-isolated-go:1", "python": "codecop-isolated-python:1"},
}
ENV_FILE = re.compile(r"(^|/)\.env|(^|/)envs?/|\.pem$|\.key$|(^|/)\.git/")
# what may be written without counting as a side effect outside the scratch directory
WRITE_OK = re.compile(r"^(/work(/|$)|/dev/(null|stdout|stderr|tty|pts/)|pipe:|socket:|/proc/self/)")
WRITE_FLAGS = re.compile(r"O_WRONLY|O_RDWR|O_CREAT|O_TRUNC|O_APPEND")
NET_CALLS = ("connect", "sendto", "sendmsg", "bind", "listen", "accept", "accept4")


class IsolationError(RuntimeError):
    pass


def pack(files: dict[str, bytes | str]) -> bytes:
    """A gzip'd tar of the program's files. Refuses env files and paths that leave the directory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in sorted(files.items()):
            if name.startswith("/") or ".." in Path(name).parts or ENV_FILE.search(name):
                raise IsolationError(f"refused input path {name!r}")
            raw = data.encode() if isinstance(data, str) else data
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            info.mtime = 0
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def parse_trace(text: str) -> dict:
    """The audit record of an strace -f log: network calls, writes outside the scratch directory, programs run."""
    net, writes, tried, execs, files_read = [], [], [], [], 0
    for line in text.splitlines():
        m = re.match(r"^(?:\[pid\s+\d+\]\s+|\d+\s+)?(\w+)\((.*)$", line.strip())
        if not m:
            continue
        call, rest = m.group(1), m.group(2)
        if call in NET_CALLS or (call == "socket" and not re.search(r"AF_UNIX|AF_LOCAL", rest)):
            if call == "socket" and "= -1" in rest:
                net.append(line[:200])
            elif call != "socket" or "= -1" not in rest:
                net.append(line[:200])
        elif call in ("openat", "open", "creat"):
            pm = re.search(r'"([^"]*)"', rest)
            path = pm.group(1) if pm else ""
            if call == "creat" or WRITE_FLAGS.search(rest):
                if not WRITE_OK.match(path) and path.startswith("/"):
                    (writes if "= -1" not in rest else tried).append(line[:200])
            else:
                files_read += 1
        elif call in ("mkdir", "mkdirat", "unlink", "unlinkat", "rename", "renameat", "renameat2", "rmdir", "symlink",
                      "symlinkat", "link", "linkat", "chmod", "fchmodat", "truncate"):
            paths = re.findall(r'"([^"]*)"', rest)
            if any(p.startswith("/") and not WRITE_OK.match(p) for p in paths):
                (writes if "= -1" not in rest else tried).append(line[:200])
        elif call == "execve":
            pm = re.search(r'"([^"]*)"', rest)
            if pm and "= -1" not in rest:
                execs.append(pm.group(1))
    return {"network_calls": len(net), "network_examples": net[:5], "writes_outside_scratch": len(writes),
            "write_examples": writes[:5], "write_attempts_outside_scratch": len(tried), "write_attempt_examples": tried[:5], "programs": sorted(set(execs))[:40], "files_opened_for_read": files_read}


def run(files: dict[str, bytes | str], script: str, *, image: str, out_dir: Path | None, purpose: str, ref: str = "",
        settings: dict | None = None, env: dict | None = None, runtime: str | None = None) -> dict:
    """Run `script` (sh) in /work/in with the files there, isolated and traced. Returns {exit, stdout, stderr, audit,
    accepted, seconds}. `accepted` is False when the audit found a network call or a write outside the scratch
    directory, or when the trace could not be read: the output is then not to be used."""
    from ..engines.base import find_runtime
    cfg = {**DEFAULTS, **(settings or {})}
    rt = runtime or find_runtime()
    blob = pack(files)
    if len(blob) > int(cfg["max_input_bytes"]):
        raise IsolationError(f"input of {len(blob)} bytes is over the max_input_bytes setting")
    b64 = base64.b64encode(blob).decode()
    n = int(cfg["env_chunk"])
    chunks = [b64[i:i + n] for i in range(0, len(b64), n)] or [""]
    name = f"codecop-iso-{uuid.uuid4().hex[:10]}"
    inner_env = {"HOME": SCRATCH, "TMPDIR": f"{SCRATCH}/tmp", "GOCACHE": f"{SCRATCH}/.gocache", "GOTMPDIR": f"{SCRATCH}/tmp",
                 "GOPATH": f"{SCRATCH}/.gopath", "GOFLAGS": "-mod=mod", "GOPROXY": "off", "GOTOOLCHAIN": "local",
                 "GOTELEMETRY": "off", "CGO_ENABLED": "0", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    unpack = ("set -e; mkdir -p /work/in /work/tmp /work/.audit; "
              + "printf '%s' " + " ".join(f'"$CODECOP_IN_{i}"' for i in range(len(chunks)))
              + " | base64 -d | tar -xz -C /work/in; "
              + " ".join(f"unset CODECOP_IN_{i};" for i in range(len(chunks))) + " cd /work/in; ")
    traced = ("set +e; if command -v strace >/dev/null 2>&1; then "
              "strace -f -qq -s 200 -e trace=%network,%file,%process -o /work/.audit/trace sh -c \"$CODECOP_SCRIPT\"; rc=$?; "
              "else echo CODECOP_NO_TRACE >&2; sh -c \"$CODECOP_SCRIPT\"; rc=$?; fi; "
              "echo; echo '@@CODECOP_TRACE@@'; cat /work/.audit/trace 2>/dev/null | tail -c 20000000; exit $rc")
    # detached, then wait and logs: the calls the hosted runner's Docker filter allows (it has no attach route)
    args = [rt, "run", "-d", "--name", name, "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", str(cfg["pids"]), "--cpus", str(cfg["cpus"]),
            "--memory", str(cfg["memory"]), "--tmpfs", f"{SCRATCH}:rw,exec,nosuid,nodev,size={cfg['scratch_size']}",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m", "-w", SCRATCH,
            "--label", "codecop=1", "--label", "codecop.role=sandbox", "--label", "codecop.isolated=1", "--label", f"codecop.purpose={purpose}"]
    for k, v in inner_env.items():
        args += ["-e", f"{k}={v}"]
    for i, c in enumerate(chunks):
        args += ["-e", f"CODECOP_IN_{i}={c}"]
    args += ["-e", f"CODECOP_SCRIPT={script}", image, "sh", "-c", unpack + traced]
    began = time.monotonic()
    try:
        started = subprocess.run(args, capture_output=True, timeout=120)
        if started.returncode != 0:
            rc, out, err = started.returncode, b"", started.stderr
        else:
            waited = subprocess.run([rt, "wait", name], capture_output=True, timeout=int(cfg["timeout_s"]))
            rc = int((waited.stdout or b"1").split()[-1]) if waited.returncode == 0 else 125
            logs = subprocess.run([rt, "logs", name], capture_output=True, timeout=300)
            out, err = logs.stdout, logs.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, b"", b"timeout"
    finally:
        subprocess.run([rt, "rm", "-f", name], capture_output=True, timeout=120)
    seconds = round(time.monotonic() - began, 1)
    out = out[: int(cfg["max_output_bytes"])].decode("utf-8", "replace")
    err = err.decode("utf-8", "replace")
    stdout, _, trace = out.rpartition("\n@@CODECOP_TRACE@@\n") if "@@CODECOP_TRACE@@" in out else (out, "", "")
    traced_ok = "CODECOP_NO_TRACE" not in err and bool(trace.strip())
    audit = parse_trace(trace) if traced_ok else {"network_calls": None, "writes_outside_scratch": None}
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "purpose": purpose, "ref": ref, "image": image,
              "container": name, "network": "none", "repository_mounted": False, "mounts": [], "read_only_root": True,
              "input_files": sorted(files), "input_bytes": len(blob), "scratch": SCRATCH, "exit": rc, "seconds": seconds,
              "traced": traced_ok, **audit}
    record["accepted"] = traced_ok and audit["network_calls"] == 0 and audit["writes_outside_scratch"] == 0 \
        and audit.get("write_attempts_outside_scratch") == 0
    if out_dir is not None:
        with open(Path(out_dir) / AUDIT_FILE, "a") as fh:
            fh.write(json.dumps(record) + "\n")
    return {"exit": rc, "stdout": stdout, "stderr": err[-4000:], "audit": record, "accepted": record["accepted"], "seconds": seconds}
