"""Rank shortlist, data generation, benchmark verdicts, report and bundle: no agent needed.

Tests marked `sandbox` start a real ClickHouse container and are skipped when no
container runtime is running.
"""

import json

import pytest

from codecop import bench, client, datagen, rank, report
from codecop.engines.clickhouse import ClickHouseSandbox, Measurement, SandboxError, find_runtime, plain_engine


def site(**kw):
    base = dict(id="a1", file="app/handlers/logs.py", line=10, symbol="f", sink="client.query", resolution="literal",
                engine="clickhouse", statement="select", sql="SELECT a FROM request_logs FINAL", tables=["request_logs"],
                flags=["final"], sql_hash="h1", is_test=False, known_sink=True, kind="call")
    return {**base, **kw}


def test_shortlist_dedupes_sql_and_prefers_hot_paths():
    inv = {"call_sites": [
        site(id="a1"),
        site(id="a2", file="app/other.py"),                                    # same SQL: one shortlist entry
        site(id="b1", sql_hash="h2", file="scripts/backfill.py", flags=["final", "select_star"]),
        site(id="c1", sql_hash="h3", engine="sqlite"),
        site(id="d1", sql_hash="h4", is_test=True),
        site(id="e1", sql_hash="h5", tables=["system.tables"]),
    ]}
    items, total = rank.shortlist(inv, "clickhouse", 10)
    assert total == 3
    assert [c["id"] for c in items] == ["a1", "b1"]      # the one-off script ranks below the handler despite one more flag
    assert items[0]["same_sql_sites"] == 2


def test_prompt_keeps_literal_braces():
    inv = {"call_sites": [site()], "tables": []}
    items, total = rank.shortlist(inv, "clickhouse", 5)
    prompt = rank.build_prompt(inv, items, total, "clickhouse", "25.8", 3)
    assert "{name:Type}" in prompt and "ClickHouse 25.8" in prompt and "{top}" not in prompt and "### a1" in prompt


def test_plain_engine_strips_cluster_arguments():
    assert "ENGINE = ReplacingMergeTree(ver)" in plain_engine(
        "CREATE TABLE t (a Int8) ENGINE = ReplicatedReplacingMergeTree('/ch/{shard}/t', '{replica}', ver) ORDER BY a")
    assert "ENGINE = MergeTree()" in plain_engine("CREATE TABLE t (a Int8) ENGINE = SharedMergeTree() ORDER BY a")


def test_insert_statements_cover_all_rows_and_skip_unknown_columns():
    cols = [{"name": "tenant_id", "kind": "key", "distinct": 50, "distribution": "skewed", "pinned": [{"value": "acme", "share": 0.1}]},
            {"name": "status", "kind": "categorical", "values": [{"value": "ok", "weight": 9}, {"value": "fail", "weight": 1}]},
            {"name": "not_in_table", "kind": "text", "avg_len": 10}]
    stmts = datagen.insert_statements("events", 1000, cols, {"tenant_id": "String", "status": "LowCardinality(String)"}, batches=3)
    assert len(stmts) == 3 and "numbers(0, 334)" in stmts[0] and "numbers(668, 332)" in stmts[2]
    assert "not_in_table" not in stmts[0] and "'acme'" in stmts[0]
    with pytest.raises(datagen.ProfileError):
        datagen.insert_statements("events", 10, [{"name": "x", "kind": "key"}], {"x": "String"})


def test_undo_statements():
    undo = bench.undo_statements([
        "ALTER TABLE t MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild'",
        "ALTER TABLE t ADD PROJECTION p1 (SELECT a ORDER BY a)",
        "ALTER TABLE t MATERIALIZE PROJECTION p1",
        "CREATE TABLE t__codecop_variant AS t ENGINE = MergeTree ORDER BY a",
        "ALTER TABLE db.t ADD INDEX IF NOT EXISTS i1 a TYPE set(8) GRANULARITY 1",
    ])
    assert undo[0].startswith("ALTER TABLE db.t DROP INDEX IF EXISTS i1")
    assert undo[1] == "DROP TABLE IF EXISTS t__codecop_variant SYNC"
    assert undo[2].startswith("ALTER TABLE t DROP PROJECTION IF EXISTS p1")


