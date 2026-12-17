"""The pull-request comment's proof part, short: what needs a person, and counts that link to the console for the rest.

    #### Proof · Asked 9 · Answered 7 · Problems found 2 · Fixed 1 · Left 1 · Not measured 1
    - **Left** · Panel `web/Panel.tsx:88` · agent says: the empty text is wrong for a search · [view](codecop:change#item-s_…)
    - **Not measured** · list_orders `app/orders.py:40` · its sizes were not measured · [view](codecop:change#item-q_…)
    Screens: 6 states recorded (2 by CodeCop, 4 by the agent) · [view](codecop:change)
    Queries: 2 limits recorded, 1 not measured · [view](codecop:change)
    Expected values: 3 recorded, 1 missing · [view](codecop:expected)
    Logic: 3 entry points changed · 1 change the description doesn't mention · [view](codecop:change#logic)
    1 security exception added, not confirmed · [view](codecop:exceptions)

At most MAX_LINES lines need a person: problems left, then open rows that fail the check (not measured, skipped on a
Required answer, no proof), then problems fixed, then rows approved without proof. An agent's words are cut to SAY_MAX
characters; the whole text is on the change page. Links are placeholders (`codecop:change`, `codecop:expected`): the
console's publisher makes them links to the change page and the Knowledge page's list; where no console publishes the
comment they are taken out (`unlink`). `codecop:exceptions` is the Knowledge page's list of security exceptions.
"""

from __future__ import annotations

import re

MAX_LINES = 5
SAY_MAX = 120
CHANGE = "codecop:change"
EXPECTED = "codecop:expected"
EXCEPTIONS = "codecop:exceptions"
WHO = {"codecop": "CodeCop", "agent": "the agent", "person": "a person"}
_LINK = re.compile(r"\[([^\]\n]+)\]\(codecop:(change|expected|exceptions)(#[\w-]*)?\)")


def unlink(body: str, change_url: str = "", expected_url: str = "", exceptions_url: str = "") -> str:
    """The comment with its console placeholders made links (`change_url`, `expected_url`), or taken out where there is
    no URL: " · [view](…)" goes, "[text](…)" keeps its text."""
    urls = {"change": change_url, "expected": expected_url, "exceptions": exceptions_url}

    def one(m: re.Match) -> str:
        url = urls.get(m.group(2)) or ""
        return f"[{m.group(1)}]({url}{m.group(3) or ''})" if url else ("" if m.group(1) == "view" else m.group(1))
    return re.sub(r" · (?=\n|$)", "", _LINK.sub(one, body))


def _n(n: int, one: str, many: str = "") -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _cut(text: str, n: int = SAY_MAX) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def recorded_of(items: list[dict]) -> dict:
    """What the change's rows hold, by kind, for the comment's count lines: {screen: {rows, states, recorded, by}, query:
    {rows, limits, not_measured}, approved: [{id, what, where, by}]}. A screen state is recorded when a recording or
    CodeCop's own render stands for it; `by` counts them by who made them."""
    from . import rules
    screens = [it for it in items if it.get("kind") == "screen"]
    by: dict = {}
    states = recorded = 0
    for it in screens:
        for p in it.get("proof") or []:
            states += 1
            if (p.get("evidence") or {}).get("file") or p.get("status") == "shown":
                recorded += 1
                k = p.get("by") or ("codecop" if p.get("status") == "shown" else "agent")
                by[k] = by.get(k, 0) + 1
    queries = [it for it in items if it.get("kind") == "query"]
    limits = sum(1 for it in queries if (it.get("figures") or {}).get("figures"))
    unmeasured = sum(1 for it in queries if rules.FIGURES_STATE in (it.get("must_show") or []) and not (it.get("figures") or {}).get("figures")
                     and not any(p.get("state") == rules.FIGURES_STATE and p.get("status") in ("approved", "not_needed") for p in it.get("proof") or []))
    approved = [{"id": it["id"], "what": it.get("what") or "", "where": it.get("where") or "",
                 "by": next((str(p.get("by_label") or "").removeprefix("agent:") or WHO.get(p.get("by") or "", "") for p in it.get("proof") or []
                             if p.get("status") in ("approved", "not_needed")), "")}
                for it in items if it.get("counted") == "approved" and rules.asks(it)]
    return {"screen": {"rows": len(screens), "states": states, "recorded": recorded, "by": by},
            "query": {"rows": len(queries), "limits": limits, "not_measured": unmeasured}, "approved": approved[:10]}


def headline(s: dict) -> str:
    st = s.get("strip") or {}
    parts = [f"Asked {st.get('asked', 0)}", f"Answered {st.get('answered', 0)}", f"Problems found {st.get('problems', 0)}"]
    if st.get("problems"):
        parts.append(f"Fixed {st.get('fixed', 0)} · Left {st.get('left', 0)}")
    nm = len(s.get("not_measured") or []) or int(((s.get("recorded") or {}).get("query") or {}).get("not_measured") or 0)
    if nm:
        parts.append(f"Not measured {nm}")
    if st.get("approved"):
        parts.append(f"Approved without proof {st['approved']}")
    if s.get("failed"):
        n = sum(1 for r in s.get("rows") or [] if r.get("fails"))
        parts.append(f"**required to merge: {n} open**")
    return " · ".join(parts)


