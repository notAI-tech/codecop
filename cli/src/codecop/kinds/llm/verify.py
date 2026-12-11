"""The llm kind's check of its shown findings (docs/kinds.md "the llm kind", "Agent check of shown findings").

After worth (worth.py), each finding ranked high or medium (`verify_levels`) is handed to a read-only agent told to
prove it wrong or negligible: the value set elsewhere (an injected client, a settings default, a wrapper or framework
default), not a real retry or loop, a probe, test or hand-run call, a reply short, streamed or checked by design. The
agent answers per finding {verdict, reason, check, citations}; static code re-reads every citation (ask._cite), and a
`wrong` or `negligible` verdict with no citation that holds counts as `unsure`.

Effect (the finding is never dropped, only ranked): holds keeps its level (a medium finding whose doubts the agent
cleared with a checked citation becomes high); wrong and negligible become low (signals `agent_wrong`,
`agent_negligible`, why = the reason and its citation); unsure becomes medium with the reason added to `doubts`
(class `agent_unsure`). Each checked finding carries `verified` {verdict, reason, check, citations, by}.

Spending is the agent stage's (ask.py): on only with the stage (`agent_on`) and `verify_on`; queue kind `kind_llm` through
the run's budget and ledger, in rank order (heat x worth), so the budget stops the least important checks; findings of
one file in one call; answers stored per finding (keyed by the claim, the cited files' text and the prompt version), so
the same commit pays nothing. A failed call never stops the others; only the budget or the usage window does. A free
scan asks nothing; with no stored answer it writes exactly what it wrote before.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import ask as AK

PROMPT_VERSION = "llm-verify-2"
FILE = "llm-verify.json"
SETTINGS = {"verify_on": True,                  # with the agent stage on: shown findings are checked by the agent
            "verify_levels": ["high", "medium"],  # the worth levels checked (the findings shown first)
            "verify_tier": "opus",              # the tier that checks
            "verify_fast_first": False,         # the fast tier first; its answer kept only when the claim holds with a checked citation
            "verify_per_call": 4,               # findings of one file checked together
            "verify_tool_calls_per_finding": 10,
            "verify_call_usd": 1.5,             # the most one call may spend (est.)
            "verify_max_findings": 400}         # findings checked per scan, in rank order; the rest counted as not checked
VERDICTS = ("holds", "wrong", "negligible", "unsure")
BY = "agent, citations checked"
SIGNALS = {"wrong": "agent_wrong", "negligible": "agent_negligible"}

S = {"type": ["string", "null"]}
SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "verdict": {"type": "string", "enum": list(VERDICTS)}, "reason": S, "check": {"type": "string"},
    "citations": {"type": ["array", "null"], "items": {"type": "object", "properties": {"at": S, "quote": S}}}},
    "required": ["id", "verdict", "check"]}}}, "required": ["answers"]}

# The question that decides a finding, per rule, when the finding carries no `check` of its own
RULE_CHECK = {
    "limit_fails": "Can a real reply reach this output limit (what the prompt asks for vs the cap the request actually sends, "
                   "including a default set in settings or a wrapper), and does the code then fail?",
    "limit_default": "Can a real reply reach this output limit (the cap actually sent, including defaults set elsewhere), and does "
                     "the code then go on with a default answer?",
    "limit_cut": "Is the cap the request actually sends (settings default, wrapper, framework default) small enough for the reply "
                 "the prompt asks for to be cut, and is the cut text then used as complete?",
    "reasoning_cap": "Is the model a reasoning model whose thinking counts toward this cap, and is the call a real answer (not a "
                     "probe or connectivity check)?",
    "json_from_text": "Is the reply's text parsed as JSON with no structured-output option, schema or forced tool on the request "
                      "actually sent, and what happens when the parse fails?",
    "timeout_none": "Is there really no timeout: not on an injected or shared client, not in settings, not a deadline around the "
                    "call, not a framework default?",
    "timeout_waiting": "Does a person actually wait on this call, and is the effective wait (timeout x attempts) long?",
    "timeout_short": "Is the timeout actually applied to this call shorter than a long reply at its output limit takes?",
    "retry_stacked": "Are there really two retry layers on the same call (not a failover to another provider or model, not a "
                     "loop over different items, not an inner client that makes one attempt)?",
    "retry_unsafe": "Does this loop really retry the same model call, with no backoff or on errors that cannot succeed?",
    "serial_calls": "Does the loop send a model call per item, over more than a few independent items, not already sent "
                    "concurrently by the library?",
    "embed_one_by_one": "Is one embedding request sent per item over a real collection, where the API takes a batch?",
    "batch_api": "Does nobody wait for these calls, and are there enough of them for a batch API's discount to matter?",
    "sync_in_async": "Does a blocking client call run on the event loop of async code that serves other work at the same time?",
    "handler_inline": "Does a request handler wait for a long model call that could run in the background?",
    "cache_order": "Does a part that changes per call come before the fixed text, on a path called often enough to matter?",
    "cache_unused": "Is the fixed prefix long enough and sent often enough, to a provider that caches, for the saving to matter?",
}
DEFAULT_CHECK = "Does the claim hold in this code, read through its callers, builders and defaults, and is it worth a change?"
SKIP_KEYS = {"rule", "language", "agent", "words"}


def on(st: dict) -> bool:
    return bool(st.get("agent_on")) and bool(st.get("verify_on"))


def shown(findings: list[dict], st: dict) -> list[dict]:
    """The findings checked, in rank order: worth level in `verify_levels` (a finding with no worth is high), not judged."""
    lv = set(st.get("verify_levels") or [])
    return [f for f in findings if isinstance(f, dict) and not f.get("judged")      # judge.py settled it: not checked twice
            and str((f.get("worth") or {}).get("level") or "high") in lv]


# --- the prompt ---------------------------------------------------------------------------------------------------------

def _place(x) -> str:
    if isinstance(x, dict) and x.get("file") and x.get("line"):
        return f"{x['file']}:{x['line']}" + (f" ({x['function']})" if x.get("function") else "")
    return ""


def values(f: dict, limit: int = 1200) -> str:
    """The values the reader read, from the finding's `llm` block and its evidence: scalars, places, one level deep."""
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    parts = []
    for k, v in list(lm.items()) + [("evidence." + k, v) for k, v in ((f.get("outcome") or {}).get("evidence") or {}).items()]:
        if k in SKIP_KEYS or v in (None, "", [], {}):
            continue
        if isinstance(v, (str, int, float, bool)):
            parts.append(f"{k}={str(v)[:120]}")
        elif isinstance(v, dict):
            p = _place(v)
            inner = ", ".join(f"{kk}={str(vv)[:80]}" for kk, vv in v.items()
                              if isinstance(vv, (str, int, float, bool)) and kk not in ("file", "line", "function") and vv not in ("", None))
            parts.append(f"{k}: " + "; ".join(x for x in (p, inner) if x))
        elif isinstance(v, list):
            ps = [_place(x) or (str(x)[:60] if not isinstance(x, dict) else "") for x in v[:5]]
            ps = [x for x in ps if x]
            if ps:
                parts.append(f"{k}: " + ", ".join(ps) + (f" (+{len(v) - 5} more)" if len(v) > 5 else ""))
    return "; ".join(parts)[:limit]


