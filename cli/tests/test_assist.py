"""Agent assist (docs/mcp.md, "Assist"): the ask record, check_query at instant, plan_query, result, the verdict rules,
the real-database guardrail, the MCP tools over a real stdio session; and, with a container, the warm sandbox end to end
(quick with deliberately wrong candidates, idle stop, down) and the guardrail against a local stand-in database."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from codecop import assist, assist_mcp, assist_plan, assist_quick, assist_realdb, assist_sandbox

SRC = Path(__file__).resolve().parents[1] / "src"
SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "ask.schema.json").read_text())

ORDERS = ("CREATE TABLE orders (id bigint PRIMARY KEY, customer_id bigint NOT NULL, status text NOT NULL, total numeric, "
          "created_at timestamptz NOT NULL);\nCREATE INDEX orders_customer ON orders (customer_id);")
PROFILE = [{"name": "orders", "rows": 20000, "columns": [
    {"name": "id", "kind": "unique"},
    {"name": "customer_id", "kind": "key", "distinct": 200},
    {"name": "status", "kind": "categorical", "values": [{"value": "open", "weight": 3}, {"value": "paid", "weight": 7}]},
    {"name": "total", "kind": "int", "min": 1, "max": 1000},
    {"name": "created_at", "kind": "timestamp", "days_back": 90}]}]


def stage(d: Path, rows: int = 20000) -> Path:
    """A small scanned out dir: one table, one finding the scan measured, what the bench loaded."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "inventory.json").write_text(json.dumps({
        "generated_at": "2026-12-01T10:00:00+00:00", "repo": {"name": "shop", "commit": ""},
        "tables": [{"name": "orders", "columns": [{"name": c, "type": t} for c, t in (("id", "bigint"), ("customer_id", "bigint"),
                                                                                      ("status", "text"), ("total", "numeric"),
                                                                                      ("created_at", "timestamptz"))]}],
        "call_sites": [{"id": "s1", "file": "app/orders.py", "line": 40, "symbol": "list_orders", "statement": "select", "tables": ["orders"],
                        "writes": [], "sql": "SELECT id, total FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT 20"}]}))
    (d / "findings.json").write_text(json.dumps({
        "engine": "postgres", "engine_version": "17",
        "data": {"label": "Generated data"},
        "table_definitions": [{"name": "orders", "create_sql": ORDERS}],
        "profile": [{**PROFILE[0], "rows": rows}],
        "sandbox_tables": [{"name": "orders", "ok": True, "rows": rows, "target_rows": rows, "real_rows": rows}],
        "findings": [{"finding": "Q-001", "id": "s1", "kind": "query", "title": "Orders of a customer sorted",
                      "site": {"file": "app/orders.py", "line": 40, "symbol": "list_orders"}, "tables": ["orders"],
                      "baseline_sql": "SELECT id, total FROM orders WHERE customer_id = {customer_id:bigint} ORDER BY created_at DESC LIMIT 20",
                      "params": {"customer_id": "7"}, "causes": [{"code": "full_sort", "column": "created_at", "detail": "no index serves the order"}],
                      "variants": [{"kind": "index", "sql": "SELECT id, total FROM orders WHERE customer_id = {customer_id:bigint} ORDER BY created_at DESC LIMIT 20",
                                    "setup_sql": ["CREATE INDEX codecop_orders_cust_created ON orders (customer_id, created_at DESC)"],
                                    "same_results": True, "change": "Index on (customer_id, created_at DESC)", "verdict": "win"}],
                      "outcome": {"state": "fixed", "reason": "verified"}}]}))
    (d / "bench.json").write_text(json.dumps({
        "engine": "postgres", "engine_version": "17", "max_rows": rows, "runs": 1, "realism": [], "insert_cost": {"insert_rows": 2000, "insert_rounds": 1},
        "scales": [{"fraction": 1.0, "tables": [{"name": "orders", "ok": True, "rows": rows, "target_rows": rows, "real_rows": rows}],
                    "findings": [{"finding": "Q-001", "baseline": {"explain": "Limit\n  -> Index Scan using orders_customer on orders"}}]}]}))
    return d


