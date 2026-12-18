"""Commit visibility and stale evidence across branches, worktrees and rewrites."""

import pytest

from codecop import changecontext, statedir
from codecop.archmap import knowledge, progressive
from codecop.proofs.change import git, sha_of


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    git(root, "init", "-qb", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.org")
    (root / "share.py").write_text("share = 1\n")
    (root / "mobile").mkdir()
    (root / "mobile/view.ts").write_text("readShares()\n")
    base = commit(root)
    git(root, "switch", "-qc", "feature")
    (root / "share.py").write_text("share = 2\n")
    (root / "test_share.py").write_text("def test_total(): pass\n")
    head = commit(root)
    return root, base, head


def commit(root):
    git(root, "add", ".")
    git(root, "commit", "-qm", "Update")
    return sha_of(root, "HEAD")


def rule(**kwargs):
    return dict(dict(id="share", area="Reports", area_id="reports", rule="Share",
                     before="One share", after="Two shares", before_at=["share.py:1"],
                     after_at=["share.py:1"], source="agent", paths=["mobile/view.ts"],
                     tests=["test_share.py::test_total"]), **kwargs)


def test_private_provisional_and_shared_after_merge(repo, tmp_path):
    root, base, head = repo
    knowledge.remember(root, base, head, [rule(passed=True, result="private"), rule(id="pending", source="candidate"),
                                             rule(id="author", publish=False, after="private annotation")])
    linked = tmp_path / "other"
    git(root, "worktree", "add", "-q", str(linked), "main")
    assert knowledge.shared_dir(root) == knowledge.shared_dir(linked)
    assert statedir.repo_dir(root) != statedir.repo_dir(linked)
    assert not knowledge.recall(linked, "HEAD", ["share.py"])
    assert knowledge.recall(root, head, ["mobile"]) == [rule()]
    assert "private" not in next((knowledge.shared_dir(root) / "knowledge").glob("*.json")).read_text()
    git(linked, "merge", "--no-ff", "--no-edit", "feature")
    assert knowledge.recall(linked, "HEAD", ["share.py"]) == [rule()]
    assert not knowledge.recall(linked, base, ["share.py"])
    assert not knowledge.recall(linked, "HEAD", ["unrelated.py"])
    assert "test_share.py::test_total" in changecontext.context(linked, goal="How are reports calculated?", remote=False)["text"]
    (linked / "share.py").write_text("share = 3\n")
    assert not knowledge.context(linked, ["share.py"], "")
    assert knowledge.recall(linked, head, ["share.py"]) == [rule()]


@pytest.mark.parametrize("operation", ["squash", "rebase"])
def test_default_branch_reconciliation_and_stale_tests(repo, operation):
    root, base, head = repo
    knowledge.remember(root, base, head, [rule()])
    git(root, "switch", "-qc", "sibling", base)
    git(root, "cherry-pick", "--no-commit", head)
    git(root, "commit", "-qm", "Identical but unrelated")
    assert not knowledge.recall(root, "HEAD", [])
    git(root, "switch", "-q", "main")
    (root / "README").write_text("Unrelated content")
    commit(root)
    if operation == "squash":
        git(root, "merge", "--squash", "feature")
        commit(root)
    else:
        git(root, "rebase", "main", "feature")
        git(root, "switch", "-q", "main")
        git(root, "merge", "--ff-only", "feature")
    assert knowledge.recall(root, "HEAD", []) == [rule()]
    (root / "test_share.py").write_text("def test_new(): pass\n")
    assert knowledge.recall(root, commit(root), []) == [rule(tests=[])]
    (root / "mobile/view.ts").write_text("readOther()\n")
    assert not knowledge.recall(root, commit(root), ["mobile"])
    assert knowledge.recall(root, "HEAD", ["share.py"]) == [rule(tests=[], paths=[])]
    (root / "share.py").write_text("share = 4\n")
    assert not knowledge.recall(root, commit(root), [])


def test_partial_squash_does_not_promote(repo):
    root, base, head = repo
    knowledge.remember(root, base, head, [rule()])
    git(root, "switch", "-q", "main")
    git(root, "checkout", head, "--", "share.py")
    assert not knowledge.recall(root, commit(root), [])


def test_newest_rule_wins_even_if_old_snapshot_is_rewritten(repo):
    root, base, head = repo
    knowledge.remember(root, base, head, [rule()])
    (root / "other.py").write_text("value = 1\n")
    latest = commit(root)
    replacement = rule(after="One item", after_at=["other.py:1"])
    knowledge.remember(root, head, latest, [replacement])
    (knowledge.shared_dir(root) / "knowledge" / f"{head}-{base}.json").touch()
    assert not knowledge.recall(root, latest, ["share.py"])
    assert knowledge.recall(root, latest, []) == [replacement]
    (root / "other.py").unlink()
    removed = commit(root)
    knowledge.remember(root, latest, removed, [rule(after_at=[], after="", before_at=["other.py:1"])])
    assert not knowledge.recall(root, removed, [])
    assert knowledge.recall(root, head, []) == [rule()]


def test_dirty_or_unsafe_sources_are_not_remembered(repo):
    root, base, head = repo
    (root / "share.py").write_text("dirty")
    knowledge.remember(root, base, head, [rule()])
    git(root, "restore", "share.py")
    knowledge.remember(root, base, head, [rule(after_at=["../outside:1"]), rule(after_at=["share.py:10"])])
    assert not knowledge.recall(root, head, [])
    knowledge.remember(root, base, head, [rule(tests=["../../bad.py::test_total"])])
    assert knowledge.recall(root, head, []) == [rule(tests=[])]


def test_linked_worktree_reads_traces_but_not_private_author_notes(repo, tmp_path):
    root, base, head = repo
    linked = tmp_path / "other"
    git(root, "worktree", "add", "-q", "--detach", str(linked), head)
    progressive.snapshot(root, dict(change=dict(base=base, commit=head),
        behavior=[dict(element="Private", after="Private note", after_at=["share.py:1"])]),
        callers=[(dict(name="GET /share", file="share.py", line=1),
                  [dict(name="share", file="share.py", lines=[1])])])
    assert "Private note" in progressive.context(root, "overview")
    text = progressive.context(linked, "overview")
    assert "GET /share" in text and "Private" not in text


def test_reparse_moved_settings_before_reusing_prior_identity(repo):
    from codecop.archmap import product

    root, _, base = repo
    file = root / "Settings.tsx"
    src = """const SearchRow = () => {
    return <Switch checked={settings.search} onCheckedChange={save} />
};"""
    file.write_text(src)
    first = commit(root)
    rows = product.analyze(root, base, first, {}, [])
    parsed = next(r for r in rows if r["source"] == "parsed")
    parsed["area"] = "Search preferences"
    knowledge.remember(root, base, first, rows)
    file.write_text("// Unrelated change\n" + src)
    second = commit(root)
    knowledge.remember(root, first, second, [])
    prior, = knowledge.recall(root, second, ["Settings.tsx"])
    assert prior["area"] == "Search preferences" and prior["after_at"] == ["Settings.tsx:3"]
    assert prior["id"] == parsed["id"] and prior["before"] == prior["after"]
    file.write_text(src.replace("settings.search", "settings.other"))
    third = commit(root)
    knowledge.remember(root, second, third, [])
    assert not knowledge.recall(root, third, ["Settings.tsx"])
