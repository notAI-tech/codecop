"""The product map: the parts of the product the coding agent changed, how people reach them, what they rely on and
what CodeCop's reviewers found, drawn as a flow, one lane per repository.

A part is the `component` the coding agent names on behaviour changes and problems, within one repository. Each lane
has three columns: how people reach a part (its screenshots and the ways in of its reviews' rounds), the parts, and
what a part relies on (settings, stored data, outside services from the rounds' places), with a line from each thing
to its part. A band between lanes holds how the repositories connect (the coding agent's connection records). The
layout is computed here (absolute boxes and one SVG of curves), with no graph library and no script. A click on a part
opens it beside the map (`?part=<slug>`): its behaviour changes word for word, its screenshots before and after, its
problems, how people reach it and what it relies on. The map is a state, not a period: every review counts, whatever
its date. Template map.html, styles static/pages/map.css.

Every behaviour change as one list, with its Merged and Not merged yet views, is the Behaviour changes page
(pages/changes.py, `…/changes`): out of the menu, linked from under the figures here, and linking back.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from blacksheep import Request, Response

from .. import facts as runtime_facts, runs
from . import ui, views
from .views import IMAGES_MIME, _text
from .web import redirect, render

# A crop on an opened part, in the screenshot's own pixels: (least width, greatest width, least height, greatest height).
PAGE_CROP = (220, 470, 110, 300)
MARGIN = (48, 32)  # pixels of the screenshot kept beside and above and below a mark
PAIR_W = 228  # widest crop, in pixels, that still sits beside its pair in the opened part at its own size
THUMB = (150, 92)  # the largest a screenshot's window is drawn on the map, in pixels
SEEN = 0.45  # a map window shows at least this share of its screenshot's width, so the screen is recognisable
FIRST_REVIEWS = 10  # reviews shown under "Added by each review" before "Show all"

# The map's geometry, in pixels. Columns: (x, width) inside the map.
MAP_W = 1150
LEFT, MID, RIGHT = (14, 300), (380, 400), (846, 290)
H_PART, H_WAY, H_SHOT_TEXT, H_REL, H_MORE = 60, 32, 44, 46, 22
GAP, LANE_HEAD, LANE_PAD, BAND = 10, 36, 16, 46
CONN_W = MID[1] + 170  # a connection's pill in the band, ending under the parts' right edge
# Average glyph widths, in pixels, of the map's type sizes, to size boxes so their words wrap instead of being cut.
PX_SMALL, PX_TEXT, PX_NAME, PX_CHIP, PX_MONO, PX_PILL = 6.9, 7.4, 8.4, 7.9, 7.8, 6.0
CHIP_W = (MID[1] - 8) / 2
FULL_ROWS = 8  # parts with a full row (and their lines) per lane; the rest are packed two to a row
PACKED = 12  # packed parts shown per lane before "+ N more parts"
WAYS_SHOWN = 3  # ways in beside a part before "+ N more"

# Where each kind of place goes and the small words under it.
KINDS = {"way in": ("left", ""), "route": ("left", "route"), "setting": ("right", "setting"),
         "query": ("right", "table"), "migration": ("right", "table"),
         "outbound call": ("right", "outside service"), "model call": ("right", "outside service")}
# A place with no name of the agent's is labelled by its kind in words, its line of code small under it.
KIND_WORDS = {"setting": "a setting read here", "query": "a database query", "migration": "a database change",
              "outbound call": "a call to an outside service", "model call": "a call to an AI model"}
# What the fold under the map calls each kind of place it holds: (one, many).
FOLD_WORDS = {"way in": ("way in", "ways in"), "route": ("route", "routes"), "setting": ("setting", "settings"),
              "query": ("database query", "database queries"), "migration": ("database change", "database changes"),
              "outbound call": ("call to an outside service", "calls to outside services"),
              "model call": ("call to an AI model", "calls to AI models")}
# CodeCop's own kinds of place that are not things a part relies on (as the records spell them): never a box of
# their own. One named like a thing adds nothing to that thing's box, so they are left out.
FOUND_BY = {"validation or parsing", "regex"}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "HTTP"}
TRIED = {"proof": "tried", "answered": "explained"}  # how a way in was answered; anything else: not tried
TRIED_ORDER = ("not tried", "explained", "tried")


def norm(name: str) -> str:
    """One part whatever its spacing or case: "Stats  Panel" and "stats panel" are the same part."""
    return " ".join((name or "").split()).casefold()


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "part"


def review_name(rev: dict, many: bool) -> str:
    """A review as the pages name it (templates/_m.html review_name)."""
    head = (rev["repo"].rsplit("/", 1)[-1] + " " if many and rev.get("repo") else "") + (f"#{rev['pr']} " if rev["pr"] else "")
    return head + (rev.get("title") or rev.get("branch") or views.plural(len(rev.get("files") or ()), "changed file"))


def state(rev: dict) -> dict:
    """Where a review's behaviour changes stand: merged, closed without merging, in a pull request, or on a branch with
    no pull request yet. words: as the map and the opened part say it."""
    pr, url = rev["pr"], (rev.get("pull") or {}).get("url") or ""
    if rev["pr_state"] == "merged":
        return dict(key="merged", words=f"merged in #{pr}", url=url)
    if rev["pr_state"] == "closed":
        return dict(key="closed", words=f"closed without merging, #{pr}", url=url)
    if pr:
        return dict(key="open", words=f"in pull request #{pr}", url=url)
    return dict(key="open", words=views.no_pr_words(rev), url="")


def fits(mark: dict) -> tuple | None:
    """A mark's box and its screenshot's size, (x, y, w, h, width, height), when the box lies inside the picture."""
    box, width, height = mark.get("box"), mark.get("width"), mark.get("height")
    if not (isinstance(box, list) and len(box) == 4 and type(width) is int and type(height) is int
            and width > 0 and height > 0 and all(type(n) in (int, float) for n in box)):
        return None
    x, y, w, h = box
    return (x, y, w, h, width, height) if 0 <= x < width and 0 <= y < height and 0 < w <= width - x and 0 < h <= height - y else None


def pct(n: float) -> str:
    return f"{n * 100:.3f}%"


def window(f: tuple, cw: float, ch: float) -> dict:
    """The place of a cw x ch window of the screenshot centred on the mark (kept inside the picture), as percentages."""
    x, y, w, h, width, height = f
    cx = min(max(x + w / 2 - cw / 2, 0), width - cw)
    cy = min(max(y + h / 2 - ch / 2, 0), height - ch)
    return dict(w=round(cw), h=round(ch), img_w=pct(width / cw), img_l=pct(-cx / cw), img_t=pct(-cy / ch),
                box=[pct((x - cx) / cw), pct((y - cy) / ch), pct(w / cw), pct(h / ch)])


def crop(mark: dict, size: tuple[int, int, int, int]) -> dict | None:
    """A window of the screenshot close around a mark, at the picture's own size, never enlarged: the mark with a
    modest margin, within the least and greatest size. None when the box does not fit the picture, or the window
    would have to shrink the mark: no picture rather than an unreadable one."""
    if not (f := fits(mark)):
        return None
    x, y, w, h, width, height = f
    cw = min(width, max(size[0], min(size[1], w + 2 * MARGIN[0])))
    ch = min(height, max(size[2], min(size[3], h + 2 * MARGIN[1])))
    return None if w > cw or h > ch else window(f, cw, ch)


def thumb(mark: dict) -> dict | None:
    """The map's small window of a screenshot, scaled down: centred on the mark, at least SEEN of the picture's width
    (so the screen is recognisable, not a stripe of it) and the whole mark where the picture allows, in the map's
    window shape; drawn at most THUMB. None when the box does not fit the picture."""
    if not (f := fits(mark)):
        return None
    x, y, w, h, width, height = f
    shape = THUMB[1] / THUMB[0]
    want = max(width * SEEN, w * 1.3, h * 1.3 / shape)
    cw, ch = min(width, want), min(height, want * shape)
    out = window(f, cw, ch)
    dw = THUMB[0] if ch / cw * THUMB[0] <= THUMB[1] else THUMB[1] * cw / ch
    out.update(w=round(dw), h=round(dw * ch / cw))
    return out


def whole(mark: dict) -> list[str] | None:
    """A mark's box as percentages of its whole screenshot, None when it does not fit."""
    if not (f := fits(mark)):
        return None
    x, y, w, h, width, height = f
    return [f"{n / size * 100:.4f}%" for n, size in zip((x, y, w, h), (width, height, width, height))]


