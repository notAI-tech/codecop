"""Each round's complete list of Finding items, identity across rounds only through F ids, and the figures."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from codecop_core import contracts as c, home, notes, publish, signin, surface, sync, value, view
from codecop_core.scope import fingerprint
from test_review_loop import NAMED, PNG, call, kept, loop, preview, saved, start  # noqa: F401

CODE = 'db.execute("SELECT id FROM widgets")\nre.compile(value)\n'
DEST = "https://console.test/api/v1/orgs/o/projects/p/memory"


def current(rt, kind=None):
    rows = rt.store.current_items(rt.store.for_checkout(rt.root, "topic").id)
    return [i for i in rows if kind is None or i.kind == kind]


def figures(rt):
    return value.figures(current(rt), rt.store.items(rt.store.for_checkout(rt.root, "topic").id))


def commit(root):
    """New work on a new merge base, as after the last pull request was merged: the agent names what still belongs."""
    subprocess.run(["git", "-C", root, "add", "-A"], check=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "merged"], check=True)


@pytest.fixture
def connected(loop, monkeypatch):
    """The same checkout, connected to a console; nothing is actually sent."""
    rt, root = loop
    monkeypatch.setattr(home, "repository", lambda root: "github.com/shop/web")
    monkeypatch.setattr(home, "destination", lambda project: DEST)
    monkeypatch.setattr(sync, "_exchange", lambda *a: (_ for _ in ()).throw(RuntimeError("offline")))
    return home.open(root), root


def published(rt, number):
    run = rt.store.for_checkout(rt.root, "topic")
    target = c.Target("github.com/shop/web", "main", "topic", "Work", False)
    try:
        saved = publish.preview(rt, run.id, target)
    except ValueError as exc:  # entries owed (tested on their own): send them as asked, then the text
        call(rt, "note", **json.loads(re.search(r"Send in note: (.*)", str(exc))[1].replace("…", "x")))
        saved = publish.preview(rt, run.id, target)
    sync.published(rt, saved.id, c.Receipt("shop/web", number, "u", saved.head, saved.digest), saved.digest)
    return saved


def test_local_pr_keeps_review_on_the_authors_machine(loop, monkeypatch):
    monkeypatch.setenv("CODECOP_SERVER", "https://team.example.test")
    rt, root = loop
    folder, ids = start(rt)
    call(rt, "note", review="Draft", answers=dict.fromkeys(ids, NAMED))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "work")
    call(rt, "review", base="HEAD~1")
    reply = call(rt, "preview_pr", base="main", title="Example")
    assert signin.server() not in reply and "`codecop view`" in preview(rt)
    # A legacy opt-out in the ledger is harmless.
    rt.store.save_checks(c.Checks(("console_link",)))
    reply = call(rt, "preview_pr", base="main", title="Example")
    assert signin.server() not in reply and "console_link" not in reply and "name_in_pr" in reply
    # The developer does not want CodeCop named in the pull request: nothing shown on the page names it.
    rt.store.save_checks(c.Checks(("name_in_pr",)))
    reply = call(rt, "preview_pr", base="main", title="Example")
    shown = re.sub(r"<!--.*?-->", "", preview(rt))
    assert "codecop" not in shown.lower() and "author's machine." in shown and "name_in_pr" not in reply
    assert "keep it out of your own entries" in reply  # the author's own sentences are its to keep clean


def test_fixed_blocker_stays_visible_when_reclassified_as_minor(loop):
    rt, _ = loop
    start(rt)
    problem = {"component": "x", "title": "Missing label", "state": "fixed"}
    result = call(rt, "note", findings=problem)
    assert "findings[1]" in result and all(word in result for word in value.IMPACTS)
    body = preview(rt)
    assert problem["title"] in body and "Nothing serious" not in body and "small" not in body.lower()
    minor = problem | {"impact": "user_confusion"}
    other = minor | {"title": "Unclear tooltip"}
    call(rt, "note", findings=[minor, other])
    visible, _, folded = preview(rt).partition("<details>")
    assert problem["title"] in visible and problem["title"] not in folded
    assert other["title"] in folded and other["title"] not in visible


def test_unknown_words_and_ids_keep_the_finding(loop, tmp_path):
    rt, root = loop
    start(rt)
    link = tmp_path / "linked"
    link.symlink_to(root)
    result = call(rt, "note", findings=[
        {"component": "x", "title": "List takes 4 s at 10k rows", "where": "example.py:1", "from": "D1, M7, 3, Q2, 2, Q99", "impact": "slowness"},
        {"component": "x", "title": "Odd state", "state": "confirmed", "from": ["R1", "own"], "impact": "slow_or_down"},
        {"component": "x", "title": "Said nothing", "where": str(link / "example.py") + ":2", "impact": "upkeep"},
        {"component": "x", "title": "Elsewhere", "where": "/srv/other/app.py:3", "from": [str(root / "example.py") + ":1", "app.py:9", "example.py:4"]},
        {"component": "x", "title": "Climbs out", "where": "../../elsewhere/app.py:3"}])
    found = [i.data for i in current(rt, "finding")]
    assert [f.title for f in found] == ["List takes 4 s at 10k rows", "Odd state", "Said nothing", "Elsewhere", "Climbs out"]
    assert found[4].where == "" and "findings[5] kept; where outside the checkout dropped." in result
    # A question counts as 3 or Q3 and is stored as Q3; stored-data places are D ids.
    assert found[0].sources == ("D1", "Q3", "Q2") and found[0].impact == ""
    assert (found[1].state, found[1].sources, found[1].impact) == ("open", ("R1", "own"), "slow_or_down")
    # Silence stays silence; an absolute place in the checkout, even through a symlink, becomes relative.
    assert found[2].sources == () and found[2].where == "example.py:2"
    # A path is never stored as a source; a stored-data place CodeCop handed out, cited within a few lines or as an
    # absolute path in this checkout, counts as its id.
    assert found[3].where == "" and found[3].sources == ("D1", "R1")
    assert "findings[1] kept; unknown from M7; unknown from Q99; impact slowness not one of wrong_result, slow_or_down" in result
    assert "findings[2] kept; unknown state confirmed. Resend it to correct." in result
    assert "findings[4] kept; unknown from app.py:9; where outside the checkout dropped." in result
    assert "findings[3]" not in result and "Skipped" not in result


def test_review_record_holds_what_only_the_moment_knows(loop):
    rt, root = loop
    folder, _ = start(rt)
    surface.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "agent-cli", "version": "9.1"}}})
    (folder / "review.md").write_text("Draft")
    (folder / "breaks.md").write_text("Points:\n- example.py:1 one query per widget\n- nothing else at load\n")
    (folder / "missing.md").write_text("Points:\n- none\n")
    call(rt, "note", answers={"D1": "indexed", "B1": "timed, finding"}, not_checked=["cache", "load"],
         second_look_unavailable="no time", findings={"component": "x", "title": "Query per widget", "from": "B1"})
    review, = current(rt, "review")
    d, run = review.data, rt.store.for_checkout(root, "topic")
    assert (d.round, d.client, d.not_checked, d.lineage, d.steps) == (1, "agent-cli 9.1", ("", ""), run.lineage, ())
    assert d.started and d.started <= review.at
    assert d.agents == (("second look", "not run"), ("missing anywhere else", "ran"), ("business rules", "not run"), ("break look", "ran"), ("security look", "not run"), ("decisions look", "not run"))
    finding, = current(rt, "finding")
    assert d.findings == (finding.id,)
    assert d.points == (("D1", True, ()), ("R1", False, ()), ("B1", True, (finding.id,)), ("B2", False, ()))
    assert d.files == ("example.py",)
    assert figures(rt)["points"] == {"raised": 2, "answered": 1, "findings": 1, "rounds": 1}  # the break look's B1, B2
    call(rt, "note", answers={"R1": "checked"})
    assert len(current(rt, "review")) == 1 and current(rt, "review")[0].data.points[1][1]
    notes.CLIENT = ""


def test_steps_and_not_checked_reasons_are_tags(loop):
    rt, root = loop
    folder, _ = start(rt)
    handout = call(rt, "review", base="HEAD")
    assert ("kind: tests, build, run_code, server, database, screens, fresh_agents, waiting, mutation, base_tests. why and blocked_by: needs_secret,"
            " needs_service, not_started, no_tool, no_data, too_slow, no_ui, unchanged, not_tried.\n") in handout
    for words in ("the round's full list", "over all its runs", "group of parallel agents over", "by the clock", "in not_checked"):
        assert words in handout
    result = call(rt, "note", not_checked=[
        "Full suite", {"what": "Live API", "why": "needs_secret", "detail": f"no key in {root}/conf"},
        {"what": "Cluster", "why": "No cluster here"}, {"what": "Payments", "why": "needs_sandbox", "detail": " "},
        {"what": "Mail", "why": "needs_secrets", "detail": 5}, {"why": "no_data"}],
        steps=[{"kind": "tests", "seconds": 42.5, "what": f"pytest -q {root}/tests", "outcome": "done"},
               {"kind": "server", "seconds": 3, "outcome": "blocked", "blocked_by": "needs_secret", "what": "compose up"},
               {"kind": "build", "seconds": 12, "outcome": "finished", "what": "make"},
               {"kind": "tests", "seconds": "long", "what": "pytest"}, {"kind": "tests", "seconds": True, "what": "pytest"},
               {"kind": "Build!", "seconds": 1, "what": "make"}, {"seconds": 1, "what": "make"},
               {"kind": "tests", "seconds": 5, "blocked_by": "too_slow", "outcome": "done", "what": "pytest -x"},
               {"kind": "waiting", "seconds": 90, "blocked_by": "fresh agents", "what": "breaks.md"},
               {"kind": "warm_cache", "seconds": 0, "outcome": "gave_up", "blocked_by": "no_tool", "what": "redis-cli"},
               {"kind": "needs_secret", "seconds": 11, "what": "cross"}])
    d = current(rt, "review")[0].data
    assert d.not_checked == ("", "needs_secret", "", "needs_sandbox", "needs_secrets")
    # The record carries each step's command, without the checkout's own path.
    assert d.steps == (c.Step("tests", 42.5, "done", "", "pytest -q tests"), c.Step("server", 3.0, "blocked", "needs_secret", "compose up"),
                       c.Step("build", 12.0, "done", "", "make"), c.Step("tests", 5.0, "done", "too_slow", "pytest -x"),
                       c.Step("waiting", 90.0, "done", "", "breaks.md"), c.Step("warm_cache", 0.0, "gave_up", "no_tool", "redis-cli"),
                       c.Step("needs_secret", 11.0, "done", "", "cross"))
    assert [s["what"] for s in saved(rt)["steps"]][:2] == ["pytest -q tests", "compose up"]
    for line in ("not_checked[3] kept; why is not a lowercase_word, kept as detail.", "not_checked[6] (needs text)",
                 "steps[3] kept; unknown outcome finished.", "steps[4] (needs seconds, a number)",
                 "steps[5] (needs seconds, a number)", "steps[6] (needs kind, a lowercase_word)",
                 "steps[7] (needs kind, a lowercase_word)", "steps[9] kept; blocked_by is not a lowercase_word.",
                 # Kinds are compared with kinds, reasons with reasons.
                 "New tags needs_sandbox, needs_secret, needs_secrets, warm_cache: keep each only if"):
        assert line in result
    assert "steps[8]" not in result and "not_checked[4]" not in result and "not_checked[5]" not in result
    body = preview(rt)
    from codecop_core.pages import views  # each reason in the pages' words; the author's own words stay in the record
    assert all(x in body for x in ("Full suite", "Live API", "Cluster", "Payments", "(needs sandbox)"))
    for detail in ("no key in conf", "No cluster here"):
        assert detail not in body and detail in kept(rt)["not_checked"]
    assert f"({views.words('needs_secret', views.REASONS).lower()})" in body
    assert "42.5" not in body and "compose up" not in body
    # A later note in the round replaces the list and says so; the corrected tag is the only one listed later.
    result = call(rt, "note", not_checked=[{"what": "Mail", "why": "needs_secret"}, {"what": "Payments", "why": "needs_sandbox"}])
    assert "Replaced this round's earlier not_checked (5)." in result and "New tags" not in result
    assert "Replaced this round's earlier steps (7)." in call(rt, "note", steps={"kind": "tests", "seconds": 30, "what": "pytest"})
    call(rt, "note", steps=[{"kind": "tests", "seconds": 30, "what": "pytest"}, {"kind": "warm_cache", "seconds": 2, "what": "x"}])
    (root / "example.py").write_text(CODE + "x = 1\n")
    handout = call(rt, "review", base="HEAD")
    assert "fresh_agents, waiting, mutation, base_tests, warm_cache. why" in handout and "not_tried, needs_sandbox.\n" in handout
    assert "needs_secrets" not in handout
    assert "New tags" not in call(rt, "note", not_checked={"what": "Payments", "why": "needs_sandbox"}, steps=[])
    assert current(rt, "review")[0].data.steps == () and current(rt, "review")[0].data.not_checked == ("needs_sandbox",)
    many = call(rt, "note", steps=[{"kind": "tests", "seconds": n, "what": "t"} for n in range(60)])
    assert "steps[51] to steps[60] (over 50 steps)" in many and len(current(rt, "review")[0].data.steps) == 50


def test_same_title_and_place_twice_stay_two(loop):
    rt, root = loop
    start(rt)
    twice = [{"component": "x", "title": "Missing index", "where": "example.py:1", "from": "D1"},
             {"component": "x", "title": "Missing index", "where": "example.py:1", "from": "R1", "impact": "cost"}]
    call(rt, "note", findings=twice)
    call(rt, "note", findings=twice)
    assert len(current(rt, "finding")) == 2 and figures(rt)["state"] == {"open": 2}


def test_relisting_an_earlier_finding_after_screen_points_are_renumbered(loop):
    rt, root = loop
    start(rt, "x = 1")
    issue = dict(title="Hint hidden", component="Dialog", where="example.py:1", impact="user_confusion",
                 reason="The label is still visible")
    call(rt, "note", review="First", changes=[], second_look="Points:\n- none", findings=issue)
    first, = current(rt, "finding")
    folder, _ = start(rt, "x = 2")
    report = folder / "screen-look.md"
    report.write_text("Points:\n- narrow view\n- hint hidden")
    call(rt, "note", review="Second", changes=[], second_look="Points:\n- none",
         findings=issue | {"from": "F1,V2", "screen": "missing_state"})
    report.write_text("Points:\n- hint hidden")
    for sources in ("F1,V1", "F1", "V1,F1"):
        call(rt, "note", findings=issue | {"from": sources, "screen": "missing_state"})
        latest, = current(rt, "finding")
        assert latest.corrects == first.id and latest.data.sources == tuple(sources.split(","))
        assert figures(rt)["state"] == {"open": 1}


def test_same_line_finding_ids_keep_their_separate_blocker_status(loop):
    rt, root = loop
    start(rt, "x = 1")
    issue = dict(title="Missing control", component="Dialog", where="example.py:1", impact="user_confusion")
    call(rt, "note", review="First", changes=[], second_look="Points:\n- save\n- hint",
         findings=[issue | {"from": "S1"}, issue | {"from": "S2"}])
    start(rt, "x = 2")
    call(rt, "note", review="Second", changes=[], second_look="Points:\n- save\n- hint",
         findings=[issue | {"from": "F1,S1", "blocker": True},
                   issue | {"from": "F2,S2", "reason": "Hint only"}])
    call(rt, "note", second_look="Points:\n- dismiss\n- save", answers={"S1": "no change needed, dismiss remains available"},
         findings=issue | {"from": "F1,S2"})
    found = {i.data.sources: i.data for i in current(rt, "finding")}
    assert set(found) == {("F1", "S2"), ("F2", "S2")}
    assert found["F1", "S2"].blocker and not found["F2", "S2"].blocker
    assert len(notes.required(rt.store.handout(rt.store.for_checkout(root, "topic").id), current(rt))) == 1


def test_the_last_round_is_carried_and_named_by_f_ids(loop):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "proofs/bench.txt").write_text("before 2.1 s, after 0.2 s")
    call(rt, "note", answers={"D1": "slow"}, findings=[
        {"component": "x", "title": "Slow read", "where": "example.py:1", "from": "D1", "impact": "slow_or_down"},
        {"component": "x", "title": "Cache key ignored tenant", "state": "fixed", "proof": "proofs/bench.txt"},
        {"component": "x", "title": "Old regex", "where": "example.py:2", "state": "pre_existing"},
        {"component": "x", "title": "Typo fixed", "state": "fixed"}])
    first = {i.data.title: i for i in current(rt, "finding")}
    (rt.root / "example.py").write_text(CODE + "x = 1\n")
    handout = call(rt, "review", base="HEAD")
    assert "  F1  Slow read (example.py:1)" in handout
    assert ("Settled in the last review, kept as they are; list one again only to change it, with its id in `from`:\n"
            "- F2 fixed (Cache key ignored tenant); F3 existing (Old regex); F4 fixed (Typo fixed)") in handout
    assert "only through its F id in `from`" in handout
    result = call(rt, "note", answers={"D1": "ok", "R1": "ok"}, findings={"component": "x", "title": "New problem", "where": "example.py:3"})
    assert "Kept from last round: F1 open, not retested; F2, F4 fixed; F3 existing." in result
    listed = current(rt, "finding")
    assert [i.data.title for i in listed] == ["New problem", "Slow read", "Cache key ignored tenant", "Old regex", "Typo fixed"]
    assert [i.corrects for i in listed[1:]] == [first[t].id for t in ("Slow read", "Cache key ignored tenant", "Old regex", "Typo fixed")]
    # Carried proof stays with its finding, so the latest round alone gives the figures.
    assert figures(rt)["state"] == {"open": 2, "fixed": 1, "pre_existing": 1, "fixed, agent's word": 1}
    # Re-listing the proven fix by its id without its file keeps its proof; naming F1 fixed settles it.
    call(rt, "note", findings=[{"component": "x", "title": "New problem", "where": "example.py:3"},
                               {"component": "x", "title": "Tenant now in the cache key", "state": "fixed", "from": "F2"},
                               {"component": "x", "title": "Reads batched", "state": "fixed", "from": "F1"}])
    fig = figures(rt)
    assert fig["state"] == {"open": 1, "fixed": 1, "fixed, agent's word": 2, "pre_existing": 1}
    line = ("Found before this pull request, as of the latest review round: 4 problems, 1 of them raised by CodeCop's "
            "questions or fresh agents; 1 fixed with evidence, 2 fixed (agent's word), 1 open; 1 existing, not fixed here.")
    assert value.line(fig) == line and "Old regex" in preview(rt).partition("Already in the code")[2]


def test_proof_of_the_bug_is_not_proof_of_the_fix(loop):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "proofs/fail.txt").write_text("1 failed: widgets read one by one")
    call(rt, "note", answers={"D1": "slow"}, findings={"component": "x", "title": "Slow read", "where": "example.py:1",
                                                      "from": "D1", "impact": "slow_or_down", "proof": "proofs/fail.txt"})
    bug, = current(rt, "finding")
    (rt.root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="HEAD")
    call(rt, "note", findings={"component": "x", "title": "Reads batched", "state": "fixed", "from": "F1"})
    fix, = current(rt, "finding")
    assert fix.data.impact == bug.data.impact
    assert fix.corrects == bug.id and not fix.data.blobs and rt.store.item(bug.id).data.blobs
    assert figures(rt)["state"] == {"fixed, agent's word": 1}


def test_an_existing_problem_the_agent_fixed_is_recorded_as_both(loop):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "proofs/old.txt").write_text("fails on the base, passes here")
    result = call(rt, "note", answers={"D1": "ok"}, findings=[
        {"component": "x", "title": "Old regex", "where": "example.py:2", "state": "pre_existing"},
        {"component": "x", "title": "Old cache key", "state": "fixed", "existing": True, "proof": "proofs/old.txt"},
        {"component": "x", "title": "Old typo", "existing": True}])
    assert "findings[3] kept" in result  # existing with an open state: said back, never a silent open problem's mark
    by = {i.data.title: i.data for i in current(rt, "finding")}
    assert (by["Old cache key"].state, by["Old cache key"].existing) == ("fixed", True)
    assert by["Old regex"].existing is None and by["Old typo"].existing is None
    assert '"existing"' not in by["Old regex"].to_json()  # records made before the mark keep their digest
    fig = figures(rt)
    assert fig["existing_fixed"] == 1 and fig["state"]["fixed"] == 1 and fig["state"]["pre_existing"] == 1
    assert "1 of the fixed was in the code before this change; 1 existing, not fixed here" in value.line(fig)
    # A later round that fixes the one left as it was: its F id alone keeps it existing.
    (rt.root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="HEAD")
    call(rt, "note", findings=[{"component": "x", "title": "Regex rewritten", "state": "fixed", "from": "F1"}])
    by = {i.data.title: i.data for i in current(rt, "finding")}
    assert (by["Regex rewritten"].state, by["Regex rewritten"].existing) == ("fixed", True)
    assert figures(rt)["existing_fixed"] == 2 and "pre_existing" not in figures(rt)["state"]


LOOKS = {"missing.md": "Points:\n- exports.py never counts widgets\n", "breaks.md": "Points:\n- one query per widget\n",
         "security.md": "Entry points:\n- example.py:1 | route | anyone | none\nPoints:\n- open listing\n",
         "rules.json": "[]", "second-look.md": "Points:\n- total off by one\n- no test for the regex\n",
         "decisions-look.md": "Points:\n- none\n"}


def round_one(rt, root, second_look=True):
    """Two changed files, every look answered and one point led to a finding; a main branch marks the base."""
    git(root, "branch", "main")
    (root / "other.py").write_text('db.execute("SELECT id FROM gadgets")\n')
    folder, ids = start(rt)
    assert {"D1", "D2", "R1"} <= ids.keys()
    for name, text in LOOKS.items():
        if second_look or name != "second-look.md":
            (folder / name).write_text(text)
    call(rt, "note", review="Round one", answers={**dict.fromkeys(ids, "checked at 10k rows"), "M1": "no change needed, counted there",
         "B1": "no change needed, batched", "A1": "no change needed, public by design", "W1": "anyone", "S1": "finding", "S2": "no change needed, test already exists"},
         findings=[{"component": "x", "title": "Total off by one", "where": "example.py:2", "from": "S1"},
                   {"component": "x", "title": "Typo in a message", "where": "example.py:1", "from": "own", "impact":"upkeep", "reason":"Only affects a debug message"}])
    return folder, ids


def test_a_later_round_reads_what_changed_since_the_last_second_look(loop):
    rt, root = loop
    folder, ids = round_one(rt, root)
    (folder / "proofs/run.txt").write_text("1 passed")
    (root / "example.py").write_text(CODE + "x = 1\n")
    handout = call(rt, "review", base="main")
    latest = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    # The console is told which round this one builds on and which files it read, and gets every reviewer point of the
    # round with its answer, the carried agents' too.
    sent = sync._round(rt.store, rt.store.for_checkout(root, "topic").id)
    assert sent["delta"] == {"since": 1, "files": ["example.py"]}
    assert ["M1", "missing anywhere else", "exports.py never counts widgets", "no change needed, counted there"] in sent["said"]
    assert not [k for k, *_ in sent["said"] if k.startswith("S")]  # this round's second look has not answered yet
    # Round one's proof files come along, so answers citing them still find them; a missing one is said back.
    result = call(rt, "note", answers={"M1": "no change needed, counted there, proofs/run.txt", "B1": "no change needed, batched, proofs/gone.txt"})
    assert "proofs/run.txt" not in result and "B1: proofs/gone.txt not found" in result
    brief = (latest / "brief.md").read_text()
    assert "these files changed: example.py." in handout and "brief.md" in handout
    assert "-- example.py " in brief and "other.py" not in brief.split("(`")[1].split("`)")[0]
    assert (latest / "review-before.md").read_text() == "Round one"
    assert "S1 (second look): total off by one\n  Answer: finding" in (latest / "answered.md").read_text()
    # The other looks carry; so does the answer for the place in the file that did not change.
    (latest / "proofs/total.txt").write_text("Total equals 5")
    result = call(rt, "note", review="Round two", answers={"D1": "ok", "R1": "ok", "F1": "repaired", "F2": "still there"},
                  findings={"component": "x", "title": "Total right", "state": "fixed", "from": "F1", "proof":"proofs/total.txt"})
    assert "Second look not run on this version" in result and "other.py" not in result
    assert "Second look not run" in preview(rt)
    (latest / "second-look.md").write_text("Points:\n- none\n")
    (latest / "decisions-look.md").write_text("Points:\n- none\n")
    assert "Still open" not in call(rt, "note")
    body = preview(rt)
    assert "Second look not run" not in body and "or no usable answer" not in body
    # One count: the points list covers every round, as the footer does, and says which round raised each.
    answered = kept(rt)["points"]
    assert re.search(r"Fresh agents' points \((\d+) over (\d+) rounds, (\d+) answered", answered).groups() == ("5", "2", "5")
    assert "- R1 M1 (missing anywhere else): exports.py never counts widgets" in answered
    assert dict(current(rt, "review")[0].data.agents) == {"second look": "ran", "missing anywhere else": "carried",
        "business rules": "carried", "break look": "carried", "security look": "carried", "decisions look": "ran"}
    # A hand-out the agent never answered is not a round: the next one it answers is round three.
    (root / "example.py").write_text(CODE + "x = 2\n")
    call(rt, "review", base="main")
    (root / "example.py").write_text(CODE + "x = 3\n")
    call(rt, "review", base="main")
    call(rt, "note", review="Round three")
    assert current(rt, "review")[0].data.round == 3


def test_the_same_content_at_a_new_commit_carries_the_record(loop):
    rt, root = loop
    round_one(rt, root)
    before = rt.store.for_checkout(root, "topic")
    assert "Commit the working changes" in call(rt, "preview_pr", base="main", title="Example")
    commit(root)
    text, failed = surface.call("preview_pr", {"checkout": str(root), "base": "main", "title": "Example"})
    assert failed and "review again" in text  # not "never reviewed": the committed round carries over
    handout = call(rt, "review", base="main")
    assert "Total off by one" in handout and "Q1." not in handout and "brief.md" not in handout
    assert call(rt, "review", base="main") == handout
    body = call(rt, "preview_pr", base="main", title="Example")
    assert "preview_id" in body and "Round one" in body and "\nStill open\n" not in body
    assert "Earlier finding not retested" not in body and "Second look not run" not in body
    run = rt.store.for_checkout(root, "topic")
    assert run.id != before.id and not run.scope.dirty
    sent = sync._round(rt.store, run.id)
    assert sent["same"] == 1 and "delta" not in sent and "same" not in sync._round(rt.store, before.id)
    assert [i.data.title for i in current(rt, "finding")] == ["Total off by one", "Typo in a message"]
    assert {how for _, how in current(rt, "review")[0].data.agents} == {"carried"}
    # Carried looks are not counted again; the author's own finding is not one CodeCop raised.
    assert body.count("[!CAUTION]") == 1 and "Only affects a debug message" in body
    # The next edit is compared with the carried round.
    (root / "other.py").write_text('db.execute("SELECT id FROM gadgets LIMIT 5")\n')
    assert "these files changed: other.py." in call(rt, "review", base="main")


def test_review_identifies_the_commit_and_flags_unread_edits(loop):
    rt, root = loop
    git(root, "branch", "main")

    def round_on(code, second_look, committed=True):
        (root / "example.py").write_text(code)
        if committed:
            git(root, "add", "-A")
            git(root, "commit", "-qm", "work")
        call(rt, "review", base="main")
        folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
        if second_look:
            (folder / "second-look.md").write_text("Points:\n- none\n")
        call(rt, "note", review="Draft")
        head = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
        return preview(rt), f"`{head[:7]}`"

    body, base = round_on("x = 1\n", True, committed=False)
    assert base not in body  # the change is not in that commit
    body, head = round_on("x = 2\n", True)
    assert head in body and "Second look not run" not in body
    body, head = round_on("x = 3\n", False)
    assert head in body
    assert "round 3," in body and "Second look not run" in body


def test_the_summary_says_what_is_open_and_a_point_answered_after_the_commit_counts(loop):
    """The summary follows the author's opening and names an unanswered point; built twice, the text is the same. A
    point answered after a commit of the same content counts as answered in the round its look ran."""
    rt, root = loop
    git(root, "branch", "main")
    folder, ids = start(rt)
    point = ("existing: the widget listing at example.py:1 answers anyone, signed in or not, with every widget of every "
             "account; an attacker sends GET / and reads them all")
    (folder / "security.md").write_text(f"Points:\n- {point}\n")
    (folder / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", changes=[], review="# Widgets in one query\n\nThe list reads its widgets in one query.\n\n## Evidence\n\nTimed.",
         answers=dict.fromkeys(ids, NAMED))
    body = preview(rt)
    assert body.index("in one query.") < body.index("**Still open:**") and "## Evidence" not in body  # local: no full review fold
    assert "**Still open:** 1 reviewer point not answered." in body and preview(rt) == body
    assert "an attacker sends" not in body  # an existing problem's steps stay out of the text
    commit(root)
    call(rt, "review", base="main")
    call(rt, "note", answers={"A1": "Not checked, reported to the maintainers privately."})
    body = preview(rt)
    answered = kept(rt)["points"]
    assert "Still open" not in body and "(1 over 1 round, 1 answered" in answered
    assert "- R1 A1 (security look): " + point[:100] in answered and "reported to the maintainers" in answered


def test_a_file_too_large_to_read_changes_only_when_its_content_does(loop):
    rt, root = loop
    git(root, "branch", "main")
    (root / "generated.json").write_text("[" + "0," * 1_100_000 + "0]\n")  # over the 2 MB read limit
    start(rt)
    call(rt, "note", review="Round one", second_look="Points:\n- none\n")
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    info = rt.store.handout(rt.store.for_checkout(root, "topic").id)
    assert info["delta"]["files"] == ["example.py"]
    (Path(info["folder"]) / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", review="Round two")
    commit(root)
    call(rt, "review", base="main")
    assert rt.store.handout(rt.store.for_checkout(root, "topic").id).get("same")


def test_without_a_second_look_the_next_round_is_full(loop):
    rt, root = loop
    round_one(rt, root, second_look=False)
    (root / "example.py").write_text(CODE + "x = 1\n")
    handout = call(rt, "review", base="main")
    latest = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    assert "files changed:" not in handout and not (latest / "review-before.md").exists()
    assert "-- . " in (latest / "brief.md").read_text()


def test_a_new_screenshot_asks_for_the_screens_look_again(loop):
    rt, root = loop
    folder, _ = round_one(rt, root)
    (folder / "proofs/list.png").write_bytes(PNG)
    (folder / "screen-look.md").write_text("Points:\n- none\n")
    call(rt, "note", screens={"component": "x", "path": "proofs/list.png", "shows": "Widget list"})
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    latest = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    (latest / "second-look.md").write_text("Points:\n- none\n")
    (latest / "decisions-look.md").write_text("Points:\n- none\n")
    call(rt, "note", screens={"component": "x", "path": str(folder / "proofs/list.png"), "shows": "Widget list"})
    assert dict(current(rt, "review")[0].data.agents)["screens look"] == "carried"
    (latest / "proofs/list.png").write_bytes(PNG[:-1] + b"\1")
    call(rt, "note", screens={"component": "x", "path": "proofs/list.png", "shows": "Widget list"})
    assert dict(current(rt, "review")[0].data.agents)["screens look"] == "not run"
    assert "screens look" in preview(rt).lower()
    # Resubmitting a carried file explicitly cannot pass it off as a review of a replacement.
    (latest / "screen-look.md").write_text("Points:\n- none\n")
    call(rt, "note")
    (root / "example.py").write_text(CODE + "x = 2\n")
    call(rt, "review", base="main")
    folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    assert (folder / "screen-look.md").is_file()
    call(rt, "note", screen_look_file=str(folder / "screen-look.md"),
         screens={"component": "x", "path": str(latest / "proofs/list.png"), "shows": "Same list"})
    assert saved(rt)["screen_look"]
    (folder / "proofs/list.png").write_bytes(PNG)
    call(rt, "note", screen_look_file=str(folder / "screen-look.md"),
         screens={"component": "x", "path": "proofs/list.png", "shows": "Replaced"})
    assert not saved(rt).get("screen_look")


def git(root, *args):
    subprocess.run(["git", "-C", root, "-c", "user.name=T", "-c", "user.email=t@example.org", *args], check=True, capture_output=True)


@pytest.mark.parametrize("how", ["merge", "rebase"])
def test_base_moved_the_agent_names_what_still_belongs(loop, how):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "proofs/run.txt").write_text("before 2 s, after 0.1 s")
    call(rt, "note", findings=[{"component": "x", "title": "Slow list", "where": "example.py:1", "state": "fixed", "proof": "proofs/run.txt"},
                               {"component": "x", "title": "Wrong total", "where": "example.py:2"},
                               {"component": "x", "title": "Old typo", "state": "pre_existing"}])
    # Main moves on mid-work and the branch takes it in.
    git(root, "stash", "-u")
    if how == "rebase":
        git(root, "commit", "-qm", "topic work", "--allow-empty")
    git(root, "checkout", "-q", "-b", "main", "HEAD~1" if how == "rebase" else "HEAD")
    (root / "other.txt").write_text("o")
    git(root, "add", "other.txt")
    git(root, "commit", "-qm", "main moves")
    git(root, "checkout", "-q", "topic")
    git(root, *(["rebase", "-q", "main"] if how == "rebase" else ["merge", "-q", "--no-edit", "main"]))
    git(root, "stash", "pop")
    _, ids = start(rt, CODE + "x = 2\n")
    assert not any(k.startswith("F") for k in ids)  # none is a point to retest
    handout = call(rt, "review", base="HEAD")
    assert ("The base moved since the last review (main merged or rebased). Name in `from` the ids whose work is still in this\n"
            "change; the others are not kept:\n- F1 fixed (Slow list); F2 open (Wrong total); F3 existing (Old typo)") in handout
    assert "Retest each" not in handout and "Settled in" not in handout
    result = call(rt, "note", findings=[{"component": "x", "title": "Slow list", "state": "fixed", "from": "F1"},
                                        {"component": "x", "title": "Wrong total: 3 cents off per order", "where": "example.py:2", "from": "F2"}])
    assert "Not kept, base moved: F3." in result and "Kept from last round" not in result
    assert figures(rt)["state"] == {"fixed": 1, "open": 1}  # the named fix keeps its proof


def test_relisting_under_the_same_title_is_the_earlier_finding(loop):
    """Step 4 asks for earlier findings through their F id; one sent again under its own title is still that finding,
    not a second one, and keeps its proof."""
    rt, root = loop
    folder, _ = start(rt)
    (folder / "proofs/run.txt").write_text("before 2 s, after 0.1 s")
    call(rt, "note", findings={"component": "x", "title": "Slow list", "where": "example.py:1", "state": "fixed", "proof": "proofs/run.txt"})
    start(rt, "x = 1\n")
    handout = call(rt, "review", base="HEAD")
    assert "\n- F1 fixed (Slow list)" in handout and "with proof; one from the last review only through its F id in `from`)" in handout
    assert "Retest each" not in handout and "nothing from the last review is reused" not in handout
    result = call(rt, "note", findings={"component": "x", "title": "Slow list", "where": "example.py:1", "state": "fixed"})
    assert "Kept from last round" not in result
    assert figures(rt)["state"] == {"fixed": 1}


def test_two_f_ids_merge_into_one(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", findings=[{"component": "x", "title": "Slow list (missing)", "where": "example.py:1"},
                               {"component": "x", "title": "Slow list (second look)", "where": "example.py:1"}])
    start(rt, "x = 1\n")
    result = call(rt, "note", findings={"component": "x", "title": "Slow list: one cause", "state": "fixed", "from": "F1, F2"})
    assert "Kept from last round" not in result and figures(rt)["state"] == {"fixed, agent's word": 1}
    assert current(rt, "finding")[0].corrects  # the first id is what it corrects


def test_one_point_round_prints_numbers():
    class Row:
        def __init__(self, kind, data):
            self.kind, self.data, self.id, self.run_id, self.corrects = kind, data, kind, "run", ""
    rows = [Row("finding", c.Finding("Slow", "open", sources=("own",))),
            Row("review", c.Review(1, "", (), (("D1", True, ()), ("S1", True, ())), (("second look", "ran"),)))]
    assert value.line(value.figures(rows)).endswith(
        "1 problem, 0 of them raised by CodeCop's questions or fresh agents; 0 fixed with evidence, 1 open."
        " Fresh agents raised 1 point over 1 round: 1 answered, 0 led to findings.")


def test_carried_findings_credit_no_points(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", answers={"D1": "finding", "R1": "fine"}, findings={"component": "x", "title": "Query per widget", "where": "example.py:1", "from": "D1"})
    _, ids = start(rt, 'x = 1\ndb.execute("SELECT * FROM orders")\n')  # another query is D1 now
    call(rt, "note", answers={k: "no problem here" for k in ids})
    assert figures(rt)["points"]["findings"] == 0 and len(current(rt, "finding")) == 1


def test_a_shorter_list_in_the_same_round_retains_open_findings(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", findings=[{"component": "x", "title": "A", "where": "example.py:1"}, {"component": "x", "title": "B", "where": "example.py:2"}])
    result = call(rt, "note", findings={"component": "x", "title": "C, found later", "where": "example.py:1"})
    assert [i.data.title for i in current(rt, "finding")] == ["C, found later", "A", "B"]
    assert "No longer" not in call(rt, "note", answers={"D1": "ok"})
    assert "No longer" not in call(rt, "note", findings={"component": "y", "title": "C, found later", "where": "example.py:1"})


def test_revisiting_a_reviewed_state_reuses_its_round(loop):
    """Documented, not fixed: runs are keyed by the snapshot, so reviewing round one's code again reuses round one's
    hand-out and preserves unresolved findings from that snapshot."""
    rt, root = loop
    start(rt)
    call(rt, "note", findings=[{"component": "x", "title": "X open", "where": "example.py:1"}, {"component": "x", "title": "Kept", "where": "example.py:2"}])
    start(rt, "x = 1\n")
    call(rt, "note", findings={"component": "x", "title": "X fixed", "state": "fixed", "from": "F1"})
    _, ids = start(rt)
    assert not any(k.startswith("F") for k in ids)
    call(rt, "note", findings={"component": "x", "title": "New problem", "where": "example.py:1"})
    assert figures(rt)["state"] == {"open": 3}  # both original problems are back with the old code


def test_note_after_the_code_changed_keeps_the_round(loop):
    rt, root = loop
    assert surface.call("note", {"checkout": str(root), "answers": {"D1": "x"}})[0] == "Call review on the current change first."
    folder, _ = start(rt)
    reviewed = rt.store.for_checkout(root, "topic")
    (folder / "breaks.md").write_text("Points:\n- example.py:1 one query per widget\n")
    (root / "example.py").write_text("db.execute('SELECT id FROM widgets WHERE id IN ?')\n")  # fixed before note
    (root / "kept.txt").write_text("a test log written after the fix")
    (root / "docs.md").write_text("Widgets are read in one query.\n")
    git(root, "add", "docs.md")
    (folder / "view.png").write_bytes(PNG)
    # The usual development note: fixed right after the review, then the changes, marks and proof of the fix.
    result = call(rt, "note", answers={"D1": {"answer": "batched now", "part": "widget list", "name": "widgets"}, "B1": "timed 2 s, fixed"},
                  changes={"before": "One", "after": "Two", "after_refs": ["example.py:1"], "component": "Widget list"},
                  learnings={"globs": ["*.py"], "say": "Batch reads", "example": "x", "source": "review"},
                  screens={"shows": "x", "component": "x", "path": "view.png", "marks": [{"box": [0, 0, 4, 4], "change": "C1", "says": "Saved"}]},
                  findings=[{"component": "x", "title": "Query per widget: 2 s at 1000", "where": "example.py:1", "from": "B1, D1",
                             "impact": "slow_or_down", "proof": "kept.txt, docs.md"},
                            {"component": "x", "title": "Wrong total", "where": "example.py:1", "from": "D1"}])
    # The code moved: the one next step is another review, not the preview.
    assert "review again" in result.splitlines()[-1] and "Call preview_pr" not in result
    assert "changes[1] = C1" in result and "Skipped learnings[1] (code changed since review; send it after the next review)." in result
    assert "file not found" not in result and "marks" not in result
    text, failed = surface.call("preview_pr", {"checkout": str(root), "title": "x", "base": "main"})
    assert failed and "review again" in text
    found = [i for i in rt.store.current_items(reviewed.id) if i.kind == "finding"]
    assert [f.data.sources for f in found] == [("B1", "D1"), ("D1",)] and not found[0].data.missing
    assert [(b.name, b.tracked) for b in found[0].data.blobs] == [("kept.txt", ""), ("docs.md", "docs.md")]
    change, = [i for i in rt.store.current_items(reviewed.id) if i.kind == "change"]
    assert change.data.after_refs[0].line == 1 and saved(rt)["screens"][0]["marks"][0]["change"] == change.id
    review_item, = [i for i in rt.store.current_items(reviewed.id) if i.kind == "review"]
    assert {k: a for k, a, _ in review_item.data.points} == {"D1": True, "R1": False, "B1": True}
    _, ids = start(rt, "db.execute('SELECT id FROM widgets WHERE id IN ?')\n")
    assert "file not found" not in preview(rt)
    assert [ids[k][0] for k in ("F1", "F2")] == ["Query per widget: 2 s at 1000 (example.py:1)", "Wrong total (example.py:1)"]
    call(rt, "note", findings=[{"component": "x", "title": "Widgets read in one query", "state": "fixed", "from": "F1"}])
    assert [i.corrects for i in current(rt, "finding")] == [f.id for f in found]


def test_later_round_carries_the_starting_looks(loop):
    """Fresh agents are the cost of a round: a later round on the same base asks again only for the second look."""
    rt, root = loop
    folder, _ = start(rt)
    (folder / "missing.md").write_text("Points:\n- exports.py never counts widgets\n")
    (folder / "breaks.md").write_text("Points:\n- one query per widget at 10k\n")
    (folder / "rules.json").write_text(json.dumps([{"before": "Ten per page", "after": "Five per page", "places": "example.py:1"}]))
    (folder / "security.md").write_text("Entry points:\n- example.py:1 | route | anyone | none\nPoints:\n- introduced: open listing example.py:1\n")
    (folder / "second-look.md").write_text("Points:\n- total off by one\n")
    (folder / "proofs/w1.txt").write_text("GET / -> 200 signed out")
    call(rt, "note", review="Round one", answers={"M1": "no change needed, exports.py counts them", "B1": "no change needed, batched", "S1": "fixed",
                                                  "A1": "no change needed, listing is public by design", "W1": "anyone, proofs/w1.txt"},
         findings={"component": "x", "title": "Total off by one", "where": "example.py:2", "from": "S1"})
    latest, _ = start(rt, 'db.execute("SELECT id FROM widgets")\nre.compile(value)\nx = 1\n')
    handout = call(rt, "review", base="HEAD")
    assert "your answers to their points, carry over" in handout
    assert "- missing (missing-brief.md)" not in handout and "brief.md" in handout
    assert all((latest / name).read_text() == (folder / name).read_text() for name in ("missing.md", "breaks.md", "security.md"))
    assert json.loads((latest / "rules.json").read_text()) == [{"before": "Ten per page", "after": "Five per page", "places": ["example.py:1"]}]
    (latest / "second-look.md").write_text("Points:\n- nothing new\n")
    (latest / "decisions-look.md").write_text("Points:\n- none\n")
    (latest / "view.png").write_bytes(PNG)
    (latest / "screen-look.md").write_text("Points:\n- none\n")
    (latest / "proofs/total.txt").write_text("Total equals 6")
    # The agent corrects the rule list: its own list numbers from C1, so a mark names the change it means.
    result = call(rt, "note", review="Round two", answers={"S1": "no change needed, checked", "D1": "ok", "R1": "ok", "F1": "repaired"},
                  findings={"component": "x", "title": "Total right now", "state": "fixed", "from": "F1", "proof":"proofs/total.txt"},
                  changes=[{"before": "Ten per page", "after": "Six per page"}, {"before": "A", "after": "B"}],
                  screens={"shows": "x", "component": "x", "path": "view.png", "marks": [{"box": [0, 0, 4, 4], "change": "C2", "says": "B"}]})
    assert "changes[1] = C1" in result and "changes[2] = C2" in result
    assert "missing" not in result.split("\n")[0] and "Skipped" not in result and "Still open" not in result
    mark, = saved(rt)["screens"][0]["marks"]
    assert next(i for i in current(rt, "change") if i.id == mark["change"]).data.after == "B"
    agents = dict(current(rt, "review")[0].data.agents)
    assert agents == {"second look": "ran", "missing anywhere else": "carried", "business rules": "carried",
                      "break look": "carried", "security look": "carried", "decisions look": "ran", "screens look": "ran"}
    body = preview(rt)
    assert "or no usable answer" not in body
    assert "Now: Six per page" in body and "exports.py counts them" in kept(rt)["points"] and "not run" not in body.lower()
    # A way in checked with proof in round one is still checked with proof once carried.
    way, = [p for p in value.places(rt.store.handout(rt.store.for_checkout(root, "topic").id), current(rt)) if p["id"] == "W1"]
    assert way["how"] == "proof"
    # A look started again replaces what it carried, and its points want answers again.
    (latest / "missing.md").write_text("Points:\n- imports.py never counts widgets\n")
    result = call(rt, "note")
    assert "M1 (missing anywhere else): imports.py never counts widgets" in result
    assert dict(current(rt, "review")[0].data.agents)["missing anywhere else"] == "ran"


def test_test_counts_screen_sides_and_marks_on_findings(loop):
    rt, root = loop
    folder, _ = start(rt)
    for name in ("before.png", "after.png"):
        (folder / name).write_bytes(PNG)
    result = call(rt, "note",
                  steps={"kind": "tests", "seconds": 31, "what": "pytest -q", "passed": 525, "failed": 2},
                  findings=[{"component": "x", "title": "Total off by one", "where": "example.py:2"}],
                  screens=[{"shows": "x", "component": "x", "path": "before.png", "side": "before", "of": "Cart page"},
                           {"shows": "x", "component": "x", "path": "after.png", "side": "later", "of": "Cart page",
                            "marks": [{"box": [0, 0, 4, 4], "says": "Total", "finding": 1}, {"box": [0, 0, 4, 4], "finding": "F9"}]}])
    assert "screens[2].marks[2] (unknown finding)" in result
    step, = current(rt, "review")[0].data.steps
    assert (step.passed, step.failed) == (525, 2)
    finding, = current(rt, "finding")
    before, after = saved(rt)["screens"]
    assert (before["side"], before["of"], "side" in after, after["of"]) == ("before", "cart page", False, "cart page")
    assert after["marks"] == [{"box": [0, 0, 4, 4], "says": "Total", "finding": finding.id}]
    # A later round names the same finding by its F id.
    start(rt, CODE + "x = 1\n")
    (Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"]) / "after.png").write_bytes(PNG)
    call(rt, "note", findings={"component": "x", "title": "Total right now", "state": "fixed", "from": "F1", "proof":"proofs/total.txt"},
         screens={"shows": "x", "component": "x", "path": "after.png", "marks": [{"box": [0, 0, 4, 4], "says": "Total", "finding": "F1"}]})
    assert saved(rt)["screens"][0]["marks"][0]["finding"] == current(rt, "finding")[0].id


def test_round_sends_what_a_page_needs(connected):
    """Scope, size, kinds of code, not-checked lines, answers and system go with each Review; needs, error and component
    are the agent's optional words, and the next hand-out lists the project's earlier ones."""
    rt, root = connected
    start(rt)
    error = "psycopg.OperationalError: connection to server at 127.0.0.1 failed " + "x" * 300
    call(rt, "note", review="# Review: Widgets load in one query\n\nBody", answers={"D1": "2 queries at 10k rows", "R1": "fine"},
         not_checked={"what": "Plan on PostgreSQL", "why": "needs_service", "detail": "SQLite only", "needs": " Postgres >= 15"},
         steps=[{"kind": "tests", "seconds": 40, "outcome": "blocked", "blocked_by": "needs_service", "needs": "postgres",
                 "error": error, "what": "pytest"}, {"kind": "build", "seconds": 12, "needs": "make", "what": "make"}],
         findings={"title": "One query per widget", "where": "example.py:1", "from": "D1", "component": "Widget list"},
         changes={"before": "Ten per page", "after": "Five per page", "after_refs": ["example.py:1"], "component": "widget list"})
    review = current(rt, "review")[0].data
    assert [(s.needs, s.error and s.error[:7], len(s.error or "")) for s in review.steps] == [("postgres", "psycopg", 200), (None, None, 0)]
    assert current(rt, "finding")[0].data.component == current(rt, "change")[0].data.component == "widget list"
    row = [r for r in sync._batch(rt)[0]["rows"] if r["item"]["data"]["type"] == "Review"][-1]
    round_ = row["round"]
    assert round_["files"] == [{"path": "example.py", "added": 2, "removed": 0, "new": True, "deleted": False}]
    assert (round_["added"], round_["removed"], round_["dirty"], round_["title"]) == (2, 0, True, "Widgets load in one query")
    assert round_["aspects"]["query"] == 1 and round_["answers"]["D1"] == "2 queries at 10k rows"
    assert round_["unchecked"] == [{"what": "Plan on PostgreSQL", "why": "needs_service", "detail": "SQLite only", "needs": "postgres"}]
    assert round_["os"] and round_["version"] and len(round_["head"]) == 40
    # A pull request CodeCop published, then read again on GitHub.
    assert sync._batch(rt)[0]["pulls"] == []
    published(rt, 9)
    publish._keep(rt, {"number": 9, "base": {"ref": "main"}, "draft": False, "merged": True, "html_url": "u",
                       "created_at": "2026-03-04T10:00:00Z", "merged_at": "2026-03-05T09:00:00Z"})
    assert sync._batch(rt)[0]["pulls"] == [{"number": 9, "base": "main", "draft": False, "opened": "2026-03-04T10:00:00Z",
                                            "state": "merged", "state_at": "2026-03-05T09:00:00Z", "url": "u"}]
    start(rt, CODE + "x = 1\n")
    handout = call(rt, "review", base="HEAD")
    assert "reuse a listed one when it fits (named before for these files: widget list)." in handout and "any version in detail (postgres);" in handout


def test_places_say_how_each_was_checked_and_go_with_the_round(connected):
    """Every place on the changed lines is recorded; a setting the change introduces is asked once for all its lines, one
    it only reads or whose name the line does not show is listed only; any other kind is asked too. Coverage counts the
    asked places by their answers."""
    rt, root = connected
    (root / "conf.py").write_text('TIMEOUT = os.environ.get("OLD_TIMEOUT")\n')
    commit(root)
    folder, ids = start(rt, CODE + 'flag = os.environ["NEW_FLAG"]\nagain = os.getenv("NEW_FLAG")\n'
                        'old = os.environ.get("OLD_TIMEOUT")\nfn = config.get(key)\napp.get("/widgets")\n')
    assert set(ids) == {"D1", "R1", "E1", "P1"}
    run = rt.store.for_checkout(root, "topic")
    info = rt.store.handout(run.id)
    places = {(p[0], p[1]): p for p in info["places"]}
    assert places["setting", "example.py:3"][3:] == ["NEW_FLAG", True, "E1"] and places["setting", "example.py:4"][5] == "E1"
    assert places["setting", "example.py:5"][3:] == ["OLD_TIMEOUT", False, ""]
    assert places["setting", "example.py:6"][3:] == ["", False, ""]
    assert places["route", "example.py:7"][5] == "P1" and places["regex", "example.py:2"][5] == "R1"
    (folder / "proofs/plan.txt").write_text("Index Scan using widgets_pkey")
    result = call(rt, "note", answers={"D1": "10k rows, tested at 10k, plan in proofs/plan.txt", "R1": "not checked no_tool: no fuzzer",
                                       "E1": "default off, set in deploy env, see proofs/gone.txt", "other.py:9": {"answer": "a cache read", "part": "widgets", "name": "widget cache", "kind": "cache"}})
    assert "proofs/gone.txt not found" in result
    # A later note keeps the proof of an answer it does not resend.
    call(rt, "note", answers={"R1": "not checked no_tool: still no fuzzer"})
    counts = value.coverage(value.places(info, current(rt)))
    zero = dict.fromkeys(("listed", "asked", "proof", "answered", "not_checked", "added"), 0)
    assert counts["query"] == zero | {"listed": 1, "asked": 1, "proof": 1}
    assert counts["regex"] == zero | {"listed": 1, "asked": 1, "not_checked": 1}
    assert counts["setting"] == zero | {"listed": 4, "asked": 2, "answered": 2}
    assert counts["route"] == zero | {"listed": 1, "asked": 1} and counts["cache"] == zero | {"added": 1}
    asked, proof, word = (sum(c[k] for c in counts.values()) for k in ("asked", "proof", "answered"))
    body = preview(rt)
    assert (asked, proof, word) == (5, 1, 2)
    assert "example.py:7" in body and "still no fuzzer" not in body
    assert signin.server() not in body  # connected: its own record's link
    round_ = [r for r in sync._batch(rt)[0]["rows"] if r["item"]["data"]["type"] == "Review"][-1]["round"]
    assert round_["coverage"] == counts and round_["places_more"] == 0 and round_["answers"]["E1"].startswith("default off")
    sent = {(p["aspect"], p["where"]): p for p in round_["places"]}
    assert (sent["query", "example.py:1"]["how"], sent["setting", "example.py:4"]["how"], sent["setting", "example.py:5"]["how"]) == ("proof", "answered", "")
    assert sent["cache", "other.py:9"]["answer"] == "a cache read" and sent["setting", "example.py:3"]["line"] == 'flag = os.environ["NEW_FLAG"]'


def test_connected_note_sends_the_round_without_a_pull_request(connected):
    rt, root = connected
    folder, _ = start(rt)
    (folder / "proofs/bench.txt").write_text("2.1 s before, 0.2 s after")
    (folder / "view.png").write_bytes(PNG)
    call(rt, "note", review="Review text", answers={"D1": {"answer": "stored answer", "part": "widgets", "name": "list"}}, second_look_unavailable="private why",
         findings=[{"component": "x", "title": "Fixed slow list: 2.1 s to 0.2 s", "state": "fixed", "proof": str(folder / "proofs/bench.txt"), "from": "D1"},
                   {"component": "x", "title": "Wrong total", "where": str(root / "example.py") + ":1"}],
         changes=[{"before": "Ten per page", "after": "Five per page", "component": "widgets"}],
         screens={"shows": "x", "component": "x", "path": "view.png", "marks": [{"box": [0, 0, 4, 4], "change": "C1", "says": "Five rows"}]})
    payload, links, missing = sync._batch(rt)
    # The round goes as a publication would: review, findings, rules, texts, screenshots and proof files, no PR yet.
    kinds = sorted(r["item"]["data"]["type"] for r in payload["rows"])
    assert kinds.count("Finding") == 2 and {"Review", "Change", "Report"} <= set(kinds)
    fields = {r["item"]["data"]["field"] for r in payload["rows"] if r["item"]["data"]["type"] == "Report"}
    assert {"review", "screens"} <= fields
    assert all(r["pr"] is None and r["head"] is None for r in payload["rows"]) and len(payload["files"]) == 2 and not missing
    raw = json.dumps(payload)
    # Share the rule and the missing review. The raw failure explanation stays local.
    assert "Five per page" in raw and "private why" not in raw
    assert all(x not in raw for x in (str(root), str(folder)))
    assert '"bench.txt"' in raw and '"example.py:1"' in raw
    assert not any(r["item"]["data"]["type"] in ("Learning", "Fact") for r in payload["rows"])
    rt.store.acknowledge(1, [(key, link[0]) for key, link in links.items()])
    assert sync._batch(rt)[0]["rows"] == []
    published(rt, 9)
    again = sync._batch(rt)[0]["rows"]
    assert {r["item"]["id"] for r in again} >= {r["item"]["id"] for r in payload["rows"]} and {r["pr"] for r in again} == {9}
    # A step goes with its kind, seconds, outcome and its command, without the checkout's own path, cut short.
    call(rt, "note", steps={"kind": "tests", "seconds": 31, "what": f"pytest -q {root}/tests/case.py " + "x" * 300})
    rows = [r for r in sync._batch(rt)[0]["rows"] if r["item"]["data"]["type"] == "Review" and r["item"]["data"]["steps"]]
    step = rows[-1]["item"]["data"]["steps"][0]
    assert step["seconds"] == 31.0 and step["what"].startswith("pytest -q tests/case.py x") and len(step["what"]) == 160


def test_carried_proof_reaches_the_console(connected):
    rt, root = connected
    folder, _ = start(rt)
    (folder / "proofs/run.txt").write_text("2 s before, 0.1 s after")
    call(rt, "note", findings={"component": "x", "title": "Slow list", "where": "example.py:1", "state": "fixed", "proof": "proofs/run.txt"})
    start(rt, "x = 1\n")
    call(rt, "note", answers={})
    saved = published(rt, 9)
    blob, = [b for i in current(rt, "finding") for b in i.data.blobs]
    assert blob in saved.uploads and blob.sha256 in sync._batch(rt)[0]["files"]


def test_proof_named_only_in_an_answer_reaches_the_console(connected):
    rt, root = connected
    folder, _ = start(rt)
    (folder / "proofs/plan.txt").write_text("Index Scan using widgets_pkey")
    call(rt, "note", answers={"D1": "tested at 10k rows, plan in proofs/plan.txt"})
    blob, = [b for i in current(rt, "report") if i.data.field == "answers" for b in i.data.blobs]
    payload = sync._batch(rt)[0]
    assert "answers" in {r["item"]["data"].get("field") for r in payload["rows"]} and blob.sha256 in payload["files"]
    rt.store.save_sharing(c.Sharing(testing=False))
    call(rt, "note", answers={"D1": "tested at 10k rows, plan in proofs/plan.txt", "R1": "fine"})
    payload = sync._batch(rt)[0]
    assert "answers" not in {r["item"]["data"].get("field") for r in payload["rows"]} and not payload["files"]


def test_note_after_publication_then_new_work(connected):
    rt, root = connected
    start(rt)
    call(rt, "note", findings={"component": "x", "title": "First pull request's problem", "where": "example.py:1"})
    first = published(rt, 9)
    call(rt, "note", answers={"D1": "late answer"})
    rt.store.acknowledge(1, [(k, p) for k, p, _ in rt.store.publications(pending=True)])
    commit(root)
    start(rt, "x = 1\n")
    assert "Not kept, base moved: F1." in call(rt, "note", findings={"component": "x", "title": "New problem", "where": "example.py:1", "state": "fixed", "impact": "upkeep"})
    second = published(rt, 10)
    fixed, = current(rt, "finding")
    assert fixed.id in second.item_ids and fixed.data.title == "New problem" and fixed.data.state == "fixed" and not fixed.data.blobs
    assert not set(first.item_ids) & set(second.item_ids)
    rows = sync._batch(rt)[0]["rows"]
    assert rows and {r["pr"] for r in rows} == {10} and not set(first.item_ids) & {r["item"]["id"] for r in rows}


def test_old_store_does_not_crash(loop):
    rt, root = loop
    start(rt)
    run = rt.store.for_checkout(root, "topic")
    info = rt.store.handout(run.id)
    info.pop("started")
    info.pop("earlier")
    info.pop("places")
    rt.store.issue(run.id, info, fingerprint(root))
    old = c.make_item(run, rt.store.operation("review").id, (), rt.by, rt.now(),
                      c.Report("findings", json.dumps([{"component": "x", "title": "Old format", "state": "open", "missing": ["x.txt"]}])))
    lines = c.make_item(run, rt.store.operation("review").id, (), rt.by, rt.now(), c.Report("not_checked", '["Cache — offline"]'))
    rt.store.save(run.id, {"findings": [old], "not_checked": [lines]})
    call(rt, "note", answers={"D1": "ok"})
    assert current(rt, "review")[0].data.started == "" and current(rt, "review")[0].data.not_checked == ("",)
    # A round handed out before places were recorded sends no places or coverage, rather than none.
    assert not {"places", "coverage"} & sync._round(rt.store, run.id).keys()
    assert "- Cache — offline" in preview(rt)
    call(rt, "context", goal="widgets")
    _, ids = start(rt, "x = 1\n")
    assert not any(k.startswith("F") for k in ids)


def test_every_kind_of_place_is_asked_once_and_counted(loop):
    """A model call, a route and a screen on the changed lines are asked like queries: one id per kind and file, one
    question line per kind, the answer under each id counted in coverage, and a proof moves the count with proof."""
    rt, root = loop
    (root / "page.tsx").write_text('export const Ask = () => <button onClick={send}>Ask</button>;\n')
    folder, ids = start(rt, CODE + 'reply = client.messages.create(model=m, messages=a)\n'
                        'again = client.messages.create(model=m, messages=b)\napp.post("/ask", ask)\n')
    assert set(ids) == {"D1", "R1", "P1", "P2", "P3"}
    run = rt.store.for_checkout(root, "topic")
    info = rt.store.handout(run.id)
    asked = {(p[0], p[1]): p[5] for p in info["places"]}
    assert asked["model call", "example.py:3"] == asked["model call", "example.py:4"] == "P1"
    assert (asked["route", "example.py:5"], asked["screen", "page.tsx:1"]) == ("P2", "P3")
    # Each place under one id; each kind's question once, and none for a kind the change does not touch.
    handout = call(rt, "review", base="HEAD")
    assert sorted(re.findall(r"^  (P\d+)  ", handout, re.M)) == ["P1", "P2", "P3"]
    assert [len(re.findall(rf"^{k}: ", handout, re.M)) for k in ("Model call", "Route", "Screen", "Migration")] == [1, 1, 1, 0]
    result = call(rt, "note", answers={"D1": "checked", "R1": "checked"},
                  not_checked={"what": "Screens need a browser", "why": "no_tool"})
    assert "example.py:3" in result and "example.py:5" in result  # the unanswered places come back as gaps
    before = value.coverage(value.places(info, current(rt)))
    assert before["model call"]["asked"] == 2 and sum(c["proof"] for c in before.values()) == 0
    (folder / "proofs/calls.txt").write_text("one request: 2 calls, 3,100 tokens in, 400 out")
    call(rt, "note", answers={"P1": "two calls per request, not batched; proofs/calls.txt",
                              "P2": "not checked needs_service: no server here", "P3": "the button sends once"})
    counts = value.coverage(value.places(info, current(rt)))
    zero = dict.fromkeys(("listed", "asked", "proof", "answered", "not_checked", "added"), 0)
    assert counts["model call"] == zero | {"listed": 2, "asked": 2, "proof": 2}
    assert counts["route"] == zero | {"listed": 1, "asked": 1, "not_checked": 1}
    assert counts["screen"] == zero | {"listed": 1, "asked": 1, "answered": 1}
    asked, proof, word = (sum(c[k] for c in counts.values()) for k in ("asked", "proof", "answered"))
    assert (asked, proof, word) == (6, 2, 3)


SECURITY = """Read the route.
Entry points:
- example.py:3 | route | anyone on the internet | none
- jobs/worker.py:10 | consumer | a peer service | signature check
- example.py:40 | command | an admin | role check
Guards:
- rule: every route under /w passes through require_user
- fact: no rate limit anywhere
Points:
- introduced: the listing is open to anyone example.py:3
"""


def test_ways_in_are_places_counted_like_queries(loop):
    """The security look's ways in are places of one more aspect: asked as W ids, checked with proof, answered or not
    checked, never counted as points raised; one at a route CodeCop asked about is that place, asked and counted once."""
    rt, root = loop
    folder, ids = start(rt, CODE + 'app.get("/w", listing)\n')
    run = rt.store.for_checkout(root, "topic")
    assert any(p[0] == "route" and p[1] == "example.py:3" and p[5] == "P1" for p in rt.store.handout(run.id)["places"])
    (folder / "security.md").write_text(SECURITY)
    (folder / "proofs/signed-out.txt").write_text("GET /w -> 200 without a session")
    result = call(rt, "note", review="Draft", answers=dict.fromkeys(set(ids) - {"P1"}, "checked"))
    assert all(f"{k} (" in result for k in ("A1", "W2", "W3")) and "W1 (" not in result and "at example.py:3" in result
    result = call(rt, "note", answers={"W1": "anyone: a signed-out request gets the list, proofs/signed-out.txt",
                                       "W2": "not checked needs_service: no broker here",
                                       "W3": "admins only, proofs/gone.txt", "A1": "fixed: require_user added"},
                  findings={"component": "x", "title": "Listing open to anyone", "where": "example.py:3", "from": "A1, W1", "impact": "security", "state": "fixed"})
    # The answer under W1 answers the route P1 it stands on.
    assert "proofs/gone.txt not found" in result and "W1 (" not in result and "A1 (" not in result and "at example.py:3" not in result
    found = value.places(rt.store.handout(run.id), current(rt))
    assert {p["id"]: p["how"] for p in found if p["aspect"] in ("way in", "route")} == {"P1": "proof", "W2": "not_checked", "W3": "answered"}
    counts = value.coverage(found)
    assert counts["way in"] == {"listed": 2, "asked": 2, "proof": 0, "answered": 1, "not_checked": 1, "added": 0}
    assert counts["route"] == {"listed": 1, "asked": 1, "proof": 1, "answered": 0, "not_checked": 0, "added": 0}
    review, = current(rt, "review")
    assert [k for k, _, _ in review.data.points if k[0] in "AW"] == ["A1"]
    assert current(rt, "finding")[0].data.sources == ("A1", "W1")
    assert sync._round(rt.store, run.id)["coverage"]["route"]["proof"] == 1


def test_exploit_steps_a_finding_names_reach_the_pull_request_whole(loop):
    """A security point a finding names keeps its exploit steps (the exact input and what happens) whole in the record the
    console and `codecop view` keep; a point no finding names is cut short. The pull request text prints neither."""
    rt, root = loop
    folder, ids = start(rt, CODE + 'app.get("/w", listing)\n')
    steps = "introduced: example.py:3 anyone sends GET /w?owner=*&limit=100000 without a session " + "and gets every row " * 20 + "END-OF-STEPS"
    other = "unconfirmed: example.py:40 " + "the admin check may be skipped " * 12 + "END-OF-OTHER"
    (folder / "security.md").write_text(f"Entry points:\n- none\nPoints:\n- {steps}\n- {other}\n")
    call(rt, "note", review="Draft", answers={**dict.fromkeys(ids, "checked"), "A1": "fixed: require_user added",
                                              "A2": "no change needed, the route is behind require_admin"},
         findings={"component": "x", "title": "Listing open to anyone", "where": "example.py:3", "from": "A1", "impact": "security", "state": "fixed"})
    body, answered = preview(rt), kept(rt)["points"]
    assert steps in answered and "END-OF-OTHER" not in answered and "A2 (security look)" in answered and "END-OF-STEPS" not in body


def test_an_existing_security_problem_is_printed_by_its_finding_not_its_steps(loop):
    """The exploit steps of a problem that was already in the code stay in the record; the text names its finding."""
    rt, root = loop
    folder, ids = start(rt)
    steps = "existing: example.py:1 anyone sends GET /widgets?all=1 without a session and gets every account's widgets END-OF-STEPS"
    (folder / "security.md").write_text(f"Points:\n- {steps}\n")
    call(rt, "note", review="Draft", answers={**dict.fromkeys(ids, NAMED), "A1": "existing, left for the maintainers"},
         findings={"component": "x", "title": "Anyone can list every account's widgets", "where": "example.py:1", "from": "A1",
                   "impact": "security", "state": "pre_existing"})
    body = preview(rt)
    assert "Anyone can list every account's widgets" in body.partition("Already in the code")[2] and "END-OF-STEPS" not in body
    assert "END-OF-STEPS" in saved(rt)["security"]


def test_security_points_answered_in_words_show_in_the_summary(loop):
    """A security point answered with no finding still shows to the reviewer, the change's own first, while Still open
    says nothing about it; one a finding names does not."""
    rt, root = loop
    folder, ids = start(rt)
    (folder / "security.md").write_text("Points:\n- unconfirmed: introduced race, owner not checked again, example.py:1; fix: check again\n"
                                        "- introduced: anyone can delete a widget, example.py:1\n"
                                        "- existing: old leak, example.py:1\n")
    call(rt, "note", review="Draft", answers={**dict.fromkeys(ids, NAMED), "A1": "Not checked: needs a narrow timing window.",
                                              "A2": "see finding", "A3": "not checked, existing"},
         findings={"component": "x", "title": "Anyone can delete a widget", "where": "example.py:1", "from": "A2",
                   "impact": "security", "state": "fixed"})
    body = preview(rt)
    assert "reviewer point" not in body and "race" not in body  # answered: not open, and not counted twice
    assert "2 other points (1 unconfirmed, 1 existing)" in body  # the one a finding names is not counted


def test_lessons_stay_in_the_record(loop):
    """A lesson remains available locally without copying it into either PR format."""
    rt, root = loop
    folder, ids = start(rt)
    call(rt, "note", review="Draft", answers=dict.fromkeys(ids, "checked"),
         learnings={"globs": ["*.py"], "say": "Read widgets in one query", "ask": "Is the read batched?",
                    "regex": r"SELECT id FROM widgets", "example": "example.py:1", "source": "review"})
    text = preview(rt)
    assert "Read widgets in one query" not in text and "Is the read batched?" not in text
    run = rt.store.for_checkout(root, "topic")
    saved = publish.preview(rt, run.id, c.Target(rt.store.project, "main", "topic", "Example", False))
    told = publish.disclosure(rt.store, saved)
    assert re.search(r"\b1 lesson\b", told)
    assert [i.data.say for i in rt.store.items(run.id, kind="learning")] == ["Read widgets in one query"]
    home.save_destination(rt.store.project, "https://console.example/api/v1/orgs/o/projects/p/memory")
    connected = home.open(root)
    connected.store.carry(rt.store.path)
    body = publish.preview(connected, run.id, c.Target(rt.store.project, "main", "topic", "Example", False)).body
    assert "Read widgets in one query" not in body


def test_security_lessons_in_force_reach_the_security_look(loop):
    """A security lesson the change matched is handed to the next security look; one that did not match, or was
    withdrawn, is not; and a security lesson lists no place of its own."""
    rt, root = loop
    folder, _ = start(rt)
    lessons = [{"globs": ["example.py"], "regex": r"db\.execute", "say": "Reads go through the tenant filter",
                "example": "example.py:1", "source": "security look", "aspect": "security"},
               {"globs": ["example.py"], "regex": r"never_called_xyz", "say": "Uploads are size-checked",
                "example": '"never_called_xyz()"', "source": "security look", "aspect": "security"},
               {"globs": ["example.py"], "regex": r"re\.compile", "say": "Patterns come from config only",
                "example": "example.py:2", "source": "security look", "aspect": "security"}]
    call(rt, "note", review="Draft", learnings=lessons)
    run = rt.store.for_checkout(root, "topic")
    withdrawn = next(i for i in rt.store.visible(run.scope, kind="learning") if i.data.say == "Patterns come from config only")
    call(rt, "note", withdraw=withdrawn.id)
    latest, ids = start(rt, CODE + "x = 1\n")
    brief = (latest / "security-brief.md").read_text()
    assert "Reads go through the tenant filter" in brief
    assert "Uploads are size-checked" not in brief and "Patterns come from config only" not in brief
    assert sum(k.startswith("L") for k in ids) == 1
    info = rt.store.handout(rt.store.for_checkout(root, "topic").id)
    assert not any(p[0] == "security" for p in info["places"])


def test_a_kind_switched_off_is_not_handed_out_and_says_so(loop):
    """A kind of check switched off for the project is not handed out, the stop hook does not wait for it, and the
    pull request text and the round record say it was switched off instead of leaving it out."""
    from codecop_core import hooks
    rt, root = loop
    rt.store.save_checks(c.Checks(("security", "second_look", "checklist")))
    (root / "example.py").write_text(CODE)
    handout = call(rt, "review", base="HEAD")
    run = rt.store.for_checkout(root, "topic")
    folder = Path(rt.store.handout(run.id)["folder"])
    assert not re.findall(r"^Q\d+\. ", handout, re.M) and "/security.md " not in handout and "/second-look.md " not in handout
    assert "/missing.md " in handout and "security look" in handout
    (folder / "review.md").write_text("Draft")
    for name in ("missing.md", "breaks.md", "decisions-look.md"):
        (folder / name).write_text("Points:\n- none\n")
    (folder / "rules.json").write_text("[]")
    assert "not yet in" not in hooks.gate(rt, {"hook_event_name": "Stop"}).reason  # it waits for no look switched off
    call(rt, "note", answers=dict.fromkeys(rt.store.handout(run.id)["ids"], "checked"))
    review, = current(rt, "review")
    assert review.data.off == ("security", "second_look", "checklist")
    assert dict(review.data.agents)["security look"] == "off" and dict(review.data.agents)["break look"] == "ran"
    line = preview(rt)
    assert "security look" not in line
    assert "Second look not run" not in preview(rt)
    home.save_destination(rt.store.project, "https://console.example/api/v1/orgs/o/projects/p/memory")
    connected = home.open(root)
    connected.store.carry(rt.store.path)  # connecting keeps the project's switches
    assert connected.store.checks().off == ("security", "second_look", "checklist")


def test_a_failing_test_run_stays_open_when_the_reviewed_tree_is_committed(loop):
    rt, root = loop
    round_one(rt, root)

    def still_open():
        run = rt.store.for_checkout(root, "topic")
        return notes.still_open(rt.store.handout(run.id), rt.store.current_items(run.id))

    passed = len(still_open())
    call(rt, "note", steps={"kind": "tests", "seconds": 20, "what": "pytest", "passed": 5, "failed": 2, "error": "test_total"})
    failing = still_open()
    assert len(failing) == passed + 1
    commit(root)
    call(rt, "review", base="main")
    assert rt.store.handout(rt.store.for_checkout(root, "topic").id)["same"] and still_open() == failing


def test_the_decisions_look_carries_until_the_developer_says_something_new(loop):
    from codecop_core import hooks
    rt, root = loop
    folder, _ = round_one(rt, root)
    (folder / "decisions-look.md").write_text("Points:\n- assumed: the page size stays at ten\n")
    call(rt, "note", answers={"U1": "kept on purpose"}, assumptions=[{"assumption": "Ten per page", "where": "example.py:1"}])
    (root / "example.py").write_text(CODE + "x = 1\n")
    handout = call(rt, "review", base="main")
    run = rt.store.for_checkout(root, "topic")
    latest = Path(rt.store.handout(run.id)["folder"])
    assert "/decisions-look.md " not in handout and "decisions-look.md" in os.listdir(latest)
    assert saved(rt)["answers"]["U1"] == "kept on purpose" and saved(rt)["assumptions"][0]["assumption"] == "Ten per page"
    (latest / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", review="Round two")
    assert dict(current(rt, "review")[0].data.agents)["decisions look"] == "carried"
    assert not [k for k in ("U1",) if k not in saved(rt)["answers"]]
    # A message from the developer since: the decisions look starts again and its points want answers again.
    hooks.record({"session_id": "s1", "cwd": str(root), "prompt": "Make it twenty per page"})
    (root / "example.py").write_text(CODE + "x = 2\n")
    handout = call(rt, "review", base="main")
    assert "/decisions-look.md " in handout and "U1" not in saved(rt).get("answers", {})


def test_connects_and_part_names_reach_the_record(connected, monkeypatch, tmp_path):
    """How the project's repositories connect is kept from round to round and sent, named by repository, never by path;
    a screenshot can name its part; the business-rules reader gets the part names earlier reviews gave these files."""
    from codecop_core import repos
    rt, root = connected
    other = tmp_path / "models-api"
    other.mkdir()
    git(other, "init", "-q")
    monkeypatch.setattr(home, "repository", lambda r: "github.com/shop/models-api" if Path(r).name == "models-api" else "github.com/shop/web")
    repos.link(rt.store.project, rt.root, str(other))
    folder, _ = start(rt)
    assert "connects" in call(rt, "review", base="HEAD")
    (folder / "view.png").write_bytes(PNG)
    result = call(rt, "note", review="Round one", changes={"before": "Ten per page", "after": "The list shows five widgets per page",
                                                          "after_refs": ["example.py:1"], "component": "Widget list"},
                  screens={"path": "view.png", "shows": "The list", "component": "Widget list"},
                  connects=[{"repo": "models-api", "how": "lists models through its /models endpoint", "where": "example.py:1"},
                            {"repo": str(other), "how": "reads its model names", "where": "example.py:2"},
                            {"repo": "/srv/elsewhere", "how": "a path"}])
    assert "connects[3]" in result and saved(rt)["screens"][0]["component"] == "widget list"
    assert [i.data.repo for i in current(rt, "connection")] == ["github.com/shop/models-api"] * 2
    # The next round keeps them until they are sent anew, and sends them; no checkout path leaves.
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="HEAD")
    latest = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    assert "widget list" in (latest / "rules-brief.md").read_text()
    call(rt, "note", review="Round two")
    kept = current(rt, "connection")
    assert len(kept) == 2 and kept[0].run_id == rt.store.for_checkout(root, "topic").id
    rows = sync._batch(rt)[0]["rows"]
    assert {r["item"]["id"] for r in rows} >= {i.id for i in kept}
    assert str(other) not in json.dumps(rows) and str(tmp_path) not in json.dumps(rows)
    # Sent again, twice in one list, it stays the one record carried into this round; a name not linked is said back.
    same = {"repo": "models-api", "how": "lists models through its /models endpoint", "where": "example.py:1"}
    result = call(rt, "note", connects=[same, same, {"repo": "payments", "how": "charges cards"}])
    assert [i.id for i in current(rt, "connection")] == [kept[0].id, current(rt, "connection")[1].id] and len(current(rt, "connection")) == 2
    assert "connects[3]" in result and "connects[1]" not in result


def test_a_places_part_and_name_are_kept_and_sent(loop):
    """A place's answer can say its part and what a person calls it; both survive into the next round with the answer
    and arrive in the round's places."""
    rt, root = loop
    folder, ids = round_one(rt, root)
    d2 = next(k for k, (_, _, where) in rt.store.handout(rt.store.for_checkout(root, "topic").id)["ids"].items() if where.startswith("other.py"))
    result = call(rt, "note", answers={d2: {"answer": "checked at 10k rows", "part": "Gadget list", "name": "gadgets"},
                                       "R1": {"answer": "fine", "part": "Widget list"}})
    assert "R1" in result.split("Stored")[1] and d2 not in result.split("Stored")[1]  # a place without a name is said back
    def sent(key):
        return next(p for p in sync._round(rt.store, rt.store.for_checkout(root, "topic").id)["places"] if p["id"] == key)
    assert (sent(d2)["part"], sent(d2)["name"], sent(d2)["answer"]) == ("gadget list", "gadgets", "checked at 10k rows")
    assert sent("R1")["part"] == "widget list" and sent("D1")["part"] == ""
    # The next round: the unchanged file's answer carries with its part and name.
    first = rt.store.for_checkout(root, "topic").id
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    assert rt.store.for_checkout(root, "topic").id != first and (sent(d2)["part"], sent(d2)["name"]) == ("gadget list", "gadgets")


