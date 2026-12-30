"""What the pages show, computed from the records of one project.

A review is one change's work: the rounds sharing a lineage, and every lineage that sent the same pull request (same
repository and number, whichever checkout sent it). Each round is a run; the latest Review record of a run is
that round. The latest round's findings are the review's findings; each names the finding of the round before it that
it continues (corrects), which gives its history. Texts, business rules and screenshots arrive with each round,
pull request or not; the latest round that sent them is shown.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from . import ui
from .. import value

IMAGES_MIME = ("image/png", "image/jpeg", "image/webp")
ORDER = {"open": 0, "fixed": 1, "pre_existing": 2, "mistake": 3}

STATES = {"fixed": "Fixed", "open": "Still open", "pre_existing": "Already in the code", "mistake": "Not a problem after all"}
CHART_STATES = {k: STATES[k] for k in ("fixed", "open", "pre_existing")}  # the charted states, as STATES says them
EXISTING = "already in the code"  # beside Fixed: a problem from before these changes that the agent fixed
STATE_HELP = {"fixed": "the coding agent fixed it before the review ended",
              "open": "still open in the latest round",
              "pre_existing": "already in the code before these changes; your team's call",
              "mistake": "the coding agent checked it and found it was not a problem"}
MERGED_HELP = ("Pull requests CodeCop saw merge while a problem from the change was still open in its latest round. "
               "CodeCop only knows about merges it saw.")
# The help every page gives the figures (tiles, table heads), one wording each.
HELP = {"fixed": "Problems the review found that the coding agent fixed before the review ended. Each one says who found it.",
        "open": "Problems from the reviewed changes that their latest round left unfixed, whatever the date range.",
        "pre_existing": "Problems the review came across that were already in the code before these changes. "
                        "Never counted as open.",
        "reviewers": "Fresh AI reviewers the coding agent starts on CodeCop's brief, each with one question about the change. "
                     "The AI reviewers run inside the developer's own coding agent. CodeCop adds no AI service of its own: it "
                     "decides what gets checked, checks that the evidence belongs to the change, and keeps this record.",
        "spots": "Database queries, settings, text patterns and entry points the change touches. "
                 "With evidence: the coding agent attached the output of a check.",
        "serious": "Serious: can lose data, a security hole, gives a wrong result, or can be slow or go down."}
# How CodeCop works, the three sentences every page's side menu holds.
STORY = ("Your team's coding agent writes the change. Before the pull request, CodeCop reviews it in rounds: it asks the "
         "agent about every risky spot in the change and has it start fresh AI reviewers (ones that have not seen its "
         "reasoning) with CodeCop's instructions. "
         "The agent must fix each problem and attach evidence: a test run, an output or a screenshot.",
         "The AI reviewers run inside the developer's own coding agent. CodeCop adds no AI service of its own: it decides "
         "what gets checked, checks that the evidence belongs to the change, and keeps this record.",
         "Every number counts problems these reviews turned up, by what became of them: fixed before the pull request, "
         "still open, or already in the code before the change. Each problem says who found it: a fresh AI reviewer, "
         "CodeCop's questions about risky places, or the coding agent itself. The AI reviewers are fresh AI agents the "
         "coding agent starts on CodeCop's brief, each with one question about the change.")
# The grey line under a home's headline (Overview, organisation home).
# The grey line under a home's headline (Overview, organisation home): the GitHub end only on the console when a change
# has a pull request; else it ends at "This page is the record."
HOW_LINE = ("Before each pull request, CodeCop asks the coding agent to bring in fresh AI reviewers (ones that have not "
            "seen its reasoning), fix what they find and attach proof. This page is the record",
            "; decisions happen in each change's pull request on GitHub.")
# Where a person acts on a review with a pull request: the button, and the line by the pull request's state.
ACT_REVIEW = ("Open the pull request on GitHub",
              {"open": "Approve, merge or send it back there. This page is the record of how it was checked.",
               "merged": "It is merged. This page is the record of how it was checked.",
               "closed": "It was closed without merging. This page is the record of how it was checked.",
               "": "This page is the record of how it was checked."})
# The line under a home's chart of problems by impact.
CHART_SCOPE = "The reviews look at what each change touches, not at the whole code base."
# Most serious first: the order every list and breakdown of impacts uses.
# One name per impact, the same in a tag and in a sentence ("Still open: Can be slow or go down in …").
IMPACTS = {"data_loss": "Can lose data", "security": "Security hole", "wrong_result": "Gives a wrong result",
           "slow_or_down": "Can be slow or go down", "cost": "Costs money to run", "user_confusion": "Can confuse users",
           "upkeep": "Harder to maintain", "": "Impact not given"}
SERIOUS = ("data_loss", "security", "wrong_result", "slow_or_down")
IMPACT_HELP = {"data_loss": "data is lost or corrupted", "security": "a security hole",
               "wrong_result": "the code gives a wrong answer", "slow_or_down": "slow, or not available at all",
               "cost": "it costs money to run", "user_confusion": "users are confused or misled",
               "upkeep": "harder to maintain, no visible effect yet", "": "the agent did not say"}
PR_STATES = {"open": "Open", "merged": "Merged", "closed": "Closed"}
NO_PR = "Not a pull request yet"  # a change reviewed before any pull request; never "local": it may be pushed already
PR_UNKNOWN = "State not known"  # a pull request whose state is not recorded: never shown as open
# Not-checked lines outside the change: listed where they belong, never counted as a check not made (on any page).
NOT_COUNTED = ("unchanged", "no_ui")
# How the pages name a review with no round for STALE_DAYS days and no open pull request (`stale`).
INACTIVE = "No activity for 14+ days"  # one name for it everywhere
INACTIVE_HELP = "No review round for 14 days and no open pull request."
# Who raised a finding: the letter of the id it names (notes.py and review.py in the core).
# One name per reviewer agent and per check, the same on every page.
SOURCES = {"own": "Coding agent", "Q": "CodeCop's questions", "M": "Missing elsewhere",
           "B": "What could break", "S": "Second read", "V": "Screenshots",
           "L": "Team lesson", "D": "Database query", "R": "Text pattern", "C": "Behaviour",
           "E": "New setting", "P": "Risky spot", "A": "Security review", "W": "Entry point", "F": "Earlier round",
           "U": "Developer's instructions"}
LOOKS = {"M": "missing elsewhere", "B": "what could break", "S": "second read", "V": "screenshots",
         "Q": "CodeCop's questions", "L": "team lesson", "D": "database query", "R": "text pattern",
         "E": "new setting", "P": "risky spot", "A": "security", "W": "entry point", "F": "earlier round",
         "U": "developer's instructions"}
# Who found a problem, in three groups (and "not recorded" when no source was given). A problem CodeCop raised counts
# for CodeCop, even when the coding agent raised it too.
REVIEWERS = ("M", "B", "S", "V", "C", "A", "U")  # fresh agents the coding agent starts on CodeCop's brief
CHECKS = ("Q", "D", "R", "E", "W", "L", "P")  # CodeCop's questions, the risky spots it lists, team lessons
FOUND_BY = {"reviewers": "Fresh AI reviewers", "checks": "CodeCop's questions about risky places", "own": "The coding agent itself",
            "": "Not recorded"}  # a problem several of them raised
FOUND_ONE = {"reviewers": "A fresh AI reviewer", "checks": "CodeCop's questions about risky places", "own": "The coding agent itself",
             "": "Not recorded"}  # a problem one of them raised: "A fresh AI reviewer: What could break"
# E: a setting the change introduces; P: any other kind of place the core's patterns found (a model call, route, screen…);
# A: the Security reviewer agent's points; W: a way in (places of aspect "way in"); U: the decisions look's points (the
# developer's decisions and the coding agent's assumptions; its report itself never leaves the developer's machine).
WAY_IN = ("way in", "ways in")
REASONS = {"needs_secret": "Missing secret or key", "needs_service": "Missing service",
           "not_started": "Did not start", "no_tool": "Missing tool or machine", "no_data": "Needs real data",
           "too_slow": "Too slow to run here", "no_ui": "No screen to look at", "unchanged": "Not changed by this work",
           "not_tried": "Not tried", "gave_up": "Gave up", "blocked": "Blocked",
           "": "No reason given"}
STEPS = {"tests": "Running tests", "build": "Building", "run_code": "Running the code", "server": "Starting servers",
         "database": "Database work", "screens": "Screenshots", "fresh_agents": "AI reviewers",
         "waiting": "Waiting"}


def words(tag: str, table: dict) -> str:
    return table.get(tag) or tag.replace("_", " ").capitalize()


def source_group(key: str) -> str:
    return "own" if key == "own" else key[:1] if key[:1] in SOURCES and key[1:].isdigit() else ""


def found_group(sources) -> str:
    """Which of FOUND_BY found a problem, from its source letters (finding()["sources"]): CodeCop's reviewers, then
    CodeCop's checks, then the coding agent alone; "" when no source is recorded."""
    letters = set(sources or ())
    return next((g for g, keys in (("reviewers", REVIEWERS), ("checks", CHECKS), ("own", ("own",)))
                 if letters & set(keys)), "")


