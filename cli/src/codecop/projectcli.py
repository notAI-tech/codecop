"""`codecop project ...` and `codecop repos watch`: multi-repository projects from the terminal, plus the MCP tools
`project` (read) and `project_update` (write). Local files first; the server when logged in."""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import localprojects, siblings

project_app = typer.Typer(help="Projects that hold several repositories: repositories, sibling tables, tables without a definition.",
                          no_args_is_help=True)
repos_app = typer.Typer(help="Connected repositories: which ones the console adds by itself.", no_args_is_help=True)
console = Console()


def _config(root: Path) -> dict:
    from .cli import load_config
    return load_config(root)


def _client():
    from . import client as api
    url = api.server_url(None)
    token = api.load_token(url)
    if not token:
        raise RuntimeError("Not logged in: run `codecop login` (or use [project] repos in codecop.toml for local siblings).")
    return api.Client(url, token), api.org_setting(api.load_settings())


def _login():
    """The client for a command: one line and exit 1 when not logged in."""
    try:
        return _client()
    except RuntimeError:
        console.print("Not logged in: run `codecop login`.", markup=False)
        raise typer.Exit(1)


def _name(root: Path, project: Optional[str]) -> str:
    return project or siblings.project_name(root, _config(root))


def _print(data, as_json: bool) -> None:
    if as_json:
        console.print_json(json.dumps(data, default=str))
    else:
        console.print(data)


def local_view(root: Path) -> dict:
    """What this checkout knows without a server: [project] settings, sibling paths, the open schema question."""
    from . import expected
    cfg = _config(root)
    out = statedir.default_out(root)
    qs = [q for q in expected.load_questions(out) if q.get("key") == "schema_source"]
    return {"project": siblings.project_name(root, cfg), "repo": root.name,
            "sibling_paths": [str(p) for p in siblings.paths_of(root, cfg)],
            "questions": [{**q, "text": expected.question_text(q), "answer": expected.answer_command(q)} for q in qs]}


def view(root: Path, project: Optional[str] = None) -> dict:
    out = local_view(root)
    name = _name(root, project)
    out["project"] = name
    try:
        c, org = _client()
        out["server"] = c.project_call("GET", name, "/repos", org=org)
        out["gaps"] = c.project_call("GET", name, "/gaps", org=org)
    except Exception as e:  # noqa: BLE001 - local view stands without a server
        out["server_note"] = str(e)[:200]
    return out


@project_app.command("show")
def show(path: Path = typer.Argument(Path(".")), project: Optional[str] = typer.Option(None, "--project"),
         as_json: bool = typer.Option(False, "--json")) -> None:
    """Repositories, last scan each, engines, tables defined, and the open schema question."""
    _print(view(path.resolve(), project), as_json)


@project_app.command("services")
def services(project: Optional[str] = typer.Option(None, "--project", help="One project; default All repos (every repository)."),
             frm: Optional[str] = typer.Option(None, "--from", help="Calling repository: list the calls of one edge."),
             to: Optional[str] = typer.Option(None, "--to", help="Called repository."),
             as_json: bool = typer.Option(False, "--json")) -> None:
    """Which repository calls which, and calls to services no scanned repository serves (server)."""
    from urllib.parse import urlencode
    c, org = _login()
    q = urlencode({k: v for k, v in (("project", project), ("from", frm), ("to", to)) if v})
    path = "/map/services/calls" if (frm or to) else "/map/services"
    _print(c.request("GET", f"/api/v1/orgs/{c.org_slug(org)}{path}{'?' + q if q else ''}", None), as_json)


@project_app.command("repos")
def repos(path: Path = typer.Argument(Path(".")), project: Optional[str] = typer.Option(None, "--project"),
          as_json: bool = typer.Option(False, "--json")) -> None:
    """The repositories of the project (server)."""
    c, org = _login()
    _print(c.project_call("GET", _name(path.resolve(), project), "/repos", org=org), as_json)


def change_local(root: Path, action: str, repo: str, *, merge=False, project=None) -> str:
    root = root.resolve()
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("Specify a local checkout path.")
    target = (root / Path(repo).expanduser()).resolve()
    if action == "add":
        if not target.is_dir() or target == root or root.is_relative_to(target):
            raise ValueError("Choose another checkout directory.")
        name = _name(root, project)
        paths = localprojects.group([root, target], name, merge=merge)
        return f"Local project {name} · " + ", ".join(p.name for p in paths) + ". Teams sharing unchanged."
    if action == "remove":
        localprojects.detach(root, target)
        return f"{target.name} now has its own local project. Teams sharing unchanged."
    raise ValueError("Choose add or remove.")


