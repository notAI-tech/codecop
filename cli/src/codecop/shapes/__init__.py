"""Statement shapes: rules for kinds of waste that one statement's own benchmark does not show, each proved in the sandbox
the bench already loaded, with the same answer (rows, number, final state) or ending as a trade-off with the measured cost.

  count      a count beside a page over a large filtered set (a capped count: a trade-off with the measured total);
             count(DISTINCT x) on PostgreSQL (the DISTINCT subquery form: the same number); uniqExact / count(distinct)
             on ClickHouse (uniq: an estimate, a trade-off with the measured error); rows fetched only to be counted or
             sampled in the code (`result_use` length / sample: count(*) or a random sample in the database); rows the
             code only reduces to a distinct count, counts or sums (`result_use` distinct / tally: the aggregate)
  substring  ILIKE / LIKE '%x%' / lower(col) LIKE on PostgreSQL: a trigram GIN index (pg_trgm), the same rows, fewer pages,
             its insert side measured (a trade-off over the insert limit every index kind uses); instr / strpos / position /
             GLOB substring tests flagged on every engine (no index answers them)
  fulltext   to_tsvector(<cfg>, <expr>) @@ ... whose expression no GIN index or stored tsvector column of the table matches:
             the index on the query's own expression (same rows, fewer pages, insert side) when it can be indexed, else a flag
  together   two or more reads of one table with one filter on one path (one function and the functions it calls
             directly) that differ only in the columns or in one count condition: one statement, the same values, fewer
             round trips; fixed only on every request, in a per-item loop or on a schedule
  keyset     ORDER BY ... LIMIT ... OFFSET with a unique tiebreaker: the keyset form (WHERE (keys) > (last seen)), the same
             page at several depths; a walk over every page (a loop in the caller) as a whole walk; an API that takes a
             page number keeps its OFFSET ("Needs another fix" with that reason)
  bulkwrite  one DELETE / UPDATE over a range or a parent key (retention, cleanup, cascade): measured on a share of the
             table that matches (`bulk_share`), against the same work in batches; the same final state; the longest
             single statement (rows locked that long) and the WAL
  capped     a read the client cuts at its row cap (Supabase max_rows) with no limit of the code's, or a LIMIT in the code
             whose rows are then searched, totalled or written as the whole set: the rows the code gets against the rows
             that match; never fixed (capped.py)
  series     independent statements awaited one after another on a driver where each is a network request: Good
             practice with round trips in series N -> M, never measured (series.py)

Every plan ends in one of the four states (blockers' words) with a reason in REASONS. shapes.json (FILE) holds the plans,
the measurements per scale and the outcomes; the `dbshape` kind (kinds/dbshape) turns them into findings. No agent.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

FILE = "shapes.json"
SCHEMA_VERSION = 1
DEFAULTS = {
    "runs": 3,                       # timed runs per measured statement
    "max_bench_seconds": 900,        # the shapes' sandbox time in a run, at most (0: no bound); plans not run by then stay
                                     # "not benchmarked yet" (hottest first)
    "max_plans": 400,                # plans per run, at most (a setting, never a silent cap: the rest are counted)
    "count_cap": 1000,               # a capped count stops after this many rows (the page shows "1,000+")
    "min_gain": 1.25,                # a time gain must be at least this ratio on the median, and every run beyond the spread
    "floor_ms": 1.0,                 # a statement faster than this is not slow enough for a time verdict
    "sample_share": 0.1,             # the share a sampling caller keeps, when the code computes it at run time
    "page_size": 50,                 # a LIMIT placeholder's value for keyset depths
    "keyset_depths": [0.25, 0.5, 0.9],   # OFFSETs measured, as shares of the filtered rows
    "walk_max_pages": 400,           # a walk over every page stops after this many pages (counted)
    # insert time with the index over without, at most, before it is a trade-off. 0: the one rule every index kind uses,
    # `[bench] insert_cost_max_time_ratio` weighed by how busy the table is with inserts (worth.insert_limit)
    "trigram_max_insert_ratio": 0.0,
    "substring_max_match_share": 0.2,  # a needle that matches more of the searched rows than this proves nothing: not judged
    "substring_needles": 16,         # candidate needles counted, from several places in the column's values
    "together_every_request_routes": 5,  # a function reached at hop 0 from this many HTTP routes runs on every request
    "trigram_insert_rows": 2000,     # rows inserted to measure the index's insert side
    "trigram_min_len": 3,            # a pattern shorter than this cannot use a trigram index
    "bulk_share": 0.25,              # the share of the table a bulk write is measured on
    "bulk_batch": 500,               # rows per batch of the batched form
    "bulk_min_ms": 5.0,              # a single statement shorter than this holds its locks too briefly to matter
    "series_min_statements": 3,      # statements that can start together before a series is a finding (two on a route
                                     # handler itself or on middleware)
    "series_request_ms": 20.0,       # the per-request latency a series estimate assumes (said with it, never measured)
    "job_runs": 10,                  # runs of a job's or a sync's capped read, counting rows never processed (capped.py)
    "job_arrivals": 10,              # rows changed between two runs of a sync pull (its cursor column moved past the clock)
    "tenancy_min_reads": 3,          # statements on a table before its account column is proposed
    "tenancy_min_share": 0.6,        # the share of them that keep to one account for the column to be proposed
    "tenancy_lookups": 50,           # rows of each account a statement is bound with in the two-account measurement
    "tenancy_role_lines": 8,         # lines above a statement read for a staff or role branch (a set-aside proposal)
}
STATES = ("fixed", "blocked", "not_judged", "nothing_to_gain")
# reason -> (state, words, next step). Shared by every rule; the dbshape kind prefixes them (`dbshape.<code>`).
REASONS = {
    # count
    "count_capped_tradeoff": ("blocked", "a trade-off: a capped count reads less, the page then shows 'N+' above the cap (measured total kept)", "decide_total_in_ui"),
    "count_total_within_cap": ("nothing_to_gain", "the measured total is within the cap: the exact count reads as little", "none"),
    "count_distinct_form_verified": ("fixed", "the DISTINCT subquery gives the same number, faster beyond the spread", "use_distinct_subquery"),
    "count_form_no_gain": ("nothing_to_gain", "the other count form is measured no faster", "none"),
    "count_answer_differs": ("blocked", "the other form gave another number", "read_the_statement_by_hand"),
    "estimate_tradeoff": ("blocked", "a trade-off: the estimate (uniq) is cheaper, with the measured error", "decide_estimate_in_ui"),
    "count_in_database_verified": ("fixed", "count(*) in the database gives the code's number and sends one row instead of all", "count_in_database"),
    "sample_in_database_verified": ("fixed", "the database draws the same-size random sample from the same rows and sends only it", "sample_in_database"),
    "sample_tradeoff": ("blocked", "a trade-off: the database sends only the sample, its random order costs server time", "weigh_server_time"),
    "result_not_larger": ("nothing_to_gain", "the statement returns at most the rows the code keeps", "none"),
    "aggregate_in_database_verified": ("fixed", "the aggregate in the database gives the code's numbers and sends one row per key "
                                       "instead of every row", "aggregate_in_database"),
    "aggregate_client_cap_cuts_answer": ("blocked", "the client caps the rows the code reduces: above the cap the code's number is "
                                         "short; the aggregate in the database gives the number over every row", "aggregate_in_database"),
    "aggregate_cap_needs_rows_per_key": ("not_judged", "the client's cap cuts the code's number only when one value of the "
                                         "statement's filter has more rows than the cap; that many were made to match here", "say_how_many_rows_per_key"),
    "aggregate_cap_not_reached": ("not_judged", "the client caps the rows the code reduces; the rows measured did not show the cap "
                                  "changing the number", "measure_above_the_cap"),
    "aggregate_not_replayed": ("not_judged", "the code's reduction could not be replayed on the statement's rows (a column it "
                               "reads is not in them, or a summed value is not a number)", "read_the_statement_by_hand"),
    # substring
    "trigram_index_verified": ("fixed", "a trigram index gives the same rows with fewer pages read; its insert side is measured", "add_trigram_index"),
    "trigram_costs_inserts": ("blocked", "a trade-off: the trigram index reads less, inserts cost more than the limit", "weigh_insert_cost"),
    "trigram_or_other_columns": ("not_judged", "measured on one column; the statement ORs the search with other columns, which this "
                                 "index does not serve: the statement's own plan was not measured", "measure_the_statement_plan"),
    "trigram_reads_no_less": ("nothing_to_gain", "the trigram index reads no less at this size", "none"),
    "trigram_rows_differ": ("blocked", "the indexed search returned other rows", "read_the_statement_by_hand"),
    "trigram_index_exists": ("nothing_to_gain", "a trigram index on the searched column is already created in the repository", "none"),
    "substring_flag_only": ("not_judged", "substring search on an engine with no trigram proof here (flagged)", "measure_by_hand"),
    "substring_no_column": ("not_judged", "the searched column was not found in a loaded table", "fix_table_build"),
    "substring_no_needle": ("not_judged", "no value long enough to search for in the sandbox's rows", "measure_by_hand"),
    "substring_needle_not_selective": ("not_judged", "every needle taken from the column's values matches most of its rows: the search "
                                       "proves nothing at this data", "measure_by_hand"),
    # full-text expression no index matches
    "fulltext_index_verified": ("fixed", "a GIN index on the query's own full-text expression gives the same rows with fewer pages "
                                "read; its insert side is measured", "add_expression_index"),
    "fulltext_costs_inserts": ("blocked", "a trade-off: the index on the query's expression reads less, inserts cost more than the limit", "weigh_insert_cost"),
    "fulltext_reads_no_less": ("nothing_to_gain", "the index on the query's expression reads no less at this size", "none"),
    "fulltext_rows_differ": ("blocked", "the indexed search returned other rows", "read_the_statement_by_hand"),
    "fulltext_or_other_arms": ("not_judged", "measured on this arm alone; the statement ORs it with other searches, so its own plan "
                               "was not measured", "measure_the_statement_plan"),
    "fulltext_flag_only": ("not_judged", "a full-text expression no index matches, which cannot be indexed as written (flagged)",
                           "store_the_vector_in_a_column"),
    # several reads of one table with one filter
    "together_verified": ("fixed", "one statement returns what the separate reads returned, the same values: fewer round trips "
                          "(the loopback sandbox's time saved is a lower bound)", "merge_the_reads"),
    "together_values_differ": ("blocked", "the merged statement gave other values", "read_the_statement_by_hand"),
    "together_write_between": ("not_judged", "the table is written between the reads: merged, the later reads would see "
                               "another state", "read_the_path_by_hand"),
    # keyset
    "keyset_verified": ("fixed", "the keyset form returns the same pages and reads less at depth", "use_keyset_paging"),
    "keyset_page_number_api": ("blocked", "the keyset form reads less, but the API takes a page number or offset", "change_api_to_cursor"),
    "keyset_rows_differ": ("blocked", "the keyset form returned other rows", "read_the_statement_by_hand"),
    "keyset_reads_no_less": ("nothing_to_gain", "the keyset form reads no less at the depths measured", "none"),
    "keyset_no_rule": ("not_judged", "no keyset form by rule (an aggregate, an expression or mixed directions in ORDER BY)", "ask_agent_for_variant"),
    "keyset_no_unique_key": ("not_judged", "no unique tiebreaker for the ORDER BY", "ask_agent_for_variant"),
    "keyset_flag_only": ("not_judged", "OFFSET paging on an engine with no keyset proof here (flagged)", "measure_by_hand"),
    # bulk writes
    "batched_write_verified": ("fixed", "the batched form leaves the same final state and holds row locks far shorter", "batch_the_write"),
    "batched_write_state_differs": ("blocked", "the batched form left another final state", "read_the_statement_by_hand"),
    "batched_write_slower_total": ("blocked", "a trade-off: the batches hold row locks shorter, but take longer in total", "weigh_total_time"),
    "batched_write_no_shorter": ("nothing_to_gain", "the batched form holds locks no shorter", "none"),
    "bulk_write_short": ("nothing_to_gain", "the single statement is short at the measured share", "none"),
    "bulk_flag_only": ("not_judged", "a bulk write on an engine with no batched proof here (flagged)", "measure_by_hand"),
    "bulk_no_share": ("not_judged", "no value makes a share of the rows match the write's predicate", "measure_by_hand"),
    # a read cut at a row cap (the client's, or a LIMIT in the code), used as the whole set
    "client_cap_not_reached": ("nothing_to_gain", "this read is capped (by the client or the code's LIMIT); the rows that match did not pass the cap here", "none"),
    "client_cap_needs_table_size": ("not_judged", "a row cap (the client's or the code's LIMIT) cuts this read and the code takes what arrives as every "
                                    "row: the sandbox's table passes the cap; whether the real one does is not known", "say_how_many_rows"),
    "client_cap_cuts_rows": ("blocked", "a row cap (the client's or the code's LIMIT) cuts this read, and the table holds more rows (a stated size): the "
                             "code works on part of the rows as if it were all of them", "read_every_row_or_compute_in_the_database"),
    "client_cap_table_within": ("nothing_to_gain", "this read is capped; the table's stated size is within the cap", "none"),
    "code_limit_over_sandbox": ("not_judged", "the code's LIMIT is not below the sandbox's rows, so the cut cannot show here, and the code takes "
                                "what arrives as every row: whether the real table passes the LIMIT is not known", "say_how_many_rows"),
    # independent statements in series on a remote driver
    "good_practice": ("not_judged", "good practice: the same statements sent together cost fewer round trips; not measured "
                      "(the loopback sandbox shows no time saved)", "send_the_statements_together"),
    # the owner's tenancy rule (tenancy.py): a question before it is answered; after, another account's rows measured
    "tenancy_rule_proposed": ("not_judged", "a column every statement on these tables may need to filter by: proposed from the code, "
                              "not a finding until the owner confirms it (flagged)", "answer_the_tenancy_check"),
    # never fixed: the fix changes the answer on purpose (as a capped read's), and a key is a schema decision
    "tenancy_other_account_rows": ("blocked", "a request of one account reached another account's rows in the sandbox; with the "
                                   "account column added: none, and the account's own rows unchanged", "add_the_account_column"),
    "tenancy_fix_not_shown": ("blocked", "a request of one account reached another account's rows in the sandbox; adding the "
                              "account column did not give exactly that account's rows", "read_the_statement_by_hand"),
    "tenancy_no_other_account": ("nothing_to_gain", "bound as another account's request, the statement returned no other account's "
                                 "rows in the sandbox", "none"),
    "tenancy_one_account": ("not_judged", "the sandbox's rows hold one account only", "measure_by_hand"),
    "tenancy_no_shared_values": ("not_judged", "no key column to share between two accounts", "measure_by_hand"),
    # shared
    "negligible_gain": ("nothing_to_gain", "Low value fix: verified, and it saves under [blockers] negligible_saved_ms per run", "none"),
    "no_caller": ("nothing_to_gain", "no code path reaches it (no caller and no entry point found)", "none"),
    "no_candidate": ("not_judged", "the statement has no runnable form (a run-time part, or a table is not defined)", "ask_agent_for_statement"),
    "statement_known_at_run_time": ("not_judged", "a part of the statement is only known at run time", "ask_agent_for_statement"),
    "sandbox_table_not_loaded": ("not_judged", "a table it reads was not built in the sandbox", "fix_table_build"),
    "sandbox_could_not_run": ("not_judged", "the sandbox could not run it", "read_the_server_error"),
    "other_engine_run": ("not_judged", "its engine is not this benchmark's", "run_codecop_bench_for_that_engine"),
    "bench_not_run": ("not_judged", "not measured: the bench did not reach it", "run_codecop_bench"),
}
RULES = ("count", "substring", "fulltext", "together", "keyset", "bulkwrite", "capped", "series", "tenancy")


def settings_of(config: dict | None) -> dict:
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    for k, v in (config or {}).items():
        if k not in DEFAULTS:
            continue
        d = DEFAULTS[k]
        if isinstance(d, list) and isinstance(v, list) and all(isinstance(x, (int, float)) for x in v):
            out[k] = [float(x) for x in v]
        elif isinstance(d, (int, float)) and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = type(d)(v)
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def done(reason: str, **evidence) -> dict:
    state, _words, step = REASONS[reason]
    return {"state": state, "reason": reason, "next_step": step, **({"evidence": evidence} if evidence else {})}


def _modules():
    from . import bulkwrite, capped, count, fulltext, keyset, series, substring, tenancy, together
    return {"count": count, "substring": substring, "fulltext": fulltext, "together": together, "keyset": keyset, "bulkwrite": bulkwrite,
            "capped": capped, "series": series, "tenancy": tenancy}


def prepare(inventory: dict, rank: dict | None, settings: dict | None = None, root=None) -> list[dict]:
    """Every rule's plans: per call site (or per searched column), the statement, the variant or why not."""
    cfg = settings_of(settings)
    plans: list[dict] = []
    sites = {str(s.get("id")): s for s in inventory.get("call_sites") or []}
    for name, mod in _modules().items():
        try:
            got = mod.plans(inventory, rank or {}, cfg, root)
        except Exception as e:      # noqa: BLE001 -- one rule that fails leaves the others
            got = [{"rule": name, "skip": "sandbox_could_not_run", "error": f"{type(e).__name__}: {e}"[:300]}]
        seen_plans: set = set()
        for p in got:
            p.setdefault("rule", name)
            # one site split into several statements that read alike (the arms of a fragment): measured once
            key = (name, p.get("file"), p.get("line"), (p.get("cand") or {}).get("baseline_sql") or p.get("column") or "", p.get("skip") or "")
            if key in seen_plans:
                continue
            seen_plans.add(key)
            s = sites.get(str(p.get("site_id"))) if p.get("site_id") else None
            # (a read the client cuts is no saving to weigh: a caller the trace missed, a page or an edge function, is kept)
            if s is not None and not p.get("skip") and name not in ("capped", "tenancy") and not s.get("origins") and not s.get("loop_context") and not int(s.get("origin_count") or 0):
                # dead code as far as the call graph can tell (a repository method nothing calls): nothing is measured and
                # nothing is called a win; a gap in the trace shows here too, so the reason says what was not found
                p["skip"] = "no_caller"
            p["id"] = f"SH-{len(plans) + 1:03d}"
            plans.append(p)
    over = max(0, len(plans) - int(cfg["max_plans"]))
    if over:
        for p in plans[int(cfg["max_plans"]):]:
            p["skip"], p["over_max"] = "bench_not_run", True
    return plans


