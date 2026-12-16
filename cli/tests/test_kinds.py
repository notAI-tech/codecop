"""Kinds of finding (kinds/, docs/kinds.md): the contract (kind, harm, proof, namespaced reasons), the registry and the
plumbing end to end with the built-in test kind: discover records its call sites with the shared trace, the scan runs its
stage with `--only`, its question goes through the one run budget and the per-item answer store, findings.json and the
bundle carry its findings, and `codecop mcp` answers about them. No agent CLI, no sandbox, no network."""

import json

import pytest
from typer.testing import CliRunner

from codecop import agentfacts, budget, cli, client, kinds
from codecop.agent import AgentResult
from codecop.kinds import pipeline, testkind  # noqa: F401  (registers the test kind)

REPO = '''from flask import Flask
app = Flask(__name__)


def helper(items):
    for item in items:
        compute(item)


def compute(item):
    # codecop-test-kind: compute before=40 after=10
    return item * 2


def tiny():
    # codecop-test-kind: tiny before=2 after=1
    return 1


def merge(a):
    # codecop-test-kind: merge before=30 after=5 differs
    return a


def claim(a):
    # codecop-test-kind: claim before=30 after=10 race
    return a


@app.route("/orders")
def orders():
    helper([1, 2, 3])
    tiny(); merge(1); claim(1)
    # codecop-test-kind: orders before=50 after=48 ask
    return "ok"
'''


def repo(tmp_path):
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "app" / "views.py").write_text(REPO)
    return tmp_path


class Answers:
    """A fake agent: answers the test kind's question, at a cost."""
    name = "fake"

    def __init__(self, after=20.0, cost=0.6):
        self.after, self.cost, self.prompts = after, cost, []

    def billing_mode(self):
        return "api_key"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=None):
        self.prompts.append(prompt)
        ids = [line.split(":", 1)[0] for line in prompt.splitlines()[1:] if ":" in line]
        return AgentResult(output={"answers": [{"id": i, "after": self.after} for i in ids]}, cost_usd=self.cost, duration_s=1.0)


# ---- the contract ------------------------------------------------------------------------------------------------------


def test_registering_checks_name_prefix_and_reasons_and_adds_a_budget_question_kind():
    class Bad(kinds.Kind):
        name, label, one, prefix = "query", "Q", "q", "Z"
    with pytest.raises(kinds.ContractError):
        kinds.register(Bad)

    class Taken(kinds.Kind):
        name, label, one, prefix = "other", "Others", "other", "Q"
    with pytest.raises(kinds.ContractError):
        kinds.register(Taken)

    class Unprefixed(kinds.Kind):
        name, label, one, prefix = "other", "Others", "other", "OT"
        reasons = {"too_small": ("nothing_to_gain", "small")}
    with pytest.raises(kinds.ContractError):
        kinds.register(Unprefixed)
    assert "kind_testkind" in budget.KINDS and budget.STEP_OF["kind_testkind"] == "kind_testkind"
    assert budget.NEXT_STEP["kind_testkind"] == "ask_agent_about_testkind" and budget.ITEMS_PER_CALL["kind_testkind"] == 5
    assert budget.Estimator(budget.agent_settings(None)).per_item("kind_testkind")[2] == "prior"


def test_query_findings_get_kind_harm_and_a_proof_view_of_their_own_fields():
    f = {"finding": "Q-001", "id": "s1", "status": "verified", "variants": [
        {"verdict": "win", "results_match": True, "compared": "rows compared in order", "scales": [
            {"rows": 1000, "baseline": {"ok": True, "read_rows": 1000, "read_bytes": 8000, "result_rows": 10, "duration_ms": 5.0,
                                        "runs_detail": {"duration_ms": [4.8, 5.0, 5.3]}},
             "variant": {"ok": True, "read_rows": 10, "read_bytes": 80, "result_rows": 10, "duration_ms": 0.5,
                         "runs_detail": {"duration_ms": [0.4, 0.5, 0.6]}}}]}]}
    old = json.loads(json.dumps(f))
    data = kinds.with_query_contract({"engine": "postgres", "engine_version": "17", "findings": [f]})
    got = data["findings"][0]
    assert got["kind"] == "query" and got["harm"] == "speed"
    assert {k: v for k, v in got.items() if k not in ("kind", "harm", "proof")} == old, "the query's own fields are untouched"
    p = got["proof"]
    assert [m["name"] for m in p["measures"]] == ["read_rows", "read_bytes", "duration_ms"]
    assert p["measures"][0]["ratio"] == 0.01 and p["measures"][2]["verdict"] is False and p["measures"][2]["spread"]["runs"] == 3
    assert p["sameness"] == {"check": "same_rows", "held": True, "compared": 10, "basis": "rows compared in order"}
    assert p["runtime"] == {"engine": "postgres", "version": "17"} and p["scale"]["at"] == 1000
    assert kinds.query_proof({"variants": []}) is None


# ---- discover: the shared trace ----------------------------------------------------------------------------------------


# ---- the scan, end to end -----------------------------------------------------------------------------------------------

def _scan(root, out, *extra):
    return CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "testkind", *extra],
                              env={"COLUMNS": "200"})


