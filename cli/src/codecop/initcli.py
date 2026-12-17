"""Guided setup in a terminal. No interactive reads from the MCP transport."""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn, ProgressColumn
from rich.table import Column
from rich.text import Text

from . import localprojects, agent, client, onboarding as setup, siblings, statedir
from .workevents import setup_issue

ui = Console(stderr=True, markup=False)


def duration(seconds):
    minutes, seconds = divmod(math.ceil(seconds), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


class Remaining(ProgressColumn):
    def render(self, task):
        left = task.total - (task.elapsed or 0)
        return Text(f"~{duration(left)} left" if left > 0 else "estimate exceeded", style="dim")


def progress_line():
    return Progress(SpinnerColumn(style="cyan"),
                    TextColumn("{task.description}", markup=False,
                               table_column=Column(ratio=1, no_wrap=True, overflow="ellipsis")),
                    TimeElapsedColumn(), Remaining(), console=ui, transient=True, expand=True)


def init_cmd(path: Path = typer.Argument(Path("."), exists=True, file_okay=False),
             local: bool = typer.Option(False, "--local", help="Keep this checkout local even if signed in."),
             yes: bool = typer.Option(False, "--yes", "-y", help="No prompts, login, uploads or model calls."),
             sibling: Optional[list[Path]] = typer.Option(None, "--sibling", exists=True, file_okay=False,
                                                         help="Add a checkout to this project. Repeat for more repositories."),
             project: Optional[str] = typer.Option(None, "--project", help="Local project name."),
             no_map: bool = typer.Option(False, "--no-map", help="Skip architecture mapping."),
             rebuild: bool = typer.Option(False, "--rebuild", help="Refresh even a previously built map.")):
    """Discover this project, confirm useful facts and map its architecture."""
    run(path.resolve(), local, yes, sibling or [], project, no_map, rebuild)


def build(roots, out, seconds, budget=None):
    from .archmap.cli import run_build
    name = "Mapping architecture" if budget is None else "Reading architecture with " + agent.agent_name()
    start = time.monotonic()
    ui.print(f"{name} · estimated {duration(seconds)}", style="bold cyan")
    with progress_line() as progress:
        task = progress.add_task(name, total=max(1, seconds))

        def show(detail):
            progress.update(task, description=str(detail).splitlines()[0].split(" -> ")[0] if detail else name)

        last = start

        def stage(detail):
            nonlocal last
            show(detail)
            now = time.monotonic()
            if not ui.is_terminal and now - last >= 15:
                elapsed = now - start
                eta = f"~{duration(seconds - elapsed)} left" if seconds > elapsed else "estimate exceeded"
                ui.print(f"{detail} · {duration(elapsed)} elapsed · {eta}")
                last = now

        counts = run_build(roots, out, no_agent=budget is None, budget_usd=budget, estimate=budget is None,
                           steps_text="areas,lines,values", progress=stage, log=show)
    elapsed = time.monotonic() - start
    ui.print(f"✓ Map · {counts.get('entry', 0):,} entry points · {counts.get('links', 0):,} links · {duration(elapsed)}", style="green")
    if budget is not None and counts.get("incomplete_calls"):
        setup_issue(roots[0], "map_incomplete", "Architecture analysis left unfinished model calls")
        ui.print("Some model calls did not finish. Rerun setup to retry with saved answers.")
        return None
    return elapsed


def static_seconds(roots, result, previous):
    """Prefer a measured build of this project. The map reads more than discovery's sample."""
    from .onboard_discovery import discover
    if previous.get("mapped") == [str(p) for p in roots] and previous.get("seconds"):
        return previous["seconds"]
    # Cold builds pay for source traversal and SQL tracing. Query-heavy services can
    # take longer than frontends with ten times as many files. Only a rough first ETA.
    counts = [result["counts"]] + [discover(p)["counts"] for p in roots[1:]]
    return sum(2 + (c["source_files"] + c["statements"]) / 12 for c in counts)


def _agent_status(cfg):
    agent.configure(cfg.get("agent"))
    status = agent.status()
    if not status["ok"] and not agent.CONFIG["provider"] and not os.getenv("CODECOP_AGENT"):
        if agent.status("codex")["ok"]:
            agent.configure({"provider": "codex"})
            status = agent.status()
    return status


def learn_fixes(root, cfg, yes):
    """Sample recent fixes without advancing the full scan cursor past unread commits."""
    from . import history, learnings
    from .budget import agent_settings
    if not history.enabled(root):
        return
    state = history.load_state(root)
    with progress_line() as progress:
        progress.add_task("Reading recent fixes", total=12)
        result = history.mine(root, state, first_max=80, seconds=12, preview=True)
    if result.get("why"):
        ui.print("Fix history · " + result["why"])
        return
    partial = bool(result.get("partial") or result.get("sampled"))
    if not partial:
        history.save_state(root, state)
    count = history.kept_trusted(state)
    ui.print(f"Fix history · {count} with a known cause" + (" · recent sample" if partial else ""))
    due, _ = history.due(state)
    if not due:
        if count < history.MIN_FIXES:
            ui.print("Too little history for recurring patterns. Your agent can still check current behavior.")
        return
    later = "Run codecop history --build later to learn from these fixes."
    if yes:
        ui.print(later)
        return
    status = _agent_status(cfg)
    settings = agent_settings(cfg.get("agent"))
    limit = settings.get("budget_usd")
    cap = min(history.MAX_USD, limit) if limit is not None else history.MAX_USD
    if not status["ok"] or cap <= 0 or cap < settings["min_call_usd"]:
        ui.print(later)
        return
    if not typer.confirm(f"Send fix messages and code excerpts to {status['agent']} to learn regression scenarios "
                         f"(one read-only pass, up to ${cap:.2f} at API rates)?", default=True):
        ui.print(later)
        return
    out = statedir.default_out(root)
    with progress_line() as progress:
        progress.add_task("Learning from fixes", total=45)
        report = history.build(root, out, learnings.Store(root, out), state, cap=cap)
    if partial:
        # Keep the build marker for repeat setup, but leave the old pairs and counts intact.
        prior = history.load_state(root)
        if state.get("built"):
            prior["built"] = state["built"]
        state = prior
    history.save_state(root, state)
    if report.get("error"):
        setup_issue(root, "history_model", "Model could not build regression scenarios")
        ui.print("History analysis unavailable. Retry with codecop history --build --again.")
    else:
        ui.print(f"✓ {report['learnings']} recurring patterns · codecop history")


def map_project(roots, cfg, result, yes, rebuild):
    from .archmap.estimate import FILE
    root = roots[0]
    out = statedir.default_out(root)
    previous = setup.state(root)
    paths = [str(p) for p in roots]
    if rebuild or previous.get("mapped") != paths or not (out / "archmap.json").exists():
        seconds = static_seconds(roots, result, previous)
        elapsed = build(roots, out, seconds)
        setup.update(root, mapped=paths, seconds=elapsed, enhanced=False)
    else:
        ui.print("Reusing architecture map. Use --rebuild to refresh.")
        if previous.get("enhanced"):
            return
    if yes or not (out / FILE).exists():
        return
    estimate = json.loads((out / FILE).read_text())
    calls = sum(s["calls"] for s in estimate["steps"].values())
    if not calls:
        return
    status = _agent_status(cfg)
    if not status["ok"]:
        setup_issue(root, "agent_config", "No configured coding agent for architecture analysis")
        ui.print("For deeper analysis, configure Claude or Codex, then rerun setup. See codecop doctor.")
        return
    from .budget import Estimator, agent_settings
    settings = agent_settings(cfg.get("agent"))
    from .archmap.model import settings_of
    floor = settings["min_call_usd"]
    limits = [max(floor, estimate["high_usd"]), settings_of(cfg)["budget_usd"], settings["budget_usd"]]
    cap = min(limit for limit in limits if limit is not None)
    if not math.isfinite(cap) or cap <= 0 or cap < floor:
        ui.print("Skipping deeper analysis. Budget below one model call.")
        return
    # The values step runs first in a full build and can exhaust the budget before producing an overview.
    overview = cap < estimate["high_usd"]
    if overview:
        estimate = estimate["steps"]["areas"]
        calls = estimate["calls"]
        if not calls:
            ui.print("Overview already available. Use codecop arch build for detailed analysis.")
            return
        cap = min(cap, max(floor, estimate["high_usd"]))
    action = "group entry points by purpose" if overview else "explain areas, entry points and calculated values"
    extra = 0 if overview else setup.state(root)["seconds"]
    low, high = Estimator(settings).seconds(calls, 1 if overview else settings["concurrency"])
    low, high = math.ceil(low + extra), math.ceil(high + extra)
    billing = "subscription" if status.get("billing") == "plan" else status.get("billing", "unknown")
    ui.print(f"{status['agent']} ({billing}) can {action}.")
    ui.print(f"Estimate · {calls} {'call' if calls == 1 else 'calls'} · {duration(low)}–{duration(high)} · "
             f"${estimate['low_usd']:.2f}–${estimate['high_usd']:.2f} at API rates")
    if typer.confirm(f"Send relevant code to {status['agent']} (estimated limit ${cap:.2f})?", default=True):
        if overview:
            if not group_areas(out, cfg, cap, (low + high) / 2, calls):
                setup_issue(root, "map_overview", "Architecture overview could not finish")
                ui.print("Overview incomplete. The static map is available. Rerun setup to retry.")
                return
        else:
            if build(roots, out, (low + high) / 2, cap) is None:
                return
        setup.update(root, enhanced=True)


def group_areas(out, cfg, cap, seconds, calls):
    """Reuse the static map when a full build would exceed the configured allowance."""
    from . import budget, verdicts
    from .archmap import areas
    from .archmap.model import Map, settings_of
    path = out / "archmap.json"
    areas.register()
    runner = agent.get_runner(None)
    run = budget.Run(out, cap, settings=budget.agent_settings(cfg.get("agent")), billing=agent.billing(runner)["billing"])
    with progress_line() as progress:
        progress.add_task("Grouping entry points by purpose", total=max(1, seconds))
        m = Map.load(path)
        stats = areas.run(m, run.wrap(runner), verdicts.Answers(out), lambda *_: None, cwd=out, settings=settings_of(cfg))
        if stats["repos"]:
            m.save(path)
    ui.print(f"Grouped {stats['files']} files into {stats['areas']} areas · {stats['unplaced']} files ungrouped")
    return stats["repos"] >= calls and stats["files"] > stats["unplaced"]


def link(roots, name, yes):
    merge = False
    while True:
        try:
            return localprojects.group(roots, name, merge=merge)
        except localprojects.MergeRequired as exc:
            if yes:
                raise typer.BadParameter(f"{exc} Run codecop init without --yes to confirm.") from exc
            merge = typer.confirm(str(exc), default=False)
            if not merge:
                ui.print("Projects kept separate.")
                roots = roots[:1]
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc


def ask(root, result, roots):
    pending = setup.questions(root, result)
    if not pending:
        ui.print("No new questions.")
        return
    ui.print("Type ? to defer a text question.")
    considered = set(roots)
    for index, q in enumerate(pending, 1):
        if q["key"] == "related_repo":
            path = (root / q["guess"]).resolve()
            if path in considered or not path.is_dir():
                continue
            considered.add(path)
            if typer.confirm(f"{index}/{len(pending)}  {q['text']}", default=False):
                roots.append(path)
            continue
        while True:
            answer = typer.prompt(f"{index}/{len(pending)}  {q['text']}", default=q.get("guess") or "?", show_default=True).strip()
            if answer in ("", "?"):
                break
            try:
                if q["key"] == "schema_source" and answer.lower() != "external":
                    path = (root / Path(answer).expanduser()).resolve()
                    if not path.is_dir() or path in roots:
                        raise ValueError("Enter a different checkout, external, or ?.")
                    considered.add(path)
                    if typer.confirm(f"Add {path.name} to this project?", default=False):
                        roots.append(path)
                else:
                    setup.save(root, q, answer)
                break
            except ValueError as exc:
                ui.print(str(exc))


def run(root, local, yes, extras, project, no_map, rebuild):
    from .cli import load_config
    from .consolecli import login
    from .onboard_discovery import discover
    ui.print("CodeCop · " + root.name, style="bold cyan")
    cfg = load_config(root)
    team = {}
    saved = setup.state(root)
    local = local or (yes and bool(saved.get("local")))
    if not local and not saved.get("sharing"):
        url = client.server_url(None)
        if not yes and not client.load_token(url) and typer.confirm("Sign in to a CodeCop team?", default=False):
            try:
                login(url)
            except typer.Exit:
                ui.print("Continuing locally.")
        team = setup.destination(root, url)
    name = project or localprojects.name(root) or team.get("project") or siblings.project_name(root, cfg)
    roots = list(dict.fromkeys([root, *siblings.paths_of(root, cfg), *(p.resolve() for p in extras)]))
    roots = link(roots, name, yes)
    if local and saved.get("sharing"):
        from .teamsync import disable_sharing
        disable_sharing(root)
    setup.update(root, local=local, team=team)
    if setup.state(root).get("sharing"):
        from .teamsync import status_text
        ui.print(status_text(root))
    else:
        ui.print(f"Team · {team['org']}/{team['project']}" if team else "Local · knowledge stays on this machine")
    with ui.status("Discovering project"):
        result = discover(root, roots[1:])
    ui.print("✓ " + result["summary"], style="green")
    from . import verification
    for checkout in roots:
        hints = verification.summary(verification.prepare(checkout))
        if hints:
            ui.print(f"{checkout.name} · {hints}", markup=False)
    if team and not yes:
        from .onboard_sync import refresh
        ui.print(refresh(root, team))
    if not yes:
        selected = roots.copy()
        ask(root, result, selected)
        for addition in selected[len(roots):]:
            if addition not in roots:
                roots = link([root, addition], name, yes)
    try:
        learn_fixes(root, cfg, yes)
    except Exception as exc:
        setup_issue(root, "history_read", "Could not read recent fixes during setup")
        ui.print(f"Fix history skipped ({type(exc).__name__}). Retry with codecop history --build.")
    if team and not yes:
        from .onboard_sync import sync
        sent = sync(root, team, lambda prompt: typer.confirm(prompt, default=False))
        if sent:
            ui.print(sent)
    if len(roots) > 1:
        ui.print("Repositories · " + ", ".join(p.name for p in roots))
    if not no_map:
        try:
            map_project(roots, cfg, result, yes, rebuild)
        except Exception as exc:
            setup_issue(root, "architecture", "Architecture mapping was interrupted")
            ui.print(f"Architecture mapping interrupted ({str(exc)[:180]}). Your answers are saved. Retry with codecop init --rebuild.")
            raise typer.Exit(1)
    setup.update(root, ready=True)
    count = "1 repository" if len(roots) == 1 else f"{len(roots)} repositories"
    ui.print(f"✓ Ready · {name} · {count}", style="bold green")
    ui.print("Ask your agent what CodeCop knows about this project.")
    ui.print("Open the local project viewer with codecop view.")
