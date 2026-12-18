"""Agent work logs run without a scan or account."""

import pytest

from codecop import localprojects, mcpserver, mcptools, worklog


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    server = mcpserver.Server(None, root=root, extended=True)
    server.client = "codex"
    return server


def write(server, **values):
    result = mcptools.call(server, "note", {"work": values})
    assert not result["isError"], result
    return result["structuredContent"]["work"][0]


def test_local_work(server, monkeypatch):
    clock = iter([100, 115, 137, 150])
    monkeypatch.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
    task = write(server, kind="bug", title="Empty exports")
    key = task["id"]
    write(server, id=key, phase="build")
    write(server, id=key, phase="test")
    result = write(server, id=key, finish="done", test_requests=1, scenarios=[
        {"name": "no rows", "origin": "developer", "result": "passed"},
        {"name": "missing header", "origin": "agent", "result": "failed"},
        {"name": "offline", "origin": "agent", "result": "skipped"},
    ])
    assert result["seconds"] == {"investigate": 15, "build": 22, "test": 13}
    assert result["elapsed_seconds"] == 50 and result["agent"] == "codex"
    assert result["basis"] == "agent-reported"
    again = mcpserver.Server(None, root=server.root, extended=True)
    detail = mcptools.call(again, "context", {"work": key})
    assert detail["structuredContent"]["work"] == [result]
    assert "agent 1/2 run, 0 passed" in detail["content"][0]["text"]
    assert not list(server.root.iterdir())
    other = mcpserver.Server(None, root=server.root.parent, extended=True)
    assert mcptools.call(other, "context", {"work": key})["isError"]
    assert mcptools.call(other, "context", {"work": "recent"})["structuredContent"]["work"] == []


def test_invalid_reports_are_atomic(server):
    assert mcptools.call(server, "note", {"work": {"kind": "bug", "title": "token=abc"}})["isError"]
    key = write(server, kind="feature", title="Export")["id"]
    for model in (None, "", 1, "a" * 101, "bad model", "sk-" + "b" * 25, "m\n"):
        assert mcptools.call(server, "note", {"work": {"id": key, "finish": "done", "model": model}})["isError"]
    for detail in ({"test_requests": -1}, {"scenarios": [{"name": "bad"}]}, {"prompt": "anything"}):
        assert mcptools.call(server, "note", {"work": {"id": key, "finish": "done", **detail}})["isError"]
    result = write(server, id=key, finish="blocked")
    assert result["test_requests"] is None
    assert mcptools.call(server, "note", {"work": {"id": key, "phase": "test"}})["isError"]
    assert mcptools.call(server, "context", {"work": key, "where": "hosted"})["isError"]


def test_teams_retry_without_leaking_reports_or_blocking_later_tasks(server, monkeypatch):
    from codecop import client, onboard_sync
    team = dict(server="https://example.invalid", org="one", project="shop", repo="owner/shop")
    monkeypatch.setattr(onboard_sync, "connected", lambda root, remote: team)
    monkeypatch.setattr(client, "load_token", lambda url: "test")
    online = False
    sent = []

    def request(self, method, path, body=None, **kw):
        if not online:
            raise client.ApiError(0, "unreachable", "")
        if method == "GET":
            return {"data": []}
        assert "/orgs/one/" in path
        if body["title"] == "Declined":
            raise client.ApiError(422, "invalid", "")
        assert body["model"] == "org/model:latest"
        sent.append(body["title"])
        return {**body, "uploaded_by": "Team member"}

    monkeypatch.setattr(client.Client, "request", request)
    local = write(server, kind="bug", title="Local")
    server.remote = object()
    for title in ["Declined", "Retry"]:
        task = write(server, kind="feature", title=title, model="org/model:latest")
        write(server, id=task["id"], finish="done")
    assert not sent
    online = True
    team["org"] = "two"
    assert worklog.handle(server.root, "codex", False, "recent", server.remote)[1]["work"] == []
    for key in [task["id"], local["id"]]:
        with pytest.raises(ValueError, match="Unknown"):
            worklog.handle(server.root, "codex", False, key, server.remote)
    team["org"] = "one"
    assert "Team member" in worklog.handle(server.root, "codex", False, "recent", server.remote)[0]
    assert sent == ["Retry"]
    online = False
    assert "Team member" in worklog.handle(server.root, "codex", False, task["id"], server.remote)[0]
    team["project"] = "another"
    assert worklog.handle(server.root, "codex", False, "recent", server.remote)[1]["work"] == []
    assert worklog.handle(server.root, "codex", False, "recent")[1]["work"] == [local]


