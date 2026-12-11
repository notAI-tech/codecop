"""The llm kind's paid judge: an agent reads each discovered model call and says which issues apply and which are worth
doing (docs/kinds.md "the llm kind", "Agent judge of call sites").

Static reading finds the call sites and raises findings by pattern; on its own it shows too many findings nobody would fix
and misses issues that need the call path read. With the agent stage on, each call site (a wrapper's send with its
callers, or one function's requests, as ask.py groups them) goes to a read-only agent with the static findings and the
values read there as evidence. The agent answers per site: the issues that apply {rule, claim, worth, worth_why,
may_be_wrong_because, check, citations}, the static findings it rejects (wrong or negligible, with a citation), or why
no issue applies. Static code re-reads every citation (ask._cite): an issue whose first (decisive) citation fails is
dropped and counted; a rejection whose citations fail counts as unsure.

Effect on the findings (nothing is deleted, only ranked; new ones are added):
- a static finding the agent confirms worth doing: high, or medium when `may_be_wrong_because` names a doubt, or low when
  the agent says that doubt is strong (`doubt_strength` strong: its claim more likely does not hold; doubts.STRONG);
  timeout_waiting is never more than medium (a library default still ends the wait). Confirmed negligible, or rejected
  with a checked citation, AND a reason that states a fact: low with the agent's reason; otherwise not lowered on the
  agent's word (high becomes medium, with the doubt `agent_unsure`).
- an issue static code did not raise: a new finding (evidence "read by agent, citations checked"), ranked the same way.
- The prompt states the static findings as hypotheses to test, with no rank, so the agent judges their worth as it judges
  its own issues.
- a judged finding carries `judged` {verdict, reason, worth_why, may_be_wrong_because, check, citations, by}; verify.py
  does not check it again. Findings on sites the agent did not answer go to verify.py as before.

Spending: on only with the agent stage (`agent_on`) and `judge_on`; queue kind `kind_llm` through the run's budget and
ledger, call sites in priority order (those with shown findings first, then hotter, then more requests), so the budget
cuts the least important; `judge_units_per_call` sites per call; answers stored per site (keyed by the site's text in the
prompt, the text of every file it names and the prompt version), so the same commit pays nothing. A failed call never
stops the others; only the budget or the usage window does. A free scan asks nothing; with no stored answer it writes
exactly what it wrote before.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import ask as AK, verify as VF

PROMPT_VERSION = "llm-judge-5"
FILE = "llm-judge.json"
SETTINGS = {"judge_on": True,                   # with the agent stage on: every call site is judged by the agent
            "judge_tier": "opus",               # the tier that judges
            "judge_units_per_call": 3,          # call sites (a wrapper or a function) judged in one call
            "judge_sites_per_unit": 8,          # requests listed per call site (the rest of a wrapper's callers by place)
            "judge_callers_listed": 12,
            "judge_tool_calls_per_unit": 14,
            "judge_call_usd": 3.0,              # the most one call may spend (est.)
            "judge_max_units": 300,             # call sites judged per scan, in priority order; the rest counted as not judged
            "judge_not_followed": True}         # also judge calls through a framework the readers did not follow
BY = "agent, citations checked"
EVIDENCE = AK.EVIDENCE
WORTH = ("worth doing", "negligible")
FAMILY = {"limit_fails": "limit", "limit_default": "limit", "limit_cut": "limit", "cache_order": "cache", "cache_unused": "cache",
          "timeout_none": "timeout_wait", "timeout_waiting": "timeout_wait", "retry_stacked": "retry", "retry_unsafe": "retry"}
TRIVIAL = re.compile(r"(?i)^\W*(none|n/?a|nothing|no doubt|null|-)?\W*$")
STRENGTH = ("none", "weak", "strong")
# a reason that says only that it is small, without the fact that makes it so
BARE = re.compile(r"(?i)^\W*(it\s+is\s+|this\s+is\s+)?(negligible|minor|low|small|rare|not worth (it|doing|fixing)|low impact|"
                  r"low value|unlikely|edge case|cosmetic|wrong|not an issue|no issue)(\s+(impact|value|risk|path|case))?\W*$")

S = {"type": ["string", "null"]}
CITES = {"type": ["array", "null"], "items": {"type": "object", "properties": {"at": S, "quote": S}}}


def rules() -> list[str]:
    from . import TAGS
    return list(TAGS)


def schema() -> dict:
    return {"type": "object", "properties": {"units": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"},
        "issues": {"type": ["array", "null"], "items": {"type": "object", "properties": {
            "rule": {"type": "string", "enum": rules()}, "site": S, "claim": {"type": "string"},
            "worth": {"type": "string", "enum": list(WORTH)}, "worth_why": {"type": "string"}, "may_be_wrong_because": S,
            "doubt_strength": {"type": ["string", "null"], "enum": [*STRENGTH, None]},
            "check": {"type": "string"}, "citations": CITES, "finding": S},
            "required": ["rule", "claim", "worth", "worth_why", "check", "citations"]}},
        "rejected": {"type": ["array", "null"], "items": {"type": "object", "properties": {
            "finding": {"type": "string"}, "verdict": {"type": "string", "enum": ["wrong", "negligible"]}, "reason": S,
            "check": S, "citations": CITES}, "required": ["finding", "verdict"]}},
        "no_issue": S}, "required": ["id"]}}}, "required": ["units"]}


def on(st: dict) -> bool:
    return bool(st.get("agent_on")) and bool(st.get("judge_on"))


# --- the call sites ------------------------------------------------------------------------------------------------------

def _int(x) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


def _near(a, b, w: int = 3) -> bool:
    return bool(a and b) and a[0] == b[0] and abs(_int(a[1]) - _int(b[1])) <= w


def _site_values(s: dict) -> str:
    """The values the readers read at a request, in a few words."""
    u = s.get("usage") or {}
    out = [f"{k}={s[k]}" for k in ("provider", "model") if s.get(k) not in (None, "", "unknown")]
    if s.get("cap") is not None or s.get("cap_key"):
        out.append(f"cap={s.get('cap_key') or 'limit'} {s.get('cap') if s.get('cap') is not None else '(set outside the code)'}")
    else:
        out.append("cap=none read")
    for k in ("stream", "cache_control", "thinking_off"):
        if s.get(k):
            out.append(k)
    for k in ("structured", "thinking"):
        if s.get(k):
            out.append(f"{k}={','.join(map(str, s[k]))[:60]}")
    if u:
        out.append("stop reason " + ("checked" if u.get("finish_checked") else "not read"))
        if u.get("parsed"):
            out.append("reply parsed" + (f" at {u['json']['file']}:{u['json']['line']}" if isinstance(u.get("json"), dict) and u["json"].get("file") else ""))
        if u.get("returns_reply"):
            out.append("reply returned to callers")
    c = s.get("cache") or {}
    if c.get("fixed_chars"):
        out.append(f"fixed prompt text ~{int(c.get('fixed_tokens') or (c['fixed_chars'] // 4))} tokens")
    ls = s.get("loop_summary") or {}
    if isinstance(ls, dict) and ls.get("kind"):
        out.append(f"in a loop ({ls.get('kind')}" + (f" at {ls.get('file')}:{ls.get('line')}" if ls.get("file") else "") + ")")
    if s.get("role") and s.get("role") != "unknown":
        out.append(f"role={s['role']}")
    return "; ".join(out)[:500]


def _locs(f: dict) -> list[tuple]:
    """A finding's places: its site, the send it goes through, its requests, its wrapper, its callers (in that order)."""
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    out = [((f.get("site") or {}).get("file"), (f.get("site") or {}).get("line"))]
    for k in ("via", "wrapper", "client"):
        v = lm.get(k)
        if isinstance(v, dict) and v.get("file"):
            out.append((v.get("file"), v.get("line")))
    for k in ("requests", "callers"):
        for v in (lm.get(k) or [])[:30]:
            if isinstance(v, dict) and v.get("file"):
                out.append((v.get("file"), v.get("line")))
    return [x for x in out if x[0] and x[1]]


