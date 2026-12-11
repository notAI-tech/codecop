"""The assist on the command line: `codecop check`, `codecop plan`, `codecop sandbox status|up|down`, `codecop asks`.

The same records and the same answers as the MCP tools (assist_mcp.py): one ask, two views.
"""

from __future__ import annotations

import json
from . import statedir
import sys
from pathlib import Path
from typing import List, Optional

import typer

from . import assist, assist_sandbox

# --hosted: the same ask answered on the server's warm sandbox, on the last full scan's data (assist_remote.py)
HOSTED = typer.Option(False, "--hosted", help="On the server: its warm sandbox on the last full scan's data (codecop login). Free.")
REPO = typer.Option(None, "--repo", help="With --hosted: the connected repository (id or name). Default: the scanned one.")
ORG = typer.Option(None, "--org", help="With --hosted: the organisation.")
ENGINE = typer.Option(None, "--engine", help="With --hosted: a database engine the last scan measured (default: the engine of --at or of the statement's tables, else its first).")

sandbox_app = typer.Typer(add_completion=False, no_args_is_help=True,
                          help="The warm sandbox the quick level of `codecop check` measures on (the last scan's tables).")


def _dirs(path: Path, out: Optional[Path]) -> tuple[Path, Path]:
    root = path.resolve()
    return root, (out or (statedir.default_out(root))).resolve()


def _repo(root: Path) -> Optional[Path]:
    return root if root.is_dir() else None


def _need(out_dir: Path) -> None:
    if not (out_dir / "findings.json").exists():
        print(f"No scan in {out_dir} (findings.json). Run `codecop scan` first, or pass --out.", file=sys.stderr)
        raise typer.Exit(2)


