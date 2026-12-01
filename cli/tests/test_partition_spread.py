"""Three more read-only, aggregated statements of the ClickHouse pull, and what uses them:

  column sizes per partition   -> a text column is generated at the real width of its partition's age (sizes.py, datagen.py)
  parts per partition          -> the sandbox table gets the real part layout by age (engines/clickhouse.py)
  the spread per query shape   -> the baseline is graded against production's median run, and a heavy run is built for
                                  the 99th percentile (fidelity.py, bench.py)

The unit tests answer the statements from a table of canned rows; the sandbox test at the end runs them on a real
local ClickHouse container. Nothing here connects to anything else.
"""

import json
import re
import time
from datetime import date

import pytest
from typer.testing import CliRunner

from codecop import bench, cli, datagen, fidelity, grantscript, profile, realdb, report, sizes
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError
from codecop.realdb import Audit, Connection, DbError, Refused, Secret, check_statement
from codecop.realdb import clickhouse as rch
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod
from codecop.realdb.facts import Facts

NEW_CATALOG = ("ch.catalog.partition_parts", "ch.catalog.partition_columns")
NEW_WORKLOAD = ("ch.workload.spread", "ch.workload.spread_tdigest", "ch.workload.selected", "ch.workload.selected_arrays")


# ---- the allowlist ---------------------------------------------------------

def test_the_new_statements_are_single_reads_with_limits_and_optional():
    for sid in NEW_CATALOG + NEW_WORKLOAD + tuple(f"{s}.all_replicas" for s in NEW_WORKLOAD):
        stmt = rch.STATEMENTS[sid]
        check_statement(stmt)
        assert stmt.optional, f"{sid}: a server that lacks a column or refuses a limit must not fail the pull"
        assert stmt.tier == ("A" if sid in NEW_CATALOG else "B")
        assert 0 < stmt.limits.seconds <= 60 and stmt.limits.rows_to_read <= 30_000_000 and stmt.limits.memory_bytes <= 2_000_000_000
        assert stmt.limits.threads == 2
        # constant text: every value is a bound parameter, and no literal names a database or a table of the user
        assert set(re.findall(r"\{(\w+):", stmt.sql)) <= {"dbs", "partitions", "max_rows", "from_hours", "to_hours", "hashes"}
        assert not re.search(r"\b(query|normalizeQuery|user|address|client_hostname|initial_address|exception|databases)\b", stmt.sql), sid
    parts, columns = (rch.STATEMENTS[s].sql for s in NEW_CATALOG)
    assert "FROM system.parts WHERE active AND database IN ({dbs:Array(String)}) GROUP BY database, table, partition_id" in parts
    assert parts.startswith("SELECT database, table, partition_id, count() AS parts, sum(rows) AS rows, sum(marks) AS marks, "
                            "toUInt32(min(modification_time)) AS first_modified, toUInt32(max(modification_time)) AS last_modified ")
    assert columns.startswith("SELECT database, table, partition_id, column, sum(rows) AS rows, sum(column_data_uncompressed_bytes) AS uncompressed_bytes, "
                              "sum(column_data_compressed_bytes) AS compressed_bytes FROM system.parts_columns WHERE active ")
    assert "column_data_uncompressed_bytes > 0" in columns, "a compact part's zero is not summed into a width"
    for sql in (parts, columns):
        assert "ORDER BY database, table" in sql and "partition_id DESC LIMIT {partitions:UInt32} BY database, table" in sql
        assert sql.endswith("LIMIT {max_rows:UInt32}"), "bounded like the other catalog statements"
    spread = rch.STATEMENTS["ch.workload.spread"].sql
    for piece in ("quantilesExact(0.5, 0.9, 0.99)(read_rows)", "quantilesExact(0.5, 0.9, 0.99)(read_bytes)", "quantilesExact(0.5, 0.9, 0.99)(result_rows)",
                  "countIf(result_rows = 0)", "countIf(read_rows = 0)", "type = 'QueryFinish'", "GROUP BY normalized_query_hash",
                  "normalized_query_hash IN ({hashes:Array(UInt64)})"):
        assert piece in spread, piece
    assert "quantilesTDigest(0.5, 0.9, 0.99)(read_bytes)" in rch.STATEMENTS["ch.workload.spread_tdigest"].sql
    assert "quantilesExact" not in rch.STATEMENTS["ch.workload.spread_tdigest"].sql
    selected = rch.STATEMENTS["ch.workload.selected"].sql
    assert "avg(ProfileEvents['SelectedParts'])" in selected and "avg(ProfileEvents['SelectedMarks'])" in selected
    assert "ProfileEvents.Values[indexOf(ProfileEvents.Names, 'SelectedParts')]" in rch.STATEMENTS["ch.workload.selected_arrays"].sql
    # nothing that was proposed and not approved: no distinct-parameter counts, no timeline, no change rates, no sampling.
    for sid in NEW_CATALOG + NEW_WORKLOAD:
        sql = rch.STATEMENTS[sid].sql.replace("toUInt32(min(modification_time))", "").replace("toUInt32(max(modification_time))", "")
        assert not re.search(r"\buniq\w*\(|toStartOf|modification_time|part_log|SAMPLE\b|\bquery\b", sql), sid
    assert {s.tier for s in rch.STATEMENTS.values()} == {"check", "A", "B"}, "tier D statements are still built only behind --sample"


def test_the_grant_script_follows_the_new_statements():
    need = grantscript.clickhouse_needs()
    assert "parts_columns" in need["system_tables"] and "parts" in need["system_tables"]
    script = grantscript.clickhouse_script("codecop_reader", ["app"])
    assert "GRANT SELECT ON system.parts_columns TO codecop_reader;" in script and "GRANT SELECT ON system.parts TO codecop_reader;" in script
    assert "GRANT SELECT ON `app`.*" not in script, "still no way to read a row of the user's tables"
    # the profile's ceilings cover every statement, the new ones included
    for sid in NEW_CATALOG + NEW_WORKLOAD:
        lim = rch.STATEMENTS[sid].limits
        assert all(getattr(lim, f) <= need["limits"][f] for f in ("seconds", "rows_to_read", "bytes_to_read", "result_rows", "memory_bytes", "threads"))


