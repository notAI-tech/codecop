"""The join scenario (joins.py): facts from the parsed statement, typed signals, mechanical variants, the agent focus, the
report. Statements are small and synthetic."""

from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from codecop import bench, blockers, cli, joins, report
from codecop.engines.clickhouse import SandboxError, find_runtime


def ch_table(name: str, order_by: str, cols: dict[str, str], partition_by: str = "", engine: str = "MergeTree") -> dict:
    return {"name": name, "engine": engine, "engine_args": "", "order_by": order_by, "partition_by": partition_by, "primary_key": "",
            "ttl": "", "columns": [{"name": c, "type": t} for c, t in cols.items()], "defined_at": [f"schema.sql:{len(name)}"],
            "name_basis": "sql", "test_only": False, "renamed_from": []}


TRACES = ch_table("traces", "(project_id, toDate(timestamp), id)", {"id": "String", "project_id": "String", "timestamp": "DateTime64(3)",
                                                                       "name": "String"}, "toYYYYMM(timestamp)", "ReplacingMergeTree")
OBSERVATIONS = ch_table("observations", "(project_id, toDate(start_time), id)",
                        {"id": "String", "trace_id": "String", "project_id": "String", "start_time": "DateTime64(3)", "end_time": "DateTime64(3)"},
                        "toYYYYMM(start_time)", "ReplacingMergeTree")
INV = {"tables": [TRACES, OBSERVATIONS], "call_sites": []}


def signals(sql: str, inv: dict = INV, engine: str = "clickhouse", **settings) -> list[dict]:
    book = joins.Book(inv, None, engine)
    return [s for f in joins.analyze(sql, engine, book, joins.settings_of(settings or None)) for s in f["signals"]]


# ---- facts and signals ------------------------------------------------------------------------------------------------

def test_a_joined_side_without_the_time_bound_of_the_driving_side_is_flagged_and_the_tenant_one_the_engine_applies_is_muted():
    """traces JOIN observations, the time filter only on traces; the observations side read for the whole
    project. The tenant bound is carried by `o.project_id = t.project_id`, which ClickHouse applies itself."""
    sql = ("SELECT quantile(0.5)(date_diff('millisecond', o.start_time, o.end_time)) AS p50, t.name FROM traces t FINAL "
           "JOIN observations o FINAL ON o.trace_id = t.id AND o.project_id = t.project_id "
           "WHERE t.project_id = {projectId:String} AND t.timestamp >= {from:DateTime64(3)} GROUP BY t.name")
    got = {s["dim"]: s for s in signals(sql) if s["signal"] == "joined_side_unbounded"}
    assert set(got) == {"tenant", "time"}
    assert got["time"]["evidence"]["joined_key_columns"] == ["start_time"] and not got["time"]["evidence"]["implied_by_join_key"]
    assert got["tenant"]["evidence"]["engine_applies"] is True and got["time"]["evidence"]["engine_applies"] is False
    settings = joins.settings_of(None)
    assert joins.tier_of(got["tenant"], "clickhouse", settings) == "muted"
    assert joins.tier_of(got["time"], "clickhouse", settings) == "shown"
    assert joins.tier_of(got["tenant"], "clickhouse", joins.settings_of({"engine_applies_implied": []})) == "shown"


def test_the_driving_side_read_whole_while_the_joined_subquery_has_the_bound_gets_it_copied():
    """A table read with no tenant bound, joined INNER to a subquery that has one: the condition equates the tenant, so the
    copy returns the same rows. The bound sits inside the subquery, where the engine does not carry it over."""
    details = ch_table("details", "(tenant_id, conversation_id, event_id)", {"tenant_id": "String", "conversation_id": "String",
                                                                             "event_id": "String", "content": "String"})
    events = ch_table("events", "(tenant_id, event_id)", {"tenant_id": "String", "event_id": "String", "action": "String"})
    inv = {"tables": [details, events], "call_sites": []}
    sql = ("SELECT a.action, d.content FROM details d INNER JOIN (SELECT * FROM events PREWHERE tenant_id = {tenant:String} "
           "ORDER BY event_id LIMIT 1 BY event_id) a ON a.tenant_id = d.tenant_id AND a.event_id = d.event_id WHERE notEmpty(d.content)")
    book = joins.Book(inv, None, "clickhouse")
    settings = joins.settings_of(None)
    facts = joins.analyze(sql, "clickhouse", book, settings)
    sig = next(s for f in facts for s in f["signals"] if s["signal"] == "joined_side_unbounded")
    assert sig["evidence"]["side"] == "driving" and sig["evidence"]["engine_applies"] is False
    assert joins.tier_of(sig, "clickhouse", settings) == "shown"
    variant = joins.variants(sql, "clickhouse", book, facts, settings)[0]
    assert variant["rewrite"] == "push_bound" and variant["kind"] == "rewrite" and variant["same_results"] is True
    assert variant["sql"] == sql.replace("WHERE notEmpty", "WHERE d.tenant_id = {tenant:String} AND notEmpty")


