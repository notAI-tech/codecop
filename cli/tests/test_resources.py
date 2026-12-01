"""CPU and memory per query: the pull's resource statements, what reaches findings and the bundle, the
sandbox's ratios and their spread, the CPU and memory grades, the trade-off rules and the hand-off text.

Everything here is synthetic: invented tables and numbers, canned server answers. Nothing connects to anything."""

import json
from pathlib import Path

import pytest

from codecop import blockers, client, dbcli, fidelity, realdb, report, resources, resources_view
from codecop.realdb import check_statement
from codecop.realdb import clickhouse as rch
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod
from codecop.realdb import postgres as rpg

from test_partition_spread import Canned, workload_answers

ROOT = Path(__file__).parents[2]
CH_NEW = ("ch.workload.memory", "ch.workload.memory_peak_threads", "ch.workload.resources", "ch.workload.resources_arrays",
          "ch.workload.resource_totals", "ch.workload.resource_totals_arrays", "ch.workload.failures", "ch.workload.pressure")
PG_NEW = ("pg.workload.resources", "pg.workload.resources.v15", "pg.workload.resources.v17", "pg.workload.resource_totals",
          "pg.workload.resource_totals.v15", "pg.workload.resource_totals.v17", "pg.workload.temp", "pg.workload.kcache",
          "pg.workload.kcache.v21", "pg.check.settings")


# ---- the allowlist ----------------------------------------------------------------------------------------------------

def test_every_new_statement_is_a_single_optional_read_of_aggregates():
    for sid in (*CH_NEW, *(f"{s}.all_replicas" for s in CH_NEW), "ch.check.capacity"):
        st = rch.STATEMENTS[sid]
        check_statement(st)
        assert st.optional, sid
        assert "exception" not in st.sql.replace("exception_code", ""), "codes only, never the exception text"
        assert not any(w in st.sql for w in ("normalizeQuery", "log_comment", " query,", "(query)")), sid
        if sid.startswith("ch.workload") and "pressure" not in sid and "totals" not in sid:
            assert "GROUP BY normalized_query_hash" in st.sql, sid
    for sid in PG_NEW:
        st = rpg.STATEMENTS[sid]
        check_statement(st)
        assert st.optional and " query " not in st.sql and "query AS" not in st.sql, sid
    assert "shared_blk_read_time" in rpg.STATEMENTS["pg.workload.resources.v17"].sql
    assert "temp_blk_read_time" in rpg.STATEMENTS["pg.workload.resources.v15"].sql and "shared_blk_read_time" not in rpg.STATEMENTS["pg.workload.resources.v15"].sql
    assert "jit_" not in rpg.STATEMENTS["pg.workload.resources"].sql
    assert "OSIdleTimeCPU%" in rch.STATEMENTS["ch.check.capacity"].sql and "NumberOfCPUCores" not in rch.STATEMENTS["ch.check.capacity"].sql


def test_dry_run_lists_them_and_each_switch_turns_its_statements_off():
    on = {s.id for s in dbcli.planned_statements("clickhouse", {"check", "A", "B"}, realdb.pull_settings(None))}
    assert set(CH_NEW) | {"ch.check.capacity"} <= on
    off = {s.id for s in dbcli.planned_statements("clickhouse", {"check", "A", "B"}, realdb.pull_settings(
        {"db_pull": {"cpu": False, "memory": False, "failures": False, "pressure": False, "capacity": False}}))}
    assert not off & (set(CH_NEW) | {"ch.check.capacity"}) and "ch.workload.top" in off
    pg = {s.id for s in dbcli.planned_statements("postgres", {"check", "A", "B"}, realdb.pull_settings(None))}
    assert set(PG_NEW) <= pg
    pg_off = {s.id for s in dbcli.planned_statements("postgres", {"check", "A", "B"}, realdb.pull_settings({"db_pull": {"kcache": False}}))}
    assert "pg.workload.kcache" not in pg_off and "pg.workload.resources" in pg_off


# ---- the ClickHouse pull ------------------------------------------------------------------------------------------------

