"""Why a ranked query did not end with a verified improvement: one state, one reason code, and the numbers behind it.

Every query the agent was shown ends in exactly one of four states:

  fixed            a variant read meaningfully less and was shown to return the same rows (verdict `win`)
  blocked          measured, and no query-level change with the same results reads less. `blockers[]` says what in a
                   table stands in the way, only where the engine's own output shows it (EXPLAIN granules or the plan's
                   scan nodes, read against the table's rows, and the key or indexes from the definition)
  not_judged       could not be judged: CodeCop could not see or run it (SQL assembled at run time, a table the sandbox
                   could not load, a baseline the server refused, parameters that match no rows, sameness not shown)
  nothing_to_gain  the agent judged it not worth a benchmark (small table, already cheap, same as another, one-off,
                   behind a cache), or the sandbox measured it at the engine's floor

"Blocked" and "could not be judged" are kept apart because different people remove them: a table change against
setting CodeCop up. A reason is a code from the fixed vocabulary below, never prose; what proves it is in `evidence`
as numbers and codes. Where the stored data can not say why, the code says so (`rejected_other`, `agent_no_answer`).

Computed from the stage files only, so `codecop report` recomputes it for an out dir of any age. No agent, no network.
Thresholds are settings under `[blockers]` in codecop.toml (DEFAULTS).
"""

from __future__ import annotations

import re
from collections import Counter

SCHEMA_VERSION = 1
STATES = ("fixed", "blocked", "not_judged", "nothing_to_gain")
REASONS = {
    "fixed": ("verified",),
    "blocked": ("no_variant_reads_less", "fix_changes_results", "fix_results_differ", "no_variant_proposed", "heavy_by_count",
                # measured, and the agent was never asked for its fix: the plan left it out for budget, or a free pass (fixasked.py)
                "fix_not_asked",
                "fix_costs_inserts", "insert_cost_near_limit", "fix_costs_memory", "fix_costs_cpu", "resource_cost_near_limit",
                # the review (sceptic.py): a branch or fragment was not measured, or the fix removes what the code states it needs
                "review_fix_not_proven"),
    "not_judged": ("assembled_needs_pull", "assembled_not_seen", "assembled_shape_rejected", "sql_from_outside_code",
                   "sql_too_long_for_agent", "variants_not_asked", "other_engine", "agent_no_answer", "agent_failed", "budget_reached", "bench_not_run",
                   "sandbox_table_not_loaded", "sandbox_out_of_resources", "sandbox_could_not_run", "sandbox_lost", "internal_error", "parameters_match_no_rows", "sameness_not_shown",
                   "sandbox_unlike_production", "insert_cost_not_measured", "evidence_only", "not_a_candidate", "join_not_asked",
                   "engine_not_benchmarkable", "definition_incomplete", "table_definition_inferred", "read_inside_its_window", "baseline_timed_out", "time_budget",
                   # reads less with an index of range columns only, while the statement's own narrowing filter is on another
                   # (joined) table: the gain depends on how many tenants share the range (worth.py), doubtful, never Fixed
                   "index_ignores_other_filters",
                   # measured, and the review that must pass before it is called proven did not run or did not finish
                   "measured_not_reviewed", "needs_production_fact"),
    "nothing_to_gain": ("small_table", "already_cheap", "same_as_another", "one_off", "cached", "already_cheap_measured", "rejected_other",
                        "no_cheaper_form",      # a flagged statement the agent says has no cheaper same-output form (askflags.py)
                        # verified in the sandbox, and not a fix worth doing (worth.py): negligible at the size the table
                        # plausibly reaches, or an index the repository already has
                        "negligible_gain", "already_indexed",
                        # ... or a small saving on rare paths only (startup, migrations, CLI, admin, cleanup jobs: rarepath.py)
                        "rare_path",
                        # no form returns the same rows reading less: the key serves every filter, or the review found none
                        "no_cheaper_same_output",
                        # measured, and set aside by the review: not a problem here (sceptic.py)
                        "review_not_a_finding"),
}
BLOCKERS = ("key_not_usable", "join_side_unfiltered", "dedup_read_required", "full_partition_range_read", "heavy_by_count", "no_fix_found")
# what removes each kind of blocker, for grouping; never a suggestion of a specific change
REMOVED_BY = {"key_not_usable": ["table_key", "projection", "index"], "join_side_unfiltered": ["table_key", "projection", "index", "query"],
              "dedup_read_required": ["schema", "application"], "full_partition_range_read": ["partition_key", "query"],
              "heavy_by_count": ["application"], "no_fix_found": []}
# the agent's rejection codes (prompts/rank.md)
REJECTION = {"small_table": ("nothing_to_gain", "small_table"), "already_cheap": ("nothing_to_gain", "already_cheap"),
             "duplicate": ("nothing_to_gain", "same_as_another"), "one_off": ("nothing_to_gain", "one_off"),
             "cached": ("nothing_to_gain", "cached"), "unresolved_sql": ("not_judged", "assembled_needs_pull"),
             "other_engine": ("not_judged", "other_engine")}
# `sql_assembled_at_run_time` (one code for every SQL the agent could not resolve) is split by what the run knows about the
# statement. Each reason names one next step, as a code (the console words it):
ASSEMBLED = ("assembled_needs_pull", "assembled_not_seen", "assembled_shape_rejected", "sql_from_outside_code", "sql_too_long_for_agent")
LEGACY_ASSEMBLED = "sql_assembled_at_run_time"      # what outcomes stored before the split say; read, never written
NEXT_STEP = {
    "assembled_needs_pull": "connect_read_only_pull",        # the statement is then read from the query log
    "assembled_not_seen": "longer_window_or_add_tag",        # it did not run in the window, or runs as a shape CodeCop can not tie to it
    "assembled_shape_rejected": "none_codecop_side",            # the observed shape could not be made runnable: CodeCop's defect to count
    "sql_from_outside_code": "nothing_at_this_site",         # a generic executor, a console, stored SQL
    "sql_too_long_for_agent": "raise_rank_max_sql_chars",    # the prompt cut the statement: rank.max_sql_chars
}
# A statement production ran, benchmarked as it ran (observed.py): nobody has been asked for a faster variant of it yet.
# Its next step is the paid one: `codecop rank --observed-variants`.
VARIANTS_NEXT_STEP = "ask_agent_for_variants"
# A join statement CodeCop flagged (joins.py) that no candidate carries: CodeCop wrote no variant it could prove, and no agent has
# been asked about its join yet. Its next step is the paid one: `codecop rank --focus join`.
JOIN_NEXT_STEP = "ask_agent_for_join_variants"
# Where a candidate's SQL comes from (observed.SQL_FROM): a verified win on SQL nobody saw running is counted apart and never
# as production load saved.
ASSEMBLED_SQL = ("code_variants", "agent")
# What a SQL text of a call site is made of (inventory `resolution`) when it does not come from the code at all.
OUTSIDE_CODE = ("parameter",)
# rejected as cheap by the agent, but the measured load says otherwise: these become `heavy_by_count`
CHEAP_CODES = ("small_table", "already_cheap")

