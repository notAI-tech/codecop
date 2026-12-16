import json

from codecop import db_topology, rank
from codecop.agent import AgentResult
from codecop.discover import discover


def test_scoped_driver_and_installed_alternative(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "app"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"dependencies": {
        "@vendor/sqlite3": "1", "mysql2": "1", "knex": "1", "redbean-node": "1"}}))
    (root / "database.ts").write_text("""
import sqlite from "@vendor/sqlite3"
import knex from "knex"
import { R } from "redbean-node"
const cfg = { client: sqlite }
R.setup(knex(cfg))
R.getCell("SELECT sqlite_version()")
""")
    (root / "orders.ts").write_text("""
import { R } from "redbean-node"
const order = R.findOne("orders", "id = ?", [9])
""")
    (root / "backend.test.ts").write_text('import mysql from "mysql2"\n')
    inv = discover(root)
    assert {s["engine"] for s in inv["call_sites"]} == {"sqlite"}
    assert {s["sink"] for s in inv["call_sites"]} == {"R.findOne", "R.getCell"}
    assert "mysql" in inv["engine_evidence"] and "sqlite" in inv["engine_evidence"]
    # Each package retains its own evidence, including the competing engine.
    (root / "other").mkdir()
    (root / "other/package.json").write_text('{"dependencies": {"mysql2": "1"}}')
    (root / "other/reports.ts").write_text('import mysql from "mysql2"\nmysql.query("select id from reports")')
    assert {s["file"]: s["engine"] for s in discover(root)["call_sites"]} == {
        "database.ts": "sqlite", "orders.ts": "sqlite", "other/reports.ts": "mysql"}


class Runner:
    def run(self, prompt, schema, root, **kwargs):
        assert "orders.py" in prompt and "mysql" in prompt and "sqlite" in prompt
        assert "connections" in schema["properties"]
        return AgentResult(output={"areas": [], "connections": [
            {"id": key, "engine": "sqlite", "confidence": "high", "evidence": "orders.py:1, database.py:2 (SQLite)", "description": "Uses sqlite"}
            for key in json.loads(prompt.split("Groups: ")[1])]})


def _project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "app"
    root.mkdir()
    (root / "database.py").write_text('import sqlite3\nconnect = sqlite3.connect("app.db")\n')
    (root / "orders.py").write_text('db.execute("SELECT id FROM orders")\n')
    (root / "pyproject.toml").write_text('[project]\ndependencies=["mysqlclient"]')
    return root


def test_agent_review_changes_next_discovery_only_and_rechecks_source(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    inv = discover(root)
    site = inv["call_sites"][0]
    assert site["engine"] == "mysql"
    rank.classify_areas(inv, root, Runner())
    assert site["engine"] == "mysql"  # keep the experiment's actual engine
    after = discover(root)
    assert after["call_sites"][0]["engine"] == "sqlite"
    assert not db_topology.pending(after)
    assert db_topology.pending(after, fresh=True)
    (root / "database.py").write_text('import sqlite3\nconnect = sqlite3.connect("other.db")\n')
    assert db_topology.pending(discover(root))
    assert discover(root)["call_sites"][0]["engine"] == "mysql"


def test_weak_and_unsupported_answers_cannot_override_connection(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    inv = discover(root)
    key, row = next(iter(inv["db_topology"].items()))
    for evidence, confidence in [("orders.py:1", "high"), ("database.py:2", "low"), ("../database.py:2", "high")]:
        db_topology.save(root, {key: row}, [{"id": key, "engine": "sqlite", "confidence": confidence, "evidence": evidence}])
        assert discover(root)["call_sites"][0]["engine"] == "mysql"
    original = inv["call_sites"][0]
    for basis in ["sql", "receiver", "handle", "default", "chosen"]:
        site = {**original, "engine_basis": basis}
        rows = db_topology.describe(root, [site], {})
        db_topology.save(root, rows, [{"id": next(iter(rows)), "engine": "sqlite", "confidence": "high", "evidence": "database.py:2"}])
        assert db_topology.apply([site], rows) == 0
        assert site["engine"] == "mysql"


def test_onboarding_reuses_confirmed_engine_before_first_scan(tmp_path, monkeypatch):
    from codecop.archmap.cli import build_map
    root = _project(tmp_path, monkeypatch)
    build_map(root, role_runner=Runner())
    inv = discover(root)
    assert inv["call_sites"][0]["engine"] == "sqlite"
    assert not db_topology.pending(inv)
    (root / "pyproject.toml").write_text('[project]\ndependencies=["mysqlclient", "sqlite"]')
    assert db_topology.pending(discover(root))


def test_two_handles_in_same_module_are_not_collapsed(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    core = {"file": "orders.py", "line": 1, "engine": "mysql", "engine_basis": "project_choice", "orm": {"library": "knex"}}
    sites = [dict(core, sink=f"{name}.select") for name in ("primary", "archive")]
    rows = db_topology.describe(root, sites, {})
    assert len(rows) == 2
    key = next(k for k, row in rows.items() if "archive" in row["handle"])
    db_topology.save(root, rows, [{"id": key, "engine": "sqlite", "confidence": "high", "evidence": "database.py:2"}])
    assert db_topology.apply(sites, rows) == 1
    assert [s["engine"] for s in sites] == ["mysql", "sqlite"]


def test_policy_change_rechecks_an_inconclusive_review(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    (root / "database.py").write_text('import sqlite_utils\nconn = sqlite_utils.Database("app.db")\n')
    inv = discover(root)
    db_topology.save(root, inv["db_topology"], [])
    assert not db_topology.pending(discover(root))
    monkeypatch.setattr(db_topology, "_POLICY", db_topology._POLICY + 1)
    todo = db_topology.pending(discover(root))
    assert todo
    db_topology.save(root, todo, [{"id": next(iter(todo)), "engine": "sqlite", "confidence": "high", "evidence": "database.py:2"}])
    assert discover(root)["call_sites"][0]["engine"] == "sqlite"
