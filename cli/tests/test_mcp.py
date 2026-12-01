"""`codecop mcp`: the evidence tools on a recorded (synthetic) stage dir, and a real stdio round trip."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from codecop import agentfacts, mcpserver

SRC = Path(__file__).resolve().parents[1] / "src"


def _write(d: Path, name: str, doc: dict) -> None:
    (d / name).write_text(json.dumps(doc))


def stage_dir(d: Path, pulled: bool = True) -> Path:
    """A small out dir: two call sites on `orders`, one finding with a verified index (sandbox graded off), a loop
    pattern, a table suggestion, the run plan with one item not asked."""
    d.mkdir(parents=True, exist_ok=True)
    _write(d, "inventory.json", {
        "generated_at": "2026-11-28T10:00:00+00:00", "repo": {"name": "shop", "commit": "abc1234def"},
        "tables": [{"name": "public.orders", "columns": [{"name": "id"}, {"name": "customer_id"}, {"name": "created_at"}],
                    "primary_key": "id", "defined_at": ["db/schema.sql:1"]}],
        "call_sites": [
            {"id": "s1", "file": "app/orders.py", "line": 40, "end_line": 44, "symbol": "list_orders", "statement": "select",
             "tables": ["orders"], "writes": [], "sql": "SELECT * FROM orders WHERE customer_id = $1 ORDER BY created_at DESC"},
            {"id": "s2", "file": "app/orders.py", "line": 90, "symbol": "order_lines", "statement": "select", "tables": ["orders"],
             "writes": [], "sql": "SELECT * FROM orders WHERE id = $1",
             "loop_summary": {"kind": "for", "file": "app/orders.py", "line": 88, "query_per_item": True}},
            {"id": "t1", "file": "tests/test_orders.py", "line": 3, "is_test": True, "tables": ["orders"]}]})
    _write(d, "findings.json", {
        "engine": "postgres",
        "findings": [{
            "finding": "Q-001", "id": "s1", "title": "Orders of a customer read the whole table", "status": "verified",
            "site": {"file": "app/orders.py", "line": 40, "symbol": "list_orders"}, "tables": ["orders"],
            "outcome": {"state": "fixed", "reason": "verified"},
            "fidelity": {"grade": "off", "ratios": {"bytes_read": 0.004, "rows_returned": 1.1}},
            "real": ({"share_of_read_bytes": 0.62, "executions": 86400, "read_bytes": 8.6e12, "avg_ms": 41.0, "busy_ms_per_run": 30.0,
                      "window_hours": None} if pulled else None),
            "variants": [
                {"kind": "index", "change": "Index on (customer_id, created_at)", "verdict": "win", "results_match": True,
                 "tradeoffs": ["extra_storage", "slower_inserts"],
                 "insert_cost": {"measured": True, "insert_time_ratio": 1.12, "storage_ratio": 1.04, "within": True},
                 "resources": {"cpu": {"ratio": 0.2}, "memory": {"ratio": 0.5}},
                 "scales": [{"baseline": {"read_rows": 300000, "read_bytes": 384499712, "duration_ms": 45.841},
                             "variant": {"read_rows": 3579, "read_bytes": 27746304, "duration_ms": 0.913}}]},
                {"kind": "rewrite", "change": "Select fewer columns", "verdict": "no_change", "results_match": False,
                 "scales": [{"baseline": {"read_rows": 300000, "read_bytes": 384499712}, "variant": {"read_rows": 300000, "read_bytes": 380000000}}]}],
            "resource_estimate": {"judged": False, "why": "graded_off", "grade": "off"}},
            {"finding": "O-001", "id": "shape-77", "title": "Statement on orders", "status": "unverified", "site": {}, "tables": ["orders"],
             "outcome": {"state": "not_judged", "reason": "variants_not_asked", "next_step": "ask_agent_for_variant"},
             "real": {"share_of_read_bytes": 0.2, "executions": 1000, "read_bytes": 2e12} if pulled else None}]})
    if pulled:
        _write(d, "db_match.json", {"generated_at": "2026-11-28T10:00:00+00:00", "engines": {"postgres": {
            "window_hours": None, "since": "2026-11-21 10:00:00+00",
            "sites": {"s1": {"match": "exact", "executions": 86400 * 7, "read_bytes": 8.6e12, "share_of_read_bytes": 0.62, "avg_ms": 41.0,
                             "resources": {"busy_ms": 30.0 * 86400 * 7}},
                      "s2": {"match": "exact", "executions": 7000, "read_bytes": 1e11, "share_of_read_bytes": 0.01, "avg_ms": 0.4}}}}})
        _write(d, "db_workload.json", {"generated_at": "2026-11-28T10:00:00+00:00", "connections": {}})
        _write(d, "db_catalog.json", {"connections": {"postgres": {"tables": [
            {"name": "orders", "rows": 2_500_000, "bytes_on_disk": 9.1e8, "table_bytes": 7e8, "index_bytes": 2.1e8, "seq_scans": 120,
             "index_scans": 40, "indexes": [{"name": "orders_pkey", "definition": "CREATE UNIQUE INDEX orders_pkey ON public.orders USING btree (id)", "scans": 40}]}]}}})
    _write(d, "advisor.json", {"engines": {"postgres": {"table_suggestions": [
        {"id": "IX-001", "kind": "index", "table": "orders", "source": "rule", "ddl": ["CREATE INDEX ON orders (customer_id, created_at)"],
         "read_gain": {"ratio": 0.072, "statements_measured": 1, "statements_won": 1, "statements_claimed": 0},
         "write_cost": {"measured": True, "insert_time_ratio": 1.12, "storage_ratio": 1.04, "within": True},
         "verdict": {"state": "fixed", "reason": "verified"}}]}}})
    _write(d, "patterns.json", {"patterns": [
        {"id": "P-001", "kind": "query_per_item", "label": "A query per item of a loop", "confidence": "code",
         "loops": [{"file": "app/orders.py", "line": 88, "over": "order_ids"}],
         "members": [{"site_id": "s2", "file": "app/orders.py", "line": 90, "symbol": "order_lines", "tables": ["orders"]}],
         "measured": {"share_of_read_bytes": 0.01, "executions": 7000}, "unknowns": ["batched_query_not_benchmarked"],
         "changes": [{"change": "batch", "touches": "code", "proof": "data_side_verifiable"}]}]})
    _write(d, "agent_plan.json", {"queue": [], "after": {"not_asked_items": [
        {"kind": "statement", "ref": "s2", "label": "order_lines", "file": "app/orders.py", "line": 90, "share": 0.01,
         "est_low_usd": 0.03, "est_high_usd": 0.06}]}})
    return d


def test_priorities_rank_by_measured_load_with_states_and_basis(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out"))
    text = agentfacts.priorities(st, 5)
    first = text.index("app/orders.py:40")
    assert first < text.index("O-001") < text.index("app/orders.py:90"), "ordered by measured share"
    assert "62.0% of all bytes read" in text and "[production]" in text and "cumulative" in text
    assert "Fixed (verified in the sandbox)" in text and "Not judged" in text and "Not examined" in text
    assert "busy time 30 ms a run (upper bound of CPU, includes lock waits; not CPU)" in text
    assert "blocked" not in text.lower(), "never 'blocked': Needs another fix"
    assert "Source: CodeCop out dir out/" in text and "Basis:" in text and text.rstrip().endswith(agentfacts.RULES)
    assert "tests/test_orders.py" not in text, "test call sites are not the application"
    only = agentfacts.priorities(st, 5, "not_judged")
    assert "O-001" in only and "app/orders.py:40" not in only


def test_statement_evidence_ratios_only_and_not_judged_when_fidelity_is_off(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out"))
    for ref in ("app/orders.py:41", "Q-001", "s1", "./app/orders.py:40"):
        text = agentfacts.statement(st, ref)
        assert "## Q-001 app/orders.py:40 list_orders" in text, ref
    assert "bytes read x0.072" in text and "rows read x0.012" in text and "CPU x0.2" in text and "memory x0.5" in text
    assert "same rows: yes" in text and "insert cost: time x1.12, storage x1.04, within the limits" in text
    assert "same rows: no" in text, "the rewrite that changes the rows says so"
    assert "off (not like production)" in text and "NOT judged for production" in text
    assert "Estimate in production: not judged" in text
    # sandbox absolutes never leave: no milliseconds or bytes of the generated data
    assert "45.8" not in text and "0.913" not in text and "384" not in text and "27.7" not in text
    assert "Hand-off:" in text and "size of the gain in production is not judged" in text and "codecop db pull" in text
    site = agentfacts.statement(st, "app/orders.py:90")
    assert "call site s2" in site and "runs inside a loop" in site and "Not examined" in site
    assert "No call site or finding matches" in agentfacts.statement(st, "nowhere.py:1")
    assert "## Q-001 app/orders.py:40" in agentfacts.statement(st, "list_orders"), "a function name finds its statement"


def test_table_facts_readers_and_changes(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out"))
    text = agentfacts.table(st, "public.orders")
    assert "2,500,000 rows" in text and "910 MB on disk" in text and "CREATE UNIQUE INDEX orders_pkey USING btree (id)" in text
    assert "Statements on it in code: 2 (0 write it)" in text and text.index("app/orders.py:40") < text.index("app/orders.py:90")
    assert "IX-001 index" in text and "reads x0.072 of today" in text and "insert time x1.12" in text and "within the limits" in text
    assert "Findings on it: Q-001" in text
    assert "No table 'nope'" in agentfacts.table(st, "nope")


def test_call_patterns_and_not_asked(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out"))
    text = agentfacts.call_patterns(st, "order_lines")
    assert "## P-001" in text and "loop at app/orders.py:88" in text and "Batched form: not benchmarked" in text
    assert agentfacts.call_patterns(st, "app/orders.py").count("## P-001") == 1
    na = agentfacts.not_asked(st)
    assert "1 item(s): 1 statement" in na and "`codecop scan --budget 1`" in na
    assert "O-001 no place in code | variants not asked" in na


def test_without_a_pull_nothing_is_ranked_by_cost(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out", pulled=False))
    text = agentfacts.priorities(st)
    assert text.startswith("No production load in this out dir") and "NOT measured" in text
    assert "[production] no pull in this out dir" in agentfacts.statement(st, "app/orders.py:90")


def test_the_stage_is_reread_when_a_file_changes(tmp_path):
    d = stage_dir(tmp_path / "out")
    st = agentfacts.Stage(d)
    doc = json.loads((d / "findings.json").read_text())
    doc["findings"][0]["outcome"] = {"state": "blocked", "reason": "fix_costs_inserts"}
    (d / "findings.json").write_text(json.dumps(doc))
    os.utime(d / "findings.json", ns=(1, 2))
    assert "Needs another fix" in agentfacts.statement(st, "Q-001")


def test_protocol_handshake_and_errors(tmp_path):
    srv = mcpserver.Server(agentfacts.Stage(stage_dir(tmp_path / "out")))
    init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert init["result"]["protocolVersion"] == "2025-06-18" and init["result"]["capabilities"] == {"tools": {"listChanged": False}}
    newer = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
    assert newer["result"]["protocolVersion"] == mcpserver.PROTOCOL_VERSIONS[-1]
    assert srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert srv.handle({"jsonrpc": "2.0", "id": 3, "method": "server/discover"})["error"]["code"] == -32601, "clients fall back to initialize"
    tools = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"]
    assert [t["name"] for t in tools] == ["priorities", "statement", "table", "call_patterns", "findings", "not_asked"]
    assert all(t["annotations"]["readOnlyHint"] and not t["annotations"]["openWorldHint"] for t in tools)
    bad = srv.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "statement", "arguments": {}}})
    assert bad["result"]["isError"] is True and "`at` is required" in bad["result"]["content"][0]["text"]
    assert srv.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "drop_table"}})["error"]["code"] == -32602


def test_print_config(tmp_path):
    cfg = mcpserver.client_config(tmp_path / "out", None, "/usr/local/bin/codecop")
    assert cfg == {"mcpServers": {"codecop": {"type": "stdio", "command": "/usr/local/bin/codecop", "args": ["mcp", "--out", str(tmp_path / "out")]}}}


def _spawn(out: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    return subprocess.Popen([sys.executable, "-m", "codecop.cli", "mcp", "--out", str(out)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)


def test_a_real_stdio_round_trip(tmp_path):
    out = stage_dir(tmp_path / "out")
    p = _spawn(out)
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "statement", "arguments": {"at": "app/orders.py:40"}}}]
    stdout, stderr = p.communicate("\n".join(json.dumps(m) for m in msgs) + "\n", timeout=60)
    replies = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    assert p.returncode == 0, stderr
    assert [r["id"] for r in replies] == [1, 2, 3], "one reply per request, none for the notification, nothing else on stdout"
    assert replies[0]["result"]["serverInfo"]["name"] == "codecop" and replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert len(replies[1]["result"]["tools"]) == 6
    text = replies[2]["result"]["content"][0]["text"]
    assert replies[2]["result"]["isError"] is False and "## Q-001 app/orders.py:40" in text and "bytes read x0.072" in text


def test_the_official_sdk_client_talks_to_it(tmp_path):
    """When the official MCP SDK is installed (it is not a dependency), its stdio client drives the server."""
    pytest.importorskip("mcp")
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    out = stage_dir(tmp_path / "out")
    params = StdioServerParameters(command=sys.executable, args=["-m", "codecop.cli", "mcp", "--out", str(out)],
                                   env={**os.environ, "PYTHONPATH": str(SRC)})

    async def run():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = [t.name for t in (await s.list_tools()).tools]
                res = await s.call_tool("priorities", {"limit": 2})
                return names, res.content[0].text
    names, text = anyio.run(run)
    assert "priorities" in names and "62.0% of all bytes read" in text
