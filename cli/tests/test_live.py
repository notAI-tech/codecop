"""Live status: events posted while a scan runs. A fake client, no server."""

import json
import threading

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


def test_events_are_batched_ordered_and_small(tmp_path):
    c = FakeClient()
    run = live.LiveRun(c, "run1", url="u", out_dir=tmp_path, state={"server": c.server, "project": "demo"}, background=False)
    for n in range(450):
        run.emit("discover", "progress", "discover.files", f"python: {n} files", {"files_scanned": n})
    assert c.batches == [], "emit never posts: it only queues"
    assert run.flush() is True
    assert [len(b) for b in c.batches] == [200, 200, 50], "one request per batch, not per event"
    assert [e["seq"] for e in c.events] == list(range(450))
    assert set(c.timeouts) == {live.POST_TIMEOUT_S} and live.POST_TIMEOUT_S <= 5
    event = c.events[7]
    assert set(event) == {"seq", "stage", "status", "type", "at", "message", "data"} and event["type"] == "discover.files"
    run.emit("run", "finished", "run.finished")
    run.close()
    assert set(c.events[-1]) == {"seq", "stage", "status", "type", "at"}, "no empty message or data"
    assert json.loads((tmp_path / "run.json").read_text()) == {"server": c.server, "project": "demo", "run_id": "run1", "url": "u", "next_seq": 451}


def test_a_dead_server_is_logged_once_and_then_ignored(tmp_path):
    c, logged = FakeClient(fail=99), []
    run = live.LiveRun(c, "run1", out_dir=tmp_path, background=False, log=logged.append)
    run.emit("discover", "started", "discover.started")
    assert run.flush() is False and run.flush() is False
    assert len(logged) == 1 and "scan continues" in logged[0]
    assert not run.disabled and len(run.pending) == 1, "kept for the next try"
    assert run.flush() is False and run.disabled and run.pending == []
    for _ in range(50):
        run.emit("rank", "progress", "rank.plan", "x")       # no queue growth, no more requests
    run.flush()
    run.close()
    assert len(c.timeouts) == live.MAX_FAILURES and run.pending == [] and len(logged) == 1

    # One failed post is retried with the same seq numbers: the server ignores what it already has.
    c = FakeClient(fail=1)
    run = live.LiveRun(c, "run1", background=False)
    run.emit("discover", "started", "discover.started")
    assert run.flush() is False
    run.emit("discover", "finished", "discover.finished")
    assert run.flush() is True and [e["seq"] for e in c.events] == [0, 1] and run.failures == 0

    # Anything a client raises stays inside: emit and close never raise.
    class Broken(FakeClient):
        def send_events(self, *a, **k):
            raise RuntimeError("boom")
    run = live.LiveRun(Broken(), "run1", background=False)
    run.emit("run", "started", "run.started")
    run.close()


def test_background_thread_posts_without_blocking_emit(tmp_path):
    release = threading.Event()

    class Slow(FakeClient):
        def send_events(self, run_id, events, *, timeout=120):
            release.wait(5)
            super().send_events(run_id, events, timeout=timeout)

    c = Slow()
    run = live.LiveRun(c, "run1", out_dir=tmp_path, interval=0.01)
    for n in range(100):
        run.emit("bench", "progress", "bench.variant", f"Q-{n:03d} rewrite: win")      # returns at once while a post hangs
    assert c.batches == [] or len(c.events) < 100
    release.set()
    run.close()
    assert [e["seq"] for e in c.events] == list(range(100))


def out_dir_with_stages(tmp_path, upto: str = "report"):
    """Stage functions that write small real stage files, in place of the agent and the sandbox."""
    from test_coverage import make_bench, make_inventory, make_rank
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