SIDES = {"before": "before", "after": "after"}  # which side of the change a screenshot shows; "" when not said


def behaviours(revs: list[dict], rows: list[dict], files: dict) -> tuple[list[dict], list[dict]]:
    """Every review's behaviour changes as its review page shows them (the last round that sent any, numbered 1, 2…),
    each with its state, the files and file:lines it points at and the screenshot marks that show it; newest review
    first. And the screenshots with no mark on a known behaviour change, none dropped: one marked on a problem carries
    that problem's id (`finding`) and goes with the problem's part; any other belongs to the part it names
    (`component`, "" when it names none)."""
    by_run = defaultdict(list)
    for r in rows:
        if r["kind"] in ("change", "report"):
            by_run[r["body"]["run_id"]].append(r)
    out, loose = [], []
    for rev in revs:
        mine = by_run.get(rev.get("rules_run")) or []
        latest = {(r["body"]["data"]["before"], r["body"]["data"]["after"]): r for r in mine if r["kind"] == "change"}
        st = state(rev)
        found = {}
        for n, r in enumerate(latest.values(), 1):
            data = r["body"]["data"]
            refs = [p for side in ("after_refs", "before_refs") for p in data.get(side) or () if p.get("path")]
            found[r["id"]] = dict(review=rev, n=n, before=data.get("before", ""), after=data.get("after", ""),
                                  component=" ".join((data.get("component") or "").split()), state=st, marks=[],
                                  paths=[p["path"] for p in refs], refs={f"{p['path']}:{p.get('line')}" for p in refs})
        is_screens = lambda r: r["kind"] == "report" and r["body"]["data"]["field"] == "screens"  # noqa: E731
        screens = next((r for r in reversed(mine) if is_screens(r)), None) or \
            next((r for r in reversed(by_run.get(rev["shown_run"]) or []) if is_screens(r)), None)
        value = _text(screens) if screens else None
        blobs = screens["body"]["data"].get("blobs", ()) if screens else ()
        for s, screen in enumerate(value if isinstance(value, list) else [], 1):
            if not isinstance(screen, dict):
                continue
            blob = blobs[s - 1] if s - 1 < len(blobs) else {}
            image = blob.get("sha256") if files.get(blob.get("sha256")) in IMAGES_MIME else None
            marks = [(n, m) for n, m in enumerate(screen.get("marks") or [], 1) if isinstance(m, dict)]
            base = dict(review=rev, screen=s, shows=screen.get("shows", ""), image=image, width=blob.get("width"),
                        height=blob.get("height"), side=SIDES.get(screen.get("side"), ""), of=str(screen.get("of") or ""))
            known = [(n, m) for n, m in marks if m.get("change") in found]
            for n, mark in known:
                found[mark["change"]]["marks"].append(dict(base, n=n, says=mark.get("says", ""), box=mark.get("box")))
            if not known:
                n, first = next(((n, m) for n, m in marks if m.get("finding")), None) or \
                    next(((n, m) for n, m in marks if m.get("box")), (0, {}))
                loose.append(dict(base, component=" ".join(str(screen.get("component") or "").split()), n=n,
                                  says=first.get("says", ""), box=first.get("box"), finding=first.get("finding") or ""))
        out += found.values()
    return out, loose


def part_state(items: list[dict]) -> str:
    """Where a part's behaviour changes stand, in a few words: the review's words when they all stand the same way,
    else how many are merged and how many are not."""
    if not items:
        return ""
    words = {b["state"]["words"] for b in items}
    if len(words) == 1:
        return words.pop()
    merged = sum(b["state"]["key"] == "merged" for b in items)
    return f"{merged} merged, {len(items) - merged} not merged yet" if merged else "not merged yet"


def counts(findings: list[dict]) -> dict:
    """A part's problems as the Problems page counts their states: fixed, still open, already in the code."""
    c = Counter(f["state"] for f in findings)
    return dict(fixed=c["fixed"], open=c["open"], already=c["pre_existing"])


