"""The loop benchmark (loopbench.py): an N+1 or per-item query run once per item against one batched statement.

Most tests run on a small SQLite stand-in for the sandbox (the rule's PostgreSQL text runs there as it is). Tests marked
`sandbox` start a real ClickHouse or PostgreSQL container from an image that is already pulled and are skipped when there
is no runtime or no image."""

import json
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest

from codecop import client, loopbench as L, patterns, patterns_view
from codecop.engines.base import Measurement, SandboxError, find_runtime
from codecop.engines.postgres import render_params

ROOT = Path(__file__).parents[2]

MEMBER_PG = "SELECT id, name, version FROM prompts WHERE project_id = {p:text} AND name = {n:text} ORDER BY version DESC LIMIT 1"
DRIVER_PG = "SELECT child_name FROM deps WHERE project_id = {p:text} AND parent_id = {parent:text}"


def _inventory(member_sql=MEMBER_PG, uses=True, verified=True, kind="per-item", source="query"):
    lc = {"hop": 0, "file": "svc/prompts.ts", "line": 40, "function": "resolve", "form": "for-each", "vars": ["dep"], "kind": kind,
          "kind_basis": "iterates a collection", "over": "deps", "source": source, "driver": {"site_ids": ["d1"], "hops": 0},
          "uses_loop_var": uses}
    if not verified:
        lc["verified"] = False
    return {"repo": {"name": "demo"}, "call_sites": [
        {"id": "m1", "file": "svc/prompts.ts", "line": 42, "symbol": "resolve", "statement": "select", "engine": "postgres",
         "sql": 'SELECT id, name, version FROM prompts WHERE project_id = «projectId» AND name = «dep.name» ORDER BY version DESC LIMIT 1',
         "tables": ["prompts"], "is_test": False, "loop_context": [lc]},
        {"id": "d1", "file": "svc/prompts.ts", "line": 30, "symbol": "resolve", "statement": "select", "engine": "postgres",
         "sql": 'SELECT child_name FROM deps WHERE project_id = «projectId» AND parent_id = «current.id»', "tables": ["deps"],
         "is_test": False, "loop_collection": True}]}


def _rank(member_sql=MEMBER_PG, driver=False):
    cands = [{"finding": "Q-001", "id": "m1", "baseline_sql": member_sql, "params": {"p": "zz9", "n": "nm0"}, "tables": ["prompts"],
              "variants": [], "site": {"file": "svc/prompts.ts", "line": 42}, "sql_from": "code"}]
    if driver:
        cands.append({"finding": "Q-002", "id": "d1", "baseline_sql": DRIVER_PG, "params": {"p": "zz9", "parent": "x"}, "tables": ["deps"],
                      "variants": [], "site": {"file": "svc/prompts.ts", "line": 30}, "sql_from": "code"})
    return {"engine": "postgres", "engine_version": "17", "candidates": cands, "table_definitions": []}


class Fake:
    """A stand-in for a sandbox: SQLite runs the statements; a full scan of the table is what every statement reads, and a
    batched statement reads `batch_cost` times that."""
    engine, pages_decide, floor_bytes, floor_rows = "fake", False, 0, 0

    def __init__(self, rows, batch_cost=1.0, deps=()):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("CREATE TABLE prompts (id integer, project_id text, name text, version integer);"
                              "CREATE TABLE deps (project_id text, parent_id text, child_name text);")
        self.db.executemany("INSERT INTO prompts VALUES (?, ?, ?, ?)", rows)
        self.db.executemany("INSERT INTO deps VALUES (?, ?, ?)", deps)
        self.batch_cost, self.statements = batch_cost, 0

    def rows(self, sql, params=None):
        self.statements += 1
        return [dict(r) for r in self.db.execute(render_params(sql, params))]

    def measure(self, sql, params=None, runs=1):
        got = self.rows(sql, params)
        scanned = self.db.execute("SELECT count(*) FROM prompts").fetchone()[0]
        cost = scanned * (self.batch_cost if " IN (" in sql else 1)
        return Measurement(ok=True, read_rows=int(cost), read_bytes=int(cost) * 100, result_rows=len(got))


def _rows(names=12, versions=3):
    out, i = [], 0
    for n in range(names):
        for v in range(versions):
            i += 1
            out.append((i, "zz9", f"nm{n}", v))
            out.append((1000 + i, "other", f"n{n}", v + 10))       # another project's rows: the fixed filter keeps them out
    return out


