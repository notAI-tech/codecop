"""`codecop verify`: check a change for one finding on the hosted runner (the console's "Check my change").

The console queues a hosted scan of what the branch or pull request changes, for that finding, under the organisation's
mode and budget. The answer uses the product's words: Fixed, Faster here, slower elsewhere, Slower or wrong results,
Couldn't test. `codecop check` proves one read query locally.
"""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import quote

import typer


def verify_cmd(
    finding: int = typer.Argument(..., help="The finding's id in the console (the number in its link)."),
    ref: Optional[str] = typer.Option(None, "--ref", help="The branch with your change."),
    pr: Optional[int] = typer.Option(None, "--pr", help="A pull request number: its head is checked."),
    agent: bool = typer.Option(False, "--agent", help="Agent mode (spends money; needs --budget). Default: free."),
    budget: Optional[float] = typer.Option(None, "--budget", help="US dollars for agent mode (an estimate, at API rates)."),
    wait: float = typer.Option(0.0, "--wait", help="Seconds to wait for the answer (0: print the job and return)."),
    org: Optional[str] = typer.Option(None, "--org"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Check your change for one finding on the hosted runner. With no --ref and no --pr: the newest answer."""
    from . import client as api
    from .projectcli import _login, _print
    c, default_org = _login()
    base = f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/findings/{finding}/verify"
    try:
        if ref or pr:
            if agent and budget is None:
                raise typer.BadParameter("agent mode spends money: pass --budget")
            body = {"agent_mode": "agent" if agent else "free", **({"ref": ref} if ref else {}), **({"pr_number": pr} if pr else {}),
                    **({"budget_usd": budget} if agent else {})}
            out = c.request("POST", base, body).get("verify") or {}
        else:
            out = c.request("GET", base)
        deadline = time.monotonic() + max(0.0, wait)
        while out.get("state") == "pending" and time.monotonic() < deadline:
            time.sleep(5)
            out = c.request("GET", base)
    except api.ApiError as e:
        typer.echo(f"Not checked: {e}", err=True)
        raise typer.Exit(1)
    if as_json:
        _print(out, True)
        return
    if out.get("state") == "none":
        typer.echo("No check of this finding yet. Start one: codecop verify " + str(finding) + " --ref <the branch with your change>")
        return
    typer.echo(f"{out.get('label') or 'Queued'}" + (f": {out['why']}" if out.get("why") else ""))
    typer.echo(f"Job {out.get('job_id')} on {out.get('ref')}: {(out.get('links') or {}).get('console') or ''}")
