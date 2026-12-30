"""Issue one stable set of prompts per snapshot."""
import json
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import replace
from itertools import islice
from pathlib import Path

from . import contracts as c, deployment, facts, frozen, home, index, inventory, learning, repos, scope
from . import __version__
from .evidence import check_text
from .value import PROOF

DATA = Path(__file__).parent
HEADINGS = json.loads((DATA / "blocks.json").read_text())
TAGS = json.loads((DATA / "tags.json").read_text())
LOOKS = {"missing": "missing.md", "rules": "rules.json", "breaks": "breaks.md", "security": "security.md",
         "screen_look": "screen-look.md", "decisions_look": "decisions-look.md"}  # the answer files a later round may carry
FILES = {"screens": "screen-look.md", "second_look": "second-look.md", "decisions": "decisions-look.md"}  # by the kind of check, where it differs from LOOKS


PLACE = r"[DREPW]\d+|.+:[1-9]\d*"  # an answer key that is a place: a listed id, a way in, or a path:line


def clip(text, n):
    """Text shortened to n characters at a word, with … when cut."""
    return text if len(text) <= n else (text[:n].rsplit(" ", 1)[0] if " " in text[:n] else text[:n]).rstrip(" ,;:.") + "…"


def shape(ids):
    """The answers to fill in for these places, as the note takes them."""
    return '"answers": {' + ", ".join(f'"{k}": {{"answer": "…", "part": "…", "name": "…"}}' for k in ids) + "}"


def reports(items):
    return {i.data.field: json.loads(i.data.text) for i in items if i.kind == "report"}


def screen_paths(places, files=()):
    paths = [p[1].rsplit(":", 1)[0] for p in places if p[0] == "screen"]
    paths.extend(f.path for f in files if not f.deleted and not f.skipped and inventory.SCREEN_FILES.search(f.path)
                 and not inventory._IGNORE.search(f.path) and not frozen.excluded(f.path))
    return list(dict.fromkeys(paths))


def screen_files(info):
    if "screens" in info.get("off", ()):
        return ""
    paths = info["screen_files"] if "screen_files" in info else screen_paths(info.get("places", ()))
    return ", ".join(paths[:3]) + f" +{len(paths) - 3} more" * (len(paths) > 3)


def tags(store):
    """Step kinds and reasons: the starter lists, then the 10 latest others in each lineage's latest round. Needs and
    components: the project's 20 latest, so names stay the same from review to review."""
    kinds, reasons = {}, {}
    for steps, unchecked in store.rounds():
        steps = json.loads(steps or "[]")
        kinds.update(dict.fromkeys(s["kind"] for s in steps))
        reasons.update(dict.fromkeys((*(s["blocked_by"] for s in steps), *json.loads(unchecked or "[]"))))
    return [*([*TAGS[key], *[t for t in found if t and t not in TAGS[key]][:10]]
              for key, found in (("steps", kinds), ("reasons", reasons))), *store.words()]


def discover(rt, run):
    store, s = rt.store, run.scope
    learned = store.visible(s, kind="learning")
    matches = learning.match(rt, s, learned)
    found = inventory.inventory(rt, s, learned, matches)
    store.save_inventory(run.id, found)
    ids, counts = {}, Counter()

    def add(prefix, line, gap, where=""):
        counts[prefix] += 1
        ids[prefix + str(counts[prefix])] = [" ".join(line.split()), gap, where]

    rules, guards = {i.id: i.data for i in learned}, []
    for hit in matches:
        if hit.lapsed:
            continue
        d = rules[hit.learning_id]
        line = " ".join(filter(None, (d.say, d.ask, d.proof, ", ".join(hit.missing_paths))))
        since = f" (from this repository's history: {' '.join(f'#{n}' for n in d.seen)})" if d.seen else ""
        add("L", f"{', '.join(d.globs)}{since}: {line}", "Team check not answered: " + (d.ask or d.say))
        if d.aspect == "security":  # a security lesson this change matched goes to the security look too
            guards.append(" ".join(f"{', '.join(d.globs)}: {d.say} {d.ask}".split()))
    facts = store.latest_facts(store.visible(s, kind="fact"))
    files, ranges, listed, names = {}, {f.path: f.ranges for f in s.files}, {}, {}
    touched = set()
    for site in found.sites:
        r = site.refs[0]
        # Only a hit whose own line the diff added or changed, quoted alone.
        if not any(start <= r.line <= end for start, end in ranges.get(r.path, ())):
            continue
        kind = "regex" if "regex" in site.sources else site.aspect
        where = f"{r.path}:{r.line}"
        if (kind, where) in listed:
            continue
        if r.path not in files:
            files[r.path] = scope.read(rt.root, r.path, s.head if s.mode == "committed" else None).decode().splitlines()
        text = files[r.path][r.line-1]
        hidden = []
        reads = list(inventory.settings(text, hidden))
        if kind == "setting" and Path(r.path).suffix in index.SOURCE:
            touched.update(name for name, _, _ in reads)
        if hidden:
            text = "[private line omitted]"
        try:
            check_text(text)
        except ValueError:
            text = "[private line omitted]"
        # The place as the round records it: aspect, path:line, the quoted line, a setting's name, whether the change
        # introduces that name, and the id it is asked about under ("" when it is only listed).
        place = listed[kind, where] = [kind, where, text.strip()[:160], "", False, ""]
        if kind == "setting" and (name := reads[0][0] if hidden else setting(r.path, text)):
            if name not in names:
                names[name] = introduced(rt.root, s.merge_base, name)
            place[3], place[4] = name, names[name]
    # One id per group ask() makes: queries and regexes as found, then settings, then the other kinds by kind and file.
    groups, asked, unasked, rank = {}, set(), {}, {"D": 0, "R": 0, "E": 1, "P": 2}
    for place in listed.values():
        letter, group = ask(place, asked)
        if letter:
            groups.setdefault((letter, group), []).append(place)
        else:
            unasked.setdefault(group, Counter())[place[0]] += 1
    for (letter, group), rows in sorted(groups.items(), key=lambda g: (rank[g[0][0]], g[0][1] if g[0][0] == "P" else ())):
        kind, where, text, name = rows[0][:4]
        shown = [p[1] if letter == "E" or n == 0 else ":" + p[1].rpartition(":")[2] for n, p in enumerate(rows[:5])]
        wheres = ", ".join(shown) + f" (+{len(rows) - 5})" * (len(rows) > 5)
        if letter == "E":
            add("E", f"setting  {name} (new)  {wheres}   {text}", f"No explanation of where to set {name}", where)
        elif letter == "P":
            add("P", f"{kind}  {wheres}   {text}", f"No answer given for the {kind} at {where}", where)
        else:
            sizes = "".join(f" · {f.subject} {f.value} {f.dimension} ({f.basis}, {f.as_of})"
                            for i in facts if (f := i.data) and not f.runtime and not f.expectation and kind == "query" and
                            (f.subject == where or re.search(r"\b" + re.escape(f.subject) + r"\b", text, re.I)))
            add(letter, f"{kind}  {where}   {text}{sizes}", f"No numbers given for the {kind} at {where}", where)
        for p in rows:
            p[5] = letter + str(counts[letter])
    # Every finding of the last noted round gets an F id. On the same merge base the open ones are retested; after the
    # base moved only the agent knows which still belong to this change.
    runs = store.lineage(run.id)
    runs = runs[:[r.id for r in runs].index(run.id)]
    prior = next((r for r in reversed(runs) if any(i.kind == "review" for i in store.current_items(r.id))), None)
    moved = bool(prior) and prior.scope.merge_base != s.merge_base
    earlier = {}
    for f in [i for i in store.current_items(prior.id) if i.kind == "finding"] if prior else ():
        key = f"F{len(earlier) + 1}"
        earlier[key] = [f.id, f.data.state, clip(f.data.title, 60)]
        if f.data.state == "open" and not moved:
            location = f" ({f.data.where})" if f.data.where else ""
            ids[key] = [f.data.title + location, f"Earlier finding not retested: {key}{location}", ""]
    unasked = {why: dict(kinds) for why, kinds in unasked.items()}
    return ids, earlier, moved, prior, list(listed.values()), guards, unasked, sorted(touched), setting_changes(rt, s, names)