def test_a_left_join_nothing_reads_is_dropped_only_when_the_schema_says_it_can_not_multiply_rows():
    """A LEFT JOIN of a subquery whose columns no part of the statement reads."""
    base = "SELECT t.name, count() AS c FROM traces t LEFT JOIN {side} o ON o.trace_id = t.id WHERE t.project_id = 'p' GROUP BY t.name"
    unique = base.format(side="(SELECT trace_id, count() AS n FROM observations GROUP BY trace_id)")
    multiplies = base.format(side="observations")
    book = joins.Book(INV, None, "clickhouse")
    settings = joins.settings_of(None)
    for sql, droppable in ((unique, True), (multiplies, False)):
        facts = joins.analyze(sql, "clickhouse", book, settings)
        sig = next(s for f in facts for s in f["signals"] if s["signal"] == "unused_left_join")
        assert bool(sig["evidence"]["unique_on_join_key"]) is droppable and sig["evidence"]["can_multiply_rows"] is not droppable
        assert joins.tier_of(sig, "clickhouse", settings) == ("shown" if droppable else "agent")
        shown = [{**f, "signals": [s for s in f["signals"] if joins.tier_of(s, "clickhouse", settings) == "shown"]} for f in facts]
        got = [v["rewrite"] for v in joins.variants(sql, "clickhouse", book, shown, settings)]
        assert ("drop_unused_left_join" in got) is droppable


def test_a_run_time_part_that_names_the_joined_side_means_its_columns_are_not_known():
    """`LEFT JOIN members AS m ... AND («m.user_id = ?»)`: a filter the code adds at run time reads the side."""
    sql = ("SELECT t.name FROM traces t LEFT JOIN observations o ON o.trace_id = t.id WHERE t.project_id = 'p' "
           "AND («o.start_time > now() - INTERVAL 1 DAY»)")
    assert not [s for s in signals(sql) if s["signal"] in ("unused_left_join", "join_for_one_column")]
    assert all(s["uncertain"] for s in signals(sql) if s["signal"] == "joined_side_unbounded")


def test_a_join_for_one_column_and_an_aggregate_after_a_join_go_to_the_agent_only():
    """Sessions joined to a GROUP BY session_id subquery over events only to read distinct_id."""
    sessions = ch_table("sessions", "(project_id, datetime, session_id)", {"project_id": "UInt16", "datetime": "DateTime",
                                                                           "session_id": "UInt64", "user_id": "String"}, "toYYYYMM(datetime)")
    events = ch_table("events", "(project_id, datetime, session_id)", {"project_id": "UInt16", "datetime": "DateTime", "session_id": "UInt64",
                                                                       "distinct_id": "String"}, "toYYYYMM(datetime)")
    inv = {"tables": [sessions, events], "call_sites": []}
    sql = ("SELECT countDistinct(s.session_id) AS sessions_count, countDistinctIf(fs.distinct_id, fs.distinct_id != '') AS users FROM sessions AS s "
           "ANY INNER JOIN (SELECT session_id, any(distinct_id) AS distinct_id FROM events AS e WHERE e.project_id = 1 "
           "AND e.datetime >= now() - INTERVAL 7 DAY GROUP BY session_id) AS fs USING (session_id) "
           "WHERE s.project_id = 1 AND s.datetime >= now() - INTERVAL 7 DAY")
    got = [s for s in signals(sql, inv) if s["signal"] == "join_for_one_column"]
    assert got and got[0]["evidence"]["columns"] == ["distinct_id"]
    assert joins.tier_of(got[0], "clickhouse", joins.settings_of(None)) == "agent"


