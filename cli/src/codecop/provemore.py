"""More proofs while the run has money: after both provers proved the leads the budget's plan kept money for (its
count was planned before the hunts answered), the other leads they would take are proved best first across both passes
(budget.lead_score: worth doing, confidence, then alternating by rank), a group at a time, each lead only while what is
left of the run's budget covers one more proof (the middle of its estimate) and its prover's own cap
([hunt] prove_budget_usd, general_prove_budget_usd) has room. A lead the money does not reach says so, with the numbers.
The review of the measured findings (sceptic.py) shares the run's money and the bump: its share (review_share, never
under the reserve the plan kept for it) is kept before each group, so the extra proofs never leave a shown finding
unreviewed.
Never on a free pass; a scan only (`codecop prove` proves every lead it picks within its own --budget)."""

from __future__ import annotations

from pathlib import Path
from . import livescan

STEPS = ("prove", "prove_general")


def _middle(run, step: str) -> float:
    lo, hi = run.estimator.range(step, 1)
    return round((lo + hi) / 2, 2)


def _spent(run, step: str) -> float:
    return sum(float(c.get("cost_usd") or 0) for c in list(run.calls) if c.get("step") == step)


def to_review(out_dir: Path, less: int = 0) -> int:
    """The findings measured so far that are headed for a shown state (the bench's statements and every kind's stage
    file): fixed, or blocked (showgate.py: the review reads both). `less`: those whose review is stored (a top-up,
    sceptic.stored_reviews), left out."""
    return max(_to_review(out_dir) - max(int(less or 0), 0), 0)


def _to_review(out_dir: Path) -> int:
    import json
    from .kinds import all_kinds, pipeline
    heading = ("fixed", "blocked")
    from . import sizeplan
    inside = sizeplan.problem_in_scope(out_dir)     # a scan limited to areas: only their problems are reviewed (sizeplan.py)
    wins = sizeplan.wins_in_scope(out_dir)          # `--area N`: the wins' reviews were their own step, not this one's
    try:
        n = sum(1 for label, o in (json.loads((out_dir / "bench.json").read_text()).get("outcomes") or {}).items()
                if isinstance(o, dict) and o.get("state") in heading and (o.get("state") == "fixed" and wins or inside(label)))
    except (OSError, ValueError, AttributeError):
        n = 0
    if not wins:        # the kinds' findings and the loops are not of one area's statements: the wins' step had them
        return n
    for k in all_kinds():
        n += sum(1 for f in (pipeline.load(out_dir, k.name) or {}).get("findings") or []
                 if isinstance(f, dict) and (f.get("outcome") or {}).get("state") in heading)
    from .loopgate import headed
    return n + headed(out_dir)


def review_share(run, cfg: dict | None, findings: int) -> float:
    """What the review of `findings` measured findings needs: its estimate per fix, never under one call (min_call_usd);
    0 when the review is off or there is nothing to review."""
    from . import sceptic
    est = sceptic.estimate(cfg, run.ledger) if findings else None
    return round(max(est[0] * findings, float(run.settings.get("min_call_usd") or 0.0)), 2) if est else 0.0


def review_need(run, cfg: dict | None, out_dir: Path, more: int = 0) -> float:
    """What the review will need, capped at what the plan can afford: every measured win (and `more` findings a proof may
    add) in full, the measured problems with no fix at most up to `[review] reserve_share` of the budget less the wins'
    part. Never the whole list at its estimate when that is larger than the budget (it left no money for any proof)."""
    from . import sceptic, scanplan
    m = scanplan.measured(out_dir)
    wins = review_share(run, cfg, len(m["wins"]) + more) if (m["wins"] or more) else 0.0
    probs = review_share(run, cfg, m["problems"]) if m["problems"] else 0.0
    try:
        cap = float(run.budget or 0.0) * min(float(sceptic.settings_of(cfg)["reserve_share"]), 1.0)
    except ValueError:
        cap = 0.0
    return round(wins + min(probs, max(cap - wins, 0.0)), 2)


def candidates(out_dir: Path, st: dict, gst: dict, tried: set) -> list[tuple[str, dict]]:
    """The leads either prover would take that have no verdict yet, best first across both passes."""
    from . import budget, generalprove, prover
    root, inv, commit = prover.where(out_dir)
    doc, gdoc = prover.load(out_dir), generalprove.load(out_dir)
    out = []
    if st.get("prove"):
        leads, _ = prover.pick(out_dir, st)
        leads = [ld for ld in leads if ld["id"] not in tried and not (prover.stored(doc, ld, commit, root, inv) or {}).get("verdict")]
        out += [(budget.lead_score(i, ld), "prove", ld) for i, ld in enumerate(leads)]
    if gst.get("general_prove") and gst.get("on") and gst.get("general"):
        leads, _ = generalprove.pick(out_dir, gst)
        leads = [ld for ld in leads if ld["id"] not in tried and not (gdoc["leads"].get(generalprove.key_of(ld)) or {}).get("verdict")]
        out += [(budget.lead_score(i, ld), "prove_general", ld) for i, ld in enumerate(leads)]
    return [(step, ld) for _, step, ld in sorted(out, key=lambda x: -x[0])]


def _left(out_dir: Path, step: str, why: dict[str, str]) -> None:
    from . import generalprove, prover
    mod = prover if step == "prove" else generalprove
    doc = mod.load(out_dir)
    doc["left"] = {**(doc.get("left") or {}), **why}
    mod.save(out_dir, doc)
    mod.attach(out_dir, doc)


