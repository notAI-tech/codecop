"""`codecop hunt`: an agent reads the code for leads (hunt.py); the leads a verifier can measure are measured, the
others listed as proposed, not measured.

    codecop hunt [PATH] --out DIR            ask (paid, under --budget), measure the transaction kind again, write the report
    codecop hunt [PATH] --out DIR --from F   the leads from a file instead of asking (no spend)
    codecop hunt [PATH] --out DIR --show     list the leads of the last hunt and what became of each (no spend)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from . import livescan

console = Console()
err = Console(stderr=True)


@livescan.passing("database", "hunt", "Looking for query problems")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str, model: Optional[str]) -> None:
    """The scan's hunt (before the kinds' rules): once per paid scan when `[hunt] on`, through the run budget; never on a
    free pass. A stored hunt of the same commit is reused; a failed or refused call leaves the rules as they are."""
    from . import cli, hunt, sharedkinds
    try:
        st = hunt.settings_of(cli.load_config(root))
    except ValueError as e:
        err.print(f"[yellow]hunt: {e}[/yellow]")
        return
    if no_agent or cli.RUN is None or not st["on"] or (sharedkinds.active() and not sharedkinds.owner()):
        return
    from . import censuscli, topup     # the independent list first: the entry points discovery missed join the reading plan
    if not (getattr(cli, "TOP_UP", False) and not topup.wants(out_dir, "hunts", "entry_points")):     # a top-up reads only for a reading part
        censuscli.stage(root, out_dir, agent, lambda t: console.print(f"  {t}", markup=False, highlight=False))
    try:
        _stage(root, out_dir, chosen, over, agent, st)
    finally:
        if cli.RUN is not None:
            # the hunt's kept money is spent or free now; the proofs keep what the leads it rated worth doing need
            from . import prover
            cli.RUN.keep("hunt", 0.0)
            kept = prover.keep_after_hunt(cli.RUN, out_dir, st, len(chosen.get("prove") or ()))
            if kept:
                console.print(f"  prove: ${kept:,.2f} kept for the proofs of the leads rated worth doing (est.)", markup=False, highlight=False)


def _stage(root: Path, out_dir: Path, chosen: dict, over: bool, agent: str, st: dict) -> None:
    from . import cli, hunt, sizeplan
    st = sizeplan.hunt_settings(out_dir, st, cli._agent_cfg(root))     # a scan limited to areas: the passes their plan needs
    rest = hunt.rest_passes(out_dir, st) if getattr(cli, "TOP_UP", False) else 0
    if rest and over and not chosen.get("hunt"):
        # the plan's estimate did not fit every continuation pass: as many as the money free now pays (one at least when
        # it covers a smaller pass), as a fresh hunt outside the plan is
        from .generalcli import room_outside_plan
        room = room_outside_plan("hunt", float(st["min_usd"]), "hunt")
        if room is None:
            rest = 0
        else:
            lo, hi = cli.RUN.estimator.per_item("hunt")[:2]
            rest = max(min(rest, int(room // max((lo + hi) / 2, 0.01))), 1)
            st = {**st, "budget_usd": round(min(float(st["budget_usd"]), room / rest), 2)}
            chosen = {**chosen, "hunt": {"hunt"}}
    if rest and (not over or chosen.get("hunt")):
        # a top-up: the stored hunt is kept and continued over the entry points no pass read (huntplan)
        console.rule("[bold]hunt: the entry points no hunt read (top-up)[/bold]", align="left")
        try:
            from . import agent as agent_mod
            inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
            hunt.ask(root, out_dir, cli.RUN.wrap(inner, "hunt"), st, log=lambda t: console.print(f"  {t}", markup=False, highlight=False),
                     rest=rest)
        except Exception as e:      # noqa: BLE001
            console.print(f"  hunt: the agent step stopped ({type(e).__name__}: {e})", markup=False, highlight=False)
        return
    if hunt.answered(out_dir, st):
        r = hunt.mark_reused(out_dir)
        console.print("  hunt: the leads of this commit are stored; not asked again" if not r else
                      f"  hunt: reused from run {r.get('run') or r.get('generated_at')} (commit {str(r.get('commit') or '')[:12]}): no file it "
                      "read changed; not asked again", markup=False, highlight=False)
        return
    if over and not chosen.get("hunt"):
        from .generalcli import room_outside_plan
        room = room_outside_plan("hunt", float(st["min_usd"]), "hunt")
        if room is None:
            return
        per = float(st["budget_usd"]) / max(int(st.get("passes") or 1), 1)
        if room < float(st["budget_usd"]) and int(st.get("passes") or 1) > 1 and room >= per:
            k = int(room // per)        # several passes planned (a pull request's change): as many whole passes as the room pays
            st = {**st, "passes": k, "budget_usd": round(per * k, 2)}
            console.print(f"  hunt: {k} of the planned passes, ${st['budget_usd']:,.2f}", markup=False, highlight=False)
        elif room < float(st["budget_usd"]):
            st = hunt.smaller(st, room, cli.RUN.estimator.per_item("hunt"))
            console.print(f"  hunt: a smaller pass: ${st['budget_usd']:,.2f}, {st['tool_calls']} tool calls", markup=False, highlight=False)
    console.rule("[bold]hunt: an agent reads the code for leads[/bold]", align="left")
    try:
        from . import agent as agent_mod
        inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
        hunt.ask(root, out_dir, cli.RUN.wrap(inner, "hunt"), st, log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the rules run as they would
        console.print(f"  hunt: the agent step stopped ({type(e).__name__}: {e})", markup=False, highlight=False)


def _path_scope(root: Path, out_dir: Path, entry: str, show: bool) -> bool:
    """hunt_scope.json for one path (`--path`); with `show` the profile is printed and nothing is written."""
    from . import huntscope, pathprofile
    if not (out_dir / "inventory.json").exists():
        err.print(f"[red]No inventory in {out_dir}.[/red] Run `codecop scan` (or `codecop discover`) first.")
        return False
    try:
        prof = pathprofile.Profiles(root, out_dir)
    except ValueError as e:
        err.print(f"[red]path: {e}[/red]")
        return False
    p = prof.one(entry)
    if p is None:
        near = [n for n in prof.names() if entry.lower() in n.lower()][:8]
        err.print(f"[red]No entry point named {entry!r} with a call graph.[/red]" + (" Close: " + "; ".join(near) if near else ""))
        return False
    s = pathprofile.scope(p)
    if show:
        console.print(pathprofile.text(p), markup=False, highlight=False, soft_wrap=True)
        return True
    (out_dir / huntscope.FILE).write_text(json.dumps(s, indent=1, ensure_ascii=False))
    console.print(huntscope.describe(s) + f"; {p['statements']} statement(s), {p['measured']} measured", markup=False, highlight=False)
    return True


def hunt_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    agent: str = typer.Option("", "--agent", help="The agent to ask: claude, bedrock or codex. Default: as `codecop scan`."),
    budget: Optional[str] = typer.Option(None, "--budget", help="The most this may spend, in US dollars (an estimate at API rates)."),
    tier: Optional[str] = typer.Option(None, "--tier", help="The model tier of the hunt (best, balanced, fast, opus, sonnet, haiku "
                                       "or a model id). Default: [hunt] tier."),
    from_file: Optional[Path] = typer.Option(None, "--from", help="Leads from this file (the hunt's JSON shape) instead of asking."),
    show: bool = typer.Option(False, "--show", help="Only list the leads of the last hunt and what became of each."),
    measure: bool = typer.Option(True, "--measure/--no-measure", help="Measure the leads a verifier can take (the transaction "
                                 "kind's stage again) and write the report."),
    as_json: bool = typer.Option(False, "--json", help="Print the leads with their outcomes as JSON."),
    general: bool = typer.Option(True, "--general/--no-general", help="Also the general pass (logic, outside APIs, swallowed errors, "
                                 "caches, blocking calls in async code; its own call and [hunt] general_* settings)."),
    only: Optional[str] = typer.Option(None, "--only", help="Ask only these passes (comma list of hunt, general, checklist, more); the "
                                       "other passes' stored leads are kept. more: reading passes over the server files no pass "
                                       "read, within --budget ([hunt] more_passes). Default: hunt, general, checklist when on."),
    entry: Optional[str] = typer.Option(None, "--path", help="Read one path: this entry point (as the inventory names it, e.g. "
                                        "\"GET /orders\") and every function on its hops, with its profile (pathprofile.py). One "
                                        "database pass, nothing measured. With --show: print the profile only (no spend)."),
) -> None:
    """Read the code for leads (one agent call), measure the ones an existing verifier can, list the rest as proposed, not
    measured. A lead is never a finding: only the verifier's measurement and the review decide."""
    from . import cli, hunt
    root, out_dir = cli._stage_dir(path, out)
    if entry is not None:
        if not _path_scope(root, out_dir, entry, show):
            raise typer.Exit(2)
        if show:
            return
        only, general, measure = "hunt", False, False
    if not show:
        if not (out_dir / "inventory.json").exists():
            err.print(f"[red]No inventory in {out_dir}.[/red] Run `codecop scan` (or `codecop discover`) first.")
            raise typer.Exit(2)
        try:
            st = hunt.settings_of(cli.load_config(root))
        except ValueError as e:
            err.print(f"[red]{e}[/red]")
            raise typer.Exit(2)
        if tier:
            st["tier"] = tier
        if entry is not None:       # one path: one pass, and no stored lead of another scope carried into it
            st = {**st, "passes": 1, "reuse": False}
        passes = {p.strip() for p in (only or "hunt,general,checklist").split(",") if p.strip()}
        if passes - {"hunt", "general", "checklist", "more"}:
            err.print("[red]--only takes hunt, general, checklist and more.[/red]")
            raise typer.Exit(2)
        with cli._paid_step(root, out_dir, budget) as run:
            if "hunt" in passes and from_file is not None:
                doc = hunt.from_file(root, out_dir, from_file, st)
                console.print(f"hunt: {len(doc['leads'])} lead(s) from {from_file}, {doc['dropped_uncited']} dropped (no cited line exists)",
                              markup=False, highlight=False)
            elif "hunt" in passes:
                from . import agent as agent_mod
                inner = cli.KIND_RUNNER(agent or cli.DEFAULT_AGENT) if cli.KIND_RUNNER else agent_mod.get_runner(agent or cli.DEFAULT_AGENT)
                try:
                    hunt.ask(root, out_dir, run.wrap(inner, "hunt"), st, log=lambda t: console.print(t, markup=False, highlight=False))
                except Exception as e:      # noqa: BLE001
                    err.print(f"[red]hunt: the agent call stopped ({type(e).__name__}: {e})[/red]")
                    raise typer.Exit(1)
            if general and "general" in passes:
                from .generalcli import hunt_in_command
                hunt_in_command(root, out_dir, run, agent or cli.DEFAULT_AGENT, from_file)
            if general and "checklist" in passes and from_file is None:
                from .generalcli import checklist_stage
                checklist_stage(root, out_dir, {}, False, agent or cli.DEFAULT_AGENT, run)
            if "more" in passes and from_file is None:
                from . import readmore
                readmore.stage(root, out_dir, agent or cli.DEFAULT_AGENT, lambda t: console.print(t, markup=False, highlight=False), run=run)
            if measure:
                cli._kind_stages(root, out_dir, ["transaction"], {}, False, True, False, agent or cli.DEFAULT_AGENT, None)
                from . import generalprove, prover
                prover.attach(out_dir)          # the stored proofs, on the transaction stage just rewritten (no spend)
                generalprove.attach(out_dir)
                # stored reviews are applied; nothing is reviewed here (a measured fix stays "measured, not reviewed"
                # until `codecop review`): the spend of this command is the hunt's alone
                cli.report(path=path, out=out, kinds=None)
            spent = run.spent
        if from_file is None:
            console.print(f"Spent est. ${spent:.2f} (the run's ledger: {out_dir / 'agent_ledger.json'})", markup=False, highlight=False)
    v = hunt.view(out_dir)
    if as_json:
        console.print_json(json.dumps(v or {}))
        return
    for line in hunt.lines(v):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
