import re
import json
import subprocess
from pathlib import Path

import pytest

from codecop_core import home, hooks, index, surface


@pytest.fixture
def loop(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CODECOP_SECOND_LOOK", raising=False)
    root = tmp_path / "checkout"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)

    git("init", "-b", "topic")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "base")
    rt = home.open(root)
    return rt, root


@pytest.mark.parametrize("error", [
    RuntimeError("boom"),
    ModuleNotFoundError("No module named 'missing_codecop_example'", name="missing_codecop_example"),
])
def test_call_reports_internal_error(loop, monkeypatch, error):
    rt, root = loop

    def fail(rt, numbers):
        raise error

    monkeypatch.setattr(surface.publish, "refresh", fail)
    text, failed = surface.call("context", {"checkout": str(root)})
    assert failed and type(error).__name__ in text and str(error) in text
    assert "codecop_core.surface:" in text
    trace = rt.blobs.parent / "last-error.txt"
    assert str(trace) in text and str(error) in trace.read_text()


@pytest.mark.parametrize("command,deny", [
    ("gh pr create", True), ("git push && gh pr edit 2", True),
    ("gh pr view", False), ("echo 'gh pr create'", False), ("gh pr create --dry-run", False),
    ("gh pr edit -R owner/fork 1 --body update", True), ("gh pr edit '", False)])
def test_guard(loop, command, deny, monkeypatch, capsys):
    import io
    rt, _ = loop
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", cwd=str(rt.root),
                 tool_input={"command": command})
    assert hooks.gate(rt, event).block == deny
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert hooks.main(["pr-guard"]) == 0
    output = capsys.readouterr().out
    assert (bool(output) and json.loads(output)["hookSpecificOutput"]["permissionDecision"] == "deny") == deny


NAMED = {"answer": "checked", "part": "widgets", "name": "widget"}  # a place's answer with what CodeCop needs


def call(rt, name, **args):
    """A tool call that must succeed. A note kept as sent with entries owed counts (the owed entries have their own
    tests); a preview held back for owed entries gets them, filled with x, and is asked again."""
    result, failed = surface.call(name, {"checkout": str(rt.root), **args})
    if failed and name == "note" and "Not complete yet" in result:
        return result
    if failed and name == "preview_pr" and result.startswith("Before the pull request text") and "Send in note: " in result:
        call(rt, "note", **json.loads(re.search(r"Send in note: (.*)", result)[1].replace("…", "x")))
        return call(rt, name, **args)
    assert not failed, result
    return result


def test_learning_before_review(loop):
    from codecop_core import view
    from test_publish import commit, git

    rt, root = loop
    git(root, "branch", "-m", "main")
    commit(root, "total = sum(items)\n")
    git(root, "checkout", "-qb", "cart")
    cart = root / "cart.py"
    cart.write_text("total = sum(items) - discount\n")
    lesson = dict(globs=["cart.py"], say="Include discounts in cart totals", example="cart.py:1", source="cart tests")
    invalid = lesson | dict(say="Check the tax rate", example="cart.py:99")
    text, failed = surface.call("note", dict(checkout=str(root), learnings=[lesson, invalid]))
    assert failed and lesson["say"] in text
    assert json.loads(re.search(r"\[\{.*\}\]", text)[0]) == [invalid]
    run = rt.store.for_checkout(root, "cart")
    row, = view.rows(rt, "author")
    assert row["round"] is None
    pending = lesson | dict(say="Check for empty carts")
    assert pending["say"] in call(rt, "note", learnings=[pending])
    assert all(i.kind == "learning" for i in rt.store.current_items(run.id))
    assert lesson["say"] in call(rt, "review")
    other = lesson | dict(say="Check the tax rate")
    call(rt, "note", review="Checked totals", learnings=[other])
    assert {i.data.say for i in rt.store.visible(run.scope, kind="learning")} == {lesson["say"], pending["say"], other["say"]}
    cart.write_text("total = sum(items) - discount + tax\n")
    extra = lesson | dict(say="Round tax to cents")
    assert extra["say"] in call(rt, "note", learnings=[extra])
    assert rt.store.for_checkout(root, "cart").id == run.id
    assert extra["say"] in call(rt, "review")


def test_round_learning_retry(loop):
    rt, root = loop
    start(rt)
    first = dict(globs=["example.py"], say="Check query limits", example="example.py:1", source="review")
    second = first | dict(say="Validate patterns", example="example.py:2")
    run = rt.store.for_checkout(root, "topic")
    call(rt, "note", review="Checked", learnings=[first, second | dict(example="example.py:99")])
    held, = rt.store.items(run.id, kind="learning")
    reply, failed = surface.call("note", dict(checkout=str(root), learnings=[first, second]))
    assert not failed, reply
    lessons = [i for i in rt.store.current_items(run.id) if i.kind == "learning"]
    assert held in lessons and [i.data.say for i in lessons] == [first["say"], second["say"]]
    assert not any(i.data.outside_review for i in lessons)


def test_working_lesson_keeps_place_and_can_be_withdrawn(loop, monkeypatch):
    from codecop_core import learning, sync

    rt, root = loop
    home.save_destination(rt.store.project, "https://console.example")
    monkeypatch.setattr(sync, "sync", lambda rt: sync.SyncResult(0, 0, ()))
    rt = home.open(root)
    (root / "config.py").write_text('key = "private-example-value"\n')
    lesson = dict(globs=["config.py"], say="Move the key to the environment", example="config.py:1", source="config")
    call(rt, "note", learnings=[lesson])
    run = rt.store.for_checkout(root, "topic")
    item, = rt.store.current_items(run.id)
    assert item.data.example == lesson["example"] and "private-example-value" not in item.to_json()
    assert learning.registration(rt, run.scope, item.data, item.id)[0].valid
    assert f"already recorded · learning_id {item.id}" in call(rt, "note", learnings=[lesson])
    assert rt.store.current_items(run.id) == [item]
    call(rt, "note", withdraw=item.id)
    assert rt.store.item(item.id).lifecycle == "retired"


def start(rt, text='db.execute("SELECT id FROM widgets")\nre.compile(value)\n'):
    (rt.root / "example.py").write_text(text)
    handout = call(rt, "review", base="HEAD")
    run = rt.store.for_checkout(rt.root, "topic")
    info = rt.store.handout(run.id)
    folder = Path(info["folder"])
    assert str(folder) in handout and not folder.is_relative_to(rt.root)
    assert (folder / "proofs").is_dir()
    assert "Points:" in (folder / "brief.md").read_text()
    assert len(re.findall(r"^Q\d+\. ", handout, re.M)) == 8 and len(re.findall(r"^\d\. ", handout, re.M)) == 5
    assert set(re.findall(r"^  ([LDREPF]\d+) ", handout, re.M)) == info["ids"].keys()
    return folder, info["ids"]


def preview(rt):
    b = call(rt, "preview_pr", base="main", title="Example").split("<!-- codecop:start -->")[1].split("<!-- codecop:end -->")[0]
    return b


def looks(rt):
    """Reviewer activity remains available in the review record."""
    review, = (i.data for i in rt.store.current_items(rt.store.for_checkout(rt.root, "topic").id) if i.kind == "review")
    return sum(status == "ran" for _, status in review.agents), {k for k, status in review.agents if status == "not run"}


def kept(rt):
    """The texts the console and `codecop view` keep beside the pull request text, by field."""
    from codecop_core import publish
    from codecop_core.review import reports
    return reports(publish.round_records(rt, rt.store.for_checkout(rt.root, "topic"), share=True)[2])


def saved(rt):
    from codecop_core.review import reports
    return reports(rt.store.current_items(rt.store.for_checkout(rt.root, "topic").id))


def test_three_calls(loop):
    from shutil import rmtree
    rt, root = loop
    folder, ids = start(rt)
    assert set(ids) == {"D1", "R1"}
    draft, second = "## My draft\n\n**unchanged**  \n", "One\nTwo\nPoints:\n- none\n"
    (folder / "review.md").write_text(draft)
    (folder / "second-look.md").write_text(second)
    (folder / "proofs/out").write_text("result")
    result = call(rt, "note", answers=dict.fromkeys(ids, NAMED), text="private", changes=[],
                  findings={"component": "x", "title": "retracted", "proof":"proofs/out", "state":"mistake", "reason":"Reproduction used stale data"})
    assert "Still open" not in result
    rmtree(folder)
    body = preview(rt)
    assert draft not in body and draft in kept(rt)["review"] and second not in body and "Not checked" not in body
    assert "retracted" not in body and "private" not in body and "proof files" not in body
    assert looks(rt) == (1, {"missing anywhere else", "business rules", "break look", "security look", "decisions look"})
    calls = rt.store.monitoring()
    assert [c["tool"] for c in calls] == ["review", "note", "preview_pr"]
    assert calls[-1]["open"] == 0 and calls[0]["words"] > 400
    assert not hooks.gate(rt, {"hook_event_name":"Stop"}).block


def test_replace_and_retest(loop):
    rt, root = loop
    folder, ids = start(rt)
    assert start(rt) == (folder, ids)
    result = call(rt, "note", review="First draft", second_look="First opinion", answers={"D1":"SQL"},
                  findings=[None, {"title":"obsolete","state":"mistake","reason":"Removed at base"}], not_checked={"what":"cache", "why":"offline"})
    assert "findings[1]" in result and "offline" in result
    call(rt, "note", review="Revised draft", findings={"component": "x", "title": "Lost data", "where":"example.py:1", "proof":"missing.txt"})
    body = preview(rt)
    assert saved(rt)["second_look"] == "First opinion" and "First opinion" not in body
    assert "First draft" not in body and "Revised draft" in body
    assert "missing.txt (file not found)" in body
    folder2, ids = start(rt, "x = 2")
    assert folder != folder2 and set(ids) == {"F1"} and "Lost data" in ids["F1"][0]
    assert "Lost data (example.py:1)" in preview(rt) and "F1 (" not in preview(rt)  # by its title, never its id
    call(rt, "note", answers={"F1":"mistake"}, review="New", second_look_unavailable="busy")
    body = preview(rt)
    assert saved(rt)["second_look_unavailable"] == "busy" and all(x not in body for x in ("First opinion", "Revised draft", "offline"))
    assert "[!CAUTION]" in body and "Lost data" in body  # kept open: the answer said mistake, no finding did


