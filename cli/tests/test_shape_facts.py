"""Seven more read-only facts of the ClickHouse pull:

  pruning            ch.workload.selected (extended): parts, marks and ranges selected, and the parts and marks chosen from
  columns            ch.workload.columns: columns read and projections used per shape (names without database)
  repeats            ch.workload.repeats: runs per distinct full statement, minutes active
  empty runs         ch.workload.spread (extended): rows and bytes read by the runs that returned nothing, and by the others
  minutes            ch.workload.minutes: runs per minute of the heaviest shapes (local only)
  inserts            ch.workload.inserts: inserts per table they name
  partition changes  ch.catalog.partition_parts (extended): first and last modification time per partition (local only)

The unit tests answer the statements from canned rows (test_partition_spread.Canned); the sandbox test at the end pulls from a
local ClickHouse container as the account `codecop db grant-script` creates. Nothing here connects to anything else.
"""

import json
import time

from typer.testing import CliRunner

from codecop import cli, client, grantscript, realdb
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod

from test_partition_spread import Canned, catalog_answers, workload_answers


# ---- the allowlist -------------------------------------------------------------


# ---- the reader, from canned rows ------------------------------------------------

def shape_answers(**more) -> dict:
    return workload_answers(**{
        "ch.workload.selected": [{"hash": "111", "runs": 40, "selected_parts": 9.25, "selected_marks": 31.5, "selected_parts_total": 10.0,
                                  "selected_marks_total": 33.0, "selected_ranges": 9.5, "counts_parts_total": 1, "counts_marks_total": 1},
                                 {"hash": "222", "runs": 9, "selected_parts": 11.0, "selected_marks": 11.0, "selected_parts_total": 0,
                                  "selected_marks_total": 0, "selected_ranges": 11.0, "counts_parts_total": 0, "counts_marks_total": 0}],
        "ch.workload.spread": [{"hash": "111", "read_rows_q": [8192, 90000, 110000], "read_bytes_q": [400_000, 9_000_000, 30_000_000],
                                "result_rows_q": [200, 11_000, 11_000], "no_result_runs": 12, "no_read_runs": 3, "no_result_read_bytes": "4800000",
                                "no_result_read_rows": 98_304, "result_runs": 28, "result_read_bytes": 75_200_000, "result_read_rows": 301_696},
                               {"hash": "222", "read_rows_q": [8192, 8192, 8192], "read_bytes_q": [9000, 9000, 9100], "result_rows_q": [1, 1, 1],
                                "no_result_runs": 0, "no_read_runs": 0, "no_result_read_bytes": 0, "no_result_read_rows": 0, "result_runs": 9,
                                "result_read_bytes": 81_000, "result_read_rows": 73_728}],
        "ch.workload.columns": [{"hash": "111", "columns_read": ["tenant_acme.calls.payload", "tenant_acme.calls.tenant", "tenant_acme.calls.ts"],
                                 "projections_used": [], "projection_runs": 0, "runs": 40},
                                {"hash": "222", "columns_read": ["tenant_acme.calls.tenant"], "projections_used": ["tenant_acme.calls.by_tenant"],
                                 "projection_runs": 9, "runs": 9}],
        "ch.workload.repeats": [{"hash": "111", "runs": 40, "statements": 35, "minutes": 30}, {"hash": "222", "runs": "9", "statements": 1, "minutes": 9}],
        "ch.workload.minutes": lambda p: [r for r in [
            {"hash": "111", "minute": 1795953000 + 60 * i, "runs": 2} for i in range(20)] + [
            {"hash": "222", "minute": 1795953000 + 600 * i, "runs": 1} for i in range(9)] if int(r["hash"]) in p["hashes"]][:p["max_rows"]],
        "ch.workload.inserts": [{"target": "tenant_acme.calls", "inserts": "20", "sum_written_rows": 1300, "sum_written_bytes": 52_000,
                                 "median_written_rows": 65.0, "total_ms": 300},
                                {"target": "tenant_acme..inner_id.5d41", "inserts": 20, "sum_written_rows": 20, "sum_written_bytes": 400,
                                 "median_written_rows": 1, "total_ms": 0}],
        **more})


