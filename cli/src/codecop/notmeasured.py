"""Likely issues, not yet measured: one headline line for what looks like a problem and no sandbox measured.

A static rule matched, the agent named a cause, or a hunt lead was reviewed, and nothing was measured (showgate.measured):
so it is not a finding, not a win and not a measured gain. Today these sit inside Flagged, the outcome reasons and the
likely tier; this module counts them once, says why each was not measured (`bucket`), and keeps the items for detail on
demand. findings.json `not_measured` = {count, by_bucket: {bucket: n}, by_source: {rule, agent, hunt}, items: [...]}.

An item is:
  a finding (any kind) whose outcome is not_judged or blocked, nothing measured, not "measured, not reviewed yet"; a
    ranked query counts only when the agent named a cause (a ranked statement nobody called a problem is coverage, not
    a likely issue); a proposed rule to confirm (`*_rule_proposed`) is a question, not an issue
  a likely-tier lead (likely.json) both reviews call real and worth doing, or one the reviews did not settle

Never counted with the fixes, the verified wins or the measured gains (winrules / fixgroups do not read it).
"""

from __future__ import annotations

from pathlib import Path

# why nothing was measured, as a few buckets a person can act on; a reason no bucket names is said as its own words
BUCKETS = ("budget", "not_built", "not_run", "no_proof", "production_fact", "blocked", "not_reviewed", "not_run_yet", "other")
WORDS = {"budget": "budget, time or a run limit ran out", "not_built": "not built in the sandbox", "not_run": "the sandbox could not run it",
         "no_proof": "no proof here (a rule's flag, read by hand)", "production_fact": "needs a production fact",
         "blocked": "blocked, nothing measured", "not_reviewed": "reviews unsure", "not_run_yet": "reviewed, proof not run", "other": "other"}
SHORT = {"budget": "budget or limit", "not_built": "not built", "not_run": "could not run", "no_proof": "rule flag only",
         "production_fact": "needs a production fact", "blocked": "blocked", "not_reviewed": "reviews unsure",
         "not_run_yet": "proof not run", "other": "other"}
_BY_REASON = {
    "budget": {"not_asked", "budget_reached", "time_budget", "variants_not_asked", "agent_no_answer", "agent_failed",
               "fix_not_asked", "bench_not_run", "not_run"},
    "not_built": {"sandbox_table_not_loaded", "definition_incomplete", "table_definition_inferred", "substring_no_column",
                  "no_candidate", "statement_known_at_run_time", "sandbox_out_of_resources", "load_produced_no_rows", "no_schema"},
    "not_run": {"sandbox_could_not_run", "exec_could_not_run", "not_replayable", "sandbox_lost", "internal_error",
                "pattern_not_read", "baseline_timed_out"},
    "no_proof": {"keyset_no_rule", "keyset_no_unique_key", "no_stand_in", "use_not_equal", "bulk_no_share", "substring_no_needle",
                 "substring_needle_not_selective", "good_practice", "claimed", "engine_not_supported", "engine_not_benchmarkable"},
    "production_fact": {"needs_production_fact"},
}
# a reason not listed above, by its next step's action code (blockers / shapes / kinds vocabularies)
_BY_STEP = (("say_how", "production_fact"), ("by_hand", "no_proof"), ("fix_table_build", "not_built"),
            ("ask_agent_for_statement", "not_built"), ("ask_agent", "budget"))
SOURCES = ("rule", "agent", "hunt")


def bucket_of(reason: str, step: str = "") -> str:
    r = str(reason or "")
    tail = r.split(".")[-1]
    if tail.endswith("_flag_only"):
        return "no_proof"
    for b, codes in _BY_REASON.items():
        if r in codes or tail in codes:
            return b
    st = str(step or "")
    return next((b for key, b in _BY_STEP if key in st), "other")


def _item(source: str, ident, kind: str, title: str, file: str, line, reason: str, bucket: str, step: str, score: float) -> dict:
    return {"source": source, "id": str(ident or ""), "kind": kind, "title": str(title or "")[:160], "file": str(file or ""),
            "line": int(line or 0) if str(line or "0").isdigit() else 0, "reason": str(reason or ""), "bucket": bucket,
            "next_step": str(step or "")[:200], "score": round(float(score or 0), 3)}


def of_finding(f: dict, scores: dict) -> dict | None:
    from .showgate import measured
    if not isinstance(f, dict):
        return None
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    state, reason = o.get("state"), str(o.get("reason") or "")
    if state not in ("not_judged", "blocked") or reason == "measured_not_reviewed" or reason.endswith("_rule_proposed") or measured(f):
        return None
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    was = ev.get("was") if isinstance(ev.get("was"), dict) else {}
    kind = f.get("kind") or "query"
    fid = f.get("finding") or f.get("id")
    if kind == "query" and not (f.get("causes") or state == "blocked" or was.get("state") == "blocked" or fid in scores):
        return None     # a ranked statement nobody called a problem: coverage counts it, it is not a likely issue
    b = "blocked" if (state == "blocked" or was.get("state") == "blocked") else bucket_of(reason, str(o.get("next_step") or ""))
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    harm = f.get("harm") or ""
    score = scores.get(fid, 0.0) + (1.0 if harm in ("correctness", "both") else 0.0)
    return _item("agent" if kind == "query" else "rule", fid, kind, f.get("title"), site.get("file"), site.get("line"), reason, b,
                 str(o.get("next_step") or "").replace("_", " "), score)