def test_dry_run_prints_the_new_statements_with_their_limits_and_settings(tmp_path):
    env_file = tmp_path / "x.env"
    env_file.write_text("CH_HOST=db.invalid\nCH_PORT=8443\nCH_USERNAME=u\nCH_PASSWORD=p\n")
    args = ["db", "pull", str(tmp_path), "--env-file", str(env_file), "--out", str(tmp_path / "out"), "--dry-run"]
    dry = CliRunner().invoke(cli.app, args, env={"COLUMNS": "400"})
    assert dry.exit_code == 0, dry.output
    for expected in (*NEW_CATALOG, *NEW_WORKLOAD, "FROM system.parts_columns WHERE active AND column_data_uncompressed_bytes > 0",
                     "quantilesExact(0.5, 0.9, 0.99)(read_rows)", "quantilesTDigest(0.5, 0.9, 0.99)(read_rows)", "avg(ProfileEvents['SelectedParts'])",
                     "(tier A, optional)", "(tier B, optional)", "at most 1,000 partitions per table for parts, 120 for column sizes",
                     "exact when those shapes ran at most 10,000,000 times", "over the most recent hours that hold about 500,000 finished queries",
                     "limits: 30s, 5,000,000 rows to read, 3.0 GB to read, 5,000 result rows, 1.0 GB memory, 2 threads"):
        assert expected in dry.output, expected
    assert "db.invalid" not in dry.output and not (tmp_path / "out").exists()
    # settings change what would be sent and what it may cost; the text of a statement never changes
    (tmp_path / "codecop.toml").write_text("[db_pull]\nspread = \"tdigest\"\nselected = false\npartitions_per_table = 50\n\n"
                                        "[db_pull.limits.\"ch.catalog.partition_\"]\nseconds = 7\nrows_to_read = 123456\n")
    tuned = CliRunner().invoke(cli.app, args, env={"COLUMNS": "400"}).output
    assert "ch.workload.selected" not in tuned.replace("ch.workload.selected:", "") and "quantilesExact" not in tuned and "quantilesTDigest" in tuned
    assert "limits: 7s, 123,456 rows to read" in tuned and "at most 50 partitions per table for parts" in tuned
    off = CliRunner().invoke(cli.app, [*args, "--no-partition-detail", "--spread", "off"], env={"COLUMNS": "400"}).output
    assert "ch.catalog.partition_parts" not in off and "ch.workload.spread" not in off and "ch.catalog.parts" in off
    bad = CliRunner().invoke(cli.app, [*args, "--spread", "everything"])
    assert bad.exit_code == 2


def test_pull_settings_have_generous_defaults_and_refuse_nonsense():
    s = realdb.pull_settings(None)
    assert s["partitions_per_table"] == 1000 and s["spread"] == "auto" and s["limits"] == {}
    s = realdb.pull_settings({"db_pull": {"column_partitions_per_table": 12, "limits": {"ch.workload.spread": {"memory_bytes": 500_000_000}}}},
                             spread="exact", partition_detail=None)
    assert s["column_partitions_per_table"] == 12 and s["spread"] == "exact" and s["partition_detail"] is True
    spread = realdb.with_limits(rch.STATEMENTS["ch.workload.spread_tdigest.all_replicas"], s["limits"])
    assert spread.limits.memory_bytes == 500_000_000 and spread.limits.seconds == 60 and spread.sql == rch.STATEMENTS[spread.id].sql
    assert realdb.with_limits(rch.STATEMENTS["ch.catalog.tables"], s["limits"]) is rch.STATEMENTS["ch.catalog.tables"]
    for bad in ({"spread": "fast"}, {"partition_rows": -1}, {"limits": {"ch.catalog": {"seconds": 0}}}, {"limits": {"ch.catalog": {"readonly": 0}}}):
        with pytest.raises(DbError):
            realdb.pull_settings({"db_pull": bad})


def test_the_db_files_keep_rows_of_numbers_on_one_line():
    data = {"a": {"ids": ["202611", "202610"], "cells": [[[10, 2000, 300], None], [[5, 50, 20], [5, 9, 3]]], "parts": [7, 3], "empty": [], "t": [True]},
            "text": "x\"y", "n": None}
    text = realdb.compact_json(data)
    assert json.loads(text) == data
    assert "[[10,2000,300],null]" in text and "[7,3]" in text and '"202611",\n' in text, "numbers inline, text one item a line as before"
    cells = {"connections": {"c": {"tables": [{"partition_columns": {"cells": [[[123456, 123456789, 12345678]] * 30] * 100}}]}}}
    assert len(realdb.compact_json(cells)) < len(json.dumps(cells, indent=1)) / 2, "as nested as in db_catalog.json: under half the size"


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


def test_the_catalog_carries_parts_and_column_sizes_per_partition(tmp_path):
    reader = Canned(catalog_answers(), tmp=tmp_path)
    cat = reader.catalog()
    calls, notes = cat["tables"]
    assert calls["partition_parts"] == {"ids": ["202611", "202610", "202609", "202608"], "parts": [7, 2, 1, 1], "rows": [400, 300, 300, 300],
                                        "marks": [40, 6, 2, 2]}
    pc = calls["partition_columns"]
    assert pc["columns"] == ["payload", "tenant", "ts"] and pc["ids"] == ["202611", "202610", "202609", "202608"]
    assert pc["cells"][0] == [[300, 900_000, 225_000], [300, 2700, 675], [300, 1200, 300]]
    assert "partition_columns" not in notes and notes["partition_parts"]["parts"] == [1, 1], "compact parts: no sizes, never a width of zero"
    detail = cat["partition_detail"]
    assert detail["available"] and detail["parts"]["rows"] == 6 and detail["columns"] == {
        "partitions_per_table": 120, "asked": 120, "max_rows": 150_000, "rows": 12, "tables": 1, "tables_cut": 0, "partitions_cut": 0,
        "tables_not_reported": 1}
    assert cat["notes"] == ["1 tables report no column sizes per partition (all their parts are compact, or the engine keeps no parts): "
                            "their widths stay the table's average"]
    # both went out with bound values only, under their own limits, and are in the audit trail with those limits
    sent = {sid: (params, settings) for sid, params, settings in reader.sent}
    assert sent["ch.catalog.partition_parts"][0] == {"dbs": ["tenant_acme"], "partitions": 1000, "max_rows": 150_000}
    assert sent["ch.catalog.partition_columns"][0] == {"dbs": ["tenant_acme"], "partitions": 120, "max_rows": 150_000}
    assert sent["ch.catalog.partition_columns"][1]["max_execution_time"] == 30 and sent["ch.catalog.partition_columns"][1]["max_result_rows"] == 200_000
    lines = [json.loads(line) for line in (tmp_path / realdb.AUDIT_FILE).read_text().splitlines()]
    entry = next(e for e in lines if e["id"] == "ch.catalog.partition_columns")
    assert entry["tier"] == "A" and entry["ok"] and entry["rows"] == 12 and entry["read_rows"] == 36 and entry["limits"]["rows_to_read"] == 5_000_000
    assert entry["params"]["partitions"] == 120 and "parts_columns" in entry["statement"]
    text = (tmp_path / realdb.AUDIT_FILE).read_text()
    assert "db7.internal" not in text and "svc_reader" not in text and "pw-123456" not in text


