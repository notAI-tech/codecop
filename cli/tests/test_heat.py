"""Heat (heat.py, docs/kinds.md "Heat"): how hot the code path of a finding is. Each source on its own (the pulled workload
propagated along the call graph, codecop.toml overrides, imported counts in the neutral format and its converters, rules over
the repository, the agent's cited answer), the rule that no hot label rests on a guess, ranking (proven gain first, heat x
gain, unknown between warm and cold, correctness never pushed down by coldness), wording (cold "runs rarely" with its basis,
a per-day effect only as an estimate), the pipeline hook, `codecop heat`, and the bundle contract. No agent, no network."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import budget, cli, heat, kinds
from codecop.agent import AgentResult
from codecop.kinds import pipeline, testkind  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


# --- builders --------------------------------------------------------------------------------------------------------------

def finding(fid="cal1", file="app/svc.py", line=10, symbol="handler", state="fixed", harm="speed", per_call=(75.0, 30.0), kind="calls",
            entry_points=None):
    measures = [kinds.measure("connections_opened", "count", 20, 1), kinds.measure("time_per_call", "ms", *per_call)] if state == "fixed" else []
    return {"kind": kind, "id": fid, "title": "client built per call", "harm": harm, "site": {"file": file, "line": line, "symbol": symbol},
            "outcome": {"state": state, "reason": "verified" if state == "fixed" else "not_asked"},
            "proof": kinds.proof(source="sandbox", measures=measures) if measures else None,
            "origin": {"role": "app", "kind": "http", "entry_points": entry_points or [], "verified": True}}


def site(fid="cal1", file="app/svc.py", line=10, symbol="handler", origins=None, **kw):
    return {"id": fid, "file": file, "line": line, "symbol": symbol, "language": "python", "role": kw.pop("role", "app"),
            "origins": origins or [], "origin_count": len(origins or []), **kw}


def facts(tmp_path, sites=(), call_sites=(), engines=None, config=None, files=None):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    inv = {"kinds": {"calls": {"sites": list(sites)}}, "call_sites": list(call_sites)}
    if engines:
        (out / "db_match.json").write_text(json.dumps({"generated_at": "2026-11-30T00:00:00+00:00", "engines": engines}))
    for rel, text in (files or {}).items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return heat.load(out, root=tmp_path, config=config or {}, inventory=inv)


def ch(sites: dict, queries=()):
    """A ClickHouse engine of db_match.json: {site id: executions in a 1 h window}."""
    return {"clickhouse": {"window_hours": 1.0, "sites": {k: {"match": "exact", "executions": v} for k, v in sites.items()},
                           "queries": list(queries)}}


# --- measured: the pulled workload along the call graph ----------------------------------------------------------------------


# --- user: overrides and imported counts --------------------------------------------------------------------------------


def test_counts_formats_convert_check_and_match(tmp_path):
    log = ['1.2.3.4 - - [29/Nov/2026:10:00:00 +0000] "GET /api/users/123?x=1 HTTP/1.1" 200 5',
           '1.2.3.4 - - [29/Nov/2026:11:00:00 +0000] "GET /api/users/456 HTTP/1.1" 200 5',
           '1.2.3.4 - - [29/Nov/2026:12:00:00 +0000] "POST /api/target/probe HTTP/1.1" 200 5']
    doc = heat.access_log_counts(log)
    assert doc["window_hours"] == 2.0 and {c["target"]: c["count"] for c in doc["counts"]} == {"GET /api/users/{}": 2, "POST /api/target/probe": 1}
    heat.check_counts(doc)
    otel = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"kind": 2, "startTimeUnixNano": "0", "endTimeUnixNano": str(3600 * 10**9),
         "attributes": [{"key": "http.route", "value": {"stringValue": "/api/users/:id"}}, {"key": "http.request.method", "value": {"stringValue": "GET"}}]},
        {"kind": 3, "attributes": [{"key": "http.route", "value": {"stringValue": "/ignored"}}]}]}]}]}
    od = heat.otel_counts(otel)
    assert od["counts"] == [{"target": "GET /api/users/{}", "count": 1}] and od["window_hours"] == 1.0
    apm = heat.apm_csv_counts("Resource,Method,Requests\n/api/users/{id},GET,\"1,200\"\njobs.sync,,5\n", 24)
    assert {c["target"]: c["count"] for c in apm["counts"]} == {"GET /api/users/{}": 1200, "jobs.sync": 5}
    with pytest.raises(ValueError):
        heat.check_counts({"schema": heat.COUNTS_FORMAT, "window_hours": 0, "counts": []})
    with pytest.raises(ValueError):
        heat.apm_csv_counts("a,b\n1,2\n", 24)
    (tmp_path / "counts.json").write_text(json.dumps(apm))
    (tmp_path / "counts.csv").write_text("target,count,window_hours\nGET /api/users/{id},48,48\n")
    assert heat.read_counts(tmp_path / "counts.csv")["counts"][0]["count"] == 48
    o = {"kind": "http", "name": "GET /api/users/<int:user_id>", "file": "app/api.py", "line": 3}
    fx = facts(tmp_path, [site(origins=[o])], config={"heat": {"counts": ["counts.json"]}})
    h = heat.compute(finding(), fx)
    assert h["source"] == "user" and h["basis"][0]["code"] == "imported_counts" and h["calls_per_day"] == 1200 and h["level"] == "warm"


# --- inferred from the repository --------------------------------------------------------------------------------------------

def test_cron_and_interval_texts():
    assert heat.cron_per_day("0 2 * * *") == 1 and heat.cron_per_day("*/5 * * * *") == 288 and heat.cron_per_day("@hourly") == 24
    assert heat.cron_per_day("@every 30s") == 2880 and heat.cron_per_day("0 0 * * 1") == pytest.approx(1 / 7)
    assert heat.cron_per_day("0 */6 * * *") == 4 and heat.cron_per_day("30 0 9 * * *") == 1 and heat.cron_per_day("nonsense") is None
    assert heat.schedule_in("time.NewTicker(30 * time.Second)")[0] == 2880
    assert heat.schedule_in("scheduler.add_job(sync, 'interval', minutes=5)")[0] == 288
    assert heat.schedule_in("setInterval(poll, 60 * 1000)")[0] == 1440
    assert heat.schedule_in("'task': crontab(minute=0, hour=3)")[0] == 1
    assert heat.schedule_in("schedule.every(10).minutes.do(job)")[0] == 144
    assert heat.schedule_in("ctx, cancel := context.WithTimeout(ctx, 5*time.Second)") is None, "a timeout is not an interval"


def test_a_forever_loop_sleep_with_a_named_constant_and_a_retry_backoff_that_is_not(tmp_path):
    poll = "POLL_INTERVAL = 120  # seconds\n\n\nasync def _poll_loop():\n    while True:\n        await work()\n        await asyncio.sleep(POLL_INTERVAL)\n"
    o = {"kind": "job", "name": "_poll_loop", "file": "app/eval.py", "line": 4, "path": ["app/svc.py:5-20 handler", "app/eval.py:4-7 _poll_loop"]}
    fx = facts(tmp_path, [site(origins=[o])], files={"app/eval.py": poll})
    h = heat.compute(finding(), fx)
    assert h["calls_per_day"] == 720 and h["level"] == "warm" and "every 2 min" in h["why"]
    retry = "async def run():\n    backoff = 2\n    while True:\n        try:\n            await connect()\n        except Exception:\n            await asyncio.sleep(backoff)\n"
    o = {"kind": "job", "name": "run", "file": "app/sock.py", "line": 1, "path": ["app/svc.py:5-20 handler", "app/sock.py:1-7 run"]}
    fx = facts(tmp_path, [site(origins=[o])], files={"app/sock.py": retry})
    h = heat.compute(finding(), fx)
    assert h["level"] == "unknown" and h["calls_per_day"] is None, "a local backoff is not a schedule"


def test_a_memoizing_getter_runs_the_line_once_per_process_whatever_its_schedule(tmp_path):
    src = "\n".join(["func (b *backend) get(ctx context.Context) (*Service, error) {", "\tb.mutex.Lock()", "\tdefer b.mutex.Unlock()",
                     "\tif b.service != nil {", "\t\treturn b.service, nil", "\t}", "\tpool, err := pgxpool.New(ctx, dsn)", "}"])
    defs = "func defs() {\n\tSchedule: &host.Schedule{\n\t\tEvery: 30 * time.Second,\n\t}\n}\n"
    o = {"kind": "main", "name": "main main.go", "file": "main.go", "line": 1,
         "path": ["app/svc.go:1-8 get", "app/defs.go:1-5 defs", "main.go:1-5 main"]}
    q = {"id": "q1", "file": "app/svc.go", "line": 7, "symbol": "get"}
    fx = facts(tmp_path, [site(file="app/svc.go", line=7, symbol="get", origins=[o])], [q], engines=ch({"q1": 900}),
               files={"app/svc.go": src, "app/defs.go": defs})
    h = heat.compute(finding(file="app/svc.go", line=7, symbol="get"), fx)
    assert h["level"] == "cold" and h["source"] == "inferred" and h["basis"][-1]["code"] != "memoized"
    assert "once per process: b.service is returned when already set (line 4)" in h["why"]
    assert any(b["code"] == "same_function" for b in h["basis"]), "the measured rate of the function is still listed"


# --- the agent's cited answer -------------------------------------------------------------------------------------------------

class Runner:
    def __init__(self, answers):
        self.answers, self.prompts, self.told = answers, [], []

    def tell(self, step, items=0, estimate=None):
        self.told.append((step, items))

    def run(self, prompt, schema, cwd, **kw):
        self.prompts.append(prompt)
        return AgentResult(output={"answers": self.answers}, cost_usd=0.05, duration_s=1.0)


def test_the_scans_heat_stage_asks_through_the_run_budget_and_reranks_the_stage_file(tmp_path):
    out = tmp_path / "out"
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "sched.py").write_text("x\n" * 20)
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({"kinds": {"testkind": {"sites": [site("t1", symbol="a"), site("t2", symbol="b")]}}}))
    doc = {"kind": "testkind", "findings": heat.annotate([finding("t1", symbol="a", kind="testkind"), finding("t2", symbol="b", kind="testkind")],
                                                         heat.Facts())}
    pipeline.save(out, "testkind", doc)
    run = budget.Run(out, 5.0, settings=budget.agent_settings(None))
    r = Runner([{"id": "t2", "level": "warm", "calls_per_day": 5000, "evidence": "app/sched.py:3"}])
    asked = cli._heat_stage(tmp_path, out, ["testkind"], False, "fake", runner=r, run=run)
    assert asked == 2 and run.calls and run.calls[0]["step"] == "kind_heat"
    saved = pipeline.load(out, "testkind")["findings"]
    assert [f["id"] for f in saved] == ["t2", "t1"] and saved[0]["heat"]["source"] == "agent"


# --- ranking and wording ----------------------------------------------------------------------------------------------------


# --- the pipeline, the report, the command, the contract -----------------------------------------------------------------------


def test_codecop_heat_show_and_import(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({"kinds": {"testkind": {"sites": [site("t1", symbol="a",
                                                    origins=[{"kind": "http", "name": "GET /x", "file": "a.py", "line": 1}])]}}}))
    pipeline.save(out, "testkind", {"kind": "testkind", "sites": 1, "findings": [finding("t1", symbol="a", kind="testkind")]})
    monkeypatch.setenv("CODECOP_CONFIG", str(tmp_path / "none.toml"))
    r = CliRunner().invoke(cli.app, ["heat", "show", str(tmp_path), "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert "1 warm" in r.output and "inferred" in r.output and "No pulled workload" in r.output
    assert pipeline.load(out, "testkind")["findings"][0]["heat"]["level"] == "warm"
    log = tmp_path / "access.log"
    log.write_text('a - - [29/Nov/2026:10:00:00 +0000] "GET /x HTTP/1.1" 200 1\na - - [29/Nov/2026:12:00:00 +0000] "GET /x HTTP/1.1" 200 1\n')
    target = tmp_path / "heat_counts.json"
    r = CliRunner().invoke(cli.app, ["heat", "import", str(log), "--from", "access-log", "--to", str(target)])
    assert r.exit_code == 0, r.output
    doc = json.loads(target.read_text())
    assert doc["schema"] == heat.COUNTS_FORMAT and doc["counts"] == [{"target": "GET /x", "count": 2}]
    r = CliRunner().invoke(cli.app, ["heat", "import", str(log), "--from", "apm-csv", "--to", str(target)])
    assert r.exit_code == 2


def test_the_bundle_contract_has_heat():
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    d = schema["$defs"]["heat"]
    assert set(d["properties"]["level"]["enum"]) == set(heat.LEVELS) and set(d["properties"]["source"]["enum"]) == set(heat.SOURCES)
    assert schema["$defs"]["finding"]["properties"]["heat"] == {"$ref": "#/$defs/heat"}
    assert "heat" in schema["properties"]["findings"]["properties"], "the report's source mix"
    f = finding()
    f["heat"] = heat.finish(f, ("measured", "hot", 20000, None, "high", "x"), [{"source": "measured", "code": "same_function", "text": "x"}])
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(f["heat"], {**d, "$defs": schema["$defs"]})
    assert "Heat" in (ROOT / "docs" / "kinds.md").read_text()
