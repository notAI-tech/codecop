"""The order of frontend findings (docs/internal/frontend-part.md "Ranking of findings"): harm x reach x certainty, a pure
function over the findings, the inventory and the product profile. Shown problems always come before predicted ones.

  harm       loses what the user configured or entered (silently replaced, removed, wiped) 5 > blocks an action (a dead
             handler, a covered control, a wrong request) 4 > saves something other than what the screen shows 3.5 >
             shows wrong or stale data (nothing wrong is saved) 3 > a broken layout at a primary width 2 > cosmetic, or a
             width the product is not made for 1
  reach      a page in the main navigation 3, or a shared component used in N places (1 + log2 N, no cap: 4 places 3,
             21 places 5.4) > an ordinary page 1.5 > a deep or admin-only page 1
  certainty  shown (a screenshot and a probe) 1 > predicted, not shown 0.3
  likelihood likely 1 > possible 0.5 > unlikely 0.2 (likely.py: dev-only markup, a browser default, a failed request,
             a timing window); it also lowers the severity
"""

from __future__ import annotations

import math
import re

HARM = {"loses_data": 5.0, "blocks_action": 4.0, "saves_wrong": 3.5, "wrong_data": 3.0, "layout_primary": 2.0, "cosmetic": 1.0}
HARM_WORDS = {"loses_data": "loses what the user configured or entered", "blocks_action": "blocks an action",
              "saves_wrong": "saves something other than what the screen shows", "wrong_data": "shows wrong or stale data",
              "layout_primary": "broken layout at a primary width", "cosmetic": "cosmetic, or a width the product is not made for"}
# The severity of a shown problem (the shared values: high, medium, low) by its harm, and the one line that says what it
# is worth to a user. Reach orders findings; it does not move the severity. How likely a user hits it does
# (likely.severity: one step lower when possible, low when unlikely).
SEVERITY = {"loses_data": "high", "blocks_action": "high", "saves_wrong": "medium", "wrong_data": "low",
            "layout_primary": "low", "cosmetic": "low"}
CONSEQUENCE = {"loses_data": "Users can lose what they configured or entered, without seeing it happen.",
               "blocks_action": "Users cannot finish what they came to do.",
               "saves_wrong": "What users save is not what the screen showed them.",
               "wrong_data": "The screen shows something other than what is stored; nothing wrong is saved.",
               "layout_primary": "The layout breaks at a width the product is used at.",
               "cosmetic": "Cosmetic: nothing is lost or blocked."}
# A review answer's `wrong_data` read closer (older answers have no finer class): the user's configured or entered content
# silently replaced or removed is loses_data; a wrong, stale or invalid value that is saved is saves_wrong. Words of the
# answer's own sentence, about UI behaviour in general.
_LOSES = re.compile(r"(?i)\b(replac(?:es|ed|ing)|remov(?:es|ed|ing)|drops?|dropped|wip(?:es|ed)|delet(?:es|ed)|overwrit(?:es|ten)|"
                    r"discards?|discarded|los(?:es|t))\b[^.;]{0,40}\b(other|every|all|existing|configured|nested|last added|"
                    r"previous(?:ly)? (?:added|entered|saved)|user's|users')\b")
_SAVES = re.compile(r"(?i)\b(saves|saved|is stored|stored value|never written|is written|is committed|forced to|persists?)\b")


def harm_of_problem(p: dict) -> str:
    """One problem's harm class: the review's (or the generic check's), with `wrong_data` split by what the answer says
    happens to the user's data."""
    h = p.get("harm") if p.get("harm") in HARM else SCENARIO_HARM.get(str(p.get("scenario") or "other"), "cosmetic")
    if h in ("wrong_data", "cosmetic") and p.get("source") != "generic":
        text = f"{p.get('what') or ''}"
        if _LOSES.search(text):
            return "loses_data"
        if h == "wrong_data" and _SAVES.search(text):
            return "saves_wrong"
    return h
