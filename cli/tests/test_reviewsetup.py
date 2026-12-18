"""Only learn a setup after the same isolated test actually passed."""
import subprocess

import pytest

from codecop import depvolume, exec as isolated, reviewchecks, reviewsetup
from codecop.archmap.knowledge import shared_dir


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    return root.resolve()


def _executor(project):
    ex = reviewchecks._executor(project)
    ex._review_image_id = "a" * 64
    return ex


def _check():
    return {"path": "tests/test_fixture.py", "runner": "pytest"}


def test_repair_validation_and_reuse(project, monkeypatch):
    calls = []

    def invoke():
        calls.append(ex._fixture_mount)
        return {"state": "test_passed"} if ex._fixture_mount else {"code": "missing_git"}

    monkeypatch.setattr(reviewsetup, "_git", lambda _: "git-tools")
    for i in range(2):
        ex = _executor(project)
        assert reviewsetup.run(ex, project, _check(), invoke)["state"] == "test_passed"
        assert not ex._fixture_mount
    assert calls == ["", "git-tools", "git-tools"]
    record, = (shared_dir(project) / "review-setups").iterdir()
    assert record.read_bytes() == b""
    ex = _executor(project)
    ex._review_image_id = "b" * 64
    reviewsetup.run(ex, project, _check(), invoke)
    assert calls[-2:] == ["", "git-tools"]
    (project / "requirements.txt").write_text("idna")
    ex = _executor(project)
    reviewsetup.run(ex, project, _check(), invoke)
    assert calls[-2:] == ["", "git-tools"]


@pytest.mark.parametrize("result", [{"state": "assertion_failed"}, {"code": "missing_git"}, {"code": "skipped"}])
def test_failed_retry_not_learned_or_repeated(project, monkeypatch, result):
    ex = _executor(project)
    calls = []

    def invoke():
        calls.append(ex._fixture_mount)
        return result if ex._fixture_mount else {"code": "missing_git"}

    monkeypatch.setattr(reviewsetup, "_git", lambda _: "git-tools")
    assert reviewsetup.run(ex, project, _check(), invoke) == result
    assert calls == ["", "git-tools"]
    assert not (shared_dir(project) / "review-setups").exists()


@pytest.mark.parametrize("reason", ["fork", "hosted", "custom_image", "limit", "unrelated"])
def test_no_unapproved_setup(project, monkeypatch, reason):
    ex = _executor(project)
    if reason == "fork":
        ex.level = "replay"
    if reason == "hosted":
        monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "restricted")
    if reason == "custom_image":
        ex.st["image"] = "custom"
    if reason == "limit":
        ex.runs = ex.st["max_runs"]
    monkeypatch.setattr(reviewsetup, "_git", lambda *_: pytest.fail("unexpected install"))
    result = {"code": "setup_failed" if reason == "unrelated" else "missing_git"}
    assert reviewsetup.run(ex, project, _check(), lambda: result) == result


@pytest.mark.parametrize("warm", [True, False])
def test_cache_only_git_requires_receipt(project, monkeypatch, warm):
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "0")
    monkeypatch.setattr(isolated, "runtime", lambda: "podman")
    monkeypatch.setattr(depvolume, "inspect", lambda *_: (True, "gen"))
    monkeypatch.setattr(depvolume, "ready", lambda *_: warm)
    monkeypatch.setattr(isolated, "_detached", lambda *_: pytest.fail("unexpected install"))
    ex = _executor(project)
    assert bool(reviewsetup._git(ex)) == warm
    assert not ex.st["install"]


@pytest.mark.parametrize("dropped,state", [(3, "passed"), (5, "untested")])
def test_exclude_unusable_inputs(project, monkeypatch, dropped, state):
    path = "cost.py"
    source = "def cost(n: int): return n * 2"
    (project / path).write_text(source)
    old = source.replace("2", "3")
    row, = reviewchecks._functions(path, old, source)
    monkeypatch.setattr(reviewchecks, "_before", lambda *_: old)
    monkeypatch.setattr(reviewchecks, "_execute", lambda *_: dict(state="no_difference_found", inputs=5, dropped=dropped))
    result = reviewchecks.run(project, base="HEAD", check=row)
    assert result["state"] == state
    if state == "passed":
        assert "0 of 2" in result["evidence"]