DEFAULTS = {
    # a table counts as read whole when a query reads at least this share of its granules (ClickHouse) or rows
    # (PostgreSQL) in the sandbox
    "full_read_share": 0.5,
    # a read that reads at most this many rows per row it returns (and a few rows over) is at its floor: no access path
    # returns those rows reading fewer. "Nothing to gain, measured", not "needs another fix"
    "read_per_returned_floor": 2.0,
    "read_floor_slack_rows": 64,
    # a query the agent called cheap whose measured share of all bytes read in the workload window is at least this
    # is "cheap per run, heavy in total"
    "heavy_share_of_read_bytes": 0.01,
    # the agent's "nothing to gain" (small table, already cheap, one-off) is confirmed by the real catalog when every table
    # the query reads has at most this many rows there (basis `catalog`); otherwise it stands on the agent's word alone
    # (basis `agent`), counted apart in the roll-up
    "confirm_small_table_max_rows": 10_000,
    # ... and a small_table claim is disputed when a table it reads has at least this many rows in the real catalog
    "dispute_small_table_min_rows": 1_000_000,
    # a verified win is a "Low value fix" (worth.py, reason negligible_gain) when it saves under this many milliseconds
    # per run at the size its largest table plausibly reaches (the real catalog's rows, else the profile's estimate; the
    # saving at the largest scale carried there along the baseline's measured growth): sub-millisecond by default. The
    # same number for every source of a verified win (statements, the index advisor, loops, write batches, shapes) ...
    "negligible_saved_ms": 1.0,
    # a verified loop batch whose item count nothing states is judged at this plausible count (a per-call collection:
    # an order's lines, a page): under negligible_saved_ms there it is set aside, never put to the owner (loopworth.py)
    "loop_plausible_items": 10,
    # a loop whose item count the code bounds (a literal or constant list, a LIMIT, every loop around it bounded too) at
    # most this many is small: its "needs another fix" is low value, set aside with what the code shows (loopcount.py)
    "loop_small_items": 100,
    # ... and above that floor it is worth doing only when it saves at least this share of the estimated database time of
    # an endpoint that runs it, or that endpoint is among the repository's slowest (this share of the endpoints, by that
    # time); estimated from the sandbox without production data ("est."), production's time per run when pulled
    # (endpointworth.py)
    "worth_endpoint_share": 0.1,
    "worth_slowest_share": 0.1,
    # ... or when the variant still reads more than this share of the baseline's rows and takes more than this share
    # of its time (a constant-factor gain)
    "negligible_kept_share": 0.6,
    # a saving (and an endpoint's estimated time) is never carried further than this many times the largest measured
    # table's rows, whatever the table's real or estimated size: the size it is carried to is said with it
    "projection_max_factor": 100,
    # a verified saving on rare paths only (rarepath.py: command-line programs, startup, migrations, admin-only routes,
    # cleanup and data-erasure jobs) under this many milliseconds per run is "Low value fix: rare path" (reason
    # rare_path), never counted as a fix
    "rare_path_saved_ms": 100.0,
    # generated data that gives one key (one user, one parent row) more rows than this carries the saving on an assumption:
    # not proven, said with from how many rows per key it matters (precision.py). 0: no limit, the assumption is only said
    "plausible_rows_per_key": 0,
    "rare_path_kinds": ("cli", "main", "migration", "test", "script", "startup"),
    "rare_path_roles": ("migration", "script", "tooling", "test"),
    "rare_path_words": ("admin", "migrat", "preflight", "startup", "bootstrap", "seed", "backfill", "cleanup", "purge", "erase",
                        "gdpr", "data_subject", "datasubject", "retention", "maintenance", "housekeeping", "vacuum"),
    # a statement that only runs on a schedule (the agent's frequency: every N seconds) is negligible when its saving
    # adds up to less than this many seconds a day
    "negligible_scheduled_s_per_day": 10,
    # items a loop is judged at when its collection does not come from a statement CodeCop measured (a parameter, a
    # field, a literal list): the loop benchmark's own item count is a setting, not the loop's
    "loop_assumed_items": 5,
    # the insert-time limit ([bench] insert_cost_max_time_ratio) times this for a busy table and times the next for a
    # quietly written one (worth.write_class): busy at insert_busy_rows rows or more (the real catalog's rows or inserted
    # rows when pulled, else the profile's estimate) or written in a loop, quiet at insert_quiet_rows or fewer or with no
    # insert site. The measured insert ratios of one index spread by about x0.3 between rounds, so the busy factor
    # defaults to no tightening
    "insert_cost_hot_factor": 1.0,
    "insert_cost_rare_factor": 2.0,
    # an index to add (indexadd.py) whose measured insert time is over this many times the table's without it carries a
    # warning; the insert side never moves it out of "Indexes to add"
    "index_insert_warn_ratio": 3.0,
    "insert_busy_rows": 5_000_000,
    "insert_quiet_rows": 1_000_000,
}

DEDUPLICATING = re.compile(r"(Replacing|Collapsing|VersionedCollapsing|Coalescing|Aggregating|Summing)MergeTree", re.I)
CH_ERROR = re.compile(r"Code:\s*(\d+)")
CH_NAME = re.compile(r"\(([A-Z][A-Z0-9_]{2,})\)")
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'|`[^`]*`")
SERVER_STOPPED = "the sandbox server stopped"
# a table that was not built for a reason of CodeCop's own, not the server's
BUILD_CLASSES = (("no data profile", "no_data_profile"), ("the load produced no rows", "load_produced_no_rows"),
                 ("the load kept", "unique_key_kept_few_rows"), ("not built", "not_built"))


def settings_of(config: dict | None) -> dict:
    """The `[blockers]` table of codecop.toml over the defaults. Values that are not numbers (or, for a list setting, a
    list of words) are ignored."""
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
        elif k in DEFAULTS and isinstance(DEFAULTS[k], tuple) and isinstance(v, (list, tuple)):
            out[k] = tuple(str(x) for x in v)
    return out


def short(name: str) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


OUT_OF_RESOURCES = re.compile(r"NOT_ENOUGH_SPACE|No space left on device|DiskFull|could not extend file|MEMORY_LIMIT_EXCEEDED|"
                              r"out of memory|Cannot allocate memory|OOMKilled", re.I)


def out_of_resources(text) -> bool:
    """Whether a sandbox error says its machine ran out of disk or memory (the environment, not the statement or table)."""
    return bool(OUT_OF_RESOURCES.search(str(text or "")))


def error_class(text: str, engine: str = "") -> str:
    """A short class for an error, with no names or values in it, so identical failures group as one line.

    ClickHouse: `clickhouse:<code>` and the exception name when the message carries it. PostgreSQL: the first line
    after ERROR:, quoted names and numbers replaced. CodeCop's own build failures have codes of their own."""
    text = str(text or "")
    low = text.lower()
    if SERVER_STOPPED in low:
        return "server_stopped"
    for marker, code in BUILD_CLASSES:
        if low.startswith(marker):
            return code
    m = CH_ERROR.search(text)
    if m:
        name = CH_NAME.search(text[m.end():])
        return f"clickhouse:{m.group(1)}" + (f":{name.group(1)}" if name else "")
    if "ERROR:" in text:
        first = text.split("ERROR:", 1)[1].strip().splitlines()[0] if text.split("ERROR:", 1)[1].strip() else ""
        first = re.sub(r"\d+", "N", QUOTED.sub("?", first))
        return "postgres:" + " ".join(first.split())[:80]
    if "did not finish within" in low:
        return "timeout"
    return "unknown"


def _ratio(var, base) -> float | None:
    """var / base, rounded; None when there is no finite ratio (a zero baseline)."""
    var, base = float(var or 0), float(base or 0)
    if base > 0:
        return round(var / base, 4)
    return 1.0 if var <= 0 else None


def _mem(m: dict | None) -> int:
    return int((m or {}).get("memory_bytes") or 0)


def _compared_code(compared: str, base_rows: int) -> str:
    """Why sameness was not decided, as a code (bench.Comparison's sentences)."""
    c = (compared or "").lower()
    if base_rows == 0:
        return "baseline_returned_nothing"
    for needle, code in (("changes results by design", "by_design"), ("returned different rows when it was run a second time", "baseline_not_repeatable"),
                         ("only adds an index or projection", "plan_dependent"), ("two order by clauses differ", "order_differs")):
        if needle in c:
            return code
    return "not_compared"


def outcome(state: str, reason: str, source: str, evidence: dict | None = None, blockers: list[dict] | None = None) -> dict:
    """`from`: who decided: `agent` (its rejection code), `sandbox` (a sandbox measurement), `measured` (the real
    workload's measured load), `run` (what the run did or did not do)."""
    out = {"state": state, "reason": reason, "from": source, "evidence": evidence or {}}
    if state == "blocked":
        out["blockers"] = blockers or []
    return out


# ---- reading the engine's own output ------------------------------------------------------------------------------

def ch_reads(explain: str) -> dict[str, dict]:
    """From ClickHouse `EXPLAIN indexes = 1`: per table, granules and parts selected against the total.

    table -> {granules: [selected, total], parts: [selected, total], partition_parts: [selected, total] | None}. The
    total is the first index step's denominator (before any pruning), the selected count the last step's numerator
    (what is read). A table read twice (a self-join, a UNION) adds up. A table with no index steps is left out."""
    reads: list[dict] = []
    current: dict | None = None
    indent = -1
    for line in (explain or "").splitlines():
        stripped = line.strip()
        depth = len(line) - len(line.lstrip())
        m = re.match(r"ReadFromMergeTree\s*\(([^)]*)\)", stripped)
        if m:
            current = {"table": short(m.group(1)), "steps": []}
            indent = depth
            reads.append(current)
            continue
        if current is None or not stripped:
            continue
        if stripped == "Indexes:":          # printed at the read's own depth by some versions
            continue
        if depth <= indent:                 # the next plan step: this read's block is over
            current = None
            continue
        if stripped in ("MinMax", "Partition", "PrimaryKey", "Skip"):
            current["steps"].append({"name": stripped})
            continue
        got = re.match(r"(Parts|Granules):\s*(\d+)/(\d+)", stripped)
        if got and current["steps"]:
            current["steps"][-1][got.group(1).lower()] = [int(got.group(2)), int(got.group(3))]
    tables: dict[str, dict] = {}
    for read in reads:
        steps = [s for s in read["steps"] if "granules" in s]
        if not steps:
            continue
        t = tables.setdefault(read["table"], {"granules": [0, 0], "parts": [0, 0], "partition_parts": None})
        t["granules"][0] += steps[-1]["granules"][0]
        t["granules"][1] += steps[0]["granules"][1]
        if "parts" in steps[-1] and "parts" in steps[0]:
            t["parts"][0] += steps[-1]["parts"][0]
            t["parts"][1] += steps[0]["parts"][1]
        part = next((s for s in read["steps"] if s["name"] == "Partition" and "parts" in s), None) \
            or next((s for s in read["steps"] if s["name"] == "MinMax" and "parts" in s), None)
        if part:
            prev = t["partition_parts"] or [0, 0]
            t["partition_parts"] = [prev[0] + part["parts"][0], prev[1] + part["parts"][1]]
    return tables