ASK_FILES = 10  # files with places of one kind asked about in a round; places in more files are listed, not asked


def ask(place, asked):
    """Whether CodeCop asks about a place on the changed lines, decided here alone: (id letter, the group one id covers)
    or ("", why it is not asked). A query (D) or regex (R) on each line; a setting (E) once per name the change
    introduces; any other kind (P) once per file, for at most ASK_FILES files of that kind. A way in the security look
    names at a route or permission asked here is the same place (value.folded). asked: the (kind, file) groups so far."""
    kind, where, _, name, new, _ = place
    if kind in ("query", "regex"):
        return "D" if kind == "query" else "R", where
    if kind == "setting":
        return ("E", name) if new else ("", "a setting already in the base, or a line that does not name it")
    group = (kind, where.rpartition(":")[0])
    if group not in asked and sum(k == kind for k, _ in asked) >= ASK_FILES:
        return "", f"in more than {ASK_FILES} files"
    asked.add(group)
    return "P", group


ASKS = {"query": "the real size, the size you tested at and the index or plan",
        "regex": "the longest input you tried and the time it took",
        "setting": "its default, where it has to be set and what happens when it is not"}


def check(rt, s, what):
    """A check on request: the places the change patterns find in a path's lines or in pasted text, what a change would
    be asked about each, the lookups context does for it, and a better version to measure. Text only, no record."""
    from .context import context, _regex
    found = re.fullmatch(r"(.+?):(\d+)(?:-(\d+))?", what.strip())
    if found and scope._safe(found[1]) and (rt.root / found[1]).is_file():
        label, text, ext = found[0], (rt.root / found[1]).read_text(errors="replace"), Path(found[1]).suffix.lower()[1:]
        f = c.File(found[1], "", ((int(found[2]), int(found[3] or found[2])),))
    else:
        label, text, ext, f = "the pasted text", what, "", c.File("pasted", "", (), new=True)
    lines, out = text.split("\n"), [f"Check on request: {label}. No record is kept and no proof is bound to it."]
    for aspect, numbers in inventory._hits(text, ext, f):
        span = "\n".join(lines[numbers[0] - 1:numbers[-1]])
        out += [f"- {aspect}  {'line ' if f.new else f.path + ':'}{numbers[0]}   {' '.join(lines[numbers[0] - 1].split())[:160]}",
                f"  Answer as for a change: {ASKS.get(aspect, 'what you ran to check it and what it showed')}."]
        for name in dict.fromkeys(re.findall(r"""(?i)\b(?:FROM|JOIN|INTO|UPDATE)\s+[`"]?([\w.]+)""", span) if aspect == "query" else ()):
            near = [h for h in context(rt, s, "table:" + name).helpers if re.fullmatch(r".+:\d+", h)]
            out.append(f"  Other readers and writers of {name}: " + (", ".join(near[:10]) + f" (+{len(near) - 10})" * (len(near) > 10) or "none found by name"))
        if aspect == "regex" and (pattern := re.search(r"""r?(["'])(.+?)\1""", span)):
            out.append("  " + " ".join(_regex(pattern[2]).helpers))
    if len(out) == 1:
        out.append("CodeCop's patterns find no place here. Say what it reads, writes or matches, and how you checked it.")
    return "\n".join(out + ["Then write a better version where there is one and run both on the same input: give the"
                             " developer the before and after numbers (time, rows read, plan) with each run saved as a file."])


def setting(path, line):
    """The variable or flag a setting line names: the quoted name after the pattern, or the bare name right after
    it ("" when that is a call such as config.get(key), whose name the line does not show)."""
    ext = Path(path).suffix.lower().lstrip(".")
    for aspect, pattern in (*inventory._RULES["*"], *inventory._RULES.get(ext, ())):
        if aspect == "setting" and (match := pattern.search(line)):
            rest = line[match.end():]
            if found := re.match(r"""\s*(?:\w+\s*\(\s*)?["'`]([\w.:-]{1,80})["'`]""", rest):
                return found[1]
            found = re.match(r"([A-Za-z_]\w{0,79})\s*(\(?)", rest)
            return found[1] if found and not found[2] else ""
    return ""


