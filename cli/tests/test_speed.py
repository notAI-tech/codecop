"""Bench speed: filler for the columns no statement reads, where the time went, the sandbox's caps.

The sandbox test starts a real ClickHouse container and is skipped when no container runtime is running.
"""

import re

import pytest

from codecop import bench, cli, datagen, writecost
from codecop.engines import base
from codecop.engines.clickhouse import ClickHouseSandbox, find_runtime

COLS = [{"name": "tenant", "kind": "key", "distinct": 50},
        {"name": "body", "kind": "text", "content": "json", "typical_bytes": 2000, "large_bytes": 20000},
        {"name": "note", "kind": "text", "content": "text", "typical_bytes": 600},
        {"name": "status", "kind": "categorical", "values": [{"value": "ok", "weight": 3}, {"value": "bad", "weight": 1}]},
        {"name": "label", "kind": "text", "content": "text", "typical_bytes": 900}]
TYPES = {"tenant": "String", "body": "String", "note": "String", "status": "String", "label": "String"}


def _items(sql: str) -> dict[str, str]:
    """column -> its expression in a generated INSERT (the SELECT list's `<expr> AS `col``)."""
    body = sql.split(" SELECT ", 1)[1].rsplit(" FROM numbers(", 1)[0]
    out, depth, start = {}, 0, 0
    for i, ch in enumerate(body):
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            item = body[start:i].strip()
            m = re.search(r" AS `?(\w+)`?$", item)
            out[m.group(1)] = item
            start = i + 1
    item = body[start:].strip()
    out[re.search(r" AS `?(\w+)`?$", item).group(1)] = item
    return out


def test_filler_keeps_every_other_column_and_the_length_draw():
    plain = datagen.insert_statements("t", 1000, COLS, TYPES)[0]
    filled = datagen.insert_statements("t", 1000, COLS, TYPES, filler={"body", "note"})[0]
    a, b = _items(plain), _items(filled)
    for col in ("tenant", "status", "label"):
        assert a[col] == b[col], f"{col}: the seeds after a filled column are the ones it had"
    for col in ("body", "note"):
        assert "repeat('x'" in b[col] and "codecop_frag[" not in b[col]
    # the same log-normal length draw (same seeds) decides the filler's length
    draw = re.findall(r"cityHash64\(number, (\d+)\) % 1000000007", a["body"])[:2]
    assert draw and draw == re.findall(r"cityHash64\(number, (\d+)\) % 1000000007", b["body"])[:2]
    assert "600.0" in b["note"], "a fixed size stays fixed"
    assert "codecop_frag" in plain and "codecop_frag" in filled, "label still reads the vocabulary"
    only = datagen.insert_statements("t", 1000, COLS, TYPES, filler={"body", "note", "label"})[0]
    assert "arrayStringConcat" not in only, "no text is joined: each filled value adds up the lengths of the phrases it would pick"
    assert "codecop_frag_len[" in _items(only)["label"]


