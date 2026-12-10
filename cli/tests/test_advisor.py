"""The rule-based PostgreSQL index advisor (advisor.py) and its sandbox proof (advisor_bench.py).

The test marked `sandbox` starts a real PostgreSQL container from an image that is already pulled and is skipped when
there is no runtime or no image."""

import json
from pathlib import Path
import pytest
from codecop import advisor as A
from codecop import advisor_bench as AB
from codecop import advisor_view, client, writecost
from codecop import advisor, advisor_worth


ROOT = Path(__file__).parents[2]


ENTRIES = """CREATE TABLE entries (id bigserial PRIMARY KEY, user_id int NOT NULL, feed_id bigint NOT NULL, status text NOT NULL,
  published_at timestamptz NOT NULL, title text, email text, deleted_at timestamptz, payload jsonb);
CREATE INDEX entries_user_feed_idx ON entries (user_id, feed_id);
CREATE INDEX entries_user_status_published_idx ON entries (user_id, status, published_at)"""


def _site(i, sql, **kw):
    return {"id": f"s{i}", "file": f"app/q{i}.go", "line": 10 + i, "sql": sql, "statement": kw.pop("statement", "select"), "engine": "postgres",
            "tables": kw.pop("tables", ["entries"]), "resolution": "literal", "origin_count": kw.pop("origins", 1), "in_loop": kw.pop("loop", False),
            "role": kw.pop("role", "app"), "sql_hash": f"h{i}", **kw}


def _inv(*sqls, tables=None):
    return {"call_sites": [_site(i, s) if isinstance(s, str) else _site(i, **s) for i, s in enumerate(sqls)],
            "tables": tables or [{"name": "entries", "columns": []}]}


def _rank(create=ENTRIES, name="entries"):
    return {"engine": "postgres", "candidates": [], "table_definitions": [{"name": name, "create_sql": create}]}


def test_expression_index_for_an_immutable_function_and_a_hand_off_for_a_cast():
    doc = A.advise(_inv("SELECT id FROM entries WHERE lower(email) = lower($1)",
                        "SELECT id FROM entries WHERE user_id::text = $1"), _rank())
    expr = [s for s in doc["table_suggestions"] if s["kind"] == "expression_index"]
    assert expr and expr[0]["ddl"][0].endswith("((lower(email)))")
    # user_id leads an existing index: unwrapped, the filter would use it; that is the key-not-usable scenario, not an index
    assert doc["handoffs"] == [{"table": "entries", "statement": "site:s1", "column": "user_id", "wrapper": "cast", "index": "entries_user_feed_idx",
                                "scenario": "key_unusable", "rule": "key_wrapped", "change": "unwrap_key_column", "proof": "evidence_only"}]
    assert not any("user_id" == s["key"]["columns"][0]["column"] for s in doc["table_suggestions"])


def test_a_join_key_of_a_probed_table_and_in_subquery_as_a_semi_join():
    inv = _inv({"sql": "SELECT c.id, (SELECT count(*) FROM entries WHERE entries.feed_id = c.id AND entries.title = 'x') FROM feeds c WHERE c.user_id = $1",
                "tables": ["feeds", "entries"]},
               "SELECT count(*) FROM entries WHERE user_id = $1 AND published_at >= now() - interval '1 day' AND feed_id IN (SELECT id FROM feeds)",
               tables=[{"name": "entries", "columns": []}, {"name": "feeds", "columns": [{"name": "id", "type": "bigint"}, {"name": "user_id", "type": "int"}]}])
    doc = A.advise(inv, _rank())
    keys = {tuple(c["column"] for c in s["key"]["columns"]) for s in doc["table_suggestions"] if s["table"] == "entries"}
    # the IN (subquery) column is not an equality column: user_id then the range
    assert ("user_id", "published_at") in keys
    assert not any("feed_id" in k[:1] and len(k) > 1 and k[1] == "published_at" for k in keys)


