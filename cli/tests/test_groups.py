"""Scan groups (groups.py) and the group benchmark (groupbench.py).

Tests marked `sandbox` start a real ClickHouse container from an image that is already pulled and are skipped when
there is no runtime or no image."""

import json
import subprocess

import pytest

from codecop import bench, client, groupbench, groups, groups_view, sqlinfo
from codecop.engines.base import Measurement, SandboxError, find_runtime


# ---- parsed predicates --------------------------------------------------------------------------------------------

def test_scan_filters_reads_each_scan_and_its_predicates_from_the_parsed_statement():
    got = sqlinfo.scan_filters("SELECT arrayJoin(x) AS c, count() FROM logs FINAL WHERE tenant_id = {t:String} AND kind = 'a' "
                               "AND api_key IN [?..] AND ts >= ? AND ts < addDays(?, 1) GROUP BY c", "clickhouse")
    assert got["parse_ok"] and got["aggregate"] and got["grouped"]
    scan = got["scans"][0]
    assert scan["table"] == "logs" and scan["final"]
    assert [p["text"] for p in scan["predicates"]] == ["tenant_id = ?", "kind = ?", "api_key IN (?)", "ts >= ?", "ts < addDays(?)"]
    assert [p["equality"] for p in scan["predicates"]] == [True, True, True, False, False]
    # values of any kind and any list length are one value: the code's `$1`, a log's `?` and a literal compare equal
    a = sqlinfo.scan_filters("SELECT count(*) FROM t WHERE tenant = $1 AND k IN (1, 2, 3)", "postgres")["scans"][0]["predicates"]
    b = sqlinfo.scan_filters("SELECT sum(v) FROM t WHERE tenant = 'x' AND k IN (?)", "postgres")["scans"][0]["predicates"]
    assert [p["text"] for p in a] == [p["text"] for p in b] == ["tenant = ?", "k IN (?)"]


def test_scan_filters_counts_cte_reads_and_repeated_subqueries():
    got = sqlinfo.scan_filters("WITH e AS (SELECT a FROM ev WHERE p = ?) SELECT (SELECT count() FROM e), (SELECT sum(a) FROM e) "
                               "FROM one WHERE x IN (SELECT a FROM t2 WHERE z = 1) AND y IN (SELECT a FROM t2 WHERE z = 1)", "clickhouse")
    assert got["cte_reads"]["e"]["reads"] == 2 and got["cte_reads"]["e"]["tables"] == ["ev"]
    assert got["repeated_subqueries"][0]["reads"] == 2 and got["repeated_subqueries"][0]["tables"] == ["t2"]
    assert sqlinfo.scan_filters("WITH e AS NOT MATERIALIZED (SELECT 1 FROM ev) SELECT * FROM e, e AS f", "postgres")["cte_reads"]["e"]["materialized"] is False


# ---- detection ----------------------------------------------------------------------------------------------------

A = "SELECT count() AS n FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime}"
B = "SELECT sum(value) AS total, max(value) AS top FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime}"
C = ("SELECT kind, count() AS n, sum(value) AS v FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime} AND value > 500 "
     "GROUP BY kind ORDER BY kind")
D = ("WITH x AS (SELECT kind, value FROM events WHERE tenant = {t:String}) "
     "SELECT (SELECT count() FROM x) AS n, (SELECT sum(value) FROM x) AS total")
E = "SELECT kind, uniqExact(id) AS users FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime} GROUP BY kind"


def _site(i, sql, loop=True, origins=None, **kw):
    s = {"id": f"s{i}", "file": "job/run.go", "line": 10 + i, "symbol": "(*Job).Run", "statement": "select", "sql": sql, "engine": "clickhouse",
         "tables": ["events"], "is_test": False, "origins": origins or [], "origin_count": len(origins or [])}
    if loop:
        s["loop_context"] = [{"hop": 0, "file": "job/run.go", "line": 5, "function": "(*Job).Run", "kind": "per-item", "verified": True}]
    s.update(kw)
    return s


