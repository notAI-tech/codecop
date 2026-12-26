"""The changes page: what the reviewed changes did to how the product behaves, across reviews.

Each business rule is a before → after pair the coding agent wrote for a review round, with the code places it points
at and the screenshot marks that show it. Rules belong to the period of their review's latest round (the round the
review page shows). Template changes.html, styles static/pages/changes.css.
"""

from __future__ import annotations

from collections import Counter
from itertools import groupby

from blacksheep import Request, Response

from . import ui, views
from .views import IMAGES_MIME, _text
from .web import render

FILTERS = ("q", "review", "area", "part", "screens", "open", "view")
NO_PART = "No part named"
DEPTH = 4  # folders kept for "area of the code": ui-v2/src/components/blocks
FIRST = 3  # rules shown per review before "show all"
ROOT = "Top-level files"


def area(path: str) -> str:
    """The part of the code a place points at: its folder, cut to DEPTH folders."""
    folders = path.strip("/").split("/")[:-1]
    return "/".join(folders[:DEPTH]) or ROOT


def short(path: str) -> str:
    """A code place as a reader scans it: the file name, its folder as a hint only when the name says little."""
    parts = path.strip("/").split("/")
    return "/".join(parts[-2:]) if len(parts) > 1 and parts[-1].split(".")[0] in ("index", "__init__", "page", "mod") else parts[-1]


def thumb(rect, width, height) -> dict | None:
    """A 16:10 crop of a screenshot around a mark's box [x, y, w, h] in image pixels: the image's size and offset
    inside the thumbnail and the mark's box in it, all as percentages. None when the box does not fit the image.
    The crop keeps the screenshot's whole width, so no word is cut at a side; a tall page is cut to the band around
    the mark."""
    if not (isinstance(rect, list) and len(rect) == 4 and type(width) is int and type(height) is int
            and width > 0 and height > 0 and all(type(n) in (int, float) for n in rect)):
        return None
    x, y, w, h = rect
    if not (0 <= x < width and 0 <= y < height and 0 < w <= width - x and 0 < h <= height - y):
        return None
    cw = width
    ch = cw / 1.6
    cx = 0
    cy = min(max(y + h / 2 - ch / 2, 0), max(height - ch, 0))
    pct = lambda n: f"{n * 100:.3f}%"  # noqa: E731
    return dict(img_w=pct(width / cw), img_l=pct(-cx / cw), img_t=pct(-cy / ch),
                box=[pct((x - cx) / cw), pct((y - cy) / ch), pct(w / cw), pct(h / ch)])


def rules(revs: list[dict], rows: list[dict], files: dict) -> list[dict]:
    """Each review's business rules as its shown round sent them, numbered as on the review page (C1, C2…), with the
    screenshot marks that show each, newest review first."""
    by_run = {}
    for r in rows:
        if r["kind"] in ("change", "report"):
            by_run.setdefault(r["body"]["run_id"], []).append(r)
    out = []
    multi = len({rev["repo"] for rev in revs}) > 1  # several repositories: an area is named with its repository first
    for rev in revs:
        # The rules of the last round that sent any (views.rules_round), which may be earlier than the latest round.
        mine = by_run.get(rev.get("rules_run")) or []
        if not any(r["kind"] == "report" and r["body"]["data"]["field"] == "screens" for r in mine):
            mine = mine + [r for r in by_run.get(rev["shown_run"]) or [] if r["kind"] == "report"]
        latest = {(r["body"]["data"]["before"], r["body"]["data"]["after"]): r for r in mine if r["kind"] == "change"}
        # Code places link to the pull request's commit only when no round of the rules or the head had uncommitted
        # changes: then the commit does not hold the change, and path and line stay plain text.
        dirty = any((rnd["record"].get("round") or {}).get("dirty") for rnd in rev["rounds"]
                    if rnd["run"] in (rev.get("rules_run"), rev["latest"]["run"]))
        linked = bool(rev["pr"] and rev["head"] and not dirty)
        found = {}
        for n, r in enumerate(latest.values(), 1):
            data = r["body"]["data"]
            places = [dict(p, side="after") for p in data.get("after_refs", ())] + \
                     [dict(p, side="before") for p in data.get("before_refs", ())]
            found[r["id"]] = dict(review=rev, id=r["id"], n=n, before=data.get("before", ""), after=data.get("after", ""), linked=linked,
                                  component=(data.get("component") or "").strip(), places=places,
                                  areas=list(dict.fromkeys((f"{rev['repo'].rsplit('/', 1)[-1]}: " if multi else "") + area(p["path"])
                                                          for p in places if p.get("path"))),
                                  marks=[])
        screens = next((r for r in reversed(mine) if r["kind"] == "report" and r["body"]["data"]["field"] == "screens"), None)
        value = _text(screens) if screens else None
        blobs = screens["body"]["data"].get("blobs", ()) if screens else ()
        for s, screen in enumerate(value if isinstance(value, list) else [], 1):
            blob = blobs[s - 1] if s - 1 < len(blobs) else {}
            shown = files.get(blob.get("sha256")) in IMAGES_MIME
            for m, mark in enumerate(screen.get("marks") or [], 1):
                if isinstance(mark, dict) and mark.get("change") in found:
                    found[mark["change"]]["marks"].append(dict(
                        screen=s, n=m, says=mark.get("says", ""), shows=screen.get("shows", ""),
                        image=blob.get("sha256") if shown else None,
                        crop=thumb(mark.get("box"), blob.get("width"), blob.get("height")) if shown else None))
        for r in found.values():  # the thumbnail: the first mark whose box can be drawn
            r["shot"] = next((m for m in r["marks"] if m["crop"]), None)
        out += found.values()
    return out


