from dataclasses import replace
import subprocess

import pytest

from codecop_core import frozen, home, inventory, learning, scope
from codecop_core.contracts import ASPECTS, Learning, make_item


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args]).decode().strip()


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    root = tmp_path / "shop"
    root.mkdir()
    git(root, "init", "-q")
    (root / "app").mkdir()
    (root / "app/main.php").write_text("User::get();\nold\n")
    (root / "cart.php").write_text("load()\n")
    commit(root)
    return home.open(root)


def snapshot(rt):
    return scope.snapshot(rt.root, "HEAD", "working", branch="work")


def row(rt, sc, data):
    run = rt.store.begin(sc)
    return make_item(run, rt.store.operation("Load").id, (), "agent", "now", data)


RULE = Learning(("**/*.php",), "Limit rows", "app/main.php:1", "review", aspect="query",
                regex=r"User::get\(", counter_example='"User::first()"')


def test_examples_scopes_and_lapse(rt):
    path = rt.root / "app/main.php"
    path.write_text("User::get();\nnew\n")
    sc = snapshot(rt)
    assert learning.registration(rt, sc, RULE)[0].hits == 1
    assert not learning.match(rt, sc, [row(rt, sc, RULE)])
    all_rows = row(rt, sc, replace(RULE, scope="all"))
    assert learning.match(rt, sc, [all_rows])[0].refs == (scope.ref(rt.root, "app/main.php", 1),)
    path.write_text("User::first();\n")
    assert learning.match(rt, snapshot(rt), [all_rows]) == []
    assert learning.match(rt, sc, [row(rt, sc, replace(RULE, globs=("missing/*",)))])[0].lapsed


def test_registration(rt):
    (rt.root / "cart.php").write_text("User::get();\n" * 11)
    sc = snapshot(rt)
    v = learning.registration(rt, sc, replace(RULE, scope="all"))[0]
    assert not v.valid and v.hits == 12 and len(v.samples) == 5
    assert any("changed_lines" in error for error in v.errors)
    assert any("too broad (12 of 13 lines)" in error for error in v.errors)
    (rt.root / "cart.php").write_text("User::get();\n" * 11 + "other\n" * 40)
    sc = snapshot(rt)
    for updates in [dict(regex="("), dict(regex="(a+)+$"), dict(regex="a{99999}"),
                    dict(counter_example="app/main.php:1"), dict(example="app/main.php:8"),
                    dict(also=("absent",)), dict(globs=("*.go",)), dict(example='"none"')]:
        assert not learning.registration(rt, sc, replace(RULE, **updates))[0].valid
    item = row(rt, sc, RULE)
    rt.store.save(item.run_id, {"register": [item]})
    assert "duplicate learning" in learning.registration(rt, sc, RULE)[0].errors
    assert learning.registration(rt, sc, replace(RULE, ask="Which caller paginates?"))[0].valid
    validation, saved = learning.registration(rt, sc, RULE, item.id)
    assert validation.valid and saved.example == '"User::get();"'


def test_named_companion(rt):
    data = Learning((r"app/(?P<name>\w+)\.php",), "Mirror it", "app/main.php:1",
                    "review", also=("bulk/{name}.php",))
    (rt.root / "bulk").mkdir()
    other = rt.root / "bulk/main.php"
    other.write_text("old")
    commit(rt.root)
    (rt.root / "app/main.php").write_text("new")
    sc = snapshot(rt)
    assert learning.registration(rt, sc, data)[0].valid
    item = row(rt, sc, data)
    assert learning.match(rt, sc, [item])[0].missing_paths == ("bulk/main.php",)
    other.write_text("new")
    assert not learning.match(rt, snapshot(rt), [item])


def test_pinned_new_file(rt):
    path = rt.root / "app/new.php"
    path.write_text("User::get();")
    commit(rt.root)
    sc = scope.snapshot(rt.root, "HEAD^", "committed", branch="work")
    path.write_text("other")
    rule = replace(RULE, scope="new_files")
    assert learning.registration(rt, sc, rule)[0].hits == 2
    hit, = learning.match(rt, sc, [row(rt, sc, rule)])
    assert hit.refs == (scope.ref(rt.root, "app/new.php", 1, sc.head),)


