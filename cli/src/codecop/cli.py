"""CodeCop command line."""

from __future__ import annotations

import hashlib
import json
from . import statedir
import re
import os
import sys
from collections import Counter
import time
import tomllib
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, crashlog, live, livescan
from . import stages as stages_mod
from .agent import DEFAULT_AGENT

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Find, rank and test database query optimizations.")


class _Console(Console):
    def rule(self, title="", *a, **kw):
        crashlog.PHASE = re.sub(r"\[/?[a-z ]+\]", "", str(title)).strip()[:80] or crashlog.PHASE   # last-chance records name it
        return super().rule(title, *a, **kw)


console = _Console()
err = Console(stderr=True)
# The run a scan reports to while it works. Stage commands call _event(); outside a reported scan it does nothing.
LIVE: live.NullRun = live.NullRun()


def _event(stage: str, status: str, name: str, message: str = "", data: dict | None = None) -> None:
    LIVE.emit(stage, status, f"{stage}.{name}", message, data)
    livescan.observe(stage, status, name, data)     # the scan page's passes (livescan.py)


# the scan page's events (pass.*, result.*, coverage.flow) go to the same run
livescan.SINK = lambda *event: LIVE.emit(*event)


def load_config(root: Path) -> dict:
    """codecop.toml of the repository, with the tables of the file CODECOP_CONFIG names (if set) laid over it, key by key:
    settings for one run without touching the repository."""
    import os
    from . import formerly
    path = formerly.repo_config(root)
    out = tomllib.loads(path.read_text()) if path.exists() else {}
    extra = os.environ.get("CODECOP_CONFIG", "").strip()
    if extra and Path(extra).exists():
        for k, v in tomllib.loads(Path(extra).read_text()).items():
            out[k] = {**out[k], **v} if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    if os.environ.get("CODECOP_LLM_AGENT") == "1":
        # `codecop scan --llm-agent`, or a hosted scan with the setting agent.llm_questions on: the llm kind's agent questions
        kinds = out["kinds"] = dict(out.get("kinds") or {}) if isinstance(out.get("kinds"), dict) else {}
        kinds["llm"] = {**(kinds.get("llm") if isinstance(kinds.get("llm"), dict) else {}), "agent_on": True}
    return out


# The run budget a scan spends under (budget.py): one ceiling and one ledger for every paid step. A stage command run on
# its own opens one of its own (_paid_step); inside a scan they all share the scan's.
RUN = None
# The engines of a multi-engine scan side by side ([scan] engines_side_by_side): one budget.Pool (one gate, one budget, one
# sandbox at a time) made before their processes start. None otherwise.
POOL = None
# Set by `codecop scan` while its bench runs: writes the report of what is measured so far when the time budget is reached.
REPORT_SO_FAR = None
# Set by `codecop scan` and `codecop review` around their report: () -> the runner the review of the measured fixes asks
# through (sceptic.py), and what it asks again. None: a report applies the stored reviews and asks nobody.
REVIEWER = None
REVIEW_FRESH = False
# `codecop scan --top-up`: the same out dir continued with new money for what the budget left (topup.py); the hunts
# continue over the entry points no pass read
TOP_UP = False
# `codecop scan --area N|PATH|wins`: one step of the size plan (sizeplan.py), as a top-up of that area when the out dir
# holds a scan
AREA: str | None = None
# What measures on this machine (the bench's sandbox, a kind's verifier) runs one at a time, so the steps and engines that
# run side by side never load or time two things at once; the pool's lock when engines run side by side.
import threading as _threading  # noqa: E402
MEASURE_LOCK = _threading.RLock()
MEASURE_WAITED: dict = {}           # what waited for MEASURE_LOCK -> seconds (timings.json: not the sandbox's own time)
KIND_SANDBOX_LOCK = _threading.Lock()   # a kind whose verifier has a sandbox of its own (transaction): one at a time


class _measuring:
    """`with _measuring("bench"):` the one-at-a-time turn on the sandbox (MEASURE_LOCK); the wait is counted apart."""

    def __init__(self, what: str = "bench"):
        self.what = what

    def __enter__(self):
        from . import enginesplit
        # engines measuring at the same time (enginesplit.py): this engine's own turn only
        lock = POOL.sandbox if POOL is not None and not enginesplit.together() else MEASURE_LOCK
        t = time.monotonic()
        lock.acquire()
        MEASURE_WAITED[self.what] = MEASURE_WAITED.get(self.what, 0.0) + time.monotonic() - t
        self.lock = lock
        return self

    def __exit__(self, *exc):
        self.lock.release()
        return False


def _agent_cfg(root: Path) -> dict:
    from . import agent as agent_mod, budget as budget_mod
    try:
        agent_mod.configure(load_config(root).get("agent"))       # [agent] provider and model, under --agent and --model
        return budget_mod.agent_settings(load_config(root).get("agent"), load_config(root).get("review"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)


def _budget_of(root: Path, budget: Optional[str], max_budget: Optional[float], *, changed: bool = False) -> tuple[bool, float | None, str]:
    """(typed on the command line, the run budget, where it came from). `--max-budget-usd` is the deprecated name of
    `--budget`. Not typed: `[agent] budget_usd` (or pr_budget_usd for a `--changed-since` scan) from codecop.toml, else the default."""
    from . import budget as budget_mod
    try:
        given, value = budget_mod.parse_budget(budget if isinstance(budget, (str, int, float)) and not isinstance(budget, bool) else None)
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    if given:
        return True, value, "--budget"
    if isinstance(max_budget, (int, float)) and not isinstance(max_budget, bool):
        return True, float(max_budget), "--max-budget-usd"
    s = _agent_cfg(root)
    cfg = (load_config(root).get("agent") or {})
    key = "pr_budget_usd" if changed else "budget_usd"
    from . import prbudget
    if changed and prbudget._env_float(prbudget.ENV_FLOOR) is not None:
        return False, prbudget.floor_of(s), "the console's pull-request budget"     # a hosted job: never the checkout's toml
    where = f"codecop.toml [agent] {key}" if key in cfg else ("pull-request default" if changed else "default")
    return False, s[key], where


def _pr_rule_line(rule: dict | None) -> None:
    """The scan's first lines: a pull request's budget scales with its change (prbudget.py), chosen at the plan."""
    if rule:
        console.print(f"pull-request budget: scales with the change, from ${rule['floor_usd']:g} up to the cap ${rule['cap_usd']:g}; "
                      "chosen at the plan, after the first look ([agent] pr_budget_scale; --budget sets it)",
                      markup=False, highlight=False)


def _pr_budget(root: Path, out_dir: Path, items: list[dict], estimator, cfg: dict, budget_usd: float, kinds) -> dict:
    """A pull request's budget from a plan of its queue at the floor (prbudget.py): what reading the whole change once
    and one proof need (the review's reserve as that plan keeps it), clamped to [floor, cap]."""
    from . import budget as budget_mod, huntscope, likely, prbudget, provemore, sceptic
    tier = likely.money(out_dir, load_config(root), estimator.ledger) if huntscope.runs(out_dir, kinds) else 0.0
    keep = sceptic.reserve(load_config(root), estimator.ledger, provemore.to_review(out_dir), cfg["min_call_usd"], budget_usd, tier)
    p = budget_mod.plan([dict(it) for it in items], budget_usd, estimator, concurrency=cfg["concurrency"],
                        items_per_call=cfg["items_per_call"], reserve=(keep, keep))
    rule = prbudget.RULE or {}
    choice = prbudget.choose(prbudget.need_of(p), budget_usd, max(float(rule.get("cap_usd") or 0.0), budget_usd))
    return {**choice, "why": prbudget.why(choice, prbudget.change_size(out_dir))}


def _runner(agent: str, step: str = ""):
    """The agent runner every paid step uses: through the run's ledger and budget when one is open."""
    from . import agent as agent_mod
    inner = agent_mod.get_runner(agent)
    return RUN.wrap(inner, step) if RUN is not None else inner


class _paid_step:
    """`with _paid_step(root, out_dir, budget, max_budget):` a stage command run on its own spends under a run budget and
    a ledger of its own; inside a scan it uses the scan's."""

    def __init__(self, root: Path, out_dir: Path, budget: Optional[str] = None, max_budget: Optional[float] = None):
        self.root, self.out_dir, self.budget, self.max_budget = root, out_dir, budget, max_budget
        self.own = False

    def __enter__(self):
        global RUN
        if RUN is not None:
            return RUN
        from . import budget as budget_mod
        _, value, where = _budget_of(self.root, self.budget, self.max_budget)
        RUN = budget_mod.Run(self.out_dir, value, settings=_agent_cfg(self.root), billing=budget_mod.billing_mode(), basis_text=where)
        self.own = True
        return RUN

    def __exit__(self, *exc):
        global RUN
        if self.own and RUN is not None:
            RUN.save()
            RUN = None
        return False


SCAN_CHOICE: str | None = None      # the over-budget answer of the last single-engine scan (a multi-engine scan reuses it)
SCAN_SET_ASIDE: set = set()         # call sites this scan's sandbox set aside (fixed by rule): never "not asked"
SCAN_CHEAP_SMALL: set = set()       # call sites measured cheap at the baseline pass's small scale: asked last, while budget remains


def _confirm_budget(root: Path, typed: bool, budget_usd: float | None, where: str, *, yes: bool) -> tuple[float | None, str]:
    """A budget from settings above confirm_above_usd is confirmed once per repository (on a terminal, without --yes); typed
    on the command line it is consent. Without a terminal the setting is the owner's decision, made in codecop.toml: it stands."""
    from . import budget as budget_mod
    cfg = _agent_cfg(root)
    if typed or budget_usd is None or budget_usd <= float(cfg["confirm_above_usd"]) or budget_mod.confirmed_budget(root, budget_usd):
        return budget_usd, where
    if budget_mod.interactive() and not yes:
        if typer.confirm(f"The run budget is ${budget_usd:,.2f} ({where}), above ${cfg['confirm_above_usd']:,.0f}. "
                         "Use it for this repository? (asked once)", default=True):
            budget_mod.remember_budget(root, budget_usd)
        else:
            return float(cfg["confirm_above_usd"]), "confirm_above_usd"
    return budget_usd, where


def _over_budget(est_low: float, est_high: float, yes: bool) -> str:
    """The single question, for a stage command on its own: asked only on a terminal, without --yes, when the estimate's
    high end is above what is left of the budget. `budget` (spend what is left, in value order), `all` or `none`."""
    from . import budget as budget_mod
    if RUN is None or RUN.budget is None:
        return "budget"
    left = RUN.remaining() or 0.0
    p = {"over_budget": est_high > left + 1e-9, "est_low_usd": est_low, "est_high_usd": est_high, "budget_usd": left,
         "fit_items": 0, "items": 0}
    if not p["over_budget"]:
        return "budget"
    choice = budget_mod.over_budget_choice(p, RUN.billing, ask=budget_mod.interactive() and not yes,
                                           read=lambda prompt: typer.prompt(prompt.strip(), default="", show_default=False),
                                           write=lambda line: console.print(line, markup=False, highlight=False))
    if choice == "all":
        RUN.budget = None
    return choice


@app.callback()
def main() -> None:
    """CodeCop: query optimization from the repo, tested on a sandbox database."""
    _fork_safe()


def _fork_safe() -> None:
    """macOS: the scan forks (engines side by side, discovery); a child that touches an Objective-C class the parent
    initialized (system proxy settings, keychain) is killed unless the runtime was told at start-up. The process starts
    itself again once with that setting; elsewhere, or when it is set, nothing happens."""
    if sys.platform != "darwin" or os.environ.get("OBJC_DISABLE_INITIALIZE_FORK_SAFETY") or not getattr(sys, "orig_argv", None):
        return
    if not _started_as_codecop():
        # called from inside another program (a test runner's CliRunner, an embedding tool): starting that program again
        # would run all of it a second time, out of sight, and end it with that run's code. Set it for the children only
        os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
        return
    env = {**os.environ, "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"}
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(sys.executable, sys.orig_argv, env)
    except OSError:
        os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"   # cannot start again: the children may still be killed


def _started_as_codecop() -> bool:
    """The process was started to run this CLI: the `codecop` command, `python -m codecop...`, or `python -c` code that
    imports codecop. Only then is starting the same command line again the same run."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if spec is not None and spec.name.split(".")[0] == "codecop":
        return True
    if Path(sys.argv[0] or "").stem == "codecop":
        return True
    argv = list(getattr(sys, "orig_argv", None) or [])
    if "-c" in argv[:-1]:
        return "codecop" in argv[argv.index("-c") + 1]
    return False


@app.command()
def version() -> None:
    """Print the codecop version."""
    console.print(__version__)


@app.command()
def discover(
    path: Path = typer.Argument(Path("."), help="Repository to scan."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory for inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    fmt: str = typer.Option("table", "--format", help="table or json (json prints the inventory to stdout)."),
    engine: Optional[str] = typer.Option(None, "--engine", help="Only list call sites for this engine in the table."),
    include: list[str] = typer.Option([], "--path", help="Only scan this sub-path. Repeatable."),
    limit: int = typer.Option(25, "--limit", help="Rows of flagged call sites to print."),
    default_engine: Optional[str] = typer.Option(None, "--default-engine", help="Engine of the statements nothing else decides "
                                                 "(postgres, clickhouse, mysql, sqlite, mssql, oracle). Default: default_engine under "
                                                 "[discover] in codecop.toml, else inferred when the project's drivers name one engine."),
    max_file_bytes: Optional[int] = typer.Option(None, "--max-file-bytes", help="Largest file to read. Default: max_file_bytes under "
                                                 "[discover] in codecop.toml, else 64,000,000. Larger files are listed, never dropped silently."),
    kinds: Optional[str] = typer.Option(None, "--kinds", hidden=True, help="The other kinds of finding whose call sites to record "
                                        "(comma list). Default: every kind on by default. Set by `codecop scan --only/--skip`."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Read every file again: do not use or keep what earlier runs read from "
                                  "unchanged files (the same as CODECOP_FILE_CACHE=off)."),
) -> None:
    """Inventory every database call in the repo. No agent, no sandbox, no network.

    Settings under the discover table of codecop.toml (every limit is a setting; the defaults are generous):

    \b
    include, exclude        paths or globs to scan or leave out
    wrappers                extra functions whose argument is SQL
    default_engine          engine of the statements nothing else decides (also --default-engine)
    max_file_bytes          largest file read, default 64000000 (also --max-file-bytes); larger files are listed
    max_variants            statements one call site is split into across if / else arms, default 12
    max_field_values        statements a Go `stmt.field` argument may stand for, default 60
    go_resolve_depth, python_resolve_depth   steps of indirection followed for one SQL argument, 8 and 6
    go_handle_depth         callers followed to tell a Go `*sql.DB` parameter's engine from what they pass, default 3
    max_const_chars         longest Go package constant shared across packages, default 20000
    part_text_chars         longest code text kept in one run-time part of a raw statement, default 2000 (a longer one is cut:
                            the site is counted `sql_cut_off`); orm_marker_chars, ar_marker_chars: the same for ORM calls
    max_table_chars, max_table_tail_chars    size of a CREATE TABLE column list and of its clauses read
    min_migration_statements, migration_share   when the schema's dialect settles several drivers, 5 and 0.95
    embedded_store_share    when SQLite or H2 counts as a store of its own, default 0.2
    orm_in_tests            also translate ORM and builder calls in test files, default false (they are counted either way)
    orm_top_reasons, orm_reason_examples     reasons listed per library in summary.orm, 12; places named per reason, 3

    \b
    Under the discover.origins table (tracing sites to entry points):
    max_depth 10, max_nodes 4000, max_origins 5, max_implementations 40, max_overrides 12
    max_loops 12            loops stored per call site and per origin, most relevant first (loop_count and loop_summary keep the totals)
    """
    from .discover import discover as run

    if no_cache is True:
        from . import filecache
        os.environ[filecache.ENV] = "off"
    root = path.resolve()
    if not root.is_dir():
        err.print(f"[red]Not a directory:[/red] {root}")
        raise typer.Exit(2)
    cfg = load_config(root).get("discover", {})
    progress = (lambda msg: err.print(f"[dim]  {msg}[/dim]")) if fmt == "table" else None
    from . import kinds as kinds_mod
    kind_names = [n for n in kinds_mod.parse_list(kinds) if n != kinds_mod.QUERY] if isinstance(kinds, str) else None
    try:
        inv = run(root, include=include or cfg.get("include"), exclude=cfg.get("exclude"),
                  wrappers=cfg.get("wrappers"), progress=progress,
                  on_event=lambda name, label, counts: _event("discover", "progress", name, label, counts),
                  max_file_bytes=max_file_bytes or cfg.get("max_file_bytes"),
                  default_engine=default_engine or cfg.get("default_engine") or load_config(root).get("scan", {}).get("default_engine"),
                  settings=cfg,
                  kinds=kind_names, kind_settings=load_config(root).get("kinds"))
    except ValueError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)

    out_dir = out or (statedir.default_out(root))
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "inventory.json"
    target.write_text(json.dumps(inv, indent=1, ensure_ascii=False))
    from . import gaps as gaps_mod
    gaps_mod.write(out_dir, inv["summary"].get("unread_libraries") or [])

    if fmt == "json":
        print(json.dumps(inv, ensure_ascii=False))
        return
    _print_summary(inv, engine, limit)
    for name, sec in (inv.get("kinds") or {}).items():
        ks = sec.get("summary") or {}
        console.print(f"  {name}: {ks.get('sites', 0)} call sites ({ks.get('on_request_path', 0)} on a request path, {ks.get('in_loop', 0)} in a loop)")
    console.print(f"\nInventory: [bold]{target}[/bold]")


def _print_summary(inv: dict, engine: str | None, limit: int) -> None:
    s = inv["summary"]
    console.print(
        f"\n[bold]{inv['repo']['name']}[/bold]: {s['sites']} SQL sites in {s['files_scanned']} source files "
        + (f"of {s['files_tracked']} tracked files " if "files_tracked" in s else "")
        + f"({s['sites_in_tests']} in tests), {s['tables_defined']} table definitions"
        + (f" ({s['tables_defined_in_tests_only']} only in tests)" if s.get("tables_defined_in_tests_only") else "")
        + f", {s['seconds']}s"
    )
    skipped = inv.get("skipped_files") or []
    if skipped:
        console.print(f"  [yellow]Not read, over {s.get('max_file_bytes', 0):,} bytes[/yellow] (raise max_file_bytes under [discover] "
                      "in codecop.toml or pass --max-file-bytes): " + ", ".join(f"{f['file']} ({f['bytes']:,} bytes)" for f in skipped))
    dflt = s.get("engine_default") or {}
    from rich.markup import escape as _esc      # (a reason names [discover]: not markup)
    if dflt:
        from_file = dflt.get("sites_from_file", 0) + dflt.get("sites_from_tables", 0)
        if dflt.get("engine"):
            console.print(f"  [bold]Project engine:[/bold] {dflt['engine']} ({dflt['basis']}: {_esc(dflt['reason'])}). "
                          f"{dflt['sites']} sites with no engine of their own were given it"
                          + (f"; {from_file} more took the engine of their file or tables" if from_file else "") + ".")
        else:
            console.print(f"  [bold]Project engine:[/bold] not set ({_esc(dflt.get('reason', ''))})"
                          + (f". {from_file} sites took the engine of their file or tables" if from_file else "") + ".")
            choice = dflt.get("choice") or {}
            if choice.get("sites"):
                found = ", ".join([choice["engine"]] + list(choice.get("alternatives") or []))
                console.print(f"  [bold]Engines found:[/bold] {found}. {choice['sites']:,} statements with no dialect of their own "
                              f"({choice.get('orm_sites', 0):,} from ORMs and builders) are read as [bold]{choice['engine']}[/bold] "
                              f"({choice['basis']}: {_esc(choice['reason'])}). To choose another, {_esc(choice['how_to_choose'])}.")
    for title, key in (("Engine", "by_engine"), ("Statement", "by_statement"), ("How the SQL was resolved", "by_resolution"),
                       ("Heuristic flags", "flags")):
        console.print(f"  [bold]{title}:[/bold] " + ", ".join(f"{k} {v}" for k, v in s[key].items()))
    if s["languages_without_extractor"]:
        console.print(f"  [yellow]No extractor yet for:[/yellow] {', '.join(s['languages_without_extractor'])}")
    from .gaps import one_line as gaps_line
    if gaps_line(s.get("unread_libraries") or []):
        console.print(f"  [yellow]{gaps_line(s['unread_libraries'])}[/yellow] (gaps.json; statements through them are not judged)")

    best: dict[str, dict] = {}
    for ev in inv["version_evidence"]:
        cur = best.setdefault(ev["engine"], {"versions": {}, "example": ev})
        cur["versions"][ev["version"]] = cur["versions"].get(ev["version"], 0) + (3 if ev["strength"] == "strong" else 1)
    for eng, data in best.items():
        ranked = sorted(data["versions"].items(), key=lambda kv: -kv[1])
        console.print(f"  [bold]{eng} version evidence:[/bold] " + ", ".join(f"{v} ({n})" for v, n in ranked[:4]))
    if inv["suggested_wrappers"]:
        console.print("  [bold]Likely wrapper functions[/bold] (add to codecop.toml to treat as sinks): "
                      + ", ".join(f"{w['name']} ({w['sites']})" for w in inv["suggested_wrappers"][:8]))

    rows = [c for c in inv["call_sites"] if c["flags"] and not c["is_test"] and c["statement"] == "select"
            and (engine is None or c["engine"] == engine)]
    rows.sort(key=lambda c: (-len(c["flags"]), c["file"], c["line"]))
    table = Table(title=f"Flagged read queries ({len(rows)} total, showing {min(limit, len(rows))})", title_justify="left")
    for col in ("id", "engine", "location", "tables", "flags"):
        table.add_column(col, overflow="fold")
    for c in rows[:limit]:
        table.add_row(c["id"], c["engine"] or "?", f"{c['file']}:{c['line']}", ", ".join(c["tables"][:3]), ", ".join(c["flags"]))
    console.print(table)


def _origin_label(origin: dict | None) -> str:
    """'http GET /v2/logs' for a finding, or its role when no entry point is known."""
    if not origin:
        return "?"
    eps = origin.get("entry_points") or []
    if eps:
        more = f" +{len(eps) - 1}" if len(eps) > 1 else ""
        return f"{eps[0]['kind']} {eps[0]['name']}{more}" + ("" if origin.get("verified", True) else " (static guess)")
    return f"{origin.get('role') or 'unknown'} code"


def _best_version(inv: dict, engine: str) -> str:
    votes: dict[str, int] = {}
    for ev in inv.get("version_evidence", []):
        if ev["engine"] == engine:
            votes[ev["version"]] = votes.get(ev["version"], 0) + (3 if ev["strength"] == "strong" else 1)
    return max(votes, key=votes.get) if votes else ""


NOTHING_BENCHMARKED = 3     # exit code: the sandbox ran and not one baseline could be measured
INCOMPLETE = 4              # exit code: the scan reached the report, but a step could not finish (incomplete.json, errors.log)


def _target_version(root: Path, inv: dict | None, engine: str, option: str | None) -> tuple[str, str]:
    """The version this repository targets and where that was read: (version, source). ("", "") when nothing names one."""
    if option:
        return option, "--engine-version"
    configured = load_config(root).get("engine", {}).get("version")
    if configured:
        return str(configured), "codecop.toml"
    found = _best_version(inv, engine) if inv else ""
    return (found, "discover: the repository's own files") if found else ("", "")


def _say_sandbox(plan: dict) -> None:
    """One line on which server the benchmark runs, and a second, loud one when it is not the version the repository targets."""
    from . import engines
    eng = engines.get(plan["engine"])
    source = f" ({plan['source']})" if plan.get("source") and plan.get("requested") else ""
    console.print(f"[bold]Sandbox[/bold]: {eng.label} {plan['version']}, " + (f"image {plan['image']}" if plan.get("image") else "in-process")
                  + (f"; the repository targets {plan['requested']}{source}" if plan.get("requested") else ""))
    if plan.get("note"):
        console.print(f"[bold yellow]  {plan['note']}.[/bold yellow]")


def _require_sandbox(root: Path, inv: dict | None, engine: str, option: str | None) -> dict:
    """Before any paid stage: resolve the version, make sure its image is there (pulling it if needed), say what
    will run. Exits 2 when nothing could be benchmarked on this machine: no runtime, or no image for any usable version."""
    from . import engines
    requested, source = _target_version(root, inv, engine, option)
    try:
        plan = engines.sandbox_plan(engine, requested, source, log=lambda msg: err.print(f"[dim]  {msg}[/dim]"))
    except engines.SandboxError as e:
        err.print(f"[red]No sandbox:[/red] {e} Nothing could be benchmarked, so no agent stage is started.")
        raise typer.Exit(2)
    if not plan["image_ok"]:
        err.print(f"[red]No sandbox image:[/red] {plan['image'] or engine} is not available ({plan['image_state']}). "
                  f"Supported {engines.get(engine).label} versions: {engines.get(engine).supported_text()}. "
                  "Nothing could be benchmarked, so no agent stage is started. Pass --engine-version, or pull the image.")
        raise typer.Exit(2)
    _say_sandbox(plan)
    return plan


def _cost(agent: dict) -> str:
    """An agent stage's cost figure, labelled for what it is: an estimate at API prices unless an API key was billed.

    A rank that was resumed shows the total over every invocation first: what the out dir cost, not what the last run did."""
    total = agent.get("cost_total_usd")
    amount = f"${(total if total is not None else agent.get('cost_usd')) or 0:.2f}"
    runs = agent.get("invocations") or 1
    if total is not None and runs > 1:
        amount += f" in total over {runs} runs (${agent.get('cost_this_invocation_usd') or 0:.2f} in this one)"
    elif total is not None and total - (agent.get("cost_usd") or 0) > 0.005:
        # an out dir from before the ledger: its stored batches say what was paid, not in how many runs
        amount += f" in total (${agent.get('cost_usd') or 0:.2f} for the batches this result is made of; the rest for batches that were run again)"
    if agent.get("billing") == "api_key":
        return f"cost {amount} (billed to the API key)"
    return f"est. cost {amount} (API rates" + ("; plan login, not billed per token)" if agent.get("billing") == "plan" else ")")


def _learn_expect(root: Path, out_dir: Path, engine: str = "") -> tuple[dict, object]:
    """(table -> a person's expect learning, the notes block function) for the profile step."""
    from . import learnings as learnings_mod
    st = learnings_mod.reader(root, out_dir)
    if st is None:
        return {}, None
    entries = st.entries()
    allowed = set(st.settings["prompt_basis"])
    return ({k: e for k, e in learnings_mod.expects(entries).items() if e["basis"] in allowed},
            (lambda tables: learnings_mod.prompt_block(entries, tables, st.settings, engine)) if entries else None)


def _learn_notes(root: Path, out_dir: Path, engine: str = ""):
    """tables -> the learnings block for CodeCop's own prompts (learnings.py), or None."""
    from . import learnings as learnings_mod
    return learnings_mod.notes_for(root, out_dir, engine)


def _facts(out_dir: Path, engine: str | None = None):
    """The pulled real-database files for this out dir (or, for one engine of a multi-engine scan, its parent). None without them."""
    from .realdb import WORKLOAD_FILE, facts as facts_mod

    db_dir = out_dir if (out_dir / "db_catalog.json").exists() or (out_dir / WORKLOAD_FILE).exists() else out_dir.parent
    if not ((db_dir / "db_catalog.json").exists() or (db_dir / WORKLOAD_FILE).exists()):
        return None
    if (db_dir / WORKLOAD_FILE).exists() and (db_dir / "inventory.json").exists():
        from .dbcli import run_match
        run_match(db_dir, quiet=True)        # local and cheap: always matched against the inventory as it is now
    found = facts_mod.load(db_dir)
    return found if found else None


OBSERVED_FILE = "observed.json"


def _has_selects(out_dir: Path, engine: str) -> bool:
    """The engine has a SELECT call site to rank (or a pulled workload): else the rank, and its sandbox, have nothing to do."""
    if (out_dir / OBSERVED_FILE).exists():
        return True
    try:
        from . import rank as rank_mod
        return bool(rank_mod.shortlist(json.loads((out_dir / "inventory.json").read_text()), engine, 1, None)[1])
    except Exception:       # noqa: BLE001 -- not known: the rank decides, as before
        return True


def _observed_stage(root: Path, out_dir: Path, rank_data: dict | None, engine: str | None = None, rebuild: bool = False) -> dict | None:
    """observed.json: candidates whose baseline is the statement production ran (observed.py). Built from the pulled files
    when there is none yet (local, no database, no agent), so `codecop bench` and `codecop report` see the same candidates; an
    earlier file keeps its labels. None without a pulled query log."""
    from . import observed as observed_mod

    path = out_dir / OBSERVED_FILE
    if path.exists() and not rebuild:
        return json.loads(path.read_text())
    engine = engine or (rank_data or {}).get("engine") or "clickhouse"
    facts = _facts(out_dir, engine)
    inv_path = out_dir / "inventory.json"
    if not facts or not (facts.match(engine) or {}).get("queries") or not inv_path.exists():
        return None
    try:
        settings = observed_mod.settings_of(load_config(root).get("dynamic"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    previous = json.loads(path.read_text()) if path.exists() else None
    data = observed_mod.build(json.loads(inv_path.read_text()), facts, rank=rank_data, settings=settings, previous=previous, engine=engine)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return data


def _with_observed(root: Path, out_dir: Path, rank_data: dict | None, prof: dict | None, engine: str) -> tuple[dict | None, dict | None, dict, dict]:
    """rank and profile with the observed candidates added (catalog_profile.augment), the production targets of those
    candidates, and observed.json. Unchanged when there is nothing observed."""
    from . import catalog_profile

    obs = _observed_stage(root, out_dir, rank_data, engine)
    if not obs or not obs.get("candidates"):
        return rank_data, prof, {}, obs or {}
    facts = _facts(out_dir, engine)
    rank_aug, prof_aug, notes = catalog_profile.augment(rank_data, prof, obs, facts, engine)
    if not rank_aug.get("engine_version"):
        version = next((c.get("version") for c in (facts.catalog.get("connections") or {}).values() if c.get("engine") == engine), "") or ""
        rank_aug["engine_version"] = ".".join(str(version).split(".")[:2])
    for n in notes:
        err.print(f"[dim]  {n}[/dim]")
    return rank_aug, prof_aug, catalog_profile.production(obs), obs


JOINS_FILE = "joins.json"


def _joins_stage(root: Path, out_dir: Path, rank_data: dict | None, engine: str | None = None) -> dict | None:
    """joins.json: the join statements of the inventory, their facts and signals, and the mechanical variants (joins.py).
    Rebuilt every time (local, no database, no agent, about a second). None without an inventory. With no engine given,
    the engine whose join statements have more variants."""
    from . import joins as joins_mod

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    try:
        settings = joins_mod.settings_of(load_config(root).get("joins"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    inv = json.loads(inv_path.read_text())
    obs = json.loads((out_dir / OBSERVED_FILE).read_text()) if (out_dir / OBSERVED_FILE).exists() else None
    docs = []
    for eng in [engine] if engine else list(joins_mod.ENGINES):
        facts = _facts(out_dir, eng)
        docs.append(joins_mod.scan(inv, eng, facts=facts, settings=settings, observed=obs if (obs or {}).get("engine", eng) == eng else None,
                                   rank=rank_data if (rank_data or {}).get("engine", eng) == eng else None))
    doc = max(docs, key=lambda d: (len(d["candidates"]), len(d["agent"])))
    (out_dir / JOINS_FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    return doc


def _with_joins(root: Path, out_dir: Path, rank_data: dict | None, prof: dict | None, engine: str | None) -> tuple[dict | None, dict | None, dict]:
    """rank and profile with the join candidates and the mechanical join variants added (joins.augment), and joins.json.
    Unchanged when no join statement has a variant."""
    from . import joins as joins_mod

    doc = _joins_stage(root, out_dir, rank_data, engine)
    if not doc:
        return rank_data, prof, {}
    inv = json.loads((out_dir / "inventory.json").read_text())
    rank_aug, prof_aug, notes = joins_mod.augment(rank_data, prof, doc, inv, _facts(out_dir, doc["engine"]), doc["engine"])
    for n in notes:
        err.print(f"[dim]  {n}[/dim]")
    if rank_data is None and not rank_aug["candidates"]:
        return None, prof, doc
    return rank_aug, prof_aug, doc


def _baseline_engine(root: Path, out_dir: Path, rank_data: dict | None, option: str | None = None) -> str | None:
    """The engine the baseline pass of this out dir measures: the one asked for, the rank's, the one the pass recorded,
    the engine directory's own name (a multi-engine scan), else the pulled one. None when the pass is off."""
    from . import baseline as baseline_mod, engines as engines_mod
    if not baseline_mod.settings_of(load_config(root).get("baseline"))["enabled"]:
        return None
    names = set(engines_mod.supported())
    for e in (option, (rank_data or {}).get("engine"), (baseline_mod.load(out_dir) or {}).get("engine"),
              out_dir.name if out_dir.name in names else None, _pulled_engine(out_dir)):
        if isinstance(e, str) and e in names:
            return e
    return None


def _with_baseline(root: Path, out_dir: Path, rank_data: dict | None, prof: dict | None, engine: str | None,
                   save: bool = True) -> tuple[dict | None, dict | None, dict | None]:
    """rank and profile with the baseline pass's candidates (baseline.py): every SELECT of the engine the run does not
    measure otherwise, minus the ones the plan gate refused before. (rank, profile, baseline doc); unchanged when off."""
    from . import baseline as baseline_mod
    if not engine or not (out_dir / "inventory.json").exists():
        return rank_data, prof, None
    if rank_data is not None and rank_data.get("engine") not in (None, engine):
        return rank_data, prof, None
    cfg = load_config(root).get("baseline")
    if not baseline_mod.settings_of(cfg)["enabled"]:
        return rank_data, prof, None
    if prof is None and (out_dir / "profile.json").exists():
        prof = json.loads((out_dir / "profile.json").read_text())
    from . import changed as changed_mod
    inv = changed_mod.restrict(json.loads((out_dir / "inventory.json").read_text()))     # --changed-since: its sites only
    from .families.coverage_hook import load as families_of
    fams = families_of(out_dir) if (out_dir / "families.json").exists() else families_of(out_dir.parent)
    from . import siblings as siblings_mod
    sibs = siblings_mod.load(root, out_dir, load_config(root))
    rank_aug, prof_aug, doc = baseline_mod.extend(rank_data, prof, sibs.into(inv), engine, _facts(out_dir, engine), cfg,
                                                  gate=baseline_mod.gate_of(out_dir), families=fams)
    if save:
        baseline_mod.save(out_dir, doc)
        gap = siblings_mod.gap_question(doc, out_dir, sibs, load_config(root))
        if gap:
            console.print(f"Tables without a definition ({len(gap['findings'])} statements): "
                          + ", ".join(f"{t} ({n})" for t, n in zip(gap["tables"][:8], gap["table_statements"]))
                          + ". Connect the repository that defines them (`codecop project add-repo`, or --sibling PATH) "
                          "or a read-only database (`codecop db`).", markup=False)
    if rank_data is None and not (rank_aug or {}).get("candidates"):
        return None, prof, doc
    if rank_aug is not None and not rank_aug.get("engine_version"):
        facts = _facts(out_dir, engine)
        version = next((c.get("version") for c in ((facts.catalog.get("connections") or {}).values() if facts else [])
                        if c.get("engine") == engine), "") or ""
        rank_aug["engine_version"] = ".".join(str(version).split(".")[:2])
    if rank_aug is not None and not rank_aug.get("engine_version") and not rank_aug.get("engine_version_requested"):
        # no agent and no pulled catalog: the version the repository targets, read the way `codecop doctor` reads it
        requested, source = _target_version(root, inv, engine, None)
        if requested:
            rank_aug["engine_version_requested"], rank_aug["engine_version_source"] = requested, source
    return rank_aug, prof_aug, doc


def _plan_gate_hook(out_dir: Path, root: Path | None = None):
    """bench.run's `before_load`: the plan gate (plangate.py) on the sandbox's empty schema; its results go to
    baseline.json and, as `plan` on each call site, to the shared inventory (coverage.py stops a site there). In a paid
    scan the agent repairs what no rule does (planagent.py), through the run's budget."""
    from . import baseline as baseline_mod, plangate

    def hook(sb, rank: dict):
        out, record = plangate.run(sb, rank, log=lambda msg: err.print(f"[dim]  {msg}[/dim]"),
                                   settings=(baseline_mod.load(out_dir) or {}).get("settings"), fallback=_plan_agent(root))
        doc = baseline_mod.load(out_dir) or {"engine": rank.get("engine"), "statements": []}
        baseline_mod.save(out_dir, doc, record.get("results") or {})
        doc = baseline_mod.load(out_dir) or doc
        doc["plan_gate"] = {k: v for k, v in record.items() if k != "results"}
        (out_dir / baseline_mod.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        _mark_plans(out_dir, doc)
        return out, {k: v for k, v in record.items() if k != "results"}
    return hook


def _plan_agent(root: Path | None):
    """The plan gate's agent (planagent.Asker) in a paid scan with room in its budget; None under --no-agent."""
    if RUN is None or root is None:
        return None
    from . import agent as agent_mod, planagent
    try:
        st = planagent.settings_of(load_config(root))
        if not st["on"] or not st["calls"]:
            return None
        inner = KIND_RUNNER(None) if KIND_RUNNER else agent_mod.get_runner(None)
    except Exception:       # noqa: BLE001 - no agent CLI: the gate's rules only
        return None
    return planagent.Asker(RUN.wrap(inner, planagent.STEP), root, st, log=lambda msg: err.print(f"[dim]  {msg}[/dim]"))


def _write_inventory(inv_path: Path, inv: dict) -> None:
    """inventory.json written whole or not at all. In a multi-engine scan each engine's inventory.json links to the shared
    one and the engines run side by side: a plain write_text truncates the file another engine may be reading then
    (JSONDecodeError on an empty file). Written beside the link's target and renamed over it, so the link stays."""
    import os
    import tempfile
    target = inv_path.resolve()
    fd, tmp = tempfile.mkstemp(prefix=".inventory.", suffix=".json", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(inv, indent=1, ensure_ascii=False))
        if target.exists():
            os.chmod(tmp, target.stat().st_mode & 0o777)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _mark_plans(out_dir: Path, doc: dict) -> None:
    """`plan` on each call site of the baseline pass: {ok, reason, class} (coverage.py's plan-gate hook). Written to the
    inventory this out dir reads (the shared one of a multi-engine scan)."""
    from . import baseline as baseline_mod
    inv_path = out_dir / "inventory.json"
    target = inv_path.resolve() if inv_path.exists() else None
    if target is None:
        return
    inv = json.loads(target.read_text())
    marks = baseline_mod.plan_marks(doc)
    if not marks:
        return
    changed = 0
    for s in inv.get("call_sites") or []:
        m = marks.get(str(s.get("id")))
        if m is not None and s.get("plan") != m:
            s["plan"] = m
            changed += 1
    if changed:
        _write_inventory(target, inv)


def _limit_text(max_budget: Optional[float]) -> str:
    """The budget line of a stage command's estimate."""
    if RUN is not None:
        left = RUN.remaining()
        return "; no budget limit." if left is None else f"; budget left ${left:.2f}."
    return f"; limit ${max_budget:.2f}." if max_budget else "; budget: `[agent] budget_usd` (default $50) applies when it runs."


def _observed_variants(root: Path, out_dir: Path, engine: str, version: str, agent: str, model: Optional[str], max_budget: Optional[float],
                       dry_run: bool, yes: bool, only: list[str] | None = None, fresh=False) -> None:
    """`codecop rank --observed-variants`: the paid step that asks the agent for variants of the statements production ran.
    Inside `codecop scan` it runs under the scan's budget, for the statements the scan's queue chose (`only`)."""
    from . import observed as observed_mod
    from .agent import AgentError

    path = out_dir / OBSERVED_FILE
    if not path.exists():
        err.print(f"[red]No {OBSERVED_FILE} in {out_dir}.[/red] Run `codecop observe` first (local, free).")
        raise typer.Exit(2)
    doc = json.loads(path.read_text())
    est = observed_mod.variants_estimate(doc, only)
    size = _agent_cfg(root)["items_per_call"]["observed"]
    batches = -(-est["statements"] // size) if est["statements"] else 0
    console.print(f"[bold]Variants for statements production ran[/bold]: {est['statements']} statements in {batches} agent "
                  f"{'call' if batches == 1 else 'calls'}. Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f}"
                  + _limit_text(max_budget))
    if not est["statements"]:
        console.print("Nothing to ask: every observed statement was asked about already.")
        return
    facts = _facts(out_dir, engine)
    names = {t for c in doc["candidates"] if c["finding"] in est["findings"] for t in c["tables"]}
    definitions = facts.definitions(engine, names) if facts else []
    todo = [c for c in doc["candidates"] if c["finding"] in est["findings"]]
    (out_dir / "observed_variants_prompt.md").write_text(observed_mod.variants_prompt(todo[:size], definitions, engine, version))
    if dry_run:
        console.print(f"Prompt: [bold]{out_dir / 'observed_variants_prompt.md'}[/bold]")
        return
    with _paid_step(root, out_dir, None, max_budget):
        if _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes) == "none":
            console.print("Nothing asked: a free look. `codecop bench` still measures every rule variant.")
            return
        try:
            got = observed_mod.ask_for_variants(doc, definitions, root, _runner(agent, "observed"), engine=engine, version=version, model=model,
                                                only=est["findings"], batch_size=size, answers=_answers(out_dir, engine, version), fresh=fresh)
        except AgentError as e:
            path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
            err.print(f"[red]The agent call failed:[/red] {e}")
            raise typer.Exit(1)
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    console.print(f"{got['asked']} statements asked about, {got['with_variants']} with variants; agent est. ${got['cost_usd']:.2f}"
                  + (f"; {got.get('not_asked', 0)} not asked yet (the budget was reached)" if got.get("stopped_by_budget") else "")
                  + f". `codecop bench` measures them. Observed: [bold]{path}[/bold]")


@app.command()
def observe(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json and the pulled db files. Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: Optional[str] = typer.Option(None, "--engine", help="clickhouse or postgres. Default: the engine of rank.json, else the one "
                                         "the pulled files hold (the first with matched statements)."),
) -> None:
    """Make the statements production ran into benchmark candidates, for SQL the code assembles at run time. Local: no
    database is contacted and no agent is asked.

    For every call site matched to the pulled query log (exact, through its template, or as a piece of a longer
    statement), the observed statement becomes the baseline: the code's own literals and parameters are put back where
    the server wrote `?`, the rest is typed from the catalog, and the result must normalize to the observed shape (the
    gate) or it is not a candidate. `codecop bench` measures them on data profiled from the catalog alone.

    Settings under the dynamic table of codecop.toml: shape_min_share (a shape with at least this share of its call site's
    bytes becomes a candidate, default 0.05), max_shapes_per_site (default 8), neutral_values (fill a value outside the
    filters that nothing types with a neutral one, default true), observed_for (unresolved: call sites the agent could
    not resolve or never saw; all: every matched call site that is not a candidate), time_window_hours (the time range
    given to a time bound, default 24), unlocated_min_share and unlocated_max (production statements with no place in
    code that are listed, default 0 and 500), unlocated_candidates (the engines on which a read with no place in code, or
    only a likely one, becomes a candidate too: postgres, clickhouse, all or none; default postgres),
    unlocated_candidate_min_share and unlocated_candidates_max (from this share of all bytes read, at most this many,
    default 0.001 and 200). Candidates are reads only; a statement that reads only the server's own catalog
    (information_schema, pg_catalog, system) is tooling, not the application's load, and is counted, not benchmarked.
    PostgreSQL (pg_stat_statements): totals are cumulative since its last reset and have no per-run distribution, so
    the typical run is the mean run and there is no 99th-percentile run."""
    root, out_dir = _stage_dir(path, out)
    rank_path = out_dir / "rank.json"
    rank_data = json.loads(rank_path.read_text()) if rank_path.exists() else None
    engine = engine or (rank_data or {}).get("engine") or _pulled_engine(out_dir)
    data = _observed_stage(root, out_dir, rank_data, engine, rebuild=True)
    if data is None:
        err.print(f"[red]Need inventory.json and a pulled query log in {out_dir}.[/red] Run `codecop discover` and `codecop db pull` first"
                  + (f" (no matched {engine} statements there)." if engine else "."))
        raise typer.Exit(2)
    table = Table(title="Statements production ran, as benchmark candidates", title_justify="left")
    for col in ("finding", "located", "call site", "runs", "share of bytes", "tables", "values from code / catalog / neutral"):
        table.add_column(col, overflow="fold")
    for c in data["candidates"]:
        o = c["observed"]
        table.add_row(c["finding"], c["located"], (f"{c['site']['file']}:{c['site']['line']}" if c["site"].get("file") else "no place in code")
                      + (" (one of the places that build it)" if c["located"] == "part" else ""),
                      f"{o['executions']:,}", f"{o['share_of_read_bytes']:.3%}", ", ".join(c["tables"][:3]),
                      f"{o['filled']['code']} / {o['filled']['catalog']} / {o['filled']['neutral']}")
    console.print(table)
    if data["rejected"]:
        reasons = Counter(r["reason"] for r in data["rejected"])
        console.print(f"[yellow]{len(data['rejected'])} matched statements are not candidates[/yellow] (the gate's output is in observed.json): "
                      + ", ".join(f"{n} {r.replace('_', ' ')}" for r, n in reasons.most_common()))
    u = data.get("unlocated") or {}
    if u.get("shapes"):
        console.print(f"{u['shapes']:,} production statements have no place in code ({u['share_of_read_bytes']:.1%} of bytes read): listed in observed.json "
                      "and the report, with the possible places a likely match suggests.")
        tool = (u.get("by_who") or {}).get("system") or {}
        if tool.get("shapes"):
            console.print(f"  {tool['shapes']:,} of them read only the server's own catalog ({tool.get('share_of_read_bytes', 0):.1%} of bytes read): "
                          "tooling, not the application's load.")
    uc = data.get("unlocated_candidates") or {}
    if uc.get("considered"):
        why = ", ".join(f"{n} {r.replace('_', ' ')}" for r, n in (uc.get("reasons") or {}).items())
        console.print(f"  {uc['candidates']:,} of them became benchmark candidates (reads from {uc['min_share']:.2%} of bytes read, at most "
                      f"{uc['max']:,}: [dynamic] unlocated_candidate_min_share, unlocated_candidates_max); {uc['below_share']:,} below that share"
                      + (f", {uc['over_max']:,} over the most" if uc.get("over_max") else "") + (f"; not candidates: {why}" if why else "") + ".")
    if data.get("engine") == "postgres" and data["candidates"]:
        console.print("  pg_stat_statements: totals are cumulative since its last reset, with no per-run distribution: the typical run is the "
                      "mean run and there is no 99th-percentile run to judge.")
    console.print(f"Observed: [bold]{out_dir / OBSERVED_FILE}[/bold]. `codecop bench` measures the candidates; asking an agent for faster variants of "
                  "them is a separate, paid step: `codecop rank --observed-variants`.")


def _pulled_engine(out_dir: Path) -> str | None:
    """The engine of the pulled files: the first in db_match.json with matched statements, else None."""
    try:
        m = json.loads((out_dir / "db_match.json").read_text())
    except (OSError, ValueError):
        return None
    return next((e for e, v in (m.get("engines") or {}).items() if (v or {}).get("queries")), None)


SCENARIOS_FILE = "scenarios.json"


def _scenarios_stage(root: Path, out_dir: Path, rank_data: dict | None, obs: dict | None, engine: str | None = None) -> dict | None:
    """scenarios.json from every statement text CodeCop knows (scenarios.py), each candidate bound to a statement the
    benchmark can run (scenario_bind.py). Local and cheap, so bench and report recompute it; an earlier file keeps the
    ids of the statements built for it and the agent's variants. None without an inventory."""
    from . import scenario_bind, scenarios as scen_mod

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    engine = engine or (rank_data or {}).get("engine") or (obs or {}).get("engine") or "clickhouse"
    facts = _facts(out_dir, engine)
    cfg = load_config(root)
    path = out_dir / SCENARIOS_FILE
    previous = json.loads(path.read_text()) if path.exists() else None
    inv = json.loads(inv_path.read_text())
    doc = scen_mod.detect(inv, facts, cfg.get("scenarios"), engine if facts else None)
    try:
        scenario_bind.bind(doc, inv, facts, rank_data, obs, engine, cfg.get("dynamic"), previous)
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    return doc


def _with_scenarios(out_dir: Path, rank_data: dict | None, prof: dict | None, engine: str, doc: dict | None, *,
                    bench: dict | None = None, only: bool = False) -> tuple[dict | None, dict | None, dict]:
    """rank and profile with the statements built for the scenarios added (catalog_profile.augment) and the scenario
    variants attached (bench) or aligned with the bench records (report, `bench` given). Also their production targets."""
    from . import catalog_profile, scenario_bind

    if not doc or not (doc.get("candidates")):
        return rank_data, prof, {}
    production: dict = {}
    facts = _facts(out_dir, engine)
    if doc.get("runnable") and facts:
        rank_data, prof, notes = catalog_profile.augment(rank_data, prof, {"candidates": doc["runnable"]}, facts, engine)
        if not rank_data.get("engine_version"):
            version = next((c.get("version") for c in (facts.catalog.get("connections") or {}).values() if c.get("engine") == engine), "") or ""
            rank_data["engine_version"] = ".".join(str(version).split(".")[:2])
        production = catalog_profile.production({"candidates": doc["runnable"]})
        notes += scenario_bind.complete_nested(prof, facts, engine)
        for n in notes:
            err.print(f"[dim]  {n}[/dim]")
    rank_data = scenario_bind.align(rank_data, doc, bench) if bench is not None else scenario_bind.attach(rank_data, doc, only)
    return rank_data, prof, production


ADVISOR_FILE = "advisor.json"


def _ch_advisor(root: Path, out_dir: Path, rank_data: dict | None, obs: dict | None, scen: dict | None,
                only_tables: set[str] | None = None, previous: dict | None = None) -> dict | None:
    """The ClickHouse access-path advisor's document (advisor_ch.py) per table, over every ClickHouse statement CodeCop
    knows, each candidate bound to statements the benchmark can run. Local and cheap: bench and report recompute it; the
    earlier document (`previous`) keeps the ids of the statements built for it. The run's rank, observed and scenario
    statements reach it only when the run is a ClickHouse run. None without an inventory."""
    from . import advisor_ch

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    ours = ((rank_data or {}).get("engine") or "clickhouse") == "clickhouse"
    if not ours:
        rank_data, obs, scen = None, None, None
    if ((obs or {}).get("engine") or "clickhouse") != "clickhouse":
        obs = None
    facts = _facts(out_dir, "clickhouse")
    inv = json.loads(inv_path.read_text())
    prof = json.loads((out_dir / "profile.json").read_text()) if ours and (out_dir / "profile.json").exists() else None
    extra = list((obs or {}).get("candidates") or []) + list((scen or {}).get("runnable") or [])
    cfg = load_config(root)
    doc = advisor_ch.detect(inv, facts, rank_data, prof, cfg.get("advisor"), extra, previous)
    if only_tables:
        doc["tables"] = [p for p in doc["tables"] if p["table"] in only_tables]
        doc["table_suggestions"] = [s for s in doc["table_suggestions"] if s["table"] in only_tables]
    advisor_ch.bind(doc, inv, facts, rank_data, extra, cfg.get("dynamic"), previous)
    return doc


ADVISOR_CAP: int | None = None      # set by a bench that runs the baseline pass: fewer index suggestions per table


def _pg_advisor(root: Path, out_dir: Path, rank_data: dict | None, only_tables: set[str] | None = None) -> dict | None:
    """The PostgreSQL index advisor's document (advisor.py) over every PostgreSQL statement of the inventory. Local: no
    database, no agent. None without an inventory or a PostgreSQL statement."""
    from . import advisor as advisor_mod, advisors

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    inv = json.loads(inv_path.read_text())
    if "postgres" not in advisors.statement_engines(inv):
        return None
    if rank_data is not None and rank_data.get("engine") not in (None, "postgres"):
        rank_data = None
    adv_cfg = dict(load_config(root).get("advisor") or {})
    if ADVISOR_CAP and "max_indexes_per_table" not in adv_cfg:
        adv_cfg["max_indexes_per_table"] = ADVISOR_CAP       # the baseline pass: `[baseline] advisor_indexes_per_table`
    if ADVISOR_CAP and "max_measured_per_suggestion" not in adv_cfg:
        from . import baseline as _bl
        adv_cfg["max_measured_per_suggestion"] = int(_bl.settings_of(load_config(root).get("baseline"))["advisor_measured_per_suggestion"])
    doc = advisor_mod.advise(inv, rank_data, _facts(out_dir, "postgres"), str(root), adv_cfg)
    if only_tables:
        keep = {advisor_mod.short(t) for t in only_tables}
        doc["tables"] = [t for t in doc["tables"] if advisor_mod.short(t["table"]) in keep]
        doc["table_suggestions"] = [s for s in doc["table_suggestions"] if advisor_mod.short(s["table"]) in keep]
        doc["summary"] = advisor_mod.summarize(doc)
    return doc


def _advisor_outcomes(root: Path, out_dir: Path, engine: str, doc: dict, previous: dict | None, bench: dict | None = None,
                      only_newer: bool = False) -> bool:
    """One advisor's document with the measurements of its newest bench record (bench.json's `advisor`, or the record a
    bench that did not finish left in advisor_bench.json); a PostgreSQL document the bench wrote before bench.json kept
    a record gives its own. `only_newer`: leave the document as it is when there is no record. In place."""
    from . import advisors

    rec = advisors.latest_record(out_dir, engine, bench)
    if engine == "clickhouse":
        if rec is None and only_newer:
            return False
        from . import advisor_ch
        advisor_ch.outcomes(doc, {"advisor": rec} if rec else None, load_config(root).get("bench"))
        return True
    from . import advisor_bench
    if rec is None and only_newer:
        return False
    if rec is None:
        rec = advisor_bench.record_of_doc(previous)
    apply = advisors.apply_record_of(engine)
    apply(doc, rec, load_config(root).get("bench"), _advisor_worth_inputs(root, out_dir, rec))
    return True


def _advisor_worth_inputs(root: Path, out_dir: Path, rec: dict | None) -> dict:
    """What advisor_worth weighs a suggestion's saving with: the table's plausible size (the profile's estimate, the real
    catalog's rows) and its rows at the scale the advisor measured (bench.json)."""
    from . import worth
    plausible: dict = {}
    frequency: dict = {}
    try:
        for c in json.loads((out_dir / "rank.json").read_text()).get("candidates") or []:
            fr = (c.get("origin") or {}).get("frequency")
            if isinstance(fr, dict) and c.get("id"):
                frequency[str(c["id"])] = fr
    except (OSError, ValueError):
        pass
    try:
        for t in json.loads((out_dir / "profile.json").read_text()).get("tables") or []:
            if t.get("rows"):
                plausible[worth.short(t.get("name"))] = (int(t["rows"]), "profile estimate")
    except (OSError, ValueError):
        pass
    try:
        for d in json.loads((out_dir / "rank.json").read_text()).get("table_definitions") or []:
            if d.get("source") == "real catalog" and d.get("rows"):
                plausible[worth.short(d.get("name"))] = (int(d["rows"]), "real catalog")
    except (OSError, ValueError):
        pass
    from . import statedsizes       # sizes a person gave (a catalog listing, [sizes], learn expect): over the estimate
    plausible = statedsizes.plausible(plausible, statedsizes.load(root, out_dir, load_config(root)))
    measured: dict = {}
    try:
        fracs = [sc.get("fraction") for sc in (rec or {}).get("scales") or []]
        for sc in json.loads((out_dir / "bench.json").read_text()).get("scales") or []:
            if sc.get("fraction") in fracs or not fracs:
                measured = {worth.short(t.get("name")): int(t.get("rows") or 0) for t in sc.get("tables") or [] if t.get("ok")}
    except (OSError, ValueError):
        pass
    from . import advisor_worth     # the indexes statement findings won with: a suggestion that is one of them is the same fix
    try:        # how busy each table is with inserts (worth.write_class): one insert rule for statement findings and the advisor
        inventory = json.loads((out_dir / "inventory.json").read_text())
    except (OSError, ValueError):
        inventory = None
    return {"settings": load_config(root).get("blockers"), "plausible": plausible, "measured_rows": measured, "frequency": frequency,
            "statement_indexes": advisor_worth.statement_indexes_of(out_dir), "inventory": inventory}


def _advisor_engines(out_dir: Path, rank_data: dict | None, requested: str | None = None) -> list[str]:
    """The engines this out dir is advised for (advisors.run_engines); with no rank.json, an engine with pulled files
    counts too."""
    from . import advisors

    inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
    engines = advisors.run_engines(inv, rank_data, requested)
    if not requested and not (rank_data or {}).get("engine"):
        facts = _facts(out_dir)
        named = {c.get("engine") for c in ((facts.catalog.get("connections") or {}).values() if facts else [])}
        engines = [e for e in advisors.ENGINES if e in engines or e in named]
    return engines


def _advisor_stage(root: Path, out_dir: Path, rank_data: dict | None, obs: dict | None = None, scen: dict | None = None, *,
                   engines: list[str] | None = None, only_tables: set[str] | None = None, keep: tuple = (), pg_rank: dict | None = None,
                   bench: dict | None = None) -> dict | None:
    """advisor.json, one document per engine (advisors.py): each engine of `engines` (default: the run's) advised again
    and given its measurements; the other engines' documents kept as they are. `keep`: engines whose document is kept
    when there is one (`codecop report` keeps the PostgreSQL one the bench wrote: it was built from the repository's
    migrations), measurements from a newer bench record only. `pg_rank`: the rank the PostgreSQL advisor reads (the
    bench's, with the observed and scenario statements). None when no engine has a document."""
    from . import advisors

    stage = advisors.load(out_dir) or advisors.new()
    engines = _advisor_engines(out_dir, rank_data) if engines is None else engines
    for eng in engines:
        previous = advisors.doc_of(stage, eng)
        if eng in keep and previous is not None:
            _advisor_outcomes(root, out_dir, eng, previous, None, bench, only_newer=True)
            continue
        if eng == "sqlite":
            from . import advisor_sqlite         # the run's statements the baseline may measure as full scans
            inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
            doc = advisor_sqlite.advise(pg_rank if pg_rank is not None else rank_data, load_config(root).get("advisor"), inv)
        elif eng == "mongodb":
            from . import advisor_mongo          # read commands no declared index serves
            inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
            doc = advisor_mongo.advise(pg_rank if pg_rank is not None else rank_data, load_config(root).get("advisor"), inv, root)
        else:
            doc = _ch_advisor(root, out_dir, rank_data, obs, scen, only_tables, previous) if eng == "clickhouse" else \
                _pg_advisor(root, out_dir, pg_rank if pg_rank is not None else rank_data, only_tables)
        if doc is None:
            stage["engines"].pop(eng, None)
            continue
        _advisor_outcomes(root, out_dir, eng, doc, previous, bench)
        stage["engines"][eng] = doc
    if not stage["engines"]:
        return None
    advisors.save(out_dir, stage)
    return stage


def _advisor_hook(root: Path, out_dir: Path, engine: str, doc: dict, rank_data: dict, rank_first: dict | None, facts, runs: int,
                  scales: tuple):
    """(the bench hook of `engine`'s advisor, record(complete, loaded) -> its bench record). The record so far is written
    to advisor_bench.json after each table, so a sandbox that stops mid-run loses nothing measured."""
    from . import advisors
    from datetime import datetime, timezone
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    log = lambda msg: err.print(f"[dim]  {msg}[/dim]")      # noqa: E731
    cfg = load_config(root)
    if engine == "clickhouse":
        from . import advisor_ch
        inv_doc = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
        results: dict = {}

        def record(complete: bool, loaded=None) -> dict:
            return {**advisor_ch.bench_record(results), "engine": engine, "started_at": started, "complete": complete}
        hook, results = advisor_ch.hook(doc, rank_data, runs, cfg.get("bench"), scales, rank_first, facts, inv_doc, log=log,
                                        on_record=lambda _r: advisors.write_partial(out_dir, record(False)))
        return hook, record
    from . import advisor_bench
    largest = max(scales)
    holder: dict = {}

    def record(complete: bool, loaded=None) -> dict:
        h = holder["hook"]
        return {**advisor_bench.bench_record(h.results, largest, loaded if loaded is not None else (h.loaded if complete else None), complete),
                "started_at": started, "engine": engine}
    adv_settings = dict(cfg.get("advisor") or {})
    if ADVISOR_CAP and "max_bench_seconds" not in adv_settings:
        from . import baseline as _bl
        adv_settings["max_bench_seconds"] = int(_bl.settings_of(cfg.get("baseline"))["advisor_seconds"])
    gate = None
    if engine == "sqlite":
        from . import advisor_sqlite
        gate = advisor_sqlite.gate(cfg.get("advisor"))
        adv_settings["bind_code_statements"] = False        # the run's own statements only (bind() writes PostgreSQL)
    elif engine == "mongodb":
        from . import advisor_mongo
        gate = advisor_mongo.gate(cfg.get("advisor"))
        adv_settings["bind_code_statements"] = False
    holder["hook"] = advisor_bench.after_scale(doc, rank_data, runs, largest, adv_settings, cfg.get("bench", {}), log,
                                               on_record=lambda _r: advisors.write_partial(out_dir, record(False)),
                                               engine=engine, gate=gate)
    log(f"index advisor: {len(doc['table_suggestions'])} suggestion(s) to build and measure at scale {largest:g}")
    return holder["hook"], record


def _advisor_after_bench(root: Path, out_dir: Path, engine: str, doc: dict, record: dict) -> None:
    """advisor.json with what the bench measured for `engine`'s advisor (its record), and the console lines."""
    from . import advisor_view, advisors
    if record.get("complete") is False:
        advisors.write_partial(out_dir, record)
    stage = advisors.load(out_dir) or advisors.new()
    if engine == "clickhouse":
        from . import advisor_ch
        advisor_ch.outcomes(doc, {"advisor": record}, load_config(root).get("bench"))
    else:
        apply = advisors.apply_record_of(engine)
        apply(doc, record, load_config(root).get("bench", {}), _advisor_worth_inputs(root, out_dir, record))
    stage["engines"][engine] = doc
    advisors.save(out_dir, stage)
    for line in advisor_view.summary_lines({"engines": {engine: doc}}, 5):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    console.print(f"Advisor: [bold]{out_dir / ADVISOR_FILE}[/bold]")


def _with_advisor(out_dir: Path, rank_data: dict | None, prof: dict | None, doc: dict | None) -> tuple[dict | None, dict | None, dict]:
    """rank and profile with the statements built for the advisor added (catalog_profile.augment). Their production
    targets too."""
    from . import catalog_profile, scenario_bind

    if not doc or not doc.get("runnable"):
        return rank_data, prof, {}
    facts = _facts(out_dir, "clickhouse")
    if not facts:
        return rank_data, prof, {}
    rank_data, prof, notes = catalog_profile.augment(rank_data, prof, {"candidates": doc["runnable"]}, facts, "clickhouse")
    if not rank_data.get("engine_version"):
        version = next((c.get("version") for c in (facts.catalog.get("connections") or {}).values() if c.get("engine") == "clickhouse"), "") or ""
        rank_data["engine_version"] = ".".join(str(version).split(".")[:2])
    notes += scenario_bind.complete_nested(prof, facts, "clickhouse")
    for n in notes:
        err.print(f"[dim]  {n}[/dim]")
    return rank_data, prof, catalog_profile.production({"candidates": doc["runnable"]})



@app.command()
def advise(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json (and the pulled db files). Default: its out dir in CodeCop's state dir, outside the repository"),
    fmt: str = typer.Option("table", "--format", help="table or json (json prints advisor.json to stdout)."),
    limit: int = typer.Option(15, "--limit", help="Tables to print per engine, most load first."),
    engine: Optional[str] = typer.Option(None, "--engine", help="clickhouse or postgres: advise for this engine only. Default: the "
                                         "engine of the run (rank.json), else every engine the inventory has statements for."),
) -> None:
    """Access-path advisors, by rule (no agent, no network, no database): per table, across every statement CodeCop knows
    (code, ORM, production's statements with their measured load), the changes that serve the most load. A statement
    belongs to the advisor of its engine; one with no engine only when the scan names no other engine. advisor.json
    holds one document per engine. `codecop bench` proves each suggestion of the run's engine as a set on the sandbox:
    every statement it serves (same rows), every other statement of the table (no regression), and its insert side;
    `codecop report` shows each in one of four states and `codecop apply` writes the plan of each verified one.

    \b
    ClickHouse (skip indexes, projections, aggregating projections, a re-key, FINAL rewrites). Settings under the advisor
    table of codecop.toml (defaults in brackets): max_candidates_per_table [12], max_tables [200], granularities [1, 4, 8],
    bloom_fpr [0.01], set_max_distinct [1000], set_max_values [1000], set_lowcardinality_values [256], tokenbf_bytes [10240],
    tokenbf_hashes [3], ngram_size [3], ngrambf_bytes [10240], ngrambf_hashes [3], text_index [true], text_index_min_version
    [25.9], unique_max_rows_per_value [4], projection_max_columns_share [0.8], agg_max_dimensions [4], agg_min_ratio [100],
    agg_min_runs_per_hour [1], agg_static [true], rekey_min_share [0.5], rekey_min_gain [0.2], rekey_min_statements_static [3],
    rekey_min_read_bytes [1000000000], projection_over_rekey [0.9], regression_ratio [1.1], min_read_gain [0.1], final_rules
    [true], max_dedup_statements [6], max_runnable [60], max_statements_per_table [20], agg_functions, duplicate_insensitive.

    \b
    PostgreSQL (B-tree indexes: equality columns, then the ORDER BY ... LIMIT columns or one range column; partial,
    expression and covering forms, each its own labelled suggestion; never a duplicate or left prefix of an existing
    index; the smallest set that serves the table's load; index hygiene as evidence only). Settings under the same table:
    max_indexes_per_table [5], max_key_columns [5], max_include_columns [4], max_permuted_columns [3], min_gain_share [0],
    static_loop_factor [10], vm_touch_share [0.2], regression_ratio [1.15], max_measured_per_suggestion [40],
    min_table_rows [10000] (real catalog rows), max_tables [400], covering, expressions, join_keys, partial_from_literals,
    bind_code_statements, group_only_reads, skip_boolean_keys [true], propose_eq_refinements [false], immutable_functions,
    rewrite_wrappers, skip_roles.

    \b
    The insert side of both uses [bench] insert_cost_max_time_ratio [1.5], insert_cost_max_storage_ratio [1.5],
    insert_cost_max_wal_ratio [0, off], insert_rows, insert_blocks and, on PostgreSQL, insert_rounds [3]: the batches are
    repeated and the spread of the insert time recorded; a limit inside the spread is "insert cost near the limit", a
    trade-off."""
    from . import advisor_view, advisors

    root, out_dir = _stage_dir(path, out)
    if not (out_dir / "inventory.json").exists():
        err.print(f"[red]No inventory.json in {out_dir}.[/red] Run `codecop discover` first.")
        raise typer.Exit(2)
    if engine is not None and engine not in advisors.ENGINES:
        err.print(f"[red]--engine: {engine}.[/red] Choose from {', '.join(advisors.ENGINES)}.")
        raise typer.Exit(2)
    rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
    engines = _advisor_engines(out_dir, rank_data, engine)
    ch_run = ((rank_data or {}).get("engine") or "clickhouse") == "clickhouse"
    obs = _observed_stage(root, out_dir, rank_data if ch_run else None, "clickhouse") if "clickhouse" in engines else None
    scen = json.loads((out_dir / SCENARIOS_FILE).read_text()) if ch_run and "clickhouse" in engines and (out_dir / SCENARIOS_FILE).exists() else None
    stage = _advisor_stage(root, out_dir, rank_data, obs, scen, engines=engines) if engines else None
    if stage is None:
        err.print(f"[red]No ClickHouse or PostgreSQL statement to advise on in {out_dir / 'inventory.json'}.[/red]")
        raise typer.Exit(2)
    if fmt == "json":
        sys.stdout.write(json.dumps(stage, ensure_ascii=False, default=list) + "\n")
        return
    for line in advisor_view.summary_lines(stage, limit):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    console.print(f"Advisor: [bold]{out_dir / ADVISOR_FILE}[/bold]. `codecop bench` proves the suggestions of the run's engine on the sandbox "
                  "(`--advisor-only` for those alone); `codecop apply` writes the plan of each verified one.")



def _scenario_variants(root: Path, out_dir: Path, engine: str, version: str, agent: str, model: Optional[str], max_budget: Optional[float],
                       dry_run: bool, yes: bool, only: list[str] | None = None, fresh=False) -> None:
    """`codecop rank --scenario-variants`: the paid step for the scenario candidates no rule can write a variant for. Inside
    `codecop scan` it runs under the scan's budget, for the statements the scan's queue chose (`only`)."""
    from . import scenario_agent
    from .agent import AgentError

    path = out_dir / SCENARIOS_FILE
    if not path.exists():
        err.print(f"[red]No {SCENARIOS_FILE} in {out_dir}.[/red] Run `codecop scenarios` first (local, free).")
        raise typer.Exit(2)
    doc = json.loads(path.read_text())
    rank_path = out_dir / "rank.json"
    rank_data = json.loads(rank_path.read_text()) if rank_path.exists() else None
    obs = json.loads((out_dir / OBSERVED_FILE).read_text()) if (out_dir / OBSERVED_FILE).exists() else None
    statements = scenario_agent.statements_for(doc, rank_data, obs)
    if only is not None:
        statements = [s for s in statements if s["finding"] in set(only)]
    est = scenario_agent.estimate(statements)
    size = _agent_cfg(root)["items_per_call"]["scenario"]
    batches = -(-est["statements"] // size) if est["statements"] else 0
    console.print(f"[bold]Variants for scenario candidates[/bold]: {est['statements']} statements in {batches} agent "
                  f"{'call' if batches == 1 else 'calls'}. Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f}"
                  + _limit_text(max_budget))
    if not est["statements"]:
        console.print("Nothing to ask: no scenario candidate needs the agent, or every one was asked already.")
        return
    facts = _facts(out_dir, engine)
    names = {t for s in statements for t in s["tables"]}
    definitions = facts.definitions(engine, names) if facts else [d for d in (rank_data or {}).get("table_definitions") or [] if d["name"] in names]
    (out_dir / "scenario_variants_prompt.md").write_text(scenario_agent.prompt(statements[:size], definitions, engine, version))
    if dry_run:
        console.print(f"Prompt: [bold]{out_dir / 'scenario_variants_prompt.md'}[/bold]")
        return
    with _paid_step(root, out_dir, None, max_budget):
        if _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes) == "none":
            console.print("Nothing asked: a free look. `codecop bench` still measures every rule variant.")
            return
        try:
            got = scenario_agent.ask(doc, statements, definitions, root, _runner(agent, "scenario"), engine=engine, version=version, model=model,
                                     batch_size=size, answers=_answers(out_dir, engine, version), fresh=fresh)
        except AgentError as e:
            path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
            err.print(f"[red]The agent call failed:[/red] {e}")
            raise typer.Exit(1)
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    console.print(f"{got['asked']} statements asked about, {got['with_variants']} with variants; agent est. ${got['cost_usd']:.2f}. "
                  f"`codecop bench` measures them. Scenarios: [bold]{path}[/bold]")


@app.command()
def scenarios(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json (and the pulled db files). Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: Optional[str] = typer.Option(None, "--engine", help="Default: the engine of rank.json, else the one the pulled files hold."),
    fmt: str = typer.Option("table", "--format", help="table or json (json prints scenarios.json to stdout)."),
    limit: int = typer.Option(12, "--limit", help="Candidates to print, heaviest first."),
) -> None:
    """Scenarios of waste dashboard and analytics systems fix, on every statement CodeCop knows: SQL in code, ORM-translated
    SQL, statements production ran. No agent, no network, no database.

    \b
    empty_reads    runs that mostly return nothing and still read (from the pull)
    key_unusable   a key column inside a function, a map lookup where a key column exists, no bound on the time key,
                   rows read far above rows returned
    heavy_columns  wide columns read for every row of a page; narrow copies (materialized views) that already exist
    count_page     a count beside a paged select; a count over a sorted subquery
    Each candidate is bound to a statement the benchmark can run; `codecop bench` measures its rule variants, `codecop report`
    shows each in one of four states. Variants only an agent can write: `codecop rank --scenario-variants` (paid).

    \b
    Settings under the scenarios table of codecop.toml (defaults in brackets):
    empty_min_share [0.8], empty_min_runs_per_hour [6], empty_min_median_bytes [1000000]
    far_min_rows_read [50000], far_min_ratio [100], far_min_marks [100]
    time_bound_min_table_rows [100000], require_static_where [true], map_lookup_requires_key_column [true],
    key_wrapped_requires_parameter [true], key_safe_functions [the monotonic date and time functions]
    heavy_min_bytes_per_row [1024], copy_min_row_ratio [0.99]
    count_page_scope [function], count_page_min_table_rows [100000], count_page_min_filter_overlap [0.5]
    max_table_variants [3], build_runnable [true], max_runnable [40], order [empty_reads, key_unusable, heavy_columns, count_page]
    """
    from . import scenarios_view

    root, out_dir = _stage_dir(path, out)
    if not (out_dir / "inventory.json").exists():
        err.print(f"[red]No inventory.json in {out_dir}.[/red] Run `codecop discover` first.")
        raise typer.Exit(2)
    rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
    engine = engine or (rank_data or {}).get("engine") or _pulled_engine(out_dir) or "clickhouse"
    obs = _observed_stage(root, out_dir, rank_data, engine)
    doc = _scenarios_stage(root, out_dir, rank_data, obs, engine)
    if fmt == "json":
        print(json.dumps(doc, ensure_ascii=False))
        return
    for line in scenarios_view.summary_lines(doc, limit):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    console.print(f"Scenarios: [bold]{out_dir / SCENARIOS_FILE}[/bold]. `codecop bench` measures the rule variants "
                  "(`--scenarios-only` for those alone); `codecop rank --scenario-variants --dry-run` prints the paid step's estimate.")


_PATTERNS_DETECTED: dict[tuple, str] = {}     # _patterns_stage: the last detection of this process, as JSON


def _patterns_stage(root: Path, out_dir: Path) -> dict | None:
    """patterns.json from the inventory and, when a real database was pulled, its matched workload. Local and cheap
    (no agent, no network), so every scan and every report recomputes it. None when there is no inventory."""
    from . import patterns as pat_mod
    from .realdb import WORKLOAD_FILE

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    db_dir = out_dir if (out_dir / "db_match.json").exists() or (out_dir / WORKLOAD_FILE).exists() else out_dir.parent
    if (db_dir / WORKLOAD_FILE).exists():
        _facts(out_dir)         # refreshes db_match.json against the inventory as it is now
    # the scan asks for patterns from many stages (the plan, the bench, the loops, the report): detected once per inventory,
    # settings and workload in this process (detection reads the repository's functions, seconds to minutes), then the
    # measurements of this out dir merged in as before
    workloads = pat_mod.workloads_in(db_dir)
    st = inv_path.stat()
    key = (str(inv_path.resolve()), st.st_mtime_ns, st.st_size, str(root),
           hashlib.sha256(json.dumps([load_config(root).get("patterns"), workloads], sort_keys=True, default=str).encode()).hexdigest())
    if key not in _PATTERNS_DETECTED:
        _PATTERNS_DETECTED.clear()
        _PATTERNS_DETECTED[key] = json.dumps(pat_mod.detect(json.loads(inv_path.read_text()), load_config(root).get("patterns"), workloads,
                                                            root=root if root.is_dir() else None))
    data = json.loads(_PATTERNS_DETECTED[key])
    # the loop benchmark's results (loops.json, written by `codecop bench`), joined by fingerprint (loopbench.py)
    from . import loopbench
    loopbench.merge(data, loopbench.load(out_dir), load_config(root).get("loops"))
    from . import loophoist     # the same read every turn, run again in the sandbox (hoist.json)
    loophoist.merge(data, loophoist.load(out_dir))
    (out_dir / "patterns.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return data


def _loops_for_bench(root: Path, out_dir: Path, rank_data: dict, prof: dict | None, runs: int, only: set[str] | None = None):
    """(patterns.json, plans, the bench hook): every qualifying loop member that runs, benchmarked as N statements
    against one batched statement (loopbench.py). `only`: a follow-up proof of these member call sites."""
    from . import loopbench

    pats = _patterns_stage(root, out_dir)
    if not pats or not pats.get("patterns"):
        return pats, [], None
    settings = load_config(root).get("loops")
    loopbench.with_agent_statements(pats, loopbench.load(out_dir))
    inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
    plans = loopbench.prepare(pats, rank_data, inv, settings, root=root if root.is_dir() else None)
    if only is not None:
        plans = [p for p in plans if p.get("site_id") in only]
    active = [p for p in plans if not p.get("skip")]
    qualifying = sum(1 for p in pats["patterns"] if (p.get("batch") or {}).get("qualifies"))
    unbenchable = sum(1 for p in plans if p.get("skip") == "engine_not_benchmarkable")
    elsewhere = sum(1 for p in plans if p.get("skip") == "other_engine_run")
    by_rule = sum(1 for p in active if p.get("synthesized"))
    err.print(f"[dim]  {qualifying} loop pattern(s) qualify by rule; {len(active)} member(s) with a batched statement to benchmark"
              + (f" ({by_rule} made runnable by rule from their own SQL)" if by_rule else "")
              + (f"; {unbenchable} on an engine CodeCop has no sandbox for (engine not benchmarkable)" if unbenchable else "")
              + (f"; {elsewhere} on another engine than this benchmark's" if elsewhere else "")
              + f"; {len(plans) - len(active) - unbenchable - elsewhere} not runnable or no rule.[/dim]")
    if not active:
        return pats, plans, None
    return pats, plans, loopbench.Collector(plans, max(int(loopbench.settings_of(settings)["runs"]), 1), settings,
                                           lambda msg: err.print(f"[dim]  {msg}[/dim]"))


def _loops_on_schema(root: Path, out_dir: Path, engine: str | None) -> tuple[dict, dict] | None:
    """(rank, profile) for loop members runnable by rule on the repository's own schema (loopschema.py), when there is no
    rank.json. `engine`: the one asked for, else the engine with the most such statements. None when none can run."""
    from . import engines as engines_mod, loopschema

    pats = _patterns_stage(root, out_dir)
    if not pats or not pats.get("patterns"):
        return None
    inv = json.loads((out_dir / "inventory.json").read_text())
    cfg = load_config(root)
    best = None
    for name in [engines_mod.get(engine).name] if engine else engines_mod.supported():
        rank_data, prof, notes = loopschema.augment(pats, inv, name, cfg.get("loopschema"), cfg.get("loops"))
        for n in notes:
            err.print(f"[dim]  {name}: {n}[/dim]")
        if rank_data and (best is None or len(rank_data["candidates"]) > len(best[0]["candidates"])):
            best = (rank_data, prof)
    if best and not engine:
        err.print(f"[dim]  no rank.json: loop members on {engines_mod.get(best[0]['engine']).label} benchmarked on the repository's "
                  "schema (--engine to choose another)[/dim]")
    return best


MEASURED_LOOP_REASONS = ("batch_verified", "batch_reads_more", "loop_item_not_reproduced", "sameness_not_shown", "parameters_match_no_rows")


def _with_writes(root: Path, out_dir: Path, rank_data: dict | None, prof: dict | None, engine: str | None = None,
                 save: bool = True) -> tuple[dict | None, dict | None]:
    """rank and profile with the write statements as candidates of their own (writes.py: `W-001`), each written table's
    definition from the run, the pulled catalog or the repository's schema; writes.json records the plan."""
    from . import writes as writes_mod
    inv_path = out_dir / "inventory.json"
    engine = (rank_data or {}).get("engine") or engine
    if not inv_path.exists() or not engine:
        return rank_data, prof
    cfg = load_config(root)
    # all writes, also on a pull request: a write brings its table's unique keys into the sandbox's definition, and the
    # reads in scope are measured on that definition (narrowing the writes changed what a read in the change measured)
    inv_w = json.loads(inv_path.read_text())
    from . import loopbench as loopbench_mod
    agent_sql = {sid: st["sql"] for sid, st in ((loopbench_mod.load(out_dir) or {}).get("agent_statements") or {}).items()
                 if isinstance(st, dict) and st.get("write") and st.get("sql")}
    for s in inv_w.get("call_sites") or []:
        if str(s.get("id")) in agent_sql:
            s["agent_write_sql"] = agent_sql[str(s["id"])]      # the paid step's per-item write: run when rules have no text
    previous_doc = writes_mod.load(out_dir)
    rank2, prof2, doc = writes_mod.extend(rank_data, prof, inv_w, engine, _facts(out_dir, engine),
                                          cfg.get("writes"), cfg.get("loopschema"),
                                          previous=previous_doc if (previous_doc or {}).get("engine") == engine else None)
    s = doc.get("summary") or {}
    if s.get("write_sites"):
        why = "; ".join(f"{n} {writes_mod.WORDS.get(r, r)}" for r, n in (s.get("not_built") or {}).items())
        err.print(f"[dim]  writes: {s['write_sites']} write call sites; {s.get('candidates', 0)} statements benchmarked as writes "
                  f"({s.get('sites_with_candidate', 0)} sites), {s.get('index_variants', 0)} with an index for their predicate"
                  + (f"; not benchmarked: {why}" if why else "") + "[/dim]")
    if engine == "clickhouse" and (out_dir / "db_workload.json").exists():
        # production's tiny inserts per table (evidence with counts; a trade-off, not a win)
        doc["ch_tiny_inserts"] = writes_mod.ch_tiny_inserts(json.loads((out_dir / "db_workload.json").read_text()),
                                                            json.loads(inv_path.read_text()), cfg.get("writes"))
        if doc["ch_tiny_inserts"]:
            err.print(f"[dim]  writes: {len(doc['ch_tiny_inserts'])} ClickHouse tables take many small inserts in production "
                      "(evidence: batching or async_insert is a trade-off)[/dim]")
    if save:
        doc["candidates"] = [c for c in rank2.get("candidates") or [] if writes_mod.is_write_candidate(c)]
        doc["table_definitions"] = [d for d in rank2.get("table_definitions") or [] if writes_mod.bare(d["name"]) in set(doc.get("tables_added") or [])]
        writes_mod.keep_measured(doc, previous_doc, out_dir)
        (out_dir / writes_mod.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    return rank2, prof2


def _writes_saved(out_dir: Path, rank_data: dict | None) -> dict | None:
    """rank with the write candidates the last bench made (writes.json), for the report."""
    from . import writes as writes_mod
    doc = writes_mod.load(out_dir)
    if not doc or not doc.get("candidates") or rank_data is None or doc.get("engine") != rank_data.get("engine"):
        return rank_data
    have = {c["finding"] for c in rank_data.get("candidates") or []}
    names = {writes_mod.bare(d["name"]) for d in rank_data.get("table_definitions") or []}
    return {**rank_data, "candidates": list(rank_data.get("candidates") or []) + [c for c in doc["candidates"] if c["finding"] not in have],
            "table_definitions": list(rank_data.get("table_definitions") or []) + [d for d in doc.get("table_definitions") or []
                                                                                  if writes_mod.bare(d["name"]) not in names]}


def _loops_with_schema(root: Path, out_dir: Path, rank_data: dict, prof: dict | None) -> tuple[dict, dict | None]:
    """rank and profile with the loop members no candidate stands for, runnable by rule from their own SQL or their ORM
    call's translation, and the tables they read that no candidate loads written from the repository's schema
    (loopschema.extend; labelled schema only)."""
    from . import loopschema

    inv_path = out_dir / "inventory.json"
    pats = _patterns_stage(root, out_dir) if inv_path.exists() else None
    if not pats:
        return rank_data, prof
    from . import loopbench
    saved = loopbench.load(out_dir)
    loopbench.with_agent_statements(pats, saved)
    cfg = load_config(root)
    rank2, prof2, rep = loopschema.extend(rank_data, prof, pats, json.loads(inv_path.read_text()), cfg.get("loopschema"), cfg.get("loops"),
                                          (saved or {}).get("agent_statements"))
    if rep["wanted"]:
        why = "; ".join(f"{n} {r}" for r, n in rep["not_built"].items())
        err.print(f"[dim]  loop members: {rep['wanted']}, {rep['covered']} with a candidate already; made runnable by rule {rep['built']}"
                  + (f", reading {len(rep['tables_added'])} table(s) written from the repository's schema (schema only)" if rep["tables_added"] else "")
                  + (f"; {rep['over_max']} over [loopschema] max_members" if rep["over_max"] else "")
                  + (f"; not runnable: {why}" if why else "") + "[/dim]")
    rank2["members_why"] = {**(rank_data.get("members_why") or {}), **rep["why_by_site"]}
    return rank2, prof2


def _follow_up_rank(root: Path, out_dir: Path, rank_data: dict, sites: set[str], groups: set[str],
                    findings: set[str] | None = None) -> tuple[dict, set[str]]:
    """rank with only the statements the chosen loop members and scan groups need (their candidates, without variants:
    those were measured by the bench before), the `findings` asked about again (with their variants), and the tables they
    read. Planned as the bench plans them."""
    from . import groupbench, loopbench
    keep: set[str] = set()
    synthesized: list[dict] = []
    findings = set(findings or ())
    tables: set[str] = set()
    pats = _patterns_stage(root, out_dir) if sites else None
    if pats:
        loopbench.with_agent_statements(pats, loopbench.load(out_dir))
        inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
        known = {c.get("finding") for c in rank_data.get("candidates") or []}
        for p in loopbench.prepare(pats, rank_data, inv, load_config(root).get("loops"), root=root if root.is_dir() else None):
            if p.get("site_id") in sites and not p.get("skip"):
                if p.get("finding"):
                    keep.add(p["finding"])
                if p.get("synthesized") and p.get("cand") and p["cand"].get("finding") not in known:
                    # a member runnable by rule that no candidate stands for: its statement is run so its tables are loaded
                    synthesized.append({**p["cand"], "variants": []})
                    known.add(p["cand"].get("finding"))
                if p.get("driver") and (p["driver"] or {}).get("finding"):
                    keep.add(p["driver"]["finding"])
                tables |= set((p.get("cand") or {}).get("tables") or [])
    gdoc = _groups_stage(root, out_dir) if groups else None
    for g in (gdoc or {}).get("groups") or []:
        if g.get("id") in groups:
            keep |= {c["finding"] for c in groupbench.candidates_of(g, rank_data.get("candidates") or []).values()}
    cands = [c if c.get("finding") in findings else {**c, "variants": []} for c in rank_data.get("candidates") or []
             if c.get("finding") in keep | findings] + synthesized
    tables |= {t for c in cands for t in c.get("tables") or []}
    short = {t.replace('"', "").split(".")[-1].lower() for t in tables}
    defs = [d for d in rank_data.get("table_definitions") or [] if d["name"].replace('"', "").split(".")[-1].lower() in short]
    return {**rank_data, "candidates": cands, "table_definitions": defs}, short


def _loops_after_bench(root: Path, out_dir: Path, pats: dict, plans: list[dict], collector, generated_at: str | None,
                       only_sites: set[str] | None = None) -> dict:
    """loops.json from the bench's loop results, and patterns.json with them. `only_sites`: a follow-up proof measured just
    these members; every other member keeps what the bench before measured."""
    from . import loopbench

    settings = load_config(root).get("loops")
    old = loopbench.load(out_dir) or {}
    doc = loopbench.results_doc(pats, plans, collector.last() if collector else [], settings, generated_at)
    if only_sites is not None:
        old_by_fp = {e["fingerprint"]: e for e in old.get("patterns") or []}
        by_fp = {p["fingerprint"]: p for p in pats.get("patterns") or []}
        for e in doc["patterns"]:
            # a member this proof did not measure (not chosen, or its plan did not run) keeps what the bench before measured
            fresh = {m["site_id"]: m for m in e["members"]
                     if m["site_id"] in only_sites and (m.get("outcome") or {}).get("reason") != "bench_not_run"}
            prev = (old_by_fp.get(e["fingerprint"]) or {}).get("members") or []
            seen = {m["site_id"] for m in prev}
            e["members"] = [fresh.get(m["site_id"], m) for m in prev] + [m for m in e["members"] if m["site_id"] not in seen]
            e["outcome"] = loopbench.pattern_outcome(by_fp.get(e["fingerprint"]) or {}, e["members"], loopbench.settings_of(settings),
                                                     next((p.get("engine") for p in plans if p.get("engine")), None))
        doc["outcomes"] = loopbench.summarize(doc["patterns"])
    for k in LOOP_AGENT_KEYS:
        if old.get(k):
            doc[k] = old[k]
    from . import loopworth     # what the loop does besides the read, and how much the batch saves for its items
    loopworth.apply(doc, pats, root, out_dir, json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None,
                    load_config(root).get("blockers"))
    (out_dir / loopbench.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    _patterns_stage(root, out_dir)
    return doc


def _groups_stage(root: Path, out_dir: Path) -> dict | None:
    """groups.json: scan groups from the inventory and the pulled workload (groups.py). Local and cheap: no agent, no
    network. A result `codecop bench` wrote is kept for a group whose fingerprint is unchanged. None without an inventory."""
    from . import groups as groups_mod

    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return None
    db_dir = out_dir if (out_dir / "db_match.json").exists() or (out_dir / "db_workload.json").exists() else out_dir.parent
    if (db_dir / "db_workload.json").exists():
        _facts(out_dir)         # refreshes db_match.json against the inventory as it is now
    old = groups_mod.load(out_dir)
    data = groups_mod.stage(out_dir, json.loads(inv_path.read_text()), load_config(root).get("groups"))
    if old:
        prev = {g["fingerprint"]: g for g in old.get("groups") or []}
        # the agent's answers stay with their group (paid once: an unchanged group is not asked again)
        for g in data["groups"]:
            for k in ("variants", "runnable_members", "result", "outcome", "agent_variants", "agent_asked"):
                if k in (prev.get(g["fingerprint"]) or {}):
                    g[k] = prev[g["fingerprint"]][k]
        if old.get("agent"):
            data["agent"] = old["agent"]
        if old.get("outcomes"):
            from . import groupbench
            data["outcomes"] = groupbench.summarize(data)
        (out_dir / groups_mod.FILE).write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return data


def _with_members(root: Path, out_dir: Path, rank_data: dict, prof: dict | None) -> tuple[dict, dict | None, dict]:
    """rank and profile with the scan-group and loop members that no candidate stands for, made runnable by rule
    (members.py), their tables' real definitions and a profile from the catalog (catalog_profile.augment)."""
    from . import catalog_profile, members

    engine = rank_data.get("engine") or "clickhouse"
    facts = _facts(out_dir, engine)
    inv_path = out_dir / "inventory.json"
    if facts is None or not inv_path.exists() or engine not in members.ENGINES:
        return rank_data, prof, {}
    cfg = load_config(root)
    cands, rep = members.build(json.loads(inv_path.read_text()), _groups_stage(root, out_dir), _patterns_stage(root, out_dir), rank_data,
                               facts, engine, cfg.get("members"), cfg.get("dynamic"), cfg.get("loops"))
    if rep["wanted"]:
        why = "; ".join(f"{n} {r}" for r, n in rep["not_built"].items())
        err.print(f"[dim]  group and loop members: {rep['wanted']} on {engine}, {rep['covered']} with a candidate already; made runnable by rule "
                  f"{rep['built']['code']} from their own SQL and {rep['built']['query_log']} from the statement production ran"
                  + (f"; {rep['over_max']} over [members] max_candidates" if rep["over_max"] else "") + (f"; not runnable: {why}" if why else "") + "[/dim]")
    if not cands:
        return {**rank_data, "members_why": rep["why_by_site"]}, prof, {}
    rank2, prof2, _ = catalog_profile.augment(rank_data, prof, {"candidates": cands}, facts, engine)
    rank2["members_why"] = rep["why_by_site"]
    return rank2, prof2, catalog_profile.production({"candidates": cands})


def _yesno_for_bench(root: Path, out_dir: Path, rank_data: dict):
    """(plans, the bench hook) for the reads whose result the code only tests (yesno.py); ([], None) when there are none."""
    from . import yesno
    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        return [], None
    plans = yesno.prepare(json.loads(inv_path.read_text()), rank_data, load_config(root).get("yesno"))
    if not plans:
        return [], None
    active = [p for p in plans if not p.get("skip")]
    err.print(f"[dim]  yes/no reads: {len(plans)} read(s) whose result the code only tests; {len(active)} with an EXISTS / LIMIT "
              f"form by rule to benchmark[/dim]")
    return plans, (yesno.Collector(plans, load_config(root).get("yesno"), lambda msg: err.print(f"[dim]  {msg}[/dim]")) if active else None)


def _yesno_after_bench(out_dir: Path, plans: list[dict], collector, engine: str | None) -> dict:
    from . import fixgroups, yesno
    doc = yesno.results_doc(plans, collector, engine)
    (out_dir / yesno.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    st = doc["outcomes"]["states"]
    console.print(f"Yes/no reads: {len(plans)}; {fixgroups.states_line(st)}. Yes/no: [bold]{out_dir / yesno.FILE}[/bold]")
    return {"file": yesno.FILE, "sites": len(plans), "outcomes": doc["outcomes"]}


def _shapes_for_bench(root: Path, out_dir: Path, rank_data: dict):
    """(plans, the bench hook) for the statement-shape rules (shapes/: counts, substring search, keyset, bulk writes)."""
    from . import shapes
    inv_path = out_dir / "inventory.json"
    cfg = load_config(root).get("shapes")
    if not inv_path.exists() or (isinstance(cfg, dict) and cfg.get("enabled") is False):
        return [], None
    plans = shapes.prepare(json.loads(inv_path.read_text()), rank_data, cfg, root)
    if not plans:
        return [], None
    active = [p for p in plans if not p.get("skip")]
    by = {}
    for p in plans:
        by[p["rule"]] = by.get(p["rule"], 0) + 1
    err.print(f"[dim]  statement shapes: {len(plans)} ({', '.join(f'{k} {v}' for k, v in by.items())}); {len(active)} to benchmark[/dim]")
    return plans, (shapes.Collector(plans, cfg, lambda msg: err.print(f"[dim]  {msg}[/dim]")) if active else None)


def _shapes_after_bench(out_dir: Path, plans: list[dict], collector, engine: str | None) -> dict:
    from . import fixgroups, shapes
    doc = shapes.results_doc(plans, collector, engine)
    (out_dir / shapes.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    st = doc["outcomes"]["states"]
    console.print(f"Statement shapes: {len(plans)}; {fixgroups.states_line(st)}. Shapes: [bold]{out_dir / shapes.FILE}[/bold]")
    return {"file": shapes.FILE, "plans": len(plans), "outcomes": doc["outcomes"]}


def _groups_for_bench(root: Path, out_dir: Path, rank_data: dict, prof: dict | None, runs: int, only: set[str] | None = None):
    """(groups.json, plans, the profile with the groups' fixtures, the bench hook): what `codecop bench` runs as units.
    `only`: a follow-up proof of these groups."""
    from . import groupbench

    doc = _groups_stage(root, out_dir)
    if not doc or not doc.get("groups") or prof is None:
        return doc, [], prof, None
    settings = load_config(root).get("groupbench")
    if only is not None:
        doc = {**doc, "groups": [g for g in doc["groups"] if g.get("id") in only]}
    prof2, plans = groupbench.prepare(doc, rank_data, prof, settings)
    active = [p for p in plans if not p.get("skip")]
    err.print(f"[dim]  {len(doc['groups'])} scan group(s); {len(active)} with a combined variant to benchmark as a unit.[/dim]")
    hook = groupbench.after_scale(doc, plans, runs, lambda msg: err.print(f"[dim]  {msg}[/dim]")) if active else None
    return doc, plans, prof2 if active else prof, hook


@app.command("groups")
def groups_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    fmt: str = typer.Option("table", "--format", help="table or json (json prints groups.json to stdout)."),
    limit: int = typer.Option(15, "--limit", help="Groups to print, heaviest first."),
    agent_variants: bool = typer.Option(False, "--agent-variants", help="Ask the agent for combined statements of the groups no rule "
                                        "combined (paid). With --dry-run: the estimate and the prompt only."),
    dry_run: bool = typer.Option(False, "--dry-run", help="With --agent-variants: write the prompt and print the estimate; nothing is spent."),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent", help="The coding agent to run (default: claude)."),
    model: Optional[str] = typer.Option(None, "--model"),
    max_budget: Optional[float] = typer.Option(None, "--max-budget-usd"),
    yes: bool = typer.Option(False, "--yes"),
) -> None:
    """Scan groups: statements that run together (one loop body, one entry point, or production shapes whose run counts
    agree) and read the same table under the same filter, and statements that read one CTE or subquery twice. No agent,
    no network, unless --agent-variants is given without --dry-run.

    `codecop bench` runs each group with a combined variant as a unit: the members one after another with one set of
    parameter values, against the combined statement, each member's rows derived from its result and compared.

    \b
    Settings under the groups table of codecop.toml (every threshold is a setting; the defaults are generous):
    min_members_loop 2, min_members_entry_point 3, min_members_counts 2     members a group needs, per source
    entry_point_aggregates_only true, max_entry_point_selects 60            under one entry point
    together_tolerance 0.01, together_slack_runs 1, together_min_runs 10, together_same_client true   run counts agree
    min_shared_predicates 1, require_equality true      the shared filter
    cte_min_refs 2, cte_engines ["clickhouse"]          a CTE or subquery read twice
    use_same_function false                             statements of one function (alternative branches, mostly)
    Under groupbench: heavy_factor 5, max_share 0.05, min_rows 50, grouping_sets true, materialize_cte true,
    max_members_per_variant 20, agent_cost_per_member_usd_low 0.03 / _high 0.06."""
    from . import groupbench

    root, out_dir = _stage_dir(path, out)
    if not (out_dir / "inventory.json").exists():
        err.print(f"[red]No inventory.json in {out_dir}.[/red] Run `codecop discover` first.")
        raise typer.Exit(2)
    data = _groups_stage(root, out_dir)
    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False))
        return
    from . import groups_view
    for line in groups_view.summary_lines(data, limit):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    if not agent_variants:
        console.print(f"Groups: [bold]{out_dir / 'groups.json'}[/bold]. `codecop bench` benchmarks those with a combined variant; "
                      "`codecop groups --agent-variants --dry-run` estimates the paid step for the rest.")
        return
    # with the profile bench uses, so the notes say which tables the agent's profile describes (a run printed "catalog
    # only" here for tables profile.json describes)
    gplan = _groups_plan(root, out_dir)
    if gplan is None:
        console.print("No scan groups: nothing to ask.")
        return
    data, rank_data, engine = gplan["groups"], gplan["rank"], gplan["engine"]
    est = groupbench.estimate(data, load_config(root).get("groupbench"))
    (out_dir / "groups_variants_prompt.md").write_text(groupbench.prompt(data, rank_data, engine, rank_data.get("engine_version") or "",
                                                                        load_config(root).get("groupbench")))
    console.print(f"[bold]Combined statements for scan groups[/bold]: {est['groups']} groups, {est['members']} member statements. "
                  f"Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f}" + _limit_text(max_budget))
    console.print(f"Prompt: [bold]{out_dir / 'groups_variants_prompt.md'}[/bold]")
    if dry_run is True or not est["groups"]:
        return
    from .agent import AgentError
    with _paid_step(root, out_dir, None, max_budget):
        if _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes is True) == "none":
            console.print("Nothing asked: a free look.")
            return
        try:
            got = _groups_ask(root, out_dir, gplan, agent, model, concurrency=_agent_cfg(root)["concurrency"], max_budget=max_budget)
        except AgentError as e:
            err.print(f"[red]The agent call failed:[/red] {e}")
            raise typer.Exit(1)
    console.print(f"{got['asked']} groups asked about in {got['calls']} call(s), {got['with_variants']} with variants; agent est. "
                  f"${got['cost_usd']:.2f}. `codecop bench` measures them."
                  + (f" {got['not_asked_limit']} not asked: the agent's usage limit was reached." if got.get("not_asked_limit") else ""))


def _patterns_of(root: Path, out_dir: Path) -> dict | None:
    """The patterns of this out dir: recomputed when its inventory is here, else the parent's file (one engine of a
    multi-engine scan)."""
    from . import patterns_view

    return _patterns_stage(root, out_dir) or patterns_view.load(out_dir) or patterns_view.load(out_dir.parent)


def _answers(out_dir: Path, engine: str, version: str | None = None):
    """The per-statement answer store of the paid steps after rank (verdicts.Answers): keys from the inventory's table
    definitions, the real catalog's when pulled, the engine and the version."""
    from . import verdicts
    inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
    if version is None:
        try:
            version = (json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else {}).get("engine_version") or ""
        except ValueError:
            version = ""
    return verdicts.Answers(out_dir, inv, _facts(out_dir, engine), engine, version or "")


def _loops_plan(root: Path, out_dir: Path, engine: str | None = None, *, fresh=False, version: str | None = None, quiet: bool = False) -> dict | None:
    """What the loop step would ask, planned exactly as `codecop bench` will run it: rules first (members runnable from their
    own SQL or their ORM call's translation, from the pulled catalog and query log, and the tables no candidate loads
    written from the repository's schema), then the three kinds of question per member call site (batch, statement,
    path), minus what the per-statement answer store already holds. None when there is no loop pattern.
    {patterns, loops (the doc to ask with), rank, inventory, settings, engine, todo, sync}."""
    from . import loopbench
    import contextlib, io
    data = _patterns_stage(root, out_dir)
    if not data or not data.get("patterns"):
        return None
    settings = load_config(root).get("loops")
    rank_path = out_dir / "rank.json"
    rank_data = json.loads(rank_path.read_text()) if rank_path.exists() else None
    engine = (rank_data or {}).get("engine") or engine or "clickhouse"
    inv = json.loads((out_dir / "inventory.json").read_text())
    quiet_ctx = contextlib.redirect_stderr(io.StringIO()) if quiet else contextlib.nullcontext()
    with quiet_ctx:
        rank_data, _, _, _ = _with_observed(root, out_dir, rank_data, None, engine)
        if rank_data is None:
            on_schema = _loops_on_schema(root, out_dir, engine)
            rank_data = on_schema[0] if on_schema else None
        elif rank_data:
            rank_data, _, _ = _with_members(root, out_dir, rank_data, None)
            rank_data, _ = _loops_with_schema(root, out_dir, rank_data, None)
    saved = loopbench.load(out_dir) or {}
    answers = _answers(out_dir, engine, version if version is not None else (rank_data or {}).get("engine_version"))
    synced = loopbench.sync_answers(saved, data, inv, answers, fresh)
    if synced["restored"] or synced["dropped"] or synced["migrated"]:
        # the bench reads the answers from loops.json: it holds exactly what the store holds for the members as they are now
        saved.setdefault("patterns", [])
        (out_dir / loopbench.FILE).write_text(json.dumps(saved, indent=1, ensure_ascii=False, default=str))
    loopbench.with_agent_statements(data, saved)
    plans = loopbench.prepare(data, rank_data, inv, settings, root=root if root.is_dir() else None)
    ldoc = loopbench.results_doc(data, plans, [], settings)
    old_by = {(e["fingerprint"], m["site_id"]): m for e in saved.get("patterns") or [] for m in e.get("members") or []}
    for e in ldoc["patterns"]:
        for m in e["members"]:
            prev = old_by.get((e["fingerprint"], m["site_id"]))
            if prev and (prev.get("outcome") or {}).get("reason") in MEASURED_LOOP_REASONS and m["outcome"]["reason"] == "bench_not_run":
                m["outcome"] = prev["outcome"]           # what the last bench measured (a batch that lost an item, reads more)
            elif m["outcome"]["reason"] == "bench_not_run" and not m.get("variants"):
                m["outcome"] = {"state": "not_judged", "reason": "loop_variants_not_asked", "next_step": "ask_agent_for_loop_variant"}
    for k in LOOP_AGENT_KEYS:
        if saved.get(k):
            ldoc[k] = saved[k]
    return {"patterns": data, "loops": ldoc, "saved": saved, "rank": rank_data or {}, "inventory": inv, "settings": settings,
            "engine": engine, "todo": loopbench.needs_agent(ldoc, data), "sync": synced, "answers": answers}


LOOP_AGENT_KEYS = ("agent_variants", "agent", "agent_statements", "agent_paths", "agent_asked_sites", "agent_answer_keys",
                   "agent_write_batches")


def _loops_ask(root: Path, out_dir: Path, plan: dict, agent: str, model: Optional[str], *, only: set[str] | None = None,
               concurrency: int = 1, max_budget: Optional[float] = None) -> dict:
    """Ask the loop step's questions of `plan` (`only`: these member call sites), store the answers in loops.json (the
    last bench's outcomes stay until the next bench measures the answers) and in the answer store."""
    from . import loopbench
    todo = [t for t in plan["todo"] if only is None or t[1]["site_id"] in only]
    if not todo:
        return {"asked": 0, "with_variants": 0, "with_statements": 0, "paths": 0, "cost_usd": 0.0, "calls": 0,
                "not_asked_budget": 0, "not_asked_limit": 0}
    ldoc, rank_data = plan["loops"], plan["rank"]
    got = loopbench.ask_agent(ldoc, plan["patterns"], rank_data, root, _runner(agent, "loops"), engine=plan["engine"],
                              version=rank_data.get("engine_version") or "", model=model, max_budget_usd=max_budget,
                              settings=plan["settings"], inventory=plan["inventory"], todo=todo, concurrency=concurrency,
                              answers=plan["answers"])
    keep = loopbench.load(out_dir) or ldoc
    for k in LOOP_AGENT_KEYS:
        if ldoc.get(k):
            keep[k] = ldoc[k]
    (out_dir / loopbench.FILE).write_text(json.dumps(keep, indent=1, ensure_ascii=False, default=str))
    return got


def _groups_plan(root: Path, out_dir: Path, *, fresh=False, version: str | None = None, quiet: bool = False) -> dict | None:
    """What the group step would ask: the scan groups no rule combined whose members run (with the members runnable by
    rule from the pulled catalog, as `codecop bench` makes them), minus what the answer store holds. None without groups."""
    from . import groupbench
    import contextlib, io
    data = _groups_stage(root, out_dir)
    if not data or not data.get("groups"):
        return None
    rank_path = out_dir / "rank.json"
    rank_data = json.loads(rank_path.read_text()) if rank_path.exists() else None
    engine = (rank_data or {}).get("engine") or _pulled_engine(out_dir) or "clickhouse"
    prof_now = json.loads((out_dir / "profile.json").read_text()) if (out_dir / "profile.json").exists() else None
    quiet_ctx = contextlib.redirect_stderr(io.StringIO()) if quiet else contextlib.nullcontext()
    with quiet_ctx:
        rank_data, _, _, _ = _with_observed(root, out_dir, rank_data, prof_now, engine)
        if rank_data:
            rank_data, _, _ = _with_members(root, out_dir, rank_data, prof_now)
    rank_data = rank_data or {"candidates": [], "engine": engine}
    if not any(g.get("outcome") for g in data["groups"]):
        _, plans = groupbench.prepare(data, rank_data, {"tables": []}, load_config(root).get("groupbench"))
        by_id = {p["id"]: p for p in plans}
        for g in data["groups"]:
            p = by_id.get(g["id"])
            if p is not None:
                g["runnable_members"] = p.get("runnable")
            g["outcome"] = groupbench.outcome(g, None, p)
    answers = _answers(out_dir, engine, version if version is not None else rank_data.get("engine_version"))
    synced = groupbench.sync_answers(data, rank_data, answers, fresh)
    if synced["restored"] or synced["dropped"] or synced["migrated"]:
        from . import groups as groups_mod
        (out_dir / groups_mod.FILE).write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return {"groups": data, "rank": rank_data, "engine": engine, "todo": groupbench.needs_agent(data), "sync": synced, "answers": answers}


def _groups_ask(root: Path, out_dir: Path, plan: dict, agent: str, model: Optional[str], *, only: set[str] | None = None,
                concurrency: int = 1, max_budget: Optional[float] = None) -> dict:
    from . import groupbench, groups as groups_mod
    data, rank_data = plan["groups"], plan["rank"]
    got = groupbench.ask_agent(data, rank_data, root, _runner(agent, "groups"), engine=plan["engine"],
                               version=rank_data.get("engine_version") or "", model=model, max_budget_usd=max_budget,
                               settings=load_config(root).get("groupbench"), only=only, concurrency=concurrency, answers=plan["answers"])
    (out_dir / groups_mod.FILE).write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return got


@app.command()
def patterns(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    fmt: str = typer.Option("table", "--format", help="table or json (json prints patterns.json to stdout)."),
    limit: int = typer.Option(10, "--limit", help="Patterns to print, heaviest first."),
    agent_variants: bool = typer.Option(False, "--agent-variants", help="Ask the agent for batched statements of the loop members no rule "
                                        "batched (paid). With --dry-run: the estimate and the prompt only."),
    dry_run: bool = typer.Option(False, "--dry-run", help="With --agent-variants: write the prompt and print the estimate; nothing is spent."),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent"),
    model: Optional[str] = typer.Option(None, "--model"),
    max_budget: Optional[float] = typer.Option(None, "--max-budget-usd"),
    yes: bool = typer.Option(False, "--yes"),
) -> None:
    """Waste in how queries are called: loops, repeats and polls, as candidates with evidence. No agent, no network,
    unless --agent-variants is given without --dry-run.

    Reads inventory.json (and db_match.json / db_workload.json when `codecop db pull` ran) and writes patterns.json. A pattern
    is never a verified win: removing it is a change to the code, the schedule or a cache, made by the developer or their
    coding agent (`codecop handoff <id>`).

    \b
    Settings under the patterns table of codecop.toml (every threshold is a setting; the defaults are generous):
    max_hop 10                 caller hops between a loop and its query that are considered
    fixed_min_items 20         a literal list shorter than this is bounded and small: set aside
    max_members 50             call sites listed per pattern (member_count keeps the full number)
    agree_tolerance 0.25       measured runs per driver run within this share of the code's figure agree
    together_tolerance 0.01, together_min_runs 500     shapes whose run counts agree fire together
    hot_min_runs 1000, hot_max_rows 10                 hot query, tiny result
    aggregate_min_runs 100, aggregate_min_bytes_per_run 10000000   heavy aggregate recomputed
    large_result_rows 10000    rows handed to the code per run
    max_loop_lines 400         lines of a loop read to tell a retry, a drain or a guarded branch
    report_detail 30           patterns whose loop report.html draws
    one_off_roles ["migration"]   code that runs once: its loops are counted, not patterns

    `codecop bench` benchmarks every loop pattern that qualifies (a query per row of another query or per item, its loop
    traced and its query taking the item): the member once per item against one batched statement (loops.json).
    Settings under the loops table: items_typical 50, heavy_factor 10, max_items 5000, min_items 2, chunk_size 1000,
    absent_share 0.1, duplicate_items 1, max_compare_rows 500000, min_items_per_run_measured 1.5, runs 1,
    fan_out_items true, agent_cost_per_member_usd_low 0.03 / _high 0.06, agent_max_sql_chars 60000.
    """
    from . import loopbench, patterns_view

    root, out_dir = _stage_dir(path, out)
    if not (out_dir / "inventory.json").exists():
        err.print(f"[red]No inventory.json in {out_dir}.[/red] Run `codecop discover` first.")
        raise typer.Exit(2)
    data = _patterns_stage(root, out_dir)
    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False))
        return
    for line in patterns_view.summary_lines(data, limit):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    if data["patterns"]:
        console.print(f"next: codecop handoff {data['patterns'][0]['id']}    text for a developer or a coding agent", highlight=False, markup=False)
    console.print(f"Patterns: [bold]{out_dir / 'patterns.json'}[/bold]")
    if not agent_variants:
        return
    # what the rules make runnable is not asked about: the members runnable by rule from their own SQL or their ORM
    # call's translation, on the repository's schema (loopschema.extend), are planned before anything is counted
    plan = _loops_plan(root, out_dir)
    if plan is None:
        return
    ldoc, rank_data, settings, engine = plan["loops"], plan["rank"], plan["settings"], plan["engine"]
    est = loopbench.estimate(ldoc, settings, data)
    asks = est.get("asks") or {}
    (out_dir / "loops_variants_prompt.md").write_text(loopbench.prompt(ldoc, rank_data, engine, rank_data.get("engine_version") or "",
                                                                       settings, patterns_doc=plan["patterns"], inventory=plan["inventory"],
                                                                       root=root if root.is_dir() else None, todo=plan["todo"]))
    sync = plan["sync"]
    console.print(f"[bold]Loop patterns rules cannot judge[/bold]: {est['patterns']} patterns, {est['members']} member statements "
                  f"({asks.get('statement', 0)} need the per-item statement written, {asks.get('batch', 0)} a batched statement, "
                  f"{asks.get('path', 0)} the loop's path confirmed); {est['calls']} agent call(s). "
                  f"Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f}"
                  + (f"; {sync['restored']} answered before (not paid again)" if sync.get("restored") else "")
                  + _limit_text(max_budget))
    console.print(f"Prompt: [bold]{out_dir / 'loops_variants_prompt.md'}[/bold]")
    if dry_run is True or not est["members"]:
        return
    from .agent import AgentError
    with _paid_step(root, out_dir, None, max_budget):         # the one run budget (budget.py), no question unless over it
        if _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes is True) == "none":
            console.print("Nothing asked: a free look.")
            return
        try:
            got = _loops_ask(root, out_dir, plan, agent, model, concurrency=_agent_cfg(root)["concurrency"], max_budget=max_budget)
        except AgentError as e:
            err.print(f"[red]The agent call failed:[/red] {e}")
            raise typer.Exit(1)
    console.print(f"{got['asked']} member call sites asked about in {got['calls']} call(s): {got['with_statements']} per-item statements, "
                  f"{got['with_variants']} batched statements, {got['paths']} paths answered (sql_from agent; nothing is taken on the "
                  f"agent's word: `codecop bench` runs them and compares every item's rows); agent est. ${got['cost_usd']:.2f}"
                  + (f"; {got['not_asked_budget']} not asked: the budget was reached" if got.get("not_asked_budget") else "")
                  + (f"; {got['not_asked_limit']} not asked: the agent's usage limit was reached" if got.get("not_asked_limit") else "") + ".")


@app.command()
def handoff(
    ref: str = typer.Argument(..., help="A pattern's id in the last run (P-001) or its fingerprint (pat_...), a scan group (G-001), or a finding (Q-001)."),
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding patterns.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    fmt: str = typer.Option("text", "--format", help="text or json."),
) -> None:
    """The hand-off for one pattern: where the loop is, what happens, what was measured, what is suggested and not
    verified, what is not known, and how to check the change. For the developer or their coding agent."""
    from . import patterns_view

    _, out_dir = _stage_dir(path, out)
    findings_file = out_dir / "findings.json"
    if findings_file.exists() and not ref.startswith(("P-", "pat_", "G-", "grp_")):
        # a finding (Q-001, O-002, SB-003): where it is, the change, what the sandbox measured, production today
        found = json.loads(findings_file.read_text())
        f = next((x for x in found.get("findings") or [] if x.get("finding") == ref), None)
        if f is not None:
            from . import resources_view
            if fmt == "json":
                print(json.dumps({"finding": ref, "rows": resources_view.rows(f, found.get("engine", "")),
                                  **({"resource_estimate": f["resource_estimate"]} if "resource_estimate" in f else {})}, ensure_ascii=False, indent=1))
                return
            sys.stdout.write(resources_view.handoff(f, found.get("engine", "")))
            return
    if ref.startswith(("G-", "grp_")):
        from . import groupbench, groups as groups_mod
        gdoc = groups_mod.load(out_dir) or groups_mod.load(out_dir.parent)
        g = next((x for x in (gdoc or {}).get("groups") or [] if ref in (x.get("id"), x.get("fingerprint"))), None)
        if g is None:
            err.print(f"[red]No scan group {ref} in {out_dir / groups_mod.FILE}.[/red] Run `codecop groups` first.")
            raise typer.Exit(2)
        if fmt == "json":
            print(json.dumps(g, ensure_ascii=False, indent=1))
            return
        sys.stdout.write(groupbench.handoff(g))
        return
    data = patterns_view.load(out_dir) or patterns_view.load(out_dir.parent)
    if data is None:
        err.print(f"[red]No patterns.json in {out_dir}.[/red] Run `codecop patterns` first.")
        raise typer.Exit(2)
    p = patterns_view.find(data, ref)
    if p is None:
        err.print(f"[red]No pattern {ref} in {out_dir / 'patterns.json'}.[/red]")
        raise typer.Exit(2)
    inv = out_dir / "inventory.json"
    repo = (json.loads(inv.read_text()).get("repo") or {}) if inv.exists() else {}
    if fmt == "json":
        print(json.dumps(patterns_view.handoff_json(data, p, repo), ensure_ascii=False, indent=1))
        return
    sys.stdout.write(patterns_view.handoff(data, p, repo))


@app.command()
def mcp(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned (for the line saying how far HEAD moved since the scan)."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    print_config: bool = typer.Option(False, "--print-config", help="Print the JSON for Claude Code (.mcp.json) or Cursor (.cursor/mcp.json) and exit."),
    remote: Optional[bool] = typer.Option(None, "--remote/--no-remote", help="Also reach the server you are signed in to (request_review, report, the hosted inbox and scan). Default: [mcp] remote, true."),
    server: Optional[str] = typer.Option(None, "--server", help="The CodeCop server for the hosted tools. Default: the one of `codecop login`."),
    org: Optional[str] = typer.Option(None, "--org", help="Default organisation for the hosted tools. Default: the one chosen at login."),
    project: Optional[str] = typer.Option(None, "--project", help="Default project for the hosted tools. Default: this repository's name."),
    repo_name: Optional[str] = typer.Option(None, "--repo", help="The console repository this checkout is (owner/name), when its name there differs from origin's. Default: [mcp] repo, else origin's owner/name."),
    http: bool = typer.Option(False, "--http", help="With --print-config: the config that reaches the server directly over HTTP."),
) -> None:
    """A local MCP server (stdio) for coding agents. Ten tools: what_to_prove, prove, check_query, request_review,
    context, inbox, answer, note, report, scan. They read the stage files of one out dir and the repository; check_query
    measures on a warm sandbox of generated data on this laptop; note writes one note to .codecop-learnings/ (basis
    claimed). When you are signed in (`codecop login` or CODECOP_TOKEN) the same names also reach the server (request_review,
    report, the hosted inbox and scan); only their arguments leave the laptop. --no-remote or [mcp] remote = false turns
    that off. See docs/mcp.md."""
    import shutil
    from . import agentfacts, client, mcpremote, mcpserver

    root, out_dir = _stage_dir(path, out)
    out_dir = out_dir.resolve()
    repo = root if (root / ".git").exists() else None
    if print_config:
        command = shutil.which("codecop") or "codecop"
        print(json.dumps(mcpserver.client_config(out_dir, repo, command, client.server_url(server) if http else ""), indent=2))
        err.print("Teach the agent when to use these tools: `codecop skill install` (Claude Code; --agents-md for AGENTS.md).")
        return
    settings = mcpremote.settings_of(load_config(root))
    if remote is not None:
        settings["remote"] = remote
    if repo_name:
        settings["repo"] = repo_name
    # a scan's out dir; one that holds only notes (`note` with no scan writes them there) is not a scan
    has_stage = out_dir.is_dir() and (out is not None or any((out_dir / f).exists() for f in agentfacts.Stage.FILES))
    if not has_stage and not settings["remote"] and repo is None:
        err.print(f"[red]No out dir {out_dir}.[/red] Run `codecop scan` first, or pass --out.")
        raise typer.Exit(2)
    stage = None
    if has_stage:
        stage = agentfacts.Stage(out_dir, repo)
        stage.learn_root = root
    console = None
    if settings["remote"]:
        from .proofs.sync import repo_of
        # the same name the upload uses when one is set; else the scan's, else origin's (a checkout with no scan)
        named = str(settings.get("repo") or "").strip()
        console = mcpremote.Remote(server, org, project, settings,
                                   repo_name=named or mcpremote.project_of(out_dir if has_stage else None)
                                   or (repo_of(settings, repo) if repo is not None else None))
    mcpserver.serve(stage, remote=console, root=repo, settings=settings)


def _tier(out_dir: Path, rank_data: dict, measured_tier: str) -> str:
    """The evidence tier as the report will state it: real definitions and a real workload raise it."""
    facts = _facts(out_dir, rank_data["engine"])
    return facts.evidence_tier(rank_data["engine"], rank_data.get("table_definitions") or [], measured_tier) if facts else measured_tier


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 90 else f"{seconds:.0f} s"


@app.command()
def rank(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: str = typer.Option("clickhouse", "--engine"),
    engine_version: Optional[str] = typer.Option(None, "--engine-version", help="Default: codecop.toml, else the best evidence from discover."),
    top: int = typer.Option(10, "--top", hidden=True, help="Deprecated: there is no limit on the candidates per agent call."),
    shortlist_size: int = typer.Option(40, "--shortlist", hidden=True, help="With --depth top: call sites shown to the agent (debugging)."),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent", help="The coding agent to run (default: claude)."),
    model: Optional[str] = typer.Option(None, "--model", help="Default: opus for claude."),
    include: list[str] = typer.Option([], "--path", help="Only rank call sites under this sub-path. Repeatable."),
    budget: Optional[str] = typer.Option(None, "--budget", help="The run budget in US dollars (est. at API rates), or `none`. "
                                         "Default: budget_usd under [agent] in codecop.toml, else 50. Typing it is consent."),
    max_budget: Optional[float] = typer.Option(None, "--max-budget-usd", hidden=True, help="Deprecated name of --budget."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan, write the first prompt to rank_prompt.md and stop. Spends nothing."),
    classify: bool = typer.Option(True, "--classify-areas/--no-classify-areas",
                                  help="First have the agent say which directories are services, jobs, scripts or tests."),
    depth: str = typer.Option("app", "--depth", help="app: every query of app and job code, request paths and recurring work first "
                              "(scripts, tooling, migrations and tests stay out). paths: only queries reached from an HTTP route, "
                              "workflow, activity, job or consumer. all: scripts and tooling too. top: only the best --shortlist (debugging)."),
    batch_size: Optional[int] = typer.Option(None, "--batch-size", help="Distinct queries per agent call. Default: [agent] items_per_call.rank, 40."),
    concurrency: Optional[int] = typer.Option(None, "--concurrency", help="Agent calls at a time. Default: [agent] concurrency, 6."),
    resume: bool = typer.Option(False, "--resume", hidden=True, help="No effect: answers stored per query are always reused (--fresh asks again)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Never ask, also when the estimate is above the budget: spend the budget in value order."),
    use_db: bool = typer.Option(True, "--db/--no-db", help="Use the real catalog and workload from `codecop db pull` when the out dir has them."),
    keep: bool = typer.Option(True, "--keep-earlier/--fresh", help="Keep the candidates and variants an earlier rank of the same commit "
                              "found and this one did not (two runs of an agent do not propose the same things). --fresh starts over "
                              "and asks again about every query (stored answers are replaced, never deleted)."),
    queue: Optional[str] = typer.Option(None, "--queue", hidden=True, help="Set by `codecop scan`: the query ids the run budget covers."),
    fresh_items: Optional[str] = typer.Option(None, "--fresh-items", hidden=True, help="Set by `codecop scan --fresh X`: ask again about these."),
    require_sandbox: bool = typer.Option(False, "--require-sandbox/--no-require-sandbox", help="Check, before any agent call, that the "
                                         "sandbox image for this repository's version is there (pulling it if needed), and stop if "
                                         "nothing could be benchmarked. `codecop scan` always does."),
    observed_variants: bool = typer.Option(False, "--observed-variants", help="Instead of ranking: ask the agent for faster variants of the "
                                           "statements production ran (observed.json, `codecop observe`). Their baselines stay as production ran "
                                           "them. Paid: the estimate is shown and confirmed first; --dry-run writes the prompt and stops."),
    scenario_variants: bool = typer.Option(False, "--scenario-variants", help="Instead of ranking: ask the agent for the variants of "
                                           "scenario candidates that no rule can write (a rewritten predicate, a time bound, fewer columns; "
                                           "scenarios.json, `codecop scenarios`). Paid: the estimate is shown and confirmed first; "
                                           "--dry-run writes the prompt and stops."),
    focus: str = typer.Option("", "--focus", help="join: rank only the join statements CodeCop flagged (joins.json, local and free to "
                              "build), with each statement's join facts and signals in the prompt. assembled: only the queries the "
                              "earlier rank could not resolve (SQL built at run time, a piece of a longer statement, a table the "
                              "repository does not define), for the agent to write out from their builders. Paid like any rank; "
                              "--dry-run shows the plan and the estimate and writes the first prompt."),
) -> None:
    """Have your coding agent pick the candidates worth benchmarking.

    Every answer is stored per query (agent_verdicts.json): a query answered before, with the same SQL, the same table
    definitions, engine version and prompt, is never asked (or paid for) again; `--fresh` asks again. The run spends
    under one budget (`--budget`, default `[agent] budget_usd`, 50) and asks a question only on a terminal when the
    estimate is above it.

    Settings under the rank table of codecop.toml: max_sql_chars (each query's SQL is shown to the agent up to this many
    characters, default 60000; a fixed statement longer than that which the agent rejects is reported as
    sql_too_long_for_agent). With a real catalog and workload (`codecop db pull`), queries are rejected by rule before the
    agent is paid, and only when their measured total load is negligible: already_cheap when a mean run reads at most
    cheap_max_bytes_per_run bytes (default 1048576) and the query is under cheap_max_share of all bytes read (default
    0.01); small_table when every table it reads has at most small_table_max_rows rows (default 10000) and
    small_table_max_bytes on disk (default 67108864) and the query is under small_table_max_share (default 0.01). A
    query on tiny tables that is a large share of all bytes read always goes to the agent. A floor of 0 turns its rule
    off; skip_by_rule = false turns both off."""
    from . import rank as rank_mod, verdicts as verdicts_mod
    from .agent import AgentError

    root = path.resolve()
    out_dir = out or (statedir.default_out(root))
    inv_path = out_dir / "inventory.json"
    if not inv_path.exists():
        err.print(f"[red]No inventory at {inv_path}.[/red] Run `codecop discover` first.")
        raise typer.Exit(2)
    if depth not in rank_mod.DEPTHS:
        err.print(f"[red]--depth must be one of {', '.join(rank_mod.DEPTHS)}.[/red]")
        raise typer.Exit(2)
    cfg = _agent_cfg(root)
    concurrency = concurrency if isinstance(concurrency, int) and not isinstance(concurrency, bool) and concurrency > 0 else cfg["concurrency"]
    batch_size = batch_size if isinstance(batch_size, int) and not isinstance(batch_size, bool) and batch_size > 0 else \
        cfg["items_per_call"]["assemble" if focus == "assembled" else "rank"]
    keep = keep is not False
    dry_run = dry_run is True
    fresh = verdicts_mod.parse_fresh(fresh_items) if isinstance(fresh_items, (str, set, list)) and fresh_items else False
    if isinstance(fresh_items, (set, list)):
        fresh = set(fresh_items)
    if not keep:
        fresh = True
    queue_ids = set(queue) if isinstance(queue, (set, list, tuple)) else ({x for x in queue.split(",") if x} if isinstance(queue, str) and queue else None)
    inv = json.loads(inv_path.read_text())
    from . import engines as engines_mod
    # The version is the benchmark's concern: rank records what the repository targets and what the sandbox will run.
    # No runtime is needed to rank.
    requested, source = _target_version(root, inv, engine, engine_version)
    if require_sandbox is True and not dry_run:
        sandbox = _require_sandbox(root, inv, engine, engine_version)       # exits 2 before anything is paid for
    else:
        sandbox = engines_mod.get(engine).resolve_version(requested, source)
        if sandbox["note"]:
            err.print(f"[bold yellow]  {sandbox['note']}.[/bold yellow]")
    version = sandbox["version"]
    if not version:
        err.print(f"[red]No {engine} version known.[/red] Pass --engine-version.")
        raise typer.Exit(2)
    # what the agent is told: the server its variants are measured on, and the one they have to work on as well
    prompt_version = version if not (sandbox["changed"] and requested) else (
        f"{version} (the benchmark sandbox; the repository itself targets {requested}, so propose only what works on both)")
    _, budget_value, _ = _budget_of(root, budget, max_budget)
    typed_budget = budget_value if (isinstance(budget, str) and budget) or isinstance(max_budget, (int, float)) else None

    if observed_variants is True:
        return _observed_variants(root, out_dir, engine, version, agent, model, typed_budget, dry_run, yes is True)
    if scenario_variants is True:
        return _scenario_variants(root, out_dir, engine, version, agent, model, typed_budget, dry_run, yes is True)

    def build_plan(inv_now: dict):
        from . import changed as changed_mod
        inv_now = changed_mod.restrict(inv_now)     # `codecop scan --changed-since`: only what the change touches; otherwise all of it
        foc = focus if isinstance(focus, str) else ""     # called from `codecop scan` without the option: no focus
        full = inv_now      # a focused run asks about part of it; the ranking it adds to is looked up in all of it
        if foc not in ("", "join", "assembled"):
            err.print("[red]--focus must be `join` or `assembled`.[/red]")
            raise typer.Exit(2)
        if foc == "assembled":
            from . import assemble as assemble_mod
            earlier = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
            ids = assemble_mod.todo(earlier, inv_now)
            inv_now = assemble_mod.restrict(inv_now, ids)
            console.print(f"[bold]Assembled focus[/bold]: {len(ids):,} queries the earlier rank could not resolve go to the agent, "
                          "to be written out from their builders.")
        elif foc == "join":
            from . import joins as joins_mod
            earlier = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
            doc = _joins_stage(root, out_dir, earlier, engine) or {}
            inv_now = joins_mod.restrict(inv_now, doc)
            s = doc.get("summary") or {}
            console.print(f"[bold]Join focus[/bold]: {s.get('join_statements', 0):,} {engine} join statements read, {len(doc.get('agent') or []):,} "
                          f"go to the agent with their signals ({', '.join(f'{k} {v}' for k, v in sorted((s.get('signals') or {}).items()))}). "
                          f"joins.json: {out_dir / JOINS_FILE}")
        else:
            inv_now = _with_join_notes(root, out_dir, inv_now, engine)
        facts_now = _facts(out_dir, engine) if use_db is not False else None
        _measured_excess(out_dir, inv_now)
        try:
            rank_settings = rank_mod.rank_settings(load_config(root).get("rank"))
        except ValueError as e:
            err.print(f"[red]{e}[/red]")
            raise typer.Exit(2)
        p = rank_mod.plan(inv_now, engine, depth=depth, shortlist_size=shortlist_size, paths=include or None, batch_size=batch_size,
                          facts=facts_now, max_sql_chars=rank_settings["max_sql_chars"], skip_settings=rank_settings)
        p.focus = foc
        lo, hi = (RUN.estimator if RUN is not None else _estimator(root, out_dir)).per_item("assemble" if foc == "assembled" else "rank")[:2]
        p.per_query_usd = (lo, hi)
        store = rank_mod.prepare_cache(p, inv_now, out_dir, engine_version=version, facts=facts_now, fresh=fresh, full_inventory=full)
        return inv_now, full, facts_now, p, store, foc

    def say_plan(p, facts_now, inv_now) -> dict:
        if facts_now:
            real_tables, load = facts_now.tables(engine), facts_now.site_load(engine)
            console.print(f"[bold]Real database[/bold]: {len(real_tables):,} {engine} tables from the catalog"
                          + (f"; measured load for {len(load):,} call sites ({facts_now.window(engine)}): ranking by bytes actually read."
                             if load else "; no workload matched to call sites: ranking by static heuristics."))
        est = p.estimate(concurrency)
        if est["skipped_by_rule"]:
            codes = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(est["skipped_codes"].items()))
            console.print(f"[bold]Skipped by rule[/bold] (real catalog and workload): {est['skipped_by_rule']} queries ({codes}) are a negligible "
                          "share of all bytes read and are not shown to the agent; rank.json lists them with their measured numbers after the run. "
                          + (f"Asking about them would have cost an est. ${est['skipped_cost_low_usd']:.2f} to ${est['skipped_cost_high_usd']:.2f} "
                             "at API rates; with --depth top their places in the shortlist go to the next queries instead." if est["refilled"] else
                             f"Est. saved at API rates ${est['saved_low_usd']:.2f} to ${est['saved_high_usd']:.2f}."))
        if p.cut_items():
            console.print(f"[yellow]{len(p.cut_items())} queries are longer than {p.max_sql_chars:,} characters[/yellow]: the agent is shown "
                          "the start of each (rank.max_sql_chars in codecop.toml), and a rejection of one is reported as sql_too_long_for_agent.")
        scope = {"top": f"the best {shortlist_size}", "paths": "every query on a request path",
                 "app": "every query of app and job code, request paths first", "all": "every query"}[depth]
        console.print(
            f"[bold]Rank plan[/bold] ({depth}: {scope}): {est['queries']:,} distinct queries at {est['sites']:,} call sites to ask about, "
            f"of {p.select_sites:,} {engine} SELECT call sites ({p.unique_queries:,} distinct)"
            + (f"; {est['answered_before']:,} answered before, not asked again" if est["answered_before"] else "") + ".")
        limit = RUN.remaining() if RUN is not None else budget_value
        if est["batches"]:
            console.print(
                f"  {est['batches']} agent {'batch' if est['batches'] == 1 else 'batches'} of about {len(p.batches[0])}, "
                f"{min(concurrency, est['batches'])} at a time. Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f}, "
                f"{_minutes(est['seconds_low'])} to {_minutes(est['seconds_high'])}."
                + (f" Limit: ${limit:.2f} in total." if limit is not None else " No budget limit (--budget none)."))
        elif depth == "paths" and p.unique_queries and not est["answered_before"]:
            console.print("  No query is reached from an HTTP route, workflow, activity, job or consumer. `--depth app` examines all app code.")
        _event("rank", "progress", "plan", f"{est['queries']:,} queries in {est['batches']} batches",
               {"depth": depth, "select_sites": p.select_sites, "unique_queries": p.unique_queries, **est,
                "concurrency": concurrency, "budget_usd": limit})
        if p.batches:
            first_known = [{**d, "note": facts_now.table_note(engine, d["name"])} for d in facts_now.definitions(
                engine, {rank_mod.canonical_table(t, engine) for c in p.batches[0] for t in c["tables"]})] if facts_now else None
            notes = _learn_notes(root, out_dir, engine)
            prompt = rank_mod.build_prompt(inv_now, p.batches[0], p.select_sites, engine, prompt_version, top, first_known, (1, len(p.batches)),
                                           p.max_sql_chars, focus=p.focus,
                                           notes=notes({t.split(".")[-1] for c in p.batches[0] for t in c["tables"]},
                                                       {c.get("file") for c in p.batches[0]}) if notes else "")
            (out_dir / "rank_prompt.md").write_text(prompt)
            err.print(f"[dim]  the first prompt is about {len(prompt) // 4:,} tokens[/dim]")
        return est

    if dry_run:
        inv_s, inv_full, facts, plan, _, focus_now = build_plan(inv)
        say_plan(plan, facts, inv_s)
        console.print(f"Prompt: [bold]{out_dir / 'rank_prompt.md'}[/bold]. Nothing was spent.")
        return

    with _paid_step(root, out_dir, budget, max_budget) as run:
        spent = 0.0
        if classify and not any(a.get("basis") == "agent" for a in inv.get("areas") or []):
            _event("rank", "progress", "areas_started", "Classifying code areas", {"areas": len(rank_mod.group_areas(inv)[:80])})
            try:
                try:
                    area_runner = _runner(agent, "areas")
                except AgentError:
                    area_runner = None          # every area may be answered before: no agent is needed then
                if area_runner is not None and hasattr(area_runner, "tell"):
                    area_runner.tell("areas", 1)
                areas = rank_mod.classify_areas(inv, root, area_runner, model=model, out_dir=out_dir, fresh=fresh is True)
            except AgentError as e:
                err.print(f"[yellow]Could not classify code areas ({e}); using path-based roles.[/yellow]")
                _event("rank", "progress", "areas_finished", "Code areas not classified", {"ok": False})
            else:
                spent = float(areas["cost_usd"] or 0)
                _write_inventory(inv_path, inv)
                table = Table(title="Code areas, as classified by the agent", title_justify="left")
                for col in ("path", "role", "sites", "what it is"):
                    table.add_column(col, overflow="fold")
                for a in areas["areas"][:25]:
                    table.add_row(a["path"], a["role"], str(a["sites"]), a.get("description", ""))
                console.print(table)
                err.print(f"[dim]  {areas['changed_sites']} call sites changed role; "
                          + (f"agent est. ${areas['cost_usd']:.2f} (API rates), {areas['duration_s']:.0f}s" if areas.get("asked") else
                             f"all {areas['answered_before']} areas answered before, nothing paid") + "[/dim]")
                _event("rank", "progress", "areas_finished", f"{len(areas['areas'])} code areas classified",
                       {"ok": True, "areas": len(areas["areas"]), "changed_sites": areas["changed_sites"],
                        "cost_usd": round(spent, 4), "duration_s": round(areas["duration_s"], 1), "answered_before": areas.get("answered_before", 0)})

        inv_s, inv_full, facts, plan, store, focus_now = build_plan(inv)
        if focus_now == "assembled" and not plan.items and not plan.cached:
            console.print("Nothing to write out: the earlier rank left no query built at run time. rank.json is unchanged.")
            return
        if queue_ids is not None:
            if SCAN_SET_ASIDE:
                # what the scan's sandbox set aside (measured cheap, fixed by rule) is neither asked nor "not asked yet"
                kept = [c for c in plan.items if c["id"] not in SCAN_SET_ASIDE]
                plan.batches = rank_mod.value_batches(kept, plan.batch_size) if plan.depth != "top" else ([kept] if kept else [])
            rank_mod.restrict(plan, queue_ids)          # `codecop scan` chose these within the run budget; the rest is not asked yet
        est = say_plan(plan, facts, inv_s)
        if queue_ids is None and est["batches"]:
            choice = _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes is True)
            if choice == "none":
                rank_mod.restrict(plan, set())
            elif choice == "budget" and run.budget is not None:
                left = run.remaining() or 0.0
                mid = (plan.per_query_usd[0] + plan.per_query_usd[1]) / 2
                fit = int(left // mid) if mid > 0 else len(plan.items)
                if fit < len(plan.items):
                    order = [c["id"] for c in sorted(plan.items, key=lambda c: (_rank_band(c), -c.get("score", 0)))]
                    rank_mod.restrict(plan, set(order[:fit]))
                    console.print(f"  The budget covers {fit:,} of {len(order):,} queries, in value order; the rest is not asked yet.")

        def on_batch(name: str, label: str, counts: dict) -> None:
            colour = {"batch_failed": "yellow", "batch_skipped": "yellow"}.get(name, "dim")
            detail = ""
            if name == "batch_finished" and not counts.get("reused"):
                detail = f": {counts['rejected']} rejected, est. ${counts['cost_usd']:.2f}, {counts['duration_s']:.0f}s"
            elif name == "batch_failed":
                detail = f" ({counts['reason']})"
            err.print(f"[{colour}]  {label}{detail}[/{colour}]")
            _event("rank", "progress", name, label, counts)

        try:
            try:
                runner = _runner(agent, "rank")
                err.print(f"[dim]  {runner.billing_note()}[/dim]")
            except AgentError:
                if plan.batches:
                    raise
                runner = _NoAgent(agent or "agent")        # every query was answered before: no agent is started
            # what other steps' calls hold now comes back when they finish (BudgetRunner waits for it): a batch is not
            # skipped as "budget reached" because a hunt beside it holds its cap; the runner keeps the budget a hard limit
            limit = None if run.left() is None else run.left() + run.held()
            result = rank_mod.run_plan(inv_s, root, runner, plan, engine_version=version, top=top, model=model, max_budget_usd=limit,
                                       out_dir=out_dir, resume=resume is True, concurrency=concurrency, on_event=on_batch, facts=facts,
                                       prompt_version=prompt_version, other_costs={"areas": spent} if spent else None, keep_earlier=keep,
                                       full_inventory=inv_full, fresh=fresh, store=store, tell=getattr(runner, "tell", None),
                                       notes=_learn_notes(root, out_dir, engine))
        except AgentError as e:
            err.print(f"[red]Rank failed:[/red] {e}")
            raise typer.Exit(1)
    from . import changed as changed_mod
    result.update(engine_version_requested=sandbox["requested"], engine_version_source=sandbox["source"],
                  engine_version_note=sandbox["note"])
    (out_dir / "rank.json").write_text(json.dumps(changed_mod.stamp(result), indent=1, ensure_ascii=False))

    table = Table(title=f"Candidates ({engine} {version})", title_justify="left")
    for col in ("finding", "severity", "runs from", "location", "title", "variants"):
        table.add_column(col, overflow="fold")
    for c in result["candidates"]:
        table.add_row(c["finding"], c["severity"], _origin_label(c["origin"]), f"{c['site']['file']}:{c['site']['line']}", c["title"],
                      ", ".join(v["kind"] for v in c["variants"]))
    console.print(table)
    a = result["agent"]
    batches = [b for b in result["batches"] if b.get("key") not in ("stored-verdicts", "not-asked")]
    done = sum(1 for b in batches if b["status"] == "done")
    console.print(f"{len(result['table_definitions'])} table definitions returned, {len(result['rejected'])} queries rejected with a reason. "
                  f"Agent: {a['model'] or '-'}, {done} of {len(batches)} batches, {a['turns']} turns, {a['duration_s']:.0f}s, {_cost(a)}"
                  + (f"; {a['answered_before']:,} queries answered before, not paid again" if a.get("answered_before") else ""))
    kept = result.get("carried") or {}
    if kept.get("unasked"):
        console.print(f"Kept as they were: {kept['unasked']} candidates this focused run ({focus_now}) did not ask about.")
    if kept.get("candidates") or kept.get("variants"):
        console.print(f"Kept from earlier runs of these queries: {kept['candidates']} candidates and {kept['variants']} variants this run did "
                      "not return (`--fresh` starts over).")
    from . import rank as rank_audit
    doubtful = {k: v for k, v in rank_audit.audit_rejections(result, inv_s).items() if v["reasons"]}
    if doubtful:
        console.print(f"[yellow]{len(doubtful)} queries were rejected as already cheap, and the computed access analysis does not confirm it[/yellow] "
                      "(a partitioned table reached only through a join, or joins several indexes could serve). The report lists them.")
    real_defs = sum(1 for d in result["table_definitions"] if d.get("source") == "real catalog")
    if facts:
        console.print(f"Table definitions: {real_defs} from the real database, {len(result['table_definitions']) - real_defs} assembled by the agent. "
                      f"Ranking: {result['scoring']}.")
    if done < len(batches) or a.get("not_asked"):
        missed = sum(b["queries"] for b in batches if b["status"] != "done") + int(a.get("not_asked") or 0)
        why = ", ".join(sorted({b["reason"] for b in batches if b["status"] != "done"} | ({"budget"} if a.get("not_asked") else set())))
        console.print(f"[yellow]{missed} queries were not asked yet ({why}).[/yellow] "
                      f"`codecop rank` asks only about those; answered queries are never paid for again.")
    console.print(f"Rank: [bold]{out_dir / 'rank.json'}[/bold]")


class _NoAgent:
    """Stands in for the agent when every query was answered before: it is never called."""

    def __init__(self, name: str):
        self.name = name

    def billing_mode(self) -> str:
        from . import budget as budget_mod
        return budget_mod.billing_mode()

    def billing_note(self) -> str:
        return "No agent call: every query was answered before."

    def run(self, *args, **kw):
        from .agent import AgentError
        raise AgentError("no agent is available")


def _rank_band(c: dict) -> tuple:
    """A query's place in value order (rank.queries): measured load, then request paths, then the rest."""
    m = c.get("measured")
    if m is not None and float(m.get("share_of_read_bytes") or 0) > 0:
        return (0, -float(m.get("read_bytes") or 0))
    return (1, 0 if c.get("on_path") else 1)


def _with_join_notes(root: Path, out_dir: Path, inv: dict, engine: str) -> dict:
    """The inventory with each join statement CodeCop flagged for the agent carrying its join note, so the statement's one
    rank question covers its joins too (no second paid step for the same statement)."""
    from . import joins as joins_mod
    try:
        earlier = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
        doc = _joins_stage(root, out_dir, earlier, engine) or {}
    except (typer.Exit, OSError, ValueError):
        return inv
    if not doc.get("agent") or doc.get("engine") not in (engine, None):
        return inv
    noted = {c["id"]: c.get("join_note") for c in joins_mod.restrict(inv, doc).get("call_sites") or [] if c.get("join_note")}
    if not noted:
        return inv
    return {**inv, "call_sites": [{**c, "join_note": noted[c["id"]]} if c.get("id") in noted else c for c in inv.get("call_sites") or []]}


def _estimator(root: Path, out_dir: Path):
    from . import budget as budget_mod
    return budget_mod.Estimator(_agent_cfg(root), budget_mod.load_ledger(out_dir), out_dir)


def _stage_dir(path: Path, out: Optional[Path]) -> tuple[Path, Path]:
    root = path.resolve()
    crashlog.OUT = out or (statedir.default_out(root))     # where a guarded failure is written (crashlog.guard)
    return root, crashlog.OUT


def _load_stage(out_dir: Path, name: str, hint: str) -> dict:
    target = out_dir / f"{name}.json"
    if not target.exists():
        err.print(f"[red]No {name}.json in {out_dir}.[/red] Run `codecop {hint}` first.")
        raise typer.Exit(2)
    return json.loads(target.read_text())


def _human(n: float) -> str:
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def _print_profile(prof: dict) -> None:
    for t in prof["tables"]:
        table = Table(title=f"{t['name']}: {t['rows']:,} rows ({t['rows_confidence']} confidence). {t['rows_basis']}",
                      title_justify="left")
        for col in ("column", "shape", "confidence", "source"):
            table.add_column(col, overflow="fold")
        for c in sorted(t["columns"], key=lambda c: {"low": 0, "medium": 1, "high": 2}.get(c["confidence"], 0)):
            bits = [c["kind"]]
            if c.get("distinct"):
                bits.append(f"{c['distinct']:,} distinct")
            if c.get("distribution"):
                bits.append(c["distribution"])
            if c.get("values"):
                bits.append(", ".join(f"{v['value']}:{v['weight']:g}" for v in c["values"][:5]) + ("…" if len(c["values"]) > 5 else ""))
            if c.get("days_back"):
                bits.append(f"last {c['days_back']:g} days")
            if c.get("min") is not None or c.get("max") is not None:
                bits.append(f"{c.get('min')}..{c.get('max')}")
            if c.get("avg_len"):
                bits.append(f"~{c['avg_len']} bytes")
            if c.get("mean_bytes") or c.get("typical_bytes"):
                size = (f"mean {_human(c['mean_bytes'])} bytes" if c.get("mean_bytes") else
                        f"typically {_human(c['typical_bytes'])} bytes" + (f", large {_human(c['large_bytes'])}" if c.get("large_bytes") else ""))
                bits.append(f"{c.get('content') or 'value'}: {size} ({c.get('size_evidence') or 'agent estimate'})")
            if c.get("null_fraction"):
                bits.append(f"{c['null_fraction']:.0%} null")
            if c.get("pinned"):
                bits.append("pinned " + ", ".join(f"{p['value']}={p['share']:g}" for p in c["pinned"]))
            if c.get("sql"):
                bits.append(c["sql"][:60])
            table.add_row(c["name"], "; ".join(bits), c["confidence"], c["source"][:120])
        console.print(table)
        for r in t.get("relations") or []:
            shared = "".join(f"; {s['column']} is that row's {s['parent_column']}" for s in r.get("same_as_parent") or [])
            console.print(f"  relation: {t['name']}.{r['column']} is a row of {r['parent_table']} ({r['parent_column']}){shared}"
                          + (f"  [{r['basis'][:100]}]" if r.get("basis") else ""), markup=False, highlight=False)


def _definition_fp(d: dict) -> str:
    import hashlib
    return hashlib.sha256(" ".join((d.get("create_sql") or "").split()).encode()).hexdigest()[:16]


def _profile_need(rank_data: dict, earlier: dict | None) -> tuple[set[str], int]:
    """(the tables of rank.json the profile step must describe, how many it described before on the same definition). A
    profile.json from before definition fingerprints is trusted for the tables it names."""
    if not earlier:
        return {d["name"] for d in rank_data.get("table_definitions") or []}, 0
    have = {t["name"]: t for t in earlier.get("tables") or [] if t.get("basis") != "catalog, no agent"}
    need, reused = set(), 0
    for d in rank_data.get("table_definitions") or []:
        t = have.get(d["name"])
        if t is None or (t.get("definition_fp") and t["definition_fp"] != _definition_fp(d)):
            need.add(d["name"])
        else:
            reused += 1
    return need, reused


def _profile_cap(run, tables: int) -> float:
    """The table-sizes call's cap: the estimate's high end for its tables, at least `table_sizes_min_cap_usd`, so a call for
    a few tables is sized to them rather than to min_call_usd (it is started whole or not at all)."""
    return round(max(run.estimator.range("profile", tables)[1], float(run.settings.get("table_sizes_min_cap_usd") or 0.0)), 2)


def _profile_fewer(sub: dict, run, held: bool = False) -> dict | None:
    """The table-sizes question cut to the tables the money free now pays for at the estimate's high end (the tables
    most candidates read first), or None when not even one table's worth is free or every table fits. `held`: count
    what calls side by side hold as free (it flows back when they finish; the call waits for them)."""
    if run is None or run.budget is None:
        return None
    left = (run.left("profile") or 0.0) + (run.held() if held else 0.0) - float(run.settings.get("turn_usd") or 0.0)
    per = run.estimator.per_item("profile")[1]
    if per <= 0 or left < max(per, float(run.settings.get("table_sizes_min_cap_usd") or 0.0)):
        return None
    n = int(round(left / per, 6))
    if n < 1 or n >= len(sub["table_definitions"]):
        return None
    reads: dict[str, int] = {}
    for c in sub.get("candidates") or []:
        for t in c.get("tables") or []:
            reads[t] = reads.get(t, 0) + 1
    keep = sorted(sub["table_definitions"], key=lambda d: -reads.get(d["name"], 0))[:n]
    names = {d["name"] for d in keep}
    return {**sub, "table_definitions": keep,
            "candidates": [c for c in sub.get("candidates") or [] if set(c.get("tables") or []) & names] or sub.get("candidates") or []}


def _profile_merge(earlier: dict, got: dict, need: set[str]) -> dict:
    """profile.json with the tables the agent just described put in place of (or beside) the earlier ones; every other
    table stays as it was. The agent cost of every call is kept (`agent.calls`), the total in `agent.cost_usd`."""
    import copy
    out = copy.deepcopy(earlier)
    out["tables"] = [t for t in out.get("tables") or [] if t["name"] not in need] + list(got.get("tables") or [])
    a_old, a_new = dict(out.get("agent") or {}), dict(got.get("agent") or {})
    calls = list(a_old.get("calls") or ([{k: a_old.get(k) for k in ("model", "cost_usd", "duration_s", "turns")}] if a_old.get("cost_usd") else []))
    calls.append({k: a_new.get(k) for k in ("model", "cost_usd", "duration_s", "turns")})
    out["agent"] = {**a_new, "cost_usd": round(sum(float(c.get("cost_usd") or 0) for c in calls), 6), "calls": calls,
                    "turns": sum(int(c.get("turns") or 0) for c in calls)}
    out["generated_at"] = got.get("generated_at") or out.get("generated_at")
    return out


def _profile_stamp(prof: dict, rank_data: dict) -> dict:
    from . import profile as profile_mod
    defs = {d["name"]: d for d in rank_data.get("table_definitions") or []}
    for t in prof.get("tables") or []:
        if t["name"] in defs and not t.get("definition_fp"):
            t["definition_fp"] = _definition_fp(defs[t["name"]])
    # a candidate added after its tables were described gets rows holding its own parameter values (profile.rule_fixtures)
    added = profile_mod.rule_fixtures(prof, rank_data)
    if added:
        console.print(f"  {len(added)} fixture(s) by rule for candidates added after their tables were described: their parameter "
                      "values now exist in the generated rows.", markup=False, highlight=False)
    return prof


def _profile_observed(root: Path, out_dir: Path, path: Path, out: Optional[Path], agent: str, model: Optional[str],
                      max_budget: Optional[float], db_sizes: bool, dry_run: bool, yes: bool) -> None:
    """`codecop profile --observed`: the paid step that has the agent describe the tables the statements production ran
    read and profile.json does not describe. Merged into profile.json beside the tables already there (never over them)."""
    from . import profile as profile_mod
    from .agent import AgentError

    engine = "clickhouse"
    rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else None
    if rank_data:
        engine = rank_data.get("engine") or engine
    obs = _observed_stage(root, out_dir, rank_data, engine)
    # the statements built for scenarios (scenarios.json, SB-*) are benchmarked on catalog-only data too: their tables are
    # asked about with the statements production ran (otherwise the tables of scenario statements stay catalog only)
    scen = _scenarios_stage(root, out_dir, rank_data, obs, engine) if obs is not None or (out_dir / SCENARIOS_FILE).exists() else None
    runnable = [c for c in (scen or {}).get("runnable") or [] if c.get("tables")]
    if not (obs or {}).get("candidates") and not runnable:
        err.print(f"[yellow]No observed candidates in {out_dir}.[/yellow] Run `codecop db pull` and `codecop observe` first (local, free).")
        raise typer.Exit(2)
    obs = {**(obs or {}), "candidates": list((obs or {}).get("candidates") or []) + runnable}
    target = out_dir / "profile.json"
    prof = json.loads(target.read_text()) if target.exists() else None
    facts = _facts(out_dir, engine)
    plan = profile_mod.observed_plan(obs, prof, facts, engine, (rank_data or {}).get("engine_version") or "")
    if not plan["tables"]:
        console.print("Every table the statements production ran read is described in profile.json already: nothing to ask.")
        return
    est = plan["estimate"]
    console.print(f"[bold]Profile for statements production ran[/bold]: {len(plan['tables'])} table(s) profile.json does not describe "
                  f"({', '.join(plan['tables'])}), for {len(plan['rank']['candidates'])} statement(s). "
                  f"Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f} ({est['basis']})" + _limit_text(max_budget))
    prompt_path = out_dir / "profile_observed_prompt.md"
    prompt_path.write_text(profile_mod.build_prompt(plan["rank"], facts, db_sizes))
    command = f"codecop profile {path} --observed" + (f" --out {out}" if out else "")
    if dry_run:
        console.print(f"Prompt: [bold]{prompt_path}[/bold]. To run it: [bold]{command}[/bold]")
        return
    try:
        with _paid_step(root, out_dir, None, max_budget):
            if _over_budget(est["cost_low_usd"], est["cost_high_usd"], yes) == "none":
                console.print("Nothing asked: a free look.")
                return
            runner = _runner(agent, "profile")
            err.print(f"[dim]  {runner.billing_note()}[/dim]")
            if hasattr(runner, "tell"):
                runner.tell("profile", len(plan["tables"]))
            got = profile_mod.propose(plan["rank"], root, runner, model=model, facts=facts, db_sizes=db_sizes)
    except AgentError as e:
        err.print(f"[red]Profile failed:[/red] {e}")
        raise typer.Exit(1)
    merged = profile_mod.merge_observed(prof, got, plan["tables"])
    target.write_text(json.dumps(merged, indent=1, ensure_ascii=False))
    a = got["agent"]
    console.print(f"{len(got['tables'])} table(s) added to profile.json; the others are as they were. Agent: {a['model']}, {_cost(a)}. "
                  f"Profile: [bold]{target}[/bold]  `codecop bench` uses it.")


@app.command()
def profile(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding rank.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent", help="The coding agent to run (default: claude)."),
    model: Optional[str] = typer.Option(None, "--model"),
    max_budget: Optional[float] = typer.Option(None, "--max-budget-usd"),
    show: bool = typer.Option(False, "--show", help="Print the existing profile.json and stop."),
    db_sizes: bool = typer.Option(True, "--db-sizes/--no-db-sizes", help="Use the real catalog's column sizes when the out dir has them. "
                                  "--no-db-sizes keeps the agent's own size estimates (to compare them with the real ones)."),
    refresh_facts: bool = typer.Option(False, "--refresh-facts", help="No agent, no cost: apply what a newer `codecop db pull` knows to the "
                                       "existing profile.json (the real column sizes, and sizes by the age of the row from the real partitions) and stop."),
    observed: bool = typer.Option(False, "--observed", help="Paid: have the agent describe the tables of the statements production ran "
                                  "(observed.json, `codecop observe`) that profile.json does not describe yet; they are benchmarked on a "
                                  "catalog-only description until then. The tables already in profile.json are kept as they are. "
                                  "The estimate is shown and confirmed first; --dry-run writes the prompt and stops."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Write the prompt, print the plan and the estimate and stop. No agent, no cost."),
    yes: bool = typer.Option(False, "--yes", "-y", help="With --observed: never ask, also when the estimate is above the budget."),
    fresh: bool = typer.Option(False, "--fresh", help="Describe every table again, also those described before on the same definition."),
) -> None:
    """Have your coding agent propose table sizes and column distributions for the sandbox data.

    Settings under the profile table of codecop.toml: width_bands (bands a column's size may have by the age of the row,
    default 12), width_band_tolerance (neighbouring partitions within this factor share a band, default 1.25)."""
    from . import profile as profile_mod
    from .agent import AgentError, get_runner

    root, out_dir = _stage_dir(path, out)
    target = out_dir / "profile.json"
    if show:
        _print_profile(_load_stage(out_dir, "profile", "profile"))
        return
    if refresh_facts is True:
        from datetime import datetime, timezone
        prof = _load_stage(out_dir, "profile", "profile")
        facts = _facts(out_dir, prof.get("engine"))
        if not facts:
            err.print(f"[red]No pulled database files for {out_dir}.[/red] Run `codecop db pull` first.")
            raise typer.Exit(2)
        table = Table(title="Column sizes by the age of the row, from the real partitions", title_justify="left")
        for col in ("table", "column", "applied", "bands (periods back: mean bytes)", "measured on"):
            table.add_column(col, overflow="fold")
        applied = sized = added = 0
        for t in prof["tables"]:
            # the real mean of every column the catalog reports, and the wide columns the profile did not describe: a
            # profile made from an older pull (or before sizes were applied) otherwise keeps rows far narrower than real
            for rec in profile_mod.apply_real_sizes(t, prof["engine"], facts, text_only=True):
                sized += not rec["added"]
                added += bool(rec["added"])
            for rec in profile_mod.apply_age_widths(t, prof["engine"], facts, load_config(root).get("profile", {})):
                c = next(c for c in t["columns"] if c["name"] == rec["column"])
                w = c.get("width_by_age") or {}
                applied += bool(rec["applied"])
                table.add_row(t["name"], rec["column"], "yes" if rec["applied"] else f"no: {rec.get('reason', '')}",
                              "; ".join(f"{'older' if b['up_to'] is None else 'up to ' + str(b['up_to']) + ' ' + w['unit'] + '(s)'}: "
                                        f"{_human(b['mean_bytes'])}" for b in w.get("bands") or []),
                              f"{w['rows_reported'] / w['rows']:.0%} of the rows" if w.get("rows") else "")
        prof["facts_refreshed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        target.write_text(json.dumps(prof, indent=1, ensure_ascii=False))
        if applied:
            console.print(table)
        if sized or added:
            console.print(f"{sized} text column(s) now have the real catalog's mean size; {added} wide column(s) the profile did not describe "
                          "were added at their real size (they are part of the row's width).")
        console.print(f"{applied} column(s) now follow the real width of their partitions; nothing else in the profile was changed. "
                      f"Profile: [bold]{target}[/bold]")
        return
    if observed is True:
        return _profile_observed(root, out_dir, path, out, agent, model, max_budget, db_sizes, dry_run is True, yes is True)
    rank_data = _load_stage(out_dir, "rank", "rank")
    if not rank_data["candidates"]:
        err.print("[yellow]rank.json has no candidates: nothing to profile.[/yellow]")
        raise typer.Exit(0)
    rank_data = _profile_rank(root, out_dir, rank_data)
    limit = max_budget if isinstance(max_budget, (int, float)) and not isinstance(max_budget, bool) else None
    if dry_run is True:
        # the plan, the estimate and the prompt the agent would be given; no agent is started
        earlier = json.loads(target.read_text()) if target.exists() else None
        est = profile_mod.estimate(rank_data, earlier)
        prompt_path = out_dir / "profile_prompt.md"
        expect, notes = _learn_expect(root, out_dir, rank_data["engine"])
        prompt_path.write_text(profile_mod.build_prompt(rank_data, _facts(out_dir, rank_data["engine"]), db_sizes is not False, expect, notes))
        console.print(f"[bold]Profile plan[/bold]: {len(est['tables'])} table(s) to describe ({', '.join(est['tables'])}) for "
                      f"{est['candidates']} candidate(s). Est. cost at API rates ${est['cost_low_usd']:.2f} to ${est['cost_high_usd']:.2f} "
                      f"({est['basis']})" + (f"; limit ${limit:.2f}." if limit else "; no spend limit set (--max-budget-usd)."))
        console.print(f"Prompt: [bold]{prompt_path}[/bold]. Nothing was spent.")
        return
    # A table described before, on the same definition, is not asked again (`definition_fp`); only the others are.
    earlier = json.loads(target.read_text()) if target.exists() and fresh is not True else None
    need, reused = _profile_need(rank_data, earlier)
    expect, notes = _learn_expect(root, out_dir, rank_data["engine"])
    if earlier and not need:
        prof = _profile_stamp(earlier, rank_data)
        for t in prof.get("tables") or []:
            profile_mod.apply_expect(t, expect)
        target.write_text(json.dumps(prof, indent=1, ensure_ascii=False))
        console.print(f"Every table the candidates read ({len(rank_data['table_definitions'])}) was described before: nothing asked, nothing paid. "
                      f"Profile: [bold]{target}[/bold]")
        _event("profile", "progress", "agent_finished", "Table sizes answered before", {"tables": len(prof["tables"]), "cost_usd": 0.0,
                                                                                          "answered_before": reused})
        return
    sub = rank_data if not earlier else {**rank_data, "table_definitions": [d for d in rank_data["table_definitions"] if d["name"] in need],
                                         "candidates": [c for c in rank_data["candidates"] if set(c.get("tables") or []) & need] or rank_data["candidates"]}
    try:
        with _paid_step(root, out_dir, None, limit):
            runner = _runner(agent, "profile")
            err.print(f"[dim]  {runner.billing_note()}[/dim]")
            for attempt in (0, 1):
                cap = limit
                fit = _profile_fewer(sub, RUN, held=True) if attempt == 0 and RUN is not None and hasattr(runner, "run_") and not limit else None
                if fit is not None:     # from the start: the most-read tables the money pays for, not all or nothing
                    console.print(f"  table sizes: asking for the {len(fit['table_definitions'])} most-read of "
                                  f"{len(sub['table_definitions'])} tables (what the budget left pays for)", markup=False, highlight=False)
                    need, sub = {d["name"] for d in fit["table_definitions"]}, fit
                if RUN is not None and hasattr(runner, "run_") and not limit:
                    # sized from the table count (the estimate's high end, at least one call): started whole or not at
                    # all, never cut and failed
                    cap = _profile_cap(RUN, len(sub["table_definitions"]))
                    runner.tell("profile", len(sub["table_definitions"]), whole=True)
                elif hasattr(runner, "tell"):
                    runner.tell("profile", len(sub["table_definitions"]))
                _event("profile", "progress", "agent_started", "Agent proposing table sizes",
                       {"tables": len(sub["table_definitions"]), "candidates": len(sub["candidates"]), "answered_before": reused})
                try:
                    got = profile_mod.propose(sub, root, runner, model=model, max_budget_usd=cap,
                                              facts=_facts(out_dir, rank_data["engine"]), db_sizes=db_sizes, expect=expect, notes=notes)
                    break
                except AgentError as e:
                    fewer = _profile_fewer(sub, RUN) if attempt == 0 and str(e).startswith("not started") else None
                    if fewer is None:
                        raise
                    # what is free pays for fewer tables: the most-read ones now, the rest asked by the next scan or top-up
                    console.print(f"  table sizes: {e}; asking for the {len(fewer['table_definitions'])} most-read of "
                                  f"{len(sub['table_definitions'])} tables", markup=False, highlight=False)
                    need = {d["name"] for d in fewer["table_definitions"]}
                    sub = fewer
    except AgentError as e:
        if str(e).startswith("not started"):
            console.print(f"  table sizes: skipped, {e}; the bench uses default sizes", markup=False, highlight=False)
            STAGE_SKIPPED["profile"] = f"{e} (the bench uses default sizes)"
            return
        err.print(f"[red]Profile failed:[/red] {e}")
        raise typer.Exit(1)
    prof = _profile_stamp(_profile_merge(earlier, got, need) if earlier else got, rank_data)
    target.write_text(json.dumps(prof, indent=1, ensure_ascii=False))
    _print_profile(prof)
    a = got["agent"]
    _event("profile", "progress", "agent_finished", f"{len(prof['tables'])} tables profiled",
           {"tables": len(prof["tables"]), "turns": a["turns"], "cost_usd": round(a["cost_usd"], 4), "duration_s": round(a["duration_s"], 1),
            "answered_before": reused})
    console.print(f"Agent: {a['model']}, {a['turns']} turns, {a['duration_s']:.0f}s, {_cost(a)}"
                  + (f"; {reused} table(s) described before, not asked again" if reused else ""))
    real_rows = sum(1 for t in prof["tables"] if t.get("rows_evidence") == "real catalog")
    if real_rows:
        console.print(f"Row counts: {real_rows} of {len(prof['tables'])} tables from the real database catalog; column distributions are inferred.")
    console.print(f"Profile: [bold]{target}[/bold]  Review it, edit any number, then run `codecop bench`.")


@app.command()
def bench(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding rank.json and profile.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    max_rows: int = typer.Option(2_000_000, "--max-rows", help="Largest table size to generate in the sandbox."),
    scales: str = typer.Option("0.1,1", "--scales", help="Fractions of --max-rows to benchmark at, comma separated."),
    runs: int = typer.Option(3, "--runs", help="Timed runs per query, after one warm-up."),
    realism: str = typer.Option("sizes,content,physical,fit", "--realism", help="What makes the generated data realistic, comma separated: "
                                "sizes (column sizes from the profile), content (varying lengths, text that compresses like real payloads), "
                                "physical (duplicate row versions, parts kept as loaded), fit (correct the data towards the real workload's "
                                "per-run read profile). `none` for the plain generator."),
    fit_rounds: int = typer.Option(1, "--fit-rounds", help="With a real workload: how many times the data may be corrected and reloaded. "
                                   "One correction does most of what several do; each costs about one more load."),
    engine_version: Optional[str] = typer.Option(None, "--engine-version", help="Server version to benchmark on. Default: the one "
                                                 "rank.json records for the repository. A version older than the sandbox supports "
                                                 "runs on the nearest supported one, and the output says so."),
    fail_empty: bool = typer.Option(True, "--fail-when-nothing-ran/--no-fail-when-nothing-ran", hidden=True),
    observed: bool = typer.Option(True, "--observed/--no-observed", help="With a pulled query log: also benchmark the statements "
                                  "production ran for SQL the code assembles at run time (observed.json, `codecop observe`), on data "
                                  "profiled from the catalog. Works without rank.json: then only those are benchmarked, no agent needed."),
    with_scenarios: bool = typer.Option(True, "--scenarios/--no-scenarios", help="Also benchmark the variants scenario rules write "
                                        "(scenarios.json, `codecop scenarios`), on the statements they are bound to."),
    scenarios_only: bool = typer.Option(False, "--scenarios-only", help="Benchmark only the statements that carry a scenario variant, "
                                        "with only those variants."),
    only: Optional[str] = typer.Option(None, "--only", help="Benchmark only these findings (comma separated: Q-001,SB-003) and the tables they read."),
    groups: bool = typer.Option(True, "--groups/--no-groups", help="Also benchmark scan groups (groups.json, `codecop groups`): statements "
                                "that run together and read the same rows, run as a unit against one combined statement, member by member."),
    joins: bool = typer.Option(True, "--joins/--no-joins", help="Also benchmark the variants CodeCop writes itself for join statements "
                               "(joins.json: a bound copied through the join key, an unused LEFT JOIN on a unique key dropped, the "
                               "sides of a join swapped when the bigger one builds the hash table). Settings under [joins] in codecop.toml."),
    loops: bool = typer.Option(True, "--loops/--no-loops", help="Also benchmark loop patterns (patterns.json: a query per row of another "
                               "query, a query per item): the member run once per item against one batched statement, every item's "
                               "rows compared (loops.json). Settings under [loops] in codecop.toml."),
    advisor: bool = typer.Option(True, "--advisor/--no-advisor", help="Also prove the access-path advisor's suggestions for the run's "
                                 "engine (advisor.json, `codecop advise`): on ClickHouse each skip index, projection, re-key or FINAL "
                                 "rewrite, on PostgreSQL each index, built once on the sandbox table and every statement of the table "
                                 "measured with it, with its insert side. Settings under [advisor] in codecop.toml."),
    advisor_only: bool = typer.Option(False, "--advisor-only", help="Benchmark only the statements of the tables the advisor has "
                                      "suggestions for, with no other variants, and prove the suggestions."),
    advisor_tables: Optional[str] = typer.Option(None, "--advisor-tables", help="With the advisor: only these tables (comma separated)."),
    engine: Optional[str] = typer.Option(None, "--engine", help="With no rank.json: benchmark the loop members of this engine whose "
                                         "SQL is fixed text in the code, on the repository's own schema with data from the columns "
                                         "alone (no agent; loopschema.py). Default: the engine with the most such members."),
    loop_sites: Optional[str] = typer.Option(None, "--loop-sites", hidden=True, help="A follow-up proof: only these loop member call "
                                             "sites (comma separated) and the statements they need; bench.json and loops.json keep "
                                             "everything else as the last bench measured it."),
    group_ids: Optional[str] = typer.Option(None, "--group-ids", hidden=True, help="A follow-up proof: only these scan groups."),
    retry_failed: bool = typer.Option(False, "--retry-failed", hidden=True, help="Set by a scan that resumes: bench.json is kept, "
                                      "only the candidates whose baseline could not be measured (a table not built, a server error) "
                                      "are measured again and joined into it; the advisor, loops and groups keep what they had."),
    writes: bool = typer.Option(True, "--writes/--no-writes", help="Also benchmark every INSERT, UPDATE, DELETE and upsert whose text is "
                                "known (writes.py): each inside a transaction that is rolled back (ClickHouse: on a copy), values "
                                "from the sandbox's rows, an index proposed for a predicate no index serves, the final table state "
                                "compared. Settings under [writes] in codecop.toml."),
    writes_only: bool = typer.Option(False, "--writes-only", help="Benchmark only the write statements and merge their records into the "
                                     "existing bench.json (the other findings stay as the last bench measured them)."),
) -> None:
    """Build the sandbox, generate data from the profile and benchmark every candidate and variant.

    Exits 3 when the sandbox ran and not one baseline could be measured (bench.json is still written: it says why).
    Settings under the bench table of codecop.toml: max_relation_parents (parent keys one relation chooses among, default 5000000),
    min_kept_share (a table that keeps a smaller share of its generated rows than this is not built, default 0.05),
    max_parts_per_partition (the most parts one sandbox partition is given when the real layout has more, default 12),
    part_size_ratio (parts cut by time: each newer part of a partition covers this many times the time of the one before,
    default 0.5), insert_block_bytes (uncompressed bytes one generating INSERT block of wide rows may hold, default 64000000),
    copy_block_bytes (the same for a copy of rows into one partition, default 64000000), load_memory_share (of the
    server's memory limit, what partitions cut side by side may hold; their number is measured on the first, default 0.6),
    load_workers (partitions cut side by side, default 4), min_scale_growth (a scale whose tables can not grow by this
    factor over the previous one is skipped and said, default 2), group_loads (tables no candidate reads together are
    loaded and measured group by group, each group's tables dropped before the next; groups are joined while the peak
    memory measured per planned byte says they fit, default true), group_memory_share (of the server's memory limit,
    what one group may need, default load_memory_share), statement_timeout_s (the longest a measured statement may run
    before the server cancels it, default 180; a baseline that hits it at the largest scale is judged at the largest
    scale where it finished, and the timeout is reported with the rows it happened at), max_candidate_s (one candidate's
    variants stop after this long and the rest are recorded as not run, with the setting named, default 1800; 0: no cap),
    skip_scales_that_add_nothing (a load group whose tables the largest scale loads at the same rows, or at the real
    catalog's row count, is measured there only, default true), keep_sandbox_between_passes (`codecop scan`: one sandbox
    for its benches, a table loaded once with the same definition, profile and rows, default true), keep_released_tables
    (with that kept sandbox, a group's tables stay on disk after the group until a load needs the disk, so a follow-up
    proof reads them as loaded, default true), follow_up_scales (`codecop scan`'s follow-up proof of loop and group answers
    runs at these scales; their verdicts are taken at the largest, default "1"), fill_unread_columns (ClickHouse: wide
    text columns no statement, variant, index, key or relation of the run names hold filler exactly as long as the text,
    so rows, granules and bytes read are the same and the load is cheaper; insert sides use a sample with full content,
    default true), fill_unread_min_bytes (only columns at least this wide on average, default 256), ranged_load
    (ClickHouse, parts cut by time: "copy" generates the rows into a table sorted by time and copies each range out,
    "direct" generates each range from its row numbers, ranges side by side, default "direct"), sandbox_cpus and
    sandbox_memory (caps of the sandbox container, e.g. 4 and "16g"; or CODECOP_SANDBOX_CPUS / CODECOP_SANDBOX_MEMORY;
    default none), clickhouse_memory_share (ClickHouse: the container's memory cap as a share of the host's memory when
    sandbox_memory gives none, default 0.75, 0 for none), clickhouse_server_memory_ratio (the server's own limit, of that
    cap, default 0.8), clickhouse_cache_share (each server cache, of that cap, default 0.05). Under resources:
    resource_max_statements (a group's or a loop's side of more statements: its CPU runs are not taken, default 500).
    The insert side of an index is measured once per distinct index on a loaded table, one session per round.
    Settings under the definitions table: add_schema_indexes (build the sandbox tables with the secondary indexes of
    the repository's own schema that the agent's definitions left out, default true), schema_unique_as_plain (such a
    unique index is built as a plain one, default false: kept unique, the load drops rows that repeat its columns).
    Settings under the members table (PostgreSQL): build (make scan-group and loop members no candidate stands for
    runnable by rule, from their own fixed SQL or the statement production ran, on the pulled catalog's tables, default
    true), max_candidates (default 300)."""
    from . import bench as bench_mod
    from . import engines as engines_mod
    from .engines.clickhouse import SandboxError

    root, out_dir = _stage_dir(path, out)
    retry = retry_failed is True and (out_dir / "bench.json").exists() and not _is_partial(out_dir / "bench.json")
    observed = observed is not False        # called from `codecop scan` without the option: on
    with_scenarios = with_scenarios is not False or scenarios_only is True
    joins = joins is not False
    has_rank = (out_dir / "rank.json").exists()
    rank_first = json.loads((out_dir / "rank.json").read_text()) if has_rank else None
    if has_rank and not (rank_first or {}).get("candidates") and not (out_dir / "profile.json").exists():
        # the agent rejected every statement: no profile was asked for, so the bench goes on
        # as with no rank.json (loop members on the repository's schema, production statements), not "run codecop profile"
        if not isinstance(engine, str) or not engine:
            engine = (rank_first or {}).get("engine") or None      # its loop members on the schema: this engine's only
        has_rank, rank_first = False, None
    obs_first = _observed_stage(root, out_dir, rank_first) if observed else None
    scen_first = _scenarios_stage(root, out_dir, rank_first, obs_first) if with_scenarios else None
    other = (obs_first or {}).get("candidates") or (scen_first or {}).get("runnable")
    # the baseline pass (baseline.py): every valid SELECT of the engine, no agent; not in a follow-up or a narrowed proof
    narrowed = isinstance(loop_sites, str) or isinstance(group_ids, str) or advisor_only is True or scenarios_only is True \
        or (isinstance(only, str) and bool(only.strip()))
    # a proof at the larger scale of baseline statements the first look showed something on (provelarge.py): their
    # candidates are made as the pass made them, nothing else of the pass is redone (no plan gate, baseline.json kept)
    only_ids = {x.strip() for x in only.split(",") if x.strip()} if isinstance(only, str) else set()
    base_proof = narrowed and advisor_only is not True and scenarios_only is not True and any(x.startswith("B-") for x in only_ids)
    base_engine = None if narrowed and not base_proof else _baseline_engine(root, out_dir, rank_first, engine if isinstance(engine, str) else None)
    global ADVISOR_CAP
    from . import baseline as _bl
    ADVISOR_CAP = int(_bl.settings_of(load_config(root).get("baseline"))["advisor_indexes_per_table"]) or None if base_engine else None
    if base_engine and not has_rank and not other:
        base_rank, base_prof, _ = _with_baseline(root, out_dir, None, None, base_engine, save=False)
        other = bool((base_rank or {}).get("candidates"))
    joins_only = not has_rank and not other and joins and bool((_joins_stage(root, out_dir, None) or {}).get("candidates"))
    schema_loops = _loops_on_schema(root, out_dir, engine if isinstance(engine, str) else None) \
        if not has_rank and not other and loops is not False else None
    if schema_loops:
        rank_data, prof = schema_loops          # no agent was run: loop members on the repository's own schema
        joins = False
    elif not has_rank and not other and not joins_only and fail_empty is False:
        # a scan with nothing to plan (no agent, the baseline pass found no SELECT to measure, nothing production ran):
        # nothing to benchmark is not a failure there; the report, coverage and upload go on with what exists
        rank_data, prof = None, None
    elif (has_rank or not other) and not joins_only:
        rank_data = _load_stage(out_dir, "rank", "rank")
        # no profile and no rank candidates (the agent was asked only about loops, none of them on this engine's tables):
        # nothing of this engine needs a profile, so the proof goes on without one instead of stopping the engine
        no_need = not (out_dir / "profile.json").exists() and not (rank_data or {}).get("candidates")
        if not no_need and not (out_dir / "profile.json").exists() and not other and fail_empty is False:
            # from a scan whose plan dropped the table-size step: an optional step never stops the scan; each table
            # is built from its definition (bench.py's schema-only profile), as for a table no agent was asked about
            err.print("[dim]  no profile.json (the table-size step was not in the plan): tables are built from their "
                      "definitions only[/dim]")
            prof = {"engine": (rank_data or {}).get("engine"), "tables": []}
        else:
            prof = None if no_need else (_load_stage(out_dir, "profile", "profile")
                                         if (out_dir / "profile.json").exists() or not other else None)
    else:
        rank_data, prof = None, None            # no agent was run: only the statements production ran are benchmarked
    observed_production: dict = {}
    if observed:
        rank_data, prof, observed_production, _ = _with_observed(root, out_dir, rank_data, prof,
                                                                 (rank_data or {}).get("engine") or base_engine or "clickhouse")
    if base_engine:
        rank_data, prof, base_doc = _with_baseline(root, out_dir, rank_data, prof, base_engine, save=not narrowed)
        if base_doc:
            from . import baseline as baseline_mod
            bs = baseline_mod.summary(base_doc)
            err.print(f"[dim]  baseline pass: {bs['states'].get('candidate', 0)} of {bs['statements']} distinct SELECT statements "
                      f"({bs['sites']} call sites) to plan and measure; not measured: "
                      + (", ".join(f"{k} {v}" for k, v in bs["reasons"].items()) or "none") + "[/dim]")
    if with_scenarios and scen_first:
        rank_data, prof, more = _with_scenarios(out_dir, rank_data, prof, (rank_data or {}).get("engine") or "clickhouse", scen_first, only=scenarios_only is True)
        observed_production.update(more)
        if scenarios_only is True:
            err.print(f"[dim]  --scenarios-only: {len(rank_data['candidates'])} statements with scenario variants[/dim]")
    if joins and scenarios_only is not True and advisor_only is not True:
        # join statements with a variant CodeCop can write from the statement and the keys (joins.py): benchmarked like any other
        rank_data, prof, _ = _with_joins(root, out_dir, rank_data, prof, (rank_data or {}).get("engine"))
    # the access-path advisor of the run's engine (advisor.json; the other engine's document is kept as it is)
    adv_doc, adv_engine = None, (rank_data or {}).get("engine") or "clickhouse"
    if (advisor is not False or advisor_only is True) and adv_engine in ("clickhouse", "postgres", "sqlite", "mongodb") and not retry:
        from . import advisors
        keep_t = {x.strip() for x in advisor_tables.split(",") if x.strip()} if isinstance(advisor_tables, str) else None
        adv_stage = _advisor_stage(root, out_dir, rank_first, obs_first, scen_first, engines=[adv_engine], only_tables=keep_t or None,
                                   pg_rank=rank_data)
        adv_doc = advisors.doc_of(adv_stage, adv_engine)
        if adv_doc and adv_engine == "clickhouse":
            rank_data, prof, more = _with_advisor(out_dir, rank_data, prof, adv_doc)
            observed_production.update(more)
        if adv_doc and advisor_only is True and rank_data:
            planned = {s["table"] for s in adv_doc["table_suggestions"]}
            if adv_engine == "clickhouse":
                wanted = {st["finding"] for p in adv_doc["tables"] if p["table"] in planned for st in p["statements"] if st.get("finding")}
                keep_c = [c for c in rank_data["candidates"] if c["finding"] in wanted]
            else:
                short_planned = {t.split(".")[-1].lower() for t in planned}
                keep_c = [c for c in rank_data["candidates"] if {t.split(".")[-1].lower() for t in c.get("tables") or []} & short_planned]
            rank_data = {**rank_data, "candidates": [{**c, "variants": []} for c in keep_c]}
            used = {t.split(".")[-1].lower() for c in rank_data["candidates"] for t in c.get("tables") or []}
            if adv_engine == "postgres":
                used |= {t.split(".")[-1].lower() for t in planned}
            rank_data["table_definitions"] = [d for d in rank_data.get("table_definitions") or [] if d["name"].split(".")[-1].lower() in used]
            err.print(f"[dim]  --advisor-only: {len(rank_data['candidates'])} statements on {len(planned)} tables, "
                      f"{len(adv_doc['table_suggestions'])} suggestions[/dim]")
    if rank_data and (groups is not False or loops is not False) and scenarios_only is not True and advisor_only is not True:
        # scan-group and loop members no candidate stands for, made runnable by rule from the pulled catalog (members.py)
        rank_data, prof, more = _with_members(root, out_dir, rank_data, prof)
        observed_production.update(more)
    if rank_data and loops is not False and not schema_loops and scenarios_only is not True and advisor_only is not True:
        rank_data, prof = _loops_with_schema(root, out_dir, rank_data, prof)
    writes_only = writes_only is True
    if (writes is not False or writes_only) and scenarios_only is not True and advisor_only is not True \
            and (not isinstance(group_ids, str) or any(x.startswith("W-") for x in only_ids)):
        # a follow-up proof of loop members too: a write loop's member is runnable only as a write candidate (the paid
        # step's per-item write among them); _follow_up_rank keeps just the chosen members' candidates
        rank_data, prof = _with_writes(root, out_dir, rank_data, prof, engine if isinstance(engine, str) else None)
    previous_for_writes = None
    if writes_only and rank_data:
        from . import writes as writes_mod
        previous_for_writes = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else {}
        keep_w = [c for c in rank_data["candidates"] if writes_mod.is_write_candidate(c)]
        used_w = {writes_mod.bare(t) for c in keep_w for t in c.get("tables") or []}
        rank_data = {**rank_data, "candidates": keep_w,
                     "table_definitions": [d for d in rank_data.get("table_definitions") or [] if writes_mod.bare(d["name"]) in used_w]}
        groups, loops, joins, advisor, adv_doc = False, False, False, False, None
        err.print(f"[dim]  --writes-only: {len(keep_w)} write statements on {len(rank_data['table_definitions'])} tables[/dim]")
    if rank_data is None or (fail_empty is False and not has_rank and not narrowed
                             and not rank_data.get("candidates") and not rank_data.get("table_definitions")):
        # from a scan (no agent, or the agent kept nothing): nothing ranked, the baseline pass found no SELECT, no write,
        # nothing production ran. Not a failure: no sandbox is started and the report, coverage and upload go on
        if fail_empty is False:
            console.print(f"Nothing to benchmark in {out_dir}: no statement to plan or measure.", markup=False, highlight=False)
            return
        err.print(f"[red]Nothing to benchmark in {out_dir}.[/red] Run `codecop rank` first.")
        raise typer.Exit(2)
    adv_record = None
    sel_loops = {x.strip() for x in loop_sites.split(",") if x.strip()} if isinstance(loop_sites, str) else None
    sel_groups = {x.strip() for x in group_ids.split(",") if x.strip()} if isinstance(group_ids, str) else None
    follow_up = sel_loops is not None or sel_groups is not None
    previous_bench = None
    if follow_up and rank_data:
        # a follow-up proof of the loop and group answers of this run: only the statements those loops and groups need, without
        # their own variants (measured already), nothing of the advisor or the joins; the rest of bench.json stays as it was
        previous_bench = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else None
        again = {x.strip() for x in only.split(",") if x.strip()} if isinstance(only, str) else set()
        rank_data, wanted_tables = _follow_up_rank(root, out_dir, rank_data, sel_loops or set(), sel_groups or set(), again)
        adv_doc, joins = None, False
        err.print(f"[dim]  follow-up proof: {len(again)} statement(s) to prove (answered in this run, or shown something by the first "
                  f"look), {len(sel_loops or ())} loop member(s), "
                  f"{len(sel_groups or ())} scan group(s); {len(rank_data['candidates'])} statements on "
                  f"{len(rank_data['table_definitions'])} tables[/dim]")
        if not rank_data["candidates"] and not rank_data["table_definitions"]:
            # no statement to run: no member chosen has a runnable batched statement (or the tables it reads): no sandbox
            # is started, bench.json and loops.json keep what the bench before measured
            console.print("Follow-up proof: nothing to measure (no chosen loop member or group has a statement the sandbox can run).")
            if sel_loops and loops is not False and (out_dir / "inventory.json").exists():
                # the chosen members' reasons (why none can run) are still recorded in loops.json
                pats_now, plans_now, _ = _loops_for_bench(root, out_dir, rank_data, prof, runs, only=sel_loops)
                if pats_now is not None and plans_now:
                    _loops_after_bench(root, out_dir, pats_now, plans_now, None, None, only_sites=sel_loops)
            return
    if isinstance(only, str) and only.strip() and rank_data and not follow_up:
        keep = {x.strip() for x in only.split(",") if x.strip()}
        rank_data = {**rank_data, "candidates": [c for c in rank_data["candidates"] if c["finding"] in keep]}
        used = {t.split(".")[-1].lower() for c in rank_data["candidates"] for t in c.get("tables") or []}
        rank_data["table_definitions"] = [d for d in rank_data.get("table_definitions") or [] if d["name"].split(".")[-1].lower() in used]
        err.print(f"[dim]  --only: {len(rank_data['candidates'])} candidates, {len(rank_data['table_definitions'])} tables[/dim]")
    # A bench that did not finish (bench.json still `partial`, written after every load group): the candidates it measured
    # at the largest scale are kept as they are, only the rest are measured now, and the two are joined into one bench.json
    resumed_from = None
    if rank_data and not follow_up and not (isinstance(only, str) and only.strip()) and advisor_only is not True:
        resumed_from = _partial_bench(out_dir, rank_data, scales, adv_doc, retry=retry)
        if resumed_from is not None:
            rank_data = resumed_from["rank"]
            if not rank_data["candidates"] and retry:
                console.print("Bench: nothing to measure again (every baseline was measured). Kept: "
                              f"[bold]{out_dir / 'bench.json'}[/bold]")
                return
            if not rank_data["candidates"]:
                _finish_partial_bench(out_dir, resumed_from, load_config(root).get("blockers"))
                console.print(f"Bench: every candidate was measured by the run that did not finish; kept. [bold]{out_dir / 'bench.json'}[/bold]")
                return
    # Before anything is built: one definition per table, every column a candidate reads in it (from the repository's
    # schema when the agent's copy left it out), the schema's indexes, and the candidates that still read a column no
    # definition has held back with that column named (definitions.py)
    from . import definitions as defs_mod
    inv_for_defs = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
    rank_data, completed = defs_mod.complete(rank_data, inv_for_defs, load_config(root).get("definitions"))
    for rec in completed.get("split") or []:
        err.print(f"[dim]  definitions: {rec}[/dim]")
    if completed.get("columns_added"):
        err.print(f"[dim]  definitions: {len(completed['columns_added'])} column(s) a candidate reads added from the repository's schema: "
                  + ", ".join(f"{c['table']}.{c['column']} {c['type']}" for c in completed["columns_added"][:12]) + "[/dim]")
    if completed.get("indexes_added"):
        err.print(f"[dim]  definitions: {len(completed['indexes_added'])} index(es) of the repository's schema added to the sandbox tables[/dim]")
    for h in completed.get("held_back") or []:
        err.print(f"[yellow]  {h['finding']}: not benchmarked: {h['detail']}[/yellow]")
    try:
        option = engine_version if isinstance(engine_version, str) and engine_version else None
        requested = option or rank_data.get("engine_version_requested") or rank_data.get("engine_version") or ""
        source = "--engine-version" if option else rank_data.get("engine_version_source") or ("rank.json" if requested else "")
        sandbox = engines_mod.sandbox_plan(rank_data["engine"], requested, source, log=lambda msg: err.print(f"[dim]  {msg}[/dim]"))
        if engines_mod.get(rank_data["engine"]).in_process:
            engines_mod.get(rank_data["engine"]).work_dir = str(out_dir)      # its database file is made, and removed, here
        if not sandbox["image_ok"]:
            err.print(f"[red]No sandbox image:[/red] {sandbox['image'] or rank_data['engine']} is not available ({sandbox['image_state']}). "
                      f"Supported: {engines_mod.get(rank_data['engine']).supported_text()}.")
            stages_mod.say(f"sandbox did not start: no sandbox image ({sandbox['image_state']})")
            raise typer.Exit(1)
        _say_sandbox(sandbox)
        wanted = tuple(x.strip() for x in realism.split(",") if x.strip() and x.strip() != "none")
        unknown = [x for x in wanted if x not in bench_mod.REALISM]
        if unknown:
            err.print(f"[red]--realism: unknown {', '.join(unknown)}.[/red] Choose from {', '.join(bench_mod.REALISM)} or none.")
            raise typer.Exit(2)
        facts = _facts(out_dir, rank_data["engine"])
        production = facts.production(rank_data["engine"], [c for c in rank_data["candidates"] if c.get("sql_from") != "query_log"
                                                             and not isinstance(c.get("write"), dict)]) if facts else {}
        production.update(observed_production)      # an observed statement's target is its own shape's runs, not its call site's
        real_tables = {d["name"]: facts.table_shape(rank_data["engine"], d["name"]) for d in rank_data["table_definitions"]} if facts else {}
        if production:
            err.print(f"[dim]  {len(production)} of {len(rank_data['candidates'])} baselines are known in production: each is compared after loading.[/dim]")
        groups_doc, group_plans, hook = None, [], None
        if groups is not False and advisor_only is not True and (not follow_up or sel_groups) and not retry:
            groups_doc, group_plans, prof, hook = _groups_for_bench(root, out_dir, rank_data, prof, runs, only=sel_groups)
        loops_pats, loop_plans, loop_hook = None, [], None
        if loops is not False and (out_dir / "inventory.json").exists() and (not follow_up or sel_loops) and not retry:
            loops_pats, loop_plans, loop_hook = _loops_for_bench(root, out_dir, rank_data, prof, runs, only=sel_loops)
            if loop_hook is not None:
                group_hook = hook

                def hook(sb, tables, profile, fraction, findings=None, _g=group_hook, _l=loop_hook):
                    out = _g(sb, tables, profile, fraction, findings=findings) if _g is not None else None
                    _l(sb, tables, profile, fraction, findings=findings)
                    return out
        # the same read on every turn of a loop: run again against once (loophoist.py)
        from . import loophoist
        hoist_plans = loophoist.prepare(loops_pats, rank_data) if loops_pats and not follow_up and not retry else []
        hoist_hook = loophoist.Hook(hoist_plans, load_config(root).get("hoist"), lambda msg: err.print(f"[dim]  {msg}[/dim]")) \
            if any(not p.get("skip") for p in hoist_plans) else None
        if hoist_hook is not None:
            def hook(sb, tables, profile, fraction, findings=None, _p=hook, _h=hoist_hook):
                out = _p(sb, tables, profile, fraction, findings=findings) if _p is not None else None
                _h(sb, tables, profile, fraction, findings=findings)
                return out
        # reads whose result the code only tests for being there: their EXISTS / LIMIT form (yesno.py)
        yes_plans, yes_hook = _yesno_for_bench(root, out_dir, rank_data) if not follow_up and not retry else ([], None)
        if yes_hook is not None:
            def hook(sb, tables, profile, fraction, findings=None, _p=hook, _y=yes_hook):
                out = _p(sb, tables, profile, fraction, findings=findings) if _p is not None else None
                _y(sb, tables, profile, fraction, findings=findings)
                return out
        # statement shapes: counts, substring search, keyset paging, bulk writes (shapes/)
        shape_plans, shape_hook = _shapes_for_bench(root, out_dir, rank_data) if not follow_up and not retry else ([], None)
        if shape_hook is not None:
            def hook(sb, tables, profile, fraction, findings=None, _p=hook, _s=shape_hook):
                out = _p(sb, tables, profile, fraction, findings=findings) if _p is not None else None
                _s(sb, tables, profile, fraction, findings=findings)
                return out
        adv_record = None
        if adv_doc and adv_doc.get("table_suggestions"):
            adv_hook, adv_record = _advisor_hook(root, out_dir, adv_engine, adv_doc, rank_data, rank_first, facts, runs,
                                                 tuple(float(x) for x in scales.split(",")))
            from . import advisor_ch
            hook = advisor_ch.chain(hook, adv_hook)
        # hottest first (benchorder.py): production's executions when pulled, else what the code says of each call site
        from . import benchorder
        try:
            from . import heat as heat_mod
            per_day = {sid: float(r.get("per_day") or 0) for sid, r in heat_mod.load(out_dir, root=root).measured.items()}
        except Exception:       # noqa: BLE001 -- the order is a convenience: without it, the code's reading alone
            per_day = {}
        site_heat = benchorder.site_scores(inv_for_defs, per_day)
        heat = {c["finding"]: benchorder.candidate_score(c, site_heat, production) for c in rank_data["candidates"]}
        # the follow-up proof of a paid scan (loop and group answers, the statements answered since the free pass) runs under
        # the same time budget: when it is reached the report so far is written from what is measured
        deadline = bench_mod.DEADLINE

        def on_budget(partial: dict) -> None:
            """The time budget is reached: the report so far (bench.json as it stands, then the report)."""
            if follow_up and previous_bench is not None:
                pass        # bench.json holds the earlier passes whole; this pass's results join them when it ends
            else:
                (out_dir / "bench.json").write_text(json.dumps(_joined_bench(resumed_from, partial) if resumed_from is not None else partial,
                                                               indent=1, ensure_ascii=False))
            tb = partial.get("time_budget") or {}
            _event("bench", "progress", "results_so_far", f"Results so far; {tb.get('not_measured_yet', 0)} statement(s) still to measure",
                   {"not_measured_yet": tb.get("not_measured_yet", 0), "mode": tb.get("mode"), "elapsed_s": tb.get("elapsed_s"),
                    "outcomes": dict(Counter(o.get("state") for o in (partial.get("outcomes") or {}).values()))})
            if REPORT_SO_FAR is not None:
                REPORT_SO_FAR()
        livescan.bench_started(rank_data)
        result = bench_mod.run(rank_data, prof, max_rows=max_rows, scales=tuple(float(x) for x in scales.split(",")), runs=runs,
                               deadline=deadline, on_budget=on_budget, heat=heat,
                               # a proof after the first look: its tables sized by what a row took there (provelarge.py)
                               row_bytes={t["name"]: t["bytes_on_disk"] / t["rows"] for t in ((previous_bench or {}).get("scales") or [{}])[-1].get("tables") or []
                                          if t.get("ok") and t.get("rows") and t.get("bytes_on_disk")} if follow_up else None,
                               realism=wanted, production=production, real_tables=real_tables, fit_rounds=fit_rounds,
                               sandbox=sandbox, settings=load_config(root).get("bench", {}), blocker_settings=load_config(root).get("blockers"),
                               log=lambda msg: err.print(f"[dim]  {msg}[/dim]"),
                               on_event=lambda name, label, counts: _event("bench", "progress", name, *livescan.bench_event(name, label, counts)),
                               after_scale=hook,
                               on_checkpoint=None if follow_up or previous_for_writes is not None else
                               (lambda partial: (out_dir / "bench.json").write_text(json.dumps(
                                   _joined_bench(resumed_from, partial) if resumed_from is not None else partial, indent=1, ensure_ascii=False))),
                               # PostgreSQL: production's work_mem and hash_mem_multiplier (pg.check.settings), so the sandbox spills where it does
                               production_settings=facts.pg_settings() if facts and rank_data["engine"] == "postgres" else None,
                               # what the groups, loops and the advisor send besides the candidates: the columns they name are read
                               statement_docs=[group_plans, loop_plans, bench_mod.advisor_statements(adv_doc)],
                               before_load=_plan_gate_hook(out_dir, root) if base_engine and not narrowed else None)
    except SandboxError as e:
        err.print(f"[red]Sandbox failed:[/red] {e}")
        stages_mod.say(f"sandbox failed: {e}")      # the stage's row says why, not "stopped (exit 1)" (coverage_parts.py)
        if adv_record is not None:
            # what the advisor measured before the sandbox stopped is kept (advisor_bench.json) and judged now
            _advisor_after_bench(root, out_dir, adv_engine, adv_doc, adv_record(False, None))
        raise typer.Exit(1)
    finally:
        livescan.bench_finished()       # the bench's passes (sandbox, fill, measure, try fixes, large tenant) end with it
    if resumed_from is not None:
        result = _joined_bench(resumed_from, result)
        result["summary"] = bench_mod.summary(result)
        from . import blockers as blockers_bench
        result["outcomes"] = blockers_bench.for_bench(resumed_from["full"], result, load_config(root).get("blockers"))
        rank_data = resumed_from["full"]
    if completed:
        result["definitions_completed"] = completed
    if result.get("timing") is not None:
        # what the next run's sandbox estimate learns from: the work this run did, per kind
        result["timing"].update({"advisor_suggestions": len((adv_doc or {}).get("table_suggestions") or []),
                                 "candidates": len(rank_data["candidates"]), "tables": len(rank_data["table_definitions"]),
                                 "index_variants": sum(1 for c in rank_data["candidates"] for v in c.get("variants") or [] if v.get("kind") == "index"),
                                 "follow_up": bool(follow_up)})
        t = result["timing"]
        console.print("Sandbox time: " + ", ".join(f"{k.replace('_', ' ')} {v['s'] / 60:.1f} min" for k, v in list(t["by_phase"].items())[:6])
                      + f", other {t['other_s'] / 60:.1f} min; total {t['total_s'] / 60:.1f} min"
                      + (f". Cut by max_candidate_s (bench table of codecop.toml): {len(t['cut'])} candidate(s)" if t.get("cut") else "") + ".")
        if t.get("statements"):
            # what the server's statements took, by kind (summed over statements that ran side by side)
            console.print("  Sandbox statements: " + ", ".join(f"{k.replace('_', ' ')} {v['s'] / 60:.1f} min ({v['n']:,})"
                                                              for k, v in list(t["statements"].items())[:8]), markup=False, highlight=False)
    if groups_doc is not None:
        from . import groupbench, groups as groups_mod
        done = groupbench.results_into(groups_doc, group_plans, result)
        if sel_groups is not None:
            # a follow-up proof: the chosen groups take their new results, every other group keeps what it had
            full = _groups_stage(root, out_dir) or {"groups": []}
            new = {g["id"]: g for g in done["groups"]}
            full["groups"] = [new.get(g.get("id"), g) for g in full.get("groups") or []]
            full["outcomes"] = groupbench.summarize(full)
            done = full
        (out_dir / groups_mod.FILE).write_text(json.dumps(done, indent=1, ensure_ascii=False))
        from .fixgroups import states_line
        st = done["outcomes"]["states"]
        console.print(f"Scan groups: {len(done['groups'])}; benchmarked as units {sum(1 for p in group_plans if not p.get('skip'))}: "
                      f"{states_line(st)}. Groups: [bold]{out_dir / groups_mod.FILE}[/bold]")
    if loops_pats is not None and loop_plans:
        ldoc = _loops_after_bench(root, out_dir, loops_pats, loop_plans, loop_hook, result.get("generated_at"), only_sites=sel_loops)
        result["loops"] = {"file": "loops.json", "members": len(loop_plans), "outcomes": ldoc.get("outcomes")}
        from .fixgroups import states_line
        st = ldoc["outcomes"]["states"]
        console.print(f"Loop patterns: {len(ldoc['patterns'])}; members benchmarked {sum(1 for p in loop_plans if not p.get('skip'))}: "
                      f"{states_line(st)}. Loops: [bold]{out_dir / 'loops.json'}[/bold]")
    if hoist_plans:
        loophoist.save(out_dir, loophoist.results_doc(loops_pats, hoist_plans, hoist_hook.last() if hoist_hook else []))
        _patterns_stage(root, out_dir)
    if yes_plans:
        result["yes_no"] = _yesno_after_bench(out_dir, yes_plans, yes_hook, rank_data.get("engine"))
    if shape_plans:
        result["shapes"] = _shapes_after_bench(out_dir, shape_plans, shape_hook, rank_data.get("engine"))
    if adv_record is not None:
        built = {t["name"].replace('"', "").split(".")[-1].lower() for t in ((result.get("scales") or [{}])[-1].get("tables") or []) if t.get("ok")}
        result["advisor"] = adv_record(True, built)
        _advisor_after_bench(root, out_dir, adv_engine, adv_doc, result["advisor"])
    if previous_for_writes is not None:
        from . import writes as writes_mod
        result = writes_mod.merge_bench(previous_for_writes, result)
    if follow_up and previous_bench is not None:
        # the follow-up measured only what the loops and groups need: bench.json keeps the earlier findings and records
        # this pass (its time, its loop and group results); the group records of its largest scale replace theirs
        merged = dict(previous_bench)
        # a proof at a larger --max-rows than the first look's (provelarge.py): the largest table it may build
        merged["max_rows"] = max(int(previous_bench.get("max_rows") or 0), int(result.get("max_rows") or 0))
        if result.get("loops"):
            merged["loops"] = result["loops"]
        again = {x.strip() for x in only.split(",") if x.strip()} if isinstance(only, str) else set()
        scales_new = _merge_follow_up_scales(previous_bench.get("scales") or [], result.get("scales") or [], again)
        merged["scales"] = scales_new or result.get("scales") or []
        merged["summary"] = bench_mod.summary(merged)
        if isinstance(result.get("insert_cost"), dict):
            # the insert sides this proof measured (at its largest scale, kept by _merge_follow_up_scales) count too
            merged["insert_cost"] = {**result["insert_cost"], "measured": int((previous_bench.get("insert_cost") or {}).get("measured") or 0)
                                     + int(result["insert_cost"].get("measured") or 0)}
        merged["outcomes"] = {**(previous_bench.get("outcomes") or {}),
                              **{f: o for f, o in (result.get("outcomes") or {}).items() if f in again}}
        merged["passes"] = list(previous_bench.get("passes") or [{"generated_at": previous_bench.get("generated_at"), "kind": "bench",
                                                                   "duration_s": previous_bench.get("duration_s")}]) + [
            {"generated_at": result.get("generated_at"), "kind": "follow_up", "duration_s": result.get("duration_s"),
             "loop_members": len(sel_loops or ()), "groups": len(sel_groups or ()), "statements": len(rank_data["candidates"])}]
        merged["duration_s"] = round(float(previous_bench.get("duration_s") or 0) + float(result.get("duration_s") or 0), 1)
        if result.get("timing"):
            merged.setdefault("timing_passes", []).append(result["timing"])
        (out_dir / "bench.json").write_text(json.dumps(merged, indent=1, ensure_ascii=False))
        console.print(f"Follow-up proof: {result['duration_s']:.0f}s of sandbox time. Bench: [bold]{out_dir / 'bench.json'}[/bold]")
        return
    (out_dir / "bench.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
    if adv_record is not None:
        from . import advisors
        advisors.clear_partial(out_dir)
    if previous_for_writes is None:     # a writes-only pass merged into the earlier bench: its table has every finding
        _print_bench(rank_data, result)
    from . import engines
    console.print(f"Sandbox: {engines.get(result['engine']).label} {result['server_version']} on {result['runtime']}, {result['duration_s']:.0f}s. "
                  f"Evidence tier: {_tier(out_dir, rank_data, result['evidence_tier'])}.")
    if result.get("engine_version_note"):
        console.print(f"[bold yellow]{result['engine_version_note']}.[/bold yellow]")
    s = result["summary"]
    console.print(f"Benchmarked {s['benchmarked']} of {s['candidates']} candidates"
                  + (f"; [yellow]{s['not_benchmarked']} not benchmarked[/yellow] ({s['tables_not_built']} of {s['tables']} tables could not be built)"
                     if s["not_benchmarked"] else "")
                  + (f"; [yellow]{s['baseline_failed']} baselines failed on the server[/yellow]" if s["baseline_failed"] else "") + ".")
    console.print(f"Bench: [bold]{out_dir / 'bench.json'}[/bold]")
    if s["nothing_benchmarked"]:
        err.print("[red]Nothing could be benchmarked:[/red] not one baseline ran. bench.json has the error of every table and query.")
        stages_mod.say("sandbox ran nothing: not one baseline ran")
        if fail_empty is not False:
            raise typer.Exit(NOTHING_BENCHMARKED)


def _lost(rec) -> bool:
    return isinstance(rec, dict) and (rec.get("not_benchmarked") or {}).get("reason") == "sandbox_lost"


def _merge_follow_up_scales(previous: list[dict], new: list[dict], again: set[str]) -> list[dict]:
    """bench.json's scales after a follow-up proof: the statements answered in this run (`again`) take their new records;
    the ones run only for a loop or a group keep theirs; the group records of the new pass replace theirs.

    A scale the pass before did not measure (the free baseline pass runs at 0.1, the proof of the agent's answers at 0.1
    and 1) is kept, larger than every scale before: dropping it reported a rewrite that wins only on the larger table at
    the smaller one, where it did not win. Its other statements are carried from the largest scale before, marked
    `carried_from`, so every reader of the largest scale still finds every statement; the report does not take a carried
    record as measured at that scale."""
    out = []
    # by fraction: a follow-up measures the largest scale only (follow_up_scales), the pass before measured them all
    by_fraction = {round(float(s.get("fraction") or 0), 6): s for s in new}
    for sc in previous:
        new_sc = by_fraction.get(round(float(sc.get("fraction") or 0), 6)) or {}
        fresh_recs = {f["finding"]: f for f in new_sc.get("findings") or [] if f.get("finding") in again}
        # a sandbox lost before this pass measured a statement (the machine out of disk or memory) says nothing about it:
        # the earlier measurement stays
        recs = []
        for f in sc.get("findings") or []:
            got = fresh_recs.pop(f.get("finding"), f)
            recs.append(f if _lost(got) and not f.get("not_benchmarked") else got)
        recs += list(fresh_recs.values())
        tables = {t.get("name"): t for t in sc.get("tables") or []}
        tables.update({t.get("name"): t for t in new_sc.get("tables") or [] if t.get("name") not in tables})
        groups_now = sc.get("groups")
        if new_sc.get("groups"):
            ids = {g.get("id") for g in new_sc["groups"]}
            groups_now = [g for g in groups_now or [] if g.get("id") not in ids] + new_sc["groups"]
        out.append({**sc, "findings": recs, "tables": list(tables.values()),
                    **({"groups": groups_now} if groups_now is not None else {})})
    if not previous:
        return out
    largest = previous[-1]
    top = max(round(float(s.get("fraction") or 0), 6) for s in previous)
    for fraction, new_sc in sorted(by_fraction.items()):
        fresh_recs = {f["finding"]: f for f in new_sc.get("findings") or [] if f.get("finding") in again}
        if fraction <= top or not fresh_recs:
            continue
        carried = [{**f, "carried_from": largest.get("fraction")} for f in largest.get("findings") or [] if f.get("finding") not in fresh_recs]
        tables = {t.get("name"): t for t in largest.get("tables") or []}
        tables.update({t.get("name"): t for t in new_sc.get("tables") or []})
        out.append({**new_sc, "findings": list(fresh_recs.values()) + carried, "tables": list(tables.values())})
    return out


FOLLOW_UP_PENDING = "follow_up_pending.json"


def _follow_up_pending(out_dir: Path, value: dict | None = None) -> dict:
    """The loop members and groups answered for a follow-up proof that has not finished: written before the proof, cleared
    after it, so a run that stops in between proves them on the next run (the answers are stored; they are not asked again).
    With `value`: write it. Returns {loops: set, groups: set}."""
    path = out_dir / FOLLOW_UP_PENDING
    if value is not None:
        try:
            if value.get("loops") or value.get("groups"):
                path.write_text(json.dumps({k: sorted(value.get(k) or ()) for k in ("loops", "groups")}))
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass
        return {k: set(value.get(k) or ()) for k in ("loops", "groups")}
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        doc = {}
    return {k: {str(x) for x in doc.get(k) or []} for k in ("loops", "groups")}


def _unfinished_run(out_dir: Path) -> str | None:
    """Why the last scan of this out dir did not finish, read from what it left; None when it finished (or never ran)."""
    try:
        idx = json.loads((out_dir / "engines.json").read_text())
        bad = [e.get("engine") for e in idx.get("engines") or [] if e.get("status") != "ok"]
        if bad:
            return f"engine(s) {', '.join(map(str, bad))} did not finish (engines.json)"
    except (OSError, ValueError, AttributeError):
        pass
    for d in [out_dir] + [p for p in out_dir.iterdir() if p.is_dir()] if out_dir.is_dir() else []:
        if (d / "failure.json").exists():
            return f"a stage stopped ({d / 'failure.json'})"
        if crashlog.load(d):
            return f"a step could not finish ({d / crashlog.INCOMPLETE_FILE})"
        if (d / FOLLOW_UP_PENDING).exists():
            return f"a follow-up proof did not finish ({d / FOLLOW_UP_PENDING})"
        if (d / "bench.json").exists() and _is_partial(d / "bench.json"):
            return f"a bench did not finish ({d / 'bench.json'})"
    return None


RETRY_REASONS = ("sandbox_could_not_run", "sandbox_table_not_loaded", "sandbox_out_of_resources")


def _record_failed(f: dict) -> bool:
    """A bench record the sandbox could not finish: its baseline did not run (a table not built, a server error) or a
    variant failed to run (its setup refused)."""
    if (f.get("not_benchmarked") or {}).get("reason") in ("statement_known_at_run_time", "definition_incomplete"):
        return False        # decided before anything ran: measuring again would decide the same
    return (not (f.get("baseline") or {}).get("ok") or bool(f.get("not_benchmarked"))
            or any(v.get("verdict") == "failed" for v in f.get("variants") or []))


def _bench_failed(out_dir: Path) -> dict:
    """What a finished bench could not measure: {findings: [ids whose baseline did not run], loops: {member call sites},
    groups: {ids}} whose outcome is that the sandbox could not run it or a table was not built."""
    out: dict = {"findings": [], "loops": set(), "groups": set()}
    try:
        doc = json.loads((out_dir / "bench.json").read_text())
    except (OSError, ValueError):
        return out
    scales = doc.get("scales") or []
    out["findings"] = [f["finding"] for f in (scales[-1].get("findings") or [] if scales else []) if _record_failed(f)]
    try:
        ldoc = json.loads((out_dir / "loops.json").read_text())
        out["loops"] = {str(m["site_id"]) for e in ldoc.get("patterns") or [] for m in e.get("members") or []
                        if (m.get("outcome") or {}).get("reason") in RETRY_REASONS and m.get("site_id")}
    except (OSError, ValueError, AttributeError, KeyError):
        pass
    try:
        gdoc = json.loads((out_dir / "groups.json").read_text())
        out["groups"] = {str(g["id"]) for g in gdoc.get("groups") or [] if (g.get("outcome") or {}).get("reason") in RETRY_REASONS}
    except (OSError, ValueError, AttributeError, KeyError):
        pass
    return out


def _is_partial(path: Path) -> bool:
    """A stage file written as a checkpoint of a stage that did not finish (bench.json `partial`): not a finished stage."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and bool(doc.get("partial"))


def _partial_bench(out_dir: Path, rank_data: dict, scales: str, adv_doc: dict | None, retry: bool = False) -> dict | None:
    """When bench.json is a checkpoint of a bench that did not finish (`partial`): {prev, done, full, rank} with the
    candidates it measured at the largest scale (`done`, kept as they are) and `rank` holding the rest and the tables they
    (and the advisor's suggestions) read. None otherwise, or when it measured none of these candidates."""
    try:
        prev = json.loads((out_dir / "bench.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(prev, dict) or not (prev.get("partial") or retry):
        return None
    try:
        largest = max(float(x) for x in str(scales).split(",") if x.strip())
    except ValueError:
        return None
    lost = ("sandbox_lost", "time_budget")      # time_budget: not measured yet (benchorder.py), measured now
    ids = {c["finding"] for c in rank_data.get("candidates") or []}
    done = {f["finding"] for sc in prev.get("scales") or [] if abs(float(sc.get("fraction") or 0) - largest) < 1e-9
            for f in sc.get("findings") or [] if f.get("finding") in ids and not f.get("could_not_judge")
            and (f.get("not_benchmarked") or {}).get("reason") not in lost
            and (not retry or not _record_failed(f))}
    if retry:
        # a finished bench, resumed: what could not be measured (a table not built, a baseline the server refused) runs again
        if not prev.get("scales"):
            return None
        adv_doc = None
    if not done and not retry:
        return None
    rest = [c for c in rank_data["candidates"] if c["finding"] not in done]
    used = {t.replace('"', "").split(".")[-1].lower() for c in rest for t in c.get("tables") or []}
    used |= {str(t.get("table") or "").replace('"', "").split(".")[-1].lower() for t in (adv_doc or {}).get("table_suggestions") or []}
    defs = [d for d in rank_data.get("table_definitions") or [] if d["name"].replace('"', "").split(".")[-1].lower() in used]
    err.print(f"[dim]  {'the bench is resumed' if retry else 'the last bench did not finish'}: {len(done)} candidate(s) it measured "
              f"at every scale are kept; {len(rest)} measured now, on {len(defs)} table(s)[/dim]")
    return {"prev": prev, "done": done, "full": rank_data, "rank": {**rank_data, "candidates": rest, "table_definitions": defs}}


def _joined_bench(resumed: dict, result: dict) -> dict:
    """The kept candidates of a bench that did not finish joined with what this run measured, scale by scale."""
    prev, done = resumed["prev"], resumed["done"]
    by_fraction: dict[float, list[dict]] = {}
    for sc in prev.get("scales") or []:
        by_fraction.setdefault(round(float(sc.get("fraction") or 0), 9), []).append(sc)
    out_scales, seen = [], set()
    for sc in result.get("scales") or []:
        key = round(float(sc.get("fraction") or 0), 9)
        seen.add(key)
        olds = by_fraction.get(key) or []
        kept = [f for o in olds for f in o.get("findings") or [] if f.get("finding") in done]
        tables = {t.get("name"): t for o in olds for t in o.get("tables") or []}
        tables.update({t.get("name"): t for t in sc.get("tables") or []})
        out_scales.append({**sc, "findings": kept + [f for f in sc.get("findings") or [] if f.get("finding") not in done],
                           "tables": list(tables.values())})
    for key, olds in sorted(by_fraction.items()):
        if key not in seen:         # a scale this run did not reach (or skipped): what the run before measured there
            kept = [f for o in olds for f in o.get("findings") or [] if f.get("finding") in done]
            if kept:
                out_scales.append({**olds[0], "findings": kept, "partial": False})
    out_scales.sort(key=lambda sc: float(sc.get("fraction") or 0))
    joined = {**{k: v for k, v in prev.items() if k not in ("partial", "summary", "outcomes")}, **result, "scales": out_scales,
              "resumed": {"kept": sorted(done), "from": prev.get("generated_at"), "duration_s_before": prev.get("duration_s")}}
    if not result.get("partial"):
        for sc in joined["scales"]:
            sc.pop("partial", None)
    return joined


def _finish_partial_bench(out_dir: Path, resumed: dict, blocker_settings) -> None:
    """Every candidate was measured by the bench that did not finish: its checkpoint becomes bench.json as it is."""
    from . import bench as bench_mod, blockers as blockers_b
    doc = dict(resumed["prev"])
    doc.pop("partial", None)
    for sc in doc.get("scales") or []:
        sc.pop("partial", None)
    doc["summary"] = bench_mod.summary(doc)
    doc["outcomes"] = blockers_b.for_bench(resumed["full"], doc, blocker_settings)
    doc["resumed"] = {"kept": sorted(resumed["done"]), "from": doc.get("generated_at")}
    (out_dir / "bench.json").write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def _with_incomplete(out_dir: Path, data: dict) -> dict:
    """findings.json naming the steps of the last scan that could not finish ("could not finish: <step>: <reason>", from
    incomplete.json), in `could_not_finish` and in the coverage: the report is of what exists, and says what is missing."""
    missed = crashlog.lines(out_dir)
    if missed:
        data["could_not_finish"] = missed
        if isinstance(data.get("coverage"), dict):
            data["coverage"]["could_not_finish"] = missed
    try:
        bench_doc = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else {}
    except (OSError, ValueError):
        bench_doc = {}
    tb = bench_doc.get("time_budget") if bench_doc.get("partial") else None
    if isinstance(tb, dict):
        # the time budget was reached (benchorder.py): the results so far, and how many statements are still to measure
        data["results_so_far"] = {"not_measured_yet": int(tb.get("not_measured_yet") or sum(
            1 for o in (bench_doc.get("outcomes") or {}).values() if o.get("reason") == "time_budget")), "mode": tb.get("mode"),
            "next_step": "continue: codecop scan --continue" if tb.get("mode") == "stop" else ""}
    return data


def _incomplete_html(data: dict, page: str) -> str:
    missed = data.get("could_not_finish") or []
    from . import coverage_parts     # a stage the failures banner names (coverage_parts.html_banner) is not said twice
    said = coverage_parts.stages_said((data.get("coverage") or {}).get("repository"))
    missed = [m for m in missed if not any(m.startswith(f"could not finish: {t}: ") for t in said)]
    sofar = data.get("results_so_far") or {}
    nr = (data.get("parts") or {}).get("not_read") if isinstance(data.get("parts"), dict) else None
    if isinstance(nr, dict) and nr.get("line"):      # what was not read, above any count (scanparts.not_read)
        from html import escape as _e
        page = _banner(page, "<div style='border:2px solid #9a6700;padding:10px 14px;margin:12px 0;border-radius:6px'><b>"
                       + _e(nr["line"]) + "</b>" + (" Every count below is about those files only: it is not a clean result for the "
                                                     "repository." if nr.get("majority") else "") + "</div>")
    if sofar:
        n = int(sofar.get("not_measured_yet") or 0)
        page = _banner(page, "<div style='border:2px solid #9a6700;padding:10px 14px;margin:12px 0;border-radius:6px'><b>Results so far.</b> "
                       f"The time budget was reached: {n:,} statement(s) are not measured yet"
                       + (" and are being measured now; this report is written again when they are."
                          if sofar.get("mode") != "stop" else ". Next: <code>codecop scan --continue</code>.") + "</div>")
    if not missed:
        return page
    from html import escape
    n = sum(1 for m in missed if ": internal error " in m)
    box = ("<div style='border:2px solid #b3261e;padding:10px 14px;margin:12px 0;border-radius:6px'><b>"
           + (f"{n} item(s) hit an internal error." if n == len(missed) else "This scan is incomplete.") + "</b> "
           "The report covers the rest" + ("; tracebacks are in errors.log beside findings.json, under each id." if n else ".") + "<ul>"
           + "".join(f"<li>{escape(m)}</li>" for m in missed) + "</ul></div>")
    return _banner(page, box)


def _banner(page: str, box: str) -> str:
    at = page.find("<body")
    end = page.find(">", at) if at >= 0 else -1
    return page[:end + 1] + box + page[end + 1:] if end >= 0 else box + page


def _one_at_a_time(command):
    """A scan's calls of `bench` take the sandbox's one-at-a-time turn (MEASURE_LOCK; `codecop bench` itself is unchanged)."""
    import functools

    @functools.wraps(command)
    def run(*args, **kwargs):
        with _measuring("bench"):
            return command(*args, **kwargs)
    return run


bench = _one_at_a_time(bench)


def bench_mod_realism() -> tuple:
    from .datagen import REALISM
    return REALISM


def _print_bench(rank_data: dict, result: dict) -> None:
    cands = {c["finding"]: c for c in rank_data["candidates"]}
    largest = result["scales"][-1]
    table = Table(title=f"Benchmark at the largest scale ({largest['fraction']:g} x {result['max_rows']:,} rows max)", title_justify="left")
    for col in ("finding", "location", "variant", "rows read", "bytes read", "ms", "storage", "verdict"):
        table.add_column(col, overflow="fold")
    for f in largest["findings"]:
        c = cands[f["finding"]]
        b = f["baseline"]
        loc = f"{c['site']['file'].split('/')[-1]}:{c['site']['line']}"
        if f.get("not_benchmarked"):
            table.add_row(f["finding"], loc, "baseline", "-", "-", "-", "-",
                          f"[yellow]not benchmarked[/yellow]: {f['not_benchmarked']['detail'].removeprefix('Not benchmarked: ')[:110]}")
            continue
        to = f.get("timed_out")
        said = (f"timed out after {to['statement_timeout_s']:g}s at scale {to['fraction']:g} ({to['largest_table_rows']:,} rows)"
                if to and to.get("statement_timeout_s") else "timed out at the largest scale" if to else "")
        if not b["ok"]:
            table.add_row(f["finding"], loc, "baseline", "-", "-", "-", "-",
                          f"[yellow]{said}[/yellow]" if to else f"[red]failed[/red]: {b['error'][:80]}")
            continue
        at = f.get("judged_at")
        table.add_row(f["finding"], loc, "baseline" + (f" (scale {at['fraction']:g})" if at else ""), _human(b["read_rows"]),
                      _human(b["read_bytes"]), f"{b['duration_ms']:.0f}", "",
                      f"[yellow]{said}; judged at scale {at['fraction']:g} ({at['largest_table_rows']:,} rows)[/yellow]" if at else "")
        for v in f["variants"]:
            m = v["measurement"]
            colour = {"win": "green", "rejected": "red", "failed": "red", "slower": "yellow"}.get(v["verdict"], "white")
            table.add_row("", "", v["kind"],
                          _human(m["read_rows"]) if m and m["ok"] else "-", _human(m["read_bytes"]) if m and m["ok"] else "-",
                          f"{m['duration_ms']:.0f}" if m and m["ok"] else "-",
                          f"+{_human(v['storage_delta_bytes'])}" if v["storage_delta_bytes"] > 0 else "",
                          f"[{colour}]{v['verdict']}[/{colour}]: {v['reason'][:90]}")
    console.print(table)


def _review_runner():
    try:
        return REVIEWER() if REVIEWER is not None else None
    except Exception as e:      # noqa: BLE001 -- no agent CLI: nothing is asked, so nothing measured is called proven
        err.print(f"[yellow]  review: no agent to ask ({e})[/yellow]", highlight=False)
        return None


def _loops_reviewed(root: Path, out_dir: Path) -> None:
    from . import loopgate, sceptic
    said = sceptic.line(crashlog.guard("report: review of the loop batches", lambda: loopgate.apply(
        out_dir, root if root.is_dir() else None, load_config(root), _review_runner(), concurrency=_agent_cfg(root)["concurrency"],
        fresh=REVIEW_FRESH, log=lambda t: console.print(f"  {t}", markup=False, highlight=False)), None, out_dir))
    if said:
        console.print("loop batches " + said, markup=False, highlight=False)


def _reviewed(root: Path, out_dir: Path, data: dict, kind_names: list[str] | None = None) -> None:
    """The review of every would-be-proven finding (sceptic.py), in place: stored answers, and new ones when a scan or
    `codecop review` gave a runner (REVIEWER)."""
    from . import ctxgate, sceptic
    cfg = load_config(root)
    # the facts the code states, checked before the review reads anything (ctxgate.py)
    crashlog.guard("report: context checks", lambda: ctxgate.apply(data, root if root.is_dir() else None, out_dir), None, out_dir)

    def run():
        return sceptic.apply(data, root, out_dir, cfg, _review_runner(), concurrency=_agent_cfg(root)["concurrency"], fresh=REVIEW_FRESH,
                             log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
    said = sceptic.line(crashlog.guard("report: review of the measured fixes", run, None, out_dir))
    if said:
        console.print(said, markup=False, highlight=False)
    from . import huntscope, likely     # leads no sandbox measured, read by two reviews (likely.py): a tier apart from the findings
    if RUN is not None:     # the money kept for the tier alone since the plan (budget.TIER_KEEP) is its own to spend now
        from . import budget as _budget
        RUN.keep(_budget.TIER_KEEP, 0.0)
    said = "" if not huntscope.runs(out_dir, kind_names) else likely.line(crashlog.guard("report: likely issues", lambda: likely.apply(
        data, root, out_dir, cfg, _review_runner(), concurrency=_agent_cfg(root)["concurrency"],
        log=lambda t: console.print(f"  {t}", markup=False, highlight=False)), None, out_dir))
    if said:
        console.print(said, markup=False, highlight=False)
    from . import checks        # what this scan could not settle, for the coding agent (checks.py)
    asked = crashlog.guard("report: checks", lambda: checks.write(root, out_dir, data, cfg), [], out_dir)
    if asked:
        console.print(f"Checks ({len(asked)}): things to confirm in the code. `codecop checks` lists them.", markup=False, highlight=False)


@app.command()
def report(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    kinds: Optional[str] = typer.Option(None, "--kinds", hidden=True, help="The kinds of finding of this scan (comma list); default: "
                                        "every kind with a stage file in <out>/kinds."),
    show_all: bool = typer.Option(False, "--all", help="List everything as findings, not only what was proven on trustworthy ground "
                                  "(default: fixes measured with the same output, measured problems, possible fixes; the rest is one "
                                  "line of counts). Setting: [report] show = \"all\"."),
) -> None:
    """Write findings.json and the local HTML report from the stage files.

    Every ranked query gets one of four states (fixed; problem found, no fix yet; couldn't test; nothing to fix) with a reason code
    and its evidence. Settings under the blockers table of codecop.toml: full_read_share (a table counts as read whole when
    a run reads at least this share of its granules or rows, default 0.5), heavy_share_of_read_bytes (a query called
    cheap whose measured share of all bytes read is at least this is heavy in total, default 0.01)."""
    from . import patterns_view, report as report_mod

    from . import groups_view

    root, out_dir = _stage_dir(path, out)
    from . import kinds as kinds_mod
    from .kinds import pipeline as kinds_pipeline
    kind_names = kinds_mod.parse_list(kinds) if isinstance(kinds, str) else None
    from . import loopworth     # loops.json judged again: what the loop does besides the read, what the batch saves
    loopworth.reweigh_file(out_dir, root if root.is_dir() else None, load_config(root).get("blockers"))
    _loops_reviewed(root, out_dir)      # verified loop batches pass the same review gate as findings (loopgate.py)
    pats = _patterns_of(root, out_dir)
    detail = int(((load_config(root).get("patterns") or {}).get("report_detail")) or 30)
    groups_html = crashlog.guard("report: groups section", lambda: groups_view.html_section(_groups_stage(root, out_dir), detail), "", out_dir)
    has_rank = (out_dir / "rank.json").exists()
    rank_first = json.loads((out_dir / "rank.json").read_text()) if has_rank else None
    obs = crashlog.guard("report: observed", lambda: _observed_stage(root, out_dir, rank_first, (rank_first or {}).get("engine")), None, out_dir)
    scen = crashlog.guard("report: scenarios", lambda: _scenarios_stage(
        root, out_dir, rank_first, obs, (rank_first or {}).get("engine") or (obs or {}).get("engine")), None, out_dir)
    budget_after = _budget_after(out_dir)
    # the baseline pass's statements (baseline.py), with what the bench measured of them
    from . import baseline as baseline_mod
    # only once a bench measured them: a pass that never reached the sandbox adds nothing to the report
    base_engine = _baseline_engine(root, out_dir, rank_first) if (baseline_mod.load(out_dir) or {}).get("statements") \
        and (out_dir / "bench.json").exists() else None
    base_cands = bool(base_engine) and bool((_with_baseline(root, out_dir, None, None, base_engine, save=False)[0] or {}).get("candidates"))
    # (a query pipeline whose bench could not finish: the other kinds' findings are the report, not dropped with it)
    if not has_rank and not base_cands and not (obs or {}).get("candidates") and not (scen or {}).get("runnable") and (
            kind_names is None or kinds_mod.QUERY not in kind_names or not (out_dir / "bench.json").exists()) and any(
            kinds_pipeline.load(out_dir, k.name) for k in kinds_mod.all_kinds() if kind_names is None or k.name in kind_names):
        # the other kinds of finding only (`codecop scan --only regex`): findings.json holds their findings, no query pipeline ran
        inv_doc = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else {}
        data = kinds_pipeline.merge({"schema_version": 1, "tool_version": __version__, "generated_at": kinds_pipeline.now(),
                                     "repo": inv_doc.get("repo") or {}, "engine": "", "engine_version": "", "evidence_tier": "",
                                     "evidence_label": "", "findings": []}, out_dir, kind_names,
                                    heat_facts=_heat_facts(root, out_dir, inv_doc or None))
        if budget_after:
            data["agent_budget"] = budget_after     # the last scan's spend, what it bought, what it did not ask
        _reviewed(root, out_dir, data, kind_names)
        (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
        body = crashlog.guard("report: page", lambda: report_mod.render_patterns_page(pats, inv_doc.get("repo") or {}, detail, budget_after)
                              if pats else f"<html><body>{report_mod.budget_strip(budget_after)}</body></html>", "<html><body></body></html>", out_dir)
        kinds_html, top = kinds_pipeline.report_html(out_dir, data, root), "<!--/codecop-budget-->"
        if data.get("findings") and all(f.get("kind") == "llm" for f in data["findings"]) and top in body:
            body = body.replace(top, top + kinds_html, 1)     # model-call findings only: before the call patterns, not under them
        else:
            body = body.replace("</body>", kinds_html + "</body>", 1)
        data = _with_incomplete(out_dir, data)
        (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
        (out_dir / "report.html").write_text(_incomplete_html(data, body))
        _print_kinds(data)
        console.print(f"Report: [bold]{out_dir / 'report.html'}[/bold]")
        return
    if not has_rank and not base_cands and pats is not None and not (obs or {}).get("candidates") and not (scen or {}).get("runnable"):
        # no ranked statement: the report is the call patterns, with the loop results the bench measured on the repository's
        # own schema (a SQLite repository, say); findings.json carries their outcomes so the bundle and `codecop ci` have them
        repo = (json.loads((out_dir / "inventory.json").read_text()).get("repo") or {}) if (out_dir / "inventory.json").exists() else {}
        from . import loopbench, scenarios_view
        bench_now = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else None
        if bench_now is not None or budget_after or baseline_mod.load(out_dir) is not None:
            # something was measured or asked (an inventory alone has no findings), or a scan's baseline pass found
            # nothing to plan: its findings.json is empty, so the bundle is a finished scan, not an inventory
            data = report_mod.patterns_findings(pats, loopbench.load(out_dir), _groups_stage(root, out_dir), repo, bench_now)
            if budget_after:
                data["agent_budget"] = budget_after
            data = _with_incomplete(out_dir, data)
            (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
        (out_dir / "report.html").write_text(report_mod.render_patterns_page(pats, repo, detail, budget_after).replace(
            "<p class=muted>CodeCop ", scenarios_view.html_section(scen) + "<p class=muted>CodeCop ", 1).replace("</body>", groups_html + "</body>", 1))
        for line in patterns_view.summary_lines(pats, 5):
            console.print(line, highlight=False, markup=False, soft_wrap=True)
        console.print("No rank.json: the report holds the call patterns" + (" and the loop results. Findings: "
                      f"[bold]{out_dir / 'findings.json'}[/bold]" if (out_dir / "findings.json").exists() and bench_now is not None else "")
                      + f". Report: [bold]{out_dir / 'report.html'}[/bold]")
        return
    other = (obs or {}).get("candidates") or (scen or {}).get("runnable") or base_cands
    joins_only = not has_rank and not other and bool((_joins_stage(root, out_dir, None) or {}).get("candidates"))
    rank_data = _load_stage(out_dir, "rank", "rank") if (has_rank or not other) and not joins_only else None

    def optional(name: str) -> dict | None:
        target = out_dir / f"{name}.json"
        return json.loads(target.read_text()) if target.exists() else None

    engine = (rank_data or {}).get("engine") or base_engine or (obs or {}).get("engine") or None
    rank_data, prof, _, obs = _with_observed(root, out_dir, rank_data, optional("profile"), engine or "clickhouse")
    base_doc = None
    if base_engine:
        rank_data, prof, base_doc = _with_baseline(root, out_dir, rank_data, prof, base_engine, save=False)
    bench_data = optional("bench")
    from . import scenario_bind, scenarios_view
    rank_data, prof, _ = _with_scenarios(out_dir, rank_data, prof, (rank_data or {}).get("engine") or engine or "clickhouse", scen, bench=bench_data or {})
    # the join candidates bench added, and every join statement CodeCop flagged (joins.py)
    rank_data, prof, joins_doc = _with_joins(root, out_dir, rank_data, prof, (rank_data or {}).get("engine") or engine)
    rank_data = _writes_saved(out_dir, rank_data)        # the write statements the last bench measured (writes.json)
    from . import yesno_merge       # the yes/no proofs (yesno.json): a proven EXISTS / LIMIT form is the finding's verified variant
    yesno_merge.attach(rank_data, bench_data, yesno_merge.load(out_dir))
    from . import flips as flips_mod, statedsizes
    def build(cands):
        return report_mod.build_findings({**rank_data, "candidates": cands}, prof, bench_data, optional("inventory"),
                                         _facts(out_dir, rank_data["engine"]), settings=load_config(root).get("blockers"),
                                         gates=(obs or {}).get("gates"), observed=obs, joins=joins_doc or None,
                                         bench_settings=load_config(root).get("bench"), report_settings=load_config(root).get("report"),
                                         previous=flips_mod.load_previous(out_dir),
                                         stated=statedsizes.load(root, out_dir, load_config(root)))
    try:
        data = build(rank_data["candidates"])
    except Exception as e:      # noqa: BLE001 -- one candidate that cannot be judged is its own internal error, not the report's
        if crashlog._exit(e):
            raise
        crashlog.record(out_dir, "report: findings (each candidate is tried alone)", e)
        good, bad = crashlog.isolate("report: finding", build, rank_data["candidates"], lambda c: c.get("finding"), out_dir)
        data = build(good)
        data.setdefault("outcomes", {}).setdefault("unanswered", []).extend(
            {"id": c.get("id"), "finding": c.get("finding"), "state": "not_judged", "reason": "internal_error",
             "next_step": "see_errors_log", "error_id": fid} for c, fid in bad)
    if base_doc is not None:
        # the statements of the pass that were not measured: one reason and one next step per call site
        base_doc = baseline_mod.load(out_dir) or base_doc
        seen_ids = {f.get("id") for f in data.get("findings") or []}
        extra = [u for u in baseline_mod.unjudged(base_doc) if u["id"] not in seen_ids]
        data.setdefault("outcomes", {}).setdefault("unanswered", []).extend(extra)
        data["baseline"] = {**baseline_mod.summary(base_doc), "plan_gate": base_doc.get("plan_gate") or {}}
    if scen:
        scenario_bind.outcomes(scen, rank_data, bench_data, load_config(root).get("blockers"))
        (out_dir / SCENARIOS_FILE).write_text(json.dumps(scen, indent=1, ensure_ascii=False))
        data["scenarios"] = {"summary": scen.get("summary"), "accounting": scen.get("accounting")}
    from . import advisor_view, advisors
    # both advisors (advisor.json): the ClickHouse one advised again, a PostgreSQL document the bench wrote kept (it was
    # built from the repository's migrations), each with its newest bench record
    adv = crashlog.guard("report: advisor", lambda: _advisor_stage(root, out_dir, rank_first, obs, scen, keep=("postgres", "sqlite", "mongodb"), pg_rank=rank_data,
                                                                   bench=bench_data), None, out_dir)
    if adv:
        sh = advisors.shared(adv)
        data["table_suggestions"] = sh["table_suggestions"]       # the shared shape: no statement text, no values
        data["advisor"] = advisors.table_advice(sh["advice"])
    # every finding carries kind, harm and proof (kinds/): a query's proof is a view of its own fields; the other kinds'
    # findings are appended from their stage files
    data = crashlog.guard("report: kinds", lambda: kinds_pipeline.merge(kinds_mod.with_query_contract(data), out_dir, kind_names,
                                                                         heat_facts=_heat_facts(root, out_dir)), data, out_dir)
    if budget_after:
        data["agent_budget"] = budget_after         # the last scan's spend, what it bought, what it did not ask
    data["worth_sizes"] = crashlog.guard("report: sizes", lambda: statedsizes.summary(data, adv, root), None, out_dir)
    data = _with_incomplete(out_dir, data)
    _reviewed(root, out_dir, data, kind_names)      # no measured fix is called proven before the review of it (sceptic.py)
    from . import fixasked      # a measured problem whose fix the plan never asked for (budget) says so, not "no fix proposed"
    crashlog.guard("report: fix not asked", lambda: fixasked.apply(data, out_dir), 0, out_dir)
    from . import writes as writes_mod
    wdoc = crashlog.guard("report: writes", lambda: writes_mod.load(out_dir), None, out_dir)
    if wdoc:
        # every write call site: its candidate's outcome or why it has none (writes.json), and the roll-up in findings.json
        writes_mod.with_outcomes(wdoc, data.get("findings") or [])
        (out_dir / writes_mod.FILE).write_text(json.dumps(wdoc, indent=1, ensure_ascii=False, default=str))
        data["writes"] = writes_mod.summary_for_findings(wdoc)
        # a write site with no candidate says why (one reason, one next step), where coverage reads unanswered sites
        un = data.setdefault("outcomes", {}).setdefault("unanswered", [])
        have = {u.get("id") for u in un}
        un.extend({"id": r["site_id"], "state": "not_judged", "reason": r["reason"], "next_step": writes_mod.REASONS.get(r["reason"], "none"),
                   "kind": "write"} for r in wdoc.get("sites") or []
                  if r.get("reason") and r["reason"] != "write_same_as_another" and not r.get("finding") and r.get("site_id") not in have)
    from . import flagged, mattersfrom       # worth a look, not verified wins: first class beside the fixes (flagged.py)
    data["flagged"] = crashlog.guard("report: flagged", lambda: flagged.build(
        data, out_dir, (load_config(root).get("report") or {}).get("flagged_skip_dirs")), None, out_dir)
    from . import notmeasured   # what looks like a problem and no sandbox measured: one headline line (notmeasured.py)
    data["not_measured"] = crashlog.guard("report: not measured", lambda: notmeasured.build(
        data, out_dir, (load_config(root).get("report") or {}).get("flagged_skip_dirs")), None, out_dir)
    from . import showless      # show less, prove more: what is listed by default, one line of counts for the rest
    view = showless.mode_of(load_config(root).get("report"), show_all)
    data["default_view"] = crashlog.guard("report: default view", lambda: showless.build(data, adv, pats, view), None, out_dir)
    from . import scanparts     # the parts' counts after the review moved outcomes (scanparts.restate)
    crashlog.guard("report: parts", lambda: scanparts.restate(data), None, out_dir)
    crashlog.guard("report: questions", lambda: (mattersfrom.questions(data.get("findings") or [], mattersfrom.known_sizes(
        data.get("profile"), data.get("table_definitions")), out_dir), flagged.loop_questions(data["flagged"], out_dir)), None, out_dir)
    (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    # the judged share of the query and write sites, counted from the files just written
    if crashlog.guard("report: coverage", lambda: _repository_coverage(root, out_dir, data), False, out_dir):
        (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    sections = "".join(crashlog.guard(f"report: {n} section", fn, "", out_dir) for n, fn in (
        ("patterns", lambda: patterns_view.html_section(pats, detail)), ("scenarios", lambda: scenarios_view.html_section(scen)),
        ("advisor", lambda: advisor_view.html_section(adv, detail, showless.hides(data.get("default_view"), "advisor", view))), ("groups", lambda: groups_html),
        ("kinds", lambda: kinds_pipeline.report_html(out_dir, data, root))))
    page = crashlog.guard("report: page", lambda: report_mod.render_html(data, sections), None, out_dir)
    page = page or f"<!doctype html><html><body><main>{sections}</main></body></html>"
    missed = data.get("could_not_finish")
    data = _with_incomplete(out_dir, data)      # what failed while the page was made is named on it too
    if data.get("could_not_finish") != missed:
        (out_dir / "findings.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    (out_dir / "report.html").write_text(_incomplete_html(data, page).replace(
        "</main>", statedsizes.html_line(data.get("worth_sizes")) + "</main>", 1))      # how many tables had a real size; the ask
    from .apply.cli import decorate
    decorate(out_dir)      # plans written by `codecop apply` stay in the report
    table = Table(title="Findings", title_justify="left")
    for col in ("finding", "severity", "runs from", "location", "status", "best result"):
        table.add_column(col, overflow="fold")
    pending = []        # measured, the review did not reach it: not a finding (showgate.py), one count line below the table
    rest = 0
    for f in data["findings"]:
        if (f.get("kind") or "query") != "query":
            continue
        if (f.get("outcome") or {}).get("reason") == "measured_not_reviewed":
            pending.append(f["finding"])
            continue
        if view != "all" and showless.finding_why(f):     # the rest: findings.json, report.html, --all
            rest += 1
            continue
        colour = {"verified": "green", "rejected": "red", "failed": "red"}.get(f["status"], "yellow")
        table.add_row(f["finding"], f["severity"], _origin_label(f.get("origin")), f"{f['site']['file']}:{f['site']['line']}",
                      f"[{colour}]{report_mod.status_label(f)}[/{colour}]", f["summary"][:110])
    if table.row_count:     # the other kinds' findings are printed by _print_kinds and the lines below
        console.print(table)
    if rest:
        console.print(f"{rest} other statement(s) looked at with no proven fix or measured problem: in report.html, and here with --all", markup=False, highlight=False)
    if pending:
        console.print(f"{len(pending)} measured, not reviewed yet (not findings, not counted; listed in report.html): "
                      f"{', '.join(pending[:6])}{' …' if len(pending) > 6 else ''}", markup=False, highlight=False)
    from . import fixgroups
    fl_shown = showless.shown_flagged(data.get("flagged"), view)        # the rest: one line of counts (showless.py)
    if flagged.headline(fl_shown):
        console.print(f"[yellow]{flagged.headline(fl_shown)}[/yellow]", highlight=False)
        for i in fl_shown["items"][:5]:
            console.print(f"  {flagged.GROUP_WORDS[i['group']]:<29} {i['finding']} {i['file'].split('/')[-1]}:{i['line']}  "
                          f"{(i['estimate'] or i['evidence'])[:110]}", markup=False, highlight=False)
    if view == "all":
        for t in notmeasured.lines(data.get("not_measured"), limit=3):
            console.print(t, markup=False, highlight=False)
    else:
        for t in showless.likely_lines(showless.split_not_measured(data.get("not_measured"))[0]):    # apart: likely, not proven
            console.print(t, markup=False, highlight=False)
        if showless.line(data.get("default_view")):
            console.print(f"{showless.line(data['default_view'])}; all of it: {showless.all_hint()}", markup=False, highlight=False)
    fx = fixgroups.summary([f for f in data["findings"] if (f.get("kind") or "query") == "query"], data.get("engine") or "")
    hl = fixgroups.headline([f for f in data["findings"] if (f.get("kind") or "query") == "query"], data.get("table_suggestions"), data.get("engine") or "")
    if hl["fixes"]:
        # findings that share one fix count once (the same index, key, layout or rewrite); only proven findings count
        # (fixgroups.proof_state): a trade-off, reads verified with the insert side not measured or a Low value fix never do.
        # The index advisor's Fixed suggestions count too: the report header's one number (fixgroups.headline)
        console.print(f"[green]Verified: {fixgroups.words(hl['fixes'], hl['call_sites'])}[/green] ({hl['statement_fixes']} from statements, "
                      f"{hl['advisor_fixes']} from the index advisor; trade-offs, unmeasured insert sides and fixes too small to matter not counted).")
    from . import indexadd      # faster reads for write time and storage: their own count, never a verified fix
    for i, x in enumerate(indexadd.items([f for f in data["findings"] if (f.get("kind") or "query") == "query"], data.get("table_suggestions"))):
        if i == 0:
            console.print(f"[cyan]Indexes to add: {hl['indexes']}[/cyan] (verified faster reads; each costs write time and storage; not counted as fixes).")
        if i < 8:
            console.print(f"  {x['id']} {x['table']}: {indexadd.words(x)}", markup=False, highlight=False)
    wo = data.get("worth") or {}
    if any(wo.get(k) for k in ("negligible_gain", "already_indexed", "same_as_another", "rare_path")):
        # verified in the sandbox and taken out of Fixed (worth.py), said with the count so the drop is visible
        console.print(f"Nothing to fix (verified, not counted as fixes): {wo.get('negligible_gain', 0)} too small to matter at a plausible size · "
                      f"{wo.get('already_indexed', 0)} already has an index · {wo.get('same_as_another', 0)} covered by the same fix as another finding"
                      + (f" · {wo['rare_path']} rarely runs" if wo.get("rare_path") else "")
                      + (f" · {wo['index_ignores_other_filters']} doubtful (an index that ignores a joined filter)" if wo.get("index_ignores_other_filters") else ""))
        for g in fx["shared"][:5]:
            console.print(f"  {g['label']}: {g['text'][:120]}  ·  {len(g['sites'])} call sites", markup=False, highlight=False)
    from .kinds import correctness_bugs
    if correctness_bugs(data.get("kinds")):        # a wrong result measured: its own figure, never a verified fix
        console.print(f"[red]Correctness bugs: {correctness_bugs(data.get('kinds'))}[/red] (shown in the sandbox; counted apart from verified fixes).")
    from .kinds import SCALE, fails_at_scale
    if fails_at_scale(data.get("kinds")):          # refused past a size the sandbox reached: its own figure
        console.print(f"[red]{SCALE}: {fails_at_scale(data.get('kinds'))}[/red] (each breaks past the size it states; counted apart).")
    from .kinds import is_bug, is_scale
    from .likely import rare_label
    for f in [f for f in data.get("findings") or [] if is_bug(f) or is_scale(f)][:10]:
        site = f.get("site") or {}
        console.print(f"  {f.get('finding') or f.get('id')} {site.get('file', '')}:{site.get('line', '')}  {str(f.get('title') or '')[:110]}"
                      + (" [rare]" if rare_label(f) else ""),
                      markup=False, highlight=False)
    _print_kinds(data)
    _print_resources(data)
    o = data.get("outcomes") or {}
    if o.get("ranked"):
        states = o["states"]
        sc = report_mod.state_count
        ixq = int(o.get("fixed_index_suggestions") or 0)       # fixed by an added index: Indexes to add, not fixed
        console.print(f"{o['ranked']} ranked queries: [green]{sc(states['fixed'] - ixq, 'fixed')}[/green] · "
                      + (f"[cyan]{sc(ixq, 'index')}[/cyan] · " if ixq else "") + f"[red]{sc(states['blocked'], 'blocked')}[/red] · "
                      f"[yellow]{sc(states['not_judged'], 'not_judged')}[/yellow] · {sc(states['nothing_to_gain'], 'nothing_to_gain')}"
                      + (f". Held back most by: {', '.join(t['table'] for t in o['tables'][:3])}" if o.get("tables") else "") + ".")
        if o.get("fixed_on_unlike_data"):
            console.print(f"[yellow]{o['fixed_on_unlike_data']} of the {states['fixed']} fixed were measured on data that does not resemble "
                          "production[/yellow] (the sandbox's reads are off from production's): the fix holds, the size of the gain is not production's.")
    if pats and pats.get("patterns"):
        for line in patterns_view.summary_lines(pats, 3):
            console.print(line, highlight=False, markup=False, soft_wrap=True)
    if data.get("engine_version_note"):
        console.print(f"[bold yellow]{data['engine_version_note']}.[/bold yellow]")
    console.print(f"[dim]{data['evidence_label']}.[/dim]")
    for line in statedsizes.console_lines(data.get("worth_sizes")):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    bm = data.get("benchmark") or {}
    if bm.get("not_benchmarked") or bm.get("baseline_failed"):
        console.print(f"[yellow]{bm['benchmarked']} of {bm['candidates']} candidates were benchmarked; {bm['not_benchmarked']} were not "
                      f"(a table could not be built), {bm['baseline_failed']} baselines failed on the server.[/yellow]")
    console.print(f"Report: [bold]{out_dir / 'report.html'}[/bold]")


def _print_kinds(data: dict) -> None:
    """One line per other kind of finding: its call sites and findings by state, correctness harm counted apart, and how
    many are hot, warm, cold or not known (heat.py) with where that came from."""
    from . import fixgroups, kinds as kinds_mod
    nr = (data.get("parts") or {}).get("not_read") if isinstance(data.get("parts"), dict) else None
    if isinstance(nr, dict) and nr.get("line"):     # before any count: what was not read (scanparts.not_read)
        console.print(nr["line"], markup=False, highlight=False)
    mix =((data.get("heat") or {}).get("by_kind") or {})
    for name, k in (data.get("kinds") or {}).items():
        states = " · ".join(f"{n} read from code, not tested" if name in ("llm", "listed") and s == "not_judged" else fixgroups.state_count(n, s)
                            for s, n in (k.get("states") or {}).items() if n)     # model calls are flagged from the code by design
        wrong = sum(n for h, n in (k.get("harm") or {}).items() if h in ("correctness", "both"))
        by = k.get("wrong_by") if isinstance(k.get("wrong_by"), dict) else None     # by what they are (kinds.family_of)
        possible, good = int(k.get("possible") or 0), int(k.get("good_practice") or 0)
        console.print(f"{k.get('label') or name}: {fixgroups.plural(k.get('sites', 0), k.get('unit') or 'call site')}, {fixgroups.plural(k.get('findings', 0), 'finding')}"
                      + (f": {states}" if states else "")
                      + (f" ({(k.get('states') or {}).get('fixed', 0)} proven" + (f" · {possible} possible" if possible else "")
                         + (f" · {good} {fixgroups.GOOD_PRACTICE.lower()}" if good else "") + ")" if possible or good else "")
                      + ("".join(f"; {n} {kinds_mod.FAMILY_WORDS.get(fam) or kinds_mod.harm_words(name, 'correctness')}"
                                 for fam, n in by.items() if n) if by is not None else
                         f"; {wrong} {kinds_mod.harm_words(name, 'correctness')}" if wrong else "")
                      + (f"; {k['scale']} {kinds_mod.SCALE.lower()} (the size each breaks at is stated)" if k.get("scale") else "")
                      + (f"; {k['may_be_wrong']} {kinds_mod.MAY_BE_WRONG.lower()}, with what to check" if k.get("may_be_wrong") else "")
                      + (f"; {k['lower_value']} {kinds_mod.LOWER_VALUE.lower()}, listed last" if k.get("lower_value") else "")
                      + "".join(f"; {n} more in the {e} engine's report" for e, n in (k.get("elsewhere") or {}).items())
                      + (f"; {k['not_looked_at']}" if k.get("not_looked_at") else ""),
                      markup=False, highlight=False)
        h = mix.get(name)
        if h and h.get("findings"):
            console.print("  how often they run: " + " · ".join(f"{n} {lv}" for lv, n in h["levels"].items() if n)
                          + " (from " + ", ".join(f"{src} {n}" for src, n in h["sources"].items()) + ")", markup=False, highlight=False)


def _heat_facts(root: Path, out_dir: Path, inventory: dict | None = None):
    """What heat (heat.py) reads for this out dir: codecop.toml's [heat], the pulled workload, imported counts, stored answers.
    None when it cannot be read: the report is written without heat rather than not at all."""
    from . import heat as heat_mod, verdicts as verdicts_mod
    try:
        return heat_mod.load(out_dir, root=root, config=load_config(root), inventory=inventory, verdicts=verdicts_mod.Store(out_dir))
    except Exception as e:      # noqa: BLE001
        err.print(f"[yellow]heat: not worked out ({type(e).__name__}: {e}).[/yellow]")
        return None


def _print_resources(data: dict) -> None:
    """The resource profile of each finding whose change the sandbox profiled: one row per resource (resources_view.rows)."""
    from . import resources_view as rv
    shown = [f for f in data.get("findings") or [] if rv.best_variant(f)]
    if not shown:
        return
    table = Table(title="Resource profile (sandbox ratios for the change against today; production today)", title_justify="left")
    for col in ("finding", "resource", "production today", "sandbox: fix against today", "like production?"):
        table.add_column(col, overflow="fold")
    for f in shown:
        for i, r in enumerate(rv.rows(f, data.get("engine", ""))):
            sb = r.get("sandbox") or {}
            cell = (f"{rv.ratio(sb.get('ratio'))} ({sb.get('pair') or ''}" + (f"; {sb['runs']} runs, {rv.ratio(sb.get('low'))} to {rv.ratio(sb.get('high'))}"
                                                                    if sb.get("runs") and sb["runs"] > 1 else "") + ")") if sb.get("ratio") is not None \
                else (sb.get("pair") or r.get("sandbox_note") or "")
            grade = r.get("grade") if r.get("grade") not in (None, "unchecked") else ("not graded" if r["key"] in ("read", "cpu", "memory") else "")
            table.add_row(f["finding"] if i == 0 else "", r["resource"], " · ".join(r["production"]), cell, grade)
    console.print(table)


def _stage_time(times: dict, name: str, title: str, out_dir: Path, seconds: float) -> None:
    """Add a finished (or failed) stage's seconds to the scan's `times`; a bench stage also adds its sandbox phases
    (bench.json `timing`), one entry per pass."""
    key = "follow_up" if "follow up" in title else name
    times.setdefault("stages", {})
    times["stages"][key] = round(times["stages"].get(key, 0.0) + seconds, 1)
    if name in ("bench", "baseline", "measure_first"):
        try:
            t = json.loads((out_dir / "bench.json").read_text()).get("timing") or {}
        except (OSError, ValueError):
            t = {}
        if t.get("by_phase"):
            times.setdefault("bench_passes", []).append({"stage": key, "wall_s": round(seconds, 1), "by_phase": t["by_phase"],
                                                         **({"statements": t["statements"]} if t.get("statements") else {})})


def _where_time_went(times: dict, calls: list[dict], total_s: float) -> tuple[dict, str]:
    """The scan's time by stage, the agent's wall time (the union of its calls' intervals: calls side by side count once)
    and the sandbox's phases summed over the bench passes. Returns (the `timings` record, one line for the console)."""
    from datetime import datetime as _dt
    spans, by_step, slowest = [], {}, 0.0
    for c in calls or []:
        try:
            a = _dt.fromisoformat(str(c["at"]).replace("Z", "+00:00")).timestamp()
            d = float(c.get("duration_s") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        spans.append((a, a + d))
        slowest = max(slowest, d)
        s = by_step.setdefault(c.get("step") or "agent", {"calls": 0, "sum_s": 0.0})
        s["calls"] += 1
        s["sum_s"] = round(s["sum_s"] + d, 1)
    wall, cur = 0.0, None
    for a, b in sorted(spans):
        if cur is None or a > cur[1]:
            wall += (cur[1] - cur[0]) if cur else 0.0
            cur = [a, b]
        else:
            cur[1] = max(cur[1], b)
    wall += (cur[1] - cur[0]) if cur else 0.0
    summed = sum(b - a for a, b in spans)
    phases: dict = {}
    for p in times.get("bench_passes") or []:
        for k, v in (p.get("by_phase") or {}).items():
            phases[k] = round(phases.get(k, 0.0) + float(v.get("s") or 0), 1)
    stages = dict(times.get("stages") or {})
    # the bench stages' seconds hold the wait for the sandbox's turn (steps and engines side by side): counted apart
    waited = {k: round(float(v), 1) for k, v in (times.get("measure_waited") or {}).items() if v >= 0.05}
    sandbox_s = round(max(sum(v for k, v in stages.items() if k in ("bench", "follow_up", "baseline", "measure_first"))
                          - waited.get("bench", 0.0), 0.0), 1)
    record = {"total_s": round(total_s, 1), "stages": stages,
              "agent": {"wall_s": round(wall, 1), "calls": len(spans), "sum_s": round(summed, 1),
                        "at_a_time": round(summed / wall, 2) if wall else 0, "slowest_call_s": round(slowest, 1), "by_step": by_step},
              "sandbox": {"wall_s": sandbox_s, "by_phase": dict(sorted(phases.items(), key=lambda kv: -kv[1])),
                          "passes": times.get("bench_passes") or [], **({"waited_s": waited} if waited else {})}}
    other = max(total_s - wall - sandbox_s - sum(v for k, v in stages.items() if k in ("discover", "report")), 0.0)
    record["other_s"] = round(other, 1)
    top = ", ".join(f"{k.replace('_', ' ')} {v / 60:.1f}" for k, v in list(record["sandbox"]["by_phase"].items())[:4] if v >= 6)
    line = (f"Where the time went ({total_s / 60:.0f} min): sandbox {sandbox_s / 60:.1f} min" + (f" ({top})" if top else "")
            + (f", agent {wall / 60:.1f} min ({len(spans)} calls, {record['agent']['at_a_time']:g} at a time, slowest {slowest:.0f} s)" if spans else "")
            + (f", discover {stages['discover'] / 60:.1f} min" if stages.get("discover") else "")
            + (f", report {stages['report'] / 60:.1f} min" if stages.get("report") else "")
            + f", the rest {other / 60:.1f} min.")
    return record, line


STAGE_SKIPPED: dict[str, str] = {}      # stage -> why it returned without running (run_stage says "Skipped: ...")


def _stage_summary(name: str, out_dir: Path) -> tuple[str, dict]:
    """One line and a few counts for a finished stage, from the file it wrote. Counts and labels only."""
    if name == "bench" and not (out_dir / "bench.json").exists():
        return "Nothing to benchmark", {}         # a scan with nothing to plan: the bench returned without a sandbox
    data = json.loads((out_dir / f"{'inventory' if name == 'discover' else 'findings' if name == 'report' else name}.json").read_text())
    if name == "discover":
        s = data["summary"]
        origins = s.get("origins") or {}
        return f"{s['sites']:,} SQL sites in {s['files_scanned']:,} files", {
            "files_scanned": s["files_scanned"], "sites": s["sites"], "sites_in_tests": s["sites_in_tests"],
            "tables_defined": s["tables_defined"], "by_engine": s["by_engine"], "by_language": s["by_language"],
            "entry_points": origins.get("entry_points") or {}, "sites_with_entry_point": origins.get("sites_with_origin", 0)}
    if name == "rank":
        batches = data.get("batches") or []
        return f"{len(data['candidates'])} candidates from {len(data['shortlist'])} queries", {
            "depth": data.get("depth", "top"), "select_sites": data.get("select_sites", 0), "queries": len(data["shortlist"]),
            "batches": len(batches), "batches_done": sum(1 for b in batches if b["status"] == "done"),
            "candidates": len(data["candidates"]), "rejected": len(data["rejected"]),
            "table_definitions": len(data["table_definitions"]), "cost_usd": round(data["agent"].get("cost_usd") or 0, 4),
            "turns": data["agent"].get("turns", 0)}
    if name == "profile":
        return f"{len(data['tables'])} tables profiled", {
            "tables": len(data["tables"]), "cost_usd": round(data["agent"].get("cost_usd") or 0, 4), "turns": data["agent"].get("turns", 0)}
    if name == "bench":
        largest = data["scales"][-1]["findings"] if data["scales"] else []
        verdicts: dict[str, int] = {}
        for f in largest:
            for v in f["variants"]:
                verdicts[v["verdict"]] = verdicts.get(v["verdict"], 0) + 1
        from . import engines
        return f"{len(data['scales'])} scales on {engines.get(data.get('engine', 'clickhouse')).label} {data.get('server_version', '')}", {
            "scales": len(data["scales"]), "candidates": len(largest), "baselines_ok": sum(1 for f in largest if f["baseline"]["ok"]),
            "by_verdict": verdicts, "server_version": data.get("server_version", "")}
    statuses: dict[str, int] = {}
    for f in data["findings"]:
        statuses[f["status"]] = statuses.get(f["status"], 0) + 1
    cov = data.get("coverage") or {}
    counts = {"findings": len(data["findings"]), "by_status": statuses}
    if cov:
        counts["coverage"] = {"sites": cov["sites"]["found"], "non_test": cov["sites"]["non_test"],
                              "understood": cov["sites"]["understood"], "examined_sites": cov["examined_sites"]}
    return f"{len(data['findings'])} findings", counts


def _start_live(root: Path, out_dir: Path, engine: str, agent: str, resume: bool, upload: Optional[bool], scan_id: str = ""):
    """The run on the server this scan reports to, or None. Never raises: a scan works the same without it."""
    from . import client as api
    from .discover import git_info

    if not resume:
        live.forget_state(out_dir)      # a new scan is a new run
    if upload is False:
        return None
    url = api.server_url(None)
    token = api.load_token(url)
    if not token:
        if upload:
            err.print("[yellow]Not signed in: this scan is not reported.[/yellow] Run `codecop login` first.")
        return None
    settings = api.load_settings()
    if not upload and not api.has_consent(settings, url, root.name):
        if not sys.stdin.isatty():
            return None                 # nobody to ask: nothing is uploaded without consent
        console.print(f"[bold]This scan can report to {url} as it runs:[/bold]")
        for item in ("Progress while it runs: stage names, counts, table names, agent cost. No SQL text, no file paths.",
                     "At the end, what `codecop push` sends: repository name, branch and commit; every call site's file path, line, "
                     "function name and SQL text; table definitions; findings; the data profile.",
                     "With `codecop db pull` data: table row counts and sizes, measured executions and bytes read per call site. "
                     "Not the database's address, account, database names, definitions or query texts.",
                     "Not sent: source files, row data, connection strings, agent credentials."):
            console.print(f"  - {item}")
        if not typer.confirm("Upload this to your organisation's console? (asked once per repository)", default=False):
            return None
        api.record_consent(settings, url, root.name)
    c = api.Client(url, token)
    state = live.load_state(out_dir) if resume else None
    warn = lambda msg: err.print(f"[yellow]{msg}[/yellow]")   # noqa: E731
    if state and state.get("server") == url and state.get("project") == root.name and (state.get("job") or "") == live.current_job():
        return live.LiveRun(c, state["run_id"], url=state.get("url", ""), out_dir=out_dir,
                            state={**state, "scan_id": state.get("scan_id") or scan_id},
                            seq=int(state.get("next_seq") or 0), continued=True, log=warn)
    try:
        from .siblings import project_name
        run = c.create_run({"repo": {"name": root.name, **git_info(root)}, "project": project_name(root, load_config(root)), "engine": engine, "tool_version": __version__,
                            "agent": {"runner": agent}, "scan_id": scan_id, "heartbeat_s": live.HEARTBEAT_S},
                           api.org_setting(settings), timeout=live.POST_TIMEOUT_S)
    except api.ApiError as e:
        warn(f"Could not start a run on {url} ({e}). The scan continues without reporting.")
        return None
    console.print(f"Live status: [bold]{run.get('url', '')}[/bold]")
    return live.LiveRun(c, run["run_id"], url=run.get("url", ""), out_dir=out_dir,
                        state={"server": url, "project": root.name, "scan_id": scan_id, "job": live.current_job()}, log=warn)


def _upload_so_far(run, out_dir: Path) -> None:
    """The results so far, uploaded when the time budget is reached ([scan] upload_results_so_far): the bundle as the out dir
    holds it, sent as `status: running` with `results_so_far` (statements still to measure). The final upload replaces it.
    A server that does not take a running bundle refuses it: said, and the scan goes on."""
    from . import client as api
    try:
        bundle, _ = api.build_bundle(out_dir)
        bench_doc = json.loads((out_dir / "bench.json").read_text()) if (out_dir / "bench.json").exists() else {}
        tb = bench_doc.get("time_budget") or {}
        bundle["status"] = "running"
        # this session's money is not summarised yet: findings.json's agent_budget is the last scan's (in a hosted state
        # volume another job's run), so the page reads the live events until the final bundle
        bundle["agent"].pop("budget", None)
        bundle["agent"].pop("cost_usd", None)
        bundle["results_so_far"] = {"not_measured_yet": int(tb.get("not_measured_yet") or 0), "elapsed_s": tb.get("elapsed_s")}
        if api.find_forbidden(bundle):
            return
    except (api.ApiError, OSError, ValueError, KeyError) as e:
        err.print(f"[yellow]  The results so far were not uploaded ({e}); the final upload sends everything.[/yellow]")
        return

    def send() -> None:
        try:
            run.client.upload_bundle(run.run_id, bundle)
            console.print("  Results so far uploaded; the rest follows when it is measured.", markup=False, highlight=False)
        except (api.ApiError, OSError, ValueError, KeyError) as e:
            err.print(f"[yellow]  The results so far were not uploaded ({e}); the final upload sends everything.[/yellow]")
    # the bundle is read now (what is measured so far); it is sent beside the measuring, which goes on meanwhile; the
    # final upload waits for it (_upload_live), so the final bundle is the one that stays
    import threading
    t = threading.Thread(target=send, name="codecop-upload-so-far", daemon=True)
    SO_FAR_UPLOADS.append(t)
    t.start()


SO_FAR_UPLOADS: list = []      # threads sending a results-so-far bundle (_upload_so_far)


def _upload_live(run, out_dir: Path) -> None:
    """The final upload of a reported scan. A failure is a warning: the results are on disk and `codecop push` retries."""
    from . import client as api
    for t in SO_FAR_UPLOADS:
        t.join()                # a results-so-far upload still under way lands first; the final bundle replaces it
    SO_FAR_UPLOADS.clear()

    try:
        bundle, _ = api.build_bundle(out_dir)
        forbidden = api.find_forbidden(bundle)
        if forbidden:
            err.print(f"[yellow]Not uploaded:[/yellow] the run files contain {', '.join(forbidden[:5])}")
            return
        done = run.client.upload_bundle(run.run_id, bundle)
    except Exception as e:      # noqa: BLE001 -- the results are on disk whatever the upload did
        if not isinstance(e, (api.ApiError, OSError, ValueError)):
            e = f"{crashlog.reason_of(e)} (traceback: {crashlog.record(out_dir, 'upload', e)})"
        err.print(f"[yellow]Upload failed:[/yellow] {e}. The results are in {out_dir}; `codecop push` retries.")
        return
    console.print(f"Uploaded {done.get('findings', 0)} findings and {done.get('call_sites', 0):,} call sites.")
    for g in done.get("unread_libraries") or []:
        console.print(f"  [yellow]{g.get('said')}[/yellow]")
    for g in done.get("patched") or []:
        console.print(f"  {g.get('said')}", markup=False, highlight=False)
    console.print(f"Dashboard: [bold]{done.get('url') or run.url}[/bold]")


@app.command()
@crashlog.watched
def scan(
    path: Path = typer.Argument(Path("."), help="Repository to scan."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory for the stage files. Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: Optional[str] = typer.Option(None, "--engine", help="`auto` (every engine of the repository with SELECT sites; the default, "
                                         "`[scan] engine` in codecop.toml), clickhouse, postgres, sqlite or a comma list. More than one "
                                         "engine writes each engine's files to <out>/<engine>/."),
    engine_version: Optional[str] = typer.Option(None, "--engine-version", help="A version, or per engine: postgres=17,clickhouse=25.8"),
    budget: Optional[str] = typer.Option(None, "--budget", help="The run budget, every paid step, in US dollars at API rates (on a plan "
                                         "login: usage), or `none`. Default: budget_usd under [agent] in codecop.toml, else 50 (pr_budget_usd, "
                                         "else 5, with --changed-since). Typing it is consent: no question."),
    no_agent: bool = typer.Option(False, "--no-agent", help="Free look: rules, the advisor and the sandbox proof of rule variants. Nothing "
                                  "is asked; every item the agent would judge is listed as not asked yet, with its estimate."),
    plan_only: bool = typer.Option(False, "--plan", "--dry-run", help="Print the plan and the estimate and stop. Spends nothing."),
    review_profile: bool = typer.Option(False, "--review-profile", help="Pause after the data profile so you can edit profile.json "
                                        "before the sandbox data is generated."),
    fresh: bool = typer.Option(False, "--fresh", help="Ask the agent again about everything (stored answers are replaced, never deleted)."),
    fresh_only: Optional[str] = typer.Option(None, "--fresh-only", metavar="REF|PATH,...", help="Ask again only about these, comma "
                                             "separated: a finding (Q-014, O-003), a call-site id (a statement or a loop member), a scan "
                                             "group (G-003), or a path (app/api: every statement, loop member and production statement "
                                             "whose file is under it). Everything else keeps its stored answer; the new answer replaces "
                                             "the old one (never deleted from the ledger). `--fresh` alone: everything."),
    include_tooling: bool = typer.Option(False, "--include-tooling", help="Also judge scripts and tooling (left out by default, like "
                                         "tests and migrations)."),
    agent: str = typer.Option(DEFAULT_AGENT, "--agent", help="The coding agent to run: claude (anthropic), bedrock or codex (openai). "
                              "Default: CODECOP_AGENT, then [agent] provider, then claude."),
    model: Optional[str] = typer.Option(None, "--model", help="best, balanced, fast, or a model id. Default: CODECOP_MODEL, then [agent] model, then best."),
    include: list[str] = typer.Option([], "--path", help="Only scan this sub-path. Repeatable."),
    max_rows: int = typer.Option(2_000_000, "--max-rows"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Never ask: over the budget, spend the budget in value order."),
    offline: bool = typer.Option(False, "--offline", help="Discover only: no agent, no sandbox, nothing sent."),
    upload: Optional[bool] = typer.Option(None, "--upload/--no-upload", help="Report this scan to your organisation's console as it runs and "
                                          "upload the results. Default: yes when signed in and you agreed for this repository."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Read the real database read-only first (`codecop db pull`): real table "
                                            "definitions and sizes, and the real workload to order the work by. Catalog and query log only."),
    db_hours: int = typer.Option(24, "--db-hours", help="With --env-file: the workload window in hours."),
    changed_since: Optional[str] = typer.Option(None, "--changed-since", metavar="REF", help="For a pull request: judge only the call sites "
                                                "in files changed since the merge base with REF, or reached from functions changed "
                                                "since then. Discover still reads the whole repository. A partial scan: never uploaded."),
    scan_id: Optional[str] = typer.Option(None, "--scan-id", hidden=True, help="Set by a multi-engine scan for each of its engines."),
    # deprecated: kept one release so scripts keep working; none is needed for a complete result
    top: int = typer.Option(10, "--top", hidden=True),
    shortlist_size: int = typer.Option(40, "--shortlist", hidden=True),
    depth: Optional[str] = typer.Option(None, "--depth", hidden=True),
    max_budget: Optional[float] = typer.Option(None, "--max-budget-usd", hidden=True, help="Deprecated name of --budget."),
    concurrency: Optional[int] = typer.Option(None, "--concurrency", hidden=True, help="Default: [agent] concurrency in codecop.toml, 6."),
    resume: bool = typer.Option(False, "--resume", hidden=True, help="Skip stages whose output file exists. Agent answers are always reused."),
    time_budget: Optional[float] = typer.Option(None, "--time-budget", metavar="MIN", help="Minutes after which the report is written "
                                                "with what is measured so far, hottest statements first (0: none). Default: "
                                                "time_budget_min under [scan] in codecop.toml, 10. What is left is then measured "
                                                "(after_time_budget \"continue\", the default) or left for --continue (\"stop\")."),
    continue_: bool = typer.Option(False, "--continue", help="Go on with the last scan of this out dir: what it measured and the "
                                   "answers it paid for are kept; only what is not measured yet runs."),
    top_up: bool = typer.Option(False, "--top-up", help="Spend --budget on what the last scan of this out dir left for its "
                                "budget: entry points no hunt read, statements not asked, leads not proven or reviewed, a pass "
                                "skipped. Stored answers are reused; nothing is paid twice (budget_short.json lists the parts)."),
    area: Optional[str] = typer.Option(None, "--area", metavar="N|PATH|wins", help="One step of the size plan (`--plan` lists "
                                       "them): an area by its number (1 = busiest) or path, or `wins` (the measured gains' "
                                       "reviews). Continues the last scan of the out dir; stored answers reused. Default "
                                       "budget: the step's estimate, its high end."),
    skip_discover: bool = typer.Option(False, "--skip-discover", hidden=True, help="Set by a multi-engine scan: discover ran once for all."),
    over_choice: Optional[str] = typer.Option(None, "--over-choice", hidden=True, help="Set by a multi-engine scan: the answer the "
                                              "first engine got to the over-budget question (budget, all, none)."),
    budget_basis: Optional[str] = typer.Option(None, "--budget-basis", hidden=True, help="Set by a multi-engine scan: where its budget came from."),
    only: Optional[str] = typer.Option(None, "--only", metavar="KIND,...", help="Run only these kinds of finding: query (the database "
                                       "pipeline) and the other kinds (docs/kinds.md). Default: every kind on by default."),
    skip: Optional[str] = typer.Option(None, "--skip", metavar="KIND,...", help="Leave these kinds of finding out (query, ...)."),
    llm_agent: bool = typer.Option(False, "--llm-agent", help="Model calls: also ask the agent what static code could not settle "
                                   "(off by default; `[kinds.llm] agent_on = true` in codecop.toml does the same)."),
    parts: Optional[str] = typer.Option(None, "--parts", metavar="PART,...", help="database (database queries: proven on the "
                                        "database sandbox), code (code issues: proven without a database), frontend (the ui "
                                        "kind: rendered in the render sandbox); both = database,code (the default, `[scan] "
                                        "parts` changes it), all = every part. --only/--skip narrow it further. The report keeps the other part's results "
                                        "of an earlier scan of the same --out, marked as such."),
    exec_level: Optional[str] = typer.Option(None, "--exec-level", metavar="LEVEL", help="replay | snippets | functions: how far "
                                             "a proof may run repository code (only in the exec container). Default: your config, "
                                             "else snippets; the repository's codecop.toml can only lower it (`codecop exec level`)."),
    project: Optional[str] = typer.Option(None, "--project", help="The project this repository uploads to (it may hold several "
                                          "repositories). Default: name under [project] in codecop.toml, else the directory name."),
    sibling: list[Path] = typer.Option([], "--sibling", help="Another repository of the project, read for its table definitions "
                                       "(discovery only, its code never runs). Repeatable; [project] repos in codecop.toml too."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Read every file again: discovery does not use or keep what it read "
                                  "from unchanged files in earlier scans (the same as CODECOP_FILE_CACHE=off)."),
) -> None:
    """Run the full pipeline under one budget: discover, measure, plan, ask, prove, follow up, report.

    Everything rules cannot judge (statements, production statements that need variants, scenario variants, loops,
    scan groups, join statements, table sizes) is asked in value order: with a pull, the share of database reads;
    without one, request paths and recurring work first, then the rest of the app and job code. One question only, on a
    terminal, when the estimate is above the budget. A statement answered before is never paid for again.

    \b
    Settings under the agent table of codecop.toml (defaults in brackets):
    budget_usd [50]          one ceiling for the whole run, est. at API rates ("none": no ceiling)
    confirm_above_usd [100]  a budget above this, from settings, is confirmed once per repository
    pr_budget_usd [5]        the budget of a --changed-since scan (with no --budget: the least it gets)
    pr_budget_scale [true], pr_budget_cap_usd [15]: a --changed-since scan with no --budget gets what its plan says
                             reading the whole change once and one proof need, at least pr_budget_usd, at most the cap
    concurrency [6], call_timeout_s [1800], min_call_usd [0.5], turn_usd [0.15] (held per call past the cap it is given)
    items_per_call           rank 40, observed 20, scenario 20 (loops: [loops] agent_sites_per_call 12, agent_rounds 3;
                             groups: [groupbench] agent_groups_per_call 8)
    limit_retries [6], limit_backoff_s [30], limit_backoff_max_s [600]: a 429 or 529 from the agent is backed off and
                             asked again, and fewer calls run at a time; usage_limit_wait_max_s [1800]: a used-up plan
                             window that resets within this is waited for, else nothing more is asked (said apart from the
                             budget; the next scan continues, nothing paid twice)
    cost_per_item_usd_low / _high [0.03 / 0.06], cost_per_table_usd_low / _high [0.05 / 0.25]: the first-run priors;
                             after the first calls the repository's own ledger (agent_ledger.json) decides

    \b
    Under [scan]: engine ["auto": every engine of the repository], auto_min_sites [1], auto_embedded [true: SQLite too],
    default_engine ["": statements with no engine take the engine of the tables they read, else the repository's],
    whole_repo_usd [40]: above it (the whole repository's upper estimate) a repository is large and its budget goes
    busiest area first, one whole area at a time (`--plan` lists the steps, `--area N` runs one), area_min_entry_points [20].
    ask ["flagged": the model is asked only about statements the free pass flags or could not measure; "all": every one].
    Under [baseline] (the free pass before any agent call: every valid SELECT planned on the sandbox schema, then one
    baseline each with the rules' and advisors' variants): enabled [true], scales ["0.1"], runs [1], fit_rounds [1],
    max_statements [0: all], limit_value [100], include_tooling [true]. Under [rank]: depth ["app"], shortlist_size.
    """
    global LIVE, LOCALITY_PULL, POOL
    root, out_dir = _stage_dir(path, out)
    import os as _os
    if isinstance(project, str) and project.strip():
        _os.environ["CODECOP_PROJECT"] = project.strip()
    if isinstance(sibling, list) and sibling:
        _os.environ["CODECOP_SIBLINGS"] = _os.pathsep.join(str(p) for p in sibling)
    if no_cache is True:
        from . import filecache as _filecache
        _os.environ[_filecache.ENV] = "off"     # discovery runs in its own process: it inherits the switch
    if llm_agent is True:
        _os.environ["CODECOP_LLM_AGENT"] = "1"      # load_config: [kinds.llm] agent_on, in this process and the engines'
    if isinstance(exec_level, str) and exec_level.strip():
        from .exec import LEVELS as _exec_levels
        if exec_level.strip() not in _exec_levels:
            err.print(f"[red]--exec-level:[/red] one of {', '.join(_exec_levels)}")
            raise typer.Exit(2)
        import os as _os
        _os.environ["CODECOP_EXEC_LEVEL"], _os.environ["CODECOP_EXEC_LEVEL_BY"] = exec_level.strip(), "--exec-level"
    from .multi import scan_settings as _scan_settings
    scan_cfg = _scan_settings(load_config(root).get("scan"))
    engine = engine.strip() if isinstance(engine, str) and engine.strip() else str(scan_cfg["engine"] or "auto")
    global TOP_UP, AREA
    TOP_UP = top_up is True
    AREA = area.strip() if isinstance(area, str) and area.strip() else None
    if AREA and (out_dir / "inventory.json").exists():
        TOP_UP = True           # a step of the size plan continues the last scan: stored answers and reads are kept
        if budget is None and max_budget is None and not (isinstance(scan_id, str) and scan_id):
            from . import sizescan
            budget = sizescan.area_budget(root, out_dir, AREA, load_config(root), console)
    if continue_ is True or TOP_UP:
        resume = True           # finished stages, the bench checkpoint and the stored answers are kept
    if resume is not True and fresh is not True and not fresh_only and not changed_since and offline is not True and plan_only is not True \
            and not (isinstance(scan_id, str) and scan_id):
        # the same command again after a run that stopped: finished stages and stored answers are reused, a bench that did
        # not finish keeps what it measured, and only the missing work runs (--fresh starts over)
        why = _unfinished_run(out_dir)
        if why:
            console.print(f"[yellow]The last scan of {out_dir} did not finish[/yellow] ({why}): resuming; finished stages are reused. "
                          "--fresh starts over.", highlight=False)
            resume = True
    changed_since = changed_since.strip() if isinstance(changed_since, str) and changed_since.strip() else None
    scan_id = scan_id if isinstance(scan_id, str) and scan_id else None
    # the pull is part of this scan only because --env-file was given: then (and only then) the advisor's candidates are
    # counted on production too, after `advise` (db_pull.locality, on by default; false: never)
    LOCALITY_PULL = env_file if isinstance(env_file, Path) and not offline else None
    from . import kinds as kinds_mod
    only = only if isinstance(only, str) else None
    skip = skip if isinstance(skip, str) else None
    try:
        selected = kinds_mod.selection(only, skip, load_config(root).get("kinds"))
    except kinds_mod.ContractError as e:
        err.print(f"[red]--only / --skip:[/red] {e}")
        raise typer.Exit(2)
    from . import scanparts     # --parts database|code: the kinds and hunt passes of the parts (scanparts.py)
    try:
        parts = scanparts.parse(parts if isinstance(parts, str) else None)
    except scanparts.PartsError as e:
        err.print(f"[red]--parts:[/red] {e}")
        raise typer.Exit(2)
    if parts is None and not only and scanparts.default(load_config(root)) != scanparts.DEFAULT:
        parts = scanparts.default(load_config(root))     # `[scan] parts` of codecop.toml, as if given with --parts
    if parts and not only:      # a part named runs its kinds that are off by default (the frontend part's ui), unless disabled
        kcfg = load_config(root).get("kinds") or {}
        selected = list(selected) + [k.name for k in kinds_mod.all_kinds() if not k.default_on and not k.hidden
                                     and k.name not in selected and scanparts.part_of_kind(k.name) in parts
                                     and (kcfg.get(k.name) or {}).get("enabled", True) is not False
                                     and k.name not in kinds_mod.parse_list(skip)]
    selected = scanparts.kinds_of(selected, parts, named=bool(only))
    scanparts.activate(parts)
    if parts and not selected:
        err.print(f"[red]--parts {','.join(parts)}:[/red] --only/--skip leave no kind of this part to run.")
        raise typer.Exit(2)
    if isinstance(env_file, Path) and not offline and not (resume and (out_dir / "db_catalog.json").exists()):
        from .dbcli import pull as db_pull
        console.rule("[bold]real database (read-only)[/bold]", align="left")
        db_pull(path=path, env_file=env_file, out=out_dir, engine=None, connection=[], maps=[], database=[],
                hours=db_hours if isinstance(db_hours, int) else 24, top=500, max_log_rows=20_000_000, workload=True, plans=False,
                sample=False, sample_rows=1_000_000, sample_table=[], partition_detail=None, spread=None, dry_run=False,
                tls_no_verify=False, tls_ca_file=None, locality=False, locality_only=False)
    from . import bench as _bench_t, benchorder
    owns_deadline = _bench_t.DEADLINE is None
    if owns_deadline and offline is not True and plan_only is not True:
        # one time budget for the whole scan, every engine (a multi-engine scan's engines are forked from here)
        minutes = time_budget if isinstance(time_budget, (int, float)) and not isinstance(time_budget, bool) else scan_cfg["time_budget_min"]
        _bench_t.DEADLINE = benchorder.Deadline.after(minutes, str(scan_cfg["after_time_budget"]))
    opts = dict(top=top, shortlist_size=shortlist_size, agent=agent, model=model, max_rows=max_rows, max_budget=max_budget, yes=yes,
                depth=depth, concurrency=concurrency, upload=upload, changed_since=changed_since, budget=budget,
                no_agent=no_agent is True, plan_only=plan_only is True, review_profile=review_profile is True, fresh=fresh is True,
                fresh_only=fresh_only if isinstance(fresh_only, str) else None, include_tooling=include_tooling is True,
                over_choice=over_choice if isinstance(over_choice, str) and over_choice else None,
                budget_basis=budget_basis if isinstance(budget_basis, str) and budget_basis else None,
                kinds=selected, top_up=TOP_UP, area=AREA)
    if engine.strip().lower() == "auto" or "," in engine:
        # one full scan per engine, each in <out>/<engine>/ with its own live run, all under the one budget: the budget above
        # confirm_above_usd is confirmed once here (per repository), and the over-budget question is asked once, by the first
        # engine; every later engine spends what is left with the same answer
        from .multi import scan_engines
        typed, value, where = _budget_of(root, budget, max_budget, changed=bool(changed_since))
        if not (offline or plan_only):
            value, where = _confirm_budget(root, typed, value, where, yes=yes is True)
        from . import prbudget      # a pull request's budget scales with its change (decided by the engine that reads it)
        prbudget.RULE = prbudget.rule(_agent_cfg(root), typed=typed, changed=bool(changed_since)) \
            if value is not None and no_agent is not True else None
        _pr_rule_line(prbudget.RULE)
        opts.update(budget="none" if value is None else f"{value:.4f}", max_budget=None, budget_basis=where)
        opts.pop("kinds")
        opts.update(only=",".join(selected), skip=None, scan_settings=load_config(root).get("scan"),
                    parts=",".join(parts) if parts else None)
        if not (offline or plan_only):
            scanparts.record(out_dir, selected, parts, live.load_scan_id(out_dir) if resume else "", carry=not changed_since)
        state: dict = {"choice": None}

        def one_engine(**kw):
            global SCAN_CHOICE
            SCAN_CHOICE = None
            try:
                return scan(**{**kw, "over_choice": state["choice"] or kw.get("over_choice")})
            finally:
                state["choice"] = state["choice"] or SCAN_CHOICE
        # side by side ([scan] engines_side_by_side): one gate and one budget for every engine's process (budget.Pool);
        # a --review-profile pause or a --plan stays one engine after the other
        if scan_cfg["engines_side_by_side"] and not (offline or plan_only is True or review_profile is True):
            from . import budget as budget_mod
            POOL = budget_mod.Pool(value, concurrency if isinstance(concurrency, int) and concurrency > 0
                                   else _agent_cfg(root)["concurrency"])
        try:
            scan_engines(one_engine, discover, path=path, out=out, out_dir=out_dir, engine=engine, engine_version=engine_version,
                         include=include, resume=resume, offline=offline, console=console, options=opts, pool=POOL)
        finally:
            POOL = None
            if owns_deadline:
                _bench_t.DEADLINE = None
        if not offline:
            from . import sizescan
            sizescan.summary(root, out_dir, path, load_config(root), console, err)
        return None
    # One id per scan: a resumed scan keeps its own, an engine of a multi-engine scan is handed the shared one.
    scan_id = scan_id or (live.load_scan_id(out_dir) if resume else "") or live.new_scan_id()
    live.save_scan_id(out_dir, scan_id)
    if not (offline or plan_only):
        scanparts.record(out_dir, selected, parts, scan_id, carry=not changed_since)  # parts.json: the parts asked, each part's last scan kept
    if not resume:
        from . import flips as flips_mod
        flips_mod.keep_previous(out_dir)        # the last scan's verdicts: a win that flips on the same data stays cautious
    if changed_since:
        if upload:
            err.print("[yellow]--changed-since scans only what the change touches and is not uploaded:[/yellow] the console "
                      "would take a partial run for the project's latest. `codecop ci compare` reads the base branch instead.")
        upload = False
    run = None if offline or plan_only is True else _start_live(root, out_dir, engine, agent, resume, upload, scan_id)
    LIVE = run or live.NullRun()
    try:
        try:
            finished = _scan(path, out, out_dir, engine=engine, engine_version=engine_version, include=include, resume=resume is True,
                             offline=offline is True, scan_id=scan_id, skip_discover=skip_discover is True, **opts)
            if finished:
                from . import testdata as testdata_ok
                testdata_ok.succeeded()     # the kept sandbox may be sealed as the saved test data
        except (typer.Exit, KeyboardInterrupt):
            raise
        except Exception as e:      # noqa: BLE001 -- outside any stage: the traceback is kept and the report made from what exists
            finished = _scan_crashed(path, out, out_dir, e, kinds=opts.get("kinds"))
    finally:
        LIVE.close()
        LIVE = live.NullRun()
        from . import bench as bench_mod_, changed as changed_mod
        changed_mod.clear()
        bench_mod_.keep_sandbox(False)      # the sandbox the scan's benches shared: stopped, its container and volume removed
        if owns_deadline:
            bench_mod_.DEADLINE = None
        from . import testdata as testdata_end
        testdata_end.end()
    if run is not None and finished:
        _upload_live(run, out_dir)
    if skip_discover is not True:       # an engine of a multi-engine scan: multi.py prints the whole repository's line
        _print_coverage(out_dir)
    if not offline and skip_discover is not True:      # an engine of a multi-engine scan: the scan says it once, at its end
        from . import sizescan     # the size plan with each step's state (sizeplan.py)
        sizescan.summary(root, out_dir, path, load_config(root), console, err)


def _print_coverage(out_dir: Path) -> None:
    """The compact coverage line at the end of a single-engine scan (as multi.py prints for several engines)."""
    from . import coverage as coverage_mod
    try:
        cov = (json.loads((out_dir / "findings.json").read_text()).get("coverage") or {}).get("repository")
    except (OSError, ValueError, AttributeError):
        return
    if isinstance(cov, dict) and cov.get("sites") is not None:
        line = coverage_mod.scan_line(cov)
        console.print(f"{line[:1].upper()}{line[1:]}; detail: codecop coverage {out_dir}", markup=False, highlight=False)
        from rich.markup import escape
        from . import coverage_parts     # what failed, said plainly (the scan still exits 0 when it produced results)
        for f in coverage_parts.lines(cov):
            console.print(f"[{'yellow' if f.startswith('Run budget') else 'red'}]{escape(f)}[/]", highlight=False, soft_wrap=True)


def _head_commit(root: Path) -> str:
    """The checked-out commit, for the saved test data's record; "" outside a git checkout."""
    try:
        from .changed import _git
        return _git(root, "rev-parse", "HEAD").strip()
    except Exception:       # noqa: BLE001
        return ""


def _scan_crashed(path: Path, out: Optional[Path], out_dir: Path, e: Exception, kinds=None) -> bool:
    """A scan that died outside any stage: the traceback goes to errors.log, the step is named as could not finish, and
    the report is made from the stage files that exist. True when it was (a warning); else ends non-zero (INCOMPLETE)."""
    where = crashlog.record(out_dir, "scan", e)
    crashlog.mark(out_dir, "scan", crashlog.reason_of(e))
    err.print(f"[red]The scan could not finish:[/red] {crashlog.reason_of(e)}" + (f" (traceback: {where})" if where else ""))
    if (out_dir / "inventory.json").exists():
        try:
            console.rule("[bold]7/7 report (of what finished)[/bold]", align="left")
            report(path=path, out=out, kinds=",".join(kinds) if isinstance(kinds, (list, tuple)) else None)
            if (out_dir / "findings.json").exists():
                err.print("[yellow]The report covers what finished: the scan ends with a warning.[/yellow]")
                return True
        except typer.Exit:
            pass
        except Exception as e2:      # noqa: BLE001
            where = crashlog.record(out_dir, "7/7 report", e2)
            crashlog.mark(out_dir, "report", crashlog.reason_of(e2))
            err.print(f"[red]  the report could not be made either:[/red] {crashlog.reason_of(e2)}" + (f" (traceback: {where})" if where else ""))
    raise typer.Exit(INCOMPLETE)


LOCALITY_PULL: Optional[Path] = None      # the env file of the pull a scan was given (scan sets it): the only way scan counts


def _locality_stage(path: Path, out: Optional[Path], out_dir: Path, env_file: Path) -> None:
    """In a scan given a pull: the ClickHouse advisor's candidates (`codecop advise`), then each counted on production by
    aggregates (`codecop db pull --locality-only`, read-only, inside the db_pull.locality_* budgets). Off with
    db_pull.locality = false. The bench and the report read db_locality.json."""
    from . import realdb
    root = path.resolve()
    if not realdb.pull_settings(realdb.load_toml_db(root)).get("locality"):
        console.print("  db_pull.locality is false: not counted.", highlight=False)
        return
    if not (out_dir / "db_catalog.json").exists():
        return
    advise(path=path, out=out, fmt="table", limit=5, engine="clickhouse")
    from .dbcli import pull as db_pull
    db_pull(path=path, env_file=env_file, out=out_dir, engine="clickhouse", connection=[], maps=[], database=[], hours=24, top=500,
            max_log_rows=20_000_000, workload=False, plans=False, sample=False, sample_rows=1_000_000, sample_table=[], partition_detail=None,
            spread=None, dry_run=False, tls_no_verify=False, tls_ca_file=None, locality=True, locality_only=True)


def _bench_findings(out_dir: Path) -> dict[str, dict]:
    """finding -> {baseline_bytes, ok, wins, verdicts} at the largest scale of bench.json."""
    try:
        data = json.loads((out_dir / "bench.json").read_text())
    except (OSError, ValueError):
        return {}
    scales = data.get("scales") or []
    out = {}
    for f in (scales[-1].get("findings") or []) if scales else []:
        b = f.get("baseline") or {}
        verdicts = [v.get("verdict") for v in f.get("variants") or []]
        out[f.get("finding")] = {"ok": bool(b.get("ok")), "baseline_bytes": b.get("read_bytes"), "wins": verdicts.count("win"),
                                 "verdicts": verdicts}
    return out


def _sandbox_set_aside(root: Path, out_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """With a pull, after the free measurements: ({call-site id: why}, {call-site id: measured line}). A statement whose
    production form (observed.json) or scenario statement the sandbox already fixed by rule, or measured as cheap with
    nothing to gain, leaves the agent's queue; the others carry what was measured into the prompt."""
    from . import rank as rank_mod
    measured = _bench_findings(out_dir)
    if not measured:
        return {}, {}
    floor = float(rank_mod.rank_settings(load_config(root).get("rank"))["cheap_max_bytes_per_run"])
    site_of: dict[str, str] = {}
    for name in (OBSERVED_FILE, SCENARIOS_FILE):
        try:
            doc = json.loads((out_dir / name).read_text())
        except (OSError, ValueError):
            continue
        for c in (doc.get("candidates") or []) + (doc.get("runnable") or []):
            if c.get("finding") and (c.get("id") or (c.get("site") or {}).get("site_id")):
                site_of[c["finding"]] = c.get("id") or c["site"]["site_id"]
    from . import baseline as baseline_mod
    sites_of: dict[str, list[str]] = {f: [s] for f, s in site_of.items()}
    for e in (baseline_mod.load(out_dir) or {}).get("statements") or []:
        if e.get("finding") and e.get("site_ids"):
            sites_of[e["finding"]] = [str(x) for x in e["site_ids"]]
    aside, notes = {}, {}
    global SCAN_CHEAP_SMALL
    SCAN_CHEAP_SMALL = set()
    # "cheap at the baseline's small scale" is not "cheap in production": no table has its production size before the
    # profile, so such a statement stays in the agent's queue, asked after the others while the budget lasts (and its
    # tables are then sized by the profile). `[scan] set_aside_cheap_at_small_scale = true` sets them aside as before.
    drop_cheap = bool((load_config(root).get("scan") or {}).get("set_aside_cheap_at_small_scale", False))
    for finding, m in measured.items():
        sids = sites_of.get(finding)
        if not sids or not m["ok"]:
            continue
        base = baseline_mod.is_baseline(finding)
        what = "the code's statement" if base else "the production form"
        for sid in sids:
            if m["wins"]:
                aside[sid] = f"fixed by rule in the sandbox ({finding})"
            elif m.get("baseline_bytes") is not None and float(m["baseline_bytes"]) <= floor and "win" not in m["verdicts"] \
                    and (m["verdicts"] or base):
                if drop_cheap:
                    aside[sid] = f"measured cheap in the sandbox ({finding}: {float(m['baseline_bytes']):,.0f} bytes a run), nothing to gain"
                else:
                    SCAN_CHEAP_SMALL.add(sid)
                    notes[sid] = (f"sandbox (free, before any agent call): {what} {finding} read {float(m['baseline_bytes']):,.0f} bytes a run "
                                  "at the baseline pass's small scale (cheap there; production sizes are not known yet)")
            else:
                notes[sid] = (f"sandbox (free, before any agent call): {what} {finding} read {float(m['baseline_bytes'] or 0):,.0f} "
                              f"bytes a run; rule variants: {', '.join(v for v in m['verdicts'] if v) or 'none'}")
    _ask_flagged(root, out_dir, aside, notes)
    return aside, notes


def _ask_flagged(root: Path, out_dir: Path, aside: dict, notes: dict) -> None:
    """`[scan] ask = "flagged"` (askflags.py): a statement the free pass measured with no flag is not asked about; the flags
    of the others go into their prompt. ask_flags.json says what was measured, flagged, left out. "all" changes nothing."""
    from . import askflags, multi
    scan_cfg = multi.scan_settings(load_config(root).get("scan"))
    if askflags.mode_of(scan_cfg) != "flagged":
        (out_dir / askflags.FILE).unlink(missing_ok=True)       # an earlier flagged scan's flags do not describe this one
        return
    try:
        doc = askflags.compute(out_dir, scan_cfg=scan_cfg)
    except Exception as e:      # noqa: BLE001 -- no flags: every statement is asked, as with "all"
        err.print(f"[yellow]  ask = flagged: the flags could not be computed ({type(e).__name__}: {e}); every statement is asked.[/yellow]")
        return
    left = askflags.leave_out(doc, list(doc.get("sites") or {}))
    for sid, why in left.items():
        aside.setdefault(sid, why)
    for sid, got in (doc.get("sites") or {}).items():
        if got["state"] == "flagged" and sid not in aside:
            notes[sid] = ((notes.get(sid) or "") + f"\nflagged by the free measurement: {', '.join(got['flags'])}").strip()
    askflags.save(out_dir, doc, {"left_out": len(left)})
    console.print(f"  [bold]ask = flagged:[/bold] {askflags.line(doc)}; {len(left):,} call sites not asked (measured, nothing flagged).",
                  highlight=False)


def _loops_todo(root: Path, out_dir: Path, engine: str, fresh=False, version: str | None = None) -> tuple[dict | None, list]:
    """(the loop plan, the (pattern, member) pairs the agent would be asked about), planned exactly as `codecop patterns
    --agent-variants` and `codecop bench` plan them (_loops_plan): rules first, then a question per member call site."""
    try:
        plan = _loops_plan(root, out_dir, engine, fresh=fresh, version=version, quiet=True)
    except typer.Exit:
        return None, []
    return (plan, plan["todo"]) if plan else (None, [])


def _groups_todo(root: Path, out_dir: Path, fresh=False, version: str | None = None) -> tuple[dict | None, list]:
    try:
        plan = _groups_plan(root, out_dir, fresh=fresh, version=version, quiet=True)
    except typer.Exit:
        return None, []
    return (plan, plan["todo"]) if plan else (None, [])


def _profile_rank(root: Path, out_dir: Path, rank_data: dict, per_table: int = 3) -> dict:
    """rank.json as the profile sees it: with the table definitions of every statement the run ranks (the baseline pass's
    statements too, not only the agent's candidates), so each table a ranked statement reads gets a production size,
    and a few of those statements per added table (`per_table`) for the agent to read the table's use from."""
    try:
        aug, _, _ = _with_baseline(root, out_dir, rank_data, None, rank_data.get("engine"), save=False)
    except Exception:       # noqa: BLE001 -- the agent's candidates alone, as before, rather than no profile
        return rank_data
    have = {d["name"] for d in rank_data.get("table_definitions") or []}
    extra = [d for d in (aug or {}).get("table_definitions") or [] if d.get("name") not in have]
    if not extra:
        return rank_data
    names = {d["name"] for d in extra}
    known = {c.get("finding") for c in rank_data.get("candidates") or []}
    per: Counter = Counter()
    more = []
    for c in (aug or {}).get("candidates") or []:
        ts = set(c.get("tables") or []) & names
        if c.get("finding") in known or not ts or all(per[t] >= per_table for t in ts):
            continue
        more.append(c)
        per.update(ts)
    err.print(f"[dim]  table sizes: {len(extra)} more table(s) read by ranked statements ({', '.join(sorted(names))})[/dim]")
    return {**rank_data, "table_definitions": list(rank_data.get("table_definitions") or []) + extra,
            "candidates": list(rank_data.get("candidates") or []) + more}


def _profile_tables_todo(out_dir: Path, plan) -> tuple[int, bool]:
    """(tables the profile step would describe, whether that is an upper bound). From rank.json's candidates when the
    rank ran; before it, the tables of the queries to ask about, at the share of queries that become candidates."""
    prof = json.loads((out_dir / "profile.json").read_text()) if (out_dir / "profile.json").exists() else None
    have = {t["name"].split(".")[-1].lower() for t in (prof or {}).get("tables") or [] if t.get("basis") != "catalog, no agent"}
    rank_path = out_dir / "rank.json"
    if rank_path.exists():
        try:
            rank_data = json.loads(rank_path.read_text())
        except ValueError:
            rank_data = {}
        names = {d["name"].split(".")[-1].lower() for d in rank_data.get("table_definitions") or []} - have
        if plan is None or not plan.items:
            return len(names), False
    tables = {t.split(".")[-1].lower() for c in (plan.items if plan else []) for t in c.get("tables") or []} - have
    return (-(-len(tables) * 3 // 10) if tables else 0), True


def _measured_excess(out_dir: Path, inv: dict) -> None:
    """Each call site the free baseline pass measured gets `measured_excess`: rows it read beyond twice the rows it returned
    (its cost over the floor), so a repository with no production heat asks the agent about its costliest statements first."""
    try:
        base = json.loads((out_dir / "baseline.json").read_text())
        outcomes = json.loads((out_dir / "bench.json").read_text()).get("outcomes") or {}
    except (OSError, ValueError):
        return
    excess: dict[str, int] = {}
    measured: dict[str, dict] = {}
    for st in base.get("statements") or []:
        ev = (outcomes.get(st.get("finding") or "") or {}).get("evidence") or {}
        if ev.get("read_rows") is None:
            continue
        x = int(ev.get("read_rows") or 0) - 2 * int(ev.get("result_rows") or 0)
        for sid in st.get("site_ids") or []:
            excess[sid] = max(excess.get(sid, x), x)
            # the rank prompt quotes it: a rejection for cheapness must cite what was measured at the largest scale
            measured[sid] = {k: ev.get(k) for k in ("read_rows", "read_bytes", "result_rows") if ev.get(k) is not None}
    from . import shapes as shapes_mod
    shape_notes: dict[str, list[str]] = {}
    for p in (shapes_mod.load(out_dir) or {}).get("plans") or []:
        o = p.get("outcome") or {}
        if p.get("site_id") and o.get("state") in ("fixed", "blocked", "nothing_to_gain"):
            words = shapes_mod.REASONS.get(o.get("reason"), ("", o.get("reason"), ""))[1]
            shape_notes.setdefault(p["site_id"], []).append(f"{p.get('rule')}: {words}" + (f" ({(p.get('result') or {}).get('summary')})"
                                                                                       if (p.get("result") or {}).get("summary") else ""))
    from . import askflags      # ask = "flagged": the rules each site's statement tripped, quoted in its question
    flagged = {sid: got["flags"] for sid, got in ((askflags._load(out_dir / askflags.FILE) or {}).get("sites") or {}).items()
               if got.get("state") == "flagged"}
    for s in inv.get("call_sites") or []:
        if s.get("id") in flagged:
            s["ask_flags"] = flagged[s["id"]]
        if s.get("id") in excess:
            s["measured_excess"] = excess[s["id"]]
            s["measured_baseline"] = measured[s["id"]]
        if s.get("id") in shape_notes:
            s["shape_notes"] = shape_notes[s["id"]][:3]


def _measured_problems(out_dir: Path) -> set[str]:
    """Statements the first look measured as a problem with no variant (blocked, on a real table definition)."""
    try:
        outcomes = json.loads((out_dir / "bench.json").read_text()).get("outcomes") or {}
    except (OSError, ValueError, AttributeError):
        return set()
    labels = {k for k, o in outcomes.items() if isinstance(o, dict) and o.get("state") == "blocked"
              and o.get("reason") in ("no_variant_proposed", "fix_not_asked")}
    try:        # the baseline pass's labels (B-...) name its statements; the queue asks by call site id
        stmts = json.loads((out_dir / "baseline.json").read_text()).get("statements") or []
    except (OSError, ValueError, AttributeError):
        stmts = []
    out = set(labels)
    for s in stmts:
        if isinstance(s, dict) and s.get("finding") in labels:
            out |= {str(x) for x in s.get("site_ids") or []}
    return out


def _agent_queue(root: Path, out_dir: Path, engine: str, version: str, *, depth: str, include: list[str], fresh, estimator,
                 cfg: dict, set_aside: dict | None = None, sandbox_notes: dict | None = None) -> dict:
    """Everything rules cannot judge, as one deduplicated queue of budget.item()s, and what was left out free (answered
    before, set aside by rule or by the sandbox). Local, no agent, no network."""
    from . import budget as budget_mod, changed as changed_mod, rank as rank_mod, scenario_agent
    inv_path = out_dir / "inventory.json"
    inv = json.loads(inv_path.read_text())
    inv_s = _with_join_notes(root, out_dir, changed_mod.restrict(inv), engine)
    facts = _facts(out_dir, engine)
    _measured_excess(out_dir, inv_s)
    try:
        rs = rank_mod.rank_settings(load_config(root).get("rank"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    plan = rank_mod.plan(inv_s, engine, depth=depth, paths=include or None, batch_size=cfg["items_per_call"]["rank"], facts=facts,
                         max_sql_chars=rs["max_sql_chars"], skip_settings=rs)
    rank_mod.prepare_cache(plan, inv_s, out_dir, engine_version=version, facts=facts, fresh=fresh, full_inventory=changed_mod.restrict(inv))
    aside = []
    if set_aside:
        keep = [c for c in plan.items if c["id"] not in set_aside]
        aside = [{"id": c["id"], "why": set_aside[c["id"]]} for c in plan.items if c["id"] in set_aside]
        plan.batches = rank_mod.value_batches(keep, plan.batch_size) if plan.depth != "top" else ([keep] if keep else [])
    items = []
    problems = _measured_problems(out_dir)
    for c in plan.items:
        m = c.get("measured") or {}
        items.append(budget_mod.item("statement", c["id"], label=f"{c['file']}:{c['line']}", file=c["file"], line=c["line"],
                                     share=float(m.get("share_of_read_bytes") or 0) or None, path=bool(c.get("on_path")), score=c.get("score", 0),
                                     low=c["id"] in SCAN_CHEAP_SMALL))
        if c["id"] in problems:
            items[-1]["problem"] = True     # measured, no fix asked yet: its fix is among the first things bought
    rank_path = out_dir / "rank.json"
    rank_data = json.loads(rank_path.read_text()) if rank_path.exists() else None
    from . import assemble as assemble_mod
    sites_now = {s["id"]: s for s in inv.get("call_sites") or [] if s.get("id")}
    for sid in assemble_mod.todo(rank_data, inv, asked_again=False):
        if set_aside and sid in set_aside:
            continue        # ask = flagged: a variant of its family was measured with nothing flagged (askflags.py)
        s = sites_now.get(sid) or {}
        # set aside as built at run time by an earlier rank: written out from its builder by the assembled pass (assemble.py)
        items.append(budget_mod.item("assembled", sid, label=f"{s.get('file', '')}:{s.get('line', 0)}", file=s.get("file", ""),
                                     line=s.get("line", 0), path=any(o.get("kind") in rank_mod.PATH_KINDS for o in s.get("origins") or [])))
    obs = None
    try:
        obs = _observed_stage(root, out_dir, rank_data, engine)
    except typer.Exit:
        obs = None
    from . import observed as observed_mod
    answers = _answers(out_dir, engine, version)
    reused = {"observed_variant": 0, "scenario_variant": 0, "loop": 0, "group": 0}
    for c in (obs or {}).get("candidates") or []:
        if c.get("variants_asked"):
            continue
        site = c.get("site") or {}
        if answers.get(observed_mod.variants_answer_key(c, answers, engine), fresh, ref=c["finding"], file=site.get("file") or ""):
            reused["observed_variant"] += 1      # answered before, for this text on these table definitions
            continue
        items.append(budget_mod.item("observed_variant", c["finding"], label=f"{c['finding']} {site.get('file', '')}:{site.get('line', 0)}",
                                     file=site.get("file", ""), line=site.get("line", 0),
                                     share=float((c.get("observed") or {}).get("share_of_read_bytes") or 0) or None,
                                     path=any(o.get("kind") in rank_mod.PATH_KINDS for o in site.get("origins") or [])))
    scen = None
    if (out_dir / SCENARIOS_FILE).exists() or obs is not None:
        try:
            scen = _scenarios_stage(root, out_dir, rank_data, obs, engine)
        except typer.Exit:
            scen = None
    shares = {c["finding"]: float((c.get("observed") or {}).get("share_of_read_bytes") or 0) for c in (obs or {}).get("candidates") or []}
    for s in scenario_agent.statements_for(scen or {}, rank_data, obs) if scen else []:
        if answers.get(scenario_agent.answer_key(s, answers, engine), fresh, ref=s["finding"], file=(s.get("site") or {}).get("file") or ""):
            reused["scenario_variant"] += 1
            continue
        items.append(budget_mod.item("scenario_variant", s["finding"], label=f"{s['finding']} {(s.get('site') or {}).get('file', '')}",
                                     file=(s.get("site") or {}).get("file", ""), line=(s.get("site") or {}).get("line", 0),
                                     share=shares.get(s["finding"]) or None))
    # loop members and scan groups: one item per member call site and per group, asked in calls of several (value order),
    # planned as the bench runs them (rules first on the repository's schema and the pulled catalog)
    try:
        lplan, loops = _loops_todo(root, out_dir, engine, fresh, version)
        pat_share = {p["fingerprint"]: float((p.get("measured") or {}).get("share_of_read_bytes") or 0)
                     for p in ((lplan or {}).get("patterns") or {}).get("patterns") or []}
        reused["loop"] = ((lplan or {}).get("sync") or {}).get("restored", 0)
        for e, m in loops:
            if not changed_mod.keeps(m["site_id"]):
                continue        # --changed-since: a loop member the change does not reach is not asked on its money
            items.append(budget_mod.item("loop", m["site_id"], label=f"{e.get('id') or e['fingerprint']} {m.get('file', '')}:{m.get('line', 0)} ({m['ask']})",
                                         file=m.get("file", ""), line=m.get("line", 0), path=True, share=pat_share.get(e["fingerprint"]) or None,
                                         why=f"loop member, asked for its {m['ask']}" if not pat_share.get(e["fingerprint"]) else ""))
        gplan, groups_todo = _groups_todo(root, out_dir, fresh, version)
        reused["group"] = ((gplan or {}).get("sync") or {}).get("restored", 0)
        for g in groups_todo:
            if changed_mod.ACTIVE is not None and not any(changed_mod.keeps(s) for m in g.get("members") or [] for s in m.get("site_ids") or []):
                continue        # --changed-since: a group none of whose statements the change reaches
            items.append(budget_mod.item("group", g["id"], label=f"{g['id']} {g.get('table', '')}", units=int(g.get("runnable_members") or 1),
                                         path=True, share=float((g.get("measured") or {}).get("share_of_read_bytes") or 0) or None))
    except Exception as e:      # noqa: BLE001 -- a loop or group plan that cannot be made is said, never a failed scan
        err.print(f"[yellow]  the loop and group questions could not be planned ({type(e).__name__}: {e}); they are not asked in this run.[/yellow]")
    if (obs or {}).get("candidates"):
        try:
            from . import profile as profile_mod
            prof = json.loads((out_dir / "profile.json").read_text()) if (out_dir / "profile.json").exists() else None
            want = profile_mod.observed_plan(obs, prof, facts, engine, version)["tables"]
        except Exception:
            want = []
        if want:
            items.append(budget_mod.item("table_profile", "observed", label=f"{len(want)} tables of statements production ran",
                                         units=len(want), group="profile_observed"))
    tables, upper = _profile_tables_todo(out_dir, plan)
    if tables:
        items.append(budget_mod.item("table_profile", "profile", label=f"{'up to ' if upper else ''}{tables} tables", units=tables, group="profile"))
    areas = rank_mod.group_areas(inv)[:80]
    stored = (rank_mod._read_json(out_dir / rank_mod.AREAS_FILE, {}) or {}).get("areas") or {}
    # the code areas are asked inside the rank step: with no statement to rank they are never asked
    if areas and (fresh is True or any(a["path"] not in stored for a in areas)) and not any(a.get("basis") == "agent" for a in inv.get("areas") or []) \
            and _has_selects(out_dir, engine):
        items.append(budget_mod.item("areas", "areas", label=f"{len(areas)} code areas", group="areas"))
    if sandbox_notes:
        for c in plan.items:
            if c["id"] in sandbox_notes:
                c["measured_text"] = ((c.get("measured_text") or "") + "\n" + sandbox_notes[c["id"]]).strip()
    est = plan.skip_estimate()
    return {"items": items, "plan": plan, "answered_before": len(plan.cached) + sum(reused.values()),
            "answered_before_by_kind": {"statement": len(plan.cached), **reused}, "sandbox_set_aside": aside,
            "set_aside": {"items": est["skipped_by_rule"] + len(aside),
                          "codes": {**est["skipped_codes"], **({"sandbox": len(aside)} if aside else {})}},
            "pulled": bool(facts and facts.site_load(engine))}


def _retarget_sites(out_dir: Path, engine: str) -> None:
    """A single engine typed for the scan takes the statements an ORM of several dialects writes, and the statements
    that got the repository's engine only because nothing of their own decided (retarget.py)."""
    from . import retarget
    path = out_dir / "inventory.json"
    try:
        inv = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    moved = retarget.retarget(inv, engine)
    if not moved["moved"]:
        return
    path.write_text(json.dumps(inv, indent=1, ensure_ascii=False))
    was = ", ".join(f"{n:,} from {e}" for e, n in sorted(moved["from"].items(), key=lambda x: -x[1]))
    console.print(f"  [bold]--engine {engine}:[/bold] {moved['moved']:,} sites moved to {engine} ({was}): {moved['orm']:,} written by an "
                  f"ORM of several dialects, {moved['project']:,} with no engine of their own. SQL that names its engine stays.")


def _scan(path: Path, out: Optional[Path], out_dir: Path, *, engine, engine_version, include, resume, offline, scan_id: str = "",
          changed_since: str | None = None, skip_discover: bool = False, top=10, shortlist_size=40, agent=DEFAULT_AGENT, model=None,
          max_rows=2_000_000, max_budget=None, yes=False, depth=None, concurrency=None, upload=None, budget=None, no_agent=False,
          plan_only=False, review_profile=False, fresh=False, fresh_only=None, include_tooling=False, over_choice=None,
          budget_basis=None, kinds=None, top_up=False, area=None) -> bool:
    """The stages, each reported as started and finished (or failed). True when the run reached the report. `kinds`: the
    kinds of finding to run (kinds.selection): `query` is the database pipeline; None runs every kind on by default."""
    global RUN, REVIEWER
    from . import budget as budget_mod, stages as stages_mod, verdicts as verdicts_mod
    from . import kinds as kinds_mod
    from .kinds import pipeline as kinds_pipeline
    kinds = list(kinds) if isinstance(kinds, (list, tuple)) else kinds_mod.selection(None, None, load_config(path.resolve()).get("kinds"))
    query_on = kinds_mod.QUERY in kinds
    other_kinds = [n for n in kinds if n != kinds_mod.QUERY]
    from . import scanparts     # the report also keeps a part an earlier scan of this out dir ran (--parts)
    report_kinds = ",".join(scanparts.report_kinds(out_dir, kinds))
    global REPORT_SO_FAR

    def report_so_far() -> None:
        """The time budget is reached in a bench, or a proof follows the first look: the report of what is measured so far
        (written again at the end)."""
        console.rule("[bold]report so far[/bold]", align="left")
        try:
            report(path=path, out=out, kinds=report_kinds)
        except typer.Exit:
            pass
        console.print(f"  Report so far: {out_dir / 'report.html'} (written again when the rest is measured)", markup=False, highlight=False)
        if _scan_cfg_of(root).get("upload_results_so_far") and isinstance(LIVE, live.LiveRun):
            _upload_so_far(LIVE, out_dir)
    REPORT_SO_FAR = report_so_far
    began = time.monotonic()
    MEASURE_WAITED.clear()
    stage_times: dict = {}          # stage -> seconds, and each bench pass's sandbox phases (timings.json, "where the time went")
    root = path.resolve()
    crashlog.start(out_dir)
    _event("run", "started", "resumed" if LIVE.continued else "started", "Scan resumed" if LIVE.continued else "Scan started",
           {"tool_version": __version__, "engine": engine, "resume": resume, **({"scan_id": scan_id} if scan_id else {})})

    def run_stage(name: str, title: str, file: str, call, again: bool = False) -> None:
        # `again`: a stage that asks what the plan chose (a top-up's questions): run on a resume too, stored answers reused
        if resume and not again and (out_dir / f"{file}.json").exists() and not _is_partial(out_dir / f"{file}.json"):
            if not LIVE.continued:      # a run created by this --resume: say what was already on disk
                label, counts = _stage_summary(name, out_dir)
                _event(name, "finished", "finished", label, {**counts, "from_disk": True})
            return
        console.rule(f"[bold]{title}[/bold]", align="left")
        started = time.monotonic()
        _event(name, "started", "started", title.split(" ", 1)[1].capitalize())

        def failed(label: str, **counts) -> None:
            _event(name, "failed", "failed", label, {**counts, "duration_s": round(time.monotonic() - started, 1)})
            _event("run", "failed", "failed", f"Stopped in the {name} stage", {"stage": name})
            # What `codecop push` reads to tell a run that stopped here from one whose later stages were never asked for.
            try:
                marker.write_text(json.dumps({"stage": name, "engine": engine, "error": f"{label} in the {name} stage.", **counts,
                                              "at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}))
            except OSError:
                pass

        marker = out_dir / "failure.json"
        try:
            marker.unlink(missing_ok=True)        # a stage that is run again is not a failure until it fails again
        except OSError:
            pass

        def could_not(reason: str, code) -> None:
            if name in stages_mod.REQUIRED:
                failed("Stage failed" if code is not None else "Stage crashed", **({"exit_code": code} if code is not None else {}))
                return
            # every stage but discover (stages.py): the scan goes on to the report with what the other stages finished
            _event(name, "failed", "failed", "Could not finish", {"reason": reason, "duration_s": round(time.monotonic() - started, 1)})
            err.print(f"[yellow]  {title} could not finish ({reason}); the scan continues with what it has.[/yellow]")
        try:
            finished = stages_mod.run(name, call, out_dir=out_dir, title=title.split(" ", 1)[1] if " " in title else title,
                                      on_fail=could_not)
        except KeyboardInterrupt:
            failed("Interrupted")
            raise
        finally:
            _stage_time(stage_times, name, title, out_dir, time.monotonic() - started)
        if finished and not (out_dir / f"{file}.json").exists():
            # a stage that returned without its file did not run (e.g. table sizes not started for budget): said, not an error
            why = STAGE_SKIPPED.pop(name, "") or "not run"
            _event(name, "finished", "skipped", f"Skipped: {why}", {"skipped": why, "duration_s": round(time.monotonic() - started, 1)})
        elif finished:
            label, counts = _stage_summary(name, out_dir)
            _event(name, "finished", "finished", label, {**counts, "duration_s": round(time.monotonic() - started, 1)})

    def step(call) -> None:
        """A paid extra inside the scan: its failure (or the budget) never stops the run; what it has is kept."""
        stages_mod.run("agent step", call, out_dir=out_dir, on_fail=lambda reason, code: err.print(
            f"[yellow]  that step stopped ({reason}); the scan continues with what it has.[/yellow]", highlight=False))

    errors = stages_mod.check_settings(load_config(root))
    if errors:
        # every setting a stage reads, refused before anything runs or is spent (stages.py), not halfway through the scan
        for e in errors:
            err.print(f"[red]codecop.toml {e}[/red]", highlight=False)
        raise typer.Exit(2)
    stages_mod.start(out_dir)
    if not skip_discover:
        run_stage("discover", "1/7 discover", "inventory",
                  lambda: discover(path=path, out=out, fmt="table", engine=engine, include=include, limit=10,
                                   default_engine=None, max_file_bytes=None, kinds=",".join(kinds)))
        _retarget_sites(out_dir, engine)
    if not (resume and (out_dir / "patterns.json").exists()):
        # how queries are called: static (and measured, when a database was pulled), no agent, seconds
        from . import patterns_view
        console.rule("[bold]patterns[/bold]", align="left")
        pats = _patterns_stage(path.resolve(), out_dir)
        if pats is not None:
            for line in patterns_view.summary_lines(pats, 3):
                console.print(line, highlight=False, markup=False, soft_wrap=True)
            s = pats["summary"]
            _event("discover", "progress", "patterns", f"{s['patterns']} call patterns",
                   {"patterns": s["patterns"], "by_kind": s["by_kind"], "by_confidence": s["by_confidence"],
                    "code_verified": s["code_verified"], "loops": s["loops"]})
    if offline:
        return False
    if changed_since:
        from . import changed as changed_mod
        try:
            scope = changed_mod.activate(path.resolve(), json.loads((out_dir / "inventory.json").read_text()), changed_since, include)
        except changed_mod.ChangedError as e:
            err.print(f"[red]--changed-since {changed_since}:[/red] {e}")
            _event("run", "failed", "failed", "Could not read the change", {"stage": "rank"})
            raise typer.Exit(2)
        console.print(f"[bold]Changed since {changed_since}[/bold] (merge base {scope['base'][:10]}): {changed_mod.describe(scope)}.")
        if resume and (out_dir / "rank.json").exists() and changed_mod.scope_of(out_dir) is None:
            err.print(f"[red]{out_dir / 'rank.json'} is from a full scan.[/red] Use another --out for a --changed-since scan.")
            raise typer.Exit(2)
    from . import changed as scope_mod
    scope_mod.record(out_dir)       # scope.json: a scan with no rank stage (--no-agent) still says what it was scoped to
    from . import hunt as hunt_scope_st, huntscope
    try:
        hunt_scope = huntscope.record(root, out_dir, hunt_scope_st.settings_of(load_config(root)))
    except ValueError:
        hunt_scope = huntscope.record(root, out_dir, {})
    if hunt_scope is not None and not no_agent:
        console.print(f"  {huntscope.describe(hunt_scope)}", markup=False, highlight=False)

    # ---- the budget, the plan and the one question ----------------------------------------------------------------
    cfg = _agent_cfg(root)
    from . import groupbench as _gb, loopbench as _lb
    cfg["items_per_call"] = {**cfg["items_per_call"], "loops": int(_lb.settings_of(load_config(root).get("loops"))["agent_sites_per_call"]),
                             "groups": int(_gb.settings_of(load_config(root).get("groupbench"))["agent_groups_per_call"])}
    # which statements the agent may be asked about: `[rank] depth` (top | paths | app | all), not a fixed cap; the baseline
    # pass measures every valid SELECT whatever it is, so the depth only orders and bounds the paid questions
    rank_cfg = load_config(root).get("rank") or {}
    typed_flags = (isinstance(depth, str) and bool(depth)) or (isinstance(top, int) and top != 10) \
        or (isinstance(shortlist_size, int) and shortlist_size != 40) or isinstance(max_budget, (int, float))
    depth = depth if isinstance(depth, str) and depth else ("all" if include_tooling else str(rank_cfg.get("depth") or "app"))
    if not (isinstance(shortlist_size, int) and shortlist_size != 40) and isinstance(rank_cfg.get("shortlist_size"), int):
        shortlist_size = int(rank_cfg["shortlist_size"])
    if typed_flags:
        err.print("[yellow]  --depth, --top, --shortlist and --max-budget-usd are deprecated on scan: one --budget covers every paid "
                  "step, and every query of app and job code is judged in value order.[/yellow]")
    concurrency = concurrency if isinstance(concurrency, int) and concurrency > 0 else cfg["concurrency"]
    typed, budget_usd, where = _budget_of(root, budget, max_budget, changed=bool(changed_since))
    from . import prbudget
    if not budget_basis:                # one engine: its own rule (a multi-engine scan's is set before its engines start)
        prbudget.RULE = prbudget.rule(cfg, typed=typed, changed=bool(changed_since)) \
            if budget_usd is not None and not no_agent else None
        _pr_rule_line(prbudget.RULE)
    if budget_basis:
        where = budget_basis            # a multi-engine scan's: confirmed there, once for the repository
    fresh_spec = verdicts_mod.parse_fresh(fresh_only) if fresh_only else (True if fresh else False)
    ask_ok = budget_mod.interactive() and not yes
    if not plan_only:
        budget_usd, where = _confirm_budget(root, typed, budget_usd, where, yes=yes)
    inv = json.loads((out_dir / "inventory.json").read_text())
    if not plan_only:      # the scan page's parts and first time-left range (livescan.py)
        from . import sceptic as _sc_on
        livescan.configure(load_config(root))
        livescan.scan_shape(out_dir, kinds, engine, budget_usd, budget_basis, no_agent, _sc_on.settings_of(load_config(root))["enabled"])
    from . import engines as engines_mod
    # the version the plan is made for (no runtime needed); the rank stage checks the sandbox exists before anything is paid
    requested, source = _target_version(root, inv, engine, engine_version)
    version = engines_mod.get(engine).resolve_version(requested, source)["version"] or ""
    facts = _facts(out_dir, engine)
    pulled = bool(facts and facts.site_load(engine))
    if LOCALITY_PULL is not None and engine == "clickhouse" and not plan_only and not (resume and (out_dir / "db_locality.json").exists()):
        console.rule("[bold]locality: the advisor's candidates counted on production (read-only)[/bold]", align="left")
        step(lambda: _locality_stage(path, out, out_dir, LOCALITY_PULL))
    # a scan that asks nothing: a kind whose verifier has a sandbox of its own (transaction) starts now, beside the first look,
    # instead of after every bench of the scan (it needs no answer and no bench result)
    early_kinds = _early_kinds(root, other_kinds) if no_agent and not plan_only and _scan_cfg_of(root).get("steps_side_by_side") else []
    early_lane = _lane(lambda: _kind_stages(root, out_dir, early_kinds, {}, False, True, fresh_spec, agent, model), True) \
        if early_kinds else None
    measured_first = False
    if not plan_only and query_on and (load_config(root).get("bench") or {}).get("keep_sandbox_between_passes") is not False:
        # one sandbox for every bench of this scan (the free measurements, the proof of the answers, the follow-up): a table
        # loaded with the same definition, profile and rows is not loaded again (bench.load_tables)
        from . import bench as bench_keep
        bench_keep.keep_sandbox(True)
        bench_keep.KEPT["log"] = lambda msg: console.print(msg, highlight=False)
        # saved test data (testdata.py): the kept sandbox starts on a copy of the saved database and is sealed at the end
        from . import testdata as testdata_mod
        testdata_mod.begin(out_dir, scan_id=scan_id or "", commit=_head_commit(root), settings=load_config(root).get("testdata"),
                           seal=None if testdata_mod.mode() == "hosted" else not changed_since)
    from . import baseline as baseline_mod
    bcfg = baseline_mod.settings_of(load_config(root).get("baseline"))
    base_on = query_on and _baseline_engine(root, out_dir, None, engine) is not None
    if (pulled or base_on) and not plan_only and query_on:
        # Measure first: the baseline pass (every valid SELECT of the engine, planned on the sandbox schema, then measured
        # at the small scale), the statements production ran, rule variants and the advisors' suggestions, free, before any
        # agent call. What the sandbox fixed or found cheap leaves the queue; the rest carries what it measured.
        def first() -> None:
            bench(path=path, out=out, max_rows=bcfg["max_rows"] if base_on else max_rows, scales=bcfg["scales"] if base_on else "0.1,1",
                  runs=bcfg["runs"] if base_on else 3, realism=",".join(bench_mod_realism()),
                  fit_rounds=bcfg["fit_rounds"] if base_on else 1, engine_version=engine_version, fail_empty=False, engine=engine)
        if not (resume and (out_dir / "bench.json").exists() and not _is_partial(out_dir / "bench.json")):
            console.rule(f"[bold]2/7 {'baseline pass: plan and measure every SELECT' if base_on else 'measure first'} (free)[/bold]",
                         align="left")
            started_first = time.monotonic()
            try:
                measured_first = stages_mod.run("baseline" if base_on else "measure_first", first, out_dir=out_dir,
                                                title="baseline pass") and (out_dir / "bench.json").exists()
            finally:
                _stage_time(stage_times, "baseline" if base_on else "measure_first", "baseline pass", out_dir,
                            time.monotonic() - started_first)
    if not plan_only:       # the set-aside, the queue of every kind and the plan: minutes on a large repository
        livescan.start("database" if query_on else "code", "plan", "Planning what to check")
    aside, notes = _sandbox_set_aside(root, out_dir) if measured_first else ({}, {})
    if not measured_first and query_on and (out_dir / "bench.json").exists():
        _ask_flagged(root, out_dir, aside, notes)       # --plan and --resume: an earlier free pass's measurement prices the flagged order
    global SCAN_SET_ASIDE
    SCAN_SET_ASIDE = set(aside)
    estimator = budget_mod.Estimator(cfg, budget_mod.load_ledger(out_dir), out_dir)
    if AREA and not no_agent:
        from . import sizescan      # `--area N`: the step's area first, so every pick below is this step's (sizeplan.py)
        try:
            sizescan.early_scope(root, out_dir, inv, AREA, load_config(root))
        except sizescan.NoSuchArea as e:
            err.print(f"[red]--area {AREA}:[/red] {e}")
            raise typer.Exit(2)
    if query_on:
        queue = _agent_queue(root, out_dir, engine, version, depth=depth, include=include, fresh=fresh_spec, estimator=estimator, cfg=cfg,
                             set_aside=aside, sandbox_notes=notes)
    else:
        queue = {"items": [], "answered_before": 0, "sandbox_set_aside": [], "set_aside": {"items": 0, "codes": {}}}
    # the other kinds' questions (kinds/): the same queue, the same budget, in the same value order
    # a multi-engine scan: the kinds that do not depend on the engine run once, in the first engine (sharedkinds.py)
    from . import sharedkinds
    own_kinds, taken_kinds = sharedkinds.split(other_kinds)
    queue["items"] += kinds_pipeline.queue_items(root, out_dir, inv, own_kinds, load_config(root).get("kinds"),
                                                 verdicts=verdicts_mod.Store(out_dir), fresh=fresh_spec,
                                                 log=lambda t: err.print(f"[yellow]  {t}[/yellow]"))
    if not no_agent and (not sharedkinds.active() or sharedkinds.owner()):
        from . import hunt as hunt_mod      # the hunt's one call (hunt.py): its leads are measured first
        try:
            from . import prover as prover_mod      # then a replica of each lead no verifier measures (prover.py)
            from . import sizeplan as _sp     # a pull request's change (or an area): the passes it needs
            hunt_st = _sp.hunt_settings(out_dir, hunt_mod.settings_of(load_config(root)), cfg)
            if huntscope.runs(out_dir, kinds, "hunt"):     # the kinds chosen, and on a pull request a change with code
                queue["items"] += hunt_mod.queue_items(out_dir, hunt_st, top_up=TOP_UP) + prover_mod.queue_items(out_dir, hunt_st)
            from . import generalhunt, generalprove     # the general pass and its prover: items of their own
            gen_st = generalhunt.settings_of(load_config(root))
            if huntscope.runs(out_dir, kinds, "general"):
                from . import checklist
                queue["items"] += generalhunt.queue_items(out_dir, gen_st) + generalprove.queue_items(out_dir, gen_st)
                queue["items"] += checklist.queue_items(out_dir, checklist.settings_of(load_config(root)))
                from . import findcli       # the finders' questions (finders/ask.py): their own queue kind
                queue["items"] += findcli.queue_items(root, out_dir, load_config(root))
        except ValueError as e:
            err.print(f"[yellow]  hunt: {e}[/yellow]")
    if TOP_UP and not AREA:
        from . import topup     # only the parts the last scan left for money
        queue["items"] = topup.keep(queue["items"], out_dir)
    pr_choice = None
    if prbudget.RULE and not no_agent and budget_usd is not None and not TOP_UP and not AREA \
            and (not sharedkinds.active() or sharedkinds.owner()):
        # a pull request's budget scales with its change (prbudget.py): the engine that reads it decides, for the scan
        pr_choice = _pr_budget(root, out_dir, queue["items"], estimator, cfg, budget_usd, kinds)
        if pr_choice["raised"]:
            added = round(pr_choice["budget_usd"] - budget_usd, 4)
            budget_usd = pr_choice["budget_usd"]
            if POOL is not None and POOL.budget is not None:
                POOL.budget = POOL.budget + added           # engines side by side share the raised total
            else:
                prbudget.raise_by(added)                    # engines one after the other: the next ones get it (multi.py)
        where = pr_choice["why"]
    billing = budget_mod.billing_mode()
    from . import scanplan      # one budget plan for the scan: measured wins' reviews first, then shares by weight
    split_part = None
    size_part = None            # the size plan (sizeplan.py): a large repository's budget goes busiest area first
    # a top-up of the same commit reuses the stored reviews: the money kept for the review leaves them out
    from . import sceptic as _scp
    reviewed = _scp.stored_reviews(out_dir) if TOP_UP and not no_agent else {"wins": 0, "problems": 0}
    scan_budget = POOL.budget if POOL is not None and POOL.budget is not None else budget_usd
    if not no_agent and not (changed_since and not AREA):     # a pull request is scoped by its change, not by the busiest areas
        from . import sizescan
        size_part = sizescan.part(root, out_dir, inv, queue["items"], estimator, cfg, load_config(root), err)
    if not no_agent and budget_usd is not None and not plan_only:
        from . import sceptic as _sc
        per_review = (_sc.estimate(load_config(root), estimator.ledger) or (0.0, 0.0))[0]
        want = scanplan.demand(out_dir, queue["items"], per_review, shared_kinds=not sharedkinds.active() or sharedkinds.owner(),
                                 reviewed=reviewed["wins"])
        want["reading"] = budget_mod.reading_usd(queue["items"], estimator)     # a pull request reads its change first
        if size_part is not None:
            want["size"] = size_part
        if POOL is not None and POOL.names:
            split_part = scanplan.exchange(POOL, engine, want, float(cfg["min_call_usd"]),
                                           0.0 if getattr(POOL, "ask_first", False) else 60.0 * float(_scan_cfg_of(root)["split_wait_min"]),
                                           log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
        else:
            split_part = scanplan.split(budget_usd, {engine: want}, float(cfg["min_call_usd"]))[engine]
    size_scope = None
    if size_part is not None:
        # large (or one step asked for): only the areas the budget covers, in order; this engine's share by their cost
        from . import sizescan
        try:
            size_scope = sizescan.scope(root, out_dir, inv, engine, size_part, scan_budget, split_part, queue, pool=POOL, area=AREA,
                                        top_up=TOP_UP, config=load_config(root), agent_cfg=cfg, console=console, dry=plan_only is True)
        except sizescan.NoSuchArea as e:
            err.print(f"[red]--area {AREA}:[/red] {e}")
            raise typer.Exit(2)
        if size_scope is not None and split_part is not None and size_scope.get("share") is not None:
            split_part = {**split_part, "share": size_scope["share"]}
    if POOL is not None and sharedkinds.active() and not sharedkinds.owner() and not no_agent:
        # engines side by side: an engine after the first plans after the first engine's plan, with its over-budget answer
        # (a scan that asks nothing has no such answer to wait for: its first look's results and its proof go on)
        while not POOL.planned.wait(1.0):
            pass
        over_choice = over_choice if over_choice in ("budget", "all", "none") else (POOL.choice or "budget")
    if POOL is not None and POOL.budget is not None and budget_usd is not None:
        # engines side by side: --budget is the scan's total; this engine plans with what the engines before it left
        if split_part is not None and POOL.names:
            # one plan per scan (scanplan.py): this engine's share; what it does not spend goes to the others at its end
            # the pool's total: a pull request's may have grown with its change in the engine that reads it (prbudget.py)
            scan_total, budget_usd = POOL.budget, float(split_part.get("share") or 0.0)
            where = f"{where}; this engine's share of the scan's ${scan_total:,.2f} (budget_split.json)"
        else:
            scan_total, budget_usd = budget_usd, POOL.plan_share()
            where = f"{where}; what is left of the scan's ${scan_total:,.2f} for every engine"
    continued = 0.0
    if resume and not TOP_UP and budget_usd is not None and LIVE.run_id:
        # a resumed session of the same server run (a crash, a retry in the job): the run's budget less what its earlier
        # sessions spent, never the whole budget again; a top-up's --budget is more money on top
        continued = budget_mod.spent_by_run(budget_mod.load_ledger(out_dir), LIVE.run_id)
        if continued:
            budget_usd = round(max(budget_usd - continued, 0.0), 4)
            where = f"{where}; less ${continued:,.2f} its earlier sessions spent"
    from . import provemore, sceptic
    from . import likely        # each tier lead is read twice (likely.py), from the same reserve
    # the tier reads the leads where the hunts ran: an engine that does not run them keeps nothing for it
    # a full scan: the leads its reading passes are expected to raise (a pull request keeps the earlier prior)
    passes = 0 if changed_since else sum(1 for it in queue["items"] if it.get("kind") in budget_mod.FULL_READING)
    tier_usd = likely.money(out_dir, load_config(root), estimator.ledger, passes=passes) \
        if huntscope.runs(out_dir, kinds) and (not sharedkinds.active() or sharedkinds.owner()) else 0.0
    wins_usd = float((split_part or {}).get("review_first") or 0.0)
    tier_need = tier_usd
    if passes and budget_usd is not None and tier_usd and not no_agent:
        # a full scan: the tier's two reviews of the expected leads are kept from what the reading passes, the finders'
        # questions, one proof and the questions' share leave (budget.plan's first pass); more proofs and the other
        # questions come after it. The tier's real need is kept as soon as the reading answers (generalcli._keep_tier)
        measured_keep = sceptic.reserve(load_config(root), estimator.ledger, provemore.to_review(out_dir, less=sum(reviewed.values())), cfg["min_call_usd"],
                                        budget_usd, 0.0, wins_usd=wins_usd)
        p0 = budget_mod.plan([dict(it) for it in queue["items"]], budget_usd, estimator, concurrency=concurrency,
                             items_per_call=cfg["items_per_call"], reserve=(measured_keep, measured_keep))
        tier_usd = round(min(tier_usd, max(budget_usd - measured_keep - float(p0.get("first_pass_usd") or 0.0), 0.0)), 2)
    review_keep = 0.0 if no_agent or not sceptic.reviews_any(kinds) else sceptic.reserve(load_config(root), estimator.ledger, provemore.to_review(out_dir, less=sum(reviewed.values())),
                                                       cfg["min_call_usd"], budget_usd, tier_usd, wins_usd=wins_usd)
    p = budget_mod.plan(queue["items"], budget_usd, estimator, concurrency=concurrency, items_per_call=cfg["items_per_call"],
                        reserve=(review_keep, review_keep))
    p["reserve_tier_usd"] = tier_usd if review_keep else 0.0     # the likely tier's part of it: released once its leads are known
    p["tier_need_usd"] = tier_need if review_keep else 0.0
    committed = 0.0
    if POOL is not None and budget_usd is not None:
        # what this engine expects to spend (the middle of its estimate, not the high end): the engines that plan after it
        # share the rest, and what it does not spend is given back when its questions are asked (POOL.release)
        # with one plan per scan: the whole share (its wins' reviews are held for it until its review is done)
        committed = budget_usd if split_part is not None and POOL.names else budget_mod.expected_spend(p)
        POOL.commit(committed)
    console.rule("[bold]3/7 plan[/bold]", align="left")
    from . import sceptic
    for line in budget_mod.plan_lines(p, billing, pulled=pulled, budget_basis=where, cached=queue["answered_before"],
                                      set_aside=queue["set_aside"],
                                      review=None if no_agent else sceptic.estimate(load_config(root), estimator.ledger, budget_usd)):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    if not changed_since and size_scope is None and not no_agent and passes:     # what the money left reads (readmore.py)
        from . import readmore
        if (line := readmore.plan_for(root, out_dir, estimator, budget_usd, p, passes)):
            console.print(line, markup=False, highlight=False, soft_wrap=True)
    if pr_choice is not None:
        pr_choice["reads"] = dict(zip(("fit_usd", "all_usd", "fit_items", "items"), prbudget.reading_fit(p)))
    if changed_since and prbudget.plan_line(pr_choice, p):     # which budget a pull request got and why, what of it it reads
        console.print(prbudget.plan_line(pr_choice, p), markup=False, highlight=False, soft_wrap=True)
    if size_scope is not None:      # `--area N`: its three stages in the order they spend (sizescan.stage_lines)
        for line in sizescan.stage_lines(p, size_scope):
            console.print(line, markup=False, highlight=False, soft_wrap=True)
    for line in scanparts.plan_lines(p, scanparts.active() or [q for q in scanparts.PARTS
                                                               if any(scanparts.part_of_kind(k) == q for k in kinds)]):
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    no_route = ""
    if not no_agent:
        from . import generalhunt, generalprove
        try:
            gen_on = generalhunt.on(generalhunt.settings_of(load_config(root)))
        except ValueError:
            gen_on = False
        no_route = generalprove.NO_ROUTE if gen_on and not generalprove.has_route(out_dir) else ""
        if no_route:
            console.print(f"  {no_route}", markup=False, highlight=False, soft_wrap=True)
    sandbox_est = None
    if measured_first:
        took = float((json.loads((out_dir / "bench.json").read_text()).get("duration_s") or 0)) if (out_dir / "bench.json").exists() else 0.0
        console.print(f"  sandbox           measured first in {took / 60:.0f} min (free); the proof after the agent measures only what it answers",
                      markup=False, highlight=False)
    else:
        sandbox_est = _sandbox_estimate(out_dir) if query_on else None     # `--parts code`: no database sandbox
        if sandbox_est:
            console.print(f"  sandbox           est. {sandbox_est['low_s'] / 60:.0f}–{sandbox_est['high_s'] / 60:.0f} min to prove "
                          f"({'learned from the last bench of this out dir' if sandbox_est['basis'] == 'learned' else 'first-run estimate'})",
                          markup=False, highlight=False)
    plan_doc = budget_mod.write_plan(out_dir, p, {"billing": billing, "budget_basis": where, "answered_before": queue["answered_before"],
                                                   "set_aside": queue["set_aside"], "sandbox_set_aside": queue["sandbox_set_aside"],
                                                   "order": "share of database reads" if pulled else "request paths first",
                                                   "measured_first": measured_first, "no_agent": bool(no_agent),
                                                   **({"general_not_measured": no_route} if no_route else {}),
                                                   **({"pr_budget": pr_choice} if pr_choice is not None else {}),
                                                   **(sizescan.plan_extra(out_dir) if size_scope is not None else {}),
                                                   **({"sandbox_estimate": sandbox_est} if sandbox_est else {})})
    _event("run", "progress", "agent.plan", f"{p['items']:,} items to judge, est. ${p['est_low_usd']:,.2f}–{p['est_high_usd']:,.2f}",
           {"items": p["items"], "est_low_usd": p["est_low_usd"], "est_high_usd": p["est_high_usd"], "budget_usd": budget_usd,
            "billing": billing, "over_budget": p["over_budget"], "fit_items": p["fit_items"], "answered_before": queue["answered_before"],
            "set_aside": queue["set_aside"]["items"], **({"continued_usd": continued} if continued else {}),
            "by_kind": {k["kind"]: {"items": k["items"], "est_low_usd": k["est_low_usd"],
                                                                                "est_high_usd": k["est_high_usd"]} for k in p["by_kind"]}})
    if plan_only:
        console.print("Nothing was spent (--plan). `codecop scan` runs this plan.")
        return False
    global SCAN_CHOICE
    choice = "none" if no_agent else over_choice if over_choice in ("budget", "all", "none") else budget_mod.over_budget_choice(
        p, billing, ask=ask_ok, read=lambda prompt: typer.prompt(prompt.strip(), default="", show_default=False),
        write=lambda line: console.print(line, markup=False, highlight=False))
    if p["over_budget"] and not no_agent:
        SCAN_CHOICE = choice            # a multi-engine scan asks once: the next engines take this answer
    if POOL is not None:
        POOL.chose(SCAN_CHOICE)         # engines side by side: the next engines start now, with this answer
    if choice == "all":
        budget_usd = None
    no_agent = choice == "none"
    # a top-up asks only what its plan chose, as a run over its budget does: a pass outside it is not asked; so does a scan
    # limited to areas (sizeplan.py): nothing outside them
    over = (p["over_budget"] and choice == "budget") or (TOP_UP and not no_agent) or (size_scope is not None and not no_agent)
    total_items = sum(int(it.get("units") or 1) for it in p["queue"])

    def on_call(call: dict, run) -> None:
        judged = sum(int(c.get("items") or 0) for c in run.calls if c.get("status") == "done")
        total = max(total_items, judged)        # table sizes and follow-ups are estimated before the run: never "23/19"
        err.print(budget_mod.progress_line(run, judged, total), markup=False, highlight=False)
        _event("run", "progress", "agent.progress", f"{money_of(run)} · judged {judged}/{total}",
               {"step": call.get("step"), "part": livescan.part_of_step(call.get("step")), "status": call.get("status"),
                "items": call.get("items"), "cost_usd": call.get("cost_usd"),
                "spent_usd": round(run.spent, 4), "budget_usd": run.budget, "judged": judged, "total": total,
                "calls_done": sum(1 for c in run.calls if c.get("status") == "done")})

    def money_of(run) -> str:
        return budget_mod.money(run.spent, run.billing)

    RUN = None
    if not no_agent:
        RUN = budget_mod.Run(out_dir, budget_usd, settings=cfg, billing=billing, run_id=scan_id or "", on_call=on_call, basis_text=where,
                             pool=POOL)
        if pr_choice is not None:
            RUN.record["pr_budget"] = pr_choice     # findings.json agent_budget.pr_budget: the comment says it
        if LIVE.run_id:
            RUN.record["reported_to"] = LIVE.run_id     # the summary adds the earlier sessions of this server run (whole_run)
        if continued:
            RUN.record["continued_usd"] = continued     # its budget is what the run's budget left: not added to it
        console.print("  Ctrl-C now spends nothing.", markup=False, highlight=False)
        wait = float(cfg["api_key_first_run_wait_s"])
        if billing == "api_key" and ask_ok and wait > 0 and not budget_mod.ledger_total(budget_mod.load_ledger(out_dir)):
            console.print(f"  First run billed to this API key: starting in {wait:.0f} s.", markup=False, highlight=False)
            time.sleep(wait)
    else:
        console.print("  Free look: nothing is asked; every item above is listed as not asked yet, with its estimate.", markup=False,
                      highlight=False)
    chosen = {k: {it["ref"] for it in budget_mod.chosen(p, k)} for k in budget_mod.KINDS}
    if RUN is not None:
        RUN.committed = committed           # with a pool: this engine's share that the other engines leave alone
        RUN.review_wins = min(wins_usd, review_keep)    # the measured wins' reviews: kept whole until the review (scanplan.py)
        budget_mod.keep_first(RUN, p)       # the hunt and each lead proof the plan chose: their money is kept first
        budget_mod.keep_review(RUN, p)      # and the review of what is headed for a finding, before extras and top-ups
        RUN.plan = p                        # passes the plan left out are asked when the money really left pays (room_now)
    nothing_ran = False
    has_rank = False
    ids_before_ask = None
    asked_lg: dict = {"loops": set(), "groups": set()}
    # Steps that do not need each other's answers run side by side under the one gate and budget ([scan] steps_side_by_side):
    # the other kinds of finding (their questions, their verifier, then heat) beside the whole query pipeline; the loop
    # questions beside the table sizes. Each writes its own files; what they measure takes the sandbox's turn (_measuring).
    if not changed_since and not TOP_UP and not AREA and (not sharedkinds.active() or sharedkinds.owner()):
        # what keeps going wrong here, from the fix history (history.py): new commits read, the learnings built when due by
        # one capped read-only pass of the scan's agent, before the kinds read their rules (kinds/listed); never fails
        from . import history as history_mod
        history_mod.run(root, out_dir, allow_agent=not no_agent, log=lambda line: console.print(line, markup=False, highlight=False, soft_wrap=True))
    beside = bool(_scan_cfg_of(root).get("steps_side_by_side"))
    kinds_lane = _lane(lambda: _kinds_lane(root, out_dir, own_kinds, taken_kinds, chosen, over, no_agent, fresh_spec, agent, model,
                                           early=early_lane, early_kinds=early_kinds),
                       beside and bool(other_kinds))
    loops_lane = None
    interrupted = False
    try:
        if not no_agent and query_on and not _has_selects(out_dir, engine):
            # no statement of this engine to ask about: no rank, so no sandbox is started for it
            console.print(f"  No {engine} SELECT call sites: the rank step is not run.", markup=False, highlight=False)
        elif not no_agent and query_on:
            console.rule("[bold]4/7 ask[/bold]", align="left")
            if TOP_UP and not measured_first:      # the bench of the last scan is kept (resume): what this rank adds is proven with the late proof below
                ids_before_ask = _finding_ids(out_dir)
            run_stage("rank", "4/7 ask: rank", "rank",
                      lambda: rank(path=path, out=out, engine=engine, engine_version=engine_version, top=top, shortlist_size=shortlist_size,
                                   agent=agent, model=model, include=include, budget=None, max_budget=None, dry_run=False, classify=True,
                                   depth=depth, batch_size=None, concurrency=concurrency, resume=resume, yes=True, use_db=True, keep=True,
                                   require_sandbox=True, queue=chosen["statement"] if over or SCAN_SET_ASIDE else None,
                                   fresh_items=fresh_only if fresh_only else ("all" if fresh else None)),
                      again=TOP_UP and bool(chosen["statement"]))
            def top_up_statements(finished: frozenset = frozenset()) -> None:
                for _round in range(int(cfg.get("top_up_rounds") or 0) if over and RUN is not None and RUN.budget is not None else 0):
                    # the plan cut the statements at its estimate; what was really spent may leave room: the next ones in value
                    # order, priced at what the batches so far cost, while the money left (every engine's, with a pool) pays
                    room = POOL.room_for(committed, RUN.spent, RUN.reserved) - RUN.kept() if POOL is not None and POOL.budget is not None else RUN.left()
                    more = budget_mod.top_up(p, RUN, room, settings=cfg, finished=finished)
                    if not more:
                        break
                    chosen["statement"] |= {it["ref"] for it in more}
                    calls_before = sum(1 for c in RUN.calls if c.get("step") == "rank" and c.get("status") == "done")
                    console.print(f"  Room in the budget: {len(more)} more statement(s) asked (spent so far {budget_mod.money(RUN.spent, RUN.billing)}, "
                                  f"${room:,.2f} left to spend now)", markup=False, highlight=False)
                    step(lambda: rank(path=path, out=out, engine=engine, engine_version=engine_version, top=top, shortlist_size=shortlist_size,
                                      agent=agent, model=model, include=include, budget=None, max_budget=None, dry_run=False, classify=False,
                                      depth=depth, batch_size=None, concurrency=concurrency, resume=resume, yes=True, use_db=True, keep=True,
                                      require_sandbox=True, queue=sorted(it["ref"] for it in more),
                                      fresh_items=fresh_only if fresh_only else ("all" if fresh else None)))
                    if sum(1 for c in RUN.calls if c.get("step") == "rank" and c.get("status") == "done") <= calls_before:
                        budget_mod.unfit(more, RUN)     # refused: a later pass, with the money others gave back, asks them
                        return      # the pass asked nothing (it stopped, or every answer was stored): no more passes
            if RUN is not None and over and not any(c.get("step") == "rank" and c.get("status") == "done" for c in RUN.calls):
                budget_mod.unfit(budget_mod.chosen(p, "statement"), RUN)
            top_up_statements()
            rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else {"candidates": []}
            version_now = rank_data.get("engine_version") or version
            from . import assemble as assemble_mod

            def assemble_pass() -> None:
                rd = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else {"candidates": []}
                ids = assemble_mod.todo(rd, json.loads((out_dir / "inventory.json").read_text()), asked_again=False)
                from . import sizeplan      # a scan limited to areas: only their statements (sizeplan.py)
                ss = sizeplan.scope(out_dir)
                ids = ids if ss is None else [i for i in ids if i in (ss.get("site_area") or {})]
                kept_ids = [i for i in ids if i not in SCAN_SET_ASIDE]     # ask = flagged: a family variant measured, nothing flagged
                dropped, ids = len(ids) - len(kept_ids), kept_ids
                room = RUN.left() if RUN is not None else None
                if over and ids and (room is None or room >= float(cfg.get("min_call_usd") or 0.0)):
                    chosen["assembled"] |= set(ids)     # found built at run time by this run's rank: asked while money is left
                if not (ids and (not over or chosen["assembled"] & set(ids)) and (RUN is None or RUN.remaining() is None or RUN.remaining() > 0)):
                    return
                # what the rank could not resolve, written out from its builders (assemble.py): in the same run and budget
                console.print(f"  {len(ids)} queries built at run time: the agent writes each out from its builder",
                              markup=False, highlight=False)
                queue_now = sorted(chosen["assembled"]) if over else (ids if dropped else None)

                def ask(tier, queue_ids, fresh_ids):
                    step(lambda: rank(path=path, out=out, engine=engine, engine_version=engine_version, top=top, shortlist_size=shortlist_size,
                                      agent=agent, model=tier, include=include, budget=None, max_budget=None, dry_run=False, classify=False,
                                      depth=depth, batch_size=None, concurrency=concurrency, resume=resume, yes=True, use_db=True, keep=True,
                                      require_sandbox=False, queue=queue_ids, focus="assembled", fresh_items=fresh_ids))
                from . import agentmodels, asmcascade
                fresh_now = fresh_only if fresh_only else ("all" if fresh else None)
                if not (cfg.get("assemble_fast_first") and agentmodels.tier_of(model) in (None, "best")):
                    ask(model, queue_now, fresh_now)
                    return
                # fast tier first; what code cannot check goes to the scan's model, asked again (asmcascade.py)
                inv_now = json.loads((out_dir / "inventory.json").read_text())
                known = asmcascade.known_tables(out_dir, inv_now)     # before the fast answers add definitions of their own
                ask(asmcascade.FAST_TIER, queue_now, fresh_now)
                asked_ids = sorted(set(queue_now if queue_now is not None else ids))
                kept, rest, why = asmcascade.split(out_dir, asked_ids, inv_now, engine, known=known)
                console.print(f"  fast tier first: {len(kept)} of {len(asked_ids)} kept (parse, known tables, the call site's tables); "
                              f"{len(rest)} to the scan's model", markup=False, highlight=False)
                if rest and (RUN is None or RUN.remaining() is None or RUN.remaining() > 0):
                    ask(model, rest, set(rest))
            assemble_pass()
            rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else {"candidates": []}
            if (out_dir / OBSERVED_FILE).exists() and (not over or chosen["observed_variant"]):
                step(lambda: _observed_variants(root, out_dir, engine, version_now, agent, model, None, False, True,
                                                only=sorted(chosen["observed_variant"]) if over else None, fresh=fresh_spec))
            if (out_dir / SCENARIOS_FILE).exists() and (not over or chosen["scenario_variant"]):
                step(lambda: _scenario_variants(root, out_dir, engine, version_now, agent, model, None, False, True,
                                                only=sorted(chosen["scenario_variant"]) if over else None, fresh=fresh_spec))
            if (out_dir / OBSERVED_FILE).exists() and (not over or "observed" in chosen["table_profile"]):
                # the tables of the statements production ran that profile.json does not describe (`codecop profile --observed`)
                step(lambda: _profile_observed(root, out_dir, path, out, agent, model, None, True, False, True))
            rank_data = json.loads((out_dir / "rank.json").read_text()) if (out_dir / "rank.json").exists() else {"candidates": []}
            # the loop questions read rank.json, not profile.json: asked while the table sizes are
            loops_lane = _lane(lambda: _ask_loops_groups(root, out_dir, agent, model, chosen, over, step, engine=engine, version=version,
                                                         concurrency=concurrency, fresh=fresh_spec, parts=("loops",)), beside)
            if rank_data["candidates"] and (not over or chosen["table_profile"]):
                run_stage("profile", "4/7 ask: table sizes", "profile",
                          lambda: profile(path=path, out=out, agent=agent, model=model, max_budget=None, show=False, db_sizes=True,
                                          refresh_facts=False, observed=False, dry_run=False, yes=True, fresh=fresh is True),
                          again=TOP_UP and bool(chosen["table_profile"]))
                prof_path = out_dir / "profile.json"
                if prof_path.exists():
                    prof_now = json.loads(prof_path.read_text())
                    console.print(f"  Data profile: {len(prof_now.get('tables') or [])} tables ("
                                  + ", ".join(f"{t['name']} {int(t.get('rows') or 0):,} rows" for t in (prof_now.get("tables") or [])[:8])
                                  + (", …" if len(prof_now.get("tables") or []) > 8 else "") + f"). {prof_path}", markup=False, highlight=False)
                if review_profile:
                    if budget_mod.interactive():
                        typer.prompt(f"Edit {prof_path} now; press Enter to generate the sandbox data", default="", show_default=False)
                    else:
                        console.print("  --review-profile: no terminal to pause on; continuing.", markup=False, highlight=False)
            if not beside:
                loops_lane.join()       # one after the other, as before
            asked_lg = _ask_loops_groups(root, out_dir, agent, model, chosen, over, step, engine=engine, version=version,
                                         concurrency=concurrency, fresh=fresh_spec, parts=("groups",))
            asked_lg["loops"] = set((loops_lane.join() or {}).get("loops") or ())
            # what the loop, group and table-size questions did not spend of what was kept for them (those steps are done;
            # the other kinds' questions may still be under way beside them and keep theirs)
            top_up_statements(frozenset(budget_mod.STEP_OF[k] for k in ("assembled", "observed_variant", "scenario_variant", "loop", "group",
                                                                              "table_profile", "areas")))
            assemble_pass()     # what the top-ups found built at run time
        if POOL is not None and committed:
            # asked: what this engine spent is counted as spent, the rest is free for the others; with one plan per scan
            # the measured wins' reviews stay held for this engine until its review is done
            give = max(committed - (RUN.review_wins if RUN is not None and split_part is not None else 0.0), 0.0)
            POOL.release(give)
            committed = round(committed - give, 6)
            if RUN is not None:
                RUN.committed = committed
        # ---- prove ------------------------------------------------------------------------------------------------
        has_rank = (out_dir / "rank.json").exists() and bool(json.loads((out_dir / "rank.json").read_text()).get("candidates"))
        first_bench = json.loads((out_dir / "bench.json").read_text()) if measured_first and (out_dir / "bench.json").exists() else None
        changed_findings = _asked_findings(out_dir, RUN) if first_bench is not None else None
        if asked_lg["loops"] or asked_lg["groups"]:
            # answered and not proven yet: a run that stops before the proof (or resumes past it) proves them in the follow-up
            was = _follow_up_pending(out_dir)
            asked_lg = _follow_up_pending(out_dir, {k: set(asked_lg[k]) | was[k] for k in ("loops", "groups")})
        cleared = lambda: _follow_up_pending(out_dir, {"loops": set(), "groups": set()})  # noqa: E731
        if query_on and first_bench is not None:
            # measured first: only what the agent answered since (statements, loop members, groups) is measured now, with the
            # statements those need; the tables of everything else are not loaded again. And what the first look showed
            # something on (provelarge.py), at the larger scale only: its small scale is the first look's
            from . import provelarge
            larger = provelarge.showed_something(first_bench) if _scan_cfg_of(root).get("prove_at_larger_scale") else {}
            if (larger or changed_findings or asked_lg["loops"] or asked_lg["groups"]) and REPORT_SO_FAR is not None \
                    and _scan_cfg_of(root).get("results_after_first_look") and not (first_bench.get("time_budget") or {}).get("reached"):
                # a proof follows: the first look's results are the report so far (uploaded as results so far), not held
                # back until the proof ends; the time budget's report did that already when it was reached
                _event("bench", "progress", "results_so_far", f"Results so far (first look); {len(larger) + len(changed_findings or ())} "
                       "statement(s) to prove at the larger scale", {"not_measured_yet": 0, "mode": "first_look",
                                                                    "to_prove": len(larger) + len(changed_findings or ())})
                REPORT_SO_FAR()
            if not changed_findings and not asked_lg["loops"] and not asked_lg["groups"] and larger:
                run_stage("bench", provelarge.describe(larger), "bench",
                          lambda: bench(path=path, out=out, max_rows=max_rows, scales="1", runs=3, realism=",".join(bench_mod_realism()),
                                        fit_rounds=1, engine_version=engine_version, fail_empty=False, only=",".join(sorted(larger)),
                                        advisor=False, loop_sites=""))
            elif not changed_findings and not asked_lg["loops"] and not asked_lg["groups"]:
                console.print("Prove: nothing new to measure since the free measurements.", markup=False, highlight=False)
            else:
                # at 0.1 and 1 whatever the free pass measured at: a rewrite can win only on the larger table, and the
                # insert side of an index is measured at the largest scale; _merge_follow_up_scales keeps that scale
                run_stage("bench", "5/7 prove on the sandbox (what the agent answered)", "bench",
                          lambda: (bench(path=path, out=out, max_rows=max_rows, scales="0.1,1", runs=3, realism=",".join(bench_mod_realism()),
                                         fit_rounds=1, engine_version=engine_version, fail_empty=False,
                                         only=",".join(sorted(set(changed_findings or ()) | set(larger))),
                                         advisor=False, loop_sites=",".join(sorted(asked_lg["loops"])),
                                         group_ids=",".join(sorted(asked_lg["groups"]))), cleared()))
        elif query_on and (has_rank or base_on or _anything_to_bench(root, out_dir, engine)):
            ran_now: list = []
            run_stage("bench", "5/7 prove on the sandbox", "bench",
                      lambda: (bench(path=path, out=out, max_rows=bcfg["max_rows"] if base_on else max_rows,
                                     scales=bcfg["scales"] if base_on else "0.1,1", runs=bcfg["runs"] if base_on else 3,
                                     realism=",".join(bench_mod_realism()), fit_rounds=bcfg["fit_rounds"] if base_on else 1,
                                     engine_version=engine_version, fail_empty=False, engine=engine), cleared(),
                               ran_now.append(True)))
            failed = _bench_failed(out_dir) if resume and not ran_now else {"findings": [], "loops": set(), "groups": set()}
            if failed["findings"]:
                # resumed past a finished bench: what it could not measure (a table not built, a baseline the server refused)
                # is measured again, the rest of bench.json is kept
                run_stage("bench", f"5/7 prove again what could not be measured ({len(failed['findings'])} statement(s))",
                          "bench_retry",
                          lambda: bench(path=path, out=out, max_rows=max_rows, scales="0.1,1", runs=3, realism=",".join(bench_mod_realism()),
                                        fit_rounds=1, engine_version=engine_version, fail_empty=False, engine=engine, retry_failed=True))
            if failed["loops"] or failed["groups"]:
                # loop members and groups the sandbox could not run: proven again in the follow-up
                was = _follow_up_pending(out_dir)
                _follow_up_pending(out_dir, {k: was[k] | failed[k] for k in ("loops", "groups")})
        if (out_dir / "bench.json").exists():
            measured = json.loads((out_dir / "bench.json").read_text())
            nothing_ran = bool((measured.get("summary") or {}).get("nothing_benchmarked"))
        # ---- follow up: loops and groups whose members the proof made runnable, in the same run and budget ----------
        if RUN is not None and query_on and not nothing_ran and (out_dir / "bench.json").exists():
            asked_before = sum(1 for c in RUN.calls if c.get("step") in ("loops", "groups") and c.get("status") == "done")
            again = _ask_loops_groups(root, out_dir, agent, model, chosen, over, step, engine=engine, version=version,
                                      concurrency=concurrency, follow_up=True)
            # what an earlier run answered in its follow-up and could not prove (it stopped before): proven now with this run's
            pending = _follow_up_pending(out_dir)
            answered_now = sum(1 for c in RUN.calls if c.get("step") in ("loops", "groups") and c.get("status") == "done") > asked_before
            if answered_now or pending["loops"] or pending["groups"]:
                sites = set(again["loops"] if answered_now else ()) | pending["loops"]
                gids = set(again["groups"] if answered_now else ()) | pending["groups"]
                _follow_up_pending(out_dir, {"loops": sites, "groups": gids})
                if pending["loops"] or pending["groups"]:
                    console.print(f"  follow-up proof of an earlier run that did not finish: {len(pending['loops'])} loop member(s), "
                                  f"{len(pending['groups'])} group(s) answered then", markup=False, highlight=False)
                # only the loop members and groups just answered, and the statements they need: nothing else is loaded or run again
                # the largest scale only (`[bench] follow_up_scales`, default "1"): a loop's and a group's verdict are taken
                # there (loopbench.results, groupbench), so the smaller scale was loaded and measured for nothing
                # (its own stage file: a resumed run never takes the bench's bench.json for this proof)
                follow_scales = str((load_config(root).get("bench") or {}).get("follow_up_scales") or "1")
                run_stage("bench", "6/7 follow up: prove the loop and group answers", "follow_up_proof",
                          lambda: (bench(path=path, out=out, max_rows=max_rows, scales=follow_scales, runs=3, realism=",".join(bench_mod_realism()),
                                         fit_rounds=1, engine_version=engine_version, fail_empty=False,
                                         loop_sites=",".join(sorted(sites)), group_ids=",".join(sorted(gids))),
                                   _follow_up_pending(out_dir, {"loops": set(), "groups": set()})))
        # ---- the other kinds of finding: rules, their questions under the same budget, their verifier ---------------
        # ---- how often the verified ones run, when nothing else told: one cited question each, same budget ----------
        # (side by side: started with the ask above, finished here)
        kinds_lane.join()
        # ---- the money the hunts and proofs held and did not spend: the statements the plan left unasked, best first, and
        # their proof (as provemore does for leads). Only now is that money free: it was kept for them until they finished
        if RUN is not None and query_on and over and RUN.budget is not None and _has_selects(out_dir, engine):
            before_ids = _finding_ids(out_dir) if ids_before_ask is None else ids_before_ask
            top_up_statements(frozenset(set(budget_mod.STEP_OF.values()) - {"rank"}) | set(budget_mod.KEPT_FIRST))
            fresh_ids = _finding_ids(out_dir) - before_ids
            if fresh_ids:
                run_stage("bench", f"6/7 prove the statements asked with the money left ({len(fresh_ids)})", "late_proof",
                          lambda: bench(path=path, out=out, max_rows=max_rows, scales="0.1,1", runs=3, realism=",".join(bench_mod_realism()),
                                        fit_rounds=1, engine_version=engine_version, fail_empty=False, only=",".join(sorted(fresh_ids)),
                                        advisor=False, loop_sites=""))
    except KeyboardInterrupt:
        interrupted = True
        raise
    except Exception as e:      # noqa: BLE001 -- outside any stage: named as could not finish, the report still runs (stages.py)
        err.print(f"[yellow]  the scan could not finish a step ({stages_mod.failed(out_dir, 'scan', e)}); the report covers what "
                  "the other stages finished.[/yellow]", highlight=False)
    finally:
        if not interrupted:
            # a stage stopped the scan: what the lanes started still finishes (and writes its files whole)
            for lane in (kinds_lane, loops_lane, early_lane):
                if lane is not None:
                    lane.join(run=False, errors=False)
        if RUN is not None:
            RUN.save()
    if not has_rank and not (out_dir / "rank.json").exists() and not no_agent and RUN is not None and not RUN.calls:
        console.print("The agent found no candidates worth benchmarking.")
    REPORT_SO_FAR = None
    console.rule("[bold]7/7 report[/bold]", align="left")
    started = time.monotonic()
    _event("report", "started", "started", "Report")
    try:
        # the one paid step of the report: an agent reads the code behind each measured fix before it is called proven
        REVIEWER = None if no_agent or RUN is None else (
            lambda: RUN.wrap(KIND_RUNNER(agent), "review") if KIND_RUNNER else _runner(agent, "review"))
        try:
            report(path=path, out=out, kinds=report_kinds)
            if RUN is not None:
                RUN.review_wins = 0.0       # reviewed: nothing more is held for the wins (scanplan.py)
                if POOL is not None and committed:
                    POOL.release(committed)     # this engine's share not spent: the other engines may use it now
                    committed = RUN.committed = 0.0
            from . import generalcli    # a pass left out for money, asked with what the review left; its leads: the report again
            if generalcli.last_passes(root, out_dir, chosen, over, no_agent, agent, [*own_kinds, *taken_kinds]):
                report(path=path, out=out, kinds=report_kinds)
        finally:
            REVIEWER = None
    except typer.Exit:
        raise
    except Exception as e:      # noqa: BLE001 -- the report of what exists: its failure is named, the scan ends non-zero
        where = crashlog.record(out_dir, "7/7 report", e)
        crashlog.mark(out_dir, "report", crashlog.reason_of(e))
        err.print(f"[red]  7/7 report could not finish:[/red] {crashlog.reason_of(e)}" + (f" (traceback: {where})" if where else ""))
        _event("report", "failed", "failed", "Report crashed", {"error": type(e).__name__})
        raise typer.Exit(INCOMPLETE)
    _stage_time(stage_times, "report", "report", out_dir, time.monotonic() - started)
    label, counts = _stage_summary("report", out_dir) if (out_dir / "findings.json").exists() else ("report", {})
    _event("report", "finished", "finished", label, {**counts, "duration_s": round(time.monotonic() - started, 1)})
    # ---- after: what was spent and what it bought ------------------------------------------------------------------
    try:
        # what the sandbox set aside before the agent (measured cheap, fixed by rule) is not "not asked yet"
        after = _agent_queue(root, out_dir, engine, version, depth=depth, include=include, fresh=False, estimator=estimator, cfg=cfg,
                             set_aside=aside) if query_on else {"items": []}
        after["items"] = list(after["items"]) + kinds_pipeline.queue_items(
            root, out_dir, json.loads((out_dir / "inventory.json").read_text()), own_kinds, load_config(root).get("kinds"),
            verdicts=verdicts_mod.Store(out_dir))
        after_p = budget_mod.plan(after["items"], None, estimator, concurrency=concurrency, items_per_call=cfg["items_per_call"])
        findings = json.loads((out_dir / "findings.json").read_text()) if (out_dir / "findings.json").exists() else None
        from . import loopbench as _lb2
        lo = ((_lb2.load(out_dir) or {}).get("outcomes") or {}).get("states") or {}
        go = ((_groups_stage(root, out_dir) or {}).get("outcomes") or {}).get("states") or {}
        s = budget_mod.summary(RUN, p, findings, after_p["queue"], pulled=pulled, reused_items=queue["answered_before"],
                               earlier_total=budget_mod.ledger_total(budget_mod.load_ledger(out_dir)),
                               verified_units={"loops": lo.get("fixed", 0), "groups": go.get("fixed", 0)})
        s["no_agent"] = bool(no_agent)
        _write_budget_summary(out_dir, s, plan_doc)
        page_path = out_dir / "report.html"
        if page_path.exists():
            # the report was written before this summary: its budget strip (spent, bought, not asked) is put in now
            from . import report as report_mod
            try:
                try:
                    data_now = json.loads((out_dir / "findings.json").read_text())
                except (OSError, ValueError):
                    data_now = None
                page_path.write_text(report_mod.with_budget_strip(page_path.read_text(), _budget_after(out_dir), data_now))
            except OSError:
                pass
        console.rule("[bold]spent and bought[/bold]", align="left")
        for line in budget_mod.after_lines(s, minutes=(time.monotonic() - began) / 60):
            console.print(line, markup=False, highlight=False, soft_wrap=True)
        from . import topup     # what the budget left, per part, and the command that spends only on it
        for line in topup.lines(topup.finish(out_dir, root) if not sharedkinds.active() else None, str(path) + (f" --out {out}" if out else "")):
            console.print(line, markup=False, highlight=False, soft_wrap=True)
        try:
            # where the time went: stages, the agent's wall time, the sandbox's phases (timings.json in the out dir)
            stage_times["measure_waited"] = dict(MEASURE_WAITED)
            timings, where = _where_time_went(stage_times, list(RUN.calls) if RUN is not None else [], time.monotonic() - began)
            (out_dir / "timings.json").write_text(json.dumps({"schema_version": 1, **timings}, indent=1))
            console.print(where, markup=False, highlight=False, soft_wrap=True)
        except OSError:
            pass
        _event("run", "progress", "agent.finished", f"{budget_mod.money(s['spent_usd'], s['billing'])} · {s['verified_fixes']} verified",
               {k: s[k] for k in ("spent_usd", "budget_usd", "billing", "calls", "judged_items", "reused_items", "verified_fixes",
                                  "cost_per_verified_fix_usd", "cost_per_judged_item_usd", "reads_covered_by_verified_fixes",
                                  "stopped_by_budget")}
               | {"not_asked": {k: s["not_asked"][k] for k in ("items", "est_low_usd", "est_high_usd")}}
               | ({"bump": s["bump"]} if s.get("bump") else {}) | ({"sessions": s["sessions"]} if s.get("sessions") else {}))
        if POOL is not None:
            scanplan.note(POOL, engine, spent_usd=round(RUN.spent, 4) if RUN is not None else 0.0,
                          bumped_usd=round(RUN.bumped_usd, 4) if RUN is not None else 0.0,
                          share_usd=round(float(budget_usd or 0.0), 4) if split_part is not None else None)
    finally:
        if POOL is not None and committed:
            POOL.release(committed)
        RUN = None
    if nothing_ran and query_on:
        err.print("[red]Nothing could be benchmarked.[/red] The report lists every candidate as not benchmarked, with the reason.")
        _event("run", "failed", "failed", "Nothing could be benchmarked", {"stage": "bench", "duration_s": round(time.monotonic() - began, 1)})
        raise typer.Exit(NOTHING_BENCHMARKED)
    if not changed_since:
        # the learnings store: the capture rules, then the free upkeep pass (learnings.py); never fails the scan
        from . import learnings as learnings_mod
        learnings_mod.after_scan(root, out_dir, log=lambda line: console.print(line, markup=False, highlight=False, soft_wrap=True))
    missed = crashlog.lines(out_dir)
    if missed:
        for line in missed:
            err.print(f"[yellow]  {line}[/yellow]", highlight=False)
        produced = (out_dir / "findings.json").exists()
        tb = out_dir / crashlog.ERRORS_FILE      # a step stopped by its own exit has no traceback: the scan log says why
        err.print(f"[{'yellow' if produced else 'red'}]{len(missed)} item(s) hit an internal error or could not finish.[/] "
                  "The report covers the rest" + (f"; tracebacks: {tb}." if tb.exists() else "; the reason is in the lines above."))
        if not produced:
            _event("run", "failed", "failed", "Scan incomplete", {"duration_s": round(time.monotonic() - began, 1),
                                                                  "could_not_finish": missed})
            raise typer.Exit(INCOMPLETE)
    # results exist: the scan succeeded, with a warning per item that could not be judged or step that could not finish
    _event("run", "finished", "finished", "Scan finished" + (f" with {len(missed)} warning(s)" if missed else ""),
           {"duration_s": round(time.monotonic() - began, 1), **({"warnings": len(missed), "could_not_finish": missed} if missed else {})})
    return True


class _lane:
    """A step of the scan run beside its main line (a thread) when `beside`, else when joined, one after the other as
    before. join() returns what the step returned and raises what it raised."""

    def __init__(self, call, beside: bool):
        self.call, self.result, self.error, self.ran = call, None, None, False
        self.thread = _threading.Thread(target=self._run, name="scan-lane", daemon=True) if beside else None
        if self.thread is not None:
            self.thread.start()

    def _run(self) -> None:
        self.ran = True
        try:
            self.result = self.call()
        except BaseException as e:      # noqa: BLE001 -- handed to join(), which raises it where the step used to run
            self.error = e

    def join(self, run: bool = True, errors: bool = True):
        if self.thread is not None:
            self.thread.join()
        elif run and not self.ran:
            self._run()
        if self.error is not None and errors:
            e, self.error = self.error, None
            raise e
        return self.result


def _scan_cfg_of(root: Path) -> dict:
    from .multi import scan_settings
    return scan_settings(load_config(root).get("scan"))


def _finding_ids(out_dir: Path) -> set:
    try:
        return {c["finding"] for c in json.loads((out_dir / "rank.json").read_text()).get("candidates") or []}
    except (OSError, ValueError):
        return set()


def _ask_loops_groups(root: Path, out_dir: Path, agent: str, model: Optional[str], chosen: dict, over: bool, step, *,
                      engine: str, version: str, concurrency: int, fresh=False, follow_up: bool = False,
                      parts: tuple = ("loops", "groups")) -> dict:
    """The loop and group questions of the run, in calls of several sites (value order, `concurrency` at a time), under
    the run's budget. Before the proof: every member and group rules could not judge; an answer that opens another
    question (a path confirmed now needs its batched statement) is asked in the next round, up to [loops] agent_rounds,
    so the one proof after it measures them all. After the proof (`follow_up`): what the proof itself opened (a rule's
    batch that lost an item, a combination that did not reproduce a member). Returns {loops: site ids, groups: ids} asked.
    `parts`: only the loop or only the group questions (the scan asks the loops beside the table sizes)."""
    asked: dict[str, set[str]] = {"loops": set(), "groups": set()}
    from . import loopbench as _lbs
    rounds = max(int(_lbs.settings_of(load_config(root).get("loops"))["agent_rounds"]), 1)
    want_loops = None if not over else set(chosen.get("loop") or ())
    if (not over or want_loops) and "loops" in parts:
        for r in range(rounds):
            lplan, todo = _loops_todo(root, out_dir, engine, fresh if r == 0 and not follow_up else False, version)
            if want_loops is not None:
                todo = [t for t in todo if t[1]["site_id"] in want_loops]
            if not todo or lplan is None:
                break
            kinds = {}
            for _, m in todo:
                kinds[m["ask"]] = kinds.get(m["ask"], 0) + 1
            console.print(f"  {'Follow up: ' if follow_up else ''}{'round ' + str(r + 1) + ': ' if r else ''}{len(todo)} loop member(s) "
                          "rules could not judge (" + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) + ")", markup=False, highlight=False)
            got: dict = {}

            def ask(lplan=lplan, todo=todo, got=got) -> None:
                got.update(_loops_ask(root, out_dir, lplan, agent, model, only={m["site_id"] for _, m in todo}, concurrency=concurrency))
            step(ask)
            asked["loops"] |= {m["site_id"] for _, m in todo}
            if got:
                console.print(f"  loops: {got['asked']} asked in {got['calls']} call(s): {got['with_statements']} per-item statements, "
                              f"{got['with_variants']} batched statements, {got['paths']} paths answered"
                              + (f"; {got['not_asked_limit']} not asked (the agent's usage limit)" if got.get("not_asked_limit") else "")
                              + (f"; {got['not_asked_budget']} not asked (the budget)" if got.get("not_asked_budget") else ""),
                              markup=False, highlight=False)
            if not got or not got.get("asked") or got.get("not_asked_limit") or got.get("not_asked_budget"):
                break
    want_groups = None if not over else set(chosen.get("group") or ())
    if (not over or want_groups) and "groups" in parts:
        gplan, todo = _groups_todo(root, out_dir, fresh if not follow_up else False, version)
        ids = {g["id"] for g in todo if want_groups is None or g["id"] in want_groups}
        if gplan is not None and ids:
            console.print(f"  {'Follow up: ' if follow_up else ''}{len(ids)} scan group(s) no rule combined", markup=False, highlight=False)
            gotg: dict = {}

            def askg(gplan=gplan, ids=ids, gotg=gotg) -> None:
                gotg.update(_groups_ask(root, out_dir, gplan, agent, model, only=ids, concurrency=concurrency))
            step(askg)
            asked["groups"] |= ids
            if gotg:
                console.print(f"  groups: {gotg['asked']} asked in {gotg['calls']} call(s), {gotg['with_variants']} with a combined statement",
                              markup=False, highlight=False)
    return asked


def _kinds_lane(root: Path, out_dir: Path, own: list[str], taken: list[str], chosen: dict, over: bool, no_agent: bool, fresh,
                agent: str, model: Optional[str], early=None, early_kinds: list[str] | None = None) -> None:
    """The other kinds of finding and their heat; in a multi-engine scan the engine-independent ones (`taken`) are copied
    from the engine that ran them (sharedkinds.py), or run here when it did not. `early`: the lane that started
    `early_kinds` before the first look (_early_kinds); joined before their heat."""
    from . import sharedkinds
    from .kinds import pipeline as kinds_pipeline
    from .huntcli import stage as hunt_stage
    from . import generalcli, huntscope
    if huntscope.runs(out_dir, [*own, *taken], "hunt"):     # `--only`: a kind that measures its leads; a change with code
        hunt_stage(root, out_dir, chosen, over, no_agent, agent, model)      # leads first: the kinds below measure them first
    if huntscope.runs(out_dir, [*own, *taken], "general"):
        generalcli.hunt_stage(root, out_dir, chosen, over, no_agent, agent)   # the general pass: its own call and lead slots
    try:
        _kind_stages(root, out_dir, [k for k in own if k not in (early_kinds or ())], chosen, over, no_agent, fresh, agent, model)
        if early is not None:
            early.join(errors=False)
        from . import scanparts     # `--parts`: the replica prover is the database part's, the general prover the code part's
        replica, general = "transaction" in own and scanparts.pass_on("hunt"), scanparts.general_prover_on(own)
        if replica:
            from .provecli import stage as prove_stage
            prove_stage(root, out_dir, chosen, over, no_agent, agent)     # the leads no verifier measured: a replica each
        if general:
            generalcli.prove_stage(root, out_dir, chosen, over, no_agent, agent)   # the general leads: their function run
        elif "transaction" in own:
            from . import generalprove      # the stored general proofs back into the transaction stage it rewrote (no spend)
            generalprove.attach(out_dir)
        if replica or general:
            from . import provemore     # past the planned proofs: more, best first across both, while the run has money
            provemore.stage(root, out_dir, no_agent, agent, log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
        if huntscope.runs(out_dir, [*own, *taken], "general"):
            generalcli.late_passes(root, out_dir, chosen, over, no_agent, agent)    # what the proofs and questions left
        _heat_stage(root, out_dir, own, no_agent, agent, model=model)
    finally:
        if RUN is not None:
            from . import budget as budget_kept
            for kept_step in budget_kept.KEPT_FIRST + budget_kept.READING:    # kept for the reading and the proofs, not spent: back
                # (a step registers when its module loads: an engine whose lane never imported the provers keeps nothing for them)
                RUN.keep(budget_kept.STEP_OF.get(kept_step, kept_step), 0.0)
        sharedkinds.finished()
    if not taken:
        return
    copied, missing = sharedkinds.take(out_dir, taken, log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
    for k in kinds_pipeline.selected_kinds(copied):
        sm = (kinds_pipeline.load(out_dir, k.name) or {}).get("summary") or {}
        _event("run", "progress", f"kind.{k.name}", f"{k.label}: {sm.get('findings', 0)} findings (run once, by the "
               f"{sharedkinds.PLAN.get('owner')} engine)", {"kind": k.name, "sites": sm.get("sites"), "findings": sm.get("findings"),
                                                            "states": sm.get("states"), "shared_from": sharedkinds.PLAN.get("owner")})
    if missing:
        _kind_stages(root, out_dir, missing, chosen, over, no_agent, fresh, agent, model)
        _heat_stage(root, out_dir, missing, no_agent, agent, model=model)


def _early_kinds(root: Path, other_kinds: list[str]) -> list[str]:
    """The kinds this engine process runs whose verifier measures beside the benches (kind.beside_bench: a sandbox of its
    own) and needs no bench result: started before the first look by a scan that asks nothing."""
    from . import sharedkinds
    from .kinds import pipeline as kinds_pipeline
    own, _ = sharedkinds.split(other_kinds)
    cfg = load_config(root).get("kinds") or {}
    return [k.name for k in kinds_pipeline.selected_kinds(own) if getattr(k, "beside_bench", None) is not None
            and k.beside_bench(kinds_pipeline.context(root, Path("."), k.name, inventory=None, settings=cfg))]


def _kind_stages(root: Path, out_dir: Path, names: list[str], chosen: dict, over: bool, no_agent: bool, fresh, agent: str,
                 model: Optional[str]) -> None:
    """One stage per other kind of finding (kinds/pipeline.run_kind): its rules, the agent for the items the plan chose
    (through the run budget: RUN), its verifier; `<out>/kinds/<name>.json`. A kind that fails never stops the scan."""
    from . import fixgroups, kinds as kinds_mod, stages, verdicts as verdicts_mod
    from .kinds import pipeline as kinds_pipeline
    if not names:
        return
    inv = json.loads((out_dir / "inventory.json").read_text())
    cfg = load_config(root).get("kinds") or {}
    for k in kinds_pipeline.selected_kinds(names):
        console.rule(f"[bold]{k.label.lower()}[/bold]", align="left")
        started = time.monotonic()
        _event("run", "progress", f"kind.{k.name}", f"{k.label}: started", {"kind": k.name})
        ctx = kinds_pipeline.context(root, out_dir, k.name, inventory=inv, settings=cfg, run=RUN, verdicts=verdicts_mod.Store(out_dir),
                                     no_agent=no_agent or RUN is None, fresh=fresh,
                                     log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
        runner = None
        if RUN is not None and not no_agent:
            try:
                from . import agent as agent_mod
                runner = KIND_RUNNER(agent) if KIND_RUNNER else _with_model(agent_mod.get_runner(agent), model)
            except Exception as e:      # noqa: BLE001
                err.print(f"[yellow]  {k.name}: no agent ({e}); its questions stay not asked.[/yellow]")
        got: dict = {}

        def stopped(reason: str, code, k=k) -> None:
            err.print(f"[yellow]  {k.name} stopped ({reason}); the scan continues.[/yellow]")
            _event("run", "progress", f"kind.{k.name}", f"{k.label}: stopped", {"kind": k.name, "error": reason[:120]})
        if not stages.run(f"kind {k.name}", lambda k=k, ctx=ctx, runner=runner: got.update(doc=kinds_pipeline.run_kind(
                _MeasuredKind(k), ctx, chosen=chosen.get(k.queue_kind) if over else None, runner=runner)), out_dir=out_dir, on_fail=stopped):
            continue
        sm = got["doc"]["summary"]
        if getattr(k, "lists_only", False):     # hints, never findings (kinds/smaller)
            n = len(got["doc"].get("candidates") or [])
            console.print(f"  {fixgroups.plural(n, 'item')}" + (" (read from code, not tested; never counted as findings)" if n else
                          ": nothing here clears the bar") + (f"; {got['doc']['coverage']['line']}" if (got["doc"].get("coverage") or {}).get("line") else ""),
                          markup=False, highlight=False)
            _event("run", "progress", f"kind.{k.name}", f"{k.label}: {n} items", {"kind": k.name, "items": n,
                                                                                   "duration_s": round(time.monotonic() - started, 1)})
            continue
        states = " · ".join(f"{n} read from code, not tested" if k.name in ("llm", "listed") and st == "not_judged" else fixgroups.state_count(n, st)
                            for st, n in sm["states"].items() if n)
        console.print(f"  {fixgroups.plural(sm['sites'], sm.get('unit') or 'call site')}, {fixgroups.plural(sm['findings'], 'finding')}"
                      + (f": {states}" if states else "")
                      + (f"; {got['doc']['coverage']['line']}" if (got["doc"].get("coverage") or {}).get("line") else ""),
                      markup=False, highlight=False)
        _event("run", "progress", f"kind.{k.name}", f"{k.label}: {sm['findings']} findings",
               {"kind": k.name, "sites": sm["sites"], "findings": sm["findings"], "states": sm["states"],
                "duration_s": round(time.monotonic() - started, 1)})
    if {"loop", "setup", "regex", "llm"} & set(names):
        # sizes the loop, setup and regex kinds had to assume, and models the llm kind could not read: each with the command that answers it (expected.py)
        from . import expected as expected_mod
        expected_mod.print_questions(out_dir, lambda t: console.print(f"  {t}", markup=False, highlight=False, soft_wrap=True))


class _WithModel:
    """A runner whose calls use the scan's --model unless a call names its own (the kinds call run() without one)."""

    def __init__(self, runner, model: str):
        self._runner, self._model = runner, model

    def __getattr__(self, name):
        return getattr(self._runner, name)

    def run(self, *args, **kw):
        if kw.get("model") is None:
            kw["model"] = self._model
        return self._runner.run(*args, **kw)


def _with_model(runner, model: Optional[str]):
    return _WithModel(runner, model) if model else runner


class _MeasuredKind:
    """A kind whose verifier (it times regexes, starts stand-ins) takes the sandbox's one-at-a-time turn (_measuring), so
    it never runs beside a bench of this scan; everything else is the kind's own."""

    def __init__(self, kind):
        self._kind = kind

    def __getattr__(self, name):
        return getattr(self._kind, name)

    def verify(self, ctx, cands):
        if getattr(self._kind, "beside_bench", None) is not None and self._kind.beside_bench(ctx):
            with KIND_SANDBOX_LOCK:     # a kind with a sandbox of its own: beside the benches, one such kind at a time
                return self._kind.verify(ctx, cands)
        with _measuring("verify"):
            return self._kind.verify(ctx, cands)


def _heat_stage(root: Path, out_dir: Path, names: list[str], no_agent: bool, agent: str, runner=None, run=None,
                model: Optional[str] = None) -> int:
    """Heat's one agent question (heat.py source 4): for each verified finding of the other kinds whose heat is still not
    known after the measured, user and repository sources, "how often does this run and from where?", answered with a
    `path:line` that must exist. Through the run budget and ledger (step `kind_heat`); the answers are stored per finding, so
    a re-run never pays again. Each kind's stage file is then re-ranked. Returns how many were asked."""
    from . import heat as heat_mod, verdicts as verdicts_mod
    from .kinds import pipeline as kinds_pipeline
    run = run if run is not None else RUN
    if not names:
        return 0
    try:
        st = heat_mod.settings_of(load_config(root))
    except ValueError as e:
        err.print(f"[yellow]heat: {e}[/yellow]")
        return 0
    store = verdicts_mod.Store(out_dir)
    inv = json.loads((out_dir / "inventory.json").read_text()) if (out_dir / "inventory.json").exists() else None
    facts = heat_mod.load(out_dir, root=root, config=load_config(root), inventory=inv, verdicts=store)
    docs = {k.name: kinds_pipeline.load(out_dir, k.name) for k in kinds_pipeline.selected_kinds(names)}
    docs = {n: d for n, d in docs.items() if d}
    every = [f for d in docs.values() for f in d.get("findings") or []]
    todo = heat_mod.questions(every, facts)
    asked = 0
    if todo and st["ask"] and not no_agent and run is not None:
        try:
            if runner is None:
                from . import agent as agent_mod
                runner = KIND_RUNNER(agent) if KIND_RUNNER else _with_model(agent_mod.get_runner(agent), model)
            from . import prowner       # a pull request: the change's own findings; the others with the money left
            sc, by_id = prowner.scope(out_dir), prowner.leads(out_dir)
            mine, rest = prowner.split(todo, lambda f: prowner.why(f, sc, by_id))
            todo = mine + (rest if rest and prowner.money_left(run.wrap(runner), "kind_heat", len(rest)) else [])
            from . import sizeplan      # `--area N`: the kinds' verified findings are the wins step's, not this step's
            todo = todo if sizeplan.wins_in_scope(out_dir) else []
            console.print(f"  heat: asking how often {len(todo)} verified finding{'s' if len(todo) != 1 else ''} run", markup=False)
            asked = heat_mod.ask(todo, facts, run.wrap(runner), store, st["items_per_call"],
                                 log=lambda t: console.print(f"  {t}", markup=False, highlight=False))
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
            console.print(f"  heat: the agent step stopped ({type(e).__name__}: {e})", markup=False, highlight=False)
    elif todo:
        console.print(f"  heat: {len(todo)} verified finding{'s' if len(todo) != 1 else ''} with no known rate "
                      f"(not asked: {'--no-agent' if no_agent or run is None else 'heat.ask = false'})", markup=False, highlight=False)
    for name, d in docs.items():
        d["findings"] = heat_mod.annotate(d.get("findings") or [], facts)
        kinds_pipeline.save(out_dir, name, d)
    return asked


# A test sets this to a function (agent name -> runner) so a kind's agent step runs without a real agent CLI.
KIND_RUNNER = None


def _asked_findings(out_dir: Path, run) -> set[str]:
    """The findings the agent answered in this run, which the free measurements before it could not have measured: rank
    candidates not answered before, observed and scenario statements with new variants."""
    out: set[str] = set()
    try:
        rank_data = json.loads((out_dir / "rank.json").read_text())
    except (OSError, ValueError):
        rank_data = {}
    measured = set(_bench_findings(out_dir))
    # a scan that asked nothing (free, --no-agent) answered nothing: the rank.json an earlier paid scan left in the out
    # dir (a hosted repository's state volume) is not this run's answer, and the first look measured it already. Counted,
    # every free scan proved the earlier answers again at two scales (provelarge.py proves what showed something instead)
    for c in rank_data.get("candidates") or [] if run is not None else []:
        if not c.get("answered_before") or c["finding"] not in measured:
            out.add(c["finding"])
    if run is not None and any(c.get("step") == "observed" and c.get("status") == "done" for c in run.calls):
        try:
            obs = json.loads((out_dir / OBSERVED_FILE).read_text())
            out |= {c["finding"] for c in obs.get("candidates") or [] if c.get("variants")}
        except (OSError, ValueError):
            pass
    if run is not None and any(c.get("step") == "scenario" and c.get("status") == "done" for c in run.calls):
        try:
            scen = json.loads((out_dir / SCENARIOS_FILE).read_text())
            out |= {(c.get("bench") or {}).get("finding") for c in scen.get("candidates") or [] if c.get("agent_variants")} - {None}
        except (OSError, ValueError):
            pass
    return out


def _merge_bench(out_dir: Path, first: dict) -> None:
    """bench.json after a second, narrower proof: every finding the first pass measured and the second did not, kept as the
    first measured it, at each scale; the second pass's findings replace the first's. The first pass's advisor, loop and
    group records are kept (the second did not run them)."""
    from . import bench as bench_mod
    try:
        second = json.loads((out_dir / "bench.json").read_text())
    except (OSError, ValueError):
        (out_dir / "bench.json").write_text(json.dumps(first, indent=1, ensure_ascii=False))
        return
    merged = dict(second)
    scales = []
    for i, sc in enumerate(second.get("scales") or []):
        old = (first.get("scales") or [])[i] if i < len(first.get("scales") or []) else {}
        have = {f.get("finding") for f in sc.get("findings") or []}
        tables = {t.get("name"): t for t in old.get("tables") or []}
        tables.update({t.get("name"): t for t in sc.get("tables") or []})
        scales.append({**old, **sc, "findings": list(sc.get("findings") or []) + [f for f in old.get("findings") or [] if f.get("finding") not in have],
                       "tables": list(tables.values())})
    merged["scales"] = scales or first.get("scales") or []
    for k in ("advisor", "loops", "groups"):
        if first.get(k) and not second.get(k):
            merged[k] = first[k]
    merged["passes"] = [{"generated_at": first.get("generated_at"), "kind": "measure_first"},
                        {"generated_at": second.get("generated_at"), "kind": "agent_answers"}]
    merged["summary"] = bench_mod.summary(merged)
    (out_dir / "bench.json").write_text(json.dumps(merged, indent=1, ensure_ascii=False))


def _anything_to_bench(root: Path, out_dir: Path, engine: str | None = None) -> bool:
    """Whether bench has something to measure with no rank.json: production statements, scenario statements, join variants."""
    try:
        obs = _observed_stage(root, out_dir, None)
        scen = _scenarios_stage(root, out_dir, None, obs)
        joins = _joins_stage(root, out_dir, None)
    except typer.Exit:
        return False
    if (obs or {}).get("candidates") or (scen or {}).get("runnable") or (joins or {}).get("candidates"):
        return True
    try:
        return _loops_on_schema(root, out_dir, engine) is not None   # loop members runnable on the repository's own schema
    except Exception:       # noqa: BLE001
        return False


def _sandbox_estimate(out_dir: Path) -> dict | None:
    """The sandbox time the proof is planned to take: from this out dir's last bench (its `timing`, else its duration,
    scaled by the candidates now), else bench.SECONDS_PRIOR per unit of work. None before anything is ranked or measured."""
    from . import bench as bench_mod

    def read(name: str) -> dict | None:
        try:
            return json.loads((out_dir / name).read_text()) if (out_dir / name).exists() else None
        except (OSError, ValueError):
            return None
    rank, prev, obs = read("rank.json"), read("bench.json"), read(OBSERVED_FILE)
    adv = (((read(ADVISOR_FILE) or {}).get("engines") or {}).get("postgres") or {}).get("table_suggestions") or []
    cands = len((rank or {}).get("candidates") or []) + len((obs or {}).get("candidates") or [])
    tables = len({d["name"] for d in (rank or {}).get("table_definitions") or []} | {t for c in (obs or {}).get("candidates") or [] for t in c.get("tables") or []})
    if not cands and not prev:
        return None
    if prev and prev.get("duration_s") and not prev.get("partial"):
        before = int(((prev.get("timing") or {}).get("candidates")) or (prev.get("summary") or {}).get("candidates") or 0)
        scale = (cands / before) if before and cands else 1.0
        mid = float(((prev.get("timing") or {}).get("total_s")) or prev["duration_s"]) * max(min(scale, 4.0), 0.25)
        return {"low_s": int(mid * 0.8), "high_s": int(mid * 1.3), "basis": "learned"}
    idx = sum(1 for c in (rank or {}).get("candidates") or [] for v in c.get("variants") or [] if v.get("kind") == "index")
    return bench_mod.estimate_seconds(cands, tables, 2, idx, len(adv), prev)


def _budget_after(out_dir: Path) -> dict | None:
    """The last scan's budget summary (agent_plan.json `after`), as findings.json `agent_budget` keeps it."""
    try:
        s = (json.loads((out_dir / "agent_plan.json").read_text()) if (out_dir / "agent_plan.json").exists() else {}).get("after")
    except (OSError, ValueError):
        return None
    if not isinstance(s, dict):
        return None
    plan = json.loads((out_dir / "agent_plan.json").read_text())
    aside = plan.get("sandbox_set_aside") or []
    # what the free sandbox pass set aside before any spend, by why (the bench's finding name left out of the reason)
    why = Counter(str(x.get("why") or "").split(" (")[0] for x in aside if isinstance(x, dict))
    return {k: v for k, v in s.items() if k != "not_asked_items"} | {"not_asked_items": (s.get("not_asked_items") or [])[:200],
                                                                      "sandbox_set_aside": {"items": len(aside), "why": dict(why)},
                                                                      "ask": _ask_summary(out_dir)}


def _ask_summary(out_dir: Path) -> dict:
    """`[scan] ask` of the last scan, for agent_budget: with "flagged", the counts of ask_flags.json (measured, flagged,
    nothing flagged, not measured, not measurable, left out) and one compact line; every site is in ask_flags.json."""
    from . import askflags
    flags = askflags._load(out_dir / askflags.FILE)
    if not isinstance(flags, dict):
        return {"mode": "all"}
    return {"mode": "flagged", "line": askflags.line(flags), **(flags.get("counts") or {}), "rules": flags.get("rules") or {},
            "left_out": (flags.get("asked") or {}).get("left_out", 0)}


def _write_budget_summary(out_dir: Path, s: dict, plan_doc: dict) -> None:
    """The after summary into agent_plan.json (`after`) and findings.json (`agent_budget`), for the report and the bundle."""
    plan_doc = {**plan_doc, "after": s}
    try:
        (out_dir / "agent_plan.json").write_text(json.dumps(plan_doc, indent=1, ensure_ascii=False))
    except OSError:
        pass
    path = out_dir / "findings.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            data["agent_budget"] = {k: v for k, v in s.items() if k != "not_asked_items"} | {"not_asked_items": s["not_asked_items"][:200],
                                                                                    "ask": _ask_summary(out_dir)}
            from . import scanparts     # this scan's spend per part (scanparts.py), now that it is known
            if data.get("parts"):
                data["parts"] = scanparts.with_spend(data["parts"], s.get("spent_by_step"))
            path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        except (OSError, ValueError):
            pass
    from . import scanparts
    scanparts.finished(out_dir, s.get("spent_by_step"))
    for line in scanparts.lines(scanparts.with_spend(scanparts.block(out_dir, _findings_or_empty(out_dir)), s.get("spent_by_step"))):
        console.print(line, markup=False, highlight=False, soft_wrap=True)


def _findings_or_empty(out_dir: Path) -> dict:
    try:
        return json.loads((out_dir / "findings.json").read_text())
    except (OSError, ValueError):
        return {}


@app.command()
def coverage(
    path: Path = typer.Argument(Path("."), help="An out directory (single engine, or `--engine auto` with engines.json), or the "
                                                "repository that was scanned (its stage files are then in its out dir in CodeCop's state dir)."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding the stage files, when PATH is the repository."),
    check: bool = typer.Option(False, "--check", help="Exit 1 when the judged share is under [coverage] min_judged_share, or dropped "
                                                      "more than [coverage] max_drop points against the previous scan of the branch."),
    as_json: bool = typer.Option(False, "--json", help="The repository coverage object as JSON."),
    sites: bool = typer.Option(False, "--sites", help="With --json: one row per query or write site, with its stage, reason and outcome."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root, to count the sites discovery missed for an inventory "
                                                             "from before discover stored them. Default: the root the inventory names."),
    previous: Optional[Path] = typer.Option(None, "--previous", help="A `codecop coverage --json` file of an earlier scan to compare with, "
                                                                     "instead of this out directory's coverage_history.json."),
    detail: bool = typer.Option(False, "--detail", help="Also print the discovery funnel (found, resolved, examined) of each engine."),
    fmt: str = typer.Option("table", "--format", help="table or json (json = --json)."),
) -> None:
    """The judged share of every query and write call site (D), its funnel and why every other site was not judged."""
    from . import coverage as coverage_mod, engines

    if (path / "inventory.json").exists() or (path / "engines.json").exists():
        root, out_dir = path.resolve(), out or path
        inv_doc = coverage_mod._load(coverage_mod.out_layout(out_dir)[0] / "inventory.json") or {}
        cfg_root = Path((inv_doc.get("repo") or {}).get("root") or root)
    else:
        root, out_dir = _stage_dir(path, out)
        cfg_root = root
    cov_settings = coverage_mod.coverage_settings(load_config(cfg_root).get("coverage") if cfg_root.is_dir() else None)
    repo_cov = coverage_mod.from_out_dir(out_dir, repo, with_sites=sites, settings=cov_settings)
    if repo_cov is None:
        err.print(f"[red]No inventory.json in {out_dir}.[/red] Run `codecop discover` or `codecop scan` first.")
        raise typer.Exit(2)
    if previous is not None:
        prev_doc = json.loads(previous.read_text())
        prev = {"judged_share": prev_doc.get("judged_share"), "commit": (prev_doc.get("repo") or {}).get("commit", "")}
        coverage_mod.remember(out_dir, repo_cov, int(cov_settings["history"]))
    else:
        prev = coverage_mod.remember(out_dir, repo_cov, int(cov_settings["history"]))
    passed, check_lines = coverage_mod.check(repo_cov, cov_settings, prev)
    if as_json or fmt == "json":
        print(json.dumps({**repo_cov, "previous": prev, **({"check": {"passed": passed, "lines": check_lines,
                                                                        "settings": cov_settings}} if check else {})}, ensure_ascii=False))
        if check and not passed:
            raise typer.Exit(1)
        return
    r = repo_cov["repo"]
    console.print(f"[bold]codecop coverage[/bold] {out_dir}    {r.get('name', '')} @ {str(r.get('commit', ''))[:7]} · "
                  f"{' + '.join(engines.get(e).label for e in repo_cov['engines_scanned']) or 'no engine scanned'}", highlight=False)
    from . import coverage_parts     # what failed first, then per engine and part (coverage_parts.py)
    for line in coverage_parts.lines(repo_cov):
        console.print(line, highlight=False, markup=False, soft_wrap=True, style="yellow" if line.startswith("Run budget") else "red")
    for line in coverage_mod.text_lines(repo_cov, prev, cov_settings):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    for line in [""] + coverage_parts.text_lines(repo_cov):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    if check:
        console.print()
        for line in check_lines:
            console.print(line, highlight=False, markup=False, style=None if passed else "red")
        if not passed:
            raise typer.Exit(1)
    if not detail:
        return
    from .ledger import detail_lines     # the leads carried from earlier scans of unchanged files
    for line in detail_lines((repo_cov.get("checked") or {}).get("ledger")):
        console.print(line, highlight=False, markup=False, soft_wrap=True)
    top = coverage_mod.out_layout(out_dir)[0]
    inventory = json.loads((top / "inventory.json").read_text())
    for eng_dir in ([top / (e.get("dir") or e.get("engine")) for e in (coverage_mod._load(top / "engines.json") or {}).get("engines") or []]
                    or [out_dir]):
        _coverage_detail(inventory, eng_dir)


def _repository_coverage(root: Path, out_dir: Path, data: dict) -> bool:
    """Puts the repository coverage (coverage.repository, for the whole repository even in one engine's directory of an
    `--engine auto` scan) into findings.json's `coverage.repository` and remembers it in coverage_history.json. Never
    raises: a report is written without it."""
    from . import coverage as coverage_mod

    if not isinstance(data.get("coverage"), dict):
        return False
    try:
        cov = coverage_mod.from_out_dir(out_dir)
        if cov is None:
            return False
        settings = coverage_mod.coverage_settings(load_config(root).get("coverage"))
        prev = coverage_mod.remember(out_dir, cov, int(settings["history"]))
        cov["previous_judged_share"] = prev.get("judged_share") if prev else None
        data["coverage"]["repository"] = cov
        return True
    except Exception as exc:  # noqa: BLE001 - the report must not fail on its coverage count
        err.print(f"[yellow]Repository coverage not counted: {exc}[/yellow]")
        return False


def _coverage_detail(inventory: dict, out_dir: Path) -> None:
    """The discovery funnel of one engine's run (found, resolved, examined, benchmarked), for `codecop coverage --detail`."""
    from . import coverage as coverage_mod

    console.print()

    def optional(name: str) -> dict | None:
        target = out_dir / f"{name}.json"
        return json.loads(target.read_text()) if target.exists() else None

    ranked = optional("rank")
    cov = coverage_mod.from_stages(inventory, ranked, optional("profile"), optional("bench"), _facts(out_dir, (ranked or {}).get("engine")))
    console.print(f"[bold]{inventory['repo']['name']}[/bold] {(ranked or {}).get('engine', '')}: {cov['files']['scanned']:,} files scanned, "
                  f"{cov['files']['with_sql']:,} with SQL, {cov['sites']['found']:,} call sites")
    for rows in coverage_mod.table_rows(cov).values():
        table = Table(box=None, pad_edge=False, title_justify="left")
        for i, col in enumerate(rows[0]):
            table.add_column(col, justify="left" if i == 0 or col == "by engine" else "right", overflow="fold")
        for row in rows[1:]:
            table.add_row(*row)
        console.print(table)
        console.print()
    ep = cov["entry_points"]
    if ep["sites_with_more_origins"]:
        console.print(f"[dim]Entry-point counts after 'reach SQL' are lower bounds: {ep['sites_with_more_origins']} examined sites have "
                      f"more entry points than discover keeps per site.[/dim]")
    if cov["ranked"] is None:
        console.print("[dim]No rank.json: nothing was examined yet.[/dim]")


@app.command()
def show(
    finding: str = typer.Argument(..., help="Finding to show, for example Q-003."),
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out"),
) -> None:
    """One finding: the code location, the problem, and the numbers before and after."""
    from .report import human, human_bytes

    _, out_dir = _stage_dir(path, out)
    data = _load_stage(out_dir, "findings", "report")
    f = next((x for x in data["findings"] if x["finding"].lower() == finding.lower() or x["id"] == finding), None)
    if f is None:
        err.print(f"[red]No finding {finding}.[/red] Known: {', '.join(x['finding'] for x in data['findings'])}")
        raise typer.Exit(2)
    console.print(f"[bold]{f['finding']} · {f['title']}[/bold]  [{f['status']}, severity {f['severity']}, {f['evidence_tier']}]")
    console.print(f"{f['site']['file']}:{f['site']['line']} in {f['site']['symbol'] or 'module'}\n")
    origin = f.get("origin") or {}
    console.print(f"Runs from: {_origin_label(origin)} [{origin.get('role', 'unknown')} code] · {origin.get('frequency_label', '')}", markup=False)
    for a in f.get("access") or []:
        marks = ", ".join(f"{x['column']} ({x['key']})" for x in a["filters"]) or "none"
        keyed = (f"sorted by ({', '.join(a['order_by'])})" if a.get("indexes") is None else
                 "indexes: " + ("; ".join(f"{i['name']} ({', '.join(i['columns'])}) {i['state']}" for i in a["indexes"]) or "none"))
        console.print(f"{a['table']}: {keyed}; filters: {marks}", markup=False)
    for c in f.get("causes") or []:
        console.print(f"  - {c['code']}{' ' + c['column'] if c.get('column') else ''}: {c.get('detail', '')}", markup=False)
    console.print()
    console.print("[bold]Query as benchmarked[/bold]")
    console.print(f["baseline_sql"], markup=False, highlight=False)
    if f["params"]:
        console.print("Parameters: " + ", ".join(f"{k} = {v}" for k, v in f["params"].items()), markup=False)
    for v in f["variants"]:
        console.print(f"\n[bold]{v['kind']}[/bold]: {v['verdict']} ({v['delivery']})")
        console.print(v.get("change", ""), markup=False)
        table = Table()
        for col in ("table rows", "rows read", "bytes read", "marks", "time"):
            table.add_column(col, justify="right")
        for s in v["scales"]:
            b, m = s["baseline"], s["variant"]
            if m and m.get("ok"):
                table.add_row(human(s["rows"]), f"{human(b['read_rows'])} -> {human(m['read_rows'])}",
                              f"{human_bytes(b['read_bytes'])} -> {human_bytes(m['read_bytes'])}",
                              f"{b['selected_marks']}/{b['total_marks']} -> {m['selected_marks']}/{m['total_marks']}",
                              f"{b['duration_ms']:.0f} -> {m['duration_ms']:.0f} ms")
        if table.row_count:
            console.print(table)
        else:
            console.print(v["reason"], markup=False)
        if v.get("storage_delta_bytes", 0) > 0:
            console.print(f"Extra storage in the sandbox: {human_bytes(v['storage_delta_bytes'])}")
        for stmt in v.get("setup_sql") or []:
            console.print(stmt, markup=False, highlight=False)


@app.command()
def doctor(
    path: Optional[Path] = typer.Argument(None, help="A scanned repository: also say which server version its scan will be benchmarked on."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
) -> None:
    """Check what a scan needs: container runtime, sandbox images, agent CLI, disk space.

    Per engine: the versions the sandbox supports, the image a scan uses when a repository names no version, and the
    images already pulled. With PATH: the version that repository targets and the one it will be benchmarked on,
    which is another when the repository targets a server older than the sandbox supports."""
    import shutil
    import subprocess

    ok = True

    def line(good: bool, label: str, detail: str) -> None:
        console.print(f"  {'[green]ok[/green]  ' if good else '[red]fail[/red]'} {label}: {detail}")

    runtime = None
    from .engines.base import runtime_on_path
    for name in ("docker", "podman"):
        if runtime_on_path(name):
            running = subprocess.run([name, "info"], capture_output=True).returncode == 0
            line(running, name, "running" if running else "installed but not running")
            runtime = runtime or (name if running else None)
    if runtime is None:
        ok = False
        line(False, "container runtime", "Docker or Podman must be installed and running for the sandbox")
    else:
        from . import engines
        # one sandbox image per engine: an engine whose image is missing cannot be benchmarked, the others still can
        pulled = []
        root = path.resolve() if isinstance(path, Path) else None
        inv_path = ((out if isinstance(out, Path) else None) or (statedir.default_out(root) if root else None))
        inv = json.loads((inv_path / "inventory.json").read_text()) if inv_path and (inv_path / "inventory.json").exists() else None
        if root and inv is None:
            console.print(f"  [yellow]note[/yellow] no inventory.json in {inv_path}: run `codecop discover` to see which version this repository targets")
        for name in engines.supported():
            eng = engines.get(name)
            if eng.in_process:
                line(True, f"{eng.label} sandbox", eng.supported_text() + "; no image needed")
                continue
            have = subprocess.run([runtime, "image", "inspect", eng.doctor_image], capture_output=True).returncode == 0
            line(have, f"{eng.label} sandbox image", (eng.doctor_image if have else
                 f"{eng.doctor_image} is not pulled: `{runtime} pull {eng.doctor_image}`")
                 + f" (the default: used when a repository names no version). Supported: {eng.supported_text()}")
            local = subprocess.run([runtime, "images", "--format", "{{.Repository}}:{{.Tag}}", eng.image.split("/", 1)[-1]],
                                   capture_output=True, text=True).stdout.split()
            tags = sorted({t.rsplit(":", 1)[-1] for t in local if t.rsplit(":", 1)[0].endswith(eng.image.split("/", 1)[-1])} - {"<none>"},
                          key=lambda t: (engines.version_numbers(t) or (10 ** 6,), t))
            if tags:
                console.print(f"        {eng.label} images already pulled: {', '.join(tags)}. A repository's own version is pulled on first use.")
            if have:
                pulled.append(eng.doctor_image)
            if root and (inv or load_config(root).get("engine", {}).get("version")):
                requested, source = _target_version(root, inv, name, None)
                if requested:
                    plan = eng.resolve_version(requested, source)
                    there = engines.image_ready(plan["image"], runtime, pull=False)[0]
                    line(there, f"{eng.label} for this repository",
                         f"targets {requested} ({source}); benchmarked on {plan['version']}, image {plan['image']}"
                         + ("" if there else f" is not pulled: `{runtime} pull {plan['image']}` (a scan pulls it before the first agent call)")
                         + (f". {plan['note'][0].upper() + plan['note'][1:]}" if plan["note"] else ""))
        ok = ok and bool(pulled)
        if pulled:
            df = subprocess.run([runtime, "run", "--rm", "--entrypoint", "df", pulled[0], "-Pk", "/"], capture_output=True, text=True)
            try:
                free_gb = int(df.stdout.strip().splitlines()[-1].split()[3]) / 1e6
                line(free_gb >= 5, "sandbox disk", f"{free_gb:.1f} GB free" + ("" if free_gb >= 5 else ": under 5 GB, large benchmarks will fail"))
                ok = ok and free_gb >= 1
            except (IndexError, ValueError):
                line(False, "sandbox disk", "could not measure")
        else:
            line(False, "sandbox disk", "could not measure: no sandbox image is pulled")
    # kinds of finding with engines of their own (the regex kind: one engine per language runtime); never a failure
    from . import kinds as kinds_mod
    for k in kinds_mod.all_kinds():
        for good, label, detail in (getattr(k, "doctor", None) or (lambda: []))():
            console.print(f"  {'[green]ok[/green]  ' if good else '[yellow]none[/yellow]'} {k.label.lower()} {getattr(k, 'doctor_word', 'engine')} {label}: "
                          + __import__("rich.markup", fromlist=["escape"]).escape(detail or "available")
                          + ("" if good else f" ({getattr(k, 'doctor_missing', 'its patterns are reported as could not be judged')})"),
                          markup=True, highlight=False)
    # the agent a paid step would run now (--agent, CODECOP_AGENT, [agent] provider), its model, and the other providers
    from . import agent as agent_mod
    if root:
        agent_mod.configure(load_config(root).get("agent"))
    try:
        st = agent_mod.status()
        line(st["ok"], f"agent {st['agent']} ({st['provider']})", f"model {st['model']}; " + (
            f"{st['how']}" if st["installed"] else f"the {st['binary']} CLI is not installed (needed for rank and profile)"))
        ok = ok and st["installed"]
        if st["ok"]:
            console.print(f"  [yellow]note[/yellow] {agent_mod.runner_class()().billing_note()}", highlight=False)
        for name in agent_mod.RUNNERS:
            other = agent_mod.status(name)
            if name != st["agent"]:
                console.print(f"  {'[green]ok[/green]  ' if other['ok'] else '[yellow]none[/yellow]'} agent {name} ({other['provider']}, optional): "
                              + (other["how"] if other["installed"] else f"the {other['binary']} CLI is not installed"), highlight=False)
    except agent_mod.AgentError as e:
        line(False, "agent", str(e))
        ok = False
    raise typer.Exit(0 if ok else 1)


@app.command()
def login(server: Optional[str] = typer.Option(None, "--server", help="Server URL. Default: CODECOP_SERVER, the saved one, or https://app.codecop.dev.")) -> None:
    """Pair this machine with your CodeCop account (opens the browser)."""
    import webbrowser
    from . import client as api

    url = api.server_url(server)
    c = api.Client(url)
    try:
        start = c.device_start()
        console.print(f"Open [bold]{start['verification_uri']}[/bold] and enter the code [bold]{start['user_code']}[/bold]")
        webbrowser.open(start.get("verification_uri_complete") or start["verification_uri"])
        granted = c.device_poll(start)
    except api.ApiError as e:
        err.print(f"[red]Login failed:[/red] {e}")
        raise typer.Exit(1)
    where = api.store_token(url, granted["access_token"])
    orgs = granted.get("orgs") or []
    org = orgs[0]["slug"] if len(orgs) == 1 else ""
    if len(orgs) > 1:
        for i, o in enumerate(orgs, start=1):
            console.print(f"  {i}. {o['name']} ({o['slug']})")
        org = orgs[typer.prompt("Which organisation should this CLI use?", type=int, default=1) - 1]["slug"]
    settings = api.load_settings()
    settings.pop("team", None)          # the key's name before organisations
    settings.update(server=url, org=org)
    api.save_settings(settings)
    console.print(f"Signed in as {granted['user']['email']}, organisation {org or '(none)'}. Token stored in {where}.")
    for line in granted.get("next") or []:
        console.print(str(line), markup=False, highlight=False)


@app.command()
def logout(server: Optional[str] = typer.Option(None, "--server")) -> None:
    """Remove the stored token for the server."""
    from . import client as api

    api.forget_token(api.server_url(server))
    console.print("Signed out on this machine.")


@app.command()
def push(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out"),
    server: Optional[str] = typer.Option(None, "--server"),
    org: Optional[str] = typer.Option(None, "--org", help="Organisation slug. Default: the one chosen at login."),
    dry_run: bool = typer.Option(False, "--dry-run", help="List exactly what would be sent and stop."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask before uploading."),
    include_unmatched_queries: bool = typer.Option(False, "--include-unmatched-queries",
                                                   help="Also send the older list of real queries that match no call site (unmatched_queries). "
                                                   "Their text goes up anyway unless observed text is off."),
    observed_text: bool = typer.Option(True, "--observed-text/--no-observed-text",
                                       help="Send the normalized text of the statements production ran (every literal is `?`, database "
                                       "prefixes removed). Default on; [push] observed_text = false in codecop.toml turns it off for good."),
    resume: bool = typer.Option(False, "--resume", help="Continue the upload that did not finish: only the parts the server "
                                "does not have are sent. A plain `codecop push` does the same when it finds one."),
    cancel: bool = typer.Option(False, "--cancel", help="Give up the upload that did not finish: the parts already sent "
                                "are dropped and its run is shown as abandoned."),
) -> None:
    """Upload the last run to the organisation's console. --dry-run lists what is sent and what stays.

    Settings under the push table of codecop.toml: observed_text (send the normalized text of the statements production ran,
    default true), observed_text_max_chars (each such text is cut at this many characters in the upload, default 20000)."""
    from . import client as api

    _, out_dir = _stage_dir(path, out)
    engine_subs = api.engine_dirs(out_dir) if not (resume is True or cancel is True) else []
    if engine_subs:
        # the root of a multi-engine scan: every engine that reached its report is uploaded, each as its own run
        console.print(f"{out_dir} holds a scan of {len(engine_subs)} engine(s) with a report: "
                      + ", ".join(s.name for s in engine_subs) + "; each is uploaded as its own run.")
        for sub in engine_subs:
            console.rule(f"[bold]{sub.name}[/bold]", align="left")
            push(path=path, out=sub, server=server, org=org, dry_run=dry_run is True, yes=yes is True,
                 include_unmatched_queries=include_unmatched_queries is True, observed_text=observed_text is not False,
                 resume=False, cancel=False)
        return
    url = api.server_url(server)
    pending = api.load_upload_state(out_dir)
    if pending and pending.get("server") != url:
        pending = None
    if cancel:
        if not pending:
            console.print(f"No unfinished upload to {url} is recorded in {out_dir}.")
            return
        token = api.load_token(url)
        if not token:
            err.print("[red]Not signed in.[/red] Run `codecop login` first, or set CODECOP_TOKEN in CI.")
            raise typer.Exit(1)
        try:
            api.Client(url, token).cancel_upload(pending["run_id"], "Upload cancelled with `codecop push --cancel`.")
        except api.ApiError as e:
            if e.status != 404:         # the run is gone from the server: nothing left to cancel
                err.print(f"[red]Could not cancel:[/red] {e}")
                raise typer.Exit(1)
        api.clear_upload_state(out_dir)
        console.print(f"Cancelled. The run is shown as abandoned: [bold]{pending.get('url', pending['run_id'])}[/bold]")
        return
    if resume and not pending:
        err.print(f"[red]Nothing to resume:[/red] no unfinished upload to {url} is recorded in {out_dir}. Run `codecop push`.")
        raise typer.Exit(1)
    try:
        push_cfg = api.push_settings(load_config(path.resolve()).get("push"))
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    if observed_text is False:
        push_cfg["observed_text"] = False
    try:
        bundle, events = api.build_bundle(out_dir, include_unmatched_queries=include_unmatched_queries is True,
                                          observed_text=push_cfg["observed_text"], observed_text_max_chars=push_cfg["observed_text_max_chars"],
                                          learnings_root=path.resolve(), artifacts=push_cfg["artifacts"],
                                          max_artifact_bytes=push_cfg["max_artifact_bytes"])
    except FileNotFoundError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    forbidden = api.find_forbidden(bundle)
    if forbidden:
        err.print(f"[red]Refusing to upload:[/red] the run files contain {', '.join(forbidden[:5])}")
        raise typer.Exit(1)
    from . import changed as changed_mod
    if changed_mod.scope_of(out_dir) is not None:
        err.print("[red]Refusing to upload:[/red] this is a `--changed-since` scan. It ranked only what one change touches, and "
                  "the console would take it for the project's latest run.")
        raise typer.Exit(1)
    packed = api.pack(bundle)
    console.print(f"[bold]This would be sent to {url}:[/bold]")
    for item in api.describe_upload(bundle, packed):
        console.print(f"  - {item}")
    if dry_run:
        return
    token = api.load_token(url)
    if not token:
        err.print("[red]Not signed in.[/red] Run `codecop login` first, or set CODECOP_TOKEN in CI.")
        raise typer.Exit(1)
    settings = api.load_settings()
    if not yes and not api.has_consent(settings, url, bundle["repo"]["name"]):
        if not typer.confirm("Upload this to your organisation's console? (asked once per repository)", default=False):
            raise typer.Exit(0)
        api.record_consent(settings, url, bundle["repo"]["name"])
    c = api.Client(url, token)
    started = time.monotonic()

    def progress(done: int, total: int, resumed: int) -> None:
        if resumed:
            console.print(f"  Continuing: the server already has {resumed} of {total} parts.")
        elif total > 1 and err.is_terminal:
            err.print(f"  sent part {done} of {total}", end="\r")

    def send(run_id: str, run_url: str) -> dict:
        # Written before the first byte, so whatever happens next can be continued or cancelled.
        api.save_upload_state(out_dir, {"server": url, "project": bundle["repo"]["name"], "run_id": run_id, "url": run_url,
                                        "sha256": packed.sha256})
        return c.upload_bundle(run_id, bundle, packed=packed, on_progress=progress)

    # A scan that reported live already has a run on this server, and so does a push that did not finish: the
    # upload goes to that run, not to a second one.
    state = live.load_state(out_dir) or {}
    attached = state.get("server") == url and state.get("project") == bundle["repo"]["name"]
    if pending and pending.get("project") != bundle["repo"]["name"]:
        pending = None
    run = done = None
    try:
        for known in ([pending] if pending else []) + ([state] if attached else []):
            try:
                done = send(known["run_id"], known.get("url", ""))
                run = {"run_id": known["run_id"], "url": known.get("url", "")}
                break
            except api.ApiError as e:
                if e.status != 404:     # the run was deleted on the server: start a new one
                    raise
        if run is None:
            from .siblings import project_name
            run = c.create_run({**bundle, "project": project_name(path.resolve(), load_config(path.resolve()))},
                               org or api.org_setting(settings), heartbeat_s=api.UPLOAD_HEARTBEAT_S)
            if events:
                c.send_events(run["run_id"], events)
            done = send(run["run_id"], run.get("url", ""))
    except api.ApiError as e:
        err.print(f"[red]Upload failed:[/red] {e}")
        if e.status == 413 or e.code in ("invalid_bundle", "invalid_json", "forbidden_field", "unsupported_schema_version"):
            # The server will not take this bundle as it is; sending it again changes nothing.
            api.clear_upload_state(out_dir)
            err.print("Nothing was stored. The run this push created is shown as abandoned, with this reason.")
        elif api.load_upload_state(out_dir):
            err.print("The parts that arrived are kept. `codecop push --resume` sends the rest; `codecop push --cancel` gives up "
                      "and marks the run abandoned. Left alone, the run is shown as stalled and then abandoned.")
        raise typer.Exit(1)
    api.clear_upload_state(out_dir)
    took = time.monotonic() - started
    console.print(f"Uploaded {done.get('findings', 0)} findings and {done.get('call_sites', 0):,} call sites "
                  f"({len(packed.body) / 1e6:.1f} MB compressed, {took:.1f} s).")
    for g in done.get("unread_libraries") or []:
        console.print(f"  [yellow]{g.get('said')}[/yellow]")
    for g in done.get("patched") or []:
        console.print(f"  {g.get('said')}", markup=False, highlight=False)
    console.print(f"Dashboard: [bold]{done.get('url') or run.get('url')}[/bold]")


from .dbcli import db_app  # noqa: E402

app.add_typer(db_app, name="db")
from .projectcli import project_app, repos_app  # noqa: E402
app.add_typer(project_app, name="project")
app.add_typer(repos_app, name="repos")
from .connectionscli import connections_app  # noqa: E402
app.add_typer(connections_app, name="connections")
from . import managecli  # noqa: E402
for _name, _sub in (("findings", managecli.findings_app), ("jobs", managecli.jobs_app), ("budget", managecli.budget_app),
                    ("runs", managecli.runs_app), ("shares", managecli.shares_app), ("people", managecli.people_app),
                    ("tokens", managecli.tokens_app), ("db-connections", managecli.dbconn_app), ("settings", managecli.settings_app)):
    app.add_typer(_sub, name=_name)

from .heatcli import heat_app  # noqa: E402
from .verifycli import verify_cmd  # noqa: E402
app.command("verify")(verify_cmd)
from .reviewcli import review_cmd  # noqa: E402
app.command("review")(review_cmd)
from .reviewcli import likely_cmd  # noqa: E402
app.command("likely")(likely_cmd)
from .attributioncli import attribution_cmd  # noqa: E402

app.command("attribution")(attribution_cmd)
from .historycli import history_cmd  # noqa: E402

app.command("history")(history_cmd)

app.add_typer(heat_app, name="heat")
from .archmap.cli import arch_app  # noqa: E402
app.add_typer(arch_app, name="arch")
from .huntcli import hunt_cmd  # noqa: E402

app.command("hunt")(hunt_cmd)
from .findcli import finders_cmd  # noqa: E402

app.command("finders")(finders_cmd)
from .provecli import prove_cmd  # noqa: E402
from .censuscli import census_cmd  # noqa: E402

app.command("census")(census_cmd)

__import__(f"{__package__}.proofs.cli", fromlist=["register"]).register(app)  # prove list|run|block|status; else the lead prover (prove_cmd)
from .learncli import learn_app  # noqa: E402

app.add_typer(learn_app, name="learn")
from .ticketcli import ticket_app  # noqa: E402
from .buildscli import builds_app  # noqa: E402
app.add_typer(builds_app, name="builds")

app.add_typer(ticket_app, name="ticket")
from .skillcli import skill_app  # noqa: E402
from .checkscli import checks_app  # noqa: E402
app.add_typer(checks_app, name="checks")

app.add_typer(skill_app, name="skill")
from .datacli import data_app  # noqa: E402

app.add_typer(data_app, name="data")

from .apply.cli import apply as _apply  # noqa: E402
from .grantscript import grant_script as _grant_script  # noqa: E402

app.command("apply")(_apply)
db_app.command("grant-script")(_grant_script)
from .schemacli import schema_check as _schema_check  # noqa: E402

db_app.command("schema-check")(_schema_check)
from .cicmd import ci_app  # noqa: E402

app.add_typer(ci_app, name="ci")
from .families.cli import families_app  # noqa: E402

app.add_typer(families_app, name="families")
from .execcli import exec_app  # noqa: E402

app.add_typer(exec_app, name="exec")
from .assist_cli import register as _assist_register  # noqa: E402

_assist_register(app)       # check, plan, asks, sandbox (agent assist, docs/mcp.md)
__import__(f"{__package__}.verifyone", fromlist=["register"]).register(app)  # noqa: E402 -- verify-one (a hosted check of a change)


if __name__ == "__main__":
    # `python -m codecop.cli`: run the module the other modules import, not this __main__ copy, so the run-wide globals
    # they read (RUN, POOL, ...) are the ones the scan sets; else every step outside this file sees no run and is skipped
    from codecop.cli import app as _app
    _app()
