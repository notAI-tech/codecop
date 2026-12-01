"""Repository coverage: the judged share of the query and write sites, its funnel, reasons, the multi-engine whole and the check."""

import json
from pathlib import Path

import pytest

from typer.testing import CliRunner

from codecop import blockers, cli, coverage, coverage_reasons, mechanism
from codecop.discover import probes


def site(sid: str, **kw) -> dict:
    base = dict(id=sid, file=f"app/{sid}.py", line=10, language="python", kind="call", resolution="literal", engine="postgres",
                statement="select", sql=f"SELECT a FROM t WHERE id = '{sid}'", sql_hash=f"h-{sid}", parse_ok=True, is_test=False, role="app")
    return {**base, **kw}


def inventory() -> dict:
    return {"repo": {"name": "r", "commit": "c1", "branch": "main"}, "call_sites": [
        site("fixed"), site("same", sql_hash="h-fixed"),                     # shares the outcome of `fixed`
        site("ntg_agent"), site("ntg_catalog"), site("ntg_measured"), site("blocked"),
        site("never_asked"), site("asked"),
        site("loopmember", statement="insert", sql="INSERT INTO t VALUES (1)"),
        site("write", statement="update", sql="UPDATE t SET a = 1"),
        site("parts", resolution="template", sql="SELECT a FROM t WHERE «where_clause»"),
        site("notext", resolution="unresolved", sql=None, statement="unknown", parse_ok=False),
        site("badparse", parse_ok=False),
        site("noengine", engine=""),
        site("ch", engine="clickhouse"), site("ch_judged", engine="clickhouse"),
        site("ddl", statement="ddl", sql="CREATE TABLE t (a int)", kind="sql_file", language="sql", file="migrations/1.sql"),
        site("set", statement="other", sql="SET x = 1"),
        site("test", is_test=True, role="test"),
    ]}


def findings(engine: str, rows: list[tuple[str, dict]]) -> dict:
    return {"engine": engine, "findings": [{"id": sid, "finding": f"Q-{i}", "outcome": o} for i, (sid, o) in enumerate(rows)]}


PG = findings("postgres", [
    ("fixed", blockers.outcome("fixed", "verified", "sandbox")),
    ("ntg_agent", blockers.outcome("nothing_to_gain", "small_table", "agent")),
    ("ntg_catalog", blockers.outcome("nothing_to_gain", "small_table", "agent", {"basis": "catalog"})),
    ("ntg_measured", blockers.outcome("nothing_to_gain", "already_cheap_measured", "sandbox")),
    ("blocked", blockers.outcome("blocked", "no_variant_reads_less", "sandbox")),
    ("asked", blockers.outcome("not_judged", "parameters_match_no_rows", "sandbox")),
])
CH = findings("clickhouse", [("ch_judged", blockers.outcome("nothing_to_gain", "small_table", "agent"))])
LOOPS = {"patterns": [{"outcome": {"state": "fixed"}, "members": [{"site_id": "loopmember"}]}]}
BENCH = {"scales": [{"findings": [{"finding": "Q-0", "baseline": {"ok": True, "read_rows": 10}}]}]}


def write(d: Path, name: str, doc: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(doc))


def single(tmp_path: Path) -> Path:
    inv = inventory()
    inv["probes"] = {"missed": [{"library": "knex", "file": "app/k.ts", "line": 3}], "by_library": {"knex": {"hits": 1, "found": 0, "missed": 1, "missed_new": 1}}}
    write(tmp_path, "inventory", inv)
    write(tmp_path, "findings", PG)
    write(tmp_path, "rank", {"engine": "postgres", "shortlist": [{"id": "asked"}], "candidates": [], "rejected": []})
    write(tmp_path, "bench", BENCH)
    write(tmp_path, "loops", LOOPS)
    return tmp_path


def test_d_judged_and_measured(tmp_path):
    cov = coverage.from_out_dir(single(tmp_path))
    # D: 16 non-test query/write sites (ddl and SET left out, test site excluded) + 1 missed by the probe
    assert cov["sites"] == 17
    assert cov["left_out"] == {"sites": 2, "migration_ddl": 1, "session_and_other": 1}
    # judged: fixed + same (shares the hash) + 3 nothing to gain + blocked + loop member
    assert cov["judged"] == 7
    assert cov["judged_share"] == round(100 * 7 / 17, 1)
    # measured: fixed, same, ntg_measured, blocked, loop member (sandbox)
    assert cov["judged_measured"] == 5
    assert cov["judged_on_word"] == 2
    assert cov["outcomes"]["nothing_to_gain_catalog"] == 1 and cov["outcomes"]["nothing_to_gain_agent"] == 1
    assert cov["outcomes"]["via_loop"] == 1


