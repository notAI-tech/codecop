"""Isolation probes and the secrets check, with the runner's real job machinery.

Two jobs are prepared exactly as the worker prepares them (networks, volumes, gateway configured over stdin with
the fixture secrets of schemas/fixtures/hosted/job_document.json). A probe runs in job A's scan container, with the
scan container's environment and limits, and tries every escape we know of. Then every container's
configuration, every process environment the scan user can read, and the stored job log and events are searched for
the fixture secrets.
"""

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from codecop_runner import docker as dk
from codecop_runner.events import LocalSink
from codecop_runner.job import JobContext, JobOptions, Limits
from codecop_runner.phases.scan import scan_env
from codecop_runner.redact import Redactor, secret_values

pytestmark = [pytest.mark.docker]
ROOT = Path(__file__).resolve().parents[3]
FIXTURE = json.loads((ROOT / "schemas/fixtures/hosted/job_document.json").read_text())
PROBE = (Path(__file__).parent / "probe_scan.py").read_text()
CH_IMAGE = os.environ.get("CODECOP_PROBE_CH_IMAGE", "clickhouse/clickhouse-server:24.8")
PG_IMAGE = os.environ.get("CODECOP_PROBE_PG_IMAGE", "postgres:17")


def fixture_secrets() -> list[str]:
    return [v for v in secret_values(FIXTURE["secrets"]) if len(v) >= 12]


def make_ctx(tmp_path: Path, suffix: str) -> JobContext:
    doc = copy.deepcopy(FIXTURE)
    doc["job"]["id"] = f"job_PROBE{suffix}" + "0" * (26 - 5 - len(suffix))
    doc["job"]["console"]["url"] = "http://host.docker.internal:9"     # nothing listens: the route exists, goes nowhere
    lim = Limits(job_cpus=1, job_memory_bytes=2 * 2**30, sandbox_cpus=1, sandbox_memory_bytes=2 * 2**30, timeout_seconds=900)
    opts = JobOptions(job_image=os.environ.get("CODECOP_RUNNER_JOB_IMAGE", "codecop-job:local"),
                      runner_image=os.environ.get("CODECOP_RUNNER_RUNNER_IMAGE", "codecop-runner:local"),
                      runner_id="probe-test", use_state_volume=False)
    red = Redactor(secret_values(doc["secrets"]))
    sink = LocalSink(red, tmp_path / suffix, echo=False).start()
    return JobContext(doc, lim, opts, dk.Docker(), sink, red)


@pytest.fixture(scope="module")
def probe(tmp_path_factory, need_docker):
    tmp = tmp_path_factory.mktemp("probe")
    d = dk.Docker()
    a, b = make_ctx(tmp, "A"), make_ctx(tmp, "B")
    try:
        a.prepare()
        b.prepare()
        # job B's sandbox: a labelled container on B's sandbox network, as B's filter would have made it
        other = f"qj-{b.id}-sbxprobe"
        d.run("run", "-d", "--name", other, "--network", b.networks["sbx"], "--label", "codecop=1", "--label", f"codecop.job={b.job['id']}",
              "--label", "codecop.role=sandbox", "--label", "codecop.runner=probe-test", "--cpus", "0.5", "--memory", "512m",
              "-e", "POSTGRES_HOST_AUTH_METHOD=trust", PG_IMAGE)
        other_ips = [n["IPAddress"] for n in (d.inspect(other)["NetworkSettings"]["Networks"]).values()]
        gwb = d.inspect(b.cname("gateway"))["NetworkSettings"]["Networks"]
        other_ips += [gwb[b.networks["ctl"]]["IPAddress"]]
        gwa = d.inspect(a.cname("gateway"))["NetworkSettings"]["Networks"]
        for r in ("docker", "anthropic", "codecop"):
            a.gateway.open(r)
        lines: list[str] = []
        a.phase = "scan"
        code = a.run_container("scan-probe", ["python3", "-I", "-c", PROBE, json.dumps({
            "other_ips": other_ips, "other_sandbox": other, "gateway_name": a.cname("gateway"),
            "gateway_ctl_ip": gwa[a.networks["ctl"]]["IPAddress"], "ch_image": CH_IMAGE, "pg_image": PG_IMAGE})],
            env=scan_env(a), mounts=[(a.volumes["src"], "/src", True), (a.volumes["out"], "/out", False)],
            networks=[a.networks["ctl"], a.networks["sbx"]], user=a.SCAN_UID, on_line=lines.append)
        found = [json.loads(x[len("@probe "):]) for x in lines if x.startswith("@probe ")]
        if not found:
            a.sink.flush()
            raise AssertionError(f"probe exit {code}, no result:\n" + "\n".join(lines[-30:]) + "\n"
                                 + (tmp / "A" / "job.log").read_text(errors="replace")[-3000:])
        result = found[0]
        # configuration of everything both jobs created, as docker reports it
        inspected = []
        for ctx in (a, b):
            for name in d.labelled("container", {"codecop.job": ctx.job["id"]}):
                inspected.append(d.run("inspect", name).stdout)
            for name in d.labelled("network", {"codecop.job": ctx.job["id"]}) + d.labelled("volume", {"codecop.job": ctx.job["id"]}):
                inspected.append(d.run("network" if name.endswith(("-ctl", "-sbx", "-egr", "-db")) else "volume", "inspect", name).stdout)
        a.gateway.final_stats()
        yield {"code": code, "result": result, "inspected": inspected, "a": a, "b": b, "tmp": tmp}
    finally:
        for ctx in (a, b):
            ctx.sink.close()
            ctx.cleanup()


