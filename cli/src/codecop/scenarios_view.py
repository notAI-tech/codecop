"""How scenarios are shown: the CLI lines, the report section, and the fields the upload bundle carries.

Built from scenarios.json alone, fixed vocabularies and numbers; the report section follows the report's own style (cards,
a stacked bar, dense tables, chips), no prose blobs."""

from __future__ import annotations

import html

from .scenarios import LABEL, RULES, SCENARIOS

RULE_LABEL = {"empty_runs": "runs mostly return nothing, the median run still reads", "key_wrapped": "key column inside a function",
              "map_lookup": "map or JSON lookup where a key column exists", "no_time_bound": "no bound on the table's time key",
              "reads_far_above_returns": "reads far more rows than it returns", "wide_before_limit": "wide columns read for every row of a page",
              "wide_in_aggregate_before_limit": "wide columns carried through an aggregate before LIMIT",
              "narrow_copy": "a narrow copy holds every column it reads", "count_next_to_page": "a count beside a paged select",
              "count_over_sorted_subquery": "count over a sorted subquery"}
CHANGE_LABEL = {"filter_first_prewhere": "key predicates in PREWHERE", "probe_before_wide_read": "existence probe before the wide read",
                "narrow_columns": "read fewer columns", "skip_closed_buckets": "do not re-read closed buckets",
                "unwrap_key_column": "compare the bare key column", "rewrite_wrapped_predicate": "rewrite the wrapped predicate",
                "compare_typed_column": "compare the typed column", "add_time_bound": "add the time bound", "skip_index": "skip index",
                "projection": "projection", "sorting_key": "re-keyed copy", "late_materialization": "pick the page on the key first",
                "late_materialization_aggregate": "aggregate on narrow columns, fetch wide ones for the page",
                "read_narrow_copy": "read the narrow copy", "count_over_window": "one statement with count() OVER ()",
                "totals_optional": "make the total optional", "drop_inner_order": "drop the ORDER BY inside the count",
                "agent_variant": "agent's variant"}
PROOF_LABEL = {"sandbox": "provable in the sandbox", "needs_agent": "needs the agent (paid step)", "evidence_only": "evidence only",
               "trade_off": "trade-off"}
PROOF_CLASS = {"sandbox": "verified", "needs_agent": "unverified", "evidence_only": "unverified dashed", "trade_off": "unverified dashed"}
from .fixgroups import display_state  # noqa: E402

STATE_LABEL = {"suggested": "Faster, can choke the service it calls", "fixed": "Fixed", "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain"}
SHORT = {"empty_reads": "Empty runs", "key_unusable": "Key or time bound", "heavy_columns": "Heavy columns", "count_page": "Count + page"}
COLORS = {"empty_reads": "#2f5fd0", "key_unusable": "#b3261e", "heavy_columns": "#9a6700", "count_page": "#6a4fc7", "none": "#c9ccd1"}
VERIFY_LABEL = {"reads_the_same_table": "reads the same table", "keeps_every_row": "keeps every row (no filter, grouping or join)",
                "same_columns": "same columns, unchanged", "complete_copy": "holds the source's rows", "same_deduplication": "same deduplication",
                "view_select_unparsed": "view SELECT not parsed"}


def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _tag(text, cls="") -> str:
    return f"<span class='tag {_e(cls)}'>{_e(text)}</span>"


def human_bytes(n) -> str:
    n = float(n or 0)
    for unit, size in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:.0f} B"


def pct(share) -> str:
    if share is None:
        return "-"
    v = share * 100
    return f"{v:.1f}%" if v >= 0.1 or v == 0 else "under 0.1%"


def place(c: dict) -> str:
    st = c["statement"]
    if st.get("file"):
        return f"{st['file']}:{st.get('line') or 0}"
    if st.get("located") == "likely":
        return "production statement, possible places only"
    return "production statement, place in code not found"


# ---- CLI ---------------------------------------------------------------------------------------------------------