def test_one_part_has_one_spelling(loop):
    """A part's name is kept the same way wherever the agent gives it: a finding, a rule, a screenshot, a place."""
    rt, root = loop
    folder, ids = start(rt)
    (folder / "view.png").write_bytes(PNG)
    call(rt, "note", findings={"title": "Sign-in fails", "component": "OAuth  Settings"},
         changes={"before": "A", "after": "The settings page lists one provider", "component": "oauth settings"},
         screens={"path": "view.png", "shows": "Settings page", "component": "OAuth Settings "},
         answers={"D1": {"answer": "checked", "part": "OAUTH settings", "name": "widgets"}})
    run = rt.store.for_checkout(root, "topic")
    spelled = {current(rt, "finding")[0].data.component, current(rt, "change")[0].data.component, saved(rt)["screens"][0]["component"],
               next(p["part"] for p in sync._round(rt.store, run.id)["places"] if p["id"] == "D1")}
    assert len(spelled) == 1


def test_what_earlier_rounds_owe_opens_the_next_hand_out(loop):
    """A place answered without its part or name, carried into the next round, is named first in its hand-out; so is a
    round handed out and never noted."""
    rt, root = loop
    round_one(rt, root)  # W1 answered as plain text
    (root / "example.py").write_text(CODE + "x = 1\n")
    def owed_by(handout):
        return handout.split("Q1.")[0].partition("\n\n")[2].split("\n\n")[0]  # the block under the first line
    owed = owed_by(call(rt, "review", base="main"))
    skipped = rt.store.for_checkout(root, "topic").id
    assert '"W1": {' in owed and skipped[:10] not in owed
    (root / "example.py").write_text(CODE + "x = 2\n")
    assert skipped[:10] in owed_by(call(rt, "review", base="main"))


