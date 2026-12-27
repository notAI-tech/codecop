"""The review page: one change for the person asked to approve it. Where things stand, the business rules it alters
with the screens, the findings with what the coding agent did and its proof, what was not checked, then the fresh
looks and the rounds for the developer.

Owner: the review page's builder. Template review.html, styles static/pages/review.css, script static/pages/review.js.
"""

from __future__ import annotations

import re
from collections import Counter

from blacksheep import Request, Response

from . import ui, views
from .views import IMAGES_MIME, _text, not_checked_lines
from .web import not_found, render
from . import environment
from .changes import thumb

# The core's spot kinds (contracts.ASPECTS, plus the security reviewer's entry points) in plain words, one and many.
ASPECTS = {"query": ("database query", "database queries"), "regex": ("text pattern", "text patterns"),
           "setting": ("new setting", "new settings"), "outbound call": ("call to another service", "calls to other services"),
           "model call": ("AI model call", "AI model calls"), "route": ("web route", "web routes"),
           "screen": ("screen", "screens"), "background work": ("background job", "background jobs"),
           "validation or parsing": ("input check", "input checks"), "permission": ("permission check", "permission checks"),
           "migration": ("database migration", "database migrations"), "way in": ("entry point", "entry points"),
           "security": ("security-sensitive spot", "security-sensitive spots"),
           "": ("spot named by the agent", "spots named by the agent")}
# Kinds of check a project can switch off (contracts.CHECKS in the core), as the page names them.
OFF = {"missing": views.SOURCES["M"], "rules": views.SOURCES["C"], "breaks": views.SOURCES["B"],
       "security": views.SOURCES["A"], "screens": views.SOURCES["V"], "second_look": views.SOURCES["S"],
       "decisions": views.SOURCES["U"], "checklist": views.SOURCES["Q"]}
PROOF = re.compile(r"proofs/([\w.-]*\w)")  # an evidence file an answer names (the core's value.PROOF)
ID = re.compile(r"\b([FCMBSVQLDREPWAU])(\d{1,3})\b")
# CodeCop's own underscore tags that slip into the agent's answers, shown as plain words; other words stay as written.
TAGS = {"not_checked": "not checked", "pre_existing": "existing", **{k: v.lower() for k, v in views.IMPACTS.items() if "_" in k},
        **{k: v.lower() for k, v in views.REASONS.items() if "_" in k}}
TAG = re.compile(r"\b(" + "|".join(sorted(TAGS, key=len, reverse=True)) + r")\b")
# An answer that begins "not checked <reason tag>:", as the core asks, with the tag in words: "Not checked (not tried): ".
# Only CodeCop's own reason tags; any other text after "not checked" stays as the agent wrote it.
NOT_CHECKED = re.compile(r"(?i)^\s*not[ _]checked[ :]+(" + "|".join(sorted((k for k in views.REASONS if k), key=len, reverse=True)) + r")\s*:\s*")


def not_checked(text: str) -> str:
    return NOT_CHECKED.sub(lambda m: "Not checked (" + views.words(m[1].lower(), views.REASONS).lower() + "): ", text or "", count=1)
# One name per look, as the core records them (`agents` on a round) and by the letter of its point ids.
LOOK_LETTER = {"second look": "S", "missing anywhere else": "M", "business rules": "C", "break look": "B",
               "screens look": "V", "security look": "A", "decisions look": "U"}
# The reviewer agents whose points the page lists, by the report field that carries each one's report.
LOOK_FIELDS = {"missing": "M", "breaks": "B", "security": "A", "second_look": "S", "screen_look": "V", "decisions_look": "U"}
LOOK_NAMES = {"second look": views.SOURCES["S"], "missing anywhere else": views.SOURCES["M"],
              "business rules": views.SOURCES["C"], "break look": views.SOURCES["B"], "screens look": views.SOURCES["V"],
              "security look": views.SOURCES["A"], "decisions look": views.SOURCES["U"]}
# One colour per kind of step (six colours; the rare kinds share).
STEP_COLOUR = {"tests": 0, "build": 1, "fresh_agents": 2, "server": 3, "run_code": 4, "screens": 5, "database": 4, "waiting": 1}
NEW = re.compile(r"(not applicable|n/?a|none|nothing|did not exist|\(new\)|new)\.?", re.I)


def register(app, state) -> None:
    async def review_page(request: Request, org: str, project: str, key: str) -> Response:
        ctx = await state.member(request, org, project)
        rows = await state.load(ctx.project["id"])
        revs = views.reviews(rows)
        rev = next((r for r in revs if r["key"] == key), None)
        if rev is None:
            raise not_found()
        files = await state.files(ctx.project["id"])
        scopes = {rnd["record"]["id"]: rnd["record"]["round"] for rnd in rev["rounds"] if rnd["record"].get("round")}
        here = ui.here(request, ("state", "impact"))
        d = detail(rev, rows, files)
        d.update(page(rev, rows, scopes, rev["pull"], d, here, files))
        several = len({r["repo"] for r in revs}) > 1  # a pull request is its repository and number
        return render(state, "review.html", ctx, rev=rev, d=d, files=files, v=views, here=here, several=several,
                      period=ui.period(here.get("range")))

    app.router.add_get("/o/{org}/p/{project}/r/{key}", review_page)