def found_by(f: dict) -> dict:
    """A problem's "Found by" cell: {group, label, names, plain}; names: each CodeCop reviewer or check that raised it;
    plain: the same in words a newcomer reads (SOURCE_PLAIN), for the unfolded details."""
    group = found_group(f.get("sources"))
    keys = [k for k in f.get("sources") or () if k in REVIEWERS + CHECKS]
    which = lambda k: f" · {SCREEN[f['screen']]}" if k == "V" and f.get("screen") in SCREEN else ""  # noqa: E731
    return dict(group=group, label=FOUND_ONE[group] if len(keys) < 2 else FOUND_BY[group],
                names=[words(k, SOURCES) + which(k) for k in keys],
                plain=[SOURCE_PLAIN.get(k, words(k, SOURCES)) + which(k) for k in keys])


# Which of the screens look's three questions a problem from it answers (Finding.screen).
SCREEN = {"contradiction": "the screen contradicts itself", "cannot_go_on": "the user cannot go on",
          "missing_state": "a state is missing"}


# What each reviewer or check is, for a reader who has never seen CodeCop (the unfolded details of a problem).
SOURCE_PLAIN = {"M": "an AI reviewer that looks for places the change should have touched too",
                "B": "an AI reviewer that looks for what the change could break",
                "S": "a second AI reviewer that reads the whole change again",
                "V": "an AI reviewer that looks at the screenshots",
                "C": "the AI reviewer that writes down how the product's behaviour changes",
                "A": "an AI reviewer that looks for security holes",
                "U": "an AI reviewer that compares the change with what the developer asked for",
                "Q": "CodeCop's standard questions to the coding agent",
                "D": "CodeCop asking about a database query the change touches",
                "R": "CodeCop asking about a text pattern the change touches",
                "E": "CodeCop asking about a new setting",
                "W": "CodeCop asking about an entry point (a route, command or job)",
                "P": "CodeCop asking about a risky spot the change touches",
                "L": "a lesson the team recorded earlier"}


def found_split(findings, states=("fixed",)) -> dict:
    """Who found the fixed problems (or those in `states`): {codecop, agent, unknown}, the found-by line on every page."""
    groups = Counter(found_group(f.get("sources")) for f in findings if f["state"] in states)
    return dict(codecop=groups["reviewers"] + groups["checks"], agent=groups["own"], unknown=groups[""])


def found_words(findings, states=("fixed",)) -> str:
    """The found-by line: "Found in the review: 4. Found by the coding agent on its own: 0", from each problem's own
    found-by; "· 1 not recorded" when a problem does not say; "" with none, or when none says who found it. Counts the
    problems in `states` (a chart passes every state it draws, so the line counts every square)."""
    s = found_split(findings, states)
    if not s["codecop"] + s["agent"]:
        return ""
    return (f"Found in the review: {s['codecop']}. Found by the coding agent on its own: {s['agent']}"
            + (f" · {s['unknown']} not recorded" if s["unknown"] else ""))


def older_words(n: int, serious: int = 0, many: bool = False) -> tuple[str, str]:
    """Problems that were in the code before the change, said once per page with whose call they are: ("8 problems
    were already in the code before these changes (7 serious).", "CodeCop lists them and does not ask the coding agent
    to fix them: that is your team's call."). The first part links to the list of them; elsewhere the chip
    STATES["pre_existing"]. They never change a review's status. many: over several changes."""
    change = "these changes" if many else "this change"
    them = "it" if n == 1 else "them"
    return (f"{plural(n, 'problem')} {'was' if n == 1 else 'were'} already in the code before {change}"
            + (f" ({serious} serious)" if serious else "") + ".",
            f"CodeCop lists {them} and does not ask the coding agent to fix {them}: that is your team's call.")


def existing_once(revs) -> list[dict]:
    """The problems already in the code in these reviews, one recorded under two changes (the very same title and place)
    counted once: the homes' totals."""
    return list({(f["title"], f["where"]): f for r in revs for f in r["findings"] if f["state"] == "pre_existing"}.values())


def existing_words(findings) -> tuple[str, str]:
    """Problems already in the code, said once in a home's headline (Overview, organisation home): ("The reviews also
    noticed 70 problems that were already in the code before these changes (41 serious).", "They do not block these
    changes; your team decides whether to fix them."). When not all were raised by the reviews (the coding agent
    itself, or not recorded): "70 problems that were already in the code … were also noted." `findings`: those problems."""
    n, serious = len(findings), sum(1 for f in findings if f.get("impact") in SERIOUS)
    what = (f"{plural(n, 'problem')} that {'was' if n == 1 else 'were'} already in the code before these changes"
            + (f" ({'serious' if n == 1 else f'{serious} serious'})" if serious else ""))
    by_reviews = all(found_group(f.get("sources")) in ("reviewers", "checks") for f in findings)
    return (f"The reviews also noticed {what}." if by_reviews else f"{what[:1].upper()}{what[1:]} {'was' if n == 1 else 'were'} also noted.",
            f"{'It does' if n == 1 else 'They do'} not block these changes; your team decides whether to fix {'it' if n == 1 else 'them'}.")


