"""Postgres engine: DDL reading, index access, data generation, plan reading, and one real sandbox run.

Tests marked `sandbox` start a real PostgreSQL container and are skipped when no
container runtime is running.
"""

import json

import pytest

from codecop import access_postgres, bench, datagen_postgres, profile, rank, report
from codecop.engines import pg_ddl
from codecop.engines.base import SandboxError, find_runtime
from codecop.engines.postgres import PgMeasurement, PostgresSandbox, plan_text, walk_plan

EVENTS_SQL = """
CREATE TYPE event_status AS ENUM ('open', 'closed');
CREATE TABLE public.events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_email text NOT NULL,
    status event_status NOT NULL DEFAULT 'open',
    severity int NOT NULL CHECK (severity BETWEEN 0 AND 10),
    payload jsonb NOT NULL,
    note varchar(40),
    created_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    CONSTRAINT events_tenant_fk FOREIGN KEY (tenant_id) REFERENCES tenants (id),
    CONSTRAINT events_sev CHECK (severity >= 0)
);
CREATE INDEX events_created_idx ON public.events (created_at DESC);
CREATE INDEX events_email_idx ON events (user_email);
CREATE INDEX events_open_idx ON events (tenant_id, status) WHERE deleted_at IS NULL;
CREATE INDEX events_payload_gin ON events USING gin (payload jsonb_path_ops);
"""


def test_access_applies_the_prefix_rule_per_index():
    sql = ("SELECT id FROM events e WHERE e.tenant_id = {t:uuid} AND e.created_at >= {since:timestamptz} "
           "AND lower(e.user_email) = {m:text} AND e.payload @> {p:jsonb} ORDER BY e.created_at DESC LIMIT 50")
    a = access_postgres.table_access(EVENTS_SQL, "public.events", sql, 5_000_000)
    assert a["engine"] == "postgres" and a["order_by"] == [] and a["rows_estimate"] == 5_000_000
    f = {x["column"]: x for x in a["filters"]}
    assert f["created_at"]["key"] == "used" and f["created_at"]["indexes"] == ["events_created_idx"] and f["created_at"]["op"] == "range"
    assert f["tenant_id"]["key"] == "skipped"            # only in a partial index whose predicate the query does not state
    assert f["user_email"] == {"column": "user_email", "op": "other", "key": "skipped", "indexes": []}     # indexed, but lower() defeats it
    assert f["payload"]["op"] == "contains" and f["payload"]["key"] == "used"
    ix = {x["name"]: x for x in a["indexes"]}
    assert ix["events_created_idx"]["state"] == "used" and ix["events_created_idx"]["serves_sort"]
    assert ix["events_open_idx"]["state"] == "unused" and ix["events_open_idx"]["where"] == "deleted_at IS NULL"
    assert ix["events_email_idx"]["state"] == "unused" and a["sort"] == [{"column": "created_at", "desc": True}]

    # with the predicate stated, the partial index serves both equality columns; an expression index matches its expression
    ddl = EVENTS_SQL + "CREATE INDEX events_lower_email ON events (lower(user_email));"
    b = access_postgres.table_access(ddl, "public.events",
                                     "SELECT 1 FROM events WHERE tenant_id = $1 AND status = ANY($2) AND deleted_at IS NULL AND lower(user_email) = $3")
    f = {x["column"]: x for x in b["filters"]}
    assert f["tenant_id"]["key"] == "used" and f["status"] == {"column": "status", "op": "in", "key": "used", "indexes": ["events_open_idx"]}
    assert f["lower(user_email)"]["key"] == "used"
    assert next(x for x in b["indexes"] if x["name"] == "events_open_idx")["used_columns"] == 2