def test_scan_reports_every_stage_and_uploads_at_the_end(tmp_path, monkeypatch, signed_in):
    out, stages = out_dir_with_stages(tmp_path)
    patch_stages(monkeypatch, stages)
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")

    result = scan(tmp_path, "--skip", "transaction")       # the query pipeline's stages; other kinds add their own events
    assert result.exit_code == 0, result.output
    c = signed_in[0]
    assert len(c.created) == 1 and c.created[0]["timeout"] == live.POST_TIMEOUT_S
    assert c.created[0]["bundle"]["repo"]["name"] == "demo" and c.created[0]["bundle"]["engine"] == "clickhouse"
    events = c.events
    assert [e["seq"] for e in events] == list(range(len(events)))
    assert [(e["stage"], e["status"]) for e in events] == [
        ("run", "started"), ("discover", "started"), ("discover", "finished"), ("discover", "progress"), ("run", "progress"),
        ("rank", "started"), ("rank", "finished"), ("profile", "started"), ("profile", "finished"), ("bench", "started"), ("bench", "finished"),
        ("report", "started"), ("report", "finished"), ("run", "progress"), ("run", "finished")]
    # the run budget: the plan before anything is spent, and what was spent and bought after the report (budget.py)
    assert [e["type"] for e in events if e["status"] == "progress" and e["stage"] == "run"] == ["run.agent.plan", "run.agent.finished"]
    assert all(e["type"] == f"{e['stage']}.{e['status']}" for e in events if e["status"] != "progress")
    by_type = {e["type"]: e for e in events}
    # the call patterns, after discover: counts only
    assert set(by_type["discover.patterns"]["data"]) == {"patterns", "by_kind", "by_confidence", "code_verified", "loops"}
    assert by_type["discover.finished"]["message"] == "16 SQL sites in 50 files"
    assert by_type["discover.finished"]["data"]["by_engine"] == {"clickhouse": 12}
    assert by_type["rank.finished"]["data"] | {"duration_s": 0} == {
        "depth": "paths", "select_sites": 7, "queries": 3, "batches": 1, "batches_done": 1, "candidates": 2, "rejected": 1,
        "table_definitions": 0, "cost_usd": 1.5, "turns": 0, "duration_s": 0}
    assert by_type["profile.finished"]["data"]["tables"] == 1 and by_type["profile.finished"]["data"]["cost_usd"] == 0.5
    assert by_type["bench.finished"]["data"]["by_verdict"] == {"win": 1} and by_type["bench.finished"]["data"]["baselines_ok"] == 1
    assert by_type["report.finished"]["data"]["by_status"] == {"verified": 1, "failed": 1}
    assert by_type["report.finished"]["data"]["coverage"] == {"sites": 16, "non_test": 15, "understood": 12, "examined_sites": 4}
    assert all("duration_s" in e["data"] for e in events if e["status"] == "finished")
    # Labels and counts only: no SQL text, no absolute path, nothing large.
    text = json.dumps(events)
    assert "SELECT" not in text and str(tmp_path) not in text and "/Users/" not in text
    assert all(len(json.dumps(e)) < 2000 for e in events)

    # The bundle goes to the same run, after the events, and carries coverage.
    assert [run_id for run_id, _ in c.uploads] == ["run1"]
    assert c.uploads[0][1]["status"] == "completed" and c.uploads[0][1]["coverage"]["sites"]["found"] == 16
    assert "Dashboard: http://codecop.test/t/acme/runs/run1" in result.output
    state = json.loads((out / "run.json").read_text())
    assert (state["run_id"], state["server"], state["project"], state["next_seq"]) == ("run1", "http://codecop.test", "demo", len(events))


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


def test_failed_stage_is_reported_and_resume_continues_the_same_run(tmp_path, monkeypatch, signed_in):
    out, stages = out_dir_with_stages(tmp_path)
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")
    calls: list[str] = []
    patch_stages(monkeypatch, stages, fail="bench", calls=calls)

    result = scan(tmp_path, "--skip", "transaction")
    assert result.exit_code == 1
    first = signed_in[0]
    tail = [(e["stage"], e["status"], e["type"]) for e in first.events[-3:]]
    assert tail == [("bench", "started", "bench.started"), ("bench", "failed", "bench.failed"), ("run", "failed", "run.failed")]
    assert first.events[-2]["data"]["exit_code"] == 1 and first.events[-1]["data"] == {"stage": "bench"}
    assert first.uploads == [], "no bundle for a run that stopped: the server shows it as failed from its events"
    sent = len(first.events)

    # --resume: the run id recorded in the out dir is used again, and seq continues after the events already sent.
    calls.clear()
    patch_stages(monkeypatch, stages, calls=calls)
    result = scan(tmp_path, "--resume", "--skip", "transaction")
    assert result.exit_code == 0, result.output
    second = signed_in[1]
    assert second.created == [], "no second run"
    assert calls == ["bench", "report"], "finished stages are not run or reported again"
    assert [e["seq"] for e in second.events] == list(range(sent, sent + len(second.events)))
    assert [(e["stage"], e["status"]) for e in second.events] == [
        ("run", "started"), ("run", "progress"), ("bench", "started"), ("bench", "finished"), ("report", "started"), ("report", "finished"),
        ("run", "progress"), ("run", "finished")]
    assert second.events[0]["type"] == "run.resumed"
    assert [run_id for run_id, _ in second.uploads] == ["run1"]

    # A scan without --resume is a new run. With --resume but no record of a run, the stages on disk are summarised.
    assert scan(tmp_path).exit_code == 0 and len(signed_in[2].created) == 1
    (out / "run.json").unlink()
    (out / "bench.json").unlink()
    calls.clear()
    assert scan(tmp_path, "--resume").exit_code == 0
    fourth = signed_in[3]
    assert len(fourth.created) == 1 and calls == ["bench", "report"]
    from_disk = [e for e in fourth.events if (e.get("data") or {}).get("from_disk")]
    assert [e["stage"] for e in from_disk] == ["discover", "rank", "profile"] and all(e["status"] == "finished" for e in from_disk)


