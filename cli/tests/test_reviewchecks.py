import subprocess
from types import SimpleNamespace

import pytest

from codecop import exec as isolated
from codecop import reviewchecks as checks


@pytest.fixture
def repo(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", str(tmp_path), *args], text=True).strip()
    git("init", "-q")
    (tmp_path / "cost.py").write_text("def cost(n: int):\n    return n * 2\n")
    git("add", "cost.py")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.test", "commit", "--no-gpg-sign", "-qm", "start")
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    return tmp_path.resolve(), git("rev-parse", "HEAD")


def test_inspect_new_files_is_quiet_and_read_only(repo, monkeypatch):
    root, base = repo
    (root / "README.md").write_text("Documentation")
    (root / "net.py").write_text("""import re, requests
raise AssertionError('never import')
async def download(url):
    if re.fullmatch('[a-f0-9]{64}', url):
        return requests.get(url)
""")
    (root / "link.py").symlink_to(root / "net.py")
    monkeypatch.setattr(isolated, "runtime", lambda: pytest.fail("unexpected runtime"))
    from codecop.proofs import again, localreview
    monkeypatch.setattr(again, "time_pattern", lambda *a: pytest.fail("unexpected timing"))
    rows = checks.inspect(root, base=base, files=["README.md", "net.py", "link.py", "cost.py"])
    doc, *_ = localreview.collect(root, base)
    rows = checks.combine(doc, rows)
    assert {r["path"] for r in rows if r.get("kind")} == {"net.py"}
    assert any(r.get("proof", {}).get("check") == "Time limit" for r in rows)
    assert all(len(r["detail"]) < 150 for r in rows)
    assert not any(r["runnable"] for r in rows)


def _cost(repo):
    root, base = repo
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    row, = checks.inspect(root, base=base, files=["cost.py"])
    assert row["runnable"]
    return row


def test_reject_stale_or_modified_and_fork_policy(repo, monkeypatch):
    root, base = repo
    row = _cost(repo)
    monkeypatch.setattr(isolated, "runtime", lambda: pytest.fail("unexpected runtime"))
    monkeypatch.setenv("CODECOP_EXEC_FORK", "1")
    assert "policy" in checks.run(root, base=base, check=row)["detail"]
    assert "changed" in checks.run(root, base=base, check=dict(row, function="wrong"))["detail"]
    (root / "cost.py").write_text("def cost(n): return 0")
    assert "changed" in checks.run(root, base=base, check=row)["detail"]


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(isolated, "runtime", lambda: "docker")
    monkeypatch.setattr(isolated, "_sh", lambda *a: SimpleNamespace(returncode=0))


@pytest.mark.parametrize("compared,differed,state", [(0, 0, "untested"), (10, 1, "issue"), (10, 0, "passed")])
def test_comparison_samples_not_verdict(repo, runtime, monkeypatch, compared, differed, state):
    root, base = repo
    row = _cost(repo)
    called = []

    def run(self, **kwargs):
        called.append(kwargs["op"])
        assert not self.st["install"]
        assert "n * 3" in kwargs["snippet"]
        assert "n * 2" in kwargs["extra_files"]["codecop_snippet_old.py"]
        return {"ok": True, "result": {"data": {"compared": compared, "differed": differed}}}
    monkeypatch.setattr(isolated.Exec, "run", run)
    result = checks.run(root, base=base, check=row)
    assert called == ["diff_pair"]
    assert result["state"] == state
    if differed:
        assert "intended" in result["detail"]


def _new_test(repo):
    root, base = repo
    (root / "test_cost.py").write_text("""import unittest
from cost import cost

class TestCost(unittest.TestCase):
    def test_cost(self):
        self.assertEqual(cost(2), 4)
""")
    row, = checks.inspect(root, base=base, files=["test_cost.py"])
    return row


@pytest.mark.parametrize("ok,reached,state", [(True, [0], "passed"), (True, [], "untested"), (False, [], "untested")])
def test_selector_must_run_and_pass(repo, runtime, monkeypatch, ok, reached, state):
    root, base = repo
    row = _new_test(repo)
    (root / "secret.py").write_text("private")
    (root / "link.py").symlink_to(root / "cost.py")
    calls = []
    def run(self, **kwargs):
        calls.append(self)
        assert kwargs["proof_level"] == "function" and not self.st["install"]
        assert kwargs["plan"]["selector"] == "test_cost.py::TestCost::test_cost"
        assert kwargs["plan"]["site"] == {"file": "test_cost.py", "line": 6}
        assert set(kwargs["extra_files"]) == {"repo/test_cost.py", "repo/cost.py"}
        assert not kwargs.get("package_base")
        return {"ok": ok, "result": {"data": {"reached": bool(reached), "passed": ok, "assertion_failed": False, "rows": ["sensitive"]}}}
    monkeypatch.setattr(isolated.Exec, "run", run)
    with checks.session():
        result = checks.run(root, base=base, check=row)
        assert calls == [checks._executor(root)]
    assert "sensitive" not in str(result)
    assert result["state"] == state
    if not ok:
        assert "could not complete" in result["detail"]


@pytest.mark.sandbox
@pytest.mark.parametrize("body,state", [
    ("self.assertEqual(cost(2), 4)", "passed"),
    ("self.assertEqual(cost(2), 5, 'private output')", "failed"),
    ("self.skipTest('private output')", "untested"),
    ("raise RuntimeError('private output')", "untested"),
])
def test_real_targeted_unittest(repo, body, state):
    root, base = repo
    if not isolated.runtime():
        pytest.skip("requires a container runtime")
    _new_test(repo)
    path = root / "test_cost.py"
    path.write_text(path.read_text().replace("self.assertEqual(cost(2), 4)", body))
    row, = checks.inspect(root, base=base, files=["test_cost.py"])
    result = checks.run(root, base=base, check=row)
    if "image missing" in result["detail"]:
        pytest.skip("requires the local Python image")
    assert result["state"] == state, result
    assert "private output" not in str(result)


@pytest.mark.sandbox
def test_real_comparison(repo):
    root, base = repo
    if not isolated.runtime():
        pytest.skip("requires a container runtime")
    result = checks.run(root, base=base, check=_cost(repo))
    if "image missing" in result["detail"]:
        pytest.skip("requires the local Python image")
    assert result["state"] == "issue", result


def test_changed_tests_only():
    original = "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n"
    changed = original.replace("assert True", "assert False", 1)
    row, = checks._functions("test_cost.py", original, changed)
    assert row["selector"] == "test_one"


@pytest.mark.sandbox
@pytest.mark.parametrize("body,state", [
    ("assert cost(2) == 4", "passed"),
    ("'A docstring.'\n    assert cost(2) == 4", "passed"),
    ("assert cost(2) == 5, 'private output'", "failed"),
    ("pytest.skip('private output')", "untested"),
])
def test_real_targeted_pytest(repo, body, state):
    root, base = repo
    if not isolated.runtime():
        pytest.skip("requires a container runtime")
    path = root / "test_cost.py"
    path.write_text(f"import pytest\nfrom cost import cost\n\ndef test_cost():\n    {body}\n")
    row, = checks.inspect(root, base=base, files=["test_cost.py"])
    result = checks.run(root, base=base, check=row)
    if "image missing" in result["detail"] or "dependencies" in result["detail"]:
        pytest.skip("requires a cached Python image and pytest wheel")
    assert result["state"] == state, result
    assert "private output" not in str(result)


def test_deleted_assertion_selects_only_its_test():
    old = "def test_one():\n    assert True\n    assert False\n\ndef test_two():\n    assert True\n"
    row, = checks._functions("test_cost.py", old, old.replace("    assert False\n", ""))
    assert row["selector"] == "test_one"


def test_related_existing_selector_still_requires_exact_source(repo, runtime, monkeypatch):
    root, base = repo
    row = _new_test(repo)
    source = (root / row["path"]).read_text()
    monkeypatch.setattr(checks, "_before", lambda *_: source)
    monkeypatch.setattr(checks, "_execute", lambda *_: {"state": "test_passed"})
    assert checks.run(root, base=base, check=row)["state"] == "untested"
    row["related"] = True
    assert checks.run(root, base=base, check=row)["state"] == "passed"
    (root / row["path"]).write_text(source + "# changed\n")
    assert "changed" in checks.run(root, base=base, check=row)["gap"]


def test_nested_sources_and_test_dependencies_reused(repo, runtime, monkeypatch):
    import json
    root, base = repo
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    (root / "cli/tests").mkdir(parents=True)
    (root / "cli/src").mkdir()
    (root / "cli/src/app.py").write_text("value = 1")
    (root / "cli/pyproject.toml").write_text('[project]\nname="demo"\ndependencies=["idna"]\n')
    name = "cli/tests/test_app.py"
    (root / name).write_text("from app import value\ndef test_a(): assert value\ndef test_b(): assert value\n")
    rows = checks.inspect(root, base=base, files=[name])
    inputs = []

    def run(self, **kw):
        assert self.st["install"] and kw["dev"] and kw["package_base"] == "cli"
        files = kw["extra_files"]
        assert json.loads(files["repo/codecop-members.json"]) == ["cli"]
        assert "repo/cli/src/app.py" in files and "repo/cost.py" not in files
        inputs.append(files)
        return {"ok": True, "result": {"data": {"passed": True, "reached": True, "assertion_failed": False}}}

    monkeypatch.setattr(isolated.Exec, "run", run)
    with checks.session():
        assert [checks.run(root, base=base, check=r)["state"] for r in rows] == ["passed", "passed"]
        assert inputs[0] is inputs[1]
        assert not checks._executor(root).st["install"]


@pytest.mark.parametrize("install,cached", [(True, False), (False, True), (False, False)])
def test_review_wheels_follow_policy_and_cache(repo, runtime, monkeypatch, install, cached):
    from codecop import depinstall, depvolume, wheelset
    root, _ = repo
    (root / "requirements.txt").write_text("idna\n-c constraints.txt\n")
    (root / "constraints.txt").write_text("pytest==8.3.5\n")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", str(int(install)))
    monkeypatch.setattr(depvolume, "inspect", lambda *_: (True, "generation"))
    monkeypatch.setattr(depvolume, "ready", lambda *_: cached)
    monkeypatch.setattr(depvolume, "remember", lambda *_: None)
    calls = []

    def installer(*args, **kwargs):
        calls.append(args)
        return 0, b"", False

    monkeypatch.setattr(isolated, "_detached", installer)
    original = wheelset.command
    observed = []

    def command(key, specs):
        observed.append(specs)
        return original(key, specs)

    monkeypatch.setattr(wheelset, "command", command)
    ex = isolated.Exec(root, None)
    ran = {}
    volume, _ = depinstall.prepare(ex, "python", ".", True, ran, None, review_runner="pytest")
    assert observed == [["-c pytest==8.3.5", "idna", "pytest"]]
    assert bool(volume) == (install or cached)
    assert len(calls) == int(install and not cached)
    assert ("dependency_problem" in ran) == (not install and not cached)


def test_session_reuses_large_readonly_sources_and_cleans_up(repo, runtime, monkeypatch):
    import os
    from contextlib import contextmanager
    root, _ = repo
    events = []

    @contextmanager
    def stage(rt, image, blob):
        assert blob
        events.append("start")
        try:
            yield "review-source"
        finally:
            events.append("end")

    def execute(rt, args, *other):
        assert "review-source:/input:ro" in args and "none" in args
        events.append("run")
        return 1, b"", False

    monkeypatch.setattr(isolated, "_source_volume", stage)
    monkeypatch.setattr(isolated, "_detached", execute)
    files = {"repo/test_large.py": os.urandom(600_000)}
    with checks.session():
        ex = checks._executor(root)
        for name in ("test_a", "test_b"):
            ex.run(op="review_test", plan={"package": True, "selector": name}, imports=[],
                   snippet="", extra_files=files)
        assert events == ["start", "run", "run"]
    assert events[-1] == "end"


@pytest.mark.parametrize("reason,label", [
    ("missing_git", "requires Git"), ("collection_failed", "collection failed"),
    ("setup_failed", "setup failed"), ("skipped", "skipped by the project"),
])
def test_review_distinguishes_setup_gaps(repo, runtime, monkeypatch, reason, label):
    root, base = repo
    path = "test_cost.py"
    (root / path).write_text("def test_cost(): assert True\n")
    row, = checks.inspect(root, base=base, files=[path])
    data = {"reached": False, reason: True, "message": "private output"}
    monkeypatch.setattr(isolated.Exec, "run", lambda *a, **kw: {"ok": True, "result": {"data": data}})
    result = checks.run(root, base=base, check=row)
    assert result["state"] == "untested" and label in result["gap"]
    assert "private output" not in str(result)
