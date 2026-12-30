"""One partial update. Preserve omitted fields and report individual skips."""
import json
import re
from dataclasses import replace
from datetime import datetime
from time import time_ns
from pathlib import Path
from subprocess import CalledProcessError

from . import contracts as c, evidence, facts, home, learning, repos, scope
from .history import check as rests_on_history
from .value import IMPACTS, PROOF, SCREEN, STATES, added as own, blocking, folded, kept as proven, ways
from .review import DATA, LOOKS, PLACE, clip, reports, screen_files, skip_brief, tags

# One letter per fresh agent for its points; Q (questions), T (smaller), D, R, E, P, L, F, C and W (the security look's ways in) are taken.
AGENTS = {"missing": ("M", "missing anywhere else", "missing.md"), "breaks": ("B", "break look", "breaks.md"),
          "security": ("A", "security look", "security.md"),
          "second_look": ("S", "second look", "second-look.md"), "screen_look": ("V", "screens look", "screen-look.md"),
          "decisions_look": ("U", "decisions look", "decisions-look.md")}
CLIENT = ""  # The MCP client's name and version from initialize.
QUESTIONS = len(json.loads((DATA / "scenarios.json").read_text()))
FIELDS = "findings not_checked answers review second_look review_file second_look_file second_look_unavailable learnings facts changes screens text steps decisions assumptions connects skipped pitch look_here descriptions demo".split()
CHOSEN = ("missing", "rules", "breaks", "security", "decisions")  # the looks the author starts only when the change gives a reason
OUTCOMES = ("done", "blocked", "gave_up")
DECIDED = ("followed", "partly", "not_followed", "not_about")  # not_about: a message not about this change
PRIVATE = ("messages.md", "decisions-look.md", "history.md")  # the developer's and reviewers' words: never proof, never sent
SECRET_NAME = "a name like a secret file (.env, *key.txt, *secret*) is never read: rename it"


def places(info, data):
    answers = data.get("answers", {})
    # A way in at an asked route or permission is that place: its answer under the W id counts for the place.
    answers = {k: answers[w] for w, k in folded(info.get("places", []), ways(data.get("security"))).items() if w in answers} | answers
    lines = {k: v for k, v in answers.items() if ":" in k}
    missing = []
    for key, (_, gap, where) in info["ids"].items():
        if not gap:  # Advisory deployment places never enter still_open.
            continue
        if where:
            if key in answers:
                lines[where if where not in lines else key] = answers[key]
                continue
            path, n = where.rsplit(":", 1)
            if any(f"{path}:{i}" in answers for i in range(int(n)-3, int(n)+4)):
                continue
        if key not in answers:
            missing.append(key)
    return missing, lines


def points(data):
    """Each fresh answer's `- ` lines under its last Points: line, as M1, S1, V1… in order."""
    found = {}
    for field, (letter, name, file) in AGENTS.items():
        text = data.get(field)
        if not isinstance(text, str) or not text.strip():
            continue
        lines = text.splitlines()
        heads = [n for n, line in enumerate(lines) if re.fullmatch(r"[#*\s]*Points:[*\s]*", line)]
        items = [line.strip()[2:].strip() for line in lines[heads[-1] + 1:] if line.strip().startswith("- ")] if heads else []
        items = [i for i in items if i.lower().rstrip(".") not in ("none", "nothing")] if items else [f"{file} ends without a Points: list"]
        if letter == "U":  # a point reaches the pull request and the console; the developer's quoted words stay in the file
            items = [re.sub(r'"[^"\n]*"|“[^”\n]*”', "“…”", i) for i in items]
        found.update((f"{letter}{n}", (name, item)) for n, item in enumerate(items, 1))
    return found


def verification(data):
    """Only a reviewer can request a run. Ordinary suggestions and decisions keep their usual answers."""
    return {k for k, (_, point) in points(data).items()
            if not k.startswith("U") and re.search(r"\|\s*(?:verify|ui)\s*:", point, re.I)}


def assessed(items, info, *, dismissed=None):
    """A finding is itself a response to a reviewer point. Never credit a previous report's reused point id."""
    data = reports(items)
    checks = verification(data)
    for key in checks:
        data.get("answers", {}).pop(key, None)  # prose alone cannot settle a requested run
    copied = set(info.get("files", {}).get("copied_findings", ()))
    issued = {AGENTS[i.data.field][0]: i.at for i in items if i.kind == "report" and i.data.field in AGENTS}
    for i in items:
        if i.kind != "finding" or (i.data.state == "mistake" and finding_gap(i.data)):
            continue
        if i.id in copied:
            continue  # old point ids belong to another version
        for key in i.data.sources:
            if key[:1] in issued and i.at >= issued[key[:1]] and not key.startswith("U"):
                f = i.data
                if key in checks:
                    if f.state == "open":
                        if not explained(f.reason):
                            continue
                    elif not (explained(f.detail) and any(b.bytes and not b.tracked for b in f.blobs)):
                        continue
                    # A single finding may settle several points. Keep the same freshness and proof checks for PRs.
                    if dismissed is not None and f.state == "mistake" and not f.missing:
                        dismissed[i.id] = f
                data.setdefault("answers", {}).setdefault(key, f"Finding ({f.state}): {f.title}")
    return data


def skipped_looks(data, stamps):
    """The looks the author chose not to start, by name, each with its why: named in note `skipped`, answer not in."""
    arrived = dict(fresh(data, stamps))
    return {c.CHECKS[k]: why for k, why in (data.get("skipped") or {}).items() if not arrived.get(c.CHECKS[k])}


def _pitch(raw):
    """note `pitch`: one sentence of at most 140 characters, or an error that names the shape."""
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 140 or "\n" in raw.strip():
        raise ValueError("Nothing stored: pitch is one sentence of at most 140 characters, in the words of the people who"
                         " use the product, on what changes for them.")
    return raw.strip()


def _look_here(raw):
    """note `look_here`: up to three {where: path:line, why: at most 80 characters}, or an error that names the shape."""
    entries = _list(raw)
    if not entries or len(entries) > 3 or not all(
            isinstance(e, dict) and isinstance(e.get("where"), str) and re.fullmatch(r"\S.*:[1-9]\d*", e["where"].strip())
            and isinstance(e.get("why"), str) and 0 < len(e["why"].strip()) <= 80 for e in entries):
        raise ValueError('Nothing stored: look_here is up to three [{"where": "path:line", "why": "at most 80 characters"}],'
                         " the places where a reviewer's attention matters most.")
    return [{"where": e["where"].strip(), "why": e["why"].strip()} for e in entries]


def declined(store, info, why, answered, notices):
    """The security look per agent (the MCP client's name): an agent whose own rules do not let it run the look begins
    its why with `declined`. Declined twice, the look is no longer handed to that agent and the developer is told; a
    review in which the look answered clears a single decline. One step for a review round, none for a decline that
    review.carry brought along."""
    stamps, client, no = info["files"], info.get("client"), why.lower().startswith("declined")
    if not client or "security" in info.get("off", ()) or "declined" in stamps or not (no or answered):
        return
    checks = store.checks()
    states = checks.declines()
    was = states.get(client, "")
    stamps["declined"] = states[client] = ("off" if was else "1") if no else ""
    if states[client] != was:
        store.save_checks(c.Checks(checks.off, tuple(f"{k}={v}" for k, v in states.items() if v)))
        if states[client] == "off":
            notices.append(f"CodeCop no longer hands {client} the security look: declined twice. Tell the developer, and that"
                           " `codecop checks --on security` hands it out again.")


def _skipped(raw, off, notices):
    shape = 'skipped is {"look": "why"} or [{"look": "…", "why": "…"}], each look one of ' + ", ".join(CHOSEN)
    entries = raw.items() if isinstance(raw, dict) else [(e.get("look"), e.get("why")) if isinstance(e, dict) else (None, None)
                                                          for e in _list(raw)]
    out = {}
    for look, why in entries:
        if isinstance(look, str) and look in c.CHECKS and look != "checklist" and (look in off or look not in (*CHOSEN, "second_look")):
            notices.append(f"{look} is switched off for this project: nothing to skip" if look in off
                           else f"{look} is not a look `skipped` can name: ignored")
            continue
        if look == "second_look":
            raise ValueError("The second look is required for each changed version. Start a fresh agent with brief.md.")
        if look not in CHOSEN or not isinstance(why, str) or not explained(why):
            raise ValueError(f"Nothing stored: {shape}. Give a concrete reason for each skipped look.")
        out[look] = " ".join(why.split())[:200]
    return out


def _lesson(obj, working=False):
    seen = obj.get("seen")
    if seen is not None and not (isinstance(seen, list) and seen and all(type(n) is int and n > 0 for n in seen)):
        raise ValueError("seen is a list of pull request numbers from history.md, e.g. [412, 538]")
    fields = {k: tuple(dict.fromkeys(_list(v))) if k in ("globs", "also", "seen") else v
              for k, v in obj.items() if k in c.Learning.__annotations__}
    fields["working"] = True if working and seen is None else None
    return c.Learning(**fields)


