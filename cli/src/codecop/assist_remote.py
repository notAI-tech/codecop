"""`codecop check|plan|asks|sandbox ... --hosted`: the same asks, answered on the server.

The server's warm sandbox runs on the runner that holds the repository's last full scan of its default branch, and
answers with the same ask record (schemas/ask.schema.json) the local commands write, so it is drawn the same way. Only the
command's arguments go to the server: nothing from the out dir is sent. The repository is --repo (id or name), else the
one the local out dir's inventory names. Free: no agent; a warm sandbox takes one running job of the organisation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from . import assist
from .managecli import _call, _items, _say


def repo_of(repo: Optional[str], out_dir: Optional[Path], org: Optional[str]) -> int:
    """A connected repository's id: --repo as an id or a name, else the out dir's repository name."""
    from .mcpremote import project_of
    name = (repo or "").strip() or (project_of(out_dir) if out_dir is not None else None) or ""
    if name.isdigit():
        return int(name)
    if not name:
        _say("Which repository? Pass --repo (its id or name: `codecop repos list`), or run from a scanned checkout.")
        raise typer.Exit(2)
    low = name.lower()
    hits = [r for r in _items(_call("GET", "/repos", org=org))
            if low in ((r.get("name") or "").lower(), (r.get("full_name") or "").lower())
            or (r.get("full_name") or "").lower().endswith("/" + low)]
    if len(hits) != 1:
        _say(f"{len(hits)} connected repositories match {name!r}: pass --repo with its id (`codecop repos list`).")
        raise typer.Exit(2)
    return int(hits[0]["id"])


def text(ask: dict) -> str:
    """The record as the local commands draw it, then where it stands on the server."""
    from . import assist_mcp
    rec = ask.get("record")
    lines = []
    if rec:
        lines.append(assist_mcp.render_plan(rec) if ask.get("kind") == "plan" else assist.render(rec))
    else:
        lines.append(f"{ask['id']}: {ask.get('state')} (no answer yet)")
    sb = ask.get("sandbox") or {}
    where = f"hosted · {ask.get('repo', {}).get('full_name') or ''} · {ask.get('state')}"
    if sb:
        where += f" · sandbox {sb.get('state')}" + (f" {sb.get('tables_loaded')}/{sb.get('tables_total')} tables" if sb.get("tables_total") else "")
    lines.append(where)
    if ask.get("reason") and ask.get("state") in ("failed", "cancelled"):
        lines.append(f"{ask['state']}: {ask['reason']}")
    if not ask.get("final"):
        lines.append(f"Not final: `codecop asks {ask['id']} --hosted --wait 30`.")
    return "\n".join(lines)


def _show(data: dict, as_json: bool, render) -> None:
    if as_json:
        print(json.dumps(data, indent=1, default=str))
    else:
        _say(render(data))


def ask(kind: str, inputs: dict, *, repo: Optional[str], out_dir: Optional[Path], org: Optional[str], engine: Optional[str],
        wait: Optional[float], as_json: bool) -> None:
    body = {"kind": kind, "repo": repo_of(repo, out_dir, org), "via": "cli",
            **{k: v for k, v in inputs.items() if v not in (None, "", [])}}
    if engine:
        body["engine"] = engine
    if wait is not None:
        body["wait_s"] = wait
    _show(_call("POST", "/asks", body, org), as_json, text)


def asks(ask_id: Optional[str], *, wait: float, cancel: bool, limit: int, repo: Optional[str], out_dir: Optional[Path],
         org: Optional[str], as_json: bool) -> None:
    if ask_id and cancel:
        _show(_call("POST", f"/asks/{ask_id}/cancel", org=org), as_json, text)
    elif ask_id:
        _show(_call("GET", f"/asks/{ask_id}", org=org, query={"wait_s": wait or None}), as_json, text)
    else:
        from .mcpremote import project_of
        named = repo or (project_of(out_dir) if out_dir is not None else None)
        query = {"limit": limit, "repo": repo_of(named, None, org) if named else None}
        got = _call("GET", "/asks", org=org, query=query)
        _show(got, as_json, lambda d: "\n".join(
            [f"{len(_items(d))} hosted ask(s), newest first:"]
            + [f"- {a['id']} {a['kind']} {a['state']} {((a.get('record') or {}).get('verdict') or {}).get('words') or ''} "
               f"{a.get('repo', {}).get('full_name') or ''} {a.get('created_at') or ''}" for a in _items(d)]
            + ["Show one: codecop asks ID --hosted."]))


def sandbox_text(s: dict) -> str:
    view = s.get("sandbox") or {}
    out = [f"Hosted sandbox of {(s.get('repo') or {}).get('full_name')} ({s.get('engine') or '-'}): {s.get('state')}"
           + (f"; {view.get('tables_loaded')}/{view.get('tables_total')} tables loaded" if view.get("tables_total") else "")]
    if s.get("reason"):
        out.append(s["reason"])
    if view.get("warming"):
        out.append("Still warming: " + ", ".join(view["warming"][:30]))
    if view.get("error"):
        out.append(f"Error: {view['error']}")
    scan = s.get("scan") or {}
    if scan:
        runner = scan.get("runner") or {}
        out.append(f"Data: the scan of {str(scan.get('head_sha') or '')[:7]} (job {scan.get('job_id')}); its runner "
                   + ("is available." if runner.get("available") else "is NOT available."))
    return "\n".join(out)


def sandbox(action: str, *, repo: Optional[str], out_dir: Optional[Path], org: Optional[str], engine: Optional[str],
            as_json: bool) -> None:
    rid = repo_of(repo, out_dir, org)
    path = f"/repos/{rid}/sandbox" + {"status": "", "up": "/start", "down": "/stop"}[action]
    _show(_call("GET" if action == "status" else "POST", path, org=org, query={"engine": engine}), as_json, sandbox_text)
