"""What the budget left: the parts of a scan not looked at because of money, with what covering them would cost (est.).

The coverage (coverage_checked.py) says per part why something was not looked at; this collects the parts whose reason is
money, each with its count and the estimate of the rest from the plan's own estimates (budget.Estimator: the repository's
ledger once it has calls of a step, the settings' priors before), as a range:

  entry_points  entry points no hunt read: the reading plan's files no pass opened (huntplan), in hunt passes
  hunts         hunt passes the plan left out
  statements    questions not asked (the after summary's not asked items, the agent's usage limit apart)
  proofs        leads not proven for money (prove.json / prove_general.json `left`)
  likely        leads not reviewed for money
  checklist     the checklist pass skipped for money

`codecop scan --top-up --budget N` spends N on these only (stored answers are reused). Written to `<out>/budget_short.json`
and `coverage.repository.checked.budget`; a hosted job's runner sends it with the completion, and the console offers the
top-up to an admin.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

FILE = "budget_short.json"
MONEY_WORDS = ("budget", "money", "not asked", "spent")


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _config(root: Path | None) -> dict:
    if root is None:
        return {}
    try:
        from .cli import load_config
        return load_config(Path(root)) or {}
    except Exception:       # noqa: BLE001
        return {}


def _estimator(out_dir: Path, config: dict):
    from . import budget, checklist, generalhunt, generalprove, hunt, prover  # noqa: F401 -- their queue kinds' priors
    try:
        st = budget.agent_settings(config.get("agent"), config.get("review"))
    except ValueError:
        st = budget.agent_settings(None)
    return budget.Estimator(st, budget.load_ledger(out_dir), out_dir)


def _plans(out_dir: Path) -> list[dict]:
    """The agent_plan.json of this out dir and of each engine's directory under it."""
    from .coverage import out_layout
    top, _index, runs = out_layout(Path(out_dir))
    dirs = {Path(out_dir).resolve(), *(Path(top / r.directory).resolve() for r in runs if getattr(r, "directory", None))}
    return [d for d in (_load(p / "agent_plan.json") for p in sorted(dirs)) if isinstance(d, dict)]


def _part(key: str, label: str, count: int, unit: str, lo: float, hi: float) -> dict:
    return {"key": key, "label": label, "count": int(count), "unit": unit, "est_low_usd": round(lo, 2), "est_high_usd": round(hi, 2)}


