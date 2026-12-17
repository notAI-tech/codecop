"""Per-checkout Teams consent. Local reports stay readable after sharing is disabled."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

import typer

from . import localprojects, client, onboarding

CATEGORIES = ("work", "testing", "learnings")


def _origin(root):
    from .proofs.change import ChangeError, git
    try:
        url = git(root, "remote", "get-url", "origin", ok=True).strip()
    except ChangeError:
        return None
    return hashlib.sha256(url.encode()).hexdigest()


def active(root, category, remote=None):
    state = onboarding.state(root)
    prefs = state.get("sharing") or {}
    if state.get("local") or prefs.get("paused") or category not in prefs.get("categories", []):
        return {}
    if prefs["server"] != client.server_url(None) or prefs["org"] != client.org_setting(client.load_settings()):
        return {}
    if any(getattr(remote, k, None) not in (None, "", prefs[k]) for k in ("server", "org", "project")):
        return {}
    if not prefs.get("origin") or prefs["origin"] != _origin(root):
        return {}
    return prefs


def notes_team(prefs):
    return {k: prefs[k] for k in ("server", "org", "project", "checkout", "project_id")}


def _queue(db):
    db.execute("""CREATE TABLE IF NOT EXISTS report_sync (
        repo TEXT, id TEXT, target TEXT, testing INTEGER, sent INTEGER DEFAULT 0, retries INTEGER DEFAULT 0,
        PRIMARY KEY(repo,id))""")


def _target(prefs):
    return json.dumps(notes_team(prefs), sort_keys=True)


def bind(db, repo, row, prefs):
    """Bind at start so changing teams or enabling sync mid-session cannot redirect a report."""
    _queue(db)
    target = _target(prefs) if prefs else "private"
    db.execute("INSERT OR IGNORE INTO report_sync(repo,id,target,testing) VALUES(?,?,?,?)",
               (repo, row["id"], target, "testing" in prefs.get("categories", [])))


def _report(row, testing):
    report = dict(row)
    report.pop("git_user", None)
    if not testing:
        for key in ("tests_added", "tests_basis", "events", "turns", "turns_basis"):
            report.pop(key, None)
        report.update(scenarios=[], test_requests=None)
    return report


def reports(db, root, prefs, history=False, since="", until=""):
    """Only private, finished sessions or pending reports bound to this exact destination."""
    _queue(db)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_work'").fetchone():
        return []
    rows = db.execute("""SELECT a.data,q.testing,q.target FROM agent_work a
        LEFT JOIN work_target t ON t.repo=a.repo AND t.id=a.id
        LEFT JOIN report_sync q ON q.repo=a.repo AND q.id=a.id
        WHERE a.repo=? AND t.id IS NULL AND ((q.target=? AND q.sent=0 AND NOT ?) OR (? AND q.id IS NULL))
        ORDER BY q.retries,a.rowid""", (str(root.resolve()), _target(prefs) if "project" in prefs else "", history, history))
    result = []
    for data, testing, target in rows:
        row = json.loads(data)
        if row["status"] not in ("done", "blocked"):
            continue
        day = datetime.fromtimestamp(row["started"]).date().isoformat()
        if not target and ((since and day < since) or (until and day > until)):
            continue
        result.append(_report(row, "testing" in prefs.get("categories", []) and (not target or testing)))
    # A date range can exclude the original session. Do not import that session
    # implicitly or leave its continuations stuck waiting for a missing parent.
    parents = {r["id"] for r in result}
    if result:
        parents.update(i for (i,) in db.execute("SELECT id FROM report_sync WHERE repo=? AND target=? AND sent>0",
                                                (str(root.resolve()), _target(prefs) if "project" in prefs else "")))
    for row in result:
        if row.get("item_id", row["id"]) not in parents:
            row["item_id"] = row["id"]
    return sorted(result, key=lambda row: row.get("item_id", row["id"]) != row["id"])


def flush(root, *, automatic=False, remote=None):
    prefs = active(root, "work", remote)
    if not prefs:
        return ""
    with onboarding.database() as db:
        rows = reports(db, root, prefs)
        if not rows:
            return ""
        token = client.load_token(prefs["server"])
        if not token:
            return "Teams reports pending. Run codecop login."
        api = client.Client(prefs["server"], token)
        path = f"/api/v1/orgs/{quote(prefs['org'], safe='')}/work?" + urlencode(
            dict(project=prefs["project"], checkout=prefs["checkout"], project_id=prefs["project_id"]))
        sent = refused = 0
        for row in rows[:5] if automatic else rows:
            if active(root, "work", remote) != prefs:
                break
            try:
                saved = api.request("POST", path, row, timeout=4)
            except client.ApiError as exc:
                if exc.status in (404, 409, 422):
                    db.execute("UPDATE report_sync SET retries=retries+1 WHERE repo=? AND id=? AND target=?",
                               (str(root), row["id"], _target(prefs)))
                    db.commit()
                    refused += 1
                    continue
                break
            except OSError:
                break
            if not isinstance(saved, dict) or saved.get("id") != row["id"]:
                break
            db.execute("UPDATE report_sync SET sent=? WHERE repo=? AND id=? AND target=?",
                       (int(time.time()), str(root.resolve()), row["id"], _target(prefs)))
            db.commit()
            sent += 1
        left = len(rows) - sent
        message = f"Teams shared {sent} reports."
        if refused:
            message += f" Console declined {refused}. Check the project and review codecop sync --preview."
        return message + (f" {left} pending. Retry with codecop sync." if left else "")


def status_text(root):
    state = onboarding.state(root)
    repositories = ", ".join(p.name for p in localprojects.members(root))
    return (f"Project {localprojects.name(root) or root.name} · {repositories}\n"
            f"{root.name} · {_checkout_status(root, state)}")


def _checkout_status(root, state):
    prefs = state.get("sharing") or {}
    if not prefs:
        team = state.get("team")
        if team and not state.get("local"):
            return f"Connected repository · {team['org']}/{team['project']} · {team['repo']}"
        return "Local only. Run codecop sync to choose what to share with Teams."
    mode = "Paused" if prefs.get("paused") else "Enabled"
    if mode == "Enabled" and not active(root, prefs["categories"][0]):
        mode = "Inactive (check organisation, server and Git origin)"
    with onboarding.database() as db:
        pending = len(reports(db, root, prefs))
        count, last = db.execute("SELECT count(*), max(sent) FROM report_sync WHERE repo=? AND target=? AND sent>0",
                                 (str(root.resolve()), _target(prefs))).fetchone()
    when = datetime.fromtimestamp(last).isoformat(timespec="seconds") if last else "never"
    return (f"Teams · {mode} · {prefs['server']} · {prefs['org']}/{prefs['project']} · {prefs['checkout']}\n"
            f"Sharing {', '.join(prefs['categories'])}. Work reports: {count} sent, {pending} pending. Last sent {when}.")


def disable_sharing(root):
    old = onboarding.state(root).get("sharing")
    onboarding.update(root, sharing={}, local=True)
    if old:
        with onboarding.database() as db:
            _queue(db)
            db.execute("DELETE FROM report_sync WHERE repo=? AND target=? AND sent=0",
                       (str(root.resolve()), _target(old)))


def status(path: Path = typer.Argument(Path("."))):
    """Show project members and this checkout's Teams destination and work queue."""
    typer.echo(status_text(path.resolve()))


