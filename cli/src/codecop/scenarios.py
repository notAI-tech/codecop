"""Scenarios: kinds of waste that dashboard and analytics systems fix, detected by rule on every statement CodeCop knows,
each a candidate with evidence, and proved by the single-statement benchmark where a rule (or later the agent) can
write the variant. Local: no database, no agent, no network.

Four scenarios, chosen from common waste in dashboard and analytics products:

  empty_reads    Empty runs that still read. Most runs of the statement return nothing (`no_result_share` from the
                 pull) and the median run, an empty one, still reads a lot. Variants: the key predicates in PREWHERE
                 (rule), a narrow probe before the wide read (rule), fewer columns (agent), and, as evidence only, not
                 re-reading closed buckets (application). Measured on the empty typical run and on the heavy run.
  key_unusable   The key cannot serve the filter, or the time bound is missing. From the parsed predicate: a sorting-key or
                 partition-key column inside a function the key analysis does not see through; a map, JSON or subcolumn
                 lookup compared where a typed key column of the same name exists; a table partitioned or sorted by time
                 read with no bound on that column; and, from the pull, rows read far above rows returned. Variants: the
                 unwrapped predicate (rule, when the wrapper is the identity on the column's type), a skip index, a
                 projection and a re-keyed copy (rule, table-level: their insert side is measured too, writecost.py).
  heavy_columns  Heavy columns read for rows that are not shown, and narrow copies that already exist. A page (ORDER BY ...
                 LIMIT) that reads wide columns for every filtered row: the page picked on the key first (rule). A
                 statement whose columns all exist in a materialized view's target fed from the same table: evidence only,
                 unless the catalog shows lineage, row-preserving SELECT, the same columns and a complete copy.
  count_page     Count next to a page. In one function, a count over the same table and filter as a paged select: one
                 statement with count() OVER () needs the multi-statement benchmark (evidence), totals made optional is a
                 trade-off. A count over a sorted subquery with no LIMIT: the ORDER BY removed (rule, provable).

Every statement text CodeCop knows is read by one rule engine: SQL in code (`sql_from: code`), ORM-translated SQL (`orm`)
and statements production ran (`query_log`, with `located` from the match). A hit on a pulled statement and a hit on the
code text of a call site it is matched to are one candidate. Each candidate is bound to a statement the benchmark can
run (a ranked or observed candidate, or one built here from production's statement, `SB-001`); its rule variants are
added to that statement's variants at bench time, each tagged with the scenario candidate, so its outcome is one of the
four states with a reason (blockers.py). Thresholds are settings under `[scenarios]` in codecop.toml (DEFAULTS).
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import scenario_sql as Q

SCHEMA_VERSION = 1
SCENARIOS = ("empty_reads", "key_unusable", "heavy_columns", "count_page")
LABEL = {"empty_reads": "Empty runs that still read", "key_unusable": "Key not usable, or time bound missing",
         "heavy_columns": "Heavy columns read for rows not shown", "count_page": "Count next to a page"}
RULES = {"empty_reads": ("empty_runs",),
         "key_unusable": ("key_wrapped", "map_lookup", "no_time_bound", "reads_far_above_returns"),
         "heavy_columns": ("wide_before_limit", "wide_in_aggregate_before_limit", "narrow_copy"),
         "count_page": ("count_next_to_page", "count_over_sorted_subquery")}
RULE_SCENARIO = {r: s for s, rules in RULES.items() for r in rules}
PROOFS = ("sandbox", "needs_agent", "evidence_only", "trade_off")
# change -> (what it touches, how CodeCop can prove it)
CHANGES = {
    "filter_first_prewhere": ("query", "sandbox"), "probe_before_wide_read": ("query", "sandbox"),
    "narrow_columns": ("query", "needs_agent"), "skip_closed_buckets": ("application", "evidence_only"),
    "unwrap_key_column": ("query", "sandbox"), "rewrite_wrapped_predicate": ("query", "needs_agent"),
    "compare_typed_column": ("query", "evidence_only"), "add_time_bound": ("query", "needs_agent"),
    "skip_index": ("table", "sandbox"), "projection": ("table", "sandbox"), "sorting_key": ("table", "sandbox"),
    "late_materialization": ("query", "sandbox"), "late_materialization_aggregate": ("query", "needs_agent"),
    "read_narrow_copy": ("query", "evidence_only"), "count_over_window": ("query", "evidence_only"),
    "totals_optional": ("application", "trade_off"), "drop_inner_order": ("query", "sandbox"),
    # PostgreSQL's empty reads: an index that serves the predicate (table-level: its insert side counts), the same cheap
    # existence probe, and the hand-off to the application (poll less, or run on the event that writes the rows)
    "index_for_filter": ("table", "sandbox"), "poll_less_or_on_event": ("application", "evidence_only"),
}
EMPTY_CHANGES = {"clickhouse": ["filter_first_prewhere", "probe_before_wide_read", "narrow_columns", "skip_closed_buckets"],
                 "postgres": ["index_for_filter", "probe_before_wide_read", "poll_less_or_on_event"]}
TABLE_LEVEL = ("skip_index", "projection", "ordering_key")

DEFAULTS = {
    # empty_reads
    "empty_min_share": 0.8,                 # share of runs that return nothing
    "empty_min_runs_per_hour": 6.0,         # a statement run less often is not a poll
    "empty_min_median_bytes": 1_000_000,    # bytes the median (empty) run reads
    # key_unusable
    "far_min_rows_read": 50_000,            # rows read per run
    "far_min_ratio": 100.0,                 # rows read per row returned
    "far_min_marks": 100.0,                 # marks selected per run (when the pull has them)
    "time_bound_min_table_rows": 100_000,   # a table with fewer rows (catalog) is not reported for a missing bound
    "require_static_where": True,           # no rule on a filter that has a run-time part: the bound may be in it
    "map_lookup_requires_key_column": True, # a lookup counts only when the column of that name is in a key or index
    "key_wrapped_requires_parameter": True, # a wrapped key column counts only when compared with a value the caller supplies
    # heavy_columns
    "heavy_min_bytes_per_row": 1024.0,      # a column this wide per row (catalog) is heavy; without sizes: by type
    "copy_min_row_ratio": 0.99,             # a narrow copy is complete when it holds this share of the source's rows
    # count_page
    "count_page_scope": "function",         # function | entry_point
    "count_page_min_table_rows": 100_000,   # pairs on smaller tables (catalog) are dropped
    "count_page_min_filter_overlap": 0.5,   # share of filter columns the two statements have in common
    # variants
    "max_table_variants": 3,                # skip index, projection, re-key: at most this many per candidate
    "build_runnable": True,                 # build a runnable statement from production's text when no candidate exists
    "max_runnable": 40,                     # ... at most this many, heaviest first
}
LIST_DEFAULTS = {
    "skip_roles": ["migration", "script", "tooling"],   # code statements of these roles (inventory) are counted, not candidates
    "order": list(SCENARIOS),               # first fit: each measured byte is counted by the first scenario it fits
    # functions the ClickHouse key analysis sees through (monotonic): a key column inside them still prunes
    # pinned columns that name a scope (a tenant, a project), not one entity: a missing time bound under them reads a range
    "time_bound_scope_columns": ["tenant", "project", "workspace", "org", "organization", "team", "account", "site", "website",
                                 "customer", "subscriber", "gateway", "environment", "env", "cluster", "service", "app", "namespace"],
    "key_safe_functions": ["todate", "todate32", "todatetime", "todatetime64", "tostartofday", "tostartofhour", "tostartofminute",
                           "tostartoffiveminutes", "tostartoftenminutes", "tostartoffifteenminutes", "tostartofmonth",
                           "tostartofquarter", "tostartofyear", "tostartofweek", "tostartofinterval", "tomonday", "toyyyymm",
                           "toyyyymmdd", "toyear", "tounixtimestamp", "tounixtimestamp64milli", "tounixtimestamp64micro",
                           "tounixtimestamp64nano", "torelativedaynum", "torelativehournum", "torelativeminutenum",
                           "torelativemonthnum", "torelativeweeknum", "torelativeyearnum", "tsordstodate", "date", "identity"],
}


def settings_of(config: dict | None) -> dict:
    out = {**DEFAULTS, **{k: list(v) for k, v in LIST_DEFAULTS.items()}}
    for k, v in (config or {}).items():
        if k in DEFAULTS:
            d = DEFAULTS[k]
            if isinstance(d, bool):
                if isinstance(v, bool):
                    out[k] = v
            elif isinstance(d, str):
                if isinstance(v, str) and v in ("function", "entry_point"):
                    out[k] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                out[k] = type(d)(v)
        elif k in LIST_DEFAULTS and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = [x.lower() for x in v] if k in ("key_safe_functions", "time_bound_scope_columns", "skip_roles") else [x for x in v if x in SCENARIOS] or list(SCENARIOS)
    return out


# ---- the statements ------------------------------------------------------------------------------------------------

def _hours_since(since, until) -> float | None:
    """Hours from pg_stat_statements' last reset to the pull: what its cumulative counts cover."""
    try:
        a = datetime.fromisoformat(str(since).replace(" ", "T")[:26].rstrip("+"))
        b = datetime.fromisoformat(str(until).replace(" ", "T")[:26].rstrip("+"))
    except (TypeError, ValueError):
        return None
    h = (b.replace(tzinfo=None) - a.replace(tzinfo=None)).total_seconds() / 3600
    return round(h, 2) if h > 0 else None


