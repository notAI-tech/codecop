"""TLS for `codecop db check/pull`: --tls-ca-file / --tls-no-verify, [db] settings in codecop.toml, the env variable, and the
mode said in the check output and on every audit line. Only localhost: a self-signed CA and a server certificate made
here with openssl, an HTTPS server and a raw TLS server on 127.0.0.1. No real database is contacted."""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

from codecop import realdb
from codecop.realdb import Audit, Connection, DbError, Secret, Statement, apply_tls, tls_attempts, tls_request
from codecop.realdb.clickhouse import ClickHouseReader

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl to make a self-signed certificate")


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    """A CA, a server certificate for localhost signed by it, and a second CA that signed nothing here."""
    d = tmp_path_factory.mktemp("tls")
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=codecop test CA",
             "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=d)
    _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr", "-subj", "/CN=localhost", cwd=d)
    (d / "ext.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
    _openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "server.pem", "-days", "2",
             "-extfile", "ext.cnf", cwd=d)
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "other.key", "-out", "other.pem", "-days", "2", "-subj", "/CN=other CA",
             "-addext", "basicConstraints=critical,CA:TRUE", cwd=d)
    return d


def _server_context(certs: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certs / "server.pem", certs / "server.key")
    return ctx


@pytest.fixture(scope="module")
def https_server(certs):
    """An HTTPS server on localhost that answers every POST like an empty ClickHouse result."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = b'{"one":1}\n'
            self.send_response(200)
            self.send_header("X-ClickHouse-Summary", "{}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.socket = _server_context(certs).wrap_socket(httpd.socket, server_side=True)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield httpd.server_address[1]
    httpd.shutdown()


def _ch(port: int, **tls) -> Connection:
    return Connection("clickhouse", "clickhouse", "localhost", port, "u", Secret("pw-123"), "", True, "t.env", **tls)


def _stmt() -> Statement:
    return Statement("ch.check.server", "check", "SELECT 1 AS one", "test")


def test_clickhouse_reader_verifies_a_self_signed_server_against_the_ca_file(certs, https_server, tmp_path, monkeypatch):
    monkeypatch.delenv(realdb.TLS_ENV, raising=False)
    # system CAs: the self-signed CA is not among them, so the request fails and says how to give the CA
    conn = _ch(https_server)
    reader = ClickHouseReader(conn, Audit(tmp_path, conn))
    assert reader.tls_mode == "TLS, certificate verified against the system's CAs"
    with pytest.raises(DbError) as e:
        reader._send("SELECT 1", {}, {})
    assert "--tls-ca-file" in str(e.value) and "pw-123" not in str(e.value)

    # the CA file: verified, and said
    conn = _ch(https_server, tls_ca_file=str(certs / "ca.pem"), tls_from="--tls-ca-file")
    audit = Audit(tmp_path, conn)
    reader = ClickHouseReader(conn, audit)
    body, _ = reader._send("SELECT 1", {}, {})
    assert json.loads(body) == {"one": 1}
    assert reader.tls_mode == f"TLS, certificate verified against the CA file {certs / 'ca.pem'}"
    audit.record(_stmt(), {}, started=time.monotonic(), rows=1)
    line = json.loads((tmp_path / realdb.AUDIT_FILE).read_text().splitlines()[-1])
    assert line["tls"] == reader.tls_mode

    # another CA did not sign it: refused, never a silent fallback to no verification
    conn = _ch(https_server, tls_ca_file=str(certs / "other.pem"), tls_from="--tls-ca-file")
    with pytest.raises(DbError):
        ClickHouseReader(conn, Audit(None, conn))._send("SELECT 1", {}, {})

    # no verification, asked for: connects, and the mode says so
    conn = _ch(https_server, tls_no_verify=True, tls_from="--tls-no-verify")
    reader = ClickHouseReader(conn, Audit(None, conn))
    assert json.loads(reader._send("SELECT 1", {}, {})[0]) == {"one": 1}
    assert reader.tls_mode == "TLS, certificate NOT verified (--tls-no-verify)"


def _handshake(port: int, context: ssl.SSLContext) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname="localhost") as s:
            s.do_handshake()


@pytest.fixture(scope="module")
def tls_socket_server(certs):
    """A raw TLS server on localhost: it completes the handshake and closes."""
    ctx = _server_context(certs)
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve():
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                raw, _ = listener.accept()
            except OSError:
                continue
            try:
                with ctx.wrap_socket(raw, server_side=True) as s:
                    s.recv(1)
            except (ssl.SSLError, OSError):
                pass
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    yield listener.getsockname()[1]
    stop.set()
    listener.close()


def test_postgres_contexts_against_a_self_signed_server(certs, tls_socket_server, monkeypatch):
    """The contexts the PostgreSQL reader hands the driver: the CA file's verifies the server, the system's refuses it."""
    monkeypatch.delenv(realdb.TLS_ENV, raising=False)
    pg = lambda **kw: Connection("postgres", "postgres", "db.example.test", 5432, "u", Secret("pw-123"), "d", True, "t.env", **kw)
    [(ca_ctx, mode)] = tls_attempts(pg(tls_ca_file=str(certs / "ca.pem"), tls_from="--tls-ca-file"))
    assert mode.startswith("TLS, certificate verified against the CA file")
    _handshake(tls_socket_server, ca_ctx)
    [(system_ctx, mode)] = tls_attempts(pg())
    assert mode == "TLS, certificate verified against the system's CAs"
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(tls_socket_server, system_ctx)
    [(none_ctx, mode)] = tls_attempts(pg(tls_no_verify=True, tls_from="codecop.toml [db.postgres]"))
    assert mode == "TLS, certificate NOT verified (codecop.toml [db.postgres])"
    _handshake(tls_socket_server, none_ctx)
    assert tls_attempts(Connection("postgres", "postgres", "db.example.test", 5432, "u", Secret("p"), "d", False)) == []


def test_precedence_flag_then_connection_then_db_table_then_env(certs, tmp_path, monkeypatch):
    monkeypatch.setenv(realdb.TLS_ENV, "1")
    ca = certs / "ca.pem"
    (tmp_path / "ca.pem").write_bytes(ca.read_bytes())
    mk = lambda name="postgres": Connection(name, "postgres", "db.example.test", 5432, "u", Secret("p"), "d", True, "t.env")
    config = {"db": {"tls_no_verify": True, "postgres": {"tls_ca_file": "ca.pem"}}}

    a, b = mk(), mk("postgres:OTHER")
    apply_tls([a, b], config, root=tmp_path)
    assert tls_request(a) == ("ca_file", "codecop.toml [db.postgres]") and a.tls_ca_file == str((tmp_path / "ca.pem").resolve())
    assert tls_request(b) == ("unverified", "codecop.toml [db]")
    a = mk()
    apply_tls([a], config, root=tmp_path, no_verify=True)
    assert tls_request(a) == ("unverified", "--tls-no-verify"), "the flag wins over the connection's setting"
    a = mk()
    apply_tls([a], {}, root=tmp_path)
    assert tls_request(a) == ("unverified", f"{realdb.TLS_ENV}=1"), "nothing set: the variable"
    a = mk()
    apply_tls([a], {"db": {"postgres": {"tls_no_verify": False}}}, root=tmp_path)
    assert tls_request(a) == ("system", "")

    with pytest.raises(DbError, match="contradict"):
        apply_tls([mk()], {}, no_verify=True, ca_file=ca)
    with pytest.raises(DbError, match="contradict"):
        apply_tls([mk()], {"db": {"postgres": {"tls_no_verify": True, "tls_ca_file": "ca.pem"}}}, root=tmp_path)
    with pytest.raises(DbError, match="no CA file"):
        apply_tls([mk()], {"db": {"postgres": {"tls_ca_file": "missing.pem"}}}, root=tmp_path)
    with pytest.raises(DbError, match="true or false"):
        apply_tls([mk()], {"db": {"postgres": {"tls_no_verify": "maybe"}}}, root=tmp_path)


def _env(tmp_path: Path) -> Path:
    env_file = tmp_path / "t.env"
    env_file.write_text("PG_HOST=pg.invalid\nPG_USER=u\nPG_PASSWORD=pw-123\nPG_DB=d\nCH_HOST=ch.invalid\nCH_PORT=8443\nCH_USERNAME=u\nCH_PASSWORD=pw-123\n")
    return env_file


