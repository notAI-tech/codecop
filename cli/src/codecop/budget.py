"""One run, one budget: every paid step of a scan under one ceiling, one ledger, one queue.

What rules and the sandbox cannot judge goes into one queue (statements to rank, production statements that need
variants, scenario variants, loop members, scan groups, join statements, table sizes), deduplicated and ordered by
value: with a pull, the measured share of the database's reads; without one, request paths and recurring work first,
then the rest of the app and job code. Tests, migrations, scripts, tooling, other engines and what a rule set aside never
enter it. The run spends in that order until the queue is empty or the budget is reached; every item it did not ask
about keeps the step that would judge it and its estimate ("not asked yet").

Every agent call goes through `Run.wrap(runner)`: one ledger (`agent_ledger.json` in the out dir, cumulative over runs)
records the step, the items, the estimate, what the agent CLI reported it cost and how long it took, and a call is not
started when what is left of the budget could not pay for it. Costs are the agent CLI's figures at API rates: billed to an
API key, or, on a plan login, an estimate of usage ("usage", never a bill).

Settings under `[agent]` in codecop.toml (AGENT_DEFAULTS); the defaults are generous: the budget is a guard for a large repository,
not a target.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import passprice
from .agent import AgentError

LEDGER_FILE = "agent_ledger.json"
PLAN_FILE = "agent_plan.json"
CONSENT_FILE = "agent_budget.json"      # in the repository's state dir (statedir.file): a budget above confirm_above_usd that was confirmed for it

AGENT_DEFAULTS = {
    "budget_usd": 50.0,                 # one ceiling for the whole run, every paid step, est. at API rates
    "bump_usd": 10.0,                   # what the run may spend past its budget, only to finish issues it already found (BUMP):
                                        # the proof of a lead the hunt rates worth doing and the review of measured findings.
                                        # Never a hunt, rank, profile or any other step. 0: the budget is hard
    "bump_share": 0.25,                 # and at most this share of the run's budget ($50 -> $10, $5 -> $1.25). 0: no share cap
    "confirm_above_usd": 100.0,         # a budget above this (from settings) is confirmed once per repository
    "pr_budget_usd": 5.0,               # the budget of a `--changed-since` scan; with pr_budget_scale its floor (prbudget.py)
    "pr_budget_cap_usd": 15.0,          # ... raised to what reading the whole change once and one proof need, at most this
    "pr_budget_scale": True,            # off: a `--changed-since` scan's budget is pr_budget_usd, whatever the change
    "concurrency": 6,                   # agent calls at a time
    "call_timeout_s": 1800,             # one agent call; a rank batch that times out is asked again in two halves
    "min_call_usd": 0.5,                # a call is not started with less than this left: it could not finish
    "max_call_usd": 5.0,                # what one call may spend (and holds of the budget while it runs) when its step gives
                                        # no cap of its own: calls side by side must not each hold everything that is left
    "turn_usd": 0.15,                   # what one turn of a call may cost: the agent CLI stops a call at its cap only between
                                        # turns, so each call holds this much more than the cap it is given
    "cost_per_item_usd_low": 0.03,      # the first-run prior per item (a rough prior)
    "cost_per_item_usd_high": 0.06,     # ... after the first calls the repository's own ledger decides (learned)
    "cost_per_table_usd_low": 0.03,     # the profile step per table (a rough prior; its call's cap is the high end)
    "cost_per_table_usd_high": 0.10,
    "table_sizes_min_cap_usd": 0.30,    # the least a table-sizes call is capped at (finished calls for 2-3 tables: $0.19-0.23):
                                        # with less free it asks fewer tables, not none (cli._profile_fewer)
    "cost_per_assembled_usd_low": 0.10,   # a query written out from its builder (`rank --focus assembled`): the agent reads
    "cost_per_assembled_usd_high": 0.40,  # ... the builder and its callers, so more than a rank item; learned after the first calls
    # assemble fast tier first (asmcascade.py): kept answers cost the fast tier's price, the rest the scan model's; the plan
    # prices an assembled statement at this share of the prior above until the ledger knows
    "assemble_fast_first": True,
    "assemble_fast_share": 0.6,
    "areas_call_usd_low": 0.05,         # the one call that classifies the code areas
    "areas_call_usd_high": 0.30,
    # a hunt pass is priced by the files it reads (passprice.py): its reading plan plus this many (schema, routes, shared
    # modules), at most pass_max_files within its tool calls, at what finished passes cost per file (this repository's,
    # then this machine's once there are pass_min_rows of the step, then the shipped prior); pass_store_rows kept per step
    "pass_base_files": 12,
    "pass_max_files": 36,
    "pass_min_rows": 5,
    "pass_store_rows": 60,
    "call_usd_low": 0.05,               # what one call costs at least, however few items it asks about
    "call_usd_high": 0.15,
    "seconds_per_call_low": 45,
    "seconds_per_call_high": 320,
    "api_key_first_run_wait_s": 5,      # the first run billed to an API key waits this long after the plan (Ctrl-C spends nothing)
    "discovery_share": 0.3,             # the plan fits what is asked before or beside the hunts (code areas, table sizes,
                                        # statements, the other questions) up to this share of the budget before the lead
                                        # proofs; the proofs keep the rest, and what either does not spend flows on
    "top_up_rounds": 3,                 # statements the plan's estimate left out are asked in up to this many more passes
                                        # while the money really left pays for them at what the batches so far cost (0: off)
    # the agent CLI said the account cannot run more now (agent.UsageLimitError): a pause, not a failure
    "limit_retries": 6,                 # a rate limit (429) or an overloaded service: the call is tried again this many times
    "limit_backoff_s": 30,              # ... first after this long, then twice as long each time (at most limit_backoff_max_s)
    "limit_backoff_max_s": 600,
    "usage_limit_wait_max_s": 1800,     # the plan's usage window is used up: wait for its reset when it is at most this far
                                        # away, then go on; further away, nothing more is asked in this run (the next scan
                                        # continues from what is stored, nothing paid twice)
}
# items asked in one call, per step: loops and groups follow [loops] agent_sites_per_call and [groupbench]
# agent_groups_per_call (scan copies them in), the others [agent] items_per_call
SIDE_BY_SIDE = ("loops", "groups", "review")    # steps whose calls run side by side with no cap of their own (BudgetRunner)
# small calls whose floor is their own measured size, not min_call_usd (call_floor); PRIOR_FLOOR: before two are measured,
# the step's prior high end (a $0.08 question batch must not be refused for want of $0.50)
SMALL_CALLS = SIDE_BY_SIDE + ("finder_ask", "census", "plan_repair", "kind_llm", "ui_review", "ui_prove")
PRIOR_FLOOR = ("finder_ask", "census", "plan_repair", "kind_llm")
# small calls whose floor follows their first done call already (half again plus a turn): the frontend review and probe
# calls cost $0.13-0.26 and their run has a handful of them, so waiting for two kept the third from starting
ONE_CALL_FLOOR = ("ui_review", "ui_prove")
# steps registered `small` (register_queue_kind): a call starts with its own estimate's high end plus a turn when that is
# less than min_call_usd (the map's calls cost cents: a $0.50 map must not stop after its first call)
SIZED_STEPS: set[str] = set()
# queue kinds planned before every other and whose money the run keeps for them (Run.keep) once the plan chose them: the
# hunts (database and general pass), then the proof of each lead they rate worth doing, one item per lead, the two
# provers' leads interleaved best first (lead_score); the asks before them get discovery_share first (plan)
KEPT_FIRST = ("hunt", "hunt_general", "prove", "prove_general")
# a pull request (`--changed-since`): the money goes first to reading the change (the passes scoped to it), then to one
# proof, then to statement questions (owner: read first)
READING = ("hunt", "hunt_general", "hunt_checklist", "finder_ask")
# a full scan: each reading pass once (the database hunt, the general hunt, the checklist), then the finders' questions
# (cheap, each raise is a lead), then one proof, are planned before the questions; the questions keep discovery_share;
# then more proofs, then what is left of the questions (the plan's order, said in order_lines). Their money is kept like a
# pull request's reading (keep_first). The likely tier's reviews of the leads they are expected to raise are kept before
# all of it, with the review's reserve (likely.money, Run.keep(TIER_KEEP))
FULL_READING = ("hunt", "hunt_general", "hunt_checklist")


def pr_scan() -> bool:
    from . import changed
    return changed.ACTIVE is not None


def reading_usd(items: list[dict], estimator) -> float:
    """A pull request's reading of the change (READING) and its first proof, at the middle of their estimates: what this
    engine asks the scan's split for before the rest is shared by weight (scanplan.split). 0 outside a pull request."""
    if not pr_scan():
        return 0.0
    total, proof = 0.0, False
    for it in items:
        k = it.get("kind")
        if k in READING or (k in PER_LEAD and not proof):
            lo, hi = estimator.range(STEP_OF.get(k, k), int(it.get("units") or 1))
            total += (lo + hi) / 2
            proof = proof or k in PER_LEAD
    return round(total, 4)
# steps whose item is a lead of several calls: only its first call counts the item (prover._ask), every call its cost
PER_LEAD = ("prove", "prove_general")
# steps whose later calls count no item of their own: a finder batch the fast tier answered first and the best tier asked
# again in part (finders/ask.py) is one unit, and so is a model-call question (kinds/llm/ask.py); its price is every
# call's cost over the units
EVERY_CALL = PER_LEAD + ("finder_ask", "kind_llm")
# The bump: a run that reached its budget may pass it by `bump_usd`, only to finish issues it already found. The review
# of measured findings ("review") always may; a prover's call only for a lead the hunt rates worth doing (it says so
# with tell(..., bump=True)); no other step ever does. A hosted job's organisation setting comes in BUMP_ENV and wins
# over codecop.toml. Never on a budget of zero (spends nothing) and never on a free pass (no run).
BUMP = ("review",)
BUMP_ENV = "CODECOP_BUMP_USD"
# assemble 6, not 8: its first call runs alone (rank.run_plan) and is slow per statement, and its cost is per statement
# (the builder each one reads), not per call; rank stays 40: a rank call's shared context is a small part of its cost
ITEMS_PER_CALL = {"rank": 40, "observed": 20, "scenario": 20, "assemble": 6, "loops": 12, "groups": 8}
# A list, not a tuple: a kind of finding (kinds/) adds its own question kind with register_queue_kind.
KINDS = ["statement", "assembled", "observed_variant", "scenario_variant", "loop", "group", "table_profile", "areas"]
STEP_OF = {"statement": "rank", "assembled": "assemble", "observed_variant": "observed", "scenario_variant": "scenario", "loop": "loops",
           "group": "groups", "table_profile": "profile", "areas": "areas"}
KIND_LABEL = {"statement": "statements", "assembled": "statements built at run time", "observed_variant": "observed variants",
              "scenario_variant": "scenario variants", "loop": "loops", "group": "groups", "table_profile": "table sizes",
              "areas": "code areas"}
# The step command that judges one item when it is not asked in this run (also what `next_step` names).
NEXT_STEP = {"statement": "ask_agent_to_rank", "assembled": "ask_agent_to_assemble", "observed_variant": "ask_agent_for_observed_variant",
             "scenario_variant": "ask_agent_for_scenario_variant", "loop": "ask_agent_for_loop_variant",
             "group": "ask_agent_for_group_variant", "table_profile": "ask_agent_for_table_profile", "areas": "ask_agent_for_areas"}


# A registered kind's first-run prior per item (low, high), before its own ledger has calls.
STEP_COST: dict[str, tuple[float, float]] = {"census": (0.005, 0.03),     # census.py: one chunk of file text, fast tier
                                             "plan_repair": (0.005, 0.03)}  # planagent.py: one statement the gate cannot plan, fast tier


