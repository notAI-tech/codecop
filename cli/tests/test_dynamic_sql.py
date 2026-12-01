"""SQL assembled at run time: the prompt's SQL cut, sites with no text, the observed statement as a baseline, pieces,
production statements with no place in code, and tags. No agent, no network; the sandbox test is marked."""

import json
import re

import pytest
from typer.testing import CliRunner

from codecop import blockers, cli, coverage, rank

from test_rank_batches import FakeRunner, inventory, site


# ---- the SQL cut is a setting, and sites with no text are counted --------------------------------------------

def test_the_prompt_shows_long_sql_whole_by_default_and_the_cut_is_a_setting(tmp_path):
    long_sql = "SELECT " + ", ".join(f"c{i}" for i in range(600)) + " FROM t0 WHERE x = 1"
    assert len(long_sql) > rank.LEGACY_MAX_SQL_CHARS
    inv = inventory([site(0, sql=long_sql), site(1)])
    whole = rank.plan(inv, "clickhouse", depth="all")
    assert whole.max_sql_chars == rank.MAX_SQL_CHARS and whole.cut_items() == []
    prompt = rank.build_prompt(inv, whole.items, whole.select_sites, "clickhouse", "25.8", 10, max_sql_chars=whole.max_sql_chars)
    assert long_sql in prompt and "more characters" not in prompt, "the whole statement reaches the agent"
    cut = rank.plan(inv, "clickhouse", depth="all", max_sql_chars=1800)
    assert [c["id"] for c in cut.cut_items()] == ["s000"]
    shown = rank.build_prompt(inv, cut.items, cut.select_sites, "clickhouse", "25.8", 10, max_sql_chars=1800)
    assert long_sql not in shown and "cut at 1,800 by CodeCop (rank.max_sql_chars): read the file" in shown
    # a stored batch whose agent saw only the start of a long statement is not reused as if it had read all of it
    assert rank.cut_flavor(whole.items, rank.MAX_SQL_CHARS) == "sql<=60000" and rank.cut_flavor([site(1)], rank.MAX_SQL_CHARS) == ""
    assert rank.cut_flavor(whole.items, rank.LEGACY_MAX_SQL_CHARS) == ""
    assert rank.rank_settings({"max_sql_chars": 5000}) == {**rank.RANK_DEFAULTS, **rank.SKIP_DEFAULTS, "max_sql_chars": 5000}
    assert rank.rank_settings(None) == {**rank.RANK_DEFAULTS, **rank.SKIP_DEFAULTS}
    for bad in (0, -1, "many", True, 1.5):
        with pytest.raises(ValueError):
            rank.rank_settings({"max_sql_chars": bad})
    assert rank.sql_cut_of({}) == 1800 and rank.sql_cut_of({"max_sql_chars": 9000}) == 9000

    out = tmp_path / "out"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({**inv, "repo": {"name": "demo"}, "generated_at": "2026-11-27T10:00:00+00:00",
                                                    "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": 2}]}))
    (tmp_path / "codecop.toml").write_text("[rank]\nmax_sql_chars = 2000\n")
    runner = FakeRunner(cost=0.1)
    runner.billing_note = lambda: "fake billing"
    runner.billing_mode = lambda: "plan"
    import codecop.agent
    original = codecop.agent.get_runner
    codecop.agent.get_runner = lambda name: runner
    try:
        ran = CliRunner().invoke(cli.app, ["rank", str(tmp_path), "--out", str(out), "--engine-version", "25.8", "--depth", "all", "--yes",
                                           "--no-classify-areas", "--no-db"], env={"COLUMNS": "250"})
    finally:
        codecop.agent.get_runner = original
    assert ran.exit_code == 0, ran.output
    assert "1 queries are longer than 2,000 characters" in ran.output
    data = json.loads((out / "rank.json").read_text())
    assert data["max_sql_chars"] == 2000 and data["sql_cut"] == [{"id": "s000", "chars": len(long_sql)}]
    assert "cut at 2,000 by CodeCop" in runner.prompts[0]