def m(**kw):
    return Measurement(ok=True, **{"read_rows": 1000, "read_bytes": 10_000, "result_rows": 5, "result_hash": "x", **kw})


def test_verdicts():
    base = m()
    assert bench.verdict(base, m(read_rows=100, read_bytes=900), True, False)[0] == "win"
    assert bench.verdict(base, m(read_rows=100, read_bytes=900, result_hash="y"), True, False)[0] == "rejected"
    # a variant that changes results by design reads less but is never a verified win
    assert bench.verdict(base, m(read_rows=100, read_bytes=900, result_hash="y"), False, False)[0] == "mixed"
    # an empty baseline result cannot show that the variant returns the same rows
    assert bench.verdict(m(result_rows=0), m(read_rows=100, read_bytes=900, result_rows=0), True, False)[0] == "mixed"
    assert bench.verdict(base, m(read_rows=1000, read_bytes=9_500), True, False)[0] == "no_change"
    assert bench.verdict(base, m(read_rows=3000, read_bytes=30_000), True, False)[0] == "slower"
    assert bench.verdict(base, m(read_rows=500, read_bytes=20_000), True, False)[0] == "mixed"
    assert bench.verdict(base, Measurement(ok=False, error="Code: 47"), True, False) == ("failed", "Code: 47")
    assert bench.verdict(base, m(result_hash="y", result_rows=5, read_rows=10, read_bytes=10), True, True)[0] == "win"   # LIMIT without ORDER BY


def test_scaled_columns_keeps_small_dimensions():
    cols = [{"name": "tenant", "kind": "key", "distinct": 400}, {"name": "user", "kind": "key", "distinct": 50_000_000}]
    out = bench.scaled_columns(cols, rows=100_000, real_rows=200_000_000)
    assert out[0]["distinct"] == 400 and out[1]["distinct"] == 25_000


RANK = {
    "engine": "clickhouse", "engine_version": "25.8", "select_sites": 1, "shortlist": [{"id": "a1"}], "rejected": [],
    "agent": {"runner": "claude", "model": "opus", "cost_usd": 0.5, "usage": {"input_tokens": 10, "output_tokens": 20}},
    "table_definitions": [{"name": "events", "inferred": False, "basis": "", "create_sql":
                           "CREATE TABLE events (tenant_id String, ts DateTime, status LowCardinality(String), payload String) "
                           "ENGINE = MergeTree ORDER BY ts"}],
    "candidates": [{
        "finding": "Q-001", "id": "a1", "title": "Tenant filter scans everything", "severity": "high", "confidence": "high",
        "causes": [{"code": "key_not_used", "column": "tenant_id", "detail": "not in ORDER BY"}], "assumptions": [], "original_sql": "…", "tables": ["events"],
        "baseline_sql": "SELECT status, count() FROM events WHERE tenant_id = {t:String} GROUP BY status", "params": {"t": "acme"},
        "site": {"file": "app.py", "line": 3, "symbol": "f", "sink": "client.query", "resolution": "literal", "flags": [],
                 "sql_hash": "h", "same_sql_sites": 1, "score": 1.0},
        "variants": [
            {"kind": "projection", "change": "order by tenant", "tradeoffs": [], "same_results": True,
             "sql": "SELECT status, count() FROM events WHERE tenant_id = {t:String} GROUP BY status",
             "setup_sql": ["ALTER TABLE events ADD PROJECTION by_tenant (SELECT * ORDER BY tenant_id)",
                           "ALTER TABLE events MATERIALIZE PROJECTION by_tenant"]},
            {"kind": "rewrite", "change": "wrong on purpose", "tradeoffs": [], "same_results": True, "setup_sql": [],
             "sql": "SELECT status, count() FROM events WHERE tenant_id = {t:String} AND status = 'ok' GROUP BY status"},
            {"kind": "skip_index", "change": "bad setup", "tradeoffs": [], "same_results": True, "sql": "SELECT 1",
             "setup_sql": ["ALTER TABLE events ADD INDEX i nope TYPE minmax"]},
        ],
    }],
}
PROFILE = {"tables": [{"name": "events", "rows": 50_000_000, "rows_basis": "guess", "rows_confidence": "low", "columns": [
    {"name": "tenant_id", "kind": "key", "distinct": 300, "distribution": "skewed", "pinned": [{"value": "acme", "share": 0.02}],
     "source": "guess", "confidence": "low"},
    {"name": "ts", "kind": "timestamp", "days_back": 90, "source": "guess", "confidence": "low"},
    {"name": "status", "kind": "categorical", "values": [{"value": "ok", "weight": 8}, {"value": "fail", "weight": 2}],
     "source": "enum", "confidence": "high"},
    {"name": "payload", "kind": "text", "avg_len": 30, "source": "guess", "confidence": "low"},
]}], "agent": {"cost_usd": 0.25, "usage": {"input_tokens": 1, "output_tokens": 2}}}