def claim(f: dict) -> str:
    """One finding as the prompt states it (also what its stored answer is keyed by)."""
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    rule = str(lm.get("rule") or f.get("rule") or "")
    site = f.get("site") or {}
    chk = f.get("check") if isinstance(f.get("check"), str) and f.get("check").strip() else RULE_CHECK.get(rule, DEFAULT_CHECK)
    rows = [f"rule: {rule}", f"claim: {f.get('title') or ''}. {str(f.get('summary') or '')[:500]}",
            f"at: `{site.get('file')}:{site.get('line')}`" + (f" in `{site.get('symbol')}`" if site.get("symbol") else ""),
            f"values read: {values(f)}", f"decides it: {chk}"]
    doubts = [d for d in f.get("doubts") or [] if isinstance(d, dict)]
    if doubts:
        rows.append("open doubts: " + " | ".join(f"{d.get('class') or ''}: {d.get('why') or ''}" + (f" (check: {d['check']})" if d.get("check") else "")
                                                 for d in doubts[:5]))
    return "\n".join(rows)


def prompt(batch: list[tuple[str, dict]], st: dict) -> str:
    from ...rank import load_prompt
    rows = [f"### {ref}\n{claim(f)}" for ref, f in batch]
    n = int(st["verify_tool_calls_per_finding"]) * len(batch) + 4
    return load_prompt("llm_verify").replace("{tool_calls}", str(n)).replace("{findings}", "\n\n".join(rows))


