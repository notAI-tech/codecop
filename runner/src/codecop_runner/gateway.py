"""The job's gateway: the only container of a job with a route out.

Started by the worker from the runner image (`codecop-runner gateway`), one per job. It reads its configuration, which
holds the job's secrets, as the first line on stdin, so nothing secret is in its environment or `docker inspect`.
Further stdin lines are control commands from the worker; answers go to stdout as lines starting `@gw `.

Listeners, bound only on the gateway's address in the job's control network (`ctl`):

  :8080/git/…        fetch: reverse proxy to the one clone URL, upload-pack only, adds the credential header
  :8080/gitsrc/<n>/… fetch: the same for the frontend part's package sources (job.frontend.package_sources, n-th clone URL)
  :8080/anthropic/…  scan: /v1/messages and /v1/messages/count_tokens, the placeholder key replaced by the real one
  :8080/openai/…     scan: POST /v1/responses (all the Codex CLI needs), the placeholder key replaced by the real one
  :8080/bedrock/…    scan: POST /model/<id>/invoke, invoke-with-response-stream and count-tokens, sent unsigned by the
                     container (Claude Code's skip-auth mode) and signed here with the job's AWS key (SigV4)
  :8080/codecop/…       scan: the run API paths the CLI uses, the placeholder token replaced by the job token
  :2375              scan: the Docker API filter (dockerfilter.py)
  TCP forwards       added by the `forward` command (the pull phase): bound on another network's address
  :3128 (npm network) a job with a private registry's .npmrc: an HTTPS CONNECT proxy to the registry hosts the file
                     names and the public npm registry only, bound on the gateway's address in the job's npm network (the
                     Node install's only way out; dockerfilter.py adds the file to that install)

Routes start closed except those the configuration opens; the worker opens and closes them per phase.

Control commands (one JSON object per line):
  {"cmd": "open"|"close", "route": "git"|"anthropic"|"openai"|"bedrock"|"codecop"|"docker"}
  {"cmd": "forward", "name": …, "network": …, "listen_port": …, "host": …, "port": …}  -> {"forward": name, "ip": …}
  {"cmd": "stats"}  -> {"stats": {route: {requests, bytes_in, bytes_out, denied}}}
  {"cmd": "stop"}
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import sys
import threading
import urllib.parse

from . import dockerfilter, sigv4
from .redact import Redactor, secret_values

log = logging.getLogger("codecop_runner.gateway")

HTTP_PORT = 8080
DOCKER_PORT = 2375

ANTHROPIC_PATHS = ("/v1/messages", "/v1/messages/count_tokens")
OPENAI_PATHS = ("/v1/responses",)
# a model or inference profile id, or an inference profile ARN (aiohttp hands the path decoded)
BEDROCK_PATH = re.compile(r"^/model/([A-Za-z0-9._:\-]+(?:/[A-Za-z0-9._:\-]+)?)/(invoke|invoke-with-response-stream|count-tokens)$")
HTTP_ROUTES = ("git", "gitsrc", "anthropic", "openai", "bedrock", "codecop")
GITSRC = re.compile(r"^/(\d{1,2})(/.*)$")
CODECOP_ANY = re.compile(r"^/api/v1/runs(?:/[^?]*)?$")
CODECOP_GET = re.compile(r"^/api/v1/(?:me|orgs/[^/]+/runs(?:/[^?]*)?|orgs/[^/]+/projects/[^/?]+/schema)$")
GIT_GET = "/info/refs"
GIT_POST = "/git-upload-pack"

NPM_PUBLIC = ("registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com")


def npm_allowed(target: str, hosts: list[str]) -> bool:
    """A CONNECT target (host:port) the npm proxy may open: a host the .npmrc names (on 443, or with the port it names)
    or the public registry."""
    host, _, port = target.strip().lower().rpartition(":")
    if not host or not port.isdigit():
        return False
    named = {h.lower() for h in hosts or []} | set(NPM_PUBLIC)
    return f"{host}:{port}" in named or (port == "443" and host in named)


HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding",
       "upgrade", "host", "content-length"}
BUFFER_LIMIT = 64 * 2**20


def allowed(route: str, method: str, path: str, query: str) -> bool:
    """Is this request one the route may forward? `path` is after the route prefix."""
    if route == "gitsrc":
        m = GITSRC.match(path)
        return bool(m) and allowed("git", method, m.group(2), query)
    if route == "git":
        if method == "GET" and path == GIT_GET:
            return urllib.parse.parse_qs(query).get("service") == ["git-upload-pack"]
        return method == "POST" and path == GIT_POST
    if route == "anthropic":
        return method == "POST" and path in ANTHROPIC_PATHS
    if route == "openai":
        return method == "POST" and path in OPENAI_PATHS
    if route == "bedrock":
        return method == "POST" and not query and bool(BEDROCK_PATH.match(path))
    if route == "codecop":
        if CODECOP_ANY.match(path):
            return method in ("GET", "POST", "PUT", "DELETE", "PATCH")
        return method == "GET" and bool(CODECOP_GET.match(path))
    return False


def emit(obj: dict) -> None:
    sys.stdout.write("@gw " + json.dumps(obj) + "\n")
    sys.stdout.flush()


class Gateway:
    def __init__(self, config: dict):
        self.config = config
        self.secrets = config.get("secrets") or {}
        self.redact = Redactor(secret_values(self.secrets))
        self.open_routes: set[str] = set(config.get("routes") or [])
        self.stats: dict[str, dict] = {}
        self.forwards: dict[str, asyncio.AbstractServer] = {}
        self.stop_event: asyncio.Event | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.session = None

    # ---- addresses -------------------------------------------------------------------------------------------
    async def network_ip(self, network: str) -> str:
        """This container's address on a network, asked of the Docker daemon (the gateway holds the socket)."""
        me = self.config.get("self") or socket.gethostname()
        f = dockerfilter.DockerFilter(dockerfilter.FilterContext(job_id=""), self.config.get("docker_socket", "/var/run/docker.sock"))
        status, body = await f.upstream("GET", f"/containers/{urllib.parse.quote(me, safe='')}/json")
        if status != 200:
            raise RuntimeError(f"cannot inspect the gateway container ({status})")
        nets = (json.loads(body).get("NetworkSettings") or {}).get("Networks") or {}
        ip = (nets.get(network) or {}).get("IPAddress") or ""
        if not ip:
            raise RuntimeError(f"the gateway is not on network {network}")
        return ip

    def count(self, route: str, key: str, n: int = 1) -> None:
        s = self.stats.setdefault(route, {"requests": 0, "bytes_in": 0, "bytes_out": 0, "denied": 0})
        s[key] += n

    # ---- HTTP routes -----------------------------------------------------------------------------------------
    def upstream_for(self, route: str, path: str, query: str) -> tuple[str, dict]:
        """(url, headers to set) for a route."""
        if route in ("git", "gitsrc"):
            git = self.secrets.get("git") or {}
            if route == "gitsrc":
                m = GITSRC.match(path)
                srcs = self.secrets.get("git_sources") or []
                git = (srcs[int(m.group(1))] if int(m.group(1)) < len(srcs) else None) or {"upstream": "http://0.0.0.0:9"}
                path = m.group(2)
            base = git["upstream"].rstrip("/")
            headers = {}
            header = git.get("header") or ""
            if header:
                k, _, v = header.partition(":")
                headers[k.strip()] = v.strip()
            return base + path + (f"?{query}" if query else ""), headers
        if route == "anthropic":
            agent = self.secrets.get("agent") or {}
            base = (agent.get("upstream") or "https://api.anthropic.com").rstrip("/")
            return base + path + (f"?{query}" if query else ""), {"x-api-key": agent.get("key", "")}
        if route == "openai":
            agent = self.secrets.get("agent") or {}
            base = (agent.get("upstream") or "https://api.openai.com").rstrip("/")
            return base + path + (f"?{query}" if query else ""), {"Authorization": f"Bearer {agent.get('key', '')}"}
        if route == "bedrock":
            # signed in handle_http, once the body is read
            agent = self.secrets.get("agent") or {}
            region = (agent.get("aws") or {}).get("region") or ""
            base = (agent.get("upstream") or f"https://bedrock-runtime.{region}.amazonaws.com").rstrip("/")
            m = BEDROCK_PATH.match(path)
            return f"{base}/model/{urllib.parse.quote(m.group(1), safe='')}/{m.group(2)}", {}
        console = self.secrets.get("console") or {}
        base = (self.config.get("console_url") or "").rstrip("/")
        return base + path + (f"?{query}" if query else ""), {"Authorization": f"Bearer {console.get('token', '')}"}

    async def handle_http(self, request):
        import yarl
        from aiohttp import web, ClientError
        parts = request.path.split("/", 2)
        route = parts[1] if len(parts) > 1 else ""
        path = "/" + (parts[2] if len(parts) > 2 else "")
        query = request.query_string
        if route not in HTTP_ROUTES or route not in self.open_routes or not allowed(route, request.method, path, query):
            self.count(route or "?", "denied")
            emit({"event": "security.gateway_denied", "route": route, "method": request.method, "path": path[:200]})
            return web.json_response({"message": "not allowed by the job gateway"}, status=403)
        if route == "codecop" and not self.config.get("console_url"):
            return web.json_response({"message": "this job has no console"}, status=503)
        url, set_headers = self.upstream_for(route, path, query)
        drop = HOP | {"authorization", "x-api-key", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256"} | {k.lower() for k in set_headers}
        headers = {k: v for k, v in request.headers.items() if k.lower() not in drop}
        headers.update(set_headers)
        body = None
        if request.can_read_body:
            if route == "bedrock" or (request.content_length is not None and request.content_length <= BUFFER_LIMIT):
                body = await request.read()     # a signed request needs the whole body: its hash is signed
            else:
                body = request.content.iter_chunked(65536)
        if route == "bedrock":
            aws = (self.secrets.get("agent") or {}).get("aws") or {}
            headers.update(sigv4.sign(request.method, url, body or b"", access_key=aws.get("access_key_id", ""),
                                      secret_key=aws.get("secret_access_key", ""), region=aws.get("region", ""), service="bedrock"))
        self.count(route, "requests")
        if isinstance(body, bytes):
            self.count(route, "bytes_out", len(body))
        try:
            # the bedrock path is sent exactly as it was signed
            target = yarl.URL(url, encoded=True) if route == "bedrock" else url
            async with self.session.request(request.method, target, headers=headers, data=body, allow_redirects=False) as up:
                resp = web.StreamResponse(status=up.status, headers={k: v for k, v in up.headers.items() if k.lower() not in HOP})
                await resp.prepare(request)
                n = 0
                async for chunk in up.content.iter_any():
                    n += len(chunk)
                    await resp.write(chunk)
                await resp.write_eof()
                self.count(route, "bytes_in", n)
                print(f"gw {route} {request.method} {path[:120]} {up.status} {n}B", flush=True)
                return resp
        except (ClientError, asyncio.TimeoutError, OSError) as e:
            print(f"gw {route} {request.method} {path[:120]} upstream error {type(e).__name__}", flush=True)
            return web.json_response({"message": f"upstream unreachable ({type(e).__name__})"}, status=502)

    # ---- TCP forward ------------------------------------------------------------------------------------------
    async def add_forward(self, name: str, network: str, listen_port: int, host: str, port: int) -> str:
        ip = await self.network_ip(network)

        async def pipe(r, w):
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                try:
                    w.close()
                except Exception:
                    pass

        async def handle(reader, writer):
            try:
                up_r, up_w = await asyncio.open_connection(host, port)
            except OSError as e:
                print(f"gw forward {name}: upstream unreachable ({type(e).__name__})", flush=True)
                writer.close()
                return
            self.count(f"forward:{name}", "requests")
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))

        self.forwards[name] = await asyncio.start_server(handle, ip, listen_port)
        return ip

    async def start_npm_proxy(self, network: str, port: int, hosts: list[str]) -> str:
        """The npm network's proxy (CONNECT only, to npm_allowed targets). Returns its address for the Docker filter."""
        ip = await self.network_ip(network)

        async def pipe(r, w):
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                try:
                    w.close()
                except Exception:
                    pass

        async def handle(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
                writer.close()
                return
            parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
            target = parts[1] if len(parts) == 3 and parts[0] == "CONNECT" else ""
            if not target or not npm_allowed(target, hosts):
                self.count("npm", "denied")
                emit({"event": "security.gateway_denied", "route": "npm", "method": parts[0] if parts else "?",
                      "path": (parts[1] if len(parts) > 1 else "")[:200]})
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                writer.close()
                return
            host, _, p = target.rpartition(":")
            try:
                up_r, up_w = await asyncio.open_connection(host, int(p))
            except OSError as e:
                print(f"gw npm {target}: upstream unreachable ({type(e).__name__})", flush=True)
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                writer.close()
                return
            self.count("npm", "requests")
            print(f"gw npm CONNECT {target}", flush=True)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))

        self.forwards["npm"] = await asyncio.start_server(handle, ip, port)
        return f"http://{ip}:{port}"

    # ---- control ---------------------------------------------------------------------------------------------
    async def command(self, cmd: dict) -> None:
        what = cmd.get("cmd")
        if what in ("open", "close"):
            route = cmd.get("route", "")
            (self.open_routes.add if what == "open" else self.open_routes.discard)(route)
            emit({"ok": what, "route": route})
        elif what == "forward":
            try:
                ip = await self.add_forward(cmd["name"], cmd["network"], int(cmd["listen_port"]), cmd["host"], int(cmd["port"]))
                emit({"forward": cmd["name"], "ip": ip, "port": int(cmd["listen_port"])})
            except Exception as e:      # noqa: BLE001 - reported to the worker, never raised into the loop
                emit({"forward": cmd.get("name"), "error": self.redact(str(e))[:300]})
        elif what == "stats":
            emit({"stats": self.stats})
        elif what == "stop":
            emit({"stats": self.stats})
            self.stop_event.set()

    def _stdin_thread(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            asyncio.run_coroutine_threadsafe(self.command(cmd), self.loop)
        # the worker went away (stdin closed): keep serving; the worker's cleanup removes this container

    async def run(self) -> None:
        import aiohttp
        from aiohttp import web
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        self.session = aiohttp.ClientSession(auto_decompress=False, timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=900))
        ctl = self.config.get("ctl_network") or ""
        bind = await self.network_ip(ctl) if ctl else self.config.get("bind", "127.0.0.1")
        app = web.Application(client_max_size=BUFFER_LIMIT)
        app.router.add_route("*", "/{tail:.*}", self.handle_http)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, bind, HTTP_PORT).start()
        docker_cfg = dict(self.config.get("docker") or {})
        npm = self.config.get("npm_proxy") or {}
        if npm.get("network") and docker_cfg:
            docker_cfg.update({"npm_network": npm["network"], "npmrc": str((self.secrets.get("npmrc") or {}).get("text") or ""),
                               "npm_proxy": await self.start_npm_proxy(npm["network"], int(npm.get("port") or 3128),
                                                                       list(npm.get("hosts") or []))})
        if docker_cfg:
            ctx = dockerfilter.FilterContext(**docker_cfg)

            def on_deny(method, path, why):
                self.count("docker", "denied")
                emit({"event": "security.docker_denied", "method": method, "path": path[:200], "why": why[:200]})

            filt = dockerfilter.DockerFilter(ctx, self.config.get("docker_socket", "/var/run/docker.sock"), on_deny)

            async def gated(reader, writer):
                if "docker" not in self.open_routes:
                    writer.write(dockerfilter.respond(403, "the Docker API is not open in this phase"))
                    on_deny("*", "*", "closed")
                    writer.close()
                    return
                await filt.handle(reader, writer)
            await asyncio.start_server(gated, bind, self.config.get("docker_port", DOCKER_PORT))
        threading.Thread(target=self._stdin_thread, daemon=True).start()
        emit({"ready": True, "ip": bind})
        await self.stop_event.wait()
        await self.session.close()
        await runner.cleanup()


def main() -> int:
    """Entrypoint of the gateway container: the configuration is the first stdin line."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    line = sys.stdin.readline()
    if not line.strip():
        print("gateway: no configuration on stdin", file=sys.stderr)
        return 2
    config = json.loads(line)
    os.environ.pop("CODECOP_GATEWAY_CONFIG", None)
    asyncio.run(Gateway(config).run())
    return 0
