"""The frontend part's pipeline after the inventory (docs/internal/frontend-part.md "Pipeline", stage 2): render profile
(stored, else built by the agent) -> the generic checks at the widths and themes the product profile allows -> the agent
review -> a probe per prediction, run in the render container -> findings, ranked, and one coverage state per element.

Only a problem the render sandbox showed (a screenshot and a probe JSON: a generic check, or the agent's probe that set
`passed: false`) is a finding that can fail a check (`ui.shown`, state blocked). A prediction no probe showed is listed as
"not proven" (`ui.not_proven`, not_judged), never blocks. A probe that ran and passed disproves its prediction: no finding.

Files under <out>/ui/ (besides the inventory's): render.json and render/ (the generic render, uirender/run.py), review.json
(the agent's answer per element), prove/ (the probes' render) and prove.json (per prediction: its probe and what it
showed), artifacts/<finding id>/ (the evidence files a finding names), coverage.json.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from . import likely, rank as rank_mod, review as rv, states
from ... import kinds as K

SETTINGS = {
    "review_per_call": 8,               # elements per review call
    "prove_per_call": 4,                # predictions per probe call
    "rendered_weight": 2.0,             # review order: a file with a rendered element counts this many times its risk
    "review_call_usd": 1.0,             # one review call at most
    "prove_call_usd": 1.0,              # one probe call at most
    "max_problems_per_element": 3,
    "max_proofs": 40,                   # predictions given a probe per run (ranked); the rest stay "not proven (budget)"
    "probe_repairs": 1,                 # a probe that threw is sent back once with the sandbox's error text
    "profile_focus": 40,                # elements named to the render-profile step (per build or extension)
    "profile_extend_min": 1,            # a stored agent-built profile is extended when this many listed elements have no
                                        # target (once per element and profile version; 0 or a large number: never)
    "compare_base": False,              # PR check: run a shown probe on the base commit too (ui.shown_on_base)
    "generic_findings": True,           # a generic check's problem on a listed element is a finding (shown)
    "merge_by_cause": True,             # predictions with one cause (the review's `where`) on several elements: one finding
    "cause_lines": 2,                   # two `where`s in the same file within this many lines are one cause
    "blank_share": 0.995,               # an evidence screenshot whose commonest colour covers this share of the pixels
    "blank_colours": 16,                # and that has fewer distinct colours is a blank page: its problem is not shown
}
# a render reason (uirender REASONS) -> the coverage code of an element not rendered
RENDER_CODE = {"runtime_not_available": "ui.render_setup_failed", "no_lockfile": "ui.render_setup_failed",
               "install_failed": "ui.render_setup_failed", "stage_failed": "ui.render_setup_failed", "too_large": "ui.render_setup_failed",
               "render_setup_failed": "ui.render_setup_failed", "page_failed": "ui.render_setup_failed",
               "out_of_memory": "ui.out_of_memory", "timeout": "ui.render_timeout", "needs_backend": "ui.needs_database",
               "not_in_profile": "ui.no_render_method", "unsupported_framework": "ui.no_render_method",
               "element_not_found": "ui.not_found_on_page", "hidden": "ui.not_found_on_page", "element_limit": "ui.not_found_on_page"}
CHECK_SCENARIO = {"overflow": "overflow", "covered": "covered", "no_handler": "dead_handler", "console_error": "other",
                  "no_name": "other", "not_focusable": "keyboard"}
CHECK_HARM = {"overflow": "layout_primary", "covered": "blocks_action", "no_handler": "blocks_action", "console_error": "wrong_data",
              "no_name": "cosmetic", "not_focusable": "blocks_action"}
NATIVE = {"button", "a", "input", "textarea", "select", "summary", "option"}
PHONE_MAX = 767


def settings_of(cfg: dict | None) -> dict:
    out = dict(SETTINGS)
    for k, v in (cfg or {}).items():
        if k in SETTINGS and v is not None:
            out[k] = type(SETTINGS[k])(v) if not isinstance(SETTINGS[k], bool) else bool(v)
    return out


def render_settings(cfg: dict | None) -> dict:
    """`[kinds.ui] render` (a table) over uirender.DEFAULTS."""
    r = (cfg or {}).get("render")
    return dict(r) if isinstance(r, dict) else {}


def variants(product: dict | None) -> tuple[list[int], list[str]]:
    """The widths and themes the product profile allows: its primary widths (a phone width only when narrow widths are a
    check that runs) and light, plus dark when dark mode is a check that runs."""
    checks = (product or {}).get("checks") or {}
    w = [int(x) for x in (((product or {}).get("fields") or {}).get("primary_widths") or {}).get("value") or [1440, 1054]
         if str(x).isdigit()]
    if not (checks.get("narrow_widths") or {}).get("run"):
        w = [x for x in w if x > PHONE_MAX]
    themes = ["light"] + (["dark"] if (checks.get("dark_mode") or {}).get("run") else [])
    return sorted(set(w or [1440, 1054]), reverse=True), themes


# A phone as the device (its width), not a phone or mobile number a form edits: "on a phone", "phone width", "mobile
# layout", "390px" match; "the phone field", "Phone digits", "mobile number" do not.
PHONE_WORDS = re.compile(r"\b(?:[2-6]\d\d|7[0-5]\d|76[0-7])\s*(?:px|css px|pixels?)\b|\bhandsets?\b|"
                         r"\b(?:on|at|from)\s+(?:a\s+|the\s+|small\s+|narrow\s+)*(?:phone|mobile)s?\b(?!\s*(?:number|no\b|field|input|digits?))|"
                         r"\b(?:phone|mobile)[- ](?:widths?|screens?|viewports?|layouts?|views?|sizes?|breakpoints?|devices?|browsers?)\b", re.I)


def allowed(problem: dict, widths: list[int], themes: list[str]) -> bool:
    """A predicted problem the profile does not rule out: a phone width only when phone width is checked (a person set
    mobile), dark only with dark mode. A prediction with no width field that names a phone width or a phone in what fails
    or the state that shows it is a phone-width prediction too."""
    phone = any(x <= PHONE_MAX for x in widths)
    w = problem.get("width")
    if isinstance(w, int) and w <= PHONE_MAX and not phone:
        return False
    if not phone and not isinstance(w, int) and PHONE_WORDS.search(f"{problem.get('what') or ''} {problem.get('state') or ''}"):
        return False
    return not (problem.get("theme") == "dark" and "dark" not in themes)


# --- the render profile and the generic render ------------------------------------------------------------------------

def _focus_of(e: dict) -> dict:
    return {"id": e["id"][:10], "file": e.get("file"), "label": e.get("element")}


def unreached(root: Path, elements: list[dict], profile: dict, rendered: set | None = None) -> list[dict]:
    """The elements no target of the profile reaches (its file is not the target's or one it imports), counting only the
    targets in `rendered` when given: what "no render method" would be after the render."""
    prof = profile if rendered is None else {**profile, "targets": [t for t in profile.get("targets") or [] if t.get("id") in rendered]}
    reached = reach(root, prof)
    return [e for e in elements if not _targets_for(e, prof, None, reached)]


def profile_todo(ctx, elements: list[dict], st: dict) -> tuple[str, list[dict]]:
    """What the render-profile step has to do before this run's render: ("build", focus) when no usable profile is stored
    (none, or one whose every call stopped), ("extend", focus) when an agent-built one reaches none of some listed elements
    it was never asked for under this profile version, else ("", []). Free (no call): `questions` uses it so the step runs
    even when every review and probe answer replays from storage."""
    from ...uirender import profile as P
    got = P.load(ctx.out_dir)
    els = elements[: int(st["profile_focus"])]
    if not isinstance(got, dict) or not isinstance(got.get("targets"), list):
        return "build", els
    tries = (got.get("built") or {}).get("tries") or []
    if not got.get("targets") and not got.get("not_renderable") and tries and all(t.get("error") for t in tries):
        return "build", els        # every agent call failed (its cap): nothing was decided
    if cannot_render(got):         # built again once a .npmrc or package source is set
        return ("build", els) if (got.get("built") or {}).get("setup") != stage_setup_key(ctx) else ("", [])
    built = got.get("built")
    if not isinstance(built, dict):
        return "", []              # written by a person (no `built`): used as it is
    asked = set(built.get("asked") or []) if built.get("version") == P.VERSION else set()
    miss = [e for e in unreached(ctx.root, elements, got) if e["id"][:10] not in asked]
    if int(st["profile_extend_min"]) > 0 and len(miss) >= int(st["profile_extend_min"]):
        return "extend", miss[: int(st["profile_focus"])]
    return "", []


def render_profile(ctx, runner, elements: list[dict], product: dict | None, st: dict, log) -> tuple[dict | None, dict | None]:
    """The stored render profile (the runner writes the hosted one to <out>/ui/render_profile.json), built by the agent
    when none is usable, or extended for the listed elements it reaches none of (profile_todo); None when there is
    neither. Second: the build's last render when it is of the profile kept (the generic render need not run again)."""
    from ...uirender import profile as P
    got = P.load(ctx.out_dir)
    todo, focus = profile_todo(ctx, elements, st)
    usable = isinstance(got, dict) and isinstance(got.get("targets"), list)
    if todo != "build" and (not todo or runner is None):
        return (got if usable else None), None      # as stored (an extension needs the agent)
    if runner is None:
        return None, None
    widths, themes = variants(product)
    base = got if todo == "extend" else None
    rst = render_settings(ctx.settings)
    cap, why = profile_cap(runner, rst)
    if why:
        log(f"ui: render profile step capped at ${cap:.2f} ({why})")
    res = P.build(ctx.root, ctx.out_dir, runner, focus=[_focus_of(e) for e in focus], widths=widths, themes=themes,
                  settings={**rst, "profile_budget_usd": cap}, base=base,
                  unreached=lambda prof, ok: [_focus_of(e) for e in unreached(ctx.root, focus, prof, ok)])
    if not res.get("saved", True):
        log(f"ui: render profile {'extension' if base else 'build'} stopped ({res.get('stopped')}, ${res['spent_usd']:.2f}); "
            f"nothing saved, the next run builds it again")
        return res["profile"], None
    after = unreached(ctx.root, elements, res["profile"], set(res["rendered"]))
    log(f"ui: render profile {'extended' if base else 'built'} ({res['tries']} calls, ${res['spent_usd']:.2f}): "
        f"{len(res['rendered'])} targets render, {len(res['failed'])} do not; {len(elements) - len(after)} of {len(elements)} "
        f"listed elements have a target that renders")
    last = res.get("summary") or {}
    same = [t.get("target") for t in last.get("targets") or []] == [t.get("id") for t in res["profile"].get("targets") or []] \
        and last.get("widths") == widths and last.get("themes") == themes and not res["failed"]     # no error: the last try's
    return res["profile"], (last if same and last.get("targets") else None)


def run_of(runner):
    """The run budget's ledger (budget.Run) behind a BudgetRunner, None without one (no budget, a test's runner)."""
    run = getattr(runner, "run_", None)
    return run if run is not None and getattr(run, "budget", None) is not None else None


def profile_cap(runner, rst: dict) -> tuple[float, str]:
    """What the render profile step may spend this run, and why when the run budget cut it: its own cap
    (`profile_budget_usd`), at most `profile_share` of what the run has left, and never so much that the review cannot
    make its first call afterwards (the review's call floor, budget.call_floor). One large profile call once took most of a
    pull request's budget and left nothing for the review."""
    from ...uirender import settings as rs_of
    from ... import budget as budget_mod
    st = rs_of(rst)
    own = float(st["profile_budget_usd"])
    run = run_of(runner)
    if run is None:
        return own, ""
    left = max(float(run.left(P_STEP) or 0.0), 0.0)
    floor = budget_mod.call_floor(run, rv.REVIEW_STEP)
    cap = round(max(min(own, left * min(max(float(st["profile_share"]), 0.0), 1.0), left - floor), 0.0), 2)
    if cap >= own:
        return own, ""
    return cap, (f"{float(st['profile_share']):.0%} of the ${left:.2f} the run has left, keeping ${floor:.2f} for the "
                 f"review's first call; [kinds.ui.render] profile_share")


def keep_for_probes(runner) -> None:
    """Keep one probe call's floor of the run budget while the review runs, once the review's own first call is covered:
    a review that would spend everything leaves its predictions with no probe, and only a probe can show a problem."""
    from ... import budget as budget_mod
    run = run_of(runner)
    if run is None:
        return
    left = max(float(run.left(rv.REVIEW_STEP) or 0.0), 0.0)
    run.keep(rv.PROVE_STEP, max(min(budget_mod.call_floor(run, rv.PROVE_STEP), left - budget_mod.call_floor(run, rv.REVIEW_STEP)), 0.0))


def release_probes(runner) -> None:
    run = run_of(runner)
    if run is not None:
        run.keep(rv.PROVE_STEP, 0.0)


P_STEP = "ui_render_profile"


def stage_setup_key(ctx) -> str:
    from ...uirender import settings as rs, stage
    return stage.setup_key(rs(render_settings(ctx.settings)))


def cannot_render(profile: dict | None) -> bool:
    """The render profile says nothing of the repository can render (no lockfile, the install failed): no probe can run."""
    p = profile or {}
    return not p.get("targets") and any((n or {}).get("what") == "the repository" for n in p.get("not_renderable") or [])


def generic(ctx, profile: dict, product: dict | None) -> dict:
    """The generic checks over every target of the render profile, at the profile's widths and themes (uirender.run)."""
    from ...uirender.run import render
    if cannot_render(profile):          # the install failed or there is no lockfile: not tried again for every render
        nr = (profile.get("not_renderable") or [{}])[0] or {}
        why = str(nr.get("why") or "")
        return {"ok": False, "reason": why.split(":")[0] or "render_setup_failed", "detail": why[:600], "targets": [],
                "setup": {"missing_packages": nr["missing_packages"]} if nr.get("missing_packages") else {}}
    widths, themes = variants(product)
    return render(ctx.root, ctx.out_dir, profile, widths=widths, themes=themes, settings=render_settings(ctx.settings))


def target_results(base: Path, summary: dict | None) -> dict[str, dict]:
    """{target id: its result.json} (or {state, reason} when it has none) of a render's out dir."""
    from ...uirender.run import SAFE_ID
    out = {}
    for t in (summary or {}).get("targets") or []:
        p = Path(base) / "ui" / "render" / SAFE_ID.sub("_", str(t.get("target"))) / "result.json"
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            doc = None
        if not isinstance(doc, dict) or doc.get("state") != t.get("state"):     # a render that wrote no file: an older one's
            doc = {"target": t.get("target"), "state": t.get("state") or "not_rendered", "reason": t.get("reason") or "",
                   "detail": t.get("detail") or "", "elements": []}
        out[t["target"]] = doc
    if summary is not None and not summary.get("ok"):
        for k in out:
            out[k].setdefault("reason", summary.get("reason") or "render_setup_failed")
    return out


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _route_re(route: str):
    if not route or route == "(shared)":
        return None
    pat = re.sub(r"\\\[\\\[?\\\.\\\.\\\.[^/]*?\\\]\\\]?", ".*", re.escape(route))      # [...slug]
    pat = re.sub(r"\\\[[^/]*?\\\]|:[A-Za-z_]\w*", "[^/]+", pat)
    return re.compile("^" + pat.rstrip("/") + "/?(\\?.*)?$")


def reach(root: Path, profile: dict, depth: int = 3) -> dict[str, tuple[set, set]]:
    """{target id: (its own files, the files those import within `depth` levels)}: a harness shows its component's file and
    the local components it renders; a dev-server target the route files its path matches and what they import."""
    from .inventory import Resolver, Source, parse_imports, route_of
    src = Source(root)
    res = Resolver(src)
    app = (profile.get("app_dir") or "").strip("/")
    memo: dict[str, list[str]] = {}

    def imports(f: str) -> list[str]:
        if f not in memo:
            raw = src.read(f) or b""
            memo[f] = [p for p in (res.resolve(f, spec) for spec, _ in parse_imports(raw.decode("utf8", "replace")).values()) if p]
        return memo[f]
    out = {}
    for t in profile.get("targets") or []:
        own: set = set()
        if t.get("method") == "harness" and t.get("component"):
            own.add(os.path.normpath(os.path.join(app, t["component"])) if app else os.path.normpath(t["component"]))
        elif t.get("method") == "dev_server":
            path = str(t.get("path") or "/").split("?")[0]
            for f in src.paths:
                rr = _route_re(route_of(f)) if (not app or f.startswith(app + "/")) else None
                if rr is not None and rr.match(path) and re.search(r"(page|layout|index|\+page|\+layout)\.\w+$", f):
                    own.add(f)
                elif re.search(r"(^|/)(layout|\+layout)\.\w+$", f) and (not app or f.startswith(app + "/")):
                    # a layout wraps every page below its folder (Next app router, SvelteKit): a prefix of the path
                    lr = _route_re(route_of(f))
                    pre = lr.pattern[1:].split("/?(")[0] if lr is not None else None
                    if pre is not None and re.match("^" + pre + "(/|$)", path):
                        own.add(f)
        seen, edge = set(own), set(own)
        for _ in range(depth):
            edge = {g for f in edge for g in imports(f)} - seen
            seen |= edge
        out[t["id"]] = (own, seen)
    return out


def _targets_for(e: dict, profile: dict, answer: dict | None, reached: dict[str, tuple[set, set]]) -> list[tuple[str, str]]:
    """[(target id, how)]: how is `own` (the target renders the element's file), `usage` (the element is a usage of the
    component the target renders: it stands for the controls inside, inventory grouping rule 4) or `reached` (the target
    renders a file that imports the element's file). The review's named target comes first."""
    out = []
    f = str(e.get("file") or "")
    used = str(e.get("target") or "").split("::")[0]
    named = (answer or {}).get("target")
    tgt = {t.get("id"): t for t in profile.get("targets") or []}
    order = [named] if named in reached else []
    order += [t for t in reached if t != named]
    for tid in order:
        own, seen = reached[tid]
        if f in own:
            out.append((tid, "own"))
        elif used and used in own and str(e.get("tag") or "") not in NATIVE:
            out.append((tid, "usage"))
        elif f in seen or tid == named or str(e.get("id") or "")[:10] in {str(x)[:10] for x in tgt.get(tid, {}).get("elements") or []}:
            out.append((tid, "reached"))      # (or the profile names the element for the target: a routed page's files)
    rank = {"own": 0, "usage": 1, "reached": 2}
    return sorted(dict.fromkeys(out), key=lambda x: (x[0] != named, rank[x[1]]))


# a UI kit's component name -> the ARIA role its control has (a listed `<Switch>` is a role=switch on the page)
KIT_ROLE = {"button": "button", "iconbutton": "button", "link": "link", "tab": "tab", "switch": "switch", "toggle": "switch",
            "checkbox": "checkbox", "radio": "radio", "input": "textbox", "textarea": "textbox", "textfield": "textbox",
            "select": "combobox", "combobox": "combobox", "autocomplete": "combobox", "slider": "slider", "menuitem": "menuitem",
            "option": "option", "segmentcontrol": "radio", "segmentedcontrol": "radio"}


def _names(e: dict) -> tuple[str, str]:
    """(the element's own component name when it is a component, not a DOM tag; the component it sits in)."""
    tag = str(e.get("tag") or "")
    sym = str(e.get("target") or "").split("::")[-1] if "::" in str(e.get("target") or "") else ""
    own = tag if tag[:1].isupper() else ""
    return own or sym, str(e.get("component") or "")


def _dom_match(e: dict, rendered: list[dict], own_harness: bool) -> dict | None:
    """The rendered element that is this listed one: by its label (text or accessible name), narrowed to the controls its
    component renders when the driver named their components (`owners`, React); with no usable label, by the component
    (the element's own, or the one it sits in) and the role its kit component has. None: not on the page."""
    tag = str(e.get("tag") or "")
    label = e.get("label") or ""
    label = "" if label.startswith(("i18n:", "expr:")) else _norm(label)
    if "{" in label:        # text with an expression in it ("Show all {n}"): its literal part
        label = max((x.strip() for x in re.split(r"\{[^}]*\}?", label)), key=len, default="")
        label = label if len(label) >= 3 else ""
    ok_tag = (lambda d: d.get("tag") == tag) if tag in NATIVE else (lambda d: True)
    own, within = _names(e)
    role = KIT_ROLE.get(re.sub(r"[^a-z]", "", tag.lower()), "") if tag[:1].isupper() else ""

    def narrow(ds: list[dict]) -> list[dict]:
        for test in ((lambda d: own in (d.get("owners") or []) and within in (d.get("owners") or [])) if own and within else None,
                     (lambda d: own in (d.get("owners") or [])) if own else None,
                     (lambda d: within in (d.get("owners") or [])) if within else None):
            if test is not None and (got := [d for d in ds if test(d)]):
                return got
        return ds
    if label:
        exact = [d for d in rendered if ok_tag(d) and label in (_norm(d.get("name")), _norm(d.get("text")))]
        part = [d for d in rendered if ok_tag(d) and len(label) >= 3 and (label in _norm(d.get("name")) or label in _norm(d.get("text")))]
        got = narrow(exact or part)
        if got:
            return got[0]
    if own_harness and tag in NATIVE and not label:
        same = [d for d in rendered if d.get("tag") == tag]
        if len(same) == 1:
            return same[0]
    # by component: the element's own component's controls, else (a native tag or a kit control) the controls of the
    # component it sits in with its tag or role
    if any(d.get("owners") for d in rendered):
        if own and not role:
            got = [d for d in rendered if own in (d.get("owners") or [])]
            got = [d for d in got if within in (d.get("owners") or [])] or got
            if got and not label:
                return got[0]
        if within and (tag in NATIVE or role) and not label:
            got = [d for d in rendered if within in (d.get("owners") or []) and (d.get("tag") == tag if tag in NATIVE else d.get("role") == role)]
            got = [d for d in got if own in (d.get("owners") or [])] or got if own else got
            # a native control with no literal label (a mapped list's `{s}`): only the one control of its tag there is it;
            # the first of several would be another control (a list item in a closed menu matched the menu's trigger)
            if got and (len(got) == 1 or tag not in NATIVE):
                return got[0]
    return None


def map_elements(root: Path, elements: list[dict], profile: dict | None, results: dict[str, dict],
                 answers: dict | None = None) -> dict[str, dict]:
    """Per listed element: {ok, reason, target, key, problems} where it rendered (a generic-check row of the render) or why
    not (a coverage code). A container (form, dialog, menu) counts as rendered when a target that shows it rendered."""
    out = {}
    reached = reach(root, profile) if profile is not None else {}
    for e in elements:
        if profile is None:
            out[e["id"]] = {"ok": False, "reason": "ui.render_not_run"}
            continue
        tids = _targets_for(e, profile, (answers or {}).get(e["id"]), reached)
        _, within_c = _names(e)
        tids += [(tid, "reached") for tid, r in results.items() if (tid, "own") not in tids and all(x[0] != tid for x in tids)
                 and r.get("state") == "rendered" and within_c and (r.get("components") or {}).get(within_c)]
        if not tids:
            nr = [x for x in profile.get("not_renderable") or [] if isinstance(x, dict) and x.get("reason") == "needs_backend"
                  and (str(e.get("file") or "") in str(x.get("what") or "") or e["id"][:10] in str(x.get("what") or ""))]
            # `what` names the file, or the ids the profile step was given (_focus_of: the first 10 characters)
            out[e["id"]] = {"ok": False, "reason": "ui.needs_database" if nr else "ui.render_setup_failed" if cannot_render(profile)
                            else "ui.no_render_method"}
            continue
        best = None
        for tid, how in tids:
            res = results.get(tid) or {}
            if res.get("state") != "rendered":
                best = best or {"ok": False, "reason": RENDER_CODE.get(res.get("reason") or "", "ui.render_setup_failed"), "target": tid}
                continue
            if how == "usage":      # the component's own render: every control in it is this usage's
                probs = [{**p, "on": d.get("name") or d.get("text") or d.get("tag")} for d in res.get("elements") or []
                         for p in d.get("problems") or []]
                best = {"ok": True, "reason": "", "target": tid, "key": None, "problems": probs}
                break
            if e.get("kind") == "container" and how in ("own", "reached") and "floats" in str(e.get("evidence") or ""):
                # a fixed or sticky layer: the controls it covers on this page are its problems (the generic `covered` check
                # names a fixed or sticky cover)
                probs = [{**p, "on": d.get("name") or d.get("text") or d.get("tag")} for d in res.get("elements") or []
                         for p in d.get("problems") or [] if p.get("check") == "covered" and (p.get("detail") or p).get("top_floats")]
                best = {"ok": True, "reason": "", "target": tid, "key": None, "problems": probs}
                break
            if e.get("kind") == "container" and how == "own":
                best = {"ok": True, "reason": "", "target": tid, "key": None, "problems": []}
                break
            t = next((x for x in profile.get("targets") or [] if x.get("id") == tid), {})
            d = _dom_match(e, res.get("elements") or [], how == "own" and t.get("method") == "harness")
            if d is not None:
                best = {"ok": True, "reason": "", "target": tid, "key": d.get("key"), "problems": d.get("problems") or [],
                        "dom": {k: d.get(k) for k in ("tag", "role", "name", "text")}}
                break
            own, _ = _names(e)
            mounted = int((res.get("components") or {}).get(own) or 0) if own else 0
            literal = e.get("label") and not str(e["label"]).startswith(("i18n:", "expr:"))
            # a component usage's label is often a prop (an aria-label of a group, a heading's text), not a control's
            # name: it counts as rendered when its component is mounted at least as often as the file uses it there
            same = sum(1 for x in elements if x.get("tag") == e.get("tag") and x.get("component") == e.get("component")
                       and x.get("file") == e.get("file")) if literal and str(e.get("tag") or "")[:1].isupper() else 0
            if mounted and (not literal or mounted >= same > 0):
                # its component is mounted on the page and has no control the checks list (a chart, a cell): rendered
                best = {"ok": True, "reason": "", "target": tid, "key": None, "problems": [], "match": "component"}
                break
            if best is None or not best.get("ok"):
                best = {"ok": False, "reason": "ui.not_found_on_page", "target": tid}
        out[e["id"]] = best or {"ok": False, "reason": "ui.no_render_method"}
    return out


def notes(mapping: dict[str, dict]) -> dict[str, str]:
    """The render's facts per element, in the words the review prompt gives them."""
    out = {}
    for i, m in mapping.items():
        if not m.get("ok"):
            out[i] = f"not rendered ({states.REASON_WORDS.get(m.get('reason'), m.get('reason') or '?')})"
        elif m.get("problems"):
            out[i] = f"rendered on target {m['target']}; generic checks found: " + "; ".join(
                f"{p['check']} at {p.get('width')}px {p.get('theme')}" for p in m["problems"])
        else:
            out[i] = f"rendered on target {m['target']}" + ("; generic checks fine" if m.get("key") else "")
    return out


# --- predictions and probes --------------------------------------------------------------------------------------------

def predictions(ctx, elements: list[dict], answers: dict[str, dict], widths: list[int], themes: list[str]) -> tuple[list[dict], int]:
    """[{ref, key, element, problem, target}] for every problem the review predicted that the profile does not rule out, in
    rank order (harm x reach), and how many the profile ruled out."""
    by = {e["id"]: e for e in elements}
    rows, ruled_out = [], 0
    for eid, a in answers.items():
        e = by.get(eid)
        if e is None or a.get("verdict") != "problem":
            continue
        for p in a.get("problems") or []:
            if not allowed(p, widths, themes):
                ruled_out += 1
                continue
            rows.append({"element": e, "problem": p, "target": a.get("target") or "", "key": rv.prediction_key(ctx, e, p)})
    ranked = rank_mod.rank([{"element_id": r["element"]["id"], "scenario": r["problem"]["scenario"],
                             "harm_class": rank_mod.harm_of_problem({**r["problem"], "source": "probe"}), "widths": [r["problem"]["width"]] if r["problem"].get("width") else [],
                             "_i": i} for i, r in enumerate(rows)], elements, None)
    out = [rows[f["_i"]] for f in ranked]
    for n, r in enumerate(out, 1):
        r["ref"] = f"p{n}"
    return out, ruled_out


def _probe_job(preds: list[dict], probes: dict[str, dict], profile: dict) -> tuple[dict, list[dict]]:
    """The render profile with the probes' new targets, and the probes for run.render."""
    prof = json.loads(json.dumps(profile))
    ids = {t.get("id") for t in prof.get("targets") or []}
    job = []
    for p in preds:
        rec = probes.get(p["ref"]) or {}
        if not rec.get("code"):
            continue
        nt = rec.get("new_target")
        if isinstance(nt, dict) and nt.get("id") and nt["id"] not in ids:
            prof.setdefault("targets", []).append(nt)
            ids.add(nt["id"])
        if rec.get("target") not in ids:
            continue
        job.append({"id": p["ref"], "target": rec["target"], "code": rec["code"], "element": p["element"].get("element") or "",
                    **({"width": rec["width"]} if rec.get("width") else {}), **({"theme": rec["theme"]} if rec.get("theme") else {})})
    return prof, job


def run_probes(ctx, root: Path, base: Path, profile: dict, job: list[dict], product: dict | None) -> dict[str, dict]:
    """The probes rendered (only their targets, generic clicks off); {probe id: {ok, error, result, artifacts, base}}."""
    from ...uirender.run import render
    if not job:
        return {}
    widths, themes = variants(product)
    ws = sorted({int(p.get("width") or widths[0]) for p in job}, reverse=True)
    ts = sorted({p.get("theme") or themes[0] for p in job}, key=lambda t: t != "light")
    for p in job:
        p.setdefault("width", widths[0])
        p.setdefault("theme", themes[0])
    st = {**render_settings(ctx.settings), "max_clicks": 0, "max_shots": 0}
    summary = render(root, base, profile, targets=sorted({p["target"] for p in job}), widths=ws, themes=ts, probes=job, settings=st)
    out = {}
    for tid, res in target_results(base, summary).items():
        for pr in res.get("probes") or []:
            w = next((p.get("width") for p in job if p["id"] == pr["id"]), None)     # the width it ran at (named files)
            out[pr["id"]] = {**pr, "base": str(base), "width": w}
        if res.get("state") != "rendered":
            for p in job:
                if p["target"] == tid and p["id"] not in out:
                    out[p["id"]] = {"id": p["id"], "ok": False, "error": f"the target did not render: {res.get('reason')}: "
                                    f"{str(res.get('detail') or '')[-800:]}", "artifacts": [], "base": str(base)}
    return out


def probe_state(r: dict | None, st: dict | None = None) -> str:
    """shown (ran, passed false, a screenshot), fine (ran, passed true), no_precondition (the probe measured that its
    precondition did not take effect: neither shown nor disproved), blank (passed false, but every screenshot is a blank
    page: not shown), or error."""
    if not r or not r.get("ok"):
        return "error"
    if (r.get("result") or {}).get("precondition") is False:
        return "no_precondition"
    passed = (r.get("result") or {}).get("passed")
    if passed is False and any(a.get("kind") == "screenshot" for a in r.get("artifacts") or []):
        # a blank or near-uniform page (it never rendered) shows nothing, whatever the probe said
        return "blank" if blank_shots(Path(r.get("base") or "."), r.get("artifacts"), st) else "shown"
    return "fine" if passed is True else "error"


def blank_shots(base: Path, arts: list[dict] | None, st: dict | None = None) -> dict | None:
    """The first screenshot's stats when every screenshot among `arts` is blank or near-uniform (uirender.blank, the
    limits `[kinds.ui] blank_share` and `blank_colours`), else None."""
    from ...uirender import blank
    st = st or SETTINGS
    shots = [a for a in arts or [] if a.get("kind") == "screenshot"]
    got = [blank.is_blank(Path(base) / a["path"], float(st.get("blank_share", blank.SHARE)), int(st.get("blank_colours", blank.COLOURS)))
           for a in shots]
    return got[0] if shots and all(got) else None


BLANK_WHY = "its screenshot is a blank page ({colours} colours, one covers {pct}%): the page did not render, so nothing was shown"


def prove(ctx, runner, preds: list[dict], profile: dict, product: dict | None, st: dict, log) -> dict[str, dict]:
    """Probes for the predictions (stored ones replayed, new ones asked when a runner is given), run in the render container,
    the ones that threw sent back once with the error. {ref: {state, probe, run}}."""
    keep, new = [], 0
    for p in preds:     # a stored probe replays free; at most max_proofs new ones per run (a top-up gets the next ones)
        if ctx.answer(p["key"]) is not None:
            keep.append(p)
        elif new < int(st["max_proofs"]):
            keep.append(p)
            new += 1
    preds = keep
    stop = None
    if runner is not None:
        try:
            probes = rv.write_probes(ctx, runner, preds, profile, st, log=log)
        except rv.Stop as e:        # a budget stop mid-way: the probes written so far are stored and still run
            stop, runner = e, None
    if runner is None:
        probes = {p["ref"]: got for p in preds if (got := ctx.answer(p["key"])) is not None}
    widths, _ = variants(product)
    off = {r for r, rec in probes.items() if isinstance((rec or {}).get("width"), int) and rec["width"] <= PHONE_MAX
           and not any(x <= PHONE_MAX for x in widths)}      # the probe chose a phone width the profile turns off
    base = Path(ctx.out_dir) / "ui" / "prove"
    prof, job = _probe_job([p for p in preds if p["ref"] not in off], probes, profile)
    ran = run_probes(ctx, ctx.root, base, prof, job, product)
    for _ in range(int(st["probe_repairs"]) if runner is not None else 0):
        bad = [p for p in preds if p["ref"] in probes and p["ref"] not in off and probes[p["ref"]].get("code")
               and probe_state(ran.get(p["ref"]), st) == "error"]
        if not bad:
            break
        prev = {p["ref"]: {"probe": probes[p["ref"]], "error": (ran.get(p["ref"]) or {}).get("error") or "it did not call probe.set "
                           "with passed, or took no screenshot"} for p in bad}
        try:
            fixed = rv.write_probes(ctx, runner, bad, profile, st, previous=prev, log=log)
        except rv.Stop as e:        # what ran stays; the stop is raised after the results are kept
            stop, fixed = e, None
        if not fixed:
            break
        probes.update(fixed)
        prof, job = _probe_job(bad, probes, profile)
        again = run_probes(ctx, ctx.root, Path(ctx.out_dir) / "ui" / "prove-repair", prof, job, product)
        ran.update(again)
    out = {}
    for p in preds:
        rec = probes.get(p["ref"])
        out[p["ref"]] = {"state": "not_applicable" if p["ref"] in off else "cannot" if rec and rec.get("cannot")
                         else probe_state(ran.get(p["ref"]), st) if rec else "no_probe", "probe": rec, "run": ran.get(p["ref"])}
    if stop is not None:
        raise ProveStopped(out, stop)
    return out


class ProveStopped(Exception):
    """An agent call in prove stopped (the budget): `proved` holds what the stored and written probes showed."""
    def __init__(self, proved: dict, cause: Exception):
        super().__init__(str(cause))
        self.proved, self.cause = proved, cause


def compare_base(ctx, preds: list[dict], proved: dict, profile: dict, product: dict | None, log) -> None:
    """The shown probes run again on the base commit's files (git archive into a temporary folder: nothing checks out
    or runs a hook): a probe that fails there too marks its prediction `on_base`."""
    from ... import changed as changed_mod
    scope = changed_mod.ACTIVE
    ref = (scope or {}).get("base") or (scope or {}).get("ref") if isinstance(scope, dict) else ""
    shown = [p for p in preds if proved.get(p["ref"], {}).get("state") == "shown"]
    if not ref or not shown:
        return
    tmp = Path(tempfile.mkdtemp(prefix="codecop-ui-base-"))
    try:
        arch = subprocess.run(["git", "-C", str(ctx.root), "archive", "--format=tar", ref], capture_output=True, timeout=300)
        if arch.returncode != 0:
            log(f"ui: the base commit could not be read ({arch.stderr.decode('utf-8', 'replace')[:200]}); not compared")
            return
        subprocess.run(["tar", "-x", "-C", str(tmp)], input=arch.stdout, capture_output=True, timeout=300, check=True)
        probes = {p["ref"]: proved[p["ref"]]["probe"] for p in shown}
        prof, job = _probe_job(shown, probes, profile)
        ran = run_probes(ctx, tmp, Path(ctx.out_dir) / "ui" / "base", prof, job, product)
        for p in shown:
            proved[p["ref"]]["on_base"] = probe_state(ran.get(p["ref"]))
    except (OSError, subprocess.SubprocessError) as e:
        log(f"ui: base comparison stopped ({type(e).__name__}: {e})")
    finally:
        _drop_volume(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _drop_volume(root: Path) -> None:
    """The cache volume the base folder's render made (one per folder): removed with it."""
    try:
        from ...uirender import settings as rsettings, stage
        from ... import exec as X
        rt = X.runtime()
        if rt:
            vol = stage.volume_of(root, rsettings())
            subprocess.run([rt, "volume", "rm", "-f", vol], capture_output=True, timeout=120)
    except Exception:       # noqa: BLE001 -- cleanup only
        pass


# --- findings and coverage ---------------------------------------------------------------------------------------------

def _keep(out_dir: Path, src: Path, fid: str, name: str, kind: str) -> dict | None:
    """A render file copied to ui/artifacts/<finding id>/<name> (a free name), as an evidence artifact."""
    from ...uirender import artifact
    if not src.is_file():
        return None
    d = Path(out_dir) / "ui" / "artifacts" / re.sub(r"[^a-z0-9]", "", fid.lower())
    d.mkdir(parents=True, exist_ok=True)
    stem, ext = name.rsplit(".", 1)
    dest, n = d / name, 2
    while dest.exists():
        dest, n = d / f"{stem}-{n}.{ext}", n + 1
    shutil.copyfile(src, dest)
    return artifact(Path(out_dir), dest, kind)


def _generic_problem(out_dir: Path, fid: str, p: dict, st: dict | None = None) -> dict:
    d = p.get("detail") or {}
    words = {"overflow": f"overflows its box at {p.get('width')}px ({str(p.get('how') or d.get('how') or '').replace('_', ' ')})",
             "covered": f"covered by another element at {p.get('width')}px ({str(d.get('top') or '')[:80]})",
             "no_handler": "looks clickable and does nothing (no handler)",
             "console_error": "a console error on click: " + str((d.get("errors") or [""])[0])[:120],
             "no_name": "has no accessible name", "not_focusable": "clickable, not reachable by keyboard"}.get(p["check"], p["check"])
    if p.get("on"):     # a usage of a component: the control inside it that showed the problem
        words = f"\"{str(p['on'])[:40]}\" {words}"
    arts = []
    for a in p.get("artifacts") or []:
        theme = "dark" if (p.get("theme_seen") or p.get("theme")) == "dark" else "light"     # what the image shows
        name = f"screenshot-{int(p.get('width') or 0)}-{theme}.png" if a["kind"] == "screenshot" else f"probe-{p['check']}.json"
        got = _keep(out_dir, Path(out_dir) / a["path"], fid, name, a["kind"])
        if got:
            arts.append(got)
    bl = blank_shots(Path(out_dir), arts, st)
    return {"source": "generic", "check": p["check"], "scenario": CHECK_SCENARIO.get(p["check"], "other"),
            "harm": CHECK_HARM.get(p["check"], "cosmetic"), "what": words, "width": p.get("width"), "theme": p.get("theme_seen") or p.get("theme"),
            "shown": not bl, "artifacts": [] if bl else arts,
            **({"not_proven": BLANK_WHY.format(colours=bl["colours"], pct=round(100 * bl["top_share"], 1))} if bl else {})}


def no_probe_why(profile: dict | None, done: dict, ran_agent: bool, max_proofs: int, n_preds: int) -> str:
    """Why a prediction has no probe, in words: what stopped the probe step (the render setup, the budget, the probe
    limit), so a reader sees whether a top-up would do anything."""
    if profile is None:
        return "not proven: no render profile (nothing was rendered)"
    if cannot_render(profile):
        why = str(((profile.get("not_renderable") or [{}])[0] or {}).get("why") or "")
        return "not proven: render setup failed (" + (why.split(":")[0].replace("_", " ") or "the install") + "), no probe could run"
    if done.get("stopped"):
        return "not proven: the budget stopped the run before its probe (a top-up proves it)"
    if not ran_agent:
        return "not proven: no probe stored and no agent this run"
    if n_preds > max_proofs:
        return f"not proven: past this run's probe limit ([kinds.ui] max_proofs = {max_proofs}; a top-up probes the next ones)"
    return "not proven: no probe was written"


def _probe_problem(out_dir: Path, fid: str, pred: dict, got: dict, no_probe: str = "", st: dict | None = None) -> dict:
    p, run = pred["problem"], got.get("run") or {}
    arts = []
    base = Path(run.get("base") or out_dir)
    for a in run.get("artifacts") or []:
        src = base / a["path"]
        if a["kind"] == "probe":
            # the probe file with the code that made it and what it was to show: a person can read how it was shown
            try:
                doc = json.loads(src.read_text())
                doc.update({"code": (got.get("probe") or {}).get("code"), "prediction": p.get("what"), "state": p.get("state"),
                            "expect": (got.get("probe") or {}).get("expect")})
                tmp = src.with_suffix(".full.json")
                tmp.write_text(json.dumps(doc, indent=1))
                src = tmp
            except (OSError, ValueError):
                pass
            name = f"probe-{p.get('scenario') or 'other'}.json"
        else:
            pr = got.get("probe") or {}
            theme = run.get("theme_seen") or run.get("theme") or pr.get("theme") or "light"     # what the image shows
            name = f"screenshot-{int(run.get('width') or pr.get('width') or 0)}-{'dark' if theme == 'dark' else 'light'}.png"
        k = _keep(out_dir, src, fid, name, a["kind"])
        if k:
            arts.append(k)
    shown = got.get("state") == "shown"
    out = {"source": "probe", "ref": pred["ref"], "scenario": p.get("scenario") or "other", "harm": p.get("harm") or "",
           "what": p.get("what"), "state": p.get("state"), "where": p.get("where"), "width": p.get("width"), "theme": p.get("theme"),
           "confidence": p.get("confidence"), "shown": shown, "artifacts": arts if shown else []}
    if not shown:
        out["not_proven"] = {"no_probe": no_probe or "no probe was written",
                             "cannot": f"no probe: {(got.get('probe') or {}).get('cannot', '')}"[:300],
                             "no_precondition": "the probe could not set up the state that would show it (its precondition did not take effect)",
                             "error": "the probe did not run: " + str((run or {}).get("error") or "no result")[:300]}.get(got.get("state"), got.get("state"))
        bl = blank_shots(Path(out_dir), arts, st) if got.get("state") in ("blank", "error", "no_precondition") else None
        if bl:          # the probe's own words stay; the blank page says why
            out["not_proven"] = ("" if got.get("state") == "blank" else out["not_proven"] + "; ") \
                + BLANK_WHY.format(colours=bl["colours"], pct=round(100 * bl["top_share"], 1))
    if got.get("on_base") is not None:
        out["on_base"] = got["on_base"] == "shown"
    return out


def build_findings(ctx, elements: list[dict], mapping: dict, preds: list[dict], proved: dict, product: dict | None,
                   st: dict, no_probe: str = "") -> list[dict]:
    """One finding per element with a problem shown (blocked, ui.shown or ui.shown_on_base) or only predicted (not_judged,
    ui.not_proven), ranked (rank.py). A disproved prediction (its probe passed) is no finding."""
    by_el: dict[str, list[dict]] = {}
    for e in elements:
        fid = e["id"]
        m = mapping.get(fid) or {}
        if st["generic_findings"]:
            for p in m.get("problems") or []:
                by_el.setdefault(fid, []).append(_generic_problem(ctx.out_dir, fid, p, st))
    for pred in preds:
        got = proved.get(pred["ref"]) or {"state": "no_probe"}
        if got.get("state") in ("fine", "not_applicable"):     # disproved, or a phone-width probe the profile turns off
            continue
        by_el.setdefault(pred["element"]["id"], []).append(_probe_problem(ctx.out_dir, pred["element"]["id"], pred, got, no_probe, st))
    rows = []
    els = {e["id"]: e for e in elements}
    codes = {ref: (got.get("probe") or {}).get("code") or "" for ref, got in proved.items()}
    widths, _ = variants(product)
    if st.get("merge_by_cause", True):
        by_el = merge_by_cause(by_el, els, int(st.get("cause_lines", 2)))
    for fid, probs in by_el.items():
        e = els[fid]
        shown = [p for p in probs if p["shown"]]
        for p in probs:         # the finer class (loses / saves wrong / shows wrong): what the rating says to a user
            p["harm"] = rank_mod.harm_of_problem(p)
        # the worst of its shown problems (all of them when none is shown): a merged finding is rated by its worst cause
        top = sorted(shown or probs, key=lambda p: -rank_mod.HARM.get(p.get("harm") or rank_mod.harm_of(p, widths), 1))[0]
        # how likely a user hits it (likely.py): dev-only markup, a browser default, a failed request, a timing window
        lk = likely.of_problems(ctx.root, els, fid, shown or probs, codes)
        rows.append({"element_id": fid, "shown": bool(shown), "scenario": top["scenario"], "likelihood": lk,
                     "harm_class": top.get("harm") or None, "widths": [p["width"] for p in (shown or probs) if p.get("width")],
                     "_e": e, "_p": probs, "_top": top})
    out = []
    for r in rank_mod.rank(rows, elements, product):
        e, probs, top = r.pop("_e"), r.pop("_p"), r.pop("_top")
        fid = e["id"]
        shown = [p for p in probs if p["shown"]]
        if shown:
            base = all(p.get("on_base") for p in shown if p["source"] == "probe") and any(p["source"] == "probe" for p in shown) \
                and all(p["source"] == "probe" for p in shown)
            o = K.outcome("ui", "blocked", "ui.shown_on_base" if base else "ui.shown", source="sandbox",
                          evidence={"problems": len(shown), "rendered_at": sorted({p.get("width") for p in shown if p.get("width")})})
        else:
            o = K.outcome("ui", "not_judged", "ui.not_proven", source="claimed",
                          evidence={"why": "; ".join(sorted({p.get("not_proven") or "" for p in probs}))[:300]})
        harm = r["rank"]["harm"]
        lk = r["likelihood"]
        sev = likely.severity(rank_mod.SEVERITY.get(harm, "low"), lk) if shown else "low"
        consequence = likely.qualify(rank_mod.CONSEQUENCE.get(harm, ""), lk)
        arts = [a for p in shown for a in p.get("artifacts") or []]
        # the other elements one cause showed on (merge_by_cause): each is still its own coverage row
        at = {}
        for p in probs:
            if p.get("element_id") and p["element_id"] != fid:
                other = els[p["element_id"]]
                a = at.setdefault(p["element_id"], {"element_id": p["element_id"], "element": other.get("element"),
                                                    "file": other.get("file"), "line": other.get("line"), "shown": False})
                a["shown"] = a["shown"] or bool(p["shown"])
        f = K.finding("ui", id=fid, title=f"{e.get('element')}{f' (and {len(at)} more)' if at else ''}: {top.get('what')}"[:200],
                      site={"file": e.get("file"), "line": e.get("line"), "symbol": e.get("component") or ""}, outcome=o,
                      proof=K.proof(source="sandbox", measures=[]) if shown else None, harm="correctness", severity=sev,
                      confidence="high" if shown else str(top.get("confidence") or "low"),
                      summary=("; ".join(p["what"] for p in shown) if shown else f"predicted, not shown: {top.get('what')}")[:300],
                      extra={"element": e.get("element"), "element_id": fid, "scenario": r["scenario"], "harm_class": harm,
                             "likelihood": lk,
                             "consequence": consequence if shown else f"If shown: {consequence[:1].lower()}{consequence[1:]}",
                             "shown": bool(shown), "widths": r.get("widths") or [], "rank": r["rank"],
                             "problems": [{k: v for k, v in p.items() if k != "artifacts"} | {"files": [a["path"] for a in p.get("artifacts") or []]}
                                          for p in probs],
                             "route": e.get("route") or "", "change": e.get("change") or "",
                             **({"also_at": list(at.values())} if at else {}),
                             **({"evidence": {"artifacts": arts}} if arts else {})})
        out.append(f)
    return out


def element_rows(found: list[dict]) -> list[dict]:
    """[{element_id, shown}] per element with a problem, before merge_by_cause: coverage counts every element."""
    rows = [{"element_id": f["element_id"], "shown": f["shown"]} for f in found]
    for f in found:
        rows += [{"element_id": a["element_id"], "shown": a["shown"]} for a in f.get("also_at") or []]
    return rows


_CAUSE = re.compile(r"\s*`?([\w@.\-/\[\]()]+\.[A-Za-z0-9]+):(\d+)(?:\s*[-–]\s*(\d+))?")


def cause_of(p: dict) -> tuple[str, int, int] | None:
    """The review's `where` (file:line or file:a-b of the cause) as (file, first, last); None without one."""
    m = _CAUSE.match(str(p.get("where") or ""))
    if not m:
        return None
    a = int(m[2])
    return m[1].lstrip("./"), a, max(a, int(m[3] or a))


def merge_by_cause(by_el: dict[str, list[dict]], els: dict[str, dict], lines: int = 2) -> dict[str, list[dict]]:
    """{element id: problems} regrouped so that predictions with one cause on several elements are one finding. One cause:
    the review's `where` names the same file and lines within `lines` of each other (the agent names the cause's line, not
    the element's). The group's finding is the element whose problems all have that cause (a shown one first); its
    problems name the element each came from. An element with another cause too keeps that in its own finding, and a
    group where every element has another cause too is not merged: different causes never share a finding."""
    items = [(fid, i, c) for fid, probs in by_el.items() for i, p in enumerate(probs)
             if p.get("source") == "probe" and (c := cause_of(p))]
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a in range(len(items)):
        fa, la, ha = items[a][2]
        for b in range(a + 1, len(items)):
            fb, lb, hb = items[b][2]
            if fa == fb and la <= hb + lines and lb <= ha + lines:
                parent[find(a)] = find(b)
    groups: dict[int, list[int]] = {}
    for x in range(len(items)):
        groups.setdefault(find(x), []).append(x)
    moved: dict[tuple[str, int], str] = {}
    for g in groups.values():
        members = list(dict.fromkeys(items[x][0] for x in g))
        if len(members) < 2:
            continue
        mine = {(items[x][0], items[x][1]) for x in g}
        pure = [m for m in members if all((m, i) in mine for i in range(len(by_el[m])))]
        if not pure:
            continue
        owner = sorted(pure, key=lambda m: (not any(by_el[m][i]["shown"] for i in range(len(by_el[m]))), members.index(m)))[0]
        for m, i in mine:
            moved[(m, i)] = owner
    if not moved:
        return by_el
    out: dict[str, list[dict]] = {}
    for fid, probs in by_el.items():
        for i, p in enumerate(probs):
            to = moved.get((fid, i), fid)
            q = {**p, "element_id": fid, "element": (els.get(fid) or {}).get("element")} if (fid, i) in moved else p
            out.setdefault(to, []).append(q)
    return out


def coverage(ctx, mode: str, elements: list[dict], unread: dict, product: dict | None, mapping: dict, found: list[dict],
             reviewed: set | None, unreviewed: str, extra: dict) -> dict:
    """coverage.json: one state per element (states.py) and the counts of this stage's steps."""
    rows = states.element_states(elements, findings=element_rows(found),
                                 renders={i: {"ok": m.get("ok"), "reason": m.get("reason")} for i, m in mapping.items()},
                                 reviewed=reviewed, unreviewed_reason=unreviewed)
    s = states.summary(mode, elements, rows, unread, product)
    s.update(extra)
    states.write(ctx.out_dir, s)
    return s


def save(out_dir: Path, name: str, doc) -> None:
    p = Path(out_dir) / "ui" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))


