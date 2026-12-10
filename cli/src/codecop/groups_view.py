"""Scan groups for people: console lines and the report.html section (groups.py, groupbench.py)."""

from __future__ import annotations

import html

from .groupbench import WORDS
from .fixgroups import STATE_LABEL as STATE_WORDS   # the words a person reads; groupbench.STATE_WORDS stays the hand-off's
from .patterns_view import human_bytes, pct
from .formerly import code as _code  # next-step codes stored before the rename

KIND_TEXT = {"shared_scan": "Statements that read the same rows", "repeated_read": "One statement reads a CTE or subquery twice"}
CONF_TEXT = {"code_path_traced": "run together: code path traced", "code_path_guessed": "run together: code path guessed",
             "counts_agree": "run together: run counts agree in the log", "one_statement": "one statement"}
CONF_CLASS = {"code_path_traced": "verified", "one_statement": "verified", "counts_agree": "unverified", "code_path_guessed": "unverified"}
SOURCE_TEXT = {"loop": "same loop body", "entry_point": "same entry point", "function": "same function", "counts": "run counts agree",
               "one_statement": "one statement"}
ROLE_TEXT = {"aggregate": "aggregate", "count": "count", "page": "page of rows", "rows": "rows"}
FROM_TEXT = {"code": "SQL in code", "orm": "ORM translation", "query_log": "statement production ran"}
STATE_CLASS = {"fixed": "verified", "blocked": "failed", "not_judged": "unverified", "nothing_to_gain": ""}
RULE_TEXT = {"one_select_all_aggregates": "all aggregates in one SELECT", "merged_group_by": "one GROUP BY",
             "conditional_aggregates": "conditional aggregates", "grouping_sets": "GROUPING SETS", "materialize_once": "computed once",
             "agent": "written by the agent"}
NOTE_TEXT = {"members_shared_with_other_groups": "a member is in another group too", "member_not_located_in_code": "a member has no place in code",
             "members_on_several_engines": "members on several engines"}

CSS = """
.grp{display:grid;grid-template-columns:minmax(0,2.3fr) 28px minmax(0,1fr) 28px minmax(0,1.3fr);gap:6px;align-items:stretch;margin:8px 0}
.grp .box{border:1px solid var(--line,#d0d4da);border-radius:8px;padding:8px 10px;background:var(--panel);min-width:0}
.grp .arrow{display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:18px}
.grp-m{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;gap:3px 10px;font-size:12.5px;align-items:center}
.grp-m .h{color:var(--muted);font-size:10.5px;text-transform:uppercase;letter-spacing:.04em}
.grp-m>span{min-width:0;overflow-wrap:anywhere}.grp-m .n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.grp .big{font-size:15px;font-weight:600}.grp .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.grp-s{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:2px 8px;font-size:12.5px;align-items:center;margin-top:4px}
.grp-s .n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.ok{color:var(--good,#1a7f37)}.no{color:var(--bad,#cf222e)}.unk{color:var(--muted)}
@media (max-width:760px){.grp{grid-template-columns:minmax(0,1fr)}.grp .arrow{transform:rotate(90deg);height:18px}}
"""


def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _tag(text, cls="") -> str:
    return f"<span class='tag {_e(cls)}'>{_e(text)}</span>"


def _bar(share, cls="read") -> str:
    w = min(100.0, max(share or 0, 0) * 100)
    return f"<span class=mini><span class=track style='display:block'><span class='fill {cls}' style='display:block;width:{w:.1f}%'></span></span></span>"


def place(m: dict) -> str:
    if m.get("file"):
        return f"{m.get('symbol') or ''} {m['file'].split('/')[-1]}:{m.get('line')}".strip()
    return "no place in code"


def summary_lines(data: dict | None, limit: int = 10) -> list[str]:
    if not data:
        return ["groups     no inventory"]
    s = data.get("summary") or {}
    out = [f"groups     {s.get('groups', 0)} scan groups · " + " · ".join(f"{KIND_TEXT[k].lower()} {n}" for k, n in (s.get("by_kind") or {}).items())]
    if s.get("by_confidence"):
        out.append("           " + " · ".join(f"{CONF_TEXT.get(k, k)} {n}" for k, n in s["by_confidence"].items()))
    if s.get("share_of_read_bytes_once") is not None:
        out.append(f"           members read {pct(s['share_of_read_bytes_once'])} of all bytes in the window, each shape once")
    o = data.get("outcomes") or {}
    if o.get("states"):
        out.append("           " + " · ".join(f"{STATE_WORDS[k].lower()} {n}" for k, n in o["states"].items()))
    for g in (data.get("groups") or [])[:limit]:
        m = g.get("measured") or {}
        filt = ", ".join(p["text"] for p in g.get("shared_filter") or [])[:90]
        out.append(f"  {g['id']} {g['table']} · {g['member_count']} member(s) · {CONF_TEXT.get(g['confidence'], g['confidence'])}"
                   + (f" · {pct(m.get('share_of_read_bytes'))} of bytes" if m else ""))
        out.append("        " + (f"filter: {filt}" if filt else f"{(g.get('repeated') or {}).get('what', '')} "
                                 f"{(g.get('repeated') or {}).get('name', '')} read {(g.get('repeated') or {}).get('reads', '')} times")
                   + (f" · {STATE_WORDS[g['outcome']['state']].lower()}: {g['outcome']['reason'].replace('_', ' ')}" if g.get("outcome") else ""))
    return out


