"""Realistic sandbox data: column sizes and content, physical state, the fidelity grade and the fit to a real workload.

Tests marked `sandbox` start a real container and are skipped when no container runtime is running.
"""

import json
import math

import pytest

from codecop import bench, datagen, datagen_postgres, fidelity, profile, report, sizes
from codecop.engines.clickhouse import ClickHouseSandbox, find_runtime
from codecop.rank import load_prompt, load_schema
from codecop.realdb.facts import Facts


def test_size_model_keeps_the_real_mean_and_the_agents_spread():
    assert sizes.size_model({"kind": "text", "avg_len": 30}) is None, "no stated size: the generator's own default applies"
    fixed = sizes.size_model({"typical_bytes": 36})
    assert fixed == {"median": 36, "sigma": 0.0, "mean": 36}
    spread = sizes.size_model({"typical_bytes": 1000, "large_bytes": 20000})
    assert spread["median"] == 1000 and 1.2 < spread["sigma"] < 1.4 and 1800 < spread["mean"] < 2600, "a tail makes the mean about twice the median"
    real = sizes.size_model({"typical_bytes": 1000, "large_bytes": 20000, "mean_bytes": 36000})
    assert real["mean"] == 36000 and real["sigma"] == spread["sigma"] and real["median"] == pytest.approx(36000 / (spread["mean"] / 1000))
    # a measured mean is over all rows: with half of them NULL, the rows that hold a value are twice as large
    assert sizes.size_model({"mean_bytes": 1000, "null_fraction": 0.5, "content": "json"})["mean"] == 2000
    assert sizes.compress_ratio({"content": "ciphertext"}) < 1.5 < sizes.compress_ratio({"content": "json"})
    assert sizes.compress_ratio({"content": "json", "compress_ratio": 21.7}) == 21.7


def test_text_columns_follow_stated_sizes_and_an_old_profile_generates_as_before():
    types = {"id": "String", "payload": "String", "token": "Nullable(String)", "tags": "Array(String)", "doc": "JSON"}
    old = [{"name": "payload", "kind": "text", "avg_len": 30}]
    assert "randomPrintableASCII(30)" in datagen.insert_statements("t", 100, old, types)[0], "a profile without sizes is generated as before"
    assert "SETTINGS" not in datagen.insert_statements("t", 100, old, types)[0]
    cols = [{"name": "payload", "kind": "text", "content": "tool_call", "typical_bytes": 8000, "large_bytes": 400000},
            {"name": "token", "kind": "text", "content": "ciphertext", "typical_bytes": 400, "null_fraction": 0.2},
            {"name": "tags", "kind": "text", "content": "text", "typical_bytes": 60},
            {"name": "doc", "kind": "text", "content": "json", "typical_bytes": 300}]
    sql = datagen.insert_statements("t", 1000, cols, types)[0]
    assert f"WITH ['{datagen.FRAGMENTS[0]}'" in sql and "arrayStringConcat" in sql, "shaped content is built from the vocabulary"
    assert "exp(" in sql and "randomPrintableASCII(toUInt32(" in sql, "lengths vary; ciphertext stays incompressible"
    assert "SETTINGS max_block_size = " in sql, "wide rows are generated in small blocks"
    block = int(sql.rsplit("max_block_size = ", 1)[1].split(",")[0])
    assert 16 <= block < 5000
    # and inserted in blocks of bytes, not of the server's million rows (bench.insert_block_bytes)
    assert sql.endswith("min_insert_block_size_rows = 0, min_insert_block_size_bytes = 64000000"), "bounded by bytes only"
    plain = datagen.insert_statements("t", 1000, cols, types, realism=("sizes",))[0]
    assert datagen.FRAG not in plain and "exp(" not in plain and "randomPrintableASCII(" in plain, "sizes without content: constant random text"
    legacy = datagen.insert_statements("t", 1000, cols, types, realism=())[0]
    assert "randomPrintableASCII(40)" in legacy and "SETTINGS" not in legacy, "realism off: the sizes are ignored"


