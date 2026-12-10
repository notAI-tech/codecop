"""How patterns are shown: the CLI summary, the hand-off text for a developer or a coding agent, and the report section.

Everything here is built from patterns.json alone (fixed vocabularies, no free text), so `codecop handoff` and `codecop report`
work on an out dir of any age that has the file.
"""

from __future__ import annotations

import html
import json
from collections import Counter
from pathlib import Path

from .patterns import KIND_LABEL, SET_ASIDE
from .fixgroups import plural
from .formerly import code as _code  # next-step codes stored before the rename

CHANGE_TEXT = {
    "batch_into_one_statement": "Write all items in one statement (one INSERT with a row per item, or one DELETE over the items' keys)",
    "batch_into_one_query": "Fetch for all items in one query (IN over the items' keys, or a join), then look each item up in memory",
    "join_into_driver": "Join the per-item table into the query that produces the items",
    "read_only_what_changed": "Read again only the windows whose source rows changed since the last run",
    "run_less_often": "Run the loop less often",
    "move_out_of_loop": "Run the query once before the loop: it takes nothing from the item",
    "cheaper_probe": "Ask a cheaper question first (a count, or the newest change time) before reading rows",
    "longer_interval_or_push": "Poll less often, or be told about changes",
    "one_pass": "Read the rows once and derive the other results from them",
    "cache_or_dictionary": "Keep the answer in memory or a dictionary, with a stated staleness",
    "rollup_or_materialized_view": "Maintain the aggregate incrementally (a rollup or a materialized view)",
    "filter_in_query": "Filter, sort or cut in the query instead of in the code",
    "keyset_paging": "Page by the last key seen instead of OFFSET",
}
TOUCHES_TEXT = {"code": "the code", "query": "the query", "table": "the table", "frequency": "how often it runs",
                "source": "where the answer comes from"}
PROOF_TEXT = {
    "data_side_verifiable": "the data side can be verified: one query against the sandbox, same rows, less work (not run: the pattern benchmark is not built yet)",
    "evidence_only": "evidence only: the same work fewer times, nothing to benchmark",
    "trade_off": "a trade-off against freshness: never a verified win",
}
PROOF_TAG = {"data_side_verifiable": "Data side verifiable", "evidence_only": "Evidence only", "trade_off": "Trade-off"}
UNKNOWN_TEXT = {
    "batched_query_not_benchmarked": "whether one batched query reads less: not benchmarked",
    "items_per_turn": "how many items a run iterates: not in the code",
    "how_often_the_data_changes": "how often the rows change between runs: not read by the pull",
    "senders": "how many processes run this loop",
    "repeated_parameters": "how many runs used the same parameters",
    "which_loop": "which loop sends these queries",
    "what_the_code_does_with_rows": "what the code does with the rows",
    "page_depth": "how deep the pages go",
}
CONFIDENCE_TEXT = {"code_and_production": "seen in code and in production", "production_only": "in production only",
                   "code_only": "in code only"}
NOTE_TEXT = {
    "no_workload": "no query log was pulled", "not_in_the_log": "no member was found in the query log",
    "log_disagrees_with_code": "the log disagrees with the code's count", "driver_not_measured": "the driver query is not in the log",
    "inner_bound_not_in_code": "the inner loop's bound is not in the code", "queries_shared_with_other_patterns": "a member query is in other patterns too",
    "source_not_located": "no call site sends these shapes", "sites_in_different_functions": "their call sites are in different functions",
    "filter_looks_like_a_watermark": "the filter looks like 'newer than X': likely a poll",
}
GUESS_TEXT = {"guessed_call": "a call on the way was guessed", "named_not_called": "a function is handed over, not called",
              "loop_variable_not_traced": "whether the item reaches the query was not traced",
              "driver_guessed": "the driver query was guessed", "framework_calls_per_row": "the framework calls it once per row",
              "lazy_load_eager_unknown": "a lazy load whose instances were loaded elsewhere: whether that query eager-loads it was not read"}
COLLECTION_TEXT = {"query": "rows of a query", "parameter": "a parameter", "field": "a field", "local": "a list built here",
                   "call": "what a call returns", "literal": "a literal list", "constant": "a constant", "range": "a range",
                   "framework": "rows the framework iterates", "unknown": "a collection"}
SET_ASIDE_TEXT = {
    "already_batches": "loop already batches", "retry": "retry wrappers", "leaves_when_done": "loops that leave when the work is done",
    "long_running": "workers that wait for the next message", "small_fixed_list": "short literal lists", "time_steps_only": "steps through time alone",
    "unknown_loop": "loops of unknown kind", "loop_writes": "the loop also writes (the read may change)",
    "loaded_once_per_instance": "a relation loaded once per object", "guarded_by_loop_variable": "runs for one kind of item only",
    "loop_variable_may_reach": "the item may reach the query", "runs_once_then_leaves": "runs once, then leaves the loop",
    "one_off_code": "migrations and other one-off code",
    "runs_a_pipeline": "each turn runs a whole job (statements in many functions, several calls down)",
}


def load(out_dir: Path) -> dict | None:
    target = out_dir / "patterns.json"
    return json.loads(target.read_text()) if target.exists() else None


