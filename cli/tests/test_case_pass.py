"""The read-only model pass of a change: the text gate that decides whether it runs at all (a change with no list handler,
request builder or filter type costs nothing), its caps."""

from __future__ import annotations

from codecop.proofs import again as AG


def test_the_filter_gate_needs_a_list_handler_a_request_builder_or_a_filter_type():
    # a list handler with snake_case and camelCase filter names: on
    handler = ["@router.get('/findings')", "def list_findings(finding_filter: str, sort_by: str, page_size: int):",
               "    q = select(Finding).where(Finding.kind == finding_filter)", "    return q.limit(page_size)"]
    assert AG.filter_gate({"app/api/findings.py": handler})["on"]
    camel = ["const params = new URLSearchParams({ findingFilter, pageSize: String(pageSize) });",
             "if (sortBy) params.set('sortBy', sortBy);", "const res = await fetch(`/api/findings?${params}`);",
             "setFindingFilter(value); setPageSize(50);"]
    assert AG.filter_gate({"web/src/api/findings.ts": camel})["on"]
    # filter words in engine code that is no list handler, request builder or filter type: off
    engine = ["    let filter = segment.filter_context(&condition);", "    if filter.check(point_id) {", "        limit -= 1;",
              "    // search the next segment with the same filter"]
    assert not AG.filter_gate({"lib/segment/src/index/query.rs": engine})["on"]
    # a comment alone does not count
    assert not AG.filter_gate({"app/api/x.py": ["# filter by owner, sort by date, limit 50", "# search too"]})["on"]


def test_the_filter_words_read_names_written_in_any_case():
    for name in ("finding_filter", "findingFilter", "filter_by", "sortBy", "page_size", "pageSize", "FILTERS", "scope"):
        assert AG.FILTER_WORDS.search(name), name
    for name in ("filtered_out_count_x", "unlimited", "searchable", "scoped_out"):
        assert not AG.FILTER_WORDS.search(name), name


# ---- Case questions --------------------------------------------------------------------------------------------------

import pytest  # noqa: E402

from codecop import proofs  # noqa: E402
from codecop.proofs import casepass as CP, change as CH, refine as RF, run as RUN, rules  # noqa: E402
from test_proof_precision import repo  # noqa: E402

BASE = {"app/price.py": "def price(items, coupon=None):\n    total = sum(i.cost for i in items)\n    return total\n",
        "README.md": "price\n"}
CHANGE = {"app/price.py": "def price(items, coupon=None):\n    total = sum(i.cost for i in items)\n    if coupon and coupon.percent > 0:\n"
                          "        total = total - total * coupon.percent / 100\n    if total < 0:\n        return 0\n    return total\n"}
ASK = {"kind": "case", "where": "app/price.py:3", "ask": "What does `price` return for a coupon of 150 percent: is a negative total meant to become 0?",
       "input": "a coupon with percent 150", "does": "total goes negative, then 0 at line 5", "should": "refuse a percent over 100",
       "why": "line 3 checks only > 0", "sure": "high"}


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))


class Runner:
    """Answers the one read-only pass; keeps the prompts and the caps it was given."""
    repo_only = False

    def __init__(self, asks, cost=0.24):
        self.asks, self.cost, self.prompts, self.caps = asks, cost, [], []

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        assert self.repo_only is True
        self.prompts.append(prompt)
        self.caps.append(max_budget_usd)
        if "inputs the new logic gets wrong" in prompt or "filters that do not work" in prompt:
            return AgentResult(output={"asks": self.asks, "filters": []}, cost_usd=self.cost, duration_s=18.0, model="m")
        return AgentResult(output={"asks": []}, cost_usd=0.1, duration_s=5.0, model="m")


def test_the_case_gate_needs_added_logic_in_source(tmp_path):
    root = repo(tmp_path / "a", BASE, CHANGE)
    assert CP.case_gate(root, CH.read(root), {})["on"]
    root = repo(tmp_path / "b", BASE, {"README.md": "price\nif total < 0 return 0\nand more\nelse\n"})
    assert not CP.case_gate(root, CH.read(root), {})["on"]


def test_a_case_ask_is_read_strictly(tmp_path):
    root = repo(tmp_path, BASE, CHANGE)
    ch = CH.read(root)
    row = CP.case_row(root, ch, ASK, rules.ASKED_AGENT)
    assert (row["check"], row["where"], row["case_kind"], row["input"]) == ("case", "app/price.py:3", "case", "a coupon with percent 150")
    assert CP.case_row(root, ch, {**ASK, "where": "README.md:1"}, rules.ASKED_AGENT) is None              # a file the change did not touch
    assert CP.case_row(root, ch, {**ASK, "ask": "The coupon is wrong."}, rules.ASKED_AGENT) is None       # not a question
    assert CP.case_row(root, ch, {**ASK, "input": ""}, rules.ASKED_AGENT) is None                         # no input named
    assert CP.case_row(root, ch, {**ASK, "input": "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"}, rules.ASKED_AGENT) is None
    assert CP.case_row(root, ch, {**ASK, "kind": "style"}, rules.ASKED_AGENT) is None
    assert CP.case_row(root, ch, {**ASK, "kind": "failure"}, rules.ASKED_AGENT)["case_kind"] == "failure"


