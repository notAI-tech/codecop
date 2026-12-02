"""The job's gateway: the only container of a job with a route out.

Started by the worker from the runner image (`codecop-runner gateway`), one per job. It reads its configuration, which
holds the job's secrets, as the first line on stdin, so nothing secret is in its environment or `docker inspect`.
Further stdin lines are control commands from the worker; answers go to stdout as lines starting `@gw `.

Listeners, bound only on the gateway's address in the job's control network (`ctl`):

  :8080/git/…        fetch: reverse proxy to the one clone URL, upload-pack only, adds the credential header
  :8080/anthropic/…  scan: /v1/messages and /v1/messages/count_tokens, the placeholder key replaced by the real one
  :8080/codecop/…       scan: the run API paths the CLI uses, the placeholder token replaced by the job token
  :2375              scan: the Docker API filter (dockerfilter.py)
  TCP forwards       added by the `forward` command (the pull phase): bound on another network's address

Routes start closed except those the configuration opens; the worker opens and closes them per phase.

Control commands (one JSON object per line):
  {"cmd": "open"|"close", "route": "git"|"anthropic"|"codecop"|"docker"}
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

from . import dockerfilter
from .redact import Redactor, secret_values

log = logging.getLogger("codecop_runner.gateway")

HTTP_PORT = 8080
DOCKER_PORT = 2375

ANTHROPIC_PATHS = ("/v1/messages", "/v1/messages/count_tokens")
CODECOP_ANY = re.compile(r"^/api/v1/runs(?:/[^?]*)?$")
CODECOP_GET = re.compile(r"^/api/v1/(?:me|orgs/[^/]+/runs(?:/[^?]*)?|orgs/[^/]+/projects/[^/?]+/schema)$")
GIT_GET = "/info/refs"
GIT_POST = "/git-upload-pack"

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding",
       "upgrade", "host", "content-length"}
BUFFER_LIMIT = 64 * 2**20


def allowed(route: str, method: str, path: str, query: str) -> bool:
    """Is this request one the route may forward? `path` is after the route prefix."""
    if route == "git":
        if method == "GET" and path == GIT_GET:
            return urllib.parse.parse_qs(query).get("service") == ["git-upload-pack"]
        return method == "POST" and path == GIT_POST
    if route == "anthropic":
        return method == "POST" and path in ANTHROPIC_PATHS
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
        if route == "git":
            git = self.secrets.get("git") or {}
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
        console = self.secrets.get("console") or {}
        base = (self.config.get("console_url") or "").rstrip("/")
        return base + path + (f"?{query}" if query else ""), {"Authorization": f"Bearer {console.get('token', '')}"}

    async def handle_http(self, request):
        from aiohttp import web, ClientError
        parts = request.path.split("/", 2)
        route = parts[1] if len(parts) > 1 else ""
        path = "/" + (parts[2] if len(parts) > 2 else "")
        query = request.query_string
        if route not in ("git", "anthropic", "codecop") or route not in self.open_routes or not allowed(route, request.method, path, query):
            self.count(route or "?", "denied")
            emit({"event": "security.gateway_denied", "route": route, "method": request.method, "path": path[:200]})
            return web.json_response({"message": "not allowed by the job gateway"}, status=403)
        if route == "codecop" and not self.config.get("console_url"):
            return web.json_response({"message": "this job has no console"}, status=503)
        url, set_headers = self.upstream_for(route, path, query)
        drop = HOP | {"authorization", "x-api-key"} | {k.lower() for k in set_headers}
        headers = {k: v for k, v in request.headers.items() if k.lower() not in drop}
        headers.update(set_headers)
        body = None
        if request.can_read_body:
            if request.content_length is not None and request.content_length <= BUFFER_LIMIT:
                body = await request.read()
            else:
                body = request.content.iter_chunked(65536)
        self.count(route, "requests")
        if isinstance(body, bytes):
            self.count(route, "bytes_out", len(body))
        try:
            async with self.session.request(request.method, url, headers=headers, data=body, allow_redirects=False) as up:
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
        docker_cfg = self.config.get("docker") or {}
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