@project_app.command("add-repo")
def add_repo(repo: str, path: Path = typer.Option(Path("."), "--path"), project: Optional[str] = typer.Option(None, "--project"),
             merge: bool = typer.Option(False, "--merge", help="Confirm combining both local projects."),
             hosted: bool = typer.Option(False, "--hosted", help="Add a connected repository by name instead.")) -> None:
    """Link a local checkout, relative to the selected project directory."""
    root = path.resolve()
    if hosted:
        c, org = _login()
        _print(c.project_call("POST", _name(root, project), "/repos", {"repo": repo}, org=org), False)
        return
    while True:
        try:
            message = change_local(root, "add", repo, merge=merge, project=project)
            console.print(message, markup=False)
            return
        except localprojects.MergeRequired as exc:
            merge = typer.confirm(str(exc), default=False)
            if not merge:
                raise typer.Exit(1)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc


@project_app.command("remove-repo")
def remove_repo(repo: str, path: Path = typer.Option(Path("."), "--path"), project: Optional[str] = typer.Option(None, "--project"),
                hosted: bool = typer.Option(False, "--hosted", help="Remove a connected repository by name instead.")) -> None:
    """Give a member its own project without deleting its history."""
    if hosted:
        c, org = _login()
        _print(c.project_call("DELETE", _name(path.resolve(), project), f"/repos/{repo}", org=org), False)
        return
    try:
        console.print(change_local(path, "remove", repo), markup=False)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@project_app.command("schema")
def schema(path: Path = typer.Argument(Path(".")), project: Optional[str] = typer.Option(None, "--project"),
           repo: Optional[str] = typer.Option(None, "--repo"), as_json: bool = typer.Option(False, "--json")) -> None:
    """Tables with the repository each comes from (local siblings and the server)."""
    root = path.resolve()
    sib = siblings.load(root, None, _config(root))
    rows = [{"repo": t.get("from_repo"), "engine": t.get("engine"), "name": t.get("name")} for t in sib.tables
            if not repo or t.get("from_repo") == repo]
    _print({"project": _name(root, project), "repos": sib.repos, "tables": rows, "notes": sib.notes}, as_json)


@project_app.command("answer")
def answer(question: str = typer.Argument(..., help="ASK- id of the schema question."),
           repo: Optional[str] = typer.Option(None, "--repo"), dismiss: bool = typer.Option(False, "--dismiss"),
           why: str = typer.Option("", "--why"), path: Path = typer.Option(Path("."), "--path"),
           project: Optional[str] = typer.Option(None, "--project")) -> None:
    """Answer the schema question: the repository that defines the tables, or --dismiss --why."""
    if not repo and not dismiss:
        raise typer.BadParameter("Pass --repo NAME or --dismiss --why TEXT.")
    c, org = _login()
    body = {"repo": repo} if repo else {"dismiss": True, "why": why}
    _print(c.project_call("POST", _name(path.resolve(), project), f"/questions/{question}/answer", body, org=org), False)


