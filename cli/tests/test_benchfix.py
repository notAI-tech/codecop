"""Bench, the generators and the sandbox adapters: the cases each test exercises.

The fixtures are small and synthetic; tests marked `sandbox` start a real
container from an image that is already pulled and are skipped when there is no runtime or no image.
"""

import json
import subprocess
from pathlib import Path

import pytest

from codecop import bench, cli, datagen, datagen_postgres, engines, rank, relations, report
from codecop.engines import pg_ddl
from codecop.engines.base import Measurement, SandboxError, find_runtime, split_limit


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

def test_an_older_or_unknown_version_gets_the_nearest_supported_one_and_says_so():
    """A repository that names PostgreSQL 9.5: the sandbox version is one that has `a.attidentity` and the settings used."""
    pg, ch = engines.get("postgres"), engines.get("clickhouse")
    old = pg.resolve_version("9.5", "discover")
    assert old["version"] == "12" and old["changed"] and old["reason"] == "older" and old["image"] == "docker.io/library/postgres:12"
    assert old["note"].startswith("repository targets PostgreSQL 9.5; benchmarked on 12")
    same = pg.resolve_version("15.6")
    assert same["version"] == "15.6" and not same["changed"] and same["note"] == "" and same["image"].endswith(":15.6")
    assert pg.resolve_version("16-alpine")["version"] == "16-alpine"                 # an image tag the repository uses is kept
    none, odd = pg.resolve_version(""), pg.resolve_version("latest")
    assert none["version"] == "17" and none["reason"] == "none" and "no PostgreSQL version is known" in none["note"]
    assert odd["version"] == "17" and odd["reason"] == "unreadable" and "'latest'" in odd["note"]
    newer = pg.resolve_version("42")
    assert newer["version"] == "42" and newer["reason"] == "newer" and "newer than the newest version CodeCop was tested with" in newer["note"]
    assert ch.resolve_version("22.3")["version"] == "24.8" and ch.resolve_version("26.3.62.3")["version"] == "26.3.62.3"
    assert ch.doctor_image == "docker.io/clickhouse/clickhouse-server:25.8" and pg.doctor_image == "docker.io/library/postgres:17"
    assert "12 and newer" in pg.supported_text() and "default 17" in pg.supported_text()
    fallback = pg.fallback_version(newer, "manifest unknown")
    assert fallback["version"] == "17" and fallback["reason"] == "no_image" and "is not available (manifest unknown)" in fallback["note"]


def test_the_image_is_checked_before_anything_is_paid_for(monkeypatch):
    calls = []

    def ready(image, runtime=None, pull=True, log=lambda msg: None):
        calls.append(image)
        return (image.endswith(":17"), "local" if image.endswith(":17") else "manifest unknown")

    monkeypatch.setattr(engines, "image_ready", ready)
    monkeypatch.setattr(engines, "find_runtime", lambda: "fake")
    plan = engines.sandbox_plan("postgres", "42", "discover")
    assert calls == ["docker.io/library/postgres:42", "docker.io/library/postgres:17"]
    assert plan["image_ok"] and plan["version"] == "17" and plan["requested"] == "42" and plan["reason"] == "no_image"
    monkeypatch.setattr(engines, "image_ready", lambda *a, **k: (False, "no network"))
    assert not engines.sandbox_plan("postgres", "9.5")["image_ok"]
    assert not engines.sandbox_plan("mysql", "8")["image_ok"]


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

def test_a_ratio_is_never_printed_against_a_zero_or_tiny_baseline():
    """A ratio against a baseline that read nothing ("9000000% of the bytes") is never printed."""
    base = m(read_rows=0, read_bytes=16_384, result_rows=0)
    verdict, reason = bench.verdict(base, m(read_rows=0, read_bytes=2_848_260_096, result_rows=0), True, False, 131_072, 200)
    assert verdict == "slower" and "%" not in reason
    assert reason == "reads 0 rows and 2.8 GB; the baseline read 0 rows and 16.4 kB"
    # a real share is still a share
    assert bench.verdict(m(), m(read_rows=170, read_bytes=2300), True, False)[1] == "reads 17% of the rows and 23% of the bytes"
    # above ten times the baseline the two figures are given, not "2000%"
    assert bench.verdict(m(), m(read_rows=20_000, read_bytes=200_000_000), True, False) == (
        "slower", "reads 20.0K rows and 200.0 MB; the baseline read 1.0K rows and 10.0 kB")
    nothing = bench.verdict(m(read_rows=0, read_bytes=0, result_rows=0), m(read_rows=0, read_bytes=0, result_rows=0), True, False)
    assert nothing[0] == "no_change" and "%" not in nothing[1]
    # sameness that could not be decided is neither a win nor a rejection
    undecided = bench.verdict(m(), m(read_rows=100, read_bytes=900, result_hash="y"), True, False, match=None, why="the baseline is not repeatable")
    assert undecided[0] == "mixed" and "not shown to return the same rows: the baseline is not repeatable" in undecided[1]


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


