"""`codecop apply`: write the migration plan or the patch for verified findings. Writes files; runs nothing on a real database."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import APPLY_DIR, CHECK_FILE, build, load, write
from .common import human_bytes, human_duration
from .html import fingerprint, inject

console = Console()
err = Console(stderr=True)


def decorate(out_dir: Path) -> int:
    """Add the plans in <out>/apply/ to <out>/report.html, if both are there. Returns how many were placed."""
    report, findings_path = out_dir / "report.html", out_dir / "findings.json"
    plan_doc, check_doc = load(out_dir)
    if not plan_doc or not report.exists() or not findings_path.exists():
        return 0
    findings = json.loads(findings_path.read_text())
    ids = {f["finding"]: f["id"] for f in findings["findings"]}
    # a table suggestion's plan is filed under its id and its fingerprint (identity across runs)
    ids.update({s["id"]: s.get("fingerprint") or s["id"] for s in findings.get("table_suggestions") or [] if s.get("id")})
    page, placed = inject(report.read_text(), plan_doc, check_doc, ids)
    if placed:
        report.write_text(page)
    return placed


def render_report(out_dir: Path) -> int:
    """report.html again from findings.json, with the plans in it."""
    from .. import patterns_view, report as report_mod

    findings = json.loads((out_dir / "findings.json").read_text())
    pats = patterns_view.load(out_dir) or patterns_view.load(out_dir.parent)
    detail = int(((pats or {}).get("settings") or {}).get("report_detail") or 30)
    from .. import advisor_view, advisors
    (out_dir / "report.html").write_text(report_mod.render_html(findings, patterns_view.html_section(pats, detail)
                                                                + advisor_view.html_section(advisors.load(out_dir), detail)))
    return decorate(out_dir)


def _estimate(plan: dict) -> str:
    est = plan.get("estimates") or {}
    bits = []
    if est.get("duration_s"):
        bits.append(f"{human_duration(est['duration_s']['low'])} to {human_duration(est['duration_s']['high'])}")
    if est.get("extra_disk_bytes"):
        bits.append(f"+{human_bytes(est['extra_disk_bytes'])}")
    return ", ".join(bits) + (" (estimate)" if bits else "")


def _trial(out_dir: Path, wanted: list[str]) -> None:
    from .. import advisors
    from ..realdb import CATALOG_FILE
    from . import trial as trial_mod
    stage = advisors.load(out_dir)
    doc = advisors.doc_of(stage, "clickhouse") if stage else None
    if not doc:
        err.print(f"[red]No ClickHouse advisor document in {out_dir / 'advisor.json'}.[/red] Run `codecop advise` first.")
        raise typer.Exit(2)
    catalog = json.loads((out_dir / CATALOG_FILE).read_text()) if (out_dir / CATALOG_FILE).exists() else None
    picked = trial_mod.chosen(doc, wanted)
    if not picked:
        err.print("[yellow]No skip index or projection to trial[/yellow]" + (" by that id." if wanted else
                  ": none was counted on production with a gain or verified. Name one with --finding TS-..."))
        raise typer.Exit(0 if not wanted else 2)
    trials = [trial_mod.plan(s, doc, catalog) for s in picked]
    files = trial_mod.write(out_dir, trials)
    for t in trials:
        console.print(trial_mod.text(t), markup=False, highlight=False, soft_wrap=True)
    console.print(f"Wrote {len(files)} trial file(s) under [bold]{out_dir / APPLY_DIR / trial_mod.TRIAL_DIR}[/bold]. Nothing was run.")


def apply(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned. Read only: patches are written to the out dir."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding findings.json. Plans go to <out>/apply/. Default: <path>/.codecop"),
    finding: list[str] = typer.Option([], "--finding", help="Only this finding (Q-001). Repeatable. Default: every finding with a verified variant."),
    variant: Optional[int] = typer.Option(None, "--variant", help="With --finding: plan this variant (1 = the first shown) instead of the best verified one."),
    check: bool = typer.Option(False, "--check", help="Run each plan end to end on the local sandbox container and compare with the benchmark."),
    engine_version: Optional[str] = typer.Option(None, "--engine-version", help="Sandbox image version for --check. Default: the one the scan used."),
    trial: bool = typer.Option(False, "--trial", help="ClickHouse skip index or projection: write how to prove it on ONE production "
                               "partition (ADD, MATERIALIZE IN PARTITION, the comparison, DROP) with its estimated build cost. Text only: "
                               "CodeCop runs none of it. Default: every one counted on production with a gain (--finding TS-003 for one)."),
) -> None:
    """Write a reviewable migration plan (ordered SQL files + plan.json) or a patch for each verified finding.

    Nothing is run against a real database and nothing is written to the repository. --check runs the plan on the sandbox."""
    root = path.resolve()
    out_dir = out or (root / ".codecop")
    if trial is True:
        return _trial(out_dir, finding)
    if not (out_dir / "findings.json").exists():
        err.print(f"[red]No findings.json in {out_dir}.[/red] Run `codecop report` (or `codecop scan`) first.")
        raise typer.Exit(2)
    if variant is not None and len(finding) != 1:
        err.print("[red]--variant needs exactly one --finding.[/red]")
        raise typer.Exit(2)
    doc = build(out_dir, only=finding, variant=None if variant is None else variant - 1, repo=root)
    if not doc["plans"]:
        err.print("[yellow]Nothing to plan.[/yellow] " + "; ".join(f"{s['finding']}: {s['reason']}" for s in doc["skipped"][:6]))
        raise typer.Exit(0 if not finding else 2)
    previous_plans, previous_check = load(out_dir)
    planned = list(doc["plans"])               # what this run was asked for; --check runs only these
    if finding and previous_plans and previous_plans.get("schema_version") == doc["schema_version"]:
        # one finding re-planned: the others keep the plan they had
        mine = {p["finding"] for p in doc["plans"]}
        doc["plans"] = sorted(doc["plans"] + [p for p in previous_plans["plans"] if p["finding"] not in mine], key=lambda p: p["finding"])
        doc["skipped"] += [x for x in previous_plans.get("skipped") or [] if x["finding"] not in mine and x["finding"] not in {y["finding"] for y in doc["skipped"]}]
    files = write(out_dir, doc)
    check_doc = None
    if check:
        from ..engines.base import SandboxError
        from . import check as check_mod

        findings = json.loads((out_dir / "findings.json").read_text())
        bench = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else None
        try:
            check_doc = check_mod.run(findings, planned, bench=bench, engine_version=engine_version, log=lambda msg: err.print(f"[dim]  {msg}[/dim]"))
        except SandboxError as e:
            err.print(f"[red]Sandbox failed:[/red] {e}")
            raise typer.Exit(1)
        ran = {r["finding"] for r in check_doc["results"]}
        check_doc["results"] += [r for r in (previous_check or {}).get("results") or [] if r["finding"] not in ran]
        (out_dir / APPLY_DIR / CHECK_FILE).write_text(json.dumps(check_doc, indent=1, ensure_ascii=False))
    else:
        _, check_doc = load(out_dir)
    results = {r["finding"]: r for r in (check_doc or {}).get("results") or []}
    table = Table(title="Plans", title_justify="left")
    for col in ("finding", "delivered as", "plan", "steps", "estimate", "code change", "sandbox check"):
        table.add_column(col, overflow="fold")
    for p in doc["plans"]:
        patch = p.get("patch")
        code = ("-" if not patch else "diff: located exactly" if patch["status"] == "exact" else
                "diff + reorder bound arguments" if patch["status"] == "needs_argument_change" else f"no diff: {patch['reason']}")
        if not patch and p.get("code"):
            code = p["code"]["call_sites"][0]["change"]
        r = results.get(p["finding"])
        if r and r.get("fingerprint") != fingerprint(p):
            r = None
        irreversible = sum(1 for s in p["steps"] if not s["reversible"])
        table.add_row(
            p["finding"], p["delivery"], p["recipe"].replace("_", " ") if p["status"] == "planned" else f"[red]no plan[/red]: {p['reason']}",
            f"{len(p['steps'])} ({irreversible} not reversible)" if p["steps"] else "-", _estimate(p) or "-", code,
            "-" if not p["steps"] else "not run" if not r else "[green]passed[/green]" if r["ok"] else
            "[red]failed[/red]: " + (r.get("error") or next((s["detail"] for s in r["steps"] if not s["ok"]), "") or
                                     next((x["detail"] for x in r["probes"] if x["ok"] is False), "") or ((r.get("measure") or {}).get("detail", "")))[:160])
    console.print(table)
    for s in doc["skipped"]:
        console.print(f"[dim]{s['finding']}: not planned, {s['reason']}[/dim]")
    placed = render_report(out_dir)
    console.print(f"Wrote {len(files)} files under [bold]{out_dir / APPLY_DIR}[/bold]. Nothing was run on a real database; the repository was not changed.")
    console.print(f"Report: [bold]{out_dir / 'report.html'}[/bold] ({placed} plan{'s' if placed != 1 else ''} shown)")
    if check and not all(results[p["finding"]]["ok"] for p in planned if p["steps"] and p["finding"] in results):
        raise typer.Exit(1)