def _check(v) -> str:
    return {True: "<span class=ok title='reproduced'>✓</span>", False: "<span class=no title='not reproduced'>✗</span>"}.get(
        v, "<span class=unk title='not shown'>?</span>")


def _saving_rows(rec: dict) -> str:
    rows = []
    for which in ("typical", "heavy"):
        r = rec.get(which) or {}
        b, m = r.get("baseline") or {}, r.get("measurement") or {}
        if not b:
            continue
        for key, label, fmt in (("read_bytes", "bytes", human_bytes), ("read_rows", "rows", lambda n: f"{int(n or 0):,}"),
                                ("memory_bytes", "peak memory", human_bytes), ("selected_marks", "marks", lambda n: f"{int(n or 0):,}")):
            bv, mv = b.get(key) or 0, m.get(key) or 0
            if not bv and not mv:
                continue
            share = (mv / bv) if bv else None
            rows.append(f"<span class=k>{_e(which)} {_e(label)}</span><span>{_bar(share if share is not None else 0, 'fill')}</span>"
                        f"<span class=n>{_e(fmt(bv))} → {_e(fmt(mv))}{(' (' + pct(share) + ')') if share is not None else ''}</span>")
    return f"<div class=grp-s>{''.join(rows)}</div>" if rows else ""


def _card(g: dict) -> str:
    o = g.get("outcome") or {}
    m = g.get("measured") or {}
    total = m.get("read_bytes") or 0
    result = g.get("result") or {}
    variants = g.get("variants") or []
    best_i = (o.get("evidence") or {}).get("variant")
    recs = result.get("variants") or []
    rec = recs[best_i] if best_i is not None and best_i < len(recs) else (recs[0] if recs else None)
    var = variants[rec["index"]] if rec and rec.get("index") is not None and rec["index"] < len(variants) else (variants[0] if variants else None)
    reproduced = (rec or {}).get("members_reproduced") or {}
    replaced = set((var or {}).get("replaces") or [])
    rows = ["<span class=h>Member</span><span class='h n'>Runs</span><span class='h n'>Bytes read</span><span class='h n'>Same rows</span>"]
    for mem in g.get("members") or []:
        mm = mem.get("measured") or {}
        share = (mm.get("read_bytes") or 0) / total if total else None
        chips = _tag(ROLE_TEXT.get(mem.get("role"), mem.get("role"))) + _tag(FROM_TEXT.get(mem.get("sql_from"), mem.get("sql_from")))
        if mem.get("sql_from") == "query_log":
            chips += _tag(f"located: {mem.get('located')}", "verified" if mem.get("located") in ("exact", "template", "tag") else "unverified")
        if mem.get("shared_with"):
            chips += _tag("also in " + ", ".join(mem["shared_with"][:3]), "dashed")
        same = _check(reproduced.get(mem["key"])) if mem["key"] in replaced and rec else "<span class=muted>-</span>"
        rows.append(f"<span class=mono>{_e(place(mem))} {chips}</span><span class=n>{mm.get('executions', 0):,}</span>"
                    f"<span class=n>{_bar(share) if share is not None else ''}{_e(human_bytes(mm.get('read_bytes'))) if mm else '-'}</span>"
                    f"<span class=n>{same}</span>")
    filt = "".join(_tag(p["text"], "verified" if p.get("equality") else "") for p in g.get("shared_filter") or [])
    rep = g.get("repeated") or {}
    scan = (f"<div class=k>Shared scan</div><div class='big mono'>{_e(g['table'])}</div>"
            + (f"<div class=chips>{filt}</div>" if filt else "")
            + (f"<div class=chips>{_tag(rep.get('what', '') + ' ' + rep.get('name', '') + ' read ' + str(rep.get('reads')) + '×')}</div>" if rep else "")
            + (f"<div class=chips>{''.join(_tag('also ' + t) for t in g['also_tables'][:4])}</div>" if g.get("also_tables") else "")
            + (f"<div class=muted>{_e(pct(m.get('share_of_read_bytes')))} of all bytes · {_e(human_bytes(total))}</div>" if m else ""))
    if var:
        before, after = len(var.get("replaces") or []), 1 + len(var.get("setup") or [])
        combined = (f"<div class=k>Combined</div><div class=big>{before} → {after} statement{'s' if after != 1 else ''}</div>"
                    f"<div class=chips>{_tag(RULE_TEXT.get(var.get('rule'), var.get('rule')))}"
                    f"{_tag(STATE_WORDS.get(o.get('state'), ''), STATE_CLASS.get(o.get('state'), ''))}</div>"
                    + (_saving_rows(rec) if rec else "<div class=muted>not measured yet</div>")
                    + f"<details><summary class=muted>statement</summary><pre class=mono style='white-space:pre-wrap;font-size:11.5px'>"
                    + _e("\n".join((var.get("setup") or []) + [var.get("sql") or ""])) + "</pre></details>")
    else:
        combined = (f"<div class=k>Combined</div><div class=chips>{_tag(STATE_WORDS.get(o.get('state'), ''), STATE_CLASS.get(o.get('state'), ''))}</div>"
                    f"<div class=muted>{_e(WORDS.get(o.get('reason'), ''))}</div>")
    run = "".join(_tag(SOURCE_TEXT.get(r["source"], r["source"]) + (f": {r.get('name') or r.get('function') or ''}" if r.get("name") or r.get("function") else ""))
                  for r in (g.get("run_together") or [])[:3])
    chips = (_tag(CONF_TEXT.get(g["confidence"], g["confidence"]), CONF_CLASS.get(g["confidence"], "")) + run
             + "".join(_tag(NOTE_TEXT.get(n, n), "dashed") for n in g.get("notes") or []) + "".join(_tag(x) for x in g.get("labels") or []))
    nxt = f"<p class=muted>Next: {_e((_code(o.get('next_step')) or '').replace('_', ' '))} · hand-off: <code>codecop handoff {_e(g['id'])}</code></p>" if o else ""
    return (f"<section class=finding id='{_e(g['id'])}'><header><h3>{_e(g['id'])} · {_e(KIND_TEXT.get(g['kind'], g['kind']))}</h3>"
            f"<span class='muted mono'>{_e(g['fingerprint'])}</span></header><div class=chips>{chips}</div>"
            f"<div class=grp><div class=box><div class=grp-m>{''.join(rows)}</div></div><div class=arrow>→</div><div class=box>{scan}</div>"
            f"<div class=arrow>→</div><div class=box>{combined}</div></div>{nxt}</section>")