def fresh(data, stamps):
    """Each fresh agent and whether its answer arrived. A record from before `rules_read` counts a rule list as before."""
    agents = [("second look", data.get("second_look")), ("missing anywhere else", data.get("missing")),
              ("business rules", stamps.get("rules_read", "rules_from_file" in stamps) or stamps.get("carried_rules_read")), ("break look", data.get("breaks")),
              ("security look", data.get("security")), ("decisions look", data.get("decisions_look"))]
    if data.get("screens"):
        agents.append(("screens look", data.get("screen_look")))
    return [(name, bool(answer)) for name, answer in agents]


def gaps(info, items):
    """Still open: what the round left unanswered, then what the agent said it did not check."""
    return still_open(info, items) + [e["what"] + f" — {e['detail']}" * bool(e["detail"]) + f" ({e['why']})" * bool(e["why"])
                                      for e in unchecked(reports(items))]


def still_open(info, items, *, include_findings=True, summary=False):
    """What the round left unanswered, before the not-checked entries; the console marks a review from this alone."""
    data = assessed(items, info)
    missing = [info["ids"][key][1] for key in places(info, data)[0]]
    answers = data.get("answers", {})
    missing.extend(f"{key} ({name}): {text}" for key, (name, text) in points(data).items() if key not in answers)
    entries = ways(data.get("security"))
    same = folded(info.get("places", []), entries)
    missing.extend(f"{key} (way in): {text}" for key, (_, text) in entries.items() if key not in answers and key not in same)
    missing.extend(required(info, items, include_points=False, include_findings=include_findings, summary=summary))
    missing.extend(f"{name} (file not found)" for i in items if i.kind == "finding" for name in i.data.missing)
    return missing + [fact for fact, _ in tests(info, data, items)]


def explained(text):
    """A disposition by itself supplies no reason. Allow concise causes, including specific tags."""
    words = re.sub(r"[\W_]+", " ", (text or "").casefold()).strip()
    words = re.sub(r"^(?:no change needed|not checked|not tested|skipped|not needed)\b", "", words).strip()
    return words not in {"", "n a", "na", "none", "no", "not applicable", "not needed", "not necessary", "unnecessary", "not required",
                         "no change needed", "not checked", "not tested", "not tried", "skipped", "unchanged", "blocked",
                         "gave up", "not relevant", "out of scope", "deferred", "not a blocker", "non blocker", "declined", "not a problem", "by choice", "i chose not to"}


def finding_gap(f):
    if f.state == "open":
        if blocking(f.impact, f.blocker):
            return "Open blocker: " + f.title
        if not explained(f.reason):
            return "Deferral without a reason: " + f.title
    elif f.state == "fixed" and blocking(f.impact, f.blocker) and not any(b.bytes and not b.tracked for b in f.blobs):
        return "Blocker fix without proof: " + f.title
    elif f.state in ("mistake", "pre_existing") and not (explained(f.reason) or explained(f.detail)):
        return "Missing reason for " + f.state.replace("_", " ") + ": " + f.title
    return ""


def followup(items):
    if any(i.kind == "finding" and finding_gap(i.data) for i in items):
        return ("Fix safe in-scope blockers unless asked for review only. Record unrelated base bugs as pre_existing. Retest, note each fix with proof, then "
                "review the changed code again before handoff. Give a concrete reason for each deferral or dismissal. "
                "If blocked, record what prevents a safe fix and raise only the decision needed.")
    return ""


def required(info, items, *, include_points=True, include_findings=True, summary=False):
    """Evidence still needed for this version. A blocked check is still incomplete."""
    data, off = assessed(items, info), info.get("off", ())
    missing = []
    if include_findings:
        findings = (i.data for i in items if i.kind == "finding")
        missing.extend(f"F{n} {gap}" for n, f in enumerate(findings, 1) if (gap := finding_gap(f)))
    for look, why in skipped_looks(data, info.get("files", {})).items():
        if not explained(why):
            missing.append(f"Skipped {look} without a reason")
    for key, answer in data.get("answers", {}).items():
        if not explained(answer) and (key not in info.get("ids", {}) or info["ids"][key][1]):
            missing.append(f"{key} has no reason")
    for n, entry in enumerate(unchecked(data), 1):
        if not (explained(entry["why"]) or explained(entry["detail"])):
            missing.append(f"Unchecked item {n} has no reason")
    for step in data.get("steps", ()):
        if step.get("outcome") in ("blocked", "gave_up") and not (explained(step.get("blocked_by")) or explained(step.get("error"))):
            missing.append(f"Stopped without a reason: {step['kind']}")
    for n, d in enumerate(data.get("decisions", ()), 1):
        if d["state"] != "followed" and not explained(d.get("missing")):
            missing.append("Unexplained review decision" if summary else f"Decision {n} has no reason")
    if not data.get("review"):
        missing.append("No review text on this version")
    if "second_look" not in off and not data.get("second_look"):
        missing.append("Second look not run on this version")
    changes = [i for i in items if i.kind == "change"]
    if not changes and "rules" not in off and "rules_from_file" not in info.get("files", {}):
        missing.append("No before/after rules recorded")
    screens = data.get("screens", [])
    if "screens" not in off:
        if screens:
            if all(shot.get("side") == "before" for shot in screens):
                missing.append("Capture the changed screen after the change")
            if not data.get("screen_look"):
                missing.append("Screens look not run on these screenshots")
            stale = [s["path"] for s in screens if s.get("changed")]
            bare = [s["path"] for s in screens if not s.get("changed") and s.get("side") != "before" and not s.get("marks")]
            marked = {m.get("change") for shot in screens if shot.get("side") != "before" for m in shot["marks"]}
            parts = {shot.get("component") for shot in screens}
            unlinked = []
            for n, rule in enumerate(changes, 1):
                paths = {r.path for r in rule.data.after_refs}
                visible = paths.intersection(info.get("screen_files", ())) or rule.data.component in parts
                if visible and rule.id not in marked:
                    unlinked.append(n)
            if summary:
                for group, noun, why in ((stale, "screenshot", "out of date"), (bare, "screenshot", "without marks"),
                                         (unlinked, "rule", "without a screenshot link")):
                    if group:
                        missing.append(f"{len(group)} {noun}{'s' if len(group) > 1 else ''} {why}")
            else:
                missing.extend(f"Retake {path} after the changes" for path in stale)
                missing.extend(f"Mark the affected elements in {path}" for path in bare)
                missing.extend(f"Link a screenshot mark to behaviour {n}" for n in unlinked)
        elif (files := screen_files(info)) and not any(
                e["why"] == "unchanged" and re.match(r"screens\b", e["what"].strip(), re.I) for e in unchecked(data)):
            missing.append("No screenshot of the changed screens" + ("" if summary else f" ({files})"))
    if include_points:
        checks = verification(data)
        mandatory = {c.CHECKS[k] for k in ("second_look", "screens") if k not in off}
        for key, (name, point) in points(data).items():
            if key in checks and key not in data.get("answers", {}):
                missing.append(f"{key} needs a finding with observed detail and saved proof, or open with reason: {point}")
            elif name not in mandatory:
                continue
            elif point.endswith(" ends without a Points: list"):
                missing.append(point)
            elif key not in data.get("answers", {}):
                missing.append(f"Answer {name} point {key}")
    return missing


def tests(info, data, items):
    """The latest test run of this review failed, or came before this round's changes (an earlier round ran tests,
    this one none). A failed run clears when this round's latest run passes or is stopped (a blocked step), or a
    finding or not_checked entry names the failing test the step gave as its error. A run missing clears with a
    not_checked entry whose what starts with "Tests". Each as (the fact, for every reader; what the agent can do)."""
    # A round carried over at a new commit (same content) keeps the latest run of the round it carries.
    runs = [s for s in data.get("steps", []) if s.get("kind") == "tests"] or info.get("carried_tests", [])
    last, entries = runs[-1] if runs else {}, unchecked(data)
    if failed := last.get("outcome") == "done" and last.get("failed"):
        error = last.get("error") or ""
        said = [f"{i.data.title} {i.data.detail or ''}" for i in items if i.kind == "finding"] + [f"{e['what']} {e['detail']}" for e in entries]
        if error and any(error in text for text in said):
            return []
        return [(f"The latest test run failed: {failed} failing in {last.get('what') or 'tests'}" + f", first {error}" * bool(error),
                 "For the failing test run: fix and run it again, mark the step blocked when this machine causes it, or name"
                 + (f" {error} in a finding (state pre_existing, the base run as proof, when it fails there too) or a not_checked entry."
                    if error else " the first failing test as the step's error and in a finding or a not_checked entry."))]
    if info.get("tested") and not runs and not any(re.match(r"tests\b", e["what"].strip(), re.I) for e in entries):
        return [("The latest test run came before this round's changes",
                 "For the test run: run it again, or add a not_checked entry whose what starts with Tests and says why not.")]
    return []


