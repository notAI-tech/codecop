"""`codecop-runner doctor`: can this host run jobs, safely?

Docker reachable; the job and runner images present; an --internal network really has no way out (a probe container
from the job image tries to reach a public address, the cloud metadata address and the console: each must fail);
disk and memory against the budgets; the console reachable and its clock close to ours.
"""

from __future__ import annotations

import os
import secrets
import shutil
import time
from email.utils import parsedate_to_datetime

from . import docker as dk
from .config import Config

GIB = 2**30

PROBE = r"""
import socket, sys
targets = [("1.1.1.1", 443), ("8.8.8.8", 53), ("169.254.169.254", 80)] + [(h, int(p)) for h, p in (a.rsplit(":", 1) for a in sys.argv[1:])]
leaks = []
for host, port in targets:
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect((host, port)); leaks.append(f"{host}:{port}")
    except OSError:
        pass
    finally:
        s.close()
try:
    socket.getaddrinfo("example.com", 443); leaks.append("dns:example.com")
except OSError:
    pass
print("LEAKS " + ",".join(leaks) if leaks else "NO-EGRESS")
"""


def check(name: str, ok: bool, detail: str, results: list) -> None:
    results.append((name, ok, detail))
    print(f"{'ok  ' if ok else 'FAIL'}  {name}: {detail}", flush=True)


def run_doctor(cfg: Config) -> int:
    results: list = []
    d = dk.Docker(cfg.docker_bin)
    try:
        ver = d.run("version", "--format", "{{.Server.Version}}", check=False, timeout=30)
        check("docker", ver.returncode == 0, ver.stdout.strip() or ver.stderr.strip()[:200], results)
    except (OSError, Exception) as e:      # noqa: BLE001
        check("docker", False, str(e)[:200], results)
        return 1
    for label, image in (("job image", cfg.job_image), ("runner image", cfg.runner_image)):
        present = d.ok("image", "inspect", image)
        check(label, present, f"{image} {'present' if present else 'missing: build it or set job_image/runner_image'}", results)
    gvisor = "runsc" in (d.run("info", "--format", "{{json .Runtimes}}", check=False).stdout or "")
    check("sandbox runtime", cfg.sandbox_runtime != "runsc" or gvisor,
          f"{cfg.sandbox_runtime}{' (gVisor available)' if gvisor else ''}", results)

    # egress: an --internal network, a probe container from the job image, unprivileged like a phase container
    if d.ok("image", "inspect", cfg.job_image):
        net = f"codecop-doctor-{secrets.token_hex(4)}"
        labels = {dk.LABEL: "1", dk.ROLE_LABEL: "probe", dk.RUNNER_LABEL: cfg.runner_id or "doctor"}
        try:
            d.network_create(net, labels, internal=True)
            extra = []
            if cfg.server:
                from urllib.parse import urlsplit
                u = urlsplit(cfg.server)
                extra.append(f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}")
            args = ["run", "--rm", "--network", net, "--user", "10001:10001", "--read-only", "--cap-drop", "ALL",
                    "--cpus", "0.5", "--memory", "256m", "--pids-limit", "64",
                    "--security-opt", "no-new-privileges"]
            for k, v in labels.items():
                args += ["--label", f"{k}={v}"]
            out = d.run(*args, cfg.job_image, "python3", "-I", "-c", PROBE, *extra, check=False, timeout=120)
            text = (out.stdout or out.stderr).strip()
            check("internal network egress blocked", "NO-EGRESS" in text, text[:200], results)
        finally:
            d.run("network", "rm", net, check=False)

    # other runner installs on this host: fine (each removes only its own objects), but worth knowing
    mine = cfg.runner_key
    others = set()
    for kind in ("container", "volume"):
        out = "\n".join(d.labels_of(kind, v).get(dk.RUNNER_LABEL, "")
                        for v in d.labelled(kind, {dk.RUNNER_LABEL: ""})[:200])
        others.update(x.strip() for x in out.split() if x.strip() and x.strip() != mine)
    legacy = sorted(o for o in others if "." not in o and o not in ("local", "doctor"))
    check("other runners on this host", not legacy,
          (f"{len(others)} other runner identities ({', '.join(sorted(others)[:5])})" if others else "none")
          + (f"; {', '.join(legacy)} use a bare database id (an older runner): it may remove other runners' objects"
             if legacy else ""), results)

    # capacity
    work = cfg.work_path
    work.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(work).free
    root = d.run("info", "--format", "{{.DockerRootDir}}", check=False).stdout.strip()
    check("disk", free >= cfg.disk_budget_gb * GIB * 0.25,
          f"{free / GIB:.0f} GB free at {work} (budget {cfg.disk_budget_gb:g} GB; docker root {root or '?'})", results)
    try:
        mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        mem = 0
    cpus = os.cpu_count() or 0
    check("memory", not mem or cfg.memory_budget_gb * GIB <= mem * 0.9,
          f"budget {cfg.memory_budget_gb:g} GB of {mem / GIB:.0f} GB", results)
    check("cpu", not cpus or cfg.cpu_budget <= cpus, f"budget {cfg.cpu_budget:g} of {cpus} cores, {cfg.max_jobs} jobs at once", results)

    if cfg.server:
        import httpx
        try:
            t0 = time.time()
            r = httpx.get(cfg.server.rstrip("/") + "/healthz", timeout=10)
            skew = 0.0
            if r.headers.get("date"):
                skew = parsedate_to_datetime(r.headers["date"]).timestamp() - (t0 + time.time()) / 2
            check("console", r.status_code < 500, f"{cfg.server} answered {r.status_code}", results)
            check("clock", abs(skew) < 30, f"skew {skew:+.1f} s", results)
        except httpx.HTTPError as e:
            check("console", False, f"{cfg.server}: {type(e).__name__}", results)
    else:
        check("console", True, "none configured (local mode only)", results)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed")
    return 1 if failed else 0