def pg_reads(scans: list[dict] | None) -> dict[str, dict]:
    """From the PostgreSQL plan's scan nodes: per relation, rows fetched (kept and removed by filters) and node types."""
    out: dict[str, dict] = {}
    for n in scans or []:
        if not n.get("loops"):
            continue            # a node that never ran read nothing
        t = out.setdefault(short(n.get("relation")), {"rows_fetched": 0, "nodes": []})
        t["rows_fetched"] += int(n.get("rows") or 0)
        if n.get("node") not in t["nodes"]:
            t["nodes"].append(n.get("node"))
    return out


def _read_share(engine: str, table: str, baseline: dict, table_rows: dict[str, int], single: bool) -> dict | None:
    """What one run of the baseline read of one table, as the engine reported it: {share, ...the counts}. None when
    the stored output can not say (no EXPLAIN for the table, no rows known)."""
    if engine == "clickhouse":
        reads = ch_reads(baseline.get("explain") or "")
        r = reads.get(short(table))
        if r and r["granules"][1]:
            out = {"granules_read": r["granules"][0], "granules_total": r["granules"][1],
                   "share": round(r["granules"][0] / r["granules"][1], 4)}
            if r.get("partition_parts"):
                out["partition_parts_read"], out["partition_parts_total"] = r["partition_parts"]
            if r.get("parts") and r["parts"][1]:
                out["parts_total"] = r["parts"][1]      # granules per part: whether a key could have pruned at all here
            return out
        rows = table_rows.get(short(table))
        if single and rows:         # one table: everything the query read came from it
            return {"rows_read": int(baseline.get("read_rows") or 0), "table_rows": rows,
                    "share": round(int(baseline.get("read_rows") or 0) / rows, 4)}
        return None
    reads = pg_reads(baseline.get("scans"))
    r = reads.get(short(table))
    rows = table_rows.get(short(table))
    if r and rows:
        return {"rows_fetched": r["rows_fetched"], "table_rows": rows, "share": round(r["rows_fetched"] / rows, 4), "nodes": r["nodes"]}
    return None


def _final_on(sql: str, table: str) -> bool:
    """The query reads `table` with FINAL (`t FINAL`, `t AS x FINAL`, `db.t x FINAL`)."""
    name = re.escape(short(table))
    return bool(re.search(rf"[`\"]?\b{name}\b[`\"]?\s+(?:AS\s+)?(?:(?!FINAL\b|WHERE\b|PREWHERE\b|JOIN\b|ON\b|GROUP\b|ORDER\b|LIMIT\b)\w+\s+)?FINAL\b",
                          sql or "", re.I))


def _wanted_prefix(filters: list[dict]) -> list[str]:
    """Equality (and IN) columns, then the first range column: a key prefix that would serve these filters."""
    eq = [f["column"] for f in filters if f.get("op") in ("eq", "in")]
    rng = [f["column"] for f in filters if f.get("op") == "range" and f["column"] not in eq]
    return eq + rng[:1]


def table_blockers(engine: str, cand: dict, access: list[dict], baseline: dict, table_rows: dict[str, int],
                   variants: list[dict], definitions: dict[str, dict], settings: dict, bounded: list | None = None) -> list[dict]:
    """The table-level evidence for a blocked query. Each entry: {code, table, columns?, ..., read{...}, from, definition}.

    Only what the stored output proves: the access analysis (computed from the definition and the SQL) says the key or
    no index can serve the filters, and the engine's own count says the read covered at least `full_read_share` of
    the table. `definition` says where the definition came from: an assembled one makes the claim only as right as it."""
    out: list[dict] = []
    full = settings["full_read_share"]
    tables = cand.get("tables") or []
    for a in access:
        name = a.get("table") or ""
        d = definitions.get(short(name)) or {}
        # a repository definition completed with columns its statements read keeps the repository's key, engine and
        # partition: only one assembled from the statements alone (from_usage) is "inferred"
        source = "real catalog" if d.get("source") == "real catalog" else "inferred_from_statements" if d.get("from_usage") \
            else "repository" if d.get("inferred_from") else "assembled" if d.get("inferred") else "repository"
        read = _read_share(engine, name, baseline, table_rows, len(tables) == 1)
        if read is None:
            continue
        whole = read["share"] >= full
        filters = [f for f in a.get("filters") or [] if f.get("op") != "join"]
        base = {"table": name, "read": read, "from": "computed", "definition": source}
        if filters and whole and not any(f.get("key") == "used" for f in filters):
            entry = {"code": "key_not_usable", **base, "columns": [f["column"] for f in filters],
                     "filter_keys": {f["column"]: f.get("key") for f in filters}, "wanted_key_prefix": _wanted_prefix(filters)}
            if engine == "clickhouse":
                entry["key"] = list(a.get("order_by") or [])
            else:
                entry["indexes"] = [ix.get("name") for ix in a.get("indexes") or []]
            out.append(entry)
        elif not filters and whole and len(tables) > 1:
            out.append({"code": "join_side_unfiltered", **base})
        if engine == "clickhouse":
            # the statement bounds the table's partition (a time window): every partition read is the span of the
            # sandbox's generated rows, all inside the window, not the statement's; FINAL there reads the bounded part
            part_cols = {w.lower() for w in re.findall(r"[A-Za-z_]\w*", a.get("partition_by") or "")}
            in_window = any(f.get("key") == "partition" or (f.get("key") == "used" and str(f.get("column") or "").lower() in part_cols)
                            for f in filters)
            # read once: a table read twice (two CTEs, a self join) may bound one read and not the other
            once = len(re.findall(rf"(?<![\w.]){re.escape(short(name))}(?!\w)", cand.get("baseline_sql") or "", re.I)) <= 1
            if in_window and once and whole and bounded is not None and not any(b["table"] == name for b in out):
                bounded.append(name)
                continue
            if whole and DEDUPLICATING.search(a.get("engine") or "") and _final_on(cand.get("baseline_sql") or "", name):
                # confirmed when a variant that reads the table without FINAL returned other rows
                confirmed = any(v.get("results_match") is False and v.get("sql") and not _final_on(v["sql"], name) for v in variants)
                out.append({"code": "dedup_read_required", **base, "engine": a.get("engine"), "confirmed": confirmed})
            parts = (read.get("partition_parts_read"), read.get("partition_parts_total"))
            if a.get("partition_by") and parts[1] and parts[1] > 1 and parts[0] == parts[1]:
                out.append({"code": "full_partition_range_read", **base, "partition_by": a["partition_by"]})
    for b in out:
        b["removed_by"] = REMOVED_BY[b["code"]]
    return out


DEFINITION_INFERRED = "table_definition_inferred"
WINDOW_SPAN = "read_inside_its_window"
NO_FIX_YET = ("no_variant_proposed", "no_variant_reads_less")
# nothing_to_gain: no form of the statement returns the same rows reading less (its key already serves every filter,
# or the review of the code found none: sceptic.py)
NO_CHEAPER = "no_cheaper_same_output"


def _read_by_its_key(access: list[dict]) -> list[dict]:
    """[{table, columns}] when every table the statement reads has filters and each of them is served by the table's
    key or an index (access.py's `used`): a time range served only by the partition, a key column after a gap, or a
    filter no key serves leaves rows a key could skip, so [] then."""
    out = []
    for a in access or []:
        filters = [f for f in a.get("filters") or [] if f.get("op") != "join"]
        if not filters or any(f.get("key") != "used" for f in filters):
            return []
        out.append({"table": a.get("table"), "columns": [f.get("column") for f in filters]})
    return out
# blockers that hold whatever the table's key, engine or partition is (read off the statement and the run)
DEFINITION_FREE = ("join_side_unfiltered",)


def inferred_only(cand: dict, access: list[dict], blockers: list[dict], definitions: dict[str, dict]) -> list[str]:
    """The tables whose inferred definitions are all a "no fix yet" problem rests on: every table the statement reads has a
    definition inferred from statements, and no blocker that holds without the definition was found. [] otherwise."""
    names = [a.get("table") or "" for a in access if a.get("table")] or [t for t in cand.get("tables") or [] if t]
    if not names:
        return []
    inferred = [n for n in names if (definitions.get(short(n)) or {}).get("from_usage")]
    if len(inferred) < len(names) or any(b.get("code") in DEFINITION_FREE for b in blockers or []):
        return []
    return inferred


# ---- one candidate --------------------------------------------------------------------------------------------------

def candidate_outcome(engine: str, cand: dict, record: dict | None, variants: list[dict], access: list[dict],
                      table_rows: dict[str, int], definitions: dict[str, dict], settings: dict,
                      floors: tuple[int, int] = (0, 0), load: dict | None = None, benched: bool = True) -> dict:
    if record is not None and record.get("timed_out") and not record.get("judged_at"):
        # the baseline hit the time limit at every scale it was run at: a fact, with the rows it timed out at
        out = outcome("not_judged", "baseline_timed_out", "sandbox", {"timed_out": record["timed_out"]})
    elif isinstance(cand.get("write"), dict):
        from . import writes      # a write statement: its own floor and the same-final-state rule (writes.outcome)
        out = writes.outcome(engine, cand, record, variants, settings, floors, benched, definitions)
    else:
        out = _candidate_outcome(engine, cand, record, variants, access, table_rows, definitions, settings, floors, load, benched)
        if record is not None and record.get("timed_out"):
            # judged where the baseline finished; that it timed out at the largest scale is part of the outcome
            out.setdefault("evidence", {})["timed_out"] = record["timed_out"]
            out["evidence"]["judged_at"] = record.get("judged_at")
    if cand.get("sql_from"):
        out["sql_from"] = cand["sql_from"]
    return out