def _plans(inv=None, rank=None, settings=None, agent=None):
    inv = inv or _inventory()
    doc = patterns.detect(inv)
    if agent:
        for p in doc["patterns"]:
            p["agent_batch_variants"] = agent
    return doc, L.prepare(doc, rank or _rank(), inv, settings)


SETTINGS = {"items_typical": 6, "heavy_factor": 2, "chunk_size": 5}


def _run(sb, doc, plans, settings=SETTINGS):
    coll = L.Collector(plans, 1, settings)
    coll(sb, [{"name": "prompts", "ok": True}], {}, 1.0, findings={"Q-001", "Q-002"})
    ldoc = L.results_doc(doc, plans, coll.last(), settings, generated_at="2026-11-29T00:00:00+00:00")
    return L.merge(doc, ldoc, settings), ldoc


# ---- which patterns qualify ---------------------------------------------------------------------------------------

def test_only_traced_loops_whose_query_takes_the_item_qualify():
    doc = patterns.detect(_inventory())
    p = doc["patterns"][0]
    assert p["kind"] == "n_plus_one" and L.qualify(p) == (True, None)
    guessed = patterns.detect(_inventory(verified=False))["patterns"][0]
    assert L.qualify(guessed) == (False, "loop_not_traced"), "a guessed hop is never benchmarked by rule"
    untraced = patterns.detect(_inventory(uses=None))["patterns"][0]
    assert L.qualify(untraced) == (False, "loop_not_traced")
    same = patterns.detect(_inventory(uses=False))["patterns"]
    assert all(L.qualify(x) == (False, "same_input_held_back") for x in same if x["kind"] == "same_input")
    assert L.qualify({"kind": "poll", "loops": [{}]}) == (None, None), "not this benchmark's kind"
    merged = L.merge(patterns.detect(_inventory()), None)
    b = merged["patterns"][0]["batch"]
    assert b["qualifies"] and b["outcome"]["reason"] == "bench_not_run" and b["members_qualifying"] == 1


# ---- the key ------------------------------------------------------------------------------------------------------

def test_the_key_is_the_equality_that_takes_the_item():
    inv = _inventory()
    lp = inv["call_sites"][0]["loop_context"][0]
    key, basis = L.find_key(_rank()["candidates"][0], inv["call_sites"][0], lp, DRIVER_PG, "postgres")
    assert key["param"] == "n" and key["column"] == "name" and "passes the loop's item" in basis
    # named like the item's field the call passes
    cand = {"baseline_sql": "SELECT id FROM email_address WHERE lower_email = {e:text} AND is_activated = {a:boolean} LIMIT 1",
            "params": {"e": "x", "a": True}}
    key, basis = L.find_key(cand, {"sql": ""}, {"vars": ["c"], "hop": 1}, None, "postgres", "u := GetEmail(ctx, c.Author.Email)")
    assert key["column"] == "lower_email" and "named like" in basis
    # the only equality left once flags and the driver's own filters are put aside
    key, basis = L.find_key(cand, {"sql": ""}, {"vars": ["x"], "hop": 2}, None, "postgres")
    assert key["column"] == "lower_email" and "only equality" in basis
    two = {"baseline_sql": "SELECT * FROM t WHERE a = {a:text} AND b = {b:text}", "params": {"a": "1", "b": "2"}}
    assert L.find_key(two, {"sql": ""}, {"vars": ["x"], "hop": 2}, None, "postgres")[0] is None
    # the item reaches two filters (name and version, or a filter chosen per item): a composite key is the agent's
    composite = {"sql": 'SELECT * FROM prompts WHERE project_id = «projectId» AND name = «dep.name» AND «dep.type === "v" ? {version: dep.version} : {}»'}
    key, why = L.find_key(_rank()["candidates"][0], composite, lp, None, "postgres")
    assert key is None and "composite" in why


# ---- rules --------------------------------------------------------------------------------------------------------

def _key(sql, param, dialect):
    return next(e for e in L.equalities(sql, dialect) if e["param"] == param)


