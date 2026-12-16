"""The general hunt and its prover in a scan, `codecop hunt` and `codecop prove` (generalhunt.py, generalprove.py).

A scan runs the general pass right after the database hunt (its own call, its own lead slots and budget item) and the
general prover right after the replica prover; neither runs on a free pass. `codecop hunt` asks both passes (`--no-general`:
the database pass alone); `codecop prove` proves the general leads too (`--lead G2`: that one, whatever its rating).
"""

from __future__ import annotations

from pathlib import Path

from rich.console import Console
from . import livescan

console = Console()


def _say(t: str) -> None:
    console.print(f"  {t}", markup=False, highlight=False)


def _settings(root: Path) -> dict | None:
    from . import cli, generalhunt
    try:
        return generalhunt.settings_of(cli.load_config(root))
    except ValueError as e:
        console.print(f"  general hunt: {e}", markup=False, highlight=False)
        return None


def _runner(agent: str, step: str, run=None):
    from . import agent as agent_mod, cli
    inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
    return (run or cli.RUN).wrap(inner, step)


def hunt_stage(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str) -> None:
    """The scan's general pass, after the database hunt and before the kinds' rules (its blocking-call leads are tagged
    there). A stored pass of this commit is reused (its leads joined to hunt.json again)."""
    from . import cli, generalhunt, sharedkinds
    st = _settings(root)
    if st is None:
        return
    generalhunt.attach(out_dir)
    if no_agent or cli.RUN is None or not generalhunt.on(st) or (sharedkinds.active() and not sharedkinds.owner()):
        if not (sharedkinds.active() and not sharedkinds.owner()):
            from . import findcli       # a free pass still lists the finders' places (and stored answers give their leads)
            findcli.stage(root, out_dir, chosen, over, True, agent)
        return
    try:
        _hunt(root, out_dir, chosen, over, agent, st)
        checklist_stage(root, out_dir, chosen, over, agent)
        from . import findcli       # the finders' narrow questions (finders/ask.py), after the checklist
        findcli.stage(root, out_dir, chosen, over, no_agent, agent)
    finally:
        # the pass's kept money is spent or free now; its prover keeps what the leads it rated worth doing need (budget.keep_leads)
        from . import budget, generalprove
        cli.RUN.keep("hunt_general", 0.0)
        n = min(len(generalprove.todo(out_dir, st)), len(chosen.get("prove_general") or ())) if st.get("general_prove") else 0
        kept = budget.keep_leads(cli.RUN, "prove_general", n)
        if kept:
            _say(f"general prove: ${kept:,.2f} kept for the proofs of the general leads rated worth doing (est.)")
        _keep_tier(root, out_dir)


def late_passes(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str) -> None:
    """After the proofs: the general and checklist passes the plan left out and the money then free could not pay for
    are asked again with what the questions and proofs left (their own estimates were held while those ran). Their
    leads are not proved in this run; the likely tier reads them with the review's money."""
    from . import checklist, cli, generalhunt, sharedkinds
    if no_agent or cli.RUN is None or not over or (sharedkinds.active() and not sharedkinds.owner()):
        return
    st = _settings(root)
    if st is None or not generalhunt.on(st):
        return
    _review_keep_now(root, out_dir)
    if _again(root, out_dir, chosen, over, agent, st, "after the proofs"):
        _keep_tier(root, out_dir)


def _again(root: Path, out_dir: Path, chosen: dict, over: bool, agent: str, st: dict, when: str, ask: bool = True) -> bool:
    """The general and checklist passes the plan left out and that did not run for money, asked with what is free now.
    `ask` False: only whether one is left to ask. True when one answered (or, not asking, is left)."""
    from . import checklist, cli, generalhunt
    asked = False
    try:
        ck = checklist.settings_of(cli.load_config(root))
    except ValueError:
        ck = None

    def checklist_left() -> bool:
        return bool(ck and checklist.on(ck) and not checklist.answered(out_dir)
                    and (checklist.load(out_dir) or {}).get("source") == "skipped")
    if not generalhunt.answered(out_dir) and not chosen.get("hunt_general"):
        if not ask:
            return True
        _say(f"general hunt: asked again {when}, with what the run left")
        # the checklist waits for the same money: the general pass leaves it its smallest size when both fit
        _hunt(root, out_dir, chosen, over, agent, st, leave=float(ck["checklist_min_usd"]) if checklist_left() else 0.0)
        asked = generalhunt.answered(out_dir)
    if checklist_left():
        if not ask:
            return True
        _say(f"checklist: asked again {when}, with what the run left")
        checklist_stage(root, out_dir, chosen, over, agent)
        asked = asked or checklist.answered(out_dir)
    return asked


