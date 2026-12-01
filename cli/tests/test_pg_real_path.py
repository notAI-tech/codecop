"""The PostgreSQL real-database path: pg_stat_statements' statements as benchmark candidates (`$n` typed from the real
catalog, reads only, the server's own catalog set aside as tooling), whole-row reads profiled whole, a table no
definition builds held back before the run, the empty-read scenario on PostgreSQL, a read-verified index with no insert
measurement never Fixed, and group/loop members made runnable by rule. Synthetic data only."""

from datetime import datetime, timezone

from codecop import blockers, catalog_profile, definitions, members, observed, scenario_bind, scenarios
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


def test_a_pg_stat_statements_text_is_typed_from_the_catalog():
    cols = {c["name"]: c["type"] for c in _cols(ITEMS)}
    text = ('SELECT id, payload ->> $1 AS k FROM public.items WHERE "ownerId" = $2 AND status = $3 AND created_at > $4 '
            "AND id = $5::uuid LIMIT $6")
    built = observed.runnable(text, [""], cols, engine="postgres", least=3)
    assert "->> ''" in built["sql"], "`->>` is one operator; a key in the select list takes a neutral value"
    assert "{p_ownerid:uuid}" in built["sql"] and "{p_status:text}" in built["sql"], "a quoted camelCase column is found; PG types"
    assert "{p_created_at:timestamptz}" in built["sql"] and "{p_limit:bigint}" in built["sql"]
    assert built["params"]["p_ownerid"]["column"] == "ownerId", "the param names the column as the catalog does"
    values, _ = observed.choose_values(built["params"], observed.value_columns(cols, "postgres"), "O-001", now=NOW, window_hours=24)
    assert len(values["p_ownerid"]) == 36 and values["p_limit"] == 1000
    assert values["p_created_at"] == "2026-11-27 12:00:00", "a lower time bound is the window's start"
    assert observed.gate(built["sql"], text, [])["ok"]


def test_regex_operators_intervals_and_json_values_stay_valid_postgresql():
    text = "SELECT $1::jsonb AS r, id FROM items WHERE status ~* $2 AND created_at > now() - interval $3 LIMIT $4"
    built = observed.runnable(text, [""], {c["name"]: c["type"] for c in _cols(ITEMS)}, engine="postgres", window_hours=6)
    assert "'null'::jsonb" in built["sql"], "'' is not a JSON value"
    assert "status ~* {p_status:text}" in built["sql"], "~* is one operator"
    assert "interval '6 hours'" in built["sql"] and any("interval" in n for n in built["notes"]), \
        "PostgreSQL takes a literal after INTERVAL: the run's window, said"


def test_json_key_removal_and_a_cast_sibling_take_the_right_values():
    cols = {c["name"]: c["type"] for c in _cols(ITEMS)}
    built = observed.runnable("SELECT payload - $1 - $2 AS p, coalesce((payload ->> $3)::integer, $4) AS k FROM items", [""], cols, engine="postgres")
    assert "payload - '' - ''" in built["sql"], "keys removed from a JSON object, not numbers"
    assert "coalesce((payload ->> '')::integer, 1)" in built["sql"], "the sibling's cast types the value"
    from codecop import datagen_postgres as D
    assert "jsonb_build_object" in D.cast("x", "jsonb"), "generated JSON is an object"


def test_a_time_unit_and_an_array_overlap_stay_valid():
    cols = {c["name"]: c["type"] for c in _cols(ITEMS)}
    built = observed.runnable("SELECT date_trunc($1, created_at) AS d FROM items WHERE tags && $2", [""], {**cols, "tags": "text[]"}, engine="postgres")
    assert "date_trunc('day', created_at)" in built["sql"] and "tags && " in built["sql"]


def test_an_unfilled_dollar_parameter_fails_the_gate():
    assert observed.gate("SELECT 1 FROM items WHERE status = $1", "SELECT 1 FROM items WHERE status = $1", [])["reason"] == "value_type_open"


def test_reads_only_and_the_servers_catalog_is_tooling():
    assert observed.is_read("WITH a AS (SELECT 1) SELECT * FROM a")
    assert not observed.is_read("INSERT INTO items (id) VALUES ($1)", "insert")
    assert not observed.is_read("WITH x AS (UPDATE items SET status = $1 RETURNING id) SELECT * FROM x")
    assert observed.tooling(["columns"], "SELECT column_name FROM information_schema.columns WHERE table_name = $1", {"items"})
    assert observed.tooling(["pg_class", "pg_namespace"], "SELECT 1 FROM pg_class c JOIN pg_namespace n ON true", {"items"})
    assert not observed.tooling(["items", "pg_class"], "SELECT 1 FROM items, pg_class", {"items"})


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


def test_a_located_write_is_not_a_candidate():
    queries = [{"hash": "9", "match": "exact", "site_ids": ["s1"], "executions": 50, "read_bytes": 10_000, "kind": "insert",
                "text": "INSERT INTO items (id, status) VALUES ($1, $2)"}]
    facts = _facts(queries)
    inv = {"call_sites": [{"id": "s1", "file": "a.rs", "line": 3, "sql": "INSERT INTO «t» (id, status) VALUES ($1, $2)", "resolution": "template"}]}
    doc = observed.build(inv, facts, rank={"candidates": [], "rejected": [{"id": "s1", "code": "unresolved_sql"}]}, engine="postgres", now=NOW)
    assert not doc["candidates"] and doc["rejected"][0]["reason"] == "not_a_read"


