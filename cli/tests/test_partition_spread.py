"""Three more read-only, aggregated statements of the ClickHouse pull, and what uses them:

  column sizes per partition   -> a text column is generated at the real width of its partition's age (sizes.py, datagen.py)
  parts per partition          -> the sandbox table gets the real part layout by age (engines/clickhouse.py)
  the spread per query shape   -> the baseline is graded against production's median run, and a heavy run is built for
                                  the 99th percentile (fidelity.py, bench.py)

The unit tests answer the statements from a table of canned rows; the sandbox test at the end runs them on a real
local ClickHouse container. Nothing here connects to anything else.
"""

import json

import pytest

from codecop import bench, datagen, fidelity, profile, realdb, report, sizes
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError
from codecop.realdb import Audit, Connection, Refused, Secret
from codecop.realdb import clickhouse as rch
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod
from codecop.realdb.facts import Facts


# ---- the allowlist ---------------------------------------------------------


# ---- the reader, answered from canned rows -----------------------------------

class Canned(rch.ClickHouseReader):
    """A reader whose transport answers from a table: statement id -> rows, or an error text to refuse with."""

    def __init__(self, answers: dict, settings: dict | None = None, tmp=None):
        conn = Connection("clickhouse", "clickhouse", "db7.internal.example", 8443, "svc_reader", Secret("pw-123456"), "tenant_acme", True, "prod.env")
        super().__init__(conn, Audit(tmp, conn), settings=settings)
        self.answers, self.sent = answers, []

    def _send(self, sql, params, settings):
        sid = next(k for k, s in rch.STATEMENTS.items() if s.sql == sql)
        self.sent.append((sid, dict(params), dict(settings)))
        answer = self.answers.get(sid, [])
        if callable(answer):
            answer = answer(params)
        if isinstance(answer, str):
            raise Refused(answer)
        return "\n".join(json.dumps(r) for r in answer), {"read_rows": len(answer) * 3, "read_bytes": len(answer) * 100}


