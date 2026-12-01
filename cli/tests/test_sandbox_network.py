"""CODECOP_SANDBOX_NETWORK (a hosted job): the ClickHouse sandbox joins that network, publishes no port, and is reached
by its container name. Without it nothing changes: a port on 127.0.0.1."""

from codecop.engines import base, clickhouse


def test_publish_args(monkeypatch):
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    assert base.publish_args(8123) == ["-p", "127.0.0.1::8123"]
    assert base.publish_args(8123, 18123) == ["-p", "127.0.0.1:18123:8123"]
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "qj-job_1-sbx")
    assert base.publish_args(8123) == ["--network", "qj-job_1-sbx"]


def test_clickhouse_url_and_run_command(monkeypatch):
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd, *a, **k):
        calls.append(cmd)
        return Done()
    monkeypatch.setattr(clickhouse.subprocess, "run", fake_run)
    monkeypatch.setattr(base.subprocess, "run", fake_run)
    sb = clickhouse.ClickHouseSandbox("24.8", name="codecop-ch-test", runtime="docker")
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    sb.port = 18123
    assert sb.base_url() == "http://127.0.0.1:18123"
    monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "qj-job_1-sbx")
    assert sb.base_url() == "http://codecop-ch-test:8123"
    monkeypatch.setattr(sb, "_poll_ready", lambda t: False)      # stop right after `run`: the command is what matters
    try:
        sb.start(timeout_s=1)
    except clickhouse.SandboxError:
        pass
    run = next(c for c in calls if c[:2] == ["docker", "run"])
    assert "--network" in run and run[run.index("--network") + 1] == "qj-job_1-sbx"
    assert "-p" not in run
    assert not any(c[:2] == ["docker", "port"] for c in calls)