def test_postgres_signals_are_muted_without_a_catalog_and_an_index_on_the_join_key_means_no_bound_is_needed():
    pg = {"tables": [{"name": "runs", "engine": "", "order_by": "", "partition_by": "", "primary_key": "id",
                      "columns": [{"name": "id", "type": "bigint"}, {"name": "team_id", "type": "bigint"}],
                      "indexes": [{"columns": ["team_id"], "unique": False}]},
                     {"name": "steps", "engine": "", "order_by": "", "partition_by": "", "primary_key": "id",
                      "columns": [{"name": "id", "type": "bigint"}, {"name": "run_id", "type": "bigint"}, {"name": "team_id", "type": "bigint"}],
                      "indexes": [{"columns": ["team_id"], "unique": False}]}], "call_sites": []}
    sql = "SELECT s.id FROM runs r JOIN steps s ON s.run_id = r.id WHERE r.team_id = 5"
    sig = [s for s in signals(sql, pg, "postgres") if s["signal"] == "joined_side_unbounded"]
    assert sig and joins.tier_of(sig[0], "postgres", joins.settings_of(None)) == "muted"
    pg["tables"][1]["indexes"].append({"columns": ["run_id"], "unique": False})
    assert not [s for s in signals(sql, pg, "postgres") if s["signal"] == "joined_side_unbounded"]


def test_settings_are_checked():
    assert joins.settings_of({"one_column_max": 2})["one_column_max"] == 2
    assert joins.settings_of({"shown": {"postgres": ["join_for_one_column"]}})["shown"]["clickhouse"] == ["joined_side_unbounded", "unused_left_join"]
    for bad in ({"one_column_max": -1}, {"shown": {"clickhouse": ["nope"]}}, {"variants": ["nope"]}, {"tenant_columns": "("},
                {"keep_uncertain": "yes"}, {"engine_applies_implied": ["oracle"]}):
        with pytest.raises(ValueError):
            joins.settings_of(bad)


# ---- the inventory, the agent focus, the report -----------------------------------------------------------------------

def site(sid: str, sql: str, **kw) -> dict:
    return {"id": sid, "file": f"app/{sid}.go", "line": 10, "symbol": "Load", "sql": sql, "statement": "select", "engine": "clickhouse",
            "tables": kw.pop("tables", ["traces", "observations"]), "is_test": False, "kind": "call", "known_sink": True, "flags": [],
            "resolution": "literal", "sql_hash": sid, "role": "app", "origins": [{"kind": "http", "name": "GET /x", "file": "a.go", "line": 1,
                                                                                    "hops": 1}], "sink": "conn.Query", **kw}


TIME_SQL = ("SELECT t.name, o.end_time FROM traces t JOIN observations o ON o.trace_id = t.id "
            "WHERE t.project_id = {p:String} AND t.timestamp >= {from:DateTime64(3)}")
UNUSED_SQL = ("SELECT t.name, count() AS c FROM traces t LEFT JOIN (SELECT trace_id, count() AS n FROM observations GROUP BY trace_id) o "
              "ON o.trace_id = t.id WHERE t.project_id = {p:String} GROUP BY t.name")


def test_scan_counts_tiers_and_makes_candidates_with_the_variants_it_can_prove():
    inv = {**INV, "call_sites": [site("s1", TIME_SQL), site("s2", UNUSED_SQL), site("s3", "SELECT 1 FROM traces")]}
    doc = joins.scan(inv, "clickhouse")
    assert doc["summary"]["join_statements"] == 2 and doc["summary"]["sizes_from"] == "none (schema only)"
    assert doc["candidates"] == ["s2"], "the time bound is not implied by the keys: no mechanical variant, the agent decides"
    assert set(doc["agent"]) == {"s1", "s2"}
    note = joins.prompt_note(next(s for s in doc["statements"] if s["id"] == "s1"))
    assert "joined_side_unbounded" in note and "time bound" in note
    new, extra = joins.candidates(doc, inv, None, "clickhouse")
    assert [c["finding"] for c in new] == ["J-001"] and new[0]["variants"][0]["rewrite"] == "drop_unused_left_join"
    assert new[0]["params"] == {"p": "v"} and new[0]["sql_from"] == "code"
    restricted = joins.restrict(inv, doc)
    assert {c["id"] for c in restricted["call_sites"]} == {"s1", "s2"} and all(c["join_note"] for c in restricted["call_sites"])