def find(data: dict, ref: str) -> dict | None:
    """A pattern by its id in this run (P-001) or its fingerprint (pat_...)."""
    ref = ref.strip()
    for p in data.get("patterns") or []:
        if ref in (p.get("id"), p.get("fingerprint")):
            return p
    return None


def human_bytes(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit, size in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}" if n / size < 100 else f"{n / size:,.0f} {unit}"
    return f"{n:.0f} B"


def pct(share) -> str:
    return "-" if share is None else f"{share * 100:.1f}%" if share >= 0.001 else "<0.1%"


def where(p: dict) -> str:
    if p.get("loops"):
        lp = p["loops"][0]
        return f"{lp.get('file')}:{lp.get('line')}"
    m = (p.get("members") or [{}])[0]
    t = p.get("tables") or []
    return f"{m.get('file')}:{m.get('line')}" if m.get("file") else (", ".join(t[:4]) + (f" +{len(t) - 4}" if len(t) > 4 else "")) or "source not located"


def loop_words(lp: dict) -> str:
    var = ", ".join(lp.get("vars") or []) or "item"
    if lp.get("kind") == "time-window":
        return f"for each time step ({var})" + (f", {lp['bound']} in the code" if lp.get("bound") else "")
    if lp.get("kind") == "retry-poll":
        return "until stopped, waiting between passes"
    if lp.get("kind") == "fixed":
        return f"for each of {lp.get('bound') or 'a fixed number of'} {var}"
    over = f" in {lp['over']}" if lp.get("over") else ""
    return f"for each {var}{over} ({COLLECTION_TEXT.get(lp.get('collection') or 'unknown', 'a collection')})"


def not_benchmarkable(p: dict) -> str:
    """The engine of a pattern CodeCop has no sandbox for ("mysql"), else ""."""
    from . import engines
    eng = p.get("engine") or ""
    return eng if eng and eng != "mixed" and eng not in engines.supported() else ""


def _engine_tag(p: dict) -> str:
    eng = not_benchmarkable(p)
    return _tag(f"engine not benchmarkable ({eng})", "dashed") if eng else ""


def summary_lines(data: dict, limit: int = 5) -> list[str]:
    """The patterns stage in a few lines, then the heaviest patterns."""
    s = data.get("summary") or {}
    aside = s.get("set_aside") or {}
    by_conf = s.get("by_confidence") or {}
    out = [f"patterns   {plural(s.get('patterns', 0), 'pattern')} from {plural(s.get('loops', 0), 'loop')} above {plural(s.get('select_sites_in_loops', 0), 'read')}"
           f" · code verified {s.get('code_verified', 0)} · guessed {s.get('patterns', 0) - s.get('code_verified', 0) - by_conf.get('production_only', 0)}"]
    by_kind = s.get("by_kind") or {}
    if by_kind:
        out.append("           " + " · ".join(f"{KIND_LABEL[k].lower()} {n}" for k, n in by_kind.items()))
    if by_conf:
        out.append("           " + " · ".join(f"{CONFIDENCE_TEXT[k]} {n}" for k, n in by_conf.items()))
    if aside:
        out.append("           set aside: " + " · ".join(f"{SET_ASIDE_TEXT.get(k, k)} {v['loops']}" for k, v in aside.items() if k in SET_ASIDE))
    pats = data.get("patterns") or []
    engines_seen = Counter(p.get("engine") or "unknown" for p in pats)
    if engines_seen and set(engines_seen) != {"unknown"}:
        out.append("           engines: " + " · ".join(f"{e} {n}" + (" (engine not benchmarkable)" if not_benchmarkable({"engine": e}) else "")
                                                   for e, n in engines_seen.most_common()))
    # the patterns a sandbox can judge are listed first; one on an engine CodeCop has no sandbox for says so
    for p in sorted(pats, key=lambda p: bool(not_benchmarkable(p)))[:limit]:
        m = p.get("measured") or {}
        code = p.get("code") or {}
        lead = f"  {p['id']} {p['label'].lower():34s} {where(p)}"
        out.append(lead)
        n = p.get("member_count", 0)
        bits = [f"{n} quer{'y' if n == 1 else 'ies'}" if n or not m else f"{m.get('shapes', 0)} shapes, no call site sends them"]
        if m:
            bits.append(f"{pct(m.get('share_of_read_bytes'))} of bytes read · {human_bytes(m.get('read_bytes'))} · {m.get('executions', 0):,} runs")
        bits.append(CONFIDENCE_TEXT[p["confidence"]] + (f", code {code['evidence']}" if code else ""))
        if not_benchmarkable(p):
            bits.append(f"engine not benchmarkable ({not_benchmarkable(p)})")
        out.append("        " + " · ".join(bits))
    return out


