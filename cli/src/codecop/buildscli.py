"""`codecop builds`: for operators, the support CodeCop's builder wrote for libraries it did not read yet.

    codecop builds list [--state review] [--json]
    codecop builds show ID [--json]

Thin wrapper over the management API's /operator/builds routes (anyone who is not an operator gets 404).
"""

from __future__ import annotations

import json
from typing import Optional
from urllib.parse import urlencode

import typer
from rich.console import Console

builds_app = typer.Typer(help="Operators: builds of support for libraries CodeCop did not read yet.", no_args_is_help=True)
console = Console()


def _call(path: str):
    from . import client as api
    url = api.server_url(None)
    token = api.load_token(url)
    if not token:
        console.print("Not logged in: run `codecop login`.")
        raise typer.Exit(2)
    try:
        return api.Client(url, token).request("GET", f"/api/v1/operator/builds{path}")
    except api.ApiError as e:
        console.print(f"{e.code}: {e}", markup=False)
        raise typer.Exit(1)


def _gates(b: dict) -> str:
    return " ".join(f"{k}:{'ok' if (v or {}).get('ok') else '-' if (v or {}).get('ok') is None else 'FAIL'}"
                    for k, v in (b.get("gates") or {}).items())


def _line(b: dict) -> str:
    pr = (b.get("pr") or {}).get("url") or ("dry run" if b.get("dry_run") else "no PR")
    return f"#{b['id']} [{b['state']}] {b['gap_key']} · ticket #{b.get('ticket_id') or '-'} · {pr} · {_gates(b)}"


@builds_app.command("list")
def list_cmd(state: Optional[str] = typer.Option(None, "--state", help="queued, running, pr_open, merged, deployed, review, failed"),
             as_json: bool = typer.Option(False, "--json")) -> None:
    data = _call("?" + urlencode({"state": state}) if state else "")["data"]
    if as_json:
        console.print_json(json.dumps(data, default=str))
        return
    for b in data:
        console.print(_line(b), markup=False)
    if not data:
        console.print("No builds.")


@builds_app.command("show")
def show(build_id: int = typer.Argument(...), as_json: bool = typer.Option(False, "--json")) -> None:
    b = _call(f"/{build_id}")
    if as_json:
        console.print_json(json.dumps(b, default=str))
        return
    r = b.get("report") or {}
    console.print(_line(b), markup=False)
    console.print(f"summary: {r.get('summary') or r.get('error') or '-'}", markup=False)
    bf, af = r.get("before") or {}, r.get("after") or {}
    console.print(f"on the scanned repository: sites {bf.get('sites', '?')} -> {af.get('sites', '?')}, tables defined "
                  f"{bf.get('tables_defined', '?')} -> {af.get('tables_defined', '?')}, gap sites {bf.get('gap_sites', '?')} -> "
                  f"{af.get('gap_sites', '?')}", markup=False)
    console.print(f"tests run: {', '.join((b.get('gates') or {}).get('tests', {}).get('ran') or []) or '-'}; files: "
                  f"{', '.join(r.get('files') or []) or '-'}; agent spend est. ${float(r.get('spent_usd') or r.get('agent_cost_usd') or 0):.2f}",
                  markup=False)
