"""A stage that fails is reported as a structured failure (coverage_parts.failures), shared by the report, the CLI and
the console; a scan where every stage finished reports none."""

import typer

from codecop import coverage_parts, stages
from codecop.coverage import EngineRun


def _rows(n_unmeasured: int) -> list[dict]:
    return ([{"engine": "clickhouse", "state": "not_judged", "reason": "bench_not_run", "kind": "read"}] * n_unmeasured
            + [{"engine": "clickhouse", "state": "nothing_to_gain", "measured": True, "kind": "read"}])


def test_failed_sandbox_stage_is_a_failure_with_its_cause_and_count(tmp_path):
    def lost():
        stages.say("sandbox failed: Sandbox connection lost: RemoteDisconnected")
        raise typer.Exit(1)

    stages.start(tmp_path)
    assert stages.run("baseline", lost, out_dir=tmp_path, title="baseline pass") is False
    run = EngineRun("clickhouse", directory=tmp_path.name)
    fs = coverage_parts.failures(tmp_path, None, [run], _rows(3))
    assert [(f["engine"], f["what"], f["affected"]["count"]) for f in fs] == [("clickhouse", "sandbox", 3)]
    assert "RemoteDisconnected" in fs[0]["reason"]

    stages.start(tmp_path)          # a scan where every stage finished: no failure, whatever was not judged
    from codecop import crashlog
    crashlog.start(tmp_path)
    assert stages.run("baseline", lambda: None, out_dir=tmp_path, title="baseline pass") is True
    assert coverage_parts.failures(tmp_path, None, [run], _rows(3)) == []
