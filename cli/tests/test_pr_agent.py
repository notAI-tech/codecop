"""Managed PRs stay on the local MCP server and respect the developer's routing choice."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from codecop import mcpserver, prcli, prprefs

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "codecop"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "code"
    (root / ".git").mkdir(parents=True)
    return root


def call(server, name, **args):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}})["result"]


def test_machine_preference_is_local_and_context_reflects_checkout(repo):
    server = mcpserver.Server(None, root=repo, extended=True)
    setup = call(server, "context", setup=True)["content"][0]["text"]
    assert "Managed GitHub PRs on (default)" in setup and "repository readers" in setup
    from codecop import localprojects
    assert localprojects.name(repo) == repo.name
    assert setup.splitlines()[-1].startswith("Inbox:")
    for args in [{"manage_prs": "false"}, {"manage_prs": True, "where": "hosted"}, {"manage_prs": True, "text": "note"}]:
        assert call(server, "note", **args)["isError"]
    assert prprefs.effective(repo) == (True, "default")
    assert not call(server, "note", manage_prs=True)["isError"]
    assert "Managed GitHub PRs on (machine)" in call(server, "context")["content"][0]["text"]
    prprefs.set_preference(repo, False)
    assert "routing off (checkout)" in call(server, "context", setup=True)["content"][0]["text"]
    assert prprefs.enabled(repo.parent)
    assert not call(server, "note", manage_prs=False)["isError"]
    assert not prprefs.enabled(repo.parent)


def test_pr_tools_dispatch_to_checkout_without_scan_or_cloud(repo, monkeypatch):
    calls = []

    def publish(root, **args):
        calls.append((root, args))
        return {"number": 42, "url": "https://github.com/example/shop/pull/42", "body": "long review", "warnings": ["No recording"]}
    monkeypatch.setattr(prcli, "publish", publish)
    server = mcpserver.Server(None, root=repo, extended=True)
    tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    for tool in tools:
        if tool["name"] in ("create_pr", "update_pr"):
            assert tool["annotations"]["openWorldHint"] and not tool["annotations"]["readOnlyHint"]
            assert "token" not in tool["inputSchema"]["properties"]
    for name, args in [
        ("create_pr", {"title": "Test", "summary": "Reject empty orders", "base": "main", "draft": True, "push": True}),
        ("update_pr", {"number": 42}),
    ]:
        result = call(server, name, **args)
        assert not result["isError"]
        assert "No recording" in result["content"][0]["text"]
        assert "/pull/42" in result["content"][0]["text"]
        assert "body" not in result["structuredContent"]
        assert calls[-1] == (repo.resolve(), args)
    for name, args in [
        ("create_pr", {"title": "Test"}),
        ("create_pr", {"title": "Test", "summary": "Fix", "push": "false"}),
        ("create_pr", {"title": "Test", "summary": "Fix", "number": 4}),
        ("update_pr", {}), ("update_pr", {"number": True}), ("update_pr", {"number": 0}),
        ("update_pr", {"number": 1, "token": "override"}),
    ]:
        assert call(server, name, **args)["isError"]
    assert len(calls) == 2


def test_plugin_guard_real_cli(repo, tmp_path):
    entry, = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]["PreToolUse"]
    assert entry["matcher"] == "^Bash$"
    cli = tmp_path / "codecop"
    cli.write_text('#!/bin/sh\nexec "$TEST_PYTHON" -m codecop.cli "$@"\n')
    cli.chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path) + ":/usr/bin:/bin", CLAUDE_PLUGIN_ROOT=str(PLUGIN),
               TEST_PYTHON=sys.executable, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

    def guard(command, tool="Bash"):
        event = {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(repo),
                 "tool_input": {"command": command}}
        got = subprocess.run(["/bin/sh", "-c", entry["hooks"][0]["command"]], env=env, cwd=repo,
                             input=json.dumps(event), capture_output=True, text=True, check=True, timeout=10)
        assert not got.stderr
        return got.stdout

    assert not guard("gh pr create")  # no usable GitHub origin
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/acme/shop.git"], check=True)
    prprefs.set_preference(repo, False)
    assert not guard("gh pr create")
    prprefs.set_preference(repo, None)
    output = json.loads(guard("gh pr create --body 'No sensitive text in the decision'"))["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny" and "create_pr" in output["permissionDecisionReason"]
    assert "sensitive" not in str(output)
    assert not guard("gh pr create", "Write")
    assert not guard("gh pr edit 42")
    assert not guard("echo 'gh pr create'")
    assert not guard("gh pr create --help")


@pytest.mark.parametrize("command,blocked", [
    ("git push -u origin feature && gh pr create --fill", True),
    ("GH_HOST=github.com gh pr create --draft", True),
    ("/usr/local/bin/gh -R org/repo pr create", False),
    ("gh pr create --repo elsewhere/project", False), ("gh pr create --head other:feature", False),
    ("cd . && gh pr create --title 'Fix'", True),
    ("gh pr view", False), ("gh pr create --dry-run", False), ("gh pr create-test", False),
    ("cat <<EOF\ngh pr create\nEOF", False), ("printf '%s' 'gh pr create'", False),
    ("gh pr edit --body 'gh pr create'", False),
])
def test_guard_matches_invocation_only(repo, command, blocked):
    from codecop.prguard import _target
    assert (_target(command, repo) is not None) is blocked


@pytest.mark.parametrize("flag", [True, False])
def test_saved_team_pr_refused_when_console_disabled(repo, flag):
    from codecop import onboarding
    onboarding.update(repo, team={"repo": "example/shop", "org": "example", "project": "shop", "server": "https://example.org"})
    argv = [sys.executable, "-m", "codecop.cli", "mcp", "--extended"]
    if flag:
        argv.append("--no-remote")
    else:
        (repo / "codecop.toml").write_text("[mcp]\nremote = false\n")
    msgs = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
            for i, (name, args) in enumerate([("create_pr", {"title": "Title", "summary": "Test"}), ("update_pr", {"number": 7})], 1)]
    got = subprocess.run(argv, cwd=repo, input="".join(json.dumps(m) + "\n" for m in msgs),
                         env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
                         text=True, capture_output=True, check=True, timeout=15)
    results = [json.loads(line)["result"] for line in got.stdout.splitlines()]
    assert len(results) == 2
    for result in results:
        assert result["isError"]
        text = result["content"][0]["text"]
        assert "console access is disabled" in text and "init --local" in text


def test_skipped_setup_still_creates_local_project(repo):
    from codecop import localprojects, onboarding
    onboarding.update(repo, offered=True)
    assert not onboarding.context(repo)
    assert localprojects.name(repo) == repo.name
    localprojects.group([repo], "Orders")
    assert not onboarding.context(repo)
    assert localprojects.name(repo) == "Orders"
    assert not onboarding.state(repo).get("sharing")
