"""Coverage of the frontend part: per element exactly one state, the counts behind the one line, and the line.

States, first that applies:
  shown                a problem shown (a screenshot and a probe)
  predicted_not_shown  the review predicted a problem; no probe showed it ("not proven", never blocks)
  checked_fine         rendered and checked, nothing found (reviewed too, when the review ran)
  not_rendered         listed and reviewable, not rendered (reason: render not run, needs a database, setup failed...)
  not_reviewed         listed, not reviewed (reason: generated files, the budget...), rendered or not: when the review
                       ran, a rendered element it did not answer for had only the generic checks, never "fine"
The counts add up: elements = shown + predicted + fine + not rendered + not reviewed. `rendered` and `reviewed` are flags
over the same elements (a predicted problem may or may not have rendered).
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

STATES = ("shown", "predicted_not_shown", "checked_fine", "not_rendered", "not_reviewed")
DIR, FILE = "ui", "coverage.json"
# Reason codes: the shared ones (docs/internal/frontend-part.md "Contracts") and two of stage 1 (render_not_run,
# unsupported_file). Words are short: they sit in brackets after a count.
REASON_WORDS = {
    "ui.render_not_run": "render not run",
    "ui.needs_database": "needs a database",
    "ui.render_setup_failed": "render setup failed",
    "ui.out_of_memory": "out of memory",
    "ui.no_render_method": "no render method yet",
    "ui.render_timeout": "not ready in time",
    "ui.generated_file": "generated files",
    "ui.budget": "budget reached",
    "ui.unsupported_file": "unsupported file type",
    "ui.file_not_read": "file not read",
    "ui.review_not_run": "review not run",
    "ui.not_found_on_page": "not found on the rendered page",
}
FILE_REASONS = {"generated files": "ui.generated_file", "unsupported file type": "ui.unsupported_file"}


def element_states(elements: list[dict], findings: list[dict] | None = None, renders: dict | None = None,
                   reviewed: set | None = None, unreviewed_reason: str | dict = "ui.review_not_run") -> list[dict]:
    """[{id, state, reason, rendered, reviewed}] per element. `findings`: [{element_id, shown}]; `renders`: {element id:
    {ok: bool, reason: code}} from the render step (None: the render did not run); `reviewed`: element ids the agent review
    answered (None: the review did not run; no element counts as reviewed). Order: a file not read, shown, predicted,
    then, when the review ran, an element it did not answer for is not reviewed (`unreviewed_reason`, or its entry for the
    element), rendered or not (a rendered one had the generic checks only: 0 shown must not read as checked); then
    rendered and checked (fine), else not rendered (the render's reason)."""
    shown, predicted = set(), set()
    for f in findings or []:
        (shown if f.get("shown") else predicted).add(f.get("element_id"))
    out = []
    for e in elements:
        i = e.get("id")
        r = (renders or {}).get(i) if renders is not None else None
        rendered = bool(r and r.get("ok"))
        was_reviewed = reviewed is not None and i in reviewed
        if e.get("not_reviewed"):
            row = ("not_reviewed", FILE_REASONS.get(e["not_reviewed"], "ui.file_not_read"))
        elif i in shown:
            row = ("shown", "")
        elif i in predicted:
            row = ("predicted_not_shown", "" if rendered else (r or {}).get("reason") or "ui.render_not_run")
        elif reviewed is not None and not was_reviewed:
            row = ("not_reviewed", unreviewed_reason.get(i, "ui.review_not_run") if isinstance(unreviewed_reason, dict) else unreviewed_reason)
        elif rendered:
            row = ("checked_fine", "")
        else:
            row = ("not_rendered", (r or {}).get("reason") or "ui.render_not_run")
        out.append({"id": i, "state": row[0], "reason": row[1], "rendered": rendered or row[0] == "shown",
                    "reviewed": was_reviewed and row[0] != "not_reviewed"})
    return out


def summary(mode: str, elements: list[dict], rows: list[dict], files_not_read: dict | None = None, profile: dict | None = None) -> dict:
    by = Counter(r["state"] for r in rows)
    nr = Counter(r["reason"] for r in rows if r["state"] == "not_rendered")
    nv = Counter(r["reason"] for r in rows if r["state"] == "not_reviewed")
    from .profile import not_run_lines, not_run_short
    return {"schema_version": 1, "mode": mode, "unit": "interactive elements", "elements": len(rows),
            "use_changed_component": sum(1 for e in elements if e.get("change") == "uses a changed component"),
            "reviewed": sum(1 for r in rows if r["reviewed"]), "rendered": sum(1 for r in rows if r["rendered"]),
            "rendered_not_reviewed": sum(1 for r in rows if r["rendered"] and r["state"] == "not_reviewed"),
            "states": {s: by.get(s, 0) for s in STATES}, "not_rendered": dict(nr.most_common()), "not_reviewed": dict(nv.most_common()),
            "files_not_read": {FILE_REASONS.get(k, "ui.file_not_read"): int(v) for k, v in (files_not_read or {}).items() if v},
            "checks_not_run": not_run_lines(profile or {}), "checks_not_run_short": not_run_short(profile or {}), "rows": rows}


def part(s: dict) -> dict:
    """The coverage_parts row: found = elements, judged = shown + predicted + fine, measured = rendered."""
    from ...coverage_parts import _part
    st = s.get("states") or {}
    reasons = Counter({**(s.get("not_rendered") or {})}) + Counter(s.get("not_reviewed") or {})
    return _part("ui", "Interactive elements", "interactive elements", s.get("elements", 0),
                 st.get("shown", 0) + st.get("predicted_not_shown", 0) + st.get("checked_fine", 0), s.get("rendered", 0),
                 reasons, "kind", kind_name="ui")


def _reasons(d: dict, s: dict | None = None) -> str:
    mem = ((s or {}).get("render_setup") or {}).get("memory")
    words = {**REASON_WORDS, **({"ui.out_of_memory": f"out of memory at {mem} ([kinds.ui.render] memory)"} if mem else {})}
    return ", ".join(f"{words.get(k, k.split('.', 1)[-1].replace('_', ' '))} {v:,}" for k, v in d.items())


def clause(s: dict | None, checks: bool = False) -> str:
    """`Frontend: 42 changed elements · 40 reviewed · 31 rendered · 6 problems shown · 3 predicted, not shown · not rendered
    9 (needs a database 5, render setup failed 4) · not reviewed 2 (generated files 2)`; `checks`: the checks not run."""
    if not s:
        return ""
    st = s.get("states") or {}
    nr, nv = sum((s.get("not_rendered") or {}).values()), sum((s.get("not_reviewed") or {}).values())
    used = int(s.get("use_changed_component") or 0)
    parts = [f"Frontend: {s['elements']:,} {'changed ' if s.get('mode') == 'changed' else ''}elements"
             + (f" ({used:,} use a changed component)" if used else ""),
             f"{s.get('reviewed', 0):,} reviewed", f"{s.get('rendered', 0):,} rendered",
             f"{st.get('shown', 0):,} problems shown", f"{st.get('predicted_not_shown', 0):,} predicted, not shown"]
    if nr:
        parts.append(f"not rendered {nr:,} ({_reasons(s['not_rendered'], s)})")
    if nv:
        rnv = int(s.get("rendered_not_reviewed") or 0)
        parts.append(f"not reviewed {nv:,} ({_reasons(s['not_reviewed'])}"
                     + (f"; {rnv:,} of them rendered, generic checks only" if rnv else "") + ")")
    fn = s.get("files_not_read") or {}
    if fn:
        n = sum(fn.values())
        parts.append(f"{n:,} {'file' if n == 1 else 'files'} not read ({_reasons(fn)})")
    rs = s.get("render_setup") or {}
    if rs.get("local_packages"):
        parts.append("rendered with local packages: " + ", ".join(f"{p.get('name')} {p.get('version') or ''}".strip()
                                                                  for p in rs["local_packages"]))
    if rs.get("local_not_used"):
        parts.append("local packages not used (" + "; ".join(rs["local_not_used"])[:200] + ")")
    parts += render_setup_words(rs)
    if checks:
        parts += s.get("checks_not_run") or []
    return " · ".join(parts)


def render_setup_words(rs: dict) -> list[str]:
    """How private packages were supplied (a registry's .npmrc: its hosts only; package sources: the commit used), and
    what no registry served with how to supply it."""
    from ...uirender import npmrc
    out = []
    rc = rs.get("npmrc") or {}
    if rc:
        out.append("installed with a private registry's .npmrc (" + ", ".join(rc.get("hosts") or []) + ")"
                   + (f"; it reads {', '.join(rc['env'])} from the environment, which the sandbox does not have" if rc.get("env") else ""))
    for s in rs.get("package_sources") or []:
        at = f"{s.get('repo')}{'/' + s['subdir'] if s.get('subdir') else ''}@{(s.get('commit') or s.get('ref') or 'files')[:12]}"
        out.append(f"{s.get('name')} {s.get('version') or ''} built from {at}".replace("  ", " ") if s.get("ok")
                   else f"{s.get('name')} not built from {at}: {s.get('why')}"[:300])
    if rs.get("missing_packages"):
        out.append("not served by a registry: " + npmrc.words(rs["missing_packages"]) + "; " + npmrc.HOW)
    return out


def write(out_dir: Path | str, s: dict) -> Path:
    p = Path(out_dir) / DIR / FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(s, indent=1, ensure_ascii=False))
    return p


