"""The Claude Code plugin (plugins/codecop): it declares CodeCop's local server, `codecop mcp`, as its only MCP server,
named `codecop`, in the form a server added with `claude mcp add codecop -- codecop mcp` has (Claude Code starts the
same command once), and its stand-in command answers the MCP start-up with what to install."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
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


def _tool(path, source):
    path.write_text("#!/bin/sh\n" + source)
    path.chmod(0o755)


@pytest.fixture(params=["claude", "codex"])
def launch(tmp_path, request):
    config = json.loads((PLUGIN / "codex.mcp.json").read_text())["mcpServers"]["codecop"]
    script = (PLUGIN / "bin/codecop").read_text()
    assert config["args"] == ["-c", script, "codecop-codex", "mcp"]
    assert os.access(PLUGIN / "bin/codecop", os.X_OK)
    # Exclude machine-wide tools so tests never download packages.
    script = script.replace(":/opt/homebrew/bin:/usr/local/bin", "").replace(" /opt/homebrew/bin /usr/local/bin", "")
    stub = tmp_path / "launcher"
    stub.write_text(script)
    cmd = ["/bin/sh", str(stub), "mcp"]
    if request.param == "codex":
        cmd = [config["command"], "-c", script, *config["args"][2:]]
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}/.local/bin:{tmp_path}:/usr/bin:/bin"}
    return lambda **extra: subprocess.run(cmd, cwd=tmp_path, env={**env, **extra}, timeout=10,
                                          input='{"jsonrpc":"2.0","id":7,"method":"initialize"}\n',
                                          capture_output=True, text=True)


def test_standalone_plugin_starts_checkout_review_without_a_scan(tmp_path, launch):
    import shlex
    local = tmp_path / ".local/bin"
    local.mkdir(parents=True)
    _tool(local / "codecop", f'exec {shlex.quote(sys.executable)} -m codecop.cli "$@"')
    got = launch(PYTHONPATH=str(ROOT / "cli/src"))
    assert got.returncode == 0, got.stderr
    instructions = json.loads(got.stdout)["result"]["instructions"]
    assert "review" in instructions and "work=" not in instructions


def test_setup_requires_consent(tmp_path, launch):
    got = launch()
    assert got.returncode == 127
    answer = json.loads(got.stdout)
    assert answer["id"] == 7 and "set up" in answer["error"]["message"]
    setup = PLUGIN / "skills/codecop/scripts/setup.sh"
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin"}
    _tool(tmp_path / "curl", "touch uv.tar.gz")
    assert subprocess.run(["sh", setup], env=env).returncode == 2
    assert not (tmp_path / ".codecop").exists()
    result = subprocess.run(["sh", setup, "--yes"], env=env, capture_output=True)
    assert result.returncode != 0
    assert not list((tmp_path / ".codecop/plugin/bin").iterdir())


def test_existing_cli_and_pipx(tmp_path, launch):
    _tool(tmp_path / "pipx", 'echo "$*"')
    assert launch().stdout == "run codecop mcp\n"
    commands = tmp_path / ".local/bin"
    commands.mkdir(parents=True)
    _tool(commands / "codecop", 'echo "local $*"')
    _tool(tmp_path / "uvx", "exit 1")
    assert launch().stdout == "local mcp\n"


def _fake_uvx(home):
    # Execute the real activation code with a stand-in for uv's resolved environment.
    _tool(home / "uvx", f"""
echo "$3" >> "$HOME/resolutions"
mkdir -p "$PWD/$BUILD/bin"
printf '#!/bin/sh\nif [ "$2" = --help ]; then exit ${{BROKEN:-0}}; fi\necho %s "$@"\npwd\ncat\n' "$BUILD" > "$PWD/$BUILD/bin/codecop"
chmod +x "$PWD/$BUILD/bin/codecop"
exec "{sys.executable}" -I -c "import sys, os; sys.prefix=os.getcwd()+'/$BUILD'; $7"
""")


def test_cache_offline_updates_and_pin(tmp_path, launch):
    _fake_uvx(tmp_path)
    root = tmp_path / ".codecop/plugin"
    initial = launch(BUILD="one")
    assert initial.returncode == 0, initial.stderr
    assert initial.stdout.splitlines()[:2] == ["one mcp", str(tmp_path.resolve())]
    assert json.loads(initial.stdout.splitlines()[2])["id"] == 7
    assert launch(BUILD="two").stdout == initial.stdout
    os.utime(root / "checked", (1, 1))
    assert launch(BUILD="two", CODECOP_AUTO_UPDATE="0").stdout == initial.stdout
    assert (tmp_path / "resolutions").read_text().splitlines() == ["codecop@latest"]
    for broken in ("1", "0"):
        os.utime(root / "checked", (1, 1))
        assert launch(BUILD="two", BROKEN=broken).stdout == initial.stdout
        for _ in range(200):
            if (root / "checked").stat().st_mtime > 1 and not (root / "updating").exists():
                break
            time.sleep(0.01)
        else:
            pytest.fail("background refresh did not finish")
        assert (root / "current").resolve().name == ("one" if broken == "1" else "two")
    assert launch(BUILD="pin", CODECOP_PLUGIN_VERSION="0.5.0").stdout.startswith("pin mcp")
    assert (tmp_path / "resolutions").read_text().splitlines()[-1] == "codecop@0.5.0"
    (tmp_path / "uvx").unlink()
    assert launch().stdout.startswith("two mcp")


@pytest.mark.parametrize("hook,tool", [("activity", "codecop-activity"), ("guard", "codecop")])
def test_hooks_use_private_runtime_without_network(tmp_path, hook, tool):
    commands = tmp_path / ".codecop/plugin/current/bin"
    commands.mkdir(parents=True)
    _tool(commands / tool, 'cat > "$HOME/received"')
    _tool(tmp_path / "uvx", 'touch "$HOME/unexpected"')
    script = (PLUGIN / f"hooks/{hook}.sh").read_text().replace(":/opt/homebrew/bin:/usr/local/bin", "")
    event = '{"command":"gh pr create"}'
    got = subprocess.run(["sh", "-c", script], input=event, text=True, capture_output=True, check=True,
                         env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin"})
    assert got.stdout == got.stderr == ""
    assert (tmp_path / "received").read_text() == event
    assert not (tmp_path / "unexpected").exists()