def units(ctx, findings: list[dict], st: dict) -> list[dict]:
    """The call sites to judge: [{id, key, send, sites: [{ref, file, line, function, code, values, caller_of}], callers,
    findings: [(ref, f)], pri}], one per wrapper's send (with its callers) or per function, in priority order."""
    from . import set_aside
    root = Path(ctx.root)
    cache: dict = {}
    sites = [s for s in ctx.sites() if s.get("api") != "prompt" and not s.get("is_test") and not set_aside(s, root)]
    groups: dict = {}
    for s in sites:
        v = s.get("via") if isinstance(s.get("via"), dict) and s["via"].get("file") else None
        key = (v["file"], v.get("function") or f"L{v.get('line')}") if v else (s["file"], s.get("function") or s.get("symbol") or f"L{s['line']}")
        g = groups.setdefault(key, {"sends": [], "callers": [], "send": None})
        if v:
            g["callers"].append(s)
            g["send"] = g["send"] or {"file": v["file"], "line": _int(v.get("line")), "function": v.get("function") or ""}
        else:
            g["sends"].append(s)
    # requests the agent stage found that no reader did, and calls through a framework the readers did not follow
    extra = []
    for e in (AK.summary(ctx.out_dir).get("sends") or []):
        if isinstance(e, dict) and e.get("file"):
            extra.append({"file": e["file"], "line": _int(e.get("line")), "why": "a request the agent stage found"})
    if st.get("judge_not_followed"):
        try:
            from ...discover import list_files
            for e in AK._not_followed(root, list_files(root), sites):
                extra.append({"file": e["file"], "line": _int(e["line"]), "why": f"not read by the static reader: {e.get('why') or e.get('library')}"})
        except Exception:       # noqa: BLE001 -- the extra sites are never worth the judged ones
            pass
    known = [(s["file"], _int(s["line"])) for s in sites]
    for e in extra:
        if any(_near(k, (e["file"], e["line"])) for k in known) or set_aside({"file": e["file"]}, root):
            continue
        fn = AK._enclosing(root, e["file"], e["line"], cache)
        g = groups.setdefault((e["file"], fn or f"L{e['line']}"), {"sends": [], "callers": [], "send": None})
        g["sends"].append({"file": e["file"], "line": e["line"], "function": fn, "code": "", "_why": e["why"]})
        known.append((e["file"], e["line"]))
    per = max(int(st.get("judge_sites_per_unit") or 1), 1)
    out = []
    for (gf, gfn), g in groups.items():
        rows = g["sends"] + g["callers"]
        if not rows:
            continue
        send = g["send"] or {"file": g["sends"][0]["file"], "line": _int(g["sends"][0]["line"]), "function": g["sends"][0].get("function") or ""}
        # a wrapper with many callers: one call site per `judge_sites_per_unit` of them, each with the wrapper's send
        for k in range(0, len(rows), per):
            out.append(_unit(root, send, rows[k:k + per], rows[:k] + rows[k + per:], cache))
    _assign(out, findings)
    lv = {"high": 0, "medium": 1, "low": 2}
    for u in out:
        u["findings"] = u["findings"][:12]
        ws = [lv.get(str((f.get("worth") or {}).get("level") or "high"), 0) for f in u["findings"]]
        # the hypotheses by place, not by rank: the agent tests each without the static rank as a hint
        u["findings"].sort(key=lambda f: (str((f.get("site") or {}).get("file") or ""), _int((f.get("site") or {}).get("line")),
                                          str((f.get("llm") or {}).get("rule") or f.get("rule") or "")))
        heat = max([float((f.get("heat") or {}).get("rank") or 0) for f in u["findings"]] or [0.0])
        u["pri"] = (min(ws) if ws else 3, -heat, -u["n_sites"], u["send"]["file"], u["send"]["line"])
    out.sort(key=lambda u: u["pri"])
    for i, u in enumerate(out):
        u["id"] = f"U{i + 1}"
    return out