def test_augment_writes_definitions_a_schema_only_profile_and_the_relation_the_join_needs():
    inv = {**INV, "call_sites": [site("s2", UNUSED_SQL)]}
    doc = joins.scan(inv, "clickhouse")
    ranked, profile, notes = joins.augment(None, None, doc, inv, None, "clickhouse")
    assert [c["finding"] for c in ranked["candidates"]] == ["J-001"] and {d["name"] for d in ranked["table_definitions"]} == {"traces", "observations"}
    traces = next(d for d in ranked["table_definitions"] if d["name"] == "traces")
    assert "ENGINE = ReplacingMergeTree()" in traces["create_sql"] and "ORDER BY (project_id, toDate(timestamp), id)" in traces["create_sql"]
    by = {t["name"]: t for t in profile["tables"]}
    assert by["traces"]["fixtures"][0]["values"] == [{"column": "project_id", "value": "v"}]
    assert by["observations"]["relations"] == [{"column": "trace_id", "parent_table": "traces", "parent_column": "id", "same_as_parent": [],
                                                "basis": "CodeCop: the statement's join condition"}] and by["traces"]["relations"] == []
    assert any("join statements added" in n for n in notes)


def test_rank_focus_join_dry_run_shows_the_estimate_and_the_facts_in_the_prompt(tmp_path):
    inv = {"schema_version": 1, "repo": {"name": "x"}, "summary": {}, "tables": INV["tables"], "areas": [], "entry_points": [],
           "call_sites": [site("s1", TIME_SQL), site("s9", "SELECT name FROM traces WHERE project_id = {p:String}", tables=["traces"])],
           "version_evidence": [{"engine": "clickhouse", "version": "25.8", "source": "x"}]}
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps(inv))
    res = CliRunner().invoke(cli.app, ["rank", str(tmp_path), "--focus", "join", "--dry-run", "--engine-version", "25.8"], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    assert "Join focus" in res.output and "1 distinct queries" in res.output and "Est. cost at API rates $0.03 to $0.06" in res.output
    prompt = (out / "rank_prompt.md").read_text()
    assert "## Focus: joins" in prompt and "join signals (computed by CodeCop" in prompt and "joined_side_unbounded" in prompt
    assert "SELECT name FROM traces WHERE" not in prompt, "a statement that does not join is not in the focused plan"
    assert (out / "joins.json").exists()


def test_a_join_statement_with_no_provable_variant_has_a_state_and_a_next_step_and_the_report_draws_it():
    inv = {**INV, "call_sites": [site("s1", TIME_SQL)]}
    doc = joins.scan(inv, "clickhouse")
    ranked = {"engine": "clickhouse", "engine_version": "25.8", "candidates": [], "table_definitions": [], "agent": {"runner": "", "model": "", "cost_usd": 0},
              "shortlist": [], "rejected": []}
    data = report.build_findings(ranked, None, None, inv, joins=doc)
    row = data["joins"]["statements"][0]
    assert row["outcome"]["state"] == "not_judged" and row["outcome"]["reason"] == "join_not_asked"
    assert row["outcome"]["evidence"]["next_step"] == blockers.JOIN_NEXT_STEP
    assert row["drawing"][0]["driving"]["name"] == "traces" and row["drawing"][0]["joined"]["name"] == "observations"
    assert {d for f in row["drawing"][0]["driving"]["filters"] for d in f["dims"]} >= {"tenant", "time"}
    page = report.render_html(data)
    assert "Joins that may do more work than the page needs" in page and "no time bound" in page and "codecop rank --focus join" in page
    assert "blocked" not in page.lower().replace("st-blocked", "").replace("tag blocked", "").replace(".blocked", "")


# ---- sameness: a pushed-down filter that changes the rows is rejected -------------------------------------------------

class RowsSandbox:
    """Answers each statement with the rows a tiny ClickHouse would: a LEFT JOIN whose null side keeps its WHERE returns 2
    rows; the same filter moved inside the subquery keeps the unmatched rows too and returns 5."""
    floor_bytes = floor_rows = 0

    def measure(self, sql, params, runs):
        pushed = "WHERE v = 'x') o" in sql
        rows = 5 if pushed else 2
        return bench.Measurement(ok=True, read_rows=100 if pushed else 1000, read_bytes=1000 if pushed else 10_000, result_rows=rows,
                                 result_hash=f"h{rows}")

    def result_hash(self, sql, params):
        return self.measure(sql, params, 1).result_hash

    def apply_setup(self, statements):
        return []

    def undo_setup(self, statements):
        pass

    def storage_bytes(self, tables, setup_sql):
        return 0


def test_a_pushed_down_filter_that_changes_the_rows_is_rejected_and_never_called_a_win():
    base = "SELECT t.id, o.v FROM traces t LEFT JOIN (SELECT trace_id, v FROM observations) o ON o.trace_id = t.id WHERE o.v = 'x'"
    pushed = "SELECT t.id, o.v FROM traces t LEFT JOIN (SELECT trace_id, v FROM observations WHERE v = 'x') o ON o.trace_id = t.id"
    # CodeCop itself does not write this one: the filtered side is the null side of the LEFT JOIN
    scope_sig = [s for s in signals(base) if s["signal"] == "filter_after_join"]
    assert not scope_sig or scope_sig[0]["evidence"]["pushable"] is False
    cand = {"finding": "J-001", "tables": ["traces", "observations"], "params": {}, "baseline_sql": base,
            "variants": [{"kind": "rewrite", "rewrite": "push_filter", "sql": pushed, "setup_sql": [], "same_results": True}]}
    record = bench.bench_candidate(RowsSandbox(), cand, 1, lambda m: None)
    v = record["variants"][0]
    assert v["verdict"] == "rejected" and v["results_match"] is False, (v["verdict"], v["reason"])
    out = blockers.candidate_outcome("clickhouse", cand, record, blockers.variants_from_bench(record, cand["variants"]), [], {}, {},
                                     blockers.settings_of(None))
    assert out["state"] == "blocked" and out["reason"] == "fix_results_differ"
    assert report.STATE_LABEL[out["state"]] == "Needs another fix"


def _ch_or_skip() -> None:
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    if subprocess.run([rt, "image", "inspect", "docker.io/clickhouse/clickhouse-server:25.8"], capture_output=True).returncode != 0:
        pytest.skip("clickhouse-server:25.8 is not pulled")


@pytest.mark.sandbox
def test_in_the_sandbox_a_bound_copied_through_the_key_returns_the_same_rows_and_a_wrong_push_down_is_rejected():
    _ch_or_skip()
    pushed_wrong = ("SELECT t.id, o.n FROM traces t LEFT JOIN (SELECT trace_id, count() AS n FROM observations WHERE project_id = 'v' "
                    "GROUP BY trace_id) o ON o.trace_id = t.id")
    base = ("SELECT t.id, o.n FROM traces t LEFT JOIN (SELECT trace_id, count() AS n FROM observations GROUP BY trace_id) o "
            "ON o.trace_id = t.id WHERE t.project_id = {p:String} AND o.n > 0")
    inv = {**INV, "call_sites": [site("s1", "SELECT t.name, a.c FROM traces t INNER JOIN (SELECT trace_id, project_id, count() AS c FROM observations "
                                            "WHERE project_id = {p:String} GROUP BY trace_id, project_id) a ON a.trace_id = t.id AND a.project_id = t.project_id "
                                            "WHERE notEmpty(t.name)")]}
    doc = joins.scan(inv, "clickhouse")
    ranked, profile, _ = joins.augment(None, None, doc, inv, None, "clickhouse")
    ranked["engine_version"] = "25.8"
    cand = ranked["candidates"][0]
    assert cand["variants"][0]["rewrite"] == "push_bound"
    ranked["candidates"].append({**cand, "finding": "J-002", "id": "s2", "baseline_sql": base, "params": {"p": "v"},
                                 "variants": [{"kind": "rewrite", "rewrite": "push_filter", "sql": pushed_wrong, "setup_sql": [], "same_results": True,
                                               "change": "a filter moved where it changes the rows", "tradeoffs": []}]})
    result = bench.run(ranked, profile, max_rows=20_000, scales=(1.0,), runs=1, realism=())
    by = {f["finding"]: f for f in result["scales"][0]["findings"]}
    assert by["J-001"]["baseline"]["ok"], by["J-001"]["baseline"].get("error")
    good = by["J-001"]["variants"][0]
    assert good["results_match"] is True and good["verdict"] != "rejected", (good["verdict"], good["reason"])
    bad = by["J-002"]["variants"][0]
    assert by["J-002"]["baseline"]["ok"] and bad["results_match"] is False and bad["verdict"] == "rejected", (bad["verdict"], bad["reason"])
