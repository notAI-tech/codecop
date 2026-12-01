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

def test_reasons_are_generic_or_prefixed_by_their_kind_and_belong_to_their_state():
    assert kinds.outcome("testkind", "fixed", "verified")["reason"] == "verified"
    assert kinds.outcome("testkind", "nothing_to_gain", "testkind.too_small")["state"] == "nothing_to_gain"
    with pytest.raises(kinds.ContractError):
        kinds.outcome("testkind", "fixed", "too_small")                  # a kind's own code needs its prefix
    with pytest.raises(kinds.ContractError):
        kinds.outcome("testkind", "fixed", "testkind.too_small")         # registered under nothing_to_gain
    with pytest.raises(kinds.ContractError):
        kinds.outcome("testkind", "blocked", "verified")                 # a generic code keeps its state
    with pytest.raises(kinds.ContractError):
        kinds.outcome("testkind", "broken", "verified")
    assert "blocked" not in " ".join(kinds.STATE_WORDS.values()).lower(), "the word is never shown"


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


def test_selection_only_skip_and_hidden_kinds():
    assert kinds.selection()[0] == "query" and "testkind" not in kinds.selection(), "the test kind is hidden: never on by default"
    assert kinds.selection("testkind") == ["testkind"]
    assert kinds.selection("query,testkind", "query") == ["testkind"]
    assert "query" not in kinds.selection(None, "query") and "testkind" not in kinds.selection(None, "query")
    with pytest.raises(kinds.ContractError):
        kinds.selection("nosuch")


def test_proof_measures_and_sameness_shapes():
    m = kinds.measure("lost_updates", "count", 1067, 0, of=1600)
    assert m["ratio"] == 0 and m["of"] == 1600 and kinds.ratio_words(m) == "to 0"
    t = kinds.measure("throughput", "ops/s", 19.0, 143.0, better="higher", spread_before=(18.8, 19.2), spread_after=(145, 141), runs=3)
    assert round(t["ratio"], 2) == 7.53 and t["spread"] == {"before": [18.8, 19.2], "after": [141.0, 145.0], "runs": 3}
    p = kinds.proof(source="sandbox", measures=[m, t], same=kinds.sameness("same_final_state", True, compared=3, differed=0, basis="balances"),
                    runtime={"engine": "postgres", "version": "17", "settings": {"fsync": "off"}}, schedule={"sessions": 16, "hot_rows": 2})
    assert p["schema_version"] == 1 and p["sameness"]["check"] == "same_final_state" and p["schedule"]["sessions"] == 16
    lines = kinds.proof_lines("transaction", p)
    assert any("1,067 -> 0 count of 1,600 to 0" in x for x in lines) and any("fsync off" in x for x in lines)
    with pytest.raises(kinds.ContractError):
        kinds.proof(source="guess", measures=[])
    with pytest.raises(kinds.ContractError):
        kinds.finding("testkind", id="x", title="t", site={}, outcome=kinds.outcome("testkind", "fixed", "verified"), harm="slow")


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

def test_discover_records_the_kind_sites_with_entry_points_and_loops_and_keeps_the_query_summary(tmp_path):
    from codecop.discover import discover
    root = repo(tmp_path)
    plain = discover(root)
    inv = discover(root, kinds=["testkind"])
    assert "testkind" not in (plain.get("kinds") or {}), "a hidden kind is never discovered unless named"
    sec = inv["kinds"]["testkind"]
    by = {s["symbol"]: s for s in sec["sites"]}
    assert set(by) == {"compute", "tiny", "merge", "claim", "orders"}
    assert by["orders"]["origins"][0]["kind"] == "http" and by["orders"]["role"] == "app"
    assert by["compute"]["loop_summary"]["kind"] == "per-item", "the loop of its caller, found by the query sites' trace"
    assert sec["summary"]["on_request_path"] == 5 and sec["summary"]["in_loop"] == 1
    # the query side is counted as before: kind sites are not query sites
    assert inv["call_sites"] == plain["call_sites"] and inv["entry_points"] == plain["entry_points"]
    assert inv["summary"]["origins"]["sites_with_origin"] == plain["summary"]["origins"]["sites_with_origin"]
    assert by["orders"]["id"] == discover(root, kinds=["testkind"])["kinds"]["testkind"]["sites"][-1]["id"], "stable ids"


# ---- the scan, end to end -----------------------------------------------------------------------------------------------

def _scan(root, out, *extra):
    return CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "testkind", *extra],
                              env={"COLUMNS": "200"})


def test_scan_only_the_test_kind_asks_once_under_the_budget_and_reuses_the_answer(tmp_path, monkeypatch):
    root = repo(tmp_path / "r")
    out = tmp_path / "out"
    agent = Answers()
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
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


def test_no_agent_leaves_the_question_not_asked_with_its_estimate(tmp_path, monkeypatch):
    root = repo(tmp_path / "r")
    out = tmp_path / "out"
    agent = Answers()
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
    got = _scan(root, out, "--no-agent")
    assert got.exit_code == 0, got.output
    assert agent.prompts == []
    found = {f["site"]["symbol"]: f for f in json.loads((out / "findings.json").read_text())["findings"]}
    assert found["orders"]["outcome"] == {"state": "not_judged", "reason": "not_asked", "from": "claimed", "evidence": {}}
    after = json.loads((out / budget.PLAN_FILE).read_text())["after"]
    assert after["not_asked"]["by_kind"]["kind_testkind"]["next_step"] == "ask_agent_about_testkind"


def test_the_bundle_carries_kind_findings_and_the_inventory_section_and_mcp_answers(tmp_path, monkeypatch):
    root = repo(tmp_path / "r")
    out = tmp_path / "out"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: Answers())
    assert _scan(root, out, "--budget", "5").exit_code == 0
    bundle, events = client.build_bundle(out)
    assert bundle["kind"] == "scan" and bundle["status"] == "completed" and bundle["engine"] == ""
    assert bundle["inventory"]["kinds"]["testkind"]["summary"]["sites"] == 5
    assert {f["kind"] for f in bundle["findings"]["findings"]} == {"testkind"} and bundle["findings"]["kinds"]["testkind"]["findings"] == 5

    st = agentfacts.Stage(out, root)
    listed = agentfacts.call(st, "findings", {"kind": "testkind"})
    assert "TK-001" in listed and "wrong results under concurrency" in listed and "testkind 5" in listed
    one = agentfacts.call(st, "statement", {"at": "app/views.py:26"})      # by place, as an agent reads the code
    assert "[testkind]" in one and "Sameness: same output held" in one and "time: 30 -> 10 ms" in one
    assert "Fix:" in one and "+ fast claim()" in one
    by_id = agentfacts.call(st, "statement", {"at": "TK-001"})
    assert "State: Fixed" in by_id
    assert "[testkind]" not in agentfacts.call(st, "priorities", {})