def test_views(rt):
    (rt.root / "app/main.php").write_text(
        "User::get();\nfetch('/cart');\nRoute::get('/cart', handler);\n"
        "openai.responses.create();\n<button>Load</button>\ngetenv('SIZE');\nUser::get();\nenqueue(); authorize(); validate(); CREATE TABLE data")
    (rt.root / "file.bin").write_bytes(b"\0")
    (rt.root / "vendor").mkdir()
    (rt.root / "vendor/a.php").write_text("User::get();")
    sc = snapshot(rt)
    result = inventory.inventory(rt, sc, [row(rt, sc, RULE)])
    assert {s.aspect for s in result.sites} == set(ASPECTS) - {"regex", "security"}
    assert "regex" in ASPECTS
    assert any("learned" in s.sources and s.refs[0].line == 7 for s in result.sites)
    assert any("vendored" in x for x in result.skipped)
    assert any("binary" in x for x in result.skipped)


def test_spans_ignore_unchanged_files(rt):
    path = rt.root / "app/main.php"
    path.write_text("User::where(\n    1,\n    2);\n")
    (rt.root / "cart.php").write_text("Other::all();")
    commit(rt.root)
    path.write_text("User::where(\n    3,\n    2);\n")
    only, = inventory.inventory(rt, snapshot(rt), []).sites
    assert only.refs == tuple(scope.ref(rt.root, "app/main.php", n) for n in (1, 2, 3))
    assert "finder" in only.sources


def test_repeat_and_full_inputs(rt):
    (rt.root / "link").symlink_to(rt.root / "cart.php")
    (rt.root / "gen.go").write_text("// Code generated by tool. DO NOT EDIT")
    sc = snapshot(rt)
    first = inventory.inventory(rt, sc, [])
    assert first == inventory.inventory(rt, sc, [])
    assert len(first.skipped) == 2
    path = rt.root / "cart.php"
    path.write_text("User::query();")
    sc = snapshot(rt)
    assert len(inventory.inventory(rt, sc, []).sites) == 1
    path.write_text("Other::query();")
    assert "cart.php: changed since snapshot" in inventory.inventory(rt, sc, []).skipped


def test_real_finders(rt):
    (rt.root / "store.sql").write_text("SELECT id FROM carts;\n")
    (rt.root / "page.tsx").write_text("export function Page(){return <button onClick={go}>Open</button>}")
    (rt.root / "config.py").write_text("import os\nlimit = os.getenv('LIMIT')\n")
    result = inventory.inventory(rt, snapshot(rt), [])
    assert {"query", "screen", "setting"} <= {s.aspect for s in result.sites}, result.skipped


def test_deleted_last_match_lapses(rt):
    data = Learning(("cart.php",), "check", '"load()"', "review", regex="load")
    item = row(rt, snapshot(rt), data)
    (rt.root / "cart.php").unlink()
    assert learning.match(rt, snapshot(rt), [item])[0].lapsed


def test_glob_depth_and_bounds(rt):
    (rt.root / "cart.php").write_text("User::get();")
    sc = snapshot(rt)
    data = replace(RULE, globs=("*.php",), example='"User::get()"')
    assert learning.registration(rt, sc, data)[0].samples == ("cart.php:1",)
    (rt.root / "cart.php").write_text("x" * 17000)
    assert not learning.registration(rt, snapshot(rt), data)[0].valid


def test_inventory_without_legacy_readers(rt, monkeypatch):
    import sys

    for module in ("codecop.discover", "codecop.finders", "codecop.archmap",
                   "codecop.kinds.ui", "codecop"):
        monkeypatch.setitem(sys.modules, module, None)
    (rt.root / "new.py").write_text("session.execute(stmt)")
    result = inventory.inventory(rt, snapshot(rt), [])
    assert not result.skipped and result.sites[0].aspect == "query"


