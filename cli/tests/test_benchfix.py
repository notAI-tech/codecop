"""Bench, the generators and the sandbox adapters: the cases each test exercises.

The fixtures are small and synthetic; tests marked `sandbox` start a real
container from an image that is already pulled and are skipped when there is no runtime or no image.
"""

import json
import subprocess

import pytest

from codecop import bench, cli, datagen, datagen_postgres, engines, rank, relations, report
from codecop.engines import pg_ddl
from codecop.engines.base import Measurement, SandboxError, find_runtime


def _runtime_or_skip(*images: str) -> str:
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    for image in images:
        if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode != 0:
            pytest.skip(f"{image} is not pulled")
    return rt


def m(**kw):
    return Measurement(ok=True, **{"read_rows": 1000, "read_bytes": 10_000, "result_rows": 5, "result_hash": "x", **kw})


# ---- the sandbox version ---------------------------------------------------------------------------------------


def test_a_scan_stops_before_the_agent_when_nothing_could_be_benchmarked_and_bench_exits_non_zero(tmp_path, monkeypatch):
    """When every table and every baseline fails, the scan stops before the agent and the exit code is not 0."""
    from typer.testing import CliRunner
    from test_rank_batches import FakeRunner, inventory, site

    out = tmp_path / "out"
    out.mkdir()
    inv = {**inventory([site(n, engine="postgres") for n in range(4)]), "repo": {"name": "demo"},
           "version_evidence": [{"engine": "postgres", "version": "9.5", "strength": "strong"}],
           "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": 4}]}
    (out / "inventory.json").write_text(json.dumps(inv))
    runner = FakeRunner()
    runner.billing_note = lambda: "fake billing"
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    monkeypatch.setattr(engines, "find_runtime", lambda: "fake")
    monkeypatch.setattr(engines, "image_ready", lambda *a, **k: (False, "manifest unknown"))
    args = ["rank", str(tmp_path), "--out", str(out), "--engine", "postgres", "--yes"]
    stopped = CliRunner().invoke(cli.app, args + ["--require-sandbox"], env={"COLUMNS": "300"})
    assert stopped.exit_code == 2 and runner.prompts == [] and not (out / "rank.json").exists(), stopped.output
    assert "No sandbox image" in stopped.output and "no agent stage is started" in " ".join(stopped.output.split())
    # with the image there: the run goes on, says which server it will be benchmarked on, and records it
    monkeypatch.setattr(engines, "image_ready", lambda *a, **k: (True, "local"))
    ran = CliRunner().invoke(cli.app, args + ["--require-sandbox"], env={"COLUMNS": "300"})
    text = " ".join(ran.output.split())
    assert ran.exit_code == 0 and "repository targets PostgreSQL 9.5; benchmarked on 12" in text and "Sandbox: PostgreSQL 12" in text, ran.output
    ranked = json.loads((out / "rank.json").read_text())
    assert (ranked["engine_version"], ranked["engine_version_requested"]) == ("12", "9.5") and ranked["engine_version_source"].startswith("discover")
    assert "PostgreSQL 12 (the benchmark sandbox; the repository itself targets 9.5" in runner.prompts[0]

    # bench: every table failed to build. bench.json is written, the command says so and exits 3
    (out / "profile.json").write_text(json.dumps({"tables": []}))
    empty = {"engine": "postgres", "engine_version": "12", "engine_version_requested": "9.5", "engine_version_note": "repository targets PostgreSQL 9.5; benchmarked on 12",
             "server_version": "12.22", "runtime": "fake", "duration_s": 1.0, "evidence_tier": "profile-based synthetic", "max_rows": 10, "limits": [],
             "scales": [{"fraction": 1.0, "tables": [{"name": "t0", "ok": False, "error": "boom"}],
                         "findings": [{"finding": c["finding"], "not_benchmarked": {"reason": "table_not_built", "tables": [{"table": "t0", "error": "boom"}],
                                                                                 "detail": "Not benchmarked: table t0 could not be built in the sandbox: boom"},
                                       "baseline": {"ok": False, "error": "Not benchmarked"}, "variants": []} for c in ranked["candidates"]]}]}
    empty["summary"] = bench.summary(empty)
    monkeypatch.setattr(bench, "run", lambda *a, **k: empty)
    benched = CliRunner().invoke(cli.app, ["bench", str(tmp_path), "--out", str(out)], env={"COLUMNS": "300"})
    assert benched.exit_code == cli.NOTHING_BENCHMARKED == 3 and (out / "bench.json").exists(), benched.output
    assert "Nothing could be benchmarked" in benched.output and "not benchmarked" in benched.output and "benchmarked on 12" in benched.output


# ---- verdicts ----------------------------------------------------------------------------------------------