def _candidate_outcome(engine: str, cand: dict, record: dict | None, variants: list[dict], access: list[dict],
                       table_rows: dict[str, int], definitions: dict[str, dict], settings: dict,
                       floors: tuple[int, int] = (0, 0), load: dict | None = None, benched: bool = True) -> dict:
    """The outcome of one benchmarked candidate.

    `record`: the bench record at the largest scale ({baseline, variants, not_benchmarked, fidelity, ...}); None when
    the candidate is not in bench.json. `variants`: normalized, one per proposed variant:
    {kind, verdict, same_results, results_match, compared, sql, reason, var}. `floors`: the engine's (bytes, rows) below
    which a baseline is already cheap (bench.verdict). `load`: the measured production load of the call site, if any."""
    if not benched or record is None:
        return outcome("not_judged", "bench_not_run", "run")
    nb = record.get("not_benchmarked")
    if nb and nb.get("reason") == "time_budget":
        # the scan's time budget was reached before it (benchorder.py): measured later, by the same scan or --continue
        return outcome("not_judged", "time_budget", "run", {"detail": nb.get("detail", "")[:300],
                                                             "next_step": "continue: codecop scan --continue"})
    if nb and nb.get("reason") == "sandbox_lost":
        return outcome("not_judged", "sandbox_lost", "sandbox", {"detail": nb.get("detail", "")[:300]})
    if nb and nb.get("reason") == RUNTIME_TEXT:
        return outcome("not_judged", RUNTIME_TEXT, "run", {"detail": nb.get("detail", "")[:400]})
    if nb and nb.get("reason") == "definition_incomplete":
        return outcome("not_judged", "definition_incomplete", "run", {"detail": nb.get("detail", "")[:400]})
    if nb and any(out_of_resources(t.get("error")) for t in nb.get("tables") or []):
        # the sandbox's machine ran out of disk or memory: an environment failure, not the table's definition or profile
        return outcome("not_judged", "sandbox_out_of_resources", "sandbox",
                       {"tables": [{"table": t.get("table"), "error_class": error_class(t.get("error"), engine)} for t in nb.get("tables") or []]})
    if nb:
        return outcome("not_judged", "sandbox_table_not_loaded", "sandbox",
                       {"tables": [{"table": t.get("table"), "error_class": error_class(t.get("error"), engine)} for t in nb.get("tables") or []]})
    if record.get("internal_error"):
        return outcome("not_judged", "internal_error", "run", {"error_id": record["internal_error"]})
    base = record.get("baseline") or {}
    if not base.get("ok"):
        return outcome("not_judged", "sandbox_could_not_run", "sandbox",
                       {"stage": "baseline", "error_class": "server_stopped" if record.get("sandbox_restarted") else error_class(base.get("error"), engine)})
    measured = {"read_rows": int(base.get("read_rows") or 0), "read_bytes": int(base.get("read_bytes") or 0),
                "result_rows": int(base.get("result_rows") or 0), "memory_bytes": _mem(base)}
    if base.get("keys_examined") is not None:
        measured["keys_examined"] = int(base.get("keys_examined") or 0)     # MongoDB: documents and keys examined both count
    fid = record.get("fidelity") or {}
    if fid.get("grade"):
        measured["fidelity"] = fid["grade"]
    # read no row: nothing was measured. An aggregate over nothing still returns its one row (`count(*)` = 0) and on
    # PostgreSQL an index probe that finds nothing still touches a page or two, so neither the bytes nor the rows
    # returned say otherwise: a count whose values matched no generated row was "already cheap" before
    # SQLite counts page accesses even for unsuccessful index lookups. An intentional miss
    # alongside a populated control (nomatch.py) is still useful evidence.
    # A run made to match nothing (nomatch.py) that walked an index end to end fetched no row and paid in pages: it read
    read_nothing = measured["read_rows"] == 0 and not measured.get("keys_examined") and not (engine == "sqlite" and int(base.get("pages") or 0) > 0) \
        and not (record.get("no_match_run") and measured["read_bytes"] > 0)
    if engine == "sqlite" and (base.get("result_rows") == 0 or base.get("matched_inputs") == 0) and not record.get("no_match_run") and not fid:
        read_nothing = True
    matched = record.get("matched_run") or {}
    if read_nothing and int(matched.get("result_rows") or 0) > 0 and matched.get("read_rows") is not None:
        # the drawn values met on no row, values from one row the statement returns did (matchrow): judged on that run
        measured = {**measured, "read_rows": int(matched["read_rows"]), "read_bytes": int(matched.get("read_bytes") or 0),
                    "result_rows": int(matched["result_rows"]), "measured_on": "matched_run"}
        base = {**base, **{k: measured[k] for k in ("read_rows", "read_bytes", "result_rows")}}
        if engine == "sqlite":
            base["pages"] = int(matched.get("pages") or 0)
        read_nothing = measured["read_rows"] == 0 and not (engine == "sqlite" and base["pages"] > 0)
    if read_nothing and not [t for t in cand.get("tables") or [] if t]:
        # reads no table of the application (pg_advisory_lock(...), system.tables): it ran, and there is no data to read
        return outcome("nothing_to_gain", "already_cheap_measured", "sandbox", {**measured, "reads_no_table": True})
    if read_nothing:
        return outcome("not_judged", "parameters_match_no_rows", "sandbox",
                       {**measured, **({"no_row_satisfies": record["no_row_satisfies"]} if record.get("no_row_satisfies") else {})})
    if record.get("parameters_match_no_rows"):
        # rows were read, none matched, and production's typical run returns rows: no verdict on the query can come from it
        return outcome("not_judged", "parameters_match_no_rows", "sandbox", {**measured, **record["parameters_match_no_rows"]})
    wins = [v for v in variants if v["verdict"] == "win"]
    if wins:
        ok, costly, unmeasured = insert_cost_rule(wins, settings, engine)
        fine, heavy_on = resource_cost_rule(ok)
        if ok and not fine:
            # read less and verified, but holds or burns more than a limit (resources.judge): a trade-off, never fixed
            best = _best(heavy_on, measured)
            judged = (best.get("resources") or {}).get("judged") or {}
            reason = "fix_costs_memory" if judged.get("memory") == "over" else "fix_costs_cpu" if judged.get("cpu") == "over" \
                else "resource_cost_near_limit"
            return outcome("blocked", reason, "sandbox", {**measured, "kind": best["kind"], **_ratios(best, measured), **_insert_evidence(best),
                                                         **_resource_evidence(best), "trade_off": True},
                           [{"code": "no_fix_found", "table": None, "read": {k: measured[k] for k in ("read_rows", "result_rows")},
                             "from": "computed", "removed_by": REMOVED_BY["no_fix_found"]}])
        ok = fine
        if ok:
            best = _best(ok, measured)
            return outcome("fixed", "verified", "sandbox", {**measured, "kind": best["kind"], **_ratios(best, measured), **_insert_evidence(best),
                                                             **_other_run(best), **unlike_production(record)})
        if costly:
            best = _best(costly, measured)
            near = bool((best.get("insert_cost") or {}).get("near_limit"))
            return outcome("blocked", "insert_cost_near_limit" if near else "fix_costs_inserts", "sandbox", {**measured, "kind": best["kind"], **_ratios(best, measured),
                                                                       **_insert_evidence(best), "trade_off": True},
                           [{"code": "no_fix_found", "table": None, "read": {k: measured[k] for k in ("read_rows", "result_rows")},
                             "from": "computed", "removed_by": REMOVED_BY["no_fix_found"]}])
        best = _best(unmeasured, measured)
        return outcome("not_judged", "insert_cost_not_measured", "sandbox", {**measured, "kind": best["kind"], **_ratios(best, measured),
                                                                              **_insert_evidence(best)})
    heavy = _heavy(load, settings)
    floor_bytes, floor_rows = floors
    marks = int(base.get("selected_marks") or 0)
    cheap = None
    # a table the byte budget capped (sizecap.py): the floor is judged at the size the table would have had, its reads
    # projected by the rows it was not given; a statement is never "already cheap" only because its table was cut
    grow = max(float(record.get("byte_capped_factor") or 1.0), 1.0)
    if floor_bytes and measured["read_bytes"] * grow <= floor_bytes and measured["read_rows"] * grow <= floor_rows:
        cheap = {**measured, "floor_bytes": floor_bytes, "floor_rows": floor_rows,
                 **({"projected_to_uncapped": round(grow, 3)} if grow > 1.0 else {})}
    elif engine != "sqlite" and measured["result_rows"] > 0 and 0 < max(measured["read_rows"], measured.get("keys_examined", 0)) <= measured["result_rows"] * float(
            (settings or {}).get("read_per_returned_floor", DEFAULTS["read_per_returned_floor"])) + float(
            (settings or {}).get("read_floor_slack_rows", DEFAULTS["read_floor_slack_rows"])):
        # reads about what it returns (151 read for 151 returned): no index or key returns those rows reading fewer
        cheap = {**measured, "reads_what_it_returns": True}
    elif _counts_what_it_reads(engine, cand, base):
        # a count whose scans kept every row they fetched (a page's total): the rows read are the rows counted, so
        # neither an index nor a rewrite returns the same number reading fewer; how often it runs still decides (heavy)
        cheap = {**measured, "counts_what_it_reads": True}
    elif engine == "clickhouse" and 0 < marks <= max(len(cand.get("tables") or []), 1):
        # ClickHouse reads whole granules: one granule of each table is the least any query can read of it
        # (SelectedMarks of the run, from the server's query log)
        cheap = {**measured, "selected_marks": marks, "total_marks": int(base.get("total_marks") or 0),
                 "tables_read": len(cand.get("tables") or [])}
    if cheap is not None:
        if heavy:
            return outcome("blocked", "heavy_by_count", "measured", {**cheap, **heavy},
                           [{"code": "heavy_by_count", "table": None, "read": heavy, "from": "measured", "removed_by": REMOVED_BY["heavy_by_count"]}])
        if fid.get("grade") == "off":
            return outcome("not_judged", "sandbox_unlike_production", "sandbox", {**cheap, "ratios": fid.get("ratios") or {}})
        if cand.get("client_cap") and measured["result_rows"] >= int(cand["client_cap"]):
            # the client cut the read at its row cap (shapes/capped.py): it reads what it returns because it returns part
            return outcome("not_judged", "needs_production_fact", "sandbox", {**cheap, "client_cap": int(cand["client_cap"])})
        return outcome("nothing_to_gain", "already_cheap_measured", "sandbox", cheap)
    tally = dict(Counter(v["verdict"] for v in variants))
    evidence = {**measured, "variants": len(variants), "verdicts": tally}
    # read less, and were not shown to return the same rows: whether a fix exists is not known
    undecided = [v for v in variants if v["verdict"] == "mixed" and v.get("same_results", True) and _reads_less(engine, v, measured)
                 and (v.get("results_match") is None or measured["result_rows"] == 0)]
    if undecided:
        v = undecided[0]
        return outcome("not_judged", "sameness_not_shown", "sandbox",
                       {**evidence, "kind": v["kind"], "why": _compared_code(v.get("compared") or "", measured["result_rows"]), **_ratios(v, measured)})
    measured_variants = [v for v in variants if v["verdict"] not in ("failed", "untested")]
    if variants and not measured_variants:
        failed = [v for v in variants if v["verdict"] == "failed"]
        stage = "variant_setup" if failed and all(str(v.get("reason") or "").startswith("setup failed") for v in failed) else "variant"
        return outcome("not_judged", "sandbox_could_not_run", "sandbox",
                       {**evidence, "stage": stage, "error_classes": sorted({error_class(_variant_error(v), engine) for v in failed})})
    blockers = None
    excess = _no_variant_excess(engine, cand, base, measured, table_rows, settings, floor_rows)
    floor = _variant_at_floor(measured_variants, measured, settings)

    def blocked(reason: str, more: dict) -> dict:
        nonlocal blockers
        if excess is None or (floor and reason == "no_variant_reads_less"):
            # "Problem found" needs the run to show one: no read past what it returns or of most of a table, or a
            # variant that read only the rows returned was no faster (the read is not the cost)
            return outcome("nothing_to_gain", "already_cheap_measured", "sandbox",
                           {**evidence, **more, **({"variant_reads_what_it_returns": floor} if floor else {"no_excess": True})})
        in_window: list = []
        if blockers is None:
            blockers = table_blockers(engine, cand, access, base, table_rows, variants, definitions, settings, in_window) or [
                {"code": "no_fix_found", "table": None, "read": {k: measured[k] for k in ("read_rows", "result_rows")}, "from": "computed",
                 "removed_by": REMOVED_BY["no_fix_found"]}]
        if reason in NO_FIX_YET and in_window and all(b.get("code") == "no_fix_found" for b in blockers):
            # every table it reads whole is read inside the statement's own partition window: the whole read is the
            # sandbox's data span, not the statement's. No problem is claimed; production's sizes or values decide
            return outcome("not_judged", WINDOW_SPAN, "sandbox", {**evidence, **more, "window_tables": in_window,
                                                                   "next_step": "pull_value_distributions"})
        guessed = inferred_only(cand, access, blockers, definitions) if reason in NO_FIX_YET else []
        if guessed:
            # "Problem found" needs a real table definition: a key, engine or partition the scanner inferred from the
            # statements is no evidence of a problem. Not judged, with the next step
            return outcome("not_judged", DEFINITION_INFERRED, "sandbox",
                           {**evidence, **more, "inferred_tables": guessed, "next_step": "add_the_table_definition",
                            "was_blockers": [b.get("code") for b in blockers]})
        # (after the window and the inferred definition: a key the scanner guessed serves nothing)
        keyed = _read_by_its_key(access) if reason in NO_FIX_YET and all(b.get("code") == "no_fix_found" for b in blockers) \
            and not any((definitions.get(short(a.get("table") or "")) or {}).get("from_usage") for a in access) else []
        if keyed:
            # every filter of every table is served by the table's key or index: the rows read are the rows the filters
            # select (up to a granule or page), so the whole read is the sandbox's rows all carrying the statement's key
            # values, and what is read past what is returned is folded by the statement itself. No form returns the same
            # rows reading less: nothing to gain, with the key that serves it
            return outcome("nothing_to_gain", NO_CHEAPER, "sandbox", {**evidence, **more, "why": "read_by_its_key",
                                                                     "keyed_tables": keyed})
        return outcome("blocked", reason, "sandbox", {**evidence, **more}, blockers)

    by_design = [v for v in variants if v["verdict"] == "mixed" and not v.get("same_results", True) and _reads_less(engine, v, measured)]
    ru = cand.get("result_use") or {}
    if by_design and ru.get("exists_only") and not ru.get("uses_value"):
        # every caller only tests the result (discover's result_use): the yes/no form of the statement changes the rows by
        # design and keeps the answer; with no yes/no proof at this site (yesno_merge.promote) the answer is not compared
        from .yesno_merge import is_yes_no_form
        yes_no = [v for v in by_design if is_yes_no_form(cand, v.get("sql") or "", engine)]
        if yes_no:
            v = _best(yes_no, measured)
            return outcome("not_judged", "sameness_not_shown", "sandbox",
                           {**evidence, "kind": v["kind"], "why": "yes_no_answer_not_compared", "callers_testing": int(ru.get("exists_only") or 0),
                            **_ratios(v, measured)})
    if by_design:
        v = _best(by_design, measured)
        return blocked("fix_changes_results", {"kind": v["kind"], **_ratios(v, measured)})
    differ = [v for v in variants if v["verdict"] == "rejected"]
    if differ:
        v = differ[0]
        return blocked("fix_results_differ", {"kind": v["kind"], "compared": "row_count" if str(v.get("compared") or "").startswith("row count")
                                              else "rows", "variant_result_rows": int((v["var"] or {}).get("result_rows") or 0),
                                              **_ratios(v, measured)})
    if not variants and cand.get("sql_from") == "query_log" and not cand.get("variants_asked"):
        # production's statement, measured as it ran: no agent has been asked for a variant of it (that step is paid)
        return outcome("not_judged", "variants_not_asked", "run", {**measured, "next_step": VARIANTS_NEXT_STEP})
    if not variants:
        if excess is None:
            # nothing proposed and the run shows nothing to fix: no read past what it returns, or no read of most of a table
            return outcome("nothing_to_gain", "already_cheap_measured", "sandbox", {**measured, "no_variant": True})
        # the run's own time: worth.py weighs it at the plausible size (a whole run under the negligible saving is no problem)
        return blocked("no_variant_proposed", {**excess, **({"duration_ms": base["duration_ms"]} if isinstance(base.get("duration_ms"), (int, float)) else {})})
    best = _best(measured_variants, measured)
    return blocked("no_variant_reads_less", {"kind": best["kind"], **_ratios(best, measured), **_thresholds()})