def test_a_table_that_holds_nothing_or_a_sliver_of_its_rows_is_not_built():
    """A load that "worked" and left an empty table (every row rejected by a unique key) was a table like any other."""
    class Sandbox:
        engine, copy_kinds, realism = "postgres", (), ()

        def __init__(self, kept: int):
            self.kept = kept

        def create_table(self, definition):
            return []

        def column_types(self, name):
            return {"id": "bigint", "slug": "text"}

        def insert_statements(self, name, rows, columns, types, **kw):
            return ["INSERT"]

        def execute(self, sql):
            return ""

        def finish_table(self, definition):
            return {}

        def table_stats(self, name):
            return {"rows": self.kept, "bytes_on_disk": 8192}

        def free_bytes(self):
            return 10 ** 12

    rank_data = {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "t", "create_sql": "CREATE TABLE t (id bigint, slug text)"}]}
    profile = {"tables": [{"name": "t", "rows": 5000, "columns": [{"name": "id", "kind": "unique"}], "fixtures": []}]}
    logs: list = []
    empty, sliver, whole, most = (bench.load_tables(Sandbox(kept), rank_data, profile, 5000, 1.0, logs.append)[0] for kept in (0, 40, 5000, 4000))
    assert not empty["ok"] and empty["error"].startswith("the load produced no rows")
    assert not sliver["ok"] and sliver["error"].startswith("the load kept 40 of 5,000 generated rows") and sliver["rows_lost"] == 4960
    assert whole["ok"] and "rows_lost" not in whole and most["ok"] and most["rows_lost"] == 1000, "some loss is said, not refused"
    lenient = bench.load_tables(Sandbox(40), rank_data, profile, 5000, 1.0, logs.append, min_kept_share=0.001)[0]
    assert lenient["ok"], "the threshold is a setting"
    blocked = bench.blocked_by({"tables": ["T"]}, [sliver])
    assert blocked["reason"] == "table_not_built" and blocked["detail"].startswith("Not benchmarked: table t could not be built in the sandbox: the load kept 40")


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


def test_settled_groups_are_measured_at_the_largest_scale_only():
    by_name = {"small": {"rows": 300}, "real": {"rows": 11_112}, "big": {"rows": 5_000_000}}
    real = {"real": {"rows": 11_112}}
    # 300 rows: 1,000 (the floor) at both scales; 11,112 real rows fit the largest scale: both settle
    assert bench.settled_why({"findings": {"Q-1"}, "tables": {"small"}}, by_name, {"small": 1000}, real, 2_000_000, 1.0, 1000, 2.0) == "same_rows"
    assert bench.settled_why({"findings": {"Q-1"}, "tables": {"real"}}, by_name, {"real": 1111}, real, 2_000_000, 1.0, 1000, 2.0) == "real_row_count"
    # a table that grows: measured at both
    assert bench.settled_why({"findings": {"Q-1"}, "tables": {"real", "big"}}, by_name, {"real": 1111, "big": 200_000}, real, 2_000_000, 1.0, 1000, 2.0) == ""


# ---- the equivalence check --------------------------------------------------------------------------------------

def test_the_outermost_limit_is_found_and_nothing_else():
    cut = split_limit("SELECT a FROM t WHERE x = 'LIMIT 3' ORDER BY a DESC, b LIMIT {limit:int} OFFSET {o:int}")
    assert cut == {"sql": "SELECT a FROM t WHERE x = 'LIMIT 3'", "order_by": "order by a desc, b", "has_order": True}
    assert split_limit("SELECT a FROM t LIMIT 5") == {"sql": "SELECT a FROM t", "order_by": "", "has_order": False}
    assert split_limit("WITH c AS (SELECT * FROM t ORDER BY z LIMIT 3) SELECT * FROM c") is None
    assert split_limit("SELECT a, row_number() OVER (ORDER BY b) FROM t") is None
    assert split_limit("(SELECT a FROM t LIMIT 3) UNION ALL (SELECT a FROM u)") is None
    by = split_limit("SELECT a FROM t LIMIT 1 BY a ORDER BY b LIMIT 10 SETTINGS max_threads = 1")
    assert by["sql"] == "SELECT a FROM t LIMIT 1 BY a SETTINGS max_threads = 1" and by["order_by"] == "order by b"
    assert split_limit("SELECT a FROM t ORDER BY b OFFSET 5 ROWS FETCH FIRST 3 ROWS ONLY")["sql"] == "SELECT a FROM t"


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


