"""The loop benchmark (loopbench.py): an N+1 or per-item query run once per item against one batched statement.

Most tests run on a small SQLite stand-in for the sandbox (the rule's PostgreSQL text runs there as it is). Tests marked
`sandbox` start a real ClickHouse or PostgreSQL container from an image that is already pulled and are skipped when there
is no runtime or no image."""

import sqlite3
import subprocess
from pathlib import Path

import pytest

from codecop import loopbench as L, patterns, patterns_view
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


# ---- per-item sameness ---------------------------------------------------------------------------------------------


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


# ---- words, upload, schema ----------------------------------------------------------------------------------------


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


