"""--dry-run never spends, and --max-budget-usd reaches every paid call."""

import json

import pytest
from typer.testing import CliRunner

from codecop import cli
from codecop.agent import AgentResult
from codecop.budget import AGENT_DEFAULTS

from test_rank_batches import inventory, site


class Recorder:
    """A runner that records each call and the limit it was given."""
    name = "fake"

    def __init__(self, output: dict | None = None):
        self.calls: list[float | None] = []
        self.output = output or {"tables": []}

    def billing_note(self) -> str:
        return "fake billing"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        self.calls.append(max_budget_usd)
        return AgentResult(output=self.output, model="fake-1", cost_usd=0.1, duration_s=1.0, turns=1)


def ranked(out):
    out.mkdir(exist_ok=True)
    rank = {"engine": "postgres", "engine_version": "17", "candidates": [
        {"finding": "Q-001", "id": "s1", "title": "t", "tables": ["scans"], "baseline_sql": "SELECT a FROM scans", "params": {},
         "variants": [], "site": {"file": "a.go", "line": 1}}],
        "table_definitions": [{"name": "scans", "create_sql": "CREATE TABLE scans (a int)", "inferred": True, "basis": ""}]}
    (out / "rank.json").write_text(json.dumps(rank))
    return rank


def test_profile_dry_run_prints_the_plan_and_spends_nothing(tmp_path, monkeypatch):
    out = tmp_path / "out"
    ranked(out)
    runner = Recorder()
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    got = CliRunner().invoke(cli.app, ["profile", str(tmp_path), "--out", str(out), "--dry-run", "--max-budget-usd", "2"],
                             env={"COLUMNS": "250"})
    assert got.exit_code == 0, got.output
    assert not runner.calls, "--dry-run started the agent"
    assert "Profile plan" in got.output and "1 table(s) to describe (scans)" in got.output and "limit $2.00" in got.output
    assert "Nothing was spent" in got.output and (out / "profile_prompt.md").exists() and not (out / "profile.json").exists()


def test_profile_passes_the_spend_limit_to_the_agent(tmp_path, monkeypatch):
    out = tmp_path / "out"
    ranked(out)
    runner = Recorder()
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    got = CliRunner().invoke(cli.app, ["profile", str(tmp_path), "--out", str(out), "--max-budget-usd", "1.5"], env={"COLUMNS": "250"})
    assert got.exit_code == 0, got.output
    # the hold is the limit; the agent is told it less one turn, so the turn that may pass its cap stays inside the limit
    assert runner.calls == [pytest.approx(1.5 - AGENT_DEFAULTS["turn_usd"])]


def test_every_paid_variant_step_spends_nothing_on_a_dry_run(tmp_path, monkeypatch):
    """Whatever each step needs first, a dry run of it never reaches the agent (it may stop earlier, saying why)."""
    out = tmp_path / "out"
    out.mkdir()
    inv = {**inventory([site(n) for n in range(4)]), "repo": {"name": "demo"}, "version_evidence": [], "areas": []}
    (out / "inventory.json").write_text(json.dumps(inv))
    ranked(out)
    runner = Recorder()
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    for args in (["rank", "--observed-variants", "--engine-version", "17", "--engine", "postgres"],
                 ["rank", "--scenario-variants", "--engine-version", "17", "--engine", "postgres"],
                 ["rank", "--focus", "join", "--engine-version", "25.8"],
                 ["profile", "--observed"], ["groups", "--agent-variants"], ["patterns", "--agent-variants"]):
        CliRunner().invoke(cli.app, [args[0], str(tmp_path), "--out", str(out), *args[1:], "--dry-run"], env={"COLUMNS": "250"})
        assert not runner.calls, f"{' '.join(args)} --dry-run started the agent"
