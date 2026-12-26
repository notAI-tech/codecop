"""The environment page: what the coding agents could not check and why, what stopped their steps, where their time
goes. Template environment.html, styles static/pages/environment.css.

Every figure respects the time range: a review belongs to the period of its latest round, its skipped checks are that
round's not-checked lines, and its steps are those of all its rounds (each counted on the day of its round).

The grouping of reason tags into "the environment" and the rest lives in GROUPS, the one place to change it. Tags the
agents add later (the list is open) read in words from the tag and land in a group by the rule in `group()`.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from statistics import median

from blacksheep import Request, Response

from . import ui, views
from .views import REASONS, STEPS, _text, not_checked_lines, stopper, words
from .web import render

# Which reason tags the team can fix by changing the environment, which are the coding agent's own choice, and which
# are outside the change. A tag not listed: "needs_…" is the environment, anything else the agent's choice.
GROUPS = {
    "env": ("needs_service", "needs_secret", "not_started", "no_tool", "no_data", "too_slow", "blocked"),
    "agent": ("not_tried", "gave_up", "refuted", "broken_story", ""),
    "outside": ("no_ui", "unchanged"),
}
# One colour per cause and per kind of step, the same in every chart, chip and bar (environment.css; the organisation
# page may use the same classes): `seg-<key>` for chart series and bars, `dot-<key>` for a swatch beside words.
CAUSE_KEYS = {"needs_service": "why-service", "no_tool": "why-tool", "not_started": "why-start",
              "needs_secret": "why-secret", "blocked": "why-blocked", "no_data": "why-data", "too_slow": "why-slow"}
STEP_KEYS = {"tests": "step-tests", "build": "step-build", "run_code": "step-run", "server": "step-server",
             "database": "step-db", "screens": "step-screens", "fresh_agents": "step-fresh", "waiting": "step-wait"}
GROUP_WORDS = {"env": "Couldn't run on the agent's machine", "agent": "Agent chose not to", "outside": "Outside the change"}
# The Not tested page's two lists, said with the coding agent as the one who did not test (the review page keeps
# GROUP_WORDS for its own groups). What stopped a check is the agent's own tag in REASONS words, its reason quoted.
HEADS = {"agent": "The coding agent chose not to test", "env": "The coding agent could not run these on its machine",
         "outside": "Not needed for these changes"}
GROUP_HELP = {"env": "A service, tool, data or time was missing.",
              "agent": "The agent did not try, gave up, or ruled it out.",
              "outside": "Checks this change did not need: it has no screen here, or did not touch this code."}
NOT_COUNTED = views.NOT_COUNTED  # outside the change ("no screen", "not changed by this work"): listed apart, never counted
CHECKED_BY = ("tests", "build", "server", "database", "run_code")  # step kinds whose commands show how a project is checked
STEP_PAGE = 15
FILTERS = ("view", "group", "cause", "needs", "kind", "stopped", "sort", "review")
TRAILING = re.compile(r"\s*[(\[][^()\[\]]*[)\]]\s*$")  # a result stuck to a command's end: "(525 passed)"


def group(tag: str) -> str:
    for name, tags in GROUPS.items():
        if tag in tags:
            return name
    return "env" if tag.startswith("needs_") else "agent"


def lines_of(rev: dict, by_run: dict) -> list[dict]:
    """The latest round's not-checked lines: the structured list on the round when the console has it, else the
    published not-checked text of the latest round that sent one (lines without a reason tag there are proof files
    or unanswered points, not checks)."""
    sent = (rev["latest"]["record"].get("round") or {}).get("unchecked")
    run = rev["latest"]["run"]
    if sent is None:
        sent = []
        for rnd in reversed(rev["rounds"]):
            texts = [r for r in by_run.get(rnd["run"], ()) if r["kind"] == "report" and r["body"]["data"]["field"] == "not_checked"]
            if texts:
                sent = [dict(what=x["what"], why=x["why"], detail=x["detail"]) for x in not_checked_lines(_text(texts[-1]))
                        if x["why"] is not None]
                run = rnd["run"]
                break
    out = []
    for x in sent:
        why = x.get("why") or ""
        out.append(dict(what=x.get("what", ""), why=why, detail=x.get("detail") or "", needs=(x.get("needs") or "").strip().lower(),
                        group=group(why), label=words(why, REASONS), review=rev, at=rev["at"], run=run,
                        colour=CAUSE_KEYS.get(why, "cx")))
    return out


def step_rows(revs: list[dict]) -> list[dict]:
    """Every timed step of the reviews' rounds, with its review and the time of its round."""
    return [dict(kind=s["kind"], seconds=s["seconds"], outcome=s.get("outcome", "done"), stop=stopper(s),
                 what=s.get("what") or "", error=s.get("error") or "",
                 needs=(s.get("needs") or "").strip().lower(), review=rev, at=rnd["at"], run=rnd["run"],
                 colour=STEP_KEYS.get(s["kind"], "cx"), passed=s.get("passed"), failed=s.get("failed"))
            for rev in revs for rnd in rev["rounds"] for s in rnd["data"].get("steps", ())]


