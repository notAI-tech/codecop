"""`codecop prove list | run | skip | approve | status | push`: what a change must prove, and its proof (proofs/__init__.py).

    codecop prove list [--base REF] [--json] [--ids]     the checks and the questions of this change, and what is recorded
    codecop prove run ITEM [--state S] [--file PATH]     CodeCop runs a row, or your recording is attached (Claimed)
    codecop prove run ITEM --answer JSON --found F --because TEXT   answer a question (or a query row's timings) in its form
    codecop prove run ITEM --found F --because TEXT      say what checking it led to (nothing, fixed, left); never proof
    codecop prove skip ITEM --reason TEXT                skip a row with the reason (it reads Skipped and counts as done)
    codecop prove approve ITEM --reason TEXT [--user-confirmed]   approve a row instead of proving it (never proof)
    codecop prove status                                 the counts
    codecop prove push [--pr N]                          send the list, its records and their recordings to the server (push.py)
    codecop prove hosted [--pr N | --branch B]           the list the server holds for a pushed change, with its blockers
    codecop prove answer BLOCKER --change ID --runner | --not-needed --reason TEXT      a person's answer to a blocker

`codecop prove [PATH] --out DIR [--lead H1]` is still the lead prover of a scan (provecli.py): anything after `prove`
that is not one of the words above goes to it.

[prove] in codecop.toml: base, check_again (true/false), agent_pick (true/false: your coding agent picks the questions,
read-only, inside the repository; default: on when one is installed), agent_pick_max_usd (2.0 a change), required (the
asks that fail the pull-request check unanswered when proof is required), scratch_globs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from . import rules

console = Console()
err = Console(stderr=True)


class _Group(TyperGroup):
    """`prove <word>` for the four commands; anything else is the lead prover's arguments, as before."""

    def parse_args(self, ctx, args):
        if args and args[0] not in self.commands and args[0] not in ("--help", "-h"):
            args = ["leads", *args]
        return super().parse_args(ctx, args)


prove_app = typer.Typer(cls=_Group, add_completion=False, no_args_is_help=True,
                        help="What a change must prove, and its proof: list, run, skip, approve, status (local); push sends them to the server. "
                             "(`codecop prove [PATH] --out DIR --lead H1` is the lead prover of a scan.)")

REPO = typer.Option(Path("."), "--repo", help="The repository (a git checkout). Default: this directory.")
BASE = typer.Option(None, "--base", help="The base the change is read against. Default: [prove] base, else origin/HEAD, "
                    "origin/main, origin/master, main, master.")
HEAD = typer.Option(None, "--head", help="A commit instead of the working tree; it must be the commit checked out.")


FOUND = typer.Option(None, "--found", help="What checking it led to: nothing, fixed or left. Alone (no --file): recorded as what "
                     "the agent says, never proof; any known state, or a path:symbol not listed.")
BECAUSE = typer.Option(None, "--because", help="One line: the problem found. Required unless --found nothing.")


def _fail(e: Exception) -> None:
    err.print(f"codecop: {e}", markup=False, highlight=False)
    raise typer.Exit(2)


def _evidence(p: dict) -> str:
    ev = p.get("evidence") or {}
    if p["status"] in ("missing", "blocked", "approved", "not_checked", "not_needed"):
        return "–"
    if ev.get("ask"):
        return str(ev["ask"])
    if ev.get("file"):
        return Path(str(ev["file"].get("path") or "")).name
    if ev.get("lines"):
        ln = ev["lines"][0]
        return f"{ln.get('file')}:{ln.get('line')}" + (f" +{len(ev['lines']) - 1}" if len(ev["lines"]) > 1 else "")
    return "–"


def _result(p: dict) -> str:
    w = p.get("words") or rules.WORDS[p["status"]]
    if p["status"] == "shown" and p.get("basis") == "read":
        w += " · read in the code"
    if p["status"] == "claimed":
        w += f" · {p.get('by') or 'agent'}'s recording"
    if p["status"] in ("approved", "not_needed"):
        w += " · " + ("a person" if p.get("by") == "person" or p["status"] == "not_needed" else "the agent says its user confirmed")
    tail = p.get("reason") if p["status"] in ("blocked", "approved", "not_needed") else p.get("why") if p["status"] in ("stale", "not_checked") else p.get("result")
    return w + (f": {tail}" if tail else "")