def register_queue_kind(kind: str, *, step: str, label: str, next_step: str, items_per_call: int = 20,
                        cost: tuple[float, float] = (0.03, 0.06), small: bool = False) -> None:
    """Add a question kind of a kind of finding (kinds/__init__.py) to the one queue: its step, its words, its next step,
    items per call and the prior per item. The same name again replaces it."""
    if kind not in KINDS:
        KINDS.append(kind)
    STEP_OF[kind], KIND_LABEL[kind], NEXT_STEP[kind] = step, label, next_step
    ITEMS_PER_CALL[step] = int(items_per_call)
    STEP_COST[step] = (float(cost[0]), float(cost[1]))
    if small:
        SIZED_STEPS.add(step)


def agent_settings(config: dict | None, review: dict | None = None) -> dict:
    """The `[agent]` table of codecop.toml over the defaults. Numbers must be zero or more; `items_per_call` is a table of whole
    numbers above zero by step (rank, observed, scenario); `budget_usd = "none"` (or false) means no ceiling. `review`: the
    `[review]` table, whose older `over_budget_usd` is the bump while `[agent] bump_usd` is not set."""
    cfg = dict(config or {})
    old = review.get("over_budget_usd") if isinstance(review, dict) else None
    if cfg.get("bump_usd") is None and old is not None:
        cfg["bump_usd"] = old
    out = dict(AGENT_DEFAULTS)
    for key, default in AGENT_DEFAULTS.items():
        value = cfg.get(key)
        if value is None:
            continue
        if key == "budget_usd" and (value is False or str(value).strip().lower() in ("none", "off", "unlimited")):
            out[key] = None
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"agent.{key} must be true or false.")
            out[key] = value
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"agent.{key} must be a number of zero or more.")
        out[key] = type(default)(value)
    per = dict(ITEMS_PER_CALL)
    for key, value in (cfg.get("items_per_call") or {}).items():
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"agent.items_per_call.{key} must be a whole number above zero.")
        per[key] = value
    out["items_per_call"] = per
    out["concurrency"] = max(int(out["concurrency"]), 1)
    out["call_timeout_s"] = max(int(out["call_timeout_s"]), 1)
    return out


def bump_of(settings: dict, budget_usd: float | None = None) -> float:
    """The bump in effect: a hosted job's (BUMP_ENV), else `[agent] bump_usd`; with a budget, at most `bump_share` of it."""
    raw = os.environ.get(BUMP_ENV, "").strip()
    if raw:
        try:
            usd = max(float(raw), 0.0)
        except ValueError:
            usd = 0.0
    else:
        usd = max(float(settings.get("bump_usd") or 0.0), 0.0)
    share = max(float(settings.get("bump_share") or 0.0), 0.0)
    if budget_usd and share:
        usd = min(usd, share * float(budget_usd))
    return usd


def parse_budget(text: str | float | None) -> tuple[bool, float | None]:
    """(given, value) for a `--budget` value: a number of dollars, or `none` for no ceiling. Not given: (False, None)."""
    if text is None or (isinstance(text, str) and not text.strip()):
        return False, None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        if text < 0:
            raise ValueError("--budget must be zero or more, or `none`.")
        return True, float(text)
    t = str(text).strip().lower().lstrip("$")
    if t in ("none", "off", "unlimited", "no"):
        return True, None
    try:
        value = float(t)
    except ValueError as e:
        raise ValueError(f"--budget must be a number of dollars or `none`, not {text!r}.") from e
    if value < 0:
        raise ValueError("--budget must be zero or more, or `none`.")
    return True, value


def billing_mode(runner=None) -> str:
    """`api_key` or `plan` (the agent CLI's own login), from the runner when there is one."""
    if runner is not None and hasattr(runner, "billing_mode"):
        try:
            return runner.billing_mode()
        except Exception:
            pass
    try:
        from . import agent
        return agent.runner_class()().billing_mode()
    except Exception:
        return "api_key" if os.environ.get("ANTHROPIC_API_KEY") else "plan"


def money(amount: float | None, billing: str, *, approx: bool = True) -> str:
    """A figure the way a person reads it: `usage ≈ $5.10` on a plan login (not billed per token), `cost $5.10` on an API key."""
    if amount is None:
        return "no limit"
    if billing == "api_key":
        return f"cost ${amount:,.2f}"
    return f"usage {'≈ ' if approx else ''}${amount:,.2f}"


def basis(billing: str) -> str:
    return ("billed to the API key, as reported by the agent CLI" if billing == "api_key"
            else "est. at API rates; plan login, not billed per token" if billing == "plan" else "est. at API rates")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except (OSError, ValueError):
        return default


# ---- the ledger -------------------------------------------------------------------------------------------------------

def load_ledger(out_dir: Path | None) -> dict:
    data = _read(out_dir / LEDGER_FILE, None) if out_dir else None
    if isinstance(data, dict) and isinstance(data.get("runs"), list):
        return data
    return {"schema_version": 1, "runs": []}


def ledger_total(ledger: dict) -> float:
    return round(sum(float(c.get("cost_usd") or 0) for r in ledger.get("runs") or [] for c in r.get("calls") or []), 4)


def learned_per_item(ledger: dict, step: str, every_call: bool = False) -> float | None:
    """What one item of this step cost on average in this repository's earlier calls (done calls that said how many items
    they asked about), or None before the first. `every_call`: the step's calls with no item of their own (a lead's
    repair and review calls after its first) count too."""
    cost = items = 0.0
    for r in ledger.get("runs") or []:
        for c in r.get("calls") or []:
            if c.get("step") == step and c.get("status") == "done" and float(c.get("cost_usd") or 0) > 0 \
                    and (every_call or int(c.get("items") or 0) > 0):
                cost += float(c["cost_usd"])
                items += int(c.get("items") or 0)
    return cost / items if items else None


class Estimator:
    """Cost ranges per item: the repository's own ledger once it has calls of a step, the settings' prior before that."""

    def __init__(self, settings: dict, ledger: dict | None = None, out_dir: Path | None = None):
        self.s, self.ledger, self.out_dir = settings, ledger or {"runs": []}, out_dir

    def per_item(self, step: str) -> tuple[float, float, str]:
        if step in passprice.STEPS:     # a hunt pass: the size of what it reads, at what finished passes cost per file
            return passprice.price(step, self.out_dir, self.ledger, self.s)[:3]
        if step == "profile":
            learned = learned_per_item(self.ledger, "profile")
            if learned:
                return round(learned * 0.8, 4), round(learned * 1.5, 4), "learned"
            return float(self.s["cost_per_table_usd_low"]), float(self.s["cost_per_table_usd_high"]), "prior"
        if step == "areas":
            return float(self.s["areas_call_usd_low"]), float(self.s["areas_call_usd_high"]), "prior"
        if step == "assemble":
            learned = learned_per_item(self.ledger, "assemble")
            if learned:
                return round(learned * 0.8, 4), round(learned * 1.5, 4), "learned"
            share = float(self.s.get("assemble_fast_share", 1.0)) if self.s.get("assemble_fast_first") else 1.0
            return (round(float(self.s["cost_per_assembled_usd_low"]) * share, 4), round(float(self.s["cost_per_assembled_usd_high"]) * share, 4),
                    "prior")
        if step in STEP_COST:
            learned = learned_per_item(self.ledger, step, every_call=step in EVERY_CALL)
            if learned:
                return round(learned * 0.8, 4), round(learned * 1.5, 4), "learned"
            return STEP_COST[step][0], STEP_COST[step][1], "prior"
        learned = learned_per_item(self.ledger, step) or (learned_per_item(self.ledger, "rank") if step != "rank" else None)
        if learned:
            return round(learned * 0.8, 4), round(learned * 1.5, 4), "learned"
        return float(self.s["cost_per_item_usd_low"]), float(self.s["cost_per_item_usd_high"]), "prior"

    def range(self, step: str, n: int) -> tuple[float, float]:
        lo, hi, _ = self.per_item(step)
        return round(lo * n, 2), round(hi * n, 2)

    def seconds(self, calls: int, concurrency: int) -> tuple[int, int]:
        waves = math.ceil(calls / max(concurrency, 1)) if calls else 0
        return int(waves * self.s["seconds_per_call_low"]), int(waves * self.s["seconds_per_call_high"])


class _Note(threading.local):
    step = ""
    items = 0
    estimate: tuple = (0.0, 0.0)
    about = ""          # the issue the next calls work on (a lead or finding ids): named when they pass the budget
    bump = False        # the next calls may use the bump (a prover's, for a lead rated worth doing)
    whole = False       # the next call needs its whole cap: not started rather than cut below it (table sizes)


