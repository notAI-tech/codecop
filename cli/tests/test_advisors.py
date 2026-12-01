"""Both access-path advisors behind one stage file, one bundle shape, one view and one bench record (codecop/advisors.py):
whose statements are whose (a PostgreSQL statement never reaches the ClickHouse advisor, nor the reverse), advisor.json
files from before both advisors shared it, the shared shape of either engine against the schema, one report section for
both, the plans of table suggestions placed in the report, and the bench record written while the bench runs."""

import json
from pathlib import Path

import pytest

from codecop import advisor as PG, advisor_bench as AB, advisor_ch as CH, advisor_view as V, advisors, client

ROOT = Path(__file__).parents[2]
CREATE_CALLS = ("CREATE TABLE calls (tenant_id String, started_at DateTime, tool String, body String) ENGINE = MergeTree "
                "ORDER BY (tenant_id, started_at)")
ENTRIES = "CREATE TABLE entries (id bigint PRIMARY KEY, feed_id bigint NOT NULL, status text NOT NULL, published_at timestamptz NOT NULL)"


def _site(i, sql, engine, table):
    return {"id": f"s{i}", "file": f"app/q{i}.go", "line": i + 1, "sql": sql, "statement": "select", "engine": engine, "tables": [table],
            "resolution": "literal", "origin_count": 1, "in_loop": False, "role": "app", "sql_hash": f"h{i}"}


def _mixed(pg_engine="postgres", blank=True):
    sites = [_site(0, "SELECT id FROM entries WHERE feed_id = $1 ORDER BY published_at DESC LIMIT 20", pg_engine, "entries"),
             _site(1, "SELECT body FROM calls WHERE tool = 'x' AND started_at >= now() - INTERVAL 1 DAY", "clickhouse", "calls")]
    if blank:
        # no engine: in a repository with both engines it belongs to neither advisor
        sites.append(_site(2, "SELECT id FROM entries WHERE status = $1 ORDER BY published_at LIMIT 5", "", "entries"))
        sites.append(_site(3, "SELECT body FROM calls WHERE body = 'y'", "", "calls"))
    return {"call_sites": sites, "tables": [
        {"name": "entries", "columns": [{"name": c, "type": "text"} for c in ("id", "feed_id", "status", "published_at")]},
        {"name": "calls", "engine": "MergeTree", "order_by": "(tenant_id, started_at)",
         "columns": [{"name": c, "type": "String"} for c in ("tenant_id", "tool", "body")] + [{"name": "started_at", "type": "DateTime"}]}]}


def test_whose_statements_are_whose():
    inv = _mixed()
    assert advisors.owns("postgres", "postgres", inv) and not advisors.owns("clickhouse", "postgres", inv)
    assert not advisors.owns("", "postgres", inv) and not advisors.owns("", "clickhouse", inv)
    assert advisors.statement_engines(inv) == ["clickhouse", "postgres"]
    only_pg = {"call_sites": [s for s in inv["call_sites"] if s["engine"] != "clickhouse"], "tables": inv["tables"]}
    assert advisors.owns("", "postgres", only_pg) and not advisors.owns("", "clickhouse", only_pg)
    assert advisors.run_engines(inv, {"engine": "postgres"}) == ["postgres"]
    assert advisors.run_engines(inv, None) == ["clickhouse", "postgres"] and advisors.run_engines(inv, None, "clickhouse") == ["clickhouse"]


def test_a_postgres_statement_never_reaches_the_clickhouse_advisor_nor_the_reverse():
    inv = _mixed()
    pg = PG.advise(inv, {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "entries", "create_sql": ENTRIES}]})
    refs = {st["ref"] for st in pg["statements"]}
    assert refs == {"site:s0"}                               # not the ClickHouse statement, not the one with no engine
    assert all(sv["statement"] == "site:s0" for s in pg["table_suggestions"] for sv in s["serves"])
    ch = CH.detect(inv, None, None, None, None)
    served = {sv["statement"] for s in ch["table_suggestions"] for sv in s["serves"]}
    uses = {st["ref"] for t in ch["tables"] for st in t["statements"]}
    assert uses <= {"site:s1"} and served <= {"site:s1"}
    # with the ClickHouse statement gone, the one with no engine is PostgreSQL's
    alone = {"call_sites": [s for s in inv["call_sites"] if s["engine"] != "clickhouse" and s["tables"] == ["entries"]], "tables": inv["tables"]}
    pg2 = PG.advise(alone, {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "entries", "create_sql": ENTRIES}]})
    assert {st["ref"] for st in pg2["statements"]} == {"site:s0", "site:s2"}