def narrow(found: list[dict], here: ui.Here) -> list[dict]:
    """The feed after its filters: search in the rule text, a review, an area of the code, a part of the product,
    only rules shown on a screen, only reviews with open problems."""
    if q := here.get("q"):
        found = [r for r in found if ui.matches(f"{r['before']} {r['after']} {r['component']}", q)]
    if key := here.get("review"):
        found = [r for r in found if r["review"]["key"] == key]
    if a := here.get("area"):
        found = [r for r in found if a in r["areas"]]
    if part := here.get("part"):
        found = [r for r in found if r["component"] == ("" if part == "none" else part)]
    if here.get("screens"):
        found = [r for r in found if r["marks"]]
    if here.get("open"):
        found = [r for r in found if r["review"]["states"]["open"]]
    return found


def breakdown(found: list[dict], keys) -> list[dict]:
    """Rules per key (a rule with places in two areas counts in each), largest first, with how many show on a screen."""
    counts, shown = Counter(), Counter()
    for r in found:
        for k in keys(r):
            counts[k] += 1
            shown[k] += bool(r["marks"])
    return [dict(key=k, count=n, shown=shown[k]) for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def in_force(everything: list[dict]) -> list[dict]:
    """The business rules in force now: those of reviews whose pull request merged, by part of the product (named
    parts A to Z, then the rules with no part), newest merge first within a part. Any age: the time range does not
    apply. Rules have no identity across pull requests, so a later rule that changes an earlier one is not matched;
    both are listed, the newer first."""
    merged = [r for r in everything if r["review"]["pr_state"] == "merged"]
    when = lambda r: ui.parse_at(r["review"]["pull"].get("state_at") or r["review"]["at"])  # noqa: E731
    parts = {}
    for r in sorted(merged, key=lambda r: (when(r), -r["n"]), reverse=True):
        parts.setdefault(r["component"] or NO_PART, []).append(r)
    order = sorted(k for k in parts if k != NO_PART) + ([NO_PART] if NO_PART in parts else [])
    return [dict(part=k, rules=parts[k], named=k != NO_PART) for k in order]


def feed(found: list[dict]) -> list[dict]:
    """Days, newest first, each with its reviews and their rules (already newest review first)."""
    days = []
    for day, items in groupby(found, key=lambda r: ui.parse_at(r["review"]["at"]).date()):
        groups = [list(group) for _, group in groupby(items, key=lambda r: r["review"]["key"])]
        reviews = [dict(review=group[0]["review"], rules=group) for group in groups]
        days.append(dict(day=day, reviews=reviews, count=sum(len(e["rules"]) for e in reviews)))
    return days


def register(app, state) -> None:
    async def changes_page(request: Request, org: str, project: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        files = await state.files(ctx.project["id"])
        here = ui.here(request, FILTERS)
        revs = views.reviews(rows)
        p = ui.settle(ui.period(here.get("range")), revs)
        everything = rules(revs, rows, files)
        inside = [r for r in everything if p.holds(r["review"]["at"])]
        before = [r for r in everything if p.held_before(r["review"]["at"])] if p.before else None
        starts = ui.buckets(p, first=min((r["at"] for r in revs), default=None))
        by_bucket = ui.tally(starts, [(r["review"]["at"], "onscreen" if r["marks"] else "plain", 1) for r in inside])
        graph = ui.bar_chart(starts, by_bucket, ["onscreen", "plain"],
                             {"onscreen": "Shown on a screen", "plain": "No screenshot"}, p.hourly)
        reviewed = list(dict.fromkeys(r["review"]["key"] for r in inside))
        shown = sum(bool(r["marks"]) for r in inside)
        with_open = sum(bool(r["review"]["states"]["open"]) for r in inside)

        def figure(now, prior, noun, series):
            return dict(value=now, spark=ui.spark(series), change=ui.change(now, prior, noun=noun, good=""))

        tiles = dict(
            rules=figure(len(inside), len(before) if before is not None else None, "rules",
                         [sum(c.values()) for c in by_bucket]),
            reviews=figure(len(reviewed), len({r["review"]["key"] for r in before}) if before is not None else None,
                           "reviews", []),
            shown=figure(shown, sum(bool(r["marks"]) for r in before) if before is not None else None, "rules",
                         [c["onscreen"] for c in by_bucket]),
            open=figure(with_open, None, "rules", []))
        # Named parts, largest first; rules without a part are one quiet line under them.
        listed = narrow(inside, here)
        parts = [b for b in breakdown(inside, lambda r: [r["component"]]) if b["key"]]
        names = {r["review"]["key"]: r["review"] for r in inside}
        if len(revs) < 3:  # fewer than three reviews: no trends or sparklines (one condition, rule 4)
            for t in tiles.values():
                t["spark"] = ""
        now = in_force(everything)
        return render(state, "changes.html", ctx, v=views, here=here, period=p, revs=revs, total=len(everything),
                      few=len(revs) < 3, now=now, now_view=here.get("view") == "now",
                      now_prs=len({(r["review"]["repo"], r["review"]["pr"]) for g in now for r in g["rules"]}),
                      inside=inside, listed=listed, days=feed(listed), tiles=tiles, graph=graph, first=FIRST,
                      reviewed=len(reviewed), parts=parts, unparted=sum(not r["component"] for r in inside), screens=any(r["marks"] for r in everything), root=ROOT, short=short,
                      areas=breakdown(inside, lambda r: r["areas"]),
                      by_review=[dict(b, review=names[b["key"]]) for b in breakdown(inside, lambda r: [r["review"]["key"]])],
                      chosen=names.get(here.get("review")),
                      many=len({r["repo"] for r in revs if r["repo"]}) > 1)

    app.router.add_get("/o/{org}/p/{project}/changes", changes_page)
