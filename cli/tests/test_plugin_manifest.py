"""The Claude Code plugin (plugins/codecop): it declares CodeCop's local server, `codecop mcp`, as its only MCP server,
named `codecop`, in the form a server added with `claude mcp add codecop -- codecop mcp` has (Claude Code starts the
same command once), and its stand-in command answers the MCP start-up with what to install."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "codecop"


def _manifest() -> dict:
    return json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())


def test_the_plugin_declares_the_local_server_and_exactly_one_server_named_codecop():
    m = _manifest()
    servers = m["mcpServers"]
    assert isinstance(servers, dict) and list(servers) == ["codecop"]
    s = servers["codecop"]
    assert s["command"] == "codecop" and s["args"] == ["mcp"] and "url" not in s and s.get("type", "stdio") == "stdio"
    # the stand-in comes last on PATH: an installed codecop always wins
    assert s["env"]["PATH"] == "${PATH}:${CLAUDE_PLUGIN_ROOT}/bin"
    assert not (PLUGIN / ".mcp.json").exists() and not (PLUGIN / ".claude-plugin" / ".mcp.json").exists()
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    assert [p["source"] for p in market["plugins"] if p["name"] == m["name"]] == ["./plugins/codecop"]


def test_the_stand_in_says_what_to_install_when_nothing_can_run_the_cli(tmp_path):
    stub = PLUGIN / "bin" / "codecop"
    assert os.access(stub, os.X_OK)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    if any(Path(d, t).exists() for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin") for t in ("codecop", "uvx", "pipx")):
        pytest.skip("this machine has codecop, uvx or pipx where the stand-in looks")
    init = json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}) + "\n"
    got = subprocess.run([str(stub), "mcp"], input=init, capture_output=True, text=True, env=env, timeout=20)
    assert got.returncode == 127
    answer = json.loads(got.stdout)
    assert answer["id"] == 0 and "install it with pipx" in answer["error"]["message"]
    # Claude Code replaces the command's name in the error it shows: the line it shows does not use it
    assert "codecop" not in answer["error"]["message"].lower()
    assert "pipx install codecop" in got.stderr


def test_codex_marketplace_ships_the_shared_skill_and_server():
    market = json.loads((ROOT / ".agents/plugins/marketplace.json").read_text())
    entry, = market["plugins"]
    assert ROOT / entry["source"]["path"] == PLUGIN
    manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
    assert market["name"] == entry["name"] == manifest["name"] == "codecop"
    assert entry["policy"]["authentication"] == "ON_USE"
    skill = PLUGIN / manifest["skills"] / "codecop/SKILL.md"
    # Codex drops symlinks when copying into its plugin cache.
    assert not skill.is_symlink()
    assert skill.read_bytes() == (ROOT / "cli/src/codecop/skill/SKILL.md").read_bytes()
    servers = json.loads((PLUGIN / manifest["mcpServers"]).read_text())["mcpServers"]
    assert list(servers) == ["codecop"]


@pytest.mark.parametrize("available,expected", [
    (["codecop", "uvx", "pipx"], "codecop mcp"),
    (["uvx", "pipx"], "uvx codecop mcp"),
    (["pipx"], "pipx run codecop mcp"),
    ([], "pipx install codecop"),
])
def test_codex_launcher(tmp_path, available, expected):
    config = json.loads((PLUGIN / "codex.mcp.json").read_text())["mcpServers"]["codecop"]
    # Exclude machine-wide tools so the test never downloads anything.
    script = config["args"][1].replace(":/opt/homebrew/bin:/usr/local/bin", "")
    for name in available:
        tool = tmp_path / name
        tool.write_text('#!/bin/sh\necho "${0##*/} $*"\npwd\n')
        tool.chmod(0o755)
    result = subprocess.run([config["command"], config["args"][0], script], cwd=tmp_path,
                            env={"PATH": str(tmp_path), "HOME": str(tmp_path)}, capture_output=True, text=True)
    if available:
        assert result.returncode == 0
        assert result.stdout.splitlines() == [expected, str(tmp_path.resolve())]
    else:
        assert result.returncode == 127 and expected in result.stderr