def test_what_does_not_fit_is_cut_newest_first_and_said():
    # 4 partitions x 3 columns = 12 cells wanted; 7 rows allowed: two partitions per table fit (2 x 3 for calls, none reported for notes)
    reader = Canned(catalog_answers(), settings=realdb.pull_settings({"db_pull": {"partition_rows": 7, "partitions_per_table": 3}}))
    asked = {}
    reader.answers["ch.catalog.partition_columns"] = lambda p: asked.update(p) or [
        r for r in catalog_answers()["ch.catalog.partition_columns"] if r["partition_id"] >= "202610"]
    full = reader.answers["ch.catalog.partition_parts"]
    reader.answers["ch.catalog.partition_parts"] = lambda p: [r for r in full(p) if r["partition_id"] >= "202609"]
    cat = reader.catalog()
    assert asked["partitions"] == 1 and asked["max_rows"] == 7, "(4 + 2 partitions) x 3 columns: one partition per table is what fits in 7 rows"
    calls = cat["tables"][0]
    assert calls["partition_parts"]["ids"] == ["202611", "202610", "202609"]
    assert cat["partition_detail"]["parts"]["partitions_cut"] == 1 and cat["partition_detail"]["parts"]["tables_cut"] == 1
    assert any("the 3 highest partition ids of each table were kept; 1 older partitions of 1 tables were left out" in n for n in cat["notes"])
    assert rch._newest_first_cap([(400, 30)] * 10, 120, 150_000) == 120 and rch._newest_first_cap([(400, 30)] * 100, 120, 150_000) == 50
    assert rch._newest_first_cap([(3, 1)], 0, 10) == 0


def test_a_server_that_refuses_a_statement_yields_a_note_not_a_failure():
    old = ("Code: 47. DB::Exception: Missing columns: 'column_data_uncompressed_bytes' while processing query at db7.internal.example "
           "for svc_reader. (UNKNOWN_IDENTIFIER)")
    reader = Canned(catalog_answers(**{"ch.catalog.partition_columns": old,
                                       "ch.catalog.partition_parts": "Code: 158. DB::Exception: Limit for rows to read exceeded (TOO_MANY_ROWS)"}))
    cat = reader.catalog()
    assert len(cat["tables"]) == 2 and not cat["partition_detail"]["available"] and "partition_parts" not in cat["tables"][0]
    assert cat["notes"] == ["ch.catalog.partition_parts is not available: a limit stopped it: max_rows_to_read",
                            "ch.catalog.partition_columns is not available: the server refused it (UNKNOWN_IDENTIFIER)"]
    assert "db7" not in json.dumps(cat["notes"]) and "svc_reader" not in json.dumps(cat["notes"]), "a note is a code, never the server's sentence"
    assert [e["ok"] for e in reader.audit.entries if e["id"].startswith("ch.catalog.partition_")] == [False, False], "refusals are on record"
    switched_off = Canned(catalog_answers(), settings=realdb.pull_settings(None, partition_detail=False))
    assert switched_off.catalog()["notes"] == ["per-partition detail is switched off (db_pull.partition_detail)"]
    assert not any(sid.startswith("ch.catalog.partition_") for sid, _, _ in switched_off.sent)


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


def test_the_workload_carries_the_spread_and_the_parts_selected_per_shape(tmp_path):
    reader = Canned(workload_answers(), tmp=tmp_path)
    w = reader.workload(hours=24, top=50)
    heavy, light = w["queries"]
    assert heavy["spread"] == {"method": "exact", "read_rows": [8192, 90000, 110000], "read_bytes": [400_000, 9_000_000, 30_000_000],
                               "result_rows": [200, 11_000, 11_000], "no_result_runs": 12, "no_read_runs": 3}
    assert heavy["selected"] == {"parts_per_run": 9.25, "marks_per_run": 31.5} and light["spread"]["result_rows"] == [1, 1, 1]
    assert w["spread"] == {"method": "exact", "shapes": 2} and w["selected"] == {"window_hours": 24, "shapes": 2} and w["notes"] == []
    assert heavy["result_bytes"] == 9_000_000, "bytes returned were already asked for; nothing else was added to the per-shape statement"
    sent = {sid: params for sid, params, _ in reader.sent}
    assert sent["ch.workload.spread"] == {"from_hours": 24, "to_hours": 0, "hashes": [111, 222]} and "ch.workload.spread_tdigest" not in sent
    entry = next(e for e in reader.audit.entries if e["id"] == "ch.workload.spread")
    assert entry["tier"] == "B" and entry["limits"]["memory_bytes"] == 2_000_000_000 and entry["limits"]["bytes_to_read"] == 4_000_000_000


def test_the_exact_form_is_chosen_by_the_runs_it_would_hold_and_falls_back():
    # the kept shapes ran more often than the exact form is used for: t-digest, decided before anything is sent
    many = Canned(workload_answers(executions=(9_000_000, 2_000_000)))
    w = many.workload(hours=24, top=50)
    assert w["spread"]["method"] == "tdigest" and w["queries"][0]["spread"]["read_rows"] == [8192, 90000, 110000]
    assert not any(sid == "ch.workload.spread" for sid, _, _ in many.sent)
    assert any("approximate (t-digest): the kept shapes ran 11,000,000 times, above the 10,000,000" in n for n in w["notes"])
    # the server stops the exact form on its memory limit: the approximate one is sent instead, and that is said
    stopped = Canned(workload_answers(**{"ch.workload.spread": "Code: 241. DB::Exception: Memory limit (for query) exceeded (MEMORY_LIMIT_EXCEEDED)"}))
    w = stopped.workload(hours=24, top=50)
    assert w["spread"]["method"] == "tdigest" and "the exact spread per shape was stopped by a limit" in " ".join(w["notes"])
    # asked for exact only: no fallback, a note, and the pull goes on with means
    exact = Canned(workload_answers(**{"ch.workload.spread": "Code: 241. DB::Exception: Memory limit (for query) exceeded (MEMORY_LIMIT_EXCEEDED)"}),
                   settings=realdb.pull_settings(None, spread="exact"))
    w = exact.workload(hours=24, top=50)
    assert "spread" not in w["queries"][0] and w["spread"] == {"method": "", "shapes": 0} and len(w["queries"]) == 2
    assert w["notes"] == ["the spread per shape is not available (a limit stopped it: max_memory_usage): runs are described by their mean only"]
    off = Canned(workload_answers(), settings=realdb.pull_settings(None, spread="off"))
    assert "spread" not in off.workload(hours=24, top=50)["queries"][0] and not any("spread" in sid for sid, _, _ in off.sent)