def last_passes(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str, kinds) -> bool:
    """After the review and the likely tier, the scan's last paid steps: nothing else will spend, so the leads left
    unproved for money (provemore, best first), then a general or checklist pass, then the finders' questions still left
    out for money are asked with all that is left, less the likely tier's two reviews of a few
    new leads (at least one call: a call is not started with less than min_call_usd). The plan's questions are done, so
    their estimates hold nothing back (Run.asks_done). Then, on any whole scan, more reading passes over the server files
    no pass read while the budget lasts (readmore.py), and the proofs of their leads. True when one answered: the report
    is written again and its likely tier reads the new leads with what is left."""
    from . import budget, cli, generalhunt, huntscope, likely, provemore, readmore, sharedkinds
    run = cli.RUN
    if no_agent or run is None or run.budget is None or (sharedkinds.active() and not sharedkinds.owner()):
        return False
    st = _settings(root)
    general = st is not None and generalhunt.on(st) and huntscope.runs(out_dir, kinds, "general")
    more = huntscope.runs(out_dir, kinds) and readmore.whole_scan(out_dir)
    # what is left set aside only for money, best first: the leads either prover would take (a lead found and not proved
    # is what a person can act on), then a reading pass left out, then the finders' questions
    proofs = over and huntscope.runs(out_dir, kinds) and provemore.left(root, out_dir)
    passes = over and general and _again(root, out_dir, chosen, over, agent, st, "", ask=False)
    finders = over and general and _finders_left(root, out_dir)
    if not (proofs or passes or finders or more):
        return False
    try:
        per = budget.learned_per_item(run.ledger, "review") or float(likely.settings_of(cli.load_config(root))["est_usd_per_review"])
    except (ValueError, KeyError):
        per = 0.0
    tier = round(max(2 * 3 * per, budget.call_floor(run, "review")), 2)
    budget.keep_review_split(run, tier, 0.0)       # the tier's own keep was given back when it read its leads
    run.asks_done = True
    asked = False
    try:
        if proofs:
            asked = bool(provemore.stage(root, out_dir, no_agent, agent, log=_say, after_review=True))
        if passes:
            asked = _again(root, out_dir, chosen, over, agent, st, "after the review") or asked
        if finders:
            from . import findcli
            from .finders import ask as finder_ask
            had = len(finder_ask.load(out_dir)["answers"])
            _say("finders: asked again after the review, with what the run left")
            findcli.stage(root, out_dir, chosen, over, no_agent, agent)
            asked = len(finder_ask.load(out_dir)["answers"]) > had or asked
        if more and readmore.stage(root, out_dir, agent, _say):
            # their leads: proved best first with what is left (the likely tier's reviews stay kept)
            provemore.stage(root, out_dir, no_agent, agent, log=_say, after_review=True)
            asked = True
        return asked
    finally:
        run.keep("review", 0.0)     # the likely tier of the report written again spends what is left
        run.review_reserve = 0.0


def _finders_left(root: Path, out_dir: Path) -> bool:
    """Places the finders listed whose question is in this run's queue and still unanswered."""
    from . import cli, findcli
    from .finders import ask
    if not any(it.get("kind") == "finder_ask" for it in (getattr(cli.RUN, "plan", None) or {}).get("queue") or []):
        return False
    try:
        st = ask.settings_of(cli.load_config(root))
    except ValueError:
        return False
    return bool(st["on"] and ask.todo(out_dir, findcli.places(root, out_dir), st))


