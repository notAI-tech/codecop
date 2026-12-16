"""The work counter reads the checkout at each end of a session, never a test runner."""
import json
from pathlib import Path
import subprocess

import pytest

from codecop import worktests as w


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Tester", "-c", "user.email=t@example.test",
                    "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "lib.py").write_text("def test_connection(): pass")
    (tmp_path / ".gitignore").write_text("ignored/\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "initial")
    return tmp_path


def test_only_new_definitions_across_index_commits_and_untracked(repo):
    f = repo / "test_order.py"
    f.write_text("def test_preexisting(): pass\n")
    git(repo, "add", ".")
    f.write_text(f.read_text() + "async def test_dirty(): pass\n")
    before = json.loads(json.dumps(w.baseline(repo)))
    assert "test_dirty" not in str(before) and "order" not in str(before)
    assert w.added(repo, before) == 0
    f.write_text("def test_preexisting(): assert 2\nasync def test_renamed(): pass\n")
    f.rename(repo / "test_orders.py")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "rename")
    assert w.added(repo, before) == 0
    (repo / "test_more.py").write_text("""
raise RuntimeError("do not execute")
class TestInvoices:
    @pytest.mark.parametrize("amount", [2, 3])
    async def test_invoice(self, amount):
        def test_nested(): pass
        assert amount > 0
# def test_comment(): pass
text = 'def test_literal(): pass'
""")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "add")
    (repo / "test_new.py").write_text("def test_new(): pass")
    assert w.added(repo, before) == 2


@pytest.mark.parametrize(("path", "source", "count"), [
    ("a.spec.ts", """describe('a', () => {
        it('works', () => {}); test.skip("also", function () {});
        test.each([1,2])("each", () => {}); // test("old", () => {})
        const x = "it('literal', () => {})";
    });""", 3),
    ("__tests__/ui.jsx", "test('page', () => render(<Page/>))", 1),
    ("thing_test.go", "package a\nfunc TestThing(t *testing.T) {}\nfunc Testing() {}", 1),
    ("ThingTest.java", "class ThingTest { @Test void thing() {} void helper() {} }", 1),
    ("src/lib.rs", "#[tokio::test]\nasync fn it_works() {}\nfn helper() {}", 1),
])
def test_declarations(repo, path, source, count):
    before = w.baseline(repo)
    f = repo / path
    f.parent.mkdir(exist_ok=True)
    f.write_text(source)
    assert w.added(repo, before) == count


def test_ignored_env_and_links_are_not_read(repo, monkeypatch):
    before = w.baseline(repo)
    (repo / "ignored").mkdir()
    (repo / "ignored/test_ignore.py").write_text("def test_ignored(): pass")
    external = repo.parent / "external.py"
    external.write_text("def test_external(): pass")
    (repo / "test_link.py").symlink_to(external)
    (repo / "tests").mkdir()
    (repo / "tests/.env.py").write_text("def test_env(): pass")
    old = Path.open
    def guard(path, *a, **k):
        assert not path.name.startswith(".env") and not path.is_symlink() and path != external
        return old(path, *a, **k)
    monkeypatch.setattr(Path, "open", guard)
    assert w.added(repo, before) == 0


def test_unknown_instead_of_false_zero(repo, monkeypatch):
    assert w.baseline(repo.parent) is None
    before = w.baseline(repo)
    assert w.added(repo, None) is None
    (repo / "test_a.py").write_text("def test_bad(")
    assert w.added(repo, before) is None
    (repo / "test_a.py").write_text("def test_one(): pass")
    monkeypatch.setattr(w, "_MAX_BYTES", 2)
    assert w.added(repo, before) is None