def test_insert_statements_are_deterministic_and_fill_required_columns():
    types = {"id": "uuid", "tenant_id": "uuid", "status": "event_status", "severity": "integer", "payload": "jsonb", "note": "character varying(40)",
             "created_at": "timestamp with time zone", "seq": "bigint", "gen": "text"}
    meta = {"id": {"notnull": True, "has_default": True}, "tenant_id": {"notnull": True}, "payload": {"notnull": True},
            "severity": {"notnull": True}, "seq": {"identity": True, "notnull": True}, "gen": {"generated": True}}
    cols = [{"name": "tenant_id", "kind": "key", "distinct": 50, "distribution": "skewed", "pinned": [{"value": "aaaaaaaa-0000-4000-8000-000000000001", "share": 0.1}]},
            {"name": "status", "kind": "categorical", "values": [{"value": "open", "weight": 9}, {"value": "closed", "weight": 1}], "null_fraction": 0.5},
            {"name": "note", "kind": "text", "avg_len": 200},
            {"name": "created_at", "kind": "timestamp", "days_back": 30},
            {"name": "seq", "kind": "unique"}, {"name": "not_in_table", "kind": "text"}]
    fixtures = [{"id": "Q-001", "share": 0.01, "min_rows": 2, "values": [{"column": "tenant_id", "value": "aaaaaaaa-0000-4000-8000-000000000001"},
                                                                         {"column": "severity", "value": "9"}, {"column": "note", "value": "NULL"}]}]
    placed = datagen_postgres.place_fixtures([{"fixtures": fixtures}]) if hasattr(datagen_postgres, "place_fixtures") else None
    from codecop.datagen import place_fixtures
    placed = place_fixtures([{"fixtures": fixtures}])
    stmts = datagen_postgres.insert_statements("public.events", 1000, cols, types, batches=3, fixtures=fixtures, placed=placed, meta=meta)
    assert len(stmts) == 3 and "generate_series(0::bigint, 333::bigint) AS number" in stmts[0] and stmts[0].endswith("ON CONFLICT DO NOTHING")
    assert stmts[0].startswith('INSERT INTO "public"."events" ("tenant_id", "status", "note", "created_at", "seq", "severity", "payload")')
    assert "not_in_table" not in stmts[0] and "random()" not in stmts[0] and '"gen"' not in stmts[0]
    # an identity column the profile describes is written, so number-derived keys line up across tables
    assert '"seq"' in stmts[0] and ") OVERRIDING SYSTEM VALUE SELECT " in stmts[0]
    plain = datagen_postgres.insert_statements("public.events", 10, [c for c in cols if c["name"] != "seq"], types, meta=meta)[0]
    assert '"seq"' not in plain and "OVERRIDING" not in plain
    wider = place_fixtures([{"fixtures": fixtures}, {"fixtures": [{**fixtures[0], "min_rows": 20}]}])
    assert wider["Q-001"]["min_rows"] == 20          # another table wants 20 rows; this one still fills only its own 2
    assert "number < 2)" in datagen_postgres.insert_statements("t", 100, cols, types, fixtures=fixtures, placed=wider, meta=meta)[0]
    assert "number >= 0 AND number < 2" in stmts[0] and "CAST(9 AS integer)" in stmts[0] and "CAST(NULL AS character varying(40))" in stmts[0]
    assert "CAST('{}' AS jsonb) AS \"payload\"" in stmts[0] and "left(substr(" in stmts[0]
    assert "CASE WHEN" in stmts[0] and stmts[0].split("generate_series")[0] == stmts[1].split("generate_series")[0]    # same shape in every batch
    with pytest.raises(datagen_postgres.ProfileError):
        datagen_postgres.insert_statements("t", 10, [{"name": "x", "kind": "key"}], {"x": "text"})


PLAN = {"Node Type": "Limit", "Actual Rows": 20, "Actual Loops": 1, "Shared Hit Blocks": 900, "Shared Read Blocks": 100, "Plans": [
    {"Node Type": "Nested Loop", "Actual Rows": 20, "Actual Loops": 1, "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "events", "Actual Rows": 40, "Actual Loops": 1, "Rows Removed by Filter": 99960,
         "Filter": "(tenant_id = 'x')", "Shared Hit Blocks": 800, "Shared Read Blocks": 100},
        {"Node Type": "Index Only Scan", "Relation Name": "users", "Index Name": "users_pkey", "Actual Rows": 1, "Actual Loops": 40,
         "Heap Fetches": 0, "Index Cond": "(id = e.user_id)", "Shared Hit Blocks": 100},
        {"Node Type": "Index Scan", "Relation Name": "never", "Index Name": "n", "Actual Rows": 0, "Actual Loops": 0}]}]}