def test_rules_write_one_batched_statement_with_the_key_kept_for_the_split():
    ch = "SELECT kind, count() AS n FROM events WHERE tenant_id = {tenant:String} GROUP BY kind ORDER BY n DESC LIMIT 3"
    v, _ = L.batched(ch, _key(ch, "tenant", "clickhouse"), "clickhouse")
    assert v["rule"] == "in_list_limit_by" and v["sql"].endswith("LIMIT 3 BY tenant_id") and "GROUP BY kind, tenant_id" in v["sql"]
    assert "tenant_id IN {codecop_items:Array(String)}" in v["sql"] and "tenant_id AS codecop_k" in v["sql"]
    agg = "SELECT count() AS n FROM events FINAL WHERE tenant_id = {tenant:String} AND ts >= {s:DateTime}"
    v, _ = L.batched(agg, _key(agg, "tenant", "clickhouse"), "clickhouse")
    assert v["rule"] == "in_list_group_by" and v["per_item"]["absent"] == "aggregate_over_no_rows" and "1 = 0" in v["empty_sql"]
    assert "FINAL" in v["sql"] and "GROUP BY tenant_id" in v["sql"]
    v, _ = L.batched(MEMBER_PG, _key(MEMBER_PG, "n", "postgres"), "postgres")
    assert v["rule"] == "in_list_row_number" and "PARTITION BY name ORDER BY version DESC" in v["sql"] and "codecop_rn <= 1" in v["sql"]
    assert "name = ANY({codecop_items:text[]})" in v["sql"] and v["per_item"] == {"order_by": "version DESC", "limit": "1", "absent": "no_rows",
                                                                            "split": "codecop_k, codecop_rn"}
    plain = "SELECT id, name FROM users WHERE id = {uid:UInt64}"
    v, _ = L.batched(plain, _key(plain, "uid", "clickhouse"), "clickhouse")
    assert v["rule"] == "in_list" and L.with_items(v["marker_sql"], [3, "4"], "UInt64", "clickhouse").endswith("id IN (3, 4)")
    assert L.with_items(v["marker_sql"], ["a'b"], "String", "clickhouse").endswith("IN ('a\\'b')")
    for sql, why in (("SELECT * FROM t JOIN u ON t.a = u.a WHERE t.k = {k:int}", "joins"),
                     ("WITH x AS (SELECT 1) SELECT * FROM t WHERE k = {k:int}", "CTE"),
                     ("SELECT * FROM t WHERE k = {k:int} ORDER BY a LIMIT 5 OFFSET 10", "OFFSET")):
        got, said = L.batched(sql, _key(sql, "k", "postgres"), "postgres")
        assert got is None and why in said, (sql, said)


# ---- per-item sameness ---------------------------------------------------------------------------------------------

def test_an_item_whose_rows_change_is_caught_and_ties_follow_the_single_statement_rule():
    a, b = {"x": 1}, {"x": 2}
    assert L.compare_item([a, b], [b, a], has_limit=False, has_order=False) == (True, L.bench_mod.ROWS)
    # values in column order: ClickHouse names an unnamed expression by its text, which the rewrite may space differently
    assert L.compare_item([{"f(x,'a')": 1}], [{"f(x, 'a')": 1, "codecop_k": "t"}], has_limit=False, has_order=False)[0] is True
    assert L.compare_item([a], [], has_limit=False, has_order=False, again=lambda: [a])[0] is False
    assert L.compare_item([a], [a, a], has_limit=False, has_order=False, again=lambda: [a])[0] is False, "a duplicated row"
    assert L.compare_item([a], [b], has_limit=True, has_order=False) == (True, L.bench_mod.ROWS_ONLY)
    tie = L.compare_item([a], [b], has_limit=True, has_order=True, full=lambda: ([a, b], [b, a]), again=lambda: [a])
    assert tie == (True, L.bench_mod.TIES)
    assert L.compare_item([a], [b], has_limit=False, has_order=False, again=lambda: [b])[0] is None, "a baseline that disagrees with itself"


# ---- end to end on the stand-in -----------------------------------------------------------------------------------

LOSES = ("SELECT * FROM (SELECT id, name, version, name AS codecop_k, ROW_NUMBER() OVER (PARTITION BY name ORDER BY version DESC) AS codecop_rn "
         "FROM prompts WHERE project_id = {p:text} AND name = ANY({codecop_items:text[]}) AND name <> 'nm1') AS b WHERE codecop_rn <= 1")
