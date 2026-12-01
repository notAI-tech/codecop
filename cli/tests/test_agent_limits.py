"""The agent CLI's usage and rate limits (agent.limit_of, budget.BudgetRunner): read from its structured output, a pause
with a back-off and a lower concurrency, never a lost run; what was not asked because of it is said apart from the budget.
And the per-site answer store of the loop and group steps (loopbench.sync_answers, groupbench.ask_agent): a second run pays
nothing for an unchanged member, a changed statement or table definition is asked again. Fake agents, no network."""

import json
import threading
import time

import pytest

from codecop import agent, budget, groupbench, loopbench, verdicts
from codecop.agent import AgentError, AgentResult, UsageLimitError


def settings(**kw):
    return {**budget.agent_settings(None), **kw}


# ---- what the agent CLI says ------------------------------------------------------------------------------------------

def stream(*events) -> str:
    return "\n".join(json.dumps(e) for e in events)


def test_limits_are_read_from_the_structured_output_not_the_words():
    ok = [{"type": "system", "subtype": "init"},
          {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1796583600, "rateLimitType": "seven_day"}},
          {"type": "result", "is_error": False, "subtype": "success", "api_error_status": None, "structured_output": {"n": 2}}]
    assert agent.limit_of(ok, ok[-1]) is None
    # the window is used up: the rate_limit_event says rejected, and when it resets
    used = [{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1796583600, "rateLimitType": "five_hour",
                                                             "overageStatus": "rejected"}},
            {"type": "result", "is_error": True, "subtype": "success", "result": "API Error", "api_error_status": 429}]
    e = agent.limit_of(used, used[-1])
    assert e.kind == "usage_limit" and e.resets_at == 1796583600 and e.limit_type == "five_hour"
    # paid extra usage covers the overflow: not a stop
    overage = [{**used[0], "rate_limit_info": {**used[0]["rate_limit_info"], "overageStatus": "allowed"}}, used[1]]
    assert agent.limit_of(overage, overage[-1]).kind == "rate_limit"
    # a 429 or a rate_limit_error type alone: a rate limit; 529 / overloaded_error: the service is busy
    assert agent.limit_of([], {"is_error": True, "api_error_type": "rate_limit_error"}).kind == "rate_limit"
    assert agent.limit_of([], {"is_error": True, "api_error_status": 529}).kind == "overloaded"
    # an older CLI's text, with the reset time after the bar
    old = agent.limit_of([], {"is_error": True, "result": "Claude AI usage limit reached|1735689600"})
    assert old.kind == "usage_limit" and old.resets_at == 1735689600
    assert agent.limit_of([], {"is_error": True, "result": "error_max_turns"}) is None


def test_the_runner_reads_stream_json_and_a_single_json_object(monkeypatch, tmp_path):
    class Proc:
        def __init__(self, out, code=0):
            self.stdout, self.stderr, self.returncode = out, "", code
    out = stream({"type": "system"}, {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "utilization": 0.81}},
                 {"type": "result", "is_error": False, "structured_output": {"n": 1}, "total_cost_usd": 0.02, "num_turns": 2,
                  "modelUsage": {"claude-x": {}}})
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: Proc(out))
    r = agent.ClaudeRunner().run("p", {}, tmp_path)
    assert r.output == {"n": 1} and r.cost_usd == 0.02 and r.limit == {"status": "allowed_warning", "utilization": 0.81}
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: Proc(stream({"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": 1900000000}}, {"type": "result", "is_error": True, "result": "x"}), 1))
    with pytest.raises(UsageLimitError) as got:
        agent.ClaudeRunner().run("p", {}, tmp_path)
    assert got.value.resets_at == 1900000000
    one = json.dumps({"type": "result", "is_error": False, "structured_output": {"n": 3}, "total_cost_usd": 0.0})
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: Proc(one))
    assert agent.ClaudeRunner().run("p", {}, tmp_path).output == {"n": 3}


# ---- a pause, not a failure --------------------------------------------------------------------------------------------

