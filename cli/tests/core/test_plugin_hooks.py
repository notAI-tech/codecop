import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from codecop_core import surface

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = ROOT / "plugins/codecop"


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    root = tmp_path / "project"
    root.mkdir()
    for args in (["init", "-b", "main"], ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                          "commit", "--allow-empty", "-m", "base"], ["checkout", "-b", "topic"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    (root / "list.py").write_text('query = "SELECT id FROM orders"\n')
    return root


def invoke(root, event, **env):
    hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]
    cmd = hooks[event["hook_event_name"]][0]["hooks"][0]["command"]
    result = subprocess.run(["sh", "-c", cmd], cwd=root, text=True, capture_output=True, check=True,
                            input=json.dumps(dict(event, cwd=str(root), session_id="session")),
                            env=dict(HOME=str(root.parent), PATH=os.environ["PATH"], CLAUDE_PLUGIN_ROOT=str(PLUGIN),
                                     CODECOP_CORE_HOME=str(root.parent / "state"), CODECOP_PLUGIN_SOURCE=str(ROOT),
                                     CODECOP_PLUGIN_PYTHON=sys.executable, **env))
    assert not result.stderr
    return json.loads(result.stdout) if result.stdout else {}


@pytest.mark.parametrize("extra", [{"permission_mode": "default", "transcript_path": "/tmp/session"},
                                  {"turn_id": "turn", "last_assistant_message": "done"}])
def test_stop(checkout, extra):
    event = dict(extra, hook_event_name="Stop", stop_hook_active=False)
    assert not invoke(checkout, event)
    result, failed = surface.call("review", {"checkout": str(checkout)})
    assert not failed, result
    assert not invoke(checkout, event, CODECOP_SECOND_LOOK="1")
    assert not invoke(checkout, dict(event, agent_id="child"))
    held = invoke(checkout, event)
    # Codex continues on decision/reason; Claude Code takes additionalContext as feedback, not as a hook error.
    if "turn_id" in extra:
        assert held["decision"] == "block" and "Call note" in held["reason"]
    else:
        assert "decision" not in held and held["hookSpecificOutput"] == {
            "hookEventName": "Stop", "additionalContext": "Missing review text and second look. Call note with the reports or what blocked you."}
    event["stop_hook_active"] = True
    assert not invoke(checkout, event)
    assert not invoke(checkout, event)


@pytest.mark.parametrize("tool", ["Bash", "shell_command"])
@pytest.mark.parametrize("cmd", ["gh pr create", "gh pr edit 2", "gh api -X POST repos/a/b/pulls",
                                 "gh api repos/{owner}/{repo}/pulls/2 --method PATCH -f title=test"])
def test_guard(checkout, tool, cmd):
    event = dict(hook_event_name="PreToolUse", tool_name=tool, tool_input={"command": cmd})
    decision = invoke(checkout, event)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "review" in decision["permissionDecisionReason"]
    assert not invoke(checkout, dict(event, tool_input={"command": "gh api repos/a/b/pulls"}))


def test_repository_opt_out(checkout, monkeypatch):
    from codecop_core import home, hooks, scope

    rt = home.open(checkout)
    git = scope._git

    def disabled(root, *args):
        if args[0] == "config":
            assert "--local" in args and args[-1] == "codecop.managePRs"
            return b"false\n"
        return git(root, *args)

    monkeypatch.setattr(scope, "_git", disabled)
    event = dict(hook_event_name="PreToolUse", tool_name="exec_command", tool_input={"cmd": "gh pr create"})
    assert not hooks.gate(rt, event).block


def run_hook(root, event, stdin):
    hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]
    cmd = hooks[event][0]["hooks"][0]["command"]
    return subprocess.run(["sh", "-c", cmd], cwd=root, text=True, capture_output=True, input=stdin,
                          env=dict(HOME=str(root.parent), PATH=os.environ["PATH"], CLAUDE_PLUGIN_ROOT=str(PLUGIN),
                                   CODECOP_CORE_HOME=str(root.parent / "state"), CODECOP_PLUGIN_SOURCE=str(ROOT),
                                   CODECOP_PLUGIN_PYTHON=sys.executable))


