"""The search tool and the prompt hook's code: what a real run would not show until it hurts."""
import fcntl
import sqlite3
import subprocess
import time

import pytest

from codecop_core import surface

LANGUAGES = {  # one small file per grammar wheel: the outline must name its function or class
    "a.py": "class Greeter:\n    def greet(self):\n        return 1\n",
    "a.js": "function greet() {\n  return 1;\n}\n",
    "a.ts": "class Greeter {\n  greet(): number {\n    return 1;\n  }\n}\n",
    "a.tsx": "function greet() {\n  return <div />;\n}\n",
    "a.go": "package a\n\nfunc greet() int {\n\treturn 1\n}\n",
    "a.php": "<?php\nfunction greet() {\n    return 1;\n}\n",
    "A.java": "class Greeter {\n  int greet() {\n    return 1;\n  }\n}\n",
    "a.rb": "class Greeter\n  def greet\n    1\n  end\nend\n",
    "a.rs": "fn greet() -> i32 {\n    1\n}\n",
    "a.cs": "class Greeter {\n  int Greet() {\n    return 1;\n  }\n}\n",
    "a.c": "int greet(void) {\n  return 1;\n}\n",
    "a.cpp": "class Greeter {\n  int greet() { return 1; }\n};\n",
    "a.scala": "object Greeter {\n  def greet(): Int = 1\n}\n",
    "a.swift": "class Greeter {\n  func greet() -> Int {\n    return 1\n  }\n}\n",
}


def checkout(path, files):
    path.mkdir()
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    return checkout(tmp_path / "web", LANGUAGES | {
        "app/orders.py": "def total(order):\n    return order.sum\n\n\ndef invoice(order):\n    x = total(order)\n    return x\n",
        "app/Orders.kt": "fun total(order: Order) = order.sum\n",
        "app/many.py": "".join(f"value_{n} = 1  # many\n" for n in range(200))})


def find(root, query, kind=None):
    reply, failed = surface.call("search", {"checkout": str(root), "query": query} | ({"kind": kind} if kind else {}))
    assert not failed, reply
    return reply


@pytest.mark.parametrize("name", sorted(LANGUAGES))
def test_each_grammar_loads_and_outlines_its_language(repo, name):
    reply = find(repo, name, "outline")
    assert "no grammar" not in reply and ("greet" in reply.lower() or "Greeter" in reply), reply


def test_a_hit_sits_under_its_function_with_definition_and_reference_marks(repo):
    reply = find(repo, "total", "lines")
    assert "1-2 def total(order):  [definition]" in reply
    assert "5-7 def invoice(order):\n    6: x = total(order)  [reference by name]" in reply
    assert "(not resolved)" in reply


def test_a_file_with_no_grammar_gives_plain_lines(repo):
    reply = find(repo, "total", "lines")
    assert "app/Orders.kt\n  1: fun total(order: Order) = order.sum\n" in reply
    assert "no grammar for this file type" in find(repo, "app/Orders.kt", "outline")


def test_a_linked_checkout_is_searched_and_labelled(repo, tmp_path):
    other = checkout(tmp_path / "billing", {"pay.py": "def charge(order):\n    return total(order)\n"})
    surface.call("note", {"checkout": str(repo), "link": str(other)})
    assert "billing/pay.py\n  1-2 def charge(order):\n    2: return total(order)  [reference by name]" in find(repo, "total", "lines")


def test_the_answer_is_bounded(repo):
    reply = find(repo, "many", "lines")
    assert len(reply.splitlines()) <= 64 and "more matching lines" in reply and "narrow the pattern" in reply


# The stored index, kind code and the code on prompts.
from codecop_core import index, search  # noqa: E402


def test_a_wrong_kind_names_the_five(repo):
    reply, failed = surface.call("search", {"checkout": str(repo), "query": "total", "kind": "files"})
    assert failed and all(k in reply for k in ("code", "lines", "outline", "callers", "impact"))


def test_the_index_follows_the_working_tree_and_stays_out_of_the_checkout(repo):
    index.ready(repo)  # as the search tool builds it, waiting
    assert search.frontload(repo, "Why does invoice() call total twice?")[2]
    (repo / "app/orders.py").write_text("def grand_total(order):\n    return order.sum\n")
    (repo / "a.py").unlink()
    reply = search.frontload(repo, "Rename grand_total and Greeter.greet")
    assert reply and "grand_total" in reply[0] and "a.py" not in reply[0]  # a.py is gone from the index
    assert search.frontload(repo, "Why does invoice() call total?") is None  # the old names left with the old text
    assert index.place(repo).is_file() and not index.place(repo).is_relative_to(repo)
    status = subprocess.run(["git", "-C", repo, "status", "--porcelain", "--ignored"], capture_output=True, text=True).stdout
    assert ".sqlite" not in status and ".lock" not in status