def handoff(data: dict, p: dict, repo: dict | None = None) -> str:
    """Plain text for the developer or their coding agent: where, what happens, what was measured, what is suggested
    and not verified, what is not known, and how to check the change.

    The text is pinned to one golden text (schemas/fixtures/handoff_pattern.json and .txt) by cli/tests/test_patterns.py."""
    repo = repo or {}
    at = " @ " + str(repo["commit"])[:8] if repo.get("commit") else ""
    lines = [f"CodeCop pattern {p['id']} ({p['fingerprint']}) · {repo.get('name', '')}{at} · {p['label']}", ""]
    lines.append("Where")
    for i, lp in enumerate(p.get("loops") or []):
        lines.append(f"  {'  ' * i}{lp.get('file')}:{lp.get('line')}  {lp.get('function') or ''}  {loop_words(lp)}")
    if p.get("driver"):
        d = p["driver"]
        lines.append(f"  the items are the rows of the query at {d.get('file')}:{d.get('line')} {d.get('symbol') or ''}".rstrip()
                     + ("" if d.get("verified") else " (guessed)"))
    for ep in p.get("entry_points") or []:
        lines.append(f"  reached from {ep.get('kind')} {ep.get('name')}")
    if not p.get("loops") and p.get("tables"):
        lines.append(f"  tables: {', '.join(p['tables'])}")
    lines += ["", "What happens (from the code)" if p.get("loops") else "What happens (from the query log)"]
    if p.get("loops"):
        lines.append(f"  Each turn of the loop runs {p.get('member_count', 0)} read(s):")
    for mem in p.get("members") or []:
        dep = {True: "takes the item", False: "does not take the item", None: "not traced"}.get(mem.get("depends_on_loop_var"), "")
        meas = mem.get("measured") or {}
        extra = f" · {meas.get('executions', 0):,} runs, {human_bytes(meas.get('read_bytes'))}" if meas else ""
        hop = f" · {mem['hop']} call(s) below the loop" if mem.get("hop") else ""
        lines.append(f"    {mem.get('file')}:{mem.get('line')} {mem.get('symbol') or ''} [{', '.join(mem.get('tables') or [])}]"
                     + (f" · {dep}" if p.get("loops") else "") + hop + extra + ("" if mem.get("verified", True) else " (guessed)"))
    if p.get("member_count", 0) > len(p.get("members") or []):
        lines.append(f"    and {p['member_count'] - len(p['members'])} more")
    m = p.get("measured")
    if m:
        lines += ["", f"Measured in production (query log, {m.get('window_hours') or '?'} h, read-only; runs of these statements from any caller)"]
        lines.append(f"  {m.get('shapes', 0)} statement shape(s), {m.get('executions', 0):,} runs, {human_bytes(m.get('read_bytes'))} read"
                     f" ({pct(m.get('share_of_read_bytes'))} of all bytes read)")
        if m.get("executions_per_driver_run") is not None:
            lines.append(f"  {m['executions_per_driver_run']:,} runs of the heaviest member per run of the driver query"
                         f" ({m.get('driver_executions', 0):,} driver runs, {m.get('driver_rows_per_run')} rows each)"
                         + (f"; the code says {m['expected_per_driver_run']}" if m.get("expected_per_driver_run") is not None else ""))
        if m.get("no_result_share") is not None:
            lines.append(f"  the heaviest member returned no rows in {pct(m['no_result_share'])} of its runs")
        elif m.get("no_result_share_at_least") is not None:
            lines.append(f"  the heaviest member returned no rows in at least {pct(m['no_result_share_at_least'])} of its runs "
                         "(rows returned / runs: the statistics keep no per-run count)")
    lines += ["", "Suggested, not verified by CodeCop"]
    benched = (((p.get("batch") or {}).get("outcome") or {}).get("reason") or "bench_not_run") != "bench_not_run" and bool((p.get("batch") or {}).get("members"))
    for i, c in enumerate(p.get("changes") or [], 1):
        lines.append(f"  {i}. {CHANGE_TEXT.get(c['change'], c['change'])}")
        proof = BATCH_PROOF_TEXT if benched and c["change"] == "batch_into_one_query" else PROOF_TEXT.get(c["proof"], c["proof"])
        lines.append(f"     changes {TOUCHES_TEXT.get(c['touches'], c['touches'])}; {proof}")
    unknown = [UNKNOWN_TEXT.get(u, u) for u in p.get("unknowns") or []]
    if unknown:
        lines += ["", "Not known"] + [f"  {u}" for u in unknown]
    code = p.get("code") or {}
    conf = CONFIDENCE_TEXT[p["confidence"]]
    lines += ["", "Confidence", f"  {conf}" + (f"; code {code['evidence']}" if code else "")
              + (": " + "; ".join(GUESS_TEXT.get(g, g) for g in code.get("guessed_why") or []) if code.get("guessed_why") else "")]
    notes = [NOTE_TEXT.get(n, n) for n in p.get("confidence_notes") or []]
    if notes:
        lines.append("  " + "; ".join(notes))
    if p.get("batch"):
        lines += [""] + batch_lines(p)
    lines += ["", "Check your change",
              f"  codecop patterns . : {p['fingerprint']} should no longer be listed, or list fewer members.",
              "  A pattern is a candidate with evidence, not a proven win."]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- the loop benchmark (loopbench.py)

BATCH_PROOF_TEXT = "the data side was benchmarked in the sandbox: see Batched statement below"
ITEMS_BASIS_TEXT = {"driver_on_sandbox": "N from the driver query's result on the sandbox data",
                    "production_per_driver_run": "N from production's runs per driver run",
                    "production_driver_rows": "N from the rows production's driver returned per run", "setting": "N from the setting items_typical"}
RULE_TEXT = {"in_list": "IN over the items", "in_list_group_by": "IN over the items, GROUP BY the key",
             "in_list_limit_by": "IN over the items, LIMIT n BY the key", "in_list_row_number": "IN over the items, ROW_NUMBER per key",
             "agent": "written by the agent"}