def summary_lines(doc: dict | None, limit: int = 8) -> list[str]:
    if not doc:
        return []
    s = doc.get("summary") or {}
    by = s.get("by_scenario") or {}
    out = [f"scenarios  {s.get('candidates', 0)} candidates · " + " · ".join(f"{LABEL[k].lower()} {by.get(k, 0)}" for k in SCENARIOS)
           + f" · bound to a runnable statement {s.get('bound', 0)} · with rule variants {s.get('with_variants', 0)}"]
    for a in doc.get("accounting") or []:
        parts = [f"{LABEL.get(r['scenario'], 'no scenario')} {pct(r.get('share_of_read_bytes'))}" for r in a.get("first_fit") or []]
        out.append(f"           each byte once ({a['engine']}, {a.get('window_hours')} h): " + " · ".join(parts))
    if s.get("empty_runs_bytes_estimate"):
        out.append(f"           estimated read by empty runs: {human_bytes(s['empty_runs_bytes_estimate'])} (an estimate: each empty run read the median run's bytes)")
    if s.get("states"):
        out.append("           " + " · ".join(f"{STATE_LABEL[k]} {v}" for k, v in s["states"].items()))
    for c in (doc.get("candidates") or [])[:limit]:
        m = c.get("measured") or {}
        o = c.get("outcome") or {}
        out.append(f"  {c['id']}  {LABEL[c['scenario']]:<38} {pct(m.get('share_of_read_bytes')) if m else 'not measured':>12}  "
                   f"{place(c)}  [{', '.join(c['rules'])}]" + (f"  {STATE_LABEL.get(display_state(o), '')}: {o.get('reason')}" if o else ""))
    return out


# ---- report ------------------------------------------------------------------------------------------------------

CSS = """
.scn-stack{display:flex;height:18px;border-radius:4px;overflow:hidden;background:var(--track);margin:8px 0}.scn-stack i{display:block;height:100%;min-width:2px}
.scn-ov td{text-align:right;font-variant-numeric:tabular-nums}.scn-ov td:first-child{text-align:left}
.scn-v{display:flex;flex-wrap:wrap;gap:4px;align-items:center}
.tag.dashed{border-style:dashed}
"""


def _stack(a: dict) -> str:
    total = a.get("read_bytes_total") or a.get("read_bytes_in_shapes") or 0
    segs = "".join(f"<i style='background:{COLORS.get(r['scenario'], '#c9ccd1')};width:{(r['read_bytes'] / total * 100) if total else 0:.2f}%' "
                   f"title='{_e(LABEL.get(r['scenario'], 'No scenario'))}: {_e(human_bytes(r['read_bytes']))}'></i>" for r in a.get("first_fit") or [])
    rows = "".join(f"<tr><td><span class=tag style='border-color:{COLORS.get(r['scenario'])}'>{_e(LABEL.get(r['scenario'], 'No scenario'))}</span></td>"
                   f"<td class=num>{pct(r.get('share_of_read_bytes'))}</td><td class=num>{_e(human_bytes(r['read_bytes']))}</td><td class=num>{r['shapes']:,}</td>"
                   f"<td class=num>{pct((r.get('fits') or {}).get('share_of_read_bytes')) if r['scenario'] != 'none' else '-'}</td></tr>"
                   for r in a.get("first_fit") or [])
    order = [r["scenario"] for r in a.get("first_fit") or [] if r["scenario"] != "none"]
    ov = a.get("overlap_bytes") or {}
    head = "".join(f"<th class=num>{_e(SHORT[s])}</th>" for s in order)
    body = "".join(f"<tr><td>{_e(LABEL[s])}</td>" + "".join(f"<td>{pct((ov.get(s) or {}).get(t, 0) / total) if total else '-'}</td>" for t in order) + "</tr>"
                   for s in order)
    return (f"<h4>Each measured byte counted once · {_e(a['engine'])}, {_e(a.get('window_hours'))} h of query log, {a.get('shapes', 0):,} read statements with a text, {pct((a.get('read_bytes_in_shapes') or 0) / total) if total else '-'} of all bytes read</h4>"
            f"<div class=scn-stack>{segs}</div><div class=wrap><table><tr><th>First scenario it fits</th><th class=num>Share</th><th class=num>Bytes</th>"
            f"<th class=num>Statements</th><th class=num>It fits, overlapping</th></tr>{rows}</table></div>"
            + (f"<h4>Overlap: share of measured bytes that fit both</h4><div class=wrap><table class=scn-ov><tr><th></th>{head}</tr>{body}</table></div>" if order else ""))