def _short(name: str) -> str:
    return str(name or "").replace("`", "").replace('"', "").split(".")[-1]


def _workload_texts(facts, engine: str) -> dict[str, dict]:
    conn = next((w for w in ((facts.workload or {}).get("connections") or {}).values() if w.get("engine") == engine), None)
    if conn is None and getattr(facts, "out_dir", None) is not None:
        from .dbcli import load_workload
        try:
            whole = load_workload(facts.out_dir)
        except (OSError, ValueError):
            whole = {}
        conn = next((w for w in (whole.get("connections") or {}).values() if w.get("engine") == engine), None)
    return {str(q.get("hash")): q for q in (conn or {}).get("queries") or []}


def statements(inventory: dict | None, facts=None, engine: str | None = None) -> list[dict]:
    """Every statement text CodeCop knows, with its two labels and, for a pulled statement, its measured load."""
    out = []
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("is_test") or s.get("statement") != "select" or not (s.get("sql") or "").strip():
            continue
        if s.get("engine") == "mongodb":
            continue            # a MongoDB command (JSON), not SQL: the scenario rules read SQL

        out.append({"ref": f"site:{s.get('id')}", "sql_from": "orm" if s.get("resolution") == "orm" else "code", "located": "site",
                    "engine": s.get("engine") or "", "text": s["sql"], "site_ids": [s.get("id")], "hash": None,
                    "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol"), "role": s.get("role"),
                    "origins": s.get("origins") or [], "tables": [_short(t) for t in s.get("tables") or []], "measured": None,
                    "resolution": s.get("resolution")})
    if facts:
        from .observed import _databases, strip_databases
        databases = _databases(facts.catalog)
        engines = [engine] if engine else list((facts.matchdata.get("engines") or {}))
        for eng in engines:
            m = facts.match(eng) or {}
            texts = _workload_texts(facts, eng)
            total = int((m.get("workload") or {}).get("read_bytes") or 0)
            hours = float(m.get("window_hours") or 0) or None
            since_hours = _hours_since(m.get("since"), (facts.workload or {}).get("generated_at") or (facts.matchdata or {}).get("generated_at")) \
                if hours is None else None
            for q in m.get("queries") or []:
                w = texts.get(str(q.get("hash"))) or {}
                if (w.get("kind") or "select") != "select" or not w.get("text"):
                    continue
                grade = q.get("match") or "none"
                sids = list(q.get("site_ids") or []) if grade in ("exact", "template", "tag", "part") else []
                meas = {k: q.get(k) for k in ("executions", "read_bytes", "read_rows", "rows_read_per_run", "bytes_read_per_run",
                                              "rows_returned_per_run", "no_result_share", "no_read_share", "selected_marks_per_run",
                                              "selected_parts_per_run", "aggregate", "spread") if q.get(k) is not None}
                if eng == "postgres" and meas.get("no_result_share") is None and int(q.get("executions") or 0) > 0 \
                        and q.get("result_rows") is not None:
                    # pg_stat_statements counts rows returned in total, not per run: every run that returned something
                    # returned at least one row, so at least 1 - rows / calls of the runs returned nothing (a lower bound)
                    meas["no_result_share"] = round(max(0.0, 1.0 - int(q["result_rows"]) / int(q["executions"])), 6)
                    meas["no_result_share_basis"] = "at_least"
                    meas["stats_source"] = "pg_stat_statements"
                meas["share_of_read_bytes"] = round(int(q.get("read_bytes") or 0) / total, 6) if total else None
                meas["window_hours"] = hours
                if since_hours:
                    meas["hours_since_reset"] = since_hours      # pg_stat_statements: cumulative since this many hours
                meas["workload_read_bytes"] = total
                out.append({"ref": f"shape:{q.get('hash')}", "sql_from": "query_log", "located": grade, "engine": eng,
                            "text": strip_databases(w["text"], databases), "site_ids": sids, "hash": str(q.get("hash")),
                            "file": None, "line": None, "symbol": None, "tables": sorted({_short(t) for t in q.get("tables") or w.get("tables") or []}),
                            "measured": meas, "possible": list(q.get("site_ids") or []) if grade == "likely" else []})
    return out


