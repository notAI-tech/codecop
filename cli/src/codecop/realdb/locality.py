"""ClickHouse locality: what a skip index, a projection or a re-key would read on production, counted by the server from
aggregates over the table's own granules. Nothing is built on production.

Why: a skip index, a projection and a re-key are only as good as where values sit inside production's parts. The sandbox
does not know that (its generator places a column's values without regard to the tenant or the time), so its read of a
skip index on such a column is not evidence either way. Here the server is asked, per granule of a few recent parts:
which granules the present key selects for a value, which of those hold the value (what an index keeps), how many
distinct values each holds (what a set(N) index can keep), and, for a new sort order, how many rows the new key prefix
matches per part (what it would read).

Four statements, one per candidate (`ch.locality.skip_eq`, `.skip_eq_ranked`, `.skip_range`, `.key_order`), plus two
catalog reads (`ch.locality.parts`: the table's active parts, to choose parts inside a row budget; `ch.locality.cost`: the
server's own CPU, memory and rows for each statement sent, from its query log). All are single read-only SELECTs.

What leaves the server: counters per probe (granules, rows), the shares and ranks of the most frequent values, and
quantiles of distinct values per granule. Values are hashed and compared inside the server (cityHash64); the probes are
drawn from the table's own rows inside the statement (no literal is sent) and no value or hash is returned. Identifiers
come from the catalog only, each checked against a plain-identifier pattern and backquoted; everything else is a typed
parameter or a part name system.parts returned. Part names stay on this machine.

Cost control: a statement is planned only for a candidate the advisor proposed whose statement shape can be counted
(equality, IN, a range on a number, date, time or decimal; a new key prefix), most valuable first (the measured load of
the statements it serves x the table's rows); a candidate on a table under `locality_min_table_rows` is nothing to gain
without a statement, and candidates that need the identical count share one statement. A statement reads only named
parts whose rows sum to at most `locality_rows_per_statement`, at most `locality_parts_per_statement` of them (its memory
and time grow with the parts it opens), with max_rows_to_read set to what its passes over them can read (SCANS); the pull stops at `locality_max_statements` statements or when the CPU spent (wall time x threads, an
upper bound) reaches `locality_cpu_seconds_total`. Every request carries the pull's read-only flag and per-statement
limits (2 threads, a memory cap, a time limit); a refusal or a missing privilege is "not judged" with the reason, never a
failure of the pull.

Versions: 25.8 and later number a part's granules themselves (`_part_granule_offset`): exact for any row width. Before,
the granule is `_part_offset / rows per mark`: exact when the table's rows per mark is its index granularity (narrow rows),
an estimate (labelled) otherwise.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone

from . import PULL_DEFAULTS, DbError, Limits, Refused, Statement

SCHEMA_VERSION = 1
FILE = "db_locality.json"
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
TIME_TYPE = re.compile(r"^(?:Nullable\()?(?:LowCardinality\()?(Date|Date32|DateTime|DateTime64)\b")
# a column a range is simulated on (skip_range compares it as Float64): numbers, Decimal, Date, Date32, DateTime, DateTime64,
# under Nullable and LowCardinality in either order
NUMERIC = re.compile(r"^(?:(?:Nullable|LowCardinality)\()*(?:U?Int\d+|Float\d+|Decimal\d*|Date|Date32|DateTime|DateTime64)\b", re.I)
GRANULE_OFFSET_VERSION = "25.8"
# the statements' own limits; db_pull.limits."ch.locality" changes them like any other statement's
LOCALITY_LIMITS = Limits(seconds=60, rows_to_read=30_000_000, bytes_to_read=8_000_000_000, result_rows=1_000,
                         memory_bytes=1_000_000_000, threads=2)
# What each statement reads of its chosen parts (measured on 24.8, 25.8 and 26.6): one pass per scan of the table in it.
# (name, bounded by the window, the parameter naming how many rows it draws or None.) `hi` (the newest time) is answered
# from the parts' min-max (the implicit projection) when the time column is in the partition key, else it is a full pass.
# A scan that draws rows (ORDER BY ... LIMIT n) is read a second time for the n rows it keeps on servers that materialize
# lazily (26.x: query_plan_max_limit_for_lazy_materialization = 10000; 25.8: 10): up to n granules more. Each one-row
# scalar subquery (no FROM) reads a row of system.one: a few rows more. The old cap (rows x 3 x 1.2) missed all three:
# skip_eq_ranked and skip_range make four passes, 26.6 re-reads the draws, a table of 6 rows adds 5 rows of system.one.
SCANS = {
    "ch.locality.skip_eq": (("hi", False, None), ("probes", True, "probes"), ("main", False, None)),
    "ch.locality.skip_eq_ranked": (("hi", False, None), ("keys", True, "keys"), ("values", True, None), ("main", False, None)),
    "ch.locality.skip_range": (("hi", False, None), ("thresholds", False, None), ("probes", True, "probes"), ("main", False, None)),
    "ch.locality.key_order": (("hi", False, None), ("probes", True, "probes"), ("main", False, None)),
}
PASSES = max(len(v) for v in SCANS.values())      # the most passes any statement makes (divides the row budget)
LAZY_VERSION = "25.10"     # from here a draw of up to 10000 rows is materialized lazily (the estimate; the cap always allows it)
ROWS_SLACK = 1_000         # rows of system.one and rounding: the cap's constant
# [db_pull] in codecop.toml: the locality_* keys of realdb.PULL_DEFAULTS
DEFAULTS = {k: v for k, v in PULL_DEFAULTS.items() if k.startswith("locality")}

PARTS = Statement(
    "ch.locality.parts", "A",
    "SELECT name AS part, partition_id, rows, marks, toUInt32(min_time) AS min_t, toUInt32(max_time) AS max_t, "
    "toUInt32(modification_time) AS modified FROM system.parts WHERE active AND database = {db:String} AND table = {table:String} "
    "ORDER BY modification_time DESC, name DESC LIMIT {max_parts:UInt32}",
    "The table's active parts (name, rows, marks, time range), to choose recent parts whose rows fit the statement's row "
    "budget. Part names stay on this machine.", Limits(seconds=30, rows_to_read=5_000_000, result_rows=20_000), optional=True)
COST = Statement(
    "ch.locality.cost", "check",
    "SELECT query_id, query_duration_ms AS ms, read_rows, read_bytes, memory_usage AS memory, "
    "ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'] AS cpu_us FROM system.query_log "
    "WHERE event_date >= yesterday() AND event_time >= now() - toIntervalMinute({minutes:UInt32}) "
    "AND type IN ('QueryFinish', 'ExceptionWhileProcessing') AND query_id IN {ids:Array(String)}",
    "The server's own CPU, memory and rows for each locality statement this pull sent (by its query id), for the audit.",
    Limits(seconds=30, rows_to_read=20_000_000, result_rows=1_000), optional=True)

TRIAL_FILE = "db_trial.json"
TRIAL_COMPARE = Statement(
    "ch.locality.trial_compare", "B",
    "WITH (SELECT toUInt32(max(create_time)) FROM system.mutations WHERE database = {db:String} AND table = {table:String} AND is_done "
    "AND position(command, {name:String}) > 0) AS since "
    "SELECT toString(normalized_query_hash) AS hash, multiIf(partitions = [{trial:String}], if(toUInt32(event_time) >= since, 'trial_after', "
    "'trial_before'), partitions = [{neighbour:String}], 'neighbour', 'other') AS side, count() AS runs, avg(ProfileEvents['SelectedMarks']) AS marks, "
    "avg(ProfileEvents['SelectedMarksTotal']) AS marks_total, any(since) AS built_at FROM system.query_log "
    "WHERE event_date >= toDate(now() - toIntervalHour({from_hours:UInt32})) AND event_time >= now() - toIntervalHour({from_hours:UInt32}) "
    "AND type = 'QueryFinish' AND is_initial_query AND query_kind = 'Select' AND normalized_query_hash IN {hashes:Array(UInt64)} "
    "GROUP BY hash, side",
    "After `codecop apply --trial` (run by the user): marks selected per run of the statements a trial index or projection serves, "
    "on runs that read only the trial partition, before and after its MATERIALIZE finished (system.mutations), and on runs that read "
    "only a neighbouring partition (the query log's `partitions`). Counts only.",
    Limits(seconds=60, rows_to_read=5_000_000, bytes_to_read=3_000_000_000, result_rows=5_000, memory_bytes=1_000_000_000, threads=2),
    optional=True)
TRIAL_MIN_RUNS = 10       # runs on each side below which a trial says nothing (db_pull.locality_trial_min_runs is not a setting yet)


def trial_compare(reader, trial: dict, hours: int) -> dict:
    """One trial's comparison, per statement it serves: marks selected per run as a share of the marks the run chose from,
    on runs that read only the trial partition after the build against before it (else against runs that read only the
    neighbour), and the load-weighted ratio. Statements with no time bound read every partition and are never compared.
    {status, ratio, basis, statements: [...], runs_trial, runs_neighbour}."""
    from .clickhouse import refusal_reason
    db = trial.get("database") or ""
    name = f"{db}.{trial['table']}" if db else trial["table"]
    if not trial.get("partition") or not trial.get("hashes") or not trial.get("name"):
        return {"status": "not_compared", "reason": "the trial names no partition, change or statement from the query log"}
    try:
        rows = reader.run_statement(TRIAL_COMPARE, {"trial": f"{name}.{trial['partition']}", "neighbour": f"{name}.{trial.get('neighbour') or ''}",
                                                     "db": db, "table": trial["table"], "name": trial["name"],
                                                     "hashes": [int(h) for h in trial["hashes"]], "from_hours": int(hours)})
    except Refused as e:
        return {"status": "refused", "reason": refusal_reason(str(e))}
    if rows and not int(rows[0].get("built_at") or 0):
        return {"status": "not_built", "reason": "no finished MATERIALIZE of it in the server's mutations"}
    by: dict[str, dict] = {}
    for r in rows:
        if r["side"] in ("trial_after", "trial_before", "neighbour"):
            by.setdefault(r["hash"], {})[r["side"]] = {"runs": int(r["runs"]), "marks": float(r["marks"] or 0), "marks_total": float(r["marks_total"] or 0)}

    def share(x: dict | None) -> float | None:
        return x["marks"] / x["marks_total"] if x and x["runs"] >= TRIAL_MIN_RUNS and x["marks_total"] and x["marks"] else None
    stmts, num, den = [], 0.0, 0.0
    for h, sides in by.items():
        after = share(sides.get("trial_after"))
        before, basis = share(sides.get("trial_before")), "the trial partition before its build"
        if before is None:
            before, basis = share(sides.get("neighbour")), "the neighbouring partition"
        if after is None or before is None:
            continue
        w = sides["trial_after"]["runs"]
        stmts.append({"hash": h, "runs_after": w, "share_after": round(after, 4), "share_before": round(before, 4), "against": basis,
                      "ratio": round(after / before, 4)})
        num += w * after
        den += w * before
    if not stmts:
        return {"status": "too_few_runs", "reason": f"fewer than {TRIAL_MIN_RUNS} runs that read only the trial partition after the build, "
                                                    "or nothing to compare them with"}
    return {"status": "answered", "ratio": round(num / den, 4) if den else None, "statements": stmts,
            "runs_trial": sum(x["runs_after"] for x in stmts), "runs_neighbour": None}


_W = "({window_s:UInt32} = 0 OR @TIME@ >= hi - toIntervalSecond({window_s:UInt32}))"
_HI = "(SELECT max(@TIME@) FROM @T@ WHERE _part IN {parts:Array(String)}) AS hi"
_TAIL_EQ = """
SELECT count() AS granules, sum(n) AS rows_scanned, length(pk) AS probes@EXTRA@,
  sumForEach(arrayMap(a -> toUInt32(bitTest(km, a)), ik)) AS key_granules,
  sumForEach(arrayMap((a, c) -> toUInt32(bitTest(km, a) AND bitTest(cmg, c)), ik, ic)) AS index_granules,
  sumForEach(arrayMap((a, c) -> toUInt32(bitTest(km, a) AND (bitTest(cmg, c) OR ug > {set_values:UInt32})), ik, ic)) AS set_granules,
  sumForEach(arrayMap(p -> toUInt32(bitTest(bm, p)), ip)) AS needed_granules,
  quantiles(0.5, 0.9)(u) AS distinct_per_granule
