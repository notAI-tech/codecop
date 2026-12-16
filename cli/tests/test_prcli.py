"""Real checkouts and proof stores, offline GitHub and console transports."""
import json

import pytest
from typer.testing import CliRunner

from codecop import cicmd, cli, client, onboarding, prcli
from codecop.proofs import change
from test_github_evidence import GitHub, checkout  # noqa: F401


class Pulls(GitHub):
    def __init__(self, root):
        super().__init__(root)
        self.body = "Human description"
        self.edits = []
        self.pr = None

    def __call__(self, method, url, token, body=None):
        assert token == "test-token"
        path = url.removeprefix("https://api.github.com/repos/acme/shop")
        if not path:
            return {"default_branch": "main"}
        if path in ("/branches/main", "/branches/feature"):
            return {"commit": {"sha": self.base if path.endswith("main") else self.head}}
        if path == "/pulls" and method == "POST":
            self.body = body["body"]
            self.pr = body
            return {"number": 7}
        if path == "/pulls/7":
            if method == "PATCH":
                assert list(body) == ["body"]
                self.body = body["body"]
                self.edits.append(body)
            pr = super().__call__(method, url, token, body)
            pr["base"]["ref"], pr["head"]["ref"] = "main", "feature"
            return dict(pr, body=self.body)
        return super().__call__(method, url, token, body)


@pytest.fixture
def remote(checkout, monkeypatch):
    root = checkout[0]
    gh = Pulls(root)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(cicmd, "_github", gh)
    return root, gh


def test_create_refresh(remote):
    root, gh = remote
    run = CliRunner().invoke(cli.app, ["pr", "create", "--title", "Retry", "--summary", "Handle retries.", "--draft", "--json"])
    assert run.exit_code == 0, (run.output, run.exception)
    assert json.loads(run.stdout)["url"] == "https://github.com/acme/shop/pull/7"
    assert gh.pr["draft"] and gh.pr["base"] == "main" and gh.pr["head"] == "feature"
    assert "Handle retries." in gh.body and "Proof by state" in gh.body and "/blob/" in gh.body
    assert "private-filename" not in gh.body and "private note" not in gh.body
    gh.body = "My checklist\r\n" + gh.body.replace("Proof by state", "outdated") + "\r\nAfter.  "
    for _ in range(2):
        result = prcli.publish(root, number=7, summary="New note.")
        assert not result["created"] and not result["warnings"]
    assert gh.body.startswith("My checklist\r\n") and gh.body.endswith("\r\nAfter.  ")
    assert gh.body.count(prcli.START) == gh.body.count("New note.") == 1
    assert "outdated" not in gh.body and len(gh.edits) == 2


def test_connected(remote, monkeypatch):
    root, gh = remote
    onboarding.update(root, local=False, team=dict(repo="acme/shop", org="acme", project="sales", server="https://example.org"))
    monkeypatch.setattr(client, "load_token", lambda server: "org-token")
    monkeypatch.setenv("CODECOP_SERVER", "https://example.org")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "acme"})

    def push(c, org, path, doc, **kwargs):
        assert path == root and org == "acme" and kwargs["pr_number"] == 7
        return {"files": [], "table": {"id": 99}}

    monkeypatch.setattr(prcli.proofs, "push", push)
    result = prcli.publish(root, title="Retry", summary="Handle retries.")
    assert not result["warnings"]
    assert prcli.START in gh.pr["body"] and "/pulls?project=sales" in gh.pr["body"]
    assert "https://example.org/o/acme/building/changes/99" in gh.body
    assert "Proof by state" not in gh.body and gh.previous is None
    def unavailable(*args, **kwargs):
        raise prcli.proofs.PushError("offline")

    monkeypatch.setattr(prcli.proofs, "push", unavailable)
    assert prcli.publish(root, number=7)["warnings"]
    assert "/pulls?project=sales" in gh.body