def test_project_sessions_and_pull_requests(server, monkeypatch):
    import json
    import subprocess
    from typer.testing import CliRunner
    from codecop import localview
    from codecop.cli import app
    root = server.root
    other = root.parent / "web"
    other.mkdir()
    isolated = root.parent / "isolated"
    isolated.mkdir()
    localprojects.group([root, other], "store")
    localprojects.group([isolated], "store")
    for args in (["init", "-q", "-b", "feature/orders"], ["config", "user.name", "Dev"],
                 ["config", "user.email", "dev@example.test"], ["commit", "--allow-empty", "-m", "first"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    clock = iter([100, 120, 300, 335])
    monkeypatch.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
    first = write(server, kind="feature", title="Export orders", model="gpt-5")
    key = first["item_id"]
    assert first["branch"] == "feature/orders" and first["git_user"] == "Dev" and len(first["commit"]) == 40
    write(server, id=first["id"], finish="blocked", prs=[4], test_requests=1,
          scenarios=[{"name": "empty file", "origin": "developer", "result": "failed"}])
    peer = mcpserver.Server(None, root=other, extended=True)
    peer.client = "claude"
    second = write(peer, resume=key, phase="test", prs=[5], model="claude-opus-4")
    assert second["id"] != key and second["item_id"] == key and second["title"] == first["title"]
    write(peer, id=second["id"], finish="done", prs=[5, 6], test_requests=0,
          scenarios=[{"name": "large export", "origin": "agent", "result": "passed"}])
    result = mcptools.call(server, "context", {"work": "item:" + key})
    item, = result["structuredContent"]["items"]
    assert item["repos"] == ["repo", "web"] and [p["number"] for p in item["prs"]] == [4, 5, 6]
    assert item["elapsed_seconds"] == 55 and item["seconds"] == {"investigate": 20, "test": 35}
    assert item["test_requests"] == 1 and [r["origin"] for r in item["scenarios"]] == ["developer", "agent"]
    assert item["status"] == "done"
    assert [s["model"] for s in item["sessions"]] == ["gpt-5", "claude-opus-4"]
    assert "gpt-5, claude-opus-4" in CliRunner().invoke(app, ["work", str(other)]).output
    assert "web" in result["content"][0]["text"]
    with pytest.raises(ValueError, match="Unknown"):
        worklog.handle(isolated, "codex", True, {"resume": key})
    output = CliRunner().invoke(app, ["work", str(other), "--item", key, "--json"])
    assert json.loads(output.output)["items"] == [item]
    page = localview.build(other).read_text()
    assert "gpt-5" in page and "claude-opus-4" in page
    assert "feature/orders" in page and "large export" in page and "empty file" in page


def test_project_work_uses_exact_team_scope(server, monkeypatch):
    from codecop import client, onboard_sync
    server.remote = object()
    team = dict(server="https://example.invalid", org="one", project="shop", repo="owner/web")
    monkeypatch.setattr(onboard_sync, "connected", lambda root, remote: team)
    monkeypatch.setattr(client, "load_token", lambda url: "test")
    session = dict(id="f" * 16, item_id="f" * 16, repo="owner/worker", agent="claude", status="done", title="Review",
                   kind="feature", started=5, updated=10, seconds={"test": 5}, elapsed_seconds=5, prs=[11], uploaded_by="Dev")
    def request(self, method, path, body=None, **kw):
        assert method == "GET" and "/work/items?" in path
        return {"data": [{"project": "shop", "sessions": [session]}]}
    monkeypatch.setattr(client.Client, "request", request)
    new = write(server, resume=session["id"])
    assert new["title"] == "Review" and new["item_id"] == session["id"]
    items = worklog.handle(server.root, "", False, "project", server.remote, offline=True)[1]["items"]
    assert len(items[0]["sessions"]) == 2
    team["org"] = "two"
    assert not worklog.handle(server.root, "", False, "project", server.remote, offline=True)[1]["items"]
    assert not worklog.handle(server.root, "", False, "project")[1]["items"]


def test_observed_activity_rework_git_and_setup(server, monkeypatch):
    import json
    import subprocess
    from codecop import onboarding, workactivity, workevents
    root = server.root
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    f = root / "test_refunds.py"
    f.write_text("def test_existing(): pass\n")
    clock = iter([110, 130, 150, 180])
    monkeypatch.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
    monkeypatch.setattr(workevents, "time", type("Clock", (), {"time": lambda: 105}))
    workevents.setup_issue(root, "agent_install", "Configured agent missing from PATH")
    payload = dict(session_id="private_session", cwd=str(root), prompt="sensitive words")
    for at, turn, kind in [(103, "t1", "UserPromptSubmit"), (122, "t1", "Stop"), (129, "t2", "UserPromptSubmit")]:
        workactivity.record(dict(payload, hook_event_name=kind, turn_id=turn, model="gpt-5" if turn == "t1" else "gpt-5-mini"), at)
    row = write(server, kind="bug", title="Fix refunds")
    key = row["id"]
    assert row["events"][0]["tag"] == "agent_install"
    workevents.observe(server, "what_to_prove", {"structuredContent": {"regression_cases": [{"scenario": "private code"}]}})
    event = dict(kind="rework", tag="partial_refund", summary="Forgot shipping on refunds", status="open")
    write(server, id=key, phase="rework", events=[event])
    write(server, id=key, phase="test", events=[dict(event, status="resolved")])
    f.write_text("def test_existing(): assert True\ndef test_shipping(): pass\n")
    result = write(server, id=key, finish="done", model="gpt-5", developer_turns=7, turns={"initial": 1, "correction": 1},
                   tests_added=9, events=[dict(event, kind="suggestion", tag="regression", status="applied")])
    assert result["seconds"] == {"investigate": 20, "rework": 20, "test": 30}
    assert result["model"] == "gpt-5-mini"
    assert result["pause_count"] == 1 and result["longest_pause_seconds"] == result["pause_seconds"] == 7
    assert result["interruption_seconds"] == result["interruption_count"] == 0
    from codecop import localview
    assert "1 pause (7s total, 7s average, 7s longest)" in localview.build(root).read_text()
    assert result["developer_turns"] == 2 and result["active_seconds"] == 63 and result["activity_basis"] == "hooks"
    assert result["tests_added"] == 1 and result["tests_basis"] == "git"
    assert [e["status"] for e in result["events"]] == ["open", "applied", "resolved"]
    assert result["events"][1]["source"] == "codecop" and "regression scenario" in result["events"][1]["summary"]
    with onboarding.database() as db:
        assert not db.execute("SELECT * FROM work_baseline").fetchall()
    for private in ("private code", "private_session", "sensitive words", "test_shipping", "hashes"):
        assert private not in json.dumps(result)


def test_metrics_fallback_and_input_validation(server):
    key = write(server, kind="feature", title="Orders")["id"]
    bad = dict(kind="setup", tag="install", summary="token=abc", status="open")
    for data in ({"pause_seconds": 7}, {"interruption_count": 1}, {"tests_added": True}, {"developer_turns": -1}, {"turns": {"debug": 1}},
                 {"activity_basis": "hooks"}, {"events": [bad]}, {"events": [dict(bad, summary="Oops", source="codecop")]}):
        assert mcptools.call(server, "note", {"work": dict(data, id=key, finish="done")})["isError"]
    result = write(server, id=key, finish="done", tests_added=0, developer_turns=2)
    assert result["tests_added"] == 0 and result["developer_turns"] == 2
    assert result["tests_basis"] == result["turns_basis"] == "agent" and "active_seconds" not in result


def test_concurrent_sessions_use_union_of_times(server, monkeypatch):
    clock = iter([100, 115, 137, 150])
    monkeypatch.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
    first = write(server, kind="feature", title="Search")["id"]
    second = write(server, resume=first)["id"]
    write(server, id=first, finish="done")
    write(server, id=second, finish="done")
    item, = worklog.handle(server.root, "", False, "project")[1]["items"]
    assert item["elapsed_seconds"] == 50
    assert "active_seconds" not in item and "developer_turns" not in item and "pause_seconds" not in item


def test_repeated_attempts_and_tags(server):
    import json
    from codecop import workevents
    for _ in range(2):
        workevents.setup_issue(server.root, "path", "CLI missing from PATH")
    key = write(server, kind="bug", title="Handle retries", tags=["testing"])["id"]
    for _ in range(3):
        result = mcptools.call(server, "check_query", {"sql": "private query"})
        assert result["isError"]
    issue = dict(kind="retry", tag="fixture", attempts=4, status="resolved", summary="Missing test fixture")
    for patch in ({"tags": ["foo"]}, {"events": [dict(issue, attempts=0)]}):
        assert mcptools.call(server, "note", {"work": dict(id=key, finish="done", **patch)})["isError"]
    final = write(server, id=key, finish="done", tags=["refactor"], events=[issue])
    assert final["tags"] == ["bug_fix", "testing", "refactor"]
    assert [e["attempts"] for e in final["events"]] == [2, 3, 4]
    assert "private query" not in json.dumps(final)
    assert "events" not in write(server, kind="feature", title="Next")


@pytest.mark.parametrize("tool", ["what_to_prove", "create_pr", "update_pr"])
def test_review_suggestion_categories_and_resolution(server, monkeypatch, tool):
    import json
    key = write(server, kind="feature", title="Export orders")["id"]
    hints = [{"category": tag, "message": "private message", "path": "private/path"}
             for tag in ["simplify", "maintainability", "customer_message", "customer_message", "private tag"]]
    data = {"review_suggestions": [*hints, None, {"category": []}], "could_be_smaller": [{"id": "cs_one"}]}
    dispatch = mcptools._dispatch

    def fake_dispatch(server, name, args):
        if name == tool:
            return {"isError": False, "structuredContent": data}
        return dispatch(server, name, args)

    monkeypatch.setattr(mcptools, "_dispatch", fake_dispatch)
    mcptools.call(server, tool, {})
    events = write(server, id=key, phase="test")["events"]
    assert [e["tag"] for e in events] == ["simplify", "maintainability", "customer_message"]
    assert all(e["source"] == "codecop" and e["status"] == "open" for e in events)
    assert "private" not in json.dumps(events)
    outcomes = [dict(kind="suggestion", tag=e["tag"], summary="Agent wording", status=status)
                for e, status in zip(events, ["applied", "dismissed"])]
    write(server, id=key, events=outcomes)
    mcptools.call(server, tool, {})
    final = write(server, id=key, finish="done", prs=[42])["events"]
    assert final == [dict(e, status=status) for e, status in zip(events, ["applied", "dismissed", "open"])]


def test_session_gaps_survive_sync_without_counting_gaps_between_sessions(server, monkeypatch):
    from codecop import client, onboard_sync, workactivity
    team = dict(server="https://example.invalid", org="one", project="shop", repo="owner/shop")
    monkeypatch.setattr(onboard_sync, "connected", lambda root, remote: team)
    monkeypatch.setattr(client, "load_token", lambda url: "test")
    server.remote = object()
    posted = []

    def request(self, method, path, body=None, **kw):
        if method == "GET":
            return {"data": []}
        posted.append(body)
        return {**body, "uploaded_by": "Team member"}

    monkeypatch.setattr(client.Client, "request", request)
    clock = iter([10, 60, 5000, 6900, 7000])
    monkeypatch.setattr(worklog, "time", type("Clock", (), {"time": lambda: next(clock)}))
    (server.root / ".git").mkdir()
    for turn, (start, end) in enumerate([(5, 20), (30, 70), (5000, 5010), (5030, 5040), (6840, 6910)]):
        for when, kind in [(start, "UserPromptSubmit"), (end, "Stop")]:
            workactivity.record(dict(session_id="private", turn_id=str(turn), cwd=str(server.root),
                                     hook_event_name=kind), when)
    key = write(server, kind="feature", title="Delivery")["id"]
    write(server, id=key, finish="done")
    other = write(server, resume=key)["id"]
    write(server, id=other, finish="done")
    assert [body["pause_seconds"] for body in posted] == [10, 20]
    assert [body["interruption_seconds"] for body in posted] == [0, 1800]
    text, project = worklog.handle(server.root, "", False, "project", server.remote, offline=True)
    assert "2 pauses (30s total, 15s average, 20s longest) · 1 interruption (1800s total)" in text
    assert project["items"][0]["pause_count"] == 2
    write(server, resume=key)
    incomplete = worklog.handle(server.root, "", False, "project", server.remote, offline=True)[1]
    assert "pause_count" not in incomplete["items"][0]


def test_offline_team_work_never_syncs(server, monkeypatch):
    from codecop import onboard_sync

    team = dict(server="https://example.invalid", org="one", project="shop", repo="owner/shop")
    monkeypatch.setattr(onboard_sync, "connected", lambda root, remote: team)
    monkeypatch.setattr(worklog, "_sync", lambda *args: pytest.fail("Offline work attempted team sync"))

    def offline(value):
        return worklog.handle(server.root, "codex", isinstance(value, dict), value, remote=True, offline=True)[1]

    first, = offline({"kind": "feature", "title": "Offline exports"})["work"]
    closed, = offline({"id": first["id"], "finish": "done"})["work"]
    assert offline("recent")["work"] == [closed]
    assert offline(first["id"])["work"] == [closed]
    assert offline("project")["items"][0]["status"] == "done"
