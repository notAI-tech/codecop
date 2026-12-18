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
    run = CliRunner().invoke(cli.app, ["pr", "create-with-attachments", "--title", "Retry", "--summary", "Handle retries.", "--draft", "--recordings", "--json"])
    assert run.exit_code == 0, (run.output, run.exception)
    assert json.loads(run.stdout)["url"] == "https://github.com/acme/shop/pull/7"
    assert gh.pr["draft"] and gh.pr["base"] == "main" and gh.pr["head"] == "feature"
    assert "Handle retries." in gh.body and "Proof by state" not in gh.body and "2 unverified claims" in gh.body and "/blob/" in gh.body
    assert "private-filename" not in gh.body and "private note" not in gh.body
    gh.body = "My checklist\r\n" + gh.body.replace("2 unverified claims", "outdated") + "\r\nAfter.  "
    for _ in range(2):
        result = prcli.publish(root, number=7, summary="New note.", recordings=True)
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
    assert "Evidence sync failed" in gh.body and "Review evidence in CodeCop" not in gh.body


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
        prcli.publish(root, title="Retry", summary="Use retry.", recordings=True)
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
    server = mcpserver.Server(None, root=root, extended=True)

    def call(name, **args):
        result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": args}})["result"]
        assert not result["isError"], result
        return result["content"][0]["text"]

    assert "always use create_pr" in call("context")
    assert "pull/7" in call("create_pr", title="Retry", summary="Handle retries.")
    assert "![Screen" not in gh.body and not any(path.startswith("git/") for _, path, _ in gh.calls)
    call("update_pr", number=7, recordings=True)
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
    server = mcpserver.Server(None, root=root, extended=True)
    server.client = "codex"
    start = call(server, "note", work={"kind": "feature", "title": "Alerts"})
    key = start["structuredContent"]["work"][0]["id"]
    before = call(server, "what_to_prove")
    assert "Keep diagnostics" in before["content"][0]["text"]
    result = call(server, "create_pr", title="Alerts", summary="Show alerts")
    assert not result.get("isError"), result
    assert "Customer impact" in gh.body and "alerts.ts:2" in gh.body and "err.message" not in gh.body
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
    assert "No checks recorded for this revision." in local and "No checks recorded for this revision." in team
    assert "page.ts:11" in local and "<details><summary>Customer impact" in local
    assert "page.ts" not in team and "https://example.com/review" in team
    doc["review_suggestions"].append({"category": "simplify", "kind": "same", "file": "store.ts", "line": 17})
    local = github._body("a/b", doc, {"Shown": 1}, {}, {}, None)
    assert "store.ts" not in local and "1 shown" not in local
    assert local.count("page.ts:11") == 1
    assert local.index("<details>") < local.index("page.ts:11")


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


def test_source_reads_do_not_imply_behavior_was_exercised():
    from codecop.proofs import github, rules
    proof = dict(state=rules.TENANT_STATE, by="codecop", basis="read", status="shown")
    doc = {"change": {"commit": "a" * 40}, "items": [dict(kind="query", proof=[proof])]}
    counts = {"Shown": 1}
    for body in (github._body("a/b", doc, counts, {}, {}, None), prcli._team_review(doc, counts, "https://example.org")):
        assert "1 source inspection" in body and "execution check" not in body
        assert "0 verified problems open" not in body
    doc["items"][0]["proof"].append(dict(by="codecop", basis="shown", status="shown"))
    doc["items"][0]["proof"].append(dict(status="not_checked"))
    mixed = prcli._team_review(doc, {"Shown": 2, "Not checked": 1}, "https://example.org")
    assert "1 local execution check passed" in mixed and "1 expectation without evidence" in mixed
    proof["state"] = "private-state"
    team = prcli._team_review(doc, counts, "https://example.org")
    assert "private-state" not in team and "tenant isolation" not in team


def test_late_blocker_is_visible_without_a_proof_dump():
    from codecop.proofs import github
    proof = [dict(status="not_checked", state="works") for _ in range(60)]
    proof.append(dict(status="blocked", state="required"))
    doc = {"change": {"commit": "a" * 40}, "items": [dict(kind="code", proof=proof)]}
    body = github._body("a/b", doc, {"Not checked": 60, "Blocker recorded": 1}, {}, {}, None)
    assert "1 blocker" in body.split("<details>")[0]
    assert "60 expectations without evidence" in body and len(body) < 300