def test_secret_and_skips(loop):
    rt, root = loop
    folder, ids = start(rt)
    assert surface.call("note", dict(checkout=str(root), findings=[42]))[1]
    # A possible credential is masked, never stored or sent, and the note goes through with its place named.
    assert "Masked possible credentials: text." in call(rt, "note", text="password=demovalue", review="discard")
    (folder / "review.md").write_text("Fine\npassword=demovalue")
    result = call(rt, "note", findings={"title": "discard", "component": "x", "state":"mistake", "reason":"Only in test data"}, answers={"D1": "Bearer demovalue2"})
    assert "Masked possible credentials: answers, review.md line 2." in result and "demovalue" not in result
    rows = rt.store.items(rt.store.for_checkout(root, "topic").id)
    assert rows and not any("demovalue" in i.to_json() for i in rows) and "removed" in saved(rt)["review"]
    assert "demovalue" not in json.dumps(rt.store.monitoring()) + preview(rt)
    # Commands naming a secret by variable: the note and its finding are stored, the match masked.
    from codecop_core.evidence import mask
    for command in ("MAIL_API_KEY=$MAIL_API_KEY pytest -q", 'curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/x',
                    "psql --password=$PGPASSWORD -c 'select 1'", "docker run -e SECRET_TOKEN=${SECRET} app"):
        result = call(rt, "note", steps={"kind": "tests", "seconds": 12, "what": command}, findings={"component": "x", "title": "Leak", "where": "example.py:1"})
        assert result.startswith("Stored steps, findings") and saved(rt)["steps"][0]["what"] == mask(command)[0]
        assert ("Masked possible credentials: steps." in result) == (mask(command)[1] > 0)
        assert [i.data.title for i in rt.store.current_items(rt.store.for_checkout(root, "topic").id) if i.kind == "finding"] == ["Leak"]
    assert "cut" in call(rt, "note", review="x" * 46000, second_look="abc") + preview(rt)


def test_matching_fact_and_changed_hook(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", facts={"subject":"widgets", "size":500, "who":"owner"}, review="draft")
    event = {"hook_event_name":"Stop"}
    (root / "example.py").write_text("changed")
    held = hooks.gate(rt, event)  # still unfinished after an edit: said once, with what to do about the edit
    assert held.block and "changed since that review" in held.reason and not hooks.gate(rt, event).block
    _, ids = start(rt, 'db.execute("SELECT price FROM widgets")')
    assert "500" in ids["D1"][0] and "owner" in ids["D1"][0]
    assert hooks.gate(rt, event).block and not hooks.gate(rt, event).block


def test_mixed_fields_and_revised_folder(loop):
    from codecop_core.review import reports
    rt, root = loop
    folder, ids = start(rt)
    assert "example.py" in (folder / "brief.md").read_text()
    (folder / "review.md").write_text("First")
    (folder / "second-look.md").write_text("Original opinion")
    (folder / "proofs/screen").write_bytes(PNG)
    result = call(rt, "note", changes=[{"before":"old", "after":"new"}, {}],
                  screens={"path":"proofs/screen", "component": "x", "shows":"sample", "marks":[{"box":[0,1,2,3], "change":1}]},
                  answers={"D1":"tested"}, findings=["test", 0])
    assert "changes[2]" in result and "findings[2]" in result
    (folder / "review.md").write_text("Revised")
    call(rt, "note", answers={"R1":"checked"}, findings=[])
    rows = rt.store.current_items(rt.store.for_checkout(root, "topic").id)
    data = reports(rows)
    assert data["answers"] == {"D1":"tested", "R1":"checked"} and [i.data.title for i in rows if i.kind == "finding"] == ["test"]
    assert data["review"] == "Revised" and data["second_look"] == "Original opinion"
    assert data["screens"][0]["marks"][0]["box"] == [0,1,2,3]
    assert any(i.kind == "change" and i.data.after == "new" for i in rows)
    (folder / "proofs/private").write_text("password=demovalue")
    result = call(rt, "note", findings={"component": "x", "title": "issue","proof":"proofs/private"})
    assert "Masked possible credentials: proofs/private line 1." in result and len(list(rt.blobs.iterdir())) == 2
    assert not any(b"demovalue" in b.read_bytes() for b in rt.blobs.iterdir())


def test_review_survives_context_and_routes_pr(loop):
    from test_publish import git, commit
    rt, root = loop
    git(root, "branch", "main")
    commit(root, "first")
    git(root, "branch", "release")
    commit(root, "second")
    call(rt, "review", base="release")
    call(rt, "context", goal="cart")
    decision = hooks.gate(rt, dict(hook_event_name="PreToolUse", tool_name="Bash",
                                   tool_input={"command":"gh pr create"}))
    assert decision.block and "preview_pr" in decision.reason and "review on" not in decision.reason
    call(rt, "note", review="Checked README.md")
    assert "Checked README.md" in preview(rt)


def test_one_stop_across_sessions(loop):
    rt, root = loop
    start(rt)
    event = dict(hook_event_name="Stop", session_id="first")
    assert not hooks.gate(rt, dict(event, stop_hook_active=True)).block
    assert hooks.gate(rt, event).block
    start(rt)
    assert not hooks.gate(home.open(root), dict(event, session_id="other")).block


def test_partial_note_and_explicit_files(loop):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "review.md").write_text("stale")
    (folder / "second-look.md").write_text("stale")
    call(rt, "note", review="new.md", second_look_unavailable="offline")
    call(rt, "note", answers="D1: plan: scan")
    body = preview(rt)
    assert "stale" not in body and "new.md" in body and saved(rt)["second_look_unavailable"] == "offline" and "plan: scan" in kept(rt)["stored_data"]
    other = folder / "draft.log"
    other.write_text("custom")
    (folder / "second-look.md").write_text("  ")
    assert "Skipped" in call(rt, "note", review_file=str(other), second_look_file=str(folder / "second-look.md"))
    assert saved(rt)["second_look_unavailable"] == "offline" and "custom" in preview(rt)
    (folder / "second-look.md").write_text("rechecked")
    call(rt, "note")
    body = preview(rt)
    assert "offline" not in body and "rechecked" not in body
    assert saved(rt)["second_look"] == "rechecked" and looks(rt)[0] == 1


def test_recover_folder(loop, monkeypatch):
    rt, root = loop
    folder, _ = start(rt)
    original = home.save_text

    def save(path, text):
        if path.parent == folder:
            raise PermissionError
        original(path, text)

    monkeypatch.setattr(home, "save_text", save)
    fresh, _ = start(rt)
    assert fresh != folder
    text, failed = surface.call("note", {"checkout": str(root)})
    assert failed and "review.md" in text and "second-look.md" in text


def test_places_and_bounds(loop):
    rt, root = loop
    folder, ids = start(rt, "db.execute(a)\ndb.execute(b)\n\n\n\n\nre.compile(value)\n")
    assert set(ids) == {"D1", "D2", "R1"}
    handout = call(rt, "review", base="HEAD")
    assert handout.count(str(folder)) == 15 and "$folder" not in handout and "working tree" in handout
    call(rt, "note", answers=["example.py:4: plan: scan", "other.py:7: no index", "D2: database offline"],
         not_checked=["x"*8100, "another gap"])
    body = call(rt, "preview_pr", base="main", title="Example")
    assert "Commit" in body and "approval " not in body
    assert "another gap" in body and "x" * 301 not in body and "No numbers" not in body
    assert "database offline" in kept(rt)["stored_data"] and "plan: scan" in kept(rt)["stored_data"]
    call(rt, "note", answers={})
    call(rt, "note", answers={"example.py:11": "blocked"})
    listed = kept(rt)["not_checked"]  # unanswered places before the not-checked entries
    assert listed.index("example.py:7") < listed.index("xxx") and preview(rt)
    assert rt.store.monitoring()[-1]["open"] == 3


def test_checkout_history(loop):
    from dataclasses import replace
    rt, root = loop
    start(rt)
    call(rt, "note", review="private draft", answers="D1: private")
    scope = rt.store.for_checkout(root, "topic").scope
    assert rt.store.history(scope)[2]
    assert rt.store.history(replace(scope, checkout=str(root.parent / "other")))[1:3] == ([], [])


def test_stored_data_cut_and_no_pattern(loop):
    rt, root = loop
    _, ids = start(rt, "x = 1")
    assert not ids
    answers = {f"thing.py:{i}": "x"*600 for i in range(1, 23)}
    call(rt, "note", answers=answers)
    places = kept(rt)["stored_data"]
    assert re.search(r"\b22\b", places.splitlines()[0]) and "thing.py:20:" in places and "thing.py:21:" not in places  # all counted, 20 listed
    assert "x"*501 not in places and "[cut]" in places and "thing.py" not in preview(rt)


PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + b"\0\0\0\x10"*2 + bytes(9)


def test_screen_links(loop):
    from codecop_core.review import reports
    rt, root = loop
    folder, _ = start(rt)
    (folder / "view.png").write_bytes(PNG)
    (folder / "bad").write_text("not an image")
    mark = dict(box=[0, 1.5, 16, 14.5], change=2, says="Save")
    screen = dict(path="view.png", shows="x", component="x", marks=[mark, dict(mark, change=1), dict(mark, box=[0,0,17,1]),
                                        dict(mark, box=[0,0,1,0]), dict(mark, change="C8"),
                                        dict(box=[0,0,1,1], where="example.py:1", says="Count")])
    change = dict(before="Pending", after="Saved", after_refs=["example.py:1"], component="saving")
    result = call(rt, "note", screens=[screen, "bad", dict(path="view.png", shows="x", component="x")], changes=[{}, change])
    assert "changes[2] = C1" in result and "screens[2]" in result
    assert all(f"marks[{n}]" in result for n in range(2, 6))
    run = rt.store.for_checkout(root, "topic")
    def screens():
        return reports(rt.store.current_items(run.id))["screens"]
    first, blank = screens()
    assert len(first["marks"]) == 2 and not blank["marks"]
    body = preview(rt)
    assert "Before: Pending" in body and "Saved" in body
    assert "marked elements" not in body and "/memory" not in body
    call(rt, "note", screens=dict(path="view.png", shows="x", component="x", marks=[dict(mark, change="C1")]))
    assert screens()[0]["marks"] == first["marks"][:1]
    result = call(rt, "note", changes=dict(change, after="Blocked"))
    assert "C2" in result and "marks[1]" in result and not screens()[0]["marks"]