def table(doc: dict, ids: bool = False) -> Table:
    """The checks: one line per state, so a state and its result stay side by side. Ids only with --ids."""
    from . import items as IT
    from rich import box
    t = Table(title=None, box=box.SIMPLE_HEAD, show_lines=False, pad_edge=False, expand=True)
    for name, ratio in (("Check", 6), ("Kind", 2), ("Must show", 4), ("Evidence", 3), ("Result", 7)):
        t.add_column(name, ratio=ratio, overflow="fold", no_wrap=name == "Kind")
    for it in doc["items"]:
        if it["kind"] == "check":
            continue
        rows = it["proof"]
        same = len({(p["status"], p.get("record")) for p in rows}) == 1 and rows[0]["status"] in ("missing", "blocked", "approved", "not_checked", "not_needed")
        name = f"{it['what']}\n[dim]{it['where']}" + (f"  {it['id']}" if ids else "") + "[/dim]" + (f"\n[dim]{rules.OPTIONAL}[/dim]" if it.get("optional") else "")
        calls = (it.get("detail") or {}).get("calls")
        if calls:
            name += "\n[dim]calls changed: " + ", ".join(calls[:4]) + (f" and {len(calls) - 4} more" if len(calls) > 4 else "") + "[/dim]"
        if it.get("figures"):       # the agent's sizes and CodeCop's limit from them
            f = it["figures"]
            name += "\n" + rules.figures_words(f["figures"], f.get("cross"), f.get("limit"), (it.get("detail") or {}).get("limit"))
        elif (it.get("detail") or {}).get("limit"):
            from . import limits
            name += "\n[dim]" + limits.spec_line(it["detail"]["limit"]) + "[/dim]"
        if (it.get("detail") or {}).get("load"):
            name += "\n" + it["detail"]["load"]
        for x in it.get("said") or []:      # what the agent said checking it led to: never proof
            name += "\n" + (f"{x['state']}: " if x.get("state") else "") + x["words"] + ("" if x.get("asked") else f" ({rules.OWN_WORDS})") \
                + (f" [yellow]({x['flag']})[/yellow]" if x.get("flag") else "")
        if same:
            t.add_row(name, IT.KIND_WORDS[it["kind"]], " · ".join(it["must_show"]), _evidence(rows[0]), _result(rows[0]))
            continue
        for i, p in enumerate(rows):
            t.add_row(name if i == 0 else "", IT.KIND_WORDS[it["kind"]] if i == 0 else "", p["state"], _evidence(p), _result(p))
    return t


def question_lines(doc: dict, ids: bool = False) -> list[str]:
    """The questions: who picked them, then per question what is asked, where, why, the cost, the answer form (labels),
    who wrote the words, the row's words (and the answer when there is one)."""
    rows = [it for it in doc["items"] if it["kind"] == "check"]
    meta = doc.get("check_again") or {}
    if not rows and not meta.get("of"):
        return []
    out = [f"Questions ({len(rows)} asked of {meta.get('of', len(rows))} possible · {meta.get('words') or ''}):"]
    if not rows:
        out.append("  nothing to ask: " + ("your agent dropped every possible question" if meta.get("picked_by") == "agent" else "CodeCop's model dropped every possible question" if meta.get("picked_by") == "model" else "none scored high enough"))
    for i, it in enumerate(rows, 1):
        d = it.get("detail") or {}
        p = (it.get("proof") or [{}])[0]
        out.append(f"  {i}. [{rules.CHECK_WORDS.get(it.get('check') or '', 'Question')}] {it['where']}" + (f"  {it['id']}" if ids else "")
                   + ("  Required" if it.get("required") else f"  {rules.OPTIONAL}" if it.get("optional") else ""))
        out.append(f"     {it['what']}")
        out.append(f"     Why: {d.get('sharp_why') or d.get('why') or ''}")
        out.append(f"     Cost: {d.get('cost') or ''} · {d.get('source') or rules.SOURCE_RULE}")
        out.append("     Answer with: " + "; ".join(f"{rules.label(k)} ({v})" for k, v in (d.get("form") or {}).items()))
        res = rules.result_of(it)
        out.append(f"     {it['words']}" + (f" · {res}" if res else ""))
        ans = (p.get("evidence") or {}).get("answer")
        if ans:
            out.append("     Answer: " + "; ".join(f"{rules.label(k)}: {v}" for k, v in ans.items()))
        for x in it.get("said") or []:
            out.append(f"     {x['words']}" + (f" ({x['flag']})" if x.get("flag") else ""))
    if rows:
        out.append("  Answer each: codecop prove run <id> --answer '<JSON in its form>' --found <nothing|fixed|left> --because '<one line>'."
                   " Run it where you can; where you cannot, say ran: no with the file:line you read. Do not invent numbers.")
    return out


