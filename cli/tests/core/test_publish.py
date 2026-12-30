import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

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
    result = {"number":7,"state":"open","draft":state.get("draft", False),"base":pin("main"),"head":pin(state.get("head", "cart"))}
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


def begin(rt, *, complete=True):
    run = rt.store.begin(scope.snapshot(rt.root, "main", "committed", destination=rt.store.destination))
    from codecop_core.review import review
    review(rt, run)
    if complete:
        from codecop_core import notes
        notes.note(rt, run, dict(review="Checked cart", changes=[], second_look="Points:\n- none"))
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
    assert not (tmp_path / "calls").exists()
    receipt = publish.publish(rt, saved.id)
    assert receipt.number == 7
    assert json.loads((tmp_path / "POST").read_text())["body"] == saved.body
    assert rt.store.items(run.id, kind="fact", lifecycle="proposed") == [replace(fact, lifecycle="proposed")]
    assert len(publish.read_comments(rt, 7)) == 3
    commit(rt.root, "fixed")
    run = begin(rt)
    saved = publish.preview(rt, run.id, replace(TARGET, number=7))
    with pytest.raises(ValueError, match="pins"):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "PATCH").exists()
    (tmp_path / "remote").write_text(json.dumps({"main": saved.base_sha, "cart": saved.head}))
    publish.publish(rt, saved.id)
    assert json.loads((tmp_path / "PATCH").read_text())["body"] == saved.body
    later = add(rt, run, c.Fact("cart", "items", "20", "owner", "now"))
    final(rt, 7)
    assert [i.id for i in rt.store.items(run.id, kind="fact", lifecycle=expected)] == [fact.id]
    assert rt.store.items(run.id, kind="fact", lifecycle="draft") == [later]


@pytest.mark.parametrize("branch", ["main", "cart"])
def test_moved(rt, tmp_path, branch):
    saved = publish.preview(rt, begin(rt).id, TARGET)
    path = tmp_path / "remote"
    path.write_text(json.dumps(json.loads(path.read_text()) | {branch: "moved"}))
    with pytest.raises(ValueError, match="moved"):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "POST").exists()


def test_replay(rt, tmp_path):
    run = begin(rt)
    saved = publish.preview(rt, run.id, TARGET)
    (rt.root / "other").touch()
    with pytest.raises(ValueError, match="Commit"):
        publish.publish(rt, saved.id)
    (rt.root / "other").unlink()
    add(rt, run, c.Report("review", json.dumps("Lost focus")))
    with pytest.raises(ValueError, match="changed"):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "calls").exists()


def test_protocol(rt, capsys):
    assert surface.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    msg = {"jsonrpc": "2.0", "method": "tools/list", "id": 0}
    assert len(surface.handle(msg)["result"]["tools"]) == 6
    assert surface.handle(msg | {"method": "tools/call"})["error"]["code"] == -32602
    begin(rt)
    from codecop_core.__main__ import main
    assert main(["preview-pr", "--checkout", str(rt.root), "--base", "main", "--title", "Test"]) == 0
    output = capsys.readouterr().out
    preview_id = output.split("preview_id ")[1].split()[0]
    assert main(["publish-pr", "--checkout", str(rt.root), "--preview-id", preview_id]) == 0
    assert "https://github.com/" in capsys.readouterr().out
    assert surface.call("note", {"checkout": "."})[1]


def test_mcp_publish_uses_saved_preview_id(rt, tmp_path):
    begin(rt)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    tools = surface.handle(msg)["result"]["tools"]
    schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "publish_pr")
    assert set(schema["required"]) == {"checkout", "preview_id"}
    assert "approval" not in schema["properties"]

    def call(name, **args):
        params = dict(name=name, arguments=dict(checkout=str(rt.root), **args))
        result = surface.handle(msg | {"method": "tools/call", "params": params})["result"]
        assert not result["isError"], result
        return result["content"][0]["text"]

    preview = call("preview_pr", title="Cart", base="main")
    assert not (tmp_path / "POST").exists()
    key = preview.split("preview_id ")[1].split()[0]
    assert "https://github.com/shop/web/pull/7" in call("publish_pr", preview_id=key)
    assert json.loads((tmp_path / "POST").read_text())["body"] == rt.store.preview(key).body


