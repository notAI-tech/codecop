"""Check the assumptions behind a scan, without changing its scope or its score."""
from __future__ import annotations

from collections import Counter
from pathlib import Path


def empty_candidates(rank: dict, bench: dict) -> list[dict]:
    """Unmatched ranked reads on the final scale. Never match on the display label alone."""
    from .reconstruction import signature

    if not bench or bench.get("partial") or bench.get("engine") != rank.get("engine"):
        return []
    scale = (bench.get("scales") or [{}])[-1]
    if scale.get("partial"):
        return []
    records = {(r.get("finding"), r["candidate_id"]): r for r in scale.get("findings") or [] if r.get("candidate_id")}
    empty = []
    for c in rank.get("candidates") or []:
        r = records.get((c.get("finding"), c.get("id")))
        if not r or r.get("no_match_run") or r.get("variants_on") == "typical and heavy run":
            continue
        if c.get("reconstruction") and r.get("reconstruction") != signature(c):
            continue
        base = r.get("baseline") or {}
        unmatched = base.get("result_rows") == 0 or (r.get("parameters_match_no_rows") or {}).get("matched_inputs") == 0
        if base.get("ok") and unmatched and not (r.get("matched_run") or {}).get("result_rows"):
            empty.append(c)
    return empty


def profile_feedback(out_dir: Path, rank: dict) -> list[str]:
    """Give the next scheduled profiling pass the failed scenarios. No extra model call."""
    from .coverage import _load
    return [c["finding"] for c in empty_candidates(rank, _load(out_dir / "bench.json") or {})]


def checks(inv: dict, rows: list[dict], runs: list, *, scanned: bool = False) -> list[dict]:
    """Repeated or widespread gaps are leads to investigate, never proof of a misclassification."""
    issues = []

    def flag(code, group, message):
        issues.append({"code": code, "count": len(group), "message": message,
                       "examples": [{"file": r.get("file"), "line": r.get("line")} for r in group[:3]]})

    sites = {s["id"]: s for s in inv.get("call_sites", []) if s.get("id")}
    active = [r for r in rows if r.get("basis") != "runs_once"]
    imports = {path for sources in (inv.get("engine_evidence") or {}).values()
               for path in (sources.get("import") or {}).get("examples", [])}
    if not active and imports:
        flag("missing_calls", [{"file": path} for path in sorted(imports)],
             "Database drivers are imported but no recurring queries were found. Check ORM calls and custom wrappers.")
    misplaced = [r for r in active if r.get("reason") in ("other_engine", "engine_unknown")]
    if (runs or scanned) and len(misplaced) >= 3 and len(misplaced) * 2 >= len(active):
        flag("engine_scope", misplaced, f"{len(misplaced)} sites lack a matching scan engine. Check the connection setup and selected engines.")
    scripts = [r for r in active if sites.get(r.get("id"), {}).get("role") == "script"]
    if len(scripts) >= 3 and len(scripts) * 2 >= len(active) and any(not r.get("measured") for r in scripts):
        flag("script_scope", scripts, f"{len(scripts)} sites are classified as scripts. Check whether the CLI is a shipped product.")
    probes = [r for r in active if r.get("reason") == "missed_by_discovery"]
    for lib, count in Counter(r.get("library") for r in probes).most_common(2):
        if lib and count >= 3:
            flag("probe_receivers", [r for r in probes if r.get("library") == lib],
                 f"{count} possible {lib} calls remain unresolved. Verify their receivers and shared wrappers.")
    if (runs or scanned) and len(active) >= 3 and not issues and all(r.get("state") == "not_judged" for r in active):
        dynamic = [r for r in active if r.get("reason") in ("run_time_parts", "no_statement_text", "missed_by_discovery")]
        if len(dynamic) * 2 >= len(active):
            flag("unresolved_calls", dynamic,
                 f"No verdicts and {len(dynamic)} unresolved sites. Trace the query builders and schema before drawing conclusions.")
    for run in runs:
        scale = (run.bench.get("scales") or [{}])[-1]
        failed = {t["name"] for t in scale.get("tables") or [] if t.get("name") and t.get("ok") is False}
        if failed:
            affected = [c for c in run.rank.get("candidates") or [] if failed.intersection(c.get("tables") or [])]
            if len(affected) >= 2:
                names = sorted({t for c in affected for t in c["tables"] if t in failed})
                flag("table_setup", [c.get("site") or {} for c in affected],
                     f"{len(affected)} ranked {run.engine} reads depend on failed tables. Check schema and data profiles for {', '.join(names[:3])}.")
        empty = empty_candidates(run.rank, run.bench)
        if len(empty) < 2:
            continue
        tables = Counter(t for c in empty for t in set(c.get("tables") or []))
        repeated = sorted(t for t, n in tables.items() if n >= 2)
        if repeated or len(empty) * 2 >= len(run.rank["candidates"]):
            shared = f" Shared tables include {', '.join(repeated[:3])}." if repeated else ""
            flag("empty_reads", [c.get("site") or {} for c in empty],
                 f"{len(empty)} ranked {run.engine} reads matched no inputs.{shared} Check fixture ranges, keys and joins.")
    return issues
