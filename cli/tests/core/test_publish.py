import json
import os
import subprocess
from dataclasses import replace

import pytest

from codecop_core import contracts as c, home, publish, scope, surface


FAKE = '''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path
root = Path(os.environ["CODECOP_CORE_HOME"])
state = json.loads((root / "remote").read_text())
path = sys.argv[sys.argv.index("--method")+2]
method = sys.argv[sys.argv.index("--method")+1]
assert path.startswith("repos/shop/web/")
with (root/"calls").open("a") as f:
    print(method, path, file=f)
if "/git/" in path and "/heads/" not in path:  # the pictures' blobs, tree, commit and side reference
    sent = sys.stdin.read()
    with (root/"git").open("a") as f:
        print(method, path.split("/git/")[1], sent, file=f)
    if state.get("pictures_fail") or method == "PATCH" and not state.get("ref"):
        sys.exit(1)
    if path.endswith("git/refs"):
        (root / "remote").write_text(json.dumps(state | {"ref": True}))
    result = {"sha": hashlib.sha1(sent.encode()).hexdigest()}
elif "git/ref" in path:
    branch = path.split("/")[-1]
    result = {"ref":"refs/heads/"+branch, "object":{"sha":state[branch]}}
elif "pulls?state=all" in path:
    result = state.get("list", [])
elif path.endswith(("comments","reviews")):
    result = [[{"user":{"type":"User","login":"dev"},"body":"Consider focus"},
               {"user":{"type":"Bot"},"body":"skip"}]]
else:
    def pin(branch):
        return {"sha":state[branch],"ref":branch,"repo":{"full_name":"shop/web"}}
    result = {"number":7,"state":"open","draft":False,"base":pin("main"),"head":pin(state.get("head", "cart"))}
    result["body"] = state.get("body")
    if method != "GET":
        (root/method).write_text(sys.stdin.read())
print(json.dumps(result))
'''


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args]).decode().strip()


def commit(root, text):
    (root / "cart.py").write_text(text)
    git(root, "add", "cart.py")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "change")
    return git(root, "rev-parse", "HEAD")


def setup(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", "https://github.com/shop/web.git")
    base = commit(root, "before")
    git(root, "checkout", "-qb", "cart")
    head = commit(root, "after")
    gh = tmp_path / "gh"
    gh.write_text(FAKE)
    gh.chmod(0o700)
    (tmp_path / "remote").write_text(json.dumps({"main": base, "cart": head}))
    return root


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return home.open(setup(tmp_path))


def begin(rt):
    run = rt.store.begin(scope.snapshot(rt.root, "main", "committed", destination=rt.store.destination))
    from codecop_core.review import review
    review(rt, run)
    return run


def add(rt, run, data):
    item = c.make_item(run, rt.store.operation("cart.remove").id,
                       (scope.ref(rt.root, "cart.py", 1),), "writer", rt.now(), data)
    rt.store.save(run.id, {item.id: [item]})
    return item


TARGET = c.Target("shop/web", "main", "cart", "Empty cart", False)


@pytest.mark.parametrize("final,expected", [(publish.merged, "active"), (publish.closed, "withdrawn")])
def test_publish(rt, tmp_path, final, expected):
    run = begin(rt)
    fact = add(rt, run, c.Fact("cart", "items", "10", "owner", "today"))
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError, match="Approval"):
        publish.publish(rt, saved.id, "wrong")
    assert not (tmp_path / "calls").exists()
    receipt = publish.publish(rt, saved.id, saved.digest)
    assert receipt.number == 7
    assert json.loads((tmp_path / "POST").read_text())["body"] == saved.body
    assert rt.store.items(run.id, lifecycle="proposed") == [replace(fact, lifecycle="proposed")]
    assert len(publish.read_comments(rt, 7)) == 3
    commit(rt.root, "fixed")
    run = begin(rt)
    saved = publish.preview(rt, run.id, replace(TARGET, number=7))
    with pytest.raises(ValueError, match="pins"):
        publish.publish(rt, saved.id, saved.digest)
    assert not (tmp_path / "PATCH").exists()
    (tmp_path / "remote").write_text(json.dumps({"main": saved.base_sha, "cart": saved.head}))
    publish.publish(rt, saved.id, saved.digest)
    assert json.loads((tmp_path / "PATCH").read_text())["body"] == saved.body
    later = add(rt, run, c.Fact("cart", "items", "20", "owner", "now"))
    final(rt, 7)
    assert [i.id for i in rt.store.items(run.id, lifecycle=expected)] == [fact.id]
    assert rt.store.items(run.id, lifecycle="draft") == [later]


