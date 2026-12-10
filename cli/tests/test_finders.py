"""The finders' shared contracts: a stored answer is keyed by class, place fingerprint and question version, so nothing is
asked (paid) twice; a line move keeps the key, an edit of the function changes it; the budget kind and its part."""

from __future__ import annotations

from codecop import budget, finders
from codecop.finders import ask


class _Runner:
    def __init__(self):
        self.calls = 0

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None):
        self.calls += 1
        n = prompt.count("\n- P")
        return type("R", (), {"output": {"answers": [{"id": f"P{i}", "raise": i == 1, "scenario": "s", "sure": "high"}
                                                    for i in range(1, n + 1)]}, "cost_usd": 0.1, "model": "m"})()


SRC = 'def pay(db, order):\n    with db.transaction():\n        order.total = 3\n        stripe.Charge.create(amount=1)\n'


def test_stored_answers_are_reused_until_the_function_changes(tmp_path, monkeypatch):
    root, out = tmp_path / "repo", tmp_path / "out"
    (root / "app").mkdir(parents=True)
    (root / "app" / "pay.py").write_text(SRC)
    places = finders.run(root, out)["places"]
    assert places and all(p["class"] == "side_effect_tx" for p in places)
    st = {**ask.SETTINGS, "parallel": 1}
    r = _Runner()
    ask.ask(root, out, r, places, st)
    assert r.calls == 1 and ask.coverage(out, places)["total"]["asked"] == len(places) and ask.leads(out)
    ask.ask(root, out, r, places, st)               # nothing new: nothing asked
    (root / "app" / "pay.py").write_text("\n\n" + SRC)  # a line move keeps the fingerprint
    moved = finders.run(root, out)["places"]
    assert [ask.key(p) for p in moved] == [ask.key(p) for p in places] and not ask.todo(out, moved, st)
    (root / "app" / "pay.py").write_text(SRC.replace("amount=1", "amount=2"))     # an edit asks again
    edited = finders.run(root, out)["places"]
    assert ask.todo(out, edited, st) and r.calls == 1
    assert budget.STEP_OF["finder_ask"] == "finder_ask" and ask.queue_items(out, edited, st)[0]["units"] == 1
    # a pull request asks only places in a function with changed lines; the rest is counted as outside the change
    import json
    (out / "hunt_scope.json").write_text(json.dumps({"places": {"app/other.py": [[1, 9, "has changed lines", "f"]]}, "code_places": 1}))
    assert not ask.todo(out, edited, st) and not ask.queue_items(out, edited, st)
    assert ask.coverage(out, edited)["not_asked_why"] == {"pr_scope": len(edited)}
    (out / "hunt_scope.json").write_text(json.dumps({"places": {"app/pay.py": [[1, 4, "has changed lines", "pay"]]}, "code_places": 1}))
    assert ask.todo(out, edited, st)
    # an area step asks only its area's places; an item knows its area (sizeplan.item_area)
    (out / "hunt_scope.json").unlink()
    items = ask.queue_items(out, edited, st, {"app/pay.py": 2})
    from codecop import sizeplan
    assert [sizeplan.item_area(i, ({}, {}, {})) for i in items] == [2]
    # money: a question batch (about $0.13) is started with its own size left, not refused for want of min_call_usd
    run = budget.Run(tmp_path / "run", 1.0, settings=budget.agent_settings({"min_call_usd": 0.5}), billing="plan")
    assert budget.call_floor(run, "finder_ask") < 0.5 and budget.call_floor(run, "rank") == 0.5
    assert budget.call_floor(run, "census") < 0.5       # a census chunk (cents) is not refused for want of min_call_usd
    from codecop.archmap import entrylines
    for name in ("KINDS", "STEP_OF", "KIND_LABEL", "NEXT_STEP", "ITEMS_PER_CALL", "STEP_COST", "SIZED_STEPS"):
        monkeypatch.setattr(budget, name, type(getattr(budget, name))(getattr(budget, name)))
    entrylines.register()       # the map's small steps (registered on copies: other tests see the registry as it was)
    # a map call (cents) starts with its own estimate plus a turn: a $0.50 map is not stopped after its first call
    assert budget.call_floor(run, "arch_entry_line", (0.03, 0.12)) == 0.27 and budget.call_floor(run, "arch_entry_line") == 0.5
