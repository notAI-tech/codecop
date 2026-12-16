"""One existing agent call, shared with future scans of the same checkout."""

from types import SimpleNamespace

from codecop import coverage, file_roles, rank
from codecop.archmap import base
from codecop.discover import discover


class Runner:
    def __init__(self, confidence="high"):
        self.calls = 0
        self.confidence = confidence

    def run(self, prompt, schema, root, **kw):
        self.calls += 1
        assert "fixtures.py" in prompt and "fakes.py" in prompt
        answers = [{"path": path, "role": "test", "confidence": self.confidence, "description": "Only test callers"}
                   for path in [".", "fixtures.py", "fakes.py", "app.py"]]
        return SimpleNamespace(output={"areas": answers}, cost_usd=0, duration_s=1, model="dummy")


def _project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "src"
    root.mkdir()
    for name in ["app", "fixtures", "fakes"]:
        (root / f"{name}.py").write_text('import sqlite3\ndb = sqlite3.connect(":memory:")\n'
                                        f'db.execute("select id from {name}")\n')
    (root / "tests.py").write_text("import fixtures\nimport fakes\n")
    return root


def test_batch_file_roles_repeat_and_invalidate(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    out = tmp_path / "out"
    inv = discover(root)
    assert coverage.repository(inv, [])["sites"] == 3
    runner = Runner()
    rank.classify_areas(inv, root, runner, out_dir=out)
    assert runner.calls == 1
    assert coverage.repository(inv, [])["sites"] == 1
    second = discover(root)
    assert file_roles.tests(second) == {"fixtures.py", "fakes.py"}
    assert not second["probes"]["missed"]
    assert coverage.repository(second, [], {"missed": [{"file": "fixtures.py", "line": 4}]})["sites"] == 1
    assert not file_roles.tests(discover(root, include=["fixtures.py", "tests.py"]))
    assert rank.classify_areas(second, root, None, out_dir=out)["asked"] == 0
    _, src = base.build(root, second, repo="demo")
    assert "app.py" in src.files and "fixtures.py" not in src.files
    (root / "service.py").write_text("import fixtures\n")
    assert file_roles.tests(discover(root)) == {"fakes.py"}
    with (root / "fakes.py").open("a") as f:
        f.write("def helper(): pass\n")
    changed = discover(root)
    assert not file_roles.tests(changed)
    assert set(file_roles.pending(changed)) == {"fakes.py"}


def test_low_confidence_and_directory_guess_never_hide_mixed_code(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    inv = discover(root)
    rank.classify_areas(inv, root, Runner("low"))
    assert not file_roles.tests(inv)
    assert coverage.repository(inv, [])["sites"] == 3
    assert coverage.repository(discover(root), [])["sites"] == 3


def test_agent_map_can_go_first_and_scan_reuses_decisions(tmp_path, monkeypatch):
    from codecop.archmap.cli import build_map
    root = _project(tmp_path, monkeypatch)
    runner = Runner()
    build_map(root, role_runner=runner)
    assert runner.calls == 1
    inv = discover(root)
    assert coverage.repository(inv, [])["sites"] == 1
    build_map(root, role_runner=runner)
    assert runner.calls == 1