def settings(rows, parts, revs):
    history = defaultdict(list)
    for rev in revs:
        for change in (rev["latest"]["record"].get("round") or {}).get("setting_changes") or ():
            if change["kind"] in ("added", "default changed"):
                history[rev["repo"], change["name"]].append((change["kind"], rev))
    owners = defaultdict(list)
    for part in parts.values():
        for item in part["right"]:
            if "setting" in item["words"]:
                owners[part["repo"], item["label"].casefold()].append(part)
    found = []
    for row in rows:
        for entry in row["body"]["data"]["entries"]:
            reads = list(dict.fromkeys(f"{path}:{line}" for path, line, _ in entry["reads"]))
            defaults = list(dict.fromkeys(value for _, _, value in entry["reads"] if value))
            if reads:
                found.append(dict(entry, repo=row["repo"], defaults=defaults, reads=reads,
                                  history=history[row["repo"], entry["name"]],
                                  parts=owners[row["repo"], entry["name"].casefold()]))
    return sorted(found, key=lambda e: (e["repo"], -len(e["reads"]), e["name"].casefold()))  # the most read first


def build_boxes(entries):
    groups = defaultdict(list)
    for entry in entries:
        groups[entry["kind"]].append(entry)
    for kind, group in groups.items():
        first = group[0]
        if len(group) == 1:
            yield first
            continue
        fields = [d for e in group for d in e["declarations"]]
        if kind == "Compose":
            names = [v for k, v, *_ in fields if k == "name"]
            summary = ""
        else:
            names = [] if kind == "Container" else [e["name"] for e in group]
            summary = runs.summary(dict(declarations=fields))
        yield dict(first, kind=f"{kind} · {len(group)} files", name=", ".join(dict.fromkeys(names)), summary=summary)


def latest_facts(rows, dimension):
    facts = [r for r in rows if r["kind"] == "fact" and r["body"]["data"]["dimension"].strip().casefold() == dimension
             and r["body"]["lifecycle"] in ("active", "proposed", "draft")]
    replaced = {r["body"].get("corrects") for r in facts}
    latest = {}
    for r in sorted(facts, key=lambda r: r["body"]["at"], reverse=True):
        if r["id"] not in replaced:
            data = r["body"]["data"]
            key = r["repo"], data["subject"].strip().casefold()
            latest.setdefault(key, dict(data, repo=r["repo"], id=r["id"], branch=r.get("branch"),
                                        pr=r.get("pr"), run=r["body"].get("run_id")))
    return latest


def runtime(rows, checkouts):
    scans = {r["repo"]: r for r in rows if r["kind"] == "runtimefiles"}
    repos = set(checkouts) | {r["repo"] for r in rows if r.get("repo")}
    latest = latest_facts(rows, "runtime")
    slots = {"Where it runs": [], "Machines": [], "Storage": [], "Migrations and jobs": []}
    panels = {repo: dict(repo=repo, scan=scans.get(repo), build=[], more=[], workloads=defaultdict(list), answers=[])
              for repo in sorted(repos)}
    bases = defaultdict(list)
    sets = defaultdict(list)
    for (repo, subject), answer in latest.items():
        checks = dict(scans[repo]["body"]["data"]["checks"]) if repo in scans else {}
        answer["mark"] = runtime_facts.mark(answer["id"], answer, checks)
        bases[repo].append(answer["basis"])
        slots.get(subject.capitalize(), panels[repo]["answers"]).append(answer)
    for repo, scan in scans.items():
        panel = panels[repo]
        for name, source, path, line in scan["body"]["data"]["set_in"]:
            sets[repo, name].append((source, path, line))
        folder = (checkouts.get(repo) or {}).get("folder", repo.split("/")[-1])
        for entry in scan["body"]["data"]["entries"]:
            box = dict(entry, summary=runs.summary(entry))
            owners = [p for name, p in panels.items() if name != repo and
                      runs.paired(name, entry, folder, bases[name])]
            for owner in owners:
                owner["workloads"][repo].append(box)
            if not owners:
                fold = entry["kind"].startswith(("Kubernetes", "Helm"))
                panel["more" if fold else "build"].append(box)
        panel["build"] = list(build_boxes(panel["build"]))
        panel["charts"] = all(e["kind"] == "Helm" for e in panel["more"])
    visible = [p for p in panels.values() if p["build"] or p["workloads"] or p["more"] or p["answers"]]
    visible.sort(key=lambda p: not p["workloads"])
    checkouts = {r: c for r, c in checkouts.items() if c}
    asked = {r: c["asked"] for r, c in checkouts.items() if c["asked"]}
    current = next(iter(checkouts), None)
    different = [(r, c["branch"]) for r, c in checkouts.items() if c["branch"] and c["branch"] != checkouts[current]["branch"]]
    return dict(slots=slots, panels=visible, scans=scans, sets=sets, many=len(repos) > 1, empty=not visible and not latest,
                asked=asked, different=different, current=current, branch=checkouts[current]["branch"] if current else "")


