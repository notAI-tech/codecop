"""Show less, prove more: what a person sees as findings by default, and the one line of counts for the rest.

Shown by default (the owner's rule, 2026-12-10: hand audits stayed near 10% worth doing among everything listed):

  proven    a fix the sandbox measured with the same output (Fixed, an index to add, the index advisor's Fixed)
  problem   a measured problem with no fix yet (Problem found, no fix yet)
  possible  a fix measured with the same output at a size nobody stated (Possible fix: the size is the question), or a
            measured fix that a production size (a real catalog, a person's note) says matters
  likely    apart, never a finding or a win: a hunt lead the agent proposed with a stated reason that two separate reviews
            of the code both call real and worth doing, no sandbox measured (notmeasured.py source "hunt", reason
            "likely"). Hand audits found such leads worth doing far more often than the rules' not-measured
            statements (not built, could not run, a rule's flag); a lead the reviews did not settle (not_reviewed)
            stays in the line

Not shown by default: one line of counts with the reason of each, the items on demand (report.html's details, `codecop
report --all`, `[report] show = "all"`, the MCP tools' `all`, the API's `all=1`, the console's "Show everything"):

  not_measured  a rule or the code says so and nothing measured it (Risk, Noticed, a rule's likely issue, a loop seen in
                code only)
  low_value     measured, and the saving is under the floor at the plausible size (Low value fix)
                or a loop problem whose item count the code bounds small, or that runs in a script by hand
                or a frontend problem shown in the sandbox and rated low or not likely (kinds/ui/likely.py)
  trade_off     faster here and slower elsewhere, or worth it only for a large tenant: never a win
  untrusted     measured on ground that cannot carry a claim: a table definition inferred from statements, a write that
                changed no rows, parameters that match no rows, data unlike production
  not_judged    measured and not judged for another reason (good practice, a fix that can choke the service it calls)

Nothing here changes a state, a count of fixes or what findings.json keeps: it decides what is listed first and says what
was left out, as counts a person can check. `build` stamps `shown` / `not_shown` on the flagged and not-measured items and
writes findings.json `default_view`.
"""

from __future__ import annotations

REASONS = ("not_measured", "low_value", "trade_off", "untrusted", "not_judged")
WORDS = {"not_measured": "not measured (a rule or the code only)", "low_value": "low value", "trade_off": "trade-offs",
         "untrusted": "measured on untrusted ground", "not_judged": "not judged"}
# measured on ground that cannot carry a claim (blockers.py, writes.py, precision.py, advisor.py codes)
UNTRUSTED = {"table_definition_inferred", "definition_incomplete", "write_touches_no_rows", "parameters_match_no_rows",
             "aggregate_over_no_rows", "load_produced_no_rows", "sandbox_unlike_production", "data_unlike_production",
             "depends_on_state_share"}
LOW_VALUE = {"negligible_gain", "already_cheap_measured", "rare_path", "loop_count_small", "loop_in_script_run_by_hand"}
MODES = ("proven", "all")


def mode_of(settings: dict | None, show_all: bool = False) -> str:
    """'all' with --all or `[report] show = "all"`, else 'proven' (the default)."""
    if show_all is True:
        return "all"
    v = str(((settings or {}).get("show") or "proven")).strip().lower()
    return v if v in MODES else "proven"


def _reason_of(o: dict) -> str:
    """The not-shown reason of an outcome that is not shown."""
    r = o.get("reason") or ""
    if r in UNTRUSTED:
        return "untrusted"
    if r in LOW_VALUE:
        return "low_value"
    return "not_judged"


def outcome_why(o: dict | None, measured: bool = True) -> str:
    """'' when an outcome is shown by default (fixed, measured blocked, possible), else the reason it is not."""
    from .fixgroups import display_state
    o = o if isinstance(o, dict) else {}
    ds = display_state(o)
    if ds == "trade_off":
        return "trade_off"
    if ds in ("possible",):
        return ""
    if o.get("state") == "fixed":
        return "" if ds in ("fixed", "index") else "not_judged"
    if o.get("state") == "blocked":
        return "" if measured else "not_measured"
    if not o.get("state"):
        return "not_measured"
    return _reason_of(o)


def finding_why(f: dict) -> str:
    """'' when a finding (any kind) is shown by default, else why not."""
    from . import showgate
    from .fixgroups import proof_state
    ps = proof_state(f)
    if ps in ("proven", "index", "possible"):
        return ""
    if ps in ("trade_off", "write_cost_unknown"):
        return "trade_off"
    if ps in ("negligible", "rare_path", "already_indexed", "same_fix", "nothing_to_gain"):
        return "low_value"
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if f.get("kind") == "ui" and o.get("state") == "blocked":
        from .kinds.ui import likely     # a shown frontend problem rated low or not likely: low value
        if likely.held_reason(f):
            return "low_value"
    if o.get("state") == "blocked":
        return outcome_why(o, showgate.measured(f))
    if not showgate.measured(f):
        return "not_measured"
    return outcome_why(o)


