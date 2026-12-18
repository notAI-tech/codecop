"""End-to-end product review with real Git revisions, scripted agents and isolated test observations."""
import json
from pathlib import Path

import pytest

from codecop import agent, behaviorchecks, changereview, prpreview, reviewchecks, reviewmcp, reviewplan
from codecop.archmap import knowledge
from test_changecli import repo  # noqa: F401


def change_price(root, git):
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    (root / "test_cost.py").write_text(
        "from cost import cost\ndef test_price():\n    assert cost(3) == 9\n"
        "def test_free():\n    assert cost(0) == 0\n"
        "def test_other():\n    assert True\n")
    git("add", ".")
    git("commit", "-qm", "Price")


@pytest.fixture
def active(repo, monkeypatch):
    root, git = repo
    change_price(root, git)
    token = agent.mcp_client.set("codex")
    calls = []

    def execute(root, check, before, source):
        if not check.get("selector"):
            return {"state": "differs", "inputs": 4, "differed": 3}
        name = check["selector"]
        old = check.get("_substitute")
        if old:
            assert old[1] == b"def cost(n: int):\n    return n * 2\n"
        calls.append((name, bool(old)))
        if name == "test_other":
            return {"state": "test_passed"}
        return {"state": "assertion_failed" if old and name == "test_price" else "test_passed",
                "hits": [0], "direct": [0]}

    monkeypatch.setattr(reviewchecks, "_execute", execute)
    try:
        first = changereview.review(root)
        candidate, = first["behaviors"]
        note = dict(id=candidate["id"], area="Order pricing", rule="Unit price",
                    before="2 per unit", before_at=["cost.py:2"], after="3 per unit", after_at=["cost.py:2"])
        yield root, git, calls, dict(review_id=first["review_id"], changes=[note])
    finally:
        agent.mcp_client.reset(token)


def test_agent_explains_observation_and_merge_retains_no_verdict(active, monkeypatch):
    root, git, calls, report = active
    assert len(calls) == 5
    response = reviewmcp.call(root, "preview_pr", dict(behavior=report))
    assert not response["isError"], response
    result = response["structuredContent"]
    body = result["body"]
    assert "2 per unit | 3 per unit | Test distinguishes change" in body
    assert "Review needed" not in body and "Outputs differed" in body
    row, = result["verification"]["behaviors"]
    assert row["tests"] == ["test_cost.py::test_free", "test_cost.py::test_price"]
    assert {e["outcome"] for e in row["evidence"]} == {"distinguished", "reached"}
    monkeypatch.setattr(reviewplan, "investigate", lambda *a: pytest.fail("publication executed a model"))
    saved, _ = prpreview._prepare(root, base="", remote=False, behavior=report, number=None, title="", summary="", replay=True)
    assert saved["body"] == body and len(calls) == 5
    assert prpreview.preview(root, behavior=report)["preview_id"] == result["preview_id"]
    assert knowledge.recall(root, "main", ["cost.py"]) == []
    git("switch", "-q", "main")
    git("merge", "--ff-only", "feature")
    prior, = knowledge.recall(root, "HEAD", ["cost.py"])
    assert prior["area"] == "Order pricing" and "status" not in prior and "evidence" not in prior
    assert prior["tests"] == row["tests"]
    assert "3 per unit" in changereview.context(root, paths=["cost.py"], remote=False)["text"]


def test_no_unrelated_assertion_or_count_can_supply_evidence(active):
    root, _, _, report = active
    row = changereview.review(root)["behaviors"][0]
    public = reviewmcp.call(root, "review", {})["structuredContent"]
    assert public["verification"]["behaviors"] == [row] and "behaviors" not in public
    assert not any("sites" in c or "hits" in c for c in public["checks"])
    observed = dict(path="test_cost.py", selector="test_free", line=2, sites=[dict(file="cost.py", line=2)],
                    state="passed", hits=[0], direct=[], counterchecks={"cost.py": {"state": "failed", "lines": [2]}})
    assert behaviorchecks.evidence([row], [observed])[0]["status"] == "reached"
    assert behaviorchecks.evidence([row], [dict(observed, hits=[])])[0]["status"] == "unverified"
    assert behaviorchecks.evidence([row], [observed, dict(observed, state="failed")])[0]["status"] == "failed"
    result = prpreview.preview(root, test_report=dict(review_id=report["review_id"], runner="pytest",
                                                     passed=300, failed=0, skipped=1))
    assert not result["verification"]["behaviors"][0].get("interpreted")