def github(repo: str) -> str:
    """The repository's web address when it is on GitHub ("owner/name" or "github.com/owner/name"), else ""."""
    parts = repo.split("/")
    if len(parts) == 2:
        return f"https://github.com/{repo}"
    if len(parts) == 3 and parts[0] == "github.com":
        return f"https://{repo}"
    return ""


def short(path: str) -> str:
    """A long path cut in the middle so the file name stays readable: ui-v2/…/blocks/dialog.tsx."""
    parts = path.split("/")
    return path if len(path) <= 44 or len(parts) <= 3 else "/".join(parts[:1] + ["…"] + parts[-2:])


def place(path: str, line, web: str, head: str) -> dict:
    """A code place: shortened text, full path on hover, and a link to the line at the reviewed commit."""
    href = f"{web}/blob/{head}/{path}" + (f"#L{line}" if line else "") if web and head and path else ""
    return dict(text=short(path) + (f":{line}" if line else ""), full=path + (f":{line}" if line else ""), href=href)


def where(text: str, web: str, head: str) -> dict:
    match = re.fullmatch(r"(.+?):(\d+)(?:-\d+)?", (text or "").strip())
    return place(match[1], int(match[2]), web, head) if match else place(text or "", None, web, head)


def proof(blob, files, web, head) -> dict:
    """A proof file as the page offers it: stored on the console (opens in place, as an image or as text), in the
    repository (a link to it at the reviewed commit), or only named."""
    name = (blob.get("tracked") or blob.get("name") or blob.get("sha256", "")[:12]).split("/")[-1]
    sha, tracked = blob.get("sha256", ""), blob.get("tracked") or ""
    if sha in files:
        return dict(name=name, sha=sha, kind="image" if files[sha] in IMAGES_MIME else "text", full=tracked or blob.get("name") or name)
    if tracked:
        return dict(name=name, kind="repo", full=tracked, href=f"{web}/blob/{head}/{tracked}" if web and head else "")
    return dict(name=name, kind="named", full=blob.get("name") or name)