def home_headline(found, changes: int, fixed: int, opened: int, agents: str = "The coding agent") -> str:
    """A home's headline (Overview, organisation home): "The reviews found 4 problems in 2 changes before their pull
    requests. The coding agent fixed 3; 1 is still open." `found`: the fixed and open problems the figures count;
    `fixed`, `opened`: the sums of the table's columns. When the coding agent found some itself, the reviews' share."""
    where = f"in {plural(changes, 'change')} before {'its pull request' if changes == 1 else 'their pull requests'}"
    s = found_split(found, ("fixed", "open"))
    total = fixed + opened
    if not total:
        return f"The reviews found no problems {where}."
    lead = (f"The reviews found {plural(total, 'problem')} {where}." if who_found(found) else
            f"The reviews found {s['codecop']} of the {plural(total, 'problem')} {where}." if s["codecop"] else
            f"{plural(total, 'problem')} {'was' if total == 1 else 'were'} found {where}, none by the reviews.")
    if not opened:
        did = f"{agents} fixed {'both' if fixed == 2 else f'all {fixed}' if fixed > 1 else 'it'}."
    elif not fixed:
        did = f"{opened} {'is' if opened == 1 else 'are'} still open."
    else:
        did = f"{agents} fixed {fixed}; {opened} {'is' if opened == 1 else 'are'} still open."
    return f"{lead} {did}"


# An impact as a short phrase, for a line that names an open problem by its change (the Overview's Still open figure).
IMPACT_SHORT = IMPACTS  # the same names (kept for the templates that name it)
# The same, after a count: "1 can be slow or go down", "3 give a wrong result" (one, many).
IMPACT_COUNTED = {"data_loss": ("can lose data", "can lose data"), "security": ("security hole", "security holes"),
                  "wrong_result": ("gives a wrong result", "give a wrong result"),
                  "slow_or_down": ("can be slow or go down", "can be slow or go down"),
                  "cost": ("costs money to run", "cost money to run"), "user_confusion": ("can confuse users", "can confuse users"),
                  "upkeep": ("is harder to maintain", "are harder to maintain")}


def impact_phrase(key: str, n: int) -> str:
    one, many = IMPACT_COUNTED.get(key, (IMPACTS.get(key, key).lower(),) * 2)
    return one if n == 1 else many


def no_pr_words(rev: dict) -> str:
    """A change with no pull request, said so a reader knows what was reviewed: "On branch fix-cart, no pull request
    yet" when the record has the branch, else NO_PR."""
    branch = (rev.get("branch") or "").strip()
    return f"On branch {branch}, no pull request yet" if branch else NO_PR


def person(email: str) -> str:
    """Who ran a review, by name: the part of the e-mail address before @ (members have no display name)."""
    return (email or "").split("@")[0]


def link_marks(rows: list[dict]) -> None:
    """A screenshot mark that names a code place (`where`, file:line) but no rule takes the rule of the same round
    whose code places hold that file and line: after places first, then before; the first rule that matches. The same
    file on another line does not count. Every page then reads the mark's `change` as if the agent had sent it."""
    rules = defaultdict(list)
    for r in rows:
        if r["kind"] == "change":
            rules[r["body"]["run_id"]].append(r)
    for r in rows:
        if r["kind"] != "report" or r["body"]["data"].get("field") != "screens" or not rules[r["body"]["run_id"]]:
            continue
        value, changed = _text(r), False
        for screen in value if isinstance(value, list) else []:
            for mark in (screen.get("marks") or []) if isinstance(screen, dict) else []:
                if not isinstance(mark, dict) or mark.get("change") or ":" not in str(mark.get("where") or ""):
                    continue
                path, _, line = str(mark["where"]).strip().rpartition(":")
                found = next((c["id"] for side in ("after_refs", "before_refs") for c in rules[r["body"]["run_id"]]
                              for ref in c["body"]["data"].get(side) or () if ref.get("path") == path
                              and str(ref.get("line")) == line.strip()), None)
                if found:
                    mark["change"], changed = found, True
        if changed:
            r["body"] = dict(r["body"], data=dict(r["body"]["data"], text=json.dumps(value)))


def pulls(rows: list[dict]) -> dict:
    """Every pull request of the project, (repo, number) → {state, state_at, url, draft, opened, base}: the one source
    of a pull request's state for every page. The pulls table when it knows the state (open, merged or closed); else
    what the learnings tell (merging makes a proposed learning shared, closing withdraws it), without a time. "" is not
    known: pages say so (PR_UNKNOWN) and never read it as open."""
    found = {}
    for r in rows:
        if r["pr"] is None:
            continue
        entry = found.setdefault((r["repo"], r["pr"]), dict(r.get("pull") or {}, learned=""))
        if r["kind"] in ("learning", "fact"):
            told = {"active": "merged", "withdrawn": "closed"}.get(r["body"]["lifecycle"], "")
            if told and entry["learned"] != "merged":
                entry["learned"] = told
    for entry in found.values():
        # A state the table knows wins, open included: an open pull request stays open whatever its learnings say.
        table = entry.get("state") if entry.get("state") in ("open", *PR_STATES) else ""
        entry["state"] = table or entry.pop("learned")
        entry.pop("learned", None)
        if not table:
            entry["state_at"] = ""
    return found


def _text(record):
    """A Report's value: JSON text holding a string, a list or a dict."""
    try:
        return json.loads(record["body"]["data"]["text"])
    except (ValueError, KeyError, TypeError):
        return None


