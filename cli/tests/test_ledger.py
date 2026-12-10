"""The coverage ledger's data rules (ledger.py): a bad or other-version ledger is ignored and never crashes or is
overwritten by an older CLI; an unchanged file is carried, a changed one is read again."""

import json
import subprocess

import pytest

from codecop import ledger


def _repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("def a():\n    db.execute('select 1')\n")
    (root / "src" / "b.py").write_text("def b():\n    db.execute('select 2')\n")
    git = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "one"], check=True)
    head = subprocess.run(git[:3] + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    out = tmp_path / "out"
    out.mkdir()
    inv = {"repo": {"root": str(root), "commit": head}, "call_sites": [], "entry_points": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    return root, out, inv


ROWS = [{"id": "s1", "file": "src/a.py", "line": 2, "state": "nothing_to_gain", "measured": True},
        {"id": "s2", "file": "src/b.py", "line": 2, "state": "fixed", "measured": True}]
READS = {"hunt": {"ran": True, "files": {"src/a.py", "src/b.py"}}}


@pytest.mark.parametrize("case, ledger_text, edit, read, judged_files, changed, kept_text", [
    ("unchanged files carried", None, None, {"src/a.py", "src/b.py"}, {"src/a.py", "src/b.py"}, set(), False),
    ("a changed file is read again", None, "src/b.py", {"src/a.py"}, {"src/a.py"}, {"src/b.py"}, False),
    ("a corrupted ledger is ignored, then replaced", "{not json", None, {"src/a.py", "src/b.py"}, {"src/a.py", "src/b.py"}, set(), False),
    ("another shape is ignored, then replaced", '{"files": [1, 2]}', None, {"src/a.py", "src/b.py"}, {"src/a.py", "src/b.py"}, set(), False),
    ("a newer version is ignored and never overwritten",
     json.dumps({"kind": ledger.KIND, "schema_version": ledger.SCHEMA_VERSION + 1, "files": {}}), None, set(), set(), set(), True),
])
def test_ledger_carries_only_what_still_holds(tmp_path, case, ledger_text, edit, read, judged_files, changed, kept_text):
    root, out, inv = _repo(tmp_path)
    path = ledger.path_of(root)
    if ledger_text is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ledger_text)
        assert ledger.carried(out)["read"] == set()        # read as empty, no exception
    ledger.record(out, root, ROWS, READS, inv)
    if edit:
        (root / edit).write_text((root / edit).read_text() + "# edited\n")
    c = ledger.carried(out)
    assert c["read"] == read, case
    assert set(c["sites"]) == judged_files, case
    assert c["changed"] == changed, case
    assert (path.read_text() == ledger_text) is kept_text, case
    # recorded again (the scan's coverage, another engine): the files now hold the new hash, the changed ones stay counted
    ledger.record(out, root, ROWS, READS, inv)
    ledger.record(out, root, ROWS, READS, inv)
    assert ledger.recorded_changed(out) == changed, case


def _tree(root):
    import hashlib
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(root.rglob("*")) if ".git" not in p.relative_to(root).parts[:1]}


def test_scan_and_push_leave_the_repository_byte_identical(tmp_path):
    """A scanner never changes what it scans: a default scan and push write only to CodeCop's state dir. An earlier
    version's in-repository ledger is read (its files carried) and left byte for byte as it was."""
    from typer.testing import CliRunner
    from codecop import cli, statedir
    root, out, inv = _repo(tmp_path)
    ledger.record(out, root, ROWS, READS, inv)
    old = statedir.legacy_file(root, ledger.FILE)
    old.parent.mkdir()
    ledger.path_of(root).rename(old)        # where an earlier version kept it
    before = _tree(root)
    for args in (["scan", str(root), "--no-agent", "--no-upload", "--yes"], ["push", str(root), "--dry-run"]):
        got = CliRunner().invoke(cli.app, args, env={"COLUMNS": "200"})
        assert got.exit_code == 0, (args, got.output)
    assert _tree(root) == before
    assert set(json.loads(ledger.path_of(root).read_text())["files"]) >= {"src/a.py", "src/b.py"}, "the old ledger was read"
    assert (statedir.out_dir(root) / "inventory.json").exists()
