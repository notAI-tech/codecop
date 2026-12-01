"""The Docker Engine API filter: the only Docker the scan container can reach (DOCKER_HOST=tcp://gateway:2375).

Default deny. The CodeCop CLI in the scan container starts its sandbox database as a sibling container on the host's
daemon; this filter lets it do exactly that and nothing else:

- reads: /_ping, /version, /info, /images/{name}/json, and container and volume list/inspect/logs/stats, the lists
  narrowed to objects labelled codecop.job=<this job>, single objects refused unless they carry that label;
- POST /images/create: only images in the job's sandbox_allow list;
- POST /containers/create: the body is rewritten, not trusted (labels, network, no ports, no privilege, no host
  paths, the job's CPU, memory and pids limits, the runner's sandbox runtime);
- start/stop/restart/kill/wait/exec/delete of this job's containers, exec start/resize/inspect of their execs (the
  hijacked stream is passed through), volume create (labels forced, local driver, no driver options) and delete of
  this job's volumes;
- anything else: 403, reported as the job event security.docker_denied.

An object that is not this job's answers 404, the same as one that does not exist: the filter does not tell a job
what else runs on the host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from dataclasses import dataclass, field

log = logging.getLogger("codecop_runner.dockerfilter")

MAX_BODY = 8 * 2**20
SANDBOX_ROLE = "codecop.role=sandbox"
VERSION_PREFIX = re.compile(r"^/v\d+(?:\.\d+)?(?=/)")


class Denied(Exception):
    def __init__(self, why: str, status: int = 403):
        super().__init__(why)
        self.status = status


@dataclass
class FilterContext:
    job_id: str
    runner_id: str = ""
    org_id: str = ""
    network: str = ""                       # qj-<id>-sbx: the only network a sandbox may join
    sandbox_allow: list[str] = field(default_factory=lambda: ["clickhouse/clickhouse-server", "postgres"])
    nano_cpus: int = 6 * 10**9
    memory_bytes: int = 16 * 2**30
    pids_limit: int = 4096
    runtime: str = "runc"
    max_containers: int = 2
    # images an isolated builder run (codecop families: pure slice, agent-written driver) may use; forced to no network
    isolated_allow: list[str] = field(default_factory=lambda: ["codecop-isolated-go", "codecop-isolated-rust", "codecop-isolated-python"])
    io_device: str = ""
    io_write_bps: int = 0
    io_read_bps: int = 0
    io_weight: int = 0

    @property
    def labels(self) -> dict[str, str]:
        out = {"codecop": "1", "codecop.job": self.job_id, "codecop.role": "sandbox"}
        if self.runner_id:
            out["codecop.runner"] = self.runner_id
        if self.org_id:
            out["codecop.org"] = self.org_id
        return out

    @property
    def job_label(self) -> str:
        return f"codecop.job={self.job_id}"


# ---- pure decisions (unit-tested without a daemon) -------------------------------------------------------------

def split_version(path: str) -> tuple[str, str]:
    m = VERSION_PREFIX.match(path)
    return (m.group(0), path[m.end():]) if m else ("", path)


def image_repo(ref: str) -> str:
    """'docker.io/library/postgres:17' -> 'postgres'; 'clickhouse/clickhouse-server@sha256:…' -> 'clickhouse/clickhouse-server'."""
    ref = ref.strip().lower()
    ref = ref.split("@", 1)[0]
    last = ref.rsplit("/", 1)
    if ":" in last[-1]:
        ref = ref[: len(ref) - len(last[-1]) + last[-1].index(":")]
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
    if ref.startswith("library/"):
        ref = ref[len("library/"):]
    return ref


def image_allowed(ref: str, allow: list[str]) -> bool:
    return bool(ref) and image_repo(ref) in {image_repo(a) for a in allow}


def with_job_filter(query: str, ctx: FilterContext) -> str:
    """Add label=codecop.job=<id> to a list call's `filters` (Docker ANDs label filters)."""
    params = urllib.parse.parse_qsl(query, keep_blank_values=True)
    filters: dict = {}
    rest = []
    for k, v in params:
        if k == "filters":
            try:
                filters = json.loads(v) or {}
            except ValueError:
                raise Denied("malformed filters", 400)
        else:
            rest.append((k, v))
    labels = filters.get("label") or []
    if isinstance(labels, dict):         # the old map form {"a=b": true}
        labels = [k for k, on in labels.items() if on]
    filters["label"] = [*labels, ctx.job_label, SANDBOX_ROLE]
    rest.append(("filters", json.dumps(filters)))
    return urllib.parse.urlencode(rest)


