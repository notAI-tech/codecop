"""`codecop data`: the saved test data of an out dir (testdata.py): list it, build it again, give a table more rows,
remove it.

    codecop data list [PATH] [--out DIR] [--json]          what is saved: kind, engine, state, size, tables, last used
    codecop data refresh [PATH] [--engine E]               the next scan builds it from empty (a new data clock)
    codecop data grow [PATH] --table T --rows N            the next scan loads T with N rows (within the budget)
    codecop data grow [PATH] --scale X                     the next scan loads every table X times larger
    codecop data rm [PATH] [--engine E]                    remove the saved copy and its record
"""

from __future__ import annotations

import json
from . import statedir
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import testdata as td

data_app = typer.Typer(add_completion=False, no_args_is_help=True,
                       help="Saved test data: the generated sandbox data a scan keeps and the next scan reuses.")
console = Console()
err = Console(stderr=True)


def _out(path: Path, out: Optional[Path]) -> Path:
    return out or (statedir.default_out(path.resolve()))


def _settings(path: Path) -> dict:
    try:
        from .cli import load_config
        return td.settings_of(load_config(path.resolve()).get("testdata"))
    except Exception:       # noqa: BLE001
        return td.settings_of(None)


def _pick(out_dir: Path, engine: Optional[str]) -> list[dict]:
    recs = [r for r in td.records(out_dir) if r.get("kind") == "database" and (not engine or r.get("engine") == engine)]
    if not recs:
        err.print(f"[yellow]No saved test data in {out_dir}{' for ' + engine if engine else ''}.[/yellow] A `codecop scan` saves it.")
        raise typer.Exit(1)
    return recs


def _size(n: float) -> str:
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:,.1f} {unit}"
    return f"{int(n)} B"


def _save(rec: dict) -> None:
    path = Path(rec["_path"])
    td.write_record(path, {k: v for k, v in rec.items() if k != "_path"})


@data_app.command("list")
def list_(path: Path = typer.Argument(Path(".")), out: Optional[Path] = typer.Option(None, "--out"),
          as_json: bool = typer.Option(False, "--json", help="The records as the console gets them (metadata only).")) -> None:
    """What is saved for this out dir."""
    out_dir = _out(path, out)
    recs = td.records(out_dir)
    if as_json:
        print(json.dumps([td.public(r) for r in recs], indent=1, default=str))
        return
    if not recs:
        console.print(f"No saved test data in {out_dir}. A `codecop scan` saves it.")
        return
    s = _settings(path)
    t = Table(show_lines=False, header_style="bold")
    for c in ("id", "kind", "engine", "state", "size", "tables", "data clock", "last used", "uses"):
        t.add_column(c)
    for r in recs:
        tables = r.get("tables") or {}
        t.add_row(r.get("id", ""), r.get("kind", ""), f"{r.get('engine', '')} {r.get('engine_version', '')}".strip(),
                  "Problem found, no fix yet" if r.get("state") == "blocked" else str(r.get("state", "")),
                  f"{_size(int(r.get('size_bytes') or 0))} of {_size(s['max_bytes'])}" if s["max_bytes"] else _size(int(r.get("size_bytes") or 0)),
                  f"{len(tables)} ({sum(int(x.get('rows') or 0) for x in tables.values()):,} rows)",
                  str(r.get("data_clock", "")), str(r.get("last_used_at", "")), str(r.get("uses", 0)))
    console.print(t)
    for r in recs:
        targets = (r.get("targets") or {}).get("tables") or {}
        if targets or (r.get("targets") or {}).get("scale"):
            console.print(f"{r.get('id')}: the next scan loads " + ", ".join(f"{k} with {v:,} rows" for k, v in targets.items())
                          + (f" every table x{r['targets']['scale']:g}" if (r.get("targets") or {}).get("scale") else ""))
    console.print("Generated data only: table and column names, row counts and sizes; no rows from a real database.")