def _inventory():
    return {"repo": {"name": "demo"}, "call_sites": [_site(1, A), _site(2, B), _site(3, C), _site(4, D), _site(5, E),
                                                     _site(6, "SELECT * FROM other WHERE tenant = $1", loop=False)]}


def test_statements_of_one_loop_body_on_one_table_and_filter_are_one_group():
    data = groups.detect(_inventory())
    shared = [g for g in data["groups"] if g["kind"] == "shared_scan"]
    assert len(shared) == 1
    g = shared[0]
    assert g["table"] == "events" and g["member_count"] == 5 and g["confidence"] == "code_path_traced"
    assert [p["text"] for p in g["shared_filter"]] == ["tenant = ?"]
    assert g["run_together"] == [{"source": "loop", "file": "job/run.go", "line": 5, "function": "(*Job).Run", "confidence": "code_path_traced"}]
    assert {m["role"] for m in g["members"]} == {"aggregate", "count"} and all(m["sql_from"] == "code" and m["located"] == "site" for m in g["members"])
    rep = [g for g in data["groups"] if g["kind"] == "repeated_read"]
    assert len(rep) == 1 and rep[0]["repeated"] == {"what": "cte", "name": "x", "reads": 2, "tables": ["events"]}
    assert rep[0]["confidence"] == "one_statement" and rep[0]["members"][0]["site_ids"] == ["s4"]
    # a member of two groups is flagged; the same detection gives the same fingerprints
    assert any(m.get("shared_with") for m in g["members"]) and "members_shared_with_other_groups" in g["notes"]
    assert [x["fingerprint"] for x in groups.detect(_inventory())["groups"]] == [x["fingerprint"] for x in data["groups"]]


def test_entry_points_need_three_aggregates_and_functions_are_off_by_default():
    ep = [{"kind": "http", "name": "GET /stats", "file": "api.go", "line": 3}]
    inv = {"call_sites": [_site(1, A, loop=False, origins=ep), _site(2, B, loop=False, origins=ep)]}
    assert groups.detect(inv)["groups"] == [], "two statements under one route: below min_members_entry_point"
    inv["call_sites"].append(_site(3, C, loop=False, origins=ep))
    got = groups.detect(inv)["groups"]
    assert len(got) == 1 and got[0]["run_together"][0]["source"] == "entry_point" and got[0]["run_together"][0]["name"] == "GET /stats"
    assert groups.detect(inv, settings={"min_members_entry_point": 4})["groups"] == []
    plain = {"call_sites": [_site(1, A, loop=False), _site(2, B, loop=False)]}
    assert groups.detect(plain)["groups"] == []
    assert len(groups.detect(plain, settings={"use_same_function": True})["groups"]) == 1


def test_a_filter_that_is_not_shared_or_has_no_equality_makes_no_group():
    literal = {"call_sites": [_site(1, "SELECT count() FROM events WHERE active = true"), _site(2, "SELECT sum(v) FROM events WHERE active = true")]}
    assert groups.detect(literal)["groups"] == [], "only a literal of the code: not the same tenant or window"
    keyed = {"call_sites": [_site(1, "SELECT count() FROM events WHERE id = ?"), _site(2, "SELECT max(v) FROM events WHERE id = ?")]}
    assert groups.detect(keyed)["groups"] == [], "a lookup of one row by its key"
    inv = {"call_sites": [_site(1, "SELECT count() FROM events WHERE ts >= ?"), _site(2, "SELECT sum(v) FROM events WHERE ts >= ?")]}
    assert groups.detect(inv)["groups"] == []
    assert len(groups.detect(inv, settings={"require_equality": False})["groups"]) == 1
    other = {"call_sites": [_site(1, "SELECT count() FROM events WHERE tenant = ?"), _site(2, "SELECT sum(v) FROM events WHERE kind = ?")]}
    assert groups.detect(other)["groups"] == []


