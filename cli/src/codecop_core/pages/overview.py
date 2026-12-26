"""The project overview (value over time, the reviews list) and the findings list its numbers lead to.

Templates overview.html and findings.html, styles static/pages/overview.css. Every figure respects the time range: a
review belongs to the period of its latest round, and its findings are those of that round.
"""

from __future__ import annotations

from collections import Counter

from blacksheep import Request, Response

from . import ui, views
from .views import IMPACTS, SERIOUS, STATES, words
from .web import render

PAGE = 25  # rows before "show all"
SHOWN_STATES = ("fixed", "open", "pre_existing")  # charted; "not a problem" stays in tables and filters
CHARTS = {"problems": "Problems", "reviews": "Reviews"}


def merged_open(revs: list[dict]) -> dict:
    """Pull requests known to have merged while problems were still open in their latest round."""
    hit = [r for r in revs if r["pr_state"] == "merged" and r["states"]["open"]]
    serious = Counter(f["impact"] for r in hit for f in r["findings"] if f["state"] == "open" and f["impact"] in SERIOUS)
    return dict(reviews=len(hit), open=sum(r["states"]["open"] for r in hit),
                serious=", ".join(f"{n} {views.impact_phrase(k, n)}" for k in SERIOUS if (n := serious[k])),
                serious_n=sum(serious.values()))


def by_impact(inside: list[dict], revs: list[dict]) -> list:
    """Problems by impact (serious first), with counts per state. Open is a state: open now in reviews of any age, as
    the open tile and the findings list count it; the other states are the period's."""
    impacts = {k: Counter() for k in IMPACTS}
    for rev in revs:
        for f in rev["findings"]:
            if f["state"] == "open":
                impacts.setdefault(f["impact"], Counter())["open"] += 1
    for rev in inside:
        for f in rev["findings"]:
            if f["state"] != "open":
                impacts.setdefault(f["impact"], Counter())[f["state"]] += 1
                impacts[f["impact"]]["proof"] += views.fixed_with_proof([f])[1]
    return [dict(key=k, label=words(k, IMPACTS), help=views.IMPACT_HELP.get(k, ""), counts=c,
                 total=sum(c[s] for s in STATES)) for k, c in impacts.items() if sum(c.values())]


REVIEW_FILTERS = ("show", "q", "sort", "chart")
REVIEW_SORTS = {"updated": lambda r: r["at"], "fixed": lambda r: r["states"]["fixed"], "open": lambda r: r["states"]["open"],
                "skipped": lambda r: r["skipped"]}
SHOW = {"open": "Has open problems", "merged_open": "Merged with open problems", "nopr": views.NO_PR}
FILTER_FROM = 10  # filters and search only above this many rows


def review_rows(inside: list[dict], here: ui.Here) -> tuple[list, str, int]:
    """The reviews table after its filter, search and sort: (rows, sort key, rows before the cut)."""
    rows = inside
    show = here.get("show")
    if show == "open":
        rows = [r for r in rows if r["states"]["open"]]
    elif show == "merged_open":
        rows = [r for r in rows if r["pr_state"] == "merged" and r["states"]["open"]]
    elif show == "nopr":
        rows = [r for r in rows if not r["pr"]]
    if q := here.get("q"):
        rows = [r for r in rows if ui.matches(" ".join(str(x) for x in (r["title"], r["branch"], r["pr"] or "", r["first_rule"])), q)]
    rows, key = ui.sort_rows(rows, here.get("sort"), REVIEW_SORTS, "-updated")
    return rows, key, len(rows)


def review_row(r: dict, older: bool, now) -> dict:
    """One row of the reviews table: the review, its risky spots and checks not run, its status (views.status) and the
    exceptions its sub-line names after the status word (no activity, kinds of check switched off)."""
    from .review import OFF
    cov = views.coverage([r])
    st = views.status(r)
    notes = list(st["notes"])
    if r["states"]["open"] and views.stale(r, now):
        notes.append(views.INACTIVE.lower())
    if off := r["latest"]["data"].get("off"):
        notes.append("switched off: " + ", ".join(OFF.get(k, k).lower() for k in off))
    return dict(r, older=older, spots=views.spot_words([r], True)["value"], not_tested=cov["not_made"], status=st,
                notes=notes)


