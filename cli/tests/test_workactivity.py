"""Hook activity is aggregated locally without recording submitted content."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from codecop import workactivity as activity
from codecop.skillcli import skill_app


@pytest.fixture
def repo(monkeypatch, tmp_path):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CODECOP_HOSTED", raising=False)
    monkeypatch.delenv("CODECOP_ACTIVITY", raising=False)
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "sub").mkdir()
    return root


def event(root, turn="turn-private", session="session-private", kind="UserPromptSubmit"):
    return {"session_id": session, "cwd": str(root), "hook_event_name": kind, "prompt": "secret prompt",
            "last_assistant_message": "secret reply", **({"turn_id": turn} if turn else {})}


def gaps(seconds=0, count=0, longest=0, interruptions=0, duration=0):
    return dict(pause_seconds=seconds, pause_count=count, longest_pause_seconds=longest,
                interruption_seconds=duration, interruption_count=interruptions)


def test_prompt_activity(repo):
    prompt = event(repo / "sub")
    activity.record(prompt, 50)
    activity.record(prompt, 53)
    activity.record(event(repo, kind="Stop"), 90)
    activity.record(event(repo, turn="two"), 150)
    activity.record(event(repo, turn="three"), 165)
    activity.record(event(repo, turn="two", kind="Stop"), 180)
    assert activity.metrics(repo, 60, 195, "codex_cli_rs") == {
        "developer_turns": 3, "active_seconds": 75, "activity_basis": "hooks", **gaps(60, 1, 60)}
    assert not activity.metrics(repo, 100, 195, "codex")  # no initiating turn
    assert not activity.metrics(repo, 60, 195, "claude")
    assert not activity.metrics(repo, 60, 195, "unknown")
    raw = (activity.statedir.base() / "activity.db").read_bytes()
    for field in ("session_id", "turn_id", "prompt", "last_assistant_message", "cwd"):
        assert prompt[field].encode() not in raw


def test_only_complete_positive_gaps_within_the_session(repo):
    for idx, (start, stop) in enumerate([(1, 10), (20, 30), (30, 35), (38, 45), (1844, 1850), (3650, 3660), (7260, 7270)]):
        activity.record(event(repo, turn=str(idx)), start)
        activity.record(event(repo, turn=str(idx), kind="Stop"), stop)
    # No initial gap, zero-length gap, or tail after the final stop.
    assert activity.metrics(repo, 21, 8100, "codex") == {
        "developer_turns": 6, "active_seconds": 47, "activity_basis": "hooks",
        **gaps(1802, 2, 1799, 2, 5400)}


def test_missing_stop_cannot_establish_a_pause(repo):
    activity.record(event(repo, turn=None), 10)
    activity.record(event(repo, turn=None), 40)
    assert not activity.metrics(repo, 20, 50, "claude")
    activity.record(event(repo, turn="lost"), 10)
    activity.record(event(repo, turn="next"), 40)
    activity.record(event(repo, turn="next", kind="Stop"), 45)
    assert activity.metrics(repo, 20, 50, "codex") == {"developer_turns": 2, "activity_basis": "hooks"}


def test_ambiguous_and_long_sessions(repo):
    activity.record(event(repo), 100)
    assert activity.metrics(repo, 101, 6000, "codex") == {"developer_turns": 1, "activity_basis": "hooks"}
    activity.record(event(repo, session="other"), 150)
    assert activity.metrics(repo, 101, 210, "codex") == {}
    activity.record(event(repo, session="new"), 2 * activity.RETENTION)
    assert activity.metrics(repo, 100, 149, "codex") == {}


def test_claude_activity_omits_human_count(repo):
    activity.record(event(repo, turn=None), 10)
    activity.record(event(repo, turn=None, kind="Stop"), 40)
    activity.record(event(repo, turn=None), 100)
    assert activity.metrics(repo, 20, 105, "claude-code") == {
        "active_seconds": 25, "activity_basis": "hooks", **gaps(60, 1, 60)}


def test_claude_model_switch_does_not_count_as_activity(repo):
    prompt = event(repo, turn=None)
    activity.record(dict(prompt, hook_event_name="SessionStart", model="claude-opus-4"), 5)
    activity.record(prompt, 10)
    assert activity.metrics(repo, 15, 20, "claude")["model"] == "claude-opus-4"
    activity.record(dict(prompt, hook_event_name="PostModelSwitch", to_model="claude-sonnet-4"), 24)
    assert activity.metrics(repo, 15, 35, "claude") == {
        "model": "claude-sonnet-4", "active_seconds": 20, "activity_basis": "hooks", **gaps()}
    assert activity.metrics(repo, 15, 5000, "claude") == {"model": "claude-sonnet-4"}
    activity.record(dict(prompt, session_id="other"), 37)
    assert not activity.metrics(repo, 15, 40, "claude")


def test_secrets_never_enter_hook_journal(repo):
    key = "sk-" + "a" * 24
    activity.record(dict(event(repo), model=key), 10)
    assert "model" not in activity.metrics(repo, 10, 15, "codex")
    assert key.encode() not in (activity.statedir.base() / "activity.db").read_bytes()


def test_opt_out_and_ignored_events(repo, monkeypatch):
    activity.record(event(repo.parent), 1)
    activity.record({**event(repo), "agent_id": "subagent"}, 2)
    activity.record(event(repo, kind="PreToolUse"), 3)
    monkeypatch.setenv("CODECOP_ACTIVITY", "off")
    activity.record(event(repo), 4)
    assert not (activity.statedir.base() / "activity.db").exists()


@pytest.mark.parametrize("client, env, filename", [("codex", "CODEX_HOME", "hooks.json"),
                                                    ("claude", "CLAUDE_CONFIG_DIR", "settings.json")])
def test_manual_registration(monkeypatch, tmp_path, client, env, filename):
    monkeypatch.setenv(env, str(tmp_path))
    config = tmp_path / filename
    original = {"env": {"sample": 1}, "hooks": {"Stop": [{"hooks": [{"command": "existing"}]}]}}
    config.write_text(json.dumps(original))
    for extra in ([], [], ["--remove"]):
        result = CliRunner().invoke(skill_app, ["hooks", client, *extra])
        assert result.exit_code == 0, result.output
        if not extra:
            hooks = json.loads(config.read_text())["hooks"]
            assert len(hooks["Stop"]) == 2
            for kind in activity.CLAUDE_MODEL_EVENTS:
                assert (kind in hooks) == (client == "claude")
    assert json.loads(config.read_text()) == original
    config.write_text("{broken")
    assert CliRunner().invoke(skill_app, ["hooks", client]).exit_code != 0
    assert config.read_text() == "{broken"


def test_real_plugin_command(repo, tmp_path):
    plugin = Path(__file__).resolve().parents[2] / "plugins/codecop"
    hooks = json.loads((plugin / "hooks/hooks.json").read_text())["hooks"]
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text())
    special = json.loads((plugin / manifest["hooks"]).read_text())["hooks"]
    assert special == dict.fromkeys(activity.CLAUDE_MODEL_EVENTS, hooks["UserPromptSubmit"])
    command = tmp_path / "codecop-activity"
    command.write_text('#!/bin/sh\nexec "$TEST_PYTHON" -I -c "from codecop.workactivity import main; main()"\n')
    command.chmod(0o700)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
               CLAUDE_PLUGIN_ROOT=str(plugin), TEST_PYTHON=sys.executable)
    for kind in activity.EVENTS:
        result = subprocess.run(["sh", "-c", hooks[kind][0]["hooks"][0]["command"]], cwd=repo, env=env,
                                input=json.dumps(dict(event(repo, kind=kind), model="gpt-5")), text=True, capture_output=True, check=True)
        assert not result.stdout and not result.stderr
    assert (activity.statedir.base() / "activity.db").exists()
    with activity.closing(activity.sqlite3.connect(activity.statedir.base() / "activity.db")) as db:
        start, end = db.execute("SELECT min(at), max(at) FROM events").fetchone()
    measured = activity.metrics(repo, start, end, "codex")
    assert measured["developer_turns"] == 1 and measured["model"] == "gpt-5"
