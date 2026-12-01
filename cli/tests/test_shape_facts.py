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
import re
import subprocess
import time

import pytest
from typer.testing import CliRunner

from codecop import cli, client, grantscript, realdb
from codecop.realdb import DbError, check_statement
from codecop.realdb import clickhouse as rch
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod

from test_partition_spread import Canned, catalog_answers, workload_answers

PER_SHAPE = ("ch.workload.selected", "ch.workload.selected_arrays", "ch.workload.columns", "ch.workload.repeats", "ch.workload.minutes",
             "ch.workload.spread", "ch.workload.spread_tdigest")
NEW_IDS = (*PER_SHAPE, "ch.workload.inserts")
CEILINGS = {"seconds": 60, "rows_to_read": 30_000_000, "bytes_to_read": 8_000_000_000, "result_rows": 200_000,
            "memory_bytes": 2_000_000_000, "threads": 2}


# ---- the allowlist -------------------------------------------------------------

def test_the_statements_are_single_reads_with_limits_optional_and_on_every_replica():
    for sid in (*NEW_IDS, *(f"{s}.all_replicas" for s in NEW_IDS), "ch.catalog.partition_parts"):
        st = rch.STATEMENTS[sid]
        check_statement(st)
        assert st.optional, f"{sid}: a refusal is a note, not a failure"
        assert st.tier == ("A" if sid.startswith("ch.catalog") else "B")
        assert all(getattr(st.limits, k) <= v for k, v in CEILINGS.items()) and st.limits.threads == 2, sid
        # constant text, bound values only
        assert set(re.findall(r"\{(\w+):", st.sql)) <= {"dbs", "partitions", "max_rows", "from_hours", "to_hours", "hashes", "columns_per_shape"}, sid
        assert not re.search(r"\b(user|initial_user|address|initial_address|client_hostname|exception|log_comment|normalizeQuery)\b", st.sql), sid
        if sid.startswith("ch.workload"):
            assert ("clusterAllReplicas('default', system.query_log)" in st.sql) == sid.endswith(".all_replicas")
            assert "type = 'QueryFinish' AND is_initial_query" in st.sql
        if sid.split(".all_replicas")[0] in PER_SHAPE:
            assert "normalized_query_hash IN ({hashes:Array(UInt64)})" in st.sql and "query_kind = 'Select'" in st.sql
    # the full text of a run is read by one statement only, and only a count of it comes back
    assert [s for s in rch.STATEMENTS if s.split(".all_replicas")[0] in NEW_IDS and re.search(r"\bquery\b", rch.STATEMENTS[s].sql)
            ] == ["ch.workload.repeats", "ch.workload.repeats.all_replicas"]
    assert "uniq(cityHash64(query)) AS statements" in rch.STATEMENTS["ch.workload.repeats"].sql
    sel = rch.STATEMENTS["ch.workload.selected"].sql
    for piece in ("avg(ProfileEvents['SelectedParts']) AS selected_parts", "avg(ProfileEvents['SelectedMarks']) AS selected_marks",
                  "avg(ProfileEvents['SelectedPartsTotal']) AS selected_parts_total", "avg(ProfileEvents['SelectedMarksTotal']) AS selected_marks_total",
                  "avg(ProfileEvents['SelectedRanges']) AS selected_ranges", "max(mapContains(ProfileEvents, 'SelectedPartsTotal'))"):
        assert piece in sel, piece
    assert "has(ProfileEvents.Names, 'SelectedMarksTotal')" in rch.STATEMENTS["ch.workload.selected_arrays"].sql
    assert sel.count("ProfileEvents") >= 7 and "FROM system.query_log" in sel, "one statement reads ProfileEvents, not two"
    spread = rch.STATEMENTS["ch.workload.spread"].sql
    for piece in ("sumIf(read_bytes, result_rows = 0) AS no_result_read_bytes", "sumIf(read_rows, result_rows = 0) AS no_result_read_rows",
                  "countIf(result_rows > 0) AS result_runs", "sumIf(read_bytes, result_rows > 0) AS result_read_bytes"):
        assert piece in spread and piece in rch.STATEMENTS["ch.workload.spread_tdigest"].sql, piece
    assert "groupUniqArrayArray({columns_per_shape:UInt32})(columns) AS columns_read" in rch.STATEMENTS["ch.workload.columns"].sql
    assert "groupUniqArrayArray({columns_per_shape:UInt32})(projections) AS projections_used" in rch.STATEMENTS["ch.workload.columns"].sql
    minutes = rch.STATEMENTS["ch.workload.minutes"].sql
    assert "toUInt32(toStartOfMinute(event_time)) AS minute, count() AS runs" in minutes and minutes.endswith("LIMIT {max_rows:UInt32}")
    ins = rch.STATEMENTS["ch.workload.inserts"].sql
    assert "query_kind = 'Insert'" in ins and "quantile(0.5)(written_rows)" in ins and ins.endswith("LIMIT {max_rows:UInt32}")
    assert "toUInt32(max(modification_time)) AS last_modified" in rch.STATEMENTS["ch.catalog.partition_parts"].sql