def load(out_dir: Path | str) -> dict | None:
    """The frontend coverage a scan wrote (the out dir, or an engine directory under it)."""
    top = Path(out_dir)
    for p in [top / DIR / FILE, *sorted(top.glob(f"*/{DIR}/{FILE}"))]:
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            return doc
    return None


# ---- what a changed element must show (the proof list, proofs/items.py) -------------------------------------------------
import re as _re

MUST_SHOW = ("works", "loading", "empty", "error", "long text", "narrow width", "keyboard", "dark mode", "right-to-left")
WAITS = _re.compile(r"\bawait\b|\bfetch\(|\$fetch\(|useMutation|useQuery|useSWR|useFetch|useAsyncData|createResource|\.mutate(?:Async)?\(|"
                    r"\baxios\b|isLoading|isPending|isSubmitting|isFetching|onSubmit|@submit|on:submit|\.then\(")
KEYS = _re.compile(r"\bonKey(?:Down|Up|Press)\b|@key(?:down|up)|on:key(?:down|up)")
LISTS = _re.compile(r"\.map\(|\bv-for=|\{#each\b|<(?:table|tbody|ul|ol)\b|<(?:Table|DataTable|DataGrid|List|VirtualList)\b")


# The changed lines of a screen row that are an error or a loading branch: the change is that state, so it is likely
ERROR_BRANCH = _re.compile(r"\bis(?:Error|Failed)\b|\bonError\b|\.catch\(|\bcatch\s*[({]|[\"'`]error[\"'`]|\berror\b|\bfailed\b|"
                           r"\bcould ?n[o']t\b|role=[\"']alert[\"']|<Alert\b|\bretry\b|\brefetch\(", _re.I)