class Limited:
    """Raises the given limits first, then answers."""
    name = "fake"

    def __init__(self, *errors):
        self.errors, self.calls, self.lock = list(errors), 0, threading.Lock()
        self.active = self.peak = 0

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        with self.lock:
            self.calls += 1
            e = self.errors.pop(0) if self.errors else None
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if e is not None:
                raise e
            time.sleep(0.01)
            return AgentResult(output={"ok": True}, cost_usd=0.1)
        finally:
            with self.lock:
                self.active -= 1


def test_a_rate_limit_backs_off_lowers_concurrency_and_the_call_is_asked_again(tmp_path):
    run = budget.Run(tmp_path, None, settings=settings(concurrency=6, limit_backoff_s=10, limit_retries=3), billing="plan")
    waited = []
    run.sleep = waited.append
    inner = Limited(UsageLimitError("429", kind="rate_limit", status=429), UsageLimitError("529", kind="overloaded"))
    out = run.wrap(inner).run("p", {}, tmp_path)
    assert out.output == {"ok": True} and inner.calls == 3 and waited == [10, 20]
    assert run.gate.limit == 1, "halved after each limit: 6 -> 3 -> 1"
    assert [c["status"] for c in run.calls] == ["failed", "failed", "done"] and run.calls[0]["reason"] == "rate_limit"
    assert run.calls[0]["cost_usd"] == 0 and run.stopped_by_limit is None


def test_a_used_up_window_waits_for_its_reset_when_near_and_stops_asking_when_far(tmp_path):
    run = budget.Run(tmp_path, None, settings=settings(usage_limit_wait_max_s=600), billing="plan")
    waited = []
    run.sleep = waited.append
    soon = time.time() + 100
    inner = Limited(UsageLimitError("used", kind="usage_limit", resets_at=soon))
    assert run.wrap(inner).run("p", {}, tmp_path).output == {"ok": True}
    assert 100 <= waited[0] <= 116 and run.gate.limit == 1
    far = budget.Run(tmp_path, None, settings=settings(usage_limit_wait_max_s=600), billing="plan")
    far.sleep = lambda s: pytest.fail("never waits hours")
    inner = Limited(UsageLimitError("used", kind="usage_limit", resets_at=time.time() + 4 * 3600, limit_type="five_hour"))
    with pytest.raises(UsageLimitError):
        far.wrap(inner).run("p", {}, tmp_path)
    assert far.stopped_by_limit["kind"] == "usage_limit" and far.stopped_first == "usage_limit"
    # every later call of the run is not started (and says why), whatever step asks it
    with pytest.raises(UsageLimitError):
        far.wrap(Limited()).run("p", {}, tmp_path)
    assert far.calls[-1]["status"] == "not_started" and far.calls[-1]["reason"] == "usage_limit"


def test_the_summary_says_what_the_limit_left_unasked_apart_from_the_budget(tmp_path):
    run = budget.Run(tmp_path, 50.0, settings=settings(), billing="plan")
    run.stopped_by_limit = {"kind": "usage_limit", "resets_at": "2026-11-30T03:00:00+00:00", "message": "x"}
    run.limits.append({"kind": "usage_limit", "waited_s": None})
    est = budget.Estimator(settings())
    items = [budget.item("statement", f"q{i}", path=True) for i in range(4)]
    p = budget.plan(items, 0.1, est, concurrency=6, items_per_call=budget.ITEMS_PER_CALL)
    fits = [i for i in p["queue"] if i["fits"]]
    s = budget.summary(run, p, {"findings": []}, p["queue"], pulled=False)
    assert s["not_asked"]["usage_limit"]["items"] == len(fits) and s["not_asked"]["budget_items"] == 4 - len(fits)
    text = "\n".join(budget.after_lines(s))
    assert "usage limit" in text and "not the budget" in text and "resets 2026-11-30T03:00:00+00:00" in text


