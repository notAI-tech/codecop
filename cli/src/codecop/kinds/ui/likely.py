"""How likely a user hits a frontend problem, and who: the second half of its rating (rank.py rates the harm).

A shown problem can be real and still not worth a person's time: a control rendered only in development or demo
builds, a failure that needs a request to fail right after another one succeeded, input typed in the short window while
a request is in flight, or a browser default the app merely does not override. These are read from what the run already
keeps (no agent call, so old runs replay for free):

  dev_only          the element sits inside markup gated on a development or demo condition (NODE_ENV,
                    import.meta.env.DEV or MODE, __DEV__, a flag or prop named dev/demo), or its component returns early
                    outside development
  browser_default   the problem is the browser's own behaviour that no handler overrides (a file dropped where nothing
                    handles a drop opens the file)
  failed_request    the state needs a request to fail for a reason the user does not cause (a server or network error, a
                    rate limit, a timeout): from the review's state sentence and the probe's mocked answers
  after_success     that failure comes right after another step succeeded (a chain of preconditions)
  timing_window     the state needs input or a click while a request is in flight

Level: dev_only or browser_default -> unlikely; otherwise 0 of the others likely, 1 possible, 2 or more unlikely.
A user's own rejected input (a wrong code, an invalid value) is a normal path, not a failed request.

Severity (the shared values high, medium, low) = the harm's, one step lower when possible, low when unlikely. Shown by
default: a shown problem rated high or medium whose level is likely; the rest is one line of counts with reasons.
"""

from __future__ import annotations

import re
from pathlib import Path

from .risk import _lines

LEVELS = ("likely", "possible", "unlikely")
WHY_WORDS = {"dev_only": "only in development or demo builds", "browser_default": "the browser's default behaviour",
             "failed_request": "needs a request to fail (server, network, rate limit)",
             "after_success": "right after another step succeeded", "timing_window": "needs input while a request is in flight"}
QUALIFIER = {"dev_only": "Only in development or demo builds", "browser_default": "The browser's default, not the app's code",
             "timing_window": "Only in a short timing window", "failed_request": "Only after a request fails"}
LOWER = {"high": "medium", "medium": "low", "low": "low"}
LOOK_BACK = 120         # lines above an element searched for the condition that gates it

# a development or demo condition (not its negation)
_DEV_WORD = r"(?:is|show|enable|enabled|has|use|allow|with)?_?(?:[Dd]ev|DEV|[Dd]evelopment|DEVELOPMENT|[Dd]emo|DEMO)(?=[A-Z_]|\b)\w*"
_DEV_NAME = r"(?<![!A-Za-z0-9_$.])" + _DEV_WORD
DEV_COND = re.compile(
    r"NODE_ENV\s*===?\s*['\"`](?:development|dev|test)['\"`]|NODE_ENV\s*!==?\s*['\"`]production['\"`]|"
    r"['\"`](?:development|dev)['\"`]\s*===?\s*(?:process\.env\.)?NODE_ENV|"
    r"(?<!!)\bimport\.meta\.env\.DEV\b|import\.meta\.env\.MODE\s*===?\s*['\"`]development['\"`]|(?<!!)\b__DEV__\b|"
    r"(?<!!)\b(?:process\.env|import\.meta\.env)\.\w*(?:DEMO|_DEV\b|DEV_)\w*|" + _DEV_NAME)
# a component that returns early outside development
DEV_RETURN = re.compile(r"if\s*\(\s*(?:!\s*(?:import\.meta\.env\.DEV|__DEV__|" + _DEV_WORD + r")|"
                        r"(?:process\.env\.)?NODE_ENV\s*===?\s*['\"`]production['\"`])\s*\)\s*\{?\s*return\s+null")
_GATE = re.compile(r"\{\s*([^{}\n]{1,160}?)\s*(&&|\?)\s*")

