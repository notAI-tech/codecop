"""End-to-end preview and publication against a real checkout and an offline GitHub transport."""
import json

import pytest
from typer.testing import CliRunner

from codecop import cicmd, cli, prcli, prpreview, reviewchecks
from codecop.proofs import change
from test_prcli import checkout, remote  # noqa: F401


def test_preview_private_exact_and_retry(remote, monkeypatch):
    root, gh = remote
    runner = CliRunner()
    (root / "private.txt").write_text("private file")
    monkeypatch.setattr(reviewchecks, "run", lambda *a, **kw: pytest.fail("No implicit runs"))
    with monkeypatch.context() as m:
        m.setattr(cicmd, "_github", lambda *a: pytest.fail("No request for a new preview"))
        preview = runner.invoke(cli.app, ["pr", "--title", "Test", "--summary", "My intent", "--json"])
        assert preview.exit_code == 0, (preview.output, preview.exception)
        data = json.loads(preview.stdout)
    assert data["excluded"] == 1 and "excluded" in data["text"]
    assert "private" not in data["body"] and "My intent" in data["body"]
    cmd = ["pr", "create", "--preview", data["preview_id"], "--draft", "--json"]
    result = runner.invoke(cli.app, cmd)
    assert result.exit_code == 0, (result.output, result.exception)
    assert gh.pr == dict(title="Test", body=data["body"], head="feature", base="main", draft=True)
    gh.pr = None
    assert runner.invoke(cli.app, cmd).output == result.output and gh.pr is None


def test_confirmation_and_remote_target(remote):
    root, gh = remote
    result = CliRunner().invoke(cli.app, ["pr", "create"], input="n\n")
    assert "Nothing published" in result.output and not gh.pr
    key = prpreview.preview(root)["preview_id"]
    with pytest.raises(ValueError, match="matching"):
        prpreview.publish(root, preview_id=key, update=True)
    gh.head = gh.base
    with pytest.raises(ValueError, match="push"):
        prpreview.publish(root, preview_id=key)
    gh.base = "b" * 40
    with pytest.raises(ValueError, match="target moved"):
        prpreview.publish(root, preview_id=key)
    assert not gh.pr


def test_changed_after_preview(remote):
    root, gh = remote
    key = prpreview.preview(root)["preview_id"]
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "Another")
    with pytest.raises(ValueError, match="fresh preview"):
        prpreview.publish(root, preview_id=key)
    assert not gh.pr


def test_review_body_and_author_edits(remote):
    root, gh = remote
    gh.body = "Author\r\nChecklist   "
    key = prpreview.preview(root, number=7)["preview_id"]
    gh.body += " changed"
    with pytest.raises(ValueError, match="fresh preview"):
        prpreview.publish(root, preview_id=key, update=True)
    assert not gh.edits
    data = prpreview.preview(root, number=7)
    prpreview.publish(root, preview_id=data["preview_id"], update=True)
    assert gh.body == data["body"] and gh.body.startswith("Author\r\nChecklist    changed")
    gh.body += "\r\nOutside.  "
    updated = prpreview.preview(root, number=7, summary="Extra")
    assert updated["body"].endswith("Outside.  ") and updated["body"].count(prcli.START) == 1
    gh.body = gh.body.replace("Snapshot", "Manual edit")
    with pytest.raises(ValueError, match="edited"):
        prpreview.preview(root, number=7)
    assert len(gh.edits) == 1


def test_preview_explains_committed_change_and_newer_edits(remote):
    root, _ = remote
    sql = root / "orders.sql"

    def commit(message):
        change.git(root, "add", "orders.sql")
        change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", message)

    sql.write_text("SELECT id FROM orders LIMIT 10\n")
    commit("Old page size")
    change.git(root, "branch", "release")
    sql.write_text("SELECT id FROM orders LIMIT 25\n")
    commit("Raise page size to 25")
    sql.write_text("SELECT id FROM orders LIMIT 50\n")
    data = prpreview.preview(root, base="release", title="Raise page size to 50")
    assert data["excluded_paths"] == ["orders.sql"]
    assert "Newer edits in the PR's files · orders.sql" in data["text"]
    assert data["text"].index("Raise page size to 25") < data["text"].index("Raise page size to 50")
    assert "`LIMIT 10` | `LIMIT 25`" in data["body"] and "LIMIT 50" not in data["body"]
    assert "orders.sql#L1" in data["body"]


