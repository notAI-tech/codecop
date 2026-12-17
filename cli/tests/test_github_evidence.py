"""Local evidence publication uses a real git checkout and local proof store. GitHub stays offline."""

import base64
import hashlib
import json
from pathlib import Path
import subprocess

import pytest
from typer.testing import CliRunner

from codecop import cicmd, cli
from codecop.proofs import github, store, change
from test_proof_sync import _repo

GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    change.git(root, "remote", "set-url", "origin", "git@github.com:acme/shop.git")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-am", "screen")
    doc = github._list(root, None, None, all_rows=True, refine_agent=False)[0]
    item = next(i for i in doc["items"] if i["kind"] == "screen")
    path = tmp_path / "private-filename.gif"
    path.write_bytes(GIF)
    file = store.attach(root, path, 1024, [".gif"])
    for state in ("works", "empty"):
        store.proof(root, doc["change"], item, state, basis="claimed", by="agent", evidence={"file": file}, result="private note")
    return root, doc, item, file


class GitHub:
    def __init__(self, root):
        self.base = change.sha_of(root, "main")
        self.head = change.sha_of(root, "HEAD")
        self.head_repo = "acme/shop"
        self.calls = []
        self.comments = [{"id": 1, "body": "another comment"}]
        self.previous = self.tree = self.message = None

    def __call__(self, method, url, token, body=None):
        assert token == "test-token"
        prefix = "https://api.github.com/repos/acme/shop/"
        assert url.startswith(prefix)
        path = url[len(prefix):]
        self.calls.append((method, path, body))
        if path == "pulls/7":
            return {"state": "open", "base": {"sha": self.base, "repo": {"full_name":"acme/shop"}},
                    "head": {"sha": self.head, "repo": {"full_name": self.head_repo}}}
        if path == "git/matching-refs/heads/codecop-evidence/pr-7":
            return [{"ref": "refs/heads/codecop-evidence/pr-7", "object": {"sha": self.previous}}] if self.previous else []
        if method == "GET" and path.startswith("git/commits/"):
            return {"tree": {"sha": self.tree}, "message": self.message}
        if path == "git/blobs":
            return {"sha": hashlib.sha1(base64.b64decode(body["content"])).hexdigest()}
        if path == "git/trees":
            return {"sha": hashlib.sha1(json.dumps(body).encode()).hexdigest()}
        if path == "git/commits":
            assert body["parents"] == ([self.previous] if self.previous else [])
            self.message, self.tree = body["message"], body["tree"]
            return {"sha": "c" * 40}
        if path.startswith("git/refs"):
            if method == "POST":
                assert body["ref"] == "refs/heads/codecop-evidence/pr-7"
            else:
                assert path == "git/refs/heads/codecop-evidence/pr-7" and body["force"] is False
            self.previous = body["sha"]
            return {}
        if method == "GET" and path.startswith("issues/7/comments?"):
            return self.comments
        if method == "POST" and path == "issues/7/comments":
            self.comments.append({"id": 2, **body})
            return self.comments[-1]
        if method == "PATCH" and path == "issues/comments/2":
            self.comments[1].update(body)
            return self.comments[1]
        pytest.fail(f"Unexpected request {method} {path}")


def invoke(*args):
    return CliRunner().invoke(cli.app, ["ci", "comment", "--evidence", "--pr", "7", *args])


def test_github_evidence_is_separate_and_repeatable(checkout, monkeypatch):
    root, doc, item, file = checkout
    remote = GitHub(root)
    monkeypatch.setattr(cicmd, "_github", remote)
    monkeypatch.setenv("GITHUB_EVENT_PATH", "/must-not-read")
    for verb in ("created", "updated"):
        result = invoke()
        assert result.exit_code == 0, (result.output, result.exception)
        assert verb in result.output
    assert len(remote.comments) == 2 and remote.comments[0]["body"] == "another comment"
    post = remote.comments[1]["body"]
    assert github.MARKER in post and cicmd.MARKER in post and "Proof by state" not in post and "2 unverified claims" in post
    assert f"/blob/{remote.previous}/{file['sha256']}.gif?raw=true" in post
    assert post.count("![") == 1 and "Claimed" in post
    assert sum(path == "git/commits" for _, path, _ in remote.calls) == 1
    assert all(s not in repr(remote.calls) for s in ["private-filename", "private note", str(root), "test-token"])
    assert not change.git(root, "status", "--porcelain")
    png = root.parent / "empty.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0"*64)
    newer = store.attach(root, png, 1024, [".png"])
    store.proof(root, doc["change"], item, "empty", basis="claimed", by="agent", evidence={"file": newer}, result="")
    assert invoke().exit_code == 0
    assert any(method == "PATCH" and path.startswith("git/refs/") for method, path, _ in remote.calls)
    body = remote.comments[1]["body"]
    assert "More evidence (1)" in body and f"/{newer['sha256']}.png)" in body
    assert body.count("![") == 1