def run_plan(sb, plan: dict, cfg: dict, tables=None, profile=None, log=lambda msg: None) -> dict:
    mod = _modules()[plan["rule"]]
    started = time.monotonic()
    out = {"id": plan["id"]}
    bad = [t["name"] for t in tables or [] if not t.get("ok") and t["name"].replace('"', "").split(".")[-1].lower() in plan.get("tables", [])]
    if bad:
        return {**out, "skip": "sandbox_table_not_loaded", "tables_not_built": bad}
    try:
        got = mod.run(sb, plan, cfg, profile, log)
    except Exception as e:      # noqa: BLE001 -- one statement CodeCop could not handle is its own result
        got = {"skip": "sandbox_could_not_run", "error": f"{type(e).__name__}: {e}"[:400]}
    out.update(got)
    out["seconds"] = round(time.monotonic() - started, 2)
    o = outcome(plan, out)
    log(f"shape {plan['id']} {plan['rule']} ({plan.get('symbol') or plan.get('file')}:{plan.get('line')}): {o['state']} ({o['reason']})")
    return out


def outcome(plan: dict, result: dict | None) -> dict:
    if plan.get("skip"):
        # a flag's own words: why, the fix in words, the question for the user's agent (checks.py), what else it found
        return done(plan["skip"], **{k: plan[k] for k in ("why", "fix", "check", "notes", "proposal") if plan.get(k)})
    if result is None:
        mod = _modules().get(plan.get("rule"))
        return mod.outcome(plan, {}) if getattr(mod, "NO_SANDBOX", False) else done("bench_not_run")
    if result.get("skip"):
        return done(result["skip"], **({"error": result["error"]} if result.get("error") else {}))
    return _modules()[plan["rule"]].outcome(plan, result)


