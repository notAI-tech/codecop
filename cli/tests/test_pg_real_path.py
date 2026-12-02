"""The PostgreSQL real-database path: pg_stat_statements' statements as benchmark candidates (`$n` typed from the real
catalog, reads only, the server's own catalog set aside as tooling), whole-row reads profiled whole, a table no
definition builds held back before the run, the empty-read scenario on PostgreSQL, a read-verified index with no insert
measurement never Fixed, and group/loop members made runnable by rule. Synthetic data only."""

from datetime import datetime, timezone

from codecop import members, observed, scenario_bind, scenarios
from codecop.realdb.facts import Facts

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
ITEMS = ('CREATE TABLE public.items (id uuid PRIMARY KEY, "ownerId" uuid NOT NULL, status text NOT NULL, '
         'created_at timestamp with time zone NOT NULL, payload jsonb, n integer)')
JOBS = "CREATE TABLE public.jobs (id uuid PRIMARY KEY, item_id uuid NOT NULL, state text NOT NULL, queued_at timestamp with time zone)"


def _cols(sql: str) -> list[dict]:
    import re
    body = sql[sql.index("(") + 1:sql.rindex(")")]
    out = []
    for part in re.split(r",\s*(?![^()]*\))", body):
        words = part.strip().split()
        name = words[0].strip('"')
        typ = " ".join(w for w in words[1:] if w.upper() not in ("PRIMARY", "KEY", "NOT", "NULL"))
        out.append({"name": name, "type": typ})
    return out


def _facts(queries: list[dict]) -> Facts:
    tables = [{"name": "items", "schema": "public", "rows": 5000, "create_sql": ITEMS, "columns": _cols(ITEMS)},
              {"name": "jobs", "schema": "public", "rows": 900, "create_sql": JOBS, "columns": _cols(JOBS)}]
    catalog = {"connections": {"pg": {"engine": "postgres", "version": "16.4", "tables": tables, "databases": [], "databases_described": []}}}
    total = sum(q["read_bytes"] for q in queries)
    rows = [{"hash": q["hash"], "match": q.get("match", "none"), "site_ids": q.get("site_ids", []), "executions": q["executions"],
             "read_bytes": q["read_bytes"], "result_rows": q.get("result_rows", 0), "rows_read_per_run": 1.0,
             "bytes_read_per_run": q["read_bytes"] / q["executions"], "rows_returned_per_run": q.get("result_rows", 0) / q["executions"],
             "tables": q.get("tables", [])} for q in queries]
    sites = {}
    for q in queries:
        for sid in q.get("site_ids") or []:
            sites.setdefault(sid, {"match": q.get("match"), "hashes": [], "read_bytes": 0})
            sites[sid]["hashes"].append(q["hash"])
            sites[sid]["read_bytes"] += q["read_bytes"]
    matchdata = {"engines": {"postgres": {"engine": "postgres", "window_hours": None, "since": "2026-11-20 00:00:00+00",
                                          "workload": {"read_bytes": total, "executions": sum(q["executions"] for q in queries)},
                                          "sites": sites, "queries": rows}}}
    workload = {"generated_at": "2026-11-28T12:00:00+00:00",
                "connections": {"pg": {"engine": "postgres", "source": "pg_stat_statements",
                                       "queries": [{"hash": q["hash"], "kind": q.get("kind", "select"), "text": q["text"], "tables": []}
                                                   for q in queries]}}}
    return Facts(catalog, matchdata, None, workload)