def test_changed_go_caller_excludes_unchanged_query(rt):
    (rt.root / "carts.sql").write_text("-- name: Carts :many\nSELECT id FROM carts LIMIT 25;\n")
    commit(rt.root)
    (rt.root / "main.go").write_text("package shop\nfunc List() { db.Carts() }\n")
    result = inventory.inventory(rt, snapshot(rt), [])
    assert not any(s.aspect == "query" and "row_cap" in s.sources and s.refs[0].path == "main.go" for s in result.sites)
    assert not any("no inventory of statements" in reason for reason in result.skipped)


def test_exclude_migrations(rt):
    data = Learning(("**/*.cs", "!**/Migrations/**"), "File scope", '"namespace Shop"',
                    "review", regex=r"^namespace [\w.]+$", scope="new_files")
    (rt.root / "Migrations").mkdir()
    for path in ("App.cs", "Migrations/Orders.cs"):
        (rt.root / path).write_text("namespace Shop\n")
    sc = snapshot(rt)
    assert learning.registration(rt, sc, data)[0].samples == ("App.cs:1",)
    result, = learning.match(rt, sc, [row(rt, sc, data)])
    assert result.refs == (scope.ref(rt.root, "App.cs", 1),)


def test_changed_only_after_edit(rt, monkeypatch):
    scans = []

    original = frozen.contents

    def observe(rt, files, skipped):
        scans.append(set(files))
        yield from original(rt, files, skipped)

    monkeypatch.setattr(frozen, "contents", observe)
    for value in ("one", "two"):
        (rt.root / "cart.php").write_text(value)
        inventory.inventory(rt, snapshot(rt), [])
    assert scans == [{"cart.php"}, {"cart.php"}]


@pytest.mark.parametrize("ext,query,regex", [
    ("py", "await pool.fetchrow(stmt)", "re.compile(value)"),
    ("ts", "await prisma.cart.findMany({})", "const ok = /[a-z]+/i.test(input)"),
    ("js", "db.collection('cart').find({})", "new RegExp(expr)"),
    ("go", "pool.QueryRow(ctx, stmt)", "regexp.MustCompile(expr)"),
    ("rb", "Cart.where(open: true)", "name =~ /word/"),
    ("java", "List<Cart> findByOwner(int id);", "Pattern.compile(expr)"),
    ("kt", "jdbcTemplate.queryForList(sql)", "Regex(expr)"),
    ("php", "Cart::query()->where('ok', 1)", "preg_match($expr, $value)"),
    ("rs", "sqlx::query_as!(Cart, sql)", "Regex::new(expr)"),
    ("cs", "ctx.Carts.ToListAsync()", "new Regex(expr)"),
])
def test_questions(rt, ext, query, regex):
    (rt.root / f"shop.{ext}").write_text(f"{query}\n{regex}")
    sites = inventory.inventory(rt, snapshot(rt), []).sites
    assert any(s.aspect == "query" and s.refs[0].line == 1 for s in sites)
    assert any("regex" in s.sources and s.refs[0].line == 2 for s in sites)



def test_url_query_reader_is_not_stored_data(rt):
    (rt.root / "shop.go").write_text("values := r.URL.Query()\n")
    assert not any(s.aspect == "query" for s in inventory.inventory(rt, snapshot(rt), []).sites)


def test_sql_and_learned_places(rt):
    path = rt.root / "data.ex"
    path.write_text("Repo.all(Order)\ncustom_match(value)\n")
    sc = snapshot(rt)
    query = Learning(("*.ex",), "Count orders", '"Repo.all(Order)"', "review",
                     aspect="query", regex=r"Repo\.all")
    regex = replace(query, aspect="regex", regex="custom_match")
    assert learning.registration(rt, sc, query)[0].valid
    result = inventory.inventory(rt, sc, [row(rt, sc, query), row(rt, sc, regex)])
    assert "no query patterns for .ex files" in result.skipped
    assert any(s.aspect == "query" and "learned" in s.sources for s in result.sites)
    assert any("regex" in s.sources and "learned" in s.sources for s in result.sites)


