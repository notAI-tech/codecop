"""Reviewer outcomes use standing evidence, including persisted sandbox comparisons."""

import pytest

from codecop.proofs import outcomes, rules, sandbox, store


@pytest.mark.parametrize("same", [True, False, None])
def test_query_comparison_survives_store_and_apply(tmp_path, monkeypatch, same):
    monkeypatch.setattr(store, "_HOME", tmp_path / "state")
    item = {"id": "q_0123456789ab", "slot": "slot1", "kind": "query", "where": "a.py:3",
            "must_show": ["same rows", "reads no more"], "fingerprint": "f1"}
    site = {"engine": "sqlite", "statement": "select"}
    found = {"ctx": {"sites": {item["id"]: {"site": site, "was": site}}, "inventory": {}}}
    monkeypatch.setattr(sandbox, "_candidate", lambda *a: ({"table_definitions": []}, {"tables": []},
                                                           {"baseline_sql": "private statement"}, ""))
    monkeypatch.setattr(sandbox, "_write", lambda *a: None)
    rec = {"id": "ask_0123456789ab", "status": "done", "verdict": {"state": "verified_better" if same else "rejected"},
           "evidence": {"baseline": {"rows_read": 100000, "rows_returned": 20}},
           "candidates": [{"same_rows": same, "rows_read_ratio": .0002, "rows_read": 20, "rows_returned": 20 if same else 19,
                           "verdict": "win" if same else "rejected", "sql": "private statement"}]}
    monkeypatch.setattr(sandbox, "_ask", lambda *a, **k: rec)
    if same is None:
        rec["verdict"] = {"state": "trade_off"}
        rec["candidates"][0].update(verdict="mixed", rows_returned=20)
    rows = sandbox.prove_query(tmp_path, item, item["must_show"], found, {}, {})
    if same is None:
        assert rows[0]["cannot"]["state"] == "same rows"
        assert rows[1]["outcome"] == "trade_off"
        return
    for row in rows:
        store.proof(tmp_path, {"commit": "c" * 40}, item, row["state"], basis=row["basis"], by="codecop",
                    outcome=row.get("outcome", "holds"), evidence=row["evidence"], result=row["result"])
    records = store.load(tmp_path)
    assert len(records) == 2
    assert records[0]["evidence"]["comparison"] == {
        "rows_read_before": 100000, "rows_read_after": 20, "same_rows": same,
        "rows_returned_before": 20, "rows_returned_after": 20 if same else 19}
    doc = {"items": store.apply([item], records, tmp_path)}
    result = outcomes.summarize(doc)
    if same:
        assert result["verification"] == ["Sandbox · Same 20 rows · Rows read 100,000 → 20"]
        assert not result["attention"]
    else:
        assert "Sandbox result mismatch · Returned rows 20 → 19" in result["attention"]
        assert "100,000" not in str(result)
    from codecop.proofs import ci
    compact = outcomes.summarize(doc, compact=True)
    assert ci.judge(doc["items"])["outcomes"] == compact["counts"]
    assert "100,000" not in str(compact) and "a.py" not in str(compact)
    assert "private" not in str(result) + str(compact)
    item["fingerprint"] = "changed"
    assert "Sandbox" not in str(outcomes.summarize({"items": store.apply([item], records, tmp_path)}))


def test_outcomes_separate_inspection_execution_and_claims():
    proof = [{"status": "shown", "basis": "read", "by": "codecop", "state": rules.TENANT_STATE},
             {"status": "shown", "basis": "shown", "by": "codecop", "state": "works"},
             {"status": "claimed", "basis": "claimed", "by": "agent", "state": "same rows",
              "evidence": {"comparison": {"same_rows": True}}, "result": "private"}]
    result = outcomes.summarize({"items": [{"kind": "query", "proof": proof}]})
    assert result["counts"] == {"inspected": 1, "ran": 1, "claimed": 1}
    assert result["verification"] == [
        "1 local execution check passed · 1 source inspection of tenant isolation"]
    assert result["details"] == ["1 unverified claim"]
    assert "private" not in str(result)


def test_outcomes_group_expectations_and_keep_late_alerts():
    model = {"kind": "model_call", "proof": [{"state": s, "status": "missing"} for s in
                                             ("timeout", "bounded retries", "output size bounded")]}
    extra = {"kind": "screen", "proof": [{"status": "blocked", "words": rules.SKIPPED},
                                         {"status": "blocked", "reason": "private"},
                                         {"status": "approved"}, {"status": "approved"}]}
    doc = {"items": [model] * 4 + [extra]}
    result = outcomes.summarize(doc)
    assert result["details"] == ["12 expectations without evidence",
                                 "Unverified across 4 model calls · timeouts, retry limits, output limits"]
    assert not result["verification"]
    assert result["attention"] == ["1 blocker · 1 skipped check · 2 approvals without proof"]
    assert outcomes.summarize(doc, compact=True)["details"] == ["12 expectations without evidence"]


def test_do_not_infer_equivalence_from_counts_or_untrusted_data():
    comparison = {"rows_returned_before": 12, "rows_returned_after": 12, "rows_read_before": "private", "rows_read_after": 5}
    row = {"status": "shown", "by": "codecop", "basis": "shown", "state": "reads no more",
           "evidence": {"comparison": comparison}}
    doc = {"items": [{"kind": "query", "proof": [row]}]}
    assert "Sandbox" not in str(outcomes.summarize(doc))
    comparison["same_rows"] = True
    assert outcomes.summarize(doc)["verification"] == ["Sandbox · Same 12 rows"]
    row["status"] = "trade_off"
    assert "1 trade-off" in outcomes.summarize(doc)["attention"]
    row["by"] = "agent"
    assert "Sandbox" not in str(outcomes.summarize(doc))


def test_transport_filters_comparison_and_rejects_agent_metrics():
    from codecop.proofs import ci, push

    rec = {"type": "proof", "kind": "query", "item": "q_0123456789ab", "id": "prf_0123456789ab",
           "state": "same rows", "by": "codecop", "basis": "shown", "outcome": "holds", "at": {"fingerprint": "abc"},
           "evidence": {"ask_path": "private", "comparison": {
               "same_rows": False, "rows_read_before": 2**64, "rows_read_after": 1024, "rows_returned_before": True,
               "rows_returned_after": -1, "sql": "private"}}}
    for cleaned in (ci.clean(rec, own=True), ci._public(rec), push._record(rec)):
        assert cleaned["evidence"] == {"comparison": {"same_rows": False, "rows_read_after": 1024}}
    assert ci.clean(rec) is None
    claimed = {**rec, "basis": "claimed", "by": "agent"}
    for cleaned in (ci.clean(claimed), ci._public(claimed), push._record(claimed)):
        assert cleaned["evidence"] == {}


@pytest.mark.parametrize("compact", [False, True])
def test_agent_test_reports_remain_separate_from_execution(compact):
    from codecop.proofs import review

    report = dict(runner="pytest", passed=20, failed=1, skipped=2)
    doc = dict(change={"commit": "a" * 40}, items=[], _reported_tests=report)
    text = review.render(doc, compact=compact)
    assert text.count("Agent reported · pytest · 20 passed · 1 failed · 2 skipped") == 1
    assert "Needs attention" in text and "execution check" not in text
    report.update(failed=0, skipped=0)
    text = review.render(doc, compact=compact)
    assert "Agent reported · pytest · 20 passed" in text
    assert "Needs attention" not in text and "0 failed" not in text
    assert "No checks recorded" not in text
