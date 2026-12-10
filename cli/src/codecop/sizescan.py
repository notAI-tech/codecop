"""The scan's side of the size plan (sizeplan.py): what `codecop scan` does with it, kept out of cli.py.

- `part`: after the free first look, this engine's costs by step, from its queue priced as the plan prices it (said in
  the engines' demand, so every engine of a scan makes the same choice);
- `scope`: at plan time, a large repository (or `--area`): the areas this scan covers are written, the queue keeps their
  questions in area order, the database hunt gets the passes their reading plan needs, this engine's share follows their
  cost, and what the budget covers is printed before any money is spent;
- `area_budget`: `--area` with no `--budget`: the step's estimate, its high end;
- `summary`: after any scan, the plan with each step's state, into `<out>/size_plan.json` and the terminal.
"""

from __future__ import annotations

import copy
import math
from pathlib import Path


def _say(console, text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def area_budget(root: Path, out_dir: Path, spec: str, config: dict, console) -> str | None:
    """`--area` with no --budget: the step's estimate, its high end rounded up (an estimate, not a bill)."""
    from . import sizeplan
    try:
        plan = sizeplan.build(out_dir, root, config)
    except Exception:       # noqa: BLE001 -- no plan: the usual default budget
        return None
    for s in (plan or {}).get("steps") or []:
        if (spec == "wins" and s["key"] == "wins") or (spec != "wins" and s["key"] != "wins"
                                                       and sizeplan.find([{"n": s["n"], "path": s["area"]}], spec)):
            amount = max(math.ceil(float(s["est_high_usd"]) - 1e-9), 1)
            _say(console, f"  --area {spec}: budget ${amount} (the step's estimate ${s['est_low_usd']:,.2f}–{s['est_high_usd']:,.2f}, "
                          "its high end; --budget sets another)")
            return str(amount)
    return None


def part(root: Path, out_dir: Path, inv: dict, items: list[dict], estimator, cfg: dict, config: dict, err) -> dict | None:
    """This engine's costs by step (sizeplan.engine_part), from its queue priced as the plan prices it. None when there is
    nothing to plan by area (no entry point) or it cannot be made (said: the scan then plans as before)."""
    from . import budget as budget_mod, sharedkinds, sizeplan
    from .coverage import out_layout
    try:
        areas = sizeplan.areas_of(inv, root, config, out_layout(out_dir)[0])
        if not areas:
            return None
        priced = budget_mod.plan(copy.deepcopy(items), None, estimator, concurrency=1, items_per_call=cfg["items_per_call"])["queue"]
        PRICED[str(Path(out_dir).resolve())] = [budget_mod.public_item(it) for it in priced]
        owner = not sharedkinds.active() or sharedkinds.owner()
        return sizeplan.engine_part(out_dir, priced, estimator, inv, areas, config, owner=owner, shared_kinds=owner)
    except Exception as e:      # noqa: BLE001 -- no size plan: the scan plans as before
        err.print(f"[yellow]  size plan: could not be made ({type(e).__name__}: {e}); the scan plans the whole repository[/yellow]",
                  highlight=False)
        return None


# out dir -> the whole queue priced (public items), before a scan limited to areas keeps only theirs: agent_plan.json
# carries it as `size_queue`, so the plan after the scan still prices the areas this scan did not ask
PRICED: dict[str, list[dict]] = {}


def plan_extra(out_dir: Path) -> dict:
    """What agent_plan.json carries for the size plan: the whole queue priced, when this scan made it."""
    got = PRICED.get(str(Path(out_dir).resolve()))
    return {"size_queue": got} if got is not None else {}


class NoSuchArea(ValueError):
    pass


def early_scope(root: Path, out_dir: Path, inv: dict, area: str | None, config: dict) -> None:
    """`--area N`, before the queue is built: the step's area is written now, so every pass that picks what to pay for
    (the hunt's continuation, the provers, the likely tier, the review) reads this step's area, not the last scan's.
    Raises NoSuchArea."""
    if not area or area == "wins":
        return
    from . import sizeplan
    from .coverage import out_layout
    areas = sizeplan.areas_of(inv, root, config, out_layout(out_dir)[0])
    a = sizeplan.find(areas, area)
    if a is None:
        raise NoSuchArea(f"no such area (a number from 1 to {len(areas)}, a path, or wins); `codecop scan --plan` lists them")
    sizeplan.write_scope(out_dir, areas, [a["n"]], f"--area {area}", wins=False)


def _lead_ok(out_dir: Path):
    from . import hunt, sizeplan
    ok = sizeplan.lead_in_scope(out_dir)
    leads = {str(ld.get("id")): ld for ld in (hunt.view(out_dir) or {}).get("leads") or [] if isinstance(ld, dict)}
    return lambda ref: ok(leads[str(ref)]) if str(ref) in leads else True


STAGES = (("read", "read the area", ("hunt", "hunt_general", "hunt_checklist")),
          ("prove", "prove what it raises and ask its questions", None))


def stage_lines(p: dict, size_scope: dict | None) -> list[str]:
    """An `--area N` step's plan in its three stages, in the order they spend: read, prove and ask, review; and what
    it holds outside the area (nothing, by the rule)."""
    if not size_scope or size_scope.get("wins", True) or not size_scope.get("chosen"):
        return []
    q = p.get("queue") or []
    read = [it for it in q if it["kind"] in STAGES[0][2]]
    rest = [it for it in q if it["kind"] not in STAGES[0][2]]
    outside = [it for it in rest if it["kind"] not in ("prove", "prove_general") and not it.get("area_rank")]

    def rng(items):
        lo = sum(float(it.get("est_low_usd") or 0) for it in items if it.get("fits"))
        hi = sum(float(it.get("est_high_usd") or 0) for it in items if it.get("fits"))
        return f"${lo:,.2f}–{hi:,.2f}" + (f" ({sum(1 for it in items if it.get('fits'))} of {len(items)} fit)" if items else " (none)")
    n = size_scope["chosen"][0]
    return [f"  step area {n}, in the order it spends: 1. read the area {rng(read)} · 2. prove and ask {rng(rest)} · "
            f"3. review ${float(p.get('reserve_low_usd') or 0):,.2f} kept · outside area {n}: {len(outside)} item(s)"]


def scope(root: Path, out_dir: Path, inv: dict, engine: str, mine: dict, scan_budget, split_part, queue: dict, *, pool, area,
          top_up: bool, config: dict, agent_cfg: dict, console, dry: bool = False) -> dict | None:
    """The size plan at plan time (every engine's part, from budget_split.json when engines run side by side). A large
    repository, or `--area`: the areas this scan covers are written (sizeplan.SCOPE_FILE), the queue keeps their questions
    in area order, the database hunt gets the passes their reading plan needs, and this engine's share follows the cost of
    those areas. `dry` (--plan): said, nothing written. Returns {plan, chosen, share} or None (the whole repository, as
    before). Raises NoSuchArea for an `--area` the plan does not have."""
    from . import hunt as hunt_mod, scanplan, sizeplan
    from .coverage import out_layout
    areas = sizeplan.areas_of(inv, root, config, out_layout(out_dir)[0])
    parts, doc = {engine: mine}, {}
    if pool is not None and getattr(pool, "names", None) and scanplan.path_of(pool):
        doc = scanplan._read(scanplan.path_of(pool))
        got = {e: d["size"] for e, d in (doc.get("demands") or {}).items() if isinstance(d, dict) and isinstance(d.get("size"), dict)}
        parts = got or parts
    plan = sizeplan.combine(parts, areas, scan_budget, config)
    done = set((sizeplan._load(out_layout(out_dir)[0] / sizeplan.FILE) or {}).get("done") or [])
    from . import ledger    # areas earlier scans of this repository read whole, unchanged since (ledger.py)
    done |= ledger.done_steps(out_dir, root, inv, areas)
    if done:        # a later scan of the same out dir: the steps done before are not paid again
        plan["budget"] = sizeplan.covers(plan, scan_budget, done)
    if area:
        if area == "wins":
            chosen = []
        else:
            a = sizeplan.find(areas, area)
            if a is None:
                raise NoSuchArea(f"no such area (a number from 1 to {len(areas)}, a path, or wins); `codecop scan --plan` lists them")
            chosen = [a["n"]]
        why = f"--area {area}"
    elif plan["size"] == "large":
        chosen, why = list(plan["budget"]["areas"]), "large repository: the areas the budget covers, busiest first"
    else:
        if not dry:
            sizeplan.clear_scope(out_dir)
        _say(console, f"  size plan: {plan['budget']['text']} · within [scan] whole_repo_usd ${plan['whole_repo_usd']:,.0f}")
        return None
    if len(parts) > 1 or not dry:       # --plan of one engine of several: its own part only, the whole plan is said at the end
        # `--area`: the step asked for, not what the budget would cover in step order
        for line in [x for x in sizeplan.lines(plan, "", 0)[:3] if not (area and " covers: " in x)]:
            _say(console, line)
    step = bool(area) and area != "wins"       # `--area N`: nothing outside the area (the rule of a step)
    # a whole scan (no --area): the areas after the chosen ones are asked with the money the chosen ones leave
    queue["items"] = sizeplan.keep_items(queue["items"], inv, areas, chosen, reading=bool(chosen), shared=not step,
                                         lead_ok=_lead_ok(out_dir) if step else None, after=not area)
    if not dry:     # what the reading plan, the queue and the review keep from here on
        sizeplan.write_scope(out_dir, areas, chosen, why, wins=not area or area == "wins", after=not area)
    try:        # the database hunt reads the chosen areas' handlers: as many passes as their reading plan needs
        st = sizeplan.hunt_settings(out_dir, hunt_mod.settings_of(config), agent_cfg)
        if any(it["kind"] == "hunt" for it in queue["items"]):
            queue["items"] = [it for it in queue["items"] if it["kind"] != "hunt"] + hunt_mod.queue_items(out_dir, st, top_up=top_up)
        if step and any(it["kind"] == "hunt" for it in queue["items"]) and not any(it["kind"] == "prove" for it in queue["items"]) \
                and st.get("prove") and int(st.get("max_prove_leads") or 0):
            # stage 2 of the step: the proofs of the leads its reading will raise, planned and kept as a fresh hunt's are
            # (the stored hunt's own leads are other areas'); prover.keep_after_hunt keeps what the real leads need
            from . import budget as budget_mod, prover  # noqa: F401 -- prover: its queue kind
            n = min(int(st["prove_plan_leads"]), int(st["max_prove_leads"]))
            queue["items"] += [budget_mod.item("prove", f"lead-{i}", label="proof of a lead this step's reading rates worth doing",
                                               path=True, score=budget_mod.lead_score(i), why="a replica of the lead, measured and reviewed")
                               for i in range(1, n + 1)]
    except ValueError:
        pass
    if dry:     # --plan: what the budget would cover, said; nothing written
        _say(console, f"  this engine would ask: {'the measured gains only' if not chosen else 'area ' + ', '.join(str(n) for n in chosen)}"
                      " (the size plan after the engines' plans is the scan's)")
        return {"plan": plan, "chosen": chosen, "share": None, "wins": not step}
    share = None
    if split_part is not None and doc and scan_budget is not None:
        sp = doc.get("split") or {}
        cost = {e: sum(sizeplan.mid({"est_low_usd": r["est"][0], "est_high_usd": r["est"][1]})
                       for k, r in ((p or {}).get("areas") or {}).items() if int(k) in set(chosen)) for e, p in parts.items()}
        total = sum(cost.values())
        first = sum(float((v or {}).get("review_first") or 0.0) for v in sp.values()) if sp else float(split_part.get("review_first") or 0.0)
        rest = max(float(scan_budget) - first, 0.0)
        share = round(float(split_part.get("review_first") or 0.0) + rest * (cost.get(engine, 0.0) / total if total else 1.0 / max(len(parts), 1)), 4)
    names = [f"{s['n']}: {s['label']}" for s in plan["steps"] if s["key"] != "wins" and s["n"] in set(chosen)]
    _say(console, f"  this scan: {'the measured gains only' if not chosen else 'area ' + '; area '.join(names)}"
                  + (f" (area {plan['budget']['partly']} in part: the budget ends inside it)" if not area and plan["budget"].get("partly") else ""))
    return {"plan": plan, "chosen": chosen, "share": share, "wins": not step}


def summary(root: Path, out_dir: Path, path: Path, config: dict, console, err) -> None:
    """After a scan (paid, free or --plan): the size plan, its steps and what is done, into <out>/size_plan.json and the
    terminal. Never fails a scan."""
    from . import changed, sizeplan
    if changed.scope_of(out_dir) is not None:
        return      # a pull request is scoped by its change: the whole repository's areas are not its plan
    try:
        plan = sizeplan.build(out_dir, root, config)
        if not plan:
            return
        sizeplan.write(out_dir, plan)
        console.rule("[bold]size plan[/bold]", align="left")
        for line in sizeplan.lines(plan, str(path), sizeplan.settings_of(config)["plan_areas_listed"]):
            _say(console, line)
        from . import scanparts
        on = scanparts.active()
        if on:      # `--parts`: the plan above is of these parts only (each part's own estimate: the plan's Parts lines)
            _say(console, f"  parts: {' and '.join(scanparts.LABEL[p].lower() for p in on)} only (--parts {','.join(on)})")
    except Exception as e:      # noqa: BLE001
        err.print(f"[yellow]  size plan could not be made ({type(e).__name__}: {e})[/yellow]", highlight=False)