def test_no_key_of_booleans_alone_and_no_index_on_a_view(tmp_path):
    create = "CREATE TABLE flags (id bigint PRIMARY KEY, enabled boolean, owner_id int)"
    doc = A.advise(_inv({"sql": "SELECT id FROM flags WHERE enabled = $1", "tables": ["flags"]},
                        tables=[{"name": "flags", "columns": []}]), _rank(create, "flags"))
    assert doc["table_suggestions"] == []
    (tmp_path / "m.sql").write_text("CREATE OR REPLACE VIEW entry_view AS SELECT * FROM entries;")
    inv = _inv({"sql": "SELECT id FROM entry_view WHERE owner_id = $1", "tables": ["entry_view"]},
               tables=[{"name": "entry_view", "columns": [{"name": "id", "type": "bigint"}, {"name": "owner_id", "type": "int"}]}])
    assert A.advise(inv, None, None, str(tmp_path))["table_suggestions"] == []
    assert A.advise(inv, None, None, None)["table_suggestions"]          # without the repository it is not known to be a view


class _Facts:
    catalog: dict = {}
    matchdata: dict = {}
    workload: dict = {}

    def __init__(self, tables):
        self._t = tables

    def __bool__(self):
        return True

    def tables(self, engine):
        return self._t

    def match(self, engine):
        return {}


def test_hygiene_duplicates_prefixes_invalid_and_unused_with_its_caveat():
    create = ENTRIES + ";\nCREATE INDEX entries_user_idx ON entries (user_id);\nCREATE INDEX entries_user_feed_again ON entries (user_id, feed_id)"
    doc = A.advise(_inv("SELECT id FROM entries WHERE title = $1"), _rank(create))
    codes = {(h["code"], h["index"]) for h in doc["hygiene"]}
    assert ("redundant_prefix_index", "entries_user_idx") in codes
    assert any(c == "duplicate_index" and i in ("entries_user_feed_again", "entries_user_feed_idx") for c, i in codes)
    facts = _Facts({"public.entries": {"name": "entries", "create_sql": ENTRIES, "rows": 10, "indexes": [
        {"name": "entries_pkey", "is_valid": True, "scans": 0, "is_unique": True, "is_primary": True},
        {"name": "entries_user_feed_idx", "is_valid": True, "scans": 0, "bytes": 8192},
        {"name": "entries_user_status_published_idx", "is_valid": False, "scans": 3}]}})
    pulled = A.advise(_inv("SELECT id FROM entries WHERE title = $1"), None, facts)
    got = {h["code"]: h for h in pulled["hygiene"] if h["code"] in ("invalid_index", "unused_index")}
    assert got["invalid_index"]["index"] == "entries_user_status_published_idx"
    assert got["unused_index"]["index"] == "entries_user_feed_idx" and "check" in got["unused_index"]["caveat"]
    assert "drop" not in json.dumps(pulled["hygiene"]).lower()          # never "drop it"
    assert not any(h.get("index") == "entries_pkey" for h in pulled["hygiene"])     # a primary key is never "unused"
    assert all(s["verdict"]["state"] != "fixed" for s in pulled["table_suggestions"])


def _measured(verdict="win", honest=None, others=(), ic=None):
    rows = [{"statement": "site:s0", "serves": True, "verdict": verdict, "reason": "reads less", **({"honest_verdict": honest} if honest else {})}]
    rows += [{"statement": f"site:o{i}", "serves": False, "verdict": v} for i, v in enumerate(others)]
    return {"id": "IX-001", "statements": rows, "claimed_not_measured": [], "write_cost": ic}


def _sugg(ic=None):
    return {"id": "IX-001", "serves": [{"statement": "site:s0"}, {"statement": "site:s1"}], "write_cost": ic}


