"""A new query's limit from what it reads and uses (rows, bytes, memory), time secondary: the fit, the budgets, the
words, and what each engine's reader gives per size. Figures are made up; the engines' outputs are shaped as the
servers write them."""

from __future__ import annotations

import json

from codecop.engines.clickhouse import ClickHouseSandbox
from codecop.engines.postgres import MARK, PostgresSandbox
from codecop.proofs import limits, rules
from codecop.proofs import sizes as SZ

SPEC = {"name": "visits", "unit": "rows per shop", "budget_ms": 1000.0, "read_mb": 1000.0, "memory_mb": 50.0,
        "expected": {"n": 5_000_000, "words": "5,000,000 rows per shop (user)"}}


def _fig(read_mb_per_m: float, ms: tuple, mem_mb: tuple = (5, 6, 7)) -> dict:
    sizes = (30_000, 300_000, 3_000_000)
    return {"grows": "as named", "sizes": [
        {"size": s, "p50_ms": t * 1.4, "p95_ms": t * 1.6, "best_ms": t, "read_rows": s, "read_bytes": int(read_mb_per_m * s),
         "memory_bytes": int(m * 1e6), "spilled": 0, "plan": "full scan"} for s, t, m in zip(sizes, ms, mem_mb)]}


def test_the_limit_rests_on_what_it_reads_and_drifting_times_do_not_move_it():
    calm = rules.limit_of(_fig(800, (5, 40, 300)), SPEC)
    loaded = rules.limit_of(_fig(800, (20, 240, 1800)), SPEC)      # the same reads, times 4-6× slower under load
    assert calm["by"] == loaded["by"] == "read" and calm["limit"] == loaded["limit"]
    assert round(calm["limit"]) == 1_250_000 and calm["verdict"] == loaded["verdict"] == "problem"
    assert calm["read_at"] == 4e9 and calm["k"] == 1.0


def test_memory_past_its_budget_is_the_limit_when_it_comes_first():
    lim = rules.limit_of(_fig(10, (1, 2, 5), mem_mb=(4, 40, 400)), SPEC)
    assert lim["by"] == "memory" and 300_000 < lim["limit"] < 3_000_000 and lim["verdict"] == "problem"


def test_time_alone_is_close_up_to_twice_its_budget_and_a_problem_past_that():
    close = rules.limit_of(_fig(10, (2, 20, 800)), SPEC)      # 5,000,000 at about 1.3 s: over 1 s, under 2 s
    assert close["by"] == "time" and close["verdict"] == "close" and rules.limit_outcome(close) == "holds"
    words = rules.limit_words(_fig(10, (2, 20, 800)), close, SPEC)
    assert "close to its 1 s budget" in words and words.endswith("Holds, close to its time limit.") and "Problem found" not in words
    over = rules.limit_of(_fig(10, (2, 20, 2000)), SPEC)      # about 3.3 s at 5,000,000
    assert over["verdict"] == "problem" and "over 2× its 1 s budget" in rules.limit_words(_fig(10, (2, 20, 2000)), over, SPEC)


def test_reads_that_do_not_grow_hold_whatever_the_times_say():
    fig = _fig(0, (3, 9, 4))
    for p in fig["sizes"]:
        p["read_bytes"], p["read_rows"] = 65_536, 8192
    lim = rules.limit_of(fig, SPEC)
    assert lim["limit"] is None and lim["verdict"] == "holds" and lim["how"] == "flat"
    assert rules.limit_words(fig, lim, SPEC).startswith("`visits`: reads the same as rows per shop grow: at 5,000,000 rows per shop it reads 65.5 KB")


def test_the_line_states_the_real_measures():
    fig = _fig(800, (5, 40, 300))
    text = rules.limit_words(fig, rules.limit_of(fig, SPEC), SPEC)
    assert text == ("`visits`: holds up to about 1,200,000 rows per shop (what it reads passes 1 GB there): at 5,000,000 rows per shop it "
                    "reads 4 GB and uses 7.3 MB (budget 1 GB read, 50 MB memory); time 500 ms. Expected: 5,000,000 rows per shop (user). "
                    "Problem found.")
    assert rules.clean_limit(rules.limit_of(fig, SPEC))["by"] == "read"


