"""`codecop connections ...`: which model provider hosted scans use, its stored credential, the model, what is left of
the trial, and "talk to us". `codecop repos scan`: start a hosted scan, with a model for that one scan.

A credential is typed at a hidden prompt or read from CODECOP_PROVIDER_KEY / AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY;
never from the command line, so it is not left in the shell history."""

from __future__ import annotations

import os
from typing import Optional
from urllib.parse import quote

import typer

from .projectcli import _login, _print, console, repos_app

connections_app = typer.Typer(help="Model providers for hosted scans: CodeCop's model, Anthropic, Amazon Bedrock, OpenAI.",
                              invoke_without_command=True)
PROVIDERS = ("codecop", "anthropic", "bedrock", "openai")


def _base(org: Optional[str]) -> tuple:
    c, default_org = _login()
    return c, f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}"


def _provider(value: str, own: bool = False) -> str:
    allowed = PROVIDERS[1:] if own else PROVIDERS
    if value not in allowed:
        raise typer.BadParameter(" | ".join(allowed))
    return value


def _show(view: dict) -> None:
    console.print(f"Hosted scans use: [bold]{view.get('provider')}[/bold] ({view.get('model_label')})", highlight=False)
    trial = view.get("trial") or {}
    if trial:
        once = "one time" if trial.get("kind") == "trial" else "this month"
        console.print(f"CodeCop's model: est. ${trial.get('remaining_usd', 0):.2f} left of ${trial.get('limit_usd', 0):g}, {once}",
                      highlight=False)
        if trial.get("used") and trial.get("kind") == "trial":
            console.print("It is used. Add your own key to keep going (`codecop connections set-key`), or `codecop connections talk`.")
    for p in view.get("providers") or []:
        if p.get("provider") == "codecop":
            continue
        bits = ["stored" if p.get("stored") else "not set"]
        bits += [f"…{p['hint']}"] if p.get("hint") else []
        bits += [p["region"]] if p.get("region") else []
        bits += ["in use"] if p.get("active") else []
        console.print(f"  {p.get('provider'):<10} {' · '.join(bits)}", highlight=False)
    allowance = view.get("database_allowance")
    if allowance:
        console.print(f"Databases: {allowance.get('per_engine')} per type, {allowance.get('max_tables')} tables each", highlight=False)


@connections_app.callback()
def show(ctx: typer.Context, org: Optional[str] = typer.Option(None, "--org"),
         as_json: bool = typer.Option(False, "--json")) -> None:
    """Show the provider in use, what is stored, the model and what is left on CodeCop's model."""
    if ctx.invoked_subcommand is not None:
        return
    c, base = _base(org)
    view = c.request("GET", base + "/connections")
    _print(view, True) if as_json else _show(view)