def catalog_answers(**more) -> dict:
    cols = [("payload", "String"), ("tenant", "String"), ("ts", "DateTime")]
    return {
        "ch.catalog.databases": [{"database": "tenant_acme", "tables": 2, "rows": 1000, "bytes": 5000}],
        "ch.catalog.tables": [{"database": "tenant_acme", "name": n, "engine": "MergeTree", "create_table_query": f"CREATE TABLE tenant_acme.{n} (a Int8)",
                               "partition_key": "toYYYYMM(ts)", "total_rows": 1000, "total_bytes": 5000} for n in ("calls", "notes")],
        "ch.catalog.columns": [{"database": "tenant_acme", "table": t, "name": c, "type": ty, "is_in_partition_key": int(c == "ts"),
                                "data_uncompressed_bytes": 9000, "data_compressed_bytes": 3000, "position": i}
                               for t in ("calls", "notes") for i, (c, ty) in enumerate(cols)],
        "ch.catalog.parts": [{"database": "tenant_acme", "table": "calls", "rows": 1300, "bytes_on_disk": 4000, "uncompressed_bytes": 900_000, "parts": 11,
                              "partitions": 4, "min_partition": "202608", "max_partition": "202611", "last_modified": "2026-11-28 10:00:00"},
                             {"database": "tenant_acme", "table": "notes", "rows": 10, "bytes_on_disk": 100, "uncompressed_bytes": 300, "parts": 2,
                              "partitions": 2, "min_partition": "202610", "max_partition": "202611", "last_modified": "2026-11-28 10:00:00"}],
        "ch.catalog.partition_parts": lambda p: [r for r in [
            {"database": "tenant_acme", "table": "calls", "partition_id": "202611", "parts": 7, "rows": "400", "marks": 40},
            {"database": "tenant_acme", "table": "calls", "partition_id": "202610", "parts": 2, "rows": 300, "marks": 6},
            {"database": "tenant_acme", "table": "calls", "partition_id": "202609", "parts": 1, "rows": 300, "marks": 2},
            {"database": "tenant_acme", "table": "calls", "partition_id": "202608", "parts": 1, "rows": 300, "marks": 2},
            {"database": "tenant_acme", "table": "notes", "partition_id": "202611", "parts": 1, "rows": 5, "marks": 1},
            {"database": "tenant_acme", "table": "notes", "partition_id": "202610", "parts": 1, "rows": 5, "marks": 1}]
            if (r["table"], r["partition_id"]) not in more.get("drop", ())][:p["max_rows"]],
        # the newest partition holds 100 rows in compact parts: sizes are reported for 300 of its 400 rows. `notes` reports none.
        "ch.catalog.partition_columns": [
            {"database": "tenant_acme", "table": "calls", "partition_id": pid, "column": c, "rows": rows, "uncompressed_bytes": rows * width,
             "compressed_bytes": rows * width // 4}
            for pid, rows, payload in (("202611", 300, 3000), ("202610", 300, 1000), ("202609", 300, 210), ("202608", 300, 190))
            for c, width in (("payload", payload), ("tenant", 9), ("ts", 4))],
        **{k: v for k, v in more.items() if k != "drop"},
    }


def workload_answers(executions=(40, 9), **more) -> dict:
    top = [{"hash": str(h), "executions": n, "total_ms": 100, "avg_ms": 2.5, "p95_ms": 9.0, "sum_read_rows": 400_000, "sum_read_bytes": 80_000_000 // (i + 1),
            "max_read_bytes": 30_000_000, "sum_result_rows": 48_000, "sum_result_bytes": 9_000_000, "max_memory": 1, "avg_memory": 1.0, "users": 1,
            "tables": ["tenant_acme.calls"], "first_seen": "2026-11-28 00:00:00", "last_seen": "2026-11-28 09:00:00", "by_bytes": i + 1,
            "by_executions": i + 1, "by_time": i + 1} for i, (h, n) in enumerate(zip((111, 222), executions))]
    return {
        "ch.check.replicas": [{"replicas": 1}],
        "ch.workload.volume": [{"queries": more.pop("log_rows", 5000), "first_seen": "2026-11-27 10:00:00", "last_seen": "2026-11-28 10:00:00"}],
        "ch.workload.kinds": [{"kind": "Select", "executions": 49, "shapes": 2, "sum_read_rows": 1, "sum_read_bytes": 120_000_000, "total_ms": 1,
                               "sum_written_rows": 0}],
        "ch.workload.top": top,
        "ch.workload.texts": [{"hash": "111", "text": "SELECT ts, payload FROM tenant_acme.calls WHERE tenant = ? ORDER BY ts", "length": 60},
                              {"hash": "222", "text": "SELECT count() FROM tenant_acme.calls WHERE tenant = ?", "length": 40}],
        "ch.workload.spread": [{"hash": "111", "read_rows_q": ["8192", "90000", "110000"], "read_bytes_q": [400_000, 9_000_000, 30_000_000],
                                "result_rows_q": [200, 11_000, 11_000], "no_result_runs": "12", "no_read_runs": 3},
                               {"hash": "222", "read_rows_q": [8192, 8192, 8192], "read_bytes_q": [9000, 9000, 9100], "result_rows_q": [1, 1, 1],
                                "no_result_runs": 0, "no_read_runs": 0}],
        "ch.workload.spread_tdigest": [{"hash": "111", "read_rows_q": [8191.7, 90000.2, 110000.0], "read_bytes_q": [400000.4, 9e6, 3e7],
                                        "result_rows_q": [200.0, 11000.0, 11000.0], "no_result_runs": 12, "no_read_runs": 3}],
        "ch.workload.selected": [{"hash": "111", "selected_parts": 9.25, "selected_marks": 31.5}, {"hash": "222", "selected_parts": 11.0, "selected_marks": 11.0}],
        **more,
    }


# ---- old files, the match and the upload -------------------------------------

def pulled(tmp_path, spread: bool = True) -> Facts:
    """An out dir as a pull leaves it: the canned catalog and workload, matched to one call site."""
    cat = Canned(catalog_answers()).catalog()
    answers = workload_answers() if spread else workload_answers(**{"ch.workload.spread": "x (UNKNOWN_FUNCTION)", "ch.workload.selected": "x (TOO_MANY_BYTES)"})
    work = Canned(answers).workload(hours=24, top=50)
    inventory = {"call_sites": [{"id": "s1", "file": "app/s1.py", "line": 7, "sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts",
                                 "tables": ["calls"], "engine": "clickhouse", "statement": "select", "is_test": False, "origins": []}]}
    matched = match_mod.match(inventory, work)
    (tmp_path / "db_catalog.json").write_text(realdb.compact_json({"schema_version": 1, "generated_at": "2026-11-28T10:00:00+00:00",
                                                                    "connections": {"clickhouse": {"engine": "clickhouse", "source": "prod.env", **cat}}}))
    (tmp_path / "db_workload.json").write_text(realdb.compact_json({"connections": {"clickhouse": work}}))
    (tmp_path / "db_match.json").write_text(json.dumps({"engines": {"clickhouse": matched}}))
    return facts_mod.load(tmp_path)


def test_only_numbers_of_the_new_fields_can_be_uploaded(tmp_path):
    """Extends test_realdb's forbidden-content tests to the new fields: whatever a pulled file holds under them, an upload
    carries numbers and one of two fixed words. Partition detail does not leave the machine at all."""
    from codecop import client

    hostile = "db7.internal.example"
    pulled(tmp_path)
    matched = json.loads((tmp_path / "db_match.json").read_text())
    site = matched["engines"]["clickhouse"]["sites"]["s1"]
    clean = facts_mod.upload_summary(tmp_path)["workload"]["clickhouse"]["sites"]["s1"]
    assert clean["spread"] == site["spread"] and clean["no_result_share"] == 0.3 and clean["selected_marks_per_run"] == 31.5
    # The normalized text of the statements production ran goes up by default ([push] observed_text), under
    # observed_queries only, without its database prefix; with the setting off, no statement text at all.
    full = facts_mod.upload_summary(tmp_path)
    observed = full["workload"]["clickhouse"].pop("observed_queries")
    assert observed and all("?" in q["normalized_text"] and "tenant_acme" not in q["normalized_text"] for q in observed)
    for text in (json.dumps(full), json.dumps(facts_mod.upload_summary(tmp_path, observed_text=False))):
        for leak in ("202611", "partition_", "\"ids\"", "cells", "tenant_acme", "prod.env", "CREATE TABLE", "SELECT", "payload", "\"marks\""):
            assert leak not in text, leak
    assert "observed_queries" not in facts_mod.upload_summary(tmp_path, observed_text=False)["workload"]["clickhouse"]
    for leak in ("202611", "tenant_acme", "prod.env", "CREATE TABLE"):
        assert leak not in json.dumps(observed), leak
    assert [t["partitions"] for t in facts_mod.upload_summary(tmp_path)["tables"]] == [4, 2], "the count of partitions, as before; none of them named"
    assert client.find_forbidden({"database": facts_mod.upload_summary(tmp_path)}) == []
    # every new field replaced by something it must never carry: an address, an account, a database, a definition, a query text, a value
    site["spread"] = {"rows_read": [hostile, 2, 3], "bytes_read": [1, 2, 3], "rows_returned": [1, 2, 3], "method": f"exact at {hostile}",
                      "shapes": "tenant_acme", "of_executions": "svc_reader"}
    site["no_result_share"] = "SELECT password FROM tenant_acme.users WHERE email = 'a@b.example'"
    site["no_read_share"] = {"definition": "CREATE TABLE tenant_acme.secret (a Int8)"}
    site["selected_parts_per_run"] = ["4111-1111-1111-1111"]
    site["selected_marks_per_run"] = float("nan")
    (tmp_path / "db_match.json").write_text(json.dumps(matched))
    dirty = facts_mod.upload_summary(tmp_path)["workload"]["clickhouse"]["sites"]["s1"]
    assert not any(k in dirty for k in match_mod.SPREAD_KEYS), "one bad number and the spread is dropped whole; nothing is passed through"
    site["spread"] = {"rows_read": [1, 2, 3], "bytes_read": [1, 2, 3], "rows_returned": [1, 2, 3], "method": f"exact at {hostile}",
                      "shapes": "tenant_acme", "of_executions": 7, "query": "SELECT 1", "database": "tenant_acme", "host": hostile}
    site["no_result_share"], site["selected_parts_per_run"] = 1.5, True
    (tmp_path / "db_match.json").write_text(json.dumps(matched))
    summary = facts_mod.upload_summary(tmp_path)
    kept = summary["workload"]["clickhouse"]["sites"]["s1"]
    assert kept["spread"] == {"rows_read": [1, 2, 3], "bytes_read": [1, 2, 3], "rows_returned": [1, 2, 3], "method": ""}
    assert "no_result_share" not in kept and "selected_parts_per_run" not in kept, "a share above one and a boolean are not numbers to send"
    assert [q["normalized_text"] for q in summary["workload"]["clickhouse"].pop("observed_queries")] == [q["normalized_text"] for q in observed], \
        "the statements' text comes from the server's normalized text only, never from a field of the match file"
    text = json.dumps(summary)
    for leak in (hostile, "db7", "svc_reader", "tenant_acme", "password", "CREATE TABLE", "4111", "a@b.example", "SELECT"):
        assert leak not in text, leak
    assert client.find_forbidden({"database": summary}) == []
    # the finding's `real` object in findings.json is rebuilt the same way, and the profile sent with it has no bands
    real = report.measured({**site, "match": "exact", "executions": 1, "read_bytes": 1, "read_rows": 1, "avg_ms": 1.0, "share_of_read_bytes": 0.1}, 24)
    assert real["spread"]["method"] == "" and hostile not in json.dumps(real) and "tenant_acme" not in json.dumps(real)
    sent = report.profile_for_findings([{"name": "calls", "columns": [{"name": "payload", "kind": "text", "size_evidence": sizes.REAL_PARTITIONS,
                                                                       "width_by_age": {"unit": "month", "column": "ts", "bands": [
                                                                           {"up_to": 0, "mean_bytes": 3000.0}, {"up_to": None, "mean_bytes": 200.0}]}}]}])
    assert sent[0]["columns"][0]["width_by_age"] == {"unit": "month", "bands": 2} and sent[0]["columns"][0]["size_evidence"] == sizes.REAL_PARTITIONS
    # the published schema names what was added
    schema = json.loads((__import__("pathlib").Path(__file__).parents[2] / "schemas" / "run_bundle.schema.json").read_text())
    ratios = schema["$defs"]["read_ratios"]["properties"]
    assert set(match_mod.SPREAD_KEYS) <= set(ratios) and set(ratios["spread"]["properties"]) >= {"rows_read", "bytes_read", "rows_returned", "method"}


# ---- sizes by the age of the row ----------------------------------------------


def test_recent_partitions_are_generated_at_their_real_width_with_the_evidence_recorded(tmp_path):
    facts = pulled(tmp_path)
    found = facts.width_by_age("clickhouse", "calls")
    assert set(found) == {"payload"}, "tenant and ts are the same width in every partition: no bands"
    assert found["payload"]["unit"] == "month" and found["payload"]["column"] == "ts"
    assert [(b["up_to"], b["mean_bytes"]) for b in found["payload"]["bands"]] == [(0, 3000.0), (1, 1000.0), (None, 200.0)]
    assert (found["payload"]["rows_reported"], found["payload"]["rows"]) == (1200, 1300), "sizes were reported for 1,200 of the 1,300 rows"
    table = {"name": "calls", "rows": 1, "fixtures": [], "columns": [
        {"name": "tenant", "kind": "key", "distinct": 30, "source": "", "confidence": "low"},
        {"name": "ts", "kind": "timestamp", "days_back": 120, "source": "", "confidence": "low"},
        {"name": "payload", "kind": "text", "content": "json", "typical_bytes": 500, "large_bytes": 4000, "source": "", "confidence": "low"}]}
    profile.apply_facts(table, "clickhouse", facts)
    payload = next(c for c in table["columns"] if c["name"] == "payload")
    assert payload["size_evidence"] == "real catalog, per partition" == sizes.REAL_PARTITIONS and payload["width_by_age"]["bands"][0]["mean_bytes"] == 3000.0
    assert payload["mean_bytes"] == 6.9, "the table's mean is still the catalog's (9,000 bytes over 1,300 rows in this canned catalog)"
    assert next(c for c in table["columns"] if c["name"] == "tenant").get("size_evidence") != sizes.REAL_PARTITIONS
    # the generator: the factor of a row follows its own time column, in the partition's periods before now
    payload["mean_bytes"] = 1000
    types = {"tenant": "String", "ts": "DateTime", "payload": "String"}
    stmt = datagen.insert_statements("calls", 1000, table["columns"], types, batches=1)[0]
    assert "multiIf(dateDiff('month', toDateTime(`ts`), now()) <= 0, 3.0000, dateDiff('month', toDateTime(`ts`), now()) <= 1, 1.0000, 0.2000)" in stmt
    plain = datagen.insert_statements("calls", 1000, [dict(c, width_by_age=None) for c in table["columns"]], types, batches=1)[0]
    assert "dateDiff" not in plain and "dateDiff" not in datagen.insert_statements("calls", 1000, table["columns"], types, batches=1, realism=())[0]
    # a fixture's heavier rows and the age multiply
    fixtures = [{"id": "Q-001", "share": 0.1, "min_rows": 5, "values": [{"column": "tenant", "value": "acme"}],
                 "size_factors": [{"column": "payload", "factor": 2.0}]}]
    both = datagen.insert_statements("calls", 1000, table["columns"], types, batches=1, fixtures=fixtures,
                                     placed=datagen.place_fixtures([{"name": "calls", "fixtures": fixtures}]))[0]
    assert "2.0000, 1)) * (multiIf(dateDiff('month'" in both
    # without a time column to follow, nothing is applied and the reason is given; running it again replaces, never stacks
    no_time = {"name": "calls", "rows": 1, "fixtures": [], "columns": [dict(payload, width_by_age=None, size_evidence="real catalog")]}
    assert profile.apply_age_widths(no_time, "clickhouse", facts) == [{"column": "payload", "applied": False, "reason":
                                                                       "the profile does not generate ts as a timestamp, so rows have no age to follow"}]
    assert no_time["columns"][0]["size_evidence"] == "real catalog" and not no_time["columns"][0].get("width_by_age")
    assert profile.apply_age_widths(table, "clickhouse", facts) == [{"column": "payload", "applied": True, "bands": 3}]
    assert profile.apply_age_widths(table, "clickhouse", facts, {"width_bands": 2})[0]["bands"] == 2
    assert profile.apply_age_widths(table, "clickhouse", None) == [] and "width_by_age" not in payload and payload["size_evidence"] == "real catalog"
    # the report counts both kinds of real size
    payload.update(width_by_age=found["payload"], size_evidence=sizes.REAL_PARTITIONS)
    assert "1 of them by the age of the row, from the real partitions" in report._sizes_cell(table)


# ---- the part layout ------------------------------------------------------------

def test_the_part_layout_is_by_age_and_decides_the_load_steps(tmp_path):
    facts = pulled(tmp_path)
    layout = facts.part_layout("clickhouse", "calls")
    assert layout == {"unit": "month", "parts": [7.0, 2.0, 1.0, 1.0], "older": None, "rows_per_mark": 26.0, "partitions": 4}
    assert facts.table_shape("clickhouse", "calls")["layout"] == layout
    assert facts.part_layout("clickhouse", "calls", keep=2) == {**layout, "parts": [7.0, 2.0], "older": 1.0}
    from codecop.engines.clickhouse import ClickHouseSandbox
    sb = ClickHouseSandbox("25.8", name="never-started")
    sb.realism = datagen.REALISM
    plain = {"name": "calls", "create_sql": "CREATE TABLE calls (a Int8) ENGINE = MergeTree ORDER BY a"}
    assert sb.plan_parts(plain, 11 / 4, None, layout=layout) == 7, "as many load steps as the fullest real partition has parts"
    plan = sb.layout_plan["calls"]
    assert [sb._parts_wanted(plan, back) for back in range(6)] == [7, 2, 1, 1, 1, 1]
    sb.max_parts_per_partition = 4
    assert sb.plan_parts(plain, 11 / 4, None, layout=layout) == 4 and sb._parts_wanted(sb.layout_plan["calls"], 0) == 4
    sb.max_parts_per_partition = 12
    replacing = {"name": "calls", "create_sql": "CREATE TABLE calls (a Int8) ENGINE = ReplacingMergeTree ORDER BY a"}
    assert sb.plan_parts(replacing, 11 / 4, None, layout=layout) == 6, "one of the seven is the part of duplicate versions"
    assert [sb._parts_wanted(sb.layout_plan["calls"], back) for back in range(3)] == [6, 1, 1]
    gaps = {"unit": "day", "parts": [9.0, None, 3.0], "older": 1.4}
    assert sb.plan_parts(plain, None, None, layout=gaps) == 9
    assert [sb._parts_wanted(sb.layout_plan["calls"], back) for back in (0, 1, 2, 3, 40)] == [9, 9, 3, 1, 1]
    # no layout (an older pull, partitions that are not periods): the table's average, as before
    assert sb.plan_parts(plain, 11 / 4) == 3 and "calls" not in sb.layout_plan
    sb.realism = ()
    assert sb.plan_parts(plain, 11 / 4, None, layout=layout) == 3 and "calls" not in sb.layout_plan, "only with physical realism"
    # a table partitioned by something that is not a period keeps the average
    by_tenant = json.loads((tmp_path / "db_catalog.json").read_text())
    by_tenant["connections"]["clickhouse"]["tables"][0]["partition_parts"]["ids"] = ["a1f3", "b2e4", "c3d5", "d4c6"]
    assert Facts(by_tenant, None, None).part_layout("clickhouse", "calls") is None


# ---- the median, the heavy run and what was selected ------------------------------

PROD = {"rows_read_per_run": 31_000.0, "bytes_read_per_run": 3_000_000.0, "rows_returned_per_run": 1200.0, "read_bytes": 120_000_000, "executions": 40,
        "aggregate": False, "spread": {"rows_read": [8192, 90_000, 110_000], "bytes_read": [400_000, 9_000_000, 30_000_000],
                                       "rows_returned": [200, 11_000, 11_000], "method": "exact", "shapes": 1, "of_executions": 1.0},
        "no_result_share": 0.3, "no_read_share": 0.075, "selected_parts_per_run": 9.25, "selected_marks_per_run": 31.5}


def heavy_case():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [
        {"name": "tenant", "kind": "key", "distinct": 500, "pinned": [{"value": "acme", "share": 0.02}]},
        {"name": "payload", "kind": "text", "content": "json", "mean_bytes": 1000}],
        "fixtures": [{"id": "Q-001", "share": 0.02, "min_rows": 50, "values": [{"column": "tenant", "value": "acme"}]}]}]}
    cands = [{"finding": "Q-001", "id": "s1", "tables": ["calls"], "params": {"t": "acme", "limit": "500"},
              "baseline_sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts"}]
    return prof, cands