def test_update_preserves_edits(rt, tmp_path):
    run = begin(rt)
    first = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, first.id)
    remote = tmp_path / "remote"
    def change(body):
        remote.write_text(json.dumps(json.loads(remote.read_text()) | {"body": body}))
    target = replace(TARGET, number=7)
    change("Intro\n" + first.body + "\nFooter")
    request = dict(checkout=str(rt.root), base="main", title=target.title, number=7)
    text, failed = surface.call("preview_pr", request)
    assert not failed and "publish_pr" in text
    saved = rt.store.preview(text.split("preview_id ")[1].split()[0])
    assert not saved.notice
    change(saved.body.replace("<!-- codecop:end", "human edit\n<!-- codecop:end"))
    with pytest.raises(ValueError, match="changed"):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "PATCH").exists()
    text, failed = surface.call("preview_pr", request)
    assert not failed and "publish_pr" not in text and not (tmp_path / "PATCH").exists()
    updated = rt.store.preview(text.split("preview_id ")[1].split()[0])
    assert updated.notice and updated.notice in text and updated.body == saved.body
    publish.publish(rt, updated.id)
    assert json.loads((tmp_path / "PATCH").read_text()) == {"body": "Intro\n" + first.body + "\nFooter"}


def test_approved_console_projection(rt, tmp_path):
    from codecop_core import notes, sync
    home.save_destination(rt.store.project, "team")
    rt = home.open(rt.root)
    run = begin(rt, complete=False)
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
    publish.publish(rt, saved.id, allow_incomplete=True)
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
    run = begin(rt, complete=False)
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError):
        publish.publish(rt, saved.id)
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
    run = begin(rt, complete=False)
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
    publish.publish(rt, saved.id, allow_incomplete=True)
    payload = sync._batch(rt)[0]
    assert list(payload["files"]) == [saved.uploads[0].sha256]
    assert "marks" in json.dumps(payload["rows"])