def test_identifiers_take_the_shape_of_their_content_only_without_a_prefix():
    seeds = datagen._Seeds(0)
    assert "SHA256" in datagen.column_expr({"name": "k", "kind": "key", "distinct": 9, "content": "hash"}, "String", seeds)
    assert "00000000-0000-4000-8000-" in datagen.column_expr({"name": "k", "kind": "unique", "content": "uuid"}, "String", seeds)
    kept = datagen.column_expr({"name": "k", "kind": "key", "distinct": 9, "content": "hash", "prefix": "akh_"}, "String", seeds)
    assert "SHA256" not in kept and "'akh_'" in kept, "a prefix is how two tables agree on a join key: it wins"


def test_a_fixture_can_make_its_rows_heavier():
    tables = [{"name": "t", "fixtures": [{"id": "Q-001", "share": 0.01, "min_rows": 10, "values": [{"column": "tenant", "value": "acme"}],
                                         "size_factors": [{"column": "payload", "factor": 4.9}]}]}]
    placed = datagen.place_fixtures(tables)
    cols = [{"name": "tenant", "kind": "key", "distinct": 5}, {"name": "payload", "kind": "text", "content": "json", "typical_bytes": 2000}]
    sql = datagen.insert_statements("t", 1000, cols, {"tenant": "String", "payload": "String"}, fixtures=tables[0]["fixtures"], placed=placed)[0]
    assert "4.9000" in sql and "number >= 0 AND number < 10" in sql
    pg = datagen_postgres.insert_statements("t", 1000, cols, {"tenant": "text", "payload": "text"}, fixtures=tables[0]["fixtures"], placed=placed)[0]
    assert "THEN 4.9000" in pg


def test_postgres_text_follows_stated_sizes():
    cols = [{"name": "body", "kind": "text", "content": "json", "typical_bytes": 2000, "large_bytes": 40000},
            {"name": "sealed", "kind": "text", "content": "ciphertext", "typical_bytes": 300},
            {"name": "note", "kind": "text", "avg_len": 60}]
    types = {"body": "jsonb", "sealed": "text", "note": "text"}
    sql = datagen_postgres.insert_statements("t", 100, cols, types)[0]
    assert datagen_postgres.PHRASE in sql and "exp(" in sql and "sha512" in sql
    assert datagen_postgres.PHRASE not in datagen_postgres.insert_statements("t", 100, cols, types, realism=())[0]


def test_grade_and_check():
    assert fidelity.grade([1.2, 0.8, None]) == "close" and fidelity.grade([2.5, 1.0]) == "near" and fidelity.grade([0.2]) == "off"
    assert fidelity.grade([None]) == "unchecked"
    assert fidelity.ratio(2, 1.7) == pytest.approx(3 / 2.7, abs=1e-3), "small counts are compared with one added to each"
    prod = {"rows_read_per_run": 2400.0, "bytes_read_per_run": 420_000_000.0, "rows_returned_per_run": 60.0}
    off = fidelity.check({"ok": True, "read_rows": 98304, "read_bytes": 6579214, "result_rows": 3568}, prod)
    assert off["grade"] == "off" and off["ratios"]["rows_read"] > 40 and off["ratios"]["bytes_read"] < 0.02
    close = fidelity.check({"ok": True, "read_rows": 2500, "read_bytes": 400_000_000, "result_rows": 60}, prod)
    assert close["grade"] == "close" and close["production"]["rows_returned_per_run"] == 60.0
    assert fidelity.check({"ok": True, "read_rows": 1}, None)["grade"] == "unchecked"
    assert fidelity.check({"ok": True, "read_rows": 900, "read_bytes": 1, "result_rows": 1}, prod, table_rows=3000)["scale_bound"]
    assert "scale_bound" not in fidelity.check({"ok": True, "read_rows": 900, "read_bytes": 1, "result_rows": 1}, prod, table_rows=100_000)
    table = fidelity.check_table({"rows": 1000, "uncompressed": 40_000_000, "bytes_on_disk": 10_000_000},
                                 {"rows": 2_250_000, "uncompressed_bytes": 91_000_000_000, "bytes_on_disk": 24_000_000_000})
    assert table["grade"] == "close" and table["real_row_bytes"] == pytest.approx(40444.4, abs=1)
    assert fidelity.check_table({"rows": 10}, {"rows": 6, "uncompressed_bytes": 1792})["grade"] == "unchecked", "a six-row table says nothing"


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