def test_plan_reading_counts_fetched_rows_times_loops():
    scans, extra = [], {}
    walk_plan(PLAN, scans, extra)
    assert [(s["node"], s["relation"], s["rows"], s["removed"], s["loops"]) for s in scans] == [
        ("Seq Scan", "events", 100000, 99960, 1), ("Index Only Scan", "users", 40, 0, 40), ("Index Scan", "never", 0, 0, 0)]
    text = plan_text(PLAN)
    assert "-> Seq Scan on events  (rows=40, removed=99960, buffers=900)" in text and "Index Only Scan using users_pkey on users  (rows=1 x40" in text


def test_floor_keeps_tiny_reads_from_counting_as_wins():
    sb = PostgresSandbox.__new__(PostgresSandbox)
    tiny = PgMeasurement(ok=True, read_rows=3, read_bytes=5 * 8192, result_rows=1, result_hash="x")
    less = PgMeasurement(ok=True, read_rows=1, read_bytes=3 * 8192, result_rows=1, result_hash="x")
    assert bench.verdict(tiny, less, True, False, sb.floor_bytes, sb.floor_rows)[0] == "no_change"
    assert bench.verdict(tiny, less, True, False)[0] == "win"                      # ClickHouse: no floor
    big = PgMeasurement(ok=True, read_rows=100000, read_bytes=900 * 8192, result_rows=1, result_hash="x")
    assert bench.verdict(big, less, True, False, sb.floor_bytes, sb.floor_rows)[0] == "win"
    # same rows, far fewer pages: a covering index
    cov = PgMeasurement(ok=True, read_rows=100000, read_bytes=90 * 8192, result_rows=1, result_hash="x")
    assert bench.verdict(big, cov, True, False, sb.floor_bytes, sb.floor_rows)[0] == "win"


def site(**kw):
    base = dict(id="p1", file="app/store/findings.go", line=10, symbol="List", sink="pool.Query", resolution="literal",
                engine="postgres", statement="select", sql="SELECT * FROM findings WHERE tenant_id = $1 ORDER BY created_at DESC LIMIT 50",
                tables=["findings"], flags=["select_star"], sql_hash="h1", is_test=False, known_sink=True, kind="call")
    return {**base, **kw}


def test_postgres_prompt_and_shortlist(tmp_path):
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "002_idx.sql").write_text(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_findings_tenant ON public.findings USING btree (tenant_id)\n  WHERE deleted_at IS NULL;\n"
        "CREATE INDEX idx_other ON other_table (a);\nDROP INDEX IF EXISTS idx_findings_old;\n")
    inv = {"repo": {"root": str(tmp_path)}, "tables": [
        {"name": "findings", "engine": "", "engine_args": "", "partition_by": "", "order_by": "", "defined_at": ["migrations/001.sql:1"],
         "columns": [{"name": "id", "type": "uuid"}, {"name": "tenant_id", "type": "uuid"}]},
        {"name": "findings", "engine": "MergeTree", "engine_args": "", "partition_by": "", "order_by": "id", "defined_at": ["ch/001.sql:1"],
         "columns": [{"name": "id", "type": "UUID"}]}],
        "call_sites": [site(), site(id="p2", sql_hash="h2", sql="SELECT count() FROM findings FINAL WHERE toDate(ts) = today()"),
                       site(id="c1", sql_hash="h3", engine="clickhouse")]}
    items, total = rank.shortlist(inv, "postgres", 10)
    assert [c["id"] for c in items] == ["p1"] and total == 1          # ClickHouse SQL mislabelled postgres is not shortlisted
    prompt = rank.build_prompt(inv, items, total, "postgres", "17", 5)
    assert "PostgreSQL 17" in prompt and "{name:type}" in prompt and "{context}" not in prompt and "{tables}" not in prompt
    assert "idx_findings_tenant ON public.findings USING btree (tenant_id) WHERE deleted_at IS NULL  [migrations/002_idx.sql:1]" in prompt
    assert "idx_other" not in prompt and "idx_findings_old [migrations/002_idx.sql:4]" in prompt
    assert "- findings [migrations/001.sql:1]" in prompt and "MergeTree" not in prompt.split("## Shortlist")[0].split("found by the static scan")[-1]
    prof = profile.build_prompt({"engine": "postgres", "engine_version": "17", "table_definitions": [], "candidates": []})
    assert "PostgreSQL 17" in prof and "generate_series" in prof and "ON CONFLICT" in prof