def test_loop_calls_side_by_side_each_hold_a_share_of_the_budget_not_all_of_it(tmp_path):
    """Eleven loop calls, six at a time, under one budget: if the first holds all that is left, the other ten are
    'budget reached' with almost nothing spent."""
    run = budget.Run(tmp_path, 25.0, settings=settings(concurrency=6), billing="plan")
    started, release = threading.Barrier(7), threading.Event()
    caps = []

    class Slow:
        name = "fake"

        def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
            caps.append(max_budget_usd)
            started.wait(5)
            release.wait(5)
            return AgentResult(output={}, cost_usd=0.3)
    w = run.wrap(Slow())
    errors = []

    def one():
        w.tell("loops", 12)
        try:
            w.run("p", {}, tmp_path)
        except AgentError as e:
            errors.append(e)
    threads = [threading.Thread(target=one) for _ in range(6)]
    for t in threads:
        t.start()
    started.wait(5)
    release.set()
    for t in threads:
        t.join()
    assert not errors and len(caps) == 6 and max(caps) <= 25.0 / 6 + 1e-9 and sum(caps) <= 25.0


def test_six_calls_at_a_time_never_more_than_the_gate(tmp_path):
    run = budget.Run(tmp_path, None, settings=settings(concurrency=3), billing="plan")
    inner = Limited()
    w = run.wrap(inner)
    threads = [threading.Thread(target=lambda: w.run("p", {}, tmp_path)) for _ in range(9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert inner.calls == 9 and inner.peak <= 3


# ---- the per-site answer store -----------------------------------------------------------------------------------------

def loops_doc():
    return {"patterns": [{"fingerprint": "pat_1", "id": "P-001", "kind": "per_item",
                          "members": [{"site_id": "s1", "file": "a.py", "line": 3, "tables": ["t"]},
                                      {"site_id": "s2", "file": "b.py", "line": 9, "tables": ["u"]}]}]}


def inventory(sql1="SELECT a FROM t WHERE id = $1", t_cols=("id", "a")):
    return {"call_sites": [{"id": "s1", "sql": sql1, "tables": ["t"]}, {"id": "s2", "sql": "SELECT b FROM u WHERE k = $1", "tables": ["u"]}],
            "tables": [{"name": "t", "columns": [{"name": c, "type": "int"} for c in t_cols]},
                       {"name": "u", "columns": [{"name": "k", "type": "int"}, {"name": "b", "type": "int"}]}]}


def test_loop_answers_are_stored_per_site_and_a_changed_statement_or_table_is_asked_again(tmp_path):
    inv = inventory()
    answers = verdicts.Answers(tmp_path, inv, None, "postgres", "17")
    doc = {**loops_doc(), "agent_variants": {"s1": [{"sql": "SELECT ..."}]}, "agent_asked_sites": ["s1:batch", "s2:path"],
           "agent_paths": {"pat_1:s2": {"reaches": True}}}
    # an earlier CodeCop's answers (loops.json only) move into the store once
    got = loopbench.sync_answers(doc, None, inv, answers)
    assert got == {"restored": 0, "dropped": 0, "migrated": 2} and answers.store.count("loop") == 2
    # a fresh loops.json (the bench rewrote it) gets them back from the store: nothing is asked again
    again = {**loops_doc()}
    got = loopbench.sync_answers(again, None, inv, verdicts.Answers(tmp_path, inv, None, "postgres", "17"))
    assert got["restored"] == 2 and again["agent_variants"] == {"s1": [{"sql": "SELECT ..."}]} and "pat_1:s2" in again["agent_paths"]
    assert sorted(again["agent_asked_sites"]) == ["s1:batch", "s2:path"]
    # s1's statement changed in the code: its answer is dropped and it is asked again; s2 keeps its answer
    changed = inventory(sql1="SELECT a FROM t WHERE id = $1 AND a > 0")
    got = loopbench.sync_answers(again, None, changed, verdicts.Answers(tmp_path, changed, None, "postgres", "17"))
    assert got["restored"] == 1 and got["dropped"] == 1 and "s1" not in again.get("agent_variants", {})
    assert again["agent_asked_sites"] == ["s2:path"]
    # a column added to t changes its definition: s1 is asked again, u's member is not
    wider = inventory(t_cols=("id", "a", "c"))
    fresh = {**loops_doc()}
    got = loopbench.sync_answers(fresh, None, wider, verdicts.Answers(tmp_path, wider, None, "postgres", "17"))
    assert got["restored"] == 1 and "s1" not in (fresh.get("agent_variants") or {})
    # --fresh-only s2: asked again even though nothing changed
    f2 = {**loops_doc()}
    got = loopbench.sync_answers(f2, None, inv, verdicts.Answers(tmp_path, inv, None, "postgres", "17"), {"s2"})
    assert "pat_1:s2" not in (f2.get("agent_paths") or {}) and "s1" in f2["agent_variants"]


class GroupAgent:
    name = "fake"

    def __init__(self):
        self.prompts, self.lock = [], threading.Lock()

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        ids = [line.split()[1] for line in prompt.splitlines() if line.startswith("### ")]
        with self.lock:
            self.prompts.append(ids)
        return AgentResult(output={"groups": [{"id": i, "variants": [{"sql": f"SELECT 1 -- {i}", "members": [{"key": "m1", "derive": {}}]}]}
                                              for i in ids]}, cost_usd=0.05, model="fake")


def groups_doc(n):
    return {"groups": [{"id": f"G-{i:03d}", "fingerprint": f"g{i}", "kind": "same_filter", "table": "t", "member_count": 2,
                        "runnable_members": 2, "members": [{"key": "m1"}, {"key": "m2"}],
                        "outcome": {"reason": "group_variants_not_asked"}} for i in range(n)]}


def test_groups_are_asked_in_calls_of_several_and_a_second_run_pays_nothing(tmp_path):
    rank = {"candidates": [{"finding": "Q-1", "id": "m1", "baseline_sql": "SELECT a FROM t"}, {"finding": "Q-2", "id": "m2",
                                                                                                "baseline_sql": "SELECT b FROM t"}]}
    doc = groups_doc(11)
    answers = verdicts.Answers(tmp_path, {"tables": [{"name": "t", "columns": []}]}, None, "postgres", "17")
    a = GroupAgent()
    got = groupbench.ask_agent(doc, rank, tmp_path, a, engine="postgres", version="17", settings={"agent_groups_per_call": 4},
                               concurrency=3, answers=answers)
    assert got["asked"] == 11 and got["calls"] == 3 and sorted(len(p) for p in a.prompts) == [3, 4, 4]
    # a second run: the groups come back without their answers (groups.json rebuilt); the store gives them back
    doc2 = groups_doc(11)
    synced = groupbench.sync_answers(doc2, rank, verdicts.Answers(tmp_path, {"tables": [{"name": "t", "columns": []}]}, None, "postgres", "17"))
    assert synced["restored"] == 11 and groupbench.needs_agent(doc2) == []
    # only some of them chosen (the budget's value order)
    doc3 = groups_doc(5)
    got = groupbench.ask_agent(doc3, rank, tmp_path, GroupAgent(), engine="postgres", version="17", only={"G-001", "G-003"})
    assert got["asked"] == 2 and [g["id"] for g in doc3["groups"] if g.get("agent_asked")] == ["G-001", "G-003"]


def test_a_usage_limit_in_the_loop_step_leaves_the_rest_not_asked(tmp_path):
    class Stop:
        name = "fake"

        def run(self, *a, **k):
            raise UsageLimitError("used", kind="usage_limit")
    doc = {"patterns": [{"fingerprint": "pat_1", "id": "P-001", "kind": "per_item", "members": [
        {"site_id": f"s{i}", "file": "a.py", "line": i, "tables": ["t"], "finding": f"Q-{i}",
         "outcome": {"reason": "loop_variants_not_asked"}} for i in range(5)]}]}
    got = loopbench.ask_agent(doc, {"patterns": []}, {}, tmp_path, Stop(), engine="postgres", version="17", settings={"agent_sites_per_call": 2})
    assert got["asked"] == 0 and got["not_asked_limit"] == 5 and got["not_asked_budget"] == 0


# ---- what the report, the PR comment and findings.json say ------------------------------------------------------------

def _summary():
    return {"billing": "plan", "budget_usd": 5.0, "spent_usd": 4.2, "spent_by_step": {"rank": 3.0, "loops": 1.2}, "verified_fixes": 2,
            "cost_per_verified_fix_usd": 2.1, "reads_covered_by_verified_fixes": 0.5, "reused_items": 10, "stopped_by_budget": True,
            "not_asked": {"items": 7, "est_low_usd": 0.21, "est_high_usd": 0.42,
                          "by_kind": {"loop": {"items": 7, "est_low_usd": 0.21, "est_high_usd": 0.42, "next_step": "ask_agent_for_loop_variant"}},
                          "usage_limit": {"items": 3, "est_low_usd": 0.09, "est_high_usd": 0.18}},
            "stopped_by_usage_limit": {"kind": "usage_limit", "resets_at": "2026-11-30T03:00:00+00:00"}}


def test_the_report_shows_the_budget_strip_and_the_pr_comment_names_what_was_not_asked():
    from codecop import cicmd, report
    page = report.budget_strip(_summary())
    assert "Run budget" in page and "usage ≈ $4.20 of $5.00" in page and "loops" in page and "$1.20" in page
    assert "Not asked yet · 7" in page and "loop members" in page and "codecop scan" in page and "usage limit" in page
    assert "blocked" not in page.lower()
    # a report written before the summary gets its strip put in afterwards
    before = "<main>" + report.budget_strip(None) + "<h2>Findings</h2></main>"
    after = report.with_budget_strip(before, _summary())
    assert "Run budget" in after and after.count(report.BUDGET_START) == 1 and after.endswith("<h2>Findings</h2></main>")
    runs = [{"engine": "postgres", "dir": None, "findings": {"engine": "postgres", "findings": [], "agent_budget": _summary()}}]
    agent = cicmd._agent(runs)
    assert agent["cost_usd"] == 4.2 and agent["not_asked"]["loop"]["items"] == 7 and agent["not_asked_limit"] == 3
    body = cicmd.render([{"engine": "postgres", "new": [], "worse": [], "gone": [], "compared": False, "head_findings": 0}], base_branch="main",
                        bases={}, scope=None, agent=agent, fail_on="never", reasons=[], project="p")
    assert "Not asked yet: 7 items · est. $0.21–0.42" in body and "loop members" in body and "usage limit" in body


def test_findings_json_without_a_ranked_statement_carries_the_loop_outcomes():
    from codecop import report
    loops = {"outcomes": {"states": {"fixed": 1, "blocked": 0, "not_judged": 2, "nothing_to_gain": 0}},
             "patterns": [{"id": "P-001", "members": [{"site_id": "s1", "file": "a.py", "line": 3, "outcome": {"state": "fixed"}}]}]}
    data = report.patterns_findings({"summary": {"patterns": 3}}, loops, None, {"name": "r"}, {"engine": "sqlite", "summary": {"candidates": 1}})
    assert data["findings"] == [] and data["patterns_only"]
    assert data["loops"]["fixed"] == [{"pattern": "P-001", "site_id": "s1", "file": "a.py", "line": 3}]
    assert data["engine"] == "sqlite" and "SELECT" not in json.dumps(data)


def test_a_follow_up_proof_keeps_every_member_it_did_not_measure(tmp_path, monkeypatch):
    """A follow-up proof must not turn the members it did not run into bench_not_run, nor lose a fixed one."""
    from codecop import cli
    old = {"patterns": [{"fingerprint": "f1", "members": [{"site_id": "a", "outcome": {"state": "fixed", "reason": "batch_verified"}},
                                                          {"site_id": "b", "outcome": {"state": "not_judged", "reason": "loop_variants_not_asked"}}]},
                        {"fingerprint": "f2", "members": [{"site_id": "c", "outcome": {"state": "fixed", "reason": "batch_verified"}}]}]}
    (tmp_path / "loops.json").write_text(json.dumps(old))
    new = {"patterns": [{"fingerprint": "f1", "members": [{"site_id": "b", "outcome": {"state": "blocked", "reason": "batch_reads_more"}},
                                                          {"site_id": "a", "outcome": {"state": "not_judged", "reason": "bench_not_run"}}]},
                        {"fingerprint": "f2", "members": []}]}
    monkeypatch.setattr(loopbench, "results_doc", lambda *a, **k: json.loads(json.dumps(new)))
    monkeypatch.setattr(cli, "_patterns_stage", lambda root, out: None)
    doc = cli._loops_after_bench(tmp_path, tmp_path, {"patterns": []}, [{"engine": "postgres"}], None, None, only_sites={"a", "b"})
    got = {(e["fingerprint"], m["site_id"]): m["outcome"]["reason"] for e in doc["patterns"] for m in e["members"]}
    assert got == {("f1", "a"): "batch_verified", ("f1", "b"): "batch_reads_more", ("f2", "c"): "batch_verified"}


def test_a_proof_at_a_larger_scale_than_the_baseline_pass_is_kept(tmp_path):
    """The free baseline pass measures at 0.1, the proof of the agent's answers at 0.1 and 1: the larger scale is kept for
    the statements the proof answered (a rewrite that wins only on the larger table), and the others are carried, marked."""
    from codecop import cli
    rec = lambda f, verdict, rows: {"finding": f, "baseline": {"ok": True, "read_rows": rows},  # noqa: E731
                                    "variants": [{"verdict": verdict, "reason": verdict, "measurement": {"read_rows": rows}}]}
    previous = [{"fraction": 0.1, "tables": [{"name": "t", "rows": 50_000}], "findings": [rec("Q-1", "no_change", 50_000), rec("Q-2", "win", 10)]}]
    new = [{"fraction": 0.1, "tables": [{"name": "t", "rows": 200_000}], "findings": [rec("Q-1", "no_change", 200_000)]},
           {"fraction": 1.0, "tables": [{"name": "t", "rows": 2_000_000}], "findings": [rec("Q-1", "win", 280_000)]}]
    merged = cli._merge_follow_up_scales(previous, new, {"Q-1"})
    assert [s["fraction"] for s in merged] == [0.1, 1.0]
    assert merged[0]["findings"][0]["baseline"]["read_rows"] == 200_000            # the answered statement's new record
    top = {f["finding"]: f for f in merged[1]["findings"]}
    assert top["Q-1"]["variants"][0]["verdict"] == "win" and "carried_from" not in top["Q-1"]
    assert top["Q-2"]["carried_from"] == 0.1 and top["Q-2"]["variants"][0]["verdict"] == "win"
    # nothing answered at the larger scale, or no larger scale: as before
    assert len(cli._merge_follow_up_scales(previous, new, set())) == 1
    assert len(cli._merge_follow_up_scales(previous, new[:1], {"Q-1"})) == 1


def test_the_insert_side_measured_at_the_kept_scale_decides_the_index():
    """The proof measures an index's insert side at its largest scale (1), a scale the free pass did not have: kept by the
    merge, so the finding ends a trade-off (measured over the limit), not "insert side not measured" from the 0.1 record."""
    from codecop import blockers, cli

    def rec(f, read, ic=None):
        var = {"index": 0, "kind": "index", "verdict": "win", "reason": "reads less", "results_match": True, "compared": "rows",
               "measurement": {"ok": True, "read_rows": 10, "read_bytes": 8192, "result_rows": 5}}
        if ic is not None:
            var["insert_cost"] = ic
        return {"finding": f, "baseline": {"ok": True, "read_rows": read, "read_bytes": read * 100, "result_rows": 5}, "variants": [var]}
    over = {"measured": True, "insert_time_ratio": 1.9, "storage_ratio": 1.2, "within": False, "near_limit": False}
    previous = [{"fraction": 0.1, "tables": [{"name": "t", "rows": 10_000}], "findings": [rec("Q-9", 10_000)]}]
    new = [{"fraction": 0.1, "tables": [{"name": "t", "rows": 10_000}], "findings": [rec("Q-9", 10_000)]},
           {"fraction": 1.0, "tables": [{"name": "t", "rows": 100_000}], "findings": [rec("Q-9", 100_000, over)]}]
    merged = cli._merge_follow_up_scales(previous, new, {"Q-9"})
    rank = {"engine": "postgres", "table_definitions": [],
            "candidates": [{"finding": "Q-9", "tables": ["t"], "baseline_sql": "SELECT a FROM t WHERE b = 1",
                            "variants": [{"kind": "index", "setup_sql": ["CREATE INDEX ix ON t (b)"]}]}]}
    got = blockers.for_bench(rank, {"engine": "postgres", "scales": merged})["Q-9"]
    assert (got["state"], got["reason"]) == ("blocked", "fix_costs_inserts")
    # without the kept scale (the 0.1 record alone): the insert side was never measured
    alone = blockers.for_bench(rank, {"engine": "postgres", "scales": previous})["Q-9"]
    assert alone["reason"] == "insert_cost_not_measured"