def test_a_rule_named_before_keeps_its_part_in_a_later_round(loop):
    rt, root = loop
    round_one(rt, root)
    rule = {"before": "Ten per page", "after": "The list shows five widgets per page", "after_refs": ["example.py:1"]}
    call(rt, "note", changes=rule | {"component": "Widget list"})
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    call(rt, "note", review="Round two")  # the carried rules.json is read as this round's list
    assert [i.data.component for i in current(rt, "change")] == ["widget list"]
    call(rt, "note", changes=rule)  # sent again without its part
    assert [i.data.component for i in current(rt, "change")] == ["widget list"]


def test_a_listed_place_takes_the_part_and_name_answered_on_its_line():
    from types import SimpleNamespace
    info = {"places": [["setting", "a.go:72", "", "", False, ""], ["validation or parsing", "a.go:72", "", "", False, "P1"]]}
    rows = [SimpleNamespace(kind="report", data=c.Report(field, json.dumps(value)))
            for field, value in (("answers", {"P1": "checked"}), ("named", {"P1": {"part": "retention", "name": "keep_days"}}))]
    found = value.places(info, rows)
    assert {(p["part"], p["name"]) for p in found} == {("retention", "keep_days")} and len(found) == 2


def test_a_place_answered_without_its_part_and_name_makes_the_note_an_error(loop):
    """Both answers are kept; the error names the incomplete place only."""
    rt, root = loop
    start(rt)
    reply, failed = surface.call("note", {"checkout": str(root), "answers": {
        "D1": {"answer": "one query", "part": "widget list", "name": "widgets"}, "R1": "pattern is anchored"}})
    assert failed and "R1" in reply and "D1" not in reply
    assert saved(rt)["answers"] == {"D1": "one query", "R1": "pattern is anchored"}