def test_preview_deduplicates_gaps_and_never_publishes_private_detail():
    checks = [dict(path=f"code{i}.ts", line=3, title="Runtime behavior untested",
                   detail="PRIVATE", state="untested") for i in range(6)]
    scope = dict(head="abc", base="main", base_sha="123")
    body = prpreview._review(dict(scope=scope, checks=checks), "acme/shop", [])
    assert body.count("Runtime behavior untested") == 1
    assert "Runtime behavior untested (6)" in body.split("<details>")[1] and "#L3" not in body
    assert "PRIVATE" not in body


def test_update_checks_for_a_last_minute_edit(remote, monkeypatch):
    root, gh = remote
    data = prpreview.preview(root, number=7)
    count = 0

    def raced(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            gh.body += " Last minute change."
        return gh(*args, **kwargs)

    monkeypatch.setattr(cicmd, "_github", raced)
    with pytest.raises(ValueError, match="PR changed"):
        prpreview.publish(root, preview_id=data["preview_id"], update=True)
    assert not gh.edits and gh.body.endswith("Last minute change.")


def test_large_change_reports_omissions_and_keeps_problems():
    checks = [dict(path=f"code{i}.py", line=3, title=f"Compare function{i}", state="untested") for i in range(211)]
    checks.append(dict(path="a.py", line=1, title="Risk", state="issue"))
    scope = dict(head="abc", base="main", base_sha="123")
    body = prpreview._review(dict(scope=scope, checks=checks), "acme/shop", [])
    assert "Risk" in body.split("<details>")[0] and body.count("Compare function") == 4
    assert "207 additional topics omitted" in body


def test_no_commits_to_preview(remote):
    root, gh = remote
    change.git(root, "branch", "release")
    (root / "foo").write_text("uncommitted")
    with pytest.raises(ValueError, match="Commit your edits"):
        prpreview.preview(root, base="release")
    assert not gh.pr


def test_receipt_failure_after_github_accepted_the_pr(remote, monkeypatch):
    root, gh = remote
    preview = prpreview.preview(root)
    save = prpreview._save

    def fail_receipt(path, data):
        if path.suffix == ".published":
            raise OSError("No space")
        return save(path, data)

    monkeypatch.setattr(prpreview, "_save", fail_receipt)
    result = prpreview.publish(root, preview_id=preview["preview_id"])
    assert gh.pr and result["created"] and result["url"].endswith("/pull/7")
    assert result["url"] in result["text"] and "receipt" in result["warnings"][0]


def test_changing_target_invalidates_even_an_explicit_preview(remote):
    from codecop import changereview
    root, gh = remote
    change.git(root, "branch", "release", "main")
    preview = prpreview.preview(root, base="main")
    changereview.review(root, base="release")
    with pytest.raises(ValueError, match="fresh preview"):
        prpreview.publish(root, preview_id=preview["preview_id"])
    assert changereview.review(root)["scope"]["base"] == "release"
    assert not gh.pr


def test_json_preview_error(remote):
    result = CliRunner().invoke(cli.app, ["pr", "--base", "missing", "--json"])
    assert result.exit_code != 0
    assert "missing" in json.loads(result.stdout)["error"]


@pytest.fixture
def connected(remote, monkeypatch):
    from codecop import client, onboarding
    root, gh = remote
    team = dict(repo="acme/shop", org="acme", project="orders", server="https://example.test")
    onboarding.update(root, local=False, team=team)
    monkeypatch.setenv("CODECOP_SERVER", team["server"])
    monkeypatch.setattr(client, "load_token", lambda *args: "fake")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "acme"})
    requests = []

    def request(self, method, path, body=None, **kwargs):
        assert path.startswith("/api/v1/orgs/acme/proofs")
        requests.append((method, body))
        return {"id": 101, "files_wanted": []}

    monkeypatch.setattr(client.Client, "request", request)
    return root, gh, requests