def test_profile_events_are_read_over_a_window_cut_to_a_number_of_log_rows_and_degrade_cleanly():
    # 5 million log rows in 24 h: the ProfileEvents map is read for the most recent hours in which about half a million queries finished
    busy = Canned(workload_answers(log_rows=5_000_000))
    w = busy.workload(hours=24, top=50)
    sent = {sid: params for sid, params, _ in busy.sent}
    assert sent["ch.workload.selected"]["from_hours"] == 2 and sent["ch.workload.spread"]["from_hours"] == 24
    assert w["selected"]["window_hours"] == 2 and any("averaged over the last 2 h (about 500,000 finished queries)" in n for n in w["notes"])
    # an older server keeps ProfileEvents as two arrays: the second form answers
    older = Canned(workload_answers(**{"ch.workload.selected": "Code: 43. DB::Exception: Illegal types of arguments (ILLEGAL_TYPE_OF_ARGUMENT)",
                                       "ch.workload.selected_arrays": [{"hash": "111", "selected_parts": 3.0, "selected_marks": 8.0}]}))
    assert older.workload(hours=24, top=50)["queries"][0]["selected"] == {"parts_per_run": 3.0, "marks_per_run": 8.0}
    # neither form: a note. A limit: no second attempt at the server's expense.
    neither = Canned(workload_answers(**{"ch.workload.selected": "x (UNKNOWN_IDENTIFIER)", "ch.workload.selected_arrays": "y (UNKNOWN_IDENTIFIER)"}))
    w = neither.workload(hours=24, top=50)
    assert "selected" not in w["queries"][0] and "parts and marks selected per run are not available (the server refused it (UNKNOWN_IDENTIFIER))" in w["notes"]
    limited = Canned(workload_answers(**{"ch.workload.selected": "Limit for bytes to read exceeded (TOO_MANY_BYTES)"}))
    limited.workload(hours=24, top=50)
    assert not any(sid == "ch.workload.selected_arrays" for sid, _, _ in limited.sent)
    # a server whose log counts no selected parts says nothing about them: not a comparison against zero
    silent = Canned(workload_answers(**{"ch.workload.selected": [{"hash": "111", "selected_parts": 0, "selected_marks": 0}]}))
    w = silent.workload(hours=24, top=50)
    assert "selected" not in w["queries"][0] and "counts no selected parts or marks" in " ".join(w["notes"])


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


def test_the_spread_reaches_the_call_site_and_a_file_without_it_reads_as_before(tmp_path):
    facts = pulled(tmp_path)
    row = facts.site_load("clickhouse")["s1"]
    assert row["spread"] == {"rows_read": [8192, 90000, 110000], "bytes_read": [400_000, 9_000_000, 30_000_000], "rows_returned": [200, 11_000, 11_000],
                             "method": "exact", "shapes": 1, "of_executions": 1.0}
    assert row["no_result_share"] == 0.3 and row["no_read_share"] == 0.075 and row["selected_parts_per_run"] == 9.25
    assert row["rows_returned_per_run"] == 1200.0, "the mean is still there: six times the median run"
    prod = facts.production("clickhouse", [{"id": "s1", "finding": "Q-001"}])["Q-001"]
    assert prod["spread"]["rows_returned"] == [200, 11_000, 11_000] and prod["selected_marks_per_run"] == 31.5
    # several shapes on one site: quantiles can not be added up, so they are the heaviest shape's and say what share of the runs that is
    several = match_mod.spread_fields([{"executions": 30, "read_bytes": 9, "spread": {"method": "exact", "read_rows": [1, 2, 3], "read_bytes": [1, 2, 3],
                                                                                      "result_rows": [0, 0, 1], "no_result_runs": 27, "no_read_runs": 0}},
                                       {"executions": 10, "read_bytes": 99, "spread": {"method": "exact", "read_rows": [7, 8, 9], "read_bytes": [7, 8, 9],
                                                                                       "result_rows": [5, 5, 5], "no_result_runs": 1, "no_read_runs": 0},
                                        "selected": {"parts_per_run": 4.0, "marks_per_run": 6.0}}], 40)
    assert several["spread"]["rows_read"] == [7, 8, 9] and several["spread"]["of_executions"] == 0.25 and several["no_result_share"] == 0.7
    assert several["selected_parts_per_run"] == 4.0
    # a pull without the new statements (an older file, a server that refused them): every new field is simply absent
    old = pulled(tmp_path / "old" if (tmp_path / "old").mkdir() is None else tmp_path, spread=False)
    row = old.site_load("clickhouse")["s1"]
    assert not any(k in row for k in match_mod.SPREAD_KEYS) and row["rows_returned_per_run"] == 1200.0
    assert set(old.production("clickhouse", [{"id": "s1", "finding": "Q-001"}])["Q-001"]) == {
        "rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "read_bytes", "executions", "aggregate", "max_bytes_read_per_run"}
    catalog = json.loads((tmp_path / "old" / "db_catalog.json").read_text())
    for t in catalog["connections"]["clickhouse"]["tables"]:
        t.pop("partition_parts", None), t.pop("partition_columns", None)
    bare = Facts(catalog, None, None)
    assert bare.part_layout("clickhouse", "calls") is None and bare.width_by_age("clickhouse", "calls") == {}
    assert "layout" not in bare.table_shape("clickhouse", "calls") and bare.table_shape("clickhouse", "calls")["parts"] == 11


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

def test_partitions_are_read_as_periods_of_time():
    assert sizes.partition_day("202611") == date(2026, 11, 1) and sizes.partition_day("20261127") == date(2026, 11, 27)
    assert sizes.partition_day("2026") == date(2026, 1, 1) and sizes.partition_day("202611-3") == date(2026, 11, 1)
    for not_a_period in ("all", "", "5d41402abc4b2a76b9719d911017c592", "202613", "20261132", "123456", "tenant-7", None):
        assert sizes.partition_day(not_a_period) is None, not_a_period
    assert sizes.partition_unit(["202611", "202609"]) == "month" and sizes.partition_unit(["2026", "2025"]) == "year"
    assert sizes.partition_unit(["20261127", "20261126", "20261120"]) == "day" and sizes.partition_unit(["20261123", "20261116", "20261102"]) == "week"
    assert sizes.partition_unit(["20261101", "20261001"]) == "month" and sizes.partition_unit(["20261127"]) == "day"
    assert sizes.partition_unit(["202611", "all"]) is None and sizes.partition_unit(["202611", "20261101"]) is None and sizes.partition_unit([]) is None
    assert sizes.periods_back("month", date(2026, 11, 1), date(2025, 12, 1)) == 11 and sizes.periods_back("week", date(2026, 11, 23), date(2026, 11, 2)) == 3
    assert sizes.periods_back("day", date(2026, 11, 1), date(2026, 11, 20)) == 0, "a partition after today is today's"


def test_neighbouring_partitions_of_similar_width_share_a_band():
    points = [(0, 300, 900_000), (1, 300, 300_000), (2, 300, 63_000), (3, 300, 57_000), (5, 0, 0)]
    bands = sizes.age_bands(points)
    assert bands == [{"up_to": 0, "mean_bytes": 3000.0, "rows": 300, "partitions": 1}, {"up_to": 1, "mean_bytes": 1000.0, "rows": 300, "partitions": 1},
                     {"up_to": None, "mean_bytes": 200.0, "rows": 600, "partitions": 2}]
    assert [b["up_to"] for b in sizes.age_bands(points, max_bands=2)] == [0, None], "the last allowed band takes everything older"
    assert sizes.age_bands(points, max_bands=2)[1]["mean_bytes"] == 466.7
    assert sizes.bands_matter(bands, 1275.0) and not sizes.bands_matter(sizes.age_bands([(0, 10, 1000), (1, 10, 1100)]), 105.0)
    assert not sizes.bands_matter(bands[:1], 3000.0), "one band is the mean"
    col = {"name": "payload", "kind": "text", "mean_bytes": 1000, "width_by_age": {"unit": "month", "column": "ts", "bands": bands}}
    assert sizes.age_factors(col) == [(0, 3.0), (1, 1.0), (None, 0.2)]
    assert sizes.age_factors({**col, "width_by_age": {"unit": "fortnight", "column": "ts", "bands": bands}}) == []
    assert sizes.age_factors({"name": "payload", "kind": "text", "mean_bytes": 1000}) == []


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


def test_refresh_facts_updates_an_existing_profile_without_an_agent(tmp_path, monkeypatch):
    pulled(tmp_path)
    prof = {"engine": "clickhouse", "tables": [{"name": "calls", "rows": 1300, "rows_basis": "", "rows_confidence": "high", "fixtures": [], "columns": [
        {"name": "ts", "kind": "timestamp", "days_back": 120, "source": "", "confidence": "low"},
        {"name": "payload", "kind": "text", "content": "json", "mean_bytes": 1000, "size_evidence": "real catalog", "source": "", "confidence": "high"}]}]}
    (tmp_path / "profile.json").write_text(json.dumps(prof))
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: (_ for _ in ()).throw(AssertionError("--refresh-facts must not start an agent")))
    done = CliRunner().invoke(cli.app, ["profile", str(tmp_path), "--out", str(tmp_path), "--refresh-facts"], env={"COLUMNS": "250"})
    assert done.exit_code == 0, done.output
    assert "1 column(s) now follow the real width of their partitions" in done.output and "up to 0 month(s): 3.0K" in done.output
    saved = json.loads((tmp_path / "profile.json").read_text())
    payload = saved["tables"][0]["columns"][1]
    assert payload["size_evidence"] == sizes.REAL_PARTITIONS and len(payload["width_by_age"]["bands"]) == 3
    assert payload["mean_bytes"] == 6.9, "the catalog's mean replaces the one the profile had (9,000 bytes over 1,300 rows here)"
    assert "1 text column(s) now have the real catalog's mean size" in done.output
    assert saved["tables"][0]["columns"][0] == prof["tables"][0]["columns"][0] and "facts_refreshed_at" in saved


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