def page(rev, rows, scopes, pull, d, here, files) -> dict:
    """Everything the page adds to the round's texts: numbered findings with the agent's answers, the verdict,
    grouped not-checked lines, code places linked to GitHub at the reviewed commit."""
    latest = rev["latest"]
    scope = scopes.get(latest["record"]["id"], {})
    web = github(rev["repo"])
    head = scope.get("head") or rev["head"]
    # Code places link to the reviewed commit only when the round reviewed that commit: with uncommitted changes the
    # commit does not hold the change, so path and line stay plain text.
    at = "" if scope.get("dirty") else head
    before_at = scope.get("merge_base") or ""  # before code lives at the commit the change started from
    items = {r["id"]: r for r in rows}
    run_of = {rnd["run"]: rnd for rnd in rev["rounds"]}
    answers_of = {rnd["run"]: scopes.get(rnd["record"]["id"], {}).get("answers") or {} for rnd in rev["rounds"]}
    order = {fid: n for n, fid in enumerate(latest["data"]["findings"], 1)}
    rules = {c["n"] for c in d["changes"]}
    points = {p["key"] for look in d["looks"] for p in look["points"]} | \
        {k for k in answers_of.get(latest["run"], {}) if re.fullmatch(r"Q\d+", k)} | \
        {k for k, *_ in latest["data"].get("points", ()) if re.fullmatch(r"Q\d+", k)}

    # The agent's words name findings by the ids CodeCop gave it: F1, F2… are the round before's findings. Each is
    # shown as the number this page gives the finding that continues it; an id with no such finding stays text.
    prior = rev["rounds"][-2]["data"]["findings"] if len(rev["rounds"]) > 1 else []
    earlier = {f"F{prior.index(c) + 1}": order[f["id"]] for f in rev["findings"]
               if (c := items[f["id"]]["body"].get("corrects")) in prior and f["id"] in order}

    place_ids = {x.get("id") for x in scope.get("places") or () if isinstance(x, dict) and x.get("id")}

    def anchor(letter, n, latest):
        key = f"{letter}{n}"
        if letter == "F":
            return (f"#f-{earlier[key]}", f"F{earlier[key]}") if latest and key in earlier else ("", "")
        if letter == "C" and int(n) in rules:
            return "#rule-" + n, key
        if latest and key in place_ids:
            return "#place-" + key, key
        return ("#point-" + key, key) if latest and key in points else ("", "")

    def parts(text, latest=True):
        """Plain text, code and bold as v.inline gives them, with finding, rule and point ids turned into links."""
        out = []
        for kind, part in views.inline(text):
            if kind != "text":
                out.append((kind, part, ""))
                continue
            last = 0
            for m in ID.finditer(part):
                href, shown = anchor(m[1], m[2], latest)
                if href:
                    out += [("text", part[last:m.start()], ""), ("link", shown, href)]
                    last = m.end()
            out.append(("text", part[last:], ""))
        return [(k, TAG.sub(lambda m: TAGS[m[1]], t) if k == "text" else t, h) for k, t, h in out if t]

    # What the agent said about a finding: in each round, its answer to the id CodeCop gave the finding it continues
    # (F2 = the round before's second finding). Answers to a look's point or to one of CodeCop's questions belong to
    # that point and are shown with it (Looks), once.
    findings_of = {rnd["run"]: rnd["data"]["findings"] for rnd in rev["rounds"]}
    runs = [rnd["run"] for rnd in rev["rounds"]]
    findings = []
    for f in rev["findings"]:
        record = items[f["id"]]
        said, cursor = [], record
        while cursor:
            run = cursor["body"]["run_id"]
            before = items.get(cursor["body"].get("corrects"))
            if before and run in runs and runs.index(run) > 0:
                prior_list = findings_of.get(runs[runs.index(run) - 1], [])
                if before["id"] in prior_list and (text := answers_of.get(run, {}).get(f"F{prior_list.index(before['id']) + 1}")):
                    said.append(dict(round=run_of[run]["number"], text=parts(text, run == latest["run"]), latest=run == latest["run"]))
            cursor = before
        history = f["history"]
        steps, start = [], len(rev["rounds"]) - len(history) + 1
        for n, st in enumerate(history):
            if not steps or steps[-1]["state"] != st:
                steps.append(dict(state=st, round=start + n))
        findings.append(dict(
            f, n=order.get(f["id"], 0), place=where(f["where"], web, at) if f["where"] else None,
            said=[a for a in said if a["latest"]], said_before=[a for a in said if not a["latest"]],
            steps=steps, serious=f["impact"] in views.SERIOUS,
            in_rounds=views.rounds_words(list(history)[-len(rev["rounds"]):],
                                         [rnd["number"] for rnd in rev["rounds"]][-len(history):]), component=record["body"]["data"].get("component") or "",
            proof=[proof(b, files, web, at) for b in f["blobs"]],
            found=views.found_by(f), detail_parts=parts(f["detail"]) if f.get("detail") else [],
            missing_count=len(f["missing"])))
    rank = {"open": 0, "fixed": 2, "pre_existing": 3, "mistake": 4}
    findings.sort(key=lambda f: (rank.get(f["state"], 9) - (1 if f["serious"] and f["state"] == "open" else 0),
                                 list(views.IMPACTS).index(f["impact"]) if f["impact"] in views.IMPACTS else 99, f["n"]))
    # A record id of any round → the finding of this page that is, or continues, it.
    lineage = {}
    for f in findings:
        cursor = items.get(f["id"])
        while cursor:
            lineage.setdefault(cursor["id"], f)
            cursor = items.get(cursor["body"].get("corrects"))
    # Points and the findings they led to: the round's own points record (ids restart every round), and the findings'
    # own source ids for a look the round carried over unchanged from the round that ran it (its ids are that round's).
    carried = {LOOK_LETTER.get(n) for n, st in latest["data"].get("agents", ()) if st == "carried"}
    for look in d["looks"]:  # each look marked as the round shown has it: carried over or not
        look["carried"] = LOOK_FIELDS.get(look["field"]) in carried
    named = {}
    for f in findings:
        for k in f.get("ids", ()):
            if k[:1] in carried:
                named.setdefault(k, set()).add(f["n"])
    linked = {k for k, _, ids in d["raised_points"] if ids}
    for look in d["looks"]:
        for p in look["points"]:
            p["led"] = sorted({lineage[i]["n"] for i in p["finding_ids"] if i in lineage} | named.get(p["key"], set()))
            p["findings"] = bool(p["led"] or p["finding_ids"])
        look["led"] = sum(p["findings"] for p in look["points"])
    d["led_points"] = sum(1 for k, *_ in d["raised_points"] if k[:1] in LOOK_FIELDS.values() and k[1:].isdigit()
                          and (k in linked or k in named))
    # Answered, not linked to a finding: from the round's points record (each point's answered mark), or, when the
    # round sent its points with their answers (`said`), from those, so the row counts what the list shows.
    d["answered_points"] = sum(1 for k, ok, _ in d["raised_points"] if k[:1] in LOOK_FIELDS.values() and k[1:].isdigit()
                               and ok and not (k in linked or k in named))
    if d["points"]:  # the round sent its points with their answers: the row counts what the list holds
        d["answered_points"] = sum(1 for look in d["looks"] for p in look["points"]
                                   if p["answer"] and not (p["key"] in linked or p["key"] in named))
    state, impact = here.get("state"), here.get("impact")
    shown = [f for f in findings if (not state or f["state"] == state) and (not impact or (f["impact"] or "none") == impact)]
    by_state = Counter(f["state"] for f in findings)

    # Not checked: the round's structured lines; older consoles' flat text without the lines that are no check.
    lines = scope.get("unchecked")
    if lines is None:
        lines = [dict(what=x["what"], why=x["why"], detail=x["detail"], needs="") for x in d["not_checked"]
                 if x["why"] is not None]
    # Grouped the way the Environment page groups them (environment.GROUPS): the team can fix, the agent's choice, outside.
    groups = []
    for key in environment.GROUPS:
        mine = [dict(x, reason=views.words(x.get("why") or "", views.REASONS)) for x in lines
                if environment.group(x.get("why") or "") == key]
        if mine:
            groups.append(dict(key=key, title=environment.GROUP_WORDS[key], hint=environment.GROUP_HELP[key], lines=mine))
    checks = sum(1 for g in groups for x in g["lines"] if (x.get("why") or "") not in views.NOT_COUNTED)
    split = [(len(g["lines"]), SPLIT[g["key"]]) for g in groups if g["key"] in SPLIT]

    # Points the fresh looks raised that the agent answered without a finding: decisions a reviewer may weigh.
    answered = [dict(p, look=look["title"], answer_parts=parts(not_checked(p["answer"])), point_parts=parts(p["point"]))
                for look in d["looks"] for p in look["points"] if not p["findings"] and p["answer"]]
    for look in d["looks"]:
        for p in look["points"]:
            p["answer_parts"], p["point_parts"] = parts(not_checked(p["answer"])), parts(p["point"])

    for c in d["changes"]:
        c["new"] = not c["before"].strip() or bool(NEW.fullmatch(c["before"].strip()))
        c["before_places"] = [place(r["path"], r.get("line"), web, before_at) for r in c.get("before_refs") or ()]
        c["after_places"] = [place(r["path"], r.get("line"), web, at) for r in c.get("after_refs") or ()]
    for f in findings:
        f["on_screen"] = []
    for s in d["screens"]:
        for mk in s["marks"]:
            mk["finding"] = lineage.get(mk.get("finding_id"))
            if mk["finding"]:
                mk["finding"]["on_screen"].append((s["n"], mk["n"]))
            mk["place"] = where(mk["where"], web, at) if mk["where"] else None
            mk["edge"] = bool(mk["rect"]) and float(mk["rect"][0].rstrip("%")) < 4  # its number goes right of the box

    # Shots of one screen on both sides go next to each other; the others stay one per row.
    rows_, used = [], set()
    for sc in d["screens"]:
        if sc["n"] in used:
            continue
        mate = next((o for o in d["screens"] if o["n"] not in used and o is not sc and sc["of"] and o["of"] == sc["of"]
                     and {o["side"], sc["side"]} == {"before", "after"}), None)
        if mate:
            used |= {sc["n"], mate["n"]}
            rows_.append(dict(of=sc["of"], pair=sorted([sc, mate], key=lambda x: x["side"] != "before")))
        else:
            used.add(sc["n"])
            rows_.append(dict(of="", pair=[sc]))
    # Tests: the test steps of the latest round that ran any (a last round often only re-reads the change), each run on
    # its own line with the counts the agent gave for it. Runs are never added up: an agent also runs the change's
    # tests on the base code, where failing is the expected result. "none" only when no round has a test step.
    tested = next((rnd for rnd in reversed(rev["rounds"])
                   if any(st.get("kind") == "tests" for st in rnd["data"].get("steps", ()))), None)
    ran = [st for st in tested["data"].get("steps", ()) if st.get("kind") == "tests"] if tested else []
    counted = [st for st in ran if st.get("passed") is not None or st.get("failed") is not None]
    test_runs = [dict(passed=st.get("passed") or 0, failed=st.get("failed") or 0, what=st.get("what") or "",
                      error=(st.get("error") or "").strip()) for st in counted]
    # A failure among those runs, as a fact only, beside a status with no problem left open (the status itself does
    # not change): the round and the counts; the Tests row shows the command. A matching failure on the base code or
    # a stop only when the record says so; never what the run means.
    bad = next((st for st in counted if st.get("failed")), None)
    failed = ""
    if bad:
        error = (bad.get("error") or "").strip()
        failed = (f"One test run in round {tested['number']} had {views.plural(bad['failed'], 'failure')} of "
                  f"{bad['failed'] + (bad.get('passed') or 0):,}.")
        if error and any(st.get("kind") == "base_tests" and st.get("failed") and (st.get("error") or "").strip() == error
                         for st in tested["data"].get("steps", ())):
            failed += " The coding agent recorded the same failure on the code before the change."
        if bad.get("outcome", "done") != "done":
            failed += " The coding agent recorded that run as stopped."
    tested_head = (scopes.get(tested["record"]["id"], {}).get("head") or head) if tested else ""
    tests = dict(state="counts" if counted else "ran" if ran else "none", runs=test_runs[:3], more=max(0, len(test_runs) - 3),
                 what=[st.get("what") or "" for st in ran if st.get("what")][:2] if not counted else [],
                 round=tested["number"] if tested and tested is not latest else 0, head=tested_head)
    aspects = [(n, ASPECTS.get(k, (k, k))[0 if n == 1 else 1]) for k, n in (scope.get("aspects") or {}).items() if n]
    stopped = [dict(round=rnd["number"], kind=views.words(st["kind"], views.STEPS), what=st.get("what", ""),
                    error=st.get("error", ""), needs=st.get("needs", ""),
                    why=views.words(views.stopper(st), views.REASONS) if views.stopper(st) else "")
               for rnd in rev["rounds"] for st in rnd["data"].get("steps", ()) if st.get("outcome", "done") != "done"]
    # Per kind of step over all rounds: tries that stopped, and whether a later try worked.
    tries = []
    for kind in dict.fromkeys(st["kind"] for rnd in rev["rounds"] for st in rnd["data"].get("steps", ())):
        mine = [st for rnd in rev["rounds"] for st in rnd["data"].get("steps", ()) if st["kind"] == kind]
        bad = [st for st in mine if st.get("outcome", "done") != "done"]
        if bad:  # "done" means the step ended, not that it passed: say how many stopped
            tries.append(f"{views.words(kind, views.STEPS).lower()}: " + (f"{len(bad)} of {len(mine)} tries stopped"
                                                                          if len(mine) > 1 else "1 try stopped"))
    stop_line = "; ".join(tries)
    recorded = sum(len(rnd["data"].get("steps", ())) for rnd in rev["rounds"])
    timeline = []
    for rnd in rev["rounds"]:
        total = rnd["seconds"] or 0
        # When the round started, as the agent recorded it (never after the round's own note), else when it arrived.
        began = rnd["data"].get("started") or ""
        began = began if began and began <= rnd["at"] else rnd["at"]
        # What the round read, when its record says: only the files changed since an earlier round, or the same
        # content as an earlier round at a new commit (its record carried over). Rounds before these fields: nothing.
        sc = scopes.get(rnd["record"]["id"], {})
        delta, same, kind = sc.get("delta"), sc.get("same"), ("", "")
        if isinstance(delta, dict) and delta.get("files"):
            n = len(delta["files"])
            kind = (f"read the {n} file{'s' if n != 1 else ''} changed since round {delta.get('since')}",
                    "\n".join(map(str, delta["files"])))
        elif same:
            kind = (f"same content as round {same} at a new commit; its record was carried over", "")
        timeline.append(dict(rnd, began=began, kind=kind, bars=[dict(st, share=st["seconds"] / total * 100 if total else 0,
                                             colour=STEP_COLOUR.get(st["kind"], 4))
                                        for st in rnd["steps"]]))

    return dict(
        findings=shown, all_findings=findings, by_state=by_state, groups=groups, checks=checks,
        answered=answered, scope=scope, head=head, web=web,
        pull=pull, pr_url=pull.get("url") or (f"{web}/pull/{rev['pr']}" if web and rev["pr"] else ""),
        commit_url=f"{web}/commit/{head}" if web and head else "", aspects=aspects, stopped=stopped,
        timeline=timeline, stop_line=stop_line, recorded=recorded, agents=[(LOOK_NAMES.get(n, n.capitalize()), st) for n, st in latest["data"].get("agents", ())], split=split,
        rules_agent=next((st for n, st in latest["data"].get("agents", ()) if n == "business rules"), ""),
        merged_at=pull.get("state_at") if rev["pr_state"] == "merged" else "",  folded=folded(findings, state, impact), shot_rows=rows_, tests=tests, failed=failed,
        covered=covered(rev, latest, scope, d, aspects, groups, checks, answered),
        spots=spots(scope, web, at, parts, {b.get("name", "").split("/")[-1]: b for b in d["answer_blobs"]}, files),
        listed=by_kind(x.get("aspect") or "" for x in scope.get("places") or () if isinstance(x, dict) and not x.get("id") and not x.get("how")),
        setting_changes=[dict(x, at=where(x["where"], web, before_at if x["kind"] == "removed" else at))
                         for x in scope.get("setting_changes") or ()],
        places_more=scope.get("places_more") or 0,
        rounds_said=rounds_said(rev["rounds"]), headline=headline(findings, rev), older=older(findings), status=views.status(rev), lead=lead(rev), spot=views.spot_words([rev], True),
        decided=dict(told := views.decisions(rev), items=[dict(x, at=where(x.get("where") or "", web, at) if x.get("where") else None)
                                                           for x in told["items"]],
                     assumptions=[dict(x, at=where(x.get("where") or "", web, at) if x.get("where") else None)
                                  for x in told["assumptions"]]),
        found_words=views.found_words(findings), lane_found=views.found_words(findings, ("fixed", "open")), no_evidence=views.without_evidence(findings),
        # A problem of this change to follow through the rounds; else one plain line under the chart's title.
        lanes=lanes(rev, findings) if any(f["state"] in ("fixed", "open") for f in findings) else None,
        questions=questions(answers_of.get(latest["run"], {}), latest["data"].get("points", ()), lineage, parts))