def test_refusals_are_notes_and_the_repeats_window_is_cut_and_retried():
    refused = Canned(shape_answers(**{sid: "Code: 47. DB::Exception: Unknown identifier at db7.internal.example (UNKNOWN_IDENTIFIER)"
                                      for sid in ("ch.workload.columns", "ch.workload.repeats", "ch.workload.minutes", "ch.workload.inserts")}))
    w = refused.workload(hours=24, top=50)
    assert len(w["queries"]) == 2 and "inserts" not in w and w["minutes"]["shapes"] == 0
    for note in ("columns read per shape is not available (the server refused it (UNKNOWN_IDENTIFIER))",
                 "runs per distinct statement is not available (the server refused it (UNKNOWN_IDENTIFIER))",
                 "runs per minute are not available (the server refused it (UNKNOWN_IDENTIFIER))",
                 "inserts per table are not available (the server refused it (UNKNOWN_IDENTIFIER))"):
        assert note in w["notes"], note
    assert "db7" not in json.dumps(w["notes"])
    # 2.5 million log rows in 24 h: the text is read over the most recent 4 h; a limit there: once more over 1 h
    tries = []

    def repeats(p):
        tries.append(p["from_hours"])
        return "Limit for bytes to read exceeded (TOO_MANY_BYTES)" if p["from_hours"] > 1 else [{"hash": "111", "runs": 5, "statements": 5, "minutes": 5}]
    busy = Canned(shape_answers(log_rows=2_500_000, **{"ch.workload.repeats": repeats}))
    w = busy.workload(hours=24, top=50)
    assert tries == [4, 1] and w["repeats"] == {"window_hours": 1, "shapes": 1}
    assert any("counted over the last 1 h" in n for n in w["notes"]) and not any("not available" in n for n in w["notes"])


# ---- the match and the upload ----------------------------------------------------

def pulled_out(tmp_path, answers=None):
    cat = Canned(catalog_answers()).catalog()
    work = Canned(answers or shape_answers()).workload(hours=24, top=50)
    inventory = {"call_sites": [{"id": "s1", "file": "app/s1.py", "line": 7, "sql": "SELECT ts, payload FROM calls WHERE tenant = {t:String} ORDER BY ts",
                                 "tables": ["calls"], "engine": "clickhouse", "statement": "select", "is_test": False, "origins": []}]}
    matched = match_mod.match(inventory, work)
    (tmp_path / "db_catalog.json").write_text(realdb.compact_json({"schema_version": 1, "generated_at": "2026-11-28T10:00:00+00:00",
                                                                    "connections": {"clickhouse": {"engine": "clickhouse", "source": "prod.env", **cat}}}))
    (tmp_path / "db_workload.json").write_text(realdb.compact_json({"connections": {"clickhouse": {"engine": "clickhouse", **work}}}))
    (tmp_path / "db_match.json").write_text(json.dumps({"engines": {"clickhouse": matched}}))
    return matched


def test_only_numbers_and_bare_names_go_up_and_the_minutes_and_times_stay(tmp_path):
    pulled_out(tmp_path)
    up = facts_mod.upload_summary(tmp_path)
    site = up["workload"]["clickhouse"]["sites"]["s1"]
    assert site["columns_read"] == ["calls.payload", "calls.tenant", "calls.ts"] and site["empty_run_bytes"] == 4_800_000
    assert up["tables"][0]["inserts"] == {"inserts": 20, "written_rows": 1300, "written_bytes": 52_000, "median_written_rows": 65, "total_ms": 300}
    text = json.dumps(up)
    for leak in ("tenant_acme", "prod.env", "1795953000", "2026-11-29T11:50Z", "first_modified", "last_modified", "\"at\"", "inner_id"):
        assert leak not in text, leak
    assert client.find_forbidden({"database": up}) == []
    lines = " ".join(client.describe_upload({"inventory": {"call_sites": [], "tables": []}, "repo": {"name": "r", "commit": ""}, "database": up}))
    assert "The columns and projections 1 call sites read, as table.column" in lines and "Inserts per table" in lines
    assert "partition ids and when they changed, runs per minute" in lines
    # whatever a file holds under the new keys, only numbers and plain table.column names go up
    matched = json.loads((tmp_path / "db_match.json").read_text())
    row = matched["engines"]["clickhouse"]["sites"]["s1"]
    row.update(columns_read=["tenant_acme.calls.payload", "calls.tenant", "calls.x' OR 1=1 --", "db7.internal.example", 7, "SELECT password"],
               projections_used="tenant_acme.calls.p", empty_run_bytes="4800000 at db7.internal.example", runs_per_statement=float("nan"),
               active_minutes=-3, projection_run_share=2.0, selected_ranges_per_run=True, repeats_window_hours={"query": "SELECT 1"})
    (tmp_path / "db_match.json").write_text(json.dumps(matched))
    dirty = facts_mod.upload_summary(tmp_path)["workload"]["clickhouse"]["sites"]["s1"]
    assert dirty["columns_read"] == ["calls.tenant"], "a database prefix, a quote, a host-looking name with no table and text are dropped"
    for key in ("projections_used", "empty_run_bytes", "runs_per_statement", "active_minutes", "projection_run_share", "selected_ranges_per_run",
                "repeats_window_hours"):
        assert key not in dirty, key
    assert client.find_forbidden({"database": facts_mod.upload_summary(tmp_path)}) == []
    work = json.loads((tmp_path / "db_workload.json").read_text())
    work["connections"]["clickhouse"]["inserts"] = [{"table": "calls", "database": "tenant_acme", "inserts": "x", "written_rows": 1, "written_bytes": 1,
                                                     "median_written_rows": 1, "total_ms": 1}]
    (tmp_path / "db_workload.json").write_text(json.dumps(work))
    assert "inserts" not in facts_mod.upload_summary(tmp_path)["tables"][0], "one field that is not a number and the row is dropped"