class _W:
    """A matched workload as patterns.Workload exposes it."""
    def __init__(self, queries, sites=None, texts=None):
        self.engine, self.window_hours, self.total_bytes, self.total_runs = "clickhouse", 7.4, 10_000, 100
        self.queries, self.sites, self.texts = queries, sites or {}, texts or {}


def test_production_shapes_whose_counts_agree_are_a_group_unless_their_code_has_different_entry_points():
    qs = [{"hash": "h1", "executions": 38, "read_bytes": 3000, "match": "none"}, {"hash": "h2", "executions": 38, "read_bytes": 1000, "match": "none"},
          {"hash": "h3", "executions": 39, "read_bytes": 500, "match": "none"}, {"hash": "h4", "executions": 900, "read_bytes": 500, "match": "none"}]
    texts = {"h1": "SELECT count() FROM logs WHERE tenant_id = ? AND ts >= ?", "h2": "SELECT uniq(u) FROM logs WHERE tenant_id = ? AND ts >= ?",
             "h3": "SELECT max(ts) FROM logs WHERE tenant_id = ?", "h4": "SELECT sum(x) FROM logs WHERE tenant_id = ?"}
    data = groups.detect({"call_sites": []}, [_W(qs, texts=texts)])
    g = data["groups"][0]
    assert len(data["groups"]) == 1 and g["confidence"] == "counts_agree" and g["member_count"] == 3
    assert {m["hash"] for m in g["members"]} == {"h1", "h2", "h3"} and all(m["sql_from"] == "query_log" and m["located"] == "none" for m in g["members"])
    assert g["measured"]["read_bytes"] == 4500 and g["measured"]["share_of_read_bytes"] == 0.45
    assert data["summary"]["read_bytes_once"] == 4500 and data["summary"]["share_of_read_bytes_once"] == 0.45
    # the same counts from two different jobs are not one cycle
    sites = {"a": {"match": "exact", "hashes": ["h1"], "executions": 38, "read_bytes": 3000},
             "b": {"match": "exact", "hashes": ["h2"], "executions": 38, "read_bytes": 1000}}
    qs2 = [dict(q, match="exact", site_ids=[s]) for q, s in zip(qs[:2], "ab")]
    inv = {"call_sites": [{**_site(0, texts["h1"], loop=False, origins=[{"kind": "job", "name": "one", "file": "x", "line": 1}]), "id": "a"},
                          {**_site(0, texts["h2"], loop=False, origins=[{"kind": "job", "name": "two", "file": "y", "line": 1}]), "id": "b"}]}
    assert groups.detect(inv, [_W(qs2, sites, texts)])["groups"] == []


def test_classifiers_label_a_group_for_other_rules():
    def count_and_page(g, members):
        return "count_next_to_page" if g["roles"].get("count") and g["roles"].get("page") else None
    groups.register_classifier(count_and_page)
    try:
        inv = {"call_sites": [_site(1, "SELECT count(*) FROM events WHERE tenant = ?"),
                              _site(2, "SELECT id FROM events WHERE tenant = ? ORDER BY id LIMIT 20")]}
        assert groups.detect(inv)["groups"] == [], "a page of rows in a loop body is not combined by default"
        g = groups.detect(inv, settings={"loop_aggregates_only": False})["groups"][0]
        assert g["roles"] == {"count": 1, "page": 1} and g["labels"] == ["count_next_to_page"]
    finally:
        groups.CLASSIFIERS.remove(count_and_page)


# ---- mechanical variants ------------------------------------------------------------------------------------------

def _cands():
    return [{"finding": f"Q-00{i}", "id": f"s{i}", "baseline_sql": sql, "params": {"t": "acme", "s": "2026-11-01 00:00:00"},
             "tables": ["events"], "variants": [], "site": {"file": "job/run.go", "line": 10 + i}, "sql_from": "code"}
            for i, sql in enumerate((A, B, C, D, E), 1)]


