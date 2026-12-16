"""Scans, developer answers and agent notes share a checkout's SQLite knowledge."""
import sqlite3
from types import SimpleNamespace

import pytest

from codecop import learnings as L, learnmcp, statedir


def test_local_notes_shared_with_scan_and_agent_stay_out_of_upload_bundles(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    out = statedir.default_out(root)
    db = statedir.base() / "codecop.db"
    assert not L.Store(root, out).entries() and not db.exists()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE work(id INTEGER PRIMARY KEY)")
    conn.close()
    monkeypatch.setattr(L, "_git", lambda *args: (0, "ab" * 20))
    monkeypatch.setattr(L, "user_label", lambda _: "user:dev")
    stage = SimpleNamespace(learnings=L.asked(L.Store(root, out)))
    _, doc = learnmcp.write(stage, {"about": "table:orders", "text": "Orders arrive in batches.", "kind": "caveat"}, "codex")
    eid = doc["id"]
    scan = L.reader(root, out)
    assert scan.path_of(eid) == db
    assert scan.must(eid)["by"] == "agent:codex@dev"
    assert scan.must(eid)["source"]["commit"] == "ab" * 20
    assert scan.must(eid)["basis"] == "claimed"
    scan.accept(eid, by="user:dev")
    assert L.Store(root, None).must(eid)["history"][-1]["by"] == "user:dev"
    assert L.Store(root, out).must(eid)["basis"] == "user"
    assert L.bundle_section(root, out) is None
    assert not L.Store(tmp_path, statedir.default_out(tmp_path)).entries()
    assert not list(root.iterdir())


def test_local_notes_conflicting_revisions(tmp_path):
    out = statedir.default_out(tmp_path)
    st = L.Store(tmp_path, out)
    note, _ = st.add(kind="caveat", about="table:orders", text="Slow imports.", basis="sandbox", by="codecop")
    eid = note["id"]
    other = L.Store(tmp_path, out)
    other.revise(eid, by="user:person", text="Only on weekends.")
    with pytest.raises(L.Refused, match="Reload"):
        st.revise(eid, by="user:dev", text="Only on Mondays.")
    st.load()
    assert st.must(eid)["text"] == "Only on weekends."


def test_explicit_note_directories_and_hosted_seed_stay_separate(tmp_path, monkeypatch):
    out = statedir.default_out(tmp_path)
    st = L.Store(tmp_path, out, directory=tmp_path / "explicit")
    entry, _ = st.add(kind="caveat", about="table:orders", text="Slow imports.", basis="sandbox", by="codecop")
    assert st.path_of(entry["id"]).suffix == ".md"
    assert not L.Store(tmp_path, out).entries()
    monkeypatch.setenv("CODECOP_HOSTED", "1")
    assert L.Store(tmp_path, out).local is None
    monkeypatch.setenv(L.ENV_DIR, str(st.dir))
    assert L.Store(tmp_path, out).must(entry["id"])["text"] == "Slow imports."
