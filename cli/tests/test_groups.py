"""Scan groups (groups.py) and the group benchmark (groupbench.py).

Tests marked `sandbox` start a real ClickHouse container from an image that is already pulled and are skipped when
there is no runtime or no image."""

import json
import subprocess

import pytest

from codecop import bench, client, groupbench, groups, groups_view
from codecop.engines.base import Measurement, SandboxError, find_runtime


# ---- parsed predicates --------------------------------------------------------------------------------------------


# ---- detection ----------------------------------------------------------------------------------------------------

A = "SELECT count() AS n FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime}"
B = "SELECT sum(value) AS total, max(value) AS top FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime}"
C = ("SELECT kind, count() AS n, sum(value) AS v FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime} AND value > 500 "
     "GROUP BY kind ORDER BY kind")
D = ("WITH x AS (SELECT kind, value FROM events WHERE tenant = {t:String}) "
     "SELECT (SELECT count() FROM x) AS n, (SELECT sum(value) FROM x) AS total")
E = "SELECT kind, uniqExact(id) AS users FROM events WHERE tenant = {t:String} AND ts >= {s:DateTime} GROUP BY kind"


def _site(i, sql, loop=True, origins=None, **kw):
    s = {"id": f"s{i}", "file": "job/run.go", "line": 10 + i, "symbol": "(*Job).Run", "statement": "select", "sql": sql, "engine": "clickhouse",
         "tables": ["events"], "is_test": False, "origins": origins or [], "origin_count": len(origins or [])}
    if loop:
        s["loop_context"] = [{"hop": 0, "file": "job/run.go", "line": 5, "function": "(*Job).Run", "kind": "per-item", "verified": True}]
    s.update(kw)
    return s


def _inventory():
    return {"repo": {"name": "demo"}, "call_sites": [_site(1, A), _site(2, B), _site(3, C), _site(4, D), _site(5, E),
                                                     _site(6, "SELECT * FROM other WHERE tenant = $1", loop=False)]}


class _W:
    """A matched workload as patterns.Workload exposes it."""
    def __init__(self, queries, sites=None, texts=None):
        self.engine, self.window_hours, self.total_bytes, self.total_runs = "clickhouse", 7.4, 10_000, 100
        self.queries, self.sites, self.texts = queries, sites or {}, texts or {}


def test_production_shapes_whose_counts_agree_are_a_group_unless_their_code_has_different_entry_points():
    qs = [{"hash": "h1", "executions": 38, "read_bytes": 3000, "match": "none"}, {"hash": "h2", "executions": 38, "read_bytes": 1000, "match": "none"},
          {"hash": "h3", "executions": 39, "read_bytes": 500, "match": "none"}, {"hash": "h4", "executions": 900, "read_bytes": 500, "match": "none"}]
    texts = {"h1": "SELECT count() FROM logs WHERE tenant_id = ? AND ts >= ?", "h2": "SELECT uniq(u) FROM logs WHERE tenant_id = ? AND ts >= ?",
             "h3": "SELECT max(ts) FROM logs WHERE tenant_id = ?", "h4": "SELECT sum(x) FROM logs WHERE tenant_id = ?"}
    data = groups.detect({"call_sites": []}, [_W(qs, texts=texts)])
    g = data["groups"][0]
    assert len(data["groups"]) == 1 and g["confidence"] == "counts_agree" and g["member_count"] == 3
    assert {m["hash"] for m in g["members"]} == {"h1", "h2", "h3"} and all(m["sql_from"] == "query_log" and m["located"] == "none" for m in g["members"])
    assert g["measured"]["read_bytes"] == 4500 and g["measured"]["share_of_read_bytes"] == 0.45
    assert data["summary"]["read_bytes_once"] == 4500 and data["summary"]["share_of_read_bytes_once"] == 0.45
    # the same counts from two different jobs are not one cycle
    sites = {"a": {"match": "exact", "hashes": ["h1"], "executions": 38, "read_bytes": 3000},
             "b": {"match": "exact", "hashes": ["h2"], "executions": 38, "read_bytes": 1000}}
    qs2 = [dict(q, match="exact", site_ids=[s]) for q, s in zip(qs[:2], "ab")]
    inv = {"call_sites": [{**_site(0, texts["h1"], loop=False, origins=[{"kind": "job", "name": "one", "file": "x", "line": 1}]), "id": "a"},
                          {**_site(0, texts["h2"], loop=False, origins=[{"kind": "job", "name": "two", "file": "y", "line": 1}]), "id": "b"}]}
    assert groups.detect(inv, [_W(qs2, sites, texts)])["groups"] == []


