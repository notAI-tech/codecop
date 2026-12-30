"""Render the review locally. Only a replayed preview can write to GitHub."""
import base64
from collections import Counter
import fcntl
import html
import json
import os
import re
import subprocess
from hashlib import sha256
from urllib.parse import quote
from uuid import uuid4

from . import drawn, home, scope
from .contracts import Preview, Receipt, Target, Report, make_item
from .notes import AGENTS, assessed, explained, finding_gap, gaps, owed, places, points, reports, required, skipped_looks, still_open, unchecked
from .review import clip
from .value import LOOKS, blocking, figures, folded, ways


def filename(blob):
    if blob.tracked:
        return blob.tracked + " (tracked)"
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", blob.name):
        return blob.name
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
           "text/plain": "txt", "application/json": "json"}.get(blob.mime, "bin")
    return f"{blob.sha256[:16]}.{ext}"


def proof_bytes(rt, blob):
    try:
        path = rt.blobs / blob.sha256
        if (re.fullmatch("[a-f0-9]{64}", blob.sha256) and not path.is_symlink() and path.is_file()
                and 0 < blob.bytes <= scope.LIMIT and path.stat().st_size == blob.bytes
                and sha256(data := path.read_bytes()).hexdigest() == blob.sha256):
            return data
    except OSError:
        pass
    raise ValueError(f"Missing or changed proof {filename(blob)}. Submit proof again.")


def console_page(destination):
    """The project's page on the console, from the address sync sends to; "" when local only."""
    match = re.fullmatch(r"(https?://[^/]+(?:/[^?#\s]*)?)/api/v1/orgs/([\w.-]+)/projects/([\w.-]+)/memory", destination)
    return f"{match[1]}/o/{match[2]}/p/{match[3].lower()}" if match else ""


SHOTS = "{codecop-shots-commit}"  # in a preview's picture addresses; publish puts the commit that holds the pictures there
PICTURES = ("<!-- codecop:pictures -->", "<!-- /codecop:pictures -->")  # around pictures: left out when they cannot be stored
KINDS = {"security": "Security", "data_loss": "Lost data", "wrong_result": "Wrong result", "slow_or_down": "Slow or down",
         "cost": "Cost", "user_confusion": "Confusing for users", "upkeep": "Harder to maintain"}


def _md(text):
    """The agent's words on one line, safe in a sentence, a box, a list or a table."""
    return html.escape(" ".join(str(text or "").split()), quote=False).replace("|", "&#124;")


def _kind(f):
    return KINDS.get(f.impact) or f.impact.replace("_", " ").capitalize() or "Problem"


def _link(repo, head, where):
    """The first path:line in `where` as a link to that line at the reviewed commit; plain without a GitHub origin."""
    if not (m := re.search(r"([^\s:,()`]+):(\d+)", where or "")):
        return f"`{_md(where)}`" * bool(where)
    label = f"`{m[1].rsplit('/', 1)[-1]}:{m[2]}`"
    return f"[{label}](https://github.com/{repo}/blob/{head}/{quote(m[1])}#L{m[2]})" if repo else label


def _screenshots(rows):
    """The round's screenshots, each with its file and the name it gets on the side reference."""
    report = next((i.data for i in rows if i.kind == "report" and i.data.field == "screens"), None)
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
    return [(s, b, f"{b.sha256[:16]}.{ext.get(b.mime, 'png')}") for s, b in zip(json.loads(report.text), report.blobs)] if report else []