def _review_keep_now(root: Path, out_dir: Path) -> None:
    """After the proofs, what the review will read is known: the measured items headed for a finding (their estimate,
    at least one call) and the likely tier's leads (two reviews each), plus the tier's reviews of the fewest leads a
    smaller pass asks for (smaller(): 3). The plan's reserve (at least two calls) is lowered to that, never raised here."""
    from . import cli, likely, provemore
    run = cli.RUN
    if run is None or run.budget is None or not run.review_reserve:
        return
    cfg = cli.load_config(root)
    try:
        per_review = float(likely.settings_of(cfg)["est_usd_per_review"])
    except (ValueError, KeyError):
        return
    need = provemore.review_share(run, cfg, provemore.to_review(out_dir)) + likely.money(out_dir, cfg, run.ledger) + 2 * 3 * per_review
    need = round(max(need, float(run.settings.get("min_call_usd") or 0.0)), 2)
    if need < run.review_reserve - 0.01:
        _say(f"review: ${need:,.2f} kept for it now (what it will read is known; the plan kept ${run.review_reserve:,.2f})")
        from .budget import keep_review_split
        keep_review_split(run, need, likely.money(out_dir, cfg, run.ledger))


def _keep_tier(root: Path, out_dir: Path) -> None:
    """Once the hunts answered, the likely tier's real leads are known: the part of the review's reserve the plan kept
    for them (a prior number of leads, Run.review_tier) becomes their two reviews each, at the repository's measured
    cost per review. Fewer leads than the prior give the rest back to the questions and proofs still to come; more, or
    more measured findings than the reserve covers (sceptic.reserve), keep more before the proofs' extras spend it."""
    from . import cli, likely, provemore, sceptic
    run = cli.RUN
    if run is None or run.budget is None:
        return
    config = cli.load_config(root)
    tier = likely.money(out_dir, config, run.ledger)
    planned = max(run.review_reserve - float(getattr(run, "review_tier", 0.0) or 0.0), 0.0)     # the measured findings' part
    want = sceptic.reserve(config, run.ledger, provemore.to_review(out_dir), float(run.settings["min_call_usd"]), run.budget, tier,
                           measured_usd=planned)
    if abs(want - run.review_reserve) <= 0.01 or not want:
        return
    was = run.review_reserve
    from .budget import keep_review_split
    keep_review_split(run, want, tier)      # the tier's part apart: the measured findings' review and extra proofs never spend it
    _say(f"review: ${want:,.2f} kept for it now, ${run.review_tier:,.2f} of it for the likely tier's two reviews of "
         f"{likely.expected(out_dir, config)} lead(s) (the likely tier's leads are known; it kept ${was:,.2f})")


def room_outside_plan(kind: str, min_usd: float, label: str) -> float | None:
    """A pass the plan did not choose (its estimate did not fit): what it may spend now, when that is at least `min_usd`
    (budget.room_now: what the earlier passes did not spend flows on to it); else None, said with how much was there.
    A pass that is not in the run's queue at all (a top-up that does not continue it) is not asked."""
    from . import budget, cli
    run = cli.RUN
    if run is None:
        return None
    if not any(it.get("kind") == kind for it in (run.plan or {}).get("queue") or []):
        _say(f"{label}: not part of this run's plan")
        return None
    room = budget.room_now(run, budget.STEP_OF.get(kind, kind))
    if room is None:
        return None
    if room < float(min_usd):
        _say(f"{label}: not asked: ${max(room, 0):,.2f} of the budget was free for it (the rest spent, or kept for the review, "
             f"the proofs and the questions under way), under its smallest pass ${float(min_usd):,.2f}; the coverage says so")
        return None
    _say(f"{label}: outside the plan's estimate, asked with the ${room:,.2f} the earlier steps left free")
    return room