@pytest.mark.parametrize("branch", ["main", "cart"])
def test_moved(rt, tmp_path, branch):
    saved = publish.preview(rt, begin(rt).id, TARGET)
    path = tmp_path / "remote"
    path.write_text(json.dumps(json.loads(path.read_text()) | {branch: "moved"}))
    with pytest.raises(ValueError, match="moved"):
        publish.publish(rt, saved.id, saved.digest)
    assert not (tmp_path / "POST").exists()


def test_replay(rt, tmp_path):
    run = begin(rt)
    saved = publish.preview(rt, run.id, TARGET)
    (rt.root / "other").touch()
    with pytest.raises(ValueError, match="Commit"):
        publish.publish(rt, saved.id, saved.digest)
    (rt.root / "other").unlink()
    add(rt, run, c.Report("review", json.dumps("Lost focus")))
    with pytest.raises(ValueError, match="changed"):
        publish.publish(rt, saved.id, saved.digest)
    assert not (tmp_path / "calls").exists()


def test_protocol(rt, capsys):
    assert surface.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    msg = {"jsonrpc": "2.0", "method": "tools/list", "id": 0}
    assert len(surface.handle(msg)["result"]["tools"]) == 6
    assert surface.handle(msg | {"method": "tools/call"})["error"]["code"] == -32602
    begin(rt)
    from codecop_core.__main__ import main
    assert main(["preview-pr", "--checkout", str(rt.root), "--base", "main", "--title", "Test"]) == 0
    assert "approval" in capsys.readouterr().out
    assert surface.call("note", {"checkout": "."})[1]


def test_update_preserves_edits(rt, tmp_path):
    run = begin(rt)
    first = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, first.id, first.digest)
    remote = tmp_path / "remote"
    def change(body):
        remote.write_text(json.dumps(json.loads(remote.read_text()) | {"body": body}))
    target = replace(TARGET, number=7)
    change("Intro\n" + first.body + "\nFooter")
    saved = publish.preview(rt, run.id, target)
    assert not saved.notice
    change(saved.body.replace("<!-- codecop:end", "human edit\n<!-- codecop:end"))
    with pytest.raises(ValueError, match="changed"):
        publish.publish(rt, saved.id, saved.digest)
    assert not (tmp_path / "PATCH").exists()
    updated = publish.preview(rt, run.id, target)
    assert updated.notice and updated.body == saved.body
    publish.publish(rt, updated.id, updated.digest)
    assert json.loads((tmp_path / "PATCH").read_text()) == {"body": "Intro\n" + first.body + "\nFooter"}