def runs_of(rows: list[dict]) -> dict:
    by_run = defaultdict(list)
    for r in rows:
        by_run[r["body"]["run_id"]].append(r)
    return by_run


def time_by_kind(steps: list[dict]) -> list[dict]:
    """Per kind of step: total, count, typical and longest, share of all time, and what stopped any of them."""
    kinds = defaultdict(list)
    for s in steps:
        kinds[s["kind"]].append(s)
    total = sum(s["seconds"] for s in steps) or 1
    out = []
    for kind, xs in kinds.items():
        seconds = [s["seconds"] for s in xs]
        stops = Counter((s["stop"], s["outcome"]) for s in xs if s["outcome"] != "done")
        out.append(dict(kind=kind, label=words(kind, STEPS), colour=STEP_KEYS.get(kind, "cx"), seconds=sum(seconds), count=len(xs), typical=median(seconds),
                        longest=max(seconds), share=sum(seconds) / total,
                        stops=[stop_chip(why, outcome, n) for (why, outcome), n in stops.most_common()],
                        stopped_seconds=sum(s["seconds"] for s in xs if s["outcome"] != "done")))
    return sorted(out, key=lambda r: -r["seconds"])


def stop_chip(why: str, outcome: str, n: int = 1) -> dict:
    """A stopped step in words: its reason (a link value for the steps list) and the group that colours it."""
    return dict(tag=why or outcome, label=words(why or outcome, REASONS), group=group(why) if why else "agent", n=n)


HOW = {"proof": "Checked, with evidence", "answered": "Explained, no evidence", "not_checked": "Not checked", "": "No answer from the coding agent"}


def settings(revs: list[dict]) -> list[dict]:
    """Environment variables, settings and feature flags the changes touch, from the places the latest round of each
    review recorded (aspect "setting"): the name, whether a change introduces it or only reads it, where, in which
    reviews, and the coding agent's answer on its default and where it must be set, with how that was checked. Empty
    when no round carries places (older CLIs): then the page shows no panel."""
    found = {}
    for rev in sorted(revs, key=lambda r: ui.parse_at(r["at"])):
        rnd = rev["latest"]["record"].get("round") or {}
        for p in rnd.get("places") or ():
            if p.get("aspect") != "setting" or not p.get("name"):
                continue
            # One place can name several settings read on one line ("actions_keep, session_keep"): one row each.
            for name in [n.strip() for n in str(p["name"]).split(",") if n.strip()]:
                s = found.setdefault((rev["repo"], name), dict(name=name, new=False, wheres=[], reviews=[], answer="", how=""))
                s["new"] = s["new"] or bool(p.get("new"))
                if p.get("where") and p["where"] not in s["wheres"]:
                    s["wheres"].append(p["where"])
                if rev not in s["reviews"]:
                    s["reviews"].append(rev)
                if p.get("answer") or p.get("how"):  # the newest review that answered wins
                    s["answer"], s["how"] = p.get("answer") or "", p.get("how") or ""
    for s in found.values():
        s["how_words"] = HOW.get(s["how"], s["how"])
        s["reviews"].reverse()
    return sorted(found.values(), key=lambda s: (not s["new"], s["how"] == "proof", s["name"]))


def since_lines(since: dict) -> list[tuple]:
    """ "CodeCop and System: recorded on 2 of 5 reviews, since 21 Dec": names recorded on the same reviews share a line."""
    by_n = {}
    for name, (first, n) in since.items():
        by_n.setdefault(n, []).append((name, first))
    out = []
    for n, items in by_n.items():
        t = min(ui.parse_at(f) for _, f in items)
        out.append((" and ".join(name for name, _ in items), f"{t.day} {t.strftime('%b')}", n))
    return out


