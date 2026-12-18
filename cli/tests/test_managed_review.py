"""The authoring client requests review. CodeCop owns verification and publication replay."""
import pytest

from codecop import agent, changereview, prpreview, reviewchecks, reviewmcp, reviewplan
from codecop.proofs import change
from test_archmap_investigate import Runner
from test_changecli import repo  # noqa: F401
from test_prcli import checkout, remote  # noqa: F401


def test_existing_selector_needs_verified_source_and_real_execution(repo, monkeypatch):
    root, git = repo
    (root / "test_cost.py").write_text("from cost import cost\ndef test_free():\n    assert cost(0) == 0\n")
    git("add", ".")
    git("commit", "-qm", "Test")
    git("branch", "-f", "main", "HEAD")
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    scope = changereview.snapshot(root)[1]
    row = dict(id="price", path="cost.py", line=2, title="Price", state="untested")
    proposal = dict(element="price", claim="A zero quantity costs zero.",
                    at=["cost.py:2", "test_cost.py:3"], unresolved="")
    fake = Runner({"proposals": [proposal]}, {"approved": [0]})
    fake.billing_mode = lambda: "plan"
    monkeypatch.setattr(agent, "get_runner", lambda _: fake)
    plan = reviewplan.investigate(root, scope, [row], None)
    assert plan["calls"] == 2 and plan["proposals"] == [proposal], plan
    check, = plan["related"]
    assert check["selector"] == "test_free" and check["state"] == "untested" and check["related"]
    monkeypatch.setattr(reviewplan, "config_of", lambda _: {"agent": {"pr_budget_usd": 0}})
    cached = reviewplan.investigate(root, scope, [row], None)
    assert cached["cached"] == 2 and not cached["calls"]
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 4\n")
    miss = reviewplan.investigate(root, scope, [row], None)
    assert not miss["calls"] and "zero" in miss["gaps"][0]


def test_mcp_uses_active_client_and_test_results_do_not_mask_failure(remote, monkeypatch):
    root, gh = remote
    (root / "test_quantity.py").write_text("def test_quantity():\n    assert False\n")
    change.git(root, "add", "test_quantity.py")
    change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "Add test")
    gh.head = change.sha_of(root, "HEAD")
    calls = []

    def execute(root, *, base, check):
        calls.append(check["id"])
        return dict(check, state="failed", evidence="Assertion failed", detail="Private detail")

    monkeypatch.setattr(reviewchecks, "run", execute)
    monkeypatch.setattr(agent, "get_runner", lambda _: pytest.fail("recursive model invocation"))
    token = agent.mcp_client.set("codex")
    try:
        first = reviewmcp.call(root, "preview_pr", {"checkout": str(root)})["structuredContent"]
        assert calls and first["verification"]["tasks"]
        report = dict(review_id=first["review_id"], runner="pytest", passed=17, failed=0, skipped=1)
        result = reviewmcp.call(root, "preview_pr", {"test_report": report})["structuredContent"]
        assert result["preview_id"] != first["preview_id"]
        assert "17 passed" in result["body"] and "Assertion failed" in result["body"]
        assert "Private detail" not in result["body"]
        with pytest.raises(ValueError, match="clean review_id"):
            prpreview.preview(root, test_report=dict(report, review_id="stale"))
        monkeypatch.setattr(reviewplan, "investigate", lambda *a: pytest.fail("publish must only replay"))
        prpreview.publish(root, preview_id=result["preview_id"], draft=True)
        assert gh.body == result["body"] and len(calls) == 1
    finally:
        agent.mcp_client.reset(token)


@pytest.mark.parametrize("invalid", [{"failed": False}, {"runner": "other\n@name"}, {"skipped": -1},
                                     {"command": "pytest"}, {"passed": 0}, {"passed": 10**8}])
def test_no_free_text_or_invalid_counts(invalid):
    report = dict(review_id="current", runner="pytest", passed=1, failed=0, skipped=0)
    with pytest.raises(ValueError):
        reviewplan.validate_report({**report, **invalid}, "current")


def test_stale_preview_does_not_start_verification(remote, monkeypatch):
    root, gh = remote
    monkeypatch.setattr(changereview, "prepare", lambda *a, **kw: pytest.fail("stale preview"))
    gh.base = gh.head
    with pytest.raises(ValueError, match="target or head"):
        prpreview.preview(root, number=7)
