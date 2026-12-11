"""Stage 6, report: merge rank, profile and bench into findings, and render the local HTML report.

findings.json is the machine-readable result (the part of the run bundle the
dashboard shows). report.html is a single self-contained file.
"""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from datetime import datetime, timezone

from . import __version__, blockers as blockers_mod, coverage as coverage_mod, engines, joins_view
from . import coverage_parts
from . import crashlog, fidelity as fidelity_mod, fixgroups, resources as resources_mod
from .realdb.facts import resources_measured, spread_upload
from .realdb.match import RESOURCE_KEYS
from .realdb.ratios import RATIO_KEYS, classify, ratios

VERDICT_ORDER = {"win": 0, "mixed": 1, "no_change": 2, "slower": 3, "rejected": 4, "failed": 5}
STATUS_LABEL = {
    "verified": "Tested: reads less", "unverified": "Not verified", "rejected": "Rejected", "failed": "Could not be tested",
}
CAUSE_LABEL = {
    "key_not_used": "Filter can't use the sorting key", "no_partition_pruning": "No partition pruning", "final_merge": "FINAL merge",
    "wide_read": "Reads unused columns", "heavy_columns": "Heavy columns read", "per_row_function": "Function run per row",
    "full_sort": "Sorts everything", "offset_paging": "OFFSET paging", "leading_wildcard": "Leading-wildcard LIKE",
    "in_loop": "Query in a loop", "unbounded_result": "Unbounded result", "repeated_read": "Same data read twice",
    "join_order": "Join order", "skip_index_ineffective": "Skip index can't prune", "cross_tenant_scan": "Cross-tenant scan", "other": "Other",
    # PostgreSQL
    "seq_scan": "Sequential scan", "non_sargable": "Index can't be used", "missing_join_index": "Join key not indexed",
    "partial_index_match": "Index covers part of the filter", "not_covering": "Index doesn't cover the query",
    "or_conditions": "OR across columns", "count_scan": "Exact count over many rows", "correlated_subquery": "Subquery run per row",
    "no_gin_index": "No GIN index for the predicate",
}
TRADEOFF_LABEL = {
    "extra_storage": "extra storage", "slower_inserts": "slower inserts", "backfill": "backfill needed", "code_change": "code change",
    "schema_migration": "schema migration", "changes_results": "changes results", "needs_setting": "needs a setting",
}
REJECT_LABEL = {
    "small_table": "Small table", "already_cheap": "Already cheap", "duplicate": "Same as another candidate", "one_off": "One-off script",
    "unresolved_sql": "SQL could not be resolved", "other_engine": "Different engine", "cached": "Behind a cache", "other": "Other",
}
TRIGGER_LABEL = {
    "per_request": "per request", "per_item": "per item", "scheduled": "scheduled", "on_event": "per event", "startup": "at startup",
    "manual": "run by hand", "unknown": "frequency unknown",
}
DELIVERY = {
    "rewrite": "code patch", "skip_index": "migration", "projection": "migration + storage cost",
    "ordering_key": "migration plan, manual", "materialized_view": "migration + code patch", "column_type": "migration",
    "index": "migration", "partitioning": "migration plan, manual",
}


def duration(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds / size:g} {unit}"
    return f"{seconds} s"


def frequency_chips(freq) -> list[str]:
    """Short labels for how often a query runs. Accepts the old one-sentence form too."""
    if not isinstance(freq, dict):
        return [str(freq)[:60]] if freq and freq != "unknown" else ["frequency unknown"]
    chips = [TRIGGER_LABEL.get(freq.get("trigger"), "frequency unknown")]
    if freq.get("every_seconds"):
        chips.append(f"every {duration(int(freq['every_seconds']))}")
    if freq.get("in_loop"):
        chips.append("in a loop")
    if freq.get("cache_seconds"):
        chips.append(f"cached {duration(int(freq['cache_seconds']))}")
    elif freq.get("trigger") == "per_request":
        chips.append("no cache")
    if freq.get("note"):
        chips.append(str(freq["note"])[:40])
    return chips


def measured(row: dict | None, window_hours, ctx: dict | None = None) -> dict | None:
    """What the real query log says about a finding's query: numbers only. `ctx`: the engine's db_match entry, for the
    resource figures' windows and totals (facts.resources_measured)."""
    if not row:
        return None
    return {"match": row["match"], "window_hours": window_hours, "executions": row["executions"],
            "executions_per_day": row.get("executions_per_day"), "read_bytes": row["read_bytes"], "read_rows": row["read_rows"],
            "avg_read_bytes": row.get("avg_read_bytes", 0), "avg_ms": row["avg_ms"], "p95_ms": row.get("p95_ms"),
            "share_of_read_bytes": row["share_of_read_bytes"], "rank_by_bytes": row.get("rank_by_bytes"),
            # per run: what is read against what is returned, and whether the shape is an aggregate (realdb/ratios.py)
            **{k: row[k] for k in RATIO_KEYS if k in row},
            # the spread of the runs when the pull asked for it: quantiles, the shares of runs that read or returned
            # nothing, parts and marks selected per run. Rebuilt as numbers (facts.spread_upload), never passed through.
            **spread_upload(row),
            # CPU, peak memory, time, disk wait, spill and threads per run, a day and as a share: rebuilt as
            # numbers (facts.resources_measured); absent where the pull did not have them
            **resources_measured(row, {**(ctx or {}), "window_hours": window_hours})}


ESTIMATE_GRADES = ("close", "near")


def _production_of(cand: dict, by_finding: dict) -> dict:
    """What production measured per run for a candidate: its call site's (facts.production) or its observed shape's own."""
    p = dict(by_finding.get(cand["finding"]) or {})
    if cand.get("observed"):
        p.update((cand["observed"].get("production") or {}))
    return p


def resource_grades(findings: list[dict], records: dict, by_finding: dict, cfg: dict, estimate: bool) -> dict | None:
    """Grade each finding's sandbox CPU and memory against production (fidelity.resource_check) beside its read grade, and,
    unless `[report] production_estimate = false`, put the gated production estimate on it (`resource_estimate`). Returns
    the run's machine factor (None when no candidate has a CPU figure on both sides)."""
    factors = []
    for f in findings:
        rec, cand = records.get(f["finding"]) or (None, None)
        if rec and (rec.get("baseline") or {}).get("ok") and f.get("fidelity"):
            factors.append(((f["fidelity"] or {}).get("grade"), fidelity_mod.cpu_factor(rec["baseline"], _production_of(cand, by_finding))))
    machine = fidelity_mod.machine_factor(factors, int(cfg["machine_factor_min_candidates"])) if any(x for _, x in factors) else None
    for f in findings:
        rec, cand = records.get(f["finding"]) or (None, None)
        if not rec or not f.get("fidelity"):
            continue
        prod = _production_of(cand, by_finding)
        rc = fidelity_mod.resource_check(rec, prod, machine)
        fid = dict(f["fidelity"])
        fid["ratios"] = {**(fid.get("ratios") or {}), **rc["ratios"]}
        fid["resources"] = rc["resources"]
        if "cpu_factor" in rc:
            fid["cpu_factor"] = rc["cpu_factor"]
        f["fidelity"] = fid
    if estimate:
        for f in findings:
            f["resource_estimate"] = production_estimate(f, machine)
    return machine


RESOURCE_RATIOS = {"cpu": ("cpu_per_byte",), "memory": ("memory", "memory_heavy")}


def _widen(fid: dict, keys: tuple[str, ...] | None = None) -> float:
    """How far a grade's worst ratio is from 1 (a factor >= 1): the width a near grade adds to an estimate's range.
    `keys`: the ratios of one resource (RESOURCE_RATIOS); None for the read grade's own ratios."""
    own = {k for ks in RESOURCE_RATIOS.values() for k in ks}
    rs = [r for k, r in (fid.get("ratios") or {}).items() if (k in keys if keys else k not in own)]
    return max([fidelity_mod.spread(r) for r in rs if r is not None and fidelity_mod.spread(r) != float("inf")] or [1.0])


def production_estimate(f: dict, machine: dict | None) -> dict:
    """In production with the fix: production x the sandbox ratio, for a change the sandbox
    verified returns the same rows. Made by default (`[report] production_estimate = false` turns it off) and gated per
    resource: the read grade must be close or near for any figure, and CPU or memory each needs its own grade close or
    near; a resource whose grade is off or absent is "not judged" (`not_judged {cpu, memory}`: graded_off | not_graded |
    not_measured), never estimated. Every figure is {value, low, high, from, ratio}; a near grade (the read grade or the
    resource's own) widens low and high by that grade's worst ratio. A memory max is estimated only from the heavy run.
    Time is never estimated. An estimate is never a verified saving and is never summed into one."""
    fid, real = f.get("fidelity") or {}, f.get("real") or {}
    best = next((v for v in f.get("variants") or [] if v.get("verdict") == "win"), None)
    if not real:
        return {"judged": False, "why": "no_production"}
    if best is None:
        return {"judged": False, "why": "no_verified_change"}
    grade = fid.get("grade")
    if grade not in ESTIMATE_GRADES:
        return {"judged": False, "why": "graded_off" if grade == "off" else "not_graded", "grade": grade or "unchecked"}
    read_widen = 1.0 if grade == "close" else _widen(fid)
    res = best.get("resources") or {}
    grades = fid.get("resources") or {}
    out: dict = {"judged": True, "basis": "production x sandbox ratio", "change": best.get("change") or best.get("kind"), "grade": grade,
                 "grades": {"read": grade, "cpu": grades.get("cpu") or "unchecked", "memory": grades.get("memory") or "unchecked"},
                 "window_hours": real.get("window_hours"), "not_judged": {}}

    def widen_for(resource: str | None) -> float:
        w = read_widen
        if resource and grades.get(resource) == "near":
            w = max(w, _widen(fid, RESOURCE_RATIOS[resource]))
        return w

    def put(name: str, value, m: dict | None, resource: str | None = None) -> None:
        if value is None or not m or m.get("ratio") is None or m.get("low") is None:
            return
        w = widen_for(resource)
        out[name] = {"value": round(value * m["ratio"], 3), "low": round(value * m["low"] / w, 3), "high": round(value * m["high"] * w, 3),
                     "from": round(value, 3), "ratio": m["ratio"]}

    def gate(resource: str) -> bool:
        g = grades.get(resource)
        if g in ESTIMATE_GRADES:
            return True
        out["not_judged"][resource] = "graded_off" if g == "off" else "not_graded"
        return False

    days = (real.get("window_hours") or 0) / 24
    last = (best.get("scales") or [None])[-1] or {}
    b, v = last.get("baseline") or {}, last.get("variant") or {}
    if days and b.get("read_bytes") and v.get("read_bytes") is not None:
        r = v["read_bytes"] / b["read_bytes"]
        put("read_bytes_per_day", real["read_bytes"] / days, {"ratio": r, "low": r, "high": r})
    put("result_bytes_per_day", (real.get("result") or {}).get("bytes_per_day"), res.get("result"))
    if (real.get("cpu") or {}).get("seconds_per_day") is not None:
        if res.get("cpu_kind") != "rusage":
            out["not_judged"]["cpu"] = "not_measured"
        elif gate("cpu"):
            put("cpu_seconds_per_day", real["cpu"]["seconds_per_day"], res.get("cpu"), "cpu")
    if (real.get("memory") or {}).get("typical_bytes") is not None:
        if res.get("memory_kind") != "tracker":
            out["not_judged"]["memory"] = "not_measured"
        elif gate("memory"):
            put("memory_typical_bytes", real["memory"]["typical_bytes"], res.get("memory"), "memory")
            put("memory_max_bytes", (real.get("memory") or {}).get("max_bytes"), (res.get("heavy") or {}).get("memory"), "memory")
    if not out["not_judged"]:
        del out["not_judged"]
    return out


def profile_for_findings(tables: list[dict]) -> list[dict]:
    """The data profile as findings.json carries it. A column's sizes by age (`width_by_age`) are per-partition detail
    of the real database: the file keeps that the column has them, the period and how many bands, not the bands."""
    out = []
    for t in tables:
        columns = []
        for c in t.get("columns") or []:
            by_age = c.get("width_by_age")
            if isinstance(by_age, dict):
                c = {**c, "width_by_age": {"unit": by_age.get("unit"), "bands": len(by_age.get("bands") or [])}}
            columns.append(c)
        out.append({**t, "columns": columns})
    return out


def measured_chips(real: dict | None) -> list[str]:
    if not real:
        return []
    per = f"{human(real['executions_per_day'])} runs a day" if real.get("executions_per_day") else f"{human(real['executions'])} runs"
    chips = [f"measured: {per}", f"{human_bytes(real['read_bytes'])} read", f"{real['share_of_read_bytes']:.2%} of all bytes read",
             f"avg {real['avg_ms']:.0f} ms"]
    return chips + (["matched through a template"] if real["match"] == "template" else ["part of a longer statement"] if real["match"] == "part"
                    else ["likely match"] if real["match"] == "likely" else [])


# not judged because the sandbox tested nothing of the statement: an agent's reading of its cost stays a claim
UNTESTED = ("parameters_match_no_rows", "sandbox_could_not_run", "bench_not_run")


