"""`codecop apply`: migration plans and patches are files for review; the only place a plan runs is the sandbox container."""

import hashlib
import json
import socket

import pytest
from typer.testing import CliRunner

from codecop import apply, cli, report
from codecop.apply import check as check_mod
from codecop.apply import html as ahtml
from codecop.apply import patch as apatch
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError

EVENTS_SQL = ("CREATE TABLE events (tenant_id String, ts DateTime, status LowCardinality(String), payload String, note Nullable(String), "
              "INDEX by_status status TYPE set(8) GRANULARITY 4) ENGINE = ReplacingMergeTree PARTITION BY toYYYYMM(ts) "
              "ORDER BY (payload, tenant_id, ts) SETTINGS index_granularity = 8192")
BASELINE = "SELECT status, count() FROM events WHERE tenant_id = {t:String} GROUP BY status"
RANK = {
    "engine": "clickhouse", "engine_version": "25.8", "select_sites": 1, "shortlist": [{"id": "a1"}], "rejected": [],
    "agent": {"runner": "claude", "model": "opus", "cost_usd": 0.5, "usage": {}},
    "table_definitions": [{"name": "events", "inferred": False, "basis": "", "source": "real catalog", "create_sql": EVENTS_SQL}],
    "candidates": [{
        "finding": "Q-001", "id": "a1", "title": "Tenant filter cannot use the key", "severity": "high", "confidence": "high",
        "causes": [{"code": "key_not_used", "column": "tenant_id", "detail": "payload leads the key"}], "assumptions": [],
        "original_sql": "SELECT status, count() FROM events WHERE tenant_id = ? GROUP BY status", "tables": ["events"],
        "baseline_sql": BASELINE, "params": {"t": "acme"},
        "site": {"file": "store/events.go", "line": 4, "symbol": "(*Store).Counts", "sink": "db.Query", "resolution": "constant", "flags": [],
                 "sql_hash": "h", "same_sql_sites": 1, "score": 1.0},
        "variants": [
            {"kind": "ordering_key", "change": "Re-key as (tenant_id, ts, payload)", "tradeoffs": ["schema_migration", "backfill"], "same_results": True,
             "sql": BASELINE.replace("FROM events", "FROM events__codecop_variant"),
             "setup_sql": ["CREATE TABLE events__codecop_variant AS events ENGINE = ReplacingMergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant_id, ts, payload)",
                           "INSERT INTO events__codecop_variant SELECT * FROM events"]},
            {"kind": "projection", "change": "Projection ordered by tenant", "tradeoffs": ["extra_storage"], "same_results": True, "sql": BASELINE,
             "setup_sql": ["ALTER TABLE events ADD PROJECTION by_tenant (SELECT * ORDER BY tenant_id)", "ALTER TABLE events MATERIALIZE PROJECTION by_tenant"]},
            {"kind": "rewrite", "change": "PREWHERE on the tenant", "tradeoffs": ["code_change"], "same_results": True,
             "sql": "SELECT status, count() FROM events PREWHERE tenant_id = {t:String} GROUP BY status", "setup_sql": []},
        ],
    }],
}
PROFILE = {"tables": [{"name": "events", "rows": 50_000_000, "rows_basis": "guess", "rows_confidence": "low", "columns": [
    {"name": "tenant_id", "kind": "key", "distinct": 300, "distribution": "skewed", "pinned": [{"value": "acme", "share": 0.02}], "source": "guess", "confidence": "low"},
    {"name": "ts", "kind": "timestamp", "days_back": 90, "source": "guess", "confidence": "low"},
    {"name": "status", "kind": "categorical", "values": [{"value": "ok", "weight": 8}, {"value": "fail", "weight": 2}], "source": "enum", "confidence": "high"},
    {"name": "payload", "kind": "text", "avg_len": 30, "source": "guess", "confidence": "low"},
]}], "agent": {"cost_usd": 0.25, "usage": {}}}
CATALOG = {"schema_version": 1, "connections": {"clickhouse": {"engine": "clickhouse", "source": "prod.env", "tables": [{
    "database": "prod_secret_db", "name": "events", "engine": "SharedReplacingMergeTree", "rows": 50_000_000, "bytes_on_disk": 30_000_000_000,
    "uncompressed_bytes": 120_000_000_000, "parts": 40, "partitions": 3, "min_partition": "202609", "max_partition": "202611",
    "partition_key": "toYYYYMM(ts)", "feeds": ["prod_secret_db.events_daily_mv"], "create_sql": "CREATE TABLE prod_secret_db.events (...)"}]}}}