# ---- rules --------------------------------------------------------------------------------------------------------

def _fp(*parts) -> str:
    return "scn_" + hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _hit(rule: str, st: dict, table: str | None, evidence: dict, changes: list[str], proof_of: dict | None = None) -> dict:
    return {"rule": rule, "scenario": RULE_SCENARIO[rule], "ref": st["ref"], "table": table, "evidence": evidence,
            "changes": [{"change": c, "touches": CHANGES[c][0], "proof": (proof_of or {}).get(c, CHANGES[c][1])} for c in changes]}


def _median(sp: dict | None, key: str):
    v = (sp or {}).get(key)
    return v[0] if isinstance(v, list) and v else None


def measured_rules(st: dict, cfg: dict) -> list[dict]:
    m = st.get("measured") or {}
    if not m:
        return []
    out = []
    hours = m.get("window_hours") or m.get("hours_since_reset") or 0
    runs = int(m.get("executions") or 0)
    per_hour = runs / hours if hours else None
    share = m.get("no_result_share")
    median_bytes = _median(m.get("spread"), "bytes_read")
    basis = "median" if median_bytes is not None else "mean"
    if median_bytes is None:
        median_bytes = m.get("bytes_read_per_run")
    if share is not None and share >= cfg["empty_min_share"] and (per_hour is None or per_hour >= cfg["empty_min_runs_per_hour"]) \
            and (median_bytes or 0) >= cfg["empty_min_median_bytes"]:
        est = min(share * runs * float(median_bytes or 0), float(m.get("read_bytes") or 0))
        eng = st.get("engine") or "clickhouse"
        out.append(_hit("empty_runs", st, (st.get("tables") or [None])[0], {
            **({"no_result_share_basis": m["no_result_share_basis"]} if m.get("no_result_share_basis") else {}),
            "executions": runs, "runs_per_hour": round(per_hour, 2) if per_hour is not None else None, "no_result_share": share,
            "median_run_bytes": int(median_bytes or 0), "median_basis": basis,
            "empty_runs_bytes_estimate": int(est), "estimate_assumption": (
                "every run that returned nothing read what the median run read; the median run is an empty one when at least "
                "half of the runs return nothing" if basis == "median" else
                "every run that returned nothing read the mean run's bytes (the pull has no spread for this statement)"),
            "read_bytes": int(m.get("read_bytes") or 0), "share_of_read_bytes": m.get("share_of_read_bytes"),
            **({"stats_note": "pg_stat_statements: totals since its last reset, no per-run distribution; the share of empty runs is a "
                              "lower bound (rows returned / calls) and a run's bytes are the mean run's"} if eng == "postgres" else {})},
            EMPTY_CHANGES.get(eng, EMPTY_CHANGES["clickhouse"])))
    rr, ret = float(m.get("rows_read_per_run") or 0), float(m.get("rows_returned_per_run") or 0)
    marks = m.get("selected_marks_per_run")
    if rr >= cfg["far_min_rows_read"] and rr / max(ret, 1.0) >= cfg["far_min_ratio"] and not m.get("aggregate") \
            and (marks is None or marks >= cfg["far_min_marks"]):
        out.append(_hit("reads_far_above_returns", st, (st.get("tables") or [None])[0], {
            "executions": runs, "rows_read_per_run": rr, "rows_returned_per_run": ret, "rows_read_per_row_returned": round(rr / max(ret, 1.0), 1),
            "marks_per_run": marks, "read_bytes": int(m.get("read_bytes") or 0), "share_of_read_bytes": m.get("share_of_read_bytes")},
            ["skip_index", "projection", "sorting_key", "add_time_bound"]))
    return out