@pytest.mark.sandbox
def test_postgres_keeps_names_constraints_and_relations_and_verifies_a_correct_rewrite():
    """A quoted mixed-case table name is kept as written; rows related through a key agree on the tenant, so a correct
    rewrite is not rejected as "results differ"."""
    _runtime_or_skip("docker.io/library/postgres:17")
    result = bench.run(_rank(), _profile(), max_rows=60_000, scales=(1.0,), runs=1, realism=())
    task, project, tenant = result["scales"][0]["tables"]
    assert [t["name"] for t in (task, project, tenant)] == ["Task", "Project", "Tenant"] and all(t["ok"] for t in (task, project, tenant)), (
        [(t["name"], t["error"]) for t in (task, project, tenant)])
    assert task["rows"] == 60_000 and project["rows"] == 4_000 and tenant["rows"] == 300, \
        "the unique slug no longer collapses the table (300 rows: the profile's count, never raised to the 1,000-row floor)"
    assert task["indexes"] == 2 and tenant["indexes"] == 2, "indexes of a quoted table are counted"
    assert any("unique on its own" in n for n in tenant["generator_notes"]) and any("LOST" in n for n in task["generator_notes"])
    assert any("repeat(text, bigint)" in s for s in task["stripped"]), "the profile's expression got the overload it needed, and it is said"
    assert {c["check"]: c["violations"] for c in task["checks"]} == {'"priority" >= 1 AND "priority" <= 5': 0}
    assert tenant["checks"][0]["violations"] == 0 and tenant["checks"][0]["generated_for"]
    rel = task["relations"][0]
    assert rel["enforced"] and rel["column"] == "projectId" and rel["parent"] == "Project" and rel["checked"] == 60_000
    assert rel["orphans"] == 0 and rel["mismatched"] == 0 and rel["same_as_parent"] == [{"column": "tenantId", "parent_column": "tenantId"}]
    assert project["relations"][0]["orphans"] == 0 and project["relations"][0]["source"] == "declared foreign key"

    counts, latest = result["scales"][0]["findings"]
    assert counts["baseline"]["ok"] and counts["baseline"]["result_rows"] >= 5, counts["baseline"]["error"]
    rewrite = counts["variants"][0]
    assert rewrite["results_match"] is True and rewrite["verdict"] == "win", (rewrite["verdict"], rewrite["reason"])
    index = latest["variants"][0]
    assert latest["baseline"]["result_rows"] == 20 and index["results_match"] is True, (index["verdict"], index["reason"], index["compared"])
    assert index["verdict"] != "rejected" and result["scales"][0]["clock"]
    assert result["summary"]["benchmarked"] == 2 and result["engine_version"] == "17" and result["engine_version_note"] == ""

    data = report.build_findings(_rank(), _profile(), result)
    assert {f["finding"]: f["status"] for f in data["findings"]}["Q-001"] == "verified"
    kept = {(i["table"], i["column"]): i for i in data["invariants"]}
    assert kept[("Task", "projectId")]["enforced"] and kept[("Task", "projectId")]["source"] == "declared foreign key + data profile"
    page = report.render_html(data)
    assert "Invariants the generated data keeps" in page and "is that row's" in page and "60,000 rows checked, 0 break it" in page


@pytest.mark.sandbox
def test_without_the_stated_dependency_the_same_rewrite_is_rejected():
    """The control for the test above: the declared key alone makes projectId exist, not the tenant agree."""
    _runtime_or_skip("docker.io/library/postgres:17")
    profile = _profile()
    profile["tables"][0]["relations"] = []
    result = bench.run(_rank(), profile, max_rows=60_000, scales=(1.0,), runs=1, realism=())
    task = result["scales"][0]["tables"][0]
    assert task["relations"][0]["orphans"] == 0 and task["relations"][0]["same_as_parent"] == []
    assert result["scales"][0]["findings"][0]["variants"][0]["verdict"] == "rejected"


