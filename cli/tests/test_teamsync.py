"""Optional sharing from an unconnected checkout."""
from copy import deepcopy

import pytest
from typer.testing import CliRunner

from codecop import localprojects, client, mcpserver, mcptools, onboarding, teamsync, worklog
from codecop.cli import app


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(client, "load_token", lambda _: "test")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "studio"})
    monkeypatch.setattr(client, "server_url", lambda _: "https://example.org")
    monkeypatch.setattr(worklog, "_git", lambda *args: {"git_user": "Private name"})
    calls = []

    def request(self, method, path, body=None, **kwargs):
        calls.append((method, path, deepcopy(body)))
        if "/projects?" in path:
            return {"slug": "app", "id": 42}
        if "/learnings" in path:
            return {"data": []} if method == "GET" else body["entry"]
        assert "/work?project=app&checkout=app&project_id=42" in path
        return body

    monkeypatch.setattr(client.Client, "request", request)
    return mcpserver.Server(None, root=root, extended=True), calls


def run(server, *args, answers="", code=0):
    result = CliRunner().invoke(app, ["sync", str(server.root), *args], input=answers)
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def task(server, title="Export", where=None):
    def write(**args):
        payload = {"work": args}
        if where:
            payload["where"] = where
        result = mcptools.call(server, "note", payload)
        assert not result["isError"], result
        return result["structuredContent"]["work"][0]["id"]
    key = write(title=title, kind="feature")
    return write(id=key, finish="done", tests_added=3, scenarios=[
        {"name": "Private test", "origin": "agent", "result": "passed"}])


def test_later_opt_in_and_preview(checkout):
    server, calls = checkout
    key = task(server)
    report = run(server, "--preview", "--history")
    assert key in report and "Private" not in report
    preview = mcptools.call(server, "context", {"sync": "preview"})
    assert preview["structuredContent"]["reports"][0]["id"] == key
    run(server, "--project", "app", "--include", "work", answers="n\n")
    assert not calls
    run(server, "--project", "app", "--include", "work", answers="y\n")
    assert len(calls) == 1
    task(server, "Next")
    assert len(calls) == 2 and calls[-1][2]["title"] == "Next"
    assert "Private" not in str(calls)
    run(server, "--history", answers="y\n")
    assert calls[-1][2]["id"] == key
    assert "2 sent" in run(server, "--history")
    assert len(calls) == 3
    run(server, "--disable")
    assert len(worklog.handle(server.root, "", False, "recent")[1]["work"]) == 2


def test_pause_offline_and_destination_change(checkout, monkeypatch):
    server, calls = checkout
    run(server, "--include", "work,testing", "--project", "app", answers="y\n")
    run(server, "--pause")
    task(server, "Paused")
    run(server, "--resume")
    with monkeypatch.context() as offline:
        offline.setattr(client.Client, "request", lambda *a, **kw: (_ for _ in ()).throw(client.ApiError(0, "offline", "")))
        key = task(server)
    assert "1 pending" in teamsync.status_text(server.root)
    with monkeypatch.context() as other:
        other.setattr(client, "load_settings", lambda: {"org": "other"})
        task(server, "Wrong team")
        run(server, code=1)
    task(server, "Personal", where="local")
    assert len(calls) == 1
    run(server)
    assert len(calls) == 2 and calls[-1][2]["id"] == key and calls[-1][2]["tests_added"] == 3
    assert "git_user" not in calls[-1][2]
    run(server, "--disable")
    task(server)
    assert len(calls) == 2


def test_learning_history_requires_distinct_consent(checkout):
    server, calls = checkout
    onboarding.save(server.root, {"key": "product"}, "Handles orders")
    run(server, "--include", "learnings", "--project", "app", "--history", answers="y\nn\n")
    task(server)
    assert not [p for m, p, _ in calls if m == "POST" and "/projects?" not in p]
    run(server, "--history", answers="y\n")
    assert calls[-1][1].endswith("/learnings/sync?project_id=42")
    assert calls[-1][2]["entry"]["text"] == "Handles orders"


def test_mcp_selective_import_and_local_exclusion(checkout):
    server, calls = checkout
    private = task(server, "Local only", where="local")
    first = task(server, "First")
    second = task(server, "Second")
    def manage(action, **args):
        return mcptools.call(server, "note", {"sync": dict(action=action, org="studio", server="https://example.org", **args)})
    assert manage("configure", project="app", categories=["work"])["isError"]
    assert not calls
    assert not manage("configure", user_confirmed=True, project="app", categories=["work"])["isError"]
    preview = mcptools.call(server, "context", {"sync": "preview"})
    assert {r["id"] for r in preview["structuredContent"]["reports"]} == {first, second}
    assert manage("import", user_confirmed=True, reports=[private])["isError"]
    assert not manage("import", user_confirmed=True, reports=[second])["isError"]
    assert len(calls) == 2 and calls[-1][2]["id"] == second
    assert not manage("pause", user_confirmed=True)["isError"]
    task(server)
    assert len(calls) == 2


