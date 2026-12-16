"""One run, one budget (budget.py, verdicts.py): the queue's order, the ledger and its stop, the per-statement verdicts
(hits, misses, invalidation, migration of per-batch stores), the single question, `--no-agent`, `--plan`, and output a
plain CI log can read. A fake agent throughout: no agent CLI, no network, no sandbox."""

import json
import pytest
from typer.testing import CliRunner
from codecop import budget, cli, rank, verdicts
from codecop.agent import AgentError, AgentResult
from test_rank_batches import FakeRunner, inventory, site


def settings(**kw):
    return {**budget.agent_settings(None), **kw}


def test_queue_is_in_value_order_and_the_budget_fits_the_most_valuable_first():
    est = budget.Estimator(settings(min_call_usd=0.0))     # budgets under one call's minimum fit nothing (plan)
    items = [budget.item("statement", "cold", score=9.0),                       # app code, no entry point found
             budget.item("statement", "path", path=True, score=1.0),            # on a request path: before any other app code
             budget.item("statement", "heavy", share=0.4),                      # measured: before everything unmeasured
             budget.item("statement", "light", share=0.01),
             budget.item("table_profile", "profile", units=2, group="profile"),  # the proof needs it: first
             budget.item("loop", "m1", path=True, group="loops"), budget.item("loop", "m2", path=True, group="loops")]
    p = budget.plan(items, None, est, concurrency=6, items_per_call=budget.ITEMS_PER_CALL)
    assert [i["ref"] for i in p["queue"]] == ["profile", "heavy", "light", "path", "m1", "m2", "cold"]
    assert not p["over_budget"] and p["fit_items"] == 7
    assert (p["est_low_usd"], p["est_high_usd"]) == (0.24, 0.59)       # 6 items x 0.03..0.06 + 2 tables x 0.03..0.10; the loop call at least 0.15

    # a budget below the estimate: the most valuable first; the loops are one call, they fit as a whole or not at all
    tight = budget.plan(items, 0.25, est, concurrency=6, items_per_call=budget.ITEMS_PER_CALL)
    assert tight["over_budget"] and [i["ref"] for i in tight["queue"] if i["fits"]] == ["profile", "heavy", "light"]
    assert [k["kind"] for k in tight["by_kind"]] == ["statement", "loop", "table_profile"]
    left = budget.not_asked([i for i in tight["queue"] if not i["fits"]])
    assert left["items"] == 4 and left["by_kind"]["loop"]["next_step"] == "ask_agent_for_loop_variant"
    assert left["on_request_paths"]["items"] == 3 and left["share_of_reads"] == 0


class Paid:
    name = "fake"

    def __init__(self, cost=0.4):
        self.cost, self.calls = cost, []

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        self.calls.append((max_budget_usd, timeout_s))
        return AgentResult(output={}, model="fake-1", cost_usd=self.cost, duration_s=1.5)


def test_every_call_is_in_one_ledger_and_the_budget_stops_cleanly(tmp_path):
    seen = []
    run = budget.Run(tmp_path, 1.0, settings=settings(min_call_usd=0.25, call_timeout_s=99), billing="plan",
                     on_call=lambda call, r: seen.append((call["step"], call["status"], round(r.spent, 2))))
    inner = Paid()
    wrapped = run.wrap(inner)
    run.tell("rank", 40, (1.2, 2.4))
    wrapped.run("p", {}, tmp_path)
    wrapped.tell("observed", 20)
    wrapped.run("p", {}, tmp_path)
    assert inner.calls == [(pytest.approx(0.85), 99), (pytest.approx(0.45), 99)], \
        "a call is capped at what is left less one turn (turn_usd); the timeout is the setting"
    with pytest.raises(AgentError, match="budget reached"):
        wrapped.run("p", {}, tmp_path)          # 0.2 left, a call needs 0.25: not started
    assert len(inner.calls) == 2 and run.stopped_by_budget and seen == [("rank", "done", 0.4), ("observed", "done", 0.8)]
    ledger = json.loads((tmp_path / budget.LEDGER_FILE).read_text())
    calls = ledger["runs"][-1]["calls"]
    assert [(c["step"], c["items"], c["status"]) for c in calls] == [("rank", 40, "done"), ("observed", 20, "done"), ("observed", 20, "not_started")]
    assert calls[0]["estimate_high_usd"] == 2.4 and calls[0]["cost_usd"] == 0.4 and calls[0]["duration_s"] == 1.5
    # the second call's estimate already learned from the first: $0.01 a query, 20 queries, 0.8x to 1.5x
    assert (calls[1]["estimate_low_usd"], calls[1]["estimate_high_usd"]) == (0.16, 0.3)
    # the next run learns the repository's own cost per item from the ledger
    again = budget.Run(tmp_path, None, settings=settings())
    lo, hi, basis = again.estimator.per_item("rank")
    assert basis == "learned" and lo == pytest.approx(0.4 / 40 * 0.8) and hi == pytest.approx(0.4 / 40 * 1.5)
    assert budget.ledger_total(again.ledger) == pytest.approx(0.8)


