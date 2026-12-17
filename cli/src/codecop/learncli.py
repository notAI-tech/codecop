"""`codecop learn`: the learnings store of a repository (learnings.py, docs/learnings.md).

    codecop learn                              the index (one line per entry, stale last) of the repository here
    codecop learn list PATH [--about ...]      the same for another path, filtered
    codecop learn show ID                      one entry with its history
    codecop learn add TEXT --about table:orders [--kind caveat] [--replaces ID]
    codecop learn expect TABLE --rows N        the rows a table holds in production (the profile step uses it)
    codecop learn expect --about entry:'POST /documents' --body-bytes 200k --max 10m [--ask Q-41c2]
                                               an expected size or rate (the loop and setup kinds measure at it)
    codecop learn questions [--json]           the open questions of the last scan, each with the command that answers it
    codecop learn edit ID --text ... --why ... a revision
    codecop learn retire|restore|keep|accept ID
    codecop learn upkeep [--dry-run]           the rule pass a scan runs at its end
"""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import learnings as L

learn_app = typer.Typer(add_completion=False, invoke_without_command=True,
                        help="Short, dated notes about this repository, each with its basis and source: written by scans, by "
                             "people and by coding agents; read by CodeCop's agent and by yours. Saved locally in SQLite by default.")
console = Console()
err = Console(stderr=True)

PATH_OPT = typer.Option(Path("."), "--path", "-C", help="The repository (default: here).")
OUT_OPT = typer.Option(None, "--out", help="The out dir of its scans (the confirmation state). Default: its out dir in CodeCop's state dir, outside the repository")


def _store(path: Path, out: Optional[Path]) -> L.Store:
    root = path.resolve()
    st = L.Store(root, (out or statedir.default_out(root)))
    if out is None:
        st = L.asked(st)
    if not st.settings["enabled"]:
        err.print("[yellow]Learnings are switched off for this repository ([learnings] enabled = false).[/yellow]")
        raise typer.Exit(1)
    return st


def _say(text: str) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _fail(e: Exception) -> None:
    err.print(f"[red]{e}[/red]", highlight=False)
    raise typer.Exit(2)


def _index(path: Path, out: Optional[Path], about: str, kind: str, status: str, q: str, as_json: bool, answers: bool,
           scope: str = "", basis: str = "", by: str = "") -> None:
    st = _store(path, out)
    entries = st.entries()
    shown = L.select(entries, about=about, kind=kind, status=status, q=q, scope=scope, basis=basis, by=by, root=st.root)
    if as_json:
        print(json.dumps({"dir": str(st.local.path.parent if st.local else st.dir), "counts": L.counts(entries), "entries": [L.to_doc(e) for e in shown],
                          "unreadable": [{"file": f, "why": w} for f, w in st.unreadable]}, indent=1, ensure_ascii=False))
        return
    title = "" if not (about or kind or status or q or scope or basis or by) else f"Learnings matching the filter: {len(shown)} of {len(entries)}"
    _say(L.index_text(shown if title else entries, st.settings, st.state(), title=title))
    for f, w in st.unreadable:
        err.print(f"[yellow]{st.dir / f} could not be read: {w}. It is kept as it is.[/yellow]", highlight=False)
    if answers:
        _answers(st, about)
    if not entries and not st.dir.exists():
        _say(f"No learnings yet in {st.local.path if st.local else st.dir}. A scan writes what it measured; `codecop learn add` adds yours.")


def _answers(st: L.Store, about: str) -> None:
    try:
        from . import learnanswers
    except ImportError:
        return
    rows = learnanswers.local(st, about)
    if rows:
        _say(f"Your answers (stored elsewhere, edited there): {len(rows)}")
        for r in rows:
            _say("  " + learnanswers.line(r))