@pytest.mark.sandbox
def test_the_oldest_supported_postgres_runs_the_whole_benchmark():
    """A version older than the oldest the sandbox supports (9.5) runs on the oldest supported one (12)."""
    _runtime_or_skip("docker.io/library/postgres:12")
    rank = _rank("9.5")
    result = bench.run(rank, _profile(), max_rows=20_000, scales=(1.0,), runs=1, realism=())
    assert result["engine_version"] == "12" and result["engine_version_requested"] == "9.5" and result["server_version"].startswith("12.")
    assert result["engine_version_note"].startswith("repository targets PostgreSQL 9.5; benchmarked on 12")
    assert result["limits"][0].startswith("Repository targets PostgreSQL 9.5; benchmarked on 12")
    assert all(t["ok"] for t in result["scales"][0]["tables"]), [(t["name"], t["error"]) for t in result["scales"][0]["tables"]]
    assert all(f["baseline"]["ok"] for f in result["scales"][0]["findings"]), [f["baseline"]["error"] for f in result["scales"][0]["findings"]]
    data = report.build_findings(rank, _profile(), result)
    assert data["engine_version"] == "12" and data["engine_version_requested"] == "9.5"
    assert "repository targets PostgreSQL 9.5; benchmarked on 12" in report.render_html(data)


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


CH_TRACES = """CREATE TABLE traces (id String, workspace_id String, project_id String, created_at DateTime64(6, 'UTC') DEFAULT now64(6),
    tags Array(String) DEFAULT [], usage Map(String, Int64), meta JSON) ENGINE = ReplacingMergeTree(created_at) ORDER BY (workspace_id, project_id, id)"""
CH_SPANS = """CREATE TABLE spans (id String, trace_id String, workspace_id String, project_id String, name String,
    started_at DateTime64(6, 'UTC'), tags Array(String) DEFAULT []) ENGINE = MergeTree ORDER BY (workspace_id, trace_id, id)"""
CH_BY_NAME = "SELECT id, name FROM spans WHERE workspace_id = {ws:String} AND started_at >= now() - INTERVAL 30 DAY ORDER BY started_at DESC LIMIT 25"
CH_JOIN = ("SELECT count() AS spans, uniqExact(s.trace_id) AS traces FROM spans s INNER JOIN traces t ON t.id = s.trace_id{extra} "
           "WHERE s.workspace_id = {ws:String}")


def _ch_rank() -> dict:
    site = {"file": "spans.py", "line": 7, "symbol": "find", "sink": "", "resolution": "literal", "flags": [], "sql_hash": "h", "same_sql_sites": 1, "score": 1.0}
    common = {"severity": "high", "confidence": "high", "params": {"ws": "acme"}, "site": site, "original_sql": "", "causes": []}
    return {"engine": "clickhouse", "engine_version": "25.8", "agent": {}, "shortlist": [], "rejected": [],
            "table_definitions": [{"name": "spans", "create_sql": CH_SPANS}, {"name": "traces", "create_sql": CH_TRACES}],
            "candidates": [
                {**common, "finding": "Q-001", "id": "c1", "title": "spans joined to their traces", "tables": ["spans", "traces"],
                 "baseline_sql": CH_JOIN.replace("{extra}", ""),
                 "variants": [{"kind": "rewrite", "change": "join on the workspace too", "setup_sql": [], "same_results": True,
                               "sql": CH_JOIN.replace("{extra}", " AND t.workspace_id = s.workspace_id")}]},
                {**common, "finding": "Q-002", "id": "c2", "title": "trace ids of a project", "tables": ["traces"],
                 "baseline_sql": "SELECT DISTINCT id FROM traces WHERE project_id = {p:String}", "params": {"p": "proj-1"},
                 "variants": [{"kind": "projection", "change": "projection by project", "same_results": True,
                               "sql": "SELECT DISTINCT id FROM traces WHERE project_id = {p:String}",
                               "setup_sql": ["ALTER TABLE traces ADD PROJECTION p_project (SELECT id, project_id ORDER BY project_id)",
                                             "ALTER TABLE traces MATERIALIZE PROJECTION p_project SETTINGS mutations_sync = 2"]}]},
                {**common, "finding": "Q-003", "id": "c3", "title": "latest spans", "tables": ["spans"], "baseline_sql": CH_BY_NAME,
                 "variants": [{"kind": "skip_index", "change": "bloom filter on name", "same_results": True, "sql": CH_BY_NAME,
                               "setup_sql": ["ALTER TABLE spans ADD INDEX ix_name name TYPE bloom_filter GRANULARITY 4"]}]}]}


