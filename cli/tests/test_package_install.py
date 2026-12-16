"""Package installation policy and handoff to the offline proof."""
import base64
import gzip
import json
import zlib

import pytest

from codecop import exec as X, generalpackage, godeps, wheelset


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    monkeypatch.setattr(X, "runtime", lambda: "docker")
    monkeypatch.setattr(X, "_sh", lambda *a: None)
    calls = []

    def run(rt, args, name, timeout_s, env=None):
        calls.append((args, env))
        return 0, b"", False

    monkeypatch.setattr(X, "_detached", run)
    return X.Exec(tmp_path, tmp_path / "out"), tmp_path, calls


def test_python_cache_and_private_index(project):
    ex, root, calls = project
    ex.st["index_url"] = "https://example:dummy-value@example.org/simple"
    (root / "requirements.txt").write_text("idna>=3\n-c pins.txt")
    (root / "app.py").write_text("import idna")
    changed = root / "pins.txt"
    changed.write_text("idna==3.10")
    ld = {"function_at": "app.py:1"}
    before = generalpackage.source_identity(root, ld)
    cache = wheelset.prepare(ex, root)
    args, env = calls[-1]
    assert "dummy-value" not in str(args) + (ex.out_dir / X.AUDIT_FILE).read_text()
    assert env["CODECOP_PIP_INDEX"] == ex.st["index_url"]
    assert json.loads(zlib.decompress(base64.b64decode(args[-1]))) == ["-c idna==3.10", "idna>=3"]
    assert cache == wheelset.prepare(ex, root)
    changed.write_text("idna==3.11")
    assert cache != wheelset.prepare(ex, root)
    assert before != generalpackage.source_identity(root, ld)


def test_go_install_inputs_and_vendor(project, monkeypatch):
    ex, root, calls = project
    (root / "go.mod").write_text("module example.org/a\nrequire example.org/b v1.0.0")
    sums = root / "go.sum"
    sums.write_text("test sum\n" * 15000)
    monkeypatch.setenv("CODECOP_EXEC_GO_PROXY", "https://example:dummy-value@example.org")
    cache = godeps.prepare(ex, root)
    args, env = calls[-1]
    assert "dummy-value" not in str(args) + (ex.out_dir / X.AUDIT_FILE).read_text()
    assert env["CODECOP_GO_PROXY"].endswith("example.org")
    assert gzip.decompress(base64.b64decode(args[-1])) == sums.read_bytes()
    sums.write_text("new")
    assert cache != godeps.prepare(ex, root)
    (root / "vendor").mkdir()
    (root / "vendor/modules.txt").touch()
    assert godeps.prepare(ex, root) == ("", "")
    assert len(calls) == 2


@pytest.mark.parametrize("enabled,limit", [(False, 3), (True, 0)])
def test_no_install_when_disabled_or_over_budget(project, enabled, limit):
    ex, root, calls = project
    ex.st.update(install=enabled, max_runs=limit)
    (root / "requirements.txt").write_text("idna")
    ex.run(op="diff_pair", plan={"package": True}, snippet="", imports=["idna"], package_base=".")
    assert len(calls) == int(not enabled)
    if calls:
        assert "none" in calls[0][0] and "/cache" not in str(calls[0][0])


def test_dev_retry_preserves_environment_for_repair(project, monkeypatch):
    ex, root, calls = project
    (root / "app.py").write_text("import idna")
    (root / "requirements-dev.txt").write_text("idna==3.10")
    attempts = []

    def attempt(**kwargs):
        attempts.append(kwargs["dev"])
        return {"ok": True} if attempts[-1] else {"code": "dependency_missing"}

    monkeypatch.setattr(ex, "run", attempt)
    built = dict(lang="python", package={"before": {}, "after": {}}, target="app.py", old="", imports=[], base=".", log=None)
    for tag in ("before", "after"):
        assert generalpackage.execute(ex, built, tag, {}, "test")["ok"]
    assert attempts == [False, True, True]


@pytest.mark.parametrize("failure", [b"conflict", b"unavailable", b"auth"])
def test_source_only_dev_retry_keeps_runtime_and_pins(project, monkeypatch, failure):
    ex, root, _ = project
    (root / "pyproject.toml").write_text("""
[project]
dependencies = ["runtime"]
[dependency-groups]
dev = ["report_tool", "helper", "pytest", "runtime>=1"]
""")
    (root / "uv.lock").write_text("""
[[package]]
name = "runtime"
version = "1"
sdist = {url = "https://example.org/runtime.tar.gz"}
[[package]]
name = "report-tool"
version = "2"
sdist = {url = "https://example.org/report.tar.gz"}
[[package]]
name = "helper"
version = "3"
sdist = {url = "https://example.org/helper.tar.gz"}
wheels = [{url = "https://example.org/helper.whl"}]
""")
    attempts = []

    def install(ex, volume, image, cmd, *args, **kwargs):
        attempts.append(json.loads(zlib.decompress(base64.b64decode(cmd[-1]))))
        return (1, failure, False) if len(attempts) == 1 else (0, b"", False)

    monkeypatch.setattr(wheelset, "install", install)
    if failure == b"auth":
        with pytest.raises(ValueError, match="credentials"):
            wheelset.prepare(ex, root, dev=True)
        assert len(attempts) == 1
    else:
        wheelset.prepare(ex, root, dev=True)
        assert len(attempts) == 2
        assert attempts[1] == ["-c helper==3", "-c report-tool==2", "-c runtime==1",
                               "helper", "pytest", "runtime", "runtime>=1"]
        assert set(attempts[0]) - set(attempts[1]) == {"report_tool"}
        assert "source_only_dev_roots_skipped" in (ex.out_dir / X.AUDIT_FILE).read_text()