def _unit(root: Path, send: dict, listed: list[dict], others: list[dict], cache: dict) -> dict:
    """One call site: the requests listed (S1, ...) with the values read there, the wrapper's other callers by place."""
    sl = []
    for i, s in enumerate(listed, 1):
        ls = AK._lines(root, s["file"], cache)
        n = _int(s["line"])
        code = (s.get("code") or (ls[n - 1] if 0 < n <= len(ls) else "")).strip()[:180]
        sl.append({"ref": f"S{i}", "file": s["file"], "line": n, "function": s.get("function") or s.get("symbol") or "",
                   "code": code, "values": s.get("_why") or _site_values(s), "caller_of": bool(s.get("via")), "site_id": s.get("id")})
    rest = [{"file": s["file"], "line": _int(s["line"]), "function": s.get("function") or ""} for s in others if s.get("via")]
    return {"send": send, "sites": sl, "callers": rest, "n_sites": len(listed), "findings": []}


def _assign(out: list[dict], findings: list[dict]) -> None:
    """Each finding to the call site holding its place (its own site first, then its send, requests, wrapper, callers)."""
    for f in findings:
        if not isinstance(f, dict) or f.get("kind") not in (None, "llm"):
            continue
        best = None
        for loc in _locs(f):
            for u in out:
                if any(_near((s["file"], s["line"]), loc) for s in u["sites"]) or _near((u["send"]["file"], u["send"]["line"]), loc) \
                        or any(_near((c["file"], c["line"]), loc) for c in u["callers"]):
                    best = u
                    break
            if best:
                break
        if best is None:
            # a loop finding sits at its loop: the call site in the same file and function
            fl = (f.get("site") or {}).get("file")
            fn = (f.get("site") or {}).get("symbol") or ""
            best = next((u for u in out if fn and any(s["file"] == fl and s["function"] == fn for s in u["sites"])), None)
        if best is not None:
            best["findings"].append(f)