def spots(scope, web, at, parts, answer_blobs, files) -> list[dict]:
    """Each risky spot the round asked about (and each one only the agent named and answered), as the page lists it:
    the spot's kind in words, where, and what became of it: checked (the answer names an evidence file), explained
    without evidence, not checked (the agent said so) or not answered. Weakest first, then by file. The same rows the
    "Risky spots checked" figure counts (views.place_counts)."""
    out = []
    for x in scope.get("places") or ():
        if not isinstance(x, dict) or not (x.get("id") or x.get("how")):
            continue
        answer = x.get("answer") or ""
        if x.get("how") == "not_checked":  # the answer begins "not checked": the state says it
            answer = re.sub(r"(?i)^\s*not checked[\s:,.-]*", "", answer)
        state = {"proof": "checked", "answered": "explained", "not_checked": "not_checked"}.get(x.get("how") or "", "not_answered")
        named = list(dict.fromkeys(PROOF.findall(answer))) if state == "checked" else []
        evidence = [proof(answer_blobs[n], files, web, at) if n in answer_blobs else dict(name=n, kind="named", full=n)
                    for n in named]
        out.append(dict(id=x.get("id") or "", kind=ASPECTS.get(x.get("aspect") or "", (x.get("aspect") or "spot",))[0],
                        name=x.get("name") or "", at=where(x.get("where") or "", web, at), line=x.get("line") or "",
                        state=state, evidence=evidence, answer=answer, answer_parts=parts(answer)))
    order = {"not_answered": 0, "not_checked": 1, "explained": 2, "checked": 3}
    return sorted(out, key=lambda r: (order[r["state"]], r["at"]["full"]))