def test_every_unjudged_site_has_one_registered_reason(tmp_path):
    cov = coverage.from_out_dir(single(tmp_path), with_sites=True)
    rows = cov["site_rows"]
    unjudged = [r for r in rows if r["state"] == "not_judged"]
    assert len(unjudged) == cov["sites"] - cov["judged"]
    reason = {r["id"]: r["reason"] for r in unjudged}
    assert reason == {"never_asked": "select_never_asked", "asked": "parameters_match_no_rows", "write": "write_never_benchmarked",
                      "parts": "run_time_parts", "notext": "no_statement_text", "badparse": "does_not_parse",
                      "noengine": "engine_unknown", "ch": "other_engine", "ch_judged": "other_engine", None: "missed_by_discovery"}
    for r in cov["not_judged"]:
        assert r["reason"] in coverage_reasons.REGISTRY and r["next_step"]
    assert sum(r["sites"] for r in cov["not_judged"]) == cov["sites"] - cov["judged"]


def test_funnel_is_a_chain(tmp_path):
    cov = coverage.from_out_dir(single(tmp_path))
    counts = [f["sites"] for f in cov["funnel"]]
    assert counts == sorted(counts, reverse=True)
    assert counts[0] == cov["sites"] and counts[-1] == cov["judged"]
    # every lost site is listed under exactly one stage
    assert sum(x["sites"] for f in cov["funnel"] for x in f.get("lost") or []) == cov["sites"] - cov["judged"]


def test_engine_auto_gives_one_number_for_the_repository(tmp_path):
    write(tmp_path, "inventory", inventory())
    write(tmp_path, "engines", {"engines": [{"engine": "postgres", "dir": "postgres"}, {"engine": "clickhouse", "dir": "clickhouse"}]})
    write(tmp_path / "postgres", "findings", PG)
    write(tmp_path / "postgres", "loops", LOOPS)
    write(tmp_path / "clickhouse", "findings", CH)
    whole = coverage.from_out_dir(tmp_path)
    assert whole["engines_scanned"] == ["clickhouse", "postgres"]
    assert whole["judged"] == 8                    # the seven of PostgreSQL and the ClickHouse one
    assert coverage.from_out_dir(tmp_path / "clickhouse")["judged"] == 8      # one engine's directory reads the whole
    assert not any(r["reason"] == "other_engine" for r in whole["not_judged"])