def _evidence_chips(c: dict) -> list[str]:
    out = []
    for ev in c.get("evidence") or []:
        r = ev["rule"]
        if r == "empty_runs":
            least = ev.get("no_result_share_basis") == "at_least"
            out += [_tag(f"{'at least ' if least else ''}{ev['no_result_share']:.0%} of {ev['executions']:,} runs return nothing"),
                    _tag(f"{ev.get('median_basis', 'median')} run reads {human_bytes(ev['median_run_bytes'])}"),
                    _tag(f"est. {human_bytes(ev['empty_runs_bytes_estimate'])} read by empty runs", "unverified dashed")]
            if ev.get("share_of_read_bytes") is not None:
                out.append(_tag(f"{ev['share_of_read_bytes']:.1%} of all bytes read"))
            if ev.get("stats_note"):
                out.append(_tag(ev["stats_note"], "unverified dashed"))
        elif r == "reads_far_above_returns":
            out.append(_tag(f"{ev['rows_read_per_run']:,.0f} rows read per run for {ev['rows_returned_per_run']:,.0f} returned"
                            + (f" · {ev['marks_per_run']:,.0f} marks" if ev.get("marks_per_run") else "")))
        elif r == "key_wrapped":
            out.append(_tag(f"{'('.join(ev['functions'])}({ev['column']}{')' * len(ev['functions'])}: {ev['in']} of {ev['table']}"))
        elif r == "map_lookup":
            out.append(_tag(f"lookup '{ev['lookup']}' where {ev['table']}.{ev['column']} exists" + (" in a key" if ev.get("column_in_key") else "")))
        elif r == "no_time_bound":
            out.append(_tag(f"{ev['table']}: no bound on {', '.join(ev['time_columns'])}" + (" (joined side)" if ev.get("joined_side") else "")))
        elif r in ("wide_before_limit", "wide_in_aggregate_before_limit"):
            sizes = ev.get("bytes_per_row") or {}
            out.append(_tag(", ".join(f"{col} {human_bytes(sizes[col])}/row" if col in sizes else col for col in ev["wide_columns"][:4])
                            + (" (by type)" if "by_type" in (ev.get("sized_by") or []) else "")))
        elif r == "narrow_copy":
            out.append(_tag(f"{ev['copy']} (view {ev['view']}) holds its columns of {ev['table']}"))
            out += [_tag("shown: " + VERIFY_LABEL.get(x, x), "verified") for x in ev.get("verified") or []]
            out += [_tag("not shown: " + VERIFY_LABEL.get(x, x), "unverified dashed") for x in ev.get("not_verified") or []]
        elif r == "count_next_to_page":
            out.append(_tag(f"page at {str(ev.get('page_file') or '').split('/')[-1]}:{ev.get('page_line')}" + (" with OFFSET" if ev.get("page_offset") else "")))
        elif r == "count_over_sorted_subquery":
            out.append(_tag("ORDER BY inside the counted subquery, no LIMIT"))
    return out


def _variant_chips(c: dict) -> str:
    measured = {(m.get("change"), m.get("kind")): m for m in c.get("measured_variants") or []}
    out = []
    for v in c.get("variants") or []:
        m = measured.get((v.get("change"), v.get("kind")))
        label = CHANGE_LABEL.get(v.get("change"), v.get("change"))
        if not m:
            out.append(_tag(f"{label}: not benchmarked", "unverified"))
            continue
        cls = {"win": "win", "rejected": "rejected", "failed": "failed"}.get(m.get("verdict"), "mixed")
        ratio = f" · bytes x{m['bytes_ratio']:g}" if m.get("bytes_ratio") is not None else ""
        runs = ""
        if m.get("typical") and m.get("heavy"):
            runs = f" · typical {m['typical'].get('verdict')}, heavy {m['heavy'].get('verdict')}"
        out.append(_tag(f"{label}: {m.get('verdict')}{ratio}{runs}", cls))
        ic = m.get("insert_cost")
        if ic and ic.get("measured"):
            out.append(_tag(f"inserts x{ic.get('insert_time_ratio')} time, storage x{ic.get('storage_ratio')}", "verified" if ic.get("within") else "failed"))
        elif v.get("table_level"):
            out.append(_tag("insert side not measured", "unverified"))
    for x in c.get("changes") or []:
        if x["proof"] != "sandbox" and not any(v.get("change") == x["change"] for v in c.get("variants") or []):
            out.append(_tag(f"{CHANGE_LABEL.get(x['change'], x['change'])}: {PROOF_LABEL[x['proof']]}", PROOF_CLASS[x["proof"]]))
    return "".join(out)