@pytest.mark.parametrize("sql", ["SELECT x\nFROM carts", "INSERT\nINTO carts", "DELETE\nFROM carts",
                                 "UPDATE carts\nSET x=1", "WITH c\nAS (values (1))"])
def test_multiline_sql(rt, sql):
    path = rt.root / "data.ex"
    path.write_text(f"`{sql}\nwhere x=1`")
    commit(rt.root)
    path.write_text(f"`{sql}\nwhere x=2`")
    site, = inventory.inventory(rt, snapshot(rt), []).sites
    assert site.aspect == "query" and site.refs[-1].line == 3


def test_skip_questions(rt):
    for name in ("CartTest.java", "cart_test.go", "cart.spec.ts", "cart.g.cs",
                 "package-lock.json", "cart.generated.ts", "cart.pb.go", "test_cart.py"):
        (rt.root / name).write_text("SELECT * FROM carts")
    (rt.root / "cart.js").write_text("rows.filter(x => x.active)")
    result = inventory.inventory(rt, snapshot(rt), [])
    assert not result.sites and len(result.skipped) == 8


def test_a_tests_file_beside_the_code_is_a_test_file(rt):
    """A bare tests.py (the Django layout) is skipped like a file under tests/; a name that only contains test is not."""
    for path in ("api/tests.py", "tests/cart.py", "api/contests.py"):
        (rt.root / path).parent.mkdir(exist_ok=True)
        (rt.root / path).write_text("SELECT * FROM carts")
    result = inventory.inventory(rt, snapshot(rt), [])
    assert {s.refs[0].path for s in result.sites} == {"api/contests.py"}
    assert {x.partition(":")[0] for x in result.skipped} == {"api/tests.py", "tests/cart.py"}


def test_receiver_and_wrapped_chains(rt):
    calls = [f"{receiver}.{method}[Order](ctx)" for receiver in ("db", "tx", "sess", "engine")
             for method in ("Find", "Get", "Exist", "Insert", "Update", "Delete", "Count", "Iterate", "Where")]
    calls.extend(["db.Insert(ctx, order)", 'orders.\n  Where("paid")'])
    (rt.root / "order.go").write_text("\n\n".join(calls + ["cache.Get[Order](ctx)"]))
    (rt.root / "order.rb").write_text("Order.\n  where(active: true)")
    (rt.root / "order.ts").write_text("client.\n  query(sql)")
    sites = inventory.inventory(rt, snapshot(rt), []).sites
    assert len([s for s in sites if s.aspect == "query"]) == len(calls) + 2


@pytest.mark.parametrize("kind", ["query", "regex"])
def test_teach_project(rt, kind):
    from codecop_core import surface

    path = rt.root / "fetch.py"
    path.write_text("custom(value)\n")
    def call(tool, **kw):
        text, failed = surface.call(tool, dict(checkout=str(rt.root), **kw))
        assert not failed, text
        return text

    first = call("review", base="HEAD")
    assert "L1" not in first and "stored data" in first
    reply = call("note", answers={"fetch.py:1": {"answer": "custom", "part": "fetching", "name": "custom", "kind": kind}})
    assert "No pattern knows" not in reply and "answers" in reply
    rule = dict(aspect=kind, globs=["**/*.py"], regex=r"custom\(",
                say="Check custom", example="fetch.py:1", source="fixture")
    assert "fetch.py:1" in call("note", learnings=rule)
    path.write_text("# new\ncustom(other)\n")
    review = call("review", base="HEAD")
    assert ("D1" if kind == "query" else "R1") in review and "fetch.py:2" in review
    run = rt.store.for_checkout(rt.root, git(rt.root, "branch", "--show-current"))
    lesson, = rt.store.visible(run.scope, kind="learning")
    assert lesson.lifecycle == "draft"
    other = replace(run.scope, checkout=str(rt.root.parent / "other"))
    assert not rt.store.visible(other, kind="learning")
    rt.store.transition([lesson.id], "proposed")
    assert not rt.store.visible(other, kind="learning")  # proposed: only where its pull request's work is
    rt.store.transition([lesson.id], "active")
    assert rt.store.visible(other, kind="learning")[0].lifecycle == "active"