def test_a_merge_is_seen_on_context_without_asking(rt, tmp_path, monkeypatch):
    """Context lists the repository's pull requests once while one CodeCop knows of is open; without gh nothing changes."""
    import shutil
    run = begin(rt)
    fact = add(rt, run, c.Fact("cart", "items", "10", "owner", "today"))
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id)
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
    publish.publish(rt, saved.id, allow_incomplete=True)
    calls = git_calls(tmp_path)
    blobs = [base64.b64decode(json.loads(body)["content"]) for method, path, body in calls if path == "blobs"]
    assert sorted(blobs) == sorted(images)
    commit = next(json.loads(body) for _, path, body in calls if path == "commits")
    assert commit["parents"] == [] and len(json.loads(next(b for _, p, b in calls if p == "trees"))["tree"]) == 2
    made = next(line for line in (tmp_path / "git").read_text().splitlines() if " commits " in line)
    sha = __import__("hashlib").sha1(made.split(" ", 2)[2].encode()).hexdigest()
    assert any(path == "refs" and json.loads(body) == {"ref": "refs/codecop/shots/cart", "sha": sha} for _, path, body in calls)
    published = json.loads((tmp_path / "POST").read_text())["body"]
    # The published text is the previewed one with the commit in the picture addresses, nothing else.
    assert published.count(f"/blob/{sha}/") == 2 and published.replace(sha, publish.SHOTS) == saved.body
    # An update moves the reference and does not mistake the stored pictures for a human edit.
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"body": published}))
    again = publish.preview(rt, run.id, c.Target("shop/web", "main", "cart", "Empty cart", False, 7))
    assert not again.notice
    publish.publish(rt, again.id, allow_incomplete=True)
    assert git_calls(tmp_path)[-1][:2] == ["PATCH", "refs/codecop/shots/cart"]

    assert saved.body.count("[!CAUTION]") == 2 and "[!WARNING]" in saved.body
    assert all(x in saved.body for x in ("Wrong tax", "Stale label", "Real card"))
    assert "Retry bills twice" not in saved.body
    home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
    connected = home.open(rt.root)
    shutil.copytree(rt.blobs, connected.blobs, dirs_exist_ok=True)
    connected.store.carry(rt.store.path)
    brief = publish.preview(connected, run.id, TARGET)
    link = f"https://team.example/o/demo/p/cart/r/{run.lineage[:16]}"
    assert brief.body.count(link) == 1
    for body in (brief.body, saved.body):
        assert all(x in body for x in ("Double charge", "Missing receipt", "cart.py:1", "Show discounts", "Coupon totals",
                                       "Wrong tax", "Real card", "Two", "Three", "3 passed"))
    assert all(x not in brief.body for x in ("<details>", "Stale label", "Retry bills twice", "<img"))
    assert any(i.data.detail == "Retry bills twice" for i in connected.store.current_items(run.id) if i.kind == "finding")
    calls = git_calls(tmp_path)
    publish.publish(connected, brief.id, allow_incomplete=True)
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
    assert publish.publish(rt, saved.id, allow_incomplete=True).number == 7
    published = json.loads((tmp_path / "POST").read_text())["body"]
    assert "<img" not in published and publish.SHOTS not in published and "/blob/" not in published
    assert publish.PICTURES[0] not in published and publish.PICTURES[1] not in published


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
    notes.note(rt, run, dict(changes=[dict(before="Two", after="Three", component="cart"),
                                     dict(before="Brief", after="Long", component="cart")], screens=[
        dict(path=png(tmp_path, "b.png", 1), shows="Cart <before> | one", side="before", of="cart | total", component="cart", marks=[mark]),
        dict(path=png(tmp_path, "a.png", 2), shows="Cart after", side="after", of="cart | total", component="cart", marks=[mark]),
        dict(path=same, shows="List", side="before", of="list", component="cart"),
        dict(path=same, shows="List", side="after", of="list", component="cart"),
        dict(path=png(tmp_path, "c.png", 3), shows="Long", side="before", of="long", component="cart", marks=[dict(mark, change=2, says="word " * 80)]),
        dict(path=png(tmp_path, "d.png", 4), shows="Long", side="after", of="long", component="cart")]))
    saved = publish.preview(rt, run.id, TARGET)
    # One pair drawn, the unchanged one left out, and a long caption wraps outside the image.
    assert saved.body.count(".svg?raw=true") == 2 and saved.body.count(".png?raw=true") == 1
    assert ("word " * 80).strip() in saved.body
    publish.publish(rt, saved.id, allow_incomplete=True)
    blobs = [base64.b64decode(json.loads(body)["content"]) for _, path, body in git_calls(tmp_path) if path == "blobs"]
    svg, = [b for b in blobs if b.startswith(b"<svg") and b"BEFORE" in b]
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
    publish.publish(rt, saved.id, allow_incomplete=True)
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


@pytest.mark.parametrize("blocker", ["Not blocked: I chose to review by hand", {"attempt": "Task", "error": "offline"}])
def test_self_review_cannot_approve_publication(rt, tmp_path, blocker):
    from codecop_core import notes
    run = begin(rt, complete=False)
    notes.note(rt, run, dict(review="Cart", changes=[], second_look_unavailable=blocker))
    saved = publish.preview(rt, run.id, TARGET)
    request = dict(checkout=str(rt.root), preview_id=saved.id)
    assert surface.call("publish_pr", request)[1]
    assert surface.call("publish_pr", request | dict(allow_incomplete=True, number=77))[1]
    assert not (tmp_path / "POST").exists()
    result, failed = surface.call("publish_pr", request | dict(allow_incomplete=True))
    assert not failed, result
    assert json.loads((tmp_path / "POST").read_text())["body"] == saved.body