# ---- mechanical variants ------------------------------------------------------------------------------------------

def _cands():
    return [{"finding": f"Q-00{i}", "id": f"s{i}", "baseline_sql": sql, "params": {"t": "acme", "s": "2026-11-01 00:00:00"},
             "tables": ["events"], "variants": [], "site": {"file": "job/run.go", "line": 10 + i}, "sql_from": "code"}
            for i, sql in enumerate((A, B, C, D, E), 1)]


def _profile(rows=200_000):
    return {"tables": [{"name": "events", "rows": rows, "rows_basis": "", "rows_confidence": "low", "columns": [
        {"name": "id", "kind": "unique"}, {"name": "tenant", "kind": "key", "distinct": 50},
        {"name": "kind", "kind": "categorical", "values": [{"value": v, "weight": 1} for v in ("a", "b", "c", "d")]},
        {"name": "value", "kind": "int", "min": 0, "max": 1000}, {"name": "ts", "kind": "timestamp", "days_back": 30},
        {"name": "payload", "kind": "text", "avg_len": 300}],
        "fixtures": [{"id": "Q-001+Q-002+Q-003+Q-004+Q-005", "share": 0.05, "min_rows": 500, "values": [{"column": "tenant", "value": "acme"}]}]}]}


def _rank():
    return {"engine": "clickhouse", "engine_version": "25.8", "candidates": _cands(), "agent": {"cost_usd": 0}, "shortlist": [], "rejected": [],
            "table_definitions": [{"name": "events", "source": "code", "create_sql":
                                   "CREATE TABLE events (id String, tenant String, kind String, value UInt32, ts DateTime, payload String) "
                                   "ENGINE = MergeTree ORDER BY (tenant, ts)"}]}


def test_a_group_whose_members_do_not_run_is_not_judged_and_says_why():
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, {**_rank(), "candidates": []}, _profile())
    g = doc["groups"][0]
    o = groupbench.outcome(g, None, next(p for p in plans if p["id"] == g["id"]))
    assert o["state"] == "not_judged" and o["reason"] == "group_member_not_runnable" and o["next_step"] == "connect_read_only_pull"


def test_upload_carries_codes_counts_and_normalized_text_only():
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    up = groupbench.for_upload(doc)
    text = json.dumps(up)
    assert "acme" not in text, "no parameter value, no fixture value"
    shared = next(g for g in up["groups"] if g["kind"] == "shared_scan")
    assert "{t:String}" not in text and "{g0" not in text and "tenant = ?" in shared["variants"][0]["normalized_sql"]
    assert client.find_forbidden({"groups": up}) == []
    assert "normalized_sql" not in json.dumps(groupbench.for_upload(doc, with_text=False))


def test_people_facing_words_never_say_blocked():
    for words in (groupbench.WORDS.values(), groupbench.STATE_WORDS.values()):
        for w in words:
            assert "blocked" not in w.lower() and "blocker" not in w.lower()
    doc = groups.detect(_inventory())
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    page = groups_view.html_section(doc)
    assert "Statements that read the same rows" in page and "blocked" not in page.lower()
    assert "blocked" not in "\n".join(groups_view.summary_lines(doc)).lower()
    assert "blocked" not in groupbench.handoff(doc["groups"][0]).lower()


def test_a_wrong_derivation_is_never_a_win_on_the_verdict_rules():
    base, var = Measurement(ok=True, read_rows=1000, read_bytes=100_000, result_rows=5), Measurement(ok=True, read_rows=300, read_bytes=30_000, result_rows=5)
    assert bench.verdict(base, var, True, match=False)[0] == "rejected"
    assert bench.verdict(base, var, True, match=None, why="not compared")[0] == "mixed"
    assert bench.verdict(base, var, True, match=True)[0] == "win"


# ---- the sandbox: a correct combined query passes, one that drops or double-counts a member's rows fails ------------

def _runtime_or_skip(image):
    try:
        rt = find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")
    if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(f"{image} is not pulled")


def _two_load_groups():
    """The rank and profile of test_groups plus a statement on a table no member reads: bench loads two table groups."""
    rank = _rank()
    rank["candidates"].append({"finding": "Q-009", "id": "s9", "baseline_sql": "SELECT count() AS n FROM other WHERE tenant = {t:String}",
                               "params": {"t": "acme"}, "tables": ["other"], "variants": [], "site": {"file": "x.go", "line": 1}, "sql_from": "code"})
    rank["table_definitions"].append({"name": "other", "source": "code",
                                      "create_sql": "CREATE TABLE other (id String, tenant String) ENGINE = MergeTree ORDER BY tenant"})
    prof = _profile()
    prof["tables"].append({"name": "other", "rows": 2_000, "rows_basis": "", "rows_confidence": "low",
                           "columns": [{"name": "id", "kind": "unique"}, {"name": "tenant", "kind": "key", "distinct": 5}]})
    return rank, prof