def test_scan_only_the_test_kind_asks_once_under_the_budget_and_reuses_the_answer(tmp_path, monkeypatch):
    root = repo(tmp_path / "r")
    out = tmp_path / "out"
    agent = Answers()
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
    # what the kind measures; the review of the code and the hunt have their own tests
    (root / "codecop.toml").write_text("[review]\nenabled = false\n[hunt]\non = false\n")
    got = _scan(root, out, "--budget", "5")
    assert got.exit_code == 0, got.output
    assert len(agent.prompts) == 1 and "orders before=50" in agent.prompts[0]
    assert not (out / "rank.json").exists(), "the query pipeline did not run"
    data = json.loads((out / "findings.json").read_text())
    found = {f["site"]["symbol"]: f for f in data["findings"]}
    assert all(f["kind"] == "testkind" and f["finding"].startswith("TK-") for f in found.values())
    assert found["compute"]["outcome"]["state"] == "fixed" and found["compute"]["proof"]["measures"][0]["ratio"] == 0.25
    assert found["tiny"]["outcome"]["reason"] == "testkind.too_small"
    assert found["merge"]["outcome"] == {"state": "blocked", "reason": "fix_results_differ", "from": "sandbox", "evidence": {}}
    assert found["claim"]["harm"] == "both" and found["claim"]["proof"]["schedule"] == {"sessions": 2, "operations": 800}
    assert found["orders"]["outcome"]["state"] == "fixed", "the agent's answer (after 20 of 50) was verified"
    assert found["orders"]["origin"]["kind"] == "http" and found["compute"]["origin"]["loop"]["kind"] == "per-item"
    assert data["kinds"]["testkind"]["states"]["fixed"] == 3 and data["kinds"]["testkind"]["harm"] == {"speed": 4, "both": 1}
    ledger = json.loads((out / budget.LEDGER_FILE).read_text())
    calls = [c for r in ledger["runs"] for c in r["calls"]]
    assert [(c["step"], c["items"], c["status"]) for c in calls] == [("kind_testkind", 1, "done")]
    plan = json.loads((out / budget.PLAN_FILE).read_text())
    assert [i["kind"] for i in plan["queue"]] == ["kind_testkind"]
    assert "Test kind: 5 call sites, 5 findings" in got.output

    # the next scan: the answer is stored per item, nothing is asked or paid again
    got = _scan(root, out, "--budget", "5")
    assert got.exit_code == 0, got.output
    assert len(agent.prompts) == 1
    assert json.loads((out / budget.PLAN_FILE).read_text())["items"] == 0


def test_the_bundle_carries_kind_findings_and_the_inventory_section_and_mcp_answers(tmp_path, monkeypatch):
    root = repo(tmp_path / "r")
    out = tmp_path / "out"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: Answers())
    (root / "codecop.toml").write_text("[review]\nenabled = false\n")
    assert _scan(root, out, "--budget", "5").exit_code == 0
    bundle, events = client.build_bundle(out)
    assert bundle["kind"] == "scan" and bundle["status"] == "completed" and bundle["engine"] == ""
    assert bundle["inventory"]["kinds"]["testkind"]["summary"]["sites"] == 5
    assert {f["kind"] for f in bundle["findings"]["findings"]} == {"testkind"} and bundle["findings"]["kinds"]["testkind"]["findings"] == 5

    st = agentfacts.Stage(out, root)
    listed = agentfacts.call(st, "findings", {"kind": "testkind"})
    assert "TK-001" in listed and kinds.harm_words("testkind", "correctness") in listed and "testkind 5" in listed
    one = agentfacts.call(st, "statement", {"at": "app/views.py:26"})      # by place, as an agent reads the code
    assert "[testkind]" in one and "Sameness: same output held" in one and "time: 30 -> 10 ms" in one
    assert "Fix:" in one and "+ fast claim()" in one
    by_id = agentfacts.call(st, "statement", {"at": "TK-001"})
    assert "State: Fixed" in by_id
    assert "[testkind]" not in agentfacts.call(st, "priorities", {})


@pytest.mark.parametrize("parts,spec,runs,never", [
    # `--parts` (scanparts.py): the contract the console's settings, the job document and the runner's argv end in
    ("database", "database", {"query", "transaction", "dbshape", "dbconn", "resultset"}, {"regex", "calls", "loop"}),
    ("code", "code", {"regex", "calls", "loop", "setup"}, {"query", "transaction", "dbshape", "dbconn", "rls", "resultset"}),
    ("database,code", "both", {"query", "regex", "transaction", "calls"}, set()),
    (None, None, {"query", "regex"}, {"ui"}),      # the default parts: frontend is opt-in
    ("frontend", "frontend", set(), {"query", "regex", "calls"}),
])
def test_parts_pick_their_kinds_and_hunt_passes(monkeypatch, parts, spec, runs, never):
    from codecop import huntscope, scanparts
    assert not [k.name for k in kinds.all_kinds() if k.name not in scanparts.KIND_PART]      # every kind has a part
    assert scanparts.parse(spec) == (scanparts.parse(parts) if parts else None)
    chosen = scanparts.kinds_of(kinds.selection(), scanparts.parse(parts))
    assert runs <= set(chosen) and not never & set(chosen)
    monkeypatch.setenv(scanparts.ENV, "")      # restored after the test, whatever activate() set
    scanparts.activate(scanparts.parse(parts))
    on = scanparts.parse(parts) or scanparts.PARTS
    assert huntscope.wanted(None, "hunt") == ("database" in on) and huntscope.wanted(None, "general") == ("code" in on)
    # money: each step's spend is the part's that asked it; the review serves both
    assert scanparts.spend({"rank": 1, "hunt": 0.5, "kind_regex": 2, "prove_general": 1, "finder_ask": 0.5, "review": 0.25}) == \
        {"database": 1.5, "code": 3.5, "frontend": 0.0, "shared": 0.25}
    assert scanparts.spend({"kind_ui": 1, "ui_render_profile": 0.5})["frontend"] == 1.5
    scanparts.activate(None)