def test_approved_console_projection(rt, tmp_path):
    from codecop_core import notes, sync
    home.save_destination(rt.store.project, "team")
    rt = home.open(rt.root)
    run = begin(rt)
    from pathlib import Path
    (Path(rt.store.handout(run.id)["folder"]) / "missing.md").write_text("Check receipts")
    (Path(rt.store.handout(run.id)["folder"]) / "screen-look.md").write_text("Count says three")
    (Path(rt.store.handout(run.id)["folder"]) / "breaks.md").write_text("Loop calls out per item")
    screen = tmp_path / "view.png"
    screen.write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + b"\0\0\0\x10"*2 + bytes(9))
    notes.note(rt, run, dict(review="a"*50000+"private tail", text="private note", findings={"title": "issue", "component": "cart"},
                             screens=dict(path=str(screen), shows="cart", component="cart"), answers={"cart.py:2":{"answer":"offline","part":"cart","name":"total","kind":"database query"}, "V1":"no change needed, count is right"}, second_look="ok"))
    output, failed = surface.call("preview_pr", dict(checkout=str(rt.root), title="Cart", base="main"))
    assert not failed and "1 finding, 1 review round, 1 screenshot." in output
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id, saved.digest)
    payload = sync._batch(rt)[0]
    raw = json.dumps(payload)
    assert all(x not in raw for x in ("private tail", "private note", str(tmp_path)))
    # Answers to the fresh looks' points and to path:line places stay out of the round; F, L, Q, C, D and R ids go.
    assert [r["round"]["answers"] for r in payload["rows"] if "round" in r] == [{}]
    reports = notes.reports([c.Item.from_json(json.dumps(r["item"])) for r in payload["rows"]])
    assert reports["review"].endswith("[cut]") and reports["review"] not in saved.body
    assert "offline" in reports["stored_data"]
    # Points and their answers are shared like the other answers; open ones stay under Not checked.
    assert "V1 (screens look): screen-look.md ends without a Points: list  \n  no change needed, count is right" in reports["points"]
    assert "M1 (missing anywhere else): missing.md ends without a Points: list" in reports["not_checked"]
    # Raw fresh-agent answers reach the console record only, each labelled as a fresh agent's.
    assert reports["second_look"] == "Second look (as reported by a fresh agent, 1 lines)\nok"
    summary = "Missing anywhere else (as reported by a fresh agent, 1 lines)"
    assert reports["missing"] == summary + "\nCheck receipts"
    look = "Screens, as a user sees them (as reported by a fresh agent, 1 lines)"
    assert reports["screen_look"] == look + "\nCount says three"
    assert reports["breaks"] == "What would make this break (as reported by a fresh agent, 1 lines)\nLoop calls out per item"
    assert all(x not in saved.body for x in ("Check receipts", "Count says three", "Loop calls out", "as reported by a fresh agent, 1 lines"))
    assert "B1 (break look): breaks.md ends without a Points: list" in reports["not_checked"]
    assert "Pat" not in saved.body and "Pat" not in raw


def test_screen_reason_reaches_pull_request_and_pages(rt):
    from codecop_core import notes, sync

    commit(rt.root, 'render("cart")\n')
    run = begin(rt)
    with pytest.raises(ValueError):
        publish.preview(rt, run.id, TARGET)
    reason = dict(what="Screens need a browser", why="no_tool")
    notes.note(rt, run, dict(review="Cart", not_checked=reason))
    body = publish.preview(rt, run.id, TARGET).body
    assert reason["what"] in body.split("### Not tested yet")[1]
    review, = (i for i in rt.store.current_items(run.id) if i.kind == "review")
    entry, = sync.record(rt.store, review, {}, {})["round"]["unchecked"]
    assert entry["what"] == reason["what"] and entry["why"] == reason["why"]


def test_marked_screens_go_with_the_round(rt, tmp_path):
    from codecop_core import notes, sync
    home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
    rt = home.open(rt.root)
    run = begin(rt)
    image = tmp_path / "cart.webp"
    image.write_bytes(b"RIFF" + bytes(4) + b"WEBPVP8X" + bytes(8) + b"\x0f\0\0\x07\0\0")
    notes.note(rt, run, dict(changes=dict(before="Two", after="Three", component="cart"),
                             screens=dict(path=str(image), shows="cart", component="cart", marks=[dict(box=[0,0,16,8], change=1)])))
    saved = publish.preview(rt, run.id, TARGET)
    assert f"https://team.example/o/demo/p/cart/r/{run.lineage[:16]}" in saved.body
    assert "1 screenshot, 1 mark." in publish.disclosure(rt.store, saved)
    # Before publication the round goes with its rule, its screenshot and the file, without a pull request.
    early = sync._batch(rt)[0]
    assert list(early["files"]) == [saved.uploads[0].sha256] and all(r["pr"] is None for r in early["rows"])
    assert {"Review", "Change", "Report"} <= {r["item"]["data"]["type"] for r in early["rows"]}
    publish.publish(rt, saved.id, saved.digest)
    payload = sync._batch(rt)[0]
    assert list(payload["files"]) == [saved.uploads[0].sha256]
    assert "marks" in json.dumps(payload["rows"])