def missing_screens(info, data):
    if data.get("screens"):
        return ""
    for entry in unchecked(data):
        match = re.match(r"screens\b(.*)", entry["what"].strip(), re.I | re.S)
        if match and (entry["why"] or entry["detail"].strip() or re.search(r"\w", match[1])):
            return ""
    files = screen_files(info)
    return f"No screenshot of the changed screens ({files})" if files else ""


class Owed(ValueError):
    """A note kept as sent whose entries miss a field CodeCop needs: the call's result is an error that says what to send."""


def _kept(info):
    stamps = info.get("files", {})
    # A starting look kept from the last round, until its file is written anew.
    return {look for look, stamp in stamps.get("carried", {}).items()
            if (path := Path(info["folder"]) / LOOKS[look]).is_file() and path.stat().st_mtime_ns == stamp
            and (look != "rules" or stamps.get("carried_rules_read"))}  # the author's own rule list is no carried look


def owed(store, info, items, sent=None):
    """The entries that miss a field CodeCop needs, as text with the exact note that completes them; "" when none.
    A place's answer needs part and name, and a place the agent added itself (a path:line no listed place has) its
    kind too; every problem (finding) its component (the findings list goes again whole: a note's list replaces it);
    every behaviour change its component (the full list goes again, since
    `changes` replaces it); a screenshot its component and what it shows. With `sent`, check fields only on entries
    that note sent, but always check the whole round for screenshots or a reason."""
    data, missing, send = reports(items), [], {}
    named, given = data.get("named", {}), (sent or {}).get("answers") or {}
    given = given if isinstance(given, dict) else [str(line).partition(":")[0].strip() for line in ([given] if isinstance(given, str) else given)]
    mine = set(own(info, items))
    need = {k: [f for f in ("part", "name", "kind")[:2 + (k in mine)] if f not in named.get(k, {})]
            for k in data.get("answers", {}) if re.fullmatch(PLACE, k) and (sent is None or k in given)
            and (k not in info["ids"] or info["ids"][k][1])}
    if places := {k: fields for k, fields in need.items() if fields}:
        missing += [f"{k} needs {', '.join(fields[:-1]) + ' and ' * (len(fields) > 1) + fields[-1]}" for k, fields in places.items()]
        send["answers"] = {k: {"answer": data["answers"][k]} | {f: named.get(k, {}).get(f, "…") for f in ("part", "name", "kind")[:2 + (k in mine)]}
                           for k in places}
    for k, (_, gap, _) in info["ids"].items():
        if k.startswith("T") and k not in data.get("answers", {}):
            missing.append(gap)
            send.setdefault("answers", {})[k] = "…"
    changes = [i.data for i in items if i.kind == "change" and (sent is None or "changes" in sent)]
    if any(not d.component for d in changes):
        missing += [f"C{n} needs a component" for n, d in enumerate(changes, 1) if not d.component]

        def refs(rs):
            return [f"{r.path}:{r.line}" if r.line else r.path for r in rs]
        send["changes"] = [{"before": d.before, "after": d.after, "after_refs": refs(d.after_refs)}
                           | ({"before_refs": refs(d.before_refs)} if d.before_refs else {}) | {"component": d.component or "…"}
                           for d in changes]
    problems = [i.data.title for i in items if i.kind == "finding" and not i.data.component and i.data.state != "mistake"
                and (sent is None or "findings" in sent)]
    missing += [f'problem "{t}" needs a component' for t in problems]
    shots = [s["path"] for s in (data.get("screens") or []) * (sent is None or "screens" in sent) if not s.get("component") or not s.get("shows")]
    extra = []
    checks = verification(data)
    if info.get("point_outcomes") and not info.get("same"):
        answers = data.get("answers", {})
        sources = {k for i in items if i.kind == "finding" and not carried(store, i) for k in i.data.sources}
        kept = _kept(info)
        current = points({look: data.get(look) for look in AGENTS if look not in kept})
        ids = [k for k in current if k[0] != "U" and k not in checks and k in answers and (sent is None or k in given)
               and k not in sources and not answers[k].lstrip().lower().startswith(("no change needed", "not checked"))]
        if ids:
            count = "1 answer to a reviewer's point names" if len(ids) == 1 else f"{len(ids)} answers to reviewers' points name"
            extra.append(f"{count} no outcome: {', '.join(ids)}. For a point you changed code, tests or docs for, or that"
                         " is still wrong, send your whole findings list again with a finding that names the id in `from`."
                         " Otherwise start its answer"
                         " with `no change needed` (and a quoted line or saved run) or `not checked` (and why).")
    if sent is not None and checks and (pending := checks - assessed(items, info).get("answers", {}).keys()):
        extra.append("Verification outstanding for " + ", ".join(sorted(pending)) +
                     ". Resend findings with from, observed detail and a fresh run in proof (mistake if disproved)."
                     " If unverified, use open with blocker and reason. See Still open.")
    if sent is not None and (gap := missing_screens(info, data)):
        extra.append(gap + ": send them in `screens`, or a `not_checked` entry whose `what` starts with `Screens` and says why"
                     " (why `no_tool` when no browser can run here, `unchanged` when nothing visible changed).")
    if not missing + shots:
        return "\n".join(extra)
    n = len(missing + shots)
    text = f"{n} {'entries miss' if n != 1 else 'entry misses'} a field CodeCop needs: " + "; ".join(missing + [f"screenshot {s} needs component and shows" for s in shots]) + "."
    if send:
        text += "\nSend in note: " + json.dumps(send, ensure_ascii=False)
    if problems:  # findings go again whole, with their proof files: a note's findings list replaces the last one
        text += "\nSend your findings list again as you sent it, with component on " + "; ".join(f'"{t}"' for t in problems) + "."
    if shots:  # screenshots go again with their marks, as you sent them: only you have their paths
        text += "\nSend your screens list again as you sent it, with component and shows on " + ", ".join(shots) + "."
    return "\n".join([text, *extra])


def unchecked(data):
    """The not-checked entries; a store from before tags holds plain lines."""
    return [{"why": "", "detail": "", "needs": "", **e} if isinstance(e, dict) else {"what": e, "why": "", "detail": "", "needs": ""}
            for e in data.get("not_checked", [])]


def _tag(value):
    """A tag as given, "" for none, None when it is not a short lowercase_word."""
    if value in (None, ""):
        return ""
    return value if isinstance(value, str) and len(value) <= 30 and re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", value) else None


def _word(obj, key, limit=60, lower=True):
    """An optional short word or line the agent may add; anything else counts as not given."""
    value = obj.get(key)
    value = " ".join(value.split())[:limit] if isinstance(value, str) else ""
    return value.lower() if lower else value


def _need(obj):
    """The bare service or tool name: a version or condition after it stays out ("mongodb < 6.0" is mongodb)."""
    return re.split(r"\s*(?:[<>=(,;:]|\bv?\d)", _word(obj, "needs"))[0].strip()


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("needs text")
    return value


def _why(exc):
    """A few words on a skipped entry, so the agent can resend it."""
    if isinstance(exc, KeyError):
        return f"needs {exc.args[0]}"
    if isinstance(exc, OSError):
        return exc.args[0] if exc.args and isinstance(exc.args[0], str) else "file not readable"
    return str(exc)[:80] if isinstance(exc, ValueError) and str(exc) else "wrong shape"


def _list(value):
    return value if isinstance(value, list) else [value]


def _read(rt, value, *, measurement=False):
    path = str(rt.root / _text(value)).lstrip("/")
    if not scope._safe(path):
        raise ValueError(SECRET_NAME)
    raw = scope._read("/", path)[1]
    if measurement:
        return bool(raw.strip())  # The agent interprets the measurement. Only check that the file has content.
    if len(raw) > scope.LIMIT:
        raise ValueError("too large")
    return _text(raw.decode())


def _fresh_reports(rt, directory, carried):
    files = {key: (name, file) for key, (_, name, file) in AGENTS.items()}
    files["rules"] = ("business rules", "rules.json")
    for key, (name, file) in files.items():
        path = directory / file
        try:
            if key in carried and path.stat().st_mtime_ns == carried[key]:
                continue
            text = _read(rt, str(path))
            if key == "rules":
                _rules(text)
            yield name, text
        except (OSError, ValueError, RecursionError):
            continue


def waiting(rt, run):
    info = rt.store.handout(run.id)
    if not info or any(i.kind == "review" for i in rt.store.current_items(run.id)):
        return []
    return [name for name, _ in _fresh_reports(rt, Path(info["folder"]), info.get("files", {}).get("carried", {}))]


def _unnoted(rt, run, folder):
    """Reports left behind when review was called again before note. Count a copied report only once."""
    runs = rt.store.lineage(run.id)
    earlier = set()
    for r in reversed(runs[:runs.index(run)]):
        if any(i.kind == "review" for i in rt.store.current_items(r.id)):
            break
        if info := rt.store.handout(r.id):
            earlier.update(_fresh_reports(rt, Path(info["folder"]), info.get("files", {}).get("carried", {})))
    if earlier:
        earlier.difference_update(_fresh_reports(rt, folder, {}))
    return sorted(name for name, _ in earlier)