def test_read_columns_keeps_what_statements_keys_fixtures_and_relations_name():
    class SB:
        database = "default"

        def rows(self, sql, params=None):
            if "system.tables" in sql:
                return [{"sorting_key": "tenant", "partition_key": "", "primary_key": "tenant", "sampling_key": "",
                         "engine_full": "ReplacingMergeTree(ver) ORDER BY tenant", "create_table_query": "CREATE TABLE t (...) ENGINE = X"}]
            if "system.columns" in sql:
                return [{"name": "size", "default_expression": "length(label)"}, {"name": "body", "default_expression": ""}]
            return []

    cand = [{"finding": "Q-1", "baseline_sql": "SELECT tenant, count() FROM t WHERE status = 'ok' GROUP BY tenant",
             "title": "the note column is wide", "variants": [{"sql": "SELECT tenant FROM t PREWHERE size > 3"}]}]
    reader = bench.ReadColumns(bench.statement_texts(cand), min_bytes=256)
    assert reader.unread(SB(), "t", COLS, [], []) == ["body", "note"], "a title's words keep nothing; MATERIALIZED size keeps label"
    fixtures = [{"values": [{"column": "note", "value": "x"}]}]
    assert reader.unread(SB(), "t", COLS, fixtures, []) == ["body"]
    rel = [{"table": "t", "column": "body", "parent": "p", "parent_column": "id"}]
    assert reader.unread(SB(), "t", COLS, [], rel) == ["note"]
    star = bench.ReadColumns(bench.statement_texts([{"baseline_sql": "SELECT * FROM t WHERE tenant = 1"}]))
    assert star.unread(SB(), "t", COLS, [], []) == [], "a statement that reads every column fills nothing"
    copy = bench.ReadColumns(bench.statement_texts([{"baseline_sql": "SELECT tenant FROM t",
                                                     "variants": [{"setup_sql": ["INSERT INTO t__codecop_variant SELECT * FROM t"]}]}]))
    assert copy.unread(SB(), "t", COLS, [], []) == ["body", "label", "note"], "a variant's copy of the table moves the filler with it"
    other = bench.ReadColumns(bench.statement_texts([{"baseline_sql": "SELECT * FROM other_table"}]))
    assert other.unread(SB(), "t", COLS, [], []) == ["body", "label", "note"]
    narrow = bench.ReadColumns([], min_bytes=1000)
    assert narrow.unread(SB(), "t", COLS, [], []) == ["body"], "a column narrower than fill_unread_min_bytes is made as it was"


def test_advisor_statements_leave_out_what_the_advisor_could_not_run():
    doc = {"runnable": [{"baseline_sql": "SELECT a FROM t"}], "tables": [{"statements": ["SELECT wide FROM t"]}],
           "table_suggestions": [{"engine_detail": "{\"rewrite_sql\": \"SELECT b FROM t\"}", "outcome": {"reason": "bench_not_run"}},
                                 {"engine_detail": "{\"rewrite_sql\": \"SELECT wide FROM t\"}", "outcome": {"reason": "claimed_not_measured"}}]}
    tokens = bench.ReadColumns(bench.statement_texts(bench.advisor_statements(doc))).tokens
    assert {"a", "b"} <= tokens and "wide" not in tokens


def test_direct_ranges_take_only_inserts_made_from_row_numbers():
    from codecop.engines.clickhouse import _direct_body
    plain = datagen.insert_statements("t", 1000, COLS, TYPES)[0]
    fill = plain[len("INSERT INTO `t` "):]
    body, tail = _direct_body(fill)
    assert body.startswith("WITH [") and body.endswith("FROM numbers(0, 250)") and tail.startswith(" SETTINGS max_block_size")
    assert _direct_body(fill.replace("numbers(0, 250)", "numbers(0, 250) JOIN x USING (number)")) is None
    assert _direct_body("(`a`) SELECT a FROM (SELECT joinGet('m', 'x', number) AS a FROM numbers(0, 10))") is None


def test_statement_kinds():
    k = base.statement_kind
    assert k("INSERT INTO `t` (a) WITH [1] AS f SELECT number FROM numbers(0, 10)") == "load.generate"
    assert k("INSERT INTO s SELECT * FROM t__codecop_rows WHERE _partition_id = '1'") == "load.copy"
    assert k("OPTIMIZE TABLE s PARTITION ID '1' FINAL") == "load.merge"
    assert k("ALTER TABLE t ATTACH PARTITION ID '1' FROM s") == "load.parts"
    assert k("ALTER TABLE t MATERIALIZE INDEX i") == "build" and k("CREATE INDEX i ON t (a);") == "build"
    assert k("SET work_mem = '4MB';\nEXPLAIN (ANALYZE) SELECT 1") == "measure"
    assert k("CHECKPOINT;\nVACUUM (ANALYZE) t;") == "load.vacuum"
    assert k("INSERT INTO t SELECT g FROM generate_series(1, 10) g;") == "load.generate"
    a = base.Activity()
    a.add("measure", 0.0, 2.0)
    a.add("measure", 1.0, 3.0)
    a.add("measure", 10.0, 11.0)
    assert a.record()["measure"] == {"s": 5.0, "n": 3, "wall_s": 4.0}, "side by side statements count once in wall_s"