@learn_app.callback()
def main(ctx: typer.Context,
         path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT,
         about: str = typer.Option("", "--about", help="Only entries about this: a table name or table:orders, or a path "
                                   "(entries on that file, its symbols and every parent directory)."),
         kind: str = typer.Option("", "--kind", help="where, caveat, decision, expect, gap or ruled_out."),
         scope: str = typer.Option("", "--scope", help="data or code."),
         basis: str = typer.Option("", "--basis", help="production, sandbox, user or claimed (claimed: waiting for a person)."),
         by: str = typer.Option("", "--by", help="person, agent or codecop."),
         status: str = typer.Option("", "--status", help="active, stale, retired or all (default: not retired)."),
         q: str = typer.Option("", "--q", help="Only entries whose text holds this."),
         as_json: bool = typer.Option(False, "--json", help="Print the entries as JSON."),
         answers: bool = typer.Option(False, "--answers", help="Also the answers stored elsewhere (heat entries of codecop.toml, "
                                      "and the console's after `codecop learn pull`).")) -> None:
    """With no command: the index of the repository's learnings."""
    if ctx.invoked_subcommand is None:
        _index(path, out, about, kind, status, q, as_json, answers, scope, basis, by)


@learn_app.command("list")
def list_cmd(path: Path = typer.Argument(Path("."), help="The repository."), out: Optional[Path] = OUT_OPT,
             about: str = typer.Option("", "--about"), kind: str = typer.Option("", "--kind"), status: str = typer.Option("", "--status"),
             q: str = typer.Option("", "--q"), as_json: bool = typer.Option(False, "--json"),
             answers: bool = typer.Option(False, "--answers"),
             scope: str = typer.Option("", "--scope", help="data or code."),
             basis: str = typer.Option("", "--basis", help="production, sandbox, user or claimed (claimed: waiting for a person)."),
             by: str = typer.Option("", "--by", help="person, agent or codecop."),
             ) -> None:
    """The index of a repository's learnings, filtered (newest first)."""
    _index(path, out, about, kind, status, q, as_json, answers, scope, basis, by)


@learn_app.command("show")
def show(eid: str = typer.Argument(..., metavar="ID"), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT,
         as_json: bool = typer.Option(False, "--json")) -> None:
    """One entry: text, basis, source, how often scans confirmed it, history, and its file."""
    st = _store(path, out)
    e = st.get(eid)
    if e is None:
        _fail(L.Refused(f"no learning {eid} in {st.dir}"))
    if as_json:
        print(json.dumps({**L.to_doc(e), "state": st.state_of(e["id"])}, indent=1, ensure_ascii=False))
        return
    _say(L.entry_text(e, st.state()))
    _say(f"file: {st.path_of(e['id'])}")


def _head(root) -> str:
    code, out = L._git(root, "rev-parse", "HEAD") if root else (1, "")
    return out.strip()[:40] if code == 0 else ""


def _saved(e: dict, notes: list[str]) -> None:
    _say(f"Saved {e['id']} [{e['basis']}] {L.about_text(e)}: {e['text']}" + (f" ({'; '.join(notes)})" if notes else ""))


@learn_app.command("add")
def add(text: str = typer.Argument(..., help="One paragraph, at most [learnings] max_text_chars characters."),
        about: list[str] = typer.Option([], "--about", help="table:orders, file:api/search.py, statement:<hash>, finding:<id>, "
                                         "entry:'POST /api/x', engine:postgres, dir:src/billing, symbol:src/x.py#name, area:auth. "
                                         "Repeatable, up to 3. None: the repository."),
        kind: str = typer.Option("caveat", "--kind", help="where, caveat, decision, expect, gap or ruled_out."),
        title: str = typer.Option("", "--title", help="One line (required for a code learning: about a file:, dir:, symbol: or area:)."),
        scope: str = typer.Option("", "--scope", help="data or code (default: from --about)."),
        rows: Optional[int] = typer.Option(None, "--rows", help="With --kind expect: the rows."),
        replaces: Optional[str] = typer.Option(None, "--replaces", help="Supersede this entry (it is retired, pointing here)."),
        why: str = typer.Option("", "--why"), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """Add a note (basis user). Refused when it holds a secret, a connection string or rows."""
    st = _store(path, out)
    by = L.user_label(st.root)
    value = {"rows": rows} if rows is not None else None
    src = {"commit": _head(st.root)}
    try:
        if replaces:
            e, notes = st.supersede(replaces, kind=kind, about=about or None, text=text, value=value, basis="user", by=by, why=why,
                                    title=title, scope=scope or None, source=src)
        else:
            e, notes = st.add(kind=kind, about=about, text=text, value=value, basis="user", by=by, why=why, title=title,
                              scope=scope or None, source=src)
    except L.Refused as ex:
        _fail(ex)
    _saved(e, notes)


SIZE = __import__("re").compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKmMgG]?)[bB]?\s*$")


