"""How the access-path advisors are shown, both engines through one view: the CLI lines and the report section.

Everything here reads the shared shape (advisors.shared: run_bundle.schema.json $defs.table_suggestion) plus each
advisor's table rows. Per table, one suggestion per row: the change, the statements it serves drawn as bars (what each
read with the change against what it read before; a dashed bar for a statement claimed but not measured), the gain
beside the cost (insert time with its measured spread, storage), and the state. Nothing is called a win unless the
sandbox verified it; a trade-off is never one."""

from __future__ import annotations

import html

from . import advisors

from .fixgroups import STATE_LABEL, display_state, plural, state_words  # noqa: E402

STATE_ORDER = {"fixed": 0, "index": 1, "blocked": 2, "not_judged": 3, "nothing_to_gain": 4}
ENGINE_LABEL = {"clickhouse": "ClickHouse", "postgres": "PostgreSQL", "sqlite": "SQLite", "mongodb": "MongoDB"}
KIND_LABEL = {"skip_index": "skip index", "projection": "projection", "aggregating_projection": "aggregating projection",
              "ordering_key": "new sorting key", "dedup_on_read": "FINAL rewrite", "index": "index", "partial_index": "partial index",
              "covering_index": "covering index (INCLUDE)", "expression_index": "expression index"}
RULE_LABEL = {"prewhere_keys": "key filters in PREWHERE", "filter_into_final": "filters into the FINAL subquery",
              "per_partition_final": "FINAL per partition", "limit_1_by": "LIMIT 1 BY the key", "argmax": "argMax by the key",
              "drop_final": "FINAL dropped"}
LOCALITY_LABEL = {"sorting_key": "placement: sorting key", "time_parts": "placement: parts cut by time", "profile_expression": "placement: profile expression",
                  "unique_values": "placement does not matter (unique values)", "catalog_only": "placement unknown (catalog values only)",
                  "agent_values": "placement unknown (profile values only)", "unknown": "placement unknown"}
REASON_WORDS = {
    "verified": "reads less on the statements it serves, the same rows, the insert side within the limits",
    "fix_costs_inserts": "reads less, but costs inserts above the limits: a trade-off",
    "insert_cost_near_limit": "reads less; insert cost near the limit: the measured spread of the insert time crosses it (a trade-off)",
    "fix_results_differ": "a statement returned other rows with it",
    "regresses_other_statements": "another statement of the table reads more with it",
    "no_variant_reads_less": "measured: the statements it serves read no less",
    "needs_partial_index_on_states": "the index walks an order to find the rows in a few states: no win on generated data; the fix to try is a partial index on those states",
    "engine_did_not_use_it": "the server did not use it for the statements it was built for",
    "skip_index_locality_unknown": "could not be judged on generated data: where the column's values sit in production is not known",
    "claimed_not_measured": "no statement it serves has a runnable form: claimed, not measured",
    "insert_cost_not_measured": "reads less, but its insert side could not be measured",
    "sandbox_could_not_run": "the sandbox could not build it or run a statement",
    "sandbox_table_not_loaded": "the table could not be built in the sandbox",
    "bench_not_run": "not benchmarked yet",
    "a_projection_serves_it": "a projection with the same order serves the same statements, for less",
    "already_cheap_measured": "the statements it serves already read little",
    "negligible_gain": "Too small to matter: the statements it serves save little per run",
    "already_indexed": "Already has an index (an existing index already finds the rows it reads)",
    "same_as_another": "verified, the same index as another suggestion (a permutation, a covering twin, a prefix or a partial copy): counted once",
    "fix_slows_other_statements": "a statement it serves or another of the table reads more or runs clearly slower with it: a trade-off",
    "not_usable_as_written": "the statements bound a column the projection does not keep: the engine can not use it",
    "parameters_match_no_rows": "the statements it serves read nothing on the sandbox: their values match no rows there",
    "sameness_not_shown": "reads less, the same rows not shown",
    "measured_on_production": "Read side measured on production (simulated), insert side verified",
    "production_floor": "counted on production: the statements already read only granules that hold their rows",
    "production_counts_disagree": "could not be judged: the sandbox's marks and production's row counts disagree",
    "table_too_small": "nothing to gain: the table is read whole in a few granules (counted on production's catalog, no statement sent)",
}