RANK = {
    "engine": "postgres", "engine_version": "17", "select_sites": 1, "shortlist": [{"id": "p1"}], "rejected": [],
    "agent": {"runner": "claude", "model": "opus", "cost_usd": 0.5, "usage": {}},
    "table_definitions": [
        {"name": "public.events", "inferred": False, "basis": "", "create_sql": EVENTS_SQL + """
            CREATE EXTENSION IF NOT EXISTS vector;
            ALTER TABLE events ADD COLUMN embedding vector(3);
            CREATE INDEX events_embedding ON events USING hnsw (embedding vector_cosine_ops);
            CREATE TRIGGER t BEFORE INSERT ON events FOR EACH ROW EXECUTE FUNCTION nope();"""},
        {"name": "tenants", "inferred": True, "basis": "", "create_sql":
            "CREATE EXTENSION IF NOT EXISTS citext; CREATE TABLE tenants (id uuid PRIMARY KEY, slug citext NOT NULL UNIQUE, plan text NOT NULL)"},
    ],
    "candidates": [{
        "finding": "Q-001", "id": "p1", "title": "Seq scan of events per tenant page", "severity": "high", "confidence": "high",
        "causes": [{"code": "seq_scan", "column": "tenant_id", "detail": "no index on (tenant_id, created_at)"}], "assumptions": [],
        "original_sql": "…", "tables": ["public.events", "tenants"],
        "baseline_sql": "SELECT e.id, e.severity, t.plan FROM public.events e JOIN tenants t ON t.id = e.tenant_id "
                        "WHERE e.tenant_id = {tenant:uuid} AND e.severity >= {sev:int} AND e.status = 'open' ORDER BY e.created_at DESC LIMIT 20",
        "params": {"tenant": "aaaaaaaa-0000-4000-8000-000000000001", "sev": "8"},
        "site": {"file": "store.go", "line": 3, "symbol": "List", "sink": "pool.Query", "resolution": "literal", "flags": [],
                 "sql_hash": "h", "same_sql_sites": 1, "score": 1.0},
        "variants": [
            {"kind": "index", "change": "Index on (tenant_id, created_at DESC)", "tradeoffs": ["extra_storage", "slower_inserts"], "same_results": True,
             "sql": "SELECT e.id, e.severity, t.plan FROM public.events e JOIN tenants t ON t.id = e.tenant_id "
                    "WHERE e.tenant_id = {tenant:uuid} AND e.severity >= {sev:int} AND e.status = 'open' ORDER BY e.created_at DESC LIMIT 20",
             "setup_sql": ["CREATE INDEX CONCURRENTLY codecop_events_tenant_created ON public.events (tenant_id, created_at DESC)"]},
            {"kind": "rewrite", "change": "wrong on purpose", "tradeoffs": [], "same_results": True, "setup_sql": [],
             "sql": "SELECT e.id, e.severity, t.plan FROM public.events e JOIN tenants t ON t.id = e.tenant_id "
                    "WHERE e.tenant_id = {tenant:uuid} AND e.status = 'open' ORDER BY e.created_at DESC LIMIT 20"},
            {"kind": "index", "change": "bad setup", "tradeoffs": [], "same_results": True, "sql": "SELECT 1",
             "setup_sql": ["CREATE INDEX codecop_bad ON public.events (nope)"]},
            {"kind": "partitioning", "change": "Hash-partition by tenant", "tradeoffs": ["schema_migration"], "same_results": True,
             "sql": "SELECT count(*) FROM events__codecop_variant WHERE tenant_id = {tenant:uuid}",
             "setup_sql": ["CREATE TABLE events__codecop_variant (LIKE public.events INCLUDING DEFAULTS) PARTITION BY HASH (tenant_id)",
                           "CREATE TABLE events__codecop_variant_0 PARTITION OF events__codecop_variant FOR VALUES WITH (MODULUS 2, REMAINDER 0)",
                           "CREATE TABLE events__codecop_variant_1 PARTITION OF events__codecop_variant FOR VALUES WITH (MODULUS 2, REMAINDER 1)",
                           "INSERT INTO events__codecop_variant SELECT * FROM public.events"]},
        ],
    }],
}
TENANT = "aaaaaaaa-0000-4000-8000-000000000001"
PROFILE = {"tables": [
    {"name": "public.events", "rows": 40_000_000, "rows_basis": "guess", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique", "source": "pk", "confidence": "high"},
        {"name": "tenant_id", "kind": "key", "distinct": 400, "distribution": "skewed", "pinned": [{"value": TENANT, "share": 0.01}],
         "source": "guess", "confidence": "low"},
        {"name": "user_email", "kind": "key", "distinct": 5000, "prefix": "user", "source": "guess", "confidence": "low"},
        {"name": "status", "kind": "categorical", "values": [{"value": "open", "weight": 7}, {"value": "closed", "weight": 3}],
         "source": "enum", "confidence": "high"},
        {"name": "severity", "kind": "int", "min": 0, "max": 10, "source": "guess", "confidence": "low"},
        {"name": "payload", "kind": "expr", "sql": "jsonb_build_object('k', number % 7, 'pad', repeat('x', 100))", "source": "guess", "confidence": "low"},
        {"name": "note", "kind": "text", "avg_len": 60, "null_fraction": 0.3, "source": "guess", "confidence": "low"},
        {"name": "created_at", "kind": "timestamp", "days_back": 90, "source": "guess", "confidence": "low"},
        {"name": "deleted_at", "kind": "timestamp", "days_back": 90, "null_fraction": 0.9, "source": "guess", "confidence": "low"}],
     "fixtures": [{"id": "Q-001", "share": 0.002, "min_rows": 30, "values": [
         {"column": "tenant_id", "value": TENANT}, {"column": "severity", "value": "9"}, {"column": "status", "value": "open"}]}]},
    {"name": "tenants", "rows": 400, "rows_basis": "guess", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique", "source": "pk", "confidence": "high"},
        {"name": "slug", "kind": "unique", "prefix": "t", "source": "guess", "confidence": "low"}],
     "fixtures": [{"id": "Q-001", "share": 0, "min_rows": 1, "values": [{"column": "id", "value": TENANT}]}]},
], "agent": {"cost_usd": 0.25, "usage": {}}}