def _info(tables: dict, name: str):
    return tables.get(name) or tables.get(name.lower()) or next((t for n, t in tables.items() if n.lower() == name.lower()), None)


def _time_bound_hit(st: dict, rd, info, single: bool, cfg: dict, seen: set, optional: list[str] | None = None) -> dict | None:
    """no_time_bound for one read of a MergeTree table partitioned or keyed by time. `optional`: the optional clauses left
    out of the statement; the hit then says whether one of them can add the bound (it is still the default request's)."""
    eng = st.get("engine") or "clickhouse"
    bounded, tcols = Q.time_bound(rd, info, single, cfg["time_bound_scope_columns"])
    if bounded or eng != "clickhouse" or not re.search(r"MergeTree|merge_tree", info.engine or "", re.I):
        return None
    rows = info.rows
    if rows is not None and rows < cfg["time_bound_min_table_rows"]:
        return None
    key = ("no_time_bound", info.name, id(rd.select))
    if key in seen:
        return None
    seen.add(key)
    extra = {}
    if optional is not None:
        adds = sorted({c for c in tcols if any(re.search(rf"\b{re.escape(c)}\b", h) for h in optional)})
        extra = {"optional_parts": len(optional), "bound_only_when_optional": adds,
                 "why": ("bounded only when an optional filter is set (" + ", ".join(adds) + "); the request without it reads every partition")
                        if adds else "no optional filter of the statement bounds the time column"}
    return _hit("no_time_bound", st, info.name, {"time_columns": tcols, "joined_side": rd.joined, "partition_key": info.partition_expr,
                                                 "sorting_key": info.sorting_expr, "table_rows": rows, "definition": info.source, **extra},
                ["add_time_bound"])