@pytest.mark.parametrize("kind,sized_by,state", [
    ("resultset", {"source": "default", "question": "Q-1", "about": "table:t"}, "not_judged"),   # a size nobody stated
    ("resultset", {"source": "note"}, "fixed"),
    ("resultset", {"source": "profile"}, "fixed"),
    ("loop", {"source": "default"}, "not_judged"),     # an assumed payload size is never a win by itself
    ("loop", {"source": "code"}, "fixed"),
    ("regex", {"source": "default", "question": "Q-2"}, "not_judged"),
    ("regex", {"source": "code"}, "fixed"),
])
def test_a_win_measured_at_an_assumed_row_count_is_not_a_win(kind, sized_by, state):
    from codecop import winrules
    f = {"kind": kind, "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {"saved_bytes": 9e7}},
         "proof": {"sized_by": sized_by}}
    winrules.apply_kinds([f])
    assert f["outcome"]["state"] == state
    assert (f["outcome"]["reason"] == "needs_production_fact") == (state == "not_judged")
    from codecop import fixgroups       # shown as a possible fix, never counted as proven
    assert (fixgroups.proof_state(f) == "possible") == (state == "not_judged")


@pytest.mark.parametrize("evidence,proof", [
    ({"verified": True, "worth": {"saved_per_item_ms": 0.12}}, "possible"),     # same rows per item, item count unknown
    ({"worth": {"saved_per_item_ms": 0.12}}, "not_judged"),                     # not shown the same
    ({"verified": True, "worth": {"saved_per_item_ms": 0}}, "not_judged"),       # saves nothing
])
def test_a_loop_batch_sized_by_assumption_is_a_possible_fix_never_proven(evidence, proof):
    from codecop import fixgroups
    f = {"outcome": {"state": "not_judged", "reason": "loop_sized_by_assumption", "evidence": evidence}}
    assert fixgroups.proof_state(f) == proof


@pytest.mark.parametrize("calls,state,reason", [
    # one client per call: 1.3 ms without the simulated round trip is too small to matter, whatever it is at the round trip
    ({"scenario": "client_per_call", "gate": {"per_item": False}, "per_call": {"saved_ms": 44.0, "rtt_ms": 20, "loopback_before": 3.8, "loopback_after": 2.5}},
     "nothing_to_gain", "negligible_gain"),
    ({"scenario": "client_per_call", "gate": {"per_item": True}, "per_call": {"saved_ms": 44.0, "loopback_before": 3.8, "loopback_after": 2.5}},
     "fixed", "verified"),
    ({"scenario": "client_per_call", "gate": {"per_item": False}, "per_call": {"saved_ms": 60.0, "loopback_before": 30.0, "loopback_after": 2.5}},
     "fixed", "verified"),
    ({"scenario": "client_per_call", "gate": {"per_item": False}, "per_call": {"saved_ms": 9.0}}, "fixed", "verified"),     # a pool or a build: no loopback runs
    ({"scenario": "no_timeout", "own_limit_s": 300}, "not_judged", "calls.own_limit_flag_only"),
    ({"scenario": "no_timeout"}, "not_judged", "calls.no_timeout_flag_only"),       # a guard with no measured loss, whatever the runtime
    ({"scenario": "blocking_in_async", "duration": "stated"}, "not_judged", "good_practice"),  # right at any duration, measured at an assumed one
])
def test_a_calls_win_too_small_to_matter_or_only_a_guard_is_not_a_win(calls, state, reason):
    from codecop import winrules
    f = {"kind": "calls", "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox"}, "calls": calls}
    winrules.apply_kinds([f])
    assert (f["outcome"]["state"], f["outcome"]["reason"]) == (state, reason)


@pytest.mark.parametrize("loop,reason", [
    ({"family": "db"}, "good_practice"),                    # no stand-in, not replayed: right at any load
    ({"families": ["db", "hash"]}, "good_practice"),
    ({"family": "file"}, "loop.blocking_flag_only"),        # file and tree work stay flags
    ({"families": ["db", "file"]}, "loop.blocking_flag_only"),
])
def test_a_stored_event_loop_flag_with_no_stand_in_is_good_practice(loop, reason):
    from codecop import winrules
    f = {"kind": "loop", "outcome": {"state": "not_judged", "reason": "loop.blocking_flag_only", "from": "claimed"}, "loop": loop}
    winrules.apply_kinds([f])
    assert (f["outcome"]["state"], f["outcome"]["reason"]) == ("not_judged", reason)


def test_statements_in_series_are_good_practice_never_fixed():
    # counted from the code, never run: the loopback sandbox shows no time saved, so never a measured win
    from codecop import precision, shapes
    o = shapes.outcome({"rule": "series", "statements": 11, "in_series": 3, "request_ms": 20.0, "saved_ms_estimate": 160.0}, None)
    assert (o["state"], o["reason"]) == ("not_judged", "good_practice") and precision.is_good_practice(o)
    assert o["evidence"]["round_trips"] == [11, 3]