TIER = {"code": "SQL in code", "orm": "ORM-translated SQL", "query_log": "observed in production"}


def html_section(doc: dict | None, limit: int = 60) -> str:
    """The "Scenarios" section of report.html."""
    if not doc or not doc.get("candidates"):
        return ""
    s = doc.get("summary") or {}
    by = s.get("by_scenario") or {}
    states = s.get("states") or {}
    cards = "".join(f"<div class=card><b>{by.get(k, 0)}</b>{_e(LABEL[k])}</div>" for k in SCENARIOS)
    cards += f"<div class=card><b>{states.get('fixed', 0)}</b>fixed (benchmark-verified)</div>"
    if s.get("empty_runs_bytes_estimate"):
        cards += f"<div class=card><b>{_e(human_bytes(s['empty_runs_bytes_estimate']))}</b>est. read by empty runs</div>"
    st_chips = "".join(_tag(f"{STATE_LABEL[k]} {v}", k) for k, v in states.items()) if states else _tag("not benchmarked yet", "unverified")
    rows = []
    for c in (doc.get("candidates") or [])[:limit]:
        m = c.get("measured") or {}
        o = c.get("outcome") or {}
        st = c["statement"]
        tier = _tag(TIER.get(st["sql_from"], st["sql_from"]), "verified") + _tag(f"located: {st['located']}", "verified" if st["located"] in ("exact", "template", "tag", "site") else "unverified")
        bench = c.get("bench") or {}
        bound = f" · runs as <a href='#{_e(bench['finding'])}'>{_e(bench['finding'])}</a>" if bench.get("finding") else ""
        rows.append(
            f"<tr><td class=mono>{_e(c['id'])}</td><td><span class=tag style='border-color:{COLORS[c['scenario']]}'>{_e(LABEL[c['scenario']])}</span>"
            f"<div class=muted><code>{_e(place(c))}</code>{bound}</div><div class=chips>{tier}{''.join(_tag(RULE_LABEL.get(r, r)) for r in c['rules'])}</div></td>"
            f"<td class=num>{pct(m.get('share_of_read_bytes')) if m else '-'}<div class=muted>{_e(human_bytes(m.get('read_bytes'))) if m else ''}</div></td>"
            f"<td><div class=chips>{''.join(_evidence_chips(c))}</div><div class='chips scn-v'>{_variant_chips(c)}</div></td>"
            f"<td>{_tag(STATE_LABEL.get(display_state(o), display_state(o)), display_state(o)) if o else ''}"
            f"<div class=muted>{_e(str(o.get('reason') or '').replace('_', ' '))}</div></td></tr>")
    more = f"<p class=muted>{len(doc['candidates']) - limit} more in scenarios.json.</p>" if len(doc["candidates"]) > limit else ""
    acc = "".join(_stack(a) for a in doc.get("accounting") or [])
    return (f"<style>{CSS}</style><h2>Scenarios</h2><div class=cards>{cards}</div><div class=chips>{st_chips}</div>{acc}"
            "<p></p><div class=wrap><table><tr><th>Id</th><th>Scenario and place</th><th class=num>Share of bytes</th><th>Evidence · variants</th>"
            f"<th>State</th></tr>{''.join(rows)}</table></div>{more}"
            "<p class=muted>A scenario's bytes are the bytes its statements read, not the bytes a fix saves: only a benchmark-verified win is Fixed. "
            "An estimate is labelled as one; a trade-off is never counted as fixed.</p>")


# ---- upload ------------------------------------------------------------------------------------------------------

STATEMENT_KEYS = ("ref", "hash", "sql_from", "located", "engine", "site_ids", "file", "line", "symbol", "tables")
NUMBER_KEYS = ("executions", "read_bytes", "share_of_read_bytes", "window_hours", "rows_read_per_run", "rows_returned_per_run",
               "bytes_read_per_run", "no_result_share", "selected_marks_per_run")