class Collector:
    """bench.run's per-load-group hook: each plan whose tables this group loaded runs at every scale; the largest stays."""

    def __init__(self, plans: list[dict], settings: dict | None = None, log=lambda msg: None):
        self.plans, self.cfg, self.log = plans, settings_of(settings), log
        self.done: dict[str, dict] = {}
        self.by_scale: dict[str, list[dict]] = {}
        self.spent = 0.0

    def __call__(self, sb, tables, profile, fraction, findings=None):
        limit = float(self.cfg.get("max_bench_seconds") or 0)
        began = time.monotonic()
        try:
            return self._run(sb, tables, profile, fraction, (began + limit - self.spent) if limit else None)
        finally:
            self.spent += time.monotonic() - began

    def _run(self, sb, tables, profile, fraction, until):
        loaded = {t["name"].replace('"', "").split(".")[-1].lower() for t in tables or [] if t.get("ok")}
        built = {t["name"].replace('"', "").split(".")[-1].lower() for t in tables or []}
        from .. import benchorder
        for p in benchorder.hottest(self.plans, lambda p: p.get("finding") or (p.get("cand") or {}).get("finding")):
            if p.get("skip") or not p.get("tables"):
                continue
            if self.done.get(p["id"], {}).get("fraction", -1) >= fraction:
                continue
            if benchorder.checkpoint() or (until is not None and time.monotonic() >= until):
                break       # the time budget's mode "stop"
            need = set(p["tables"])
            if not need <= built:
                continue        # another load group holds its tables
            r = run_plan(sb, p, self.cfg, tables, profile, self.log) if need <= loaded else \
                {"id": p["id"], "skip": "sandbox_table_not_loaded", "tables_not_built": sorted(need - loaded)}
            r["fraction"] = fraction
            self.by_scale.setdefault(p["id"], []).append({k: v for k, v in r.items() if k not in ("id",)})
            self.done[p["id"]] = r
        return None