@pytest.mark.parametrize("step,worth,budget_usd,spent,bump,env,asked,share,pool", [(*row, False) for row in [
    ("review", False, 10.0, 1.0, 5.0, "", True, 0.5),            # under the budget
    ("review", False, 10.0, 10.0, 5.0, "", True, 0.5),           # the scan spent its budget: the review still runs, into the bump
    ("review", False, 10.0, 14.8, 5.0, "", False, 0.5),          # past the bump (less than one call is left of it)
    ("review", False, 10.0, 10.0, 0.0, "", False, 0.5),          # bump_usd = 0: the budget is the ceiling again
    ("review", False, 10.0, 10.0, 5.0, "0", False, 0.5),         # a hosted organisation turned bumps off: over codecop.toml
    ("review", False, 0.0, 0.0, 5.0, "", False, 0.5),            # a budget of zero spends nothing
    ("review", False, None, 30.0, 5.0, "", True, 0.5),           # no ceiling
    ("prove", True, 10.0, 10.0, 5.0, "", True, 0.5),             # the proof of a lead rated worth doing: into the bump
    ("prove_general", True, 10.0, 10.0, 5.0, "", True, 0.5),
    ("prove", True, 10.0, 14.8, 5.0, "", False, 0.5),            # ... never past it
    ("prove_general", True, 10.0, 14.5, 5.0, "", True, 0.5),     # ... told what is left less a turn: the turn past that stays inside it
    ("prove", False, 10.0, 10.0, 5.0, "", False, 0.5),           # a lead not rated worth doing: the budget is the ceiling
    ("hunt", True, 10.0, 10.0, 5.0, "", False, 0.5),             # new hunts, rank, table sizes: never the bump
    ("rank", True, 10.0, 10.0, 5.0, "", False, 0.5),
    ("profile", True, 10.0, 10.0, 5.0, "", False, 0.5),
    ("kind_llm", True, 10.0, 10.0, 5.0, "", False, 0.5),         # the llm kind's questions and its check of shown findings: stop at the budget
    ("review", False, 4.0, 4.0, 10.0, "", True, 0.25),      # the bump is at most bump_share of the budget: $1 of a $4 run
    ("review", False, 4.0, 4.8, 10.0, "", False, 0.25),     # ... not the whole bump_usd
    ("review", False, 4.0, 4.8, 10.0, "5", False, 0.25),    # ... a hosted organisation's bump too
    ("review", False, 4.0, 4.8, 10.0, "", True, 0.0),       # bump_share = 0: bump_usd alone
]] + [
    # engines side by side (one Pool): every call the bump pays gets what is left of it, not the whole bump again
    ("prove", True, 4.0, 4.0, 10.0, "", True, 0.25, True),
    ("prove_general", True, 4.0, 4.9, 10.0, "", False, 0.25, True),
])
def test_the_bump_pays_past_the_budget_only_to_finish_found_issues(tmp_path, monkeypatch, step, worth, budget_usd, spent, bump, env,
                                                                    asked, share, pool):
    """Money: a run's budget may be passed by the bump ([agent] bump_usd), only for the review of measured findings and the
    proof of a lead rated worth doing; what passed it, and for which issue, is recorded."""
    from codecop import sceptic
    monkeypatch.setenv(budget.BUMP_ENV, env)
    run = budget.Run(tmp_path, budget_usd, settings=settings(bump_usd=bump, bump_share=share),
                     pool=budget.Pool(budget_usd, 2) if pool else None)
    run.spent = spent
    past = round(max(spent + 0.4 - budget_usd, 0) - max(spent - budget_usd, 0), 6) if asked and budget_usd else 0.0
    if step != "review":
        inner = Paid()
        budget.tell(run.wrap(inner), step, 1, about="L-001", bump=worth)
        try:
            run.wrap(inner).run("p", {}, tmp_path)
        except AgentError:
            pass
        assert bool(inner.calls) == asked and run.bumped_usd == pytest.approx(past)
        if inner.calls and budget_usd:
            assert inner.calls[0][0] <= budget_usd + bump - spent - 0.15 + 1e-9 and run.spent <= budget_usd + bump + 1e-9
        assert run.bumped_for == (["L-001"] if past else [])
        for _ in range(20):     # more calls of the same kind: never past the budget and the bump, in all
            try:
                budget.tell(run.wrap(inner), step, 1, about="L-001", bump=worth)
                run.wrap(inner).run("p", {}, tmp_path)
            except AgentError:
                break
        if budget_usd:
            assert run.spent <= budget_usd + run.bump_usd + 1e-9 and run.bumped_usd <= run.bump_usd + 1e-9
        return
    (tmp_path / "app.py").write_text("x = 1\n" * 5)
    f = {"kind": "calls", "id": "c1", "finding": "C-001", "status": "verified", "site": {"file": "app.py", "line": 2},
         "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {}}}
    clear = {"input": "reachable", "use": "same", "exists": "no", "runs": "server_request", "deliberate": "no", "variants": "none",
             "value": "yes"}

    class Reviewer(Paid):
        def run(self, prompt, schema, cwd, **kw):
            self.calls.append(kw.get("max_budget_usd"))
            return AgentResult(output={"reviews": [{"id": "C-001", **{q: {"answer": a, "note": "", "evidence": "app.py:2"}
                                                                      for q, a in clear.items()}}]}, model="fake-1", cost_usd=0.4)

    inner = Reviewer()
    data = {"findings": [f]}
    got = sceptic.apply(data, tmp_path, tmp_path, {}, run.wrap(inner, "review"))
    assert (bool(inner.calls), f["outcome"]["reason"]) == (asked, "verified" if asked else "measured_not_reviewed")
    assert run.spent == pytest.approx(spent + (0.4 if asked else 0.0)) and got["cost_usd"] == (0.4 if asked else 0.0)
    assert [c["step"] for c in run.calls if c["status"] == "done"] == (["review"] if asked else [])
    assert run.bumped_usd == pytest.approx(past) and run.bumped_for == (["C-001"] if past else [])
    # the plan says the bump the run has: at most bump_share of this budget, not bump_usd whatever the budget
    est = sceptic.estimate({"agent": {"bump_usd": bump, "bump_share": share}}, None, budget_usd)
    assert est[1] == pytest.approx(run.bump_usd if budget_usd else budget.bump_of(settings(bump_usd=bump, bump_share=share)))
    # a free pass has no agent: measured, not reviewed, whatever the bump
    free = {"findings": [{**f, "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {}}}]}
    sceptic.apply(free, tmp_path, tmp_path / "free", {}, None)
    assert free["findings"][0]["outcome"]["reason"] == "measured_not_reviewed"
    # [review] over_budget_usd is the bump's older name, while [agent] bump_usd is not set
    assert budget.agent_settings(None, {"over_budget_usd": 3})["bump_usd"] == 3.0
    assert budget.agent_settings({"bump_usd": 7}, {"over_budget_usd": 3})["bump_usd"] == 7.0


@pytest.mark.parametrize("run_budget,hunt_budget,passes,caps,ledger", [
    (10.0, 3.0, 1, [3.0], ["done"]),                 # the hunt's own cap within a larger run budget
    (2.0, 3.0, 1, [1.85], ["done"]),                 # the run budget is the ceiling (less one turn)
    (0.3, 3.0, 1, [], ["not_started"]),              # less than one call needs: not started, nothing spent
    (None, 3.0, 1, [3.0], ["done"]),                 # no run ceiling: the hunt's own cap still holds
    (10.0, 3.0, 2, [3.0, 2.1], ["done", "done"]),    # two passes share the hunt's cap, each in the ledger
    (1.3, 3.0, 2, [1.15], ["done", "not_started"]),   # the run budget stops the second pass; the first pass's leads are kept
])
def test_the_hunt_spends_through_the_run_budget_and_its_own_cap(tmp_path, run_budget, hunt_budget, passes, caps, ledger):
    from codecop import hunt
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"commit": "c1"}}))
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5), billing="plan")
    inner = Paid(cost=0.9)
    st = {**hunt.SETTINGS, "budget_usd": hunt_budget, "passes": passes}
    assert [(it["kind"], it["units"]) for it in hunt.queue_items(tmp_path, st)] == [("hunt", passes)]
    if caps:
        doc = hunt.ask(tmp_path, tmp_path, run.wrap(inner, "hunt"), st)
        assert doc["passes"] == len(caps) and doc["cost_usd"] == pytest.approx(0.9 * len(caps))
        assert hunt.queue_items(tmp_path, st) == [], "a stored hunt of the same commit is never paid again"
    else:
        with pytest.raises(AgentError, match="budget reached"):
            hunt.ask(tmp_path, tmp_path, run.wrap(inner, "hunt"), st)
    assert [c[0] for c in inner.calls] == [pytest.approx(c) for c in caps] and run.spent == pytest.approx(0.9 * len(caps))
    calls = json.loads((tmp_path / budget.LEDGER_FILE).read_text())["runs"][-1]["calls"]
    assert [(c["step"], c["status"]) for c in calls] == [("hunt", s) for s in ledger]
    assert hunt.queue_items(tmp_path, {**st, "on": False}) == []


@pytest.mark.parametrize("scope,stored,own,price,basis", [
    (None, [], None, (1.04, 1.87), "prior"),             # nothing known: the shipped rate at the most a pass reads (36 files)
    (3, [], None, (0.5, 0.5), "prior"),                  # a pull request's 3 code places (5 files): never under one call's floor
    (None, [(0.72, 36)] * 5, None, (0.72, 0.72), "measured"),  # this machine's finished passes of any repository
    (None, [(0.72, 36)] * 5, (0.9, 36), (0.9, 1.35), "learned"),  # this repository's own pass first, and half again
])
def test_a_hunt_pass_is_priced_by_what_it_reads_at_what_finished_passes_cost(tmp_path, scope, stored, own, price, basis):
    from codecop import huntscope, passprice
    if scope:
        (tmp_path / huntscope.FILE).write_text(json.dumps({"key": "k", "code_places": scope, "places": {}}))
    for cost, n in stored:
        passprice.record("hunt", cost, n)
    ledger = {"runs": [{"calls": [{"step": "hunt", "status": "done", "cost_usd": own[0], "size": own[1]}]}]} if own else None
    est = budget.Estimator(settings(), ledger, tmp_path)
    assert est.per_item("hunt") == (pytest.approx(price[0]), pytest.approx(price[1]), basis)
    # a finished pass records its size in the ledger and in the store, so the next plan prices from it
    run = budget.Run(tmp_path, 10.0, settings=settings(), billing="plan")
    run.wrap(Paid(cost=0.9), "hunt").run("p", {}, tmp_path, max_budget_usd=3.5)
    assert run.calls[-1]["size"] > 0 and len(passprice._rows()) == len(stored) + 1