def production_text(s: dict) -> str:
    """What production's counts say (realdb/locality.py), in the report's words: never a win, the spread always shown."""
    ed = s.get("engine_detail") or {}
    p = ed.get("production") or {}
    if p.get("status") != "answered" or p.get("ratio") is None:
        return ""
    over = p.get("counted_over") or {}
    sp = p.get("spread") or {}
    window = (f"the last {p['window_hours']:g} h" + (" (assumed: the statement's bound is a parameter)" if "assumed" in str(p.get("window_basis")) else "")
              if p.get("window_hours") else "any time (the statement has no time bound)")
    where = f"{over.get('parts')} part(s), {int(over.get('rows') or 0):,} rows" + (" (not every part in scope)" if over.get("cut") else "")
    est = " An estimate: granules from the rows per mark (the server is older than 25.8)." if p.get("estimate") else ""
    if s["kind"] in ("projection", "aggregating_projection", "ordering_key"):
        second = (s.get("read_gain") or {}).get("read_ratio_typical") is not None
        return (("Production's row counts, a second opinion: " if second else "Estimate from row counts on production: ")
                + f"about x{p['ratio']:g} of the marks the key selects now (rows of the new key's prefix a part, rounded up to granules; "
                f"draws x{sp.get('draw_min')}–x{sp.get('draw_max')}), over {p.get('probes')} values from {window} in {where}."
                + ("" if second else " Not run.") + est)
    what_ = f"{ed.get('type')} on {ed.get('expr') or ed.get('column')}"
    if p.get("by_rank"):
        ranks = ", ".join(f"rank {r['rank']} ({pct(r.get('share'))} of rows): x{r['ratio']}" for r in p["by_rank"] if r.get("ratio") is not None)
        detail = f"per value by frequency: {ranks}"
    elif p.get("thresholds"):
        detail = "per threshold: " + ", ".join(f"{t['threshold']}: x{t['ratio']}" for t in p["thresholds"] if t.get("ratio") is not None)
    else:
        detail = (f"over all {p.get('probes')}: x{p['ratio']:g}; draws x{sp.get('draw_min')}–x{sp.get('draw_max')}"
                  + (f"; for a tenth of the values x{sp['probe_p10']} or less, for a tenth x{sp['probe_p90']} or more"
                     if sp.get("probe_p10") is not None and sp.get("probe_p90") is not None else ""))
    floor = f" Granules that hold a matching row: x{p['floor']:g}." if p.get("floor") is not None else ""
    return (f"Not built. Counted on production over values drawn from rows of {window} in {where}: {what_} would leave "
            f"x{p['ratio']:g} of the granules the key selects now ({detail}).{floor} Granules, not seconds; the result depends on "
            f"which values production asks for.{est}")
HYGIENE_WORDS = {"duplicate_index": "duplicate", "redundant_prefix_index": "left prefix of another", "invalid_index": "invalid (failed build)",
                 "unused_index": "no scan since statistics began"}
PLAN_MARK = "<!--codecop-plan:{}-->"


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


def _state(s: dict) -> str:
    from .indexadd import is_index      # an index to add is its own state here, never "fixed"
    return "index" if is_index(s.get("outcome")) else (s.get("outcome") or {}).get("state") or ""


# ---- the tables -----------------------------------------------------------------------------------------------------

def table_rows(stage: dict | None) -> list[dict]:
    """Each advisor's tables as one row shape: {engine, table, facts, statements, load, load_text}."""
    out = []
    for eng, doc in advisors.docs(stage):
        weights = (doc.get("basis") or {}).get("weights") or "static"
        for t in doc.get("tables") or []:
            if eng == "clickhouse":
                facts = f"key ({', '.join(t.get('sorting_key') or [])})" + (f" · partition {t['partition_key']}" if t.get("partition_key") else "")
                n = len(t.get("statements") or [])
                load, load_text = float(t.get("read_bytes") or 0), f"{human_bytes(t.get('read_bytes'))} read ({t.get('load_basis')})"
            else:
                facts = f"{len(t.get('existing_indexes') or [])} indexes known ({', '.join(t.get('index_basis') or []) or 'no source'})"
                n = int(t.get("statements") or 0)
                load = float(t.get("weight") or 0)
                load_text = f"{human_bytes(load)} read (measured)" if weights == "measured" else f"weight {load:g} (static: entry points and loops)"
            out.append({"engine": eng, "table": t["table"], "facts": facts, "statements": n, "load": load, "load_text": load_text})
    return out


# ---- one suggestion -----------------------------------------------------------------------------------------------