NO_RULE_NOTE = "a join, a CTE, a subquery, a window, OFFSET or an unclear key is the paid agent step's"


def sizing_text(z: dict) -> str:
    """How a loop's worth was sized: the items counted and where from, or, with no count, the gain per item and at a few
    sizes, said as an assumption (loopworth.py)."""
    per = float(z.get("saved_per_item_ms") or 0)
    if z.get("sized_by_assumption") or not z.get("items"):
        at = ", ".join(f"{float(v):,.2f} ms at {int(k):,}" for k, v in (z.get("saved_ms_at") or {}).items())
        return f"sized by assumption: {per:.3f} ms saved per item ({at} items); the loop's item count is not known"
    return f"{per:.3f} ms saved per item x {int(z['items']):,} items ({z.get('items_basis') or ''}) = {float(z.get('saved_ms') or 0):,.2f} ms per loop"


def _reads(before, after, rows_before=None, rows_after=None) -> str:
    if before is None or after is None:
        return "-"
    text = f"{human_bytes(before)} → {human_bytes(after)}"
    if before:
        text += f" ({(after / before - 1) * 100:+.0f}%)"
    return text


def batch_lines(p: dict) -> list[str]:
    """The hand-off's section for the loop benchmark: the state, and per member the statements and reads before and
    after, the per-item sameness, the batched statement and how to split its result per item."""
    from .loopbench import NEXT_STEP, STATE_WORDS, WORDS
    b = p.get("batch") or {}
    o = b.get("outcome") or {}
    lines = ["Batched statement (codecop bench, sandbox)"]
    if o:
        from .fixgroups import STATE_LABEL, display_state
        state = STATE_LABEL["possible"] if display_state(o) == "possible" else STATE_WORDS.get(o.get('state'), '?')
        lines.append(f"  State: {state}. {WORDS.get(o.get('reason'), o.get('reason') or '')}."
                     + (f" {o['evidence']['members_fixed']} of {o['evidence']['members']} member(s) fixed."
                        if (o.get("evidence") or {}).get("members", 0) > 1 else ""))
    lines.append("  Round trips fall from N to 1 by construction; the reads are measured; fixed only when every item's rows are "
                 "reproduced and the reads are no worse.")
    for m in b.get("members") or []:
        lines.append(f"  {m.get('file')}:{m.get('line')} {m.get('symbol') or ''}".rstrip()
                     + (f" · item: {m['key']} ({m.get('key_basis')})" if m.get("key") else ""))
        if m.get("reason") and m.get("state") != "fixed":
            lines.append(f"    {WORDS.get(m['reason'], m['reason'])}. Next step: {str(_code(m.get('next_step')) or NEXT_STEP.get(m['reason'], '')).replace('_', ' ')}.")
        t, h = m.get("typical") or {}, m.get("heavy") or {}
        if t:
            lines.append(f"    statements  {t.get('statements_before')} → {t.get('statements_after')} (typical run, {t.get('items')} items: "
                         f"{ITEMS_BASIS_TEXT.get(m.get('items_basis'), m.get('items_basis') or '')})"
                         + (f" · {h.get('statements_before')} → {h.get('statements_after')} (heavy run)" if h else ""))
            lines.append(f"    reads       {_reads(t.get('read_bytes_before'), t.get('read_bytes_after'))} (typical)"
                         + (f" · {_reads(h.get('read_bytes_before'), h.get('read_bytes_after'))} (heavy)" if h else "")
                         + (" · reads more: a trade-off" if t.get("reads_worse") or h.get("reads_worse") else ""))
            mark = {True: "same rows", False: "OTHER ROWS", None: "not shown"}
            lines.append(f"    per item    {mark[t.get('same_rows')]}: {t.get('items_reproduced', 0)} of {t.get('items_compared', 0)} items "
                         f"({t.get('absent', 0)} hold no row, {t.get('repeated', 0)} listed twice)"
                         + (f" · {mark[h.get('same_rows')]}: {h.get('items_reproduced', 0)} of {h.get('items_compared', 0)} (heavy)" if h else ""))
        if m.get("sizing"):
            lines.append(f"    worth       {sizing_text(m['sizing'])}")
        if m.get("production_per_driver_run") is not None:
            lines.append(f"    production  {m['production_per_driver_run']:,} runs per driver run (query log), beside the sandbox's N")
        if m.get("sql") and m.get("state") in ("fixed", "blocked"):
            per = m.get("per_item") or {}
            lines.append("    Run once per chunk of items (" + RULE_TEXT.get(m.get("rule"), m.get("rule") or "") + "):")
            lines.append(f"      {m['sql']}")
            lines.append("    Split the result per item:")
            lines.append(f"      each item's rows are the rows whose codecop_k equals the item; drop {per.get('split') or 'codecop_k'}")
            if per.get("order_by"):
                lines.append(f"      within an item, ordered by {per['order_by']}")
            if per.get("limit"):
                lines.append(f"      at most {per['limit']} row(s) per item (the batched statement cuts per item)")
            lines.append("      an item no row holds: " + ("the aggregates over no rows (count 0)" if per.get("absent") == "aggregate_over_no_rows" else "no rows"))
            lines.append("      an item listed twice: the same rows again")
        elif m.get("no_rule"):
            lines.append(f"    no rule: {m['no_rule']} ({NO_RULE_NOTE})")
    if not b.get("members") and not o:
        lines.append("  Not benchmarked yet.")
    elif not b.get("members") and o.get("next_step"):
        lines.append(f"  Next step: {o['next_step'].replace('_', ' ')}.")
    return lines