def valid(rec: dict) -> None:
    """The record has the schema's required fields and enums (a small check: jsonschema is not a dependency)."""
    for k in SCHEMA["required"]:
        assert k in rec, k
    assert re.match(SCHEMA["properties"]["id"]["pattern"], rec["id"])
    assert rec["status"] in SCHEMA["properties"]["status"]["enum"]
    assert rec["kind"] in SCHEMA["properties"]["kind"]["enum"]
    if rec.get("verdict"):
        assert rec["verdict"]["state"] in SCHEMA["properties"]["verdict"]["properties"]["state"]["enum"]
    assert rec["cost"]["is_estimate"] is True
    json.dumps(rec)


# ---- settings, record, verdicts ----------------------------------------------------------------------------------------


def test_verdict_vocabulary_trade_off_is_not_better():
    assert assist.verdict_of({"state": "fixed", "reason": "verified"}, "quick")["state"] == "verified_better"
    for r in ("fix_costs_inserts", "insert_cost_near_limit", "fix_costs_memory"):
        assert assist.verdict_of({"state": "blocked", "reason": r}, "quick")["state"] == "trade_off"
    assert assist.verdict_of({"state": "blocked", "reason": "no_variant_reads_less"}, "quick")["state"] == "needs_another_fix"
    assert assist.verdict_of({"state": "not_judged", "reason": "sameness_not_shown"}, "quick")["state"] == "could_not_be_judged"
    assert assist.verdict_of(None, "quick")["words"] == "Could not be judged"
    # the shared rule (tradeoff.decide) of the scan, the check and verify-one: too small beats a trade-off; inserts the
    # application never makes loosen an index's limit (worth.reweigh_insert, write class quiet), so 1.34x is then within
    from codecop import tradeoff, worth
    ic = {"measured": True, "insert_time_ratio": 1.34, "insert_time_ratio_range": [1.32, 1.36], "storage_ratio": 1.27,
          "thresholds": {"insert_cost_max_time_ratio": 1.5}}
    flat = worth.reweigh_insert(ic, {"class": "ordinary"}, {}, 1.5)
    never = worth.reweigh_insert(ic, worth.write_class("orders", {"call_sites": []}), {}, 1.5)
    for saved_ms, weighed, want in ((0.26, flat, "nothing_to_gain"), (5.0, flat, "trade_off"), (5.0, never, None)):
        got = tradeoff.decide(saved_ms, 1.0, tradeoff.cost_of_insert(weighed, "orders"))
        assert (got or {}).get("state") == want, (saved_ms, weighed, got)
    # an index the scan listed apart (indexadd.mark) is "Index to add" with its price, never "Verified better" (owner, 2026-12-08)
    ix = {"state": "fixed", "reason": "verified", "evidence": {"index_suggestion": {"insert_time_ratio": 1.36},
          "insert_cost": {"measured": True, "insert_time_ratio": 1.36, "thresholds": {"insert_cost_max_time_ratio": 1.5}}}}
    assert assist.verdict_of(ix, "quick")["state"] == "index_to_add"
    assert assist.verdict_of(ix, "quick")["label"] == "Index to add · inserts 1.4× slower"


def test_instant_schema_problems_and_last_scan(tmp_path):
    ctx = assist.Context(stage(tmp_path / "out"))
    bad = assist.instant(ctx, sql="SELECT o.nope FROM orders o WHERE o.customer_id = 1")
    assert bad["verdict"]["reason"] == "column_not_in_table"
    assert assist.instant(ctx, sql="SELECT * FROM carts")["verdict"]["reason"] == "table_not_in_schema"
    assert assist.instant(ctx, sql="SELEC broken")["verdict"]["reason"] == "does_not_parse"
    assert assist.instant(ctx, sql="SELECT 1; SELECT 2")["verdict"]["reason"] == "does_not_parse"
    got = assist.instant(ctx, at="app/orders.py:40")
    assert got["resolved"]["finding"] == "Q-001"
    assert got["last_scan"]["state"] == "verified_better"          # said as the scan's, never as this ask's verdict
    assert got["verdict"]["state"] == "could_not_be_judged"