FROM (
  SELECT *, groupBitOr(cm) OVER (PARTITION BY _part, gg) AS cmg,
    sum(u) OVER (PARTITION BY _part, gg) AS ug
  FROM (
    SELECT _part, @GRANULE@ AS g, intDiv(g, {index_granularity:UInt32}) AS gg, count() AS n, uniq(@COL@) AS u,
      groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dk, @KEY@) * @W@), 1)) AS km,
      groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dc, cityHash64(@COL@))), 1)) AS cm,
      groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dp, cityHash64(@KEY@, cityHash64(@COL@))) * @W@), 1)) AS bm
    FROM @T@ WHERE _part IN {parts:Array(String)}
    GROUP BY _part, g))"""
_ARRAYS = """
  pr.1 AS pk, pr.2 AS pc, arrayDistinct(pk) AS dk, arrayDistinct(pc) AS dc,
  (SELECT arrayDistinct(arrayMap((a, b) -> cityHash64(a, b), pr.1, pr.2))) AS dp,
  (SELECT arrayMap(x -> indexOf(arrayDistinct(pr.1), x) - 1, pr.1)) AS ik,
  (SELECT arrayMap(x -> indexOf(arrayDistinct(pr.2), x) - 1, pr.2)) AS ic,
  (SELECT arrayMap((a, b) -> indexOf(arrayDistinct(arrayMap((a, b) -> cityHash64(a, b), pr.1, pr.2)), cityHash64(a, b)) - 1, pr.1, pr.2)) AS ip"""

TEMPLATES = {
    # equality / IN on a column: set, bloom_filter, any GRANULARITY. One probe = one row drawn at random from the window.
    "ch.locality.skip_eq": "WITH\n  " + _HI + """,
  (SELECT (groupArray(hk), groupArray(hc)) FROM (
      SELECT @KEY@ AS hk, cityHash64(@COL@) AS hc FROM @T@
      WHERE _part IN {parts:Array(String)} AND @W@
      ORDER BY cityHash64(_part, _part_offset, {seed:UInt32}) LIMIT {probes:UInt32})) AS pr,""" + _ARRAYS + _TAIL_EQ.replace("@EXTRA@", ""),
    # the same for a column of few values: its most frequent values by rank, each with every key drawn
    "ch.locality.skip_eq_ranked": "WITH\n  " + _HI + """,
  (SELECT (groupArray(hk), groupArray(hc), groupArray(share), groupArray(rnk)) FROM (
      SELECT hk, hc, share, rnk FROM
        (SELECT @KEY@ AS hk FROM @T@ WHERE _part IN {parts:Array(String)} AND @W@
         ORDER BY cityHash64(_part, _part_offset, {seed:UInt32}) LIMIT {keys:UInt32}) AS a
      CROSS JOIN
        (SELECT cityHash64(@COL@) AS hc, count() / sum(count()) OVER () AS share, row_number() OVER (ORDER BY count() DESC) AS rnk
         FROM @T@ WHERE _part IN {parts:Array(String)} AND @W@ GROUP BY hc ORDER BY count() DESC LIMIT {values:UInt32}) AS b
      ORDER BY rnk, hk)) AS pr,""" + _ARRAYS + _TAIL_EQ.replace("@EXTRA@", ", pr.3 AS value_share, pr.4 AS value_rank"),
    # a range filter (column >= threshold) for minmax: the column's 99.9th, 99th and 90th percentile as thresholds. The
    # column is compared as Float64 (@NUM@): quantilesTDigest refuses DateTime64 and Decimal, and Date, DateTime, their
    # Nullable / LowCardinality wrappers and every number convert to it in order (NULL stays NULL: neither kept nor needed)
    "ch.locality.skip_range": "WITH\n  " + _HI + """,
  (SELECT quantilesTDigest(0.999, 0.99, 0.9)(@NUM@) FROM @T@ WHERE _part IN {parts:Array(String)}) AS thr,
  (SELECT groupArray(hk) FROM (SELECT @KEY@ AS hk FROM @T@ WHERE _part IN {parts:Array(String)} AND @W@
      ORDER BY cityHash64(_part, _part_offset, {seed:UInt32}) LIMIT {probes:UInt32})) AS pk,
  arrayDistinct(pk) AS dk, (SELECT arrayMap(x -> indexOf(arrayDistinct(pk), x) - 1, pk)) AS ik