def reviews(rows: list[dict]) -> list[dict]:
    """Every review of the project, newest first."""
    items = {r["id"]: r for r in rows}
    by_run = defaultdict(list)
    for r in rows:
        by_run[r["body"]["run_id"]].append(r)
    lineages = defaultdict(dict)
    for r in rows:
        if r["kind"] != "review":
            continue
        data, run = r["body"]["data"], r["body"]["run_id"]
        current = lineages[data.get("lineage") or run].get(run)
        if current is None or r["body"]["at"] >= current["body"]["at"]:
            lineages[data.get("lineage") or run][run] = r
    # Rounds of one pull request are one review, whichever checkout (lineage) sent them.
    first_of = {}
    for lineage in list(lineages):
        sent = [x for run in lineages[lineage] for x in by_run[run] if x["pr"] is not None]
        if sent:
            first = first_of.setdefault((sent[-1]["repo"], max(x["pr"] for x in sent)), lineage)
            if first != lineage:
                lineages[first].update(lineages.pop(lineage))
    known = pulls(rows)
    result = []
    for lineage, runs in lineages.items():
        rounds = []
        for run, r in sorted(runs.items(), key=lambda kv: kv[1]["body"]["at"]):
            data = r["body"]["data"]
            found = [items[i] for i in data["findings"] if i in items]
            rounds.append(dict(run=run, number=len(rounds) + 1, at=r["body"]["at"], data=data,
                               findings=found, states=Counter(f["body"]["data"]["state"] for f in found),
                               seconds=sum(s["seconds"] for s in data.get("steps", ())),
                               steps=round_steps(data.get("steps", ())), record=r))
        # One number per round: the round's own number as the agent's records say it (its texts use it), when the
        # rounds carry rising numbers; else (older records, or two branches' work joined in one pull request) counted.
        own = [rnd["data"].get("round") for rnd in rounds]
        if all(isinstance(n, int) and n > 0 for n in own) and all(a < b for a, b in zip(own, own[1:])):
            for rnd, n in zip(rounds, own):
                rnd["number"] = n
        latest = rounds[-1]
        mine = [x for run in runs for x in by_run[run]]
        published = [x for x in mine if x["pr"] is not None]
        # Numbered as on the review page (F1, F2…): by place in the latest round's list.
        number = {fid: n for n, fid in enumerate(latest["data"]["findings"], 1)}
        findings = sorted((dict(finding(f, items), n=number.get(f["id"])) for f in latest["findings"]),
                          key=lambda f: ORDER.get(f["state"], 9))
        for f in findings:
            f["trail"] = trail(f["history"], [rnd["number"] for rnd in rounds][-len(f["history"]):]
                               if len(f["history"]) <= len(rounds) else list(range(1, len(f["history"]) + 1)))
        # The latest round that sent its texts, rules or screenshots, pull request or not.
        told = rules_round(rounds, by_run)
        shown = next((rnd["run"] for rnd in reversed(rounds)
                      if any(x["kind"] in ("report", "change") for x in by_run[rnd["run"]])), None)
        pr = max((x["pr"] for x in published), default=None)
        pull = known.get((latest["record"]["repo"], pr), {}) if pr is not None else {}
        result.append(dict(
            key=lineage[:16], lineage=lineage, repo=latest["record"]["repo"],
            pr=pr, pull=pull, pr_state=pull.get("state", "") if pull.get("state") in PR_STATES else "", started=rounds[0]["at"],  # pr_state "" with a pr: not known
            # Lines of what was not checked in the latest round; "not changed by this work" is no gap.
            skipped=sum(1 for t in latest["data"].get("not_checked", ()) if t not in NOT_COUNTED),
            # The pull request's title, else the coding agent's own (the review text's first heading).
            title=review_title(next((x["title"] for x in reversed(published) if x["title"]), "")
            or next((t.replace("`", "") for rnd in reversed(rounds) if (t := (rnd["record"].get("round") or {}).get("title"))), "")
            or next((x["title"] for x in reversed(mine) if x["title"]), "")),
            branch=next((x["branch"] for x in reversed(mine) if x["branch"]), ""),
            # Who ran it: the member whose CLI sent the latest round (a name only; never a per-person figure).
            ran_by=person(sent := latest["record"].get("sender") or next((x.get("sender") for x in reversed(mine) if x.get("sender")), "")),
            ran_by_email=sent,
            head=next((x["head"] for x in reversed(published) if x["head"]), ""),
            rounds=rounds, latest=latest, findings=findings,
            states=Counter(f["state"] for f in findings),
            seconds=sum(r["seconds"] for r in rounds), at=latest["at"],
            files=latest["data"].get("files", ()),
            shown_run=shown, **told,
            **shown_counts(by_run[shown] if shown else [], by_run[told["rules_run"]] if told["rules_run"] else [])))
    return sorted(result, key=lambda r: r["at"], reverse=True)


# What the coding agent wrote before its review's own title: "Review:", "Re-review:", "Review (round 3):",
# "Review of PR #12:", "Re-review of PR #2 (round 2):".
TITLE_PREFIX = re.compile(r"(?i)^\s*(?:re-?)?review(?:\s+of\s+(?:PR|pull request)\s*#?\d+)?(?:\s*\([^)]*\))?\s*[:\u2014\u2013]\s*")


def review_title(text: str) -> str:
    """A review's title as every page shows it, without the agent's "Review (round 3):" prefix; the text as written
    when nothing follows the prefix."""
    return TITLE_PREFIX.sub("", text or "", count=1).strip() or (text or "")


def fixed_with_proof(findings) -> tuple[int, int]:
    """(fixed, with proof) over findings, by the pull request text's rule (codecop_core.value): a fix counts as with
    proof when the finding carries a proof file captured into the record, not only a reference to a repository file."""
    fixed = [f for f in findings if f["state"] == "fixed"]
    return len(fixed), sum(1 for f in fixed if any(not b.get("tracked") for b in f.get("blobs") or ()))


def fixed_words(findings) -> str:
    """ "4 problems fixed (1 already in the code) · 1 without evidence", the one way every page says it: evidence is never
    counted beside the fixes, only its absence is flagged."""
    fixed, proof = fixed_with_proof(findings)
    was = sum(1 for f in findings if f["state"] == "fixed" and f.get("existing"))
    if not fixed:
        return "0 problems fixed"
    return (plural(fixed, "problem") + " fixed" + (f" ({was} {EXISTING})" if was else "")
            + (f" · {fixed - proof} without evidence" if fixed - proof else ""))


def without_evidence(findings) -> int:
    """Fixed problems with no kept evidence file: the one exception every page flags beside Fixed."""
    fixed, proof = fixed_with_proof(findings)
    return fixed - proof


def place_counts(rnd: dict) -> dict | None:
    """A round's places per aspect: {aspect: {places, asked, named, proof, answered, skipped, named_proof}} (proof,
    answered, skipped: of the asked places; named_proof: of the named ones), None when the round
    recorded none. From the round's own rows (`places`) when it sent all of them: a place counts when CodeCop asked
    about it, or the agent named it and answered; it has proof when its answer is a proof. Else (no rows, or rows cut
    short) from the core's per-aspect counts, which give proof for asked places only."""
    rows, counts = rnd.get("places"), rnd.get("coverage")
    out = {}
    if isinstance(rows, list) and rows and not rnd.get("places_more"):
        for x in rows:
            if not isinstance(x, dict) or not (x.get("id") or x.get("how")):
                continue
            c = out.setdefault(x.get("aspect") or "", Counter())
            c["places"] += 1
            how = {"proof": "proof", "answered": "answered", "not_checked": "skipped"}.get(x.get("how") or "", "open")
            if x.get("id"):
                c["asked"] += 1
                c[how] += 1
            else:
                c["named"] += 1
                c["named_proof"] += how == "proof"
        return out
    if not isinstance(counts, dict):
        return None
    for aspect, c in counts.items():
        if isinstance(c, dict):
            out[aspect] = Counter(places=c.get("asked", 0) + c.get("added", 0), asked=c.get("asked", 0), named=c.get("added", 0),
                                  proof=c.get("proof", 0), answered=c.get("answered", 0), skipped=c.get("not_checked", 0))
    return out


def coverage(revs: list[dict]) -> dict:
    """Review coverage over one review or several, from each review's latest round.

    places / proof: places on the changed lines the agent had to answer plus those only it named (`asked` + `added`),
    and those answered naming a kept proof file (`proof`), from the round's `coverage` ({aspect: {listed, asked, proof,
    answered, not_checked, added}}); counted only over reviews whose round has the key (`with_data` of `reviews`), never
    invented. An empty `coverage` is a change with no places to ask about; an older round sends no key at all. not_made: checks not made (outside the change never counted); env: of those, blocked
    by the environment. `line`: the coverage line ("" when no round sent places); `skipped`: the skipped-checks line.
    Every page prints them as two lines (`coverage_line`)."""
    from .environment import group  # the one rule for which reasons are the environment
    places = proof = with_data = not_made = env = 0
    for r in revs:
        cov = place_counts(r["latest"]["record"].get("round") or {})
        if cov is not None:  # recorded, even when empty: nothing to ask about in that change
            with_data += 1
            # Places the agent had to answer, plus places only the agent named and answered; never the merely listed.
            places += sum(c["places"] for c in cov.values())
            proof += sum(c["proof"] + c["named_proof"] for c in cov.values())
        tags = [t for t in r["latest"]["data"].get("not_checked", ()) if t not in NOT_COUNTED]
        not_made += len(tags)
        env += sum(1 for t in tags if group(t) == "env")
    out = dict(places=places, proof=proof, with_data=with_data, reviews=len(revs), not_made=not_made, env=env)
    lines = coverage_line(out)
    return dict(out, line=lines["coverage"], short=lines["short"], some=lines["some"], skipped=lines["skipped"],
                skipped_split=lines["skipped_split"])