def show(doc: dict, notes: bool = False, ids: bool = False) -> None:
    ch = doc["change"]
    console.print(f"What this change must prove: {doc['repository']}, {ch['head'][:12]} against {ch['base_ref']} ({ch['base'][:12]})"
                  + (", uncommitted edits included" if ch["dirty"] and ch["head"] == "working tree" else ""), markup=False, highlight=False)
    c = doc["coverage"]
    if doc["items"]:
        console.print(" · ".join(x for x in (rules.count_line(c["proof"]), rules.agent_line(c.get("agent") or {})) if x), markup=False, highlight=False)
    if any(it["kind"] != "check" for it in doc["items"]):
        console.print("Checks", markup=False, highlight=False)
        console.print(table(doc, ids))
    for line in question_lines(doc, ids):
        console.print(line, markup=False, highlight=False)
    if not doc["items"]:
        console.print(doc.get("said") or "Nothing to prove.", markup=False, highlight=False)
    for x in doc.get("own") or []:
        console.print(f"{rules.OWN_WORDS}: {x.get('where') or x.get('item')}" + (f" ({x['state']})" if x.get("state") else "")
                      + f": {x['words']}" + (f" ({x['flag']})" if x.get("flag") else ""), markup=False, highlight=False)
    if doc["items"]:
        console.print(c["line"], markup=False, highlight=False)
    if c.get("other_code"):
        console.print("[dim]--all lists the other changed functions as rows.[/dim]")
    from . import advice
    for hint in advice.lines(doc):
        console.print(hint, markup=False, highlight=False)
    if doc.get("hints"):        # optional checks for the agent, not rows
        console.print("Also worth a look (not rows):\n" + "\n".join(f"  - {h}" for h in doc["hints"]), markup=False, highlight=False)
    if notes:
        for n in c["notes"]:
            console.print(f"  {n}", markup=False, highlight=False)
        for f in ch["files"]:
            if not f["read"]:
                console.print(f"  not read: {f['path']} ({f.get('why') or f['class']})", markup=False, highlight=False)
    elif c["notes"] or any(not f["read"] for f in ch["files"]):
        console.print("[dim]--notes lists what was not read or not listed, and why.[/dim]")


@prove_app.command("list")
def list_cmd(repo: Path = REPO, base: Optional[str] = BASE, head: Optional[str] = HEAD,
             as_json: bool = typer.Option(False, "--json", help="The list as JSON."),
             notes: bool = typer.Option(False, "--notes", help="Also what was not read or not listed, and why."),
             ids: bool = typer.Option(False, "--ids", help="Show each row's id (what `prove run` takes; --json has them too)."),
             every: bool = typer.Option(False, "--all", help="Also list every other changed function as a row (default: one "
                                        "count in the coverage line; no rule checks them).")) -> None:
    """The checks (changed screens, queries, loops, model calls) and the questions of this change, and what is recorded
    for each. Reads the changed files; your coding agent may pick the questions ([prove] agent_pick)."""
    from . import change, what_to_prove
    try:
        doc = what_to_prove(repo, base, head, every)
    except change.ChangeError as e:
        _fail(e)
    if as_json:
        print(json.dumps(doc, ensure_ascii=False, default=str))
        return
    show(doc, notes, ids)


