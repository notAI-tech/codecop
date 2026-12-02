"""Small inventory, rank and bench documents for the tests that need a scan's stage files."""


def site(sid: str, **kw) -> dict:
    base = dict(id=sid, file=f"app/{sid}.py", line=10, symbol="f", sink="client.query", resolution="literal", engine="clickhouse",
                statement="select", sql=f"SELECT a FROM logs WHERE id = '{sid}'", tables=["logs"], flags=[], sql_hash=f"h-{sid}",
                is_test=False, known_sink=True, kind="call", role="app", parse_ok=True, origins=[], origin_count=0)
    return {**base, **kw}


def origin(kind: str, name: str, line: int = 1) -> dict:
    return {"kind": kind, "name": name, "file": "app/routes.py", "line": line, "hops": 1}


def make_inventory() -> dict:
    get, post, job, cli_ep = origin("http", "GET /logs"), origin("http", "POST /logs", 2), origin("job", "nightly", 3), origin("cli", "tool", 4)
    sites = [
        site("a1", origins=[get], origin_count=1),                                           # shortlisted, candidate, verified
        site("a2", sql_hash="h-a1", origins=[post], origin_count=1),                          # the same SQL as a1: examined with it
        site("b1", origins=[job], origin_count=7, role="job"),                                # shortlisted, rejected by the agent
        site("c1", origins=[get], origin_count=1),                                           # shortlisted, candidate, baseline failed
        site("d1"),                                                                           # eligible, below the cut-off, no entry point
        site("e1", role="script", origins=[cli_ep], origin_count=1),                          # eligible, but a script
        site("f1", is_test=True, role="test"),
        site("g1", engine="postgres", tables=["users"]),
        site("g2", engine="", parse_ok=False),
        site("h1", statement="insert", sql="INSERT INTO logs VALUES (1)"),
        site("h2", statement="ddl", sql="CREATE TABLE x (a Int8) ENGINE = Memory", tables=["x"]),
        site("i1", resolution="unresolved", sql=None, parse_ok=False, statement="unknown", tables=[]),
        site("i2", resolution="parameter", sql=None, parse_ok=False, statement="unknown", tables=[], engine=""),
        site("j1", tables=["system.tables"]),
        site("k1", tables=["«name»"]),
        site("m1", engine="postgres", role="migration", statement="ddl", tables=["users"], kind="sql_file"),
    ]
    return {
        "repo": {"name": "demo", "root": "/Users/me/demo"}, "generated_at": "2026-11-27T10:00:00+00:00",
        "summary": {"files_scanned": 50, "sites": len(sites)},
        "tables": [{"name": "db.logs", "engine": "MergeTree"}, {"name": "unused", "engine": "MergeTree"}, {"name": "?app/x.py:3", "engine": ""}],
        "entry_points": [{**get, "symbol": "", "sites": 2}, {**post, "symbol": "", "sites": 1}, {**job, "symbol": "", "sites": 1},
                         {**cli_ep, "symbol": "", "sites": 1}, {"kind": "main", "name": "main", "file": "m.py", "line": 1, "symbol": "", "sites": 0},
                         {"kind": "test", "name": "t", "file": "t.py", "line": 1, "symbol": "", "sites": 3}],
        "call_sites": sites,
    }


def candidate(label: str, sid: str) -> dict:
    return {"finding": label, "id": sid, "title": "t", "severity": "high", "confidence": "high", "tables": ["logs"], "params": {},
            "baseline_sql": "SELECT a FROM logs", "original_sql": "SELECT a FROM logs", "site": {"file": f"app/{sid}.py", "line": 10, "symbol": "f"},
            "variants": [{"kind": "rewrite", "sql": "SELECT a FROM logs LIMIT 1"}]}


def make_rank() -> dict:
    return {"engine": "clickhouse", "engine_version": "25.8", "generated_at": "2026-11-27T10:05:00+00:00", "select_sites": 7,
            "agent": {"runner": "claude", "model": "opus", "cost_usd": 1.5},
            "shortlist": [{"id": i, "file": f"app/{i}.py", "line": 10, "score": 1, "flags": []} for i in ("a1", "b1", "c1")],
            "candidates": [candidate("Q-001", "a1"), candidate("Q-002", "c1")], "table_definitions": [],
            "rejected": [{"id": "b1", "code": "cached", "detail": "5 min cache"}]}


def measurement(ok: bool = True, **kw) -> dict:
    return {"ok": ok, "error": "" if ok else "Unknown table", "read_rows": 1000, "read_bytes": 8000, "result_rows": 5, "duration_ms": 3.0, **kw}


def make_bench() -> dict:
    win = {"index": 0, "kind": "rewrite", "verdict": "win", "reason": "reads 10% of the rows", "storage_delta_bytes": 0,
           "measurement": measurement(read_rows=100)}
    return {"evidence_tier": "profile-based synthetic", "generated_at": "2026-11-27T10:09:00+00:00", "scales": [
        {"fraction": 1.0, "tables": [{"name": "logs", "rows": 1000}], "findings": [
            {"finding": "Q-001", "baseline": measurement(), "variants": [win]},
            {"finding": "Q-002", "baseline": measurement(False), "variants": []}]}]}


