
import pytest

from codecop import mcpserver, mcpschema, prcli
from codecop.archmap import progressive
from codecop.proofs import change, github, push


def commit(root, msg):
    change.git(root, "add", ".")
    change.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", msg)
    return change.sha_of(root, "HEAD")


def ask(server, tool, args):
    return server.handle(dict(id=1, jsonrpc="2.0", method="tools/call", params=dict(name=tool, arguments=args)))["result"]


@pytest.fixture
def feature(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    change.git(root, "init", "-q", "-b", "main")
    (root / "share.py").write_text("def share(a, b):\n    return a / 100\n")
    base = commit(root, "base")
    change.git(root, "switch", "-qc", "feature")
    (root / "share.py").write_text("def share(a, b):\n    return a / b\n")
    return root, base


def test_agent_submission_reaches_pr_and_map_without_full_build(feature):
    root, base = feature
    server = mcpserver.Server(None, root=root, extended=True)
    assert "behavior" in mcpschema.props("note")
    claim = dict(element="Share", before="Divides by 100", before_at=["share.py:2"],
                 after="Divides by all rows", after_at=["share.py:2"], unresolved="Check empty inputs")
    args = dict(kind="logic", behavior=claim)
    assert ask(server, "note", dict(args, where="hosted"))["isError"]
    assert not ask(server, "note", args)["isError"]
    head = commit(root, "denominator")
    doc, counts, files, labels = github.collect(root, base, False)
    local = github._body("test/repo", doc, counts, files, labels, None)
    assert "Divides by all rows" in local.split("<details>")[0]
    assert "Divides by 100" in local and "Check empty inputs" in local
    assert "Divides by" not in prcli._team_review(doc, counts, "#review")
    data, _ = push.payload(doc, [], repo="test/repo", branch="feature", pr_number=12)
    assert data["list"]["behavior"] == [claim]
    assert "share.py" in progressive.scope_files(doc)
    result = ask(server, "context", {"architecture": "share"})
    assert not result["isError"] and "Divides by all rows" in result["content"][0]["text"]
    change.git(root, "switch", "-q", "main")
    assert not progressive.context(root, "share")
    change.git(root, "merge", "--ff-only", "feature")
    assert head[:8] in progressive.context(root, "share")
    (root / "README.md").write_text("no logic changes")
    commit(root, "docs")
    assert head[:8] in progressive.context(root, "share")
    (root / "share.py").unlink()
    assert not progressive.context(root, "share")


def test_alternatives_do_not_leak_into_a_different_branch(feature):
    root, base = feature
    head = commit(root, "change")
    element = dict(file="share.py", line=1, label="Percent", status="added",
                   lineage=[dict(route="/api/value", stop="Partial", steps=[
                       dict(kind="query", label="COUNT", confidence="inferred", file="share.py", line=2)])])
    doc = dict(change=dict(base=base, commit=head, dirty=True), ui_changes=dict(elements=[element]))
    progressive.snapshot(root, doc)
    assert not progressive.context(root, "overview")
    doc["change"]["dirty"] = False
    progressive.snapshot(root, doc)
    res = progressive.context(root, "COUNT")
    assert "Percent → /api/value → SQL at share.py:2" in res and "partial" in res
    change.git(root, "switch", "-qc", "other", base)
    (root / "share.py").write_text("def share(a, b):\n    return a / b\n")
    commit(root, "same content, different branch")
    assert not progressive.context(root, "overview")


def test_non_ui_pr_records_reachable_callers_without_full_map(tmp_path, monkeypatch):
    from codecop.archmap import change as logic
    from test_logic_change import repo, ORDERS2

    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    logic.pr_details(root, change.sha_of(root, "HEAD~1"), change.sha_of(root, "HEAD"))
    assert "POST /orders" in progressive.context(root, "orders")
    assert not (root / "archmap.json").exists()
