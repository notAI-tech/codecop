"""Loop patterns and scan groups on an engine CodeCop has no sandbox for are "engine not benchmarkable", not candidates."""

from codecop import loopbench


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


