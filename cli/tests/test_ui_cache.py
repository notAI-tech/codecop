from codecop.proofs import change, elements, ui_cache


def commit(root):
    change.git(root, "add", ".")
    change.git(root, "-c", "user.email=test@example.org", "-c", "user.name=test", "commit", "-qm", "change")
    return change.sha_of(root, "HEAD")


def test_ui_cache_exact_reuse_and_dependency_invalidation(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    change.git(root, "init", "-q")
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    page = root / "app.tsx"
    page.write_text("""function Report(){
  const data = fetch('/v1/stats');
  return <Table title="Stats" data={data}/>;
}""")
    base = commit(root)
    handler = root / "stats.rs"
    handler.write_text('fn routes() { Router::new().route("/v1/stats", get(stats)) }\nasync fn stats() {}')
    commit(root)

    def current():
        return elements.inspect(root, change.read(root, base))

    first = current()
    assert ui_cache.stats()["full_searches"] == 2
    assert first["elements"][0]["status"] == "affected"
    assert current() == first
    assert ui_cache.stats()["reports"] == 1 and ui_cache.stats()["full_searches"] == 0
    # A newly added competing handler must invalidate even though it was absent from the first trace.
    extra = root / "other[1].rs"
    extra.write_text(handler.read_text().replace('get(stats)', 'get(other)').replace('fn stats', 'fn other'))
    assert not current()
    assert ui_cache.stats()["reports"] == 0 and ui_cache.stats()["full_searches"] == 2
    commit(root)
    assert not current()
    assert ui_cache.stats()["delta_files"] == 1 and not ui_cache.stats()["full_searches"]
    assert ui_cache.stats()["frontend_hits"] == 1
    extra.unlink()
    commit(root)
    # Exact first revision can recur as a different commit with identical tree.
    assert current() == first
    assert ui_cache.stats()["delta_files"] == 1
    (root / "renamed.tsx").write_text(page.read_text().replace('Stats', 'Updated'))
    page.unlink()
    commit(root)
    new = current()
    assert not ui_cache.stats()["frontend_hits"]
    assert any(row["label"] == "Updated" for row in new["elements"])
    assert not ui_cache.stats()["full_searches"]
    monkeypatch.setenv("CODECOP_FILE_CACHE", "off")
    assert current() == new and ui_cache.stats()["hits"] == 0


def test_no_dependency_search_when_only_docs_changed(tmp_path):
    assert not elements.inspect(tmp_path, {"files": [{"path": "docs/intro.md"}]})
    assert not ui_cache.stats()["full_searches"]
