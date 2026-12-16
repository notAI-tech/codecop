"""`codecop history [PATH]`: what keeps going wrong in this repository, from its own fix history (history.py)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import history, learnings as L, statedir

console = Console()


def history_cmd(path: Path = typer.Argument(Path("."), help="Repository root."),
                out: Optional[Path] = typer.Option(None, "--out", help="Out dir (default: its out dir in CodeCop's state dir)."),
                build: bool = typer.Option(False, "--build", help="Read the new commits now and, when due, build the learnings with one "
                                           "read-only pass of your coding agent (repository reads only, capped at $2). A full "
                                           "`codecop scan` does the same."),
                agent: Optional[str] = typer.Option(None, "--agent", help="Coding agent for --build, as in codecop scan."),
                model: Optional[str] = typer.Option(None, "--model", help="Model for the history build."),
                again: bool = typer.Option(False, "--again", help="With --build: build now even when no refresh is due."),
                as_json: bool = typer.Option(False, "--json")) -> None:
    """Keeps going wrong here: recurring mistakes found in this repository's fix commits, each with its fixes, where it
    happens and, where it has that shape, a rule CodeCop checks ("every A must also be listed in B"). Nothing is written
    into the repository."""
    root = path.resolve()
    out_dir = out or statedir.default_out(root)
    def say(line):
        Console(stderr=as_json).print(line, markup=False, highlight=False, soft_wrap=True)
    if not history.enabled(root):
        say("Learnings from the fix history are switched off here ([learnings] history = false).")
        raise typer.Exit(0)
    if build:
        from .cli import _agent_cfg
        _agent_cfg(root)
        history.run(root, out_dir, allow_agent=True, provider=agent, model=model, force=again, log=say)
    store = L.Store(root, out_dir)
    if as_json:
        rows = [{**L.to_doc(e, 0), "missing": []} for e in store.entries() if history.is_history(e) and e["status"] != "retired"]
        by = {r["id"]: r for r in rows}
        for m in history.missing_of(root, store.entries()):
            by[m["learning"]]["missing"].append({k: m[k] for k in ("item", "file", "line")})
        console.print_json(json.dumps({"learnings": rows, "state": {k: v for k, v in history.load_state(root).items() if k != "pairs"}}))
        return
    say(history.listing(store, root))