def resource_answers(**more) -> dict:
    return workload_answers(**{
        "ch.workload.memory_peak_threads": [{"hash": h, "runs": 40, "memory_q": [m, m * 3, m * 8], "max_memory": m * 10,
                                             "memory_byte_ms": float(m * 40 * 50), "duration_q": [50.0, 120.0], "max_ms": 400,
                                             "avg_threads": 3.6, "max_threads": 8} for h, m in (("111", 2_000_000), ("222", 10_000))],
        "ch.workload.resources": [{"hash": "111", "runs": 30, "user_us": 3_000_000, "system_us": 600_000, "cpu_us_q": [100_000, 300_000],
                                   "max_cpu_us": 900_000, "os_cpu_us": 0, "cpu_wait_us": 0, "io_wait_us": 0, "thread_real_us": 9,
                                   "disk_read_bytes": 0, "network_send_bytes": 5000, "spilled_runs": 3, "spilled_bytes": 3_000_000,
                                   "counts_cpu": 1, "counts_os_cpu": 0}],
        "ch.workload.resource_totals": [{"kind": "Select", "runs": 900, "cpu_us": 36_000_000, "memory_byte_ms": 8e12, "max_memory": 9e9},
                                        {"kind": "Insert", "runs": 90, "cpu_us": 4_000_000, "memory_byte_ms": 2e12, "max_memory": 1e8}],
        "ch.workload.failures": [{"hash": "111", "failed_runs": 4, "memory_limit_runs": 3, "timeout_runs": 1, "max_memory_failed": 9_000_000_000},
                                 {"hash": "999", "failed_runs": 2, "memory_limit_runs": 2, "timeout_runs": 0, "max_memory_failed": 1}],
        "ch.workload.pressure": [{"minutes": 1440, "running_q": [0.5, 3.0], "max_running": 9.0, "held_bytes_q": [1e8, 9e8], "max_held_bytes": 4e9}],
        "ch.check.capacity": [{"name": "OSMemoryTotal", "value": "64000000000"}, {"name": "OSCPUCount", "value": "16"},
                              {"name": "max_server_memory_usage", "value": "0"}, {"name": "max_server_memory_usage_to_ram_ratio", "value": "0.9"},
                              {"name": "max_concurrent_queries", "value": "1000"}],
        **more})


def test_the_pull_carries_cpu_memory_failures_pressure_and_capacity(tmp_path):
    reader = Canned(resource_answers(), tmp=tmp_path)
    w = reader.workload(hours=24, top=50)
    heavy, light = w["queries"]
    assert heavy["memory"] == {"q50": 2_000_000, "q95": 6_000_000, "q99": 16_000_000, "max": 20_000_000, "byte_ms": 4e9, "runs": 40}
    assert heavy["threads"] == {"avg": 3.6, "max": 8, "kind": "peak"} and heavy["duration"] == {"q50": 50.0, "q95": 120.0, "max": 400}
    assert heavy["cpu"]["q50_us"] == 100_000 and heavy["cpu"]["os_cpu_us"] is None and heavy["cpu"]["counted"] is True, \
        "a server without task statistics: the OS counters are absent, not 0"
    assert heavy["spill"] == {"runs": 3, "bytes": 3_000_000} and heavy["failures"]["memory_limit"] == 3
    assert "cpu" not in light, "a shape the statement did not return has no CPU, never 0"
    assert w["failures"]["other_shapes"] == {"shapes": 1, "runs": 2, "memory_limit": 2, "timeout": 0}
    assert w["capacity"] == {"memory_total_bytes": 64_000_000_000, "memory_limit_bytes": 57_600_000_000, "memory_limit_from": "ratio of memory",
                             "cores": 16, "max_concurrent_queries": 1000}
    assert w["facts"] == {"cpu": "profile_events", "memory": "query_log", "io_wait": False}
    assert w["pressure"]["running_q95"] == 3.0 and w["resources"]["totals"]["by_kind"][0]["cpu_us"] == 36_000_000
    sent = {sid: p for sid, p, _ in reader.sent}
    assert sent["ch.workload.resources"]["hashes"] == [111, 222]
    for sid in ("ch.workload.memory_peak_threads", "ch.workload.resources", "ch.workload.failures", "ch.check.capacity"):
        assert any(e["id"] == sid and e["sent"] and e["ok"] for e in reader.audit.entries), sid


