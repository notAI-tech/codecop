"""Install one consistent set of project wheels, separately from execution."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from pathlib import Path

from . import exec as X, pythondeps
from .depinstall import install
from .depvolume import package_name

# Matched literally by the hosted Docker filter. No checkout, requirements files, build
# backends or pip options from the project. Re-parse even on a compromised CLI.
WHEEL_SCRIPT = r"""
import base64,json,os,subprocess,sys,tempfile,zlib
from pip._vendor.packaging.requirements import Requirement
target,index,data=sys.argv[1:]
if os.path.isdir(target):
    print("cached")
    sys.exit(0)
raw=zlib.decompressobj().decompress(base64.b64decode(data,validate=True),1048577)
if len(raw)>1048576: sys.exit(2)
args=[]
constraints=[]
for value in json.loads(raw):
    s=value.removeprefix("-c ")
    req=Requirement(s)
    if req.url or not s.startswith(req.name) or any(c in s for c in "\r\n\\$#") or " --" in s:
        sys.exit(2)
    (args if s==value else constraints).append(str(req))
if not args: sys.exit(2)
with tempfile.TemporaryDirectory(dir="/cache") as tmp:
    dest=tmp+"/site"
    if constraints:
        with open("/tmp/constraints.txt","w") as f: f.write("\n".join(constraints))
        args.extend(["-c","/tmp/constraints.txt"])
    env=dict(os.environ,PIP_INDEX_URL=os.environ.get("CODECOP_PIP_INDEX",index))
    result=subprocess.run([sys.executable,"-I","-m","pip","install","--only-binary=:all:",
        "--no-input","--no-cache-dir","--disable-pip-version-check","--target",dest,*args],
        env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    if result.returncode:
        err=result.stderr.lower()
        print("auth" if b"401" in err or b"403" in err else "conflict" if b"resolutionimpossible" in err else "unavailable")
        sys.exit(1)
    os.makedirs(dest,exist_ok=True)
    os.chmod(dest,0o755)
    try: os.rename(dest,target)
    except OSError:
        if not os.path.isdir(target): raise
"""


def identity(base: Path) -> str:
    h = hashlib.sha256(WHEEL_SCRIPT.encode())
    for name in sorted(pythondeps.manifests(base)):
        h.update(name.encode() + b"\0" + hashlib.sha256((base / name).read_bytes()).digest())
    return h.hexdigest()


def command(key, specs):
    raw = json.dumps(specs).encode()
    payload = base64.b64encode(zlib.compress(raw)).decode()
    if len(raw) > 1 << 20 or len(payload) > 120000:
        raise ValueError("Python dependency list exceeds the installer limit")
    return ["python", "-I", "-c", WHEEL_SCRIPT, "/cache/" + key, "https://pypi.org/simple", payload]


def _install(ex, specs, digest, *, dev_base=None):
    st = ex.st
    index = str(st["index_url"])
    if not index.startswith("https://"):
        raise ValueError("Configure an HTTPS Python index in your CodeCop settings")
    key = "wheels-" + hashlib.sha256(json.dumps([specs, digest, st["image"], index]).encode()).hexdigest()[:32]
    volume = package_name(f"{st['cache_volume']}-{key}")
    cmd = command(key, specs)
    if X._hosted():
        cmd[-2] = index
    env = {}
    if not X._hosted():
        env["CODECOP_PIP_INDEX"] = index
    rc, out, oom = install(ex, volume, st["image"], cmd, env, "pip", requirements=len(specs))
    if rc:
        reason = ("increase install memory" if oom else "increase install_timeout_s" if rc == 124 else
                  "check index credentials" if out.strip() == b"auth" else
                  "check conflicting version constraints" if out.strip() == b"conflict" else
                  "check index access and wheel availability for the sandbox Python version")
        if dev_base and not oom and rc == 1 and out.strip() in (b"conflict", b"unavailable"):
            retry = pythondeps.wheel_fallback(dev_base, specs)
            if retry != specs and any(not s.startswith("-c ") for s in retry):
                ex._audit({"purpose": "exec-install-retry", "manager": "pip",
                           "source_only_dev_roots_skipped": len(specs) - len(retry)})
                return _install(ex, retry, digest)
        raise ValueError("Python wheel installation failed, " + reason)
    return volume, key


def prepare(ex, base: Path, *, dev=False, with_pytest=False):
    specs = pythondeps.resolve(base, dev=dev)
    if with_pytest and not any(re.match(r"pytest(?![\w.-])", spec, re.I) for spec in specs):
        specs = sorted([*specs, "pytest"])
    if not specs:
        return "", ""
    return _install(ex, specs, identity(base), dev_base=base if dev else None)