def _runtime_or_skip():
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


@pytest.mark.sandbox
def test_benchmark_end_to_end_on_a_real_sandbox(tmp_path):
    _runtime_or_skip()
    events = []
    result = bench.run(RANK, PROFILE, max_rows=200_000, scales=(1.0,), runs=1,
                       on_event=lambda name, label, counts: events.append((name, label, counts)))
    # what a live page gets: the table as it is loaded, each baseline, each verdict as it lands; labels and counts only
    # ... and, after each load group, the sandbox time so far and what is left (`progress`)
    assert [name for name, _, _ in events] == ["sandbox_ready", "scale_started", "table_loaded", "baseline", "variant", "variant", "variant",
                                               "progress"]
    loaded, baseline, first = events[2][2], events[3][2], events[4][2]
    assert (loaded["table"], loaded["rows"], loaded["ok"], loaded["fraction"], loaded["total"]) == ("events", 200_000, True, 1.0, 1)
    assert baseline["finding"] == "Q-001" and baseline["ok"] and baseline["read_rows"] > 0 and baseline["candidates"] == 1
    assert (first["kind"], first["verdict"], first["index"]) == ("projection", "win", 0) and events[6][2]["verdict"] == "failed"
    assert "SELECT" not in json.dumps(events) and "ALTER" not in json.dumps(events)
    table = result["scales"][0]["tables"][0]
    assert table["ok"] and table["rows"] == 200_000
    variants = result["scales"][0]["findings"][0]["variants"]
    assert [v["verdict"] for v in variants] == ["win", "rejected", "failed"]
    assert variants[0]["storage_delta_bytes"] > 0
    assert "setup failed" in variants[2]["reason"]

    data = report.build_findings(RANK, PROFILE, result, {"repo": {"name": "demo", "root": "/Users/me/demo"}, "summary": {"sites": 1}})
    f = data["findings"][0]
    assert f["status"] == "verified" and f["variants"][0]["kind"] == "projection" and data["agent"]["cost_usd"] == 0.75
    page = report.render_html(data)
    assert "Tenant filter scans everything" in page and "<script" not in page

    # the pinned parameter value really exists in the generated data, with about its share of rows
    with ClickHouseSandbox("25.8") as sb:
        sb.create_table(RANK["table_definitions"][0]["create_sql"])
        types = {r["name"]: r["type"] for r in sb.rows("SELECT name, type FROM system.columns WHERE table = 'events'")}
        for stmt in datagen.insert_statements("events", 100_000, PROFILE["tables"][0]["columns"], types):
            sb.execute(stmt)
        row = sb.rows("SELECT count() AS n, countIf(tenant_id = 'acme') AS acme, uniq(tenant_id) AS tenants, uniq(status) AS s FROM events")[0]
        assert int(row["n"]) == 100_000 and 1_000 < int(row["acme"]) < 3_500 and 100 < int(row["tenants"]) <= 301 and int(row["s"]) == 2


