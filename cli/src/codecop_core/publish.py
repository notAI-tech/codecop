"""Render the review locally. Only an approved, replayed preview can write to GitHub."""
import base64
from collections import Counter
import fcntl
import html
import json
import os
import re
import subprocess
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from . import drawn, home, scope
from .contracts import CHECKS, Preview, Receipt, Target, Report, make_item
from .notes import fresh, gaps, owed, places, points, reports, skipped_looks, still_open, unchecked
from .value import LOOKS, coverage, figures, folded, places as places_checked, ways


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
    match = re.fullmatch(r"(https?://[^/]+)/api/v1/orgs/([\w.-]+)/projects/([\w.-]+)/memory", destination)
    return f"{match[1]}/o/{match[2]}/p/{match[3].lower()}" if match else ""


SHOTS = "{codecop-shots-commit}"  # in a preview's picture addresses; publish puts the commit that holds the pictures there
PICTURES = ("<!-- codecop:pictures -->", "<!-- /codecop:pictures -->")  # around pictures: left out when they cannot be stored
SERIOUS = ("security", "data_loss", "wrong_result", "slow_or_down", "cost")  # a fix of these is named in the open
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


def _screens(rt, rows):
    """The text's pictures, between PICTURES ("" without a GitHub origin or a readable screenshot), and the files they
    link by name. The two sides of one screen (same `of`) with marks become one drawn picture; a screenshot without
    marks, one side alone or not PNG goes as it is, after the drawn ones; two identical sides are left out. Three in the
    open; a plain one only when nothing was drawn."""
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

    groups = {}
    for n, (screen, blob, name) in enumerate(_screenshots(rows)):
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
    for key, g in groups.items():
        b, a = g.get("before"), g.get("after")
        if b and a and b[1].sha256 == a[1].sha256:
            continue
        head = f"**{_md(key)}**\n\n" if isinstance(key, str) else ""
        sides = [(data, blob.width, blob.height, [(m["box"], m.get("says", "")) for m in screen.get("marks", []) if drawable(m)],
                  screen.get("shows", "")) for screen, blob, _, data in (b, a)] if b and a else []
        if sides and all(s[1] and s[2] for s in sides) and b[1].mime == a[1].mime == "image/png" and (svg := drawn.pair(*sides)):
            text = svg[0].encode()
            said = [(s[3][0][1] if s[3] else "") or s[4] for s in sides]
            shown.append(head + f'<img src="{src(sha256(text).hexdigest()[:16] + ".svg", text)}" width="{drawn.WIDTH}" '
                         f'alt="{alt(f"{key}, before: {said[0]}; after: {said[1]}")}">')
        elif "" in g:
            plain_ones.append(plain(g[""]))
        else:
            sides = [x for x in ("before", "after") if g.get(x)]
            plain_ones.append(head + "| " + " | ".join(x.capitalize() for x in sides) + " |\n|" + "---|" * len(sides)
                         + "\n| " + " | ".join(plain(g[x]) for x in sides) + " |")
    if not shown and not plain_ones:
        return "", {}
    n, shown = min(len(shown), 3) or 3, shown + plain_ones  # in the open: the drawn ones, else the plain ones
    more = f"\n\n<details><summary>More screens · {len(shown) - n}</summary>\n\n" + "\n\n".join(shown[n:]) + "\n</details>"
    return f"{PICTURES[0]}\n\n" + "\n\n".join(shown[:n]) + more * (len(shown) > n) + f"\n\n{PICTURES[1]}", files


def _with_pictures(body, commit):
    """The approved text as published: the pictures' commit in their addresses, or the pictures left out."""
    if commit:
        return body.replace(SHOTS, commit)
    return re.sub(rf"\n*{re.escape(PICTURES[0])}.*?{re.escape(PICTURES[1])}", "", body, flags=re.S)


HEARD = "## From my conversation, not recorded by CodeCop"  # the author adds the developer's words it holds under this


def _read_text(path):
    try:
        return path.read_text()
    except (OSError, ValueError):
        return ""


def _bound(text, limit):
    return text if len(text) <= limit else text[:limit] + "\n[cut]"


def _opening(review):
    """Without a pitch: the review's opening, its `# ` heading and the paragraphs under it before the first `## `."""
    paras, out = re.split(r"(?m)^## ", review, maxsplit=1)[0].strip().split("\n\n"), []
    for para in paras:
        if out and sum(map(len, out)) + len(para) > 800:
            break
        out.append(para)
    return _bound("\n\n".join(out), 1500)