EVIDENCE_KEYS = ("rule", "table", "executions", "runs_per_hour", "no_result_share", "median_run_bytes", "median_basis", "empty_runs_bytes_estimate",
                 "read_bytes", "share_of_read_bytes", "rows_read_per_run", "rows_returned_per_run", "rows_read_per_row_returned", "marks_per_run",
                 "column", "functions", "clause", "in", "unwrappable", "lookup", "column_in_key", "time_columns", "joined_side", "table_rows",
                 "wide_columns", "sized_by", "bytes_per_row", "final", "copy", "view", "verified", "not_verified", "source_rows", "copy_rows",
                 "page_site", "page_file", "page_line", "scope", "filter_overlap", "page_offset", "definition")
VARIANT_KEYS = ("change", "kind", "verdict", "rows_ratio", "bytes_ratio", "heavy_bytes_ratio", "results_match", "typical", "heavy", "insert_cost")


def _pick(d: dict | None, keys) -> dict:
    return {k: d[k] for k in keys if isinstance(d, dict) and k in d}


def for_upload(doc: dict | None) -> dict | None:
    """scenarios.json for the bundle, rebuilt field by field: codes, places (file, line, symbol, site ids, already in the
    inventory), short table names and numbers. No SQL text of any kind, no parameter values, no database, host, account,
    application label or client name."""
    if not doc or not isinstance(doc.get("candidates"), list):
        return None
    cands = []
    for c in doc["candidates"]:
        o = c.get("outcome") or {}
        ev = o.get("evidence") or {}
        cands.append({
            "id": c.get("id"), "fingerprint": c.get("fingerprint"), "scenario": c.get("scenario"), "rules": list(c.get("rules") or []),
            "statement": _pick(c.get("statement"), STATEMENT_KEYS), "also_fires_on_code": list(c.get("also_fires_on_code") or []),
            "measured": _pick(c.get("measured"), NUMBER_KEYS) or None,
            "evidence": [_pick(e, EVIDENCE_KEYS) for e in c.get("evidence") or []],
            "changes": [_pick(x, ("change", "touches", "proof")) for x in c.get("changes") or []], "proof": c.get("proof"),
            "bench": _pick(c.get("bench"), ("finding", "built", "why_not")),
            "variants": [_pick(v, VARIANT_KEYS) for v in c.get("measured_variants") or []],
            "outcome": {"state": o.get("state"), "reason": o.get("reason"),
                        "evidence": {k: ev[k] for k in ("kind", "rows_ratio", "bytes_ratio", "memory_ratio", "read_rows", "read_bytes", "result_rows",
                                                        "fidelity", "variants_on", "trade_off", "next_step", "insert_cost") if k in ev}} if o else None,
        })
    acc = [{**_pick(a, ("engine", "window_hours", "shapes", "read_bytes_in_shapes")),
            **_pick(a, ("read_bytes_total",)), "first_fit": [{**_pick(r, ("scenario", "shapes", "executions", "read_bytes", "share_of_read_bytes")), "fits": _pick(r.get("fits"), ("shapes", "read_bytes", "share_of_read_bytes"))}
                          for r in a.get("first_fit") or []],
            "overlap_bytes": {k: {kk: int(vv) for kk, vv in (v or {}).items()} for k, v in (a.get("overlap_bytes") or {}).items() if k in SCENARIOS}}
           for a in doc.get("accounting") or []]
    s = doc.get("summary") or {}
    summary = {k: s[k] for k in ("statements", "unparsed", "candidates", "by_scenario", "by_rule", "by_proof", "empty_runs_bytes_estimate",
                                 "bound", "with_variants", "runnable_built", "not_bound", "states", "reasons") if k in s}
    settings = {k: v for k, v in (doc.get("settings") or {}).items() if isinstance(v, (int, float, bool, str)) or k == "order"}
    return {"schema_version": doc.get("schema_version", 1), "generated_at": doc.get("generated_at"), "settings": settings,
            "summary": summary, "accounting": acc, "candidates": cands, "rules": {k: list(v) for k, v in RULES.items()}}