NO_PLACES = "This review did not record which risky spots were checked."  # a round that recorded no spots
# The core's spot kinds (contracts.ASPECTS, plus the security reviewer's entry points) in plain words, one and many.
ASPECTS = {"query": ("database query", "database queries"), "regex": ("text pattern", "text patterns"),
           "setting": ("new setting", "new settings"), "outbound call": ("call to another service", "calls to other services"),
           "model call": ("AI model call", "AI model calls"), "route": ("web route", "web routes"),
           "screen": ("screen", "screens"), "background work": ("background job", "background jobs"),
           "validation or parsing": ("input check", "input checks"), "permission": ("permission check", "permission checks"),
           "migration": ("database migration", "database migrations"), "way in": ("entry point", "entry points"),
           "security": ("security-sensitive spot", "security-sensitive spots"),
           "": ("spot named by the agent", "spots named by the agent")}
SPOTS = "Risky spots with evidence"  # the figure's name on every page
NOT_TESTED = "Not tested"  # checks the agent did not run: the page and every line that counts them


def coverage_line(c: dict) -> dict:
    """The coverage words every page prints.

    coverage: "Risky spots checked: 9 of 12", or "No risky spots in the changed code"; when not every review recorded
    spots, then " · from the 3 reviews that recorded spots"; "" when no review recorded (no line then). short: "9 of
    12" for a table cell. some: the reviews that recorded, when not all did ("" when all did). skipped: "Not tested: 2
    couldn't run on the agent's machine · 1 skipped by the coding agent", the non-zero parts, "Not tested: none" when none."""
    cover = short = some = ""
    if c["with_data"]:
        some = (f"from the {c['with_data']} review{'s' if c['with_data'] != 1 else ''} that recorded spots"
                if c["with_data"] < c["reviews"] else "")
        cover = (f"{SPOTS}: {c['proof']} of {c['places']}" if c["places"] else "No risky spots in the changed code") \
            + (f" · {some}" if some else "")
        short = f"{c['proof']} of {c['places']}" if c["places"] else "none"
    parts = [f"{n} {w}" for n, w in ((c["env"], NOT_TESTED_WORDS["env"]), (c["not_made"] - c["env"], NOT_TESTED_WORDS["agent"])) if n]
    return dict(coverage=cover, short=short, some=some,
                skipped=f"{NOT_TESTED}: " + (" · ".join(parts) if parts else "none"), skipped_split=" · ".join(parts))


# Why a check was not run, in two words every page uses (environment.GROUPS decides which reason is which).
NOT_TESTED_WORDS = {"env": "couldn't run on the agent's machine", "agent": "skipped by the coding agent"}


DECISION_STATES = {"not_followed": "Not carried out", "partly": "Partly carried out", "followed": "Carried out fully"}


def decisions(rev: dict) -> dict:
    """The developer's decisions and the coding agent's assumptions from the latest round that sent either: {items
    (not or partly followed first; "not about this change" left out), assumptions, followed, not_followed, partly,
    recorded (the developer's messages recorded; None when the round does not say), any}. any is False when no round
    carries either: the page shows nothing then."""
    scope = next((rnd["record"].get("round") or {} for rnd in reversed(rev["rounds"])
                  if any(k in (rnd["record"].get("round") or {}) for k in ("decisions", "assumptions"))), {})
    items = [d for d in scope.get("decisions") or () if isinstance(d, dict) and d.get("state") in DECISION_STATES]
    items.sort(key=lambda d: list(DECISION_STATES).index(d["state"]))
    n = Counter(d["state"] for d in items)
    kept = [a for a in scope.get("assumptions") or () if isinstance(a, dict) and a.get("assumption")]
    recorded = scope.get("recorded") if isinstance(scope.get("recorded"), int) else None
    # Judged by the decisions look (a fresh AI reviewer) when the round that sent them says it ran or was carried over.
    rnd = next((r for r in reversed(rev["rounds"]) if (r["record"].get("round") or {}) is scope), None)
    judged = bool(rnd) and any(name == "decisions look" and st in ("ran", "carried") for name, st in rnd["data"].get("agents", ()))
    return dict(items=items, assumptions=kept, followed=n["followed"], not_followed=n["not_followed"], partly=n["partly"],
                recorded=recorded, judged=judged, any=bool(items or kept))


def test_failure(rev: dict) -> dict | None:
    """The failure in the last test run the agent counted, from the latest round that ran tests: {failed, total, round,
    later (round numbers after it that ran no tests), error (the failing line when the record has one)}; None when
    that run had no failure or no counts. Runs are never added up: an agent also runs tests on the base code."""
    tested = next((rnd for rnd in reversed(rev["rounds"])
                   if any(st.get("kind") == "tests" for st in rnd["data"].get("steps", ()))), None)
    counted = [st for st in tested["data"].get("steps", ()) if st.get("kind") == "tests"
               and (st.get("passed") is not None or st.get("failed") is not None)] if tested else []
    last = counted[-1] if counted else None
    if not last or not last.get("failed"):
        return None
    failed, passed = last.get("failed") or 0, last.get("passed") or 0
    return dict(failed=failed, total=failed + passed, round=tested["number"], error=(last.get("error") or "").strip(),
                what=(last.get("what") or "").strip(),
                later=[r["number"] for r in rev["rounds"] if r["number"] > tested["number"]])


def test_words(t: dict) -> str:
    """Which run failed, and what is known and what is not: "The test run in round 1 (poe test) had 1 failure of
    2,448. It was not run again in the later rounds, so it is not known whether that test still fails." """
    one = t["failed"] == 1
    run = f"The test run in round {t['round']}" + (f" ({t['what']})" if t["what"] else "")
    said = f"{run} had {plural(t['failed'], 'failure')} of {t['total']:,}." + (f" Failing: {t['error']}." if t["error"] else "")
    if t["later"]:
        said += (" It was not run again in the later rounds, so it is not known whether "
                 + ("that test still fails." if one else "those tests still fail."))
    return said


def spot_counts(rnd: dict) -> dict | None:
    """What became of a round's risky spots: {places, proof, explained, not_answered, not_checked, kinds: Counter of
    aspects}; None when the round recorded none. From place_counts, so every page counts the same spots."""
    cov = place_counts(rnd or {})
    if cov is None:
        return None
    out = Counter()
    kinds = Counter()
    for aspect, c in cov.items():
        unanswered = c["open"] if "open" in c else max(0, c["asked"] - c["proof"] - c["answered"] - c["skipped"])
        out.update(places=c["places"], proof=c["proof"] + c["named_proof"], explained=c["answered"] + c["named"] - c["named_proof"],
                   not_answered=unanswered, not_checked=c["skipped"])
        kinds[aspect] += c["places"]
    return dict(out, kinds=kinds)