ONE_LIMIT = "SELECT id, name, version, name AS codecop_k FROM prompts WHERE project_id = {p:text} AND name = ANY({codecop_items:text[]}) ORDER BY version DESC LIMIT 1"
TWICE = ("SELECT * FROM (SELECT id, name, version, name AS codecop_k, ROW_NUMBER() OVER (PARTITION BY name ORDER BY version DESC) AS codecop_rn "
         "FROM prompts WHERE project_id = {p:text} AND name = ANY({codecop_items:text[]})) AS b, (SELECT 1 UNION ALL SELECT 2) AS d WHERE codecop_rn <= 1")


def test_a_correct_batch_is_fixed_and_wrong_ones_are_rejected_item_by_item():
    agent = [{**L.agent_variant(sql, {"order_by": "version DESC", "limit": "1"}), "site_id": "m1", "change": c}
             for sql, c in ((LOSES, "loses"), (ONE_LIMIT, "limit"), (TWICE, "twice"))]
    doc, plans = _plans(agent=agent)
    plan = plans[0]
    assert plan["key"]["column"] == "name" and [v["rule"] for v in plan["variants"]] == ["in_list_row_number", "agent", "agent", "agent"]
    merged, ldoc = _run(Fake(_rows()), doc, plans)
    res = ldoc["patterns"][0]["members"][0]["result"]
    verdicts = [v["verdict"] for v in res["variants"]]
    assert verdicts == ["same_rows_reads_no_more", "rejected", "rejected", "rejected"], [v["reason"] for v in res["variants"]]
    t = res["runs"]["typical"]
    assert t["items"] == 6 and t["absent"] == 1 and t["repeated"] == 1 and t["present"] == 4 and res["items_basis"] == "setting"
    heavy = res["variants"][0]["heavy"]
    assert heavy["statements_before"] == 12 and heavy["statements_after"] == 3, "12 items -> 11 distinct -> chunks of 5"
    assert heavy["items_reproduced"] == heavy["items_compared"] == 12
    b = merged["patterns"][0]["batch"]
    assert b["outcome"]["state"] == "fixed" and b["outcome"]["reason"] == "batch_verified"
    m = b["members"][0]
    assert m["typical"]["statements_before"] == 6 and m["typical"]["statements_after"] == 1 and m["typical"]["same_rows"] is True
    assert m["typical"]["read_bytes_after"] < m["typical"]["read_bytes_before"]
    assert "batched_query_not_benchmarked" not in merged["patterns"][0]["unknowns"]
    text = patterns_view.handoff(merged, merged["patterns"][0], {"name": "demo"})
    assert "Batched statement (codecop bench, sandbox)" in text and "statements  6 → 1" in text and "Split the result per item" in text
    assert "an item listed twice: the same rows again" in text and "see Batched statement below" in text
    page = patterns_view.html_section(merged)
    assert "6→1" in page and "✓" in page and "Batched statement" in page


def test_fewer_statements_that_read_more_is_a_trade_off_never_a_win():
    doc, plans = _plans()
    merged, _ = _run(Fake(_rows(), batch_cost=40), doc, plans)
    o = merged["patterns"][0]["batch"]["outcome"]
    assert o["state"] == "blocked" and o["reason"] == "batch_reads_more" and o["evidence"]["tradeoff"] is True
    assert "Trade-off" in L.WORDS["batch_reads_more"]
    assert merged["patterns"][0]["batch"]["members"][0]["typical"]["reads_worse"] is True


def test_n_comes_from_the_driver_on_the_sandbox_and_its_values_are_the_items():
    deps = [("zz9", "x", f"nm{i}") for i in range(8)]
    rank = _rank(driver=True)
    rank["candidates"][1]["baseline_sql"] = "SELECT child_name AS name FROM deps WHERE project_id = {p:text} AND parent_id = {parent:text}"
    doc, plans = _plans(rank=rank)
    plans[0]["driver"]["tables"] = ["deps"]
    coll = L.Collector(plans, 1, SETTINGS)
    coll(Fake(_rows(), deps=deps), [{"name": "prompts", "ok": True}, {"name": "deps", "ok": True}], {}, 1.0, findings={"Q-001", "Q-002"})
    r = coll.last()[0]
    assert r["items_basis"] == "driver_on_sandbox" and r["driver"] == {"finding": "Q-002", "rows": 8, "values_used": True}
    assert r["runs"]["typical"]["items"] == 8 and r["runs"]["heavy"]["items"] == 15, "12 names exist: 12 present, 2 absent, 1 twice"