def parsed_rules(st: dict, tables: dict, cfg: dict) -> tuple[list[dict], str | None]:
    """The rules that read the parsed statement. Returns (hits, why nothing could be read) ."""
    eng = st.get("engine") or "clickhouse"
    p = Q.parse(st["text"], eng)
    if not p.ok:
        return [], "unparsed"
    out = []
    rds = Q.reads(p.tree)
    per_select = Counter(id(r.select) for r in rds)
    safe = set(cfg["key_safe_functions"]) if eng == "clickhouse" else set()
    seen = set()
    for rd in rds:
        info = _info(tables, rd.table)
        if info is None:
            continue
        single = per_select[id(rd.select)] == 1
        dyn = Q.dynamic_filter(rd) or p.dropped
        if dyn and cfg["require_static_where"]:
            # the only run-time parts are optional clauses whose text discover kept (a helper that appends each filter
            # under its own `if`): the statement sent with none of them set has no time bound unless the rest has one,
            # and whether an optional part can add one is read from its text
            if p.only_optional_cut and not Q.dynamic_filter(rd):
                hit = _time_bound_hit(st, rd, info, single, cfg, seen, optional=p.cut)
                if hit:
                    out.append(hit)
            continue
        for w in Q.wrapped_key_filters(rd, info, eng, safe, single, cfg["key_wrapped_requires_parameter"]):
            key = ("key_wrapped", info.name, w.column)
            if key in seen:
                continue
            seen.add(key)
            out.append(_hit("key_wrapped", st, info.name, {"column": w.column, "functions": w.functions, "clause": w.clause,
                                                           "in": "sorting key" if w.column in info.key_cols else "partition key",
                                                           "unwrappable": w.unwrap, "why": w.why, "definition": info.source},
                            ["unwrap_key_column" if w.unwrap else "rewrite_wrapped_predicate"]))
        for lk in Q.map_lookup_filters(rd, info, eng, single, cfg["map_lookup_requires_key_column"]):
            key = ("map_lookup", info.name, lk.path)
            if key in seen:
                continue
            seen.add(key)
            out.append(_hit("map_lookup", st, info.name, {"lookup": lk.path, "column": lk.column, "column_in_key": lk.in_key,
                                                          "clause": lk.clause, "definition": info.source}, ["compare_typed_column"]))
        hit = _time_bound_hit(st, rd, info, single, cfg, seen)
        if hit:
            out.append(hit)
    sel = Q.outer_select(p.tree)
    if sel is not None:
        own = [r for r in rds if r.select is sel]
        # a column store reads a column for every row the filter keeps before LIMIT; a row store with an index on the order
        # reads the page's rows only: the heavy-column rules are ClickHouse's
        if eng == "clickhouse" and len(own) == 1 and Q.limit_of(sel) is not None and Q.real_limit(sel) and sel.args.get("order") is not None:
            rd = own[0]
            info = _info(tables, rd.table)
            if info is not None:
                cols, star = Q.selected_columns(sel, rd, info, True)
                if star:
                    cols |= set(info.columns)
                wide = sorted(c for c in cols if info.wide(c, cfg["heavy_min_bytes_per_row"])[0])
                if wide:
                    agg = Q.is_aggregate(sel, eng)
                    heavy_agg = Q.heavy_in_aggregate(sel, rd, info, eng, cfg["heavy_min_bytes_per_row"], True) if agg else []
                    if not agg:
                        out.append(_hit("wide_before_limit", st, info.name, {
                            "wide_columns": wide[:8], "sized_by": sorted({info.wide(c, cfg["heavy_min_bytes_per_row"])[1] for c in wide}),
                            "bytes_per_row": {c: round(info.row_bytes[c]) for c in wide if c in info.row_bytes}, "final": rd.final,
                            "sorting_key": info.sorting_key}, ["late_materialization"]))
                    elif heavy_agg:
                        out.append(_hit("wide_in_aggregate_before_limit", st, info.name, {
                            "wide_columns": heavy_agg[:8], "bytes_per_row": {c: round(info.row_bytes[c]) for c in heavy_agg if c in info.row_bytes}},
                            ["late_materialization_aggregate"]))
        if eng == "clickhouse" and Q.real_limit(sel) and not any(h["rule"] in ("wide_before_limit", "wide_in_aggregate_before_limit") for h in out):
            # a page whose rows come out of an aggregate (in a CTE or a subquery) that carries wide columns through
            # argMax / any / groupArray for every group, before the page keeps a few
            for rd in rds + Q.cte_reads(p.tree):
                info = _info(tables, rd.table)
                if info is None or rd.select is sel or not Q.is_aggregate(rd.select, eng):
                    continue
                heavy_agg = Q.heavy_in_aggregate(rd.select, rd, info, eng, cfg["heavy_min_bytes_per_row"], per_select.get(id(rd.select), 1) <= 1)
                if heavy_agg:
                    out.append(_hit("wide_in_aggregate_before_limit", st, info.name, {
                        "wide_columns": heavy_agg[:8], "bytes_per_row": {c: round(info.row_bytes[c]) for c in heavy_agg if c in info.row_bytes},
                        "inner": True}, ["late_materialization_aggregate"]))
                    break
        if Q.wrapped_count(p.tree, eng):
            if Q.inner_order_without_limit(p.tree):
                out.append(_hit("count_over_sorted_subquery", st, (st.get("tables") or [None])[0], {"inner": "ORDER BY, no LIMIT"},
                                ["drop_inner_order"]))
            elif Q.inner_is_runtime(p.tree):
                out.append(_hit("count_over_sorted_subquery", st, (st.get("tables") or [None])[0],
                                {"inner": "assembled at run time: whether it sorts is not visible in code"},
                                ["drop_inner_order"], {"drop_inner_order": "needs_agent"}))
    return out, None


def narrow_copy_rules(st: dict, tables: dict, catalog_tables: dict, cfg: dict) -> list[dict]:
    """A statement on a wide table whose columns all exist in the target of a materialized view fed from that table.
    Says exactly what the catalog shows and what it does not."""
    if not catalog_tables:
        return []
    eng = st.get("engine") or "clickhouse"
    p = Q.parse(st["text"], eng)
    if not p.ok:
        return []
    out = []
    rds = Q.reads(p.tree)
    per_select = Counter(id(r.select) for r in rds)
    for name in sorted({r.table for r in rds}):
        src = _info(tables, name)
        if src is None or not src.feeds or src.source != "real catalog":
            continue
        used, star = set(), False
        for rd in [r for r in rds if r.table == name]:
            single = per_select[id(rd.select)] == 1
            used |= {c for node in rd.select.iter_expressions() for c in Q.columns_in(node, rd, src, single)}
            if any(isinstance(e_, __import__("sqlglot").exp.Star) for e_ in rd.select.expressions):
                star = True
        if star or not used:
            continue
        for mv_name in src.feeds:
            mv = catalog_tables.get(_short(mv_name)) or {}
            ver = verify_copy(mv, src, catalog_tables, used, cfg)
            if ver is None or not ver["columns_covered"]:
                continue
            out.append(_hit("narrow_copy", st, name, {"copy": ver["target"], "view": _short(mv_name), "verified": ver["verified"],
                                                      "not_verified": ver["not_verified"], "source_rows": src.rows, "copy_rows": ver["target_rows"],
                                                      "columns": sorted(used)[:20]},
                            ["read_narrow_copy"], {"read_narrow_copy": "sandbox" if not ver["not_verified"] else "evidence_only"}))
    return out