def test_the_group_hook_runs_each_plan_once_in_the_load_group_that_holds_its_members():
    doc = groups.detect(_inventory())
    rank, prof = _two_load_groups()
    prof, plans = groupbench.prepare(doc, rank, prof)
    assert len(bench.plan_groups(rank, {}, {}, {}, {}, (), {})) == 2
    ran = []
    real = groupbench.run_all
    groupbench.run_all = lambda sb, todo, runs, log, tables: [ran.append((p["id"], [t["name"] for t in tables])) or {"id": p["id"]} for p in todo]
    try:
        hook = groupbench.after_scale(doc, plans, 1, lambda msg: None)
        other = hook(None, [{"name": "other", "ok": True}], prof, 1.0, findings={"Q-009"})
        events = hook(None, [{"name": "events", "ok": True}], prof, 1.0, findings={f"Q-00{i}" for i in range(1, 6)})
        assert other == [] and {r["id"] for r in events} == {p["id"] for p in plans}
        assert all(names == ["events"] for _, names in ran), "every plan ran on the load group holding its table"
        # members split over two load groups: not run as one unit, said once, never measured on a table that is gone
        split = groupbench.after_scale(doc, plans, 1, lambda msg: None)
        shared = next(p for p in plans if p["kind"] == "shared_scan")
        first = split(None, [{"name": "events", "ok": True}], prof, 0.1, findings={"Q-001"})
        again = split(None, [{"name": "events", "ok": True}], prof, 0.1, findings={"Q-002", "Q-003"})
        said = [r for r in first + again if r["id"] == shared["id"]]
        assert len(said) == 1 and said[0]["skip"] == "sandbox_table_not_loaded" and "different table groups" in said[0]["error"]
    finally:
        groupbench.run_all = real


# ---- the stage file, the CLI, the bundle --------------------------------------------------------------------------

def _out(tmp_path):
    out = tmp_path / ".codecop"
    out.mkdir()
    inv = {**_inventory(), "generated_at": "2026-11-28T00:00:00+00:00", "repo": {"name": "demo", "commit": "abc1234", "branch": "main"},
           "summary": {"sites": 6, "files_scanned": 1}, "tables": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    return out


def test_the_bundle_carries_groups_without_values_or_database_names(tmp_path):
    from pathlib import Path
    out = _out(tmp_path)
    old, _ = client.build_bundle(out)
    assert "groups" not in old, "an out dir from before groups sends none"
    doc = groups.detect(json.loads((out / "inventory.json").read_text()))
    _, plans = groupbench.prepare(doc, _rank(), _profile())
    doc = groupbench.results_into(doc, plans, {"scales": []})
    doc["groups"][0]["members"][0]["sql"] = "SELECT secret"             # anything not on the list is dropped
    doc["groups"][0]["members"][0]["measured"] = {"executions": 1, "host": "db.internal"}
    doc["groups"][0]["variants"][0]["setup"] = ["CREATE TABLE x AS SELECT 'acme-secret-value'"]
    (out / "groups.json").write_text(json.dumps(doc))
    bundle, _ = client.build_bundle(out)
    sent = json.dumps(bundle["groups"])
    assert "secret" not in sent and "db.internal" not in sent and "acme" not in sent and "{t:String}" not in sent
    assert client.find_forbidden(bundle) == []
    assert any("scan groups" in line for line in client.describe_upload(bundle))
    bare, _ = client.build_bundle(out, observed_text=False)
    assert "normalized_sql" not in json.dumps(bare["groups"])
    scrubbed = groupbench.for_upload({"groups": [{**doc["groups"][1], "shared_filter": [
        {"column": "t", "op": "eq", "text": "proddb.events.t = ?", "equality": True}]}]}, databases={"proddb"})
    assert "proddb" not in json.dumps(scrubbed)
    jsonschema = pytest.importorskip("jsonschema")
    root = Path(__file__).parents[2]
    schema = json.loads((root / "schemas" / "run_bundle.schema.json").read_text())
    jsonschema.validate(bundle["groups"], {**schema["$defs"]["groups"], "$defs": schema["$defs"]})