def test_a_member_that_does_not_run_or_has_no_rule_says_why_and_what_next():
    doc, plans = _plans(rank={**_rank(), "candidates": []})
    ldoc = L.results_doc(doc, plans, [])
    m = ldoc["patterns"][0]["members"][0]
    assert m["outcome"]["reason"] == "loop_member_not_runnable" and m["outcome"]["next_step"] == "ask_agent_for_loop_statement"
    join = "SELECT p.id FROM prompts p JOIN deps d ON d.child_name = p.name WHERE p.name = {n:text}"
    doc, plans = _plans(rank=_rank(join))
    assert plans[0]["skip"] == "loop_variants_not_asked" and "joins" in plans[0]["no_rule"]
    ldoc = L.results_doc(doc, plans, [])
    est = L.estimate(ldoc)
    assert est["members"] == 1 and est["cost_low_usd"] == 0.03 and est["cost_high_usd"] == 0.06
    text = L.prompt(ldoc, _rank(join), "postgres", "17")
    assert join in text and "codecop_k" in text and "= ANY({codecop_items:T[]})" in text


def test_production_runs_per_driver_run_are_shown_beside_the_sandbox_n():
    doc, plans = _plans()
    doc["patterns"][0]["measured"] = {"executions_per_driver_run": 1.1}
    ldoc = L.results_doc(doc, plans, [])
    assert ldoc["patterns"][0]["outcome"]["reason"] == "one_item_per_run"
    doc["patterns"][0]["measured"] = {"executions_per_driver_run": 37.0}
    plans = L.prepare(doc, _rank(), _inventory())
    merged, _ = _run(Fake(_rows()), doc, plans)
    m = merged["patterns"][0]["batch"]["members"][0]
    assert m["production_per_driver_run"] == 37.0 and m["items_basis"] == "setting", "n_plus_one: N from the driver or the setting, the log beside it"
    assert "37.0 runs per driver run (query log)" in patterns_view.handoff(merged, merged["patterns"][0])


# ---- words, upload, schema ----------------------------------------------------------------------------------------

def test_people_facing_words_never_say_blocked():
    for w in list(L.WORDS.values()) + list(L.STATE_WORDS.values()) + list(patterns_view.ITEMS_BASIS_TEXT.values()):
        assert "blocked" not in w.lower() and "blocker" not in w.lower()
    doc, plans = _plans()
    for cost in (1.0, 40):
        merged, _ = _run(Fake(_rows(), batch_cost=cost), patterns.detect(_inventory()), L.prepare(patterns.detect(_inventory()), _rank(), _inventory()))
        assert "blocked" not in patterns_view.handoff(merged, merged["patterns"][0]).lower()
        assert "blocked" not in patterns_view.html_section(merged).lower()


def test_the_bundle_carries_counts_and_normalized_text_only():
    doc, plans = _plans()
    merged, _ = _run(Fake(_rows()), doc, plans)
    up = client.patterns_for_upload(merged)
    b = up["patterns"][0]["batch"]
    text = json.dumps(up)
    assert b["members"][0]["typical"]["statements_before"] == 6 and "normalized_sql" in b["members"][0]
    assert "zz9" not in text and "nm0" not in text and "nm1" not in text and "{p:text}" not in text and "codecop-absent" not in text
    assert client.find_forbidden({"patterns": up}) == []
    assert "normalized_sql" not in json.dumps(client.patterns_for_upload(merged, with_text=False))
    named = json.loads(json.dumps(merged))
    named["patterns"][0]["batch"]["members"][0]["sql"] = "SELECT id FROM proddb.prompts WHERE name = ANY({codecop_items:text[]})"
    assert "proddb" not in json.dumps(client.patterns_for_upload(named, databases={"proddb"}))
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    jsonschema.validate(up, {**schema["$defs"]["patterns"], "$defs": schema["$defs"]})