def verify_copy(mv: dict, src, catalog_tables: dict, used: set[str], cfg: dict) -> dict | None:
    """What the catalog shows about a materialized view as a copy of `src`: {target, verified[], not_verified[],
    columns_covered, target_rows, select}. The checks: it reads `src` (lineage), its SELECT keeps every row (no WHERE,
    GROUP BY, DISTINCT, LIMIT, JOIN, ARRAY JOIN or aggregate), each column the statement uses is a column of the target
    computed as the same source column, and the target holds at least `copy_min_row_ratio` of the source's rows."""
    from sqlglot import exp
    text = mv.get("create_sql") or ""
    m = re.search(r"\bTO\s+([`\"\w.]+)", text, re.I)
    body = re.search(r"\bAS\s+(SELECT\b.*)$", text, re.I | re.S)
    if not m or not body:
        return None
    target = _short(m.group(1))
    t = catalog_tables.get(target) or {}
    p = Q.parse(body.group(1), "clickhouse")
    verified, not_verified = [], []
    if not p.ok:
        return {"target": target, "verified": [], "not_verified": ["view_select_unparsed"], "columns_covered": False, "target_rows": t.get("rows")}
    sel = Q.outer_select(p.tree)
    froms = {r.table for r in Q.reads(p.tree)}
    (verified if froms == {src.name} else not_verified).append("reads_the_same_table")
    keeps = sel is not None and not any(sel.args.get(k) for k in ("where", "prewhere", "group", "distinct", "limit", "joins", "having")) \
        and not sel.find(exp.Unnest) and not Q.is_aggregate(sel, "clickhouse") and "array join" not in body.group(1).lower()
    (verified if keeps else not_verified).append("keeps_every_row")
    mapping = {}
    for e_ in (sel.expressions if sel is not None else []):
        alias = e_.alias_or_name
        inner = e_.this if isinstance(e_, exp.Alias) else e_
        mapping[alias] = inner.name if isinstance(inner, exp.Column) else None
    target_cols = {c["name"] for c in t.get("columns") or []}
    same = [c for c in used if c in target_cols and (mapping.get(c) == c or (not mapping and c in target_cols))]
    covered = len(same) == len(used)
    (verified if covered else not_verified).append("same_columns")
    rows_src, rows_t = int(src.rows or 0), int(t.get("rows") or 0)
    (verified if rows_src and rows_t >= rows_src * cfg["copy_min_row_ratio"] else not_verified).append("complete_copy")
    if src.deduplicating:
        (verified if re.search(r"Replacing", t.get("engine") or "") and t.get("sorting_key") == src.sorting_expr else not_verified).append(
            "same_deduplication")
    any_cover = all(c in target_cols for c in used)
    return {"target": target, "verified": verified, "not_verified": not_verified, "columns_covered": any_cover, "target_rows": rows_t,
            "select": body.group(1)}