@livescan.passing("code", "hunt", "Looking for problems")     # the scan page's pass (livescan.py)
def _hunt(root: Path, out_dir: Path, chosen: dict, over: bool, agent: str, st: dict, leave: float = 0.0) -> None:
    """`leave`: what a pass asked after this one needs at least; left to it when the room covers both smallest passes."""
    from . import generalhunt
    if generalhunt.answered(out_dir):
        _say("general hunt: the leads of this commit are stored; not asked again")
        return
    if over and not chosen.get("hunt_general"):
        room = room_outside_plan("hunt_general", float(st["general_min_usd"]), "general hunt")
        if room is None:
            return
        if leave and room - leave >= float(st["general_min_usd"]):
            room = round(room - leave, 2)
            _say(f"general hunt: ${leave:,.2f} of it left for the checklist pass after it")
        if room < float(st["general_budget_usd"]):
            from . import cli
            st = generalhunt.smaller(st, room, cli.RUN.estimator.per_item("hunt_general"))
            _say(f"general hunt: a smaller pass: ${st['general_budget_usd']:,.2f}, {st['general_tool_calls']} tool calls")
    console.rule("[bold]general hunt: an agent reads the code for logic, outside-API, error and cache leads[/bold]", align="left")
    try:
        generalhunt.ask(root, out_dir, _runner(agent, "hunt_general"), st, log=_say)
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the rest of the scan runs as it would
        _say(f"general hunt: the agent step stopped ({type(e).__name__}: {e})")


@livescan.passing("code", "checklist", "Going through the checklist")     # the scan page's pass (livescan.py)
def checklist_stage(root: Path, out_dir: Path, chosen: dict, over: bool, agent: str, run=None) -> None:
    """The checklist pass (checklist.py) after the general one: asked once per commit, within the plan."""
    from . import checklist, cli
    try:
        st = checklist.settings_of(cli.load_config(root))
    except ValueError as e:
        _say(f"checklist: {e}")
        return
    if not checklist.on(st):
        return
    if checklist.answered(out_dir):
        _say("checklist: the leads of this commit are stored; not asked again")
        return
    r = run or cli.RUN
    outside = over and not chosen.get("hunt_checklist")
    if outside and not any(it.get("kind") == "hunt_checklist" for it in (getattr(r, "plan", None) or {}).get("queue") or []):
        _say("checklist: not part of this run's plan")      # never in the queue (a top-up without it): not for money
        return
    left = r.left("hunt_checklist") if r is not None else None
    if left is not None:
        # what is left for it now, less the turn a call may pass its cap by: a smaller pass before none. Outside the plan's
        # estimate, the plan's chosen questions still under way keep theirs first (budget.room_now)
        from . import budget
        room = budget.room_now(r, "hunt_checklist") if outside else left - float(r.settings.get("turn_usd") or 0.0)
        if room < float(st["checklist_min_usd"]):
            _say(f"checklist: not asked: ${max(room, 0):,.2f} is left for it, under checklist_min_usd "
                 f"${float(st['checklist_min_usd']):,.2f}; the coverage says so")
            checklist.skipped(out_dir, "budget")
            return
        if room < float(st["checklist_budget_usd"]):
            st = checklist.smaller(st, room, r.estimator.per_item("hunt_checklist"))
            _say(f"checklist: a smaller pass: ${st['checklist_budget_usd']:,.2f}, {st['checklist_tool_calls']} tool calls")
    try:
        checklist.ask(root, out_dir, _runner(agent, "hunt_checklist", run), st, log=_say)
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the scan goes on
        _say(f"checklist: the agent step stopped ({type(e).__name__}: {e})")
    finally:
        if cli.RUN is not None:
            cli.RUN.keep("hunt_checklist", 0.0)