def test_a_pull_request_hunts_its_change_and_keeps_only_leads_in_it(tmp_path):
    from codecop import hunt, huntscope
    for f, n in (("a.py", 40), ("b.py", 40)):
        (tmp_path / f).write_text("x = 1\n" * n)
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"commit": "c1"}}))

    class Leads(Paid):
        def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
            self.calls.append(prompt)
            return AgentResult(output={"leads": [
                {"id": "H1", "vertical": "other", "scenario": "none", "title": "in the change", "why": "w", "matters": "worth_doing",
                 "confidence": "high", "write_at": "a.py:12"},
                {"id": "H2", "vertical": "other", "scenario": "none", "title": "reached from it", "why": "w", "matters": "worth_doing",
                 "confidence": "high", "write_at": "b.py:30", "more_at": ["a.py:11"]},
                {"id": "H3", "vertical": "other", "scenario": "none", "title": "elsewhere", "why": "w", "matters": "worth_doing",
                 "confidence": "high", "write_at": "b.py:5"}]}, model="fake-1", cost_usd=self.cost)
    st, agent = dict(hunt.SETTINGS), Leads()
    hunt.ask(tmp_path, tmp_path, agent, st)
    assert hunt.answered(tmp_path, st) and "## Scope" not in agent.calls[0]
    (tmp_path / huntscope.FILE).write_text(json.dumps({"key": "k1", "code_places": 1, "places": {"a.py": [[10, 14, "has changed lines", "f"]]}}))
    assert not hunt.answered(tmp_path, st), "a whole-repository hunt is not reused for a pull request: asked again, scoped"
    doc = hunt.ask(tmp_path, tmp_path, agent, st)
    assert "`a.py`: lines 10-14" in agent.calls[1] and len(hunt.queue_items(tmp_path, st)) == 0
    assert [ld["title"] for ld in doc["leads"]] == ["in the change", "reached from it"]
    assert [o["title"] for o in doc["out_of_scope"]] == ["elsewhere"]
    assert not huntscope.runs(tmp_path, ["regex"]) and huntscope.runs(tmp_path, ["transaction"])


@pytest.mark.parametrize("run_budget,prove_budget,kept,caps,ledger", [
    (10.0, 2.0, 0.0, [2.0, 1.1], ["done", "done"]),                     # the prover's own cap: the third lead is not asked
    (1.3, 5.0, 0.0, [1.15], ["done", "not_started", "not_started"]),     # the run budget is the ceiling
    (10.0, 0.4, 0.0, [], []),                                           # less than one call needs: nothing asked, nothing spent
    # money kept for the proofs: a table-size call before them, failing at its cap, spends only the rest (1.2 of 3.0)
    (3.0, 5.0, 1.8, [1.65, 0.75], ["done", "done", "not_started"]),
])
def test_the_prover_spends_through_the_run_budget_and_its_own_cap(tmp_path, run_budget, prove_budget, kept, caps, ledger):
    from codecop import hunt, prover

    class Refusing(Paid):          # every replica answer: cannot build (no sandbox is started)
        def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
            self.calls.append((max_budget_usd, timeout_s))
            return AgentResult(output={"engine": "postgres", "mode": "single", "files": {}, "notes": "", "cannot_build": "external"},
                               model="fake-1", cost_usd=self.cost)
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5), billing="plan")
    inner = Refusing(cost=0.9)
    st = {**hunt.SETTINGS, "prove_budget_usd": prove_budget, "prove_call_usd": 3.0}
    assert [(it["kind"], it["units"]) for it in prover.queue_items(tmp_path, st)] == [("prove", 1)] * st["prove_plan_leads"]
    if kept:
        class OverCap(Paid):
            def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
                self.calls.append(max_budget_usd)
                raise AgentError("error_max_budget_usd")
        run.keep("prove", kept)
        other = OverCap()
        with pytest.raises(AgentError):
            run.wrap(other, "profile").run("p", {}, tmp_path)
        assert other.calls == [pytest.approx(run_budget - kept - 0.15)] and run.spent == pytest.approx(run_budget - kept)
    purse = prover.Purse(st["prove_budget_usd"], st["prove_call_usd"])
    recs = [prover.prove_one({"id": f"H{i}", "title": "t"}, tmp_path, {}, run.wrap(inner, "prove"), purse, None, st, None) for i in range(3)]
    assert [c[0] for c in inner.calls] == [pytest.approx(c) for c in caps]
    assert run.spent == pytest.approx(0.9 * len(caps) + (run_budget - kept if kept else 0.0)) and purse.spent == pytest.approx(0.9 * len(caps))
    assert all(r["verdict"] == "could_not_build" for r in recs)
    calls = json.loads((tmp_path / budget.LEDGER_FILE).read_text())["runs"][-1]["calls"] if ledger else []
    assert [(c["step"], c["status"]) for c in calls if c["step"] == "prove"] == [("prove", s) for s in ledger]
    assert prover.queue_items(tmp_path, {**st, "prove": False}) == [] and prover.queue_items(tmp_path, {**st, "on": False}) == []


@pytest.mark.parametrize("run_budget,general_budget,prove_budget,caps,ledger", [
    (10.0, 3.0, 2.0, [3.0, 2.0, 1.1], ["done"] * 3),                  # each its own cap: the prover's third lead is not asked
    (1.3, 3.0, 5.0, [1.15], ["done"] + ["not_started"] * 3),          # the run budget is the ceiling of the pass and the prover
])
def test_the_general_pass_and_its_prover_spend_through_the_run_budget_and_their_own_caps(tmp_path, run_budget, general_budget,
                                                                                         prove_budget, caps, ledger):
    from codecop import generalhunt, generalprove, prover

    class Refusing(Paid):          # every function-run answer: cannot build (nothing runs)
        def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
            self.calls.append((max_budget_usd, timeout_s))
            return AgentResult(output={"leads": []} if schema is generalhunt.SCHEMA else {"notes": "", "cannot_build": "two processes"},
                               model="fake-1", cost_usd=self.cost)
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"commit": "c1"}}))
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5), billing="plan")
    inner = Refusing(cost=0.9)
    st = {**generalhunt.settings_of(None), "general_budget_usd": general_budget, "general_prove_budget_usd": prove_budget,
          "general_prove_call_usd": 3.0}
    assert [(it["kind"], it["units"]) for it in generalhunt.queue_items(tmp_path, st) + generalprove.queue_items(tmp_path, st)] \
        == [("hunt_general", 1)] + [("prove_general", 1)] * st["general_prove_plan_leads"]
    generalhunt.ask(tmp_path, tmp_path, run.wrap(inner, "hunt_general"), st)
    assert generalhunt.queue_items(tmp_path, st) == [], "a stored general pass of the same commit is never paid again"
    purse = prover.Purse(st["general_prove_budget_usd"], st["general_prove_call_usd"])
    recs = [generalprove.prove_one({"id": f"G{i}", "title": "t"}, tmp_path, tmp_path, run.wrap(inner, "prove_general"), purse, st, None)
            for i in range(3)]
    assert [c[0] for c in inner.calls] == [pytest.approx(c) for c in caps] and run.spent == pytest.approx(0.9 * len(caps))
    assert all(r["verdict"] == "could_not_build" for r in recs)
    calls = json.loads((tmp_path / budget.LEDGER_FILE).read_text())["runs"][-1]["calls"]
    assert [c["status"] for c in calls] == ledger
    assert generalhunt.queue_items(tmp_path, {**st, "general": False}) == [] and generalprove.queue_items(tmp_path, {**st, "on": False}) == []


