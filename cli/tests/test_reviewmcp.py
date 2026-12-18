"""Exercise the default tools in a real unsynced checkout, without a scan or session."""
import subprocess

import pytest

from codecop import mcpserver


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                       cwd=root, check=True, capture_output=True)
    git("init", "-b", "release")
    (root / "orders.py").write_text("def add(a, b):\n    return a + b\n")
    git("add", ".")
    git("commit", "-m", "Initial")
    git("switch", "-c", "orders")
    (root / "README.md").write_text("Orders")
    git("add", ".")
    git("commit", "-m", "Document orders")
    (root / "orders.py").write_text("def add(a, b):\n    return a - b\n")
    return mcpserver.Server(None, root=root, remote=object())


def request(server, method="tools/call", **params):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def call(server, name, **args):
    result = request(server, name=name, arguments=args)["result"]
    assert not result["isError"], result
    return result["structuredContent"]


def test_default_no_legacy_or_remote_tools(server):
    init = request(server, "initialize")["result"]
    assert "review" in init["instructions"] and "note" not in init["instructions"]
    assert not init["capabilities"]["tools"]["listChanged"]
    catalog = {t["name"]: t for t in request(server, "tools/list")["result"]["tools"]}
    assert list(catalog) == ["context", "review", "preview_pr", "create_pr", "update_pr"]
    assert catalog["create_pr"]["inputSchema"]["required"] == ["preview_id"]
    assert not catalog["review"]["annotations"]["readOnlyHint"]
    assert request(server, name="scan")["error"]["code"] == -32602


def test_context_review_and_preview_different_snapshots(server):
    context = call(server, "context", goal="Change add", paths=["orders.py"], base="release")
    assert context["scope"]["base"] == "release"
    review = call(server, "review", mode="inspect")
    assert review["scope"]["base"] == "release" and review["scope"]["local_edits"] == 1
    assert review["untested"]
    repeat = call(server, "review", mode="inspect")
    assert repeat["cached"] and repeat["untested"] == review["untested"] and not repeat["changed"]
    (server.root / "orders.py").write_text("def add(a, b):\n    return a * b\n")
    assert call(server, "review", mode="status")["stale"]
    assert call(server, "review")["review_id"] != review["review_id"]
    preview = request(server, name="preview_pr", arguments={"title": "Orders"})["result"]
    assert not preview["isError"], preview
    data = preview["structuredContent"]
    assert data["excluded"] == 1 and data["base"] == "release"
    assert data["preview_id"] in preview["content"][0]["text"]


@pytest.mark.parametrize(("tool", "args"), [
    ("create_pr", {"title": "old", "summary": "do not publish"}),
    ("update_pr", {"number": 42}), ("create_pr", {"preview_id": "abc", "draft": "false"}),
    ("update_pr", {"preview_id": "abc", "push": True}), ("preview_pr", {"number": True}),
    ("review", {"mode": "inspect", "run_once": ["abc"]}), ("review", {"only": []}),
    ("review", {"pr": 42, "base": "main"}), ("review", {"run_once": "abc"}),
    ("context", {"paths": [None]}), ("review", "invalid"),
])
def test_invalid_input_never_dispatches(server, monkeypatch, tool, args):
    from codecop import changereview, prpreview
    for module, action in [(changereview, "review"), (changereview, "context"),
                           (prpreview, "publish"), (prpreview, "preview")]:
        monkeypatch.setattr(module, action, lambda *a, **kw: pytest.fail("invalid call reached action"))
    assert request(server, name=tool, arguments=args)["result"]["isError"]


def test_publish_only_by_preview(server, monkeypatch):
    from codecop import prpreview
    called = []
    monkeypatch.setattr(prpreview, "publish", lambda root, **args: called.append(args) or {"text": "ok"})
    call(server, "create_pr", preview_id="first", draft=True)
    call(server, "update_pr", preview_id="second")
    assert called == [dict(preview_id="first", draft=True, update=False, remote=server.review_remote),
                      dict(preview_id="second", update=True, remote=server.review_remote)]


def test_context_includes_opt_out(server):
    from codecop import prprefs
    prprefs.set_preference(server.root, False)
    result = call(server, "context")
    assert result["managed_prs"] == {"enabled": False, "source": "checkout"}
    assert "Automatic PR routing off" in result["text"]


def test_config_selects_catalog_explicitly(tmp_path):
    def args(**options):
        config = mcpserver.client_config(tmp_path / "out", tmp_path, "codecop", **options)
        return config["mcpServers"]["codecop"]["args"]
    assert args() == ["mcp", str(tmp_path)]
    assert args(extended=True) == ["mcp", str(tmp_path), "--extended", "--out", str(tmp_path / "out")]


def test_stale_permission_never_runs_changed_code(server, monkeypatch):
    from codecop import reviewchecks
    result = call(server, "review", base="release", mode="inspect")
    tokens = result["run_once"]
    assert tokens and result["next"]["requires_approval"]
    monkeypatch.setattr(reviewchecks, "run", lambda *a, **kw: pytest.fail("ran changed code"))
    (server.root / "orders.py").write_text("def add(a, b):\n    return b - a\n")
    failed = request(server, name="review", arguments={"run_once": tokens})
    assert failed["result"]["isError"]


def test_next_call_keeps_the_existing_pr(server, monkeypatch):
    from codecop import prpreview

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                                       cwd=server.root, text=True).strip()
    git("commit", "-am", "Change orders")
    pr = {"base": {"ref": "release", "sha": git("rev-parse", "release")},
          "head": {"sha": git("rev-parse", "HEAD")}}
    monkeypatch.setattr(prpreview, "get_pr", lambda *a: pr)
    result = call(server, "review", pr=42, mode="inspect")
    action = result["next"]
    assert action["tool"] == "review" and action["arguments"]["pr"] == 42
    assert action["requires_approval"] and action["arguments"]["run_once"]


def test_default_config_keeps_explicit_remote_choice(server, monkeypatch):
    import json
    from typer.testing import CliRunner
    from codecop import cli
    monkeypatch.chdir(server.root)
    result = CliRunner().invoke(cli.app, ["mcp", "--print-config", "--no-remote"])
    assert result.exit_code == 0, result.output
    args = json.loads(result.stdout)["mcpServers"]["codecop"]["args"]
    assert "--no-remote" in args and "--extended" not in args
