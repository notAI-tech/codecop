"""`codecop scan --engine auto` and `--engine a,b`: one full pipeline per engine, side by side.

A single-engine scan keeps writing its stage files straight into the out
directory, which is what `codecop push` and the server read. A multi-engine scan
leaves that layout alone and gives every engine its own directory:

    <out>/inventory.json            shared: discover runs once
    <out>/engines.json              index: which engines ran, where, and how it ended
    <out>/postgres/rank.json ...    the usual stage files, one set per engine
    <out>/clickhouse/rank.json ...

Each engine directory is a complete single-engine out directory (its
inventory.json is a link to the shared one), so `codecop report --out <out>/postgres`,
`codecop show` and `codecop push --out <out>/postgres` work on it unchanged, and each
engine uploads as its own run.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import crashlog, engines, enginesplit, live, rank, sharedkinds

INCOMPLETE = 4         # cli.INCOMPLETE: an engine reached its report with a step that could not finish

MIN_SITES = 1          # `auto` runs an engine that has at least this many shortlistable SELECT sites


def versions(spec: str | None, names: list[str]) -> dict[str, str]:
    """`--engine-version` for several engines: "postgres=17,clickhouse=25.8". A bare version applies when one engine runs."""
    out: dict[str, str] = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if "=" in part:
            name, version = part.split("=", 1)
            out[engines.get(name.strip()).name] = version.strip()
        elif part and len(names) == 1:
            out[names[0]] = part
    return out


SCAN_DEFAULTS = {
    "engine": "auto",           # `codecop scan` with no --engine: every engine of the repository in one scan
    "auto_min_sites": MIN_SITES,    # an engine runs under `auto` with at least this many SELECT sites outside tests
    "auto_embedded": True,      # `auto` also runs an in-process engine (SQLite) that has sites beside a server engine
    "default_engine": "",       # the engine of statements nothing decides; empty: inferred from the repository
    # Wall time, not cost: the same questions under the same budget and gate ([agent] concurrency), asked side by side.
    "engines_side_by_side": True,   # the engines of a multi-engine scan run at once, each in its own process; their sandbox
                                    # work (baseline, bench) still takes turns, one engine at a time
    # the engines' sandbox work at the same time instead of one engine at a time (enginesplit.py), each sandbox on CPUs of
    # its own with its share of the CPU (and memory) budget, when that share is at least min_cpus_per_engine cores
    "engines_measure_together": True,
    "min_cpus_per_engine": 2.0,
    "steps_side_by_side": True,     # in one engine: the other kinds of finding beside the query pipeline, the loop
                                    # questions beside the table sizes
    # The time budget (benchorder.py): minutes from the start of the scan after which the report is written with what is
    # measured so far, hottest statements first (0: none). "continue": the rest is measured after it and the report written
    # again at the end; "stop": the scan ends there and `codecop scan --continue` measures the rest.
    "time_budget_min": 10.0,
    "after_time_budget": "continue",
    # when the time budget is reached in a scan that reports to a console (--upload; a hosted job always does): upload the
    # results so far as a running run, which the final upload replaces. A scan that
    # reports nowhere uploads nothing. The live event `results_so_far` is sent either way.
    "upload_results_so_far": True,
    # one budget plan per scan (scanplan.py): an engine waits at most this long for the others' first look to share the
    # budget; past it, it plans with the part its weight alone gives
    "split_wait_min": 120.0,
    # after the first look at the small scale: the statements it showed something on (a variant that won, or one that did
    # not win yet) are proven again at the scan's largest scale, that scale only (provelarge.py)
    "prove_at_larger_scale": True,
    # when a proof follows the first look: its results are written (and, with upload_results_so_far, uploaded) as the
    # results so far right away, before the proof
    "results_after_first_look": True,
    # the size plan (sizeplan.py): when the whole repository's upper estimate is above this, the repository is large and
    # its budget is spent busiest area first, one whole area at a time; at or under it the scan covers everything as before
    "whole_repo_usd": 40.0,
    "area_min_entry_points": 20,    # an area is a directory of entry points; a subdirectory with fewer folds into its parent
    "plan_areas_listed": 20,        # areas listed one by one in the plan (the rest summed); every area is planned
    # which statements the model is asked about (askflags.py): "flagged" (owner's default): only those the free measurement
    # flags by the rules below, or could not measure (a statement measured with no flag is "measured, nothing flagged");
    # "all": every statement, in value order
    "ask": "flagged",
    "flag_min_table_rows": 1000,    # sandbox rows of the largest table it reads, for the share rules
    "flag_min_granules": 8,         # ClickHouse: granules (and two a part) before a read share is evidence of pruning
    "flag_read_share": 0.2,         # reads at least this share of that table ...
    "flag_returns_share": 0.5,      # ... and returns less than this share of what it reads (else it reads by design)
    "flag_sort_rows": 10000,        # a sort or hash of at least this many rows
    "flag_unbounded_rows": 10000,   # no LIMIT and at least this many rows returned
    "flag_loop_rows": 100,          # in a loop and reading at least this many rows a call
    # the share of a step's statements the rank finds built at run time and the assemble step writes out from their
    # builders (paid per statement, after the rank): priced into each step before the first assemble call, the repository's
    # own ledger (assemble items per rank item) after it
    "assembled_share": 0.25,
}


def scan_settings(config: dict | None) -> dict:
    out = dict(SCAN_DEFAULTS)
    for k, v in (config or {}).items():
        if k in out and type(v) is type(SCAN_DEFAULTS[k]):
            out[k] = v
        elif k in out and isinstance(SCAN_DEFAULTS[k], float) and isinstance(v, int) and not isinstance(v, bool):
            out[k] = float(v)
    return out


def pick(spec: str, inventory: dict, include: list[str] | None = None, settings: dict | None = None) -> tuple[list[str], dict[str, int]]:
    """The engines to run and the SELECT sites each has. `auto` takes every supported engine with enough sites."""
    cfg = scan_settings(settings)
    counts = {name: rank.shortlist(inventory, name, 1, include or None)[1] for name in engines.supported()}
    least = max(int(cfg["auto_min_sites"]), 1)
    if spec.strip().lower() == "auto":
        # every engine the repository's code reads in one scan (the denominator counts them all). An engine that runs in
        # the application's process (SQLite) beside a server engine runs too unless `[scan] auto_embedded = false`
        # a server engine that is still opt-in (auto False: MongoDB until its hand audit) runs only when named
        found = [n for n in engines.supported() if counts[n] >= least and (engines.get(n).auto or engines.get(n).in_process)]
        if not cfg["auto_embedded"]:
            found = [n for n in found if engines.get(n).auto] or found
        return found, counts
    names = []
    for part in spec.split(","):
        name = engines.get(part.strip()).name
        if name and name not in names:
            names.append(name)
    return names, counts


def default_engines(inventory: dict, names: list[str], settings: dict | None = None, facts=None) -> dict:
    """Give an engine to the statements discover left without one (a default engine for unknown-engine sites),
    in place, and say how on each site (`engine_basis` scan_default, `engine_scope` tables | repository). In order: the
    configured `[scan] default_engine`; the engine whose tables the statement reads (every table it names is a table of
    that engine only, in the pulled catalog or the repository's schema); the engine discover inferred for the repository
    (`summary.engine_default.choice`). Only engines of this scan are given. Returns {engine: sites} given."""
    cfg = scan_settings(settings)
    known: dict[str, set[str]] = {}
    for t in inventory.get("tables") or []:
        eng = "clickhouse" if t.get("engine") else ""
        known.setdefault(str(t.get("name") or "").replace('"', "").split(".")[-1].lower(), set()).add(eng or "sql")
    if facts is not None:
        for e in names:
            try:
                for name in facts.tables(e):
                    known.setdefault(name.split(".")[-1].lower(), set()).add(e)
            except Exception:       # noqa: BLE001 -- a catalog without this engine
                pass
    choice = (((inventory.get("summary") or {}).get("engine_default") or {}).get("choice") or {}).get("engine") or ""
    configured = cfg["default_engine"] if cfg["default_engine"] in names else ""
    given: dict[str, int] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("engine") or not (s.get("sql") or "").strip() or s.get("is_test"):
            continue            # (test code is not in the denominator: its statements keep what discover said)
        eng, scope = configured, "repository"
        if not eng:
            owners = set()
            for t in s.get("tables") or []:
                got = known.get(str(t).replace('"', "").replace("`", "").split(".")[-1].lower()) or set()
                got = {("postgres" if "postgres" in names else "") if g == "sql" else g for g in got} - {""}
                owners |= got if got else {"?"}
            owners &= set(names) | {"?"}
            if len(owners) == 1 and "?" not in owners:
                eng, scope = next(iter(owners)), "tables"
            elif choice in names and not (choice == "postgres" and s.get("binds") == "qmark"):
                eng = choice        # PostgreSQL never takes `?` placeholders (discover refuses it the same way)
        if eng:
            s["engine"], s["engine_basis"], s["engine_scope"] = eng, "scan_default", scope
            given[eng] = given.get(eng, 0) + 1
    return given


def family_outcomes(path: Path, out_dir: Path, console) -> None:
    """families.json again after the engines ran: each variant takes the outcome the baseline pass measured for it (every
    engine's findings.json), and each family its roll-up. Local, no sandbox; a failure is said, never the scan's."""
    if not (out_dir / "families.json").exists():
        return
    try:
        from .cli import load_config
        from .families import build
        cfg = load_config(Path(path).resolve()).get("families") or {}
        doc = build.build(out_dir, root=Path(path).resolve(), settings=cfg)
        console.print(f"Statement families with measured variants: {doc['summary'].get('rollup')}", highlight=False)
    except Exception as e:      # noqa: BLE001
        console.print(f"[yellow]Statement families not updated with the measurements: {e}[/yellow]")


def link_inventory(out_dir: Path, sub: Path) -> None:
    sub.mkdir(parents=True, exist_ok=True)
    target = sub / "inventory.json"
    if target.is_symlink() or target.exists():
        return
    try:
        target.symlink_to(Path("..") / "inventory.json")
    except OSError:
        shutil.copyfile(out_dir / "inventory.json", target)


def summarize(sub: Path) -> dict:
    """How one engine's run ended, read from its stage files."""
    def read(name: str):
        path = sub / f"{name}.json"
        return json.loads(path.read_text()) if path.exists() else None

    findings, ranked = read("findings"), read("rank")
    if findings:
        by_status: dict[str, int] = {}
        for f in findings["findings"]:
            by_status[f["status"]] = by_status.get(f["status"], 0) + 1
        return {"stage": "report", "engine_version": findings.get("engine_version", ""), "findings": len(findings["findings"]),
                "by_status": by_status, "agent_cost_usd": findings.get("agent", {}).get("cost_usd", 0)}
    if ranked:
        return {"stage": "rank", "engine_version": ranked.get("engine_version", ""), "findings": len(ranked["candidates"]),
                "by_status": {}, "agent_cost_usd": round(ranked.get("agent", {}).get("cost_usd", 0), 2)}
    return {"stage": "discover", "engine_version": "", "findings": 0, "by_status": {}, "agent_cost_usd": 0}


def _spent(sub: Path) -> float:
    """What the last run in an engine's directory spent (agent_ledger.json, budget.py)."""
    try:
        runs = json.loads((sub / "agent_ledger.json").read_text()).get("runs") or []
    except (OSError, ValueError):
        return 0.0
    return sum(float(c.get("cost_usd") or 0) for c in (runs[-1].get("calls") or [])) if runs else 0.0


def _left(budget, spent: float) -> str | None:
    """The budget the next engine gets: what is left of a numeric one; None to leave it as it is."""
    if not isinstance(budget, str) or not spent:
        return None
    try:
        value = float(budget)
    except ValueError:
        return None             # "none": no ceiling
    return f"{max(value - spent, 0.0):.4f}"


def _side_by_side(run_one, names: list[str], pool, out_dir: Path, console, kw_of, options: dict) -> dict[str, str]:
    """Every engine's scan at once, each in a process of its own (forked: the same code and settings), all under `pool`
    (budget.Pool). The first engine makes its plan, and answers the over-budget question if it has one, before the others
    start; they take its answer ("budget" when it had none to give, so no second question interrupts the run). Returns
    engine -> ok | incomplete | failed."""
    import multiprocessing as mp
    import os
    import sys

    def child(name: str, opts: dict) -> None:
        import typer
        code = 0
        sharedkinds.role(name)
        enginesplit.enter(name)     # measuring at the same time: this engine's sandboxes take its share (enginesplit.py)
        try:
            run_one(**kw_of(name, opts))
        except typer.Exit as e:
            code = int(e.exit_code or 0)
        except KeyboardInterrupt:
            code = 130
        except BaseException as e:      # noqa: BLE001 -- one engine failing must not lose the other's results
            code = 1
            sub = out_dir / name
            where = crashlog.record(sub, f"{name} scan", e)
            crashlog.mark(sub, "scan", crashlog.reason_of(e))
            console.print(f"[red]{name} scan failed:[/red] {crashlog.reason_of(e)}" + (f" (traceback: {where})" if where else ""))
        finally:
            try:
                from . import scanplan
                scanplan.gone(pool, name)       # ended without its demand: the others do not wait for it
            except Exception:       # noqa: BLE001
                pass
            sharedkinds.finished()      # the owner ending without its kinds: the others run them themselves
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:       # noqa: BLE001
                    pass
        os._exit(code)

    ctx = mp.get_context("fork")
    for name in names:
        link_inventory(out_dir, out_dir / name)
    # the engine-independent kinds run once, in the first engine; the others copy its results (sharedkinds.py)
    shared_done = ctx.Event()
    sharedkinds.begin(names[0], out_dir / names[0], shared_done, names)
    console.rule(f"[bold]{', '.join(engines.get(n).label for n in names)}[/bold] side by side → "
                 + ", ".join(str(out_dir / n) for n in names), align="left")
    procs: dict = {}
    try:
        from .budget import interactive
        # the over-budget question is asked on a terminal: the other engines start after the first engine's answer, so
        # nothing they print runs through it. Otherwise (no question possible) every engine starts now, its baseline pass
        # needing nothing from the others; an engine after the first waits for the first engine's plan only where it plans
        # itself (cli.scan, POOL.planned)
        asks = not (options.get("no_agent") or options.get("yes") or options.get("over_choice")) and interactive()
        from . import scanplan
        pool.names, pool.split_path, pool.ask_first = list(names), str(out_dir / scanplan.FILE), asks
        try:
            (out_dir / scanplan.FILE).unlink()      # this scan's split, not an earlier one's
        except OSError:
            pass
        for i, name in enumerate(names):
            if i == 1 and asks:
                while not pool.planned.wait(1.0) and procs[names[0]].is_alive():
                    pass
            procs[name] = ctx.Process(target=child, args=(name, options), name=f"scan-{name}")
            procs[name].start()
        for name, p in procs.items():
            p.join()
            if name == names[0]:
                shared_done.set()       # killed before it could say so: the others stop waiting
                pool.planned.set()
    except KeyboardInterrupt:
        for p in procs.values():
            p.join(30)
            if p.is_alive():
                p.terminate()
        raise
    finally:
        sharedkinds.end()
        enginesplit.end()
    return {n: "ok" if p.exitcode == 0 else "incomplete" if p.exitcode == INCOMPLETE else "failed" for n, p in procs.items()}


def agent_together(out_dir: Path, names: list[str], scan_id: str) -> dict | None:
    """The agent's wall time over every engine of one scan (the union of their calls' intervals: calls side by side, of one
    engine or of several, count once), from each engine's agent_ledger.json."""
    spans = []
    for name in names:
        try:
            runs = json.loads((out_dir / name / "agent_ledger.json").read_text()).get("runs") or []
        except (OSError, ValueError):
            continue
        for r in runs:
            if scan_id and r.get("run_id") != scan_id:
                continue
            for c in r.get("calls") or []:
                try:
                    a = datetime.fromisoformat(str(c["at"]).replace("Z", "+00:00")).timestamp()
                except (KeyError, ValueError, TypeError):
                    continue
                if c.get("duration_s"):
                    spans.append((a, a + float(c["duration_s"])))
    if not spans:
        return None
    wall, cur = 0.0, None
    for a, b in sorted(spans):
        if cur is None or a > cur[1]:
            wall += (cur[1] - cur[0]) if cur else 0.0
            cur = [a, b]
        else:
            cur[1] = max(cur[1], b)
    wall += cur[1] - cur[0]
    summed = sum(b - a for a, b in spans)
    return {"wall_s": round(wall, 1), "calls": len(spans), "sum_s": round(summed, 1), "at_a_time": round(summed / wall, 2) if wall else 0}


def _in_own_process(fn, **kw) -> None:
    """`fn(**kw)` in a forked process of its own, waited for; its typer.Exit code is raised here again. Discover parses
    every source file: the parsers' native memory stays with the process that parsed (on a large repository well over a
    gigabyte that freeing and malloc_trim do not give back), and every later stage and engine process would carry it.
    The scan reads discover's result from inventory.json, so nothing is lost. In-process where fork is not available."""
    import os
    import sys

    import typer
    if not hasattr(os, "fork"):
        fn(**kw)
        return
    import multiprocessing as mp

    def child() -> None:
        code = 0
        try:
            fn(**kw)
        except typer.Exit as e:
            code = int(e.exit_code or 0)
        except KeyboardInterrupt:
            code = 130
        except BaseException:       # noqa: BLE001 -- said on stderr, the parent stops with the code
            import traceback
            traceback.print_exc()
            code = 1
        finally:
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:       # noqa: BLE001
                    pass
        os._exit(code)

    p = mp.get_context("fork").Process(target=child, name="discover")
    p.start()
    p.join()
    if p.exitcode:
        raise typer.Exit(p.exitcode if p.exitcode > 0 else 1)


def _scope_once(path: Path, out_dir: Path, ref: str, include: list[str] | None) -> None:
    """A pull request's scope (changed.compute) and its hunt places (huntscope.compute), computed once here, before the
    engines start: each engine (forked, or run after the first) finds them computed and does not build the call graph of
    the whole repository again. A change that cannot be read is left to the engines, which say so."""
    from . import changed, huntscope
    try:
        inventory = json.loads((out_dir / "inventory.json").read_text())
        scope = changed.compute(Path(path).resolve(), inventory, ref, include)
        huntscope.compute(Path(path).resolve(), scope, inventory)
    except Exception:       # noqa: BLE001 -- each engine computes it itself, as before
        changed.last_graph()


def scan_engines(run_one, run_discover, *, path: Path, out: Path | None, out_dir: Path, engine: str, engine_version: str | None,
                 include: list[str], resume: bool, offline: bool, console, options: dict, pool=None) -> None:
    """Discover once, then call `run_one` (the single-engine scan) for every engine, each in its own directory: one after
    the other, or with a `pool` (budget.Pool) side by side (_side_by_side)."""
    import time as _time

    import typer

    began = _time.monotonic()
    discover_s = 0.0
    if not (resume and (out_dir / "inventory.json").exists()):
        console.rule("[bold]discover (shared by all engines)[/bold]", align="left")
        _in_own_process(run_discover, path=path, out=out, fmt="table", engine=None, include=include, limit=10,
                        default_engine=None, max_file_bytes=None, kinds=options.get("only"))
        discover_s = _time.monotonic() - began
    settings = options.pop("scan_settings", None)
    inventory = json.loads((out_dir / "inventory.json").read_text())
    if not offline:
        from .families.cli import scan_step as families_step
        families_step(path, out_dir, inventory, console)      # statement families of run-time-built sites (families.json)
    names, counts = pick(engine, inventory, include, settings)
    # the statements discover left without an engine: given one by the tables they read or the repository's engine
    facts = None
    try:
        from .realdb import facts as facts_mod
        if (out_dir / "db_catalog.json").exists():
            facts = facts_mod.load(out_dir) or None
    except Exception:       # noqa: BLE001 -- no pull: the repository's schema decides alone
        facts = None
    given = default_engines(inventory, names, settings, facts) if names else {}
    if given:
        (out_dir / "inventory.json").write_text(json.dumps(inventory, indent=1, ensure_ascii=False))
        console.print("Statements with no engine of their own: " + ", ".join(f"{n} {c}" for n, c in given.items())
                      + " (by the tables they read, else the repository's engine; \\[scan] default_engine sets it).")
        names, counts = pick(engine, inventory, include, settings)
    console.print("SELECT sites: " + ", ".join(f"{n} {c}" for n, c in counts.items())
                  + f". Running: {', '.join(names) or 'none'}.")
    if not names and engine.strip().lower() == "auto" and not offline:
        # no engine has SELECT sites (a repository of writes only, or of the other kinds of finding): one scan of the
        # repository's own engine, as a named engine runs it, so its other stages still run
        choice = (((inventory.get("summary") or {}).get("engine_default") or {}).get("choice") or {}).get("engine") or ""
        if not choice and inventory.get("access_review"):
            choice = (inventory["summary"].get("engine_default") or {}).get("engine")
        names = [choice if choice in engines.supported() and (engines.get(choice).auto or engines.get(choice).in_process) else "clickhouse"]
    if offline or not names:
        return
    from . import scanparts
    kinds_run = [k for k in str(options.get("only") or "").split(",") if k]
    if len(names) > 1 and engine.strip().lower() == "auto" and kinds_run and not any(
            scanparts.KIND_PART.get(k) == "database" for k in kinds_run):
        # no kind of the database part: the engine changes nothing, and a run per engine would split the budget and run
        # the engine-independent kinds' agent steps (a render profile, a review) in each
        console.print(f"No database part in this scan: one run ({names[0]}) holds it; the other engines are for the database part.")
        names = names[:1]
    if len(names) == 1 and engine.strip().lower() == "auto":
        # one engine: the single-engine layout (stage files in the out dir), as `--engine <name>` writes it
        try:
            run_one(path=path, out=out, engine=names[0], engine_version=engine_version, include=include, resume=resume, offline=False,
                    scan_id=None, skip_discover=True, **options)
        finally:
            family_outcomes(path, out_dir, console)
        from .cli import _print_coverage
        _print_coverage(out_dir)        # the compact coverage line, as a scan of several engines prints at its end
        return
    version_of = versions(engine_version, names)
    if options.get("changed_since") and not offline:
        _scope_once(path, out_dir, str(options["changed_since"]), include)
    # One scan, however many engines: every engine's run carries the same id, so the console lists them as one row.
    scan_id = (live.load_scan_id(out_dir) if resume else "") or live.new_scan_id()
    live.save_scan_id(out_dir, scan_id)
    index = {"schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "scan_id": scan_id,
             "engines": []}
    # side by side (a pool: one gate, one budget, one sandbox turn): every engine at once, each in its own process; the
    # sandbox turn is per engine when the CPU budget gives each engine its share (enginesplit.py)
    if pool is not None and len(names) > 1:
        from .cli import load_config
        from .engines.base import find_runtime
        try:
            runtime = find_runtime()
        except Exception:       # noqa: BLE001 -- no runtime: the benches say so themselves
            runtime = None
        split = enginesplit.plan(names, scan_settings(settings), load_config(path).get("bench"), runtime)
        enginesplit.begin(split)
        measured_together = enginesplit.record()
        console.print(f"sandbox: {'engines measure at the same time' if split['together'] else 'one engine at a time'} ({split['why']})"
                      + ("; " + ", ".join(f"{n} {s['cpus']} CPU" + (f" on {s['cpuset']}" if s['cpuset'] else "") + (f", {s['memory']}" if s['memory'] else "")
                                          for n, s in split["per_engine"].items()) if split["together"] else ""),
                      style="dim", markup=False, highlight=False)
    done = _side_by_side(run_one, names, pool, out_dir, console,
                         lambda name, opts: dict(path=path, out=out_dir / name, engine=name, engine_version=version_of.get(name),
                                                 include=include, resume=resume, offline=False, scan_id=scan_id, skip_discover=True,
                                                 **opts), options) if pool is not None and len(names) > 1 else None
    if done is None and len(names) > 1:
        import threading
        sharedkinds.begin(names[0], out_dir / names[0], threading.Event(), names)
    for name in names:
        sub = out_dir / name
        link_inventory(out_dir, sub)
        if done is None:
            sharedkinds.role(name)
            console.rule(f"[bold]{engines.get(name).label}[/bold] → {sub}", align="left")
        status = "ok" if done is None else done[name]
        try:
            # discover ran once for all engines; the run budget is one for the whole scan: each engine gets what is left
            if done is None:
                try:
                    run_one(path=path, out=sub, engine=name, engine_version=version_of.get(name), include=include, resume=resume,
                            offline=False, scan_id=scan_id, skip_discover=True, **options)
                finally:
                    sharedkinds.finished()
        except typer.Exit as e:
            status = "ok" if not e.exit_code else "incomplete" if e.exit_code == INCOMPLETE else "failed"
        except Exception as e:      # one engine failing must not lose the other's results
            status = "failed"
            where = crashlog.record(sub, f"{name} scan", e)
            crashlog.mark(sub, "scan", crashlog.reason_of(e))
            console.print(f"[red]{name} scan failed:[/red] {crashlog.reason_of(e)}" + (f" (traceback: {where})" if where else ""))
        spent = _spent(sub)
        left = _left(options.get("budget"), spent) if done is None else None
        from . import prbudget
        raised = prbudget.take_raised() if done is None else 0.0
        if raised and isinstance(options.get("budget"), str):
            # a pull request's budget the engine that reads the change raised for the scan (prbudget.py)
            left = f"{float(left if left is not None else options['budget']) + raised:.4f}"
        if left is not None:
            options = {**options, "budget": left}
        missed = crashlog.lines(sub)
        index["engines"].append({"engine": name, "dir": name, "status": status, "select_sites": counts.get(name, 0), **summarize(sub),
                                 **({"agent_spent_usd": round(spent, 4)} if spent else {}),
                                 **({"could_not_finish": missed} if missed else {})})
        (out_dir / "engines.json").write_text(json.dumps(index, indent=1))
    sharedkinds.end()
    # where the whole scan's time went: each engine's own timings.json under one total
    per = {}
    for e in index["engines"]:
        try:
            per[e["engine"]] = json.loads((out_dir / e["dir"] / "timings.json").read_text())
        except (OSError, ValueError):
            per[e["engine"]] = None
    together = agent_together(out_dir, names, scan_id)
    (out_dir / "timings.json").write_text(json.dumps({"schema_version": 1, "total_s": round(_time.monotonic() - began, 1),
                                                      "discover_s": round(discover_s, 1), "side_by_side": done is not None,
                                                      **({"sandbox_turn": measured_together} if done is not None else {}),
                                                      **({"agent": together} if together else {}), "engines": per}, indent=1))
    family_outcomes(path, out_dir, console)
    from . import coverage as coverage_mod
    whole = coverage_mod.refresh_engines(out_dir)       # one coverage number for the whole repository
    console.rule("[bold]engines[/bold]", align="left")
    if whole:
        console.print(f"  repository: {coverage_mod.scan_line(whole)} → {out_dir / 'coverage.json'}", markup=False, highlight=False)
    from rich.markup import escape
    from . import coverage_parts     # what failed, said plainly: the engine, the stage, why, what it left unmeasured
    for line in coverage_parts.lines(whole):
        console.print(f"  [{'yellow' if line.startswith('Run budget') else 'red'}]{escape(line)}[/]", highlight=False, soft_wrap=True)
    from . import topup     # what the budget left in every engine, per part, and the command that spends only on it
    short = (whole.get("checked") or {}).get("budget") if whole else None
    topup.write(out_dir, short)
    for line in topup.lines(short, str(path) + (f" --out {out}" if out else "")):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    from . import scanplan      # how the scan's one budget was shared between the engines
    for line in scanplan.lines(out_dir):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    for e in index["engines"]:
        console.print(f"  {e['engine']}: {e['status']}, reached {e['stage']}, {e['findings']} findings {e['by_status'] or ''} → {out_dir / e['dir']}")
        for line in e.get("could_not_finish") or []:
            console.print(f"    {line}", markup=False, highlight=False)
    console.print(f"Index: [bold]{out_dir / 'engines.json'}[/bold]. Upload one engine with `codecop push --out {out_dir}/<engine>`.")
    bad = [e for e in index["engines"] if e["status"] != "ok" or e.get("could_not_finish")]
    if bad:
        logs = [str(out_dir / e["dir"] / crashlog.ERRORS_FILE) for e in bad if (out_dir / e["dir"] / crashlog.ERRORS_FILE).exists()]
        produced = any((out_dir / e["dir"] / "findings.json").exists() for e in index["engines"])
        console.print(f"[{'yellow' if produced else 'red'}]Not complete:[/] {', '.join(e['engine'] + ' ' + e['status'] for e in bad)}."
                      + (f" Tracebacks: {', '.join(logs)}" if logs else ""))
        if not produced:        # results exist: the scan succeeded with warnings
            raise typer.Exit(INCOMPLETE)