def test_the_grant_script_needs_nothing_new():
    need = grantscript.clickhouse_needs()
    assert need["limits"] == CEILINGS, "the read-only profile's ceilings are the same: every new statement fits under them"
    assert {"query_log", "parts"} <= set(need["system_tables"])
    script = grantscript.clickhouse_script("codecop_reader", ["app"])
    assert "GRANT SELECT ON system.query_log TO codecop_reader;" in script and "GRANT SELECT ON `app`.*" not in script


def test_settings_switch_each_one_and_limits_are_overridable():
    s = realdb.pull_settings(None)
    assert (s["columns"], s["repeats"], s["minutes"], s["inserts"]) == (True, True, True, True)
    assert (s["columns_per_shape"], s["repeats_max_log_rows"], s["minutes_shapes"], s["minutes_max_rows"], s["inserts_tables"]) == (
        200, 500_000, 200, 500_000, 5_000)
    for bad in ({"minutes_shapes": -1}, {"columns_per_shape": "all"}):
        with pytest.raises(DbError):
            realdb.pull_settings({"db_pull": bad})
    off = Canned(workload_answers(), settings=realdb.pull_settings({"db_pull": {"columns": False, "repeats": False, "minutes": False, "inserts": False}}))
    w = off.workload(hours=24, top=50)
    assert not any(sid.split(".")[2] in ("columns", "repeats", "minutes", "inserts") for sid, _, _ in off.sent)
    assert "inserts" not in w and not any(k in w["queries"][0] for k in ("columns", "repeats", "minutes"))
    tuned = Canned(workload_answers(), settings=realdb.pull_settings({"db_pull": {"limits": {"ch.workload.minutes": {"result_rows": 3000, "seconds": 9}}}}))
    tuned.workload(hours=2, top=50)
    sent = [(p, st) for sid, p, st in tuned.sent if sid == "ch.workload.minutes"]
    assert sent and sent[0][1]["max_result_rows"] == 3000 and sent[0][1]["max_execution_time"] == 9
    assert len(sent[0][0]["hashes"]) == 2 and sent[0][0]["max_rows"] == 3000, "3000 rows fit 24 shapes of a 2 h window: one batch"