@prove_app.command("run")
def run_cmd(item: str = typer.Argument(..., help="The row: its id (or the start of it), or its file:line."),
            state: Optional[str] = typer.Option(None, "--state", help="One state of the row. Default: every state CodeCop can run itself."),
            file: Optional[Path] = typer.Option(None, "--file", help="A recording you made (GIF, PNG, WebM, MP4) to attach: it counts as Claimed. "
                                                "Kept on this machine, never uploaded."),
            by: str = typer.Option("agent", "--by", help="Who attached it: agent or person."),
            found: Optional[str] = FOUND, because: Optional[str] = BECAUSE,
            answer: Optional[str] = typer.Option(None, "--answer", help="A question's answer: a JSON object in its form; for a new or "
                                                 "edited query row, the sizes you measured {grows, statement: prepared|literal, command, sizes: "
                                                 "[{size, rows: {table: n}, data, runs, p50_ms, p95_ms, rows_returned, result_bytes, "
                                                 "temp_bytes, plan}]}: CodeCop computes the limit. With --found and --because."),
            repo: Path = REPO, base: Optional[str] = BASE, head: Optional[str] = HEAD,
            as_json: bool = typer.Option(False, "--json")) -> None:
    """Prove one row. A query is measured in the sandbox (podman or docker), a model call and a loop's bound are read from
    the code, a screen takes your recording. When CodeCop cannot prove it here, it says what is missing. --answer: a
    question (or a query's sizes) answered in its form. --found and --because alone: what checking it led to; never proof."""
    obj = None
    if answer is not None:
        try:
            obj = json.loads(answer)
        except ValueError as e:
            _fail(ValueError(f"--answer is a JSON object: {e}"))
    _prove(repo, item, state, file, None, base, head, by, as_json, found=found, because=because, answer=obj)


@prove_app.command("skip")
def skip_cmd(item: str = typer.Argument(..., help="The row: its id (or the start of it), or its file:line."),
             reason: str = typer.Option(..., "--reason", help="Why you are not doing it: it does not apply, or you could not run it."),
             state: Optional[str] = typer.Option(None, "--state", help="One state of the row. Default: the whole row."),
             by: str = typer.Option("agent", "--by", help="Who records it: agent or person."),
             repo: Path = REPO, base: Optional[str] = BASE, head: Optional[str] = HEAD,
             as_json: bool = typer.Option(False, "--json")) -> None:
    """Skip a row with the reason. It reads Skipped and counts as done, never as proven; a Required answer stays open
    until a person approves the skip."""
    _prove(repo, item, state, None, reason, base, head, by, as_json)


@prove_app.command("approve")
def approve_cmd(item: str = typer.Argument(..., help="The row: its id (or the start of it), or its file:line."),
                reason: str = typer.Option(..., "--reason", help="Why the row is fine without proof."),
                user_confirmed: bool = typer.Option(False, "--user-confirmed", help="An agent: your user said yes when you asked. "
                                                    "CodeCop takes your word; ask first."),
                state: Optional[str] = typer.Option(None, "--state", help="One state of the row. Default: the whole row."),
                by: str = typer.Option("agent", "--by", help="Who approves: agent (needs --user-confirmed) or person."),
                found: Optional[str] = FOUND, because: Optional[str] = BECAUSE,
                repo: Path = REPO, base: Optional[str] = BASE, head: Optional[str] = HEAD,
                as_json: bool = typer.Option(False, "--json")) -> None:
    """Approve a row instead of proving it, with the reason. It reads Approved, with who and why: never proven, and
    counted apart. It goes stale when the item changes, and a later proof replaces it."""
    _prove(repo, item, state, None, None, base, head, by, as_json, approved=reason, user_confirmed=user_confirmed, found=found, because=because)


def _prove(repo, item, state, file, skip, base, head, by, as_json, approved=None, user_confirmed=False, found=None, because=None,
           answer=None) -> None:
    from . import change, prove, run
    try:
        got = prove(repo, item, state, file, skip, base=base, head=head, by=by, approved=approved, user_confirmed=user_confirmed,
                    found=found, because=because, answer=answer)
    except (change.ChangeError, run.ProveError, ValueError) as e:
        _fail(e)
    if as_json:
        print(json.dumps(got, ensure_ascii=False, default=str))
    else:
        it = got["item"]
        console.print(f"{it['what']}  ({it['where']})", markup=False, highlight=False)
        console.print(got["answer"], markup=False, highlight=False)
        console.print(f"Row: {it['words']}" + (f" · {rules.OPTIONAL}" if it.get("optional") else ""), markup=False, highlight=False)
    if got["cannot"] and not got["recorded"]:
        raise typer.Exit(1)


