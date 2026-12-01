"""The rule-based PostgreSQL index advisor (advisor.py) and its sandbox proof (advisor_bench.py).

The test marked `sandbox` starts a real PostgreSQL container from an image that is already pulled and is skipped when
there is no runtime or no image."""

import json
import subprocess
from pathlib import Path

import pytest

from codecop import advisor as A
from codecop import advisor_bench as AB
from codecop import advisor_view, blockers, client, writecost
from codecop.engines.base import Measurement, SandboxError, find_runtime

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


def _ddl(doc):
    return [s["ddl"][0] for s in doc["table_suggestions"]]


# ---- generation ---------------------------------------------------------------------------------------------------

def test_equality_columns_then_the_sort_columns_with_their_directions():
    doc = A.advise(_inv("SELECT id FROM entries WHERE user_id = $1 AND status = $2 ORDER BY published_at DESC, id DESC LIMIT 50"), _rank())
    first = doc["table_suggestions"][0]
    assert first["kind"] == "index"
    cols = [(c["column"], c["desc"]) for c in first["key"]["columns"]]
    assert set(cols[:2]) == {("user_id", False), ("status", False)} and cols[2:] == [("published_at", True), ("id", True)]
    # the existing (user_id, status, published_at) serves the filter, not the order: the new one extends it
    assert first["serves"][0]["statement"] == "site:s0" and first["serves"][0]["score"] == 1.0
    assert "CONCURRENTLY" not in first["ddl"][0] and first["ddl"][0].startswith("CREATE INDEX codecop_entries_")


def test_one_range_column_without_order_and_in_columns_out_of_a_sorted_key():
    doc = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND published_at >= $2 AND title > $3",
                        "SELECT id FROM entries WHERE feed_id = $1 AND status = ANY($2) ORDER BY published_at DESC LIMIT 10"), _rank())
    keys = [[c["column"] for c in s["key"]["columns"]] for s in doc["table_suggestions"] if s["kind"] == "index"]
    # one index serves both: feed_id, then published_at (the range of one, the sort of the other); status = ANY() is left out
    assert ["feed_id", "published_at"] in keys
    served = next(s for s in doc["table_suggestions"] if [c["column"] for c in s["key"]["columns"]] == ["feed_id", "published_at"])
    assert {x["statement"] for x in served["serves"]} == {"site:s0", "site:s1"}


def test_partial_index_for_a_constant_predicate_every_served_statement_shares():
    doc = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND deleted_at IS NULL",
                        "SELECT count(*) FROM entries WHERE feed_id = $1 AND deleted_at IS NULL"), _rank())
    s = doc["table_suggestions"][0]
    assert s["kind"] == "partial_index" and s["key"]["where"] == "deleted_at IS NULL"
    assert s["ddl"][0].endswith("(feed_id) WHERE deleted_at IS NULL")


def test_a_literal_equality_is_a_predicate_only_when_no_statement_compares_the_column_otherwise():
    only_literal = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND status = 'unread'"), _rank())
    assert only_literal["table_suggestions"][0]["key"]["where"] == "status = 'unread'"
    assert [c["column"] for c in only_literal["table_suggestions"][0]["key"]["columns"]] == ["feed_id"]
    compared = A.advise(_inv("SELECT id FROM entries WHERE feed_id = $1 AND status = 'unread'",
                             "SELECT id FROM entries WHERE feed_id = $1 AND status = $2"), _rank())
    s = compared["table_suggestions"][0]
    assert not s["key"]["where"] and {c["column"] for c in s["key"]["columns"]} == {"feed_id", "status"}
    assert len(s["serves"]) == 2


def test_expression_index_for_an_immutable_function_and_a_hand_off_for_a_cast():
    doc = A.advise(_inv("SELECT id FROM entries WHERE lower(email) = lower($1)",
                        "SELECT id FROM entries WHERE user_id::text = $1"), _rank())
    expr = [s for s in doc["table_suggestions"] if s["kind"] == "expression_index"]
    assert expr and expr[0]["ddl"][0].endswith("((lower(email)))")
    # user_id leads an existing index: unwrapped, the filter would use it; that is the key-not-usable scenario, not an index
    assert doc["handoffs"] == [{"table": "entries", "statement": "site:s1", "column": "user_id", "wrapper": "cast", "index": "entries_user_feed_idx",
                                "scenario": "key_unusable", "rule": "key_wrapped", "change": "unwrap_key_column", "proof": "evidence_only"}]
    assert not any("user_id" == s["key"]["columns"][0]["column"] for s in doc["table_suggestions"])