def _ch_profile() -> dict:
    return {"tables": [
        {"name": "spans", "rows": 80_000, "rows_basis": "", "rows_confidence": "low", "columns": [
            {"name": "id", "kind": "unique"}, {"name": "trace_id", "kind": "key", "distinct": 500_000},
            {"name": "workspace_id", "kind": "key", "distinct": 40, "pinned": [{"value": "acme", "share": 0.1}]},
            {"name": "project_id", "kind": "key", "distinct": 300}, {"name": "name", "kind": "key", "distinct": 50},
            {"name": "started_at", "kind": "timestamp", "days_back": 0.01}, {"name": "tags", "kind": "text", "avg_len": 12}],
         "relations": [{"column": "trace_id", "parent_table": "traces", "parent_column": "id", "basis": "a span belongs to a trace",
                        "same_as_parent": [{"column": "workspace_id", "parent_column": "workspace_id"},
                                           {"column": "project_id", "parent_column": "project_id"}]}],
         "fixtures": [{"id": "Q-001+Q-003", "share": 0.1, "min_rows": 100, "values": [{"column": "workspace_id", "value": "acme"}]}]},
        {"name": "traces", "rows": 20_000, "rows_basis": "", "rows_confidence": "low", "duplicate_share": 0.2, "columns": [
            {"name": "id", "kind": "unique"},
            {"name": "workspace_id", "kind": "key", "distinct": 40, "pinned": [{"value": "acme", "share": 0.1}]},
            {"name": "project_id", "kind": "key", "distinct": 300, "pinned": [{"value": "proj-1", "share": 0.02}]},
            {"name": "tags", "kind": "text", "avg_len": 12}, {"name": "usage", "kind": "int", "min": 1, "max": 900},
            {"name": "meta", "kind": "text", "avg_len": 30}],
         "fixtures": [{"id": "Q-001+Q-003", "share": 0.1, "min_rows": 50, "values": [{"column": "workspace_id", "value": "acme"}]},
                      {"id": "Q-002", "share": 0.02, "min_rows": 20, "values": [{"column": "project_id", "value": "proj-1"}]}]}]}


@pytest.mark.sandbox
@pytest.mark.parametrize("realism,version", [((), "25.8"), (("sizes", "content", "physical"), "25.8"), ((), "24.8")])
def test_clickhouse_builds_container_columns_keeps_relations_and_allows_the_projection(realism, version):
    """Tables with arrays, maps and JSON build under `--realism none`, and a projection on a ReplacingMergeTree is set up
    as the server allows.
    24.8 is the oldest ClickHouse the sandbox supports (it keeps the JSON type behind a setting); skipped when not pulled."""
    _runtime_or_skip(f"docker.io/clickhouse/clickhouse-server:{version}")
    result = bench.run({**_ch_rank(), "engine_version": version}, _ch_profile(), max_rows=80_000, scales=(1.0,), runs=1, realism=realism)
    assert result["server_version"].startswith(version) and result["engine_version_note"] == ""
    if version == "24.8":
        assert any("allow_experimental_json_type = 1" in note for note in result["scales"][0]["tables"][1]["stripped"])
    spans, traces = result["scales"][0]["tables"]
    assert spans["ok"] and traces["ok"], [(t["name"], t["error"]) for t in (spans, traces)]
    rel = spans["relations"][0]
    assert rel["enforced"] and rel["orphans"] == 0 and rel["mismatched"] == 0 and rel["checked"] == spans["rows"] >= 80_000 and rel["parents"] == 20_000
    joined, by_project, latest = result["scales"][0]["findings"]
    assert joined["baseline"]["ok"] and joined["baseline"]["result_rows"] == 1, joined["baseline"]["error"]
    assert joined["variants"][0]["results_match"] is True, (joined["variants"][0]["verdict"], joined["variants"][0]["reason"])
    projection = by_project["variants"][0]
    assert projection["verdict"] != "failed" and projection["setup_error"] == "", projection["reason"]
    assert "deduplicate_merge_projection_mode = 'rebuild'" in projection["setup_notes"][0] and projection["results_match"] is True
    assert latest["baseline"]["result_rows"] == 25 and latest["variants"][0]["results_match"] is True, latest["variants"][0]["compared"]
    assert result["scales"][0]["clock"] and result["summary"]["benchmarked"] == 3
    data = report.build_findings(_ch_rank(), _ch_profile(), result)
    assert data["data"]["generator"] == ("plain" if not realism else "realistic")
    assert ("plain generator" in data["evidence_label"]) == (not realism) and "no database was connected" in data["evidence_label"]
    page = report.render_html(data)
    assert "needs the table setting deduplicate_merge_projection_mode" in page and "rows in production" not in page
    assert "rows assumed (agent estimate, no database read)" in page