@pytest.mark.parametrize("run_budget,spent,bump,proved,cost,fixed,reserve", [
    (10.0, 7.5, 0.0, ["H1", "H2"], 0.9, 0, 0.0),     # the plan's proofs are done: two more (about 0.9 each) and one review call fit in 2.5
    (10.0, 9.5, 0.0, [], 0.9, 0, 0.0),               # less than one proof is left: none, each lead says so with the numbers
    (10.0, 9.5, 2.0, ["H1", "H2"], 0.9, 0, 0.0),     # leads rated worth doing go past the budget by the bump, and no further
    (10.0, 9.5, 10.0, ["H1", "H2", "H3"], 0.9, 0, 0.0),
    # 10 measured findings wait for the review: its share (one call at least) is kept from the proofs, bump included,
    # even when the proofs cost more than their estimate
    (10.0, 8.0, 2.0, ["H1", "H2", "H3"], 1.5, 10, 0.0),
    # the review's reserve, kept since the plan for what is headed for a finding (sceptic.reserve): one more proof, not two,
    # and the reserve is still kept after them for the top-ups that follow
    (10.0, 7.5, 0.0, ["H1"], 0.9, 0, 1.5),
])
def test_more_proofs_only_while_the_run_has_money_for_one(tmp_path, monkeypatch, run_budget, spent, bump, proved, cost, fixed, reserve):
    from codecop import hunt, prover, provemore
    (tmp_path / "app.py").write_text("x = 1\n" * 30)
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"root": str(tmp_path), "commit": "c1"}}))
    leads = [{"id": f"H{i}", "vertical": "read_modify_write", "scenario": "none", "title": f"lost update {i}", "read_at": f"app.py:{i}",
              "write_at": f"app.py:{i + 10}", "why": "w", "matters": "worth_doing", "confidence": "high"} for i in range(1, 4)]
    (tmp_path / "l.json").write_text(json.dumps({"leads": leads}))
    hunt.from_file(tmp_path, tmp_path, tmp_path / "l.json", hunt.SETTINGS)
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5, bump_usd=bump, bump_share=0), billing="plan")
    run.spent = spent
    budget.keep_review(run, {"reserve_low_usd": reserve})
    monkeypatch.setattr(cli, "RUN", run)
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda agent: Paid())

    (tmp_path / "kinds").mkdir()
    (tmp_path / "kinds" / "transaction.json").write_text(json.dumps({"findings": [{"id": f"t{i}", "outcome": {"state": "fixed"}}
                                                                                  for i in range(fixed)]}))

    def fake_run(root, out_dir, runner, st, *, only=None, **kw):     # each lead's calls, capped as BudgetRunner caps them
        doc = prover.load(out_dir)
        for ld in prover.pick(out_dir, st, only)[0]:
            run.add({"step": "prove", "status": "done",
                     "cost_usd": min(cost, max(run.left("prove") + run.bump_for("prove", True), 0.0))})
            doc["leads"][prover.key_of(ld, "")] = {"lead": ld["id"], "verdict": "not_reproduced", "why": "fake"}
        prover.save(out_dir, doc)
    monkeypatch.setattr(prover, "run", fake_run)
    assert provemore.stage(tmp_path, tmp_path, False, "claude", log=lambda t: None) == proved
    assert run.spent <= run_budget + bump
    assert not fixed or run_budget + bump - run.spent >= 0.5, "the review is left one call at least (min_call_usd)"
    assert run.kept() == pytest.approx(reserve) and (run.left() or 0.0) + reserve <= run_budget - run.spent + 1e-9
    left = prover.load(tmp_path).get("left") or {}
    assert all("the run's budget had" in left[ld["id"]] for ld in leads if ld["id"] not in proved)


@pytest.mark.parametrize("run_budget,spent,kept,pending,done,cap", [
    (4.0, 0.7, 1.2, 0.0, False, 1.95),  # the plan left the pass out at its estimate; what the earlier passes did not spend pays a smaller one
    (4.0, 0.7, 1.2, 0.8, False, 1.15),  # the plan's chosen questions still under way keep theirs first
    (4.0, 0.7, 1.2, 0.8, True, 1.95),   # ... answered (after the review, Run.asks_done): their estimates keep nothing
    (2.0, 0.7, 1.0, 0.0, False, None),  # what is free is under the pass's smallest size: not asked, and said with the numbers
])
def test_leftover_budget_asks_a_pass_the_plan_left_out(tmp_path, monkeypatch, run_budget, spent, kept, pending, done, cap):
    from codecop import generalcli, generalhunt
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"commit": "c1"}}))
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5), billing="plan")
    run.spent = spent
    run.asks_done = done
    budget.keep_review(run, {"reserve_low_usd": kept})
    run.plan = {"queue": [budget.item("hunt_general", "hunt_general"),
                          *([{**budget.item("statement", "s1"), "fits": True, "est_low_usd": pending, "est_high_usd": pending}] if pending else [])]}
    inner = Paid(cost=0.3)
    said = []
    monkeypatch.setattr(cli, "RUN", run)
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda agent: inner)
    monkeypatch.setattr(generalcli, "_say", said.append)
    monkeypatch.setattr(generalhunt, "ask", lambda root, out_dir, runner, st, log=None: runner.run("p", {}, root,
                                                                                                    max_budget_usd=st["general_budget_usd"]))
    generalcli._hunt(tmp_path, tmp_path, {"hunt_general": set()}, True, "claude", generalhunt.settings_of(None))
    assert [c[0] for c in inner.calls] == ([pytest.approx(cap)] if cap else [])
    assert cap or any("under its smallest pass" in t for t in said)


@pytest.mark.parametrize("run_budget,measured,planned_tier,real_tier,kept", [
    (4.0, 10, 0.72, 0.54, 1.12 - 0.72 + 0.54),    # fewer tier leads than the plan's prior: the rest goes back to the run
    (4.0, 10, 0.72, 0.90, 1.12 - 0.72 + 0.90),    # more: kept before the proofs' extras spend it
    (4.0, 40, 0.72, 0.90, 2.00),                  # never more than reserve_share of the budget
    (1.0, 0, 0.72, 0.0, 0.50),                    # nothing to read yet: one call at least, never the whole budget
])
def test_review_reserve_follows_the_likely_tiers_real_leads(tmp_path, monkeypatch, run_budget, measured, planned_tier, real_tier, kept):
    from codecop import generalcli, likely, provemore, sceptic
    run = budget.Run(tmp_path, run_budget, settings=settings(min_call_usd=0.5), billing="plan")
    plan_keep = sceptic.reserve(None, {"runs": []}, measured, 0.5, run_budget, planned_tier)
    budget.keep_review(run, {"reserve_low_usd": plan_keep, "reserve_tier_usd": planned_tier})
    monkeypatch.setattr(cli, "RUN", run)
    monkeypatch.setattr(generalcli, "_say", lambda t: None)
    monkeypatch.setattr(likely, "money", lambda out_dir, cfg, ledger=None: real_tier)
    monkeypatch.setattr(provemore, "to_review", lambda out_dir: measured)
    generalcli._keep_tier(tmp_path, tmp_path)
    assert run.review_reserve == pytest.approx(kept) and run.kept() == pytest.approx(kept)
    assert run.left() == pytest.approx(run_budget - kept) and kept <= run_budget * 0.5 + 1e-9


