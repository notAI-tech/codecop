"""The worker's own Docker calls (the docker or podman CLI as a subprocess), and the labels everything carries.

Every container, network and volume the runner creates carries `codecop=1`, `codecop.runner=<id>`, and for a job's
objects `codecop.job=<id>` and `codecop.org=<id>`. Cleanup only ever removes objects selected by those labels: the host may
run unrelated services, and nothing without the label is touched.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
import tarfile
from dataclasses import dataclass

from . import formerly

log = logging.getLogger("codecop_runner.docker")

LABEL = "codecop"
RUNNER_LABEL = "codecop.runner"
JOB_LABEL = "codecop.job"
ORG_LABEL = "codecop.org"
ROLE_LABEL = "codecop.role"         # gateway, fetch, scan, pull, sandbox, network, src, out, state, probe
REPO_LABEL = "codecop.repo"


class DockerError(RuntimeError):
    pass


@dataclass
class Docker:
    bin: str = "docker"

    def run(self, *args: str, input: str | bytes | None = None, check: bool = True, timeout: float | None = 600,
            text: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.bin, *args]
        try:
            proc = subprocess.run(cmd, input=input, capture_output=True, text=text, timeout=timeout)
        except subprocess.TimeoutExpired:
            # a daemon that does not answer (heavy disk I/O can do that): a failed call, not a crash
            log.warning("%s %s did not answer within %ss", self.bin, " ".join(args[:2]), timeout)
            if check:
                raise DockerError(f"{self.bin} {args[0]}: no answer within {timeout}s") from None
            return subprocess.CompletedProcess(cmd, 124, "" if text else b"", "timeout" if text else b"timeout")
        if check and proc.returncode != 0:
            err = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
            raise DockerError(f"{self.bin} {args[0]} {args[1] if len(args) > 1 else ''}: {err.strip()[:400]}")
        return proc

    def ok(self, *args: str, timeout: float | None = 120) -> bool:
        try:
            return self.run(*args, check=False, timeout=timeout).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    # ---- objects ------------------------------------------------------------------------------------------
    def network_create(self, name: str, labels: dict[str, str], internal: bool = True) -> None:
        old = self.inspect(name, "network")
        if old is not None:
            # left by a run of the same job that was killed: ours only when it carries the same job label
            if formerly.with_new_labels(old.get("Labels") or {}).get(JOB_LABEL) != labels.get(JOB_LABEL):
                raise DockerError(f"network {name} exists and is not this job's")
            for c in (old.get("Containers") or {}).values():
                self.ok("network", "disconnect", "-f", name, c.get("Name", ""))
            self.run("network", "rm", name)
        args = ["network", "create", "--driver", "bridge"]
        if internal:
            args.append("--internal")
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        # no inter-container traffic beyond the members of this network is possible anyway; masquerade is off for
        # internal networks by docker itself
        self.run(*args, name)

    def volume_create(self, name: str, labels: dict[str, str]) -> None:
        args = ["volume", "create"]
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        self.run(*args, name)

    def exists(self, kind: str, name: str) -> bool:
        return self.ok(kind, "inspect", name)

    def inspect(self, name: str, kind: str = "container") -> dict | None:
        proc = self.run(kind, "inspect", name, check=False)
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "[]")
        return data[0] if data else None

    def labelled(self, kind: str, labels: dict[str, str]) -> list[str]:
        """Names (containers, networks, volumes) carrying ALL the given labels, or all of them under their names from
        before the rename (formerly.old_labels): objects a runner made before it was upgraded are still found."""
        names = self._labelled(kind, labels)
        old = formerly.old_labels(labels)
        if old is not None:
            names += [n for n in self._labelled(kind, old) if n not in names]
        return names

    def _labelled(self, kind: str, labels: dict[str, str]) -> list[str]:
        filters = []
        for k, v in labels.items():
            filters += ["--filter", f"label={k}={v}" if v else f"label={k}"]
        if kind == "container":
            out = self.run("ps", "-a", *filters, "--format", "{{.Names}}", check=False).stdout
        elif kind == "network":
            out = self.run("network", "ls", *filters, "--format", "{{.Name}}", check=False).stdout
        else:
            out = self.run("volume", "ls", *filters, "--format", "{{.Name}}", check=False).stdout
        return [x for x in out.split() if x]

    def labels_of(self, kind: str, name: str) -> dict[str, str]:
        """An object's labels; one labelled before the rename also shows them under the new names."""
        info = self.inspect(name, kind) or {}
        if kind == "container":
            return formerly.with_new_labels((info.get("Config") or {}).get("Labels") or {})
        return formerly.with_new_labels(info.get("Labels") or {})

    def remove_labelled(self, labels: dict[str, str], *, keep_roles: tuple[str, ...] = ()) -> dict[str, list[str]]:
        """Remove every container, then network, then volume carrying all of `labels` (and `codecop=1`). Objects whose
        codecop.role is in keep_roles stay (a repository's state volume)."""
        sel = {LABEL: "1", **labels}
        removed: dict[str, list[str]] = {"containers": [], "networks": [], "volumes": []}
        for name in self.labelled("container", sel):
            if self.labels_of("container", name).get(ROLE_LABEL) in keep_roles:
                continue
            if self.ok("rm", "-f", "-v", name, timeout=120):
                removed["containers"].append(name)
        for name in self.labelled("network", sel):
            if not self.ok("network", "rm", name):
                # something is still attached (a container that was being removed, or one without our labels that
                # joined it): detach it from this network only, then try again
                info = self.inspect(name, "network") or {}
                for c in (info.get("Containers") or {}).values():
                    self.ok("network", "disconnect", "-f", name, c.get("Name", ""))
                if not self.ok("network", "rm", name):
                    continue
            removed["networks"].append(name)
        for name in self.labelled("volume", sel):
            if self.labels_of("volume", name).get(ROLE_LABEL) in keep_roles:
                continue
            if self.ok("volume", "rm", "-f", name):
                removed["volumes"].append(name)
        return removed

    def data_device(self) -> str:
        """The block device holding Docker's data root (/var/lib/docker), for per-device I/O caps; "" when unknown
        (the worker runs where the host's devices are not visible)."""
        import os
        root = self.run("info", "--format", "{{.DockerRootDir}}", check=False).stdout.strip() or "/var/lib/docker"
        path = root
        while path and not os.path.exists(path):
            path = os.path.dirname(path)
        try:
            dev = os.stat(path or "/").st_dev
            major, minor = os.major(dev), os.minor(dev)
            with open(f"/sys/dev/block/{major}:{minor}/uevent") as fh:
                name = next((ln.split("=", 1)[1].strip() for ln in fh if ln.startswith("DEVNAME=")), "")
        except OSError:
            return ""
        return f"/dev/{name}" if name and os.path.exists(f"/dev/{name}") else ""

    def io_weight_supported(self, image: str) -> bool:
        """Whether this host accepts --blkio-weight (cgroup v2 needs the BFQ scheduler; otherwise docker refuses)."""
        return self.ok("run", "--rm", "--network", "none", "--label", f"{LABEL}=1", "--label", f"{ROLE_LABEL}=probe",
                       "--blkio-weight", "100", "--cpus", "0.2", "--memory", "64m", image, "true", timeout=120)

    def copy_out(self, container: str, path: str, *, max_bytes: int = 512 * 2**20) -> dict[str, bytes]:
        """Files under `path` in a container (running or stopped), read through the archive API: nothing runs in
        the container. {relative path: bytes}. Regular files only; links are not followed."""
        proc = self.run("cp", f"{container}:{path}", "-", check=False, text=False, timeout=300)
        if proc.returncode != 0:
            return {}
        out: dict[str, bytes] = {}
        total = 0
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tar:
            for m in tar.getmembers():
                if not m.isfile():
                    continue
                total += m.size
                if total > max_bytes:
                    break
                fh = tar.extractfile(m)
                if fh is not None:
                    name = m.name.split("/", 1)[1] if "/" in m.name else m.name
                    out[name] = fh.read()
        return out

    def read_file(self, container: str, path: str) -> bytes | None:
        files = self.copy_out(container, path)
        return next(iter(files.values()), None) if files else None