def _counts_what_it_reads(engine: str, cand: dict, base: dict) -> bool:
    """A count-only statement (no GROUP BY, realdb.ratios.classify) whose PostgreSQL scan nodes removed no row they
    fetched: every row read was counted. Its one returned row is not the measure of waste (a filter that throws rows
    away, or min/max, which an index answers from one row, is)."""
    if engine != "postgres":
        return False
    scans = [n for n in base.get("scans") or [] if n.get("loops")]
    if not scans or len({n.get("relation") for n in scans}) != 1 or any(int(n.get("removed") or 0) > 0 for n in scans):
        return False        # one table read (a join can drop the rows it read), and no fetched row thrown away
    from .realdb.ratios import classify
    return classify(cand.get("baseline_sql") or "").get("aggregate_kind") == "count"


def _variant_at_floor(variants: list[dict], measured: dict, settings: dict) -> dict | None:
    """A measured variant with the same rows that read no more rows than the statement returns (and a few over), when no
    variant won: {rows_read, result_rows}, else None."""
    slack = float({**DEFAULTS, **(settings or {})}["read_floor_slack_rows"])
    for v in variants:
        var = v.get("var") or {}
        rows = var.get("read_rows")
        if var.get("ok") and v.get("results_match") is not False and isinstance(rows, (int, float)) and measured["result_rows"] > 0 \
                and rows <= measured["result_rows"] + slack:
            return {"rows_read": int(rows), "result_rows": measured["result_rows"]}
    return None