def _word(r: dict) -> str:
    if r.get("problem") == "left":
        from .rules import CONFIRMED, WORDS
        return CONFIRMED if r.get("words") == CONFIRMED else WORDS["not_shown"] if r.get("words") == WORDS["not_shown"] else "Left"
    if r.get("problem") == "fixed":
        return "Fixed"
    if r.get("words") == "Blocker recorded":
        return "Skipped, a Required answer" if r.get("fails") else "Skipped"
    if r.get("states") == ["figures"] or "timings were not given" in str(r.get("why") or ""):
        return "Not measured"
    return r.get("words") or "No proof yet"


def _what(r: dict) -> str:
    """A row's name: a screen's component, a file's name for other code; a query's read as it is."""
    what = str(r.get("what") or "")
    if r.get("kind") in ("screen", "code") and ": " in what:
        what = what.split(": ", 1)[0]
    return _cut(what, 70)


def _why(r: dict) -> str:
    why = str(r.get("why") or "")
    m = re.match(r"Agent says: (?:fixed|left) — (.*)", why, re.S)
    if m:
        return "agent says: " + _cut(m.group(1))
    return _cut(why)


def person_lines(s: dict, cell=str, code=lambda t: f"`{t}`", most: int = MAX_LINES) -> list[str]:
    """What needs a person, one line each: problems left, open rows that fail the check, problems fixed, rows approved
    without proof; at most `most`, then how many more."""
    rank = {"left": 0, "": 1, "fixed": 2}
    seen, rows = set(), []
    for r in sorted((s.get("problems") or []) + [r for r in s.get("rows") or [] if r.get("fails") or r.get("problem")],
                    key=lambda r: (rank.get(r.get("problem") or "", 1), not r.get("fails"))):
        if r["id"] not in seen:
            seen.add(r["id"])
            rows.append(r)
    lines = [f"- **{_word(r)}** · {cell(_what(r))} {code(r.get('where') or '')} · {cell(_why(r))} · "
             f"[view]({CHANGE}#item-{r['id']})" for r in rows]
    for a in ((s.get("recorded") or {}).get("approved") or []):
        if a["id"] not in seen:
            lines.append(f"- **Approved without proof** · {cell(_cut(a['what'], 70))} {code(a['where'])}"
                         + (f" · by {cell(a['by'])}" if a.get("by") else "") + f" · [view]({CHANGE}#item-{a['id']})")
    if len(lines) > most:
        lines = lines[:most] + [f"- {len(lines) - most} more · [view]({CHANGE})"]
    return lines


def count_lines(s: dict, cell=str) -> list[str]:
    rec = s.get("recorded") or {}
    out = []
    sc = rec.get("screen") or {}
    if sc.get("rows"):
        by = sc.get("by") or {}
        who = ", ".join(f"{n:,} by {WHO.get(k, k)}" for k, n in sorted(by.items(), key=lambda kv: (kv[0] != "codecop", kv[0])) if n)
        of = f"{sc.get('recorded', 0):,} of {_n(sc.get('states', 0), 'state')}" if sc.get("recorded", 0) < sc.get("states", 0) else _n(sc.get("recorded", 0), "state")
        out.append(f"Screens: {of} recorded" + (f" ({who})" if who else "") + f" · [view]({CHANGE})")
    q = rec.get("query") or {}
    lim = len(s.get("limits") or []) or int(q.get("limits") or 0)
    nm = len(s.get("not_measured") or []) or int(q.get("not_measured") or 0)
    if q.get("rows") or lim or nm:
        bits = [_n(lim, "limit") + " recorded"] + ([f"{nm:,} not measured"] if nm else [])
        out.append("Queries: " + ", ".join(bits) + f" · [view]({CHANGE})")
    ex = s.get("expected") or {}
    if ex.get("recorded") or ex.get("missing"):
        bits = ([f"{len(ex['recorded']):,} recorded"] if ex.get("recorded") else []) + ([f"{len(ex['missing']):,} missing"] if ex.get("missing") else [])
        out.append("Expected values: " + ", ".join(bits) + f" · [view]({EXPECTED})")
    return out + logic_line(s, cell) + exception_line(s, cell)


def exception_line(s: dict, cell=str) -> list[str]:
    """One line only when the change adds a security exception no person has confirmed (exceptions.change_part)."""
    n = int((s.get("exceptions") or {}).get("unconfirmed") or 0)
    if not n:
        return []
    return [cell(f"{n:,} security exception{'s' if n != 1 else ''} added, not confirmed") + f" · [view]({EXCEPTIONS})"]


