"""`codecop ticket`: report a problem, suggest an idea or ask CodeCop a question, and read the answer.

    codecop ticket new --kind problem --title ... --body ...    [--run RUN] [--finding ID] [--project SLUG]
    codecop ticket list [--state open] [--mine]
    codecop ticket show ID
    codecop ticket reply ID --body ... | --close

Thin wrapper over the management API's /orgs/{org}/tickets routes (the console_ticket_* MCP tools do the same).
"""

from __future__ import annotations

import json
from typing import Optional
from urllib.parse import quote, urlencode

import typer
from rich.console import Console

ticket_app = typer.Typer(help="Tell CodeCop about a problem, an idea or a question, and read the answer.", no_args_is_help=True)
console = Console()


def _call(method: str, path: str, body=None, org: Optional[str] = None):
    from . import client as api
    url = api.server_url(None)
    token = api.load_token(url)
    if not token:
        console.print("Not logged in: run `codecop login`.")
        raise typer.Exit(2)
    c = api.Client(url, token)
    try:
        slug = c.org_slug(org or api.org_setting(api.load_settings()))
        return c.request(method, f"/api/v1/orgs/{quote(slug)}/tickets{path}", body)
    except api.ApiError as e:
        console.print(f"{e.code}: {e}", markup=False)
        raise typer.Exit(1)


def _line(t: dict) -> str:
    who = "CodeCop answered" if t.get("last_author") == "operator" else f"{t.get('messages_count', 0)} replies"
    return f"#{t['id']} [{t['state']}] {t['kind']}: {t['title']} · {who}"


def _show(t: dict, as_json: bool) -> None:
    if as_json:
        console.print_json(json.dumps(t, default=str))
        return
    console.print(_line(t), markup=False)
    console.print("\n" + t["body"], markup=False)
    for m in t.get("messages") or []:
        console.print(f"\n--- {'CodeCop' if m['author_kind'] == 'operator' else m['author_kind']}, {str(m['created_at'])[:16]}\n{m['body']}",
                      markup=False)
    console.print(f"\n{t['links']['console']}", markup=False)


@ticket_app.command("new")
def new(title: str = typer.Option(..., "--title"), body: str = typer.Option(..., "--body"),
        kind: str = typer.Option("problem", "--kind", help="problem, idea or question"),
        run: Optional[str] = typer.Option(None, "--run"), finding: Optional[int] = typer.Option(None, "--finding"),
        project: Optional[str] = typer.Option(None, "--project"), org: Optional[str] = typer.Option(None, "--org"),
        as_json: bool = typer.Option(False, "--json")):
    """Send a ticket. Never include secrets, connection strings or production rows."""
    req = {"kind": kind, "title": title, "body": body, "via": "cli", "run_id": run, "finding_id": finding, "project": project}
    _show(_call("POST", "", {k: v for k, v in req.items() if v not in (None, "")}, org), as_json)


@ticket_app.command("list")
def list_(state: Optional[str] = typer.Option(None, "--state"), kind: Optional[str] = typer.Option(None, "--kind"),
          mine: bool = typer.Option(False, "--mine"), org: Optional[str] = typer.Option(None, "--org"),
          as_json: bool = typer.Option(False, "--json")):
    """The organisation's tickets, newest activity first."""
    q = {k: v for k, v in (("state", state), ("kind", kind), ("mine", "1" if mine else None)) if v}
    res = _call("GET", ("?" + urlencode(q)) if q else "", None, org)
    if as_json:
        console.print_json(json.dumps(res, default=str))
        return
    for t in res.get("data") or []:
        console.print(_line(t), markup=False)


@ticket_app.command("show")
def show(ticket_id: int, org: Optional[str] = typer.Option(None, "--org"), as_json: bool = typer.Option(False, "--json")):
    """One ticket with its thread."""
    _show(_call("GET", f"/{ticket_id}", None, org), as_json)


@ticket_app.command("reply")
def reply(ticket_id: int, body: Optional[str] = typer.Option(None, "--body"), close: bool = typer.Option(False, "--close"),
          org: Optional[str] = typer.Option(None, "--org"), as_json: bool = typer.Option(False, "--json")):
    """Reply on a ticket, or close it."""
    if not body and not close:
        console.print("Pass --body or --close.")
        raise typer.Exit(2)
    t = _call("POST", f"/{ticket_id}/messages", {"body": body, "via": "cli"}, org) if body else None
    if close:
        t = _call("POST", f"/{ticket_id}/close", None, org)
    _show(t, as_json)
