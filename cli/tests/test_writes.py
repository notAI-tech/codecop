"""Writes as statements (writes.py, writebench.py): text, slots, the index rule, and SQLite end to end in process."""

import json

from codecop import bench, blockers, engines, writes as W

CALLS = ("CREATE TABLE calls (id INTEGER PRIMARY KEY, caller_id INTEGER NOT NULL, callee_id INTEGER, line INTEGER NOT NULL, "
         "kind TEXT, note TEXT); CREATE INDEX idx_calls_callee ON calls (callee_id)")


def _site(i, sql, statement, **kw):
    return {"id": f"s{i}", "file": "store/calls.go", "line": 10 * i, "statement": statement, "engine": "sqlite", "resolution": "literal",
            "sql": sql, "tables": ["calls"], "is_test": False, "parse_ok": True, "sql_hash": f"h{i}", "role": "app", **kw}


def _inventory():
    return {"repo": {"name": "demo"}, "tables": [], "call_sites": [
        {"id": "ddl", "file": "store/schema.sql", "line": 1, "statement": "ddl", "engine": "sqlite", "resolution": "file", "is_test": False,
         "sql": CALLS.split(";")[0], "tables": ["calls"]},
        {"id": "ddl2", "file": "store/schema.sql", "line": 9, "statement": "ddl", "engine": "sqlite", "resolution": "file", "is_test": False,
         "sql": CALLS.split(";")[1].strip(), "tables": ["calls"]},
        _site(1, "UPDATE calls SET note = ? WHERE id = ?", "update"),
        _site(2, "DELETE FROM calls WHERE caller_id = ? AND line > ?", "delete"),
        _site(3, "INSERT INTO calls (id, caller_id, callee_id, line, kind, note) VALUES (?, ?, ?, ?, ?, ?)", "insert"),
        _site(4, "UPDATE calls SET note = :n WHERE callee_id = :c", "update"),
        _site(5, "DELETE FROM calls WHERE «clause»", "delete"),
        _site(6, "UPDATE calls SET note = ? WHERE id = ?", "update", sql_hash="h1"),
    ]}


def test_slots_say_what_each_parameter_is():
    info = W.analyse("UPDATE t AS x SET a = $1, b = now() WHERE x.id = $2 AND x.at < $3 RETURNING id", "postgres")
    assert info["kind"] == "update" and info["returning"] and info["target"] == "t"
    assert info["slots"]["p1"]["role"] == "set" and info["slots"]["p2"] == {"role": "where", "table": "t", "column": "id", "op": "eq"}
    assert info["slots"]["p3"]["op"] == "range" and info["key"] == {"eq": ["id"], "range": ["at"], "in": []}
    assert info["probe_sql"] == "SELECT * FROM t AS x WHERE TRUE AND TRUE"
    up = W.analyse("INSERT INTO t (a, b) VALUES ($1, $2) ON CONFLICT (a) DO UPDATE SET b = EXCLUDED.b", "postgres")
    assert up["kind"] == "upsert" and up["conflict"] == ["a"] and up["slots"]["p2"]["column"] == "b"
    cte = W.analyse("WITH picked AS (SELECT id FROM q WHERE done_at IS NULL ORDER BY id LIMIT $2 FOR UPDATE SKIP LOCKED) "
                    "UPDATE q i SET claimed_by = $1 FROM picked WHERE i.id = picked.id", "postgres")
    assert cte["target"] == "q" and cte["slots"]["p2"] == {"role": "limit"} and "probe_sql" not in cte
    anyof = W.analyse("DELETE FROM n WHERE sensor = ANY($1) AND at < now() - make_interval(days => $2)", "postgres")
    assert anyof["slots"]["p1"]["array"] is True and anyof["slots"]["p2"]["role"] == "other"
    sel = W.analyse("INSERT INTO d (run_id, webhook_id) SELECT r.id, $1 FROM runs r WHERE r.id = $2", "postgres")
    assert sel["kind"] == "insert_select" and sel["slots"]["p1"]["column"] == "webhook_id" and sel["slots"]["p2"]["table"] == "runs"