@prove_app.command("status")
def status_cmd(repo: Path = REPO, base: Optional[str] = BASE, head: Optional[str] = HEAD, as_json: bool = typer.Option(False, "--json")) -> None:
    """The counts, in rows: N of M done · A approved · K open, and what the agent fixed and left."""
    from . import change, status
    try:
        s = status(repo, base, head)
    except change.ChangeError as e:
        _fail(e)
    if as_json:
        print(json.dumps(s, ensure_ascii=False))
        return
    if not s["items"]:
        console.print(s.get("said") or "Nothing to prove.", markup=False, highlight=False)
        return
    console.print(" · ".join(x for x in (s["count_line"], s["agent_line"]) if x), markup=False, highlight=False)
    console.print(s["line"], markup=False, highlight=False)


@prove_app.command("push")
def push_cmd(repo: Path = REPO, base: Optional[str] = BASE,
             pr: Optional[int] = typer.Option(None, "--pr", help="The pull request this change is. Default: the change is named by its branch."),
             branch: Optional[str] = typer.Option(None, "--branch", help="The branch name. Default: the branch checked out."),
             name: Optional[str] = typer.Option(None, "--name", help="The connected repository on the server (id, name or owner/name). "
                                                "Default: the checkout's origin."),
             agent: str = typer.Option("", "--agent", help="The coding agent's name, shown beside the change."),
             allow_dirty: bool = typer.Option(False, "--allow-dirty", help="Send a list made with uncommitted edits (it is marked so)."),
             dry_run: bool = typer.Option(False, "--dry-run", help="Print what would be sent; send nothing."),
             org: Optional[str] = typer.Option(None, "--org"), server: Optional[str] = typer.Option(None, "--server"),
             as_json: bool = typer.Option(False, "--json")) -> None:
    """Send this change's list, its records and the recordings they cite to the CodeCop server, for the commit checked
    out. Sent: each item's id, kind, place, name, states and fingerprint; the records; the cited recordings. Not sent:
    statement text or any code beyond the lines a record already cites. Nothing is measured or recorded by a push.
    A row this machine ran reads Claimed on the server (it cannot check a run made elsewhere) until CodeCop's runner
    runs it in the change's check."""
    from . import change, push, what_to_prove
    root = repo.resolve()
    try:
        doc = what_to_prove(root, base, None)
        name = name or push.remote_name(root) or root.name
        branch = branch or push.branch_of(root)
    except change.ChangeError as e:
        _fail(e)
    if not branch and pr is None:
        _fail(ValueError("no branch is checked out (a detached commit): pass --branch or --pr so the server knows which change this is"))
    if doc["change"]["dirty"] and not allow_dirty:
        _fail(ValueError("the working tree has uncommitted edits, so the list is not the list of a commit: commit first, or pass "
                         "--allow-dirty to send it marked as made with uncommitted edits"))
    client = slug = None
    if not dry_run:
        from .. import client as api
        url = api.server_url(server)
        token = api.load_token(url)
        if not token:
            _fail(ValueError("not signed in: run `codecop login` (or set CODECOP_TOKEN to a token with the `runs:write` scope)"))
        client = api.Client(url, token)
        try:
            from ..cicmd import org_of
            slug = org_of(client, org or api.org_setting(api.load_settings()))
        except (api.ApiError, typer.BadParameter) as e:
            _fail(e)
    try:
        got = push.push(client, slug or "", root, doc, repo=name, branch=branch, pr_number=pr, agent=agent, dry_run=dry_run)
    except push.PushError as e:
        if "connected repositories match" in str(e):
            e = push.PushError(f"{e} Name it with --name (its id or name on the server: `codecop repos list`).")
        _fail(e)
    if as_json:
        print(json.dumps(got, ensure_ascii=False, default=str))
        return
    what = f"{got['sent']['items']} item{'s' if got['sent']['items'] != 1 else ''}, {got['sent']['records']} record{'s' if got['sent']['records'] != 1 else ''}"
    where = f"{name}, " + (f"pull request #{pr}" if pr is not None else f"branch {branch}") + f" at {doc['change']['commit'][:12]}"
    if dry_run:
        console.print(f"Would send for {where}: {what}, {len(got['files'])} recording{'s' if len(got['files']) != 1 else ''} at most "
                      "(only those the server does not hold). Nothing was sent.", markup=False, highlight=False)
    else:
        t = got["table"]
        sent = [f for f in got["files"] if f["sent"]]
        console.print(f"Sent for {where}: {what}" + (f", {len(sent)} recording{'s' if len(sent) != 1 else ''} "
                                                     f"({sum(f['bytes'] for f in sent) / 1e6:.2f} MB)" if sent else "") + ".", markup=False, highlight=False)
        console.print(t["coverage"]["line"], markup=False, highlight=False)
    for f in got["files"]:
        if not f["sent"] and not dry_run:
            err.print(f"codecop: recording {f['name'] or f['sha256'][:12]} was not sent ({f.get('why')}): its row reads stale on the server",
                      markup=False, highlight=False)
    if not dry_run and any(not f["sent"] for f in got["files"]):
        raise typer.Exit(1)