def test_corrections_move_the_fixture_towards_production():
    prof, cands, production, measured = _fit_case()
    assert fidelity.heaviest_column(cands[0], prof) == ("records", "body")
    fitted, changes = fidelity.corrections(cands, measured, production, prof)
    fx = fitted["tables"][0]["fixtures"][0]
    # the shared fixture follows the query that reads the most: 330 rows returned against 60
    assert fx["share"] == pytest.approx(0.1 * 60 / 330, rel=1e-3) and fx["min_rows"] == round(1000 * 60 / 330)
    # 36,000 bytes per row read against 175,000 in the pulled figures: that tenant's rows are about five times the average
    assert fx["size_factors"] == [{"column": "body", "factor": pytest.approx(175_000.0 / (172_800_000 / 4800), rel=1e-3)}]
    assert fitted["tables"][1]["fixtures"][0]["share"] == 0.2, "a six-row dimension table is left alone"
    assert prof["tables"][0]["fixtures"][0]["share"] == 0.1 and "size_factors" not in prof["tables"][0]["fixtures"][0], "the input is not changed"
    assert {c["what"] for c in changes} == {"share", "size of body"} and all(c["finding"] == "Q-001" for c in changes)
    same = {"Q-001": {"ok": True, "read_rows": 2400, "read_bytes": 430_000_000, "result_rows": 55}}
    assert fidelity.corrections(cands[:1], same, production, prof)[1] == [], "close enough: nothing to correct"
    # too few rows returned: the share is not raised above what the profile estimated (the sandbox table is smaller than the real one)
    few = {"Q-001": {"ok": True, "read_rows": 2400, "read_bytes": 430_000_000, "result_rows": 5}}
    again, changes = fidelity.corrections(cands[:1], few, production, fitted)
    assert again["tables"][0]["fixtures"][0]["share"] == 0.1 and again["tables"][0]["fixtures"][0]["share_estimated"] == 0.1
    assert fidelity.corrections(cands[:1], few, production, prof)[1] == [], "already at the estimate: no change"


class FitSandbox:
    """Answers each baseline from the fixture as it is now: rows returned follow the share, bytes follow the size factor."""
    realism = datagen.REALISM

    def __init__(self):
        self.profile = None
        self.reloads = []

    def measure(self, sql, params, runs):
        fx = self.profile["tables"][0]["fixtures"][0]
        factor = next((s["factor"] for s in fx.get("size_factors") or []), 1.0)
        returned = int(fx["share"] * 3300)
        heavy = "body" in sql
        return bench.Measurement(ok=True, read_rows=2400, read_bytes=int(2400 * (36000 * factor if heavy else 90)), result_rows=returned)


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


def test_fit_stops_when_close_and_undoes_a_round_that_made_it_worse():
    prof, cands, production, _ = _fit_case()
    sb = FitSandbox()
    sb.profile = prof

    def reload(changed, names):
        sb.profile = changed
        sb.reloads.append(sorted(names))

    rank = {"candidates": cands[:1]}
    fitted, history = bench.fit_to_production(sb, rank, prof, {"Q-001": production["Q-001"]}, reload, lambda m: None, rounds=3)
    assert len(history) == 1 and history[0]["kept"] and sb.reloads == [["records"]]
    assert history[0]["before"]["Q-001"]["grade"] == "off" and history[0]["after"]["Q-001"]["grade"] == "close"
    assert fitted["tables"][0]["fixtures"][0]["size_factors"][0]["factor"] == pytest.approx(4.86, abs=0.02)

    class Stubborn(FitSandbox):
        def measure(self, sql, params, runs):
            worse = "size_factors" in self.profile["tables"][0]["fixtures"][0]
            return bench.Measurement(ok=True, read_rows=2400 * (40 if worse else 1), read_bytes=2400 * 36000, result_rows=330)

    sb = Stubborn()
    sb.profile = prof
    kept, history = bench.fit_to_production(sb, rank, prof, {"Q-001": production["Q-001"]}, reload, lambda m: None, rounds=3)
    assert kept is prof and len(history) == 1 and not history[0]["kept"] and sb.profile is prof, "the round is undone and the fitting stops"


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