def test_a_merge_is_seen_on_context_without_asking(rt, tmp_path, monkeypatch):
    """Context lists the repository's pull requests once while one CodeCop knows of is open; without gh nothing changes."""
    import shutil
    run = begin(rt)
    fact = add(rt, run, c.Fact("cart", "items", "10", "owner", "today"))
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id, saved.digest)
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"list": [
        {"number": 8, "state": "open", "base": {"ref": "main"}},
        {"number": 7, "state": "closed", "draft": False, "base": {"ref": "main"}, "created_at": "2026-12-01T00:00:00Z",
         "merged_at": "2026-12-02T00:00:00Z", "closed_at": "2026-12-02T00:00:00Z"}]}))

    def context():
        text, failed = surface.call("context", {"checkout": str(rt.root), "goal": "cart"})
        assert not failed, text
        return text

    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "git").symlink_to(shutil.which("git"))
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(bare))
        without = context()
    assert rt.store.item(fact.id).lifecycle == "proposed" and rt.store.pulls()[0]["state"] == "open"
    calls = (tmp_path / "calls").read_text()
    assert context() == without
    assert rt.store.item(fact.id).lifecycle == "active"
    assert [(p["number"], p["state"]) for p in rt.store.pulls()] == [(7, "merged")]
    context()  # nothing open any more: no call
    assert (tmp_path / "calls").read_text().count("pulls?state=all") == calls.count("pulls?state=all") + 1


def shots(rt, tmp_path, run, shows="Cart, two items"):
    from codecop_core import notes
    sent = []
    for n, side in enumerate(("before", "after")):
        image = tmp_path / f"{side}.webp"
        image.write_bytes(b"RIFF" + bytes(4) + b"WEBPVP8X" + bytes(8) + bytes([15 + n, 0, 0, 7, 0, 0]))
        sent.append(dict(path=str(image), shows=f"{shows} ({side})", component="cart", side=side, of="cart"))
    notes.note(rt, run, dict(changes=dict(before="Two", after="Three", component="cart"), screens=sent))
    return [(tmp_path / f"{side}.webp").read_bytes() for side in ("before", "after")]


def git_calls(tmp_path):
    return [line.split(" ", 2) for line in (tmp_path / "git").read_text().splitlines()]


def test_screenshots_are_stored_on_a_side_reference_and_linked(rt, tmp_path):
    import base64
    import shutil
    from codecop_core import notes
    run = begin(rt)
    images = shots(rt, tmp_path, run)
    notes.note(rt, run, dict(pitch="Cart totals update immediately.",
                             decisions=dict(decision="Show discounts", state="partly", missing="Coupon totals"),
                             findings=[dict(title="Wrong tax", component="cart", impact="wrong_result", state="fixed"),
                                       dict(title="Stale label", component="cart", impact="user_confusion", state="fixed"),
                                       dict(title="Double charge", component="cart", impact="cost", where="cart.py:1", detail="Retry bills twice"),
                                       dict(title="Missing receipt", component="cart", impact="wrong_result")],
                             not_checked=dict(what="Real card", why="needs_secret", detail="No key"),
                             steps=[dict(kind="tests", what="pytest", seconds=1, outcome="done", passed=3, failed=0),
                                    dict(kind="tests", what="pytest -m slow", seconds=1, outcome="blocked", blocked_by="needs_service")]))
    saved = publish.preview(rt, run.id, TARGET)
    assert "shop/web under refs/codecop/shots/cart" in publish.disclosure(rt.store, saved)
    publish.publish(rt, saved.id, saved.digest)
    calls = git_calls(tmp_path)
    blobs = [base64.b64decode(json.loads(body)["content"]) for method, path, body in calls if path == "blobs"]
    assert sorted(blobs) == sorted(images)
    commit = next(json.loads(body) for _, path, body in calls if path == "commits")
    assert commit["parents"] == [] and len(json.loads(next(b for _, p, b in calls if p == "trees"))["tree"]) == 2
    made = next(line for line in (tmp_path / "git").read_text().splitlines() if " commits " in line)
    sha = __import__("hashlib").sha1(made.split(" ", 2)[2].encode()).hexdigest()
    assert any(path == "refs" and json.loads(body) == {"ref": "refs/codecop/shots/cart", "sha": sha} for _, path, body in calls)
    published = json.loads((tmp_path / "POST").read_text())["body"]
    # The published text is the approved one with the commit in the picture addresses, nothing else.
    assert published.count(f"/blob/{sha}/") == 2 and published.replace(sha, publish.SHOTS) == saved.body
    # An update moves the reference and does not mistake the stored pictures for a human edit.
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"body": published}))
    again = publish.preview(rt, run.id, c.Target("shop/web", "main", "cart", "Empty cart", False, 7))
    assert not again.notice
    publish.publish(rt, again.id, again.digest)
    assert git_calls(tmp_path)[-1][:2] == ["PATCH", "refs/codecop/shots/cart"]

    assert saved.body.count("[!CAUTION]") == 2 and "[!WARNING]" in saved.body and "<details>" in saved.body
    assert all(x in saved.body for x in ("Wrong tax", "Stale label", "Real card", "Retry bills twice"))
    assert "on the author's word, no proof file" in saved.body  # a fix without a proof file says so
    home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
    connected = home.open(rt.root)
    shutil.copytree(rt.blobs, connected.blobs, dirs_exist_ok=True)
    connected.store.carry(rt.store.path)
    brief = publish.preview(connected, run.id, TARGET)
    link = f"https://team.example/o/demo/p/cart/r/{run.lineage[:16]}"
    assert brief.body.count(link) == 1
    summary = next(line for line in brief.body.splitlines() if link in line)
    assert [word for word in summary.split() if word.isdigit()] == ["1", "1", "2", "1"]
    assert all(x in brief.body for x in ("Double charge", "Missing receipt", "cart.py:1", "Show discounts", "Coupon totals"))
    assert "**Checked:**" in brief.body and "**Checked:**" not in saved.body  # what was checked, said in the open
    assert "3 passed, a later run did not finish" in brief.body  # the run that passed, and that it was not the last
    assert all(x not in brief.body for x in ("[!CAUTION]", "[!WARNING]", "<details>", "Wrong tax", "Stale label", "Real card",
                                             "Retry bills twice", "<img", "Two", "Three"))
    calls = git_calls(tmp_path)
    publish.publish(connected, brief.id, brief.digest)
    assert git_calls(tmp_path) == calls
    connected.store.save_sharing(c.Sharing(testing=False))
    private = publish.preview(connected, run.id, TARGET)
    assert private.body.rsplit("<sub>", 1)[0] == saved.body.rsplit("<sub>", 1)[0]