# --- the prompt ----------------------------------------------------------------------------------------------------------

def block(u: dict, ref: str) -> str:
    """One call site as the prompt states it (also what its stored answer is keyed by, with `ref` U0)."""
    s0 = u["send"]
    wr = sum(1 for s in u["sites"] if s["caller_of"]) + len(u["callers"])
    rows = [f"### {ref}: `{s0['file']}:{s0['line']}`" + (f" in `{s0['function']}`" if s0.get("function") else "")
            + (f" (a wrapper; {wr} caller site{'s' if wr != 1 else ''} below)" if wr else "")]
    rows.append("Requests:")
    for s in u["sites"]:
        rows.append(f"- {s['ref']}: `{s['file']}:{s['line']}`" + (f" in `{s['function']}`" if s["function"] else "")
                    + (" (a caller of the wrapper)" if s["caller_of"] else "") + f"\n  code: `{s['code']}`\n  read: {s['values']}")
    if u["callers"]:
        cs = u["callers"]
        rows.append("More callers: " + ", ".join(f"`{c['file']}:{c['line']}`" for c in cs[:12]) + (f" (+{len(cs) - 12} more)" if len(cs) > 12 else ""))
    if u["findings"]:
        rows.append("Hypotheses raised by pattern (not read past the pattern; test each, often wrong or not worth doing):")
        for i, f in enumerate(u["findings"], 1):
            lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
            site = f.get("site") or {}
            rows.append(f"- F{i} [{lm.get('rule') or f.get('rule')}] at "
                        f"`{site.get('file')}:{site.get('line')}`: {f.get('title') or ''}. {str(f.get('summary') or '')[:400]}\n"
                        f"  values: {VF.values(f, 600)}")
    else:
        rows.append("Hypotheses raised by pattern: none.")
    return "\n".join(rows)


def prompt(batch: list[dict], st: dict) -> str:
    from ...rank import load_prompt
    n = int(st["judge_tool_calls_per_unit"]) * len(batch) + 4
    return load_prompt("llm_judge").replace("{tool_calls}", str(n)).replace("{units}", "\n\n".join(block(u, u["id"]) for u in batch))


def key_text(root: Path, u: dict, cache: dict) -> str:
    """What a call site's answer depends on: its block and the text of every file it names."""
    b = block(u, "U0")
    h = hashlib.sha256(b.encode("utf-8", "replace"))
    for fn in sorted({m.group(1) for m in VF.PLACE.finditer(b)}):
        h.update(fn.encode())
        h.update("\n".join(AK._lines(root, fn, cache)).encode("utf-8", "replace"))
    return f"judge|{h.hexdigest()[:24]}"


# --- the answer and its effect ---------------------------------------------------------------------------------------------

def _cites(root: Path, cs, cache: dict) -> tuple[list[dict], bool, int]:
    """(citations that hold, whether the first holds, how many failed)."""
    good, first, bad = [], False, 0
    for i, c in enumerate(cs or []):
        got = AK._cite(root, c, cache) if isinstance(c, dict) else None
        if got:
            good.append({"at": f"{got[0]}:{got[1]}", "quote": AK._norm(c.get("quote"))[:160]})
            first = first or i == 0
        else:
            bad += 1
    return good[:6], first, bad


def _text(x, n: int = 300) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip()[:n]


def _doubt(x) -> str:
    t = _text(x)
    return "" if TRIVIAL.match(t) or len(t) < 12 else t


def _reasoned(x) -> str:
    """The reason for a negligible or wrong verdict when it states a fact (a few words, not only "rare" or "minor")."""
    t = _text(x)
    return "" if TRIVIAL.match(t) or BARE.match(t) or len(t.split()) < 5 else t