def test_the_grade_is_against_the_median_run_and_the_spread_is_reported():
    typical = {"ok": True, "read_rows": 8192, "read_bytes": 430_000, "result_rows": 210, "selected_parts": 11, "selected_marks": 12}
    fid = fidelity.check(typical, PROD)
    assert fid["grade"] == "close" and fid["graded_against"] == "median"
    assert fid["production"] == {"rows_read_per_run": 31_000.0, "bytes_read_per_run": 3_000_000.0, "rows_returned_per_run": 1200.0}, "still the mean"
    assert fid["production_typical"] == {"rows_read_per_run": 8192, "bytes_read_per_run": 400_000, "rows_returned_per_run": 200}
    assert fid["production_heavy"] == {"rows_read_per_run": 110_000, "bytes_read_per_run": 30_000_000, "rows_returned_per_run": 11_000}
    assert fid["ratios_to_mean"]["bytes_read"] == pytest.approx(0.1433, abs=1e-3), "against the mean the same run would have been graded off"
    assert fidelity.grade(list(fid["ratios_to_mean"].values())) == "off"
    assert fid["spread"]["bytes_read"] == [400_000, 9_000_000, 30_000_000] and fid["no_result_share"] == 0.3 and fid["no_read_share"] == 0.075
    assert fid["selected"] == {"sandbox": {"parts": 11, "marks": 12}, "production": {"parts": 9.25, "marks": 31.5},
                               "ratios": {"parts": pytest.approx(1.1707, abs=1e-3), "marks": pytest.approx(0.381, abs=1e-3)},
                               "graded": False, "not_graded": fid["selected"]["not_graded"]}
    assert "mean run reads x4 the rows of its median run" in fid["selected"]["not_graded"], "the average is the heavy runs': reported only"
    assert "selected_parts" not in fid["ratios"]
    # a run sized for the mean is now off, where it used to be close
    mean_run = {"ok": True, "read_rows": 30_000, "read_bytes": 3_100_000, "result_rows": 1150}
    assert fidelity.check(mean_run, PROD)["grade"] == "off"
    assert fidelity.check(mean_run, {k: v for k, v in PROD.items() if k != "spread"})["grade"] == "close"
    # without the spread: the mean, as before, and it says so
    old = fidelity.check(typical, {k: PROD[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run")})
    assert old["graded_against"] == "mean" and old["grade"] == "off" and "production_typical" not in old and "selected" not in old
    page = report._fidelity_html({"fidelity": {**fid, "heavy": {"built": True, "grade": "near", "ratios": {"rows_read": 0.5, "bytes_read": 2.0, "rows_returned": 1.0}}}})
    for said in ("graded against production&#x27;s median run", "median 400.0 KB, 90% under 9.0 MB, 99% under 30.0 MB", "30% of production&#x27;s runs return nothing",
                 "8% of production&#x27;s runs read nothing", "heavy run (production&#x27;s 99th percentile)", "parts selected 11 against 9.2 a run"):
        assert said in page or said.replace("&#x27;", "'") in page, said


def heavy_case():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [
        {"name": "tenant", "kind": "key", "distinct": 500, "pinned": [{"value": "acme", "share": 0.02}]},
        {"name": "payload", "kind": "text", "content": "json", "mean_bytes": 1000}],
        "fixtures": [{"id": "Q-001", "share": 0.02, "min_rows": 50, "values": [{"column": "tenant", "value": "acme"}]}]}]}
    cands = [{"finding": "Q-001", "id": "s1", "tables": ["calls"], "params": {"t": "acme", "limit": "500"},
              "baseline_sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts"}]
    return prof, cands


