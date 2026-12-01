"""Loop patterns and scan groups on an engine CodeCop has no sandbox for are "engine not benchmarkable", not candidates."""

from codecop import groupbench, loopbench, patterns


def _pattern(engine: str) -> dict:
    return {"fingerprint": f"pat_{engine}", "id": "P-001", "kind": "n_plus_one", "engine": engine,
            "loops": [{"file": "a.go", "line": 1, "verified": True}], "driver": {"site_ids": ["d1"], "verified": True},
            "members": [{"site_id": "m1", "file": "a.go", "line": 3, "tables": ["calls"], "engine": engine,
                         "depends_on_loop_var": True, "verified": True}]}


def test_a_mysql_loop_is_engine_not_benchmarkable():
    doc = {"patterns": [_pattern("mysql"), _pattern("postgres")]}
    inv = {"call_sites": [{"id": "m1", "engine": "mysql"}]}
    plans = loopbench.prepare(doc, {"engine": "postgres", "candidates": []}, inv)
    assert [p["skip"] for p in plans] == ["engine_not_benchmarkable", "loop_member_not_runnable"]
    out = loopbench.results_doc(doc, plans, [], None, engine="postgres")
    reasons = [p["outcome"]["reason"] for p in out["patterns"]]
    assert reasons == ["engine_not_benchmarkable", "loop_member_not_runnable"]
    assert out["outcomes"]["reasons"] == {"engine_not_benchmarkable": 1, "loop_member_not_runnable": 1}
    assert loopbench.WORDS["engine_not_benchmarkable"].startswith("Engine not benchmarkable")
    # a member on another engine CodeCop benchmarks is that engine's bench's to judge
    plans = loopbench.prepare({"patterns": [_pattern("clickhouse")]}, {"engine": "postgres", "candidates": []}, inv)
    assert plans[0]["skip"] == "other_engine_run"
    # SQLite runs in-process now: its loops are another engine's bench, never "not benchmarkable"
    plans = loopbench.prepare({"patterns": [_pattern("sqlite")]}, {"engine": "postgres", "candidates": []}, inv)
    assert plans[0]["skip"] == "other_engine_run"


def test_a_loop_member_with_fixed_sql_on_a_loaded_table_is_runnable_by_rule():
    defs = {"jobs": {"name": "jobs", "create_sql": "CREATE TABLE jobs (id uuid PRIMARY KEY, repo_id uuid, status varchar)"}}
    site = {"id": "m1", "resolution": "literal", "statement": "select", "engine": "postgres", "tables": ["jobs"],
            "sql": "SELECT repo_id FROM jobs WHERE id = $1 AND status = $2", "file": "a.go", "line": 3}
    cand, why = loopbench.synthesize(site, defs, "postgres")
    assert why == "" and cand["baseline_sql"] == "SELECT repo_id FROM jobs WHERE id = {p1:uuid} AND status = {p2:varchar}"
    assert cand["synthesized"] == {"p1": {"table": "jobs", "column": "id"}, "p2": {"table": "jobs", "column": "status"}}
    # a column the loaded definition lacks comes from the repository's schema, and the definition is built with it
    inv = {"tables": [{"name": "jobs", "columns": [{"name": "id", "type": "uuid"}, {"name": "scope_snapshot", "type": "jsonb"}]}]}
    wide = {**site, "sql": "SELECT COALESCE(scope_snapshot, 'null'::jsonb) FROM jobs WHERE id = $1"}
    cand, why = loopbench.synthesize(wide, defs, "postgres", inv)
    assert cand is not None and "scope_snapshot jsonb" in defs["jobs"]["create_sql"], why
    assert loopbench.synthesize({**site, "sql": "SELECT pg_notify('x', $1)", "tables": []}, defs, "postgres")[1].startswith("it reads no table")
    assert loopbench.synthesize({**site, "tables": ["tasks"]}, defs, "postgres")[1] == "a table it reads is not loaded in the sandbox"
    assert loopbench.synthesize({**site, "sql": "SELECT a FROM jobs WHERE id = «x»"}, defs, "postgres")[0] is None


def test_patterns_carry_the_engine_of_their_members():
    assert patterns.pattern_engine([{"engine": "sqlite"}, {"engine": "sqlite"}]) == "sqlite"
    assert patterns.pattern_engine([{"engine": "sqlite"}, {"engine": "postgres"}]) == "mixed"
    assert patterns.pattern_engine([{"engine": ""}]) == ""


def test_a_mysql_group_is_engine_not_benchmarkable():
    g = {"id": "G-001", "fingerprint": "grp_1", "kind": "shared_scan", "engine": "mysql", "table": "files", "member_count": 2,
         "members": [{"key": "site:a", "engine": "mysql"}, {"key": "site:b", "engine": "mysql"}]}
    _, plans = groupbench.prepare({"groups": [g]}, {"engine": "postgres", "candidates": []}, {"tables": []})
    assert plans[0]["skip"] == "engine_not_benchmarkable"
    o = groupbench.outcome(g, None, plans[0])
    assert (o["state"], o["reason"]) == ("not_judged", "engine_not_benchmarkable") and "Engine not benchmarkable" in o["words"]
    assert groupbench.outcome(g, None, None)["reason"] == "engine_not_benchmarkable"
