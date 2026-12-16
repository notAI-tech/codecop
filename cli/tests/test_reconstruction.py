"""Grouped agent reconstruction, cache safety and source-level accounting."""
import json

import pytest

from codecop import coverage, reconstruction as recon
from codecop.agent import AgentResult


def setup_repo(tmp_path):
    root, out = tmp_path / "app", tmp_path / "out"
    root.mkdir()
    out.mkdir()
    (root / "store.py").write_text("query = build_query()\ndb.execute(query)\ndb.execute(query)\n")
    (root / "builder.py").write_text("def build_query(): return 'SELECT id FROM records WHERE id = ?'\n")
    (root / "schema").mkdir()
    (root / "schema/start.sql").write_text("CREATE TABLE records(id INTEGER)")
    inv = {"call_sites": [
        dict(id=str(i), file="store.py", line=i, symbol="load", sink="db.execute", expr="query", resolution="unresolved",
             engine="sqlite", statement="unknown", sql=None, tables=[], flags=[], sql_hash="", is_test=False, known_sink=True,
             kind="call", role="app", parse_ok=False, origins=[]) for i in (2, 3)],
        "tables": [{"name": "records", "defined_at": ["schema/start.sql:1"]}]}
    (out / "inventory.json").write_text(json.dumps(inv))
    return root, out, inv


class Runner:
    name = "claude"

    def __init__(self):
        self.calls = 0

    def run(self, prompt, schema, cwd, *, model):
        self.calls += 1
        assert "evidence" in schema["properties"]["candidates"]["items"]["required"]
        assert "store.py:2" in prompt and "store.py:3" in prompt
        return AgentResult(model="chosen", output={"candidates": [
            dict(id=i, baseline_sql="SELECT id FROM records WHERE id = {key:INTEGER}", variants=[], tables=["records"],
                 evidence=["store.py:2", "builder.py:1", "schema/start.sql:1"], params=[{"name": "key", "value": "12"}])
            for i in ("2", "3", "outside")], "rejected": [], "table_definitions": [
                dict(name="records", create_sql="CREATE TABLE records(id INTEGER)", inferred=False, basis="schema")]})


def run(root, out):
    runner = Runner()
    recon.run(root, out, "sqlite", "3", ["2", "3"], runner, None, 6, lambda _: None)
    assert runner.calls == 1
    data = json.loads((out / "rank.json").read_text())
    assert [c["id"] for c in data["candidates"]] == ["2"]
    assert data["rejected"][0]["id"] == "3"
    return data["candidates"][0]


def test_trace_missing_sql_group_and_scope(tmp_path):
    root, out, inv = setup_repo(tmp_path)
    assert list(recon.planned(inv, root, "sqlite", "app", [], set())) == inv["call_sites"]
    assert not list(recon.planned(inv, root, "postgres", "app", [], set()))
    assert not list(recon.planned(inv, root, "sqlite", "paths", [], set()))
    assert not list(recon.planned(inv, root, "sqlite", "app", ["other"], set()))
    c = run(root, out)
    assert c["params"] == {"key": "12"} and c["sql_from"] == "agent"
    assert c["reconstruction"]["model"] == "chosen" and c["reconstruction"]["runner"] == "claude"


@pytest.mark.parametrize("change", ["caller", "builder", "migration", "schema", "fresh", "failed", "old_label", "version"])
def test_reuse_only_measured_unchanged_sql(tmp_path, change):
    root, out, inv = setup_repo(tmp_path)
    c = run(root, out)
    measured = {c["finding"]: {"ok": True, "reconstruction": recon.signature(c)}}
    (root / "unrelated.py").write_text("changed")
    assert recon.prune(root, out, inv, "sqlite", "3", measured, False) == {"2"}
    if change == "failed":
        measured[c["finding"]]["ok"] = False
    elif change == "old_label":
        measured[c["finding"]]["reconstruction"] = "other"
    elif change in ("caller", "builder", "migration", "schema"):
        file = {"caller": "store.py", "builder": "builder.py", "migration": "schema/new.sql", "schema": "schema/start.sql"}[change]
        (root / file).write_text("ALTER TABLE records ADD COLUMN label TEXT")
    assert not recon.prune(root, out, inv, "sqlite", "4" if change == "version" else "3", measured, change == "fresh")
    assert not json.loads((out / "rank.json").read_text())["candidates"]