@data_app.command("refresh")
def refresh(path: Path = typer.Argument(Path(".")), out: Optional[Path] = typer.Option(None, "--out"),
            engine: Optional[str] = typer.Option(None, "--engine")) -> None:
    """Build again from empty on the next scan (a new data clock): the saved copy is removed, the row targets kept."""
    out_dir = _out(path, out)
    for r in _pick(out_dir, engine):
        if r.get("volume"):
            td.remove_volume(td_runtime(), r["volume"])
        r.update(state="stale", state_reason="refresh asked: the next scan builds it from empty", volume="")
        _save(r)
        console.print(f"{r.get('id')} ({r.get('engine')}): the next `codecop scan` builds it from empty.")


@data_app.command("grow")
def grow(path: Path = typer.Argument(Path(".")), out: Optional[Path] = typer.Option(None, "--out"),
         engine: Optional[str] = typer.Option(None, "--engine"), table: Optional[str] = typer.Option(None, "--table"),
         rows: Optional[int] = typer.Option(None, "--rows", min=1), scale: Optional[float] = typer.Option(None, "--scale", min=1.0),
         force: bool = typer.Option(False, "--force", help="Over the budget ([testdata] max_bytes): keep the request anyway.")) -> None:
    """Populate with more data: one table to a row count, or every table a scale larger. The next scan loads it."""
    if not ((table and rows) or scale):
        err.print("[red]Give --table T --rows N, or --scale X.[/red]")
        raise typer.Exit(2)
    out_dir = _out(path, out)
    recs = _pick(out_dir, engine)
    if table:
        recs = [r for r in recs if table in (r.get("tables") or {})] or recs[:1]
    s = _settings(path)
    for r in recs[:1] if table else recs:
        tables = r.get("tables") or {}
        size = int(r.get("size_bytes") or 0)
        if table:
            t = tables.get(table) or {}
            per_row = (int(t.get("bytes") or 0) / max(int(t.get("rows") or 0), 1)) if t else 0
            more = int(per_row * max(rows - int(t.get("rows") or 0), 0))
        else:
            more = int(size * (scale - 1))
        est = size + more
        if s["max_bytes"] and est > s["max_bytes"] and not force:
            err.print(f"[red]{r.get('id')}: about {_size(est)} after this, over the budget of {_size(s['max_bytes'])}[/red] "
                      "([testdata] max_bytes in codecop.toml). Raise it, or --force.")
            raise typer.Exit(3)
        targets = dict(r.get("targets") or {"tables": {}, "scale": None})
        targets["tables"] = dict(targets.get("tables") or {})
        if table:
            targets["tables"][table] = int(rows)
        else:
            targets["scale"] = float(scale)
        r["targets"] = targets
        _save(r)
        what = f"{table} with {rows:,} rows" if table else f"every table x{scale:g}"
        console.print(f"{r.get('id')} ({r.get('engine')}): the next `codecop scan` loads {what} "
                      f"(about {_size(est)} in all, budget {_size(s['max_bytes']) if s['max_bytes'] else 'none'}).")


@data_app.command("rm")
def rm(path: Path = typer.Argument(Path(".")), out: Optional[Path] = typer.Option(None, "--out"),
       engine: Optional[str] = typer.Option(None, "--engine"),
       record: Optional[str] = typer.Option(None, "--id", help="Only this record (the id the console shows).")) -> None:
    """Remove the saved copy and its record."""
    out_dir = _out(path, out)
    for r in _pick(out_dir, engine):
        if record and r.get("id") != record:
            continue
        if r.get("volume"):
            td.remove_volume(td_runtime(), r["volume"])
        Path(r["_path"]).unlink(missing_ok=True)
        console.print(f"removed {r.get('id')} ({r.get('engine')}, {_size(int(r.get('size_bytes') or 0))})")


def td_runtime() -> str:
    from .engines.base import find_runtime
    return find_runtime()
