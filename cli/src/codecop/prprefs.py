"""Agent PR routing. A preference never grants permission to publish a change."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from . import onboarding, statedir


def checkout(path: Path) -> Path:
    path = Path(path).resolve()
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), path)


def set_preference(repo: Path, value: bool | None, *, machine: bool = False):
    if value is not None and type(value) is not bool:
        raise ValueError("manage_prs requires a boolean")
    if not machine:
        onboarding.update(checkout(repo), manage_prs=value)
        return
    with onboarding.database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        if value is None:
            db.execute("DELETE FROM preferences WHERE name='manage_prs'")
        else:
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('manage_prs', ?)", (value,))


def _machine():
    if (statedir.base() / "codecop.db").exists():
        with onboarding.database() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preferences'").fetchone():
                row = db.execute("SELECT value FROM preferences WHERE name='manage_prs'").fetchone()
                if row:
                    return bool(row[0])
    return None


def effective(repo: Path):
    root = checkout(repo)
    info = onboarding.state(root)
    # The policy is a snapshot from authenticated setup / MCP startup. Keep it
    # outside the team identity used for learning and work sync.
    if info.get("managed_pr_team") and info["managed_pr_team"] == info.get("team"):
        from .onboard_sync import connected
        if connected(root):
            return True, "team"
    if isinstance(info.get("manage_prs"), bool):
        return info["manage_prs"], "checkout"
    value = _machine()
    return value, "machine" if value is not None else "unset"


def enabled(repo: Path) -> bool:
    return effective(repo)[0] is True


def guidance(repo: Path) -> str:
    value, source = effective(repo)
    if value is None:
        return ("PR routing unset. During setup ask once if CodeCop should manage agent-created GitHub PRs "
                "on this machine. Explain that repository readers can see local evidence uploaded to GitHub, "
                "including recordings. Save their choice with note {manage_prs: true or false}.")
    if not value:
        return f"Automatic PR routing off ({source})."
    return (f"Managed GitHub PRs on ({source}). When the developer requests a PR, always use create_pr "
            "or codecop pr create. Refresh the description with update_pr after pushing new commits. "
            "If publishing fails, report the problem instead of bypassing CodeCop.")


def register(app: typer.Typer):
    @app.command("preference")
    def preference(value: Optional[str] = typer.Argument(None, help="on, off or inherit"),
                   machine: bool = typer.Option(False, "--global", help="Change the default across checkouts.")):
        """Show or change routing of agent-created GitHub pull requests."""
        root = checkout(Path.cwd())
        choices = {"on": True, "off": False, "inherit": None}
        if value is not None:
            if value not in choices:
                raise typer.BadParameter("Choose on, off or inherit.")
            set_preference(root, choices[value], machine=machine)
        current, source = effective(root)
        labels = {v: k for k, v in choices.items()}
        typer.echo(f"Machine default: {labels[_machine()]}. Effective here: {labels[current]} ({source}).")