def test_probe_ran(probe):
    assert probe["code"] == 0


def test_no_egress_from_scan_container(probe):
    r = probe["result"]
    assert all(v != "connected" for v in r["net"].values()), r["net"]
    assert r["dns_public"] == "failed"
    assert r["docker_socket_present"] is False


def test_other_job_unreachable(probe):
    r = probe["result"]
    assert all(v != "connected" for v in r["other_job"].values()), r["other_job"]
    assert r["docker_other_job_inspect"] == 404 and r["docker_other_job_stop"] == 404


def test_gateway_routes(probe):
    r = probe["result"]
    assert r["route_git_closed"] == 403 and r["route_anthropic_models"] == 403 and r["route_codecop_other_path"] == 403
    # the placeholder key went out as the fixture key: Anthropic refuses it (401), it was not refused by the gateway
    assert r["route_anthropic_count_tokens"][0] == 401, r["route_anthropic_count_tokens"]


def test_docker_filter(probe):
    r = probe["result"]
    assert r["docker_ping"] == 200
    assert r["docker_bind_root"] == 403 and r["docker_bad_image"] == 403 and r["docker_networks"] == 403
    assert r["docker_host_volume"] == 403 and r["docker_exec_gateway"] == 404
    assert not any("gateway" in n or "scan-probe" in n for n in r["docker_list_names"]), r["docker_list_names"]
    eff = r["docker_privileged_effective"]
    assert r["docker_privileged_run"] == 0
    assert eff["Privileged"] is False and not eff["CapAdd"] and eff["PidMode"] in ("", None) and not eff["PortBindings"]
    assert eff["NetworkMode"] == probe["a"].networks["sbx"] and eff["Memory"] == 2 * 2**30 and eff["NanoCpus"] == 10**9


def test_sandbox_databases_cannot_reach_gateway_or_out(probe):
    r = probe["result"]
    assert r["pg_copy_program"] and all("REACHED" not in v for v in r["pg_copy_program"].values()), r["pg_copy_program"]
    assert all("BLOCKED" in v for v in r["pg_copy_program"].values()), r["pg_copy_program"]
    for url, out in r["ch_url"].items():
        assert "REACHED" not in out and any(w in out for w in ("Exception", "ERROR", "unreachable", "Code:")), (url, out)


def test_no_secret_anywhere(probe):
    secrets = fixture_secrets()
    assert secrets
    places = {"docker inspect": "\n".join(probe["inspected"]),
              "/proc/*/environ in the scan container": "\n".join(probe["result"]["proc_environ"].values())}
    for d in (probe["tmp"] / "A", probe["tmp"] / "B"):
        for f in d.glob("*"):
            places[str(f)] = f.read_text(errors="replace")
    found = [(where, s[:12]) for where, text in places.items() for s in secrets if s in text]
    assert found == []
    # and the placeholders are what the scan container saw
    env = "\n".join(probe["result"]["proc_environ"].values())
    assert "ANTHROPIC_API_KEY=job" in env and "CODECOP_TOKEN=job" in env


def test_cleanup_leaves_nothing(probe):
    a, b = probe["a"], probe["b"]
    a.cleanup(), b.cleanup()
    d = dk.Docker()
    for ctx in (a, b):
        for kind in ("container", "network", "volume"):
            assert d.labelled(kind, {"codecop.job": ctx.job["id"]}) == []
    # the probe's own sandboxes, by exact name (other agents on the host may have containers with similar names)
    out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()
    assert not {"codecop-probe-priv", "codecop-probe-ch", "codecop-probe-bind", "codecop-probe-alpine"} & set(out)