@pytest.mark.parametrize("answers,state,reason", [
    ({}, "fixed", "verified"),                                              # every answer clear
    ({"use": "changes_behaviour", "value": "unknown"}, "nothing_to_gain", "review_not_a_finding"),
    ({"use": "changes_behaviour"}, "blocked", "review_fix_not_proven"),      # a problem worth it: its fix is blocked, never hidden
    # a correctness harm the sandbox showed without the fix: a fix that changes behaviour leaves the problem standing
    ({"use": "changes_behaviour", "harm": "correctness"}, "blocked", "review_fix_not_proven"),
    ({"input": "not_reachable", "harm": "correctness"}, "nothing_to_gain", "review_not_a_finding"),
    # ... but a protection the code already has is judged before the fix
    ({"use": "changes_behaviour", "exists": "yes", "harm": "correctness"}, "nothing_to_gain", "review_not_a_finding"),
    ({"use": "changes_behaviour", "value": "negligible", "harm": "correctness"}, "blocked", "review_fix_not_proven"),
    ({"value": "negligible", "harm": "correctness"}, "fixed", "verified"),     # negligible weighs a speed saving, not a wrong state
    ({"exists": "yes"}, "nothing_to_gain", "review_not_a_finding"),
    ({"input": "not_reachable"}, "nothing_to_gain", "review_not_a_finding"),
    ({"runs": "client_code"}, "nothing_to_gain", "review_not_a_finding"),
    ({"runs": "vendored", "value": "yes"}, "nothing_to_gain", "review_not_a_finding"),
    ({"runs": "startup_or_migration"}, "fixed", "verified"),                # where it runs alone does not decide
    ({"variants": "yes"}, "blocked", "review_fix_not_proven"),
    ({"variants": "yes", "value": "negligible"}, "nothing_to_gain", "negligible_gain"),     # worth nothing before the fix
    ({"start": "trade_off", "variants": "yes", "value": "negligible"}, "nothing_to_gain", "negligible_gain"),
    ({"deliberate": "yes"}, "fixed", "verified"),                           # reported on the finding, no veto ...
    ({"deliberate": "yes", "stated": True}, "blocked", "review_fix_not_proven"),    # ... unless the code states the reason
    ({"value": "negligible"}, "nothing_to_gain", "negligible_gain"),
    ({"input": "unknown"}, "not_judged", "needs_production_fact"),
    ({"input": "unknown", "value": "negligible"}, "nothing_to_gain", "negligible_gain"),
    ({"value": "yes", "cite": {"value": "no/such/file.py:3"}}, "not_judged", "measured_not_reviewed"),  # an answer without evidence
    (None, "not_judged", "measured_not_reviewed"),                          # no agent, or the budget ran out
    # the gate (showgate.py): a measured problem with no working fix is shown only once reviewed, on whether it is real
    ({"start": "blocked", "use": "changes_behaviour"}, "blocked", "no_gain_measured"),
    ({"start": "blocked", "input": "not_reachable"}, "nothing_to_gain", "review_not_a_finding"),
    ({"start": "blocked", "no_review": True}, "not_judged", "measured_not_reviewed"),
    # ... and only with a form that returns the same rows reading less (the eighth question, asked of problems only)
    ({"start": "blocked", "cheaper": "none"}, "nothing_to_gain", "no_cheaper_same_output"),
    ({"start": "blocked", "cheaper": "none", "value": "negligible"}, "nothing_to_gain", "no_cheaper_same_output"),
    ({"start": "blocked", "cheaper": "yes"}, "blocked", "no_gain_measured"),
    # "a key already serves it" against a read of every granule: the read stands only where the sandbox could show pruning
    ({"start": "blocked", "exists": "yes", "ev": {"read_share": {"granules_total": 8, "share": 1.0, "parts_total": 8}}},
     "nothing_to_gain", "review_not_a_finding"),
    ({"start": "blocked", "exists": "yes", "ev": {"read_share": {"granules_total": 32, "share": 1.0, "parts_total": 4}}},
     "blocked", "no_gain_measured"),
    # a fix whose output differs (a capped count) is never a finding: not when the review's note says so with no line, not
    # unreviewed ("Measured, not reviewed yet" needs a same-output check that passed), not when the review clears it
    ({"start": "capped", "use": "changes_behaviour", "value": "unknown", "cite": {"use": "-", "value": "-"}}, "nothing_to_gain", "review_not_a_finding"),
    ({"start": "capped", "no_review": True}, "nothing_to_gain", "review_not_a_finding"),
    ({"start": "capped", "value": "negligible"}, "nothing_to_gain", "review_not_a_finding"),
])
def test_a_measured_fix_is_proven_only_after_the_review_of_its_code(tmp_path, answers, state, reason):
    from codecop import fixgroups, sceptic
    (tmp_path / "app.py").write_text("x = 1\n" * 5)
    start = {"blocked": ("blocked", "no_gain_measured"), "trade_off": ("blocked", "insert_cost_near_limit"),
             "capped": ("blocked", "dbshape.count_capped_tradeoff")}.get((answers or {}).get("start"), ("fixed", "verified"))
    f = {"kind": "calls", "id": "c1", "finding": "C-001", "status": "verified", "site": {"file": "app.py", "line": 2},
         "outcome": {"state": start[0], "reason": start[1], "from": "sandbox", "evidence": dict((answers or {}).get("ev") or {})},
         **({"harm": answers["harm"]} if answers and answers.get("harm") else {}),
         **({"proof": {"sameness": {"check": "same_rows", "held": False}}} if (answers or {}).get("start") == "capped" else {})}
    clear = {"input": "reachable", "use": "same", "exists": "no", "runs": "server_request", "deliberate": "no", "variants": "none",
             "value": "yes"}
    review = None
    if answers is not None:
        cite = answers.get("cite") or {}
        asked = {**clear, **({"cheaper": answers["cheaper"]} if "cheaper" in answers else {})}
        raw = {q: {"answer": answers.get(q, a), "note": "", "evidence": cite.get(q, "app.py:2")} for q, a in asked.items()}
        review = None if answers.get("no_review") else {"answers": sceptic.checked(
            tmp_path, {**raw, "stated": answers.get("stated", False)}, sceptic.PROBLEM_QUESTIONS if "cheaper" in answers else sceptic.QUESTIONS)}
    got = sceptic.outcome_for(f, review)
    f["outcome"] = got or f["outcome"]
    assert (f["outcome"]["state"], f["outcome"]["reason"]) == (state, reason)
    assert (fixgroups.proof_state(f) == "proven") == (state == "fixed")