def flagged_why(i: dict) -> str:
    """'' when a Flagged item is shown by default: a Possible fix (measured, same rows, size not stated) or a measured fix
    a production size says matters; every other group is a rule's risk, a low value fix, a trade-off or a note."""
    g = i.get("group")
    if i.get("proof") == "possible" or g == "matters_in_production":
        return ""
    if i.get("reason") in UNTRUSTED:
        return "untrusted"
    return {"low_value_fix": "low_value", "measured_not_win": "trade_off"}.get(g, "not_measured")


def likely_shown(i: dict) -> bool:
    """A not-measured item shown by default in its own group (likely, not proven): a hunt lead both reviews call real."""
    return i.get("source") == "hunt" and i.get("reason") in ("likely", "worth_a_look")


def _table_inferred(data: dict) -> set[str]:
    """Sandbox tables whose definition was inferred from the statements that read them."""
    return {str(t.get("name") or "") for t in data.get("sandbox_tables") or [] if isinstance(t, dict) and t.get("inferred_from")}


def build(data: dict, advisor: dict | None = None, patterns: dict | None = None, mode: str = "proven") -> dict:
    """findings.json `default_view`: {schema_version, show, shown: {section: n}, not_shown: {count, by_reason, by_section},
    hidden: {section: [ref]}}. Stamps `shown` (bool) and `not_shown` (a reason) on data's flagged and not_measured items.
    `hidden` is what the default leaves out whatever `show` is, so a reader scores the default view of any report."""
    shown: dict[str, int] = {}
    hidden: dict[str, list] = {}
    by_reason: dict[str, int] = {}

    def put(section: str, ref, why: str) -> None:
        if why:
            hidden.setdefault(section, []).append(ref)
            by_reason[why] = by_reason.get(why, 0) + 1
        else:
            shown[section] = shown.get(section, 0) + 1

    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
        # the findings a report lists as results: verified, fixed or blocked (the rest are the inventory of what ran)
        if not (o.get("state") in ("fixed", "blocked") or (f.get("status") == "verified" and o.get("state") != "nothing_to_gain")):
            continue
        put("findings", f.get("finding") or f.get("id"), finding_why(f))
    for i in ((data.get("flagged") or {}).get("items") or []):
        why = flagged_why(i)
        i["shown"] = not why
        i.pop("not_shown", None) if not why else i.__setitem__("not_shown", why)
        put("flagged", i.get("finding"), why)
    for i in ((data.get("not_measured") or {}).get("items") or []):
        if likely_shown(i):     # its own group, said as likely and not proven (never a finding or a win)
            i["shown"] = True
            i.pop("not_shown", None)
            put("likely", i.get("id"), "")
            continue
        i["shown"], i["not_shown"] = False, "not_measured"
        put("not_measured", i.get("id"), "not_measured")
    inferred = _table_inferred(data)
    from . import advisors
    for eng, doc in advisors.docs(advisors.wrap(advisor)):
        for s in doc.get("table_suggestions") or []:
            o = s.get("verdict") if isinstance(s.get("verdict"), dict) else s.get("outcome") if isinstance(s.get("outcome"), dict) else {}
            if o.get("state") not in ("fixed", "blocked"):
                continue
            why = "untrusted" if str(s.get("table") or "") in inferred else outcome_why(o)
            put("advisor", f"{eng}:{s.get('id')}", why)     # engine:IX-id (each engine numbers its own ids)
    for p in (patterns or {}).get("patterns") or []:
        o = (p.get("batch") or {}).get("outcome")
        if not o:
            put("patterns", p.get("id"), "not_measured")       # a loop seen in the code only
        elif o.get("state") in ("fixed", "blocked") or o.get("reason") in ("loop_count_small", "loop_in_script_run_by_hand"):
            put("patterns", p.get("id"), outcome_why(o))      # a problem the code bounds small (loopcount.py): low value
    by_id = {f.get("finding"): f for f in data.get("findings") or [] if isinstance(f, dict)}
    for label, rows in ((((data.get("large_tenant") or {}).get("counts") or {}).get("labels")) or {}).items():
        for r in {r.get("finding"): r for r in rows or [] if isinstance(r, dict)}.values():     # one per finding
            o = (by_id.get(r.get("finding")) or {}).get("outcome") or {}
            put("large_tenant", r.get("finding"), "untrusted" if o.get("reason") in UNTRUSTED else "trade_off")
    n = sum(by_reason.values())
    return {"schema_version": 1, "show": mode if mode in MODES else "proven", "shown": shown,
            "not_shown": {"count": n, "by_reason": {r: by_reason[r] for r in REASONS if by_reason.get(r)},
                          "by_section": {k: len(v) for k, v in hidden.items()}},
            "hidden": hidden}