@pytest.fixture
def widgets(remote, monkeypatch):
    """A committed change with two UI sites and one shared source."""
    from codecop.archmap import change as logic
    root, gh = remote
    monkeypatch.delenv("CODECOP_LOGIC", raising=False)
    monkeypatch.delenv("CODECOP_HOSTED", raising=False)
    monkeypatch.setattr(logic, "get_runner", lambda _: pytest.fail("unexpected model setup"))
    (root / "web/stats.tsx").write_text("""import { counts } from './counts';
export function Stats({data}) {
  const value = counts(data);
  return <>
    <Metric label="People" value={value.people}/>
    <Metric label="Visits" value={value.visits}/>
  </>;
}""")
    (root / "web/counts.ts").write_text("export const counts = data => ({people:data.users.length, visits:data.events.length});")
    change.git(root, "add", "web")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "metrics")
    gh.head = change.sha_of(root, "HEAD")
    return root, gh


PEOPLE = dict(element="People", after="Counts every returned user.", after_at=["web/stats.tsx:5", "web/counts.ts:1"])
VISITS = dict(element="Visits", after="Counts all returned events.", after_at=["web/stats.tsx:6", "web/counts.ts:1"])


def test_inline_coding_agent_reports_and_refresh_without_runner(widgets, tmp_path):
    from codecop import prmcp, mcpserver, mcpschema, elementview
    root, gh = widgets
    server = mcpserver.Server(None, root=root, extended=True)
    for name in ("create_pr", "update_pr"):
        assert mcpschema.props(name)["behavior"]["items"]["required"] == ["after", "after_at"]
    (root / "selfcheck.txt").write_text("local scratch evidence")
    args = dict(title="Report", summary="Add metrics.", behavior=[PEOPLE, VISITS])
    _, data = prmcp.run(server, "create_pr", args)
    assert data["investigation"]["covered_by_notes"] == 2
    assert data["investigation"]["calls"] == 0
    assert PEOPLE["after"] in gh.body and VISITS["after"] in gh.body
    _, data = prmcp.run(server, "update_pr", dict(number=7))
    assert data["investigation"]["calls"] == 0 and gh.body.count(PEOPLE["after"]) == 1
    elementview.build(root, tmp_path, {}, gh.base)
    assert PEOPLE["after"] in (tmp_path / "ui.html").read_text()


def test_unanswered_widget_only_checked_once_and_reused(widgets, monkeypatch):
    from codecop import agent
    from codecop.archmap import change as logic
    root, gh = widgets
    phases = []

    class Runner:
        def billing_mode(self):
            return "plan"

        def run(self, prompt, schema, cwd, **kwargs):
            phases.append(next(iter(schema["properties"])))
            if "approved" in schema["properties"]:
                return agent.AgentResult({"approved": [0]}, cost_usd=0.01)
            row, = json.loads(prompt.splitlines()[-1])["elements"]
            assert row["line"] == 6
            proposal = dict(element=row["id"], claim="Event rows include repeats.", at=VISITS["after_at"],
                            unresolved="Runtime filters")
            return agent.AgentResult({"proposals": [proposal]}, cost_usd=0.01)

    monkeypatch.setattr(logic, "get_runner", lambda _: (Runner(), ""))
    data = prcli.publish(root, title="Report", summary="Add metrics.", behavior=[PEOPLE])
    assert data["investigation"]["calls"] == 2, data
    assert phases == ["proposals", "approved"]
    for text in (gh.pr["body"], gh.body):
        assert text.count("Event rows include repeats.") == 1
        assert PEOPLE["after"] in text and "Runtime filters" in text
    monkeypatch.setattr(logic, "get_runner", lambda _: pytest.fail("cache hit must not resolve a runner"))
    data = prcli.publish(root, number=7)
    assert data["investigation"]["cached"] == 2 and "Event rows include repeats." in gh.body


def test_no_publish_on_invalid_inline_citations(widgets):
    root, gh = widgets
    with pytest.raises(ValueError):
        prcli.publish(root, title="Report", summary="Add metrics.", behavior=[dict(PEOPLE, after_at=["web/stats.tsx:999"])])
    assert gh.pr is None


def test_review_checkout_change_aborts_before_writes(widgets, monkeypatch):
    from codecop.archmap import investigation_cli
    root, gh = widgets

    def moved(*args):
        (root / "web/stats.tsx").write_text("changed during review")
        return dict(gaps=[], proposals=[])

    monkeypatch.setattr(investigation_cli, "automatic", moved)
    with pytest.raises(ValueError, match="Checkout changed"):
        prcli.publish(root, title="Report", summary="Add metrics.")
    assert gh.pr is None


def test_disabled_fallback_preserves_agent_note(widgets, monkeypatch):
    root, gh = widgets
    monkeypatch.setenv("CODECOP_LOGIC", "off")
    data = prcli.publish(root, title="Report", summary="Add metrics.", behavior=[PEOPLE])
    assert PEOPLE["after"] in gh.body and "disabled" in " ".join(data["warnings"])
    assert data["investigation"]["calls"] == 0