def test_a_failed_picture_upload_publishes_the_text_without_pictures(rt, tmp_path):
    run = begin(rt)
    shots(rt, tmp_path, run)
    saved = publish.preview(rt, run.id, TARGET)
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"pictures_fail": True}))
    assert publish.publish(rt, saved.id, saved.digest).number == 7
    published = json.loads((tmp_path / "POST").read_text())["body"]
    assert "<img" not in published and publish.SHOTS not in published and "/blob/" not in published
    assert "Screens: 2 screenshots" in published


def test_a_caption_with_a_pipe_or_line_break_keeps_the_table(rt, tmp_path):
    run = begin(rt)
    shots(rt, tmp_path, run, shows="Cart | totals\nsecond line " + "long " * 80)
    body = publish.preview(rt, run.id, TARGET).body
    table = body[body.index("| Before | After |"):].split("\n\n")[0].splitlines()
    assert len(table) == 3 and all(row.count("|") == 3 for row in table)


def png(tmp_path, name, tail):  # 600 x 400 by its header
    (tmp_path / name).write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\x02\x58\0\0\x01\x90" + bytes(8) + bytes([tail]))
    return str(tmp_path / name)


def test_open_and_untested_stay_in_the_open_and_old_problems_are_not_counted_as_fixed(rt, tmp_path):
    from codecop_core import notes
    run = begin(rt)
    odd = "Totals | <b>wrong</b>\nfor two"
    notes.note(rt, run, dict(findings=[dict(title=odd, component="cart", impact="security", where="cart.py:1"),
                                       dict(title="Old leak", component="cart", impact="security", state="fixed", existing=True, proof=png(tmp_path, "p.png", 1)),
                                       dict(title="Older leak", component="cart", impact="security", state="pre_existing")],
                             not_checked=dict(what="Checkout with a | real card", why="needs_secret", detail="No key here")))
    body = publish.preview(rt, run.id, TARGET).body
    shown = body.split("<details>")[0]
    assert "Totals &#124; &lt;b&gt;wrong&lt;/b&gt; for two" in shown and "Checkout with a &#124; real card" in shown
    assert "<b>wrong" not in body and "Old leak" not in shown  # the only fix was already in the code
    assert "Old leak" in body.partition("Already in the code")[2] and "Older leak" in body.partition("Already in the code")[2]