def _no_variant_excess(engine: str, cand: dict, base: dict, measured: dict, table_rows: dict[str, int], settings: dict,
                       floor_rows: int) -> dict | None:
    """The measured problem of a read nobody proposed a fix for, or None: "Problem found" needs the run itself to show
    one. It reads more rows than the floor, more than it returns (read_per_returned_floor), and at least
    full_read_share of a table (the engine's count per table, else all rows read against the largest table's rows; a
    run whose tables' sizes are not known keeps the read alone)."""
    s = {**DEFAULTS, **(settings or {})}
    read = max(measured["read_rows"], measured.get("keys_examined", 0))
    if read <= floor_rows or read <= measured["result_rows"] * float(s["read_per_returned_floor"]) + float(s["read_floor_slack_rows"]):
        return None
    tables = [t for t in cand.get("tables") or [] if t]
    shares = [x for t in tables for x in [_read_share(engine, t, base, table_rows, len(tables) == 1)] if x]
    if shares:
        top = max(shares, key=lambda x: x["share"])
        return {"read_share": top} if top["share"] >= float(s["full_read_share"]) else None
    sizes = [table_rows.get(short(t)) for t in tables if table_rows.get(short(t))]
    if sizes:
        share = round(read / max(sizes), 4)
        return {"read_share": {"rows_read": read, "table_rows": max(sizes), "share": share}} if share >= float(s["full_read_share"]) else None
    return {}


TABLE_LEVEL = ("skip_index", "projection", "ordering_key", "index", "partitioning")


def insert_cost_rule(wins: list[dict], settings: dict, engine: str = "clickhouse") -> tuple[list[dict], list[dict], list[dict]]:
    """The rule for a table-level variant (an index, a projection, a new sorting key) that reads less: it costs every
    insert, so the read verdict alone does not make it Fixed. Split the winning variants into (ok, costly, unmeasured):

      (a PostgreSQL `index` is table-level too: its insert side is measured on PostgreSQL as well, writecost.measure_postgres)
      ok          a query-level variant; or a table-level one whose insert side was measured (writecost.py) within the
                  thresholds `[bench] insert_cost_max_time_ratio` and `insert_cost_max_storage_ratio`; or one from a bench
                  that did not measure insert sides at all (an older bench.json, or `[bench] insert_cost = false`): then
                  `insert_cost` says `not_measured` beside the verdict and the finding says so.
      costly      measured above a threshold: a trade-off, shown as Needs another fix (`fix_costs_inserts`), never Fixed.
      unmeasured  the bench measured insert sides and this one's measurement failed: Could not be judged
                  (`insert_cost_not_measured`, shown as "read side verified, insert side not measured"). On PostgreSQL
                  a table-level variant with no insert measurement at all is here too: this build's PostgreSQL bench does
                  not measure insert sides, so a read-verified index there is never Fixed on its read side alone."""
    ok, costly, unmeasured = [], [], []
    for v in wins:
        if v.get("kind") not in TABLE_LEVEL:
            ok.append(v)
            continue
        ic = v.get("insert_cost")
        if ic is None and engine == "postgres":
            unmeasured.append(v)    # the PostgreSQL bench measures no insert side: read side verified, insert side not measured
        elif ic is None:
            ok.append(v)            # no measurement was attempted (older bench, or the setting is off): stated, not judged here
        elif not ic.get("measured"):
            unmeasured.append(v)
        elif ic.get("within") is False:
            costly.append(v)
        else:
            ok.append(v)
    return ok, costly, unmeasured