def _screens(rt, rows, *, shared=False):
    """Select the main journey for GitHub. Keep every screenshot in the review record."""
    try:
        repo = _repo(rt)
    except ValueError:
        return "", {}

    def drawable(mark):  # a mark that shows a problem already in the code is never drawn
        try:
            return not mark.get("finding") or rt.store.item(mark["finding"]).data.state != "pre_existing"
        except (TypeError, AttributeError):
            return False

    def alt(text):
        return html.escape(" ".join(str(text or "").split())).replace("|", "&#124;")

    demo = next((i.data for i in rows if i.kind == "report" and i.data.field == "demo"), None)
    groups = {}
    for n, (screen, blob, name) in enumerate([] if shared else _screenshots(rows)):
        if screen.get("changed"):
            continue
        try:
            data = proof_bytes(rt, blob)
        except ValueError:
            continue
        side = screen.get("side", "")
        slot = groups.setdefault(screen.get("of") if side and screen.get("of") else n, {})
        (slot if side not in slot else groups.setdefault(n, {}))[side] = (screen, blob, name, data)
    files, shown, plain_ones = {}, [], []

    def src(name, data):
        files[name] = data
        return f"https://github.com/{repo}/blob/{SHOTS}/{name}?raw=true"

    def plain(entry):
        screen, blob, name, data = entry
        return f'<img src="{src(name, data)}" width="{min(420, blob.width or 420)}" alt="{alt(screen.get("shows"))}"><br>{_md(screen.get("shows"))}'

    def illustrated(svg, width, caption):
        data = svg.encode()
        url = src(sha256(data).hexdigest()[:16] + ".svg", data)
        return f'<img src="{url}" width="{width}" alt="{alt(caption)}">'

    if demo and demo.blobs:
        blob = demo.blobs[0]
        try:
            data = proof_bytes(rt, blob)
        except ValueError:
            pass
        else:
            caption = json.loads(demo.text)
            url = src(blob.sha256[:16] + ".gif", data)
            shown.append(f'<img src="{url}" width="{min(800, blob.width or 800)}" alt="{alt(caption)}"><br>{_md(caption)}')

    # Prefer the first example of each rule, in the same order as the PR's before/now text.
    priority = [i.id for i in rows if i.kind == "change"]
    examples, marked, plain_groups = {}, [], []
    for key, group in groups.items():
        b, a = group.get("before"), group.get("after")
        if b and a and b[1].sha256 == a[1].sha256:
            continue
        marks = [m for s, _, _, _ in group.values() for m in s.get("marks", []) if drawable(m)]
        ids = {m.get("change") for m in marks}.intersection(priority)
        for rule in ids:
            examples.setdefault(rule, (key, group, ids))
        if not ids:
            (marked if marks else plain_groups).append((key, group, ids))

    covered, seen = set(), set()
    selected = [examples[k] for k in priority if k in examples]
    for key, g, ids in selected + marked + plain_groups:
        if len(shown) + len(plain_ones) >= 3:
            break
        b, a = g.get("before"), g.get("after")
        images = tuple((entry[1].sha256, json.dumps(entry[0].get("marks", []), sort_keys=True)) for entry in g.values())
        if (ids and ids <= covered) or images in seen:
            continue
        covered.update(ids)
        seen.add(images)
        head = f"**{_md(key)}**\n\n" if isinstance(key, str) else ""
        order = [k for k in ("before", "after", "") if k in g]
        marks = {k: [(m["box"], m.get("says") or g[k][0]["shows"])
                     for m in g[k][0].get("marks", []) if drawable(m)] for k in order}
        # A comparison has room for one caption on each side. Stack richer screens instead.
        if b and a and all(len(marks[k]) <= 1 and g[k][1].mime == "image/png" for k in order):
            sides = [(data, blob.width, blob.height, marks[side], screen["shows"])
                     for side, (screen, blob, _, data) in zip(order, (b, a))]
            if all(s[1] and s[2] for s in sides) and (svg := drawn.pair(*sides)):
                said = [s[3][0][1] if s[3] else s[4] for s in sides]
                shown.append(head + illustrated(svg[0], drawn.WIDTH, f"{key}, before: {said[0]}; after: {said[1]}"))
                continue
        if any(marks.values()):
            panels = []
            for k in order:
                screen, blob, _, data = g[k]
                label = f"**{k.capitalize()}**\n\n" if k and (b and a or k == "before") else ""
                if not marks[k] or not blob.width or not blob.height or blob.mime not in ("image/png", "image/jpeg", "image/webp"):
                    panels.append(label + plain(g[k]))
                    continue
                boxes, captions = zip(*marks[k])
                svg, width = drawn.single(data, blob.mime, blob.width, blob.height, boxes)
                legend = "<br>".join((f"**{i}.** " if len(boxes) > 1 else "") + _md(text)
                                     for i, text in enumerate(captions, 1))
                panels.append(label + illustrated(svg, width, screen["shows"]) + "<br>" + legend)
            shown.append(head + "\n\n".join(panels))
        elif "" in g:
            plain_ones.append(plain(g[""]))
        else:
            plain_ones.append(head + "| " + " | ".join(x.capitalize() for x in order) + " |\n|" + "---|" * len(order)
                              + "\n| " + " | ".join(plain(g[x]) for x in order) + " |")
    if not shown and not plain_ones:
        return "", {}
    return f"{PICTURES[0]}\n\n" + "\n\n".join(shown + plain_ones) + f"\n\n{PICTURES[1]}", files


def _with_pictures(body, commit):
    """The preview text as published: the pictures' commit in their addresses, or the pictures left out."""
    if commit:
        return body.replace(SHOTS, commit)
    return re.sub(rf"\n*{re.escape(PICTURES[0])}.*?{re.escape(PICTURES[1])}", "", body, flags=re.S)


def _bound(text, limit):
    return text if len(text) <= limit else text[:limit] + "\n[cut]"


def _opening(review):
    """Without a pitch, use only the first paragraph before any review sections."""
    opening = re.split(r"(?m)^## ", review, maxsplit=1)[0].strip()
    return _bound("\n\n".join(opening.split("\n\n")[:2 if opening.startswith("# ") else 1]), 800)


