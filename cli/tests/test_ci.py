"""Scan ids, the heartbeat, `--changed-since`, and `codecop ci`: compare with the base branch, one pull-request comment.

No agent, no sandbox, no network: a real git repository in a temp dir, fake HTTP servers on loopback.
"""

import json
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

import sample_pr_repo
from codecop import changed, cicmd, cli, client, coverage, live, multi, rank, report
from codecop.discover import discover
from test_live import FakeClient, out_dir_with_stages, patch_stages, scan, signed_in  # noqa: F401  (signed_in is a fixture)


# ---- one scan id per `codecop scan` -----------------------------------------------------------

def test_scan_id_is_made_once_and_carried_everywhere(tmp_path, monkeypatch, signed_in):  # noqa: F811
    out, stages = out_dir_with_stages(tmp_path)
    patch_stages(monkeypatch, stages)
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")

    assert scan(tmp_path).exit_code == 0
    c = signed_in[0]
    scan_id = c.created[0]["bundle"]["scan_id"]
    assert scan_id.startswith("scan_") and len(scan_id) == 29
    assert c.created[0]["bundle"]["heartbeat_s"] == live.HEARTBEAT_S, "a live run says how often it will be heard from"
    assert c.events[0]["type"] == "run.started" and c.events[0]["data"]["scan_id"] == scan_id        # live events
    assert json.loads((out / "run.json").read_text())["scan_id"] == scan_id                           # run.json
    assert json.loads((out / "scan.json").read_text()) == {"scan_id": scan_id}
    assert c.uploads[0][1]["scan_id"] == scan_id                                                      # the bundle
    assert client.build_bundle(out)[0]["scan_id"] == scan_id, "`codecop push` sends the same id later"

    # A new scan is a new id; `--resume` continues the scan it resumes.
    assert scan(tmp_path).exit_code == 0
    second = signed_in[1].created[0]["bundle"]["scan_id"]
    assert second != scan_id
    assert scan(tmp_path, "--resume").exit_code == 0
    assert signed_in[2].created == [] and live.load_scan_id(out) == second

    # Not reported at all (no consent, offline work): the id is still on disk for a later push.
    (out / "run.json").unlink()
    assert scan(tmp_path, "--no-upload").exit_code == 0
    third = live.load_scan_id(out)
    assert third not in ("", scan_id, second) and client.build_bundle(out)[0]["scan_id"] == third


def test_every_engine_of_a_multi_engine_scan_gets_the_same_scan_id(tmp_path):
    from test_stages import site

    inv = {"call_sites": [site(id="p1", engine="postgres", sql="SELECT a FROM users", tables=["users"], flags=[]),
                          site(id="c1", sql_hash="h3", engine="clickhouse")], "tables": []}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    seen: list[tuple[str, str]] = []
    kwargs = dict(path=tmp_path, out=tmp_path, out_dir=tmp_path, engine="auto", engine_version=None, include=[], offline=False,
                  console=Console(quiet=True), options={"top": 3})
    multi.scan_engines(lambda **kw: seen.append((kw["engine"], kw["scan_id"])), lambda **kw: None, resume=False, **kwargs)
    assert [e for e, _ in seen] == ["clickhouse", "postgres"] and seen[0][1] == seen[1][1] and seen[0][1].startswith("scan_")
    assert json.loads((tmp_path / "engines.json").read_text())["scan_id"] == seen[0][1]
    multi.scan_engines(lambda **kw: seen.append((kw["engine"], kw["scan_id"])), lambda **kw: None, resume=True, **kwargs)
    assert {s for _, s in seen} == {seen[0][1]}, "a resumed scan keeps its id"
    multi.scan_engines(lambda **kw: seen.append((kw["engine"], kw["scan_id"])), lambda **kw: None, resume=False, **kwargs)
    assert seen[-1][1] != seen[0][1], "a new scan gets a new one"


# ---- heartbeat -----------------------------------------------------------------------------

class Beating(FakeClient):
    def __init__(self, fail_beats: int = 0, **kw):
        super().__init__(**kw)
        self.beats: list[tuple[str, int, int]] = []
        self.fail_beats = fail_beats

    def heartbeat(self, run_id, every_s, *, timeout=5):
        if self.fail_beats:
            self.fail_beats -= 1
            raise client.ApiError(0, "unreachable", "Cannot reach the server")
        self.beats.append((run_id, every_s, timeout))