def test_change_places_as_agents_write_them(loop):
    rt, _ = loop
    start(rt)
    change = dict(before="Pending", after="Saved")
    result = call(rt, "note", changes=[dict(change, after_refs="example.py:1-2,1, example.py"),
                                       dict(change, after="Kept", after_refs=["example.py:1 (head)", ["example.py", 1]])])
    assert "changes[1] = C1" in result and "changes[2] = C2" in result and "Skipped" not in result


@pytest.mark.parametrize("header", [
    b"\xff\xd8\xff\xc0\0\x08\x08\0\x08\0\x10\0",
    b"RIFF" + bytes(4) + b"WEBPVP8L" + bytes(4) + b"\x2f" + (15 + (7 << 14)).to_bytes(4, "little"),
    b"RIFF" + bytes(4) + b"WEBPVP8 " + bytes(7) + b"\x9d\x01\x2a\x10\0\x08\0",
])
def test_screen_headers(header):
    from codecop_core.evidence import _describe
    blob = _describe(header)
    assert (blob.width, blob.height) == (16, 8)


def test_fresh_briefs(loop, monkeypatch):
    from test_publish import git, commit
    rt, root = loop
    folder, _ = start(rt)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    for committed in (False, True):
        if committed:
            git(root, "add", "example.py")
            commit(root, "commit example")
        handout = call(rt, "review", base=base)
        folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
        keep_out = " -- . ':(exclude,glob,icase)**/.env*'"
        diff = "git diff " + base + ("...HEAD" + keep_out if committed else keep_out + "; git diff --no-index -- /dev/null example.py")
        for name in ("missing-brief", "rules-brief", "break-brief", "brief", "screens-brief"):
            assert f"`{diff}`" in (folder / f"{name}.md").read_text()
        breaks = (folder / "break-brief.md").read_text()
        assert "what would make this\nbreak once it is merged and running at real load?" in breaks and "{" not in breaks
        assert "- breaks (break-brief.md)" in handout
        assert f'-o {folder}/breaks.md "$(cat {folder}/break-brief.md)" </dev/null &' in handout
        assert "B1… breaks.md" in handout and "ask the developer for the figures it assumed" not in handout
        screens = (folder / "screens-brief.md").read_text()
        assert f"{folder}/proofs," in screens and f"({folder}/screens.md)" in screens and "{" not in screens
        assert f'-o {folder}/screen-look.md "$(cat {folder}/screens-brief.md)" </dev/null &' in handout
        assert "write screens.md beside review.md" in handout and "until every answer is in (you are told; never sleep or poll)" in handout
        assert handout.count("CODECOP_SECOND_LOOK=1") == 7
        assert handout.count("</dev/null &") == 6
    monkeypatch.setenv("CODECOP_SECOND_LOOK", "1")
    assert not hooks.gate(rt, {"hook_event_name":"Stop"}).block


def test_fresh_reports(loop):
    from codecop_core.review import reports
    rt, root = loop
    folder, _ = start(rt)
    (folder / "view.png").write_bytes(PNG)
    (folder / "missing.md").write_text("Check receipts\nAnd exports")
    (folder / "second-look.md").write_text("Verified")
    (folder / "screen-look.md").write_text("nothing")
    (folder / "breaks.md").write_text("nothing would break\nPoints:\n- none")
    (folder / "security.md").write_text("only a helper\nEntry points:\n- none\nGuards:\n- none\nPoints:\n- none")
    (folder / "decisions-look.md").write_text("Decisions:\n- followed\nPoints:\n- none")
    rules = [dict(before="Ten", after="Five", places="example.py:1-2"),
             dict(before="All", after="Some", places=["example.py:2"])]
    (folder / "rules.json").write_text("Here\n```json\n" + json.dumps(rules) + "\n```\nDone")
    result = call(rt, "note", screens=dict(path="view.png", shows="x", component="x", marks=[dict(box=[0,0,1,1], change=2)]))
    assert "changes[1] = C1" in result and "changes[2] = C2" in result
    rows = rt.store.current_items(rt.store.for_checkout(root, "topic").id)
    assert reports(rows)["screens"][0]["marks"][0]["change"] == next(
        i.id for i in rows if i.kind == "change" and i.data.after == "Some")
    body = preview(rt)
    assert looks(rt) == (7, set())
    assert body.index("Now: Five") < body.index("Now: Some")
    assert all(x not in body for x in ("Check receipts", "Verified", "nothing would break", "only a helper", "or no usable answer"))
    assert saved(rt)["missing"] == "Check receipts\nAnd exports" and saved(rt)["second_look"] == "Verified"
    assert saved(rt)["breaks"].startswith("nothing would break")
    (folder / "rules.json").write_text(json.dumps(rules))
    call(rt, "note", changes=dict(before="Old", after="Corrected"))
    call(rt, "note", review="Updated")
    assert "Corrected" in preview(rt) and "Now: Five" not in preview(rt)


@pytest.mark.parametrize("screenshot", [True, False])
def test_screen_evidence_is_owed_across_notes(loop, screenshot):
    from codecop_core import sync
    from test_publish import git

    rt, root = loop
    git(root, "branch", "main")
    folder, ids = start(rt, 'render("cart")\n')
    run = rt.store.for_checkout(root, "topic")
    args = dict(checkout=str(root))

    def record():
        review, = (i for i in rt.store.current_items(run.id) if i.kind == "review")
        return sync.record(rt.store, review, {}, {})["round"]

    _, failed = surface.call("note", dict(args, review="Cart", changes=[], second_look="Points:\n- none\n", answers=dict.fromkeys(ids, NAMED)))
    assert failed and any("example.py" in line for line in record()["still_open"])
    assert surface.call("note", dict(args, not_checked={"what": "Screenshot storage", "why": "offline"}))[1]
    assert not surface.call("preview_pr", dict(args, base="main", title="Cart"))[1]
    assert surface.call("note", dict(args, not_checked=[{"what": "Screens"}]))[1]
    if screenshot:
        (folder / "proofs/cart.png").write_bytes(PNG)
        proof = dict(not_checked=[], screens=dict(path="proofs/cart.png", component="Cart", shows="Empty cart", marks=[dict(box=[0,0,1,1], where="example.py:1", says="Cart")]))
    else:
        proof = dict(not_checked=dict(what="sCrEeNs", why="no_tool"))
    reply, failed = surface.call("note", args | proof)
    assert not failed, reply
    assert len(record()["still_open"]) == 1
    assert not surface.call("preview_pr", dict(args, base="main", title="Cart"))[1]
    if screenshot:
        (folder / "screen-look.md").write_text("Points:\n- none\n")
        call(rt, "note")
        assert not record()["still_open"]
    git(root, "add", "example.py")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "cart")
    call(rt, "review", base="main")
    assert not surface.call("preview_pr", dict(args, base="main", title="Cart"))[1]


def test_stylesheet_owes_screenshots(loop):
    rt, root = loop
    (root / "cart.css").write_text(".cart { color: red; }\n")
    handout = call(rt, "review", base="HEAD")
    info = rt.store.handout(rt.store.for_checkout(root, "topic").id)
    assert "cart.css" in handout and not info["places"]
    assert surface.call("note", dict(checkout=str(root), review="Cart"))[1]


@pytest.mark.parametrize("off,text", [((), "count = 1"), (("screens",), 'render("cart")')])
def test_no_screenshots_owed(loop, off, text):
    from codecop_core import contracts as c

    rt, root = loop
    rt.store.save_checks(c.Checks(off))
    start(rt, text)
    assert not surface.call("note", dict(checkout=str(root), review="Cart"))[1]
    preview(rt)


def test_screens_look(loop):
    from codecop_core.review import reports
    rt, root = loop
    folder, _ = start(rt)
    call(rt, "note", review="Draft", second_look="Checked")
    body = preview(rt)
    assert "Screens, as a user sees them" not in body and "Screens:" not in body
    assert looks(rt)[1] == {"second look", "missing anywhere else", "business rules", "break look", "security look", "decisions look"} - {"second look"}
    (folder / "proofs" / "pending.png").write_bytes(PNG)
    call(rt, "note", screens=dict(path="proofs/pending.png", component="x", shows="Saving"))
    body = preview(rt)
    assert looks(rt)[1] == {"second look", "missing anywhere else", "business rules", "break look", "security look", "decisions look", "screens look"} - {"second look"}
    (folder / "screen-look.md").write_text("pending.png: Save stays enabled\nnothing else")
    assert "Stored screen_look." in call(rt, "note")
    run = rt.store.for_checkout(root, "topic")
    assert reports(rt.store.current_items(run.id))["screen_look"].startswith("pending.png")
    body = preview(rt)
    assert looks(rt) == (2, {"missing anywhere else", "business rules", "break look", "security look", "decisions look"}) and "Save stays enabled" not in body
    assert "Screens, as a user sees them" not in body and "Screens:" not in body



def test_a_problem_from_the_screens_look_keeps_which_question(loop):
    rt, root = loop
    folder, _ = start(rt)
    (folder / "screen-look.md").write_text("Points:\n- contradiction: 3 items beside an empty list (a.png)\n")
    result = call(rt, "note", review="Draft", findings=[{"component": "x", "title": "Count beside empty list", "from": "V1"},
                                                     {"component": "x", "title": "Wrong", "from": "V1", "screen": "odd"}])
    assert result.count("contradiction, cannot_go_on, missing_state") == 2
    call(rt, "note", findings={"component": "x", "title": "Count beside empty list", "from": "V1", "screen": "contradiction"})
    start(rt, "x = 2")
    call(rt, "note", review="Round two", findings={"component": "x", "title": "Count matches the list", "state": "fixed", "from": "F1"})
    run = rt.store.for_checkout(root, "topic")
    finding, = [i.data for i in rt.store.current_items(run.id) if i.kind == "finding" and i.data.state == "fixed"]
    assert (finding.title, finding.screen) == ("Count matches the list", "contradiction")

