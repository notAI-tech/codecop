"""`codecop census`: the independent list of entry points, data-store statements and calls out (census.py)."""

from __future__ import annotations

import json
from . import statedir
import os
from pathlib import Path
from typing import Optional

import typer
from . import livescan


def census_cmd(
    path: Path = typer.Argument(Path("."), help="The repository."),
    out: Optional[Path] = typer.Option(None, "--out", help="Out directory holding inventory.json (default: its out dir in CodeCop's state dir)."),
    agent: str = typer.Option("", "--agent", help="claude, bedrock or codex (default: as every paid step)."),
    cap: Optional[float] = typer.Option(None, "--usd-per-1000-files", help="The price cap per 1,000 server files ([census])."),
    compare_only: bool = typer.Option(False, "--compare", help="Do not read: compare the stored census with discovery and the hunts."),
    as_json: bool = typer.Option(False, "--json", help="Print the comparison as JSON."),
) -> None:
    """Read every server file once on the fast tier (cached by the file's text, under a price cap) and list its entry
    points, data-store statements and calls out; then compare the list with what discovery found and the hunts read."""
    from . import agent as agent_mod, census, cli, coverage, coverage_checked
    root = path.resolve()
    out_dir = (out or statedir.default_out(root)).resolve()
    inv = json.loads((out_dir / "inventory.json").read_text())
    st = census.settings_of(cli.load_config(root))
    if cap is not None:
        st["usd_per_1000_files"] = cap
    if not compare_only:
        runner = agent_mod.get_runner(agent or None)
        cli.err.print(runner.billing_note())
        census.run(root, out_dir, runner, inv, st, log=lambda t: cli.err.print(t, markup=False, highlight=False))
    doc = census.load(out_dir)
    if doc is None:
        cli.err.print("No census.json: run `codecop census` without --compare first.")
        raise typer.Exit(2)
    from . import ledger
    tok = ledger.READ_ONLY.set(True)     # a comparison looks; it does not record a scan in the repository's ledger
    try:
        rows = (coverage.from_out_dir(out_dir, root, with_sites=True) or {}).get("site_rows") or []
    finally:
        ledger.READ_ONLY.reset(tok)
    judged = {r["id"] for r in rows if r.get("id") and r.get("state") != "not_judged"}
    reads = coverage_checked.hunt_reads(coverage_checked.hunts_dir(out_dir), root)
    ran = [v["files"] for v in reads.values() if v["ran"]]
    c = census.compare(inv, doc, judged, set().union(*ran) if ran else None, root=root)
    print(json.dumps(c, indent=1) if as_json else census.line(c))


@livescan.passing("code", "census", "Listing the server code")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, agent: str, log) -> None:
    """In a paid scan, before the hunts: the census of the files that changed since the cached one (its entry points join
    the reading plan); a scan limited to areas reads their files only, a pull request's scope none. Through the run's budget; a failure leaves the scan as it was."""
    from . import agent as agent_mod, census, cli, huntscope, sizeplan
    try:
        st = census.settings_of(cli.load_config(root))
    except ValueError:
        return
    if not st["on"] or cli.RUN is None or huntscope.load(out_dir) is not None:
        return
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        files = None
        sc = sizeplan.scope(Path(out_dir))
        if sc is not None and sc.get("areas"):       # a scan limited to areas (sizeplan): their server files
            files = in_areas(census.files_of(root, inv) or [], sc)
        inner = cli.KIND_RUNNER(agent) if cli.KIND_RUNNER else agent_mod.get_runner(agent or None)
        census.run(root, out_dir, cli.RUN.wrap(inner, "census"), inv, st, log=log, files=files)
    except Exception as e:  # noqa: BLE001
        log(f"census: not read ({type(e).__name__}: {str(e)[:200]})")


def in_areas(files: list[str], sc: dict) -> list[str]:
    """The server files of a scan limited to areas: the files its areas hold (sizeplan.write_scope: entry point and
    statement files), and the files under an area's module (`a/b` is the file a/b.<ext> and the directory a/b/). The
    root area "." is no directory of its own: its files are the ones the scope lists."""
    listed = set(sc.get("files") or [])
    mods = [str(a.get("path") or "").strip("/") for a in sc.get("areas") or []]
    mods = [m for m in mods if m and m != "."]
    return [f for f in files if f in listed or any(f.startswith(m + "/") or os.path.splitext(f)[0] == m for m in mods)]