_INFRA_TEXT = re.compile(r"(?i)\brate[- ]?limit\w*|too many requests|\bnetwork (?:error|failure|fails|drops)|\boffline\b|"
                         r"\bserver error|\b(?:HTTP|status|an?) 50[0-4]\b|\b50[0-4] (?:error|response|status)|\btime[sd]? ?out\b|\btimeouts?\b|"
                         r"\bservice unavailable\b|\bconnection (?:lost|drops|fails)")
# a mocked answer that is a server or network failure (status codes, an aborted request, error codes in capitals; not
# Playwright's own `timeout` options)
_INFRA_CODE = re.compile(r"status\s*:\s*(?:5\d\d|429|408)\b|\b(?:route|r)\.abort\s*\(|\bRATE_?LIMIT\w*|\bTOO_MANY_REQUESTS\b|"
                         r"\bE(?:TIMEDOUT|CONNRESET|CONNREFUSED)\b|\bNETWORK_?ERROR\b|\bSERVICE_UNAVAILABLE\b|\bINTERNAL_SERVER_ERROR\b")
_SUCCESS = re.compile(r"(?i)\b(?:succeed(?:s|ed)?|success(?:ful(?:ly)?)?|returns? ok|resolves? ok|\w+ ok)\b")
_FAIL = re.compile(r"(?i)\b(?:fails?|failed|returns? (?:an? )?(?:error|\d{3})|errors? out|rejects?|rejected)\b")
_TIMING = re.compile(r"(?i)\bin[- ]flight\b|\b(?:while|during)\b[^.;]{0,50}?\b(?:save|request|fetch|load|submit|mutation|"
                     r"upload|call)\w*\b[^.;]{0,30}?\b(?:pending|in progress|running|outstanding|resolv\w*|unresolved)\b|"
                     r"\bbefore\b[^.;]{0,40}?\b(?:resolves|returns|finishes|completes|responds|settles)\b|\brace condition\b")
_DEFAULT = re.compile(r"(?i)\bbrowser'?s? (?:own )?default\b|\bdefault (?:browser )?behaviou?r\b|"
                      r"\b(?:drop|drops|dropped|dropping|drag\w*)\b[^.;]{0,100}?\b(?:navigat\w*|opens? (?:it|the (?:file|image))|"
                      r"leaves? the (?:page|app)|loads? the file|replac\w* the (?:page|app))")


def dev_only(root: Path | str, e: dict | None) -> bool:
    """The element sits inside JSX gated on a development or demo condition, or its file's component returns null
    outside development (a guard above the element)."""
    if not e:
        return False
    lines = _lines(Path(root), str(e.get("file") or ""))
    at = max(int(e.get("line") or 1), 1) - 1
    if not lines or at >= len(lines):
        return False
    a = max(0, at - LOOK_BACK)
    before = "\n".join(lines[a:at]) + "\n" + lines[at][:len(lines[at]) - len(lines[at].lstrip())]
    if DEV_RETURN.search(before):
        return True
    for m in _GATE.finditer(before):
        cond = m.group(1)
        if not DEV_COND.search(cond) or re.search(r"^\s*!\s*\(?", cond):
            continue
        if _inside(before[m.end():]):
            return True
    return False


def _inside(rest: str) -> bool:
    """The text from a gate's `&&` or `?` to the element: the element is in the gated branch while the bracket the branch
    opened is still open (or the element directly follows the operator)."""
    if not rest.strip(" \t\n("):
        return True
    depth, opened = 0, False
    for ch in rest:
        if ch in "({[":
            depth, opened = depth + 1, True
        elif ch in ")}]":
            depth -= 1
            if depth < 0 or (opened and depth == 0):
                return False
    return depth > 0


