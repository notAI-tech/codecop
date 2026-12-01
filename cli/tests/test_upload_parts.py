"""`codecop push` sends a bundle in parts: against a small stand-in for the server, over real HTTP."""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from codecop import client


class FakeServer:
    """The upload endpoints of the console's API, in memory. `fail_parts` makes a part fail that many times first."""

    def __init__(self, part_bytes: int = 1000, limit: int = 10_000_000, parts_api: bool = True):
        self.part_bytes, self.limit, self.parts_api = part_bytes, limit, parts_api
        self.upload: dict | None = None
        self.parts: dict[int, bytes] = {}
        self.fail_parts: dict[int, int] = {}
        self.log: list[str] = []
        self.stored: bytes | None = None
        self.abandoned: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status: int, body: dict | None = None):
                data = json.dumps(body or {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path
                outer.log.append(f"{self.command} {path}")
                if path.endswith("/bundle") and self.command == "PUT":
                    outer.stored = body
                    return self.answer(200, {"findings": 0, "call_sites": 1, "url": "u"})
                if not outer.parts_api:
                    return self.answer(404, {"error": "error", "message": "The request could not be handled."})
                if path.endswith("/upload") and self.command == "POST":
                    asked = json.loads(body)
                    if asked["raw_bytes"] > outer.limit:
                        outer.abandoned = "refused"
                        return self.answer(413, {"error": "payload_too_large", "message": "The bundle is 100 MB uncompressed: "
                                                 "this server accepts up to 64 MB. The limit is a server setting"})
                    if not outer.upload or outer.upload["sha256"] != asked["sha256"]:
                        outer.parts = {}
                        outer.upload = {"upload_id": "up1", "sha256": asked["sha256"], "bytes": asked["bytes"],
                                        "part_bytes": outer.part_bytes, "parts": -(-asked["bytes"] // outer.part_bytes)}
                    return self.answer(200, {**outer.upload, "received": sorted(outer.parts)})
                if path.endswith("/upload") and self.command == "GET":
                    return self.answer(200, {**outer.upload, "received": sorted(outer.parts)}) if outer.upload else self.answer(404, {"error": "no_upload"})
                if path.endswith("/upload") and self.command == "DELETE":
                    outer.upload, outer.parts = None, {}
                    return self.answer(204)
                if path.endswith("/abandon"):
                    outer.abandoned = json.loads(body)["reason"]
                    return self.answer(200, {"abandoned": True})
                if "/parts/" in path:
                    part = int(path.rsplit("/", 1)[1])
                    if outer.fail_parts.get(part, 0) > 0:
                        outer.fail_parts[part] -= 1
                        return self.answer(503, {"error": "unavailable", "message": "busy"})
                    if self.headers.get("X-Part-Sha256") != hashlib.sha256(body).hexdigest():
                        return self.answer(400, {"error": "invalid_part", "message": "damaged"})
                    outer.parts[part] = body
                    return self.answer(200, {"part": part})
                if path.endswith("/complete"):
                    outer.stored = b"".join(outer.parts[n] for n in sorted(outer.parts))
                    assert hashlib.sha256(outer.stored).hexdigest() == outer.upload["sha256"]
                    return self.answer(200, {"findings": 0, "call_sites": 1, "url": "u"})
                return self.answer(404, {"error": "not_found", "message": "No such run."})

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    made: list[FakeServer] = []

    def make(**kwargs) -> FakeServer:
        made.append(FakeServer(**kwargs))
        return made[-1]

    yield make
    for s in made:
        s.close()


def a_bundle(n: int = 400) -> dict:
    sites = [{"id": f"s{i}", "file": f"app/f{i}.py", "sql": f"SELECT {hashlib.md5(str(i).encode()).hexdigest()} FROM t"} for i in range(n)]
    return {"schema_version": 1, "repo": {"name": "r"}, "inventory": {"call_sites": sites}}


def test_packing_is_repeatable_and_compressed():
    one, two = client.pack(a_bundle()), client.pack(a_bundle())
    assert one.body == two.body and one.sha256 == two.sha256, "packing again must give the bytes a resumed upload expects"
    assert len(one.body) < one.raw_bytes and json.loads(gzip.decompress(one.body)) == a_bundle()


def test_a_bundle_goes_in_parts_and_a_failed_part_is_sent_again(server, monkeypatch):
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    fake = server(part_bytes=1000)
    fake.fail_parts = {2: 2}
    packed = client.pack(a_bundle())
    seen = []
    done = client.Client(fake.url, "t").upload_bundle("run_1", a_bundle(), packed=packed,
                                                      on_progress=lambda done, total, resumed: seen.append((done, total, resumed)))
    assert done["call_sites"] == 1 and fake.stored == packed.body
    assert len(fake.parts) == -(-len(packed.body) // 1000) > 3
    assert sum(1 for line in fake.log if line.endswith("/parts/2")) == 3, "two failures, then it went through"
    assert seen[0] == (0, len(fake.parts), 0) and seen[-1][0] == seen[-1][1]


def test_a_second_attempt_sends_only_what_is_missing(server, monkeypatch):
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    monkeypatch.setattr(client, "PART_ATTEMPTS", 1)
    fake = server(part_bytes=1000)
    fake.fail_parts = {3: 1}
    packed = client.pack(a_bundle())
    with pytest.raises(client.ApiError) as failed:
        client.Client(fake.url, "t").upload_bundle("run_1", a_bundle(), packed=packed)
    assert failed.value.status == 503 and sorted(fake.parts) == [0, 1, 2]
    state = client.Client(fake.url, "t").upload_state("run_1")
    assert state["received"] == [0, 1, 2]
    fake.log.clear()
    resumed = []
    client.Client(fake.url, "t").upload_bundle("run_1", a_bundle(), packed=client.pack(a_bundle()),
                                               on_progress=lambda done, total, already: resumed.append(already))
    sent = [line for line in fake.log if "/parts/" in line]
    assert not any(line.endswith(("/parts/0", "/parts/1", "/parts/2")) for line in sent) and resumed[0] == 3
    assert fake.stored == packed.body


def test_too_large_is_the_servers_words_and_nothing_is_sent(server):
    fake = server(limit=100)
    with pytest.raises(client.ApiError) as refused:
        client.Client(fake.url, "t").upload_bundle("run_1", a_bundle())
    assert refused.value.status == 413 and "server setting" in str(refused.value) and "64 MB" in str(refused.value)
    assert not any("/parts/" in line or line.endswith("/bundle") for line in fake.log)


def test_an_older_server_gets_one_compressed_request(server):
    fake = server(parts_api=False)
    packed = client.pack(a_bundle())
    client.Client(fake.url, "t").upload_bundle("run_1", a_bundle(), packed=packed)
    assert fake.stored == packed.body and fake.log[-1] == "PUT /api/v1/runs/run_1/bundle"


def test_cancel_drops_the_parts_and_abandons_the_run(server, tmp_path):
    fake = server(part_bytes=1000)
    c = client.Client(fake.url, "t")
    c.request("POST", "/api/v1/runs/run_1/upload", {"sha256": "a" * 64, "bytes": 5000, "raw_bytes": 9000})
    c.cancel_upload("run_1", "Upload cancelled with `codecop push --cancel`.")
    assert fake.upload is None and fake.abandoned.startswith("Upload cancelled")
    client.save_upload_state(tmp_path, {"server": fake.url, "project": "r", "run_id": "run_1", "url": "u", "sha256": "x"})
    assert client.load_upload_state(tmp_path)["run_id"] == "run_1"
    client.clear_upload_state(tmp_path)
    assert client.load_upload_state(tmp_path) is None