SELECT count() AS granules, sum(n) AS rows_scanned, length(pk) AS probes, length(thr) AS thresholds,
  sumForEach(arrayMap(a -> toUInt32(bitTest(km, a)), ik)) AS key_granules,
  sumForEach(arrayFlatten(arrayMap(t -> arrayMap(a -> toUInt32(bitTest(km, a) AND cmax >= t), ik), thr))) AS index_granules,
  sumForEach(arrayFlatten(arrayMap(m -> arrayMap(a -> toUInt32(bitTest(m, a)), ik), nm))) AS needed_granules
FROM (
  SELECT _part, @GRANULE@ AS g, count() AS n, max(@NUM@) AS cmax,
    groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dk, @KEY@) * @W@), 1)) AS km,
    [groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dk, @KEY@) * (@W@ AND @NUM@ >= thr[1])), 1)),
     groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dk, @KEY@) * (@W@ AND @NUM@ >= thr[2])), 1)),
     groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(dk, @KEY@) * (@W@ AND @NUM@ >= thr[3])), 1))] AS nm
  FROM @T@ WHERE _part IN {parts:Array(String)}
  GROUP BY _part, g)""",
    # a re-key or a projection: granules the present key selects per probe, rows the new key prefix matches per part
    "ch.locality.key_order": "WITH\n  " + _HI + """,
  (SELECT (groupArray(ho), groupArray(hn)) FROM (
      SELECT @OLD@ AS ho, @NEW@ AS hn FROM @T@ WHERE _part IN {parts:Array(String)} AND @W@
      ORDER BY cityHash64(_part, _part_offset, {seed:UInt32}) LIMIT {probes:UInt32})) AS pr,
  pr.1 AS po, pr.2 AS pn, arrayDistinct(po) AS d_old, arrayDistinct(pn) AS d_new,
  (SELECT arrayMap(x -> indexOf(arrayDistinct(pr.1), x) - 1, pr.1)) AS io,
  (SELECT arrayMap(x -> indexOf(arrayDistinct(pr.2), x), pr.2)) AS jn
SELECT sum(granules) AS granules, sum(part_rows) AS rows_scanned, length(po) AS probes, count() AS parts, sum(in_scope) AS parts_in_scope,
  sumForEach(old_g) AS present_granules,
  sumForEach(arrayMap(r -> if(in_scope, 1 + r / {new_granule_rows:UInt32}, 0), new_rows)) AS new_granules,
  sumForEach(arrayMap(r -> toUInt32(r > 0), new_rows)) AS new_parts,
  sumForEach(new_rows) AS matching_rows
