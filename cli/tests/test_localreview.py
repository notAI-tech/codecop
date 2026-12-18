"""The default review and GitHub preview use the same local proof inventory."""
import pytest

from codecop.proofs import again, change, expectremote, github, hostedsizes, localreview, run, store, tenant


def git(root, *args):
    return change.git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = (tmp_path / "app").resolve()
    root.mkdir()
    git(root, "init", "-qb", "main")
    (root / "codecop.toml").write_text('[discover]\ndefault_engine="sqlite"\n[prove]\nci_sizes_max=0\nagent_pick=true\n')
    (root / "schema.sql").write_text("CREATE TABLE orders(id int primary key, user_id int, total int);")
    git(root, "add", ".")
    git(root, "commit", "-qm", "initial")
    git(root, "checkout", "-qb", "feature")
    (root / "job.py").write_text(
        'import re\n'
        'def valid(x): return re.search("(a+)+$", x)\n'
        'def run(cur):\n    for uid in range(500):\n'
        '        cur.execute("SELECT total FROM orders WHERE user_id = ?", (uid,))\n')
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "on")
    return root


def forbid(*args, **kwargs):
    pytest.fail("Unexpected execution or remote access")


def test_dirty_inspection_is_local_and_selection_is_exact(project, monkeypatch):
    root = project
    for module, name in ((tenant, "settle"), (again, "time_pattern"), (hostedsizes, "measure"),
                         (expectremote.Console, "entries"), (expectremote.Console, "exceptions")):
        monkeypatch.setattr(module, name, forbid)
    expectremote.attach(root, object())
    original = run.run_states
    monkeypatch.setattr(run, "run_states", forbid)
    try:
        doc, found, settings, _ = localreview.collect(root, "main")
        assert expectremote.of(root) is not None
        assert doc["change"]["dirty"] and found["change"]["files"][0]["untracked"]
        assert settings["sizes_where"] == "local"
        loop = next(it for it in doc["items"] if it["kind"] == "loop")
        assert localreview.runnable(loop)
        assert any(it["kind"] == "query" for it in doc["items"])
        assert store.load(root) == []
        with pytest.raises(ValueError):
            localreview.collect(root, "main", selected=[loop["id"], "bad"])
        with pytest.raises(ValueError):
            localreview.collect(root, "main", selected=None)
        with pytest.raises(ValueError, match="clean"):
            github.collect(root, "main", False, inspection=True)
        monkeypatch.setattr(run, "run_states", original)
        selected = [loop["id"]]
        doc, _, _, _ = localreview.collect(root, "main", selected=selected)
        assert {r["item"] for r in store.load(root)} == set(selected)
        assert all(r["at"]["dirty"] for r in store.load(root))
        assert doc["coverage"]["strip"] == {k: doc["strip"][k] for k in doc["coverage"]["strip"]}
        monkeypatch.setattr(run, "run_states", forbid)
        localreview.collect(root, "main", selected=selected)
    finally:
        expectremote.attach(root, None)


def test_github_inspection_never_runs_checks(project, monkeypatch):
    git(project, "add", ".")
    git(project, "commit", "-qm", "orders")
    monkeypatch.setattr(run, "run_states", forbid)
    monkeypatch.setattr(tenant, "settle", forbid)
    doc, _, files, _ = github.collect(project, "main", True, inspection=True)
    assert not files and "scan_results" in doc and not doc["change"]["dirty"]
    with pytest.raises(ValueError):
        github.collect(project, "main", False, inspection=True, verify=True)


