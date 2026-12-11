"""`codecop prove`: the lead prover (prover.py) on a scanned out dir with a hunt.

    codecop prove [PATH] --out DIR                 prove the leads no verifier measured (paid, under --budget), write the report
    codecop prove [PATH] --out DIR --lead H1,H4    only these leads
    codecop prove [PATH] --out DIR --show [H1]     list each lead's proof, or one lead's replica (no spend)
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


def _say(t: str) -> None:
    console.print(f"  {t}", markup=False, highlight=False)


def _step_proofs(out_dir: Path, st: dict) -> list[str]:
    """An `--area N` step: as many of its area's leads (prover.todo, kept to the area) as the money free now proves, one
    proof each at the middle of the prover's estimate; [] outside such a step or with less than one proof free."""
    from . import budget, cli, prover, sizeplan
    if cli.RUN is None or sizeplan.wins_in_scope(out_dir):
        return []
    room = budget.room_now(cli.RUN, "prove")
    lo, hi = cli.RUN.estimator.range("prove", 1)
    n = int(room // max((lo + hi) / 2, 0.01)) if room is not None else 0
    return [str(ld["id"]) for ld in prover.todo(out_dir, st)[:max(n, 0)]]


@livescan.passing("database", "prove", "Proving what was found")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str) -> None:
    """The scan's prover, after the kinds' stages: once per paid scan when `[hunt] prove`, through the run budget; never
    on a free pass. Stored proofs whose code did not change are reused (attached again to the rewritten transaction
    stage). The leads a hosted job was asked to prove (CODECOP_PROVE_LEADS) are proved whatever their rating."""
    from . import cli, hunt, prover, sharedkinds
    if not (out_dir / hunt.FILE).exists():
        return
    try:
        st = hunt.settings_of(cli.load_config(root))
    except ValueError as e:
        err.print(f"[yellow]prove: {e}[/yellow]")
        return
    if no_agent or cli.RUN is None or not st["on"] or not st["prove"] or (sharedkinds.active() and not sharedkinds.owner()):
        prover.attach(out_dir)          # stored proofs only, no spend
        return
    if over and not chosen.get("prove") and _step_proofs(out_dir, st):
        # `--area N` (sizeplan.py): proving what the step's reading raised is its second stage, before the review: the
        # leads the hunt raised after the plan was made, with the money free now (the review keeps its own)
        chosen = {**chosen, "prove": set(_step_proofs(out_dir, st))}
    if over and not chosen.get("prove"):
        console.print("  prove: not asked (the budget's plan has no room for one proof)", markup=False, highlight=False)
        prover.attach(out_dir)
        return
    if over:        # the proofs the plan chose, best first; their money was kept (budget.keep_first, prover.keep_after_hunt);
        st = {**st, "plan_cap": len(chosen["prove"])}       # more after both provers while the run has money (provemore.py)
    console.rule("[bold]prove: a replica of each lead, measured and reviewed[/bold]", align="left")
    try:
        from . import agent as agent_mod
        inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
        prover.run(root, out_dir, cli.RUN.wrap(inner, "prove"), st, kind_settings=(cli.load_config(root).get("kinds") or {}).get("transaction"),
                   also=prover.asked(out_dir, _say), log=_say)
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the leads stay as they were
        console.print(f"  prove: stopped ({type(e).__name__}: {e})", markup=False, highlight=False)
    finally:
        cli.RUN.keep("prove", 0.0)      # what the proofs did not spend goes back to the scan