def _public(p: dict) -> dict:
    return {k: v for k, v in p.items() if k not in ("cand",)}


def results_doc(plans: list[dict], collector: Collector | None, engine: str | None = None) -> dict:
    entries = []
    for p in plans:
        r = collector.done.get(p["id"]) if collector else None
        e = _public(p)
        if p.get("cand"):
            e["statement"] = p["cand"].get("baseline_sql")
        e["result"] = r
        if collector and len(collector.by_scale.get(p["id"]) or []) > 1:
            e["scales"] = [{k: s.get(k) for k in ("fraction", "skip", "summary") if s.get(k) is not None} for s in collector.by_scale[p["id"]]]
        e["outcome"] = outcome(p, r)
        entries.append(e)
    states = {s: 0 for s in STATES}
    by_rule: dict[str, dict] = {}
    reasons: dict[str, int] = {}
    for e in entries:
        st = e["outcome"]["state"]
        states[st] += 1
        reasons[e["outcome"]["reason"]] = reasons.get(e["outcome"]["reason"], 0) + 1
        by_rule.setdefault(e["rule"], {s: 0 for s in STATES})[st] += 1
    return {"schema_version": SCHEMA_VERSION, "generated_at": now(), "engine": engine, "plans": entries,
            "outcomes": {"states": states, "reasons": reasons, "by_rule": by_rule}}


