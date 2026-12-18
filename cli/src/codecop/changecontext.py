"""Relevant project knowledge for change review. No discovery, agent or proof upload."""
from pathlib import Path
import sqlite3

from . import checks, exceptions, history, learnings, onboard_sync, statedir, teamknowledge
from .archmap import knowledge, progressive
from .changereview import _header, checkout, snapshot
from .proofs import expect, keylife
from .proofs.change import git


def _architecture(root, out, paths, goal):
    from .archmap.mcp import answers_for

    query = paths[0] if paths else goal or "overview"
    traces = progressive.context(root, query)
    lines = traces.splitlines()[:4]
    if (out / "archmap.json").is_file():
        answers = answers_for(root, out)
        matches = [e for e in answers.m.of_type("entry")
                   if any(e["at"].rsplit(":", 1)[0] == p or e["at"].startswith(p.rstrip("/") + "/") for p in paths)]
        if matches:
            lines.append(answers.head())
            for entry in matches[:3]:
                lines.extend(answers.entry_lines(entry)[:3])
        elif goal or paths:
            result = answers.find(goal or Path(query).stem)
            if "Nothing in the map matches" not in result and result.startswith(answers.head()):
                lines.extend(result.splitlines())
        else:
            lines.extend(answers.overview().splitlines()[:5])
    return lines


def _keys(root, paths):
    # Restrict the existing key reader to project sources. Walking the entire directory
    # also picked up ignored environments and links outside the checkout.
    folders = {p if (root / p).is_dir() else str(Path(p).parent) for p in paths}
    nearby = git(root, "--literal-pathspecs", "ls-files", "--cached", "--others", "--exclude-standard",
                 "-z", "--", *sorted(folders), ok=True).split("\0")
    files = [p for p in nearby if Path(p).suffix in keylife.LANG and (root / p).resolve() == root / p
             and (root / p).is_file()]
    return keylife.table(keylife.read_files(root, files), most=4)


def _scan(out, paths):
    from .agentfacts import _read

    answers = checks.load_answers(out)
    questions = [c for c in checks.for_files(checks.load(out), paths) if checks.state_of(c, answers) == "open"]
    lines = [f"{c['file']} · {c['key']} · {c.get('unknown') or c.get('saw') or 'Open question'}"
             for c in questions[:3]]
    findings = (_read(out / "findings.json") or {}).get("findings") or []
    sites = [dict(f.get("site") or {}, title=f.get("title"), ref=f.get("finding")) for f in findings]
    for site in checks.for_files(sites, paths)[:3]:
        lines.append(f"{site['file']}:{site.get('line') or '?'} · {site.get('ref') or ''} · {site.get('title') or 'Finding'}")
    return lines


def _team(root, remote):
    # Only a matching, previously configured team may refresh its saved notes.
    # refresh() explicitly disables uploads, including for pending local notes.
    try:
        team = onboard_sync.knowledge_team(root, None if remote is True else remote)
        if team:
            from . import mcpremote
            from .cli import load_config
            if mcpremote.settings_of(load_config(root)).get("remote") is not True:
                return
            if getattr(remote, "repo_name", None) and team.get("repo") and remote.repo_name.lower() != team["repo"].lower():
                return
            result = onboard_sync.refresh(root, team)
            if result and ("unavailable" in result or "Signed out" in result):
                return "Team knowledge unavailable. Using saved notes."
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        return "Team knowledge unavailable. Using saved notes."


def context(root: Path, *, goal="", paths=None, base="", remote=True):
    root = checkout(root)
    _, scope = snapshot(root, base)
    if paths:
        paths = list(dict.fromkeys(str(Path(p)) for p in paths))
        if any(Path(p).is_absolute() or ".." in Path(p).parts or not (root / p).resolve().is_relative_to(root) for p in paths):
            raise ValueError("Choose files or folders inside this checkout.")
    else:
        paths = [p for p in scope["files"] if not (root / p).is_symlink()]
    warning = _team(root, remote) if remote else None
    out = statedir.out_dir(root, migrate=False)
    entries = learnings.Store(root, out).entries()
    selected = {entry["id"]: entry for entry in entries if entry["status"] != "retired"
                and any(learnings.covers(entry, path) for path in paths)}
    if goal:
        for entry in learnings.select(entries, q=goal, root=root):
            selected[entry["id"]] = entry
    recent = []
    if paths:
        recent = git(root, "--literal-pathspecs", "log", "-3", "--no-show-signature",
                     "--format=%h %s", "--", *paths[:30], ok=True).splitlines()
    notes = []
    for entry in sorted(selected.values(), key=learnings._newest)[:6]:
        source = " · ".join(f"{k} {v}" for k, v in (entry.get("source") or {}).items())
        origin = f"{entry['basis']} · {entry['by']} · {entry['updated']}"
        if entry.get("stale_why"):
            origin = "Possibly outdated · " + origin
        notes.append(f"{entry['text'][:600]}\n  {origin}" + (f" · {source[:180]}" if source else ""))
    if paths and history.enabled(root):
        notes.extend(history.context_lines(entries, paths, root))
    lines = [_header(scope)]
    if goal:
        lines.append(goal)
    if scope["local_files"]:
        lines.append("Already edited here · " + ", ".join(scope["local_files"][:5]) +
                     (" …" if len(scope["local_files"]) > 5 else ""))
    if warning:
        lines.append(warning)
    lines.extend(notes)
    sections = {}

    def add(key, title, read):
        try:
            values = read()
            if values:
                sections[key] = values
                lines.append(title)
                lines.extend("  " + row[:300] for row in values[:6])
                if len(values) > 6:
                    lines.append(f"  {len(values)-6} more")
        except (OSError, ValueError, KeyError, AttributeError, TypeError, sqlite3.Error):
            lines.append(f"{title} unavailable.")

    add("product", "Product knowledge · source observations, recheck before relying on them",
        lambda: knowledge.context(root, paths, goal))
    if remote and paths:
        add("team_product", "Recent team PR reports · check these claims against the source",
            lambda: teamknowledge.context(root, scope, paths, remote))
    add("architecture", "Saved architecture", lambda: _architecture(root, out, paths, goal))
    if paths:
        add("expected", "Expected values", lambda: expect.note_lines(expect.recorded(expect.entries_of(root, out), paths)))
        add("exceptions", "Recorded exceptions", lambda: exceptions.context_lines(root, paths, out=out))
        add("keys", "Cache key lifetimes", lambda: _keys(root, paths))
        add("scan", "Earlier scan · recheck against current code", lambda: _scan(out, paths))
    if recent:
        lines.append("Recent commits for these paths" + (" (first 30 paths)" if len(paths) > 30 else ""))
        lines.extend("  " + subject[:160] for subject in recent)
    if not notes and not sections:
        lines.append("No relevant project notes. " + ("Run codecop review to check these changes." if scope["files"] else
                                                     "Run codecop review after your first edit."))
    return dict(scope=scope, goal=goal, notes=notes, recent=recent, **sections, text="\n".join(lines))
