"""The coverage funnel: counted from the stage files, the same way every time."""

import json

from typer.testing import CliRunner

from codecop import cli, client, coverage, report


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


def test_funnel_counts_and_breakdowns_add_up():
    inv = make_inventory()
    data = report.build_findings(make_rank(), None, make_bench(), inv)
    cov = data["coverage"]
    assert cov == coverage.compute(inv, make_rank(), make_bench(), {f["id"]: f["status"] for f in data["findings"]}), "deterministic"
    assert cov["files"] == {"scanned": 50, "with_sql": 16}

    s = cov["sites"]
    assert {k: s[k] for k in coverage.FUNNEL} == {"found": 16, "non_test": 15, "resolved": 13, "parsed": 12, "engine_known": 13,
                                                  "understood": 12, "with_entry_point": 5}
    for breakdown in ("by_engine", "by_entry_kind"):
        for step in coverage.FUNNEL:
            assert sum(row[step] for row in s[breakdown].values()) == s[step], (breakdown, step)
    assert s["by_engine"]["postgres"]["found"] == 2 and s["by_engine"]["unknown"]["engine_known"] == 0
    assert s["by_entry_kind"]["http"]["found"] == 3 and s["by_entry_kind"]["test"] == {**dict.fromkeys(coverage.FUNNEL, 0), "found": 1}
    assert s["by_entry_kind"]["none"]["with_entry_point"] == 0

    t = cov["tables"]
    assert (t["defined"], t["defined_with_unresolved_name"], t["referenced"], t["referenced_defined"], t["referenced_undefined"]) == (2, 1, 3, 1, 2)
    assert (t["defined_unreferenced"], t["unresolved_names"], t["sites_with_unresolved_name"]) == (1, 1, 1)
    assert t["by_engine"]["postgres"] == {"referenced": 1, "referenced_undefined": 1}

    r = cov["ranked"]
    assert (r["engine"], r["depth"], r["select_sites"], r["select_sites_at_rank"], r["distinct_sql"]) == ("clickhouse", "top", 7, 7, 6)
    assert (r["planned"], r["examined"], r["examined_sites"]) == (3, 3, 4)
    assert (r["candidates"], r["rejected_by_agent"], r["rejected_reasons"], r["no_outcome"]) == (2, 1, {"cached": 1}, 0)
    assert (r["benchmarked"], r["verified"], r["unverified"], r["rejected"], r["failed"]) == (1, 1, 0, 0, 1)
    assert r["candidates"] == r["verified"] + r["unverified"] + r["rejected"] + r["failed"]
    assert r["examined"] == r["candidates"] + r["rejected_by_agent"] + r["no_outcome"]
    assert r["variants"] == {"proposed": 2, "measured": 1, "by_verdict": {"win": 1}}
    assert r["by_entry_kind"]["http"] == {"select_sites": 3, "examined_sites": 3, "candidates": 2, "benchmarked": 1, "verified": 1}
    assert sum(row["select_sites"] for row in r["by_entry_kind"].values()) == r["select_sites"]

    # Every site is either examined or has exactly one reason.
    assert cov["examined_sites"] + sum(x["sites"] for x in cov["not_examined"]) == s["found"]
    assert {x["reason"]: x["sites"] for x in cov["not_examined"]} == {
        "test": 1, "script_or_migration": 2, "no_sql_text": 2, "engine_unknown": 1, "other_engine": 1, "write": 1,
        "not_a_read": 1, "no_table": 1, "below_cutoff": 2}
    assert next(x for x in cov["not_examined"] if x["reason"] == "other_engine")["by_engine"] == {"postgres": 1}
    assert [x["reason"] for x in cov["not_examined"]] == [x for x in coverage.REASONS if x in {y["reason"] for y in cov["not_examined"]}]

    e = cov["entry_points"]
    assert (e["total"], e["reaching_sql"], e["test_entry_points"]) == (5, 4, 1)
    # GET /logs reaches a1 (verified) and c1; POST /logs reaches a2, the same SQL as a1; the job reaches the rejected b1.
    assert (e["reaching_examined"], e["reaching_candidate"], e["reaching_benchmarked"], e["reaching_verified"]) == (3, 2, 2, 2)
    assert e["by_kind"]["http"] == {"total": 2, "reaching_sql": 2, "reaching_examined": 2, "reaching_candidate": 2,
                                    "reaching_benchmarked": 2, "reaching_verified": 2}
    assert e["by_kind"]["job"]["reaching_examined"] == 1 and e["by_kind"]["job"]["reaching_candidate"] == 0
    assert e["by_kind"]["main"] == {"total": 1, **dict.fromkeys(("reaching_sql", "reaching_examined", "reaching_candidate",
                                                                "reaching_benchmarked", "reaching_verified"), 0)}
    assert set(e["by_kind"]) == set(coverage.ENTRY_KINDS)
    assert e["sites_with_more_origins"] == 1, "b1 has 7 entry points and the inventory keeps 1: later counts are lower bounds"
    assert len(json.dumps(cov)) < 10_000 and "/Users/me" not in json.dumps(cov)