def test_real_sizes_override_the_estimate_and_say_which_they_were():
    facts = Facts(CATALOG, MATCH, None)
    widths = facts.column_sizes("clickhouse", "records")
    assert widths["body"]["mean_bytes"] == 36000.0 and widths["body"]["compress_ratio"] == 4.0
    assert facts.table_shape("clickhouse", "records")["parts"] == 47
    table = {"name": "records", "rows": 1, "columns": [
        {"name": "tenant_id", "kind": "key", "distinct": 30, "content": "uuid", "typical_bytes": 36, "source": "", "confidence": "low"},
        {"name": "body", "kind": "text", "content": "tool_call", "typical_bytes": 3000, "large_bytes": 200000, "source": "", "confidence": "low"}],
        "fixtures": []}
    profile.apply_facts(table, "clickhouse", facts)
    by = {c["name"]: c for c in table["columns"]}
    assert by["body"]["mean_bytes"] == 36000.0 and by["body"]["size_evidence"] == "real catalog"
    assert by["body"]["size_estimate"]["typical_bytes"] == 3000 and 10_000 < by["body"]["size_estimate"]["mean_bytes"] < 20_000
    assert by["body"]["typical_bytes"] == 3000, "the agent's spread is kept; only the mean is replaced"
    # real string columns nobody described are generated at their real size: they are part of the row's width
    assert by["attachment_enc"]["filler"] and by["attachment_enc"]["content"] == "ciphertext" and by["source_json"]["content"] == "json"
    assert "error_text" not in by, "a MATERIALIZED column is computed, never written"
    assert "duration_ms" not in by, "a number has its type's width already"
    blind = {"name": "records", "rows": 1, "columns": [dict(table["columns"][1], mean_bytes=None, size_evidence=None)], "fixtures": []}
    blind["columns"][0].pop("mean_bytes"), blind["columns"][0].pop("size_estimate")
    profile.apply_facts(blind, "clickhouse", facts, db_sizes=False)
    assert blind["columns"][0]["size_evidence"] == "agent estimate" and "mean_bytes" not in blind["columns"][0] and len(blind["columns"]) == 1


def test_a_table_name_in_two_databases_resolves_to_the_one_the_workload_reads():
    assert Facts(CATALOG, MATCH, None).tables("clickhouse")["records"]["database"] == "big"
    assert Facts(CATALOG, None, None).tables("clickhouse")["records"]["database"] == "small", "without a workload: the most rows, as before"
    cands = [{"finding": "Q-001", "id": "s1"}, {"finding": "Q-002", "id": "unknown"}]
    assert Facts(CATALOG, MATCH, None).production("clickhouse", cands) == {"Q-001": {
        "rows_read_per_run": 2400.0, "bytes_read_per_run": 420_000_000.0, "rows_returned_per_run": 60.0, "read_bytes": 4_200_000_000,
        "executions": 10, "aggregate": None}}
    # the workload file knows the heaviest single run: when it is many times the mean, the mean mixes light and heavy runs
    match = json.loads(json.dumps(MATCH))
    match["engines"]["clickhouse"]["sites"]["s1"]["hashes"] = ["h"]
    workload = {"connections": {"ch": {"engine": "clickhouse", "queries": [{"hash": "h", "max_read_bytes": 5_040_000_000}]}}}
    prod = Facts(CATALOG, match, None, workload).production("clickhouse", cands)["Q-001"]
    assert prod["max_bytes_read_per_run"] == 5_040_000_000
    fid = fidelity.check({"ok": True, "read_rows": 2400, "read_bytes": 430_000_000, "result_rows": 55}, prod)
    assert fid["production_spread"] == 12.0 and fid["mean_hides_spread"] and fid["grade"] == "close"


