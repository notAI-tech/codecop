"""CPU and memory per query: the pull's resource statements, what reaches findings and the bundle, the
sandbox's ratios and their spread, the CPU and memory grades, the trade-off rules and the hand-off text.

Everything here is synthetic: invented tables and numbers, canned server answers. Nothing connects to anything."""

from pathlib import Path


from codecop import blockers, client, fidelity, realdb, report
from codecop.realdb import facts as facts_mod
from codecop.realdb import match as match_mod
from codecop.realdb import postgres as rpg

from test_partition_spread import Canned, workload_answers

ROOT = Path(__file__).parents[2]


# ---- the allowlist ----------------------------------------------------------------------------------------------------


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


def test_the_report_stage_makes_the_estimate_unless_turned_off():
    import inspect
    src = inspect.getsource(report.build_findings)
    assert 'get("production_estimate", True)' in src, "on by default: only an explicit false turns it off"


