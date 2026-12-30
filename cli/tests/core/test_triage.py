import json
from pathlib import Path

import pytest

from codecop_core import hooks, notes, publish
from test_publish import TARGET, begin, rt


def blocked(rt, run):
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError):
        publish.publish(rt, saved.id)
    assert not (rt.store.path.parent / "POST").exists()


def test_a_blocker_survives_omission_and_needs_captured_proof_of_the_fix(rt):
    run = begin(rt)
    issue = dict(title="Escape loses the draft", component="cart", impact="data_loss")
    notes.note(rt, run, dict(findings=issue))
    assert hooks.gate(rt, {"hook_event_name": "Stop"}).block
    notes.note(rt, run, dict(findings=[]))
    blocked(rt, run)
    notes.note(rt, run, dict(findings=dict(issue, state="fixed", blocker=False, proof="cart.py")))
    blocked(rt, run)
    path = Path(rt.store.handout(run.id)["folder"]) / "proofs/save.txt"
    path.write_text("Escape during save: draft preserved")
    notes.note(rt, run, dict(findings=dict(issue, state="fixed", proof=str(path))))
    saved = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, saved.id).number == 7


def test_defer_with_reason_and_escalate_a_minor_impact(rt):
    run = begin(rt)
    issue = dict(title="Cannot continue", component="cart", impact="user_confusion", blocker=True)
    notes.note(rt, run, dict(findings=dict(issue, reason="Requires a product decision")))
    blocked(rt, run)
    notes.note(rt, run, dict(findings=dict(issue, blocker=False, reason="Not needed.")))
    blocked(rt, run)
    why = "Only the hint is stale. Both buttons still save."
    notes.note(rt, run, dict(findings=dict(issue, blocker=False, reason=why)))
    saved = publish.preview(rt, run.id, TARGET)
    assert why in saved.body
    assert publish.publish(rt, saved.id).number == 7


def test_dismissals_and_skips_need_specific_reasons(rt):
    run = begin(rt)
    with pytest.raises(ValueError):
        notes.note(rt, run, dict(skipped={"security": "Not needed"}))
    notes.note(rt, run, dict(second_look="Points:\n- Money rounds twice", answers={"S1": "No change needed."}))
    blocked(rt, run)
    notes.note(rt, run, dict(answers={"S1": "Not checked: not needed"}))
    blocked(rt, run)
    notes.note(rt, run, dict(answers={"S1": "No change needed, cart.py uses integral cents"},
                             not_checked={"what": "Screens", "why": "unchanged"}))
    blocked(rt, run)
    notes.note(rt, run, dict(not_checked={"what": "Screens", "why": "unchanged", "detail": "Only a server query changed"}))
    saved = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, saved.id).number == 7


def test_same_title_different_locations_cannot_clear_each_other(rt):
    run = begin(rt)
    issue = dict(title="Missing hint", component="cart", impact="user_confusion")
    minor = dict(issue, where="cart.py:1", reason="Mouse users see an equivalent tooltip")
    major = dict(issue, where="cart.py:2", blocker=True)
    notes.note(rt, run, dict(findings=[minor, major]))
    notes.note(rt, run, dict(findings=[]))
    notes.note(rt, run, dict(findings=[minor]))
    assert {i.data.where for i in rt.store.current_items(run.id) if i.kind == "finding"} == {"cart.py:1", "cart.py:2"}
    blocked(rt, run)


def test_reasons_are_scrubbed_before_they_reach_the_record_or_preview(rt):
    run = begin(rt)
    secret = "password=demovalue"
    notes.note(rt, run, dict(skipped={"security": "Offline " + secret},
                             findings=dict(title="Badge", component="cart", impact="upkeep", reason="Demo only " + secret)))
    assert "demovalue" not in publish.preview(rt, run.id, TARGET).body
    assert not any("demovalue" in i.to_json() for i in rt.store.current_items(run.id))


def test_a_different_reviewer_point_cannot_replace_a_blocker_at_the_same_line(rt):
    run = begin(rt)
    issue = dict(title="Stale total", component="cart", where="cart.py:1")
    notes.note(rt, run, dict(second_look="Points:\n- Payment\n- Hint", findings=issue | {"from": "S1,Q1", "blocker": True}))
    notes.note(rt, run, dict(findings=issue | {"from": "S2,Q1", "blocker": False, "reason": "Hint only"}))
    assert {i.data.sources for i in rt.store.current_items(run.id) if i.kind == "finding"} == {("S1","Q1"), ("S2","Q1")}
    blocked(rt, run)


def test_a_dismissal_explains_why_even_when_a_file_is_attached(rt):
    run = begin(rt)
    dismissal = dict(title="Wrong currency", component="cart", state="mistake", proof="cart.py")
    notes.note(rt, run, dict(findings=dismissal))
    blocked(rt, run)
    notes.note(rt, run, dict(findings=dict(dismissal, reason="Receipt and charge are both denominated in euros.")))
    saved = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, saved.id).number == 7


def test_a_new_round_needs_the_earlier_id_to_resolve_a_blocker(rt):
    from test_publish import commit
    run = begin(rt)
    issue = dict(title="Stale total", component="cart", where="cart.py:1")
    notes.note(rt, run, dict(second_look="Points:\n- Payment", findings=issue | {"from": "S1", "blocker": True}))
    remote = rt.store.path.parent / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"cart": commit(rt.root, "updated")}))
    new = begin(rt)
    notes.note(rt, new, dict(second_look="Points:\n- Hint", findings=issue | {"from": "S1", "blocker": False, "reason": "Hint only"}))
    assert {i.data.blocker for i in rt.store.current_items(new.id) if i.kind == "finding"} == {True, False}
    blocked(rt, new)


def test_merged_blocker_cannot_inherit_another_fixes_proof(rt):
    from test_publish import commit
    run = begin(rt)
    proof = Path(rt.store.handout(run.id)["folder"]) / "proofs/receipt.txt"
    proof.write_text("Receipt label correct")
    notes.note(rt, run, dict(findings=[
        dict(title="Wrong label", component="cart", impact="upkeep", state="fixed", proof=str(proof)),
        dict(title="Wrong charge", component="cart", impact="wrong_result")]))
    remote = rt.store.path.parent / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"cart": commit(rt.root, "updated")}))
    new = begin(rt)
    merged = {"title": "Wrong receipt", "component": "cart", "state": "fixed", "from": "F1,F2"}
    notes.note(rt, new, dict(findings=dict(merged, state="open", reason="Label can wait")))
    finding, = [i.data for i in rt.store.current_items(new.id) if i.kind == "finding"]
    assert finding.impact == "wrong_result" and finding.blocker
    blocked(rt, new)
    notes.note(rt, new, dict(findings=merged))
    finding, = [i.data for i in rt.store.current_items(new.id) if i.kind == "finding"]
    assert finding.blocker and not finding.blobs
    blocked(rt, new)
    notes.note(rt, new, dict(findings=dict(merged, state="open", impact="upkeep", blocker=False, reason="not needed")))
    finding, = [i.data for i in rt.store.current_items(new.id) if i.kind == "finding"]
    assert finding.blocker
    proof = Path(rt.store.handout(new.id)["folder"]) / "proofs/both.txt"
    proof.write_text("Receipt label and charge correct")
    notes.note(rt, new, dict(findings=merged | {"proof": str(proof)}))
    saved = publish.preview(rt, new.id, TARGET)
    assert publish.publish(rt, saved.id).number == 7