# ---- on a real server ---------------------------------------------------------------


PASSWORD = "Pw-shape-facts-1"


def fill(sb, out, account: str, version: str) -> dict:
    """A small workload on the container, then a pull as the scripted read-only account. Returns the shape hashes.

    From 25.3 the server remembers which granules a filter matched nothing in (the query condition cache) and skips them the
    next time: B's later runs would select no part. Here it is off, so that every run of B selects every part."""
    no_cache = {} if version.startswith("24.") else {"use_query_condition_cache": 0}
    sb.execute("CREATE DATABASE app")
    sb.execute("CREATE TABLE app.events (tenant String, ts DateTime, kind LowCardinality(String), payload String, "
               "PROJECTION by_kind (SELECT kind, count() GROUP BY kind)) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts) "
               "SETTINGS index_granularity = 512")
    sb.execute("CREATE TABLE app.audit (id UInt32, note String) ENGINE = MergeTree ORDER BY id")
    sb.execute("SYSTEM STOP MERGES app.events")
    for month in (1, 2, 3):
        sb.execute(f"INSERT INTO app.events SELECT concat('t', toString(number % 50)), toDateTime('2026-0{month}-01 00:00:00') + number, "
                   f"if(number % 3 = 0, 'a', 'b'), randomPrintableASCII(40) FROM numbers(20000)")
    for i in range(4):
        sb.execute(f"INSERT INTO app.audit VALUES ({i}, 'n')")
    for i in range(12):            # A: the key is used; a third of the tenants do not exist (inside the key's range: a mark is read)
        tenant = f"t{i + 1}x" if i % 3 == 0 else f"t{i}"
        sb.execute(f"SELECT payload FROM app.events WHERE tenant = '{tenant}'", settings={"log_queries": 1})
    for _ in range(5):             # B: the same statement again and again, no key: every part and mark selected
        sb.execute("SELECT count() FROM app.events WHERE payload LIKE '%zzzz%'", settings={"log_queries": 1, **no_cache})
    for _ in range(4):             # C: answered from the projection
        sb.execute("SELECT kind, count() FROM app.events GROUP BY kind", settings={"log_queries": 1})
    sb.execute("SYSTEM FLUSH LOGS")
    for stmt in [s for s in grantscript.clickhouse_script(account, ["app"], cluster=False).split(";")]:
        kept = "\n".join(line for line in stmt.splitlines() if not line.startswith("--")).strip()
        if kept:
            sb.execute(kept.replace(grantscript.PLACEHOLDER, PASSWORD))
    hashes = {r["k"]: r["h"] for r in sb.rows(
        "SELECT multiIf(query LIKE '%tenant =%', 'A', query LIKE '%LIKE%', 'B', 'C') AS k, toString(any(normalized_query_hash)) AS h "
        "FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select' AND query LIKE '%FROM app.events%' "
        "AND query NOT LIKE '%system.query_log%' GROUP BY k")}
    env = out / "reader.env"
    env.write_text(f"CH_HOST=127.0.0.1\nCH_PORT={sb.port}\nCH_USERNAME={account}\nCH_PASSWORD={PASSWORD}\nCLICKHOUSE_DATABASE=app\n")
    (out / "inventory.json").write_text(json.dumps({"repo": {"name": "demo"}, "summary": {}, "tables": [], "call_sites": [
        {"id": "a", "file": "app/a.py", "line": 3, "sql": "SELECT payload FROM events WHERE tenant = {t:String}", "tables": ["events"],
         "engine": "clickhouse", "statement": "select", "is_test": False, "origins": []}]}))
    time.sleep(1.2)
    done = CliRunner().invoke(cli.app, ["db", "pull", str(out), "--env-file", str(env), "--out", str(out), "--top", "50"], env={"COLUMNS": "250"})
    assert done.exit_code == 0, done.output
    return hashes