LOADING_BRANCH = _re.compile(r"\bis(?:Loading|Pending|Fetching|Submitting)\b|[\"'`]loading[\"'`]|<\w*(?:Skeleton|Spinner|Loader)\b|"
                             r"\bloading\b|\bpending\b", _re.I)
# a list drawn by the element itself: its own markup maps over data or hands a component its items
OWN_LISTS = _re.compile(LISTS.pattern + r"|\b(?:items|options|rows|data|entries|results)=\{")


def branches(changed: str) -> list[str]:
    """The states the changed lines themselves are a branch of (`error`, `loading`), in MUST_SHOW's order."""
    got = {"loading": bool(LOADING_BRANCH.search(changed or "")), "error": bool(ERROR_BRANCH.search(changed or ""))}
    return [s for s in MUST_SHOW if got.get(s)]


def must_show(element: dict, checks: dict | None, code: str = "", own: str | None = None, changed: str = "") -> list[str]:
    """The states a changed element must show, in MUST_SHOW's order. `works` always. From the code of its component
    (`code`): `loading` and `error` when it waits on something (a request, a submit); from the changed lines (`changed`):
    `loading` or `error` when they are that branch. `empty` and `long text` when the element draws a list: judged on its
    own markup (`own`) when given, else on `code`; a fixed-label control beside a `.map(` of the same component draws
    no list. From the product profile's checks (profile.checks): `narrow width`, `long text`, `keyboard`, `dark mode`,
    `right-to-left` when the profile says they apply; an element with a key handler, a dialog, a menu or another container is reached by keyboard whatever
    the profile says."""
    on = lambda name: bool(((checks or {}).get(name) or {}).get("run"))     # noqa: E731
    waits = bool(WAITS.search(code or ""))
    lists = bool(OWN_LISTS.search(own)) if own is not None else bool(LISTS.search(code or ""))
    keys = bool(KEYS.search(str(element.get("open_text") or "")))      # the element handles keys itself
    branch = branches(changed)
    want = {"works": True, "loading": waits or "loading" in branch, "error": waits or "error" in branch, "empty": lists, "long text": lists or on("long_text"),
            "narrow width": on("narrow_widths"), "keyboard": on("keyboard_shortcuts") or keys or element.get("kind") == "container",
            "dark mode": on("dark_mode"), "right-to-left": on("rtl")}
    return [s for s in MUST_SHOW if want[s]]


