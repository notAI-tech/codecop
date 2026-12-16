"""Replay only when the archived source identifies the same callable and dependencies."""

from __future__ import annotations

import subprocess

import pytest

from codecop import basereplay, generalpackage
from codecop.exec import Exec


@pytest.mark.parametrize("file,decl,owner", [
    ("f.py", "    def f(self, x): return x\n", "class Charge:\n"),
    ("f.go", "func (s *Charge[T]) f(x int) int {return x}\n", "package charges\n"),
    ("f.ts", "export const f = (x:number) => x;\n", "// charge\n"),
    ("f.js", "export function f(x) {return x}\n", "// charge\n"),
    ("F.java", "  int f(int x) {return x;}\n", "class Charge {\n"),
    ("f.rs", "fn f(x:i32) -> i32 { x }\n", "// charge\n"),
])
def test_declaration_moves(file, decl, owner):
    head = (owner + decl + ("}\n" if file == "F.java" else "")).encode()
    base = b"\n\n\n" + head
    assert basereplay._declaration(file, head, base, 2) == 5
    assert basereplay._declaration(file, base, head, 5) == 2


@pytest.mark.parametrize("prior", [
    b"class Other:\n def f(self, x): return x\n",
    b"class Charge:\n def f(self, x, y): return x\n",
    b"class Charge:\n def f(self, x): return x\n def f(self, x): return 2\n",
    b"class Charge:\n def other(self, x): return x\n",
])
def test_ambiguous_or_missing(prior):
    head = b"class Charge:\n def f(self, x): return x\n"
    assert basereplay._declaration("app.py", head, prior, 2) is None


def test_dependency_change_blocks_attribution(tmp_path):
    for rev in ("head", "base"):
        folder = tmp_path / rev
        folder.mkdir()
        (folder / "lib.py").write_text("def fee(x): return x")
    (tmp_path / "head" / "requirements.txt").write_text("calc==1.0")
    assert basereplay.relocate(tmp_path / "head", tmp_path / "base", {"function_at": "lib.py:1"}) is None


@pytest.mark.sandbox
@pytest.mark.parametrize("old,origin", [(0, "new"), (9, "pre_existing")])
def test_merge_base_with_shifted_method(tmp_path, monkeypatch, old, origin):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                                       cwd=root).decode().strip()
    git("init", "-q")
    source = root / "app.py"
    source.write_text(f"def fee(x): return x or {old}\n")
    git("add", "app.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    source.write_text("def neighbor(x): return x\n\ndef fee(x): return x or 9\n")
    lead = {"id": "test", "function_at": "app.py:3"}
    ans = {"file": "app.py", "route": "package", "driver": "from app import fee\ndef scenario(x): return fee(x)",
           "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "1"}]}
    ex = Exec(root, tmp_path / "out")
    settings = {"general_max_cases": 4}
    _, errors, measured = generalpackage.run(ex, root, lead, ans, settings)
    assert not errors and measured["verdict"]["bug_shown"]
    ans["fix"] = [{"old": "or 9", "new": "or 0"}]
    result = basereplay.compare(root, base, ex, lead, {"answer": ans, "measured": measured}, settings, None)
    assert result["origin"] == origin and result["target"] == "app.py:1"
    assert lead["function_at"] == "app.py:3" and ex.runs == 2
