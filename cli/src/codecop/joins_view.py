"""How a join is shown in the local report: the two sides, their sizes, which filters reach which side, what CodeCop's
variant changes, and the outcome with its next step. Built from findings.json `joins` and `findings[].join` alone."""

from __future__ import annotations

import html

from .fixgroups import plural

SIGNAL_LABEL = {
    "joined_side_unbounded": "A side read without the other side's bound",
    "filter_after_join": "Filter applies after the join",
    "join_for_one_column": "Big table joined for one column",
    "big_table_on_build_side": "Bigger side builds the hash table",
    "aggregate_after_join": "Join before the aggregate",
    "unused_left_join": "LEFT JOIN nothing reads",
    "dimension_join_repeated": "Same small table joined by many statements",
}
TIER_LABEL = {"shown": "", "agent": "for the agent", "muted": "muted"}
REWRITE_LABEL = {"push_bound": "bound copied through the join key", "push_filter": "filter moved into the subquery",
                 "drop_unused_left_join": "unused LEFT JOIN dropped", "swap_sides": "sides swapped"}
DIM_WORD = {"tenant": "tenant", "time": "time", "key": "key"}

CSS = """
.jd{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);gap:8px;align-items:stretch;margin:8px 0}
@media (max-width:640px){.jd{grid-template-columns:1fr}.jd .jj{text-align:left}}
.js{border:1px solid var(--line);border-radius:6px;padding:6px 10px;background:var(--bg);min-width:0;overflow-wrap:anywhere}
.js.miss{border-color:var(--bad)}.js b{font:600 13px/1.3 ui-monospace,Menlo,monospace}.js small{display:block;color:var(--muted);font-size:12px}
.jj{align-self:center;text-align:center;color:var(--muted);font-size:12px;line-height:1.3}.jj b{display:block;color:var(--ink);font-size:12px}
.jf{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}.jf .tag{font-size:11px;padding:1px 6px}
"""


def e(text) -> str:
    return html.escape(str(text if text is not None else ""))


def tag(text, cls="") -> str:
    return f"<span class='tag {e(cls)}'>{e(text)}</span>"


def _rows(n) -> str:
    if n is None:
        return "rows unknown"
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            return f"{n / size:.1f}{unit} rows"
    return f"{n:,} rows"


def _side(s: dict, missing: list[str], cls: str = "") -> str:
    dims = {}
    for f in s.get("filters") or []:
        for d in f.get("dims") or []:
            if d in ("tenant", "time"):
                dims.setdefault(d, f["column"])
    chips = [tag(f"{d} · {c}", "verified") for d, c in dims.items()]
    chips += [tag(f"no {d} bound", "failed") for d in missing if d not in dims]
    meta = [_rows(s.get("rows")) + (" (real catalog)" if s.get("rows_from") == "real catalog" else "")]
    if s.get("key"):
        meta.append("key " + ", ".join(s["key"][:5]))
    if s.get("final"):
        meta.append("FINAL")
    return (f"<div class='js {cls}'><b>{e(s.get('name'))}</b><small>{e(' · '.join(meta))}</small>"
            f"<div class=jf>{''.join(chips)}</div></div>")


def drawing_html(drawing: list[dict], signals: list[dict] | None = None) -> str:
    """One row per flagged join: driving side → join → joined side, with the bounds each side gets."""
    out = []
    for d in drawing or []:
        sig = [s for s in signals or [] if s.get("position") == d["position"]]

        def missing(side: str) -> list[str]:
            return sorted({s.get("dim") for s in sig if s.get("signal") == "joined_side_unbounded" and s.get("dim") in ("tenant", "time")
                           and ((s.get("evidence") or {}).get("side") or "joined") == side})
        keys = " · ".join(f"{a} = {b}" for a, b in d.get("keys") or [])
        jtype = " ".join(x for x in (d.get("strictness"), d.get("type")) if x) + " JOIN"
        change = d.get("change") or {}
        out.append(
            f"<div class=jd>{_side(d['driving'], missing('driving'), 'miss' if missing('driving') else '')}"
            f"<div class=jj><b>{e(jtype)}</b>{e(keys)}</div>"
            f"{_side(d['joined'], missing('joined'), 'miss' if missing('joined') else '')}</div>"
            "<div class=chips>" + "".join(
                tag(SIGNAL_LABEL.get(s["signal"], s["signal"]) + (f" · {s['dim']}" if s.get("dim") else "")
                    + (" · the driving side" if (s.get("evidence") or {}).get("side") == "driving" else "")
                    + (f" · {TIER_LABEL[s['tier']]}" if TIER_LABEL.get(s.get("tier") or "") else "")
                    + (" · a run-time part may hold it" if s.get("uncertain") else ""), "unverified") for s in sig)
            + (tag("Variant: " + REWRITE_LABEL.get(change.get("rewrite"), change.get("rewrite") or "")
                   + (f" · {change['verdict']}" if change.get("verdict") else ""), "verified" if change.get("verdict") == "win" else "")
               if change else "") + "</div>")
    return "".join(out)


def finding_html(f: dict) -> str:
    j = f.get("join")
    if not j:
        return ""
    return "<h4>The join</h4>" + drawing_html(j.get("drawing") or [], j.get("signals"))


def section(data: dict, state_tag, next_chips) -> str:
    """The run's join statements: counts per signal, then each statement drawn, with its state and next step."""
    jb = data.get("joins")
    if not jb or not jb.get("statements"):
        return ""
    s = jb.get("summary") or {}
    counts = {}
    for key, n in (jb.get("counts") or {}).items():
        name, tier = key.rsplit(":", 1)
        if tier in ("shown", "agent"):
            counts[(name, tier)] = n
    chips = tag(f"{s.get('join_statements', 0):,} join statements read") + "".join(
        tag(f"{SIGNAL_LABEL.get(n, n)}{' · ' + TIER_LABEL[t] if TIER_LABEL.get(t) else ''} · {c}", "unverified") for (n, t), c in sorted(counts.items()))
    chips += tag(f"sizes: {s.get('sizes_from', 'none')}")
    rows = []
    for st in jb["statements"]:
        where = f"{st['file'].split('/')[-1]}:{st['line']}" if st.get("file") else st["id"]
        link = f" · <a href='#{e(st['finding'])}'>{e(st['finding'])}</a>" if st.get("finding") else ""
        o = st.get("outcome") or {}
        rows.append(f"<div class=finding><header><h3><code>{e(where)}</code>{link}</h3>{state_tag(st)}</header>"
                    + drawing_html(st.get("drawing") or [], st.get("signals"))
                    + "<div class=chips>" + "".join(next_chips(o.get("evidence") or {})) + "</div></div>")
    dims = "".join(tag(f"{d['table']} · joined by {plural(d['statements'], 'statement')} · {_rows(d.get('rows'))}") for d in jb.get("dimension_tables") or [])
    return ("<h2>Joins that may do more work than the page needs</h2>"
            "<p class=muted>Found from the parsed statements, not measured. A variant CodeCop could prove from the keys is benchmarked "
            "like any other; the rest need a judgement and go to the agent.</p>"
            f"<div class=chips>{chips}</div>" + (f"<h4>Joined by many statements</h4><div class=chips>{dims}</div>" if dims else "")
            + "".join(rows))
