"""SQLite proofs use the same gates, blind review, and independent oracle as other engines."""
import json
from types import SimpleNamespace

import pytest

from codecop import exec as execution, hunt, prover, replica_check
from codecop.kinds.transaction import replica, sqlite_replica


def spec(mode="single", **options):
    return replica.spec_of({"engine": "sqlite", "mode": mode, **options}, hunt.SETTINGS)


def files():
    return {"schema": "-- cite: app.sql:1\nCREATE TABLE total(n INTEGER);",
            "seed": "INSERT INTO total VALUES(:size);",
            "before": "-- cite: app.sql:2\nUPDATE total SET n = min(10, n+1);",
            "after": "UPDATE total SET n = n+1;",
            "check": "SELECT n FROM total;",
            "oracle": "-- intent: app.sql:3\nSELECT n+1 FROM total;"}


def driver(s):
    # Only these test-owned constants run locally. Product runs go through SQLiteSandbox.
    return sqlite_replica.SQLiteDriver(s, replica.ReplicaError)


def test_oracle_from_seed_and_single_mode():
    s = spec()
    assert s["engine"] == "sqlite" and s["isolation"] == "serializable"
    d = driver(s)
    f = files()
    assert replica.smoke(d, s, f) == ""
    assert not replica.measure(d, s, f)["verdict"]["bug_shown"]
    f["seed"] = "INSERT INTO total VALUES(10);"
    result = replica.measure(d, s, f)
    assert result["verdict"]["proven"]
    assert replica.numbers(result) == ("[10] (intended: [11])", "[11]")
    f["after"] = f["before"]
    result = replica.measure(d, s, f)
    assert result["verdict"]["bug_shown"] and not result["verdict"]["fixed"]


@pytest.mark.parametrize("key,sql", [
    ("before", "UPDATE missing_table SET val = 0;"),
    ("before", "BEGIN; UPDATE total SET n = 99;"),
    ("before", "INSERT INTO total VALUES(:bad_param);"),
    ("check", "SELECT 1 WHERE 0;"),
    ("oracle", "SELECT n FROM total UNION ALL SELECT 1;"),
    ("oracle", "DELETE FROM total RETURNING n;"),
    ("schema", "ATTACH ':memory:' AS other;"),
    ("seed", "PRAGMA foreign_keys=OFF;"),
])
def test_invalid_sql_is_no_evidence(key, sql):
    s = spec()
    d = driver(s)
    f = {**files(), key: sql}
    assert replica.smoke(d, s, f)
    result = replica.measure(d, s, f)
    assert result["verdict"]["could_not_run"]
    assert not result["verdict"]["bug_shown"]


def test_changed_oracle_cannot_prove_a_repair():
    s = spec()
    f = {**files(), "after_schema": "UPDATE total SET n=40;"}
    result = replica.measure(driver(s), s, f)
    assert "oracle changed" in result["verdict"]["could_not_run"]


def test_trigger_statements_and_conflict_writes():
    s = spec()
    f = files()
    f["schema"] += """
CREATE TABLE changes(v);
CREATE TRIGGER changed AFTER UPDATE ON total BEGIN
  INSERT INTO changes VALUES('a;b');
  INSERT INTO changes VALUES('c');
END;
"""
    f["check"] = "SELECT group_concat(v, ':') FROM changes;"
    f["oracle"] = "SELECT 'a;b:c';"
    assert replica.measure(driver(s), s, f)["runs"]["sizes"][0]["before_ok"]
    sql = "INSERT OR IGNORE INTO total VALUES(1); UPDATE OR ABORT total SET n=7; REPLACE INTO total VALUES(8);"
    assert replica_check.written(sql, False)["total"]["ops"] == {"insert", "update"}


def test_no_fallback_to_host_when_runtime_missing(monkeypatch):
    monkeypatch.setattr(execution, "runtime", lambda: "")
    s = spec()
    with pytest.raises(replica.ReplicaError, match="Podman or Docker"):
        replica.smoke(replica.engine_for(s), s, files())


def test_earlier_engine_refusal_does_not_suppress_new_queue_entry():
    lead = {"title": "Missing update"}
    doc = {"prompt_version": "old", "leads": {prover.key_of(lead, ""): {
        "why": "Unsupported SQLite", "verdict": "could_not_build"}}}
    assert prover.stored(doc, lead, "", None, {}) is None


@pytest.mark.sandbox
def test_concurrent_replica_on_real_sqlite():
    if not execution.runtime():
        pytest.skip("needs Podman or Docker")
    s = spec("concurrent", gap_ms=100, sessions=2, repeats=2)
    f = files()
    f.pop("oracle")
    f["before"] = """CREATE TEMP TABLE observed AS SELECT n FROM total;
SELECT sleep(:gap);
UPDATE total SET n=(SELECT n FROM observed)+1;"""
    eng = replica.engine_for(s)
    assert not replica.smoke(eng, s, f)
    measured = replica.measure(eng, s, f)
    assert measured["verdict"]["proven"], measured
    assert eng.version and measured["runs"]["serial_before"]["state"] == "[2]"