def test_partial_fresh_reports(loop):
    rt, _ = loop
    folder, _ = start(rt)
    (folder / "rules.json").write_text("not JSON")
    result = call(rt, "note", review="Saved", second_look_unavailable="offline")
    assert "Skipped rules.json" in result
    body = preview(rt)
    assert "Saved" in body and "offline" not in body and "second look not run" in body.lower()
    assert looks(rt) == (0, {"second look", "missing anywhere else", "business rules", "break look", "security look", "decisions look"})
    (folder / "rules.json").write_text("[]")
    call(rt, "note", review="Again")
    assert "What changes for users" not in preview(rt)
    (folder / "missing.md").write_text("nothing missing")
    call(rt, "note")
    body = preview(rt)
    assert "nothing missing" not in body and "second look not run" in body.lower()
    assert looks(rt)[0] == 2


def test_unavailable_first_agents_keep_second_look(loop):
    rt, _ = loop
    folder, _ = start(rt)
    (folder / "review.md").write_text("Draft")
    (folder / "second-look.md").write_text("Checked independently")
    call(rt, "note", second_look_unavailable="capacity")
    body = preview(rt)
    assert "Checked independently" not in body and saved(rt)["second_look_unavailable"] == "capacity"  # kept in the record
    assert looks(rt) == (1, {"missing anywhere else", "business rules", "break look", "security look", "decisions look"})
    assert "Second look not run" not in body


def test_note_keeps_findings_and_names_skips(loop):
    from codecop_core.surface import TOOLS
    rt, root = loop
    folder, _ = start(rt)
    assert all(s in TOOLS["note"]["inputSchema"]["properties"]["findings"]["description"]
               for s in ("open", "fixed", "pre_existing", "mistake"))
    (folder / "proofs/run.txt").write_text("captured twice")
    (folder / "proofs/plan.txt").write_text("SCAN invoices")
    (folder / "view.png").write_bytes(PNG)
    result = call(rt, "note", findings=[
        {"component": "x", "title": "Dry run charges", "where": "example.py:1", "proof": "proofs/run.txt, proofs/plan.txt", "state": "confirmed"},
        {"component": "x", "title": "No state", "proof": "code read"}, {"component": "x", "title": "Gone", "state": "fixed"}, {"where": "example.py:2"}],
        answers=["D1 without colon"], not_checked=[{"why": "no what"}],
        screens={"path": "view.png", "shows": "x", "component": "x", "marks": [{"box": [0, 0, 99, 1], "where": "example.py:1", "says": "x"},
                                               {"box": [0, 0, 1, 1], "change": "C9", "says": "x"}, {"box": [0, 0, 1, 1]}]})
    findings = [i.data for i in rt.store.current_items(rt.store.for_checkout(root, "topic").id) if i.kind == "finding"]
    assert [(f.title, f.state) for f in findings] == [("Dry run charges", "open"), ("No state", "open"), ("Gone", "fixed")]
    assert [b.name for b in findings[0].blobs] == ["run.txt", "plan.txt"] and not findings[0].missing
    assert findings[1].missing == ("code read",)
    skipped = next(line for line in result.splitlines() if line.startswith("Skipped "))
    for part in ("findings[4] (needs text)", "answers[1] (needs id: text)", "not_checked[1] (needs text)",
                 "screens[1].marks[1] (box outside the 16x16 image)", "screens[1].marks[2] (unknown change)",
                 "screens[1].marks[3] (needs says and change or where (path:line))"):
        assert part in skipped, skipped
    assert "code read (file not found)" in result


def test_fresh_agents_save_their_own_answers(loop):
    rt, root = loop
    folder, _ = start(rt)
    handout = call(rt, "review", base="HEAD")
    for brief, answer in (("brief", "second-look.md"), ("missing-brief", "missing.md"),
                          ("rules-brief", "rules.json"), ("break-brief", "breaks.md"),
                          ("screens-brief", "screen-look.md")):
        assert f"Save your complete answer as {folder}/{answer}." in (folder / f"{brief}.md").read_text()
    assert "Each saves its own answer; never rewrite or shorten it." in handout
    assert handout.index("Claude Code:") < handout.index("Codex:")
    answers = {"second-look.md": "1. No proof for line 3.\n2. nothing\n  3. Not exercised: refund  \n",
               "missing.md": "## Places where it is missing\n\n1. **refund** ignores --dry-run\n",
               "breaks.md": "1. refund loops one call per order\nPoints:\n- api.py:9 one call per order\n"}
    for name, text in answers.items():
        (folder / name).write_text(text)
    (folder / "review.md").write_text("Draft")
    call(rt, "note")
    assert saved(rt)["second_look"] == answers["second-look.md"] and saved(rt)["missing"] == answers["missing.md"]
    assert saved(rt)["breaks"] == answers["breaks.md"]


def test_stop_reminds_once_after_a_free_text_excuse(loop):
    rt, root = loop
    start(rt)
    call(rt, "note", review="Draft", second_look_unavailable="I checked it myself.", changes=[])
    assert hooks.gate(rt, {"hook_event_name": "Stop"}).block
    assert not hooks.gate(rt, {"hook_event_name": "Stop"}).block


def test_stop_waits_for_fresh_agents(loop, monkeypatch, capsys):
    import io
    rt, root = loop
    folder, _ = start(rt)
    (folder / "review.md").write_text("Draft")
    (folder / "missing.md").write_text("nothing missing")
    decision = hooks.gate(rt, {"hook_event_name": "Stop"})
    assert decision.block and "second-look.md" in decision.reason and "missing.md" not in decision.reason
    assert not hooks.gate(rt, {"hook_event_name": "Stop"}).block
    for extra, check in (({"turn_id": "t"}, lambda out: out["decision"] == "block" and "screen-look.md" in out["reason"]),
                         ({}, lambda out: "screen-look.md" in out["hookSpecificOutput"]["additionalContext"])):
        call(rt, "note")
        start(rt, "x = 2" if extra else "x = 3")
        latest = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
        for name in ("review.md", "missing.md", "rules.json", "breaks.md", "security.md", "second-look.md", "screens.md"):
            (latest / name).write_text("[]")
        event = dict(extra, hook_event_name="Stop", cwd=str(root))
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        assert hooks.main(["stop"]) == 0
        output = json.loads(capsys.readouterr().out)
        assert check(output), output
        assert "decision" not in output if not extra else "hookSpecificOutput" not in output


def test_shorter_pr_text(loop):
    rt, root = loop
    folder, ids = start(rt)
    handout = call(rt, "review", base="HEAD")
    # Decisions on the fresh agents' points go in `answers`, not in a closing list in review.md.
    assert "End with one line per point" not in handout and "per id, stored-data place and point" in handout
    assert "Put uncertainties only in `not_checked`, not in review.md." in handout
    call(rt, "note", review="Draft", answers={"D1": "example.py:1 widgets: indexed, 10 rows",
                                              "example.py:5": "example.py:5: lookup, small"},
         not_checked={"what": "cache", "why": "offline"})
    body, places = preview(rt), kept(rt)["stored_data"]
    assert "- example.py:1: widgets: indexed, 10 rows" in places and "- example.py:5: lookup, small" in places
    assert places.count("example.py:1") == 1 and "cache" in body and "widgets: indexed" not in body


def test_handout_lists_only_changed_pattern_lines(loop):
    from codecop_core import inventory
    from test_publish import git
    rt, root = loop
    source = ('def find(db, key):\n    row = db.execute("SELECT * FROM t WHERE id = ?", (key,)).fetchone()\n'
              '    return row\n\n\ndef mark(db, key, dry_run=False):\n    """Mark one row."""\n'
              '    db.execute("UPDATE t SET s = 1 WHERE id = ?", (key,))\n    db.commit()\n')
    (root / "store.py").write_text(source)

    def commit(text):
        (root / "store.py").write_text(text)
        git(root, "add", "store.py")
        git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "change")
        return git(root, "rev-parse", "HEAD")
    base = commit(source)
    commit(source.replace("dry_run=False", "dry_run=True").replace("SET s = 1", "SET s = 2"))
    handout = call(rt, "review", base=base)
    run = rt.store.for_checkout(root, "topic")
    # The unchanged lookup on line 2 reaches a changed line (6) through its statement span; it is not listed.
    assert any(site.refs[0].line == 2 and 6 in [r.line for r in site.refs]
               for site in inventory.inventory(rt, run.scope, []).sites)
    listed = re.findall(r"^  ([DR]\d+) +(.*)$", handout, re.M)
    assert listed == [("D1", 'query store.py:8 db.execute("UPDATE t SET s = 2 WHERE id = ?", (key,))')], listed


