"""`codecop checks`: what the last scan could not settle, and the answers to it (checks.py; docs/learnings.md, Checks).

    codecop checks [--files a.py --files src/]      the open checks of the out dir, as the messages an agent reads
    codecop checks --project NAME [--files ...]     the same from the console (the project's checks on the server)
    codecop checks answer ID --size 20k --evidence path:line
    codecop checks answer ID --yes|--no --evidence path:line
    codecop checks answer ID --intended --reason "..."      (or --not-a-problem --reason, --not-intended, --commit SHA)
"""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console

from . import checks as C

checks_app = typer.Typer(add_completion=False, invoke_without_command=True,
                         help="Things a scan could not settle, to confirm in the code: a size nobody stated, a yes or no, "
                              "something that looks unintended. An answer is checked by the next scan.")
console = Console()
err = Console(stderr=True)

PATH_OPT = typer.Option(Path("."), "--path", "-C", help="The repository (default: here).")
OUT_OPT = typer.Option(None, "--out", help="The out dir of its scans. Default: its out dir in CodeCop's state dir, outside the repository")
PROJECT_OPT = typer.Option(None, "--project", help="Use the console's checks of this project instead of the out dir.")


def _say(text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _remote(server: Optional[str], org: Optional[str], project: str, method: str, path: str = "", body=None, query: str = ""):
    from . import client as api
    from .heatcli import _client
    c, slug = _client(server, org)
    try:
        return c.project_call(method, project, "/checks" + path, body, org=slug, query=query)
    except api.ApiError as e:
        err.print(f"[red]{e}[/red]", highlight=False)
        raise typer.Exit(1)


@checks_app.callback()
def main(ctx: typer.Context,
         files: Optional[List[str]] = typer.Option(None, "--files", help="Only the checks on these paths (repeat it)."),
         every: bool = typer.Option(False, "--all", help="Also the answered ones."),
         limit: Optional[int] = typer.Option(None, "--limit"), as_json: bool = typer.Option(False, "--json"),
         project: Optional[str] = PROJECT_OPT, org: Optional[str] = typer.Option(None, "--org"),
         server: Optional[str] = typer.Option(None, "--server"), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    if ctx.invoked_subcommand is not None:
        return
    if project:
        from urllib.parse import urlencode
        q = urlencode([("files", f) for f in files or []] + ([("limit", limit)] if limit else []) + ([("state", "all")] if every else []))
        got = _remote(server, org, project, "GET", query=q) or {}
        if as_json:
            print(json.dumps(got, indent=1, default=str))
            return
        items = got.get("items") or []
        _say(f"{len(items)} check{'s' if len(items) != 1 else ''}" + (":\n\n" + "\n\n---\n\n".join(i.get("message") or "" for i in items) if items else "."))
        return
    out_dir = out or statedir.default_out(path.resolve())
    if as_json:
        answers = C.load_answers(out_dir)
        print(json.dumps([{**c, "state": C.state_of(c, answers)} for c in C.for_files(C.load(out_dir), files)], indent=1))
        return
    _say(C.listing(out_dir, files, "cli", limit, every))


@checks_app.command("answer")
def answer(ident: str = typer.Argument(..., metavar="ID", help="The check: R-004, N-001, or its key."),
           size: Optional[str] = typer.Option(None, "--size", help="A size in the unit the check asks: 20000, 20k, 16KB."),
           no_limit: bool = typer.Option(False, "--no-limit"),
           yes: Optional[bool] = typer.Option(None, "--yes/--no"),
           intended: Optional[bool] = typer.Option(None, "--intended/--not-intended"),
           not_a_problem: bool = typer.Option(False, "--not-a-problem"),
           reason: str = typer.Option("", "--reason"), evidence: str = typer.Option("", "--evidence", help="path:line that shows it."),
           commit: str = typer.Option("", "--commit", help="The commit that changed it."),
           project: Optional[str] = PROJECT_OPT, org: Optional[str] = typer.Option(None, "--org"),
           server: Optional[str] = typer.Option(None, "--server"), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """Answer one check. A line reference is checked against the code; a size is measured by the next scan; a reason is
    saved as a note."""
    given = {k: v for k, v in {"size": size, "no_limit": no_limit or None, "yes": yes, "intended": intended,
                               "not_a_problem": not_a_problem or None, "reason": reason, "evidence": evidence, "commit": commit}.items()
             if v not in (None, "")}
    if project:
        from urllib.parse import quote
        got = _remote(server, org, project, "POST", f"/{quote(ident, safe='')}/answer", given) or {}
        _say(got.get("said") or json.dumps(got, default=str))
        return
    from . import learnings as L
    root = path.resolve()
    try:
        _, text = C.answer(root, out or statedir.default_out(root), ident, by=L.user_label(root), person=True, **given)
    except ValueError as e:
        err.print(f"[red]{e}[/red]", highlight=False)
        raise typer.Exit(2)
    _say(text)


@checks_app.command("reopen")
def reopen(ident: str = typer.Argument(..., metavar="ID"), project: str = typer.Option(..., "--project"),
           why: str = typer.Option("", "--why"), org: Optional[str] = typer.Option(None, "--org"),
           server: Optional[str] = typer.Option(None, "--server")) -> None:
    """Open a settled or answered check on the server again; its thread stays."""
    from urllib.parse import quote
    got = _remote(server, org, project, "POST", f"/{quote(ident, safe='')}/reopen", {"why": why}) or {}
    _say(f"{got.get('id')}: {(got.get('state') or '').capitalize()}. {got.get('question') or ''}".strip())
