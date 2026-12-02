"""Rank shortlist, data generation, benchmark verdicts, report and bundle: no agent needed.

Tests marked `sandbox` start a real ClickHouse container and are skipped when no
container runtime is running.
"""

import json

import pytest

from codecop import bench, client, datagen, report
from codecop.engines.clickhouse import ClickHouseSandbox, Measurement, SandboxError, find_runtime


def site(**kw):
    base = dict(id="a1", file="app/handlers/logs.py", line=10, symbol="f", sink="client.query", resolution="literal",
                engine="clickhouse", statement="select", sql="SELECT a FROM request_logs FINAL", tables=["request_logs"],
                flags=["final"], sql_hash="h1", is_test=False, known_sink=True, kind="call")
    return {**base, **kw}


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


