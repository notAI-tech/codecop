"""SQLite as a benchmark engine: an in-process database file, measured through the C library's counters.

Nothing here needs a container: every test runs the real sandbox (engines/sqlite.py)."""

import json


from codecop import bench, engines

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
    # a verified batch of a loop over a handful of tiny rows may be negligible at this size, or sized by assumption when
    # nothing gives the loop's item count (loopworth.py)
    assert (member["outcome"]["state"] in ("fixed", "blocked")
            or member["outcome"]["reason"] in ("negligible_gain", "loop_sized_by_assumption")) \
        and member["result"]["variants"][0]["typical"]["all_match"] is True
    assert not [p for p in out.iterdir() if p.name.startswith("codecop-sqlite-")], "the sandbox file is removed"
    assert json.loads((out / "bench.json").read_text())["engine"] == "sqlite"




def test_indexed_read_describes_sqlite_counters_even_when_no_full_scan():
    from codecop.bench import reads_text
    from codecop.engines.sqlite import SqliteMeasurement
    base = SqliteMeasurement(ok=True, pages=46, read_bytes=46 * 4096, result_rows=1)
    var = SqliteMeasurement(ok=True, pages=5, read_bytes=5 * 4096, result_rows=1)
    text = reads_text(base, var)
    assert "page accesses 46 → 5" in text and "full-scan steps 0 → 0" in text
    assert "0 rows" not in text


def test_single_quoted_sqlite_objects_reach_real_benchmark(tmp_path):
    from codecop import definitions
    from codecop.engines.sqlite import sqlite_object_names

    script = """CREATE TABLE IF NOT EXISTS 'visits' (
        item INTEGER, label TEXT DEFAULT 'x; CREATE TABLE ''other'' (a)'
    ); CREATE INDEX 'by_item' ON 'visits' (item);"""
    normalized = sqlite_object_names(script)
    assert """DEFAULT 'x; CREATE TABLE ''other'' (a)'""" in normalized
    assert 'CREATE INDEX "by_item" ON "visits"' in normalized
    rank = {"engine": "sqlite", "table_definitions": [{"name": "visits", "create_sql": script}],
            "candidates": [{"finding": "Q-001", "id": "s", "tables": ["visits"], "variants": [],
                            "baseline_sql": "SELECT item FROM 'visits' ORDER BY item LIMIT 1", "params": {}}]}
    assert definitions.split(rank["table_definitions"], "postgres")[0] == rank["table_definitions"]
    updated, details = definitions.complete(rank, {})
    assert not details.get("held_back") and "held_back" not in updated["candidates"][0]
    profile = {"tables": [{"name": "visits", "rows": 100, "columns": [
        {"name": "item", "kind": "int", "min": 1, "max": 100}], "fixtures": []}]}
    engines.get("sqlite").work_dir = str(tmp_path)
    try:
        result = bench.run(updated, profile, max_rows=100, scales=(1.0,), runs=1, realism=())
    finally:
        engines.get("sqlite").work_dir = None
    scale = result["scales"][0]
    assert scale["tables"][0]["indexes"] == 1
    assert scale["findings"][0]["baseline"]["result_rows"] == 1