def handoff_json(data: dict, p: dict, repo: dict | None = None) -> dict:
    return {"pattern": p, "repo": {k: (repo or {}).get(k, "") for k in ("name", "commit", "branch")},
            "window_hours": data.get("window_hours"),
            "text": {"changes": {c["change"]: CHANGE_TEXT.get(c["change"], c["change"]) for c in p.get("changes") or []},
                     "unknowns": {u: UNKNOWN_TEXT.get(u, u) for u in p.get("unknowns") or []}}}


# --------------------------------------------------------------------------- report section

def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _tag(text, cls="") -> str:
    return f"<span class='tag {_e(cls)}'>{_e(text)}</span>"


CONF_CLASS = {"code_and_production": "verified", "production_only": "unverified", "code_only": ""}
PROOF_CLASS = {"data_side_verifiable": "", "evidence_only": "unverified dashed", "trade_off": "unverified dashed"}
CSS = """
.pat-loop{border:1px solid var(--accent);border-radius:8px;padding:8px 10px;margin:8px 0;background:var(--panel)}
.pat-loop .pat-loop{margin:8px 0 4px 14px}
.pat-head{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;font-size:13.5px}.pat-head b{font-weight:600}
.pat-rows{display:grid;grid-template-columns:minmax(0,2.2fr) minmax(0,1.2fr) auto auto auto;gap:3px 12px;font-size:13px;margin-top:6px;align-items:center}
.pat-rows .h{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.pat-rows>span{overflow-wrap:anywhere;min-width:0}.pat-rows .n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.tag.dashed{border-style:dashed}
.pat-driver{font-size:13px;color:var(--muted);margin:4px 0}
@media (max-width:700px){.pat-rows{grid-template-columns:minmax(0,1fr) auto auto}.pat-rows .opt{display:none}}
"""


def _bar(share) -> str:
    w = min(100.0, (share or 0) * 100)
    return f"<span class=mini><span class=track style='display:block'><span class='fill read' style='display:block;width:{w:.1f}%'></span></span></span>"


def _members_html(p: dict) -> str:
    rows = ["<span class=h>Query fired each turn</span><span class='h opt'>Tables</span><span class=h>Takes the outer item</span>"
            "<span class='h n'>Runs</span><span class='h n'>Bytes read</span>"]
    for m in p.get("members") or []:
        meas = m.get("measured") or {}
        dep = {True: _tag("takes the item"), False: _tag("same input every turn", "unverified"), None: _tag("not traced")}.get(
            m.get("depends_on_loop_var"), "") if p.get("loops") else ""
        hop = f" <span class=muted>· {m['hop']} call(s) down</span>" if m.get("hop") else ""
        rows.append(f"<span class=mono>{_e(m.get('symbol') or '')} <span class=muted>{_e(m.get('file'))}:{_e(m.get('line'))}</span>{hop}"
                    f"{'' if m.get('verified', True) else ' ' + _tag('guessed', 'unverified')}</span>"
                    f"<span class='mono opt'>{_e(', '.join(m.get('tables') or []))}</span><span>{dep}</span>"
                    f"<span class=n>{meas.get('executions', 0):,}</span><span class=n>{_e(human_bytes(meas.get('read_bytes'))) if meas else '-'}</span>"
                    if meas else
                    f"<span class=mono>{_e(m.get('symbol') or '')} <span class=muted>{_e(m.get('file'))}:{_e(m.get('line'))}</span>{hop}"
                    f"{'' if m.get('verified', True) else ' ' + _tag('guessed', 'unverified')}</span>"
                    f"<span class='mono opt'>{_e(', '.join(m.get('tables') or []))}</span><span>{dep}</span><span class=n>-</span><span class=n>-</span>")
    more = p.get("member_count", 0) - len(p.get("members") or [])
    if more > 0:
        rows.append(f"<span class=muted>+{more} more</span><span></span><span></span><span></span><span></span>")
    return f"<div class=pat-rows>{''.join(rows)}</div>"


def _loops_html(p: dict) -> str:
    """The loops drawn as nested boxes, outermost first; the queries fired each turn inside the innermost one."""
    loops = p.get("loops") or []
    inner = _members_html(p)
    for i, lp in reversed(list(enumerate(loops))):
        head = (f"<div class=pat-head><b>{_e(loop_words(lp))}</b><span class=mono>{_e(lp.get('file'))}:{_e(lp.get('line'))}</span>"
                f"<span class=muted>{_e(lp.get('function') or '')}</span>{_tag(lp.get('kind'))}"
                f"{'' if lp.get('verified', True) else _tag('guessed call', 'unverified')}</div>")
        drv = ""
        if i == 0 and p.get("driver"):
            d = p["driver"]
            dm = (p.get("measured") or {})
            meas = f" · {dm['driver_executions']:,} runs, {dm.get('driver_rows_per_run')} rows each" if dm.get("driver_executions") else ""
            drv = (f"<div class=pat-driver>items from the query at <span class=mono>{_e(d.get('file'))}:{_e(d.get('line'))}</span> "
                   f"{_e(d.get('symbol') or '')}{meas}{'' if d.get('verified') else ' ' + _tag('guessed', 'unverified')}</div>")
        inner = f"<div class=pat-loop>{head}{drv}{inner}</div>"
    return inner