# ---- rank: resume, cost, labels, what an earlier run found ---------------------------------------------------

def _stored(tmp_path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((tmp_path / "rank_batches").glob("batch-*.json"))]


def test_changing_the_engine_version_reuses_every_batch_and_costs_accumulate(tmp_path):
    """`rank --resume --engine-version 17` after a 9.5 run reuses every batch, keeps the finding numbers and adds up
    the cost."""
    from test_rank_batches import FakeRunner, inventory, site

    inv = {**inventory([site(n) for n in range(12)]), "repo": {"name": "demo", "commit": "abc"}}
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    first = rank.run_plan(inv, tmp_path, FakeRunner(), plan, engine_version="9.5", out_dir=tmp_path, concurrency=1, other_costs={"areas": 0.25})
    (tmp_path / "rank.json").write_text(json.dumps(first))
    assert first["agent"]["cost_usd"] == 3.0 and first["agent"]["cost_total_usd"] == 3.25 and first["agent"]["invocations"] == 1
    labels = {c["id"]: c["finding"] for c in first["candidates"]}

    # the same version: nothing is asked again, labels do not move, the total stays what was paid
    runner = FakeRunner()
    again = rank.run_plan(inv, tmp_path, runner, plan, engine_version="9.5", out_dir=tmp_path, concurrency=1)
    assert runner.prompts == [] and again["agent"]["answered_before"] == 12
    assert {c["id"]: c["finding"] for c in again["candidates"]} == labels, "finding labels do not move"
    assert again["agent"]["cost_this_invocation_usd"] == 0.0 and again["agent"]["cost_total_usd"] == 3.25
    # another version is part of a verdict's key (the prompt names it): asked again, and the cost adds up
    runner = FakeRunner(cost=0.5)
    other = rank.run_plan(inv, tmp_path, runner, plan, engine_version="17", out_dir=tmp_path, concurrency=1)
    assert len(runner.prompts) == 3 and other["engine_version"] == "17"
    assert {c["id"]: c["finding"] for c in other["candidates"]} == labels
    assert other["agent"]["cost_usd"] == 1.5 and other["agent"]["cost_total_usd"] == 4.75 and other["agent"]["invocations"] >= 2
    assert cli._cost(other["agent"]).startswith("est. cost $4.75 in total over ") and "($1.50 in this one)" in cli._cost(other["agent"])

    # an out dir from before verdicts: answers stored per batch of queries, under a key that had the version in it, and no
    # ledger: they are migrated per statement, nothing is asked, each batch counts as paid for once
    for path in (tmp_path / "rank_batches").glob("*.json"):
        path.unlink()
    (tmp_path / "agent_verdicts.json").unlink()
    for batch, old in zip(plan.batches, _stored_as_before(first, plan)):
        (tmp_path / "rank_batches" / f"batch-{old['key']}.json").write_text(json.dumps(old))
    runner = FakeRunner()
    old_dir = rank.run_plan(inv, tmp_path, runner, plan, engine_version="17", out_dir=tmp_path, concurrency=1)
    assert runner.prompts == [] and {c["id"]: c["finding"] for c in old_dir["candidates"]} == labels
    assert old_dir["agent"]["cost_total_usd"] == 3.0, "rebuilt from the stored batches: each was paid for once"
    assert len(_stored(tmp_path)) == 3, "the old batch files are kept"
    store = json.loads((tmp_path / "agent_verdicts.json").read_text())["verdicts"]
    assert len(store) == 12 and all(v.get("migrated_from") for v in store.values())
    # --fresh asks again; the ledger is never reset (it is what was paid)
    fresh = rank.run_plan(inv, tmp_path, FakeRunner(), plan, engine_version="17", out_dir=tmp_path, concurrency=1, keep_earlier=False)
    assert fresh["agent"]["cost_usd"] == 3.0 and fresh["agent"]["cost_total_usd"] == 6.0


def _stored_as_before(result: dict, plan) -> list[dict]:
    """The batch files an older CodeCop left: keyed with the version, no `question`."""
    out = []
    for batch, record in zip(plan.batches, result["batches"]):
        ids = {c["id"] for c in batch}
        cands = [c for c in result["candidates"] if c["id"] in ids]
        out.append({"schema_version": 1, "key": rank.legacy_batch_key(batch, "clickhouse", "9.5", 10), "status": "done", "ids": sorted(ids),
                    "labels": {c["id"]: c["finding"] for c in cands}, "finished_at": "2026-11-28T10:00:00+00:00",
                    "agent": {"runner": "fake", "model": "fake-1", "cost_usd": 1.0, "duration_s": 2.0, "turns": 3, "usage": {}},
                    "output": {"candidates": [{**{k: c[k] for k in ("id", "title", "severity", "confidence", "causes", "assumptions", "baseline_sql", "tables", "variants")},
                                               "params": []} for c in cands],
                               "table_definitions": [d for d in result["table_definitions"] if d["name"] in {t for c in cands for t in c["tables"]}],
                               "rejected": [r for r in result["rejected"] if r["id"] in ids]}})
    return out


