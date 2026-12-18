"""A change's proof reaches the console by itself while the local MCP server is connected (proofs/sync.py): after a
recording is attached with `prove {item, state, file}`, idempotent, one plain line on failure and a retry later, the
size limit said with what to do; local-only sends nothing. Names are invented."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from codecop import client as api, mcpserver
from codecop.proofs import sync as S

PANEL = """import React from 'react';

export function Panel({ items, onRetry }) {
  return (
    <div>
      <button className="primary" onClick={onRetry} type="button">Save</button>
    </div>
  );
}
"""
CHANGED = PANEL.replace("""      <button className="primary" onClick={onRetry} type="button">Save</button>""",
                        """      {items.length === 0 && <p>No items yet</p>}
      <button className="primary" onClick={onRetry} disabled={isFetching} type="button">Retry</button>""")


def _repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    (repo / "web").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)  # noqa: E731
    (repo / "web/Panel.tsx").write_text(PANEL)
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", "git@example.com:acme/shop.git")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "-b", "feature")
    (repo / "web/Panel.tsx").write_text(CHANGED)
    return repo


class _Remote:
    server, org, message = "http://console.test", "acme", ""
    settings = {"push": True}

    def __init__(self, state="ok"):
        self._state = state

    def state(self):
        return self._state

    def tools(self):
        return []


class _Client:
    """The console's proof API: takes the list, asks for the recordings it lacks, refuses one over its size limit."""
    calls: list = []
    held: set = set()
    limit = 10_000_000
    cap = 0                 # proof.recording_max_mb as the table says it (0: not said)

    def __init__(self, url, token):
        pass

    def request(self, method, path, body=None, *, data=None, timeout=120, compress=False, **_):
        _Client.calls.append((method, path.split("?")[0]))
        if method == "POST":
            wanted = sorted({r["evidence"]["file"]["sha256"] for r in body["records"] if (r.get("evidence") or {}).get("file")} - _Client.held)
            return {"id": 7, "files_wanted": wanted, "coverage": {"line": "x"}, "settings": {"recording_max_mb": _Client.cap}}
        if method == "PUT":
            if len(data) > _Client.limit:
                raise api.ApiError(413, "payload_too_large", f"The recording is larger than {_Client.limit // 1_000_000} MB (proof.recording_max_mb).")
            _Client.held.add(path.split("/files/")[1].split("?")[0])
            return {}
        return {"id": 7}


def _call(srv, name, args):
    return srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]


