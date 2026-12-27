"""Read project memory. Goal prefixes: table:, setting:, queue:, route:, function:, regex:."""
import json
import re
from pathlib import Path
from subprocess import CalledProcessError

from .contracts import Context, Learning, Scope, digest
from .evidence import check_text
from .home import Runtime
from .facts import paths as fact_paths

LEARNING_HINT = ("While working, send learnings alone in note, with no review needed, to record what the team should know "
                 "about these files: a known trap, a test that already fails, a credential in the open (the place, never "
                 "the value). It goes with the next pull request from this checkout.")


def _words(text):
    return set(re.findall(r"[^\W_]+", text.casefold())) - {
        "a", "an", "the", "of", "to", "for", "in", "on", "and", "is", "with", "check",
    }


def first_line(text):
    """A note's first line, its heading without "Review:"; nothing for a list or map."""
    try:
        text = json.loads(text)
    except ValueError:
        pass
    line = next((x.lstrip("# ").strip() for x in text.splitlines() if x.strip()), "") if isinstance(text, str) else ""
    return re.sub(r"(?i)^review:\s*", "", line)[:120]


def _comments(rt, number, gaps, output):
    from .publish import read_comments

    try:
        comments = read_comments(rt, number)
        if isinstance(comments, str):
            comments = [comments]
        for n, comment in enumerate(comments):
            if n == 8:
                gaps.append("Further comments omitted.")
                break
            text = str(comment)
            try:
                check_text(text)
            except ValueError:
                gaps.append("One comment withheld for a possible credential.")
                continue
            output.append(f"PR #{number} comment (untrusted) — " + text[:500]
                        + ("…" if len(text) > 500 else ""))
        if not comments:
            gaps.append("No review comments returned.")
    except (OSError, CalledProcessError, ValueError, RuntimeError):
        gaps.append("Review comments unavailable.")


def _regex(pattern):
    seed = next(iter(re.findall(r"[a-zA-Z0-9]+", pattern)), "a")[:12]
    return Context((), (), (), helpers=(
        "Suggested inputs only. The pattern was not run.",
        f"Empty '', long {seed!r} repeated 10000 times, near miss ({seed!r} × 64 + '!') × 8, "
        "Unicode 'é🌍e\\u0301', newlines 'a\\r\\nb\\n'.",
    ), next="Run these inputs against the pattern and record the results.")


def runtime_lines(rt, items, checkouts):
    from . import facts, home, runs

    catalog = rt.store.catalog(kind="RuntimeFiles")
    checks = dict(catalog.data.checks) if catalog else {}
    lines, bases = [], []
    for item in items:
        f = item.data
        if f.runtime:
            bases.append(f.basis)
            mark = facts.mark(item.id, vars(f), checks)
            lines.append(f"Runtime — {mark} · {f.subject}: {f.value} ({f.basis})")
    for path in checkouts:
        other = home.open(path).store.catalog(kind="RuntimeFiles")
        for entry in other.data.entries if other else ():
            if runs.paired(rt.store.project, vars(entry), Path(path).name, bases):
                kind = "chart" if entry.kind == "Helm" else entry.kind
                detail = ", ".join(filter(None, [f"{kind} {entry.name}", runs.summary(vars(entry))]))
                lines.append(f"Deployment files: {Path(path).name} {entry.path} ({detail})")
    return [" ".join(line.split())[:160] for line in lines[:4]]