def test_the_four_states_of_a_suggestion():
    ok = {"measured": True, "within": True, "insert_time_ratio": 1.1, "storage_ratio": 1.05}
    assert A.verdict_of(_sugg(ok), _measured(ic=ok))["state"] == "fixed"
    costly = {"measured": True, "within": False, "insert_time_ratio": 2.4, "storage_ratio": 1.1}
    v = A.verdict_of(_sugg(costly), _measured(ic=costly))
    assert (v["state"], v["reason"], v["evidence"]["trade_off"]) == ("blocked", "fix_costs_inserts", True)
    failed = {"measured": False, "reason": "server_error"}
    assert A.verdict_of(_sugg(failed), _measured(ic=failed))["reason"] == "insert_cost_not_measured"
    v = A.verdict_of(_sugg(ok), _measured(others=("no_change", "slower"), ic=ok))
    assert (v["state"], v["reason"], v["evidence"]["slower"]) == ("blocked", "fix_slows_other_statements", ["site:o1"])
    assert A.verdict_of(_sugg(ok), _measured("rejected", ic=ok))["reason"] == "fix_results_differ"
    assert A.verdict_of(_sugg(), None)["reason"] == "bench_not_run"
    assert A.verdict_of(_sugg(), None, bench_ran=True)["reason"] == "statements_not_runnable"
    v = A.verdict_of(_sugg(ok), _measured(ic=ok))
    assert v["evidence"]["claimed_not_measured"] == 1        # claimed statements never count towards a verified gain
    # an index that finds the rows in a few states (or a "needs work" flag) by walking an order is never a win; a statement
    # that reads far more than it returns is still a problem, with a partial index on those states to try
    walk = {"id": "IX-002", "table": "jobs", "key": {"columns": [{"column": "updated_at"}], "where": ""}, "write_cost": ok,
            "serves": [{"statement": "site:s0", "wanted": {"eq": [], "in": ["status"], "sort": [{"column": "updated_at"}]}}]}
    for sql, before, state in (
            ("SELECT id FROM jobs WHERE status IN ('queued', 'running') ORDER BY updated_at LIMIT 100", 9000, "blocked"),
            ("SELECT id FROM jobs WHERE status IN ('queued', 'running') ORDER BY updated_at LIMIT 100", 100, "not_judged"),
            ("SELECT id FROM jobs WHERE (rev IS NULL OR rev <> updated_at) ORDER BY updated_at LIMIT 100", 9000, "blocked")):
        m = _measured(ic=ok)
        m["statements"][0].update(run_sql=sql, before={"ok": True, "read_rows": before, "result_rows": 100, "node_types": ["Seq Scan"]})
        s = {**walk, "serves": [{**walk["serves"][0], "wanted": {**walk["serves"][0]["wanted"], "in": ["status"] if "status" in sql else []}}]}
        v = A.verdict_of(s, m)
        assert v["state"] == state, (sql, before, v)
        if state == "blocked":
            assert v["reason"] == "needs_partial_index_on_states" and "WHERE" in v["evidence"]["partial_index"]


def test_pg_variant_setup_replays_only_create_index_on_the_table():
    got = writecost.pg_variant_setup(['CREATE INDEX CONCURRENTLY codecop_x ON "Event" ("tenantId", "createdAt" DESC) WHERE "deletedAt" IS NULL'], "Event", "codecop_wc_var_1")
    assert got == ['CREATE INDEX ON codecop_wc_var_1 ("tenantId", "createdAt" DESC) WHERE "deletedAt" IS NULL']
    assert writecost.pg_variant_setup(["CREATE TABLE x (a int)"], "x", "t") is None
    assert writecost.pg_variant_setup(["CREATE INDEX i ON other (a)"], "entries", "t") is None
    trgm = ["CREATE EXTENSION IF NOT EXISTS pg_trgm", "CREATE EXTENSION IF NOT EXISTS btree_gin",
            "CREATE INDEX codecop_up_trgm ON user_profiles USING gin (site_id, (traits->>'username') gin_trgm_ops)"]
    assert writecost.pg_variant_setup(trgm, "user_profiles", "t") == [
        "CREATE INDEX ON t USING gin (site_id, (traits->>'username') gin_trgm_ops)"]


class _SB:
    engine = "postgres"

    def __init__(self):
        self.asked = []

    def _q(self, t):
        return '"' + t + '"'

    def table_stats(self, t):
        return {"rows": 10}

    def rows(self, sql, params=None):
        self.asked.append(sql)
        return [{"v": "o'k"}]


def test_a_code_statement_is_bound_with_the_sandbox_middle_row_and_runtime_parts_are_not():
    doc = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND status = ANY($2) AND title = 'a$1' ORDER BY id LIMIT $3",
                        "SELECT id FROM entries WHERE «cond»"), _rank())
    info = {i["ref"]: i for i in doc["statements"]}
    sb = _SB()
    form, why = AB.bind(sb, info["site:s0"], {"entries"}, {})
    assert why == "" and form["how"] == "bound_here"
    assert "feed_id = 'o''k'" in form["sql"] and "ANY('{\"o''k\"}')" in form["sql"] and "LIMIT 100" in form["sql"] and "'a$1'" in form["sql"]
    assert AB.bind(sb, info["site:s1"], {"entries"}, {}) == (None, "runtime_parts")
    sqlc = A.advise(_inv("SELECT id FROM entries WHERE feed_id = @feedId::bigint AND title = sqlc.arg('title') AND email = 'a@b'"), _rank())
    form, why = AB.bind(sb, sqlc["statements"][0], {"entries"}, {})
    assert why == "" and "@" not in form["sql"].replace("'a@b'", "") and "sqlc." not in form["sql"]
    assert AB.bind(sb, info["site:s0"], set(), {}) == (None, "table_not_loaded")