def test_a_recording_attached_while_connected_reaches_the_console_without_a_push(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(api, "load_token", lambda url=None: "tok")
    monkeypatch.setattr(api, "Client", _Client)
    _Client.calls, _Client.held, _Client.limit, _Client.cap = [], set(), 10_000_000, 0
    srv = mcpserver.Server(None, _Remote(), root=repo, extended=True)
    listed = _call(srv, "what_to_prove", {})
    assert not listed["isError"], listed
    (row,) = [it for it in listed["structuredContent"]["checks"] if it["kind"] == "screen"]
    assert {"empty", "loading"} <= set(row["must_show"]), "the changed lines add an empty text and a disabled-while-fetching"
    png = tmp_path / "works.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    got = _call(srv, "prove", {"item": row["id"], "state": "works", "file": str(png)})
    assert not got["isError"], got
    srv.sync.wait()
    sha = hashlib.sha256(png.read_bytes()).hexdigest()
    assert ("POST", "/api/v1/orgs/acme/proofs") in _Client.calls and ("PUT", f"/api/v1/orgs/acme/proofs/7/files/{sha}") in _Client.calls
    assert srv.sync.state == "sent"
    # idempotent: the same list and records are not sent again, the recording never twice
    before = len(_Client.calls)
    srv.sync.soon()
    srv.sync.wait()
    assert len(_Client.calls) == before
    # a recording over the console's limit: one plain line in the next answer, with the limit and what to do; tried again later
    _Client.limit = 50
    big = tmp_path / "keyboard.webm"
    big.write_bytes(b"\x1aE\xdf\xa3" + b"1" * 200)
    got = _call(srv, "prove", {"item": row["id"], "state": row["must_show"][1], "file": str(big)})
    srv.sync.wait()
    assert srv.sync.state == "failed"
    line = srv.sync.note() or got["content"][0]["text"]
    assert "keyboard.webm is larger than" in line
    assert "proof.recording_max_mb" in line and "shorter clip" in line and S.RETRY in line
    assert srv.sync.note() == "", "said once"
    # the table says the console's limit: a larger recording is not sent at all (the server closes on it), the limit is said
    _Client.cap, before = 1, len(_Client.calls)
    huge = tmp_path / "long.webm"
    huge.write_bytes(b"\x1aE\xdf\xa3" + b"2" * 1_100_000)
    _call(srv, "prove", {"item": row["id"], "state": row["must_show"][1], "file": str(huge)})
    srv.sync.wait()
    big_sha = hashlib.sha256(huge.read_bytes()).hexdigest()
    assert not any(m == "PUT" and big_sha in p for m, p in _Client.calls[before:]) and "long.webm is larger than 1 MB" in srv.sync.last
    _Client.limit, _Client.cap = 10_000_000, 0
    _call(srv, "what_to_prove", {})
    srv.sync.wait()
    assert srv.sync.state == "sent"


def test_a_failed_upload_reaches_an_agent_that_reads_the_structured_answer(tmp_path, monkeypatch):
    """A real run: the console refused every upload (422, no connected repository of that name) and the agent never knew.
    Its client shows the structured answer, and the failure line was only in the text; the attach answer said "nothing
    was uploaded" while connected."""
    repo = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(api, "load_token", lambda url=None: "tok")

    class Refusing(_Client):
        def request(self, method, path, body=None, **kw):
            if method == "POST":
                raise api.ApiError(422, "invalid_request", "`repo`: 0 connected repositories match 'acme/shop'")
            return super().request(method, path, body, **kw)
    monkeypatch.setattr(api, "Client", Refusing)
    monkeypatch.setattr(_Client, "calls", [])
    srv = mcpserver.Server(None, _Remote(), root=repo, extended=True)
    listed = _call(srv, "what_to_prove", {})
    (row,) = [it for it in listed["structuredContent"]["checks"] if it["kind"] == "screen"]
    srv.sync.wait()
    png = tmp_path / "works.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    got = _call(srv, "prove", {"item": row["id"], "state": "works", "file": str(png)})
    assert "0 connected repositories match 'acme/shop'" in got["structuredContent"]["console"]
    assert "nothing was uploaded" not in json.dumps(got) and "sends it to the console by itself" in json.dumps(got["structuredContent"])
    srv.sync.wait()


def test_local_only_sends_nothing_and_an_unreachable_console_is_one_line(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(api, "Client", _Client)
    _Client.calls = []
    srv = mcpserver.Server(None, None, root=repo, extended=True)       # --no-remote
    _call(srv, "what_to_prove", {})
    assert not srv.sync.on and srv.sync._thread is None and _Client.calls == []
    away = _Remote("unreachable")
    away.message = "Cannot reach http://console.test."
    srv = mcpserver.Server(None, away, root=repo, extended=True)
    said = _call(srv, "what_to_prove", {})["content"][0]["text"]
    srv.sync.wait()
    line = f"Not on the console yet: Cannot reach http://console.test. {S.RETRY}"
    assert _Client.calls == [] and (line in said or srv.sync.note() == line), "in this answer or the next, once"
    off = _Remote()
    off.settings = {"push": False}                      # [mcp] push = false
    assert not mcpserver.Server(None, off, root=repo, extended=True).sync.on


def test_the_size_limit_words():
    assert S.too_big("a.webm", "payload_too_large: The recording is larger than 500 MB (proof.recording_max_mb).").startswith(
        "a.webm is larger than 500 MB (the console's setting proof.recording_max_mb): record a shorter clip")
    assert S.too_big("a.png", "not_found: no change") == ""


def test_a_recording_sent_with_an_answer_is_told_how_to_attach_it(tmp_path, monkeypatch):
    """A real run sent `prove {item, state, file, answer: {ran: "yes", at}, found}` on a screen row; the refusal named
    every way but the one it needed (the file alone)."""
    repo = _repo(tmp_path, monkeypatch)
    srv = mcpserver.Server(None, None, root=repo, extended=True)
    (row,) = [it for it in _call(srv, "what_to_prove", {})["structuredContent"]["checks"] if it["kind"] == "screen"]
    png = tmp_path / "error.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    got = _call(srv, "prove", {"item": row["id"], "state": "works", "file": str(png), "answer": {"ran": "yes", "at": "web/Panel.tsx:3"},
                               "found": "nothing"})
    assert got["isError"] and "prove {item, state, file}" in got["content"][0]["text"]
    got = _call(srv, "prove", {"item": row["id"], "state": "works", "file": str(png), "found": "nothing", "because": "renders the list"})
    assert not got["isError"], got