def introduced(root, base, name):
    """Whether a name appears nowhere in the base's tracked files; a mention in the documentation is not a use."""
    try:
        scope._git(root, "grep", "-q", "-w", "-F", "-e", name, base, "--", ".", ":(exclude,icase)*.md", ":(exclude,icase)*.rst",
                   ":(exclude,icase)*.txt", literal=False)
        return False
    except subprocess.CalledProcessError as exc:
        return exc.returncode == 1


def setting_changes(rt, s, names):
    """Compare whole files so a moved read is neither an addition nor a removal."""
    def scanned(path):
        return Path(path).suffix in index.SOURCE and not inventory._IGNORE.search(path) and not frozen.excluded(path)

    defaults = set()

    def collect(snapshot, paths):
        reads = {}
        for path, data in frozen.contents(rt, frozen.paths(rt, snapshot, paths), []):
            for n, line in enumerate(data.decode().split("\n"), 1):
                hidden = []
                for name, value, _ in inventory.settings(line, hidden, defaults):
                    # Compare sensitive defaults in memory only. Only the guarded value goes in the round.
                    key = hidden.pop() if hidden else value
                    reads.setdefault(name, {}).setdefault(key, (value, f"{path}:{n}"))
        return reads

    files = [f for f in s.files if not f.skipped and scanned(f.path)]
    if not files:
        return []
    before = collect(replace(s, mode="committed", head=s.merge_base), [f.path for f in files if not f.new])
    after = collect(s, [f.path for f in files if not f.deleted])

    # Only a possible last read needs a search outside the changed files. A mention alone isn't a read.
    gone = before.keys() - after.keys()
    if gone:
        changed = {f.path for f in s.files}
        other = {p: entry for p, entry in frozen.paths(rt, s).items() if p not in changed and scanned(p)}
        for _, data in frozen.contents(rt, other, []):
            if any(name.encode() in data for name in gone):
                gone.difference_update(name for line in data.decode().split("\n") for name, _, _ in inventory.settings(line))
                if not gone:
                    break

    def example(reads, other):
        # Prefer the value that changed over another unchanged read of the same name.
        return next((reads[v] for v in reads if v not in other), next(iter(reads.values()), ("", "")))

    changes = []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name, {}), after.get(name, {})
        if not old:
            if name not in names:
                names[name] = introduced(rt.root, s.merge_base, name)
            if not names[name]:
                continue
            kind = "added"
        elif name in gone:
            kind = "removed"
        elif new and old.keys() != new.keys():
            kind = "default changed"
        else:
            continue
        prior, base_place = example(old, new)
        current, where = example(new, old)
        changes.append(dict(name=name, kind=kind, before=prior, after=current, where=where or base_place))
        if kind == "added" and not current and name in defaults:
            changes[-1]["defaulted"] = True  # Dynamic or private default: keep its presence only.
    return changes


def skip_brief(folder, skipped):
    """The looks the author chose not to start, with their reasons, at the end of the second look's brief (written anew
    each time the choices change), so a fresh reader judges each choice."""
    path, listed = folder / "brief.md", {k: why for k, why in skipped.items() if k != "second_look"}
    if path.is_file() and listed:
        text = path.read_text().split("\n\n" + HEADINGS["skipped_brief"])[0]
        home.save_text(path, text.rstrip("\n") + "\n\n" + HEADINGS["skipped_brief"] + "\n"
                       + "".join(f"- {c.CHECKS[k]}: {why}\n" for k, why in listed.items()))