def build_findings(rank: dict, profile: dict | None, bench: dict | None, inventory: dict | None = None, facts=None,
                   settings: dict | None = None, gates: dict | None = None, observed: dict | None = None, joins: dict | None = None,
                   bench_settings: dict | None = None, report_settings: dict | None = None, previous: dict | None = None,
                   stated: dict | None = None) -> dict:
    """`previous`: the last scan's findings.json of this out dir (flips.py: a win that flipped on the same data stays cautious).
    `facts`: the pulled real-database files (realdb.facts.Facts), when the run had them. `settings`: the `[blockers]`
    table of codecop.toml (blockers.DEFAULTS). `gates`: call-site id -> why its observed statement could not be made
    runnable (observed.py), for the sites that have no observed candidate."""
    scales = bench["scales"] if bench else []
    blocker_settings = blockers_mod.settings_of(settings)
    floors = blockers_mod.engine_floors(rank["engine"], bench)
    loaded_rows = blockers_mod.table_rows_of(scales[-1] if scales else None)
    short_definitions = {blockers_mod.short(d["name"]): d for d in rank.get("table_definitions", [])}
    findings = []
    definitions = {t["name"]: t for t in rank.get("table_definitions", [])}
    estimates = {t["name"]: t.get("rows") for t in (profile or {}).get("tables", [])}
    engine = engines.get(rank["engine"])
    matched = (facts.match(rank["engine"]) if facts else None) or {}
    site_rows = matched.get("sites") or {}
    bench_tier = (bench or {}).get("evidence_tier", "static only")
    run_tier = facts.evidence_tier(rank["engine"], rank.get("table_definitions") or [], bench_tier) if facts and bench else bench_tier
    for t, d in definitions.items():       # a real row count beats the profile's estimate
        if d.get("source") == "real catalog" and d.get("rows"):
            estimates[t] = d["rows"]
    data_basis = describe_data(rank, profile, bench, bool(facts))
    by_site = {c["id"]: c for c in (inventory or {}).get("call_sites") or [] if c.get("id")}
    from . import joins as joins_mod
    from . import observed as observed_mod
    from .shapes import capped as capped_mod
    records: dict[str, tuple] = {}         # finding -> (its bench record at the largest scale, the candidate)
    from . import worth as worth_mod
    write_classes: dict[str, dict] = {}
    for cand in rank["candidates"]:
        cand = {**cand, "sql_from": observed_mod.sql_from_of(cand, by_site.get(cand["id"])), "located": observed_mod.located_of(cand),
                "result_use": (by_site.get(cand["id"]) or {}).get("result_use"),
                "client_cap": capped_mod.client_cut(by_site.get(cand["id"]) or {})}
        per_scale = []
        for s in scales:
            f = next((x for x in s["findings"] if x["finding"] == cand["finding"]), None)
            if f and f.get("candidate_id", cand.get("id")) != cand.get("id") and cand.get("id"):
                # write findings are numbered in the order they are built, which differs between passes: the statement's
                # own record is the one with its candidate id, when exactly one was measured at this scale
                same = [x for x in s["findings"] if x.get("candidate_id") == cand["id"] and "carried_from" not in x]
                f = same[0] if len(same) == 1 else f
            # (carried to a scale it was not measured at (cli.bench, follow-up), or a record of another statement that had
            # this finding id in an earlier pass: not this candidate's measurement)
            if f and "carried_from" not in f and f.get("candidate_id", cand.get("id")) == cand.get("id"):
                per_scale.append({"fraction": s["fraction"], "rows": max((t.get("rows", 0) for t in s["tables"]), default=0), **f})
        largest = per_scale[-1] if per_scale else None
        # the large-tenant stage's record: of the scale it ran at (a write measured again at a later scale keeps it there)
        tenant_rec = next((ps for ps in reversed(per_scale) if isinstance(ps.get("large_tenant"), dict)), None)
        records[cand["finding"]] = (largest, cand)
        variants = []
        for i, v in enumerate(cand["variants"]):
            runs = [{"rows": ps["rows"], "baseline": ps["baseline"], **ps["variants"][i]} for ps in per_scale
                    if ps["baseline"]["ok"] and i < len(ps["variants"])]
            last = runs[-1] if runs else None
            variants.append({
                **v, "change": v.get("change") or v["kind"].replace("_", " "), "tradeoffs": v.get("tradeoffs") or [],
                **engine.variant_extras(v),
                "delivery": DELIVERY.get(v["kind"], "suggestion"),
                "verdict": last["verdict"] if last else "untested",
                "reason": last["reason"] if last else "",
                "compared": last.get("compared", "") if last else "",
                "results_match": last.get("results_match") if last else None,
                # what the sandbox had to add for the setup to run, which the migration needs too (a table setting)
                "setup_notes": (last.get("setup_notes") or []) if last else [],
                "storage_delta_bytes": last["storage_delta_bytes"] if last else 0,
                # a write's rows changed on the run that judged it (winrules.ZERO_ROW_WRITE)
                **({"changed_rows": int(last["baseline"]["write"].get("affected_rows") or 0)}
                   if last and isinstance(last["baseline"].get("write"), dict) else {}),
                # the write side of a table-level variant, measured beside its read verdict (writecost.py)
                **({"insert_cost": last["insert_cost"]} if last and last.get("insert_cost") else {}),
                # CPU, memory, time, spill and result size against the baseline on the same sandbox (resources.py): ratios of
                # medians with the range of the repeated runs, typical and heavy run, and whether they take the win away
                **({"resources": resources_mod.for_upload(last["resources"])} if last and isinstance(last.get("resources"), dict) else {}),
                "scales": [{"rows": r["rows"], "verdict": r["verdict"],
                            "baseline": _slim(r["baseline"]), "variant": _slim(r["measurement"]),
                            **({"resources": resources_mod.for_upload(r["resources"])} if isinstance(r.get("resources"), dict) else {})}
                           for r in runs],
                # measured on the typical and on the heavy run as well (bench.bench_candidate, `variants_on`)
                **({run: {k: last[run].get(k) for k in ("verdict", "reason", "compared", "results_match") if k in last[run]}
                    for run in ("typical", "heavy") if last and isinstance(last.get(run), dict)}),
                # measured again while one tenant owns most rows (tenantcurve.py): its verdict there and a label, never a win
                **_large_tenant_variant(tenant_rec, i),
            })
            prof = variants[-1].get("resources") or {}
            if prof.get("measured"):
                # the console's names: the heavy run's ratios under variants[].heavy.resources, and the judgement as resource_cost
                if isinstance(prof.get("heavy"), dict):
                    variants[-1]["heavy"] = {**(variants[-1].get("heavy") or {}), "resources": prof["heavy"]}
                variants[-1]["resource_cost"] = resources_mod.cost_of(prof)
        if cand.get("yes_no_proof"):
            # a yes/no proof at this call site (yesno_merge): the candidate's own EXISTS form of its statement is verified
            from .yesno_merge import promote
            promote(rank["engine"], cand, variants)
        # a win that drops a row lock, a yes/no form some caller does not only test, a row count taken for a rewrite's
        # sameness: never a win (winrules.py)
        from .winrules import demote_variants
        demote_variants(cand.get("baseline_sql") or "", variants)
        blocked = (largest or {}).get("not_benchmarked")
        if largest is not None and not largest["baseline"]["ok"]:
            # Nothing was measured at the largest scale. What a smaller scale measured stays in `scales`; it is not
            # this variant's verdict, or a finding that says "not benchmarked" would list a win under it.
            for v in variants:
                if v["verdict"] != "untested":
                    v.update(verdict="untested", results_match=None, compared="",
                             reason="not measured at the largest scale" + (f" (it was at a smaller one: {v['verdict']})" if v["scales"] else ""))
        variants.sort(key=lambda v: VERDICT_ORDER.get(v["verdict"], 9))
        for v in variants:
            # the insert side weighed by how the index's table is written (worth.write_class): a tighter limit for a table
            # written on every request, a looser one for a table only jobs write
            ic = v.get("insert_cost")
            if isinstance(ic, dict) and ic.get("measured") and v.get("kind") in blockers_mod.TABLE_LEVEL:
                tbl = (v.get("new_index") or {}).get("table") or (cand["tables"][0] if len(cand["tables"]) == 1 else "")
                if tbl:
                    key = worth_mod.short(tbl)
                    if key not in write_classes:
                        d = short_definitions.get(key) or {}
                        n = d.get("rows") if d.get("source") == "real catalog" else next(
                            (r for t, r in estimates.items() if worth_mod.short(t) == key and r), None)
                        write_classes[key] = worth_mod.write_class(
                            tbl, inventory, facts, rank["engine"],
                            (int(n), "real catalog" if d.get("source") == "real catalog" else "profile estimate") if n else None, blocker_settings)
                    wc = write_classes[key]
                    base_limit = float((ic.get("thresholds") or {}).get("insert_cost_max_time_ratio") or 1.5)
                    v["insert_cost"] = worth_mod.reweigh_insert(ic, wc, blocker_settings, base_limit, bench_settings)
        if largest is None:
            status, summary = "unverified", "No benchmark was run."
        elif blocked:
            # a table this query reads was not built: nothing was measured, and the build error is the reason
            status, summary = "failed", blocked.get("detail") or "Not benchmarked: a table could not be built in the sandbox."
        elif not largest["baseline"]["ok"]:
            status, summary = "failed", f"The baseline query did not run on the sandbox: {largest['baseline']['error'][:2000]}"
        elif any(v["verdict"] == "win" for v in variants):
            best = variants[0]
            status, summary = "verified", f"{best['kind']}: {best['reason']}"
        elif variants and all(v["verdict"] in ("rejected", "failed") for v in variants):
            status, summary = "rejected", variants[0]["reason"]
        else:
            status, summary = "unverified", variants[0]["reason"] if variants else "No variant was proposed."
        origin = dict(cand.get("origin") or {"role": "unknown", "kind": "unknown", "entry_points": [], "verified": False})
        origin.setdefault("path", [])
        origin.setdefault("frequency", {"trigger": "unknown", "every_seconds": 0, "in_loop": False, "cache_seconds": 0, "note": ""})
        origin["frequency_label"] = " · ".join(frequency_chips(origin["frequency"]))
        access = [{**engine.table_access(definitions[t]["create_sql"], t, cand["baseline_sql"], estimates.get(t)),
                   # where the row count comes from: the real catalog, or the profile's estimate
                   "rows_evidence": "real catalog" if definitions[t].get("source") == "real catalog" and definitions[t].get("rows") else "inferred"}
                  for t in cand["tables"] if t in definitions]
        for a in access:
            # `rows_estimate` keeps its name; `rows_label` is the sentence to show, and never says "in production"
            # for a number nobody read from a database
            a["rows_label"] = rows_label(a.get("rows_estimate"), a["rows_evidence"])
        scan = None
        if largest and largest["baseline"]["ok"]:
            b = largest["baseline"]
            scan = {"table_rows": largest["rows"], **{k: b.get(k) for k in ("read_rows", "result_rows", "read_bytes", "selected_marks", "total_marks")},
                    **_ratio_pair(b)}
            if "scans" in b:        # Postgres: the plan's scan nodes and the buffers they touched; SQLite: its SCAN / SEARCH lines and pages
                scan.update(nodes=b["scans"], buffers=b["pages"] if "pages" in b else b["shared_hit_blocks"] + b["shared_read_blocks"],
                            rows_removed=b.get("rows_removed", 0))
        findings.append({
            "finding": cand["finding"], "id": cand["id"], "title": cand["title"], "severity": cand["severity"],
            "confidence": cand["confidence"], "status": status, "summary": summary,
            "causes": cand.get("causes") or [], "assumptions": cand.get("assumptions") or [],
            "origin": origin, "access": access, "scan": scan,
            "site": cand["site"], "tables": cand["tables"],
            # the values the baseline ran with: the fit to production may have given this query values of its own
            "params": {**cand["params"], **(((scales[-1].get("param_overrides") if scales else None) or {}).get(cand["finding"]) or {})},
            "baseline_sql": cand["baseline_sql"], "original_sql": cand.get("original_sql") or "",
            "evidence_tier": run_tier if bench and largest and largest["baseline"]["ok"] else "static only",
            "real": measured(site_rows.get(cand["id"]), matched.get("window_hours"), matched),
            # the sandbox baseline against production per run (fidelity.py): grade, ratios; None when production is not known
            "fidelity": (largest or {}).get("fidelity") if largest and largest["baseline"]["ok"] else None,
            # the shape of the benchmarked query: an aggregate reads many rows to return few on purpose
            "read_shape": classify(cand["baseline_sql"]),
            "variants": variants,
            **({"variants_on": largest["variants_on"]} if largest and largest.get("variants_on") else {}),
            # the curve while one tenant owns more and more rows (tenantcurve.py)
            **({"large_tenant": tenant_rec["large_tenant"]} if tenant_rec else {}),
            # None when it was measured (or no benchmark ran); else {reason, tables: [{table, error}], detail}
            "not_benchmarked": blocked or None,
            # the baseline hit the statement time limit at the largest scale (bench.judge_timeouts): where, at how many rows,
            # and the scale it was judged at instead (None when it finished nowhere)
            **({"timed_out": largest["timed_out"], "judged_at": largest.get("judged_at")} if largest and largest.get("timed_out") else {}),
            # what about the sandbox's tables can move this verdict: an index that was left out, an invariant not kept
            "sandbox_notes": (largest or {}).get("sandbox_notes") or [],
            # what the numbers stand on, in words a page can print as they are
            "evidence": {"table_rows": ("real catalog" if access and all(a["rows_evidence"] == "real catalog" for a in access)
                                        else "agent estimate" if access else "none"),
                         "data": data_basis["generator"], "database_connected": data_basis["database_connected"],
                         "label": data_basis["label"]},
        })
        # where the SQL text comes from and where the place in code comes from (observed.py): two claims, two labels
        findings[-1]["sql_from"], findings[-1]["located"] = cand["sql_from"], cand["located"]
        inferred = [{"table": t, "statements": int(definitions[t]["inferred_from"]), "whole": bool(definitions[t].get("from_usage")),
                     **({"repaired": True} if definitions[t].get("plan_repaired") else {})}
                    for t in cand["tables"] if t in definitions and definitions[t].get("inferred_from")]
        if inferred:
            # a table the repository never defines (or defines in part), its definition inferred from the statements that use
            # it (usageschema.py): a verdict on it is about that guess, never about the repository's or production's table
            findings[-1]["inferred_tables"] = inferred
            if status == "verified":
                findings[-1]["summary"] = f"{findings[-1].get('summary') or summary} (measured on a table definition inferred from code)"
        sibling = [{"table": t, "repo": definitions[t]["from_repo"]} for t in cand["tables"]
                   if t in definitions and definitions[t].get("from_repo") and not definitions[t].get("inferred_from")]
        if sibling:
            findings[-1]["sibling_tables"] = sibling      # defined by another repository of the project (siblings.py)
        if cand.get("assembled"):
            # written out from its builder by `codecop rank --focus assembled` (assemble.py): the choices the agent made
            findings[-1]["assembled"] = cand["assembled"]
        if cand.get("observed"):
            findings[-1]["observed"] = observed_for_findings(cand["observed"])
            findings[-1]["real"] = observed_load(cand["observed"], matched)      # the shape's own load, never a piece's or the site's sum
        findings[-1]["load"] = findings[-1]["real"]        # the same object under the name the contract documents
        # why it did or did not end with a verified win: state, reason code and the numbers behind it (blockers.py)
        findings[-1]["outcome"] = blockers_mod.candidate_outcome(
            rank["engine"], cand, largest, blockers_mod.variants_from_findings(variants), access, loaded_rows, short_definitions,
            blocker_settings, floors, site_rows.get(cand["id"]), benched=bool(scales))
        if cand.get("causes") and (findings[-1]["outcome"] or {}).get("state") == "not_judged" \
                and (findings[-1]["outcome"] or {}).get("reason") in UNTESTED:
            # the sandbox could not test the agent's reading (no row matched, the statement did not run): its claim is kept
            # as a claim, and the row is named for what the statement is, not for a cost nobody measured
            from .baseline import statement_title
            findings[-1]["agent_claim"] = findings[-1]["title"]
            findings[-1]["title"] = statement_title(cand.get("baseline_sql") or "", cand.get("tables") or [], cand.get("site") or {})
        if isinstance(cand.get("write"), dict):
            if findings[-1]["status"] == "verified" and (findings[-1]["outcome"] or {}).get("state") == "not_judged":
                # a write's win its outcome does not judge (no row changed, a guessed definition): not verified
                findings[-1]["status"] = "unverified"
            # a write statement (writes.py): what it does, the values it ran with, rows changed, WAL, the final-state check
            from .writes import finding_block
            findings[-1]["write"] = finding_block(cand, largest)
        if joins:
            # the join drawn compactly: its two sides, which filters reach which side, what CodeCop's variant changes (joins.py)
            got = joins_mod.finding_block(joins, cand, variants)
            if got:
                findings[-1]["join"] = got
    # whether each verified win is worth doing and a fix of its own: already indexed, the same index as another finding's,
    # or a negligible saving at the size the table plausibly reaches (worth.py)
    plausible = {}
    for t, n in estimates.items():
        if n:
            d = definitions.get(t) or {}
            plausible[worth_mod.short(t)] = (int(n), "real catalog" if d.get("source") == "real catalog" and d.get("rows") else "profile estimate")
    from . import statedsizes       # sizes a person gave beat the profile's estimate (statedsizes.py)
    plausible = statedsizes.plausible(plausible, stated)
    worth_counts = worth_mod.apply(findings, table_rows=[blockers_mod.table_rows_of(s) for s in scales], plausible=plausible,
                                   settings=blocker_settings, inventory=inventory, facts=facts, engine=rank["engine"], scales=scales)
    for f in findings:      # a minor fix (verified, too small or too rare to matter) is low severity, as the advisor's are
        if fixgroups.proof_state(f) in fixgroups.MINOR:
            f["severity"] = "low"
    from . import mattersfrom       # from what size a negligible or not-yet saving would matter: an estimate, never a win
    worth_counts["matters_from"] = mattersfrom.attach(findings, blocker_settings, {**{t: v for t, v in plausible.items() if statedsizes.known(v[1])},
                                                      **mattersfrom.known_sizes((profile or {}).get("tables"), rank.get("table_definitions"))}, plausible)
    from . import flips
    worth_counts["flipped_kept_cautious"] = flips.cautious(findings, previous, bench)
    machine = resource_grades(findings, records, facts.production(rank["engine"], rank["candidates"]) if facts else {},
                              resources_mod.settings_of(bench_settings), bool((report_settings or {}).get("production_estimate", True)))
    rank_weight = {"verified": 0, "unverified": 1, "rejected": 2, "failed": 3}
    sev = {"high": 0, "medium": 1, "low": 2}
    kind_weight = {"http": 0, "workflow": 1, "activity": 1, "job": 1, "consumer": 1}
    findings.sort(key=lambda f: (rank_weight[f["status"]], sev.get(f["severity"], 3), kind_weight.get(f["origin"].get("kind"), 2)))
    listed = {s["id"]: s for s in rank.get("shortlist", [])}
    # an `already_cheap` rejection the computed access analysis does not support (rank.audit_rejections): the agent
    # said "primary-key lookups" of a query that reaches a partitioned table through a join
    from .rank import audit_rejections
    audit = audit_rejections(rank, inventory)
    rejected = [{"id": r["id"], "code": r.get("code") or "other", "detail": (r.get("detail") or r.get("reason") or "")[:120],
                 "file": listed.get(r["id"], {}).get("file", "") or r.get("file", ""), "line": listed.get(r["id"], {}).get("line", 0) or r.get("line", 0),
                 # rejected by rule before the agent (rank.skip_rules): the measured numbers decided, not the agent
                 **({"by_rule": True, "rule_evidence": r.get("evidence") or {}} if r.get("by_rule") else {}),
                 **({"unconfirmed": audit[r["id"]]["reasons"], "access_checked": audit[r["id"]]["checked"]} if r["id"] in audit else {})}
                for r in rank.get("rejected", [])]
    from .rank import sql_cut_of
    # a call site whose statement production ran became a candidate leaves the rejections: its finding says what happened.
    # A piece's rejection goes too when the whole statement it is part of is a candidate.
    replaced = {pid for c in rank["candidates"] if c.get("sql_from") == "query_log"
                for pid in [c["id"], *((c.get("observed") or {}).get("places") or [])]}
    rejected = [r for r in rejected if not (r["code"] == "unresolved_sql" and r["id"] in replaced)]
    for r in rejected:
        assembled = None
        if r["code"] == "unresolved_sql":
            assembled = _assembled(by_site.get(r["id"]), matched, sql_cut_of(rank), (gates or {}).get(r["id"]), facts, rank["engine"])
        r["outcome"] = blockers_mod.rejection_outcome(r, site_rows.get(r["id"]), blocker_settings, disputed=bool(r.get("unconfirmed")),
                                                      assembled=assembled)
        if r.get("by_rule") and r["outcome"]["reason"] in blockers_mod.CHEAP_CODES:
            r["outcome"]["from"] = "measured"
            r["outcome"]["evidence"] = {**r["outcome"]["evidence"], "by_rule": True, **r["rule_evidence"]}
        elif r["outcome"]["state"] == "nothing_to_gain" and r["outcome"]["from"] == "agent":
            r["outcome"]["evidence"].update(blockers_mod.catalog_basis(r["code"], by_site.get(r["id"]), facts, rank["engine"],
                                                                       blocker_settings))
    outcomes = _outcomes(rank, findings, rejected, inventory, site_rows, blocker_settings, matched.get("window_hours"))
    # everything the agent was paid for in this out dir, earlier invocations included (rank.py keeps the ledger)
    rank_cost = rank["agent"].get("cost_total_usd", rank["agent"].get("cost_usd", 0)) or 0
    agent_cost = rank_cost + ((profile or {}).get("agent", {}).get("cost_usd", 0) or 0)
    agent_cost += float(((observed or {}).get("agent") or {}).get("cost_total_usd") or 0)     # `codecop rank --observed-variants`
    from .bench import summary as bench_summary
    tables = scales[-1]["tables"] if scales else []
    invariants = [{"table": t["name"], **r} for t in tables for r in t.get("relations") or []]
    listed_invariants = {(i["table"], i["column"]) for i in invariants}
    invariants += [{**r, "enforced": False} for r in (bench or {}).get("relations_skipped") or []
                   if (r.get("table"), r.get("column")) not in listed_invariants]
    return {
        "schema_version": 1, "tool_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": (inventory or {}).get("repo", {}),
        # the version that was benchmarked; `engine_version_requested` is what the repository targets, and
        # `engine_version_note` says why they differ ("" when they do not)
        "engine": rank["engine"], "engine_version": (bench or {}).get("engine_version") or rank["engine_version"],
        "engine_version_requested": (bench or {}).get("engine_version_requested") or rank.get("engine_version_requested")
        or rank["engine_version"],
        "engine_version_note": (bench or {}).get("engine_version_note") or (rank.get("engine_version_note", "") if not bench else ""),
        "sandbox_image": (bench or {}).get("sandbox_image", ""),
        "server_version": (bench or {}).get("server_version", ""),
        "evidence_tier": run_tier,
        # what the generated data is and where the table sizes come from, as text (`evidence_tier` keeps its values)
        "evidence_label": data_basis["label"], "data": data_basis,
        # at the largest scale: candidates, benchmarked, not_benchmarked (a table was not built), baseline_failed
        "benchmark": ((bench or {}).get("summary") or bench_summary(bench)) if bench else None,
        # relations between tables the generated data was made to keep, each with its source and what was counted after the load
        "invariants": invariants,
        "limits": (bench or {}).get("limits", []),
        "billing": rank["agent"].get("billing", ""),
        "database": {
            "real_definitions": sum(1 for d in rank.get("table_definitions", []) if d.get("source") == "real catalog"),
            "inferred_definitions": sum(1 for d in rank.get("table_definitions", []) if d.get("source") != "real catalog"),
            "scoring": rank.get("scoring", "static heuristics"), "workload_window_hours": matched.get("window_hours"),
            "findings_with_measured_load": sum(1 for f in findings if f.get("real")),
        } if facts else None,
        "inventory_summary": (inventory or {}).get("summary", {}),
        "select_sites": rank.get("select_sites", 0), "shortlisted": len(rank.get("shortlist", [])),
        "agent": {"runner": rank["agent"].get("runner", ""), "model": rank["agent"].get("model", ""), "cost_usd": round(agent_cost, 2),
                  "rank_invocations": rank["agent"].get("invocations", 1)},
        "table_definitions": rank.get("table_definitions", []),
        "profile": profile_for_findings((profile or {}).get("tables", [])),
        "sandbox_tables": scales[-1]["tables"] if scales else [],
        # how the generated data was made realistic, and what the fit to the real workload changed (bench.py)
        "realism": (bench or {}).get("realism"),
        "fit": scales[-1].get("fit") if scales else None,
        # scales not loaded because no table could grow over the previous one, and typical runs made to return nothing
        **({"scales_skipped": bench["scales_skipped"]} if (bench or {}).get("scales_skipped") else {}),
        **({"empty_runs": bench["empty_runs"]} if (bench or {}).get("empty_runs") else {}),
        # the tenant column found from usage and what its large tenant's curve covered (tenantcurve.py)
        **({"large_tenant": bench["large_tenant"]} if isinstance((bench or {}).get("large_tenant"), dict) else {}),
        "rejected_by_agent": rejected,
        # statements production ran, used as baselines (observed.py): what became a candidate, what the gate refused, the
        # shapes below the line, and production statements with no place in code
        "observed": observed_summary(observed) if observed else None,
        # every ranked query in one of four states, counted per reason, and the tables that block the most (blockers.py)
        "outcomes": outcomes,
        # verified wins taken out of Fixed: already indexed, the same index as another finding's, negligible (worth.py)
        "worth": worth_counts,
        # join statements CodeCop flagged (joins.py), each drawn, with the finding that carries it or its next step; None without
        **({"joins": joins_mod.report_block(joins, findings)} if joins else {}),
        # None when there is no inventory to count from (an out dir with only rank.json)
        "coverage": coverage_mod.compute(inventory, rank, bench, {f["id"]: f["status"] for f in findings}, matched or None) if inventory else None,
        # the run's CPU machine factor (fidelity.machine_factor): what CPU grades are relative to; absent without one
        **({"summary": {"machine_factor": machine}} if machine else {}),
        "findings": findings,
    }


