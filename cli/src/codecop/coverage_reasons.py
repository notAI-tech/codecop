"""Why a query or write call site has no outcome: one reason and one next step per site, from a fixed vocabulary.

Shared by every package that moves sites down the coverage funnel (coverage.py counts them). A package that adds a
way for a site to be lost adds its reason here with `register`, in the report's wording, at import time of its own
module or in the table below; codes are never renamed once a scan has stored them (old codes stay readable).

Each reason belongs to the funnel stage the site stopped before:
  obtained  the statement text was not obtained (missed by discovery, no text, run-time parts)
  plans     a statement exists but does not parse or plan against the schema
  runs      a valid statement was never run with rows in the sandbox (engine, never asked, sandbox failure)
  outcome   its baseline ran, but no outcome was reached (variants not asked or not covered, sameness not shown)

`next_step` is one action, as words for people; `action` is a stable code for machines (the console and the
management API group by it). Adding a reason: `register("table_not_pulled", "plans", "Table in a database that was not
pulled", "pull its database", "pull_database")`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

STAGES = ("obtained", "plans", "runs", "outcome")


@dataclass(frozen=True)
class Reason:
    code: str
    stage: str          # one of STAGES: the stage the site did not reach
    label: str          # the report's wording, for tables and the console
    next_step: str      # one action, as words
    action: str         # the same action as a stable code

    def to_dict(self) -> dict:
        return asdict(self)


REGISTRY: dict[str, Reason] = {}


def register(code: str, stage: str, label: str, next_step: str, action: str = "") -> Reason:
    """Adds (or, with the same code, replaces) one reason. Raises on an unknown stage."""
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {', '.join(STAGES)}, not {stage!r}")
    r = Reason(code, stage, label, next_step, action or code)
    REGISTRY[code] = r
    return r


def get(code: str) -> Reason:
    """The reason for a code. A code nobody registered (a newer scan's) is still shown, at the
    outcome stage, with its code as its label: never dropped, never a crash."""
    return REGISTRY.get(code) or Reason(code, "outcome", code.replace("_", " "), "see the site", "see_site")


def vocabulary() -> list[dict]:
    """Every registered reason, in funnel order: for `codecop coverage --json`, the bundle and the console."""
    order = {s: i for i, s in enumerate(STAGES)}
    return [r.to_dict() for r in sorted(REGISTRY.values(), key=lambda r: order[r.stage])]


# ---- the vocabulary today ----------------------
# obtained
register("missed_by_discovery", "obtained", "Library discovery does not read", "add discovery for the library", "discover_library")
register("no_statement_text", "obtained", "No statement text", "tag the query at the client helper", "add_query_tag")
register("run_time_parts", "obtained", "Run-time parts not resolved", "capture a representative statement or resolve the runtime expressions", "resolve_run_time_parts")
register("sql_cut_off", "obtained", "Not measured: SQL cut off",
         "raise part_text_chars under [discover] in codecop.toml: a run-time part's text was longer", "raise_part_text_chars")
# plans
register("does_not_parse", "plans", "Does not parse", "report the statement: CodeCop's parser does not read it", "report_parser_gap")
register("does_not_plan", "plans", "Does not plan against the schema", "check the table definitions CodeCop built", "fix_definitions")
register("no_base_table", "plans", "No base table identified",
         "check whether this is a standalone expression or part of a larger query", "check_statement_context")
register("table_not_pulled", "plans", "Table in a database that was not pulled",
         "pull its database: codecop db pull --database <name> (repeatable; each database is kept)", "pull_database")
register("reads_a_view", "plans", "Reads a view the repository defines", "the current view or its dependencies could not be built for this engine", "build_views")
register("piece_whole_not_found", "plans", "Piece of a longer statement whose whole was not found",
         "tag the query at the client helper", "add_query_tag")
# the baseline pass and its plan gate: a placeholder nothing types; the pass's own statement limit
register("parameter_not_typed", "plans", "A parameter's type is not known", "add typed parameters for it", "typed_parameters")
register("over_max_statements", "runs", "Over the baseline pass's statement limit", "raise [baseline] max_statements", "raise_baseline_limit")
# runs: never sent
register("engine_unknown", "runs", "Engine unknown", "set the engine ([discover] default_engine)", "set_engine")
register("other_engine", "runs", "Other engine: the scan ran one engine", "scan every engine (--engine auto)", "scan_every_engine")
register("engine_not_benchmarkable", "runs", "Engine CodeCop has no sandbox for", "no sandbox for this engine yet", "engine_support")
register("write_never_benchmarked", "runs", "Write: found, never benchmarked", "benchmark writes as statements", "benchmark_writes")
register("select_never_asked", "runs", "SELECT never asked about (rank depth cap, role, rule)", "run the baseline pass for every valid SELECT",
         "baseline_pass")
register("asked_no_outcome", "runs", "Asked, no answer recorded", "rank again", "rank_again")
# runs: sent, and the run says why it did not run with rows (blockers.REASONS["not_judged"])
register("parameters_match_no_rows", "runs", "Parameters match no rows", "pull value distributions · or mark the table empty", "pull_values")
register("sandbox_table_not_loaded", "runs", "Table not built in the sandbox", "check the table definition and data profile", "fix_table_build")
register("sandbox_out_of_resources", "runs", "Sandbox ran out of disk or memory (environment)",
         "free disk or memory where the sandbox runs, then `codecop scan --continue`; the table is not the cause", "free_sandbox_space")
register("definition_incomplete", "runs", "Table definition incomplete", "pull the real catalog", "pull_catalog")
register("read_inside_its_window", "runs", "Read inside its own time window", "pull value distributions or production sizes", "pull_values")
register("table_definition_inferred", "runs", "Table definition inferred", "add the table's definition or pull the real catalog", "pull_catalog")
register("sandbox_could_not_run", "runs", "Reached the sandbox and failed there", "see the sandbox error on the query", "see_sandbox_error")
register("internal_error", "runs", "Could not be judged: internal error", "see errors.log under its id", "see_errors_log")
register("sandbox_lost", "runs", "Sandbox stopped during the run", "run bench again", "rerun_bench")
register("baseline_timed_out", "runs", "Baseline timed out", "raise the bench timeout", "raise_timeout")
register("bench_not_run", "runs", "Bench not run", "run codecop bench", "run_bench")
register("time_budget", "runs", "Not measured yet: time budget", "continue: codecop scan --continue", "continue_scan")
register("assembled_needs_pull", "runs", "Assembled at run time: needs the query log", "connect a read-only pull", "connect_read_only_pull")
register("assembled_not_seen", "runs", "Assembled at run time: not seen in the query log", "longer production window · or add a query tag",
         "longer_window_or_add_tag")
register("assembled_shape_rejected", "runs", "Observed shape could not be made runnable", "none on your side: CodeCop's defect", "none_codecop_side")
register("sql_from_outside_code", "runs", "SQL comes from outside the code", "nothing to do at this site", "nothing_at_this_site")
register("sql_too_long_for_agent", "runs", "Statement too long for the agent", "raise rank.max_sql_chars", "raise_rank_max_sql_chars")
register("agent_no_answer", "runs", "The agent gave no answer", "rank again", "rank_again")
register("agent_failed", "runs", "The agent call failed", "rank again", "rank_again")
register("budget_reached", "runs", "Run budget reached", "raise the budget", "raise_budget")
register("not_a_candidate", "runs", "Not made a candidate", "run the baseline pass for every valid SELECT", "baseline_pass")
register("evidence_only", "runs", "Shown as evidence, not benchmarked", "run the baseline pass for every valid SELECT", "baseline_pass")
# outcome: its baseline ran
register("measured_not_reviewed", "outcome", "Benchmarked, awaiting review", "review the measurement", "review_the_measurement")
register("loop_awaiting_outcome", "outcome", "Loop member ran, verdict pending", "check the loop size and comparison", "see_comparison")
register("variants_not_asked", "outcome", "Baseline ran, no variant asked for", "ask the agent for variants", "ask_agent_for_variants")
register("join_not_asked", "outcome", "Join flagged, no variant asked for", "ask the agent for join variants", "ask_agent_for_join_variants")
register("variants_not_covered", "outcome", "Baseline ran, variants not covered", "longer production window",
         "cover_variants")
register("sameness_not_shown", "outcome", "Same result not shown", "see the comparison on the query", "see_comparison")
register("sandbox_unlike_production", "outcome", "Measured on data unlike production", "pull value distributions", "pull_values")
register("insert_cost_not_measured", "outcome", "Insert cost not measured", "run bench with inserts measured", "measure_inserts")
register("depends_on_state_share", "outcome", "Gain depends on the share of rows in its states", "pull value distributions", "pull_values")

# writes.py registers the reasons a write site stops at: loaded here so every reader of the vocabulary has them
try:
    from . import writes as _writes  # noqa: F401,E402
except ImportError:      # pragma: no cover - a tree without writes.py
    pass