def test_a_rerun_keeps_what_an_earlier_run_found(tmp_path):
    """Two runs of an agent need not return the same candidates: what an earlier run found is kept."""
    from test_rank_batches import FakeRunner, inventory, site

    class Moody(FakeRunner):
        """Returns the second query of a batch instead of the first, with another variant."""

        def run(self, prompt, *args, **kw):
            result = super().run(prompt, *args, **kw)
            ids = [line[4:] for line in prompt.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")]
            cand = result.output["candidates"][0]
            if ids[0] == "s000":        # this batch agrees on the query and proposes a different fix
                cand["variants"] = [{"kind": "skip_index", "sql": cand["baseline_sql"], "setup_sql": ["ALTER TABLE t0 ADD INDEX i a TYPE minmax"], "same_results": True}]
            else:                       # this one picks another query and calls the earlier one cheap
                cand["id"] = ids[1]
                result.output["rejected"] = [{"id": i, "code": "already_cheap", "detail": "pk prunes"} for i in ids if i != ids[1]]
            return result

    inv = {**inventory([site(n) for n in range(8)]), "repo": {"name": "demo", "commit": "abc"}}
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)
    first = rank.run_plan(inv, tmp_path, FakeRunner(), plan, engine_version="25.8", out_dir=tmp_path, concurrency=1)
    (tmp_path / "rank.json").write_text(json.dumps(first))
    one, two = [c["id"] for c in first["candidates"]]
    second = rank.run_plan(inv, tmp_path, Moody(), plan, engine_version="25.8", out_dir=tmp_path, concurrency=1, fresh=True)
    by = {c["id"]: c for c in second["candidates"]}
    assert set(by) == {one, two, plan.batches[1][1]["id"]}, "the earlier candidate is kept beside the new one"
    assert [v["kind"] for v in by[one]["variants"]] == ["skip_index", "rewrite"] and by[one]["variants"][1]["from_earlier_run"] == first["generated_at"]
    assert "rejected this query as already_cheap" in by[two]["carried_from"]["reason"] and two not in {r["id"] for r in second["rejected"]}
    assert by[one]["finding"] == "Q-001" and by[two]["finding"] == "Q-002" and by[plan.batches[1][1]["id"]]["finding"] == "Q-003"
    assert second["carried"] == {"candidates": 1, "variants": 1, "from": first["generated_at"]}
    assert {d["name"] for d in second["table_definitions"]} >= {t for c in second["candidates"] for t in c["tables"]}
    # a query whose SQL changed is not carried: what was said about it no longer applies
    changed = {**inv, "call_sites": [{**c, "sql_hash": "other"} if c["id"] == two else c for c in inv["call_sites"]]}
    (tmp_path / "rank.json").write_text(json.dumps(first))
    third = rank.run_plan(changed, tmp_path, Moody(), rank.plan(changed, "clickhouse", depth="paths", batch_size=4), engine_version="25.8",
                          out_dir=tmp_path, concurrency=1, fresh=True)
    assert two not in {c["id"] for c in third["candidates"]}
    (tmp_path / "rank.json").write_text(json.dumps(first))
    clean = rank.run_plan(inv, tmp_path, Moody(), plan, engine_version="25.8", out_dir=tmp_path, concurrency=1, keep_earlier=False)
    assert two not in {c["id"] for c in clean["candidates"]} and clean["carried"]["candidates"] == 0


def test_what_a_batch_is_told_does_not_depend_on_what_ran_beside_it(tmp_path):
    from test_rank_batches import FakeRunner, inventory, site

    inv = inventory([site(n) for n in range(16)])
    plan = rank.plan(inv, "clickhouse", depth="paths", batch_size=4)

    def known(prompt: str) -> str:
        return prompt.split("## Table definitions already established", 1)[1].split("## Shortlist", 1)[0]

    seen = []
    for concurrency in (1, 3):
        runner = FakeRunner()
        rank.run_plan(inv, None, runner, plan, engine_version="25.8", concurrency=concurrency)
        by_first_id = {p.split("## Shortlist", 1)[1].split("### ", 2)[1].split("\\n")[0]: known(p) for p in runner.prompts}
        seen.append(by_first_id)
    assert seen[0] == seen[1], "one at a time or three at a time: the same prompts"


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

