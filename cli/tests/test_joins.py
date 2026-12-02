"""The join scenario (joins.py): facts from the parsed statement, typed signals, mechanical variants, the agent focus, the
report. Statements are small and synthetic."""

from __future__ import annotations


import pytest

from codecop import blockers, joins, report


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