def test_team_preview_sync_and_link(connected):
    root, gh, requests = connected
    preview = prpreview.preview(root, summary="Why it matters.")
    assert not requests and not gh.pr and "Evidence sync pending" in preview["body"]
    assert "example.test/o/acme" in preview["text"] and "recordings or logs" in preview["text"]
    assert preview["sync"]["files"] and "private note" not in json.dumps(preview)
    assert "_proof_doc" not in preview and "private-filename.gif" not in preview["body"]
    result = prpreview.publish(root, preview_id=preview["preview_id"])
    assert not result.get("warnings"), result
    assert len(requests) == 1
    assert requests[0][1]["change"]["pr_number"] == 7 and requests[0][1]["change"]["head"] == gh.head
    assert "https://example.test/o/acme/building/changes/101" in gh.body
    assert "private" not in gh.body and "Why it matters." in gh.body
    assert prpreview.publish(root, preview_id=preview["preview_id"]) == result and len(requests) == 1


def test_team_private_dirty_preview_and_invalid_destination(connected):
    root, gh, requests = connected
    (root / "notes").write_text("unrelated")
    preview = prpreview.preview(root)
    with pytest.raises(ValueError, match="local edits"):
        prpreview.publish(root, preview_id=preview["preview_id"])
    with pytest.raises(ValueError, match="remote"):
        prpreview.preview(root, remote=False)
    from types import SimpleNamespace
    with pytest.raises(ValueError, match="saved team"):
        prpreview.preview(root, remote=SimpleNamespace(org="another"))
    assert not requests and not gh.pr


def test_team_retry_after_failed_upload_does_not_create_twice(connected, monkeypatch):
    from codecop import client
    root, gh, requests = connected
    preview = prpreview.preview(root)
    with monkeypatch.context() as m:
        def offline(*args, **kw):
            raise OSError("No connection")
        m.setattr(client.Client, "request", offline)
        result = prpreview.publish(root, preview_id=preview["preview_id"])
    assert "codecop pr update 7" in result["text"] and "Evidence sync failed" in gh.body
    assert prpreview.publish(root, preview_id=preview["preview_id"]) == result and not requests
    gh.body += "\nHuman update"
    retry = prpreview.preview(root, number=7)
    prpreview.publish(root, preview_id=retry["preview_id"], update=True)
    assert len(requests) == 1 and "/building/changes/101" in gh.body and gh.body.endswith("Human update")


def test_team_evidence_changed_since_preview(connected, monkeypatch):
    from codecop.proofs import push
    root, gh, requests = connected
    preview = prpreview.preview(root)
    monkeypatch.setattr(push, "expected_notes", lambda *_: [{"value": "new"}])
    with pytest.raises(ValueError, match="fresh preview"):
        prpreview.publish(root, preview_id=preview["preview_id"])
    assert not requests and not gh.pr


def test_team_file_changed_before_upload_is_not_shared(connected, monkeypatch):
    from codecop import client
    from codecop.proofs import store
    root, gh, _ = connected
    preview = prpreview.preview(root)
    sha = preview["sync"]["files"][0]["sha256"]
    assert "private-filename.gif" in preview["text"]

    def request(self, method, path, body=None, **kwargs):
        assert method == "POST"  # The stale file must never reach a PUT.
        (store.folder(root) / "files" / (sha + ".gif")).write_bytes(b"changed")
        return {"id": 101, "files_wanted": [sha]}

    monkeypatch.setattr(client.Client, "request", request)
    result = prpreview.publish(root, preview_id=preview["preview_id"])
    assert "Some recordings" in result["text"] and "codecop pr update 7" in result["text"]
    assert "Some recordings" in gh.body and "private-filename.gif" not in gh.body