def test_publication_needs_a_marked_rule_and_inspection_of_current_image(rt, tmp_path):
    from codecop_core import notes
    run = begin(rt)
    image = tmp_path / "cart.webp"
    image.write_bytes(b"RIFF" + bytes(4) + b"WEBPVP8X" + bytes(8) + bytes([15,0,0,7,0,0]))
    shot = dict(path=str(image), shows="cart", component="cart")
    report = Path(rt.store.handout(run.id)["folder"]) / "screen-look.md"
    report.write_text("Points:\n- none")

    def blocked():
        saved = publish.preview(rt, run.id, TARGET)
        with pytest.raises(ValueError):
            publish.publish(rt, saved.id)
        assert not (tmp_path / "POST").exists()

    notes.note(rt, run, dict(changes=[], screens=shot))
    blocked()
    notes.note(rt, run, dict(changes=[], screens=shot | dict(side="before")))
    blocked()
    notes.note(rt, run, dict(changes=dict(before="Two", after="Three", component="cart")))
    shot["marks"] = [dict(box=[0,0,16,8], says="count", where="cart.py:1")]
    notes.note(rt, run, dict(screens=shot))
    blocked()
    shot["marks"] = [dict(box=[0,0,16,8], change="C1")]
    image.write_bytes(image.read_bytes() + b"new")
    notes.note(rt, run, dict(screens=shot, screen_look_file=str(report)))
    blocked()
    report.write_text("Checked new image\nPoints:\n- none")
    notes.note(rt, run, {})
    saved = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, saved.id).number == 7


def test_skipping_the_rules_reviewer_does_not_declare_unchanged_behaviour(rt, tmp_path):
    from codecop_core import notes
    first = begin(rt, complete=False)
    skipped = dict.fromkeys(("missing", "rules", "security", "breaks"), "Checked by author")
    notes.note(rt, first, dict(review="Draft", second_look="Points:\n- none", skipped=skipped))
    head = commit(rt.root, "new total")
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"cart": head}))
    run = begin(rt, complete=False)
    notes.note(rt, run, dict(review="Revised", second_look="Points:\n- none"))
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "POST").exists()
    notes.note(rt, run, dict(changes=dict(before="Two", after="Three", component="cart")))
    ready = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, ready.id).number == 7


def test_a_previous_review_file_cannot_approve_changed_code(rt, tmp_path):
    from codecop_core import notes
    first = begin(rt, complete=False)
    old = Path(rt.store.handout(first.id)["folder"]) / "second-look.md"
    old.write_text("Checked original\nPoints:\n- none")
    notes.note(rt, first, dict(review="Original", changes=[]))
    head = commit(rt.root, "revised cart")
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"cart": head}))
    run = begin(rt, complete=False)
    notes.note(rt, run, dict(review="Revised", changes=[], second_look_file=str(old)))
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError):
        publish.publish(rt, saved.id)
    assert not (tmp_path / "POST").exists()
    current = Path(rt.store.handout(run.id)["folder"]) / "second-look.md"
    current.write_text("Checked revised cart\nPoints:\n- none")
    notes.note(rt, run, dict(second_look_file=str(old)))
    assert notes.reports(rt.store.current_items(run.id))["second_look"] == current.read_text()
    ready = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, ready.id).number == 7


def test_a_finding_answers_only_the_review_point_it_was_recorded_against(rt):
    from codecop_core import notes, sync
    run = begin(rt, complete=False)
    finding = {"title": "Wrong total", "component": "cart", "from": "S1", "state": "pre_existing", "reason": "Fails on main too"}
    notes.note(rt, run, dict(review="Cart", changes=[], second_look="Points:\n- Wrong total", findings=finding))
    review, = (i for i in rt.store.current_items(run.id) if i.kind == "review")
    record = sync.record(rt.store, review, {}, {})["round"]
    assert not record["still_open"] and "Wrong total" in record["said"][0][3]
    notes.note(rt, run, dict(second_look="Points:\n- Missing refund"))
    assert [i.data.title for i in rt.store.current_items(run.id) if i.kind == "finding"] == ["Wrong total"]
    saved = publish.preview(rt, run.id, TARGET)
    with pytest.raises(ValueError):
        publish.publish(rt, saved.id)
    notes.note(rt, run, dict(findings=[dict(finding, title="Missing refund")]))
    ready = publish.preview(rt, run.id, TARGET)
    assert publish.publish(rt, ready.id).number == 7


