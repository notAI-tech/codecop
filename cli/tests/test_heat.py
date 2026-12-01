"""Heat (heat.py, docs/kinds.md "Heat"): how hot the code path of a finding is. Each source on its own (the pulled workload
propagated along the call graph, codecop.toml overrides, imported counts in the neutral format and its converters, rules over
the repository, the agent's cited answer), the rule that no hot label rests on a guess, ranking (proven gain first, heat x
gain, unknown between warm and cold, correctness never pushed down by coldness), wording (cold "runs rarely" with its basis,
a per-day effect only as an estimate), the pipeline hook, `codecop heat`, and the bundle contract. No agent, no network."""

import json
import math
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import budget, cli, heat, kinds, verdicts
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

def test_measured_from_the_findings_own_function_is_a_lower_bound_per_day(tmp_path):
    fx = facts(tmp_path, [site()], [{"id": "q1", "file": "app/svc.py", "line": 12, "symbol": "handler", "origins": []}],
               engines=ch({"q1": 500}))
    h = heat.compute(finding(), fx)
    assert h["source"] == "measured" and h["level"] == "hot" and h["calls_per_day"] == 12000
    assert h["basis"][0]["code"] == "same_function" and h["basis"][0]["evidence"] == "app/svc.py:12" and h["confidence"] == "high"
    assert h["effect"]["estimate"] is True and h["effect"]["per_day_ms"] == pytest.approx(12000 * 45.0)
    assert "an estimate" in h["words"] and "Hot: about 12 k calls/day" in h["words"]


def test_a_statement_in_a_loop_of_the_function_is_not_a_lower_bound(tmp_path):
    q = {"id": "q1", "file": "app/svc.py", "line": 12, "symbol": "handler", "loop_summary": {"kind": "per-item", "hop": 0}}
    fx = facts(tmp_path, [site()], [q], engines=ch({"q1": 500}))
    assert heat.compute(finding(), fx)["source"] != "measured"


def test_measured_propagates_from_a_caller_on_the_path_and_from_the_entry_point(tmp_path):
    path = ["app/svc.py:5-20 handler", "app/api.py:30-60 route_orders"]
    o = {"kind": "http", "name": "GET /orders", "file": "app/api.py", "line": 30, "hops": 1, "path": path}
    caller = {"id": "q2", "file": "app/api.py", "line": 41, "symbol": "route_orders", "origins": [o]}
    fx = facts(tmp_path, [site(origins=[o])], [caller], engines=ch({"q2": 10}))
    h = heat.compute(finding(), fx)
    assert h["basis"][0]["code"] == "caller_on_path" and h["calls_per_day"] == 240 and h["level"] == "warm"
    assert h["confidence"] == "medium"
    # no path recorded: the entry point it shares with a statement reached from that entry point alone
    o2 = {k: v for k, v in o.items() if k != "path"}
    other = {"id": "q3", "file": "app/repo.py", "line": 7, "symbol": "load", "origins": [o2]}
    fx = facts(tmp_path, [site(origins=[o2])], [other], engines=ch({"q3": 1000}))
    h = heat.compute(finding(), fx)
    assert h["basis"][0]["code"] == "same_entry" and h["calls_per_day"] == 24000 and "GET /orders" in h["why"]


def test_a_shared_statement_is_split_and_never_makes_a_hot_label(tmp_path):
    q = {"id": "q1", "file": "app/svc.py", "line": 12, "symbol": "handler"}
    fx = facts(tmp_path, [site()], [q], engines=ch({"q1": 5000}, queries=[{"site_ids": ["q1", "q9"]}]))
    h = heat.compute(finding(), fx)
    assert h["calls_per_day"] == 60000 and h["level"] == "warm" and h["confidence"] == "low" and "split evenly" in h["why"]


