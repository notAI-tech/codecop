import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from codecop_core import publish
from codecop_core.context import context
from codecop_core.contracts import (Report, Fact, Inventory, Learning,
                                    Match, Ref, Scope, Site, make_item)
from codecop_core.home import open as runtime
from test_review_loop import call, loop, start  # noqa: F401
from test_value import commit, git, published


@pytest.fixture
def memory(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    rt = runtime(tmp_path)
    store = rt.store
    scope = Scope(store.project, "local", "repo", str(tmp_path), "42", "a", "a", "b", "working", "tree")
    run = store.begin(scope)
    op = store.operation("cart.remove", ("orders",))
    refs = (Ref("app.py", 1, "abc"),)
    site = Site("database", op.id, refs, ("write",))
    store.save_inventory(run.id, Inventory((site,)))

    def row(data, at="today"):
        return make_item(run, op.id, refs, "author", at, data)

    learn = row(Learning(("*.py",), "check deletion", "app.py:1", "review", ask="undo?"))
    store.save(run.id, {"review": [learn,
                                   row(Fact("orders", "rows", "50", "developer", "then"), "1"),
                                   row(Fact("orders", "rows", "90", "developer", "now"), "2")]})
    store.receive([row(Report("findings", "orders reader"))], "billing")
    calls = []

    def match(rt, scope, learned):
        return [Match(learn.id, refs)] if learned and scope.files else []

    def comments(rt, number):
        calls.append(number)
        return ["Check undo", "password=demovalue"]

    monkeypatch.setitem(sys.modules, "codecop_core.learning", SimpleNamespace(match=match))
    monkeypatch.setitem(sys.modules, "codecop_core.publish", SimpleNamespace(read_comments=comments))
    return rt, scope, calls


def test_history(memory):
    rt, scope, calls = memory
    result = context(rt, scope, "undo")
    assert {i.kind for i in result.items} == {"learning", "fact"}  # a teammate's findings note is not a review
    assert [i.data.value for i in result.items if i.kind == "fact"] == ["90"]
    assert len(rt.store.visible(scope, kind="fact")) == 2  # both remain available to older answers
    assert result.sites and result.next == "Call review after the first working change." and result.operations
    assert not calls
    assert not context(rt, scope, "unrelated").items
    other = replace(scope, checkout="other")
    assert not context(rt, other, "undo").items


def test_paths_and_helpers(memory):
    from codecop_core.contracts import File

    rt, scope, calls = memory
    scope = replace(scope, files=(File("app.py", "abc"),))
    assert context(rt, scope, "app.py").sites
    assert context(rt, scope, "").items
    for name in ("table", "setting", "queue", "route"):
        result = context(rt, scope, name + ":orders")
        assert result.sites and any(i.origin == "billing" for i in result.items)
        assert any("cannot" in s for s in result.gaps)
    assert not context(rt, scope, "table:unrelated").items
    regex = context(rt, scope, "regex:[invalid")
    assert "Unicode" in regex.helpers[1] and regex.next.startswith("Run")
    assert not calls
    refreshed = context(rt, scope, "", refresh_pr=42)
    assert calls == [42] and refreshed.items
    assert "Check undo" in refreshed.to_json() and "demo" not in refreshed.to_json()


def test_reviewing_agent_gets_only_gaps_that_apply(memory):
    from codecop_core.contracts import File, digest
    rt, scope, _ = memory
    run = rt.store.current(digest(scope.identity))
    site = Site("database", rt.store.operation("cart.remove").id, (Ref("app.py", 1, "abc"),), ("write",))
    rt.store.save_inventory(run.id, Inventory((site,), ("tests/test_app.py: test, generated or lock file",
                                                         "no query patterns for .html files")))
    assert not any("skip" in g or "scanned" in g for g in context(rt, scope, "undo").gaps)
    named = replace(scope, files=(File("tests/test_app.py", "abc"),))
    assert "Not scanned: tests/test_app.py: test, generated or lock file." in context(rt, named, "tests/test_app.py").gaps
    rt.store.issue(run.id, {"ids": {}, "folder": "/elsewhere"}, "stamp")
    assert context(rt, scope, "undo").next == ""


def test_slow_and_blocked_commands_of_earlier_reviews(loop):
    """Set-up the next session should know: on every branch of the project, newest first, once per command."""
    rt, root = loop
    start(rt)
    call(rt, "note", steps=[{"kind": "tests", "seconds": 640, "what": "make check", "passed": 37, "failed": 0},
                            {"kind": "build", "seconds": 71, "what": "make lint", "outcome": "blocked",
                             "blocked_by": "out_of_memory", "error": "the worker ran out of memory"},
                            {"kind": "tests", "seconds": 40, "what": "pytest -q tests/test_cart.py"}])
    subprocess.run(["git", "-C", root, "checkout", "-qb", "other"], check=True)
    lines = call(rt, "context", goal="cart").splitlines()
    head = lines.index("Earlier on this project (steps of earlier reviews):")
    slow, blocked = lines[head + 1:head + 3]  # the slow one first, then the one that did not finish, with its reason
    assert "make check" in slow and "640" in slow
    assert "make lint" in blocked and "out_of_memory" in blocked and "the worker ran out of memory" in blocked
    assert "pytest" not in "\n".join(lines)


def test_context_prints_one_plain_line_per_record(loop):
    """A teammate's notes arrive as JSON texts; context names a past review by its heading and never prints the JSON."""
    import json
    from codecop_core.contracts import Run
    rt, root = loop
    sc = Scope(rt.store.project, "local", "repo", "elsewhere", "other", "a", "a", "b", "working", "tree")
    run, op = Run("teammate", "teammate", sc), rt.store.operation("review").id
    lesson = make_item(run, op, (), "agent", "1", Learning(("*.png",), "Compare the before and after screens", "x",
                                                           "review", ask="Do the screens match?"), "active")
    rt.store.receive([make_item(run, op, (), "agent", "2", Report("screens", json.dumps([{"path": "before.png"}]))),
                      make_item(run, op, (), "agent", "3", Report("review", json.dumps("# Review: Paging of the tools list\n\nBody."))),
                      lesson], "teammate")
    text = call(rt, "context", goal="review the screens")
    assert '[{"' not in text and "before.png" not in text and "Body." not in text
    assert "Paging of the tools list" in text and lesson.id in text


def test_the_next_change_sees_the_parts_the_last_one_named(loop):
    """After a merged change, the next one's context names each earlier change by its part, and its review offers the
    same parts to reuse."""
    rt, root = loop
    start(rt)
    call(rt, "note", changes={"before": "Ten widgets per page", "after": "Five widgets per page", "component": "Widget list"})
    for args in (("add", "-A"), ("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "merged")):
        subprocess.run(["git", "-C", root, *args], check=True)
    text = call(rt, "context", goal="widgets per page")
    assert "Earlier change (widget list) — Five widgets per page" in text and "(review)" not in text
    (root / "example.py").write_text('db.execute("SELECT id FROM widgets LIMIT 5")\n')
    assert "widget list" in call(rt, "review", base="HEAD")  # offered for reuse


def test_a_problem_already_in_the_code_is_known_to_the_next_change(loop):
    """A problem one review recorded as already in the code shows in the next change's context while it stands, beside the
    earlier changes and not cut with them; one a later review fixed does not."""
    rt, root = loop
    start(rt)
    old = {"component": "Export", "where": "example.py:1", "state": "pre_existing", "impact": "wrong_result"}
    call(rt, "note", findings=[old | {"title": "Export drops the last widget"}, old | {"title": "Login ignores letter case"}],
         changes=[{"before": f"Widget rule {n} off", "after": f"Widget rule {n} on", "component": "Widgets"} for n in range(20)])
    for args in (("add", "-A"), ("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "merged"),
                 ("checkout", "-qb", "next")):
        subprocess.run(["git", "-C", root, *args], check=True)
    (root / "example.py").write_text("x = 2\n")
    call(rt, "review", base="HEAD")
    call(rt, "note", findings=old | {"title": "Login ignores letter case", "state": "fixed", "existing": True})
    text = call(rt, "context", goal="export drops the last widget, login letter case")
    assert "Known problem, already in the code (export) — Export drops the last widget · example.py:1" in text
    assert "Login ignores letter case" not in text and text.count("Widget rule") == 16  # the cut left the problem in


@pytest.fixture
def published_open(loop, monkeypatch):
    rt, root = loop
    monkeypatch.setattr(publish, "refresh", lambda *args: None)
    (root / "example.py").write_text("x = 1\n")
    commit(root)
    call(rt, "review", base="HEAD~1")
    problem = {"component": "billing", "title": "Totals omit refunds", "where": "example.py:1", "impact": "wrong_result"}
    others = [dict(problem, title=f"Export totals for example {n}", where="export.py:1", state="pre_existing")
              for n in range(10)]
    call(rt, "note", findings=[problem, *others])
    run = rt.store.for_checkout(root, "topic")
    finding = next(i for i in rt.store.current_items(run.id) if i.kind == "finding" and i.data.state == "open")
    published(rt, 9)
    git(root, "checkout", "-qb", "next", "HEAD~1")
    return rt, finding


def test_unmerged_problem_stays_off_other_branches(published_open):
    from codecop_core.scope import snapshot

    rt, finding = published_open
    (rt.root / "example.py").write_text("x = 2\n")
    scope = snapshot(rt.root, "HEAD", "working")
    assert finding.id not in {i.id for i in context(rt, scope, "refunds").items}


@pytest.fixture
def earlier_open(published_open):
    rt, finding = published_open
    git(rt.root, "merge", "--squash", "topic")
    git(rt.root, "commit", "-qm", "squash")
    rt.store.save_pull(9, state="merged")
    publish.merged(rt, 9)
    return rt, finding


def test_open_problem_in_context(earlier_open):
    from codecop_core.scope import snapshot

    rt, finding = earlier_open
    scope = snapshot(rt.root, "HEAD", "working")
    assert finding.id in {i.id for i in context(rt, scope, "export totals example.py").items}
    assert finding.id in {i.id for i in context(rt, scope, "refunds").items}
    (rt.root / "example.py").write_text("x = 2\n")
    scope = snapshot(rt.root, "HEAD", "working")
    assert finding.id in {i.id for i in context(rt, scope, "export").items}