def resource_cost_rule(wins: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split read-side wins into (fine, costly) by their measured CPU and memory (bench resources.judge): costly when the
    memory or the CPU is over its limit, or a limit lies inside the range of the runs (near_limit). A variant without a
    resource judgement (an older bench.json, the profile off, a measure not judged) is fine: CPU and memory never make or
    keep a win by themselves, they can only take one away."""
    fine, costly = [], []
    for v in wins:
        judged = (v.get("resources") or {}).get("judged") or {}
        (costly if any(judged.get(k) in ("over", "near_limit") for k in ("memory", "cpu")) else fine).append(v)
    return fine, costly


def _resource_evidence(v: dict) -> dict:
    """The resource judgement behind a trade-off: per measure its state and the ratio with the range of the runs, and the
    thresholds ([bench] memory_trade_off_ratio, memory_trade_off_min_bytes, cpu_trade_off_ratio, cpu_trade_off_min_ms)."""
    res = v.get("resources") or {}
    judged = res.get("judged") or {}
    out = {"resource_cost": {k: judged[k] for k in ("memory", "cpu") if k in judged}}
    for k in ("memory", "cpu"):
        m = res.get(k) or {}
        if m.get("ratio") is not None:
            out["resource_cost"][f"{k}_range"] = [m.get("low"), m.get("high")]
    if judged.get("thresholds"):
        out["thresholds"] = judged["thresholds"]
    return out


def _insert_evidence(v: dict) -> dict:
    ic = v.get("insert_cost")
    if v.get("kind") not in TABLE_LEVEL:
        return {}
    if ic is None:
        return {"insert_cost": {"measured": False, "reason": "not_measured"}}
    keep = ("measured", "reason", "rows", "blocks", "insert_time_ratio", "written_bytes_ratio", "storage_ratio", "parts_ratio", "within", "thresholds",
            "wal_bytes_ratio", "index_bytes", "wal_from", "rounds", "insert_time_ratios", "insert_time_ratio_range", "near_limit",
            "weighed_limit", "write")
    return {"insert_cost": {k: ic[k] for k in keep if k in ic}}


def _thresholds() -> dict:
    from .bench import WIN_RATIO, WORSE_RATIO
    return {"win_ratio": WIN_RATIO, "worse_ratio": WORSE_RATIO}


def _best(variants: list[dict], measured: dict) -> dict:
    """The variant that read the least, by the smaller of its two ratios (an unmeasured one last)."""
    def key(v: dict) -> float:
        r = _ratios(v, measured)
        got = [x for x in (r.get("rows_ratio"), r.get("bytes_ratio")) if x is not None]
        return min(got) if got else float("inf")
    return min(variants, key=key)


def _reads_less(engine: str, v: dict, measured: dict) -> bool:
    """What bench.verdict calls reading less: at most WIN_RATIO on the deciding measure, and on ClickHouse no more than
    WORSE_RATIO on the other (on PostgreSQL the pages decide)."""
    from .bench import WIN_RATIO, WORSE_RATIO
    r = _ratios(v, measured)
    rows, size = r.get("rows_ratio"), r.get("bytes_ratio")
    if engine in ("postgres", "sqlite"):          # pages decide
        return size is not None and size <= WIN_RATIO
    got = [x for x in (rows, size) if x is not None]
    return len(got) == 2 and min(got) <= WIN_RATIO and max(got) <= WORSE_RATIO


def _variant_error(v: dict) -> str:
    reason = str(v.get("reason") or "")
    return (v.get("var") or {}).get("error") or reason.removeprefix("setup failed: ")


def _ratios(v: dict, measured: dict) -> dict:
    var = v.get("var") or {}
    if not var.get("ok"):
        return {}
    out = {"rows_ratio": _ratio(var.get("read_rows"), measured["read_rows"]), "bytes_ratio": _ratio(var.get("read_bytes"), measured["read_bytes"]),
           "memory_ratio": _ratio(var.get("memory_bytes"), measured["memory_bytes"]) if measured.get("memory_bytes") else None}
    # CPU (user + system): the median ratio of the interleaved runs (resources.py) when they were taken; absent otherwise
    mem = (v.get("resources") or {}).get("memory") or {}
    if mem.get("ratio") is not None:
        out["memory_ratio"] = mem["ratio"]      # the median ratio of the resource runs (resources.py) over one measurement's
    cpu = (v.get("resources") or {}).get("cpu") or {}
    if cpu.get("ratio") is not None and (v.get("resources") or {}).get("cpu_kind") == "rusage":
        out["cpu_ratio"] = cpu["ratio"]
    return out


def unlike_production(record: dict | None) -> dict:
    """The qualifier of a Fixed outcome measured on data that does not resemble production: {data_unlike_production: {...}}
    when the baseline's fidelity grade is `off`, else {}.

    The rule: a variant that read meaningfully less and was shown to return the same rows stays Fixed whatever the data
    (the sameness and the read are real measurements of the variant against the baseline), but the size of the gain was
    measured on data that reads unlike production, so it is labelled so ("measured on data that does not resemble
    production") and counted apart in the roll-up (`fixed_on_unlike_data`), never as production load saved. Which tables'
    data came from the catalog alone (no agent profile) is said with it: those are the usual cause."""
    fid = (record or {}).get("fidelity") or {}
    if fid.get("grade") != "off":
        return {}
    basis = (record or {}).get("profile_basis") or {}
    return {"data_unlike_production": {"fidelity": "off", "ratios": {k: v for k, v in (fid.get("ratios") or {}).items() if v is not None},
                                       "catalog_only_tables": sorted(t for t, b in basis.items() if b == "catalog only"),
                                       "label": UNLIKE_PRODUCTION_LABEL}}


UNLIKE_PRODUCTION_LABEL = "measured on data that does not resemble production"


def _other_run(v: dict) -> dict:
    """For a variant judged on two runs (the typical run returns nothing, sameness shown on a run with rows): what it
    read on that other run, so a probe that skips an empty read and reads more when rows exist says so."""
    other = v.get("heavy")
    if not other or not isinstance(other, dict):
        return {}
    return {"other_run": {k: other.get(k) for k in ("verdict", "reason", "results_match") if other.get(k) is not None}}


def _heavy(load: dict | None, settings: dict) -> dict | None:
    """The measured load when it makes a cheap query heavy in total; None otherwise or when nothing was measured."""
    if not load or load.get("match") not in ("exact", "template", "tag"):
        return None
    share = float(load.get("share_of_read_bytes") or 0)
    if share < settings["heavy_share_of_read_bytes"]:
        return None
    return {"share_of_read_bytes": round(share, 6), "read_bytes": int(load.get("read_bytes") or 0),
            "executions": int(load.get("executions") or 0), "threshold": settings["heavy_share_of_read_bytes"]}


def has_fragments(sql: str) -> bool:
    """The call site's SQL has parts only known at run time («expr» from discover, a template action in a .sql file)."""
    return bool(re.search(r"«[^»]*»|…|\{\{.*?\}\}|\{%.*?%\}", sql or "", re.S))


RUNTIME_TEXT = "statement_known_at_run_time"
RUNTIME_WORDS = "could not be judged: part of the statement is only known at run time"
_LITERAL = re.compile(r"'(?:[^']|'')*'")
_PLACEHOLDER = re.compile(r"\{(\w+)(?:\s*:\s*[^{}]+?)?\}")
_TEMPLATE = re.compile(r"«[^»]*»|\{\{.*?\}\}|\{%.*?%\}", re.S)


def unbound_parts(sql: str, bound=()) -> list[str]:
    """What of a statement is still only known at run time once `bound` parameters have their values: a `{name:Type}`
    placeholder no value is given for, a «expr» discover left, a template tag. Text inside quoted literals is not read
    (`'{a}'` is an array literal). Sent to a server as it is, each fails as a syntax error; it is classed before any
    sandbox run instead (RUNTIME_TEXT)."""
    text = _LITERAL.sub("''", sql or "")
    names = set(bound or ())
    out: list[str] = []
    for m in _PLACEHOLDER.finditer(text):
        if m.group(1) not in names and m.group(0) not in out:
            out.append(m.group(0))
    for m in _TEMPLATE.finditer(text):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out


def runtime_detail(parts: list[str]) -> str:
    return f"{RUNTIME_WORDS}: " + ", ".join(p[:60] for p in parts[:4])


def assembled_reason(site: dict | None, *, sql_cut: int, pulled: bool, gate: dict | None = None, window_hours=None,
                     unlocated: dict | None = None, likely: int = 0) -> tuple[str, dict]:
    """Which of ASSEMBLED an `unresolved_sql` rejection is, and the evidence: (reason, evidence).

    In order: an observed statement was found and could not be made runnable (`gate`: the shape gate's output);
    the call site's SQL is a parameter of a generic executor; the SQL is fixed text longer than the prompt showed
    (`sql_cut`, rank.json `max_sql_chars`); a pull exists and no statement in its window matched (`unlocated`: the
    shapes with no call site on the tables this site reads, {shapes, read_bytes}); no pull."""
    sql = ((site or {}).get("sql") or "").strip()
    if gate:
        return "assembled_shape_rejected", {"gate": gate}
    if site and site.get("resolution") in OUTSIDE_CODE:
        return "sql_from_outside_code", {"resolution": site.get("resolution")}
    if site and sql and len(sql) > sql_cut and not has_fragments(sql):
        return "sql_too_long_for_agent", {"sql_chars": len(sql), "cut_at": sql_cut}
    if pulled:
        ev = {"window_hours": window_hours} if window_hours else {}
        if unlocated:
            ev["unlocated_on_its_tables"] = unlocated
        if likely:
            ev["likely_matches"] = likely
        if site and sql and len(sql) > sql_cut:
            ev.update(sql_chars=len(sql), cut_at=sql_cut)
        return "assembled_not_seen", ev
    return "assembled_needs_pull", ({"sql_chars": len(sql), "cut_at": sql_cut} if site and len(sql) > sql_cut else {})


def catalog_basis(code: str, site: dict | None, facts, engine: str, settings: dict) -> dict:
    """What a pulled catalog says about the agent's "nothing to gain": {basis: catalog} when every table the query reads
    is in the real catalog with at most `confirm_small_table_max_rows` rows, else {basis: agent}; with the largest real
    row count (`catalog_max_rows`) when every table is known, and `disputed` when a small_table claim meets a table of
    at least `dispute_small_table_min_rows` rows. Never changes the state: the counts say how much stands on the word."""
    tables = [t for t in (site or {}).get("tables") or [] if t and "«" not in t]
    if not facts or not tables:
        return {"basis": "agent"}
    from .rank import _catalog_table
    try:
        real = facts.tables(engine)
    except Exception:
        return {"basis": "agent"}
    rows = []
    for t in tables:
        entry = _catalog_table(real, t, engine)
        if entry is None or entry.get("rows") is None:
            return {"basis": "agent"}
        rows.append(int(entry["rows"]))
    top = max(rows)
    out = {"basis": "catalog" if top <= settings["confirm_small_table_max_rows"] else "agent", "catalog_max_rows": top}
    if code == "small_table" and top >= settings["dispute_small_table_min_rows"]:
        out["disputed"] = True
    return out


def rejection_outcome(r: dict, load: dict | None, settings: dict, disputed: bool = False,
                      assembled: tuple[str, dict] | None = None) -> dict:
    """The outcome of a query the agent examined and rejected, from its code. `other` (and a code CodeCop does not know)
    says only that the agent gave no code: the detail it wrote is in `rejected_by_agent[].detail`. `assembled`: for
    `unresolved_sql`, which of ASSEMBLED it is (assembled_reason); without it, `assembled_needs_pull`."""
    code = r.get("code") or "other"
    state, reason = REJECTION.get(code, ("nothing_to_gain", "rejected_other"))
    evidence: dict = {"agent_code": code}
    from .askflags import NONE_EXISTS
    if code == "other" and str(r.get("detail") or "").strip().lower().startswith(NONE_EXISTS):
        reason = "no_cheaper_form"      # "none exists" is an answer, with its reason in the detail
        evidence["why"] = str(r.get("detail") or "").strip()[len(NONE_EXISTS):].strip()
    if code == "unresolved_sql":
        reason, more = assembled or ("assembled_needs_pull", {})
        evidence.update({"next_step": NEXT_STEP[reason], **more})      # a more precise next step of the evidence wins
    if disputed:
        evidence["disputed"] = True         # the computed access analysis speaks against `already_cheap` (rank.audit_rejections)
    heavy = _heavy(load, settings) if code in CHEAP_CODES else None
    if heavy:
        return outcome("blocked", "heavy_by_count", "measured", {**evidence, **heavy},
                       [{"code": "heavy_by_count", "table": None, "read": heavy, "from": "measured", "removed_by": REMOVED_BY["heavy_by_count"]}])
    return outcome(state, reason, "agent", evidence)


# ---- inputs from the stage files ------------------------------------------------------------------------------------

def engine_floors(engine: str, bench: dict | None = None) -> tuple[int, int]:
    """(bytes, rows) at or under which a baseline is already cheap on this engine: what bench.json recorded, else the
    sandbox adapter's own (an older bench.json does not record them)."""
    got = (bench or {}).get("floors") or {}
    if "bytes" in got and "rows" in got:
        return int(got["bytes"] or 0), int(got["rows"] or 0)
    try:
        if engine == "postgres":
            from .engines.postgres import PostgresSandbox as cls
        elif engine == "sqlite":
            from .engines.sqlite import SqliteSandbox as cls
        else:
            from .engines.clickhouse import ClickHouseSandbox as cls
        return int(getattr(cls, "floor_bytes", 0) or 0), int(getattr(cls, "floor_rows", 0) or 0)
    except Exception:
        return 0, 0


def table_rows_of(scale: dict | None) -> dict[str, int]:
    """Rows loaded per table at one scale, by short lower-case name."""
    return {short(t["name"]): int(t.get("rows") or 0) for t in (scale or {}).get("tables") or [] if t.get("ok") and t.get("rows")}


def variants_from_bench(record: dict, proposed: list[dict]) -> list[dict]:
    """The normalized variants of one bench record at the largest scale, with what each claimed (rank.json)."""
    from .winrules import two_run_check
    out = []
    for i, rec in enumerate((record or {}).get("variants") or []):
        v = proposed[i] if i < len(proposed) else {}
        # a bench.json written before the two-run rule (winrules.two_run_check): judged by today's
        verdict, reason = two_run_check(rec) or (rec.get("verdict") or "untested", rec.get("reason") or "")
        out.append({"kind": rec.get("kind") or v.get("kind"), "verdict": verdict, "same_results": v.get("same_results", True),
                    "results_match": rec.get("results_match"), "compared": rec.get("compared") or "", "sql": v.get("sql") or "",
                    "reason": reason, "var": rec.get("measurement"),
                    **({"insert_cost": rec["insert_cost"]} if rec.get("insert_cost") else {}),
                    **({"resources": rec["resources"]} if isinstance(rec.get("resources"), dict) else {}),
                    **({"heavy": {k: rec["heavy"].get(k) for k in ("verdict", "reason", "results_match")}} if isinstance(rec.get("heavy"), dict) else {})})
    return out


def variants_from_findings(variants: list[dict]) -> list[dict]:
    """The normalized variants of a findings.json finding: the verdict at the largest scale and its measurement."""
    out = []
    for v in variants or []:
        last = (v.get("scales") or [None])[-1] if v.get("verdict") != "untested" else None
        out.append({"kind": v.get("kind"), "verdict": v.get("verdict") or "untested", "same_results": v.get("same_results", True),
                    "results_match": v.get("results_match"), "compared": v.get("compared") or "", "sql": v.get("sql") or "",
                    "reason": v.get("reason") or "", "var": (last or {}).get("variant"),
                    **({"insert_cost": v["insert_cost"]} if v.get("insert_cost") else {}),
                    **({"resources": v["resources"]} if isinstance(v.get("resources"), dict) else {}),
                    **({"heavy": {k: v["heavy"].get(k) for k in ("verdict", "reason", "results_match")}} if isinstance(v.get("heavy"), dict) else {})})
    return out


def for_bench(rank: dict, result: dict, settings: dict | None = None) -> dict[str, dict]:  # noqa: C901
    """finding -> outcome for every candidate of a bench result, as bench.json records it. No production load is
    known here (that is the report's), so `heavy_by_count` comes only from the report."""
    from . import engines
    settings = settings_of(settings)
    engine = rank.get("engine") or result.get("engine") or ""
    scales = result.get("scales") or []
    largest = scales[-1] if scales else {}
    records = {f["finding"]: f for f in largest.get("findings") or []}
    definitions = {short(d["name"]): d for d in rank.get("table_definitions") or []}
    rows = table_rows_of(largest)
    floors = engine_floors(engine, result)
    out = {}
    for c in rank.get("candidates") or []:
        access = []
        for t in c.get("tables") or []:
            d = definitions.get(short(t))
            if not d or not d.get("create_sql"):
                continue
            try:
                access.append(engines.get(engine).table_access(d["create_sql"], d["name"], c["baseline_sql"], None))
            except Exception:       # a definition the access analysis can not read is no evidence either way
                continue
        rec = records.get(c["finding"])
        used_rows, reduced = rows, None
        if not _baseline_ran(rec):
            # ClickHouse reduced-scale baseline: the full-scale load was too heavy for this candidate's tables (memory, disk,
            # time) or its run failed there, while a smaller scale ran it. The outcome is taken where it ran, and says so.
            for sc in reversed(scales[:-1]):
                r2 = next((f for f in sc.get("findings") or [] if f.get("finding") == c["finding"]), None)
                if _baseline_ran(r2):
                    rec, used_rows, reduced = r2, table_rows_of(sc), sc.get("fraction")
                    break
        out[c["finding"]] = candidate_outcome(engine, c, rec, variants_from_bench(rec or {}, c.get("variants") or []), access, used_rows,
                                              definitions, settings, floors, benched=bool(scales))
        if reduced is not None:
            ev = out[c["finding"]].setdefault("evidence", {})
            ev["baseline_scale"] = reduced
            ev["reduced_scale"] = f"baseline at reduced scale ({reduced:g} of the full-scale rows): the full-scale run did not finish"
    return out


def _baseline_ran(rec: dict | None) -> bool:
    return bool(rec) and not rec.get("not_benchmarked") and bool((rec.get("baseline") or {}).get("ok"))


# ---- the roll-up ----------------------------------------------------------------------------------------------------

def _ntg_basis(queries: list[dict]) -> dict:
    out = {"measured": 0, "catalog": 0, "agent": 0, "disputed": 0}
    for q in queries:
        o = q.get("outcome") or {}
        if o.get("state") != "nothing_to_gain":
            continue
        ev = o.get("evidence") or {}
        if o.get("from") in ("sandbox", "measured"):
            out["measured"] += 1
        elif ev.get("basis") == "catalog":
            out["catalog"] += 1
        else:
            out["agent"] += 1
        out["disputed"] += bool(ev.get("disputed"))
    return out


def rollup(queries: list[dict], settings: dict, window_hours=None) -> dict:
    """Counts per state and per reason, blocker codes, and tables ranked by the load that waits on them.

    `queries`: [{id, finding, sites, outcome, tables, load_read_bytes, sandbox_read_bytes}]. A table's weight is the
    measured bytes read in the workload window by its blocked queries with a costed match (exact or template); a table
    with measured load ranks above one without, then by call sites, then findings. A query's whole load counts towards
    each table that blocks it. Sandbox bytes are reported beside it, never multiplied into it."""
    states = {s: 0 for s in STATES}
    sites = {s: 0 for s in STATES}
    reasons: dict[tuple[str, str], dict] = {}
    codes: Counter = Counter()
    tables: dict[str, dict] = {}
    unknown = 0
    for q in queries:
        o = q.get("outcome") or {}
        state = o.get("state")
        if state not in states:
            unknown += 1
            continue
        states[state] += 1
        sites[state] += q.get("sites") or 1
        row = reasons.setdefault((state, o.get("reason") or "unknown"), {"state": state, "reason": o.get("reason") or "unknown", "queries": 0, "sites": 0})
        row["queries"] += 1
        row["sites"] += q.get("sites") or 1
        for b in o.get("blockers") or []:
            codes[b["code"]] += 1
        # the tables list is "Problem found, no fix yet, by table": a blocked query's tables only (a measurement the review
        # did not reach, or a query not judged, keeps its blockers but is no problem found)
        for name in sorted({b["table"] for b in o.get("blockers") or [] if b.get("table")} if state == "blocked" else ()):
            t = tables.setdefault(name, {"table": name, "queries": 0, "sites": 0, "codes": Counter(), "findings": [],
                                         "measured_queries": 0, "measured_read_bytes": 0, "sandbox_read_bytes": 0, "definition": ""})
            t["queries"] += 1
            t["sites"] += q.get("sites") or 1
            for b in o["blockers"]:
                if b.get("table") == name:
                    t["codes"][b["code"]] += 1
                    t["definition"] = t["definition"] or b.get("definition") or ""
            if q.get("finding"):
                t["findings"].append(q["finding"])
            if q.get("load_read_bytes") is not None:
                t["measured_queries"] += 1
                t["measured_read_bytes"] += int(q["load_read_bytes"])
            t["sandbox_read_bytes"] += int(q.get("sandbox_read_bytes") or 0)
    ranked = sorted(tables.values(), key=lambda t: (-(t["measured_queries"] > 0), -t["measured_read_bytes"], -t["sites"], -t["queries"],
                                                     -t["sandbox_read_bytes"], t["table"]))
    order = {s: i for i, s in enumerate(STATES)}
    fixed = [q for q in queries if (q.get("outcome") or {}).get("state") == "fixed"]
    return {
        "schema_version": SCHEMA_VERSION,
        "ranked": len(queries), "unknown": unknown,
        "states": states, "sites": sites,
        # fixed, by where the SQL text comes from: a win on a statement assembled from code or written by the agent is shown
        # under fixed with its origin, and counted here apart from statements written in code or observed in production
        "fixed_by_sql_from": dict(Counter(q.get("sql_from") or "code" for q in fixed).most_common()),
        "fixed_not_seen_in_production": sum(1 for q in fixed if q.get("sql_from") in ASSEMBLED_SQL),
        # fixed, but measured on data that reads unlike production (fidelity off): counted apart (unlike_production)
        "fixed_on_unlike_data": sum(1 for q in fixed if ((q.get("outcome") or {}).get("evidence") or {}).get("data_unlike_production")),
        # fixed by an added index (indexadd.py): shown as "Indexes to add", never as fixed; `states` keeps them under fixed
        "fixed_index_suggestions": sum(1 for q in fixed if ((q.get("outcome") or {}).get("evidence") or {}).get("index_suggestion")),
        "fixed_index_sites": sum(q.get("sites") or 1 for q in fixed if ((q.get("outcome") or {}).get("evidence") or {}).get("index_suggestion")),
        # nothing to gain, by what it stands on: measured (the sandbox at the engine's floor, or the real load by rule),
        # the real catalog's row counts, or the agent's word alone (catalog_basis)
        "nothing_to_gain_basis": _ntg_basis(queries),
        "reasons": sorted(reasons.values(), key=lambda r: (order[r["state"]], -r["queries"], r["reason"])),
        "blockers": [{"code": c, "queries": n} for c, n in codes.most_common()],
        "blocked_without_table": sum(1 for q in queries if (q.get("outcome") or {}).get("state") == "blocked"
                                     and not any(b.get("table") for b in (q["outcome"].get("blockers") or []))),
        "tables": [{**t, "codes": dict(t["codes"].most_common()), "measured_read_bytes": t["measured_read_bytes"] if t["measured_queries"] else None}
                   for t in ranked],
        "window_hours": window_hours,
        "settings": dict(settings),
    }