@prove_app.command("hosted")
def hosted_cmd(repo: Path = REPO, pr: Optional[int] = typer.Option(None, "--pr", help="The pull request."),
               branch: Optional[str] = typer.Option(None, "--branch", help="The branch. Default: the branch checked out."),
               name: Optional[str] = typer.Option(None, "--name", help="The connected repository on the server. Default: the checkout's origin."),
               org: Optional[str] = typer.Option(None, "--org"), as_json: bool = typer.Option(False, "--json")) -> None:
    """The list the server holds for a pushed change: its rows, the counts, and its blockers with their ids."""
    from ..managecli import _call, _items
    from . import push
    root = repo.resolve()
    name = name or push.remote_name(root) or root.name
    branch = branch or (push.branch_of(root) if pr is None else None)
    found = _items(_call("GET", "/proofs", org=org, query={"repo": name, "pr_number": pr, "ref": branch if pr is None else None, "limit": 1}))
    if not found:
        console.print("The server holds no list for this change. Nothing was looked at there, so this is not \"nothing to prove\": "
                      "`codecop prove push` sends it.", markup=False, highlight=False)
        raise typer.Exit(1)
    t = _call("GET", f"/proofs/{found[0]['id']}", org=org)
    if as_json:
        print(json.dumps(t, ensure_ascii=False, default=str))
        return
    ch = t["change"]
    console.print(f"Change {t['id']}: {t['repo']['full_name']}, " + (f"pull request #{ch['pr_number']}" if ch.get("pr_number") is not None else f"branch {ch['branch']}")
                  + f" at {str(ch.get('head') or '')[:12]}", markup=False, highlight=False)
    for it in t["items"]:
        console.print(f"  {it['id']}  {it['what']}  ({it['where']}): {it['words']}", markup=False, highlight=False)
    console.print(t["coverage"]["line"], markup=False, highlight=False)
    for b in t["blockers"]:
        res = b.get("resolution") or {}
        console.print(f"  blocker {b['id']} on {b['item']}" + (f" ({b['state']})" if b.get("state") else "") + f": {b['reason']}"
                      + (f"  [{res['action']}: {res.get('why') or ''}]" if res else "  [waits for a person]" if b["current"] else "  [no longer stands]"),
                      markup=False, highlight=False)


@prove_app.command("answer")
def answer_cmd(blocker: str = typer.Argument(..., help="The blocker's id (blk_…), from `codecop prove hosted`."),
               change: int = typer.Option(..., "--change", help="The change's id, from `codecop prove hosted`."),
               runner: bool = typer.Option(False, "--runner", help="Try the row on CodeCop's runner."),
               not_needed: bool = typer.Option(False, "--not-needed", help="The row needs no proof; say why with --reason."),
               reason: str = typer.Option("", "--reason"), org: Optional[str] = typer.Option(None, "--org"),
               as_json: bool = typer.Option(False, "--json")) -> None:
    """A person's answer to a blocker on the server: try it on CodeCop's runner, or not needed with a reason."""
    from ..managecli import _call
    if runner == not_needed:
        _fail(ValueError("give one of --runner or --not-needed"))
    got = _call("POST", f"/proofs/{change}/blockers/{blocker}/resolve",
                {"action": "runner" if runner else "not_needed", "reason": reason, "via": "cli"}, org=org)
    if as_json:
        print(json.dumps({k: v for k, v in got.items() if k != "table"}, ensure_ascii=False, default=str))
        return
    console.print(got["said"], markup=False, highlight=False)
    console.print(got["table"]["coverage"]["line"], markup=False, highlight=False)


def register(app) -> None:
    from ..provecli import prove_cmd
    prove_app.command("leads", hidden=True, context_settings={"allow_extra_args": False})(prove_cmd)
    app.add_typer(prove_app, name="prove")