def parse_size(text) -> float | None:
    """A number with an optional k, m or g (thousands, millions, billions): 200k, 10m, 1.5g. None when not given."""
    if text is None or text == "":
        return None
    m = SIZE.match(str(text))
    if not m:
        raise L.Refused(f"not saved: {text!r} is not a number (200k, 10m and 1.5g are)")
    return float(m.group(1)) * {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}[m.group(2).lower()]


def _value_of(given: dict, mx) -> dict:
    keys = {k: v for k, v in given.items() if v not in (None, "")}
    if len(keys) != 1:
        raise L.Refused("not saved: give exactly one of " + ", ".join("--" + k.replace("_", "-") for k in L.VALUE_KEYS))
    (k, v), = keys.items()
    if k in L.TEXT_KEYS:
        if mx not in (None, ""):
            raise L.Refused("not saved: --max goes with a number, not with --model")
        if L.clean_value({k: str(v).strip()}) is None:
            raise L.Refused("not saved: --model is a model id (letters, digits and . _ : / @ + -, at most 100 characters)")
        return L.clean_value({k: str(v).strip()})
    value = {k: parse_size(v)}
    if mx not in (None, ""):
        value["max"] = parse_size(mx)
    if L.clean_value(value) is None:
        raise L.Refused("not saved: the value is a number of 0 or more, and --max (the largest) is at least that")
    return L.clean_value(value)