def carry(rt, run, prior, folder, info):
    """A later round on the same base keeps the starting looks: their answers and the answers to their points, with
    copies in the new folder, and the last rule list as rules.json, read with the first note like any rules.json, so
    the round's own list numbers from C1. A look started again writes its file anew and replaces what it carried. The
    screens look carries too, while the note sends the same screenshots; answers to places in files that did not change
    since that round stay with the same place under this round's id."""
    from .notes import assessed
    old, items = rt.store.handout(prior.id), rt.store.current_items(prior.id)
    data, off = assessed(items, old), set(info.get("off", ()))
    looks = [look for look in ("missing", "breaks", "security") if look not in off]  # a look switched off has nothing to carry
    chose = data.get("skipped") or {}  # a look the author chose not to start carries as skipped, with its reason

    def again(i, data=None):
        return c.make_item(run, i.operation, (), rt.by, rt.now(), data or i.data, corrects=i.corrects)

    def hints(handout):
        # A fix can change the rank, line numbers and order of the hints; a new count of comments needs a new answer.
        return {(h["path"], "rank" in h, h.get("name"), h.get("other"), h.get("comments")): f"T{n}"
                for n, h in enumerate(handout.get("smaller", ()), 1)}

    before, answers = hints(old), data.get("answers", {})
    kept_hints = {k: answers[before[h]] for h, k in hints(info).items() if before.get(h) in answers}
    if not (all(data.get(look) and (Path(old["folder"]) / LOOKS[look]).is_file() or look in chose for look in looks)
            and ("rules" in off or "rules_from_file" in old.get("files", {}) or "rules" in chose)):
        if kept_hints:
            answer = next(i for i in items if i.kind == "report" and i.data.field == "answers")
            return {"answers": [again(answer, c.Report("answers", json.dumps(kept_hints)))]}
        return {}
    looks = [look for look in looks if data.get(look)]
    shots = next((i.data.blobs for i in items if i.kind == "report" and i.data.field == "screens"), ())
    if data.get("screen_look") and shots and (Path(old["folder"]) / LOOKS["screen_look"]).is_file():
        looks.append("screen_look")
    # The decisions look carries while no developer message was recorded since the round it read them in.
    if (data.get("decisions_look") and (Path(old["folder"]) / LOOKS["decisions_look"]).is_file()
            and "decisions" not in off and old.get("said_latest") == info.get("said_latest") is not None):
        looks.append("decisions_look")
    for look in looks:
        shutil.copyfile(Path(old["folder"]) / LOOKS[look], folder / LOOKS[look])
    rules = [{"before": i.data.before, "after": i.data.after,
              "places": [f"{r.path}:{r.line}" if r.line else r.path for r in i.data.after_refs]}
             | ({"component": i.data.component} if i.data.component else {}) for i in items if i.kind == "change"]
    stamps = {look: (folder / LOOKS[look]).stat().st_mtime_ns for look in looks}
    if rules or "rules_from_file" in old.get("files", {}):
        home.save_text(folder / "rules.json", json.dumps(rules, indent=1, ensure_ascii=False))
        stamps["rules"] = (folder / "rules.json").stat().st_mtime_ns
    info["files"] = {look: stamps[look] for look in looks} | {"carried": stamps, "shots": sorted(b.sha256 for b in shots)}
    # The rule list stays whose it was: the author's, or a fresh agent's, until rules.json is written anew.
    info["files"]["carried_rules_from_file"] = bool(old.get("files", {}).get("rules_from_file"))
    was = old.get("files", {})
    if was.get("declined") and "security" in chose:  # the same decline, carried: saying it again is not a second one
        info["files"]["declined"] = "carried"
    info["files"]["carried_rules_read"] = bool(was.get("rules_read") or was.get("carried_rules_read"))  # the agent answered
    unchanged = {f.path for f in run.scope.files if f.sha256} & {f.path for f in prior.scope.files if f in run.scope.files}
    here = {(where, line): key for key, (line, _, where) in info["ids"].items() if where}

    groups = {}
    for i in items:
        if i.kind == "report" and (i.data.field in looks or i.data.field == "skipped"
                                   or i.data.field in ("decisions", "assumptions") and "decisions_look" in looks):
            # Older records allowed skipping the second look. Never carry that choice.
            groups[i.data.field] = [again(i, c.Report("skipped", json.dumps({k: v for k, v in json.loads(i.data.text).items()
                                                                           if k != "second_look"}, ensure_ascii=False)))
                                    if i.data.field == "skipped" else again(i)]
    if answers:
        # A finding can be the only response, even without a separate answers report.
        i = next((row for row in items if row.kind == "report" and row.data.field == "answers"), None)
        kept, moved = kept_hints, {}
        for k, v in answers.items():
            line, _, where = old["ids"].get(k, ("", "", k))
            if k[:1] in "MBAW" + "V" * ("screen_look" in looks) + "U" * ("decisions_look" in looks) and k[1:].isdigit():
                kept[k], moved[k] = v, k
            elif where.rpartition(":")[0] in unchanged and (key := here.get((where, line), k if k == where else None)):
                kept[key], moved[key] = v, k
        # A kept answer keeps the part and name it gave.
        if named := {key: data["named"][k] for key, k in moved.items() if k in data.get("named", {})}:
            groups["named"] = [again(i, c.Report("named", json.dumps(named, ensure_ascii=False)))]
        # The proof files the kept answers name stay with them, so a way in checked with proof stays so.
        proofs = tuple(b for b in (i.data.blobs if i else ()) if b.name in {n for v in kept.values() for n in re.findall(PROOF, v)})
        groups["answers"] = [again(i or next(row for row in items if row.kind == "report"), c.Report("answers", json.dumps(kept, ensure_ascii=False), proofs))]
    return groups


def taken(store, prior, run, text):
    """Screenshots carried into a later round: each says the round it was taken in and, when its marks name them, the
    files it shows that changed since."""
    old, new = ({f.path: (f.sha256, f.deleted) for f in x.scope.files} for x in (prior, run))
    screens = json.loads(text)
    for screen in screens:
        screen.setdefault("round", number(store, prior))
        shown = {m["where"].rpartition(":")[0] for m in screen["marks"] if m.get("where")}
        shown |= {r.path for m in screen["marks"] if m.get("change") for r in store.item(m["change"]).data.after_refs}
        if changed := sorted(set(screen.get("changed", ())) | {p for p in shown if old.get(p) != new.get(p)}):
            screen["changed"] = changed
    return json.dumps(screens, ensure_ascii=False)


def since(store, run):
    """The last earlier round of this work that a second look read (or that carried one over unchanged), and the
    files changed since, by the content each run keeps per file: (None, None) when there is none on this merge base."""
    runs = store.lineage(run.id)
    for r in reversed(runs[:[r.id for r in runs].index(run.id)]):
        looks = next((dict(i.data.agents) for i in store.current_items(r.id) if i.kind == "review"), {})
        if looks.get("second look") in ("ran", "carried", "off"):
            break
    else:
        return None, None
    if r.scope.merge_base != run.scope.merge_base:
        return None, None
    old, new = ({f.path: (f.sha256, f.deleted, f.skipped) for f in x.files} for x in (r.scope, run.scope))
    unknown = {f.path for x in (r.scope, run.scope) for f in x.files if not f.sha256 and not f.deleted}
    return r, sorted({p for p in old.keys() | new.keys() if old.get(p) != new.get(p)} | unknown)


def number(store, run):
    return next((i.data.round for i in store.current_items(run.id) if i.kind == "review"), 0)