def test_an_answer_without_what_it_read_keeps_the_time_limit():
    fig = _fig(800, (5, 40, 300))
    for p in fig["sizes"]:
        for k in rules.SIZE_MEASURES + rules.SIZE_TIMES:
            p.pop(k, None)
    lim = rules.limit_of(fig, SPEC)
    assert lim["by"] == "time" and "read_mb" not in lim and "p50 passes the 1 s budget" in rules.limit_words(fig, lim, SPEC)


def test_the_read_budget_follows_the_path_and_the_settings():
    assert limits.read_budget("on a request path", {}) == 100.0
    assert limits.read_budget("runs per item, in a loop", {}) == 100.0
    assert limits.read_budget("not on a request path CodeCop could see", {}) == 1000.0
    assert limits.read_budget("on a request path", {"query_read_mb_hot": 20}) == 20.0
    assert limits.read_budget("recorded as must fit in", {"query_read_mb": 300}) == 300.0


# --- the engines' readers, on outputs shaped as the servers write them ------------------------------------------------

def _logged(i: int, ms: int, cpu_us: int, mem: int) -> dict:
    return {"query_id": f"codecop-abc-{i}", "read_rows": 3_000_000, "read_bytes": 2_400_000_000, "result_rows": 50, "result_bytes": 4000,
            "memory_usage": mem, "query_duration_ms": ms, "parts": 8, "marks": 370, "marks_total": 375, "real_us": ms * 1000,
            "user_us": cpu_us, "system_us": cpu_us // 10, "io_wait_us": 0, "counts_io_wait": 0, "spill_bytes": 0, "spill_parts": 0,
            "threads": 4, "projections": []}


def test_clickhouse_gives_rows_bytes_peak_memory_and_the_fastest_runs_cpu():
    sb = ClickHouseSandbox.__new__(ClickHouseSandbox)
    sb.clock, sb.thread_override, sb.resource_threads, sb.cores = None, None, None, 4
    sb._http = lambda *a, **k: ""
    sb.run_settings = lambda: {}
    sb.result_hash = lambda *a, **k: "h"
    sb._logged_runs = lambda pattern: [_logged(0, 900, 2_000_000, 90_000_000), _logged(1, 410, 1_500_000, 80_000_000),
                                       _logged(2, 380, 1_200_000, 85_000_000), _logged(3, 650, 1_900_000, 70_000_000)]
    m = sb.measure("SELECT 1", {}, runs=3)
    got = SZ.measures_of(m, "clickhouse")
    assert got == {"read_rows": 3_000_000, "read_bytes": 2_400_000_000, "memory_bytes": 70_000_000, "spilled": 0,
                   "cpu_ms": 1320.0, "best_ms": 380.0}       # the warm-up (run 0) left out; memory the least of the timed runs


class _Pg(PostgresSandbox):
    SESSION = ""

    def __init__(self, plans):
        self.clock, self.block_size, self.plans = None, 8192, plans

    def _psql(self, script, *a, **k):
        return "".join(f"{MARK}\n{json.dumps([p])}\n" for p in self.plans)

    def result_hash(self, sql, params=None):
        return "h"


def _plan(ms: float, spill: bool) -> dict:
    sort = {"Node Type": "Sort", "Actual Rows": 50, "Actual Loops": 1, "Sort Method": "external merge" if spill else "quicksort",
            "Sort Space Used": 9000 if spill else 3000, "Sort Space Type": "Disk" if spill else "Memory",
            "Plans": [{"Node Type": "Seq Scan", "Relation Name": "visits", "Actual Rows": 1000, "Actual Loops": 1,
                       "Rows Removed by Filter": 299_000, "Shared Hit Blocks": 3000, "Shared Read Blocks": 1000}]}
    return {"Plan": {**sort, "Shared Hit Blocks": 3000, "Shared Read Blocks": 1000, "Local Hit Blocks": 10, "Local Read Blocks": 0,
                     "Temp Read Blocks": 500 if spill else 0, "Temp Written Blocks": 500 if spill else 0}, "Execution Time": ms, "Planning Time": 0.2}