def test_connected_review_keeps_claims_in_console(widgets, monkeypatch):
    root, gh = widgets
    onboarding.update(root, local=False, team=dict(repo="acme/shop", org="acme", project="sales", server="https://example.org"))
    monkeypatch.setattr(client, "load_token", lambda server: "org-token")
    monkeypatch.setenv("CODECOP_SERVER", "https://example.org")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": "acme"})
    received = []

    def push(c, org, path, doc, **kwargs):
        received.extend(doc["behavior"])
        return {"files": [], "table": {"id": 99}}

    monkeypatch.setattr(prcli.proofs, "push", push)
    prcli.publish(root, title="Report", summary="Add metrics.", behavior=[PEOPLE, VISITS])
    assert received == [PEOPLE, VISITS]
    assert "Agent-reported behavior (2)" in gh.body
    assert PEOPLE["after"] not in gh.body and "web/counts.ts" not in gh.body
    assert "codecop:rules:" not in gh.body
    prcli.publish(root, number=7, behavior=[dict(PEOPLE, publish=True)])
    assert f"<!-- codecop:rules:{gh.base}:{gh.head} -->" in gh.body
    assert PEOPLE["after"] in gh.body and VISITS["after"] not in gh.body
    assert "web/counts.ts" not in gh.body


def test_rule_and_evidence_survive_refresh_with_human_summary(remote):
    root, gh = remote
    note = dict(rule="Retry availability", before="Always enabled.", after="Disabled while fetching.",
                before_at=["web/Panel.tsx:6"], after_at=["web/Panel.tsx:7"],
                example=dict(before="Fetching → enabled", after="Fetching → disabled", at="web/Panel.tsx:7"))
    prcli.publish(root, title="Retry", summary="Handle retries.", behavior=[note])
    first = gh.body
    assert "| Rule | Before | After |" in first and "Fetching → disabled" in first
    assert f"/blob/{gh.head}/web/Panel.tsx#L7" in first and f"/blob/{gh.base}/web/Panel.tsx#L6" in first
    assert "expectations without evidence" in first and "Proof by state" not in first
    prcli.publish(root, number=7)
    assert gh.body == first


def test_trace_groups_dynamic_routes_and_bounds_verification_gaps():
    from codecop.proofs import github
    path = "/api/websites/[websiteId]/event-data"
    widgets = [dict(label=name, kind="metric", status="changed", routes=[path]) for name in ("People", "Events")]
    notes = [dict(after=f"Counts {name}", after_at=["src/file.ts:4"], unresolved=f"Check {name}")
             for name in ("People", "Events")]
    doc = dict(change=dict(commit="a" * 40), items=[], ui_changes=dict(elements=widgets), behavior=notes)
    body = github._body("acme/shop", doc, {}, {}, {}, None)
    assert body.count(path) == 1 and "People, Events →" in body
    assert "Check People" in body.split("<details>")[0] and "Check Events" in body.split("<details>")[1]
    team = prcli._team_review(doc, {}, "https://example.org")
    assert path not in team and "People" not in team


def test_query_mismatch_and_repaired_findings_are_distinguished():
    from codecop.proofs import github
    doc = dict(change=dict(commit="a" * 40), items=[], scan_results=[
        dict(where="app.py:4", title="Reversed totals", method="Package test", repair_verified=True)])
    body = github._body("acme/shop", doc, {}, {}, {}, None)
    assert "1 repair verified" in body and "Needs attention" not in body
    failed = dict(by="codecop", basis="shown", status="not_shown", state="same rows",
                  evidence=dict(comparison=dict(same_rows=False, rows_returned_before=4, rows_returned_after=2)))
    doc["items"] = [dict(kind="query", proof=[failed])]
    body = github._body("acme/shop", doc, {}, {}, {}, None)
    assert body.count("Needs attention") == 1 and "Returned rows 4 → 2" in body
    assert "Returned rows" not in prcli._team_review(doc, {}, "https://example.org")


def test_fresh_pr_verifies_loop_and_retries_missing_query(remote, monkeypatch):
    from codecop.proofs import run, store
    root, gh = remote
    (store.folder(root) / "records.jsonl").unlink()
    (root / "schema.sql").write_text("CREATE TABLE orders(id int primary key, user_id int, total int);")
    (root / "job.py").write_text(
        'def run(cur):\n    for uid in range(500):\n'
        '        cur.execute("SELECT total FROM orders WHERE user_id = %s", (uid,))\n')
    change.git(root, "add", ".")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "orders")
    gh.head = change.sha_of(root, "HEAD")
    attempted = []
    original = run.run_states

    def check(root, ch, it, states, found, st, config):
        assert st["sizes_where"] == "local"
        attempted.append(it["kind"])
        if it["kind"] == "query":
            return [], [{"state": state, "why": "sandbox unavailable at private-path"} for state in states]
        return original(root, ch, it, states, found, st, config)

    monkeypatch.setattr(run, "run_states", check)
    prcli.publish(root, title="Orders", summary="Load totals.")
    assert "loop" in attempted and "query" in attempted, attempted
    assert any(r["kind"] == "loop" and r["basis"] == "read" for r in store.load(root))
    assert "Database sandbox" in gh.body and "private-path" not in gh.body
    assert "No matching screen render profile" in gh.body
    attempted.clear()
    prcli.publish(root, number=7)
    assert "loop" not in attempted and "query" in attempted
    assert gh.body.count(prcli.START) == 1