def _accounting_html(data: dict) -> str:
    out = []
    for a in data.get("accounting") or []:
        total = a.get("read_bytes_total") or 0
        segs = "".join(f"<i class='pk-{_e(r['kind'])}' title='{_e(KIND_LABEL.get(r['kind'], 'No call-pattern signal'))}: "
                       f"{_e(human_bytes(r['read_bytes']))}' style='width:{(r['read_bytes'] / total * 100) if total else 0:.2f}%'></i>"
                       for r in a.get("by_kind") or [])
        rows = "".join(f"<tr><td>{_e(KIND_LABEL.get(r['kind'], 'No call-pattern signal'))}</td><td class=num>{r['shapes']:,}</td>"
                       f"<td class=num>{r['executions']:,}</td><td class=num>{_e(human_bytes(r['read_bytes']))}</td>"
                       f"<td class=num>{_e(pct(r.get('share_of_read_bytes')))}</td></tr>" for r in a.get("by_kind") or [])
        out.append(f"<h4>Each measured byte counted once · {_e(a.get('engine'))}, {_e(a.get('window_hours'))} h of query log</h4>"
                   f"<div class=stack>{segs}</div><div class=wrap><table><tr><th>First pattern it fits</th><th class=num>Shapes</th>"
                   f"<th class=num>Runs</th><th class=num>Bytes read</th><th class=num>Share</th></tr>{rows}</table></div>")
    return "".join(out)


PK_COLORS = {"per_item_write": "#8e3b9c", "n_plus_one": "#b3261e", "fan_out": "#d0532f", "per_item": "#e08a3c", "same_input": "#c9a227", "poll": "#2f5fd0",
             "fires_together": "#6a4fc7", "hot_small": "#3d8bd0", "heavy_aggregate": "#1a7f4b", "large_result": "#4f9a6d",
             "offset_paging": "#7a8a99", "no_signal": "#c9ccd1"}


BATCH_CSS = """
.bat-rows{display:grid;grid-template-columns:minmax(0,2fr) auto minmax(0,1.6fr) minmax(0,1.6fr) auto auto;gap:4px 12px;font-size:13px;margin-top:6px;align-items:center}
.bat-rows .h{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.bat-rows>span{min-width:0;overflow-wrap:anywhere}.bat-rows .n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.bat-pair{display:grid;grid-template-columns:auto 1fr;gap:1px 6px;align-items:center;font-variant-numeric:tabular-nums;font-size:12px}
.bat-pair i{display:block;height:6px;border-radius:3px;background:var(--muted);opacity:.55}.bat-pair i.after{background:var(--accent);opacity:1}
.bat-ok{color:#1a7f4b;font-weight:600}.bat-no{color:#b3261e;font-weight:600}
@media (max-width:700px){.bat-rows{grid-template-columns:minmax(0,1fr) auto auto}.bat-rows .opt{display:none}}
"""
BATCH_STATE_CLASS = {"fixed": "verified", "blocked": "unverified", "not_judged": "", "nothing_to_gain": ""}


def _batch_cell(p: dict) -> str:
    """The patterns table's cell: N → 1, the reads' change and the per-item mark, or the state in words. A record it can
    not read is said in the cell ("could not be judged: ..."), never a report that is not written."""
    try:
        return _batch_cell_of(p)
    except (TypeError, ValueError, KeyError, ZeroDivisionError) as e:
        return _tag(f"could not be judged: {type(e).__name__}: {e}"[:160], "dashed")


def _batch_cell_of(p: dict) -> str:
    b = p.get("batch")
    if not b:
        return ""
    from .fixgroups import STATE_LABEL as STATE_WORDS, display_state   # the words a person reads; loopbench.STATE_WORDS: the hand-off's
    o = b.get("outcome") or {}
    m = next((x for x in b.get("members") or [] if x.get("typical")), None)
    if m:
        t = m["typical"]
        mark = {True: "<span class=bat-ok>✓</span>", False: "<span class=bat-no>✗</span>"}.get(t.get("same_rows"), "?")
        reads = ""
        if t.get("read_bytes_before") and t.get("read_bytes_after") is not None:
            # a batched side that did not run records its reads as None: no change is said then
            reads = f" · reads {(t['read_bytes_after'] / t['read_bytes_before'] - 1) * 100:+.0f}%"
        return (f"<span class=mono>{t.get('statements_before')}→{t.get('statements_after')}</span> {mark}{_e(reads)} "
                f"{_tag(STATE_WORDS.get(display_state(o), ''), BATCH_STATE_CLASS.get(o.get('state'), ''))}")
    if not b.get("qualifies"):
        return _tag("not by rule", "dashed")
    return _tag(STATE_WORDS.get(o.get("state"), "not run"), "dashed")


