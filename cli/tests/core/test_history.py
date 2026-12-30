"""Lessons from a repository's past pull requests: the read (a stand-in for gh), the offer, the checks, and how the
lessons live beside a round's own."""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from codecop_core import home, surface

FAKE = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
assert sys.argv[1:3] == ["api", "graphql"] and not any("mutation" in a for a in sys.argv)
print((Path(os.environ["CODECOP_CORE_HOME"]) / "page.json").read_text())
'''


def pr(number, files, author="User", reviews=(), when=None):
    when = when or (datetime.now(timezone.utc) - timedelta(days=number)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"number": number, "title": f"Change {number}", "body": f"Body {number}", "createdAt": when, "mergedAt": when,
            "author": {"__typename": author}, "files": {"nodes": [{"path": p} for p in files]},
            "closingIssuesReferences": {"nodes": []},
            "reviews": {"nodes": [{"state": s, "body": b, "author": {"__typename": a}} for s, b, a in reviews]},
            "reviewThreads": {"nodes": []}, "comments": {"nodes": []}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("CODECOP_CORE_HOME", str(state))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    (tmp_path / "gh").write_text(FAKE)
    (tmp_path / "gh").chmod(0o700)
    nodes = [pr(1, ["app/export.py", "app/importer.py"], reviews=[("CHANGES_REQUESTED", "export drops the name", "User"),
                                                                  ("COMMENTED", "BOTWORD looks fine", "Bot")]),
             pr(2, ["app/export.py"], reviews=[("COMMENTED", "same field lost again", "User")]),
             pr(3, ["app/importer.py"], reviews=[("APPROVED", "ok after the fix", "User")]),
             pr(4, ["app/export.py"], author="Bot")]
    nodes += [pr(n, [f"docs/page{n}.md"]) for n in range(5, 45)]
    (state / "page.json").write_text(json.dumps({"data": {"repository": {"pullRequests": {
        "pageInfo": {"hasNextPage": False, "endCursor": "x"}, "nodes": nodes}}}}))
    root = tmp_path / "web"
    (root / "app").mkdir(parents=True)
    (root / "docs").mkdir()

    def git(*args):
        subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)
    git("init", "-b", "main")
    git("remote", "add", "origin", "https://github.com/shop/web.git")
    (root / "app/export.py").write_text("def export(feed):\n    return feed.name\n")
    (root / "docs/page5.md").write_text("Docs\n")
    (root / "app/importer.py").write_text("def read(feed):\n    return feed\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "base")
    git("checkout", "-b", "topic")
    (root / "app/export.py").write_text("def export(feed):\n    return feed.title\n")
    return root


def call(root, name, **args):
    return surface.call(name, {"checkout": str(root), **args})


def lesson(globs=("app/export.py",), seen=(1, 2), **more):
    return {"globs": list(globs), "say": "An export change keeps every field an import reads back.", "source": "history",
            "ask": "Does a round-trip test pass?", "example": "app/export.py:1", "seen": list(seen), **more}


def folder(root):
    rt = home.open(root)
    return Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"]), rt


def test_the_read_leaves_out_bots_keeps_file_lists_and_stays_private(repo):
    call(repo, "review", base="main")
    reply, failed = call(repo, "context", goal="history:200")
    assert not failed and "history.md holds 43 merged pull requests (3 with review text)" in reply and "history-brief.md" in reply
    where, rt = folder(repo)
    text = (where / "history.md").read_text()
    assert "## #1 Change 1" in text and "files: app/export.py, app/importer.py" in text and "export drops the name" in text
    assert "#4 " not in text and "BOTWORD" not in text  # a bot's change and a bot's review, by the API's author type
    assert str(where / "history.md") in (where / "history-brief.md").read_text()
    # The reviewers' words stay on this machine: never a proof file.
    call(repo, "note", review="Draft", findings={"title": "Export drops a field", "proof": "history.md"})
    assert not [b for i in rt.store.current_items(rt.store.for_checkout(repo, "topic").id) if i.kind == "finding" for b in i.data.blobs]


def test_a_long_history_is_cut_newest_first_and_the_checks_read_only_what_was_kept(repo, monkeypatch):
    from codecop_core import history
    monkeypatch.setattr(history, "CAP", 1500)
    call(repo, "review", base="main")
    reply, failed = call(repo, "context", goal="history:200")
    where, rt = folder(repo)
    text = (where / "history.md").read_text()
    kept = json.loads(history._file(rt.store.project, "history").read_text())
    assert not failed and len(text) < 2000 and f"holds {len(kept)} merged pull requests" in reply, reply
    assert "## #1 " in text and f"## #{max(map(int, kept)) + 1} " not in text and "#44" not in kept  # the newest kept
    reply, failed = call(repo, "note", learnings=[lesson(seen=[1, 44])])
    assert failed and "#44 not in the history read" in reply


def test_too_little_history_starts_no_agent(repo):
    state = Path(os.environ["CODECOP_CORE_HOME"])
    page = json.loads((state / "page.json").read_text())
    page["data"]["repository"]["pullRequests"]["nodes"] = page["data"]["repository"]["pullRequests"]["nodes"][:6]
    (state / "page.json").write_text(json.dumps(page))
    call(repo, "review", base="main")
    reply, failed = call(repo, "context", goal="history:200")
    assert "Too little history" in reply and "Start no agent" in reply and not (folder(repo)[0] / "history.md").exists()


@pytest.mark.parametrize("sent,fix", [
    (lesson(seen=[1]), "add the other change"),
    (lesson(seen=[1, 99]), "#99 not in the history read: cite only pull requests from history.md"),
    (lesson(seen=[1, 3]), "#3 touched none of the lesson's files: take globs from the files"),
    (lesson(globs=["app/*.py", "docs/*.md"], seen=[1, 2]), "asked on 43 of the 43 past pull requests read (at most one in eight): narrow the files or add a regex"),
    (lesson(seen=["#1", "#2"]), "seen is a list of pull request numbers"),
])
def test_a_history_lesson_is_refused_with_its_fix(repo, sent, fix):
    call(repo, "review", base="main")
    call(repo, "context", goal="history:200")
    reply, failed = call(repo, "note", learnings=[sent])
    assert failed and fix in reply and "replaces the last list of lessons from history" in reply, reply


def test_history_lessons_and_a_rounds_own_do_not_replace_each_other_and_wait_for_no_round(repo):
    call(repo, "review", base="main")
    call(repo, "context", goal="history:200")
    _, rt = folder(repo)

    def says():
        return sorted(i.data.say for i in rt.store.current_items(rt.store.for_checkout(repo, "topic").id) if i.kind == "learning")
    reply, failed = call(repo, "note", learnings=[lesson()])
    assert not failed and "learnt these lessons from this repository's history" in reply and "#1 #2" in reply and "withdraw" in reply, reply
    assert "preview_pr" not in reply  # a note of history lessons alone owes the round nothing
    own = {"globs": ["app/export.py"], "say": "Exports name their fields.", "source": "review", "example": "app/export.py:2"}
    call(repo, "note", review="Draft", learnings=[own])
    assert says() == ["An export change keeps every field an import reads back.", "Exports name their fields."]
    (repo / "app/export.py").write_text("def export(feed):\n    return feed.title or feed.name\n")  # the code moved on
    importer = lesson(globs=["app/importer.py"], seen=[1, 3], say="An import reads back every field an export writes.",
                      example="app/importer.py:1")
    reply, failed = call(repo, "note", learnings=[importer])
    assert "#1 #3" in reply, reply
    assert says() == ["An import reads back every field an export writes.", "Exports name their fields."]
    before = says()
    call(repo, "note", review="Updated", learnings=[own | {"say": "Keep the export title.", "example": "app/export.py:1"}])
    assert says() == before  # a mixed note still waits for the next review to replace the round's lessons


def test_the_offer_comes_once_per_repository(repo):
    from test_review_loop import call as must
    rt = home.open(repo)
    must(rt, "review", base="main")
    where, _ = folder(repo)
    (where / "review.md").write_text("Draft")
    must(rt, "note", review="Draft", second_look="Points:\n- none\n", findings=[])
    first, second = (must(rt, "preview_pr", base="main", title="Export") for _ in range(2))
    assert "history:200" in first and "history:200" not in second


def published_branch(tmp_path, monkeypatch):
    """A connected checkout (test_publish's fake GitHub) whose branch cart was reviewed, previewed and published as #7,
    and a history read of 40 changes in which #1, #2 and #3 touched cart.py."""
    from test_publish import TARGET, begin, setup
    from codecop_core import history, publish
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    rt = home.open(setup(tmp_path))
    home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
    rt = home.open(rt.root)
    home.save_text(history._file(rt.store.project, "history"),
                   json.dumps({str(n): ["cart.py"] if n <= 3 else [f"docs/{n}.md"] for n in range(1, 41)}))
    run = begin(rt)
    saved = publish.preview(rt, run.id, TARGET)
    return rt, run, saved


HISTORY = [lesson(globs=["cart.py"], seen=[1, 2], example="cart.py:1"),
           lesson(globs=["cart.py"], seen=[1, 3], example="cart.py:1", say="A cart change keeps the saved carts readable.")]


def test_history_lessons_stored_after_the_pull_request_go_with_the_next_one(tmp_path, monkeypatch):
    """The usual path: the offer comes with the preview, the lessons after the publish. They are asked on the next
    branch in this checkout and go with its pull request: proposed with it, sent with it, in force when it merges."""
    from test_publish import git
    from codecop_core import contracts as c, notes, publish, sync
    from codecop_core.review import review
    rt, run, saved = published_branch(tmp_path, monkeypatch)
    publish.publish(rt, saved.id)
    notes.note(rt, run, {"learnings": HISTORY})
    lessons = {i.id for i in rt.store.current_items(run.id) if i.kind == "learning"}
    assert len(lessons) == 2
    git(rt.root, "checkout", "-qb", "basket")
    (rt.root / "cart.py").write_text("after\nbasket\n")
    git(rt.root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qam", "basket")
    remote = json.loads((tmp_path / "remote").read_text())
    (tmp_path / "remote").write_text(json.dumps(remote | {"basket": git(rt.root, "rev-parse", "HEAD"), "head": "basket"}))
    second = rt.store.begin(scope_of(rt))
    assert "(from this repository's history: #1 #2)" in review(rt, second)  # (a) asked on the next branch
    notes.note(rt, second, dict(review="Basket", changes=[], second_look="Points:\n- none"))
    shown = publish.preview(rt, second.id, c.Target("shop/web", "main", "basket", "Basket", False))
    assert lessons <= set(shown.item_ids)
    publish.publish(rt, shown.id)
    assert {k: p for k, p, _ in rt.store.publications() if k in lessons} == dict.fromkeys(lessons, shown.id)
    assert {i.lifecycle for i in rt.store.current_items(run.id) if i.id in lessons} == {"proposed"}
    sent = {r["item"]["id"]: r for r in sync._batch(rt)[0]["rows"]}
    assert lessons <= sent.keys() and {sent[k]["pr"] for k in lessons} == {7}
    publish.merged(rt, 7)
    assert {i.lifecycle for i in rt.store.current_items(run.id) if i.id in lessons} == {"active"}


def scope_of(rt):
    from codecop_core import scope
    return scope.snapshot(rt.root, "main", "committed", destination=rt.store.destination)


def test_history_lessons_before_the_publish_need_a_new_preview(tmp_path, monkeypatch):
    """Lessons stored between the preview and the publish change the round: the shown preview is refused, and the new
    one carries them with this pull request."""
    from codecop_core import notes, publish
    rt, run, saved = published_branch(tmp_path, monkeypatch)
    notes.note(rt, run, {"learnings": HISTORY})
    with pytest.raises(ValueError, match="Preview again"):
        publish.publish(rt, saved.id)
    again = publish.preview(rt, run.id, saved.target)
    publish.publish(rt, again.id)
    assert {i.lifecycle for i in rt.store.current_items(run.id) if i.kind == "learning"} == {"proposed"}