@pytest.mark.parametrize("patch", [
    {"before_at": ["cost.py:1"]}, {"after_at": ["test_cost.py:3"]}, {"id": "unknown"},
    {"after_at": ["cost.py:2", "../test.py:1"]}, {"status": "verified"}, {"after": "token=abcdef"},
])
def test_rejects_fabricated_anchors_and_agent_verdicts(active, patch):
    root, _, _, report = active
    with pytest.raises(ValueError):
        prpreview.preview(root, behavior=dict(report, changes=[dict(report["changes"][0], **patch)]))
    with pytest.raises(ValueError, match="review_id"):
        prpreview.preview(root, behavior=dict(report, review_id="old"))
    assert not knowledge.recall(root, "HEAD", ["cost.py"])


def test_standalone_agent_compares_both_sources_in_shared_budget(repo, monkeypatch):
    root, git = repo
    change_price(root, git)
    seen = []

    class Runner:
        def billing_mode(self):
            return "plan"

        def run(self, prompt, schema, cwd, **kw):
            seen.append(prompt)
            assert "* 2" in (cwd / ".codecop-before/cost.py").read_text()
            assert "* 3" in (cwd / "cost.py").read_text()
            if len(seen) == 1:
                context = json.loads(prompt.splitlines()[-1])
                decision = next(row for row in context["elements"] if row.get("area"))
                result = dict(proposals=[dict(element=decision["id"], area="Order pricing", rule="Unit price",
                                              before="2 per unit", after="3 per unit", claim="3 units should cost 9",
                                              at=["cost.py:2", "test_cost.py:3"], unresolved="")])
            else:
                assert "3 per unit" in prompt
                result = dict(approved=[0])
            return agent.AgentResult(result, cost_usd=.01)

    monkeypatch.setattr(agent, "get_runner", lambda *_: Runner())
    monkeypatch.setattr(reviewchecks, "run", lambda root, base, check: dict(check, state="untested"))
    result = changereview.review(root)
    assert len(seen) == 2, result["verification"]["gaps"]
    row, = result["behaviors"]
    assert row["after"] == "3 per unit" and row["status"] == "unverified"
    assert result["verification"]["cost_usd"] == .02
    assert "Agent interpretation" in prpreview.preview(root)["body"]
    assert len(seen) == 2


def test_working_observations_do_not_become_history(repo, monkeypatch):
    root, _ = repo
    (root / "cost.py").write_text("def cost(n: int):\n    return n + 3\n")
    monkeypatch.setattr(reviewchecks, "run", lambda root, base, check: check)
    row, = changereview.review(root)["behaviors"]
    assert row["before"] == "Multiplication" and row["after"] == "Addition"
    assert knowledge.recall(root, "HEAD", []) == []


def test_team_reports_keep_proof_state_and_private_history_local(active):
    from codecop.productreview import team_reports
    root, _, _, report = active
    p = prpreview.preview(root, behavior=report)
    note, = team_reports(p["verification"]["behaviors"], [])
    assert note["rule"] == "Unit price" and note["element"] == "Order pricing"
    assert not {"status", "evidence", "tests", "publish", "prior"} & note.keys()


def test_citation_selects_unchanged_regression_test_once(repo, monkeypatch):
    root, git = repo
    (root / "test_checkout.py").write_text(
        "from cost import cost\ndef test_order():\n    assert cost(3) == 9\n"
        "def test_unrelated():\n    assert True\n")
    git("switch", "-q", "main")
    git("add", ".")
    git("commit", "-qm", "Existing integration test")
    git("switch", "-qc", "price")
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    git("commit", "-qam", "Price")
    calls = []

    def execute(root, check, before, source):
        if not check.get("selector"):
            return {}
        calls.append(check["selector"])
        return {"state": "test_passed", "hits": [0]}

    monkeypatch.setattr(reviewchecks, "_execute", execute)
    monkeypatch.setattr(reviewplan, "investigate", lambda *_: {"active": True})
    result = changereview.review(root)
    row, = result["behaviors"]
    assert row["id"] in result["text"] and not calls
    report = dict(review_id=result["review_id"], changes=[
        dict(id=row["id"], area="Orders", rule="Unit price", before="Two", before_at=["cost.py:2"],
             after="Three", after_at=["cost.py:2", "test_checkout.py:3"])])
    for _ in range(2):
        preview = prpreview.preview(root, behavior=report, remote=False)
        assert "Test reached code" in preview["body"]
    assert calls == ["test_order"]
    assert "Agent interpretation" in knowledge.context(root, ["cost.py"], "")[0]


