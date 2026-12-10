"""`codecop attribution [PATH] --out DIR [--agent NAME]`: best effort, which coding agent wrote the sites and findings of a scan."""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import attribution

console = Console()


def attribution_cmd(path: Path = typer.Argument(Path("."), help="Repository root."),
                    out: Optional[Path] = typer.Option(None, "--out", help="Out dir (default: its out dir in CodeCop's state dir)."),
                    agent: str = typer.Option("", "--agent", help="List the findings of one agent (Claude, Codex, none, unknown)."),
                    as_json: bool = typer.Option(False, "--json")) -> None:
    """Best effort, from git history: which coding agent wrote each call site and finding (co-author trailers, bot
    accounts, commit messages, branch names). Counts per agent, and proven wins per agent."""
    out_dir = out or statedir.default_out(path.resolve())

    def read(name: str) -> dict:
        try:
            return json.loads((out_dir / name).read_text())
        except (OSError, ValueError):
            return {}
    inv = read("inventory.json")
    if not inv:
        console.print(f"[red]No inventory.json in {out_dir}. Run `codecop discover` or `codecop scan` first.[/red]")
        raise typer.Exit(2)
    findings = attribution.attach([f for f in read("findings.json").get("findings") or [] if isinstance(f, dict)], inv)
    summary = (inv.get("summary") or {}).get("attribution") or {}
    rows: dict[str, dict] = {}
    for s in inv.get("call_sites") or []:
        if isinstance(s, dict) and not s.get("is_test"):
            a = ((s.get("authored_by") or {}).get("agent")) or "unknown"
            rows.setdefault(a, {"sites": 0, "findings": 0, "wins": 0})["sites"] += 1
    for f in findings:
        a = ((f.get("authored_by") or {}).get("agent")) or "unknown"
        r = rows.setdefault(a, {"sites": 0, "findings": 0, "wins": 0})
        r["findings"] += 1
        r["wins"] += int((f.get("outcome") or {}).get("state") == "fixed")
    picked = [f for f in findings if agent and ((f.get("authored_by") or {}).get("agent") or "unknown").lower() == agent.lower()]
    if as_json:
        console.print_json(json.dumps({"summary": summary, "by_agent": rows,
                                       "findings": [{k: f.get(k) for k in ("finding", "title", "kind", "authored_by")} for f in picked]}))
        return
    console.print(f"Written by (best effort, from git history; {summary.get('state', 'not read')}"
                  + (f": {summary['why']}" if summary.get("why") else "") + ")")
    t = Table("agent", "sites", "findings", "proven wins")
    for name, r in sorted(rows.items(), key=lambda kv: -kv[1]["sites"]):
        t.add_row(name, str(r["sites"]), str(r["findings"]), str(r["wins"]))
    console.print(t)
    for f in picked:
        s = f.get("site") or {}
        console.print(f"  {f.get('finding')} {s.get('file')}:{s.get('line')}  {f.get('title', '')}  [{attribution.label(f.get('authored_by'))}]")
