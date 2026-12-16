"""Integration of the general prover, its independent review and final scan review."""

from types import SimpleNamespace

import pytest

from codecop import generalhunt, generalprove as gp, sceptic
from codecop.prover import Purse


class Sandbox:
    def __init__(self, *runs):
        self.runs = iter(runs)

    def run(self, **kwargs):
        outputs = next(self.runs)
        if outputs is None:
            return {"ok": False, "reason": "compile failed"}
        examples = [{"i": i, "old": {"text": str(x)}} for i, x in enumerate(outputs)]
        return {"ok": True, "result": {"data": {"examples": examples}}}


lead = {"id": "G1", "title": "Zero case", "function_at": "app.py:1", "pass": "general"}
cases = [{"case": "0", "expected": "0", "intent": "app.py:1"}, {"case": "1", "control": True, "expected": "1"}]


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    (tmp_path / "app.py").write_text("def count(x): return x or 2  # count includes zero\n")
    return tmp_path


@pytest.mark.parametrize("outputs,review,verdict", [
    (None, "ABSENT", "reproduced"), ([0, 1], "UNSAFE", "reproduced"), ([0, 1], "SAFE", "proven"),
    ([0, 1], "UNSURE", "reproduced"), ([0, 2], "SAFE", "fix_not_proven"),
    ([2, 1], "SAFE", "fix_not_proven"), ([], "SAFE", "fix_not_proven"),
])
def test_baseline_survives_repair(app, outputs, review, verdict):
    built = {"old": "original", "new": "patched" if outputs is not None else None, "imports": []}
    m = gp.measure(Sandbox([2, 1], outputs or None), built, cases, "site")
    assert m["ok"] and m["verdict"]["bug_shown"]
    if not outputs:
        assert m["verdict"]["wrong_after"] is None and m["rows"][0]["after"] is None
    rec = gp.judge(lead, {"measured": m, "answer": {"cases": cases, "fix_words": "return x"},
                          "review": {"verdict": "FAITHFUL", "repair": review}}, app)
    assert rec["verdict"] == verdict
    f = gp.finding_of(lead, rec)
    verified = verdict == "proven"
    assert f["general"]["reproduced"] and f["general"]["repair_verified"] is verified
    assert ("fix" in f) is verified
    assert f["outcome"]["state"] == ("fixed" if verified else "blocked")


def test_missing_measurement_is_not_a_failure():
    assert not gp.measure(Sandbox([2]), {"old": "original", "new": None, "imports": []}, cases, "site")["ok"]


@pytest.mark.parametrize("invalid_fix", [True, False])
def test_isolated_run_without_a_usable_repair(app, monkeypatch, invalid_fix):
    from codecop import exec as execution
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "snippets")
    ex = Sandbox([2, 1])
    ex.level = "snippets"
    monkeypatch.setattr(execution.Exec, "of", lambda *args: ex)
    answer = {"route": "pure_function", "names": ["count"], "file": "app.py", "cases": cases,
              "driver": "def scenario(case): return count(case)"}
    if invalid_fix:
        answer["fix"] = [{"old": "cannot match", "new": "return x"}]
    rec = gp.prove_one(lead, app, app, None, None, generalhunt.settings_of(None), {"answer": answer})
    assert rec["verdict"] == "not_reviewed" and rec["measured"]["verdict"]["bug_shown"]
    assert not gp.finding_of(lead, rec)["general"]["reproduced"]


def test_package_first_review_and_final_gate(app, monkeypatch):
    from codecop import generalpackage
    prompts = []

    def run(prompt, schema, *args, **kw):
        prompts.append(prompt)
        answer = {"route": "package", "file": "app.py", "cases": cases, "driver": "from app import count",
                  "notes": "", "fix_words": "return x"} if schema is gp.SCHEMA else {"before_fidelity": "FAITHFUL", "oracle_fidelity": "FAITHFUL", "repair": "SAFE"}
        return SimpleNamespace(output=answer, cost_usd=0.1, model="test")

    runner = SimpleNamespace(run=run)
    m = gp.measure(Sandbox([2, 1], [0, 1]), {"old": "old", "new": "new", "imports": []}, cases, "site")
    monkeypatch.setattr(generalpackage, "run", lambda *args: ({"files": ["app.py"]}, [], m))
    rec = gp.prove_one(lead, app, app, runner, Purse(5, 1), generalhunt.settings_of(None), None, review_runner=runner)
    assert len(prompts) == 2 and 'route "package"' in prompts[0] and "LIFTS" not in prompts[0]
    assert rec["verdict"] == "proven"
    deps = gp._deps(app, lead, rec)
    (app / "another.py").write_text("x = 1")
    assert gp._deps(app, lead, rec) != deps
    f = gp.finding_of(lead, rec)
    assert f["proof"]["level"] == "function"
    sceptic.apply({"findings": [f]}, app, app)
    assert not f["general"]["repair_verified"] and not f["outcome"]["evidence"]["repair_verified"]
    assert "fix" not in f


