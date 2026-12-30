"""The pull request's figures: a count over the latest round's Finding items, the fresh agents' points over the rounds,
and the places the change touched."""
import json
import re
from collections import Counter

from .contracts import ASPECTS

STATES = ("open", "fixed", "pre_existing", "mistake")
IMPACTS = ("wrong_result", "slow_or_down", "data_loss", "security", "cost", "user_confusion", "upkeep")
SCREEN = ("contradiction", "cannot_go_on", "missing_state")  # which of the screens look's three questions a problem answers
PROOF = r"proofs/([\w.-]*\w)"  # a proof file an answer names
HOW = ("proof", "answered", "not_checked")


LOOKS = {"M": "missing anywhere else", "B": "break look", "A": "security look", "S": "second look", "V": "screens look",
         "U": "decisions look"}


def blocking(impact, blocker=None):
    """Unclassified findings need triage before handoff."""
    return blocker if type(blocker) is bool else impact not in ("user_confusion", "upkeep")


def raised(item, earlier):
    """Whether CodeCop's questions, patterns or fresh agents raised a finding, not its author alone: a finding named
    only by F ids is the earlier one it continues."""
    while item:
        named = [k for k in item.data.sources if not re.fullmatch(r"F\d+", k)]
        if named or not item.data.sources:
            return any(k != "own" for k in named)
        item = earlier.get(item.corrects)
    return False


def figures(items, history=None):
    """items: one round's current items; history: every record of the work (default: items). A fix counts as fixed
    only with a captured proof file. Fresh agents' points count in each round where that look ran, not where it was
    carried over."""
    history = items if history is None else history
    earlier = {i.id: i for i in history}
    state, points, mine, was = Counter(), Counter(), 0, 0
    for i in items:
        if i.kind == "finding":
            said = i.data.state == "fixed" and not any(not b.tracked for b in i.data.blobs)
            state["fixed, agent's word" if said else i.data.state] += 1
            was += bool(i.data.existing)
            mine += i.data.state in ("open", "fixed") and not raised(i, earlier)
    # A point counts in the round its look ran; a later round that carries the look (same content, or looks kept) can
    # still answer it there.
    last, counted = {}, {}
    for run, review in {i.run_id: i.data for i in history if i.kind == "review"}.items():  # each round's latest
        how = dict(review.agents)
        points.update(rounds=int("ran" in how.values()))
        last.update((name, run) for name, way in how.items() if way == "ran")
        for key, answered, named in review.points:
            if how.get(look := LOOKS.get(key[:1])) in ("ran", "carried") and look in last:
                before = counted.get((last[look], key), (False, False))
                counted[last[look], key] = (answered or before[0], bool(named) or before[1])
    for answered, named in counted.values():
        points.update(raised=1, answered=int(answered), findings=int(named))
    return {"state": dict(state), "mine": mine, "existing_fixed": was,
            "points": {k: points[k] for k in ("raised", "answered", "findings", "rounds")}}


def line(fig):
    s, p = fig["state"], fig["points"]
    if not s and not p["raised"]:
        return ""
    fixed, said, left = s.get("fixed", 0), s.get("fixed, agent's word", 0), s.get("open", 0)
    count = fixed + said + left
    text = f"Found before this pull request, as of the latest review round: {count} problem{'s' * (count != 1)}"
    text += f", {count - fig['mine']} of them raised by CodeCop's questions or fresh agents" * bool(count)
    text += f"; {fixed} fixed with evidence" + f", {said} fixed (agent's word)" * bool(said) + f", {left} open"
    if was := fig.get("existing_fixed"):
        text += f"; {was} of the fixed {'was' if was == 1 else 'were'} in the code before this change"
    if s.get("pre_existing"):
        text += f"; {s['pre_existing']} existing, not fixed here"
    if s.get("mistake"):
        text += f"; {s['mistake']} set aside by the author as not a problem"
    if p["raised"]:
        text += (f". Fresh agents raised {p['raised']} point{'s' * (p['raised'] != 1)} over {p['rounds']} round{'s' * (p['rounds'] != 1)}:"
                 f" {p['answered']} answered, {p['findings']} led to findings")
    return text + "."


def kept(blobs, answers):
    """The proof files an answer still names."""
    named = {name for text in answers.values() for name in re.findall(PROOF, text)}
    return [b for b in blobs if b.name in named]


def ways(text):
    """The security look's `Entry points:` lines as W1, W2…: (path:line or "", the line)."""
    lines = text.splitlines() if isinstance(text, str) else []
    heads = [n for n, line in enumerate(lines) if re.fullmatch(r"[#*\s]*Entry points:[*\s]*", line)]
    found = {}
    for line in lines[heads[-1] + 1:] if heads else ():
        if re.fullmatch(r"[#*\s]*(?:Guards|Points):[*\s]*", line):
            break
        item = line.strip()[2:].strip() if line.strip().startswith("- ") else ""
        if item and item.lower().rstrip(".") not in ("none", "nothing"):
            where = re.search(r"[\w./@-]+:[1-9]\d*", item)
            found[f"W{len(found) + 1}"] = (where[0] if where else "", item)
    return found


def close(a, b):
    """Two path:line places in one file within 3 lines."""
    return a.rpartition(":")[0] == b.rpartition(":")[0] and abs(int(a.rpartition(":")[2]) - int(b.rpartition(":")[2])) <= 3