def logic_line(s: dict, cell=str) -> list[str]:
    """The change's logic (archmap/change.py) in one line, only when it is a logic change."""
    lg = s.get("logic") if isinstance(s.get("logic"), dict) else None
    if not lg or not lg.get("shown"):
        return []
    from ..archmap.change import comment_line
    line = comment_line(None, "", lg)
    return [cell(line) + f" · [view]({CHANGE}#logic)"] if line else []


def section(s: dict | None, cell=str, code=lambda t: f"`{t}`", coverage: bool = False, most: int = MAX_LINES) -> list[str]:
    """The comment's proof part: the strip as its heading, what needs a person (at most MAX_LINES), a count line per
    kind with a link, and with `coverage` one short line of what was looked at."""
    if not s:
        return []
    if s.get("error"):
        return ["", "#### Proof · not listed", f"The list of what this change must prove could not be built: {cell(_cut(s['error'], 200))}."]
    if not s.get("items"):
        return ["", "#### Proof · nothing to prove", cell(_cut(s.get("said") or s.get("coverage") or "No changed screen, query, loop, model call or other code in the files read.", 200))] \
            + logic_line(s, cell) + exception_line(s, cell)
    out = ["", f"#### Proof · {headline(s)}"]
    out += person_lines(s, cell, code, most)
    out += count_lines(s, cell)
    if coverage and s.get("coverage"):
        out.append(cell(_cut(s["coverage"], 160)))
    return out


def local_review(items: list[dict], own: list[dict] | None = None) -> str:
    """Count findings once per item. A current failing check outranks a reported fix."""
    from . import rules
    checked_ids = set()
    outcomes = {}
    for index, item in enumerate(items):
        proof = item.get("proof") or []
        checked = [p for p in proof if p.get("by") == "codecop"
                   and p.get("basis") != "claimed" and p.get("status") in ("shown", "not_shown", "trade_off")]
        key = item.get("id") or index
        if checked:
            checked_ids.add(key)
        if outcomes.get(key) == "verified":
            continue
        if any(p["status"] == "not_shown" for p in checked):
            outcomes[key] = "verified"
        elif any(p.get("status") == "not_shown" for p in proof):
            outcomes[key] = "left"
        elif problem := rules.problem_of(item):
            outcomes[key] = problem
    for report in own or []:
        key = report.get("item") or report.get("record")
        if not key or report.get("flag") or outcomes.get(key) == "verified":
            continue
        if report.get("found") == "fixed":
            outcomes[key] = "fixed"
        elif report.get("found") == "left":
            outcomes.setdefault(key, "left")
    reviewed = len(checked_ids)
    verified = sum(value == "verified" for value in outcomes.values())
    fixed = sum(value == "fixed" for value in outcomes.values())
    left = sum(value == "left" for value in outcomes.values())
    if not outcomes and not reviewed:
        return ""
    summary = [f"**CodeCop checked {_n(reviewed, 'item')}** · {_n(verified, 'verified problem')} open"]
    if not verified:
        summary = []
    if fixed or left:
        summary.append(f"Agent reports · {fixed} fixed · {left} open")
    return "  \n".join(summary)


def local_verdict(proof: dict) -> str:
    """One public status without free-text reasons."""
    from . import rules
    status = proof.get("status", "missing")
    if proof.get("words") in (rules.SKIPPED, rules.CONFIRMED):
        return proof["words"]
    return {"trade_off": "Shown with trade-off", "not_checked": "Not checked",
            "not_needed": "Not needed"}.get(status, rules.WORDS.get(status, rules.NO_PROOF))


def local_details(items: list[dict], own: list[dict] | None = None, *, stats: str = "") -> str:
    """A bounded replacement for the console drill-down. Never include proof payloads or free-form explanations."""
    def label(value, fallback):
        text = str(value or "")
        return text if re.fullmatch(r"[\w .:/()-]{1,96}", text) and not text.startswith("/") else fallback

    rows = []
    priority = []
    for item in items:
        location = label(item.get("where"), "")
        if ".." in location.split("/") or re.match(r"^[A-Za-z]:", location):
            location = ""
        for proof in item.get("proof") or []:
            result = local_verdict(proof)
            actor = WHO.get(proof.get("by"), "—")
            check = label(item.get("kind"), "check")
            state = label(proof.get("state"), "—")
            target = priority if proof.get("status") in ("not_shown", "blocked", "trade_off", "stale") else rows
            target.append(f"| {check} | `{location or '—'}` | `{state}` | {result} | {actor} |")
    rows = priority + rows
    review = local_review(items, own)
    if not rows:
        return "\n\n".join(filter(None, [review, stats]))
    lines = [f"<details><summary>Proof by state ({len(rows)})</summary>", "", *([stats, ""] if stats else []),
             "| Check | Location | State | Result | By |", "|---|---|---|---|---|", *rows[:50], ""]
    if len(rows) > 50:
        lines.append(f"{len(rows) - 50} more states omitted.\n")
    lines.append("</details>")
    return (review + "\n\n" if review else "") + "\n".join(lines)