def test_a_finding_whose_table_was_not_built_is_not_benchmarked(monkeypatch):
    """A table that fails to build is said as such, never as "no change: the baseline read nothing"."""
    class Sandbox:
        runtime, engine, floor_bytes, floor_rows = "fake", "clickhouse", 0, 0
        measured: list = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def server_version(self):
            return "25.8.1"

        def measure(self, sql, params=None, runs=1):
            self.measured.append(sql)
            return Measurement(ok=True, read_rows=10, read_bytes=100, result_rows=1, result_hash="h")

        def storage_bytes(self, tables, setup):
            return 0

        def apply_setup(self, statements):
            return None

        def undo_setup(self, statements):
            return None

    sb = Sandbox()
    monkeypatch.setattr(engines.ClickHouse, "sandbox", lambda self, *a, **k: sb)
    tables = [{"name": "spans", "ok": False, "error": "Code: 130. DB::Exception: Array does not start with '[' character"},
              {"name": "traces", "ok": True, "rows": 1000, "error": ""},
              {"name": "empty", "ok": False, "error": "no data profile for this table: left empty"}]
    monkeypatch.setattr(bench, "load_tables", lambda *a, **k: [dict(t) for t in tables])
    cand = lambda n, names: {"finding": n, "id": n.lower(), "tables": names, "baseline_sql": f"SELECT 1 FROM {names[0]}", "params": {},  # noqa: E731
                             "variants": [{"kind": "rewrite", "sql": f"SELECT 1 FROM {names[0]}", "setup_sql": []}]}
    rank = {"engine": "clickhouse", "engine_version": "25.8", "table_definitions": [],
            "candidates": [cand("Q-001", ["traces", "spans"]), cand("Q-002", ["traces"]), cand("Q-003", ["empty"])]}
    result = bench.run(rank, {"tables": []}, scales=(1.0,), runs=1)
    one, two, three = result["scales"][0]["findings"]
    assert one["not_benchmarked"]["reason"] == "table_not_built" and one["not_benchmarked"]["tables"][0]["table"] == "spans"
    assert not one["baseline"]["ok"] and one["variants"] == [] and "Array does not start with" in one["baseline"]["error"]
    assert two["baseline"]["ok"] and "not_benchmarked" not in two and three["not_benchmarked"]["tables"][0]["error"].startswith("no data profile")
    assert all("spans" not in sql and "empty" not in sql for sql in sb.measured), "a query on a table that was not built is never run"
    assert result["summary"] == {"candidates": 3, "benchmarked": 1, "not_benchmarked": 2, "baseline_failed": 0, "tables": 3,
                                 "tables_not_built": 2, "nothing_benchmarked": False}

    def candidate(n: str, names: list[str]) -> dict:
        return {**cand(n, names), "title": n, "severity": "high", "confidence": "high", "original_sql": "",
                "site": {"file": "a.py", "line": 1, "symbol": "f"}}

    full = {**rank, "candidates": [candidate(c["finding"], c["tables"]) for c in rank["candidates"]], "agent": {}, "shortlist": [], "rejected": []}
    data = report.build_findings(full, {"tables": []}, result)
    by = {f["finding"]: f for f in data["findings"]}
    assert by["Q-001"]["status"] == "failed" and by["Q-001"]["not_benchmarked"]["reason"] == "table_not_built"
    assert by["Q-001"]["summary"].startswith("Not benchmarked: table spans could not be built in the sandbox: Code: 130")
    assert by["Q-001"]["evidence_tier"] == "static only" and by["Q-002"]["status"] == "unverified"
    assert data["benchmark"] == {"candidates": 3, "benchmarked": 1, "not_benchmarked": 2, "baseline_failed": 0, "tables": 3, "tables_not_built": 2,
                                 "nothing_benchmarked": False}
    # the funnel: counted as candidates and as failed, not as benchmarked
    inv = {"summary": {"files_scanned": 1}, "repo": {}, "tables": [], "entry_points": [], "call_sites": [
        {"id": c["id"], "file": "a.py", "line": 1, "engine": "clickhouse", "statement": "select", "sql": c["baseline_sql"], "sql_hash": c["id"],
         "tables": c["tables"], "is_test": False, "role": "app", "flags": [], "resolution": "literal", "parse_ok": True, "origins": []}
        for c in full["candidates"]]}
    listed = {**full, "depth": "top", "batches": [{"index": 0, "status": "done"}],
              "shortlist": [{"id": c["id"], "file": "a.py", "line": 1, "batch": 0} for c in full["candidates"]]}
    funnel = report.build_findings(listed, {"tables": []}, result, inv)["coverage"]["ranked"]
    assert (funnel["candidates"], funnel["benchmarked"], funnel["not_benchmarked"], funnel["failed"]) == (3, 1, 2, 2)
    page = report.render_html(data)
    assert "Not benchmarked" in page and "could not be built in the sandbox" in page and "the baseline read nothing" not in page
    # nothing at all could be measured: the run says so, and the command exits non-zero on it
    monkeypatch.setattr(bench, "load_tables", lambda *a, **k: [{**t, "ok": False, "error": "boom"} for t in tables])
    assert bench.run(rank, {"tables": []}, scales=(1.0,), runs=1)["summary"]["nothing_benchmarked"]