def _render(rt, run, rows, share=None):
    """The pull request text, the ids it publishes, the files and the section texts shared beyond the text. `share`:
    whether the records and texts go beyond the text: to the console when connected and sharing testing (the default),
    and always to this machine's own pages (`codecop view`, share=True). The text: what changes for users, what was
    fixed, what is open, what nobody tested, where to read, the screens, one line on the review, then counted folds.
    When the record is on the console (`page`), the text is short: the opening, one line of counts with the link to
    the review's page, one line for each thing still open, the assumption to confirm, where to read, and the line on
    the review."""
    data = reports(rows)
    info = rt.store.handout(run.id)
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

    def fold(title, text):
        if not page:
            blocks.append(f"<details><summary>{title}</summary>\n\n{text}\n</details>")

    missing = gaps(info, rows)
    stamps = info.get("files", {})
    # The coding agent's review answers each fresh agent's point. Raw answers go only to the console record.
    agents = fresh(data, stamps)
    off = [CHECKS[k] for k in info.get("off", ())]
    chose = skipped_looks(data, stamps)
    absent = [name for name, answer in agents if not answer and name not in off and name not in chose]
    rnd = next((i.data.round for i in rows if i.kind == "review"), 1)
    _, lines = places(info, data)
    # Every round's answered points of the looks that ran there, as the footer counts them; earlier rounds cut short.
    history = rt.store.items(run.id)
    fig, done = figures(rows, history), []
    later = {}  # a look's answers from the newest later round that carried it: they answer that look's points
    for review in reversed({i.run_id: i for i in history if i.kind == "review"}.values()):  # each round's latest, newest first
        said = data if review.run_id == run.id else reports(rt.store.current_items(review.run_id))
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
        p = fig["points"]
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
    # Fixed while building: a serious fix named, the others counted (listed at the end); a problem already in the code
    # is never counted here, and a fix without a proof file says so.
    found = [i.data for i in rows if i.kind == "finding"]
    mine = [f for f in found if f.state in ("open", "fixed") and not f.existing]
    serious = [f for f in mine if f.state == "fixed" and f.impact in SERIOUS]
    others = [f for f in mine if f.state == "fixed" and f.impact not in SERIOUS]
    small = all(f.impact for f in others)  # an impact on each and none serious; a fix without one is not called small
    opened = sorted((f for f in mine if f.state == "open"), key=lambda f: f.impact not in SERIOUS)
    named = serious[:3] if len(serious) > 4 else serious
    decided = [d for d in data.get("decisions") or [] if d["state"] != "not_about"]
    short = [d for d in decided if d["state"] in ("partly", "not_followed")]
    answers = data.get("answers", {})
    unanswered = [k for k in points(data) if k not in answers]
    asked, entries = places(info, data)[0], ways(data.get("security"))
    gates = sum(k not in answers and k not in folded(info.get("places", []), entries) for k in entries)
    gap = max(fig["points"]["raised"] - fig["points"]["answered"], len(unanswered))
    at = [_link(repo, s.head, info["ids"][k][2]) for k in asked if info["ids"][k][2]]
    again = [_md(info["ids"][k][0]) for k in asked if k[0] == "F" and not info["ids"][k][2]]
    other = len(asked) - len(at) - len(again)
    left = [many(gap, "reviewer point") + " not answered"] * bool(gap) + [many(len(at), "place") + " on the changed lines not answered ("
                                                                       + ", ".join(at[:5]) + f", +{len(at) - 5} more" * (len(at) > 5) + ")"] * bool(at)
    left += ["Earlier problems not checked again: " + "; ".join(again)] * bool(again) + [many(other, "question") + " not answered"] * bool(other)
    # still_open lists the places, the points and the ways in first; what follows are facts said as they are.
    # After round 1 a second look that did not run is said once, in the line on the review (as if switched off here).
    quiet = info if rnd == 1 else info | {"off": [*info.get("off", ()), "second_look"]}
    left += [many(gates, "way in") + " not answered"] * bool(gates) + [
        _md(x) for x in still_open(quiet, rows)[len(asked) + len(unanswered) + gates:]]

    def fix(f):
        return f"- **{_kind(f)}:** {_md(f.title)}" + " (on the author's word, no proof file)" * (not any(not b.tracked for b in f.blobs))

    untested = unchecked(data)
    calm = "The review found nothing wrong in this change."
    if page:
        summary = []
        if serious:
            summary.append(many(len(serious), "serious problem") + " fixed while building")
        if others:
            summary.append(f"{len(others)} {'small ' if small else ''}fix{'es' if len(others) != 1 else ''}")
        if opened:
            summary.append(many(len(opened), "problem") + " still open")
        if untested:
            summary.append(f"{len(untested)} not tested yet")
        if not (summary or short or left):
            summary.append(calm)
        summary.append(f"[Full review]({page}/r/{run.lineage[:16]})")
        blocks.append(" · ".join(summary))
    elif serious:
        blocks.append(f"**Fixed while building.** {many(len(serious), 'serious problem')} in this change {'were' if len(serious) != 1 else 'was'}"
                      " found and fixed before this pull request was opened"
                      + f" (and {many(len(others), 'small one' if small else 'other')}, listed at the end)" * bool(others) + ".\n\n"
                      + "\n".join([fix(f) for f in named] + [f"- and {len(serious) - len(named)} more, listed at the end"] * (len(serious) > len(named))))
    elif others:
        blocks.append("Nothing serious was found in this change. " * (small and not opened)
                      + f"{len(others)} " + "small " * small + f"fix{'es' * (len(others) != 1)}"
                      f" made while building {'are' if len(others) != 1 else 'is'} listed at the end.")
    elif not (opened or short or left):
        blocks.append(calm)
    changes = sorted((i.data for i in rows if i.kind == "change"), key=lambda c: c.component or "")
    if not page and 0 < len(changes) < 3:  # one or two behaviours read in the open; more are folded at the end
        blocks.append("\n\n".join(f"Before: {_md(c.before)}  \nNow: {_md(c.after)}" for c in changes)
                      + " <sub>(as a fresh AI reviewer reported it)</sub>" * bool(stamps.get("rules_from_file")))
    # Keep open problems and unmet requests visible even when the review page holds the details.
    lines = []  # the short text: one line each, in one list
    for f in opened:
        line = f"**Still open ({_kind(f).lower()}):** {_md(f.title)}" + f" · {_link(repo, s.head, f.where)}" * bool(f.where)
        lines.append("- " + line) if page else blocks.append("> [!CAUTION]\n> " + line + f"\n>\n> {_md(f.detail)}" * bool(f.detail))
    for d in short:
        line = (f"**{'Only partly done' if d['state'] == 'partly' else 'Not done'} as the developer asked:** {_md(d['decision'])}"
                + f" Missing: {_md(d['missing'])}" * bool(d.get("missing")) + f" · {_link(repo, s.head, d['where'])}" * bool(d.get("where")))
        lines.append("- " + line) if page else blocks.append("> [!WARNING]\n> " + line)
    blocks.append("\n".join(lines))
    if left:
        blocks.append("**Still open:** " + " ".join(x + "." * (not x.endswith(".")) for x in left))
    assumptions = [_md(x["assumption"]) + f" · {_link(repo, s.head, x.get('where'))}" * bool(x.get("where"))
                   for x in data.get("assumptions", [])]
    if assumptions:  # also in the short text: it asks the reviewer for something
        blocks.append(f"**Assumption to confirm:** {assumptions[0]}")
    # Not tested: for whoever reviews, each with the pages' words for its reason; the author's own words folded.
    if not page and untested:
        from .pages.views import REASONS, words  # the pages' words for a reason, so the text and the pages agree
        blocks.append(f"### Not tested yet · {len(untested)}\n\n<sub>For whoever reviews: nobody checked these yet.</sub>\n\n" + "\n".join(
            f"- {_md(e['what'][:300] + '…' * (len(e['what']) > 300))}" + f" <sub>({_md(words(e['why'], REASONS).lower())})</sub>" * bool(e["why"]) for e in untested))
        if said := [f"- **{_md(e['what'])}:** {_md(e['detail'])}" for e in untested if e["detail"]]:
            fold("Why each was not tested, in the author's words", "\n".join(said))
    if look := [x for x in data.get("look_here") or [] if isinstance(x, dict) and x.get("where")][:3]:  # also in the short text
        blocks.append("### Where to start reading\n\n" + "\n".join(f"- {_link(repo, s.head, x['where'])} {_md(x.get('why'))}" for x in look))
    if not page and (screens := data.get("screens")):
        pictures, _ = _screens(rt, rows)
        line = f"{many(len(screens), 'screenshot')}, {many(sum(len(x['marks']) for x in screens), 'marked element')}"
        if earlier := [x for x in screens if x.get("round")]:
            rounds, k = sorted({x["round"] for x in earlier}), sum("changed" in x for x in earlier)
            line += (f"; {len(earlier)} taken in round{'s' * (len(rounds) > 1)} " + ", ".join(map(str, rounds))
                     + f", the code {'they show' if k == len(earlier) else f'shown in {k} of them' if k > 1 else 'one shows'} changed since" * bool(k))
        blocks.append(pictures + "\n\n" * bool(pictures) + f"<sub>Screens: {line}</sub>")
    # One line on the review: who looked, what was skipped or did not run, how much was checked, the requests.
    reviews = {i.run_id: i.data for i in history if i.kind == "review"}  # each round's latest
    answered = [name for review in reviews.values() for name, how in review.agents if how == "ran"]
    edited, early = [], []  # early: reviewers that answered before the first note; counted, their points are not on record
    for key, review in reviews.items():
        handout = rt.store.handout(key) or {}
        if not handout.get("same"):
            edited.append(review.round)
            early.extend(handout.get("files", {}).get("unnoted", ()))
    answered += early
    count = len(answered)
    # An agent whose own rules do not let it run the security look: said as that, not as the author's choice or the
    # project's switch; its why stays in the fold of skipped looks.
    security, client = "", _md(info.get("client")) or "the agent"
    if "codecop" in client.lower() and not shows_name(rt.store):  # the command line calls itself by CodeCop's name
        client = "the agent"
    if info.get("declined"):
        off.remove("security look")
        security = f"; not handed to {client}, which declines it: security look"
    elif chose.get("security look", "").lower().startswith("declined") and "security look" not in answered:
        security = f"; declined by {client}: security look"
    chosen = [name for name in chose if not (name == "security look" and security)]
    skipped = [name for name in chosen if name not in answered]
    not_repeated = [name for name in chosen if name in answered]
    # The last round with edits (a round carried at a new commit, same content, has none) after the last a fresh reviewer
    # read: said in plain words at the end of the line, so the second look is not also named as not run.
    ran = [r.round for r in reviews.values() if any(how == "ran" for _, how in r.agents)]
    unread = max(edited) if ran and edited and max(edited) > max(ran) else 0
    absent = [name for name in absent if not (unread and name == "second look")]
    # A commit only when the round read one (no uncommitted edits): then it is the head the pull request publishes.
    commit = f" at `{s.head[:7]}`" * (not s.dirty)
    multiple = count and len(reviews) > 1
    foot = "Reviewed" + ("" if multiple else commit) + " before this pull request"
    foot += f" by {many(count, 'fresh AI reviewer')}" if count else "; no fresh AI reviewer answered"
    if multiple:
        foot += f" over {len(reviews)} rounds" + f", last{commit}" * bool(commit and not unread)
    foot += "".join(filter(None, (
        security,
        skipped and "; skipped by the author: " + ", ".join(skipped),
        not_repeated and "; not re-run on the last round by the author's choice: " + ", ".join(not_repeated),
        absent and "; not run: " + ", ".join(absent) + " (on the last round)" * bool(set(absent).intersection(answered)),
        off and "; switched off for this project: " + ", ".join(off)))) + "."
    counts = coverage(places_checked(info, rows))
    total, added = (sum(c[k] for c in counts.values()) for k in ("asked", "added"))
    # How each place was checked, not one "checked" count: an answer with a proof file is not the same as the author's word.
    proof, word = (sum(c[how] for c in counts.values()) for how in ("proof", "answered"))
    clauses = [f"{many(total, 'risky place')} on the changed lines: {proof} checked with a proof file" + f", {word} on the author's word" * bool(word)
               + f", {total - proof - word} not checked" * (total > proof + word) + f"; the author named {added} more" * bool(added)] * bool(total)
    if page:  # the short text says what was checked in the open, each kind by its name; the small line keeps the rest
        from .pages.views import ASPECTS  # the pages' words for a kind of place, so the text and the page agree
        kinds = ", ".join(f"{c['asked']} {ASPECTS.get(a, (a, a))[c['asked'] != 1]}" for a, c in counts.items() if c["asked"])
        # The latest test run as the review itself reads it (notes.tests): this round's, or the one a carried round keeps.
        runs = [x for x in data.get("steps") or [] if x.get("kind") == "tests"] or info.get("carried_tests", [])
        done = next((x for x in reversed(runs) if x.get("outcome") == "done"), None)
        tests = done and "tests: " + (", ".join(filter(None, (
            isinstance(done.get("passed"), int) and f"{done['passed']} passed", done.get("failed") and f"{done['failed']} failed"))) or "run"
        ) + ", a later run did not finish" * (runs[-1] is not done)
        looks = [name for name in CHECKS.values() if name in answered]
        shots = data.get("screens") or []
        marks, stale = sum(len(x["marks"]) for x in shots), sum("changed" in x for x in shots)
        checked = [clauses and clauses.pop(0).replace(" on the changed lines:", f" on the changed lines ({kinds}):"),
                   tests,
                   looks and "fresh AI reviewers ran: " + ", ".join(looks),
                   shots and many(len(shots), "screenshot") + f", {many(marks, 'marked element')}" * bool(marks)
                   + f", {stale} taken before the code {'they show' if stale > 1 else 'it shows'} changed" * bool(stale)]
        blocks.insert(1, "**Checked:** " * any(checked) + " · ".join(filter(None, checked)))
    # The developer's words the decisions look judged against: the messages CodeCop recorded, or those the author added.
    heard = (info.get("said") or {}).get("messages", 0) or bool(info.get("folder")) and HEARD in _read_text(Path(info["folder"]) / "messages.md")
    own = not heard or "decisions" in info.get("off", ()) or CHECKS["decisions"] in absent or CHECKS["decisions"] in chose  # no fresh agent judged them
    if decided and not short:
        clauses.append("the change matches the developer's " + (f"{many(len(decided), 'request')} " if heard else "requests ")
                       + ("(on the author's word)" if own else "(judged by a fresh AI reviewer)"))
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
    elif not (opened or short or left):
        clauses.append("nothing is left open")
    foot += f" {clauses[0][0].upper()}{clauses[0][1:]}" + "".join(f"; {c}" for c in clauses[1:]) + "." if clauses else ""
    foot += f" No fresh reviewer ran in round {unread}, the last round with edits{f' ({commit.strip()})' * bool(commit)}." * bool(unread)
    foot += ("" if page  # the short text links the review's page in its line of counts
             else " The full record is on the team's console." if connected and choices.testing
             else " The full record of the review is on the author's machine" + (" (`codecop view`)" + "".join(
                 f"; a team can share it on a console: {url}" for url in [console_address(rt.store)] if url)) * shows_name(rt.store) + ".")
    if settings := info.get("setting_changes"):  # a reviewer must know a setting to set: said in the same small line
        foot += " Settings: " + ", ".join(f"`{x['name']}` {x['kind']}" for x in settings[:6]) + (
            f" and {len(settings) - 6} more" if len(settings) > 6 else "") + "."
    blocks.append(f"<sub>{foot if shows_name(rt.store) else foot.replace(CHECKS['checklist'], 'the checklist')}</sub>")
    if deployment := [(k, v[0]) for k, v in info["ids"].items() if not v[1]]:
        fold("<b>Deployment</b>", "\n".join(f"- {_md(question)} **{_md(answers.get(key, 'Unanswered.')[:500])}**"
                                             for key, question in deployment))
    # Folds, each with its count.
    if rest := serious[len(named):] + others:
        more = len(serious) > len(named)
        fold(f"<b>{'More fixed' if more else 'Small fixes' if small else 'Fixed'} while building</b> · {len(rest)}"
             + f" ({len(others)} small)" * bool(more and others and small),
             "\n".join(map(fix, rest)))
    if len(changes) > 2:
        text, part = ["As a fresh AI reviewer reported them." if stamps.get("rules_from_file") else "In the author's words."], None
        for c in sorted(changes, key=lambda c: c.component or ""):
            if c.component != part:
                part = c.component
                text.append(f"\n**{_md(part)}**\n")
            text.append(f"- Before: {_md(c.before)}  \n  Now: {_md(c.after)}")
        fold(f"<b>What changes for users</b> · {many(len(changes), 'behaviour')}, before and now", "\n".join(text))
    if old := [f for f in found if f.state == "pre_existing" or f.existing and f.state == "fixed"]:
        sec = sum(f.impact == "security" for f in old)
        fold(f"<b>Already in the code</b>, found on the way, not from this change · {len(old)}" + f" ({sec} security)" * bool(sec), "\n".join(
            f"- **{_kind(f)}:** {_md(f.title)}" + f" {_link(repo, s.head, f.where)}" * bool(f.where) + " (fixed here all the same)" * (f.state == "fixed")
            for f in old))
    if more_assumptions := assumptions[1:]:
        fold(f"<b>More assumptions to confirm</b> · {len(more_assumptions)}", "\n".join(f"- {x}" for x in more_assumptions))
    if chose:
        fold(f"<b>Reviews the author skipped or did not repeat, and why</b> · {len(chose)}", "\n".join(f"- **{name}:** {_md(r)}" for name, r in chose.items()))
    # The reviewer sees which long file grew or what was defined twice, and the author's reason for leaving it.
    if tidy := [(v[0], answers[k]) for k, v in info.get("ids", {}).items() if k[0] == "T" and isinstance(answers.get(k), str)]:
        fold(f"<b>Could be smaller</b> · {len(tidy)}, with the author's answer", "\n".join(f"- {_md(hint)}: {_md(said)}" for hint, said in tidy))
    visible = {i.id for i in rt.store.visible(s)}
    memory = [i for i in rt.store.items(run.id) if i.id in visible]
    have = {i.id for i in memory}  # the lineage's earlier runs are already there
    memory += [i for i in rt.store.visible(s, kind="learning") if i.data.outside_review and i.lifecycle == "draft" and i.id not in have]
    # Local only: no console carries this change's lessons, so the pull request text does (the local record keeps them).
    # Lessons recorded outside review go with it as records only, never in its text.
    if not connected and (lessons := [i.data for i in memory if i.kind == "learning" and not i.data.outside_review]):
        fold(f"<b>Lessons from this change</b> · {len(lessons)}, asked again in later reviews of matching files", "\n".join(_bound(
            f"- {', '.join(d.globs)}: " + " ".join(filter(None, (d.say, d.ask and "Check: " + d.ask))), 400) for d in lessons))
    files = {b.sha256: b for i in rows for b in getattr(i.data, "blobs", ())}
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