def _measured_doc(write_cost: dict | None = None):
    doc = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND status = 'unread' ORDER BY published_at DESC LIMIT 20"), _rank())
    s0 = doc["table_suggestions"][0]
    rec = {"id": s0["id"], "fingerprint": s0["fingerprint"], "name": s0["name"], "index_bytes": 81920, "statements": [
        {"statement": "site:s0", "serves": True, "verdict": "win", "reason": "reads less", "results_match": True, "how": "bound_here",
         "before": {"ok": True, "pages": 900, "read_bytes": 900 * 8192, "read_rows": 20000, "result_rows": 20},
         "after": {"ok": True, "pages": 12, "read_bytes": 12 * 8192, "read_rows": 20, "result_rows": 20}, "run_sql": "SELECT 'secret'", "run_params": {"a": "b"}}],
        "claimed_not_measured": [],
        "write_cost": write_cost or {"measured": True, "within": True, "insert_time_ratio": 1.2, "wal_bytes_ratio": 1.4, "storage_ratio": 1.1,
                                     "rows": 1000, "blocks": 10}}
    return AB.results_into(doc, {s0["fingerprint"]: rec}, True)


def _schema_check(items: list[dict], advice: dict | None = None) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    for item in items:
        jsonschema.validate(item, {**schema["$defs"]["table_suggestion"], "$defs": schema["$defs"]})
    if advice is not None:
        jsonschema.validate(advice, {**schema["$defs"]["table_advice"], "$defs": schema["$defs"]})


def test_report_section_bundle_and_schema():
    from codecop import advisors
    doc = _measured_doc()
    s = doc["table_suggestions"][0]
    assert s["verdict"]["state"] == "fixed" and s["read_gain"]["pages_before"] == 900 and s["read_gain"]["pages_after"] == 12
    stage = advisors.wrap(doc)
    page = advisor_view.html_section(stage)
    from codecop.fixgroups import STATE_LABEL      # an index verified faster is an index to add, never Fixed
    assert "inserts x1.2" in page and "WAL x1.4" in page and STATE_LABEL["index"] in page and "12 of 900 pages" in page and "PostgreSQL" in page
    assert "blocked" not in page.replace("class='tag blocked'", "").lower() and "blocker" not in page.lower()
    up = A.for_upload(doc)
    text = json.dumps(up)
    assert "unread" not in text and "secret" not in text and "run_sql" not in text and "status = ?" in text
    one = up["table_suggestions"][0]
    # the shared shape: the common fields as both advisors name them, PostgreSQL facts under engine_detail
    assert one["verdict"] == "verified" and one["outcome"]["state"] == "fixed" and one["basis"] == "rule"
    assert one["serves"][0]["weight_share"] is not None and one["serves"][0]["weight_basis"] == "static" and one["serves"][0]["claimed"] is False
    assert one["serves"][0]["measured"]["typical"]["before_bytes"] == 900 * 8192 and one["serves"][0]["measured"]["typical"]["after_pages"] == 12
    assert one["read_gain"]["read_ratio_typical"] == round(12 / 900, 4) and one["size"]["bytes_sandbox"] == 81920
    assert one["engine_detail"]["method"] == "btree" and "key" not in one and "share" not in one["serves"][0]
    sh = advisors.shared(stage)
    bundle = {"table_suggestions": sh["table_suggestions"], "index_hygiene": sh["index_hygiene"], "table_advice": advisors.table_advice(sh["advice"])}
    assert client.find_forbidden(bundle) == []
    for key in ("sql", "run_sql", "params", "text", "create_sql", "definition", "rewrite_sql"):
        bad = {"table_suggestions": [{**up["table_suggestions"][0], key: "x"}]}
        assert client.find_forbidden(bad) == [f"table_suggestions[0].{key}"], key
        assert client.find_forbidden({"findings": {"table_suggestions": [{key: "x"}]}}) == [f"findings.table_suggestions[0].{key}"], key
    _schema_check(bundle["table_suggestions"], bundle["table_advice"])


