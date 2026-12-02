"""Live status: events posted while a scan runs. A fake client, no server."""

import json

import pytest
import typer
from typer.testing import CliRunner

from codecop import cli, client, live


class FakeClient:
    def __init__(self, fail: int = 0, server: str = "http://codecop.test", token: str | None = "codecop_u_x"):
        self.server, self.token = server, token
        self.fail = fail                  # how many of the next event posts raise
        self.batches: list[list[dict]] = []
        self.timeouts: list[int] = []
        self.created: list[dict] = []
        self.uploads: list[tuple[str, dict]] = []
        self.upload_error: Exception | None = None

    def create_run(self, bundle, org, *, timeout=120, heartbeat_s=None):
        self.created.append({"bundle": bundle, "org": org, "timeout": timeout})
        return {"run_id": f"run{len(self.created)}", "url": f"{self.server}/t/acme/runs/run{len(self.created)}"}

    def send_events(self, run_id, events, *, timeout=120):
        self.timeouts.append(timeout)
        if self.fail:
            self.fail -= 1
            raise client.ApiError(0, "unreachable", "Cannot reach the server")
        self.batches.append([dict(e) for e in events])

    def upload_bundle(self, run_id, bundle, *, packed=None, on_progress=None):
        if self.upload_error:
            raise self.upload_error
        self.uploads.append((run_id, bundle))
        return {"url": f"{self.server}/t/acme/runs/{run_id}", "findings": len((bundle.get("findings") or {}).get("findings", [])),
                "call_sites": len(bundle["inventory"]["call_sites"])}

    @property
    def events(self) -> list[dict]:
        return [e for batch in self.batches for e in batch]


def out_dir_with_stages(tmp_path, upto: str = "report"):
    """Stage functions that write small real stage files, in place of the agent and the sandbox."""
    from coverage_fixtures import make_bench, make_inventory, make_rank
    from codecop import report as report_mod

    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    inv = {**make_inventory(), "summary": {"files_scanned": 50, "sites": 16, "sites_in_tests": 1, "tables_defined": 3,
                                             "by_engine": {"clickhouse": 12}, "by_language": {"python": 16},
                                             "origins": {"entry_points": {"http": 2}, "sites_with_origin": 5}}}
    rank = {**make_rank(), "depth": "paths", "batches": [{"index": 0, "status": "done", "reason": ""}]}
    rank["shortlist"] = [{**entry, "batch": 0} for entry in rank["shortlist"]]
    for c in rank["candidates"]:
        c["site"].update(role="app", origins=[], origin_count=0)
    profile = {"generated_at": "2026-11-27T10:06:00+00:00", "tables": [{"name": "logs", "rows": 1000}],
               "agent": {"runner": "claude", "cost_usd": 0.5, "turns": 4, "duration_s": 3.0}}
    bench = {**make_bench(), "server_version": "25.8.1", "limits": []}

    def write(name, data):
        (out / f"{name}.json").write_text(json.dumps(data))

    def do_report():
        write("findings", report_mod.build_findings(rank, profile, bench, inv))

    return out, {"discover": lambda: write("inventory", inv), "rank": lambda: write("rank", rank),
                 "profile": lambda: write("profile", profile), "bench": lambda: write("bench", bench), "report": do_report}


def patch_stages(monkeypatch, stages: dict, fail: str | None = None, calls: list | None = None):
    for name, fn in stages.items():
        def stage(*args, _name=name, _fn=fn, **kwargs):
            if calls is not None:
                calls.append(_name)
            if _name == fail:
                raise typer.Exit(1)
            _fn()
        monkeypatch.setattr(cli, name, stage)


@pytest.fixture
def signed_in(tmp_path, monkeypatch):
    """A config dir of our own, a token, and FakeClient in place of the HTTP client."""
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODECOP_SERVER", "http://codecop.test")
    monkeypatch.setenv("CODECOP_TOKEN", "codecop_u_x")
    made: list[FakeClient] = []

    def make(server, token=None):
        made.append(FakeClient(server=server, token=token))
        return made[-1]

    monkeypatch.setattr(client, "Client", make)
    monkeypatch.setattr(live, "FLUSH_INTERVAL_S", 0.01)
    return made


def scan(tmp_path, *extra):
    repo = tmp_path / "demo"
    repo.mkdir(exist_ok=True)
    # these stages are stand-ins of a one-engine scan's: the free baseline pass (a bench before the ask) is left out
    (repo / "codecop.toml").write_text("[baseline]\nenabled = false\n")
    # the database pipeline's stages only: the other kinds of finding (regex, ...) report stages of their own
    return CliRunner().invoke(cli.app, ["scan", str(repo), "--out", str(tmp_path / "out"), "--engine", "clickhouse", "--yes", "--only", "query", *extra])


def test_nothing_is_sent_without_consent_or_when_told_not_to(tmp_path, monkeypatch, signed_in):
    _, stages = out_dir_with_stages(tmp_path)
    patch_stages(monkeypatch, stages)

    # Signed in, but this repository was never agreed to and there is nobody to ask (--yes is about the data profile).
    assert scan(tmp_path).exit_code == 0
    assert signed_in == [], "no client was even built"
    assert not (tmp_path / "out" / "run.json").exists()

    client.record_consent(client.load_settings(), "http://codecop.test", "demo")
    assert scan(tmp_path, "--no-upload").exit_code == 0 and signed_in == []
    assert scan(tmp_path, "--offline").exit_code == 0 and signed_in == []
    # Consent is per server and repository.
    monkeypatch.setenv("CODECOP_SERVER", "http://other.test")
    assert scan(tmp_path).exit_code == 0 and signed_in == []
    monkeypatch.setenv("CODECOP_SERVER", "http://codecop.test")
    # Not signed in: nothing, even when asked for.
    monkeypatch.delenv("CODECOP_TOKEN")
    monkeypatch.setattr(client, "load_token", lambda server: None)
    result = scan(tmp_path, "--upload")
    assert result.exit_code == 0 and signed_in == [] and "Not signed in" in result.output


def test_push_and_scan_share_one_consent(tmp_path, monkeypatch, signed_in):
    out, stages = out_dir_with_stages(tmp_path)
    for fn in stages.values():
        fn()
    repo = tmp_path / "demo"
    repo.mkdir()
    # `codecop push` asks once and records the answer; the next scan of the same repository reports live without asking.
    pushed = CliRunner().invoke(cli.app, ["push", str(repo), "--out", str(out)], input="y\n")
    assert pushed.exit_code == 0, pushed.output
    assert client.has_consent(client.load_settings(), "http://codecop.test", "demo")
    patch_stages(monkeypatch, stages)
    assert scan(tmp_path).exit_code == 0
    assert len(signed_in) == 2 and signed_in[1].events and signed_in[1].uploads

    # A later push of the same out dir goes to the run the scan reported to, not to a second run.
    again = CliRunner().invoke(cli.app, ["push", str(repo), "--out", str(out)])
    assert again.exit_code == 0, again.output
    assert signed_in[2].created == [] and [r for r, _ in signed_in[2].uploads] == ["run1"]