def test_dry_run_prints_every_statement_and_the_size_of_the_minutes(tmp_path):
    env = tmp_path / "x.env"
    env.write_text("CH_HOST=db.invalid\nCH_PORT=8443\nCH_USERNAME=u\nCH_PASSWORD=p\n")
    args = ["db", "pull", str(tmp_path), "--env-file", str(env), "--out", str(tmp_path / "o"), "--dry-run"]
    dry = CliRunner().invoke(cli.app, args, env={"COLUMNS": "400"})
    assert dry.exit_code == 0, dry.output
    for sid in NEW_IDS:
        assert f"{sid} (tier B, optional)" in dry.output, sid
        assert " ".join(rch.STATEMENTS[sid].sql.split()) in dry.output, sid
    assert " ".join(rch.STATEMENTS["ch.catalog.partition_parts"].sql.split()) in dry.output
    for expected in ("limits: 60s, 30,000,000 rows to read, 4.0 GB to read, 200,000 result rows, 1.0 GB memory, 2 threads",
                     "Over 24 h: at most 288,200 rows, about 1.2 MB in db_workload.json", "at most 200 column names",
                     "about 500,000 finished queries", "at most 5,000 tables", "Partition ids and times stay on this machine"):
        assert expected in dry.output, expected
    week = CliRunner().invoke(cli.app, [*args, "--hours", "168"], env={"COLUMNS": "400"}).output
    assert "Over 168 h: at most 500,000 rows, about 2.0 MB" in week, "capped by db_pull.minutes_max_rows"
    (tmp_path / "codecop.toml").write_text("[db_pull]\ncolumns = false\nrepeats = false\nminutes = false\ninserts = false\n")
    off = CliRunner().invoke(cli.app, args, env={"COLUMNS": "400"}).output
    for sid in ("ch.workload.columns", "ch.workload.repeats", "ch.workload.minutes", "ch.workload.inserts"):
        assert sid not in off, sid
    assert "db.invalid" not in dry.output and not (tmp_path / "o").exists()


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


def test_the_workload_carries_the_seven_facts_per_shape(tmp_path):
    reader = Canned(shape_answers(), tmp=tmp_path)
    w = reader.workload(hours=24, top=50)
    heavy, light = w["queries"]
    assert heavy["selected"] == {"parts_per_run": 9.25, "marks_per_run": 31.5, "parts_total_per_run": 10.0, "marks_total_per_run": 33.0,
                                 "ranges_per_run": 9.5, "runs": 40}
    assert light["selected"]["parts_total_per_run"] == 0.0, "the server counts the event (another shape has it): a real zero"
    assert heavy["spread"]["no_result_read_bytes"] == 4_800_000 and heavy["spread"]["result_read_bytes"] == 75_200_000
    assert heavy["columns"] == {"columns": ["calls.payload", "calls.tenant", "calls.ts"], "projections": [], "projection_runs": 0, "runs": 40}
    assert light["columns"]["projections"] == ["calls.by_tenant"]
    assert heavy["repeats"] == {"runs": 40, "statements": 35, "minutes": 30} and light["repeats"]["statements"] == 1
    assert heavy["minutes"] == {"start": "2026-11-29T11:50Z", "runs": [2] * 20}, "every minute active: one dense list"
    assert light["minutes"] == {"start": "2026-11-29T11:50Z", "at": [0, 10, 20, 30, 40, 50, 60, 70, 80], "runs": [1] * 9}, "sparse: offsets"
    assert w["inserts"][0] == {"table": "calls", "database": "tenant_acme", "inserts": 20, "written_rows": 1300, "written_bytes": 52_000,
                               "median_written_rows": 65, "total_ms": 300}
    assert w["inserts"][1]["table"] == ".inner_id.5d41" and w["inserts"][1]["database"] == "tenant_acme"
    assert w["columns"] == {"shapes": 2, "per_shape": 200} and w["repeats"] == {"window_hours": 24, "shapes": 2}
    assert w["minutes"] == {"shapes": 2, "asked": 2, "rows": 29, "requests": 1, "window_hours": 24} and w["notes"] == []
    sent = {sid: params for sid, params, _ in reader.sent}
    assert sent["ch.workload.columns"] == {"from_hours": 24, "to_hours": 0, "hashes": [111, 222], "columns_per_shape": 200}
    assert sent["ch.workload.inserts"] == {"from_hours": 24, "to_hours": 0, "max_rows": 5000}
    assert sent["ch.workload.minutes"] == {"from_hours": 24, "to_hours": 0, "hashes": [111, 222], "max_rows": 200_000}
    # every one is audited with its id, limits, rows and what the server read
    for sid in NEW_IDS[2:6] + ("ch.workload.inserts",):
        e = next(e for e in reader.audit.entries if e["id"] == sid)
        assert e["sent"] and e["ok"] and e["rows"] > 0 and e["read_rows"] and e["limits"]["seconds"] == 60, sid
    text = (tmp_path / realdb.AUDIT_FILE).read_text()
    assert "db7.internal" not in text and "svc_reader" not in text and "pw-123456" not in text