def _render(rt, run, rows, share=None):
    """The pull request text, the ids it publishes, the files and the section texts shared beyond the text. `share`:
    whether the records and texts go beyond the text: to the console when connected and sharing testing (the default),
    and always to this machine's own pages (`codecop view`, share=True). Keep detailed explanations in the record.
    A connected text links there instead of copying extra rules, pictures or supporting material to GitHub."""
    info = rt.store.handout(run.id)
    dismissed = {}
    data = assessed(rows, info, dismissed=dismissed)
    blocks, shared = [], []
    s, choices = run.scope, rt.store.sharing()
    connected = s.destination != "local"
    page = console_page(s.destination) if connected and choices.testing else ""
    share = connected and choices.testing if share is None else share

    def section(field, text, summary=""):  # a text kept for the console and `codecop view`, not printed
        if share:
            plain = f"{summary}\n{text}" if summary else text
            shared.append(make_item(run, rt.store.operation("review").id, (), rt.by, rows[-1].at if rows else "",
                                    Report(field, json.dumps(plain))))

    def fold(title, text, *, always=False):
        if always or not page:
            blocks.append(f"<details><summary>{title}</summary>\n\n{text}\n</details>")

    missing = gaps(info, rows)
    chose = skipped_looks(data, info.get("files", {}))
    asked, lines = places(info, data)
    # The record keeps answered points from every round, earlier ones cut short.
    history = rt.store.items(run.id)
    done = []
    later = {}  # a look's answers from the newest later round that carried it: they answer that look's points
    for review in reversed({i.run_id: i for i in history if i.kind == "review"}.values()):  # each round's latest, newest first
        said = data if review.run_id == run.id else assessed(rt.store.current_items(review.run_id), rt.store.handout(review.run_id))
        how = dict(review.data.agents)
        for name, way in how.items():
            if way == "carried":
                later.setdefault(name, said.get("answers", {}))
        looks, led = {n for n, way in how.items() if way == "ran"}, {k: n for k, _, n in review.data.points if n}
        a, b = (250, 350) if review.run_id == run.id else (110, 160)  # the point, then the answer, each cut on its own
        for k, (name, text) in points(said).items():
            answer = later.get(name, {}).get(k) or said.get("answers", {}).get(k)
            if LOOKS.get(k[:1]) in looks and answer:
                cut = len(text) if k[:1] == "A" and k in led else a  # the console keeps a named security point whole
                done.append((k not in led, f"- R{review.data.round} {k} ({name}): " + text[:cut] + "…" * (len(text) > cut)
                             + f"  \n  {answer[:b]}{'…' * (len(answer) > b)}"))
        for name in looks:
            later.pop(name, None)
    done = sorted(done, key=lambda x: x[0])  # the points a finding names first, then newest first
    review = _bound(data["review"], 35000 if lines or missing or done else 45000) if data.get("review") else ""
    if review:
        section("review", review)
    if missing:
        section("not_checked", _bound("Not checked\n" + "\n".join("- " + _bound(line, 400) for line in missing), 8000))
    if done:
        p = figures(rows, history)["points"]
        kept = [e for i, (_, e) in enumerate(done) if sum(len(x) for _, x in done[:i + 1]) <= 8000]
        section("points", "\n".join(kept + [f"[{len(done) - len(kept)} more not shown]"] * (len(kept) < len(done))),
                f"Fresh agents' points ({p['raised']} over {p['rounds']} round{'s' * (p['rounds'] != 1)}, {p['answered']} answered,"
                " in the author's words)")
    if lines:
        # An answer filed under an id often starts with its own path:line.
        entries = [_bound(f"- {k}: " + re.sub(rf"^{re.escape(k)}(?::\s*|\s+)", "", v), 500) for k, v in list(lines.items())[:20]]
        section("stored_data", "\n".join(entries + ["[cut]"] * (len(lines) > len(entries))),
                f"Places in the changed code ({len(lines)} answer{'s' * (len(lines) != 1)}, in the author's words)")
    for field, title in (("screen_look", "Screens, as a user sees them"), ("missing", "Missing anywhere else"),
                         ("breaks", "What would make this break"), ("security", "Security look"), ("second_look", "Second look")):
        if answer := data.get(field):
            section(field, _bound(answer, 10000), f"{title} (as reported by a fresh agent, {len(answer.splitlines())} lines)")

    def many(n, word):
        return f"{n} {word}{'s' * (n != 1)}"
    try:
        repo = _repo(rt)
    except ValueError:
        repo = ""
    # What changes for the people who use the product, in the author's one sentence; else the review's opening.
    pitch = data.get("pitch")
    blocks.append(f"**{_md(pitch)}**" if isinstance(pitch, str) and pitch.strip() else _opening(review))
    found = [i.data for i in rows if i.kind == "finding"]
    mine = [f for f in found if f.state in ("open", "fixed") and not f.existing]
    serious = [f for f in mine if f.state == "fixed" and blocking(f.impact, f.blocker)]
    others = [f for f in mine if f.state == "fixed" and not blocking(f.impact, f.blocker)]
    # Older records can contain two copies of a deferral after reviewer ids were renumbered.
    opened, seen = [], set()
    reviewers = tuple(letter for letter, _, _ in AGENTS.values())
    for f in sorted((f for f in mine if f.state == "open"), key=lambda f: not blocking(f.impact, f.blocker)):
        prior = tuple(k for k in f.sources if re.fullmatch(r"F\d+", k))
        key = (tuple(sorted(k for k in f.sources if not k.startswith(reviewers))), f.title, f.where, f.impact, f.blocker, f.reason)
        if prior and key in seen:
            continue
        seen.add(key)
        opened.append(f)
    named = serious[:3] if len(serious) > 4 else serious
    short = [d for d in data.get("decisions") or [] if d["state"] in ("partly", "not_followed")]
    answers = data.get("answers", {})
    unanswered = [k for k in points(data) if k not in answers]
    entries = ways(data.get("security"))
    gates = sum(k not in answers and k not in folded(info.get("places", []), entries) for k in entries)
    at = [_link(repo, s.head, info["ids"][k][2]) for k in asked if info["ids"][k][2]]
    again = [_md(info["ids"][k][0]) for k in asked if k[0] == "F" and not info["ids"][k][2]]
    other = len(asked) - len(at) - len(again)
    left = [many(len(unanswered), "reviewer point") + " not answered"] * bool(unanswered) + [many(len(at), "place") + " on the changed lines not answered ("
                                                                       + ", ".join(at[:5]) + f", +{len(at) - 5} more" * (len(at) > 5) + ")"] * bool(at)
    left += ["Earlier problems not checked again: " + "; ".join(again)] * bool(again) + [many(other, "question") + " not answered"] * bool(other)
    # Keep individual evidence requests in the record. One gap often accounts for several rules.
    extra = still_open(info, rows, include_findings=False, summary=True)[len(asked) + len(unanswered) + gates:]
    extra.extend(issue for f in found if f not in opened and f not in named and (issue := finding_gap(f)))
    left += [many(gates, "way in") + " not answered"] * bool(gates)
    left += [_md(x) for x in extra]

    def fix(f):
        unproven = not any(b.bytes and not b.tracked for b in f.blobs)
        return f"- **{_kind(f)}:** {_md(f.title)}" + " (no proof file)" * unproven

    # Lead with the actual behaviour. The first two in the supplied order stay visible even for large changes.
    changes = [i.data for i in rows if i.kind == "change"]
    if changes:
        blocks.append("\n\n".join(f"Before: {_md(c.before)}  \nNow: {_md(c.after)}" for c in changes[:2]))
    # Keep open problems and unmet requests visible even when the review page holds the details.
    deferred, minor = [], []
    for f in opened:
        urgent = blocking(f.impact, f.blocker)
        label = "Blocker" if urgent else "Deferred"
        line = f"**{label} ({_kind(f).lower()}):** {_md(f.title)}" + f" · {_link(repo, s.head, f.where)}" * bool(f.where)
        if explained(f.reason):
            line += f" — {_md(f.reason)}"
        elif not urgent:
            line += " (reason missing)"
        if urgent:
            blocks.append("> [!CAUTION]\n> " + line)
        else:
            (minor if f.impact in ("upkeep", "user_confusion") else deferred).append("- " + line)
    limit = max(0, 3 - len(deferred))
    deferred.extend(minor[:limit])
    omitted = len(minor[limit:])
    if len(deferred) <= 2:
        blocks.extend(deferred)
    else:
        count = sum(not blocking(f.impact, f.blocker) and not explained(f.reason) for f in opened)
        if count:
            left.append(f"{count} deferred without a reason")
        if page:
            blocks.append(f"{len(deferred) + omitted} deferred issues in the full review.")
    for d in short:
        line = (f"**Unmet requirement:** {_md(d['decision'])}"
                + f" — {_md(d['missing'])}" * bool(d.get("missing")) + f" · {_link(repo, s.head, d['where'])}" * bool(d.get("where")))
        blocks.append("> [!WARNING]\n> " + line)
    incomplete = required(info, rows)
    if left:
        heading = "Review incomplete" if incomplete else "Still open"
        blocks.append(f"**{heading}:** " + " ".join(x + "." * (not x.endswith(".")) for x in left))
    assumptions = [_md(x["assumption"]) + f" · {_link(repo, s.head, x.get('where'))}" * bool(x.get("where"))
                   for x in data.get("assumptions", [])]
    if assumptions:  # also in the short text: it asks the reviewer for something
        blocks.append(f"**Assumption to confirm:** {assumptions[0]}")
    if named:
        label = "Reported fixed" if any(map(finding_gap, named)) else "Fixed"
        blocks.append(f"**{label}**\n\n" + "\n".join(map(fix, named)))
    runs = [x for x in data.get("steps") or [] if x.get("kind") == "tests"] or info.get("carried_tests", [])
    if runs:
        def counts(x):
            return ", ".join(filter(None, (isinstance(x.get("passed"), int) and f"{x['passed']} passed",
                                           x.get("failed") and f"{x['failed']} failed"))) or "run"

        last = next((x for x in reversed(runs) if x.get("outcome") == "done"), None)
        status = "did not finish"
        if last:
            status = counts(last)
            # Several suites are several runs: a failure in one is not hidden by another that passed after it.
            latest = {x.get("what"): x for x in runs if x.get("outcome") == "done"}
            status += "".join(f"; another run: {counts(x)}" for x in latest.values() if x is not last and x.get("failed"))
            if last is not runs[-1]:
                status += ", a later run did not finish"
        blocks.append("**Tests:** " + status)
    if untested := unchecked(data):
        from .pages.views import REASONS, words
        blocks.append(f"### Not tested yet · {len(untested)}\n\n" + "\n".join(
            f"- {_md(e['what'][:300] + '…' * (len(e['what']) > 300))}" + f" <sub>({_md(words(e['why'], REASONS).lower())})</sub>" * bool(e["why"]) for e in untested))
    if look := [x for x in data.get("look_here") or [] if isinstance(x, dict) and x.get("where")]:
        blocks.append(f"**Start here:** {_link(repo, s.head, look[0]['where'])} {_md(look[0].get('why'))}")
    if page:
        summary = []
        if screens := data.get("screens"):
            summary.append(many(len(screens), "screenshot"))
        blocks.append(" · ".join(summary + [f"[Full review]({page}/r/{run.lineage[:16]})"]))
    if data.get("demo") or (not page and data.get("screens")):
        pictures, _ = _screens(rt, rows, shared=bool(page))
        if pictures:
            blocks.append(pictures)
        if not page and (earlier := [x for x in data.get("screens", []) if x.get("round")]):
            rounds, k = sorted({x["round"] for x in earlier}), sum("changed" in x for x in earlier)
            line = (f"{many(len(earlier), 'screenshot')} taken in round{'s' * (len(rounds) > 1)} " + ", ".join(map(str, rounds))
                    + f", the code {'they show' if k == len(earlier) else f'shown in {k} of them' if k > 1 else 'one shows'} changed since" * bool(k))
            blocks.append(f"<sub>{line}</sub>")
    # Preserve material caveats without the reviewer roster or process metrics.
    reviews = {i.run_id: i.data for i in history if i.kind == "review"}  # each round's latest
    edited, early = [], []
    for key, review in reviews.items():
        handout = rt.store.handout(key) or {}
        if not handout.get("same"):
            edited.append(review.round)
            early.extend(handout.get("files", {}).get("unnoted", ()))
    ran = [r.round for r in reviews.values() if any(how == "ran" for _, how in r.agents)]
    unread = max(edited) if ran and edited and max(edited) > max(ran) else 0
    commit = f" at `{s.head[:7]}`" * (not s.dirty)
    foot = "" if s.dirty or unread else f"Commit `{s.head[:7]}`."
    clauses = []
    client = _md(info.get("client")) or "the agent"
    if "codecop" in client.lower() and not shows_name(rt.store):
        client = "the agent"
    if info.get("declined"):
        clauses.append(f"security look not handed to {client}")
    elif chose.get("security look", "").lower().startswith("declined"):
        clauses.append(f"security look declined by {client}")
    if any(x.get("kind") in ("mutation", "base_tests") and x.get("outcome") == "done" and x.get("failed") for x in data.get("steps") or []):
        clauses.append("the new tests fail without the change")
    # The security look's points (by its own markers) that the author answered but no finding names.
    sources = {k for f in found for k in f.sources}
    loose = Counter(m[1].lower() for k, (_, text) in points(data).items() if k[0] == "A" and k in answers and k not in sources
                    and (m := re.match(r"[*_\s]*(introduced|unconfirmed|existing)\b", text, re.I)))
    if loose:
        clauses.append(f"the security reviewer's {many(sum(loose.values()), 'other point')} ("
                       + ", ".join(f"{loose[k]} {k}" for k in ("introduced", "unconfirmed", "existing") if loose[k]) + ") were answered without a problem recorded")
    if early:  # nothing can be said about points the record never held
        clauses.append(f"the points of {many(len(early), 'reviewer')} that answered before the first note are not in the record")
    foot += f" {clauses[0][0].upper()}{clauses[0][1:]}" + "".join(f"; {c}" for c in clauses[1:]) + "." if clauses else ""
    foot += f" No fresh reviewer ran in round {unread}, the last round with edits{f' ({commit.strip()})' * bool(commit)}." * bool(unread)
    if not page:
        foot += " Record on the author's machine."
        if shows_name(rt.store):
            foot += " `codecop view`"
    if settings := info.get("setting_changes"):  # a reviewer must know a setting to set: said in the same small line
        foot += " Settings: " + ", ".join(f"`{x['name']}` {x['kind']}" for x in settings[:6]) + (
            f" and {len(settings) - 6} more" if len(settings) > 6 else "") + "."
    if foot:
        blocks.append(f"<sub>{foot.strip()}</sub>")
    if deployment := [(k, v[0]) for k, v in info["ids"].items() if not v[1]]:
        fold("<b>Deployment</b>", "\n".join(f"- {_md(question)} **{_md(answers.get(key, 'Unanswered.')[:500])}**"
                                             for key, question in deployment))
    # Folds, each with its count.
    if len(deferred) > 2:
        rest = f"\n\n{omitted} more in the review record." if omitted else ""
        fold(f"Deferred issues · {len(deferred) + omitted}", "\n".join(deferred) + rest)
    if rest := serious[len(named):] + others:
        fold(f"Other fixes · {len(rest)}", "\n".join(map(fix, rest)))
    if len(changes) > 2:
        table = ["| Area | Before | Now |", "| --- | --- | --- |"]
        table.extend(f"| {_md(c.component)} | {_md(c.before)} | {_md(c.after)} |" for c in changes[2:])
        fold(f"More changes · {len(changes) - 2}", "\n".join(table))
    if old := [f for f in found if f.state == "pre_existing" or f.existing and f.state == "fixed"]:
        sec = sum(f.impact == "security" for f in old)
        fold(f"<b>Already in the code</b>, found on the way, not from this change · {len(old)}" + f" ({sec} security)" * bool(sec), "\n".join(
            f"- **{_kind(f)}:** {_md(f.title)}" + f" {_link(repo, s.head, f.where)}" * bool(f.where) + " (fixed here all the same)" * (f.state == "fixed")
            for f in old))
    # Only the short public reason belongs here. Reports, technical details and security checks stay in the record.
    public = [f for f in dismissed.values() if f.impact != "security" and not any(k.startswith("A") for k in f.sources)]
    if public:
        table = ["| Concern | Agent's conclusion |", "| --- | --- |"]
        def cell(text, blobs, limit, fallback):
            if not text or "proofs/" in text or any(b.name and b.name in text for b in blobs):
                return fallback
            return _md(clip(text, limit))

        for f in public:
            title = cell(f.title, f.blobs, 120, "See the concern in the review record.")
            reason = cell(f.reason if explained(f.reason) else None, f.blobs, 180, "Agent reported no problem in the saved check.")
            table.append(f"| {title} | {reason} |")
        if page:
            table.extend(["", f"[Review findings and evidence]({page}/r/{run.lineage[:16]}#findings)"])
        fold(f"Reviewer concerns dismissed · {len(public)}", "\n".join(table), always=True)
    if more_assumptions := assumptions[1:]:
        fold(f"<b>More assumptions to confirm</b> · {len(more_assumptions)}", "\n".join(f"- {x}" for x in more_assumptions))
    visible = {i.id for i in rt.store.visible(s)}
    memory = [i for i in rt.store.items(run.id) if i.id in visible]
    have = {i.id for i in memory}  # the lineage's earlier runs are already there
    memory += [i for i in rt.store.visible(s, kind="learning") if i.data.outside_review and i.lifecycle == "draft" and i.id not in have]
    # Demos are an explicit GitHub attachment only. The console's evidence formats stay unchanged.
    files = {b.sha256: b for i in rows if not (i.kind == "report" and i.data.field == "demo")
             for b in getattr(i.data, "blobs", ())}
    uploads = tuple(b for b in files.values() if not b.tracked and b.bytes) if share else ()
    if share:
        # The author's reasons for the looks not started go along: the review page names each with its reason.
        shared.extend(i for i in rows if i.kind == "report" and i.data.field in ("screens", "answers", "skipped"))
    selected = memory if not connected or choices.learnings else []
    if not connected or share:
        selected += [i for i in rows if i.kind in ("change", "finding", "review", "connection")]
    ids = tuple(i.id for i in selected + shared)
    return "\n\n".join(b for b in blocks if b), ids, uploads, tuple(shared)



