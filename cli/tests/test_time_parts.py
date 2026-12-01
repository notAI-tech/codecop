"""Parts that hold time ranges, the parts and marks a run selects as graded measures, the fit's part lever, the load's
memory bound for wide rows, and scales that can not grow.

Each part of a real MergeTree partition holds one range of time (written over time, merged with its neighbours), so a
query with a time window selects the one or two parts that meet it. Generated parts used to hold rows of every time of
their partition: a six-hour window selected all eleven parts of the newest partition where a real table selects one or two.
"""

from __future__ import annotations

import math

import pytest

from codecop import bench, datagen, fidelity, parts
from codecop.engines import find_runtime
from codecop.engines.base import Measurement, SandboxError


# ---- the shape of the parts -------------------------------------------------------------

def test_the_time_column_is_the_partition_keys_else_the_sorting_keys_that_queries_filter():
    types = {"tenant_id": "String", "started_at": "DateTime64(6, 'UTC')", "ingested_at": "DateTime", "day": "Date", "n": "UInt64",
             "maybe": "Nullable(DateTime)"}
    assert parts.time_column("toYYYYMM(started_at)", "region, tenant_id, started_at", types) == ("started_at", "partition key")
    assert parts.time_column("tuple()", "tenant_id, toStartOfHour(ingested_at)", types, {"ingested_at"}) == ("ingested_at", "sorting key")
    assert parts.time_column("", "tenant_id, ingested_at", types, {"tenant_id"}) is None, "a sorting-key time no query filters on: no"
    assert parts.time_column("n % 4", "tenant_id", types, {"started_at"}) is None, "a time only the queries filter on decides no part"
    assert parts.time_column("toYYYYMM(maybe)", "n", types) == ("maybe", "partition key")
    assert parts.is_time("Nullable(DateTime64(3))") and parts.is_time("Date32") and not parts.is_time("String")


def test_parts_are_geometric_oldest_largest_and_their_boundaries_contiguous():
    s = parts.shares(4, 0.5)
    assert s == pytest.approx([8 / 15, 4 / 15, 2 / 15, 1 / 15]) and math.isclose(sum(s), 1.0)
    assert parts.shares(3, 1.0) == pytest.approx([1 / 3] * 3), "ratio 1: even parts"
    assert parts.shares(1, 0.5) == [1.0]
    b = parts.boundaries(0, 1500, 4, 0.5)
    assert b == [800, 1200, 1400], "oldest part covers 8/15 of the time, the newest 1/15"
    assert parts.boundaries(10, 10, 5, 0.5) == [], "one instant: one part"
    assert parts.boundaries(0, 3, 6, 1.0) == [1, 2], "boundaries that fall together are merged: fewer parts than asked"
    assert parts.clamp_ratio(7) == 1.0 and parts.clamp_ratio(0) == parts.MIN_RATIO and parts.clamp_ratio("x") == parts.DEFAULT_RATIO
    assert parts.step(0.25, too_many=True) == pytest.approx(0.5) and parts.step(0.5, too_many=False) == pytest.approx(0.25)
    assert parts.step(1.0, too_many=True) == 1.0, "already even: nothing to move"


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