@pytest.mark.parametrize("confirm,adversarial,proof,verdict", [
    (("yes", "yes"), ("yes", "yes"), None, "likely"),
    (("yes", "yes"), ("no", "yes"), None, "rejected"),                 # the sceptic found what stops it
    (("yes", "negligible"), ("yes", "yes"), None, "negligible"),
    (("yes", "yes"), None, None, "not_reviewed"),                       # one review is never enough
    (("yes", "yes"), ("yes", "yes", "no/such.py:3"), None, "not_reviewed"),     # an answer without a line that exists
    (("yes", "yes"), ("yes", "yes"), "proven", None),                   # measured: its own path, never the tier
    (("yes", "yes"), ("yes", "yes"), "could_not_build", "likely"),
])
def test_a_lead_no_sandbox_measured_is_likely_only_when_both_reviews_say_real_and_worth_doing(tmp_path, confirm, adversarial, proof, verdict):
    from codecop import kinds, likely
    (tmp_path / "app.py").write_text("x = 1\n" * 5)
    lead = {"id": "G1", "pass": "general", "act_at": "app.py:2", "trigger": "two calls", "outcome": {"state": "not_judged"},
            **({"proof": {"verdict": proof}} if proof else {})}
    assert (likely.eligible(lead) == "") == (verdict is not None)
    ans = [likely.checked(tmp_path, {"real": r[0], "worth": r[1], "likelihood": "common", "reason": "", "evidence": r[2] if len(r) > 2 else "app.py:2"})
           if r else None for r in (confirm, adversarial)]
    if verdict:
        assert likely.verdict(*ans) == verdict
    bug = {"kind": "transaction", "harm": "correctness", "outcome": {"state": "fixed", "reason": "verified", "evidence": {}}}
    assert kinds.is_bug(bug)
    bug["outcome"]["evidence"]["likelihood"] = {"value": "rare"}       # a race the review calls rare: labelled, not a top finding
    assert not kinds.is_bug(bug)


@pytest.mark.parametrize("item,facts,state,reason", [
    # a race in code that runs once (ctxgate.py): set aside on the line that says so; a role with no line moves nothing
    ("race", {"files": {"seed.py": {"role": {"value": "seed", "at": "seed.py:1"}}}}, "nothing_to_gain", "context.runs_once"),
    ("race", {"files": {"seed.py": {"role": {"value": "seed", "at": None}}}}, "fixed", "verified"),
    # measured past an entry point's text cap: too small below the size it matters from, else a fix for the review
    ("text", {"entries": {"POST /x": {"text_cap": {"value": 500, "at": "api.py:4"}}}}, "nothing_to_gain", "context.size_capped"),
    ("text", {"entries": {"POST /x": {"text_cap": {"value": 5000, "at": "api.py:4"}}}}, "fixed", "verified"),
    ("text", {"entries": {"POST /x": {"text_cap": {"value": None, "at": "api.py:4"}}}}, "not_judged", "needs_production_fact"),
    ("text", {"files": {"re.py": {"role": {"value": "client", "at": "re.py:1"}}}}, "nothing_to_gain", "context.runs_in_client"),
    # a tenancy rule: set aside only when row-level security scopes every one of its tables
    ("tenancy", {"tables": {"a": {"rls": {"value": {"enabled": True, "policies": ["p"]}, "at": "m.py:9"}},
                            "b": {"rls": {"value": {"enabled": True, "policies": ["p"]}, "at": "m.py:9"}}}}, "nothing_to_gain", "context.rls_scoped"),
    ("tenancy", {"tables": {"a": {"rls": {"value": {"enabled": True, "policies": ["p"]}, "at": "m.py:9"}}}}, "not_judged", "dbshape.tenancy_rule_proposed"),
    # ... the membership table (a unique key of the tenancy column and a user column) aside
    ("tenancy", {"tables": {"a": {"rls": {"value": {"enabled": True, "policies": ["p"]}, "at": "m.py:9"}},
                            "b": {"uniques": {"keys": [{"columns": ["tenant_id", "user_id"], "where": "", "at": "m.py:3"}]}}}},
     "nothing_to_gain", "context.rls_scoped"),
])
def test_a_context_fact_moves_an_item_only_with_its_line(item, facts, state, reason):
    from codecop import ctxgate
    f = {"race": {"kind": "transaction", "harm": "correctness", "site": {"file": "seed.py", "line": 3},
                  "outcome": {"state": "fixed", "reason": "verified", "evidence": {}}},
         "text": {"kind": "regex", "site": {"file": "re.py", "line": 3},
                  "outcome": {"state": "not_judged", "reason": "needs_production_fact", "evidence": {
                      "about": "entry:POST /x", "at_chars": 32768, "verified": True, "assumed": True, "matters_from": {"chars": 600}}}},
         "tenancy": {"kind": "dbshape", "outcome": {"state": "not_judged", "reason": "dbshape.tenancy_rule_proposed", "evidence": {
             "proposal": {"tables": ["a", "b"], "column": "tenant_id", "breaks": []}}}}}[item]
    got = ctxgate.check(f, facts, {})
    o = got[0] if got else f["outcome"]
    assert (o["state"], o["reason"]) == (state, reason)
    assert not got or ":" in str(o["evidence"]["context"]["at"])


@pytest.mark.parametrize("measured", [
    None,                                                                           # no verifier took the lead
    {"state": "not_judged", "reason": "transaction.not_run"},                       # taken, never run (the schedule limit)
])
def test_a_hunt_lead_without_a_measurement_is_never_fixed_nor_a_correctness_bug(tmp_path, measured):
    from codecop import hunt
    from codecop.kinds import get, pipeline
    (tmp_path / "app.py").write_text("x = 1\n" * 30)
    lead = {"id": "H1", "vertical": "read_modify_write", "scenario": "read_modify_write", "title": "balance lost update",
            "read_at": "app.py:3", "write_at": "app.py:9", "why": "read, then written back", "matters": "worth_doing", "confidence": "high"}
    hunt.from_file(tmp_path, tmp_path, _write(tmp_path / "leads.json", {"leads": [lead]}), hunt.SETTINGS)
    ctx = pipeline.context(tmp_path, tmp_path, "transaction", inventory={"call_sites": []})
    assert hunt.candidates(get("transaction"), ctx, []) == []          # no statement at the cited lines: nothing to measure
    if measured:                    # as if a verifier had taken it and could not run it
        doc = hunt.load(tmp_path)
        doc["leads"][0]["taken"] = {"kind": "transaction", "candidate": "t1", "scenario": "read_modify_write", "from": "hunt"}
        hunt.save(tmp_path, doc)
        pipeline.save(tmp_path, "transaction", {"findings": [{"kind": "transaction", "id": "t1", "harm": "correctness", "hunt": "H1",
                                                               "outcome": {**measured, "evidence": {}}}]})
    got = hunt.view(tmp_path)["leads"][0]["outcome"]
    assert got["state"] == "not_judged"
    data = pipeline.merge({"findings": []}, tmp_path, ["transaction"])
    assert all((f.get("outcome") or {}).get("state") != "fixed" for f in data["findings"])
    assert (data.get("kinds") or {}).get("transaction", {}).get("bugs", 0) == 0