def test_coverage_without_later_stages_and_for_old_files():
    inv = make_inventory()
    alone = coverage.from_stages(inv, None, None, None)
    assert alone["ranked"] is None and alone["not_examined"] == [] and alone["examined_sites"] == 0
    assert alone["sites"]["found"] == 16 and alone["entry_points"]["reaching_examined"] == 0 and alone["stages"]["rank"] is False

    # Rank only: candidates exist, nothing was benchmarked or verified.
    ranked = coverage.from_stages(inv, make_rank(), None, None)["ranked"]
    assert (ranked["candidates"], ranked["benchmarked"], ranked["verified"], ranked["unverified"]) == (2, 0, 0, 2)

    # An inventory from before origins, roles and parse_ok existed still counts.
    old = {"summary": {"files_scanned": 3}, "tables": [], "call_sites": [
        {"id": "x", "file": "a.py", "line": 1, "engine": "clickhouse", "statement": "select", "sql": "SELECT 1 FROM t", "tables": ["t"],
         "is_test": False, "resolution": "literal", "sql_hash": "h", "flags": [], "known_sink": True, "kind": "call"}]}
    cov = coverage.compute(old, {"engine": "clickhouse", "shortlist": [], "candidates": [], "rejected": []})
    assert cov["sites"]["found"] == 1 and cov["not_examined"] == [{"reason": "below_cutoff", "sites": 1, "by_engine": {"clickhouse": 1}}]


def test_depth_and_unfinished_batches_change_the_reasons():
    inv = make_inventory()
    rank = {**make_rank(), "depth": "paths",
            "batches": [{"index": 0, "status": "done", "reason": ""}, {"index": 1, "status": "failed", "reason": "agent_error"}],
            "shortlist": [{"id": "a1", "batch": 0}, {"id": "b1", "batch": 0}, {"id": "c1", "batch": 1}],
            "candidates": [candidate("Q-001", "a1")]}
    cov = coverage.compute(inv, rank, None, {"a1": "unverified"})
    r = cov["ranked"]
    assert (r["planned"], r["examined"], r["batches"]) == (3, 2, {"total": 2, "done": 1, "failed": 1, "skipped": 0})
    reasons = {x["reason"]: x["sites"] for x in cov["not_examined"]}
    assert reasons["agent_failed"] == 1 and reasons["not_request_path"] == 2 and "below_cutoff" not in reasons
    assert cov["examined_sites"] + sum(reasons.values()) == cov["sites"]["found"]


def test_coverage_is_in_findings_the_bundle_and_the_command(tmp_path):
    inv = make_inventory()
    for name, data in (("inventory", inv), ("rank", make_rank()), ("bench", make_bench())):
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    # A findings.json written before coverage existed: the bundle counts it again from the stage files.
    old = report.build_findings(make_rank(), None, make_bench(), inv)
    expected = old.pop("coverage")
    (tmp_path / "findings.json").write_text(json.dumps(old))
    bundle, _ = client.build_bundle(tmp_path)
    repo_cov = bundle["coverage"].pop("repository")
    assert bundle["coverage"] == expected and bundle["status"] == "completed"
    assert repo_cov["scope"] == "repository" and "site_rows" not in repo_cov
    assert "/Users/me" not in json.dumps(bundle)

    result = CliRunner().invoke(cli.app, ["report", str(tmp_path), "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    stored = json.loads((tmp_path / "findings.json").read_text())["coverage"]
    assert stored.pop("repository")["judged_share"] == repo_cov["judged_share"]
    assert stored == expected, "`codecop report` recomputes it for an old run"
    assert "Repository coverage" in (tmp_path / "report.html").read_text()

    # the command's number is the repository coverage of the query and write sites (coverage.repository); the discovery funnel is --detail
    as_json = CliRunner().invoke(cli.app, ["coverage", str(tmp_path), "--out", str(tmp_path), "--format", "json"])
    assert as_json.exit_code == 0
    doc = json.loads(as_json.output)
    assert doc["scope"] == "repository" and doc["judged_share"] == coverage.from_out_dir(tmp_path)["judged_share"]
    table = CliRunner().invoke(cli.app, ["coverage", str(tmp_path), "--out", str(tmp_path), "--detail"])
    assert table.exit_code == 0, table.output
    for text in ("query and write sites", "16 call sites", "engine clickhouse", "from http", "below_cutoff", "other_engine", "postgres 1",
                 "lower bounds"):
        assert text in table.output, text

    (tmp_path / "rank.json").unlink()
    (tmp_path / "bench.json").unlink()
    early = CliRunner().invoke(cli.app, ["coverage", str(tmp_path), "--out", str(tmp_path), "--detail"])
    assert early.exit_code == 0 and "nothing was examined yet" in early.output
    assert CliRunner().invoke(cli.app, ["coverage", str(tmp_path), "--out", str(tmp_path / "missing")]).exit_code == 2