def folded(places, entries):
    """The ways in that are a route or permission place CodeCop asked about, within 3 lines: {W id: that place's id}.
    Such a place is asked and counted once, under its own id; an answer under the W id counts for it."""
    found = {}
    for key, (where, _) in entries.items():
        for p in places:
            if where and p[5] and p[0] in ("route", "permission") and close(p[1], where):
                found[key] = p[5]
                break
    return found


def places(info, rows):
    return _places(info, rows)[0]


def added(info, rows):
    """The path:line answers that answer no place CodeCop listed: places the agent added itself."""
    return _places(info, rows)[1]


def _places(info, rows):
    """Each place on the changed lines (the handout's places, then the ways in the security look named as W ids, then
    those only the agent's answers name) with how it was checked: proof (its answer names a kept proofs/ file),
    not_checked (its answer begins so), answered (any other answer) or "" (none). An answer counts under its id or a
    path:line within 3 lines, as for the gaps. An unasked pattern place within 3 lines of a way in is that way in; a way
    in at an asked route or permission is that place (folded)."""
    report = next((i.data for i in rows if i.kind == "report" and i.data.field == "answers"), None)
    answers = json.loads(report.text) if report else {}
    named = next((json.loads(i.data.text) for i in rows if i.kind == "report" and i.data.field == "named"), {})
    proofs = {b.name for b in report.blobs} if report else set()
    cited = [k for k in answers if re.fullmatch(r".+:[1-9]\d*", k)]
    security = next((json.loads(i.data.text) for i in rows if i.kind == "report" and i.data.field == "security"), "")
    entries = ways(security)
    same = folded(info.get("places", []), entries)
    listed = [p for p in info.get("places", []) if p[5] or not any(w and close(p[1], w) for w, _ in entries.values())]
    listed += [["way in", where, line[:160], "", False, key] for key, (where, line) in entries.items() if key not in same]
    used = set()

    def near(wheres):
        """The cited path:line key answering a place within 3 lines."""
        for key in cited:
            path, _, n = key.rpartition(":")
            if any(where.rpartition(":")[0] == path and abs(int(where.rpartition(":")[2]) - int(n)) <= 3 for where in wheres):
                used.add(key)
                return key
        return None

    def how(text):
        if text is None:
            return ""
        if text.lstrip().lower().startswith("not checked"):
            return "not_checked"
        return "proof" if set(re.findall(PROOF, text)) & proofs else "answered"
    src = {}  # each id's answer key: the id, a cited path:line near it, or a way in folded into it
    for key in dict.fromkeys(p[5] for p in listed if p[5]):
        src[key] = key if key in answers else near([p[1] for p in listed if p[5] == key and p[1]]) or next(
            (w for w, k in same.items() if k == key and w in answers), None)
    # A place listed but not asked takes the part and name of an answered place on the same line.
    beside = {where: named[src[key]] for _, where, _, _, _, key in listed if key and src.get(key) in named}
    found = []
    for aspect, where, line, name, new, key in listed:
        s = src[key] if key else near([where])
        text, label = answers.get(s), named.get(s) or (beside.get(where, {}) if not key else {})
        # name: what a person calls it, as the agent said; else the name the patterns read in the code. part: the agent's.
        # The kind is CodeCop's, unless the agent's answer gave another of CodeCop's kinds for it.
        kind = (named.get(s) or {}).get("kind") if aspect != "deployment" else None
        found.append(dict(aspect=kind if kind in ASPECTS else aspect, where=where, line=line, name=label.get("name") or name, part=label.get("part", ""), new=new,
                          id=key, how=how(text), answer=(text or "")[:500]))
    extra = [k for k in cited if k not in used]  # its kind is the agent's word, as the aspect of a listed place is CodeCop's
    found += [dict(aspect=named.get(k, {}).get("kind", ""), where=k, line="", name=named.get(k, {}).get("name", ""),
                   part=named.get(k, {}).get("part", ""), new=False, id="", how=how(answers[k]), answer=answers[k][:500]) for k in extra]
    return found, extra


def coverage(found):
    """Per aspect: places listed, those asked about and how the asked ones were checked, and unasked ones the agent
    answered ("added"; a place CodeCop did not list at all, under the kind the agent gave, is added and not listed)."""
    counts = {}
    for p in found:
        c = counts.setdefault(p["aspect"], dict.fromkeys(("listed", "asked", *HOW, "added"), 0))
        c["listed"] += bool(p["id"] or p["line"])
        if p["id"]:
            c["asked"] += 1
            if p["how"]:
                c[p["how"]] += 1
        else:
            c["added"] += bool(p["how"])
    return counts


def coverage_line(counts):
    asked = {a: c["asked"] for a, c in counts.items() if c["asked"]}
    total, added = sum(asked.values()), sum(c["added"] for c in counts.values())
    others = ", ".join(f"{a} {c['listed'] - c['asked']}" for a, c in counts.items() if a and c["listed"] > c["asked"])
    text = f"Places added by the agent {added}." if added else ""
    if total:
        done = {how: sum(c[how] for c in counts.values()) for how in HOW}
        left = total - sum(done.values())
        text = (f"Places asked about on the changed lines {total} (" + ", ".join(f"{a} {n}" for a, n in asked.items()) +
                f"): {done['proof']} answered with proof, {done['answered']} answered without proof, {done['not_checked']} not checked"
                + f", {left} not answered" * bool(left) + f"; {added} added by the agent" * bool(added) + ".")
    if others:
        text += " Also touched, not asked: " * bool(text) + "Touched on the changed lines, not asked about: " * (not text) + others + "."
    return text.strip()