class Gate:
    """At most `limit` agent calls at a time across every step of the run; the limit is lowered after a usage or rate
    limit (and never raised again in the run)."""

    def __init__(self, limit: int):
        self.limit = max(int(limit), 1)
        self.active = 0
        self.cond = threading.Condition()

    def __enter__(self):
        with self.cond:
            while self.active >= self.limit:
                self.cond.wait()
            self.active += 1
        return self

    def __exit__(self, *exc):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()
        return False

    def lower(self, to: int | None = None) -> int:
        with self.cond:
            self.limit = max(int(to if to is not None else self.limit // 2), 1)
            self.cond.notify_all()
            return self.limit


class Pool:
    """What the engines of one scan share when they run side by side, each in its own process (multi.scan_engines): one
    gate (agent calls at a time across every engine), one budget (what every engine spent and holds), and the sandbox,
    used by one engine at a time (`sandbox`, a lock). Made before the engine processes start (fork) and handed to each
    engine's Run (`pool=`)."""

    def __init__(self, budget_usd: float | None, concurrency: int, ctx=None):
        import multiprocessing as mp
        ctx = ctx or mp.get_context("fork")
        # the scan's budget, shared by the engine processes: a pull request's may rise with its change (prbudget.py)
        self._budget = ctx.Value("d", -1.0 if budget_usd is None else float(budget_usd), lock=False)
        self.cond = ctx.Condition(ctx.RLock())         # guards every value below; Runs of the pool use it as their lock
        self._limit = ctx.Value("i", max(int(concurrency), 1), lock=False)
        self._active = ctx.Value("i", 0, lock=False)
        self._spent = ctx.Value("d", 0.0, lock=False)
        self._reserved = ctx.Value("d", 0.0, lock=False)
        self._planned = ctx.Value("d", 0.0, lock=False)   # what the engines' plans so far may spend (their high estimates)
        self.sandbox = ctx.RLock()
        self.planned = ctx.Event()                      # the first engine made its plan (and its over-budget choice)
        self._choice = ctx.Array("c", 16)
        # one plan per scan (scanplan.py): the engines of the scan and the file their split is agreed in (set before fork)
        self.names: list[str] = []
        self.split_path: str = ""

    @property
    def budget(self) -> float | None:
        v = self._budget.value
        return None if v < 0 else v

    @budget.setter
    def budget(self, value: float | None) -> None:
        self._budget.value = -1.0 if value is None else max(float(value), 0.0)

    @property
    def spent(self) -> float:
        return self._spent.value

    @property
    def reserved(self) -> float:
        return self._reserved.value

    def add(self, spent: float = 0.0, reserved: float = 0.0) -> None:
        with self.cond:
            self._spent.value += spent
            self._reserved.value += reserved
            if reserved < 0 or spent:
                self.cond.notify_all()

    def plan_share(self) -> float | None:
        """What an engine that plans now may plan to spend: the scan's budget less what the engines that planned before it
        may spend (or have spent and hold, when that is more). None: no ceiling."""
        if self.budget is None:
            return None
        with self.cond:
            taken = max(self._spent.value + self._reserved.value, self._planned.value)
            return max(round(self.budget - taken, 6), 0.0)

    def commit(self, amount: float) -> None:
        """An engine's plan may spend up to `amount`: the engines that plan after it share what is left."""
        with self.cond:
            self._planned.value += max(float(amount or 0.0), 0.0)

    def release(self, amount: float) -> None:
        """An engine asked what it planned: what it committed is no longer held for it (its spend is counted as spent)."""
        with self.cond:
            self._planned.value = max(self._planned.value - max(float(amount or 0.0), 0.0), 0.0)
            self.cond.notify_all()

    def room_for(self, committed: float, spent: float, reserved: float = 0.0, *, below_zero: bool = False) -> float | None:
        """What one engine may still spend now: the budget less what every engine spent and holds, less what the other
        engines committed and have not spent or hold yet (what a running call of theirs holds comes out of their share
        once, not twice). `committed`, `spent`, `reserved`: this engine's. None: no ceiling. `below_zero`: how far past
        it is, as a negative amount (Run.left: a call the bump pays gets the bump less what is already past, not the
        whole bump again for every call)."""
        if self.budget is None:
            return None
        with self.cond:
            theirs = max(self._spent.value - spent, 0.0) + max(self._reserved.value - reserved, 0.0)
            others_left = max(self._planned.value - committed - theirs, 0.0)
            room = round(self.budget - self._spent.value - self._reserved.value - others_left, 6)
            return room if below_zero else max(room, 0.0)

    def chose(self, choice: str | None) -> None:
        """The first engine's answer to the over-budget question: the later engines start with it."""
        self._choice.value = (choice or "").encode()[:15]
        self.planned.set()

    @property
    def choice(self) -> str | None:
        return self._choice.value.decode() or None


class SharedGate:
    """Gate over a Pool: at most the pool's limit of agent calls at a time across the processes and threads that share it."""

    WAIT_S = 5.0        # a waiter looks again at least this often (a process that died holding a slot is not waited on forever)

    def __init__(self, pool: Pool):
        self.pool = pool
        self.cond = pool.cond

    @property
    def limit(self) -> int:
        return self.pool._limit.value

    @property
    def active(self) -> int:
        return self.pool._active.value

    def __enter__(self):
        with self.cond:
            while self.pool._active.value >= self.pool._limit.value:
                self.cond.wait(self.WAIT_S)
            self.pool._active.value += 1
        return self

    def __exit__(self, *exc):
        with self.cond:
            self.pool._active.value -= 1
            self.cond.notify_all()
        return False

    def lower(self, to: int | None = None) -> int:
        with self.cond:
            self.pool._limit.value = max(int(to if to is not None else self.pool._limit.value // 2), 1)
            self.cond.notify_all()
            return self.pool._limit.value


class Run:
    """One run's budget and its ledger. Thread-safe: rank's batches run side by side."""

    def __init__(self, out_dir: Path | None, budget_usd: float | None, *, settings: dict | None = None, billing: str = "plan",
                 run_id: str = "", on_call=None, basis_text: str = "", pool: Pool | None = None):
        self.out_dir = out_dir
        self.budget = budget_usd
        self.settings = settings or agent_settings(None)
        self.billing = billing
        # a Condition: a call that needs budget other calls hold waits for them (BudgetRunner._once)
        self.pool = pool
        self.lock = pool.cond if pool is not None else threading.Condition()
        self._spent = 0.0
        self._reserved = 0.0
        # money kept for a step before the others (keep(): the hunt and the proof of each lead it rates worth doing);
        # what that step's calls spent or hold since is taken off it
        self._keep: dict[str, float] = {}
        self._keep_used: dict[str, float] = {}
        self._held_by: dict[str, float] = {}
        self.review_reserve = 0.0       # kept for the review from the plan on (keep_review): extra proofs keep at least this
        self.review_tier = 0.0          # ... of which for the likely tier's leads (an estimate until the hunts answer)
        self.committed = 0.0            # with a pool: this engine's share of the scan's budget not given back (scanplan.py)
        self.review_wins = 0.0          # kept for the review of measured wins: no later keep goes under it (scanplan.py)
        self.plan: dict | None = None   # the run's plan (cli sets it): room_now keeps what its chosen asks still expect
        self.asks_done = False          # ... until they are all answered (generalcli.last_passes, after the review)
        self.calls: list[dict] = []
        self.on_call = on_call or (lambda call, run: None)
        self.note = _Note()
        self.stopped_by_budget = False
        # the agent CLI's usage or rate limit (agent.UsageLimitError): each event, and whether the run stopped asking
        self.limits: list[dict] = []
        self.stopped_by_limit: dict | None = None
        self.stopped_first = ""                 # "budget" or "usage_limit": what stopped the asking first
        # what calls may spend past the budget to finish found issues (BUMP); what they did, and for which issues
        self.bump_usd = bump_of(self.settings, budget_usd) if budget_usd else 0.0
        self.bumped_usd = 0.0
        self.bumped_for: list[str] = []
        self.gate = SharedGate(pool) if pool is not None else Gate(int(self.settings.get("concurrency") or 6))
        self.sleep = time.sleep                 # tests replace it
        self.ledger = load_ledger(out_dir)
        self.estimator = Estimator(self.settings, self.ledger, out_dir)
        self.record = {"run_id": run_id or now(), "started_at": now(), "budget_usd": budget_usd, "budget_basis": basis_text,
                       "billing": billing, "calls": self.calls, "limits": self.limits, "bump_usd": self.bump_usd}
        self.ledger["runs"].append(self.record)

    def on_limit(self, e, attempt: int) -> float | None:
        """After a call ran into a limit: the seconds to wait before it is tried again, or None when this run asks nothing
        more. Concurrency is halved (a usage limit: one call at a time)."""
        s = self.settings
        kind = getattr(e, "kind", "usage_limit")
        resets = getattr(e, "resets_at", None)
        wait: float | None
        if kind == "usage_limit":
            to = resets - time.time() if resets else None
            if to is not None and to <= float(s.get("usage_limit_wait_max_s", 1800)):
                wait = max(to, 0.0) + 15.0
            elif to is None and attempt < int(s.get("limit_retries", 6)):
                wait = min(float(s.get("limit_backoff_s", 30)) * (2 ** attempt), float(s.get("limit_backoff_max_s", 600)))
            else:
                wait = None
            after = self.gate.lower(1)
        else:
            wait = (min(float(s.get("limit_backoff_s", 30)) * (2 ** attempt), float(s.get("limit_backoff_max_s", 600)))
                    if attempt < int(s.get("limit_retries", 6)) else None)
            after = self.gate.lower()
        event = {"kind": kind, "at": now(), "attempt": attempt + 1, "concurrency_after": after,
                 **({"resets_at": datetime.fromtimestamp(resets, timezone.utc).isoformat(timespec="seconds")} if resets else {}),
                 **({"limit_type": e.limit_type} if getattr(e, "limit_type", "") else {}),
                 "waited_s": round(wait, 1) if wait is not None else None, "message": str(e)[:200]}
        with self.lock:
            self.limits.append(event)
            if wait is None and self.stopped_by_limit is None:
                self.stopped_by_limit = event
                self.stopped_first = self.stopped_first or "usage_limit"
        self.save()
        return wait

    # what this run spent and holds; with a pool, every change is also the pool's (one budget for every engine)
    @property
    def spent(self) -> float:
        return self._spent

    @spent.setter
    def spent(self, value: float) -> None:
        if self.pool is not None:
            self.pool.add(spent=value - self._spent)
        self._spent = value

    @property
    def reserved(self) -> float:
        return self._reserved

    @reserved.setter
    def reserved(self, value: float) -> None:
        if self.pool is not None:
            self.pool.add(reserved=value - self._reserved)
        freed = value < self._reserved
        self._reserved = value
        if freed:
            with self.lock:
                self.lock.notify_all()      # a call waiting for budget this one held

    def held(self) -> float:
        """What calls running now hold of the budget (every engine's, with a pool)."""
        return self.pool.reserved if self.pool is not None else self._reserved

    def keep(self, step: str, amount: float) -> None:
        """Keep `amount` of the budget for `step`'s calls: the other steps' calls see it as spent. Its own calls' spend and
        holds are taken off it from now on; keep(step, 0) gives back what is left of it."""
        with self.lock:
            if step == "review":        # the measured wins' reviews stay kept whatever else lowers the review's keep
                amount = max(float(amount or 0.0), float(self.review_wins or 0.0))
            self._keep[step] = max(float(amount or 0.0), 0.0)
            self._keep_used[step] = 0.0
            self.lock.notify_all()

    def kept(self, but: str = "") -> float:
        """What is kept now for steps other than `but` and not yet spent or held by them."""
        return round(sum(max(v - self._keep_used.get(s, 0.0) - self._held_by.get(s, 0.0), 0.0)
                         for s, v in self._keep.items() if s != but), 6)

    # what is left (for a call of `step`: what is kept for it counts as left): None means no ceiling
    def left(self, step: str = "") -> float | None:
        if self.budget is None:
            return None
        if self.pool is not None and self.pool.budget is not None:
            # every engine's spend and holds, and what the other engines' shares still hold for them (scanplan.py)
            return round(self.pool.room_for(self.committed, self.spent, self.reserved, below_zero=True) - self.kept(step), 6)
        return round(self.budget - self.spent - self.reserved - self.kept(step), 6)

    def remaining(self) -> float | None:
        if self.budget is None:
            return None
        if self.pool is not None and self.pool.budget is not None:
            return max(round(self.pool.budget - self.pool.spent, 6), 0.0)
        return max(round(self.budget - self.spent, 6), 0.0)

    def can_pay(self, amount: float) -> bool:
        left = self.left()
        return left is None or left >= max(float(amount), 0.0)

    def bump_for(self, step: str, worth_doing: bool = False) -> float:
        """What a call of `step` may spend past the budget (BUMP): the bump for the review and for a prover's call about a
        lead rated worth doing, else 0."""
        if not self.bump_usd or not (step in BUMP or (step in PER_LEAD and worth_doing)):
            return 0.0
        return self.bump_usd

    def _past(self, cost: float) -> float:
        """The part of a call's cost that is past the budget (every engine's, with a pool)."""
        budget, spent = ((self.pool.budget, self.pool.spent) if self.pool is not None and self.pool.budget is not None
                         else (self.budget, self.spent))
        if budget is None or cost <= 0:
            return 0.0
        return round(max(spent + cost - budget, 0.0) - max(spent - budget, 0.0), 6)

    def save(self) -> None:
        if not self.out_dir:
            return
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self.record["spent_usd"] = round(self.spent, 6)
            self.record["finished_at"] = now()
            if self.bumped_usd:
                self.record.update(bumped_usd=round(self.bumped_usd, 6), bumped_for=list(self.bumped_for))
            (self.out_dir / LEDGER_FILE).write_text(json.dumps(self.ledger, indent=1, ensure_ascii=False))
        except OSError:
            pass

    def tell(self, step: str, items: int = 0, estimate: tuple = (0.0, 0.0), about: str = "", bump: bool = False,
             whole: bool = False) -> None:
        """Say, for the calls this thread makes next, which step they belong to and how many items each asks about; `about`:
        the issue they work on; `bump`: a prover's calls for a lead rated worth doing (BUMP); `whole`: the next call
        needs its whole cap, or is not started."""
        self.note.step, self.note.items, self.note.estimate = step, int(items), tuple(estimate)
        self.note.about, self.note.bump, self.note.whole = str(about or "")[:200], bool(bump), bool(whole)

    def wrap(self, runner, step: str = "") -> "BudgetRunner":
        return runner if isinstance(runner, BudgetRunner) else BudgetRunner(runner, self, step)

    def add(self, call: dict, freed: float = 0.0) -> None:
        """Record a call; `freed`: what it held of the budget, given back in the same step as its cost is counted (between
        the two, a call side by side would see budget that is spent)."""
        with self.lock:
            past = self._past(float(call.get("cost_usd") or 0))
            if past > 0:
                # past the budget: only a call the bump allowed gets here (every other call is capped at what is left)
                call["past_budget_usd"] = past
                self.bumped_usd += past
                for ref in filter(None, str(call.get("about") or "").split(", ")):
                    if ref not in self.bumped_for:
                        self.bumped_for.append(ref)
            self.calls.append(call)
            self.spent += float(call.get("cost_usd") or 0)
            step = call.get("step") or ""
            if step in self._keep:
                self._keep_used[step] = self._keep_used.get(step, 0.0) + float(call.get("cost_usd") or 0)
            if freed:
                self._held_by[step] = max(self._held_by.get(step, 0.0) - freed, 0.0)
                self.reserved -= freed
        self.save()
        try:
            self.on_call(call, self)
        except Exception:
            pass

    def spent_by_step(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for c in self.calls:
            out[c.get("step") or "other"] = round(out.get(c.get("step") or "other", 0.0) + float(c.get("cost_usd") or 0), 6)
        return out


class BudgetRunner:
    """An agent runner that goes through the run's ledger: every call is recorded, a call is given at most what is left of
    the budget, and a call is not started when less than `min_call_usd` is left (AgentError "budget reached")."""

    def __init__(self, inner, run: Run, step: str = ""):
        self.inner, self.run_, self.step = inner, run, step
        self.name = getattr(inner, "name", "agent")
        try:
            params = inspect.signature(inner.run).parameters
            self._timeout = "timeout_s" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            self._timeout = False

    def __getattr__(self, name):          # billing_mode, billing_note, available, default_model ...
        return getattr(self.inner, name)

    def tell(self, step: str, items: int = 0, estimate: tuple | None = None, about: str = "", bump: bool = False,
             whole: bool = False) -> None:
        """What the next calls of this thread ask about (step, items, the issue, whether the bump may pay: Run.tell); the
        estimate from the run's own estimator."""
        self.run_.tell(step, items, estimate if estimate is not None else self.run_.estimator.range(step, items), about, bump, whole)

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=None):
        """One agent call. A usage or rate limit is a pause: the call waits (Run.on_limit) and is tried again; when the run
        cannot wait, it raises UsageLimitError and every later call of the run does too, without starting."""
        from .agent import UsageLimitError
        r = self.run_
        step = r.note.step or self.step or "other"
        items, estimate = r.note.items, r.note.estimate
        # the issue and the bump hold for this call only: a later call of this thread says them again (Run.tell)
        about, may_bump, whole = r.note.about, r.note.bump, r.note.whole
        r.note.about, r.note.bump, r.note.whole = "", False, False
        attempt = 0
        while True:
            if r.stopped_by_limit is not None:
                call = {"step": step, "items": items, "status": "not_started", "reason": "usage_limit", "cost_usd": 0.0,
                        "estimate_low_usd": estimate[0] if estimate else 0.0, "estimate_high_usd": estimate[1] if estimate else 0.0,
                        "at": now()}
                with r.lock:
                    r.calls.append(call)
                r.save()
                raise UsageLimitError(f"not asked: the agent's usage limit stopped this run ({r.stopped_by_limit.get('message', '')})",
                                      kind="usage_limit")
            try:
                with r.gate:
                    return self._once(prompt, schema, cwd, model, max_budget_usd, timeout_s, step, items, estimate, about, may_bump, whole)
            except UsageLimitError as e:
                wait = r.on_limit(e, attempt)
                if wait is None:
                    raise
                attempt += 1
                r.sleep(wait)

    def _once(self, prompt, schema, cwd, model, max_budget_usd, timeout_s, step, items, estimate, about="", may_bump=False, whole=False):
        from .agent import UsageLimitError
        r = self.run_
        over = r.bump_for(step, may_bump) if r.budget else 0.0      # the bump (BUMP): to finish an issue already found

        def left_now():
            left = r.left(step)
            return left if left is None else left + over
        turn = float(r.settings.get("turn_usd") or 0.0)
        by_budget = False
        with r.lock:
            left = left_now()
            cap, held = max_budget_usd, 0.0
            if left is not None:
                floor = call_floor(r, step, estimate)
                if whole and cap:       # a call sized to what it asks (table sizes): its own cap is its floor
                    floor = min(floor, float(cap) + turn)
                # calls side by side (other steps, other engines) hold what they may spend: a call that needs more than is
                # left now waits for them to finish instead of starting short or being refused while budget is only held;
                # a step with no cap of its own needs the low end of its estimate
                need = (float(cap) if cap else float(estimate[0] if estimate else 0.0)) + turn
                while left < max(floor, need) and r.held() > 1e-9:
                    r.lock.wait(SharedGate.WAIT_S)
                    left = left_now()
                if whole and cap and left < float(cap) + turn:
                    # a call that needs its whole cap and cannot have it: not started (nothing spent), said by its step
                    r.calls.append({"step": step, "items": items, "status": "not_started", "reason": "unfit", "cost_usd": 0.0,
                                    "estimate_low_usd": estimate[0] if estimate else 0.0,
                                    "estimate_high_usd": estimate[1] if estimate else 0.0, "at": now()})
                    r.save()
                    raise AgentError(f"not started: it needs ${float(cap) + turn:.2f} and ${max(left, 0):.2f} of the run budget is left")
                if left < floor:
                    # money kept for other steps (proofs, the review) is not the budget reached: it flows on when they finish
                    kept_only = left + r.kept(step) >= floor
                    if not kept_only:
                        r.stopped_by_budget = True
                        r.stopped_first = r.stopped_first or "budget"
                    call = {"step": step, "items": items, "status": "not_started", "reason": "kept" if kept_only else "budget", "cost_usd": 0.0,
                            "estimate_low_usd": estimate[0] if estimate else 0.0, "estimate_high_usd": estimate[1] if estimate else 0.0,
                            "at": now()}
                    r.calls.append(call)
                    r.save()
                    raise AgentError(f"budget reached: ${max(left, 0):.2f} of the run budget ${r.budget:.2f} is left, "
                                     f"less than one call needs (${floor:.2f}, agent.min_call_usd or the step's dearest call)")
                # a step that gives no cap of its own (the loop and group steps, calls side by side) holds at most
                # max_call_usd: held as all that is left, the first call made every other one "budget reached"
                if cap is None and step in SIDE_BY_SIDE:
                    share = max(left / max(r.gate.limit, 1), floor)     # every call that may run beside it gets its share
                    cap = min(left, float(r.settings.get("max_call_usd") or left), share)
                elif cap is None:
                    # any other step with no cap of its own (profile, areas, the kinds' questions) runs beside other steps
                    # and engines now: it holds max_call_usd or its share of what is left, whichever is more
                    cap = min(left, max(float(r.settings.get("max_call_usd") or left), left / max(r.gate.limit, 1)))
                else:
                    cap = left if cap is None else min(cap, left)
                # the hold covers the turn that passes the cap; the agent is told the cap, never more than the hold less a turn
                held = min(cap + turn, left)
                cap = held - turn if held > 2 * turn else held / 2
                # cut to all that is left while nothing else is held or kept: the budget itself, not money that comes back
                by_budget = held >= left - 1e-9 and r.held() + r.kept(step) < floor
                r._held_by[step] = r._held_by.get(step, 0.0) + held
                r.reserved += held
        kw = {"model": model, "max_budget_usd": cap}
        if self._timeout:
            kw["timeout_s"] = int(timeout_s or r.settings["call_timeout_s"])
        started = time.monotonic()
        call = {"step": step, "items": items, "estimate_low_usd": estimate[0] if estimate else 0.0,
                "estimate_high_usd": estimate[1] if estimate else 0.0, "at": now(), "billing": r.billing,
                **({"about": about} if about else {})}
        try:
            result = self.inner.run(prompt, schema, cwd, **kw)
        except UsageLimitError as e:
            # the account's limit, not this call's fault: nothing was answered, nothing is counted as spent
            call.update(status="failed", reason=e.kind, error=str(e)[:300], cost_usd=0.0, cost_reported=False,
                        duration_s=round(time.monotonic() - started, 1), usage_limit=True)
            r.add(call, freed=held)
            raise
        except AgentError as e:
            over = "budget" in str(e).lower()
            # a call that ran into its limit: what the agent CLI reported it spent, else its whole hold
            reported = getattr(e, "cost_usd", None)
            cost = float(reported) if reported is not None else float(held or cap or 0.0) if over else 0.0
            call.update(status="failed", reason=("budget" if by_budget else "cap") if over else "agent_error", error=str(e)[:300],
                        cost_usd=round(cost, 6), cost_reported=reported is not None,
                        duration_s=round(time.monotonic() - started, 1), usage_limit=_usage_limit(str(e)))
            if over and by_budget:
                r.stopped_by_budget = True
                r.stopped_first = r.stopped_first or "budget"
            r.add(call, freed=held)
            raise
        except Exception as e:
            call.update(status="failed", reason="agent_error", error=f"{type(e).__name__}: {e}"[:300], cost_usd=0.0,
                        duration_s=round(time.monotonic() - started, 1))
            r.add(call, freed=held)
            raise
        call.update(status="done", cost_usd=round(float(getattr(result, "cost_usd", 0) or 0), 6), cost_reported=True,
                    duration_s=round(float(getattr(result, "duration_s", 0) or (time.monotonic() - started)), 1),
                    model=getattr(result, "model", ""), turns=int(getattr(result, "turns", 0) or 0),
                    usage=dict(getattr(result, "usage", {}) or {}),
                    **({"limit": dict(result.limit)} if getattr(result, "limit", None) else {}))
        if step in passprice.STEPS:     # a finished pass: its size (a smaller pass's in proportion to its cap) prices the next
            lo, hi, _basis, n = passprice.price(step, r.out_dir, r.ledger, r.settings)
            n = round(n * min(float(max_budget_usd) / ((lo + hi) / 2), 1.0), 2) if max_budget_usd and lo + hi > 0 else n
            call["size"], call["scope"] = n, passprice.scope_of(r.out_dir)
            passprice.record(step, call["cost_usd"], n, int(r.settings.get("pass_store_rows") or 60), call["scope"])
        r.add(call, freed=held)
        return result


def call_floor(run: "Run", step: str, estimate: tuple[float, float] | None = None) -> float:
    """The least a call of `step` is started with: min_call_usd; for the small calls side by side (SIDE_BY_SIDE: the
    reviews, loops, groups) with two or more done calls in this repository's ledger, the dearest of them plus a turn when
    that is less. The review's calls cost a tenth of min_call_usd: its floor kept the last of the budget from them."""
    floor = float(run.settings.get("min_call_usd") or 0.0)
    if step in SIZED_STEPS and estimate:
        return round(min(floor, float(estimate[1]) + float(run.settings.get("turn_usd") or 0.0)), 4)
    if step not in SMALL_CALLS:
        return floor
    costs = [float(c.get("cost_usd") or 0) for rec in (run.ledger.get("runs") or []) for c in rec.get("calls") or []
             if c.get("step") == step and c.get("status") == "done"]
    if len(costs) == 1 and step in ONE_CALL_FLOOR:
        return round(min(floor, 1.5 * costs[0] + float(run.settings.get("turn_usd") or 0.0)), 4)
    if len(costs) < 2:
        if step in PRIOR_FLOOR and step in STEP_COST:
            return round(min(floor, float(STEP_COST[step][1]) + float(run.settings.get("turn_usd") or 0.0)), 4)
        return floor
    return round(min(floor, max(costs) + float(run.settings.get("turn_usd") or 0.0)), 4)


def tell(runner, step: str, items: int = 0, *, about: str = "", bump: bool = False) -> None:
    """runner.tell for any runner: the issue and the bump go only to a BudgetRunner."""
    if isinstance(runner, BudgetRunner):
        runner.tell(step, items, about=about, bump=bump)
    elif hasattr(runner, "tell"):
        runner.tell(step, items)


def _usage_limit(message: str) -> bool:
    """Whether a failed call looks like the plan's usage limit (not verified against the agent CLI's real wording)."""
    m = message.lower()
    return any(w in m for w in ("usage limit", "rate limit", "rate_limit", "limit reached", "429", "overloaded"))


# ---- the queue --------------------------------------------------------------------------------------------------------

def item(kind: str, ref: str, *, label: str = "", file: str = "", line: int = 0, share: float | None = None,
         path: bool = False, score: float = 0.0, units: int = 1, why: str = "", group: str = "", low: bool = False) -> dict:
    """One thing the agent would judge. `share`: the measured share of all bytes read (with a pull); `path`: on a request
    path or recurring work; `units`: what the estimate counts (statements, members, tables); `group`: items asked about
    in one call that cannot be split (loops, groups)."""
    return {"kind": kind, "step": STEP_OF[kind], "ref": ref, "label": label or ref, "file": file, "line": int(line or 0),
            "share": share, "path": bool(path), "score": float(score or 0), "units": max(int(units), 1), "why": why,
            **({"group": group} if group else {}), **({"low": True} if low else {})}


def value_key(it: dict) -> tuple:
    """A scan limited to areas (sizeplan.py): area 1's questions before area 2's (`area_rank`; 0 for what is not an
    area's). Then measured share first (largest first), then request paths and recurring work, then the rest by static
    score. The code-area roles and the table sizes come before everything: the queue's order and the proof depend on them.
    Before them, the hunt and the proof of each lead it rates worth doing: their money is kept first (KEPT_FIRST)."""
    return (int(it.get("area_rank") or 0),) + _value_key(it)


def _value_key(it: dict) -> tuple:
    if it.get("kind") in READING:
        # each reader once (the first hunt pass, the general pass, the checklist, the finders: their scores), then more
        # hunt passes
        later = it.get("kind") == "hunt" and str(it.get("ref") or "") not in ("hunt", "hunt:1")
        return (-3, 1.0 if later else 0.0, 0, -it.get("score", 0.0))
    if it.get("kind") in KEPT_FIRST:
        return (-2, 1.0 if it["kind"] in PER_LEAD else 0.0, 0, -it.get("score", 0.0))
    if it.get("kind") in ("areas", "table_profile"):
        return (-1, 0.0, 0, 0.0)
    if it.get("problem"):   # a problem the sandbox measured whose fix was never asked: right after what is kept first
        return (-1, 1.0, 0 if it.get("path") else 1, -it.get("score", 0.0))
    if it.get("low"):       # measured cheap at the baseline's small scale: after everything else, while the budget lasts
        return (2, 0.0, 0 if it.get("path") else 1, -it.get("score", 0.0))
    share = it.get("share")
    if share is not None and share > 0:
        return (0, -float(share), 0, -it.get("score", 0.0))
    return (1, 0.0, 0 if it.get("path") else 1, -it.get("score", 0.0))


def why_text(it: dict) -> str:
    if it.get("why"):
        return it["why"]
    if it.get("share"):
        return f"{float(it['share']):.1%} of reads"
    return "on a request path or recurring work" if it.get("path") else "app or job code"


def plan(items: list[dict], budget: float | None, estimator: Estimator, *, concurrency: int, items_per_call: dict,
         reserve: tuple[float, float] = (0.0, 0.0)) -> dict:
    """The run's plan: the queue in value order, its estimate by kind, and which items fit the budget.

    Items are taken in value order while the middle of their estimate fits what the budget leaves after `reserve` (the
    review's, sceptic.reserve: kept first, in the total); the asks before the lead proofs up to `discovery_share`. Items that are asked in one call together (`group`) fit as a whole or not at all.
    When the room left after `reserve` is under min_call_usd, no item of a step whose calls start only with that much
    left (call_floor: not the small calls) fits: the run would start none of its calls. Above it, which call starts
    first is the run's order, and what a call holds and does not spend is given back, so items fit by their estimate."""
    queue = sorted(items, key=value_key)
    for i, it in enumerate(queue):
        lo, hi = estimator.range(it["step"], it["units"])
        it["est_low_usd"], it["est_high_usd"], it["order"] = lo, hi, i
    # a call costs at least its own overhead (reading the repository, the schema), however few items it asks about: each
    # step's estimate is at least its calls x call_usd_low/high (one item alone costs a whole call's overhead)
    floor_lo, floor_hi = float(estimator.s.get("call_usd_low") or 0), float(estimator.s.get("call_usd_high") or 0)
    by_step: dict[str, list[dict]] = {}
    for it in queue:
        by_step.setdefault(it.get("group") or it["step"], []).append(it)
    for key, members in by_step.items():
        step = members[0]["step"]
        units = sum(m["units"] for m in members)
        n_calls = math.ceil(units / max(items_per_call.get(step, units) or 1, 1)) if step in items_per_call else 1
        for attr, floor in (("est_low_usd", floor_lo), ("est_high_usd", floor_hi)):
            short = round(n_calls * floor - sum(m[attr] for m in members), 2)
            if short > 0:
                members[0][attr] = round(members[0][attr] + short, 2)
    total_lo = round(sum(it["est_low_usd"] for it in queue) + reserve[0], 2)
    total_hi = round(sum(it["est_high_usd"] for it in queue) + reserve[1], 2)
    room = None if budget is None else max(budget - (reserve[0] + reserve[1]) / 2, 0.0)
    groups: dict[str, list[dict]] = {}
    units_in_order: list[list[dict]] = []
    for it in queue:
        g = it.get("group")
        if g and g in groups:
            groups[g].append(it)
            continue
        units_in_order.append(groups.setdefault(g, [it]) if g else [it])
    # first the hunts and, up to discovery_share of the budget, what is asked before or beside them (code areas, table
    # sizes, statements, the other questions): proofs planned for leads not known yet never leave those nothing; then
    # everything else in value order (the proofs first) with what is left
    asks_room = None if budget is None else budget * float(estimator.s.get("discovery_share") or 0.0)
    used, asks, picked = 0.0, 0.0, set()
    no_call = room is not None and room < float(estimator.s.get("min_call_usd") or 0.0) - 1e-9
    pr, proof_first = pr_scan(), [True]
    first_used = 0.0
    # a full scan: the questions' share (what of discovery_share the questions in value order need) and the first proof are
    # set aside before the finders' questions are fitted, so the database part is never left without its questions; the
    # finders then ask fewer batches (they can), and more come with what the reading passes give back (findcli: room_now)
    share_need = 0.0
    proof_need = next((sum((m["est_low_usd"] + m["est_high_usd"]) / 2 for m in u) for u in units_in_order
                       if u[0]["kind"] in PER_LEAD), 0.0) if not pr else 0.0
    if not pr and asks_room is not None:
        for members in units_in_order:
            k0 = members[0]["kind"]
            if k0 in KEPT_FIRST or k0 in READING or members[0].get("low"):
                continue
            m0 = sum((m["est_low_usd"] + m["est_high_usd"]) / 2 for m in members)
            if share_need + m0 <= asks_room + 1e-9:
                share_need += m0
    for first_pass in (True, False):
        if not first_pass:
            first_used = used        # the reading, the finders, one proof and the questions' share (cli: the tier's room)
        for members in units_in_order:
            if id(members[0]) in picked:
                continue
            kind = members[0]["kind"]
            reading = kind in READING
            is_ask = kind not in KEPT_FIRST and not members[0].get("low") and not reading
            # the first proof is planned before the statement questions, so a lead the reading finds can be run
            proof = first_pass and kind in PER_LEAD and proof_first[0]
            if first_pass and not (is_ask or reading or proof or kind in KEPT_FIRST and kind not in PER_LEAD):
                continue
            if proof:
                proof_first[0] = False
            mid = sum((m["est_low_usd"] + m["est_high_usd"]) / 2 for m in members)
            # the first proof is kept with it: the finders' questions give way (fewer batches) to both
            guard = max(share_need - asks, 0.0) + (proof_need if proof_first[0] else 0.0) if first_pass and kind == "finder_ask" else 0.0
            if guard and room is not None and used + mid + guard > room + 1e-9:
                # fewer batches of the finders' questions, before none; never under their smallest ask ([finders] min_usd,
                # shrink_low_usd): that much is kept for them even when the questions' share gives a little way
                small_f = min(float(members[0].get("shrink_low_usd") or 0.0), mid)
                fit = max(room - used - guard, small_f)
                if fit < max(mid / max(int(members[0].get("units") or 1), 1), small_f) - 1e-9 or used + fit > room + 1e-9:
                    continue
                mid = round(fit, 2)
                members[0]["shrunk_to_usd"] = mid
            small = float(members[0].get("shrink_low_usd") or 0.0)
            if room is not None and used + mid > room + 1e-9 and not first_pass and small and room - used >= small - 1e-9:
                # an item that can run smaller (the checklist pass): a smaller one before none, with what is left
                mid = round(room - used, 2)
                members[0]["shrunk_to_usd"] = mid
            if room is not None and used + mid > room + 1e-9:
                continue
            if no_call and members[0]["step"] not in SMALL_CALLS and members[0]["step"] not in SIZED_STEPS:
                continue        # its call would not start (call_floor)
            if first_pass and is_ask and asks_room is not None and asks + mid > asks_room + 1e-9:
                continue
            used += mid
            asks += mid if is_ask else 0.0
            picked |= {id(m) for m in members}
    for it in queue:
        it["fits"] = id(it) in picked
    by_kind: dict[str, dict] = {}
    for it in queue:
        k = by_kind.setdefault(it["kind"], {"kind": it["kind"], "label": KIND_LABEL[it["kind"]], "items": 0, "units": 0,
                                            "est_low_usd": 0.0, "est_high_usd": 0.0, "fit_items": 0})
        k["items"] += 1
        k["units"] += it["units"]
        k["est_low_usd"] = round(k["est_low_usd"] + it["est_low_usd"], 2)
        k["est_high_usd"] = round(k["est_high_usd"] + it["est_high_usd"], 2)
        k["fit_items"] += int(it["fits"])
    calls = sum(math.ceil(v["units"] / max(items_per_call.get(STEP_OF[k], 40), 1)) if STEP_OF[k] in items_per_call else 1
                for k, v in by_kind.items())
    secs = estimator.seconds(calls, concurrency)
    fit_lo = round(sum(it["est_low_usd"] for it in queue if it["fits"]) + reserve[0], 2)
    fit_hi = round(sum(it["est_high_usd"] for it in queue if it["fits"]) + reserve[1], 2)
    # what the run keeps first (the middle of each chosen item's estimate, as the plan counted it), and what one proof
    # needs with the hunt before it
    first: dict = {}
    for k in KEPT_FIRST + tuple(x for x in READING if x not in KEPT_FIRST):
        mids = [(float(it.get("shrunk_to_usd") or (it["est_low_usd"] + it["est_high_usd"]) / 2), it["fits"]) for it in queue if it["kind"] == k]
        if mids:
            first[k] = {"items": len(mids), "fit_items": sum(1 for _, f in mids if f), "per_item_usd": round(mids[0][0], 2),
                        "all_usd": round(sum(m for m, _ in mids), 2), "usd": round(sum(m for m, f in mids if f), 2)}
    proofs = [it for it in queue if it["kind"] in PER_LEAD]
    if proofs:
        hunts = [v for k, v in first.items() if k not in PER_LEAD]
        first["proofs"] = {"items": len(proofs), "fit_items": sum(1 for it in proofs if it["fits"]),
                           "per_item_usd": round((proofs[0]["est_low_usd"] + proofs[0]["est_high_usd"]) / 2, 2),
                           "usd": round(sum((it["est_low_usd"] + it["est_high_usd"]) / 2 for it in proofs if it["fits"]), 2)}
        first["hunts_usd"] = round(sum(v["usd"] for v in hunts), 2)
        # one proof: the cheapest pass's hunt and its first proof (a pass's prover follows its own hunt)
        first["one_proof_usd"] = round(min((first.get(h) or {}).get("all_usd", 0.0) + first[p]["per_item_usd"]
                                           for h, p in zip(KEPT_FIRST[:2], KEPT_FIRST[2:]) if p in first), 2)
    return {"queue": queue, "by_kind": [by_kind[k] for k in KINDS if k in by_kind], "items": len(queue), "kept_first": first,
            "est_low_usd": total_lo, "est_high_usd": total_hi, "reserve_low_usd": reserve[0], "reserve_high_usd": reserve[1],
            "calls": calls, "seconds_low": secs[0], "seconds_high": secs[1], "budget_usd": budget,
            "asks_share": float(estimator.s.get("discovery_share") or 0.0), "first_pass_usd": round(first_used, 2),
            "over_budget": budget is not None and total_hi > budget + 1e-9,
            "fit_items": sum(1 for it in queue if it["fits"]), "fit_low_usd": fit_lo, "fit_high_usd": fit_hi,
            "estimate_basis": {k: estimator.per_item(STEP_OF[k])[2] for k in by_kind}}


def chosen(p: dict, kind: str) -> list[dict]:
    return [it for it in p["queue"] if it["kind"] == kind and it.get("fits")]


def lead_score(i: int, lead: dict | None = None) -> float:
    """A proof item's place among both provers' (value_key): worth doing, then confidence, then its rank in its own pass;
    leads not known yet (before the hunt answers) by rank alone, so the two passes' proofs alternate."""
    ld = lead or {}
    worse = (0.5 if lead is not None and ld.get("matters") != "worth_doing" else 0.0) \
        + (0.1 * {"high": 0, "medium": 1}.get(ld.get("confidence"), 2) if lead is not None else 0.0)
    return round(9.0 - worse - 0.001 * i, 4)


def keep_leads(run: "Run", step: str, leads: int) -> float:
    """Once a hunt answered: the money kept for its prover's step becomes `leads` proofs (the middle of the estimate of
    one); the rest goes back to the scan. Returns it."""
    if run is None or run.budget is None:
        return 0.0
    lo, hi = run.estimator.range(step, 1)
    amount = round(max(int(leads), 0) * (lo + hi) / 2, 2)
    run.keep(step, amount)
    return amount


def keep_first(run: "Run", p: dict) -> dict[str, float]:
    """Before anything is asked: keep the plan's money for the hunt and for each lead proof it chose (KEPT_FIRST), so the
    steps that run beside them or before them (rank, table sizes, top-up rounds) spend only what is left."""
    out = {}
    if run.budget is None:
        return out
    for k, v in (p.get("kept_first") or {}).items():
        if (k in KEPT_FIRST or k in READING) and k in STEP_OF and isinstance(v, dict) and v.get("usd"):
            run.keep(STEP_OF[k], v["usd"])
            out[STEP_OF[k]] = v["usd"]
    return out


def keep_review(run: "Run", p: dict) -> float:
    """After keep_first: keep the plan's review reserve (`reserve_low_usd`, sceptic.reserve) for the review of what is
    shown, so extra proofs and top-ups spend only the rest. Returns it."""
    amount = float(p.get("reserve_low_usd") or 0.0)
    if run is None or run.budget is None or amount <= 0:
        return 0.0
    keep_review_split(run, amount, float(p.get("reserve_tier_usd") or 0.0))
    return amount


# the likely tier's part of the review's reserve, kept apart from the review of the measured findings: the measured
# findings' review (which runs first) and the extra proofs never spend it; given back right before the tier reads its
# leads (cli._reviewed). Leads past it are reviewed best first while the money lasts, the rest said as not reviewed.
TIER_KEEP = "likely_tier"


def keep_review_split(run: "Run", total: float, tier: float) -> None:
    """Keep `total` for the review: `tier` of it (at most the total) for the likely tier alone (TIER_KEEP), the rest for
    the review of the measured findings ("review"). Run.review_reserve is the total, Run.review_tier the tier's part."""
    tier = round(min(max(float(tier or 0.0), 0.0), float(total or 0.0)), 2)
    run.keep("review", round(float(total or 0.0) - tier, 2))
    run.keep(TIER_KEEP, tier)
    run.review_reserve, run.review_tier = float(total or 0.0), tier


def expected_spend(p: dict) -> float:
    """What a plan expects to spend: the middle of the estimate of the items it asks (the high end is a ceiling, not an
    expectation: committing it starves the engines that plan after this one)."""
    if p.get("over_budget"):
        return round((float(p.get("fit_low_usd") or 0) + float(p.get("fit_high_usd") or 0)) / 2, 4)
    return round((float(p.get("est_low_usd") or 0) + float(p.get("est_high_usd") or 0)) / 2, 4)


def top_up(p: dict, run: "Run", room: float | None, *, kind: str = "statement", settings: dict | None = None,
           finished: set | frozenset = frozenset()) -> list[dict]:
    """The items of `kind` the plan left unasked that the money really left pays for, in value order, priced at what this
    run's calls of that step actually cost per item (re-estimated from the batches asked so far; the plan's estimate when
    none was asked). `room`: what may still be spent now. Before them, what the plan's other chosen items still expect
    to spend (the middle of their estimate, less what their steps spent) is kept for them, with one call's overhead.
    `finished`: steps already done, which keep nothing back. The items returned are marked as fitting (`fits`, `topped_up`)."""
    left = [it for it in p.get("queue") or [] if it["kind"] == kind and not it.get("fits")]
    if not left or room is None or room < float((settings or {}).get("min_call_usd") or 0.0) or room <= 0:
        return []       # less than one call needs: the batch would only be refused
    step = STEP_OF.get(kind, kind)
    done = [c for c in run.calls if c.get("step") == step and c.get("status") == "done"]
    units = sum(int(c.get("items") or 0) for c in done)
    cost = sum(float(c.get("cost_usd") or 0) for c in done)
    spent = run.spent_by_step()
    pending: dict[str, float] = {}
    for it in p.get("queue") or []:
        if it.get("fits") and it["kind"] != kind:
            s = it.get("step") or STEP_OF.get(it["kind"], it["kind"])
            if s in finished or s in getattr(run, "_keep", {}):     # a kept step's money is already off `room` (Run.keep)
                continue
            pending[s] = pending.get(s, 0.0) + (float(it.get("est_low_usd") or 0) + float(it.get("est_high_usd") or 0)) / 2
    reserve = sum(max(v - float(spent.get(s) or 0.0), 0.0) for s, v in pending.items())
    reserve += float((settings or {}).get("call_usd_high") or 0.0)
    money = room - reserve
    picked, used = [], 0.0
    for it in left:
        mid = (float(it.get("est_low_usd") or 0) + float(it.get("est_high_usd") or 0)) / 2
        price = (cost / units) * int(it.get("units") or 1) if units and cost > 0 else mid
        if used + price > money + 1e-9:
            break
        used += price
        it["fits"], it["topped_up"] = True, True
        picked.append(it)
    return picked


def room_now(run: "Run", step: str) -> float | None:
    """What a call of `step` the plan did not choose may spend now: what is left for it (other steps' kept money and the
    holds of calls running now are off), less what the plan's chosen asks of other steps still expect (the middle of
    their estimate, less what they spent and hold) and a turn. The plan prices passes at the middle of a wide prior, so
    a pass it left out often fits once the earlier passes cost what they really cost: money flows on to it (the passes
    ask a smaller pass with what is there, or say how much was there). None: no ceiling."""
    left = run.left(step)
    if left is None:
        return None
    spent = run.spent_by_step()
    pending: dict[str, float] = {}
    for it in [] if getattr(run, "asks_done", False) else (run.plan or {}).get("queue") or []:    # all answered: none kept
        s = it.get("step") or STEP_OF.get(it.get("kind"), it.get("kind"))
        if it.get("fits") and s != step and s not in run._keep and it.get("kind") not in KEPT_FIRST:
            pending[s] = pending.get(s, 0.0) + (float(it.get("est_low_usd") or 0) + float(it.get("est_high_usd") or 0)) / 2
    with run.lock:
        held = dict(run._held_by)
    reserve = sum(max(v - float(spent.get(s) or 0.0) - float(held.get(s) or 0.0), 0.0) for s, v in pending.items())
    return round(left - reserve - float(run.settings.get("turn_usd") or 0.0), 2)


def unfit(items: list[dict], run: "Run") -> None:
    """Items whose calls were refused because money was kept for other steps go back to the unasked, for a later top-up;
    refused for the budget itself, they stay as they are."""
    if run is None or run.stopped_by_budget:
        return
    for it in items:
        it["fits"], it["topped_up"] = False, False


def not_asked(queue: list[dict]) -> dict:
    """The items left unasked: count, estimate, and by kind and by where they run."""
    left = [it for it in queue]
    lo = round(sum(it.get("est_low_usd", 0) for it in left), 2)
    hi = round(sum(it.get("est_high_usd", 0) for it in left), 2)
    by_kind: dict[str, dict] = {}
    for it in left:
        k = by_kind.setdefault(it["kind"], {"items": 0, "est_low_usd": 0.0, "est_high_usd": 0.0, "next_step": NEXT_STEP[it["kind"]]})
        k["items"] += 1
        k["est_low_usd"] = round(k["est_low_usd"] + it.get("est_low_usd", 0), 2)
        k["est_high_usd"] = round(k["est_high_usd"] + it.get("est_high_usd", 0), 2)
    paths = [it for it in left if it.get("path") or it.get("share")]
    return {"items": len(left), "est_low_usd": lo, "est_high_usd": hi, "by_kind": by_kind,
            "on_request_paths": {"items": len(paths), "est_low_usd": round(sum(i.get("est_low_usd", 0) for i in paths), 2),
                                 "est_high_usd": round(sum(i.get("est_high_usd", 0) for i in paths), 2)},
            "share_of_reads": round(sum(float(i.get("share") or 0) for i in left), 6)}


def public_item(it: dict) -> dict:
    """An item as the plan file and the report keep it: no SQL, labels and numbers only."""
    keep = ("kind", "step", "ref", "label", "file", "line", "share", "path", "units", "est_low_usd", "est_high_usd", "fits", "order")
    return {**{k: it.get(k) for k in keep if it.get(k) is not None}, "why": why_text(it), "next_step": NEXT_STEP[it["kind"]],
            **({"state": it["state"]} if it.get("state") else {})}


# ---- what is printed --------------------------------------------------------------------------------------------------

def _bar(value: float, top: float, width: int = 16) -> str:
    if top <= 0:
        return ""
    n = max(int(round(width * value / top)), 1 if value > 0 else 0)
    return "█" * n


def _mins(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 90 else f"{seconds:.0f} s"


READ_WORDS = {"hunt": "database hunt", "hunt_general": "general hunt", "hunt_checklist": "checklist"}


def order_lines(p: dict) -> list[str]:
    """A full scan with a budget: the order the money goes in (plan), and what this budget reads and leaves: each reading
    pass, the proofs, the finder questions (batches) and the other questions, fitted of listed. [] on a pull request (its
    own lines) or with no ceiling."""
    if p.get("budget_usd") is None or pr_scan():
        return []
    q = p.get("queue") or []

    def count(pred) -> tuple[int, int, float, float]:
        its = [it for it in q if pred(it)]
        left = [it for it in its if not it.get("fits")]
        def got(it) -> int:     # a fitted item run smaller (the finders' fewer batches): its share of the units
            n, small = int(it.get("units") or 1), it.get("shrunk_to_usd")
            mid = (float(it.get("est_low_usd") or 0) + float(it.get("est_high_usd") or 0)) / 2
            return max(int(n * float(small) / mid), 1) if small is not None and mid > 0 else n
        return (sum(got(it) for it in its if it.get("fits")), sum(int(it.get("units") or 1) for it in its),
                round(sum(float(it.get("est_low_usd") or 0) for it in left), 2), round(sum(float(it.get("est_high_usd") or 0) for it in left), 2))
    read = [k for k in FULL_READING if any(it["kind"] == k for it in q)]
    rows = [(READ_WORDS[k], count(lambda it, k=k: it["kind"] == k)) for k in read]
    rows.append(("proofs", count(lambda it: it["kind"] in PER_LEAD)))
    rows.append(("finder question batches", count(lambda it: it["kind"] == "finder_ask")))
    rows.append(("questions", count(lambda it: it["kind"] not in READING and it["kind"] not in KEPT_FIRST)))
    rows = [(w, c) for w, c in rows if c[1]]
    if not rows:
        return []
    share = float(p.get("asks_share") or 0.0)
    steps = ([f"reading passes once ({', '.join(READ_WORDS[k] for k in read)})"] if read else []) + [
        "finder questions (at least their smallest ask; fewer batches when the next two do not fit, more with what the "
        "reading gives back)", "one proof", f"questions up to {share:.0%} of the budget",
        "the likely tier's two reviews of the leads raised (kept when the reading answers)", "more proofs", "the other questions"]
    lines = ["  order  " + " → ".join(f"{i} {s}" for i, s in enumerate(steps, 1))]
    reads = " · ".join(f"{w} {c[0]:,} of {c[1]:,}" if c[1] > 1 or w in ("proofs", "questions", "finder question batches")
                       else f"{w} {'yes' if c[0] else 'no'}" for w, c in rows)
    left = [f"{w} ({c[1] - c[0]:,}, est. ${c[2]:,.2f}–{c[3]:,.2f})" for w, c in rows if c[0] < c[1]]
    lines.append(f"  at ${float(p['budget_usd']):,.2f}: {reads}" + (f"; not in this budget: {', '.join(left)}" if left else ""))
    return lines


def plan_lines(p: dict, billing: str, *, pulled: bool, budget_basis: str = "", cached: int = 0, set_aside: dict | None = None,
               review: tuple[float, float] | None = None) -> list[str]:
    """Before: what will be judged, by step, its range and time, and what the budget buys. `review`: (est. per measured
    fix, what it may spend past the budget) of the review that follows the measurement (sceptic.estimate)."""
    lines = ["Plan   what rules cannot judge        est. (API rates)"]
    top = max((k["est_high_usd"] for k in p["by_kind"]), default=0.0)
    if set_aside and set_aside.get("items"):
        codes = " · ".join(f"{n} {c.replace('_', ' ')}" for c, n in sorted((set_aside.get("codes") or {}).items()))
        lines.append(f"  set aside by rule {set_aside['items']:>5}  {codes}   $0")
    if cached:
        lines.append(f"  answered before   {cached:>5}  stored verdicts, not paid again   $0")
    for k in p["by_kind"]:
        lines.append(f"  {k['label']:<16}{k['items']:>6}   {_bar(k['est_high_usd'], top):<16}   ${k['est_low_usd']:,.2f}–{k['est_high_usd']:,.2f}")
    if not p["by_kind"]:
        lines.append("  nothing to ask: every item is answered or set aside by rule")
    lines.append(f"  total             ${p['est_low_usd']:,.2f}–{p['est_high_usd']:,.2f} · {_mins(p['seconds_low'])}–{_mins(p['seconds_high'])}")
    if review and p.get("reserve_low_usd"):
        lines.append(f"  review: ${p['reserve_low_usd']:,.2f} kept for it from now on, in the total (about ${review[0]:,.2f} per item "
                     "headed for a finding, est.); extra proofs and top-ups spend only the rest"
                     + (f"; ${min(float(p.get('reserve_tier_usd') or 0), p['reserve_low_usd']):,.2f} of it kept apart for the likely "
                        f"tier's two reviews of the leads the reading is expected to raise (est. ${float(p.get('tier_need_usd') or 0):,.2f}; "
                        "its real need is kept once the reading answers, before more proofs; leads past it are reviewed best first, "
                        "the rest said as not reviewed)" if p.get("tier_need_usd") else "")
                     + (f"; it may pass the budget by up to ${review[1]:,.2f}, the bump" if review[1] and p["budget_usd"] else ""))
    elif review:
        lines.append(f"  review: about ${review[0]:,.2f} per measured fix, est. (not in the total: how many fixes measure is not known yet"
                     + (f"; it and the proofs of leads rated worth doing may pass the budget by up to ${review[1]:,.2f}, "
                        f"the bump)" if review[1] and p["budget_usd"] else
                        "; with no bump ([agent] bump_usd = 0) it runs only on what the budget leaves, else the fixes stay "
                        "measured, not reviewed)" if p["budget_usd"] else ")"))
    noun = "usage, not billed per token" if billing == "plan" else "billed to the API key" if billing == "api_key" else "est. at API rates"
    budget = "no limit" if p["budget_usd"] is None else f"${p['budget_usd']:,.2f}"
    lines.append(f"  budget {budget}" + (f" ({budget_basis})" if budget_basis else "") + f" · {'plan login: ' if billing == 'plan' else ''}{noun}")
    first = p.get("kept_first") or {}
    pr, hunts = first.get("proofs"), float(first.get("hunts_usd") or 0.0)
    if pr and p["budget_usd"] is not None:
        n_hunts = sum(1 for k in KEPT_FIRST + READING if k not in PER_LEAD and (first.get(k) or {}).get("fit_items"))
        hunt_words = "the hunt" if n_hunts == 1 else "the reading passes"
        reading = sum(float((first.get(k) or {}).get("all_usd") or 0.0) for k in READING)
        if not pr["fit_items"] and pr_scan() and reading:
            # a pull request reads its change first: one proof comes after the whole reading, before statement questions
            need = round(reading + float(pr["per_item_usd"]) + float(p.get("reserve_low_usd") or 0.0), 2)
            lines.append(f"  proofs: none. Reading the change comes first (about ${reading:,.2f}, est.); one proof after it needs "
                         f"about ${need:,.2f} in all; --budget {math.ceil(need)} or more reads the change and proves the top lead")
        elif not pr["fit_items"]:
            lines.append(f"  proofs: none. The budget is too small for one proof of a lead: about ${first['one_proof_usd']:,.2f} "
                         f"(a hunt and one proof of its lead, est.); --budget {math.ceil(first['one_proof_usd'])} or more proves one")
        else:
            kept = round(hunts + pr["usd"], 2)
            lines.append(f"  kept first: " + (f"{hunt_words} ${hunts:,.2f} + " if hunts else "")
                         + f"{pr['fit_items']} of {pr['items']} lead proof(s) at about ${pr['per_item_usd']:,.2f} each = ${kept:,.2f}; "
                         f"the rest of the scan spends the other ${max(p['budget_usd'] - kept, 0.0):,.2f}")
    lines += order_lines(p)
    if p["over_budget"] and p["fit_items"] < p["items"]:
        lines.append(f"  the budget covers about {p['fit_items']:,} of {p['items']:,} items in value order "
                     f"(est. ${p['fit_low_usd']:,.2f}–{p['fit_high_usd']:,.2f}); the rest is listed as not asked yet, with its estimate")
    elif p["over_budget"]:
        lines.append(f"  the estimate's high end is above the budget: items are asked in value order and the run stops cleanly "
                     f"at ${p['budget_usd']:,.2f} if it gets there; what is left is listed as not asked yet, with its estimate")
    lines.append("  order: share of database reads" if pulled else
                 "  order: request paths first (no database pull; `codecop scan --env-file .env` orders by real load)")
    return lines


def progress_line(run: Run, judged: int, total: int, verified: int | None = None) -> str:
    """During: one plain line per agent call, readable on a terminal and in a CI log alike."""
    done = sum(1 for c in run.calls if c.get("status") == "done")
    failed = sum(1 for c in run.calls if c.get("status") == "failed")
    budget = "" if run.budget is None else f" of ${run.budget:,.2f}"
    text = f"Ask   {done} call{'s' if done != 1 else ''} done" + (f", {failed} failed" if failed else "") \
           + f"   {money(run.spent, run.billing)}{budget}"
    if total:
        text += f" · judged {judged:,}/{total:,}"
    if verified is not None:
        text += f" · {verified} verified"
    return text


def summary(run: Run | None, p: dict | None, findings: dict | None, after_queue: list[dict], *, pulled: bool,
            reused_items: int = 0, earlier_total: float | None = None, verified_units: dict | None = None) -> dict:
    """After: what was spent and what it bought. Only sandbox-verified fixes count as fixes; an agent's claim never does.
    `verified_units`: loop members and scan groups the sandbox verified ({loops: n, groups: n}), counted beside the
    statements."""
    billing = run.billing if run else "plan"
    spent = round(run.spent, 4) if run else 0.0
    calls = [c for c in (run.calls if run else []) if c.get("status") == "done"]
    judged = sum(int(c.get("items") or 0) for c in calls)
    fs = (findings or {}).get("findings") or []
    from .fixgroups import proof_state
    # a verified fix is a proven one (fixgroups.proof_state): not a trade-off, not negligible, not already indexed
    verified = [f for f in fs if f.get("status") == "verified" and proof_state(f) == "proven"]
    units = {k: int(v or 0) for k, v in (verified_units or {}).items() if v}
    verified = verified + [{} for _ in range(sum(units.values()))]
    covered = 0.0
    for f in verified:
        share = ((f.get("measured") or {}).get("share_of_read_bytes") or ((f.get("observed") or {}).get("share_of_read_bytes")))
        if share:
            covered += float(share)
    left = not_asked(after_queue)
    # why what is left was not asked: the budget (the plan did not fit it, or the run reached it) or the agent's usage
    # limit (it fitted the budget, and the account could not run more). Said apart: one is a choice, the other a pause.
    fitted = {(it["kind"], it["ref"]) for it in (p or {}).get("queue") or [] if it.get("fits")}
    limited = [it for it in after_queue if (it["kind"], it["ref"]) in fitted] if run is not None and run.stopped_by_limit else []
    if limited:
        left["usage_limit"] = {"items": len(limited), "est_low_usd": round(sum(i.get("est_low_usd", 0) for i in limited), 2),
                               "est_high_usd": round(sum(i.get("est_high_usd", 0) for i in limited), 2)}
    left["budget_items"] = len(after_queue) - len(limited)
    per_all = bool(reused_items) and earlier_total is not None
    paid = float(earlier_total) if per_all else spent
    out = {
        "schema_version": 1,
        "billing": billing, "cost_basis": basis(billing),
        "budget_usd": run.budget if run else None, "budget_basis": (run.record.get("budget_basis") if run else "") or "",
        **({"pr_budget": run.record["pr_budget"]} if run is not None and run.record.get("pr_budget") else {}),
        **({"scan_budget_usd": run.pool.budget, "scan_spent_usd": round(run.pool.spent, 4)}
           if run is not None and run.pool is not None and run.pool.budget is not None else {}),
        "spent_usd": spent, "calls": len(calls), "calls_failed": sum(1 for c in (run.calls if run else []) if c.get("status") == "failed"),
        "stopped_by_budget": bool(run and run.stopped_by_budget),
        # the bump (BUMP): what the run may spend past its budget to finish issues it found, what it did, for which
        **({"bump": {"allowed_usd": run.bump_usd, "used_usd": round(run.bumped_usd, 4), "for": list(run.bumped_for)[:50]}}
           if run is not None and run.bump_usd else {}),
        "stopped_by_usage_limit": (dict(run.stopped_by_limit) if run and run.stopped_by_limit else None),
        "stopped_first": (run.stopped_first if run else "") or "",
        "usage_limits": {"events": len(run.limits), "kinds": sorted({e["kind"] for e in run.limits}),
                         "waited_s": round(sum(float(e.get("waited_s") or 0) for e in run.limits), 1),
                         "concurrency_after": run.gate.limit} if run and run.limits else None,
        "spent_by_step": run.spent_by_step() if run else {},
        "planned": {k: p[k] for k in ("items", "est_low_usd", "est_high_usd", "fit_items", "fit_low_usd", "fit_high_usd", "over_budget",
                                      "seconds_low", "seconds_high")} | {"by_kind": p["by_kind"]} if p else None,
        "judged_items": judged, "reused_items": int(reused_items),
        "verified_fixes": len(verified),
        "verified_by_kind": {"statements": len(verified) - sum(units.values()), **units},
        # a run that reused earlier answers did not pay for the fixes they led to: per fix over every run of the out dir then
        "cost_per_verified_fix_usd": (round(paid / len(verified), 2) if verified and paid else None),
        "cost_per_verified_fix_basis": "all runs" if per_all else "this run",
        "cost_per_judged_item_usd": round(spent / judged, 4) if judged and spent else None,
        "reads_covered_by_verified_fixes": round(min(covered, 1.0), 6) if pulled else None,
        "not_asked": left,
        "not_asked_items": [public_item(i) for i in after_queue[:500]],
        "not_asked_items_more": max(len(after_queue) - 500, 0),
        **({"ledger_total_usd": earlier_total} if earlier_total is not None else {}),
    }
    earlier = same_run_sessions(run) if run is not None else []
    return whole_run(out, earlier, continued=bool(run.record.get("continued_usd"))) if earlier else out


def spent_by_run(ledger: dict, reported_to: str) -> float:
    """What the ledger's sessions that reported to this server run spent (a resumed session plans with the rest)."""
    return round(sum(float(c.get("cost_usd") or 0) for r in ledger.get("runs") or [] if reported_to and r.get("reported_to") == reported_to
                     for c in r.get("calls") or [] if isinstance(c, dict)), 4)


def same_run_sessions(run: Run) -> list[dict]:
    """The ledger's earlier sessions that reported to the same server run as this one (record `reported_to`, the live
    run id): a scan resumed after a crash or a retry continues its run, and that run's money is every session's. A session
    that reported nowhere, or to another run (a top-up's own run), is not counted here."""
    key = run.record.get("reported_to")
    if not key:
        return []
    return [r for r in run.ledger.get("runs") or [] if r is not run.record and r.get("reported_to") == key]


def whole_run(out: dict, earlier: list[dict], *, continued: bool = False) -> dict:
    """The summary of this session with the earlier sessions of the same server run added: spent, calls, steps, items
    judged and the budgets each session was given. The bundle replaces the run's figures, so they must cover all of it;
    `sessions` keeps this session's own spend and budget apart. `continued`: this session was given what the run's budget
    left (a resume, cli._scan), so the run's budget is that plus what the earlier sessions spent, not a sum of budgets.
    Answers the earlier sessions paid for are counted as judged, not again as reused."""
    calls = [c for r in earlier for c in r.get("calls") or [] if isinstance(c, dict)]
    before = sum(float(c.get("cost_usd") or 0) for c in calls)
    done = [c for c in calls if c.get("status") == "done"]
    by_step = dict(out["spent_by_step"])
    for c in calls:
        step = c.get("step") or "other"
        by_step[step] = round(by_step.get(step, 0.0) + float(c.get("cost_usd") or 0), 6)
    budgets = [float(r["budget_usd"]) for r in earlier if isinstance(r.get("budget_usd"), (int, float))]
    spent = round(out["spent_usd"] + before, 4)
    paid_before = sum(int(c.get("items") or 0) for c in done)
    judged = out["judged_items"] + paid_before
    budget = out["budget_usd"]
    if budget is not None:
        budget = round(budget + (before if continued else sum(budgets)), 2)
    whole = {**out, "spent_usd": spent, "spent_by_step": by_step, "calls": out["calls"] + len(done),
             "calls_failed": out["calls_failed"] + sum(1 for c in calls if c.get("status") == "failed"),
             "budget_usd": budget, "reused_items": max(out["reused_items"] - paid_before, 0),
             "judged_items": judged, "cost_per_judged_item_usd": round(spent / judged, 4) if judged and spent else None,
             "sessions": {"count": len(earlier) + 1, "this_usd": out["spent_usd"], "this_budget_usd": out["budget_usd"]}}
    if out["cost_per_verified_fix_basis"] == "this run" and out["verified_fixes"]:
        whole["cost_per_verified_fix_usd"] = round(spent / out["verified_fixes"], 2) if spent else None
    return whole


def budget_reason(s: dict) -> str:
    """Why what is left was not asked, with what was spent of what: the budget was really reached, or the plan's
    estimate left it out while money was left (said with how much)."""
    spent, budget = float(s.get("spent_usd") or 0.0), s.get("budget_usd")
    if s.get("scan_budget_usd") is not None:
        spent, budget = float(s.get("scan_spent_usd") or 0.0), s["scan_budget_usd"]
    of = f"${spent:,.2f} of ${float(budget):,.2f}" if budget is not None else f"${spent:,.2f}"
    whose = " (every engine)" if s.get("scan_budget_usd") is not None else ""
    if s.get("stopped_by_budget"):
        return f"The budget was reached: spent {of}{whose}"
    left = (float(budget) - spent) if budget is not None else 0.0
    return (f"Not asked: the plan's estimate did not fit them in the budget; spent {of}{whose}"
            + (f", ${left:,.2f} not spent" if left >= 0.01 else ""))


def bump_line(s: dict) -> str:
    """One line when the run passed its budget by the bump, else ''."""
    b = s.get("bump") or {}
    used = float(b.get("used_usd") or 0.0)
    if used < 0.005:
        return ""
    refs = list(b.get("for") or [])
    # engines side by side: past the scan's budget; what an engine spent past its own share from the other engines'
    # unspent shares is not the bump (scanplan.lines says both)
    whose = "the scan's budget" if s.get("scan_budget_usd") is not None else "the budget"
    return (f"bumped   ${used:,.2f} past {whose} (bump at most ${float(b.get('allowed_usd') or 0):,.2f}), only to finish "
            f"proving and reviewing issues already found" + (f": {', '.join(refs[:8])}" + (f" and {len(refs) - 8} more" if len(refs) > 8 else "")
                                                            if refs else ""))


def after_lines(s: dict, *, minutes: float | None = None) -> list[str]:
    billing = s["billing"]
    head = f"Done  " + (f"{minutes:.0f} min · " if minutes is not None and minutes >= 1.5 else "") + money(s["spent_usd"], billing)
    if s.get("budget_usd") is not None:
        head += f" of ${s['budget_usd']:,.2f}"
    head += " (est. at API rates)" if billing != "api_key" else " (billed to the API key)"
    if s.get("scan_budget_usd") is not None:
        head += f" · every engine so far {money(s.get('scan_spent_usd') or 0.0, billing)} of the scan's ${s['scan_budget_usd']:,.2f}"
    lines = [head]
    if bump_line(s):
        lines.append("  " + bump_line(s))
    lines.append(f"  judged   {s['judged_items']:,} by the agent this run" + (f" · {s['reused_items']:,} answered before, not paid again" if s.get("reused_items") else ""))
    fix = f"  verified {s['verified_fixes']} fix{'es' if s['verified_fixes'] != 1 else ''} (sandbox: same rows, reads less)"
    if s.get("cost_per_verified_fix_usd"):
        fix += f" · ${s['cost_per_verified_fix_usd']:,.2f} per verified fix" + (
            " (over every run of this out dir)" if s.get("cost_per_verified_fix_basis") == "all runs" else "")
    lines.append(fix)
    if s.get("usage_limits"):
        u = s["usage_limits"]
        lines.append(f"  agent limits: {u['events']} pause(s) ({', '.join(k.replace('_', ' ') for k in u['kinds'])}), waited "
                     f"{u['waited_s'] / 60:.0f} min, then {u['concurrency_after']} call(s) at a time")
    if s.get("cost_per_judged_item_usd"):
        lines.append(f"  ${s['cost_per_judged_item_usd']:,.3f} per judged item")
    if s.get("reads_covered_by_verified_fixes") is not None:
        lines.append(f"  reads covered by a verified fix: {s['reads_covered_by_verified_fixes']:.1%} of measured database reads")
    na = s["not_asked"]
    if na["items"]:
        lines.append(f"  not asked yet {na['items']:,} · est. ${na['est_low_usd']:,.2f}–{na['est_high_usd']:,.2f}")
        for kind, k in sorted(na["by_kind"].items(), key=lambda kv: -kv[1]["est_high_usd"]):
            lines.append(f"     {k['items']:,} {KIND_LABEL.get(kind, kind)}   est. ${k['est_low_usd']:,.2f}–{k['est_high_usd']:,.2f}")
        ul = na.get("usage_limit")
        if ul:
            stop = s.get("stopped_by_usage_limit") or {}
            lines.append(f"     of them {ul['items']:,} not asked because the agent's usage limit was reached (not the budget)"
                         + (f"; it resets {stop['resets_at']}" if stop.get("resets_at") else "")
                         + f" · est. ${ul['est_low_usd']:,.2f}–{ul['est_high_usd']:,.2f}")
            lines.append("  continue   codecop scan   (after the limit resets; nothing paid twice)")
        elif s.get("stopped_by_budget") or (s.get("planned") or {}).get("over_budget"):
            lines.append(f"     {budget_reason(s)}")
            lines.append("  continue   codecop scan --top-up --budget N   (nothing paid twice)")
    else:
        lines.append("  not asked 0 · the next scan pays only for statements that change")
    return lines


# ---- the one question -------------------------------------------------------------------------------------------------

def interactive() -> bool:
    """A person at a terminal (never in CI)."""
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def over_budget_choice(p: dict, billing: str, *, ask: bool, read=input, write=print) -> str:
    """The only question a run asks, before anything is spent, on a terminal, when the estimate's high end is above the
    budget: Enter spends the budget in value order (`budget`), `a` judges everything (`all`), `n` is a free look (`none`).
    Without a terminal or with --yes: `budget`, never asked."""
    if not p.get("over_budget") or not ask:
        return "budget"
    noun = "usage" if billing == "plan" else "cost"
    write(f"  The estimate (${p['est_low_usd']:,.2f}–{p['est_high_usd']:,.2f}) is above the budget (${p['budget_usd']:,.2f}).")
    write(f"  [Enter] spend ${p['budget_usd']:,.2f} in value order" + (f": about {p['fit_items']:,} of {p['items']:,} items" if p.get("items") else ""))
    write(f"  [a]     judge everything, est. {noun} ${p['est_low_usd']:,.2f}–{p['est_high_usd']:,.2f}")
    write("  [n]     free look: rules and sandbox only")
    try:
        answer = (read("  > ") or "").strip().lower()
    except EOFError:
        answer = ""
    return "all" if answer in ("a", "all") else "none" if answer in ("n", "no", "none") else "budget"


def confirmed_budget(repo_root: Path, budget: float) -> bool:
    from . import statedir
    p = statedir.file(repo_root, CONSENT_FILE)
    data = _read(p if p.exists() else statedir.legacy_file(repo_root, CONSENT_FILE), {})     # an earlier version's: read only
    try:
        return float(data.get("confirmed_budget_usd") or 0) >= budget
    except (TypeError, ValueError):
        return False


def remember_budget(repo_root: Path, budget: float) -> None:
    try:
        from . import statedir
        p = statedir.file(repo_root, CONSENT_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"confirmed_budget_usd": budget, "at": now()}, indent=1))
    except OSError:
        pass


def write_plan(out_dir: Path, p: dict, extra: dict | None = None) -> dict:
    """agent_plan.json: the queue (labels and numbers, no SQL) and the estimate, for the report and the console."""
    doc = {"schema_version": 1, "generated_at": now(), **{k: v for k, v in p.items() if k != "queue"},
           "queue": [public_item(it) for it in p["queue"]], **(extra or {})}
    try:
        (out_dir / PLAN_FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    except OSError:
        pass
    return doc