def round_records(rt, run, share=None):
    """What a round shares beyond its pull request text, learnings left out: its records, its section texts and
    screenshots, and its files. The console receives these (round_preview, then sync) and `codecop view` reads them
    (share=True): one definition for both."""
    rows = rt.store.current_items(run.id)
    _, ids, uploads, shared = _render(rt, run, rows, share)
    items = {i.id: i for i in (*rows, *shared)}
    return [items[k] for k in ids if k in items and items[k].kind not in ("learning", "fact")], uploads, shared


def round_preview(rt, run):
    """What a connected round sends before any pull request: a publication's records and files, no learnings."""
    found, uploads, shared = round_records(rt, run)
    s = run.scope
    saved = Preview(uuid4().hex, Target(rt.store.project, "", s.branch, "", True), run.id, s.base_sha, s.head,
                    tuple(i.id for i in found), "", uploads, shared=shared)
    rt.store.save_preview(saved)
    return saved


def shows_name(store):
    """CodeCop's name may stand in the pull request text; the developer switches it off (codecop checks --off name_in_pr).
    The two hidden marks around the section stay."""
    return "name_in_pr" not in store.checks().off


def disclosure(store, saved):
    return _disclosure(store, saved) + (
        " The developer wants no CodeCop name in this text: keep it out of your own entries too." * (not shows_name(store)))