def test_an_existing_expression_index_serves_the_same_expression_written_with_a_cast():
    create = "CREATE TABLE person (id int PRIMARY KEY, ap_id varchar(255));\nCREATE UNIQUE INDEX idx_person_lower_actor ON person (lower((ap_id)::text))"
    doc = A.advise(_inv({"sql": "SELECT id FROM person WHERE lower(ap_id) = $1", "tables": ["person"]},
                        tables=[{"name": "person", "columns": []}]), _rank(create, "person"))
    assert doc["table_suggestions"] == [] and doc["tables"][0]["already_served"] == ["site:s0"]


def test_never_a_duplicate_or_a_left_prefix_of_an_existing_index_and_a_pinned_unique_key_serves():
    doc = A.advise(_inv("SELECT id FROM entries WHERE user_id = $1 AND feed_id = $2",
                        "SELECT id FROM entries WHERE user_id = $1",
                        "SELECT title FROM entries WHERE id = $1 AND user_id = $2"), _rank())
    assert doc["table_suggestions"] == []
    t = doc["tables"][0]
    assert set(t["already_served"]) == {"site:s0", "site:s1", "site:s2"}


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


def test_two_column_orders_with_the_same_weight_are_both_kept_to_be_measured():
    doc = A.advise(_inv("SELECT max(published_at) FROM entries WHERE feed_id = $1 AND title = $2 AND published_at >= $3"), _rank())
    main = [s for s in doc["table_suggestions"] if s["source"] == "rule" and s["kind"] == "index"]
    alt = [s for s in doc["table_suggestions"] if s["source"] == "alternative_order"]
    assert main and alt and alt[0]["alternative_of"] == main[0]["id"] and alt[0]["measure_both"] is True
    assert {c["column"] for c in alt[0]["key"]["columns"]} == {c["column"] for c in main[0]["key"]["columns"]}


def test_covering_is_its_own_labelled_suggestion_and_group_only_reads_are_index_only_claims():
    doc = A.advise(_inv("SELECT id, title FROM entries WHERE feed_id = $1 ORDER BY published_at LIMIT 20",
                        "SELECT status, count(*) FROM entries GROUP BY status"), _rank())
    cov = [s for s in doc["table_suggestions"] if s["source"] == "covering"]
    assert cov and cov[0]["key"]["include"] == ["id", "title"] and cov[0]["covering_of"] and cov[0]["index_only_claim"]
    group = [s for s in doc["table_suggestions"] if s["key"]["columns"][0]["column"] == "status"]
    assert group and group[0]["kind"] == "covering_index"


def test_weights_static_by_entry_points_and_loops_and_measured_when_pulled():
    doc = A.advise(_inv({"sql": "SELECT id FROM entries WHERE feed_id = $1", "origins": 3, "loop": True},
                        "SELECT id FROM entries WHERE title = $1"), _rank())
    w = {x["statement"]: x["weight"] for s in doc["table_suggestions"] for x in s["serves"]}
    assert w["site:s0"] == 30.0 and w["site:s1"] == 1.0 and doc["basis"]["weights"] == "static"
    assert doc["table_suggestions"][0]["serves"][0]["statement"] == "site:s0"


def test_runtime_parts_become_null_and_the_ranked_form_is_read_instead():
    inv = _inv("SELECT id FROM entries WHERE «strings.Join(conds)» ORDER BY published_at LIMIT «n»")
    rank = {**_rank(), "candidates": [{"id": "s0", "finding": "Q-001", "baseline_sql": "SELECT id FROM entries WHERE title = {t:text} ORDER BY published_at LIMIT 10",
                                       "tables": ["entries"]}]}
    doc = A.advise(inv, rank)
    s = doc["table_suggestions"][0]
    assert [c["column"] for c in s["key"]["columns"]] == ["title", "published_at"] and s["serves"][0]["text_from"] == "rank"
    alone = A.advise(inv, _rank())
    assert next(i for i in alone["statements"] if i["ref"] == "site:s0")["runtime_parts"] is True


