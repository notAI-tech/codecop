"""SQLite as a benchmark engine: an in-process database file, measured through the C library's counters.

Nothing here needs a container: every test runs the real sandbox (engines/sqlite.py)."""

import json
import os
from pathlib import Path

import pytest

from codecop import bench, engines, loopbench as L, loopschema, multi, patterns, patterns_view
from codecop.datagen_sqlite import affinity, insert_statements, literal
from codecop.engines.sqlite import SqliteSandbox, read_plan, render_params

CALLS = ("CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY AUTOINCREMENT, caller_id INTEGER NOT NULL, callee_id INTEGER, "
         "line INTEGER NOT NULL, kind TEXT DEFAULT 'static' CHECK (kind IN ('static', 'dynamic')), created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
         "FOREIGN KEY (caller_id) REFERENCES symbols(id) ON DELETE CASCADE); CREATE INDEX idx_calls_callee ON calls (callee_id)")
RANK = {"engine": "sqlite", "engine_version": "", "table_definitions": [{"name": "calls", "create_sql": CALLS}], "candidates": [
    {"finding": "Q-001", "id": "s1", "tables": ["calls"], "params": {"c": 17},
     "baseline_sql": "SELECT id, callee_id, line FROM calls WHERE caller_id = {c:INTEGER} ORDER BY line",
     "variants": [{"kind": "index", "sql": "SELECT id, callee_id, line FROM calls WHERE caller_id = {c:INTEGER} ORDER BY line",
                   "setup_sql": ["CREATE INDEX codecop_calls_caller_line ON calls (caller_id, line)"], "same_results": True},
                  {"kind": "rewrite", "sql": "SELECT id, callee_id, line FROM calls WHERE caller_id = {c:INTEGER} + 1 ORDER BY line",
                   "setup_sql": [], "same_results": True}]}]}
PROFILE = {"tables": [{"name": "calls", "rows": 60_000, "columns": [
    {"name": "caller_id", "kind": "key", "distinct": 2000}, {"name": "callee_id", "kind": "key", "distinct": 2000, "distribution": "skewed"},
    {"name": "line", "kind": "int", "min": 1, "max": 2000},
    {"name": "kind", "kind": "categorical", "values": [{"value": "static", "weight": 3}, {"value": "dynamic"}]},
    {"name": "created_at", "kind": "timestamp", "days_back": 30}], "fixtures": []}]}


def test_affinity_literals_and_params_follow_sqlite_rules():
    assert [affinity(t) for t in ("INTEGER", "BIGINT", "VARCHAR(20)", "TEXT", "BLOB", "", "REAL", "DOUBLE", "DATETIME", "BOOLEAN")] == \
        ["INTEGER", "INTEGER", "TEXT", "TEXT", "BLOB", "BLOB", "REAL", "REAL", "NUMERIC", "NUMERIC"]
    assert literal("5", "INTEGER") == "5" and literal("5", "TEXT") == "'5'" and literal(True, "BOOLEAN") == "1" and literal("it's", "TEXT") == "'it''s'"
    sql = render_params("SELECT 1 WHERE a = {a:INTEGER} AND b = {b:TEXT} AND c = {c:DATETIME} AND d = {d:INTEGER}",
                        {"a": "7", "b": "7", "c": "2026-01-01 00:00:00", "d": None})
    assert sql == "SELECT 1 WHERE a = 7 AND b = '7' AND c = '2026-01-01 00:00:00' AND d = NULL"


def test_generated_rows_are_deterministic_and_never_cast_times_to_numbers():
    types = {"id": "INTEGER", "caller_id": "INTEGER", "line": "INTEGER", "kind": "TEXT", "created_at": "DATETIME", "seen": "INTEGER"}
    cols = PROFILE["tables"][0]["columns"] + [{"name": "seen", "kind": "timestamp", "days_back": 1}]
    a = insert_statements("calls", 1000, cols, types, clock=1_800_000_000)
    assert a == insert_statements("calls", 1000, cols, types, clock=1_800_000_000) and all(s.startswith("INSERT OR IGNORE INTO \"calls\"") for s in a)
    assert "AS DATETIME)" not in " ".join(a) and "AS TEXT)" not in " ".join(a)          # nothing is cast to a declared type
    with SqliteSandbox() as sb:
        sb.create_table({"name": "calls", "create_sql": CALLS.replace("created_at DATETIME", "created_at DATETIME, seen INTEGER")})
        types = sb.column_types("calls")
        sb.load("calls", sb.insert_statements("calls", 5000, cols, types))
        row = sb.rows("SELECT count(*) AS n, count(DISTINCT caller_id) AS callers, min(typeof(created_at)) AS t, min(typeof(seen)) AS s, "
                      "min(created_at) AS first, sum(kind = 'static') AS static FROM calls")[0]
        assert row["n"] == 5000 and 1500 < row["callers"] <= 2000 and row["t"] == "text" and row["s"] == "integer"
        assert row["first"][:2] == "20" and 3300 < row["static"] < 4200