def _rules(text):
    # Decode just the array, leaving fences and trailing commentary alone.
    start = re.search(r"\[\s*(?=[{\]])", text)
    if start:
        return json.JSONDecoder().raw_decode(text, start.start())[0]
    raise ValueError("expected rules array")


def _mark(mark, blob, ids, positions, findings=None, *, before=False):
    if not isinstance(mark, dict):
        raise ValueError("not an object")
    box = mark.get("box")
    if not (isinstance(box, list) and len(box) == 4 and all(type(v) in (float, int) for v in box)):
        raise ValueError("box is not [x, y, width, height]")
    x, y, w, h = box
    if not (0 <= x < blob.width and 0 <= y < blob.height
            and 0 < w <= blob.width - x and 0 < h <= blob.height - y):
        raise ValueError(f"box outside the {blob.width}x{blob.height} image")
    says = mark.get("says", "")
    if not isinstance(says, str):
        raise ValueError("says is not text")
    # A finding the mark shows, as well as or instead of its rule: an F id or its position in this note's findings.
    key = mark.get("finding")
    found = (findings or {}).get(key) if type(key) in (int, str) else None
    if key is not None and not found:
        raise ValueError("unknown finding")
    if found and "change" not in mark:
        return dict(box=box, says=says.strip() or found.data.title, finding=found.id)
    if "change" in mark:
        key = mark["change"]
        change = positions.get(key) if type(key) is int else ids.get(key) if isinstance(key, str) else None
        if change:
            caption = says.strip() or (change.data.before if before else change.data.after)
            return dict(box=box, says=caption, change=change.id) | ({"finding": found.id} if found else {})
        raise ValueError("unknown change")
    if says.strip() and isinstance(where := mark.get("where"), str) and re.fullmatch(r".+:[1-9]\d*", where):
        return dict(box=box, says=says, where=where)
    raise ValueError("needs says and change or where (path:line)")


def carried(store, i):
    """Carried unchanged from the last round by CodeCop, not handed in."""
    return i.kind == "finding" and bool(i.corrects) and store.item(i.corrects).data == i.data


def _round(store, run, info, items):
    """What only this moment knows about the round: kept as one Review, replaced by the next note's."""
    data, found = assessed(items, info), [i for i in items if i.kind == "finding"]
    stamps = info.get("files", {})
    kept = _kept(info)
    handed = [i for i in found if not carried(store, i)]
    unanswered, answers = set(places(info, data)[0]), data.get("answers", {})
    keys = [k for k, (_, gap, _) in info["ids"].items() if gap]
    keys.extend(k for k, (_, text) in points(data).items() if not text.endswith(" ends without a Points: list"))
    off, chose = {c.CHECKS[k] for k in info.get("off", ())}, skipped_looks(data, stamps)
    number = 1 + _answered(store, run)
    return c.Review(number, info.get("started", ""), tuple(i.id for i in found),
                    tuple((k, k not in unanswered if k in info["ids"] else k in answers,
                           tuple(i.id for i in handed if k in i.data.sources)) for k in keys),
                    tuple((name, "off" if name in off else "carried" if look in kept or ran and info.get("same") else "ran" if ran
                           else "skipped" if name in chose else "not run")
                          for (name, ran), look in zip(fresh(data, stamps), ("", "missing", "rules", "breaks", "security", "decisions_look", "screen_look"))),
                    tuple(f.path for f in run.scope.files),
                    tuple(e["why"] for e in unchecked(data)), CLIENT, run.lineage,
                    tuple(c.Step(s["kind"], s["seconds"], s["outcome"], s["blocked_by"], _short(s.get("what", ""), run),
                                 s.get("needs") or None, s.get("error") or None, s.get("passed"), s.get("failed"))
                          for s in data.get("steps", [])), tuple(info.get("off", ())) or None)


def _short(what, run):
    """A step's command for the console: the checkout's own path left out, cut to 160 characters."""
    root = run.scope.checkout.rstrip("/")
    return (what.replace(root + "/", "").replace(root, ".") if root else what)[:160] or None


def _answered(store, run):
    """The rounds of the same work answered before this run: a hand-out never answered is not a round."""
    number = 0
    for r in store.lineage(run.id):
        if r.id == run.id:
            break
        number += any(i.kind == "review" for i in store.current_items(r.id))
    return number


def history_only(args):
    """A note that sends lessons from the repository's history and nothing else: it owes nothing for the round."""
    return set(args) - {"checkout"} == {"learnings"} and bool(entries := _list(args["learnings"])) and all(
        isinstance(e, dict) and e.get("seen") for e in entries)


def working_only(args, store, snapshot):
    if set(args) != {"checkout", "learnings"} or history_only(args):
        return False
    current = store.current(c.digest(snapshot.identity))
    return not current or current.scope != snapshot or not store.handout(current.id)