def test_plan_gives_every_write_site_a_candidate_or_one_reason():
    defs = {"calls": {"name": "calls", "create_sql": CALLS}}
    cands, doc = W.plan(_inventory(), "sqlite", lambda t: defs.get(W.bare(t)))
    assert [c["finding"] for c in cands] == ["W-001", "W-002", "W-003", "W-004"]
    rows = {r["site_id"]: r for r in doc["sites"]}
    assert rows["s5"]["reason"] == "write_has_run_time_parts" and rows["s6"]["reason"] == "write_same_as_another" and rows["s6"]["finding"] == "W-001"
    assert all(r.get("finding") or r.get("reason") for r in doc["sites"])
    assert doc["summary"]["index_variants"] == 1


def test_sqlite_writes_run_in_a_rolled_back_transaction_and_get_an_outcome(tmp_path):
    inv = _inventory()
    defs = {"calls": {"name": "calls", "create_sql": CALLS}}
    cands, _ = W.plan(inv, "sqlite", lambda t: defs.get(W.bare(t)))
    rank = {"engine": "sqlite", "engine_version": "", "table_definitions": [defs["calls"]], "candidates": cands}
    prof = {"tables": [{"name": "calls", "rows": 50_000, "columns": [
        {"name": "id", "kind": "unique"}, {"name": "caller_id", "kind": "key", "distinct": 500}, {"name": "callee_id", "kind": "key", "distinct": 5000},
        {"name": "line", "kind": "int", "min": 1, "max": 100}, {"name": "kind", "kind": "categorical", "values": [{"value": "static"}]},
        {"name": "note", "kind": "text"}], "fixtures": []}]}
    engines.get("sqlite").work_dir = str(tmp_path)
    try:
        result = bench.run(rank, prof, max_rows=50_000, scales=(1.0,), runs=2, realism=())
    finally:
        engines.get("sqlite").work_dir = None
    recs = {r["finding"]: r for r in result["scales"][0]["findings"]}
    upd = recs["W-001"]["baseline"]
    assert upd["ok"] and upd["write"]["affected_rows"] == 1, upd
    assert upd["read_rows"] == 0, "a primary-key update scans no row"
    rows = recs["W-002"]
    assert rows["baseline"]["ok"] and rows["baseline"]["write"]["affected_rows"] >= 1 and rows["baseline"]["read_rows"] >= 49_000
    v = rows["variants"][0]
    assert v["same_final_state"] is True and v["verdict"] == "win", v
    ins = recs["W-003"]["baseline"]
    assert ins["ok"] and ins["write"]["affected_rows"] == 1 and ins["write"]["params_how"]["p1"].startswith("a new value")
    out = result["outcomes"]
    assert out["W-001"]["state"] == "nothing_to_gain" and out["W-001"]["reason"] == "write_at_floor" and out["W-001"]["from"] == "sandbox"
    assert out["W-003"]["state"] == "nothing_to_gain"
    assert out["W-002"]["state"] in ("fixed", "not_judged") and out["W-002"]["evidence"].get("kind") == "index"
    assert out["W-004"]["state"] == "nothing_to_gain", out["W-004"]
    # nothing was left changed: the rolled-back writes leave the table as loaded
    assert result["scales"][0]["tables"][0]["rows"] == 50_000


def test_outcome_of_a_write_whose_where_matched_nothing_and_of_a_differing_state():
    cand = {"write": {"kind": "update", "target": "t"}, "tables": ["t"]}
    rec = {"baseline": {"ok": True, "read_rows": 10, "read_bytes": 8192, "write": {"affected_rows": 0, "predicate_params": True}}, "variants": []}
    assert W.outcome("postgres", cand, rec, [], {})["reason"] == "write_touches_no_rows"
    rec["baseline"]["write"]["affected_rows"] = 1
    rec["baseline"]["read_rows"] = 90_000
    o = W.outcome("postgres", cand, rec, [{"kind": "index", "verdict": "rejected", "results_match": False}], {})
    assert o["state"] == "blocked" and o["reason"] == "write_state_differs"
    assert W.outcome("postgres", cand, rec, [], {})["reason"] == "no_variant_proposed"
    # the outcome is reached through blockers for any caller
    assert blockers.candidate_outcome("postgres", cand, rec, [], [], {}, {}, {})["reason"] == "no_variant_proposed"
    json.dumps(o)