def _pair(before, after) -> str:
    if before is None or after is None:
        return "<span class=muted>-</span>"
    top = max(before, after, 1)
    return (f"<span class=bat-pair><span>{_e(human_bytes(before))}</span><i style='width:{before / top * 100:.1f}%'></i>"
            f"<span>{_e(human_bytes(after))}</span><i class=after style='width:{after / top * 100:.1f}%'></i></span>")


def _batch_html(p: dict) -> str:
    """A pattern card's loop-benchmark block: per member, N statements → the batched one, the reads before and after on
    the typical and the heavy run (two bars each), the per-item sameness and the state."""
    b = p.get("batch")
    if not b:
        return ""
    from .loopbench import WORDS
    from .fixgroups import STATE_LABEL as STATE_WORDS
    o = b.get("outcome") or {}
    head = (f"<h4>Batched statement · {_tag(STATE_WORDS.get(o.get('state'), 'not run'), BATCH_STATE_CLASS.get(o.get('state'), ''))}</h4>"
            f"<p class=muted>{_e(WORDS.get(o.get('reason'), ''))}. Round trips fall to one by construction; reads measured; "
            "a win only with every item's rows reproduced and reads no worse.</p>")
    rows = ["<span class=h>Member · item</span><span class='h n'>Statements</span><span class=h>Reads, typical</span>"
            "<span class='h opt'>Reads, heavy</span><span class=h>Per item</span><span class='h opt'>State</span>"]
    for m in b.get("members") or []:
        t, h = m.get("typical") or {}, m.get("heavy") or {}
        mark = {True: "<span class=bat-ok>✓ same rows</span>", False: "<span class=bat-no>✗ other rows</span>"}.get(t.get("same_rows"), "<span class=muted>not shown</span>")
        if t:
            mark += f" <span class=muted>{t.get('items_reproduced', 0)}/{t.get('items_compared', 0)} · {t.get('absent', 0)} empty · {t.get('repeated', 0)} twice</span>"
        stmts = (f"{t.get('statements_before')}→{t.get('statements_after')}" + (f"<br><span class=muted>{h.get('statements_before')}→{h.get('statements_after')}</span>" if h else "")) if t else "-"
        prod = f" <span class=muted>· prod {m['production_per_driver_run']:,}/driver run</span>" if m.get("production_per_driver_run") is not None else ""
        if m.get("sizing"):
            prod += f"<br><span class=muted>{_e(sizing_text(m['sizing']))}</span>"
        rows.append(f"<span class=mono>{_e(m.get('symbol') or '')} <span class=muted>{_e(m.get('file'))}:{_e(m.get('line'))}</span>"
                    f"{' · ' + _e(m['key']) if m.get('key') else ''}{prod}</span><span class=n>{stmts}</span>"
                    f"<span>{_pair(t.get('read_bytes_before'), t.get('read_bytes_after')) if t else '<span class=muted>-</span>'}</span>"
                    f"<span class=opt>{_pair(h.get('read_bytes_before'), h.get('read_bytes_after')) if h else '<span class=muted>-</span>'}</span>"
                    f"<span>{mark}</span><span class=opt>{_tag(STATE_WORDS.get(m.get('state'), ''), BATCH_STATE_CLASS.get(m.get('state'), ''))}</span>")
    body = f"<div class=bat-rows>{''.join(rows)}</div>" if b.get("members") else ""
    return head + body