def test_a_prompt_that_names_no_code_here_gets_nothing(repo):
    index.ready(repo)
    for prompt in ("fix the total on the invoice page", "where is invoice computed?", "Fix JavaScript errors on GitHub",
                   "rename unknown_name()", "see README.md and setup.cfg", "add app.invoice.trim_value()", ""):
        assert search.frontload(repo, prompt) is None, prompt  # in a.b.c only the last segment is a name


def test_code_once_shown_is_not_shown_again(repo):
    index.ready(repo)
    text, line, keys = search.frontload(repo, "invoice() is wrong")
    assert "x = total(order)" in text and search.frontload(repo, "invoice() is still wrong", seen=frozenset(keys)) is None


def test_a_block_is_whole_only_when_every_line_is_there(repo):
    wide = "x" * 400
    body = "".join(f"    v{n} = '{wide}'\n" for n in range(120))
    (repo / "app/wide.py").write_text(f"def short_one():\n    return '{wide}'\n\n\ndef long_one():\n{body}    return 1\n")
    index.ready(repo)
    for text in (search.frontload(repo, "long_one() and short_one() are slow")[0], find(repo, "long_one short_one")):
        assert f"    2      return '{wide}'" in text  # no line shortened
        heads = [line for line in text.splitlines() if line.startswith("app/wide.py:")]
        assert heads and any(head.endswith("whole:") for head in heads)
        numbers = [int(line[:5]) for line in text.splitlines() if line[:5].strip().isdigit()]
        for head in heads:
            start, end = map(int, head.split(":", 1)[1].split(" ", 1)[0].split("-"))
            shown = [n for n in numbers if start <= n <= end]
            if head.endswith("whole:"):
                assert shown == list(range(start, end + 1))
            else:  # a part names what it shows and what it leaves out, to read from the file
                assert f"lines {start}-{shown[-1]} shown, lines {shown[-1] + 1}-{end} left out" in head
    text, line, _ = search.frontload(repo, "long_one() is slow")
    assert len(text) <= 9000 and "lines of long_one" in line  # every character the hook returns
    (repo / "app/wide.py").write_text("def short_one():\n")  # changed after the index was read: never called whole
    index.ready(repo)
    (repo / "app/wide.py").write_text(f"def short_one():\n    return '{wide}'\n")
    reply = find(repo, "short_one")
    assert "whole:" in reply


def test_lines_as_the_parser_counts_them(repo):
    (repo / "app/feed.py").write_text("x = 1\x0c\ny = 2\r\n\ndef after_feed():\n    return 3\n")
    index.ready(repo)
    reply = find(repo, "after_feed")
    assert "app/feed.py:4-5 function after_feed, whole:\n    4  def after_feed():\n    5      return 3" in reply
    assert "4-5 def after_feed():" in find(repo, "app/feed.py", "outline")
    assert "5: return 3" in find(repo, "^\\s+return 3", "lines")  # anchored at a line's start, not the file's


def test_short_exact_names_and_outside_git(repo, tmp_path, monkeypatch):
    (repo / "app/go.py").write_text("def go():\n    return 'went'\n\n\ndef id():\n    return 7\n")
    assert "return 'went'" in find(repo, "go()") and "return 7" in find(repo, "id")
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "untouched"))
    reply, failed = surface.call("search", {"checkout": str(plain), "query": "go"})
    assert failed and "Not a Git checkout" in reply and not (tmp_path / "untouched").exists()


def test_kind_code_finds_by_plain_words_exact_names_and_class_method(repo):
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one"], check=True)
    (repo / "app/refund.py").write_text("def refund_order_total(order):\n    return -order.sum\n")
    assert "    1  def refund_order_total(order):" in find(repo, "make the order total refund negative")
    assert "refund_order_total(order)" not in find(repo, "update the copyright year")
    assert "    6      x = total(order)" in find(repo, "where is invoice computed")  # one definition by that name
    (repo / "app/shop.py").write_text("class Cart:\n    def add(self):\n        return 'cart'\n\n\n"
                                       "class Shelf:\n    def add(self):\n        return 'shelf'\n")
    reply = find(repo, "Cart.add")
    assert "return 'cart'" in reply and "return 'shelf'" not in reply