def test_the_batch_section_of_the_handoff_matches_its_golden_text():
    """The words for the batched statement are pinned here (schemas/fixtures/handoff_pattern_batch.*)."""
    fixtures = ROOT / "schemas" / "fixtures"
    d = json.loads((fixtures / "handoff_pattern_batch.json").read_text())
    assert patterns_view.handoff({"window_hours": d["window_hours"]}, d["pattern"], d["repo"]) == (fixtures / "handoff_pattern_batch.txt").read_text()
    # the plain golden text has no batch: it is unchanged
    base = json.loads((fixtures / "handoff_pattern.json").read_text())
    assert "batch" not in base["pattern"]


def test_cli_bench_flags_and_the_dry_run_estimate(tmp_path):
    from typer.testing import CliRunner
    from codecop import cli
    out = tmp_path / ".codecop"
    out.mkdir()
    inv = {**_inventory(), "generated_at": "2026-11-28T00:00:00+00:00", "repo": {"name": "demo", "commit": "abc1234", "branch": "main"},
           "summary": {"sites": 2, "files_scanned": 1}, "tables": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    join = "SELECT p.id FROM prompts p JOIN deps d ON d.child_name = p.name WHERE p.name = {n:text}"
    (out / "rank.json").write_text(json.dumps(_rank(join)))
    got = CliRunner().invoke(cli.app, ["patterns", str(tmp_path), "--out", str(out), "--agent-variants", "--dry-run"])
    assert got.exit_code == 0, got.output
    assert "1 member statements" in got.output and "$0.03 to $0.06" in got.output
    assert join in (out / "loops_variants_prompt.md").read_text()
    data = json.loads((out / "patterns.json").read_text())
    assert data["patterns"][0]["batch"]["qualifies"] is True


def test_the_paid_step_stores_the_agents_statement_by_call_site_for_the_next_bench():
    class Runner:
        def run(self, text, schema, root, model=None, max_budget_usd=None):
            from codecop.agent import AgentResult
            assert "codecop_k" in text
            return AgentResult(output={"members": [{"site_id": "m1", "sql": ONE_LIMIT.replace(" LIMIT 1", ""), "per_item": {"absent": "no_rows"}}]},
                               model="m", cost_usd=0.04)
    join = "SELECT p.id FROM prompts p JOIN deps d ON d.child_name = p.name WHERE p.name = {n:text}"
    doc, plans = _plans(rank=_rank(join))
    ldoc = L.results_doc(doc, plans, [])
    got = L.ask_agent(ldoc, doc, _rank(join), None, Runner(), engine="postgres", version="17")
    assert {k: got[k] for k in ("asked", "with_variants", "cost_usd", "calls")} == {"asked": 1, "with_variants": 1, "cost_usd": 0.04, "calls": 1}
    assert ldoc["agent"]["cost_total_usd"] == 0.04 and ldoc["agent"]["calls"][0]["asks"]["batch"] == 1
    assert L.estimate(ldoc)["members"] == 0, "asked once"
    again = L.with_agent_variants(patterns.detect(_inventory()), ldoc)
    plan = L.prepare(again, _rank(join), _inventory())[0]
    assert [v["rule"] for v in plan["variants"]] == ["agent"] and "IN (codecop_items_marker)" in plan["variants"][0]["marker_sql"]


# ---- the sandbox: a correct batch passes; one that loses an item's rows, cuts the per-item LIMIT wrong or doubles rows fails

def _runtime_or_skip(image):
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(f"{image} is not pulled")


def _profile(rows=20_000):
    return {"tables": [{"name": "prompts", "rows": rows, "rows_basis": "", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique"}, {"name": "project_id", "kind": "key", "distinct": 4},
        {"name": "name", "kind": "key", "distinct": 400}, {"name": "version", "kind": "int", "min": 0, "max": 5},
        {"name": "body", "kind": "text", "avg_len": 200}],
        "fixtures": [{"id": "Q-001", "share": 0.3, "min_rows": 500, "values": [{"column": "project_id", "value": "zz9"}]}]}]}


def _bench(rank, agent, settings):
    from codecop import bench
    inv = _inventory()
    doc = patterns.detect(inv)
    for p in doc["patterns"]:
        p["agent_batch_variants"] = agent
    plans = L.prepare(doc, rank, inv, settings)
    coll = L.Collector(plans, 1, settings)
    bench.run(rank, _profile(), max_rows=20_000, scales=(1.0,), runs=1, realism=(), after_scale=coll)
    ldoc = L.results_doc(doc, plans, coll.last(), settings)
    return ldoc["patterns"][0]["members"][0], L.merge(doc, ldoc, settings)