SPOT_WORDS = {"checked": "checked", "explained": "explained, no evidence", "not_checked": "not checked",
              "not_answered": "not answered"}


def lanes(rev, findings) -> dict:
    """Chart 2, problems through the review rounds: one row per round as recorded, with the problems of this change
    (fixed or open) first seen in it (found) and those whose state last turned to fixed in it (fixed: a fix that did not
    hold counts from its last fix); then the ones still open after the latest round, one mark each. A problem appears
    in the round its chain of states starts (as many rounds back as its history is long). Found over all rounds =
    fixed + open. rows: [{number, found, fixed, found_px, fixed_px}]; marks: [{n, title}]."""
    rounds = rev["rounds"]
    count = len(rounds)
    found, fixed, marks = [0] * count, [0] * count, []
    for f in findings:
        if f["state"] not in ("fixed", "open"):
            continue
        history = list(f["history"])[-count:]
        first0 = count - len(history)
        found[first0] += 1
        if f["state"] == "open":
            marks.append(dict(n=f["n"], title=f["title"]))
        else:
            at = len(history) - 1
            while at > 0 and history[at - 1] == "fixed":
                at -= 1
            fixed[first0 + at] += 1
    top = max(found + fixed, default=0)
    rows = [dict(number=rnd["number"], found=a, fixed=b, found_px=views.bar_px(a, top, 280), fixed_px=views.bar_px(b, top, 280))
            for rnd, a, b in zip(rounds, found, fixed)]
    return dict(rows=rows, marks=marks, open=len(marks), fixed=sum(fixed), found=sum(found), last=rounds[-1]["number"] if rounds else 0)


