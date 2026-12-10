"""SQL assembled at run time: the prompt's SQL cut, sites with no text, the observed statement as a baseline, pieces,
production statements with no place in code, and tags. No agent, no network; the sandbox test is marked."""

import re

import pytest
from typer.testing import CliRunner

from codecop import blockers, cli, coverage, rank

from test_rank_batches import inventory, site


# ---- the SQL cut is a setting, and sites with no text are counted --------------------------------------------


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


def test_a_measured_observed_statement_with_no_variant_waits_for_the_paid_step():
    from codecop.bench import Measurement
    base = Measurement(ok=True, read_rows=1000, read_bytes=100_000, result_rows=5, result_hash="h").to_dict()
    s = blockers.settings_of(None)
    o = blockers.candidate_outcome("clickhouse", {"sql_from": "query_log", "tables": ["t"]}, {"baseline": base}, [], [], {}, {}, s)
    assert (o["state"], o["reason"], o["evidence"]["next_step"], o["sql_from"]) == ("not_judged", "variants_not_asked", "ask_agent_for_variants", "query_log")
    assert blockers.candidate_outcome("clickhouse", {"tables": ["t"]}, {"baseline": base}, [], [], {}, {}, s)["reason"] == "no_variant_proposed"
    # "Problem found" only with a problem measured: a read of a small share of its table, nothing proposed, is nothing to fix
    assert blockers.candidate_outcome("clickhouse", {"tables": ["t"]}, {"baseline": base}, [], [], {"t": 100_000}, {}, s)["state"] == "nothing_to_gain"
    roll = blockers.rollup([{"outcome": {"state": "fixed", "reason": "verified"}, "sql_from": "agent"},
                            {"outcome": {"state": "fixed", "reason": "verified"}, "sql_from": "query_log"}], s)
    assert roll["fixed_by_sql_from"] == {"agent": 1, "query_log": 1} and roll["fixed_not_seen_in_production"] == 1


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