def test_a_runtime_part_is_a_supplied_value_and_a_runtime_condition_makes_no_candidate():
    doc = A.advise(_inv("SELECT id FROM entries WHERE user_id = «org» AND title > «x» ORDER BY title LIMIT 10",
                        "SELECT sum(id) FROM entries WHERE feed_id = ? AND («status = ?»)"), _rank())
    keys = [(s["key"]["where"], [c["column"] for c in s["key"]["columns"]]) for s in doc["table_suggestions"]]
    assert ("", ["user_id", "title"]) in keys and not any("NULL" in w for w, _ in keys)
    # the second statement's real filter is assembled at run time: no index is proposed from it
    assert not any(cols == ["feed_id"] for _, cols in keys)


def test_unquoted_names_fold_to_the_definition_s_columns():
    create = 'CREATE TABLE status (userid text PRIMARY KEY, status text, lastactivityat bigint);\nCREATE INDEX idx_status ON status (status)'
    doc = A.advise(_inv({"sql": "SELECT Status FROM Status WHERE UserId = ?", "tables": ["Status"]},
                        {"sql": "SELECT UserId FROM Status WHERE Status = ? AND LastActivityAt > ?", "tables": ["Status"]},
                        tables=[{"name": "status", "columns": []}]), _rank(create, "status"))
    ddl = _ddl(doc)
    assert not any("(userid)" in d.lower() and "codecop_status_userid_idx" in d for d in ddl)
    assert any(d.endswith("ON status (status, lastactivityat)") for d in ddl), ddl


def test_a_join_key_only_on_the_probed_side():
    feeds = "CREATE TABLE feeds (id bigint PRIMARY KEY, user_id int, category_id int)"
    inv = _inv({"sql": "SELECT f.id FROM feeds f JOIN entries e ON e.feed_id = f.id WHERE f.user_id = $1", "tables": ["feeds", "entries"]},
               {"sql": "SELECT count(*) FROM entries e JOIN feeds f ON f.id = e.feed_id", "tables": ["feeds", "entries"]},
               tables=[{"name": "entries", "columns": []}, {"name": "feeds", "columns": []}])
    rank = {"engine": "postgres", "candidates": [], "table_definitions": [
        {"name": "entries", "create_sql": "CREATE TABLE entries (id bigint PRIMARY KEY, feed_id bigint, title text)"},
        {"name": "feeds", "create_sql": feeds}]}
    doc = A.advise(inv, rank)
    entries = [s for s in doc["table_suggestions"] if s["table"] == "entries"]
    # probed from the filtered feeds: entries (feed_id); the unfiltered count joins two tables nothing filters
    assert [c["column"] for c in entries[0]["key"]["columns"]] == ["feed_id"]
    assert {x["statement"] for x in entries[0]["serves"]} == {"site:s0"}


def test_equality_only_refinements_of_an_existing_index_are_evidence_unless_asked_for():
    stmts = ("SELECT id FROM entries WHERE user_id = $1 AND title = $2", "SELECT title FROM entries WHERE id IN ($1, $2) AND status = $3")
    doc = A.advise(_inv(*stmts), _rank())
    assert doc["table_suggestions"] == []
    assert {tuple(c["column"] for c in r["key"]["columns"]) for r in doc["tables"][0]["refinements"]} >= {("user_id", "title")}
    asked = A.advise(_inv(*stmts), _rank(), settings={"propose_eq_refinements": True})
    assert any({c["column"] for c in s["key"]["columns"]} == {"user_id", "title"} for s in asked["table_suggestions"])
    # IN on the primary key: each value is one row; nothing to add for the second statement
    assert all("site:s1" not in {x["statement"] for x in s["serves"]} for s in asked["table_suggestions"])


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


# ---- hygiene: evidence only ---------------------------------------------------------------------------------------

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