def test_reviewed_draft_can_be_created_and_updated_in_place(rt, tmp_path):
    run = begin(rt)
    draft = replace(TARGET, draft=True)
    initial = publish.preview(rt, run.id, draft)
    assert not (tmp_path / "POST").exists()
    receipt = publish.publish(rt, initial.id)
    created = json.loads((tmp_path / "POST").read_text())
    assert created["draft"] is True and created["body"] == initial.body
    remote = tmp_path / "remote"
    remote.write_text(json.dumps(json.loads(remote.read_text()) | {"draft": True, "body": initial.body}))
    from codecop_core import notes
    notes.note(rt, run, dict(pitch="An empty cart now shows zero items."))
    update = publish.preview(rt, run.id, replace(draft, number=receipt.number))
    with pytest.raises(ValueError):
        publish.publish(rt, initial.id)
    assert not (tmp_path / "PATCH").exists()
    assert publish.publish(rt, update.id).number == receipt.number
    assert json.loads((tmp_path / "PATCH").read_text()) == {"body": update.body}


@pytest.mark.parametrize("connected,testing", [(False, False), (True, False), (True, True)])
def test_pr_and_status_only_link_to_a_shared_review(rt, monkeypatch, connected, testing):
    from codecop_core import hooks
    address = "https://console.example.test/console"
    monkeypatch.setenv("CODECOP_SERVER", address)
    if connected:
        home.save_destination(rt.store.project, address + "/api/v1/orgs/team/projects/cart/memory")
        rt = home.open(rt.root)
        rt.store.save_sharing(c.Sharing(testing=testing))
    run = begin(rt)
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id)
    status = hooks.shown({"cwd": str(rt.root)})
    for text in (saved.body, status):
        if testing:
            assert address + "/o/team/p/cart/r/" + run.lineage[:16] in text
            assert "codecop view" not in text
        else:
            assert "codecop view" in text and address not in text


@pytest.mark.parametrize("side", ["", "after", "before"])
def test_standalone_marks_reach_the_published_picture(rt, tmp_path, side):
    import base64
    from xml.etree import ElementTree
    from codecop_core import notes
    run = begin(rt)
    path = png(tmp_path, "dialog.png", 1)
    screen = dict(path=path, shows="Feedback dialog", component="cart", marks=[
        dict(box=[0, 0, 100, 40], change=1, says="Optional <feedback> & notes"),
        dict(box=[520, 360, 80, 40], change=2),
        dict(box=[200, 200, 80, 40], finding=1, says="Ignore this old problem")])
    if side:
        screen.update(side=side, of="Dialog")
    notes.note(rt, run, dict(changes=[dict(before="None", after="Feedback", component="cart"),
                                      dict(before="Closed", after="Confirm to move", component="cart")],
                             findings=dict(title="Old problem", state="pre_existing", reason="Present in base",
                                           where="cart.py:1", component="cart", impact="wrong_result"),
                             screens=[screen, dict(path=png(tmp_path, "plain.png", 2), shows="Unmarked", component="cart")]))
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id, allow_incomplete=True)
    body = json.loads((tmp_path / "POST").read_text())["body"]
    pictures = body.split(publish.PICTURES[0])[1].split(publish.PICTURES[1])[0]
    assert pictures.index(".svg?raw=true") < pictures.index(".png?raw=true")
    assert "Optional &lt;feedback&gt; &amp; notes" in pictures
    assert ("Closed" if side == "before" else "Confirm to move") in pictures
    assert "Ignore this old problem" not in pictures and "marked elements" not in body
    blobs = [base64.b64decode(json.loads(data)["content"]) for _, key, data in git_calls(tmp_path) if key == "blobs"]
    svg, = [ElementTree.fromstring(b) for b in blobs if b.startswith(b"<svg")]
    assert [t.text for t in svg.findall(".//{*}text")] == ["1", "2"]
    assert base64.b64decode(svg.find(".//{*}image").get("href").split(",")[1]) == Path(path).read_bytes()