def test_parts_and_marks_selected_are_graded_when_the_average_describes_the_typical_run():
    eleven = {"ok": True, "read_rows": 5156, "read_bytes": 432_070_673, "result_rows": 0, "selected_parts": 11, "selected_marks": 33}
    fid = fidelity.check(eleven, ALIKE)
    assert fid["selected"]["graded"] is True and "not_graded" not in fid["selected"]
    assert fid["ratios"]["selected_parts"] == pytest.approx(12 / 2.8, abs=1e-3), "small counts with one added to each"
    assert fid["ratios"]["selected_marks"] == pytest.approx(33 / 2.9, abs=1e-3)
    assert fid["grade"] == "off", "rows read x2.5 is near; eleven parts against 1.8 is off"
    two = {**eleven, "read_rows": 2100, "read_bytes": 400_000_000, "selected_parts": 2, "selected_marks": 3}
    assert fidelity.check(two, ALIKE)["grade"] == "close"
    # the heavy runs' average is reported beside the typical run, not graded
    q2 = fidelity.check({"ok": True, "read_rows": 16, "read_bytes": 982, "result_rows": 0, "selected_parts": 47, "selected_marks": 127}, APART)
    assert q2["selected"]["graded"] is False and "x13750 the rows of its median run" in q2["selected"]["not_graded"]
    assert "selected_parts" not in q2["ratios"] and q2["grade"] == "close"
    # a median of zero rows read: the mean is infinitely far, not graded either
    nothing = {**APART, "spread": {**APART["spread"], "rows_read": [0, 0, 7_300_000]}}
    assert fidelity.check({"ok": True, "read_rows": 0, "read_bytes": 0, "result_rows": 0, "selected_parts": 0, "selected_marks": 0},
                          nothing)["selected"]["not_graded"].startswith("production's mean run reads far more than")
    # a target of zero parts is no ratio: it is a zero target, as the reads are
    zero = fidelity.check({**two, "selected_parts": 3}, {**ALIKE, "selected_parts_per_run": 0.0, "selected_marks_per_run": 0.0})
    assert zero["ratios"]["selected_parts"] is None and zero["zero_targets"]["selected_parts"] == {"production": 0, "sandbox": 3}
    # a pull without the statement (or a heavy run, whose target is a percentile): nothing about parts
    assert "selected" not in fidelity.check(two, {k: v for k, v in ALIKE.items() if not k.startswith("selected")})
    assert "selected_parts" not in fidelity.check(eleven, {**ALIKE, "selected_parts_per_run": None})["ratios"]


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


class PartsBySandbox:
    """A sandbox whose typical run reads like production and selects more parts the more skewed the parts are."""
    realism = datagen.REALISM

    def __init__(self, profile):
        self.profile, self.reloads = profile, []

    def measure(self, sql, params, runs):
        ratio = self.profile["tables"][0]["part_shape"]["ratio"]
        return Measurement(ok=True, read_rows=2063, read_bytes=358_000_000, result_rows=0, selected_parts=1 + round(10 * (1 - ratio)),
                           selected_marks=3)


def test_the_fit_pulls_the_part_lever_in_rounds_of_its_own():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [], "part_shape": {"ratio": 0.25, "basis": "default"},
                        "fixtures": [{"id": "Q-001", "share": 0.1, "min_rows": 10, "values": [{"column": "tenant", "value": "a"}]}]}]}
    cands = [{"finding": "Q-001", "tables": ["calls"], "params": {"t": "a"}, "baseline_sql": "SELECT 1"}]
    sb = PartsBySandbox(prof)

    def reload(changed, names):
        sb.profile = changed
        sb.reloads.append(sorted(names))

    done, history = bench.fit_to_production(sb, {"candidates": cands}, prof, {"Q-001": ALIKE}, reload, lambda m: None, 3)
    assert [h["lever"] for h in history] and all(h["lever"] == "parts" for h in history), "the fixtures had nothing to change"
    assert history[0]["changes"][0]["what"] == "part size ratio" and history[0]["kept"]
    assert done["tables"][0]["part_shape"]["ratio"] > 0.25 and done["tables"][0]["part_shape"]["basis"] == "fitted"
    assert sb.reloads[0] == ["calls"]


# ---- the load: memory bound for wide rows, scales that can not grow -------------------------------

def test_wide_rows_are_inserted_in_blocks_of_bytes():
    assert datagen.block_settings(120) == {}, "narrow rows: the server's defaults"
    wide = datagen.block_settings(7361)
    assert wide["min_insert_block_size_bytes"] == datagen.INSERT_BLOCK_BYTES and wide["min_insert_block_size_rows"] == 0, \
        "bytes only: a row count from an upper estimate of the width made blocks far smaller than the budget"
    assert wide["max_block_size"] == 32_000_000 // 7361
    small = datagen.block_settings(7361, 16_000_000)
    assert small["min_insert_block_size_bytes"] == 16_000_000 and small["max_block_size"] == 16_000_000 // 7361, "the setting bounds both"
    assert datagen.block_settings(10_000_000)["max_block_size"] == 16


class DiskBound:
    """A sandbox whose free disk holds about 300,000 rows of a 30 kB table, with the previous scale's 220,000 still loaded."""
    engine, copy_kinds, realism = "clickhouse", ("ordering_key",), datagen.REALISM

    def __init__(self, free):
        self.free = free

    def free_bytes(self):
        return self.free

    def table_stats(self, table):
        return {"bytes_on_disk": 220_000 * 30_000 if table == "wide" else 0}