def parts(out_dir: Path, root: Path | None, checked: dict) -> dict | None:
    """The `budget` object of the coverage's `checked`, or None when nothing was cut by money."""
    from . import hunt, huntplan
    config = _config(root)
    est = _estimator(out_dir, config)
    out: list[dict] = []
    plans = _plans(out_dir)
    # measured wins (same output, measured gain) the review did not reach for money: first in any top-up (scanplan.py)
    n_wins, n_problems = unreviewed_wins(out_dir), unreviewed_wins(out_dir, ("problem",))
    if n_wins:
        lo, hi = est.range("review", n_wins)
        out.append(_part("reviews", "measured gains not reviewed", n_wins, "findings", lo, hi))
    if n_problems:
        # measured problems with no fix whose review the money did not reach: hidden until reviewed
        lo, hi = est.range("review", n_problems)
        out.append(_part("problem_reviews", "measured problems not reviewed", n_problems, "findings", lo, hi))
    # hunt passes the plan left out for money (never asked, so no entry point was read by them)
    left_out = [it for p in plans for it in p.get("queue") or [] if it.get("kind") in ("hunt", "hunt_general") and not it.get("fits")]
    from .coverage_checked import hunts_dir
    hd = hunts_dir(Path(out_dir))      # a multi-engine scan: the engine directory its hunts ran in
    ran = {k: (_load(hd / f) or {}).get("source") == "agent" for k, f in (("hunt", "hunt.json"), ("hunt_general", "hunt_general.json"))}
    left_out = [it for it in left_out if not ran.get(it["kind"])]
    if left_out:
        out.append(_part("hunts", "hunt passes not asked", len(left_out), "passes", sum(float(it.get("est_low_usd") or 0) for it in left_out),
                         sum(float(it.get("est_high_usd") or 0) for it in left_out)))
    ep = checked.get("entry_points") or {}
    n_ep = int(ep.get("not_read_budget") or 0)
    if n_ep and not left_out:
        try:
            tool_calls = int(hunt.settings_of(config)["tool_calls"])
        except ValueError:
            tool_calls = int(hunt.SETTINGS["tool_calls"])
        # the entry points not read are counted over the whole repository: so are the passes that would read them (a scan
        # limited to areas read its own areas' files, which left none to price)
        u = huntplan.unread(hd, scoped=False)
        n = huntplan.passes_for(len(u["rows"]), u["per_pass"], tool_calls)
        lo, hi = est.range("hunt", n) if n else (0.0, 0.0)
        out.append(_part("entry_points", "entry points not read", n_ep, "entry points", lo, hi))
    # questions the plan did not fit or the run did not reach (its after summary), the agent's usage limit apart
    q = {"count": 0, "lo": 0.0, "hi": 0.0, "kinds": set()}
    for p in plans:
        a = p.get("after") or {}
        na = a.get("not_asked") or {}
        if a.get("no_agent") or a.get("budget_usd") is None or not int(na.get("budget_items") or 0):
            continue
        ul = na.get("usage_limit") or {}
        q["count"] += int(na["budget_items"])
        q["lo"] += float(na.get("est_low_usd") or 0) - float(ul.get("est_low_usd") or 0)
        q["hi"] += float(na.get("est_high_usd") or 0) - float(ul.get("est_high_usd") or 0)
        q["kinds"] |= set((na.get("by_kind") or {}))
    if q["count"]:
        words = "statements not asked" if q["kinds"] <= {"statement", "assembled"} else "questions not asked"
        out.append(_part("statements", words, q["count"], "items", max(q["lo"], 0.0), max(q["hi"], 0.0)))
        # the steps its questions are asked in whose first call needs one call's minimum (price): rank, table sizes, ...
        from .budget import SIZED_STEPS, SMALL_CALLS, STEP_OF
        out[-1]["calls"] = max(len({STEP_OF.get(k, k) for k in q["kinds"]} - set(SMALL_CALLS) - SIZED_STEPS), 1)
    passes = {p.get("key"): p for p in checked.get("passes") or []}

    def money(key: str) -> int:
        return sum(int(r.get("count") or 0) for r in (passes.get(key) or {}).get("reasons") or [] if r.get("code") == "budget")
    n = money("proofs")
    if n:
        # each lead at its own prover's estimate: the general prover's leads (G, K) from prove_general.json's words
        from .coverage_checked import classify
        general = (_load(hd / "prove_general.json") or {}).get("left") or {}
        n_g = min(sum(1 for w in general.values() if classify(str(w)) == "budget"), n)
        (a, b), (c, d) = est.range("prove", n - n_g), est.range("prove_general", n_g)
        out.append(_part("proofs", "leads not proven", n, "leads", a + c, b + d))
    n = money("likely")
    if n:
        lo, hi = est.range("review", 2 * n)
        out.append(_part("likely", "leads not reviewed", n, "leads", lo, hi))
    if money("checklist") and not (passes.get("checklist") or {}).get("ran"):
        lo, hi = est.range("hunt_checklist", 1)
        out.append(_part("checklist", "checklist pass skipped", 1, "pass", lo, hi))
    if not out:
        return None
    lo, hi = round(sum(x["est_low_usd"] for x in out), 2), round(sum(x["est_high_usd"] for x in out), 2)
    spent = [p.get("after") or {} for p in plans]
    floor = float(est.s.get("min_call_usd") or 0.0)
    keep = _keep(out_dir, config, est, out, floor)
    amount = price(out, keep, floor)
    short = {"schema_version": 1, "parts": out, "est_low_usd": lo, "est_high_usd": hi, "steps": steps(out, config, keep, floor),
             "budget_usd": next((a.get("budget_usd") for a in spent if a.get("budget_usd") is not None), None),
             "spent_usd": round(sum(float(a.get("spent_usd") or 0) for a in spent), 4),
             "reserve_usd": keep, "call_floor_usd": floor, "topup_usd": amount,
             "command": f"codecop scan --top-up --budget {amount}"}
    plan = checked.get("plan") if isinstance(checked.get("plan"), dict) else None
    from . import changed as changed_scope
    pr_scan = changed_scope.scope_of(out_dir) is not None      # a pull request: the change is its scope, never an area step
    if plan and plan.get("size") == "large" and isinstance(plan.get("next"), dict) and not pr_scan:
        # a large repository (sizeplan.py): what money buys next is the plan's next step, not a share of everything left
        nxt = plan["next"]
        short.update(steps=[], plan_step={k: nxt.get(k) for k in ("key", "arg", "est_low_usd", "est_high_usd")}, command=nxt["command"])
        short.pop("topup_usd", None)        # the size plan's step prices itself (backend topup.budget_for)
    # the one place the rest's figure is made: the run summary, `codecop coverage`, findings.json and so the API, MCP and
    # console read it from here. After a top-up each part is held to the estimate before it (not_higher)
    run = _last_run(out_dir)
    stored = _load(Path(out_dir) / FILE)
    stored = stored if isinstance(stored, dict) else None
    from . import cli
    if stored and stored.get("run") == run and isinstance(stored.get("before"), dict):
        before = stored["before"]       # this run was a top-up: the figure from before it, kept when it finished
    elif getattr(cli, "TOP_UP", False) and stored and stored.get("run") != run:
        before = {k: v for k, v in stored.items() if k not in ("before", "run")}   # a top-up running now: the last scan's
    else:
        return {**short, "run": run}
    return {**not_higher(short, before), "before": before, "run": run}