SUBMITS = _re.compile(r"\bonSubmit\b|@submit|on:submit|useMutation|\.mutate(?:Async)?\(|isSubmitting|type=[\"']submit[\"']|"
                      r"method:\s*[\"'](?:POST|PUT|PATCH|DELETE)[\"']")

# ---- the states a changed line touches --------------------------------------------------------------------------------------
# Each changed line of a screen row is read for the states it adds or alters; a row asks the states its lines touch most.
EMPTY_BRANCH = _re.compile(r"\.length\s*(?:===?|!==?|<=?|>)\s*[01]\b|!\s*[\w.?]+\.length\b|\bis(?:Empty|Blank)\b|\bempty\w*\s*=|"
                           r"\bwhenEmpty\b|\w+WhenEmpty\b|<\w*Empty\w*\b|\bEmpty(?:State|Text|Message)\b|\bnoResults?\b|"
                           r"[>\"'`]\s*(?:No|Nothing)\s+[\w ]{0,40}?\b(?:yet|found|match\w*|available|discovered|selected|here|to \w+|results?)\b", _re.I)
LOADING_TOUCH = _re.compile(LOADING_BRANCH.pattern + r"|\baria-busy\b|<Suspense\b|\bfallback=|\bsetLoading\(|\bdisabled=\{[^}]*(?:Fetching|Loading|Pending|Submitting)", _re.I)
LONG_TEXT = _re.compile(r"\btruncate\b|\btext-ellipsis\b|\bellipsis\b|\bline-clamp|\blineClamp\b|\bwhitespace-nowrap\b|\bnowrap\b|"
                        r"\btext-?[oO]verflow|\boverflow-wrap\b|\bwordBreak\b|\bbreak-(?:all|words)\b|\bmax-w-|\bmin-w-|\bw-\[|"
                        r"\bmax[wW]idth\b|\bmin[wW]idth\b|\bwidth:\s*\d|\btitle=\{[^}]*(?:\.join\(|\.(?:name|email|path|value|text|display)\b)|"
                        r"\$\{[^}]*\b(?:search|query|term|email|path|value|text|display|parent)\b|"
                        r"(?<![=\w])\{\s*[\w.?]*\b(?:name|label|title|email|path|description|displayName|fullName|message|comment|summary|filename|fileName|url|value)\s*\}")