def test_postgres_per_day_comes_from_the_days_since_the_statistics_reset(tmp_path):
    eng = {"postgres": {"window_hours": None, "since": "2026-11-20 00:00:00+00", "sites": {"q1": {"match": "exact", "executions": 1000}}}}
    fx = facts(tmp_path, [site()], [{"id": "q1", "file": "app/svc.py", "line": 12, "symbol": "handler"}], engines=eng)
    h = heat.compute(finding(), fx)
    assert h["calls_per_day"] == pytest.approx(100.0) and "10.0 d since stats reset" in h["why"]


def test_query_findings_expose_their_measured_executions_without_reordering():
    data = {"findings": [{"finding": "Q-001", "id": "a", "real": {"executions_per_day": 50.0, "window_hours": 24}, "outcome": {"state": "fixed"}},
                         {"finding": "Q-002", "id": "b", "real": {"executions_per_day": 90000.0, "window_hours": 24}}]}
    out = heat.apply_to_report(data, heat.Facts())
    assert [f["finding"] for f in out["findings"]] == ["Q-001", "Q-002"]
    assert out["findings"][0]["heat"]["level"] == "cold" and out["findings"][1]["heat"]["level"] == "hot"
    assert out["findings"][1]["heat"]["source"] == "measured" and out["heat"]["by_kind"]["query"]["sources"] == {"measured": 2}


# --- user: overrides and imported counts --------------------------------------------------------------------------------

def test_a_codecop_toml_override_wins_and_matches_a_route_in_any_spelling(tmp_path):
    o = {"kind": "http", "name": "POST /api/target/{target_id}/probe", "file": "app/main.py", "line": 9}
    cfg = {"heat": {"entries": {"post /api/target/:id/probe": 3, "nightly": "cold"}}}
    q = {"id": "q1", "file": "app/svc.py", "line": 12, "symbol": "handler"}
    fx = facts(tmp_path, [site(origins=[o])], [q], engines=ch({"q1": 500}), config=cfg)
    h = heat.compute(finding(), fx)
    assert h["source"] == "user" and h["level"] == "cold" and h["calls_per_day"] == 3 and h["basis"][0]["code"] == "override"
    assert any(b["source"] == "measured" for b in h["basis"]), "the measured basis is still listed"
    with pytest.raises(ValueError):
        heat.settings_of({"heat": {"entries": {"x": "tepid"}}})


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


def test_a_job_schedule_declared_at_its_registration_is_a_code_fact(tmp_path):
    src = "import cron\n\n\ncron.schedule('0 2 * * *', nightly)\n\n\ndef nightly():\n    pass\n"
    o = {"kind": "job", "name": "nightly", "file": "app/jobs.py", "line": 4, "path": ["app/svc.py:5-20 handler", "app/jobs.py:7-8 nightly"]}
    fx = facts(tmp_path, [site(origins=[o])], files={"app/jobs.py": src})
    h = heat.compute(finding(), fx)
    assert h["level"] == "cold" and h["calls_per_day"] == 1 and h["basis"][0]["code"] == "schedule"
    assert h["words"].startswith("Runs rarely: job nightly: schedule 0 2 * * *") and h["basis"][0]["evidence"] == "app/jobs.py:4"


def test_a_schedule_block_in_a_definition_builder_on_the_path(tmp_path):
    src = "\n".join(["func defs() []host.Definition {", "\treturn []host.Definition{{", "\t\tName: \"retention\",",
                     "\t\tSchedule: &host.Schedule{", "\t\t\tID: \"x\",", "\t\t\tEvery: 24 * time.Hour, Offset: 2 * time.Hour,",
                     "\t\t},", "\t}}", "}"])
    o = {"kind": "main", "name": "main main.go", "file": "main.go", "line": 1,
         "path": ["app/svc.go:5-20 get", "app/defs.go:1-9 defs", "main.go:1-5 main"]}
    fx = facts(tmp_path, [site(file="app/svc.go", origins=[o])], files={"app/defs.go": src})
    h = heat.compute(finding(file="app/svc.go"), fx)
    assert h["level"] == "cold" and h["calls_per_day"] == 1 and "every 1 d" in h["why"]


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