def spot_words(revs: list[dict], one: bool) -> dict:
    """The Risky spots figure: {value ("7 of 8", "none", "not recorded"), sub, places, proof}. sub says what happened,
    in sentences under the figure ("7 of 8"): "For 7 of 8 the coding agent ran a check and saved the output. For the
    other 1 it gave a reason instead."
    (what a spot is: SPOT_WHAT, said above it); never counts by kind (those stay in the review's list)."""
    counts = [c for r in revs if (c := spot_counts(r["latest"]["record"].get("round") or {})) is not None]
    if not counts:
        return dict(value="not recorded", sub="Not recorded by " + ("this review" if one else "these reviews"), places=0, proof=0)
    total = Counter()
    for c in counts:
        total.update({k: v for k, v in c.items() if k != "kinds"})
    if not total["places"]:
        return dict(value="none", sub="None in " + ("this change" if one else "these changes"), places=0, proof=0)
    left = total["places"] - total["proof"]
    said = [f"For {total['proof']} of {total['places']} the coding agent ran a check and saved the output." if total["proof"]
            else "The coding agent saved no check's output for any of them."]
    if total["explained"]:
        said.append(f"For {'the other ' if total['explained'] == left else ''}{total['explained']} it gave a reason instead.")
    said += [f"{n} {w}." for n, w in ((total["not_answered"], "not answered"), (total["not_checked"], "not checked")) if n]
    return dict(value=f"{total['proof']} of {total['places']}", sub=" ".join(said), places=total["places"], proof=total["proof"])


# What a risky spot is, by kind and as a definition (the card's first line): picked by kind, not by where it hurts.
SPOT_WHAT = ("Places CodeCop always asks about, such as database queries, settings, text patterns and entry points. "
             "CodeCop asks the coding agent to check each one.")
STATUS = {"open": "Problems still open", "look": "Needs a look", "clear": "No problem left open"}


def status(rev: dict) -> dict:
    """The review's one status, from the record only (CodeCop never says "safe"): {key, label, reasons}.
    open: a problem from this change is still open. look: none open, and the latest round's `still_open` list (the
    lines the pull request text lists as still open, not-tested checks apart) is not empty, or a developer's decision
    was not or only partly followed. A round stored before the core sent `still_open` has no list: there the last
    counted test run having failed stands in for it. clear: none of these. Problems already in the code before the change
    never count. reasons: (short, long, anchor), the amber line on the review page; notes: a row's sub-line, where
    several `still_open` lines are one count."""
    opened = rev["states"]["open"]
    reasons = []
    if opened and rev["pr_state"] in ("merged", "closed"):
        said = f"{PR_STATES[rev['pr_state']]} with {plural(opened, 'problem')} still open"
        reasons.append((said[0].lower() + said[1:], said, "findings"))
    still = (rev["latest"]["record"].get("round") or {}).get("still_open")
    lines = [line.strip() for line in still if isinstance(line, str) and line.strip()] if isinstance(still, list) else []
    if isinstance(still, list):
        # Gap numbers refer to the stored order, independent of titles and display sorting.
        start = len(reasons)
        for line in lines:
            match = re.match(r"F([1-9]\d*) ", line)
            reasons.append((line, line, f"f-{match[1]}" if match else "covered"))
    elif t := test_failure(rev):
        reasons.append(("a test failed and was not run again" if t["later"] else "a test failed in the last run",
                        test_words(t), "tests"))
    told = decisions(rev)
    if told["not_followed"] or told["partly"]:
        parts = ([f"{told['not_followed']} of the developer's instructions {'was' if told['not_followed'] == 1 else 'were'} not carried out"]
                 if told["not_followed"] else []) + \
                ([f"{told['partly']} {'was' if told['partly'] == 1 else 'were'} only partly carried out" if told["not_followed"] else
                  f"{told['partly']} of the developer's instructions {'was' if told['partly'] == 1 else 'were'} only partly carried out"]
                 if told["partly"] else [])
        short = (plural(told["not_followed"], "instruction") + " not carried out") if told["not_followed"] else \
                (plural(told["partly"], "instruction") + " partly carried out")
        reasons.append((short, ", and ".join(parts) + ".", "decisions"))
    key = "open" if opened else "look" if reasons else "clear"
    # A row's sub-line: several still-open lines become one count; the review page lists them once.
    notes = [short for short, _, _ in reasons]
    if len(lines) > 1:
        notes[start:start + len(lines)] = [f"{len(lines)} things from the latest review round still unanswered"]
    if key == "clear" and test_failure(rev):
        notes.append("last test run had a failure")
    return dict(key=key, label=STATUS[key], reasons=reasons, notes=notes)


# Chart 1 (Overview and organisation home): rows by what a problem would have done; each still-open problem one mark,
# the fixed ones one bar with their number.
CAUGHT_GROUPS = (("Serious", SERIOUS), ("Less serious", ("cost", "user_confusion", "upkeep", "")))
CAUGHT_ALWAYS = SERIOUS + ("user_confusion", "upkeep")  # rows shown even with nothing ("none found")
OPEN_MARKS = 8  # still-open marks in a row before "+N"
BAR_PX, BAR_MAX = 24, 360  # a fixed bar: at most 24 px per problem, the longest row at most 360 px


def bar_px(n: int, top: int, most: int = BAR_MAX) -> float:
    """A value bar's length in px, in proportion down to 1: BAR_PX per problem, scaled down so `top` fits `most`."""
    return round(n * min(BAR_PX, most / top), 1) if n and top else 0


def reviewers(rnd):
    """The looks that answered before the note, then this round's recorded looks and their states."""
    for name in (rnd.get("record", {}).get("round") or {}).get("unnoted", ()):
        yield name, "ran"
    yield from rnd["data"].get("agents", ())


def security_looked(revs: list[dict]) -> bool | None:
    """Whether a security review ran in any of these reviews: True when a round's record says the security look ran
    (or was carried over from an earlier round); False when every review's rounds record their AI reviewers and none
    is it; None when a review's records do not say (older records): then nobody can tell."""
    said = [[name for rnd in r["rounds"] for name, st in reviewers(rnd) if st in ("ran", "carried")]
            for r in revs]
    if any("security look" in names for names in said):
        return True
    if revs and all(any(rnd["data"].get("agents") for rnd in r["rounds"]) for r in revs):
        return False
    return None


def caught(revs: list[dict], older: list[dict], path) -> dict:
    """What the reviews caught: the fixed and open problems of the period's reviews, plus the open problems of earlier
    reviews (Still open counts any age, as the figure always has); problems already in the code are not drawn.
    {groups: [(label, rows)], fixed, open, found, by_round (first, later) or None}; a row: {key, label, marks (the open ones, at most OPEN_MARKS), more
    (open beyond them), fixed, open, width (px of the fixed bar)}; a mark: {title, path (its review page), anchor}.
    Marks and more add up to open, the rows' fixed to fixed."""
    items = [(f, r) for r in revs for f in r["findings"] if f["state"] in ("fixed", "open")] + \
            [(f, r) for r in older for f in r["findings"] if f["state"] == "open"]
    by = defaultdict(list)
    for f, r in items:
        by[f["impact"] if f["impact"] in IMPACTS else ""].append(
            dict(state=f["state"], title=f["title"], path=path(r), anchor=f"#f-{f['n']}" if f.get("n") else ""))
    # Problems already in the code, per impact: not drawn, but a row says how many there are beside its "none".
    old = Counter(f["impact"] if f["impact"] in IMPACTS else "" for f in existing_once(revs))
    top = max((sum(x["state"] == "fixed" for x in v) for v in by.values()), default=0)
    groups = []
    for label, keys in CAUGHT_GROUPS:
        rows = []
        for k in keys:
            if by[k] or old[k] or k in CAUGHT_ALWAYS:
                opened = [x for x in by[k] if x["state"] == "open"]
                fixed = len(by[k]) - len(opened)
                rows.append(dict(key=k, label=IMPACTS[k], marks=opened[:OPEN_MARKS], more=max(0, len(opened) - OPEN_MARKS),
                                 fixed=fixed, open=len(opened), existing=old[k], width=bar_px(fixed, top),
                                 unlooked=k == "security" and security_looked(revs) is False))
        groups.append((label, rows))
    # The round each problem first appeared in (its chain of states starts as many rounds back as it is long): the
    # project's answer to "what did the first version have, what came later". None unless a review had two rounds.
    first = sum(len(f.get("history") or ()) >= len(r["rounds"]) for f, r in items)
    by_round = (first, len(items) - first) if any(len(r["rounds"]) > 1 for _, r in items) else None
    return dict(groups=groups, found=found_words([f for f, _ in items], ("fixed", "open")), by_round=by_round,
                fixed=sum(f["state"] == "fixed" for f, _ in items),
                open=sum(f["state"] == "open" for f, _ in items))