@pytest.mark.parametrize("review,gates_pass,touch,state,reason", [
    ("FAITHFUL", True, None, "fixed", "verified"),                         # all three: the measurement, the gates, the review
    (None, True, None, "not_judged", "measured_not_reviewed"),             # no reviewer: measured, not reviewed yet
    ("UNFAITHFUL", True, None, "not_judged", "transaction.claimed"),       # the review said no: proposed, not measured
    ("UNSURE", True, None, "not_judged", "transaction.claimed"),
    ("FAITHFUL", False, None, "not_judged", "transaction.claimed"),        # a gate failed: the review's yes does not count
    # a stored proof is reused only while nothing it depends on changed: a cited file or a migration of its table
    # changed (or one added) and the verdict is gone, the lead proposed again; an unrelated file changed and it stays
    ("FAITHFUL", True, "app.py", "not_judged", None),
    ("FAITHFUL", True, "migrations/001.sql", "not_judged", None),
    ("FAITHFUL", True, "migrations/002.sql", "not_judged", None),
    ("FAITHFUL", True, "README.md", "fixed", "verified"),
    # the concurrent end state is the one the other serial order gives (B before A): legal, never a bug
    ("FAITHFUL", True, "other order", "nothing_to_gain", "transaction.not_reproduced"),
])
def test_a_replica_proof_without_the_reviewers_yes_is_never_fixed_nor_a_correctness_bug(tmp_path, review, gates_pass, touch, state, reason):
    from codecop import hunt, proofdeps, prover
    from codecop.kinds.transaction import replica
    (tmp_path / "app.py").write_text("x = 1\n" * 30)
    (tmp_path / "README.md").write_text("notes\n")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.sql").write_text("CREATE TABLE accounts (id int, balance int);\n")
    inv = {"repo": {"root": str(tmp_path), "commit": "c1"}, "tables": [{"name": "accounts", "defined_at": ["migrations/001.sql:1"]}]}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    lead = {"id": "H1", "vertical": "read_modify_write", "scenario": "none", "title": "balance lost update", "read_at": "app.py:3",
            "write_at": "app.py:9", "why": "read, then written back", "matters": "worth_doing", "confidence": "high", "tables": ["accounts"]}
    hunt.from_file(tmp_path, tmp_path, _write(tmp_path / "leads.json", {"leads": [lead]}), hunt.SETTINGS)
    ld = hunt.load(tmp_path)["leads"][0]
    # the gates are checked again on a stored replica: a failing one has a statement with no cite
    before = "SELECT 1;" if gates_pass else "UPDATE accounts SET balance = 0;"
    answer = {"engine": "postgres", "mode": "concurrent", "sessions": 2, "files": {"before": before}, "notes": "", "fix": "lock"}
    spec = replica.spec_of(answer, hunt.SETTINGS)
    serial = {"state": "n=2", "outcomes": {"ok": 2}, "attempts": 2}
    measured = {"mode": "concurrent", "runs": {"serial_before": serial, "serial_after": serial, "concurrent_before": [{**serial, "state": "n=1"}] * 3,
                                               "concurrent_after": [serial] * 3},
                "verdict": {"bug_shown": True, "fixed": True, "same_serial": True, "proven": True}}
    legal = {"n=2", "n=1"} if touch == "other order" else {"n=2"}
    measured["runs"]["orders"] = {"compared": len(legal), "total": 2, "sampled": False, "legal": sorted(legal)}
    measured["verdict"] = replica.concurrent_verdict(legal, "n=2", "n=2", ["n=1"] * 3, ["n=2"] * 3)
    touch = None if touch == "other order" else touch
    rec = {"answer": answer, "spec": spec, "gates": {"passed": gates_pass, "problems": [] if gates_pass else ["a key dropped"]}, "measured": measured}
    if review:
        rec["review"] = {"verdict": review, "differences": [], "caveats": [], "hash": prover.replica_hash(answer, spec)}
    rec = prover.prove_one(ld, tmp_path, {}, None, prover.Purse(1.0, 1.0), None, hunt.SETTINGS, rec, review_runner=None)
    rec["deps"] = proofdeps.proof(tmp_path, inv, ld, rec, prover.extra_of(hunt.SETTINGS, None))
    prover.save(tmp_path, {"leads": {prover.key_of(ld, ""): rec}})
    if touch:
        (tmp_path / touch).write_text((tmp_path / touch).read_text() + "-- changed\n" if (tmp_path / touch).exists() else
                                      "CREATE UNIQUE INDEX ON accounts (id);\n")
    prover.attach(tmp_path)
    f = next((f for f in pipeline.load(tmp_path, "transaction")["findings"] if f.get("hunt") == "H1"), None)
    assert ((f or {}).get("outcome", {}).get("state", "not_judged"), (f or {}).get("outcome", {}).get("reason")) == (state, reason)
    # the leads list never says fixed before the report's seven-question review of the measured fix
    assert hunt.view(tmp_path)["leads"][0]["outcome"]["state"] == ("not_judged" if state == "fixed" else state)
    data = pipeline.merge({"findings": []}, tmp_path, ["transaction"])
    assert (data.get("kinds") or {}).get("transaction", {}).get("bugs", 0) == (1 if state == "fixed" else 0)