def html_section(data: dict | None, detail: int = 30) -> str:
    """The "How queries are called" section of report.html: a dense table of patterns, the loop drawn for the first
    `detail` of them, what was set aside, and (with a workload) each byte counted once."""
    if not data:
        return ""
    s = data.get("summary") or {}
    pats = data.get("patterns") or []
    css = CSS + BATCH_CSS + "".join(f".pk-{k}{{background:{c}}}" for k, c in PK_COLORS.items())
    rows = []
    for p in pats:
        m = p.get("measured") or {}
        code = p.get("code") or {}
        proofs = "".join(_tag(PROOF_TAG[c["proof"]], PROOF_CLASS[c["proof"]]) for c in (p.get("changes") or [])[:2])
        rows.append(
            f"<tr><td><a href='#{_e(p['id'])}'>{_e(p['id'])}</a></td><td>{_e(p['label'])}<div class=muted><code>{_e(where(p))}</code></div>{_engine_tag(p)}</td>"
            f"<td class=num>{p.get('member_count', 0)}</td>"
            f"<td>{_tag(CONFIDENCE_TEXT[p['confidence']], CONF_CLASS[p['confidence']])}"
            f"{_tag('code ' + code['evidence'], 'verified' if code.get('evidence') == 'verified' else 'unverified') if code else ''}</td>"
            f"<td class=num>{(_bar(m.get('share_of_read_bytes')) + _e(pct(m.get('share_of_read_bytes')))) if m else '<span class=muted>not measured</span>'}</td>"
            f"<td class=num>{_e(human_bytes(m.get('read_bytes'))) if m else '-'}</td><td class=num>{m.get('executions', 0):,}</td>"
            f"<td>{proofs}</td><td>{_batch_cell(p)}</td></tr>" if m else
            f"<tr><td><a href='#{_e(p['id'])}'>{_e(p['id'])}</a></td><td>{_e(p['label'])}<div class=muted><code>{_e(where(p))}</code></div>{_engine_tag(p)}</td>"
            f"<td class=num>{p.get('member_count', 0)}</td>"
            f"<td>{_tag(CONFIDENCE_TEXT[p['confidence']], CONF_CLASS[p['confidence']])}"
            f"{_tag('code ' + code['evidence'], 'verified' if code.get('evidence') == 'verified' else 'unverified') if code else ''}</td>"
            f"<td class=num><span class=muted>not measured</span></td><td class=num>-</td><td class=num>-</td><td>{proofs}</td><td>{_batch_cell(p)}</td></tr>")
    cards = []
    for p in pats[:detail]:
        m = p.get("measured") or {}
        code = p.get("code") or {}
        chips = [_tag(CONFIDENCE_TEXT[p["confidence"]], CONF_CLASS[p["confidence"]])] + ([_engine_tag(p)] if not_benchmarkable(p) else [])
        if code:
            chips.append(_tag(f"code {code['evidence']}", "verified" if code.get("evidence") == "verified" else "unverified"))
            chips += [_tag(GUESS_TEXT.get(g, g), "unverified") for g in code.get("guessed_why") or []]
        chips += [_tag(NOTE_TEXT.get(n, n)) for n in p.get("confidence_notes") or []]
        meas = ""
        if m:
            meas = (f"<div class=cards><div class=card><b>{_e(pct(m.get('share_of_read_bytes')))}</b>of all bytes read</div>"
                    f"<div class=card><b>{_e(human_bytes(m.get('read_bytes')))}</b>read in {_e(m.get('window_hours'))} h</div>"
                    f"<div class=card><b>{m.get('executions', 0):,}</b>runs, {m.get('shapes', 0)} shape(s)</div>"
                    + (f"<div class=card><b>{m['executions_per_driver_run']:,}</b>runs per driver run"
                       f"{' · the code says ' + _e(m['expected_per_driver_run']) if m.get('expected_per_driver_run') is not None else ''}</div>"
                       if m.get("executions_per_driver_run") is not None else "")
                    + (f"<div class=card><b>{_e(pct(m['no_result_share']))}</b>runs returned nothing</div>" if m.get("no_result_share") is not None else
                       f"<div class=card><b>at least {_e(pct(m['no_result_share_at_least']))}</b>runs returned nothing</div>" if m.get("no_result_share_at_least") is not None else "")
                    + "</div><p class=muted>Runs of these statements from any caller, measured; structure from the code. Never multiplied together.</p>")
        body = _loops_html(p) if p.get("loops") else _members_html(p) + (
            f"<div class=chips>{''.join(_tag(t) for t in p.get('tables') or [])}</div>" if p.get("tables") else "")
        changes = "".join(f"<tr><td>{_e(TOUCHES_TEXT.get(c['touches'], c['touches']))}</td><td>{_e(CHANGE_TEXT.get(c['change'], c['change']))}</td>"
                          f"<td>{_tag(PROOF_TAG[c['proof']], PROOF_CLASS[c['proof']])}</td></tr>" for c in p.get("changes") or [])
        unknown = "".join(_tag("not known: " + UNKNOWN_TEXT.get(u, u), "dashed") for u in p.get("unknowns") or [])
        cards.append(f"<section class=finding id='{_e(p['id'])}'><header><h3>{_e(p['id'])} · {_e(p['label'])}</h3>"
                     f"<span class=muted mono>{_e(p['fingerprint'])}</span></header><div class=chips>{''.join(chips)}</div>{meas}{body}"
                     f"<h4>What could change</h4><div class=wrap><table><tr><th>Changes</th><th>Suggestion</th><th>What CodeCop can prove</th></tr>{changes}</table></div>"
                     f"{_batch_html(p)}<div class=chips>{unknown}</div><p class=muted>Hand-off text: <code>codecop handoff {_e(p['id'])}</code></p></section>")
    aside = s.get("set_aside") or {}
    aside_html = "".join(_tag(f"{SET_ASIDE_TEXT.get(k, k)}: {plural(v['loops'], 'loop')}") for k, v in aside.items())
    more = f"<p class=muted>The loop is drawn for the first {detail} patterns (setting `report_detail`).</p>" if len(pats) > detail else ""
    return (f"<style>{css}</style><h2>How queries are called</h2>"
            f"<div class=cards><div class=card><b>{s.get('patterns', 0)}</b>patterns</div><div class=card><b>{s.get('code_verified', 0)}</b>code verified</div>"
            f"<div class=card><b>{(s.get('by_confidence') or {}).get('code_and_production', 0)}</b>seen in code and production</div>"
            f"<div class=card><b>{s.get('loops', 0)}</b>loops above {s.get('select_sites_in_loops', 0)} reads</div></div>"
            f"<div class=chips>{_tag('set aside')}{aside_html}</div>{_accounting_html(data)}"
            f"<div class=wrap><table><tr><th>Id</th><th>Pattern</th><th class=num>Queries</th><th>Confidence</th><th class=num>Share of bytes read</th>"
            f"<th class=num>Bytes</th><th class=num>Runs</th><th>Proof</th><th>Batched (sandbox)</th></tr>{''.join(rows)}</table></div>"
            f"<p class=muted>A pattern is a candidate with evidence. A pattern's bytes are the sum of its queries from any caller, each shape once; "
            f"they overlap with the per-query findings and are not added to them.</p>{more}{''.join(cards)}")