def _pg_doc():
    inv = {"call_sites": [_site(0, "SELECT id FROM entries WHERE feed_id = $1 ORDER BY published_at DESC LIMIT 20", "postgres", "entries")],
           "tables": [{"name": "entries", "columns": []}]}
    return PG.advise(inv, {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "entries", "create_sql": ENTRIES}]})


def _ch_doc():
    inv = _mixed(blank=False)
    inv["call_sites"] = [s for s in inv["call_sites"] if s["engine"] == "clickhouse"]
    doc = CH.detect(inv, None, None, None, None)
    CH.outcomes(doc, None)
    return doc


def test_old_advisor_files_are_read_as_their_engine(tmp_path):
    ch, pg = _ch_doc(), _pg_doc()
    for doc, eng in ((ch, "clickhouse"), (pg, "postgres")):
        (tmp_path / "advisor.json").write_text(json.dumps(doc, default=list))
        stage = advisors.load(tmp_path)
        assert list(stage["engines"]) == [eng] and stage["engines"][eng]["table_suggestions"] == json.loads(json.dumps(doc["table_suggestions"], default=list))
    advisors.save(tmp_path, {"engines": {"clickhouse": ch, "postgres": pg}})
    stage = advisors.load(tmp_path)
    assert stage["schema_version"] == advisors.SCHEMA_VERSION and [e for e, _ in advisors.docs(stage)] == ["clickhouse", "postgres"]


def test_one_shape_for_both_engines_against_the_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    stage = {"engines": {"clickhouse": _ch_doc(), "postgres": _pg_doc()}}
    sh = advisors.shared(stage)
    engines = {s["engine"] for s in sh["table_suggestions"]}
    assert engines == {"clickhouse", "postgres"}
    common = ("id", "fingerprint", "engine", "kind", "table", "name", "ddl", "serves", "read_gain", "write_cost", "size", "verdict",
              "outcome", "basis", "others_measured", "engine_detail")
    for s in sh["table_suggestions"]:
        assert all(k in s for k in common), (s["engine"], [k for k in common if k not in s])
        assert isinstance(s["verdict"], str) and isinstance(s["basis"], str) and isinstance(s["outcome"], dict)
        for sv in s["serves"]:
            assert "weight_share" in sv and "weight_basis" in sv and "share" not in sv
        jsonschema.validate(s, {**schema["$defs"]["table_suggestion"], "$defs": schema["$defs"]})
    bundle = {"table_suggestions": sh["table_suggestions"], "index_hygiene": sh["index_hygiene"], "table_advice": advisors.table_advice(sh["advice"])}
    jsonschema.validate(bundle["table_advice"], {**schema["$defs"]["table_advice"], "$defs": schema["$defs"]})
    assert client.find_forbidden(bundle) == []


def test_one_report_section_for_both_engines_and_its_plans(tmp_path):
    stage = {"engines": {"clickhouse": _ch_doc(), "postgres": _pg_doc()}}
    page = V.html_section(stage)
    assert page.count("Access paths, per table") == 1 and "ClickHouse" in page and "PostgreSQL" in page
    assert "<h4>calls" in page and "<h4>entries" in page
    assert "blocker" not in page.lower() and "blocked" not in page.replace("class='tag blocked'", "")
    lines = "\n".join(V.summary_lines(stage))
    assert "ClickHouse" in lines and "PostgreSQL" in lines
    # a table suggestion's plan is placed in its row (it has no finding section)
    from codecop.apply.html import inject
    sid = stage["engines"]["postgres"]["table_suggestions"][0]["id"]
    plan = {"finding": sid, "id": "fp", "title": "Index", "status": "planned", "steps": [], "rollback": [], "warnings": [], "files": [],
            "variant": {"kind": "index", "change": "index (advisor)"}, "recipe": "index", "delivery": "migration", "reason": ""}
    got, placed = inject(f"<style></style>{page}", {"plans": [plan]}, None, {sid: "fp"})
    assert placed == 1 and got.index(V.PLAN_MARK.format(sid)) < got.index("index (advisor)", got.index(V.PLAN_MARK.format(sid)))