@pytest.mark.parametrize("review,pinned,state,reason", [
    ("FAITHFUL", "", "fixed", "verified"),                              # measured, same output on every control, the reviewer's yes
    (None, "", "not_judged", "measured_not_reviewed"),                  # no reviewer: never proven
    ("UNFAITHFUL", "", "not_judged", "transaction.claimed"),            # the reviewer's no: proposed, not measured
    ("FAITHFUL", "tests/test_app.py:2", "not_judged", "transaction.test_pins_it"),  # a test pins it: a question for the owner
    # the intended output cites no line of the repository: the prover's own invention, a question for the owner
    ("FAITHFUL", "no intent", "not_judged", "transaction.intent_not_stated"),
])
def test_a_general_proof_without_the_reviewers_yes_is_never_fixed_nor_a_correctness_bug(tmp_path, review, pinned, state, reason):
    from codecop import generalhunt, generalprove, hunt
    (tmp_path / "app.py").write_text("x = 1\n" * 30)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("x = 1\n" * 5)
    lead = {"id": "G1", "vertical": "logic", "title": "a paid booking cancelled on a timeout", "function_at": "app.py:3", "act_at": "app.py:9",
            "why": "the except writes cancelled", "matters": "worth_doing", "confidence": "high"}
    generalhunt.from_file(tmp_path, tmp_path, _write(tmp_path / "leads.json", {"leads": [lead]}))
    ld = hunt.load(tmp_path)["leads"][0]
    intent = "none" if pinned == "no intent" else "app.py:5"
    pinned = "" if pinned == "no intent" else pinned
    answer = {"route": "stubbed_io", "file": "app.py", "names": ["f"], "pinned_by_test": pinned, "notes": "",
              "cases": [{"case": "1", "expected": "2", "intent": intent}, {"case": "3", "control": True}]}
    v = {"trigger_cases": 1, "control_cases": 2, "wrong_before": 1, "wrong_after": 0, "controls_changed": 0, "too_long": 0,
         "bug_shown": True, "fixed": True, "same": True, "proven": True}
    rec = {"answer": answer, "gates": {"passed": True, "problems": []}, "measured": {"ok": True, "rows": [], "verdict": v}}
    if review:
        rec["review"] = {"verdict": review, "differences": [], "caveats": [], "pinned_by_test": "", "hash": generalprove.spec_hash(answer)}
    rec = generalprove.prove_one(ld, tmp_path, tmp_path, None, None, generalhunt.settings_of(None), rec, review_runner=None)
    generalprove.save(tmp_path, {"leads": {generalprove.key_of(ld): rec}})
    generalprove.attach(tmp_path)
    f = next(f for f in pipeline.load(tmp_path, "transaction")["findings"] if f.get("hunt") == "G1")
    assert (f["outcome"]["state"], f["outcome"]["reason"]) == (state, reason)
    assert hunt.view(tmp_path)["leads"][0]["outcome"]["state"] == ("not_judged" if state == "fixed" else state)
    data = pipeline.merge({"findings": []}, tmp_path, ["transaction"])
    assert (data.get("kinds") or {}).get("transaction", {}).get("bugs", 0) == (1 if state == "fixed" else 0)


def _write(p, doc):
    p.write_text(json.dumps(doc))
    return p


def test_migration_verdict_rests_on_the_wait_the_size_and_the_same_schema_check():
    """The migration kind's verdict rules as rows: the wait decides, the table's real size says whether it is a problem
    now, a schema check that did not hold (or could not be read) is never a win, a table of the same file is set aside."""
    from codecop.kinds.migration import judge, lab, plan_files, settings_of, sources

    st = settings_of(None)
    ok = {"available": True, "ran": True, "held": True, "needs_no_tx": True, "tool_known": True}

    def pts(big, safe_big=5.0):
        return [{"rows": 250_000, "written": [big / 4] * 3, "safe": [5.0] * 3},
                {"rows": 1_000_000, "written": [big] * 3, "safe": [safe_big] * 3 if safe_big is not None else []}]

    known = {"rows": 1_000_000, "known": True, "from": "real catalog"}
    rows = [    # points, the table's size, the safe form -> state, reason
        (pts(1500), known, ok, "fixed", "verified"),
        (pts(400), known, ok, "nothing_to_gain", "migration.small_table"),
        (pts(1500), None, ok, "not_judged", "migration.size_not_known"),
        (pts(400), None, ok, "not_judged", "migration.size_not_known"),
        (pts(400), {"rows": 50_000_000, "known": True}, ok, "not_judged", "migration.larger_than_measured"),
        (pts(1500), known, {**ok, "held": False}, "blocked", "fix_results_differ"),
        (pts(1500), known, {**ok, "held": None}, "blocked", "migration.schema_not_compared"),
        (pts(1500, None), known, {**ok, "ran": False}, "blocked", "migration.safe_form_failed"),
        (pts(1500), known, {**ok, "available": False}, "blocked", "migration.no_safe_form"),
        (pts(1500, 1400.0), known, ok, "blocked", "no_gain_measured"),
        (pts(1500), known, {**ok, "tool_known": False}, "blocked", "migration.tool_unknown"),
        (pts(1500), known, {**ok, "tool_known": False, "needs_no_tx": False}, "fixed", "verified"),
    ]
    for points, size, safe, state, reason in rows:
        mf = judge.estimate("t", points, st["blocked_threshold_ms"], size)
        v = judge.verdict(points, mf, size, safe, st)
        assert (v["state"], v["reason"]) == (state, reason), (points[-1], size, safe)
    mf = judge.estimate("t", pts(400), 1000, None)
    assert mf["state"] == "estimate" and 2_000_000 <= mf["rows"] <= 3_000_000 and mf["points"][-1] == [1_000_000, 400.0]
    flat = [{"rows": 250_000, "written": [12.0], "safe": []}, {"rows": 1_000_000, "written": [13.0], "safe": []}]
    assert judge.verdict(flat, judge.estimate("t", flat, 1000, known), known, ok, st)["reason"] == "migration.wait_stays_short"

    cat = {"lines": ["column|t|1|id|bigint|true|||", "index|t|t_pkey|CREATE UNIQUE INDEX t_pkey ON t (id)|true|true|true"], "invalid": 0}
    for a, b, held in ((cat, dict(cat), True), (cat, {**cat, "lines": cat["lines"][:1]}, False), (cat, {**cat, "invalid": 1}, False),
                       (cat, {"lines": [], "invalid": 0}, None), ({"lines": [], "invalid": 0}, {"lines": [], "invalid": 0}, None),
                       (cat, {"lines": None, "invalid": None, "error": "could not connect"}, None), (cat, None, None)):
        assert lab.same_schema(a, b)["held"] is held, (a, b)

    def one(sql):
        f = sources.MigrationFile(path="migrations/2.sql", order=(), statements=[sources.Statement(n, s) for n, s in sources.split_sql(sql)])
        return plan_files([sources.MigrationSet(root="migrations", files=[f])], {f.path}, st)

    plans, aside = one("CREATE TABLE audit (id bigint); CREATE INDEX audit_i ON audit (id); CREATE INDEX orders_i ON orders (id);")
    assert list(plans[0]["tables"]) == ["orders"] and aside == {"the table is created in the same migration": 1}
    assert one("ALTER TABLE orders ADD COLUMN at timestamptz NOT NULL DEFAULT now(); CREATE INDEX CONCURRENTLY i ON orders (at);")[0] == []