def _profile(rows=200_000):
    return {"tables": [{"name": "events", "rows": rows, "rows_basis": "", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique"}, {"name": "tenant", "kind": "key", "distinct": 50},
        {"name": "kind", "kind": "categorical", "values": [{"value": v, "weight": 1} for v in ("a", "b", "c", "d")]},
        {"name": "value", "kind": "int", "min": 0, "max": 1000}, {"name": "ts", "kind": "timestamp", "days_back": 30},
        {"name": "payload", "kind": "text", "avg_len": 300}],
        "fixtures": [{"id": "Q-001+Q-002+Q-003+Q-004+Q-005", "share": 0.05, "min_rows": 500, "values": [{"column": "tenant", "value": "acme"}]}]}]}


def _rank():
    return {"engine": "clickhouse", "engine_version": "25.8", "candidates": _cands(), "agent": {"cost_usd": 0}, "shortlist": [], "rejected": [],
            "table_definitions": [{"name": "events", "source": "code", "create_sql":
                                   "CREATE TABLE events (id String, tenant String, kind String, value UInt32, ts DateTime, payload String) "
                                   "ENGINE = MergeTree ORDER BY (tenant, ts)"}]}


def test_rules_combine_aggregates_of_one_scan_and_say_how_each_member_is_derived():
    doc = groups.detect(_inventory())
    prof, plans = groupbench.prepare(doc, _rank(), _profile())
    shared = next(p for p in plans if p["kind"] == "shared_scan")
    v = next(v for v in shared["variants"] if v["rule"] == "grouping_sets")
    assert len(v["replaces"]) == 4, "A, B, C and E are single-table aggregates; D reads a CTE and is left as it runs"
    sql = v["sql"]
    assert sql.count("FROM events") == 1 and "GROUPING SETS" in sql and "countIf((value > 500))" in sql
    # one consistent set of values: the group's own tenant, which no single-statement fixture holds
    vals = set(v["params"].values())
    assert "acme~g-001" in vals or any(str(x).startswith("acme~") for x in vals)
    der = {d["finding"]: d["derive"] for d in v["members"]}
    assert der["Q-003"]["order_by"] == "kind" and "m2_n > 0" in der["Q-003"]["where"] and "codecop_set" in der["Q-003"]["where"]
    assert der["Q-001"]["select"] == ["m0_c0 AS n"]
    # the group's fixtures: the members' pinned tenant, with the group's value, typical and heavy
    fx = [f for f in prof["tables"][0]["fixtures"] if f["id"].startswith(shared["id"])]
    assert {f["id"] for f in fx} == {shared["id"], shared["id"] + "~heavy"} and fx[1]["share"] > fx[0]["share"]
    rep = next(p for p in plans if p["kind"] == "repeated_read")
    m = rep["variants"][0]
    assert m["rule"] == "materialize_once" and m["setup"][0].startswith("CREATE TABLE codecop_once_") and "ENGINE = Memory" in m["setup"][0]
    assert "FROM x" not in m["sql"] and m["cleanup"][0].startswith("DROP TABLE IF EXISTS codecop_once_")


def test_the_conditional_form_of_an_aggregate():
    import sqlglot
    agg = lambda s: sqlglot.parse_one(s, read="clickhouse")
    assert groupbench.conditional(agg("count()"), "x > 1", "clickhouse").sql("clickhouse") == "countIf(x > 1)"
    assert groupbench.conditional(agg("uniqExact(u)"), "x > 1", "clickhouse").sql("clickhouse") == "uniqExactIf(u, x > 1)"
    assert groupbench.conditional(agg("countIf(a)"), "x > 1", "clickhouse").sql("clickhouse") == "countIf((a) AND (x > 1))"
    assert "quantileIf(0.5)(v, x > 1)" in groupbench.conditional(agg("quantile(0.5)(v)"), "x > 1", "clickhouse").sql("clickhouse")
    assert "FILTER(WHERE x > 1)" in groupbench.conditional(sqlglot.parse_one("sum(v)", read="postgres"), "x > 1", "postgres").sql("postgres").replace(" (", "(")