FROM (
  SELECT _part, count() AS granules, sum(n) AS part_rows,
    ({window_s:UInt32} = 0 OR max(tmax) >= hi - toIntervalSecond({window_s:UInt32})) AS in_scope,
    sumForEach(arrayMap(a -> toUInt32(bitTest(km, a)), io)) AS old_g,
    sumMap(nr.1, nr.2) AS nrm,
    arrayMap(j -> if(indexOf(nrm.1, j) > 0, nrm.2[indexOf(nrm.1, j)], 0), jn) AS new_rows
  FROM (
    SELECT _part, @GRANULE@ AS g, count() AS n, max(@TIME@) AS tmax,
      groupBitOr(bitShiftRight(bitShiftLeft(toUInt64(1), indexOf(d_old, @OLD@) * @W@), 1)) AS km,
      sumMapIf([indexOf(d_new, @NEW@)], [toUInt64(1)], indexOf(d_new, @NEW@) > 0 AND @W@) AS nr
    FROM @T@ WHERE _part IN {parts:Array(String)}
    GROUP BY _part, g)
  GROUP BY _part)""",
}
PURPOSE = {
    "ch.locality.skip_eq": "Equality / IN on a column (set, bloom_filter, any GRANULARITY), simulated without building the index: per probe "
                           "drawn from rows, granules the key selects, granules an index keeps, granules a set(N) keeps, granules that hold "
                           "a matching row. Counts only.",
    "ch.locality.skip_eq_ranked": "The same for a column of few values, per value by frequency rank (its share of rows and rank only, never "
                                  "the value). Counts only.",
    "ch.locality.skip_range": "A range filter (minmax): per probe and threshold (the column's 99.9th, 99th, 90th percentile), granules the "
                              "key selects, granules a minmax index keeps, granules that hold a matching row. Counts only.",
    "ch.locality.key_order": "A re-key or a projection: per probe, granules the present key selects and rows the new key prefix matches "
                             "per part, parts in the window. Counts only.",
}
KINDS = tuple(TEMPLATES)


def check_ident(*names: str) -> None:
    for name in names:
        if not IDENT.match(name or ""):
            raise DbError(f"`{name}` is not a plain identifier: not counted.")


def q(name: str) -> str:
    check_ident(name)
    return f"`{name}`"


def hash_of(columns: list[str]) -> str:
    """cityHash64 of the columns (the probe's key), or a constant when the statement pins no key column."""
    return f"cityHash64({', '.join(q(c) for c in columns)})" if columns else "toUInt64(0)"


def granule_form(version: str) -> str:
    """`exact` (the server numbers granules: _part_granule_offset) or `offset` (_part_offset / rows per mark)."""
    def parts(v: str) -> list[int]:
        return [int(x) for x in re.findall(r"\d+", str(v or ""))[:3]] or [0]
    return "exact" if version and parts(version) >= parts(GRANULE_OFFSET_VERSION) else "offset"


def build(statement_id: str, *, database: str, table: str, time_column: str | None, key: list[str] | None = None,
          column: str | None = None, old: list[str] | None = None, new: list[str] | None = None, form: str = "exact",
          limits: Limits = LOCALITY_LIMITS) -> Statement:
    """One locality statement with the catalog's identifiers in place. Raises DbError for a name that is not a plain
    identifier (nothing is sent then)."""
    sql = TEMPLATES[statement_id]
    time_expr = q(time_column) if time_column else "toDateTime(0)"
    subs = {"@T@": f"{q(database)}.{q(table)}", "@TIME@": time_expr, "@KEY@": hash_of(key or []), "@OLD@": hash_of(old or []),
            "@NEW@": hash_of(new or []), "@GRANULE@": "_part_granule_offset" if form == "exact" else "intDiv(_part_offset, {rows_per_mark:UInt32})"}
    if column is not None:
        subs["@COL@"] = q(column)
        subs["@NUM@"] = f"toFloat64({q(column)})"
    sql = sql.replace("@W@", _W)
    for k, v in subs.items():
        sql = sql.replace(k, v)
    if "@" in re.sub(r"'[^']*'", "", sql):
        raise DbError(f"{statement_id}: an identifier is missing.")
    return Statement(statement_id, "D", sql, PURPOSE[statement_id], limits)


# ---- what is asked: requests from the advisor's candidates ---------------------------------------------------------

def _table_of(catalog: dict, name: str) -> dict | None:
    short = name.split(".")[-1].strip("`\"")
    for conn in (catalog.get("connections") or {}).values():
        if conn.get("engine") != "clickhouse":
            continue
        for t in conn.get("tables") or []:
            if t.get("name") == short or f"{t.get('database')}.{t.get('name')}" == name:
                return t
    return None


def _version(catalog: dict) -> str:
    return next((str(c.get("version") or "") for c in (catalog.get("connections") or {}).values() if c.get("engine") == "clickhouse"), "")


def index_granularity(create_sql: str) -> int:
    m = re.search(r"\bindex_granularity\s*=\s*(\d+)", create_sql or "", re.I)
    return int(m.group(1)) if m else 8192


def rows_per_mark(t: dict) -> float | None:
    d = t.get("partition_parts") or {}
    rows, marks = sum(d.get("rows") or []), sum(d.get("marks") or [])
    return rows / marks if rows and marks else None


def time_column_of(t: dict) -> str | None:
    """The time column parts are cut by: the first Date/DateTime column of the partition key, else of the sorting key."""
    from ..parts import time_column
    types = {c["name"]: c.get("type") or "" for c in t.get("columns") or []}
    found = time_column(t.get("partition_key") or "", t.get("sorting_key") or "", types)
    return found[0] if found else None


def _sorting_key(t: dict) -> list[str]:
    return [k.strip().strip("`") for k in re.split(r",(?![^(]*\))", t.get("sorting_key") or "") if k.strip()]


def _plain_cols(t: dict) -> set[str]:
    return {c["name"] for c in t.get("columns") or [] if IDENT.match(c["name"])}


def _shape_of(plan: dict | None, refs: list[str]) -> dict | None:
    """The heaviest served statement of the plan (its filters, weight, measured marks)."""
    stmts = [s for s in (plan or {}).get("statements") or [] if s["ref"] in refs]
    return max(stmts, key=lambda s: (s.get("weight") or 0, -refs.index(s["ref"]))) if stmts else None


def statement_for(s: dict) -> str | None:
    """Which of the four statements counts this suggestion, or None when its shape can not be counted."""
    kind, ed = s["kind"], s.get("engine_detail") or {}
    if kind in ("projection", "ordering_key"):
        return "ch.locality.key_order"
    if kind == "aggregating_projection":
        return "ch.locality.key_order" if ed.get("usable", True) else None
    if kind != "skip_index":
        return None
    ops = set(ed.get("operators") or [])
    typ = str(ed.get("type") or "")
    if ops & {"eq", "in"} and typ.startswith(("set", "bloom_filter", "minmax")):
        return "ch.locality.skip_eq_ranked" if typ.startswith("set") else "ch.locality.skip_eq"
    if ops == {"range"} and typ.startswith("minmax"):
        return "ch.locality.skip_range"
    return None


NOT_COUNTED = {
    "like": "LIKE, token and array or map lookups are not counted (an n-gram or token index needs the text itself)",
    "expression": "the index is on an expression, not a column: not counted",
    "not_simulated_kind": "this kind of change is not counted on production",
}


def requests(advisor_doc: dict, catalog: dict, settings: dict) -> tuple[list[dict], list[dict]]:
    """(requests, set aside): one request per suggestion whose read side the sandbox can not judge (a skip index on a
    column whose placement production alone knows) or whose key order it checks (projections, re-keys), heaviest load
    first, with everything the statement needs but the parts. Set aside: why a suggestion gets no statement."""
    doc = (advisor_doc.get("engines") or {}).get("clickhouse") if "engines" in advisor_doc else advisor_doc
    doc = doc or {}
    plans = {p["table"]: p for p in doc.get("tables") or []}
    version = _version(catalog)
    form = granule_form(version)
    out, aside = [], []
    for s in doc.get("table_suggestions") or []:
        ed = s.get("engine_detail") or {}
        sid = statement_for(s)
        refs = [sv["statement"] for sv in s.get("serves") or []]
        weight = sum(int(sv.get("weight") or 0) for sv in s.get("serves") or [])
        base = {"suggestion": s["id"], "fingerprint": s["fingerprint"], "kind": s["kind"], "table": s["table"], "weight": weight,
                "load_share": (s.get("read_gain") or {}).get("load_share")}
        if s["kind"] == "skip_index" and ed.get("measurable"):
            continue                    # the sandbox's own verdict counts (the column is in the key, is the time column, ...)
        if sid is None:
            if s["kind"] == "skip_index":
                aside.append({**base, "reason": "like" if set(ed.get("operators") or []) - {"eq", "in", "range"} else "not_simulated_kind"})
            continue
        t = _table_of(catalog, s["table"])
        if t is None or "MergeTree" not in str(t.get("engine") or ""):
            aside.append({**base, "reason": "no_catalog_table"})
            continue
        cols = _plain_cols(t)
        types = {c["name"]: c.get("type") or "" for c in t.get("columns") or []}
        shape = _shape_of(plans.get(s["table"]), refs)
        if shape is None:
            aside.append({**base, "reason": "no_statement_shape"})
            continue
        filters = shape.get("filters") or []
        timecol = time_column_of(t)
        timed = bool(timecol) and any(f["column"] == timecol and f["op"] == "range" for f in filters)
        window_h = shape.get("time_window_hours") or (int(settings["locality_window_hours"]) if timed else 0)
        skey = _sorting_key(t)
        pinned = [f["column"] for f in filters if f["op"] in ("eq", "in")]
        # the present key's prefix the statement pins (a range ends it, as key_service says)
        present = []
        for k in skey:
            if k in pinned and k in cols:
                present.append(k)
                continue
            break
        req = {**base, "statement_id": sid, "database": t["database"], "table_name": t["name"], "time_column": timecol,
               "window_hours": window_h, "window_basis": ("the statement's bound" if shape.get("time_window_hours") else
                                                           "assumed (db_pull.locality_window_hours)" if timed else "none"),
               "statement": shape["ref"], "form": form, "version": version, "rows_per_mark": rows_per_mark(t),
               "time_in_partition": bool(timecol and re.search(rf"\b{re.escape(timecol)}\b", t.get("partition_key") or "")),
               "index_granularity_table": index_granularity(t.get("create_sql") or ""),
               "marks_per_run": (shape.get("measured") or {}).get("selected_marks_per_run"),
               "parts_per_run": (shape.get("measured") or {}).get("selected_parts_per_run")}
        if sid.startswith("ch.locality.skip"):
            col = ed.get("column")
            if not col or col not in cols or ed.get("expr", col) != col:
                aside.append({**base, "reason": "expression"})
                continue
            req.update(column=col, key=[k for k in present if k != col], index_type=ed.get("type"),
                       index_granularity=int((ed.get("granularities") or [1])[0]),
                       set_values=int(re.search(r"\d+", ed.get("type") or "set(100)").group(0)) if str(ed.get("type")).startswith("set") else 0)
            if sid == "ch.locality.skip_range" and not NUMERIC.match(types.get(col, "")):
                aside.append({**base, "reason": "not_simulated_kind"})
                continue
        else:
            if s["kind"] == "ordering_key":
                new_key = list(ed.get("new_key") or [])
            elif s["kind"] == "projection":
                new_key = list(ed.get("order_by") or [])
            else:
                new_key = list(ed.get("group_by") or [])
            new = []
            for k in new_key:
                if k in pinned and k in cols:
                    new.append(k)
                    continue
                break
            if s["kind"] == "aggregating_projection":
                new = [k for k in new_key if k in pinned and k in cols]
            if not new and s["kind"] != "aggregating_projection":
                aside.append({**base, "reason": "no_pinned_prefix"})
                continue
            ranged = {f["column"] for f in filters if f["op"] in ("range", "like_prefix")}
            after = new_key[len(new)] if len(new) < len(new_key) and s["kind"] != "aggregating_projection" else None
            if after in ranged and after != timecol:
                # the new key also prunes by a range after its pinned prefix (tenant, latency > ?): rows per prefix do
                # not count that, and the answer would miss the gain. Not counted: the sandbox's marks judge it alone
                aside.append({**base, "reason": "range_in_new_key"})
                continue
            req.update(old=present, new=new, aggregating=s["kind"] == "aggregating_projection",
                       new_granule_rows=int(round(rows_per_mark(t) or index_granularity(t.get("create_sql") or "")))
                       if s["kind"] == "ordering_key" else index_granularity(t.get("create_sql") or ""))
        req.update(value_of(req, t))
        out.append(req)
    out.sort(key=lambda r: (-r["value"], -(r["weight"] or 0), -(r.get("load_share") or 0), r["fingerprint"]))
    return out, aside


def value_of(req: dict, t: dict) -> dict:
    """What counting this candidate is worth, to spend the statements on the best first: the measured production load
    of the statements it serves (bytes they read in the pulled window: bytes per run x runs) times the table's rows.
    The load alone is not enough: a statement's load is the whole statement's, so a join's small side carried the large
    side's load and was counted first. A statement with no measured load counts as one byte (the table's size orders)."""
    rows = int(t["rows"]) if t.get("rows") is not None else None
    return {"table_rows": rows, "value": float(max(int(req.get("weight") or 0), 1)) * max(rows or 0, 1)}


def too_small(req: dict, settings: dict) -> str | None:
    """Why a candidate is nothing to gain without a statement: its table holds fewer rows than
    db_pull.locality_min_table_rows (default: a few granules). Such a table is read whole in a few granules by any
    statement; no index, projection or key reads meaningfully less."""
    rows = req.get("table_rows")
    floor = int(settings.get("locality_min_table_rows") or 0)
    if rows is None or rows >= floor:
        return None
    granule = max(int(req.get("index_granularity_table") or 8192), 1)
    return (f"the table holds {rows:,} rows ({max(1, -(-rows // granule))} granule(s) of {granule:,}), under "
            f"db_pull.locality_min_table_rows ({floor:,}): any statement reads it whole in a few granules, nothing to gain")


# ---- choosing parts inside the row budget -------------------------------------------------------------------------

def choose_parts(parts: list[dict], budget_rows: int, window_hours: float, max_parts: int | None = None) -> tuple[list[str], dict]:
    """Recent parts whose rows sum to at most `budget_rows`, at most `max_parts` of them. With a time window: the newest
    parts that reach into it, newest first. Without one: the newest part of each partition first (newest partition
    first), then the next newest of each, so the parts spread over the range a statement with no time bound reads.
    Returns (names, what was chosen).

    Why a count of parts as well as rows: a statement's memory and time grow with the parts it opens, not only with their
    rows (every pass opens every part. Measured locally on 25.8 and 26.6, 200-row parts, key_order over 400 k rows: 2,000 parts 505 MiB
    and 34 s cold; 256 parts 166 MiB; the same rows merged into 46 parts 15 MiB). Statements over a few hundred k rows
    in thousands of small parts can be refused far inside the row cap."""
    rows_of = {p["part"]: int(p.get("rows") or 0) for p in parts}
    ordered = sorted(parts, key=lambda p: (-int(p.get("max_t") or 0), -int(p.get("modified") or 0), p["part"]))
    newest = max((int(p.get("max_t") or 0) for p in parts), default=0)
    if window_hours and newest:
        lo = newest - int(window_hours * 3600)
        pool = [p for p in ordered if int(p.get("max_t") or 0) >= lo] or ordered[:1]
        why = "the newest parts that reach into the window"
    else:
        by_part: dict[str, list[dict]] = {}
        for p in ordered:
            by_part.setdefault(str(p.get("partition_id")), []).append(p)
        pool, i = [], 0
        while any(i < len(v) for v in by_part.values()):
            pool += [v[i] for v in by_part.values() if i < len(v)]
            i += 1
        why = "the newest part of each partition first"
    chosen, total = [], 0
    for p in pool:
        if max_parts and len(chosen) >= max_parts:
            break
        r = rows_of[p["part"]]
        if r <= 0 or total + r > budget_rows:
            continue
        chosen.append(p["part"])
        total += r
    in_scope = sum(rows_of[p["part"]] for p in pool)
    out = {"parts": len(chosen), "rows": total, "parts_listed": len(parts), "rows_listed": sum(rows_of.values()),
           "parts_in_scope": len(pool), "rows_in_scope": in_scope, "basis": why, "cut": total < in_scope}
    if max_parts and len(chosen) >= max_parts and total < in_scope:
        out["cut_by"] = f"db_pull.locality_parts_per_statement ({max_parts:,})"
    return chosen, out


# ---- running ---------------------------------------------------------------------------------------------------------

def planned_cost(rows: int, settings: dict, req: dict | None = None, params: dict | None = None) -> dict:
    """What one statement over `rows` rows of parts is planned to read and cost (SCANS). `rows_read`: the estimate, what
    the server is expected to report; `rows_limit`: the cap sent as max_rows_to_read, every pass at full size plus each
    draw's lazy re-read, so a refusal means the statement read more than it can legitimately read. CPU: an estimate from
    db_pull.locality_cpu_ns_per_row per row of parts."""
    req, params = req or {}, params or {}
    sid = req.get("statement_id") or "ch.locality.skip_eq"
    windowed = bool(params["window_s"]) if "window_s" in params else bool(req.get("window_hours")) and bool(req.get("time_column"))
    granule = max(int(round(req.get("rows_per_mark") or req.get("index_granularity_table") or 8192)), 1)
    lazy_on = _ver(req.get("version") or "") >= _ver(LAZY_VERSION)
    upper = estimate = 0.0
    for name, bounded, limit in SCANS[sid]:
        upper += rows
        if name == "hi":
            estimate += 0 if req.get("time_in_partition") else rows
        else:       # a pass bounded by the window reads what the key keeps of it: half, as an estimate
            estimate += rows * (0.5 if bounded and windowed else 1.0)
        if limit:
            again = min(rows, int(params.get(limit) or settings.get("locality_probes") or 63) * granule)
            upper += again
            estimate += again if lazy_on else 0
    return {"rows_of_parts": rows, "rows_read": int(round(estimate)), "rows_limit": int(upper * 1.1) + ROWS_SLACK,
            "passes": len(SCANS[sid]), "cpu_s_estimate": round(rows * int(settings["locality_cpu_ns_per_row"]) / 1e9, 2)}


def _ver(v: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", str(v or ""))[:3]] or [0]


def params_of(req: dict, parts: list[str], settings: dict, seed: int) -> dict:
    p = {"parts": parts, "window_s": int(round(float(req.get("window_hours") or 0) * 3600)), "seed": seed}
    if req.get("time_column") is None:
        p["window_s"] = 0
    if req["form"] != "exact":
        p["rows_per_mark"] = max(int(round(req.get("rows_per_mark") or req.get("index_granularity_table") or 8192)), 1)
    sid = req["statement_id"]
    probes = max(1, min(int(settings["locality_probes"]), 63))
    if sid == "ch.locality.skip_eq_ranked":
        values = 4
        p.update(keys=max(1, min(probes // values, 15)), values=values, index_granularity=req["index_granularity"],
                 set_values=req["set_values"] or 100)
    elif sid == "ch.locality.skip_eq":
        p.update(probes=probes, index_granularity=req["index_granularity"], set_values=req["set_values"] or 100)
    elif sid == "ch.locality.skip_range":
        p.update(probes=min(probes, 21))
    else:
        p.update(probes=probes, new_granule_rows=sent_granule_rows(req))
    return p


def sent_granule_rows(req: dict) -> int:
    """The rows per new granule key_order is sent with: the table's index granularity, for every candidate of the table,
    so a re-key (whose granules follow the real rows per mark) and a projection on the same prefix need one statement.
    The answer is linear in it (new granules per probe = parts in scope + matching rows / rows per granule): read()
    rescales it to the candidate's own `new_granule_rows`."""
    return max(int(req.get("index_granularity_table") or req.get("new_granule_rows") or 8192), 1)


def statement_of(req: dict) -> Statement:
    return build(req["statement_id"], database=req["database"], table=req["table_name"], time_column=req.get("time_column"),
                 key=req.get("key"), column=req.get("column"), old=req.get("old"), new=req.get("new"), form=req["form"])


def run(reader, advisor_doc: dict, catalog: dict, settings: dict, log=lambda msg: None) -> dict:
    """Send the planned statements (or, with the reader's dry_run, list them). Returns the db_locality.json document."""
    from . import with_limits
    from .clickhouse import refusal_reason
    s = {**DEFAULTS, **{k: v for k, v in settings.items() if k in DEFAULTS}}
    reqs, aside = requests(advisor_doc, catalog, s)
    per_stmt = int(s["locality_rows_per_statement"])
    stmt_limits = with_limits(Statement("ch.locality.skip_eq", "D", "", "", LOCALITY_LIMITS), settings.get("limits")).limits
    if per_stmt * PASSES * 1.2 > stmt_limits.rows_to_read:       # every pass, the draws' re-reads and the cap's margin fit
        per_stmt = int(stmt_limits.rows_to_read / (PASSES * 1.2))
    doc = {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "version": _version(catalog), "granule_form": granule_form(_version(catalog)),
           "budget": {"rows_per_statement": per_stmt, "max_statements": int(s["locality_max_statements"]),
                      "cpu_seconds_total": float(s["locality_cpu_seconds_total"]), "probes": int(s["locality_probes"]),
                      "draws": int(s["locality_draws"])},
           "settings": {k: s[k] for k in ("locality_window_hours", "locality_min_table_rows")},
           "candidates": len(reqs) + len(aside), "requests": len(reqs), "results": [], "set_aside": aside,
           "dry_run": bool(getattr(reader, "dry_run", False)), "notes": []}
    parts_of: dict[tuple, list[dict] | None] = {}
    shared: dict[tuple, dict] = {}
    spent_cpu, sent, ids = 0.0, 0, {}
    for req in reqs:
        res = {k: req[k] for k in ("suggestion", "fingerprint", "kind", "table", "statement_id", "statement", "window_hours",
                                   "window_basis", "form", "weight")}
        res.update({k: req[k] for k in ("column", "index_type", "index_granularity", "key", "old", "new", "aggregating", "new_granule_rows")
                    if k in req})
        if req["statement_id"] == "ch.locality.key_order":
            res["sent_granule_rows"] = sent_granule_rows(req)
        res["count_key"] = count_key(req)
        res["granule_basis"] = "exact (the server's own granule numbers)" if req["form"] == "exact" else (
            "exact (narrow rows: rows per mark is the index granularity)"
            if req.get("rows_per_mark") and req["rows_per_mark"] >= 0.95 * req["index_granularity_table"] else
            "estimate (the part's average rows per mark; the server is older than 25.8)")
        if req["form"] != "exact" and res["granule_basis"].startswith("estimate"):
            res["estimate"] = True
        res["table_rows"] = req.get("table_rows")
        small = too_small(req, s)
        if small:
            doc["results"].append({**res, "status": "nothing_to_gain", "reason": small})
            continue
        try:
            stmt = with_limits(statement_of(req), settings.get("limits"))
        except DbError as e:
            doc["results"].append({**res, "status": "not_counted", "reason": str(e)[:200]})
            continue
        # candidates that need the identical count (same table, statement, columns, parameters, window) share one
        # statement: a re-key and a projection on the same new key prefix, a bloom filter and a minmax on one column
        same = (stmt.sql, json.dumps({k: v for k, v in params_of(req, [], s, seed=1).items() if k != "parts"}, sort_keys=True),
                req.get("window_hours"))
        if same in shared:
            first = shared[same]
            res.update({k: first[k] for k in ("status", "reason", "answer", "parts", "planned", "sent_granule_rows") if k in first})
            res["shared_with"] = first["suggestion"]
            doc["results"].append(res)
            continue
        shared[same] = res              # filled in below, before the next candidate reads it
        if sent >= int(s["locality_max_statements"]):
            doc["results"].append(_settle(res, "over_budget", f"db_pull.locality_max_statements ({sent}) reached"))
            continue
        if spent_cpu >= float(s["locality_cpu_seconds_total"]):
            doc["results"].append(_settle(res, "over_budget", f"db_pull.locality_cpu_seconds_total ({spent_cpu:.1f} s) reached"))
            continue
        key = (req["database"], req["table_name"])
        if key not in parts_of:
            if getattr(reader, "dry_run", False):
                parts_of[key] = _parts_from_catalog(catalog, req)
                reader.run_statement(PARTS, {"db": req["database"], "table": req["table_name"], "max_parts": int(s["locality_max_parts"])})
            else:
                try:
                    parts_of[key] = reader.run_statement(PARTS, {"db": req["database"], "table": req["table_name"],
                                                                 "max_parts": int(s["locality_max_parts"])})
                except Refused as e:
                    parts_of[key] = None
                    doc["notes"].append(f"{req['table']}: the table's parts could not be listed ({refusal_reason(str(e))})")
        parts = parts_of[key]
        if parts is None:
            doc["results"].append(_settle(res, "refused", "the table's parts could not be listed"))
            continue
        chosen, how = choose_parts(parts, per_stmt, float(req.get("window_hours") or 0),
                                   int(s["locality_parts_per_statement"])) if parts else ([], {"parts": 0, "rows": 0})
        res["parts"] = {k: v for k, v in how.items()}
        params = params_of(req, chosen or ["<parts chosen at run time>"], s, seed=1)
        planned = planned_cost(how.get("rows") or 0, s, req, params)
        res["planned"] = planned
        if not chosen:
            doc["results"].append(_settle(res, "over_budget", "every part in scope holds more rows than "
                                          f"db_pull.locality_rows_per_statement ({per_stmt:,})"))
            continue
        from dataclasses import replace
        stmt = replace(stmt, limits=replace(stmt.limits, rows_to_read=min(stmt.limits.rows_to_read, planned["rows_limit"])))
        qid = f"codecop-locality-{uuid.uuid4().hex[:16]}"
        started = time.monotonic()
        try:
            reader.extra_settings = {"query_id": qid}
            rows = reader.run_statement(stmt, params)
        except Refused as e:
            res.update(status="refused", reason=refusal_reason(str(e), stmt.limits))
            if res["reason"].startswith("a limit stopped it"):
                res["reason"] += f", over {how.get('parts')} part(s) of {how.get('rows', 0):,} rows"
            if req["form"] == "exact" and "UNKNOWN_IDENTIFIER" in str(e):
                res["reason"] += ": the server has no _part_granule_offset"
            doc["results"].append(res)
            sent += 1
            spent_cpu += (time.monotonic() - started) * stmt.limits.threads
            continue
        except DbError as e:
            res.update(status="refused", reason=str(e)[:200])
            doc["results"].append(res)
            continue
        finally:
            reader.extra_settings = {}
        wall = time.monotonic() - started
        if getattr(reader, "dry_run", False):
            res["status"] = "planned"
            doc["results"].append(res)
            sent += 1
            spent_cpu += planned["cpu_s_estimate"]      # the plan stops where the estimate reaches the CPU budget
            continue
        sent += 1
        ids[qid] = res
        res["cost"] = {"wall_s": round(wall, 2), "cpu_s_upper_bound": round(wall * stmt.limits.threads, 2), "query_id_local": qid}
        spent_cpu += wall * stmt.limits.threads
        if not rows:
            res.update(status="refused", reason="the server returned no row")
        else:
            res.update(status="answered", answer=_clean(rows[0]))
        doc["results"].append(res)
        log(f"{req['statement_id']} for {req['suggestion']} ({req['kind']} on {req['table']}): {res['status']}, "
            f"{how.get('parts')} part(s), {how.get('rows', 0):,} rows, {wall:.1f} s")
    if ids and not getattr(reader, "dry_run", False):
        _server_costs(reader, ids, s, doc)
    doc["spent"] = {"statements": sent, "cpu_s_upper_bound": round(spent_cpu, 2),
                    "cpu_s_server": round(sum((r.get("cost") or {}).get("cpu_s_server") or 0 for r in doc["results"]), 2)
                    if any((r.get("cost") or {}).get("cpu_s_server") is not None for r in doc["results"]) else None,
                    "rows_read_server": sum((r.get("cost") or {}).get("read_rows") or 0 for r in doc["results"]) or None}
    for r in doc["results"]:
        (r.get("cost") or {}).pop("query_id_local", None)
    return doc


def _settle(res: dict, status: str, reason: str) -> dict:
    """The result itself with its status (in place: a candidate sharing its count reads it)."""
    res.update(status=status, reason=reason)
    return res


def _parts_from_catalog(catalog: dict, req: dict) -> list[dict]:
    """For --dry-run (nothing is sent): one stand-in part per partition the pulled catalog knows, newest first."""
    t = _table_of(catalog, req["table"]) or {}
    d = t.get("partition_parts") or {}
    out = []
    from ..sizes import partition_day
    ids = list(d.get("ids") or [])
    days = [partition_day(p) for p in ids]
    for i, (pid, n, rows) in enumerate(zip(ids, d.get("parts") or [], d.get("rows") or [])):
        n = max(int(n or 1), 1)
        # a part's newest row: the start of the next newer period (the partition's last change, else a month per step)
        newer = days[i - 1] if i and days[i - 1] else None
        last = (d.get("last_modified") or [None] * len(ids))[i]
        end = int(datetime.combine(newer, datetime.min.time(), timezone.utc).timestamp()) if newer else int(last or 0) or 10 ** 9 - i * 86400 * 30
        for j in range(n):
            out.append({"part": f"{pid}#{j}", "partition_id": pid, "rows": int(rows or 0) // n, "max_t": end - j, "modified": end - j})
    if not out and t.get("rows"):        # no parts per partition pulled: the table's parts, of equal size
        n = max(int(t.get("parts") or 1), 1)
        out = [{"part": f"part#{j}", "partition_id": str(j % max(int(t.get("partitions") or 1), 1)), "rows": int(t["rows"]) // n,
                "max_t": 0, "modified": 10 ** 9 - j} for j in range(n)]
    return out


def _clean(row: dict) -> dict:
    """The answer kept: numbers and arrays of numbers only (what the statement returns); anything else is dropped."""
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    out = {}
    for k, v in row.items():
        if num(v):
            out[k] = v
        elif isinstance(v, str) and re.fullmatch(r"-?\d+(?:\.\d+)?(?:e[-+]?\d+)?", v):
            out[k] = float(v) if re.search(r"[.e]", v) else int(v)
        elif isinstance(v, list) and all(num(x) or (isinstance(x, str) and re.fullmatch(r"-?\d+(?:\.\d+)?(?:e[-+]?\d+)?", x)) for x in v):
            out[k] = [float(x) if isinstance(x, str) and re.search(r"[.e]", x) else int(x) if isinstance(x, str) else x for x in v]
    return out


def _server_costs(reader, ids: dict, s: dict, doc: dict) -> None:
    """The server's own CPU, memory and rows read for each statement sent, from its query log (it writes it within
    seconds; a few tries)."""
    from .clickhouse import refusal_reason
    wait = float(s["locality_log_wait_s"])
    got: dict[str, dict] = {}
    for attempt in range(3):
        time.sleep(wait if attempt else min(wait, 8.0))
        try:
            rows = reader.run_statement(COST, {"minutes": 180, "ids": list(ids)})
        except Refused as e:
            doc["notes"].append(f"the server's own cost of each statement is not available ({refusal_reason(str(e))}): wall time x threads "
                                "is the upper bound kept")
            return
        got.update({r["query_id"]: r for r in rows})
        if len(got) >= len(ids):
            break
    for qid, res in ids.items():
        r = got.get(qid)
        if r is None:
            continue
        res["cost"].update(cpu_s_server=round(int(r.get("cpu_us") or 0) / 1e6, 2), memory_bytes=int(r.get("memory") or 0),
                           read_rows=int(r.get("read_rows") or 0), read_bytes=int(r.get("read_bytes") or 0), ms=int(r.get("ms") or 0))
    if len(got) < len(ids):
        doc["notes"].append(f"{len(ids) - len(got)} statement(s) not yet in the server's query log: wall time x threads is their cost")


# ---- reading an answer ------------------------------------------------------------------------------------------------

def _ints(v) -> list[float]:
    return [float(x) for x in (v or [])]


def _spread(pairs: list[tuple[float, float]], draws: int) -> dict:
    """Ratios over draws of the probes (the probes are in random order: consecutive groups are independent draws), and
    over single probes (p10 / p90)."""
    def ratio(ps):
        b = sum(x for x, _ in ps)
        return round(sum(y for _, y in ps) / b, 4) if b else None
    n = len(pairs)
    k = max(1, min(int(draws), n)) if n else 1
    groups = [pairs[i * n // k:(i + 1) * n // k] for i in range(k)] if n else []
    by_draw = [r for r in (ratio(g) for g in groups) if r is not None]
    single = sorted(y / x for x, y in pairs if x > 0)

    def pct(p):
        return round(single[min(int(p * len(single)), len(single) - 1)], 4) if single else None
    return {"ratio": ratio(pairs), "draws": by_draw, "draw_min": min(by_draw) if by_draw else None,
            "draw_max": max(by_draw) if by_draw else None, "probe_p10": pct(0.1), "probe_p90": pct(0.9)}


def read(res: dict, draws: int = 3, bloom_fpr: float = 0.01) -> dict | None:
    """An answered request as the advisor reads it: {ratio, spread, floor, before, after, probes, basis}. `ratio` is marks
    after / marks before (the present key's), over every probe; `floor` is granules that hold a matching row / granules the
    key selects (no index of any type reads less). None when there is no answer."""
    a = res.get("answer")
    if res.get("status") != "answered" or not a:
        return None
    sid = res["statement_id"]
    out: dict = {"statement_id": sid, "probes": int(a.get("probes") or 0), "granules_scanned": int(a.get("granules") or 0),
                 "rows_scanned": int(a.get("rows_scanned") or 0)}
    if sid == "ch.locality.key_order":
        key, new = _ints(a.get("present_granules")), _ints(a.get("new_granules"))
        sent_g, own_g = res.get("sent_granule_rows"), res.get("new_granule_rows")
        if sent_g and own_g and int(sent_g) != int(own_g):
            # counted with the table's granularity: new granules = parts in scope + matching rows / rows per granule
            pis = float(a.get("parts_in_scope") or 0)
            new = [pis + max(x - pis, 0.0) * float(sent_g) / float(own_g) for x in new]
        if res.get("aggregating"):
            new = [float(a.get("parts_in_scope") or 0)] * len(key)
        pairs = list(zip(key, new))
        out.update(before=round(sum(key), 1), after=round(sum(new), 1), parts=int(a.get("parts") or 0),
                   parts_in_scope=int(a.get("parts_in_scope") or 0), floor=None, basis="key_order")
    elif sid == "ch.locality.skip_range":
        n = out["probes"]
        key, idx, need = _ints(a.get("key_granules")), _ints(a.get("index_granules")), _ints(a.get("needed_granules"))
        thresholds = []
        for j, name in enumerate(("p99.9", "p99", "p90")):
            after, needed = idx[j * n:(j + 1) * n], need[j * n:(j + 1) * n]
            b = sum(key)
            thresholds.append({"threshold": name, "ratio": round(sum(after) / b, 4) if b else None,
                               "floor": round(sum(needed) / b, 4) if b else None})
        ok = [t for t in thresholds if t["ratio"] is not None]
        mid = ok[len(ok) // 2] if ok else None
        out.update(before=round(sum(key), 1), after=round(sum(idx[n:2 * n]), 1) if mid else None, thresholds=thresholds,
                   floor=mid["floor"] if mid else None, basis="range thresholds: the column's 99.9th, 99th, 90th percentile")
        out["spread"] = {"ratio": mid["ratio"] if mid else None, "draws": [t["ratio"] for t in ok],
                         "draw_min": min(t["ratio"] for t in ok) if ok else None, "draw_max": max(t["ratio"] for t in ok) if ok else None,
                         "over": "thresholds"}
        out["ratio"] = out["spread"]["ratio"]
        return out
    else:
        key, hit, st, need = (_ints(a.get(k)) for k in ("key_granules", "index_granules", "set_granules", "needed_granules"))
        typ = str(res.get("index_type") or "")
        if not typ.startswith(("set", "bloom")):
            # minmax on equality keeps every granule whose range holds the value: the statement keeps no order of values,
            # so only the floor (granules that hold a matching row: no index type reads less) is known
            out.update(before=round(sum(key), 1), after=None, floor=round(sum(need) / sum(key), 4) if sum(key) else None, ratio=None,
                       spread=None, basis="minmax on equality: not simulated, the floor only")
            return out
        after = st if typ.startswith("set") else [h + bloom_fpr * (k - h) for k, h in zip(key, hit)]
        pairs = list(zip(key, after))
        out.update(before=round(sum(key), 1), after=round(sum(after), 1), floor=round(sum(need) / sum(key), 4) if sum(key) else None,
                   distinct_per_granule=_ints(a.get("distinct_per_granule")),
                   basis="set(N): granules with more than N distinct values keep no set" if typ.startswith("set") else
                   f"bloom filter: ideal plus its nominal false-positive rate ({bloom_fpr})" if typ.startswith("bloom") else "minmax per granule")
        if sid == "ch.locality.skip_eq_ranked":
            ranks = [int(x) for x in a.get("value_rank") or []]
            shares = _ints(a.get("value_share"))
            by: dict[int, dict] = {}
            for i, rk in enumerate(ranks):
                o = by.setdefault(rk, {"rank": rk, "share": round(shares[i], 4) if i < len(shares) else None, "before": 0.0, "after": 0.0, "needed": 0.0})
                o["before"] += key[i] if i < len(key) else 0
                o["after"] += after[i] if i < len(after) else 0
                o["needed"] += need[i] if i < len(need) else 0
            ranked = []
            for o in sorted(by.values(), key=lambda x: x["rank"]):
                ranked.append({"rank": o["rank"], "share": o["share"], "ratio": round(o["after"] / o["before"], 4) if o["before"] else None,
                               "floor": round(o["needed"] / o["before"], 4) if o["before"] else None})
            ok = sorted(r["ratio"] for r in ranked if r["ratio"] is not None)
            out["by_rank"] = ranked
            out["spread"] = {"ratio": ok[len(ok) // 2] if ok else None, "draws": [r["ratio"] for r in ranked],
                             "draw_min": ok[0] if ok else None, "draw_max": ok[-1] if ok else None, "over": "value ranks"}
            out["ratio"] = out["spread"]["ratio"]
            return out
    out["spread"] = {**_spread(pairs, draws), "over": "draws of the probes"}
    out["ratio"] = out["spread"]["ratio"]
    return out


def load(out_dir) -> dict | None:
    from pathlib import Path
    import json
    p = Path(out_dir) / FILE
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except (OSError, ValueError):
        return None


COUNT_KEY_FIELDS = ("kind", "statement_id", "database", "table_name", "time_column", "window_hours", "column", "key", "index_type",
                    "index_granularity", "set_values", "old", "new", "aggregating", "new_granule_rows")


def count_key(req: dict) -> str:
    """What a request counts, as text: two requests with the same key get the same answer from the server and read it
    the same way. Results carry it, so a suggestion whose fingerprint changed (its DDL moved where the count does not
    look) still finds its count."""
    return json.dumps([req.get(k) for k in COUNT_KEY_FIELDS], default=str)


def by_count_key(doc: dict | None) -> dict[str, dict]:
    """count key -> the result (an answered one wins over a refusal)."""
    out: dict[str, dict] = {}
    for r in (doc or {}).get("results") or []:
        k = r.get("count_key")
        if k and (k not in out or (out[k].get("status") != "answered" and r.get("status") == "answered")):
            out[k] = r
    return out


def by_fingerprint(doc: dict | None) -> dict[str, dict]:
    """fingerprint -> the result (the newest answered one wins over a refusal)."""
    out: dict[str, dict] = {}
    for r in (doc or {}).get("results") or []:
        prev = out.get(r["fingerprint"])
        if prev is None or (prev.get("status") != "answered" and r.get("status") == "answered"):
            out[r["fingerprint"]] = r
    for r in (doc or {}).get("set_aside") or []:
        out.setdefault(r["fingerprint"], {**r, "status": "not_counted"})
    return out