def test_nearby_marks_keep_separate_numbers(rt, tmp_path):
    import base64
    from xml.etree import ElementTree
    from codecop_core import notes
    run = begin(rt)
    notes.note(rt, run, dict(changes=dict(before="None", after="Actions", component="cart"),
                             screens=dict(path=png(tmp_path, "cart.png", 1), component="cart", shows="Cart",
                                          marks=[dict(change=1, box=[40, 40, 8, 8], says="Save"),
                                                 dict(change=1, box=[42, 42, 8, 8], says="Cancel")])))
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id, allow_incomplete=True)
    svg, = [ElementTree.fromstring(base64.b64decode(json.loads(data)["content"]))
            for _, key, data in git_calls(tmp_path) if key == "blobs"]
    a, b = svg.findall(".//{*}circle")
    assert sum((float(a.get(k)) - float(b.get(k)))**2 for k in ("cx", "cy")) >= (float(a.get("r")) + float(b.get("r")))**2


@pytest.mark.parametrize("shared", [False, True])
def test_dismissals_in_published_pr(rt, tmp_path, shared):
    from codecop_core import notes
    if shared:
        home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
        rt = home.open(rt.root)
    run = begin(rt, complete=False)
    folder = Path(rt.store.handout(run.id)["folder"])
    (folder / "proofs/escape.log").write_text("private assertion output")
    (folder / "security.md").write_text("Points:\n- Private check | Verify: try another account")
    finding = {"component": "Dialog", "state": "mistake", "detail": "private browser trace",
               "reason": "After exit, Edit | Save still worked </details>", "proof": "proofs/escape.log"}
    notes.note(rt, run, dict(review="Tested dialog", changes=[],
        second_look="Points:\n- Raw concern | Verify: press Escape\n- Panel | Verify: click Edit\n- Minor suggestion\n- Access | Verify: test permissions\n- Retry | Verify: repeat\n- Save | Verify: reopen",
        findings=[finding | {"from": "S1 S2", "title": "Escape closes the panel"},
                  finding | {"from": "S3", "title": "Rename button"},
                  finding | {"from": "S5 A1", "title": "Private retry", "impact": "wrong_result"},
                  finding | {"from": "S6", "title": "See escape.log", "reason": None},
                  finding | {"from": "S4", "title": "Restricted route", "impact": "security"}]))
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id)
    body = json.loads((tmp_path / "POST").read_text())["body"]
    assert body.count("<details>") == body.count("</details>") == 1
    table = body.split("</summary>")[1].split("</details>")[0]
    assert table.count("Escape closes the panel") == 1 and "Edit &#124; Save" in table
    assert len(table.strip().split("\n\n")[0].splitlines()) == 4  # headings and two public rows
    assert all(x not in body for x in ("private", "escape.log", "Rename button", "Restricted route", "Private retry", "Raw concern"))
    assert (f"https://team.example/o/demo/p/cart/r/{run.lineage[:16]}#findings" in table) == shared


def test_unproven_or_replaced_dismissal_is_not_published(rt, tmp_path):
    from codecop_core import notes
    run = begin(rt, complete=False)
    finding = {"component": "Dialog", "state": "mistake", "from": "S1", "title": "Escape closes panel",
               "detail": "Panel stayed open", "reason": "Edit remained interactive"}
    with pytest.raises(notes.Owed):
        notes.note(rt, run, dict(review="Dialog", changes=[], second_look="Points:\n- Escape | Verify: click Edit",
                                 findings=[finding]))
    assert "<details>" not in publish.preview(rt, run.id, TARGET).body
    notes.note(rt, run, dict(findings=[finding | {"proof": png(tmp_path, "panel.png", 1), "reason": "See panel.png"}]))
    body = publish.preview(rt, run.id, TARGET).body
    assert "Escape closes panel" in body and "panel.png" not in body
    with pytest.raises(notes.Owed):
        notes.note(rt, run, dict(second_look="Points:\n- Save | Verify: reload"))
    assert "<details>" not in publish.preview(rt, run.id, TARGET).body