@project_app.command("auto-link")
def auto_link(mode: str = typer.Argument(..., help="on | off"), org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Organisation setting: a repository that defines a project's missing tables joins it by itself (default on)."""
    c, default_org = _login()
    from urllib.parse import quote
    _print(c.request("PATCH", f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/hosted-settings",
                     {"projects.auto_link_schema_repos": mode == "on"}), False)


@repos_app.command("scan-unscanned")
def scan_unscanned(org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Free scan of every connected repository never scanned, to find table definitions."""
    c, default_org = _login()
    from urllib.parse import quote
    _print(c.request("POST", f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/repos/scan-unscanned", {}), False)


@repos_app.command("watch")
def watch(mode: str = typer.Argument(..., help="all | selected"), connection: int = typer.Option(..., "--connection"),
          include: list[str] = typer.Option([], "--include", help="Name glob to include (repeatable)."),
          exclude: list[str] = typer.Option([], "--exclude", help="Name glob to exclude (repeatable)."),
          org: Optional[str] = typer.Option(None, "--org")) -> None:
    """all: every repository the connection can see is added (unassigned, indexed by a free scan); selected: only the picked ones."""
    if mode not in ("all", "selected"):
        raise typer.BadParameter("all or selected")
    c, default_org = _login()
    from urllib.parse import quote
    body = {"watch": mode, **({"include": include} if include else {}), **({"exclude": exclude} if exclude else {})}
    _print(c.request("PATCH", f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/repo-connections/{connection}", body), False)


@repos_app.command("settings")
def hosted_settings(key: Optional[str] = typer.Argument(None, help="One key, such as pr.fail_on (the pull-request gate). Default: every key."),
                    value: Optional[str] = typer.Option(None, "--set", help="Change the key: a JSON value such as '\"new_code\"', true or 20; null clears it."),
                    repo: Optional[int] = typer.Option(None, "--repo", help="A connected repository's id: its own values. Default: the organisation's."),
                    org: Optional[str] = typer.Option(None, "--org")) -> None:
    """Hosted scan settings in effect (pull-request gate, comment, check, budgets, ...), each with where its value comes from."""
    c, default_org = _login()
    from urllib.parse import quote
    url = f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/" + (f"repos/{repo}/settings" if repo is not None else "hosted-settings")
    if value is not None:
        if not key:
            raise typer.BadParameter("--set needs the key to change.")
        try:
            new = json.loads(value)
        except ValueError:
            new = value         # a bare word, such as new_code
        data = c.request("PATCH", url, {key: new})
    else:
        data = c.request("GET", url)
    effect = (data or {}).get("in_effect") or {}
    _print({key: effect.get(key)} if key else effect, True)


# --- MCP ----------------------------------------------------------------------------------------------------------------

MCP_TOOLS = [
    {"name": "project",
     "description": "The project this repository belongs to (a project may hold several repositories): its repositories, where "
                    "each table definition comes from (this repository, a sibling, inferred), and the open schema question.",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "project_update",
     "description": "Change the project: {add_repo}, {remove_repo}, {question, repo} or {question, "
                    "dismiss: true, why}, or a connection's watch mode {connection_id, watch: all|selected}. Needs a login.",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "add_repo": {"type": "string"}, "remove_repo": {"type": "string"},
         "question": {"type": "string"}, "repo": {"type": "string"},
         "dismiss": {"type": "boolean"}, "why": {"type": "string"}, "connection_id": {"type": "integer"},
         "watch": {"type": "string", "enum": ["all", "selected"]},
         "auto_link": {"type": "boolean", "description": "Organisation setting: add the repository that defines missing tables by itself."},
         "scan_unscanned": {"type": "boolean", "description": "Free scan of connected repositories never scanned."}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}},
]


def mcp_call(stage, name: str, args: dict) -> tuple[str, dict]:
    root = Path(stage.repo or ".").resolve()
    project = args.get("project") or None
    if name == "project":
        data = view(root, project)
        return json.dumps(data, default=str)[:20000], data
    c, org = _client()
    pname = _name(root, project)
    if args.get("watch"):
        from urllib.parse import quote
        data = c.request("PATCH", f"/api/v1/orgs/{quote(c.org_slug(org))}/repo-connections/{int(args['connection_id'])}",
                         {"watch": args["watch"]})
    elif "auto_link" in args:
        from urllib.parse import quote
        data = c.request("PATCH", f"/api/v1/orgs/{quote(c.org_slug(org))}/hosted-settings",
                         {"projects.auto_link_schema_repos": bool(args["auto_link"])})
    elif args.get("scan_unscanned"):
        from urllib.parse import quote
        data = c.request("POST", f"/api/v1/orgs/{quote(c.org_slug(org))}/repos/scan-unscanned", {})
    elif args.get("add_repo"):
        data = c.project_call("POST", pname, "/repos", {"repo": args["add_repo"]}, org=org)
    elif args.get("remove_repo"):
        data = c.project_call("DELETE", pname, f"/repos/{args['remove_repo']}", org=org)
    elif args.get("question"):
        body = {"repo": args["repo"]} if args.get("repo") else {"dismiss": True, "why": str(args.get("why") or "")}
        data = c.project_call("POST", pname, f"/questions/{args['question']}/answer", body, org=org)
    else:
        raise ValueError("Say what to change: add_repo, remove_repo, question, or watch.")
    data = data if isinstance(data, dict) else {"result": data}
    return json.dumps(data, default=str)[:20000], data