def test_unsafe_targets_and_tampering(checkout, monkeypatch):
    root, _, _, file = checkout
    remote = GitHub(root)
    monkeypatch.setattr(cicmd, "_github", remote)
    assert invoke("--repo", "other/shop").exit_code != 0
    assert not remote.calls
    remote.head_repo = "else/shop"
    assert invoke().exit_code != 0
    remote.head_repo, remote.head = "acme/shop", "bad"
    assert invoke().exit_code != 0
    remote.head = change.sha_of(root, "HEAD")
    remote.previous, remote.message = "a" * 40, "Another branch"
    assert invoke().exit_code != 0
    assert all(method == "GET" for method, _, _ in remote.calls)
    Path(file["stored"]).write_bytes(b"tampered")
    assert "changed after recording" in invoke().output
    (root / "web/Panel.tsx").write_text("different")
    assert "clean checkout" in invoke().output


def test_logs_and_media_format_checks():
    github._check(b"3 tests passed", ".txt")
    with pytest.raises(ValueError):
        github._check(b"token=secret", ".log")
    with pytest.raises(ValueError):
        github._check(b"unrelated content", ".gif")

def test_normal_scan_post_includes_local_evidence_and_survives_followup(checkout, monkeypatch):
    root, _, _, _ = checkout
    remote = GitHub(root)
    monkeypatch.setattr(cicmd, "_github", remote)
    path = root.parent / "comment.md"
    path.write_text(cicmd.MARKER + "\nscan summary")
    for _ in range(2):
        result = CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(path), "--pr", "7", "--repo", "acme/shop"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert ".gif?raw=true" in remote.comments[1]["body"]
    assert invoke().exit_code == 0
    body = remote.comments[1]["body"]
    assert "scan summary" in body and body.count(github.MARKER) == 1 and body.count(cicmd.MARKER) == 1
    assert len(remote.comments) == 2


def test_gh_auth_only_for_public_github_api(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    seen = []
    def local_gh(args, **kwargs):
        seen.append(args)
        return subprocess.CompletedProcess(args, 0, "test-token\n")
    monkeypatch.setattr(cicmd.subprocess, "run", local_gh)
    assert not cicmd._comment_token("GITHUB_TOKEN", "https://example.com")
    assert cicmd._comment_token("GITHUB_TOKEN", github.API) == "test-token"
    assert seen == [["gh", "auth", "token", "--hostname", "github.com"]]


def test_logic_with_no_attachments_on_normal_scan(checkout, monkeypatch):
    from codecop.archmap import change as logic
    from codecop import onboarding
    root, _, _, _ = checkout
    remote = GitHub(root)
    monkeypatch.setattr(cicmd, "_github", remote)
    (store.folder(root) / "records.jsonl").unlink()
    path = root.parent / "comment.md"
    path.write_text(cicmd.MARKER + "\nscan summary")
    assert not github.available(root, path.parent)
    report = {"base": remote.base, "head": remote.head, "shown": True, "dirty": False,
              "entry_points": [{"label": "Show cart", "status": "not read", "at": "web/Panel.tsx:3"}]}
    logic.save(report, path.parent / "logic.json")
    assert github.available(root, path.parent)
    result = CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(path), "--pr", "7", "--repo", "acme/shop"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Show cart · touched" not in remote.comments[1]["body"] and "scan summary" in remote.comments[1]["body"]
    assert not any(path.startswith("git/") for _, path, _ in remote.calls)
    results = logic.local_dir(root) / "results"
    results.mkdir(parents=True, exist_ok=True)
    logic.save(report, results / f"{remote.head}.json")
    assert github.available(root)
    onboarding.update(root, team={"repo": "acme/shop"})
    assert not github.available(root, path.parent)


def test_one_comment_holds_review_recording_and_generated_logic(checkout, monkeypatch):
    from codecop.archmap import change as logic
    root, doc, item, file = checkout
    remote = GitHub(root)
    monkeypatch.setattr(cicmd, "_github", remote)
    store.proof(root, doc["change"], item, "works", basis="shown", by="codecop", outcome="does_not_hold",
                evidence={"file": file}, result="private execution details")
    report = {"base": remote.base, "head": remote.head, "shown": True, "dirty": False, "model": {"read": True},
              "entry_points": [{"label": "Show cart", "status": "read", "clauses": [
                  {"change": "changed", "check": ["ok"], "before": "Shows all items", "after": "Filters removed items",
                   "after_at": ["web/Panel.tsx:3"]}]}]}
    logic.save(report, logic.local_dir(root) / "results" / f"{remote.head}.json")
    assert invoke().exit_code == 0
    post = remote.comments[1]["body"]
    assert "1 failed check" in post and ".gif?raw=true" in post
    assert "Shows all items → Filters removed items" in post and "web/Panel.tsx:3" in post
    assert "private execution details" not in post and len(remote.comments) == 2