def _job_volume_names(binds: list, mounts: list) -> tuple[list[str], list[dict]]:
    names, kept_mounts = [], []
    for b in binds or []:
        src = str(b).split(":", 1)[0]
        if not src or src.startswith("/") or src.startswith(".") or "\\" in src:
            raise Denied("host paths cannot be mounted")
        names.append(src)
    for m in mounts or []:
        kind = (m.get("Type") or "").lower()
        if kind == "tmpfs":
            kept_mounts.append(m)
            continue
        if kind != "volume":
            raise Denied(f"mount type {kind or '?'} is not allowed")
        if (m.get("VolumeOptions") or {}).get("DriverConfig"):
            raise Denied("volume driver options are not allowed")
        src = m.get("Source") or ""
        if not src:
            raise Denied("anonymous volume mounts must use the image's VOLUME")
        names.append(src)
        kept_mounts.append(m)
    return names, kept_mounts


DROP_HOST_KEYS = ("PidMode", "IpcMode", "UsernsMode", "UTSMode", "Cgroup", "CgroupParent", "Isolation", "CpusetCpus",
                  "CpusetMems", "CpuQuota", "CpuPeriod", "CpuShares", "CpuRealtimePeriod", "CpuRealtimeRuntime",
                  "Dns", "DnsOptions", "DnsSearch", "GroupAdd", "MaskedPaths", "ReadonlyPaths", "Annotations",
                  "Sysctls", "OomScoreAdj", "VolumeDriver", "LogConfig", "ContainerIDFile", "Runtime",
                  "KernelMemory", "KernelMemoryTCP", "MemoryReservation", "MemorySwappiness")