def rounds_words(history: list[str], numbers: list[int]) -> str:
    """Where a problem of the change was found and fixed, for the table's "Review rounds" column: "found in round 1 ·
    fixed in round 2", "found and fixed in round 3", "found in round 1 · still open"; "" for other states. A fix that
    did not hold counts from its last fix. `history` is its state per round, `numbers` those rounds' numbers."""
    if not history or history[-1] not in ("fixed", "open") or len(numbers) != len(history):
        return ""
    found = numbers[0]
    if history[-1] == "open":
        return f"found in round {found} · still open"
    at = len(history) - 1
    while at > 0 and history[at - 1] == "fixed":
        at -= 1
    return f"found and fixed in round {found}" if at == 0 else f"found in round {found} · fixed in round {numbers[at]}"


def found_lead(findings, where: str, many: bool) -> str:
    """When CodeCop's review did not find every fixed and open problem (who_found), the split that keeps its credit
    without taking the agent's: "CodeCop's review found 12 of the 13 problems in this change", or with none of them
    "2 problems were found in these changes, none by CodeCop's reviews". many: over several changes."""
    s = found_split(findings, ("fixed", "open"))
    n, review = s["codecop"] + s["agent"] + s["unknown"], "the reviews" if many else "the review"
    if s["codecop"]:
        return f"{review.capitalize()} found {s['codecop']} of the {plural(n, 'problem')} in {where}"
    return f"{plural(n, 'problem')} {'was' if n == 1 else 'were'} found in {where}, none by {review}"


def who_found(findings) -> bool:
    """True when CodeCop's review found every fixed and open problem in `findings` (or there are none): only then may a
    sentence say "CodeCop's review found"; else it says "were found"."""
    s = found_split(findings, ("fixed", "open"))
    return s["agent"] == 0 and s["unknown"] == 0


def plural(n: int, word: str, many: str = "") -> str:
    return f"{n} {word if n == 1 else many or word + 's'}"


STALE_DAYS = 14


def stale(rev: dict, now) -> bool:
    """Work that has stopped: its pull request is not known to be open (none, closed, or its state not recorded) and
    it had no round for more than STALE_DAYS days. A merged pull request is not stale: it is merged."""
    return rev["pr_state"] not in ("open", "merged") and (now - ui.parse_at(rev["at"])).days > STALE_DAYS


def stands(rev: dict, now) -> str:
    """Where the work stands, the one split every page uses: "merged" (its pull request merged), "stale" or "active"
    (being worked on, or in an open pull request)."""
    return "merged" if rev["pr_state"] == "merged" else "stale" if stale(rev, now) else "active"


def rules_round(rounds: list[dict], by_run: dict) -> dict:
    """The last round that sent business rules (a later round may send none: its rules still hold) and its number;
    every page shows a review's rules from there: {rules_run, rules_round}, None and 0 when no round sent any."""
    rnd = next((r for r in reversed(rounds) if any(x["kind"] == "change" for x in by_run[r["run"]])), None)
    return dict(rules_run=rnd["run"] if rnd else None, rules_round=rnd["number"] if rnd else 0)


def shown_counts(records, rule_records=None) -> dict:
    """How many business rules (from the last round that sent them) and screenshots a round sent, for the project
    page's link to them."""
    rule_records = records if rule_records is None else rule_records
    rules = {(r["body"]["data"]["before"], r["body"]["data"]["after"]) for r in rule_records if r["kind"] == "change"}
    screens = next((_text(r) for r in reversed(records)
                    if r["kind"] == "report" and r["body"]["data"]["field"] == "screens"), [])
    first = next((r["body"]["data"]["after"] for r in rule_records if r["kind"] == "change"), "")
    return dict(rules=len(rules), screens=len(screens) if isinstance(screens, list) else 0, first_rule=first)


def finding_order(f):
    """Surface blockers first, without changing the original finding numbers."""
    return (ORDER.get(f["state"], 9), not f.get("blocker"), f["impact"] not in SERIOUS,
            list(IMPACTS).index(f["impact"]) if f["impact"] in IMPACTS else 99)


def finding(record, items) -> dict:
    data = record["body"]["data"]
    history, seen, cursor, ids, since = [], set(), record, [], record["body"]["at"]
    while cursor and cursor["id"] not in seen:
        seen.add(cursor["id"])
        since = min(since, cursor["body"]["at"])
        history.append(cursor["body"]["data"]["state"])
        ids[:0] = cursor["body"]["data"].get("sources", ())
        cursor = items.get(cursor["body"].get("corrects"))
    history.reverse()
    # Credit whoever first raised it: a later round naming the earlier finding (F1) only continues it.
    groups = [g for g in dict.fromkeys(source_group(s) for s in ids) if g]
    sources = [g for g in groups if g != "F"] or groups
    return dict(id=record["id"], title=data["title"], state=data["state"], impact=data.get("impact", ""), since=since,
                blocker=data["state"] == "open" and value.blocking(data.get("impact"), data.get("blocker")),
                reason=data.get("reason") or "",
                component=(data.get("component") or "").strip(),
                existing=data.get("existing") is True,  # fixed here, and in the code before the change
                where=data.get("where", ""), sources=sources,
                detail=data.get("detail") or "",  # the cause, numbers and code names; the title is short and plain
                screen=data.get("screen"),  # from the screenshots: which of the screens look's questions (SCREEN)
                ids=[k for k in dict.fromkeys(ids) if source_group(k) != "F"] or list(data.get("sources", ())),
                blobs=data.get("blobs", ()), missing=data.get("missing", ()), history=history,
                # Open in an earlier round, fixed by the latest: what the review loop caught and the agent repaired.
                caught=data["state"] == "fixed" and "open" in history[:-1], changed=len(set(history)) > 1,
                raised_by=raisers(ids))


def stopper(step) -> str:
    """What stopped a step that did not finish; "not tried" cannot stop a step that ran, so it says nothing."""
    return "" if step.get("blocked_by") in (None, "", "not_tried") else step["blocked_by"]