def rounds_said(rounds) -> str:
    """The rounds the record holds, under the review's title: "4 review rounds", or, when the agent's own round numbers
    do not start at 1, the numbers shown and the ones missing: "4 review rounds: 2 to 5 (round 1 not recorded)". Rounds
    that carried the last one over, with no fresh agent run, are said beside the count."""
    nums = [rnd["number"] for rnd in rounds]
    said = views.plural(len(nums), "review round")
    # A round of the same content at a new commit carries the last one over: counted, and said.
    if carried := sum("carried" in (st := {s for _, s in rnd["data"].get("agents", ())}) and "ran" not in st for rnd in rounds):
        said += f" ({carried} carried over, no new agents)"
    missing = sorted(set(range(1, nums[-1] + 1)) - set(nums)) if nums else []
    if not missing:
        return said
    shown = f"{nums[0]} to {nums[-1]}" if nums == list(range(nums[0], nums[-1] + 1)) else ", ".join(map(str, nums))
    gone = (f"round {missing[0]}" if len(missing) == 1 else f"rounds {missing[0]} to {missing[-1]}"
            if missing == list(range(missing[0], missing[-1] + 1)) else "rounds " + ", ".join(map(str, missing)))
    return f"{said}: {shown} ({gone} not recorded)"


def headline(findings, rev) -> str:
    """The page's one sentence: "CodeCop's review found 6 problems in this change; the coding agent fixed 4 and 2 are
    still open." When the coding agent found some on its own (or who found one is not recorded), the split says what
    the review found and nothing more: "CodeCop's review found 12 of the 13 problems in this change; the coding agent
    fixed 11. 2 are still open, 2 of them serious." The problems already in the code before it follow in their own sentence (`older`). Older problems
    the agent fixed count as fixed; problems withdrawn as not a problem are not counted here (they stay in the list)."""
    n = Counter(f["state"] for f in findings)
    total = n["fixed"] + n["open"]
    so_far = "" if rev["pr"] else " so far"
    if not total:
        return f"The review found no problems in this change{so_far}."
    if not views.who_found(findings):
        grave = sum(f["state"] == "open" and f["impact"] in views.SERIOUS for f in findings)
        said = views.found_lead(findings, f"this change{so_far}", False) + f"; the coding agent fixed {n['fixed'] or 'none'}."
        if n["open"]:
            said += (f" {n['open']} {'is' if n['open'] == 1 else 'are'} still open"
                     + (f", {grave} of them serious." if grave and n["open"] > 1 else " and serious." if grave else "."))
        return said
    parts = ([f"the coding agent fixed {'all ' if not n['open'] and n['fixed'] > 1 else ''}{n['fixed']}"] if n["fixed"] else []) + \
            ([f"{n['open']} {'is' if n['open'] == 1 else 'are'} still open"] if n["open"] else [])
    return f"The review found {views.plural(total, 'problem')} in this change{so_far}; {' and '.join(parts)}."


def lead(rev):
    """Why a review needs a look, joined to its status word before the headline: "the test run in round 3 had 1
    failure and was not run again". The first reason only; the others stay in the bar under it. None otherwise."""
    st = views.status(rev)
    if st["key"] != "look" or not st["reasons"]:
        return None
    short, long, anchor = st["reasons"][0]
    if anchor == "tests" and (t := views.test_failure(rev)):
        said = (f"the test run in round {t['round']} had {views.plural(t['failed'], 'failure')} and was not run again" if t["later"]
                else f"the last test run (round {t['round']}) had {views.plural(t['failed'], 'failure')}")
    else:
        said = long[:1].lower() + long[1:]
    return dict(text=said.rstrip("."), anchor=anchor)


def older(findings):
    """The problems already in the code before the change, in their own sentence (views.older_words), or None."""
    old = [f for f in findings if f["state"] == "pre_existing"]
    return views.older_words(len(old), sum(1 for f in old if f["serious"])) if old else None


def by_kind(aspects) -> str:
    """ "1 input check, 1 background job": places by kind, most first."""
    return ", ".join(views.plural(n, *ASPECTS.get(k, (k, k + "s"))) for k, n in Counter(aspects).most_common())