def test_a_load_that_stops_the_server_for_memory_is_loaded_again_with_fewer_rows():
    """A table with wide String columns stopped the server at the largest scale and was loaded again with the
    same rows, so it stopped it again; each retry now halves the rows, and the table says it was measured smaller."""
    from codecop.engines.clickhouse import SandboxError

    class Sandbox:
        engine, copy_kinds, realism = "clickhouse", (), ()

        def __init__(self, fits: int):
            self.fits, self.tried = fits, []

        def create_table(self, definition):
            return []

        def column_types(self, name):
            return {"id": "UInt64", "payload": "String"}

        def insert_statements(self, name, rows, columns, types, **kw):
            self.tried.append(rows)
            return [str(rows)]

        def load(self, name, statements):
            if int(statements[0]) > self.fits:
                raise SandboxError("Sandbox not reachable: connection refused")

        def revive(self):
            return "out of memory"

        def execute(self, sql):
            return ""

        def finish_table(self, definition):
            return {}

        def table_stats(self, name):
            return {"rows": self.tried[-1] if self.tried else 0, "bytes_on_disk": 8192}

        def free_bytes(self):
            return 10 ** 12

    rank_data = {"engine": "clickhouse", "candidates": [], "table_definitions": [{"name": "t", "create_sql": "CREATE TABLE t (id UInt64) ENGINE = MergeTree ORDER BY id"}]}
    profile = {"tables": [{"name": "t", "rows": 40_000, "columns": [{"name": "id", "kind": "unique"}], "fixtures": []}]}
    sb = Sandbox(fits=12_000)
    got = bench.load_tables(sb, rank_data, profile, 40_000, 1.0, lambda m: None)[0]
    assert got["ok"] and sb.tried == [40_000, 20_000, 10_000] and got["rows"] == 10_000
    assert got["memory_scaled"]["basis"].startswith("the server ran out of memory") and got["memory_scaled"]["row_factor"] == 0.25
    # a server that stopped for another reason: once more with the same rows, then said
    sb = Sandbox(fits=0)
    sb.revive = lambda: "exit code 1"
    got = bench.load_tables(sb, rank_data, profile, 40_000, 1.0, lambda m: None)[0]
    assert not got["ok"] and sb.tried == [40_000, 40_000]


def test_a_kept_sandbox_loads_a_table_once_per_run_and_again_when_anything_it_depends_on_changed():
    class Sandbox:
        engine, copy_kinds, realism = "postgres", (), ()

        def __init__(self):
            self.created, self.loaded = [], {}

        def create_table(self, definition):
            self.created.append(definition["name"])
            return []

        def column_types(self, name):
            return {"id": "bigint"}

        def insert_statements(self, name, rows, columns, types, **kw):
            return ["INSERT"]

        def execute(self, sql):
            return ""

        def finish_table(self, definition):
            return {}

        def table_stats(self, name):
            return {"rows": 5000, "bytes_on_disk": 8192}

        def free_bytes(self):
            return 10 ** 12

    rank_data = {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "t", "create_sql": "CREATE TABLE t (id bigint)"}]}
    profile = {"tables": [{"name": "t", "rows": 5000, "columns": [{"name": "id", "kind": "unique"}], "fixtures": []}]}
    sb = Sandbox()
    first = bench.load_tables(sb, rank_data, profile, 5000, 1.0, lambda m: None)[0]
    again = bench.load_tables(sb, rank_data, profile, 5000, 1.0, lambda m: None)[0]
    assert sb.created == ["t"] and again["reused_from_earlier_run"] and again["rows"] == first["rows"]
    # another scale, another profile (a fit round), a fit reload: loaded again
    bench.load_tables(sb, rank_data, profile, 5000, 0.5, lambda m: None)
    changed = {"tables": [{**profile["tables"][0], "fixtures": [{"id": 1, "share": 0.1, "values": {"id": 7}}]}]}
    bench.load_tables(sb, rank_data, changed, 5000, 0.5, lambda m: None)
    bench.load_tables(sb, rank_data, changed, 5000, 0.5, lambda m: None, only={"t"}, keep_rows={"t": 2500})
    assert sb.created == ["t", "t", "t", "t"]
    # a sandbox that is not kept never reuses
    plain = Sandbox()
    del plain.loaded
    bench.load_tables(plain, rank_data, profile, 5000, 1.0, lambda m: None)
    bench.load_tables(plain, rank_data, profile, 5000, 1.0, lambda m: None)
    assert plain.created == ["t", "t"]


# ---- the equivalence check --------------------------------------------------------------------------------------


class _Hashes:
    """A sandbox that answers result_hash from a table: what each statement returns, and how often it was asked."""

    def __init__(self, answers: dict):
        self.answers, self.asked = answers, []

    def result_hash(self, sql, params=None):
        self.asked.append(sql)
        value = self.answers[sql]
        return value.pop(0) if isinstance(value, list) else value