def test_bundle_strips_local_paths_and_rejects_secrets(tmp_path):
    inv = {"generated_at": "2026-11-27T10:00:00+00:00", "repo": {"name": "demo", "root": "/Users/me/demo", "commit": "abc", "branch": "main"},
           "summary": {"sites": 1, "files_scanned": 2}, "tables": [], "call_sites": [site()]}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    bundle, events = client.build_bundle(tmp_path)
    # discover only: an inventory that completed, not a run that failed in rank (tests/test_benchfix.py has the rest)
    assert bundle["kind"] == "inventory" and bundle["status"] == "completed" and bundle["failed_stage"] is None and bundle["findings"] is None
    assert "/Users/me" not in json.dumps(bundle)
    assert [e["stage"] for e in events] == ["discover"]
    assert client.find_forbidden(bundle) == []
    assert client.find_forbidden({"a": [{"DSN": "clickhouse://u:p@h"}]}) == ["a[0].DSN"]


def test_fixtures_put_parameter_values_on_the_same_rows():
    from codecop.datagen import insert_statements, place_fixtures
    tables = [
        {"name": "a", "fixtures": [{"id": "Q-001", "share": 0.02, "min_rows": 2, "values": [
            {"column": "tenant", "value": "t1"}, {"column": "ctx", "value": "c1"}]}]},
        {"name": "b", "fixtures": [{"id": "Q-001", "share": 0.001, "min_rows": 1, "values": [{"column": "tenant", "value": "t1"}]}]},
    ]
    placed = place_fixtures(tables)
    assert placed["Q-001"]["min_rows"] == 2 and placed["Q-001"]["width"] == 0.02
    cols = [{"name": "tenant", "kind": "key", "distinct": 10}]
    sql = insert_statements("a", 1000, cols, {"tenant": "String", "ctx": "String"}, fixtures=tables[0]["fixtures"], placed=placed)[0]
    # both values hang off the same row condition, and ctx is written although the profile has no column entry for it
    assert sql.count("number >= 0 AND number < 2") == 2 and "`ctx`" in sql and "'c1'" in sql and "'t1'" in sql


def test_bench_goes_on_when_one_candidate_stops_the_sandbox(monkeypatch):
    class FakeSandbox:
        runtime = "fake"

        def __init__(self):
            self.revived, self.executed = 0, []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def server_version(self):
            return "25.8.1"

        def revive(self):
            self.revived += 1
            return "out of memory"

        def execute(self, stmt, *a, **k):
            self.executed.append(stmt)

        undo_setup = ClickHouseSandbox.undo_setup          # the engine's own undo, reached through the sandbox interface

    sb = FakeSandbox()
    from codecop import engines
    monkeypatch.setattr(engines.ClickHouse, "sandbox", lambda self, *a, **k: sb)
    monkeypatch.setattr(bench, "load_tables", lambda *a, **k: [])

    def candidate(sandbox, cand, runs, log, on_event):
        if cand["finding"] == "Q-002":
            raise SandboxError("Sandbox connection lost: RemoteDisconnected")
        return {"finding": cand["finding"], "baseline": Measurement(ok=True, read_rows=5).to_dict(), "variants": []}

    monkeypatch.setattr(bench, "bench_candidate", candidate)
    cands = [{"finding": f"Q-00{n}", "tables": ["t"], "variants": [{"kind": "projection", "setup_sql": ["ALTER TABLE t ADD PROJECTION p (SELECT * ORDER BY a)"]}]}
             for n in (1, 2, 3)]
    events = []
    result = bench.run({"engine": "clickhouse", "engine_version": "25.8", "candidates": cands, "table_definitions": []}, {"tables": []},
                       scales=(1.0,), on_event=lambda name, label, counts: events.append((name, counts)))
    findings = result["scales"][0]["findings"]
    assert [f["finding"] for f in findings] == ["Q-001", "Q-002", "Q-003"], "the candidates after the crash are still measured"
    assert [f["baseline"]["ok"] for f in findings] == [True, False, True]
    assert "out of memory" in findings[1]["baseline"]["error"] and findings[1]["variants"] == []
    assert sb.revived == 1 and result["sandbox_restarts"] == 1
    assert any("DROP PROJECTION" in stmt for stmt in sb.executed), "what the crashed candidate's variant may have left is removed"
    stopped = [c for name, c in events if c.get("sandbox_restarted")]
    assert len(stopped) == 1 and stopped[0]["finding"] == "Q-002" and stopped[0]["candidate"] == 2 and stopped[0]["candidates"] == 3


