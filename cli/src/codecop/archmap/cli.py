"""`codecop arch`: the architecture map of a repository and optional agent-assisted analysis.

    codecop arch build [PATH] [--out DIR] [--commit SHA]     archmap.json beside the scan output
    codecop arch export [--depth line|clauses|path] [--format md|json|audit]
    codecop arch value|store|entry NAME [--depth ...]        one thing, matched by name
    codecop arch define|definitions|conform|questions|answer|after   definitions of values and the checks (define.py)
    codecop arch view [MAPDIR] [--out DIR]                    the map as a page of plain files (view.py)
    codecop arch digest [MAPDIR] [--out FILE]                 areas, entry lines and values as JSON text (digest.py)
    codecop arch investigate [--base REF] [--agent]          investigate gaps in UI data paths
    codecop arch change [--base REF] [--head REF]             a change's logic per entry point, before and after (change.py)
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from .investigation_cli import investigate_cmd
from .model import Map, settings_of

arch_app = typer.Typer(add_completion=False, no_args_is_help=True,
                       help="The architecture map: entry points, stores, links, and how each value is worked out.")

arch_app.command("investigate")(investigate_cmd)


def build_map(root: Path, *, commit: str = "", config: dict | None = None, progress=None, ladder: dict | None = None,
              role_runner=None) -> Map:
    """`ladder`: {runner, answers, log} to work out the values computed in code (reduce.py); None: parsed only."""
    from ..discover import discover
    from ..discover import origins
    from . import base, forms
    st = settings_of(config)
    disc = (config or {}).get("discover") or {}
    settings = {**disc, "origins": {**(disc.get("origins") or {}), "max_origins": st["max_origins"]},
                # a call whose address is known only at run time is kept: the map asks where it goes (loose.py)
                "outbound": {**(disc.get("outbound") or {}), "keep_runtime_urls": True}}
    was, origins.RECORD_PATHS = origins.RECORD_PATHS, True      # each origin keeps the functions on its path
    origins.KEEP_GRAPH = True       # and the call graph, for the lines the later readers find (tie.py)
    try:
        inv = discover(root, progress=progress, settings=settings)
    finally:
        origins.RECORD_PATHS, origins.KEEP_GRAPH = was, False
    graph, origins.GRAPH = origins.GRAPH, None
    if role_runner is not None:
        from .. import access_review, budget, db_topology, file_roles, rank
        from ..agent import AgentError
        if file_roles.pending(inv) or db_topology.pending(inv) or access_review.pending(inv):
            if progress:
                progress("Checking code roles and database connections")
            try:
                budget.tell(role_runner, "areas", 1)
                # Ask about individual files and connections. Architecture has its own product area descriptions.
                rank.classify_areas({**inv, "areas": []}, root, role_runner, limit=0)
                db_topology.apply(inv["call_sites"], inv.get("db_topology", {}))
            except AgentError:
                if progress:
                    progress("Could not verify code roles and database connections, keeping parsed evidence")
    if progress:
        progress("Tracing entry points and data stores")
    m, src = base.build(root, inv, repo=root.name, commit=commit)
    forms.build_records(m, inv, src, st["follow_depth"])
    from .. import __version__
    m.product = {"version": __version__}
    from . import more, pages       # what the inventory does not read: more routes, stores, queues, calls; pages
    rp = more.Repo(root, src.files, inv, st)
    m.product["more"] = more.apply(m, inv, rp)
    m.product["pages"] = pages.apply(m, inv, src, rp)
    if progress:
        progress("Mapping pages and API calls")
    from . import spa                # single-page app routes and the client calls their components make
    m.product["spa"] = spa.apply(m, src, st["spa_depth"])
    from . import gqllink            # GraphQL operations sent, and the schema served (linked across in build_cmd)
    m.product["graphql"] = gqllink.collect(m, src)
    from . import chwrites           # rows inserted through a ClickHouse client's insert call
    m.product["ch_inserts"] = chwrites.apply(m, src)
    from . import subjects           # message subjects published and consumed (NATS), as queues
    m.product["subjects"] = subjects.apply(m, src)
    from . import aliases, serverside   # one table under two names; guards and strategies; outside calls via a wrapper
    m.product["server"] = {**aliases.apply(m, src), **serverside.apply(m, rp)}
    from . import datafiles          # JSON / YAML files the code loads as a table of values
    m.product["data_files"] = datafiles.apply(m, src)
    from . import viaqueue           # a publish naming the table a consumer routes the message to (join.py finishes it)
    m.product["via_queue_read"] = viaqueue.apply(m, src)
    from . import procs              # container and service start commands: entry points of kind process
    m.product["processes"] = procs.apply(m, graph, src)
    if progress:
        progress("Tracing service dependencies")
    from . import tie                # code no entry point was seen running: traced with the inventory's call graph
    m.product["tied"] = tie.apply(m, graph, src, st["max_origins"])
    graph = None
    from . import templates          # numbers a page works out in its own scripts or markup
    m.product["page_values"] = templates.page_values(m, src)
    if progress:
        progress("Reading calculated values")
    if ladder is not None:
        from . import reduce
        run = ladder.get("run") or reduce.run       # define.run_touched: the functions a change touches only
        m.product["ladder"] = run(m, inv, src, st, **{k: v for k, v in ladder.items() if k != "run"})
    from . import coverage           # what this repository holds and the map read, counted apart (finished in build_cmd)
    m.product["coverage"] = coverage.scan(m, root, src, inv, st)
    return m


def _map_path(path: Path, out: Optional[Path]) -> Path:
    return (out or path.resolve() / ".codecop") / "archmap.json"


@arch_app.command("build")
def build_cmd(paths: Optional[list[Path]] = typer.Argument(None, help="Repository roots (several: one map, joined across them)"),
              out: Optional[Path] = typer.Option(None, "--out", help="Output directory (default PATH/.codecop of the first)"),
              commit: str = typer.Option("", "--commit", help="Commit of a copy that is not a git checkout (one repository)"),
              no_agent: bool = typer.Option(True, "--no-agent/--agent", help="Parsed map only, or also the values worked out in code (paid)"),
              budget_usd: Optional[float] = typer.Option(None, "--budget", help="Most the model may spend (estimate at API rates)"),
              ask_links: bool = typer.Option(False, "--ask-links", help="A model reads only the calls across repositories whose route parsing could not establish (paid)"),
              values: Optional[list[str]] = typer.Option(None, "--values", help="With --agent: only the values reached from this entry point or store, or whose function or file name matches this pattern (repeatable)"),
              steps_text: str = typer.Option("", "--steps", help="With --agent: the paid steps, comma-separated: areas, lines, values, pages (default: all)"),
              estimate: bool = typer.Option(False, "--estimate", help="Without --agent: also write estimate.json, what each paid step would ask and cost (est.), stored answers counted"),
              stored_only: bool = typer.Option(False, "--stored-only", help="With --agent: the paid steps use their stored answers only; nothing is asked and nothing is paid")):
    """Build the map: entry points, stores, links, records from statements; with --agent, values worked out in code.
    With several repositories: one map, and the calls, queues and stores across them."""
    return run_build(paths, out, commit, no_agent, budget_usd, ask_links, values, steps_text, estimate, stored_only,
                     progress=lambda message: typer.echo(message, err=True))


def _agent_calls(calls: list[dict]) -> dict:
    """Count actual requests separately from the selected steps. Never copy prompts or error text into the map."""
    from .estimate import LEDGER_STEPS
    groups = {step: name for name, steps in LEDGER_STEPS.items() for step in steps}
    groups.update(areas="file classification", arch_link="cross-repository links")
    result = {}
    for call in calls:
        name = groups.get(call["step"], call["step"])
        counts = result.setdefault(name, {"done": 0, "failed": 0, "not_started": 0})
        counts[call["status"]] += 1
    return result


def run_build(paths, out, commit="", no_agent=True, budget_usd=None, ask_links=False, values=None,
              steps_text="", estimate=False, stored_only=False, progress=None, log=typer.echo):
    from ..cli import load_config
    from . import estimate as est
    try:
        steps = est.parse_steps(steps_text)
    except ValueError as e:
        raise typer.BadParameter(str(e))
    if estimate and not no_agent:
        raise typer.BadParameter("--estimate is for a free build: drop --agent")
    roots = [p.resolve() for p in (paths or [Path(".")])]
    root = roots[0]
    cfg = load_config(root)
    target = _map_path(root, out)
    run = ladder = paid = None
    if estimate:
        from .. import verdicts
        ladder = {"run": est.values_run, "runner": None, "answers": verdicts.Answers(target.parent), "log": log}
    if stored_only and not no_agent:
        from .. import verdicts
        paid = {"runner": est.StoredOnly(), "answers": verdicts.Answers(target.parent), "log": log}
        log(paid["runner"].billing_note())
        ladder = {**paid, "select": values or []} if "values" in steps else None
    elif not no_agent or ask_links:
        from . import summarize as in_words
        in_words.register()             # its step in the run budget, before the run is opened
        from .. import budget, verdicts
        from ..agent import billing, get_runner
        runner = get_runner(None)
        run = budget.Run(target.parent, budget_usd if budget_usd is not None else settings_of(cfg)["budget_usd"],
                         settings=budget.agent_settings((cfg or {}).get("agent")), billing=billing(runner)["billing"])
        log(runner.billing_note())
        paid = {"runner": run.wrap(runner), "answers": verdicts.Answers(target.parent), "log": log}
        ladder = {**paid, "select": values or []} if not no_agent and "values" in steps else None
    from . import join
    role_runner = paid["runner"] if paid and not no_agent and not stored_only and "areas" in steps else None
    from .schedule import Schedule
    schedule = Schedule(run, steps if not no_agent else (), len(roots), checks=settings_of(cfg)["page_check"], links=ask_links)
    maps = []
    for index, r in enumerate(roots, 1):
        if progress:
            progress(f"Reading repository {index} of {len(roots)} · {r.name}")
        schedule.start("repo")
        maps.append(build_map(r, progress=progress, commit=commit if len(roots) == 1 else "",
                              config=cfg if r == root else load_config(r), ladder=ladder, role_runner=role_runner))
    m = join.merge(maps)
    del maps
    if progress:
        progress("Connecting repositories and services")
    j = join.join(m)
    from . import gqllink
    g = gqllink.join(m, settings_of(cfg)["graphql_nested"])
    if g:
        m.product["graphql"]["counts"] = g
        j["graphql"] = g.get("operations_linked", 0)
    from . import flows, loose       # workflow starts to their workers; what the connected code leaves open
    j.update({k: v for k, v in flows.join(m, {r.name: r for r in roots}).items() if v})
    j.update({f"loose: {k}": v for k, v in loose.apply(m).items()})
    from . import pairs              # the same formula worked out in two places
    m.product["same_value"] = pairs.add(m)
    from . import summarize          # each value in plain words (parsed); with --agent, the values worked out in code too
    m.product["in_words"] = summarize.apply(m)
    from . import components         # what is on each page: charts, tables, tiles, lists, forms and the calls behind them
    if progress:
        progress("Matching page fields to data sources")
    m.product["in_words"]["pages"] = components.apply(m, {r.name: r for r in roots}, settings_of(cfg)["spa_depth"],
                                                       flow_depth=settings_of(cfg)["flow_depth"])
    from . import fieldmap           # which value fills which field of a route's response, for the fields the blocks read
    m.product["in_words"]["fields"] = fieldmap.apply(m, {r.name: r for r in roots})
    if settings_of(cfg)["page_client_calc"]:
        from . import clientcalc     # the arithmetic a block's own front-end code does on the data it reads
        m.product["in_words"]["client"] = clientcalc.apply(
            m, {r.name: r for r in roots}, tiles_only=settings_of(cfg)["page_client_calc"] == "tiles")
    page_stats = summarize.blocks_apply(m)
    if not page_stats.get("not_asked"):
        schedule.skip_pages()
    from . import areas, entrylines  # entry points grouped into areas; with --agent, by purpose, and a line on each
    areas.apply(m, settings_of(cfg))
    if paid and not no_agent:
        if "areas" in steps:
            schedule.start("areas")
            if progress:
                progress("Grouping entry points")
            areas.register()
            areas.run(m, **paid, cwd=target.parent, settings=settings_of(cfg))
        if "lines" in steps:
            schedule.start("lines")
            if progress:
                progress("Explaining entry points")
            entrylines.register()
            entrylines.run(m, **paid, roots={r.name: r for r in roots}, cwd=target.parent, settings=settings_of(cfg))
        if "values" in steps:
            schedule.start("values")
            if progress:
                progress("Explaining calculations")
            m.product["in_words"]["read"] = summarize.run(m, **paid, cwd=target.parent)
            summarize.apply(m)
        if "pages" in steps:
            schedule.start("pages")
            if progress:
                progress("Explaining page calculations")
            named = {r.name: r for r in roots}
            m.product["in_words"]["page_explanations"] = summarize.blocks_run(
                m, **paid, cwd=target.parent, roots=named, settings=settings_of(cfg))
            if settings_of(cfg)["page_check"]:
                if progress:
                    progress("Checking explanations against source code")
                m.product["in_words"]["page_checks"] = summarize.blocks_check(
                    m, **paid, cwd=target.parent, roots=named)
        m.product["steps"] = steps
    if estimate:
        import json as _json
        found = est.build(m, m.product.pop("ladder", None), roots={r.name: r for r in roots}, answers=ladder["answers"],
                          settings=settings_of(cfg))
        (target.parent / est.FILE).parent.mkdir(parents=True, exist_ok=True)
        (target.parent / est.FILE).write_text(_json.dumps(found, indent=1))
        log("estimate of the paid steps: " + ", ".join(f"{v['label'].lower()} {v['calls']} calls ${v['low_usd']:.2f}-${v['high_usd']:.2f}"
                                                              for v in found["steps"].values()) + " (est.)")
    from . import define             # the same value worked out in several ways: which is the definition?
    loose.add(m, define.questions(m))
    schedule.start("links")
    if ask_links and paid:
        from . import linkread
        m.product["links_read"] = linkread.run(m, {r.name: r for r in roots}, **paid)
    from . import coverage
    coverage.finish(m, settings_of(cfg))
    if progress:
        progress("Saving the map")
    if paid and not stored_only:
        m.product["agent_calls"] = _agent_calls(run.calls)
    m.save(target)
    if len(roots) > 1 or j.get("http") or j.get("unconnected"):
        log("across repositories: " + ", ".join(f"{k} {v}" for k, v in j.items() if v))
    c = m.counts()
    r = c["records_by_rung"]
    log(f"{c.get('entry', 0)} entry points, {c.get('store', 0)} stores, {c['links']} links, "
               f"{c['records']} records (rung 1/2/3: {r.get('1', 0)}/{r.get('2', 0)}/{r.get('3', 0)}) -> {target}")
    lad = m.product.get("ladder")
    for name, lad in ((lad or {}).items() if len(roots) > 1 else [("", lad)] if lad else []):
        v, h = lad["values"], lad["helpers"]
        log(f"{name + ': ' if name else ''}in code: values rung 1/2/3 {v['1']}/{v['2']}/{v['3']}, helpers {h['1']}/{h['2']}/{h['3']}; "
                   f"{lad['calls']} calls, {lad['cached']} answers reused, ${lad['cost_usd']:.2f} (estimate)")
    log("\n".join(coverage.table(m.product["coverage"])))
    if len(roots) == 1:     # the call graph beside the map: every function, its callers, fingerprints, edits (callgraph.py)
        if progress:
            progress("Indexing function calls")
        from .. import callgraph
        try:
            g = callgraph.build(root)
            p = callgraph.write(g, target.parent)
            log(f"call graph: {len(g.fns):,} functions, {p.stat().st_size / 1e6:.1f} MB -> {p}")
        except Exception as e:      # noqa: BLE001 -- the map stands without it
            log(f"call graph not written ({type(e).__name__}: {str(e)[:200]})")


    if paid and not stored_only:
        counts = m.product["agent_calls"]
        c["incomplete_calls"] = sum(row["failed"] + row["not_started"] for row in counts.values())
        if counts:
            names = {"areas": "product areas", "lines": "entry points", "values": "calculations", "pages": "page explanations"}
            log("Agent calls by task (this run)")
            for name, row in counts.items():
                log(f"  {names.get(name, name)}: {row['done']} completed, {row['failed']} failed, {row['not_started']} skipped")
        else:
            log("No new agent calls were needed.")
        if c["incomplete_calls"]:
            fallback = "budget reserved for other tasks" if any(c.get("reason") == "kept" for c in run.calls) else "agent calls unfinished"
            why = {"budget": "budget reached", "usage_limit": "usage limit reached"}.get(run.stopped_first, fallback)
            log(f"Partial agent analysis ({why}). Map saved. Rerun with the same output directory to reuse saved answers.")
    return c


@arch_app.command("coverage")
def coverage_cmd(mapdir: Path = typer.Argument(Path("."), help="The map's directory (holding archmap.json), or a repository root"),
                 fmt: str = typer.Option("md", "--format", help="md or json"),
                 repo: str = typer.Option("", "--repo", help="One repository of a joined map")):
    """How much of each repository the map read: read N of M per line, and what it did not read and why."""
    import json
    from . import coverage
    target = mapdir / "archmap.json" if (mapdir / "archmap.json").exists() else _map_path(mapdir, None)
    if not target.exists():
        typer.echo(f"No map at {target}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    m = Map.load(target)
    cov = m.product.get("coverage") if (m.product.get("coverage") or {}).get("version") else coverage.finish(m)
    if fmt == "json":
        typer.echo(json.dumps(cov, indent=1, ensure_ascii=False))
    elif repo:
        typer.echo("\n".join(coverage.table(cov, repo)))
    else:
        typer.echo("\n".join(coverage.lines_md(cov)))


def _load(path: Path, out: Optional[Path]) -> Map:
    target = _map_path(path, out)
    if not target.exists():
        typer.echo(f"No map at {target}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    return Map.load(target)


@arch_app.command("export")
def export_cmd(path: Path = typer.Argument(Path(".")), out: Optional[Path] = typer.Option(None, "--out"),
               depth: str = typer.Option("line", "--depth", help="line, clauses or path"),
               fmt: str = typer.Option("md", "--format", help="md, json or audit")):
    """The map as text, one line per thing; deeper levels add clauses, then the code path."""
    from .export import DEPTHS, render
    if depth not in DEPTHS or fmt not in ("md", "json", "audit"):
        raise typer.BadParameter("depth: line, clauses or path; format: md, json or audit")
    typer.echo(render(_load(path, out), depth, fmt))


def _one(kind: str, name: str, path: Path, out: Optional[Path], depth: str) -> None:
    from .export import lines
    m = _load(path, out)
    q = name.lower()
    ids = {t["id"] for t in m.of_type(kind) if q in t["name"].lower() or q in t["id"].lower()}
    if not ids:
        typer.echo(f"No {kind} matches {name!r}.")
        raise typer.Exit(1)
    typer.echo("\n".join(lines(m, depth, only=ids)))


@arch_app.command("value")
def value_cmd(name: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
              depth: str = typer.Option("clauses", "--depth")):
    """How one value is worked out."""
    _one("value", name, path, out, depth)


@arch_app.command("store")
def store_cmd(name: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
              depth: str = typer.Option("clauses", "--depth")):
    """Who fills, writes and reads a store, and how often it is filled."""
    _one("store", name, path, out, depth)


def _answers(path: Path, out: Optional[Path]):
    from ..cli import load_config
    from .mcp import answers_for
    try:
        return answers_for(path, out, load_config(path.resolve()))
    except FileNotFoundError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1)


@arch_app.command("find")
def find_cmd(q: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
             full: bool = typer.Option(False, "--full", help="No length cap")):
    """What computes, shows, writes or reads X."""
    typer.echo(_answers(path, out).find(q, full))


@arch_app.command("who")
def who_cmd(store: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
            full: bool = typer.Option(False, "--full")):
    """Who writes and reads a store, and the values worked out from it."""
    typer.echo(_answers(path, out).who(store, full))


@arch_app.command("before")
def before_cmd(change: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
               full: bool = typer.Option(False, "--full")):
    """About to change X: what depends on it and the places that must change with it."""
    typer.echo(_answers(path, out).before(change, full))


@arch_app.command("mcp")
def mcp_cmd(path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """The three answers as tools of a local MCP server (stdio): arch_find, arch_who, arch_before."""
    from .mcp import serve
    serve(_answers(path, out))


@arch_app.command("entry")
def entry_cmd(name: str, path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out"),
              depth: str = typer.Option("clauses", "--depth")):
    """One entry point: trigger, reads, logic, effects."""
    _one("entry", name, path, out, depth)


@arch_app.command("view")
def view_cmd(mapdir: Path = typer.Argument(Path("."), help="A built map folder (or its archmap.json), or a repository with its .codecop map"),
             out: Optional[Path] = typer.Option(None, "--out", help="Where the page goes (default: archview beside the map)"),
             rows: int = typer.Option(40, "--rows", help="Values on the business-logic overview (the ones that matter first)")):
    """The map as a page: a folder of plain files to open in a browser (no server, no network)."""
    from . import view
    f = view.map_file(mapdir.resolve())
    if f is None:
        typer.echo(f"No map at {mapdir}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    m, built_at = view.load(f)
    try:        # the accepted definitions of values, when the map sits beside a learnings store
        from .define import store_for
        store = store_for(f.parent.parent if f.parent.name == ".codecop" else f.parent, f.parent)
    except Exception:       # noqa: BLE001
        store = None
    got = view.write(m, (out or f.parent / "archview").resolve(), built_at=built_at, store=store, overview_rows=rows)
    mb = lambda n: f"{n / 1e6:.1f} MB"      # noqa: E731
    typer.echo(f"{got['entries']} entry points, {got['stores']} stores, {got['values']} values -> {got['out']}/index.html")
    typer.echo(f"first screen {got['sizes']['index'] / 1e3:.0f} kB, names {got['sizes']['names'] / 1e3:.0f} kB, "
               f"detail {mb(got['total'])} in {sum(c[0] for c in got['chunks'].values())} files, loaded when opened")


@arch_app.command("digest")
def digest_cmd(mapdir: Path = typer.Argument(Path("."), help="A built map folder (or its archmap.json)"),
               out: Optional[Path] = typer.Option(None, "--out", help="Write the JSON here (default: print it)")):
    """The map as short text in JSON: areas, one line per entry point, values in words, the coverage summary."""
    import json
    from . import digest, view
    f = view.map_file(mapdir.resolve())
    if f is None:
        typer.echo(f"No map at {mapdir}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    text = json.dumps(digest.build(Map.load(f)), indent=1, ensure_ascii=False)
    if out is None:
        typer.echo(text)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)


@arch_app.command("areas")
def areas_cmd(mapdir: Path = typer.Argument(Path("."), help="A built map folder (or its archmap.json)"),
              no_agent: bool = typer.Option(True, "--no-agent/--agent", help="Areas by folder, or by purpose with one model call per repository (paid)"),
              budget_usd: Optional[float] = typer.Option(None, "--budget", help="Most the model may spend (estimate at API rates)"),
              estimate: bool = typer.Option(False, "--estimate", help="With --agent: print the calls and stop before paying")):
    """The map's entry points grouped into areas, each with what it takes in, works out and writes: the top of the overview."""
    from ..cli import load_config
    from . import areas, view
    from .. import verdicts
    f = view.map_file(mapdir.resolve())
    if f is None:
        typer.echo(f"No map at {mapdir}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    m, cfg = Map.load(f), load_config(f.parent)
    got = areas.apply(m, settings_of(cfg))
    typer.echo(f"{got['areas']} areas by folder over {got['entries'] - got['tooling']} entry points; {got['tooling']} build, test and ship")
    runner = None
    if not no_agent and not estimate:
        from .. import budget
        from ..agent import billing, get_runner
        areas.register()
        r0 = get_runner(None)
        run = budget.Run(f.parent, budget_usd if budget_usd is not None else settings_of(cfg)["budget_usd"],
                         settings=budget.agent_settings((cfg or {}).get("agent")), billing=billing(r0)["billing"])
        typer.echo(r0.billing_note())
        runner = run.wrap(r0)
    areas.run(m, runner, verdicts.Answers(f.parent), typer.echo, cwd=f.parent, estimate=estimate, settings=settings_of(cfg))
    if not estimate:
        m.save(f)


@arch_app.command("lines")
def lines_cmd(mapdir: Path = typer.Argument(Path("."), help="A built map folder (or its archmap.json)"),
              roots: list[Path] = typer.Option(..., "--root", help="The repository root (repeatable): the code each line is read from"),
              no_agent: bool = typer.Option(True, "--no-agent/--agent", help="Stored lines only, or ask the model for the rest (paid)"),
              budget_usd: Optional[float] = typer.Option(None, "--budget", help="Most the model may spend (estimate at API rates)"),
              estimate: bool = typer.Option(False, "--estimate", help="Print the calls and stop before paying"),
              only: str = typer.Option("", "--only", help="Only areas whose name matches this pattern")):
    """One line on each entry point that does work: what it takes in, works out, and where the result goes."""
    from ..cli import load_config
    from . import areas, entrylines, view
    from .. import verdicts
    f = view.map_file(mapdir.resolve())
    if f is None:
        typer.echo(f"No map at {mapdir}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    m, cfg = Map.load(f), load_config(f.parent)
    if not m.product.get("areas"):
        areas.apply(m, settings_of(cfg))
    runner = None
    if not no_agent and not estimate:
        from .. import budget
        from ..agent import billing, get_runner
        entrylines.register()
        r0 = get_runner(None)
        run = budget.Run(f.parent, budget_usd if budget_usd is not None else settings_of(cfg)["budget_usd"],
                         settings=budget.agent_settings((cfg or {}).get("agent")), billing=billing(r0)["billing"])
        typer.echo(r0.billing_note())
        runner = run.wrap(r0)
    entrylines.register()
    entrylines.run(m, runner, verdicts.Answers(f.parent), typer.echo, roots={r.resolve().name: r.resolve() for r in roots},
                   cwd=f.parent, estimate=estimate, settings=settings_of(cfg), only=only)
    if not estimate:
        m.save(f)


@arch_app.command("summarize")
def summarize_cmd(mapdir: Path = typer.Argument(Path("."), help="A built map folder (or its archmap.json), or a repository with its .codecop map"),
                  no_agent: bool = typer.Option(True, "--no-agent/--agent", help="Parsed sentences only, or also a model for values worked out in code (paid)"),
                  budget_usd: Optional[float] = typer.Option(None, "--budget", help="Most the model may spend (estimate at API rates)"),
                  values: Optional[list[str]] = typer.Option(None, "--values", help="With --agent: only values whose name matches this pattern (repeatable)"),
                  roots: Optional[list[Path]] = typer.Option(None, "--root", help="A repository root (repeatable): read what is on each page (charts, tables, tiles, forms)"),
                  pages: str = typer.Option("", "--pages", help="With --agent: put only the pages whose route matches this pattern in words"),
                  no_values: bool = typer.Option(False, "--pages-only", help="With --agent: skip the values, ask only for the pages"),
                  estimate: bool = typer.Option(False, "--estimate", help="With --agent: print how many calls and the estimate, and stop before paying"),
                  trace_blocks: Optional[bool] = typer.Option(None, "--trace-blocks/--no-trace-blocks", help="With --agent and --root: ask which call feeds a calculated block the reader could not trace (default: the page_trace setting)")):
    """Each value in plain words, stored in the map: one sentence, the rule as a few clauses, what differs between places.
    With --root: what is on each page; with --agent: one line per chart, table, tile, list or form (best model tier)."""
    from ..cli import load_config
    from . import summarize, view
    f = view.map_file(mapdir.resolve())
    if f is None:
        typer.echo(f"No map at {mapdir}: run `codecop arch build` first.", err=True)
        raise typer.Exit(1)
    m = Map.load(f)
    got = summarize.apply(m)
    typer.echo(f"{got['sentences']} values in words from their statements, {got['none']} without, {got['groups_compared']} groups compared")
    if roots:
        from . import components
        cfg0 = settings_of(load_config(f.parent))
        c = components.apply(m, {r.resolve().name: r.resolve() for r in roots}, cfg0["spa_depth"], flow_depth=cfg0["flow_depth"])
        typer.echo(f"{c['pages_read']} of {c['pages']} pages read: {c['blocks']} blocks ({c['with_calls']} with their own data call, "
                   f"{c['handed']} handed their page's one call, {c['which']} on a page whose calls could not be told apart, {c['no_call']} with no call found)")
        from . import fieldmap
        fm = fieldmap.apply(m, {r.resolve().name: r.resolve() for r in roots})
        if cfg0["page_client_calc"]:
            from . import clientcalc
            cc = clientcalc.apply(m, {r.resolve().name: r.resolve() for r in roots}, tiles_only=cfg0["page_client_calc"] == "tiles")
            typer.echo(f"arithmetic in the blocks' own code: {cc['with_arithmetic']} of {cc['blocks']} blocks, {cc['kept']} expressions kept")
        typer.echo(f"response fields the blocks read: {fm['pairs']} looked at, {fm['unique']} filled by one value, {fm['several']} by several, "
                   f"{fm['none']} not followed to a value; response object found on {fm['routes']} routes, not on {fm['routes_missing']}")
    summarize.blocks_apply(m)
    if no_agent:        # the lines a paid run stored for blocks that have not changed: used again, nothing asked
        from .. import verdicts as _verdicts
        st0, named0 = settings_of(load_config(f.parent)), {r.resolve().name: r.resolve() for r in roots or []} or None
        if trace_blocks if trace_blocks is not None else st0["page_trace"]:
            summarize.blocks_trace(m, None, _verdicts.Answers(f.parent), typer.echo, roots=named0)
        summarize.blocks_run(m, None, _verdicts.Answers(f.parent), typer.echo, cwd=f.parent, roots=named0, settings=st0)
        if st0["page_check"]:
            summarize.blocks_check(m, None, _verdicts.Answers(f.parent), typer.echo, roots=named0)
    if not no_agent:
        from .. import budget, verdicts
        from ..agent import billing, get_runner
        cfg = load_config(f.parent)
        summarize.register()            # its step in the run budget, before the run is opened
        runner = get_runner(None)
        run = budget.Run(f.parent, budget_usd if budget_usd is not None else settings_of(cfg)["budget_usd"],
                         settings=budget.agent_settings((cfg or {}).get("agent")), billing=billing(runner)["billing"])
        typer.echo(runner.billing_note())
        from .schedule import Schedule
        trace = trace_blocks if trace_blocks is not None else settings_of(cfg)["page_trace"]
        schedule = Schedule(run, ["pages"] if no_values else ["values", "pages"],
                            checks=settings_of(cfg)["page_check"], trace=trace)
        if not (m.product.get("components") or {}).get("pages"):
            schedule.skip_pages()
        if not no_values and not estimate:
            schedule.start("values")
            summarize.run(m, run.wrap(runner), verdicts.Answers(f.parent), typer.echo, select=values or [], cwd=f.parent)
            summarize.apply(m)
        named = {r.resolve().name: r.resolve() for r in roots or []} or None
        if trace:
            schedule.start("trace")
            summarize.blocks_trace(m, run.wrap(runner), verdicts.Answers(f.parent), typer.echo, roots=named, only=pages, cwd=f.parent, estimate=estimate)
        schedule.start("pages")
        summarize.blocks_run(m, run.wrap(runner), verdicts.Answers(f.parent), typer.echo, only=pages, cwd=f.parent, estimate=estimate,
                             roots=named, settings=settings_of(cfg))
        if settings_of(cfg)["page_check"]:      # each line against the block's own code; only a supported line is kept
            summarize.blocks_check(m, run.wrap(runner), verdicts.Answers(f.parent), typer.echo, roots=named, only=pages, cwd=f.parent, estimate=estimate)
    if not estimate:        # an estimate changes nothing on disk
        m.save(f)


# ---- define and conform (define.py) ----------------------------------------------------------------------------------------

def _store(path: Path, out: Optional[Path]):
    from .define import store_for
    return store_for(path.resolve(), _map_path(path, out).parent)


def _value_id(m: Map, q: str) -> str:
    if q in m.things:
        return q
    recs = {r["of"] for r in m.records if r.get("of")}
    low = q.lower()
    hits = [v for v in recs if v.lower().endswith(low) or (m.things.get(v) or {}).get("name", "").lower() == low]
    if len(hits) != 1:
        hits = hits or [v for v in recs if low in v.lower()]
        typer.echo(f"{len(hits)} values match {q!r}" + (": give one id\n" + "\n".join(sorted(hits)[:20]) if hits else "."), err=True)
        raise typer.Exit(1)
    return hits[0]


@arch_app.command("define")
def define_cmd(value: str = typer.Argument(..., help="A value id (as `arch value` and `arch conform` show it), or its name"),
               name: str = typer.Option("", "--name", help="The name people use for it (default: from the code)"),
               path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """Accept a value's current record as THE definition; every other place that works out the value is compared with it."""
    from .. import learnings
    from . import define
    m = _load(path, out)
    vid = _value_id(m, value)
    store = _store(path, out)
    try:
        e, old = define.define(m, store, vid, name=name, by=learnings.user_label(path.resolve()))
    except (ValueError, learnings.Refused) as ex:
        typer.echo(str(ex), err=True)
        raise typer.Exit(1)
    typer.echo(f"{e['id']}" + (f" (replaces {', '.join(old)})" if old else ""))
    typer.echo("\n".join(define.conform_lines(m, store, vid)))


@arch_app.command("definitions")
def definitions_cmd(path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """The definitions, one line each, with whether the defined value's code changed since it was accepted."""
    from . import define
    target = _map_path(path, out)
    typer.echo("\n".join(define.definitions_lines(Map.load(target) if target.exists() else None, _store(path, out))))


@arch_app.command("conform")
def conform_cmd(value: str = typer.Option("", "--value", help="One definition (its value id or name)"),
                path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """Every place that works out a defined value: conforms, departs (only the difference), or cannot tell."""
    from . import define
    typer.echo("\n".join(define.conform_lines(_load(path, out), _store(path, out), value)))


@arch_app.command("questions")
def questions_cmd(path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """What the map cannot settle, most entry points first; `arch answer N a` answers a definition question."""
    from . import define
    qs = define.open_questions(_load(path, out), _store(path, out))
    typer.echo("\n".join(define.question_lines(qs)) or "No open questions.")


@arch_app.command("answer")
def answer_cmd(number: int = typer.Argument(..., help="The question's number in `arch questions`"),
               choice: str = typer.Argument(..., help="The letter of the place that is the definition"),
               name: str = typer.Option("", "--name", help="The name people use for the value"),
               path: Path = typer.Option(Path("."), "--path"), out: Optional[Path] = typer.Option(None, "--out")):
    """Answer "which is the definition?": the chosen place's record becomes the definition."""
    from .. import learnings
    from . import define
    m = _load(path, out)
    store = _store(path, out)
    qs = define.open_questions(m, store)
    q = qs[number - 1] if 0 < number <= len(qs) else None
    cs = (q or {}).get("choices") or []
    k = ord(choice.strip().lower()[:1] or "?") - 97
    if not q or not cs or not 0 <= k < len(cs):
        typer.echo("No such question or choice: see `codecop arch questions`.", err=True)
        raise typer.Exit(1)
    e, _ = define.define(m, store, cs[k]["value"], name=name or q.get("name", ""), by=learnings.user_label(path.resolve()),
                         source={"ask": q["key"][:80]})
    typer.echo(e["id"])
    typer.echo("\n".join(define.conform_lines(m, store, cs[k]["value"])))


def _map_at(root: Path, sha: Optional[str], cache: Path, cfg: dict, ladder: Optional[dict], tag: str = "") -> Map:
    """The map of one repository at a commit (built from an archive of it; the checkout is not touched) or of its
    working tree. Kept in `cache` by commit (and `tag`: which functions the ladder read), unless the budget cut it."""
    import shutil
    import subprocess
    import tarfile
    import tempfile
    from .define import not_read
    f = cache / f"{sha}{'-' + tag if tag else ''}.json" if sha else None
    if f is not None and f.exists():
        return Map.load(f)
    if sha is None:
        return build_map(root, commit="", config=cfg, ladder=ladder)
    tmp = Path(tempfile.mkdtemp(prefix="codecop-after-"))
    try:
        dest = tmp / root.name
        dest.mkdir()
        tar = tmp / "src.tar"
        subprocess.run(["git", "-C", str(root), "archive", "--format=tar", "-o", str(tar), sha], check=True)
        with tarfile.open(tar) as t:
            t.extractall(dest, filter="data")
        tar.unlink()
        m = build_map(dest, commit=sha, config=cfg, ladder=ladder)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not not_read(m):
        cache.mkdir(parents=True, exist_ok=True)
        m.save(f)
    return m


def _with_others(m: Map, whole: Optional[Map], repo: str) -> Map:
    """One repository's map with the other repositories of the stored map, and the same-value pairs worked out again."""
    from . import pairs
    if whole is not None and len(whole.product.get("repos") or []) > 1:
        mine = lambda i: i.split(":", 1)[-1].split("/", 1)[0] == repo       # noqa: E731
        m = Map(repo=m.repo, commit=m.commit, things={**{k: t for k, t in whole.things.items() if not mine(k)}, **m.things},
                links=[l for l in m.links if l["type"] != "same_value"],
                records=[r for r in whole.records if not mine(r.get("of") or "")] + m.records, product=m.product)
    else:
        m.links = [l for l in m.links if l["type"] != "same_value"]
    pairs.add(m)
    return m


@arch_app.command("after")
def after_cmd(base: str = typer.Option(..., "--base", help="The commit or branch the change starts from"),
              head: Optional[str] = typer.Option(None, "--head", help="The changed commit (default: the working tree)"),
              path: Path = typer.Option(Path("."), "--path", help="The repository that changed"),
              out: Optional[Path] = typer.Option(None, "--out", help="The map directory (definitions, stored answers)"),
              no_agent: bool = typer.Option(False, "--no-agent/--agent", help="Parsed only: values worked out in code cannot be told"),
              budget_usd: Optional[float] = typer.Option(None, "--budget", help="Most the model may spend on changed functions (estimate)"),
              fmt: str = typer.Option("md", "--format", help="md or json")):
    """A change against the definitions: a defined value whose own record changed, a place that now departs, a new place.
    Exit code 1 when one of them is found (a CI check), 0 when nothing departs."""
    import json as _json
    import subprocess
    from ..cli import load_config
    from . import define
    root = path.resolve()
    target = _map_path(path, out)
    store = _store(path, out)
    if not define.definitions(store):
        typer.echo("No definitions: nothing to check (`codecop arch define VALUE`).")
        return
    cfg = load_config(root)

    def rev(r: str) -> str:
        return subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", r + "^{commit}"],
                              capture_output=True, text=True, check=True).stdout.strip()
    try:
        bsha, hsha = rev(base), (rev(head) if head else None)
    except subprocess.CalledProcessError:
        typer.echo(f"Not a commit here: {base}" + (f" or {head}" if head else ""), err=True)
        raise typer.Exit(2)
    import functools
    import hashlib
    hk = define.hunks(root, bsha, hsha)
    side = {s: {f: r[s] for f, r in hk.items() if r[s]} for s in ("old", "new")}
    tag = {s: hashlib.sha256(_json.dumps(side[s], sort_keys=True).encode()).hexdigest()[:10] for s in side}
    ladder: dict = {}
    if not no_agent:
        from .. import budget, verdicts
        from ..agent import billing, get_runner
        runner = get_runner(None)
        run = budget.Run(target.parent, budget_usd if budget_usd is not None else settings_of(cfg)["budget_usd"],
                         settings=budget.agent_settings((cfg or {}).get("agent")), billing=billing(runner)["billing"])
        ladder = {"runner": run.wrap(runner), "answers": verdicts.Answers(target.parent), "log": lambda s: None}
    lad = lambda s: {**ladder, "run": functools.partial(define.run_touched, ranges=side[s])} if ladder else None     # noqa: E731
    whole = Map.load(target) if target.exists() else None
    cache = target.parent / "after"
    base_m = _with_others(_map_at(root, bsha, cache, cfg, lad("old"), tag["old"] if ladder else ""), whole, root.name)
    head_m = _with_others(_map_at(root, hsha, cache, cfg, lad("new"), tag["new"] if ladder else ""), whole, root.name)
    rows, counts = define.after(base_m, head_m, store, hk)
    cut = define.not_read(base_m) + define.not_read(head_m)
    if cut:
        rows.append({"kind": "not read", "flag": False, "name": "", "at": "",
                     "text": f"{cut} values not read by the model (budget): run again to resume from the stored answers"})
    if fmt == "json":
        typer.echo(_json.dumps({"base": bsha, "head": hsha or "working tree", "counts": counts, "rows": rows}, indent=1))
    else:
        typer.echo("\n".join(define.after_lines(rows, counts, f"{root.name} {bsha[:7]}..{(hsha or 'working tree')[:7]}")))
    if any(r["flag"] for r in rows):
        raise typer.Exit(1)


@arch_app.command("change")
def change_cmd(base: Optional[str] = typer.Option(None, "--base", help="The branch or commit the change starts from (default: "
                                                   "[prove] base, else origin/HEAD, origin/main, main ...); read from its merge base"),
               head: Optional[str] = typer.Option(None, "--head", help="The changed commit (default: the working tree)"),
               path: Path = typer.Option(Path("."), "--path", help="The repository that changed"),
               title: str = typer.Option("", "--title", help="The pull request's title, to compare with"),
               description: Optional[str] = typer.Option(None, "--description", help="The pull request's description, to compare "
                                                         "with (default: the change's commit messages)"),
               no_model: bool = typer.Option(False, "--no-model", help="No model: the entry points touched and the changed lines in each"),
               into_map: bool = typer.Option(False, "--into-map", help="Write the entry points' clauses as they are now into the "
                                             "map (a merged change; needs --head and a built map)"),
               fmt: str = typer.Option("md", "--format", help="md or json")):
    """The logic change: per entry point the change reaches (the map's entry points), what it did before and does now, in
    plain clauses; changes the description does not mention; changed lines no clause describes. The top of a review,
    not a replacement for reading the code. One model call ([logic] max_usd, default $0.50); stored answers are reused."""
    import json as _json
    from ..cli import load_config
    from ..proofs import change as PC, settings_of as prove_settings
    from . import change as C
    root = path.resolve()
    cfg = load_config(root)
    try:
        ref = PC.base_ref(root, base, prove_settings(cfg).get("base") or "")
        rec = C.run_local(root, ref, head, config=cfg, title=title, body=description, use_model=not no_model,
                          log=lambda s: typer.echo(s, err=True))
    except (C.ChangeError, PC.ChangeError) as e:
        typer.echo(f"The change could not be read: {e}", err=True)
        raise typer.Exit(2)
    if into_map:
        target = C.map_file(root)
        if target is None or not head:
            typer.echo("--into-map needs a built map (`codecop arch build`) and --head (a commit).", err=True)
        else:
            n = C.write_back(target, rec, source=f"logic change {rec['base'][:8]}..{rec['head'][:8]}")
            rec.setdefault("map", {})["written"] = n
            typer.echo(f"{n} entry point record{'s' if n != 1 else ''} written to {target}", err=True)
    typer.echo(_json.dumps(rec, indent=1, ensure_ascii=False) if fmt == "json" else C.text(rec))