def _categories(value):
    kinds = list(dict.fromkeys(k.strip() for k in value.split(",")))
    if set(kinds) - set(CATEGORIES) or ("testing" in kinds and "work" not in kinds):
        raise ValueError("Choose work, work with testing, and/or learnings.")
    return kinds


def _destination(root, members, server, org):
    targets = {}
    for member in members:
        prefs = onboarding.state(member).get("sharing") or {}
        if (prefs.get("server"), prefs.get("org")) == (server, org):
            targets[prefs["project_id"]] = prefs["name"]
    if len(targets) > 1:
        typer.echo("Members share with different Teams projects. Choose a destination explicitly.")
        return typer.prompt("Teams project name").strip(), None
    default = next(iter(targets.values()), localprojects.name(root) or root.name)
    if targets:
        typer.echo(f"Other members share with {org}/{default}.")
    name = typer.prompt("Teams project name", default=default).strip()
    return name, next(iter(targets), None) if name == default else None


def _ask_categories():
    typer.echo("Work shares titles, agent, timing, counts and Git references. Testing adds scenarios, events and test counts. Learnings share project notes.")
    return _categories(typer.prompt("Share work, testing and/or learnings (comma-separated)", default="work"))


def _offer_project(root, members):
    server = client.server_url(None)
    org = client.org_setting(client.load_settings())
    if not org or not client.load_token(server):
        raise ValueError("Run codecop login to choose a Teams organisation, then retry.")
    typer.echo(status_text(root))
    name, expected = _destination(root, members, server, org)
    if not name:
        raise ValueError("Choose a Teams project name.")
    include = ",".join(_ask_categories())
    typer.echo("Choose each repository separately. History stays local. Use codecop sync --history to import later.")
    for member in members:
        state = onboarding.state(member)
        if state.get("sharing") or (state.get("team") and not state.get("local")):
            typer.echo(f"{member.name} already configured. Keeping its settings.")
            continue
        if not member.is_dir():
            typer.echo(f"{member.name} unavailable. Skipping.")
            continue
        _run(member, name, include, False, "", "", False, False, False, False, expected=expected)
        saved = onboarding.state(member).get("sharing")
        if saved:
            expected = saved["project_id"]


