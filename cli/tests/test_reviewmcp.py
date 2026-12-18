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
    assert all("checkout" in t["inputSchema"]["properties"] for t in catalog.values())
    assert set(catalog["review"]["inputSchema"]["properties"]) == {"base", "pr", "checkout", "setup"}
    assert not catalog["review"]["annotations"]["readOnlyHint"]
    assert not catalog["preview_pr"]["annotations"]["readOnlyHint"]
    assert request(server, name="scan")["error"]["code"] == -32602


def test_context_review_and_preview_different_snapshots(server):
    context = call(server, "context", goal="Change add", paths=["orders.py"], base="release")
    assert context["scope"]["base"] == "release"
    review = call(server, "review")
    assert review["scope"]["base"] == "release" and review["scope"]["local_edits"] == 1
    assert review["checkout"] == str(server.root.resolve())
    repeat = call(server, "review")
    assert repeat["cached"] and repeat["untested"] == review["untested"] and not repeat["changed"]
    (server.root / "orders.py").write_text("def add(a, b):\n    return a * b\n")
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
    ("review", {"mode": "inspect"}), ("review", {"run_once": ["abc"]}), ("review", {"only": []}),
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


def test_default_config_keeps_explicit_remote_choice(server, monkeypatch):
    import json
    from typer.testing import CliRunner
    from codecop import cli
    monkeypatch.chdir(server.root)
    result = CliRunner().invoke(cli.app, ["mcp", "--print-config", "--no-remote"])
    assert result.exit_code == 0, result.output
    args = json.loads(result.stdout)["mcpServers"]["codecop"]["args"]
    assert "--no-remote" in args and "--extended" not in args


@pytest.fixture
def linked(server, tmp_path):
    other = tmp_path / "linked repo"
    subprocess.run(["git", "worktree", "add", "-b", "billing", str(other)], cwd=server.root,
                   check=True, capture_output=True)
    (other / "nested").mkdir()
    return other.resolve()


def test_linked_review_and_preview(server, linked):
    from codecop import prprefs

    prprefs.set_preference(linked, False)
    (linked / "local.md").write_text("local")
    args = {"checkout": str(linked / "nested"), "base": "release"}
    context = call(server, "context", **args)
    assert context["managed_prs"] == {"enabled": False, "source": "checkout"}
    assert context["checkout"] == str(linked)
    result = request(server, name="review", arguments=args)["result"]
    assert str(linked) in result["content"][0]["text"]
    review = result["structuredContent"]
    assert review["branch"] == "billing" and review["scope"]["local_files"] == ["local.md"]
    original = call(server, "context", checkout=str(server.root), base="release")
    assert original["scope"]["local_files"] == ["orders.py"]
    preview = call(server, "preview_pr", **args)
    assert preview["checkout"] == str(linked) and preview["branch"] == "billing"
    for tool in ("create_pr", "update_pr"):
        wrong = {"preview_id": preview["preview_id"], "checkout": str(server.root)}
        error = request(server, name=tool, arguments=wrong)["result"]
        assert error["isError"] and "No matching preview" in error["content"][0]["text"]


def test_ambiguous_unrelated_and_stale(server, linked, tmp_path, monkeypatch):
    from codecop import changereview

    monkeypatch.setattr(changereview, "review", lambda *a, **kw: pytest.fail("unexpected dispatch"))
    other = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(server.root), str(other)], check=True)
    sub = linked / "nested"
    subprocess.run(["git", "init", "-q", str(sub)], check=True)
    for args in [{}, {"checkout": "."}, {"checkout": str(other)}, {"checkout": str(sub)}]:
        result = request(server, name="review", arguments=args)["result"]
        assert result["isError"] and "checkout" in result["content"][0]["text"]
    linked.rename(tmp_path / "moved")
    assert request(server, name="review", arguments={"checkout": str(linked)})["result"]["isError"]
    subprocess.run(["git", "init", "-q", str(linked)], check=True)
    assert request(server, name="review", arguments={"checkout": str(linked)})["result"]["isError"]


def test_cross_worktree_remote_cannot_be_reenabled(server, linked, monkeypatch):
    from codecop import cli, prpreview

    calls = []
    monkeypatch.setattr(prpreview, "publish", lambda root, **args: calls.append((root, args)) or {"text": "ok"})
    monkeypatch.setattr(cli, "load_config", lambda path: {"mcp": {"remote": False}})
    call(server, "create_pr", preview_id="first", checkout=str(linked))
    server.review_remote = False
    monkeypatch.setattr(cli, "load_config", lambda path: {"mcp": {"remote": True}})
    call(server, "update_pr", preview_id="second", checkout=str(linked))
    assert calls == [(linked, dict(preview_id="first", update=False, remote=False)),
                     (linked, dict(preview_id="second", update=True, remote=False))]


def test_server_does_not_follow_replaced_launch_repo(server):
    server.root.rename(server.root.with_name("old"))
    subprocess.run(["git", "init", "-q", str(server.root)], check=True)
    error = request(server, name="context", arguments={"checkout": str(server.root)})["result"]
    assert error["isError"] and "Restart CodeCop" in error["content"][0]["text"]


def test_guard_routes_workdir(server, linked, monkeypatch, capsys):
    import io
    import json
    from codecop import prguard, prprefs

    subprocess.run(["git", "remote", "add", "origin", "https://github.com/example/repo.git"],
                   cwd=server.root, check=True)
    prprefs.set_preference(server.root, False)
    prprefs.set_preference(linked, True)
    event = {"cwd": str(server.root), "hook_event_name": "PreToolUse", "tool_name": "Bash",
             "tool_input": {"workdir": str(linked / "nested"), "command": "gh pr create"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    prguard.guard()
    reason = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecisionReason"]
    assert json.dumps(str(linked)) in reason


def test_stdio_keeps_followups_in_the_selected_checkout(server, linked, monkeypatch):
    import io
    import json
    from codecop import changereview

    def review(root, *, pr):
        assert root == linked and pr == 15
        return {"text": "Reviewed", "next": {"tool": "preview_pr", "arguments": {"number": pr}}}

    monkeypatch.setattr(changereview, "review", review)
    calls = [{"jsonrpc": "2.0", "id": i, "method": "tools/call",
              "params": {"name": "review", "arguments": args}}
             for i, args in enumerate([{}, {"pr": 15, "checkout": str(linked)}])]
    out = io.StringIO()
    mcpserver.serve(None, stdin=io.StringIO("\n".join(map(json.dumps, calls))), stdout=out, root=server.root)
    ambiguous, selected = [json.loads(line)["result"] for line in out.getvalue().splitlines()]
    assert ambiguous["isError"]
    assert selected["structuredContent"]["next"]["arguments"] == {"checkout": str(linked), "number": 15}