def test_a_whole_row_read_profiles_every_column():
    cols = _cols(ITEMS)
    used = catalog_profile._used_columns("SELECT to_jsonb(row_data) ->> 'id' FROM public.items AS row_data LIMIT 5000", cols, [])
    assert len(used) == len(cols), "to_jsonb(alias) reads every column though none is named"
    assert len(catalog_profile._used_columns("SELECT * FROM items", cols, [])) == len(cols)
    assert [c["name"] for c in catalog_profile._used_columns("SELECT count(*) FROM items", cols, [])] == ["id"], \
        "a statement naming no column still needs one to hold its rows"


def test_a_table_no_definition_builds_is_held_back_before_the_run():
    rank = {"engine": "postgres", "table_definitions": [{"name": "items", "create_sql": ITEMS}],
            "candidates": [{"finding": "O-001", "baseline_sql": "SELECT a.id FROM items a JOIN audit_entries l ON l.id = a.id", "tables": ["items"]},
                           {"finding": "O-002", "baseline_sql": "WITH x AS (SELECT id FROM items) SELECT * FROM x, pg_class", "tables": ["items"]}]}
    out, rep = definitions.complete(rank, None)
    held = {h["finding"]: h for h in rep.get("held_back") or []}
    assert set(held) == {"O-001"} and "audit_entries" in held["O-001"]["detail"]
    assert out["candidates"][0]["held_back"]["reason"] == "definition_incomplete"


def test_the_empty_poll_on_postgres_is_an_empty_read_with_its_three_changes():
    st = {"ref": "shape:1", "engine": "postgres", "tables": ["jobs"], "sql_from": "query_log",
          "measured": {"executions": 200_000, "read_bytes": 1_400_000_000_000, "bytes_read_per_run": 7_000_000.0, "share_of_read_bytes": 0.72,
                       "no_result_share": 0.99, "no_result_share_basis": "at_least", "hours_since_reset": 190.0}}
    hits = scenarios.measured_rules(st, scenarios.settings_of(None))
    assert [h["rule"] for h in hits] == ["empty_runs"]
    assert [(c["change"], c["proof"]) for c in hits[0]["changes"]] == [
        ("index_for_filter", "sandbox"), ("probe_before_wide_read", "sandbox"), ("poll_less_or_on_event", "evidence_only")]
    assert hits[0]["evidence"]["no_result_share_basis"] == "at_least" and "pg_stat_statements" in hits[0]["evidence"]["stats_note"]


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


def test_a_read_verified_index_with_no_insert_measurement_is_not_fixed_on_postgres():
    win = [{"kind": "index", "verdict": "win"}]
    ok, costly, unmeasured = blockers.insert_cost_rule(win, blockers.settings_of(None), "postgres")
    assert not ok and not costly and unmeasured == win
    ok, _, _ = blockers.insert_cost_rule(win, blockers.settings_of(None), "clickhouse")
    assert ok == win, "an older ClickHouse bench that measured no insert side keeps its stated verdict"
    from codecop import report
    assert report.REASON_LABEL["insert_cost_not_measured"] == "read side verified, insert side not measured"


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


def test_a_row_alias_used_as_a_value_is_not_a_missing_column():
    rank = {"engine": "postgres", "table_definitions": [{"name": "items", "create_sql": ITEMS}],
            "candidates": [{"finding": "O-001", "baseline_sql": "SELECT to_jsonb(row_data) ->> 'id' FROM public.items AS row_data LIMIT 5",
                            "tables": ["items"]}]}
    _, rep = definitions.complete(rank, None)
    assert not rep.get("held_back"), "to_jsonb(row_data) reads the row, not a column named row_data"


def test_the_real_column_type_decides_the_generator_kind():
    from codecop import datagen_postgres as D
    assert D.fit_kind("text", {"name": "id"}, "uuid")[0] == "unique", "text for a uuid column: every row refused"
    kind, spec = D.fit_kind("int", {"name": "flag", "min": 0, "max": 1000}, "boolean")
    assert kind == "categorical" and {v["value"] for v in spec["values"]} == {"true", "false"}
    assert D.fit_kind("text", {"name": "at"}, "timestamp with time zone")[0] == "timestamp"
    assert D.fit_kind("timestamp", {"name": "at_s"}, "bigint")[0] == "timestamp", "epoch seconds in a bigint stay a time"
    assert "CAST('" in D._literal_cast("tenant-other", "uuid") and "tenant-other" not in D._literal_cast("tenant-other", "uuid")


def test_a_reserved_table_name_is_quoted():
    from codecop.realdb.postgres import name_sql, quote_created_table
    assert name_sql("user") == '"user"' and name_sql("items") == "items" and name_sql("Audit.Log") == '"Audit"."Log"'
    assert quote_created_table("CREATE TABLE user (\n  id uuid\n);\nCREATE INDEX x ON public.\"user\" (id)").startswith('CREATE TABLE "user" (')


def test_a_group_value_on_a_uuid_column_stays_a_uuid():
    from codecop import groupbench
    v = "6f1d2a90-5c3e-5b7a-9e44-0a8b7c6d5e21"
    typical = groupbench.own_values({"p": v, "s": "x"}, {v, "x"}, "G-007")
    heavy = groupbench.own_values({"p": v}, {v}, "G-007", heavy=True)
    assert groupbench.UUID_TEXT.fullmatch(typical["p"]) and typical["s"] == "x~g-007"
    assert groupbench.heavy_values(typical, "G-007") == {"p": heavy["p"], "s": "x~g-007h"}