def _level(worth: str, doubt: str, strength) -> tuple[str, str]:
    """(level, doubt class) of an issue the agent answered: worth doing -> high, medium with a doubt, low with a strong
    one (doubts.STRONG: the agent says its claim more likely does not hold); negligible -> low."""
    if worth != "worth doing":
        return "low", ""
    if strength == "strong":
        return "low", "agent_likely_wrong"
    return ("medium", "agent_doubt") if doubt else ("high", "")


def _place(u: dict, ref, cites: list[dict]) -> dict:
    s = next((s for s in u["sites"] if s["ref"] == str(ref or "").strip()), None)
    if s is not None:
        return {"file": s["file"], "line": s["line"], "symbol": s["function"]}
    if cites:
        f, _, n = cites[0]["at"].rpartition(":")
        return {"file": f, "line": _int(n), "symbol": ""}
    return {"file": u["send"]["file"], "line": u["send"]["line"], "symbol": u["send"].get("function") or ""}


def _fam(rule: str) -> str:
    return FAMILY.get(rule, rule)


def apply(kind, ctx, u: dict, a: dict, rec: dict, cov: dict, new: list[dict], cache: dict, every: list[dict] | None = None) -> None:
    """One call site's stored answer onto its static findings, and the new findings it gives (none where a finding of the
    same rule already stands at the place: `every`, the kind's findings)."""
    from .. import finding as mk_finding, outcome as mk_outcome
    from . import TAGS
    from .doubts import CHECKS
    root = Path(ctx.root)
    fs = {f"F{i}": f for i, f in enumerate(u["findings"], 1)}
    done: set = set()
    tier = str(rec.get("tier") or "")
    for it in a.get("issues") or []:
        if not isinstance(it, dict) or it.get("rule") not in TAGS or it.get("worth") not in WORTH:
            cov["issues_dropped"]["not readable"] = cov["issues_dropped"].get("not readable", 0) + 1
            continue
        rule = it["rule"]
        good, first, _bad = _cites(root, it.get("citations"), cache)
        if not first:
            cov["issues_dropped"]["decisive citation failed"] = cov["issues_dropped"].get("decisive citation failed", 0) + 1
            continue
        place = _place(u, it.get("site"), good)
        doubt = _doubt(it.get("may_be_wrong_because"))
        chk = _text(it.get("check")) or CHECKS.get(rule) or VF.DEFAULT_CHECK
        worth = it["worth"]
        strength = it.get("doubt_strength") if it.get("doubt_strength") in STRENGTH else None
        if strength == "strong" and not doubt:
            doubt = "the agent says this claim more likely does not hold"
        level, dcls = _level(worth, doubt, strength)
        unsure = ""
        if worth == "negligible" and not _reasoned(it.get("worth_why")):
            # called negligible without the fact that makes it so: shown with that doubt, not lowered on its word
            level, dcls, unsure = "medium", "agent_unsure", "the agent called it negligible without saying why"
        elif level == "high" and rule == "timeout_waiting":
            # a library default still ends the wait: never more than medium (doubts.py library_default)
            level, dcls = "medium", "library_default"
            doubt = doubt or "a library default timeout still ends the wait; whether it is too long depends on who waits"
        j = {"verdict": worth, "rule": rule, "claim": _text(it.get("claim"), 400), "worth_why": _text(it.get("worth_why")),
             "may_be_wrong_because": doubt or None, "check": chk, "citations": good, "by": BY,
             **({"doubt_strength": strength} if strength else {}), **({"tier": tier} if tier else {})}
        target = fs.get(str(it.get("finding") or "").strip())
        if target is not None and _fam(str((target.get("llm") or {}).get("rule") or target.get("rule"))) != _fam(rule):
            target = None       # another rule than the finding it names: an issue of its own, the finding left unanswered
        if target is None:      # the same issue the static reader raised at this place: that finding, not a second one
            target = next((f for f in u["findings"] if _fam(str((f.get("llm") or {}).get("rule") or f.get("rule"))) == _fam(rule)
                           and any(_near((place["file"], place["line"]), loc, 6) for loc in _locs(f))), None)
        if target is not None:
            if id(target) in done:
                continue
            done.add(id(target))
            _judge_static(target, j, level, dcls, doubt or unsure)
            cov["confirmed" if worth == "worth doing" else "negligible"] += 1
            continue
        if any(x["llm"]["rule"] == rule and _near((x["site"]["file"], x["site"]["line"]), (place["file"], place["line"]), 0) for x in new):
            continue
        if any(_fam(str((x.get("llm") or {}).get("rule") or x.get("rule"))) == _fam(rule)
               and any(_near((place["file"], place["line"]), loc, 6) for loc in _locs(x)) for x in every or []):
            cov["same_as_static_elsewhere"] = cov.get("same_as_static_elsewhere", 0) + 1
            continue        # a wrapper judged in parts: the finding stands in the part that holds it
        fid = "llm-judge-" + hashlib.sha256(f"{rule}|{place['file']}|{place['line']}".encode()).hexdigest()[:12]
        tag = TAGS[rule]
        harm = {"cost": "cost", "speed": "speed"}.get(tag[1], "correctness")
        claim = j["claim"] or tag[0]
        f = mk_finding(kind.name, id=fid, title=f"{tag[0]}: {claim}", site=place,
                      outcome=mk_outcome(kind.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                                        evidence={"read_by": "agent", "citations": good[:3]}),
                      harm=harm, severity="medium", confidence="medium", summary=f"Read by agent, citations checked: {claim}",
                      extra={"llm": {"rule": rule, "judge": {"unit": u["id"], "send": f"{u['send']['file']}:{u['send']['line']}"},
                                     **({"callers": [{"file": c["file"], "line": c["line"], "function": c["function"]} for c in u["callers"]][:50]}
                                        if u["callers"] else {})},
                             "rule": rule, "tags": {"area": "Model calls", "rule": tag[0], "impact": tag[1], "evidence": EVIDENCE}})
        f["check"] = chk
        f["doubts"] = [{"class": dcls, "why": doubt or unsure, "check": chk}] if dcls else []
        f["worth"] = {"level": level, "signal": _signal(level, dcls), "why": ((doubt or unsure) if level == "medium" and dcls != "agent_doubt"
                                                                        else j["worth_why"] or worth)[:400]}
        f["judged"] = {**j, "level_before": None}
        heat = next((x.get("heat") for x in u["findings"] if x.get("heat")), None)
        if heat:
            f["heat"] = heat
        new.append(f)
        cov["new"] += 1
        cov["new_by_worth"][worth] = cov["new_by_worth"].get(worth, 0) + 1
    for r in a.get("rejected") or []:
        if not isinstance(r, dict):
            continue
        f = fs.get(str(r.get("finding") or "").strip())
        if f is None or id(f) in done:
            continue
        done.add(id(f))
        good, _first, _bad = _cites(root, r.get("citations"), cache)
        v = r.get("verdict") if r.get("verdict") in ("wrong", "negligible") else "wrong"
        rule = str((f.get("llm") or {}).get("rule") or f.get("rule") or "")
        chk = _text(r.get("check")) or f.get("check") or CHECKS.get(rule) or VF.DEFAULT_CHECK
        reason = _text(r.get("reason"))
        before = str((f.get("worth") or {}).get("level") or "high")
        if good and _reasoned(reason):
            f["judged"] = {"verdict": v, "reason": reason, "check": chk, "citations": good, "by": BY, "level_before": before,
                           **({"tier": tier} if tier else {})}
            f["worth"] = {"level": "low", "signal": f"agent_{v}", "why": f"judged by agent, {v}: {reason} ({good[0]['at']})"[:400]}
            cov["rejected"][v] = cov["rejected"].get(v, 0) + 1
        else:
            why = ("no citation held for: " + reason) if not good else "rejected without saying why"
            f["judged"] = {"verdict": "unsure", "reason": why[:300], "check": chk, "citations": good,
                           "by": BY, "level_before": before, **({"tier": tier} if tier else {})}
            if before == "high":        # the agent's word alone does not lower it: shown with the doubt
                f["worth"] = {**(f.get("worth") or {}), "level": "medium", "signal": "doubt", "why": reason or why}
            f["doubts"] = [d for d in f.get("doubts") or [] if isinstance(d, dict)] + [
                {"class": "agent_unsure", "why": reason or "the agent could not settle it", "check": chk}]
            cov["rejected"]["unsure"] = cov["rejected"].get("unsure", 0) + 1
    cov["not_answered_findings"] += sum(1 for f in u["findings"] if id(f) not in done)


