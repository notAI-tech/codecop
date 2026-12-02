"""Realistic sandbox data: column sizes and content, physical state, the fidelity grade and the fit to a real workload.

Tests marked `sandbox` start a real container and are skipped when no container runtime is running.
"""


import pytest

from codecop import datagen, datagen_postgres, fidelity, profile
from codecop.engines.clickhouse import find_runtime
from codecop.realdb.facts import Facts


def test_a_fixture_can_make_its_rows_heavier():
    tables = [{"name": "t", "fixtures": [{"id": "Q-001", "share": 0.01, "min_rows": 10, "values": [{"column": "tenant", "value": "acme"}],
                                         "size_factors": [{"column": "payload", "factor": 4.9}]}]}]
    placed = datagen.place_fixtures(tables)
    cols = [{"name": "tenant", "kind": "key", "distinct": 5}, {"name": "payload", "kind": "text", "content": "json", "typical_bytes": 2000}]
    sql = datagen.insert_statements("t", 1000, cols, {"tenant": "String", "payload": "String"}, fixtures=tables[0]["fixtures"], placed=placed)[0]
    assert "4.9000" in sql and "number >= 0 AND number < 10" in sql
    pg = datagen_postgres.insert_statements("t", 1000, cols, {"tenant": "text", "payload": "text"}, fixtures=tables[0]["fixtures"], placed=placed)[0]
    assert "THEN 4.9000" in pg


def _fit_case():
    prof = {"tables": [{"name": "records", "rows": 2_000_000, "columns": [
        {"name": "tenant_id", "kind": "key", "distinct": 30},
        {"name": "meta", "kind": "text", "content": "json", "mean_bytes": 138},
        {"name": "body", "kind": "text", "content": "tool_call", "mean_bytes": 36000}],
        "fixtures": [{"id": "Q-001+Q-004", "share": 0.1, "min_rows": 1000, "values": [{"column": "tenant_id", "value": "acme"}]}]},
        {"name": "keys", "rows": 6, "columns": [], "fixtures": [{"id": "Q-001", "share": 0.2, "min_rows": 1, "values": []}]}]}
    cands = [{"finding": "Q-001", "tables": ["records", "keys"], "baseline_sql": "SELECT meta, body FROM records FINAL WHERE tenant_id = {t:String}"},
             {"finding": "Q-004", "tables": ["records"], "baseline_sql": "SELECT count() FROM records FINAL WHERE tenant_id = {t:String}"}]
    production = {"Q-001": {"rows_read_per_run": 2400.0, "bytes_read_per_run": 420_000_000.0, "rows_returned_per_run": 60.0, "read_bytes": 8e12},
                  "Q-004": {"rows_read_per_run": 2000.0, "bytes_read_per_run": 190_000.0, "rows_returned_per_run": 2.0, "read_bytes": 3e10}}
    measured = {"Q-001": {"ok": True, "read_rows": 4800, "read_bytes": 172_800_000, "result_rows": 330},
                "Q-004": {"ok": True, "read_rows": 4800, "read_bytes": 400_000, "result_rows": 380}}
    return prof, cands, production, measured


def test_a_query_that_needs_far_fewer_rows_gets_parameter_values_of_its_own():
    prof, cands, production, measured = _fit_case()
    tenant = "109d5dff-00df-46cc-9ab7-bb05c1acb35a"
    prof["tables"][0]["fixtures"][0]["values"][0]["value"] = tenant
    prof["tables"][0]["columns"][0]["pinned"] = [{"value": tenant, "share": 0.1}]
    cands[0]["params"] = {"tenant": tenant, "start": "2026-11-26T00:00:00Z"}
    cands[1]["params"] = {"tenant": tenant, "from_ms": "1795651200000"}
    fitted, changes = fidelity.corrections(cands, measured, production, prof)
    own = fitted["param_overrides"]["Q-004"]
    assert set(own) == {"tenant"} and own["tenant"] != tenant and fidelity.UUID.match(own["tenant"]), "a different tenant of the same shape"
    assert fidelity.params_of(cands[1], fitted) == {"tenant": own["tenant"], "from_ms": "1795651200000"}, "the time window is not touched"
    assert fidelity.params_of(cands[0], fitted) == cands[0]["params"]
    first, second = fitted["tables"][0]["fixtures"]
    assert first["id"] == "Q-001" and first["values"][0]["value"] == tenant and first["share"] == pytest.approx(0.1 * 60 / 330, rel=1e-3)
    # the second query returned 380 groups in the sandbox against 2 per run: its own tenant holds a few rows only
    assert second["id"] == "Q-004" and second["values"][0]["value"] == own["tenant"] and second["share"] == pytest.approx(0.1 * 2.0 / 380, rel=1e-3)
    assert second["min_rows"] == 5 and "size_factors" not in second
    pinned = fitted["tables"][0]["columns"][0]["pinned"][0]
    assert pinned["share"] == pytest.approx(0.1 * 60 / 330, rel=1e-3), "the value pinned on the column follows its fixture"
    assert {c["what"] for c in changes} == {"own parameter values", "share", "size of body"}
    assert fidelity.alternate("1795651200000", "Q-004") is None and fidelity.alternate("acme", "Q-004") == "acme-q-004"
    assert len(fidelity.alternate("5d41402abc4b2a76b9719d911017c592", "Q-2")) == 32