def test_agent_taught_place_and_check_come_back_in_the_next_review(rt):
    """A lesson the agent sends for a place CodeCop's patterns missed (aspect and regex) lists that place in the next
    review of a matching change; one with ask and globs ** is a question on every later change."""
    from codecop_core import surface

    def call(tool, **kw):
        text, failed = surface.call(tool, dict(checkout=str(rt.root), **kw))
        assert not failed, text
        return text

    (rt.root / "agent.py").write_text("answer = think_hard(prompt)\n")
    call("review", base="HEAD")
    reply = call("note", learnings=[
        dict(aspect="model call", globs=["**/*.py"], regex=r"think_hard\(", say="Our model wrapper",
             example="agent.py:1", source="review"),
        dict(globs=["**"], say="Every change", ask="Did you run the smoke script?", example="agent.py:1", source="review")])
    assert "Skipped" not in reply
    commit(rt.root)
    (rt.root / "agent.py").write_text("answer = think_hard(prompt)\nmore = think_hard(other)\n")
    (rt.root / "cart.php").write_text("load()\nsave()\n")
    handout = call("review", base="HEAD")
    run = rt.store.for_checkout(rt.root, git(rt.root, "branch", "--show-current"))
    places = {(p[0], p[1]) for p in rt.store.handout(run.id)["places"]}
    assert ("model call", "agent.py:2") in places
    assert handout.count("Did you run the smoke script?") == 1  # one L line, for the matching files together


def test_wrapper_registration_reports_skips_and_breadth(rt):
    path = rt.root / "wrapper.py"
    path.write_text("custom(x)\n" * 6)
    (rt.root / "oversize.py").write_text("x" * 20000)
    rule = Learning(("*.py",), "Check custom", "wrapper.py:1", "review", regex=r"custom\(", aspect="regex")
    result = learning.registration(rt, snapshot(rt), rule)[0]
    assert not result.valid and "too broad (6 of 6 lines)" in result.errors[0]
    path.write_text("custom(x)\n")
    result = learning.registration(rt, snapshot(rt), rule)[0]
    assert result.valid and result.hits == 1 and "Files skipped: 1" in result.samples[-1]


def test_proposed_lessons_apply_where_their_work_is(rt):
    """Until its pull request merges, a lesson is asked about at the commit it was published at or after it, not elsewhere."""
    from pathlib import Path
    from codecop_core.contracts import Preview

    git(rt.root, "checkout", "-qb", "work")
    (rt.root / "cart.php").write_text("load()\nmore()\n")
    commit(rt.root)
    sc = snapshot(rt)
    item = row(rt, sc, RULE)
    rt.store.save(item.run_id, {"learnings": [item]})
    preview = Preview.from_json((Path(__file__).parent / "fixtures/preview.json").read_text())
    preview = replace(preview, run_id=item.run_id, head=sc.head, base_sha=sc.base_sha, item_ids=(item.id,), uploads=())
    rt.store.save_preview(preview)
    rt.store.record_publication(preview, 7)
    theirs = make_item(rt.store.run(item.run_id), item.operation, (), "agent", "later", replace(RULE, say="Page results"), "proposed")
    rt.store.receive([theirs], "u:2", {theirs.id: sc.head})
    (rt.root / "cart.php").write_text("load()\nmore()\nagain()\n")
    commit(rt.root)
    later = snapshot(rt)  # a later commit on the same work
    git(rt.root, "checkout", "-qb", "elsewhere", "HEAD~2")
    (rt.root / "other.php").write_text("x\n")
    commit(rt.root)
    elsewhere = scope.snapshot(rt.root, "HEAD", "working", branch="elsewhere")
    ids = lambda s: {i.id for i in rt.store.visible(s, kind="learning")}
    assert ids(sc) == ids(later) == {item.id, theirs.id}
    assert ids(replace(later, head="c" * 40)) == {item.id}  # its own branch after a rebase: still the author's work
    assert ids(elsewhere) == set()
    rt.store.transition([item.id], "active")  # merged: everyone
    assert ids(elsewhere) == {item.id}