def line(dv: dict | None) -> str:
    """'Not shown by default: 112 (52 not measured ... · 28 low value · ...)' ('' when nothing was left out)."""
    ns = (dv or {}).get("not_shown") or {}
    if not ns.get("count"):
        return ""
    parts = " · ".join(f"{n} {WORDS.get(r, r)}" for r, n in (ns.get("by_reason") or {}).items())
    return f"Not shown by default: {ns['count']} ({parts})"


def all_hint(surface: str = "cli") -> str:
    return {"cli": "codecop report --all, or [report] show = \"all\"", "mcp": "all=true",
            "html": "open the list below, or codecop report --all"}.get(surface, "")


def shown_flagged(fl: dict | None, mode: str = "proven") -> dict:
    """The Flagged doc as the default shows it: only items shown by default, counts recounted (all of it with mode 'all')."""
    fl = fl or {}
    if mode == "all":
        return fl
    from .flagged import GROUPS
    items = [i for i in fl.get("items") or [] if i.get("shown", not flagged_why(i))]
    return {**fl, "items": items, "counts": {"total": len(items), **{g: sum(1 for i in items if i["group"] == g) for g in GROUPS}}}


def hidden_flagged(fl: dict | None) -> dict:
    """The Flagged items the default leaves out, counts recounted."""
    from .flagged import GROUPS
    items = [i for i in (fl or {}).get("items") or [] if not i.get("shown", not flagged_why(i))]
    return {**(fl or {}), "items": items, "counts": {"total": len(items), **{g: sum(1 for i in items if i["group"] == g) for g in GROUPS}}}


def split_not_measured(doc: dict | None, mode: str = "proven") -> tuple[list[dict], dict]:
    """(the likely items shown by default, the not_measured doc of the rest with its counts recounted); with mode 'all',
    ([], the whole doc)."""
    doc = doc or {}
    if mode == "all":
        return [], doc
    items = doc.get("items") or []
    shown = [i for i in items if i.get("shown", likely_shown(i))]
    rest = [i for i in items if not i.get("shown", likely_shown(i))]
    if not shown:
        return [], doc
    by_bucket: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for i in rest:
        by_bucket[i.get("bucket") or "other"] = by_bucket.get(i.get("bucket") or "other", 0) + 1
        by_source[i.get("source") or ""] = by_source.get(i.get("source") or "", 0) + 1
    return shown, {**doc, "count": len(rest), "by_bucket": by_bucket, "by_source": by_source, "items": rest}


LIKELY_HEAD = "likely, not proven (a hunt lead two reviews call real; nothing measured it; not a finding, never a win)"


def likely_lines(items: list[dict], limit: int = 5) -> list[str]:
    """The terminal and MCP lines of the likely group ([] when none)."""
    if not items:
        return []
    out = [f"{len(items)} {LIKELY_HEAD}:"]
    for i in items[:limit] if limit else items:
        out.append(f"  {i.get('id', ''):<6} {str(i.get('file') or '').split('/')[-1]}:{i.get('line')}  "
                   + ("[worth a look: one review calls it not worth doing] " if i.get("reason") == "worth_a_look" else "")
                   + f"{str(i.get('title') or '')[:110]}"
                   + (f"  next: {str(i.get('next_step'))[:80]}" if i.get("next_step") else ""))
    if limit and len(items) > limit:
        out.append(f"  … {len(items) - limit} more in report.html")
    return out


def hides(dv: dict | None, section: str, mode: str = "proven") -> set:
    """The refs of one section the default view leaves out (empty with mode 'all')."""
    return set() if mode == "all" else set(((dv or {}).get("hidden") or {}).get(section) or [])


def html(data: dict, parts: list[tuple[str, str]]) -> str:
    """The compact line for report.html with the left-out sections on demand. `parts`: (title, html) of each section as it
    would be drawn in full."""
    from .report import e
    head = line(data.get("default_view"))
    body = "".join(h for _, h in parts if h)
    if not head:
        return body
    return (f"<details id=not-shown class=not-shown><summary>{e(head)}</summary><p class=muted>Shown above: fixes the sandbox "
            "measured with the same output, measured problems with no fix yet, possible fixes (measured, the size not "
            "stated), and apart, likely issues two reviews call real (not proven). Below: the rest, each with its reason; none of it is a verified win.</p>" + body + "</details>")
