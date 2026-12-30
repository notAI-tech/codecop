"""A reviewer sees the decision and evidence. The recorded details survive outside the GitHub text."""
import pytest

from codecop_core import home, notes, publish
from test_review_loop import call, loop, preview, start  # noqa: F401 (loop is the fixture)
from test_publish import TARGET, begin, rt, shots  # noqa: F401 (rt is the fixture)


@pytest.mark.parametrize("connected", [False, True])
def test_many_rules_and_long_diagnostics_stay_in_the_review_record(rt, tmp_path, connected):
    if connected:
        home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
        rt = home.open(rt.root)
    run = begin(rt)
    shots(rt, tmp_path, run)
    changes = [dict(component="cart", before="Two", after="Three")]
    changes.extend(dict(component="cart", before=f"Old choice {n}", after=f"New choice {n}") for n in range(1, 9))
    diagnosis = "The callback dispatched the request twice. " * 20
    explanation = "The test environment only has a sandbox account."
    notes.note(rt, run, dict(pitch="Cart quantities now update immediately.", changes=changes,
                             findings=[dict(component="cart", title="Retry charges twice", where="cart.py:1",
                                            impact="cost", detail=diagnosis)],
                             not_checked=[dict(what="Live card charges", why="needs_secret", detail=explanation)],
                             steps=[dict(kind="tests", what="pytest", outcome="done", seconds=2, passed=128, failed=0)]))
    saved = publish.preview(rt, run.id, TARGET)
    body, _, folds = saved.body.partition("<details>")
    for word in ("Two", "Three", "Retry charges twice", "cart.py:1", "Live card charges", "128"):
        assert word in body
    assert "dispatched" not in saved.body and explanation not in saved.body
    assert "New choice 8" not in body
    if connected:
        assert run.lineage[:16] in body and "<img" not in saved.body and "New choice 8" not in folds
    else:
        assert "<img" in body and "New choice 8" in folds
    records, _, shared = publish.round_records(rt, run, share=True)
    assert len([item for item in records if item.kind == "change"]) == len(changes)
    assert next(item.data.detail for item in records if item.kind == "finding").strip() == diagnosis.strip()
    assert explanation in notes.reports(shared)["not_checked"]


def test_a_superseded_review_cannot_add_gaps_to_the_current_change(loop):
    rt, root = loop
    original, _ = start(rt, "x = 1\n")
    (original / "second-look.md").write_text("Points:\n- Incorrect count\n")
    call(rt, "note", review="First", changes=[])
    first = preview(rt)
    updated, _ = start(rt, "x = 2\n")
    (updated / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", review="Correct count", changes=[])
    run = rt.store.for_checkout(root, "topic")
    assert not notes.still_open(rt.store.handout(run.id), rt.store.current_items(run.id))
    assert "reviewer point" in first and "reviewer point" not in preview(rt)


def test_deferred_reason_is_visible_but_unrelated_developer_messages_stay_private(rt):
    run = begin(rt)
    reason = "Only archived carts use the old badge."
    private = "Send the customer the private staging URL."
    notes.note(rt, run, dict(decisions=[dict(decision=private, state="not_about")],
                             findings=[dict(component="cart", title="Old badge clips", impact="upkeep", reason=reason),
                                       dict(component="cart", title="Charged twice", impact="cost")]))
    body = publish.preview(rt, run.id, TARGET).body
    assert body.index("Charged twice") < body.index("Old badge clips")
    assert reason in body and private not in body


def test_a_long_list_of_deferrals_never_hides_a_blocker(rt):
    run = begin(rt)
    deferred = [dict(title=f"Badge {i}", component="cart", impact="upkeep", reason="Shown only during setup") for i in range(3)]
    notes.note(rt, run, dict(findings=deferred + [dict(title="Cannot save", component="cart", blocker=True)]))
    body = publish.preview(rt, run.id, TARGET).body
    main, _, more = body.partition("<details>")
    assert "Cannot save" in main and "Badge 2" not in main
    assert "Badge 2" in more and "Shown only during setup" in more