def project_map(revs: list[dict], rows: list[dict], files: dict, checkouts=None) -> dict:
    """The parts of every repository of the project, with what they are reached through and rely on, and what the
    map, the opened part and the fold under the map show."""
    found, loose = behaviours(revs, rows, files)
    many = len({r["repo"] for r in revs}) > 1
    parts = {}

    def part(repo, key, name, review=None):
        p = parts.setdefault((repo, key), dict(repo=repo, name=name, named=review is None, review=review, behaves=[],
                                               findings=[], reviews={}, screens=[], left={}, right=[], spell=Counter()))
        p["spell"][name] += 1
        return p

    for b in found:  # newest review first: a part keeps its newest spelling
        rev = b["review"]
        if b["component"]:
            p = part(rev["repo"], norm(b["component"]), b["component"])
        else:  # behaviour changes that name no part: one node per review they came from
            p = part(rev["repo"], "\0" + rev["key"], f"From the review “{review_name(rev, many)}”", rev)
        p["behaves"].append(b)
        p["reviews"][rev["key"]] = rev
    unplaced = []
    for rev in revs:
        nameless = [f for f in rev["findings"] if not f["component"]]
        for f in rev["findings"]:
            if f["component"]:
                p = part(rev["repo"], norm(f["component"]), f["component"])
                p["findings"].append(dict(f, review=rev))
                p["reviews"].setdefault(rev["key"], rev)
        if nameless:
            unplaced.append(dict(kind=("problem", "problems"), n=len(nameless), text=f"{views.plural(len(nameless), 'problem')} with "
                                 f"no part named, from the review “{review_name(rev, many)}”"))
    shots_without = Counter()
    problem_of = {r["id"]: r["body"]["data"] for r in rows if r["kind"] == "finding"}
    for sc in loose:  # a screenshot of a part known from its behaviour changes or problems
        problem = problem_of.get(sc["finding"]) or {}
        if problem:  # marked on a problem: that problem's part, else the screenshot's own
            sc["component"] = " ".join(str(problem.get("component") or "").split()) or sc["component"]
            sc["problem"] = views.short_title(problem.get("title") or "", problem.get("detail") or "")[0]
        key = (sc["review"]["repo"], norm(sc["component"]))
        if sc["component"] and key in parts:
            parts[key]["screens"].append(sc)
            parts[key]["spell"][sc["component"]] += 1
        else:
            shots_without[sc["review"]["key"]] += 1
    review_by = {rev["key"]: rev for rev in revs}
    unplaced += [dict(kind=("screenshot", "screenshots"), n=n, text=f"{views.plural(n, 'screenshot')} with no part named, from the "
                      f"review “{review_name(review_by[k], many)}”") for k, n in shots_without.items()]
    # Slugs: the part's name; a name two repositories share gets its repository's name in front.
    used = set()
    for p in parts.values():  # a part keeps the spelling its records use most (the first seen on a tie)
        if p["named"]:
            p["name"] = p["spell"].most_common(1)[0][0]
    taken = Counter(slug(p["name"]) for p in parts.values() if p["named"])
    for p in parts.values():
        if p["named"]:
            s = slug(p["name"]) if taken[slug(p["name"])] == 1 else slug(f"{p['repo'].rsplit('/', 1)[-1]} {p['name']}")
        else:
            s = "review-" + p["review"]["key"]
        while s in used:
            s += "-2"
        used.add(s)
        p["slug"] = s
        p["files"] = {path for b in p["behaves"] for path in b["paths"]} | \
            {f["where"].rpartition(":")[0] or f["where"] for f in p["findings"] if f["where"]}
        p["refs"] = {r for b in p["behaves"] for r in b["refs"]} | {f["where"] for f in p["findings"] if f["where"]}
        p["at"] = max((r["at"] for r in p["reviews"].values()), default="")
        p["state"] = part_state(p["behaves"])
        p["sub"] = ((("" if p["named"] else "part not named · ") + views.plural(len(p["behaves"]), "behaviour change")
                     + " · " + p["state"]) if p["behaves"] else "")
        p["merged"] = bool(p["behaves"]) and all(b["state"]["key"] == "merged" for b in p["behaves"])
        p["findings"].sort(key=lambda f: views.ORDER.get(f["state"], len(views.ORDER)))
        p["counts"] = counts(p["findings"])
        p["problem_part"] = Counter(f["component"] for f in p["findings"]).most_common(1)[0][0] if p["findings"] else ""
        p["shot_count"] = len({(m["review"]["key"], m["screen"]) for b in p["behaves"] for m in b["marks"]} |
                              {(sc["review"]["key"], sc["screen"]) for sc in p["screens"]})
        p["shot"] = shot(p)
    unplaced = place(revs, parts, many) + unplaced
    for p in parts.values():
        p["ways"] = sorted(p.pop("left").values(), key=lambda w: (-TRIED_ORDER.index(w["tried"]), w["label"].casefold()))
    first_review = {}  # the review that first named each part: "+ part" under Added by each review
    for b in reversed(found):
        if b["component"]:
            first_review.setdefault((b["review"]["repo"], norm(b["component"])), b["review"]["key"])
    added = []
    for rev in revs:
        mine = [b for b in found if b["review"]["key"] == rev["key"]]
        if not mine:
            continue
        touched = list(dict.fromkeys(norm(b["component"]) for b in mine if b["component"]))
        added.append(dict(review=rev, count=len(mine), unnamed=parts.get((rev["repo"], "\0" + rev["key"])),
                          parts=[dict(part=parts[(rev["repo"], k)], new=first_review.get((rev["repo"], k)) == rev["key"])
                                 for k in touched]))
    fold = Counter()  # what the fold under the map holds, by kind (one, many): routes, settings, problems with no part…
    for u in unplaced:
        fold[u["kind"]] += u["n"]
    states = Counter(f["state"] for rev in revs for f in rev["findings"])
    serious = Counter(f["state"] for rev in revs for f in rev["findings"] if f.get("impact") in views.SERIOUS)
    review_of = {rnd["run"]: rev for rev in revs for rnd in rev["rounds"]}
    links = connections(review_of, rows)
    for c in links:  # from the part whose behaviour change or problem has the connection's file, else from the lane
        path = c["where"].rpartition(":")[0] or c["where"]
        mine = [p for p in parts.values() if p["repo"] == c["source"] and path and path in p["files"]]
        mine.sort(key=lambda p: c["review"] is None or c["review"]["key"] not in p["reviews"])
        c["part"] = mine[0] if mine else None
    scans = [r for r in rows if r["kind"] == "settings" and r["body"]["data"]["entries"]]
    expectations = list(latest_facts(rows, "expectation").values())
    for fact in expectations:
        fact["mark"] = runtime_facts.mark(fact["id"], fact, {})
        fact["review"] = review_of.get(fact["run"])
    return dict(parts=parts, expectations=expectations, runtime=runtime(rows, checkouts or {}), settings=settings(scans, parts, revs), scans=scans,
                total=len(found), added=added, connections=links, many=many,
                repos=list(dict.fromkeys(r["repo"] for r in revs)),
                merged=sum(b["state"]["key"] == "merged" for b in found),
                closed=sum(b["state"]["key"] == "closed" for b in found),
                problems=dict(fixed=states["fixed"], open=states["open"], already=states["pre_existing"],
                              open_serious=serious["open"], already_serious=serious["pre_existing"]),
                unplaced=[(views.plural(n, *kind), [u for u in unplaced if u["kind"] == kind]) for kind, n in fold.most_common()])