def _signal(level: str, dcls: str) -> str:
    return {"agent_likely_wrong": "strong_doubt", "agent_unsure": "doubt"}.get(dcls, "agent_judged" if level != "low" else "agent_negligible")


def _judge_static(f: dict, j: dict, level: str, dcls: str, doubt: str) -> None:
    from .doubts import STRONG
    before = str((f.get("worth") or {}).get("level") or "high")
    f["judged"] = {**j, "level_before": before}
    f["check"] = j["check"]
    # the agent read the code past the static doubts: its own doubt decides the level; a strong static doubt it read past
    # (it confirmed the finding) is dropped, the others stay as context
    kept = [d for d in f.get("doubts") or [] if isinstance(d, dict) and d.get("class") not in STRONG
            and not str(d.get("class") or "").startswith("agent_") and d.get("class") != "library_default"]
    if level == "low" and not dcls:
        f["worth"] = {"level": "low", "signal": "agent_negligible", "why": f"judged by agent, negligible: {j['worth_why'] or j['claim']}"[:400]}
        return
    if dcls == "agent_likely_wrong":
        f["worth"] = {"level": "low", "signal": "strong_doubt", "why": f"judged by agent, likely wrong: {doubt}"[:400]}
    elif dcls == "agent_unsure":        # not lowered on the agent's word alone; a static low signal still stands
        f["worth"] = {**(f.get("worth") or {}), "level": "low" if before == "low" else "medium", "signal": "doubt", "why": doubt[:400]}
    else:
        f["worth"] = {"level": level, "signal": "agent_judged", "why": f"judged by agent, worth doing: {j['worth_why'] or j['claim']}"[:400]}
    f["doubts"] = (kept if dcls else []) + ([{"class": dcls, "why": doubt, "check": j["check"]}] if dcls else [])