def test_a_group_whose_members_do_not_run_is_not_judged_and_says_why():
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, {**_rank(), "candidates": []}, _profile())
    g = doc["groups"][0]
    o = groupbench.outcome(g, None, next(p for p in plans if p["id"] == g["id"]))
    assert o["state"] == "not_judged" and o["reason"] == "group_member_not_runnable" and o["next_step"] == "connect_read_only_pull"


def test_the_paid_step_has_an_estimate_and_a_prompt_and_is_not_run(tmp_path):
    doc = groups.detect(_inventory())
    for g in doc["groups"]:
        g["runnable_members"] = g["member_count"]
        g["outcome"] = groupbench.outcome(g, {"variants": []}, {"runnable": g["member_count"]})
    est = groupbench.estimate(doc)
    assert est["groups"] == 2 and est["members"] == 6 and est["cost_low_usd"] == 0.18 and est["cost_high_usd"] == 0.36
    text = groupbench.prompt(doc, _rank(), "clickhouse", "25.8")
    assert "derive" in text and A in text and "Keep every parameter" in text


def test_upload_carries_codes_counts_and_normalized_text_only():
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    up = groupbench.for_upload(doc)
    text = json.dumps(up)
    assert "acme" not in text, "no parameter value, no fixture value"
    shared = next(g for g in up["groups"] if g["kind"] == "shared_scan")
    assert "{t:String}" not in text and "{g0" not in text and "tenant = ?" in shared["variants"][0]["normalized_sql"]
    assert client.find_forbidden({"groups": up}) == []
    assert "normalized_sql" not in json.dumps(groupbench.for_upload(doc, with_text=False))


def test_people_facing_words_never_say_blocked():
    for words in (groupbench.WORDS.values(), groupbench.STATE_WORDS.values()):
        for w in words:
            assert "blocked" not in w.lower() and "blocker" not in w.lower()
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    page = groups_view.html_section(doc)
    assert "Statements that read the same rows" in page and "blocked" not in page.lower()
    assert "blocked" not in "\n".join(groups_view.summary_lines(doc)).lower()
    assert "blocked" not in groupbench.handoff(doc["groups"][0]).lower()


def test_a_wrong_derivation_is_never_a_win_on_the_verdict_rules():
    base, var = Measurement(ok=True, read_rows=1000, read_bytes=100_000, result_rows=5), Measurement(ok=True, read_rows=300, read_bytes=30_000, result_rows=5)
    assert bench.verdict(base, var, True, match=False)[0] == "rejected"
    assert bench.verdict(base, var, True, match=None, why="not compared")[0] == "mixed"
    assert bench.verdict(base, var, True, match=True)[0] == "win"


# ---- the sandbox: a correct combined query passes, one that drops or double-counts a member's rows fails ------------

def _runtime_or_skip(image):
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(f"{image} is not pulled")