def _runtime_or_skip():
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


@pytest.mark.sandbox
def test_postgres_benchmark_end_to_end_on_a_real_sandbox():
    _runtime_or_skip()
    result = bench.run(RANK, PROFILE, max_rows=120_000, scales=(1.0,), runs=1)
    assert result["engine"] == "postgres" and result["server_version"].startswith("17")
    events, tenants = result["scales"][0]["tables"]
    assert events["ok"] and events["rows"] == 120_000 and events["indexes"] == 5 and tenants["ok"] and tenants["rows"] == 400     # the profile's 400, not the floor of 1,000; the tenant fixture asks for 1 row here, so the unique id is not repeated
    stripped = " | ".join(events["stripped"])
    # what the bare server lacks is reported, not silently dropped
    assert "extension vector not installed" in stripped and "type vector not available" in stripped and "events_embedding" in stripped
    assert "CREATE TRIGGER" in stripped and "foreign key" in stripped and "check constraint" in stripped
    assert any(s.startswith("public.events: ") for s in result["stripped"])

    finding = result["scales"][0]["findings"][0]
    base = finding["baseline"]
    # the planner walks the created_at index backwards and throws away every row of another tenant until it has 20
    assert base["ok"] and base["result_rows"] == 20 and base["scans"][0]["index"] == "events_created_idx"
    assert base["read_rows"] > 2_000 and base["rows_removed"] > 2_000 and base["read_bytes"] == (base["shared_hit_blocks"] + base["shared_read_blocks"]) * 8192
    assert events["bytes_on_disk"] > events["heap_bytes"] > 10_000_000 and events["index_bytes"] > 0
    variants = finding["variants"]
    assert [v["verdict"] for v in variants] == ["win", "rejected", "failed", "rejected"], [(v["verdict"], v["reason"]) for v in variants]
    win = variants[0]["measurement"]
    assert win["read_bytes"] < base["read_bytes"] / 5 and win["read_rows"] < base["read_rows"] / 5
    assert any(s["index"] == "codecop_events_tenant_created" for s in win["scans"]) and variants[0]["storage_delta_bytes"] > 0
    assert "setup failed" in variants[2]["reason"] and "nope" in variants[2]["reason"]

    data = report.build_findings(RANK, PROFILE, result, {"repo": {"name": "demo"}, "summary": {"sites": 1}})
    f = data["findings"][0]
    assert f["status"] == "verified" and f["variants"][0]["new_order_by"] == ["tenant_id", "created_at DESC"]
    assert f["variants"][0]["new_index"]["name"] == "codecop_events_tenant_created" and f["variants"][0]["delivery"] == "migration"
    access = {a["table"]: a for a in f["access"]}
    assert {x["column"]: x["key"] for x in access["public.events"]["filters"]} == {"tenant_id": "skipped", "severity": "none", "status": "skipped"}
    assert next(i for i in access["public.events"]["indexes"] if i["name"] == "events_created_idx")["state"] == "sort"
    assert f["scan"]["nodes"][0]["node"] == "Index Scan" and f["scan"]["buffers"] == base["shared_hit_blocks"] + base["shared_read_blocks"]
    page = report.render_html(data)
    assert "Seq scan of events" in page and "events_open_idx" in page and "buffers" in page.lower() and "<script" not in page
    json.dumps(data)


