"""Cross-process proof discovery reuse in a real checkout."""

import gzip
import os
import subprocess

import pytest

from codecop.proofs import items, store


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CODECOP_FILE_CACHE", raising=False)
    monkeypatch.setattr(items, "_INVENTORIES", {})
    root = tmp_path / "tree"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=test",
                                        "-c", "user.email=test@example.org", *args], cwd=root, text=True).strip()

    git("init", "-q")
    (root / "a.py").write_text("x = 1")
    (root / "package.json").write_text("{}")
    git("add", ".")
    git("commit", "-qm", "initial")
    return root, git


def test_repeat_and_privacy(repo):
    root, git = repo
    calls = []

    def build():
        calls.append(True)
        return {"call_sites": [{"line": 1}], "tables": [], "db_topology": "connection-secret", "probes": "probe-secret"}

    def read(config=None):
        return items._inventory(root, ["a.py"], config or {"key": "config-secret"}, build, git("rev-parse", "HEAD"))

    read()["call_sites"].clear()
    items._INVENTORIES.clear()
    assert read()["call_sites"] == [{"line": 1}]
    assert len(calls) == 1
    folder = store.folder(root) / "discovery"
    if os.name == "posix":
        assert not folder.stat().st_mode & 0o077
    path = folder / "inventory.json.gz"
    assert b"secret" not in gzip.decompress(path.read_bytes())
    read({"key": "different"})
    assert len(calls) == 2
    path.write_bytes(b"corrupt")
    items._INVENTORIES.clear()
    read()
    assert len(calls) == 3
    (root / "package.json").write_text('{"name":"new"}')
    git("commit", "-qam", "indirect dependency only")
    read()
    assert len(calls) == 4


def test_stale_revision_dirty_tree_and_opt_out(repo, monkeypatch):
    root, git = repo
    head = git("rev-parse", "HEAD")
    calls = []

    def build():
        calls.append(True)
        return {"call_sites": [], "tables": []}

    def read():
        items._inventory(root, ["a.py"], {}, build, head)

    read()
    extra = root / "new.py"
    extra.write_text("y = 2")
    read()
    extra.unlink()
    read()
    assert len(calls) == 2
    monkeypatch.setenv("CODECOP_FILE_CACHE", "off")
    read()
    assert len(calls) == 3
    monkeypatch.delenv("CODECOP_FILE_CACHE")
    git("commit", "--allow-empty", "-qm", "advance")
    read()
    assert len(calls) == 4


def test_edit_during_discovery_is_never_persisted(repo):
    root, git = repo
    head = git("rev-parse", "HEAD")

    def edit():
        (root / "package.json").write_text("[]")
        return {"call_sites": [], "tables": []}

    items._inventory(root, ["a.py"], {}, edit, head)
    assert not (store.folder(root) / "discovery" / "inventory.json.gz").exists()
    assert not items._INVENTORIES