def test_where_the_time_went_counts_calls_side_by_side_once():
    times = {"stages": {"discover": 30.0, "bench": 600.0, "follow_up": 300.0, "report": 6.0},
             "bench_passes": [{"stage": "bench", "by_phase": {"load": {"s": 500.0}, "measure": {"s": 80.0}}},
                              {"stage": "follow_up", "by_phase": {"load": {"s": 290.0}}}]}
    calls = [{"step": "rank", "at": "2026-11-30T10:00:00+00:00", "duration_s": 100},
             {"step": "rank", "at": "2026-11-30T10:00:50+00:00", "duration_s": 100},
             {"step": "profile", "at": "2026-11-30T10:10:00+00:00", "duration_s": 60}]
    rec, line = cli._where_time_went(times, calls, 1300.0)
    assert rec["agent"]["wall_s"] == 210.0 and rec["agent"]["sum_s"] == 260.0 and rec["agent"]["calls"] == 3
    assert rec["sandbox"]["wall_s"] == 900.0 and rec["sandbox"]["by_phase"]["load"] == 790.0
    assert rec["other_s"] == pytest.approx(1300 - 210 - 900 - 36)
    assert line.startswith("Where the time went (22 min): sandbox 15.0 min (load 13.2, measure 1.3)") and "agent 3.5 min" in line


def test_sandbox_caps_come_from_the_setting_or_the_environment(monkeypatch):
    for k in ("cpus", "memory", "blkio_weight", "write_bps"):
        monkeypatch.setitem(base.LIMITS, k, "")
    for e in ("CODECOP_SANDBOX_CPUS", "CODECOP_SANDBOX_MEMORY", "CODECOP_SANDBOX_BLKIO_WEIGHT", "CODECOP_SANDBOX_WRITE_BPS"):
        monkeypatch.delenv(e, raising=False)
    monkeypatch.setattr(base.os if hasattr(base, "os") else __import__("os"), "cpu_count", lambda: 20)
    assert base.limit_args() == ["--cpus", "10", "--blkio-weight", "100"], "by default half the cores and a low I/O weight"
    monkeypatch.setenv("CODECOP_SANDBOX_CPUS", "4")
    monkeypatch.setenv("CODECOP_SANDBOX_WRITE_BPS", "/dev/sdb:60mb")
    assert base.limit_args() == ["--cpus", "4", "--blkio-weight", "100", "--device-write-bps", "/dev/sdb:60mb"]
    base.set_limits(2, "8g", "none")
    assert base.limit_args() == ["--cpus", "2", "--memory", "8g", "--device-write-bps", "/dev/sdb:60mb"]


def test_a_runtime_that_refuses_an_io_cap_starts_the_sandbox_without_it(monkeypatch):
    import subprocess
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        ok = "--blkio-weight" not in cmd
        return subprocess.CompletedProcess(cmd, 0 if ok else 125, "", "" if ok else "Your kernel does not support Block I/O weight")
    monkeypatch.setattr(base.subprocess, "run", fake)
    said = []
    proc = base.start_container(["docker", "run", "-d", "--name", "x", "--cpus", "4", "--blkio-weight", "100", "img"], said.append)
    assert proc.returncode == 0 and calls[-1] == ["docker", "run", "-d", "--name", "x", "--cpus", "4", "img"] and said