def test_multi_engine_scan_gives_each_engine_its_own_directory(tmp_path):
    from rich.console import Console

    from codecop import multi
    inv = {"call_sites": [site(), site(id="c1", sql_hash="h3", engine="clickhouse", sql="SELECT a FROM logs FINAL", tables=["logs"]),
                          site(id="s1", sql_hash="h4", engine="sqlite")], "tables": []}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    # auto runs every engine with sites, SQLite beside the server engines too ([scan] auto_embedded)
    assert multi.pick("auto", inv) == (["clickhouse", "postgres", "sqlite"], {"clickhouse": 1, "postgres": 1, "sqlite": 1, "mongodb": 0})
    assert multi.pick("pg, clickhouse", inv)[0] == ["postgres", "clickhouse"]
    assert multi.versions("postgres=17, clickhouse=25.8", ["postgres", "clickhouse"]) == {"postgres": "17", "clickhouse": "25.8"}
    assert multi.versions("17", ["postgres"]) == {"postgres": "17"} and multi.versions("17", ["postgres", "clickhouse"]) == {}

    calls = []

    def run_one(**kw):
        calls.append((kw["engine"], kw["out"].name, kw["engine_version"], kw["resume"], kw["top"]))
        assert (kw["out"] / "inventory.json").exists()          # the shared inventory is visible in the engine's directory
        if kw["engine"] == "clickhouse":
            raise RuntimeError("no image")                      # one engine failing must not stop the other
        (kw["out"] / "findings.json").write_text(json.dumps({"engine_version": "17", "agent": {"cost_usd": 1.5}, "findings": [
            {"status": "verified"}, {"status": "unverified"}, {"status": "verified"}]}))

    # an engine that failed while the others produced results: the scan succeeds with a warning, their results kept
    multi.scan_engines(run_one, lambda **kw: None, path=tmp_path, out=tmp_path, out_dir=tmp_path, engine="auto", engine_version="postgres=17",
                       include=[], resume=True, offline=False, console=Console(quiet=True), options={"top": 3})
    assert calls == [("clickhouse", "clickhouse", None, True, 3), ("postgres", "postgres", "17", True, 3), ("sqlite", "sqlite", None, True, 3)]
    index = json.loads((tmp_path / "engines.json").read_text())["engines"]
    assert [(e["engine"], e["status"], e["stage"], e["findings"]) for e in index] == [("clickhouse", "failed", "discover", 0), ("postgres", "ok", "report", 3), ("sqlite", "ok", "report", 3)]
    assert index[1]["by_status"] == {"verified": 2, "unverified": 1} and index[1]["agent_cost_usd"] == 1.5
    assert not (tmp_path / "rank.json").exists()                # the single-engine layout at the top level is left alone