def html_section(data: dict | None, detail: int = 30) -> str:
    """The "Statements that read the same rows" section: a table of every group and a drawing of the first `detail`."""
    if not data or not data.get("groups"):
        return ""
    s = data.get("summary") or {}
    o = (data.get("outcomes") or {}).get("states") or {}
    groups = data["groups"]
    rows = []
    for g in groups:
        m = g.get("measured") or {}
        oc = g.get("outcome") or {}
        rows.append(f"<tr><td><a href='#{_e(g['id'])}'>{_e(g['id'])}</a></td><td class=mono>{_e(g['table'])}</td>"
                    f"<td class=num>{g['member_count']}</td><td>{_tag(CONF_TEXT.get(g['confidence'], g['confidence']), CONF_CLASS.get(g['confidence'], ''))}</td>"
                    f"<td class=num>{(_bar(m.get('share_of_read_bytes')) + _e(pct(m.get('share_of_read_bytes')))) if m else '<span class=muted>not measured</span>'}</td>"
                    f"<td>{_tag(STATE_WORDS.get(oc.get('state'), '-'), STATE_CLASS.get(oc.get('state'), '')) if oc else ''}"
                    f"<span class=muted> {_e((oc.get('reason') or '').replace('_', ' '))}</span></td></tr>")
    cards = "".join(_card(g) for g in groups[:detail])
    more = f"<p class=muted>Drawn for the first {detail} groups.</p>" if len(groups) > detail else ""
    return (f"<style>{CSS}</style><h2>Statements that read the same rows</h2>"
            f"<div class=cards><div class=card><b>{s.get('groups', 0)}</b>scan groups</div>"
            + (f"<div class=card><b>{_e(pct(s.get('share_of_read_bytes_once')))}</b>of all bytes read by their members, each shape once</div>"
               if s.get("share_of_read_bytes_once") is not None else "")
            + "".join(f"<div class=card><b>{n}</b>{_e(STATE_WORDS[k].lower())}</div>" for k, n in o.items() if n)
            + "</div><div class=wrap><table><tr><th>Id</th><th>Shared table</th><th class=num>Members</th><th>Run together</th>"
            "<th class=num>Share of bytes read</th><th>State</th></tr>" + "".join(rows) + "</table></div>"
            "<p class=muted>A group is a candidate until its combined statement is measured: fixed only when it reads less and every member it "
            "replaces is reproduced from its result. The change is in the application: one call instead of several.</p>" + more + cards)
