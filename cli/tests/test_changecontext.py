"""Compatibility checks for the compact context shared by the CLI and default MCP."""
import json

import pytest

from codecop import changecontext, checks, client, onboarding, statedir
from codecop.archmap.model import Map
from codecop.proofs.change import git


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    root = (tmp_path / "repo").resolve()
    (root / "app").mkdir(parents=True)
    git(root, "init", "-qb", "main")
    (root / "app/orders.py").write_text("def list_orders(): return []\n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=a@b.test", "commit", "-qm", "Add orders")
    return root


def test_context_reads_saved_architecture_and_scan_without_a_job(repo, monkeypatch):
    out = statedir.out_dir(repo, migrate=False)
    m = Map(repo="shop", commit="ac123def")
    m.add(dict(id="entry:orders", name="GET /orders", kind="handler", at="app/orders.py:1",
               type="entry", reads=["store:orders"]))
    m.add(dict(id="store:orders", name="orders", kind="table", type="store"))
    m.save(out / "archmap.json")
    (out / checks.FILE).write_text(json.dumps({"checks": [
        dict(key="C1", file="app/orders.py", unknown="Date range?"),
        dict(key="C2", file="billing.py", unknown="Elsewhere?")]}))
    (out / "findings.json").write_text(json.dumps({"findings": [
        dict(finding="Q1", title="Full table read", site={"file": "app/orders.py", "line": 1})]}))
    monkeypatch.setattr(client.Client, "request", lambda *a, **k: pytest.fail("unexpected network"))
    result = changecontext.context(repo, paths=["./app/"])
    assert "GET /orders" in result["text"] and "reads orders" in result["text"] and "ac123de" in result["text"]
    assert "Date range?" in result["text"] and "Full table read" in result["text"]
    assert "Elsewhere?" not in result["text"] and "Add orders" in result["text"]


def test_uses_only_read_only_refresh_for_matching_destination(repo, monkeypatch):
    requests = []
    git(repo, "remote", "add", "origin", "https://github.com/acme/shop.git")
    team = dict(repo="acme/shop", org="acme", project="cart", server="https://team.example")
    onboarding.update(repo, team=team)
    monkeypatch.setattr(client, "server_url", lambda _: team["server"])
    monkeypatch.setattr(client, "org_setting", lambda _: team["org"])
    monkeypatch.setattr(client, "load_token", lambda _: "test")
    def request(self, method, path, **kw):
        requests.append((method, path))
        return {"data": []}
    monkeypatch.setattr(client.Client, "request", request)
    from types import SimpleNamespace
    changecontext.context(repo, remote=False)
    changecontext.context(repo, remote=SimpleNamespace(project="another"))
    changecontext.context(repo, remote=SimpleNamespace(repo_name="acme/another"))
    settings = repo / "codecop.toml"
    settings.write_text("[mcp]\nremote = false\n")
    changecontext.context(repo)
    settings.unlink()
    assert not requests
    changecontext.context(repo, goal="private goal")
    assert requests == [("GET", "/api/v1/orgs/acme/projects/cart/learnings?status=all")]
    git(repo, "remote", "set-url", "origin", "https://github.com/acme/other.git")
    changecontext.context(repo)
    assert len(requests) == 1


def test_context_uses_local_expectations_and_honors_paths(repo, monkeypatch):
    from codecop import mcpserver
    extended = mcpserver.Server(None, root=repo, extended=True)
    def note(**args):
        response = extended.handle(dict(jsonrpc="2.0", id=1, method="tools/call",
                                        params={"name": "note", "arguments": args}))
        assert not response["result"]["isError"], response
    note(kind="expect", item="list_orders", item_kind="query", path="app/orders.py",
         expected=["orders per shop per day: 50,000"], source="user")
    note(kind="exception", what="GET /orders is public", path="app/orders.py", line=1,
         why="demo data", topic="auth")
    result = changecontext.context(repo, paths=["app/orders.py"], remote=False)
    assert "50,000" in result["expected"][0]
    assert "demo data" in result["exceptions"][0]
    with pytest.raises(ValueError, match="inside this checkout"):
        changecontext.context(repo, paths=["../other"])


def test_cache_lifetimes_use_only_project_sources(repo):
    (repo / "app/cache.py").write_text("import redis\nr.set('orders:pending', '1', ex=60)\n")
    (repo / ".gitignore").write_text("private.py\n")
    (repo / "app/private.py").write_text("import redis\nr.set('private:data', '1', ex=60)\n")
    (repo.parent / "external.py").write_text("import redis\nr.set('outside:data', '1', ex=60)\n")
    (repo / "app/link.py").symlink_to(repo.parent / "external.py")
    result = changecontext.context(repo, paths=["app/orders.py"])
    assert "orders:pending" in result["text"]
    assert "private:data" not in result["text"] and "outside:data" not in result["text"]
