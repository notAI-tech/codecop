import json

from codecop import coverage, profile, scan_quality


def test_scan_with_no_engine_still_diagnoses_misrouting():
    rows = [dict(id=i, reason="other_engine", file="db.py", line=i) for i in range(5)]
    assert not scan_quality.checks({}, rows, [])
    assert scan_quality.checks({}, rows, [], scanned=True)[0]["code"] == "engine_scope"
    assert not scan_quality.checks({}, rows[:2], [], scanned=True)


def test_empty_read_feedback_is_scoped_to_candidate_and_engine(tmp_path):
    rank = dict(engine="sqlite", engine_version="3", table_definitions=[], candidates=[
        dict(finding=f"Q-{i}", id=str(i), tables=["orders"], site=dict(file="store.py", line=i),
             title="Recent orders", params={}, variants=[], baseline_sql="SELECT * FROM orders")
        for i in range(1, 7)])
    rows = [dict(finding=c["finding"], candidate_id=c["id"], baseline=dict(ok=True, result_rows=0))
            for c in rank["candidates"]]
    rows[2]["matched_run"] = {"result_rows": 1}
    rows[3]["candidate_id"] = "another"
    rows[4]["no_match_run"] = {"intentional": True}
    rows[5]["baseline"]["ok"] = False
    bench = dict(engine="sqlite", scales=[dict(findings=rows)])
    (tmp_path / "bench.json").write_text(json.dumps(bench))
    rank["empty_reads"] = scan_quality.profile_feedback(tmp_path, rank)
    assert rank["empty_reads"] == ["Q-1", "Q-2"]
    assert "previous sandbox run returned no rows for Q-1, Q-2." in profile.build_prompt(rank)
    run = coverage.EngineRun("sqlite", rank=rank, bench=bench)
    check, = scan_quality.checks({}, [], [run])
    assert check["count"] == 2 and "orders" in check["message"]
    assert not scan_quality.empty_candidates(rank, dict(bench, engine="postgres"))
    assert not scan_quality.empty_candidates(rank, dict(bench, partial=True))


def test_driver_import_without_queries_is_a_coverage_gap():
    inv = {"engine_evidence": {"sqlite": {"import": {"examples": ["data.py"]}}}}
    assert scan_quality.checks(inv, [], [])[0]["code"] == "missing_calls"
    assert not scan_quality.checks({}, [], [])


def test_postgres_shared_syntax_does_not_override_a_sqlite_driver(tmp_path):
    from codecop.discover import discover
    (tmp_path / "app.py").write_text("import sqlite_utils\ndb = sqlite_utils.Database('local.db')\n")
    (tmp_path / "queries.py").write_text("""
def save(db):
    db.execute("insert into things(id) values(1) on conflict(id) do nothing")
    db.execute("insert into things(id) values(2) returning id")
    db.execute("select * from things")
""")
    sites = discover(tmp_path)["call_sites"]
    assert len(sites) == 3 and {s["engine"] for s in sites} == {"sqlite"}
    (tmp_path / "app.py").write_text("import sqlite_utils, psycopg\nimport psycopg\n")
    assert all(s["engine"] == "postgres" for s in discover(tmp_path)["call_sites"][:2])


def test_dynamic_sites_with_no_verdict_show_in_scan_summary():
    rows = [{"state": "not_judged", "reason": "run_time_parts"}] * 4
    quality = scan_quality.checks({}, rows, [], scanned=True)
    cov = dict(sites=4, judged_share=0, judged_measured_share=0, quality_checks=quality)
    assert "Trace the query builders" in coverage.scan_line(cov)


def test_failed_table_is_flagged_once_for_multiple_queries():
    run = coverage.EngineRun("sqlite", rank={"candidates": [{"tables": ["events"]}] * 2},
                             bench={"scales": [{"tables": [{"name": "events", "ok": False}]}]})
    issue, = scan_quality.checks({}, [], [run])
    assert issue["code"] == "table_setup" and issue["count"] == 2


def test_quick_scan_row_limit_wins_over_scale_floor():
    from codecop.bench import sandbox_rows
    assert sandbox_rows(100000, 300, 0.1) == 300
    assert sandbox_rows(100000, 5000, 0.1) == 1000