@pytest.mark.sandbox
def test_group_benchmark_on_a_real_sandbox():
    _runtime_or_skip("docker.io/clickhouse/clickhouse-server:25.8")
    doc = groups.detect(_inventory())
    shared = next(g for g in doc["groups"] if g["kind"] == "shared_scan")
    keys = {m["site_ids"][0]: m["key"] for m in shared["members"]}
    # two wrong combinations the harness must catch: one loses rows of a member, one counts every row twice
    shared["agent_variants"] = [
        {"sql": "SELECT kind, count() AS n, sum(value) AS v FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime} AND value > 500 "
                "GROUP BY kind", "change": "drops a kind", "members": [{"key": keys["s3"], "derive": {
                    "select": ["kind", "n", "v"], "where": "kind != 'a'", "order_by": "kind"}}]},
        {"sql": "SELECT count() AS n FROM events ARRAY JOIN [1, 2] AS dup WHERE tenant = {t:String} AND ts >= {s:DateTime}",
         "change": "counts twice", "members": [{"key": keys["s1"], "derive": {"select": ["n"]}}]}]
    prof, plans = groupbench.prepare(doc, _rank(), _profile())
    result = bench.run(_rank(), prof, max_rows=200_000, scales=(1.0,), runs=1, realism=(),
                       after_scale=groupbench.after_scale(doc, plans, 1, lambda msg: None))
    done = groupbench.results_into(doc, plans, result)
    g = next(x for x in done["groups"] if x["id"] == shared["id"])
    recs = {v["rule"] if v["source"] == "mechanical" else v["change"]: v for v in g["result"]["variants"]}
    rule = recs["grouping_sets"]
    assert rule["verdict"] == "win", (rule["verdict"], rule["reason"], rule["typical"]["members"])
    assert all(v is True for v in rule["members_reproduced"].values()) and len(rule["members_reproduced"]) == 4
    assert rule["typical"]["measurement"]["read_bytes"] < rule["typical"]["baseline"]["read_bytes"] * 0.5
    assert g["result"]["runs"]["typical"]["total"]["result_rows"] > 0 and g["result"]["runs"]["heavy"]["total"]["read_rows"] > g["result"]["runs"]["typical"]["total"]["read_rows"]
    assert recs["drops a kind"]["verdict"] == "rejected" and recs["drops a kind"]["members_reproduced"][keys["s3"]] is False
    assert recs["counts twice"]["verdict"] == "rejected" and recs["counts twice"]["members_reproduced"][keys["s1"]] is False
    assert g["outcome"]["state"] == "fixed" and g["outcome"]["reason"] == "verified"
    rep = next(x for x in done["groups"] if x["kind"] == "repeated_read")
    once = rep["result"]["variants"][0]
    assert once["members_reproduced"] == {rep["members"][0]["key"]: True}, once["typical"]["members"]
    text = groupbench.handoff(g)
    assert "Merge these call sites into one call" in text and "job/run.go:11" in text and "rows where" in text
    page = groups_view.html_section(done)
    assert "4 → 1 statement" in page and "✓" in page


def _two_load_groups():
    """The rank and profile of test_groups plus a statement on a table no member reads: bench loads two table groups."""
    rank = _rank()
    rank["candidates"].append({"finding": "Q-009", "id": "s9", "baseline_sql": "SELECT count() AS n FROM other WHERE tenant = {t:String}",
                               "params": {"t": "acme"}, "tables": ["other"], "variants": [], "site": {"file": "x.go", "line": 1}, "sql_from": "code"})
    rank["table_definitions"].append({"name": "other", "source": "code",
                                      "create_sql": "CREATE TABLE other (id String, tenant String) ENGINE = MergeTree ORDER BY tenant"})
    prof = _profile()
    prof["tables"].append({"name": "other", "rows": 2_000, "rows_basis": "", "rows_confidence": "low",
                           "columns": [{"name": "id", "kind": "unique"}, {"name": "tenant", "kind": "key", "distinct": 5}]})
    return rank, prof


def test_the_group_hook_runs_each_plan_once_in_the_load_group_that_holds_its_members():
    doc = groups.detect(_inventory())
    rank, prof = _two_load_groups()
    prof, plans = groupbench.prepare(doc, rank, prof)
    assert len(bench.plan_groups(rank, {}, {}, {}, {}, (), {})) == 2
    ran = []
    real = groupbench.run_all
    groupbench.run_all = lambda sb, todo, runs, log, tables: [ran.append((p["id"], [t["name"] for t in tables])) or {"id": p["id"]} for p in todo]
    try:
        hook = groupbench.after_scale(doc, plans, 1, lambda msg: None)
        other = hook(None, [{"name": "other", "ok": True}], prof, 1.0, findings={"Q-009"})
        events = hook(None, [{"name": "events", "ok": True}], prof, 1.0, findings={f"Q-00{i}" for i in range(1, 6)})
        assert other == [] and {r["id"] for r in events} == {p["id"] for p in plans}
        assert all(names == ["events"] for _, names in ran), "every plan ran on the load group holding its table"
        # members split over two load groups: not run as one unit, said once, never measured on a table that is gone
        split = groupbench.after_scale(doc, plans, 1, lambda msg: None)
        shared = next(p for p in plans if p["kind"] == "shared_scan")
        first = split(None, [{"name": "events", "ok": True}], prof, 0.1, findings={"Q-001"})
        again = split(None, [{"name": "events", "ok": True}], prof, 0.1, findings={"Q-002", "Q-003"})
        said = [r for r in first + again if r["id"] == shared["id"]]
        assert len(said) == 1 and said[0]["skip"] == "sandbox_table_not_loaded" and "different table groups" in said[0]["error"]
    finally:
        groupbench.run_all = real