def test_the_bench_record_written_while_the_bench_runs_is_read_after_a_crash(tmp_path):
    doc = _pg_doc()
    s0 = doc["table_suggestions"][0]
    rec = {"id": s0["id"], "fingerprint": s0["fingerprint"], "name": s0["name"], "statements": [], "claimed_not_measured": [],
           "skip": "sandbox_could_not_run", "error_class": "server_stopped"}
    bench = {"advisor": {"engine": "postgres", "started_at": "2026-11-01T00:00:00+00:00", "complete": True, "scales": [], "loaded": []}}
    (tmp_path / "bench.json").write_text(json.dumps(bench))
    assert advisors.latest_record(tmp_path, "postgres")["started_at"] == "2026-11-01T00:00:00+00:00"
    assert advisors.latest_record(tmp_path, "clickhouse") is None
    partial = {**AB.bench_record({s0["fingerprint"]: rec}, 1.0, None, False), "started_at": "2026-11-29T00:00:00+00:00"}
    advisors.write_partial(tmp_path, partial)
    got = advisors.latest_record(tmp_path, "postgres")
    assert got["complete"] is False and got["scales"][0]["results"][0]["fingerprint"] == s0["fingerprint"]
    AB.apply_record(doc, got)
    assert doc["table_suggestions"][0]["verdict"]["reason"] == "sandbox_could_not_run"
    # what the crashed bench did not reach is not benchmarked yet, never "no runnable form"
    assert all(s["verdict"]["reason"] == "bench_not_run" for s in doc["table_suggestions"][1:])
    advisors.clear_partial(tmp_path)
    assert advisors.latest_record(tmp_path, "postgres")["started_at"].startswith("2026-11-01")
    # an older ClickHouse record (no engine field) is the ClickHouse advisor's
    (tmp_path / "bench.json").write_text(json.dumps({"advisor": {"schema_version": 1, "scales": []}}))
    assert advisors.latest_record(tmp_path, "clickhouse") is not None and advisors.latest_record(tmp_path, "postgres") is None


def test_the_clickhouse_hook_reports_each_table_as_it_is_proved(monkeypatch):
    doc = _ch_doc()
    plan = doc["tables"][0]
    plan["statements"] = [{**plan["statements"][0], "finding": "Q-001", "weight": 1}]
    calls = []
    monkeypatch.setattr(CH, "prove_table", lambda *a, **k: [{"fingerprint": s["fingerprint"], "statements": []} for s in a[3]])
    monkeypatch.setattr(CH, "table_info", lambda *a, **k: None)
    rank = {"candidates": [{"finding": "Q-001", "tables": ["calls"]}]}
    hook, results = CH.hook(doc, rank, 1, None, (1.0,), on_record=lambda r: calls.append(sum(len(v) for v in r.values())))
    hook(None, [{"name": "calls", "ok": True}], {}, 1.0)
    assert calls and calls[-1] == len([s for s in doc["table_suggestions"] if s["table"] == plan["table"]])


def test_every_index_name_an_advisor_proposes_starts_with_codecop():
    from codecop import writes as W
    names = [PG.index_name("public.member", PG.Key(cols=(("user_id", False), ("org_id", False)))),
             PG.index_name("entries", PG.Key(cols=(("expr:lower(status)", False),), include=("id",), where=("status = 'x'",))),
             CH._idx_name("lower(topic)", "bloom_filter(0.01)")]
    write = W.index_variant(W.analyse("UPDATE w_import SET done = $1 WHERE status = $2 AND site_id = $3", "postgres"),
                            {"name": "w_import", "create_sql": "CREATE TABLE w_import (id bigint, status text, site_id bigint, done bool)"},
                            "postgres", "UPDATE ...")
    names.append(write["setup_sql"][0].split()[2])
    assert names[0] == "codecop_member_user_id_org_id_idx"
    assert all(n.startswith("codecop_") and "qopt" not in n for n in names), names
