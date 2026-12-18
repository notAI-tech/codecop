"""`codecop scan-review`: the review of the measured fixes (sceptic.py) on its own, on a finished scan's out dir.

    codecop scan-review [PATH] --out DIR             ask about every measured fix with no stored review, write the report again
    codecop scan-review [PATH] --fresh               ask about all of them again
    codecop scan-review [PATH] --fresh-only C-001,app/api    ... or about these findings or paths only

Nothing is measured again: the report is rebuilt from the stage files, and before a measured fix is called proven an
agent reads the code behind it. It spends under a run budget of its own (`--budget`, else `[agent] budget_usd`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer


def review_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    agent: str = typer.Option("", "--agent", help="The agent to ask: claude, bedrock or codex. Default: as `codecop scan`."),
    budget: Optional[str] = typer.Option(None, "--budget", help="The most this may spend, in US dollars (an estimate at API rates)."),
    fresh: bool = typer.Option(False, "--fresh", help="Ask again about every measured fix, also those with a stored review."),
    fresh_only: Optional[str] = typer.Option(None, "--fresh-only", help="Ask again about these findings or paths (comma list)."),
) -> None:
    """Review the measured fixes of the last scan: an agent reads the code behind each one before it is called proven."""
    from . import cli, verdicts
    root, out_dir = cli._stage_dir(path, out)
    with cli._paid_step(root, out_dir, budget):
        cli.REVIEWER = lambda: cli._runner(agent, "review")
        cli.REVIEW_FRESH = True if fresh else verdicts.parse_fresh(fresh_only)
        try:
            cli.report(path=path, out=out, kinds=None)
        finally:
            cli.REVIEWER, cli.REVIEW_FRESH = None, False


def likely_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    agent: str = typer.Option("", "--agent", help="The agent to ask: claude, bedrock or codex. Default: as `codecop scan`."),
    budget: Optional[str] = typer.Option(None, "--budget", help="Read the leads not read yet, spending at most this (US dollars, "
                                         "est. at API rates); without it nothing is asked."),
    as_json: bool = typer.Option(False, "--json", help="Print likely.json's items as JSON."),
    unmeasured: bool = typer.Option(False, "--unmeasured", help="Every likely issue no sandbox measured (rule flags, the agent's "
                                    "named causes, reviewed leads), each with why it was not measured: findings.json `not_measured`."),
) -> None:
    """List the likely issues: hunt leads no sandbox measured that two separate reviews call real and worth doing, apart
    from the findings. With --budget, the leads not read yet are read first (only the tier's reviews are asked) and the
    report is written again. `codecop prove --lead ID` proves one."""
    import json
    from rich.console import Console
    from . import cli, likely
    root, out_dir = cli._stage_dir(path, out)
    say = Console()
    if budget is not None:
        try:
            data = json.loads((out_dir / "findings.json").read_text())
        except (OSError, ValueError):
            Console(stderr=True).print(f"No findings.json in {out_dir}: run `codecop scan` first.")
            raise typer.Exit(2)
        with cli._paid_step(root, out_dir, budget) as run:
            likely.apply(data, root, out_dir, cli.load_config(root), cli._runner(agent, "review"),
                         log=lambda t: say.print(f"  {t}", markup=False, highlight=False))
            cli.report(path=path, out=out, kinds=None)      # the stored answers only: nothing else is asked
            say.print(f"Spent est. ${run.spent:.2f} (the run's ledger: {out_dir / 'agent_ledger.json'})", markup=False, highlight=False)
    if unmeasured:
        from . import notmeasured
        try:
            nm = json.loads((out_dir / "findings.json").read_text()).get("not_measured") or {}
        except (OSError, ValueError):
            nm = {}
        if as_json:
            say.print_json(json.dumps(nm))
            return
        for line in notmeasured.lines(nm) or ["No likely issues waiting for a measurement in this out dir."]:
            say.print(line, markup=False, highlight=False, soft_wrap=True)
        return
    doc = likely.load(out_dir)
    if as_json:
        say.print_json(json.dumps(doc or {}))
        return
    for line in likely.lines(doc):
        say.print(line, markup=False, highlight=False, soft_wrap=True)