def test_older_servers_fall_back_and_refusals_are_notes():
    old = Canned(resource_answers(**{"ch.workload.memory_peak_threads": "Code: 47. Unknown identifier peak_threads_usage (UNKNOWN_IDENTIFIER)",
                                     "ch.workload.memory": [{"hash": "111", "runs": 4, "memory_q": [1, 2, 3], "max_memory": 4, "memory_byte_ms": 1.0,
                                                             "duration_q": [1, 2], "max_ms": 3, "avg_threads": 2, "max_threads": 2}],
                                     "ch.workload.resources": "Code: 43. Illegal type (ILLEGAL_TYPE_OF_ARGUMENT)",
                                     "ch.workload.resources_arrays": [], "ch.workload.failures": "Code: 497. Not enough privileges (ACCESS_DENIED)",
                                     "ch.check.capacity": "Code: 497. (ACCESS_DENIED)"}))
    w = old.workload(hours=24, top=50)
    assert w["queries"][0]["threads"]["kind"] == "ever" and "failures" not in w and "capacity" not in w
    assert any("failed runs per shape are not available (the server refused it (ACCESS_DENIED))" in n for n in w["notes"])
    assert any("memory limit and cores are not available" in n for n in w["notes"])
    off = Canned(resource_answers(), settings=realdb.pull_settings({"db_pull": {"cpu": False, "memory": False, "failures": False,
                                                                                 "pressure": False, "capacity": False}}))
    w = off.workload(hours=24, top=50)
    assert not any(s.startswith(("ch.workload.memory", "ch.workload.resource", "ch.workload.failures", "ch.check.capacity")) for s, _, _ in off.sent)
    assert w["facts"] == {"cpu": "none", "memory": "none", "io_wait": False}


# ---- the PostgreSQL pull -------------------------------------------------------------------------------------------------

class PgCanned(rpg.PostgresReader):
    def __init__(self, answers: dict, version_num: int, extensions: dict | None = None):
        conn = realdb.Connection("postgres", "postgres", "db.internal.example", 5432, "svc", realdb.Secret("pw-123456"), "app", True, "prod.env")
        super().__init__(conn, realdb.Audit(None, conn), settings=realdb.pull_settings(None))
        self.answers, self.version_num, self.extensions, self.sent = answers, version_num, extensions or {}, []

    def run_statement(self, stmt, params):
        self.sent.append(stmt.id)
        answer = self.answers.get(stmt.id, [])
        if isinstance(answer, str):
            raise realdb.Refused(answer)
        return answer


def test_postgres_picks_the_form_of_its_version_and_falls_back_on_a_missing_column():
    sums = {"hash": "-42", "executions": 10, "total_ms": 500.0, "plan_ms": 5.0, "read_wait_ms": 100.0, "write_wait_ms": 0.0, "blocks_from_disk": 3,
            "blocks_dirtied": 0, "local_blocks": 0, "temp_blocks_read": 2, "temp_blocks_written": 2, "wal_bytes": 0, "max_ms": 90.0, "stddev_ms": 4.0}
    settings = [{"name": "work_mem", "setting": "4096", "unit": "kB"}, {"name": "track_io_timing", "setting": "on", "unit": None},
                {"name": "block_size", "setting": "8192", "unit": None}, {"name": "hash_mem_multiplier", "setting": "2", "unit": None}]
    r = PgCanned({"pg.workload.resources.v17": "42703 column \"shared_blk_read_time\" does not exist", "pg.workload.resources.v15": [sums],
                  "pg.check.settings": settings, "pg.workload.resource_totals.v17": "42703 x", "pg.workload.resource_totals.v15": [sums]}, 170004)
    notes: list[str] = []
    per, top = r.resources([{"hash": "-42"}], notes)
    assert r.sent[:3] == ["pg.check.settings", "pg.workload.resources.v17", "pg.workload.resources.v15"]
    assert per["-42"]["busy_ms"] == 400.0 and per["-42"]["temp_bytes"] == 16384 and per["-42"]["max_ms"] == 90.0
    assert top["settings"]["work_mem_bytes"] == 4_194_304 and top["settings"]["track_io_timing"] is True
    assert top["facts"] == {"cpu": "none", "memory": "none", "io_wait": True}
    assert "CPU per statement is not counted by this server: it needs the pg_stat_kcache extension" in notes
    # 13: the oldest form at once; without track_io_timing no busy time (it would be the run time)
    r13 = PgCanned({"pg.workload.resources": [sums], "pg.check.settings": settings[:1]}, 130010, {"pg_stat_kcache": "2.1.3"})
    per, top = r13.resources([{"hash": "-42"}], [])
    assert "pg.workload.resources" in r13.sent and per["-42"]["busy_ms"] is None and "pg.workload.kcache.v21" in r13.sent