def test_write_names_kept_across_passes():
    """A later pass that builds fewer writes keeps each statement's name, so the bench's records meet it in the report."""
    from codecop import writes
    prev = {"candidates": [{"finding": "W-001", "id": "a", "baseline_sql": "DELETE FROM t WHERE x = $1"},
                           {"finding": "W-002", "id": "b", "baseline_sql": "UPDATE t SET y = 1 WHERE x = $1"}]}
    now = [{"finding": "W-001", "id": "b", "baseline_sql": "UPDATE t  SET y = 1 WHERE x = $1"},
           {"finding": "W-002", "id": "c", "baseline_sql": "INSERT INTO t(x) VALUES ($1)"}]
    doc = {"sites": [{"site_id": "b", "finding": "W-001"}, {"site_id": "c", "finding": "W-002", "shape_findings": ["W-001"]}]}
    writes.keep_names(now, doc, prev)
    assert [c["finding"] for c in now] == ["W-002", "W-003"]
    assert doc["sites"][0]["finding"] == "W-002" and doc["sites"][1] == {"site_id": "c", "finding": "W-003", "shape_findings": ["W-002"]}


def test_reserved_table_in_generated_postgres_writes():
    sql = "INSERT INTO user (note) VALUES ('FROM user') RETURNING user.id"
    site = {"resolution": "orm", "tables": ["user"], "sql": sql, "statement": "insert"}
    result, _, reason = W.write_text(site, "postgres")
    assert not reason
    assert result == """INSERT INTO "user" (note) VALUES ('FROM user') RETURNING "user".id"""
    assert W.write_text({**site, "sql": result}, "postgres")[0] == result
    assert W.write_text({**site, "resolution": "literal"}, "postgres")[0] == sql
    assert W.write_text(site, "sqlite")[0] == sql


def test_sqlite_nullable_filter_samples_same_row():
    info = W.analyse("DELETE FROM t WHERE team = $1 AND ($2 OR profile IS $3) AND done IS NULL", "sqlite")
    assert info["slots"]["p3"] == {"role": "where", "table": "t", "column": "profile", "op": "eq"}
    assert "$3" not in info["probe_sql"] and "done IS NULL" in info["probe_sql"]


def test_sqlite_retention_retries_a_large_group_without_lowering_the_limit():
    from codecop.engines.sqlite import SqliteSandbox

    with SqliteSandbox() as db:
        db.execute("CREATE TABLE calls(id INTEGER PRIMARY KEY, caller_id INTEGER)")
        db.execute("INSERT INTO calls VALUES (1,1), (2,2), (3,3), (4,3), (5,3), (6,3)")
        sql = ("DELETE FROM calls WHERE caller_id = $1 AND id NOT IN "
               "(SELECT id FROM calls WHERE caller_id = $1 ORDER BY id ASC LIMIT $2)")
        wd = W.analyse(sql, "sqlite")
        wd["probe_sql"] = "SELECT * FROM calls ORDER BY id"
        wd["settings"] = {"probe_rows": 1, "limit_value": 3, "array_items": 3}
        c = {"finding": "one", "baseline_sql": sql, "tables": ["calls"], "write": wd, "variants": []}
        result = bench.bench_candidate(db, c, 1, lambda _: None)["baseline"]
        assert result["write"]["affected_rows"] == 1 and result["write"]["tried"] == 2
        assert result["write"]["params_how"]["p1"].startswith("largest generated group")
        assert db.rows("SELECT count(*) AS n FROM calls")[0]["n"] == 6
        wd["settings"]["limit_value"] = 4
        result = bench.bench_candidate(db, c, 1, lambda _: None)["baseline"]
        assert result["write"]["affected_rows"] == 0 and result["write"]["tried"] == 1


def test_sqlite_hidden_row_identifier_is_drawn_from_the_probed_row():
    from codecop.engines.sqlite import SqliteSandbox

    with SqliteSandbox() as db:
        db.execute("CREATE TABLE calls(note TEXT)")
        db.execute("INSERT INTO calls(rowid,note) VALUES (75,'one')")
        sql = "UPDATE calls SET note = 'two' WHERE rowid = $1"
        c = {"finding": "one", "baseline_sql": sql, "tables": ["calls"], "write": W.analyse(sql, "sqlite"), "variants": []}
        result = bench.bench_candidate(db, c, 1, lambda _: None)["baseline"]
        assert result["write"]["affected_rows"] == 1
        assert db.rows("SELECT note FROM calls")[0]["note"] == "one"