@pytest.mark.sandbox
def test_isolated_git_fixture(tmp_path):
    if isolated._hosted() or not isolated.runtime():
        pytest.skip("requires a local container runtime")
    project = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    if not isolated.allows(isolated.policy(project)["level"], "function"):
        pytest.skip("local policy disables test execution")
    path = "test_repo.py"
    source = """import subprocess, unittest, tempfile
class TestRepo(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        subprocess.run(["git", "init", "-q", self.folder.name], check=True)

    def test_init(self):
        self.assertTrue(subprocess.check_output(["git","-C",self.folder.name,"rev-parse","--git-dir"]).strip())
"""
    (project / path).write_text(source)
    row, = reviewchecks._functions(path, None, source)
    with reviewchecks.session():
        result = reviewchecks.run(project, base="HEAD", check=row)
        if result.get("code") in ("image_missing", "missing_git"):
            pytest.skip("requires stock local image and Git package cache or permitted install")
        assert result["state"] == "passed", result


def test_rule_files_are_literal_tracked_package_resources_only(project):
    (project / "src/pkg").mkdir(parents=True)
    (project / "src/pkg/app.py").write_text("""
from importlib import resources
def rules():
    return resources.files("pkg").joinpath("rules.toml").read_text()
def other():
    return resources.files("pkg").joinpath("untracked.toml").read_text()
def private():
    return resources.files("pkg").joinpath("secrets.toml").read_text()
""")
    for name in ("rules", "config", "secrets"):
        (project / f"src/pkg/{name}.toml").write_text("a=1")
    subprocess.run(["git", "-C", str(project), "add", "src"], check=True)
    (project / "src/pkg/untracked.toml").write_text("a=1")
    files = reviewchecks._sources(_executor(project), project, project)
    assert set(files) == {"repo/src/pkg/app.py", "repo/src/pkg/rules.toml"}


def test_most_inputs_unusable_prompts_investigation(project, monkeypatch):
    path = "cost.py"
    source = "def cost(n: int): return n * 2"
    (project / path).write_text(source)
    old = source.replace("2", "3")
    row, = reviewchecks._functions(path, old, source)
    monkeypatch.setattr(reviewchecks, "_before", lambda *_: old)
    monkeypatch.setattr(reviewchecks, "_execute", lambda *_: dict(state="differs", inputs=8874, dropped=8873, differed=1))
    result = reviewchecks.run(project, base="HEAD", check=row)
    assert result["state"] == "question" and "1 of 1" in result["evidence"]
    assert "real example" in result["detail"]


def test_nested_tests_can_read_a_referenced_tracked_schema(project):
    (project / "schemas").mkdir()
    (project / "pkg/tests").mkdir(parents=True)
    source = project / "pkg/tests/test_orders.py"
    source.write_text('from pathlib import Path\n' + "".join(
        f'Path(__file__).resolve().parents[2] / "schemas" / "{key}.schema.json"\n'
        for key in ("orders", "secrets", "untracked")))
    for key in ("orders", "unused", "secrets"):
        (project / f"schemas/{key}.schema.json").write_text("{}")
    subprocess.run(["git", "-C", str(project), "add", "."], check=True)
    (project / "schemas/untracked.schema.json").write_text("{}")
    files = reviewchecks._sources(_executor(project), project, project / "pkg")
    assert set(files) == {"repo/pkg/tests/test_orders.py", "repo/schemas/orders.schema.json", "repo/codecop-members.json"}


def test_setup_error_requires_an_actual_missing_git_executable():
    from codecop._test_sqlite import _missing_tool
    error = RuntimeError("missing git")
    assert not _missing_tool(error)
    error.__cause__ = FileNotFoundError(2, "missing", "git")
    assert _missing_tool(error) == "missing_git"
    error.__cause__ = FileNotFoundError(2, "missing", "jq")
    assert _missing_tool(error) == "missing_tool"
    error.__cause__ = FileNotFoundError(2, "missing", "data.csv")
    assert not _missing_tool(error)
    error.__cause__ = error
    assert not _missing_tool(error)