def test_date_range_and_no_remote(checkout, monkeypatch):
    server, calls = checkout
    clock = iter([100000, 100010, 500000, 500010])
    with monkeypatch.context() as m:
        m.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
        task(server, "Early")
        key = task(server, "Later")
    run(server, "--include", "work", "--project", "app", "--since", "1970-01-04", answers="y\ny\n")
    assert len(calls) == 2 and calls[-1][2]["id"] == key
    server.settings["allow_team_sync"] = False
    task(server, "Offline")
    assert len(calls) == 2
    assert "Offline" not in run(server, "--preview")


def test_disable_cancels_unsent_reports(checkout, monkeypatch):
    server, calls = checkout
    run(server, "--include", "work", "--project", "app", answers="y\n")
    with monkeypatch.context() as offline:
        offline.setattr(client, "load_token", lambda _: None)
        task(server, "Unsent")
    assert "1 pending" in teamsync.status_text(server.root)
    run(server, "--disable")
    run(server, "--include", "work", "--project", "app", answers="y\n")
    assert len(calls) == 2
    assert "Unsent" in run(server, "--preview")


def test_work_started_before_consent_stays_local(checkout):
    server, calls = checkout
    started = worklog.handle(server.root, "codex", True, {"kind": "bug", "title": "Unfinished"})[1]["work"][0]
    run(server, "--include", "work", "--project", "app", answers="y\n")
    worklog.handle(server.root, "codex", True, {"id": started["id"], "finish": "blocked"})
    assert len(calls) == 1
    assert "Unfinished" in run(server, "--preview")


def test_private_note_never_offered_for_import(checkout):
    server, calls = checkout
    response = mcptools.call(server, "note", {"kind": "decision", "title": "Paging", "text": "Page orders.",
                                              "about": "file:web/orders.py", "where": "local"})
    assert not response["isError"]
    onboarding.save(server.root, {"key": "product"}, "Handles orders")
    preview = run(server, "--preview", "--include", "learnings")
    assert "Handles orders" in preview and "Page orders" not in preview
    assert not calls


def test_offer_project_and_reuse_destination(checkout):
    server, calls = checkout
    api = server.root.parent / "api"
    api.mkdir()
    localprojects.group([server.root, api], "Shop")
    key = task(server)
    output = run(server, answers="Commerce\nwork,testing\ny\nn\n")
    assert "Shop" in output and "api" in output and "Commerce" in output
    assert len(calls) == 1 and "project_name=Commerce" in calls[0][1]
    assert not onboarding.state(api).get("sharing")
    assert key in run(server, "--preview")
    other = mcpserver.Server(None, root=api, extended=True)
    output = run(other, answers="\nwork\ny\n")
    assert "studio/Commerce" in output
    assert len(calls) == 2 and "project_name=Commerce" in calls[1][1]
    assert onboarding.state(api)["sharing"]["categories"] == ["work"]
    assert onboarding.state(server.root)["sharing"]["categories"] == ["work", "testing"]


def test_project_sharing_keeps_future_members_local(checkout):
    server, calls = checkout
    api = server.root.parent / "api"
    worker = server.root.parent / "worker"
    api.mkdir()
    worker.mkdir()
    localprojects.group([server.root, api], "Shop")
    run(server, answers="\n\ny\ny\n")
    assert len(calls) == 2 and all("project_name=Shop" in path for _, path, _ in calls)
    localprojects.group([server.root, api, worker], "Shop")
    run(server)
    assert not onboarding.state(worker).get("sharing")
    assert "worker" in teamsync.status_text(api)
    assert len(calls) == 2


def test_project_offer_rejects_replaced_destination(checkout, monkeypatch):
    server, calls = checkout
    api = server.root.parent / "api"
    api.mkdir()
    localprojects.group([server.root, api], "Shop")
    run(server, "--project", "Commerce", "--include", "work", answers="y\n")
    monkeypatch.setattr(client.Client, "request", lambda *_a, **_kw: {"slug": "commerce", "id": 43})
    other = mcpserver.Server(None, root=api, extended=True)
    assert "project changed" in run(other, answers="\n\ny\n", code=1)
    assert not onboarding.state(api).get("sharing")


def test_conflicting_projects_need_explicit_destination(checkout, monkeypatch):
    server, calls = checkout
    api = server.root.parent / "api"
    worker = server.root.parent / "worker"
    api.mkdir()
    worker.mkdir()
    localprojects.group([server.root, api, worker], "Shop")
    for key, member in enumerate((api, worker)):
        onboarding.update(member, sharing=dict(server="https://example.org", org="studio",
                                               project_id=key, name=member.name))
    output = run(server, answers="New\n\ny\n")
    assert "different Teams projects" in output
    assert len(calls) == 1 and "project_name=New" in calls[0][1]
    run(server, "--disable")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "elsewhere"})
    output = run(server, answers="\n\ny\n")
    assert "different Teams projects" not in output
    assert "/elsewhere/projects?project_name=Shop" in calls[-1][1]