def note(rt, run, args, moved=False):
    """moved: the code changed since this run was reviewed, usually by the fixes this note reports. Changes and proof
    are then read from the files as they are now; the next review pins them again. Only the round’s own learnings wait for it."""
    store = rt.store
    working = working_only(args, store, run.scope)
    info = None if working else store.handout(run.id)
    facts_only = set(args) - {"checkout", "descriptions"} == {"facts"}
    standalone = info is None or facts_only
    info = info or {}
    folder = rt.root if standalone else Path(info["folder"])
    missing_impact = []
    groups, skipped, notices, masked, long, added = {}, [], [], {}, [], {"kinds": set(), "reasons": set(), "needs": set(), "components": set()}
    as_sent = dict(args)  # as the agent sent it, before the folder's files join it
    learnt = []  # lessons from the repository's history stored by this note, for the developer's short list
    refused = []  # lessons not stored: the call's result is an error that gives each back to send again
    # Checkout paths never leave this machine: this one's places become relative, other repositories' name/path.
    short = repos.shorten(rt.root, folder, repos.linked(store.project)[0])

    def scrub(text, place, numbered=True):
        """Possible credentials are never stored or sent: masked, and the place named once."""
        text, line = evidence.mask(text)
        if line:
            masked[f"{place} line {line}" if numbered else place] = None
        return text
    runtime_proofs, measurements = {}, {}
    earlier_facts = [i for i in store.current_items(run.id) if i.kind == "fact"] if "facts" in args else []  # a later facts note adds
    for n, obj in enumerate(_list(args.get("facts", [])), 1):
        if not isinstance(obj, dict) or type(obj.get("value", obj.get("size"))) not in (str, int, float):
            raise ValueError(f"facts[{n}] expects subject, value, basis and optional dimension and proof")
    # Check first: a wrong shape stores nothing.
    for key, check in (("pitch", _pitch), ("look_here", _look_here)):
        if key in args:
            args[key] = check(args[key])
    args = {k: v if k.endswith("_file") else repos.clean(v, lambda text, k=k: scrub(short(text), k, False),
                                                         k in ("findings", "screens", "demo"))
            for k, v in args.items() if k != "checkout"}
    chosen = _skipped(args["skipped"], info.get("off", ()), notices) if "skipped" in args else None
    meanings = args.pop("descriptions", {})
    if "descriptions" in as_sent and (not isinstance(meanings, dict) or not meanings):
        raise ValueError('descriptions must be {"SETTING": "One line saying what it controls"} for settings in this change.')
    for name, line in list(meanings.items()):
        if name not in info.get("settings", ()):
            notices.append(f"Skipped {name}: not a setting in this change.")
            del meanings[name]
        elif not isinstance(line, str) or not line.strip() or not line.isprintable():
            notices.append(f"Skipped {name}: expected one plain line.")
            del meanings[name]
        elif len(line) > 200:
            meanings[name] = line[:200].rstrip()
            notices.append(f"Cut {name} to 200 characters.")
    if not args and "descriptions" in as_sent:
        store.update_settings(rt, meanings)
        return ["Stored descriptions." if meanings else "No descriptions stored.", *notices]
    current = [] if standalone else store.current_items(run.id)
    recorded = []
    previous = reports(current)
    proved = next((i.data.blobs for i in current if i.kind == "report" and i.data.field == "answers"), ())
    earlier = info.get("earlier", {})  # F id: [item id, state, short title] of the last round's findings
    pending = {i.id: i for i in current if i.kind == "finding"}
    stamps = info.setdefault("files", {})
    rules = folder / "rules.json"
    from_file = arrived = False
    try:
        stamp = 0 if standalone else rules.stat().st_mtime_ns
        if "changes" in args:
            # The author's own list goes in; a rules.json written since the last one still says the look answered.
            arrived = stamp > stamps.get("rules", 0) and stamp != stamps.get("carried", {}).get("rules")
            stamps["rules"] = max(stamp, time_ns())
        elif stamp > stamps.get("rules", 0):
            args["changes"] = repos.clean(_rules(scrub(_read(rt, str(rules)), "rules.json")), short)
            stamps["rules"] = stamp
            from_file = True
    except FileNotFoundError:
        pass
    except (ValueError, OSError, RecursionError) as exc:
        skipped.append(f"rules.json ({'not a JSON list of rules' if isinstance(exc, RecursionError) else _why(exc)})")
    # Only a fresh screen-look.md in this review folder can attest to the captured images.
    args.pop("screen_look_file", None)
    if "second_look_file" in args:
        raw = args["second_look_file"]
        if not isinstance(raw, str) or (rt.root / raw).resolve() != folder.resolve() / "second-look.md":
            skipped.append("second_look_file (use this round's second-look.md)")
            del args["second_look_file"]
    override_review = "review" in args or "review_file" in args
    for field in () if standalone else ("review", "missing", "breaks", "security", "second_look", "screen_look", "decisions_look"):
        path = folder / (field.replace("_", "-") + ".md")
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        # An explicit review override can supersede stale files. In the folder
        # workflow the reason may cover only one of the other two agents.
        unavailable = (field == "second_look" and "second_look_unavailable" in args
                       and override_review)
        if field in args or field + "_file" in args or unavailable or stamp > stamps.get(field, 0):
            if field not in args and not unavailable:
                args.setdefault(field + "_file", str(path))
            stamps[field] = max(stamp, time_ns()) if field in args or unavailable else stamp

    def item(data, obj=None):
        obj = obj or {}
        op = store.operation(obj.get("operation") or obj.get("subject") or "review")
        return c.make_item(run, op.id, (), rt.by, rt.now(), data, corrects=obj.get("corrects", ""))

    def report(key, value, blobs=()):
        return item(c.Report(key, json.dumps(value, ensure_ascii=False), tuple(blobs)))

    def capture(name, *, screenshot=False, since=None):
        path = Path(_text(name))
        if not path.is_absolute() and (folder / path).is_file():
            path = folder / path
        if not scope._safe(str((rt.root / path).resolve()).lstrip("/")):
            raise ValueError(SECRET_NAME)
        if (rt.root / path).resolve().parent == folder.resolve() and path.name in PRIVATE:
            raise ValueError(f"{path.name} stays on this machine")
        # A changed version can start with a copy of the previous proofs directory.
        if since and (rt.root / path).stat().st_mtime_ns < since:
            notices.append(f"{path.name} predates this verification request. Rerun the check and save fresh output.")
            raise OSError("stale proof")
        blob, line = evidence._capture(rt, run.scope, path, screenshot=screenshot)
        if line:
            masked[f"{short(str(path))} line {line}"] = None
        return blob

    # Keep the short names local. Shared marks reference immutable item ids.
    history, parts = [], {}
    if "changes" in args or "screens" in args:
        history = [i for i in store.items(run.id, kind="change") if i.run_id == run.id]
        # A rule an earlier round of this work already gave a part keeps it when it comes again without one.
        parts = {(i.data.before, i.data.after): i.data.component for i in store.items(run.id, kind="change") if i.data.component}
    names = {i.id: f"C{n}" for n, i in enumerate(history, 1)}
    positions = {}

    def stored():
        return reports(row for rows in groups.values() for row in rows)

    def answered():
        # A fresh agent's new answer renumbers its points, so answers to the old ones go.
        new = stored()
        renewed = {letter for field, (letter, *_) in AGENTS.items() if field in new and new[field] != previous.get(field)}
        renewed |= {"W"} if "A" in renewed else set()  # the security look's ways in are renumbered with it
        return {k: v for k, v in previous.get("answers", {}).items() if not (k[:1] in renewed and k[1:].isdigit())}

    # Findings and answers last: a point id exists once its fresh agent's answer is read.
    for key in sorted(args, key=lambda k: (k == "screens", k in ("answers", "findings"))):
        raw = args[key]
        if key == "demo":
            # A failed replacement must also clear the previous recording.
            groups[key] = []
            if raw != []:
                try:
                    from .recording import prepare
                    if moved:
                        raise ValueError("review the current code first")
                    caption, blob = prepare(rt, run.scope, info, raw)
                    groups[key] = [report(key, caption, [blob])]
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    notices.append(f"Demo omitted: {_why(exc)}. Use screenshots without a separate recording run.")
            continue
        if key in ("pitch", "look_here"):  # for the pull request text; each replaces the last one sent
            groups[key] = [report(key, raw)]
            continue
        if key == "skipped":  # added to the round's earlier choices; a look whose answer arrives ran all the same
            groups["skipped"] = [report("skipped", (previous.get("skipped") or {}) | chosen)]
            skip_brief(folder, (previous.get("skipped") or {}) | chosen)
            continue
        file = key in ("review_file", "second_look_file", "missing_file", "breaks_file", "security_file", "screen_look_file",
                       "decisions_look_file")
        if file:
            key = key[:-5]
            if key in args:
                continue
            if key != "decisions_look" and isinstance(raw, str) and Path(raw).name in PRIVATE and (rt.root / raw).resolve().parent == folder.resolve():
                skipped.append(f"{key}_file ({Path(raw).name} stays on this machine)")
                continue
        rows, values, blobs, answers, named = [], [], [], {}, {}
        if key in ("answers", "findings"):
            checks = verification(previous | stored())
            reviewer_points = points(previous | stored())
            known = info["ids"].keys() | reviewer_points.keys() | ways((previous | stored()).get("security")).keys()
            rules = sum(i.kind == "change" for i in groups.get("changes", current))
            known |= {f"C{n}" for n in range(1, rules + 1)} | {f"{q}{n}" for n in range(1, QUESTIONS + 1) for q in ("", "Q")} | {"own", *earlier}

            def place(cited):
                """A stored-data place it handed out, within the lines answers tolerate, counts as its id."""
                path, _, n = cited.rpartition(":")
                near = [(abs(int(where.rpartition(":")[2]) - int(n)), k) for k, (_, _, where) in info["ids"].items()
                        if where and n.isdigit() and where.rpartition(":")[0] == path]
                return min(near)[1] if near and min(near)[0] <= 3 else None
        entries = list(raw.items()) if key == "answers" and isinstance(raw, dict) else _list(raw)
        if key == "steps" and len(entries) > 50:
            skipped.append(f"steps[51] to steps[{len(entries)}] (over 50 steps)")
            entries = entries[:50]
        for n, value in enumerate(entries, 1):
            obj = value if isinstance(value, dict) else {}
            try:
                if key == "answers":
                    if not isinstance(value, tuple) and ": " not in _text(value):
                        raise ValueError("needs id: text")
                    label, line = value if isinstance(value, tuple) else value.split(": ", 1)
                    if label not in known and not re.fullmatch(r".+:[1-9]\d*", label):
                        raise ValueError("unknown id")
                    if Path(label).is_absolute():
                        label = str(Path(label).relative_to(rt.root))
                    # A place's answer may say its part of the product and what a person calls it: {answer, part, name}.
                    if isinstance(line, dict):
                        named[label] = {k: v for k in ("part", "name") if (v := _word(line, k, 80, k == "part"))}
                        # Any kind for a place CodeCop did not list; for a listed one, one of CodeCop's own kinds.
                        if (kind := _word(line, "kind")) and (re.fullmatch(r".+:[1-9]\d*", label) or kind in c.ASPECTS):
                            named[label]["kind"] = kind
                        line = line.get("answer")
                    answers[label] = _text(line)
                    # A proof file a place's answer names is kept like a finding's; any answer's proof file not found is said.
                    spot = re.fullmatch(r"[DREPW]\d+|.+:[1-9]\d*", label)
                    for name in re.findall(PROOF, line):
                        try:
                            if spot:
                                blobs.append(capture("proofs/" + name))
                            elif not (folder / "proofs" / name).is_file():
                                raise OSError
                        except (OSError, ValueError) as exc:
                            notices.append(f"answers {label}: proofs/{name} " + (SECRET_NAME if str(exc) == SECRET_NAME else "not found")
                                           + ", counted without proof" * bool(spot) + ".")
                elif key == "findings":
                    # Unknown words or ids never lose the finding: keep what is usable and say what was not.
                    state, impact, given = obj.get("state"), obj.get("impact"), obj.get("from", "")
                    ids = [f"Q{k}" if k.isdigit() else k for k in (str(k).strip() for k in (re.split(r"[,\s]+", given) if isinstance(given, str) else _list(given))) if k]
                    # Only ids this review knows; a stored-data place it handed out counts as its id. No paths.
                    sources = tuple(dict.fromkeys(k if k in known else place(k) for k in ids if k in known or place(k)))
                    kept = [f"unknown state {state}"] * (state is not None and state not in STATES)
                    kept += [f"unknown from {k}" for k in ids if k not in known and not place(k)]
                    kept += [f"impact {impact} not one of " + ", ".join(IMPACTS)] * (impact is not None and impact not in IMPACTS)
                    kept += ["existing goes with state fixed; one left as it is has state pre_existing"] * (
                        obj.get("existing") is True and state not in ("fixed", "pre_existing"))
                    where = obj.get("where") and _text(obj["where"])
                    if where:
                        full, root_ = (rt.root / where).resolve(), rt.root.resolve()
                        kept += [] if full.is_relative_to(root_) else ["where outside the checkout dropped"]
                        where = str(full.relative_to(root_)) if full.is_relative_to(root_) else ""
                    title = _text(obj.get("title", value))
                    if not sources and state == "fixed":
                        # Preserve proof on re-listed fixes. An open issue can only be resolved by explicit F id.
                        candidates = [k for k, e in earlier.items() if e[1] == "fixed" and e[2] == clip(title, 60)
                                      and (old := store.item(e[0]).data).title == title and (not where or old.where == where)]
                        if len(candidates) == 1:
                            sources = (candidates[0], *sources)
                    proofs = [p.strip() for v in _list(obj.get("proof") or []) for p in _text(v).split(",") if p.strip()]
                    found, lost = [], []
                    requested = checks.intersection(sources) if state != "open" else ()
                    since = None
                    if requested:
                        start = int(datetime.fromisoformat(info["started"]).timestamp() * 1e9)
                        since = max(start, *(stamps.get("verify_since", {}).get(k[0], 0) for k in requested))
                    for proof in proofs:
                        try:
                            found.append(capture(proof, since=since))
                        except OSError:
                            lost.append(re.sub(r"\S*/", "", proof))  # File names only: directories stay here.
                    if state == "mistake":
                        for point_id in sorted(requested):
                            if gap := evidence.ui_gap(rt, point_id, reviewer_points[point_id][1], found):
                                notices.append(f"{point_id} UI proof rejected: {gap}. Check the result or leave the issue open.")
                                found.clear()  # Other attachments cannot substitute for the requested observation.
                                break
                    # Naming an F id continues that finding; without proof of its own it keeps the earlier proof,
                    # unless it now says fixed and the earlier one was not: proof of the bug is not proof of the fix.
                    links = [store.item(earlier[k][0]) for k in sources if k in earlier]
                    link = links[0] if links else None
                    # Combining issues requires new evidence covering the combined result.
                    inherit = not requested and len(links) == 1 and (state != "fixed" or link.data.state == "fixed")
                    # An existing problem this work fixed is both: fixed, and in the code before the change.
                    was = state == "fixed" and (obj.get("existing") is True or bool(link) and (
                        link.data.state == "pre_existing" or link.data.existing is True))
                    detail = obj.get("detail").strip() if isinstance(obj.get("detail"), str) else ""
                    # A problem from a screens look point says which of its questions it answers, or keeps the earlier one's.
                    seen_on = any(re.fullmatch(r"V\d+", k) for k in sources)
                    question = obj.get("screen") if seen_on and obj.get("screen") in SCREEN else link.data.screen if link else None
                    kept += [f"from a V point, screen must be one of {', '.join(SCREEN)}"] * (
                        seen_on and not question or "screen" in obj and obj["screen"] not in SCREEN)
                    candidates = [i for i in pending.values() if i.data.title == title and (not where or i.data.where == where)]
                    matches = [i for i in candidates if set(i.data.sources) == set(sources)]
                    # A replacement report can renumber or drop reviewer points. Only an explicit earlier
                    # finding can bridge that change. Keep different locations and all other sources distinct.
                    if not matches and link and any(k in earlier for k in ids):
                        reviewers = tuple(letter for letter, _, _ in AGENTS.values())
                        matches = [i for i in candidates if i.data.where == (where or "") and i.corrects == link.id
                                   and all(k.startswith(reviewers) for k in set(i.data.sources) ^ set(sources))]
                    prior = matches[0] if len(matches) == 1 else link
                    blocker = obj.get("blocker")
                    if type(blocker) is not bool:
                        kept += ["blocker must be true or false"] * ("blocker" in obj)
                        blocker = prior.data.blocker if prior else None
                    reason = _word(obj, "reason", 500, False)
                    # Preserve the strongest prior assessment regardless of F-id order. Only an explicit
                    # deferral with a reason can downgrade it, and a fix still owes proof.
                    urgent = next((i for i in [prior, *links] if i and blocking(i.data.impact, i.data.blocker)), None)
                    if prior and impact is None:
                        impact = (urgent or prior).data.impact
                    if urgent and (state == "fixed" or type(obj.get("blocker")) is not bool or not explained(reason)):
                        blocker = True
                    if blocker is False and blocking(impact) and not explained(reason):
                        blocker = True  # an unsupported downgrade must not survive into a later fix
                    f = c.Finding(title, state if state in STATES else "open", where or "",
                                  impact if impact in IMPACTS else "", sources,
                                  tuple(found) or (link.data.blobs if inherit else ()), tuple(lost), _word(obj, "component") or None,
                                  was or None, detail or None, question, blocker, reason or None)
                    if prior:
                        pending.pop(prior.id, None)
                    if f.state in ("open", "fixed") and not f.impact and obj.get("impact") is None:
                        missing_impact.append(str(n))
                    if len(f.title) > 140:
                        long.append(f"findings[{n}]")
                    added["components"].add(f.component)
                    if kept:
                        notices.append(f"findings[{n}] kept; " + "; ".join(kept) + ". Resend it to correct.")
                    rows.append(c.make_item(run, store.operation("review").id, (), rt.by, rt.now(), f,
                                            corrects=link.id if link else ""))
                elif key == "not_checked":
                    what, why, detail = _text(obj.get("what", value)), _tag(obj.get("why")), obj.get("detail")
                    detail = detail.strip() if isinstance(detail, str) else ""
                    if why is None:  # Free words in why are kept as its detail.
                        why, detail = "", " ".join(filter(None, (str(obj["why"]), detail)))
                        notices.append(f"not_checked[{n}] kept; why is not a lowercase_word, kept as detail.")
                    values.append({"what": what, "why": why, "detail": detail} | ({"needs": needs} if (needs := _need(obj)) else {}))
                    added["reasons"].add(why)
                    added["needs"].add(needs)
                elif key == "steps":
                    seconds, what, kind = obj.get("seconds"), _text(obj.get("what", ""))[:300], _tag(obj.get("kind"))
                    if type(seconds) not in (int, float) or not 0 <= seconds < 1e6:
                        raise ValueError("needs seconds, a number")
                    if not kind:
                        raise ValueError("needs kind, a lowercase_word")
                    tag, given = _tag(obj.get("blocked_by")), obj.get("outcome")
                    outcome = given if given in OUTCOMES else "blocked" if tag else "done"
                    kept = [f"unknown outcome {str(given)[:30]}"] * (given not in (*OUTCOMES, None, ""))
                    kept += ["blocked_by is not a lowercase_word"] * (tag is None)
                    if kept:
                        notices.append(f"steps[{n}] kept; " + "; ".join(kept) + ".")
                    stopped = outcome != "done"
                    counts = {k: obj[k] for k in ("passed", "failed") if type(obj.get(k)) is int and 0 <= obj[k] < 10**7}
                    # A stopped step's failing line, or a test run's first failing test.
                    values.append(dict(kind=kind, seconds=float(seconds), outcome=outcome, blocked_by=tag or "", what=what,
                                       needs=_need(obj) * stopped,
                                       error=_word(obj, "error", 200, False) * (stopped or bool(counts.get("failed")))) | counts)
                    added["kinds"].add(kind)
                    added["reasons"].add(tag)
                    added["needs"].add(values[-1]["needs"])
                elif key == "screens":
                    screen = {"path": _text(obj.get("path", value)), "shows": obj.get("shows", "")}
                    if obj.get("side") in ("before", "after"):
                        screen["side"] = obj["side"]
                    if of := _word(obj, "of"):
                        screen["of"] = of
                    if part := _word(obj, "component"):
                        screen["component"] = part
                        added["components"].add(part)
                    blob = capture(screen["path"], screenshot=True)
                    if blob.mime not in ("image/png", "image/jpeg", "image/webp") or not blob.width or not blob.height:
                        raise ValueError("unreadable image")
                    ids = {names[i.id]: i for i in groups.get("changes", current) if i.kind == "change"}
                    listed = [i for i in groups.get("findings", current) if i.kind == "finding"]
                    shown = {k: store.item(e[0]) for k, e in earlier.items()} | dict(enumerate(listed, 1)) | {
                        k: i for i in listed for k in i.data.sources if k in earlier}
                    screen["marks"] = []
                    for j, mark in enumerate(_list(obj.get("marks", [])), 1):
                        try:
                            screen["marks"].append(_mark(mark, blob, ids, positions, shown, before=screen.get("side") == "before"))
                        except ValueError as exc:
                            skipped.append(f"screens[{n}].marks[{j}] ({exc})")
                    blobs.append(blob)
                    screen["path"] = Path(screen["path"]).name
                    values.append(screen)
                elif key == "learnings" and moved and not obj.get("seen"):  # a lesson from history rests on the history
                    raise ValueError("code changed since review; send it after the next review")
                elif key == "learnings":
                    rule = _lesson(obj, working)
                    if rule.working and (held := learning.duplicate(rt, run.scope, rule, obj.get("corrects", ""))):
                        recorded.append(f"{held.data.say} · already recorded · learning_id {held.id}")
                        continue
                    if held := next((i for i in current if i.kind == "learning" and i.lifecycle not in ("retired", "withdrawn", "stale")
                                     and learning._identity(i.data) == learning._identity(rule)), None):
                        rows.append(held)  # already in this round's list
                        continue
                    if rule.seen:
                        rests_on_history(rule, store.project)
                    if obj.get("corrects") and not any(i.id == obj["corrects"] for i in store.visible(run.scope, kind="learning")):
                        raise ValueError("unknown correction")
                    result, rule = learning.registration(rt, run.scope, rule, obj.get("corrects", ""))
                    evidence.check_text(rule.to_json())
                    if not result.valid:
                        raise ValueError(", ".join(result.errors))
                    notices.append(f"{result.hits} matches " + ", ".join(result.samples))
                    rows.append(item(rule, obj))
                    if rule.seen:
                        learnt.append(rows[-1])
                elif key == "facts":
                    fact = c.Fact(_text(obj["subject"]), obj.get("dimension", "rows"), _text(str(obj.get("value", obj.get("size")))),
                                  _text(obj.get("basis") or obj.get("who")), obj.get("as_of", rt.now()))
                    if fact.runtime or fact.expectation:
                        sent = _list(as_sent["facts"])[n-1]  # a measurement is also taken from proofs/NAME in the basis
                        path = sent.get("proof") or (fact.expectation and (named := re.search(r"\bproofs/[\w.-]+", str(sent.get("basis"))))
                                                     and named[0])
                        proof_text = measurements if fact.expectation else runtime_proofs
                        if isinstance(path, str) and path not in proof_text:
                            candidate = Path(info.get("folder", rt.root)) / path
                            try:
                                proof_text[path] = _read(rt, str((candidate if candidate.is_file() else rt.root / path).resolve()),
                                                         measurement=fact.expectation)
                            except (OSError, ValueError):
                                proof_text[path] = ""
                        proof = proof_text.get(path, "") if isinstance(path, str) else ""
                        supplied = bool(proof) if fact.expectation else fact.value in proof
                        fact = replace(fact, supplied=supplied or None, verified=supplied or (fact.runtime and facts.literal(rt, fact)))
                        if not ("as_of" in obj or obj.get("corrects")):
                            existing_fact = next((i for i in earlier_facts if replace(i.data, as_of=fact.as_of) == fact), None)
                            if existing_fact:
                                rows.append(existing_fact)
                                continue
                    rows.append(item(fact, obj))
                elif key == "changes":
                    if from_file:
                        obj = {k: obj[k] for k in ("before", "after", "places", "component") if k in obj}

                    def refs(side, rev):
                        result = []
                        for place in _list(obj.get(side, obj.get("places", []))):
                            # "a.py:12", "a.py:12-20", "a.py" (whole file) and several separated by commas ("a.py:12,40").
                            path = ""
                            for part in place.split(",") if isinstance(place, str) else [":".join(map(str, place))]:
                                more = re.fullmatch(r"\s*(\d+)(?:[-–]\d+)?\s*", part) if path else None
                                path, number = (path, more[1]) if more else re.match(r"\s*(.+?)(?::(\d+).*)?\s*$", part).groups()
                                result.append(scope.ref(rt.root, path, int(number or 0), rev))
                        return tuple(result)
                    before = refs("before_refs", run.scope.merge_base) if "before_refs" in obj else ()
                    after = refs("after_refs", run.scope.head if run.scope.mode == "committed" and not moved else None)
                    change = item(c.Change(_text(obj["before"]), _text(obj["after"]), before, after,
                                           _word(obj, "component") or parts.get((obj["before"], obj["after"]))), obj)
                    added["components"].add(change.data.component)
                    change = next((i for i in history if i.data == change.data and i.operation == change.operation
                                   and i.corrects == change.corrects), change)
                    if change.id not in names:  # a rule sent again with the same before and after keeps its C id
                        names[change.id] = next((names[h.id] for h in history if (h.data.before, h.data.after) == (
                            change.data.before, change.data.after)), f"C{len(set(names.values())) + 1}")
                        history.append(change)
                    positions[n] = change
                    notices.append(f"changes[{n}] = {names[change.id]}")
                    rows.append(change)
                elif key == "decisions":
                    state = obj.get("state").replace(" ", "_") if isinstance(obj.get("state"), str) else None
                    if state not in DECIDED:
                        raise ValueError("state is followed, partly, not_followed or not_about")
                    # said: the developer's words, kept in this record only; the rest is the author's own words.
                    values.append({"decision": _text(obj.get("decision")), "said": obj["said"] if isinstance(obj.get("said"), str) else "",
                                   "state": state, "where": _word(obj, "where", 200, False), "missing": _word(obj, "missing", 500, False)})
                elif key == "assumptions":
                    values.append({"assumption": _text(obj.get("assumption", value)), "where": _word(obj, "where", 200, False)})
                elif key == "connects":
                    # A linked checkout's folder name becomes that repository's own name; a checkout path never leaves.
                    given = _text(obj.get("repo")).strip().rstrip("/")
                    if given.startswith(("/", "~")):
                        raise ValueError("repo is a path: give the linked checkout's folder name or the repository's name")
                    others = {Path(p).name: home.repository(Path(p)) for p in repos.linked(store.project)[0]}
                    name = others.get(given, given)
                    if name not in others.values():
                        notices.append(f"connects[{n}] kept; {given} is not a linked checkout (linked: {', '.join(others) or 'none'}).")
                    link = c.Connection(Path(name).name if name.startswith("/") else name, _text(obj.get("how")), _word(obj, "where", 200, False))
                    # One connection is one record: sent again (or already carried into this round), it keeps its id.
                    if all(r.data != link for r in rows):
                        rows.append(next((i for i in current if i.kind == "connection" and i.data == link), None) or item(link))
                elif key == "second_look_unavailable" and isinstance(value, dict):
                    if not all(isinstance(obj.get(k), str) and obj[k].strip() for k in ("attempt", "error")):
                        raise ValueError("second_look_unavailable needs attempt and error")
                    rows.append(report(key, {k: obj[k] for k in ("attempt", "error")}))
                elif key == "text":
                    rows.append(item(c.Work("Note", "", _text(value))))
                elif key in FIELDS or file:
                    rows.append(report(key, short(scrub(_read(rt, value), Path(value).name)) if file else _text(value)))
                else:
                    raise ValueError("unknown field")
            except (TypeError, ValueError, OSError, KeyError, AttributeError, CalledProcessError, RuntimeError) as exc:
                if key == "learnings" and (not moved or obj.get("seen")):
                    refused.append((n, str(exc) if isinstance(exc, ValueError) and str(exc) else _why(exc), entries))
                else:
                    skipped.append(f"{key}[{n}] ({_why(exc)})")
        if answers:
            answers = answered() | answers
            blobs = list(dict.fromkeys(proven(proved, answers) + blobs))
            named = {k: v for k, v in (previous.get("named", {}) | named).items() if k in answers and v}
            if named != previous.get("named", {}):
                groups["named"] = [report("named", named)]
        if values or answers or raw in ([], {}) and key in ("answers", "not_checked", "screens", "steps", "decisions", "assumptions"):
            rows.append(report(key, answers if key == "answers" else values, blobs))
        if key == "learnings" and (rows or raw == []):  # lessons from history and the round's own replace only their own kind
            replaced = {bool(isinstance(e, dict) and e.get("seen")) for e in entries} or {False}
            rows += [i for i in current if i.kind == "learning" and i not in rows
                     and (i.data.working or bool(i.data.seen) not in replaced)]
        if rows or raw == [] and key in ("learnings", "facts", "changes", "findings", "connects"):
            groups[key] = rows
            # Replacing a report can reuse S1 etc. Its previous submissions no longer prove the new points.
            if key in AGENTS and key in previous and previous[key] != stored()[key]:
                stamps.setdefault("verify_since", {})[AGENTS[key][0]] = stamps[key]
    if "changes" in groups and "screens" not in groups and previous.get("screens"):
        active = {i.id for i in groups["changes"]}
        same = {(i.data.before, i.data.after): i.id for i in groups["changes"]}  # a rule read again in a later round
        screens = previous["screens"]
        for n, screen in enumerate(screens, 1):
            kept = []
            for j, mark in enumerate(screen["marks"], 1):
                if "change" in mark and mark["change"] not in active and (was := store.item(mark["change"]).data) and (
                        again := same.get((was.before, was.after))):
                    kept.append(mark | {"change": again})
                elif "change" in mark and mark["change"] not in active:
                    skipped.append(f"screens[{n}].marks[{j}] (its change was replaced)")
                else:
                    kept.append(mark)
            screen["marks"] = kept
        old = next(i.data for i in current if i.kind == "report" and i.data.field == "screens")
        if screens != json.loads(old.text):
            groups["screens"] = [report("screens", screens, old.blobs)]
    if "answers" not in groups and previous.get("answers", {}) != (left := answered()):
        groups["answers"] = [report("answers", left, proven(proved, left))]
    if missing_impact:
        notices.append("No impact on " + ", ".join(f"findings[{n}]" for n in missing_impact) + ": kept. Resend the whole findings list"
                       f" (it replaces this round's), with impact on each: one of {', '.join(IMPACTS)}.")
    if long:
        notices.append(f"Long title in {', '.join(long)}: keep what goes wrong and for whom, in plain words under 100 characters; move the rest into detail.")
    if recorded and not groups:
        return _reply(store, recorded, notices, learnt, refused, working=True)
    if not groups and refused:
        raise Owed("Nothing stored. " + _refused(refused, working))
    if not groups and meanings:
        store.update_settings(rt, meanings)
        return ["Stored descriptions.", *notices, *skipped]
    if not groups:
        raise ValueError("Nothing usable. Check " + "; ".join(skipped or ["review.md", "second-look.md", "note fields"]) + ".")
    saved = [*groups] + ["descriptions"] * bool(meanings)
    lines = ["Stored " + ", ".join(saved) + "."] + ["Masked possible credentials: " + ", ".join(masked) + "."] * bool(masked)
    if any(v - {"", None} for v in added.values()):
        listed = dict(zip(added, tags(store)))
        if new := sorted(w for k, v in added.items() for w in v - {"", None} - set(listed[k])):
            notices.append("New tags " + ", ".join(new) + ": keep each only if no listed tag fits.")
    for key in ("steps", "not_checked"):
        if key in groups and previous.get(key) and json.loads(groups[key][0].data.text) != previous[key]:
            notices.append(f"Replaced this round's earlier {key} ({len(previous[key])}).")
    if "learnings" in groups and (gone := [i for i in current if i.kind == "learning"
                                           and i.data not in [r.data for r in groups["learnings"]]]):
        notices.append(f"Replaced this round's earlier learnings ({len(gone)} left out); send the whole list to keep them.")
    if skipped:
        lines.append("Skipped " + "; ".join(skipped) + ".")
    if "facts" in groups:
        groups["facts"] = store.latest_facts(earlier_facts + groups["facts"])
    if facts_only:
        store.save(run.id, groups, stamps)
        if meanings:
            store.update_settings(rt, meanings)
        return lines + notices
    if standalone:
        # begin reuses a snapshot. Each standalone submission adds to the list.
        lines.extend(f"{i.data.say} · learning_id {i.id}" for i in groups["learnings"] if i.data.working)
        lines.extend(recorded)
        groups["learnings"] += [i for i in store.current_items(run.id) if i.kind == "learning"]
        store.save(run.id, groups)
        return _reply(store, lines, notices, learnt, refused, working=working)
    if "changes" in groups:
        carried_list = from_file and stamps.get("rules") == stamps.get("carried", {}).get("rules")
        stamps["rules_from_file"] = stamps.get("carried_rules_from_file", True) if carried_list else from_file
        # Whether the business-rules agent answered: its file read in this round, not the copy a carried list writes.
        stamps["rules_read"] = stamps.get("rules_read", False) or from_file and not carried_list or arrived
    if "second_look" in groups:
        groups.setdefault("second_look_unavailable", [])
    elif "second_look_unavailable" in groups:
        groups["second_look"] = []
        if not isinstance(args["second_look_unavailable"], dict):
            notices.append("A reason alone cannot replace the reviewer. Start a fresh agent with brief.md. "
                           "If it fails, send second_look_unavailable with attempt and error.")
    # The round's list is complete. An earlier finding no F id names is kept as it was, unless the base moved.
    if "findings" in groups:
        gone = []
        for i in pending.values():
            if not info.get("same") and carried(store, i):
                continue  # handled by the earlier round's F ids below
            if i.data.state == "open" or finding_gap(i.data):
                groups["findings"].append(i)
                notices.append(f"Kept unresolved finding: {i.data.title}. Resend with the same title, location and source ids plus its outcome.")
            else:
                gone.append(clip(i.data.title, 60))
        if gone:
            notices.append("No longer in this round's findings: " + "; ".join(gone) + ". Send the full list to retain them.")
    if "findings" in groups or not any(i.kind == "review" for i in current):
        listed = groups.get("findings", [])
        named = {k for i in listed for k in i.data.sources if k in earlier}
        kept, unnamed = {}, [k for k in earlier if k not in named]
        stamps["copied_findings"] = []
        for k in [] if info.get("moved") else unnamed:
            key, state = earlier[k][:2]
            listed = listed + [c.make_item(run, store.operation("review").id, (), rt.by, rt.now(), store.item(key).data, corrects=key)]
            stamps["copied_findings"].append(listed[-1].id)
            kept.setdefault("open, not retested" if state == "open" else state.replace("pre_existing", "existing"), []).append(k)
        groups["findings"] = listed
        if unnamed and info.get("moved"):
            notices.append("Not kept, base moved: " + ", ".join(unnamed) + ".")
        if kept:
            notices.append("Kept from last round: " + "; ".join(f"{', '.join(ks)} {state}" for state, ks in kept.items()) + ".")
    # A screen reviewer answers for specific image bytes, including within the same round.
    if "screens" in groups:
        shots = sorted(b.sha256 for i in groups["screens"] for b in i.data.blobs)
        if shots != stamps.get("shots") and "screen_look" not in groups:
            groups["screen_look"] = []
            stamps.get("carried", {}).pop("screen_look", None)
        stamps["shots"] = shots
    if not info.get("same") and "unnoted" not in stamps:
        stamps["unnoted"] = _unnoted(rt, run, folder)
    declined(store, info, (chosen or {}).get("security", ""), bool(groups.get("security")), notices)
    store.save(run.id, groups, stamps)
    now = store.current_items(run.id)
    review = item(_round(store, run, info, now))
    store.save(run.id, {"round": [review]})
    if store.destination != "local":
        # Connected: the round goes now, pull request or not, with what a publication would share (texts, rules,
        # screenshots, proof files) bound to a round preview. Learnings wait for a pull request.
        from .publish import round_preview
        store.queue(round_preview(rt, run))
    store.update_settings(rt, meanings)
    return _reply(store, lines, notices, learnt, refused, info, now, args, learnt and history_only(as_sent))