def test_a_failed_suite_is_shown_beside_one_that_passed_after_it(rt):
    from codecop_core import notes
    run = begin(rt)
    def step(what, passed, failed=0):
        return dict(kind="tests", seconds=30, outcome="done", what=what, passed=passed, failed=failed, error="cart fails" if failed else "")
    notes.note(rt, run, dict(steps=[step("browser", 696, 1), step("unit", 1256)]))
    line = next(x for x in publish.preview(rt, run.id, TARGET).body.splitlines() if x.startswith("**Tests:**"))
    assert "1256 passed" in line and "696 passed, 1 failed" in line
    # The same suite run again and passing clears its failure.
    notes.note(rt, run, dict(steps=[step("browser", 696, 1), step("unit", 1256), step("browser", 697)]))
    line = next(x for x in publish.preview(rt, run.id, TARGET).body.splitlines() if x.startswith("**Tests:**"))
    assert "failed" not in line


def workflow(rt, tmp_path, run):
    from codecop_core import notes
    changes = [dict(before="No feedback", after=rule, component="Feedback") for rule in ("Ask", "Read", "Edit", "Delete")]
    screens = [dict(path=png(tmp_path, f"screen{n}.png", n), component="Feedback", shows=label,
                    marks=[dict(change=rule, box=[10, 10, 20, 20])])
               for n, (rule, label) in enumerate([(1, "Dialog"), (4, "Delete"), (1, "Dialog dark"),
                                                  (3, "Edit"), (2, "Saved feedback")])]
    # The second picture also covers the first rule. Its new information is rule four.
    screens[1]["marks"].append(dict(change=1, box=[2, 2, 5, 5]))
    notes.note(rt, run, dict(changes=changes, screens=screens))
    return Path(rt.store.handout(run.id)["folder"])


def test_pr_uses_representative_screens_but_keeps_all_evidence(rt, tmp_path):
    run = begin(rt)
    workflow(rt, tmp_path, run)
    body = publish.preview(rt, run.id, TARGET).body
    assert body.count("<img") == 3
    assert body.index('alt="Dialog"') < body.index('alt="Saved feedback"') < body.index('alt="Edit"')
    assert "Dialog dark" not in body and 'alt="Delete"' not in body
    assert len(publish.round_records(rt, run, share=True)[1]) == 5


@pytest.mark.parametrize("connected", [False, True])
def test_reviewed_demo_published_from_saved_bytes(rt, tmp_path, connected, monkeypatch):
    import shutil
    import base64
    from test_recording import WEBM
    from codecop_core import notes
    if not shutil.which("ffmpeg"):
        pytest.skip("conversion needs FFmpeg")
    if connected:
        home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
        rt = home.open(rt.root)
    run = begin(rt)
    folder = workflow(rt, tmp_path, run)
    source = folder / "proofs/flow.webm"
    source.write_bytes(WEBM)
    demo = dict(path="proofs/flow.webm", shows="Ask & save", reviewed=True)
    from codecop_core.__main__ import main
    cli = ["note", "--checkout", str(rt.root), "--demo"]
    main(cli + [json.dumps(demo)])
    source.unlink()
    saved = publish.preview(rt, run.id, TARGET)
    assert saved.body.count(".gif?raw=true") == 1 and "Ask &amp; save" in saved.body
    assert saved.body.count(".svg?raw=true") == (0 if connected else 2)
    assert all(b.mime != "image/gif" for b in saved.uploads)
    assert "flow.webm" not in saved.body
    publish.publish(rt, saved.id, allow_incomplete=True)
    sent = [base64.b64decode(json.loads(d)["content"]) for _, path, d in git_calls(tmp_path) if path == "blobs"]
    assert sum(b.startswith(b"GIF89a") for b in sent) == 1 and WEBM not in sent
    assert len(sent) == (1 if connected else 3)
    assert ".gif?raw=true" in json.loads((tmp_path / "POST").read_text())["body"]
    from unittest.mock import Mock
    with monkeypatch.context() as ctx:
        record = Mock(wraps=surface.call)
        ctx.setattr(surface, "call", record)
        main(cli + ["[]"])
        assert record.call_args.args[1]["demo"] == []
    assert ".gif" not in publish.preview(rt, run.id, TARGET).body
    source.write_bytes(WEBM)
    notes.note(rt, run, dict(demo=demo))
    assert ".gif?raw=true" in publish.preview(rt, run.id, TARGET).body
    notes.note(rt, run, dict(demo=demo | {"reviewed": False}))
    assert ".gif" not in publish.preview(rt, run.id, TARGET).body