@connections_app.command("use")
def use(provider: str = typer.Argument(..., help="codecop | anthropic | bedrock | openai"),
        org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Choose the provider hosted scans use. Its credential must be stored first."""
    c, base = _base(org)
    c.request("PATCH", base + "/hosted-settings", {"agent.provider": _provider(provider)})
    _show(c.request("GET", base + "/connections"))


@connections_app.command("model")
def model(value: str = typer.Argument(..., help="best | balanced | fast, or a model id of the provider"),
          org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Choose the model for hosted scans on your own provider."""
    c, base = _base(org)
    c.request("PATCH", base + "/hosted-settings", {"agent.model": value})
    _show(c.request("GET", base + "/connections"))


@connections_app.command("set-key")
def set_key(provider: str = typer.Argument(..., help="anthropic | bedrock | openai"),
            region: Optional[str] = typer.Option(None, "--region", help="Bedrock: the AWS region, such as us-east-1."),
            keep: bool = typer.Option(False, "--keep-provider", help="Store it without switching hosted scans to it."),
            org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Store a provider's credential: checked with one free call, kept encrypted, never shown again."""
    provider = _provider(provider, own=True)
    if provider == "bedrock":
        body = {"access_key_id": os.environ.get("AWS_ACCESS_KEY_ID") or typer.prompt("AWS access key id"),
                "secret_access_key": os.environ.get("AWS_SECRET_ACCESS_KEY") or typer.prompt("AWS secret access key", hide_input=True),
                "region": region or os.environ.get("AWS_REGION") or typer.prompt("AWS region")}
    else:
        body = {"key": os.environ.get("CODECOP_PROVIDER_KEY") or typer.prompt(f"{provider} API key", hide_input=True)}
    if keep:
        body["use"] = False
    c, base = _base(org)
    _show(c.request("PUT", f"{base}/connections/{provider}", body))


@connections_app.command("remove-key")
def remove_key(provider: str = typer.Argument(...), org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Remove a provider's stored credential."""
    c, base = _base(org)
    c.request("DELETE", f"{base}/connections/{_provider(provider, own=True)}")
    _show(c.request("GET", base + "/connections"))


@connections_app.command("test")
def test(provider: str = typer.Argument(...), org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Check a stored credential again with one free call."""
    c, base = _base(org)
    got = c.request("POST", f"{base}/connections/{_provider(provider, own=True)}/test", {})
    console.print(f"{got.get('provider')}: {got.get('message')} ({got.get('result')})", highlight=False)


@connections_app.command("talk")
def talk(message: str = typer.Option("", "--message", "-m", help="A short note."),
         org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Ask to talk about more of CodeCop's model. The request is stored; nothing is billed."""
    c, base = _base(org)
    c.request("POST", base + "/trial-requests", {"message": message})
    console.print("Request stored.")


@repos_app.command("scan")
def scan(repo: int = typer.Argument(..., help="The connected repository's id."),
         agent: bool = typer.Option(False, "--agent", help="Use the agent (needs --budget). Default: a free scan."),
         budget: Optional[float] = typer.Option(None, "--budget", help="US dollars for this scan, estimated."),
         model: Optional[str] = typer.Option(None, "--model", help="best | balanced | fast or a model id, for this scan (your own provider only)."),
         ref: Optional[str] = typer.Option(None, "--ref"), pr: Optional[int] = typer.Option(None, "--pr"),
         parts: Optional[str] = typer.Option(None, "--parts", help="database, code or both (comma list), for this scan. "
                                             "Default: the repository's setting (scan.parts; triggers.pull_request.parts with --pr)."),
         org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Start a hosted scan of a connected repository."""
    if agent and budget is None:
        raise typer.BadParameter("Agent mode spends money: pass --budget.")
    body: dict = {"kind": "pr_scan" if pr else "scan", "agent_mode": "agent" if agent else "free"}
    if isinstance(parts, str) and parts.strip():
        body["parts"] = [p.strip() for p in parts.split(",") if p.strip()]     # checked by the server
    for key, value in (("budget_usd", budget if agent else None), ("model", model), ("ref", ref), ("pr_number", pr)):
        if value is not None:
            body[key] = value
    c, base = _base(org)
    _print(c.request("POST", f"{base}/repos/{repo}/jobs", body), False)


# --- the frontend part's profiles (docs/internal/frontend-part.md Contracts) --------------------------------------------

UI_BOOLS = ("mobile", "dark_mode", "rtl", "keyboard_heavy")
UI_FIELDS = ("mobile", "dark_mode", "languages", "rtl", "keyboard_heavy", "primary_widths")


def _ui_answer(text: str) -> tuple[str, object]:
    """`field=value` -> (field, value): yes/no for the yes-or-no fields, a comma list for languages and primary_widths."""
    field, sep, value = text.partition("=")
    field, value = field.strip(), value.strip()
    if not sep or field not in UI_FIELDS or not value:
        raise typer.BadParameter(f"--answer field=value, field one of {', '.join(UI_FIELDS)}")
    if field in UI_BOOLS:
        if value.lower() not in ("yes", "no", "true", "false"):
            raise typer.BadParameter(f"{field}: yes or no")
        return field, value.lower() in ("yes", "true")
    items = [v.strip() for v in value.split(",") if v.strip()]
    if field == "primary_widths":
        try:
            return field, [int(v) for v in items]
        except ValueError:
            raise typer.BadParameter("primary_widths: whole CSS pixel widths, comma separated") from None
    return field, items


def _ui_words(v) -> str:
    return "not known" if v is None else ("yes" if v else "no") if isinstance(v, bool) else ", ".join(map(str, v)) if isinstance(v, list) else str(v)


@repos_app.command("frontend")
def frontend_profile(repo: Optional[int] = typer.Argument(None, help="The connected repository's id (hosted). Omit with --out."),
                     answer: list[str] = typer.Option([], "--answer", help="field=value: an answer kept with source user (repeat). "
                                                      "Fields: mobile, dark_mode, rtl, keyboard_heavy (yes/no), languages, primary_widths (comma lists)."),
                     clear: list[str] = typer.Option([], "--clear", help="A field back to what the next scan infers (repeat)."),
                     render_profile: Optional[str] = typer.Option(None, "--render-profile", help="A JSON file (or - for stdin) to store as the render profile; `null` clears it (an admin)."),
                     package_source: list[str] = typer.Option([], "--package-source", help="NAME=OWNER/REPO[:SUBDIR][@REF]: a package built from a connected repository when a registry will not serve it (repeat; replaces the list; an admin)."),
                     clear_package_sources: bool = typer.Option(False, "--clear-package-sources", help="Remove every package source (an admin)."),
                     remove_npmrc: bool = typer.Option(False, "--remove-npmrc", help="Remove the stored .npmrc (an admin). Setting one is done in the console only."),
                     out: Optional[str] = typer.Option(None, "--out", help="A local out dir instead of the console: read or answer <out>/ui/profile.json."),
                     as_json: bool = typer.Option(False, "--json"), org: Optional[str] = typer.Option(None, "--org")) -> None:
    """The frontend part's product profile (mobile, dark mode, languages, right-to-left, keyboard-heavy, primary widths)
    with its open questions, and the render profile. A field inferred with low confidence is asked once; until it is
    answered its check is not run."""
    import json
    import sys
    from pathlib import Path
    answers = dict(_ui_answer(a) for a in answer)
    if out is not None:
        p = Path(out) / "ui" / "profile.json"
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            doc = {"schema_version": 1, "fields": {}}
        fields = doc.setdefault("fields", {})
        for f in clear:
            fields.pop(f, None)
        for f, v in answers.items():
            fields[f] = {"value": v, "source": "user", "confidence": 1.0, "signals": (fields.get(f) or {}).get("signals") or []}
        if answers or clear:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=1))
        if as_json:
            _print(doc, True)
            return
        for f in UI_FIELDS:
            it = fields.get(f) or {}
            how = "answered" if it.get("source") == "user" else f"inferred {it.get('confidence') or 0:.2f}" if it else "not inferred yet"
            console.print(f"{f:<16} {_ui_words(it.get('value')):<20} {how}", highlight=False)
        return
    if repo is None:
        raise typer.BadParameter("Give the repository's id, or --out for a local out dir.")
    c, base = _base(org)
    url = f"{base}/repos/{repo}"
    if answers or clear:
        c.request("PATCH", url + "/frontend-profile", {**({"answers": answers} if answers else {}), **({"clear": clear} if clear else {})})
    if render_profile is not None:
        text = sys.stdin.read() if render_profile == "-" else "null" if render_profile == "null" else Path(render_profile).read_text()
        c.request("PUT", url + "/render-profile", {"render_profile": json.loads(text)})
    if package_source or clear_package_sources:
        c.request("PUT", url + "/package-sources", {"package_sources": [_package_source(s) for s in package_source] or None})
    if remove_npmrc:
        c.request("DELETE", url + "/npmrc")
    data = c.request("GET", url + "/frontend-profile")
    if as_json:
        _print(data, True)
        return
    prof = (data or {}).get("product_profile") or {}
    for f in prof.get("fields") or []:
        how = "answered" if f.get("source") == "user" else f"inferred {f.get('confidence') or 0:.2f}" if f.get("source") else "not inferred yet"
        now = f"  (checks use {_ui_words(f.get('in_use'))} until answered)" if f.get("asked") else ""
        console.print(f"{f.get('field'):<16} {_ui_words(f.get('value')):<20} {how}{now}", highlight=False)
    for q in prof.get("questions") or []:
        console.print(f"? {q['field']}: {q['question']}  (codecop repos frontend {repo} --answer {q['field']}=...)", highlight=False)
    rp = (data or {}).get("render_profile")
    console.print("render profile: " + (f"stored, {len((rp or {}).get('routes') or {})} route(s)" if isinstance(rp, dict) else "none stored yet"),
                  highlight=False)
    pp = (data or {}).get("package_access") or {}
    rc = pp.get("npmrc")
    console.print("registry token (.npmrc): " + (f"stored, covers {', '.join(rc.get('hosts') or [])}" if rc else "not stored")
                  + f"  (set or replace it in the console: {pp.get('set_npmrc_in', '')})", highlight=False)
    for s in pp.get("package_sources") or []:
        console.print(f"package source {s.get('name')}: {s.get('repo')}{'/' + s['subdir'] if s.get('subdir') else ''} @ {s.get('ref') or 'default branch'}",
                      highlight=False)


def _package_source(text: str) -> dict:
    """NAME=OWNER/REPO[:SUBDIR][@REF] -> {name, repo, subdir, ref}."""
    name, sep, rest = text.partition("=")
    rest, _, ref = rest.partition("@") if not rest.startswith("@") else (rest, "", "")
    repo, _, sub = rest.partition(":")
    if not sep or not name.strip() or "/" not in repo:
        raise typer.BadParameter("--package-source NAME=OWNER/REPO[:SUBDIR][@REF]")
    return {"name": name.strip(), "repo": repo.strip(), "subdir": sub.strip(), "ref": ref.strip()}