def shot(p: dict) -> dict | None:
    """The screenshot on a part's node: an after one first, then one whose side is not said, then a before one;
    with a window of it at its own size around its mark."""
    marks = [m for b in p["behaves"] for m in b["marks"]] + p["screens"]
    for want in ("after", "", "before"):
        for m in marks:
            if m["side"] == want and m["image"]:
                return dict(m, thumb=thumb(m))
    return dict(marks[0], thumb=None) if marks else None


def place_label(x: dict) -> tuple[str, str, bool]:
    """A place as the map labels it: (label, code, mono). Its `name` when the agent gave one (in mono for a setting,
    table or route). Else the words of its line before any "|" (the rest is the record's own notes); a way in or a
    route is labelled by them, a setting, table or outside service by its kind in words with that line as its code."""
    if name := " ".join(str(x.get("name") or "").replace("`", "").split()):
        return name, "", x.get("aspect") in ("setting", "query", "migration", "route")
    line, where = " ".join(str(x.get("line") or "").replace("`", "").split()), (x.get("where") or "").strip()
    bits = [b.strip() for b in line.split("|")]
    if len(bits) > 1 and bits[0] == where:
        bits = bits[1:]
    text = bits[0] or where
    if x.get("aspect") in KIND_WORDS:
        return KIND_WORDS[x["aspect"]], text, False
    return text, "", x.get("aspect") == "route"


def place(revs: list[dict], parts: dict, many: bool) -> list[dict]:
    """Put each place of each review's latest round (ways in and routes; settings, tables and outside services) on
    its part; return a line for each place that could not be placed, or that has nothing to show (no name, and a
    line that says no more than its kind, such as a bare "GET"). A place with a name is listed by it; places with no
    name (older records) are counted: one line per review, kind and reason."""
    of_review, changed = defaultdict(list), defaultdict(list)  # a review's parts; those its behaviour changes name
    for p in parts.values():
        for key in p["reviews"]:
            of_review[key].append(p)
        for key in {b["review"]["key"] for b in p["behaves"]}:
            changed[key].append(p)
    out, counted = [], Counter()  # places with no name that could not be placed: (review, aspect, reason) -> how many
    for rev in revs:
        mine = of_review[rev["key"]]
        for x in (rev["latest"]["record"].get("round") or {}).get("places") or ():
            if not isinstance(x, dict):
                continue
            if x.get("aspect") in KINDS:
                side, word = KINDS[x["aspect"]]
            elif x.get("name") and x.get("part") and x.get("aspect") not in FOUND_BY:
                # A kind the map does not know: drawn on the right, in the agent's words.
                side, word = "right", " ".join(str(x.get("aspect") or "").split())
            else:
                continue
            label, code, mono = place_label(x)
            if not label:
                continue
            named = " ".join(str(x.get("part") or "").split())
            where = (x.get("where") or "").strip()
            bare = not code and not x.get("name") and (len(label) < 3 or not set(label.upper().split()) - METHODS)
            if bare:
                p, why = None, ("it has no name and its line says only its kind",
                                "they have no name and their lines say only their kind")
            elif named:
                p = parts.get((rev["repo"], norm(named)))
                why = (f"it names the part “{named}”, which has no behaviour change or problem",
                       f"they name the part “{named}”, which has no behaviour change or problem")
            else:
                # Stand-in for places recorded before they named their part (the core's `part` key); it goes once
                # places name their part: a place whose file:line is a ref of one part's behaviour change or problem
                # in this review goes there, else the review's only part.
                hit = [q for q in mine if where and where in q["refs"]]
                p = hit[0] if len(hit) == 1 else (changed[rev["key"]][0] if len(changed[rev["key"]]) == 1 else None)
                why = ("the review did not say which part it belongs to, and it changed several parts",
                       "the review did not say which part each belongs to, and it changed several parts")
            if p is None:
                if x.get("name"):
                    out.append(dict(kind=FOLD_WORDS.get(x["aspect"], ("place", "places")), n=1, text=f"{(word or 'way in').capitalize()} {label}, "
                                    f"from the review “{review_name(rev, many)}”: {why[0]}"))
                else:
                    counted[(rev["key"], x["aspect"], why)] += 1
                continue
            tried = TRIED.get(x.get("how") or "", "not tried")
            item = dict(label=label, code=code, mono=mono, word=word, tried=tried, review=rev, where=where,
                        answer=re.sub(r"^[a-z]+(?:_[a-z]+)*:\s+", "", x.get("answer") or ""))
            if side == "left":
                had = p["left"].get(label.casefold())
                if not had or TRIED_ORDER.index(tried) > TRIED_ORDER.index(had["tried"]):
                    p["left"][label.casefold()] = item
                continue
            # On the right, each thing once: a name listing several ("a, b") is that many things, and a thing named
            # under several kinds is one box with its kinds.
            for one in ([n.strip() for n in label.split(",") if n.strip()] if x.get("name") else [label]):
                key = (one.casefold(), code.casefold())
                had = next((r for r in p["right"] if r["key"] == key), None)
                if had is None:
                    p["right"].append(dict(item, label=one, key=key, words=[word] if word else []))
                elif word and word not in had["words"]:
                    had["words"].append(word)
    by_key = {rev["key"]: rev for rev in revs}
    for (key, aspect, why), n in counted.items():
        kind = FOLD_WORDS.get(aspect, ("place", "places"))
        out.append(dict(kind=kind, n=n, text=f"{views.plural(n, *kind)} from the review "
                        f"“{review_name(by_key[key], many)}”: {why[n > 1]}"))
    return out