def test_protect_human_content_and_origin(remote):
    root, gh = remote
    for bad in [prcli.START, prcli.END, f"prefix {prcli.START}\n{prcli.END}", (prcli.START + "\n" + prcli.END + "\n") * 2]:
        gh.body = bad
        with pytest.raises(ValueError, match="markers"):
            prcli.publish(root, number=7)
    gh.body = ""
    gh.head_repo = "another/shop"
    with pytest.raises(ValueError, match="origin"):
        prcli.publish(root, number=7, push=True)
    gh.head_repo = "acme/shop"
    gh.head = gh.base
    with pytest.raises(ValueError, match="Push"):
        prcli.publish(root, number=7)
    change.git(root, "remote", "set-url", "--push", "origin", "git@github.com:another/shop.git")
    with pytest.raises(ValueError, match="destination"):
        prcli.publish(root, number=7, push=True)
    assert gh.previous is None and not gh.edits


def test_explicit_push(remote, monkeypatch):
    root, gh = remote
    calls = []
    monkeypatch.setattr(prcli, "_push", lambda *args: calls.append(args))
    prcli.publish(root, number=7, push=True)
    assert calls == [(root, gh.head, "feature")]


def test_post_create_failure_points_to_update(remote):
    root, gh = remote
    gh.previous = "d" * 40
    with pytest.raises(ValueError, match="codecop pr update 7"):
        prcli.publish(root, title="Retry", summary="Use retry.")
    assert "Use retry." in gh.body and "/blob/" not in gh.body


def test_stale_team_never_falls_back_to_local_evidence(remote, monkeypatch):
    root, gh = remote
    onboarding.update(root, local=False, team=dict(repo="acme/shop", org="acme", project="sales", server="https://old.example"))
    monkeypatch.setenv("CODECOP_SERVER", "https://new.example")
    with pytest.raises(ValueError, match="codecop init"):
        prcli.publish(root, title="Retry", summary="Handle retries.", push=True)
    assert gh.previous is None and gh.pr is None and not gh.edits


def test_managed_review_skips_old_comment_upload(remote, tmp_path):
    root, gh = remote
    gh.body = prcli._body(gh.body, "Already included.")
    runner = CliRunner()
    result = runner.invoke(cli.app, ["ci", "comment", "--evidence", "--pr", "7"])
    assert result.exit_code == 1 and "codecop pr update 7" in result.output
    path = tmp_path / "scan.md"
    path.write_text(cicmd.MARKER + "\nscan summary")
    result = runner.invoke(cli.app, ["ci", "comment", "--file", str(path), "--repo", "acme/shop", "--pr", "7"])
    assert result.exit_code == 0 and "codecop pr update 7" in result.output
    assert "scan summary" in gh.comments[-1]["body"] and "Proof by state" not in gh.comments[-1]["body"]
    assert all(not path.startswith("git/") for _, path, _ in gh.calls)


def test_agent_managed_pr_round_trip(remote):
    from codecop import mcpserver
    root, gh = remote
    server = mcpserver.Server(None, root=root)

    def call(name, **args):
        result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": args}})["result"]
        assert not result["isError"], result
        return result["content"][0]["text"]

    call("note", manage_prs=True)
    assert "always use create_pr" in call("context")
    assert "pull/7" in call("create_pr", title="Retry", summary="Handle retries.")
    assert "Claimed" in gh.body and "![Screen" in gh.body
    gh.body += "\nKeep this checklist"
    call("update_pr", number=7)
    assert gh.body.count(prcli.START) == 1 and gh.body.endswith("Keep this checklist")
    assert len(gh.comments) == 1  # Only the unrelated pre-existing comment.


def test_long_summary_fails_before_push(remote):
    root, gh = remote
    with pytest.raises(ValueError, match="600 characters"):
        prcli.publish(root, title="Export", summary="x" * 601, push=True)
    assert gh.pr is None and not gh.calls