OBSERVED_KEYS = ("hash", "located", "how", "window_hours", "executions", "read_bytes", "share_of_read_bytes", "share_of_site_bytes",
                 "shapes_of_site", "places", "pieces", "joining_function", "fixed_share", "fragments", "filled", "params", "text_chars",
                 "normalized_text", "fragments_text", "aggregate", "aggregate_kind", "tag", "one_of", "possible_places")


def observed_summary(obs: dict) -> dict:
    """findings.observed: counts, the gate's refusals (codes and numbers), the shapes below the line, and the production
    statements with no place in code (observed.unlocated)."""
    cands = obs.get("candidates") or []
    return {
        "window_hours": obs.get("window_hours"), "settings": obs.get("settings") or {},
        "candidates": len(cands), "by_located": dict(Counter(c.get("located") for c in cands).most_common()),
        "read_bytes": sum(int((c.get("observed") or {}).get("read_bytes") or 0) for c in cands),
        "rejected": [{k: r[k] for k in ("site_id", "hash", "located", "reason", "detail", "read_bytes", "executions") if k in r}
                     for r in obs.get("rejected") or []],
        "below_line": obs.get("below_line") or [],
        "unlocated": obs.get("unlocated"),
    }


def observed_for_findings(o: dict) -> dict:
    """What findings.json keeps of an observed statement: numbers, labels, the places in code, and the normalized text
    (every literal is `?`; database prefixes removed). `codecop push` leaves the text out when [push] observed_text is off."""
    return {k: o[k] for k in OBSERVED_KEYS if k in o}


def observed_load(o: dict, ctx: dict | None = None) -> dict:
    """The measured load of one observed shape, in the form `findings[].real` has."""
    p = o.get("production") or {}
    days = (o.get("window_hours") or 0) / 24.0
    row = {"match": o.get("located") or "exact", "executions": int(o.get("executions") or 0),
           "executions_per_day": round(o["executions"] / days, 1) if days and o.get("executions") else None,
           "read_bytes": int(o.get("read_bytes") or 0), "read_rows": int((p.get("rows_read_per_run") or 0) * (o.get("executions") or 0)),
           "avg_read_bytes": int((o.get("read_bytes") or 0) / max(o.get("executions") or 1, 1)), "avg_ms": float(o.get("avg_ms") or 0),
           "p95_ms": o.get("p95_ms"), "share_of_read_bytes": float(o.get("share_of_read_bytes") or 0), "rank_by_bytes": None,
           **{k: p[k] for k in RATIO_KEYS if k in p}, **{k: v for k, v in p.items() if k in ("spread", "no_result_share", "no_read_share",
                                                                                             "selected_parts_per_run", "selected_marks_per_run")},
           **{k: p[k] for k in RESOURCE_KEYS if k in p}}
    if "resources" not in p and o.get("hash"):
        # an observed.json written before the resource facts (it may carry max_ms or total_ms, never `resources`): the
        # shape's own row of the match file has them (PostgreSQL busy time, CPU, memory)
        q = next((q for q in (ctx or {}).get("queries") or [] if q.get("hash") == o["hash"]), None) or {}
        row.update({k: q[k] for k in RESOURCE_KEYS if k in q and k not in row})
    return measured(row, o.get("window_hours"), ctx)


def _assembled(site: dict | None, matched: dict, sql_cut: int, gate: dict | None, facts=None, engine: str = "") -> tuple[str, dict]:
    """Which of the `sql_assembled_at_run_time` reasons a rejection of unresolved SQL is (blockers.assembled_reason), with
    what the pull says: whether one was read, its window, the shapes no call site sends on the site's tables, likely matches.
    With a catalog: how many of the site's tables the pulled database has (`tables_in_pull` of `tables_named`). None of
    them means the statement runs on a database the pull did not read: a longer window would not show it
    (`next_step: pull_its_database`)."""
    pulled = bool(matched.get("queries"))
    unlocated, likely = None, 0
    if pulled and site:
        from .realdb.match import short_tables
        mine = short_tables(site.get("tables") or [])
        free = [q for q in matched.get("queries") or [] if q.get("match") == "none" and mine & set(q.get("tables") or [])]
        if free:
            unlocated = {"shapes": len(free), "read_bytes": sum(int(q.get("read_bytes") or 0) for q in free)}
        likely = int(((matched.get("sites") or {}).get(site.get("id")) or {}).get("match") == "likely")
    reason, ev = blockers_mod.assembled_reason(site, sql_cut=sql_cut, pulled=pulled, gate=gate, window_hours=matched.get("window_hours"),
                                               unlocated=unlocated, likely=likely)
    named = [t for t in (site or {}).get("tables") or [] if t and "«" not in t]
    if reason == "assembled_not_seen" and facts and named:
        from .rank import _catalog_table
        try:
            real = facts.tables(engine)
        except Exception:
            real = {}
        if real:
            known = sum(1 for t in named if _catalog_table(real, t, engine) is not None)
            ev = {**ev, "tables_named": len(named), "tables_in_pull": known}
            if not known:
                ev["next_step"] = "pull_its_database"
    return reason, ev


def _sites_per_query(inventory: dict | None) -> dict[str, int]:
    """Call-site id -> how many non-test call sites run the same SQL (the shortlist keeps one site per distinct SQL)."""
    sites = [s for s in (inventory or {}).get("call_sites") or [] if not s.get("is_test") and s.get("role") != "test"]
    per_hash = Counter(s.get("sql_hash") for s in sites if s.get("sql_hash"))
    return {s["id"]: max(per_hash.get(s.get("sql_hash"), 0), 1) for s in sites if s.get("id")}


def _outcomes(rank: dict, findings: list[dict], rejected: list[dict], inventory: dict | None, site_rows: dict, settings: dict,
              window_hours) -> dict:
    """Every ranked query in exactly one state, and the roll-up.

    The ranked queries are the shortlist the agent was shown. One in a batch that did not finish is `not_judged`
    (`agent_failed` or `budget_reached`); one the agent answered for is its finding or its rejection; one it left out
    is `agent_no_answer`. Candidates and rejections that are not on the shortlist (kept from an earlier rank) count too.
    `unanswered` lists the queries that are neither a finding nor a rejection, with their state."""
    per_site = _sites_per_query(inventory)
    listed = {s["id"]: s for s in rank.get("shortlist") or []}
    batches = rank.get("batches")
    done = {b["index"] for b in batches or [] if b.get("status") == "done"} if batches is not None else None
    why = {b["index"]: ("budget_reached" if b.get("reason") == "budget" else "agent_failed") for b in batches or [] if b.get("status") != "done"}
    queries, seen = [], set()

    def load_bytes(qid: str):
        row = site_rows.get(qid) or {}
        return int(row.get("read_bytes") or 0) if row.get("match") in ("exact", "template", "tag") else None

    for f in findings:
        seen.add(f["id"])
        load = load_bytes(f["id"])
        if f.get("observed"):       # one shape of the site: its own bytes; a statement located as a piece carries no cost of a site
            load = int(f["observed"].get("read_bytes") or 0) if f["observed"].get("located") in ("exact", "template", "tag") else None
        queries.append({"id": f["id"], "finding": f["finding"], "outcome": f["outcome"], "load_read_bytes": load, "sql_from": f.get("sql_from"),
                        "sites": per_site.get(f["id"]) or int((f.get("site") or {}).get("same_sql_sites") or 1),
                        "sandbox_read_bytes": (f.get("scan") or {}).get("read_bytes") or 0})
    for r in rejected:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        queries.append({"id": r["id"], "finding": None, "outcome": r["outcome"], "load_read_bytes": load_bytes(r["id"]),
                        "sites": per_site.get(r["id"], 1)})
    unanswered = []
    for qid, s in listed.items():
        if qid in seen:
            continue
        seen.add(qid)
        reason = why.get(s.get("batch")) if done is not None and s.get("batch") not in done else "agent_no_answer"
        o = blockers_mod.outcome("not_judged", reason or "agent_no_answer", "run")
        unanswered.append({"id": qid, "file": s.get("file", ""), "line": s.get("line", 0), **o})
        queries.append({"id": qid, "finding": None, "outcome": o, "load_read_bytes": load_bytes(qid), "sites": per_site.get(qid, 1)})
    _part_of(queries, rejected)
    return {**blockers_mod.rollup(queries, settings, window_hours), "unanswered": unanswered}


PART_OF = re.compile(r"\bpart of\s+([A-Za-z0-9_-]+)", re.I)


def _part_of(queries: list[dict], rejected: list[dict]) -> None:
    """A piece the agent rejected as `duplicate` of a longer statement it named (`part of <id>`, assemble.FOCUS_TEXT)
    is judged with that statement: nothing to gain apart from it when the statement was judged, could not be judged when
    the statement could not (its reason, with `part_of`). Changes the outcomes in place."""
    by_ref = {}
    for q in queries:
        by_ref[q["id"]] = q
        if q.get("finding"):
            by_ref[q["finding"]] = q
    for r in rejected:
        o = r.get("outcome") or {}
        if (o.get("evidence") or {}).get("agent_code") != "duplicate":
            continue
        m = PART_OF.search(r.get("detail") or "")
        whole = by_ref.get(m.group(1)) if m else None
        if not whole or whole["id"] == r.get("id"):
            continue
        o.setdefault("evidence", {})["part_of"] = whole.get("finding") or whole["id"]
        w = whole.get("outcome") or {}
        if w.get("state") == "not_judged":
            o.update(state="not_judged", reason=w.get("reason"), **{"from": w.get("from") or o.get("from")})


def rows_label(rows, evidence: str) -> str:
    """A table's size as a sentence. "in production" only for a number read from a real database."""
    if not rows:
        return ""
    if evidence == "real catalog":
        return f"{human(rows)} {noun(rows, 'row')} in production (real catalog)"
    return f"about {human(rows)} {noun(rows, 'row')} assumed (the agent's estimate: no database was read)"


REALISM_WORDS = {"sizes": "column sizes from the profile", "content": "text shaped like its content", "physical": "parts and duplicate versions as on a live table",
                 "fit": "fitted to the real workload"}


def describe_data(rank: dict, profile: dict | None, bench: dict | None, database_connected: bool) -> dict:
    """What a run's numbers stand on: {database_connected, rows, generator, realism, label}.

    `rows` is where the table sizes come from: "real catalog", "agent estimate" or "mixed". `generator` is "plain"
    (`--realism none`: random text of a fixed length, nothing shaped), "realistic" (the realism parts in `realism`)
    or "none" when nothing was benchmarked. `label` is the one sentence to print: it never calls generated data
    "shaped like production" when the plain generator made it, nor an estimate a production figure."""
    tables = (profile or {}).get("tables") or []
    real = sum(1 for t in tables if t.get("rows_evidence") == "real catalog")
    rows = "none" if not tables else "real catalog" if real == len(tables) else "mixed" if real else "agent estimate"
    realism = list((bench or {}).get("realism") or [])
    generator = "none" if not bench else "realistic" if realism else "plain"
    if not bench:
        label = "Not benchmarked: static analysis only"
    else:
        made = ("Generated data from the plain generator (--realism none): values have the profiled distributions, text is random "
                "characters of one length, nothing is shaped like real payloads") if not realism else (
            "Generated data (" + ", ".join(REALISM_WORDS.get(x, x) for x in realism if x != "fit" or database_connected) + ")")
        sizes = {"real catalog": "table sizes read from the real database catalog",
                 "mixed": f"table sizes read from the real database catalog for {real} of {len(tables)} tables, the agent's estimates for the rest",
                 "agent estimate": "table sizes and value distributions are the agent's estimates: no database was connected",
                 "none": "no data profile"}[rows]
        label = f"{made}; {sizes}"
    return {"database_connected": database_connected, "rows": rows, "generator": generator, "realism": realism, "label": label}


def status_label(f: dict) -> str:
    """The status as shown: a finding whose tables were not built is "Couldn't test", not a failed test."""
    if f.get("not_benchmarked"):
        return "Couldn't test"
    if f["status"] == "verified" and (f.get("review") or {}).get("verdict") not in (None, "proven") or (f.get("outcome") or {}).get("reason") == "measured_not_reviewed":
        return (reason_label(f["outcome"]) if f["outcome"].get("reason") in REASON_LABEL else "") or fixgroups.PROOF_WORDS.get(fixgroups.proof_state(f), "Not confirmed")
    if f["status"] == "verified" and fixgroups.proof_state(f) in ("index", "trade_off", "write_cost_unknown", "negligible", "already_indexed", "same_fix", "rare_path"):
        # read less in the sandbox, but not a proven fix: said as the finding's outcome says it (a trade-off names its cost)
        st = fixgroups.proof_state(f)
        return fixgroups.trade_off_words(f.get("outcome")) if st == "trade_off" else fixgroups.PROOF_WORDS[st]
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if f["status"] == "unverified" and o.get("state") in ("nothing_to_gain", "not_judged", "blocked"):
        # what the finding's outcome says (the label its Outcome section shows), not "Not verified": a write at its floor,
        # set aside, is "Nothing to fix"
        return STATE_LABEL.get(fixgroups.display_state(o), STATUS_LABEL[f["status"]])
    return STATUS_LABEL[f["status"]]


MEASUREMENT_RESOURCES = ("cpu_ms", "cpu_user_ms", "cpu_system_ms", "cpu_kind", "io_wait_ms", "threads", "result_bytes", "spill_bytes",
                         "memory_kind", "noisy", "vm_steps")


def _slim(m: dict | None) -> dict | None:
    if not m:
        return None
    out = {k: m.get(k) for k in ("ok", "error", "read_rows", "read_bytes", "result_rows", "memory_bytes", "duration_ms",
                                 "selected_marks", "total_marks", "explain")}
    # the resource profile of the run (engines.base.Measurement), only where it was measured: an older bench has none
    out.update({k: m[k] for k in MEASUREMENT_RESOURCES if m.get(k) is not None})
    if isinstance(m.get("runs_detail"), dict):
        out["runs_detail"] = {k: [x if isinstance(x, (int, float)) and not isinstance(x, bool) else None for x in (m["runs_detail"].get(k) or [])][:50]
                              for k in ("cpu_ms", "memory_bytes", "duration_ms")}
    out.update({k: m[k] for k in PG_FIELDS if k in m})
    if m.get("ok"):
        out.update(_ratio_pair(m))
    return out


def _ratio_pair(m: dict) -> dict:
    """The two read-against-returned ratios of one sandbox measurement."""
    r = ratios(m.get("read_rows"), m.get("read_bytes"), m.get("result_rows"))
    return {"rows_read_per_row_returned": r["rows_read_per_row_returned"], "bytes_read_per_row_read": r["bytes_read_per_row_read"]}


PG_FIELDS = ("shared_hit_blocks", "shared_read_blocks", "temp_blocks", "rows_removed", "planning_ms", "execution_ms", "node_types", "scans",
             # SQLite (engines/sqlite.py)
             "pages", "page_size", "full_scan_rows", "vm_steps", "sorts", "autoindexes", "repeatable")


# ---- HTML ---------------------------------------------------------------