def headline(p: ui.Period, inside: list[dict], older: list[dict]) -> str:
    """The Overview's sentences, every number the sum of its column (views.home_headline): "The reviews found 4
    problems in 2 changes before their pull requests. The coding agent fixed 3; 1 is still open. 1 problem from an
    earlier review is still open." The reviews and Fixed count the table's rows; open the
    period's rows, then the group under them (reviews before the period still open) in its own sentence, as the
    Problems page says it. The period is named once, by the range control."""
    fixed = sum(r["states"]["fixed"] for r in inside)
    here, before = sum(r["states"]["open"] for r in inside), sum(r["states"]["open"] for r in older)
    earlier = ""
    if before:
        earlier = " " + earlier_words(before, len(older), here)
    if not inside:
        return "No reviews in this period." + earlier
    found = [f for r in inside for f in r["findings"]]
    return views.home_headline(found, len(inside), fixed, here) + earlier


def earlier_words(n: int, reviews: int, also: bool) -> str:
    """Problems still open from reviews before the period, in the words of the table's group: "1 problem from a change
    reviewed before this period is still open." """
    return (f"{views.plural(n, 'problem')} from {'a change' if reviews == 1 else 'changes'} reviewed before this period "
            f"{'is' if n == 1 else 'are'} {'also ' if also else ''}still open.")


def open_items(revs: list[dict], now) -> list[dict]:
    """Every problem open now (any age), each with its review and where that work stands; serious first."""
    items = [dict(f, review=r, stands=views.stands(r, now)) for r in revs for f in r["findings"] if f["state"] == "open"]
    return sorted(items, key=lambda f: (f["impact"] not in SERIOUS, list(IMPACTS).index(f["impact"]) if f["impact"] in IMPACTS else 99))