def lines(f: dict) -> list[str]:
    """The hand-off's lines for a judged finding."""
    j = f.get("judged") or {}
    if not j:
        return []
    out = [f"Judged by agent (citations re-read): {j.get('verdict')}" + (f": {j.get('claim') or j.get('reason')}" if j.get("claim") or j.get("reason") else "")]
    if j.get("worth_why"):
        out.append(f"Why: {j['worth_why']}")
    out += [f"  - {c.get('at')} `{c.get('quote')}`" for c in j.get("citations") or []][:4]
    if j.get("may_be_wrong_because"):
        out.append(f"May be wrong because: {j['may_be_wrong_because']}")
    if j.get("check"):
        out.append(f"Check first: {j['check']}")
    return out


# --- asking --------------------------------------------------------------------------------------------------------------

def _ask(kind, ctx, todo: list[dict], runner, st: dict) -> dict:
    """Ask the call sites with no stored answer; store each answer as it comes. Returns {failed: {key: why}, stopped,
    est_usd, calls}."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock
    root = Path(ctx.root)
    tier = str(st.get("judge_tier") or "opus")
    lock, spent, stopped, failed, calls = Lock(), [0.0], [""], {}, [0]
    sch = schema()

    def one(batch):
        if stopped[0]:
            return
        if hasattr(runner, "tell"):
            runner.tell(kind.queue_kind, len(batch))
        try:
            res = runner.run(prompt(batch, st), sch, root, model=tier, max_budget_usd=float(st["judge_call_usd"]) or None)
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
            why = AK.stop_reason(e)
            with lock:
                spent[0] += float(getattr(e, "cost_usd", 0) or 0)
                if why in ("budget", "usage limit"):
                    stopped[0] = stopped[0] or why
                else:
                    calls[0] += 1
                    for u in batch:
                        failed[u["key"]] = why
            ctx.say(f"llm: a judge call failed ({why})")
            return
        cost = float(getattr(res, "cost_usd", 0) or 0)
        by = {str(a.get("id")): a for a in ((getattr(res, "output", None) or {}).get("units") or []) if isinstance(a, dict)}
        n = 0
        for u in batch:
            a = by.get(u["id"])
            if not a:
                failed[u["key"]] = "failed: no answer for it"
                continue
            n += 1
            ctx.remember(u["key"], {"answer": a, "tier": tier, "model": getattr(res, "model", "") or "",
                                    "cost_usd": round(cost / max(len(batch), 1), 4), "prompt_version": PROMPT_VERSION})
        with lock:
            calls[0] += 1
            spent[0] += cost
        ctx.say(f"llm: {n} of {len(batch)} call site(s) judged, est. ${cost:.2f}")

    per = max(int(st.get("judge_units_per_call") or 1), 1)
    batches = [todo[i:i + per] for i in range(0, len(todo), per)]
    with ThreadPoolExecutor(max_workers=max(int(st.get("agent_parallel") or 1), 1)) as pool:
        list(pool.map(one, batches))
    if stopped[0]:
        ctx.say(f"llm: judge calls stopped ({stopped[0]})")
    return {"failed": failed, "stopped": stopped[0], "est_usd": round(spent[0], 4), "calls": calls[0]}


def run(kind, ctx, findings: list[dict], runner) -> None:
    """Judge the call sites (asking what is not stored when a runner is given), apply every stored answer to the static
    findings, add the new findings to `findings`, and write the coverage (llm-judge.json). Off, or a free scan with
    nothing stored: nothing is written and nothing changes."""
    from . import settings_of
    st = settings_of(ctx.settings)
    if not on(st):
        return
    root = Path(ctx.root)
    cache: dict = {}
    us = units(ctx, findings, st)
    cap = max(int(st.get("judge_max_units") or 0), 0)
    items = us[:cap]
    for u in items:
        u["key"] = ctx.answer_key(key_text(root, u, cache), prompt_version=PROMPT_VERSION)
    asked: dict = {}
    if runner is not None and not ctx.no_agent:
        todo = [u for u in items if ctx.answer(u["key"]) is None]
        if todo:
            asked = _ask(kind, ctx, todo, runner, st)
    stored = [u for u in items if ctx.answer(u["key"]) is not None]
    if ctx.no_agent and not stored:
        return
    cov = {"units": len(us), "sites": sum(u["n_sites"] for u in us), "judged_units": 0, "judged_sites": 0, "not_judged": 0,
           "not_judged_why": {}, "confirmed": 0, "negligible": 0, "rejected": {}, "new": 0, "new_by_worth": {},
           "issues_dropped": {}, "no_issue": 0, "not_answered_findings": 0, "free": bool(ctx.no_agent)}
    new: list[dict] = []
    for u in items:
        rec = ctx.answer(u["key"])
        if rec is None or not isinstance(rec.get("answer"), dict):
            why = "free scan" if ctx.no_agent else asked.get("failed", {}).get(u["key"]) or \
                ("usage limit" if asked.get("stopped") == "usage limit" else "budget")
            cov["not_judged"] += u["n_sites"]
            cov["not_judged_why"][why] = cov["not_judged_why"].get(why, 0) + u["n_sites"]
            continue
        cov["judged_units"] += 1
        cov["judged_sites"] += u["n_sites"]
        a = rec["answer"]
        if not (a.get("issues") or a.get("rejected")):
            cov["no_issue"] += 1
        apply(kind, ctx, u, a, rec, cov, new, cache, findings)
    for u in us[len(items):]:
        cov["not_judged"] += u["n_sites"]
        cov["not_judged_why"]["judge_max_units"] = cov["not_judged_why"].get("judge_max_units", 0) + u["n_sites"]
    seen = {f.get("id") for f in findings if isinstance(f, dict)}
    for f in new:
        if f["id"] not in seen:
            seen.add(f["id"])
            findings.append(f)
    doc = {"coverage": cov, **({"last": {k: v for k, v in asked.items() if k != "failed"}} if asked else {})}
    try:
        p = Path(ctx.out_dir) / "kinds" / FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc, indent=1))
    except OSError:
        pass


def summary(out_dir) -> dict:
    try:
        return json.loads((Path(out_dir) / "kinds" / FILE).read_text())
    except (OSError, ValueError):
        return {}


def line(doc: dict) -> str:
    """'judged 14 of 16 call sites by agent (3 findings confirmed, 5 lowered, 2 added); 2 not judged (budget)'."""
    cov = doc.get("coverage") or {}
    if not cov.get("sites") or cov.get("free") and not cov.get("judged_sites"):
        return ""
    low = cov.get("negligible", 0) + sum(n for k, n in (cov.get("rejected") or {}).items() if k != "unsure")
    parts = [f"{cov.get('confirmed', 0)} confirmed", f"{low} lowered", f"{cov.get('new', 0)} added"]
    dropped = sum((cov.get("issues_dropped") or {}).values())
    if dropped:
        parts.append(f"{dropped} dropped: citation failed")
    out = f"judged {cov['judged_sites']} of {cov['sites']} call site{'s' if cov['sites'] != 1 else ''} by agent (" + ", ".join(parts) + ")"
    w = cov.get("not_judged_why") or {}
    if cov.get("not_judged"):
        out += f"; {cov['not_judged']} not judged (" + ", ".join(f"{n} {k}" for k, n in sorted(w.items(), key=lambda x: -x[1])) + ")"
    return out