def test_worktree_reuses_only_matching_clean_codecop_proof(remote, monkeypatch):
    from codecop.proofs import localreview, store
    root, gh = remote
    peer = root.parent / "peer"
    change.git(root, "worktree", "add", "-q", "--detach", str(peer), gh.head)
    item = {"id": "l_123", "kind": "loop", "fingerprint": "abc", "must_show": ["bounded"]}
    ch = {"commit": gh.head, "base": gh.base, "dirty": False}
    proof = store.proof(peer, ch, item, "bounded", basis="read", by="codecop")
    store.proof(peer, ch, item, "bounded", basis="claimed", by="agent")
    store.proof(peer, {**ch, "dirty": True}, item, "bounded", basis="read", by="codecop")
    store.proof(peer, {**ch, "base": gh.head}, item, "bounded", basis="read", by="codecop")
    doc = {"items": store.apply([item], [], root)}
    found = {"change": ch, "items": [item]}
    settings = {"only_codecop_proof": False, "ci_run_max": 0, "ci_sizes_max": 0}
    localreview.verify_missing(root, doc, found, settings, {})
    assert doc["items"][0]["proof"][0]["record"] == proof["id"]
    assert not doc["local_gaps"]
    changed = dict(item, fingerprint="changed")
    doc = {"items": store.apply([changed], [], root)}
    localreview.verify_missing(root, doc, dict(found, items=[changed]), settings, {})
    assert doc["items"][0]["proof"][0]["status"] == "missing"
    assert doc["local_gaps"] == ["Verification limit reached (1)"]


def test_review_preserves_existing_outcomes_and_continues_after_error(remote, monkeypatch):
    from codecop.proofs import localreview, run, store
    root, gh = remote
    ch = {"base": gh.base, "commit": gh.head}
    rows = [{"id": f"q_{n}", "kind": "query", "fingerprint": str(n), "must_show": ["same rows", "figures"]}
            for n in range(3)]
    store.proof(root, ch, rows[0], "same rows", by="codecop", basis="shown", outcome="does_not_hold")
    calls = []

    def check(root, ch, item, states, found, settings, cfg):
        calls.append((item["id"], states))
        if len(calls) == 1:
            raise RuntimeError("private detail")
        return [], []

    monkeypatch.setattr(run, "run_states", check)
    doc = {"items": store.apply(rows, store.load(root), root)}
    localreview.verify_missing(root, doc, {"change": ch, "items": rows},
                               {"ci_run_max": 2, "ci_sizes_max": 1, "only_codecop_proof": False}, {})
    assert calls == [("q_0", ["figures"]), ("q_1", ["same rows"])]
    assert "private detail" not in str(doc["local_gaps"])
    assert len(doc["local_gaps"]) == 3
    assert doc["items"][0]["proof"][0]["status"] == "not_shown"


def test_local_pr_compares_sqlite_query_without_login(tmp_path, monkeypatch):
    from codecop.proofs import github
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    root = tmp_path / "app"
    root.mkdir()

    def git(*args):
        change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", *args)

    git("init", "-qb", "main")
    (root / "codecop.toml").write_text('[discover]\ndefault_engine="sqlite"\n[prove]\nci_sizes_max=0\n')
    (root / "schema.sql").write_text("CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER, total INTEGER);")
    source = root / "db.py"
    source.write_text('import sqlite3\ndef report(conn):\n    return conn.execute("SELECT total FROM orders WHERE user_id = 1").fetchall()\n')
    git("add", ".")
    git("commit", "-qm", "initial")
    git("checkout", "-qb", "topic")
    source.write_text(source.read_text().replace("user_id = 1", "user_id = 1 ORDER BY total"))
    git("commit", "-qam", "sort")
    doc, _, files, _ = github.collect(root, "main", False, attachments=False, verify=True)
    query, = [it for it in doc["items"] if it["kind"] == "query"]
    assert {p["state"] for p in query["proof"] if p["status"] == "shown"} == {"same rows", "reads no more"}
    assert not files and doc["local_gaps"] == ["Query sizing limit reached (1)"]