def load(out_dir) -> dict | None:
    from pathlib import Path
    p = Path(out_dir) / FILE
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except (OSError, ValueError):
        return None


def site_plan(s: dict, rule: str, **extra) -> dict:
    """The common fields of a plan made for one call site."""
    return {"rule": rule, "site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol"),
            "engine": s.get("engine") or "", "role": s.get("role"), **extra}


def candidate_for(s: dict, rank: dict, inventory: dict, by_site: dict | None = None):
    """(candidate, synthesized?) for a read site: the ranked or baseline candidate, else one made by rule from its SQL."""
    by_site = by_site if by_site is not None else candidates_by_site(rank)
    c = by_site.get(str(s.get("id")))
    if c is not None:
        return c, False
    from .common import definitions
    defs = definitions(rank)
    if not defs:
        return None, False
    from ..loopbench import synthesize
    c, _why = synthesize(s, defs, rank.get("engine") or "", inventory)
    return c, c is not None


def candidates_by_site(rank: dict, writes: bool = False) -> dict:
    out = {}
    for c in rank.get("candidates") or []:
        if not c.get("baseline_sql") or c.get("sql_from") == "query_log" or (isinstance(c.get("write"), dict) != writes):
            continue
        for sid in [c.get("id")] + list(c.get("site_ids") or []):
            if sid:
                out.setdefault(str(sid), c)
    return out


def unbound(cand: dict) -> list[str]:
    from ..blockers import unbound_parts
    return unbound_parts(cand["baseline_sql"], set(cand.get("params") or {}) | set(cand.get("synthesized") or {}))