def count_page_rules(stmts: list[dict], tables: dict, cfg: dict) -> list[dict]:
    """A count-only statement and a paged statement on the same table, in one function (or under one entry point)."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for st in stmts:
        if st["sql_from"] == "query_log":
            continue
        if cfg["count_page_scope"] == "entry_point":
            for o in st.get("origins") or []:
                if o.get("kind") == "http":
                    groups[("ep", o.get("name"), o.get("file"), o.get("line"))].append(st)
        elif st.get("symbol"):
            groups[("fn", st.get("file"), st.get("symbol"))].append(st)
    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        parsed = []
        for st in members:
            p = Q.parse(st["text"], st.get("engine") or "clickhouse")
            sel = Q.outer_select(p.tree) if p.ok else None
            if sel is None:
                continue
            parsed.append((st, p, sel))
        counts = [(st, p, sel) for st, p, sel in parsed if Q.count_only(sel, st.get("engine") or "") and not Q.wrapped_count(p.tree, st.get("engine") or "")]
        pages = [(st, p, sel) for st, p, sel in parsed if not Q.count_only(sel, st.get("engine") or "") and Q.real_limit(sel)]
        for st, p, sel in counts:
            ctabs = {r.table.lower() for r in Q.reads(p.tree)}
            cf = Q.where_columns(sel)
            for pst, pp, psel in pages:
                ptabs = {r.table.lower() for r in Q.reads(pp.tree)}
                common = ctabs & ptabs
                if not common:
                    continue
                pf = Q.where_columns(psel)
                if bool(cf) != bool(pf):
                    continue
                overlap = len(cf & pf) / max(len(cf | pf), 1) if cf or pf else 1.0
                if overlap < cfg["count_page_min_filter_overlap"]:
                    continue
                rows = [(_info(tables, t).rows if _info(tables, t) else None) for t in common]
                known = [r for r in rows if r is not None]
                if known and max(known) < cfg["count_page_min_table_rows"]:
                    continue
                out.append({**_hit("count_next_to_page", st, sorted(common)[0], {
                    "page_site": pst["site_ids"][0], "page_file": pst.get("file"), "page_line": pst.get("line"),
                    "scope": cfg["count_page_scope"], "filter_overlap": round(overlap, 2), "table_rows": max(known) if known else None,
                    "page_offset": psel.args.get("offset") is not None}, ["count_over_window", "totals_optional"])})
                break
    return out


# ---- candidates ---------------------------------------------------------------------------------------------------

def detect(inventory: dict | None, facts=None, settings: dict | None = None, engine: str | None = None) -> dict:
    """The scenario hits of every statement, merged into candidates, and the accounting of measured bytes. Binding to a
    runnable statement and the variants are added by `bind` (they need rank.json and observed.json)."""
    cfg = settings_of(settings)
    stmts = statements(inventory, facts, engine)
    tables = Q.tables_from_inventory(inventory or {})
    catalog_tables_raw = {}
    if facts:
        for eng in ([engine] if engine else list((facts.matchdata.get("engines") or {})) or ["clickhouse"]):
            tables.update(Q.tables_from_catalog(facts, eng))
            catalog_tables_raw.update(facts.tables(eng))
    hits, unparsed = [], Counter()
    set_aside = Counter()
    skip = set(cfg["skip_roles"])
    # call sites whose own text is fixed SQL: the parsed rules read that text (its literals are literals), not the server's
    # normalized text of the statement matched to it, where every literal is a `?` (`length(key) = 64` looks like a lookup)
    fixed_text = {st["site_ids"][0] for st in stmts if st["sql_from"] != "query_log" and st.get("resolution") in ("literal", "constant", "file")}
    for st in stmts:
        if st["sql_from"] != "query_log" and st.get("role") in skip:
            set_aside[f"role_{st['role']}"] += 1      # code that runs once or only for tooling: counted, not a candidate
            continue
        hits += measured_rules(st, cfg)
        if st["sql_from"] == "query_log" and st["located"] in ("exact", "template") and st["site_ids"] and set(st["site_ids"]) <= fixed_text:
            set_aside["parsed_on_code_text"] += 1
            got, why = [], None
        else:
            got, why = parsed_rules(st, tables, cfg)
        if why:
            unparsed[st["sql_from"]] += 1
        hits += got
        hits += narrow_copy_rules(st, tables, catalog_tables_raw, cfg)
    hits += count_page_rules([st for st in stmts if st["sql_from"] == "query_log" or st.get("role") not in skip], tables, cfg)
    by_ref = {st["ref"]: st for st in stmts}
    # shapes each call site is matched to (exact, template, tag): a site's static hit is also the shape's
    site_to_shapes: dict[str, list[str]] = defaultdict(list)
    for st in stmts:
        if st["sql_from"] == "query_log" and st["located"] in ("exact", "template", "tag"):
            for sid in st["site_ids"]:
                site_to_shapes[sid].append(st["ref"])
    groups: dict[tuple, dict] = {}
    for h in hits:
        st = by_ref[h["ref"]]
        anchor = h["ref"]
        if st["sql_from"] != "query_log":
            shapes = sorted(site_to_shapes.get(st["site_ids"][0], []), key=lambda s: -int((by_ref[s].get("measured") or {}).get("read_bytes") or 0))
            same = [s for s in shapes if any(x["ref"] == s and x["scenario"] == h["scenario"] for x in hits)]
            if same or shapes:
                anchor = (same or shapes)[0]        # the statement production ran from this call site: its measured load
        g = groups.setdefault((h["scenario"], anchor), {"scenario": h["scenario"], "anchor": anchor, "hits": [], "refs": set()})
        g["hits"].append(h)
        g["refs"].add(h["ref"])
    cands = []
    for (scen, anchor), g in groups.items():
        st = by_ref[anchor]
        rules = sorted({h["rule"] for h in g["hits"]}, key=lambda r: RULES[scen].index(r))
        changes, seen = [], set()
        for h in g["hits"]:
            for c in h["changes"]:
                if c["change"] not in seen:
                    seen.add(c["change"])
                    changes.append(dict(c))
        also = sorted({by_ref[r]["site_ids"][0] for r in g["refs"] if r != anchor and by_ref[r]["sql_from"] != "query_log"})
        sites = list(st["site_ids"])
        first = None
        if inventory:
            ids = {s.get("id"): s for s in inventory.get("call_sites") or []}
            first = ids.get(sites[0]) if sites else None
        place = {"file": (first or {}).get("file") or st.get("file"), "line": (first or {}).get("line") or st.get("line"),
                 "symbol": (first or {}).get("symbol") or st.get("symbol")} if (first or st.get("file")) else {}
        cands.append({
            "fingerprint": _fp(scen, st.get("hash") or "", *sorted(sites) if st["sql_from"] != "query_log" or not st.get("hash") else []),
            "scenario": scen, "label": LABEL[scen], "rules": rules,
            "statement": {"ref": anchor, "hash": st.get("hash"), "sql_from": st["sql_from"], "located": st["located"], "engine": st.get("engine"),
                          "site_ids": sites, **place, "tables": st.get("tables") or [], "possible_places": st.get("possible") or []},
            "also_fires_on_code": also,
            "measured": _measured_out(st.get("measured")),
            "evidence": [{"rule": h["rule"], "table": h["table"], **h["evidence"]} for h in g["hits"]],
            "changes": changes, "proof": _proof(changes),
        })
    order = {s: i for i, s in enumerate(cfg["order"])}
    cands.sort(key=lambda c: (-int((c["measured"] or {}).get("read_bytes") or 0), order.get(c["scenario"], 9), c["fingerprint"]))
    for i, c in enumerate(cands, 1):
        c["id"] = f"SC-{i:03d}"
    acc = accounting(cands, stmts, cfg)
    by_src = Counter(st["sql_from"] for st in stmts)
    summary = {"statements": dict(by_src), "unparsed": dict(unparsed), "set_aside": dict(set_aside), "candidates": len(cands),
               "by_scenario": {s: sum(1 for c in cands if c["scenario"] == s) for s in SCENARIOS},
               "by_rule": dict(Counter(r for c in cands for r in c["rules"])),
               "by_proof": dict(Counter(c["proof"] for c in cands)),
               "empty_runs_bytes_estimate": sum(int(e.get("empty_runs_bytes_estimate") or 0) for c in cands for e in c["evidence"]
                                                if e["rule"] == "empty_runs")}
    return {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "settings": cfg, "summary": summary, "accounting": acc, "candidates": cands}


def _measured_out(m: dict | None) -> dict | None:
    if not m:
        return None
    return {k: m.get(k) for k in ("executions", "read_bytes", "share_of_read_bytes", "window_hours", "rows_read_per_run",
                                  "rows_returned_per_run", "bytes_read_per_run", "no_result_share", "no_result_share_basis",
                                  "stats_source", "hours_since_reset", "selected_marks_per_run") if m.get(k) is not None}


def _proof(changes: list[dict]) -> str:
    got = {c["proof"] for c in changes}
    for p in PROOFS:
        if p in got:
            return p
    return "evidence_only"


def accounting(cands: list[dict], stmts: list[dict], cfg: dict) -> list[dict]:
    """Per engine: every measured byte counted once by the first scenario it fits (`order`), what each scenario fits
    with overlaps, and the pairwise overlap in bytes."""
    out = []
    shapes = [st for st in stmts if st["sql_from"] == "query_log" and st.get("measured")]
    for eng in sorted({st["engine"] for st in shapes}):
        mine = [st for st in shapes if st["engine"] == eng]
        fits: dict[str, set[str]] = defaultdict(set)
        site_scen: dict[str, set[str]] = defaultdict(set)
        for c in cands:
            if c["statement"]["sql_from"] == "query_log" and c["statement"]["engine"] == eng:
                fits[c["statement"]["ref"]].add(c["scenario"])
            elif c["statement"]["sql_from"] != "query_log":
                for sid in c["statement"]["site_ids"]:
                    site_scen[sid].add(c["scenario"])
        for st in mine:
            if st["located"] in ("exact", "template", "tag"):
                for sid in st["site_ids"]:
                    fits[st["ref"]] |= site_scen.get(sid, set())
        in_shapes = sum(int(st["measured"].get("read_bytes") or 0) for st in mine)
        # shares are of every byte the workload read in the window (the pull's total), so they compare with the patterns'
        total = max(next((int(st["measured"].get("workload_read_bytes") or 0) for st in mine), 0), in_shapes)
        first: dict[str, list] = defaultdict(lambda: [0, 0, 0])
        fit_bytes: dict[str, list] = defaultdict(lambda: [0, 0, 0])
        overlap = {a: {b: 0 for b in cfg["order"]} for a in cfg["order"]}
        for st in mine:
            b, n = int(st["measured"].get("read_bytes") or 0), int(st["measured"].get("executions") or 0)
            got = [s for s in cfg["order"] if s in fits.get(st["ref"], set())]
            k = got[0] if got else "none"
            first[k][0] += 1
            first[k][1] += n
            first[k][2] += b
            for s in got:
                fit_bytes[s][0] += 1
                fit_bytes[s][1] += n
                fit_bytes[s][2] += b
                for t in got:
                    overlap[s][t] += b
        rows = [{"scenario": s, "shapes": first[s][0], "executions": first[s][1], "read_bytes": first[s][2],
                 "share_of_read_bytes": round(first[s][2] / total, 6) if total else None,
                 "fits": {"shapes": fit_bytes[s][0], "read_bytes": fit_bytes[s][2], "share_of_read_bytes": round(fit_bytes[s][2] / total, 6) if total else None}}
                for s in list(cfg["order"]) + ["none"] if s in first or s in fit_bytes]
        out.append({"engine": eng, "window_hours": next((st["measured"].get("window_hours") for st in mine), None), "shapes": len(mine),
                    "read_bytes_total": total, "read_bytes_in_shapes": in_shapes,
                    "note": "statements that are reads with a text in the pull; shares are of every byte read in the window", "first_fit": rows,
                    "overlap_bytes": {a: {b: v for b, v in row.items() if v} for a, row in overlap.items() if any(row.values())}})
    return out