def test_a_server_that_fails_never_breaks_the_scan(tmp_path, monkeypatch, signed_in):
    out, stages = out_dir_with_stages(tmp_path)
    patch_stages(monkeypatch, stages)
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")

    # The run cannot be created: the scan runs unreported.
    def refuse(self, bundle, org, *, timeout=120):
        raise client.ApiError(0, "unreachable", "Cannot reach http://codecop.test")
    monkeypatch.setattr(FakeClient, "create_run", refuse)
    result = scan(tmp_path)
    assert result.exit_code == 0 and "continues without reporting" in result.output and (out / "findings.json").exists()
    assert signed_in[0].batches == [] and signed_in[0].uploads == []
    monkeypatch.undo()

    # Events and the final upload fail: one warning each, exit code 0, results on disk.
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODECOP_SERVER", "http://codecop.test")
    monkeypatch.setenv("CODECOP_TOKEN", "codecop_u_x")
    made: list[FakeClient] = []

    def make(server, token=None):
        made.append(FakeClient(fail=99, server=server, token=token))
        made[-1].upload_error = client.ApiError(503, "unavailable", "try later")
        return made[-1]
    monkeypatch.setattr(client, "Client", make)
    patch_stages(monkeypatch, stages)
    result = scan(tmp_path)
    assert result.exit_code == 0, result.output
    # rich wraps at the terminal's width (80 columns with no terminal, as on a CI runner): compare with the line breaks
    # undone, or "`codecop \npush` retries" misses "codecop push" and the test depends on the machine it runs on
    said = " ".join(result.output.split())
    assert said.count("Could not report progress") == 1 and "Upload failed" in said and "codecop push" in said
    assert made[0].batches == [] and len(made[0].timeouts) <= live.MAX_FAILURES


def test_events_file_gets_every_event_with_or_without_a_run(tmp_path, monkeypatch, signed_in):
    """CODECOP_EVENTS_FILE (a hosted job): every LIVE.emit is one JSON line there, for a --no-upload scan (NullRun) as for
    a reported one, so the runner can show stage progress of a pull-request scan that uploads nothing."""
    _, stages = out_dir_with_stages(tmp_path)
    patch_stages(monkeypatch, stages)
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CODECOP_EVENTS_FILE", str(path))
    assert scan(tmp_path, "--no-upload").exit_code == 0 and signed_in == []
    unreported = [json.loads(x) for x in path.read_text().splitlines()]
    assert [(e["stage"], e["status"]) for e in unreported if e["status"] != "progress"][:3] == [
        ("run", "started"), ("discover", "started"), ("discover", "finished")]
    assert unreported[-1]["type"] == "run.finished" and all("at" in e and "type" in e for e in unreported)

    path.unlink()
    client.record_consent(client.load_settings(), "http://codecop.test", "demo")
    assert scan(tmp_path).exit_code == 0
    reported = [json.loads(x) for x in path.read_text().splitlines()]
    assert [e["type"] for e in reported] == [e["type"] for e in signed_in[0].events]

    # an unwritable file costs the file, never the scan
    monkeypatch.setenv("CODECOP_EVENTS_FILE", str(tmp_path / "no" / "such" / "dir" / "events.jsonl"))
    live.NullRun().emit("run", "started", "run.started")
    live.append_event_file("run", "started", "run.started", data={"x": object()})
