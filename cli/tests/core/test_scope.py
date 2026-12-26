from hashlib import sha256
import subprocess

from codecop_core.scope import snapshot
from codecop_core.scope import ref, fingerprint, default_base
import pytest
from codecop_core.contracts import Ref


def test_snapshot(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args]).decode().strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    src = tmp_path / "source file"
    dep = tmp_path / "dep"
    gone = tmp_path / "gone"
    src.write_bytes(b"a\nb\nc\n")
    dep.write_bytes(b"x\r\n")
    gone.write_bytes(b"gone")
    base = commit()
    src.write_bytes(b"A\nb\nC\n")
    gone.unlink()
    git("add", "-u")
    (tmp_path / "new").write_bytes(b"one\ntwo")
    (tmp_path / "link").symlink_to(src)
    working = snapshot(tmp_path, base, "working", branch="42")
    deleted, link, new, changed = working.files
    assert deleted.deleted and link.skipped and not link.sha256
    assert new.new and new.ranges == ((1, 2),)
    assert changed.ranges == ((1, 1), (3, 3))
    assert changed.sha256 == sha256(src.read_bytes()).hexdigest()
    refs = (ref(tmp_path, "dep", 1),)
    assert refs == (Ref("dep", 1, sha256(dep.read_bytes()).hexdigest()),)
    head = commit()
    git("switch", "-q", "--detach", base)
    pinned = snapshot(tmp_path, base, "committed", head, branch="42")
    assert pinned.files == working.files
    assert pinned.head == head and pinned.merge_base == base
    assert pinned.tree_hash == git("rev-parse", head + "^{tree}")
    src.write_bytes(b"unrelated")
    assert ref(tmp_path, "dep", 1) == refs[0]
    dep.write_bytes(b"x\n")
    assert ref(tmp_path, "dep", 1) != refs[0]
    assert pinned == snapshot(tmp_path, base, "committed", head, branch="42")
    for path in ("../outside", "keys/example", "/abs"):
        with pytest.raises(ValueError):
            ref(tmp_path, path, 1)
    (tmp_path / "private.key").write_bytes(b"synthetic")
    (tmp_path / "binary").write_bytes(b"a\0b")
    files = {f.path: f for f in snapshot(tmp_path, base, "working", branch="42").files}
    assert files["private.key"].skipped and not files["private.key"].sha256
    assert files["binary"].sha256 and not files["binary"].ranges
    assert files["binary"].skipped == "binary file"
    assert default_base(tmp_path) in (base, head)
    with pytest.raises(ValueError):
        snapshot(tmp_path, base, "committed", head)
    assert ref(tmp_path, src.name, 1, head).sha256 == changed.sha256
    before = fingerprint(tmp_path)
    (tmp_path / "large").write_bytes(b"x" * 3000000)
    assert fingerprint(tmp_path) != before
    assert any(f.skipped == "large file" for f in snapshot(tmp_path, base, "working", branch="42").files)
    first = snapshot(tmp_path, base, "working", branch="42")
    (tmp_path / "large").write_bytes(b"y" * 3000000)
    assert first != snapshot(tmp_path, base, "working", branch="42")


def test_branch_point_and_repetitive_ranges(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args]).decode().strip()

    def commit():
        git("add", "rows")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")

    git("init", "-q", "-b", "trunk")
    path = tmp_path / "rows"
    path.write_text("row\n" * 400)
    commit()
    base = git("rev-parse", "HEAD")
    git("switch", "-qc", "feature")
    for n in range(2):
        path.write_text("row\n" * 100 + str(n) + "\n" + "row\n" * 299)
        commit()
    assert default_base(tmp_path) == base
    pinned = snapshot(tmp_path, base, "committed")
    assert pinned.files[0].ranges == ((101, 101),)
    assert pinned.tree_hash == snapshot(tmp_path, base, "working").tree_hash
