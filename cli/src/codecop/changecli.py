"""The small, change-oriented front door. Specialist commands remain directly callable."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Optional

import typer

from . import changereview as changes
from .proofs.change import ChangeError


class MainMenu(typer.core.TyperGroup):
    def list_commands(self, ctx):
        names = super().list_commands(ctx)
        front = ["review", "pr", "context", "setup", "more"]
        return front + [name for name in names if name not in front]


def _show(result, as_json):
    typer.echo(json.dumps(result) if as_json else result["text"])


def _error(exc, as_json):
    if as_json:
        typer.echo(json.dumps({"error": str(exc)}))
    else:
        typer.echo(str(exc), err=True)
    raise typer.Exit(2)


def status(as_json):
    try:
        _show(changes.review(Path.cwd(), mode="status"), as_json)
    except (ChangeError, ValueError, OSError) as exc:
        _error(exc, as_json)


def context(paths: Optional[list[str]] = typer.Argument(None, help="Files or folders to work on."),
            goal: str = typer.Option("", help="What you want to change."),
            base: str = typer.Option("", help="Target branch to remember for this change."),
            as_json: bool = typer.Option(False, "--json")):
    """See relevant project notes and past mistakes."""
    try:
        _show(changes.context(Path.cwd(), goal=goal, paths=paths, base=base), as_json)
    except (ChangeError, ValueError, OSError) as exc:
        _error(exc, as_json)


def _watch(root, base, as_json):
    if not as_json:
        typer.echo("Watching local changes · inspection only · Ctrl+C to stop", err=True)
    last = pending = shown = None
    while True:
        ident, _ = changes.snapshot(root, base)
        if ident != last and (last is None or pending == ident):
            try:
                result = changes.review(root, base=base, mode="inspect")
            except changes.ChangedDuringReview:
                pending = None
                time.sleep(1)
                continue
            scope = result["scope"]
            signature = (scope["head"], scope["base_sha"], [
                (r["state"], r["path"], r["title"], r["detail"]) for r in result["checks"]])
            if not as_json and result["run_once"]:
                result["text"] = result["text"].partition("\nRun once in isolation")[0]
                result["text"] += "\nRun codecop review to run eligible checks."
            if as_json or signature != shown:
                _show(result, as_json)
                shown = signature
            last = result["review_id"]
        pending = ident
        time.sleep(1)


def review(base: str = typer.Option("", help="Target branch to remember for this change."),
           pr: Optional[int] = typer.Option(None, min=1, help="Review a GitHub PR checked out here."),
           watch: bool = typer.Option(False, "--watch", help="Inspect as files change. Never runs project code."),
           no_run: bool = typer.Option(False, "--no-run", help="Inspect without running project code."),
           run_once: Optional[list[str]] = typer.Option(None, "--run-once", help="Approve one isolated check from this review."),
           as_json: bool = typer.Option(False, "--json")):
    """Run eligible local checks and show results and gaps.

    Includes committed, staged, unstaged and new files. Ignored files stay out.
    """
    try:
        root = changes.checkout(Path.cwd())
        if watch:
            if pr or run_once:
                raise ValueError("Watch inspects local edits only. Omit --pr and --run-once.")
            _watch(root, base, as_json)
            return
        result = changes.review(root, base=base, pr=pr, mode="inspect" if no_run else "auto", run_once=run_once)
        _show(result, as_json)
    except KeyboardInterrupt:
        raise typer.Exit(130)
    except (ChangeError, ValueError, OSError) as exc:
        _error(exc, as_json)


_GROUPS = {
    "Project and agent setup": "init mcp skill login logout sync status work view arch learn history project doctor version ticket",
    "Checks and evidence": "prove check plan asks sandbox exec data checks ci verify verify-one push",
    "Repository scans": "scan discover observe advise scenarios groups patterns handoff rank profile bench report coverage show scan-review likely attribution hunt finders census apply db families heat",
    "Teams and administration": "repos connections findings jobs budget runs shares people tokens db-connections settings builds assist",
}


def more(ctx: typer.Context, search: str = typer.Argument("", help="Search command names and descriptions."),
         as_json: bool = typer.Option(False, "--json")):
    """Find scans, database tools, team settings and other commands."""
    commands = ctx.parent.command.commands
    groups = {}
    for label, names in _GROUPS.items():
        items = {}
        for name in names.split():
            if name not in commands:
                continue
            description = commands[name].get_short_help_str(limit=85)
            if search.lower() in f"{name} {description} {label}".lower():
                items[name] = description
        if items:
            groups[label] = items
    if as_json:
        typer.echo(json.dumps(groups))
        return
    typer.echo("Run commands directly, for example codecop scan --help or codecop db --help.")
    for label, items in groups.items():
        typer.echo("\n" + label)
        for name, description in items.items():
            typer.echo(f"  {name:<16} {description}")
    if not groups:
        typer.echo("No matches. Run codecop more to see all commands.")


def register(app, setup):
    for cmd in app.registered_commands:
        cmd.hidden = True
    for group in app.registered_groups:
        group.hidden = group.name != "pr"
    app.command()(review)
    app.command()(context)
    app.command("setup", help="Set up project memory and optional team sharing.")(setup)
    app.command()(more)
