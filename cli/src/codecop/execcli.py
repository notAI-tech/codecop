"""`codecop exec`: the execution level and the exec container (exec.py, docs/kinds.md "Proof levels and the exec container").

  codecop exec level [replay|snippets|functions]   show the level in effect and why; with a value, save it in your own config
  codecop exec doctor                               the level, the container runtime, the image
  codecop exec selftest                             CodeCop's own probe snippets through the container (no repository code)
"""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import exec as X

exec_app = typer.Typer(add_completion=False, help="The execution level (replay, snippets, functions) and the exec container: the "
                                                  "only place a line of repository code runs.")
console = Console()


@exec_app.command("level")
def level(value: Optional[str] = typer.Argument(None, help="replay | snippets | functions: saved as exec_level in "
                                                           "~/.config/codecop/config.toml (your own config)."),
          path: Path = typer.Option(Path("."), "--path", "-C", help="The repository (its codecop.toml may lower the level)."),
          as_json: bool = typer.Option(False, "--json")) -> None:
    """The execution level in effect for a repository, and where it comes from. A codecop.toml inside the repository can
    lower it, never raise it; a fork pull request is always replay."""
    if value is not None:
        if value not in X.LEVELS:
            console.print(f"[red]level must be one of {', '.join(X.LEVELS)}[/red]")
            raise typer.Exit(2)
        from .client import load_settings, save_settings
        st = load_settings()
        st["exec_level"] = value
        save_settings(st)
    pol = X.policy(path.resolve())
    if as_json:
        console.print_json(json.dumps({"level": pol["level"], "by": pol["by"], "asked": pol["asked"], "levels": list(X.LEVELS)}))
        return
    console.print(f"exec level: [bold]{pol['level']}[/bold] ({pol['by']})" + (f"; asked {pol['asked']}" if pol["asked"] != pol["level"] else ""))


@exec_app.command("doctor")
def doctor(path: Path = typer.Option(Path("."), "--path", "-C")) -> None:
    """The level, the container runtime and the image the exec container uses."""
    for ok, name, detail in X.doctor(path.resolve()):
        console.print(f"{'[green]ok[/green]' if ok else '[red]no[/red]'}  {name}: {detail}", highlight=False)


@exec_app.command("selftest")
def selftest(path: Path = typer.Option(Path("."), "--path", "-C"),
             out: Optional[Path] = typer.Option(None, "--out", help="Where exec_audit.jsonl goes. Default: its out dir in CodeCop's state dir, outside the repository")) -> None:
    """Runs CodeCop's own probe snippets in the exec container: one ordinary, one that tries the network (must be refused)."""
    root = path.resolve()
    rows = X.selftest(root, out or statedir.default_out(root))
    for ok, name, detail in rows:
        console.print(f"{'[green]ok[/green]' if ok else '[red]no[/red]'}  {name}: {detail}", highlight=False)
    if not all(r[0] for r in rows):
        raise typer.Exit(1)


# --- MCP (mcpserver.py): read only. The level is raised by a person (console, flag, own config), never by an agent.
MCP_TOOL = {"name": "exec_level", "title": "Execution level",
            "description": "The execution level in effect for this repository (replay, snippets, functions), where it comes from, and "
                           "what the last scan ran in the exec container (runs by level and outcome code). Read only: a person sets "
                           "the level in the console, with `codecop scan --exec-level`, or `codecop exec level`.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}


def mcp_call(repo: Path | None, out: Path | None) -> tuple[str, dict]:
    pol = X.policy(repo)
    data: dict = {"level": pol["level"], "by": pol["by"], "levels": list(X.LEVELS)}
    for p in ((out / "kinds" / "executions.json") if out else None,):
        try:
            data["last_scan"] = json.loads(p.read_text()) if p else None
        except (OSError, ValueError):
            data["last_scan"] = None
    text = f"exec level {pol['level']} ({pol['by']})"
    if data.get("last_scan"):
        text += f"; last scan: {data['last_scan'].get('runs', 0)} runs " + ", ".join(f"{k} {v}" for k, v in (data["last_scan"].get("by_code") or {}).items())
    return text, data
