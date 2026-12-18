import json
import subprocess
from types import SimpleNamespace

import pytest

from codecop import reviewprofile as profile
from codecop.archmap.knowledge import shared_dir


PLAN = {"files": ["tests/fixtures/orders.json"], "import_roots": ["src"]}
CHECK = {"path": "tests/test_app.py", "selector": "test_app", "runner": "pytest"}
PASS = {"state": "test_passed"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))

    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "user.name=T",
                        "-c", "user.email=t@example.org", *args], check=True)

    git("init", "-q")
    files = {"repo/src/app.py": b"value=2", "repo/tests/test_app.py": b"def test_app(): assert True"}
    for name, content in files.items():
        path = root / name[5:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    fixture = root / PLAN["files"][0]
    fixture.parent.mkdir()
    fixture.write_text('{"order":47}')
    (root / "private.json").write_text("{}")
    (root / "other.json").write_text('{"api_key":"never"}')
    (root / "huge.csv").write_bytes(b"x" * (1 + (1 << 20)))
    (root / "linked.json").symlink_to(fixture)
    git("add", ".")
    git("commit", "--no-gpg-sign", "-qm", "initial")
    ex = SimpleNamespace(root=root, st={"max_input_mb": 1}, _review_image_id="image1")
    return ex, files


def test_pass_reused_only_with_fresh_inputs(repo):
    ex, files = repo
    attempts = []

    def run(**opts):
        return profile.run(ex, ex.root, {**CHECK, **opts}, files, lambda f: attempts.append(f) or PASS)

    assert run(_setup=PLAN)["setup_used"] == "learned"
    assert run()["setup_used"] == "reused"
    assert run(_substitute=("src/app.py", b"old"))["setup_used"] == "reused"
    assert json.loads(attempts[0]["repo/codecop-members.json"]) == ["src"]
    assert attempts[0]["repo/tests/fixtures/orders.json"] == b'{"order":47}'
    saved, = (shared_dir(ex.root) / "test-profiles").iterdir()
    assert json.loads(saved.read_text())["plan"] == PLAN and "order\":" not in saved.read_text()
    assert run(selector="test_other") == PASS
    ex._review_image_id = "image2"
    assert run() == PASS
    ex._review_image_id = "image1"
    files["repo/src/app.py"] = b"changed"
    assert run() == PASS
    files["repo/src/app.py"] = b"value=2"
    (ex.root / "requirements.txt").write_text("pytest")
    assert run() == PASS
    (ex.root / "requirements.txt").unlink()
    (ex.root / PLAN["files"][0]).write_text("{}")
    assert run() == PASS and attempts[-1] is files
    saved.write_text("not-json")
    assert run() == PASS and len(attempts) == 9


def test_no_training_without_clean_success(repo):
    ex, files = repo
    check = {**CHECK, "_setup": PLAN}
    result = profile.run(ex, ex.root, check, files, lambda f: {"state": "assertion_failed"})
    assert result == {"state": "assertion_failed", "setup_used": "proposed"}
    assert profile.run(ex, ex.root, {**check, "_substitute": True}, files, lambda f: PASS)["setup_used"] == "proposed"
    (ex.root / "extra.txt").touch()
    assert profile.run(ex, ex.root, check, files, lambda f: PASS)["setup_used"] == "proposed"
    assert profile.run(ex, ex.root, CHECK, files, lambda f: PASS) == PASS


def test_reject_untrusted_and_unstaged_inputs(repo):
    ex, files = repo
    (ex.root / "untracked.json").write_text("{}")
    invalid = ["../orders.json", "other.json", "linked.json", "private.json", "huge.csv", "untracked.json",
               "src/app.py", ".env", "pytest.ini", "conftest.py", "pyproject.toml", "/tmp/orders.json"]
    plans = [{"files": [name]} for name in invalid]
    for plan in [*plans, {}, {"cmd": "true"}, {"files": "file"}, {"import_roots": ["tests/fixtures"]}, PLAN]:
        with pytest.raises(ValueError):
            profile.run(ex, ex.root, {**CHECK, "_setup": plan}, {"repo/tests/test_app.py": b""},
                        lambda _: pytest.fail("invalid plan attempted"))
    assert profile.validate(ex.root, PLAN) == PLAN
    assert profile.eligible(dict(CHECK, state="untested", code="missing_git"))
    assert not profile.eligible(dict(CHECK, state="failed", code="missing_git"))


def test_attempt_exceptions_do_not_trigger_a_retry(repo):
    ex, files = repo
    calls = []

    def fail(f):
        calls.append(f)
        raise ValueError()

    with pytest.raises(ValueError):
        profile.run(ex, ex.root, CHECK, files, fail)
    assert calls == [files]


def test_unavailable_or_changed_environment(repo, monkeypatch):
    ex, files = repo
    ex.pol = {"settings": {"index_url": "https://index.invalid"}}
    run = lambda **opts: profile.run(ex, ex.root, {**CHECK, **opts}, files, lambda f: PASS)
    assert run(_setup=PLAN)["setup_used"] == "learned"
    ex.pol["settings"]["index_url"] = "https://other.invalid"
    assert run() == PASS
    monkeypatch.setattr(profile, "shared_dir", lambda _: None)
    assert run() == PASS
    del ex._review_image_id
    assert run(_setup=PLAN)["setup_used"] == "proposed"
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "isolated")
    assert run() == PASS
    with pytest.raises(ValueError):
        run(_setup=PLAN)
    assert profile.data_name("cli/src/codecop/rules/example.toml")
    assert not profile.data_name("cli/codecop.toml")