def _disclosure(store, saved):
    items = {i.id: i for i in (*store.items(saved.run_id), *saved.shared)}
    selected = [items.get(key) or store.item(key) for key in dict.fromkeys(saved.item_ids)]
    if store.destination == "local":
        n = sum(i.kind == "learning" and not i.data.outside_review for i in selected)
        return "Local only. Nothing sent to a team console" + (
            ". The review mentions CodeCop (`codecop checks --off name_in_pr` leaves the name out)" * shows_name(store)) + "." + (
            f" This change's {n} lesson{'s' * (n != 1)} {'are' if n != 1 else 'is'} kept in the local record." * bool(n)) + _stored(saved)
    counts = Counter(i.kind for i in selected if i.kind != "report")
    counts["screenshot"] = len(reports(saved.shared).get("screens", []))
    counts["mark"] = sum(len(s["marks"]) for s in reports(saved.shared).get("screens", []))
    extra = ", ".join(f"{n} {k.replace('review', 'review round')}{'s' if n != 1 else ''}" for k, n in counts.items() if n)
    return "Also sent to the team console: " + (extra or "no additional records") + "." + _stored(saved)


def _stored(saved):
    n = len(set(re.findall(rf"/blob/{re.escape(SHOTS)}/([\w.]+)", saved.body)))
    return (f" On publish, {n} picture{'s' * (n != 1)} (screenshots, annotated views or a demo)"
            f" {'are' if n != 1 else 'is'} stored in {saved.target.repo} under refs/codecop/shots/{saved.target.branch} (a side"
            " reference, not a branch) and shown in the text; whoever can see the repository can see them.") * bool(n)