def _dirs(out_dir: Path) -> list[Path]:
    from .coverage import out_layout
    top, _index, runs = out_layout(Path(out_dir))
    return sorted({Path(out_dir).resolve(), *(Path(top / r.directory).resolve() for r in runs if getattr(r, "directory", None))})


def unreviewed_wins(out_dir: Path, paths: tuple = ("fix", "trade_off")) -> int:
    """Measured wins (headed for Fixed or a trade-off; `paths` ("problem",): measured problems with no fix) whose review
    the budget did not reach, every engine's."""
    from . import sceptic, showgate
    n = 0
    for d in _dirs(out_dir):
        for f in (_load(d / "findings.json") or {}).get("findings") or []:
            o = f.get("outcome") if isinstance(f, dict) and isinstance(f.get("outcome"), dict) else {}
            ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
            was = ev.get("was") if isinstance(ev.get("was"), dict) else {}
            if o.get("reason") == sceptic.NOT_REVIEWED and ev.get("why") in ("budget_reached", "budget") \
                    and showgate.path_of({**f, "outcome": {**o, **was}}) in paths:
                n += 1
    return n


# parts whose calls start only with agent.min_call_usd left (budget.call_floor; rank.MIN_BATCH_BUDGET_USD): each needs that
# much on top of its estimate for its first call to start. The review's parts are paid from the review's reserve
CALL_PARTS = ("statements", "proofs", "checklist", "hunts", "entry_points")
REVIEW_PARTS = ("reviews", "problem_reviews", "likely")


def price(parts_: list[dict], keep: float = 0.0, floor: float = 0.0) -> int:
    """What a top-up asks for, whole dollars (an estimate, not a bill): the parts' high end, plus what the run keeps for
    the review (`keep`, sceptic.reserve, uncapped; the review's parts are paid from it, not twice), plus one call's
    minimum (`floor`, agent.min_call_usd) per part whose calls must start (the questions': per step, `calls`). Owner: generous; never an amount that keeps the
    reserve and then cannot start a call (a $1 top-up of 9 questions left $0.34 and asked none)."""
    hi = sum(float(p.get("est_high_usd") or 0) for p in parts_)
    rev = sum(float(p.get("est_high_usd") or 0) for p in parts_ if p.get("key") in REVIEW_PARTS)
    calls = sum(int(p.get("calls") or 1) for p in parts_ if p.get("key") in CALL_PARTS)
    return max(math.ceil(hi - rev + max(float(keep or 0), rev) + float(floor or 0) * calls - 1e-9), 1)


def _keep(out_dir: Path, config: dict, est, parts_: list[dict], floor: float) -> float:
    """What a top-up of these parts keeps for the review (cli: review_keep): sceptic.reserve, not capped by the budget,
    per engine directory with a plan (each engine keeps its own), the stored reviews left out, the likely tier's once."""
    from . import likely, provemore, sceptic
    try:
        dirs = [d for d in _dirs(out_dir) if (d / "agent_plan.json").exists()] or [Path(out_dir)]
        passes = sum(int(p.get("count") or 0) for p in parts_ if p.get("key") == "hunts")
        tier = likely.money(out_dir, config, est.ledger, passes=passes)
        keep = 0.0
        for i, d in enumerate(dirs):
            less = sum(sceptic.stored_reviews(d).values())
            keep += sceptic.reserve(config, est.ledger, provemore.to_review(d, less=less), floor, 1e9, tier if i == 0 else 0.0)
        return round(keep, 2)
    except Exception:       # noqa: BLE001 -- an estimate's input: without it the amount is the parts' and one call each
        return 0.0


