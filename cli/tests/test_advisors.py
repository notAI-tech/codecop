"""Both access-path advisors behind one stage file, one bundle shape, one view and one bench record (codecop/advisors.py):
whose statements are whose (a PostgreSQL statement never reaches the ClickHouse advisor, nor the reverse), advisor.json
files from before both advisors shared it, the shared shape of either engine against the schema, one report section for
both, the plans of table suggestions placed in the report, and the bench record written while the bench runs."""

import json
from pathlib import Path

import pytest

from codecop import advisor as PG, advisor_bench as AB, advisor_ch as CH, advisors, client

ROOT = Path(__file__).parents[2]
ENTRIES = "CREATE TABLE entries (id bigint PRIMARY KEY, feed_id bigint NOT NULL, status text NOT NULL, published_at timestamptz NOT NULL)"


def _site(i, sql, engine, table):
    return {"id": f"s{i}", "file": f"app/q{i}.go", "line": i + 1, "sql": sql, "statement": "select", "engine": engine, "tables": [table],
            "resolution": "literal", "origin_count": 1, "in_loop": False, "role": "app", "sql_hash": f"h{i}"}


def _mixed(pg_engine="postgres", blank=True):
    sites = [_site(0, "SELECT id FROM entries WHERE feed_id = $1 ORDER BY published_at DESC LIMIT 20", pg_engine, "entries"),
             _site(1, "SELECT body FROM calls WHERE tool = 'x' AND started_at >= now() - INTERVAL 1 DAY", "clickhouse", "calls")]
    if blank:
        # no engine: in a repository with both engines it belongs to neither advisor
        sites.append(_site(2, "SELECT id FROM entries WHERE status = $1 ORDER BY published_at LIMIT 5", "", "entries"))
        sites.append(_site(3, "SELECT body FROM calls WHERE body = 'y'", "", "calls"))
    return {"call_sites": sites, "tables": [
        {"name": "entries", "columns": [{"name": c, "type": "text"} for c in ("id", "feed_id", "status", "published_at")]},
        {"name": "calls", "engine": "MergeTree", "order_by": "(tenant_id, started_at)",
         "columns": [{"name": c, "type": "String"} for c in ("tenant_id", "tool", "body")] + [{"name": "started_at", "type": "DateTime"}]}]}


def _pg_doc():
    inv = {"call_sites": [_site(0, "SELECT id FROM entries WHERE feed_id = $1 ORDER BY published_at DESC LIMIT 20", "postgres", "entries")],
           "tables": [{"name": "entries", "columns": []}]}
    return PG.advise(inv, {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "entries", "create_sql": ENTRIES}]})


def _ch_doc():
    inv = _mixed(blank=False)
    inv["call_sites"] = [s for s in inv["call_sites"] if s["engine"] == "clickhouse"]
    doc = CH.detect(inv, None, None, None, None)
    CH.outcomes(doc, None)
    return doc


def test_one_shape_for_both_engines_against_the_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    stage = {"engines": {"clickhouse": _ch_doc(), "postgres": _pg_doc()}}
    sh = advisors.shared(stage)
    engines = {s["engine"] for s in sh["table_suggestions"]}
    assert engines == {"clickhouse", "postgres"}
    common = ("id", "fingerprint", "engine", "kind", "table", "name", "ddl", "serves", "read_gain", "write_cost", "size", "verdict",
              "outcome", "basis", "others_measured", "engine_detail")
    for s in sh["table_suggestions"]:
        assert all(k in s for k in common), (s["engine"], [k for k in common if k not in s])
        assert isinstance(s["verdict"], str) and isinstance(s["basis"], str) and isinstance(s["outcome"], dict)
        for sv in s["serves"]:
            assert "weight_share" in sv and "weight_basis" in sv and "share" not in sv
        jsonschema.validate(s, {**schema["$defs"]["table_suggestion"], "$defs": schema["$defs"]})
    bundle = {"table_suggestions": sh["table_suggestions"], "index_hygiene": sh["index_hygiene"], "table_advice": advisors.table_advice(sh["advice"])}
    jsonschema.validate(bundle["table_advice"], {**schema["$defs"]["table_advice"], "$defs": schema["$defs"]})
    assert client.find_forbidden(bundle) == []


def test_the_bench_record_written_while_the_bench_runs_is_read_after_a_crash(tmp_path):
    doc = _pg_doc()
    s0 = doc["table_suggestions"][0]
    rec = {"id": s0["id"], "fingerprint": s0["fingerprint"], "name": s0["name"], "statements": [], "claimed_not_measured": [],
           "skip": "sandbox_could_not_run", "error_class": "server_stopped"}
    bench = {"advisor": {"engine": "postgres", "started_at": "2026-11-01T00:00:00+00:00", "complete": True, "scales": [], "loaded": []}}
    (tmp_path / "bench.json").write_text(json.dumps(bench))
    assert advisors.latest_record(tmp_path, "postgres")["started_at"] == "2026-11-01T00:00:00+00:00"
    assert advisors.latest_record(tmp_path, "clickhouse") is None
    partial = {**AB.bench_record({s0["fingerprint"]: rec}, 1.0, None, False), "started_at": "2026-11-29T00:00:00+00:00"}
    advisors.write_partial(tmp_path, partial)
    got = advisors.latest_record(tmp_path, "postgres")
    assert got["complete"] is False and got["scales"][0]["results"][0]["fingerprint"] == s0["fingerprint"]
    AB.apply_record(doc, got)
    assert doc["table_suggestions"][0]["verdict"]["reason"] == "sandbox_could_not_run"
    # what the crashed bench did not reach is not benchmarked yet, never "no runnable form"
    assert all(s["verdict"]["reason"] == "bench_not_run" for s in doc["table_suggestions"][1:])
    advisors.clear_partial(tmp_path)
    assert advisors.latest_record(tmp_path, "postgres")["started_at"].startswith("2026-11-01")
    # an older ClickHouse record (no engine field) is the ClickHouse advisor's
    (tmp_path / "bench.json").write_text(json.dumps({"advisor": {"schema_version": 1, "scales": []}}))
    assert advisors.latest_record(tmp_path, "clickhouse") is not None and advisors.latest_record(tmp_path, "postgres") is None


