"""Console actions from the terminal, as thin clients of the management API (schemas/management-api.md):

    codecop findings show|status|pattern-status|group-status|dismiss-dir
    codecop jobs [list]|show|cancel|retry|approve|authorize|delete
    codecop budget [show]|set                      the agent budget policy (run, pull request, confirm above)
    codecop runs [list]|delete|leads|prove-lead|coverage
    codecop shares [list]|preview|create|replace|revoke
    codecop people [list]|invite|role|remove|invites|withdraw|leave
    codecop tokens [list]|mine|create|revoke|revoke-mine|grants|revoke-grant
    codecop db-connections [list]|show|add|change|remove|check
    codecop settings load|shared-databases|findings|patterns
    codecop repos list|add|disconnect|databases, codecop repos connections ..., codecop project delete

What spends money or cannot be undone prints what it will do (with the estimate) and asks, or takes --yes.
Secrets (a token, a database password) are read from a hidden prompt or the environment, never from the command line.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode

import typer
from rich.console import Console

from . import client as api
from .fixgroups import PROOF_WORDS
from .projectcli import _login, project_app, repos_app

console = Console()
err = Console(stderr=True)

ORG = typer.Option(None, "--org")
JSON = typer.Option(False, "--json")
YES = typer.Option(False, "--yes", "-y", help="Do it without asking.")

def job_words(job: dict) -> str:
    """The server's words for the job's state (`state_label`, the console's badge)."""
    return job.get("state_label") or job.get("state") or "Unknown"


def job_kind(job: dict) -> str:
    return job.get("kind_label") or job.get("kind") or ""


def _say(text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _call(method: str, path: str, body=None, org: Optional[str] = None, query: dict | None = None):
    """`path` under /api/v1/orgs/{org}, or under /api/v1 when it starts with /me/."""
    c, default_org = _login()
    q = urlencode({k: v for k, v in (query or {}).items() if v not in (None, "", False)})
    try:
        base = "/api/v1" if path.startswith("/me/") else f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}"
        return c.request(method, base + path + ("?" + q if q else ""), body)
    except api.ApiError as e:
        err.print(str(e), markup=False, highlight=False, style="red")
        if e.code == "insufficient_scope":
            err.print("Your role in the organisation does not allow this; it is checked on every call, so an admin (or the "
                      "role named above) can run it from their own `codecop login`, or do it in the console.", markup=False, highlight=False)
        raise typer.Exit(1)


LIST_KEYS = ("data", "items", "shares")


def _items(got) -> list:
    if isinstance(got, list):
        return got
    got = got or {}
    return next((got[k] for k in LIST_KEYS if isinstance(got.get(k), list)), [])


def _usd(value) -> str:
    return f"est. ${float(value):.2f}" if isinstance(value, (int, float)) else "no budget"


def _confirm(what: str, yes: bool) -> None:
    _say(what)
    if not yes and not typer.confirm("Go ahead?", default=False):
        raise typer.Exit(1)


def _out(data, as_json: bool, line=None) -> None:
    """--json: the API's answer as it is; else one line per item (`line`) or the answer compactly."""
    if as_json or line is None:
        print(json.dumps(data, indent=1, default=str))
        return
    rows = _items(data) if not isinstance(data, dict) or any(k in data for k in LIST_KEYS) else [data]
    _say("\n".join(line(r) for r in rows) if rows else "None.")


def _row(*parts) -> str:
    return "  ".join(str(p) for p in parts if p not in (None, ""))


def _patch_value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _pairs(values: list[str]) -> dict:
    out = {}
    for v in values:
        if "=" not in v:
            raise typer.BadParameter(f"{v}: write key=value (a JSON value; null clears it).")
        k, _, raw = v.partition("=")
        out[k.strip()] = _patch_value(raw)
    return out


# --- findings --------------------------------------------------------------------------------------------------------

findings_app = typer.Typer(help="Findings on the server: one finding, and its status (open, patched, dismissed); call "
                                "pattern and waste status.", no_args_is_help=True)


def _finding_line(f: dict) -> str:
    where = f"{f.get('file')}:{f.get('line')}" if f.get("file") else ""
    return _row(f"#{f.get('id')}", f"status: {f.get('status')}", PROOF_WORDS.get(f.get("proof_state") or "", ""), where,
                (f.get("title") or f.get("summary") or "")[:100])


@findings_app.command("show")
def finding_show(finding: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """One finding: its status, what was proved and where it is, and its evidence files (screenshots, probes)."""
    _out(_call("GET", f"/findings/{finding}", org=org), as_json, _finding_show_line)


def _finding_show_line(f: dict) -> str:
    """The finding's line, then one line per evidence file: its URL (or that it stayed local) and a probe's JSON."""
    out = [_finding_line(f)]
    for a in f.get("artifacts") or []:
        out.append(_row(f"  {a.get('kind')}", a.get("label"), a.get("url") or "kept on the machine that scanned", a.get("path")))
        if "probe" in a:
            text = a["probe"] if isinstance(a["probe"], str) else json.dumps(a["probe"], separators=(",", ":"))
            out.append("    " + text[:2000])
    return "\n".join(out)


@findings_app.command("status")
def finding_status(finding: int = typer.Argument(...), status: str = typer.Argument(..., help="open | patched | dismissed"),
                   reason: str = typer.Option("", "--reason", help="Why (kept with a dismissal)."),
                   org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Mark a finding patched, dismiss it, or reopen it."""
    if status not in ("open", "patched", "dismissed"):
        raise typer.BadParameter("open | patched | dismissed")
    _out(_call("POST", f"/findings/{finding}/status", {"status": status, **({"reason": reason} if reason else {})}, org),
         as_json, _finding_line)


def _waste_status(kind: str, fingerprint: str, status: str, reason: str, note: str, org, as_json: bool) -> None:
    if status not in ("open", "dismissed"):
        raise typer.BadParameter("open | dismissed")
    body = {"status": status, **({"reason": reason} if reason else {}), **({"note": note} if note else {})}
    got = _call("POST", f"/{kind}/{quote(fingerprint, safe='')}/status", body, org)
    _out(got, as_json, lambda r: _row(fingerprint, f"status: {r.get('status', status)}"))


@findings_app.command("pattern-status")
def pattern_status(fingerprint: str = typer.Argument(...), status: str = typer.Argument(..., help="open | dismissed"),
                   reason: str = typer.Option("", "--reason", help="already_batches | bounded_small | needs_fresh_data | "
                                                                   "trade_off_not_worth_it | wrong"),
                   note: str = typer.Option("", "--note"), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Dismiss a call pattern, or reopen it."""
    _waste_status("patterns", fingerprint, status, reason, note, org, as_json)


@findings_app.command("group-status")
def group_status(fingerprint: str = typer.Argument(...), status: str = typer.Argument(..., help="open | dismissed"),
                 reason: str = typer.Option("", "--reason"), note: str = typer.Option("", "--note"),
                 org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Dismiss a scan group (waste), or reopen it."""
    _waste_status("groups", fingerprint, status, reason, note, org, as_json)


@findings_app.command("dismiss-dir")
def dismiss_dir(directory: str = typer.Argument(...), project: str = typer.Option(..., "--project"),
                reason: str = typer.Option(..., "--reason", help="handled_elsewhere | bounded_small | must_be_exact | "
                                                                 "trade_off_not_worth_it | wrong"),
                rule: str = typer.Option("", "--rule"), note: str = typer.Option("", "--note"),
                org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Dismiss every held-back kind of waste in one directory of a project."""
    body = {"directory": directory, "reason": reason, **({"rule": rule} if rule else {}), **({"note": note} if note else {})}
    _out(_call("POST", f"/projects/{quote(project, safe='')}/waste/dismiss", body, org), as_json, None)


# --- jobs ------------------------------------------------------------------------------------------------------------

jobs_app = typer.Typer(help="Hosted jobs: list, cancel, run again, approve a held pull request from a fork, authorize a top-up, delete.",
                       invoke_without_command=True)


def _job_line(j: dict) -> str:
    where = (j.get("repo") or {}).get("full_name") or (j.get("project") or {}).get("name") or ""
    pr = f"PR #{j['pr']['number']}" if j.get("pr") else (j.get("ref") or "")
    money = (f"{_usd(j.get('spent_usd') or 0)} spent, budget {_usd(j.get('budget_usd'))}" if j.get("agent_mode") == "agent"
             else "free")
    return _row(j.get("id"), job_words(j), job_kind(j), where, pr, money,
                str(j.get("created_at") or "")[:16])


STATE_OPT = typer.Option(None, "--state", help="queued,held,running,succeeded,failed,cancelled,superseded")


def _jobs(state, repo, project, limit, org, as_json) -> None:
    got = _call("GET", "/jobs", org=org, query={"state": state, "repo": repo, "project": project, "limit": limit})
    if as_json:
        return _out(got, True)
    n = got.get("counts") or {}
    _say(f"Live: {n.get('queued', 0)} queued, {n.get('held', 0)} waiting, {n.get('running', 0)} running")
    _out(got, False, _job_line)


@jobs_app.callback()
def jobs_main(ctx: typer.Context, state: Optional[str] = STATE_OPT, repo: Optional[int] = typer.Option(None, "--repo"),
              project: Optional[str] = typer.Option(None, "--project"), limit: int = typer.Option(20, "--limit"),
              org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Newest first, with the console's state words."""
    if ctx.invoked_subcommand is None:
        _jobs(state, repo, project, limit, org, as_json)


@jobs_app.command("list")
def jobs_list(state: Optional[str] = STATE_OPT, repo: Optional[int] = typer.Option(None, "--repo"),
              project: Optional[str] = typer.Option(None, "--project"), limit: int = typer.Option(20, "--limit"),
              org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The same as `codecop jobs`."""
    _jobs(state, repo, project, limit, org, as_json)


def _job(job_id: str, org) -> dict:
    return _call("GET", f"/jobs/{quote(job_id)}", org=org) or {}


@jobs_app.command("show")
def job_show(job_id: str = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """One job with its phases."""
    j = _job(job_id, org)
    if as_json:
        return _out(j, True)
    _say(_job_line(j))
    for p in j.get("phases") or []:
        _say(f"  {p.get('name') or p.get('phase')}: {p.get('state') or ''}")


@jobs_app.command("cancel")
def job_cancel(job_id: str = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """A queued or waiting job ends now; a running one stops at its next heartbeat."""
    _out(_call("POST", f"/jobs/{quote(job_id)}/cancel", {}, org), as_json, _job_line)


@jobs_app.command("retry")
def job_retry(job_id: str = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Run a job again (a new job). Stored agent answers are reused, so they are not paid twice."""
    j = _job(job_id, org)
    if j.get("agent_mode") == "agent":
        _confirm(f"Runs {job_kind(j)} again with the agent: budget {_usd(j.get('budget_usd'))} "
                 "(stored answers are reused).", yes)
    _out(_call("POST", f"/jobs/{quote(job_id)}/retry", {}, org), as_json, _job_line)


@jobs_app.command("approve")
def job_approve(job_id: str = typer.Argument(...), free: bool = typer.Option(False, "--free", help="Run it without the agent."),
                yes: bool = YES, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Queue a pull request from a fork that waits for approval."""
    j = _job(job_id, org)
    if j.get("state_reason") != "needs_approval":
        _say(f"{job_id} is {job_words(j)}: only a job waiting for approval can be approved.")
        raise typer.Exit(1)
    if not free:
        what = f"PR #{j['pr']['number']}" if j.get("pr") else job_kind(j)
        _confirm(f"Queues {what} from a fork with the agent: budget {_usd(j.get('budget_usd'))}. "
                 "Its code runs in the sandbox.", yes)
    _out(_call("POST", f"/jobs/{quote(job_id)}/approve", {"agent_mode": "free" if free else "agent"}, org), as_json, _job_line)


@jobs_app.command("authorize")
def job_authorize(job_id: str = typer.Argument(...),
                  budget: Optional[float] = typer.Option(None, "--budget", help="Another amount in US dollars (an estimate). "
                                                         "Default: the top-up's own, the high end of its estimate."),
                  yes: bool = YES, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Authorize the money of a top-up (admin): a scan that money cut short offered a job that asks only what it left.
    Shows what it covers and the estimate first."""
    p = _call("GET", f"/jobs/{quote(job_id)}/authorize", org=org) or {}
    t = p.get("top_up") or {}
    amount = budget if budget is not None else p.get("budget_usd")
    if as_json and not yes:
        return _out(p, True)
    _say(f"Top-up of job {t.get('of') or '?'}: " + " · ".join(f"{int(x.get('count') or 0):,} {x.get('label') or x.get('part')}"
                                                             for x in t.get("parts") or []))
    _say(f"  est. {_usd(t.get('est_low_usd'))}–{_usd(t.get('est_high_usd'))} to cover it (at API rates); stored answers are reused")
    if not p.get("may_authorize"):
        _say("Only an admin (repos:admin) may authorize it.")
        raise typer.Exit(1)
    _confirm(f"Authorizes {_usd(amount)}.", yes)
    body = {"budget_usd": budget} if budget is not None else {}
    _out(_call("POST", f"/jobs/{quote(job_id)}/authorize", body, org), as_json, _job_line)


@jobs_app.command("delete")
def job_delete(job_id: str = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Delete a job that has ended, with its events, log and files. Its runs stay."""
    _confirm(f"Deletes job {job_id}. This cannot be undone.", yes)
    _call("DELETE", f"/jobs/{quote(job_id)}", org=org)
    _say("Deleted.")


# --- budget (agent policy) -------------------------------------------------------------------------------------------

budget_app = typer.Typer(help="The agent budget policy: run budget, pull-request budget and the figure above which a hosted "
                              "scan needs an admin. US dollars, estimated.", invoke_without_command=True)
POLICY_KEYS = {"run": "budget_usd", "pr": "pr_budget_usd", "confirm_above": "confirm_above_usd"}


def _policy_line(label: str, d: dict | None) -> str:
    def fig(k):
        v = (d or {}).get(k)
        v = v.get("value") if isinstance(v, dict) else v
        return "not set" if v is None else f"${float(v):g}"
    return f"{label:<16} run {fig('budget_usd')} · pull request {fig('pr_budget_usd')} · confirm above {fig('confirm_above_usd')}"


def _policy_lines(p: dict) -> None:
    """The organisation's resource (`policy`, `projects`) or one project's (`organisation`, `override`)."""
    _say(_policy_line("Organisation:", p.get("organisation") if "organisation" in p else p.get("policy")))
    if "override" in p and "projects" not in p:
        _say(_policy_line("This project:", p.get("override")))
    _say(_policy_line("In effect:", p.get("in_effect")) + " (estimates)")
    for proj in p.get("projects") or []:
        _say(_policy_line(f"  {(proj.get('project') or {}).get('name', '')}:", proj.get("in_effect")))
    if p.get("toml"):
        _say("codecop.toml:\n" + str(p["toml"]).rstrip())


@budget_app.callback()
def budget_show(ctx: typer.Context, project: Optional[str] = typer.Option(None, "--project"), org: Optional[str] = ORG,
                as_json: bool = JSON) -> None:
    """The policy, what is in effect per project and the codecop.toml lines that apply it."""
    if ctx.invoked_subcommand is not None:
        return
    got = _call("GET", (f"/projects/{quote(project, safe='')}" if project else "") + "/agent-policy", org=org)
    _out(got, True) if as_json else _policy_lines(got)


@budget_app.command("set")
def budget_set(run: Optional[str] = typer.Option(None, "--run", help="US dollars per scan; 'null' clears it."),
               pr: Optional[str] = typer.Option(None, "--pr", help="US dollars per pull request; 'null' clears it."),
               confirm_above: Optional[str] = typer.Option(None, "--confirm-above", help="A hosted scan budget above this needs an admin."),
               project: Optional[str] = typer.Option(None, "--project", help="Override for one project ('null' removes it)."),
               org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Change the organisation's policy, or one project's override."""
    body = {POLICY_KEYS[k]: (None if v.strip().lower() == "null" else float(v))
            for k, v in (("run", run), ("pr", pr), ("confirm_above", confirm_above)) if v is not None}
    if not body:
        raise typer.BadParameter("Pass --run, --pr or --confirm-above.")
    got = _call("PATCH", (f"/projects/{quote(project, safe='')}" if project else "") + "/agent-policy", body, org)
    _out(got, True) if as_json else _policy_lines(got)


# --- runs ------------------------------------------------------------------------------------------------------------

runs_app = typer.Typer(help="Runs on the server: list, delete, the hunt's leads, prove one lead on a hosted runner, coverage.",
                       invoke_without_command=True)


def _run_line(r: dict) -> str:
    proj = r.get("project")
    return _row(r.get("id"), proj.get("name") if isinstance(proj, dict) else proj, r.get("status") or r.get("state"),
                r.get("branch") or "", str(r.get("created_at") or "")[:16])


@runs_app.callback()
def runs_list(ctx: typer.Context, project: Optional[str] = typer.Option(None, "--project"), limit: int = typer.Option(20, "--limit"),
              org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Newest first."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/runs", org=org, query={"project": project, "limit": limit}), as_json, _run_line)


@runs_app.command("delete")
def run_delete(run_id: str = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Delete a run with what it found. This cannot be undone."""
    _confirm(f"Deletes run {run_id} and what it found. This cannot be undone.", yes)
    _call("DELETE", f"/runs/{quote(run_id)}", org=org)
    _say("Deleted.")


@runs_app.command("leads")
def run_leads(run_id: str = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The hunt's leads of a run, with their rating and proof."""
    got = _call("GET", f"/runs/{quote(run_id)}/hunt", org=org)
    _out(got, as_json, lambda l: _row(l.get("id"), l.get("state_label"), l.get("what"), l.get("where"),
                                      "can be proved" if l.get("provable") else "", (l.get("title") or "")[:100]))


@runs_app.command("prove-lead")
def prove_lead(run_id: str = typer.Argument(...), lead: str = typer.Argument(..., help="The lead's id, such as H5."),
               budget: float = typer.Option(..., "--budget", help="US dollars for the hosted scan, estimated."),
               yes: bool = YES, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Queue a hosted agent scan of the run's branch that also proves one lead (codecop prove runs it here instead)."""
    _confirm(f"Queues a hosted agent scan to prove {lead}: budget {_usd(budget)}. Stored proofs whose code did not change are reused.", yes)
    _out(_call("POST", f"/runs/{quote(run_id)}/hunt/prove", {"lead": lead, "budget_usd": budget}, org), as_json, None)


@runs_app.command("coverage")
def run_coverage(project: Optional[str] = typer.Option(None, "--project"), entries: bool = typer.Option(False, "--entries", help="Also each entry point."),
                 org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """What the newest scan of each project looked at (the console's Coverage)."""
    _out(_call("GET", "/coverage", org=org, query={"project": project, "entries": "1" if entries else None}), as_json, None)


# --- shares ----------------------------------------------------------------------------------------------------------

shares_app = typer.Typer(help="Public links to a project's scan: anyone with the URL reads it without signing in.",
                         invoke_without_command=True)


def _share_line(s: dict) -> str:
    proj = s.get("project")
    return _row(f"#{s.get('id')}", proj.get("name") if isinstance(proj, dict) else proj, s.get("run_id") or "newest scan",
                f"expires {str(s.get('expires_at'))[:10]}" if s.get("expires_at") else "no expiry", s.get("url") or "")


@shares_app.callback()
def shares_list(ctx: typer.Context, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The live links (the URL is shown only when made)."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/shares", org=org), as_json, _share_line)


@shares_app.command("preview")
def share_preview(project: str = typer.Argument(...), run_id: Optional[str] = typer.Option(None, "--run"),
                  org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """What a link would show now: statements, files, tables, findings with production counts."""
    _out(_call("GET", "/shares/preview", org=org, query={"project": project, "run_id": run_id}), as_json, None)


@shares_app.command("create")
def share_create(project: str = typer.Argument(...), run_id: Optional[str] = typer.Option(None, "--run", help="One scan; default the newest."),
                 days: Optional[int] = typer.Option(None, "--expires-in-days"), yes: bool = YES,
                 org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Make a public link. Prints what it exposes and asks first."""
    seen = _call("GET", "/shares/preview", org=org, query={"project": project, "run_id": run_id})
    _confirm(f"Anyone with the link can read {project}'s {'scan ' + run_id if run_id else 'newest scan'}: "
             + json.dumps(seen, default=str), yes)
    body = {"project": project, "confirm": project, "run_id": run_id, "expires_in_days": days}
    _out(_call("POST", "/shares", body, org), as_json, _share_line)


@shares_app.command("replace")
def share_replace(share_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """A new URL for the same link; the old one stops working."""
    _confirm(f"The URL of link #{share_id} stops working.", yes)
    _out(_call("POST", f"/shares/{share_id}/replace", {}, org), as_json, _share_line)


@shares_app.command("revoke")
def share_revoke(share_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """End a public link."""
    _confirm(f"Link #{share_id} stops working.", yes)
    _call("DELETE", f"/shares/{share_id}", org=org)
    _say("Revoked.")


# --- people ----------------------------------------------------------------------------------------------------------

people_app = typer.Typer(help="Members of the organisation, their roles and invitations.", invoke_without_command=True)
ROLES = ("viewer", "developer", "admin", "owner")


@people_app.callback()
def people_list(ctx: typer.Context, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Members with their role."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/members", org=org), as_json,
         lambda m: _row(m.get("user_id"), m.get("email"), m.get("role"), f"last login {str(m.get('last_login_at') or 'never')[:10]}"))


@people_app.command("invite")
def people_invite(email: str = typer.Argument(...), role: str = typer.Option("developer", "--role", help=" | ".join(ROLES)),
                  org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Add a member, or invite an address that has no account yet."""
    _out(_call("POST", "/members", {"email": email, "role": role}, org), as_json, None)


@people_app.command("role")
def people_role(user_id: int = typer.Argument(...), role: str = typer.Argument(..., help=" | ".join(ROLES)),
                org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Change a member's role."""
    _out(_call("PATCH", f"/members/{user_id}", {"role": role}, org), as_json,
         lambda m: _row(m.get("user_id"), m.get("email"), m.get("role")))


@people_app.command("remove")
def people_remove(user_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Remove a member; their CLI tokens for this organisation stop working."""
    _confirm(f"Removes member {user_id} from the organisation.", yes)
    _call("DELETE", f"/members/{user_id}", org=org)
    _say("Removed.")


@people_app.command("invites")
def people_invites(org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Pending invitations."""
    _out(_call("GET", "/invites", org=org), as_json, lambda i: _row(f"#{i.get('id')}", i.get("email"), i.get("role")))


@people_app.command("withdraw")
def people_withdraw(invite_id: int = typer.Argument(...), org: Optional[str] = ORG) -> None:
    """Withdraw an invitation."""
    _call("DELETE", f"/invites/{invite_id}", org=org)
    _say("Withdrawn.")


@people_app.command("leave")
def people_leave(yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Leave the organisation."""
    _confirm("You leave the organisation; your tokens for it stop working.", yes)
    _call("POST", "/leave", {}, org)
    _say("Left.")


# --- tokens ----------------------------------------------------------------------------------------------------------

tokens_app = typer.Typer(help="Organisation tokens (CI), your CLI tokens and the OAuth grants of your MCP clients.",
                         invoke_without_command=True)


def _token_line(t: dict) -> str:
    return _row(t.get("id"), t.get("name") or t.get("client_name") or t.get("client") or "", t.get("prefix") or "",
                ",".join(t.get("scopes") or [])[:80], f"last used {str(t.get('last_used_at') or 'never')[:10]}",
                f"expires {str(t.get('expires_at'))[:10]}" if t.get("expires_at") else "")


@tokens_app.callback()
def tokens_list(ctx: typer.Context, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The organisation's tokens."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/tokens", org=org), as_json, _token_line)


@tokens_app.command("create")
def token_create(name: str = typer.Argument(...), project: Optional[str] = typer.Option(None, "--project", help="Only this project."),
                 scopes: list[str] = typer.Option([], "--scope", help="Repeat it; default the server's CI scopes."),
                 days: Optional[int] = typer.Option(None, "--expires-in-days"), org: Optional[str] = ORG) -> None:
    """Create an organisation token. It is printed once, alone on stdout, to pipe into a secret store."""
    body = {"name": name, **({"project": project} if project else {}), **({"scopes": scopes} if scopes else {}),
            **({"expires_in_days": days} if days else {})}
    got = _call("POST", "/tokens", body, org) or {}
    err.print(f"Token {got.get('id')} '{name}' made; it is not shown again.", highlight=False, markup=False)
    print(got.get("token") or "")


@tokens_app.command("revoke")
def token_revoke(token_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Revoke an organisation token: what uses it stops working."""
    _confirm(f"Token {token_id} stops working.", yes)
    _call("DELETE", f"/tokens/{token_id}", org=org)
    _say("Revoked.")


@tokens_app.command("mine")
def tokens_mine(as_json: bool = JSON) -> None:
    """Your CLI tokens (each paired CLI)."""
    _out(_call("GET", "/me/tokens"), as_json, _token_line)


@tokens_app.command("revoke-mine")
def token_revoke_mine(token_id: int = typer.Argument(...), yes: bool = YES) -> None:
    """Revoke one of your CLI tokens."""
    _confirm(f"CLI token {token_id} stops working.", yes)
    _call("DELETE", f"/me/tokens/{token_id}")
    _say("Revoked.")


@tokens_app.command("grants")
def tokens_grants(as_json: bool = JSON) -> None:
    """The OAuth grants of your MCP clients (ChatGPT, Claude, ...)."""
    _out(_call("GET", "/me/oauth-grants"), as_json, _token_line)


@tokens_app.command("revoke-grant")
def token_revoke_grant(grant_id: int = typer.Argument(...), yes: bool = YES) -> None:
    """Revoke an OAuth grant: that client must sign in again."""
    _confirm(f"OAuth grant {grant_id} stops working.", yes)
    _call("DELETE", f"/me/oauth-grants/{grant_id}")
    _say("Revoked.")


# --- stored database connections -------------------------------------------------------------------------------------

dbconn_app = typer.Typer(help="Stored read-only database connections for hosted scans (kept encrypted; never shown again).",
                         invoke_without_command=True)


def _dbconn_line(d: dict) -> str:
    check = d.get("last_check") or {}
    return _row(d.get("id"), d.get("name"), d.get("engine"), "enabled" if d.get("enabled") else "not enabled",
                check.get("reason") or "", ",".join(d.get("tiers") or []),
                "repos: " + ",".join(r.get("full_name", "") for r in d.get("repos") or []) if d.get("repos") else "")


def _dbconn_body(name, engine, env_file, tls, ca_file, tiers, hours) -> dict:
    body: dict = {k: v for k, v in (("name", name), ("engine", engine), ("tls_mode", tls), ("workload_hours", hours)) if v}
    if env_file:
        body["env"] = Path(env_file).read_text()
    elif os.environ.get("CODECOP_DB_URL"):
        body["env"] = "DATABASE_URL=" + os.environ["CODECOP_DB_URL"]
    if ca_file:
        body["ca_pem"] = Path(ca_file).read_text()
    if tiers:
        body["tiers"] = tiers
    return body


@dbconn_app.callback()
def dbconn_list(ctx: typer.Context, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Names, engines and states (no host, user or database)."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/db-connections", org=org), as_json, _dbconn_line)


@dbconn_app.command("show")
def dbconn_show(connection_id: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """One connection with its last check."""
    _out(_call("GET", f"/db-connections/{connection_id}", org=org), as_json, _dbconn_line)


TIERS_OPT = typer.Option([], "--tier", help="catalog (always), workload, plans, sample (reads table data). Repeat it.")


@dbconn_app.command("add")
def dbconn_add(name: str = typer.Argument(...), engine: str = typer.Option(..., "--engine", help="postgres | clickhouse"),
               env_file: Optional[str] = typer.Option(None, "--env-file", help="An env file holding one connection; else CODECOP_DB_URL."),
               tls: Optional[str] = typer.Option(None, "--tls", help="verify | verify_ca | no_verify"),
               ca_file: Optional[str] = typer.Option(None, "--ca-file"), tiers: list[str] = TIERS_OPT,
               hours: Optional[int] = typer.Option(None, "--workload-hours"), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Store a connection. It stays disabled until a free check confirms the account cannot write."""
    body = _dbconn_body(name, engine, env_file, tls, ca_file, tiers, hours)
    if "env" not in body:
        raise typer.BadParameter("Pass --env-file or set CODECOP_DB_URL.")
    got = _call("POST", "/db-connections", body, org) or {}
    if as_json:
        return _out(got, True)
    _say(_dbconn_line(got) + (f"  check: {(got.get('check_job') or {}).get('id')} (free)" if got.get("check_job") else ""))


@dbconn_app.command("change")
def dbconn_change(connection_id: int = typer.Argument(...), name: Optional[str] = typer.Option(None, "--name"),
                  env_file: Optional[str] = typer.Option(None, "--env-file"), tls: Optional[str] = typer.Option(None, "--tls"),
                  ca_file: Optional[str] = typer.Option(None, "--ca-file"), tiers: list[str] = TIERS_OPT,
                  hours: Optional[int] = typer.Option(None, "--workload-hours"), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Change a connection. A new connection, engine or TLS choice disables it until checked again."""
    _out(_call("PATCH", f"/db-connections/{connection_id}", _dbconn_body(name, None, env_file, tls, ca_file, tiers, hours), org),
         as_json, _dbconn_line)


@dbconn_app.command("remove")
def dbconn_remove(connection_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Remove a stored connection."""
    _confirm(f"Removes stored connection {connection_id}; repositories using it scan without it.", yes)
    _call("DELETE", f"/db-connections/{connection_id}", org=org)
    _say("Removed.")


@dbconn_app.command("check")
def dbconn_check(connection_id: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Check a stored connection again (a free job)."""
    _out(_call("POST", f"/db-connections/{connection_id}/check", {}, org), as_json, None)


# --- settings that have no command elsewhere -------------------------------------------------------------------------

settings_app = typer.Typer(help="Organisation and project settings: load thresholds, shared databases, what Findings and "
                                "call patterns hold back. Hosted scan settings: `codecop repos settings`.", no_args_is_help=True)
SET_OPT = typer.Option([], "--set", help="key=value (a JSON value; null clears it). Repeat it.")


@settings_app.command("load")
def settings_load(values: list[str] = SET_OPT, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The load regression thresholds."""
    _out(_call("PATCH", "/load/settings", _pairs(values), org) if values else _call("GET", "/load/settings", org=org), True)


@settings_app.command("shared-databases")
def settings_shared(groups: Optional[str] = typer.Option(None, "--groups", help='JSON, such as [["proj-a","proj-b"]].'),
                    infer_min_tables: Optional[str] = typer.Option(None, "--infer-min-tables", help="A number, or null."),
                    org: Optional[str] = ORG) -> None:
    """Which projects share a database."""
    if groups is None and infer_min_tables is None:
        return _out(_call("GET", "/shared-databases", org=org), True)
    now = _call("GET", "/shared-databases", org=org) or {}
    body = {"groups": json.loads(groups) if groups is not None else now.get("groups") or [],
            **({"infer_min_tables": _patch_value(infer_min_tables)} if infer_min_tables is not None else {})}
    _out(_call("PUT", "/shared-databases", body, org), True)


def _project_settings(kind: str, project: str, values: list[str], org) -> None:
    if not values:
        p = _call("GET", f"/projects/{quote(project, safe='')}", org=org) or {}
        return _out(p.get(kind.replace("-", "_")) or {k: v for k, v in p.items() if "hold" in k or "settings" in k}, True)
    _out(_call("PATCH", f"/projects/{quote(project, safe='')}/{kind}", _pairs(values), org), True)


@settings_app.command("findings")
def settings_findings(project: str = typer.Argument(...), values: list[str] = SET_OPT, org: Optional[str] = ORG) -> None:
    """What a project's Findings hold back: hold_evidence_only, hold_join_agent (true, false or null)."""
    _project_settings("finding-settings", project, values, org)


@settings_app.command("patterns")
def settings_patterns(project: str = typer.Argument(...), values: list[str] = SET_OPT, org: Optional[str] = ORG) -> None:
    """What a project's call patterns hold back: hold_guessed (true, false, null), hold_kinds (a JSON list)."""
    _project_settings("pattern-settings", project, values, org)


# --- repositories, connections, project delete (added to `repos` and `project`) --------------------------------------

conn_app = typer.Typer(help="Repository connections (a GitHub App installation or a token).", invoke_without_command=True)
repos_app.add_typer(conn_app, name="connections")


def _conn_line(c: dict) -> str:
    watch = c.get("watch")
    return _row(c.get("id"), c.get("provider"), c.get("auth"), c.get("account_login") or "", c.get("status") or "",
                c.get("status_detail") or "", f"{c.get('repos')} repos" if c.get("repos") is not None else "",
                f"watch: {watch.get('mode')}" if isinstance(watch, dict) else "")


@conn_app.callback()
def conns_list(ctx: typer.Context, org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The organisation's repository connections."""
    if ctx.invoked_subcommand is not None:
        return
    _out(_call("GET", "/repo-connections", org=org), as_json, _conn_line)


@conn_app.command("add-token")
def conn_add(api_url: Optional[str] = typer.Option(None, "--api-url", help="GitHub Enterprise API URL."),
             org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Connect with a GitHub token, read from CODECOP_GITHUB_TOKEN or a hidden prompt."""
    token = os.environ.get("CODECOP_GITHUB_TOKEN") or typer.prompt("GitHub token", hide_input=True)
    body = {"provider": "github", "auth": "token", "token": token, **({"api_url": api_url} if api_url else {})}
    _out(_call("POST", "/repo-connections", body, org), as_json, _conn_line)


@conn_app.command("github-app")
def conn_app_start(org: Optional[str] = ORG) -> None:
    """Start a GitHub App installation: prints the URL to open."""
    got = _call("POST", "/repo-connections/github-app/start", {}, org) or {}
    _say(got.get("url") or got.get("install_url") or json.dumps(got, default=str))


@conn_app.command("repositories")
def conn_repos(connection_id: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Repositories a connection can see (their external ids are what `codecop repos add` takes)."""
    _out(_call("GET", f"/repo-connections/{connection_id}/repositories", org=org), as_json,
         lambda r: _row(r.get("external_id") or r.get("id"), r.get("full_name"), "connected" if r.get("connected") else ""))


@conn_app.command("check")
def conn_check(connection_id: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Check a connection."""
    _out(_call("POST", f"/repo-connections/{connection_id}/check", {}, org), as_json, _conn_line)


@conn_app.command("replace-token")
def conn_token(connection_id: int = typer.Argument(...), org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Replace a token connection's token (CODECOP_GITHUB_TOKEN or a hidden prompt)."""
    token = os.environ.get("CODECOP_GITHUB_TOKEN") or typer.prompt("GitHub token", hide_input=True)
    _out(_call("PATCH", f"/repo-connections/{connection_id}", {"token": token}, org), as_json, _conn_line)


@conn_app.command("remove")
def conn_remove(connection_id: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Remove a connection."""
    _confirm(f"Removes connection {connection_id}; its repositories stop scanning.", yes)
    _call("DELETE", f"/repo-connections/{connection_id}", org=org)
    _say("Removed.")


def _repo_line(r: dict) -> str:
    proj = r.get("project")
    return _row(r.get("id"), r.get("full_name"), proj.get("name") if isinstance(proj, dict) else proj or "",
                r.get("default_branch") or "", f"last scan {str(r.get('last_scan_at'))[:10]}" if r.get("last_scan_at") else "")


@repos_app.command("list")
def repos_list(unassigned: bool = typer.Option(False, "--unassigned", help="Only those not in a project."),
               org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Connected repositories."""
    _out(_call("GET", "/repos/unassigned" if unassigned else "/repos", org=org), as_json, _repo_line)


@repos_app.command("add")
def repos_add(connection_id: int = typer.Argument(...), external_id: str = typer.Argument(...),
              project: Optional[str] = typer.Option(None, "--project"), scan_now: bool = typer.Option(False, "--scan-now", help="Also queue a Full repo scan of the default branch. Without it, connecting starts no job."),
              org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """Connect a repository a connection can see."""
    body = {"connection_id": connection_id, "external_id": external_id, **({"project": project} if project else {}),
            **({"scan_now": True} if scan_now else {})}
    _out(_call("POST", "/repos", body, org), as_json, _repo_line)


@repos_app.command("disconnect")
def repos_disconnect(repo: int = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Disconnect a repository; its runs and findings stay."""
    _confirm(f"Disconnects repository {repo}.", yes)
    _call("DELETE", f"/repos/{repo}", org=org)
    _say("Disconnected.")


@repos_app.command("databases")
def repos_databases(repo: int = typer.Argument(...), ids: Optional[str] = typer.Option(None, "--set", help="Stored connection ids, comma separated; '' for none."),
                    org: Optional[str] = ORG, as_json: bool = JSON) -> None:
    """The stored database connections a repository's hosted scans use."""
    if ids is None:
        return _out(_call("GET", f"/repos/{repo}/db-connections", org=org), as_json, _dbconn_line)
    body = {"ids": [int(i) for i in ids.split(",") if i.strip()]}
    _out(_call("PUT", f"/repos/{repo}/db-connections", body, org), as_json, _dbconn_line)


@project_app.command("delete")
def project_delete(project: str = typer.Argument(...), yes: bool = YES, org: Optional[str] = ORG) -> None:
    """Delete a project with its runs and findings. This cannot be undone."""
    _confirm(f"Deletes project {project} with its runs and findings. This cannot be undone.", yes)
    _call("DELETE", f"/projects/{quote(project, safe='')}", org=org)
    _say("Deleted.")
