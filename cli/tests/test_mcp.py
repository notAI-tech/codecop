"""`codecop mcp`: the evidence tools on a recorded (synthetic) stage dir, and a real stdio round trip."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from codecop import agentfacts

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


def test_call_patterns_and_not_asked(tmp_path):
    st = agentfacts.Stage(stage_dir(tmp_path / "out"))
    text = agentfacts.call_patterns(st, "order_lines")
    assert "## P-001" in text and "loop at app/orders.py:88" in text and "Batched form: not benchmarked" in text
    assert agentfacts.call_patterns(st, "app/orders.py").count("## P-001") == 1
    na = agentfacts.not_asked(st)
    assert "1 item(s): 1 statement" in na and "`codecop scan --budget 1`" in na
    assert "O-001 no place in code | variants not asked" in na


def _spawn(out: Path, *more: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    # --no-remote: a signed-in machine would reach the server for the hosted forms of the tools
    return subprocess.Popen([sys.executable, "-m", "codecop.cli", "mcp", *more, "--out", str(out), "--no-remote"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)


TEN = ["what_to_prove", "prove", "check_query", "request_review", "context", "inbox", "answer", "note", "report", "scan"]
LOCAL_NAMES = TEN + ["create_pr", "update_pr"]
# one call of each of the ten against a saved out dir, and what its answer must hold
CALLS = [
    ("what_to_prove", {}, None), ("prove", {"item": "S1"}, None),
    ("check_query", {"sql": "SELECT id FROM orders WHERE customer_id = $1", "effort": "instant"}, None),
    ("request_review", {"pr_number": 1}, "runs on the CodeCop server"),
    ("context", {"at": "app/orders.py:40"}, "bytes read x0.072"),
    ("context", {"files": ["app/orders.py"], "tables": ["orders"]}, "Looked at: 1 path(s), 1 table(s)"),
    ("context", {}, "62.0% of all bytes read"),
    ("inbox", {}, "# Checks"), ("answer", {"id": "R-404", "yes": True}, None),
    ("note", {"text": "Orders are read in pages of 500.", "title": "Order pages", "about": "file:app/orders.py", "kind": "decision"}, "[claimed]"),
    ("report", {"kind": "question", "title": "t", "body": "b"}, "runs on the CodeCop server"),
    ("scan", {}, "`codecop scan --budget 1`"),
    ("statement", {"at": "app/orders.py:40"}, "## Q-001 app/orders.py:40"),      # an older name: callable, not listed
]


def test_a_real_stdio_round_trip(tmp_path):
    out = stage_dir(tmp_path / "out")
    p = _spawn(out, "--extended")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    msgs += [{"jsonrpc": "2.0", "id": 3 + i, "method": "tools/call", "params": {"name": name, "arguments": args}}
             for i, (name, args, _) in enumerate(CALLS)]
    stdout, stderr = p.communicate("\n".join(json.dumps(m) for m in msgs) + "\n", timeout=120)
    replies = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    assert p.returncode == 0, stderr
    assert [r["id"] for r in replies] == list(range(1, 3 + len(CALLS))), "one reply per request, none for the notification, nothing else on stdout"
    assert replies[0]["result"]["serverInfo"]["name"] == "codecop" and replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert [t["name"] for t in replies[1]["result"]["tools"]] == LOCAL_NAMES
    for (name, args, want), reply in zip(CALLS, replies[2:]):
        text = reply["result"]["content"][0]["text"]
        assert want is None or want in text, (name, args, text)
        if name in TEN:
            assert text.splitlines()[-1].startswith("Inbox: "), (name, text)
    said = {name: r["result"] for (name, args, _), r in zip(CALLS, replies[2:]) if name in ("context", "note", "scan", "inbox", "statement")}
    assert not any(v["isError"] for v in said.values()), said


def test_only_current_tools_are_listed(tmp_path):
    out = stage_dir(tmp_path / "out")
    (tmp_path / "repo").mkdir()
    p = _spawn(out, str(tmp_path / "repo"))
    stdout, stderr = p.communicate(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n", timeout=60)
    names = [t["name"] for t in json.loads(stdout.splitlines()[0])["result"]["tools"]]
    assert names == ["context", "review", "preview_pr", "create_pr", "update_pr"]


class _Remote:
    """A signed-in server that offers the ten: records what is forwarded to it."""
    message = ""

    def __init__(self):
        self.calls = []

    def state(self):
        return "ok"

    def tools(self):
        return [{"name": n, "inputSchema": {"type": "object", "properties": {"org": {"type": "string"}, "project": {"type": "string"},
                                                                              "confirm": {"type": "boolean"}, "budget_usd": {"type": "number"}}}}
                for n in TEN]

    def call(self, name, args, agent):
        self.calls.append((name, args))
        return {"content": [{"type": "text", "text": f"server {name}\nInbox: 2 waiting. Read with `inbox`."}], "isError": False}


# tool, arguments -> where it runs when signed in with a local scan: only its arguments ever leave the laptop
ROUTES = [
    ("context", {"files": ["app/orders.py"]}, "local"), ("context", {"files": ["a.py"], "where": "hosted"}, "hosted"),
    ("context", {"files": ["a.py"], "project": "shop"}, "hosted"),      # an argument only the server's form takes
    ("scan", {}, "local"), ("scan", {"confirm": True, "budget_usd": 5}, "hosted"),      # money is never spent locally from here
    ("request_review", {"pr_number": 3}, "hosted"), ("report", {}, "hosted"),
    ("answer", {"id": "R-404", "yes": True}, "hosted"),                 # not a check of the local scan
    ("check_query", {"id": "ask_0123456789ab"}, "local"), ("what_to_prove", {}, "local"), ("prove", {"item": "S1"}, "local"),
    ("inbox", {}, "both"),
]


def test_where_each_tool_runs_when_signed_in(tmp_path):
    from codecop import mcpserver
    for name, args, want in ROUTES:
        remote = _Remote()
        srv = mcpserver.Server(agentfacts.Stage(stage_dir(tmp_path / name / "out")), remote, extended=True)
        res = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
        sent = [c for c in remote.calls if c[0] == name]
        assert bool(sent) == (want in ("hosted", "both")), (name, args, res)
        assert all("where" not in a for _, a in sent)
        last = res["content"][0]["text"].splitlines()[-1]
        assert last.startswith("Inbox: ") and (want != "both" or "server inbox" in res["content"][0]["text"]), (name, res)
    listed = {t["name"]: t["inputSchema"]["properties"] for t in mcpserver.Server(agentfacts.Stage(stage_dir(tmp_path / "l")), _Remote(), extended=True).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert list(listed) == LOCAL_NAMES and "where" in listed["scan"] and "confirm" in listed["scan"] and "where" not in listed["report"]
    assert "where" in listed["prove"] and "item" in listed["prove"], "the proof tools also take the server's arguments: a pushed change is the server's"


def test_a_note_with_a_local_scan_reaches_the_console_at_once(tmp_path):
    """With a local scan, `note` writes the scan's store (what_to_prove reads it) and, connected, goes to the console in the
    same call, not at the next sync; `where: local` or --no-remote keeps it here; a refusal by the console is one line."""
    from codecop import mcpserver

    def stage(name):
        st = agentfacts.Stage(stage_dir(tmp_path / name / "out"))
        st.learn_root = tmp_path / name / "repo"
        st.learn_root.mkdir()
        return st
    args = {"text": "Orders are read in pages of 500.", "title": "Order pages", "about": "file:app/orders.py", "kind": "decision"}
    remote = _Remote()
    srv = mcpserver.Server(stage("a"), remote, extended=True)
    res = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": dict(args)}})["result"]
    assert not res["isError"] and "Also on the console." in res["content"][0]["text"], res
    assert remote.calls == [("note", args)]
    assert any(e.get("title") == "Order pages" for e in srv.stage.learnings.entries()), "the local write stays"
    remote = _Remote()
    srv = mcpserver.Server(stage("b"), remote, extended=True)
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": {**args, "where": "local"}}})
    assert remote.calls == []
    srv = mcpserver.Server(stage("c"), None, extended=True)
    res = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": dict(args)}})["result"]
    assert not res["isError"] and "console" not in res["content"][0]["text"]

    class Refusing(_Remote):
        def call(self, name, args, agent):
            return {"content": [{"type": "text", "text": "Pass `project`: no project matches."}], "isError": True}
    srv = mcpserver.Server(stage("d"), Refusing(), extended=True)
    res = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": dict(args)}})["result"]
    assert "Kept on this machine only; the console said: Pass `project`: no project matches." in res["content"][0]["text"]


def test_the_official_sdk_client_talks_to_it(tmp_path):
    """When the official MCP SDK is installed (it is not a dependency), its stdio client drives the server."""
    pytest.importorskip("mcp")
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    out = stage_dir(tmp_path / "out")
    params = StdioServerParameters(command=sys.executable, args=["-m", "codecop.cli", "mcp", "--extended", "--out", str(out)],
                                   env={**os.environ, "PYTHONPATH": str(SRC)})

    async def run():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = [t.name for t in (await s.list_tools()).tools]
                res = await s.call_tool("context", {"limit": 2})
                return names, res.content[0].text
    names, text = anyio.run(run)
    assert "context" in names and "62.0% of all bytes read" in text


def test_no_scan_local_tools_offer_the_local_next_step(tmp_path, monkeypatch):
    from codecop import mcpserver
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    server = mcpserver.Server(None, root=tmp_path, extended=True)
    for tool, args in [("context", {"where": "local"}), ("inbox", {"where": "local"}),
                       ("scan", {}), ("check_query", {"sql": "SELECT 1"}), ("answer", {"id": "R-1"})]:
        res = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": args}})["result"]
        assert res["isError"] == (tool not in ("context", "inbox"))
        text = res["content"][0]["text"]
        assert "codecop login" not in text and "no-remote" not in text
        assert "codecop scan" in text or "what_to_prove" in text
        if tool in ("context", "check_query"):
            assert "Skip check_query" in text and "what_to_prove" in text


def test_connected_capabilities_are_merged_once():
    from codecop import mcpschema, mcpserver

    class Remote(_Remote):
        def tools(self):
            self.calls.append("tools")
            return [
                {"name": "scan", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
                {"name": "context", "annotations": {"readOnlyHint": True}},
                {"name": "note", "annotations": {"readOnlyHint": True}},
            ]

    def hints(remote):
        return {t["name"]: t["annotations"] for t in mcpschema.listing(mcpserver.Server(None, remote, extended=True))}

    local = hints(None)
    assert local["scan"]["readOnlyHint"] and local["scan"]["idempotentHint"]
    remote = Remote()
    connected = hints(remote)
    assert remote.calls == ["tools"]
    assert not connected["scan"]["readOnlyHint"] and not connected["scan"]["idempotentHint"]
    assert connected["scan"]["destructiveHint"] and connected["context"]["readOnlyHint"]
    assert not connected["note"]["readOnlyHint"]


@pytest.mark.parametrize("client", ["codex_cli_rs", "codex-mcp-client"])
def test_codex_client_default_is_local_to_one_request(monkeypatch, client):
    from codecop import agent, mcptools, mcpserver

    for key in ("CODECOP_AGENT", "CODECOP_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agent, "CONFIG", {"provider": "", "model": ""})
    monkeypatch.setattr(mcptools, "call", lambda *_: {"chosen": agent.agent_name()})
    server = mcpserver.Server(None, extended=True)
    server.handle(dict(jsonrpc="2.0", id=1, method="initialize", params={"clientInfo": {"name": client}}))
    call = dict(jsonrpc="2.0", id=2, method="tools/call", params={"name": "what_to_prove"})
    assert server.handle(call)["result"]["chosen"] == "codex"
    assert agent.agent_name() == "claude"
    agent.CONFIG["provider"] = "bedrock"
    assert server.handle(call)["result"]["chosen"] == "bedrock"
    monkeypatch.setenv("CODECOP_AGENT", "claude")
    assert server.handle(call)["result"]["chosen"] == "claude"


def test_empty_proof_list_warns_about_unavailable_query_checks(tmp_path, monkeypatch):
    from codecop import mcpserver, mcptools
    server = mcpserver.Server(None, root=tmp_path, extended=True)
    doc = {"checks": [], "questions": {"rows": []}}
    monkeypatch.setattr(mcptools.prooflist, "what_to_prove", lambda *args, **kwargs: doc)
    monkeypatch.setattr(mcptools, "_logic_hint", lambda *_: "")
    text, result = mcptools.what_to_prove(server, {})
    assert "Skip check_query" in text and result is doc
    server.remote = _Remote()
    text, _ = mcptools.what_to_prove(server, {})
    assert "Skip check_query" not in text