def check(
    sql: Optional[str] = typer.Argument(None, help="The statement to check (one SELECT). Or give --at or --file."),
    path: Path = typer.Option(Path("."), "--path", help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
    at: Optional[str] = typer.Option(None, "--at", help="file:line, finding id or call-site id of a statement the scan found."),
    file: Optional[Path] = typer.Option(None, "--file", help="Read the statement from this file."),
    candidate: List[str] = typer.Option([], "--candidate", "--alt", help="An alternative statement to measure (repeatable)."),
    index: List[str] = typer.Option([], "--index", help="A CREATE INDEX to try with the statement as it is (repeatable)."),
    effort: Optional[str] = typer.Option(None, "--effort", help="instant | quick | auto (default: [assist] default_effort)."),
    wait: Optional[float] = typer.Option(None, "--wait", help="Seconds to wait for the quick result (0: return the id at once)."),
    as_json: bool = typer.Option(False, "--json", help="Print the ask record as JSON."),
    hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG, engine: Optional[str] = ENGINE,
) -> None:
    """Check one statement while you write it: schema, problem shapes, and (quick) measured alternatives on the warm sandbox.
    The verdict uses the product's states; nothing is better unless measured with the same rows. See docs/mcp.md."""
    root, out_dir = _dirs(path, out)
    text = file.read_text() if file else (sql or "")
    if not text and not at:
        print("Give the statement, --file or --at.", file=sys.stderr)
        raise typer.Exit(2)
    if hosted:
        from . import assist_remote
        alts = [{"sql": c} for c in candidate] + ([{"sql": text, "setup": list(index), "note": "your index"}] if index else [])
        return assist_remote.ask("check", {"sql": text, "at": at, "candidates": alts, "effort": effort}, repo=repo,
                                 out_dir=out_dir, org=org, engine=engine, wait=wait, as_json=as_json)
    _need(out_dir)
    settings = assist.settings_of(assist.config_of(_repo(root)))
    cands: list = list(candidate)
    if index:
        cands.append({"sql": text, "setup": list(index), "note": "your index"})
    ctx = assist.Context(out_dir, _repo(root))
    try:
        rec = assist.check(ctx, sql=text, at=at or "", candidates=cands, effort=effort, wait_s=wait, settings=settings,
                           session="cli", ensure_sandbox=lambda: assist_sandbox.ensure(out_dir, _repo(root), settings))
    except ValueError as e:
        print(f"CodeCop: {e}", file=sys.stderr)
        raise typer.Exit(2)
    print(json.dumps(rec, indent=1, default=str) if as_json else assist.render(rec))


def plan(
    intent: Optional[str] = typer.Argument(None, help="The data you need, in words."),
    path: Path = typer.Option(Path("."), "--path", help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
    spec: Optional[Path] = typer.Option(None, "--spec", help="A JSON spec: {from, fields, filter: [{col, op}], sort: [{col, dir}], page: {size}}."),
    candidate: List[str] = typer.Option([], "--candidate", help="A statement you wrote (repeatable)."),
    writer: Optional[str] = typer.Option(None, "--writer", help="caller (you write candidates) | codecop (CodeCop's agent writes them)."),
    effort: Optional[str] = typer.Option(None, "--effort", help="instant | quick | auto."),
    wait: Optional[float] = typer.Option(None, "--wait", help="Seconds to wait for the quick result."),
    as_json: bool = typer.Option(False, "--json", help="Print the ask record as JSON."),
    hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG, engine: Optional[str] = ENGINE,
) -> None:
    """Plan a new query: what you need to write it well (tables, columns, indexes, sizes, access paths), or your candidates
    measured. --writer codecop lets CodeCop's agent write candidates (agent spend, an estimate)."""
    from . import assist_mcp, assist_plan
    root, out_dir = _dirs(path, out)
    spec_doc = json.loads(spec.read_text()) if spec else None
    if hosted:
        from . import assist_remote
        return assist_remote.ask("plan", {"intent": intent, "spec": spec_doc, "candidates": [{"sql": c} for c in candidate],
                                          "writer": writer, "effort": effort}, repo=repo, out_dir=out_dir, org=org, engine=engine,
                                 wait=wait, as_json=as_json)
    _need(out_dir)
    settings = assist.settings_of(assist.config_of(_repo(root)))
    ctx = assist.Context(out_dir, _repo(root))
    try:
        rec = assist_plan.plan(ctx, intent=intent or "", spec=spec_doc, candidates=list(candidate), writer=writer, effort=effort,
                               wait_s=wait, settings=settings, session="cli",
                               ensure_sandbox=lambda: assist_sandbox.ensure(out_dir, _repo(root), settings), spend={"usd": 0.0})
    except ValueError as e:
        print(f"CodeCop: {e}", file=sys.stderr)
        raise typer.Exit(2)
    print(json.dumps(rec, indent=1, default=str) if as_json else assist_mcp.render_plan(rec))


def asks(
    ask_id: Optional[str] = typer.Argument(None, help="An ask id: show it. None: list the asks."),
    path: Path = typer.Option(Path("."), "--path", help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
    wait: float = typer.Option(0.0, "--wait", help="Seconds to wait for a queued or running ask."),
    cancel: bool = typer.Option(False, "--cancel", help="Cancel the ask."),
    limit: int = typer.Option(20, "--limit", help="How many asks to list."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
    hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG,
) -> None:
    """The asks of this out dir (check_query, plan_query, `codecop check`): list, show one, wait for it, cancel it.
    --hosted: the organisation's asks on the server."""
    from . import assist_mcp
    root, out_dir = _dirs(path, out)
    if hosted:
        from . import assist_remote
        return assist_remote.asks(ask_id, wait=wait, cancel=cancel, limit=limit, repo=repo, out_dir=out_dir, org=org, as_json=as_json)
    sess = assist_mcp.Session(out_dir, _repo(root))
    sess.id = ""
    args: dict = {"id": ask_id or "", "wait_s": wait, "cancel": cancel, "limit": limit, "all_sessions": True}
    try:
        text, data = assist_mcp.result(sess, args, sess.settings())
    except ValueError as e:
        print(f"CodeCop: {e}", file=sys.stderr)
        raise typer.Exit(2)
    print(json.dumps(data, indent=1, default=str) if as_json else text)


@sandbox_app.command("status")
def sandbox_status(path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
                   out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
                   as_json: bool = typer.Option(False, "--json"),
                   hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG, engine: Optional[str] = ENGINE) -> None:
    """Whether the sandbox is warm, which tables are loaded at which scale, what is still warming, when it stops."""
    from . import assist_mcp
    root, out_dir = _dirs(path, out)
    if hosted:
        return __import__(f"{__package__}.assist_remote", fromlist=["sandbox"]).sandbox(
            "status", repo=repo, out_dir=out_dir, org=org, engine=engine, as_json=as_json)
    st = assist_sandbox.status(out_dir)
    print(json.dumps(st, indent=1) if as_json else assist_mcp.render_sandbox(st))


@sandbox_app.command("up")
def sandbox_up(path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
               out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
               wait: float = typer.Option(0.0, "--wait", help="Seconds to wait until it is warm."),
               as_json: bool = typer.Option(False, "--json"),
               hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG, engine: Optional[str] = ENGINE) -> None:
    """Start the warm sandbox from the last scan's stored tables (it stops itself after [assist] sandbox_idle_s idle).
    --hosted: on the runner holding the last full scan (free; one running job until it idles out)."""
    from . import assist_mcp
    root, out_dir = _dirs(path, out)
    if hosted:
        return __import__(f"{__package__}.assist_remote", fromlist=["sandbox"]).sandbox(
            "up", repo=repo, out_dir=out_dir, org=org, engine=engine, as_json=as_json)
    _need(out_dir)
    st = assist_sandbox.up(out_dir, _repo(root), wait)
    print(json.dumps(st, indent=1) if as_json else assist_mcp.render_sandbox(st))


@sandbox_app.command("down")
def sandbox_down(path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
                 out: Optional[Path] = typer.Option(None, "--out", help="The scan's out dir. Default: its out dir in CodeCop's state dir, outside the repository"),
                 as_json: bool = typer.Option(False, "--json"),
                 hosted: bool = HOSTED, repo: Optional[str] = REPO, org: Optional[str] = ORG, engine: Optional[str] = ENGINE) -> None:
    """Stop the warm sandbox and remove its container and volume. --hosted: stop the server's (asks not yet taken are cancelled)."""
    from . import assist_mcp
    root, out_dir = _dirs(path, out)
    if hosted:
        return __import__(f"{__package__}.assist_remote", fromlist=["sandbox"]).sandbox(
            "down", repo=repo, out_dir=out_dir, org=org, engine=engine, as_json=as_json)
    st = assist_sandbox.down(out_dir)
    print(json.dumps(st, indent=1) if as_json else assist_mcp.render_sandbox(st)
          + ("\nA container is still there: remove it with the runtime (its name is above)." if st.get("container_left") else ""))


def register(app) -> None:
    app.command("check")(check)
    app.command("plan")(plan)
    app.command("asks")(asks)
    app.add_typer(sandbox_app, name="sandbox")
    __import__(f"{__package__}.assist_serve", fromlist=["register"]).register(app)     # codecop assist serve (a runner's job)