# ---- carried to the match file, findings and the bundle ----------------------------------------------------------------

def test_memory_and_time_reach_findings_and_the_bundle_as_numbers(tmp_path):
    w = Canned(resource_answers()).workload(hours=24, top=50)
    q = w["queries"][0]
    row = {"executions": q["executions"], **match_mod.resource_fields([q], q["executions"])}
    assert row["max_memory"] == q["max_memory"] and row["resources"]["memory"]["q50"] == 2_000_000
    ctx = {"window_hours": 24, **{k: w[k] for k in match_mod.RESOURCE_CONTEXT if k in w}}
    got = facts_mod.resources_measured({**row, "total_ms": 1000}, ctx)
    assert got["memory"]["typical_bytes"] == 2_000_000 and got["memory"]["limit_stops"] == 3 and got["memory"]["source"] == "query_log"
    assert got["cpu"]["typical_ms"] == 100.0 and got["cpu"]["share"] == round(3_600_000 / 40_000_000, 4) and got["cpu"]["source"] == "profile_events"
    assert got["time"] == {"total_ms": 1000, "typical_ms": 50.0, "p95_ms": 120.0, "max_ms": 400} and got["threads_avg"] == 3.6
    # an old pull: only the two memory numbers and the time, and nothing claimed that was not pulled
    old = facts_mod.resources_measured({"executions": 10, "max_memory": 900, "avg_memory": 300, "total_ms": 50}, {"window_hours": 24})
    assert old == {"memory": {"max_bytes": 900, "mean_bytes": 300, "source": "query_log"}, "time": {"total_ms": 50}}
    pg = facts_mod.resources_measured({"executions": 4, "max_ms": 12.5, "temp_blocks": 8, "total_ms": 20}, {"window_hours": None})
    assert pg == {"time": {"total_ms": 20, "max_ms": 12.5}, "max_ms": 12.5, "temp_bytes_per_run": 16384.0}
    # the database section may say what counted a site's CPU; nowhere else may it carry `source`
    assert client.find_forbidden({"database": {"workload": {"clickhouse": {"sites": {"s1": got}}}}}) == []
    assert client.find_forbidden({"database": {"workload": {"clickhouse": {"source": "prod.env"}}}}) == ["database.workload.clickhouse.source"]


# ---- the sandbox's ratios, the trade-off and the fact -------------------------------------------------------------------

def runs(values, key="memory_bytes", **more):
    return [{key: v, **more} for v in values]


def test_ratios_are_medians_with_the_range_of_the_runs():
    b = [{"cpu_ms": c, "memory_bytes": 100_000_000, "duration_ms": 10.0} for c in (100, 110, 90, 105, 95)]
    v = [{"cpu_ms": c, "memory_bytes": 520_000_000, "duration_ms": 12.0} for c in (30, 33, 29, 31, 32)]
    p = resources.profile(b, v, {"cpu_kind": "rusage", "memory_kind": "tracker"}, {"cpu_kind": "rusage", "memory_kind": "tracker"},
                          interleave=True, is_noisy=False)
    assert p["cpu"]["ratio"] == 0.31 and p["cpu"]["low"] == 0.29 and p["cpu"]["high"] == 0.33 and p["cpu"]["runs"] == 5
    assert p["memory"]["ratio"] == 5.2 and p["interleaved"] is True
    cfg = resources.settings_of(None)
    j = resources.judge(p, cfg)
    assert j["memory"] == "over" and j["cpu"] == "within"
    cost = resources.cost_of(j and {"judged": j})
    assert cost["reason"] == "fix_costs_memory" and cost["within"] is False
    # ratio over the limit but a small absolute: noise, not a cost
    small = resources.profile(runs([1_000_000] * 5), runs([5_000_000] * 5), {}, {"memory_kind": "tracker"}, interleave=True, is_noisy=False)
    assert resources.judge(small, cfg)["memory"] == "within"
    # the limit inside the runs' range: near the limit, a trade-off too
    near = resources.profile(runs([100_000_000] * 5), runs([150e6, 180e6, 190e6, 210e6, 260e6]), {}, {}, interleave=True, is_noisy=False)
    assert resources.judge(near, cfg)["memory"] == "near_limit"
    # CPU beside other containers is never judged
    noisy = resources.profile(runs([10.0] * 5, "cpu_ms"), runs([200.0] * 5, "cpu_ms"), {"cpu_kind": "rusage"}, {"cpu_kind": "rusage"},
                              interleave=True, is_noisy=True)
    assert resources.judge(noisy, cfg)["cpu"] == "not_judged"
    # the same reads and half the memory: a fact, never a win
    less = resources.profile(runs([400e6] * 5), runs([150e6] * 5), {}, {}, interleave=True, is_noisy=False)
    assert resources.fact(less, cfg) == "less_memory"