def test_profile_prompt_and_schema_ask_for_sizes_and_stay_compatible():
    rank = {"engine": "clickhouse", "engine_version": "25.8", "table_definitions": [{"name": "records", "create_sql": "CREATE TABLE records (a String)"}],
            "candidates": []}
    prompt = profile.build_prompt(rank)
    assert "## Sizes: how many bytes a value takes" in prompt and "typical_bytes" in prompt and "{sizes}" not in prompt
    assert "duplicate_share" in prompt
    assert "## Sizes" in profile.build_prompt({**rank, "engine": "postgres", "engine_version": "17"})
    assert not any(t in load_prompt("profile_sizes") for t in ("{tables}", "{candidates}", "{engine}")), "it is pasted into prompts filled by token"
    col = load_schema("profile_output")["properties"]["tables"]["items"]["properties"]["columns"]["items"]
    assert set(col["required"]) == {"name", "kind", "source", "confidence"}, "an old profile, without sizes, is still valid"
    assert set(col["properties"]["content"]["enum"]) - {None} == set(sizes.CONTENT_KINDS)
    cleaned = profile.clean_column({"name": "r", "kind": "text", "content": "json", "typical_bytes": 300, "large_bytes": 9000, "size_basis": "x",
                                    "size_confidence": "low", "avg_len": None, "source": "s", "confidence": "low"})
    assert cleaned["typical_bytes"] == 300 and cleaned["content"] == "json" and "avg_len" not in cleaned


def test_disk_estimate_counts_stated_sizes_and_compression():
    cols = [{"name": "a", "kind": "key", "distinct": 5}, {"name": "r", "kind": "text", "content": "json", "mean_bytes": 40000}]
    assert bench.estimated_row_bytes(cols) == 56, "realism off: as before"
    assert bench.estimated_row_bytes(cols, ("sizes",)) == 40016, "random text does not compress"
    assert bench.estimated_row_bytes(cols, ("sizes", "content")) == 10016
    heavy = [{"id": "Q", "share": 0.1, "size_factors": [{"column": "r", "factor": 5}]}]
    assert bench.estimated_row_bytes(cols, ("sizes", "content"), heavy) == 14016


def test_report_carries_the_grade(tmp_path):
    rank = {"engine": "clickhouse", "engine_version": "25.8", "agent": {}, "table_definitions": [], "candidates": [{
        "finding": "Q-001", "id": "s1", "title": "t", "severity": "high", "confidence": "high", "site": {"file": "a.go", "line": 1},
        "tables": [], "params": {}, "baseline_sql": "SELECT 1", "original_sql": "SELECT 1", "variants": []}]}
    base = bench.Measurement(ok=True, read_rows=2640, read_bytes=400_000_000, result_rows=60).to_dict()
    fid = fidelity.check(base, MATCH["engines"]["clickhouse"]["sites"]["s1"])
    result = {"evidence_tier": "profile-based synthetic", "realism": list(datagen.REALISM), "scales": [{
        "fraction": 1.0, "tables": [{"name": "records", "rows": 10, "bytes_on_disk": 5, "parts": 4, "duplicate_share": 0.1,
                                     "fidelity": {"grade": "near", "ratios": {"row_bytes": 0.5, "compression": 1.1}}}],
        "findings": [{"finding": "Q-001", "baseline": base, "variants": [], "fidelity": fid}],
        "fit": [{"round": 1, "kept": True, "changes": []}]}]}
    data = report.build_findings(rank, {"tables": []}, result)
    assert data["findings"][0]["fidelity"]["grade"] == "close" and data["fit"][0]["kept"] and data["realism"] == list(datagen.REALISM)
    html = report.render_html(data)
    assert "sandbox reads like production (within x1.5)" in html and "rows read x1.1 of production" in html
    assert "real table: row width 1/2, compression x1.1" in html and "10% duplicate versions" in html
    old = report.build_findings(rank, {"tables": []}, {"evidence_tier": "x", "scales": [{"fraction": 1.0, "tables": [], "findings": [
        {"finding": "Q-001", "baseline": base, "variants": []}]}]})
    assert old["findings"][0]["fidelity"] is None and "Sandbox against production" not in report.render_html(old), "an old bench.json still renders"


def _runtime():
    try:
        return find_runtime()
    except Exception:
        return None


