"""How model-call findings read in report.html and the hand-off: a dense table (finding, where, rule, callers, how often
it runs), the hand-off on demand. Every finding of this kind is read from the code, not tested (a flag, `not_judged`):
it is said that way, never "couldn't test"."""

from __future__ import annotations

import json
import re
from pathlib import Path

READ_FROM_CODE = "Read from code, not tested"
READ_BY_AGENT = "Read by agent, citations checked, not tested"      # a finding from the agent stage (ask.py)
NOT_RUN = "Read from the code: nothing was run and no model was called; confirm it in the code before you change it."
CSS = ("<style>.lm-t td{vertical-align:top}.lm-t .lm-w{font:12.5px/1.45 ui-monospace,Menlo,monospace}.lm-t .lm-w small{display:block;"
       "color:var(--muted)}.lm-t details{margin:0}.lm-t summary{color:var(--ink);font-size:14px}.lm-t pre{font-size:12px;margin:6px 0 0}"
       ".lm-t .tag{font-size:11.5px}.lm-t small.muted{display:block;color:var(--muted)}.lm-more{margin-top:8px}.lm-t small.lm-doubt{display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}.lm-t td:first-child,.lm-t td:last-child{white-space:nowrap;overflow-wrap:normal}</style>")


def short_title(f: dict) -> str:
    """The title without its callers tail ('(4 callers: ...)'): the count is its own column or chip."""
    t = str(f.get("title") or "")
    return re.sub(r" \(\d+ callers?(: [^()]*)?\)$", "", t) if (f.get("llm") or {}).get("callers") else t


def callers_n(f: dict) -> int:
    lm = f.get("llm") or {}
    return int(lm.get("callers_total") or len(lm.get("callers") or []))


def state_line(f: dict, reason: str) -> str:
    reason = re.sub(r"\s*\(read from code\)$", "", reason or "")
    return f"State: {READ_BY_AGENT if agent_read(f) else READ_FROM_CODE}" + (f" ({reason})" if reason else "")


def agent_read(f: dict) -> bool:
    return bool((f.get("llm") or {}).get("agent"))


def agent_lines(f: dict, cap: int = 12) -> list[str]:
    """The citations a finding from the agent stage rests on, each re-read in the code, and the values dropped."""
    ag = (f.get("llm") or {}).get("agent") or {}
    if not ag:
        return []
    out = [f"Read by agent ({ag.get('tier') or 'agent'}); each value below was checked against the cited line:"]
    out += [f"  - {c.get('what')}: {c.get('at')}" + (f" `{c['quote']}`" if c.get("quote") else "") for c in (ag.get("cites") or [])[:cap]]
    if ag.get("dropped"):
        out.append("Dropped (citation did not hold): " + ", ".join(f"{d.get('what')} ({d.get('why')})" for d in ag["dropped"][:6]))
    return out


def section(out_dir, findings: list[dict], handoff) -> str:
    """report.html's Model calls section."""
    from ...report import e, tag
    meta = {}
    try:
        meta = (json.loads((Path(out_dir) / "findings.json").read_text()).get("kinds") or {}).get("llm") or {}
    except (OSError, ValueError, AttributeError):
        meta = {}
    sites = meta.get("sites")
    head = (f"{sites:,} model request{'s' if sites != 1 else ''} · " if isinstance(sites, int) else "") + f"{len(findings)} finding{'s' if len(findings) != 1 else ''}"
    head += f" · {READ_FROM_CODE.lower()}" if findings else ""
    n_low = sum(1 for f in findings if low(f))
    n_med = sum(1 for f in findings if medium(f))
    head += f" · {n_med} may be wrong (a doubt named: check first)" if n_med else ""
    head += f" · {n_low} lower value, listed last" if n_low else ""
    n_ag = sum(1 for f in findings if agent_read(f))
    head += f" ({n_ag} read by agent, citations checked)" if n_ag else ""
    if meta.get("not_looked_at"):
        head += f"; {meta['not_looked_at']}"
    high = [f for f in findings if not low(f)]
    rows = _rows(high, handoff, e, tag)
    table = (TABLE_HEAD + "".join(rows) + "</table></div>") if rows else ""
    lows = [f for f in findings if low(f)]
    if lows:        # still findings, counted above: listed after the others, collapsed, with why each is lower value
        table += (f"<details class=lm-more><summary class=muted>{e(lower_words(lows))}</summary>"
                  + TABLE_HEAD + "".join(_rows(lows, handoff, e, tag, why=True)) + "</table></div></details>")
    return f"{CSS}<h2>Model calls</h2><p class=muted>{e(head)}</p>{table}"


TABLE_HEAD = ("<div class=wrap><table class=lm-t><tr><th>Id</th><th>Where</th><th>Finding (click for the hand-off)</th><th>Rule</th>"
              "<th class=num>Callers</th><th>Runs</th></tr>")


def medium(f: dict) -> bool:
    return (f.get("worth") or {}).get("level") == "medium"


def doubt_line(f: dict) -> str:
    """'May be wrong because <why>. Check: <what to check>' for a finding rated medium; '' otherwise."""
    if not medium(f):
        return ""
    d = next((d for d in f.get("doubts") or [] if isinstance(d, dict) and d.get("why")), None) or {}
    why = d.get("why") or (f.get("worth") or {}).get("why") or ""
    return f"May be wrong because {why}. Check: {d.get('check') or f.get('check') or ''}".rstrip()


def low(f: dict) -> bool:
    return (f.get("worth") or {}).get("level") == "low"


def lower_words(lows: list[dict]) -> str:
    """'3 more, lower value: 2 hand-run scripts, 1 small saving', by signal (worth.LABELS)."""
    from .worth import LABELS
    by: dict[str, int] = {}
    for f in lows:
        k = str((f.get("worth") or {}).get("signal") or "")
        by[k] = by.get(k, 0) + 1
    return f"{len(lows)} more, lower value: " + ", ".join(f"{n} {LABELS.get(k, ('other', 'other'))[n != 1]}"
                                                         for k, n in sorted(by.items(), key=lambda kv: -kv[1]))


def _rows(findings: list[dict], handoff, e, tag, why: bool = False) -> list[str]:
    rows = []
    for f in findings:
        site, lm = f.get("site") or {}, f.get("llm") or {}
        n = callers_n(f)
        heat = (f.get("heat") or {})
        rows.append(
            f"<tr><td class=mono>{e(f.get('finding'))}</td>"
            f"<td class=lm-w>{e(site.get('file'))}:{e(site.get('line'))}<small>{e(site.get('symbol') or '')}</small></td>"
            f"<td><details><summary>{e(short_title(f))}</summary><pre>{e(handoff(f))}</pre></details>"
            + (f"<small class=muted>{e((f.get('worth') or {}).get('why') or '')}</small>" if why else
               f"<small class='muted lm-doubt' title='{e(doubt_line(f))}'>{e(doubt_line(f))}</small>" if medium(f) else "") + "</td>"
            f"<td>{tag((f.get('tags') or {}).get('rule') or lm.get('rule') or '', 'not_judged')}"
            f"{' ' + tag(str(lm.get('provider') or '')) if lm.get('provider') else ''}</td>"
            f"<td class=num>{n if n else ''}</td>"
            f"<td title='{e(heat.get('words') or '')}'>{e(heat.get('level') or '')}</td></tr>")
    return rows