def test_linked_sources_excluded(project, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text('raise AssertionError("outside")')
    (project / "link.py").symlink_to(outside)
    git(project, "add", "link.py")
    (project / "untracked.py").symlink_to(outside)
    doc, found, _, _ = localreview.collect(project, "main")
    assert set(found["change"]["excluded"]) == {"link.py", "untracked.py"}
    assert "link.py" not in found["ctx"]["resolved"]
    assert "outside" not in str(doc)
    assert {f["path"] for f in doc["change"]["files"]} == {"job.py"}


def test_cached_render_only_never_installs(tmp_path, monkeypatch):
    from codecop import uirender
    from codecop.uirender import stage
    monkeypatch.setattr(stage.X, "runtime", lambda: "podman")
    monkeypatch.setattr(stage, "install", forbid)
    monkeypatch.setattr(stage, "build_source", forbid)
    monkeypatch.setattr(stage.N, "load", forbid)
    monkeypatch.setattr(stage, "_index", lambda *a: {})
    (tmp_path / "package-lock.json").write_text("{}")
    (tmp_path / "package.json").write_text("{}")
    assert stage.prepare(tmp_path, uirender.settings({"cache_only": True}))["reason"] == "dependencies_not_cached"


def test_selected_query_never_pulls_image(project, monkeypatch):
    from codecop.engines import base
    seen = []

    def missing(image, *, pull):
        seen.append((image, pull))
        return False, ""

    monkeypatch.setattr(base, "image_ready", missing)
    monkeypatch.setattr(run, "run_states", forbid)
    item = {"id": "query", "kind": "query", "fingerprint": "fp", "must_show": ["same rows"]}
    doc = {"items": store.apply([item], [], project)}
    found = {"change": {"dirty": True}, "ctx": {"sites": {"query": {"site": {"engine": "postgres"}}}}}
    st = {"only_codecop_proof": False, "ci_run_max": 1, "ci_sizes_max": 1}
    localreview.verify_missing(project, doc, found, st, {}, selected={"query"})
    assert seen and not seen[0][1]
    assert doc["local_gaps"] == ["Local database sandbox image unavailable (1)"]


def test_auto_reads_do_not_measure_or_cross_revision(project, monkeypatch):
    from codecop.proofs import push
    monkeypatch.setattr(localreview, "_database_images", forbid)
    doc, _, _, _ = localreview.collect(project, "main", read_only_checks=True)
    record, = store.load(project)
    assert record["kind"] == "loop" and record["basis"] == "read"
    assert record["at"]["review_key"] == doc["change"]["review_key"]
    doc, _, _, _ = localreview.collect(project, "main")
    assert any(p.get("record") == record["id"] for it in doc["items"] for p in it["proof"])
    # Same function fingerprint, changed surrounding input.
    (project / "notes.txt").write_text("local edit")
    doc, _, _, _ = localreview.collect(project, "main")
    assert not any(p.get("record") == record["id"] for it in doc["items"] for p in it["proof"])
    git(project, "add", ".")
    git(project, "commit", "-qm", "orders")
    doc, _, _, _ = localreview.collect(project, "main", read_only_checks=True)
    body, files = push.payload(doc, store.load(project), repo="org/repo", branch="feature", pr_number=2)
    assert not files
    clean, = body["records"]
    assert not clean["at"]["dirty"] and clean["id"] != record["id"]
    assert clean["id"] in {p.get("record") for i in body["list"]["items"] for p in i["proof"]}


def test_auto_reads_never_run_screens_or_queries_including_new_profile(project, monkeypatch):
    from codecop.proofs import sandbox
    monkeypatch.setattr(sandbox, "prove_query", forbid)
    monkeypatch.setattr(run, "_sizes", forbid)
    monkeypatch.setattr(run, "_screen", forbid)
    monkeypatch.setattr(localreview, "_database_images", forbid)
    (project / "Orders.tsx").write_text("export function Orders() {return <button>Orders</button>}\n")
    doc, _, _, _ = localreview.collect(project, "main", read_only_checks=True)
    assert {"screen", "query"} <= {i["kind"] for i in doc["items"]}


@pytest.mark.parametrize("has_driver", [False, True])
def test_auto_sqlite_keeps_comparison_when_sizing_unavailable(project, monkeypatch, has_driver):
    from codecop.engines import base
    from codecop.proofs import sizes

    config = project / "codecop.toml"
    config.write_text(config.read_text().replace("ci_sizes_max=0", "ci_sizes_max=1"))
    source = project / "job.py"
    source.write_text('import sqlite3\ndef report(conn):\n    return conn.execute("SELECT total FROM orders WHERE user_id = 1").fetchall()\n')
    git(project, "add", ".")
    git(project, "commit", "-qm", "original")
    source.write_text(source.read_text().replace("user_id = 1", "user_id = 1 ORDER BY total"))
    monkeypatch.setattr(sizes, "postgres_too", lambda root: has_driver)
    monkeypatch.setattr(run, "_sizes", forbid)
    monkeypatch.setattr(tenant, "settle", forbid)
    monkeypatch.setattr(hostedsizes, "measure", forbid)
    seen = []

    def missing(image, *, pull):
        seen.append((image, pull))
        return False, ""

    monkeypatch.setattr(base, "image_ready", missing)
    doc, _, _, _ = localreview.collect(project, "HEAD")
    assert not seen and not store.load(project)
    query, = [it for it in doc["items"] if it["kind"] == "query"]
    with pytest.raises(ValueError):
        localreview.collect(project, "HEAD", auto=True, selected=[query["id"]])
    doc, _, _, _ = localreview.collect(project, "HEAD", auto=True)
    query, = [it for it in doc["items"] if it["kind"] == "query"]
    assert {p["state"] for p in query["proof"] if p["status"] == "shown"} == {"same rows", "reads no more"}
    assert bool(seen) == has_driver and all(not pull for _, pull in seen)
    expected = "PostgreSQL image unavailable for query sizing" if has_driver else "SQLite does not support the query sizing check"
    assert doc["local_gaps"] == [expected + " (1)"]
    monkeypatch.setattr(run, "run_states", forbid)
    localreview.collect(project, "HEAD", auto=True)


def test_auto_honors_zero_and_screen_policy(project, monkeypatch):
    (project / "Orders.tsx").write_text("export function Orders() {return <button>Orders</button>}\n")
    monkeypatch.setattr(run, "run_states", forbid)
    monkeypatch.setattr(localreview, "_database_images", forbid)
    monkeypatch.setenv("CODECOP_EXEC_FORK", "1")
    with (project / "codecop.toml").open("a") as f:
        f.write("ci_run_max=0\n")
    doc, _, _, _ = localreview.collect(project, "main", auto=True)
    assert any("Verification limit" in gap for gap in doc["local_gaps"])
    assert "Rendering disabled for fork changes (1)" in doc["local_gaps"]
