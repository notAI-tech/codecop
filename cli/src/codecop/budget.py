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

from .agent import AgentError

LEDGER_FILE = "agent_ledger.json"
PLAN_FILE = "agent_plan.json"
CONSENT_FILE = "agent_budget.json"      # in <repo>/.codecop: a budget above confirm_above_usd that was confirmed for this repository

AGENT_DEFAULTS = {
    "budget_usd": 50.0,                 # one ceiling for the whole run, every paid step, est. at API rates
    "confirm_above_usd": 100.0,         # a budget above this (from settings) is confirmed once per repository
    "pr_budget_usd": 5.0,               # the budget of a `--changed-since` scan
    "concurrency": 6,                   # agent calls at a time
    "call_timeout_s": 1800,             # one agent call; a rank batch that times out is asked again in two halves
    "min_call_usd": 0.5,                # a call is not started with less than this left: it could not finish
    "max_call_usd": 5.0,                # what one call may spend (and holds of the budget while it runs) when its step gives
                                        # no cap of its own: calls side by side must not each hold everything that is left
    "cost_per_item_usd_low": 0.03,      # the first-run prior per item (a rough prior)
    "cost_per_item_usd_high": 0.06,     # ... after the first calls the repository's own ledger decides (learned)
    "cost_per_table_usd_low": 0.05,     # the profile step per table (a rough prior)
    "cost_per_table_usd_high": 0.25,
    "cost_per_assembled_usd_low": 0.10,   # a query written out from its builder (`rank --focus assembled`): the agent reads
    "cost_per_assembled_usd_high": 0.40,  # ... the builder and its callers, so more than a rank item; learned after the first calls
    "areas_call_usd_low": 0.05,         # the one call that classifies the code areas
    "areas_call_usd_high": 0.30,
    "call_usd_low": 0.05,               # what one call costs at least, however few items it asks about
    "call_usd_high": 0.15,
    "seconds_per_call_low": 45,
    "seconds_per_call_high": 320,
    "api_key_first_run_wait_s": 5,      # the first run billed to an API key waits this long after the plan (Ctrl-C spends nothing)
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
SIDE_BY_SIDE = ("loops", "groups")     # steps whose calls run side by side with no cap of their own (BudgetRunner)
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
STEP_COST: dict[str, tuple[float, float]] = {}


def register_queue_kind(kind: str, *, step: str, label: str, next_step: str, items_per_call: int = 20,
                        cost: tuple[float, float] = (0.03, 0.06)) -> None:
    """Add a question kind of a kind of finding (kinds/__init__.py) to the one queue: its step, its words, its next step,
    items per call and the prior per item. The same name again replaces it."""
    if kind not in KINDS:
        KINDS.append(kind)
    STEP_OF[kind], KIND_LABEL[kind], NEXT_STEP[kind] = step, label, next_step
    ITEMS_PER_CALL[step] = int(items_per_call)
    STEP_COST[step] = (float(cost[0]), float(cost[1]))


def agent_settings(config: dict | None) -> dict:
    """The `[agent]` table of codecop.toml over the defaults. Numbers must be zero or more; `items_per_call` is a table of whole
    numbers above zero by step (rank, observed, scenario); `budget_usd = "none"` (or false) means no ceiling."""
    cfg = dict(config or {})
    out = dict(AGENT_DEFAULTS)
    for key, default in AGENT_DEFAULTS.items():
        value = cfg.get(key)
        if value is None:
            continue
        if key == "budget_usd" and (value is False or str(value).strip().lower() in ("none", "off", "unlimited")):
            out[key] = None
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


def learned_per_item(ledger: dict, step: str) -> float | None:
    """What one item of this step cost on average in this repository's earlier calls (done calls that said how many items
    they asked about), or None before the first."""
    cost = items = 0.0
    for r in ledger.get("runs") or []:
        for c in r.get("calls") or []:
            if c.get("step") == step and c.get("status") == "done" and int(c.get("items") or 0) > 0 and float(c.get("cost_usd") or 0) > 0:
                cost += float(c["cost_usd"])
                items += int(c["items"])
    return cost / items if items else None


class Estimator:
    """Cost ranges per item: the repository's own ledger once it has calls of a step, the settings' prior before that."""

    def __init__(self, settings: dict, ledger: dict | None = None):
        self.s, self.ledger = settings, ledger or {"runs": []}

    def per_item(self, step: str) -> tuple[float, float, str]:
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
            return float(self.s["cost_per_assembled_usd_low"]), float(self.s["cost_per_assembled_usd_high"]), "prior"
        if step in STEP_COST:
            learned = learned_per_item(self.ledger, step)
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
        self.budget = budget_usd
        self.cond = ctx.Condition(ctx.RLock())         # guards every value below; Runs of the pool use it as their lock
        self._limit = ctx.Value("i", max(int(concurrency), 1), lock=False)
        self._active = ctx.Value("i", 0, lock=False)
        self._spent = ctx.Value("d", 0.0, lock=False)
        self._reserved = ctx.Value("d", 0.0, lock=False)
        self._planned = ctx.Value("d", 0.0, lock=False)   # what the engines' plans so far may spend (their high estimates)
        self.sandbox = ctx.RLock()
        self.planned = ctx.Event()                      # the first engine made its plan (and its over-budget choice)
        self._choice = ctx.Array("c", 16)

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

    def room_for(self, committed: float, spent: float) -> float | None:
        """What one engine may still spend now: the budget less what every engine spent and holds, less what the other
        engines committed and have not spent yet. `committed`, `spent`: this engine's. None: no ceiling."""
        if self.budget is None:
            return None
        with self.cond:
            others_left = max(self._planned.value - committed - max(self._spent.value - spent, 0.0), 0.0)
            return max(round(self.budget - self._spent.value - self._reserved.value - others_left, 6), 0.0)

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
        self.calls: list[dict] = []
        self.on_call = on_call or (lambda call, run: None)
        self.note = _Note()
        self.stopped_by_budget = False
        # the agent CLI's usage or rate limit (agent.UsageLimitError): each event, and whether the run stopped asking
        self.limits: list[dict] = []
        self.stopped_by_limit: dict | None = None
        self.stopped_first = ""                 # "budget" or "usage_limit": what stopped the asking first
        self.gate = SharedGate(pool) if pool is not None else Gate(int(self.settings.get("concurrency") or 6))
        self.sleep = time.sleep                 # tests replace it
        self.ledger = load_ledger(out_dir)
        self.estimator = Estimator(self.settings, self.ledger)
        self.record = {"run_id": run_id or now(), "started_at": now(), "budget_usd": budget_usd, "budget_basis": basis_text,
                       "billing": billing, "calls": self.calls, "limits": self.limits}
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

    # what is left: None means no ceiling
    def left(self) -> float | None:
        if self.budget is None:
            return None
        if self.pool is not None and self.pool.budget is not None:
            return round(self.pool.budget - self.pool.spent - self.pool.reserved, 6)
        return round(self.budget - self.spent - self.reserved, 6)

    def remaining(self) -> float | None:
        if self.budget is None:
            return None
        if self.pool is not None and self.pool.budget is not None:
            return max(round(self.pool.budget - self.pool.spent, 6), 0.0)
        return max(round(self.budget - self.spent, 6), 0.0)

    def can_pay(self, amount: float) -> bool:
        left = self.left()
        return left is None or left >= max(float(amount), 0.0)

    def save(self) -> None:
        if not self.out_dir:
            return
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self.record["spent_usd"] = round(self.spent, 6)
            self.record["finished_at"] = now()
            (self.out_dir / LEDGER_FILE).write_text(json.dumps(self.ledger, indent=1, ensure_ascii=False))
        except OSError:
            pass

    def tell(self, step: str, items: int = 0, estimate: tuple = (0.0, 0.0)) -> None:
        """Say, for the calls this thread makes next, which step they belong to and how many items each asks about."""
        self.note.step, self.note.items, self.note.estimate = step, int(items), tuple(estimate)

    def wrap(self, runner, step: str = "") -> "BudgetRunner":
        return runner if isinstance(runner, BudgetRunner) else BudgetRunner(runner, self, step)

    def add(self, call: dict, freed: float = 0.0) -> None:
        """Record a call; `freed`: what it held of the budget, given back in the same step as its cost is counted (between
        the two, a call side by side would see budget that is spent)."""
        with self.lock:
            self.calls.append(call)
            self.spent += float(call.get("cost_usd") or 0)
            if freed:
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

    def tell(self, step: str, items: int = 0, estimate: tuple | None = None) -> None:
        """What the next calls of this thread ask about (step, items); the estimate from the run's own estimator."""
        self.run_.tell(step, items, estimate if estimate is not None else self.run_.estimator.range(step, items))

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=None):
        """One agent call. A usage or rate limit is a pause: the call waits (Run.on_limit) and is tried again; when the run
        cannot wait, it raises UsageLimitError and every later call of the run does too, without starting."""
        from .agent import UsageLimitError
        r = self.run_
        step = r.note.step or self.step or "other"
        items, estimate = r.note.items, r.note.estimate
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
                    return self._once(prompt, schema, cwd, model, max_budget_usd, timeout_s, step, items, estimate)
            except UsageLimitError as e:
                wait = r.on_limit(e, attempt)
                if wait is None:
                    raise
                attempt += 1
                r.sleep(wait)

    def _once(self, prompt, schema, cwd, model, max_budget_usd, timeout_s, step, items, estimate):
        from .agent import UsageLimitError
        r = self.run_
        with r.lock:
            left = r.left()
            cap, held = max_budget_usd, 0.0
            if left is not None:
                floor = float(r.settings["min_call_usd"])
                # calls side by side (other steps, other engines) hold what they may spend: a call that needs more than is
                # left now waits for them to finish instead of starting short or being refused while budget is only held
                while left < max(floor, float(cap or 0.0)) and r.held() > 1e-9:
                    r.lock.wait(SharedGate.WAIT_S)
                    left = r.left()
                if left < floor:
                    r.stopped_by_budget = True
                    r.stopped_first = r.stopped_first or "budget"
                    call = {"step": step, "items": items, "status": "not_started", "reason": "budget", "cost_usd": 0.0,
                            "estimate_low_usd": estimate[0] if estimate else 0.0, "estimate_high_usd": estimate[1] if estimate else 0.0,
                            "at": now()}
                    r.calls.append(call)
                    r.save()
                    raise AgentError(f"budget reached: ${max(left, 0):.2f} of the run budget ${r.budget:.2f} is left, "
                                     f"less than one call needs (agent.min_call_usd {floor:g})")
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
                held = cap
                r.reserved += held
        kw = {"model": model, "max_budget_usd": cap}
        if self._timeout:
            kw["timeout_s"] = int(timeout_s or r.settings["call_timeout_s"])
        started = time.monotonic()
        call = {"step": step, "items": items, "estimate_low_usd": estimate[0] if estimate else 0.0,
                "estimate_high_usd": estimate[1] if estimate else 0.0, "at": now(), "billing": r.billing}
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
            # a call that ran into its limit does not say what it spent: count its whole cap, so the total stays under the budget
            call.update(status="failed", reason="budget" if over else "agent_error", error=str(e)[:300],
                        cost_usd=round(float(cap or 0.0), 6) if over else 0.0, cost_reported=False,
                        duration_s=round(time.monotonic() - started, 1), usage_limit=_usage_limit(str(e)))
            if over:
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
        r.add(call, freed=held)
        return result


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
    """Measured share first (largest first), then request paths and recurring work, then the rest by static score. The
    code-area roles and the table sizes come before everything: the queue's order and the proof depend on them."""
    if it.get("kind") in ("areas", "table_profile"):
        return (-1, 0.0, 0, 0.0)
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
    table-size step the proof needs). Items that are asked in one call together (`group`) fit as a whole or not at all."""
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
    used, chosen, groups = 0.0, [], {}
    for it in queue:
        if it.get("group"):
            groups.setdefault(it["group"], []).append(it)
    seen_groups: set[str] = set()
    for it in queue:
        g = it.get("group")
        if g:
            if g in seen_groups:
                continue
            seen_groups.add(g)
            members = groups[g]
            mid = sum((m["est_low_usd"] + m["est_high_usd"]) / 2 for m in members)
            if room is None or used + mid <= room + 1e-9:
                used += mid
                chosen += members
            continue
        mid = (it["est_low_usd"] + it["est_high_usd"]) / 2
        if room is None or used + mid <= room + 1e-9:
            used += mid
            chosen.append(it)
    picked = {id(x) for x in chosen}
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
    return {"queue": queue, "by_kind": [by_kind[k] for k in KINDS if k in by_kind], "items": len(queue),
            "est_low_usd": total_lo, "est_high_usd": total_hi, "reserve_low_usd": reserve[0], "reserve_high_usd": reserve[1],
            "calls": calls, "seconds_low": secs[0], "seconds_high": secs[1], "budget_usd": budget,
            "over_budget": budget is not None and total_hi > budget + 1e-9,
            "fit_items": sum(1 for it in queue if it["fits"]), "fit_low_usd": fit_lo, "fit_high_usd": fit_hi,
            "estimate_basis": {k: estimator.per_item(STEP_OF[k])[2] for k in by_kind}}


def chosen(p: dict, kind: str) -> list[dict]:
    return [it for it in p["queue"] if it["kind"] == kind and it.get("fits")]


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
    if not left or room is None or room <= 0:
        return []
    step = STEP_OF.get(kind, kind)
    done = [c for c in run.calls if c.get("step") == step and c.get("status") == "done"]
    units = sum(int(c.get("items") or 0) for c in done)
    cost = sum(float(c.get("cost_usd") or 0) for c in done)
    spent = run.spent_by_step()
    pending: dict[str, float] = {}
    for it in p.get("queue") or []:
        if it.get("fits") and it["kind"] != kind:
            s = it.get("step") or STEP_OF.get(it["kind"], it["kind"])
            if s in finished:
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


def plan_lines(p: dict, billing: str, *, pulled: bool, budget_basis: str = "", cached: int = 0, set_aside: dict | None = None) -> list[str]:
    """Before: what will be judged, by step, its range and time, and what the budget buys."""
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
    noun = "usage, not billed per token" if billing == "plan" else "billed to the API key" if billing == "api_key" else "est. at API rates"
    budget = "no limit" if p["budget_usd"] is None else f"${p['budget_usd']:,.2f}"
    lines.append(f"  budget {budget}" + (f" ({budget_basis})" if budget_basis else "") + f" · {'plan login: ' if billing == 'plan' else ''}{noun}")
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
        **({"scan_budget_usd": run.pool.budget, "scan_spent_usd": round(run.pool.spent, 4)}
           if run is not None and run.pool is not None and run.pool.budget is not None else {}),
        "spent_usd": spent, "calls": len(calls), "calls_failed": sum(1 for c in (run.calls if run else []) if c.get("status") == "failed"),
        "stopped_by_budget": bool(run and run.stopped_by_budget),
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
    return out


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


def after_lines(s: dict, *, minutes: float | None = None) -> list[str]:
    billing = s["billing"]
    head = f"Done  " + (f"{minutes:.0f} min · " if minutes is not None and minutes >= 1.5 else "") + money(s["spent_usd"], billing)
    if s.get("budget_usd") is not None:
        head += f" of ${s['budget_usd']:,.2f}"
    head += " (est. at API rates)" if billing != "api_key" else " (billed to the API key)"
    if s.get("scan_budget_usd") is not None:
        head += f" · every engine so far {money(s.get('scan_spent_usd') or 0.0, billing)} of the scan's ${s['scan_budget_usd']:,.2f}"
    lines = [head]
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
            lines.append("  continue   codecop scan --budget N   (nothing paid twice)")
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
    data = _read(repo_root / ".codecop" / CONSENT_FILE, {})
    try:
        return float(data.get("confirmed_budget_usd") or 0) >= budget
    except (TypeError, ValueError):
        return False


def remember_budget(repo_root: Path, budget: float) -> None:
    try:
        (repo_root / ".codecop").mkdir(parents=True, exist_ok=True)
        (repo_root / ".codecop" / CONSENT_FILE).write_text(json.dumps({"confirmed_budget_usd": budget, "at": now()}, indent=1))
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