def test_an_index_can_not_be_said_to_change_results():
    """`ORDER BY x LIMIT n` with ties is compared as a set where ties allow it, not rejected as "results differ"."""
    sql = "SELECT id FROM feeds WHERE due < now() ORDER BY due LIMIT 100"
    cand = {"finding": "Q-010", "baseline_sql": sql}
    index = {"kind": "index", "sql": sql, "setup_sql": ["CREATE INDEX i ON feeds (due)"], "same_results": True}
    base = m(result_hash="top-a", result_rows=100)
    # the rows before LIMIT are the same: the ordering has ties and the index breaks them differently
    sb = _Hashes({"SELECT id FROM feeds WHERE due < now()": "all"})
    cmp = bench.Comparison(sb, cand, base, {})
    variant = m(result_hash="top-b", result_rows=100, read_rows=130, read_bytes=900)
    pending = cmp.with_setup(index, variant)
    assert cmp.settle(index, variant, pending) == (True, bench.TIES) and len(sb.asked) == 2
    assert cmp.settle(index, m(result_hash="top-a", result_rows=100), {}) == (True, bench.ROWS)
    # the rows before LIMIT differ too, the baseline repeats itself, the text is the same and the setup is an index:
    # the data did not change, so this is not "results differ"
    sb = _Hashes({"SELECT id FROM feeds WHERE due < now()": ["all-1", "all-2"], sql: "top-a"})
    cmp = bench.Comparison(sb, cand, base, {})
    match, compared = cmp.settle(index, variant, cmp.with_setup(index, variant))
    assert match is None and compared == bench.PLAN_DEPENDENT
    assert bench.verdict(base, variant, True, False, match=match, why=compared.removeprefix("not compared: "))[0] == "mixed"
    # the baseline does not return the same rows twice: nothing can be compared with it
    sb = _Hashes({"SELECT id FROM feeds WHERE due < now()": ["all-1", "all-2"], sql: "top-other"})
    cmp = bench.Comparison(sb, cand, base, {})
    assert cmp.settle(index, variant, cmp.with_setup(index, variant)) == (None, bench.NOT_REPEATABLE)
    # a rewrite that returns other rows is still rejected, and so is a setup that rebuilds the data
    rewrite = {"kind": "rewrite", "sql": "SELECT id FROM feeds ORDER BY due LIMIT 100", "setup_sql": [], "same_results": True}
    sb = _Hashes({"SELECT id FROM feeds WHERE due < now()": "all", "SELECT id FROM feeds": "more", sql: "top-a"})
    cmp = bench.Comparison(sb, cand, base, {})
    assert cmp.settle(rewrite, variant, cmp.with_setup(rewrite, variant)) == (False, bench.ROWS)
    rekey = {"kind": "ordering_key", "sql": sql, "setup_sql": ["CREATE TABLE f2 AS feeds", "INSERT INTO f2 SELECT * FROM feeds"], "same_results": True}
    sb = _Hashes({"SELECT id FROM feeds WHERE due < now()": ["all-1", "all-2"], sql: "top-a"})
    cmp = bench.Comparison(sb, cand, base, {})
    assert cmp.settle(rekey, variant, cmp.with_setup(rekey, variant)) == (False, bench.ROWS)
    assert bench.access_path_only(["CREATE INDEX a ON t (x); CREATE STATISTICS s ON a, b FROM t", "ALTER TABLE t ADD PROJECTION p (SELECT * ORDER BY x)"])
    assert not bench.access_path_only([]) and not bench.access_path_only(["CREATE MATERIALIZED VIEW v AS SELECT 1"])
    # LIMIT without ORDER BY: only the row count can be compared, as before
    loose = bench.Comparison(_Hashes({}), {"baseline_sql": "SELECT id FROM feeds LIMIT 5"}, base, {})
    assert loose.settle({"sql": "SELECT id FROM feeds LIMIT 5", "same_results": True}, variant, {}) == (True, bench.ROWS_ONLY)


def test_the_clock_is_one_instant_for_a_baseline_and_its_variants():
    """With `inserted_at >= now() - interval '1 day'` a variant run a few seconds after the baseline would count other
    rows: the clock is one instant for both."""
    from codecop.engines.clickhouse import ClickHouseSandbox
    from codecop.engines.postgres import PostgresSandbox

    pg = PostgresSandbox("17", runtime="none")
    sql = "SELECT 'now()' AS label, x FROM t WHERE a >= now() - interval '1 day' AND d = CURRENT_DATE AND b < CURRENT_TIMESTAMP -- now()"
    assert pg.frozen(sql) == sql, "nothing is changed until the clock is frozen"
    pg.clock = "2026-11-28 10:00:00.123456+00"
    out = pg.frozen(sql)
    ts = "('2026-11-28 10:00:00.123456+00'::timestamptz)"
    assert out == f"SELECT 'now()' AS label, x FROM t WHERE a >= {ts} - interval '1 day' AND d = ({ts}::date) AND b < {ts} -- now()"
    assert pg.frozen("SELECT snow(), nowhere FROM t") == "SELECT snow(), nowhere FROM t"
    ch = ClickHouseSandbox("25.8", runtime="none")
    ch.clock = "2026-11-28 10:00:00.123456"
    out = ch.frozen("SELECT id FROM t WHERE ts >= now() - INTERVAL 1 DAY AND d = today() AND u > now64(9) AND y = yesterday() AND s = 'now()'")
    assert out == ("SELECT id FROM t WHERE ts >= toDateTime('2026-11-28 10:00:00', 'UTC') - INTERVAL 1 DAY AND d = toDate('2026-11-28') "
                   "AND u > toDateTime64('2026-11-28 10:00:00.123456', 9, 'UTC') AND y = (toDate('2026-11-28') - 1) AND s = 'now()'")


# ---- reading the definition --------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE "Tenant" (
    "id" BIGINT NOT NULL,
    "slug" TEXT NOT NULL,
    "plan" TEXT NOT NULL DEFAULT 'free' CHECK ("plan" IN ('free', 'pro')),
    "googleId" TEXT NOT NULL DEFAULT '',
    CONSTRAINT "Tenant_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "Tenant_slug_key" ON "Tenant" ("slug")
