import webbrowser

import pytest
from typer.testing import CliRunner

from codecop import cli, client


@pytest.mark.parametrize("other", ["--dry-run", "--resume"])
def test_conflicting_cancel_flags_never_contact_server(tmp_path, monkeypatch, other):
    monkeypatch.setattr(client, "load_upload_state", lambda *_: pytest.fail("read upload state"))
    result = CliRunner().invoke(cli.app, ["push", str(tmp_path), other, "--cancel"])
    assert result.exit_code == 2 and "cannot be combined" in result.output


def test_login_requires_a_valid_org_number(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(webbrowser, "open", lambda *_: True)
    monkeypatch.setattr(client.Client, "device_start", lambda *_: {"verification_uri": "https://example.test", "user_code": "X"})
    monkeypatch.setattr(client.Client, "device_poll", lambda *_: {
        "access_token": "demo", "user": {"email": "demo@example.test"},
        "orgs": [{"name": "One", "slug": "one"}, {"name": "Two", "slug": "two"}],
    })
    saved = []
    monkeypatch.setattr(client, "store_token", lambda *args: saved.append(args))
    result = CliRunner().invoke(cli.app, ["login", "--server", "https://example.test"], input="0\n3\n1\n")
    assert result.exit_code == 0, result.output
    assert client.load_settings()["org"] == "one"
    assert saved == [("https://example.test", "demo")]


def test_doctor_fails_if_installed_agent_is_not_configured(monkeypatch):
    from types import SimpleNamespace
    import subprocess
    from codecop import agent, engines, kinds, workevents

    issues = []
    monkeypatch.setattr(workevents, "setup_issue", lambda root, tag, text: issues.append(tag))
    monkeypatch.setattr(engines.base, "runtime_on_path", lambda name: name == "podman")
    monkeypatch.setattr(engines, "supported", lambda: ["postgres"])
    monkeypatch.setattr(kinds, "all_kinds", lambda: [])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="disk 1 1 9999999"))
    monkeypatch.setattr(agent, "RUNNERS", {})
    monkeypatch.setattr(agent, "status", lambda: dict(agent="codex", installed=True, ok=False,
                        how="missing credentials", provider="local", model="demo"))
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code == 1 and "missing credentials" in result.output
    assert issues == ["agent_config"]


def test_token_file_fallback_is_scoped_to_the_selected_server(tmp_path, monkeypatch):
    import sys
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("CODECOP_TOKEN", raising=False)
    monkeypatch.setitem(sys.modules, "keyring", None)
    client.store_token("one", "first")
    client.store_token("two", "second")
    assert client.load_token("one") == "first"
    client.forget_token("one")
    assert client.load_token("one") is None
    assert client.load_token("two") == "second"