def rewrite_create(body: dict, ctx: FilterContext) -> tuple[dict, list[str]]:
    """The body Docker receives for POST /containers/create, and the named volumes it mounts (each must be this
    job's: the caller checks). Raises Denied."""
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    image = str(body.get("Image") or "")
    isolated = (body.get("Labels") or {}).get("codecop.isolated") == "1"
    if not isolated and not image_allowed(image, ctx.sandbox_allow):
        raise Denied(f"image {image_repo(image) or '?'} is not allowed")
    host = dict(body.get("HostConfig") or {})
    volumes, mounts = _job_volume_names(host.get("Binds") or [], host.get("Mounts") or [])
    if host.get("VolumesFrom"):
        raise Denied("volumes-from is not allowed")
    for key in DROP_HOST_KEYS:
        host.pop(key, None)
    host.update({
        "Binds": list(host.get("Binds") or []), "Mounts": mounts,
        "NetworkMode": ctx.network, "PortBindings": {}, "PublishAllPorts": False,
        "Privileged": False, "CapAdd": [], "SecurityOpt": ["no-new-privileges"],
        "Devices": [], "DeviceRequests": [], "DeviceCgroupRules": [], "Links": [], "ExtraHosts": [],
        "VolumesFrom": [], "OomKillDisable": False, "CgroupnsMode": "private",
        "NanoCpus": int(ctx.nano_cpus), "Memory": int(ctx.memory_bytes), "MemorySwap": int(ctx.memory_bytes),
        "PidsLimit": int(ctx.pids_limit), "Runtime": ctx.runtime,
        # I/O: the runner's caps, never the caller's
        "BlkioWeight": int(ctx.io_weight or 0), "BlkioWeightDevice": [], "BlkioDeviceReadIOps": [], "BlkioDeviceWriteIOps": [],
        "BlkioDeviceWriteBps": [{"Path": ctx.io_device, "Rate": int(ctx.io_write_bps)}] if ctx.io_device and ctx.io_write_bps else [],
        "BlkioDeviceReadBps": [{"Path": ctx.io_device, "Rate": int(ctx.io_read_bps)}] if ctx.io_device and ctx.io_read_bps else [],
        "RestartPolicy": {"Name": "no"}, "AutoRemove": bool(host.get("AutoRemove")),
    })
    shm = int(host.get("ShmSize") or 0)
    if shm > ctx.memory_bytes // 2:
        host["ShmSize"] = int(ctx.memory_bytes // 2)
    out = dict(body)
    out["HostConfig"] = host
    out["Labels"] = {**{k: v for k, v in (body.get("Labels") or {}).items() if not k.startswith(("codecop.job", "codecop.runner", "codecop.org"))},
                     **ctx.labels}
    out["NetworkingConfig"] = {"EndpointsConfig": {ctx.network: {}}}
    if isolated:
        # an isolated builder run (codecop families: a pure slice or an agent-written driver): no network at all, a
        # read-only root and no capabilities, whatever the caller asked
        if not image_allowed(image, ctx.isolated_allow):
            raise Denied(f"image {image_repo(image) or '?'} is not allowed for an isolated run")
        host.update({"NetworkMode": "none", "ReadonlyRootfs": True, "CapDrop": ["ALL"]})
        out["NetworkingConfig"] = {"EndpointsConfig": {}}
        out["Labels"] = {**out["Labels"], "codecop.isolated": "1"}
    out.pop("Volumes", None) if out.get("Volumes") is None else None
    return out, volumes


def rewrite_exec(body: dict) -> dict:
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    out = dict(body)
    out["Privileged"] = False
    out.pop("User", None)
    return out


def rewrite_volume(body: dict, ctx: FilterContext) -> dict:
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    if (body.get("Driver") or "local") != "local" or body.get("DriverOpts"):
        raise Denied("only the local volume driver without options is allowed")
    labels = {k: v for k, v in (body.get("Labels") or {}).items() if not k.startswith(("codecop.job", "codecop.runner", "codecop.org"))}
    return {"Name": body.get("Name") or "", "Driver": "local", "DriverOpts": {}, "Labels": {**labels, **ctx.labels}}


@dataclass
class Route:
    kind: str                 # pass | list | container | exec | volume | create | exec_create | volume_create | pull
    obj: str = ""             # container id/name, exec id or volume name
    hijack: bool = False


CONTAINER_READ = {"json", "logs", "stats", "top", "changes"}
CONTAINER_POST = {"start", "stop", "restart", "kill", "wait", "resize"}


def route(method: str, path: str, query: str) -> Route:
    """What a request is, or Denied. `path` is without the API version prefix."""
    p = urllib.parse.unquote(path)
    if p in ("/_ping",) and method in ("GET", "HEAD"):
        return Route("pass")
    if method == "GET" and p in ("/version", "/info"):
        return Route("pass")
    if method == "GET" and p.startswith("/images/") and p.endswith("/json") and len(p) > len("/images//json"):
        return Route("pass")
    if method == "POST" and p == "/images/create":
        return Route("pull")
    if method == "GET" and p in ("/containers/json", "/volumes", "/events"):
        return Route("list")
    if method == "POST" and p == "/containers/create":
        return Route("create")
    if method == "POST" and p == "/volumes/create":
        return Route("volume_create")
    m = re.fullmatch(r"/containers/([^/]+)(?:/([a-z]+))?", p)
    if m:
        obj, action = m.group(1), m.group(2) or ""
        if method == "GET" and action in CONTAINER_READ:
            return Route("container", obj)
        if method == "POST" and action in CONTAINER_POST:
            return Route("container", obj)
        if method == "POST" and action == "exec":
            return Route("exec_create", obj)
        if method == "DELETE" and action == "":
            return Route("container", obj)
    m = re.fullmatch(r"/exec/([^/]+)/(start|resize|json)", p)
    if m:
        if (m.group(2) == "json" and method == "GET") or (m.group(2) != "json" and method == "POST"):
            return Route("exec", m.group(1), hijack=m.group(2) == "start")
    m = re.fullmatch(r"/volumes/([^/]+)", p)
    if m and method in ("GET", "DELETE"):
        return Route("volume", m.group(1))
    raise Denied(f"{method} {p} is not allowed")


# ---- the proxy ------------------------------------------------------------------------------------------------

@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str:
        name = name.lower()
        return next((v for k, v in self.headers if k.lower() == name), "")


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    line = await reader.readline()
    if not line:
        return None
    try:
        method, target, version = line.decode("latin-1").rstrip("\r\n").split(" ", 2)
    except ValueError:
        raise Denied("malformed request line", 400)
    headers = []
    while True:
        h = await reader.readline()
        if h in (b"\r\n", b"\n", b""):
            break
        k, _, v = h.decode("latin-1").partition(":")
        headers.append((k.strip(), v.strip()))
        if len(headers) > 100:
            raise Denied("too many headers", 400)
    req = Request(method.upper(), target, version, headers, b"")
    if req.header("transfer-encoding").lower() == "chunked":
        chunks, total = [], 0
        while True:
            size_line = await reader.readline()
            size = int(size_line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                break
            total += size
            if total > MAX_BODY:
                raise Denied("body too large", 413)
            chunks.append(await reader.readexactly(size))
            await reader.readline()
        req.body = b"".join(chunks)
    elif req.header("content-length"):
        n = int(req.header("content-length"))
        if n > MAX_BODY:
            raise Denied("body too large", 413)
        req.body = await reader.readexactly(n)
    return req


HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "content-length", "host", "upgrade", "te"}


def encode_request(method: str, target: str, headers: list[tuple[str, str]], body: bytes, upgrade: bool) -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: docker"]
    lines += [f"{k}: {v}" for k, v in headers if k.lower() not in HOP]
    if upgrade:
        lines += ["Connection: Upgrade", "Upgrade: tcp"]
    else:
        lines.append("Connection: close")
    if body or method in ("POST", "PUT"):
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def respond(status: int, message: str) -> bytes:
    body = json.dumps({"message": message}).encode()
    reason = {400: "Bad Request", 403: "Forbidden", 404: "Not Found", 409: "Conflict", 413: "Payload Too Large",
              502: "Bad Gateway"}.get(status, "Error")
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n").encode() + body


class DockerFilter:
    def __init__(self, ctx: FilterContext, socket_path: str = "/var/run/docker.sock", on_deny=None):
        self.ctx = ctx
        self.socket_path = socket_path
        self.on_deny = on_deny or (lambda method, path, why: None)
        self.denied = 0

    # one request to the real daemon, answered in full
    async def upstream(self, method: str, target: str, body: bytes = b"") -> tuple[int, bytes]:
        reader, writer = await asyncio.open_unix_connection(self.socket_path)
        try:
            writer.write(encode_request(method, target, [("Content-Type", "application/json")] if body else [], body, False))
            await writer.drain()
            raw = await reader.read()
        finally:
            writer.close()
        head, _, rest = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        if b"transfer-encoding: chunked" in head.lower():
            out, pos = [], 0
            while True:
                end = rest.index(b"\r\n", pos)
                size = int(rest[pos:end].split(b";")[0], 16)
                if size == 0:
                    break
                out.append(rest[end + 2:end + 2 + size])
                pos = end + 2 + size + 2
            rest = b"".join(out)
        return status, rest

    async def _labels(self, kind: str, obj: str) -> dict | None:
        q = urllib.parse.quote(obj, safe="")
        status, body = await self.upstream("GET", f"/{kind}/{q}/json" if kind == "containers" else f"/volumes/{q}")
        if status != 200:
            return None
        data = json.loads(body or b"{}")
        return ((data.get("Config") or {}).get("Labels") if kind == "containers" else data.get("Labels")) or {}

    async def owns(self, kind: str, obj: str) -> bool:
        labels = await self._labels(kind, obj)
        # only what this filter created for this job: never the job's own gateway, phase containers or volumes
        return labels is not None and labels.get("codecop.job") == self.ctx.job_id and labels.get("codecop.role") == "sandbox"

    async def owns_exec(self, exec_id: str) -> bool:
        status, body = await self.upstream("GET", f"/exec/{urllib.parse.quote(exec_id, safe='')}/json")
        if status != 200:
            return False
        cid = (json.loads(body or b"{}") or {}).get("ContainerID") or ""
        return bool(cid) and await self.owns("containers", cid)

    async def job_container_count(self) -> int:
        q = urllib.parse.urlencode({"all": "1", "filters": json.dumps({"label": [self.ctx.job_label, SANDBOX_ROLE]})})
        status, body = await self.upstream("GET", f"/containers/json?{q}")
        return len(json.loads(body or b"[]")) if status == 200 else 0

    async def decide(self, req: Request) -> tuple[str, bytes, bool]:
        """(target, body, hijack) to send upstream, or Denied."""
        url = urllib.parse.urlsplit(req.target)
        prefix, path = split_version(url.path)
        r = route(req.method, path, url.query)
        query = url.query
        body = req.body
        if r.kind == "list":
            query = with_job_filter(query, self.ctx)
        elif r.kind == "pull":
            params = dict(urllib.parse.parse_qsl(query))
            if params.get("fromSrc") or not image_allowed(params.get("fromImage", ""), self.ctx.sandbox_allow):
                raise Denied(f"image {image_repo(params.get('fromImage', '')) or '?'} is not allowed")
        elif r.kind == "create":
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                raise Denied("malformed body", 400)
            new, volumes = rewrite_create(parsed, self.ctx)
            for v in volumes:
                if not await self.owns("volumes", v):
                    raise Denied(f"volume {v} is not this job's")
            if await self.job_container_count() >= self.ctx.max_containers:
                raise Denied(f"a job may run at most {self.ctx.max_containers} sandbox containers at once", 409)
            body = json.dumps(new).encode()
        elif r.kind == "volume_create":
            try:
                body = json.dumps(rewrite_volume(json.loads(body or b"{}"), self.ctx)).encode()
            except ValueError:
                raise Denied("malformed body", 400)
        elif r.kind in ("container", "exec_create"):
            if not await self.owns("containers", r.obj):
                raise Denied(f"No such container: {r.obj}", 404)
            if r.kind == "exec_create":
                try:
                    body = json.dumps(rewrite_exec(json.loads(body or b"{}"))).encode()
                except ValueError:
                    raise Denied("malformed body", 400)
        elif r.kind == "exec":
            if not await self.owns_exec(r.obj):
                raise Denied(f"No such exec instance: {r.obj}", 404)
        elif r.kind == "volume":
            if not await self.owns("volumes", r.obj):
                raise Denied(f"No such volume: {r.obj}", 404)
        target = prefix + path + (f"?{query}" if query else "")
        upgrade = r.hijack and req.header("upgrade").lower() == "tcp"
        return target, body, upgrade

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await read_request(reader)
            if req is None:
                return
            try:
                target, body, upgrade = await self.decide(req)
            except Denied as d:
                if d.status == 403:
                    self.denied += 1
                    self.on_deny(req.method, urllib.parse.urlsplit(req.target).path, str(d))
                writer.write(respond(d.status, str(d)))
                await writer.drain()
                return
            headers = [(k, v) for k, v in req.headers if k.lower() in ("content-type", "x-registry-auth", "accept")]
            up_r, up_w = await asyncio.open_unix_connection(self.socket_path)
            up_w.write(encode_request(req.method, target, headers, body, upgrade))
            await up_w.drain()
            await splice(reader, writer, up_r, up_w, both=upgrade)
        except (ConnectionError, asyncio.IncompleteReadError, ValueError) as e:
            log.debug("docker filter connection ended: %s", e)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def serve(self, host: str, port: int) -> asyncio.AbstractServer:
        return await asyncio.start_server(self.handle, host, port)


async def splice(c_r, c_w, u_r, u_w, both: bool) -> None:
    """Upstream's answer to the client until upstream closes; with `both` (a hijacked exec stream) also the client's
    bytes to upstream, half-closing upstream when the client half-closes."""
    async def up_to_client():
        while True:
            data = await u_r.read(65536)
            if not data:
                break
            c_w.write(data)
            await c_w.drain()
        try:
            if c_w.can_write_eof():
                c_w.write_eof()
        except (OSError, RuntimeError):
            pass

    async def client_to_up():
        while True:
            data = await c_r.read(65536)
            if not data:
                break
            u_w.write(data)
            await u_w.drain()
        try:
            if u_w.can_write_eof():
                u_w.write_eof()
        except (OSError, RuntimeError):
            pass

    tasks = [asyncio.ensure_future(up_to_client())]
    if both:
        tasks.append(asyncio.ensure_future(client_to_up()))
    try:
        await tasks[0]
    finally:
        for t in tasks[1:]:
            t.cancel()
        u_w.close()