class _InsertSB:
    """Enough of a PostgreSQL sandbox for writecost.measure_postgres: each INSERT's time comes from `times`."""
    engine = "postgres"

    def __init__(self, times):
        self.times, self.sql = list(times), []

    def _q(self, t):
        return f'"{t}"'

    def table_stats(self, t):
        return {"rows": 1000, "heap_bytes": 100_000}

    def rows(self, sql, params=None):
        self.sql.append(sql)
        if "pg_attribute" in sql:
            return [{"name": "id", "ident": ""}, {"name": "v", "ident": ""}]
        return [{"base": 1000, "var": 1200, "index_bytes": 200}]

    def execute(self, sql):
        self.sql.append(sql)

    def _psql(self, sql):
        self.scripts = getattr(self, "scripts", 0) + 1
        if "string_agg" in sql and "pg_index" in sql:
            return "CREATE INDEX ON public.items USING btree (id)"
        out = []
        for line in sql.splitlines():       # one round is one session: a marker before each output
            if line.startswith("\\echo"):
                out.append(writecost.MARK)
            elif "pg_current_wal_insert_lsn" in line:
                out.append("0")
            elif line.startswith("EXPLAIN"):
                out.append(json.dumps([{"Execution Time": self.times.pop(0), "Plan": {"WAL Bytes": 10}}]))
        return "\n".join(out)


def test_the_same_index_on_the_same_rows_is_measured_once_and_the_rows_are_staged_once():
    sb = _InsertSB([10.0, 12.0] * 6)
    first = writecost.measure_postgres(sb, "items", ["CREATE INDEX ix ON items (v)"], {"insert_blocks": 2, "insert_rounds": 3})
    scripts = sb.scripts
    again = writecost.measure_postgres(sb, "items", ['CREATE INDEX "other_name" ON items (v)'], {"insert_blocks": 2, "insert_rounds": 3})
    assert again["same_index_as"] and again["insert_time_ratio"] == first["insert_time_ratio"] and sb.scripts == scripts + 1
    assert sum(1 for q in sb.sql if "CREATE UNLOGGED TABLE" in q) == 1
    # another index on the same table: measured, on the same staged rows
    sb.times = [10.0, 11.0] * 6
    other = writecost.measure_postgres(sb, "items", ["CREATE INDEX ix2 ON items (id, v)"], {"insert_blocks": 2, "insert_rounds": 3})
    assert "same_index_as" not in other and sum(1 for q in sb.sql if "CREATE UNLOGGED TABLE" in q) == 1
    writecost.release_sources(sb)
    assert any(q.startswith("DROP TABLE IF EXISTS codecop_wc_src_") for q in sb.sql) and sb.insert_cost_cache == {}