def test_entry_point_kinds_routes_and_no_hot_label_on_a_guess(tmp_path):
    def level(origins, **kw):
        return heat.compute(finding(), facts(tmp_path, [site(origins=origins, **kw)]))
    http = level([{"kind": "http", "name": "GET /orders", "file": "a.py", "line": 1}])
    assert http["level"] == "warm" and http["source"] == "inferred" and http["confidence"] == "low" and http["calls_per_day"] is None
    admin = level([{"kind": "http", "name": "POST /api/target/probe", "file": "a.py", "line": 1}])
    assert admin["level"] == "cold" and "a person triggers it (probe)" in admin["words"]
    health = level([{"kind": "http", "name": "GET /healthz", "file": "a.py", "line": 1}])
    assert health["level"] == "warm", "a health check is polled often, but a guess never makes a hot label"
    both = level([{"kind": "http", "name": "GET /orders", "file": "a.py", "line": 1}, {"kind": "cli", "name": "python a.py", "file": "a.py", "line": 9}])
    assert both["level"] == "warm", "the hottest entry point decides"
    job = level([{"kind": "job", "name": "sync", "file": "a.py", "line": 1}, {"kind": "cli", "name": "python a.py", "file": "a.py", "line": 9}])
    assert job["level"] == "unknown" and "whose rate the code does not state" in job["words"]
    assert level([], role="test", is_test=True)["level"] == "cold"
    assert level([])["level"] == "unknown" and level([])["words"] == "How often this runs is not known"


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


def test_a_cache_miss_branch_and_a_per_item_loop(tmp_path):
    src = "\n" * 4 + "def handler(key):\n    hit = cache.get(key)\n    if cached is None:\n        pass\n    if cache_entry is None:\n        client = httpx.Client()\n"
    o = {"kind": "http", "name": "GET /orders", "file": "app/api.py", "line": 1, "path": ["app/svc.py:5-12 handler"]}
    fx = facts(tmp_path, [site(line=10, origins=[o])], files={"app/svc.py": src})
    h = heat.compute(finding(line=10), fx)
    assert h["level"] == "cold" and any(b["code"] == "cache_miss" for b in h["basis"]) and "only on a cache miss" in h["why"]
    loop = {"kind": "per-item", "hop": 1, "file": "app/api.py", "line": 4}
    h = heat.compute(finding(file="app/other.py"), facts(tmp_path, [site(file="app/other.py", origins=[{"kind": "http", "name": "GET /orders", "file": "a.py", "line": 1}],
                                                      loop_summary=loop)]))
    assert h["level"] == "warm" and h["range"][1] == 100_000 and "once per item" in h["why"]


# --- the agent's cited answer -------------------------------------------------------------------------------------------------

class Runner:
    def __init__(self, answers):
        self.answers, self.prompts, self.told = answers, [], []

    def tell(self, step, items=0, estimate=None):
        self.told.append((step, items))

    def run(self, prompt, schema, cwd, **kw):
        self.prompts.append(prompt)
        return AgentResult(output={"answers": self.answers}, cost_usd=0.05, duration_s=1.0)


def test_one_cited_question_for_a_verified_finding_whose_heat_is_unknown(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "sched.py").write_text("x\n" * 20)
    store = verdicts.Store(tmp_path / "out")
    fx = facts(tmp_path, [site()])
    fs = heat.annotate([finding(), finding("cal2", state="not_judged"), finding("cal3")], fx)
    asked = heat.questions(fs, fx)
    assert [f["id"] for f in asked] == ["cal1", "cal3"], "only verified findings with unknown heat"
    r = Runner([{"id": "cal1", "level": "hot", "calls_per_day": 50000, "trigger": "schedule", "evidence": "app/sched.py:7"},
                {"id": "cal3", "level": "cold", "evidence": "", "why": "a guess"}])
    assert heat.ask(asked, fx, r, store) == 2 and r.told == [("kind_heat", 2)] and "path:line" in r.prompts[0]
    h1, h3 = heat.compute(finding(), fx), heat.compute(finding("cal3"), fx)
    assert h1["source"] == "agent" and h1["level"] == "warm", "an answer is a claim: never hot"
    assert h1["basis"][-1]["evidence"] == "app/sched.py:7"
    assert h3["level"] == "unknown" and h3["basis"][-1]["code"] == "agent_ignored", "an uncited answer is ignored"
    fx2 = heat.load(tmp_path / "out", root=tmp_path, inventory={"kinds": {"calls": {"sites": [site()]}}}, verdicts=verdicts.Store(tmp_path / "out"))
    assert heat.questions(heat.annotate([finding()], fx2), fx2) == [], "a re-run never asks again"
    assert "kind_heat" in budget.KINDS and budget.STEP_OF["kind_heat"] == "kind_heat"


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