def test_nothing_found_gives_no_box_and_no_picture(rt, tmp_path):
    from codecop_core import notes
    run = begin(rt)
    notes.note(rt, run, dict(review="# Cart\n\nThe cart empties."))
    body = publish.preview(rt, run.id, TARGET).body
    assert "[!CAUTION]" not in body and "[!WARNING]" not in body and "<img" not in body and publish.PICTURES[0] not in body


def test_marked_pairs_are_drawn_stored_and_an_unchanged_pair_left_out(rt, tmp_path):
    import base64
    from xml.etree import ElementTree
    from codecop_core import notes
    run = begin(rt)
    mark = dict(box=[2, 2, 8, 8], change=1, says="Total <b> & | tax\nshown")
    same = png(tmp_path, "same.png", 9)
    notes.note(rt, run, dict(changes=dict(before="Two", after="Three", component="cart"), screens=[
        dict(path=png(tmp_path, "b.png", 1), shows="Cart <before> | one", side="before", of="cart | total", component="cart", marks=[mark]),
        dict(path=png(tmp_path, "a.png", 2), shows="Cart after", side="after", of="cart | total", component="cart", marks=[mark]),
        dict(path=same, shows="List", side="before", of="list", component="cart"),
        dict(path=same, shows="List", side="after", of="list", component="cart"),
        dict(path=png(tmp_path, "c.png", 3), shows="Long", side="before", of="long", component="cart", marks=[dict(mark, says="word " * 80)]),
        dict(path=png(tmp_path, "d.png", 4), shows="Long", side="after", of="long", component="cart")]))
    saved = publish.preview(rt, run.id, TARGET)
    # One pair drawn, the unchanged one left out, and words too long for two lines never cut: that pair goes plain.
    assert saved.body.count(".svg?raw=true") == 1 and saved.body.count(".png?raw=true") == 2 and "…" not in saved.body
    publish.publish(rt, saved.id, saved.digest)
    blobs = [base64.b64decode(json.loads(body)["content"]) for _, path, body in git_calls(tmp_path) if path == "blobs"]
    svg, = [b for b in blobs if b.startswith(b"<svg")]
    drawn = ElementTree.fromstring(svg)  # well formed, whatever the captions held
    assert base64.b64encode((tmp_path / "a.png").read_bytes()).decode() in svg.decode() and drawn.tag.endswith("svg")
    published = json.loads((tmp_path / "POST").read_text())["body"]
    sha = next(json.loads(body)["sha"] for _, path, body in git_calls(tmp_path) if path == "refs")
    assert published.replace(sha, publish.SHOTS) == saved.body and f"/blob/{sha}/" in published


def test_working_lesson_crosses_branches(rt):
    from test_review_loop import call

    git(rt.root, "checkout", "-q", "main")
    lesson = dict(globs=["cart.py"], say="Include discounts in cart totals", example="cart.py:1", source="cart tests")
    call(rt, "note", learnings=[lesson])
    run = rt.store.for_checkout(rt.root, "main")
    assert not run.scope.files and not rt.store.handout(run.id)
    item, = rt.store.current_items(run.id)
    git(rt.root, "checkout", "-q", "cart")
    assert lesson["say"] in call(rt, "context", goal="cart.py")
    assert lesson["say"] in call(rt, "review", base="main")
    saved = publish.preview(rt, rt.store.for_checkout(rt.root, "cart").id, TARGET)
    assert saved.item_ids.count(item.id) == 1
    publish.publish(rt, saved.id, saved.digest)
    assert rt.store.item(item.id).lifecycle == "proposed"
    publish.merged(rt, 7)
    assert rt.store.item(item.id).lifecycle == "active"


def test_pull_request_names_changed_settings_and_secret_defaults_stay_private(rt):
    from codecop_core import notes, view

    git(rt.root, "branch", "-f", "main", commit(rt.root, 'os.getenv("APP_PASSWORD", "previous-example")\n'))
    commit(rt.root, 'os.getenv("APP_PASSWORD", "example-only")\nos.getenv("DB_URL", "db://u:p@host/db")\n')
    run = begin(rt)
    notes.note(rt, run, dict(review="Reviewed"))
    body = publish.preview(rt, run.id, TARGET).body
    assert "DB_URL" in body  # a reviewer sees the setting the change adds
    records = json.dumps(view.rows(rt, "Test"))
    for secret in ("previous-example", "example-only", "u:p@"):
        assert secret not in records and secret not in body