def test_a_shared_kind_finding_is_listed_by_exactly_one_engine_with_one_id(tmp_path):
    """A kind run once for a multi-engine scan (sharedkinds.py): every finding is in exactly one engine's findings.json
    (the engine it names when that engine ran, else the owner), with the same id it has in the stage file's order."""
    from codecop import sharedkinds
    from codecop.kinds import pipeline
    found = [{"kind": "transaction", "id": "t1", "engine": "postgres", "harm": "correctness", "outcome": {"state": "not_judged", "reason": "transaction.claimed", "evidence": {}}},
             {"kind": "transaction", "id": "t2", "engine": "python", "harm": "correctness", "outcome": {"state": "not_judged", "reason": "transaction.claimed", "evidence": {}}},
             {"kind": "transaction", "id": "t3", "harm": "speed", "outcome": {"state": "not_judged", "reason": "transaction.claimed", "evidence": {}}}]
    names = ["clickhouse", "postgres", "sqlite"]
    for n in names:
        pipeline.save(tmp_path / n, "transaction", {"findings": found})
    sharedkinds.stamp(tmp_path / "clickhouse", "clickhouse", names)
    for n in names[1:]:
        pipeline.save(tmp_path / n, "transaction", pipeline.load(tmp_path / "clickhouse", "transaction"))
    listed = {n: {f["id"]: f["finding"] for f in pipeline.merge({"engine": n, "findings": []}, tmp_path / n, ["transaction"])["findings"]}
              for n in names}
    assert listed == {"clickhouse": {"t2": "T-002", "t3": "T-003"}, "postgres": {"t1": "T-001"}, "sqlite": {}}


# likely issues, not yet measured (notmeasured.py): a verdict rule. Only what nothing measured is listed; a measured item,
# a fix, a ranked statement nobody called a problem and a proposed rule to confirm never are
@pytest.mark.parametrize("finding, listed", [
    ({"kind": "dbshape", "outcome": {"state": "not_judged", "reason": "dbshape.keyset_flag_only", "from": "claimed"}}, True),
    ({"kind": "query", "causes": ["full scan"], "outcome": {"state": "not_judged", "reason": "bench_not_run", "from": "run"}}, True),
    ({"kind": "query", "outcome": {"state": "not_judged", "reason": "bench_not_run", "from": "run"}}, False),
    ({"kind": "query", "causes": ["x"], "scan": {"rows": 1}, "outcome": {"state": "blocked", "reason": "no_gain_measured"}}, False),
    ({"kind": "query", "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox"}}, False),
    ({"kind": "query", "outcome": {"state": "not_judged", "reason": "measured_not_reviewed", "from": "run"}}, False),
    ({"kind": "dbshape", "outcome": {"state": "not_judged", "reason": "dbshape.tenancy_rule_proposed", "from": "claimed"}}, False),
])
def test_not_measured_lists_only_what_nothing_measured(finding, listed):
    from codecop import notmeasured
    doc = notmeasured.build({"findings": [{"finding": "X-1", "site": {"file": "a.py", "line": 1}, **finding}]})
    assert (doc["count"] == 1) is listed


def test_dynamic_table_is_not_evidence_of_a_different_statement():
    from codecop import ctxgate
    f = {"id": "s", "kind": "query", "outcome": {"state": "fixed"},
         "baseline_sql": "SELECT id FROM orders"}
    source = {"tables": ["«self.table»"], "file": "data.py", "line": 10}
    assert ctxgate.check(f, {}, {"s": source}) is None
    source["tables"].append("shop.customers")
    outcome, check = ctxgate.check(f, {}, {"s": source})
    assert check == "statement" and outcome["reason"] == "context.other_statement"
    assert outcome["evidence"]["context"]["value"] == ["customers"]