def test_ranking_proven_first_then_heat_times_gain_unknown_between_warm_and_cold():
    def ranked(level, per_day=None, state="fixed", harm="speed", gain=(75.0, 30.0)):
        f = finding(state=state, harm=harm, per_call=gain)
        f["heat"] = heat.finish(f, (("inferred" if level != "unknown" else "none"), level, per_day, None, "low", "") if level != "unknown" else None, [])
        return f
    hot, warm, unk, cold = ranked("hot", 50000), ranked("warm", 500), ranked("unknown"), ranked("cold", 2)
    unproven_hot = ranked("hot", 90000, state="not_judged")
    order = sorted([cold, unproven_hot, unk, warm, hot], key=heat.rank_key)
    assert order == [hot, warm, unk, cold, unproven_hot]
    hang = ranked("cold", 1, harm="correctness")
    assert hang["heat"]["heat_log"] >= heat.UNKNOWN_WEIGHT, "a hang on a rare path is not pushed under the unknown ones"
    assert hang["heat"]["words"].startswith("Runs rarely"), "and it is still worded as rare"
    big_gain_cold = ranked("cold", 2, gain=(5000.0, 1.0))
    assert heat.rank_key(big_gain_cold) < heat.rank_key(ranked("cold", 2)), "gain counts within a level"
    assert math.isclose(hot["heat"]["rank"], math.log10(50001) + math.log10(46), rel_tol=1e-3)


def test_words_never_say_measured_saving_and_never_say_blocked():
    f = finding()
    h = heat.finish(f, ("measured", "hot", 1_200_000, None, "high", "from the 3 statements this handler runs"), [])
    assert h["words"].startswith("Hot: about 1.2 M calls/day × 45 ms saved per call") and "(an estimate)" in h["words"]
    assert "measured saving" not in h["words"]
    cold = heat.finish(f, ("inferred", "cold", 1, None, "medium", "daily job, schedule 0 2 * * *"), [])
    assert cold["words"] == "Runs rarely: daily job, schedule 0 2 * * *"
    for text in list(heat.LEVEL_WORDS.values()) + list(heat.SOURCE_WORDS.values()) + [h["words"], cold["words"]]:
        assert "block" not in text.lower()


# --- the pipeline, the report, the command, the contract -----------------------------------------------------------------------

def test_run_kind_and_merge_attach_heat_and_number_in_rank_order(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    a = finding("t1", symbol="a", line=40, kind="testkind", state="not_judged")
    b = finding("t2", symbol="b", kind="testkind")
    pipeline.save(out, "testkind", {"kind": "testkind", "sites": 2, "findings": [a, b]})
    fx = facts(tmp_path, [site("t2", symbol="b", origins=[{"kind": "http", "name": "GET /x", "file": "a.py", "line": 1}])])
    data = pipeline.merge({"findings": []}, out, ["testkind"], heat_facts=fx)
    prefix = kinds.get("testkind").prefix
    assert [(f["finding"], f["id"]) for f in data["findings"]] == [(f"{prefix}-001", "t2"), (f"{prefix}-002", "t1")]
    assert data["heat"]["by_kind"]["testkind"]["levels"] == {"hot": 0, "warm": 1, "cold": 0, "unknown": 1}
    assert "How often it runs:" in kinds.handoff_text(data["findings"][0])
    html = pipeline.report_html(out, data, tmp_path)
    assert "how often it runs" in html.lower()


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