def what(s: dict) -> str:
    ed = s.get("engine_detail") or {}
    k = s["kind"]
    if s.get("engine") == "mongodb":
        fix = ed.get("fix") or {}
        return fix.get("text") or f"index ({', '.join(ed.get('columns') or [])})"
    if s.get("engine") in ("postgres", "sqlite"):
        out = f"{ed.get('method') or 'btree'} ({', '.join(ed.get('columns') or [])})"
        if ed.get("include"):
            out += f" INCLUDE ({', '.join(ed['include'])})"
        if ed.get("where"):
            out += f" WHERE {ed['where']}"
        return out
    if k == "skip_index":
        g = ed.get("granularity_chosen")
        return f"{ed.get('type')} on {ed.get('expr')}" + (f", granularity {g}" if g else f", granularity {'/'.join(map(str, ed.get('granularities') or []))} tried")
    if k == "projection":
        return f"ordered by ({', '.join(ed.get('order_by') or [])}), {len(ed.get('columns') or [])} column(s)" + (" (a full copy)" if ed.get("full_copy") else "")
    if k == "aggregating_projection":
        return f"GROUP BY {', '.join(ed.get('group_by') or [])}: {', '.join(ed.get('aggregates') or [])}"
    if k == "ordering_key":
        return f"({', '.join(ed.get('new_key') or [])}) instead of ({', '.join(ed.get('old_key') or [])})"
    return RULE_LABEL.get(ed.get("rule"), ed.get("rule") or "")


def gain_text(s: dict) -> str:
    g = s.get("read_gain") or {}
    serves = s.get("serves") or []
    n = len(serves)
    measured = sum(1 for sv in serves if sv.get("claimed") is False)
    share = g.get("load_share")
    out = f"serves {n} statement{'s' if n != 1 else ''}" + (f" covering {pct(share)} of the table's read load ({g.get('load_share_basis')})" if share is not None else "")
    if measured:
        out += f"; {measured} measured"
        if g.get("read_ratio_typical") is not None:
            out += f", reads {pct(1 - g['read_ratio_typical'])} less" + (" on the typical run" if g.get("read_ratio_heavy") is not None else "")
        if g.get("read_ratio_heavy") is not None:
            out += f", {pct(1 - g['read_ratio_heavy'])} less on the heavy run"
    else:
        out += "; claimed, not measured"
    prod = production_text(s)
    t = (s.get("engine_detail") or {}).get("production_trial") or {}
    if t.get("status") == "answered" and t.get("ratio") is not None:
        prod = (prod.rstrip(".") + ". " if prod else "") + (f"Trial on one production partition: x{t['ratio']:g} of the marks per run "
                                                             f"over {t.get('runs_trial')} runs after the build")
    return f"{out}. {prod.rstrip('.')}" if prod else out


def _x(v) -> str:
    return f"x{v:g}" if isinstance(v, (int, float)) else "x-"


def cost_text(s: dict) -> str:
    w = s.get("write_cost") or {}
    if w.get("measured"):
        rng = w.get("insert_time_ratio_range")
        spread = isinstance(rng, list) and len(rng) == 2 and rng[0] != rng[1]
        limit = (w.get("thresholds") or {}).get("insert_cost_max_time_ratio")
        if w.get("near_limit") and spread:
            head = f"insert cost near the limit: inserts {_x(rng[0])} to {_x(rng[1])} over {w.get('rounds')} rounds, the limit {_x(limit)}"
        else:
            head = f"inserts {_x(w.get('insert_time_ratio'))}" + (f" ({_x(rng[0])} to {_x(rng[1])} over {w.get('rounds')} rounds)" if spread else "")
        parts = [head, f"storage {_x(w.get('storage_ratio'))}"]
        if w.get("parts_ratio") is not None:
            parts.append(f"parts {_x(w['parts_ratio'])}")
        if w.get("wal_bytes_ratio") is not None:
            parts.append(f"WAL {_x(w['wal_bytes_ratio'])}")
        return ", ".join(parts)
    if s["kind"] == "dedup_on_read":
        return "no table change"
    return "insert side not measured" + (f" ({str(w.get('reason')).replace('_', ' ')})" if w.get("reason") else "")


def reason_text(s: dict) -> str:
    o = s.get("outcome") or {}
    from . import indexadd
    if indexadd.is_index(o):
        return indexadd.words(o["evidence"][indexadd.MARK]) + (f"; {o['words']}" if o.get("words") else "")
    return o.get("words") or REASON_WORDS.get(o.get("reason"), str(o.get("reason") or "").replace("_", " "))