def test_sites_with_no_sql_text_are_counted_not_absent():
    sites = [site(0), site(1, sql="", resolution="unresolved", tables=[]), site(2, sql="", resolution="parameter", tables=[]),
             site(3, sql="", resolution="parameter", engine="postgres", tables=[]), site(4, sql="", resolution="unresolved", is_test=True, role="test")]
    cov = coverage.compute(inventory(sites))
    assert cov["no_text"] == {"sites": 3, "wrapper": 2, "unresolved": 1, "by_engine": {"clickhouse": 2, "postgres": 1}}, "tests are left out"
    ranked = coverage.compute(inventory(sites), {"engine": "clickhouse", "shortlist": [], "candidates": [], "rejected": [], "batches": []})
    reasons = {r["reason"]: r["sites"] for r in ranked["not_examined"]}
    assert reasons["no_sql_text"] == 3 and "unresolved_sql" not in reasons, "no text is its own reason, ahead of unresolved text"
    assert coverage.table_rows(cov)["no_text"][1][:4] == ["all", "3", "1", "2"]
    from codecop.realdb import match as match_mod
    m = match_mod.match(inventory(sites), {"engine": "clickhouse", "queries": [{"hash": "1", "text": "SELECT a FROM t0 WHERE x = ?",
                                                                               "executions": 1, "read_bytes": 1, "read_rows": 1, "total_ms": 1,
                                                                               "avg_ms": 1, "rank_by_bytes": 1, "tables": ["t0"]}]})
    assert m["sites_without_text"] == 2, "the engine's own sites with no text, tests left out"
    from codecop import report
    assert "3 call sites hold no SQL text" in report._no_text_html({"coverage": cov})
    assert blockers.OUTSIDE_CODE == (coverage.WRAPPER,)


# ---- the statement production ran, as the baseline -------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

from codecop import catalog_profile, observed, report  # noqa: E402
from codecop.realdb import facts as facts_mod, match as match_mod  # noqa: E402

EVENTS = ("CREATE TABLE analytics.events (`tenant` String, `kind` LowCardinality(String), `ts` DateTime, `payload` String) "
          "ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts)")
ACTIONS = ("CREATE TABLE analytics.actions (`tenant_id` String, `event_id` String, `name` String, `_version` UInt64) "
         "ENGINE = MergeTree ORDER BY (tenant_id, event_id)")
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def piece(name: str, n: int) -> str:
    cols = ", ".join(f"argMax(col_{name}_{i}, _version) AS col_{name}_{i}" for i in range(n))
    return f"SELECT event_id, {cols} FROM actions WHERE tenant_id = {{t:String}} AND name = '{name}' GROUP BY event_id"


