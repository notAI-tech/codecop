import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import agent, client, initcli, learnings, onboarding, siblings, statedir
from codecop.cli import app
from codecop.mcpserver import Server
from codecop.proofs import scope


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "orders.sql").write_text("CREATE TABLE orders(id int, tenant_id int);"
                                     "CREATE TABLE payments(id int, tenant_id int); SELECT * FROM orders;")
    return root


def run(root, *flags, answers=""):
    result = CliRunner().invoke(app, ["init", str(root), *flags], input=answers)
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def context(root, **args):
    response = Server(None, root=root).handle({"jsonrpc": "2.0", "method": "tools/call", "id": 1,
        "params": {"name": "context", "arguments": args}})["result"]
    assert not response["isError"], response
    return response["content"][0]["text"]


def test_offline_first_context_and_setup(repo, monkeypatch):
    monkeypatch.setattr(client, "load_token", lambda *a: pytest.fail("unnecessary login"))
    monkeypatch.setattr(agent, "get_runner", lambda *a: pytest.fail("unapproved model call"))
    assert "Offer CodeCop setup" in context(repo)
    assert "Offer CodeCop setup" not in context(repo)
    assert "tenant_id" in context(repo, setup=True)
    run(repo, "--local", "--no-map", answers="Take orders\n\n21,000\ny\n")
    assert "21,000" in context(repo, knowledge="")
    from codecop.proofs import expect
    assert expect.entries_of(repo)[0]["value"]["expected"]["lines"][0]["n"] == 21000
    assert "orders" in scope.stored(repo, with_console=False)
    assert "one sentence" not in run(repo, "--local", "--no-map")
    assert len(learnings.Store(repo, statedir.default_out(repo)).entries()) == 4
    assert list(repo.iterdir()) == [repo / "orders.sql"]


def test_autobuild_without_model(repo, monkeypatch):
    monkeypatch.setattr(agent, "get_runner", lambda *a: pytest.fail("unapproved model call"))
    run(repo, "--local", "--yes")
    assert (statedir.default_out(repo) / "archmap.json").exists()
    assert context(repo, architecture="orders")
    assert "grouped by" in context(repo, architecture="overview")
    assert "Reusing" in run(repo, "--local", "--yes")
    assert "one sentence" in context(repo, setup=True)


def test_related_checkout(repo):
    api = repo.parent / "api"
    api.mkdir()
    (api / "db.sql").write_text("CREATE TABLE members(id int);")
    (repo / "read.py").write_text('query("SELECT * FROM members")')
    assert "members" in context(repo, setup=True)
    run(repo, "--local", "--no-map", "--project", "shop", answers="../api\n?\n?\n?\ny\n")
    assert siblings.paths_of(api, {}) == [repo]
    assert siblings.project_name(api) == "shop"
    assert "members" not in context(repo, setup=True)


def test_exact_team_match_only(repo, monkeypatch):
    from codecop.proofs import push
    monkeypatch.setattr(client, "load_token", lambda *a: "stub")
    monkeypatch.setattr(push, "team_remote_name", lambda root: "company/app")
    rows = [{"full_name": "personal/app", "project": {"slug": "shop"}}]
    monkeypatch.setattr(client.Client, "request", lambda *a, **kw: {"data": rows})
    assert not onboarding.destination(repo, "https://example.org", "org")
    rows[0]["full_name"] = "company/app"
    assert onboarding.destination(repo, "https://example.org", "org")["project"] == "shop"
    rows *= 2
    assert not onboarding.destination(repo, "https://example.org", "org")


def test_paid_build_uses_estimate_after_one_confirmation(repo, monkeypatch):
    out = statedir.default_out(repo)
    out.mkdir(parents=True, exist_ok=True)
    (out / "archmap.json").write_text("{}")
    (out / "estimate.json").write_text(json.dumps({"steps": {"areas": {"calls": 1}}, "low_usd": .01, "high_usd": .03}))
    onboarding.update(repo, mapped=[str(repo)], seconds=3)
    monkeypatch.setattr(agent, "status", lambda: {"ok": True, "agent": "codex"})
    budgets = []
    monkeypatch.setattr(initcli, "build", lambda roots, out, seconds, budget: budgets.append(budget))
    run(repo, "--local", answers="?\n?\n?\nn\nn\n")
    assert not budgets
    output = run(repo, "--local", answers="?\n?\n?\n\ny\n")
    assert budgets == [.5] and "$0.03" in output
    onboarding.update(repo, enhanced=False)
    initcli.map_project([repo], {"agent": {"budget_usd": 0}}, {}, False, False)
    assert budgets == [.5]