@pytest.mark.sandbox
def test_loop_benchmark_on_a_real_postgres_sandbox():
    _runtime_or_skip("docker.io/library/postgres:17")
    rank = {**_rank(), "table_definitions": [{"name": "prompts", "source": "code", "create_sql":
            "CREATE TABLE prompts (id bigint PRIMARY KEY, project_id text, name text, version int, body text); "
            "CREATE INDEX prompts_project_name ON prompts (project_id, name, version)"}]}
    agent = [{**L.agent_variant(sql, {"order_by": "version DESC", "limit": "1"}), "site_id": "m1", "change": c}
             for sql, c in ((LOSES.replace("'nm1'", "(SELECT min(name) FROM prompts WHERE project_id = 'zz9')"), "loses"),
                            (ONE_LIMIT, "limit"), (TWICE, "twice"))]
    member, merged = _bench(rank, agent, {"items_typical": 20, "heavy_factor": 5, "chunk_size": 50})
    recs = member["result"]["variants"]
    assert recs[0]["rule"] == "in_list_row_number" and recs[0]["verdict"] in ("same_rows_reads_no_more", "reads_more"), recs[0]["reason"]
    assert recs[0]["typical"]["all_match"] is True and recs[0]["heavy"]["all_match"] is True
    assert [r["verdict"] for r in recs[1:]] == ["rejected"] * 3, [r["reason"] for r in recs[1:]]
    assert recs[0]["typical"]["measurement"]["read_bytes"] % 8192 == 0, "pages decide on PostgreSQL"
    assert member["result"]["runs"]["typical"]["statements"] == 20 and recs[0]["typical"]["statements_after"] == 1


@pytest.mark.sandbox
def test_loop_benchmark_on_a_real_clickhouse_sandbox():
    _runtime_or_skip("docker.io/clickhouse/clickhouse-server:25.8")
    sql = "SELECT id, name, version FROM prompts WHERE project_id = {p:String} AND name = {n:String} ORDER BY version DESC, id LIMIT 2"
    rank = {**_rank(sql), "engine": "clickhouse", "engine_version": "25.8", "table_definitions": [{"name": "prompts", "source": "code", "create_sql":
            "CREATE TABLE prompts (id UInt64, project_id String, name String, version UInt32, body String) ENGINE = MergeTree ORDER BY (project_id, name)"}]}
    inv_sql = sql
    wrong = [
        ("SELECT id, name, version, name AS codecop_k FROM prompts WHERE project_id = {p:String} AND name IN {codecop_items:Array(String)} "
         "AND name != (SELECT min(name) FROM prompts WHERE project_id = 'zz9') ORDER BY version DESC, id LIMIT 2 BY name", "loses"),
        ("SELECT id, name, version, name AS codecop_k FROM prompts WHERE project_id = {p:String} AND name IN {codecop_items:Array(String)} "
         "ORDER BY version DESC, id LIMIT 2", "limit"),
        ("SELECT id, name, version, name AS codecop_k FROM prompts ARRAY JOIN [1, 2] AS dup WHERE project_id = {p:String} "
         "AND name IN {codecop_items:Array(String)} ORDER BY version DESC, id LIMIT 4 BY name", "twice")]
    agent = [{**L.agent_variant(s, {"order_by": "version DESC, id", "limit": "2"}), "site_id": "m1", "change": c} for s, c in wrong]
    member, merged = _bench(rank, agent, {"items_typical": 20, "heavy_factor": 5, "chunk_size": 50})
    recs = member["result"]["variants"]
    assert inv_sql and recs[0]["rule"] == "in_list_limit_by", recs[0]
    assert recs[0]["typical"]["all_match"] is True and recs[0]["heavy"]["all_match"] is True, recs[0]["reason"]
    assert recs[0]["verdict"] == "same_rows_reads_no_more", recs[0]["reason"]
    assert [r["verdict"] for r in recs[1:]] == ["rejected"] * 3, [r["reason"] for r in recs[1:]]
    b = merged["patterns"][0]["batch"]
    assert b["outcome"]["state"] == "fixed" and b["members"][0]["heavy"]["statements_before"] == 100