# The places list: what was asked first, then what was only listed on the changed lines.
SPLIT = views.NOT_TESTED_WORDS


def covered(rev, latest, scope, d, aspects, groups, checks, answered) -> dict:
    """What CodeCop had checked, one line each, from figures the page shows elsewhere: risky spots (the round's
    `coverage` when it has one, else the kinds of spots it touched), CodeCop's reviewers (ran, not re-run, switched off
    for the round), their comments, CodeCop's questions, tests, screenshots and checks not run."""
    agents = latest["data"].get("agents", ())
    off = list(dict.fromkeys([OFF.get(k, k) for k in latest["data"].get("off") or ()]
                             + [LOOK_NAMES.get(n, n.capitalize()) for n, st in agents if st == "off"]))
    # The AI reviewers that ran over all rounds of this review, one per fresh agent started (the pull request text's
    # count). A look the author chose not to start is its own state: not "not run"; after it ran in an earlier round,
    # not re-run by the author's choice.
    ran = [name for rnd in rev.get("rounds") or [latest] for name, st in views.reviewers(rnd) if st == "ran"]
    runs = len(ran)
    names = list(dict.fromkeys(LOOK_NAMES.get(n, n.capitalize()) for n in ran))
    why = {OFF.get(k, k): w for k, w in d.get("skipped", {}).items()}
    said = {n: f"{LOOK_NAMES.get(n, n.capitalize())} ({why.get(LOOK_NAMES.get(n), 'no reason sent')})" for n, st in agents if st == "skipped"}
    active = [(LOOK_NAMES.get(n, n.capitalize()), st) for n, st in agents if st not in ("off", "skipped")]
    carried = sum(1 for _, st in active if st == "carried")  # not run again: the report of the round before holds
    idle = [name for name, st in active if st not in ("ran", "carried")]
    parts = [f"{views.plural(runs, 'AI reviewer')} ({', '.join(names[:4])}{', …' if len(names) > 4 else ''})"] * bool(runs)
    if early := sum(len((rnd.get("record", {}).get("round") or {}).get("unnoted", ())) for rnd in rev.get("rounds") or [latest]):
        parts.append(f"{early} answered before the first note, their comments are not in the record")
    if carried:
        parts.append(f"{carried} not re-run")
        delta, same = scope.get("delta"), scope.get("same")  # why, when the round's record says
        if isinstance(delta, dict) and delta.get("files"):
            n = len(delta["files"])
            parts[-1] += f": only {n} file{'s' if n != 1 else ''} changed since round {delta.get('since')}"
        elif same:
            parts[-1] += f": same content as round {same}"
    if again := [text for n, text in said.items() if n in ran]:
        parts.append(f"not re-run, by the author's choice: {'; '.join(again)}")
    if idle:
        parts.append(f"not run on the last round: {', '.join(idle)}")
    if chose := [text for n, text in said.items() if n not in ran]:
        parts.append(f"skipped by the author: {'; '.join(chose)}")
    reviewers = " · ".join(parts)
    fresh = sum(look["total"] for look in d["looks"])
    led = d.get("led_points", 0)
    asked = [(k, ok) for k, ok, *_ in latest["data"].get("points", ()) if re.fullmatch(r"Q\d+", k)]
    shared = views.coverage([rev])  # the one coverage figure and checks-not-made count every page uses
    return dict(aspects=aspects, reviewers=reviewers, ran=runs, off=off, places=shared["places"], proof=shared["proof"],
                has_places=bool(shared["with_data"] and shared["places"]), recorded=bool(shared["with_data"]),
                points=fresh, led=led, answered=d["answered_points"], questions=len(asked) or len(d.get("questions_list", ())),
                questions_answered=sum(ok for _, ok in asked), screens=len(d["screens"]),
                checks=shared["not_made"], env=shared["env"])


def questions(answers, round_points, lineage, parts) -> list[dict]:
    """CodeCop's questions in the latest round with the coding agent's answer to each, and the findings each led to.
    The question texts are not in the round record yet (`round.questions` would carry them); the id stands alone."""
    led = {k: ids for k, _, ids in round_points}
    keys = sorted({k for k in answers if re.fullmatch(r"Q\d+", k)} | {k for k in led if re.fullmatch(r"Q\d+", k)},
                  key=lambda k: int(k[1:]))
    return [dict(key=k, answer=parts(not_checked(answers.get(k, ""))), led=sorted({lineage[i]["n"] for i in led.get(k, ()) if i in lineage}))
            for k in keys]


def folded(findings, state, impact) -> list[dict]:
    """Without a filter, the open and fixed findings show (fixed is the value) and the others fold behind their counts,
    the fold line naming the serious ones; a filter shows its rows."""
    if state or impact:
        return []
    words = {"pre_existing": views.already_fold,
             "mistake": lambda n: f"{n} {views.STATES['mistake'].lower()}"}
    return [dict(key=k, label=words[k](len(rows)), rows=rows, serious=[f["title"] for f in rows if f["serious"]])
            for k in ("pre_existing", "mistake") if (rows := [f for f in findings if f["state"] == k])]


