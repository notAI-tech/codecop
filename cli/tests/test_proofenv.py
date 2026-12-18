"""Package setup memory must not act as a cache of proof outcomes."""
import json
from types import SimpleNamespace

import pytest

from codecop import depinstall, depvolume, exec as X, nodedeps, proofenv


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CODECOP_CONFIG", raising=False)
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "checkout"
    folder = root / "api"
    folder.mkdir(parents=True)
    (folder / "app.py").write_text("def shipping(cost): return cost")
    (folder / "other.py").write_text("def unrelated(): pass")
    (folder / "requirements.txt").write_text("idna")
    (folder / "requirements-dev.txt").write_text("pytest")
    return root


def _try(root, *, fail_runtime=True, fail_dev=False, problem="", profile=None):
    ex = X.Exec(root, None)
    if profile:
        ex.st.update(profile)
    built = {"base": "api", "lang": "python", "target": "app.py"}
    calls = []

    def attempt():
        dev = built.get("dev", False)
        calls.append(dev)
        if (dev and fail_dev) or (not dev and fail_runtime):
            return {"code": "dependency_missing"}
        return {"ok": True, "ran": {"dependency_problem": problem},
                "result": {"data": {"examples": [{"old": {"text": "7"}}]}}}

    proofenv.baseline(ex, built, attempt)
    return calls


def test_setup_per_target_and_manifest(project):
    root = project
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False, True]
    assert "development" in proofenv.setup_context(root, "api/app.py")
    assert not proofenv.setup_context(root, "api/other.py")
    (root / "api/app.py").write_text("def shipping(cost): return cost + 1")
    assert _try(root) == [True]  # rerun the changed code directly with the known setup
    assert _try(root, profile={"image": "example:2"}) == [False, True]
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False, True]
    (root / "api/requirements-dev.txt").write_text("pytest==8")
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False, True]
    assert _try(root, fail_runtime=False, fail_dev=True) == [True, False]
    assert "development" not in proofenv.setup_context(root, "api/app.py")
    assert _try(root, fail_runtime=False) == [False]


def test_skip_failed_incomplete_or_disabled(project, monkeypatch):
    root = project
    assert _try(root, fail_dev=True) == [False, True]
    assert _try(root, problem="install unavailable") == [False, True]
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False, True]
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "0")
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False]
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "hosted")
    assert not proofenv.setup_context(root, "api/app.py")
    assert _try(root) == [False, True]


def test_stored_profile_cannot_inject_prompt_or_commands(project):
    root = project
    index = proofenv._path(root, "api/app.py")
    _try(root)
    record = json.loads(index.read_text())
    assert set(record) == {"identity", "profile"}
    for corrupt in ("[3]", "{", json.dumps({**record, "profile": "arbitrary text"})):
        index.write_text(corrupt)
        assert not proofenv.setup_context(root, "api/app.py")
        assert _try(root) == [False, True]


def _volume(monkeypatch):
    volumes = {}
    def run(args, timeout):
        name = args[-1]
        if args[2] == "create":
            volumes[name] = dict(part.split("=", 1) for part in args if "=" in part)
        return SimpleNamespace(returncode=int(name not in volumes), stdout=json.dumps([{"Labels": volumes.get(name)}]))
    monkeypatch.setattr(X, "runtime", lambda: "podman")
    monkeypatch.setattr(X, "_sh", run)
    monkeypatch.setattr(nodedeps.stage, "_sh", run)
    return volumes


def test_verify_install_generation_and_rebuild_after_prune(project, monkeypatch):
    volumes = _volume(monkeypatch)
    calls = []
    def install(*args, **kwargs):
        calls.append(1)
        return int(len(calls) == 1), b"", False
    monkeypatch.setattr(X, "_detached", install)

    def scan():
        ex = X.Exec(project, project.parent / "out")
        depinstall.install(ex, "sample", "image", ["setup"], {}, "pip")
        return ex.summary["installs"]

    assert [scan(), scan(), scan()] == [1, 1, 0]
    assert len(calls) == 2
    audit = (project.parent / "out" / X.AUDIT_FILE).read_text().splitlines()
    assert json.loads(audit[-1])["network"] == "none"
    volumes.clear()
    assert scan() == 1
    assert scan() == 0
    depvolume.receipt("sample").write_text("broken")
    assert scan() == 1
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "job")
    assert scan() == 1
    assert "codecop.generation" not in volumes["sample"]


def test_node_index_cannot_outlive_volume(project, monkeypatch):
    volumes = _volume(monkeypatch)
    monkeypatch.setattr(nodedeps.stage, "copy", lambda *args: (True, ""))
    monkeypatch.setattr(nodedeps.stage, "install", lambda *args: (True, "", 1))
    (project / "package.json").write_text('{"dependencies":{"example":"1"}}')
    def scan():
        ex = X.Exec(project, None)
        nodedeps.prepare(ex, project)
        return ex.summary["installs"]
    assert [scan(), scan()] == [1, 0]
    for labels in volumes.values():
        labels["codecop.generation"] = "a" * 32
    assert [scan(), scan()] == [1, 0]


def test_unlabelled_package_volume_is_replaced_without_trusting_or_overwriting_it(project, monkeypatch):
    volumes = _volume(monkeypatch)
    volumes["legacy"] = {"codecop": "1"}
    calls = []
    monkeypatch.setattr(X, "_detached", lambda *a, **kw: (calls.append(a) or 0, b"", False))
    ex = X.Exec(project, None)

    def install():
        volume = depvolume.package_name("legacy")
        assert volume == "legacy-managed"
        depinstall.install(ex, volume, "image", ["setup"], {}, "cargo")

    ex.st["install"] = False
    with pytest.raises(ValueError, match="disabled"):
        install()
    assert not calls and list(volumes) == ["legacy"]
    ex.st["install"] = True
    install()
    assert volumes["legacy"] == {"codecop": "1"} and len(calls) == 1
    ex.st["install"] = False
    del volumes["legacy"]
    install()
    assert len(calls) == 1
    volumes["legacy-managed"]["codecop.generation"] = "a" * 32
    with pytest.raises(ValueError, match="disabled"):
        install()
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "job")
    assert depvolume.package_name("legacy") == "legacy"