def test_rank_stops_at_the_budget_and_lists_what_it_did_not_ask(tmp_path):
    inv = inventory([site(n) for n in range(12)])
    plan = rank.plan(inv, "clickhouse", depth="app", batch_size=4)
    run = budget.Run(tmp_path, 2.2, settings=settings(min_call_usd=0.5), billing="plan")
    runner = run.wrap(FakeRunner(cost=1.0))
    result = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1,
                           max_budget_usd=run.left(), tell=runner.tell)
    done = [b for b in result["batches"] if b["status"] == "done"]
    assert len(done) == 2 and run.spent == 2.0 and {b["reason"] for b in result["batches"] if b["status"] != "done"} == {"budget"}
    # the next run continues from the stored answers: only the batch that was not asked is asked
    again = FakeRunner()
    rank.run_plan(inv, tmp_path, again, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    assert len(again.prompts) == 1


def test_an_old_batch_store_is_migrated_per_statement_and_kept(tmp_path):
    inv = inventory([site(n) for n in range(4)])
    plan = rank.plan(inv, "clickhouse", depth="app", batch_size=4)
    store_dir = tmp_path / "rank_batches"
    store_dir.mkdir()
    old = {"schema_version": 1, "key": "abc", "status": "done", "ids": ["s000", "s001", "s002", "s003"],
           "sql_hashes": {"s000": "h000", "s001": "h001", "s002": "h002", "s003": "h003"}, "labels": {"s000": "Q-007"},
           "finished_at": "2026-11-20T10:00:00+00:00", "engine_version": "25.8", "question": {"engine": "clickhouse", "top": 10, "flavor": ""},
           "agent": {"cost_usd": 1.0}, "output": {
               "candidates": [{"id": "s000", "title": "slow", "severity": "high", "confidence": "high", "causes": [], "assumptions": [],
                               "baseline_sql": "SELECT a FROM t0", "params": [], "tables": ["t0"], "variants": []}],
               "table_definitions": [{"name": "t0", "create_sql": "CREATE TABLE t0 (a Int8) ENGINE = MergeTree ORDER BY a", "inferred": False, "basis": ""}],
               "rejected": [{"id": "s001", "code": "small_table", "detail": "tiny"}, {"id": "s002", "code": "one_off", "detail": "script"}]}}
    (store_dir / "batch-abc.json").write_text(json.dumps(old))
    runner = FakeRunner()
    got = rank.run_plan(inv, tmp_path, runner, plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    asked = [line[4:] for p in runner.prompts for line in p.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")]
    assert asked == ["s003"], "the batch said nothing about s003 (it was capped at --top): only that one is asked"
    assert {c["id"]: c["finding"] for c in got["candidates"]}["s000"] == "Q-007", "the old label stays"
    assert {r["id"]: r["code"] for r in got["rejected"]}["s001"] == "small_table"
    assert any(d["name"] == "t0" for d in got["table_definitions"])
    assert (store_dir / "batch-abc.json").exists()
    migrated = [v for v in json.loads((tmp_path / verdicts.FILE).read_text())["verdicts"].values() if v.get("migrated_from") == "abc"]
    assert len(migrated) == 3


def test_the_only_question_is_asked_over_the_budget_on_a_terminal():
    p = {"over_budget": True, "est_low_usd": 190.0, "est_high_usd": 380.0, "budget_usd": 50.0, "fit_items": 830, "items": 6200}
    lines = []
    for answer, choice in (("", "budget"), ("a", "all"), ("n", "none"), ("x", "budget")):
        assert budget.over_budget_choice(p, "plan", ask=True, read=lambda _: answer, write=lines.append) == choice
    assert any("[Enter] spend $50.00 in value order: about 830 of 6,200 items" in x for x in lines) and any("usage $190.00–380.00" in x for x in lines)
    asked = []
    assert budget.over_budget_choice(p, "plan", ask=False, read=lambda _: asked.append(1) or "n") == "budget", "CI, --yes: never asked"
    assert budget.over_budget_choice({**p, "over_budget": False}, "plan", ask=True, read=lambda _: asked.append(1) or "n") == "budget"
    assert asked == []


@pytest.mark.parametrize("cfg,typed,need,budget_usd,capped", [
    # a pull request's budget scales with its change (prbudget.py): clamped to [pr_budget_usd, pr_budget_cap_usd]
    ({}, False, 11.4, 11.4, False),                                     # raised to what reading the change once needs
    ({}, False, 19.0, 15.0, True),                                      # cut to the cap
    ({}, False, 3.1, 5.0, False),                                       # a small change keeps the floor
    ({}, False, None, 5.0, False),                                      # nothing to read: the floor
    ({"pr_budget_scale": False}, False, 19.0, None, False),            # switch off: no rule, pr_budget_usd
    ({"pr_budget_cap_usd": 8.0, "pr_budget_usd": 6.0}, False, 9.0, 8.0, True),
    ({}, True, 19.0, None, False),                                      # an explicit --budget always wins
])
def test_pull_request_budget_scales_with_the_change(monkeypatch, cfg, typed, need, budget_usd, capped):
    from codecop import prbudget
    for name in (prbudget.ENV_FLOOR, prbudget.ENV_CAP, prbudget.ENV_SCALE):
        monkeypatch.delenv(name, raising=False)
    rule = prbudget.rule(budget.agent_settings(cfg), typed=typed, changed=True)
    if budget_usd is None:
        assert rule is None
        return
    got = prbudget.choose(need, rule["floor_usd"], rule["cap_usd"])
    assert got["budget_usd"] == budget_usd and got["capped"] is capped
    monkeypatch.setenv(prbudget.ENV_SCALE, "0")     # a hosted job's switch, off
    assert prbudget.rule(budget.agent_settings(cfg), typed=False, changed=True) is None


def test_budget_settings_and_the_budget_flag():
    s = budget.agent_settings({"budget_usd": 20, "items_per_call": {"rank": 10}, "concurrency": 2})
    # Other tests can register finding and architecture steps before the built-in defaults are checked.
    builtin = {k: v for k, v in s["items_per_call"].items() if not k.startswith(("kind_", "arch_")) and k not in ("hunt", "prove", "hunt_general", "prove_general", "hunt_checklist", "finder_ask")}
    assert s["budget_usd"] == 20.0 and builtin == {"rank": 10, "observed": 20, "scenario": 20, "assemble": 6, "loops": 12, "groups": 8} \
        and s["concurrency"] == 2
    assert budget.agent_settings(None)["budget_usd"] == 50.0 and budget.agent_settings(None)["pr_budget_usd"] == 5.0
    assert budget.agent_settings({"budget_usd": "none"})["budget_usd"] is None
    with pytest.raises(ValueError):
        budget.agent_settings({"concurrency": -1})
    assert budget.parse_budget("20") == (True, 20.0) and budget.parse_budget("none") == (True, None) and budget.parse_budget(None) == (False, None)
    with pytest.raises(ValueError):
        budget.parse_budget("lots")


def test_the_lines_say_usage_on_a_plan_login_and_cost_on_an_api_key_and_read_in_a_plain_log(tmp_path):
    est = budget.Estimator(settings())
    p = budget.plan([budget.item("statement", f"s{i}", path=i < 3) for i in range(10)], 50.0, est, concurrency=6,
                    items_per_call=budget.ITEMS_PER_CALL)
    before = "\n".join(budget.plan_lines(p, "plan", pulled=False, budget_basis="default", cached=4))
    assert "statements" in before and "$0.30–0.60" in before and "answered before       4" in before
    assert "plan login: usage, not billed per token" in before and "request paths first" in before
    assert "billed to the API key" in "\n".join(budget.plan_lines(p, "api_key", pulled=True))
    run = budget.Run(tmp_path, 50.0, billing="plan")
    run.add({"step": "rank", "items": 10, "status": "done", "cost_usd": 0.41})
    line = budget.progress_line(run, 10, 10)
    assert line == "Ask   1 call done   usage ≈ $0.41 of $50.00 · judged 10/10" and "\x1b" not in line
    findings = {"findings": [{"status": "verified", "measured": {"share_of_read_bytes": 0.724}}, {"status": "unverified"}]}
    left = [dict(i, est_low_usd=0.03, est_high_usd=0.06) for i in p["queue"][:2]]
    s = budget.summary(run, p, findings, left, pulled=True, reused_items=4)
    assert s["verified_fixes"] == 1 and s["cost_per_verified_fix_usd"] == 0.41 and s["cost_per_judged_item_usd"] == 0.041
    assert s["reads_covered_by_verified_fixes"] == 0.724 and s["not_asked"]["items"] == 2 and s["not_asked_items"][0]["next_step"] == "ask_agent_to_rank"
    after = "\n".join(budget.after_lines(s))
    assert "usage ≈ $0.41 of $50.00 (est. at API rates)" in after and "$0.41 per verified fix" in after
    assert "72.4% of measured database reads" in after and "not asked yet 2" in after
    api = budget.Run(tmp_path, 50.0, billing="api_key")
    api.add({"step": "rank", "items": 1, "status": "done", "cost_usd": 1.0})
    assert "cost $1.00 of $50.00 (billed to the API key)" in "\n".join(budget.after_lines(budget.summary(api, p, None, [], pulled=False)))
    assert "blocked" not in (before + after).lower()


def _repo(tmp_path, n=12):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    inv = {**inventory([site(i) for i in range(n)]), "repo": {"name": "demo", "commit": "abc"}, "version_evidence": [],
           "summary": {"files_scanned": 5, "sites": n, "sites_in_tests": 0, "tables_defined": 0, "by_engine": {"clickhouse": n},
                       "by_language": {"python": n}},
           "generated_at": "2026-11-29T10:00:00+00:00",
           "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": n}]}
    return out, inv


def _patch(monkeypatch, out, inv, runner, calls):
    """discover writes the inventory; rank is real (with the fake agent); profile, bench and report write small files."""
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    monkeypatch.setattr(cli, "_require_sandbox", lambda root, inv, engine, option: {"version": "25.8", "requested": "", "source": "", "note": "",
                                                                                     "changed": False})
    runner.billing_note = lambda: "fake billing"

    def discover(**kw):
        calls.append("discover")
        (out / "inventory.json").write_text(json.dumps(inv))

    def profile(**kw):
        calls.append("profile")
        rank_data = json.loads((out / "rank.json").read_text())
        (out / "profile.json").write_text(json.dumps({"generated_at": "2026-11-29T10:01:00+00:00", "agent": {"cost_usd": 0},
                                                      "tables": [{"name": d["name"], "rows": 10, "basis": "agent"}
                                                                 for d in rank_data["table_definitions"]]}))

    def bench(**kw):
        calls.append("bench")
        (out / "bench.json").write_text(json.dumps({"generated_at": "2026-11-29T10:02:00+00:00", "engine": "clickhouse", "server_version": "25.8",
                                                    "scales": [], "summary": {"nothing_benchmarked": False}}))

    def report(**kw):
        calls.append("report")
        rank_data = json.loads((out / "rank.json").read_text()) if (out / "rank.json").exists() else {"candidates": []}
        after = cli._budget_after(out)         # as the real report does: the last summary goes into findings.json
        (out / "findings.json").write_text(json.dumps({"generated_at": "2026-11-29T10:03:00+00:00", "findings": [
            {"finding": c["finding"], "status": "verified" if i == 0 else "unverified"} for i, c in enumerate(rank_data["candidates"])],
            **({"agent_budget": after} if after else {})}))

    for name, fn in (("discover", discover), ("profile", profile), ("bench", bench), ("report", report)):
        monkeypatch.setattr(cli, name, fn)
    # the fake discover records its call in this process (the real one runs in a forked process of its own)
    from codecop import multi
    monkeypatch.setattr(multi, "_in_own_process", lambda fn, **kw: fn(**kw))


def test_scan_plan_spends_nothing(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path)
    runner, calls = FakeRunner(), []
    _patch(monkeypatch, out, inv, runner, calls)
    got = CliRunner().invoke(cli.app, ["scan", str(tmp_path), "--out", str(out), "--plan"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert runner.prompts == [] and calls == ["discover"] and not (out / budget.LEDGER_FILE).exists()
    assert "Plan   what rules cannot judge" in got.output and "statements" in got.output and "Nothing was spent" in got.output
    plan = json.loads((out / budget.PLAN_FILE).read_text())
    # each reading pass first (the two hunts, the checklist), then a proof per lead of either pass, alternating best first,
    # then the table sizes (hunt.py, prover.py, generalhunt.py, generalprove.py, checklist.py)
    assert plan["items"] == 22 and [i["kind"] for i in plan["queue"]] == ["hunt", "hunt_general", "hunt_checklist"] \
        + ["prove", "prove_general"] * 3 + ["table_profile"] + ["statement"] * 12
    assert all(i["next_step"] == "ask_agent_to_rank" for i in plan["queue"][10:])


def test_scan_no_agent_is_a_free_look_that_lists_every_item_with_its_estimate(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path)
    runner, calls = FakeRunner(), []
    _patch(monkeypatch, out, inv, runner, calls)
    got = CliRunner().invoke(cli.app, ["scan", str(tmp_path), "--out", str(out), "--no-agent", "--no-upload"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert runner.prompts == [] and "rank" not in calls and "profile" not in calls and calls[-1] == "report"
    after = json.loads((out / budget.PLAN_FILE).read_text())["after"]
    assert after["no_agent"] and after["spent_usd"] == 0 and after["not_asked"]["items"] == 13
    assert after["not_asked"]["by_kind"]["statement"] == {"items": 12, "est_low_usd": 0.36, "est_high_usd": 0.72, "next_step": "ask_agent_to_rank"}
    assert "not asked yet 13" in got.output


@pytest.mark.parametrize("stage,fail", [
    ("bench", "exit"),          # no sandbox image, a refused setting: an Exit inside a stage that once ended the scan
    ("profile", "crash"),
])
def test_only_discover_ends_the_scan_any_other_stage_could_not_finish_and_the_report_is_written(tmp_path, monkeypatch, stage, fail):
    import typer
    out, inv = _repo(tmp_path, 12)
    runner, calls = FakeRunner(cost=0.3), []
    _patch(monkeypatch, out, inv, runner, calls)

    def broken(**kw):
        calls.append(stage)
        if fail == "exit":
            raise typer.Exit(1)
        raise RuntimeError("boom")
    monkeypatch.setattr(cli, stage, broken)
    got = CliRunner().invoke(cli.app, ["scan", str(tmp_path), "--out", str(out), "--no-upload", "--budget", "6"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert stage in calls and calls[-1] == "report" and (out / "findings.json").exists()
    rows = {r["name"]: r for r in json.loads((out / "stages.json").read_text())["stages"]}
    assert rows[stage]["state"] == "could_not_finish" and rows["rank"]["state"] == "finished"
    assert any(i["reason"] for i in json.loads((out / "incomplete.json").read_text())["steps"])


def test_scan_spends_the_budget_in_value_order_then_the_next_scan_asks_nothing(tmp_path, monkeypatch):
    out, inv = _repo(tmp_path, 12)
    runner, calls = FakeRunner(cost=0.3), []
    _patch(monkeypatch, out, inv, runner, calls)
    args = ["scan", str(tmp_path), "--out", str(out), "--no-upload", "--budget", "0.6"]
    got = CliRunner().invoke(cli.app, args, env={"COLUMNS": "200"})          # no terminal: never asked, the budget is spent
    assert got.exit_code == 0, got.output
    assert "the budget covers about" in got.output and "Ask   1 call done" in got.output
    data = json.loads((out / "rank.json").read_text())
    not_asked = [b for b in data["batches"] if b.get("key") == "not-asked"]
    assert not_asked and not_asked[0]["reason"] == "budget"
    after = json.loads((out / "findings.json").read_text())["agent_budget"]
    assert after["spent_usd"] <= 0.6 and after["not_asked"]["items"] > 0
    left = [i for i in after["not_asked_items"] if i["kind"] == "statement"]
    assert left and all(i["next_step"] == "ask_agent_to_rank" and i["est_high_usd"] == 0.06 for i in left)
    asked_first = len(runner.prompts)

    # within a budget that covers the rest: only the queries not asked yet are asked
    got = CliRunner().invoke(cli.app, args[:-2], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert len(runner.prompts) > asked_first
    total = len(runner.prompts)
    # unchanged: nothing is asked, nothing is paid
    got = CliRunner().invoke(cli.app, args[:-2], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert len(runner.prompts) == total and "not asked 0" in got.output
    ledger = json.loads((out / budget.LEDGER_FILE).read_text())
    assert sum(c.get("cost_usd", 0) for c in ledger["runs"][-1]["calls"]) == 0
    # the bundle carries the budget's summary for the console
    from codecop import client
    bundle, _ = client.build_bundle(out)
    assert bundle["agent"]["budget"]["spent_usd"] == 0 and "agent_budget" not in (bundle.get("findings") or {})


def _bench(findings, generated="2026-11-29T10:00:00+00:00", **extra):
    return {"generated_at": generated, "engine": "postgres", "scales": [{"fraction": 1.0, "findings": findings,
                                                                          "tables": [{"name": "t", "ok": True}]}], **extra}


def _finding(name, bytes_, verdicts=()):
    return {"finding": name, "baseline": {"ok": True, "read_bytes": bytes_}, "variants": [{"verdict": v} for v in verdicts]}


# ---- from test_budget_topup -----------------------------------------------------------------------------------


def _plan(n_statements=10, fit=4, loops=2):
    items = [budget.item("statement", f"s{i}", label=f"f.py:{i}") for i in range(n_statements)]
    items += [budget.item("loop", f"l{i}", label=f"g.py:{i}") for i in range(loops)]
    for i, it in enumerate(items):
        it.update(est_low_usd=0.30, est_high_usd=0.60, order=i, fits=(it["kind"] == "loop" or i < fit))
    return {"queue": items, "over_budget": True, "fit_low_usd": 1.8, "fit_high_usd": 3.6, "est_low_usd": 3.6, "est_high_usd": 7.2}


class _Run:
    def __init__(self, calls):
        self.calls = calls

    def spent_by_step(self):
        out = {}
        for c in self.calls:
            out[c["step"]] = out.get(c["step"], 0.0) + c["cost_usd"]
        return out


def test_top_up_prices_at_what_batches_cost_and_keeps_room_for_the_rest():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}])   # $0.10 a statement, not $0.45
    # $2.00 left: the 2 loops expect $0.90 and one call's overhead $0.15 is kept: $0.95 buys 9 statements at $0.10, 6 are left
    got = budget.top_up(p, run, 2.00, settings={"call_usd_high": 0.15})
    assert [it["ref"] for it in got] == ["s4", "s5", "s6", "s7", "s8", "s9"]
    assert all(it["fits"] and it["topped_up"] for it in got)
    assert budget.top_up(p, run, 2.00, settings={"call_usd_high": 0.15}) == []      # nothing left to ask


@pytest.mark.parametrize("parts,keep,amount", [
    # 9 questions in two steps (rank, table sizes) est. $0.30-0.68, the review keeps $0.66: was $1 (0.34 left, nothing asked)
    ([{"key": "statements", "count": 9, "est_low_usd": 0.30, "est_high_usd": 0.68, "calls": 2}], 0.66, 3),
    # the measured gains' reviews are paid from the review's reserve, not twice; one proof call's minimum
    ([{"key": "reviews", "count": 20, "est_low_usd": 0.6, "est_high_usd": 1.2}, {"key": "proofs", "count": 2, "est_low_usd": 1.0,
      "est_high_usd": 2.0}], 0.9, 4),
])
def test_a_top_up_is_priced_so_its_calls_can_start_after_the_review_reserve(parts, keep, amount):
    from codecop import topup
    assert topup.price(parts, keep, 0.5) == amount
    assert topup.steps(parts, None, keep, 0.5)[-1] == {"budget_usd": amount, "buys": {p["key"]: p["count"] for p in parts}, "all": True}
    # the plan says honestly that the old amount's room after the reserve starts no call
    items = [budget.item("statement", f"s{i}") for i in range(9)]
    p = budget.plan(items, 1.0, budget.Estimator(settings()), concurrency=6, items_per_call=budget.ITEMS_PER_CALL, reserve=(0.66, 0.66))
    assert p["fit_items"] == 0


def test_top_up_without_room_asks_nothing():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}])
    assert budget.top_up(p, run, 0.9, settings={"call_usd_high": 0.15}) == []
    assert budget.top_up(p, run, None) == []


def test_expected_spend_is_the_middle_not_the_high_end():
    assert budget.expected_spend(_plan()) == 2.7
    assert budget.expected_spend({"over_budget": False, "est_low_usd": 2.94, "est_high_usd": 6.38}) == 4.66


def test_pool_room_counts_what_other_engines_committed_and_have_not_spent():
    pool = budget.Pool(7.0, 2)
    pool.commit(4.0)            # engine A expects $4
    pool.add(spent=1.0)         # A spent $1 of it
    pool.commit(1.5)            # engine B expects $1.50
    # B's room: 7 - 1 spent - A's 3 still to spend = 3
    assert pool.room_for(1.5, 0.0) == 3.0
    pool.add(reserved=2.0)      # a call of A's holds $2 of its share: B's room is unchanged (held once, not twice)
    assert pool.room_for(1.5, 0.0) == 3.0
    pool.add(reserved=-2.0)
    pool.release(4.0)           # A asked everything: its unspent commitment is free
    assert pool.room_for(1.5, 0.0) == 6.0


@pytest.mark.parametrize("budget_usd,demands,share,first,left", [
    # two engines share one plan: the measured wins' reviews first (each engine's first at a call), the rest by weight
    (10.0, {"a": {"wins": [0.9], "per_review": 0.05, "weight": 9}, "b": {"wins": [1.0, 0.5], "per_review": 0.05, "weight": 1}},
     {"a": 8.555, "b": 1.445}, {"a": 0.5, "b": 0.55}, {"a": 0, "b": 0}),
    # an engine with no wins and most weight cannot take the other's wins' money
    (1.0, {"a": {"wins": [], "weight": 100}, "b": {"wins": [1.0], "per_review": 0.05, "weight": 0}},
     {"a": 0.5, "b": 0.5}, {"a": 0.0, "b": 0.5}, {"a": 0, "b": 0}),
    # more wins than the budget: the best that fit are kept, the rest said as left (never a reserve for all and no review)
    (0.6, {"a": {"wins": [0.2, 0.9], "per_review": 0.5, "weight": 1}, "b": {"wins": [0.8], "per_review": 0.5, "weight": 1}},
     {"a": 0.55, "b": 0.05}, {"a": 0.5, "b": 0.0}, {"a": 1, "b": 1}),
])
def test_one_plan_per_scan_reviews_measured_wins_first(budget_usd, demands, share, first, left):
    from codecop import scanplan
    got = scanplan.split(budget_usd, demands, floor=0.5)
    assert {e: round(g["share"], 3) for e, g in got.items()} == share
    assert {e: round(g["review_first"], 3) for e, g in got.items()} == first
    assert {e: g["wins_left"] for e, g in got.items()} == left


def _size_plan(steps_usd: dict, wins=(0.5, 1.0), whole_repo_usd=40.0, budget_usd=None):
    """A size plan (sizeplan.combine) of two engines from {area n: (low, high)}, split over the engines."""
    from codecop import sizeplan
    areas = [{"n": n, "path": f"svc/a{n}", "keys": [], "entry_points": 10, "statements": 5, "files": [], "plan_files": 0, "heat": 1.0}
             for n in sorted(steps_usd)]
    half = lambda r: [r[0] / 2, r[1] / 2]       # noqa: E731
    part = {"areas": {str(n): {"est": half(r), "questions": 2, "problems": 1, "wins": 0} for n, r in steps_usd.items()},
            "wins": {"n": 2, "est": half(wins)}, "shared": [0.0, 0.0], "rest": {"est": [1.0, 2.0], "questions": 3, "problems": 0}}
    return sizeplan.combine({"a": part, "b": part}, areas, budget_usd, {"scan": {"whole_repo_usd": whole_repo_usd}})


@pytest.mark.parametrize("steps_usd,budget_usd,done,size,steps,partly", [
    # the whole plan's upper estimate within [scan] whole_repo_usd: small, the whole repository as before
    ({1: (4, 6), 2: (3, 5)}, 10.0, set(), "small", ["wins", "area-1", "area-2", "rest"], None),
    # large: in step order, depth first: the wins, area 1 whole, then what is left inside area 2 only
    ({1: (4, 6), 2: (3, 5), 3: (20, 30)}, 8.0, set(), "large", ["wins", "area-1", "area-2"], 2),
    # the busiest area larger than the budget: the wins, then part of area 1; never a question in area 2
    ({1: (20, 30), 2: (1, 2), 3: (20, 30)}, 10.0, set(), "large", ["wins", "area-1"], 1),
    # a later scan of the same out dir: the steps done are not paid again
    ({1: (4, 6), 2: (3, 5), 3: (20, 30)}, 5.0, {"wins", "area-1"}, "large", ["area-2", "area-3"], 3),
    # less than one call left after whole areas: nothing in part
    ({1: (4, 6), 2: (20, 30), 3: (20, 30)}, 6.0, set(), "large", ["wins", "area-1"], None),
])
def test_size_plan_spends_in_step_order_and_never_past_the_budget(steps_usd, budget_usd, done, size, steps, partly):
    from codecop import sizeplan
    plan = _size_plan(steps_usd)
    assert plan["size"] == size
    got = sizeplan.covers(plan, budget_usd, done)
    assert got["steps"] == steps and got["partly"] == partly
    whole = [s for s in plan["steps"] if s["key"] in got["steps"] and s.get("n") != partly and s["key"] not in done]
    assert sum(sizeplan.mid(s) for s in whole) <= budget_usd + 1e-9       # the whole steps chosen fit the budget


@pytest.mark.parametrize("ledger_calls,low,high", [
    # no assemble call yet: 10 statements ranked at $0.01-0.02 each, plus [scan] assembled_share 0.25 of them (3) at the
    # assemble prior $0.10-0.40 at [agent] assemble_fast_share 0.6 (fast tier first, asmcascade.py): $0.06-0.24 each;
    # the step never omits the statements it will write out from their builders
    ([], 0.28, 0.92),
    # this repository's ledger: 1 assembled per 4 ranked (3 of 10) at its own price per assembled statement ($0.16-0.30)
    ([{"step": "rank", "items": 40, "cost_usd": 0.6}, {"step": "assemble", "items": 10, "cost_usd": 2.0}], 0.58, 1.1),
])
def test_a_step_estimate_holds_the_statements_built_at_run_time(tmp_path, ledger_calls, low, high):
    from codecop import budget, sizeplan
    st = {**budget.agent_settings(None), "cost_per_item_usd_low": 0.01, "cost_per_item_usd_high": 0.02}
    ledger = {"runs": [{"calls": [{**c, "status": "done"} for c in ledger_calls]}]} if ledger_calls else None
    est = budget.Estimator(st, ledger, tmp_path)
    lo, hi = est.per_item("rank")[:2]
    items = [{"kind": "statement", "ref": f"s{i}", "file": "svc/a.py", "line": i, "est_low_usd": lo, "est_high_usd": hi}
             for i in range(10)]
    areas = [{"n": 1, "path": "svc", "keys": [], "sites": [f"s{i}" for i in range(10)], "entry_points": 1, "statements": 10,
              "files": [], "plan_files": 0, "heat": 1.0}]
    part = sizeplan.engine_part(tmp_path, items, est, {"call_sites": []}, areas, {"hunt": {"on": False}}, owner=False)
    got = part["areas"]["1"]
    assert got["assembled_expected"] == 3
    assert (round(got["est"][0], 2), round(got["est"][1], 2)) == (low, high)


def test_size_plan_contract_bundle_and_runner_step():
    # the plan the bundle carries (coverage.repository.checked.plan) and the step a top-up hands the runner (--area)
    import re
    from pathlib import Path
    from codecop import sizeplan
    root = Path(__file__).resolve().parents[2] / "schemas"
    bundle = json.loads((root / "run_bundle.schema.json").read_text())
    runner = json.loads((root / "runner_job.schema.json").read_text())
    plan = _size_plan({1: (20, 30), 2: (1, 2)}, budget_usd=10.0)
    for s in plan["steps"]:
        s["state"] = "not_started"
    got = sizeplan.for_bundle(plan)
    d = bundle["$defs"]["size_plan"]
    assert set(d["required"]) <= set(got) and got["size"] in d["properties"]["size"]["enum"]
    step = d["properties"]["steps"]["items"]
    assert all(set(step["required"]) <= set(s) and s["state"] in step["properties"]["state"]["enum"] for s in got["steps"])
    assert set(got) <= set(d["properties"]) | {"budget"}
    pattern = json.dumps(runner).split('"top_up_step"')[1].split('"pattern": "')[1].split('"')[0].replace("\\\\", "\\")
    assert got["next"]["arg"] == "wins" and re.fullmatch(pattern, got["next"]["arg"])
    assert all(re.fullmatch(pattern, "wins" if s["key"] == "wins" else str(s["n"])) for s in got["steps"])


@pytest.mark.parametrize("wins,headed,items,after", [
    # `--area N`: the step holds money for its own area's measured problem only, never the wins step's or another area's
    (False, 1, ["q-in", "lead-in"], False),
    # a scan whose steps hold the wins (a large first scan): the wins' reviews count too
    (True, 2, ["q-in", "lead-in", "profile"], False),
    # a whole scan whose budget ends inside its areas: the next area's question and problem come after its own, asked with
    # the money they leave; nothing more is held for them
    (True, 2, ["q-in", "q-out", "lead-in", "profile"], True),
])
def test_an_area_step_reserves_and_asks_nothing_outside_its_area(tmp_path, wins, headed, items, after):
    from codecop import prover, provemore, sizeplan  # noqa: F401 -- prover: its queue kind
    inv = {"entry_points": [], "call_sites": [{"id": "s-in", "file": "a/x.py", "line": 3}, {"id": "s-out", "file": "b/y.py", "line": 4}]}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    (tmp_path / "baseline.json").write_text(json.dumps({"statements": [{"finding": "B-in", "site_ids": ["s-in"]},
                                                                        {"finding": "B-out", "site_ids": ["s-out"]}]}))
    (tmp_path / "bench.json").write_text(json.dumps({"outcomes": {"B-in": {"state": "blocked"}, "B-out": {"state": "blocked"},
                                                                  "W-1": {"state": "fixed"}}}))
    areas = [{"n": 1, "path": "a", "keys": [], "sites": ["s-in"], "files": ["a/x.py"]},
             {"n": 2, "path": "b", "keys": [], "sites": ["s-out"], "files": ["b/y.py"]}]
    sizeplan.write_scope(tmp_path, areas, [1], "test", wins=wins, after=after)
    assert provemore.to_review(tmp_path) == headed
    queue = [budget.item("statement", "s-in", file="a/x.py", line=3), budget.item("statement", "s-out", file="b/y.py", line=4),
             budget.item("prove", "lead-in"), budget.item("prove", "lead-out"), budget.item("table_profile", "profile")]
    leads = {"lead-in": {"act_at": "a/x.py:3"}, "lead-out": {"act_at": "b/y.py:4"}}
    ok = sizeplan.lead_in_scope(tmp_path)
    got = sizeplan.keep_items(queue, inv, areas, [1], shared=wins, lead_ok=lambda ref: ok(leads[ref]), after=after)
    assert sorted({"s-in": "q-in", "s-out": "q-out"}.get(it["ref"], it["ref"]) for it in got) == sorted(items)
    rank_of = {it["ref"]: it.get("area_rank") for it in got}
    assert rank_of.get("s-out", 9) > rank_of["s-in"]        # another area's question only after the chosen area's
    probs = [{"id": "s-out", "site": {"file": "b/y.py", "line": 4}}, {"id": "s-in", "site": {"file": "a/x.py", "line": 3}}]
    asked, left_out = sizeplan.order_problems(probs, tmp_path)
    assert ([f["id"] for f in asked], [f["id"] for f in left_out]) == ((["s-in", "s-out"], []) if after else (["s-in"], ["s-out"]))


def test_size_plan_asks_area_one_before_area_two():
    # a scan limited to areas: area 1's questions fit before area 2's, whatever their own value (budget.value_key)
    items = [budget.item("statement", "s2", file="b.py", share=0.9, path=True), budget.item("statement", "s1", file="a.py")]
    items[0]["area_rank"], items[1]["area_rank"] = 2, 1
    est = budget.Estimator(budget.agent_settings({"cost_per_item_usd_low": 1.0, "cost_per_item_usd_high": 1.0, "call_usd_low": 0,
                                                  "call_usd_high": 0, "discovery_share": 1.0}))
    p = budget.plan(items, 1.0, est, concurrency=1, items_per_call={"rank": 1})
    assert [it["ref"] for it in p["queue"] if it["fits"]] == ["s1"]


def test_a_run_keeps_the_wins_review_and_leaves_the_other_engines_share_alone(tmp_path):
    pool = budget.Pool(10.0, 2)
    pool.commit(3.0)            # the other engine's share
    run = budget.Run(tmp_path, 7.0, pool=pool)
    run.committed = 7.0
    pool.commit(7.0)
    run.review_wins = 1.0
    run.keep("review", 0.0)     # whatever lowers the review's keep, the wins' reviews stay kept
    assert run.left("rank") == 6.0 and run.left("review") == 7.0


def test_top_up_keeps_nothing_back_for_finished_steps():
    p = _plan()
    run = _Run([{"step": "rank", "status": "done", "items": 4, "cost_usd": 0.40}, {"step": "loops", "status": "done", "items": 2, "cost_usd": 0.1}])
    # $0.70 left: the loops' $0.90 middle less $0.10 spent would keep $0.80 back; finished, they keep nothing
    assert budget.top_up(p, run, 0.70, settings={"call_usd_high": 0.15}) == []
    assert len(budget.top_up(p, run, 0.70, settings={"call_usd_high": 0.15}, finished={"loops"})) == 5


def test_sqlite_replicas_enter_the_automatic_queue(tmp_path, monkeypatch):
    import json
    from codecop import hunt, prover
    lead = {"id": "H1", "outcome": {"state": "not_judged"}, "vertical": "other", "matters": "worth_doing"}
    monkeypatch.setattr(hunt, "view", lambda out: {"leads": [lead]})
    st = hunt.settings_of({})
    inventory = {"engine_evidence": {"sqlite": {"driver": {"files": 1}, "import": {"files": 1}}},
                 "summary": {"by_engine": {"sqlite": 4}}}
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    assert prover.pick(tmp_path, st) == ([lead], {})
    assert prover.queue_items(tmp_path, st)
    assert prover.pick(tmp_path, st, only=["H1"])[0] == [lead]
    for counts in ({"sqlite": 3, "postgres": 1}, {}, {"unknown": 1}):
        inventory["summary"]["by_engine"] = counts
        path.write_text(json.dumps(inventory))
        assert prover.pick(tmp_path, st)[0] == [lead]
    inventory["summary"]["by_engine"] = {"sqlite": 3}
    inventory["engine_evidence"]["mongodb"] = {"driver": {"files": 1}}
    path.write_text(json.dumps(inventory))
    assert prover.pick(tmp_path, st)[0] == [lead]
