"""The fallbacks for names from before the rename (formerly qopt): read, never written."""

from pathlib import Path

from codecop import cli, formerly


def test_old_environment_variable_stands_in_for_an_unset_or_empty_new_one():
    env = {"QOPT_TOKEN": "t-old", "CODECOP_SERVER": "", "QOPT_SERVER": "https://old", "CODECOP_CONFIG": "new",
           "QOPT_CONFIG": "old"}
    formerly.environ(env)
    assert (env["CODECOP_TOKEN"], env["CODECOP_SERVER"], env["CODECOP_CONFIG"]) == ("t-old", "https://old", "new")


def test_a_repository_s_qopt_toml_is_read_when_it_has_no_codecop_toml(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CODECOP_CONFIG", raising=False)
    (tmp_path / "qopt.toml").write_text('[agent]\nbudget_usd = 7\n')
    assert cli.load_config(tmp_path) == {"agent": {"budget_usd": 7}}
    (tmp_path / "codecop.toml").write_text('[agent]\nbudget_usd = 9\n')
    assert cli.load_config(tmp_path) == {"agent": {"budget_usd": 9}}, "codecop.toml wins"


def test_stored_codes_from_before_the_rename_read_as_the_new_ones():
    assert formerly.code("none_qopt_side") == "none_codecop_side"
    assert formerly.code("run_qopt_bench") == "run_codecop_bench"
    assert formerly.code("run_qopt_bench_for_that_engine") == "run_codecop_bench_for_that_engine"
    assert formerly.code("pull_its_database") == "pull_its_database" and formerly.code(None) is None
    assert formerly.source("qopt") == "codecop" and formerly.source("agent") == "agent"
    from codecop import report
    # an old out dir's next step gets the new step's words, not its raw code
    chips = report._next_step_chips({"next_step": "none_qopt_side"})
    assert any(report.NEXT_STEP_LABEL["none_codecop_side"][:20] in c for c in chips), chips
    # what a scan writes now carries no old name
    from codecop import blockers, groupbench, loopbench, writes
    written = [*blockers.NEXT_STEP.values(), *groupbench.NEXT_STEP.values(), *loopbench.NEXT_STEP.values(), *writes.NEXT_STEP.values()]
    assert not [c for c in written if "qopt" in c]