CSS = """
.adv-bars{display:grid;grid-template-columns:auto 1fr auto;gap:2px 8px;align-items:center;font-size:12px;min-width:260px}
.adv-bar{height:10px;background:var(--track);border-radius:3px;overflow:hidden;position:relative}
.adv-bar i{display:block;height:100%;background:#2f7d4f}
.adv-bar.worse i{background:#b3261e}.adv-bar.claimed{background:none;border:1px dashed #9aa0a6}
.adv-k{font-weight:600}
"""


def _bars(s: dict, limit: int = 8) -> str:
    rows = []
    for sv in (s.get("serves") or [])[:limit]:
        label = sv.get("finding") or (sv.get("file") and f"{str(sv['file']).split('/')[-1]}:{sv.get('line')}") or str(sv.get("statement") or "")[:18]
        share = sv.get("weight_share")
        m = (sv.get("measured") or {}).get("typical")
        if m and s.get("engine") == "mongodb" and m.get("before_rows") is not None:
            # documents and index keys examined (MongoDB has no bytes-read counter)
            b = int(m.get("before_rows") or 0) + int(m.get("before_keys") or 0)
            a = int(m.get("after_rows") or 0) + int(m.get("after_keys") or 0)
            m = {**m, "before_bytes": b, "after_bytes": a} if b else None
            examined = True
        else:
            examined = False
        if m and m.get("before_bytes"):
            r = (m.get("after_bytes") or 0) / m["before_bytes"]
            cls = "adv-bar worse" if r > 1 else "adv-bar"
            note = f"x{r:.2f}" + ("" if sv.get("engine_used") is not False else " (not used)")
            title = (f"{m.get('after_bytes'):,} of {m['before_bytes']:,} documents and index keys examined" if examined
                     else f"{human_bytes(m.get('after_bytes'))} of {human_bytes(m['before_bytes'])}")
            if m.get("before_pages") is not None:
                title += f" ({m.get('after_pages')} of {m['before_pages']} pages)"
            if (sv.get("engine_detail") or {}).get("fresh_run"):
                title += "; index-only: the run with pages not all-visible"
            rows.append(f"<span class=mono>{_e(label)}</span><span class='{cls}' title='{_e(title)}'>"
                        f"<i style='width:{min(r, 1) * 100:.1f}%'></i></span><span>{_e(note)} · {pct(share)}</span>")
        else:
            why = (sv.get("engine_detail") or {}).get("why_not_measured")
            rows.append(f"<span class=mono>{_e(label)}</span><span class='adv-bar claimed'></span><span>claimed"
                        + (f" ({_e(str(why).replace('_', ' '))})" if why else "") + f" · {pct(share)}</span>")
    more = f"<span></span><span class=muted>{len(s['serves']) - limit} more</span><span></span>" if len(s.get("serves") or []) > limit else ""
    return f"<div class=adv-bars>{''.join(rows)}{more}</div>"


def _chips(s: dict) -> str:
    ed = s.get("engine_detail") or {}
    out = []
    if s["kind"] == "skip_index":
        out.append(_tag(LOCALITY_LABEL.get(ed.get("locality_basis"), ed.get("locality_basis") or ""), "verified" if ed.get("measurable") else "unverified dashed"))
        for t in ed.get("trials_measured") or []:
            out.append(_tag(f"granularity {t['granularity']}: x{t['read_ratio']}" if t.get("read_ratio") is not None else f"granularity {t['granularity']}: -"))
    if s["kind"] == "aggregating_projection" and not ed.get("usable", True):
        out.append(_tag("bound on the raw time column", "unverified dashed"))
    if s["kind"] == "ordering_key":
        out.append(_tag(f"key serves {pct(ed.get('served_share_old'))} → {pct(ed.get('served_share_new'))} of the load ({ed.get('share_basis')})"))
    if ed.get("needs_setting"):
        out.append(_tag(f"needs {ed['needs_setting']}", "unverified"))
    if ed.get("covering_of"):
        out.append(_tag(f"covering form of {ed['covering_of']}: index-only reads measured with pages not all-visible"))
    if ed.get("alternative_of"):
        out.append(_tag(f"other column order of {ed['alternative_of']}: both measured"))
    if ed.get("extends"):
        out.append(_tag("extends " + ", ".join(ed["extends"])))
    if ed.get("updated_columns"):
        out.append(_tag("UPDATEs set " + ", ".join(ed["updated_columns"]) + ": no HOT update there", "unverified"))
    vis = ed.get("visibility") or {}
    if vis.get("measured") and vis.get("all_visible_share") is not None:
        out.append(_tag(f"index-only reads measured with {pct(vis['all_visible_share'])} of the pages all-visible"))
    worse = [o for o in s.get("others_measured") or [] if o.get("verdict") == "slower"]
    if s.get("engine") in ("postgres", "sqlite", "mongodb") and s.get("others_measured"):
        n = len(s["others_measured"])
        out.append(_tag(f"{n - len(worse)} of {n} other statements not worse", "failed" if worse else ""))
    if (s.get("size") or {}).get("bytes_sandbox") is not None:
        out.append(_tag(f"+{human_bytes(s['size']['bytes_sandbox'])} at sandbox scale"))
    return "".join(out)