PLACE = re.compile(r"([\w./@-]+\.\w{1,5}):(\d+)")


def key_text(root: Path, f: dict, cache: dict) -> str:
    """What a finding's answer depends on: its claim and the text of every file it names."""
    c = claim(f)
    h = hashlib.sha256(c.encode("utf-8", "replace"))
    for fn in sorted({m.group(1) for m in PLACE.finditer(c)}):
        h.update(fn.encode())
        h.update("\n".join(AK._lines(root, fn, cache)).encode("utf-8", "replace"))
    return f"verify|{h.hexdigest()[:24]}"     # not the id: a loop finding's id suffix differs between processes


# --- the check and its effect --------------------------------------------------------------------------------------------

def judge(root: Path, a: dict, cache: dict, f: dict | None = None) -> dict:
    """{verdict, reason, check, citations (those that hold), dropped}: a refutation with no citation that holds is unsure.
    The check is never empty: an answer with none takes the finding's own question (its `check`, else the rule's)."""
    v = str(a.get("verdict") or "unsure")
    v = v if v in VERDICTS else "unsure"
    good, dropped = [], 0
    for c in a.get("citations") or []:
        got = AK._cite(root, c, cache) if isinstance(c, dict) else None
        if got:
            good.append({"at": f"{got[0]}:{got[1]}", "quote": AK._norm(c.get("quote"))[:160]})
        else:
            dropped += 1
    reason = re.sub(r"\s+", " ", str(a.get("reason") or "")).strip()[:300]
    if v in SIGNALS and not good:
        v, reason = "unsure", ("no citation held for: " + reason)[:300]
    chk = a.get("check")
    chk = re.sub(r"\s+", " ", chk).strip()[:300] if isinstance(chk, str) and chk.strip() else None
    if not chk and f is not None:
        rule = str((f.get("llm") or {}).get("rule") or f.get("rule") or "")
        chk = f.get("check") if isinstance(f.get("check"), str) and f["check"].strip() else RULE_CHECK.get(rule, DEFAULT_CHECK)
    return {"verdict": v, "reason": reason, "check": chk,
            "citations": good[:6], "dropped": dropped}


def apply(f: dict, j: dict, tier: str = "") -> None:
    """The finding's `verified` and its worth after the check (the finding stays, only its rank moves)."""
    w = dict(f.get("worth") or {"level": "high"})
    before = str(w.get("level") or "high")
    f["verified"] = {"verdict": j["verdict"], "reason": j["reason"], "check": j["check"], "citations": j["citations"], "by": BY,
                     "level_before": before, **({"tier": tier} if tier else {}), **({"citations_dropped": j["dropped"]} if j["dropped"] else {})}
    v = j["verdict"]
    if v in SIGNALS:
        at = j["citations"][0]["at"]
        f["worth"] = {"level": "low", "signal": SIGNALS[v], "why": f"checked by agent, {v}: {j['reason']} ({at})"[:400]}
    elif v == "unsure":
        w["level"] = "medium"
        f["worth"] = w
        f["doubts"] = [d for d in f.get("doubts") or [] if isinstance(d, dict)] + [
            {"class": "agent_unsure", "why": j["reason"] or "the agent could not settle it", "check": j["check"]}]
    elif before == "medium" and f.get("doubts") and j["citations"]:
        f["worth"] = {**w, "level": "high", "why": f"checked by agent, holds: {j['reason']} ({j['citations'][0]['at']})"[:400]}