@pytest.mark.sandbox
@pytest.mark.skipif(_runtime() is None, reason="no container runtime")
def test_generated_payloads_have_their_size_shape_and_duplicates_on_a_real_sandbox():
    definition = {"name": "records", "create_sql": (
        "CREATE TABLE records (tenant_id LowCardinality(String), started_at DateTime, source_id UInt64, meta String, body String, "
        "sealed Nullable(String), doc JSON, shown String MATERIALIZED substring(body, 1, 10), ingested_at DateTime) "
        "ENGINE = ReplacingMergeTree(ingested_at) PARTITION BY toYYYYMM(started_at) ORDER BY (tenant_id, started_at, source_id)")}
    cols = [{"name": "tenant_id", "kind": "key", "distinct": 20, "content": "uuid"}, {"name": "started_at", "kind": "timestamp", "days_back": 60},
            {"name": "source_id", "kind": "unique"}, {"name": "ingested_at", "kind": "timestamp", "days_back": 60},
            {"name": "meta", "kind": "text", "content": "tool_call", "typical_bytes": 300, "large_bytes": 5000},
            {"name": "body", "kind": "text", "content": "llm_messages", "mean_bytes": 20000, "typical_bytes": 3000, "large_bytes": 200000},
            {"name": "sealed", "kind": "text", "content": "ciphertext", "typical_bytes": 500},
            {"name": "doc", "kind": "text", "content": "json", "typical_bytes": 200},
            {"name": "shown", "kind": "text", "typical_bytes": 10}]
    fixtures = [{"id": "Q-001", "share": 0.05, "min_rows": 50, "values": [{"column": "tenant_id", "value": "acme"}],
                 "size_factors": [{"column": "body", "factor": 3.0}]}]
    placed = datagen.place_fixtures([{"name": "records", "fixtures": fixtures}])
    with ClickHouseSandbox("25.8") as sb:
        assert sb.realism == (), "outside a benchmark the sandbox is a plain server"
        sb.realism = datagen.REALISM
        sb.create_table(definition)
        types = sb.column_types("records")
        assert "shown" not in types, "a MATERIALIZED column is not written"
        assert sb.plan_parts(definition, 3.4, 0.25) == 2, "three parts wanted in each partition: two loaded, one of duplicate versions"
        assert sb.plan_parts({"name": "plain", "create_sql": "CREATE TABLE plain (a Int8) ENGINE = MergeTree ORDER BY a"}, 3.4) == 3
        statements = sb.insert_statements("records", 20_000, cols, types, fixtures=fixtures, placed=placed)
        assert len(statements) == 2, "one load step per part wanted in each partition"
        sb.load("records", statements)
        layout = sb.rows("SELECT count() AS parts, uniqExact(partition_id) AS partitions FROM system.parts WHERE table = 'records' AND active")[0]
        assert int(layout["parts"]) == 2 * int(layout["partitions"]), "exactly the planned number of parts in every partition"
        r = sb.rows("SELECT avg(length(body)) AS mean, median(length(body)) AS med, max(length(body)) AS top, "
                    "avgIf(length(body), tenant_id = 'acme') AS heavy, avgIf(length(body), tenant_id != 'acme') AS usual, "
                    "min(isValidJSON(body)) AS messages_valid, min(isValidJSON(meta)) AS meta_valid, avg(length(meta)) AS meta_mean, "
                    "any(length(tenant_id)) AS id_len FROM records")[0]
        assert 14_000 < float(r["usual"]) < 26_000, "the mean is the stated (real) one"
        assert float(r["med"]) < float(r["mean"]) / 1.5 and int(r["top"]) > 5 * float(r["mean"]), "a long tail, not a constant"
        assert 2.3 < float(r["heavy"]) / float(r["usual"]) < 3.8, "the fixture's rows are three times as heavy"
        assert int(r["messages_valid"]) == 1 and int(r["meta_valid"]) == 1, "JSON content is JSON"
        assert 300 < float(r["meta_mean"]) < 1200
        c = sb.rows("SELECT name, data_uncompressed_bytes / data_compressed_bytes AS ratio FROM system.columns "
                    "WHERE table = 'records' AND name IN ('body', 'sealed')")
        ratio = {x["name"]: float(x["ratio"]) for x in c}
        assert ratio["body"] > 2.0 > ratio["sealed"], "payloads compress like payloads, ciphertext does not"
        marks = sb.rows("SELECT sum(rows) / sum(marks) AS per_mark FROM system.parts WHERE table = 'records' AND active")[0]
        assert float(marks["per_mark"]) < 2000, "wide rows make small granules (10 MB each), not 8,192 rows"
        done = sb.add_versions(definition, 0.25)
        assert done["duplicate_share"] == 0.25 and done["parts_per_partition"] == 3.0, "the versions are one more part in each partition"
        n = sb.rows("SELECT (SELECT count() FROM records) AS every, (SELECT count() FROM records FINAL) AS final")[0]
        assert int(n["final"]) == 20_000 and 1.15 < int(n["every"]) / 20_000 < 1.35, "a quarter of the rows exist in two versions"
        before = sb.rows("SELECT count() AS parts FROM system.parts WHERE table = 'records' AND active")[0]["parts"]
        # a variant's copy keeps the part layout and the duplicate versions
        sb.apply_setup(["CREATE TABLE calls__codecop_variant AS records ENGINE = ReplacingMergeTree(ingested_at) PARTITION BY toYYYYMM(started_at) "
                        "ORDER BY (started_at, tenant_id, source_id)", "INSERT INTO calls__codecop_variant SELECT * FROM records"])
        v = sb.rows("SELECT (SELECT count() FROM calls__codecop_variant) AS every, (SELECT count() FROM calls__codecop_variant FINAL) AS final, "
                    "(SELECT count() FROM system.parts WHERE table = 'calls__codecop_variant' AND active) AS parts")[0]
        assert int(v["final"]) == 20_000 and int(v["every"]) == int(n["every"]), "the copy still holds the duplicate versions"
        assert int(v["parts"]) == int(before), "and has the same number of parts"
        sb.undo_setup(["CREATE TABLE calls__codecop_variant AS records ENGINE = MergeTree ORDER BY tuple()"])
    assert math.isfinite(float(r["mean"])) and json.dumps(done)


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