def test_an_estimate_is_never_called_a_production_figure():
    """Finding pages said "N rows in production" for the agent's estimate, and "shaped like production" for `--realism none`."""
    assert report.rows_label(20_000_000, "inferred") == "about 20.0M rows assumed (the agent's estimate: no database was read)"
    assert report.rows_label(20_000_000, "real catalog") == "20.0M rows in production (real catalog)" and report.rows_label(None, "inferred") == ""
    profile = {"tables": [{"name": "t", "rows": 5, "rows_evidence": "inferred"}]}
    plain = report.describe_data({}, profile, {"realism": []}, False)
    assert plain["generator"] == "plain" and plain["rows"] == "agent estimate" and not plain["database_connected"]
    assert plain["label"].startswith("Generated data from the plain generator (--realism none)") and "production" not in plain["label"]
    shaped = report.describe_data({}, profile, {"realism": ["sizes", "content", "physical", "fit"]}, False)
    assert shaped["generator"] == "realistic" and "fitted to the real workload" not in shaped["label"], "no workload was read: nothing was fitted to one"
    real = report.describe_data({}, {"tables": [{"name": "t", "rows": 5, "rows_evidence": "real catalog"}]}, {"realism": ["sizes"]}, True)
    assert real["rows"] == "real catalog" and "read from the real database catalog" in real["label"]
    assert report.describe_data({}, None, None, False)["label"] == "Not benchmarked: static analysis only"


def test_a_discover_only_upload_is_an_inventory_not_a_failed_clickhouse_run(tmp_path):
    from codecop import client
    inv = {"generated_at": "2026-11-27T10:00:00+00:00", "repo": {"name": "demo", "root": "/Users/me/demo", "commit": "abc", "branch": "main"},
           "summary": {"sites": 9, "files_scanned": 2, "by_engine": {"postgres": 6, "unknown": 2, "clickhouse": 1}}, "tables": [], "call_sites": []}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    bundle, events = client.build_bundle(tmp_path)
    assert (bundle["kind"], bundle["status"], bundle["failed_stage"], bundle["error"]) == ("inventory", "completed", None, None)
    assert bundle["engine"] == "" and bundle["engines"] == ["postgres", "clickhouse"] and bundle["findings"] is None
    assert bundle["stages"] == {"discover": "finished", "rank": "not_run", "profile": "not_run", "bench": "not_run", "report": "not_run"}
    assert [e["stage"] for e in events] == ["discover"]
    schema = json.loads((Path(__file__).parents[2] / "schemas" / "run_bundle.schema.json").read_text())
    assert set(schema["required"]) <= set(bundle) and bundle["status"] in schema["properties"]["status"]["enum"]
    assert bundle["kind"] in schema["properties"]["kind"]["enum"] and "kind" not in schema["required"], "an older bundle without `kind` stays valid"
    # a scan that did stop in rank still says so: the stage left a marker
    (tmp_path / "failure.json").write_text(json.dumps({"stage": "rank", "engine": "postgres", "error": "Stage failed in the rank stage."}))
    failed = client.build_bundle(tmp_path)[0]
    assert (failed["kind"], failed["status"], failed["failed_stage"], failed["engine"]) == ("scan", "failed", "rank", "postgres")
    assert failed["stages"]["rank"] == "failed" and failed["stages"]["bench"] == "not_run" and "rank stage" in failed["error"]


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


def test_on_postgres_pages_decide_and_rows_are_stated():
    from codecop.bench import verdict
    from codecop.engines.base import Measurement

    base = Measurement(ok=True, read_rows=10_000, read_bytes=100 * 8192 * 100, result_rows=50, result_hash="h")
    var = Measurement(ok=True, read_rows=33_100, read_bytes=49 * 8192 * 10, result_rows=50, result_hash="h")
    # more rows scanned, a twentieth of the pages: mixed where rows count, a win where pages decide
    assert verdict(base, var, True)[0] == "mixed"
    kind, text = verdict(base, var, True, pages_decide=True)
    assert kind == "win" and "of the pages" in text and "331% of the rows" in text
    # fewer rows but more pages is not a win on PostgreSQL
    worse = Measurement(ok=True, read_rows=100, read_bytes=100 * 8192 * 300, result_rows=50, result_hash="h")
    assert verdict(base, worse, True, pages_decide=True)[0] == "slower"