def _row(x: dict) -> str:
    o = x.get("outcome") or {}
    ddl = "; ".join(x.get("ddl") or []) or (x.get("engine_detail") or {}).get("note", "")
    from .fixgroups import display_state
    state = display_state(o)
    return (f"<tr><td class=mono>{_e(x['id'])}</td><td><span class=adv-k>{_e(KIND_LABEL.get(x['kind'], x['kind']))}</span> {_e(what(x))}"
            f"<div class=muted><code>{_e(ddl[:220])}</code></div><div class=chips>{_chips(x)}</div></td>"
            f"<td>{_bars(x)}<div class=muted>{_e(gain_text(x))}</div></td><td>{_e(cost_text(x))}</td>"
            f"<td>{_tag(state_words(o), state) if state else ''}<div class=muted>{_e(reason_text(x))}</div></td></tr>"
            f"<tr class=adv-plan><td></td><td colspan=4>{PLAN_MARK.format(_e(x['id']))}</td></tr>")


def html_section(stage: dict | None, limit_tables: int = 25, hidden: set | None = None) -> str:
    """The "Access paths, per table" section of report.html: every engine's suggestions, one block per table. `hidden`
    (engine:id, showless.py): suggestions the default view leaves out, counted in one line instead."""
    stage = advisors.wrap(stage) if stage and "engines" not in stage else stage
    sh = advisors.shared(stage) if stage else {}
    sugg = sh.get("table_suggestions") or []
    left = [s for s in sugg if f"{s.get('engine')}:{s.get('id')}" in (hidden or set())]
    sugg = [s for s in sugg if f"{s.get('engine')}:{s.get('id')}" not in (hidden or set())]
    hyg = sh.get("index_hygiene") or []
    if not sugg and not hyg:
        return ""
    states: dict[str, int] = {}
    for s in sugg:
        if _state(s):
            states[_state(s)] = states.get(_state(s), 0) + 1
    engines = sorted({s["engine"] for s in sugg} | {h["engine"] for h in hyg}, key=advisors.ENGINES.index)
    cards = (f"<div class=card><b>{len(sugg)}</b>suggestions</div><div class=card><b>{len({(s['engine'], s['table']) for s in sugg})}</b>tables</div>"
             f"<div class=card><b>{states.get('fixed', 0)}</b>fixed (verified on the sandbox)</div>"
             f"<div class=card><b>{states.get('index', 0)}</b>indexes to add (verified; cost write time and storage)</div>")
    st_chips = "".join(_tag(f"{STATE_LABEL[k]} {states[k]}", k) for k in STATE_ORDER if states.get(k)) or _tag("not benchmarked yet", "unverified")
    by_table: dict[tuple, list[dict]] = {}
    for s in sugg:
        by_table.setdefault((s["engine"], s["table"]), []).append(s)
    hyg_by: dict[tuple, list[dict]] = {}
    for h in hyg:
        hyg_by.setdefault((h["engine"], h["table"]), []).append(h)
    rows = {(t["engine"], t["table"]): t for t in table_rows(stage)}
    keys = sorted(set(by_table) | set(hyg_by), key=lambda k: (min([STATE_ORDER.get(_state(x), 4) for x in by_table.get(k, [])] or [5]),
                                                               advisors.ENGINES.index(k[0]), -(rows.get(k) or {}).get("load", 0.0), k[1]))
    blocks = []
    for key in keys[:limit_tables]:
        t = rows.get(key) or {"facts": "", "statements": 0, "load_text": ""}
        mine = sorted(by_table.get(key, []), key=lambda x: (STATE_ORDER.get(_state(x), 4), x["id"]))
        h = "".join(f"<div>{_tag(HYGIENE_WORDS.get(x['code'], x['code']), 'unverified')} <span class=mono>{_e(x.get('index'))}</span>"
                    + (f" ({_e(x.get('same_as') or x.get('covered_by'))})" if x.get("same_as") or x.get("covered_by") else "")
                    + (f" <span class=muted>{_e(x.get('caveat'))}</span>" if x.get("caveat") else "") + "</div>" for x in hyg_by.get(key, []))
        blocks.append(f"<h4>{_e(key[1])} · {_e(ENGINE_LABEL.get(key[0], key[0]))} · {_e(t['facts'])} · {plural(t['statements'], 'statement')} · {_e(t['load_text'])}</h4>"
                      + ("<div class=wrap><table><tr><th>Id</th><th>Change</th><th>Statements it serves (read with it / before)</th><th>Cost</th>"
                         f"<th>State</th></tr>{''.join(_row(x) for x in mine)}</table></div>" if mine else "")
                      + (f"<div class=muted><b>Evidence only</b> (index hygiene, never a fix){h}</div>" if h else ""))
    more = f"<p class=muted>{len(keys) - limit_tables} more tables in advisor.json.</p>" if len(keys) > limit_tables else ""
    return (f"<style>{CSS}</style><h2>Access paths, per table</h2><p class=muted>{_e(' and '.join(ENGINE_LABEL[e] for e in engines))} · rule-based, no agent</p>"
            f"<div class=cards>{cards}</div><div class=chips>{st_chips}</div>{''.join(blocks)}{more}"
            + (f"<p class=muted>{len(left)} more suggestion(s) not shown by default (trade-offs or untrusted ground): in "
               "findings.json default_view and with codecop report --all.</p>" if left else "") +
            "<p class=muted>Each suggestion is built once on the sandbox table and every runnable statement of the table is measured with it: "
            "the statements it serves (same rows) and the others (no regression), then its insert side. A statement with no runnable form is "
            "claimed, not measured, and never counts toward a gain. A suggestion is fixed only when the sandbox measured it reading less with "
            "the same rows and its insert side within the limits; an insert side over a limit, or whose measured spread crosses it, is a "
            "trade-off. A skip index whose column's placement in the sandbox is not production's could not be judged on generated data.</p>")