def test_merged_main_features_work_for_postgres(tmp_path):
    """Batched ranking, coverage and table-definition merging go through the engine, not through ClickHouse."""
    from codecop import coverage
    inv = {"repo": {"root": str(tmp_path)}, "tables": [], "call_sites": [
        site(origins=[{"kind": "http", "name": "GET /findings", "hops": 1}], role="app"),
        site(id="p2", sql_hash="h2", sql="SELECT count() FROM findings FINAL WHERE toDate(ts) = today()"),          # ClickHouse SQL, labelled postgres
        site(id="p3", sql_hash="h3", sql="SELECT id FROM findings WHERE id = $1 FOR UPDATE"),
        site(id="p4", sql_hash="h4", sql="SELECT 1 FROM pg_class WHERE relname = $1", tables=["pg_class"]),
        site(id="c1", sql_hash="h5", engine="clickhouse", sql="SELECT a FROM logs", tables=["logs"])]}
    plan = rank.plan(inv, "postgres", depth="all", batch_size=1)
    assert plan.select_sites == 1 and [c["id"] for c in plan.items] == ["p1"]
    assert rank.plan(inv, "postgres", depth="paths").select_sites == 1 and rank.plan(inv, "clickhouse", depth="all").select_sites == 1

    known = [{"name": "findings", "create_sql": "CREATE TABLE findings (id uuid PRIMARY KEY)"}]
    prompt = rank.build_prompt(inv, plan.batches[0], plan.select_sites, "postgres", "17", 5, known, (2, 3))
    assert "PostgreSQL 17" in prompt and "{name:type}" in prompt and "batch 2 of 3" in prompt          # the engine's prompt, in batch form
    assert "## Table definitions already established" in prompt and "CREATE TABLE findings (id uuid PRIMARY KEY)" in prompt
    assert "must appear in `rejected`, each exactly once" in prompt
    assert not [t for t in ("{known_definitions}", "{shortlist_note}", "{context}", "{shortlist_count}") if t in prompt]

    # coverage: the funnel counts the ranked engine's eligible sites, and each excluded site gets the engine's reason
    rank_data = {"engine": "postgres", "depth": "all", "paths": [], "shortlist": [{"id": "p1", "batch": 0}], "candidates": [],
                 "rejected": [{"id": "p1", "code": "already_cheap", "detail": ""}], "batches": [{"index": 0, "status": "done"}]}
    reasons = {s["id"]: coverage._reason(s, "postgres", []) for s in inv["call_sites"]}
    assert reasons == {"p1": "below_cutoff", "p2": "other_engine", "p3": "not_a_read", "p4": "no_table", "c1": "other_engine"}
    cov = coverage.compute(inv, rank_data, None, {})
    assert cov["engine"] == "postgres" and cov["ranked"]["select_sites"] == 1 and cov["ranked"]["examined_sites"] == 1
    assert {x["reason"]: x["sites"] for x in cov["not_examined"]} == {"other_engine": 2, "not_a_read": 1, "no_table": 1}
    assert coverage._reason(inv["call_sites"][0], "clickhouse", []) == "other_engine"

    # the same table from two batches: columns are merged, and so are the index and type statements of the scripts
    a = {"name": "public.findings", "inferred": False, "basis": "m1", "create_sql":
         "CREATE TYPE sev AS ENUM ('low', 'high'); CREATE TABLE public.findings (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, "
         "severity sev, UNIQUE (tenant_id, id)); CREATE INDEX findings_tenant ON public.findings (tenant_id)"}
    b = {"name": "findings", "inferred": True, "basis": "m2", "create_sql":
         "CREATE TYPE status AS ENUM ('open'); CREATE TABLE findings (id uuid, state status, created_at timestamptz); "
         "CREATE INDEX IF NOT EXISTS findings_created ON findings (created_at DESC); "
         "CREATE INDEX other_name_same_index ON findings USING btree (tenant_id)"}
    merged = rank.merge_definitions([a, b], "postgres")
    assert len(merged) == 1 and merged[0]["name"] == "findings" and merged[0]["inferred"]
    sql = merged[0]["create_sql"]
    t = pg_ddl.parse_definition(sql, "findings")
    assert set(t.columns) == {"id", "tenant_id", "severity", "state", "created_at"}
    assert {i.name for i in t.indexes} == {"findings_pkey", "findings_tenant_id_id_key", "findings_tenant", "findings_created"}
    stmts = pg_ddl.split_statements(sql)
    assert [pg_ddl.statement_kind(x) for x in stmts] == ["type", "type", "table", "index", "index"] and "status" in stmts[0]
    assert "other_name_same_index" not in sql and "1 index added" in merged[0]["basis"] and "2 columns added" in merged[0]["basis"]
    assert rank.merge_definitions([a], "postgres")[0]["create_sql"] == a["create_sql"]
    # ClickHouse keeps its own spelling rule
    assert rank.canonical_table("default.t") == "t" and rank.canonical_table("public.t") == "public.t"
    assert rank.canonical_table("public.t", "postgres") == "t" and rank.canonical_table('inv."Agents"', "postgres") == "inv.Agents"