def outcome_of(variant_resources):
    rec = {"baseline": {"ok": True, "read_rows": 1_000_000, "read_bytes": 80_000_000, "result_rows": 10, "memory_bytes": 100_000_000}}
    var = {"kind": "rewrite", "verdict": "win", "same_results": True, "results_match": True, "compared": "rows", "sql": "", "reason": "",
           "var": {"ok": True, "read_rows": 10_000, "read_bytes": 800_000, "result_rows": 10, "memory_bytes": 520_000_000},
           **({"resources": variant_resources} if variant_resources is not None else {})}
    return blockers.candidate_outcome("clickhouse", {"finding": "Q-001", "tables": ["events"]}, rec, [var], [], {}, {}, blockers.settings_of(None))


def test_memory_takes_a_win_away_and_an_old_bench_reports_as_before():
    assert outcome_of(None)["state"] == "fixed", "a bench without the profile: the read verdict decides, as before"
    over = {"memory": {"ratio": 5.2, "low": 5.0, "high": 5.4, "before": 1e8, "after": 5.2e8}, "cpu_kind": "rusage",
            "cpu": {"ratio": 0.31, "low": 0.29, "high": 0.33, "before": 100, "after": 31},
            "judged": {"memory": "over", "cpu": "within", "thresholds": {"memory_trade_off_ratio": 2.0}}}
    o = outcome_of(over)
    assert (o["state"], o["reason"]) == ("blocked", "fix_costs_memory") and o["evidence"]["trade_off"] is True
    assert o["evidence"]["cpu_ratio"] == 0.31 and o["evidence"]["resource_cost"]["memory"] == "over"
    assert outcome_of({**over, "judged": {"memory": "near_limit", "cpu": "within"}})["reason"] == "resource_cost_near_limit"
    assert outcome_of({**over, "judged": {"memory": "within", "cpu": "over"}})["reason"] == "fix_costs_cpu"
    fine = outcome_of({**over, "judged": {"memory": "within", "cpu": "not_judged"}})
    assert fine["state"] == "fixed" and fine["evidence"]["cpu_ratio"] == 0.31
    assert report.REASON_LABEL["fix_costs_memory"].endswith("(a trade-off)") and "blocked" not in report.REASON_LABEL["fix_costs_cpu"]


# ---- grades and the estimate --------------------------------------------------------------------------------------------

def test_cpu_is_graded_against_the_machine_factor_and_memory_against_the_median():
    prod = {"memory_per_run": {"q50": 100e6, "q99": 900e6}, "cpu_ms_per_run": {"q50": 40.0}}
    rec = {"baseline": {"ok": True, "memory_kind": "tracker", "memory_bytes": 140e6, "runs_detail": {"memory_bytes": [120e6, 130e6, 140e6]},
                        "cpu_ms": 80.0, "cpu_kind": "rusage"}}
    assert fidelity.cpu_factor(rec["baseline"], prod) == 2.0
    few = fidelity.machine_factor([("close", 2.0), ("near", 9.0)], 3)
    assert few["used"] is False and few["candidates"] == 1
    got = fidelity.resource_check(rec, prod, few)
    assert got["resources"] == {"cpu": "unchecked", "memory": "close"} and got["ratios"]["memory"] == 1.3
    machine = fidelity.machine_factor([("close", 2.0), ("close", 2.2), ("close", 1.8)], 3)
    assert machine["median"] == 2.0 and fidelity.resource_check(rec, prod, machine)["resources"]["cpu"] == "close"


