"""`codecop families`: statement families of run-time-built call sites.

    codecop families build OUT [--repo PATH] [--org NAME=ROOT[:INVENTORY]] [--plan] [--evaluate] [--driver --budget USD]
    codecop families show OUT SITE          one site's family, as the console panel shows it
    codecop families tag-patch PATH --out OUT   print the query-tag helper patch for the repository (never applied)

Settings under `[families]` in codecop.toml: `evaluate` (pure slice of builders, default false in the CLI, true in the
hosted runner), `driver` (agent-written drivers, default false in the CLI), `org` ({name = "root[:inventory]"}), and the
tables `holes`, `locate`, `isolate`, `model`, `driver`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, Optional

import typer

from ..agent import DEFAULT_AGENT
from rich.console import Console

families_app = typer.Typer(add_completion=False, no_args_is_help=True,
                           help="Statement families: every statement a run-time-built call site can send.")
console = Console()
err = Console(stderr=True)


def _hosted() -> bool:
    return os.environ.get("CODECOP_HOSTED") == "1"


def _org(values: list[str], cfg: dict) -> dict:
    out = {}
    pairs = list(values or []) + [f"{k}={v}" for k, v in ((cfg.get("org") or {}).items())]
    for p in pairs:
        name, _, rest = p.partition("=")
        root, _, inv = rest.partition(":")
        doc = {"root": Path(root) if root else None}
        inv_path = Path(inv) if inv else (Path(root) / ".codecop" / "inventory.json" if root else None)
        if inv_path and inv_path.exists():
            doc["inventory"] = json.loads(inv_path.read_text())
        elif root:
            from ..discover import discover
            doc["inventory"] = discover(Path(root))
        out[name] = doc
    return out


@families_app.command("build")
def build_cmd(
    out: Path = typer.Argument(..., help="The scan's out directory (inventory.json, db_workload.json)."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: the inventory's)."),
    org: List[str] = typer.Option([], "--org", help="Another repository of the organisation: NAME=ROOT[:INVENTORY]. Repeat."),
    plan: bool = typer.Option(False, "--plan", help="Plan every variant against sandbox schemas from the pulled catalogs."),
    evaluate: Optional[bool] = typer.Option(None, "--evaluate/--no-evaluate",
                                            help="Run a verified pure slice of Go builders in isolation. Default off in the CLI, on in the hosted runner."),
    driver: Optional[bool] = typer.Option(None, "--driver/--no-driver",
                                          help="Ask the agent for a driver program (run in isolation) by heat, inside the budget. Default off in the CLI."),
    budget: Optional[float] = typer.Option(None, "--budget", help="Agent budget for drivers, USD (estimate). Default: [agent] budget_usd."),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent", help="The coding agent that writes drivers (default: claude)."),
    fragments: bool = typer.Option(True, "--fragments/--no-fragments", help="Place unlocated production statements by the code's fragments."),
):
    """Merge every source of a statement into the family of each run-time-built call site (families.json)."""
    from .. import cli as qcli
    from . import build
    inv = json.loads((out / "inventory.json").read_text())
    root = (repo or Path(inv.get("repo", {}).get("root") or ".")).resolve()
    cfg = qcli.load_config(root).get("families") or {}
    evaluate = cfg.get("evaluate", _hosted()) if evaluate is None else evaluate
    driver = cfg.get("driver", _hosted()) if driver is None else driver
    org_docs = _org(org, cfg)
    log = lambda m: err.print(f"[dim]{m}[/dim]")         # noqa: E731
    if evaluate:
        from . import goslice
        goslice.evaluate(out, root, inv, settings=cfg.get("evaluate_settings"), log=log)
    doc = build.build(out, root=root, org=org_docs, settings=cfg, fragments=fragments, log=log)
    if plan:
        _plan(out, doc, inv, log)
        doc = build.build(out, root=root, org=org_docs, settings=cfg, fragments=fragments, log=log)
    if driver:
        from .. import agent as agent_mod, budget as budget_mod
        from . import driver as driver_mod
        runner = agent_mod.get_runner(agent)
        acfg = budget_mod.agent_settings(qcli.load_config(root).get("agent"))
        run = budget_mod.Run(out, budget if budget is not None else acfg["budget_usd"], settings=acfg,
                             billing=budget_mod.billing_mode(runner))
        by_id = {s["id"]: s for s in inv.get("call_sites") or []}
        ask = [by_id[i] for i in driver_mod.needs_agent(doc["families"]) if i in by_id]
        match_doc = build.load(out / "db_match.json")
        driver_mod.ask(out, root, driver_mod.heat_order(ask, match_doc), runner=runner, run=run, settings=cfg.get("driver"), log=log)
        doc = build.build(out, root=root, org=org_docs, settings=cfg, fragments=fragments, log=log)
        if plan:
            _plan(out, doc, inv, log)
            doc = build.build(out, root=root, org=org_docs, settings=cfg, fragments=fragments, log=log)
        console.print(f"agent spend (estimate): ${run.spent:.2f}")
    s = doc["summary"]
    console.print(f"{s['sites']} run-time-built sites · {s['with_statement']} with a statement · {s['with_exact_statement']} exact · "
                  f"{s['with_planning_statement']} that plan · bases {s['sites_by_best_basis']}")
    for engine, p in (doc.get("production") or {}).items():
        loc = p["located"]
        console.print(f"{engine}: located {loc['with_fragments']['executions']:.1%} of executions, {loc['with_fragments']['read_bytes']:.1%} of bytes read "
                      f"(this repository alone {loc['own_repository_sure']['executions']:.1%} / {loc['own_repository_sure']['read_bytes']:.1%}); "
                      f"{p['snapshots']} pull snapshot(s)")


def _plan(out: Path, doc: dict, inv: dict, log) -> None:
    from . import plangate
    from ..realdb import facts as facts_mod  # noqa: F401  (the catalog file layout)
    cat = {}
    try:
        cat = (json.loads((out / "db_catalog.json").read_text()).get("connections") or {})
    except (OSError, ValueError):
        pass
    versions = {e: str(c.get("version") or "").split(".")[0] if e == "postgres" else ".".join(str(c.get("version") or "").split(".")[:2])
                for e, c in cat.items()}
    plangate.run(out, doc, catalogs=cat, inventory=inv, versions={k: v for k, v in versions.items() if v}, log=log)


@families_app.command("show")
def show_cmd(out: Path = typer.Argument(...), site: str = typer.Argument(..., help="Site id, or file:line.")):
    """One site's family: template, variants with condition, basis, runs, plans, outcome; unbuilt rows."""
    from . import model
    doc = json.loads((out / "families.json").read_text())
    fam = next((f for f in doc["families"] if f["site"]["id"] == site or f"{f['site']['file']}:{f['site']['line']}" == site), None)
    if fam is None:
        err.print(f"[red]no family for {site}[/red]")
        raise typer.Exit(1)
    s, r, c = fam["site"], fam["rollup"], fam["coverage"]
    console.print(f"[bold]{s['file']}:{s['line']}[/bold] {s['symbol']} · {s['engine']} · family of {len(fam['variants'])} · "
                  f"{model.STATE_LABEL[r['state']]} · {c['judged']} of {c['variants']} judged" + (f" · {r['spread']}" if r.get("spread") else ""))
    if fam["template"].get("text"):
        console.print(fam["template"]["text"][:2000], markup=False)
    for i, v in enumerate(fam["variants"], 1):
        p = v.get("production") or {}
        runs = f"{p.get('share_of_site', 0):.0%} · {p.get('executions', 0):,}" if p else "not seen"
        plans = {True: "plans", False: "does not plan", None: "not planned"}[(v.get("valid") or {}).get("planned")]
        oc = (v.get("outcome") or {}).get("state") or "not benchmarked"
        console.print(f"{i:>2}  {v['condition'][:60]:<60} {model.BASIS_LABEL[v['basis']]:<22} {runs:<16} {plans:<14} {oc}"
                      + ("  (unverified)" if v.get("unverified") else ""), markup=False)
    for u in fam["unbuilt"]:
        console.print(f" –  {u['condition'][:60]:<60} {u['reason']}: {u.get('detail', '')[:80]}", markup=False)


