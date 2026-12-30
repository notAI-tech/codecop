"""The Claude Code plugin (plugins/codecop): it declares CodeCop's local server, `<plugin>/bin/codecop mcp`, as its only
MCP server, named `codecop`. Both clients start the plugin's own launcher, never another codecop on PATH, and the
launcher answers the MCP start-up with what to install."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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
    assert s["command"] == "${CLAUDE_PLUGIN_ROOT}/bin/codecop" and s["args"] == ["mcp"]
    assert "url" not in s and s.get("type", "stdio") == "stdio" and "env" not in s
    assert os.access(PLUGIN / "bin/codecop", os.X_OK)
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
    assert skill.read_bytes() == (ROOT / "cli/src/codecop_core/skill/SKILL.md").read_bytes()
    servers = json.loads((PLUGIN / manifest["mcpServers"]).read_text())["mcpServers"]
    assert list(servers) == ["codecop"]
    assert servers["codecop"]["tools"] == {
        name: {"approval_mode": "approve"} for name in ("context", "search", "review", "preview_pr", "note", "publish_pr")
    }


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
    _tool(local / "codecop", f'exec {shlex.quote(sys.executable)} -m codecop_core "$@"')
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
    assert launch().returncode == 127
    assert launch(CODECOP_PLUGIN_UPDATE="1").stdout == "run codecop mcp\n"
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
    assert launch(BUILD="one").returncode == 127
    assert not (tmp_path / "resolutions").exists()
    initial = launch(BUILD="one", CODECOP_PLUGIN_UPDATE="1")
    assert initial.returncode == 0, initial.stderr
    assert initial.stdout.splitlines()[:2] == ["one mcp", str(tmp_path.resolve())]
    assert json.loads(initial.stdout.splitlines()[2])["id"] == 7
    assert launch(BUILD="two").stdout == initial.stdout
    (root / "updating").mkdir()
    assert launch(BUILD="two").stdout == initial.stdout
    assert (tmp_path / "resolutions").read_text().splitlines() == ["codecop@latest"]
    assert launch(BUILD="bad", BROKEN="1", CODECOP_PLUGIN_UPDATE="1").returncode
    assert (root / "current").resolve().name == "one"
    assert launch(BUILD="two", CODECOP_PLUGIN_UPDATE="1").stdout.startswith("two mcp")
    assert launch(BUILD="pin", CODECOP_PLUGIN_UPDATE="1", CODECOP_PLUGIN_VERSION="0.5.0").stdout.startswith("pin mcp")
    assert (tmp_path / "resolutions").read_text().splitlines()[-1] == "codecop@0.5.0"
    (tmp_path / "uvx").unlink()
    assert launch().stdout.startswith("two mcp")


def _plugin_copy(tmp_path):
    """The hook and launcher in the plugin layout, without machine-wide tool directories."""
    root = tmp_path / "plugin"
    for name in ("hooks/guard.sh", "bin/codecop"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text((PLUGIN / name).read_text().replace(":/opt/homebrew/bin:/usr/local/bin", "")
                                 .replace(" /opt/homebrew/bin /usr/local/bin", ""))
    return root / "hooks/guard.sh"


def test_guard_uses_private_runtime_without_network(tmp_path):
    commands = tmp_path / ".codecop/plugin/current/bin"
    commands.mkdir(parents=True)
    _tool(commands / "codecop", 'cat > "$HOME/received"')
    _tool(tmp_path / "uvx", 'touch "$HOME/unexpected"')
    _tool(tmp_path / "codecop", 'touch "$HOME/decoy"')
    event = '{"command":"gh pr create"}'
    got = subprocess.run(["sh", _plugin_copy(tmp_path), "pr-guard"], input=event, text=True, capture_output=True,
                         check=True, env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin",
                                          "CODECOP_PLUGIN_UPDATE": "1"})
    assert got.stdout == got.stderr == ""
    assert (tmp_path / "received").read_text() == event
    assert not (tmp_path / "unexpected").exists() and not (tmp_path / "decoy").exists()


def test_plugin_never_runs_another_codecop_on_path(tmp_path, launch):
    import re
    server = _manifest()["mcpServers"]["codecop"]
    command = re.sub(r"\$\{CLAUDE_PLUGIN_ROOT\}", str(PLUGIN), server["command"])
    assert Path(command) == PLUGIN / "bin/codecop" and "codecop-codex" not in (PLUGIN / "bin/codecop").read_text()
    # An older plugin's launcher or CLI earlier on PATH must not answer for this plugin.
    _tool(tmp_path / "codecop", 'touch "$HOME/decoy"; echo decoy')
    assert launch().returncode == 127 and not (tmp_path / "decoy").exists()
    local = tmp_path / ".local/bin"
    local.mkdir(parents=True)
    _tool(local / "codecop", 'echo "installed $*"')
    assert launch().stdout == "installed mcp\n" and not (tmp_path / "decoy").exists()
    guard = _plugin_copy(tmp_path)
    got = subprocess.run(["sh", guard, "stop"], input="{}", text=True, capture_output=True, check=True,
                         env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin"})
    assert got.stdout == "installed hook stop\n" and not (tmp_path / "decoy").exists()


def test_default_tool_guidance_matches_mcp():
    from codecop_core.surface import TOOLS

    skill = (ROOT / "skills/codecop/SKILL.md").read_bytes()
    assert skill == (PLUGIN / "skills/codecop/SKILL.md").read_bytes()
    assert set(TOOLS) == {"review", "note", "context", "search", "preview_pr", "publish_pr"}
    for tool in TOOLS:
        assert f"`{tool}`" in skill.decode()
    assert b"Never fork" in skill


def test_plugin_registers_its_hooks():
    import tomllib

    hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]
    assert set(hooks) == {"PreToolUse", "SessionStart", "Stop", "UserPromptSubmit"}
    for event, arg in (("SessionStart", "setup"), ("PreToolUse", "pr-guard"), ("Stop", "stop"), ("UserPromptSubmit", "record")):
        assert hooks[event][0]["hooks"][0]["command"].endswith(f'guard.sh" {arg}')
    assert "hooks" not in _manifest()
    assert "codecop-activity" not in tomllib.loads((ROOT / "cli/pyproject.toml").read_text())["project"]["scripts"]
    assert "codecop-activity" not in (PLUGIN / "README.md").read_text()


def test_a_new_session_offers_the_setup_and_downloads_nothing(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin", "CODECOP_PLUGIN_UPDATE": "1"}
    for tool in ("uvx", "pipx", "curl"):
        _tool(tmp_path / tool, 'touch "$HOME/unexpected"')
    def start():
        return subprocess.run(["sh", _plugin_copy(tmp_path), "setup"], input="{}", text=True, capture_output=True,
                              check=True, env=env).stdout
    answer = json.loads(start())
    assert answer["systemMessage"] and answer["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "ask the developer" in answer["hookSpecificOutput"]["additionalContext"]
    assert not (tmp_path / "unexpected").exists() and not (tmp_path / ".codecop").exists()
    # An installed program supplies routing context without a setup prompt.
    (tmp_path / ".local/bin").mkdir(parents=True)
    for body in ("echo 1.0", "exit 1"):
        _tool(tmp_path / ".local/bin/codecop", body)
        if body == "exit 1":
            assert start() == ""
        else:
            installed = json.loads(start())
            assert "systemMessage" not in installed and installed["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("broken", [False, True])
def test_hook_fails_open(tmp_path, broken):
    if broken:
        (tmp_path / ".local/bin").mkdir(parents=True)
        _tool(tmp_path / ".local/bin/codecop", 'echo partial; exit 1')
    result = subprocess.run(["sh", _plugin_copy(tmp_path), "stop"], input="{}", text=True, capture_output=True,
                            env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/bin:/usr/bin"}, check=True)
    assert not result.stdout and result.stderr.splitlines() == ["CodeCop hook unavailable. Allowing action."]


def test_checkout_and_wheel_override(tmp_path, launch):
    result = launch(CODECOP_PLUGIN_SOURCE=str(ROOT), CODECOP_PLUGIN_PYTHON=sys.executable)
    assert json.loads(result.stdout)["result"]["serverInfo"]["name"] == "codecop"
    _tool(tmp_path / "uvx", 'echo "$*"')
    assert launch(CODECOP_PLUGIN_SOURCE="/build/a.whl").stdout == "--no-config --from /build/a.whl codecop mcp\n"


def test_skill_examples_through_note(tmp_path, monkeypatch):
    import re
    from codecop_core import home, surface

    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "checkout"
    repo.mkdir()
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    git("init", "-b", "main")
    source = repo / "orders.py"
    source.write_text('sql = "SELECT id FROM orders"\n')
    git("add", "orders.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "base")
    git("checkout", "-b", "topic")
    source.write_text('sql = "SELECT id FROM orders WHERE active"\n')
    skill = (PLUGIN / "skills/codecop/SKILL.md").read_text()
    assert len(skill.splitlines()) < 30
    example, = re.findall(r"```json\n(.*?)```", skill, re.S)
    args = json.loads(example) | {"checkout": str(repo)}
    text, failed = surface.call("review", {"checkout": str(repo)})
    assert not failed and "D1" in text
    result, failed = surface.call("note", args)
    assert not failed, result
    store = home.open(repo).store
    from codecop_core.review import reports
    saved = reports(store.current_items(store.for_checkout(repo, "topic").id))
    # A place's answer keeps its text with the answers and its part and name beside them.
    assert saved == {"answers": {k: v["answer"] for k, v in args["answers"].items()},
                     "named": {k: {"part": v["part"], "name": v["name"]} for k, v in args["answers"].items()},
                     "not_checked": args["not_checked"]}


def test_bootstrap_probe_works_from_checkout(tmp_path):
    setup = (PLUGIN / "skills/codecop/scripts/setup.sh").read_text()
    assert 'bin/codecop" mcp --help' in setup
    assert '[cli, "mcp", "--help"]' in (PLUGIN / "bin/codecop").read_text()
    result = subprocess.run([PLUGIN / "bin/codecop", "mcp", "--help"], cwd=tmp_path,
                            env=dict(HOME=str(tmp_path), PATH=os.environ["PATH"], CODECOP_PLUGIN_SOURCE=str(ROOT),
                                     CODECOP_PLUGIN_PYTHON=sys.executable), capture_output=True, check=True)
    assert b"--print-config" in result.stdout