# the order money buys the parts left in: measured wins' reviews, proofs of leads already found and the likely tier's
# reviews of them, the questions (measured problems' fixes come first in the plan), then more reading
STEP_ORDER = ("reviews", "proofs", "likely", "problem_reviews", "statements", "checklist", "hunts", "entry_points")


def steps(parts_: list[dict], config: dict | None = None, keep: float = 0.0, floor: float = 0.0) -> list[dict]:
    """What the next amounts buy, each part at the middle of its estimate per unit, in STEP_ORDER: [{budget_usd, buys:
    {key: count}, all}]. Amounts: [scan] topup_steps_usd (default 10, 25) and the whole rest (price). Each amount keeps
    the review's reserve beyond the review's parts (`keep`) and one call's minimum per call part it starts (`floor`)."""
    raw = ((config or {}).get("scan") or {}).get("topup_steps_usd") or (10, 25)
    amounts = [float(a) for a in raw if isinstance(a, (int, float)) and not isinstance(a, bool) and a > 0]
    whole = price(parts_, keep, floor)
    rev = sum(float(p.get("est_high_usd") or 0) for p in parts_ if p.get("key") in REVIEW_PARTS)
    order = sorted(parts_, key=lambda p: STEP_ORDER.index(p["key"]) if p["key"] in STEP_ORDER else len(STEP_ORDER))
    out = []
    for amount in sorted({a for a in amounts if a < whole}) + [whole]:
        left, buys = float(amount) - max(float(keep or 0) - rev, 0.0), {}
        for p in order:
            n = int(p.get("count") or 0)
            mid = (float(p.get("est_low_usd") or 0) + float(p.get("est_high_usd") or 0)) / 2
            per = mid / n if n else 0.0
            if p.get("key") in CALL_PARTS:
                left -= float(floor or 0) * int(p.get("calls") or 1)
            take = n if per <= 0 or amount >= whole else min(n, int(max(left, 0.0) // per))
            if take:
                buys[p["key"]] = take
                left -= take * per
            if take < n:
                break       # in order: a later part only once this one is covered
        out.append({"budget_usd": round(amount, 2), "buys": buys, "all": amount >= whole})
    return out


def _last_run(out_dir: Path) -> str:
    """The started time of the out dir's last agent run (agent_ledger.json): which run a stored figure belongs to."""
    runs = (_load(Path(out_dir) / "agent_ledger.json") or {}).get("runs") or []
    return str((runs[-1] or {}).get("started_at") or "") if runs and isinstance(runs[-1], dict) else ""


PART_KINDS = {"reviews": (), "problem_reviews": (), "hunts": ("hunt", "hunt_general"), "entry_points": ("hunt",), "checklist": ("hunt_checklist",),
              "proofs": ("prove", "prove_general")}


def _short_of(out_dir: Path):
    """The budget_short.json that holds for this out dir: its own, else (an engine's directory of a multi-engine scan,
    whose parts are written once for the whole scan) the scan's, one level up beside engines.json."""
    own = _load(Path(out_dir) / FILE)
    if own is not None:
        return own
    up = Path(out_dir).resolve().parent
    return _load(up / FILE) if (up / "engines.json").exists() else None


def keep(items: list[dict], out_dir: Path) -> list[dict]:
    """A top-up's queue: only the items of the parts the last scan left for money (budget_short.json); every question
    kind counts as `statements`. Without that file (a scan from before it) the queue as it is."""
    short = _short_of(out_dir)
    if not isinstance(short, dict) or not isinstance(short.get("parts"), list):
        return items
    keys = {str(p.get("key")) for p in short["parts"] if isinstance(p, dict)}
    passes = {k for part, kinds in PART_KINDS.items() if part in keys for k in kinds}
    every = {k for kinds in PART_KINDS.values() for k in kinds}
    return [it for it in items if it["kind"] in passes or (it["kind"] not in every and "statements" in keys)]


def wants(out_dir: Path, *keys: str) -> bool:
    """Whether the last scan left any of these parts for money (True without budget_short.json: a scan from before it)."""
    short = _short_of(out_dir)
    if not isinstance(short, dict) or not isinstance(short.get("parts"), list):
        return True
    return any(isinstance(p, dict) and p.get("key") in keys for p in short["parts"])


def write(out_dir: Path, short: dict | None) -> None:
    try:
        (Path(out_dir) / FILE).write_text(json.dumps(short or {"schema_version": 1, "parts": []}, indent=1))
    except OSError:
        pass


def not_higher(short: dict | None, before: dict | None) -> dict | None:
    """A top-up's parts never cost more to cover than before it: each part at most its earlier estimate in proportion to
    what is left of it. A top-up asks few items per call, so its own calls raise the learned per-item cost (a call's
    overhead over few items) and the rest would look dearer for having been paid for."""
    if not short or not isinstance(before, dict):
        return short
    old = {p.get("key"): p for p in before.get("parts") or [] if isinstance(p, dict)}
    out = []
    for p in short.get("parts") or []:
        o = old.get(p["key"])
        if o and int(o.get("count") or 0) > 0:
            share = min(int(p["count"]) / int(o["count"]), 1.0)
            p = {**p, "est_low_usd": round(min(p["est_low_usd"], float(o.get("est_low_usd") or 0) * share), 2),
                 "est_high_usd": round(min(p["est_high_usd"], float(o.get("est_high_usd") or 0) * share), 2)}
        out.append(p)
    lo, hi = round(sum(x["est_low_usd"] for x in out), 2), round(sum(x["est_high_usd"] for x in out), 2)
    if short.get("plan_step"):
        return {**short, "parts": out, "est_low_usd": lo, "est_high_usd": hi}
    amount = price(out, float(short.get("reserve_usd") or 0), float(short.get("call_floor_usd") or 0))
    return {**short, "parts": out, "est_low_usd": lo, "est_high_usd": hi, "topup_usd": amount,
            "command": f"codecop scan --top-up --budget {amount}"}


def finish(out_dir: Path, root: Path | None) -> dict | None:
    """After a scan's spend summary: the money parts again (the questions not asked are known only now), into findings.json's
    coverage and budget_short.json. Returns them. Never raises."""
    try:
        path = Path(out_dir) / "findings.json"
        data = _load(path)
        ch = (((data or {}).get("coverage") or {}).get("repository") or {}).get("checked") if isinstance(data, dict) else None
        if not isinstance(ch, dict):
            write(out_dir, None)
            return None
        short = parts(out_dir, root, ch)
        if ch.get("budget") != short:
            ch["budget"] = short
            path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        write(out_dir, short)
        return short
    except Exception:       # noqa: BLE001 -- what the budget left is said when it can be; the scan never fails on it
        return None


def lines(short: dict | None, path: str = "") -> list[str]:
    """The scan summary's lines: each part with its estimate, the total and the command that continues."""
    if not short or not short.get("parts"):
        return []
    out = [f"  cut short by budget · est. ${short['est_low_usd']:,.2f}–{short['est_high_usd']:,.2f} to cover the rest"
           if not isinstance(short.get("plan_step"), dict) else
           "  cut short by budget · a large repository: covered one area at a time, busiest first (the size plan's steps)"]
    for p in short["parts"]:
        out.append(f"     {p['count']:,} {p['label']}: budget   est. ${p['est_low_usd']:,.2f}–{p['est_high_usd']:,.2f}")
    units = {p["key"]: p.get("label") or p["key"] for p in short["parts"]}
    for st in short.get("steps") or []:
        bought = ", ".join(f"{n:,} {units.get(k, k)}" for k, n in st["buys"].items()) or "less than one item"
        out.append(f"     next ${st['budget_usd']:,.0f}{' (all of it)' if st.get('all') else ''} buys: {bought}")
    cmd = short["command"].replace("codecop scan", f"codecop scan {path}".rstrip(), 1)
    ps = short.get("plan_step")
    if isinstance(ps, dict):        # a large repository: the size plan's next step (sizeplan.py)
        what = "the reviews of measured gains" if ps.get("key") == "wins" else f"area {ps.get('arg')}, whole"
        out.append(f"  next step  {cmd}   ({what}: est. ${float(ps.get('est_low_usd') or 0):,.2f}–{float(ps.get('est_high_usd') or 0):,.2f};"
                   " stored answers reused, nothing paid twice)")
        return out
    out.append(f"  continue   {cmd}   (only these parts; stored answers reused, nothing paid twice)")
    return out