def test_a_counter_the_server_does_not_keep_is_null_and_said():
    old = shape_answers(**{"ch.workload.selected": [
        {"hash": h, "runs": 4, "selected_parts": 3.0, "selected_marks": 8.0, "selected_parts_total": 0, "selected_marks_total": 0,
         "selected_ranges": 3.0, "counts_parts_total": 0, "counts_marks_total": 0} for h in ("111", "222")]})
    w = Canned(old).workload(hours=24, top=50)
    assert w["queries"][0]["selected"]["parts_total_per_run"] is None and w["queries"][0]["selected"]["marks_total_per_run"] is None
    assert w["queries"][0]["selected"]["ranges_per_run"] == 3.0
    assert "the server's query log does not count SelectedPartsTotal: parts and marks chosen from are not known" in w["notes"]
    matched = match_mod.spread_fields(w["queries"][:1], 40)
    assert "selected_parts_total_per_run" not in matched and matched["selected_ranges_per_run"] == 3.0, "null stays absent, never 0"
    # the arrays form answers on a server without the Map; the older answer (no totals at all) still reads
    arrays = Canned(shape_answers(**{"ch.workload.selected": "x (ILLEGAL_TYPE_OF_ARGUMENT)",
                                     "ch.workload.selected_arrays": [{"hash": "111", "selected_parts": 3.0, "selected_marks": 8.0}]}))
    assert arrays.workload(hours=24, top=50)["queries"][0]["selected"] == {"parts_per_run": 3.0, "marks_per_run": 8.0}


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


def test_minutes_go_in_batches_that_fit_and_stop_at_the_total():
    many = [{"hash": str(h), "executions": 1, "total_ms": 1, "avg_ms": 1, "p95_ms": 1, "sum_read_rows": 1, "sum_read_bytes": 1000 - h,
             "max_read_bytes": 1, "sum_result_rows": 1, "sum_result_bytes": 1, "max_memory": 1, "avg_memory": 1, "users": 1, "tables": [],
             "first_seen": "", "last_seen": "", "by_bytes": h, "by_executions": h, "by_time": h} for h in range(1, 301)]
    answers = shape_answers(**{"ch.workload.top": many, "ch.workload.texts": [],
                               "ch.workload.minutes": lambda p: [{"hash": str(h), "minute": 1795953000 + 60 * m, "runs": 1}
                                                                  for h in p["hashes"] for m in range(1441)][:p["max_rows"]]})
    reader = Canned(answers)
    w = reader.workload(hours=24, top=300)
    batches = [p for sid, p, _ in reader.sent if sid == "ch.workload.minutes"]
    assert [len(b["hashes"]) for b in batches] == [138, 62], "200 shapes; 138 x 1,441 minutes fit 200,000 rows"
    assert w["minutes"]["shapes"] == 200 and w["minutes"]["rows"] == 200 * 1441 and w["minutes"]["asked"] == 200
    capped = Canned(answers, settings=realdb.pull_settings({"db_pull": {"minutes_max_rows": 10_000, "minutes_shapes": 50}}))
    w = capped.workload(hours=24, top=300)
    assert [p["max_rows"] for sid, p, _ in capped.sent if sid == "ch.workload.minutes"] == [10_000]
    assert w["minutes"]["rows"] == 10_000 and any("stopped at 10,000 rows (db_pull.minutes_max_rows)" in n for n in w["notes"])
    assert rch.compact_minutes([(120, 1), (60, 3)]) == {"start": "1970-01-01T00:01Z", "runs": [3, 1]}