def _repo(rt):
    repo = rt.store.project
    if not re.fullmatch(r"github\.com/[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", repo) or repo.split("/")[-1] in (".", ".."):
        raise ValueError("Use a checkout with a GitHub origin.")
    return repo.removeprefix("github.com/")


def _number(number):
    if type(number) is not int or number < 1:
        raise ValueError("Supply a positive pull request number.")
    return number


def _build(rt, run_id, target, key):
    store = rt.store
    run = store.run(run_id)
    if store.handout(run_id) is None:
        raise ValueError("Call full review on the current change first.")
    s = run.scope
    if target.number is not None:
        _number(target.number)
    if not target.title.strip() or not target.title.isprintable() or re.search(r"@[\w-]", target.title):
        raise ValueError("Supply a one-line title without mentions.")
    try:
        scope._git(rt.root, "check-ref-format", "refs/heads/" + target.base)
    except subprocess.CalledProcessError as exc:
        raise ValueError("Supply the GitHub base branch name.") from exc
    if target.base == target.branch:
        raise ValueError(f"You are on {target.branch}, which is also the base. Make a branch for this change "
                         "(git switch -c NAME), then call review and preview_pr again.")
    if not target.base or target.base.startswith("-"):
        raise ValueError("Choose a different base branch.")
    if (home.repository(rt.root) != store.project or target.branch != s.branch
            or home.destination(store.project) != store.destination):
        raise ValueError("Review the current branch and destination again.")
    rows = store.current_items(run_id)
    if missing := owed(store, store.handout(run_id), rows):  # only the fields the agent can always supply in one note hold the text back
        raise ValueError("Before the pull request text, send these entries in note. " + missing + "\nThen preview again.")
    body, ids, uploads, shared = _render(rt, run, rows)
    if rows != store.current_items(run_id):
        raise ValueError("Review changed. Preview again.")
    start, end = "<!-- codecop:start -->", "<!-- codecop:end -->"
    section = f"{start}\n{body}\n{end}"
    original = None
    notice = None if store.project.startswith("github.com/") else "No GitHub origin. Local preview only."
    if target.number:
        try:
            remote = _pull(rt, target.number)
        except ValueError:
            return Preview(key, target, run_id, s.base_sha, s.head, ids, section, uploads, None,
                           "Could not look up the existing pull request. Local section only.", shared)
        original = remote.get("body") or ""
        before, sep, rest = original.partition(start)
        old, close, after = rest.partition(end)
        if bool(sep) != bool(close) or start in rest or end in before + after:
            raise ValueError("Repair ambiguous CodeCop section markers before preview.")
        last = next(reversed(list(_published(rt, target.number))), None)
        if (sep or last) and (not last or not sep or _with_pictures(start + old + end, None) not in _with_pictures(last.body, None)):
            notice = "The CodeCop section was edited or is unrecognized. Publishing will overwrite that section. Preserve human edits unless asked to replace them."
        section = before + ("" if sep or not before else "\n\n") + section + after
    return Preview(key, target, run_id, s.base_sha, s.head, ids, section, uploads, original, notice, shared)