def test_mcp_persists_only_recognized_origin(repo, monkeypatch):
    import subprocess
    from codecop import mcpserver
    monkeypatch.setattr(client, "load_token", lambda *a: "stub")
    rows = [{"full_name": "company/app", "project": {"slug": "shop"}}]
    monkeypatch.setattr(client.Client, "request", lambda *a, **kw: {"data": rows})
    monkeypatch.setattr(mcpserver, "serve", lambda *a, **kw: None)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:company/app.git"], cwd=repo, check=True)
    for url, matched in [("git@github.com:company/app.git", True), ("https://other.example/company/app", False),
                         ("https://github.com/company/app", True), ("/tmp/company/app", False)]:
        subprocess.run(["git", "remote", "set-url", "origin", url], cwd=repo, check=True)
        result = CliRunner().invoke(app, ["mcp", str(repo), "--org", "acme"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert bool(onboarding.state(repo).get("team")) == matched


def test_large_map_offers_overview_and_retries_incomplete_analysis(repo, monkeypatch):
    out = statedir.default_out(repo)
    out.mkdir(parents=True, exist_ok=True)
    (out / "archmap.json").write_text("{}")
    estimate = {"steps": {"areas": {"calls": 1, "low_usd": .05, "high_usd": .4},
                          "values": {"calls": 800}}, "low_usd": 20, "high_usd": 80}
    (out / "estimate.json").write_text(json.dumps(estimate))
    onboarding.update(repo, mapped=[str(repo)], seconds=3)
    monkeypatch.setattr(agent, "status", lambda: {"ok": True, "agent": "codex"})
    attempts = []
    def overview(out, cfg, cap, seconds, calls):
        attempts.append((cap, calls))
        return len(attempts) == 2
    monkeypatch.setattr(initcli, "group_areas", overview)
    for attempt in range(2):
        output = run(repo, "--local", answers="?\n?\n?\n\ny\n")
        assert "group entry points by purpose" in output
        assert bool(onboarding.state(repo).get("enhanced")) == bool(attempt)
    assert attempts == [(.5, 1), (.5, 1)]


def test_pr_preference_lifecycle(repo, monkeypatch):
    from codecop import prprefs
    monkeypatch.setattr(initcli, "ask", lambda *args: None)
    monkeypatch.chdir(repo)
    run(repo, "--local", "--yes", "--no-map")
    assert prprefs.effective(repo) == (None, "unset")
    assert "agent-created PRs" in run(repo, "--local", "--no-map", answers="\n")
    assert prprefs.effective(repo) == (True, "machine")
    assert "agent-created PRs" not in run(repo, "--local", "--no-map")
    (repo / ".git").mkdir()
    subdir = repo / "src"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    for args, expected in [(["off"], (False, "checkout")), (["inherit"], (True, "machine")),
                           (["off", "--global"], (False, "machine")), (["inherit", "--global"], (None, "unset"))]:
        result = CliRunner().invoke(app, ["pr", "preference", *args])
        assert result.exit_code == 0, result.output
        assert prprefs.effective(repo) == expected
    assert CliRunner().invoke(app, ["pr", "preference", "maybe"]).exit_code != 0


def test_team_pr_policy_checked_against_current_connection(repo, monkeypatch):
    from codecop import prprefs
    from codecop.proofs import push
    monkeypatch.setattr(client, "load_token", lambda *a: "stub")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "team"})
    monkeypatch.setattr(push, "team_remote_name", lambda root: "company/app")
    row = {"full_name": "company/app", "project": {"slug": "shop"}, "pr_body": True}
    monkeypatch.setattr(client.Client, "request", lambda *a, **kw: {"data": [row]})
    prprefs.set_preference(repo, False)
    team = onboarding.destination(repo, client.server_url(None))
    onboarding.update(repo, team=team)
    assert prprefs.effective(repo) == (True, "team")
    onboarding.update(repo, local=True)
    assert not prprefs.enabled(repo)
    onboarding.update(repo, local=False)
    row["pr_body"] = False
    assert onboarding.destination(repo, client.server_url(None)) == team
    assert prprefs.effective(repo) == (False, "checkout")