@pytest.mark.sandbox
def test_group_benchmark_when_candidates_are_loaded_in_more_than_one_group():
    """bench.run loads tables no candidate reads together one group after another and drops each before the next:
    the group benchmark runs on its members' load group while those tables are loaded."""
    _runtime_or_skip("docker.io/clickhouse/clickhouse-server:25.8")
    doc = groups.detect(_inventory())
    rank, prof = _two_load_groups()
    prof, plans = groupbench.prepare(doc, rank, prof)
    result = bench.run(rank, prof, max_rows=200_000, scales=(1.0,), runs=1, realism=(),
                       after_scale=groupbench.after_scale(doc, plans, 1, lambda msg: None))
    scale = result["scales"][-1]
    assert len(scale["load_groups"]) == 2, scale.get("load_groups")
    done = groupbench.results_into(doc, plans, result)
    g = next(x for x in done["groups"] if x["kind"] == "shared_scan")
    assert g["result"].get("skip") is None, g["result"]
    rule = next(v for v in g["result"]["variants"] if v["rule"] == "grouping_sets")
    assert rule["verdict"] == "win" and all(v is True for v in rule["members_reproduced"].values()), (rule["verdict"], rule["reason"])
    assert g["result"]["runs"]["typical"]["total"]["result_rows"] > 0
    assert [f["finding"] for f in scale["findings"] if f["finding"] == "Q-009"] and len(scale["groups"]) == len(plans)


PG_A = "SELECT count(*) AS n FROM events WHERE tenant = {t:text} AND ts >= {s:timestamp}"
PG_B = "SELECT sum(value) AS total, max(value) AS top FROM events WHERE tenant = {t:text} AND ts >= {s:timestamp}"
PG_C = ("SELECT kind, count(*) AS n FROM events WHERE tenant = {t:text} AND ts >= {s:timestamp} AND value > 500 "
        "GROUP BY kind ORDER BY kind")


@pytest.mark.sandbox
def test_group_benchmark_on_a_real_postgres_sandbox_pages_decide():
    _runtime_or_skip("docker.io/library/postgres:17")
    inv = {"call_sites": [{**_site(i, sql), "engine": "postgres"} for i, sql in enumerate((PG_A, PG_B, PG_C), 1)]}
    doc = groups.detect(inv)
    assert len(doc["groups"]) == 1 and doc["groups"][0]["engine"] == "postgres"
    cands = [{"finding": f"Q-00{i}", "id": f"s{i}", "baseline_sql": sql, "params": {"t": "acme", "s": "2026-11-01 00:00:00"},
              "tables": ["events"], "variants": [], "site": {"file": "job/run.go", "line": 10 + i}, "sql_from": "code"}
             for i, sql in enumerate((PG_A, PG_B, PG_C), 1)]
    rank = {**_rank(), "engine": "postgres", "engine_version": "17", "candidates": cands, "table_definitions": [{"name": "events", "source": "code",
            "create_sql": "CREATE TABLE events (id text, tenant text, kind text, value int, ts timestamp, payload text); "
                          "CREATE INDEX events_tenant_ts ON events (tenant, ts)"}]}
    prof = _profile(60_000)
    prof["tables"][0]["fixtures"][0]["id"] = "Q-001+Q-002+Q-003"
    prof2, plans = groupbench.prepare(doc, rank, prof)
    v = plans[0]["variants"][0]
    assert v["rule"] == "grouping_sets" and "FILTER(WHERE" in v["sql"].replace(" (WHERE", "(WHERE") and "SETTINGS" not in v["sql"]
    result = bench.run(rank, prof2, max_rows=60_000, scales=(1.0,), runs=1, realism=(),
                       after_scale=groupbench.after_scale(doc, plans, 1, lambda msg: None))
    done = groupbench.results_into(doc, plans, result)
    rec = done["groups"][0]["result"]["variants"][0]
    assert all(x is True for x in rec["members_reproduced"].values()), rec["typical"]["members"]
    assert rec["verdict"] in ("win", "no_change", "mixed"), (rec["verdict"], rec["reason"])
    # on PostgreSQL the pages decide: the verdict reads the buffer pages, the rows are stated beside them
    assert rec["typical"]["measurement"]["read_bytes"] % 8192 == 0