def test_check_floor_drop_and_exit_code(tmp_path):
    out = single(tmp_path)
    (out / "codecop.toml").write_text("[coverage]\nmin_judged_share = 50\n")
    inv = json.loads((out / "inventory.json").read_text())
    inv["repo"]["root"] = str(out)
    (out / "inventory.json").write_text(json.dumps(inv))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["coverage", str(out), "--check"])
    assert res.exit_code == 1, res.output
    assert "floor 50.0%" in res.output
    (out / "codecop.toml").write_text("[coverage]\nmin_judged_share = 0.2\nmax_drop = 1\n")
    res = runner.invoke(cli.app, ["coverage", str(out), "--check", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.output)
    assert doc["check"]["passed"] and doc["judged_share"] == 41.2
    # a later commit of the branch that lost judged sites: a drop of more than max_drop fails
    inv["repo"]["commit"] = "c2"
    (out / "inventory.json").write_text(json.dumps(inv))
    write(out, "findings", findings("postgres", []))
    res = runner.invoke(cli.app, ["coverage", str(out), "--check"])
    assert res.exit_code == 1 and "dropped" in res.output


def test_settings_and_one_line():
    s = coverage.coverage_settings({"min_judged_share": 0.65, "max_drop": 2})
    assert s["min_judged_share"] == 65.0 and s["max_drop"] == 2.0
    cov = {"judged_share": 20.0, "judged_measured_share": 3.3, "sites": 1000}
    assert coverage.one_line(cov, {"judged_share": 20.4}) == "coverage 20.0% of 1,000 query and write sites (3.3% measured), -0.4"


def test_reason_registry_is_extendable_and_never_drops_a_code():
    r = coverage_reasons.register("test_only_reason", "plans", "A test reason", "do the thing", "do_thing")
    assert coverage_reasons.get("test_only_reason") == r
    assert any(v["code"] == "test_only_reason" for v in coverage_reasons.vocabulary())
    unknown = coverage_reasons.get("from_a_newer_scan")
    assert unknown.label == "from a newer scan" and unknown.stage == "outcome"
    coverage_reasons.REGISTRY.pop("test_only_reason")
    # every not_judged reason the outcomes can carry has words and a next step
    for code in blockers.REASONS["not_judged"]:
        assert code in coverage_reasons.REGISTRY, code


def test_mechanism_classes():
    assert mechanism.classify(site("a")) == ("literal", "obtained")
    assert mechanism.classify(site("a", resolution="template", sql="SELECT a FROM «table» WHERE x = 1")) == ("identifier_template", "partial")
    assert mechanism.classify(site("a", resolution="template", sql="SELECT a FROM t WHERE x = «v»")) == ("template_values_only", "obtained")
    assert mechanism.classify(site("a", resolution="parameter", sql=None)) == ("across_functions", "none")
    assert mechanism.classify(site("a", kind="sql_file", language="sql", statement="ddl", file="db/migrations/1.sql")) == ("sqlfile_migration_ddl", "obtained")
    s = site("a")
    mechanism.annotate([s], None)
    assert s["mechanism"] == "literal" and mechanism.of(s) == ("literal", "obtained")


def test_probes_count_a_library_call_discovery_missed(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies": {"knex": "1"}}')
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "k.ts").write_text("import knex from 'knex'\n\nconst rows = await knex('users').where({id})\n")
    out = probes.missed(tmp_path, [])
    assert out["missed"] == [{"library": "knex", "file": "app/k.ts", "line": 3}]
    found = probes.missed(tmp_path, [site("k", file="app/k.ts", line=3)])
    assert found["missed"] == [] and found["by_library"]["knex"]["found"] == 1


def test_pr_comment_line_sits_above_the_closing_notes():
    from codecop import cicmd
    body = "## CodeCop\n\nNo new findings.\n\n<sub>codecop 1.0</sub>"
    out = cicmd.coverage_line(body, "coverage 20.0% of 1,000 query and write sites (3.3% measured), -0.4")
    assert out.split("\n")[-3] == "coverage 20.0% of 1,000 query and write sites (3.3% measured), -0.4"
    assert cicmd.coverage_line(out, "coverage 21.0% of 1,000 query and write sites (3.3% measured)").count("coverage ") == 1


def test_regression_check_flags_a_drop_of_more_than_a_point():
    import importlib.util
    script = Path(__file__).parent / "coverage_check" / "check.py"
    if not script.is_file():
        pytest.skip("the coverage regression check is not in this tree")
    spec = importlib.util.spec_from_file_location("covcheck", script)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    stored = {"sites": 1000, "obtained_share": 60.0, "plans_share": 55.0, "missed_share": 5.0,
              "mechanism_shares": {"literal": 50.0}, "mechanism_obtained": {"literal": 100.0}}
    assert check.compare("r", stored, {**stored, "obtained_share": 59.2}, 1.0) == []
    bad = check.compare("r", stored, {**stored, "plans_share": 53.5, "missed_share": 7.0, "mechanism_obtained": {"literal": 97.0}}, 1.0)
    assert len(bad) == 3 and "plans share 55.0% -> 53.5%" in bad[0]
    assert check.TABLE.exists(), "the stored table is committed beside the script"


def test_reads_and_writes_apart(tmp_path):
    cov = coverage.from_out_dir(single(tmp_path))
    r, w = cov["reads"], cov["writes"]
    # reads: SELECT sites + notext + the probe's missed site (both of unknown kind); writes: loopmember + write
    assert r["kind_unknown"] == 2 and w["sites"] == 2
    assert r["sites"] + w["sites"] == cov["sites"]
    assert w["judged"] == 1 and r["judged"] == cov["judged"] - 1
    # unknown: no text, run-time parts, missed by discovery, engine unknown
    assert r["unknown_by_reason"] == {"no_statement_text": 1, "run_time_parts": 1, "missed_by_discovery": 1, "engine_unknown": 1}
    assert r["unknown"] + r["known_not_judged"] + r["judged"] == r["sites"]