def sync(path: Path = typer.Argument(Path(".")),
         project: str = typer.Option("", help="Select a Teams project by name or create it."),
         include: str = typer.Option("", help="Comma-separated selection: work, testing (with work), learnings."),
         history: bool = typer.Option(False, "--history", help="Offer to import existing local records."),
         since: str = typer.Option("", help="First local day of historical work, YYYY-MM-DD."),
         until: str = typer.Option("", help="Last local day of historical work, YYYY-MM-DD."),
         preview: bool = typer.Option(False, "--preview", help="Inspect work payloads without connecting or sending."),
         pause: bool = typer.Option(False, "--pause"), resume: bool = typer.Option(False, "--resume"),
         disable: bool = typer.Option(False, "--disable")):
    """Choose Teams sharing for a local project or retry pending uploads. Git hosting is optional."""
    try:
        root = path.resolve()
        if not any((project, include, history, since, until, preview, pause, resume, disable)):
            members = localprojects.members(root)
            if len(members) > 1 and not onboarding.state(root).get("sharing"):
                return _offer_project(root, members)
        _run(root, project, include, history, since, until, preview, pause, resume, disable)
    except (ValueError, client.ApiError, OSError, sqlite3.Error, KeyError) as exc:
        message = str(exc) if type(exc) is ValueError else "Teams sync unavailable. Check login, permissions and server version, then retry."
        typer.echo(message, err=True)
        raise typer.Exit(1)


def _run(root, project, include, history, since, until, preview, pause, resume, disable,
         *, confirm=typer.confirm, emit=typer.echo, selection=None, expected=None):
    from . import onboard_sync
    state = onboarding.state(root)
    old = state.get("sharing") or {}
    if sum((pause, resume, disable)) > 1 or (any((pause, resume, disable)) and any((history, preview, project, include, since, until))):
        raise ValueError("Use pause, resume or disable alone.")
    if pause or resume or disable:
        if not old:
            raise ValueError("No optional Teams sync configured here.")
        if not resume:
            if disable:
                disable_sharing(root)
            else:
                onboarding.update(root, sharing=dict(old, paused=True))
            emit(status_text(root))
            return
    if since or until:
        since = date.fromisoformat(since).isoformat() if since else ""
        until = date.fromisoformat(until).isoformat() if until else ""
        if since and until and since > until:
            raise ValueError("Start date must precede the end date.")
        history = True
    if state.get("team") and not state.get("local"):
        raise ValueError("This checkout already uses repository sync. Run codecop init --local before changing it.")
    server = client.server_url(None)
    org = client.org_setting(client.load_settings())
    if old and (old["server"], old["org"], old["origin"]) != (server, org, _origin(root)):
        raise ValueError("Destination changed. Restore the previous login and origin or disable sync here before choosing another.")
    if not _origin(root):
        raise ValueError("Git unavailable. Check the checkout before sharing.")
    if old.get("paused") and not preview and not resume:
        raise ValueError("Sync paused. Run codecop sync --resume.")
    kinds = _categories(include) if include else old.get("categories", ["work"])
    if not old and not include and not preview:
        kinds = _ask_categories()
    prefs = dict(old, categories=kinds)
    if preview or history:
        with onboarding.database() as db:
            rows = reports(db, root, prefs, True, since, until) if "work" in kinds else []
            queued = reports(db, root, prefs) if old and "work" in kinds else []
        if preview:
            payload = {"history": rows, "pending": queued}
            if "learnings" in kinds and not (since or until):
                payload["learning_history"] = onboard_sync.preview_history(root, notes_team(prefs) if old else None)
            emit(json.dumps(payload, ensure_ascii=False, indent=2))
        elif selection is not None:
            rows = [r for r in rows if r["id"] in selection]
            if len(rows) != len(selection):
                raise ValueError("History changed. Preview the selected reports again.")
        elif rows:
            emit(json.dumps(rows, ensure_ascii=False, indent=2))
        if preview:
            return
    token = client.load_token(server)
    if not token or not org:
        raise ValueError("Run codecop login to choose a Teams organisation, then retry.")
    if resume:
        old = prefs = dict(old, paused=False)
        onboarding.update(root, sharing=old)
    if not old:
        if project:
            name = project.strip()
        else:
            name, expected = _destination(root, localprojects.members(root), server, org)
        if not name or len(name) > 100 or not name.isprintable() or "/" in name or "\\" in name:
            raise ValueError("Choose a project name up to 100 characters without a path.")
        label = re.sub(r"[^a-zA-Z0-9_.-]", "_", root.name).lstrip(".-")[:80] or "checkout"
        if not confirm(f"Share future {', '.join(kinds)} from {label} with {org}/{name} on {server}? Team members can see shared records.", default=False):
            return
        api = client.Client(server, token)
        chosen = api.request("POST", f"/api/v1/orgs/{quote(org, safe='')}/projects?" + urlencode({"project_name": name}), {}, timeout=8)
        if expected is not None and chosen["id"] != expected:
            raise ValueError("Teams project changed. Check the destination before sharing.")
        prefs.update(server=server, org=org, project=chosen["slug"], project_id=chosen["id"], name=name,
                     checkout=label, origin=_origin(root))
        onboarding.update(root, sharing=prefs, local=False, team={})
    elif project and project != old["name"]:
        raise ValueError("Disable sync before choosing a different Teams project.")
    elif kinds != old["categories"]:
        if not confirm(f"Share {', '.join(kinds)} with {org}/{old['project']} from now on?", default=False):
            return
        onboarding.update(root, sharing=prefs)
    if history and rows and confirm(f"Import the displayed work reports into {org}/{prefs['project']}?", default=False):
        with onboarding.database() as db:
            _queue(db)
            target = _target(prefs)
            db.executemany("INSERT OR IGNORE INTO report_sync(repo,id,target,testing) VALUES(?,?,?,?)",
                           [(str(root), row["id"], target, "testing" in kinds) for row in rows])
    message = flush(root)
    if message:
        emit(message)
    if "learnings" in kinds:
        team = notes_team(prefs)
        emit(onboard_sync.sync(root, team, confirm if history and not (since or until) and selection is None else None))
    emit(status_text(root))