def context(rt: Runtime, scope: Scope, goal: str, refresh_pr: int | None = None, *, checkouts=()) -> Context:
    mode, sep, subject = goal.strip().partition(":")
    mode = mode.lower()
    if sep and mode == "regex" and refresh_pr is None:
        return _regex(subject)
    helper = sep and mode in ("table", "queue", "route", "setting", "function")
    query = (subject if helper else goal).strip().casefold()
    words = _words(query)
    visible = rt.store.visible(scope)
    ops, inventories, history, received, runs, linked = rt.store.history(scope, refresh_pr)
    gaps, comments, helpers = [], [], []
    sites = {s.id: s for inv in reversed(inventories) for s in inv.sites}
    paths = {f.path for f in scope.files if f.path.casefold() in query}
    paths.update(r.path for s in sites.values() for r in s.refs if r.path.casefold() in query)

    def relevant(text):
        if helper:
            return bool(query and re.search(r"(?<!\w)" + re.escape(query) + r"(?!\w)", text.casefold()))
        return bool(words & _words(text))

    def cited(row):
        return any(r.path in paths for r in row.refs)

    def said(row):  # what the agent is shown of a row: a note by its first line
        if row.kind == "report":
            return f"{row.data.field} {first_line(row.data.text)}"
        return " ".join(v for v in vars(row.data).values() if isinstance(v, str))

    changed = {f.path for f in scope.files}

    def here(row):  # a problem at a path the goal names; an open one also in a file the change touches
        return row.kind == "finding" and bool(where := row.data.where.partition(":")[0].strip()) and (
            where.casefold() in query or row.data.state == "open" and where in changed)

    selected = {key for key, op in ops.items()
                if any(relevant(name) for name in (op.name, *op.aliases))}
    if query:
        selected.add(digest(query))
    selected.update(s.operation for s in sites.values()
                    if cited(s) or relevant(" ".join((s.aspect, *s.sources))))
    learned = [i for i in visible if isinstance(i.data, Learning)]
    matches = set()
    if learned and not helper:
        from .learning import match

        for hit in match(rt, scope, learned):
            if not hit.lapsed and (not paths or any(r.path in paths for r in hit.refs)):
                matches.add(hit.learning_id)
    facts = rt.store.latest_facts(visible)
    if not helper:
        helpers.extend(runtime_lines(rt, facts, checkouts))
    memory = learned + [i for i in facts if not i.data.runtime]
    for i in memory:
        d = i.data
        text = f"{d.say} {d.ask}" if isinstance(d, Learning) else f"{d.subject} {d.dimension}"
        if i.kind == "fact" and d.expectation and any(p in changed or p.casefold() in query for p in fact_paths(d)):
            matches.add(i.id)
        if i.id in matches or relevant(text) or cited(i):
            selected.add(i.operation)

    previous = history + received
    corrected = {i.corrects for i in previous if i.lifecycle not in ("withdrawn", "retired", "stale")}
    previous = [i for i in previous if i.id not in corrected
                and i.lifecycle not in ("withdrawn", "retired", "stale")]
    if helper:
        for i in previous:
            if i.kind in ("change", "report", "work") and relevant(
                    " ".join(v for v in vars(i.data).values() if isinstance(v, str))):
                selected.add(i.operation)
        from . import frozen
        helpers.append("Possible readers and writers by name. Access direction may be unknown.")
        if query and (rt.root / ".git").exists():
            skipped = []
            for path, data in frozen.contents(rt, frozen.paths(rt, scope), skipped):
                helpers.extend(f"{path}:{n}" for n, line in enumerate(data.decode().splitlines(), 1) if relevant(line))
            if skipped:
                gaps.append(f"{len(skipped)} files skipped during name lookup.")
        origins = sorted({i.origin for i in received if i.origin})
        helpers.append("Received origins include " + ", ".join(origins[:6]) + "." if origins
                    else "No other projects visible.")
        gaps.append("Projects without received records cannot be listed or checked.")
    if refresh_pr is not None:
        _comments(rt, refresh_pr, gaps, comments)
        if not linked:
            gaps.append("No stored PR link.")
        selected.update(i.operation for i in previous if i.run_id in runs)
    # Earlier changes and reviews; a name lookup also reads earlier notes and work.
    related = [i for i in previous if i.operation in selected and (i.kind == "change" or helper and i.kind == "work"
               or i.kind == "report" and (helper or i.data.field == "review"))
               # Every change is stored under the review: one the goal's words name is found by its own words and part.
               or i.kind == "change" and relevant(" ".join((i.data.before, i.data.after, i.data.component or "")))]
    # Problems that still stand, already in the code or left open by a change that is in this checkout (the store keeps
    # other branches' open ones back): the newest record of each title says pre_existing or open.
    latest = {}
    for i in previous:  # newest first
        if i.kind == "finding":
            latest.setdefault(i.data.title, i)
    known = [i for i in latest.values() if i.data.state in ("open", "pre_existing") and not helper and (
        relevant(" ".join(filter(None, (i.data.title, i.data.component, i.data.where)))) or here(i))]
    rows = [i for i in memory if i.operation in selected] + related + known
    rows = list({(i.kind, said(i)): i for i in reversed(rows)}.values())[::-1]  # a record each round stored again: once
    if not helper:  # what the change's own files selected first, then by how many of the goal's words a row shares
        rows.sort(key=lambda i: (not (i.id in matches or cited(i) or here(i)),
                                 -len(words & _words(said(i)))))
    found = [s for s in reversed(list(sites.values())) if s.operation in selected]
    if any(s.operation not in ops for s in found) or any(i.operation not in ops for i in rows):
        gaps.append("Some operation names are unavailable in this checkout.")
    names = sorted(ops[k].name for k in selected if k in ops)
    if not inventories:
        gaps.append("No stored inventory.")
    else:
        # Name a skip only for a file the goal names: elsewhere it says nothing the agent can use.
        gaps.extend(f"Not scanned: {x}." for x in sorted({x for inv in inventories for x in inv.skipped
                                                          if x.partition(": ")[0] in paths}))
    if not rows and not found and (helper or not helpers):
        gaps.append("No matching stored records.")
    limit = len(found) if helper else 12
    # Known problems have their own cut, as the sites do, so earlier change lines cannot crowd them out.
    shown = [i for i in rows if i.kind != "finding"][:16] + [i for i in rows if i.kind == "finding"][:6]
    if len(rows) > len(shown) or len(found) > limit:
        gaps.append(f"Showing {len(shown)} of {len(rows)} items and {min(len(found), limit)} of {len(found)} sites.")
    # Only before this change has a review: an agent already holding the hand-out follows it.
    run = rt.store.current(digest(scope.identity))
    reviewed = run and run.scope == scope and rt.store.handout(run.id)
    action = "" if reviewed else "Call review after the first working change."
    if action and not helper and refresh_pr is None:
        helpers.append("Seen something the team should know (a trap, a failing test, a credential in the open)? "
                       "note with learnings alone records it now.")
    return Context(tuple(shown), tuple(found[:limit]), tuple(gaps),
                   tuple(names[:10]), tuple(helpers), tuple(comments), action)