def preview(rt, run_id: str, target: Target) -> Preview:
    result = _build(rt, run_id, target, uuid4().hex)
    rt.store.save_preview(result)
    return result


def _api(rt, path, *, method="GET", payload=None, pages=False, timeout=60):
    cmd = ["gh", "api", "--hostname", "github.com", "--method", method,
           f"repos/{_repo(rt)}/{path}"]
    if pages:
        cmd.extend(["--paginate", "--slurp"])
    if payload is not None:
        cmd.extend(["--input", "-"])
    try:
        result = subprocess.run(cmd, input=json.dumps(payload) if payload else "", text=True,
                                capture_output=True, check=True, timeout=timeout, cwd=rt.root,
                                env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("GitHub request failed. Check the pull request on GitHub before retrying.") from exc


def _store_pictures(rt, files, branch):
    """Pictures (file name: bytes, a screenshot or anything else) as one commit without a parent on
    refs/codecop/shots/BRANCH of this repository, moved on each update, never cleaned up: the commit id, or None when
    any step fails and the text goes without them."""
    if not files:
        return None
    try:
        tree = [{"path": name, "mode": "100644", "type": "blob", "sha": _api(rt, "git/blobs", method="POST", payload={
            "content": base64.b64encode(data).decode(), "encoding": "base64"})["sha"]} for name, data in files.items()]
        tree = _api(rt, "git/trees", method="POST", payload={"tree": tree})["sha"]
        commit = _api(rt, "git/commits", method="POST", payload={
            "message": "CodeCop: pictures for the pull request text", "tree": tree, "parents": []})["sha"]
        ref = "refs/codecop/shots/" + branch
        try:
            _api(rt, "git/" + quote(ref, safe="/"), method="PATCH", payload={"sha": commit, "force": True})
        except ValueError:
            _api(rt, "git/refs", method="POST", payload={"ref": ref, "sha": commit})
        return commit if re.fullmatch(r"[0-9a-f]{40,64}", commit) else None
    except (ValueError, KeyError, TypeError):
        return None


def _published(rt, number):
    for key, recorded_digest in rt.store.receipts(_number(number)):
        saved = rt.store.preview(key)
        if saved.digest != recorded_digest:
            raise ValueError("Publication record changed. Inspect the local record.")
        yield saved


def _transition(rt, number, lifecycle):
    for saved in _published(rt, number):
        rt.store.transition(saved.item_ids, lifecycle)


def merged(rt, number):
    _transition(rt, number, "active")


def closed(rt, number):
    _transition(rt, number, "withdrawn")


def _keep(rt, data):
    """The pull request's base, draft, opening and state, kept for the console whenever CodeCop reads it."""
    state = "merged" if data.get("merged") or data.get("merged_at") else data.get("state", "")
    rt.store.save_pull(data["number"], base=data["base"]["ref"], draft=bool(data.get("draft")), url=data.get("html_url", ""),
                       opened=data.get("created_at") or "", state=state,
                       state_at=data.get("merged_at") or data.get("closed_at") or (rt.now() if state != "open" else data.get("created_at") or ""))


def _pull(rt, number):
    data = _api(rt, f"pulls/{_number(number)}")
    if data["number"] != number:
        raise ValueError("Unexpected pull request. Check the number.")
    _keep(rt, data)
    if data.get("merged"):
        merged(rt, number)
    elif data["state"] == "closed":
        closed(rt, number)
    return data


def refresh(rt, numbers):
    """A merge or close of these pull requests, from one list call; silent when GitHub cannot say. Never comments."""
    if not numbers:
        return
    try:
        for data in _api(rt, "pulls?state=all&sort=updated&direction=desc&per_page=100", timeout=10):
            if data["number"] in numbers:
                _keep(rt, data)
                if data.get("merged_at"):
                    merged(rt, data["number"])
                elif data["state"] == "closed":
                    closed(rt, data["number"])
    except (ValueError, KeyError, TypeError):
        pass


def read_comments(rt, number):
    """Human inline comments, review summaries and conversation, on explicit refresh."""
    _pull(rt, number)
    comments = []
    for path in (f"pulls/{number}/comments", f"pulls/{number}/reviews", f"issues/{number}/comments"):
        for page in _api(rt, path, pages=True):
            for entry in page:
                user = entry.get("user") or {}
                if user.get("type") == "User" and entry.get("body"):
                    comments.append({k: entry.get(k) for k in ("body", "path", "line", "html_url")}
                                    | {"author": user["login"]})
    return comments


def _matches(data, saved, repo):
    return all(data[side]["ref"] == branch and data[side]["sha"] == pin and
               data[side]["repo"]["full_name"].lower() == repo
               for side, branch, pin in (("head", saved.target.branch, saved.head),
                                         ("base", saved.target.base, saved.base_sha)))


def publish(rt, preview_id: str, *, allow_incomplete=False) -> Receipt:
    saved = rt.store.preview(preview_id)
    with (rt.blobs.parent / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if allow_incomplete is not True and required(rt.store.handout(saved.run_id), rt.store.current_items(saved.run_id)):
            raise ValueError("Review incomplete. Finish the checks or obtain explicit developer approval for these gaps (allow_incomplete).")
        return _publish(rt, saved)


def _publish(rt, saved):
    target = saved.target
    repo = _repo(rt)

    run = rt.store.run(saved.run_id)
    if (scope._status(rt.root) or rt.store.current(run.lineage) != run
            or target.repo.removeprefix("github.com/") != repo
            or run.scope != scope.snapshot(rt.root, saved.base_sha, "committed", destination=rt.store.destination)
            or target.number and saved.original is None):
        raise ValueError("Commit and review the current branch and preview again.")

    def replay():
        if _build(rt, saved.run_id, target, saved.id) != saved:
            raise ValueError("The review changed. Preview again.")

    replay()
    payload = {"title": target.title, "body": saved.body}
    path, method = "pulls", "POST"
    if target.number:
        payload.pop("title")
        path, method = f"pulls/{target.number}", "PATCH"
        data = _pull(rt, target.number)
        if (data["state"] != "open" or data["draft"] != target.draft or
                not _matches(data, saved, repo)):
            raise ValueError("Pull request state or pins changed. Preview again.")
    else:
        payload.update(head=target.branch, base=target.base, draft=target.draft)
    for branch, pin in ((target.base, saved.base_sha), (target.branch, saved.head)):
        try:
            remote = _api(rt, "git/ref/heads/" + quote(branch, safe="/"))
        except ValueError as exc:
            raise ValueError(f"Could not find the branch {branch} on GitHub. Push it, make sure gh is signed in "
                             "(gh auth status), then publish again.") from exc
        if remote["ref"] != "refs/heads/" + branch or remote["object"]["sha"] != pin:
            raise ValueError(f"Remote {branch} moved. Review the new revision.")
    replay()
    if SHOTS in saved.body:  # the pictures the preview links
        _, files = _screens(rt, rt.store.current_items(saved.run_id), shared=bool(console_page(rt.store.destination) and rt.store.sharing().testing))
        payload["body"] = _with_pictures(saved.body, _store_pictures(rt, {name: data for name, data in files.items()
                                                                           if f"/blob/{SHOTS}/{name}?" in saved.body}, target.branch))
    result = _api(rt, path, method=method, payload=payload)
    number = _number(result["number"])
    if (target.number and number != target.number) or not _matches(result, saved, repo):
        raise ValueError("GitHub wrote the pull request with different pins. Inspect it on GitHub.")
    url = f"https://github.com/{repo}/pull/{number}"
    receipt = Receipt(repo, number, url, saved.head, saved.digest)
    try:
        _keep(rt, result)
    except (KeyError, TypeError):
        pass
    try:
        from .sync import published
        published(rt, saved.id, receipt, saved.digest)
    except Exception as exc:
        raise ValueError(f"GitHub wrote {url} but local recording failed. Inspect the publication record.") from exc
    return receipt
