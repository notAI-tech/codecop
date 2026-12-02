"""PostgreSQL sandbox builds: each test is one case the builder must handle, on a minimal invented case.

- an enum column's loop parameter and fixture took `status_1` (the column's name and an index): the whole `job`
  table was refused ("invalid input value for enum job_status_enum")
- endTime and startTime drawn independently, up to 60 days apart: `(EXTRACT(EPOCH FROM ("endTime" - "startTime"))
  * 1000)::INTEGER` overflowed ("integer out of range") and the baseline failed
- the advisor proposed an index on `total_spend`, the alias of SUM(spend) a statement orders by: "column does not exist"

Tests marked `sandbox` run on a real PostgreSQL container and are skipped without a runtime."""

import pytest

from codecop import datagen_postgres
from codecop.engines.base import find_runtime


# ---- enum labels ----------------------------------------------------------------------------------------------


# ---- interval ends after their starts, integer ranges ---------------------------------------------------------

SPEND_COLS = [{"name": "startTime", "kind": "timestamp", "distribution": "uniform", "days_back": 60},
              {"name": "endTime", "kind": "timestamp", "distribution": "uniform", "days_back": 60},
              {"name": "completionStartTime", "kind": "timestamp", "days_back": 60}]


def test_an_interval_end_is_generated_after_its_start():
    notes: list[str] = []
    cols = datagen_postgres.paired_times([dict(c) for c in SPEND_COLS], notes)
    start, end, other = cols
    assert end["_time_seed"] == start["_time_seed"] and end["_after_s"] == datagen_postgres.INTERVAL_AFTER_S
    assert "_time_seed" not in other and any("endTime after startTime" in n for n in notes)
    by = {c["name"]: c for c in datagen_postgres.paired_times([{"name": "started_at", "kind": "timestamp"},
                                                               {"name": "finished_at", "kind": "timestamp"}], [])}
    assert by["finished_at"].get("_after_s")


# ---- advisor keys only on columns -----------------------------------------------------------------------------


# ---- on a real server ---------------------------------------------------------------------------------------------

def _runtime_or_skip():
    if find_runtime() is None:
        pytest.skip("no container runtime")


