"""Sign in to the console and upload local scans."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import client as api, live

console = Console()
err = Console(stderr=True)


def login(server: Optional[str] = typer.Option(None, "--server", help="Server URL. Default: CODECOP_SERVER, the saved one, or https://app.codecop.dev.")) -> None:
    """Pair this machine with your CodeCop account (opens the browser)."""
    import webbrowser

    url = api.server_url(server)
    c = api.Client(url)
    try:
        start = c.device_start()
        console.print(f"Open [bold]{start['verification_uri']}[/bold] and enter the code [bold]{start['user_code']}[/bold]")
        webbrowser.open(start.get("verification_uri_complete") or start["verification_uri"])
        granted = c.device_poll(start)
    except api.ApiError as e:
        err.print(f"[red]Login failed:[/red] {e}")
        raise typer.Exit(1)
    orgs = granted.get("orgs") or []
    org = orgs[0]["slug"] if len(orgs) == 1 else ""
    if len(orgs) > 1:
        for i, o in enumerate(orgs, start=1):
            console.print(f"  {i}. {o['name']} ({o['slug']})")
        while True:
            choice = typer.prompt("Which organisation should this CLI use?", type=int, default=1)
            if 1 <= choice <= len(orgs):
                break
            err.print(f"Enter a number from 1 to {len(orgs)}.")
        org = orgs[choice - 1]["slug"]
    settings = api.load_settings()
    where = api.store_token(url, granted["access_token"])
    settings.update(server=url, org=org)
    api.save_settings(settings)
    console.print(f"Signed in as {granted['user']['email']}, organisation {org or '(none)'}. Token stored in {where}.")
    console.print("Run codecop sync in a local project to choose repositories and data to share with Teams. Run codecop status to check sharing. History stays local unless you import it.")
    for line in granted.get("next") or []:
        console.print(str(line), markup=False, highlight=False)


def logout(server: Optional[str] = typer.Option(None, "--server")) -> None:
    """Remove the stored token for the server."""

    api.forget_token(api.server_url(server))
    console.print("Signed out on this machine.")


def push(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out"),
    server: Optional[str] = typer.Option(None, "--server"),
    org: Optional[str] = typer.Option(None, "--org", help="Organisation slug. Default: the one chosen at login."),
    dry_run: bool = typer.Option(False, "--dry-run", help="List exactly what would be sent and stop."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask before uploading."),
    include_unmatched_queries: bool = typer.Option(False, "--include-unmatched-queries",
                                                   help="Also send the older list of real queries that match no call site (unmatched_queries). "
                                                   "Their text goes up anyway unless observed text is off."),
    observed_text: bool = typer.Option(True, "--observed-text/--no-observed-text",
                                       help="Send the normalized text of the statements production ran (every literal is `?`, database "
                                       "prefixes removed). Default on; [push] observed_text = false in codecop.toml turns it off for good."),
    resume: bool = typer.Option(False, "--resume", help="Continue the upload that did not finish: only the parts the server "
                                "does not have are sent. A plain `codecop push` does the same when it finds one."),
    cancel: bool = typer.Option(False, "--cancel", help="Give up the upload that did not finish: the parts already sent "
                                "are dropped and its run is shown as abandoned."),
) -> None:
    """Upload the last run to the organisation's console. --dry-run lists what is sent and what stays.

    Settings under the push table of codecop.toml: observed_text (send the normalized text of the statements production ran,
    default true), observed_text_max_chars (each such text is cut at this many characters in the upload, default 20000)."""

    from .cli import _stage_dir, load_config

    if cancel and (dry_run or resume):
        raise typer.BadParameter("--cancel cannot be combined with --dry-run or --resume.")
    _, out_dir = _stage_dir(path, out)
    engine_subs = api.engine_dirs(out_dir) if not (resume is True or cancel is True) else []
    if engine_subs:
        # the root of a multi-engine scan: every engine that reached its report is uploaded, each as its own run
        console.print(f"{out_dir} holds a scan of {len(engine_subs)} engine(s) with a report: "
                      + ", ".join(s.name for s in engine_subs) + "; each is uploaded as its own run.")
        for sub in engine_subs:
            console.rule(f"[bold]{sub.name}[/bold]", align="left")
            push(path=path, out=sub, server=server, org=org, dry_run=dry_run is True, yes=yes is True,
                 include_unmatched_queries=include_unmatched_queries is True, observed_text=observed_text is not False,
                 resume=False, cancel=False)
        return
    url = api.server_url(server)
    pending = api.load_upload_state(out_dir)
    if pending and pending.get("server") != url:
        pending = None
    if cancel:
        if not pending:
            console.print(f"No unfinished upload to {url} is recorded in {out_dir}.")
            return
        token = api.load_token(url)
        if not token:
            err.print("[red]Not signed in.[/red] Run `codecop login` first, or set CODECOP_TOKEN in CI.")
            raise typer.Exit(1)
        try:
            api.Client(url, token).cancel_upload(pending["run_id"], "Upload cancelled with `codecop push --cancel`.")
        except api.ApiError as e:
            if e.status != 404:         # the run is gone from the server: nothing left to cancel
                err.print(f"[red]Could not cancel:[/red] {e}")
                raise typer.Exit(1)
        api.clear_upload_state(out_dir)
        console.print(f"Cancelled. The run is shown as abandoned: [bold]{pending.get('url', pending['run_id'])}[/bold]")
        return
    if resume and not pending:
        err.print(f"[red]Nothing to resume:[/red] no unfinished upload to {url} is recorded in {out_dir}. Run `codecop push`.")
        raise typer.Exit(1)
    try:
        push_cfg = api.push_settings(load_config(path.resolve()).get("push"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    if observed_text is False:
        push_cfg["observed_text"] = False
    try:
        bundle, events = api.build_bundle(out_dir, include_unmatched_queries=include_unmatched_queries is True,
                                          observed_text=push_cfg["observed_text"], observed_text_max_chars=push_cfg["observed_text_max_chars"],
                                          learnings_root=path.resolve(), artifacts=push_cfg["artifacts"],
                                          max_artifact_bytes=push_cfg["max_artifact_bytes"])
    except FileNotFoundError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    forbidden = api.find_forbidden(bundle)
    if forbidden:
        err.print(f"[red]Refusing to upload:[/red] the run files contain {', '.join(forbidden[:5])}")
        raise typer.Exit(1)
    from . import changed as changed_mod
    if changed_mod.scope_of(out_dir) is not None:
        err.print("[red]Refusing to upload:[/red] this is a `--changed-since` scan. It ranked only what one change touches, and "
                  "the console would take it for the project's latest run.")
        raise typer.Exit(1)
    packed = api.pack(bundle)
    console.print(f"[bold]This would be sent to {url}:[/bold]")
    for item in api.describe_upload(bundle, packed):
        console.print(f"  - {item}")
    if dry_run:
        return
    token = api.load_token(url)
    if not token:
        err.print("[red]Not signed in.[/red] Run `codecop login` first, or set CODECOP_TOKEN in CI.")
        raise typer.Exit(1)
    settings = api.load_settings()
    if not yes and not api.has_consent(settings, url, bundle["repo"]["name"]):
        if not typer.confirm("Upload this to your organisation's console? (asked once per repository)", default=False):
            raise typer.Exit(0)
        api.record_consent(settings, url, bundle["repo"]["name"])
    c = api.Client(url, token)
    started = time.monotonic()

    def progress(done: int, total: int, resumed: int) -> None:
        if resumed:
            console.print(f"  Continuing: the server already has {resumed} of {total} parts.")
        elif total > 1 and err.is_terminal:
            err.print(f"  sent part {done} of {total}", end="\r")

    def send(run_id: str, run_url: str) -> dict:
        # Written before the first byte, so whatever happens next can be continued or cancelled.
        api.save_upload_state(out_dir, {"server": url, "project": bundle["repo"]["name"], "run_id": run_id, "url": run_url,
                                        "sha256": packed.sha256})
        return c.upload_bundle(run_id, bundle, packed=packed, on_progress=progress)

    # A scan that reported live already has a run on this server, and so does a push that did not finish: the
    # upload goes to that run, not to a second one.
    state = live.load_state(out_dir) or {}
    attached = state.get("server") == url and state.get("project") == bundle["repo"]["name"]
    if pending and pending.get("project") != bundle["repo"]["name"]:
        pending = None
    run = done = None
    try:
        for known in ([pending] if pending else []) + ([state] if attached else []):
            try:
                done = send(known["run_id"], known.get("url", ""))
                run = {"run_id": known["run_id"], "url": known.get("url", "")}
                break
            except api.ApiError as e:
                if e.status != 404:     # the run was deleted on the server: start a new one
                    raise
        if run is None:
            from .siblings import project_name
            run = c.create_run({**bundle, "project": project_name(path.resolve(), load_config(path.resolve()))},
                               org or api.org_setting(settings), heartbeat_s=api.UPLOAD_HEARTBEAT_S)
            if events:
                c.send_events(run["run_id"], events)
            done = send(run["run_id"], run.get("url", ""))
    except api.ApiError as e:
        err.print(f"[red]Upload failed:[/red] {e}")
        if e.status == 413 or e.code in ("invalid_bundle", "invalid_json", "forbidden_field", "unsupported_schema_version"):
            # The server will not take this bundle as it is; sending it again changes nothing.
            api.clear_upload_state(out_dir)
            err.print("Nothing was stored. The run this push created is shown as abandoned, with this reason.")
        elif api.load_upload_state(out_dir):
            err.print("The parts that arrived are kept. `codecop push --resume` sends the rest; `codecop push --cancel` gives up "
                      "and marks the run abandoned. Left alone, the run is shown as stalled and then abandoned.")
        raise typer.Exit(1)
    api.clear_upload_state(out_dir)
    took = time.monotonic() - started
    console.print(f"Uploaded {done.get('findings', 0)} findings and {done.get('call_sites', 0):,} call sites "
                  f"({len(packed.body) / 1e6:.1f} MB compressed, {took:.1f} s).")
    for g in done.get("unread_libraries") or []:
        console.print(f"  [yellow]{g.get('said')}[/yellow]")
    for g in done.get("patched") or []:
        console.print(f"  {g.get('said')}", markup=False, highlight=False)
    console.print(f"Dashboard: [bold]{done.get('url') or run.get('url')}[/bold]")