def test_filters_and_case_go_in_one_call_and_count_against_the_cap(tmp_path, monkeypatch):
    root = repo(tmp_path, BASE, CHANGE)
    ch = CH.read(root)
    fake = Runner([ASK, {**ASK, "where": "app/price.py:5", "ask": "What does an empty list of items return here?", "input": "items = []"}])
    st = dict(proofs.settings_of({}), check_again_max=2)
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    cands = [{"id": "k_000000000001", "check": "timeout", "file": "app/price.py", "line": 3, "where": "app/price.py:3", "ask": "a", "why": "w",
              "cost": "c", "score": 9, "fingerprint": "f", "slot": "s", "symbol": "price", "evidence": ""}]
    got = RF.pick(root, ch, cands, st, runner=fake)
    assert len(fake.prompts) == 1 and "inputs the new logic gets wrong" in fake.prompts[0] and fake.caps[0] <= RF.FILTER_PASS_USD
    assert [r["check"] for r in got["rows"]] == ["case", "case"]         # the pass's rows take the slots; no pick call for the rule's
    assert got["cost_usd"] == 0.24 and RF.words(got) == "Picked by your agent · $0.24"
    again = RF.pick(root, ch, cands, st, runner=fake)
    assert len(fake.prompts) == 1 and [r["id"] for r in again["rows"]] == [r["id"] for r in got["rows"]]      # once per base


def test_a_case_answer_and_fixed_on_code_that_did_not_change(tmp_path, monkeypatch):
    root = repo(tmp_path, BASE, CHANGE)
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    fake = Runner([ASK])
    monkeypatch.setattr("codecop.agent.get_runner", lambda *a, **k: fake)
    doc = proofs.what_to_prove(root)
    (k,) = [it for it in doc["items"] if it["kind"] == "check"]
    assert k["check"] == "case" and k["optional"] and list(k["detail"]["form"]) == list(rules.FORMS["case"])
    ok = {"input": "percent 150", "now": "app/price.py:3 lets it through, total goes to 0", "should": "refuse over 100", "result": "fixed",
          "why": "percent is now checked against 100", "test": "none"}
    with pytest.raises(RUN.ProveError, match="`why` is the reason"):
        proofs.prove(root, k["id"], answer={**ok, "result": "as intended", "why": "fine"})
    with pytest.raises(RUN.ProveError, match="`now` says what the code does"):
        proofs.prove(root, k["id"], answer={**ok, "now": "it goes to zero"})
    from codecop.proofs import again as AG
    assert AG.in_repo(root, "price.py") and not AG.in_repo(root, "nothing.py")      # the file name alone, when one file has it
    got = proofs.prove(root, k["id"], answer=ok)      # the code did not change: fixed is flagged
    assert any(s.get("flag") == rules.FIXED_UNCHANGED for s in got["item"]["said"])
    (root / "app" / "price.py").write_text(CHANGE["app/price.py"].replace("coupon.percent > 0", "0 < coupon.percent <= 100"))
    got = proofs.prove(root, k["id"], answer=ok)
    assert got["item"]["said"] and not any(s.get("flag") for s in got["item"]["said"]) and got["item"]["counted"] == "done"


def test_a_value_computed_in_one_line_opens_the_case_gate_too(tmp_path):
    base = {"server/version.ts": "export const version = () => ({ major: 1 });\n"}
    root = repo(tmp_path, base, {"server/version.ts": "import { Level } from './level';\nexport const version = () => ({\n  major: 1,\n"
                                                      "  featureLevel: Math.max(...Object.values(Level)),\n});\n"})
    got = CP.case_gate(root, CH.read(root), {})
    assert got["on"] and got["logic"] == 0


def test_ran_and_at_beside_a_form_without_them_are_let_go():
    ok = {"input": "percent 150", "now": "a.py:3 lets it through", "should": "refuse it", "result": "fixed", "why": "checked now", "test": "none"}
    assert rules.answer_of("case", {**ok, "ran": "no", "at": "a.py:3"}) == rules.answer_of("case", ok)
    with pytest.raises(ValueError, match="not fields of this question's answer: extra"):
        rules.answer_of("case", {**ok, "extra": 1})


def test_failed_optional_review_visible_and_retried_on_provider_change(tmp_path, monkeypatch):
    from codecop import mcptools, mcpserver

    server = mcpserver.Server(None, root=repo(tmp_path, BASE, CHANGE), extended=True)
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    monkeypatch.setenv("CODECOP_AGENT", "claude")
    calls = []

    def model(*args):
        calls.append(True)
        return dict(rows=[], passes=1, cost_usd=0, seconds=1, **({"error": "private detail"} if len(calls) == 1 else {}))

    monkeypatch.setattr(RF, "model_pass", model)
    for _ in range(2):
        text, doc = mcptools.what_to_prove(server, {})
        assert doc["review_incomplete"] and "optional agent review failed" in text
        assert "Nothing to check" not in text and "private detail" not in text
    assert len(calls) == 1
    monkeypatch.setenv("CODECOP_AGENT", "codex")
    text, doc = mcptools.what_to_prove(server, {})
    assert len(calls) == 2 and not doc.get("review_incomplete")