def points(said, review_points) -> list[dict]:
    """The reviewer agents' points of one round with the coding agent's answers, from the round record's `said`
    ([[key, agent, point, answer], ...]: every point of the round, carried agents' included). CodeCop's own ids
    (checklist and places) stay where they are. A round sent without `said` lists none (its counts still show)."""
    led = {key: named for key, _, named in review_points}
    out = []
    for entry in said if isinstance(said, list) else ():
        if not (isinstance(entry, list) and len(entry) == 4 and all(isinstance(x, str) for x in entry)):
            continue
        key, look, point, answer = entry
        if key[:1] in LOOK_FIELDS.values() and key[1:].isdigit():
            out.append(dict(key=key, look=look, point=point.strip(), answer=answer.strip(),
                            finding_ids=tuple(led.get(key, ())), findings=bool(led.get(key))))
    return out


def box(mark, blob) -> list[str] | None:
    """A mark's [x, y, width, height] in image pixels as percentages of the image, or None when it does not fit."""
    b, width, height = mark.get("box"), blob.get("width"), blob.get("height")
    if not (isinstance(b, list) and len(b) == 4 and type(width) is int and type(height) is int
            and all(type(n) in (int, float) for n in b)):
        return None
    x, y, w, h = b
    if 0 <= x < width and 0 <= y < height and 0 < w <= width - x and 0 < h <= height - y:
        return [f"{n / size * 100:.4f}%" for n, size in zip(b, (width, height, width, height))]
    return None


def detail(rev: dict, rows: list[dict], files: dict) -> dict:
    """The latest sent round's texts, business rules and screenshots."""
    run = rev["shown_run"]
    mine = [r for r in rows if r["body"]["run_id"] == run] if run else []
    reports = {}
    for r in mine:
        if r["kind"] == "report":
            reports[r["body"]["data"]["field"]] = (r, _text(r))
    # A rule noted twice in one round comes once, as last sent. The rules are the last round's that sent any
    # (views.rules_round): a round whose rules look did not run sent none, and its rules still hold.
    rule_rows = [r for r in rows if rev["rules_run"] and r["body"]["run_id"] == rev["rules_run"] and r["kind"] == "change"]
    latest = {(r["body"]["data"]["before"], r["body"]["data"]["after"]): r for r in rule_rows}
    changes = [dict(id=r["id"], n=n, shown=[], **r["body"]["data"]) for n, r in enumerate(latest.values(), 1)]
    by_id = {c["id"]: c for c in changes}
    screens = []
    if "screens" in reports:
        record, value = reports["screens"]
        blobs = record["body"]["data"].get("blobs", ())
        for n, screen in enumerate(value if isinstance(value, list) else [], 1):
            blob = blobs[n - 1] if n - 1 < len(blobs) else {}
            marks = []
            for m, mark in enumerate(screen.get("marks") or [], 1):
                if not isinstance(mark, dict):
                    continue
                change = by_id.get(mark.get("change"))
                entry = dict(n=m, says=mark.get("says", ""), rect=box(mark, blob), change=change, finding_id=mark.get("finding", ""),
                             where=mark.get("where", ""), crop=thumb(mark.get("box"), blob.get("width"), blob.get("height")))
                marks.append(entry)
                if change:
                    change["shown"].append((n, m))
            screens.append(dict(n=n, path=screen.get("path", ""), shows=screen.get("shows", ""), blob=blob,
                                side=screen.get("side", ""), of=screen.get("of", ""), round=screen.get("round"), changed=screen.get("changed") or [],
                                image=blob.get("sha256") if files.get(blob.get("sha256")) in IMAGES_MIME else None,
                                portrait=(blob.get("height") or 0) > (blob.get("width") or 1), marks=marks))
    latest_points = next((rnd["data"].get("points", ()) for rnd in reversed(rev["rounds"]) if rnd["run"] == run), ())
    shown_round = next((rnd for rnd in reversed(rev["rounds"]) if rnd["run"] == run), None)
    said = (shown_round["record"].get("round") or {}).get("said") if shown_round else None
    answered = points(said, latest_points)
    raised = [entry[0] for entry in latest_points]
    looks = []
    # Each fresh look: its points with the coding agent's answers, then its whole report.
    for field, letter in LOOK_FIELDS.items():
        title = views.SOURCES[letter]
        text = reports.get(field, (None, None))[1]
        if isinstance(text, str):
            first, _, rest = text.partition("\n")
            text = rest if "(as reported" in first else text
        mine = [p for p in answered if p["key"][:1] == letter and p["key"][1:].isdigit()]
        total = sum(1 for key in raised if key[:1] == letter and key[1:].isdigit())
        if mine or text:
            looks.append(dict(field=field, title=title, text=text or "", points=mine, total=max(total, len(mine)),
                              led=sum(bool(p["findings"]) for p in mine)))
    shown = {p["key"] for look in looks for p in look["points"]}
    if others := [p for p in answered if p["key"] not in shown]:
        looks.append(dict(field="other", title="Other points", text="", points=others, total=len(others),
                          led=sum(bool(p["findings"]) for p in others)))
    return dict(
        sent=bool(run),
        review=reports.get("review", (None, None))[1] if isinstance(reports.get("review", (None, None))[1], str) else "",
        not_checked=not_checked_lines(reports.get("not_checked", (None, None))[1]),
        points=answered,
        changes=changes, screens=screens, looks=looks, rules_round=rev["rules_round"], raised_points=list(latest_points),
        answer_blobs=list(reports["answers"][0]["body"]["data"].get("blobs", ())) if "answers" in reports else [],
        skipped=skipped if isinstance(skipped := reports.get("skipped", (None, None))[1], dict) else {})  # look: the author's why