def test_a_scale_that_can_not_grow_is_skipped_and_the_previous_tables_disk_counts_as_free():
    rank = {"table_definitions": [{"name": "wide"}, {"name": "tiny"}], "candidates": []}
    prof = {"tables": [{"name": "wide", "rows": 30_000_000, "columns": [{"name": "p", "kind": "text", "mean_bytes": 30_000}]},
                       {"name": "tiny", "rows": 6, "columns": []}]}
    previous = {"wide": 220_000, "tiny": 6}
    # free disk with the old table still on it: 5 GB; with it dropped: 11.6 GB
    most, planned = bench.scale_growth(DiskBound(5_000_000_000), rank, prof, 2_000_000, 1.0, previous, {"wide": 30_000})
    assert planned["tiny"] == 6 and most < 2.0, (most, planned)
    assert planned["wide"] > 0.4 * 11_600_000_000 / 30_000 * 0.99, "the old table's disk is counted as free"
    roomy, planned = bench.scale_growth(DiskBound(200_000_000_000), rank, prof, 2_000_000, 1.0, previous, {"wide": 30_000})
    assert planned["wide"] == 2_000_000 and roomy > 9


# ---- on a real local ClickHouse ---------------------------------------------------------

def runtime_or_skip() -> str:
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


@pytest.mark.sandbox
def test_a_time_window_selects_fewer_parts_than_a_partition_holds_when_parts_hold_time_ranges():
    runtime_or_skip()
    from codecop.engines.clickhouse import ClickHouseSandbox
    definition = {"name": "calls", "source": "real catalog", "create_sql": (
        "CREATE TABLE calls (tenant_id String, started_at DateTime64(6, 'UTC'), source_id UInt64, payload String, ingested_at DateTime) "
        "ENGINE = ReplacingMergeTree(ingested_at) PARTITION BY toYYYYMM(started_at) ORDER BY (tenant_id, started_at, source_id) "
        "SETTINGS index_granularity = 1024")}
    table = {"name": "calls", "rows": 60_000, "columns": [
        {"name": "tenant_id", "kind": "key", "distinct": 30}, {"name": "started_at", "kind": "timestamp", "days_back": 75},
        {"name": "source_id", "kind": "unique"}, {"name": "ingested_at", "kind": "timestamp", "days_back": 75},
        {"name": "payload", "kind": "text", "content": "json", "mean_bytes": 900}], "fixtures": []}
    window = ("SELECT count() FROM calls FINAL WHERE tenant_id = {t:String} AND started_at >= now() - INTERVAL 6 HOUR "
              "AND started_at < now() - INTERVAL 3 HOUR")
    rank = {"engine": "clickhouse", "table_definitions": [definition], "candidates": [
        {"finding": "Q-001", "tables": ["calls"], "variants": [], "baseline_sql": window, "params": {"t": "tenant_id_3"}}]}
    real = {"calls": {"rows": 600_000, "parts": 9, "partitions": 3, "layout": {"unit": "month", "parts": [6.0, 2.0, 1.0], "older": None,
                                                                              "rows_per_mark": 1000.0, "partitions": 3}}}
    with ClickHouseSandbox("25.8") as sb:
        sb.realism = datagen.REALISM
        loaded = bench.load_tables(sb, rank, {"tables": [table]}, 60_000, 1.0, lambda m: None, real_tables=real)[0]
        assert loaded["ok"], loaded
        lay = loaded["part_layout"]
        assert lay["parts_hold"] == "time ranges" and lay["time_column"] == "started_at" and lay["time_column_basis"] == "partition key"
        assert lay["part_size_ratio"] == parts.DEFAULT_RATIO and lay["part_size_basis"] == "default" and lay["newest_parts"] == 6
        shares = lay["newest_part_shares"]
        assert len(shares) == 6 and shares[0] > shares[-1] and shares[0] > 0.3, f"one large merged part, small recent ones: {shares}"
        block = {r["name"]: int(r["b"]) for r in sb.rows("SELECT name, min_block_number AS b FROM system.parts WHERE table = 'calls' AND active")}
        ranges = sorted(sb.rows("SELECT _part AS part, min(started_at) AS lo, max(started_at) AS hi, count() AS n, any(_partition_id) AS p "
                                "FROM calls GROUP BY part"), key=lambda r: (r["p"], block[r["part"]]))
        by_partition: dict[str, list] = {}
        for r in ranges:
            by_partition.setdefault(r["p"], []).append(r)
        assert sorted(len(v) for v in by_partition.values()) == [1, 2, 6], "the real count by age: 6, 2, 1"
        newest = by_partition[max(by_partition)]
        # contiguous ranges, oldest first: each part starts no earlier than the one before ends, except for the newer
        # versions of the previous part's rows that it carries (a deduplicating table)
        own = sb.rows("SELECT _part AS part, quantileExact(0.02)(started_at) AS lo, max(started_at) AS hi FROM calls GROUP BY part")
        lo = {r["part"]: r["lo"] for r in own}
        for a, b in zip(newest, newest[1:]):
            assert a["hi"] <= lo[b["part"]] or b["lo"] <= a["hi"], (a, b)
            assert a["hi"] <= b["hi"], "each newer part ends later"
        n = sb.rows("SELECT (SELECT count() FROM calls) AS every, (SELECT count() FROM calls FINAL) AS final")[0]
        assert int(n["final"]) == 60_000 and int(n["every"]) > 60_000, "newer versions of some rows sit in the next part"
        # what the window selects
        sb.freeze_clock()
        m = sb.measure(window, {"t": "tenant_id_3"}, 1)
        assert m.ok and 1 <= m.selected_parts < 6, f"a time window selects fewer parts than the newest partition's 6: {m.selected_parts}"
        timed = m.selected_parts
        # the same table loaded as before (every part holds every time of its partition): every part of the partition
        sb.time_plan.clear()
        sb.realism = datagen.REALISM
        sb.create_table(definition)
        types = sb.column_types("calls")
        sb.plan_parts(definition, None, None, layout=real["calls"]["layout"])
        sb.load("calls", sb.insert_statements("calls", 60_000, table["columns"], types))
        flat = sb.measure(window, {"t": "tenant_id_3"}, 1)
        assert flat.ok and flat.selected_parts >= 5 > timed, (flat.selected_parts, timed)


