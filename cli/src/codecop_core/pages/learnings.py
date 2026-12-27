"""The Team lessons page: the lessons CodeCop gives the coding agents, and their history read the way people read git.

Owner: the learnings page's builder. Template learnings.html, styles static/pages/learnings.css.

A lesson reaches the team through a pull request: in use on its own branch while it is open, given to every
teammate's coding agent once it is merged, gone when it is closed; a later lesson can replace it (its record `corrects`
the old one). "Lessons" groups them by who gets them, each saying where it came from; measured facts fold apart.
"History" is the log: one entry per change, each opening into a diff.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from blacksheep import Request, Response

from .. import facts
from . import ui, views
from .web import query, render

STATES = {"force": "In use", "proposed": "Waits for its pull request to merge", "gone": "Removed"}
# The chart counts events per day, in the finding colours: amber added, green merged, slate closed.
EVENTS = {"open": "Proposed", "fixed": "In use", "pre_existing": "Removed"}
EVENT_OF = {"Proposed": "open", "Replaced": "open", "Merged": "fixed", "Closed": "pre_existing", "Withdrawn": "pre_existing"}
PR_WORDS = {"merged": ("Merged", "s-fixed"), "closed": ("Closed", "pr-closed"), "open": ("Open", "s-open"),
            "unknown": (views.PR_UNKNOWN, "outline")}


def area(data: dict) -> str:
    """What a lesson is about, for grouping: the first two folders its first file glob names, before any wildcard."""
    first = next((g for g in data.get("globs") or () if not g.startswith("!")), "")
    folders = re.split(r"[*?\[(]", first, maxsplit=1)[0].split("/")[:-1]
    return "".join(f + "/" for f in folders[:2]) or first or "Any file"


def github(repo: str, pr) -> str:
    """The pull request on GitHub: CodeCop opens its pull requests there, and the repository is owner/name."""
    path = repo.removeprefix("github.com/")
    return f"https://github.com/{path}/pull/{pr}" if pr is not None and path.count("/") == 1 else ""


def text_of(kind: str, data: dict) -> str:
    return " ".join(str(data.get("say") or f"{data.get('subject')}: {data.get('value')} {data.get('dimension')}").split())


def fact_words(data: dict) -> str:
    """A measured fact as a sentence: "Measured: 4800 rows tested (items)"."""
    if str(data.get("dimension")).strip().casefold() == "expectation":
        return f"{facts.mark('', data, {})} · {data['subject']}: {data['value']}"
    what = " ".join(f"{data.get('value', '')} {str(data.get('dimension') or '').replace('_', ' ')}".split())
    return f"Measured: {what}" + (f" ({data['subject']})" if data.get("subject") else "")


def unlabelled(text: str) -> str:
    """A lesson as the page shows it: without a leading "rule:" or "fact:" label the agent may have written."""
    rest = re.sub(r"^\s*(rule|fact|lesson|learning|note)\s*:\s*", "", text, flags=re.I)
    return rest[:1].upper() + rest[1:] if rest else text


def headline(counts: Counter, helped: int, p: ui.Period) -> str:
    """The page's sentence: lessons merged are given to every teammate's coding agent; lessons whose pull request is
    open are on their own branch only. When problems were found through a lesson in the period, how many."""
    force, proposed = counts["force"], counts["proposed"]
    said = "In each review CodeCop asks the coding agent to write down what the next agent should know. " + (
        f"{views.plural(force, 'lesson is', 'lessons are')} in use for everyone: CodeCop gives "
            f"{'it' if force == 1 else 'them'} to every teammate's coding agent when it edits matching files."
            if force else "No lesson is in use for everyone yet.")
    if proposed:
        who = f"{proposed} more" if force else views.plural(proposed, "lesson")
        said += f" {who} {'is' if proposed == 1 else 'are'} waiting for a merge."
    if past := counts["history"]:
        said += (f" {views.plural(past, 'lesson')} not yet in a pull request {'is' if past == 1 else 'are'} asked on"
                 f" this computer whenever a change touches {'its' if past == 1 else 'their'} files.")
    if helped:
        said += f" Lessons led to {views.plural(helped, 'problem')} found {p.phrase()}."
    return said


def diff_lines(kind: str, data: dict) -> list[tuple[str, str]]:
    """The lesson as the lines of a diff: (label, text)."""
    def clean(value):
        return str(value or "").strip().strip('"').strip()
    if kind == "fact":
        return [("", fact_words(data)), ("basis", clean(data.get("basis"))), ("as of", clean(data.get("as_of")))]
    lines = [("", text_of(kind, data)), ("files", ", ".join(data.get("globs") or ())),
             ("ask", clean(data.get("ask"))), ("proof", clean(data.get("proof"))),
             ("pattern", clean(data.get("regex"))), ("example", clean(data.get("example"))),
             ("not this", clean(data.get("counter_example")))]
    return [(k, t) for k, t in lines if t]


def build(rows: list[dict], revs: list[dict], pulls: dict, retired: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Lessons (the same text folded into one, with every proposal) and the log of changes, newest first. `retired`
    holds who withdrew a record on this page and when, by record id."""
    retired = retired or {}
    rounds = {rnd["run"]: (rev, rnd["number"]) for rev in revs for rnd in rev["rounds"]}
    records = [r for r in rows if r["kind"] in ("learning", "fact")]
    by_id = {r["id"]: r for r in records}
    # As the CLI does: a correcting lesson whose pull request was closed (withdrawn) replaces nothing.
    replaced_by = {r["body"]["corrects"]: r["id"] for r in records
                   if r["body"].get("corrects") and r["body"]["lifecycle"] not in ("withdrawn", "retired", "stale")}
    # A project may span several repositories: a lesson belongs to its repository, a pull request is (repository,
    # number), and its name carries the repository's short name when there is more than one.
    multi = len({r["repo"] for r in records}) > 1
    lessons, of_record = {}, {}
    for r in sorted(records, key=lambda r: r["body"]["at"]):
        data, body = r["body"]["data"], r["body"]
        key = (r["repo"], r["kind"], text_of(r["kind"], data))
        lesson = lessons.setdefault(key, dict(
            short=r["id"][:7], kind=r["kind"], data=data, text=key[2], area=area(data),
            shown=fact_words(data) if r["kind"] == "fact" else unlabelled(key[2]), aspect=data.get("aspect", ""), repo=r["repo"],
            at=body["at"], proposals=[], lines=diff_lines(r["kind"], data), replaced_by=None, replaces=None,
            seen=[(n, github(r["repo"], n)) for n in data.get("seen") or ()]))  # from the repository's history
        if r["kind"] == "fact":
            lesson["shown"] = fact_words(data)  # the latest mark: an estimate measured later
        of_record[r["id"]] = lesson
        pull = pulls.get((r["repo"], r["pr"]), {})
        rev, number = rounds.get(body["run_id"], (None, None))
        lesson["proposals"].append(dict(
            id=r["id"], short=r["id"][:7], pr=r["pr"], lifecycle=body["lifecycle"], at=body["at"], repo=r["repo"],
            name=(f"{r['repo'].rsplit('/', 1)[-1]}#{r['pr']}" if multi else f"#{r['pr']}") if r["pr"] is not None else "",
            # One pull request, one state (views.pulls); a state the records do not hold is "not known", never open.
            pr_state=(pull.get("state") or "unknown") if r["pr"] is not None else "",
            url=pull.get("url") or github(r["repo"], r["pr"]),
            state_at=pull.get("state_at") or "", review=rev and dict(key=rev["key"], title=rev["title"], round=number),
            refs=[f"{x['path']}:{x['line']}" for x in body.get("refs") or () if x.get("path")][:3],
            # Withdrawn by a person on this page: who and when. The pull request keeps its own state.
            retired_by=(retired.get(r["id"]) or {}).get("by") or "", retired_at=(retired.get(r["id"]) or {}).get("at") or ""))
    for lesson in lessons.values():
        lifecycles = {p["lifecycle"] for p in lesson["proposals"]}
        newer = next((replaced_by[p["id"]] for p in lesson["proposals"] if p["id"] in replaced_by), None)
        lesson["replaced_by"] = of_record[newer] if newer else None
        lesson["state"] = ("gone" if newer else "force" if "active" in lifecycles
                           else "proposed" if lifecycles & {"proposed", "draft"} else "gone")
        lesson["word"] = ("Replaced" if newer else STATES[lesson["state"]] if lesson["state"] != "gone"
                          else "Withdrawn" if lifecycles & {"retired", "stale"} else "Closed")
        lesson["prs"] = [p for p in lesson["proposals"] if p["pr"] is not None]
        # How the page groups it. A lesson recorded outside review in no pull request yet is asked on every branch of this computer.
        lesson["group"] = ("facts" if lesson["kind"] == "fact" and lesson["state"] != "gone" else "history"
                           if (lesson["seen"] or lesson["data"].get("working")) and lesson["state"] == "proposed" and not lesson["prs"] else lesson["state"])
        older = next((by_id[p["id"]]["body"]["corrects"] for p in lesson["proposals"]
                      if by_id[p["id"]]["body"].get("corrects")), "")
        lesson["replaces"] = of_record.get(older)
        # A merged pull request whose lesson is not in force: said in words on the lesson, not left to a chip.
        lesson["waiting"] = next((p for p in lesson["prs"] if p["pr_state"] == "merged"), None) \
            if lesson["state"] == "proposed" else None
        merged = [p["state_at"] for p in lesson["prs"] if p["pr_state"] == "merged" and p["state_at"]]
        lesson["since"] = min(merged, key=ui.parse_at) if lesson["state"] == "force" and merged else ""
        lesson["withdrawn"] = max((p for p in lesson["proposals"] if p["retired_at"]), key=lambda p: ui.parse_at(p["retired_at"]),
                                  default=None) if lesson["state"] == "gone" and not newer else None
        lesson["ids"] = " ".join(p["id"] for p in lesson["proposals"] if p["lifecycle"] in ("active", "proposed"))

    log = []
    for lesson in lessons.values():
        for p in lesson["proposals"]:
            pr = p["name"] or "a review"
            old = of_record.get(by_id[p["id"]]["body"].get("corrects") or "")
            # The proposal. The pull request's later state is a separate entry when its time is known, else a mark.
            later = p["pr_state"] if p["pr_state"] in ("merged", "closed") \
                else {"active": "merged", "withdrawn": "closed"}.get(p["lifecycle"], "")
            log.append(dict(at=p["at"], short=p["short"], lesson=lesson, proposal=p, verb="Replaced" if old else "Proposed",
                            message=("Replaces an older lesson in " if old else "Proposed in ") + pr, pr=p["pr"],
                            plus=lesson["lines"], minus=old["lines"] if old else [], added=1, removed=1 if old else 0,
                            mark=later if later and not p["state_at"] else ""))
            if later and p["state_at"]:
                merged = later == "merged"
                held = not merged or lesson["state"] == "force"  # a merged pull request whose lesson is not in force yet
                log.append(dict(at=p["state_at"], short=p["short"], lesson=lesson, proposal=p,
                                verb="Merged" if merged else "Closed", pr=p["pr"],
                                message=(f"In use for everyone: {pr} merged" if held else f"{pr} merged, not in use for everyone yet")
                                if merged else f"{pr} closed without merging",
                                plus=lesson["lines"] if merged and held else [], minus=[] if merged else lesson["lines"],
                                added=1 if merged and held else 0, removed=0 if merged else 1, mark=""))
            if p["lifecycle"] in ("retired", "stale") and p["retired_at"]:
                log.append(dict(at=p["retired_at"], short=p["short"], lesson=lesson, proposal=p, verb="Withdrawn", pr=p["pr"],
                                message=f"Withdrawn by {p['retired_by']}" + (f" ({pr})" if p["pr"] is not None else ""),
                                plus=[], minus=lesson["lines"], added=0, removed=1, mark=""))
            elif p["lifecycle"] in ("retired", "stale") and not (later and p["state_at"]):
                log[-1]["mark"] = "withdrawn"
    for e in log:
        e["clock"] = ui.parse_at(e["at"]).strftime("%H:%M UTC")
        e["event"] = EVENT_OF[e["verb"]]
    log.sort(key=lambda e: ui.parse_at(e["at"]), reverse=True)
    order = {"force": 0, "proposed": 1, "gone": 2}
    return sorted(lessons.values(), key=lambda x: (order[x["state"]], x["area"], x["at"])), log