def test_heavy_reads_with_no_place_in_code_become_candidates_on_postgres():
    queries = [
        {"hash": "1", "executions": 1000, "read_bytes": 600_000, "result_rows": 10, "text": "SELECT id FROM public.items WHERE status = $1 LIMIT $2"},
        {"hash": "2", "executions": 10, "read_bytes": 300_000, "text": "SELECT column_name FROM information_schema.columns WHERE table_name = $1",
         "tables": ["columns"]},
        {"hash": "3", "executions": 10, "read_bytes": 99_000, "kind": "insert", "text": "INSERT INTO items (id) VALUES ($1)"},
        {"hash": "4", "executions": 10, "read_bytes": 1_000, "text": "SELECT state FROM jobs WHERE item_id = $1"},
        {"hash": "5", "executions": 10, "read_bytes": 50_000, "text": "SELECT 1 FROM elsewhere WHERE k = $1"},
    ]
    facts = _facts(queries)
    doc = observed.build({"call_sites": []}, facts, settings=observed.settings_of({"unlocated_candidate_min_share": 0.01}), engine="postgres",
                         now=NOW)
    got = {c["observed"]["hash"]: c for c in doc["candidates"]}
    assert set(got) == {"1"}, "a read on the catalog's tables over the floor; not tooling, not a write, not below the floor"
    c = got["1"]
    assert c["located"] == "none" and c["site"]["file"] == "" and c["id"] == "shape-1"
    assert c["observed"]["stats_basis"]["typical_run"] == "mean" and c["observed"]["stats_basis"]["p99"] is None
    assert any("cumulative since its last reset" in a for a in c["assumptions"])
    u = doc["unlocated_candidates"]
    assert u["reasons"] == {"tooling": 1, "not_a_read": 1, "table_not_in_catalog": 1} and u["below_share"] == 1
    tool = next(s for s in doc["unlocated"]["statements"] if s["hash"] == "2")
    assert tool["who"] == "system" and tool["tooling"] is True


def test_postgres_rule_variants_for_an_empty_read():
    facts = _facts([{"hash": "1", "executions": 10, "read_bytes": 10, "text": "SELECT 1 FROM items"}])
    tables = scenarios.Q.tables_from_catalog(facts, "postgres")
    sql = ("SELECT j.id, i.payload FROM jobs j JOIN items i ON i.id = j.item_id WHERE i.\"ownerId\" = {owner:uuid} "
           "AND j.state IN ('done', 'failed') ORDER BY j.queued_at LIMIT {limit:int}")
    c = {"fingerprint": "scn_x", "statement": {"engine": "postgres"},
         "changes": [{"change": "index_for_filter", "proof": "sandbox"}, {"change": "probe_before_wide_read", "proof": "sandbox"},
                     {"change": "poll_less_or_on_event", "proof": "evidence_only"}], "evidence": []}
    rank = {"table_definitions": [{"name": "public.items", "create_sql": ITEMS}, {"name": "public.jobs", "create_sql": JOBS}]}
    out = scenario_bind.variants_for(c, {"baseline_sql": sql, "tables": ["items", "jobs"]}, tables, rank, facts, scenarios.settings_of(None))
    kinds = [(v["kind"], v["change"]) for v in out]
    assert ("rewrite", "probe_before_wide_read") in kinds and ("index", "index_for_filter") in kinds
    probe = next(v for v in out if v["change"] == "probe_before_wide_read")
    assert "EXISTS(SELECT 1 FROM items AS i WHERE" in probe["sql"] and "{owner:uuid}" in probe["sql"], \
        "the probe is on the inner-joined table whose filter takes the caller's value; parameters come back as written"
    ix = [v for v in out if v["change"] == "index_for_filter"]
    assert any('ON "public"."items" ("ownerId")' in v["setup_sql"][0] for v in ix)
    assert all(v["table_level"] for v in ix)


def test_a_group_member_with_fixed_sql_is_made_runnable_from_the_catalog():
    facts = _facts([{"hash": "1", "executions": 10, "read_bytes": 10, "text": "SELECT 1 FROM items"}])
    site = {"id": "s7", "file": "src/a.rs", "line": 9, "resolution": "literal", "statement": "select", "tables": ["items"],
            "sql": 'SELECT id, status FROM items WHERE "ownerId" = $1 AND created_at > $2'}
    cand, why = members.code_candidate(site, facts, "postgres", "M-001", observed.settings_of(None))
    assert why == "" and cand["id"] == "s7" and cand["sql_from"] == "code"
    assert "{p_ownerid:uuid}" in cand["baseline_sql"] and "{p_created_at:timestamptz}" in cand["baseline_sql"]
    assert set(cand["params"]) == {"p_ownerid", "p_created_at"}
    other = {**site, "id": "s8", "sql": "SELECT 1 FROM somewhere_else WHERE k = $1", "tables": ["somewhere_else"]}
    assert members.code_candidate(other, facts, "postgres", "M-002", observed.settings_of(None))[0] is None