def test_wrong_candidates_are_never_better():
    """The verdict comes from the product's rule: a candidate that returns other rows, changes results by design, or reads
    less without its sameness shown is never called better (blockers.candidate_outcome over the bench records)."""
    from codecop import blockers
    base = {"ok": True, "read_rows": 20000, "read_bytes": 4_000_000, "result_rows": 20, "result_hash": "a"}
    cand = {"finding": "ask", "baseline_sql": "SELECT 1", "tables": ["orders"], "variants": [
        {"kind": "rewrite", "sql": "x", "same_results": True}, {"kind": "rewrite", "sql": "y", "same_results": False},
        {"kind": "rewrite", "sql": "z", "same_results": True}]}
    record = {"finding": "ask", "baseline": base, "variants": [
        {"index": 0, "kind": "rewrite", "verdict": "rejected", "results_match": False, "compared": "rows, ignoring order",
         "measurement": {**base, "read_rows": 20, "read_bytes": 8192, "result_rows": 19, "result_hash": "b"}},
        {"index": 1, "kind": "rewrite", "verdict": "mixed", "results_match": None, "compared": "not compared: by design",
         "measurement": {**base, "read_rows": 20, "read_bytes": 8192}},
        {"index": 2, "kind": "rewrite", "verdict": "mixed", "results_match": None, "compared": "",
         "measurement": {**base, "read_rows": 20, "read_bytes": 8192}}]}
    o = blockers.candidate_outcome("postgres", cand, record, blockers.variants_from_bench(record, cand["variants"]), [], {"orders": 20000},
                                   {}, blockers.settings_of(None), (131072, 200))
    v = assist.verdict_of(o, "quick")
    assert v["state"] != "verified_better"
    rows = assist_quick.candidate_rows(record, cand, [{"from": "a"}, {"from": "b"}, {"from": "c"}], {}, {})
    assert [r["state"] for r in rows] == ["returns other rows", "changes the results by design", "reads less; same rows not shown"]
    assert all(r["state"] != "verified better" for r in rows)


# ---- plan_query ----------------------------------------------------------------------------------------------------------

def test_plan_query_caller_mode_guides_without_candidates(tmp_path):
    out = stage(tmp_path / "out")
    ctx = assist.Context(out)
    spec = {"from": "orders", "fields": ["id", "total"], "filter": [{"col": "customer_id", "op": "="}],
            "sort": [{"col": "created_at", "dir": "desc"}], "page": {"size": 20}}
    rec = assist_plan.plan(ctx, intent="latest orders of one customer", spec=spec)
    valid(rec)
    assert rec["verdict"]["reason"] == "no_candidate_yet" and rec["cost"]["agent_usd"] == 0
    assert rec["use"]["sql"] == "SELECT id, total FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT 20"
    g = rec["guide"][0]
    assert g["table"] == "orders" and any(c["name"] == "customer_id" for c in g["columns"])
    assert any("served by orders_customer" in a for a in g["access"]) and any(a.startswith("sort created_at desc: no index") for a in g["access"])
    assert "check_query" in rec["next"]
    text = assist_mcp.render_plan(rec)
    assert "NOT measured" in text and "orders_customer" in text


def test_plan_query_with_candidates_measures_against_the_reference(tmp_path):
    out = stage(tmp_path / "out")
    ctx = assist.Context(out)
    spec = {"from": "orders", "fields": ["id"], "filter": [{"col": "customer_id", "op": "="}], "page": {"size": 5}}
    rec = assist_plan.plan(ctx, intent="ids of a customer's orders", spec=spec,
                           candidates=["SELECT id FROM orders WHERE customer_id = $1 ORDER BY id LIMIT 5"], effort="instant")
    valid(rec)
    assert rec["kind"] == "plan" and rec["inputs"]["reference"].startswith("SELECT id FROM orders WHERE customer_id = $1")
    assert rec["inputs"]["writer"] == "caller" and rec["guide"] and rec["status"] == "done"
    assert assist.load(out, rec["id"])["kind"] == "plan"
    assert "[claimed] orders:" in assist_mcp.render_plan(rec)


# ---- result, cancel, list ------------------------------------------------------------------------------------------------

def test_result_fetch_list_and_cancel(tmp_path):
    out = stage(tmp_path / "out")
    sess = assist_mcp.Session(out, None)
    text, data = assist_mcp.call(sess, "check_query", {"sql": "SELECT id FROM orders WHERE customer_id = 3", "effort": "instant"})
    ask_id = data["id"]
    t2, d2 = assist_mcp.call(sess, "result", {"id": ask_id})
    assert d2["id"] == ask_id and ask_id in t2
    t3, d3 = assist_mcp.call(sess, "result", {})
    assert [a["id"] for a in d3["asks"]] == [ask_id]
    # a queued ask (no keeper running): cancelled, never started
    rec = assist.start_record(assist.Context(out), "check", {"sql": "SELECT 1"}, "quick", assist.settings_of(None))
    rec["status"] = "queued"
    assist.save(out, rec)
    _, d4 = assist_mcp.call(sess, "result", {"id": rec["id"], "cancel": True})
    assert d4["status"] == "cancelled" and assist.cancelled(out, rec["id"])
    with pytest.raises(ValueError):
        assist.path_of(out, "../../etc/passwd")