def test_browser_failure_survives_final_review_without_a_cheaper_query(app):
    rec = {"answer": {"route": "browser"}, "verdict": "reproduced",
           "browser": {"before": "Bad selection", "artifacts": [{"kind": "screenshot"}]}}
    f = gp.finding_of(lead, rec)
    answers = {"input": "reachable", "exists": "no", "runs": "client_code", "value": "yes", "cheaper": "none"}
    review = {"answers": {k: {"answer": v} for k, v in answers.items()}}
    assert sceptic.outcome_for(f, review) is None
    assert "Bad selection" in sceptic.prompt_for([f]) and "8. cheaper" not in sceptic.prompt_for([f])
    old = sceptic.key_of(app, f)
    f["general"]["browser"]["before"] = "Different failure"
    assert old != sceptic.key_of(app, f)
    review["answers"]["exists"]["answer"] = "yes"
    assert sceptic.outcome_for(f, review)["state"] == "nothing_to_gain"


def test_final_reviewer_can_deny_repair_and_keep_failure(app, monkeypatch):
    rec = {"answer": {"route": "package", "fix_words": "change count"}, "verdict": "proven",
           "measured": gp.measure(Sandbox([2, 1], [0, 1]), {"old": "original", "new": "fixed", "imports": []}, cases, "site")}
    f = gp.finding_of(lead, rec)
    answers = {"input": "reachable", "exists": "no", "runs": "library_api", "value": "yes", "use": "changes_behaviour",
               "deliberate": "no", "variants": "none"}
    row = {"id": f["id"], **{k: {"answer": v, "note": "unrelated change", "evidence": "app.py:1"} for k, v in answers.items()}}
    runner = SimpleNamespace(run=lambda *a, **k: SimpleNamespace(output={"reviews": [row]}))
    sceptic.apply({"findings": [f]}, app, app, runner=runner)
    assert f["outcome"]["state"] == "blocked" and f["outcome"]["evidence"]["reproduced"]
    assert f["general"]["reproduced"] and not f["general"]["repair_verified"] and "fix" not in f


@pytest.mark.parametrize("before,oracle,ref,status", [
    ("FAITHFUL", "UNSURE", "app.py:1", "owner_question"),
    ("FAITHFUL", "UNFAITHFUL", "missing.py:1", "owner_question"),
    ("FAITHFUL", "UNFAITHFUL", "app.py:1", "set_aside"),
    ("UNSURE", "UNSURE", "", "set_aside"),
    ("UNFAITHFUL", "FAITHFUL", "app.py:1", "set_aside"),
])
def test_disputed_expectations_are_questions_only_for_trusted_runs(app, before, oracle, ref, status):
    from codecop import checks, reproduction
    m = gp.measure(Sandbox([2, 1], [0, 1]), {"old": "old", "new": "new", "imports": []}, cases, "site")
    rv = gp.review_of({"before_fidelity": before, "oracle_fidelity": oracle, "repair": "SAFE",
                       "differences": [{"what": "Sibling API", "at": ref, "effect": "create"}]}, app)
    rec = gp.judge(lead, {"measured": m, "answer": {"cases": cases, "fix_words": "return x"}, "review": rv}, app)
    assert rec["verdict"] == status
    f = gp.finding_of(lead, rec)
    assert not rec["reproduced"] and not rec["repair_verified"] and not reproduction.result(f)
    assert f["outcome"]["state"] == "not_judged" and "fix" not in f
    qs = checks.of_finding(f, {})
    if status == "owner_question":
        q, = qs
        message = checks.message(q, "check_answer")
        assert "Observed" in message and "assumed" in message and "intended=true|false" in message
        assert "return x" not in message and "missing.py" not in message
    else:
        assert not qs


def test_question_shows_the_changed_field_after_a_long_shared_prefix():
    row = {"before": {"items": list(range(30)), "status": "pending"},
           "expected": {"items": list(range(30)), "status": "rejected"}}
    question = gp._observation(row)
    assert "status" in question and "pending" in question and "rejected" in question and "items" not in question


def test_test_pin_preserves_both_sides_of_a_contract_dispute(app):
    (app / "test_app.py").write_text("assert count(0) == 2\n")
    m = gp.measure(Sandbox([2, 1]), {"old": "old", "new": None, "imports": []}, cases, "site")
    rv = gp.review_of({"before_fidelity": "FAITHFUL", "oracle_fidelity": "UNFAITHFUL", "repair": "ABSENT",
                       "differences": [{"what": "Test", "at": "test_app.py:1", "effect": "create"}],
                       "pinned_by_test": "test_app.py:1"}, app)
    rec = gp.judge(lead, {"measured": m, "answer": {"cases": cases}, "review": rv}, app)
    question = gp.finding_of(lead, rec)["outcome"]["evidence"]["check"]
    assert "Compare test_app.py:1 with app.py:1" in question and not rec["reproduced"]
    assert "Input 0. Observed 2. The scenario assumed 0." in question
    assert not gp.finding_of(lead, rec)["proof"]["measures"]