def test_prompt_hook_records_the_developer_only(checkout):
    from codecop_core import home
    said = home.said_file(checkout)
    # Broken input, no prompt, an agent's report or a subagent's turn: nothing written, nothing printed, exit 0.
    for stdin in ("not json", "[]", json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout)}),
                  # A background agent reporting back comes as a prompt of its own: not the developer's.
                  json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout), "session_id": "s1",
                              "prompt": "<task-notification>\n<task-id>a1</task-id>\n<result>Checked.</result>\n</task-notification>"}),
                  json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout), "prompt": "go", "agent_id": "a1"}),
                  json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout.parent), "prompt": "not a checkout"})):
        result = run_hook(checkout, "UserPromptSubmit", stdin)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", ""), stdin
        assert not said.exists()
    for event in ({"session_id": "s1", "prompt": "Keep the limit at 50"}, {"session_id": "s2", "turn_id": "t", "prompt": "Yes for all"}):
        result = run_hook(checkout, "UserPromptSubmit", json.dumps(dict(event, hook_event_name="UserPromptSubmit", cwd=str(checkout))))
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    rows = [json.loads(line) for line in said.read_text().splitlines()]
    assert [(r["session"], r["branch"], r["text"]) for r in rows] == [("s1", "topic", "Keep the limit at 50"), ("s2", "topic", "Yes for all")]
    assert oct(said.stat().st_mode & 0o777) == "0o600" and not said.is_relative_to(checkout)
    assert not list((checkout.parent / "state").glob("*.sqlite3"))  # no CodeCop store made in a repository without one
    # The decisions look switched off for the project: nothing more is kept.
    from codecop_core.contracts import Checks
    home.open(checkout).store.save_checks(Checks(("decisions",)))
    result = run_hook(checkout, "UserPromptSubmit", json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout),
                                                                "session_id": "s3", "prompt": "Do not keep this"}))
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert len(said.read_text().splitlines()) == 2


def test_status_line_at_the_end_of_a_turn_only_when_new(checkout):
    """When the main session's turn ends and the Stop hook does not hold the agent back, the plugin prints one line for
    the developer's screen as the only field (never context for the agent); nothing when it holds the agent back, when
    the line is the one shown last, in a subagent's stop, or once switched off."""
    from codecop_core import home
    from codecop_core.contracts import Checks
    event = dict(hook_event_name="Stop", stop_hook_active=False, turn_id="turn")
    assert not surface.call("review", {"checkout": str(checkout), "base": "main"})[1]
    surface.call("note", {"checkout": str(checkout), "review": "Draft",
                          "findings": {"component": "x", "title": "Wrong total", "state": "open"}})
    held = invoke(checkout, event)
    assert held["decision"] == "block" and "systemMessage" not in held  # held back for the second look: no line
    shown = invoke(checkout, dict(event, stop_hook_active=True))
    assert set(shown) == {"systemMessage"} and shown["systemMessage"].startswith("CodeCop ·")
    assert not invoke(checkout, event)  # the same line again: nothing
    surface.call("note", {"checkout": str(checkout), "findings": {"component": "x", "title": "Wrong total", "state": "fixed"}})
    assert not invoke(checkout, dict(event, agent_id="child"))
    store = home.open(checkout).store
    store.save_checks(Checks(("status_line",)))
    assert not invoke(checkout, event)
    store.save_checks(Checks(()))
    assert set(invoke(checkout, event)) == {"systemMessage"}