def test_partition_parts_carry_when_they_last_changed_and_old_answers_still_read():
    times = catalog_answers()
    full = times["ch.catalog.partition_parts"]
    times["ch.catalog.partition_parts"] = lambda p: [{**r, "first_modified": 1795000000, "last_modified": 1795950000 + i} for i, r in enumerate(full(p))]
    calls = Canned(times).catalog()["tables"][0]
    assert calls["partition_parts"]["last_modified"] == [1795950000, 1795950001, 1795950002, 1795950003]
    assert calls["partition_parts"]["first_modified"] == [1795000000] * 4
    old = Canned(catalog_answers()).catalog()["tables"][0]["partition_parts"]
    assert set(old) == {"ids", "parts", "rows", "marks"}, "an answer without the times reads as before"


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


def test_the_call_site_carries_the_measured_empty_bytes_and_the_rest(tmp_path):
    site = pulled_out(tmp_path)["sites"]["s1"]
    assert site["empty_run_bytes"] == 4_800_000 and site["empty_run_rows"] == 98_304 and site["result_run_bytes"] == 75_200_000
    assert site["selected_parts_total_per_run"] == 10.0 and site["selected_marks_total_per_run"] == 33.0 and site["selected_ranges_per_run"] == 9.5
    assert site["runs_per_statement"] == round(40 / 35, 2) and site["active_minutes"] == 30 and site["repeats_window_hours"] == 24
    assert site["columns_read"] == ["calls.payload", "calls.tenant", "calls.ts"] and site["projections_used"] == [] and site["projection_run_share"] == 0.0
    assert '"minutes"' not in json.dumps(site) and '"start"' not in json.dumps(site), "the runs per minute stay in db_workload.json"
    facts = facts_mod.load(tmp_path)
    assert facts.production("clickhouse", [{"id": "s1", "finding": "Q-1"}])["Q-1"]["empty_run_bytes"] == 4_800_000
    # an older pull: every new field is absent, nothing else changes
    old = pulled_out(tmp_path, workload_answers())["sites"]["s1"]
    assert not any(k in old for k in ("empty_run_bytes", "runs_per_statement", "columns_read", "selected_parts_total_per_run"))
    assert old["no_result_share"] == 0.3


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

def local_image(version: str) -> str:
    from test_partition_spread import runtime_or_skip
    runtime = runtime_or_skip()
    found = subprocess.run([runtime, "image", "inspect", f"docker.io/clickhouse/clickhouse-server:{version}"], capture_output=True)
    if found.returncode != 0:
        pytest.skip(f"clickhouse-server:{version} is not pulled locally; not pulled for this test")
    return runtime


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