def test_benchmark_end_to_end_in_process(tmp_path):
    engines.get("sqlite").work_dir = str(tmp_path)
    try:
        result = bench.run(RANK, PROFILE, max_rows=60_000, scales=(1.0,), runs=2, realism=())
    finally:
        engines.get("sqlite").work_dir = None
    assert result["engine"] == "sqlite" and result["runtime"] == "in-process" and result["server_version"].count(".") >= 2
    assert not list(tmp_path.iterdir()), "the database file is removed after the run"
    table = result["scales"][0]["tables"][0]
    assert table["ok"] and table["rows"] == 60_000 and table["indexes"] == 1 and table["index_bytes"] > 0
    assert any("foreign key" in s for s in table["stripped"]) and any("check constraint" in s for s in table["stripped"])
    finding = result["scales"][0]["findings"][0]
    base = finding["baseline"]
    assert base["ok"] and base["read_rows"] == 60_000 - 1 or base["read_rows"] >= 59_000          # a full scan steps over every row
    assert base["read_bytes"] == base["pages"] * 4096 and base["repeatable"] and base["sorts"] == 1
    assert base["node_types"] == ["SCAN", "TEMP B-TREE"] and base["scans"][0]["relation"] == "calls"
    win, wrong = finding["variants"]
    assert win["verdict"] == "win" and win["results_match"] is True and win["measurement"]["read_rows"] == 0
    assert win["measurement"]["read_bytes"] < base["read_bytes"] / 5 and win["measurement"]["scans"][0]["index"] == "codecop_calls_caller_line"
    assert wrong["verdict"] == "rejected"
    assert result["outcomes"]["Q-001"]["state"] == "fixed"
    assert any("Pages are the pages" in x for x in result["limits"])


def test_the_page_count_does_not_depend_on_the_cache_and_the_timeout_holds():
    with SqliteSandbox() as sb:
        sb.create_table({"name": "calls", "create_sql": CALLS})
        sb.load("calls", sb.insert_statements("calls", 20_000, PROFILE["tables"][0]["columns"], sb.column_types("calls")))
        sb.finish_table({"name": "calls"})
        first = sb.measure("SELECT count(*) FROM calls WHERE line > 10", {}, runs=3)
        again = sb.measure("SELECT count(*) FROM calls WHERE line > 10", {}, runs=1)
        assert first.ok and first.pages == again.pages > 10 and first.repeatable and first.vm_steps > 20_000
        sb.set_statement_timeout(0.001)
        slow = sb.measure("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT count(*) FROM n", {})
        assert not slow.ok and "did not finish" in slow.error
        sb.set_statement_timeout(60)
        bad = sb.measure("SELECT nope FROM calls", {})
        assert not bad.ok and "no such column" in bad.error


def test_setup_is_undone_and_the_clock_is_frozen():
    with SqliteSandbox() as sb:
        sb.create_table({"name": "calls", "create_sql": CALLS})
        before = sb._objects()
        sb.apply_setup(["CREATE INDEX codecop_x ON calls (line); CREATE TABLE calls__codecop_variant AS SELECT * FROM calls"])
        assert len(sb._objects() - before) == 2
        sb.undo_setup([])
        assert sb._objects() == before
        sb.freeze_clock()
        text = sb.frozen("SELECT 1 WHERE t > datetime('now', '-1 day') AND d = CURRENT_DATE AND 'now' = 'now' AND e < unixepoch()")
        assert "'now'" in text and "datetime('" + sb.clock + "', '-1 day')" in text and f"d = '{sb.clock[:10]}'" in text
        assert str(sb.started_epoch) in text


def test_query_plan_reading():
    plan, scans, kinds = read_plan([(2, 0, 0, "SEARCH calls USING INDEX idx_calls_callee (callee_id=?)"),
                                    (5, 0, 0, "SCAN s USING COVERING INDEX ix_s"), (9, 0, 0, "SEARCH f USING AUTOMATIC COVERING INDEX (id=?)"),
                                    (12, 0, 0, "USE TEMP B-TREE FOR ORDER BY")])
    assert [s["index"] for s in scans] == ["idx_calls_callee", "ix_s", ""] and scans[1]["covering"] and scans[2]["automatic"]
    assert kinds == ["AUTOMATIC INDEX", "SCAN", "SEARCH", "TEMP B-TREE"]