# ---- verdicts ----------------------------------------------------------------------------------------------------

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


def test_an_index_only_win_on_fresh_data_is_judged_by_its_run_with_pages_not_all_visible():
    ok = {"measured": True, "within": True}
    assert A.verdict_of(_sugg(ok), _measured("win", honest="no_change", ic=ok))["state"] == "blocked"
    assert A.verdict_of(_sugg(ok), _measured("win", honest="win", ic=ok))["state"] == "fixed"


def test_the_insert_cost_rule_applies_to_postgres_index_variants_the_agent_proposed():
    settings = blockers.settings_of(None)
    win = {"kind": "index", "verdict": "win", "insert_cost": {"measured": True, "within": False, "insert_time_ratio": 3.0}}
    ok, costly, unmeasured = blockers.insert_cost_rule([win], settings)
    assert costly == [win] and not ok
    # an older bench.json never measured the insert side: fixed, and the finding says it was not measured
    old = {"kind": "index", "verdict": "win"}
    ok, _, _ = blockers.insert_cost_rule([old], settings)
    assert ok == [old] and blockers._insert_evidence(old)["insert_cost"] == {"measured": False, "reason": "not_measured"}
    assert writecost.table_level({"kind": "index"}, "postgres") and not writecost.table_level({"kind": "index"}, "clickhouse")


def test_pg_variant_setup_replays_only_create_index_on_the_table():
    got = writecost.pg_variant_setup(['CREATE INDEX CONCURRENTLY codecop_x ON "Event" ("tenantId", "createdAt" DESC) WHERE "deletedAt" IS NULL'], "Event", "codecop_wc_var_1")
    assert got == ['CREATE INDEX ON codecop_wc_var_1 ("tenantId", "createdAt" DESC) WHERE "deletedAt" IS NULL']
    assert writecost.pg_variant_setup(["CREATE TABLE x (a int)"], "x", "t") is None
    assert writecost.pg_variant_setup(["CREATE INDEX i ON other (a)"], "entries", "t") is None
    trgm = ["CREATE EXTENSION IF NOT EXISTS pg_trgm", "CREATE EXTENSION IF NOT EXISTS btree_gin",
            "CREATE INDEX codecop_up_trgm ON user_profiles USING gin (site_id, (traits->>'username') gin_trgm_ops)"]
    assert writecost.pg_variant_setup(trgm, "user_profiles", "t") == [
        "CREATE INDEX ON t USING gin (site_id, (traits->>'username') gin_trgm_ops)"]


def test_within_reads_the_wal_ratio_only_when_its_threshold_is_set():
    cfg = writecost.settings_of(None)
    rec = {"measured": True, "insert_time_ratio": 1.2, "storage_ratio": 1.1, "wal_bytes_ratio": 3.0}
    assert writecost.within(rec, cfg) is True
    assert writecost.within(rec, writecost.settings_of({"insert_cost_max_wal_ratio": 2.0})) is False


# ---- binding a statement from code ---------------------------------------------------------------------------------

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


# ---- the report, the bundle, the schema ----------------------------------------------------------------------------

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
    assert "inserts x1.2" in page and "WAL x1.4" in page and "Fixed" in page and "12 of 900 pages" in page and "PostgreSQL" in page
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