def connections(review_of: dict, rows: list[dict]) -> list[dict]:
    """How the project's repositories connect, as the coding agent recorded it (note `connects`, kind "connection"):
    from the record's repository to the one it names, the agent's sentence and the review it came from; newest first,
    the same connection (both repositories, words, file) once."""
    out = {}
    for r in reversed(rows):
        if r["kind"] != "connection":
            continue
        data = r["body"]["data"]
        to, how = " ".join(str(data.get("repo") or "").split()), " ".join(str(data.get("how") or "").split())
        if to and how:
            where = data.get("where") or ""  # the file is the key: a line that moved between rounds is the same connection
            out.setdefault((r["repo"], to, norm(how), where.strip().partition(":")[0]),
                           dict(source=r["repo"], to=to, how=how, where=where, review=review_of.get(r["body"]["run_id"])))
    return list(out.values())


# ------------------------------------------------------------------ the layout


def nlines(text: str, px: float, room: float) -> int:
    """How many lines `text` takes in `room` pixels at `px` a glyph, wrapped as the page wraps it: at spaces and after
    "/" (the template offers a break there), and a piece longer than the line broken where it must."""
    room, lines, used = max(room, 40), 1, 0.0
    for piece in re.split(r"(?<=[ /])", text):
        w = len(piece.rstrip(" ")) * px * 1.04
        if used and used + w > room:
            lines, used = lines + 1, 0.0
        if w > room:
            lines += int(w // room)
            used = w % room
        else:
            used += len(piece) * px * 1.04
    return lines


def pill_words(c: dict) -> list[str]:
    return [w for n, w in ((c["fixed"], f"{c['fixed']} fixed"), (c["open"], f"{c['open']} still open"),
                           (c["already"], f"{c['already']} already in the code")) if n]


def part_h(p: dict) -> float:
    """A part in a full row: its name beside its problem pills (the name wraps), and its count and state under it."""
    room, pills = MID[1] - 27, pill_words(p["counts"])
    beside = sum(PX_PILL * len(w) + 12 for w in pills) + 4 * len(pills) + (8 if pills else 0)
    return max(H_PART, 15 + nlines(p["name"], PX_NAME, room - beside) * 19 + 2 + nlines(p["sub"], PX_SMALL, room) * 17)


def chip_h(p: dict, w: float) -> float:
    """A packed part: its name, its count and state, and its problem pills on as many rows as they need."""
    room = w - 27
    rows, left = 0, 0.0
    for n in pill_words(p["counts"]):
        need = 5.9 * len(n) + 14
        if rows == 0 or left < need:
            rows, left = rows + 1, room
        left -= need + 4
    sub = nlines(p["sub"], PX_SMALL, room) * 16 if p["sub"] else 0
    return 15 + nlines(p["name"], PX_CHIP, room) * 18 + sub + (4 + rows * 20 if rows else 0)


def way_h(wy: dict) -> float:
    room = LEFT[1] - 26 - 17 - (PX_SMALL * len(wy["word"]) + 8 if wy["word"] else 0)
    return max(H_WAY, 14 + nlines(wy["label"], PX_MONO if wy["mono"] else PX_SMALL, room - (6 if wy["mono"] else 0)) * 17)


def shot_h(s: dict) -> float:
    t = s["thumb"]
    room = LEFT[1] - 24 - ((t["w"] + 10) if t else 0)
    words = (f"{s['side'].capitalize()}: " if s["side"] else "") + (s["says"] or s["shows"])
    return max(32 + nlines(words, PX_SMALL, room) * 17, (t["h"] + 12) if t else H_SHOT_TEXT)


def thing_words(words: list[str]) -> list[str]:
    """A box's kind line: the map's own kinds of thing when it has one, else the agent's own words."""
    own = {w for side, w in KINDS.values() if side == "right"}
    return [w for w in words if w in own] or list(words)


def rel_h(r: dict, words: list[str] = (), owners: int = 1) -> float:
    """A thing on the right: its name, its code, and its small line (its kinds, how many parts use it)."""
    room = RIGHT[1] - 50
    small = " · ".join(([] if r["code"] else list(words or r["words"])) + ([f"used by {owners} parts"] if owners > 1 else []))
    return max(H_REL, 10 + nlines(r["label"], PX_MONO if r["mono"] else PX_TEXT, room) * 18
               + (nlines(r["code"], 7.2, room) * 16 if r["code"] else 0) + nlines(small, PX_SMALL, room) * 17)


def curve(x1: float, y1: float, x2: float, y2: float) -> str:
    mx = (x1 + x2) / 2
    return f"M{x1:.0f},{y1:.0f} C{mx:.0f},{y1:.0f} {mx:.0f},{y2:.0f} {x2:.0f},{y2:.0f}"


def stack(heights: list[float]) -> float:
    return sum(heights) + GAP * max(len(heights) - 1, 0)


def lane(parts: list[dict], top: float, li: int) -> tuple[list[dict], float]:
    """One repository's lane from `top`: the parts with something beside them get a row each (as tall as the part,
    its left stack and its own right things, the left stack centred on the part), at most FULL_ROWS, named parts
    before the nodes of behaviour changes with no part named; the rest are packed two to a row (those nodes after the
    named parts, parts with problems only last), at most PACKED, then "+ N more parts". A thing on the right with the
    same kind and name on several parts is one node, at the mean height of its parts, pushed down to clear the one
    above. Every box is as tall as its words need: nothing is cut. Returns the nodes and the lane's bottom."""
    nodes, y = [], top + LANE_HEAD
    weight = lambda p: (p["named"], len(p["behaves"]) + len(p["findings"]), p["at"])  # noqa: E731
    beside = sorted((p for p in parts if p["behaves"] and (p["shot"] or p["ways"] or p["right"])), key=weight, reverse=True)
    rows = beside[:FULL_ROWS]
    rest = sorted((p for p in parts if p["behaves"] and p not in rows), key=weight, reverse=True)
    only = sorted((p for p in parts if not p["behaves"]), key=weight, reverse=True)
    boxes, right = {}, {}
    for p in rows:
        left = ([("shot", p["shot"], shot_h(p["shot"]))] if p["shot"] else [])
        left += [("way", w, way_h(w)) for w in p["ways"][:WAYS_SHOWN]]
        if len(p["ways"]) > WAYS_SHOWN:
            left.append(("more", len(p["ways"]) - WAYS_SHOWN, H_MORE))
        own = [r for r in p["right"] if r["key"] not in right]
        ph = part_h(p)
        band = max(ph, stack([h for *_, h in left]), stack([rel_h(r) for r in own]))
        boxes[p["slug"]] = box = dict(kind="part", part=p, x=MID[0], y=y + (band - ph) / 2, w=MID[1], h=ph)
        nodes.append(box)
        ly = y + (band - stack([h for *_, h in left])) / 2
        for kind, item, h in left:
            nodes.append(dict(kind=kind, item=item, part=p, x=LEFT[0], y=ly, w=LEFT[1], h=h))
            ly += h + GAP
        for r in p["right"]:
            node = right.setdefault(r["key"], dict(kind="rel", item=r, owners=[], words=[], x=RIGHT[0], w=RIGHT[1],
                                                   h=rel_h(r), id=f"r{li}-{len(right)}"))
            node["owners"].append(p)
            node["words"] += [w for w in r["words"] if w not in node["words"]]
        y += band + GAP * 1.6
    floor = top + LANE_HEAD
    mid = lambda n: sum(boxes[p["slug"]]["y"] + boxes[p["slug"]]["h"] / 2 for p in n["owners"]) / len(n["owners"])  # noqa: E731
    for node in sorted(right.values(), key=mid):
        node["words"] = thing_words(node["words"])
        node["h"] = rel_h(node["item"], node["words"], len(node["owners"]))
        node["y"] = max(mid(node) - node["h"] / 2, floor)
        floor = node["y"] + node["h"] + GAP
        nodes.append(node)
    y = max(y, floor)
    packed = (rest + only)[:PACKED]
    hidden = (rest + only)[PACKED:]
    for g, items in enumerate(([p for p in packed if p["behaves"]], [p for p in packed if not p["behaves"]])):
        if not items:
            continue
        if g == 1:
            text = "Parts where a problem was found but no behaviour change was written down"
            h = nlines(text, PX_SMALL, MID[1]) * 17
            nodes.append(dict(kind="label", x=MID[0], y=y, w=MID[1], h=h, text=text))
            y += h + 6
        # A node for a review's behaviour changes with no part named takes a whole row (its name is the review's),
        # after the named parts.
        narrow = [p for p in items if p["named"]]
        wide = [[p] for p in items if not p["named"]]
        for row in [narrow[r:r + 2] for r in range(0, len(narrow), 2)] + wide:
            h = max(chip_h(p, MID[1] if not p["named"] else CHIP_W) for p in row)
            for i, p in enumerate(row):
                w = MID[1] if not p["named"] else CHIP_W
                nodes.append(dict(kind="chip", part=p, x=MID[0] + i * (CHIP_W + 8), y=y, w=w, h=h))
            y += h + 8
        y += 6
    if hidden:
        nodes.append(dict(kind="more-parts", x=MID[0], y=y, w=MID[1], h=H_MORE, hidden=hidden, lane=li))
        y += H_MORE + 6
    if not any(n["kind"] in ("shot", "way") for n in nodes):
        nodes.append(dict(kind="empty", x=LEFT[0], y=top + LANE_HEAD + 4, w=LEFT[1], h=0,
                          text="No screenshots or ways in recorded for these parts yet."))
    if not right:
        nodes.append(dict(kind="empty", x=RIGHT[0], y=top + LANE_HEAD + 4, w=RIGHT[1], h=0,
                          text="No settings, stored data or outside services recorded for these parts yet."))
    return nodes, max(y, top + LANE_HEAD + 60) + LANE_PAD


def layout(pm: dict) -> dict:
    """Where everything goes on the map: the lanes one under the other, and between them (and after the last one when
    a connection leaves the project's repositories) a band for how the repositories connect: a pill per connection
    with its sentence, a line from its part (or its lane) to the pill and on to the lane it names; with none, one
    plain line between two lanes. Lines from each thing beside a part to the part. Returns nodes, lines, lanes, bands
    and the height."""
    by_repo = defaultdict(list)
    for p in pm["parts"].values():
        if p["behaves"] or p["findings"]:
            by_repo[p["repo"]].append(p)
    repos = sorted((r for r in pm["repos"] if by_repo[r]), key=lambda r: (-len(by_repo[r]), -sum(len(p["behaves"]) for p in by_repo[r])))  # the fullest lane first
    short = {r: r.rsplit("/", 1)[-1] for r in repos}

    def target(to):
        return next((r for r in repos if r == to), None) or next((r for r in repos if short[r] == to.rsplit("/", 1)[-1]), None)

    per_band = defaultdict(list)  # lane index -> the connections drawn in the band after it
    for c in pm["connections"]:
        if c["source"] not in repos:
            continue
        i, to = repos.index(c["source"]), target(c["to"])
        per_band[i if to is None or repos.index(to) > i else max(repos.index(to), 0)].append(dict(c, dst=to))
    nodes, lines, lanes, bands, y = [], [], {}, [], 0
    for i, repo in enumerate(repos):
        # One state for every part of the lane: said once at its head, left off the boxes.
        changed = [p for p in by_repo[repo] if p["behaves"]]
        shared = changed[0]["state"] if changed and len({p["state"] for p in changed}) == 1 else ""
        for p in changed:
            p["sub"] = ("" if p["named"] else "part not named · ") + views.plural(len(p["behaves"]), "behaviour change") + \
                ("" if shared else " · " + p["state"])
        mine, bottom = lane(by_repo[repo], y, i)
        nodes += mine
        lanes[repo] = dict(repo=repo, y=y, h=bottom - y, state=shared[:1].upper() + shared[1:])
        y = bottom + 6
        here = per_band.get(i, [])
        for c in here:  # the pill: the repositories and the agent's sentence (wrapping), the review under them
            c["words"] = f"{short[c['source']]} → {c['to'].rsplit('/', 1)[-1]}"
            c["h"] = 12 + nlines(c["how"], PX_SMALL, CONN_W - 30 - PX_MONO * len(c["words"]) - 12) * 17 + (17 if c["review"] else 0)
        if here or i < len(repos) - 1:
            h = max(BAND, sum(c["h"] + 8 for c in here) + 8)
            bands.append(dict(y=y, h=h, after=repo, next=repos[i + 1] if i < len(repos) - 1 else None, conns=here))
            y += h + 6
    boxes = {n["part"]["slug"]: n for n in nodes if n["kind"] in ("part", "chip")}
    for n in nodes:
        if n["kind"] in ("shot", "way"):
            b = boxes[n["part"]["slug"]]
            lines.append(dict(d=curve(n["x"] + n["w"], n["y"] + n["h"] / 2, b["x"], b["y"] + b["h"] / 2),
                              parts={n["part"]["slug"]}, node="", cls=""))
        elif n["kind"] == "rel":
            for p in n["owners"]:
                b = boxes[p["slug"]]
                lines.append(dict(d=curve(b["x"] + b["w"], b["y"] + b["h"] / 2, n["x"], n["y"] + n["h"] / 2),
                                  parts={p["slug"]}, node=n["id"], cls=""))
    for band in bands:
        band["pills"], band["text"] = [], ""
        if not band["conns"]:
            band["text"] = f"How {short[band['after']]} and {short[band['next']]} connect is not recorded yet."
            continue
        py = band["y"] + 8
        for k, c in enumerate(band["conns"]):
            pill = dict(x=MID[0] + MID[1] - CONN_W, y=py, w=CONN_W, h=c["h"], c=c, words=c["words"])
            band["pills"].append(pill)
            py += c["h"] + 8
            top_ = pill["y"]
            cy, gx = top_ + pill["h"] / 2, MID[0] + MID[1] + 24 + 8 * k
            b = boxes.get(c["part"]["slug"]) if c["part"] else None
            if b is not None:  # out of the part's right edge, down the gutter beside the parts, into the pill
                sx, sy = b["x"] + b["w"], b["y"] + b["h"] / 2
                t = 8 if cy > sy else -8
                d = (f"M{sx:.0f},{sy:.0f} H{gx - 8:.0f} Q{gx:.0f},{sy:.0f} {gx:.0f},{sy + t:.0f} V{cy - t:.0f} "
                     f"Q{gx:.0f},{cy:.0f} {gx - 8:.0f},{cy:.0f} H{pill['x'] + pill['w']:.0f}")
            else:  # from the lane's lower edge
                src = lanes[c["source"]]
                d = f"M{pill['x'] + pill['w'] - 40:.0f},{src['y'] + src['h']:.0f} V{top_:.0f}"
            owners = {c["part"]["slug"]} if c["part"] else set()
            lines.append(dict(d=d, parts=owners, node="", cls=" mp3-link"))
            if c["dst"]:
                dst, tx = lanes[c["dst"]], pill["x"] + 60
                down = dst["y"] > top_
                lines.append(dict(d=f"M{tx:.0f},{top_ + pill['h'] if down else top_:.0f} V{dst['y'] if down else dst['y'] + dst['h']:.0f}",
                                  parts=owners, node="", cls=" mp3-link mp3-to"))
    height = max([l["y"] + l["h"] for l in lanes.values()] + [b["y"] + b["h"] for b in bands] + [0])
    return dict(nodes=nodes, lines=lines, lanes=list(lanes.values()), bands=bands, height=round(height) + 8,
                parts_drawn=len(boxes) + sum(len(n["hidden"]) for n in nodes if n["kind"] == "more-parts"))


# ------------------------------------------------------------------ an opened part


def screens(p: dict) -> list[list[dict]]:
    """A part's screenshots for its opened view, in the order of its behaviour changes: each mark with its behaviour's
    number, which side of the change it shows, a crop close around it at the picture's own size when one fits and its
    box on the whole picture; then the screenshots that only name the part. Rows of one or two: a before and its after
    (the same behaviour and the same screen name) side by side when both fit half the column at their own size."""
    out = []
    for i, b in enumerate(p["behaves"], 1):
        for m in b["marks"]:
            out.append(dict(m, number=i, item=b, crop=crop(m, PAGE_CROP) if m["image"] else None,
                            whole=whole(m) if m["image"] else None))
    for sc in p["screens"]:
        out.append(dict(sc, number="", item=None, crop=crop(sc, PAGE_CROP) if sc["image"] else None,
                        whole=whole(sc) if sc["image"] else None))
    order = {"before": 0, "after": 1, "": 2}
    out.sort(key=lambda m: (m["number"] == "", m["number"] or 0, m["of"], order[m["side"]]))
    for i, m in enumerate(out, 1):
        m["i"] = i
        m["opens"] = bool(m["image"] and (m["whole"] or m["item"] is None))
    rows = []
    for m in out:
        last = rows[-1] if rows else None
        if (last and len(last) == 1 and m["side"] == "after" and last[0]["side"] == "before"
                and last[0]["number"] == m["number"] and last[0]["of"] == m["of"]
                and all(not x["crop"] or x["crop"]["w"] <= PAIR_W for x in (last[0], m))):
            last.append(m)
        else:
            rows.append([m])
    return rows


def register(app, state_) -> None:
    async def map_page(request: Request, org: str, project: str) -> Response:
        ctx = await state_.member(request, org, project)
        rows = await state_.load(ctx.project["id"])
        files = await state_.files(ctx.project["id"])
        revs = views.reviews(rows)
        pm = project_map(revs, rows, files, ctx.project.get("checkouts"))
        here = ui.here(request, ("part",))
        chosen = next((p for p in pm["parts"].values() if p["slug"] == here.get("part")
                       and (p["behaves"] or p["findings"])), None)
        shot_rows = screens(chosen) if chosen else []
        return render(state_, "map.html", ctx, v=views, here=here, period=ui.period(here.get("range")), revs=revs,
                      pm=pm, drawn=layout(pm), chosen=chosen, shot_rows=shot_rows,
                      shots=[m for r in shot_rows for m in r], first_reviews=FIRST_REVIEWS, map_w=MAP_W,
                      cols=dict(left=LEFT, mid=MID, right=RIGHT), review_name=review_name,
                      thing_words=thing_words)

    async def part_moved(request: Request, org: str, project: str, part: str) -> Response:
        """A part's old page: the part opens beside the map now."""
        ctx = await state_.member(request, org, project)
        return redirect(f"/o/{ctx.org['slug']}/p/{ctx.project['slug']}/map?part={slug(part)}")

    app.router.add_get("/o/{org}/p/{project}/map", map_page)
    app.router.add_get("/o/{org}/p/{project}/map/{part}", part_moved)
