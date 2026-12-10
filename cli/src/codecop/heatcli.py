"""`codecop heat`: how hot the code path of each finding is (heat.py), and the facts a user can give about it.

    codecop heat show [PATH] --out DIR        work heat out again from what is known now; print the source mix and the order
    codecop heat ask [PATH] --out DIR         the one cited agent question for verified findings whose heat is not known
    codecop heat import SRC --from KIND --to FILE   per-route counts (access log, OpenTelemetry export, APM CSV) -> neutral file
    codecop heat mark TARGET --level ...      mark a finding or an entry point hot, warm or cold in the console (API)
    codecop heat marks                        the marks of a project
"""

from __future__ import annotations

import json
from . import statedir
import urllib.parse
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import heat as heat_mod

heat_app = typer.Typer(add_completion=False, no_args_is_help=True,
                       help="How hot the code path of each finding is: measured, given by you, inferred from the code, or asked.")
console = Console()
err = Console(stderr=True)


def _paths(path: Path, out: Optional[Path]) -> tuple[Path, Path]:
    root = path.resolve()
    return root, (out or statedir.default_out(root))


def _rewrite(root: Path, out_dir: Path, workload: list[str]) -> tuple[dict, heat_mod.Facts]:
    """Every kind stage file re-ranked by heat, and findings.json when there is one. Returns ({kind: findings}, facts)."""
    from . import cli, verdicts as verdicts_mod
    from .kinds import pipeline as kinds_pipeline, all_kinds
    try:
        facts = heat_mod.load(out_dir, root=root, config=cli.load_config(root), workload=workload, verdicts=verdicts_mod.Store(out_dir))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    found = {}
    for k in all_kinds():
        doc = kinds_pipeline.load(out_dir, k.name)
        if not doc:
            continue
        doc["findings"] = heat_mod.annotate(doc.get("findings") or [], facts)
        kinds_pipeline.save(out_dir, k.name, doc)
        found[k.name] = doc["findings"]
    fj = out_dir / "findings.json"
    if fj.exists():
        try:
            data = json.loads(fj.read_text())
            data = kinds_pipeline.merge(data, out_dir, None, heat_facts=facts)
            fj.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        except (OSError, ValueError):
            pass
    return found, facts


@heat_app.command("show")
def show(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    workload: list[str] = typer.Option([], "--workload", help="A pulled workload (db_match.json or the directory holding it) "
                                       "besides <out>/db_match.json. Repeatable. Also [heat] workload in codecop.toml."),
    top: int = typer.Option(10, "--top", help="Findings listed per kind."),
    as_json: bool = typer.Option(False, "--json", help="Print every finding's heat as JSON."),
) -> None:
    """Work heat out again from what is known now (codecop.toml [heat], imported counts, the pulled workload, stored answers),
    re-rank each kind's findings by it (proven gain first, then heat x gain) and print where each label came from."""
    root, out_dir = _paths(path, out)
    found, facts = _rewrite(root, out_dir, workload)
    if as_json:
        console.print_json(json.dumps({k: [{"finding": f.get("id"), "site": f.get("site"), "state": (f.get("outcome") or {}).get("state"),
                                             "heat": f.get("heat")} for f in fs] for k, fs in found.items()}))
        return
    if facts.workloads:
        console.print("Pulled workload: " + "; ".join(f"{w['engine']} ({w['window']})" for w in facts.workloads), markup=False)
    else:
        console.print("No pulled workload (codecop db pull): nothing measured in production to propagate.", markup=False)
    if facts.counts:
        console.print(f"Imported counts: {len(facts.counts)} targets", markup=False)
    for name, fs in found.items():
        s = heat_mod.summary(fs)
        console.rule(f"[bold]{name}[/bold]: {s['findings']} findings", align="left")
        console.print("levels: " + " · ".join(f"{n} {lv}" for lv, n in s["levels"].items() if n) + "   sources: "
                      + " · ".join(f"{n} {src}" for src, n in s["sources"].items()), markup=False)
        for f in fs[:top]:
            h, site = f.get("heat") or {}, f.get("site") or {}
            console.print(f"  {(f.get('outcome') or {}).get('state', ''):15} {h.get('level', ''):7} {site.get('file')}:{site.get('line')} "
                          f"{site.get('symbol') or ''}", markup=False, highlight=False)
            console.print(f"      {h.get('words', '')} [{h.get('source')}, {h.get('confidence')}]", markup=False, highlight=False, soft_wrap=True)


@heat_app.command("ask")
def ask(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    budget: Optional[str] = typer.Option(None, "--budget", help="Run budget in USD for these questions (default: [agent] budget_usd)."),
    agent: str = typer.Option("", "--agent", help="Agent CLI."),
    workload: list[str] = typer.Option([], "--workload", help="A pulled workload besides <out>/db_match.json. Repeatable."),
) -> None:
    """One question per verified finding whose heat no other source tells: "how often does this run and from where?". The
    answer must cite a `path:line` that exists (an uncited answer is ignored); it never makes a finding hot. Spends under the
    run budget and its ledger (step kind_heat); a re-run never pays again for an answered finding."""
    from . import cli
    from .kinds import all_kinds
    root, out_dir = _paths(path, out)
    _rewrite(root, out_dir, workload)
    with cli._paid_step(root, out_dir, budget, None) as run:
        n = cli._heat_stage(root, out_dir, [k.name for k in all_kinds()], False, agent, run=run)
    found, _ = _rewrite(root, out_dir, workload)
    console.print(f"Asked about {n} finding{'s' if n != 1 else ''}. Spent ${run.spent:.2f}.", markup=False)
    for name, fs in found.items():
        s = heat_mod.summary(fs)
        console.print(f"{name}: " + " · ".join(f"{n} {lv}" for lv, n in s["levels"].items() if n), markup=False)