def round_steps(steps) -> list[dict]:
    """A round's steps summed per kind, in first-seen order, with what stopped any of them."""
    kinds = {}
    for st in steps:
        entry = kinds.setdefault(st["kind"], dict(kind=st["kind"], seconds=0.0, count=0, stops=Counter(), whats=[]))
        entry["seconds"] += st["seconds"]
        entry["count"] += 1
        if st.get("outcome", "done") != "done":
            why = words(stopper(st), REASONS).lower()
            entry["stops"][("gave up" if st["outcome"] == "gave_up" else "blocked") + (f": {why}" if stopper(st) else "")] += 1
            if st.get("what") and st["what"] not in entry["whats"]:
                entry["whats"].append(st["what"])
    for entry in kinds.values():
        entry["stopped"] = ", ".join(k + (f" ×{n}" if n > 1 else "") for k, n in entry.pop("stops").items())
    return list(kinds.values())


def trail(history: list[str], numbers: list[int]) -> list[tuple[str, str]]:
    """A finding's path through the rounds in one form, [(state, words)]: "Found in round 1", "fixed in round 2",
    "open in round 3"; `history` is its state per round, `numbers` those rounds' numbers, repeats folded."""
    start = numbers[0] if numbers else 1
    out = [("", f"Found in round {start}")]
    last = ""
    for n, state in zip(numbers, history):
        if state == last:
            continue
        last = state
        if n == start and state == "open":
            continue  # found open: "Found in round 1" says it
        word = STATES.get(state, state).lower()
        if n == start and state != "pre_existing":  # found and settled in the same round: one step
            out[0] = (state, f"Found and {word} in round {n}")
            continue
        out.append((state, word if state == "pre_existing" else f"{word} in round {n}"))
    return out


def raisers(ids) -> list[tuple[str, list[str]]]:
    """Who raised a finding, in words, each with the ids it named: [("Second look", ["S1", "S5"]), ...]."""
    groups = {}
    for key in dict.fromkeys(ids):
        group = source_group(key)
        if group == "F":
            continue
        groups.setdefault(words(group, SOURCES) if group else key, []).append(key if group not in ("own", "") else "")
    return [(label, [k for k in keys if k]) for label, keys in groups.items()]


def not_checked_lines(value) -> list[dict]:
    """The published not-checked text: one line each, `what — detail (reason)` when the agent gave a reason."""
    if not isinstance(value, str):
        return []
    lines = []
    for raw in value.removeprefix("Not checked\n").splitlines():
        line = raw.strip().removeprefix("- ").strip()
        if not line:
            continue
        match = re.fullmatch(r"(.*?)\s*\(([a-z][a-z0-9]*(?:_[a-z0-9]+)*)\)", line)
        what, why = (match[1], match[2]) if match else (line, None)
        what, _, detail = what.partition(" — ")
        lines.append(dict(what=what, detail=detail, why=why, reason=words(why, REASONS) if why is not None else ""))
    return lines


def blocks(text: str):
    """A small Markdown subset as (kind, value) blocks; inline text stays plain and is escaped by the template."""
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line == "---":
            continue
        if line.startswith("```"):
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            yield "code", "\n".join(code)
        elif match := re.match(r"^#{1,6} +(.+)", line):
            yield "heading", match[1].strip("*")
        elif line.startswith("|") and i < len(lines) and re.fullmatch(r"[\s|:-]+", lines[i]) and "-" in lines[i]:
            i += 1
            rows = [line]
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            yield "table", [[c.strip() for c in row.strip("|").split("|")] for row in rows]
        elif match := re.match(r"([-*+] |\d+[.)] )", line):
            ordered = match[1][0].isdigit()
            pattern = r"^\d+[.)] " if ordered else r"^[-*+] "
            entries = [line[match.end():]]
            while i < len(lines) and lines[i].strip():
                nxt = lines[i].strip()
                if re.match(pattern, nxt):
                    entries.append(re.sub(pattern, "", nxt))
                elif lines[i].startswith((" ", "\t")) and not re.match(r"[-*+] |\d+[.)] ", nxt):
                    entries[-1] += " " + nxt
                else:
                    break
                i += 1
            yield "ordered" if ordered else "list", entries
        else:
            yield "text", line


def inline(text: str):
    """Split a line into (kind, text) parts: code spans and bold; everything else plain."""
    for n, part in enumerate(re.split(r"(`[^`]+`|\*\*[^*]+\*\*)", text or "")):
        if not part:
            continue
        if n % 2 and part.startswith("`"):
            yield "code", part[1:-1]
        elif n % 2:
            yield "strong", part[2:-2]
        else:
            yield "text", part


def short_title(title: str, detail: str = "") -> tuple[str, str]:
    """A problem as a list row shows it, and what its unfolded row adds: (head, rest). A record with a separate
    `detail` keeps its short title and unfolds the detail. An older record carries everything in its title: the row
    shows its first sentence without the bracketed figures, and unfolds the whole title when that differs."""
    text = " ".join((title or "").split())
    if detail:
        return text, detail
    first = re.split(r"(?<=[.;!?])\s+", text, maxsplit=1)[0]
    head = re.sub(r"\s*\([^()]*\)", "", first)
    if head.count("(") > head.count(")"):  # a bracket the first sentence opened and did not close
        head = head[:head.rfind("(")]
    head = re.sub(r"\s+([,.;:!?])", r"\1", head).strip().rstrip(".;:,")
    if not head or head == text.rstrip(".;:,"):
        return text, ""
    if head == first.rstrip(".;:,"):  # nothing taken out of the first sentence: the rest is what follows it
        rest = text[len(first):].strip().lstrip(".;:,").strip()
        return head, rest[:1].upper() + rest[1:]
    return head, text


def already_fold(n: int) -> str:
    """The fold line of the problems already in the code before a change: "2 problems already in the code before this
    change", the same on the review page and the Problems list."""
    return f"{plural(n, 'problem')} already in the code before this change"


# Why reviews need a look, by the anchor of their first reason (status): said once, then counted.
LOOK_WHY = {"tests": ("a test failed and was not run again", "a failed test"),
            "covered": ("things from the latest review round are still unanswered", "things still unanswered"),
            "decisions": ("an instruction of the developer was not fully carried out", "an instruction of the developer not fully carried out")}


def need_words(revs: list[dict]) -> tuple[str, str] | None:
    """What needs a person, for the line under a page's headline: ("All 4 changes need a look:", "in each, a test failed
    and was not run again.") or ("2 of the 5 changes need a look:", "1 has a failed test, 1 has a decision not
    followed."); None when no review needs a look (status "look")."""
    why = []
    for r in revs:
        st = status(r)
        if st["key"] == "look" and st["reasons"]:
            short, long, anchor = st["reasons"][0]
            why.append((anchor, short if anchor == "tests" else LOOK_WHY.get(anchor, (short,))[0], long))
    if not why:
        return None
    n, total = len(why), len(revs)
    lead = (f"All {n} changes need a look:" if n == total and n > 1 else "The change needs a look:" if total == 1
            else f"{n} of the {total} changes {'needs' if n == 1 else 'need'} a look:")
    kinds = Counter(a for a, *_ in why)
    if len(kinds) == 1:
        if n == 1 and why[0][0] == "decisions":  # the review's own reason: "1 of the developer's instructions was only partly carried out."
            return lead, why[0][2][:1].lower() + why[0][2][1:]
        return lead, (f"in each, {why[0][1]}." if n > 1 else f"{why[0][1]}.")
    return lead, ", ".join(f"{k} {'has' if k == 1 else 'have'} {LOOK_WHY.get(a, (a, a))[1]}" for a, k in kinds.most_common()) + "."