# ---- the console --------------------------------------------------------------------------------------------------

def summary_lines(stage: dict | None, limit: int = 15) -> list[str]:
    stage = advisors.wrap(stage) if stage and "engines" not in stage else stage
    if not stage:
        return []
    sh = advisors.shared(stage)
    out = []
    rows = {(t["engine"], t["table"]): t for t in table_rows(stage)}
    for eng, doc in advisors.docs(stage):
        mine = [s for s in sh["table_suggestions"] if s["engine"] == eng]
        tables = {s["table"] for s in mine}
        by_kind: dict[str, int] = {}
        states: dict[str, int] = {}
        for s in mine:
            by_kind[s["kind"]] = by_kind.get(s["kind"], 0) + 1
            if _state(s):
                states[_state(s)] = states.get(_state(s), 0) + 1
        s = doc.get("summary") or {}
        n_hyg = sum(1 for h in sh["index_hygiene"] if h["engine"] == eng)
        out.append(f"advisor    {ENGINE_LABEL[eng]}: {len(mine)} suggestions on {len(tables)} of {len(doc.get('tables') or [])} tables · "
                   + " · ".join(f"{KIND_LABEL.get(k, k)} {v}" for k, v in by_kind.items())
                   + (f" · runnable forms built {s.get('runnable_built')}" if s.get("runnable_built") is not None else "")
                   + (f" · {n_hyg} index hygiene notes (evidence only)" if n_hyg else ""))
        if states:
            out.append("           " + " · ".join(f"{STATE_LABEL[k]} {states[k]}" for k in STATE_ORDER if states.get(k)))
        shown = 0
        for key in [k for k in rows if k[0] == eng]:
            here = [x for x in mine if x["table"] == key[1]]
            if not here:
                continue
            shown += 1
            if shown > limit:
                break
            t = rows[key]
            out.append(f"  {key[1]}  {t['facts']}  {t['statements']} statements, {t['load_text']}")
            for x in here[:8]:
                o = x.get("outcome") or {}
                out.append(f"    {x['id']}  {KIND_LABEL.get(x['kind'], x['kind']):<22} {what(x)[:90]}")
                out.append(f"           {gain_text(x)}; {cost_text(x)}" + (f"  [{state_words(o)}: {o.get('reason')}]" if o else ""))
            if len(here) > 8:
                out.append(f"    … {len(here) - 8} more in advisor.json")
    return out
