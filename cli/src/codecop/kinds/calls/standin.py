"""The stand-in upstream: a small HTTP(S) and Redis-protocol server CodeCop starts on loopback, so a call shape can be replayed
without the repository's code or its real upstream.

- `http(tls, rtt_ms, server_ms)`: a URL. Every request gets a deterministic JSON body (its path and body length) after
  `server_ms`. With `rtt_ms`, the client talks to a delaying relay in front of the server: a new connection waits one
  round trip before its first byte goes through (the TCP handshake), and every chunk after that is delivered half a
  round trip later in each direction, so a TLS handshake pays its own round trips as it would on a real link.
- `hang()`: a URL whose listener accepts, reads, and never answers ("never answers" mode).
- `redis()`: (host, port) of a server that answers every RESP command with a fixed reply.
- `mail(proto)`: (host, port) of an IMAP4rev1 or SMTP server, without TLS: enough to log in, select a mailbox and fetch a
  message by number or UID (a deterministic body per number), or to hand over a message (the reply carries its hash).

What the verdicts rest on is counted here, not timed: connections accepted, TLS handshakes completed and requests
answered, read with `counts()` before and after a run. Only 127.0.0.1 is ever bound. The TLS certificate is
self-signed for 127.0.0.1 and made with the `openssl` command into CodeCop's cache; without `openssl`, TLS is not
available and the stand-in serves plain HTTP only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import threading
import time
from pathlib import Path

HOST = "127.0.0.1"


def cache_dir() -> Path:
    base = os.environ.get("CODECOP_CACHE_DIR") or str(Path.home() / ".cache" / "codecop")
    return Path(base) / "calls"


def certificate() -> tuple[str, str, str] | None:
    """(leaf cert.pem, leaf key.pem, ca.pem) for 127.0.0.1 in the cache, made once with openssl: a small CA and a leaf it
    signs (rustls and webpki refuse a self-signed CA certificate used as the server's own). The CA carries a critical key
    usage: Python 3.13+ verifies with VERIFY_X509_STRICT and refuses a CA without one ("CA cert does not include key usage")."""
    d = cache_dir() / "standin-tls3"
    cert, key, ca, cakey = d / "cert.pem", d / "key.pem", d / "ca.pem", d / "ca.key"
    if cert.exists() and key.exists() and ca.exists():
        return str(cert), str(key), str(ca)
    exe = shutil.which("openssl")
    if not exe:
        return None
    d.mkdir(parents=True, exist_ok=True)
    ext = d / "leaf.ext"
    ext.write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                   "subjectAltName=IP:127.0.0.1,DNS:localhost\n")
    steps = [
        [exe, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(cakey), "-out", str(ca), "-days", "3650",
         "-subj", "/CN=codecop stand-in CA", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
        [exe, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(d / "leaf.csr"), "-subj", "/CN=127.0.0.1"],
        [exe, "x509", "-req", "-in", str(d / "leaf.csr"), "-CA", str(ca), "-CAkey", str(cakey), "-CAcreateserial", "-out", str(cert),
         "-days", "3650", "-extfile", str(ext)],
    ]
    try:
        for cmd in steps:
            r = subprocess.run(cmd, capture_output=True, timeout=60)
            if r.returncode != 0:
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    if not cert.exists():
        return None
    return str(cert), str(key), str(ca)


def body_for(path: str, n: int) -> bytes:
    """The deterministic answer to one request: the same path and body length give the same bytes."""
    return json.dumps({"path": path, "received": n, "tag": hashlib.sha256(f"{path}|{n}".encode()).hexdigest()[:16]}).encode()


def embedding_of(text: str, dims: int = 8) -> list[float]:
    """A deterministic stand-in vector for one input text (the same text gives the same vector in any batch)."""
    h = hashlib.sha256(text.encode()).digest()
    return [round(b / 255, 4) for b in h[:dims]]


def embeddings_body(data: bytes) -> tuple[bytes, int]:
    """An embeddings API's answer (the OpenAI wire shape): one vector per input, in input order; and the input count."""
    try:
        req = json.loads(data or b"{}")
    except ValueError:
        req = {}
    inp = req.get("input")
    items = inp if isinstance(inp, list) else [inp if isinstance(inp, str) else ""]
    out = {"object": "list", "model": str(req.get("model") or ""), "data": [
        {"object": "embedding", "index": i, "embedding": embedding_of(str(t))} for i, t in enumerate(items)]}
    return json.dumps(out).encode(), len(items)


class StandIn:
    """One stand-in per measurement session, served from its own thread and event loop. Use as a context manager."""

    def __init__(self, tls: bool = True):
        self.counts_lock = threading.Lock()
        self._counts = {"connections": 0, "tls_handshakes": 0, "requests": 0, "hang_connections": 0, "redis_connections": 0,
                        "redis_commands": 0, "relay_connections": 0, "embedding_inputs": 0, "mail_connections": 0, "mail_commands": 0}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.servers: list = []
        self.ports: dict = {}
        self.relays: dict = {}
        self.cert = certificate() if tls else None
        self.tls_ok = self.cert is not None
        self._hang_writers: list = []

    # --- life ------------------------------------------------------------------------------------------------------------
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *a):
        self.stop()

    def start(self) -> None:
        ready = threading.Event()

        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._open())
            ready.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, name="codecop-standin", daemon=True)
        self.thread.start()
        if not ready.wait(30):
            raise RuntimeError("the stand-in server did not start")

    def stop(self) -> None:
        if self.loop is None:
            return

        async def close():
            for w in self._hang_writers:
                try:
                    w.close()
                except Exception:       # noqa: BLE001
                    pass
            for s in self.servers:
                s.close()
        try:
            asyncio.run_coroutine_threadsafe(close(), self.loop).result(10)
        except Exception:       # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread:
            self.thread.join(10)
        self.loop = None

    async def _open(self) -> None:
        s = await asyncio.start_server(lambda r, w: self._http(r, w, tls=False), HOST, 0)
        self.servers.append(s)
        self.ports["http"] = s.sockets[0].getsockname()[1]
        if self.tls_ok:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(self.cert[0], self.cert[1])
            s = await asyncio.start_server(lambda r, w: self._http(r, w, tls=True), HOST, 0, ssl=ctx)
            self.servers.append(s)
            self.ports["https"] = s.sockets[0].getsockname()[1]
        s = await asyncio.start_server(self._hang, HOST, 0)
        self.servers.append(s)
        self.ports["hang"] = s.sockets[0].getsockname()[1]
        s = await asyncio.start_server(self._redis, HOST, 0)
        self.servers.append(s)
        self.ports["redis"] = s.sockets[0].getsockname()[1]
        for proto, serve in (("imap", self._imap), ("smtp", self._smtp)):
            s = await asyncio.start_server(serve, HOST, 0)
            self.servers.append(s)
            self.ports[proto] = s.sockets[0].getsockname()[1]

    # --- counts ----------------------------------------------------------------------------------------------------------
    def _bump(self, key: str, n: int = 1) -> None:
        with self.counts_lock:
            self._counts[key] += n

    def counts(self) -> dict:
        with self.counts_lock:
            return dict(self._counts)

    @staticmethod
    def delta(a: dict, b: dict) -> dict:
        return {k: b[k] - a.get(k, 0) for k in b}

    # --- URLs ------------------------------------------------------------------------------------------------------------
    @property
    def cafile(self) -> str:
        return self.cert[2] if self.cert else ""

    def http(self, tls: bool = False, rtt_ms: float = 0.0, server_ms: float = 0.0) -> str:
        """The base URL of the HTTP(S) stand-in (no trailing slash); requests under `/d/<server_ms>/...` wait that long."""
        if tls and not self.tls_ok:
            raise RuntimeError("TLS is not available (no openssl to make the stand-in's certificate)")
        port = self.ports["https" if tls else "http"]
        if rtt_ms:
            port = self._relay(port, float(rtt_ms))
        return f"{'https' if tls else 'http'}://{HOST}:{port}/d/{float(server_ms):g}"

    def hang(self) -> str:
        return f"http://{HOST}:{self.ports['hang']}/never"

    def redis(self, rtt_ms: float = 0.0) -> tuple[str, int]:
        """(host, port) of the RESP stand-in, behind the delaying relay when `rtt_ms` is given."""
        return HOST, (self._relay(self.ports["redis"], float(rtt_ms)) if rtt_ms else self.ports["redis"])

    def mail(self, proto: str, rtt_ms: float = 0.0) -> tuple[str, int]:
        """(host, port) of the IMAP or SMTP stand-in (no TLS), behind the delaying relay when `rtt_ms` is given."""
        return HOST, (self._relay(self.ports[proto], float(rtt_ms)) if rtt_ms else self.ports[proto])

    def _relay(self, upstream: int, rtt_ms: float) -> int:
        key = (upstream, rtt_ms)
        if key not in self.relays:
            fut = asyncio.run_coroutine_threadsafe(self._open_relay(upstream, rtt_ms), self.loop)
            self.relays[key] = fut.result(10)
        return self.relays[key]

    # --- the HTTP server -------------------------------------------------------------------------------------------------
    async def _http(self, reader, writer, tls: bool) -> None:
        self._bump("connections")
        if tls:
            self._bump("tls_handshakes")
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                parts = lines[0].split(" ")
                path = parts[1] if len(parts) > 1 else "/"
                headers = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                n = 0
                data = b""
                if headers.get("transfer-encoding", "").lower() == "chunked":
                    while True:
                        size = int((await reader.readuntil(b"\r\n")).strip().split(b";")[0] or b"0", 16)
                        if size == 0:
                            await reader.readuntil(b"\r\n")
                            break
                        chunk = await reader.readexactly(size)
                        n += len(chunk)
                        if len(data) < 4 << 20:
                            data += chunk
                        await reader.readexactly(2)
                elif headers.get("content-length"):
                    data = await reader.readexactly(int(headers["content-length"]))
                    n = len(data)
                self._bump("requests")
                seg = path.split("?")[0].split("/")
                wait = 0.0
                if len(seg) > 2 and seg[1] == "d":
                    try:
                        wait = float(seg[2])
                    except ValueError:
                        wait = 0.0
                if "embeddings" in seg:
                    # /d/<server_ms>/e/<item_ms>/embeddings: the server's time grows with the inputs of the request
                    body, items = embeddings_body(data)
                    self._bump("embedding_inputs", items)
                    try:
                        item_ms = float(seg[seg.index("e") + 1]) if "e" in seg else 0.0
                    except (ValueError, IndexError):
                        item_ms = 0.0
                    wait += item_ms * items
                else:
                    body = body_for(path, n)
                if wait > 0:
                    await asyncio.sleep(wait / 1000)
                close = headers.get("connection", "").lower() == "close" or parts[-1].upper() == "HTTP/1.0"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode()
                             + (b"\r\nConnection: close" if close else b"\r\nConnection: keep-alive") + b"\r\n\r\n" + body)
                await writer.drain()
                if close:
                    break
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError, ssl.SSLError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:       # noqa: BLE001
                pass

    async def _hang(self, reader, writer) -> None:
        """Accept, read whatever comes, never answer: the upstream that never responds."""
        self._bump("hang_connections")
        self._hang_writers.append(writer)
        try:
            while await reader.read(65536):
                pass
        except (ConnectionError, OSError):
            pass

    async def _redis(self, reader, writer) -> None:
        """RESP: every command gets `+OK` (PING gets PONG, GET a fixed bulk string). Enough for a client to connect and call."""
        self._bump("redis_connections")
        try:
            while True:
                line = await reader.readuntil(b"\r\n")
                if not line.startswith(b"*"):
                    continue
                argc = int(line[1:].strip())
                args = []
                for _ in range(argc):
                    ln = await reader.readuntil(b"\r\n")
                    size = int(ln[1:].strip())
                    args.append((await reader.readexactly(size + 2))[:-2])
                self._bump("redis_commands")
                cmd = (args[0] if args else b"").upper()
                if cmd == b"PING":
                    writer.write(b"+PONG\r\n")
                elif cmd == b"GET":
                    v = body_for("redis/" + (args[1].decode("latin-1") if len(args) > 1 else ""), 0)
                    writer.write(b"$" + str(len(v)).encode() + b"\r\n" + v + b"\r\n")
                elif cmd == b"INFO":
                    v = b"# Server\r\nredis_version:7.0.0\r\nloading:0\r\n"
                    writer.write(b"$" + str(len(v)).encode() + b"\r\n" + v + b"\r\n")
                elif cmd == b"HELLO":       # answered in RESP2: the client stays on protocol 2
                    writer.write(b"*6\r\n$6\r\nserver\r\n$5\r\nredis\r\n$7\r\nversion\r\n$5\r\n7.0.0\r\n$5\r\nproto\r\n:2\r\n")
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:       # noqa: BLE001
                pass

    async def _imap(self, reader, writer) -> None:
        """IMAP4rev1: CAPABILITY, LOGIN, SELECT / EXAMINE, FETCH and UID FETCH of one message, LOGOUT; anything else is OK."""
        self._bump("mail_connections")
        try:
            writer.write(b"* OK IMAP4rev1 codecop stand-in\r\n")
            await writer.drain()
            while True:
                parts = (await reader.readuntil(b"\r\n")).strip().split(b" ")
                tag, words = parts[0], [p.upper() for p in parts[1:]]
                self._bump("mail_commands")
                uid = words[:1] == [b"UID"]
                cmd = words[1] if uid and len(words) > 1 else words[0] if words else b""
                if cmd == b"CAPABILITY":
                    writer.write(b"* CAPABILITY IMAP4rev1\r\n")
                elif cmd in (b"SELECT", b"EXAMINE"):
                    writer.write(b"* 1000 EXISTS\r\n* 0 RECENT\r\n")
                elif cmd == b"FETCH":
                    n = parts[3 if uid else 2].decode("latin-1")
                    body = b"Subject: " + n.encode() + b"\r\n\r\n" + body_for("mail/" + n, 0) + b"\r\n"
                    writer.write(f"* {n} FETCH (UID {n} RFC822 {{{len(body)}}}\r\n".encode() + body + b")\r\n")
                elif cmd == b"LOGOUT":
                    writer.write(b"* BYE\r\n" + tag + b" OK done\r\n")
                    await writer.drain()
                    break
                writer.write(tag + b" OK done\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError, IndexError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:       # noqa: BLE001
                pass

    async def _smtp(self, reader, writer) -> None:
        """SMTP: EHLO / HELO, MAIL, RCPT, DATA (the reply names the message's hash), RSET, QUIT."""
        self._bump("mail_connections")
        try:
            writer.write(b"220 codecop stand-in\r\n")
            await writer.drain()
            while True:
                cmd = (await reader.readuntil(b"\r\n")).strip().split(b" ")[0].upper()
                self._bump("mail_commands")
                if cmd == b"EHLO":
                    writer.write(b"250-stand-in\r\n250 8BITMIME\r\n")
                elif cmd == b"DATA":
                    writer.write(b"354 go on\r\n")
                    await writer.drain()
                    data = await reader.readuntil(b"\r\n.\r\n")
                    writer.write(b"250 kept " + hashlib.sha256(data).hexdigest()[:16].encode() + b"\r\n")
                elif cmd == b"QUIT":
                    writer.write(b"221 bye\r\n")
                    await writer.drain()
                    break
                else:
                    writer.write(b"250 OK\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:       # noqa: BLE001
                pass

    # --- the delaying relay ----------------------------------------------------------------------------------------------
    async def _open_relay(self, upstream: int, rtt_ms: float) -> int:
        half = rtt_ms / 2000.0

        async def pipe(src, dst):
            q: asyncio.Queue = asyncio.Queue()

            async def deliver():
                while True:
                    due, data = await q.get()
                    if data is None:
                        break
                    wait = due - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    dst.write(data)
                    try:
                        await dst.drain()
                    except (ConnectionError, OSError):
                        break
                try:
                    dst.close()
                except Exception:       # noqa: BLE001
                    pass
            task = asyncio.ensure_future(deliver())
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    q.put_nowait((time.monotonic() + half, data))
            except (ConnectionError, OSError):
                pass
            q.put_nowait((time.monotonic() + half, None))
            await task

        async def on(r, w):
            self._bump("relay_connections")
            await asyncio.sleep(2 * half)          # the TCP handshake's round trip, which loopback does not have
            try:
                ur, uw = await asyncio.open_connection(HOST, upstream)
            except OSError:
                w.close()
                return
            await asyncio.gather(pipe(r, uw), pipe(ur, w), return_exceptions=True)

        s = await asyncio.start_server(on, HOST, 0)
        self.servers.append(s)
        return s.sockets[0].getsockname()[1]