def inspect_sync(root, action):
    text = status_text(root)
    org = client.org_setting(client.load_settings())
    if org:
        text += f"\nCurrent login destination: {org} on {client.server_url(None)}."
    if action == "status":
        return text, {}
    if action != "preview":
        raise ValueError("Use sync with status or preview.")
    prefs = onboarding.state(root).get("sharing") or {"categories": ["work"]}
    with onboarding.database() as db:
        rows = reports(db, root, prefs, history=True) if "work" in prefs["categories"] else []
    return text + f"\n{len(rows)} eligible local work reports. Nothing uploaded.", {"reports": rows}


def manage(root, args):
    if not isinstance(args, dict) or args.get("user_confirmed") is not True:
        raise ValueError("Ask the developer to confirm the destination and selection first.")
    if set(args) - {"action", "server", "org", "project", "categories", "reports", "user_confirmed"}:
        raise ValueError("Unexpected Teams setting.")
    action = args.get("action")
    if action not in ("configure", "pause", "resume", "disable", "retry", "import"):
        raise ValueError("Choose configure, pause, resume, disable, retry or import.")
    prefs = onboarding.state(root).get("sharing") or {}
    if action != "configure" and not prefs:
        raise ValueError("Configure Teams sharing for this checkout first.")
    if action not in ("pause", "disable"):
        if args.get("org") != client.org_setting(client.load_settings()) or args.get("server") != client.server_url(None):
            raise ValueError("Check the destination with context sync status before sharing.")
    project = args.get("project", "")
    kinds = args.get("categories", [])
    selection = args.get("reports", [])
    if not isinstance(project, str) or not isinstance(kinds, list) or not isinstance(selection, list):
        raise ValueError("Use a project name and lists of categories and reports.")
    if action == "configure":
        if not project or not kinds or any(k not in CATEGORIES for k in kinds):
            raise ValueError("Choose a project name and categories.")
    elif project or kinds:
        raise ValueError("Only configure can change the project or categories.")
    if action == "import":
        if not selection or not all(isinstance(k, str) for k in selection):
            raise ValueError("Preview history and supply the approved report IDs.")
    elif selection:
        raise ValueError("Use import separately for historical reports.")
    lines = []
    _run(root, project, ",".join(kinds), action == "import", "", "", False,
         action == "pause", action == "resume", action == "disable",
         confirm=lambda *a, **kw: True, emit=lines.append, selection=selection)
    return "\n".join(filter(None, lines))