def test_postgres_gives_rows_pages_as_bytes_sort_memory_and_a_spill_and_no_cpu():
    m = _Pg([_plan(90, False), _plan(41, False), _plan(39, False), _plan(55, False)]).measure("SELECT 1", {}, runs=3)
    got = SZ.measures_of(m, "postgres")
    assert got == {"read_rows": 300_000, "read_bytes": (4000 + 10) * 8192, "memory_bytes": 3000 * 1024, "spilled": 0, "best_ms": 39.0}
    spilled = SZ.measures_of(_Pg([_plan(90, True), _plan(80, True)]).measure("SELECT 1", {}, runs=1), "postgres")
    assert spilled["spilled"] == 1 and spilled["read_bytes"] == (4000 + 10 + 1000) * 8192 and "cpu_ms" not in spilled


def test_another_engine_gives_nothing_and_its_limit_stays_on_time():
    class M:
        runs = [4.0, 3.0]
    assert SZ.measures_of(M(), "sqlite") == {}


def test_a_postgresql_parameter_compared_with_one_value_is_pinned_like_a_literal():
    sql = "SELECT state, count(*) FROM orders WHERE shop_id = {p1:uuid} AND kind = 'x' GROUP BY state"
    assert SZ._eq_columns(sql, "postgres", {"p1": "u-1"}) == {"shop_id": "u-1", "kind": "x"}
    assert SZ._group_paths(sql, "postgres") == ["state"]


# ---- the memory budget per engine: 2 GB on ClickHouse, 50 MB elsewhere, a value that is set wins on every engine ------

def _group_by(mem_mb: tuple) -> dict:
    """A ClickHouse GROUP BY at three sizes: it reads 300 MB per million rows and holds its groups in memory."""
    sizes = (30_000, 300_000, 3_000_000)
    return {"grows": "as named", "sizes": [
        {"size": s, "p50_ms": t * 1.2, "p95_ms": t * 1.4, "best_ms": t, "cpu_ms": t * 2, "read_rows": s, "read_bytes": 300 * s,
         "memory_bytes": int(m * 1e6), "spilled": 0, "plan": "full scan"} for s, t, m in zip(sizes, (1, 10, 100), mem_mb)]}


def test_the_memory_budget_is_the_engines_unless_one_is_set():
    assert rules.memory_budget("clickhouse") == 2000.0 and rules.memory_budget("ClickHouse", 0) == 2000.0
    assert rules.memory_budget("postgres") == rules.memory_budget("") == rules.memory_budget("sqlite", None) == 50.0
    assert rules.memory_budget("clickhouse", 80) == rules.memory_budget("postgres", 80) == 80.0
    from codecop import proofs
    assert proofs.settings_of({})["query_memory_mb"] == 0.0      # unset: the engine's own
    assert proofs.settings_of({"prove": {"query_memory_mb": 80}})["query_memory_mb"] == 80.0


def test_a_clickhouse_group_by_is_decided_by_what_it_reads_under_2_gb_and_by_memory_under_50_mb():
    fig = _group_by((4, 40, 400))
    spec = {**SPEC, "expected": {"n": 2_000_000, "words": "2,000,000 rows per shop (user)"}}
    before = rules.limit_of(fig, {**spec, "memory_mb": 50.0})
    after = rules.limit_of(fig, {**spec, "memory_mb": rules.memory_budget("clickhouse")})
    assert before["by"] == "memory" and before["verdict"] == "problem" and 300_000 < before["limit"] < 1_000_000
    assert after["by"] == "read" and after["verdict"] == "holds" and round(after["limit"]) == 3_333_333
    words = rules.limit_words(fig, after, spec)
    assert "(what it reads passes 1 GB there)" in words and "(budget 1 GB read, 2 GB memory)" in words, words


def test_a_new_clickhouse_read_gets_2_gb_and_a_postgresql_read_50_mb_and_a_set_value_wins(tmp_path):
    from test_limits import _change, repo
    from test_statement_sizes import CH_DDL, CH_READ
    from codecop import proofs
    ch = repo(tmp_path / "ch", {"db/events.sql": CH_DDL, "app/visits.py": "X = 1\n"}, {"app/visits.py": CH_READ})
    pg = _change(tmp_path / "pg")

    def memory_of(root):
        (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
        return q["detail"]["limit"]["memory_mb"]
    assert memory_of(ch) == 2000.0 and memory_of(pg) == 50.0
    (ch / "codecop.toml").write_text("[prove]\nquery_memory_mb = 80\n")
    assert memory_of(ch) == 80.0
