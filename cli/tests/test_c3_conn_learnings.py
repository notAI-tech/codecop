"""pg8000 missing says so at once; a connection-per-task finding is not Fixed when a pool would break the code; the
one-scan capture rules (byte cap, a kind's sandbox not run, parameters that matched no rows, the pool choice)."""



from codecop import learnings
from codecop.kinds import dbconn
from codecop.kinds.transaction import sandbox as txsb


LOOP_FILE = '''"""Jobs.

We use NullPool because every job calls asyncio.run, which makes a new event loop; pooled connections cannot cross loops.
"""
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
engine = create_async_engine(URL, poolclass=NullPool)

@celery.task
def work(x):
    return asyncio.run(run(x))
'''


def test_pool_guard_loop_and_stated():
    g = dbconn.pool_guard(LOOP_FILE, "sqlalchemy", "create_async_engine(URL, poolclass=NullPool)")
    assert g["loop_per_task"] and "NullPool" in g["stated"]
    assert dbconn.pool_guard("engine = create_engine(URL, poolclass=NullPool)\n", "sqlalchemy", "create_engine(URL)") is None
    assert dbconn.pool_guard("from multiprocessing import Pool\nmultiprocessing.Process(target=f)\n", "psycopg", "connect()")["process_per_task"]


def _cand(guard):
    return {"id": "dc1", "scenario": "connection_per_task", "file": "app/tasks.py", "line": 8, "client": "sqlalchemy",
            "call": "create_async_engine(URL, poolclass=NullPool)", "pool_guard": guard}


def test_per_task_not_fixed_when_a_pool_breaks_it():
    k = dbconn.DbConn()
    m = {"calls": 40, "new_connection_ms": [12.0, 12.5, 12.2], "pooled_ms": [0.03, 0.03, 0.04], "version": "17"}
    site = {"file": "app/tasks.py", "line": 8}
    plain = k._per_task(_cand(None), m, dbconn.settings_of(None), site, "dc1")
    assert plain["outcome"]["state"] == "fixed"
    g = {"loop_per_task": True}
    f = k._per_task(_cand(g), m, dbconn.settings_of(None), site, "dc1")
    assert f["outcome"]["state"] == "blocked" and f["outcome"]["reason"] == "dbconn.pool_breaks_task"
    assert "event loop" in f["outcome"]["evidence"]["why"]
    f2 = k._per_task(_cand(g), {"error": "x"}, dbconn.settings_of(None), site, "dc1")
    assert f2["outcome"]["state"] == "not_judged"       # nothing measured: never "Problem found, no fix yet"


def test_one_scan_rules(tmp_path):
    import json
    (tmp_path / "bench.json").write_text(json.dumps({"engine": "postgres", "scales": [{"fraction": 1, "tables": [
        {"name": "spans", "ok": True, "rows": 1800, "byte_capped": {"uncapped_rows": 3000, "capped_rows": 1800, "row_bytes": 5500}},
        {"name": "users", "ok": True, "rows": 50}]}]}))
    findings = {"engine": "postgres", "findings": [
        {"kind": "transaction", "outcome": {"state": "not_judged", "reason": "sandbox_could_not_run",
                                            "evidence": {"sandbox": "not run", "why": txsb.DRIVER_MISSING}}},
        {"kind": "transaction", "outcome": {"state": "not_judged", "reason": "sandbox_could_not_run", "evidence": {"sandbox": "not run",
                                                                                                                  "why": txsb.DRIVER_MISSING}}},
        {"kind": "query", "tables": ["orders"], "outcome": {"state": "not_judged", "reason": "parameters_match_no_rows"}},
        {"kind": "dbconn", "site": {"file": "app/tasks.py", "line": 8},
         "outcome": {"state": "blocked", "reason": "dbconn.pool_breaks_task", "evidence": {"pool_guard": {"loop_per_task": True}}}},
    ]}
    (tmp_path / "findings.json").write_text(json.dumps(findings))
    found, ran, _ = learnings.capture(tmp_path, None, learnings.settings_of(None))
    by = {c["rule"]: c for c in found}
    assert {"byte_capped", "sandbox_not_run", "no_rows", "pool_choice"} <= set(by) and {"byte_capped", "no_rows"} <= ran
    assert "1,800 of 3,000" in by["byte_capped"]["text"] and by["byte_capped"]["about"] == ["table:spans"]
    assert "pg8000" in by["sandbox_not_run"]["text"] and "2 findings" in by["sandbox_not_run"]["text"]
    assert by["no_rows"]["about"] == ["table:orders"]
    assert by["pool_choice"]["about"] == ["file:app/tasks.py"] and by["pool_choice"]["title"]
    # written through the store on a first scan (no capture_min_scans)
    root = tmp_path / "repo"
    root.mkdir()
    store = learnings.Store(root, tmp_path, learnings.settings_of(None))
    got = learnings.capture_into(store, found, "sc_1")
    assert len(got["added"]) == 4
    assert any(e["scope"] == "code" for e in store.entries())