@families_app.command("tag-patch")
def tag_patch_cmd(path: Path = typer.Argument(Path("."), help="Repository root."),
                  out: Optional[Path] = typer.Option(None, "--out", help="Out dir with inventory.json (default PATH/.codecop).")):
    """Print the small query-tag helper patch for this repository. CodeCop never applies it."""
    from . import tagpatch
    root = path.resolve()
    inv = json.loads(((out or root / ".codecop") / "inventory.json").read_text())
    text, changed = tagpatch.patch(root, inv)
    print(text)
    err.print(f"{len(changed)} client calls wrapped; review and apply with git apply")


def scan_step(path: Path, out_dir: Path, inventory: dict, console_) -> None:
    """Inside `codecop scan` (every engine): the free sources of the families, after discover and before the engines run.
    Builder evaluation (pure slice, isolated) when `[families] evaluate` says so, default on in the hosted runner.
    Never fails the scan: a failure is printed and the scan goes on."""
    from .. import cli as qcli
    from . import build
    try:
        root = Path(path).resolve()
        cfg = qcli.load_config(root).get("families") or {}
        if cfg.get("enabled", True) is False:
            return
        if cfg.get("evaluate", _hosted()):
            from . import goslice
            goslice.evaluate(out_dir, root, inventory, settings=cfg.get("evaluate_settings"))
        if cfg.get("evaluate_builders", True):
            _evaluate_builders(out_dir, root, inventory, cfg, console_)
        doc = build.build(out_dir, root=root, org=_org([], cfg), settings=cfg)
        s = doc["summary"]
        console_.print(f"Statement families: {s['sites']} run-time-built sites, {s['with_statement']} with a statement "
                       f"({s['sites_by_best_basis']}) → {out_dir / build.FILE}", highlight=False)
    except Exception as e:          # noqa: BLE001 — a family step must never lose the scan
        console_.print(f"[yellow]Statement families not built: {e}[/yellow]")


def _evaluate_builders(out_dir: Path, root: Path, inventory: dict, cfg: dict, console_) -> None:
    """Builder evaluation (evalbuild.py) in the exec container; the statements it took go on the call sites of inventory.json."""
    from .. import evalbuild
    try:
        s = evalbuild.evaluate(out_dir, root, inventory, settings=cfg.get("evaluate_builders_settings"))
    except Exception as e:          # noqa: BLE001 — never loses the scan
        console_.print(f"[yellow]Builders not evaluated: {e}[/yellow]")
        return
    if s.get("sites_with_statement"):
        (Path(out_dir) / "inventory.json").write_text(json.dumps(inventory, indent=1, ensure_ascii=False))
    if s.get("sites"):
        console_.print(f"Builders evaluated: {s['sites_with_statement']} of {s['sites']} run-time-built sites got a statement "
                       f"({s['ran']} of {s['units']} functions ran)", highlight=False)