def test_point_outcomes(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    (folder / "missing.md").write_text("Points:\n- Missing total\n- Missing test\n")
    (folder / "decisions-look.md").write_text("Points:\n- Keep the total\n")
    args = {"checkout": str(root)}
    answer = "The receipt includes the total"
    result, failed = surface.call("note", dict(args, review="Draft", answers={"M1": answer}))
    assert failed and "M1" in result
    assert not surface.call("note", dict(args, answers={"M2": "Not checked, offline", "U1": "Kept"}))[1]
    result, failed = surface.call("preview_pr", dict(args, base="main", title="Receipt"))
    assert failed and "M1" in result
    assert not surface.call("note", dict(args, answers={"M1": "  No change needed, " + answer}))[1]
    preview(rt)

    fix = {"title": "Receipt omits the total", "component": "Receipt", "impact": "wrong_result", "state": "fixed", "from": "M1"}
    assert not surface.call("note", dict(args, answers={"M1": answer}, findings=fix))[1]
    assert not surface.call("note", dict(args, answers={"M1": answer}))[1]
    run = rt.store.for_checkout(root, "topic")
    finding, = [i.data for i in rt.store.current_items(run.id) if i.kind == "finding"]
    assert finding.state == "fixed" and finding.sources == ("M1",)
    assert finding.title in preview(rt)


def test_point_outcomes_across_rounds(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    (folder / "missing.md").write_text("Points:\n- Missing total\n")
    (folder / "breaks.md").write_text("Points:\n- none\n")
    (folder / "security.md").write_text("Entry points:\n- none\nPoints:\n- none\n")
    (folder / "rules.json").write_text("[]")
    args = {"checkout": str(root)}
    fix = {"title": "Missing total", "component": "Receipt", "state": "fixed", "from": "M1"}
    assert not surface.call("note", dict(args, review="Round one", answers={"M1": "Added total"}, findings=fix))[1]

    folder, _ = start(rt, "x = 2")
    (folder / "missing.md").write_text("Points:\n- Missing tax\n")
    result, failed = surface.call("note", dict(args, review="Round two", answers={"M1": "Added tax"}))
    run = rt.store.for_checkout(root, "topic")
    finding, = [i.data for i in rt.store.current_items(run.id) if i.kind == "finding"]
    assert finding.title == fix["title"] and finding.sources == ("M1",)
    assert failed and "M1" in result
    assert not surface.call("note", dict(args, answers={"M1": "No change needed, tax already included"}))[1]

    folder, _ = start(rt, "x = 3")
    assert (folder / "missing.md").read_text() == "Points:\n- Missing tax\n"
    assert not surface.call("note", dict(args, review="Round three", answers={"M1": "Tax already included"}))[1]
    assert saved(rt)["answers"]["M1"] == "Tax already included"
    preview(rt)


def test_point_answer_on_older_handout(loop):
    from codecop_core import scope

    rt, root = loop
    folder, _ = start(rt, "x = 1")
    run = rt.store.for_checkout(root, "topic")
    info = rt.store.handout(run.id)
    del info["point_outcomes"]
    rt.store.issue(run.id, info, scope.fingerprint(root))
    (folder / "missing.md").write_text("Points:\n- Missing total\n")
    assert not surface.call("note", dict(checkout=str(root), review="Draft", answers={"M1": "Added total"}))[1]
    preview(rt)


def test_fresh_points(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    for brief in ("brief", "missing-brief", "break-brief", "screens-brief"):
        assert "a line `Points:`" in (folder / f"{brief}.md").read_text()
    assert "Points:" not in (folder / "rules-brief.md").read_text()
    (folder / "review.md").write_text("Draft")
    (folder / "second-look.md").write_text("1. nothing\nPoints:\n- none\n")
    (folder / "missing.md").write_text("Everything is handled")
    (folder / "breaks.md").write_text("Points:\n- api.py:4 parses the upload on the event loop, stalls at 20 MB\n")
    (folder / "screen-look.md").write_text("Points: below\n1. Count wrong\n**Points:**\n- Count beside empty list (a.png)\n"
                                           "not a point\n- Deep paging then search: not captured\n")
    result = call(rt, "note", changes=[], answers={"V1": "no change needed, count matches", "V3": "no such point", "S1": "none"})
    assert "answers[2] (unknown id)" in result and "answers[3] (unknown id)" in result
    open_part = result.split("Still open\n")[1]
    assert "- M1 (missing anywhere else): missing.md ends without a Points: list" in open_part
    assert "- V2 (screens look): Deep paging then search: not captured" in open_part and "V1" not in open_part
    assert "- B1 (break look): api.py:4 parses the upload on the event loop, stalls at 20 MB" in open_part
    body, gaps = preview(rt), kept(rt)["not_checked"]
    assert "V2 (screens look): Deep paging then search: not captured" in gaps and "M1 (missing anywhere else)" in gaps
    assert "B1 (break look): api.py:4 parses the upload on the event loop" in gaps
    assert looks(rt)[0] == 3 and "reviewer point" in body
    assert "Still open" not in call(rt, "note", answers=["M1: no change needed, nothing missing", "V2: no change needed, new proof deep.png, list shows",
                                                         "B1: no change needed, timed a 20 MB upload: 9 ms blocked"])
    body, answered = preview(rt), kept(rt)["points"]
    # Points of the looks the round counts (no screenshots were sent, so not the screens look's), labelled by round.
    assert "reviewer point" not in body and "1 answered, in the author's words)" in answered
    assert "- R1 B1 (break look): api.py:4 parses the upload on the event loop, stalls at 20 MB  \n  no change needed, timed a 20 MB upload" in answered
    assert rt.store.monitoring()[-1]["open"] == 0
    # A new answer from the screens look renumbers its points, so its old answers no longer count.
    (folder / "screen-look.md").write_text("Points:\n- Save stays enabled (b.png)\n")
    result = call(rt, "note")
    assert "- V1 (screens look): Save stays enabled (b.png)" in result and "M1" not in result
    assert saved(rt)["answers"] == {"M1": "no change needed, nothing missing", "B1": "no change needed, timed a 20 MB upload: 9 ms blocked"}


def test_decisions_without_recorded_messages(loop):
    rt, _ = loop
    folder, _ = start(rt)
    assert not (folder / "messages.md").exists() and (folder / "decisions-brief.md").is_file()
    call(rt, "note", review="Draft", decisions={"decision": "Use the existing table", "state": "followed", "where": "example.py:1"})
    body = preview(rt)
    assert "Use the existing table" not in body and saved(rt)["decisions"][0]["state"] == "followed"
    # The first assumption to confirm stands in the open; the others are folded, with their count.
    call(rt, "note", assumptions=[{"assumption": f"Choice {n}", "where": "example.py:1"} for n in range(1, 8)])
    shown, _, folded = preview(rt).partition("<details>")
    assert "Choice 1" in shown and "Choice 2" not in shown
    assert all(f"Choice {n}" in folded for n in range(2, 8)) and "· 6" in folded


def test_the_task_typed_before_the_branch_reaches_the_decisions_look(loop):
    """The usual turn: the task typed on main, the agent makes its branch and reviews at once. The session's messages are
    handed out, counted as handed out after the size cap."""
    rt, root = loop
    subprocess.run(["git", "-C", root, "checkout", "-q", "-b", "main"], check=True)
    for n in range(6):
        hooks.record({"session_id": "s1", "cwd": str(root), "prompt": f"part {n} " + "x" * 9000})
    subprocess.run(["git", "-C", root, "checkout", "-q", "-b", "work"], check=True)
    (root / "example.py").write_text("x = 1\n")
    call(rt, "review", base="main")
    info = rt.store.handout(rt.store.for_checkout(root, "work").id)
    said = (Path(info["folder"]) / "messages.md").read_text()
    assert info["said"] == {"messages": 5, "session": "s1"} and "part 5" in said and "part 0" not in said
    call(rt, "note", review="Draft", decisions={"decision": "Keep x", "state": "followed"})
    body = call(rt, "preview_pr", base="main", title="Example")
    assert "not recorded" not in body


def test_decisions_look_switched_off(loop):
    """Switched off: no decisions look in the hand-out, no messages handed out, the stop hook does not wait
    for it, and the review record keeps its status."""
    from codecop_core import contracts as c
    rt, root = loop
    hooks.record({"session_id": "s1", "cwd": str(root), "prompt": "Keep the old table"})
    rt.store.save_checks(c.Checks(("decisions",)))
    hooks.record({"session_id": "s1", "cwd": str(root), "prompt": "Not kept"})
    assert "Not kept" not in home.said_file(root).read_text()
    (root / "example.py").write_text("x = 1\n")
    handout = call(rt, "review", base="HEAD")
    folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    assert "decisions-look.md" not in handout and "U1" not in handout
    assert "- missing (missing-brief.md)" in handout and not (folder / "messages.md").exists() and not (folder / "decisions-brief.md").exists()
    for name in ("missing.md", "breaks.md", "security.md", "second-look.md"):
        (folder / name).write_text("Points:\n- none\n")
    (folder / "rules.json").write_text("[]")
    (folder / "review.md").write_text("Draft")
    assert "not yet in" not in hooks.gate(rt, {"hook_event_name": "Stop"}).reason
    call(rt, "note", decisions={"decision": "Old table kept", "state": "followed"})
    review, = [i for i in rt.store.current_items(rt.store.for_checkout(root, "topic").id) if i.kind == "review"]
    assert dict(review.data.agents)["decisions look"] == "off"
    body = preview(rt)
    assert "Old table kept" not in body and "not recorded" not in body


def test_check_on_request_without_a_change(loop):
    """review with check takes lines of a file or pasted text with nothing changed: the places the patterns find, the
    question a change would get for each, the other readers of a table, hostile inputs for a regex. No run is kept."""
    rt, root = loop
    (root / "example.py").write_text('import re\nrows = db.execute("SELECT id FROM widgets WHERE name = ?")\nre.compile(r"(a+)+$")\n')
    (root / "other.py").write_text('db.execute("DELETE FROM widgets")\n')
    subprocess.run(["git", "-C", root, "add", "."], check=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "x"], check=True)
    text = call(rt, "review", base="HEAD", check="example.py:2-3")
    assert "query  example.py:2" in text and "regex  example.py:3" in text
    assert "other.py:1" in text
    assert "query  line 1" in call(rt, "review", base="HEAD", check="DELETE FROM widgets WHERE id = 1")
    assert rt.store.for_checkout(root, "topic") is None


def test_finding_detail_and_test_runs_left_open(loop):
    """A finding keeps its detail apart from the title; the latest test run failing, or not run after this round's
    changes, stays open until it passes or the agent records why. The console's round carries the same list."""
    from codecop_core import notes, sync
    from codecop_core.contracts import Finding, Item
    rt, root = loop
    folder, ids = start(rt)
    run = rt.store.for_checkout(rt.root, "topic")
    info = rt.store.handout(run.id)

    def open_now():
        now = rt.store.for_checkout(rt.root, "topic")
        return notes.still_open(rt.store.handout(now.id), rt.store.current_items(now.id))

    base = dict(review="Draft", second_look="Points:\n- none\n", answers=dict.fromkeys(ids, NAMED))
    result = call(rt, "note", **base, findings=[{"title": "Some orders lose their discount", "detail": "cart.py total() drops coupon rows",
                                                 "where": "example.py:1", "component": "checkout", "impact": "wrong_result"},
                                                {"title": "x" * 150, "component": "checkout", "impact": "upkeep"}])
    found = [i.data for i in rt.store.current_items(run.id) if i.kind == "finding"]
    assert [f.detail for f in found] == ["cart.py total() drops coupon rows", None]
    assert "findings[2]" in result and "findings[1]" not in result and len(found[1].title) == 150  # stored, not cut
    assert Finding.from_json(Finding("Old", "open").to_json()).detail is None and '"detail"' not in Finding("Old", "open").to_json()
    sent = next(json.loads(i.to_json()) for i in rt.store.current_items(run.id) if i.kind == "finding")
    assert Item.from_json(json.dumps(sent)).data.detail == found[0].detail  # what sync sends and the console decodes
    baseline = len(open_now())
    failing = {"kind": "tests", "seconds": 30, "what": "pytest", "passed": 9, "failed": 1, "error": "test_total"}
    result = call(rt, "note", steps=failing)
    assert len(open_now()) == baseline + 1 and saved(rt)["steps"][0]["error"] == "test_total"
    assert sync._round(rt.store, run.id)["still_open"] == open_now()
    # What the agent can do follows the list in the note's reply only; the list itself, as every reader gets it, is facts.
    def after(reply):
        return [line for line in reply.splitlines() if not line.startswith("- ") and line != "Still open"]
    body = preview(rt)
    passing = after(call(rt, "note", steps=[failing, failing | {"failed": 0, "error": ""}]))
    assert len(open_now()) == baseline
    advice = [line for line in after(result) if line not in passing]
    assert len(advice) == 1 and advice[0] not in body
    call(rt, "note", steps=failing | {"outcome": "blocked", "blocked_by": "no_tool"})  # this machine: recorded why
    assert len(open_now()) == baseline
    call(rt, "note", steps=failing)
    # Unrelated older problems and an unrelated not-tested entry do not account for the failure.
    call(rt, "note", findings=[{"component": "x", "title": "Old export is slow", "state": "pre_existing", "reason": "Same timing on main"}, {"component": "x", "title": "Old typo", "state": "pre_existing", "reason": "Also present on main"}],
         not_checked={"what": "Not tested in a browser", "why": "no_ui"})
    assert len(open_now()) == baseline + 1
    call(rt, "note", steps=failing | {"error": ""})  # a run that names no failing test cannot be accounted for
    call(rt, "note", findings={"component": "x", "title": "Old export is slow", "detail": "test_total", "state": "pre_existing"})
    assert len(open_now()) == baseline + 1
    call(rt, "note", steps=failing, findings={"component": "x", "title": "One total is off on the base too", "detail": "test_total fails on the base",
                                               "state": "pre_existing"})
    assert len(open_now()) == baseline
    call(rt, "note", findings=[], not_checked={"what": "Flaky clock test", "detail": "test_total fails at midnight"})
    assert len(open_now()) == baseline
    # The next round after fixes: tests ran before, none since.
    folder, ids = start(rt, 'db.execute("SELECT id FROM widgets")\nre.compile(value)\nx = 1\n')
    run2 = rt.store.for_checkout(rt.root, "topic")
    assert run2.id != run.id and rt.store.handout(run2.id)["tested"]
    call(rt, "note", **base | {"answers": dict.fromkeys(ids, NAMED)}, findings=[])
    stale = len(open_now())
    assert stale and sync._round(rt.store, run2.id)["still_open"] == open_now()
    call(rt, "note", not_checked={"what": "Not tested in a browser", "why": "no_ui"})
    assert len(open_now()) == stale  # an unrelated not-tested entry: the test run is still asked for
    call(rt, "note", not_checked={"what": "Tests not run again", "why": "too_slow"})
    assert len(open_now()) == stale - 1
    call(rt, "note", not_checked=[], steps=failing | {"failed": 0, "error": ""})
    assert len(open_now()) == stale - 1
    assert not info.get("tested")  # the first round had no earlier test run


def test_a_look_the_author_skipped_is_recorded_with_its_reason(loop):
    """A look named in note `skipped` is not waited for, is recorded as skipped with its reason and is not called "not
    run" in the pull request text; a wrong look name stores nothing and names the right shape."""
    rt, root = loop
    folder, ids = start(rt)
    reply, failed = surface.call("note", {"checkout": str(root), "skipped": {"securty": "no route"}})
    assert failed and "security" in reply and "skipped" not in saved(rt)
    reply = call(rt, "note", skipped={"security": "no route or input touched", "decisions": "only the opening request",
                                      "screens": "CLI only"})
    assert "screens" in reply and "screens" not in saved(rt)["skipped"]
    (folder / "review.md").write_text("Draft")
    for name in ("missing.md", "breaks.md"):
        (folder / name).write_text("Points:\n- none\n")
    (folder / "rules.json").write_text("[]")
    decision = hooks.gate(rt, {"hook_event_name": "Stop"})
    assert decision.block and "second-look.md" in decision.reason
    assert "security.md" not in decision.reason and "decisions-look.md" not in decision.reason
    (folder / "second-look.md").write_text("Points:\n- none\n")
    call(rt, "note", answers=dict.fromkeys(ids, NAMED))
    review, = [i for i in rt.store.current_items(rt.store.for_checkout(root, "topic").id) if i.kind == "review"]
    agents = dict(review.data.agents)
    assert (agents["security look"], agents["decisions look"], agents["break look"]) == ("skipped", "skipped", "ran")
    body = preview(rt)
    assert not {"security look", "decisions look"} & looks(rt)[1] and saved(rt)["skipped"]["security"] == "no route or input touched"


def test_changed_code_needs_another_independent_review(loop):
    rt, root = loop
    _, ids = start(rt)
    for version in range(2):
        _, failed = surface.call("note", {"checkout": str(root), "skipped": {"second_look": "small"}})
        assert failed and "second_look" not in saved(rt).get("skipped", {})
        call(rt, "note", review="Draft", changes=[], answers=dict.fromkeys(ids, NAMED))
        assert hooks.gate(rt, {"hook_event_name": "Stop"}).block
        call(rt, "note", second_look="Points:\n- none")
        if not version:
            (root / "example.py").write_text('db.execute("SELECT id FROM widgets")\nre.compile(value)\n# fixed\n')
            call(rt, "review", base="HEAD")
            assert "second_look" not in saved(rt)


def test_the_second_look_brief_carries_the_looks_the_author_skipped(loop):
    """The second look judges the author's choices: after a note that skipped looks, its brief lists each by the name
    the pull request shows, with the reason; a later round that carries them keeps them in its brief. Nothing is added when nothing was skipped."""
    rt, root = loop
    folder, ids = start(rt)
    before = (folder / "brief.md").read_text()
    call(rt, "note", review="Draft")
    assert (folder / "brief.md").read_text() == before
    call(rt, "note", skipped={"breaks": "only a label changed"})
    call(rt, "note", skipped={"security": "no route or input touched", "missing": "one file", "rules": "no rule"})
    brief = (folder / "brief.md").read_text()
    assert brief.startswith(before.rstrip("\n")) and brief.count("break look: only a label changed") == 1
    assert "security look: no route or input touched" in brief
    call(rt, "note", second_look="Points:\n- none\n", answers=dict.fromkeys(ids, NAMED))
    (root / "example.py").write_text('db.execute("SELECT id FROM widgets")\nre.compile(value)  # a comment\n')
    call(rt, "review", base="HEAD")
    later = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    assert "break look: only a label changed" in (later / "brief.md").read_text()


def test_pitch_and_look_here_are_kept_for_the_text_and_carried(loop):
    """Both optional: a wrong shape stores nothing and names the right one; sent, they are the round's reports and a
    later round keeps them until they are sent anew."""
    rt, root = loop
    start(rt)
    for bad in ({"pitch": "x" * 141}, {"look_here": [{"where": "example.py", "why": "no line"}]},
                {"look_here": [{"where": f"example.py:{n}", "why": "w"} for n in range(1, 5)]}):
        reply, failed = surface.call("note", {"checkout": str(root), "review": "Draft", **bad})
        assert failed and "Nothing stored" in reply and "review" not in saved(rt)
    call(rt, "note", review="Draft", pitch="Widgets load in one step.", look_here={"where": "example.py:1", "why": "one query"})
    assert saved(rt)["pitch"] == "Widgets load in one step."
    assert saved(rt)["look_here"] == [{"where": "example.py:1", "why": "one query"}]
    (root / "example.py").write_text("x = 2\n")
    call(rt, "review", base="HEAD")
    assert saved(rt)["pitch"] == "Widgets load in one step."
    call(rt, "note", pitch="Widgets load faster.")
    assert saved(rt)["pitch"] == "Widgets load faster." and saved(rt)["look_here"][0]["why"] == "one query"
    body = preview(rt)  # the text opens with the sentence and links the place to start reading
    assert body.lstrip().startswith("**Widgets load faster.**") and "example.py:1" in body and "one query" in body


def test_security_look_declined_on_two_changes_is_off_for_that_agent_alone(loop, monkeypatch):
    from codecop_core import __main__, contracts as c, notes
    rt, root = loop
    no = {"security": "Declined: outside my rules", "missing": "small", "rules": "small", "breaks": "small"}
    monkeypatch.setattr(notes, "CLIENT", "reader 1.2")
    start(rt)
    call(rt, "note", skipped=no)
    start(rt, "value = 1\n")  # the round after fixes carries the skipped looks: saying it again is not a second decline
    call(rt, "note", skipped=no)
    assert rt.store.checks().agents == ("reader=1",)
    for branch, client, off in (("second", "reader 1.3", False), ("third", "reader 2.0", True), ("fourth", "other 1", False)):
        subprocess.run(["git", "-C", root, "checkout", "-q", "-b", branch], check=True)
        monkeypatch.setattr(notes, "CLIENT", client)
        (root / "example.py").write_text(f"value = '{branch}'\n")
        handout = call(rt, "review", base="HEAD")
        info = rt.store.handout(rt.store.for_checkout(root, branch).id)
        assert ("security" in info["off"]) == off and info["client"] == client.split()[0]
        assert ("`declined`" in handout) != off  # an agent not handed the look is not told how to decline it
        if branch == "second":
            assert "codecop checks --on security" in call(rt, "note", skipped=no)  # the agent is asked to tell the developer
            assert rt.store.checks().agents == ("reader=off",)
    monkeypatch.chdir(root)
    rt.store.save_checks(c.Checks(("rules",), rt.store.checks().agents))
    __main__.main(["checks", "--on", "security"])  # hands it out again, and leaves the project's other switches
    assert rt.store.checks() == c.Checks(("rules",))


def test_security_answer_clears_a_single_decline(loop, monkeypatch):
    from codecop_core import notes
    rt, _ = loop
    monkeypatch.setattr(notes, "CLIENT", "reader 1")
    start(rt)
    call(rt, "note", skipped={"security": "declined: outside reviewer permissions"})
    assert rt.store.checks().agents == ("reader=1",)
    folder, _ = start(rt, "value = 2\n")
    (folder / "security.md").write_text("Points:\n- none\n")
    call(rt, "note", review="Draft")
    assert not rt.store.checks().agents


def test_growth_waits_for_a_later_round_with_an_index(loop, monkeypatch):
    rt, root = loop
    long = root / "long.py"
    long.write_text("pass\n" * 60)
    (root / "schema.sql").write_text("select 1;\n" * 100)
    for name in ("a.py", "b.py", "c.py"):
        (root / name).write_text("pass\n")
    subprocess.run(["git", "-C", root, "add", "."], check=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"], check=True)
    started = []
    monkeypatch.setattr(index, "start", started.append)
    long.write_text("pass\n" * 61)
    assert "Could be smaller" not in call(rt, "review", base="HEAD")
    assert started == [root]
    index.ready(root).close()
    long.write_text("pass\n" * 62)
    handout = call(rt, "review", base="HEAD")
    info = rt.store.handout(rt.store.for_checkout(root, "topic").id)
    assert info["smaller"] == [dict(path="long.py", rank=1, before=60, after=62)]
    assert "T1. long.py" in handout
    call(rt, "note", review="Reviewed", answers={"T1": "These lines belong to the same loop."})
    long.write_text("pass\n" * 63)
    call(rt, "review", base="HEAD")
    assert saved(rt)["answers"]["T1"] == "These lines belong to the same loop."
    long.write_text("pass\n" * 60)
    (root / "a.py").write_text("pass\npass\n")
    assert "Could be smaller" not in call(rt, "review", base="HEAD")
    assert "T1" not in saved(rt).get("answers", {})
    subprocess.run(["git", "-C", root, "mv", "long.py", "renamed.py"], check=True)
    call(rt, "review", base="HEAD")
    assert not rt.store.handout(rt.store.for_checkout(root, "topic").id)["smaller"]


def test_repeated_definition_shows_both_places_but_not_methods(loop):
    rt, root = loop
    for name in ("a.py", "b.py"):
        (root / name).write_text("OLD_LIMIT = 1\n")
    subprocess.run(["git", "-C", root, "add", "."], check=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"], check=True)
    assignments = "logger = ...\nrouter = ...\n"
    (root / "a.py").write_text("class A:\n    def run(self): pass\nLIMIT = 3\nOLD_LIMIT = 2\n" + assignments)
    (root / "b.py").write_text("LIMIT = 4\nclass B:\n    def run(self): pass\nOLD_LIMIT = 1\n" + assignments)
    index.ready(root).close()
    handout = call(rt, "review", base="HEAD")
    hints = rt.store.handout(rt.store.for_checkout(root, "topic").id)["smaller"]
    assert hints == [dict(path="a.py", line=3, name="LIMIT", other="b.py", at=1)]
    assert "T1. `LIMIT`" in handout and "a.py:3" in handout and "b.py:1" in handout


def test_comments_among_added_lines(loop):
    from codecop_core import contracts as c
    rt, root = loop
    (root / "query.py").write_text('db.execute("SELECT id FROM widgets")\n')
    (root / "attrs.rs").write_text("#![allow(dead_code)]\n" + "#[inline]\n" * 10 + "fn run() {}\n")
    (root / "said.py").write_text("".join(f"# set value {n}\nvalue_{n} = {n}\n" for n in range(12)))
    handout = call(rt, "review", base="HEAD")
    assert "T1. said.py" in handout
    assert rt.store.handout(rt.store.for_checkout(root, "topic").id)["smaller"] == [
        dict(path="said.py", added=24, comments=12)]
    reply, failed = surface.call("note", {"checkout": str(root), "review": "Reviewed", "answers": {"D1": NAMED}})
    assert failed and json.loads(re.search(r"Send in note: (.*)", reply)[1]) == {"answers": {"T1": "…"}}
    answer = "Kept two comments explaining the units."
    call(rt, "note", answers={"T1": answer})
    assert saved(rt)["answers"]["T1"] == answer
    body = preview(rt)
    assert answer not in body and "T1" not in body
    rt.store.save_checks(c.Checks(("checklist",)))
    (root / "said.py").write_text("# why\n" * 12)
    assert "Could be smaller" not in call(rt, "review", base="HEAD")


@pytest.mark.parametrize("broken", [False, True])
def test_note_keeps_round_without_an_index(loop, monkeypatch, broken):
    from codecop_core import view

    rt, root = loop
    (root / "app.py").write_text('os.getenv("REGION")\n')
    starts = []
    monkeypatch.setattr(index, "start", starts.append)
    call(rt, "review", base="HEAD")
    starts.clear()

    def unavailable(root):
        starts.append(root)
        raise RuntimeError("scan failed")

    if broken:
        monkeypatch.setattr(index, "quick", unavailable)
    call(rt, "note", review="Reviewed", descriptions={"REGION": "Selects the region."})
    assert starts == [root] and not index.place(root).exists()
    assert rt.store.descriptions()["REGION"] == "Selects the region."
    assert any(r["kind"] == "review" for r in view.rows(rt, "Test"))


def test_descriptions_do_not_make_a_round(loop):
    from codecop_core import view

    rt, root = loop
    (root / "app.py").write_text('os.getenv("REGION")\nos.getenv("MODE")\n')
    call(rt, "review", base="HEAD")
    reply = call(rt, "note", descriptions={"REGION": "x" * 250, "MODE": "two\nlines"})
    assert "REGION" in reply and "MODE" in reply
    assert rt.store.descriptions() == {"REGION": "x" * 200, "MODE": ""}
    assert not [r for r in view.rows(rt, "Test") if r["kind"] == "review"]
    reply = call(rt, "note", descriptions={"OTHER": "Unrelated", "MODE": "Selects the mode."}, review="Reviewed")
    assert "OTHER" in reply and "OTHER" not in rt.store.descriptions()
    assert rt.store.descriptions()["MODE"] == "Selects the mode."
    assert any(r["kind"] == "review" for r in view.rows(rt, "Test"))


def test_round_measures_settings_against_the_base(loop):
    from codecop_core import view
    from test_publish import commit, git

    rt, root = loop
    (root / "other.py").write_text('os.getenv("SHARED")\n')
    git(root, "add", "other.py")
    commit(root, 'os.getenv("LIMIT", 10)\nos.getenv("OLD")\nos.getenv("SHARED")\n')
    (root / "cart.py").write_text('os.getenv("LIMIT", 20)\nos.getenv("REGION", "west")\n')
    call(rt, "review", base="HEAD")
    call(rt, "note", review="Reviewed")
    rnd = next(r["round"] for r in view.rows(rt, "Test") if r["kind"] == "review")
    assert rnd["setting_changes"] == [
        dict(name="LIMIT", kind="default changed", before="10", after="20", where="cart.py:1"),
        dict(name="OLD", kind="removed", before="", after="", where="cart.py:2"),
        dict(name="REGION", kind="added", before="", after='"west"', where="cart.py:2"),
    ]


def test_received_runtime_answer_precedes_first_review(loop):
    from codecop_core.contracts import Fact, make_item

    rt, root = loop
    (root / "app.py").write_text("pass\n")
    fact = Fact("production", "runtime", "unknown", "operator", rt.now())
    rt.store.receive([make_item(None, "", (), "agent", rt.now(), fact, lifecycle="active")], "team")
    assert "runtime" not in call(rt, "review", base="HEAD")


def test_runtime_fact_alone_is_not_a_round(loop):
    from codecop_core import view

    rt, root = loop
    (root / "app.py").write_text("pass\n")
    call(rt, "review", base="HEAD")
    rt.store.update_settings(rt, wait=True)
    assert rt.store.catalog(kind="RuntimeFiles") is None
    from codecop_core.pages.product_map import project_map
    checkouts = {}
    rows = view.rows(rt, "Test", checkouts)
    local = next(iter(checkouts))
    checkouts["shop/linked"] = dict(branch="preprod", asked=None)
    panel = project_map([], rows, {}, checkouts)["runtime"]
    assert panel["empty"] and set(panel["asked"]) == {local} and panel["asked"][local]
    assert panel["different"] == [("shop/linked", "preprod")]
    call(rt, "note", facts=dict(subject="storage", dimension="runtime", value="disk", basis="owner"))
    assert "disk" in call(rt, "context", goal="cart")
    assert not rt.store.publications(pending=True)
    assert {r["kind"] for r in view.rows(rt, "Test")} == {"fact"}


def test_runtime_answers_survive_review_facts(loop):
    from codecop_core import view

    rt, root = loop
    (root / "app.py").write_text("pass\n")
    call(rt, "review", base="HEAD")
    for i in range(7):
        call(rt, "note", facts=dict(subject=f"table{i}", dimension="runtime", value="runtimeValue" + "x"*200, basis="owner"))
    call(rt, "note", review="Checked", second_look="Points:\n- none",
         facts=dict(subject="table0", dimension="rows", value=42, basis="owner"))
    assert len([r for r in view.rows(rt, "Test") if r["kind"] == "fact"]) == 8
    lines = [line for line in call(rt, "context", goal="cart").splitlines() if "runtimeValue" in line]
    assert len(lines) == 4 and max(map(len, lines)) <= 160
    assert "runtimeValue" not in call(rt, "context", goal="table:table0")


def test_deployment_review_leaves_settings_alone(loop, monkeypatch):
    rt, root = loop
    (root / "Dockerfile").write_text("FROM python\nEXPOSE 8000\n")
    monkeypatch.setattr(index, "settings", lambda *a, **kw: pytest.fail("review refreshed settings"))
    call(rt, "review", base="HEAD")
    assert rt.store.catalog(kind="RuntimeFiles").data.entries


def test_words_alone_do_not_verify_runtime_facts(loop):
    rt, root = loop
    (root / "config.yaml").write_text("storage: postgres\n")
    call(rt, "review", base="HEAD")
    call(rt, "note", facts=dict(subject="storage", dimension="runtime", value="storage: mysql", basis="config.yaml:1"))
    assert "Estimated" in call(rt, "context", goal="storage")


def test_unchanged_listener_does_not_raise_reachability(loop):
    rt, root = loop
    app = root / "app.js"
    app.write_text("server.listen(8000)\n")
    for args in (("add", "app.js"), ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")):
        subprocess.run(["git", "-C", root, *args], check=True)
    app.write_text("server.listen(8000, ready)\n")
    (root / "Dockerfile").write_text("FROM node\nEXPOSE 8000\n")
    call(rt, "review", base="HEAD")
    info = rt.store.handout(rt.store.for_checkout(root, "topic").id)
    assert not any(p[3] == "reachability" for p in info["places"])


def test_load_expectations_follow_the_file(loop):
    from codecop_core import view
    from codecop_core.pages.product_map import project_map

    rt, root = loop
    start(rt, "pool = 20\n")
    assert "dimension `expectation`" in call(rt, "review", base="HEAD")
    call(rt, "note", facts=dict(subject="orders", value="500", basis="counted"))
    claim = dict(subject="fetchOrders", dimension="expectation", value="20", basis="example.py:1")
    call(rt, "note", facts=[claim, dict(claim, subject="exportOrders", value="90 MB", proof="missing.txt"),
                            dict(claim, subject="archive", value="5 GB", basis="other.py:1")])
    assert "Estimated" in next(line for line in call(rt, "context", goal="tune pool").splitlines() if "fetchOrders" in line)
    kept = {i.data.subject for i in rt.store.current_items(rt.store.for_checkout(root, "topic").id) if i.kind == "fact"}
    assert {"orders", "fetchOrders"} <= kept  # a later facts note adds to the round's facts
    (root / "example.py").write_text("pool = 25\n")
    assert "dimension `expectation`" not in call(rt, "review", base="HEAD")  # asked in the first round only
    folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    (folder / "proofs/load.txt").write_text("p95_ms=302\n")
    call(rt, "note", facts=dict(claim, value="about 300 ms", basis="example.py:1 proofs/load.txt"))
    (root / "example.py").write_text("pool = 30\n")
    recalled = call(rt, "context", goal="tune pool")
    assert "Verified" in next(line for line in recalled.splitlines() if "about 300 ms" in line)
    assert "90 MB" in recalled and "5 GB" not in recalled
    assert "5 GB" in call(rt, "context", goal="change other.py")
    call(rt, "review", base="HEAD")
    run = rt.store.for_checkout(root, "topic")
    brief = (Path(rt.store.handout(run.id)["folder"]) / "break-brief.md").read_text()
    assert "about 300 ms" in brief and "90 MB" in brief and "5 GB" not in brief
    rows = project_map([], view.rows(rt, "Test"), {})["expectations"]
    assert [(r["subject"], r["value"], r["mark"]) for r in rows] == [
        ("fetchOrders", "about 300 ms", "Verified"), ("archive", "5 GB", "Estimated"), ("exportOrders", "90 MB", "Estimated")]



def test_guard_ready_requires_current_review(loop):
    rt, root = loop
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    _, ids = start(rt)
    assert hooks.gate(rt, event).block
    call(rt, "note", review="Checked widgets", second_look="Points:\n- none", changes=[],
         answers=dict.fromkeys(ids, NAMED))
    assert not hooks.gate(rt, event).block
    (root / "example.py").write_text("changed")
    assert hooks.gate(rt, event).block


def test_reviewer_verification_needs_observation_and_current_proof(loop):
    import os
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    second = ("Points:\n- Escape closes both layers | Verify: dismiss, wait for exit and interact with panel"
              " | Suggest: stop propagation\n- Consider renaming the panel")
    _, failed = surface.call("note", dict(checkout=str(root), review="Dialog", second_look=second, changes=[],
                                          answers={"S1": "no change needed, tried in browser",
                                                   "S2": "no change needed, follows existing terminology"}))
    assert failed and hooks.gate(rt, event).block
    assert "S1" in kept(rt)["not_checked"] and "S2" not in kept(rt)["not_checked"]
    finding = {"from": "S1", "title": "Escape closes the panel", "component": "Application panel",
               "state": "mistake", "reason": "The dialog handles Escape first", "proof": "proofs/escape.log"}
    observed = finding | {"detail": "After exit the dialog was gone and clicking Edit opened the panel form"}
    path = folder / finding["proof"]
    for content in (None, "", "last build"):
        if content is not None:
            path.write_text(content)
        if content:
            os.utime(path, (1, 1))
        call(rt, "note", findings=[observed])
        assert hooks.gate(rt, event).block
    path.write_text("PASS dialog hidden after exit, Edit opened form")
    call(rt, "note", findings=[finding])
    assert hooks.gate(rt, event).block
    call(rt, "note", findings=[observed])
    assert not hooks.gate(rt, event).block
    assert "S1" not in kept(rt).get("not_checked", "")
    assert "escape.log" not in preview(rt)
    unused = folder / "proofs/unused.log"
    unused.write_text("PASS old test")
    (folder / "second-look.md").write_text("Points:\n- Different issue | Verify: save a second application")
    call(rt, "note", review="Dialog and application form")
    assert hooks.gate(rt, event).block
    replacement = observed | {"title": "Cannot save", "detail": "The second application was saved"}
    call(rt, "note", findings=[replacement])
    assert hooks.gate(rt, event).block
    call(rt, "note", findings=[replacement | {"proof": "proofs/unused.log"}])
    assert hooks.gate(rt, event).block
    path.write_text("PASS two applications saved")
    call(rt, "note", findings=[replacement])
    path.unlink()
    assert not hooks.gate(rt, event).block


def test_specialist_verification_can_remain_open_but_not_silently_pass(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    (folder / "breaks.md").write_text("Points:\n- Duplicate order | Verify: retry should create only one order")
    call(rt, "note", review="Checkout", changes=[], second_look="Points:\n- none",
         answers={"B1": "not checked, staging offline"})
    assert hooks.gate(rt, event).block
    issue = {"title": "Duplicate order", "component": "Checkout", "impact": "wrong_result", "from": "B1"}
    call(rt, "note", findings=[issue | dict(state="open", blocker=True, reason="Staging is offline")])
    assert hooks.gate(rt, event).block
    fixed = issue | dict(state="fixed", detail="Two submits created one order", proof="proofs/retry.txt")
    call(rt, "note", findings=[fixed])
    assert hooks.gate(rt, event).block
    (folder / "proofs/retry.txt").write_text("PASS count = 1 after two submits")
    call(rt, "note", findings=[fixed])
    assert not hooks.gate(rt, event).block


def test_verification_does_not_inherit_base_evidence(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    issue = {"title": "Old filter resets", "component": "Search", "state": "pre_existing",
             "detail": "The filter reset on the base branch too"}
    (folder / "proofs/base.log").write_text("Filter reset")
    call(rt, "note", review="Search", changes=[], second_look="Points:\n- none",
         findings=[issue | {"proof": "proofs/base.log"}])
    folder, _ = start(rt, "x = 2")
    issue["from"] = "F1 S1"
    call(rt, "note", review="Search", changes=[], findings=[issue],
         second_look="Points:\n- Filter resets | Verify: repeat search on base with two results")
    assert hooks.gate(rt, event).block
    (folder / "proofs/base.log").write_text("Base with two results: filter reset")
    call(rt, "note", findings=[issue | {"proof": "proofs/base.log"}])
    assert not hooks.gate(rt, event).block


def test_ui_dismissal_needs_matching_settled_observations(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    second = "Points:\n- Both close | Verify: press Escape and wait for exit | UI: dialog=hidden panel=visible"
    call(rt, "note", review="Dialog", changes=[], second_look=second)
    finding = {"from": "S1", "component": "Application panel", "title": "Both layers close", "state": "mistake",
               "detail": "Dialog closed but panel remained visible", "reason": "Panel stayed open after exit",
               "proof": ["proofs/escape.json", "proofs/pass.log"]}
    (folder / "proofs/pass.log").write_text("PASS")
    panel = dict(role="complementary", box=[1, 2, 300, 400])
    dialog = dict(role="dialog", box=[10, 30, 200, 90])
    closed = dict(dialog=None, panel=panel)
    good = dict(point="S1", before=dict(dialog=dialog, panel=panel), after=closed, confirmed=closed, elapsedMs=505)
    proof = folder / "proofs/escape.json"
    for bad in ["PASS", good | {"point": "V1"}, good | {"elapsedMs": 5}, good | {"before": closed},
                good | {"confirmed": dict(panel=None, dialog=None)}, good | {"after": dict(panel=panel)},
                good | {"confirmed": closed | {"panel": panel | {"role": "button"}}},
                good | {"confirmed": closed | {"panel": panel | {"box": [0, 0, 0, 0]}}}]:
        proof.write_text(json.dumps(bad))
        call(rt, "note", findings=[finding])
        assert hooks.gate(rt, event).block
        assert "Both layers close" not in preview(rt).partition("<details>")[2]
    proof.write_text(json.dumps(good))
    call(rt, "note", findings=[finding])
    assert not hooks.gate(rt, event).block
    assert "Both layers close" in preview(rt).partition("<details>")[2]
    assert "escape.json" not in preview(rt)


def test_ui_only_request_distinguishes_appearance_from_already_visible(loop):
    rt, root = loop
    folder, _ = start(rt, "x = 1")
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "gh pr ready"})
    call(rt, "note", review="Dialog", changes=[], second_look="Points:\n- Edit does nothing | UI: dialog=appears",
         answers={"S1": "no change needed, the editor opened"})
    assert hooks.gate(rt, event).block
    finding = {"from": "S1", "title": "Edit does nothing", "state": "mistake", "component": "Editor",
               "detail": "The dialog appeared after clicking Edit", "proof": "proofs/visible.json"}
    shown = {"dialog": dict(role="dialog", box=[20, 40, 200, 100])}
    data = dict(point="S1", before=shown, after=shown, confirmed=shown, elapsedMs=510)
    (folder / finding["proof"]).write_text(json.dumps(data))
    call(rt, "note", findings=[finding])
    assert hooks.gate(rt, event).block
    new = "proofs/appears.json"
    (folder / new).write_text(json.dumps(data | {"before": {"dialog": None}}))
    call(rt, "note", findings=[finding | {"proof": [new, finding["proof"]]}])
    assert hooks.gate(rt, event).block
    call(rt, "note", findings=[finding | {"proof": new}])
    assert not hooks.gate(rt, event).block