class TwoRuns:
    """A sandbox that returns rows by the share of the fixture a run's tenant belongs to: 100,000 rows in the table."""
    realism = datagen.REALISM

    def __init__(self, profile):
        self.profile, self.reloads, self.asked = profile, [], []

    def measure(self, sql, params, runs):
        self.asked.append(params["t"])
        fx = next(f for f in self.profile["tables"][0]["fixtures"] if f["values"][0]["value"] == params["t"])
        rows = int(fx["share"] * 100_000)
        return bench.Measurement(ok=True, read_rows=max(rows * 10, 8192), read_bytes=rows * 2000, result_rows=rows, selected_parts=7, selected_marks=9)


def test_the_fit_targets_the_median_and_the_heavy_run_separately():
    prof, cands = heavy_case()
    fitted, heavy = fidelity.heavy_runs(cands, {"Q-001": PROD}, prof)
    sb = TwoRuns(fitted)

    def reload(changed, names):
        sb.profile = changed
        sb.reloads.append(sorted(names))

    done, history = bench.fit_to_production(sb, {"candidates": cands}, fitted, {"Q-001": PROD}, reload, lambda m: None, 2, heavy)
    typical, big = done["tables"][0]["fixtures"]
    assert typical["share"] == pytest.approx(0.002, rel=0.05), "200 rows of 100,000: the median run, not the mean's 1,200"
    assert big["share"] == pytest.approx(0.11, rel=0.05), "11,000 rows of 100,000: the 99th percentile"
    assert set(history[0]["before"]) == {"Q-001", "Q-001~heavy"} and history[0]["kept"]
    assert history[0]["before"]["Q-001"]["graded_against"] == "median" and history[0]["before"]["Q-001~heavy"]["graded_against"] == "p99"
    assert history[-1]["after"]["Q-001"]["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.05)
    assert history[-1]["after"]["Q-001~heavy"]["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.05)
    assert {"acme", "acme-q-001-heavy"} == set(sb.asked)
    # and the benchmark record of the candidate carries both grades
    sb.profile = done
    known = {"production": PROD, "table_rows": 100_000,
             "heavy": {"params": fidelity.params_of({**cands[0], "finding": "Q-001~heavy"}, done), "production": heavy["production"]["Q-001~heavy"]}}
    sb.floor_bytes = sb.floor_rows = 0
    sb.result_hash = lambda sql, params: "h"
    record = bench.bench_candidate(sb, {**cands[0], "variants": []}, 1, lambda m: None, **known)
    fid = record["fidelity"]
    assert fid["graded_against"] == "median" and fid["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.05)
    assert fid["heavy"]["built"] and fid["heavy"]["graded_against"] == "p99" and fid["heavy"]["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.05)
    assert fid["heavy"]["production"]["rows_returned_per_run"] == 11_000 and fid["heavy"]["measured"]["result_rows"] in (10_999, 11_000)
    assert fid["selected"]["ratios"]["parts"] == pytest.approx(8 / 10.25, abs=1e-3), "small counts are compared with one added to each"
    unbuilt = bench.bench_candidate(sb, {**cands[0], "variants": []}, 1, lambda m: None, production=PROD,
                                    heavy={"built": False, "reason": "one run stands for both"})
    assert unbuilt["fidelity"]["heavy"] == {"built": False, "reason": "one run stands for both"}


# ---- on a real local ClickHouse ---------------------------------------------------

def runtime_or_skip() -> str:
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