def human(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def human_bytes(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:.0f} B"


def e(text) -> str:
    return html.escape(str(text if text is not None else ""))




CSS = """
:root{--bg:#fbfbfa;--panel:#fff;--ink:#1c1d1f;--muted:#6b6f76;--line:#e4e4e1;--accent:#2f5fd0;--good:#1a7f4b;--bad:#b3261e;--warn:#9a6700;--code:#f4f4f1;
--good-bg:#e3f4ea;--bad-bg:#fbe6e4;--warn-bg:#fbf0d3;--track:#ecece8;--base:#9aa0a8}
@media (prefers-color-scheme:dark){:root{--bg:#131416;--panel:#1b1c1f;--ink:#e8e8e6;--muted:#9a9ea6;--line:#2c2e33;--accent:#8fb0ff;--good:#5fd39a;--bad:#ff8a80;--warn:#e3b341;--code:#222428;
--good-bg:#16301f;--bad-bg:#3a1c1a;--warn-bg:#33290f;--track:#26282c;--base:#6b7079}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}
main{max-width:1060px;margin:0 auto;padding:32px 16px 80px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 12px}h3{font-size:16px;margin:0}
h4{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:18px 0 8px;font-weight:600}
.sub{color:var(--muted);margin:0 0 20px}.muted{color:var(--muted)}.mono,code,pre{font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:18px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px;color:var(--muted);font-size:13px}.card b{display:block;font-size:22px;color:var(--ink)}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden;font-size:14px}
th,td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:middle}th{font-weight:600;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}tr:last-child td{border-bottom:0}
.wrap{overflow-x:auto}
.finding{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:16px 0}
.finding>header,.variant>header{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tag{font-size:12px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);white-space:nowrap;display:inline-block}
.verified,.win,.used,.partition{color:var(--good);border-color:var(--good);background:var(--good-bg)}
.rejected,.failed,.none{color:var(--bad);border-color:var(--bad);background:var(--bad-bg)}
.unverified,.no_change,.mixed,.slower,.untested,.skipped{color:var(--warn);border-color:var(--warn);background:var(--warn-bg)}
.sev{display:inline-flex;gap:3px;align-items:center;font-size:12px;color:var(--muted)}.sev i{width:8px;height:8px;border-radius:50%;background:var(--track)}.sev i.on{background:var(--bad)}
.flow{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.node{border:1px solid var(--line);border-radius:6px;padding:4px 9px;background:var(--bg);max-width:100%;overflow-wrap:anywhere}
.node small{display:block;color:var(--muted);font:11px/1.3 ui-monospace,Menlo,monospace}.node.entry{border-color:var(--accent)}.node.table{border-style:dashed}
.node .k{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--accent);margin-right:6px}
.arrow{color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.keyrow{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:6px 0}
.keyrow>span.lbl{font-size:12px;color:var(--muted);min-width:78px}
.key{border:1px solid var(--line);border-radius:6px;padding:3px 8px;background:var(--bg);overflow-wrap:anywhere}
.key b{font:600 11px/1 ui-monospace,Menlo,monospace;color:var(--muted);margin-right:6px}
.key.used,.key.partition{border-color:var(--good);background:var(--good-bg)}.key.skipped{border-color:var(--warn);background:var(--warn-bg)}.key.none{border-color:var(--bad);background:var(--bad-bg)}
.key.new{border-color:var(--accent)}
.key em{font-style:normal;font-size:11px;color:var(--muted);margin-left:6px}
.cause{border:1px solid var(--line);border-left:3px solid var(--bad);border-radius:6px;padding:6px 10px;background:var(--bg);max-width:100%}
.cause b{font-size:13.5px}.cause small{display:block;color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.bars{display:grid;grid-template-columns:minmax(84px,auto) 1fr minmax(96px,auto);gap:5px 10px;align-items:center;font-size:13px}
.bars .v{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.bars .l{color:var(--muted)}
.track{background:var(--track);border-radius:4px;height:14px;overflow:hidden}.fill{height:100%;border-radius:4px;background:var(--base);min-width:2px}
.fill.win{background:var(--good)}.fill.bad{background:var(--bad)}.fill.warn{background:var(--warn)}.fill.read{background:var(--bad)}.fill.out{background:var(--accent)}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:4px 28px}
pre{background:var(--code);border-radius:6px;padding:10px 12px;overflow-x:auto;white-space:pre-wrap;word-break:break-word;margin:8px 0}
details{margin:8px 0}summary{cursor:pointer;color:var(--accent);font-size:13.5px}
.variant{border-top:1px solid var(--line);margin-top:18px;padding-top:16px}
.mini{display:inline-block;vertical-align:middle;width:70px;margin-right:8px}
a{color:var(--accent);white-space:nowrap}table .mono{overflow-wrap:anywhere}
.stack{display:flex;height:18px;border-radius:4px;overflow:hidden;background:var(--track);margin:8px 0}.stack i{display:block;height:100%;min-width:2px}
.st-fixed{background:var(--good)}.st-index{background:var(--accent)}.tag.index{color:var(--accent);border-color:var(--accent)}.st-blocked{background:var(--bad)}.st-not_judged{background:var(--warn)}.st-nothing_to_gain{background:var(--base)}
.tag.fixed{color:var(--good);border-color:var(--good);background:var(--good-bg)}.tag.blocked{color:var(--bad);border-color:var(--bad);background:var(--bad-bg)}
.tag.not_judged{color:var(--warn);border-color:var(--warn);background:var(--warn-bg)}.tag.nothing_to_gain{color:var(--muted)}
.cause.no-evidence{border-left-color:var(--base)}
/* nothing wider than the page (1054 px and up): long paths, SQL and labels wrap; grid and flex children may shrink */
th,td{overflow-wrap:anywhere}td a,.tag{white-space:normal;max-width:100%}.cards>*,.grid2>*,.bars>*,main>*{min-width:0}.keyrow>*{max-width:100%;overflow-wrap:anywhere}
"""


def tag(text, cls="") -> str:
    return f"<span class='tag {e(cls)}'>{e(text)}</span>"


def pct(part, whole) -> float:
    return 100.0 * float(part or 0) / float(whole) if whole else 0.0


def bar(label, part, whole, value, cls="") -> str:
    return (f"<span class=l>{e(label)}</span><div class=track><div class='fill {e(cls)}' style='width:{min(pct(part, whole), 100):.1f}%'></div></div>"
            f"<span class=v>{e(value)}</span>")


def _severity(level: str) -> str:
    n = {"high": 3, "medium": 2, "low": 1}.get(level, 0)
    return f"<span class=sev title='severity'>{''.join('<i class=on></i>' if i < n else '<i></i>' for i in range(3))} {e(level)}</span>"


def origin_label(origin: dict) -> str:
    eps = origin.get("entry_points") or []
    if not eps:
        return f"{origin.get('role', 'unknown')} code"
    return f"{eps[0]['kind']} {eps[0]['name']}" + (f" +{len(eps) - 1}" if len(eps) > 1 else "")


def _where(file, line) -> str:
    return f"<small>{e(str(file).split('/')[-1])}:{e(line)}</small>" if file else ""


def _flow_html(f: dict) -> str:
    """Entry point -> call chain -> the function with the query -> tables, as one strip."""
    origin, site = f["origin"], f["site"]
    arrow = "<span class=arrow>→</span>"
    nodes = []
    eps = origin.get("entry_points") or []
    if eps:
        p = eps[0]
        more = f" <span class=muted>+{len(eps) - 1}</span>" if len(eps) > 1 else ""
        nodes.append(f"<div class='node entry'><span class=k>{e(p.get('kind'))}</span><span class=mono>{e(p.get('name'))}</span>{more}{_where(p.get('file'), p.get('line'))}</div>")
    else:
        nodes.append(f"<div class='node entry'><span class=k>{e(origin.get('role', 'unknown'))}</span>no entry point found</div>")
    for step in origin.get("path") or []:
        if step.get("symbol") == site.get("symbol") and step.get("line") == site.get("line"):
            continue
        nodes.append(f"<div class=node><span class=mono>{e(step.get('symbol'))}</span>{_where(step.get('file'), step.get('line'))}</div>")
    nodes.append(f"<div class=node><span class=mono>{e(site.get('symbol') or 'module')}</span>{_where(site['file'], site['line'])}</div>")
    nodes.append("".join(f"<div class='node table'><span class=k>table</span><span class=mono>{e(t)}</span></div>" for t in f["tables"]))
    chips = [tag(c) for c in frequency_chips(origin.get("frequency"))]
    chips.append(tag(f"{origin.get('role', 'unknown')} code"))
    chips.append(tag("call path checked by the agent", "verified") if origin.get("verified") else tag("static guess", "unverified"))
    if site.get("same_sql_sites", 1) > 1:
        chips.append(tag(f"same SQL at {site['same_sql_sites'] - 1} other site(s)"))
    return f"<div class=flow>{arrow.join(nodes)}</div><div class=chips>{''.join(chips)}</div>"


OP_SIGN = {"eq": "=", "in": "IN", "range": "range", "like": "LIKE", "other": "f(x)", "join": "join key", "contains": "@>", "fts": "@@"}
KEY_WORD = {"used": "uses the key", "partition": "prunes partitions", "skipped": "in key, not reachable", "none": "not in key"}


def _key_boxes(order_by: list[str], state: dict[str, str] | None = None, cls: str = "") -> str:
    if not order_by:
        return "<span class=muted>no sorting key</span>"
    out = []
    for i, part in enumerate(order_by, start=1):
        hit = next((s for col, s in (state or {}).items() if col in part), "")
        out.append(f"<span class='key mono {e(hit)} {e(cls)}'><b>{i}</b>{e(part)}</span>")
    return "".join(out)


INDEX_WORD = {"used": "can narrow the scan", "sort": "returns rows in ORDER BY order", "unused": "not usable by this query"}
PG_KEY_WORD = {"used": "served by an index", "partition": "prunes partitions", "skipped": "in an index, not reachable", "none": "in no index"}


def _indexes_html(a: dict) -> str:
    """Postgres: one row of numbered boxes per index, the columns this query can use in green."""
    rows = []
    for ix in a.get("indexes") or []:
        boxes = "".join(
            f"<span class='key mono {'used' if i < ix['used_columns'] else ''}'><b>{i + 1}</b>{e(col)}</span>" for i, col in enumerate(ix["columns"]))
        extra = "".join(f"<span class='key mono'><b>+</b>{e(col)}</span>" for col in ix.get("include") or [])
        notes = [tag("primary key") if ix.get("primary") else (tag("unique") if ix.get("unique") else "")]
        if ix.get("method") and ix["method"] != "btree":
            notes.append(tag(ix["method"]))
        if ix.get("where"):
            notes.append(tag(f"WHERE {ix['where']}"[:80]))
        cls = {"used": "used", "sort": "partition", "unused": "skipped"}[ix["state"]]
        notes.append(tag(INDEX_WORD[ix["state"]], cls))
        rows.append(f"<div class=keyrow><span class=lbl title='{e(ix['name'])}'>index</span><span class=mono>{e(ix['name'])}</span>{boxes}{extra}{''.join(notes)}</div>")
    return "".join(rows) or "<div class=keyrow><span class=lbl>indexes</span><span class=muted>none</span></div>"


def _access_html(a: dict) -> str:
    if a.get("indexes") is not None:
        badges = [tag(f"PARTITION BY {a['partition_by']}")] if a.get("partition_by") else []
        if a.get("rows_estimate"):
            badges.append(_rows_badge(a))
        filters = "".join(
            f"<span class='key mono {e(x['key'])}'>{e(x['column'])}<em>{e(OP_SIGN.get(x['op'], x['op']))} · {e(PG_KEY_WORD.get(x['key'], x['key']))}</em></span>"
            for x in a["filters"]) or "<span class=muted>no filter on this table</span>"
        sort = "".join(f"<span class='key mono'>{e(s['column'])}{' DESC' if s.get('desc') else ''}</span>" for s in a.get("sort") or [])
        return (f"<div class=keyrow><span class=lbl>table</span><span class=mono><b>{e(a['table'])}</b></span>{''.join(badges)}</div>"
                + _indexes_html(a) + f"<div class=keyrow><span class=lbl>query filters</span>{filters}</div>"
                + (f"<div class=keyrow><span class=lbl>order by</span>{sort}</div>" if sort else ""))
    state = {x["column"]: x["key"] for x in a["filters"]}
    badges = [tag(a["engine"])] if a.get("engine") else []
    if a.get("partition_by"):
        badges.append(tag(f"PARTITION BY {a['partition_by']}"))
    else:
        badges.append(tag("not partitioned"))
    if a.get("rows_estimate"):
        badges.append(_rows_badge(a))
    filters = "".join(
        f"<span class='key mono {e(x['key'])}'>{e(x['column'])}<em>{e(OP_SIGN.get(x['op'], x['op']))} · {e(KEY_WORD.get(x['key'], x['key']))}</em></span>"
        for x in a["filters"]) or "<span class=muted>no filter on this table</span>"
    return (f"<div class=keyrow><span class=lbl>table</span><span class=mono><b>{e(a['table'])}</b></span>{''.join(badges)}</div>"
            f"<div class=keyrow><span class=lbl>sorted by</span>{_key_boxes(a['order_by'], state)}</div>"
            f"<div class=keyrow><span class=lbl>query filters</span>{filters}</div>")


def _causes_html(causes: list[dict]) -> str:
    return "".join(
        f"<div class=cause><b>{e(CAUSE_LABEL.get(c.get('code'), c.get('code')))}</b>"
        f"{' <code>' + e(c['column']) + '</code>' if c.get('column') else ''}<small>{e(c.get('detail'))}</small></div>" for c in causes)


def _scan_html(scan: dict | None) -> str:
    if not scan or not scan.get("table_rows"):
        return ""
    whole = max(scan["table_rows"], scan.get("read_rows") or 0)
    marks = f" · {scan['selected_marks']}/{scan['total_marks']} marks" if scan.get("total_marks") else ""
    if scan.get("nodes") is not None:
        marks = f" · {plural(scan.get('buffers', 0), 'buffer')}"
    nodes = "".join(
        tag(f"{n['node']}{' using ' + n['index'] if n.get('index') else ''} on {n['relation']}: {human(n['rows'])} {noun(n['rows'], 'row')} fetched"
            + (f", {human(n['removed'])} thrown away" if n.get("removed") else "") + (f", x{n['loops']}" if n.get("loops", 1) > 1 else ""),
            "none" if n["node"] == "Seq Scan" else "") for n in scan.get("nodes") or [] if n.get("loops"))
    return ("<h4>What one run reads (sandbox, largest scale)</h4>" + (f"<div class=chips>{nodes}</div>" if nodes else "") + "<div class=bars>"
            + bar("rows in table", whole, whole, human(scan["table_rows"]))
            + bar("rows read", scan.get("read_rows"), whole, f"{human(scan.get('read_rows'))} · {human_bytes(scan.get('read_bytes'))}{marks}", "read")
            + bar("rows returned", scan.get("result_rows"), whole, human(scan.get("result_rows")), "out") + "</div>")


def _measure_table(v: dict) -> str:
    rows = []
    for s in v["scales"]:
        b, m = s["baseline"], s["variant"]
        if not m or not m.get("ok"):
            rows.append(f"<tr><td class=num>{human(s['rows'])}</td><td colspan=6>{e((m or {}).get('error') or v['reason'])}</td></tr>")
            continue
        rows.append(
            f"<tr><td class=num>{human(s['rows'])}</td>"
            f"<td class=num>{human(b['read_rows'])} → {human(m['read_rows'])}</td>"
            f"<td class=num>{human_bytes(b['read_bytes'])} → {human_bytes(m['read_bytes'])}</td>"
            + (f"<td class=num>{', '.join(b['node_types']) or '-'} → {', '.join(m.get('node_types') or []) or '-'}</td>" if "node_types" in b else
               f"<td class=num>{b['selected_marks']}/{b['total_marks']} → {m['selected_marks']}/{m['total_marks']}</td>") +
            f"<td class=num>{human_bytes(b['memory_bytes'])} → {human_bytes(m['memory_bytes'])}</td>"
            f"<td class=num>{b['duration_ms']:.0f} → {m['duration_ms']:.0f} ms</td>"
            f"<td>{tag(s['verdict'].replace('_', ' '), s['verdict'])}</td></tr>")
    if not rows:
        return ""
    return ("<details><summary>All measurements</summary><div class=wrap><table><tr><th class=num>Table rows</th><th class=num>Rows read</th><th class=num>Bytes read</th>"
            + ("<th class=num>Scan nodes</th>" if any("node_types" in s["baseline"] for s in v["scales"]) else "<th class=num>Marks</th>") + "<th class=num>Peak memory</th><th class=num>Time (laptop)</th><th>Result</th></tr>"
            + "".join(rows) + "</table></div></details>")


def _fill_class(verdict: str) -> str:
    return {"win": "win", "slower": "bad", "rejected": "bad", "failed": "bad"}.get(verdict, "warn")


def _rows_badge(a: dict) -> str:
    """A table's production row count: a fact when it came from the real catalog, an estimate otherwise."""
    if a.get("rows_evidence") == "real catalog":
        return tag(f"{human(a['rows_estimate'])} {noun(a['rows_estimate'], 'row')} in production", "verified")
    return tag(f"~{human(a['rows_estimate'])} {noun(a['rows_estimate'], 'row')} assumed (agent estimate, no database read)")


def _ratio_row(label: str, share: float, value: str, detail: str, cls: str) -> str:
    """One bar of the read-against-returned block: the ratio stands out, the absolutes sit beside it in muted text."""
    return (f"<span class=l>{e(label)}</span><div class=track><div class='fill {e(cls)}' style='width:{min(share, 100):.1f}%'></div></div>"
            f"<span class=v><b>{e(value)}</b> <span class=muted>{e(detail)}</span></span>")


def _ratio_html(f: dict) -> str:
    """Read against returned, as bars on a log scale: production (when measured), the sandbox baseline, and the best variant.

    Two rows of bars and their absolutes. One chip says when the query is an aggregate, where a high first ratio is expected."""
    real = f.get("real") or {}
    best = next((v for v in f.get("variants") or [] if any(s.get("variant") and s["variant"].get("ok") for s in v.get("scales") or [])), None)
    after = next((s for s in reversed(best["scales"]) if s.get("variant") and s["variant"].get("ok")), None) if best else None
    before = after["baseline"] if after else None
    scan = f.get("scan") or {}
    rows = []
    for label, key, unit in (("rows read per row returned", "rows_read_per_row_returned", ""), ("bytes read per row read", "bytes_read_per_row_read", "B")):
        points = []
        if real.get(key) is not None:
            detail = (f"{human(real.get('rows_read_per_run'))} {noun(real.get('rows_read_per_run'), 'row')} → {human(real.get('rows_returned_per_run'))} per run" if not unit
                      else f"{human_bytes(real.get('bytes_read_per_run'))} / {human(real.get('rows_read_per_run'))} {noun(real.get('rows_read_per_run'), 'row')} per run")
            points.append(("production", real[key], detail, "read"))
        base = before or scan
        if base.get(key) is not None:
            detail = (f"{human(base.get('read_rows'))} {noun(base.get('read_rows'), 'row')} → {human(base.get('result_rows'))}" if not unit
                      else f"{human_bytes(base.get('read_bytes'))} / {human(base.get('read_rows'))} {noun(base.get('read_rows'), 'row')}")
            points.append(("sandbox before", base[key], detail, ""))
        if after and after["variant"].get(key) is not None:
            m = after["variant"]
            detail = (f"{human(m.get('read_rows'))} {noun(m.get('read_rows'), 'row')} → {human(m.get('result_rows'))}" if not unit
                      else f"{human_bytes(m.get('read_bytes'))} / {human(m.get('read_rows'))} {noun(m.get('read_rows'), 'row')}")
            points.append(("sandbox after", m[key], detail, _fill_class(after["verdict"])))
        if not points:
            continue
        top = max(math.log10(max(v, 1) + 1) for _, v, _, _ in points) or 1
        value = (lambda v: f"{human(v)}x") if not unit else (lambda v: human_bytes(v))
        rows.append(f"<div><h4>{e(label)}</h4><div class=bars>" + "".join(
            _ratio_row(name, 100 * math.log10(max(v, 1) + 1) / top, value(v), detail, cls) for name, v, detail, cls in points) + "</div></div>")
    if not rows:
        return ""
    shape = real if real.get("aggregate") is not None else (f.get("read_shape") or {})
    chips = tag({"group_by": "aggregate: GROUP BY", "count": "aggregate: count only", "aggregate": "aggregate"}.get(shape.get("aggregate_kind"), "aggregate"),
                "unverified") + tag("few rows out of many is expected") if shape.get("aggregate") else ""
    return f"<h4>Read against returned</h4><div class=grid2>{''.join(rows)}</div>" + (f"<div class=chips>{chips}</div>" if chips else "")


def _share(part, whole, lead: str = "") -> str:
    """'17%' for a share that means something; '' against a zero baseline or beyond ten times it (the figures say it)."""
    if not whole or float(part or 0) / float(whole) > 10:
        return ""
    return f"{lead}{pct(part, whole):.0f}%"


def _before_after(v: dict) -> str:
    done = [s for s in v["scales"] if s["variant"] and s["variant"].get("ok")]
    if not done:
        return f"<div class=chips>{tag(v['reason'][:160] or 'not measured', 'failed')}</div>" if v.get("reason") else ""
    s = done[-1]
    b, m = s["baseline"], s["variant"]
    cls = _fill_class(s["verdict"])
    blocks = []
    pg = "node_types" in b
    for title, key, fmt in (("Rows scanned" if pg else "Rows read", "read_rows", human),
                            ("Buffers touched (x 8 kB)" if pg else "Bytes read", "read_bytes", human_bytes)):
        whole = max(b[key] or 0, m[key] or 0)
        blocks.append(f"<div><h4>{title} at {human(s['rows'])} table rows</h4><div class=bars>"
                      + bar("before", b[key], whole, fmt(b[key]))
                      + bar("after", m[key], whole, f"{fmt(m[key])}{_share(m[key], b[key], ' · ')}", cls) + "</div></div>")
    smaller = "".join(
        tag(f"at {human(x['rows'])} rows: " + (
            f"{_share(x['variant']['read_rows'], x['baseline']['read_rows'])} of rows, "
            f"{_share(x['variant']['read_bytes'], x['baseline']['read_bytes'])} of bytes"
            if _share(x["variant"]["read_rows"], x["baseline"]["read_rows"]) and _share(x["variant"]["read_bytes"], x["baseline"]["read_bytes"])
            else f"{human(x['variant']['read_rows'])} rows and {human_bytes(x['variant']['read_bytes'])} against "
                 f"{human(x['baseline']['read_rows'])} rows and {human_bytes(x['baseline']['read_bytes'])}"), x["verdict"]) for x in done[:-1])
    return f"<div class=grid2>{''.join(blocks)}</div>" + (f"<div class=chips>{smaller}</div>" if smaller else "")


def insert_cost_chips(v: dict) -> list[str]:
    """The write side of a table-level variant beside its read verdict (writecost.py); never part of the verdict."""
    ic = v.get("insert_cost")
    if v.get("kind") not in blockers_mod.TABLE_LEVEL:
        return []
    if not ic:
        return [tag("insert side not measured", "unverified")]
    if not ic.get("measured"):
        return [tag(f"insert side not measured: {str(ic.get('reason') or '').replace('_', ' ')}", "unverified")]
    cls = "verified" if ic.get("within") else "failed"
    out = [tag(f"inserts x{ic['insert_time_ratio']:g} time" if ic.get("insert_time_ratio") is not None else "inserts: time not measured", cls)]
    if ic.get("storage_ratio") is not None:
        out.append(tag(f"storage x{ic['storage_ratio']:g}", cls))
    if ic.get("written_bytes_ratio") is not None:
        out.append(tag(f"bytes written x{ic['written_bytes_ratio']:g}"))
    if ic.get("rows"):
        out.append(tag(f"{human(ic['rows'])} rows in {ic.get('blocks')} inserts, each side"))
    return out


def _variant_html(v: dict, f: dict) -> str:
    chips = [tag(f"delivered as {v['delivery']}")] + [tag(TRADEOFF_LABEL.get(x, x)) for x in v.get("tradeoffs") or []]
    if v.get("storage_delta_bytes", 0) > 0:
        chips.append(tag(f"+{human_bytes(v['storage_delta_bytes'])} storage in the sandbox"))
    chips += [tag(n, "unverified") for n in v.get("setup_notes") or []]
    chips += insert_cost_chips(v)
    if v.get("scenario"):
        chips.append(tag(f"scenario rule: {str(v.get('change') or v.get('rule') or '').replace('_', ' ')}"))
    if v.get("compared"):
        match = v.get("results_match")
        if match is None and "results_match" in v:
            # sameness was not decided: by design, or because nothing could be compared. Never "same results".
            chips.append(tag(v["compared"] if v["compared"].startswith("not compared") else "sameness not shown: " + v["compared"],
                             "" if not v.get("same_results", True) else "unverified"))
        else:
            ok = v["verdict"] not in ("rejected", "failed") if match is None else bool(match)
            chips.append(tag(("same results: " if ok else "results differ: ") + v["compared"],
                             "verified" if ok and v.get("same_results", True) else ("rejected" if not ok else "")))
    key = ""
    if v.get("new_order_by"):
        old = next((a for a in f.get("access") or [] if a["order_by"]), None)
        state = {x["column"]: "used" for a in f.get("access") or [] for x in a["filters"] if x["op"] != "other"}
        label = {"projection": "projection key", "index": "new index"}.get(v["kind"], "new key")
        key = ((f"<div class=keyrow><span class=lbl>current key</span>{_key_boxes(old['order_by'])}</div>" if old else "")
               + f"<div class=keyrow><span class=lbl>{label}</span>{_key_boxes(v['new_order_by'], state, 'new')}</div>")
    setup = "".join(f"<pre>{e(s)}</pre>" for s in v.get("setup_sql") or [])
    explain = ""
    last = v["scales"][-1] if v["scales"] else None
    if last and last["variant"] and last["variant"].get("explain"):
        explain = (f"<details><summary>Plans ({'EXPLAIN ANALYZE, BUFFERS' if 'node_types' in last['baseline'] else 'EXPLAIN indexes = 1'})</summary><b>Before</b><pre>{e(last['baseline']['explain'])}</pre>"
                   f"<b>After</b><pre>{e(last['variant']['explain'])}</pre></details>")
    return (
        f"<div class=variant><header>{tag(v['verdict'].replace('_', ' '), v['verdict'])}<h3>{e(v['change'])}</h3>"
        f"<span class=muted>{e(v['kind'].replace('_', ' '))}</span></header>"
        f"<div class=chips>{''.join(chips)}</div>{key}{_before_after(v)}{_measure_table(v)}"
        + (f"<details><summary>Setup statements</summary>{setup}</details>" if setup else "")
        + (f"<details><summary>Query for this variant</summary><pre>{e(v['sql'])}</pre></details>" if v["sql"].strip() else "")
        + explain + "</div>")


FIDELITY_CLASS = {"close": "verified", "near": "unverified", "off": "failed"}
FIDELITY_LABEL = {"close": "sandbox reads like production (within x1.5)", "near": "sandbox near production (within x3)",
                  "off": "sandbox reads unlike production", "unchecked": "not compared with production"}


def _times(r) -> str:
    if r is None:
        return "-"
    if r == 0 or r == float("inf"):
        return "x0" if r == 0 else "far more"
    return f"x{r:.2g}" if r >= 1 else f"1/{1 / r:.2g}"


def _large_tenant_variant(largest: dict | None, i: int) -> dict:
    """The variant's verdict for the large tenant (tenantcurve.py), under `large_tenant`, or nothing."""
    got = next((x for x in ((largest or {}).get("large_tenant") or {}).get("variants") or [] if x.get("index") == i), None)
    return {"large_tenant": {k: got[k] for k in ("verdict", "reason", "results_match", "label") if k in got}} if got else {}


def _large_tenant_html(f: dict) -> str:
    """One line: the curve while one tenant owns more rows, and any fix worth it for large tenants only."""
    from . import tenantcurve, winrules
    lt = f.get("large_tenant") or {}
    if not lt.get("measured"):
        return ""
    labels = [f"variant {v.get('kind', '')}: {v['large_tenant']['label']}" for v in f.get("variants") or []
              if (v.get("large_tenant") or {}).get("label")]
    labels += [f"index {a.get('name') or a.get('id')}: {a['label']}" for a in lt.get("advisor") or [] if a.get("label")]
    chips = tag(tenantcurve.line(lt), "unverified" if (lt.get("growth") or {}).get("shape") in ("linear", "faster than linear") else "")
    chips += "".join(tag(x, "" if winrules.LARGE_TENANT_ONLY in x else "unverified") for x in labels)
    return f"<div class=chips>{chips}</div>"


def _large_tenant_run_html(data: dict, findings: list[dict]) -> str:
    """The run's large-tenant line (one line; the columns weighed on demand)."""
    from . import tenantcurve
    text, detail = tenantcurve.summary(data.get("large_tenant"), findings)
    if not text:
        return ""
    more = f"<details><summary>details</summary><div class=chips>{''.join(tag(x) for x in detail)}</div></details>" if detail else ""
    return f"<div class=chips>{tag(text)}</div>{more}"


def _fidelity_html(f: dict) -> str:
    """One line: does the sandbox baseline read what production reads per run."""
    fid = f.get("fidelity") or {}
    if not fid.get("ratios"):
        return ""
    names = {"rows_read": "rows read", "bytes_read": "bytes read", "rows_returned": "rows returned", "selected_parts": "parts selected",
             "selected_marks": "marks selected"}
    chips = tag(FIDELITY_LABEL.get(fid["grade"], fid["grade"]), FIDELITY_CLASS.get(fid["grade"], ""))
    chips += "".join(tag(f"{names.get(k, k)} {_times(v)} of production") for k, v in fid["ratios"].items() if v is not None)
    # a target of zero is no ratio: what the sandbox did beside production's nothing (fidelity.check)
    chips += "".join(tag(f"{names.get(k, k)}: none in production's typical run, "
                         f"{(human_bytes if k == 'bytes_read' else human)(z.get('sandbox') or 0)} in the sandbox",
                         "" if not z.get("sandbox") else "unverified") for k, z in (fid.get("zero_targets") or {}).items())
    if fid.get("scale_bound"):
        chips += tag("production reads more rows a run than the sandbox table holds: rows read can not match at this scale", "unverified")
    if fid.get("graded_against") == "median":
        chips += tag("graded against production's median run")
        sp = fid.get("spread") or {}
        if sp.get("bytes_read"):
            p50, p90, p99 = sp["bytes_read"]
            chips += tag(f"production bytes read per run: median {human_bytes(p50)}, 90% under {human_bytes(p90)}, 99% under {human_bytes(p99)}"
                         + (" (approximate)" if sp.get("method") == "tdigest" else ""))
        if sp.get("of_executions") is not None and sp["of_executions"] < 1:
            chips += tag(f"the spread is that of the heaviest of several matched shapes ({sp['of_executions']:.0%} of the runs)", "unverified")
        mean = (fid.get("ratios_to_mean") or {}).get("bytes_read")
        if mean is not None:
            chips += tag(f"against the mean run: bytes read {_times(mean)}")
    elif fid.get("mean_hides_spread"):
        chips += tag(f"production's heaviest run read {fid['production_spread']:,.0f}x its mean run: the mean mixes light and heavy runs", "unverified")
    for key, what in (("no_result_share", "return nothing"), ("no_read_share", "read nothing")):
        if fid.get(key):
            chips += tag(f"{fid[key]:.0%} of production's runs {what}")
    heavy = fid.get("heavy") or {}
    if heavy.get("built") and heavy.get("ratios"):
        chips += tag("heavy run (production's 99th percentile): " + ", ".join(
            f"{names.get(k, k)} {_times(v)}" for k, v in heavy["ratios"].items() if v is not None), FIDELITY_CLASS.get(heavy.get("grade"), ""))
    elif heavy.get("built") is False and heavy.get("reason"):
        chips += tag(f"no heavy run: {heavy['reason']}")
    chosen = (fid.get("selected") or {}).get("ratios") or {}
    if chosen.get("parts") is not None:
        s, p = fid["selected"]["sandbox"], fid["selected"]["production"]
        chips += tag(f"parts selected {s['parts']:,} against {p['parts']:,.1f} a run in production; marks {s['marks']:,} against {p['marks']:,.1f}"
                     + ("" if fid["selected"].get("graded", True) else " (not graded: " + str(fid["selected"].get("not_graded") or "") + ")"))
    return f"<h4>Sandbox against production, per run</h4><div class=chips>{chips}</div>"


def _sizes_cell(t: dict) -> str:
    """Where a profiled table's column sizes came from, and the row width they add up to."""
    from . import sizes as sizes_mod
    sized = [c for c in t.get("columns") or [] if sizes_mod.mean_bytes(c)]
    if not sized:
        return tag("no sizes stated: generator defaults")
    real = sum(1 for c in sized if str(c.get("size_evidence") or "").startswith("real catalog"))
    aged = sum(1 for c in sized if c.get("size_evidence") == sizes_mod.REAL_PARTITIONS)
    width = sum(sizes_mod.mean_bytes(c) or 0 for c in sized)
    return (tag(f"about {human_bytes(width)} a row") + (tag(f"{real} column sizes from the real catalog", "verified") if real else "")
            + (tag(f"{aged} of them by the age of the row, from the real partitions", "verified") if aged else "")
            + (tag(f"{len(sized) - real} estimated by the agent") if len(sized) - real else ""))


def _table_fidelity(t: dict) -> str:
    fid = t.get("fidelity") or {}
    if not fid.get("ratios"):
        return ""
    names = {"row_bytes": "row width", "compression": "compression"}
    return tag("real table: " + ", ".join(f"{names.get(k, k)} {_times(v)}" for k, v in fid["ratios"].items() if v is not None),
               FIDELITY_CLASS.get(fid.get("grade"), "")) + _layout_tag(t)


def _layout_tag(t: dict) -> str:
    """Parts per partition as built against the real layout, when the pull had it."""
    lay = t.get("part_layout") or {}
    if not lay:
        return ""
    timed = (tag(f"each part holds one range of {lay['time_column']} (part size ratio {lay.get('part_size_ratio', 0):g}, "
                 f"{lay.get('part_size_basis') or 'default'})") if lay.get("parts_hold") == "time ranges" else "")
    if lay.get("basis") != "real parts per partition, by age":
        return timed
    return tag(f"parts by the partition's age, from the real layout: {lay['newest_parts']} in the newest partition "
               f"({lay.get('real_newest_parts') or 0:g} in the real one), {lay['oldest_parts']} in the oldest", "verified") + timed


STATE_LABEL = fixgroups.STATE_LABEL        # the words a person reads, kept in one place (fixgroups.py)


def reason_label(o: dict) -> str:
    """The reason as a person reads it; a measured fix the money did not reach says so ("...: budget")."""
    text = REASON_LABEL.get(o.get("reason"), o.get("reason") or "")
    why = (o.get("evidence") or {}).get("why") if isinstance(o.get("evidence"), dict) else None
    return f"{text}: budget" if o.get("reason") == "measured_not_reviewed" and why in ("budget_reached", "budget") else text
# A state after a count, lowercase: (one, many) (the console has the same table and helper).
STATE_COUNT_WORDS = fixgroups.STATE_COUNT_WORDS
state_count = fixgroups.state_count
plural, noun = fixgroups.plural, fixgroups.noun

REASON_LABEL = {
    "verified": "a variant reads less, same results",
    "index_suggestion": "an added index reads faster, same results; costs write time and storage",
    "no_variant_reads_less": "no variant reads meaningfully less", "fix_changes_results": "only a fix that changes the results reads less",
    "fix_results_differ": "a fix returned different results", "no_variant_proposed": "no variant was proposed",
    "fix_not_asked": "the fix was not asked for yet (budget): a top-up asks it",
    "heavy_by_count": "cheap per run, heavy in total",
    "fix_costs_inserts": "reads less, costs more on every insert (a trade-off)",
    "insert_cost_near_limit": "reads less; insert cost near the limit: the measured spread of the insert time crosses it (a trade-off)",
    "insert_cost_not_measured": "read side verified, insert side not measured",
    "fix_costs_memory": "reads less, holds more memory per run (a trade-off)",
    "fix_costs_cpu": "reads less, uses more CPU per run (a trade-off)",
    "resource_cost_near_limit": "reads less; memory or CPU near the limit: the spread of the runs crosses it (a trade-off)",
    "evidence_only": "the change is outside one statement: evidence only",
    "not_a_candidate": "no runnable statement for it",
    "sql_assembled_at_run_time": "SQL assembled at run time", "other_engine": "SQL for another engine",
    "assembled_needs_pull": "SQL assembled at run time, no database connected", "assembled_not_seen": "SQL assembled at run time, not seen in the query log",
    "assembled_shape_rejected": "production's statement found, could not be made runnable",
    "variants_not_asked": "production's statement measured, no variant asked for yet",
    "join_not_asked": "a join CodeCop flagged, no variant it could prove; no agent asked yet",
    "sql_from_outside_code": "SQL comes from outside the code", "sql_too_long_for_agent": "SQL longer than the agent was shown",
    "agent_no_answer": "examined, the agent returned nothing", "agent_failed": "its agent batch failed",
    "budget_reached": "budget reached before its batch", "bench_not_run": "no benchmark was run",
    "time_budget": "not measured yet: time budget (continue: codecop scan --continue)",
    "sandbox_table_not_loaded": "sandbox could not load a table", "sandbox_could_not_run": "sandbox could not run it",
    "sandbox_lost": "the sandbox was lost before it was measured", "internal_error": "could not be judged: internal error",
    "parameters_match_no_rows": "parameters matched no rows", "sameness_not_shown": "reads less, sameness not shown",
    "sandbox_unlike_production": "sandbox reads unlike production",
    "small_table": "small table (agent)", "already_cheap": "already cheap (agent)", "same_as_another": "same as another candidate",
    "one_off": "one-off script", "cached": "behind a cache", "already_cheap_measured": "already cheap (measured)",
    "rejected_other": "agent gave no code", "no_cheaper_form": "no cheaper form (agent)",
    "negligible_gain": "Low value fix", "already_indexed": "Low value fix: already indexed", "rare_path": "Low value fix: rare path",
    "index_ignores_other_filters": "doubtful: the index ignores the narrowing filter on a joined table",
    "review_not_a_finding": "Not a problem here", "review_fix_not_proven": "Measured, part of it not measured",
    "measured_not_reviewed": "Measured, not reviewed yet", "needs_production_fact": "Needs the real size",
    "engine_not_benchmarkable": "engine not benchmarkable",
    "definition_incomplete": "reads a table or column no table definition has",
    "read_inside_its_window": "it reads inside its own time window: the sandbox's rows all fall in that window, so the whole read is the sandbox's data, not a problem",
    "table_definition_inferred": "the table's definition was inferred from the statements: no problem is claimed on a guessed key; add the definition",
    "baseline_timed_out": "baseline hit the time limit at the largest scale",
    "no_cheaper_same_output": "nothing to gain: no form returns the same rows reading less",
    "depends_on_state_share": "the index walks an order to find rows in a few states: the gain depends on the share of active rows",
    "needs_partial_index_on_states": "the statement walks an order to find its rows in a few states: the fix to try is a partial index on those states",
}
BLOCKER_LABEL = {"key_not_usable": "Filter can't use the key", "join_side_unfiltered": "Joined table read whole",
                 "dedup_read_required": "Deduplicating read (FINAL)", "full_partition_range_read": "Every partition read",
                 "heavy_by_count": "Cheap per run, heavy in total", "no_fix_found": "No table-level cause shown"}
PG_BLOCKER_LABEL = {**BLOCKER_LABEL, "key_not_usable": "No index serves the filter"}
# What to do next, per blockers.NEXT_STEP code
NEXT_STEP_LABEL = {
    "connect_read_only_pull": "Connect a read-only pull (codecop db pull): the statement is then read from the query log",
    "longer_window_or_add_tag": "Pull a longer window, or tag the code that builds it (log_comment codecop:<tag>) so the log ties it here",
    "none_codecop_side": "Nothing for you to do: CodeCop could not make production's statement runnable (the gate's output is shown)",
    "nothing_at_this_site": "Nothing to fix at this site: its statements appear under their own shapes when a pull exists",
    "raise_rank_max_sql_chars": "Raise rank.max_sql_chars in codecop.toml and rank again: the agent was shown only the start",
    "ask_agent_for_variants": "Ask an agent for faster variants of the statement as it ran: codecop rank --observed-variants (paid, estimate shown first)",
    "ask_agent_for_join_variants": "Ask an agent about the join, with CodeCop's facts in the prompt: codecop rank --focus join (paid; --dry-run shows the estimate)",
}


def _state_tag(r: dict) -> str:
    o = r.get("outcome") or {}
    return tag(STATE_LABEL.get(fixgroups.display_state(o), o["state"]), o["state"]) if o.get("state") else ""


def _ratio_chip(name: str, r) -> str:
    return tag(f"{name} {_times(r)}") if r is not None else ""


def _blocker_html(b: dict, engine: str) -> str:
    """One blocker as a cause box: what it is, on which table, and the engine's own counts."""
    read = b.get("read") or {}
    if "granules_total" in read:
        counts = f"{read['granules_read']:,}/{read['granules_total']:,} granules read"
    elif "rows_fetched" in read:
        counts = f"{human(read['rows_fetched'])} of {human(read['table_rows'])} {noun(read['table_rows'], 'row')} fetched · {', '.join(read.get('nodes') or [])}"
    elif "table_rows" in read:
        counts = f"{human(read.get('rows_read'))} of {human(read['table_rows'])} rows read"
    elif "share_of_read_bytes" in read:
        counts = f"{read['share_of_read_bytes']:.1%} of all bytes read in production · {human(read.get('executions'))} runs"
    else:
        counts = f"{human(read.get('read_rows'))} rows read → {human(read.get('result_rows'))} returned"
    parts = [counts]
    if read.get("partition_parts_total"):
        parts.append(f"{read['partition_parts_read']}/{read['partition_parts_total']} partitions")
    if b.get("columns"):
        parts.append("filters " + ", ".join(b["columns"][:6]))
    if b.get("wanted_key_prefix"):
        parts.append("would need a key prefix " + ", ".join(b["wanted_key_prefix"]))
    if b.get("partition_by"):
        parts.append(f"PARTITION BY {b['partition_by'][:60]}")
    if b.get("code") == "dedup_read_required":
        parts.append("a variant without FINAL returned other rows" if b.get("confirmed") else "not confirmed by a variant")
    if b.get("definition") == "assembled":
        parts.append("definition assembled by the agent")
    elif b.get("definition") == "inferred_from_statements":
        parts.append("definition inferred from the code's statements")
    label = (PG_BLOCKER_LABEL if engine in ("postgres", "sqlite") else BLOCKER_LABEL).get(b["code"], b["code"])
    cls = "cause no-evidence" if b["code"] == "no_fix_found" else "cause"
    table = f" <code>{e(b['table'])}</code>" if b.get("table") else ""
    return f"<div class='{cls}'><b>{e(label)}</b>{table}<small>{e(' · '.join(parts))}</small></div>"


def _next_step_chips(ev: dict) -> list[str]:
    """For a query whose SQL was not known: what was found, and the one next step (blockers.NEXT_STEP)."""
    out = []
    if ev.get("sql_chars") and ev.get("cut_at"):
        out.append(tag(f"{ev['sql_chars']:,} characters, the prompt showed {ev['cut_at']:,}", "unverified"))
    if ev.get("window_hours"):
        out.append(tag(f"query log window: {ev['window_hours']} h"))
    u = ev.get("unlocated_on_its_tables")
    if u:
        out.append(tag(f"{u['shapes']} production statements on its tables have no place in code · {human_bytes(u['read_bytes'])} read"))
    if ev.get("likely_matches"):
        out.append(tag("a likely match only: not used as a place"))
    gate = ev.get("gate") or {}
    if gate.get("reason"):
        out.append(tag(f"gate: {gate['reason'].replace('_', ' ')}" + (f" · {gate['detail'][:120]}" if gate.get("detail") else ""), "failed"))
    if ev.get("next_step"):
        from .formerly import code as _code       # a next step stored before the rename reads as the new one
        step = _code(ev["next_step"])
        out.append(tag("Next: " + NEXT_STEP_LABEL.get(step, step), "verified"))
    return out


def _outcome_html(f: dict, engine: str) -> str:
    """The finding's state and reason, its numbers as chips, and the table-level blockers."""
    o = f.get("outcome")
    if not o:
        return f"<div class=chips>{tag('state unknown: findings.json from an older CodeCop')}</div>"
    ev = o.get("evidence") or {}
    chips = [tag(STATE_LABEL.get(fixgroups.display_state(o), o["state"]), o["state"]), tag(reason_label(o))]
    if ev.get("kind"):
        chips.append(tag(str(ev["kind"]).replace("_", " ")))
    chips += [_ratio_chip("rows", ev.get("rows_ratio")), _ratio_chip("bytes", ev.get("bytes_ratio")), _ratio_chip("memory", ev.get("memory_ratio"))]
    if ev.get("verdicts"):
        chips.append(tag(" · ".join(f"{n} {k.replace('_', ' ')}" for k, n in ev["verdicts"].items())))
    chips += [tag(c, "failed") for c in [ev.get("error_class")] + list(ev.get("error_classes") or []) if c]
    if isinstance(ev.get("tables"), list):
        chips += [tag(f"{t.get('table')}: {t.get('error_class')}", "failed") for t in ev["tables"]]
    if ev.get("why"):
        chips.append(tag(str(ev["why"]).replace("_", " ")))
    if ev.get("insert_cost"):
        chips += insert_cost_chips({"kind": ev.get("kind"), "insert_cost": ev["insert_cost"] if ev["insert_cost"].get("reason") != "not_measured" else None})
    if ev.get("trade_off"):
        chips.append(tag("trade-off: not counted as fixed", "unverified"))
    if isinstance(ev.get("matters_from"), dict) and ev["matters_from"].get("words"):
        # from what size the saving would matter (mattersfrom.py): an estimate with its basis, never a win
        chips.append(tag(ev["matters_from"]["words"][:240], "blocked" if ev["matters_from"]["state"] == "matters_in_production" else "unverified"))
    if ev.get("selected_marks"):
        chips.append(tag(f"{ev['selected_marks']} of {ev.get('total_marks') or 0:,} granules read"))
    if ev.get("floor_bytes"):
        chips.append(tag(f"at or under {human_bytes(ev['floor_bytes'])} and {ev['floor_rows']} rows"))
    if ev.get("fidelity"):
        chips.append(tag(f"sandbox {ev['fidelity']} to production", FIDELITY_CLASS.get(ev["fidelity"], "")))
    unlike = ev.get("data_unlike_production")
    if unlike:
        # Fixed stays Fixed, the size of the gain is not production's (blockers.unlike_production)
        chips.append(tag(unlike.get("label") or "measured on data that does not resemble production", "unverified"))
        if unlike.get("catalog_only_tables"):
            chips.append(tag("data from the catalog only: " + ", ".join(unlike["catalog_only_tables"][:4])))
    if (ev.get("other_run") or {}).get("reason"):
        chips.append(tag(f"on a run that returns rows: {ev['other_run']['reason']}"))
    chips += _next_step_chips(ev)
    blockers = "".join(_blocker_html(b, engine) for b in o.get("blockers") or [])
    return f"<div class=chips>{''.join(c for c in chips if c)}</div>" + (f"<div class=chips>{blockers}</div>" if blockers else "")


def _outcomes_html(data: dict) -> str:
    """Every ranked query in one of four states: a stacked bar, the reasons, and the tables that block the most."""
    o = data.get("outcomes")
    if not o or not o.get("ranked"):
        return ""
    from .blockers import STATES
    total = o["ranked"]
    # an index to add (indexadd.py) is its own count, never Fixed: `states` keeps it under fixed, shown apart here
    ix, ix_sites = int(o.get("fixed_index_suggestions") or 0), int(o.get("fixed_index_sites") or o.get("fixed_index_suggestions") or 0)
    states = {**o["states"], "fixed": max(int(o["states"].get("fixed") or 0) - ix, 0), "index": ix}
    sites = {**o["sites"], "fixed": max(int(o["sites"].get("fixed") or 0) - ix_sites, 0), "index": ix_sites}
    shown = ("fixed", "index", *STATES[1:])
    stack = "".join(f"<i class='st-{s}' style='width:{pct(states.get(s, 0), total):.2f}%' title='{e(STATE_LABEL[s])}'></i>"
                    for s in shown if states.get(s))
    legend = "".join(tag(f"{state_count(states.get(s, 0), s)} · {fixgroups.plural(sites.get(s, 0), 'site')}", s)
                     for s in shown if s != "index" or ix)
    if o.get("unknown"):
        legend += tag(f"{o['unknown']} state unknown")
    rows = [dict(r) for r in o.get("reasons") or []]
    if ix:      # every index to add is a verified fix outcome (state fixed, reason verified): its own row
        for r in rows:
            if r["state"] == "fixed" and r["reason"] == "verified":
                r["queries"], r["sites"] = max(r["queries"] - ix, 0), max(r["sites"] - ix_sites, 0)
        rows = [r for r in rows if r["queries"] or r["state"] != "fixed"]
        rows.insert(next((i for i, r in enumerate(rows) if r["state"] != "fixed"), len(rows)),
                    {"state": "index", "reason": "index_suggestion", "queries": ix, "sites": ix_sites})
    top = max((r["queries"] for r in rows), default=1)
    reasons = "".join(
        f"<tr><td>{tag(STATE_LABEL.get(r['state'], r['state']), r['state'])}</td><td>{e(REASON_LABEL.get(r['reason'], r['reason']))} "
        f"<span class='muted mono'>{e(r['reason'])}</span></td>"
        f"<td class=num><div class='track mini'><div class='fill st-{e(r['state'])}' style='width:{pct(r['queries'], top):.0f}%'></div></div>{r['queries']}</td>"
        f"<td class=num>{r['sites']}</td></tr>" for r in rows)
    labels = PG_BLOCKER_LABEL if data.get("engine") in ("postgres", "sqlite") else BLOCKER_LABEL
    window = o.get("window_hours")

    def codes(t: dict) -> str:
        return "".join(tag(f"{labels.get(c, c)} · {n}", "blocked") for c, n in t["codes"].items()) + (
            tag("definition assembled by the agent", "unverified") if t.get("definition") == "assembled" else
            tag("definition inferred from statements", "unverified") if t.get("definition") == "inferred_from_statements" else "")

    tables = "".join(
        f"<tr><td class=mono>{e(t['table'])}</td><td>{codes(t)}</td>"
        f"<td>{' '.join(f'<a href=#{e(x)}>{e(x)}</a>' for x in t.get('findings') or [])}</td><td class=num>{t['sites']}</td>"
        f"<td class=num>{human_bytes(t['measured_read_bytes']) if t.get('measured_read_bytes') is not None else '-'}</td>"
        f"<td class=num>{human_bytes(t.get('sandbox_read_bytes'))}</td></tr>" for t in o.get("tables") or [])
    measured_head = f"Measured read, {window} h" if window else "Measured read"
    return ("<h2>Every ranked query, and what stopped it</h2>"
            f"<div class=stack>{stack}</div><div class=chips>{legend}</div>"
            "<p></p><div class=wrap><table><tr><th>State</th><th>Reason</th><th class=num>Queries</th><th class=num>Call sites</th></tr>"
            + reasons + "</table></div>"
            + ("<h4>Problem found, no fix yet, by table</h4><div class=wrap><table><tr><th>Table</th><th>What stands in the way</th><th>Findings</th><th class=num>Call sites</th>"
               f"<th class=num>{e(measured_head)}</th><th class=num>Sandbox read, one run</th></tr>" + tables + "</table></div>" if tables else "")
            + (f"<div class=chips>{tag(str(o['blocked_without_table']) + ' with no table-level cause in the engine output')}</div>"
               if o.get("blocked_without_table") else "")
            + _no_text_html(data))


def _repository_coverage_html(data: dict) -> str:
    """The judged share of every query and write site of the repository (coverage.repository): the funnel and the reasons."""
    r = (data.get("coverage") or {}).get("repository")
    if not isinstance(r, dict) or not r.get("sites"):
        return ""
    n = r["sites"]
    def lost(f: dict) -> str:
        return ", ".join("%s %s" % (x["label"], format(x["sites"], ",")) for x in (f.get("lost") or [])[:3])

    steps = "".join(
        f"<tr><td>{e(f['label'])}</td><td class=num><div class='track mini'><div class='fill st-fixed' style='width:{pct(f['sites'], n):.0f}%'>"
        f"</div></div>{f['sites']:,}{' (%s after a schema repair)' % format(f['repaired'], ',') if f.get('repaired') else ''}</td><td>{e(lost(f))}</td></tr>"
        for f in r["funnel"])
    reasons = "".join(f"<tr><td>{e(x['label'])}</td><td class=num>{x['sites']:,}</td><td>{e(x['next_step'])}</td></tr>" for x in r["not_judged"])
    engines_ = " + ".join(r.get("engines_scanned") or []) or "no engine"
    judged = "%s of %s query and write sites" % (format(r["judged"], ","), format(n, ","))
    measured = "%.1f%% by measurement" % r["judged_measured_share"]
    word = "%.1f%% on the agent's word or catalog" % r["judged_on_word_share"]
    return (f"<h2>Repository coverage: {r['judged_share']:.1f}% judged</h2>"
            f"<div class=chips>{tag(judged, 'fixed')}{tag(measured, 'verified')}{tag(word, 'unverified')}{tag('engines scanned: ' + engines_)}</div>"
            "<div class=wrap><table><tr><th>Stage</th><th class=num>Sites</th><th>Lost before it</th></tr>" + steps + "</table></div>"
            + coverage_parts.html_engines(r)      # per engine and part, on demand (coverage_parts.py)
            + "<h4>Couldn't test</h4><div class=wrap><table><tr><th>Reason</th><th class=num>Sites</th><th>Next step</th></tr>"
            + reasons + "</table></div>")


def _no_text_html(data: dict) -> str:
    """Call sites with no SQL text: they reach neither the agent nor the query log match, so no state above counts them."""
    nt = (data.get("coverage") or {}).get("no_text") or {}
    if not nt.get("sites"):
        return ""
    engines_ = ", ".join(f"{k} {v:,}" for k, v in (nt.get("by_engine") or {}).items())
    return ("<div class=chips>" + tag(f"{nt['sites']:,} call sites hold no SQL text (never ranked, never matched to the query log): "
                                      f"{nt['unresolved']:,} unresolved, {nt['wrapper']:,} wrappers · {engines_}", "unverified") + "</div>")


SQL_FROM_LABEL = {"code": "SQL written in code", "orm": "SQL translated from an ORM call", "query_log": "SQL observed in production",
                  "code_variants": "SQL assembled from code, not observed", "agent": "SQL written by the agent from code"}
LOCATED_LABEL = {"exact": "located: same text", "template": "located through its template", "tag": "located by the application's tag",
                 "part": "contains text from these files", "likely": "possible places only", "none": "no place in code found",
                 "site": "at this call site"}


def _labels_html(f: dict) -> str:
    """The two claims every candidate makes, apart: where its SQL comes from, and where its place in code comes from."""
    if not f.get("sql_from"):
        return ""
    sure = f.get("located") in ("exact", "template", "tag", "site")
    return (tag(SQL_FROM_LABEL.get(f["sql_from"], f["sql_from"]), "verified" if f["sql_from"] in ("code", "orm", "query_log") else "unverified")
            + tag(LOCATED_LABEL.get(f.get("located"), f.get("located") or ""), "verified" if sure else "unverified")
            + "".join(tag(f"{t['table']}: definition inferred from {t['statements']} statement{'s' if t['statements'] != 1 else ''}"
                          + ("" if t.get("whole") else " (columns added)") + (" and repaired to plan" if t.get("repaired") else ""),
                          "unverified") for t in f.get("inferred_tables") or []))


def _observed_html(f: dict) -> str:
    """For a statement production ran: its share of the call site, what each run-time part was filled with, where the
    values came from, the places in code (pieces: each as a piece), and the normalized text as the server logged it."""
    o = f.get("observed")
    if not o:
        return ""
    chips = [tag(f"{o['executions']:,} runs in {o.get('window_hours') or '?'} h"), tag(f"{o['share_of_read_bytes']:.3%} of all bytes read"),
             tag(f"{o.get('share_of_site_bytes', 1):.0%} of this call site's bytes · {o.get('shapes_of_site', 1)} shapes")]
    if o.get("fixed_share") is not None:
        chips.append(tag(f"fixed text covers {o['fixed_share']:.0%} of the statement", "verified"))
    filled = o.get("filled") or {}
    chips.append(tag(f"values: {filled.get('code', 0)} from the code, {filled.get('catalog', 0)} typed from the catalog, "
                     f"{filled.get('neutral', 0)} neutral outside the filters"))
    frags = "".join(tag(f"{x['marker']} → {x['tokens']} tokens, as production sent it") for x in o.get("fragments") or [])
    if f.get("located") == "part":
        joiner = o.get("joining_function")
        places = "".join(f"<li><code>{e(p['file'])}:{p['line']}</code> {e(p.get('symbol') or '')}</li>" for p in o.get("pieces") or [])
        where = (f"<h4>Where it is built</h4><p class=muted>One of the places that build it: each file below holds a piece of this statement. "
                 + (f"The pieces share one caller: <code>{e(joiner['symbol'])}</code> ({e(joiner['file'])}:{joiner['line']})."
                    if joiner else "The code that joins the pieces was not found.") + " The cost is the whole statement's, never a piece's.</p>"
                 f"<ul>{places}</ul>")
    elif len(o.get("places") or []) > 1:
        where = "<div class=chips>" + tag(f"sent from {len(o['places'])} places with the same SQL") + "</div>"
    else:
        where = ""
    text = (f"<details><summary>Statement production ran (normalized by the server: every value is ?)</summary><pre>{e(o['normalized_text'])}</pre></details>"
            if o.get("normalized_text") else "")
    return f"<h4>Observed in production</h4><div class=chips>{''.join(chips)}{frags}</div>{where}{text}"


WHO_LABEL = {"your_tables": "on tables your code reads", "system": "the server's own catalog: tooling, not app load", "mixed": "your tables joined with others",
             "other_service": "tables no scanned repository names"}


def _unlocated_html(data: dict) -> str:
    """Production statements with no place in code: measured, never placed. A likely match is a possible place, not a location."""
    u = ((data.get("observed") or {}).get("unlocated")) or {}
    if not u.get("shapes"):
        return ""
    who = "".join(tag(f"{WHO_LABEL[w]}: {v['shapes']} · {v['share_of_read_bytes']:.2%}") for w, v in (u.get("by_who") or {}).items() if v.get("shapes"))
    rows = "".join(
        f"<tr><td class=mono>{e(', '.join(s['tables'][:3]) or '-')}</td><td>{tag(WHO_LABEL.get(s['who'], s['who']))}</td>"
        f"<td class=num>{human(s['executions'])}</td><td class=num>{human_bytes(s['read_bytes'])}</td><td class=num>{s['share_of_read_bytes']:.3%}</td>"
        f"<td>{''.join(tag('possible: ' + p['file'].split('/')[-1], 'unverified') for p in s.get('possible_places') or []) or tag('place in code not found')}</td></tr>"
        for s in (u.get("statements") or [])[:40])
    return (f"<h2>In production, place in code not found</h2><p class=muted>{plural(u['shapes'], 'statement')} · {u['share_of_read_bytes']:.2%} of bytes read · "
            f"{u['share_of_executions']:.1%} of runs. Measured in the query log; no call site in the scanned code sends them. A possible place is a "
            "likely match by tables and tokens, never a location. Tagging the code that builds them (log_comment codecop:&lt;tag&gt;) places them.</p>"
            f"<div class=chips>{who}</div><div class=wrap><table><tr><th>Tables</th><th>Who</th><th class=num>Runs</th><th class=num>Read</th>"
            f"<th class=num>Share</th><th>Place in code</th></tr>{rows}</table></div>")


RESOURCE_AXIS = 1.5      # the ratio axis of the profile's bars runs from 0 to x1.5 (today is 1); a ratio past it fills the bar


def _resources_html(f: dict, engine: str) -> str:
    """The resource profile (resources_view.rows): one row per resource, production today beside the sandbox's ratio for the
    change on a shared axis (0 to x1.5, today at 1), the pair it came from and the runs, and whether the sandbox is like
    production for that measure. Nothing when neither side has a figure."""
    from . import resources_view as rv
    rows = rv.rows(f, engine or "clickhouse")
    if not any(r.get("sandbox") for r in rows[1:]) and not (f.get("real") or {}).get("memory") and not (f.get("real") or {}).get("cpu"):
        return ""
    v = rv.best_variant(f)
    body = []
    for r in rows:
        sb = r.get("sandbox")
        if sb and sb.get("ratio") is not None:
            q = float(sb["ratio"])
            cls = "win" if q < 0.95 else "bad" if q > 1.05 else ""
            whisker = (f" <span class=muted>{rv.ratio(sb['low'])} to {rv.ratio(sb['high'])}, {sb['runs']} runs</span>"
                       if sb.get("runs") and sb["runs"] > 1 and sb.get("low") != sb.get("high") else "")
            cell = (f"<div class=track><div class='fill {cls}' style='width:{min(q / RESOURCE_AXIS, 1) * 100:.1f}%'></div></div>"
                    f"<span class=mono><b>{e(rv.ratio(q))}</b></span> <span class=muted>{e(sb.get('pair') or '')}</span>{whisker}"
                    + (" " + tag("beside other containers", "unverified") if r.get("noisy") else ""))
        elif sb and sb.get("pair"):
            cell = e(sb["pair"])
        else:
            cell = f"<span class=muted>{e(r.get('sandbox_note') or 'Not measured in the sandbox')}</span>"
        grade = r.get("grade")
        like = (tag(f"{grade} {_times(r['grade_ratio'])}" if r.get("grade_ratio") is not None else grade, FIDELITY_CLASS.get(grade, ""))
                if grade and grade != "unchecked" else "<span class=muted>Not graded</span>" if r["key"] in ("read", "cpu", "memory") else "")
        est = r.get("estimate")
        est_cell = ""
        if "resource_estimate" in f:
            fmt = rv.hours if r["key"] == "cpu" else rv.size
            nj = r.get("not_judged")
            est_cell = (f"<td>{tag('Estimate', 'unverified')} ≈{e(fmt(est['value']))} <span class=muted>({e(fmt(est['low']))} to {e(fmt(est['high']))}"
                        + (f"; {e(fmt(est['from']))} × {est['ratio']:.2g}" if est.get("from") is not None and est.get("ratio") is not None else "")
                        + ")</span></td>" if est else
                        f"<td class=muted>Not judged{(' · ' + e(str(nj).replace('_', ' '))) if nj else ''}</td>" if r["key"] in ("read", "cpu", "memory")
                        else "<td class=muted>Not estimated</td>")
        body.append(f"<tr><td><b>{e(r['resource'])}</b><br><span class=muted>{e(r['qualifier'])}</span></td>"
                    f"<td>{'<br>'.join(e(x) for x in r['production'])}</td><td>{cell}</td><td>{like}</td>{est_cell}</tr>")
    words = rv.judged_words(v)
    head = (f"<h4>Resource profile{(' · ' + e(v.get('change') or v.get('kind'))) if v else ''}</h4>"
            + (f"<div class=chips>{tag(words, 'failed' if 'trade-off' in words else '')}</div>" if words else ""))
    return (head + "<div class=wrap><table><tr><th>Resource</th><th>Production today</th><th>With the fix, against today · sandbox</th>"
            "<th>Sandbox like production?</th>" + ("<th>In production with the fix</th>" if "resource_estimate" in f else "") + "</tr>"
            + "".join(body) + "</table></div>")


def _finding_html(f: dict, engine: str = "") -> str:
    params = "".join(tag(f"{k} = {v}") for k, v in f["params"].items())
    assumptions = "".join(tag(a) for a in f.get("assumptions") or [])
    access = "".join(_access_html(a) for a in f.get("access") or [])
    causes = _causes_html(f.get("causes") or [])
    blocked = f.get("not_benchmarked") or {}
    why_not = ("<h4>Not benchmarked</h4><div class=chips>" + "".join(
        tag(f"table {t['table']} could not be built in the sandbox", "failed") for t in blocked.get("tables") or []) + "</div>"
        + "".join(f"<pre>{e(t['table'])}: {e(t['error'])}</pre>" for t in blocked.get("tables") or [])) if blocked else ""
    notes = ("<h4>About the sandbox tables</h4><div class=chips>" + "".join(tag(n[:220], "unverified") for n in f["sandbox_notes"]) + "</div>"
             ) if f.get("sandbox_notes") else ""
    return (
        f"<section class=finding id='{e(f['finding'])}'><header><h3>{e(f['finding'])} · {e(f['title'])}</h3>"
        f"{tag(status_label(f), f['status'])}{_severity(f['severity'])}{tag(f['evidence_tier'])}{_labels_html(f)}</header>"
        f"<h4>Outcome</h4>{_outcome_html(f, engine)}"
        f"{why_not}{notes}{_observed_html(f)}{joins_view.finding_html(f)}"
        f"<h4>Where it runs</h4>{_flow_html(f)}"
        + (f"<div class=chips>{''.join(tag(c, 'verified' if i == 0 else '') for i, c in enumerate(measured_chips(f.get('real'))))}</div>" if f.get("real") else "")
        + (f"<h4>Why it reads too much</h4>{access}<div class=chips>{causes}</div>" if access or causes else "")
        + _scan_html(f.get("scan")) + _ratio_html(f) + _fidelity_html(f) + _large_tenant_html(f) + _resources_html(f, engine)
        + f"<details><summary>Query as benchmarked</summary><pre>{e(f['baseline_sql'])}</pre><div class=chips>{assumptions}{params}</div></details>"
        + "".join(_variant_html(v, f) for v in f["variants"]) + "</section>")


def _best_cell(f: dict) -> str:
    """The best variant's rows read as a share of the baseline, as a small bar."""
    v = f["variants"][0] if f["variants"] else None
    done = [s for s in (v["scales"] if v else []) if s["variant"] and s["variant"].get("ok")]
    if not done:
        return tag(status_label(f), f["status"])
    s = done[-1]
    if not s["baseline"]["read_rows"]:
        # a baseline that scanned no rows has no share to draw: give the two figures
        return (f"{human(s['variant']['read_rows'])} rows <span class=muted>against {human(s['baseline']['read_rows'])} · "
                f"{e(v['kind'].replace('_', ' '))}</span>")
    share = pct(s["variant"]["read_rows"], s["baseline"]["read_rows"])
    if share > 1000:
        return (f"{human(s['variant']['read_rows'])} rows <span class=muted>against {human(s['baseline']['read_rows'])} · "
                f"{e(v['kind'].replace('_', ' '))}</span>")
    return (f"<div class='track mini'><div class='fill {_fill_class(s['verdict'])}' style='width:{min(share, 100):.0f}%'></div></div>"
            f"{share:.0f}% <span class=muted>{e(v['kind'].replace('_', ' '))}</span>")


BILLING_NOTE = {"plan": "; this run used a Claude plan login, so nothing was billed per token",
                "api_key": "; billed to an API key"}


def _database_chips(data: dict) -> str:
    db = data.get("database")
    if not db:
        return ""
    chips = [tag(f"{db['real_definitions']} table definitions from the real database", "verified")] if db["real_definitions"] else []
    if db["inferred_definitions"]:
        chips.append(tag(f"{db['inferred_definitions']} assembled by the agent", "unverified"))
    if db.get("scoring") == "measured load":
        window = f"last {db['workload_window_hours']} h" if db.get("workload_window_hours") else "statement statistics"
        chips.append(tag(f"ranked by measured load ({window})", "verified"))
    return "".join(chips)


def patterns_findings(patterns: dict | None, loops: dict | None, groups: dict | None, repo: dict | None, bench: dict | None = None) -> dict:
    """findings.json for a run with no ranked statement (a SQLite repository, a scan whose loops ran on the repository's
    own schema): no statement findings, the loop and group outcomes and the patterns' counts, so the bundle, `codecop ci` and
    the budget summary have a file to read. Labels and numbers only."""
    lo = (loops or {}).get("outcomes") or {}
    go = (groups or {}).get("outcomes") or {}
    fixed = [{"pattern": e.get("id"), "site_id": m.get("site_id"), "file": m.get("file"), "line": m.get("line")}
             for e in (loops or {}).get("patterns") or [] for m in e.get("members") or [] if (m.get("outcome") or {}).get("state") == "fixed"]
    return {"schema_version": 1, "tool_version": __version__, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "repo": repo or {}, "engine": (bench or {}).get("engine") or "", "engine_version": (bench or {}).get("engine_version") or "",
            "server_version": (bench or {}).get("server_version") or "", "findings": [], "patterns_only": True,
            "evidence_label": "loop members run on generated data from the repository's own schema" if bench else "call patterns, no sandbox",
            "patterns": {"summary": (patterns or {}).get("summary")},
            "loops": {"outcomes": lo, "fixed": fixed, "members": sum(len(e.get("members") or []) for e in (loops or {}).get("patterns") or [])},
            "groups": {"outcomes": go},
            "benchmark": (bench or {}).get("summary")}


def render_patterns_page(patterns: dict, repo: dict | None = None, detail: int = 30, budget: dict | None = None) -> str:
    """report.html for an out dir with an inventory and no scan: the call patterns alone."""
    from .patterns_view import html_section

    repo = repo or {}
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>codecop report · {e(repo.get('name', ''))}</title><style>{CSS}{joins_view.CSS}</style></head><body><main>
<h1>codecop report · {e(repo.get('name', ''))}</h1>
<p class=sub>call patterns from the inventory{' and the pulled query log' if patterns.get('accounting') else ''} · {e(patterns.get('generated_at', ''))} · commit {e((repo.get('commit') or '')[:10])}{'' if budget else ' · no agent, no sandbox'}</p>
{budget_strip(budget)}
{html_section(patterns, detail)}
<p class=muted>CodeCop {e(__version__)}</p>
</main></body></html>"""


STEP_LABEL = {"rank": "statements", "observed": "observed variants", "scenario": "scenario variants", "loops": "loops", "groups": "scan groups",
              "profile": "table sizes", "areas": "code areas", "other": "other"}
NEXT_COMMAND = {"ask_agent_to_rank": "codecop scan", "ask_agent_for_observed_variant": "codecop scan", "ask_agent_for_scenario_variant": "codecop scan",
                "ask_agent_for_loop_variant": "codecop scan", "ask_agent_for_group_variant": "codecop scan",
                "ask_agent_for_table_profile": "codecop scan", "ask_agent_for_areas": "codecop scan"}


def budget_strip(s: dict | None) -> str:
    """The run budget on the report: what was spent by step, what it bought (sandbox-verified fixes only), and what was not
    asked, with its estimate and the command that asks it. Every figure is an estimate at API rates unless billed to a key.
    Wrapped in BUDGET_START/BUDGET_END so a scan can put the strip in after its summary (with_budget_strip)."""
    return BUDGET_START + _budget_strip(s) + BUDGET_END


BUDGET_START, BUDGET_END = "<!--codecop-budget-->", "<!--/codecop-budget-->"


COST_START, COST_END = "<!--codecop-cost-->", "<!--/codecop-cost-->"


def with_budget_strip(page: str, s: dict | None, data: dict | None = None) -> str:
    """report.html with its budget strip, and the header's cost, replaced (a page written before the scan's summary
    existed). `data`: findings.json, for the one headline count of verified fixes (headline_budget)."""
    import re as _re
    if BUDGET_START not in page:
        return page
    if data is not None and s:
        s = headline_budget(data, s)[1]
    if s and s.get("spent_usd") is not None and COST_START in page:
        page = _re.sub(_re.escape(COST_START) + ".*?" + _re.escape(COST_END),
                       lambda _m: COST_START + f"${float(s['spent_usd']):.2f}, every step" + COST_END, page, count=1, flags=_re.S)
    return _re.sub(_re.escape(BUDGET_START) + ".*?" + _re.escape(BUDGET_END), lambda _m: budget_strip(s), page, count=1, flags=_re.S)


def headline_budget(data: dict, ab: dict | None) -> tuple[dict, dict | None]:
    """(fixgroups.headline of the page's findings, the budget record with that count): one number of verified fixes for
    the header card, the budget strip and the console."""
    findings = [f for f in data.get("findings") or [] if (f.get("kind") or "query") == "query"]
    hl = fixgroups.headline(findings, data.get("table_suggestions"), data.get("engine") or "")
    if isinstance(ab, dict) and ab.get("spent_usd") is not None:
        ab = {**ab, "verified_fixes": hl["fixes"], "verified_by_kind": {"statements": hl["statement_fixes"], "index advisor": hl["advisor_fixes"]}}
        if ab.get("cost_per_verified_fix_basis") != "all runs":
            ab["cost_per_verified_fix_usd"] = round(float(ab["spent_usd"]) / hl["fixes"], 2) if hl["fixes"] else None
    return hl, ab


def _budget_strip(s: dict | None) -> str:
    if not s:
        return ""
    billed = s.get("billing") == "api_key"
    noun = "cost" if billed else "usage ≈"
    basis = "billed to the API key" if billed else "est. at API rates" + ("; plan login, not billed per token" if s.get("billing") == "plan" else "")
    budget = "no limit" if s.get("budget_usd") is None else f"${float(s['budget_usd']):,.2f}"
    by_step = s.get("spent_by_step") or {}
    top = max(by_step.values(), default=0) or 1
    steps = "".join(f"<tr><td>{e(STEP_LABEL.get(k, k))}</td><td class=num>${float(v):,.2f}</td>"
                    f"<td><span class=bar style='display:inline-block;height:.6em;background:currentColor;opacity:.5;width:{max(int(120 * float(v) / top), 2)}px'></span></td></tr>"
                    for k, v in sorted(by_step.items(), key=lambda kv: -kv[1]) if v)
    bought = [f"{s.get('verified_fixes', 0)} verified fix{'es' if s.get('verified_fixes') != 1 else ''} (sandbox: same rows, reads less)"]
    if s.get("cost_per_verified_fix_usd"):
        bought.append(f"${s['cost_per_verified_fix_usd']:,.2f} per verified fix" + (" over every run" if s.get("cost_per_verified_fix_basis") == "all runs" else ""))
    if s.get("reads_covered_by_verified_fixes") is not None:
        bought.append(f"{float(s['reads_covered_by_verified_fixes']):.1%} of measured database reads covered by a verified fix")
    if s.get("reused_items"):
        bought.append(f"{s['reused_items']:,} answered before, not paid again")
    na = s.get("not_asked") or {}
    left_rows = "".join(
        f"<tr><td>{e(KIND_WORDS.get(k, k))}</td><td class=num>{v['items']:,}</td><td class=num>est. ${v['est_low_usd']:,.2f}–{v['est_high_usd']:,.2f}</td>"
        f"<td><code>{e(NEXT_COMMAND.get(v.get('next_step'), 'codecop scan'))}</code></td></tr>"
        for k, v in sorted((na.get("by_kind") or {}).items(), key=lambda kv: -kv[1]["est_high_usd"]))
    why = ""
    ul = na.get("usage_limit")
    if ul:
        stop = s.get("stopped_by_usage_limit") or {}
        why = (f"<p class=muted>{ul['items']:,} of these were not asked because the agent's usage limit was reached (not the budget)"
               + (f"; it resets {e(stop['resets_at'])}" if stop.get("resets_at") else "") + ". <code>codecop scan</code> continues from what is stored; nothing is paid twice.</p>")
    elif na.get("items") and (s.get("stopped_by_budget") or (s.get("planned") or {}).get("over_budget")):
        from .budget import budget_reason
        why = (f"<p class=muted>{e(budget_reason(s))}: <code>codecop scan --budget N</code> continues from what is stored; "
               "nothing is paid twice.</p>")
    lim = s.get("usage_limits") or {}
    pauses = (f"<p class=muted>The agent's limits paused the run {lim['events']} time(s) ({e(', '.join(k.replace('_', ' ') for k in lim.get('kinds') or []))}); "
              f"waited {float(lim.get('waited_s') or 0) / 60:.0f} min; then {lim.get('concurrency_after')} call(s) at a time.</p>") if lim else ""
    from .budget import bump_line
    bumped = bump_line(s).replace("bumped   ", "Bumped ", 1)
    return (f"<h2>Run budget</h2><p class=sub>{noun} ${float(s.get('spent_usd') or 0):,.2f} of {budget} · {e(basis)}"
            + (" · free look: nothing asked" if s.get("no_agent") else "") + "</p>"
            + (f"<p class=sub>{e(bumped)}</p>" if bumped else "")
            + f"<div class=chips>{''.join(tag(b, 'verified' if i == 0 and s.get('verified_fixes') else '') for i, b in enumerate(bought))}</div>"
            + (f"<h4>Spent by step</h4><div class=wrap><table><tr><th>Step</th><th class=num>{'Cost' if billed else 'Usage (est.)'}</th><th></th></tr>{steps}</table></div>" if steps else "")
            + (f"<h4>Not asked yet · {na.get('items', 0):,} · est. ${na.get('est_low_usd', 0):,.2f}–{na.get('est_high_usd', 0):,.2f}</h4>"
               f"<div class=wrap><table><tr><th>What</th><th class=num>Items</th><th class=num>Estimate</th><th>Asks it</th></tr>{left_rows}</table></div>"
               if na.get("items") else "<p class=muted>Not asked: nothing. The next scan pays only for what changes.</p>")
            + _set_aside_html(s.get("sandbox_set_aside"))
            + why + pauses)


def _set_aside_html(sa: dict | None) -> str:
    """The statements the free sandbox pass took out of the agent's queue before any spend, with why."""
    if not isinstance(sa, dict) or not sa.get("items"):
        return ""
    why = " · ".join(f"{n:,} {e(k)}" for k, n in sorted((sa.get("why") or {}).items(), key=lambda kv: -kv[1]))
    return f"<p class=muted>Set aside before the agent (free sandbox pass): {int(sa['items']):,} statement(s){': ' + why if why else ''}.</p>"


KIND_WORDS = {"statement": "statements", "observed_variant": "observed variants", "scenario_variant": "scenario variants", "loop": "loop members",
              "group": "scan groups", "table_profile": "table sizes", "areas": "code areas"}


def _part(name: str, fn, *args) -> str:
    """One section of the page: left out when it fails (an internal error in errors.log), never the page."""
    return crashlog.guard(f"report: {name} section", lambda: fn(*args), "")


def _pending_html(pending: list[dict], engine: str = "") -> str:
    """Measured, not reviewed yet: one count line, the items and their measurements on demand. Not findings, not counted."""
    if not pending:
        return ""
    rows = "".join(f"<tr><td><a href='#{e(f['finding'])}'>{e(f['finding'])}</a></td><td>{e(f.get('title'))}</td>"
                   f"<td><code>{e(str((f.get('site') or {}).get('file') or '').split('/')[-1])}:{(f.get('site') or {}).get('line')}</code></td></tr>"
                   for f in pending)
    return (f"<details><summary>{len(pending)} measured, not reviewed yet: the review did not reach them; not findings, not "
            "counted (a top-up reviews them)</summary><div class=wrap><table><tr><th>Id</th><th>Statement</th><th>Where</th></tr>"
            f"{rows}</table></div>" + "".join(_part(f"finding {f.get('finding')}", _finding_html, f, engine) for f in pending)
            + "</details>")


def render_html(data: dict, patterns_html: str = "") -> str:
    from . import flagged as flagged_mod, indexadd
    from .likely import html as likely_html
    from . import notmeasured, showless
    findings = [f for f in data["findings"] if (f.get("kind") or "query") == "query"]       # the other kinds: kinds/pipeline.report_html
    view = ((data.get("default_view") or {}).get("show")) or "all"      # a findings.json written before the default view: all
    fl_shown = showless.shown_flagged(data.get("flagged"), view)
    counts = {s: sum(1 for f in findings if f["status"] == s) for s in STATUS_LABEL}
    # measured, and the review did not reach it: not a finding (showgate.py), so not a row of the findings either; one count
    # line under them, the items on demand (findings.json keeps every one)
    pending = [f for f in findings if (f.get("outcome") or {}).get("reason") == "measured_not_reviewed"]
    listed = [f for f in findings if (f.get("outcome") or {}).get("reason") != "measured_not_reviewed"]
    fx = fixgroups.summary(findings, data.get("engine") or "")
    shared_rows = "".join(
        f"<tr><td>{tag(g['label'])}<code>{e(g['text'][:300])}</code></td><td class=num>{len(g['sites'])}</td>"
        f"<td>{', '.join(f'<code>{e(str(fl).split(chr(47))[-1])}:{ln}</code>' for fl, ln in g['sites'][:12] if fl != '#')}</td></tr>"
        for g in fx["shared"])
    inv = data.get("inventory_summary") or {}
    rows = "".join(crashlog.guard(f"report: finding {f.get('finding')} row", lambda f=f:
        f"<tr><td><a href='#{e(f['finding'])}'>{e(f['finding'])}</a></td><td>{_severity(f['severity'])}</td><td class=mono>{e(origin_label(f['origin']))}</td>"
        f"<td>{e(f['title'])}<div class=muted><code>{e(f['site']['file'].split('/')[-1])}:{f['site']['line']}</code>"
        f"{' · one of the places that build it' if f.get('located') == 'part' else ''}</div><div class=chips>{_labels_html(f)}</div></td>"
        f"<td>{tag(status_label(f), f['status'])}</td><td class=num>{_best_cell(f)}</td></tr>", "")
        for f in listed if view == "all" or not showless.finding_why(f))
    # the default view (showless.py): the rows with no proven fix or measured problem on demand, their cards stay below
    rest = [f for f in listed if view != "all" and showless.finding_why(f)]
    rest_rows = "".join(crashlog.guard(f"report: finding {f.get('finding')} row", lambda f=f:
        f"<tr><td><a href='#{e(f['finding'])}'>{e(f['finding'])}</a></td><td>{e(f['title'])}<div class=muted><code>{e(f['site']['file'].split('/')[-1])}:{f['site']['line']}</code></div></td>"
        f"<td>{tag(status_label(f), f['status'])}</td><td class=num>{_best_cell(f)}</td></tr>", "") for f in rest)
    prof_rows = "".join(
        f"<tr><td class=mono>{e(t['name'])}</td><td class=num>{t['rows']:,}</td>"
        f"<td title='{e(t['rows_basis'])}'>{tag('real catalog', 'verified') if t.get('rows_evidence') == 'real catalog' else tag('agent estimate')}"
        f"{tag(t['rows_confidence'] + ' confidence')}</td>"
        f"<td class=num>{sum(1 for c in t['columns'] if c.get('confidence') == 'low')} / {len(t['columns'])}</td><td>{_sizes_cell(t)}</td></tr>"
        for t in data["profile"])
    sandbox_rows = "".join(
        f"<tr><td class=mono>{e(t['name'])}</td><td class=num>{t.get('rows', 0):,}</td><td class=num>{human_bytes(t.get('bytes_on_disk'))}</td>"
        f"<td class=num>{t.get('parts', t.get('indexes', '-'))}</td><td>{tag('real database catalog', 'verified') if t.get('source') == 'real catalog' else tag(f'definition inferred from {plural(t["inferred_from"], "statement")}', 'unverified') if t.get('inferred_from') else tag('assembled from evidence', 'unverified') if t.get('inferred') else tag('copied from code', 'verified')}"
        f"{_table_fidelity(t)}{tag(str(round(t['duplicate_share'] * 100)) + '% duplicate versions') if t.get('duplicate_share') else ''}"
        f"{tag(t['error'][:120], 'failed') if t.get('error') else ''}{''.join(tag(x[:120]) for x in t.get('stripped') or [])}</td></tr>" for t in data["sandbox_tables"])
    rejected = "".join(
        f"<tr><td>{tag(REJECT_LABEL.get(r.get('code'), r.get('code')))}{_state_tag(r)}</td><td><code>{e(str(r.get('file', '')).split('/')[-1])}{':' + str(r['line']) if r.get('line') else ''}</code></td>"
        f"<td class=muted>{e(r.get('detail'))}"
        + (f"<div class=chips>{tag(REASON_LABEL.get(r['outcome']['reason'], r['outcome']['reason']))}"
           + "".join(_next_step_chips(r["outcome"].get("evidence") or {})) + "</div>"
           if (r.get("outcome") or {}).get("reason") in blockers_mod.ASSEMBLED else "")
        + ("<div class=chips>" + tag("not confirmed by the computed access analysis", "unverified")
           + "".join(tag(x[:200], "unverified") for x in r["unconfirmed"]) + "</div>" if r.get("unconfirmed") else "")
        + "</td></tr>" for r in sorted(data["rejected_by_agent"], key=lambda r: not r.get("unconfirmed")))
    limits = "".join(f"<li>{e(x)}</li>" for x in data["limits"])
    repo = data.get("repo") or {}
    bm = data.get("benchmark") or {}
    measured = bm.get("benchmarked", sum(1 for f in findings if f.get("scan")))
    skipped = bm.get("not_benchmarked", 0) + bm.get("baseline_failed", 0)
    version_note = data.get("engine_version_note") or ""
    data_label = data.get("evidence_label") or "tested on generated data, not production"
    invariant_rows = "".join(
        f"<tr><td class=mono>{e(i.get('table'))}.{e(i.get('column'))}</td><td>a row of <span class=mono>{e(i.get('parent'))} ({e(i.get('parent_column'))})</span>"
        + "".join(f"; <span class=mono>{e(s['column'])}</span> is that row's <span class=mono>{e(s['parent_column'])}</span>" for s in i.get("same_as_parent") or [])
        + f"</td><td title='{e(i.get('basis'))}'>{tag(i.get('source') or '')}</td><td>"
        + (tag(f"kept: {i.get('checked', 0):,} rows checked, {i.get('orphans', 0) + i.get('mismatched', 0):,} break it",
               "verified" if not (i.get("orphans") or i.get("mismatched")) else "failed") if i.get("enforced")
           else tag("not applied: " + str(i.get("reason") or "")[:140], "unverified")) + "</td></tr>" for i in data.get("invariants") or [])
    # one source of truth for money and for wins: the run's budget record (every step's spend, not the rank's alone) and
    # one headline count of verified fixes (statement fixes and the index advisor's), the same in the strip and the cards
    hl, ab = headline_budget(data, data.get("agent_budget"))
    from .kinds import correctness_bugs
    bugs = correctness_bugs(data.get("kinds"))      # a wrong result shown: its own card, never a verified fix
    from .kinds import fails_at_scale
    scale = fails_at_scale(data.get("kinds"))      # an error past a size the sandbox reached: its own card
    if isinstance(ab, dict) and ab.get("spent_usd") is not None:
        cost, across = float(ab["spent_usd"]), ", every step"
    else:
        cost = data["agent"]["cost_usd"]
        runs = data["agent"].get("rank_invocations") or 1
        across = f", over {runs} rank runs" if runs > 1 else ""
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>codecop report · {e(repo.get('name', ''))}</title><style>{CSS}</style></head><body><main>
<h1>codecop report · {e(repo.get('name', ''))}</h1>
<p class=sub>{e(data['engine'])} {e(data['server_version'] or data['engine_version'])} · evidence tier: {e(data['evidence_tier'])} ·
{e(data['generated_at'])} · commit {e((repo.get('commit') or '')[:10])} · agent {e(data['agent']['model'])}, {f"cost {COST_START}${cost:.2f}{across}{COST_END} (billed to an API key)" if data.get('billing') == 'api_key' else f"est. cost {COST_START}${cost:.2f}{across}{COST_END} (API rates{e(BILLING_NOTE.get(data.get('billing') or '', ''))})"}</p>
{f"<div class=chips>{tag(version_note, 'unverified')}</div>" if version_note else ''}
{_part("failures", coverage_parts.html_banner, (data.get("coverage") or {}).get("repository"))}
<div class=cards>
<div class=card><b>{inv.get('sites', '-')}</b>SQL call sites found</div>
<div class=card><b>{data['select_sites']}</b>{e(data['engine'])} SELECT sites</div>
<div class=card><b>{data['shortlisted']}</b>shown to the agent</div>
<div class=card><b>{len(findings)}</b>candidates</div>
<div class=card><b>{measured}</b>benchmarked</div>
<div class=card><b>{skipped}</b>not benchmarked</div>
<div class=card><b>{counts['verified']}</b>tested: read less</div>
<div class=card title="Findings that share one fix (the same index, key, layout or rewrite) count once; trade-offs and Low value fixes never. {hl['statement_fixes']} from statements, {hl['advisor_fixes']} from the index advisor{f"; {hl['sites_of_same_fix']} call site(s) counted through a finding with the same index" if hl['sites_of_same_fix'] else ''}"><b>{hl['fixes']}</b>verified fix{'es' if hl['fixes'] != 1 else ''} at {hl['call_sites']} call site{'s' if hl['call_sites'] != 1 else ''}</div>
<div class=card title="Verified faster reads for write time and storage: listed apart, never counted as fixes"><b>{hl['indexes']}</b>index{'es' if hl['indexes'] != 1 else ''} to add</div>
<div class=card><b>{counts['rejected'] + counts['unverified']}</b>not verified or rejected</div>
{f"<div class=card title='A wrong result shown in the sandbox: counted apart from verified fixes'><b>{bugs}</b>correctness bug{'s' if bugs != 1 else ''}</div>" if bugs else ''}
{f"<div class=card title='Works at the size of today, fails past a size the sandbox reached (each finding states it): counted apart'><b>{scale}</b>fail{'' if scale != 1 else 's'} at scale</div>" if scale else ''}
<div class=card title="Worth a look, not verified wins: risks, savings that matter at a larger size (est.), trade-offs, noticed and not proven"><b>{(fl_shown.get('counts') or {}).get('total', 0)}</b>flagged</div>
</div>
<div class=chips>{tag(data_label)}{_database_chips(data)}{tag(engines.get(data['engine']).evidence)}{tag('laptop timings matter least')}</div>
{_part("large tenant", _large_tenant_run_html, data, findings)}
{_part("budget", budget_strip, ab)}
{_part("flagged", flagged_mod.html, {**data, "flagged": fl_shown})}
{_part("not shown", showless.html, data, [("not measured", _part("not measured", notmeasured.html, {"not_measured": showless.split_not_measured(data.get("not_measured"))[1]})),
    ("flagged", _part("flagged", flagged_mod.html, {"flagged": showless.hidden_flagged(data.get("flagged"))}))]) if view != "all" else
 _part("not measured", notmeasured.html, data)}
{_part("likely", likely_html, data)}
{_part("coverage", _repository_coverage_html, data)}
{_part("outcomes", _outcomes_html, data)}
{_part("indexes", indexadd.html, data)}
{patterns_html}
{_part("joins", joins_view.section, data, _state_tag, _next_step_chips)}
<h2>Findings</h2>
{'<h4>One fix, several call sites</h4><div class=wrap><table><tr><th>Fix</th><th class=num>Verified call sites</th><th>Where</th></tr>' + shared_rows + '</table></div><p></p>' if shared_rows else ''}
<div class=wrap><table><tr><th>Id</th><th>Severity</th><th>Runs from</th><th>Finding</th><th>Status</th><th class=num>Rows read vs before</th></tr>{rows}</table></div>
{f"<details><summary>{len(rest)} other statement(s) looked at with no proven fix or measured problem</summary><div class=wrap><table><tr><th>Id</th><th>Statement</th><th>Status</th><th class=num>Rows read vs before</th></tr>{rest_rows}</table></div></details>" if rest else ''}
{_part("pending", _pending_html, pending, data.get('engine', ''))}
{''.join(_part(f"finding {f.get('finding')}", _finding_html, f, data.get('engine', '')) for f in listed)}
<h2>Data the benchmark ran on</h2>
<div class=wrap><table><tr><th>Table</th><th class=num>Rows assumed</th><th>Where the number comes from</th><th class=num>Guessed columns</th><th>Row width</th></tr>{prof_rows}</table></div>
<p></p><div class=wrap><table><tr><th>Sandbox table</th><th class=num>Rows loaded</th><th class=num>On disk</th><th class=num>{'Indexes' if data['engine'] == 'postgres' else 'Parts'}</th><th>Definition</th></tr>{sandbox_rows}</table></div>
{'<h4>Invariants the generated data keeps</h4><p class=muted>Rows an application never writes (a child whose tenant is not its parent&#39;s) make a correct rewrite return different results. These relations were assumed and applied when the data was generated; each says where it comes from and what was counted after the load.</p><div class=wrap><table><tr><th>Column</th><th>Is</th><th>Source</th><th>In the loaded data</th></tr>' + invariant_rows + '</table></div>' if invariant_rows else ''}
<details><summary>Limits of this run</summary><ul>{limits}</ul></details>
{'<h2>Looked at and not benchmarked</h2><div class=wrap><table><tr><th>Why</th><th>Location</th><th></th></tr>' + rejected + '</table></div>' if rejected else ''}
{_part("unlocated", _unlocated_html, data)}
<p class=muted>CodeCop {e(data['tool_version'])}</p>
</main></body></html>"""