def console_address(store):
    """The console a local-only project could share its record on, as sign-in would use it; "" when connected, when the
    project switched the address off (codecop checks --off console_link) or when the configured address is unusable."""
    from .signin import ConsoleError, server
    try:
        return server() if store.destination == "local" and "console_link" not in store.checks().off else ""
    except ConsoleError:
        return ""


def shows_name(store):
    """CodeCop's name may stand in the pull request text; the developer switches it off (codecop checks --off name_in_pr).
    Off, a local text also leaves out the console's address; the two hidden marks around the section stay."""
    return "name_in_pr" not in store.checks().off


def disclosure(store, saved):
    return _disclosure(store, saved) + (
        " The developer wants no CodeCop name in this text: keep it out of your own entries too." * (not shows_name(store)))


def _disclosure(store, saved):
    items = {i.id: i for i in (*store.items(saved.run_id), *saved.shared)}
    selected = [items.get(key) or store.item(key) for key in dict.fromkeys(saved.item_ids)]
    if store.destination == "local":
        n = sum(i.kind == "learning" and not i.data.outside_review for i in selected)
        console = bool(console_address(store))
        return "Local only. Nothing sent to a team console" + (
            "; the text's line on the review names CodeCop" + " and a console" * console + " (`codecop checks --off name_in_pr` leaves "
            + ("both out, `--off console_link` the console alone)" if console else "the name out)")) * shows_name(store) + "." + (
            f" This change's {n} lesson{'s' * (n != 1)} {'are' if n != 1 else 'is'} in the pull request text and kept in the local record." * bool(n)) + _stored(saved)
    counts = Counter(i.kind for i in selected if i.kind != "report")
    counts["screenshot"] = len(reports(saved.shared).get("screens", []))
    counts["mark"] = sum(len(s["marks"]) for s in reports(saved.shared).get("screens", []))
    extra = ", ".join(f"{n} {k.replace('review', 'review round')}{'s' if n != 1 else ''}" for k, n in counts.items() if n)
    return "Also sent to the team console: " + (extra or "no additional records") + "." + _stored(saved)


def _stored(saved):
    n = len(set(re.findall(rf"/blob/{re.escape(SHOTS)}/([\w.]+)", saved.body)))
    return (f" On publish, {n} picture{'s' * (n != 1)} (screenshots, or before and after drawn from them)"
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
            notice = "The CodeCop section was edited or is unrecognized. Approval replaces that section."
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
    for key, approval in rt.store.receipts(_number(number)):
        saved = rt.store.preview(key)
        if saved.digest != approval:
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


def publish(rt, preview_id: str, approval: str) -> Receipt:
    saved = rt.store.preview(preview_id)
    if approval != saved.digest:
        raise ValueError("Approval does not match. Ask the developer to approve this exact preview digest.")
    with (rt.blobs.parent / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
    if SHOTS in saved.body:  # the pictures the approved text links
        _, files = _screens(rt, rt.store.current_items(saved.run_id))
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