def _reply(store, lines, notices, learnt, refused, info=None, now=None, args=None, alone=True, working=False):
    lines.extend(notices)
    if learnt:
        lines.extend(["Show the developer: CodeCop learnt these lessons from this repository's history:",
                      *(f"{n}. {clip(i.data.say, 80)} · {', '.join(i.data.globs)} · {' '.join(f'#{k}' for k in i.data.seen)}"
                        for n, i in enumerate(learnt, 1)),
                      "They are asked only when a change touches those files. " + ("Kept on this machine: see them on the Learnings"
                      " page of `codecop view`." if store.destination == "local" else "Your team gets them with your next pull request.")
                      + " Say which number to drop.",
                      "For you, not the developer: to drop one, send its learning_id in note `withdraw` (connected to the team"
                      " console: the developer removes it on the Learnings page); in the order above: " + " ".join(i.id for i in learnt)])
    if not alone and (missing := gaps(info, now)):
        # The facts go to every reader; only this reply says what the agent can do about a test run.
        lines.extend(["Still open", *("- " + line for line in missing), *(advice for _, advice in tests(info, reports(now), now))])
    if not alone and (advice := followup(now)):
        lines.append(advice)
    if (incomplete := "" if alone else owed(store, info, now, args)) or refused:
        # Kept as sent; the call is an error so the reply cannot be read past, and the next call is small.
        raise Owed("\n".join([lines[0] + " Not complete yet: " + "\n".join(filter(None, (incomplete, refused and _refused(refused, working)))),
                              *lines[1:]]))
    return lines


def _refused(refused, working):
    """The lessons a note did not store, each with why, and the exact list to send again."""
    why = "; ".join(f"learnings[{n}] ({reason})" for n, reason, _ in refused)
    hint = " An example is a path:line (or a quoted line) inside the globs that the regex matches." * any(
        "example" in reason for _, reason, _ in refused)
    if working:
        retry = [entries[n - 1] for n, _, entries in refused]
        return f"Not stored: {why}.{hint}\nCorrect and resend only these learnings: " + json.dumps(retry, ensure_ascii=False)
    sent = [e for e in refused[0][2] if isinstance(e, (dict, str))]
    # A list of lessons from history replaces only the last such list; any other list, the round's own.
    last = "list of lessons from history" if sent and all(isinstance(e, dict) and e.get("seen") for e in sent) else "one"
    return (f"{len(refused)} lesson{'s' * (len(refused) != 1)} not stored: {why}.{hint}\nSend learnings again, this "
            f"whole list (it replaces the last {last}) with {', '.join(f'learnings[{n}]' for n, _, _ in refused)} corrected: "
            + json.dumps(sent, ensure_ascii=False))