def test_insert_cost_near_the_limit_is_a_trade_off_with_its_range():
    # the limit (1.5) inside the measured spread: never fixed, labelled near the limit, the range shown
    near = {"measured": True, "insert_time_ratio": 1.45, "insert_time_ratio_range": [1.29, 1.68], "insert_time_ratios": [1.29, 1.45, 1.68],
            "rounds": 3, "storage_ratio": 1.05, "rows": 1000, "blocks": 10,
            "thresholds": {"insert_cost_max_time_ratio": 1.5, "insert_cost_max_storage_ratio": 1.5}}
    doc = _measured_doc(near)
    s = doc["table_suggestions"][0]
    assert s["verdict"]["state"] == "blocked" and s["verdict"]["reason"] == "insert_cost_near_limit"
    assert s["write_cost"]["within"] is False and s["write_cost"]["near_limit"] is True
    one = A.shared(s)
    assert one["verdict"] == "trade_off" and one["write_cost"]["insert_time_ratio_range"] == [1.29, 1.68]
    page = advisor_view.html_section({"engines": {"postgres": doc}})
    assert "insert cost near the limit: inserts x1.29 to x1.68 over 3 rounds, the limit x1.5" in page and "Fixed</span>" not in page
    _schema_check([one])
    # the whole spread under the limit: within; the whole spread over it: plain trade-off
    under = _measured_doc({**near, "insert_time_ratio_range": [1.1, 1.4]})["table_suggestions"][0]
    assert under["verdict"]["state"] == "fixed"
    over = _measured_doc({**near, "insert_time_ratio_range": [1.6, 1.9]})["table_suggestions"][0]
    assert over["verdict"]["reason"] == "fix_costs_inserts"
    # the limit is a setting: raised above the spread, the same record is within
    doc = _measured_doc(near)
    AB.apply_record(doc, {"engine": "postgres", "complete": True, "scales": [{"results": [doc["table_suggestions"][0]["measured"]]}]},
                    {"insert_cost_max_time_ratio": 2.0})
    assert doc["table_suggestions"][0]["verdict"]["state"] == "fixed"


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


def test_postgres_insert_side_repeats_rounds_and_records_the_spread():
    # 2 batches x 2 sides x 3 rounds; base 10 ms per batch, the variant 12, 16 and 14 ms: rounds x1.2, x1.6, x1.4. The side
    # that goes first alternates per batch and per round: the queue is in the order the sides run
    queue = []
    for r, var in enumerate((12.0, 16.0, 14.0)):
        for k in range(2):
            queue += [10.0, var] if (k + r) % 2 == 0 else [var, 10.0]
    sb = _InsertSB(queue)
    rec = writecost.measure_postgres(sb, "items", ["CREATE INDEX ix ON items (v)"], {"insert_blocks": 2, "insert_rounds": 3})
    assert rec["measured"] and rec["rounds"] == 3 and rec["insert_time_ratios"] == [1.2, 1.6, 1.4]
    assert rec["insert_time_ratio"] == 1.4 and rec["insert_time_ratio_range"] == [1.2, 1.6]
    assert rec["within"] is False and rec["near_limit"] is True            # the default limit x1.5 lies inside [x1.2, x1.6]
    assert sum(1 for q in sb.sql if q.startswith("TRUNCATE")) == 2
    assert writecost.DEFAULTS["insert_rounds"] >= 1