def finding_for_estimate(grade="close"):
    return {"finding": "Q-001", "site": {"file": "svc/usage.go", "line": 212}, "tables": ["events"],
            "fidelity": {"grade": grade, "ratios": {"bytes_read": 1.2}, "resources": {"cpu": "close", "memory": "near"}},
            "real": {"window_hours": 24, "executions": 41200, "read_bytes": 17.3e12, "share_of_read_bytes": 0.221,
                     "cpu": {"typical_ms": 412, "p95_ms": 900, "seconds_per_day": 57600, "share": 0.184, "cores": 0.67, "source": "profile_events"},
                     "memory": {"typical_bytes": 118e6, "p95_bytes": 640e6, "max_bytes": 3.8e9, "limit_stops": 0, "source": "query_log"}},
            "variants": [{"kind": "rewrite", "change": "filter on the key prefix", "verdict": "win",
                          "scales": [{"baseline": {"read_bytes": 148e6}, "variant": {"read_bytes": 3.1e6}}],
                          "resources": {"measured": True, "runs": 5, "cpu_kind": "rusage", "memory_kind": "tracker", "threads": 4,
                                        "cpu": {"ratio": 0.31, "low": 0.29, "high": 0.33, "runs": 5, "before": 412, "after": 128},
                                        "memory": {"ratio": 0.51, "low": 0.5, "high": 0.52, "runs": 5, "before": 96e6, "after": 49e6},
                                        "spill": {"ratio": 1.0, "before": 0, "after": 0, "spills_before": False, "spills_after": False},
                                        "judged": {"memory": "within", "cpu": "within"}}}]}


def test_the_estimate_is_on_by_default_and_gated_per_resource_by_its_grade():
    f = finding_for_estimate()
    report.resource_grades([f], {}, {}, resources.settings_of(None), False)
    assert "resource_estimate" not in f, "[report] production_estimate = false turns it off"
    est = report.production_estimate(f, None)
    assert est["judged"] and est["basis"] == "production x sandbox ratio" and est["cpu_seconds_per_day"]["value"] == round(57600 * 0.31, 3)
    assert est["cpu_seconds_per_day"]["from"] == 57600 and est["cpu_seconds_per_day"]["ratio"] == 0.31, "the basis travels with the figure"
    assert est["grades"] == {"read": "close", "cpu": "close", "memory": "near"} and est["window_hours"] == 24
    assert "memory_typical_bytes" in est and "memory_max_bytes" not in est, "a max only from the heavy run"
    off = report.production_estimate(finding_for_estimate("off"), None)
    assert off == {"judged": False, "why": "graded_off", "grade": "off"}
    near = report.production_estimate(finding_for_estimate("near"), None)
    assert near["cpu_seconds_per_day"]["low"] < est["cpu_seconds_per_day"]["low"], "near widens the range"
    # CPU graded off, memory not graded: neither is estimated, each is "not judged" with why; the read figure stays
    g = finding_for_estimate()
    g["fidelity"]["resources"] = {"cpu": "off", "memory": "unchecked"}
    part = report.production_estimate(g, None)
    assert part["judged"] and "read_bytes_per_day" in part and "cpu_seconds_per_day" not in part and "memory_typical_bytes" not in part
    assert part["not_judged"] == {"cpu": "graded_off", "memory": "not_graded"}
    # a memory grade of near widens memory's own range by memory's ratio
    h = finding_for_estimate()
    h["fidelity"]["ratios"]["memory"] = 2.0
    wide = report.production_estimate(h, None)["memory_typical_bytes"]
    assert wide["low"] == round(118e6 * 0.5 / 2.0, 3) and wide["high"] == round(118e6 * 0.52 * 2.0, 3)


def test_the_report_stage_makes_the_estimate_unless_turned_off():
    import inspect
    src = inspect.getsource(report.build_findings)
    assert 'get("production_estimate", True)' in src, "on by default: only an explicit false turns it off"