def test_setup_gaps_are_investigated_once_per_file(repo, monkeypatch):
    root, git = repo
    change_price(root, git)
    rows = [dict(id=name, selector=name, path="test_cost.py", line=3, state="untested", code="missing_git")
            for name in ("test_price", "test_free")]
    scope = changereview.snapshot(root)[1]
    seen = []

    def investigate(root, plan, **kwargs):
        seen.extend(plan["targets"])
        return dict(proposals=[dict(at=["test_cost.py:3"])], gaps=[])

    monkeypatch.setattr(reviewplan.investigation, "run", investigate)
    result = reviewplan.investigate(root, scope, rows, None)
    assert result["setup"] == ["test_cost.py:missing_git"]
    assert reviewplan.investigate(root, scope, rows, result) == result
    assert len(seen) == 1 and seen[0]["setup"] == "missing_git"
    assert not reviewplan.investigate(root, scope, [], result)


@pytest.mark.parametrize("client", ["codex", "subscription"])
def test_learn_setup_after_observed_failure_only(repo, monkeypatch, client):
    root, git = repo
    (root / "basket.json").write_text('{"quantity":3}')
    (root / "test_order.py").write_text(
        "import json\nfrom pathlib import Path\ndef test_order():\n"
        "    assert json.loads(Path('basket.json').read_text())['quantity'] == 3\n")
    git("add", ".")
    git("commit", "-qm", "Check quantity")
    monkeypatch.setenv("CODECOP_STATE_DIR", str(root.parent / "state"))
    calls = []

    def execute(root, check, before, source):
        calls.append(check.get("_setup"))
        return ({"state": "test_passed", "setup_used": "learned"} if check.get("_setup")
                else {"code": "test_incomplete"})

    def plan(root, targets, **kwargs):
        target, = targets["targets"]
        assert target["setup"] == "test_incomplete"
        return dict(proposals=[dict(element=target["id"], claim="Needs the order data",
                                    at=["test_order.py:4", "test_order.py:1"],
                                    setup={"files": ["basket.json"]}, unresolved="")], gaps=[])

    monkeypatch.setattr(reviewchecks, "_execute", execute)
    monkeypatch.setattr(reviewplan.investigation, "run", plan)
    token = agent.mcp_client.set("codex" if client == "codex" else "")
    try:
        result = changereview.review(root)
        if client == "codex":
            row = next(t for t in result["verification"]["tasks"] if t.get("selector"))
            assert calls == [None] and row["code"] == "test_incomplete"
            setup = dict(review_id=result["review_id"], checks=[dict(id=row["id"], files=["basket.json"])])
            for bad in (dict(setup, review_id="stale"), dict(setup, checks=setup["checks"] * 2),
                        dict(setup, checks=[dict(id=row["id"], files=["../basket.json"])]),
                        dict(setup, checks=[dict(id=row["id"], command="install")])):
                assert reviewmcp.call(root, "review", dict(setup=bad))["isError"]
            assert calls == [None]
            response = reviewmcp.call(root, "review", dict(setup=setup))
            assert not response["isError"], response
            result = response["structuredContent"]
            assert reviewmcp.call(root, "review", dict(setup=setup))["isError"]
        assert calls == [None, {"files": ["basket.json"], "import_roots": []}]
        assert not result["verification"]["setup"]
        assert "Saved a passing sandbox setup" in result["text"]
        assert all("_setup" not in row for row in result["checks"])
        assert "basket.json" not in prpreview.preview(root, remote=False)["body"]
        assert len(calls) == 2
    finally:
        agent.mcp_client.reset(token)