def scenario():
    """A pulled ClickHouse log and an inventory: an exact match (Go `?` parameters), a template whose run-time part the log
    fills, a statement assembled from two pieces, a likely match, an ambiguous template, external data, and a statement
    no call site sends."""
    def col(name, type_, **kw):
        return {"name": name, "type": type_, "compressed_bytes": 100, "uncompressed_bytes": 400_000, "default_kind": "", **kw}
    catalog = {"connections": {"clickhouse": {"engine": "clickhouse", "version": "25.8.1.1", "databases": [{"database": "analytics"}],
        "tables": [
            {"database": "analytics", "name": "events", "engine": "MergeTree", "create_sql": EVENTS, "rows": 1_000_000, "sorting_key": "tenant, ts",
             "columns": [col("tenant", "String", in_sorting_key=True), col("kind", "LowCardinality(String)"), col("ts", "DateTime"), col("payload", "String")]},
            {"database": "analytics", "name": "actions", "engine": "MergeTree", "create_sql": ACTIONS, "rows": 200_000, "sorting_key": "tenant_id, event_id",
             "columns": [col("tenant_id", "String"), col("event_id", "String"), col("name", "String"), col("_version", "UInt64")]
             + [col(f"col_{p}_{i}", "String") for p in ("click", "view") for i in range(9)]}]}}}
    a, b = piece("click", 9), piece("view", 9)

    def logged(sql: str, name: str) -> str:
        return sql.replace("{t:String}", "?").replace(f"'{name}'", "?")
    whole = f"WITH a AS ({logged(a, 'click')}), b AS ({logged(b, 'view')}) SELECT * FROM a INNER JOIN b USING (event_id)"
    spread = {"read_rows": [5000, 9000, 40000], "read_bytes": [400000, 900000, 4000000], "result_rows": [3, 10, 50], "method": "exact",
              "no_result_runs": 2, "no_read_runs": 0}
    tmp = "`_tmp_0123abcd-0000-4000-8000-0123456789ab`"
    queries = [
        ("SELECT kind, count() FROM analytics.events WHERE (tenant = ?) AND (ts >= parseDateTimeBestEffort(?)) AND (kind = ?) GROUP BY kind",
         ["analytics.events"], 500, 50_000_000),
        ("SELECT payload, substring(payload, ?, ?) AS head FROM analytics.events WHERE tenant = _CAST(?..) AND (kind = ?) ORDER BY ts DESC LIMIT ?",
         ["analytics.events"], 300, 30_000_000),
        (whole, ["analytics.actions"], 200, 20_000_000),
        ("SELECT kind, payload, ts FROM analytics.events WHERE tenant = ? AND kind = ? AND ts > ? ORDER BY ts", ["analytics.events"], 100, 9_000_000),
        ("SELECT count() AS total_rows FROM analytics.events WHERE tenant = ? AND payload LIKE ?", ["analytics.events"], 50, 4_000_000),
        (f"SELECT e.kind FROM analytics.events AS e INNER JOIN {tmp} AS x ON x.k = e.tenant WHERE e.tenant = ?", ["analytics.events", tmp], 40, 3_000_000),
        ("SELECT max(ts) FROM analytics.unknown_rollup WHERE day = ?", ["analytics.unknown_rollup"], 900, 2_000_000),
    ]
    rows = []
    for n, (text, tables, executions, read_bytes) in enumerate(queries, start=1):
        rows.append({"hash": str(n), "text": text, "tables": tables, "executions": executions, "read_bytes": read_bytes, "read_rows": read_bytes // 80,
                     "result_rows": executions * 4, "result_bytes": executions * 400, "total_ms": executions * 20, "avg_ms": 20.0, "p95_ms": 50.0,
                     "max_read_bytes": read_bytes // executions * 6, "rank_by_bytes": n, "spread": spread, "text_truncated": False})
    workload = {"engine": "clickhouse", "window_hours": 24, "queries": rows,
                "totals": {"select": {"executions": 5000, "read_bytes": 200_000_000, "shapes": 40}}}

    def s(sid, sql, tables, **kw):
        return {"id": sid, "file": f"app/{sid}.go", "line": 7, "symbol": f"Repo.{sid}", "sql": sql, "tables": tables, "engine": "clickhouse",
                "statement": "select", "is_test": False, "resolution": kw.pop("resolution", "constant"), "sql_hash": f"h-{sid}", "role": "app",
                "origins": [{"kind": "activity", "name": "Sync", "file": "app/w.go", "line": 1, "hops": 1}], **kw}
    sites = [
        s("exact", "SELECT kind, count() FROM events WHERE tenant = ? AND ts >= parseDateTimeBestEffort(?) AND kind = 'click' GROUP BY kind", ["events"]),
        s("tpl", "SELECT {{cols}} FROM events WHERE tenant = {tenant:String} AND kind = 'view' ORDER BY ts DESC LIMIT 100", ["events"], resolution="file"),
        s("piece_a", a, ["actions"], resolution="file"), s("piece_b", b, ["actions"], resolution="file"),
        s("near", "SELECT kind, payload, ts FROM events WHERE tenant = {t:String} AND kind = {k:String} AND ts > {t0:DateTime} ORDER BY ts LIMIT 5", ["events"]),
        s("amb1", "SELECT count() AS total_rows FROM events WHERE tenant = ? AND «cond»", ["events"], resolution="template"),
        s("amb2", "SELECT count() AS total_rows FROM events WHERE «cond» AND payload LIKE ?", ["events"], resolution="template"),
        s("ext", "SELECT e.kind FROM events AS e INNER JOIN «ids» AS x ON x.k = e.tenant WHERE e.tenant = ?", ["events"], resolution="template"),
    ]
    inventory = {"repo": {"name": "demo"}, "summary": {}, "tables": [], "entry_points": [], "call_sites": sites}
    m = match_mod.match(inventory, workload)
    facts = facts_mod.Facts(catalog, {"engines": {"clickhouse": m}}, None, {"connections": {"clickhouse": workload}})
    rank_data = {"engine": "clickhouse", "engine_version": "25.8", "candidates": [], "table_definitions": [], "agent": {"runner": "fake", "model": "m"},
                 "shortlist": [{"id": x["id"], "file": x["file"], "line": 7, "batch": 0} for x in sites], "batches": [{"index": 0, "status": "done"}],
                 "rejected": [{"id": x["id"], "code": "unresolved_sql", "detail": "assembled"} for x in sites]}
    return inventory, facts, rank_data, m


def test_the_observed_statement_becomes_the_baseline_and_must_pass_the_shape_gate():
    inventory, facts, rank_data, m = scenario()
    assert {k: v["match"] for k, v in m["sites"].items()} == {"exact": "exact", "tpl": "template", "piece_a": "part", "piece_b": "part",
                                                              "near": "likely", "amb1": "template", "amb2": "template", "ext": "template"}
    obs = observed.build(inventory, facts, rank=rank_data, now=NOW)
    by_site = {c["id"]: c for c in obs["candidates"]}
    assert set(by_site) == {"exact", "tpl", "piece_a"}, "exact, template and a statement assembled from pieces"
    exact = by_site["exact"]
    assert (exact["sql_from"], exact["located"]) == ("query_log", "exact")
    # the code's literal goes back where the server wrote `?`; Go's positional parameters become typed named ones
    assert "kind = 'click'" in exact["baseline_sql"] and "analytics." not in exact["baseline_sql"]
    assert "{p_tenant:String}" in exact["baseline_sql"] and "parseDateTimeBestEffort({p_ts:String})" in exact["baseline_sql"]
    first = facts.workload["connections"]["clickhouse"]["queries"][0]["text"]
    assert observed.gate(exact["baseline_sql"], first, ["analytics.events"])["ok"] and not observed.gate(exact["baseline_sql"], "SELECT 1", [])["ok"]
    assert exact["params"]["p_tenant"] == "tenant-o001" and exact["observed"]["filled"] == {"code": 1, "catalog": 2, "neutral": 0, "open": 0}
    tpl = by_site["tpl"]
    # the code's {tenant:String} aligns with the server's _CAST(?..); the run-time part is shown as production sent it
    assert "tenant = {tenant:String}" in tpl["baseline_sql"] and "kind = 'view'" in tpl["baseline_sql"] and "LIMIT 100" in tpl["baseline_sql"]
    assert "substring(payload, 1, 1)" in tpl["baseline_sql"], "outside the filters a value nothing types is neutral"
    assert [f["marker"] for f in tpl["observed"]["fragments"]] == ["{{cols}}"] and 0 < tpl["observed"]["fixed_share"] < 1
    assert tpl["located"] == "template" and tpl["confidence"] == "high"
    # wrong-site protection: a likely match never becomes a candidate or a location; two templates of different SQL
    # matching one statement are ambiguous; a statement that reads external data can not be built
    gates = {r["site_id"]: r["reason"] for r in obs["rejected"]}
    assert gates == {"amb1": "ambiguous_template", "amb2": "ambiguous_template", "ext": "external_data"}
    assert "near" not in by_site and "near" not in obs["gates"]
    likely = next(s for s in obs["unlocated"]["statements"] if s["match"] == "likely")
    assert likely["possible_places"] == [{"site_id": "near", "file": "app/near.go", "symbol": "Repo.near",
                                          "basis": "same tables and nearly the same tokens (a likely match): not proof"}]
    assert "line" not in json.dumps(likely["possible_places"]), "a possible place never carries a line"
    nobody = next(s for s in obs["unlocated"]["statements"] if s["hash"] == "7")
    assert nobody["who"] == "other_service" and "analytics" not in nobody["normalized_text"] and nobody["tables"] == ["unknown_rollup"]
    # the labels stay across runs
    again = observed.build(inventory, facts, rank=rank_data, now=NOW, previous=obs)
    assert {c["id"]: c["finding"] for c in again["candidates"]} == {c["id"]: c["finding"] for c in obs["candidates"]}


def test_the_gate_refuses_what_changes_the_statement_and_values_nothing_types():
    text = "SELECT a FROM t WHERE (b = ?) AND (c = ?) ORDER BY a"
    assert observed.gate("SELECT a FROM t WHERE b = 'x' AND c = {p:String} ORDER BY a", text, ["t"]) == {"ok": True}
    changed = observed.gate("SELECT a FROM t WHERE b = 'x' ORDER BY a", text, ["t"])
    assert changed["ok"] is False and changed["reason"] == "shape_differs"
    assert observed.gate("SELECT a FROM t WHERE b = ? AND c = ? ORDER BY a", text, ["t"])["reason"] == "value_type_open"
    assert observed.gate("SELECT a FROM `?` WHERE b = 'x' AND c = 'y' ORDER BY a", text, ["t"])["reason"] == "identifier_masked"
    # a value in a filter that neither the code nor the catalog types stays open, and the gate refuses it
    built = observed.runnable("SELECT a FROM t WHERE myfunc(b) = ?", ["SELECT a FROM t WHERE «x»"], {"a": "String"})
    assert built["filled"]["open"] >= 1
    assert observed.gate(built["sql"], "SELECT a FROM t WHERE myfunc(b) = ?", ["t"])["reason"] == "value_type_open"
    # a trailing SETTINGS clause whose names the server masked is left out on both sides
    assert match_mod.shape("SELECT 1 FROM t SETTINGS `?` = ?, `?` = ?") == match_mod.shape("SELECT 1 FROM t")


def test_a_piece_gets_the_whole_statement_and_never_its_cost():
    inventory, facts, rank_data, m = scenario()
    obs = observed.build(inventory, facts, rank=rank_data, now=NOW)
    whole = next(c for c in obs["candidates"] if c["located"] == "part")
    o = whole["observed"]
    assert whole["title"].startswith("Production statement that contains") and o["places"] == ["piece_a", "piece_b"]
    assert [p["file"] for p in o["pieces"]] == ["app/piece_a.go", "app/piece_b.go"]
    assert o["joining_function"] == {"symbol": "Sync", "file": "app/w.go", "line": 1}, "both pieces are reached from one function"
    assert "name = 'click'" in whole["baseline_sql"] and "name = 'view'" in whole["baseline_sql"], "each piece's literals go back in its place"
    rank_aug, prof_aug, notes = catalog_profile.augment(rank_data, None, obs, facts, "clickhouse")
    data = report.build_findings(rank_aug, prof_aug, None, inventory, facts, gates=obs["gates"], observed=obs)
    f = {x["finding"]: x for x in data["findings"]}[whole["finding"]]
    assert (f["sql_from"], f["located"], f["real"]["match"]) == ("query_log", "part", "part")
    # the pieces' rejections are replaced by the statement they are part of; its cost is the statement's, never a piece's
    reasons = {r["id"]: r["outcome"]["reason"] for r in data["rejected_by_agent"]}
    assert reasons == {"near": "assembled_not_seen", "amb1": "assembled_shape_rejected", "amb2": "assembled_shape_rejected",
                       "ext": "assembled_shape_rejected"}
    gate = next(r for r in data["rejected_by_agent"] if r["id"] == "ext")["outcome"]["evidence"]["gate"]
    assert gate["reason"] == "external_data" and gate["hash"] == "6"
    assert {x["reason"]: x["queries"] for x in data["outcomes"]["reasons"]}["bench_not_run"] == 3
    page = report.render_html(data)
    assert "one of the places that build it" in page and "The pieces share one caller" in page and "SQL observed in production" in page
    assert "In production, place in code not found" in page and "possible: near.go" in page and "gate: external data" in page


def test_values_follow_the_column_and_the_fixture_puts_them_on_rows():
    inventory, facts, rank_data, m = scenario()
    obs = observed.build(inventory, facts, rank=rank_data, now=NOW)
    exact = next(c for c in obs["candidates"] if c["id"] == "exact")
    assert exact["params"]["p_ts"] == "2026-11-27 12:00:00", "a time bound: the last time_window_hours"
    rank_aug, prof_aug, notes = catalog_profile.augment(rank_data, None, obs, facts, "clickhouse")
    assert {d["name"] for d in rank_aug["table_definitions"]} == {"events", "actions"}
    assert all(d["source"] == "real catalog" for d in rank_aug["table_definitions"]) and notes
    events = next(t for t in prof_aug["tables"] if t["name"] == "events")
    assert events["rows"] == 1_000_000 and events["rows_evidence"] == "real catalog"
    kinds = {c["name"]: c for c in events["columns"]}
    assert kinds["tenant"]["kind"] == "key" and kinds["ts"]["kind"] == "timestamp" and kinds["kind"]["kind"] == "categorical"
    assert {v["value"] for v in kinds["kind"]["values"]} >= {"click"}, "the code's literals are values the data holds"
    assert all(c["confidence"] == "low" and "no agent" in c["source"] for c in events["columns"] if not c.get("filler"))
    fx = {f["id"]: f for f in events["fixtures"]}[exact["finding"]]
    assert fx["values"] == [{"column": "kind", "value": "click"}, {"column": "tenant", "value": "tenant-o001"}]
    assert fx["share"] == 5000 / 1_000_000, "production's median rows read per run over the table's rows"
    prod = catalog_profile.production(obs)[exact["finding"]]
    assert prod["spread"]["rows_read"] == [5000, 9000, 40000] and prod["max_bytes_read_per_run"] == 600000


def test_a_measured_observed_statement_with_no_variant_waits_for_the_paid_step():
    from codecop.bench import Measurement
    base = Measurement(ok=True, read_rows=1000, read_bytes=100_000, result_rows=5, result_hash="h").to_dict()
    s = blockers.settings_of(None)
    o = blockers.candidate_outcome("clickhouse", {"sql_from": "query_log", "tables": ["t"]}, {"baseline": base}, [], [], {}, {}, s)
    assert (o["state"], o["reason"], o["evidence"]["next_step"], o["sql_from"]) == ("not_judged", "variants_not_asked", "ask_agent_for_variants", "query_log")
    assert blockers.candidate_outcome("clickhouse", {"tables": ["t"]}, {"baseline": base}, [], [], {}, {}, s)["reason"] == "no_variant_proposed"
    roll = blockers.rollup([{"outcome": {"state": "fixed", "reason": "verified"}, "sql_from": "agent"},
                            {"outcome": {"state": "fixed", "reason": "verified"}, "sql_from": "query_log"}], s)
    assert roll["fixed_by_sql_from"] == {"agent": 1, "query_log": 1} and roll["fixed_not_seen_in_production"] == 1


def test_settings_of_the_dynamic_table():
    assert observed.settings_of(None) == observed.DEFAULTS
    assert observed.settings_of({"shape_min_share": 0.2, "max_shapes_per_site": 3})["max_shapes_per_site"] == 3
    for bad in ({"shape_min_share": -1}, {"max_shapes_per_site": 2.5}, {"neutral_values": "yes"}, {"observed_for": "some"}):
        with pytest.raises(ValueError):
            observed.settings_of(bad)


def test_the_new_pull_statements_are_read_only_limited_printed_by_dry_run_and_granted(tmp_path):
    """The tag, label and client statements: constant text that passes the read-only lock, optional, with limits; --dry-run prints each with
    its limits and the text cut; the grant script derives what they read; settings switch them off."""
    from codecop import grantscript, realdb
    from codecop.realdb import clickhouse as rch
    for sid in ("ch.workload.tags", "ch.workload.comments", "ch.workload.clients", "ch.workload.tags.all_replicas"):
        st = rch.STATEMENTS[sid]
        realdb.check_statement(st)
        assert st.optional and st.tier == "B" and st.limits == realdb.TAG_LIMITS and "query_log" in st.sql
    assert "'(?:codecop|qopt):([A-Za-z0-9_.:/-]{1,80})'" in rch.STATEMENTS["ch.workload.tags"].sql and "HAVING tag != ''" in rch.STATEMENTS["ch.workload.tags"].sql
    assert "{text_chars:UInt32}" in rch.STATEMENTS["ch.workload.texts"].sql and "20000" not in rch.STATEMENTS["ch.workload.texts"].sql
    assert not re.search(r"\b(user|initial_user|address|initial_address|current_database|forwarded_for)\b", rch.STATEMENTS["ch.workload.clients"].sql), "no account or address column"
    need = grantscript.clickhouse_needs()
    assert need["system_tables"] == sorted(set(need["system_tables"])) and "query_log" in need["system_tables"]
    assert need["limits"]["result_rows"] >= realdb.TAG_LIMITS.result_rows
    assert realdb.PULL_DEFAULTS["text_max_chars"] == 100_000 and all(realdb.PULL_DEFAULTS[k] for k in ("tags", "comments", "clients"))
    with pytest.raises(realdb.DbError):
        realdb.pull_settings({"db_pull": {"text_max_chars": -5}})

    env = tmp_path / "x.env"
    env.write_text("CH_HOST=db.invalid\nCH_PORT=8443\nCH_USERNAME=u\nCH_PASSWORD=p\n")
    (tmp_path / "codecop.toml").write_text("[db_pull]\ntext_max_chars = 50000\n")
    dry = CliRunner().invoke(cli.app, ["db", "pull", str(tmp_path), "--env-file", str(env), "--out", str(tmp_path / "o"), "--dry-run"],
                             env={"COLUMNS": "250"})
    assert dry.exit_code == 0, dry.output
    for expected in ("ch.workload.tags (tier B, optional)", "ch.workload.comments (tier B, optional)", "ch.workload.clients (tier B, optional)",
                     "extract(log_comment, '(?:codecop|qopt):([A-Za-z0-9_.:/-]{1,80})') AS tag", "topK(3)(substring(log_comment, 1, 120))",
                     "text_chars = 50,000 characters", "50,000 result rows", "the labels and client names never"):
        assert expected in dry.output, expected
    assert "db.invalid" not in dry.output and not (tmp_path / "o").exists()
    (tmp_path / "codecop.toml").write_text("[db_pull]\ntags = false\ncomments = false\nclients = false\n")
    off = CliRunner().invoke(cli.app, ["db", "pull", str(tmp_path), "--env-file", str(env), "--out", str(tmp_path / "o"), "--dry-run"],
                             env={"COLUMNS": "250"})
    assert "ch.workload.tags" not in off.output and "ch.workload.comments" not in off.output


def test_a_tag_places_a_statement_and_never_a_wrong_site():
    sites = [{"id": "a", "file": "src/reports/daily.go", "line": 88, "end_line": 95, "symbol": "Builder.BuildReport", "sql": "", "engine": "clickhouse"},
             {"id": "b", "file": "src/reports/daily.go", "line": 140, "symbol": "Builder.Other", "sql": "", "engine": "clickhouse"},
             {"id": "c", "file": "other/daily.go", "line": 88, "symbol": "Other.BuildReport", "sql": "", "engine": "clickhouse"}]
    assert [s["id"] for s in match_mod.sites_for_tag("reports/daily.go:90", sites)] == ["a"], "inside the call's lines"
    assert [s["id"] for s in match_mod.sites_for_tag("src/reports/daily.go:150", sites)] == ["b"], "the nearest call site above"
    assert match_mod.sites_for_tag("src/reports/daily.go:500", sites) == [], "too far from any call site: names nothing"
    assert [s["id"] for s in match_mod.sites_for_tag("BuildReport", sites)] == ["a", "c"], "a function name in two places: both, one of n"
    assert match_mod.sites_for_tag("nothing", sites) == []


def test_the_paid_variant_step_keeps_the_baseline_and_says_its_cost_first(tmp_path):
    """`codecop rank --observed-variants` with a stand-in agent: the estimate first, the baseline never changes, an id that
    was not asked about is dropped, and a rebuild of observed.json keeps the paid answers."""
    from codecop.agent import AgentResult
    inventory, facts, rank_data, m = scenario()
    doc = observed.build(inventory, facts, rank=rank_data, now=NOW)
    est = observed.variants_estimate(doc)
    assert est["statements"] == 3 and est["batches"] == 1 and est["cost_low_usd"] == round(3 * rank.COST_PER_QUERY_USD[0], 2)
    first = doc["candidates"][0]

    class Agent:
        name = "fake"
        prompts: list = []

        def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
            self.prompts.append(prompt)
            assert schema["properties"]["candidates"]["items"]["required"] == ["id", "variants"]
            v = {"kind": "rewrite", "sql": first["baseline_sql"] + " SETTINGS optimize_read_in_order = 1", "setup_sql": [], "same_results": True,
                 "change": "read in order", "tradeoffs": ["needs_setting"]}
            return AgentResult(output={"candidates": [{"id": first["finding"], "variants": [v]}, {"id": "Q-999", "variants": [v]}]},
                               model="fake-1", cost_usd=0.07, duration_s=1.0, turns=1, usage={})

    agent = Agent()
    got = observed.ask_for_variants(doc, facts.definitions("clickhouse", {"events", "actions"}), tmp_path, agent, engine="clickhouse", version="25.8")
    assert got == {"asked": 3, "with_variants": 1, "cost_usd": 0.07, "stopped_by_budget": False, "not_asked": 0,
                   "stopped_by_limit": False, "answered_before": 0}
    assert "The baseline is fixed" in agent.prompts[0] and first["baseline_sql"] in agent.prompts[0] and "analytics" not in agent.prompts[0]
    assert first["variants"][0]["kind"] == "rewrite" and all(c["variants_asked"] for c in doc["candidates"])
    assert observed.variants_estimate(doc)["statements"] == 0 and doc["agent"]["cost_total_usd"] == 0.07
    again = observed.build(inventory, facts, rank=rank_data, now=NOW, previous=doc)
    kept = {c["finding"]: c for c in again["candidates"]}[first["finding"]]
    assert kept["variants"] == first["variants"] and kept["variants_asked"] and again["agent"]["cost_total_usd"] == 0.07