def test_build_bundle_carries_table_suggestions(tmp_path):
    (tmp_path / "repo").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    doc = _measured_doc()
    inv = {"schema_version": 1, "generated_at": "2026-11-29T00:00:00+00:00", "repo": {"name": "r", "commit": "", "branch": ""},
           "summary": {"sites": 1, "files_scanned": 1}, "call_sites": [], "tables": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    (out / "advisor.json").write_text(json.dumps(doc, default=list))         # a file from before both advisors shared it
    bundle, _ = client.build_bundle(out)
    assert bundle["table_suggestions"][0]["kind"] == doc["table_suggestions"][0]["kind"] and client.find_forbidden(bundle) == []
    assert bundle["table_suggestions"][0]["engine"] == "postgres" and bundle["table_advice"]["engines"]["postgres"]["summary"]
    assert "SELECT" not in json.dumps(bundle["table_advice"]) and "SELECT" not in json.dumps(bundle["table_suggestions"])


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
    # near the limit: no plan
    advisors.save(tmp_path, advisors.wrap(_measured_doc({"measured": True, "insert_time_ratio": 1.45, "insert_time_ratio_range": [1.3, 1.7],
                                                         "storage_ratio": 1.0, "rounds": 3})))
    assert apply_mod.build(tmp_path)["plans"] == []



# ---- the sandbox: the set proof, the write side and the visibility-map rule -----------------------------------------

def _pg_or_skip(image="docker.io/library/postgres:17"):
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(f"{image} is not pulled")


@pytest.mark.sandbox
def test_advisor_set_proof_on_a_real_sandbox():
    _pg_or_skip()
    from codecop import bench
    create = ("CREATE TABLE items (id bigint PRIMARY KEY, tenant int NOT NULL, kind text NOT NULL, created_at timestamptz NOT NULL, "
              "note text, deleted_at timestamptz)")
    rank = {"engine": "postgres", "engine_version": "17", "table_definitions": [{"name": "items", "create_sql": create}], "candidates": [
        {"finding": "Q-001", "id": "s0", "tables": ["items"], "params": {"t": "7"}, "variants": [],
         "baseline_sql": "SELECT id, created_at FROM items WHERE tenant = {t:int} ORDER BY created_at DESC LIMIT 20",
         "site": {"file": "a.go", "line": 1}}]}
    profile = {"tables": [{"name": "items", "rows": 200_000, "rows_basis": "guess", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique", "source": "pk", "confidence": "high"},
        {"name": "tenant", "kind": "int", "min": 0, "max": 499, "source": "guess", "confidence": "low"},
        {"name": "kind", "kind": "categorical", "values": [{"value": f"k{i}", "weight": 1} for i in range(7)], "source": "guess", "confidence": "low"},
        {"name": "created_at", "kind": "timestamp", "days_back": 90, "source": "guess", "confidence": "low"},
        {"name": "note", "kind": "text", "avg_len": 60, "source": "guess", "confidence": "low"},
        {"name": "deleted_at", "kind": "timestamp", "days_back": 90, "null_fraction": 0.9, "source": "guess", "confidence": "low"}]}]}
    inv = {"call_sites": [_site(0, "SELECT id, created_at FROM items WHERE tenant = $1 ORDER BY created_at DESC LIMIT 20", tables=["items"]),
                          _site(1, "SELECT kind, count(*) FROM items GROUP BY kind", tables=["items"]),
                          _site(2, "SELECT note FROM items WHERE id = $1", tables=["items"])],
           "tables": [{"name": "items", "columns": []}]}
    doc = A.advise(inv, rank)
    hook = AB.after_scale(doc, rank, 1, 1.0, {"vm_touch_share": 0.3}, {"insert_rows": 20_000, "insert_blocks": 4, "insert_cost_max_time_ratio": 4.0, "insert_cost_max_storage_ratio": 4.0})
    result = bench.run(rank, profile, max_rows=200_000, scales=(1.0,), runs=1, realism=(), after_scale=AB.chain(lambda *a, **k: None, hook))
    assert result["scales"][-1]["tables"][0]["ok"], result["scales"][-1]["tables"]
    done = AB.results_into(doc, hook.results, True, {"insert_cost_max_time_ratio": 4.0, "insert_cost_max_storage_ratio": 4.0}, loaded={"items"})
    by_first = {s["key"]["columns"][0]["column"]: s for s in done["table_suggestions"]}
    tenant = by_first["tenant"]
    row = tenant["serves"][0]
    assert row["role"] == "measured" and row["how"] == "candidate" and row["verdict"] == "win", row
    assert row["after"]["pages"] < row["before"]["pages"] / 5
    assert tenant["size"]["index_bytes"] > 0
    assert tenant["write_cost"]["measured"] and tenant["write_cost"]["insert_time_ratio"] > 0 and tenant["write_cost"]["wal_bytes_ratio"] > 1
    assert tenant["verdict"]["state"] == "fixed", json.dumps({k: tenant["write_cost"].get(k) for k in ("insert_time_ratio", "wal_bytes_ratio", "storage_ratio", "baseline", "variant")})
    # the unique key already serves s2: it is measured as a statement the index does not serve, and did not get worse
    assert any(x["statement"] == "site:s2" and x["verdict"] != "slower" for x in tenant["not_served_checked"])
    kind = by_first["kind"]
    krow = kind["serves"][0]
    assert krow["how"] == "bound_here" or krow["how"] == "candidate" or krow["role"] == "measured"
    if krow.get("index_only"):
        assert kind["visibility"]["measured"] and kind["visibility"]["all_visible_share"] < 0.9
        assert krow["before_touched"]["pages"] and krow["after_touched"]["pages"] >= krow["after"]["pages"]