@pytest.mark.parametrize("shared_hash", ["", "same"])
def test_representative_does_not_credit_sibling(tmp_path, shared_hash):
    root, out, inv = setup_repo(tmp_path)
    c = run(root, out)
    for site in inv["call_sites"]:
        site["sql_hash"] = shared_hash
    result = {"id": "2", "finding": c["finding"], "outcome": {"state": "nothing_to_gain", "from": "sandbox"}}
    engine = coverage.EngineRun("sqlite", findings={"findings": [result]}, rank={"candidates": [c]})
    assert not coverage.repository(inv, [engine], with_sites=True)["site_rows"][0]["measured"]
    engine.bench = {"scales": [{"findings": [{"finding": c["finding"], "baseline": {"ok": True},
                                              "reconstruction": recon.signature(c)}]}]}
    rows = coverage.repository(inv, [engine], with_sites=True)["site_rows"]
    assert rows[0]["measured"] and rows[0]["representative"]
    assert not rows[1]["measured"]


def test_foreign_key_update_clause_is_not_a_date_type():
    from codecop.profile import rule_fixtures
    prof = {"tables": [{"name": "logs", "columns": [{"name": "owner", "kind": "key"}]}]}
    rank = {"engine": "sqlite", "table_definitions": [{"name": "logs", "create_sql":
            "CREATE TABLE logs(owner VARCHAR(20) REFERENCES accounts(id) ON UPDATE CASCADE)"}],
            "candidates": [{"finding": "Q-1", "reconstruction": {"representative": True}, "tables": ["logs"],
                            "params": {"owner": "example"}, "baseline_sql": "SELECT * FROM logs WHERE owner = {owner:TEXT}"}]}
    rule_fixtures(prof, rank)
    assert prof["tables"][0]["fixtures"][0]["values"] == [{"column": "owner", "value": "example"}]


def test_queue_includes_textless_reads_without_a_rank_step(tmp_path):
    from codecop import budget, cli
    root, out, inv = setup_repo(tmp_path)
    cfg = budget.agent_settings({})
    assert not cli._has_selects(out, "sqlite")
    q = cli._agent_queue(root, out, "sqlite", "3", depth="app", include=[], fresh=False,
                         estimator=budget.Estimator(cfg), cfg=cfg, set_aside={"3": "already measured"})
    assert q["trace"] == ["2"]
    assert [(it["kind"], it["ref"]) for it in q["items"] if it["kind"] in {"statement", "assembled"}] == [("assembled", "2")]


def test_fragment_and_execution_are_one_measurement(tmp_path):
    root, out, inv = setup_repo(tmp_path)
    inv["call_sites"][1].update(kind="sql_string", known_sink=False)
    sites = inv["call_sites"]
    prompt, schema = recon.question(inv, sites, "sqlite", "3")
    answer = Runner().run(prompt, schema, root, model=None)
    answer.output["candidates"][1]["evidence"].append("store.py:3")
    assert recon._merge(root, out, inv, "sqlite", "3", sites, answer, "codex") == 1
    data = json.loads((out / "rank.json").read_text())
    assert data["rejected"] == [{"id": "3", "code": "duplicate", "detail": "part of 2"}]
    assert recon.fragments(out, {"2"}, False) == {"3"}
    assert recon.fragments(out, set(), False) == set()


def test_supporting_fixture_change_invalidates_reuse(tmp_path):
    root, out, inv = setup_repo(tmp_path)
    fixture = root / "test_store.py"
    fixture.write_text("load(12)")
    answer = Runner().run("store.py:2 store.py:3", recon.question(inv, inv["call_sites"], "sqlite", "3")[1],
                          root, model=None)
    answer.output["candidates"][0]["evidence"].append("test_store.py:1")
    assert recon._merge(root, out, inv, "sqlite", "3", inv["call_sites"], answer, "claude") == 1
    c = json.loads((out / "rank.json").read_text())["candidates"][0]
    assert "test_store.py:1" in c["evidence"]
    measured = {c["finding"]: {"ok": True, "reconstruction": recon.signature(c)}}
    assert recon.prune(root, out, inv, "sqlite", "3", measured, False) == {"2"}
    fixture.write_text("load(123)")
    assert not recon.prune(root, out, inv, "sqlite", "3", measured, False)