def counts(mapping: dict, proved: dict, preds: list[dict], ruled_out: int, results: dict) -> dict:
    by_check = Counter(p["check"] for m in mapping.values() for p in m.get("problems") or [])
    mapped_keys = {(m.get("target"), m.get("key")) for m in mapping.values() if m.get("key")}
    unmapped = sum(len(d.get("problems") or []) for tid, r in results.items() for d in r.get("elements") or []
                   if (tid, d.get("key")) not in mapped_keys)
    st = Counter((proved.get(p["ref"]) or {}).get("state", "no_probe") for p in preds)
    return {"generic": {"problems_by_check": dict(by_check), "targets": len(results),
                        "targets_rendered": sum(1 for r in results.values() if r.get("state") == "rendered"),
                        "problems_on_unlisted_elements": unmapped},
            "proofs": {"predicted": len(preds) + ruled_out, "ruled_out_by_profile": ruled_out + st.get("not_applicable", 0), "probed": sum(v for k, v in st.items() if k in ("shown", "fine", "error", "no_precondition", "blank")),
                       "no_precondition": st.get("no_precondition", 0), "blank_page": st.get("blank", 0),
                       "shown": st.get("shown", 0), "disproved": st.get("fine", 0), "probe_error": st.get("error", 0),
                       "cannot": st.get("cannot", 0), "no_probe": st.get("no_probe", 0)}}