def test_optional_demo_skips_unreviewed_stale_outside_or_unusable_video(rt, tmp_path, monkeypatch):
    from codecop_core import notes
    from test_recording import WEBM
    run = begin(rt)
    folder = workflow(rt, tmp_path, run)
    source = folder / "proofs/flow.webm"
    source.write_bytes(WEBM)
    demo = dict(path="proofs/flow.webm", shows="Rejection", reviewed=True)
    for bad in [demo | {"reviewed": False}, demo | {"path": str(source)}, demo | {"path": "proofs/../flow.webm"}]:
        notes.note(rt, run, dict(demo=bad))
        assert ".gif" not in publish.preview(rt, run.id, TARGET).body
    os.utime(source, (1, 1))
    notes.note(rt, run, dict(demo=demo))
    assert ".gif" not in publish.preview(rt, run.id, TARGET).body
    source.write_bytes(WEBM)
    with monkeypatch.context() as ctx:
        ctx.setenv("PATH", str(tmp_path))
        notes.note(rt, run, dict(demo=demo))
    saved = publish.preview(rt, run.id, TARGET)
    assert ".gif" not in saved.body and saved.body.count(".svg?raw=true") == 3

def test_distinct_rules_can_highlight_different_areas_of_one_screen(rt, tmp_path):
    from codecop_core import notes
    run = begin(rt)
    image = png(tmp_path, "feedback.png", 1)
    changes = [dict(before="No feedback", after=a, component="Feedback") for a in ("Ask", "Edit")]
    screens = [dict(path=image, component="Feedback", shows=rule["after"],
                    marks=[dict(change=n, box=[n * 5, 2, 4, 4])]) for n, rule in enumerate(changes, 1)]
    notes.note(rt, run, dict(changes=changes, screens=screens))
    assert publish.preview(rt, run.id, TARGET).body.count(".svg?raw=true") == 2


def test_browser_gif_without_external_encoder(rt, tmp_path, monkeypatch):
    import base64
    from codecop_core import notes
    # gifenc 1.0.3, two 1x1 frames with a 200 ms delay each.
    data = base64.b64decode("R0lGODlhAQABAPAAAP8AAAAA/yH/C05FVFNDQVBFMi4wAwEAAAAh+QQAFAAAACwAAAAAAQABAAAIBAABBAQA"
                            "IfkEABQAAAAsAAAAAAEAAQCA/wAAAAD/CAQAAwQEADs=")
    run = begin(rt)
    folder = workflow(rt, tmp_path, run)
    source = folder / "proofs/flow.gif"
    demo = dict(path="proofs/flow.gif", reviewed=True, shows="Feedback")
    (folder / "flow.gif").write_bytes(data)
    source.symlink_to(folder / "flow.gif")
    for path in ("proofs/flow.gif", "proofs/../flow.gif"):
        notes.note(rt, run, dict(demo=demo | {"path": path}))
        assert ".gif?raw=true" not in publish.preview(rt, run.id, TARGET).body
    source.unlink()
    source.write_bytes(data)
    with monkeypatch.context() as ctx:
        ctx.setenv("PATH", str(tmp_path))
        notes.note(rt, run, dict(demo=demo))
    saved = publish.preview(rt, run.id, TARGET)
    assert saved.body.count(".gif?raw=true") == 1
    source.unlink()
    publish.publish(rt, saved.id, allow_incomplete=True)
    assert data in [base64.b64decode(json.loads(d)["content"]) for _, key, d in git_calls(tmp_path) if key == "blobs"]
    for bad in (data[:-1], data + b"extra", data[:data.rindex(b"\x21\xf9")] + b";",
                data.replace(b"\x14\x00", b"\xe8\x03"), data[:6] + b"\xff\xff" + data[8:]):
        source.write_bytes(bad)
        notes.note(rt, run, dict(demo=demo))
        assert ".gif?raw=true" not in publish.preview(rt, run.id, TARGET).body