def test_a_query_whose_heavy_run_is_far_from_its_median_gets_a_second_run():
    prof, cands = heavy_case()
    out, extra = fidelity.heavy_runs(cands, {"Q-001": PROD}, prof)
    assert [n for n in extra["notes"]] == [{"finding": "Q-001", "built": True, "apart": 75.0}]
    typical, heavy = out["tables"][0]["fixtures"]
    assert typical == prof["tables"][0]["fixtures"][0], "the typical run's fixture is untouched"
    assert heavy["id"] == "Q-001~heavy" and heavy["values"] == [{"column": "tenant", "value": "acme-q-001-heavy"}]
    assert heavy["share"] == 0.5 and heavy["min_rows"] == 2750, "55 times the rows of the typical run, within the largest share a fixture may have"
    assert out["param_overrides"] == {"Q-001~heavy": {"t": "acme-q-001-heavy"}}
    pseudo = extra["candidates"][0]
    assert pseudo["finding"] == "Q-001~heavy" and pseudo["heavy_of"] == "Q-001"
    assert fidelity.params_of(pseudo, out) == {"t": "acme-q-001-heavy", "limit": "500"} and fidelity.params_of(cands[0], out) == cands[0]["params"]
    assert extra["production"]["Q-001~heavy"]["rows_returned_per_run"] == 11_000 and extra["production"]["Q-001~heavy"]["basis"] == "p99"
    assert "param_overrides" not in prof and len(prof["tables"][0]["fixtures"]) == 1, "the input is not changed"
    # the 99th percentile within x3 of the median: one run stands for both
    flat = {**PROD, "spread": {**PROD["spread"], "rows_read": [8192, 9000, 9000], "bytes_read": [400_000, 500_000, 600_000], "rows_returned": [200, 300, 400]}}
    same, none = fidelity.heavy_runs(cands, {"Q-001": flat}, prof)
    assert none["candidates"] == [] and none["notes"][0]["built"] is False and same["tables"] == prof["tables"]
    # parameters that are only numbers: no second value can be made, and that is said
    numeric = [{**cands[0], "params": {"t": "17"}}]
    prof["tables"][0]["fixtures"][0]["values"][0]["value"] = "17"
    assert "no fixture carries a parameter value" in fidelity.heavy_runs(numeric, {"Q-001": PROD}, prof)[1]["notes"][0]["reason"]
    # without a spread nothing is built at all
    assert fidelity.heavy_runs(cands, {"Q-001": {k: v for k, v in PROD.items() if k != "spread"}}, prof)[1] == {"candidates": [], "production": {}, "notes": []}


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