def test_mcp_repo_names_the_console_repository_for_the_upload_and_the_project(tmp_path, monkeypatch):
    """A checkout whose origin's name differs from the console's: `codecop mcp --repo` or `[mcp] repo` names it, and the
    upload, the hosted tools' project and their `repo` argument all use that name; with neither, origin's owner/name."""
    from typer.testing import CliRunner
    from codecop import cli as C, mcpremote
    repo = _repo(tmp_path, monkeypatch)
    seen = {}
    monkeypatch.setattr(mcpserver, "serve", lambda stage, remote=None, root=None, settings=None, **kwargs: seen.update(remote=remote, settings=settings))
    assert CliRunner().invoke(C.app, ["mcp", "--extended", str(repo)]).exit_code == 0
    assert seen["remote"] is None, "an unrecognised checkout stays local without explicit connection"
    assert CliRunner().invoke(C.app, ["mcp", "--extended", str(repo), "--remote"]).exit_code == 0
    assert seen["remote"].repo_name == "acme/shop" and S.repo_of(seen["settings"], repo) == "acme/shop", "no scan: origin's name"
    (repo / "codecop.toml").write_text('[mcp]\nrepo = "acme/shop-api"\n')
    assert CliRunner().invoke(C.app, ["mcp", "--extended", str(repo)]).exit_code == 0
    assert seen["remote"].repo_name == "acme/shop-api" and S.repo_of(seen["settings"], repo) == "acme/shop-api"
    assert CliRunner().invoke(C.app, ["mcp", "--extended", str(repo), "--repo", "acme/shop-web"]).exit_code == 0
    assert seen["remote"].repo_name == "acme/shop-web" and S.repo_of(seen["settings"], repo) == "acme/shop-web"
    r = seen["remote"]
    r._tools = [{"name": "check_query", "inputSchema": {"properties": {"repo": {}, "org": {}}}}]
    assert r._fill("check_query", {})["repo"] == "acme/shop-web"
    assert r._fill("check_query", {"repo": "other"})["repo"] == "other"
    # the upload names it so, and a refusal says how to name it
    monkeypatch.setattr(api, "load_token", lambda url=None: "tok")
    bodies = []

    class Naming(_Client):
        def request(self, method, path, body=None, **kw):
            if method == "POST":
                bodies.append(body["repo"])
                raise api.ApiError(422, "invalid_request", "`repo`: no connected repository is named 'acme/shop-web'; connected: acme/shop.")
            return super().request(method, path, body, **kw)
    monkeypatch.setattr(api, "Client", Naming)
    remote = _Remote()
    remote.settings = {"push": True, "repo": "acme/shop-web"}
    s = S.Sync(remote, repo)
    s._once()
    assert bodies == ["acme/shop-web"]
    assert s.note().startswith("Not on the console yet: the console has no single repository for this checkout "
                               "(no connected repository is named 'acme/shop-web'; connected: acme/shop); to name it, set `repo = ")


def test_ci_proofs_takes_the_console_s_sizes_settings(tmp_path, monkeypatch):
    """`codecop ci proofs --query-memory-mb --sizes-max --sizes-max-rows` (the runner passes the console's proof settings)
    reach the run's settings beside the time and read budgets."""
    from typer.testing import CliRunner
    from codecop import cli as C
    from codecop.proofs import ci as proofci
    seen = {}

    def run(root, out, base, head, **kw):
        seen.update(kw["budgets"] or {})
        raise RuntimeError("stop")
    monkeypatch.setattr(proofci, "run", run)
    CliRunner().invoke(C.app, ["ci", "proofs", str(tmp_path), "--out", str(tmp_path / "out"), "--query-read-mb", "10,20",
                               "--query-memory-mb", "80", "--sizes-max", "0", "--sizes-max-rows", "50000"])
    assert seen == {"query_read_mb_hot": 10.0, "query_read_mb": 20.0, "query_memory_mb": 80.0, "ci_sizes_max": 0, "sizes_max_rows": 50000}