def left(root: Path, out_dir: Path) -> bool:
    """Whether a lead either prover would take is still unproved (no verdict stored): what the last paid step of a scan
    spends what is left on (generalcli.last_passes)."""
    from . import cli, generalhunt, hunt, scanparts
    try:
        cfg = cli.load_config(root)
        st, gst = hunt.settings_of(cfg), generalhunt.settings_of(cfg)
    except ValueError:
        return False
    if not st["on"] or not (out_dir / hunt.FILE).exists():
        return False
    return any(scanparts.pass_on("hunt" if c[0] == "prove" else "general") for c in candidates(out_dir, st, gst, set()))


@livescan.passing("code", "prove_more", "Proving more of what was found")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, no_agent: bool, agent: str, log, after_review: bool = False) -> list[str]:
    """Prove more leads while the run has money (module docstring). Returns the ids proved here. `after_review`: the
    report's review already read what was measured, so only the findings these proofs add keep money for the next one."""
    from . import cli, generalhunt, hunt, sharedkinds
    run = cli.RUN
    if no_agent or run is None or run.budget is None or (sharedkinds.active() and not sharedkinds.owner()):
        return []
    from . import topup     # a top-up proves more only when the last scan left proofs for money
    if getattr(cli, "TOP_UP", False) and not topup.wants(out_dir, "proofs"):
        return []
    try:
        cfg = cli.load_config(root)
        st, gst = hunt.settings_of(cfg), generalhunt.settings_of(cfg)
    except ValueError:
        return []
    if not st["on"] or not (out_dir / hunt.FILE).exists():
        return []
    caps = {"prove": float(st["prove_budget_usd"] or 0), "prove_general": float(gst["general_prove_budget_usd"] or 0)}
    width = {"prove": max(int(st["prove_parallel"]), 1), "prove_general": max(int(gst["general_prove_parallel"]), 1)}
    tried: set = set()
    done: list[str] = []
    # kept for the review of the measured findings since the plan (cli: the plan); the likely tier's part is kept apart
    # (budget.TIER_KEEP): run.left() already leaves it out, so no proof here spends it
    floor = max(float(getattr(run, "review_reserve", 0.0) or 0.0) - float(getattr(run, "review_tier", 0.0) or 0.0), 0.0)

    def need_of(more: int = 0) -> float:
        if after_review:        # what was measured is reviewed (its verdicts are stored, not paid again)
            return review_share(run, cfg, more) if more else 0.0
        return review_need(run, cfg, out_dir, more)
    while True:
        from . import scanparts     # `--parts`: only the provers of the parts asked
        cands = [c for c in candidates(out_dir, st, gst, tried) if scanparts.pass_on("hunt" if c[0] == "prove" else "general")]
        if not cands:
            break
        run.keep("review", 0.0)
        free = run.left() or 0.0
        bump = run.bump_usd         # a lead rated worth doing may also use the bump past the budget (budget.BUMP)
        group: dict[str, list[str]] = {s: [] for s in STEPS}
        room = {s: (caps[s] - _spent(run, s)) if caps[s] else None for s in STEPS}
        need, why = 0.0, {s: {} for s in STEPS}
        share = max(need_of(), floor)
        for step, ld in cands:
            est = _middle(run, step)
            extra = bump if ld.get("matters") == "worth_doing" else 0.0
            more = max(need_of(len(group["prove"]) + len(group["prove_general"]) + 1), floor)
            if room[step] is not None and room[step] < max(est, 0.5):
                why[step][ld["id"]] = (f"what is left of [hunt] {'prove_budget_usd' if step == 'prove' else 'general_prove_budget_usd'} "
                                       f"(est. ${max(room[step], 0):.2f}) is less than one proof (est. ${est:.2f})")
            elif free - need - more + extra < est:
                why[step][ld["id"]] = (f"the run's budget had est. ${max(free - need - more + extra, 0):.2f} left"
                                       + (" with the bump" if extra else "") + (f" after the review's share (est. ${more:.2f})" if more else "")
                                       + f", less than one more proof (est. ${est:.2f}); a larger --budget proves it, "
                                       f"or codecop prove --lead {ld['id']}")
            elif len(group[step]) < width[step]:
                group[step].append(ld["id"])
                need += est
                share = more
                if room[step] is not None:
                    room[step] -= est
        if not any(group.values()):
            for step in STEPS:
                if why[step]:
                    _left(out_dir, step, why[step])
            break
        log(f"prove: more leads while the run has money (est. ${free:.2f} left" + (f", ${share:.2f} of it kept for the review"
                                                                                  if share else "") + f"): {', '.join(group['prove'] + group['prove_general'])}")
        run.keep("review", share)       # the proofs' calls see it as spent, the bump included: the review keeps its share
        for step in STEPS:
            if group[step]:
                tried |= set(group[step])
                _prove(root, out_dir, step, group[step], st, gst, agent, caps[step] - _spent(run, step) if caps[step] else 0.0, log)
                done += group[step]
    run.keep("review", floor)       # the plan's reserve stays kept for the review (top-ups after this spend only the rest)
    return done


def _prove(root: Path, out_dir: Path, step: str, ids: list[str], st: dict, gst: dict, agent: str, cap: float, log) -> None:
    from . import agent as agent_mod, cli, generalprove, prover
    run = cli.RUN
    inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
    run.keep(step, len(ids) * _middle(run, step))       # this group's money, held while it runs
    try:
        if step == "prove":
            prover.run(root, out_dir, run.wrap(inner, step), {**st, **({"prove_budget_usd": cap} if cap else {})},
                       kind_settings=(cli.load_config(root).get("kinds") or {}).get("transaction"), only=ids, log=log)
        else:
            generalprove.run(root, out_dir, run.wrap(inner, step), {**gst, **({"general_prove_budget_usd": cap} if cap else {})},
                             only=ids, log=log)
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the leads stay as they were
        log(f"prove: stopped ({type(e).__name__}: {e})")
    finally:
        run.keep(step, 0.0)