def month_start(back: int) -> date:
    today = date.today()
    months = today.year * 12 + today.month - 1 - back
    return date(months // 12, months % 12 + 1, 1)


SKEWED = "SELECT ts, payload FROM app.calls WHERE tenant = '{tenant}' ORDER BY ts"


def fill_real_server(sb, out) -> str:
    """Make the container a stand-in for a real server and pull from it into `out`. Returns what the pull printed.

    A table partitioned by month whose recent partitions hold wider rows in more, smaller parts; a table of compact
    parts; and one query shape run with a skewed mix of tenants (most runs return a few hundred rows, a third none, a
    tenth fourteen thousand)."""
    sb.execute("CREATE DATABASE app")
    sb.execute("CREATE TABLE app.calls (tenant String, ts DateTime, kind LowCardinality(String), payload String) ENGINE = MergeTree "
               "PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts) SETTINGS index_granularity = 256, min_bytes_for_wide_part = 0, min_rows_for_wide_part = 0")
    sb.execute("CREATE TABLE app.notes (id UInt32, ts DateTime, note String) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY id")
    sb.execute("SYSTEM STOP MERGES")
    tenant = "if(number % 10 = 0, 'big', concat('t', toString(number % 500)))"
    seed = 0
    for back, inserts, rows, width in ((5, 1, 20_000, 200), (4, 1, 20_000, 200), (3, 1, 20_000, 200), (2, 1, 20_000, 200), (1, 3, 10_000, 800),
                                       (0, 6, 5_000, 3000)):
        for _ in range(inserts):
            seed += 1
            sb.execute(f"INSERT INTO app.calls SELECT {tenant}, toDateTime('{month_start(back)} 00:00:00') + number % 3600, 'a', "
                       f"randomPrintableASCII({width}, {seed}) FROM numbers({rows})")
    # one compact part in the newest partition: 1,000 rows whose column sizes the server does not report
    sb.execute("ALTER TABLE app.calls MODIFY SETTING min_bytes_for_wide_part = 10000000000, min_rows_for_wide_part = 10000000000")
    sb.execute(f"INSERT INTO app.calls SELECT {tenant}, toDateTime('{month_start(0)} 00:00:00') + number % 3600, 'a', "
               "randomPrintableASCII(3000) FROM numbers(1000)")
    sb.execute(f"INSERT INTO app.notes SELECT number, toDateTime('{month_start(0)} 00:00:00'), 'n' FROM numbers(100)")
    for i in range(40):
        who = f"nobody-{i}" if i % 10 < 3 else "big" if i % 10 == 9 else f"t{i + 1}"
        sb.execute(SKEWED.format(tenant=who), settings={"log_queries": 1})
    sb.execute("SYSTEM FLUSH LOGS")
    env_file = out / "local.env"
    env_file.write_text(f"CH_HOST=127.0.0.1\nCH_PORT={sb.port}\nCH_USERNAME=default\nCH_PASSWORD=\nCLICKHOUSE_DATABASE=app\n")
    (out / "inventory.json").write_text(json.dumps({"repo": {"name": "demo"}, "summary": {}, "tables": [], "call_sites": [
        {"id": "s1", "file": "app/s1.py", "line": 7, "sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts", "tables": ["calls"],
         "engine": "clickhouse", "statement": "select", "is_test": False, "origins": []}]}))
    time.sleep(1.2)           # the workload window ends before the current second
    pulled_ = CliRunner().invoke(cli.app, ["db", "pull", str(out), "--env-file", str(env_file), "--out", str(out), "--top", "50"],
                                 env={"COLUMNS": "250"})
    assert pulled_.exit_code == 0, pulled_.output
    return pulled_.output


@pytest.fixture(scope="module")
def real_server(tmp_path_factory):
    """A local ClickHouse container standing in for a real server (fill_real_server), pulled from once."""
    runtime_or_skip()
    from codecop.engines.clickhouse import ClickHouseSandbox

    with ClickHouseSandbox("25.8") as sb:
        out = tmp_path_factory.mktemp("real-out")
        yield sb, out, fill_real_server(sb, out)


@pytest.mark.sandbox
def test_the_three_statements_on_a_real_server(real_server):
    sb, out, printed = real_server
    catalog = json.loads((out / "db_catalog.json").read_text())["connections"]["clickhouse"]
    calls = next(t for t in catalog["tables"] if t["name"] == "calls")
    ids = [f"{month_start(back):%Y%m}" for back in range(6)]
    # parts per partition: the real layout, newest first
    assert calls["partition_parts"] == {"ids": ids, "parts": [7, 3, 1, 1, 1, 1], "rows": [31_000, 30_000, 20_000, 20_000, 20_000, 20_000],
                                        "marks": calls["partition_parts"]["marks"], "first_modified": calls["partition_parts"]["first_modified"],
                                        "last_modified": calls["partition_parts"]["last_modified"]}
    assert len(calls["partition_parts"]["last_modified"]) == 6, "when each partition's parts last changed (test_shape_facts.py)"
    assert all(m > 0 for m in calls["partition_parts"]["marks"])
    # column sizes per partition: the newest partition's compact part reports nothing, so 30,000 of its 31,000 rows are measured
    pc = calls["partition_columns"]
    assert pc["ids"] == ids and pc["columns"] == ["tenant", "ts", "kind", "payload"]
    payload = [cells[3] for cells in pc["cells"]]
    assert [c[0] for c in payload] == [30_000, 30_000, 20_000, 20_000, 20_000, 20_000]
    widths = [c[1] / c[0] for c in payload]
    assert 3000 < widths[0] < 3010 and 800 < widths[1] < 806 and all(200 < w < 204 for w in widths[2:]), widths
    notes = next(t for t in catalog["tables"] if t["name"] == "notes")
    assert "partition_columns" not in notes and notes["partition_parts"]["parts"] == [1], "compact parts: not reported, never zero"
    assert catalog["partition_detail"]["columns"]["tables_not_reported"] == 1 and "1 tables report no column sizes per partition" in catalog["notes"][0]
    assert "parts: 7 partitions of 2 tables" in printed and "column sizes: 24 cells of 1 tables" in printed

    # the spread per shape: 40 runs, 12 of which return nothing, 4 of which return a tenth of the table
    work = json.loads((out / "db_workload.json").read_text())["connections"]["clickhouse"]
    shape = next(q for q in work["queries"] if "WHERE tenant = ?" in q["text"] and "payload" in q["text"])
    sp = shape["spread"]
    assert shape["executions"] == 40 and sp["method"] == "exact" and sp["no_result_runs"] == 12
    assert 150 < sp["result_rows"][0] < 300 and sp["result_rows"][1] == sp["result_rows"][2] == 14_100, sp
    assert sp["read_rows"][0] < sp["read_rows"][2] and sp["read_bytes"][2] > 3 * sp["read_bytes"][0]
    assert shape["result_rows"] / 40 > 5 * sp["result_rows"][0], "the mean run returns many times what the median run returns"
    assert shape["selected"]["parts_per_run"] > 5 and shape["selected"]["marks_per_run"] > 5 and work["selected"]["window_hours"] >= 1
    assert "secret" not in json.dumps(work) and "nobody-" not in json.dumps(work) and "'big'" not in json.dumps(work), "no parameter value left the server"

    # every statement is in the audit trail with its limits and what the server read for it
    audit = [json.loads(line) for line in (out / realdb.AUDIT_FILE).read_text().splitlines()]
    by_id = {e["id"]: e for e in audit}
    for sid in (*NEW_CATALOG, "ch.workload.spread", "ch.workload.selected"):
        e = by_id[sid]
        assert e["ok"] and e["sent"] and e["read_rows"] > 0 and e["limits"]["seconds"] <= 60 and e["duration_ms"] < 10_000, sid
    assert by_id["ch.catalog.partition_parts"]["read_rows"] == 15, "one row read per active part of the described database: 14 of calls, one of notes"
    assert by_id["ch.catalog.partition_columns"]["read_rows"] == 14 * 4 + 3, "one per part and column: 14 parts of calls (one of them compact) with 4 columns, one of notes with 3"
    assert by_id["ch.catalog.partition_columns"]["rows"] == 24 and by_id["ch.catalog.partition_parts"]["rows"] == 7
    assert "ch.workload.spread_tdigest" not in by_id and "ch.workload.selected_arrays" not in by_id
    assert all("127.0.0.1" not in json.dumps(e) for e in audit)

    # a server with 20 million runs of the kept shapes would get the t-digest form; here it is forced, and agrees
    conn = Connection("clickhouse", "clickhouse", "127.0.0.1", sb.port, "default", Secret(""), "app", False, "local.env")
    with realdb.open_reader(conn, Audit(None, conn), settings=realdb.pull_settings(None, spread="tdigest")) as reader:
        approx = next(q for q in reader.workload(hours=24, top=50)["queries"] if q["hash"] == shape["hash"])["spread"]
    assert approx["method"] == "tdigest" and approx["no_result_runs"] == 12
    assert approx["result_rows"][2] == pytest.approx(sp["result_rows"][2], rel=0.05) and approx["result_rows"][0] == pytest.approx(sp["result_rows"][0], rel=0.3)
    # an account whose own profile accepts no settings still gets them (the reader's existing fallback), and limits from settings are sent
    with realdb.open_reader(conn, Audit(None, conn), settings=realdb.pull_settings(
            {"db_pull": {"partitions_per_table": 2, "limits": {"ch.catalog.partition_parts": {"seconds": 5}}}})) as reader:
        cut = reader.catalog()
        assert reader.audit.entries[-2]["id"] == "ch.catalog.partition_parts" and reader.audit.entries[-2]["limits"]["seconds"] == 5
    assert next(t for t in cut["tables"] if t["name"] == "calls")["partition_parts"]["ids"] == ids[:2]
    assert any("the 2 highest partition ids of each table were kept; 4 older partitions of 1 tables were left out" in n for n in cut["notes"])


@pytest.mark.sandbox
def test_generation_and_the_fit_use_them_on_a_real_sandbox(real_server):
    sb, out, _ = real_server
    facts = facts_mod.load(out)
    layout = facts.part_layout("clickhouse", "calls")
    assert layout["unit"] == "month" and layout["parts"] == [7.0, 3.0, 1.0, 1.0, 1.0, 1.0]
    by_age = facts.width_by_age("clickhouse", "calls")["payload"]
    assert [b["up_to"] for b in by_age["bands"]] == [0, 1, None] and by_age["rows_reported"] == 140_000 and by_age["rows"] == 141_000
    production = facts.production("clickhouse", [{"id": "s1", "finding": "Q-001"}])
    assert production["Q-001"]["no_result_share"] == 0.3 and production["Q-001"]["spread"]["method"] == "exact"

    definition = facts.definition("clickhouse", "calls")
    table = {"name": "calls", "rows": 141_000, "rows_basis": "", "rows_confidence": "high", "columns": [
        {"name": "tenant", "kind": "key", "distinct": 500, "source": "", "confidence": "low"},
        {"name": "ts", "kind": "timestamp", "days_back": 170, "source": "", "confidence": "low"},
        {"name": "kind", "kind": "constant", "value": "a", "source": "", "confidence": "low"},
        {"name": "payload", "kind": "text", "content": "ciphertext", "typical_bytes": 900, "source": "", "confidence": "low"}],
        "fixtures": [{"id": "Q-001", "share": 0.02, "min_rows": 50, "values": [{"column": "tenant", "value": "acme"}]}]}
    profile.apply_facts(table, "clickhouse", facts)
    payload = next(c for c in table["columns"] if c["name"] == "payload")
    assert payload["size_evidence"] == sizes.REAL_PARTITIONS and 900 < payload["mean_bytes"] < 950, "the table's mean; the bands spread it over time"
    rank = {"engine": "clickhouse", "engine_version": "25.8", "table_definitions": [definition], "candidates": [{
        "finding": "Q-001", "id": "s1", "title": "t", "severity": "high", "confidence": "high", "tables": ["calls"], "variants": [],
        "baseline_sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts", "params": {"t": "acme"}}]}
    prof = {"tables": [table]}
    real_tables = {"calls": facts.table_shape("clickhouse", "calls")}

    # generation, looked at part by part on the same container (the sandbox database is `default`; the "real" one is `app`)
    sb.realism = datagen.REALISM
    sb.execute("SYSTEM START MERGES")
    loaded = bench.load_tables(sb, rank, prof, 141_000, 1.0, lambda m: None, real_tables=real_tables)[0]
    assert loaded["ok"] and loaded["rows"] == 141_000
    built = sb.rows("SELECT partition_id, count() AS parts "
                    "FROM system.parts WHERE database = 'default' AND table = 'calls' AND active GROUP BY partition_id ORDER BY partition_id DESC")
    parts = [int(r["parts"]) for r in built]
    assert parts[:3] == [7, 3, 1] and set(parts[2:]) == {1}, f"the real layout by age, not the average of 2.3 parts everywhere: {parts}"
    assert loaded["part_layout"]["newest_parts"] == 7 and loaded["part_layout"]["real_newest_parts"] == 7.0 and loaded["part_layout"]["oldest_parts"] == 1
    assert loaded["parts"] == sum(parts) and loaded["part_layout"]["basis"] == "real parts per partition, by age"
    lengths = {r["m"]: float(r["len"]) for r in sb.rows(
        "SELECT dateDiff('month', ts, now()) AS m, avg(length(payload)) AS len FROM default.calls GROUP BY m")}
    assert 2400 < lengths[0] < 3700 and 640 < lengths[1] < 980 and all(150 < lengths[m] < 260 for m in lengths if m >= 2), lengths
    assert lengths[0] / lengths[3] > 10, "recent rows are as much heavier than old ones as in the real table (15 times), not the table's average"
    flat = bench.load_tables(sb, rank, {"tables": [{**table, "columns": [dict(c, width_by_age=None) for c in table["columns"]]}]}, 141_000, 1.0,
                             lambda m: None, real_tables={"calls": {k: v for k, v in real_tables["calls"].items() if k != "layout"}})[0]
    again = [int(r["parts"]) for r in sb.rows("SELECT count() AS parts FROM system.parts WHERE database = 'default' AND table = 'calls' AND active "
                                               "GROUP BY partition_id ORDER BY partition_id DESC")]
    assert set(again) == {2} and flat["part_layout"]["basis"] == "real table average", \
        "without the per-partition statements: the table average (14 parts over 6 partitions)"
    assert flat["part_layout"]["parts_hold"] == "time ranges" and "real_newest_parts" not in flat["part_layout"], "still cut by time"
    even = {r["m"]: float(r["len"]) for r in sb.rows("SELECT dateDiff('month', ts, now()) AS m, avg(length(payload)) AS len FROM default.calls GROUP BY m")}
    assert max(even.values()) / min(even.values()) < 1.3, "and one width for every age"
    sb.execute("DROP TABLE default.calls SYNC")
    sb.realism = ()

    # the whole benchmark: graded against the median, a heavy run for the 99th percentile, parts and marks compared
    logged = []
    result = bench.run(rank, prof, max_rows=141_000, scales=(1.0,), runs=1, production=production, real_tables=real_tables, fit_rounds=2,
                       log=logged.append)
    assert result["heavy_runs"] == [{"finding": "Q-001", "built": True, "apart": result["heavy_runs"][0]["apart"]}]
    scale = result["scales"][0]
    assert scale["tables"][0]["part_layout"]["newest_parts"] == 7
    fid = scale["findings"][0]["fidelity"]
    assert fid["graded_against"] == "median" and fid["no_result_share"] == 0.3
    assert fid["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.5), (fid, logged)
    assert fid["ratios_to_mean"]["rows_returned"] < 0.25, "the same run against the mean: a sixth of it, which the mean would have called off"
    assert fid["heavy"]["built"] and fid["heavy"]["ok"] and fid["heavy"]["graded_against"] == "p99"
    assert fid["heavy"]["ratios"]["rows_returned"] == pytest.approx(1.0, abs=0.5), (fid["heavy"], logged)
    assert fid["heavy"]["measured"]["result_rows"] > 20 * scale["findings"][0]["baseline"]["result_rows"]
    assert fid["selected"]["sandbox"]["parts"] > 0 and fid["selected"]["production"]["parts"] > 5 and fid["selected"]["ratios"]["parts"] is not None
    assert scale["fit"] and {"Q-001", "Q-001~heavy"} == set(scale["fit"][0]["before"])
    fixtures = {f["id"]: f for f in scale["fitted_fixtures"]["calls"]}
    assert fixtures["Q-001"]["share"] < 0.004 < 0.05 < fixtures["Q-001~heavy"]["share"], "two targets, two fixtures"
    assert any("against production's median run" in line for line in logged) and any("heavy run against production's 99th percentile" in line for line in logged)
    data = report.build_findings({**rank, "agent": {}, "shortlist": [], "rejected": [], "select_sites": 1,
                                  "candidates": [{**rank["candidates"][0], "causes": [], "assumptions": [], "original_sql": "",
                                                  "site": {"file": "app/s1.py", "line": 7}}]}, prof, result, None, facts)
    assert data["profile"][0]["columns"][3]["width_by_age"] == {"unit": "month", "bands": 3}, "the bands themselves stay on this machine"
    assert data["findings"][0]["real"]["spread"]["method"] == "exact" and data["findings"][0]["real"]["no_result_share"] == 0.3
    page = report.render_html(data)
    assert "graded against production" in page and "heavy run (production" in page and "parts by the partition" in page