def test_team_author_concurrent_edit_preserved_after_creation(connected, monkeypatch):
    from codecop import client
    root, gh, _ = connected
    preview = prpreview.preview(root)

    def edit(self, *args, **kwargs):
        gh.body += "\nNew author text"
        return {"id": 101, "files_wanted": []}

    monkeypatch.setattr(client.Client, "request", edit)
    result = prpreview.publish(root, preview_id=preview["preview_id"])
    assert gh.body.endswith("New author text") and not gh.edits
    assert result["created"] and "codecop pr update 7" in result["text"]


def test_team_interactive_decline_and_paused_sharing(connected):
    from codecop import onboarding
    root, gh, requests = connected
    result = CliRunner().invoke(cli.app, ["pr", "create"], input="n\n")
    assert "share the listed evidence" in result.output and "Nothing published" in result.output
    onboarding.update(root, sharing={"paused": True})
    with pytest.raises(ValueError, match="permission"):
        prpreview.preview(root)
    assert not requests and not gh.pr


def test_default_mcp_obeys_saved_destination_and_publishes_link(connected):
    from codecop import mcpserver
    root, gh, requests = connected

    def call(server, name, **args):
        result = server.handle(dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args)))
        return result["result"]

    server = mcpserver.Server(None, root=root)
    preview = call(server, "preview_pr")["structuredContent"]
    assert preview["sync"]["files"] and not requests
    offline = mcpserver.Server(None, root=root, settings={"remote": False})
    assert call(offline, "preview_pr")["isError"]
    assert call(offline, "create_pr", preview_id=preview["preview_id"])["isError"]
    assert not gh.pr and not requests
    assert not call(server, "create_pr", preview_id=preview["preview_id"])["isError"]
    assert len(requests) == 1 and "/building/changes/101" in gh.body
    assert "private-filename" not in gh.body


def test_local_default_renders_original_claims_without_upload(remote):
    root, gh = remote
    result = prpreview.preview(root)
    assert "2 unverified claims" in result["body"]
    assert "private-filename" not in result["body"] and not gh.pr


def test_preview_groups_eligible_checks_and_prioritizes_real_results():
    checks = [dict(title=f"Compare fn{i}", state="untested", runnable=True,
                   gap="Required dependencies were not available locally.", detail="PRIVATE") for i in range(15)]
    checks.extend([dict(title="Check behavior", state="untested", runnable=True, detail="PRIVATE"),
                   dict(title="Test regression", state="failed", evidence="An assertion failed."),
                   dict(title="Compare total", state="passed", evidence="Outputs matched on 15 inputs.")])
    scope = dict(head="abc", base="main", base_sha="123")
    body = prpreview._review(dict(scope=scope, checks=checks), "acme/shop", [])
    assert "16 eligible checks incomplete" in body
    assert "Required dependencies were not available locally (15)" in body
    assert "no run recorded (1)" in body
    assert "PRIVATE" not in body and "Compare fn" not in body
    assert body.index("An assertion failed") < body.index("Outputs matched") < body.index("eligible checks")

    checks.extend([dict(title="Test setup", state="untested", runnable=True,
                        gap="Test setup requires Git.") for _ in range(25)])
    body = prpreview._review(dict(scope=scope, checks=checks), "acme/shop", [])
    assert "41 eligible checks incomplete** · Test setup requires Git (25)" in body
    assert body.index("<details>") < body.index("no run recorded (1)")


def test_preview_groups_passed_tests_without_claiming_all_tests_ran():
    checks = [dict(title=f"Test case{i}", selector=f"case{i}", state="passed",
                   path="test_total.py", line=i + 1) for i in range(5)]
    scope = dict(head="abc", base="main", base_sha="123")
    body = prpreview._review(dict(scope=scope, checks=checks), "acme/shop", [])
    assert "5 tests passed in isolation" in body
    assert body.count("#L") == 3 and "and 2 more" in body
    assert "Test case" not in body