def test_postgres_busy_time_stands_in_the_cpu_row_and_is_never_called_cpu():
    f = finding_for_estimate()
    f["real"] = {"window_hours": 48, "executions": 2000, "read_bytes": 1e9, "share_of_read_bytes": 0.1, "busy_ms_per_run": 7.5, "avg_ms": 9.0}
    f["variants"][0]["resources"]["time"] = {"ratio": 0.5, "low": 0.45, "high": 0.55, "runs": 5, "before": 9.0, "after": 4.5}
    rows = resources_view.rows(f, "postgres")
    busy = next(r for r in rows if r["key"] == "busy")
    assert rows[1] is busy and not any(r["key"] == "cpu" for r in rows), "busy time takes the CPU row's place"
    assert busy["resource"] == "Busy time" and busy["qualifier"] == "upper bound of CPU, includes lock waits"
    assert "pg_stat_statements does not count CPU (pg_stat_kcache does)" in busy["production"]
    assert busy["estimate"] is None and busy["grade"] is None and busy["sandbox"]["ratio"] == 0.5
    text = resources_view.handoff(f, "postgres")
    assert "busy time 7.5 ms a run" in text and "not CPU" in text and "CPU x" not in text
    # with kcache's CPU in the pull, real CPU stands there
    f["real"]["cpu"] = {"typical_ms": 3.0, "seconds_per_day": 3.0}
    assert [r["key"] for r in resources_view.rows(f, "postgres")][1] == "cpu"


def test_the_hand_off_states_the_sandbox_and_production_lines():
    f = finding_for_estimate()
    text = resources_view.handoff(f, "clickhouse")
    assert text.startswith("Q-001 svc/usage.go:212  (ClickHouse, table events)")
    assert "Change: filter on the key prefix. Verified in the sandbox: same rows." in text
    assert "CPU x0.31 (412 ms -> 128 ms, 5 runs, x0.29 to x0.33)" in text and "no spill" in text
    assert "Production today, 24 h: 41,200 runs" in text and "Estimate" not in text, "no estimate line unless it was computed"
    f["resource_estimate"] = report.production_estimate(f, None)
    text = resources_view.handoff(f, "clickhouse")
    assert "An estimate is production x the sandbox ratio. It is not a measurement and not a saving." in text
    assert "Basis: production x the sandbox ratio (" in text and "CPU 16.0 h x 0.31" in text and "24 h window" in text
    html = report._resources_html(f, "clickhouse")
    assert "Resource profile" in html and "x0.31" in html and "In production with the fix" in html


def test_the_fixture_has_every_new_field():
    fx = json.loads((ROOT / "schemas" / "fixtures" / "resource_profile_bundle.json").read_text())
    f = fx["findings"]["findings"][0]
    assert {"cpu", "memory", "time", "io", "spill", "result", "threads_avg"} <= set(f["load"])
    v = f["variants"][0]
    assert {"resources", "resource_cost"} <= set(v) and "resources" in v["heavy"] and "resources" in v["scales"][0]
    assert {"cpu_ms", "cpu_kind", "memory_kind", "runs_detail", "noisy", "threads", "spill_bytes", "result_bytes"} <= set(v["scales"][0]["variant"])
    assert f["fidelity"]["resources"] and "resource_estimate" in f and fx["findings"]["summary"]["machine_factor"]
    w = fx["database"]["workload"]["clickhouse"]
    assert {"resources", "pressure", "capacity", "facts"} <= set(w)
    assert client.find_forbidden(fx) == []
    pytest.importorskip("jsonschema").validate(fx, json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text()))


def test_postgres_runs_count_cpu_time_though_its_explain_measurement_does_not():
    # PostgreSQL: CPU from log_statement_stats runs, memory from the plan (one figure per side, plan_nodes)
    b = [{"cpu_ms": 10.0, "duration_ms": 11.0}] * 5
    v = [{"cpu_ms": 100.0, "duration_ms": 101.0}] * 5
    p = resources.profile(b, v, {"memory_bytes": 4_000_000, "memory_kind": "plan_nodes"}, {"memory_bytes": 400_000_000, "memory_kind": "plan_nodes"},
                          interleave=False, is_noisy=False)
    assert p["cpu_kind"] == "rusage" and p["memory"]["runs"] == 1 and p["memory"]["ratio"] == 100.0
    j = resources.judge(p, resources.settings_of({"cpu_trade_off_ratio": 3}))
    assert j == {**j, "memory": "over", "cpu": "over"} and j["thresholds"]["cpu_trade_off_ratio"] == 3.0
    assert resources.baseline_fields(b, "")["cpu_kind"] == "rusage"