def test_advice_from_diff_through_mcp_work_and_publication(remote):
    from codecop import mcpserver
    from codecop.proofs import github, push
    from test_pr_agent import call

    root, gh = remote
    page = root / "alerts.ts"
    page.write_text('toast.error("Something went wrong.");\ntoast.warning(err.message);\n')
    change.git(root, "add", "alerts.ts")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "alerts")
    gh.head = change.sha_of(root, "HEAD")
    server = mcpserver.Server(None, root=root)
    server.client = "codex"
    start = call(server, "note", work={"kind": "feature", "title": "Alerts"})
    key = start["structuredContent"]["work"][0]["id"]
    before = call(server, "what_to_prove")
    assert "Keep diagnostics" in before["content"][0]["text"]
    result = call(server, "create_pr", title="Alerts", summary="Show alerts")
    assert not result.get("isError"), result
    assert "Review suggestions" in gh.body and "alerts.ts:2" in gh.body and "err.message" not in gh.body
    review = result["structuredContent"]["review_suggestions"]
    assert [h["kind"] for h in review if h["category"] == "customer_message"] == ["internal_detail", "generic_message"]
    doc = github.collect(root, gh.base, False)[0]
    sent, _ = push.payload(doc, [], repo="acme/shop", branch="feature", pr_number=7)
    assert any("Customer message · alerts.ts:1" in hint for hint in sent["list"]["hints"])
    page.write_text('toast.error("Export failed. Check your connection and retry.");\n')
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-am", "clarify")
    gh.head = change.sha_of(root, "HEAD")
    assert not call(server, "update_pr", number=7)["isError"]
    assert "Customer message" not in gh.body
    row = call(server, "note", work={"id": key, "finish": "done"})["structuredContent"]["work"][0]
    assert [(e["source"], e["status"]) for e in row["events"] if e["tag"] == "customer_message"] == [("codecop", "open")]


def test_review_advice_is_bounded_and_uses_only_safe_locations():
    from codecop.proofs import advice, ci
    hints = [{"kind": "long_function", "file": "app.py", "line": 19, "size": 105, "what": "private text"},
             {"kind": "repeated_block", "file": "a.py", "line": 7, "other": {"file": "b.py", "line": 88}}]
    messages = [{"kind": "internal_detail", "file": "bad\n@someone.js", "line": 8}]
    doc = {"review_suggestions": advice.collect({"hints": hints}, messages)}
    assert [h["category"] for h in doc["review_suggestions"]] == ["customer_message", "maintainability", "simplify"]
    output = "\n".join(advice.lines(doc))
    assert "private text" not in output and "@someone" not in output
    assert "app.py:19 (105 lines of code)" in output and "a.py:7 and b.py:88" in output
    assert "Review 1 customer-facing message" in ci.section({"customer_messages": 1})[-1]


def test_advice_is_visible_without_proofs_but_team_body_stays_compact():
    from codecop.proofs import github

    doc = {"change": {"commit": "a" * 40}, "items": [], "review_suggestions": [
        {"category": "customer_message", "kind": "generic_message", "file": "page.ts", "line": 11}
    ]}
    local = github._body("a/b", doc, {}, {}, {}, None)
    team = prcli._team_review(doc, {}, "https://example.com/review")
    assert "No proof recorded · 1 review suggestion" in local and "No proof recorded · 1 review suggestion" in team
    assert "page.ts:11" in local and "<details>" not in local
    assert "page.ts" not in team and "https://example.com/review" in team
    doc["review_suggestions"].append({"category": "simplify", "kind": "same", "file": "store.ts", "line": 17})
    local = github._body("a/b", doc, {"Shown": 1}, {}, {}, None)
    assert "1 shown · 2 review suggestions" in local
    assert local.count("page.ts:11") == 1
    assert local.index("page.ts:11") < local.index("<details>") < local.index("store.ts:17")


def test_nested_path_keeps_the_filename_and_validates_the_entire_path():
    from codecop.proofs import advice
    path = "components/" * 11 + "Picker.tsx"
    hint = dict(file=path, line=81, kind="internal_detail", category="customer_message")
    output, = advice.lines({"review_suggestions": [hint]})
    assert "…/" in output and "Picker.tsx:81" in output and path not in output
    for prefix in ("../", "/", "@someone/", "line\n"):
        hint["file"] = prefix + path
        output, = advice.lines({"review_suggestions": [hint]})
        assert "changed file:81" in output