class Tick:
    """A clock the test moves."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_heartbeat_fills_silences_and_only_silences(tmp_path):
    c, now = Beating(), Tick()
    run = live.LiveRun(c, "run1", out_dir=tmp_path, background=False, clock=now)
    assert run.beat() is False, "the run was just created: the server has heard from us"
    now.t += 29
    assert run.beat() is False and c.beats == []
    now.t += 1
    assert run.beat() is True and c.beats == [("run1", 30, live.POST_TIMEOUT_S)]
    assert run.beat() is False, "one heartbeat per interval"

    # Events that flow are the heartbeat: no extra request while they do.
    for _ in range(10):
        now.t += 20
        run.emit("rank", "progress", "rank.batch_finished", "Batch done")
        assert run.flush() is True and run.beat() is False
    assert len(c.beats) == 1 and len(c.batches) == 10
    # A long agent call: nothing to post for five minutes, one small request every 30 seconds.
    for _ in range(30):
        now.t += 10
        run.beat()
    assert len(c.beats) == 1 + 10
    assert all(json.dumps(e).count("heartbeat") == 0 for e in c.events), "a heartbeat is not an event"
    assert json.loads((tmp_path / "run.json").read_text())["next_seq"] == 10

    # A client from before heartbeats, and the stand-in used when nothing is reported: nothing happens, nothing raises.
    old = live.LiveRun(FakeClient(), "run1", background=False, clock=now)
    now.t += 100
    assert old.beat() is False and live.NullRun().beat() is False


def test_heartbeat_survives_a_server_that_was_away(tmp_path):
    c, now, logged = Beating(fail=99, fail_beats=2), Tick(), []
    run = live.LiveRun(c, "run1", background=False, clock=now, log=logged.append)
    run.emit("discover", "started", "discover.started")
    for _ in range(live.MAX_FAILURES):
        run.flush()
    assert run.disabled and len(logged) == 1, "event posting gave up, as before"
    # The heartbeat goes on quietly, at its own pace, and never raises.
    now.t += 30
    assert run.beat() is False and run.disabled
    assert run.beat() is False, "a failed try counts: no hammering"
    now.t += 30
    assert run.beat() is False
    # The server is back: the heartbeat gets through, and event posting is on again.
    c.fail = 0
    now.t += 30
    assert run.beat() is True and not run.disabled and len(logged) == 1
    run.emit("rank", "started", "rank.started")
    assert run.flush() is True and c.events[-1]["type"] == "rank.started"


def test_background_thread_sends_heartbeats_while_idle():
    beat = threading.Event()

    class Slow(Beating):
        def heartbeat(self, run_id, every_s, *, timeout=5):
            super().heartbeat(run_id, every_s, timeout=timeout)
            beat.set()

    c = Slow()
    run = live.LiveRun(c, "run1", interval=0.01, heartbeat=0.05)
    assert beat.wait(5), "the thread sends a heartbeat without any event being emitted"
    run.close()
    assert c.batches == [] and c.beats and c.beats[0][0] == "run1"


def test_client_heartbeat_is_an_empty_events_post(monkeypatch):
    sent = []
    c = client.Client("http://codecop.test", "codecop_ci_x")
    monkeypatch.setattr(c, "request", lambda method, path, body=None, **kw: sent.append((method, path, body, kw)))
    c.heartbeat("run_1", 30)
    assert sent == [("POST", "/api/v1/runs/run_1/events", {"events": [], "heartbeat_s": 30}, {"timeout": 5})]
    c.create_run({"repo": {"name": "demo"}, "engine": "postgres", "tool_version": "0", "scan_id": "scan_abcdef0123", "heartbeat_s": 30}, None)
    assert sent[-1][2]["scan_id"] == "scan_abcdef0123" and sent[-1][2]["heartbeat_s"] == 30
    c.create_run({"repo": {"name": "demo"}, "engine": "postgres", "tool_version": "0"}, None)
    assert "scan_id" not in sent[-1][2] and "heartbeat_s" not in sent[-1][2], "`codecop push` of an old out dir sends neither"


# ---- --changed-since -----------------------------------------------------------------------

@pytest.fixture
def pr_repo(tmp_path):
    root = tmp_path / "shop"
    return root, sample_pr_repo.build(root)


def by_symbol(inv: dict) -> dict[str, dict]:
    return {s["symbol"]: s for s in inv["call_sites"] if s["symbol"]}


def test_changed_since_keeps_changed_files_and_what_changed_code_reaches(pr_repo):
    root, commits = pr_repo
    inv = discover(root)
    sites = by_symbol(inv)
    scope = changed.compute(root, inv, "main")
    assert (scope["base"], scope["head"]) == (commits["base"], commits["head"])
    assert (scope["files_changed"], scope["functions_changed"], scope["call_graph"]) == (2, 2, True)
    # billing.py changed: both of its queries. routes.py changed in `counts`, which calls tenant_counts in store.py:
    # that query is in, though its own file is untouched. `errors` and `audit` did not change: their queries are out.
    assert scope["reasons"] == {sites["invoices"]["id"]: "changed_file", sites["open_invoices"]["id"]: "changed_file",
                                sites["tenant_counts"]["id"]: "reached_from_changed_code"}
    assert sites["recent_errors"]["id"] not in scope["site_ids"] and sites["audit_trail"]["id"] not in scope["site_ids"]
    assert scope["by_reason"] == {"changed_file": 2, "reached_from_changed_code": 1, "table_definition_changed": 0}
    assert scope["sites_total"] == len(inv["call_sites"]) and scope["tables_changed"] == []
    assert "3 of 8 call sites are in scope" in changed.describe(scope)

    # The rank stage plans from the scope alone; with no scope it plans from everything.
    assert changed.restrict(inv) is inv
    try:
        changed.activate(root, inv, "main")
        narrowed = changed.restrict(inv)
        assert {s["symbol"] for s in narrowed["call_sites"]} == {"invoices", "open_invoices", "tenant_counts"}
        assert narrowed["tables"] == inv["tables"], "the agent still gets every table definition"
        plan = rank.plan(narrowed, "clickhouse", depth="paths")
        assert {c["symbol"] for c in plan.items} == {"invoices", "open_invoices", "tenant_counts"}
        assert {c["symbol"] for c in rank.plan(inv, "clickhouse", depth="paths").items} == {
            "invoices", "open_invoices", "tenant_counts", "recent_errors", "audit_trail"}
        stamped = changed.stamp({"engine": "clickhouse"})
        assert stamped["scope"]["site_ids"] == scope["site_ids"] and "reasons" not in stamped["scope"]
    finally:
        changed.clear()
    assert changed.stamp({"engine": "clickhouse"}) == {"engine": "clickhouse"}, "a full scan records no scope"

    # Coverage says why the rest was not examined: the change does not touch it. Nothing is called "examined" that was not.
    ranked = {"engine": "clickhouse", "depth": "paths", "select_sites": 3, "scope": stamped["scope"],
              "shortlist": [{"id": c["id"], "batch": 0} for c in plan.items], "batches": [{"index": 0, "status": "done", "reason": ""}],
              "candidates": [], "rejected": []}
    cov = coverage.compute(inv, ranked)
    reasons = {r["reason"]: r["sites"] for r in cov["not_examined"]}
    assert cov["examined_sites"] == 3 and reasons["unchanged"] == 2 and "not_request_path" not in reasons
    assert cov["examined_sites"] + sum(reasons.values()) == len(inv["call_sites"])
    assert cov["ranked"]["scope"]["ref"] == "main" and cov["ranked"]["scope"]["sites"] == 3


def test_changed_since_sees_deletions_uncommitted_work_and_new_files(pr_repo):
    root, commits = pr_repo
    # Uncommitted: a line added inside `audit`, and a line removed inside `errors` (a deletion leaves no new line behind,
    # but the function around it changed all the same)...
    routes = root / "app" / "routes.py"
    text = routes.read_text()
    assert "    tenant = tenant.strip()\n" in text
    text = text.replace("async def audit(request, tenant: str):\n", "async def audit(request, tenant: str):\n    tenant = tenant.lower()\n")
    routes.write_text(text.replace("    tenant = tenant.strip()\n", ""))
    # ...and a new file, added and not committed (discover reads the files git tracks). Its SQL comment lines look
    # like diff headers once they are prefixed with `+`: they are not.
    (root / "app" / "reports.py").write_text(
        'def monthly(client):\n    return client.query("SELECT tenant_id, count() FROM request_logs GROUP BY tenant_id")\n')
    (root / "schema" / "notes.sql").write_text("++ b/app/store.py\n-- a comment\n@@ -1 +1 @@\n")
    sample_pr_repo.git(root, "add", "app/reports.py", "schema/notes.sql")
    inv = discover(root)
    sites = by_symbol(inv)
    scope = changed.compute(root, inv, commits["base"])
    assert scope["reasons"][sites["audit_trail"]["id"]] == "reached_from_changed_code"
    assert scope["reasons"][sites["recent_errors"]["id"]] == "reached_from_changed_code"
    assert scope["reasons"][sites["monthly"]["id"]] == "changed_file"
    base, lines = changed.changed_lines(root, "main")
    assert base == commits["base"] and set(lines) == {"app/routes.py", "app/billing.py", "app/reports.py", "schema/notes.sql"}
    assert lines["app/reports.py"] == [(1, 2)] and lines["schema/notes.sql"] == [(1, 3)]

    # Nothing changed against HEAD itself once the work is committed away: an empty scope, not a full scan.
    sample_pr_repo.git(root, "add", "-A")
    sample_pr_repo.git(root, "commit", "-q", "-m", "more")
    assert changed.compute(root, discover(root), "HEAD")["site_ids"] == []

    # A table's sorting key is changed and no query is: every query that reads that table is in scope, and only those.
    schema = root / "schema" / "tables.sql"
    assert ") ENGINE = MergeTree ORDER BY (tenant_id, issued_at);" in schema.read_text()
    schema.write_text(schema.read_text().replace(") ENGINE = MergeTree ORDER BY (tenant_id, issued_at);", ") ENGINE = MergeTree ORDER BY issued_at;"))
    inv = discover(root)
    sites = by_symbol(inv)
    scope = changed.compute(root, inv, "HEAD")
    assert scope["tables_changed"] == ["invoices"] and scope["by_reason"]["table_definition_changed"] == 2
    assert {i for i, why in scope["reasons"].items() if why == "table_definition_changed"} == {sites["invoices"]["id"], sites["open_invoices"]["id"]}
    assert sites["tenant_counts"]["id"] not in scope["site_ids"] and sites["audit_trail"]["id"] not in scope["site_ids"]
    assert "2 reading 1 tables whose definition changed" in changed.describe(scope)

    # A ref that is not there (a shallow CI checkout): a clear error, not a silent full scan.
    with pytest.raises(changed.ChangedError, match="fetch-depth"):
        changed.changed_lines(root, "origin/nope")


def test_scan_changed_since_runs_narrowed_and_is_never_uploaded(tmp_path, monkeypatch, signed_in):  # noqa: F811
    root = tmp_path / "demo"
    commits = sample_pr_repo.build(root)
    out = tmp_path / "out"
    seen: dict = {}

    def fake_discover(**kw):
        kw["out"].mkdir(exist_ok=True)
        (kw["out"] / "inventory.json").write_text(json.dumps(discover(root)))

    def fake_rank(**kw):
        inv = changed.restrict(json.loads((kw["out"] / "inventory.json").read_text()))
        seen["symbols"] = sorted(s["symbol"] for s in inv["call_sites"])
        (kw["out"] / "rank.json").write_text(json.dumps(changed.stamp({
            "engine": "clickhouse", "engine_version": "25.8", "generated_at": "2026-11-27T10:05:00+00:00", "select_sites": 3,
            "agent": {"runner": "claude", "model": "opus", "cost_usd": 0.4, "billing": "api_key"}, "shortlist": [], "candidates": [],
            "table_definitions": [], "rejected": [], "batches": []})))

    monkeypatch.setattr(cli, "discover", fake_discover)
    monkeypatch.setattr(cli, "rank", fake_rank)
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")
    result = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--yes", "--changed-since", "main", "--upload"])
    assert result.exit_code == 0, result.output
    assert seen["symbols"] == ["invoices", "open_invoices", "tenant_counts"]
    assert "3 of 8 call sites are in scope" in result.output.replace("\n", " ")
    assert signed_in == [] and "not uploaded" in result.output.replace("\n", " "), "a partial scan is never reported, even with --upload"
    assert changed.ACTIVE is None, "the scope does not outlive the scan"
    scope = changed.scope_of(out)
    assert scope["ref"] == "main" and scope["base"] == commits["base"] and len(scope["site_ids"]) == 3
    # no agent finding; the baseline pass measured the changed statements only
    found = json.loads((out / "findings.json").read_text())["findings"]
    assert all(f["finding"].startswith("B-") and f["id"] in scope["site_ids"] for f in found)
    pushed = CliRunner().invoke(cli.app, ["push", str(root), "--out", str(out), "--yes"])
    assert pushed.exit_code == 1 and "--changed-since" in pushed.output.replace("\n", " ") and signed_in == []

    # A ref git cannot find stops the scan with usage exit 2 before any agent is paid.
    bad = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(tmp_path / "out2"), "--yes", "--changed-since", "origin/nope"])
    assert bad.exit_code == 2 and "fetch-depth" in bad.output.replace("\n", " ")


# ---- codecop ci compare -----------------------------------------------------------------------

def finding(fid: str, label: str, *, severity="high", status="verified", read_rows=1000, table_rows=100_000, read_bytes=80_000,
            file="app/store.py", line=10, scan=True) -> dict:
    out = {"finding": label, "id": fid, "title": f"Slow query {label}", "severity": severity, "confidence": "high", "status": status,
           "summary": "reads 10% of the rows", "site": {"file": file, "line": line, "symbol": f"fn_{fid}"}, "tables": ["logs"]}
    if scan:
        out["scan"] = {"table_rows": table_rows, "read_rows": read_rows, "result_rows": 5, "read_bytes": read_bytes}
    return out


def write_findings(directory, findings: list[dict], *, engine="clickhouse", billing="api_key", cost=1.25, commit="abc1234567890") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "findings.json").write_text(json.dumps({
        "engine": engine, "billing": billing, "agent": {"model": "opus", "cost_usd": cost},
        "repo": {"name": "shop", "commit": commit, "branch": "feature"}, "findings": findings}))


def test_compare_finds_new_and_worse_and_nothing_else():
    base = [finding("a", "Q-001"), finding("b", "Q-002"), finding("c", "Q-003"), finding("d", "Q-004", scan=False), finding("z", "Q-009")]
    head = [
        finding("a", "Q-001", line=44),                                         # the same query, moved: neither new nor worse
        finding("b", "Q-002", read_rows=60_000, read_bytes=4_800_000),          # reads 60x more of the same table
        finding("c", "Q-003", read_rows=5_000, table_rows=500_000, read_bytes=400_000),   # a 5x larger sandbox table, the same share
        finding("d", "Q-004"),                                                  # the base could not benchmark it: nothing to compare
        finding("n", "Q-005", severity="medium", status="failed"),              # not on the base
    ]
    res = cicmd.compare(head, base, "clickhouse")
    assert [f["id"] for f in res["new"]] == ["n"] and [f["id"] for f in res["worse"]] == ["b"] and res["unchanged"] == 3
    worse = res["worse"][0]
    assert worse["ratio"] == 60.0 and worse["before"]["read_rows"] == 1000 and worse["after"]["read_rows"] == 60_000
    assert [f["id"] for f in res["gone"]] == ["z"]
    # In a --changed-since scan only what was in scope can be "no longer reported".
    assert cicmd.compare(head, base, "clickhouse", scope_ids={"a", "b"})["gone"] == []
    assert [f["id"] for f in cicmd.compare(head, base, "clickhouse", scope_ids={"z"})["gone"]] == ["z"]
    # 15% more is the benchmark's own limit for "worse"; bytes count as rows do.
    assert cicmd.compare([finding("a", "Q-001", read_rows=1150)], base)["worse"] == []
    assert len(cicmd.compare([finding("a", "Q-001", read_rows=1160)], base)["worse"]) == 1
    by_bytes = cicmd.compare([finding("a", "Q-001", read_bytes=200_000)], base)["worse"]
    assert by_bytes[0]["metric"] == "read_bytes" and by_bytes[0]["ratio"] == 2.5
    # A query edited in place has a new fingerprint. One base finding and one head finding in the same function, matched
    # by nothing else, are the same query: it is compared (and here worse), not announced as new. Two would be ambiguous.
    edited = cicmd.compare([{**finding("a2", "Q-001", read_rows=50_000), "site": {"file": "app/store.py", "line": 12, "symbol": "fn_a"}}], base)
    assert edited["new"] == [] and edited["worse"][0]["query_edited"] is True and edited["worse"][0]["ratio"] == 50.0
    assert "a" not in [f["id"] for f in edited["gone"]]
    calmer = cicmd.compare([{**finding("a2", "Q-001", read_rows=900), "site": {"file": "app/store.py", "line": 12, "symbol": "fn_a"}}], base)
    assert (calmer["new"], calmer["worse"], calmer["unchanged"]) == ([], [], 1)
    two = [{**finding(i, "Q-00x"), "site": {"file": "app/store.py", "line": 12, "symbol": "fn_a"}} for i in ("a2", "a3")]
    assert len(cicmd.compare(two, base)["new"]) == 2
    # A --changed-since scan: the same SQL on a table the change did not touch, measured on a table of another size (one
    # whole ClickHouse granule of a 5x larger table), is not worse; on a table whose definition changed, or at the same
    # size, it still is.
    granule = [finding("a", "Q-001", read_rows=8192, table_rows=500_000)]
    assert cicmd.compare(granule, base)["worse"] != []
    assert cicmd.compare(granule, base, tables_changed=set())["worse"] == []
    assert cicmd.compare(granule, base, tables_changed={"public.logs"})["worse"] != []
    assert cicmd.compare([finding("a", "Q-001", read_rows=8192)], base, tables_changed=set())["worse"] != []
    # No base run: nothing is called new, nothing worse.
    none = cicmd.compare(head, None, "clickhouse")
    assert (none["compared"], none["new"], none["worse"]) == (False, [], [])

    results = [res]
    assert cicmd.threshold(results, "never") == []
    assert cicmd.threshold(results, "new") == ["1 new finding"]
    assert cicmd.threshold(results, "worse") == ["1 query got worse"]
    assert len(cicmd.threshold(results, "any")) == 2
    assert cicmd.threshold(results, "high") == ["1 new or worse at severity high or above"]      # the worse one is high, the new one medium
    assert cicmd.threshold(results, "medium") == ["2 new or worse at severity medium or above"]
    assert cicmd.threshold(results, "critical") == []
    assert cicmd.threshold([none], "any") == []


def run_compare(*args):
    return CliRunner().invoke(cli.app, ["ci", "compare", *[str(a) for a in args]])


def test_ci_compare_writes_the_comment_and_sets_the_exit_code(tmp_path):
    repo, head, base = tmp_path / "shop", tmp_path / "head", tmp_path / "base"
    repo.mkdir()
    write_findings(base, [finding("a", "Q-001"), finding("b", "Q-002")], commit="base000111222")
    write_findings(head, [finding("a", "Q-001"), finding("b", "Q-002", read_rows=90_000), finding("n", "Q-003", file="app/x|y.py")])
    (head / "rank.json").write_text(json.dumps({"scope": {
        "mode": "changed_since", "ref": "origin/main", "base": "base000111222", "files_changed": 2, "functions_changed": 1, "sites": 3,
        "sites_total": 40, "by_reason": {"changed_file": 2, "reached_from_changed_code": 1}, "site_ids": ["a", "b", "n"]}}))
    md, js = tmp_path / "o" / "comment.md", tmp_path / "o" / "result.json"

    done = run_compare(repo, "--out", head, "--base-out", base, "--markdown", md, "--json", js, "--quiet")
    assert done.exit_code == 0, done.output
    body = md.read_text()
    assert body.splitlines()[0] == cicmd.MARKER
    assert "### CodeCop · 1 new · 1 worse · 2 verified fixes" in body and "`abc1234` vs `main` scan of `base000` · 3 call sites in scope of 40 · cost $1.25" in body
    assert "| Q-003 | high | `app/x\\|y.py:10` `fn_n` | Slow query Q-003 | Verified win: reads 10% of the rows |" in body
    assert "| Q-002 | high | `app/store.py:10` `fn_b` | 1.0K rows of 100.0K (1.0%), 80.0K bytes | 90.0K rows of 100.0K (90%), 80.0K bytes | 90.0x rows |" in body
    assert "3 of 40 call sites (2 in 2 changed files, 1 reached from 1 changed functions)" in body
    assert "Agent cost $1.25, billed to the API key." in body and "est." not in body, "an API key was billed: not an estimate"
    assert "--fail-on" not in body
    result = json.loads(js.read_text())
    assert (result["new"], result["worse"], result["failed"], result["exit_code"], result["compared"]) == (1, 1, False, 0, True)
    assert result["agent"] == {"cost_usd": 1.25, "billing": "api_key"} and "site_ids" not in result["scope"]

    # The same comparison with a threshold: the comment is still written, the exit code is 3.
    for level, code in (("any", 3), ("new", 3), ("worse", 3), ("high", 3), ("critical", 0), ("never", 0)):
        got = run_compare(repo, "--out", head, "--base-out", base, "--markdown", md, "--json", js, "--quiet", "--fail-on", level)
        assert got.exit_code == code, (level, got.output)
        assert json.loads(js.read_text())["exit_code"] == code
        assert (f"`--fail-on {level}`: **failed**" in md.read_text()) == (code == 3)
    assert run_compare(repo, "--out", head, "--base-out", base, "--fail-on", "sometimes").exit_code == 2
    assert run_compare(repo, "--out", tmp_path / "empty", "--base-out", base).exit_code == 1

    # A plan login is an estimate and says so.
    write_findings(head, [finding("a", "Q-001")], billing="plan")
    assert "Agent est. cost $1.25 at API rates (not billed per token)." in run_compare(repo, "--out", head, "--base-out", base).output
    # Nothing new, nothing worse: one short comment, exit 0 even with a threshold.
    clean = run_compare(repo, "--out", head, "--base-out", base, "--fail-on", "any")
    assert clean.exit_code == 0 and "### CodeCop · No new findings" in clean.output


class Console_(BaseHTTPRequestHandler):
    """The two console routes `codecop ci compare` reads, and the token it sent."""
    runs: list[dict] = []
    bundles: dict[str, dict] = {}
    seen: list[tuple[str, str]] = []
    status = 200

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("Authorization", "")))
        if self.status != 200:
            return self._send(self.status, {"code": "insufficient_scope", "detail": "This route needs the scope `runs:read`."})
        if self.path == "/api/v1/me":
            return self._send(200, {"user": None, "orgs": [{"slug": "acme"}], "token": {"kind": "ci", "org": "acme"}})
        if self.path.startswith("/api/v1/orgs/acme/runs?"):
            from urllib.parse import parse_qs, urlsplit
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            rows = [r for r in self.runs if r["branch"] == q["branch"] and r["engine"] == q["engine"] and q["state"] == "completed"]
            return self._send(200, {"data": rows, "next_cursor": None, "total": len(rows)})
        run_id = self.path.split("/")[-2]
        return self._send(200, self.bundles[run_id]) if run_id in self.bundles else self._send(404, {"code": "not_found"})

    def _send(self, status: int, body: dict):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def http():
    servers = []

    def serve(handler) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield serve
    for s in servers:
        s.shutdown()
        s.server_close()


def test_coverage_line_compares_with_the_base_only_for_a_full_scan(tmp_path, monkeypatch):
    # a scan scoped to the change judges only what it touches: no drop against the base's full scan
    repo, head, base = tmp_path / "shop", tmp_path / "head", tmp_path / "base"
    repo.mkdir()
    write_findings(base, [finding("a", "Q-001")], commit="base000111222")
    write_findings(head, [finding("a", "Q-001")])
    share = {str(base): 37.5, str(head): 12.5}
    monkeypatch.setattr(coverage, "from_out_dir", lambda out, *a, **k: {"judged_share": share[str(out)], "judged_measured_share": 12.5, "sites": 8})
    md = tmp_path / "comment.md"
    assert run_compare(repo, "--out", head, "--base-out", base, "--markdown", md, "--quiet").exit_code == 0
    assert "coverage 12.5% of 8 query and write sites (12.5% measured), -25.0" in md.read_text()
    (head / "rank.json").write_text(json.dumps({"scope": {"mode": "changed_since", "ref": "origin/main", "sites": 0, "sites_total": 8,
                                                          "site_ids": []}}))
    assert run_compare(repo, "--out", head, "--base-out", base, "--markdown", md, "--quiet").exit_code == 0
    assert "coverage 12.5% of 8 query and write sites (12.5% measured)\n" in md.read_text()


def test_ci_compare_reads_the_base_branch_from_the_console(tmp_path, monkeypatch, http):
    Console_.seen, Console_.status = [], 200
    Console_.runs = [
        {"id": "run_other", "branch": "main", "engine": "clickhouse", "commit": "0000", "bundle_received_at": "2026-11-27T10:00:00Z",
         "project": {"name": "another-repo"}, "links": {"console": "http://c/t/acme/runs/run_other"}},
        {"id": "run_base", "branch": "main", "engine": "clickhouse", "commit": "base000111222", "bundle_received_at": "2026-11-27T09:00:00Z",
         "project": {"name": "shop"}, "links": {"console": "http://c/t/acme/runs/run_base"}}]
    Console_.bundles = {"run_base": {"findings": {"findings": [finding("a", "Q-001")]}}}
    url = http(Console_)
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODECOP_SERVER", url)
    monkeypatch.setenv("CODECOP_TOKEN", "codecop_ci_SECRETSECRET")
    repo, head = tmp_path / "shop", tmp_path / "head"
    repo.mkdir()
    write_findings(head, [finding("a", "Q-001"), finding("n", "Q-002", severity="critical")])

    done = run_compare(repo, "--out", head, "--base-branch", "main", "--fail-on", "critical")
    assert done.exit_code == 3, done.output
    assert "Compared with the latest run of `main`: [run_base](http://c/t/acme/runs/run_base) at `base000111`." in done.output
    assert "| Q-002 | critical |" in done.output and "Q-001 |" not in done.output
    assert [p.split("?")[0] for p, _ in Console_.seen] == ["/api/v1/me", "/api/v1/orgs/acme/runs", "/api/v1/orgs/acme/runs/run_base/bundle"]
    assert {a for _, a in Console_.seen} == {"Bearer codecop_ci_SECRETSECRET"}
    assert "SECRETSECRET" not in done.output, "the token is never printed"

    # No run of that branch yet: the comment says so, and nothing fails.
    none = run_compare(repo, "--out", head, "--base-branch", "release", "--fail-on", "any")
    assert none.exit_code == 0 and "### CodeCop · no run of `release` to compare with" in none.output and "reported 2 findings" in none.output
    # A token without the scope, or no token: exit 1 with the scope named, and still no secret in the output.
    Console_.status = 403
    refused = run_compare(repo, "--out", head)
    assert refused.exit_code == 1 and "runs:read" in refused.output and "SECRETSECRET" not in refused.output
    monkeypatch.delenv("CODECOP_TOKEN")
    monkeypatch.setattr(client, "load_token", lambda server: None)
    assert run_compare(repo, "--out", head).exit_code == 1


# ---- codecop ci comment -----------------------------------------------------------------------

class GitHub(BaseHTTPRequestHandler):
    """Enough of the GitHub REST API for one comment: list (paged), create, update."""
    comments: list[dict] = []
    calls: list[tuple[str, str, str]] = []
    deny = False

    def _handle(self, method: str):
        type(self).calls.append((method, self.path, self.headers.get("Authorization", "")))
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.deny:
            return self._send(403, {"message": "Resource not accessible by integration"})
        parts = self.path.split("?")[0].split("/")
        if method == "GET" and parts[-1] == "comments":
            page = int(self.path.split("page=")[-1]) if "page=" in self.path else 1
            return self._send(200, self.comments[(page - 1) * 100:page * 100])
        if method == "POST":
            made = {"id": 500 + len(self.comments), "body": body["body"], "html_url": f"https://github.test/c/{500 + len(self.comments)}"}
            type(self).comments.append(made)
            return self._send(201, made)
        if method == "PATCH":
            target = next(c for c in self.comments if c["id"] == int(parts[-1]))
            target["body"] = body["body"]
            return self._send(200, {**target, "html_url": f"https://github.test/c/{target['id']}"})
        return self._send(404, {"message": "Not Found"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")

    _send = Console_._send
    log_message = Console_.log_message


def test_ci_comment_posts_once_and_updates_the_same_comment(tmp_path, monkeypatch, http):
    GitHub.comments = [{"id": n, "body": f"someone's comment {n}"} for n in range(130)]      # the marker is not on the first page
    GitHub.calls, GitHub.deny = [], False
    url = http(GitHub)
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_SECRETSECRET")
    monkeypatch.setenv("GITHUB_API_URL", url)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    file = tmp_path / "comment.md"
    file.write_text(cicmd.MARKER + "\n### CodeCop: 1 new finding\n")

    first = CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file)])
    assert first.exit_code == 0 and "Comment created on acme/shop#7: https://github.test/c/630" in first.output
    assert len(GitHub.comments) == 131 and GitHub.comments[-1]["body"].startswith(cicmd.MARKER)
    assert [m for m, _, _ in GitHub.calls] == ["GET", "GET", "POST"] and GitHub.calls[-1][1] == "/repos/acme/shop/issues/7/comments"

    # A later push: the same comment is edited, no second one appears.
    file.write_text(cicmd.MARKER + "\n### CodeCop: no new findings\n")
    second = CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file)])
    assert second.exit_code == 0 and "Comment updated on acme/shop#7" in second.output
    assert len(GitHub.comments) == 131 and "no new findings" in GitHub.comments[-1]["body"]
    assert GitHub.calls[-1][:2] == ("PATCH", "/repos/acme/shop/issues/comments/630")
    assert {a for _, _, a in GitHub.calls} == {"Bearer ghs_SECRETSECRET"}
    assert "SECRETSECRET" not in first.output + second.output

    # A body without the marker gets it, so the next run finds the comment again. --pr and --repo override the environment.
    file.write_text("plain text\n")
    GitHub.comments = []
    assert CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file), "--pr", "9", "--repo", "acme/other"]).exit_code == 0
    assert GitHub.calls[-1][:2] == ("POST", "/repos/acme/other/issues/9/comments") and GitHub.comments[-1]["body"].startswith(cicmd.MARKER)

    # A token that may not comment (a pull request from a fork): exit 1, GitHub's reason, no secret.
    GitHub.deny = True
    denied = CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file)])
    flat = " ".join(denied.output.split())
    assert denied.exit_code == 1 and "403" in flat and "not accessible" in flat and "SECRETSECRET" not in flat
    monkeypatch.delenv("GITHUB_TOKEN")
    assert CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file)]).exit_code == 1
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/12/merge")
    assert cicmd._pull_number() == 12
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert CliRunner().invoke(cli.app, ["ci", "comment", "--file", str(file)]).exit_code == 2, "not a pull request: nothing to comment on"


# ---- the cost label ------------------------------------------------------------------------

def test_the_report_says_billed_when_an_api_key_paid(tmp_path):
    out, stages = out_dir_with_stages(tmp_path)
    for fn in stages.values():
        fn()
    data = {**json.loads((out / "findings.json").read_text()), "profile": []}
    html = report.render_html({**data, "billing": "api_key"})
    assert "billed to an API key" in html and "est. cost" not in html
    assert "est. cost" in report.render_html({**data, "billing": "plan"}) and "est. cost" in report.render_html({**data, "billing": ""})
    assert cli._cost({"cost_usd": 2, "billing": "api_key"}) == "cost $2.00 (billed to the API key)"
    assert cli._cost({"cost_usd": 2, "billing": "plan"}).startswith("est. cost $2.00")


def test_the_comment_says_whose_key_paid_on_a_hosted_runner(tmp_path, monkeypatch):
    """The agent CLI sees a placeholder key on a hosted runner: the job's billing source says whose key paid. CodeCop's
    own key ("qopt", its stored code) bills nobody: an estimate, no "billed to"."""
    repo, head, base = tmp_path / "shop", tmp_path / "head", tmp_path / "base"
    repo.mkdir()
    write_findings(base, [finding("a", "Q-001")], commit="base000111222")
    write_findings(head, [finding("a", "Q-001")])
    for source, words in (("qopt", "Agent est. cost $1.25 at API rates."), ("org", "Agent cost $1.25, billed to your API key."),
                          ("", "Agent cost $1.25, billed to the API key.")):
        monkeypatch.setenv("CODECOP_BILLING_SOURCE", source)
        md = tmp_path / f"c-{source or 'none'}.md"
        done = run_compare(repo, "--out", head, "--base-out", base, "--markdown", md, "--quiet")
        assert done.exit_code == 0, done.output
        body = md.read_text()
        assert words in body, (source, body)
        if source == "qopt":
            assert "billed" not in body and "est. cost $1.25" in body


# ---- the GitHub Action: what can be checked without a runner -------------------------------

ACTION_DIR = Path(__file__).resolve().parents[2] / ".github" / "actions" / "codecop-scan"


def test_action_scripts_are_runnable_and_quiet_about_secrets():
    text = (ACTION_DIR / "action.yml").read_text()
    scripts = sorted((ACTION_DIR / "scripts").glob("*.sh"))
    assert {p.name for p in scripts} == set(re.findall(r"scripts/([a-z]+\.sh)", text)), "every script is a step, every step a script"
    for path in scripts:
        body = path.read_text()
        assert path.stat().st_mode & 0o111, f"{path.name} is not executable"
        assert subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode == 0, path.name
        assert not re.search(r"^\s*set\s+-[a-z]*x", body, re.M), f"{path.name} turns on tracing"
        for line in body.splitlines():
            printed = re.search(r"\b(echo|printf|cat)\b", line)
            assert not (printed and re.search(r"\$\{?(CODECOP_TOKEN|ANTHROPIC_API_KEY|GITHUB_TOKEN)\b", line)), f"{path.name}: {line.strip()}"
    # The outputs the scripts write are the ones the action reads, and secrets are passed as env, never as arguments.
    written = set(re.findall(r"output ([a-z-]+) ", "".join(p.read_text() for p in scripts)))
    assert set(re.findall(r"steps\.[a-z]+\.outputs\.([a-z-]+)", text)) <= written
    assert not re.search(r"run:.*\$\{\{\s*(inputs\.(codecop-token|anthropic-api-key|github-token)|secrets\.)", text)
    # the repository ships the scan as an example, not an active workflow (its own workflows only publish the CLI)
    workflows = ACTION_DIR.parents[1] / "workflows"
    active = [p.name for p in (workflows.glob("*.y*ml") if workflows.is_dir() else []) if "codecop-scan" in p.read_text()]
    assert active == [], "the repository ships an example, not an active workflow"


def test_action_and_example_parse_and_agree():
    yaml = pytest.importorskip("yaml")       # not a dependency of the CLI: this runs where PyYAML happens to be installed
    action = yaml.safe_load((ACTION_DIR / "action.yml").read_text())
    example = yaml.safe_load((ACTION_DIR.parents[2] / "examples" / "github-actions" / "codecop-scan.yml").read_text())
    text = (ACTION_DIR / "action.yml").read_text()
    assert action["runs"]["using"] == "composite" and all(s["shell"] == "bash" for s in action["runs"]["steps"])
    assert set(re.findall(r"inputs\.([a-z-]+)", text)) == set(action["inputs"]), "every input is declared and used"
    assert {s.get("id") for s in action["runs"]["steps"]} >= set(re.findall(r"steps\.([a-z]+)\.outputs", text))
    events = example.get("on") or example.get(True)        # YAML 1.1 reads the key `on` as true
    assert {"schedule", "pull_request"} <= set(events) and example["permissions"]["pull-requests"] == "write"
    steps = example["jobs"]["scan"]["steps"]
    uses = next(s for s in steps if "codecop-scan" in str(s.get("uses")))
    required = {name for name, spec in action["inputs"].items() if spec.get("required")}
    assert required <= set(uses["with"]) <= set(action["inputs"])
    assert next(s for s in steps if "checkout" in str(s.get("uses")))["with"]["fetch-depth"] == 0