# ---- the stage file, the CLI, the bundle --------------------------------------------------------------------------

def _out(tmp_path):
    out = tmp_path / ".codecop"
    out.mkdir()
    inv = {**_inventory(), "generated_at": "2026-11-28T00:00:00+00:00", "repo": {"name": "demo", "commit": "abc1234", "branch": "main"},
           "summary": {"sites": 6, "files_scanned": 1}, "tables": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    return out


def test_cli_writes_groups_the_handoff_and_the_report(tmp_path):
    from typer.testing import CliRunner
    from codecop import cli
    out = _out(tmp_path)
    got = CliRunner().invoke(cli.app, ["groups", str(tmp_path), "--out", str(out)])
    assert got.exit_code == 0, got.output
    data = json.loads((out / "groups.json").read_text())
    assert data["summary"]["groups"] == 2 and "scan groups" in got.output
    shared = next(g for g in data["groups"] if g["kind"] == "shared_scan")
    text = CliRunner().invoke(cli.app, ["handoff", shared["id"], str(tmp_path), "--out", str(out)])
    assert text.exit_code == 0 and "Scan group" in text.output and "blocked" not in text.output.lower()
    assert CliRunner().invoke(cli.app, ["handoff", "G-999", str(tmp_path), "--out", str(out)]).exit_code == 2
    rep = CliRunner().invoke(cli.app, ["report", str(tmp_path), "--out", str(out)])
    assert rep.exit_code == 0, rep.output
    assert "Statements that read the same rows" in (out / "report.html").read_text()


def test_the_bundle_carries_groups_without_values_or_database_names(tmp_path):
    from pathlib import Path
    out = _out(tmp_path)
    old, _ = client.build_bundle(out)
    assert "groups" not in old, "an out dir from before groups sends none"
    doc = groups.detect(json.loads((out / "inventory.json").read_text()))
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    doc["groups"][0]["members"][0]["sql"] = "SELECT secret"             # anything not on the list is dropped
    doc["groups"][0]["members"][0]["measured"] = {"executions": 1, "host": "db.internal"}
    doc["groups"][0]["variants"][0]["setup"] = ["CREATE TABLE x AS SELECT 'acme-secret-value'"]
    (out / "groups.json").write_text(json.dumps(doc))
    bundle, _ = client.build_bundle(out)
    sent = json.dumps(bundle["groups"])
    assert "secret" not in sent and "db.internal" not in sent and "acme" not in sent and "{t:String}" not in sent
    assert client.find_forbidden(bundle) == []
    assert any("scan groups" in line for line in client.describe_upload(bundle))
    bare, _ = client.build_bundle(out, observed_text=False)
    assert "normalized_sql" not in json.dumps(bare["groups"])
    scrubbed = groupbench.for_upload({"groups": [{**doc["groups"][1], "shared_filter": [
        {"column": "t", "op": "eq", "text": "proddb.events.t = ?", "equality": True}]}]}, databases={"proddb"})
    assert "proddb" not in json.dumps(scrubbed)
    jsonschema = pytest.importorskip("jsonschema")
    root = Path(__file__).parents[2]
    schema = json.loads((root / "schemas" / "run_bundle.schema.json").read_text())
    jsonschema.validate(bundle["groups"], {**schema["$defs"]["groups"], "$defs": schema["$defs"]})
