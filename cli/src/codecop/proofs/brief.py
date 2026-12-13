"""The pull-request comment's proof part, short: what needs a person, and counts that link to the console for the rest.

    #### Proof · Asked 9 · Answered 7 · Problems found 2 · Fixed 1 · Left 1 · Not measured 1
    - **Left** · Panel `web/Panel.tsx:88` · agent says: the empty text is wrong for a search · [view](codecop:change#item-s_…)
    - **Not measured** · list_orders `app/orders.py:40` · its sizes were not measured · [view](codecop:change#item-q_…)
    Screens: 6 states recorded (2 by CodeCop, 4 by the agent) · [view](codecop:change)
    Queries: 2 limits recorded, 1 not measured · [view](codecop:change)
    Expected values: 3 recorded, 1 missing · [view](codecop:expected)

At most MAX_LINES lines need a person: problems left, then open rows that fail the check (not measured, skipped on a
Required answer, no proof), then problems fixed, then rows approved without proof. An agent's words are cut to SAY_MAX
characters; the whole text is on the change page. Links are placeholders (`codecop:change`, `codecop:expected`): the
console's publisher makes them links to the change page and the Knowledge page's list; where no console publishes the
comment they are taken out (`unlink`).
"""

from __future__ import annotations

import re

MAX_LINES = 5
SAY_MAX = 120
CHANGE = "codecop:change"
EXPECTED = "codecop:expected"
WHO = {"codecop": "CodeCop", "agent": "the agent", "person": "a person"}
_LINK = re.compile(r"\[([^\]\n]+)\]\(codecop:(change|expected)(#[\w-]*)?\)")


def unlink(body: str, change_url: str = "", expected_url: str = "") -> str:
    """The comment with its console placeholders made links (`change_url`, `expected_url`), or taken out where there is
    no URL: " · [view](…)" goes, "[text](…)" keeps its text."""
    urls = {"change": change_url, "expected": expected_url}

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
    return out


def section(s: dict | None, cell=str, code=lambda t: f"`{t}`", coverage: bool = False, most: int = MAX_LINES) -> list[str]:
    """The comment's proof part: the strip as its heading, what needs a person (at most MAX_LINES), a count line per
    kind with a link, and with `coverage` one short line of what was looked at."""
    if not s:
        return []
    if s.get("error"):
        return ["", "#### Proof · not listed", f"The list of what this change must prove could not be built: {cell(_cut(s['error'], 200))}."]
    if not s.get("items"):
        return ["", "#### Proof · nothing to prove", cell(_cut(s.get("said") or s.get("coverage") or "No changed screen, query, loop, model call or other code in the files read.", 200))]
    out = ["", f"#### Proof · {headline(s)}"]
    out += person_lines(s, cell, code, most)
    out += count_lines(s, cell)
    if coverage and s.get("coverage"):
        out.append(cell(_cut(s["coverage"], 160)))
    return out