@pytest.mark.sandbox
@pytest.mark.parametrize("version", ["25.8", "24.8", "26.6"])
def test_the_seven_on_a_real_server_as_the_scripted_account(tmp_path, version):
    local_image(version)
    from codecop.engines.clickhouse import ClickHouseSandbox

    with ClickHouseSandbox(version) as sb:
        h = fill(sb, tmp_path, "codecop_reader", version)
        work = json.loads((tmp_path / "db_workload.json").read_text())["connections"]["clickhouse"]
        q = {k: next(x for x in work["queries"] if x["hash"] == v) for k, v in h.items()}
        a, b, c = q["A"], q["B"], q["C"]
        # empty runs, measured: 4 of the 12 runs of A return nothing; with the others they make up A's bytes read
        assert a["spread"]["no_result_runs"] == 4 and a["spread"]["result_runs"] == 8
        assert a["spread"]["no_result_read_bytes"] > 0 and a["spread"]["no_result_read_bytes"] + a["spread"]["result_read_bytes"] == a["read_bytes"]
        assert a["spread"]["no_result_read_rows"] + a["spread"]["result_read_rows"] == a["read_rows"]
        # pruning: A uses the key (fewer marks than it chose from); B selects every part and mark
        assert a["selected"]["marks_per_run"] < a["selected"]["marks_total_per_run"] and a["selected"]["ranges_per_run"] >= 1
        assert b["selected"]["parts_per_run"] == b["selected"]["parts_total_per_run"] == 3.0, b["selected"]
        assert b["selected"]["marks_per_run"] == b["selected"]["marks_total_per_run"] and b["selected"]["runs"] == 5
        # columns and projections, without the database
        assert a["columns"]["columns"] == ["events.payload", "events.tenant"] and a["columns"]["projections"] == []
        assert c["columns"]["projections"] == ["events.by_kind"] and c["columns"]["projection_runs"] == 4 and c["columns"]["runs"] == 4
        assert not any(n.startswith("app.") for x in work["queries"] for n in (x.get("columns") or {}).get("columns", []))
        # repeats: B is one statement five times; A is twelve statements
        assert b["repeats"] == {"runs": 5, "statements": 1, "minutes": b["repeats"]["minutes"]} and 1 <= b["repeats"]["minutes"] <= 2
        assert a["repeats"]["statements"] == 12
        # minutes: every run of B is in its series
        assert sum(b["minutes"]["runs"]) == 5 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ", b["minutes"]["start"])
        # inserts per table: 3 into events, 4 into audit; a table function is never a table
        ins = {r["table"]: r for r in work["inserts"]}
        assert ins["events"]["inserts"] == 3 and ins["events"]["written_rows"] >= 60_000 and ins["events"]["median_written_rows"] >= 20_000
        assert ins["audit"]["inserts"] == 4 and ins["audit"]["written_rows"] == 4 and ins["audit"]["database"] == "app"
        assert not any(t.startswith("_table_function") or t == "numbers" for t in ins)
        # partition changes: one first and last time per partition, within the last hour
        cat = json.loads((tmp_path / "db_catalog.json").read_text())["connections"]["clickhouse"]
        events = next(t for t in cat["tables"] if t["name"] == "events")["partition_parts"]
        assert len(events["last_modified"]) == len(events["ids"]) == 3 and all(time.time() - 3600 < t <= time.time() + 5 for t in events["last_modified"])
        assert all(f <= l for f, l in zip(events["first_modified"], events["last_modified"]))
        # the call site of A carries the measured bytes of its empty runs
        site = json.loads((tmp_path / "db_match.json").read_text())["engines"]["clickhouse"]["sites"]["a"]
        assert site["empty_run_bytes"] == a["spread"]["no_result_read_bytes"] and site["columns_read"] == ["events.payload", "events.tenant"]
        up = json.dumps(facts_mod.upload_summary(tmp_path))
        assert '"app' not in up and "first_modified" not in up and b["minutes"]["start"] not in up
        # every statement went out read-only under its limits, was audited, and none was refused
        audit = [json.loads(line) for line in (tmp_path / realdb.AUDIT_FILE).read_text().splitlines()]
        by_id = {e["id"]: e for e in audit}
        for sid in ("ch.workload.selected", "ch.workload.columns", "ch.workload.repeats", "ch.workload.minutes", "ch.workload.inserts",
                    "ch.workload.spread", "ch.catalog.partition_parts"):
            e = by_id[sid]
            assert e["ok"] and e["sent"] and e["read_rows"] > 0 and e["rows"] > 0 and e["limits"] == {
                k: getattr(rch.STATEMENTS[sid].limits, k) for k in realdb.LIMIT_FIELDS}, (sid, e)
        assert not any(e["id"] in ("ch.workload.selected_arrays",) for e in audit)
        refused = {e["id"] for e in audit if not e["ok"]}
        # a single server without READ ON REMOTE; 24.8 has no system.projections (an older statement's optional refusal)
        assert refused <= {"ch.check.replicas", *(["ch.catalog.projections"] if version.startswith("24.") else [])}, refused
        assert not any("does not count" in n for n in work["notes"]), f"{version} counts SelectedPartsTotal and SelectedMarksTotal"