@pytest.mark.sandbox
def test_lead_proof_end_to_end_with_real_container_and_review(tmp_path):
    if not execution.runtime():
        pytest.skip("needs Podman or Docker")
    (tmp_path / "app.sql").write_text("CREATE TABLE total(n INTEGER);\nUPDATE total SET n=min(10,n+1);\n-- Increment by one.\n")
    lead = {"id": "H1", "title": "Counter stops", "read_at": "app.sql:2", "vertical": "other",
            "why": "Counter fails to grow past ten", "matters": "worth_doing"}
    (tmp_path / "inventory.json").write_text(json.dumps({"repo": {"root": str(tmp_path)}, "summary": {"by_engine": {"sqlite": 1}}}))
    (tmp_path / "hunt.json").write_text(json.dumps({"leads": [lead]}))

    class Agent:
        def run(self, prompt, schema, root, **kwargs):
            if schema == prover.SCHEMA:
                assert "sqlite" in schema["properties"]["engine"]["enum"]
                return SimpleNamespace(output={"engine": "sqlite", "mode": "size", "sizes": [1, 10, 20], "files": files(),
                                               "notes": "Increment capped", "fix": "Remove cap"})
            assert "sqlite" in prompt and "shown_at" not in prompt
            return SimpleNamespace(output={k: "FAITHFUL" for k in ("verdict", *prover.REVIEW_PARTS)})

    doc = prover.run(tmp_path, tmp_path, Agent(), hunt.settings_of({}))
    rec = next(iter(doc["leads"].values()))
    assert rec["verdict"] == "proven", rec["why"]
    assert rec["review"]["verdict"] == "FAITHFUL"
    assert rec["measured"]["verdict"]["shown_at"] == [10, 20]
    finding = prover.finding_of(lead, rec, rec["version"])
    runtime = finding["proof"]["runtime"]
    assert runtime["engine"] == "sqlite" and runtime["version"] == rec["version"]
    assert runtime["settings"] == {"foreign_keys": "on", "journal_mode": "delete"}
    assert not prover.todo(tmp_path, hunt.settings_of({}))


def test_engine_refusal_checked_per_record_after_partial_refresh():
    lead = {"title": "Old"}
    old = {"lead": "H1", "verdict": "could_not_build", "deps": {"extra": ["previous"]}}
    doc = {"prompt_version": prover.PROMPT_VERSION, "leads": {prover.key_of(lead, ""): old}}
    assert prover.stored(doc, lead, "", None, {}) is None


@pytest.mark.parametrize("before,oracle,after,overall,expected", [
    ("FAITHFUL", "UNSURE", "UNFAITHFUL", "UNFAITHFUL", "owner_question"),
    ("FAITHFUL", "FAITHFUL", "UNFAITHFUL", "UNFAITHFUL", "fix_not_proven"),
    ("FAITHFUL", "FAITHFUL", "UNSURE", "UNSURE", "fix_not_proven"),
    ("UNFAITHFUL", "FAITHFUL", "FAITHFUL", "UNFAITHFUL", "set_aside"),
    ("FAITHFUL", "FAITHFUL", "FAITHFUL", "UNSURE", "set_aside"),
    ("FAITHFUL", "FAITHFUL", "FAITHFUL", "FAITHFUL", "proven"),
])
def test_review_of_each_side_preserves_only_valid_evidence(tmp_path, before, oracle, after, overall, expected):
    s = spec()
    f = {**files(), "seed": "INSERT INTO total VALUES(10);"}
    (tmp_path / "app.sql").write_text("CREATE TABLE total(n);\nUPDATE total SET n=min(10,n+1);\n-- Add one.\n")
    answer = {"files": f, "fix": "remove cap"}
    review = {"verdict": overall, "before_fidelity": before, "oracle_fidelity": oracle, "after_fidelity": after}
    m = replica.measure(driver(s), s, f)
    rec = {"spec": s, "answer": answer, "measured": {**m, "harness": prover.MEASURE_VERSION},
           "review": {**prover.review_of(review, tmp_path), "hash": prover.replica_hash(answer, s)}}
    lead = {"id": "H1", "title": "Capped counter", "read_at": "app.sql:2"}
    rec = prover.prove_one(lead, tmp_path, {}, None, None, None, hunt.SETTINGS, rec)
    assert rec["verdict"] == expected
    finding = prover.finding_of(lead, rec)
    ev = finding["outcome"]["evidence"]
    assert ev["reproduced"] == (expected in ("proven", "fix_not_proven"))
    assert ev["repair_verified"] == (expected == "proven")
    if expected == "owner_question":
        assert ev["before_observed"] and ev["before"] == "[10]"
        assert finding["outcome"]["state"] == "not_judged"
        assert finding["proof"]["source"] == "sandbox"
        assert not finding["proof"]["measures"] and "fix" not in finding
    if expected == "fix_not_proven":
        assert finding["outcome"]["state"] == "blocked" and "fix" not in finding
        assert finding["proof"]["measures"][0]["after"] is None
        assert "sameness" not in finding["proof"]


def test_missing_new_fields_cannot_approve_and_stored_complete_reviews_still_hold(tmp_path):
    legacy = {"verdict": "FAITHFUL"}
    m = {"proven": True}
    assert prover.reviewed_result(legacy, m, True)[0] == "proven"
    assert prover.reviewed_result({"verdict": "UNFAITHFUL"}, m, True)[0] == "set_aside"
    assert prover.reviewed_result(prover.review_of(legacy, tmp_path), m, True)[0] == "set_aside"
    assert prover.reviewed_result(legacy, m, False)[0] == "owner_question"