SCENARIO_HARM = {"dead_handler": "blocks_action", "covered": "blocks_action", "wrong_request": "blocks_action",
                 "data_lost": "loses_data", "keyboard": "blocks_action", "stale_state": "wrong_data",
                 "wrong_data": "wrong_data", "missing_loading": "wrong_data", "overflow": "layout_primary", "other": "cosmetic"}
CERTAINTY = {"shown": 1.0, "predicted": 0.3}
LIKELY = {"likely": 1.0, "possible": 0.5, "unlikely": 0.2}     # likely.py: how likely a user hits it
NAV = re.compile(r"(?i)(^|/)(nav|navbar|navigation|header|topbar|sidebar|app-?shell|layout|menu-?bar|tab-?bar|bottom-?nav)[^/]*$")
DEEP = re.compile(r"(?i)(^|/)(admin|internal|debug|dev|settings|_[a-z])")
LAYOUT_SCENARIOS = ("overflow",)


def harm_of(f: dict, primary_widths: list[int] | None) -> str:
    """The harm class of a finding: its own `harm_class`, else from its scenario; a layout problem seen only at widths the
    product is not made for is cosmetic."""
    h = f.get("harm_class")
    if h in HARM:
        return h
    h = SCENARIO_HARM.get(str(f.get("scenario") or f.get("rule") or "other"), "cosmetic")
    if h == "layout_primary":
        widths = [int(w) for w in f.get("widths") or [] if str(w).isdigit()]
        if widths and primary_widths and not set(widths) & {int(w) for w in primary_widths}:
            return "cosmetic"
    return h


def reach_of(element: dict | None) -> tuple[float, str]:
    if not element:
        return 1.5, "an element not in the inventory"
    file, route = str(element.get("file") or ""), str(element.get("route") or "")
    uses = int(element.get("uses") or 0)
    stem = re.sub(r"\.[a-z]+$", "", file)
    if NAV.search(stem) or NAV.search(str(element.get("component") or "")):
        return max(3.0, 1.0 + math.log2(max(uses, 1))), "main navigation"
    if uses >= 2:
        return 1.0 + math.log2(uses), f"a shared component used in {uses} places"
    if route and (DEEP.search(route) or route.count("/") >= 3):
        return 1.0, "a deep or admin page"
    return 1.5, "a page" if route else "a component"


def _why_words(f: dict) -> list[str]:
    from .likely import WHY_WORDS
    return [WHY_WORDS.get(w, w) for w in (f.get("likelihood") or {}).get("why") or []]


def rank(findings: list[dict], inventory: list[dict], profile: dict | None = None) -> list[dict]:
    """The findings in order, each with `rank` {n, score, harm, reach, certainty, why}. A finding names its element by
    `element_id` (the inventory record's `id`) and its certainty by `shown` (true) or not. Ties keep their input order."""
    by_id = {e.get("id"): e for e in inventory or []}
    widths = (((profile or {}).get("fields") or {}).get("primary_widths") or {}).get("value") or None
    rows = []
    for i, f in enumerate(findings or []):
        harm = harm_of(f, widths)
        reach, rwhy = reach_of(by_id.get(f.get("element_id")))
        cert = "shown" if f.get("shown") else "predicted"
        lv = (f.get("likelihood") or {}).get("level") or "likely"
        score = HARM[harm] * reach * CERTAINTY[cert] * LIKELY.get(lv, 1.0)
        rows.append((0 if cert == "shown" else 1, -score, i, {**f, "rank": {
            "score": round(score, 3), "harm": harm, "reach": round(reach, 3), "certainty": cert,
            "why": f"{HARM_WORDS[harm]} · {rwhy} · {'shown' if cert == 'shown' else 'predicted, not shown'}"
                   + (f" · {lv}: {', '.join(_why_words(f))}" if lv != "likely" else "")}}))
    out = [r[3] for r in sorted(rows, key=lambda r: r[:3])]
    for n, f in enumerate(out, 1):
        f["rank"]["n"] = n
    return out