def same(rt, run, last):
    """The same content as a round a second look read, at a new commit: that round's hand-out and record carry over
    as they are (its steps stay with it), with a Review of their own for this version."""
    from .notes import _round
    store, info = rt.store, rt.store.handout(last.id) | {"same": number(rt.store, last), "started": rt.now()}
    # Its latest test run stands for this version too (the steps themselves stay with that round).
    ran = [st for st in reports(store.current_items(last.id)).get("steps", []) if st.get("kind") == "tests"]
    info["carried_tests"] = ran[-1:] or info.get("carried_tests", [])
    rows = [i for i in store.current_items(last.id) if i.kind not in ("learning", "fact", "review")
            and not (i.kind == "report" and i.data.field == "steps")]
    copies = {i.id: c.make_item(run, i.operation, i.refs, rt.by, rt.now(), i.data,
                                corrects=i.id if i.kind == "finding" else i.corrects) for i in rows}
    if copied := info.get("files", {}).get("copied_findings"):
        info["files"]["copied_findings"] = [copies[key].id for key in copied if key in copies]
    groups = {}
    for i in rows:
        new = copies[i.id]
        if i.kind == "report" and i.data.field == "screens":  # marks name the copied rules and findings
            text = i.data.text
            for key, copy in copies.items():
                text = text.replace(key, copy.id)
            new = c.make_item(run, i.operation, i.refs, rt.by, new.at, c.Report("screens", text, i.data.blobs))
        groups.setdefault({"finding": "findings", "change": "changes", "work": "text", "connection": "connects"}.get(i.kind) or i.data.field, []).append(new)
    store.issue(run.id, info, scope.fingerprint(rt.root))
    if found := store.inventory(last.id):
        store.save_inventory(run.id, found)
    store.save(run.id, groups)
    review = _round(store, run, info, store.current_items(run.id))
    store.save(run.id, {"round": [c.make_item(run, store.operation("review").id, (), rt.by, rt.now(), review)]})
    if store.destination != "local":  # connected: this round goes to the console like any noted round
        from .publish import round_preview
        store.queue(round_preview(rt, run))
    return info


def answered(items, info):
    """The last round's fresh agents' points with the author's answers, and its findings, for the next second look."""
    from .notes import assessed, points
    data = assessed(items, info)
    answers = data.get("answers", {})
    lines = [f"- {k} ({name}): {text}\n  Answer: {answers.get(k, 'none')}" for k, (name, text) in points(data).items()]
    found = [f"- {i.data.state.replace('pre_existing', 'existing')}: {i.data.title}" + f" ({i.data.where})" * bool(i.data.where)
             + f" · from {', '.join(i.data.sources)}" * bool(i.data.sources) for i in items if i.kind == "finding"]
    return "\n".join(["Points the fresh agents raised and the author's answers:", *(lines or ["- none"]),
                      "", "Findings and their states:", *(found or ["- none"])]) + "\n"


def said(root, branch):
    """The developer's messages on this work, oldest first, and how many there were: every one recorded in this checkout
    on this branch, and up to five the same session recorded just before the first of them (the task often comes
    before the coding agent makes the branch). When none carries this branch (the agent made it in the turn the task
    came in), the latest session's messages in this checkout. The latest 40,000 characters are handed out."""
    rows = []
    try:
        for line in home.said_file(root).read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("text"), str):
                rows.append(row)
    except OSError:
        pass
    on = [n for n, r in enumerate(rows) if branch and r.get("branch") == branch]
    if on:
        first = start = on[0]
        while start > 0 and first - start < 5 and rows[start - 1].get("session") == rows[first].get("session"):
            start -= 1
        picked = rows[start:first] + [rows[n] for n in on]
    else:
        picked = [r for r in rows if r.get("session") == rows[-1].get("session")] if rows else []
    kept, total = [], 0
    for row in reversed(picked):
        total += len(row["text"])
        if kept and total > 40000:
            break
        kept.append(row)
    return kept[::-1], len(picked)


def size(root, s):
    """Lines added and removed per changed file, [added, removed]; null for a binary file."""
    found = {}
    try:
        out = scope._git(root, "diff", "--numstat", "-z", *([s.base_sha + "...HEAD"] if s.mode == "committed" else [s.merge_base]))
        for row in out.decode(errors="replace").split("\0"):
            parts = row.split("\t")
            if len(parts) == 3 and parts[2]:
                found[parts[2]] = [int(parts[0]), int(parts[1])] if parts[0].isdigit() else None
    except Exception:  # A size is a nicety; the review goes on without it.
        pass
    return {f.path: found.get(f.path, [sum(b - a + 1 for a, b in f.ranges), 0] if f.new else None) for f in s.files}


CODE = index.GRAMMARS.keys() | {".kt", ".sh"}


def smaller(rt, s, sizes):
    files = [f for f in s.files if f.ranges and not f.skipped and not f.deleted]
    if any(Path(f.path).suffix in index.GRAMMARS for f in files):
        try:
            if db := index.quick(rt.root):
                with closing(db):
                    yield from index.growth_and_copies(db, files, sizes, rt.root, s.merge_base)
        except Exception:  # an unavailable index must not hold up review
            pass
    for f in files:
        added = (sizes.get(f.path) or [0])[0]
        suffix = Path(f.path).suffix
        if added < 10 or suffix not in CODE:
            continue
        try:
            lines = [line.lstrip() for line in scope.read(rt.root, f.path, s.head if s.mode == "committed" else None).decode().splitlines()]
        except Exception:  # a file CodeCop does not read is not measured
            continue
        markers = ("#",) if suffix in (".py", ".rb", ".sh") else ("//", "/*", "* ")
        if suffix == ".php":
            markers += ("#",)
        said = sum(line.startswith(markers) and not line.startswith("#!")
                   for a, b in f.ranges for line in lines[a - 1:b])
        if said >= 10 and said * 4 >= added:
            yield dict(path=f.path, added=added, comments=said)


def hint(h):
    if "rank" in h:
        return "{path}, #{rank} of the longest source files here, grew from {before} to {after} lines".format(**h)
    if "name" in h:
        return "`{name}` at {path}:{line} is also defined at {other}:{at}".format(**h)
    return "{path} adds {added} lines, {comments} of them comments".format(**h)