def test_the_engine_is_registered_in_process_and_auto_prefers_server_engines():
    assert "sqlite" in engines.supported() and engines.get("sqlite3").name == "sqlite"
    plan = engines.sandbox_plan("sqlite", "3.31", "go.mod", runtime="none")
    assert plan["image_ok"] and plan["runtime"] == "in-process" and "3.31" in plan["note"]
    eng = engines.get("sqlite")
    assert eng.skip_reason("SELECT * FROM t WHERE a::text = 'x'") == "other_engine" and eng.skip_reason("PRAGMA table_info(t)") == "no_table"
    assert eng.skip_reason("SELECT * FROM t WHERE a = ?") == "" and eng.canonical_table('main."calls"') == "calls"
    schema = eng.rank_schema(json.loads((Path(__file__).parents[1] / "src/codecop/schemas/rank_output.schema.json").read_text()))
    assert "index" in schema["properties"]["candidates"]["items"]["properties"]["variants"]["items"]["properties"]["kind"]["enum"]
    sites = [{"id": "a", "engine": "sqlite", "statement": "select", "sql": "SELECT * FROM calls WHERE caller_id = ?", "is_test": False,
              "tables": ["calls"], "file": "a.go", "line": 1, "resolution": "literal", "sql_hash": "h1", "flags": [], "symbol": "f", "known_sink": True, "kind": "call", "sink": "db.Query"}]
    assert multi.pick("auto", {"call_sites": sites})[0] == ["sqlite"]
    sites.append({**sites[0], "id": "b", "engine": "postgres", "sql": "SELECT * FROM users WHERE id = $1", "tables": ["users"], "sql_hash": "h2"})
    # every engine of the repository by default; `[scan] auto_embedded = false` leaves SQLite beside a server engine out
    assert multi.pick("auto", {"call_sites": sites})[0] == ["postgres", "sqlite"]
    assert multi.pick("auto", {"call_sites": sites}, settings={"auto_embedded": False})[0] == ["postgres"]
    assert patterns_view.not_benchmarkable({"engine": "sqlite"}) == "" and patterns_view.not_benchmarkable({"engine": "mysql"}) == "mysql"


# ---- loops on SQLite: the main value -------------------------------------------------------------------------------

SYMBOLS = ("CREATE TABLE IF NOT EXISTS symbols (\n  id INTEGER PRIMARY KEY AUTOINCREMENT,\n  file_id INTEGER NOT NULL,\n  name TEXT NOT NULL,\n"
           "  kind TEXT\n)")


def _loop_inventory():
    loop = {"hop": 0, "file": "store/graph.go", "line": 40, "function": "(*Store).Callers", "form": "for-each", "vars": ["symbolID"],
            "kind": "per-item", "kind_basis": "iterates a collection", "over": "ids", "source": "query", "uses_loop_var": True,
            "driver": {"site_ids": ["d1"], "hops": 0}}
    return {"repo": {"name": "demo"}, "tables": [], "call_sites": [
        {"id": "ddl1", "file": "store/schema.sql", "line": 1, "statement": "ddl", "engine": "sqlite", "resolution": "file", "is_test": False,
         "sql": "-- the call graph\n" + CALLS.split(";")[0], "tables": ["calls"]},
        {"id": "ddl2", "file": "store/schema.sql", "line": 20, "statement": "ddl", "engine": "sqlite", "resolution": "file", "is_test": False,
         "sql": CALLS.split(";")[1].strip(), "tables": ["calls"]},
        {"id": "ddl3", "file": "store/db.go", "line": 12, "statement": "ddl", "engine": "sqlite", "resolution": "literal", "is_test": False,
         "sql": SYMBOLS, "tables": ["symbols"]},
        {"id": "m1", "file": "store/graph.go", "line": 42, "symbol": "(*Store).Callers", "statement": "select", "engine": "sqlite",
         "resolution": "literal", "sql": "SELECT id, caller_id, line FROM calls WHERE callee_id = ? ORDER BY line", "tables": ["calls"],
         "is_test": False, "loop_context": [loop]},
        {"id": "d1", "file": "store/graph.go", "line": 30, "symbol": "(*Store).Callers", "statement": "select", "engine": "sqlite",
         "resolution": "literal", "sql": "SELECT id FROM symbols WHERE file_id = ?", "tables": ["symbols"], "is_test": False,
         "loop_collection": True}]}