def findings_without_a_sandbox(rank=RANK, profile=PROFILE, wins=(0,)) -> dict:
    """findings.json as `codecop report` builds it, with chosen variants marked as verified wins and the numbers a benchmark would give."""
    data = report.build_findings(rank, profile, None, {"repo": {"name": "demo", "root": "/nonexistent/demo", "commit": "abc"}, "summary": {"sites": 1}})
    data["sandbox_tables"] = [{"name": "events", "ok": True, "rows": 200_000, "bytes_on_disk": 6_000_000, "uncompressed": 12_000_000, "target_rows": 200_000}]
    f = data["findings"][0]
    for i in wins:
        v = f["variants"][i]
        rest = {"ok": True, "error": "", "result_rows": 2, "memory_bytes": 1_000_000, "duration_ms": 3.0, "total_marks": 25, "explain": ""}
        v.update(verdict="win", reason="reads 8% of the rows", storage_delta_bytes=6_100_000, scales=[{
            "rows": 200_000, "verdict": "win", "baseline": {**rest, "read_rows": 200_000, "read_bytes": 9_000_000, "selected_marks": 25},
            "variant": {**rest, "read_rows": 16_384, "read_bytes": 700_000, "selected_marks": 2}}])
    f["status"] = "verified"
    return data


def write_out(tmp_path, data, catalog=None):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    (out / "findings.json").write_text(json.dumps(data))
    if catalog:
        (out / "db_catalog.json").write_text(json.dumps(catalog))
    return out


# ---- the plan --------------------------------------------------------------