def review(rt, run):
    from .notes import followup, owed as incomplete, required
    s = run.scope
    info, prior = rt.store.handout(run.id), None
    if not info:
        last, changed = since(rt.store, run)
        if last and not changed:
            info = same(rt, run, last)
    latest = rt.store.latest_facts(rt.store.visible(s, kind="fact"))
    runtime_items = [i for i in latest if i.data.runtime]
    if info and info.get("same"):
        deployment.refresh(rt, run, None, runtime_items)
        rt.store.issue(run.id, info, scope.fingerprint(rt.root))
        rows = rt.store.current_items(run.id)
        left = incomplete(rt.store, info, rows) or "\n- ".join(required(info, rows))
        if advice := followup(rows):
            left += "\n" + advice
        return HEADINGS["same"].format(id=run.id[:10], head=s.label, prev=info["same"],
                                       next="\n\nStill owed:\n- " + left if left else " Call preview_pr.")
    if not info:
        from .notes import CLIENT
        checks, client = rt.store.checks(), re.sub(r"\s+\S*\d\S*$", "", CLIENT)  # the agent: its name without the version
        ids, earlier, moved, prior, places, guards, unasked, touched, changes = discover(rt, run)
        info = {"settings": touched, "setting_changes": changes, "ids": ids, "places": places, "unasked": unasked, "lessons": guards,
                "screen_files": screen_paths(places, s.files), "point_outcomes": True,
                "earlier": earlier, "moved": moved, "started": rt.now(), "size": size(rt.root, s),
                "off": [k for k in c.CHECKS if k in checks.off], "client": client,
                "os": " ".join((platform.system(), platform.release(), platform.machine())), "version": __version__,
                # An earlier round of this work ran tests: this round is asked to run them again after its changes.
                "tested": any(st.kind == "tests" for i in rt.store.items(run.id, kind="review") for st in i.data.steps)}
        if "checklist" not in info["off"]:
            info["smaller"] = list(islice(smaller(rt, s, info["size"]), 3))
            for n, h in enumerate(info["smaller"], 1):
                ids[f"T{n}"] = [hint(h), f"Question not answered: T{n}", ""]
        if "security" not in info["off"] and checks.declines().get(client) == "off":
            info["off"].append("security")  # this agent declined it twice (notes.declined)
            info["declined"] = True
        prior = None if moved else prior
        if last:  # a later round: the second look reads the files changed since the last round one read
            info["delta"] = {"since": number(rt.store, last), "files": changed, "run": (prior or last).id, "from": last.id}
    # Fresh agents read the change through this command; env files stay out of it at any depth.
    rev, private = s.base_sha + "...HEAD" if s.mode == "committed" else s.merge_base, " ':(exclude,glob,icase)**/.env*'"
    delta = info.get("delta") or {"files": []}
    diff = f"git diff {rev} -- .{private}"
    # A clean prior snapshot has a Git tree. Otherwise compare just the affected files against the PR base.
    previous = rt.store.run(delta["from"]).scope if delta["files"] else None
    start = previous.head + (" HEAD" if s.mode == "committed" else "") if previous and not previous.dirty else rev
    edits = f"git diff {start} -- " + " ".join(map(shlex.quote, delta["files"])) + private
    if s.mode == "working":
        for row in scope._status(rt.root).split(b"\0"):
            if row.startswith(b"?? ") and scope._safe(path := row[3:].decode(errors="replace")):
                diff += "; git diff --no-index -- /dev/null " + shlex.quote(path)
                edits += ("; git diff --no-index -- /dev/null " + shlex.quote(path)) * (path in delta["files"])
    found, gone = repos.linked(s.project)
    listed = len(info["places"])
    deployment.refresh(rt, run, info, runtime_items)
    from .context import runtime_lines
    runtime_text = "".join("\n" + line for line in runtime_lines(rt, runtime_items, found))
    changed_paths = {f.path for f in s.files}
    expected = [i for i in latest if i.data.expectation and facts.paths(i.data) & changed_paths]
    load = "\nDoes this change alter any of these expectations under load?" if expected else ""
    for i in sorted(expected, key=lambda i: i.at, reverse=True)[:3]:
        load += "\n" + clip(" ".join(facts.expectation(i).split()), 160)
    elsewhere = repos.line(found)
    extra = [elsewhere, gone and "Linked checkouts not found, left out: " + ", ".join(gone) + ".",
             found and "If this change uses, or is used by, another repository of the project, say how in note `connects`: each"
             " {repo, how, where}: its folder name, one plain sentence, the path:line here."]
    off = info.get("off", [])
    if info.get("declined"):
        extra.append(f"The security look is not handed to {info['client']}, which declined it twice (`codecop checks --on security`"
                     " hands it out again).")
    if project := [k for k in off if not (k == "security" and info.get("declined"))]:
        extra.append("Switched off for this project (codecop checks), not started or answered: " + ", ".join(c.CHECKS[k] for k in project) + ".")
    ask = repos.ask(s.project)
    if ask:
        extra.append("If the developer is available, first ask about other repositories (a frontend, a service calling or"
                     " called by it); send note `link` alone with their paths, then review again.")
    kinds, reasons, needs, parts = tags(rt.store)
    # Part names, the ones earlier reviews gave these files first: the main hand-out and the business-rules reader share them.
    near = rt.store.named({f.path for f in s.files})
    parts = "; ".join(filter(None, ("named before for these files: " + ", ".join(near) if near else "",
                                    "other names in this project: " + ", ".join(p for p in parts if p not in near) if set(parts) - set(near) else "")))
    parts = f" ({parts})" if parts else ""
    for existing in (info.get("folder"), None):
        try:
            if existing:
                folder = Path(existing)
                if folder.is_symlink() or not folder.is_dir():
                    continue
            else:
                temp = Path(tempfile.gettempdir()).resolve()
                if temp.is_relative_to(rt.root):
                    raise ValueError("Set TMPDIR outside the checkout.")
                folder = Path(tempfile.mkdtemp(prefix="codecop-", dir=temp))
            (folder / "proofs").mkdir(exist_ok=True)
            if not existing and delta.get("from") and (old := Path(rt.store.handout(delta["from"])["folder"]) / "proofs").is_dir():
                shutil.copytree(old, folder / "proofs", dirs_exist_ok=True)  # the proof files carried answers cite
            others = "\n" + elsewhere if elsewhere else ""
            lessons = "".join(f"\n- {line}" for line in info.get("lessons", []))
            lessons = "\n\nRules this team learned in earlier reviews; check the change against each:" + lessons if lessons else ""
            for template, name in (("delta" if delta["files"] else "brief", "brief"), ("missing", "missing-brief"), ("rules", "rules-brief"),
                                   ("breaks", "break-brief"), ("security", "security-brief"), ("screens", "screens-brief"),
                                   ("decisions", "decisions-brief")):
                if template == "decisions" and "decisions" in off:
                    continue
                # Rules, developer decisions and security entry points are complete inventories when replaced.
                focus = delta["files"] and template in ("missing", "breaks", "screens")
                text = (DATA / f"{template}.txt").read_text().format(folder=folder, diff=edits if focus else diff, edits=edits, others=others, lessons=lessons, parts=parts,
                                                                     runtime=runtime_text, load=load)
                if template not in ("rules", "decisions"):
                    if focus or template == "delta":
                        text = HEADINGS["focus"] + "\n" + text
                    text += ("\nSeparate unrelated existing issues you notice. Do not expand the task to fix them."
                             " For each material behaviour risk in scope, append to that same point line"
                             " `| Verify: <action and observable expected result, including when to check>`."
                             " For a disputed visibility transition in a Playwright UI, you can also append"
                             " `| UI: dialog=hidden panel=visible` using short lowercase aliases for the actual controls."
                             " Use hidden for disappearance, appears for appearance, visible for final visibility."
                             " Do not use UI for timing, content or usability claims."
                             " Specify what would disprove the concern. Optionally add `| Suggest: <possible fix>`."
                             " Leave minor suggestions and questions settled by reading code unmarked.\n")
                home.save_text(folder / f"{name}.md", text)
            if delta["files"]:  # what the second look checks the edits against
                rows = rt.store.current_items(delta["run"])
                home.save_text(folder / "review-before.md", reports(rows).get("review") or "No review text was handed in.\n")
                home.save_text(folder / "answered.md", answered(rows, rt.store.handout(delta["run"])))
            # The developer's words, for the decisions look: in this folder only, never proof, never sent.
            messages, count = said(rt.root, s.branch) if "decisions" not in off else ([], 0)
            info["said"] = {"messages": len(messages), "session": messages[-1].get("session", "") if messages else ""}
            info["said_latest"] = c.digest(messages[-1]) if messages else ""  # a later round's decisions look carries while it is the same
            if messages:
                home.save_text(folder / "messages.md", "\n\n".join(
                    ["# The developer's messages on this work, as CodeCop recorded them, oldest first"]
                    + [f"[{count - len(messages)} older messages left out]"] * (count > len(messages))
                    + [f"## {n} · {m.get('at', '')}" + f" · on {m.get('branch') or 'no branch'}, before this branch" * (m.get("branch") != s.branch)
                       + f"\n\n{m['text']}" for n, m in enumerate(messages, 1)]) + "\n")
            else:
                (folder / "messages.md").unlink(missing_ok=True)
            info["folder"] = str(folder)
            break
        except OSError:
            if not existing:
                raise ValueError("Set TMPDIR to a writable directory outside the checkout.")
    carried = carry(rt, run, prior, folder, info) if prior else {}
    if carried.get("skipped"):  # the looks skipped in earlier rounds: the second look may still name one this round
        skip_brief(folder, json.loads(carried["skipped"][0].data.text))
    if prior and (links := [i for i in rt.store.current_items(prior.id) if i.kind == "connection"]):  # kept until sent anew
        carried["connects"] = [c.make_item(run, i.operation, (), rt.by, rt.now(), i.data) for i in links]
    for field in ("pitch", "look_here"):  # for the pull request text: kept until sent anew
        if prior and (sent := next((i for i in rt.store.current_items(prior.id) if i.kind == "report" and i.data.field == field), None)):
            carried[field] = [c.make_item(run, sent.operation, (), rt.by, rt.now(), sent.data)]
    if prior and (shot := next((i for i in rt.store.current_items(prior.id) if i.kind == "report" and i.data.field == "screens"), None)):
        carried["screens"] = [c.make_item(run, shot.operation, (), rt.by, rt.now(),  # kept until the agent sends screens anew
                                          c.Report("screens", taken(rt.store, prior, run, shot.data.text), shot.data.blobs))]
    runtime, missing = rt.store.issue(run.id, info, scope.fingerprint(rt.root), ask_runtime=not runtime_items)
    if runtime:
        extra.append("Asked once for this repository: how does it run for real users? Note it as `facts` (dimension `runtime`) with subjects `where it runs`, `machines`, `storage`, `migrations and jobs`. Cite file:line where a file says it; ask the developer the rest, such as which branch or values file is live.")
    if missing:
        extra.append('In note `descriptions`, give one plain line on what each controls: '
                     + json.dumps(dict.fromkeys(missing, "…"), ensure_ascii=False))
    if carried:
        rt.store.save(run.id, carried)
    blocks = "".join(f"  {p[5]} (advisory, plain text)  {p[2]}\n" for p in info["places"][listed:])
    for group in ("DREP", "L", "F"):
        lines = [f"  {k}  {v[0]}" for k, v in info["ids"].items() if k[0] in group and v[1]]
        if group == "DREP":  # what each other kind of place needs, once per kind, and what was listed but not asked
            lines += ["In note: " + shape([k for k, v in info["ids"].items() if k[0] in group and v[1]])] * bool(lines)
            kind = {p[5]: p[0] for p in info.get("places", ()) if p[5][:1] == "P" and p[0] != "deployment"}
            lines += [HEADINGS["ask"].get(k) or f"{k.capitalize()}: what you checked and the run that shows it."
                      for k in dict.fromkeys(kind[key] for key in info["ids"] if key in kind)]
            if lines and info.get("unasked"):
                lines.append("Listed, not asked: " + "; ".join(", ".join(f"{k} {n}" for k, n in found.items()) + f" ({why})"
                                                              for why, found in info["unasked"].items()) + ".")
        if lines:
            blocks += "\n".join([HEADINGS[group], *lines]) + "\n\n"
    earlier = info.get("earlier", {})
    if listed := "; ".join(f"{k} {e[1].replace('pre_existing', 'existing')}" + "".join(f" ({t})" for t in e[2:])
                           for k, e in earlier.items() if info.get("moved") or e[1] != "open"):
        blocks += HEADINGS["moved" if info.get("moved") else "settled"].format(listed) + "\n\n"
    prompts = json.loads((DATA / "scenarios.json").read_text())
    if hints := [f"{k}. {v[0]}" for k, v in info["ids"].items() if k.startswith("T")]:
        blocks += HEADINGS["smaller"].format("\n".join(hints)) + "\n\n"
    questions = "\n".join(f"Q{n}. {q}" for n, q in enumerate(prompts, 1)) if "checklist" not in off else "None: CodeCop's checklist is switched off."
    # The starting looks: the agent starts those the change gives a reason for and names the others in `skipped`.
    sizes = [n for n in (info.get("size") or {}).values() if n]
    listed_kinds = Counter(p[0] for p in info.get("places", ()) if p[0])
    # Said in a review's first round only; it never blocks and never changes the verdict.
    first = not any(r.id != run.id and rt.store.handout(r.id) for r in rt.store.lineage(run.id))
    if first and (listed_kinds.keys() & {"query", "background work"} or "breaks" not in off):
        extra.append("Where this change alters how much work runs per request, per run or per deployed copy, note the before and after as `facts`"
                     " with dimension `expectation`: subject the function, route or query, value in plain words with counts (e.g. 1 query per item,"
                     " was 1 per page; runs in each of 3 copies), basis the path:line of each number, `proof` (proofs/NAME) if you measured it."
                     " Skip it when nothing changed.")
    lessons_n = sum(k[0] == "L" for k in info.get("ids", {}))  # every lesson asked below, not only the security ones
    lines_n = sum(map(sum, sizes))
    saw = (f"CodeCop saw: {lines_n} changed line{'s' * (lines_n != 1)} in {len(s.files)} file{'s' * (len(s.files) != 1)}; its patterns listed "
           + (", ".join(f"{kind} {n}" for kind, n in listed_kinds.most_common()) or "no place of a kind it asks about")
           + f"; {lessons_n or 'no'} lesson{'s' * (lessons_n != 1)} in force for these files.")
    if files := screen_files(info):
        extra.append(f"Screenshots of the changed screens ({files}) are part of this review. Open each changed state in a browser"
                     " using the project's dev server, a browser test with mocked data or a story showing the real component."
                     " Save PNGs in proofs/, pair before/after when possible, link visible rules with marks[].change and start the screens look. Only if no browser can run"
                     " here (why `no_tool`) or nothing visible changed (why `unchanged`), add a `not_checked` entry whose `what`"
                     " starts with `Screens` and says why in plain words.\n")
    looks = "\n".join(f"- {k} ({brief}): {HEADINGS['looks'][k]}" for k, brief in
                      (("missing", "missing-brief.md"), ("rules", "rules-brief.md"), ("breaks", "break-brief.md"), ("security", "security-brief.md"))
                      if k not in off)
    decisions_carried = "decisions_look" in info.get("files", {}).get("carried", {})
    decisions = "." if "decisions" in off else ". " + HEADINGS["decisions_carried"] if decisions_carried else HEADINGS["decisions_choice"]
    runs = rt.store.lineage(run.id)
    n = 1 + sum(any(i.kind == "review" for i in rt.store.current_items(r.id)) for r in runs[:[r.id for r in runs].index(run.id)])
    second = "" if "second_look" in off else (
        "A fresh second look is required. As soon as review.md and its proof are ready, start a separate agent "
        "with only brief.md. Continue your checks while it works. Collect second-look.md before finishing.\n")
    text = (DATA / "review.txt").read_text().format(second=second, id=run.id[:10], n=len(s.files), base=s.base_sha[:10],
        head=s.label, folder=shlex.quote(str(folder)), demo=(DATA / "demo.mjs").as_uri(), questions=questions, blocks=blocks.removesuffix("\n"),
        kinds=", ".join(kinds), reasons=", ".join(reasons),
        parts=parts, needs=f" ({', '.join(needs)})" * bool(needs), start=HEADINGS["carried"] if info.get("files", {}).get("carried") else HEADINGS["start"].format(looks=looks, saw=saw) + ("\n" + HEADINGS["declines"]) * ("security" not in off), decisions=decisions,
        delta=HEADINGS["delta"].format(prev=delta.get("since"), files=", ".join(delta["files"][:10]) + f" (+{len(delta['files']) - 10})" * (len(delta["files"]) > 10)) * bool(delta["files"]),
        repos="".join(line + "\n" for line in extra if line),
        again="; one from the last review only through its F id in `from`" * bool(info.get("earlier")),
        decided=HEADINGS["decided"] * ("decisions" not in off), heard=HEADINGS["heard"] * ("decisions" not in off)).rstrip()
    if off:  # a look switched off is not handed out: its command goes, and the count of starting looks with it
        files = [FILES.get(k) or LOOKS.get(k) for k in off]
        text = "\n".join(line for line in text.splitlines() if not any(f"/{f} " in line for f in files if f))
        if "decisions" in off:
            text = text.replace(", U1… decisions-look.md", "")
    if decisions_carried:  # not started again: its command goes
        text = "\n".join(line for line in text.splitlines() if "/decisions-look.md " not in line)
    # What earlier rounds still owe, first: a round handed out and never noted, places answered without part or name.
    last = next((r for r in reversed(runs[:[r.id for r in runs].index(run.id)]) if rt.store.handout(r.id)), None)
    owed = []
    if last and not any(i.kind == "review" for i in rt.store.current_items(last.id)):
        owed.append(f"Review {last.id[:10]} was handed out and never noted: put what its looks found and you fixed into"
                    " this round's note (findings, state fixed, with proof), and call note before each next review.")
    if left := incomplete(rt.store, info, rt.store.current_items(run.id)):
        owed.append(left)
    if owed:
        head, _, rest = text.partition("\n")
        text = head + "\n\nStill owed:\n" + "\n".join("- " + line for line in owed) + "\n" + rest
    # From the third round of the same work on, one sentence to wrap up (nothing enforced).
    if n >= 3 and delta["files"]:
        head, _, rest = text.partition("\n")
        text = head + "\n\n" + HEADINGS["wrap"].format(n=n) + "\n" + rest
    if ask:
        repos.asked(s.project)
    return text