@pytest.mark.sandbox
@pytest.mark.skipif(_runtime() is None, reason="no container runtime")
def test_postgres_payloads_have_their_size_and_compress_on_a_real_sandbox():
    from codecop.engines.postgres import PostgresSandbox
    definition = {"name": "public.records", "create_sql": "CREATE TABLE public.records (id bigint PRIMARY KEY, tenant text NOT NULL, body jsonb, "
                                                         "note text, sealed text, title varchar(40))"}
    cols = [{"name": "id", "kind": "unique"}, {"name": "tenant", "kind": "key", "distinct": 20},
            {"name": "body", "kind": "text", "content": "json", "typical_bytes": 4000, "large_bytes": 60000},
            {"name": "note", "kind": "text", "content": "text", "mean_bytes": 6000},
            {"name": "sealed", "kind": "text", "content": "ciphertext", "typical_bytes": 6000},
            {"name": "title", "kind": "text", "content": "text", "typical_bytes": 300}]
    fixtures = [{"id": "Q-001", "share": 0.05, "min_rows": 20, "values": [{"column": "tenant", "value": "acme"}],
                 "size_factors": [{"column": "note", "factor": 3.0}]}]
    placed = datagen.place_fixtures([{"name": "public.records", "fixtures": fixtures}])
    with PostgresSandbox("17") as sb:
        sb.create_table(definition)
        types = sb.column_types("public.records")
        for stmt in sb.insert_statements("public.records", 4000, cols, types, fixtures=fixtures, placed=placed):
            sb.execute(stmt)
        sb.finish_table(definition)
        r = sb.rows("SELECT count(*) AS n, avg(length(note)) FILTER (WHERE tenant <> 'acme') AS note_mean, "
                    "avg(length(note)) FILTER (WHERE tenant = 'acme') AS heavy, "
                    "percentile_cont(0.5) WITHIN GROUP (ORDER BY length(body::text)) AS body_median, max(length(body::text)) AS body_top, "
                    "avg(length(note))::float8 / avg(pg_column_size(note)) AS note_ratio, "
                    "avg(length(sealed))::float8 / avg(pg_column_size(sealed)) AS sealed_ratio, max(length(title)) AS title_top FROM public.records")[0]
        assert r["n"] == 4000
        assert 4500 < float(r["note_mean"]) < 7500, "the stated mean"
        assert 2.3 < float(r["heavy"]) / float(r["note_mean"]) < 3.8, "the fixture's rows are three times as heavy"
        assert 3000 < float(r["body_median"]) < 5500 and int(r["body_top"]) > 25_000, "a median with a long tail"
        assert float(r["note_ratio"]) > 1.8 > float(r["sealed_ratio"]), "TOAST compresses text and JSON, not ciphertext"
        assert int(r["title_top"]) <= 40, "a varchar(n) column is cut to its length"