def test_insert_side_reads_the_full_content_sample():
    seen = []

    class SB:
        engine = "clickhouse"
        full_width = {"t": "t__codecop_full"}

        def table_stats(self, name):
            seen.append(name)
            return {"rows": 0}

        def execute(self, sql, params=None, settings=None):
            return ""

    assert writecost.measure(SB(), "t", ["ALTER TABLE t ADD INDEX i a TYPE minmax"], {}) == {"measured": False, "reason": "table_empty"}
    assert seen == ["t__codecop_full"]


def _runtime_ok() -> bool:
    try:
        find_runtime()
        return True
    except Exception:       # noqa: BLE001
        return False


@pytest.mark.skipif(not _runtime_ok(), reason="no container runtime")
def test_filled_rows_read_the_same_rows_and_bytes_on_a_real_sandbox():
    """Two loads of one table, one with its unread wide columns filled: a statement that reads the other columns reads
    the same rows, granules and about the same bytes, and returns the same rows; the filled table is far smaller on disk."""
    cols = [{"name": "tenant", "kind": "key", "distinct": 20}, {"name": "ts", "kind": "timestamp", "days": 30},
            {"name": "small", "kind": "text", "content": "text", "typical_bytes": 300},
            {"name": "wide", "kind": "text", "content": "json", "typical_bytes": 6000, "large_bytes": 40000}]
    with ClickHouseSandbox("26.6") as sb:
        sb.realism = ("sizes", "content")       # sized, shaped text: what filler replaces (without it text is random)
        got = {}
        for tag, fill in (("full", None), ("filled", {"wide"})):
            t = f"t_{tag}"
            sb.create_table({"name": t, "create_sql": f"CREATE TABLE {t} (tenant String, ts DateTime, small String, wide String) "
                                                      "ENGINE = MergeTree ORDER BY (tenant, ts) SETTINGS index_granularity_bytes = 1000000"})
            types = sb.column_types(t)
            for stmt in sb.insert_statements(t, 20_000, cols, types, filler=fill):
                sb.execute(stmt)
            sb.execute(f"OPTIMIZE TABLE {t} FINAL")
            m = sb.measure(f"SELECT tenant, count(), sum(length(small)) FROM {t} WHERE tenant = 'tenant_3' GROUP BY tenant", None, runs=1)
            stats = sb.table_stats(t)
            marks = int(sb._http(f"SELECT sum(marks) FROM system.parts WHERE table = '{t}' AND active").strip())
            widths = sb._http(f"SELECT sum(length(wide)), max(length(wide)) FROM {t}").strip()
            got[tag] = (m, stats, marks, sb.result_hash(f"SELECT tenant, small FROM {t} WHERE tenant = 'tenant_3' ORDER BY small"),  # ts follows now()
                        widths, sb._http(f"SELECT groupArray(length(wide)) FROM (SELECT wide FROM {t} ORDER BY tenant, small)").strip())
        (mf, sf, kf, hf, wf, lf), (mx, sx, kx, hx, wx, lx) = got["full"], got["filled"]
        assert hf == hx, "the columns the statement reads hold the same values"
        assert wf == wx and lf == lx, "every filled value is exactly as long as the text it stands for"
        assert kf == kx, f"the granules are cut where they were: {kf} vs {kx}"
        assert (mf.read_rows, mf.read_bytes, mf.selected_marks) == (mx.read_rows, mx.read_bytes, mx.selected_marks)
        assert sx["bytes_on_disk"] < sf["bytes_on_disk"] / 2, "filler compresses to nothing"