def prove_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    agent: str = typer.Option("", "--agent", help="The agent to ask: claude, bedrock or codex. Default: as `codecop scan`."),
    budget: Optional[str] = typer.Option(None, "--budget", help="The most this may spend, in US dollars (an estimate at API rates)."),
    lead: Optional[str] = typer.Option(None, "--lead", help="Only these leads (comma list of hunt ids, e.g. H1,H4), whatever the "
                                       "hunt rated them ([hunt] prove_matters sets which ratings a scan proves)."),
    fresh: bool = typer.Option(False, "--fresh", help="Ask again, also for leads with a stored replica whose code did not change."),
    show: bool = typer.Option(False, "--show", help="Only list each lead's proof (with --lead: one lead's replica files)."),
    as_json: bool = typer.Option(False, "--json", help="Print the proofs (or one replica) as JSON."),
) -> None:
    """Prove the hunt's leads no verifier measured: an agent writes a replica of the code path, the sandbox measures it,
    the checks compare it with the inventory and a second agent reviews it. Proven only with all three."""
    from . import cli, hunt, prover
    root, out_dir = cli._stage_dir(path, out)
    only = [x.strip() for x in (lead or "").split(",") if x.strip()] or None
    if show:
        if only and len(only) == 1 and only[0].startswith(("G", "K", "F")):      # a general lead's run (generalprove.py)
            from . import generalprove
            console.print_json(json.dumps(generalprove.record_of(out_dir, only[0]) or {}, default=str))
            return
        if only and len(only) == 1:
            rec = prover.replica_of(out_dir, only[0])
            if as_json or not rec:
                console.print_json(json.dumps(rec or {}, default=str))
                return
            for k, v in prover.files_of(rec.get("answer") or {}).items():
                if v:
                    console.print(f"--- {k} ---\n{v}", markup=False, highlight=False, soft_wrap=True)
            console.print(json.dumps({k: rec.get(k) for k in ("verdict", "why", "spec", "gates", "review", "cost_usd")}, indent=1, default=str),
                          markup=False, highlight=False, soft_wrap=True)
            return
    else:
        if not (out_dir / hunt.FILE).exists():
            err.print(f"[red]No hunt in {out_dir}.[/red] Run `codecop hunt` (or a paid scan) first.")
            raise typer.Exit(2)
        try:
            st = hunt.settings_of(cli.load_config(root))
        except ValueError as e:
            err.print(f"[red]{e}[/red]")
            raise typer.Exit(2)
        with cli._paid_step(root, out_dir, budget) as run:
            from . import agent as agent_mod
            name = agent or cli.DEFAULT_AGENT
            inner = cli.KIND_RUNNER(name) if cli.KIND_RUNNER else agent_mod.get_runner(name)
            if not only or any(not x.startswith(("G", "K", "F")) for x in only):
                prover.run(root, out_dir, run.wrap(inner, "prove"), st, kind_settings=(cli.load_config(root).get("kinds") or {}).get("transaction"),
                           only=only, fresh=fresh, log=lambda t: console.print(t, markup=False, highlight=False))
            from .generalcli import prove_in_command        # the general leads (G1, ...): their function run, reviewed
            prove_in_command(root, out_dir, run, name, only, fresh)
            # stored reviews are applied; the seven-question review of a proven fix is `codecop review` (as `codecop hunt`)
            cli.report(path=path, out=out, kinds=None)
            spent = run.spent
        console.print(f"Spent est. ${spent:.2f} (the run's ledger: {out_dir / 'agent_ledger.json'})", markup=False, highlight=False)
    if as_json:
        console.print_json(json.dumps(prover.load(out_dir), default=str))
        return
    from . import generalprove
    for line in prover.lines(out_dir) + generalprove.lines(out_dir):
        console.print(line, markup=False, highlight=False, soft_wrap=True)


MCP_TOOLS = [{"name": "prove",
              "description": "The lead prover's results: for each hunt lead no verifier measured, whether a replica of the code path was "
                             "proven (sandbox measurement, checks against the inventory, and a separate review that found it faithful), not "
                             "reproduced, set aside or could not be built (or reused from an earlier run when nothing it depends on "
                             "changed); with `lead`, that lead's replica files, gates and review. A lead the hunt rated below "
                             "`[hunt] prove_matters` is not proved by a scan: prove it with `codecop prove --lead H5`.",
              "inputSchema": {"type": "object", "properties": {"lead": {"type": "string", "description": "One hunt lead id, e.g. H1."}},
                              "additionalProperties": False},
              "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}]


def mcp_call(stage_, args: dict) -> str:
    from . import generalprove, prover
    lead = str((args or {}).get("lead") or "")
    if lead.startswith(("G", "K", "F")):
        rec = generalprove.record_of(stage_.out, lead)
        if not rec:
            return f"No function run for lead {lead} in this out dir."
        files = generalprove.files_of(rec.get("answer") or {})
        return "\n".join([f"{lead}: {generalprove.VERDICT_WORDS.get(rec.get('verdict'), rec.get('verdict'))}: {rec.get('why')}",
                          json.dumps({k: rec.get(k) for k in ("built", "gates", "review")}, default=str)[:6000],
                          json.dumps(((rec.get("measured") or {}).get("rows") or [])[:20], default=str)[:6000]]
                         + [f"--- {k} ---\n{v[:6000]}" for k, v in files.items() if v])
    if lead:
        rec = prover.replica_of(stage_.out, lead)
        if not rec:
            return f"No replica for lead {lead} in this out dir."
        files = prover.files_of(rec.get("answer") or {})
        return "\n".join([f"{lead}: {prover.VERDICT_WORDS.get(rec.get('verdict'), rec.get('verdict'))}: {rec.get('why')}",
                          json.dumps({k: rec.get(k) for k in ("spec", "gates", "review")}, default=str)[:6000]]
                         + [f"--- {k} ---\n{v[:6000]}" for k, v in files.items() if v])
    return "\n".join(prover.lines(stage_.out) + generalprove.lines(stage_.out))
