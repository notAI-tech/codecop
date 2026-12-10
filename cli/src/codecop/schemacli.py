"""`codecop db schema-check`: does every statement of the repository plan against the sandbox schema?

Builds the schema in a throwaway sandbox from every pulled database (db_catalog.json) and the repository's own table
definitions (inventory.json; with --with-inventory, also those of the organisation's other repositories that share
its databases), plans every site's statement with typed parameters (sandboxschema), writes schema_check_<engine>.json
and, with --mark, puts each site's result on inventory.json (`plan`, read by `codecop coverage`: a site that does not plan
stops at the plans stage with its reason and next step)."""

from __future__ import annotations

import json
from . import statedir
from collections import Counter
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

console = Console()


def schema_check(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json (and db_catalog.json). Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: str = typer.Option("auto", "--engine", help="postgres, clickhouse or auto (every engine the inventory has sites of)."),
    with_inventory: list[Path] = typer.Option([], "--with-inventory", help="inventory.json of another repository of the organisation "
                                              "whose tables this one's statements read. Repeatable."),
    mark: bool = typer.Option(False, "--mark", help="Write each site's result into inventory.json (`plan`), for codecop coverage."),
    engine_version: Optional[str] = typer.Option(None, "--engine-version", help="Sandbox server version. Default: CodeCop's default."),
) -> None:
    """Plan every statement against a throwaway schema built from the pulled databases and the repository's definitions."""
    from . import engines, sandboxschema as SS
    from .realdb.facts import load as load_facts
    out_dir = out or (statedir.default_out(path))
    inv_path = out_dir / "inventory.json"
    inventory = json.loads(inv_path.read_text())
    catalog_path = out_dir / "db_catalog.json"
    catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else None
    facts = load_facts(out_dir) if catalog else None
    others = [json.loads(p.read_text()) for p in with_inventory]
    wanted = ["postgres", "clickhouse"] if engine == "auto" else [engine]
    marked = 0
    for name in wanted:
        if not SS.statement_sites(inventory, name):
            continue
        eng = engines.get(name)
        sb = eng.sandbox(engine_version or eng.default_version)
        sb.start()
        try:
            res = SS.check(sb, name, inventory, catalog, facts, others=others,
                           log=lambda t: console.print(f"[dim]  {t}[/dim]", highlight=False))
        finally:
            sb.stop()
        SS.write(out_dir, res)
        t = res["totals"]
        n = t.get("planned", 0) + t.get("failed", 0)
        console.print(f"{name}: {t.get('planned', 0):,} of {n:,} statements plan ({100 * t.get('planned', 0) / max(n, 1):.1f}%); "
                      f"{t.get('run_time_parts', 0):,} have run-time parts; tables built {res['build'].get('built', 0)} pulled, "
                      f"{res['build'].get('repository', 0)} from the repository", highlight=False)
        reasons = Counter(r.get("reason") for r in res["sites"].values() if r.get("planned") is False)
        for code, k in reasons.most_common():
            console.print(f"  {k:5d}  {code}", highlight=False)
        if mark:
            marked += SS.mark(inventory, res)
    if mark:
        inv_path.write_text(json.dumps(inventory))
        console.print(f"{marked:,} sites marked in {inv_path}", highlight=False)