def test_parallel_migrations_use_postgres_key_types_and_indexes(tmp_path):
    from codecop.discover import discover
    from codecop.loopschema import postgres_definition

    def write(folder, sql):
        path = tmp_path / folder / "01.sql"
        path.parent.mkdir(parents=True)
        path.write_text(sql)

    write("db/mysql", """
        CREATE TABLE events (id INT PRIMARY KEY, created TIMESTAMP, payload TEXT, extra INT);
        CREATE INDEX mysql_only ON events (created);
        CREATE TABLE orders (id INT PRIMARY KEY, name TEXT);
    """)
    write("db/postgres", """
        CREATE TABLE events (id SERIAL PRIMARY KEY, created BIGINT, payload JSONB);
        CREATE INDEX by_payload ON events (payload);
        ALTER TABLE events ADD COLUMN actor_id INTEGER;
    """)
    write("unrelated/postgres", "CREATE TABLE orders (id SERIAL PRIMARY KEY);")
    inventory = discover(tmp_path)
    events = postgres_definition(inventory, "events")
    assert "db/postgres/01.sql:2" in events["basis"]
    sql = events["create_sql"]
    assert '"id" integer GENERATED BY DEFAULT AS IDENTITY' in sql
    assert '"created" bigint' in sql and '"payload" jsonb' in sql and '"actor_id" integer' in sql
    assert 'INDEX ON "events" ("payload")' in sql and 'INDEX ON "events" ("created")' not in sql
    assert '"extra"' not in sql
    assert "IDENTITY" not in postgres_definition(inventory, "orders")["create_sql"]
