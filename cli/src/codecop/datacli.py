"""`codecop data`: the saved test data of an out dir (testdata.py): list it, build it again, give a table more rows,
remove it.

    codecop data list [PATH] [--out DIR] [--json]          what is saved: kind, engine, state, size, tables, last used
    codecop data refresh [PATH] [--engine E]               the next scan builds it from empty (a new data clock)
    codecop data grow [PATH] --table T --rows N            the next scan loads T with N rows (within the budget)
    codecop data grow [PATH] --scale X                     the next scan loads every table X times larger
    codecop data rm [PATH] [--engine E]                    remove the saved copy and its record
    codecop data show ID [--org O] [--json]                a saved test database on the server against the map: tables
                                                           filled, stopped early, not filled and why, not on the map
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


def _saved_tables(record: dict) -> dict[str, list[dict]]:
    """Group all retained sizes, including baseline-only copies parked between passes."""
    sizes = {name: [t] for name, t in (record.get("tables") or {}).items()}
    for t in (record.get("parked") or {}).values():
        sizes.setdefault(t["name"], []).append(t)
    return sizes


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
        tables = _saved_tables(r)
        sizes = [t for group in tables.values() for t in group]
        rows = sum(int(t.get("rows") or 0) for t in sizes)
        extra = f", {len(sizes)} copies" if len(sizes) > len(tables) else ""
        if console.width < 125:
            engine = f"{r.get('engine', '')} {r.get('engine_version', '')}".strip() or r.get("kind")
            console.print(f"{r.get('id')} · {engine} · {r.get('state')} · {_size(int(r.get('size_bytes') or 0))}", markup=False)
            last = r.get("last_run") or {}
            if r.get("kind") == "database":
                console.print(f"  {len(tables)} table{'' if len(tables) == 1 else 's'} · {rows:,} rows{extra} · {last.get('tables_reused', 0)} reused last run")
            else:
                console.print(f"  {r.get('items') or 0} inputs")
            console.print(f"  Last used {r.get('last_used_at') or '—'} · {r.get('uses', 0)} uses")
            if r.get("data_clock"):
                console.print(f"  Data clock {r['data_clock']}")
            continue
        t.add_row(r.get("id", ""), r.get("kind", ""), f"{r.get('engine', '')} {r.get('engine_version', '')}".strip(),
                  "Problem found, no fix yet" if r.get("state") == "blocked" else str(r.get("state", "")),
                  f"{_size(int(r.get('size_bytes') or 0))} of {_size(s['max_bytes'])}" if s["max_bytes"] else _size(int(r.get("size_bytes") or 0)),
                  f"{len(tables)} ({rows:,} rows{extra})",
                  str(r.get("data_clock", "")), str(r.get("last_used_at", "")), str(r.get("uses", 0)))
    if t.row_count:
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
    if not ((table and rows and scale is None) or (scale and table is None and rows is None)):
        err.print("[red]Give --table T --rows N, or --scale X.[/red]")
        raise typer.Exit(2)
    out_dir = _out(path, out)
    recs = _pick(out_dir, engine)
    if table:
        matches = [r for r in recs if table in _saved_tables(r)]
        if len(matches or recs) > 1:
            err.print("Specify --engine to select the saved database for this table.")
            raise typer.Exit(2)
        recs = matches or recs
    s = _settings(path)
    for r in recs:
        tables = _saved_tables(r)
        size = int(r.get("size_bytes") or 0)
        if table:
            t = max(tables.get(table, []), key=lambda x: int(x.get("rows") or 0), default={})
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


@data_app.command("show")
def show(record_id: str = typer.Argument(..., help="The id the console shows (td_...)."),
         org: Optional[str] = typer.Option(None, "--org"),
         as_json: bool = typer.Option(False, "--json", help="GET /orgs/{org}/test-data/{id} as it is.")) -> None:
    """A saved test database on the server against the map of its project: what the console's test database page shows."""
    from urllib.parse import quote
    from . import client as api
    from .projectcli import _login
    c, default_org = _login()
    try:
        rec = c.request("GET", f"/api/v1/orgs/{quote(c.org_slug(org or default_org))}/test-data/{quote(record_id)}")
    except api.ApiError as e:
        err.print(f"{e.code}: {e}", markup=False)
        raise typer.Exit(1)
    if as_json:
        print(json.dumps(rec, indent=1, default=str))
        return
    m = rec.get("map") or {}
    console.print(f"{rec.get('id')}: {rec.get('engine')} {rec.get('engine_version') or ''} · {rec.get('state_label') or rec.get('state')} · "
                  f"{rec.get('table_count', 0):,} tables · {rec.get('rows', 0):,} rows · {_size(int(rec.get('size_bytes') or 0))}",
                  markup=False, highlight=False)
    if not m.get("known"):
        console.print(f"No map to compare: {m.get('why') or 'unknown'}.", markup=False)
        return
    c_ = m.get("counts") or {}
    console.print(f"{c_.get('filled', 0)} of {m.get('map_tables', 0)} map tables filled · {m.get('not_on_map', 0)} not on the map"
                  f"{' · ' + str(m['partitions']) + ' partitions counted under their table' if m.get('partitions') else ''} · "
                  f"{c_.get('stopped_short', 0)} stopped early · {c_.get('not_filled', 0)} not filled", markup=False)
    for t in m.get("by_table") or []:
        if t.get("filled") is False:
            console.print(f"  not filled  {t['name']}: {t.get('reason')} · {t.get('detail') or ''}", markup=False, highlight=False)
        elif t.get("stopped"):
            console.print(f"  stopped     {t['name']}: {t.get('rows', 0):,} of {t.get('target_rows') or 0:,} rows · {t.get('stopped')}"
                          f" · {t.get('stopped_detail') or ''}", markup=False, highlight=False)
    for n in m.get("not_on_map_names") or []:
        console.print(f"  not on map  {n['name']}: {n.get('rows', 0):,} rows", markup=False, highlight=False)