def how_checked(steps: list[dict]) -> list[dict]:
    """The commands of finished test, build, server, database and run steps, most used first, with typical times. A
    command written with its result at the end ("pytest -q (525 passed)") is the same command."""
    seen = defaultdict(list)
    multi = len({s["review"]["repo"] for s in steps}) > 1  # several repositories: the same text is a command per repository
    for s in steps:
        if s["outcome"] == "done" and s.get("what") and s["kind"] in CHECKED_BY:
            repo = s["review"]["repo"].rsplit("/", 1)[-1] if multi else ""
            seen[(repo, s["kind"], TRAILING.sub("", s["what"]) or s["what"])].append(s)
    def result(xs):
        """The newest run of the command that reported test counts: (passed, failed), or None."""
        counted = [x for x in xs if x.get("passed") is not None or x.get("failed") is not None]
        newest = max(counted, key=lambda x: x["at"], default=None)
        return (newest.get("passed") or 0, newest.get("failed") or 0) if newest else None

    def said(xs):
        """What the newest run that carried a result at its end says, as the coding agent wrote it ("782 passed")."""
        found = [(x["at"], n, m[0].strip()[1:-1]) for n, x in enumerate(xs) if (m := TRAILING.search(x["what"]))]
        return max(found)[2] if found else ""
    return sorted((dict(kind=k, label=words(k, STEPS), what=w, runs=len(xs), typical=median(x["seconds"] for x in xs),
                        last=max(x["at"] for x in xs), result=result(xs), said=said(xs), repo=repo) for (repo, k, w), xs in seen.items()),
                  key=lambda r: (-r["runs"], CHECKED_BY.index(r["kind"]), r["what"]))[:10]


def ran_on(revs: list[dict]) -> tuple[list[tuple[str, str, int]], dict]:
    """What the reviews ran on: (what, value, reviews) for the client, CodeCop version and operating system recorded;
    and, for what only some reviews carry, since when it is recorded: {what: (first time, reviews with it)}."""
    out, since = [], {}
    for name, value in (("Coding agent", lambda r: r["latest"]["data"].get("client", "")),
                        ("CodeCop", lambda r: (r["latest"]["record"].get("round") or {}).get("version", "")),
                        ("System", lambda r: (r["latest"]["record"].get("round") or {}).get("os", ""))):
        out += [(name, v, n) for v, n in Counter(value(r) for r in revs).most_common() if v]
        carry = [r["at"] for r in revs if value(r)]
        if carry and len(carry) < len(revs):
            since[name] = (min(carry, key=ui.parse_at), len(carry))
    return out, since


def series(keys_by_rank: list[str], fixed: dict, labels: dict, rest_label: str) -> tuple[dict, dict]:
    """Chart keys for ranked tags: each known tag its fixed colour (CAUSE_KEYS, STEP_KEYS), any other one "cx"."""
    to_key = {k: fixed.get(k, "cx") for k in keys_by_rank}
    names = {}
    for k in keys_by_rank:
        names.setdefault(to_key[k], labels[k] if to_key[k] != "cx" else rest_label)
    return to_key, names


def headline(p: ui.Period, inside: list[dict], lines: list[dict]) -> str:
    """The page's sentence, who did what and the agent's choices first: "Last 30 days: in the 4 changes CodeCop
    reviewed, it asked the coding agent what it left untested. That is 11 things: the coding agent chose not to test 6,
    and could not run 5 on its machine." ("asks the agent": How CodeCop works, views.STORY.) No ratio: nothing
    recorded says how many things were tested."""
    if not inside:
        return f"{p.label}: no reviews."
    changes = f"the {views.plural(len(inside), 'change')}"
    asked = f"{p.label}: in {changes} CodeCop reviewed, it asked the coding agent what it left untested."
    if not lines:
        return f"{asked} The coding agent left nothing untested."
    agent = sum(x["group"] == "agent" for x in lines)
    env = len(lines) - agent
    parts = ([f"chose not to test {agent}"] if agent else []) + ([f"could not run {env} on its machine"] if env else [])
    return f"{asked} That is {views.plural(len(lines), 'thing')}: the coding agent {', and '.join(parts)}."