def test_loop_members_run_on_the_repositorys_own_schema_and_the_batch_is_proven_item_by_item(tmp_path):
    inv = _loop_inventory()
    doc = patterns.detect(inv)
    assert [p["engine"] for p in doc["patterns"]] == ["sqlite"]
    rank, prof, notes = loopschema.augment(doc, inv, "sqlite")
    assert rank and {c["id"] for c in rank["candidates"]} == {"m1", "d1"} and {d["name"] for d in rank["table_definitions"]} == {"calls", "symbols"}
    calls = next(d for d in rank["table_definitions"] if d["name"] == "calls")
    assert "idx_calls_callee" in calls["create_sql"] and "-- the call graph" not in calls["create_sql"] and not calls["inferred"]
    member = next(c for c in rank["candidates"] if c["id"] == "m1")
    assert member["baseline_sql"] == "SELECT id, caller_id, line FROM calls WHERE callee_id = {p1:INTEGER} ORDER BY line"
    cols = {c["name"]: c for c in next(t for t in prof["tables"] if t["name"] == "calls")["columns"]}
    assert cols["id"]["kind"] == "unique" and cols["callee_id"]["kind"] == "key" and {v["value"] for v in cols["kind"]["values"]} >= {"static", "dynamic"}
    assert cols["created_at"]["kind"] == "timestamp"
    plans = L.prepare(doc, rank, inv, {"items_typical": 20, "heavy_factor": 5})
    assert [p.get("skip") for p in plans] == [None] and plans[0]["key"]["column"] == "callee_id"
    assert "json_each" in plans[0]["variants"][0]["sql"]
    coll = L.Collector(plans, 1, {"items_typical": 20, "heavy_factor": 5})
    engines.get("sqlite").work_dir = str(tmp_path)
    try:
        result = bench.run(rank, prof, max_rows=40_000, scales=(1.0,), runs=1, realism=(), after_scale=coll)
    finally:
        engines.get("sqlite").work_dir = None
    assert result["summary"]["benchmarked"] == 2
    ldoc = L.results_doc(doc, plans, coll.last(), {"items_typical": 20, "heavy_factor": 5})
    m = ldoc["patterns"][0]["members"][0]
    v = m["result"]["variants"][0]
    assert v["typical"]["all_match"] is True and v["heavy"]["all_match"] is True, v
    assert v["verdict"] in ("same_rows_reads_no_more", "reads_more") and v["typical"]["statements_after"] == 1
    assert v["typical"]["measurement"]["read_bytes"] % 4096 == 0, "pages decide on SQLite"
    merged = L.merge(doc, ldoc)
    assert merged["patterns"][0]["batch"]["outcome"]["reason"] != "engine_not_benchmarkable"


def test_cli_bench_without_rank_benchmarks_sqlite_loops_on_the_schema(tmp_path):
    from typer.testing import CliRunner
    from codecop.cli import app
    repo = tmp_path / "repo"
    (repo / "store").mkdir(parents=True)
    (repo / "store" / "graph.go").write_text("package store\n" * 60)
    out = tmp_path / "out"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({**_loop_inventory(), "repo": {"name": "demo", "root": str(repo)}}))
    (repo / "codecop.toml").write_text("[loops]\nitems_typical = 10\nheavy_factor = 3\n[loopschema]\nschema_rows = 20000\n")
    got = CliRunner().invoke(app, ["bench", str(repo), "--out", str(out), "--scales", "1", "--runs", "1", "--realism", "none",
                                   "--no-scenarios", "--no-groups", "--no-joins", "--no-advisor"])
    assert got.exit_code == 0, got.output
    assert "Sandbox: SQLite" in got.output and "in-process" in got.output
    ldoc = json.loads((out / "loops.json").read_text())
    member = ldoc["patterns"][0]["members"][0]
    assert member["outcome"]["state"] in ("fixed", "blocked") and member["result"]["variants"][0]["typical"]["all_match"] is True
    assert not [p for p in out.iterdir() if p.name.startswith("codecop-sqlite-")], "the sandbox file is removed"
    assert json.loads((out / "bench.json").read_text())["engine"] == "sqlite"


def test_the_profile_prompt_for_sqlite_speaks_sqlite():
    from codecop import profile
    cands = [{**c, "title": "Full scan of calls per symbol", "site": {"file": "store/graph.go", "line": 42}} for c in RANK["candidates"]]
    text = profile.build_prompt({**RANK, "candidates": cands, "engine_version": "3.45"})
    assert "SQLite 3.45" in text and "INSERT OR IGNORE" in text and "codecop_hash(number" in text and "hashint8extended" not in text