def test_a_rekey_becomes_ordered_reviewable_files_and_nothing_else_is_touched(tmp_path, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("codecop apply without --check must not open a connection")
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    out = write_out(tmp_path, findings_without_a_sandbox(), CATALOG)
    before = sorted(p.name for p in out.iterdir())
    done = CliRunner().invoke(cli.app, ["apply", str(tmp_path), "--out", str(out)], env={"COLUMNS": "250"})
    assert done.exit_code == 0, done.output
    assert "Nothing was run on a real database" in done.output and "rekey" in done.output and "not run" in done.output
    assert sorted(p.name for p in out.iterdir()) == sorted(before + ["apply", "report.html"]), "everything it writes is under <out>/apply, plus the report"
    doc = json.loads((out / "apply" / "plan.json").read_text())
    plan = doc["plans"][0]
    assert (plan["recipe"], plan["delivery"], plan["status"], plan["table"], plan["new_table"]) == ("rekey", "migration", "planned", "events", "events__rekey")
    assert plan["old_key"] == ["payload", "tenant_id", "ts"] and plan["new_key"] == ["tenant_id", "ts", "payload"] and plan["collapses_duplicates"]
    steps = plan["steps"]
    assert [s["id"] for s in steps] == ["precheck", "create_table", "catch_up", "backfill", "settle", "verify_counts", "verify_checksums", "swap", "confirm", "cleanup"]
    assert [s["n"] for s in steps] == list(range(1, 11)) and [s["file"] for s in steps][:2] == ["01_precheck.sql", "02_create_table.sql"]
    # every step says whether it can be undone; only dropping the old copy cannot
    assert [s["reversible"] for s in steps] == [True] * 9 + [False] and steps[-1]["effect"] == "destructive"
    assert [s["effect"] for s in steps[:9]] == ["read", "change", "change", "change", "change", "read", "read", "change", "read"]
    by = {s["id"]: s for s in steps}
    assert "ORDER BY (tenant_id, ts, payload) SETTINGS index_granularity = 8192" in by["create_table"]["sql"][0]
    assert "ReplacingMergeTree PARTITION BY toYYYYMM(ts)" in by["create_table"]["sql"][0] and "INDEX by_status" in by["create_table"]["sql"][0]
    assert by["catch_up"]["sql"] == ["CREATE MATERIALIZED VIEW events__rekey_feed TO events__rekey AS SELECT * FROM events"]
    assert by["swap"]["sql"] == ["EXCHANGE TABLES events AND events__rekey"] == by["swap"]["undo_sql"] and by["swap"]["alternative_sql"]
    # the backfill is one bounded statement per real partition, with sizes from the catalog marked as estimates
    pp = by["backfill"]["per_partition"]
    assert pp["template"] == "INSERT INTO events__rekey SELECT * FROM events WHERE _partition_id = '{partition_id}'" and pp["source"] == "real catalog"
    assert [p["id"] for p in pp["partitions"]] == ["202609", "202610", "202611"] and pp["partitions"][0]["bytes"] == 10_000_000_000
    # rows written during the backfill are in the new table twice: the partition still being written is collapsed before anything is compared
    assert by["settle"]["per_partition"]["template"] == "OPTIMIZE TABLE events__rekey PARTITION ID '{partition_id}' FINAL"
    assert [p["id"] for p in by["settle"]["per_partition"]["partitions"]] == ["202611"] and by["settle"]["per_partition"]["scope"] == "newest"
    est = plan["estimates"]
    assert est["is_estimate"] and est["sizes_from"] == "real catalog" and 29e9 < est["extra_disk_bytes"] < 32e9, "about one more copy of 30 GB"
    assert by["backfill"]["estimate"]["label"] and plan["sizes"]["rows"] == 50_000_000 and plan["dependent_views"] == ["events_daily_mv"]
    # verification: counts and a checksum per partition, both tables read after collapsing versions, and not blind to NULLs
    for name in ("verify_counts", "verify_checksums"):
        assert by[name]["sql"][0].count(" FINAL GROUP BY partition_id") == 2 and by[name]["expect"] == {"min_rows": 1, "every": {"ok": 1}}
    assert "cityHash64(tuple(*))" in by["verify_checksums"]["sql"][0] and "cityHash64(*)" not in by["verify_checksums"]["sql"][0]
    assert by["confirm"]["expect"]["measure"]["read_rows"] == 16_384, "what the benchmark measured is what --check will hold the plan to"
    # rollback, per point in the plan
    assert [(r["when"], r["possible"]) for r in plan["rollback"]] == [("before the swap", True), ("after the swap, before cleanup", True), ("after cleanup", False)]
    assert plan["rollback"][1]["sql"] == ["EXCHANGE TABLES events AND events__rekey"]
    assert plan["code"]["call_sites"] == [{"file": "store/events.go", "line": 4, "symbol": "(*Store).Counts", "change": "none: the table keeps its name"}]
    assert plan["patch"] is None

    folder = out / "apply" / "Q-001"
    files = sorted(p.name for p in folder.iterdir())
    assert files == sorted([s["file"] for s in steps] + ["rollback_before_the_swap.sql", "rollback_after_the_swap_before_cleanup.sql"])
    backfill = (folder / "04_backfill.sql").read_text()
    assert backfill.count("INSERT INTO events__rekey SELECT * FROM events WHERE _partition_id = '2026") == 3 and "(estimate)" in backfill
    assert "NOT reversible" in (folder / "10_cleanup.sql").read_text() and "reversible" in (folder / "08_swap.sql").read_text()
    assert (folder / "05_settle.sql").read_text().rstrip().endswith("OPTIMIZE TABLE events__rekey PARTITION ID '202611' FINAL;   -- ~10.0 GB (estimate)")
    # the real database's name is in the catalog; it must not travel with the plan
    everything = " ".join(p.read_text() for p in (out / "apply").rglob("*") if p.is_file()) + (out / "report.html").read_text() + done.output
    assert "prod_secret_db" not in everything and "prod.env" not in everything

    # the report draws the plan inside its finding: steps in order, reversibility, estimates
    page = (out / "report.html").read_text()
    section = page[page.index("<section class=finding id='Q-001'>"):]
    section = section[:section.index("</section>")]
    assert "<div class=plan id='plan-Q-001'>" in section and section.count("<li class=") == 10 and "<ol class=steps>" in section
    assert section.count("not reversible") == 1 and "estimate: +" in section and "3 partitions from the real catalog" in section
    assert "not run anywhere" in section and "no way back" in section and "<script" not in page

    # without the catalog the plan does not pretend to know the partitions
    (out / "db_catalog.json").unlink()
    again = apply.build(out)
    pp = next(s for s in again["plans"][0]["steps"] if s["id"] == "backfill")["per_partition"]
    assert pp["partitions"] == [] and pp["source"] == "listed at run time" and again["plans"][0]["sizes"]["source"] == "profile estimate"
    apply.write(out, again)
    assert "One statement per partition. List the partitions:" in (folder / "04_backfill.sql").read_text()


def test_expectations_are_checked_the_way_the_plan_states_them():
    ok = check_mod.evaluate([[{"partition_id": "1", "ok": 1}, {"partition_id": "2", "ok": "1"}]], {"min_rows": 1, "every": {"ok": 1}})
    assert ok == (True, "2 rows as expected")
    assert check_mod.evaluate([[{"ok": 1}, {"ok": 0}]], {"every": {"ok": 1}}) == (False, "1 of 2 rows have ok != 1")
    assert check_mod.evaluate([[{"ok": None}]], {"every": {"ok": 1}})[0] is False, "a NULL comparison is not a pass"
    assert check_mod.evaluate([[]], {"min_rows": 1, "every": {"ok": 1}})[0] is False, "no rows compared is not a pass"
    assert check_mod.evaluate([[{"engine": "Atomic"}], [{"x": 1}]], {"statement": 0, "every_in": {"engine": ["Atomic", "Replicated"]}})[0]
    assert not check_mod.evaluate([[{"engine": "Ordinary"}], []], {"statement": 0, "every_in": {"engine": ["Atomic"]}})[0]
    assert check_mod.evaluate([[{"valid": True, "ready": True}]], {"every": {"valid": True, "ready": True}})[0]
    assert not check_mod.evaluate([[], [{"table": "t", "unfinished": 1}]], {"statement": 1, "max_rows": 0})[0]


# ---- the patch -------------------------------------------------------------

GO_FILE = """package store

func (s *Store) Counts(ctx context.Context, tenant string, since time.Time) error {
\tconst q = `SELECT a, b FROM events FINAL WHERE tenant_id=? AND ts>=? ORDER BY ts`
\trows, err := s.db.Query(ctx, q, tenant, since)
\treturn err
}
"""
ORIGINAL = "SELECT a, b FROM events FINAL WHERE tenant_id=? AND ts>=? ORDER BY ts"
BENCHED = "SELECT a, b FROM events FINAL WHERE tenant_id={tenant:String} AND ts>={since:DateTime} ORDER BY ts"


def patch_finding(**site) -> dict:
    return {"finding": "Q-001", "original_sql": ORIGINAL, "baseline_sql": BENCHED,
            "site": {"file": "store/events.go", "line": 5, "resolution": "constant", **site}}


def tree(root) -> dict:
    return {p.relative_to(root).as_posix(): hashlib.sha1(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def test_a_rewrite_becomes_a_diff_only_when_the_literal_is_located_exactly(tmp_path):
    repo = tmp_path / "repo"
    (repo / "store").mkdir(parents=True)
    (repo / "store" / "events.go").write_text(GO_FILE)
    before = tree(repo)
    new = "SELECT a, b FROM events FINAL PREWHERE tenant_id={tenant:String} WHERE ts>={since:DateTime} ORDER BY ts LIMIT 100"
    p = apatch.build(repo, patch_finding(), {"sql": new})
    assert (p["status"], p["file"], p["line"], p["literal"]) == ("exact", "store/events.go", 4, "a raw string") and p["reason"] == ""
    assert p["new_sql"] == "SELECT a, b FROM events FINAL PREWHERE tenant_id=? WHERE ts>=? ORDER BY ts LIMIT 100", "back in the code's own placeholders"
    lines = p["diff"].splitlines()
    assert lines[:2] == ["--- a/store/events.go", "+++ b/store/events.go"]
    assert [x for x in lines if x.startswith("-") and not x.startswith("---")] == ["-\tconst q = `" + ORIGINAL + "`"]
    assert [x for x in lines if x.startswith("+") and not x.startswith("+++")] == ["+\tconst q = `" + p["new_sql"] + "`"]
    assert " \trows, err := s.db.Query(ctx, q, tenant, since)" in lines, "context lines come from the file as it is"

    # positional placeholders in another order: the diff is right, and it says the arguments must follow
    swapped = apatch.build(repo, patch_finding(), {"sql": "SELECT a, b FROM events FINAL WHERE ts>={since:DateTime} AND tenant_id={tenant:String} ORDER BY ts"})
    assert swapped["status"] == "needs_argument_change" and swapped["bind_order"] == ["since", "tenant"] and swapped["diff"]
    # a parameter the code never binds, or a baseline the agent changed beyond its parameters: no diff
    extra = apatch.build(repo, patch_finding(), {"sql": BENCHED + " LIMIT {n:UInt32}"})
    assert extra["status"] == "not_located" and "does not bind: n" in extra["reason"] and extra["diff"] == ""
    drifted = apatch.build(repo, {**patch_finding(), "baseline_sql": BENCHED.replace("FINAL ", "")}, {"sql": new})
    assert drifted["status"] == "not_located" and "more than its parameters" in drifted["reason"] and drifted["new_sql"] == new
    # text that would break out of the literal is refused, not escaped by guesswork
    tick = apatch.build(repo, patch_finding(), {"sql": BENCHED.replace("SELECT a, b", "SELECT `a`, b")})
    assert tick["status"] == "not_located" and "must be escaped inside a raw string" in tick["reason"]
    # SQL assembled at run time has no literal to change
    built = apatch.build(repo, {**patch_finding(resolution="template"), "original_sql": "SELECT a FROM events WHERE «cond»"}, {"sql": new})
    assert built["status"] == "not_located" and "assembled from pieces" in built["reason"]
    # concatenated in the source: the text is not one literal
    (repo / "store" / "events.go").write_text(GO_FILE.replace("`" + ORIGINAL + "`", '"SELECT a, b FROM events FINAL " +\n\t\t"WHERE tenant_id=? AND ts>=? ORDER BY ts"'))
    split = apatch.build(repo, patch_finding(), {"sql": new})
    assert split["status"] == "not_located" and "not found as one literal" in split["reason"] and split["new_sql"]
    (repo / "store" / "events.go").write_text(GO_FILE)
    assert apatch.build(None, patch_finding(), {"sql": new})["reason"] == "the repository is not on this machine"
    assert tree(repo) == before, "the repository is read, never written"


def test_apply_writes_the_patch_to_the_out_dir_and_shows_it(tmp_path):
    repo = tmp_path / "repo"
    (repo / "store").mkdir(parents=True)
    (repo / "store" / "events.go").write_text(GO_FILE.replace(ORIGINAL, "SELECT status, count() FROM events WHERE tenant_id = ? GROUP BY status"))
    before = tree(repo)
    out = write_out(tmp_path, findings_without_a_sandbox(wins=(2,)))        # the rewrite is the verified variant
    done = CliRunner().invoke(cli.app, ["apply", str(repo), "--out", str(out)], env={"COLUMNS": "250"})
    assert done.exit_code == 0 and "diff: located exactly" in done.output, done.output
    plan = json.loads((out / "apply" / "plan.json").read_text())["plans"][0]
    assert (plan["recipe"], plan["delivery"], plan["steps"], plan["patch"]["status"]) == ("patch", "patch", [], "exact")
    diff = (out / "apply" / "Q-001" / "code.diff").read_text()
    assert "+\tconst q = `SELECT status, count() FROM events PREWHERE tenant_id = ? GROUP BY status`" in diff and diff == plan["patch"]["diff"]
    assert tree(repo) == before and not list(repo.rglob("*.diff")), "nothing is written to the repository"
    page = (out / "report.html").read_text()
    assert "diff: SQL literal located exactly" in page and "<span class=add>" in page and "written to the out dir, not applied" in page
    # asked for by name, another variant of the same finding is planned instead; a missing one is an error, not a guess
    chosen = CliRunner().invoke(cli.app, ["apply", str(repo), "--out", str(out), "--finding", "Q-001", "--variant", "1"], env={"COLUMNS": "250"})
    assert chosen.exit_code == 0, chosen.output
    assert json.loads((out / "apply" / "plan.json").read_text())["plans"][0]["variant"]["kind"] == data_kind(out, 0)
    assert CliRunner().invoke(cli.app, ["apply", str(repo), "--out", str(out), "--variant", "1"]).exit_code == 2
    assert CliRunner().invoke(cli.app, ["apply", str(repo), "--out", str(tmp_path / "empty")]).exit_code == 2


def data_kind(out, index: int) -> str:
    return json.loads((out / "findings.json").read_text())["findings"][0]["variants"][index]["kind"]


def test_the_report_keeps_its_plan_block_where_a_finding_ends():
    # html.inject places a plan by the markup report.py gives a finding. If that markup changes, this fails here and not silently in a report.
    data = findings_without_a_sandbox()
    page = report.render_html(data)
    assert page.count("<section class=finding id='Q-001'>") == 1 and "</style>" in page
    doc = {"plans": [apply.plan_finding(data, data["findings"][0], data["findings"][0]["variants"][0], catalog=None, bench=None, rank=None,
                                        inventory=None, repo=None)]}
    result = {"finding": "Q-001", "fingerprint": ahtml.fingerprint(doc["plans"][0]), "ok": True, "probes": [], "rollback": {"ok": True, "detail": "x"},
              "steps": [{"n": s["n"], "id": s["id"], "ok": True, "ms": 12.0, "detail": ""} for s in doc["plans"][0]["steps"]],
              "measure": {"ok": True, "before": {"read_rows": 200_000}, "after": {"read_rows": 8_192}, "bench": {"read_rows": 16_384}, "same_results": True}}
    shown, placed = ahtml.inject(page, doc, {"results": [result]}, {"Q-001": "a1"})
    assert placed == 1 and shown.index("<div class=plan ") < shown.index("</section>") and ".steps>li" in shown
    assert "sandbox check passed" in shown and shown.count("sandbox: passed") == 10 and "after the plan" in shown
    assert ahtml.inject(shown, doc, None, {"Q-001": "a1"}) == (shown, 0), "a page that already has its plans is left alone"
    assert ahtml.inject(page, doc, None, {"Q-001": "another finding"})[1] == 0, "a plan made for another finding is not shown under this label"
    # a sandbox result for other statements is not shown next to this plan
    stale = {**result, "fingerprint": "0" * 12}
    assert "sandbox check passed" not in ahtml.inject(page, doc, {"results": [stale]}, {"Q-001": "a1"})[0]


# ---- on the sandbox --------------------------------------------------------

def runtime_or_skip():
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