def test_any_failure_or_a_slow_index_gives_nothing(repo, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("disk image is malformed")
    monkeypatch.setattr(index, "quick", broken)
    assert search.frontload(repo, "invoice() is wrong") is None

    def slow(*args, **kwargs):
        time.sleep(2)
    monkeypatch.setattr(index, "quick", slow)
    started = time.monotonic()
    assert search.frontload(repo, "invoice() is wrong", budget=0.3) is None and time.monotonic() - started < 1.5


def test_the_hook_never_waits_for_a_build(repo, monkeypatch):
    monkeypatch.setattr(index, "SMALL", 3)
    for name in ("json.py", "types.py", "sitecustomize.py"):  # the checkout's own files never stand in for a module
        (repo / name).write_text("import os\nos._exit(3)\n")
    assert search.frontload(repo, "fix the invoice page") is None and not index.place(repo).parent.exists()
    started = time.monotonic()
    assert search.frontload(repo, "invoice() is wrong", budget=20) is None and time.monotonic() - started < 1
    deadline = time.monotonic() + 30  # the build runs apart; a later prompt gets the code
    while not (reply := search.frontload(repo, "invoice() is wrong", budget=20)) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert reply and "x = total(order)" in reply[0]


def no_builder(monkeypatch):
    real = subprocess.Popen

    def popen(args, *rest, **kwargs):
        assert index.BUILD not in args, "a builder started"
        return real(args, *rest, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", popen)


def test_a_busy_build_starts_no_second_one(repo, monkeypatch):
    index.place(repo).parent.mkdir(parents=True)
    index.place(repo).touch()
    no_builder(monkeypatch)
    with open(index.place(repo).with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        assert search.frontload(repo, "invoice() is wrong", budget=20) is None and time.monotonic() - started < 1


def test_a_failed_build_is_not_started_again_at_once(repo, monkeypatch):
    monkeypatch.setattr(index, "SMALL", 3)
    monkeypatch.setattr(index, "BUILD", index.BUILD.replace("from codecop_core.index import build; ",
                                                            "from codecop_core import index; index.refresh = None; build = index.build; "))
    assert search.frontload(repo, "invoice() is wrong", budget=20) is None
    deadline = time.monotonic() + 30  # the builder marks its own failure
    while not index.place(repo).with_suffix(".failed").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    no_builder(monkeypatch)
    assert search.frontload(repo, "invoice() is wrong", budget=20) is None


def test_callers_and_impact_follow_uses_by_name(repo):
    (repo / "app/bill.py").write_text("def bill(order):\n    return invoice(order)\n")
    assert "app/orders.py:5 invoice  line 6" in find(repo, "total", "callers") and "bill" not in find(repo, "total", "callers")
    assert "app/bill.py:1 bill  line 2" in find(repo, "total", "impact")
    (repo / "app/lots.py").write_text("".join("total(1)\n" for _ in range(501)))
    reply = find(repo, "total", "callers")
    assert "first 500 uses of total" in reply and "and 494 more" in reply
    (repo / "app/attr.py").write_text("def show(order):\n    return order.read_only_total\n")  # a read, not a call
    assert "No call of read_only_total" in find(repo, "read_only_total", "callers") and "kind lines" in find(repo, "read_only_total", "impact")


def test_settings_follow_incremental_edits_and_removals(repo):
    from codecop_core import index
    from codecop_core.contracts import Setting, Settings

    py = repo / "app.py"
    py.write_text('x = os.getenv("LIMIT", "12"), os.environ.get("MODE") or "fast"\n'
                  'print(os.getenv("PORT"), "another argument")\n'
                  'config.get(key)\nsettings.save()\n# process.env.COMMENT\n'
                  'if settings.DEBUG and config.timeout and settings.theme:\n    pass\n')
    ts = repo / "ui.ts"
    ts.write_text('const n = process.env.LIMIT ?? 0; const mode = process.env.MODE || "slow";\n'
                  'if (featureFlags.isEnabled("new-cart")) show();\nprocess.env[key] = value;\n')
    (repo / "test_ui.py").write_text('os.getenv("TEST_ONLY")')
    found = index.settings(repo, {})
    assert Settings.from_json(found.to_json()) == Settings((
        Setting("DEBUG", False, (("app.py", 6, ""),)),
        Setting("LIMIT", False, (("app.py", 1, '"12"'), ("ui.ts", 1, "0"))),
        Setting("MODE", False, (("app.py", 1, '"fast"'), ("ui.ts", 1, '"slow"'))),
        Setting("PORT", False, (("app.py", 2, ""),)),
        Setting("new-cart", True, (("ui.ts", 2, ""),)),
    ))
    py.unlink()
    ts.write_text('const n = process.env.LIMIT ?? 10;\n')
    assert index.settings(repo, {}).entries == (Setting("LIMIT", False, (("ui.ts", 1, "10"),)),)


def test_sensitive_settings_have_no_default(repo):
    from codecop_core import index

    (repo / "app.py").write_text('os.getenv("app_password", "sample")\nos.getenv("DB_URL", "db://u:p@host/db")\n')
    assert [s.reads for s in index.settings(repo, {}).entries] == [(("app.py", 2, ""),), (("app.py", 1, ""),)]