def test_serve_inbox_contract(tmp_path):
    """The runner's inbox file in, the ask record out under the id the server gave; a file that is not an ask set aside."""
    from codecop import assist_serve
    out = stage(tmp_path / "out")
    inbox = out / "assist" / "inbox"
    inbox.mkdir(parents=True)
    (inbox / "a.json").write_text(json.dumps({"id": "ask_0123456789ab", "kind": "check", "inputs": {"at": "Q-001", "effort": "quick"}}))
    (inbox / "b.json").write_text(json.dumps({"kind": "check"}))
    ctx, s = assist.Context(out), assist_serve.settings()
    assert [assist_serve.take(out, p, ctx, s) for p in sorted(inbox.glob("*.json"))] == ["ask_0123456789ab", None]
    rec = assist.load(out, "ask_0123456789ab")
    valid(rec)
    assert rec["status"] == "queued" and (out / "assist" / "queue" / "ask_0123456789ab").exists()
    assert not (inbox / "a.json").exists() and (inbox / "bad" / "b.json").exists()


def test_sandbox_status_without_a_keeper(tmp_path):
    out = stage(tmp_path / "out")
    assert assist_sandbox.status(out)["state"] == "none"
    # a keeper that is gone: said as stopped, not left as warm
    assist_sandbox.write_state(out, {"state": "warm", "pid": 2 ** 22 + 12345, "runtime": "", "container": ""})
    assert assist_sandbox.status(out)["state"] == "stopped"
    text = assist_mcp.render_sandbox({**assist_sandbox.status(out), **assist_mcp.allowed(assist.settings_of(None), assist_mcp.Session(out, None))})
    assert "real database: off" in text


def test_table_facts_extended(tmp_path):
    out = stage(tmp_path / "out")
    (out / "assist").mkdir(exist_ok=True)
    (out / "assist" / "column_stats.json").write_text(json.dumps({"orders": {"rows": 20000, "columns": [
        {"name": "customer_id", "null_frac": 0.0, "n_distinct": 200, "avg_width": 8, "correlation": 0.01}]}}))
    sess = assist_mcp.Session(out, None)
    lines = assist_mcp.table_extra(sess.context(), "orders", 1000)
    text = "\n".join(lines)
    assert "[generated sandbox" in text and "customer_id: 200 distinct" in text
    assert "orders_customer: used by 1 measured statement(s) (Q-001)" in text
    assert "orders_pkey" in text          # an index no measured statement used is named too
    small = "\n".join(assist_mcp.table_extra(sess.context(), "orders", 10 ** 9))
    assert "not given" in small


# ---- the real-database guardrail --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT id FROM orders WHERE customer_id = 1",
    "WITH x AS (SELECT id FROM orders) SELECT count(*) FROM x",
    "SELECT date_trunc('day', created_at), count(*) FROM orders GROUP BY 1",
    "EXPLAIN SELECT id FROM orders",
    "SELECT id FROM orders WHERE customer_id = $1",
    "SELECT a FROM t UNION SELECT b FROM u",
])
def test_guard_allows_reads(sql):
    g = assist_realdb.guard(sql)
    assert g["sql"].upper().startswith(("SELECT", "WITH"))


# ---- MCP: a real stdio session --------------------------------------------------------------------------------------------


def test_cli_check_instant(tmp_path):
    from typer.testing import CliRunner
    from codecop.cli import app
    out = stage(tmp_path / "out")
    got = CliRunner().invoke(app, ["check", "SELECT id FROM orders WHERE customer_id = 1", "--out", str(out), "--effort", "instant", "--json"])
    assert got.exit_code == 0, got.output
    rec = json.loads(got.output)
    valid(rec)
    got = CliRunner().invoke(app, ["asks", "--out", str(out)])
    assert rec["id"] in got.output


# ---- with a container ---------------------------------------------------------------------------------------------------------

def _runtime() -> str | None:
    from codecop.engines.base import find_runtime
    try:
        return find_runtime()
    except Exception:       # noqa: BLE001
        return None


