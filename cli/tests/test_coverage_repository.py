"""Repository coverage: the judged share of the query and write sites, its funnel, reasons, the multi-engine whole and the check."""

import json
from pathlib import Path

import pytest

from typer.testing import CliRunner

from codecop import blockers, cli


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