def test_a_prompt_that_names_a_function_puts_its_code_in_front_of_the_agent(checkout):
    """A typed prompt that names a function the repository defines: once the index is built apart (a new checkout's
    first prompts may get nothing), one JSON object with the code for the agent and one line for the developer; the
    same code not twice in a session; nothing for plain words, for a subagent, or once switched off; the message
    recorded every time; nothing written inside the checkout; nothing printed on the way reaches the client."""
    import time
    from codecop_core import home
    from codecop_core.contracts import Checks
    (checkout / "orders.py").write_text("def total_price(items):\n    return sum(i.price for i in items)\n\n\n"
                                        "def ship_order(order):\n    order.shipped = True\n    return order\n")
    subprocess.run(["git", "add", "-A"], cwd=checkout, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "orders"], cwd=checkout, check=True)

    def prompt(text, session="session", **extra):
        stdin = json.dumps(dict(extra, hook_event_name="UserPromptSubmit", cwd=str(checkout), session_id=session, prompt=text))
        result = run_hook(checkout, "UserPromptSubmit", stdin)
        assert (result.returncode, result.stderr) == (0, "")
        return json.loads(result.stdout) if result.stdout else {}
    said = lambda: len(home.said_file(checkout).read_text().splitlines()) if home.said_file(checkout).exists() else 0
    # The prompt never waits for the index: ask in fresh sessions until the build apart has ended.
    until, n = time.monotonic() + 60, 0
    while not prompt("Why does total_price ignore the discount?", session=f"warm{n}"):
        assert time.monotonic() < until, "the index was never built"
        n += 1
        time.sleep(0.2)
    before = said()
    first = prompt("Why does total_price ignore the discount?")
    assert set(first) == {"systemMessage", "hookSpecificOutput"} and "prompt_code" in first["systemMessage"]  # the switch, once
    assert first["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "return sum(i.price for i in items)" in first["hookSpecificOutput"]["additionalContext"]
    assert not prompt("Why does total_price ignore the discount?")  # already in front of the agent this session
    assert not prompt("Tidy up the wording of the readme, please")
    assert not prompt("Where is the order shipped?")  # plain words: nothing, even when they name a definition
    assert not prompt("Look at ship_order", agent_id="child") and not prompt("Look at ship_order", agent_type="Explore")
    # Without a session id nothing is kept: no history shared with other sessions, nothing written.
    alone = json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout), "prompt": "Why does total_price ignore it?"})
    assert all(json.loads(run_hook(checkout, "UserPromptSubmit", alone).stdout or "{}") for _ in range(2))
    store = home.open(checkout).store
    store.save_checks(Checks(("prompt_code",)))
    assert not prompt("Look at ship_order")
    store.save_checks(Checks(()))
    later = prompt("Look at ship_order")
    assert "order.shipped = True" in later["hookSpecificOutput"]["additionalContext"]
    assert later["systemMessage"] and "prompt_code" not in later["systemMessage"]
    assert said() == before + 9  # every prompt recorded as record() decides (an agent_id's is not)
    status = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=checkout, capture_output=True, text=True, check=True)
    assert status.stdout == ""
    # Whatever the search or a process it starts prints, the client reads one JSON object and nothing else.
    noisy = ("import os, sys; sys.path.insert(0, sys.argv[1]); from codecop_core import hooks, search; real = search.frontload\n"
             "def frontload(*a, **k):\n    print('noise'); os.write(1, b'more noise'); os.system('echo child noise')\n"
             "    return real(*a, **k)\n"
             "search.frontload = frontload; sys.exit(hooks.main(['record']))")
    result = subprocess.run([sys.executable, "-c", noisy, str(ROOT / "cli/src")], cwd=checkout, text=True, capture_output=True,
                            input=json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(checkout), "session_id": "noisy",
                                              "prompt": "Why does total_price ignore the discount?"}),
                            env=dict(os.environ, HOME=str(checkout.parent), CODECOP_CORE_HOME=str(checkout.parent / "state")))
    assert result.returncode == 0 and set(json.loads(result.stdout)) == {"systemMessage", "hookSpecificOutput"}