def register(app, state) -> None:
    async def overview_page(request: Request, org: str, project: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        revs = views.reviews(rows)
        here = ui.here(request, REVIEW_FILTERS)
        p = ui.settle(ui.period(here.get("range")), revs)
        inside = [r for r in revs if p.holds(r["at"])]
        starts = ui.buckets(p, first=min((r["at"] for r in revs), default=None))
        entries = []
        for r in inside:
            entries.append((r["at"], "reviews", 1))
            entries += [(r["at"], s, n) for s, n in r["states"].items()]
        by_bucket = ui.tally(starts, entries)
        chart = here.get("chart") if here.get("chart") in CHARTS else "problems"
        if chart == "problems":
            graph = ui.bar_chart(starts, by_bucket, list(SHOWN_STATES), views.CHART_STATES, p.hourly)
        else:
            graph = ui.bar_chart(starts, by_bucket, ["reviews"], {"reviews": "Reviews"}, p.hourly)
        older = [r for r in revs if not p.holds(r["at"]) and r["states"]["open"]]
        rows_ = [review_row(r, False, p.end) for r in inside]
        listed, sort, matched = review_rows(rows_, here)
        found = [f for r in inside for f in r["findings"]]
        once = views.existing_once(inside)
        existing, existing_serious = len(once), sum(f["impact"] in SERIOUS for f in once)
        return render(state, "overview.html", ctx, v=views, here=here, period=p, revs=revs,
                      inside=inside, headline=headline(p, inside, older), need=views.need_words(inside), existing=existing, existing_serious=existing_serious, opened=open_items(revs, p.end),
                      caught=views.caught(inside, older, lambda r: f"/o/{org}/p/{project}/r/{r['key']}"),
                      older_rows=[review_row(r, True, p.end) for r in older],
                      older_words=views.existing_words(once) if existing else "",
                      spot=views.spot_words(inside, False),
                      no_evidence=views.without_evidence(found), merged=merged_open(revs),
                      chart=chart, charts=CHARTS, graph=graph, by_impact=by_impact(inside, revs),
                      listed=listed if here.get("all") else listed[:PAGE], matched=matched, sort=sort, total=len(rows_),
                      show_options=[(k, w, None) for k, w in SHOW.items()], filter_from=FILTER_FROM,
                      repos=sorted({r["repo"] for r in revs}))

    async def findings_page(request: Request, org: str, project: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        here = ui.here(request, FINDING_FILTERS)
        revs = views.reviews(rows)
        p = ui.settle(ui.period(here.get("range")), revs)
        # One rule for the headline, the list and every chip: the period's problems, plus the problems still open in
        # older reviews (open is a state, whatever the range), each of those marked as reviewed before this period.
        inside = [r for r in revs if p.holds(r["at"])]
        older = [r for r in revs if not p.holds(r["at"]) and r["states"]["open"]]
        found, counts, impacts, sources, parts = finding_rows(inside, here, older)
        shown = found if here.get("all") else found[:PROBLEM_PAGE]
        existing = [f for r in inside for f in r["findings"] if f["state"] == "pre_existing"]
        return render(state, "findings.html", ctx, v=views, here=here, period=p,
                      headline=problems_headline(p, inside, older), need=views.need_words(inside),
                      older_words=older_sentence(len(existing), sum(f["impact"] in SERIOUS for f in existing))
                      if existing else None,
                      groups=review_groups(shown, p.end, fold=not here.get("state")), shown=len(shown), matched=len(found),
                      total=sum(len(r["findings"]) for r in inside) + sum(r["states"]["open"] for r in older), many=len({r["repo"] for r in revs if r["repo"]}) > 1,
                      counts=counts, review=next((r for r in inside + older if r["key"] == here.get("review")), None),
                      open_all=here.get("state") == "open",
                      state_options=[(k, STATES[k], counts[k]) for k in ("open", "fixed", "pre_existing", "mistake")
                                     if counts[k] or here.get("state") == k],
                      impact_options=[(k or "none", words(k, IMPACTS), impacts[k]) for k in IMPACTS if impacts[k]],
                      source_options=[(k or "none", views.FOUND_BY[k], sources[k]) for k in views.FOUND_BY if sources[k]],
                      row_by=ROW_BY,
                      part_options=[(k, k, n) for k, n in sorted(parts.items())])

    app.router.add_get("/o/{org}/p/{project}", overview_page)
    app.router.add_get("/o/{org}/p/{project}/findings", findings_page)


FINDING_FILTERS = ("state", "impact", "source", "review", "pr", "q", "part")
PROBLEM_PAGE = 50  # rows before "show all"


def finding_rows(inside: list[dict], here: ui.Here, older=()) -> tuple[list, Counter, Counter, Counter, Counter]:
    """The latest round's problems of the given reviews, plus the open ones of `older` reviews (marked `older`),
    narrowed by state, impact, who found it (views.FOUND_BY), product area, review, merged pull request and search.
    Each filter's chip counts apply every other filter but its own. Each row carries `head` and `rest`
    (views.short_title). Order: open first (serious first), then fixed, older, not a problem; the most serious impact."""
    impact, src, key, q, state = (here.get(n) for n in ("impact", "source", "review", "q", "state"))
    tests = {
        "impact": lambda f: f["impact"] in SERIOUS if impact == "serious" else f["impact"] == ("" if impact == "none" else impact),
        "source": lambda f: f["found"]["group"] == ("" if src == "none" else src),
        "review": lambda f: f["review"]["key"] == key,
        "pr": lambda f: f["review"]["pr_state"] == "merged",
        "q": lambda f: ui.matches(f"{f['title']} {f['detail']} {f['where']} {f['review']['title']} {f['review']['branch']}", q),
        "state": lambda f: f["state"] == state,
        "part": lambda f: f["component"] == here.get("part"),
    }
    on = {n: t for n, t in tests.items()
          if here.get(n) and (n != "impact" or impact in IMPACTS or impact in ("none", "serious"))
          and (n != "state" or state in STATES) and (n != "pr" or here.get("pr") == "merged")
          and (n != "source" or src in views.FOUND_BY or src == "none")}

    def row(f, r, old):
        head, rest = views.short_title(f["title"], f["detail"])
        return dict(f, review=r, older=old, found=views.found_by(f), head=head, rest=rest)
    every = [row(f, r, False) for r in inside for f in r["findings"]]
    every += [row(f, r, True) for r in older for f in r["findings"] if f["state"] == "open"]

    def passing(skip):
        return [f for f in every if all(t(f) for n, t in on.items() if n != skip)]

    counts = Counter(f["state"] for f in passing("state"))
    impacts = Counter(f["impact"] for f in passing("impact") if f["state"] != "mistake" or state == "mistake")
    sources = Counter(f["found"]["group"] for f in passing("source"))
    parts = Counter(f["component"] for f in passing("part") if f["component"])
    rows = sorted(passing(None), key=lambda f: (views.ORDER.get(f["state"], 9), f["impact"] not in SERIOUS,
                                                list(IMPACTS).index(f["impact"]) if f["impact"] in IMPACTS else 99))
    return rows, counts, impacts, sources, parts


# Who found a problem, as its row says it (the review page's words); the reviewers' and questions' names unfold.
ROW_BY = views.FOUND_ONE

FOLDED = {"pre_existing": views.already_fold,
          "mistake": lambda n: f"{n} not a problem after all"}


def review_groups(rows: list[dict], now, fold: bool) -> list[dict]:
    """The list's rows by review: reviews with open problems first, then those with a serious older problem listed (so
    the older problems open serious first), then the newest. fold: the older problems and those that were not a problem
    after all sit behind their count under the review's rows (as on the review page)."""
    groups = {}
    for f in rows:
        groups.setdefault(f["review"]["key"], []).append(f)
    out = []
    for fs in groups.values():
        r = fs[0]["review"]
        folded = [(k, [f for f in fs if f["state"] == k]) for k in ("pre_existing", "mistake")] if fold else []
        out.append(dict(review=r, older=fs[0]["older"], stands=views.stands(r, now),
                        not_tested=views.coverage([r])["not_made"],
                        rows=[f for f in fs if not fold or f["state"] not in ("pre_existing", "mistake")],
                        folded=[(k, FOLDED[k](len(xs)), xs) for k, xs in folded if xs]))
    return sorted(out, key=lambda g: (not any(f["state"] == "open" for f in g["rows"]),
                                      not any(f["state"] == "pre_existing" and f["impact"] in SERIOUS for f in g["rows"]),
                                      -ui.parse_at(g["review"]["at"]).timestamp()))


def problems_headline(p: ui.Period, inside: list[dict], older: list[dict]) -> str:
    """The Problems page's sentence, every number a state chip's count: "Last 30 days: CodeCop reviewed 4 changes. The
    coding agent fixed 10 problems CodeCop's review found; 1 is still open." When the agent found some itself:
    "CodeCop's reviews found 7 of the 10 problems in these changes; the coding agent fixed 9 and 1 is still open". Problems still open from reviews
    before the period get their own sentence: "1 problem from an earlier review is still open." The older problems
    follow (older_sentence)."""
    found = [f for r in inside for f in r["findings"]]
    fixed = sum(f["state"] == "fixed" for f in found)
    here, before = sum(r["states"]["open"] for r in inside), sum(r["states"]["open"] for r in older)
    earlier = ""
    if before:
        earlier = earlier_words(before, len(older), here)
    if not inside:
        return f"{p.label}: no reviews." + (f" {earlier}" if earlier else "")
    if not views.who_found(found):  # the coding agent found some itself: the review's share, then the fixes
        did = views.found_lead(found, "these changes", True) + f"; the coding agent fixed {fixed or 'none'}"
    elif not fixed:
        did = "The coding agent fixed no problems"
    else:
        did = f"The coding agent fixed {views.plural(fixed, 'problem')} the reviews found"
    sep = ";" if views.who_found(found) else " and"
    if here:
        did += f"{sep} {here} {'is' if here == 1 else 'are'} still open"
    elif not before:
        did += f"{sep} none is still open"
    return f"{p.label}: CodeCop reviewed {views.plural(len(inside), 'change')}. {did}." + (f" {earlier}" if earlier else "")


def older_sentence(n: int, serious: int) -> tuple[str, str]:
    """The older problems over these changes (views.older_words): the first part links to them."""
    return views.older_words(n, serious, many=True)
