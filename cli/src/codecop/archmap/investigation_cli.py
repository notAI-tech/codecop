"""Local only. The viewer replays the same source selection without a runner."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Optional

import typer

from .. import agent, budget, statedir
from ..proofs import change as diff, elements, settings_of
from . import behavior, change, investigate


def _limit(cfg, requested):
    limits = [requested, (cfg.get("logic") or {}).get("max_usd"),
              budget.agent_settings(cfg.get("agent"))["budget_usd"]]
    values = [v for v in limits if v is not None]
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
        raise ValueError("Investigation limits must be finite, non-negative numbers.")
    return min(values, default=None)


def _selection(root, ch):
    return statedir.repo_dir(root) / "logic" / "investigation" / (ch["base"] + ".json")


def _pending(root, ch, ui):
    notes = behavior.current(root, ch["base"], ch["head"])
    widgets = ui.get("elements", [])
    rows = [r for r in widgets if investigate.unresolved(r)]
    pending = []
    for row in rows:
        prior = behavior.matching(row, notes, widgets)
        if any(not n.get("unresolved") for n in prior):
            continue
        hints = [{k: n[k] for k in ("after", "after_at", "unresolved")} for n in prior]
        pending.append(dict(row, prior_notes=hints) if hints else row)
    return {"elements": pending, "covered_by_notes": len(rows) - len(pending)}


def _sources(root, ch, pending, extra):
    files = {r["file"] for r in pending["elements"]}
    files.update(step["file"] for r in pending["elements"] for path in r.get("lineage", [])
                 for step in path["steps"])
    cited = {ref.rsplit(":", 1)[0] for row in pending["elements"]
             for note in row.get("prior_notes", []) for ref in note["after_at"]}
    return sorted(cited | set(extra) | set(elements.direct_sources(root, ch, files)))


def cached(root, ch, ui, cfg):
    """Revalidate all input hashes and citations. No model or runner setup in the viewer."""
    selection = _selection(root, ch)
    if not selection.is_file():
        return []
    try:
        paths = json.loads(selection.read_text())
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            return []
        pending = _pending(root, ch, ui)
        return investigate.run(root, pending, candidate_files=_sources(root, ch, pending, paths),
                               model=change.model_of(change.settings_of(cfg)))["proposals"]
    except (OSError, ValueError, diff.ChangeError):
        return []


def automatic(root, ch, ui, cfg):
    """Final local PR publication only. Subscription access never authorizes API charges.

    PR publication has no scan queue or paid discovery operation. Investigation
    and verification share one ledger, with no hosted runner or scan bump.
    """
    return review(root, ch, ui, cfg, enabled=True, head=ch["commit"],
                  limit=(cfg.get("agent") or {}).get("pr_budget_usd"))


def authorize(settings, allow_api=False):
    if os.getenv("CODECOP_HOSTED") or not settings["enabled"] or os.getenv("CODECOP_LOGIC", "").strip().lower() == "off":
        return None, "Local investigation disabled in this environment."
    runner, _ = change.get_runner(settings)
    if runner is None:
        return None, "No local coding agent available for investigation."
    if agent.billing(runner)["billing"] != "plan" and not allow_api:
        return None, "Per-token billing requires codecop arch investigate --agent --allow-api."
    if hasattr(runner, "credentials") and not runner.credentials()[0]:
        return None, "Local coding agent is not signed in."
    return runner, ""


def review(root, ch, ui, cfg, *, enabled=False, allow_api=False, limit=None, sources=(), head=None):
    settings = change.settings_of(cfg)
    ceiling = _limit(cfg, limit) if enabled else 0
    pending = _pending(root, ch, ui)

    result = investigate.run(root, pending, authorize=lambda: authorize(settings, allow_api), max_usd=ceiling, head=head,
                             candidate_files=_sources(root, ch, pending, sources), model=change.model_of(settings))
    result["covered_by_notes"] = pending["covered_by_notes"]
    if result["proposals"] and result["calls"]:
        selection = _selection(root, ch)
        selection.parent.mkdir(parents=True, exist_ok=True)
        selection.write_text(json.dumps(list(sources)))
    return result


def investigate_cmd(
    path: Path = typer.Option(Path("."), "--path", exists=True, file_okay=False),
    base: Optional[str] = typer.Option(None, "--base"),
    source: Optional[list[str]] = typer.Option(None, "--source", help="Additional relative source file. Repeat for dependencies."),
    enabled: bool = typer.Option(False, "--agent", help="Let the local agent read the selected files. Default is cache only."),
    allow_api: bool = typer.Option(False, "--allow-api", help="Allow per-token billing with --agent."),
    limit: Optional[float] = typer.Option(None, "--budget", help="Estimated USD ceiling between calls. Zero reads cache only."),
    as_json: bool = typer.Option(False, "--json"),
):
    """Investigate unresolved UI data paths in the current checkout. Never records a proof."""
    from ..cli import load_config
    root = path.resolve()
    try:
        cfg = load_config(root)
        st = settings_of(cfg)
        ch = diff.read(root, base, setting=st["base"], scratch=st["scratch_globs"])
        ui = elements.inspect(root, ch) or {}
        result = review(root, ch, ui, cfg, enabled=enabled, allow_api=allow_api, limit=limit, sources=source or ())
    except (diff.ChangeError, OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        typer.echo(json.dumps(result, indent=2))
        return
    labels = {row["id"]: row["label"] for row in ui.get("elements", [])}
    typer.echo(f"{result['elements']} elements to investigate · {result['covered_by_notes']} already explained · "
               f"{result['calls']} calls · {result['cached']} cached answers · {result['billing']} · "
               f"estimated ${result['cost_usd']:.4f} of ${result['budget_usd']:.4f}")
    for item in result["proposals"]:
        typer.echo(f"\n{labels[item['element']]} · agent interpretation, no runtime proof\n{item['claim']}")
        typer.echo(" → ".join(item["at"]))
        if item["unresolved"]:
            typer.echo("Unresolved · " + item["unresolved"])
    for gap in result["gaps"]:
        typer.echo("Partial · " + gap)