@pytest.mark.sandbox
def test_sandbox_starts_again_with_its_data_after_the_server_is_killed():
    import subprocess

    _runtime_or_skip()
    with ClickHouseSandbox("25.8") as sb:
        sb.execute("CREATE TABLE t (a Int8) ENGINE = MergeTree ORDER BY a")
        sb.execute("INSERT INTO t VALUES (1), (2)")
        assert sb.revive() == "", "still running: nothing to do"
        assert sb.query_limits["max_execution_time"] == 180 and sb.query_limits["max_memory_usage"] > 0
        subprocess.run([sb.runtime, "kill", sb.name], capture_output=True)
        with pytest.raises(SandboxError):
            sb.execute("SELECT 1")
        assert sb.revive() != ""
        assert int(sb.rows("SELECT count() AS n FROM t")[0]["n"]) == 2
        # a query over the limit fails with the server's message; the server stays up
        big = sb.measure("SELECT length(groupArray(number)) FROM numbers(50000000) SETTINGS max_memory_usage = 50000000", runs=1)
        assert not big.ok and "MEMORY_LIMIT_EXCEEDED" in big.error and sb.revive() == ""


def test_tables_share_the_sandbox_disk():
    """One very wide table used to be fitted against the free disk on its own and filled it. All tables of a scale share one budget."""
    gb = 10**9
    assert bench.share_disk({"a": 1 * gb, "b": 2 * gb}, 100 * gb) == {"a": 1.0, "b": 1.0}, "everything fits: nothing shrinks"
    shared = bench.share_disk({"logs": 24 * gb, "events": 6 * gb, "keys": 1000}, 30 * gb)       # budget: 40% of 30 GB = 12 GB
    assert shared["keys"] == 1.0, "a small table is left whole"
    assert shared["logs"] == shared["events"] and 0.39 < shared["logs"] < 0.41, "the large ones shrink by one factor"
    assert sum(need * shared[name] for name, need in {"logs": 24 * gb, "events": 6 * gb, "keys": 1000}.items()) <= 12 * gb + 1
    assert bench.share_disk({"a": 5 * gb}, 0) == {"a": 1.0}, "free space unknown: the per-table guard still applies"
    assert bench.share_disk({}, 10 * gb) == {}


