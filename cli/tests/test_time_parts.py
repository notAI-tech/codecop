"""Parts that hold time ranges, the parts and marks a run selects as graded measures, the fit's part lever, the load's
memory bound for wide rows, and scales that can not grow.

Each part of a real MergeTree partition holds one range of time (written over time, merged with its neighbours), so a
query with a time window selects the one or two parts that meet it. Generated parts used to hold rows of every time of
their partition: a six-hour window selected all eleven parts of the newest partition where a real table selects one or two.
"""

from __future__ import annotations


import pytest

from codecop import bench, fidelity
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError


# ---- the shape of the parts -------------------------------------------------------------


# ---- parts and marks selected, graded -------------------------------------------------

# a query whose median run reads about the mean, so the average parts and marks per run are the typical run's
ALIKE = {"rows_read_per_run": 2500.0, "bytes_read_per_run": 400_000_000.0, "rows_returned_per_run": 50.0, "read_bytes": 2e13, "executions": 40_000,
         "spread": {"rows_read": [2000, 4800, 6400], "bytes_read": [350_000_000, 1_000_000_000, 1_300_000_000], "rows_returned": [0, 0, 2200],
                    "method": "exact", "shapes": 1, "of_executions": 1.0},
         "no_result_share": 0.95, "no_read_share": 0.0, "selected_parts_per_run": 1.8, "selected_marks_per_run": 2.9}
# a query whose median run reads 16 rows and mean 220,000: the average marks are the heavy runs'
APART = {**ALIKE, "rows_read_per_run": 220_000.0, "spread": {**ALIKE["spread"], "rows_read": [16, 16, 8_400_000],
                                                             "bytes_read": [1200, 1300, 5_000_000_000], "rows_returned": [0, 0, 15_600]},
         "selected_parts_per_run": 42.5, "selected_marks_per_run": 3980.0}


def test_the_fit_moves_the_part_shape_and_a_round_that_makes_a_grade_worse_is_undone():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [], "part_shape": {"ratio": 0.25, "basis": "default"},
                        "fixtures": [{"id": "Q-001", "share": 0.1, "min_rows": 10, "values": [{"column": "tenant", "value": "a"}]}]},
                       {"name": "small", "rows": 6, "columns": []}]}
    cands = [{"finding": "Q-001", "tables": ["calls", "small"], "params": {"t": "a"}, "baseline_sql": "SELECT 1"}]
    many = {"Q-001": {"ok": True, "read_rows": 2100, "read_bytes": 400_000_000, "result_rows": 0, "selected_parts": 11, "selected_marks": 30}}
    out, changes = fidelity.corrections(cands, many, {"Q-001": ALIKE}, prof)
    assert [c["what"] for c in changes] == ["part size ratio"] and changes[0]["table"] == "calls"
    assert out["tables"][0]["part_shape"] == {"ratio": 0.5, "basis": "fitted"}, "too many parts: more even"
    few = {"Q-001": {**many["Q-001"], "selected_parts": 1, "selected_marks": 1}}
    prof["tables"][0]["part_shape"]["ratio"] = 0.5
    prof_few = {**prof, "tables": [dict(prof["tables"][0]), prof["tables"][1]]}
    prof_few["tables"][0]["part_shape"] = {"ratio": 0.5, "basis": "default"}
    assert fidelity.part_corrections(cands, {"Q-001": {**few["Q-001"], "selected_parts": 0}}, {"Q-001": {**ALIKE, "selected_parts_per_run": 9}},
                                     prof_few)[0]["to"] == 0.25, "too few: more skew"
    assert fidelity.part_corrections(cands, many, {"Q-001": APART}, prof) == [], "not graded: no lever pulled"
    # the judge: a grade that gets worse undoes the round, whatever else improved
    near, off, close = ({"grade": g, "ratios": {"rows_read": r}} for g, r in (("near", 2.5), ("off", 4.0), ("close", 1.2)))
    assert bench.judge({"Q-001": near, "Q-002": near}, {"Q-001": close, "Q-002": off}) == (False, "grade worse for Q-002")
    assert bench.judge({"Q-001": near}, {"Q-001": close})[0] is True
    # the same grades: kept when the ratios together are nearer production; an infinite ratio does not hide the rest
    far = {"grade": "off", "ratios": {"rows_read": float("inf"), "bytes_read": 4.0}}
    nearer = {"grade": "off", "ratios": {"rows_read": float("inf"), "bytes_read": 3.2}}
    assert bench.judge({"Q": far}, {"Q": nearer})[0] is True and bench.judge({"Q": nearer}, {"Q": far})[0] is False


# ---- the load: memory bound for wide rows, scales that can not grow -------------------------------


# ---- on a real local ClickHouse ---------------------------------------------------------

def runtime_or_skip() -> str:
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


