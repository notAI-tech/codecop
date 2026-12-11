"""The finders in a scan and `codecop finders` (finders/, finders/ask.py).

A scan lists the places (free, every scan, also with --no-agent) and, when paid, asks the questions of the places with no
stored answer, after the checklist pass. `codecop finders` lists the places and coverage; `--ask` asks within `--budget`.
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


def places(root: Path, out_dir: Path) -> list[dict]:
    """The finders' places of this commit (listed again: cheap, and the code may have changed)."""
    from . import finders
    return finders.run(root, out_dir)["places"]


def queue_items(root: Path, out_dir: Path, config: dict) -> list[dict]:
    from .finders import ask
    st = ask.settings_of(config)
    if not st["on"]:
        return []
    return ask.queue_items(out_dir, places(root, out_dir), st, file_area(root, out_dir, config))


def file_area(root: Path, out_dir: Path, config: dict) -> dict:
    """file -> the size plan's area n (sizeplan.areas_of), so each area's questions are its step's; {} without areas."""
    import json
    from . import sizeplan
    from .coverage import out_layout
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        areas = sizeplan.areas_of(inv, root, config, out_layout(out_dir)[0])
    except Exception:       # noqa: BLE001 -- no areas: one item for the whole repository
        return {}
    return {f: a["n"] for a in reversed(areas or []) for f in a.get("files") or []}


@livescan.passing("code", "finders", "Checking known risk places")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, chosen: dict, over: bool, no_agent: bool, agent: str, run=None) -> None:
    """After the checklist pass: list the places; asked only on a paid scan whose plan has the step (or money is free)."""
    from . import cli
    from .finders import ask
    try:
        st = ask.settings_of(cli.load_config(root))
    except ValueError as e:
        _say(f"finders: {e}")
        return
    if not st["on"]:
        return
    ps = places(root, out_dir)
    r = run or cli.RUN
    if no_agent or r is None:
        ask.record(out_dir, ps, ran=False)
        ask.write_leads(root, out_dir, ps)          # stored answers still give their leads
        return
    left = r.left("finder_ask") if hasattr(r, "left") else None
    if over and not chosen.get("finder_ask"):
        queued = any(it.get("kind") == "finder_ask" for it in (getattr(r, "plan", None) or {}).get("queue") or [])
        # left out by the plan's estimate: asked with what the earlier steps left free (budget.room_now), at least one call
        from .generalcli import room_outside_plan
        room = room_outside_plan("finder_ask", float(st["min_usd"]), "finders") if queued and ask.todo(out_dir, ps, st) else None
        if room is None:
            ask.record(out_dir, ps, ran=queued)     # in the queue, not chosen: the budget; else not part of this run
            ask.write_leads(root, out_dir, ps)
            _say("finders: questions not asked (" + ("the budget's plan has no room for them" if queued else "not part of this run's plan") + ")")
            return
        left = room
    if left is not None:
        st = {**st, "budget_usd": round(min(float(st["budget_usd"]), max(left, 0.0)), 2)}
    from . import agent as agent_mod
    inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent)
    console.rule("[bold]finders: one narrow question at each place a finder listed[/bold]", align="left")
    try:
        ask.ask(root, out_dir, r.wrap(inner, "finder_ask"), ps, st, log=_say)
    except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the scan goes on
        _say(f"finders: stopped ({type(e).__name__}: {e})")
    finally:
        if hasattr(r, "keep"):
            r.keep("finder_ask", 0.0)


def finders_cmd(
    path: Path = typer.Argument(Path("."), help="Repository."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    do_ask: bool = typer.Option(False, "--ask", help="Ask the question at each place with no stored answer (paid)."),
    budget: Optional[str] = typer.Option(None, "--budget", help="The most the questions may spend, in US dollars (an estimate)."),
    agent: str = typer.Option("", "--agent", help="The agent to ask. Default: as `codecop scan`."),
    only: Optional[str] = typer.Option(None, "--class", help="Only these classes (comma list)."),
    as_json: bool = typer.Option(False, "--json", help="Print the places and coverage as JSON."),
) -> None:
    """List the risky places of each known bug class (deterministic finders, free) and, with --ask, ask one narrow question
    per place; answers are stored per place and reused until the place's code changes."""
    from . import cli, finders
    from .finders import ask
    root, out_dir = cli._stage_dir(path, out)
    doc = finders.run(root, out_dir)
    st = ask.settings_of(cli.load_config(root))
    if only:
        st["classes"] = only
    if do_ask:
        with cli._paid_step(root, out_dir, budget) as run:
            if run.budget is not None:
                st["budget_usd"] = min(float(st["budget_usd"]), float(run.budget))
            from . import agent as agent_mod
            inner = cli.KIND_RUNNER(agent or cli.DEFAULT_AGENT) if cli.KIND_RUNNER else agent_mod.get_runner(agent or cli.DEFAULT_AGENT)
            ask.ask(root, out_dir, run.wrap(inner, "finder_ask"), doc["places"], st,
                    log=lambda t: console.print(t, markup=False, highlight=False))
            spent = run.spent
        console.print(f"Spent est. ${spent:.2f} (the run's ledger: {out_dir / 'agent_ledger.json'})", markup=False, highlight=False)
    cov = ask.summary(out_dir) or ask.coverage(out_dir, doc["places"])
    if as_json:
        console.print_json(json.dumps({"places": doc["places"], "coverage": cov, "leads": ask.leads(out_dir)}))
        return
    console.print(f"{doc['files']} files, {doc['lines']} lines, {len(doc['places'])} places in {doc['seconds']} s", markup=False, highlight=False)
    if ask.line(cov):
        console.print(ask.line(cov), markup=False, highlight=False)
    for c, v in sorted(cov["classes"].items()):
        console.print(f"  {c:20} listed {v['listed']:4}  asked {v['asked']:4}  raised {v['raised']:3}  "
                      f"({doc['per_kloc'].get(c, 0)} per 1,000 lines)", markup=False, highlight=False)
    for note in (doc.get("notes") or {}).values():
        console.print(f"  {note}", markup=False, highlight=False)
    for name, e in (doc.get("errors") or {}).items():
        err.print(f"finder {name} failed: {e}", markup=False, highlight=False)
    for ld in ask.leads(out_dir):
        console.print(f"  {ld['id']} [{ld['check']}] {ld['act_at']}: {ld['title'][:140]}", markup=False, highlight=False)