def signals(root: Path | str, e: dict | None, p: dict, code: str = "") -> list[str]:
    """The reasons one problem is less likely than a normal path (WHY_WORDS keys), from the element's markup, the review's
    sentences and the probe's code."""
    text = f"{p.get('what') or ''}. {p.get('state') or ''}"
    out = []
    if dev_only(root, e):
        out.append("dev_only")
    if p.get("source") != "generic" and _DEFAULT.search(text):
        out.append("browser_default")
    infra = bool(_INFRA_TEXT.search(text) or _INFRA_CODE.search(code or ""))
    if infra:
        out.append("failed_request")
        s, f = _SUCCESS.search(text), [m.start() for m in _FAIL.finditer(text)]
        if s and any(i > s.start() for i in f):     # the state sentence: a step succeeds, then one fails
            out.append("after_success")
    if p.get("source") != "generic" and _TIMING.search(text):
        out.append("timing_window")
    return out


def level(why: list[str]) -> str:
    if "dev_only" in why or "browser_default" in why:
        return "unlikely"
    n = sum(1 for w in why if w in ("failed_request", "after_success", "timing_window"))
    return LEVELS[min(n, 2)]


def of_problems(root: Path | str, elements: dict, fid: str, probs: list[dict], codes: dict | None = None) -> dict:
    """{level, why}: the most likely of a finding's problems (each read against its own element)."""
    best = None
    for p in probs:
        why = signals(root, elements.get(p.get("element_id") or fid) or elements.get(fid), p,
                      str((codes or {}).get(p.get("ref")) or ""))
        lv = level(why)
        if best is None or LEVELS.index(lv) < LEVELS.index(best["level"]):
            best = {"level": lv, "why": why}
    return best or {"level": "likely", "why": []}


def severity(harm_severity: str, lk: dict | None) -> str:
    lv = (lk or {}).get("level") or "likely"
    if lv == "unlikely":
        return "low"
    return LOWER.get(harm_severity, "low") if lv == "possible" else harm_severity


def qualify(consequence: str, lk: dict | None) -> str:
    """The consequence line with what limits it first ('Only after a request fails: users cannot ...')."""
    why = (lk or {}).get("why") or []
    q = next((QUALIFIER[w] for w in ("dev_only", "browser_default", "timing_window", "failed_request") if w in why), "")
    if not q or not consequence:
        return consequence
    if "after_success" in why and q == QUALIFIER["failed_request"]:
        q = "Only when a request fails right after another step succeeded"
    return f"{q}: {consequence[:1].lower()}{consequence[1:]}"


def not_shown_why(f: dict) -> str:
    """'' when a shown frontend finding is listed by default, else why not: 'low' (its severity) or the likelihood
    level ('possible', 'unlikely'). Findings not shown in the sandbox are 'not_proven' (listed under "not proven")."""
    if not f.get("shown"):
        return "not_proven"
    lk = f.get("likelihood") if isinstance(f.get("likelihood"), dict) else {}
    if lk.get("level") in ("possible", "unlikely"):
        return lk["level"]
    return "low" if f.get("severity") not in ("high", "medium") else ""


HELD_WORDS = {"dev_only": "development or demo only", "browser_default": "browser default", "after_success":
              "a failed request right after a success", "timing_window": "a timing window", "failed_request": "a failed request",
              "low": "rated low"}
_HELD_ORDER = ("dev_only", "browser_default", "after_success", "timing_window", "failed_request")


def held_reason(f: dict) -> str:
    """The one reason a shown finding is not listed by default (HELD_WORDS key), '' when it is listed."""
    why = not_shown_why(f)
    if why in ("", "not_proven"):
        return ""
    if why == "low":
        return "low"
    got = set((f.get("likelihood") or {}).get("why") or [])
    return next((w for w in _HELD_ORDER if w in got), "low")


def held_line(findings: list[dict]) -> str:
    """'Not shown by default: 5 shown problems (2 development or demo only · 1 browser default · 2 rated low)' ('' when
    every shown problem is listed)."""
    n: dict[str, int] = {}
    for f in findings:
        r = held_reason(f)
        if r:
            n[r] = n.get(r, 0) + 1
    if not n:
        return ""
    parts = " · ".join(f"{n[r]} {HELD_WORDS[r]}" for r in (*_HELD_ORDER, "low") if n.get(r))
    total = sum(n.values())
    return f"Not shown by default: {total} shown problem{'s' if total != 1 else ''} ({parts})"