def of_likely(doc: dict | None) -> list[dict]:
    out = []
    for it in (doc or {}).get("items", []) + (doc or {}).get("look", []) + (doc or {}).get("held", []):
        if not isinstance(it, dict) or (it.get("verdict") or "likely") not in ("likely", "worth_a_look", "not_reviewed"):
            continue
        p = it.get("prove") if isinstance(it.get("prove"), dict) else {}
        b = ("budget" if str(it.get("why") or "").startswith("not asked") else "not_reviewed") if it.get("verdict") == "not_reviewed" else "not_run_yet" if p.get("command") else "no_proof"
        out.append(_item("hunt", it.get("lead"), it.get("what") or "lead", it.get("title"), it.get("file"), it.get("line"),
                         it.get("verdict") or "likely", b, p.get("command") or p.get("why") or "", 2.0 if b == "not_run_yet" else 1.5))
    return out


def build(data: dict, out_dir: Path | None = None, skip_dirs: list[str] | None = None) -> dict:
    """findings.json `not_measured`: every likely issue no sandbox measured, strongest first (reviewed leads, correctness,
    the Flagged impact score), each with why it was not measured."""
    from . import likely
    scores = {}
    for i in ((data.get("flagged") or {}).get("items") or []):
        if isinstance(i, dict) and i.get("finding"):
            scores[i["finding"]] = float((i.get("impact") or {}).get("score") or 0)
    items = [x for x in (of_finding(f, scores) for f in data.get("findings") or []) if x]
    doc = data.get("likely") if isinstance(data.get("likely"), dict) else None
    if doc is None and out_dir is not None:
        doc = likely.load(out_dir)
    elif doc is not None and out_dir is not None and "held" not in doc:
        doc = {**doc, "held": (likely.load(out_dir) or {}).get("held") or []}
    items += of_likely(doc)
    from .flagged import SKIP_DIRS     # sample and demo code is not the application: as Flagged, `[report] flagged_skip_dirs`
    skip = {d.lower() for d in (SKIP_DIRS if skip_dirs is None else skip_dirs)}
    kept = [i for i in items if not skip & {p.lower() for p in i["file"].split("/")[:-1]}]
    left_out, items = len(items) - len(kept), kept
    items.sort(key=lambda i: (-i["score"], SOURCES.index(i["source"]) if i["source"] in SOURCES else 9, i["id"]))
    by_bucket = {b: n for b in BUCKETS if (n := sum(1 for i in items if i["bucket"] == b))}
    by_source = {s: n for s in SOURCES if (n := sum(1 for i in items if i["source"] == s))}
    other = sorted({i["reason"] for i in items if i["bucket"] == "other"})
    return {"schema_version": 1, "count": len(items), "by_bucket": by_bucket, "by_source": by_source,
            **({"other_reasons": other} if other else {}), **({"sample_dirs_left_out": left_out} if left_out else {}), "items": items}


def line(doc: dict | None) -> str:
    """'12 likely issues, not yet measured: 8 rule flag only · 3 not built · 1 budget (rule 10 · hunt 2)'; '' when none."""
    d = doc or {}
    n = int(d.get("count") or 0)
    if not n:
        return ""
    bb = d.get("by_bucket") or {}
    parts = " · ".join(f"{bb[b]} {SHORT[b]}" for b in sorted(bb, key=lambda b: -bb[b]))
    src = " · ".join(f"{k} {v}" for k, v in (d.get("by_source") or {}).items())
    return f"{n} likely issue{'s' if n != 1 else ''}, not yet measured: {parts}" + (f" (from {src})" if src else "")


def lines(doc: dict | None, limit: int = 0) -> list[str]:
    """The headline and the items (all, or the first `limit`), for the terminal and MCP."""
    head = line(doc)
    if not head:
        return []
    out = [head + "; not findings, never counted as wins or measured gains."]
    items = (doc or {}).get("items") or []
    for i in (items[:limit] if limit else items):
        out.append(f"  {i['id']:<12} {SHORT.get(i['bucket'], i['bucket']):<22} {i['file'].split('/')[-1]}:{i['line']}  "
                   f"{i['title'][:100]}" + (f"  next: {i['next_step'][:100]}" if i.get("next_step") else ""))
    if limit and len(items) > limit:
        out.append(f"  … {len(items) - limit} more: `codecop likely --unmeasured` or the report's line")
    return out


def html(data: dict) -> str:
    """One line on the page; the items when opened."""
    from .report import e, tag
    doc = data.get("not_measured") or {}
    head = line(doc)
    if not head:
        return ""
    rows = "".join(
        f"<tr><td>{tag(SHORT.get(i['bucket'], i['bucket']), 'not_judged')}</td><td><b>{e(i['id'])}</b> {e(i['title'][:110])}"
        f"<div class=muted><code>{e(i['file'].split('/')[-1])}:{i['line']}</code> · {e(i['kind'])} · {e(i['source'])}</div></td>"
        f"<td class=muted>{e(i['next_step'])}</td></tr>" for i in doc.get("items") or [])
    return (f"<details id=not-measured><summary>{e(head)}</summary><p class=muted>What a rule, the agent or a reviewed hunt lead "
            f"calls a problem and no sandbox measured: not findings, never counted as wins or measured gains. Strongest first.</p>"
            f"<div class=wrap><table><tr><th>Why not measured</th><th>Issue</th><th>Next step</th></tr>{rows}</table></div></details>")