CATALOG = {"connections": {"ch": {"engine": "clickhouse", "tables": [
    {"database": "small", "name": "records", "rows": 3800, "uncompressed_bytes": 45_000_000, "bytes_on_disk": 7_600_000, "parts": 1, "partitions": 1,
     "columns": [{"name": "body", "type": "String", "uncompressed_bytes": 0, "compressed_bytes": 0}]},
    {"database": "big", "name": "records", "rows": 1000, "uncompressed_bytes": 40_000_000, "bytes_on_disk": 10_000_000, "parts": 47, "partitions": 10,
     "columns": [{"name": "tenant_id", "type": "LowCardinality(String)", "uncompressed_bytes": 1000, "compressed_bytes": 10},
                 {"name": "body", "type": "String", "uncompressed_bytes": 36_000_000, "compressed_bytes": 9_000_000},
                 {"name": "attachment_enc", "type": "Nullable(String)", "uncompressed_bytes": 700_000, "compressed_bytes": 516_000},
                 {"name": "source_json", "type": "String", "uncompressed_bytes": 3_875_000, "compressed_bytes": 760_000},
                 {"name": "error_text", "type": "String", "default_kind": "MATERIALIZED", "uncompressed_bytes": 2_000_000, "compressed_bytes": 9},
                 {"name": "duration_ms", "type": "Nullable(Int64)", "uncompressed_bytes": 7700, "compressed_bytes": 1500}]}]}}}
MATCH = {"engines": {"clickhouse": {"queries": [{"hash": "h", "match": "exact", "read_bytes": 5, "executions": 2, "tables": ["big.records"]}],
                                    "sites": {"s1": {"match": "exact", "executions": 10, "read_bytes": 4_200_000_000, "rows_read_per_run": 2400.0,
                                                     "bytes_read_per_run": 420_000_000.0, "rows_returned_per_run": 60.0}}}}}


def _runtime():
    try:
        return find_runtime()
    except Exception:
        return None


def test_postgres_planner_statistics_replace_the_guess():
    catalog = {"connections": {"pg": {"engine": "postgres", "tables": [{"schema": "public", "name": "events", "rows": 2_000_000, "columns": [
        {"name": "id", "type": "bigint", "identity": "a", "n_distinct": -1, "null_frac": 0, "avg_width": 8, "correlation": 1},
        {"name": "tenant_id", "type": "uuid", "n_distinct": 420, "null_frac": 0, "avg_width": 16, "correlation": 0.02},
        {"name": "user_id", "type": "text", "n_distinct": -0.05, "null_frac": 0.31, "avg_width": 24, "correlation": 0.1},
        {"name": "payload", "type": "jsonb", "n_distinct": -1, "null_frac": 0, "avg_width": 1830, "correlation": 0.0},
        {"name": "search", "type": "text", "generated": "s", "n_distinct": -1, "null_frac": 0, "avg_width": 900, "correlation": 0.0}]}]}}}
    table = {"name": "events", "rows": 5, "columns": [
        {"name": "tenant_id", "kind": "key", "distinct": 50, "source": "", "confidence": "low"},
        {"name": "user_id", "kind": "key", "distinct": 1000, "null_fraction": 0.05, "source": "", "confidence": "low"}], "fixtures": []}
    profile.apply_facts(table, "postgres", Facts(catalog, None, None))
    by = {c["name"]: c for c in table["columns"]}
    assert by["tenant_id"]["distinct"] == 420 and by["tenant_id"]["distinct_estimate"] == 50 and by["tenant_id"]["evidence"] == "real catalog"
    assert by["user_id"]["distinct"] == 100_000 and by["user_id"]["null_fraction"] == 0.31, "a negative n_distinct is a share of the rows"
    assert by["payload"]["mean_bytes"] == 1830.0 and by["payload"]["filler"] and by["payload"]["content"] == "json"
    assert "search" not in by and "id" not in by, "generated and identity columns are not written; a number has its own width"