def lines(f: dict) -> list[str]:
    """The hand-off's lines for a checked finding."""
    v = f.get("verified") or {}
    if not v:
        return []
    out = [f"Checked by agent (citations re-read): {v.get('verdict')}" + (f": {v['reason']}" if v.get("reason") else "")]
    out += [f"  - {c.get('at')} `{c.get('quote')}`" for c in v.get("citations") or []][:4]
    if v.get("check"):
        out.append(f"Check first: {v['check']}")
    return out


# --- asking -------------------------------------------------------------------------------------------------------------

def _batches(items: list[dict], per: int) -> list[list[dict]]:
    """Findings of one file together (in rank order of each file's first finding), at most `per` per call."""
    by: dict = {}
    for it in items:
        by.setdefault(str((it["f"].get("site") or {}).get("file") or ""), []).append(it)
    out = []
    for group in by.values():
        out += [group[i:i + per] for i in range(0, len(group), per)]
    return out


def _ask(kind, ctx, todo: list[dict], runner, st: dict) -> dict:
    """Ask the checks with no stored answer; store each answer as it comes. Returns {failed: {key: why}, stopped, est_usd,
    calls: {tier: n}}."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock
    from ...agentmodels import tier_of
    root = Path(ctx.root)
    best = str(st.get("verify_tier") or "opus")
    first = "fast" if st.get("verify_fast_first") and tier_of(best) in (None, "best") else None
    lock, again, spent, stopped, failed, calls = Lock(), [], [0.0], [""], {}, {}

    def one(batch, tier, screen):
        if stopped[0]:
            return
        refs = [(f"F{i + 1}", it) for i, it in enumerate(batch)]
        if hasattr(runner, "tell"):
            runner.tell(kind.queue_kind, len(batch))
        try:
            res = runner.run(prompt([(r, it["f"]) for r, it in refs], st), SCHEMA, root, model=tier,
                             max_budget_usd=float(st["verify_call_usd"]) or None)
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
            why = AK.stop_reason(e)
            with lock:
                spent[0] += float(getattr(e, "cost_usd", 0) or 0)
                if why not in ("budget", "usage limit"):
                    calls[tier] = calls.get(tier, 0) + 1        # a call that ran and failed (not one never started)
                if why in ("budget", "usage limit"):
                    stopped[0] = stopped[0] or why
                elif screen:
                    again.extend(batch)
                else:
                    for it in batch:
                        failed[it["key"]] = why
            ctx.say(f"llm: a check call failed ({why})")
            return
        cost = float(getattr(res, "cost_usd", 0) or 0)
        by = {str(a.get("id")): a for a in ((getattr(res, "output", None) or {}).get("answers") or []) if isinstance(a, dict)}
        rest, cache = [], {}
        for r, it in refs:
            a = by.get(r)
            if not a:
                if screen:
                    rest.append(it)
                else:
                    failed[it["key"]] = "failed: no answer for it"
                continue
            if screen:
                j = judge(root, a, cache)
                if not (j["verdict"] == "holds" and j["citations"]):
                    rest.append(it)
                    continue
            ctx.remember(it["key"], {"answer": a, "tier": tier, "model": getattr(res, "model", "") or "",
                                     "cost_usd": round(cost / max(len(batch), 1), 4), "prompt_version": PROMPT_VERSION})
        with lock:
            calls[tier] = calls.get(tier, 0) + 1
            spent[0] += cost
            again.extend(rest)
        ctx.say(f"llm: {len(batch) - len(rest)} of {len(batch)} finding(s) checked, est. ${cost:.2f}")

    workers = max(int(st.get("agent_parallel") or 1), 1)
    per = max(int(st.get("verify_per_call") or 1), 1)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda b: one(b, first or best, bool(first)), _batches(todo, per)))
    if again:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda b: one(b, best, False), _batches(again, per)))
    if stopped[0]:
        ctx.say(f"llm: agent checks stopped ({stopped[0]})")
    return {"failed": failed, "stopped": stopped[0], "est_usd": round(spent[0], 4), "calls": calls}


def run(kind, ctx, findings: list[dict], runner) -> None:
    """Check the shown findings (asking what is not stored when a runner is given), apply every stored answer, and write
    the coverage (llm-verify.json). Off, or a free scan with nothing stored: nothing is written."""
    from . import settings_of
    st = settings_of(ctx.settings)
    if not on(st):
        return
    root = Path(ctx.root)
    cache: dict = {}
    want = shown(findings, st)
    cap = max(int(st.get("verify_max_findings") or 0), 0)
    items = [{"f": f, "key": ctx.answer_key(key_text(root, f, cache), prompt_version=PROMPT_VERSION)} for f in want[:cap]]
    asked = {}
    if runner is not None and not ctx.no_agent:
        todo = [it for it in items if ctx.answer(it["key"]) is None]
        if todo:
            asked = _ask(kind, ctx, todo, runner, st)
    stored = [it for it in items if ctx.answer(it["key"]) is not None]
    if ctx.no_agent and not stored:
        return
    cov = {"shown": len(want), "checked": 0, "not_checked": 0, "not_checked_why": {}, "verdicts": {}, "citations_dropped": 0,
           "free": bool(ctx.no_agent)}
    for it in items:
        rec = ctx.answer(it["key"])
        if rec is None or not isinstance(rec.get("answer"), dict):
            why = "free scan" if ctx.no_agent else asked.get("failed", {}).get(it["key"]) or \
                ("usage limit" if asked.get("stopped") == "usage limit" else "budget")
            cov["not_checked"] += 1
            cov["not_checked_why"][why] = cov["not_checked_why"].get(why, 0) + 1
            continue
        j = judge(root, rec["answer"], cache, it["f"])
        apply(it["f"], j, str(rec.get("tier") or ""))
        cov["checked"] += 1
        cov["verdicts"][j["verdict"]] = cov["verdicts"].get(j["verdict"], 0) + 1
        cov["citations_dropped"] += j["dropped"]
    if len(want) > len(items):
        cov["not_checked"] += len(want) - len(items)
        cov["not_checked_why"]["verify_max_findings"] = len(want) - len(items)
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
    """'checked 12 of 14 shown findings by agent (5 hold, 4 wrong, 2 negligible, 1 unsure); 2 not checked (budget)'."""
    cov = doc.get("coverage") or {}
    if not cov.get("shown") or cov.get("free") and not cov.get("checked"):
        return ""
    v = cov.get("verdicts") or {}
    words = {"holds": "hold", "wrong": "wrong", "negligible": "negligible", "unsure": "unsure"}
    out = (f"checked {cov['checked']} of {cov['shown']} shown finding{'s' if cov['shown'] != 1 else ''} by agent"
           + (" (" + ", ".join(f"{v[k]} {words[k]}" for k in VERDICTS if v.get(k)) + ")" if v else ""))
    w = cov.get("not_checked_why") or {}
    if cov.get("not_checked"):
        out += f"; {cov['not_checked']} not checked (" + ", ".join(f"{n} {k}" for k, n in sorted(w.items(), key=lambda x: -x[1])) + ")"
    return out