"""
PROJECT = """
CREATE TABLE "Project" (
    "id" BIGINT PRIMARY KEY,
    "tenantId" BIGINT NOT NULL REFERENCES "Tenant" ("id") ON DELETE CASCADE,
    "title" TEXT NOT NULL,
    "createdAt" TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX "Project_tenantId_idx" ON "Project" ("tenantId")
"""
TASK = """
CREATE TYPE "TaskStatus" AS ENUM ('OPEN', 'DONE');
CREATE TABLE "Task" (
    "id" BIGINT NOT NULL,
    "projectId" BIGINT NOT NULL,
    "tenantId" BIGINT NOT NULL,
    "status" "TaskStatus" NOT NULL DEFAULT 'OPEN',
    "shareCode" TEXT NOT NULL DEFAULT '',
    "priority" INTEGER NOT NULL,
    "dueAt" TIMESTAMPTZ NOT NULL,
    "note" TEXT,
    CONSTRAINT "Task_pkey" PRIMARY KEY ("id"),
    CONSTRAINT "Task_priority" CHECK ("priority" >= 1 AND "priority" <= 5),
    CONSTRAINT "Task_projectId_fkey" FOREIGN KEY ("projectId") REFERENCES "Project" ("id")
);
CREATE INDEX "Task_tenantId_projectId_idx" ON "Task" ("tenantId", "projectId")
"""


def test_foreign_keys_and_checks_are_read_from_the_definition():
    fks = pg_ddl.foreign_keys(PROJECT) + pg_ddl.foreign_keys(TASK)
    assert fks == [{"table": "Project", "columns": ["tenantId"], "parent": "Tenant", "parent_columns": ["id"]},
                   {"table": "Task", "columns": ["projectId"], "parent": "Project", "parent_columns": ["id"]}]
    alter = pg_ddl.foreign_keys('CREATE TABLE a (x int, y int); ALTER TABLE ONLY a ADD CONSTRAINT fk FOREIGN KEY (x, y) REFERENCES b(p, q) ON DELETE CASCADE')
    assert alter == [{"table": "a", "columns": ["x", "y"], "parent": "b", "parent_columns": ["p", "q"]}]
    assert pg_ddl.foreign_keys("CREATE TABLE a (x int REFERENCES b)")[0]["parent_columns"] == []
    checks = [c["expr"] for c in pg_ddl.check_constraints(SCHEMA) + pg_ddl.check_constraints(TASK)]
    assert checks == ['"plan" IN (\'free\', \'pro\')', '"priority" >= 1 AND "priority" <= 5']
    assert pg_ddl.check_domain(checks[0]) == {"column": "plan", "values": ["free", "pro"]}
    assert pg_ddl.check_domain(checks[1]) == {"column": "priority", "min": 1.0, "min_open": False, "max": 5.0, "max_open": False}
    assert pg_ddl.check_domain("(status)::text = ANY ((ARRAY['a'::character varying, 'b'::character varying])::text[])") == {"column": "status", "values": ["a", "b"]}
    assert pg_ddl.check_domain("char_length(code) <= 12") == {"column": "code", "max_length": 12}
    assert pg_ddl.check_domain("n > 0") == {"column": "n", "min": 0.0, "min_open": True}
    assert pg_ddl.check_domain("a < b") is None and pg_ddl.check_domain("x > 0 AND y > 0") is None
    assert pg_ddl.parse_definition(TASK, "Task").name == "Task" and "projectId" in pg_ddl.parse_definition(TASK, "Task").columns


def test_generated_values_respect_what_the_table_declares():
    """A constant NULL is never written to a NOT NULL column."""
    types = {"id": "bigint", "slug": "text", "plan": "text", "googleId": "text", "status": '"TaskStatus"', "priority": "integer"}
    meta = {"id": {"notnull": True, "unique_alone": True}, "slug": {"notnull": True, "unique_alone": True},
            "plan": {"notnull": True, "has_default": True, "default": "'free'::text"},
            "googleId": {"notnull": True, "has_default": True, "default": "''::text"},
            "status": {"notnull": True, "enum": ["OPEN", "DONE"]}, "priority": {"notnull": True}}
    cols = [{"name": "id", "kind": "unique"}, {"name": "slug", "kind": "categorical", "values": [{"value": "a", "weight": 1}]},
            {"name": "plan", "kind": "categorical", "values": [{"value": "free", "weight": 3}, {"value": "enterprise", "weight": 1}]},
            {"name": "googleId", "kind": "constant", "value": None},
            {"name": "status", "kind": "categorical", "values": [{"value": "OPEN", "weight": 1}, {"value": "ARCHIVED", "weight": 1}]},
            {"name": "priority", "kind": "int", "min": 0, "max": 9}]
    notes: list = []
    sql = datagen_postgres.insert_statements("Tenant", 100, cols, types, meta=meta, notes=notes, domains={
        "plan": [{"column": "plan", "values": ["free", "pro"]}], "priority": [{"column": "priority", "min": 1.0, "max": 5.0}]})[0]
    assert sql.startswith('INSERT INTO "Tenant" (')
    assert "COALESCE(CAST(NULL AS text), CAST((''::text) AS text)) AS \"googleId\"" in sql, "a NOT NULL column falls back to its default"
    assert "'ARCHIVED'" not in sql and "ARCHIVED" in " ".join(notes), "a value that is not a label of the enum is left out, and said"
    assert "IN ('free', 'pro')" in sql and "(ARRAY['free', 'pro'])" in sql, "a value outside a CHECK list is replaced by one of the list"
    assert "least(greatest(" in sql and "CAST(1 AS integer)" in sql and "CAST(5 AS integer)" in sql
    assert "unique on its own" in " ".join(notes) and "'slug_' || (number)::text" in sql, "a unique column gets a value per row"
    # without the table's facts nothing changes: the statement is the one the generator always wrote
    plain = datagen_postgres.insert_statements("t", 10, [{"name": "id", "kind": "unique"}], {"id": "bigint"}, batches=1)[0]
    assert plain == 'INSERT INTO "t" ("id") SELECT CAST((number) AS bigint) AS "id" FROM generate_series(0::bigint, 9::bigint) AS number ON CONFLICT DO NOTHING'


# ---- relations --------------------------------------------------------------------------------------------------

DEFINITIONS = [{"name": "Task", "create_sql": TASK}, {"name": "Project", "create_sql": PROJECT}, {"name": "Tenant", "create_sql": SCHEMA}]
STATED = {"column": "projectId", "parent_table": "Project", "parent_column": "id",
          "same_as_parent": [{"column": "tenantId", "parent_column": "tenantId"}], "basis": "a task is created inside its project (tasks.go:41)"}


def test_relations_come_from_declared_keys_and_from_the_profile():
    rank = {"engine": "postgres", "table_definitions": DEFINITIONS}
    only_declared = relations.resolve(rank, {"tables": []})
    assert [(r["table"], r["column"], r["parent"], r["same_as_parent"], r["source"]) for r in only_declared["relations"]] == [
        ("Task", "projectId", "Project", [], "declared foreign key"), ("Project", "tenantId", "Tenant", [], "declared foreign key")]
    assert only_declared["order"] == ["Tenant", "Project", "Task"], "parents are loaded before their children"
    profile = {"tables": [{"name": "Task", "relations": [STATED, {"column": "nope", "parent_table": "Project", "parent_column": "id"},
                                                         {"column": "id", "parent_table": "Task", "parent_column": "id"},
                                                         {"column": "tenantId", "parent_table": "Billing", "parent_column": "id"}]},
                          {"name": "Tenant", "relations": [{"column": "id", "parent_table": "Task", "parent_column": "tenantId"}]}]}
    both = relations.resolve(rank, profile)
    task = next(r for r in both["relations"] if r["table"] == "Task")
    assert task["same_as_parent"] == [{"column": "tenantId", "parent_column": "tenantId"}]
    assert task["source"] == "declared foreign key + data profile" and "tasks.go:41" in task["basis"]
    reasons = sorted(s["reason"].split(":")[0] for s in both["skipped"])
    assert reasons == ["Task already depends on Tenant", "column nope is not in the table definition", "table Billing is not one of the sandbox's tables",
                       "the table refers to itself"]
    assert relations.descendants(both["relations"], {"Tenant"}) == {"Tenant", "Project", "Task"}
    composite = relations.resolve({"engine": "postgres", "table_definitions": [
        {"name": "runs", "create_sql": "CREATE TABLE runs (tenant_id uuid, id bigint, PRIMARY KEY (tenant_id, id))"},
        {"name": "steps", "create_sql": "CREATE TABLE steps (tenant_id uuid, run_id bigint, FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id))"}]}, None)
    assert composite["relations"][0]["column"] == "run_id" and composite["relations"][0]["same_as_parent"] == [{"column": "tenant_id", "parent_column": "tenant_id"}]
    # ClickHouse has no declared keys: the profile is the only source
    ch = relations.resolve({"engine": "clickhouse", "table_definitions": [
        {"name": "traces", "create_sql": "CREATE TABLE traces (id String, workspace_id String) ENGINE = MergeTree ORDER BY id"},
        {"name": "spans", "create_sql": "CREATE TABLE spans (id String, trace_id String, workspace_id String) ENGINE = MergeTree ORDER BY id"}]},
        {"tables": [{"name": "spans", "relations": [{"column": "trace_id", "parent_table": "traces", "parent_column": "id",
                                                     "same_as_parent": [{"column": "workspace_id", "parent_column": "workspace_id"}]}]}]})
    assert ch["order"] == ["traces", "spans"] and ch["relations"][0]["source"] == "data profile"


def _profile() -> dict:
    return {"tables": [
        {"name": "Task", "rows": 60_000, "rows_basis": "", "rows_confidence": "low", "relations": [STATED], "columns": [
            {"name": "id", "kind": "unique"},
            {"name": "projectId", "kind": "key", "distinct": 9_000_000, "distribution": "uniform"},     # more projects than exist
            {"name": "tenantId", "kind": "key", "distinct": 200, "distribution": "skewed", "pinned": [{"value": "7", "share": 0.05}]},
            {"name": "status", "kind": "categorical", "values": [{"value": "OPEN", "weight": 3}, {"value": "DONE", "weight": 1}, {"value": "LOST", "weight": 1}]},
            {"name": "shareCode", "kind": "constant", "value": None},
            {"name": "priority", "kind": "int", "min": 0, "max": 9},
            {"name": "dueAt", "kind": "timestamp", "days_back": 0.02},                                   # half an hour: many equal seconds
            {"name": "note", "kind": "expr", "sql": "repeat(md5(number::text), number % 3)"}],
         "fixtures": [{"id": "Q-001+Q-002", "share": 0.05, "min_rows": 50, "values": [{"column": "tenantId", "value": "7"}]}]},
        {"name": "Project", "rows": 4_000, "rows_basis": "", "rows_confidence": "low", "columns": [
            {"name": "id", "kind": "unique"},
            {"name": "tenantId", "kind": "key", "distinct": 5_000, "distribution": "uniform", "pinned": [{"value": "7", "share": 0.02}]},
            {"name": "title", "kind": "text", "avg_len": 20}],
         "fixtures": [{"id": "Q-001+Q-002", "share": 0.02, "min_rows": 5, "values": [{"column": "tenantId", "value": "7"}]}]},
        {"name": "Tenant", "rows": 300, "rows_basis": "", "rows_confidence": "low", "columns": [
            {"name": "id", "kind": "unique"},
            {"name": "slug", "kind": "categorical", "values": [{"value": "acme", "weight": 1}]},        # unique: one value would keep one row
            {"name": "plan", "kind": "categorical", "values": [{"value": "free", "weight": 3}, {"value": "enterprise", "weight": 1}]},
            {"name": "googleId", "kind": "constant", "value": None}], "fixtures": []}]}


COUNTS = ('SELECT p."id", (SELECT count(*) FROM "Task" t WHERE t."projectId" = p."id"{extra}) AS tasks '
          'FROM "Project" p WHERE p."tenantId" = {tenant:bigint}')
LATEST = ('SELECT "id", "dueAt" FROM "Task" WHERE "tenantId" = {tenant:bigint} AND "dueAt" >= now() - interval \'1 day\' '
          'ORDER BY "dueAt" DESC LIMIT 20')


def _rank(version: str = "17") -> dict:
    site = {"file": "tasks.go", "line": 41, "symbol": "List", "sink": "", "resolution": "literal", "flags": [], "sql_hash": "h",
            "same_sql_sites": 1, "score": 1.0}
    common = {"severity": "high", "confidence": "high", "params": {"tenant": "7"}, "site": site, "original_sql": "", "causes": []}
    return {"engine": "postgres", "engine_version": version, "agent": {}, "shortlist": [], "rejected": [], "table_definitions": DEFINITIONS,
            "candidates": [
                {**common, "finding": "Q-001", "id": "c1", "title": "per-project task counts", "tables": ["Project", "Task"],
                 "baseline_sql": COUNTS.replace("{extra}", ""),
                 "variants": [{"kind": "rewrite", "change": "add the tenant, so the (tenantId, projectId) index applies", "setup_sql": [],
                               "sql": COUNTS.replace("{extra}", ' AND t."tenantId" = p."tenantId"'), "same_results": True}]},
                {**common, "finding": "Q-002", "id": "c2", "title": "latest tasks of a tenant", "tables": ["Task"], "baseline_sql": LATEST,
                 "variants": [{"kind": "index", "change": "index in sort order", "sql": LATEST, "same_results": True,
                               "setup_sql": ['CREATE INDEX codecop_task_due ON "Task" ("tenantId", "dueAt" DESC)']}]}]}


# ---- ClickHouse ---------------------------------------------------------------------------------------------------

def test_a_scalar_for_a_container_column_becomes_an_element_of_it():
    """A scalar generated for an Array or Map column becomes an element of it."""
    types = {"tags": "Array(String)", "markers": "Map(String, String)", "doc": "JSON", "counts": "Map(LowCardinality(String), Array(Int64))"}
    cols = [{"name": "tags", "kind": "text", "avg_len": 40}, {"name": "markers", "kind": "text", "avg_len": 10},
            {"name": "doc", "kind": "key", "distinct": 5}, {"name": "counts", "kind": "int", "min": 0, "max": 9}]
    fixtures = [{"id": "Q-015", "share": 0.01, "min_rows": 2, "values": [
        {"column": "markers", "value": "{'event_id':'e1','alert_id':'a1'}"}, {"column": "tags", "value": '["x", "y"]'}]}]
    placed = datagen.place_fixtures([{"fixtures": fixtures}])
    sql = datagen.insert_statements("alert_logs", 100, cols, types, realism=(), fixtures=fixtures, placed=placed)[0]
    assert "CAST([randomPrintableASCII(40)] AS Array(String))" in sql
    assert "map(CAST('v' AS String), CAST(randomPrintableASCII(10) AS String))" in sql
    assert "map(CAST('v' AS LowCardinality(String)), CAST([" in sql and "'{\"v\":\"'" in sql
    assert "CAST(map(CAST('event_id' AS String), CAST('e1' AS String), CAST('alert_id' AS String), CAST('a1' AS String)) AS Map(String, String))" in sql
    assert "[CAST('x' AS String), CAST('y' AS String)]" in sql and "CAST('{" not in sql
    assert datagen.value_expr("plain", "Array(String)") == "[CAST('plain' AS String)]" and datagen.value_expr("[]", "Array(String)") == "[]"
    assert datagen.value_expr("oops", "Map(String, String)") == "CAST(map() AS Map(String, String))"
    assert "rand64" not in sql and "randCanonical" not in sql and "cityHash64(number, " in sql, "values depend on the row number only"
    again = datagen.insert_statements("alert_logs", 100, cols, types, realism=(), fixtures=fixtures, placed=placed)
    assert again[0] == sql and again[1].split(" FROM numbers(")[0] == sql.split(" FROM numbers(")[0], "the same in every batch and on every run"


# ---- rank: resume, cost, labels, what an earlier run found ---------------------------------------------------


# ---- an `already_cheap` the access analysis does not support --------------------------------------------------------

def test_already_cheap_is_checked_against_the_computed_access():
    """An "already cheap: PK lookups" the access analysis does not support goes to the benchmark."""
    tasks = ("CREATE TABLE v1_tasks_olap (tenant_id UUID NOT NULL, id BIGINT NOT NULL, inserted_at TIMESTAMPTZ NOT NULL, readable_status TEXT NOT NULL, "
             "workflow_id UUID NOT NULL, PRIMARY KEY (inserted_at, id, readable_status)) PARTITION BY RANGE (inserted_at); "
             "CREATE INDEX v1_tasks_olap_workflow_id_idx ON v1_tasks_olap (tenant_id, workflow_id)")
    sql = ("SELECT DISTINCT ON (t.external_id) dt.dag_id FROM v1_lookup_table_olap lt JOIN v1_dag_to_task_olap dt ON lt.dag_id = dt.dag_id "
           "JOIN v1_tasks_olap t ON (t.tenant_id, t.id, t.inserted_at) = (lt.tenant_id, dt.task_id, dt.task_inserted_at) "
           "WHERE lt.external_id = ANY($1::uuid[]) AND lt.tenant_id = $2::uuid ORDER BY t.external_id, t.inserted_at DESC")
    from codecop import access_postgres
    access = access_postgres.table_access(tasks, "v1_tasks_olap", sql, None)
    assert {f["column"]: f["op"] for f in access["filters"]} == {"tenant_id": "join", "id": "join", "inserted_at": "join"}, "a row comparison is one equality per position"
    assert {ix["name"]: ix["used_columns"] for ix in access["indexes"]} == {"v1_tasks_olap_pkey": 2, "v1_tasks_olap_workflow_id_idx": 1}
    ranked = {"engine": "postgres", "table_definitions": [{"name": "v1_tasks_olap", "create_sql": tasks}],
              "rejected": [{"id": "a8", "code": "already_cheap", "detail": "PK lookups on lookup table, dag_to_task, tasks"},
                           {"id": "b9", "code": "already_cheap", "detail": "point lookup"}, {"id": "c1", "code": "small_table", "detail": ""}]}
    inv = {"call_sites": [{"id": "a8", "sql": sql, "tables": ["v1_lookup_table_olap", "v1_dag_to_task_olap", "v1_tasks_olap"]},
                          {"id": "b9", "sql": "SELECT id FROM v1_tasks_olap WHERE inserted_at >= $1 AND id = $2", "tables": ["v1_tasks_olap"]},
                          {"id": "c1", "sql": "SELECT 1 FROM v1_tasks_olap", "tables": ["v1_tasks_olap"]}]}
    audit = rank.audit_rejections(ranked, inv)
    assert set(audit) == {"a8", "b9"} and audit["b9"] == {"reasons": [], "checked": ["v1_tasks_olap"]}, "a lookup that names the partition is left alone"
    partitioned, competing = audit["a8"]["reasons"]
    assert partitioned.startswith("v1_tasks_olap is partitioned by RANGE (inserted_at) and the query gives the partition key only through a join")
    assert "reached by joins only and 2 indexes can serve them (v1_tasks_olap_pkey, v1_tasks_olap_workflow_id_idx)" in competing
    full = {**ranked, "engine_version": "17", "agent": {}, "shortlist": [{"id": "a8", "file": "olap.sql.go", "line": 633}], "candidates": []}
    listed = {**inv, "call_sites": [{**c, "file": "olap.sql.go"} for c in inv["call_sites"]], "summary": {}, "repo": {}}
    data = report.build_findings(full, None, None, listed)
    flagged = next(r for r in data["rejected_by_agent"] if r["id"] == "a8")
    assert flagged["unconfirmed"] == audit["a8"]["reasons"] and "unconfirmed" not in next(r for r in data["rejected_by_agent"] if r["id"] == "c1")
    assert "not confirmed by the computed access analysis" in report.render_html(data)


# ---- labels, and what an inventory-only upload says ----------------------------------------------------------


def test_doctor_reports_the_supported_versions_and_what_a_repository_runs_on(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    import shutil

    if not shutil.which("podman") and not shutil.which("docker"):
        pytest.skip("no container runtime installed")
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({"version_evidence": [
        {"engine": "postgres", "version": "9.5", "strength": "strong"}, {"engine": "clickhouse", "version": "26.3.62.3", "strength": "strong"}]}))
    result = CliRunner().invoke(cli.app, ["doctor", str(tmp_path)], env={"COLUMNS": "400"})
    text = " ".join(result.output.split())
    assert "Supported: 12 and newer, tested up to 18; default 17" in text and "Supported: 24.8 and newer, tested up to 26.6; default 25.8" in text
    if "PostgreSQL for this repository" in text:        # a runtime is running
        assert "targets 9.5 (discover: the repository's own files); benchmarked on 12, image docker.io/library/postgres:12" in text
        assert "Repository targets PostgreSQL 9.5; benchmarked on 12" in text
        assert "targets 26.3.62.3 (discover: the repository's own files); benchmarked on 26.3.62.3, image docker.io/clickhouse/clickhouse-server:26.3.62.3" in text


