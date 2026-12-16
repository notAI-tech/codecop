import json

import pytest

from codecop import budget
from codecop.agent import AgentError, AgentResult
from codecop.archmap import summarize, view
from codecop.archmap.model import Map
from codecop.archmap.schedule import Schedule


class Local:
    def run(self, *args, **kwargs):
        return AgentResult({}, cost_usd=0.1)


def test_two_repositories_and_page_checks_share_one_cap():
    summarize.register()
    run = budget.Run(None, 10)
    runner = run.wrap(Local())
    plan = Schedule(run, ["values", "areas", "lines", "pages"], 2)

    def exhaust(step):
        count = 0
        while count < 101:
            runner.tell(step, 1)
            try:
                runner.run("", {}, None)
            except AgentError:
                break
            count += 1
        assert 0 < count < 101
        return count

    for _ in range(2):
        plan.start("repo")
        exhaust("arch_reduce")
        assert not run.stopped_by_budget
        exhaust("arch_read")
    assert run.spent <= 3.01
    for stage, step in [("areas", "arch_areas"), ("lines", "arch_entry_line"), ("values", "arch_summary")]:
        plan.start(stage)
        exhaust(step)
    plan.start("pages")
    exhaust("arch_page_line")
    assert not run.stopped_by_budget
    exhaust("arch_line_check")
    assert run.stopped_by_budget and run.spent <= 10


def test_unused_budget_rolls_into_checks_and_small_budget_allows_a_call():
    for limit in [0.5, 10, None]:
        run = budget.Run(None, limit)
        plan = Schedule(run, ["values", "pages"], 1)
        plan.start("repo")
        plan.start("values")
        plan.start("pages")
        assert run.left("arch_line_check") == limit
        if limit is not None:
            assert run.left("arch_page_line") >= 0.5
        plan.start("links")
        assert run.kept() == 0
    run = budget.Run(None, 4)
    Schedule(run, ["pages"], checks=False).start("pages")
    assert run.left("arch_page_line") == pytest.approx(4)


def test_view_counts_only_explanations_supported_by_source(tmp_path):
    m = Map("app")
    cases = [{"check": ["own code"]}, {"unchecked": "Cannot tell"}, {}, None]
    m.product["components"] = {"pages": [{"page": "stats", "name": "Stats", "name_from": "route", "blocks": [
        {"kind": "tile", "name": "Count", "summary": {"found": "read", "says": "Counts orders", **s} if s is not None else {}}
        for s in cases]}]}
    view.write(m, tmp_path)
    raw = (tmp_path / "data/logic.js").read_text()
    data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    c = data["pcov"]
    assert (c["calc"], c["lined"], c["drafts"], sum(c["not"].values())) == (4, 1, 2, 1)
    page = data["pages"][0]
    assert (page["drafts"], page["nt"]) == (2, 1)
    assert page["blocks"][2]["u"] == "No source check recorded"


def test_declined_batches_do_not_flood_ledger_or_block_verification(tmp_path):
    from types import SimpleNamespace
    from codecop.archmap.reduce import Ladder, STEP_READ, STEP_REDUCE

    run = budget.Run(None, 1)
    run.keep(STEP_READ, 1)
    ladder = Ladder(Map("app"), {}, SimpleNamespace(root=tmp_path), {}, runner=run.wrap(Local()))
    for _ in range(20):
        assert ladder._ask("", {}, STEP_REDUCE, 30, "sonnet") is None
    assert [c["reason"] for c in run.calls] == ["kept"]
    assert ladder._ask("", {}, STEP_READ, 25, "sonnet") == {}


def test_backend_only_releases_page_budget():
    run = budget.Run(None, 4)
    schedule = Schedule(run, ["values", "pages"], trace=True)
    schedule.skip_pages()
    schedule.start("values")
    assert run.left("arch_summary") == 4
