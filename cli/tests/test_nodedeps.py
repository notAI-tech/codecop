"""Resolve Node dependencies from trusted installer inputs and a repository manifest."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from codecop import nodedeps as N


@pytest.fixture()
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({
        "name": "example", "scripts": {"preinstall": "exit 7"}, "dependencies": {"example": "^1.0.0"},
        "devDependencies": {"test-example": "~1.2.3"},
    }))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    monkeypatch.setenv("CODECOP_CONFIG", "")
    monkeypatch.setenv("CODECOP_UI_NPMRC", "")
    monkeypatch.setenv("CODECOP_NPMRC_FILE", "")
    monkeypatch.setattr(N.X, "runtime", lambda: "podman")
    monkeypatch.setattr(N.stage, "_sh", lambda *args: SimpleNamespace(returncode=0))
    copies, installs = [], []

    def copy(rt, vol, key, base, keep, st, rewrite):
        copies.append(([str(p) for p in keep], json.loads(rewrite["package.json"])))
        return True, ""

    def install(rt, vol, key, manager, st, xst, rc):
        installs.append((manager, rc["source"]))
        return True, "", 1.0

    monkeypatch.setattr(N.stage, "copy", copy)
    monkeypatch.setattr(N.stage, "install", install)
    return N.X.Exec(root, tmp_path / "out"), root, copies, installs


@pytest.mark.parametrize(("lock", "manager"), N.stage.LOCKFILES)
def test_cache(project, lock, manager):
    ex, root, copies, installs = project
    (root / lock).write_text("{}")
    (root / ".npmrc").write_text("registry=https://example.invalid")
    assert not N.needs_dev_retry(root)
    first = N.identity(root)
    v = N.prepare(ex, root)
    assert N.prepare(ex, root) == v
    assert installs == [(manager, "")]
    assert copies[0][0] == ["package.json", lock]
    assert "scripts" not in copies[0][1]
    assert "devDependencies" in copies[0][1]
    (root / lock).write_text('{ "updated": true }')
    assert N.identity(root) != first and N.prepare(ex, root) != v
    assert ex.summary["installs"] == 2


def test_private_registry(project, monkeypatch):
    ex, root, copies, installs = project
    first = N.prepare(ex, root)
    rc = root.parent / "private.npmrc"
    rc.write_text("@example:registry=https://example.invalid\n//example.invalid/:_authToken=dummy-value")
    monkeypatch.setenv("CODECOP_NPMRC_FILE", str(rc))
    assert N.prepare(ex, root) != first
    assert installs == [("npm", ""), ("npm", "local")]
    assert "dummy-value" not in str(copies)
    assert "dummy-value" not in (ex.out_dir / N.X.AUDIT_FILE).read_text()


def test_no_lock(project):
    ex, root, copies, installs = project
    doc = json.loads((root / "package.json").read_text())
    doc["packageManager"] = "pnpm@10.1.0"
    (root / "package.json").write_text(json.dumps(doc))
    N.prepare(ex, root)
    assert installs == [("pnpm", "")]
    assert N.needs_dev_retry(root)
    N.prepare(ex, root, dev=True)
    assert "devDependencies" in copies[-1][1]
    assert "devDependencies" not in copies[-2][1]


def test_no_lock_bypass(project, monkeypatch):
    ex, root, copies, installs = project
    (root / "package-lock.json").write_text("{}")
    monkeypatch.setattr(N.stage, "install", lambda *args: (False, "401", 1))
    with pytest.raises(ValueError, match="CODECOP_NPMRC_FILE"):
        N.prepare(ex, root)
    assert len(copies) == 1


def test_guardrails(project):
    ex, root, copies, installs = project
    ex.st["install"] = False
    with pytest.raises(ValueError, match="disabled"):
        N.prepare(ex, root)
    ex.st["install"] = True
    ex.level = "snippets"
    with pytest.raises(ValueError, match="functions"):
        N.prepare(ex, root)
    ex.level = "functions"
    (root / "package.json").write_text('{"dependencies":{"example":"file:/tmp"}}')
    with pytest.raises(ValueError, match="path"):
        N.prepare(ex, root)
    (root / "yarn.lock").symlink_to(root / "package.json")
    with pytest.raises(ValueError, match="link"):
        N.prepare(ex, root)
    assert not copies and not installs


def test_overrides():
    doc = {"dependencies": {"example": "^1"}, "pnpm": {"onlyBuiltDependencies": ["example"]},
           "overrides": {"example": {"other": "npm:@scope/replacement@2"}}}
    assert "pnpm" not in json.loads(N._manifest(doc))
    doc["overrides"]["example"]["other"] = "git+https://example.invalid"
    with pytest.raises(ValueError, match="non-registry"):
        N._manifest(doc)