@pytest.mark.sandbox
def test_result_hash_compares_rows_that_hold_a_null():
    """"Same results" is what a verified win rests on. Rows with a NULL in them used to drop out of the comparison."""
    _runtime_or_skip()
    with ClickHouseSandbox("25.8") as sb:
        sb.execute("CREATE TABLE n (id UInt32, note Nullable(String), amount Nullable(Float64), tags Array(String)) ENGINE = MergeTree ORDER BY id")
        sb.execute("INSERT INTO n VALUES (1, NULL, 1.5, ['a']), (2, 'x', NULL, []), (2, 'x', NULL, []), (3, NULL, NULL, ['b', 'c'])")
        base = sb.result_hash("SELECT id, note, amount, tags FROM n")
        same = {
            "another order": "SELECT id, note, amount, tags FROM n ORDER BY id DESC",
            "other column names": "SELECT id AS a, note AS b, amount AS c, tags AS d FROM n",
            "through a subquery": "SELECT * FROM (SELECT id, note, amount, tags FROM n WHERE id > 0)",
        }
        different = {
            # every one of these differs from the base only inside rows that hold a NULL
            "a value beside a NULL": "SELECT if(id = 1, 9, id) AS id, note, amount, tags FROM n",
            "a NULL became a value": "SELECT id, ifNull(note, 'was null') AS note, amount, tags FROM n",
            "a NULL became an empty string": "SELECT id, if(id = 1, '', note) AS note, amount, tags FROM n",
            "a value became NULL": "SELECT id, note, if(id = 1, NULL, amount) AS amount, tags FROM n",
            "an array beside a NULL": "SELECT id, note, amount, if(id = 3, ['b'], tags) AS tags FROM n",
            "a duplicate row dropped": "SELECT DISTINCT id, note, amount, tags FROM n",
            "a NULL row dropped": "SELECT id, note, amount, tags FROM n WHERE id != 3",
            "a NULL row twice": "SELECT id, note, amount, tags FROM n UNION ALL SELECT id, note, amount, tags FROM n WHERE id = 3",
        }
        for label, sql in same.items():
            assert sb.result_hash(sql) == base, label
        hashes = {label: sb.result_hash(sql) for label, sql in different.items()}
        assert base not in hashes.values(), [k for k, v in hashes.items() if v == base]
        assert len(set(hashes.values())) == len(hashes)
        assert sb.result_hash("SELECT id FROM n WHERE id > 99") == sb.result_hash("SELECT id FROM n WHERE id > 100"), "two empty results are the same"
        # a JSON column, which hashing a tuple of the columns cannot take on this version
        sb.execute("CREATE TABLE j (id UInt32, doc JSON) ENGINE = MergeTree ORDER BY id", settings={"enable_json_type": 1})
        sb.execute("""INSERT INTO j VALUES (1, '{"a": 1}'), (2, '{"a": null, "b": "x"}')""")
        assert sb.result_hash("SELECT id, doc FROM j") == sb.result_hash("SELECT id, doc FROM j ORDER BY id DESC")
        assert sb.result_hash("SELECT id, doc FROM j") != sb.result_hash("""SELECT id, if(id = 2, '{"a": null, "b": "y"}'::JSON, doc) AS doc FROM j""")


@pytest.mark.sandbox
def test_postgres_result_hash_compares_rows_that_hold_a_null():
    _runtime_or_skip()
    from codecop.engines.postgres import PostgresSandbox

    with PostgresSandbox("17") as sb:
        sb.execute("CREATE TABLE n (id int, note text, amount numeric)")
        sb.execute("INSERT INTO n VALUES (1, NULL, 1.5), (2, 'x', NULL), (2, 'x', NULL), (3, NULL, NULL)")
        base = sb.result_hash("SELECT id, note, amount FROM n")
        assert sb.result_hash("SELECT id, note, amount FROM n ORDER BY id DESC") == base
        for label, sql in {
            "a value beside a NULL": "SELECT CASE WHEN id = 1 THEN 9 ELSE id END AS id, note, amount FROM n",
            "a NULL became an empty string": "SELECT id, CASE WHEN id = 1 THEN '' ELSE note END AS note, amount FROM n",
            "a value became NULL": "SELECT id, note, CASE WHEN id = 1 THEN NULL ELSE amount END AS amount FROM n",
            "a duplicate row dropped": "SELECT DISTINCT id, note, amount FROM n",
            "a NULL row dropped": "SELECT id, note, amount FROM n WHERE id <> 3",
        }.items():
            assert sb.result_hash(sql) != base, label
