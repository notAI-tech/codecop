"""Local-only PR investigations. A scripted runner never invokes a provider."""
import json
import subprocess

import pytest

from codecop import agent, budget
from codecop.archmap import investigate


ELEMENT = dict(id="users", label="Users", file="users.tsx", line=1, status="added", fields=["count"],
               lineage=[dict(steps=[dict(file="api.py", line=2)], stop="Filters unresolved")])
CLAIM = dict(element="users", claim="Only active users contribute to count.", at=["users.tsx:1", "api.py:2"],
             unresolved="Runtime flags")
PROPOSAL = {"proposals": [CLAIM]}
CHECK = {"approved": [0]}


class Runner:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def run(self, prompt, schema, cwd, *, max_budget_usd, **kwargs):
        self.calls.append((prompt, max_budget_usd, {p.name: p.read_text() for p in cwd.iterdir()}))
        out = next(self.responses)
        if isinstance(out, Exception):
            raise out
        return agent.AgentResult(out, cost_usd=0.05)


@pytest.fixture
def checkout(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()
    git("init", "-q")
    (tmp_path / "users.tsx").write_text("return <div>{count}</div>")
    (tmp_path / "api.py").write_text("def get():\n    return users.filter(active=True).count()\n\n")
    (tmp_path / "elsewhere.py").write_text("unrelated = True")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    sha = git("rev-parse", "HEAD")

    def run(runner=None, limit=None, elements=None, **kwargs):
        return investigate.run(tmp_path, {"elements": elements or [ELEMENT]}, cache=tmp_path / "store",
                               runner=runner, max_usd=limit, **kwargs)
    run.path = tmp_path
    run.sha = sha
    return run


def test_cache_by_contents_and_commit(checkout):
    fake = Runner(PROPOSAL, CHECK)
    assert checkout(fake, 0)["calls"] == 0
    result = checkout(fake)
    assert result["proposals"] == [CLAIM] and not result["gaps"] and result["cost_usd"] == 0.1
    assert set(fake.calls[0][2]) == {"users.tsx", "api.py"}
    assert checkout(None, 0)["cached"] == 2
    (checkout.path / "api.py").write_text("def get():\n    return users.count()")
    assert not checkout(None, 0)["proposals"]
    assert checkout(None, 0, head=checkout.sha)["proposals"] == [CLAIM]
    assert not checkout(None, 0, model="different", head=checkout.sha)["proposals"]


def test_rejects_wrong_scope_blank_and_out_of_range(checkout):
    (checkout.path / "alias.py").symlink_to("elsewhere.py")
    rows = [dict(CLAIM, at=["users.tsx:1", ref]) for ref in
            ("api.py:3", "api.py:10", "elsewhere.py:1", "alias.py:1", "../private.py:1", "users.tsx:1")]
    fake = Runner({"proposals": rows + [dict(CLAIM, element="other")]})
    result = checkout(fake, candidate_files=["alias.py", "../private.py"])
    assert not result["proposals"] and result["calls"] == 1 and result["gaps"]
    assert set(fake.calls[0][2]) == {"users.tsx", "api.py"}


@pytest.mark.parametrize("answer", [{"approved": []}, {"approved": [True]}, {"approved": [1]}])
def test_independent_rejection(checkout, answer):
    result = checkout(Runner(PROPOSAL, answer))
    assert result["calls"] == 2 and not result["proposals"] and result["gaps"]


def test_both_phases_can_top_up_and_pay_for_failed_attempts(checkout):
    exhausted = agent.AgentError("error_max_budget_usd")
    fake = Runner(exhausted, PROPOSAL, exhausted, CHECK)
    result = checkout(fake)
    first, retry, verify, retry_verify = [call[1] for call in fake.calls]
    assert retry == pytest.approx(first * 2) and retry_verify == pytest.approx(verify * 2)
    assert result["proposals"] == [CLAIM] and result["calls"] == 4
    record = json.loads((checkout.path / "store" / budget.LEDGER_FILE).read_text())["runs"][-1]
    assert result["cost_usd"] == record["spent_usd"] > 0.1
    assert len(record["calls"]) == 4


def test_verification_reserve_explicit_cap_and_resumption(checkout):
    fake = Runner(PROPOSAL, agent.AgentError("error_max_budget_usd"))
    result = checkout(fake, 1.0)
    assert fake.calls[0][1] <= 0.5
    assert result["calls"] == 2 and result["cost_usd"] <= 1.0
    assert not result["proposals"] and "budget" in result["gaps"][0]
    assert not checkout(None, 0)["proposals"]
    resumed = checkout(Runner(CHECK))
    assert resumed["cached"] == resumed["calls"] == 1 and resumed["proposals"] == [CLAIM]


@pytest.mark.parametrize("exc,reason", [(agent.UsageLimitError("usage"), "provider"), (agent.AgentError("error"), "agent")])
def test_no_money_retry_for_provider_limit_or_errors(checkout, exc, reason):
    result = checkout(Runner(exc))
    assert result["calls"] == 1 and reason in result["gaps"][0]


def test_skip_complete_and_removed_paths_scale_with_input(checkout):
    assert not checkout(Runner(), elements=[dict(ELEMENT, status="removed"),
                                           dict(ELEMENT, lineage=[dict(stop="")])])["calls"]
    small = checkout(Runner({"proposals": []}))
    (checkout.path / "api.py").write_text("# more source\n" * 6000)
    large = checkout(Runner({"proposals": []}))
    assert small["budget_usd"] < large["budget_usd"]


def test_masks_source_and_hints_preserving_sql_line_numbers(checkout):
    text = "password=private-value"
    (checkout.path / "query.sql").write_text("-- " + text + "\nSELECT COUNT(*) FROM users")
    proposal = dict(CLAIM, at=["users.tsx:1", "query.sql:2"])
    fake = Runner({"proposals": [proposal]}, CHECK)
    result = checkout(fake, elements=[dict(ELEMENT, label=text, fields=[], lineage=[])],
                      candidate_files=["query.sql"])
    assert result["proposals"] == [proposal]
    for prompt, _, files in fake.calls:
        assert "private-value" not in prompt
        assert files["query.sql"] == "\nSELECT COUNT(*) FROM users"


def test_preserves_valid_subset_and_does_not_rewrite_on_cache_hit(checkout):
    mixed = {"proposals": [CLAIM, dict(CLAIM, at=["users.tsx:1", "wrong.py:42"])]}
    assert not checkout(Runner(mixed, agent.AgentError("failed")))["proposals"]
    result = checkout(Runner(CHECK))
    assert result["cached"] == result["calls"] == 1 and result["proposals"] == [CLAIM]
    assert "invalid" in result["gaps"][0]
    timestamps = {p: p.stat().st_mtime_ns for p in (checkout.path / "store").iterdir()}
    assert checkout(None, 0)["proposals"] == [CLAIM]
    assert timestamps == {p: p.stat().st_mtime_ns for p in timestamps}


def test_file_edited_while_checking_never_published(checkout):
    class ChangingRunner(Runner):
        def run(self, *args, **kwargs):
            (checkout.path / "api.py").write_text("def get():\n    return []")
            return super().run(*args, **kwargs)
    result = checkout(ChangingRunner(PROPOSAL, CHECK))
    assert not result["proposals"] and "changed" in result["gaps"][0]


def test_malformed_cache_does_not_produce_a_claim(checkout):
    checkout(Runner(PROPOSAL, CHECK))
    cache = next(p for p in (checkout.path / "store").iterdir() if p.name != budget.LEDGER_FILE)
    doc = json.loads(cache.read_text())
    for record in doc["verdicts"].values():
        record["answer"] = "invalid"
    cache.write_text(json.dumps(doc))
    result = checkout(None, 0)
    assert not result["proposals"] and result["gaps"] and not result["calls"]