def register(app, state) -> None:
    async def environment_page(request: Request, org: str, project: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        here = ui.here(request, FILTERS)
        revs = views.reviews(rows)
        p = ui.settle(ui.period(here.get("range")), revs)
        inside = [r for r in revs if p.holds(r["at"])]
        before = [r for r in revs if p.held_before(r["at"])] if p.before else None
        by_run = runs_of(rows)
        starts = ui.buckets(p, first=min((r["at"] for r in revs), default=None))

        every = [x for r in inside for x in lines_of(r, by_run)]
        lines = [x for x in every if x["why"] not in NOT_COUNTED]
        outside = [x for x in every if x["why"] in NOT_COUNTED]  # listed where they belong, never counted
        steps, prior_steps = step_rows(inside), (step_rows(before) if before is not None else None)

        # The time tab's two figures.
        seconds, stops = sum(s["seconds"] for s in steps), sum(s["outcome"] != "done" for s in steps)
        per = ui.tally(starts, [(s["at"], "seconds", s["seconds"]) for s in steps])
        prior_stops = sum(s["outcome"] != "done" for s in prior_steps) if prior_steps is not None else None
        prior_minutes = round(sum(s["seconds"] for s in prior_steps) / 60) if prior_steps is not None else None
        tiles = dict(
            stops=dict(value=stops, change=ui.change(stops, prior_stops, "stopped steps", good="down")),
            time=dict(value=seconds, spark=ui.spark([c["seconds"] for c in per]) if len(revs) >= 3 else "",
                      stopped=sum(s["seconds"] for s in steps if s["outcome"] != "done"),
                      change=ui.change(round(seconds / 60), prior_minutes, "", fmt=lambda m: f"{m} min", good="")))
        kinds = time_by_kind(steps)
        kind_key, kind_names = series([k["kind"] for k in kinds], STEP_KEYS, {k["kind"]: k["label"] for k in kinds}, "Other steps")
        minutes = ui.tally(starts, [(s["at"], kind_key[s["kind"]], s["seconds"] / 60) for s in steps])
        minutes = [Counter({k: round(v, 1) for k, v in c.items()}) for c in minutes]
        time_chart = ui.bar_chart(starts, minutes, list(kind_names), kind_names, p.hourly, fmt=lambda n: f"{n:g}")

        # A check not run and the steps that stopped in the same review round are one event: each side links the other.
        stopped_in, skipped_in = defaultdict(list), Counter()
        for s in steps:
            if s["outcome"] != "done":
                stopped_in[s["run"]].append(s)
        for x in lines + outside:
            x["tried"] = stopped_in[x["run"]]
        for x in lines:
            skipped_in[x["run"]] += 1
        for s in steps:
            s["skipped"] = skipped_in[s["run"]]

        # The two lists (the agent's choices first, then what was missing), narrowed by what was missing and review.
        listed = list(lines)
        if here.get("cause"):
            listed = [x for x in listed if x["why"] == here.get("cause") or (here.get("cause") == "none" and not x["why"])]
        if here.get("needs"):
            listed = [x for x in listed if x["needs"] == here.get("needs")]
        if here.get("review"):
            listed = [x for x in listed if x["review"]["key"] == here.get("review")]
        listed.sort(key=lambda x: (-ui.parse_at(x["review"]["at"]).timestamp(), x["review"]["key"]))
        wanted = here.get("group") if here.get("group") in GROUPS else ""
        sections = [dict(key=g, title=HEADS[g], rows=[x for x in listed if x["group"] == g],
                         total=sum(x["group"] == g for x in lines)) for g in ("agent", "env") if not wanted or wanted == g]
        missing = Counter(x["why"] for x in lines if x["group"] == "env")

        # The slowest and the stopped steps.
        shown = steps
        if here.get("kind"):
            shown = [s for s in shown if s["kind"] == here.get("kind")]
        if here.get("review"):
            shown = [s for s in shown if s["review"]["key"] == here.get("review")]
        if here.get("stopped") == "any":
            shown = [s for s in shown if s["outcome"] != "done"]
        elif here.get("stopped"):
            shown = [s for s in shown if s["outcome"] != "done" and (s["stop"] or s["outcome"]) == here.get("stopped")]
        shown, sort = ui.sort_rows(shown, here.get("sort"), {"time": lambda s: s["seconds"], "when": lambda s: s["at"]}, "-time")
        if sort == "-time":  # stopped steps first: they are the ones to act on
            shown = sorted(shown, key=lambda s: s["outcome"] == "done")
        stop_options = Counter(s["stop"] or s["outcome"] for s in steps if s["outcome"] != "done")
        for s in steps:
            s["chip"] = stop_chip(s["stop"], s["outcome"]) if s["outcome"] != "done" else None
        ran, since = ran_on(inside)
        chosen = next((r for r in inside if r["key"] == here.get("review")), None)

        return render(state, "environment.html", ctx, v=views, here=here, period=p, revs=revs, inside=inside,
                      headline=headline(p, inside, lines), sections=sections, outside=outside if not wanted or wanted == "outside" else [],
                      missing_options=[(k or "none", words(k, REASONS), n) for k, n in missing.most_common()],
                      tiles=tiles, few=len(revs) < 3, time_chart=time_chart, kinds=kinds, groups=GROUP_WORDS, group_help=GROUP_HELP,
                      steps=shown if here.get("all") else shown[:STEP_PAGE], step_total=len(shown), sort=sort,
                      kind_options=[(k["kind"], k["label"], k["count"]) for k in kinds],
                      stop_options=[(t, words(t, REASONS), n) for t, n in stop_options.most_common()],
                      with_command=sum(1 for s in steps if s.get("what")), step_count=len(steps),
                      checked=how_checked(steps), ran=ran, flags=settings(inside), since_lines=since_lines(since), since=since,
                      chosen=chosen, base=f"/o/{ctx.org['slug']}/p/{ctx.project['slug']}",
                      many=len({r["repo"] for r in revs if r["repo"]}) > 1)

    app.router.add_get("/o/{org}/p/{project}/environment", environment_page)