def test_apply_plans_a_verified_advisor_index(tmp_path):
    from codecop import apply as apply_mod, advisors
    doc = _measured_doc()
    advisors.save(tmp_path, advisors.wrap(doc))
    (tmp_path / "findings.json").write_text(json.dumps({"engine": "postgres", "engine_version": "16", "findings": [], "repo": {}}))
    plan = apply_mod.build(tmp_path)
    p = plan["plans"][0]
    assert p["finding"] == doc["table_suggestions"][0]["id"] and p["status"] == "planned" and p["recipe"] == "index"
    assert p["id"] == doc["table_suggestions"][0]["fingerprint"]
    sql = [x for s in p["steps"] for x in s["sql"]]
    assert any(x.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS codecop_entries_") for x in sql)
    assert p["rollback"][0]["sql"][0].startswith("DROP INDEX CONCURRENTLY IF EXISTS codecop_entries_")
    # insert cost near the limit: still an index to add (indexadd.py), so it is planned like any other
    advisors.save(tmp_path, advisors.wrap(_measured_doc({"measured": True, "insert_time_ratio": 1.45, "insert_time_ratio_range": [1.3, 1.7],
                                                         "storage_ratio": 1.0, "rounds": 3})))
    assert [p["recipe"] for p in apply_mod.build(tmp_path)["plans"]] == ["index"]


# ---- from test_advisor_tradeoffs ------------------------------------------------------------------------------


def _row(ref, before_ms, after_ms, serves, verdict="no_change", rows=150):
    return {"statement": ref, "serves": serves, "verdict": verdict,
            "before": {"ok": True, "read_rows": rows, "read_bytes": 4_800_000, "duration_ms": before_ms, "pages": 581},
            "after": {"ok": True, "read_rows": rows, "read_bytes": 4_800_000 if verdict != "win" else 400_000,
                      "duration_ms": after_ms, "pages": 581 if verdict != "win" else 50}}


def _suggestion(rows):
    served = [r for r in rows if r["serves"]]
    return {"id": "IX-1", "table": "scores", "ddl": ["CREATE INDEX x ON scores (run_id, project_id)"],
            "serves": [{"statement": r["statement"], "role": "measured", "verdict": r["verdict"], "before": r["before"], "after": r["after"]}
                       for r in served],
            "write_cost": {"measured": True, "insert_time_ratio": 1.1, "within": True, "near_limit": False}}


def test_an_index_that_slows_other_statements_in_time_is_a_trade_off_even_with_equal_rows():
    rows = [_row("site:a", 0.98, 0.08, True, "win"), _row("site:b", 0.62, 3.81, False), _row("site:c", 0.85, 2.84, False)]
    v = advisor.verdict_of(_suggestion(rows), {"statements": rows}, {}, True)
    assert v["state"] == "blocked" and v["reason"] == "fix_slows_other_statements" and v["evidence"]["trade_off"]
    assert [x["statement"] for x in v["evidence"]["slower_in_time"]] == ["site:b", "site:c"]


def test_timer_noise_on_sub_millisecond_runs_and_small_ratios_do_not_block():
    rows = [_row("site:a", 0.98, 0.08, True, "win"), _row("site:b", 0.004, 0.045, False), _row("site:c", 0.41, 0.51, False)]
    v = advisor.verdict_of(_suggestion(rows), {"statements": rows}, {}, True)
    assert v["state"] == "fixed"
    # the thresholds are settings
    tight = advisor.verdict_of(_suggestion(rows), {"statements": rows}, {}, True, {"regression_time_ratio": 1.2, "regression_time_floor_ms": 0.05})
    assert tight["reason"] == "fix_slows_other_statements"


def test_the_shared_shape_says_which_other_statements_got_slower():
    rows = [_row("site:a", 0.98, 0.08, True, "win"), _row("site:b", 0.62, 3.81, False)]
    s = _suggestion(rows)
    s.update(kind="index", key={"columns": [{"column": "run_id"}, {"column": "project_id"}], "method": "btree"},
             not_served_checked=[{k: r.get(k) for k in ("statement", "before", "after", "verdict")} for r in rows if not r["serves"]])
    s["verdict"] = advisor.verdict_of(s, {"statements": rows}, {}, True)
    sh = advisor.shared(s)
    assert sh["outcome"]["reason"] == "regresses_other_statements" and "x6.15" in sh["outcome"]["words"]
    assert sh["others_measured"][0]["verdict"] == "slower"


def _fixed(sid, cols):
    return {"id": sid, "table": "public.runs", "ddl": [f"CREATE INDEX ON runs ({', '.join(cols)})"],
            "key": {"columns": [{"column": c} for c in cols], "include": [], "where": "", "method": "btree"},
            "write_cost": {"insert_time_ratio": 1.1},
            "serves": [{"statement": "site:a", "role": "measured", "verdict": "win",
                        "before": {"ok": True, "duration_ms": 3.0, "read_rows": 8000}, "after": {"ok": True, "duration_ms": 0.05, "read_rows": 50}}],
            "verdict": {"state": "fixed", "reason": "verified", "evidence": {"statements_won": 1}}}


def test_a_permutation_of_a_statement_findings_winning_index_is_that_findings_fix():
    rank = {"candidates": [
        {"finding": "Q-1", "variants": [{"kind": "index", "setup_sql": ["CREATE INDEX q1 ON runs (monitor_id, project_id, created_at DESC)"]}]},
        {"finding": "Q-2", "variants": [{"kind": "index", "setup_sql": ["CREATE INDEX q2 ON runs (status)"]}]}]}
    bench = {"scales": [{"findings": [{"finding": "Q-1", "baseline": {"ok": True}, "variants": [{"verdict": "win"}]},
                                      {"finding": "Q-2", "baseline": {"ok": True}, "variants": [{"verdict": "no_change"}]}]}]}
    twins = advisor_worth.statement_indexes(rank, bench)
    assert [t["finding"] for t in twins] == ["Q-1"]
    perm, other = _fixed("IX-1", ["project_id", "monitor_id", "created_at"]), _fixed("IX-2", ["org_id", "created_at"])
    got = advisor_worth.apply({"table_suggestions": [perm, other]}, statement_indexes=twins)
    assert perm["verdict"]["reason"] == "same_as_another" and perm["verdict"]["evidence"]["same_fix_as"] == "Q-1"
    assert other["verdict"]["state"] == "fixed" and got["same_as_another"] == 1


# MongoDB (advisor_mongo.py): the key the rule proposes for a read command, over the indexes the code declares
_MONGO = {"name": "items", "columns": [{"name": "tenant", "type": "String"}, {"name": "at", "type": "Date"}, {"name": "done", "type": "Boolean"},
                                       {"name": "tags[]", "type": "String"}, {"name": "parts[].sku", "type": "String"}]}


@pytest.mark.parametrize("cmd, indexes, want", [
    ({"find": "items", "filter": {"tenant": "«t»"}, "sort": {"at": -1}}, [{"columns": ["tenant"]}], [("tenant", 1), ("at", -1)]),
    ({"find": "items", "filter": {"tenant": "«t»"}, "sort": {"at": -1}}, [{"columns": ["tenant", "at"]}], None),       # walked backwards
    ({"find": "items", "filter": {"done": True}, "sort": {"at": -1}}, [{"columns": ["at"], "where": '{"done": false}'}], [("done", 1), ("at", -1)]),
    ({"find": "items", "filter": {"done": False}, "sort": {"at": -1}}, [{"columns": ["done", "at"], "desc": ["at"], "where": '{"done": false}'}], None),
    ({"find": "items", "filter": {"tenant": {"$in": ["a", "b"]}, "done": {"$ne": True}, "at": {"$lt": "«c»"}}}, [], [("tenant", 1), ("at", 1)]),
    ({"find": "items", "filter": {"$or": [{"tenant": "a"}, {"at": {"$gt": "«c»"}}]}}, [], None),
    ({"find": "items", "filter": {"tags": "x", "parts.sku": "y"}}, [], None),                   # two arrays in one key
    ({"aggregate": "items", "pipeline": [{"$match": {"tenant": "«t»", "_id": "«id»"}}], "cursor": {}}, [{"columns": ["_id"], "unique": True}], None),
])
def test_mongodb_key_and_declared_indexes(cmd, indexes, want):
    from codecop import advisor_mongo as M
    key, why = M.key_of(cmd, _MONGO, A.settings_of(None))
    if key and any(M.serves(ix, key, cmd) for ix in indexes):
        key = None
    assert key == want, why


def test_a_mongodb_baseline_that_examines_little_is_nothing_to_gain():
    m = _measured("no_change")
    m["statements"][0]["reason"] = "the baseline already examines little: 40 documents and index keys"
    assert A.verdict_of(_sugg(), m)["reason"] == "already_cheap_measured"


@pytest.mark.parametrize("before, state", [
    ({"ok": True, "read_rows": 38, "result_rows": 38, "duration_ms": 0.02, "node_types": ["Bitmap Heap Scan"]}, "nothing_to_gain"),
    ({"ok": True, "read_rows": 277, "result_rows": 0, "duration_ms": 0.4, "node_types": ["Index Scan"]}, "nothing_to_gain"),
    ({"ok": True, "read_rows": 9867, "result_rows": 100, "duration_ms": 3.5, "node_types": ["Seq Scan"]}, "blocked"),
    ({"ok": True, "read_rows": 500, "result_rows": 0, "duration_ms": 0.4, "node_types": ["Seq Scan"]}, "blocked"),
    ({"ok": True, "read_rows": 8212, "result_rows": 4157, "duration_ms": 9.0, "node_types": ["Seq Scan"]}, "nothing_to_gain"),
])
def test_no_index_reads_less_is_a_problem_only_when_the_statement_shows_one(before, state):
    m = _measured("no_change")
    m["statements"][0]["before"] = before
    assert A.verdict_of(_sugg(), m)["state"] == state
