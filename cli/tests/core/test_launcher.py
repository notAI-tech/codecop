import json
import sys
import tomllib
from pathlib import Path

import pytest

from codecop_core import home, signin, surface
from codecop_core.__main__ import main
from test_publish import commit, git


@pytest.fixture
def local(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODECOP_SERVER", "https://console.invalid")
    monkeypatch.delenv("CODECOP_TOKEN", raising=False)
    monkeypatch.setitem(sys.modules, "keyring", None)
    git(root, "init", "-q", "-b", "main")
    commit(root, "value = 1\n")
    git(root, "switch", "-qc", "feature")
    return root


def test_bootstrap(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["mcp", "--help"])
    assert exc.value.code == 0 and "--print-config" in capsys.readouterr().out
    assert main(["mcp", "--print-config"]) == 0
    output = capsys.readouterr()
    assert "codex mcp add" in output.err and "claude mcp add" in output.err
    config = json.loads(output.out)["mcpServers"]["codecop"]
    assert config["args"] == ["mcp"] and config["command"].endswith("codecop")
    version = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]["version"]
    assert main(["version"]) == 0 and capsys.readouterr().out.strip() == version
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0 and capsys.readouterr().out.strip() == version
    result = surface.handle(dict(jsonrpc="2.0", id=1, method="initialize"))["result"]
    assert result["serverInfo"]["version"] == version


def test_skill(local, capsys):
    agents = local / "AGENTS.md"
    agents.write_text("Keep this\n")
    assert main(["skill", "show"]) == 0
    text = capsys.readouterr().out
    for flags, base in (([], local.parent), (["--project"], local)):
        assert main(["skill", "install", "--agents-md", *flags]) == 0
        assert (base / ".claude/skills/codecop/SKILL.md").read_text() == text
    assert agents.read_text().startswith("Keep this\n")
    assert agents.read_text().count("<!-- codecop:begin") == 1


def test_device(local, monkeypatch, capsys):
    calls = []

    class Console:
        status = 200

        def __init__(self, host, port, timeout):
            assert host == "console.invalid"

        def request(self, method, path, body, headers):
            calls.append(path)
            self.payload = json.loads(body)

        def getresponse(self):
            return self

        def read(self, limit):
            if calls[-1].endswith("/code"):
                return b'{"device_code":"private","verification_uri":"https://console.invalid/go","user_code":"ABC"}'
            assert self.payload == {"device_code": "private"}
            return b'{"access_token":"example"}'

        def close(self):
            pass

    monkeypatch.setattr(signin.http.client, "HTTPSConnection", Console)
    assert main(["login"]) == 0
    line = capsys.readouterr().out
    assert "https://console.invalid/go" in line and "ABC" in line and "private" not in line
    assert main(["login", "--finish"]) == 0
    monkeypatch.delenv("CODECOP_SERVER")
    assert calls == ["/api/v1/device/code", "/api/v1/device/token"]
    assert signin.token(signin.server()) == "example"
    assert (signin.config() / "credentials.json").stat().st_mode & 0o077 == 0
    assert main(["logout"]) == 0 and signin.token(signin.server()) is None


def test_errors(local, monkeypatch, capsys):
    def error(args, reason):
        assert main(args) == 1
        output = capsys.readouterr()
        lines = (output.out + output.err).splitlines()
        assert len(lines) == 1 and reason in lines[0]

    error(["review"], "Nothing changed")
    error(["review", "--base", "missing"], "No base branch")
    monkeypatch.chdir(local.parent)
    error([], "Not a Git checkout")


def test_offline(local, monkeypatch, capsys):
    git(local, "remote", "add", "origin", "https://github.com/example/shop.git")
    commit(local, "value = 2\n")
    assert main(["sync", "connect", "team/shop", "--no-learnings"]) == 1
    assert "Not signed in" in capsys.readouterr().out
    monkeypatch.setenv("CODECOP_TOKEN", "example")

    def offline(*args):
        raise TimeoutError("private")

    monkeypatch.setattr(signin.http.client.HTTPSConnection, "request", offline)
    assert main(["sync", "now"]) == 1
    assert capsys.readouterr().out.splitlines() == ["Console unreachable. Check the connection and retry."]
    assert main(["review"]) == 0
    assert "Console unreachable" in capsys.readouterr().out
    assert main(["sync", "share", "--no-testing"]) == 0
    assert main(["sync", "status"]) == 0
    output = capsys.readouterr().out
    assert "learnings=off testing=off" in output and "Calls 1 in" in output
    store = home.open(local).store
    assert main(["sync", "disconnect"]) == 0
    assert home.open(local).store.destination == "local" and store.monitoring()
    assert main(["sync", "connect", "team/shop"]) == 1
    assert home.open(local).store.sharing() == store.sharing()


def test_status_and_note(local, capsys):
    assert main([]) == 0 and "No review yet" in capsys.readouterr().out
    commit(local, "value = 2\n")
    assert main(["review"]) == 0
    assert "preview_pr" in capsys.readouterr().out  # the hand-out, by a tool name and not by its wording
    assert main(["note", "--answers", "{}"]) == 0
    assert main([]) == 0
    assert "Calls 2 in" in capsys.readouterr().out
    (local / "cart.py").write_text("value = 3\n")
    assert main([]) == 0 and "Checkout changed" in capsys.readouterr().out