@pytest.mark.sandbox
def test_a_generating_insert_of_wide_rows_holds_about_its_block_bytes_not_the_servers_256_mib():
    """A scale-1 load of a wide table (over a hundred columns, rows of several kB) can fail on the server's memory limit:
    each generating INSERT holds GBs (the SELECT alone a few MB; max_block_size and max_threads change nothing), because the
    INSERT squashes blocks to 256 MiB / a million rows before it writes a part. Bounded by bytes it holds a few hundred MB."""
    runtime_or_skip()
    import re
    import time
    import uuid
    from codecop.engines.clickhouse import ClickHouseSandbox
    cols = [{"name": "ts", "kind": "timestamp", "days_back": 390}] + [
        {"name": f"c{i}", "kind": "text", "content": "json", "mean_bytes": 150} for i in range(60)]
    ddl = ", ".join(["ts DateTime"] + [f"c{i} String" for i in range(60)])
    definition = {"name": "wide", "create_sql": f"CREATE TABLE wide ({ddl}) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY ts"}
    with ClickHouseSandbox("25.8") as sb:
        sb.create_table(definition)
        types = sb.column_types("wide")
        stmt = datagen.insert_statements("wide", 60_000, cols, types, batches=1, realism=datagen.REALISM)[0]
        assert "min_insert_block_size_bytes = 64000000" in stmt
        unbounded = re.sub(r", min_insert_block_size_rows = \d+, min_insert_block_size_bytes = \d+$", "", stmt)

        def held(sql: str) -> int:
            qid = f"w-{uuid.uuid4().hex[:8]}"
            sb.execute("TRUNCATE TABLE wide")
            sb.execute(sql, settings={"query_id": qid})
            for _ in range(20):         # the log is written a moment after the query ends
                sb.execute("SYSTEM FLUSH LOGS")
                found = sb.rows("SELECT memory_usage FROM system.query_log WHERE query_id = {q:String} AND type = 'QueryFinish'", {"q": qid})
                if found:
                    return int(found[0]["memory_usage"])
                time.sleep(0.5)
            raise AssertionError("the insert never reached system.query_log")

        bounded, server_default = held(stmt), held(unbounded)
        assert bounded < 700_000_000, bounded
        assert server_default > 1.5 * bounded, (server_default, bounded)