@livescan.passing("code", "prove", "Proving what was found")     # the scan page's pass (livescan.py)
def prove_stage(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str, *, fresh=False) -> None:
    """The scan's general prover, after the replica prover. Stored runs whose files did not change are reused; the leads a
    hosted job was asked to prove (CODECOP_PROVE_LEADS) are proved whatever their rating."""
    from . import cli, generalhunt, generalprove, prover, sharedkinds
    st = _settings(root)
    if st is None or not (out_dir / "hunt.json").exists():
        return
    if no_agent or cli.RUN is None or not generalhunt.on(st) or not st["general_prove"] or (sharedkinds.active() and not sharedkinds.owner()):
        generalprove.attach(out_dir)
        return
    if not generalprove.pick(out_dir, st, [x for x in prover.asked(out_dir) if x.startswith(("G", "K", "F"))] or None)[0]:
        _prove(root, out_dir, agent, st, fresh=fresh)        # nothing to prove (the why of each lead is kept): nothing asked, nothing spent
        return
    if over and not chosen.get("prove_general"):
        _say("general prove: not asked (the budget's plan has no room for one of its proofs)")
        generalprove.attach(out_dir)
        return
    if over:        # the proofs the plan chose, best first; their money was kept (budget.keep_first, keep_leads);
        st = {**st, "general_plan_cap": len(chosen["prove_general"])}  # more after both provers while the run has money (provemore.py)
    try:
        _prove(root, out_dir, agent, st, fresh=fresh)
    finally:
        cli.RUN.keep("prove_general", 0.0)      # what its proofs did not spend goes back to the scan


def _prove(root: Path, out_dir: Path, agent: str, st: dict, *, fresh=False) -> None:
    from . import generalprove, prover
    asked = [x for x in prover.asked(out_dir) if x.startswith(("G", "K", "F"))]
    picked, left = generalprove.pick(out_dir, st, asked or None)
    if not picked and not asked:
        doc = generalprove.load(out_dir)
        doc["left"] = {**(doc.get("left") or {}), **left}       # why each lead stays proposed, not measured
        generalprove.save(out_dir, doc)
        generalprove.attach(out_dir, doc)
        return
    from .exec import policy
    level = policy(root)["level"]
    console.rule("[bold]Reproduce failures and verify any proposed repairs[/bold]", align="left")
    if level == "snippets":
        _say("Isolated functions only. Use --exec-level functions to test real packages and browser interactions.")
    try:
        generalprove.run(root, out_dir, _runner(agent, "prove_general"), st, only=asked or None, fresh=fresh, log=_say)
        if asked:       # the on-demand leads, then the rated ones
            generalprove.run(root, out_dir, _runner(agent, "prove_general"), st, log=_say)
    except Exception as e:      # noqa: BLE001
        _say(f"general prove: stopped ({type(e).__name__}: {e})")
        generalprove.attach(out_dir)


def hunt_in_command(root: Path, out_dir: Path, run, agent: str, from_file: Path | None) -> None:
    """`codecop hunt`: the general pass after the database one (asked, or from a file when the file holds general leads)."""
    from . import generalhunt
    generalhunt.attach(out_dir)         # the stored general leads, after the database pass rewrote hunt.json (no spend)
    st = _settings(root)
    if st is None or not generalhunt.on(st):
        return
    if from_file is not None:
        import json
        raw = json.loads(Path(from_file).read_text())
        leads = raw.get("leads") if isinstance(raw, dict) else raw
        if any(isinstance(ld, dict) and ld.get("vertical") in generalhunt.GENERAL for ld in leads or []):
            doc = generalhunt.from_file(root, out_dir, from_file)
            console.print(f"general hunt: {len(doc['leads'])} lead(s) from {from_file}", markup=False, highlight=False)
        return
    try:
        generalhunt.ask(root, out_dir, _runner(agent, "hunt_general", run), st, log=lambda t: console.print(t, markup=False, highlight=False))
    except Exception as e:      # noqa: BLE001
        console.print(f"general hunt: the agent call stopped ({type(e).__name__}: {e})", markup=False, highlight=False)


def prove_in_command(root: Path, out_dir: Path, run, agent: str, only: list[str] | None, fresh: bool) -> None:
    """`codecop prove`: the general leads (all picked, or the asked G ids)."""
    from . import generalhunt, generalprove
    st = _settings(root)
    if st is None or not generalhunt.on(st) or not st["general_prove"]:
        return
    mine = [x for x in only or [] if x.startswith(("G", "K", "F"))]
    if only and not mine:
        generalprove.attach(out_dir)
        return
    generalprove.run(root, out_dir, _runner(agent, "prove_general", run), st, only=mine or None, fresh=fresh,
                     log=lambda t: console.print(t, markup=False, highlight=False))
