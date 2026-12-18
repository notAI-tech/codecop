import subprocess

import pytest
from typer.testing import CliRunner

from codecop import localprojects, mcpserver, mcptools, onboarding, siblings, worklog
from codecop.cli import app


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    paths = [tmp_path / name for name in ("store", "api", "sdk", "tools")]
    for path in paths:
        path.mkdir()
    return paths


def test_merge_whole_projects_and_detach(repos):
    store, api, sdk, tools = repos
    localprojects.group([store, api], "Shop")
    localprojects.group([sdk, tools], "Platform")
    onboarding.update(sdk, sharing={"paused": True})
    worklog.handle(tools, "codex", True, {"kind": "feature", "title": "Build SDK"})
    runner = CliRunner()
    args = ["project", "add-repo", "../sdk", "--path", str(api)]
    declined = runner.invoke(app, args, input="n\n")
    assert declined.exit_code and "Platform" in declined.output and "tools" in declined.output
    assert localprojects.members(sdk) == [sdk, tools]
    assert localprojects.members(store) == [store, api]
    confirmed = runner.invoke(app, args, input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    for path in repos:
        assert set(localprojects.members(path)) == set(repos)
        assert siblings.project_name(path) == "Shop"
    assert onboarding.state(sdk)["sharing"] == {"paused": True}
    assert "Build SDK" in worklog.handle(api, "", False, "project")[0]
    removed = runner.invoke(app, ["project", "remove-repo", "../tools", "--path", str(store)])
    assert removed.exit_code == 0, removed.output
    assert localprojects.members(tools) == [tools]
    assert "Build SDK" not in worklog.handle(api, "", False, "project")[0]
    assert "Build SDK" in worklog.handle(tools, "", False, "project")[0]
    assert tools not in siblings.paths_of(store, {"project": {"repos": ["../tools"]}})


def test_mcp_local_link_without_scan(repos):
    store, api, sdk, tools = repos
    server = mcpserver.Server(None, root=store, extended=True)

    def link(path, **kwargs):
        return mcptools.call(server, "note", {"project": {"action": "add", "path": path, **kwargs}})

    assert link("../api")["isError"]
    assert not link("../api", user_confirmed=True)["isError"]
    assert localprojects.members(api) == [api, store]
    localprojects.group([sdk, tools], "Platform")
    assert link("../sdk", user_confirmed=True)["isError"]
    assert not link("../sdk", user_confirmed=True, merge=True)["isError"]
    assert set(localprojects.members(tools)) == set(repos)
    assert not list(store.iterdir())
    inventory = siblings.load(store, None, config={"project": {"server": False}})
    assert {row["name"] for row in inventory.repos} == {"api", "sdk", "tools"}


def test_worktree_uses_same_project_and_separate_sharing(repos):
    store, api, sdk, tools = repos
    branch = store.parent / "experiment"
    for args in (["init", "-q"], ["-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "test", "--allow-empty"],
                 ["worktree", "add", "-q", "--detach", str(branch)]):
        subprocess.run(["git", "-C", str(store), *args], check=True)
    localprojects.group([store, api], "Shop")
    onboarding.update(store, sharing={"paused": True})
    assert localprojects.members(branch) == [branch, api]
    assert "sharing" not in onboarding.state(branch)
    localprojects.group([branch, sdk], "Shop")
    assert set(localprojects.members(api)) == {store, api, sdk}
    assert siblings.project_name(branch) == "Shop"


def test_collision_rolls_back_both_groups(repos):
    store, api, sdk, tools = repos
    other = tools / "api"
    other.mkdir()
    localprojects.group([store, api], "Shop")
    localprojects.group([sdk, other], "Shop")
    with pytest.raises(localprojects.MergeRequired):
        localprojects.group([store, sdk], "Shop")
    with pytest.raises(ValueError, match="distinct"):
        localprojects.group([store, sdk], "Shop", merge=True)
    assert localprojects.members(api) == [api, store]
    assert localprojects.members(other) == [other, sdk]