@learn_app.command("expect")
def expect(table: Optional[str] = typer.Argument(None, help="The table (the --rows form); or give --about."),
           about: str = typer.Option("", "--about", help="entry:'POST /documents', symbol:<file>#<name>, file:<path>, table:<name>; "
                                     "none: the repository."),
           rows: Optional[str] = typer.Option(None, "--rows", help="Rows it holds in production."),
           calls_per_day: Optional[str] = typer.Option(None, "--calls-per-day", help="How often it runs (heat reads it)."),
           body_bytes: Optional[str] = typer.Option(None, "--body-bytes", help="Request body or field size, typical (200k)."),
           text_chars: Optional[str] = typer.Option(None, "--text-chars", help="Text length a handler processes, typical."),
           file_bytes: Optional[str] = typer.Option(None, "--file-bytes", help="Upload or data file size, typical."),
           items: Optional[str] = typer.Option(None, "--items", help="Items per loop or per request list, typical."),
           concurrency: Optional[str] = typer.Option(None, "--concurrency", help="Requests in flight at once."),
           workers: Optional[str] = typer.Option(None, "--workers", help="Worker processes per host."),
           load_ms: Optional[str] = typer.Option(None, "--load-ms", help="Measured load time of a model, ms."),
           image_pixels: Optional[str] = typer.Option(None, "--image-pixels", help="Pixels of an image a handler decodes, typical (12m)."),
           model: Optional[str] = typer.Option(None, "--model", help="The model a request sends to, when the code does not name it "
                                               "(gpt-5, claude-sonnet-5, openrouter/moonshotai/kimi-k2.6)."),
           batch_hours: Optional[str] = typer.Option(None, "--batch-hours", help="How many hours a job of model calls may take "
                                                     "(0: a person waits for it); the batch API is suggested only above an hour."),
           batch_gateway: Optional[str] = typer.Option(None, "--batch-gateway", help="1 when the gateway forwards provider batch "
                                                       "endpoints (/v1/batches), 0 when not."),
           max_: Optional[str] = typer.Option(None, "--max", help="The largest (10m); a proof is judged at the largest."),
           ask: str = typer.Option("", "--ask", help="The open question this answers (Q- and 4 hex), from `codecop learn questions`."),
           why: str = typer.Option("", "--why", help="Where the figure comes from."), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """An expected value: the rows a table holds (`codecop profile` uses it when no pull gives the real count), or a size or
    rate the loop and setup kinds measure at (sizes take 200k, 10m). One number per note, with an optional largest."""
    st = _store(path, out)
    by = L.user_label(st.root)
    try:
        if table and about:
            raise L.Refused("not saved: give the table or --about, not both")
        if ask and not __import__("re").fullmatch(r"(?:ASK|Q)-[0-9a-f]{4}", ask):
            raise L.Refused("not saved: --ask is an open question's id (ASK- and 4 hex)")
        if table:
            name = table.split(":", 1)[1] if table.startswith("table:") else table
            about_list = L.parse_about([f"table:{name}"])
        else:
            about_list = L.parse_about([about]) if about else []
        value = _value_of({"rows": rows, "calls_per_day": calls_per_day, "body_bytes": body_bytes, "text_chars": text_chars,
                           "file_bytes": file_bytes, "items": items, "concurrency": concurrency, "workers": workers, "load_ms": load_ms,
                           "image_pixels": image_pixels, "model": model, "batch_hours": batch_hours, "batch_gateway": batch_gateway}, max_)
        key = L.value_key(value)
        largest = f", largest {value['max']:,}" if "max" in value else ""
        text = (f"Model: {value[key]}" if key in L.TEXT_KEYS else
                f"{value[key]:,} {L.VALUE_WORDS[key]} in production{largest}" if key in ("rows", "calls_per_day") else
                f"{L.VALUE_WORDS[key].capitalize()}: typical {value[key]:,}{largest}") + (f": {why}" if why else ".")
        same = [e for e in st.entries() if e["kind"] == "expect" and e["status"] != "retired" and e["about"] == about_list
                and L.value_key(e.get("value")) == key]
        src = {"commit": _head(st.root), **({"ask": ask} if ask else {})}
        if same:
            e = st.revise(same[0]["id"], by=by, why=why or key, text=text, value=value, basis="user")
            notes = []
        else:
            e, notes = st.add(kind="expect", about=about_list, text=text, value=value, basis="user", by=by, why=why, source=src)
    except L.Refused as ex:
        _fail(ex)
    _saved(e, notes)


@learn_app.command("questions")
def questions(path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT, as_json: bool = typer.Option(False, "--json")) -> None:
    """The open questions of the last scan: a size the loop or setup kind had to assume (a stated default), the findings that
    depend on it, and the command that answers it. A scan never waits for an answer; the next one measures at it."""
    from . import expected
    out_dir = (out or statedir.default_out(path.resolve()))
    qs = expected.load_questions(out_dir)
    if as_json:
        print(json.dumps({"questions": [{**q, "command": expected.answer_command(q)} for q in qs]}, indent=1))
        return
    if not qs:
        _say(f"No open questions in {out_dir} (none asked, or no scan of the loop and setup kinds there).")
        return
    expected.print_questions(out_dir, _say)


@learn_app.command("edit")
def edit(eid: str = typer.Argument(..., metavar="ID"), text: Optional[str] = typer.Option(None, "--text"),
         title: Optional[str] = typer.Option(None, "--title"),
         about: list[str] = typer.Option([], "--about"), kind: Optional[str] = typer.Option(None, "--kind"),
         rows: Optional[int] = typer.Option(None, "--rows"), why: str = typer.Option("", "--why"),
         path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """A revision: the old text goes into the history. A person's edit makes the entry theirs (basis user)."""
    st = _store(path, out)
    try:
        e = st.revise(eid, by=L.user_label(st.root), why=why, text=text, title=title, about=about or None, kind=kind,
                      value={"rows": rows} if rows is not None else None, basis="user")
    except L.Refused as ex:
        _fail(ex)
    _saved(e, [])


def _status_cmd(action: str):
    def run(eid: str = typer.Argument(..., metavar="ID"), why: str = typer.Option("", "--why"),
            path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
        st = _store(path, out)
        by = L.user_label(st.root)
        try:
            if action == "retire":
                if not why:
                    raise L.Refused("say why: --why")
                e = st.retire(eid, by=by, why=why)
            else:
                e = getattr(st, action)(eid, by=by, why=why)
        except L.Refused as ex:
            _fail(ex)
        _say(f"{e['id']}: {e['status']} [{e['basis']}].")
    run.__doc__ = {"retire": "Retire an entry (kept with its history; `restore` brings it back).",
                   "restore": "Bring a retired or stale entry back to active.",
                   "keep": "Confirm an entry is still true (a stale one becomes active; its table's definition is taken as it is now).",
                   "accept": "Accept a calling agent's (claimed) or a scan's entry as yours: basis user, and CodeCop's own agent reads it."}[action]
    return run


for _a in ("retire", "restore", "keep", "accept"):
    learn_app.command(_a)(_status_cmd(_a))


@learn_app.command("upkeep")
def upkeep_cmd(path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT,
               dry_run: bool = typer.Option(False, "--dry-run", help="Say what it would do; change nothing.")) -> None:
    """The free rule pass a scan runs at its end: gone, changed, contradicted, duplicate, old, over the cap. Uses the last
    scan's stage files in the out dir. (The paid balance pass over flagged pairs is not built: a person merges them.)"""
    st = _store(path, out)
    inputs = L.stage_inputs(st.out, st.root)
    rep = L.upkeep(st, inventory=inputs["inventory"] if isinstance(inputs["inventory"], dict) else None, facts=inputs["facts"],
                   engine=inputs["engine"], findings=inputs["findings"], dry_run=dry_run, counted_scan=False)
    _report(rep)


def _report(rep: dict) -> None:
    pre = "Would " if rep.get("dry_run") else ""
    for key, verb in (("retired", "retire"), ("merged", "merge"), ("stale", "mark to check")):
        for r in rep.get(key) or []:
            _say(f"{pre}{verb} {r['id']}: {r['why']}" if pre else f"{key}: {r['id']}: {r['why']}")
    for a, b in rep.get("flagged_pairs") or []:
        _say(f"near-duplicates (not merged): {a} and {b}")
    c = rep.get("counts") or {}
    _say(f"{c.get('active', 0)} active, {c.get('stale', 0)} to check, {c.get('retired', 0)} retired; {c.get('chars', 0):,} characters"
         + (f"; over the cap by {rep['over_cap_by']} person's entries (never retired by a rule)" if rep.get("over_cap_by") else "") + ".")


@learn_app.command("pull")
def pull(project: str = typer.Option(..., "--project", help="The project in the console (its slug)."),
         org: Optional[str] = typer.Option(None, "--org"), server: Optional[str] = typer.Option(None, "--server"),
         path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """The console's learnings into local knowledge (the same sync rule as an upload, the other way: the later revision
    wins, a newer console revision becomes one more history line here). `codecop push` sends the files up. Also caches the
    console's "Your answers" for `codecop learn --answers` and MCP `learnings`."""
    import urllib.parse
    from . import client as api
    from .heatcli import _client
    st = _store(path, out)
    c, slug = _client(server, org)
    base = f"/api/v1/orgs/{urllib.parse.quote(slug)}/projects/{urllib.parse.quote(project)}/learnings"
    try:
        got = c.request("GET", base + "?status=all&answers=1") or {}
        docs = []
        for item in got.get("items") or []:
            cur = st.get(item.get("id"))
            if cur is not None and L.content_hash(cur) != item.get("content_hash") and str(item.get("updated")) >= cur["updated"]:
                item = c.request("GET", f"{base}/{urllib.parse.quote(item['id'])}") or item     # with its history
            docs.append(item)
    except api.ApiError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    rep = L.pull_into(st, docs)
    if st.out is not None and isinstance(got.get("answers"), list):
        try:
            st.out.mkdir(parents=True, exist_ok=True)
            (st.out / "learnings_answers.json").write_text(json.dumps({"project": project, "answers": got["answers"]}, indent=1))
        except OSError:
            pass
    _say(f"From the console: {rep['written']} new, {rep['updated']} updated, {rep['same']} the same, {rep['kept']} newer here "
         f"(sent by the next `codecop push`). Store: {st.local.path if st.local else st.dir}")


@learn_app.command("sizes")
def sizes(source: Optional[str] = typer.Argument(None, help="The query's output (a file, or - for stdin); omit to show the stored sizes."),
          query: Optional[str] = typer.Option(None, "--query", help="Print the read-only catalog query for this engine "
                                              "(postgres, clickhouse) and how to run it; nothing is saved."),
          replace: bool = typer.Option(False, "--replace", help="Drop the stored sizes first (default: merge, a table named again takes the new count)."),
          as_json: bool = typer.Option(False, "--json"), path: Path = PATH_OPT, out: Optional[Path] = OUT_OPT) -> None:
    """Real table sizes, so a finding's worth is judged at real rows instead of a guess. CodeCop connects to no database:
    run the query `--query postgres` (or clickhouse) prints yourself, read-only (catalog statistics, no table data), and
    give its output here. A hand list `name rows` per line works too; `[sizes]` in codecop.toml and `learn expect <table>
    --rows N` state single tables. Stored per repository; later scans and `codecop report` use them."""
    import sys
    from . import statedsizes as SZ
    if query is not None:
        if query not in SZ.QUERIES:
            _fail(L.Refused(f"--query is one of {', '.join(SZ.QUERIES)}"))
        _say(f"-- save as table_sizes.sql, run read-only:  {SZ.RUN[query]}\n-- then:  codecop learn sizes table_sizes.json\n{SZ.QUERIES[query]}")
        return
    st = _store(path, out)
    if source is None:
        doc = SZ.stored(st.dir)
        if as_json:
            print(json.dumps(doc or {}, indent=1))
            return
        if not doc:
            _say("No table sizes stored. Print the query with `codecop learn sizes --query postgres` (or clickhouse).")
            return
        top = sorted(doc["tables"].items(), key=lambda kv: -kv[1])
        _say(f"{len(top)} table sizes ({doc.get('source') or 'a listing'}, {doc.get('updated')}), in {st.dir / SZ.FILE}; largest:")
        for name, n in top[:15]:
            _say(f"  {name}: {n:,} rows")
        return
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(errors="replace")
    except OSError as e:
        _fail(e)
    got = SZ.parse(text)
    if not got["tables"]:
        _fail(L.Refused(f"not saved: no table with a row count found ({got['refused']} lines not read, {len(got['unknown'])} without a count)"))
    where, doc = SZ.save(st.dir, got, replace)
    if as_json:
        print(json.dumps({"saved": len(got["tables"]), "unknown": got["unknown"], "refused": got["refused"], "stored": len(doc["tables"]), "file": str(where)}))
        return
    _say(f"Saved {len(got['tables'])} table sizes ({len(doc['tables'])} stored) in {where}"
         + (f"; {len(got['unknown'])} never counted by the catalog (left out, not read as empty)" if got["unknown"] else "")
         + (f"; {got['refused']} lines not read" if got["refused"] else "") + ". The next `codecop report` or scan judges worth with them.")


@learn_app.command("sync")
def sync_cmd(path: Path = PATH_OPT, resolve: bool = typer.Option(False, "--resolve", help="Review conflicting notes one by one.")):
    """Retry pending team writes and refresh saved knowledge, including offline edits."""
    from . import onboard_sync
    root = path.resolve()
    team = onboard_sync.knowledge_team(root)
    if not team:
        _say("No connected team for this checkout. Run codecop init to connect.")
        return

    def compare(key, local, remote):
        _say(f"{key}\nLocal · {local['text']}\nTeam · {remote['text']} ({remote['by']}, {remote['updated']})")
        return typer.confirm("Use the team's revision and discard your pending change?", default=False)

    _say(onboard_sync.sync(root, team, resolve=compare if resolve else None))