def test_preview_waits_for_entries_owed_then_gives_the_text(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", review="Draft", changes={"before": "Ten", "after": "Five", "after_refs": ["example.py:1"]})
    args = {"checkout": str(root), "base": "main", "title": "Work"}
    reply, failed = surface.call("preview_pr", args)
    assert failed and reply.startswith("Before the pull request text") and '"component": "…"' in reply
    call(rt, "note", changes={"before": "Ten", "after": "Five", "after_refs": ["example.py:1"], "component": "widget list"})
    reply, failed = surface.call("preview_pr", args)
    assert not failed and "Now: Five" in reply


def test_a_place_the_agent_adds_says_its_kind(loop):
    """A path:line no listed place has is synced under the kind the agent gave; without one it is owed."""
    rt, root = loop
    start(rt)
    place = {"answer": "one insert per request", "part": "action log", "name": "actions"}
    reply, failed = surface.call("note", {"checkout": str(root), "answers": {"other.py:9": place}})
    assert failed and "other.py:9" in reply
    call(rt, "note", answers={"other.py:9": place | {"kind": "migration"}})
    run = rt.store.for_checkout(root, "topic")
    sent = {p["where"]: p for p in sync._round(rt.store, run.id)["places"]}
    assert (sent["other.py:9"]["aspect"], sent["other.py:9"]["name"]) == ("migration", "actions")


def test_a_listed_place_takes_the_agents_kind_when_it_is_one_of_codecops(loop):
    """A line CodeCop listed as a query that the agent says is a setting is synced as a setting; a word that is not one
    of CodeCop's kinds leaves CodeCop's."""
    rt, root = loop
    start(rt)
    kinds = {p[0]: p[5] for p in rt.store.handout(rt.store.for_checkout(root, "topic").id)["places"] if p[5]}
    query, regex = kinds["query"], kinds["regex"]
    call(rt, "note", answers={query: NAMED | {"kind": "setting"}, regex: NAMED | {"kind": "docs sentence"}})
    sent = {p["id"]: p["aspect"] for p in sync._round(rt.store, rt.store.for_checkout(root, "topic").id)["places"]}
    assert (sent[query], sent[regex]) == ("setting", "regex")


def test_screenshots_stay_with_the_work_in_later_rounds(loop):
    """A later round's note that sends no screens keeps the last round's, each saying the round it was taken in and,
    when its marks name them, the files it shows that changed since."""
    rt, root = loop
    folder, _ = round_one(rt, root)
    (folder / "view.png").write_bytes(PNG)
    call(rt, "note", screens={"path": "view.png", "shows": "Widget list", "component": "widgets",
                              "marks": [{"box": [0, 0, 4, 4], "where": "example.py:1", "says": "Rows"}]})
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    call(rt, "note", review="Round two")
    shot, = saved(rt)["screens"]
    assert (shot["shows"], shot["round"], shot["changed"]) == ("Widget list", 1, ["example.py"])


def test_a_problem_without_its_part_makes_the_note_an_error(loop):
    rt, root = loop
    start(rt)
    reply, failed = surface.call("note", {"checkout": str(root), "findings": [
        {"title": "Total off by one", "where": "example.py:2", "component": "cart"}, {"title": "Typo in a message"}]})
    owed = reply.split("Not complete yet")[1].splitlines()[0]
    assert failed and "Typo in a message" in owed and "Total off by one" not in owed
    assert len(current(rt, "finding")) == 2


def test_a_carried_rule_list_stays_the_authors(loop):
    """A list the author sent, carried into the next round as rules.json, is not credited to a fresh agent."""
    rt, root = loop
    round_one(rt, root)
    call(rt, "note", changes={"before": "Ten per page", "after": "The list shows five per page", "component": "widget list"})
    (root / "example.py").write_text(CODE + "x = 1\n")
    call(rt, "review", base="main")
    call(rt, "note", review="Round two")
    run = rt.store.for_checkout(root, "topic")
    assert [i.data.after for i in current(rt, "change")] == ["The list shows five per page"]
    assert rt.store.handout(run.id)["files"]["rules_from_file"] is False


def test_rules_the_author_sends_are_not_a_fresh_agents_answer(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", review="Round one", changes={"before": "Ten per page", "after": "Five per page", "component": "widget list"})
    assert dict(current(rt, "review")[0].data.agents)["business rules"] == "not run"
    assert "Five per page" in preview(rt)


def test_the_rules_look_answered_when_the_author_also_sends_its_own_list(loop):
    """As in real sessions: the business-rules agent writes rules.json, then the author's note sends its own changes
    with the review. The look counts as answered; the list stays in the author's words."""
    rt, root = loop
    folder, _ = start(rt)
    (folder / "rules.json").write_text(json.dumps([{"before": "Ten per page", "after": "Five per page", "places": "example.py:1"}]))
    call(rt, "note", review="Round one", changes={"before": "Ten per page", "after": "Five per page", "component": "widget list"})
    assert dict(current(rt, "review")[0].data.agents)["business rules"] == "ran"
    body = preview(rt)
    assert "Five per page" in body and "fresh AI reviewer reported" not in body


def test_a_lesson_left_out_of_a_later_note_is_named(loop):
    """learnings is the round's whole list: a later note that leaves one out says so; the same list again does not."""
    rt, root = loop
    start(rt)
    one = {"globs": ["*.py"], "say": "Read widgets in one query", "regex": r"SELECT id FROM widgets", "example": "example.py:1", "source": "review"}
    two = {"globs": ["*.py"], "say": "Anchor each pattern", "regex": r"re\.compile", "example": "example.py:2", "source": "review"}
    # One lesson refused: the note is an error that gives it back to send again; the other is stored, it is not.
    from codecop_core import surface
    result, failed = surface.call("note", {"checkout": str(root), "learnings": [one, two | {"example": "example.py:9"}]})
    assert failed and "1 lesson not stored: learnings[2]" in result and "Anchor each pattern" in (again := result.partition("corrected: ")[2]) and "Read widgets" in again
    assert [i.data.say for i in current(rt, "learning")] == ["Read widgets in one query"]
    assert "Replaced" not in call(rt, "note", learnings=[one, two])
    assert [i.data.say for i in current(rt, "learning")] == ["Read widgets in one query", "Anchor each pattern"]
    result = call(rt, "note", learnings=[two])
    assert "Replaced this round's earlier learnings (1 left out)" in result
    assert [i.data.say for i in current(rt, "learning")] == ["Anchor each pattern"]


def test_review_waits_for_reports_before_starting_a_new_round(loop):
    rt, root = loop
    folder, ids = start(rt)
    first = rt.store.for_checkout(root, "topic")
    (folder / "missing.md").write_text("Points:\n- no export\n")
    (folder / "second-look.md").write_text("Points:\n- no tests\n")
    assert start(rt)[0] == folder
    (root / "example.py").write_text(CODE + "export = True\n")
    error, failed = surface.call("review", {"checkout": str(root), "base": "HEAD"})
    assert failed and first.id[:10] in error and "missing anywhere else" in error and "second look" in error

    answers = dict.fromkeys(ids, NAMED) | {"M1": "no change needed, export present", "S1": "no change needed, ran tests"}
    result, failed = surface.call("note", {"checkout": str(root), "review": "Draft", "answers": answers})
    assert not failed, result
    data = notes.reports(rt.store.current_items(first.id))
    assert notes.points(data) == {"M1": ("missing anywhere else", "no export"), "S1": ("second look", "no tests")}
    call(rt, "review", base="HEAD")
    assert rt.store.for_checkout(root, "topic").id != first.id
    call(rt, "note", review="Final")
    assert "no export" in kept(rt)["points"] and "no tests" in kept(rt)["points"]
    assert all(not r["round"].get("unnoted") for r in view.rows(rt, "Test") if r["kind"] == "review")


def test_review_can_move_on_without_reports(loop):
    rt, _ = loop
    first, _ = start(rt)
    second, _ = start(rt, CODE + "export = True\n")
    assert first != second


def test_reviewers_before_the_first_note_and_later_skips(loop):
    rt, root = loop
    first, _ = start(rt)
    next_folder, _ = start(rt, CODE + "export = True\n")
    # The first reviewers finished after the next hand-out.
    (first / "missing.md").write_text("Points:\n- no export\n")
    (first / "rules.json").write_text("[]")
    (first / "second-look.md").write_text("Points:\n- no tests\n")
    (next_folder / "rules.json").write_text("[]")  # same report copied forward
    (next_folder / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", review="Draft", skipped={"missing": "already read", "security": "no inputs"})
    start(rt, CODE + "export = True  # enabled\n")
    call(rt, "note", review="Final", skipped={"missing": "already read", "security": "no inputs"})
    body = preview(rt)
    assert saved(rt)["skipped"]["security"] == "no inputs"
    assert "already read" not in body
    assert "nothing is left open" not in body  # two reviewers' points never reached the record
    rounds = [r["round"] for r in view.rows(rt, "Test") if r["kind"] == "review"]
    assert len(rounds) == 2 and set(rounds[0]["unnoted"]) == {"missing anywhere else", "second look"}


def test_review_line_names_the_agent_that_declines_the_security_look(loop, monkeypatch):
    rt, _ = loop
    monkeypatch.setattr(notes, "CLIENT", "reader 1")
    start(rt)
    call(rt, "note", review="Draft", skipped={"security": "declined by my rules"})
    text = preview(rt)
    assert "declined by reader" in text and "declined by my rules" not in text
    rt.store.save_checks(c.Checks(agents=("reader=off",)))
    start(rt, CODE + "value = 1\n")
    call(rt, "note", review="Final")
    assert "not handed to reader" in preview(rt)
    monkeypatch.setattr(notes, "CLIENT", "codecop cli 1")  # the command line as the caller, and no name wanted in the text
    rt.store.save_checks(c.Checks(("name_in_pr",)))
    start(rt, CODE + "value = 2\n")
    call(rt, "note", review="Final", skipped={"security": "declined by my rules"})
    text = re.sub(r"<!--.*?-->", "", preview(rt))
    assert "declined by the agent" in text and "codecop" not in text.lower()


def test_finding_answers_survive_a_commit_but_do_not_answer_new_points(loop):
    rt, root = loop
    git(root, "branch", "main")
    for n in range(3):
        (root / "example.py").write_text(f"x = {n}\n")
        call(rt, "review", base="main")
        folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
        if n:
            assert "Wrong total" in (folder / "answered.md").read_text().split("Findings and their states")[0]
        finding = dict(title="Wrong total", component="cart", **{"from": "S1" if not n else "F1,S1"})
        call(rt, "note", review="Cart", changes=[], second_look=f"Points:\n- check {n}",
             **({"findings": finding} if n < 2 else {}))
        def response():
            return sync._round(rt.store, rt.store.for_checkout(root, "topic").id)["said"][0][3]
        assert bool(response()) == (n < 2)
        commit(root)
        call(rt, "review", base="main")
        assert bool(response()) == (n < 2)


def test_screen_finding_follows_the_same_inspected_image(loop):
    rt, root = loop
    git(root, "branch", "main")
    folder, _ = start(rt, "x = 1")
    (folder / "screen-look.md").write_text("Points:\n- Count disagrees")
    (folder / "one.png").write_bytes(PNG)
    call(rt, "note", review="Draft", second_look="Points:\n- none", changes=[],
         skipped=dict.fromkeys(("missing","security","breaks"), "No matching change"),
         screens=dict(path="one.png", component="cart", shows="Count"),
         findings={"title": "Wrong count", "component": "cart", "from": "V1"})
    (root / "other.py").write_text("y = 2")
    call(rt, "review", base="main")
    call(rt, "note", review="Next", second_look="Points:\n- none")
    assert "Wrong count" in saved(rt)["answers"]["V1"]


@pytest.mark.parametrize("committed", [False, True])
def test_followup_review_diff_isolates_the_fix_and_preserves_full_inventories(loop, committed):
    import shlex

    rt, root = loop
    git(root, "branch", "main")
    (root / "unchanged.py").write_text("earlier_work = True\n")
    dialog = root / "edit dialog.py"
    dialog.write_text("keeps_panel = False\n")
    commit(root)
    call(rt, "review", base="main")
    first = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    entry = "- unchanged.py:1 | command | owner | local"
    (first / "security.md").write_text(f"Entry points:\n{entry}\nPoints:\n- none")
    call(rt, "note", changes=[], review="Dialog", second_look="Points:\n- none",
         findings=[dict(title="Older window closes", component="Schedule", state="pre_existing",
                        detail="Same failure on main")])
    dialog.write_text("keeps_panel = True\n")
    if committed:
        commit(root)
    call(rt, "review", base="main")
    run = rt.store.for_checkout(root, "topic")
    info = rt.store.handout(run.id)
    assert "F1" not in info["ids"]
    for brief in ("brief", "missing-brief", "break-brief", "screens-brief", "rules-brief", "decisions-brief", "security-brief"):
        text = (Path(info["folder"]) / (brief + ".md")).read_text()
        command, = re.findall(r"`(git diff [^`]+)`", text)
        diff = subprocess.check_output(shlex.split(command), cwd=root, text=True)
        assert "+keeps_panel = True" in diff
        if brief in ("rules-brief", "decisions-brief", "security-brief"):
            assert "+earlier_work = True" in diff
        else:
            assert "-keeps_panel = False" in diff and "unchanged.py" not in diff
    (Path(info["folder"]) / "security.md").write_text(f"Entry points:\n{entry}\n- edit dialog.py:1 | command | owner | local\nPoints:\n- none")
    call(rt, "note", review="Updated", changes=[], second_look="Points:\n- none",
         answers={"W1": "owner only", "W2": "owner only"})
    assert [line for _, line in value.ways(saved(rt)["security"]).values()] == [entry[2:], "edit dialog.py:1 | command | owner | local"]
    assert not notes.required(rt.store.handout(run.id), rt.store.current_items(run.id))