def day_label(at, today) -> str:
    day = ui.parse_at(at).date()
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return f"{day.strftime('%A')} {day.day} {day.strftime('%B')}" + (f" {day.year}" if day.year != today.year else "")


def stamp(at, today) -> str:
    """A time as both tabs write it, short: the day ("Today", "Yesterday", "3 Dec") and the history's clock."""
    if not at:
        return ""
    t = ui.parse_at(at)
    day = day_label(at, today)
    day = day if day in ("Today", "Yesterday") else f"{t.day} {t.strftime('%b')}" + (f" {t.year}" if t.year != today.year else "")
    return f"{day} {t.strftime('%H:%M UTC')}"


def events(log: list[dict], starts: list) -> list[Counter]:
    """Per bucket: lessons added (proposed or replacing), merged and closed, from the history's entries."""
    return ui.tally(starts, [(e["at"], e["event"], 1) for e in log])


def register(app, state) -> None:
    async def learnings_page(request: Request, org: str, project: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        here = ui.here(request, ("tab", "state", "q", "open"))
        revs = views.reviews(rows)
        p = ui.settle(ui.period(here.get("range")), revs)
        # Who withdrew a lesson here and when (records.withdraw).
        retired = {r["id"]: dict(by=r["retired_by"], at=r["retired_at"].isoformat()) for r in rows if r.get("retired_at")}
        lessons, log = build(rows, revs, views.pulls(rows), retired)
        today = datetime.now(timezone.utc).date()
        tab = "history" if here.get("tab") == "history" else "force"

        def shown(lesson):
            wanted = here.get("state")
            return ((not wanted or lesson["state"] == wanted)
                    and (not here.get("q") or ui.matches(" ".join([lesson["text"], *lesson["data"].get("globs", ()),
                         *(str(x["pr"]) for x in lesson["prs"])]), here.get("q"))))

        listed = [x for x in lessons if shown(x)]
        groups = {}  # lessons by state; measured facts apart, in their own fold
        for x in listed:
            groups.setdefault(x["group"], []).append(x)
        entries = [e for e in log if p.holds(e["at"]) and shown(e["lesson"])]
        days = []
        for e in entries:
            label = day_label(e["at"], today)
            if not days or days[-1][0] != label:
                days.append((label, []))
            days[-1][1].append(e)

        counts = Counter(x["group"] for x in lessons if x["group"] != "facts")
        # Did a lesson help: problems of this period's reviews that a team lesson raised (source L).
        helped = sum("L" in f["sources"] for r in revs if p.holds(r["at"]) for f in r["findings"])
        starts = ui.buckets(p, min((x["at"] for x in lessons), default=None))
        graph = ui.bar_chart(starts, events(log, starts), list(EVENTS), EVENTS, p.hourly)
        for x in lessons:
            x["stamp"] = stamp(x["since"] or x["at"], today)
            x["out_stamp"] = stamp(x["withdrawn"]["retired_at"], today) if x["withdrawn"] else ""
        return render(state, "learnings.html", ctx, v=views, here=here, period=p, tab=tab, lessons=lessons, pr_words=PR_WORDS,
                      notice=query(request, "notice"),
                      # Fewer than three reviews, or every change on one day: a chart and a sparkline say nothing.
                      few=len(revs) < 3 or len({ui.parse_at(e["at"]).date() for e in log if p.holds(e["at"])}) < 2,
                      undated=sum(1 for e in log if e["mark"] in ("merged", "closed")),
                      groups=groups, listed=listed, days=days, entries=entries, counts=counts, graph=graph,
                      headline=headline(counts, helped, p), states=STATES,
                      repos=sorted({r["repo"] for r in rows if r["kind"] in ("learning", "fact")}))

    app.router.add_get("/o/{org}/p/{project}/learnings", learnings_page)