# a JSX child that is one expression (`{triggerLabel(field, values)}`), not a spread, a branch, a callback or an object
JSX_TEXT = _re.compile(r"^\s*\{(?!\.\.\.)(?![^}]*(?:&&|\|\||\?|=>))[^{}:]+\}\s*$|>\s*[^<>{}]*\{(?!\.\.\.)[^{}?&|:]+\}[^<>{}]*<")
KEY_TOUCH = _re.compile(KEYS.pattern + r"|\.focus\(|\bautoFocus\b|\btabIndex\b|\baria-activedescendant\b|\baria-expanded\b|\bonOpenChange\b|"
                        r"<(?:Dialog|Modal|Popover|Menu|Dropdown\w*|Combobox|Listbox|Sheet|Drawer|Command)\b|"
                        r"\brole=[\"'](?:dialog|menu|menuitem|listbox|option|combobox|tab|tablist)[\"']|[\"'](?:Escape|ArrowDown|ArrowUp|Enter|Tab)[\"']|"
                        r"\bFocus(?:Scope|Trap)\b|\bonBlur\b|\bonFocus\b|\bfocusable\b")
# a condition on a permission, a role or a flag: the screen has a variant without it
VARIANT = _re.compile(r"\b(is(?:Admin|Owner|Viewer|ReadOnly|Readonly|Editor|Member|Staff|SuperUser|Superuser)|"
                      r"can[A-Z]\w*|has(?:Permission|Role|Access|Scope|Feature|Entitlement)\w*|(?:featureFlags?|flags)\.(?!length\b)\w+|"
                      r"use(?:Feature)?Flags?\(\s*[\"'][\w.-]+[\"']|isFeatureEnabled\(\s*[\"'][\w.-]+[\"']|role\s*===?\s*[\"']\w+[\"'])")
# the states a changed line can touch, in the order of harm when two are touched as often (rank.HARM)
TOUCH_ORDER = ("keyboard", "error", "empty", "loading", "long text")


def variant_name(text: str) -> str:
    """`canEdit`, `flags.newBilling`, `useFlag('new-billing')` -> `new-billing`, `role === 'admin'` -> `admin role`."""
    quoted = _re.search(r"[\"']([\w.-]+)[\"']", text)
    if text.startswith("role"):
        return f"{quoted.group(1)} role" if quoted else "role"
    return quoted.group(1) if quoted else text


def touched(changed: str) -> dict:
    """{state: how many changed lines touch it} for the states the changed lines of a screen row add or alter: an empty
    branch or text (`empty`), an error branch, catch or error prop (`error`), a loading, skeleton, pending or
    disabled-while-fetching (`loading`), truncation, a width or newly rendered user text (`long text`), key handlers,
    focus calls, a dialog or popover opening (`keyboard`), and a condition on a permission, a role or a flag (`<name> off`:
    the screen without it)."""
    n: dict = {}
    for line in (changed or "").splitlines():
        s = line.strip()
        if not s or s.startswith(("//", "import ", "*", "/*")):
            continue
        hit = {"empty": EMPTY_BRANCH.search(s), "error": ERROR_BRANCH.search(s), "loading": LOADING_TOUCH.search(s),
               "long text": LONG_TEXT.search(s) or JSX_TEXT.search(s), "keyboard": KEY_TOUCH.search(s)}
        for k, v in hit.items():
            if v:
                n[k] = n.get(k, 0) + 1
        for name in dict.fromkeys(variant_name(m.group(1)) for m in VARIANT.finditer(s)):
            k = f"{name} off"
            n[k] = n.get(k, 0) + 1
    return n


def required(element: dict, checks: dict | None, code: str = "", limit: int = 3, *, own: str | None = None,
             changed: str = "") -> tuple[list[str], list[str]]:
    """(the states a changed element must show, the other states that apply: worth a look, not required).

    `works` always, then at most `limit` of the states the changed lines (`changed`) touch (touched()): the ones they
    touch most first, ties in TOUCH_ORDER (the harm of the problem each state hides), a variant last. A state the change
    did not touch is never asked: the states its component's code makes possible (must_show: it waits on a request, it
    draws a list, the product profile says it is keyboard-heavy) are hints. `own`: the element's own markup (lists are
    judged on it for the hints)."""
    n = touched(changed)
    rank = {s: i for i, s in enumerate(TOUCH_ORDER)}
    top = sorted(n, key=lambda s: (-n[s], rank.get(s, len(TOUCH_ORDER)), s))[: max(int(limit), 0)]
    every = must_show(element, checks, code, own, changed)
    also = [s for s in list(n) + every if s != "works" and s not in top]
    return ["works"] + top, list(dict.fromkeys(also))