@pytest.mark.skipif(not _runtime_ok(), reason="no container runtime")
def test_direct_ranges_build_the_parts_the_copy_builds_on_a_real_sandbox():
    """Parts cut by time, built by copying ranges out of a table of generated rows (copy) or by generating each range
    from its row numbers (direct): the same rows, the same parts per partition, each part one range of time."""
    definition = {"name": "calls", "source": "real catalog", "create_sql": (
        "CREATE TABLE calls (tenant_id String, started_at DateTime64(6, 'UTC'), source_id UInt64, payload String, ingested_at DateTime) "
        "ENGINE = ReplacingMergeTree(ingested_at) PARTITION BY toYYYYMM(started_at) ORDER BY (tenant_id, started_at, source_id) "
        "SETTINGS index_granularity = 1024")}
    table = {"name": "calls", "rows": 60_000, "columns": [
        {"name": "tenant_id", "kind": "key", "distinct": 30}, {"name": "started_at", "kind": "timestamp", "days_back": 75},
        {"name": "source_id", "kind": "unique"}, {"name": "ingested_at", "kind": "timestamp", "days_back": 75},
        {"name": "payload", "kind": "text", "content": "json", "mean_bytes": 900}], "fixtures": []}
    rank = {"engine": "clickhouse", "table_definitions": [definition], "candidates": [
        {"finding": "Q-001", "tables": ["calls"], "variants": [], "params": {},
         "baseline_sql": "SELECT count() FROM calls WHERE started_at > now() - INTERVAL 1 DAY"}]}
    real = {"calls": {"rows": 600_000, "parts": 9, "partitions": 3, "layout": {"unit": "month", "parts": [6.0, 2.0, 1.0], "older": None,
                                                                              "rows_per_mark": 1000.0, "partitions": 3}}}
    got = {}
    with ClickHouseSandbox("26.6") as sb:
        sb.realism = datagen.REALISM
        for path in ("copy", "direct"):
            sb.ranged_load = path
            loaded = bench.load_tables(sb, rank, {"tables": [table]}, 60_000, 1.0, lambda m: None, real_tables=real)[0]
            assert loaded["ok"], loaded
            assert sb.time_plan["calls"]["built"].get("path", "copy") == path
            layout = sorted((r["p"], int(r["n"])) for r in sb.rows("SELECT partition_id AS p, count() AS n FROM system.parts "
                                                                    "WHERE table = 'calls' AND active GROUP BY p"))
            same = sb.rows("SELECT count() AS n, sum(cityHash64(tenant_id, source_id, length(payload))) AS h FROM calls FINAL")[0]
            every = int(sb._http("SELECT count() FROM calls").strip())
            got[path] = (layout, same, every)
            # parts attached oldest range first: block numbers follow time within each partition
            block = {r["name"]: int(r["b"]) for r in sb.rows("SELECT name, min_block_number AS b FROM system.parts WHERE table = 'calls' AND active")}
            spans = sb.rows("SELECT _part AS part, any(_partition_id) AS p, quantileExact(0.5)(started_at) AS mid FROM calls GROUP BY part")
            for p in {s["p"] for s in spans}:
                mids = [s["mid"] for s in sorted((s for s in spans if s["p"] == p), key=lambda s: block[s["part"]])]
                assert mids == sorted(mids), (path, p, mids)
    (lc, sc, ec), (ld, sd, ed) = got["copy"], got["direct"]
    assert len(lc) == 3 and [n for _, n in lc] == [n for _, n in ld], f"parts per partition: {lc} vs {ld}"
    assert int(sc["n"]) == int(sd["n"]) == 60_000
    assert sc["h"] == sd["h"], "the same rows (the same numbers make the same values)"
    assert ed > 60_000 and abs(ed - ec) <= 0.02 * ec, "newer versions of about the same share of rows"


def test_tables_kept_after_their_group_are_dropped_only_when_a_load_needs_their_disk():
    dropped = []

    class SB:
        engine = "clickhouse"
        loaded = {"a": ("k", {}), "b": ("k", {})}
        releasable = {"a", "b"}

        def release(self, names):
            dropped.extend(names)

    sb = SB()
    bench.drop_released(sb, ["a"])
    assert dropped == ["a"] and sb.releasable == {"b"} and set(sb.loaded) == {"b"}, "a later run loads a dropped table again"
    bench.drop_released(sb, [])
    assert dropped == ["a"]