@heat_app.command("import")
def import_counts(
    src: Path = typer.Argument(..., help="The file to read: an access log, an OpenTelemetry JSON export, an APM CSV, or a counts "
                               "file already in the neutral format (checked)."),
    from_: str = typer.Option("neutral", "--from", help="access-log, otel, apm-csv or neutral."),
    to: Path = typer.Option(Path("heat_counts.json"), "--to", help="The neutral counts file to write."),
    window_hours: Optional[float] = typer.Option(None, "--window-hours", help="The hours the source covers (read from timestamps "
                                                 "when it has them; required for an APM CSV)."),
) -> None:
    """Request counts per route, handler or entry point, in CodeCop's neutral format (heat.COUNTS_FORMAT):
    {"schema": "codecop-heat-counts/1", "window_hours": 24, "source": "...", "counts": [{"target": "GET /api/users/{id}", "count": 120}]}.
    A target is a route (`METHOD /path`, path parameters in any spelling), an entry point's name (a job, a queue, an
    activity), `file:symbol` or `file:line`. Only aggregates are written: no URLs with values, no user data. Point CodeCop at it
    with `counts = ["heat_counts.json"]` under [heat] in codecop.toml."""
    kind = from_.strip().lower()
    try:
        if kind == "access-log":
            with src.open(errors="replace") as fh:
                doc = heat_mod.access_log_counts(fh, window_hours)
        elif kind == "otel":
            doc = heat_mod.otel_counts(json.loads(src.read_text()), window_hours)
        elif kind == "apm-csv":
            if window_hours is None:
                raise ValueError("an APM CSV does not say its window: pass --window-hours")
            doc = heat_mod.apm_csv_counts(src.read_text(), window_hours)
        elif kind == "neutral":
            doc = heat_mod.read_counts(src)
        else:
            raise ValueError("--from must be access-log, otel, apm-csv or neutral")
        heat_mod.check_counts(doc)
    except (OSError, ValueError) as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    to.write_text(json.dumps(doc, indent=1))
    console.print(f"Wrote {len(doc['counts'])} targets over {doc['window_hours']:g} h to {to}. Add under [heat] in codecop.toml: "
                  f"counts = [\"{to}\"]", markup=False)


def _client(server: Optional[str], org: Optional[str]):
    from . import client as api
    from .cicmd import org_of
    url = api.server_url(server)
    token = api.load_token(url)
    if not token:
        err.print("[red]Not signed in.[/red] Run `codecop login`, or set CODECOP_TOKEN to a token with the `findings:write` scope.")
        raise typer.Exit(1)
    c = api.Client(url, token)
    return c, org_of(c, org or api.org_setting(api.load_settings()))


@heat_app.command("mark")
def mark(
    target: str = typer.Argument(..., help="A finding's number in the console (its id), or an entry point: a route "
                                 "(`POST /api/target/probe`), a job, queue or activity name, `file:symbol`."),
    project: str = typer.Option(..., "--project", help="The project (its slug or id)."),
    level: str = typer.Option(..., "--level", help="hot, warm or cold."),
    per_day: Optional[float] = typer.Option(None, "--per-day", help="Calls per day, when you know it."),
    note: str = typer.Option("", "--note", help="Why (shown beside the label, audited)."),
    org: Optional[str] = typer.Option(None, "--org"),
    server: Optional[str] = typer.Option(None, "--server"),
) -> None:
    """Mark a finding or an entry point hot, warm or cold in the console, the same as the console's form: stored on the
    server, audited, applied to the stored findings now and to every later run's upload."""
    from . import client as api
    c, slug = _client(server, org)
    body = {"target_type": "finding" if target.isdigit() else "entry", "target": target, "level": level, "calls_per_day": per_day,
            "note": note}
    try:
        got = c.request("POST", f"/api/v1/orgs/{urllib.parse.quote(slug)}/projects/{urllib.parse.quote(project)}/heat-marks", body)
    except api.ApiError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    console.print(f"Marked {target}: {got.get('level')}" + (f", {got['calls_per_day']:g}/day" if got.get("calls_per_day") is not None else "")
                  + f"; {got.get('applied', 0)} stored findings updated.", markup=False)


@heat_app.command("marks")
def marks(
    project: str = typer.Option(..., "--project", help="The project (its slug or id)."),
    org: Optional[str] = typer.Option(None, "--org"),
    server: Optional[str] = typer.Option(None, "--server"),
    remove: Optional[int] = typer.Option(None, "--remove", help="Remove the mark with this id."),
) -> None:
    """The heat marks of a project (console and `codecop heat mark`), or remove one."""
    from . import client as api
    c, slug = _client(server, org)
    base = f"/api/v1/orgs/{urllib.parse.quote(slug)}/projects/{urllib.parse.quote(project)}/heat-marks"
    try:
        if remove is not None:
            c.request("DELETE", f"{base}/{remove}")
            console.print(f"Removed mark {remove}.", markup=False)
            return
        got = c.request("GET", base)
    except api.ApiError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    for m in (got or {}).get("items") or []:
        console.print(f"{m['id']:>5} {m['target_type']:8} {m['target'][:60]:60} {m['level']:5} "
                      + (f"{m['calls_per_day']:g}/day " if m.get("calls_per_day") is not None else "")
                      + f"by {m.get('created_by') or '?'} {m.get('note') or ''}", markup=False, highlight=False)
