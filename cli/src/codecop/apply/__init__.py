"""`codecop apply`: turn a verified finding into something a person can review and run.

For a fix delivered as a migration (a new sorting key, a projection, an index, a materialized view) that is a plan:
ordered .sql files plus plan.json, with each step's reversibility, locks, estimates and rollback. For a fix delivered
as a code change it is a unified diff against the repository file.

This package writes files into the out dir and nothing else. It never connects to a real database and never writes
to the repository. `check.py` runs a plan on the local sandbox container, which is the only place a plan ever runs.

    <out>/apply/plan.json                    every plan, machine-readable
    <out>/apply/Q-001/01_precheck.sql ...    the steps, in order
    <out>/apply/Q-001/rollback_*.sql         how to go back, per point in the plan
    <out>/apply/Q-001/code.diff              the code change, when the SQL literal was located exactly
    <out>/apply/check.json                   what `--check` saw on the sandbox
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__
from . import clickhouse as ch
from . import patch as patch_mod
from . import postgres as pg
from .clickhouse import PlanError
from .common import APPLY_DIR, CHECK_FILE, MIGRATION_KINDS, PLAN_FILE, bench_setup_seconds, generic_plan, normalize_sql, number, short, sql_file, step, table_sizes

__all__ = ["APPLY_DIR", "CHECK_FILE", "PLAN_FILE", "build", "choose", "load", "write"]


def choose(finding: dict, variant: int | None = None) -> tuple[dict | None, str]:
    """The variant to plan: the best verified one (the first win; variants are sorted best first), or the one asked for."""
    variants = finding.get("variants") or []
    if variant is not None:
        if not 0 <= variant < len(variants):
            return None, f"no variant {variant + 1}: the finding has {len(variants)}"
        return variants[variant], ""
    best = next((v for v in variants if v.get("verdict") == "win"), None)
    return (best, "") if best else (None, "no variant was verified on the sandbox")


def _optional(path: Path) -> dict | None:
    return json.loads(path.read_text()) if path.exists() else None


def _repo_root(findings: dict, repo: Path | None, site_file: str) -> Path | None:
    for root in (repo, Path((findings.get("repo") or {}).get("root") or "/nonexistent")):
        if root and (Path(root) / site_file).is_file():
            return Path(root)
    return None


def _generic(findings: dict, finding: dict, variant: dict, sizes_of) -> dict:
    steps, warnings = generic_plan(findings["engine"], finding, variant)
    if not steps:
        raise PlanError("the variant has no setup statements")
    undo = [u for s in reversed(steps) for u in s["undo_sql"]]
    if findings["engine"] == "postgres":
        steps.append(step("confirm", "Confirm the query reads less", "confirm", [pg.explain_sql(variant["sql"], finding.get("params") or {})], effect="read",
                          chips=["parameter values are the sandbox's: use real ones", "EXPLAIN ANALYZE runs the query"],
                          expect={"measure": {"sql": variant["sql"], "params": finding.get("params") or {}, **(ch.expected_read(variant) or {})}}))
    else:
        steps.append(ch.confirm_step(finding, variant["sql"], "the plan should read less than before", ch.expected_read(variant)))
    table = finding["tables"][0]
    same_query = normalize_sql(variant.get("sql", "")) == normalize_sql(finding["baseline_sql"])
    return {"recipe": "generic", "table": table, "sizes": sizes_of(table), "estimates": {"is_estimate": True, "extra_disk_bytes": None, "duration_s": None,
                                                                                       "basis": [], "label": "", "sizes_from": sizes_of(table)["source"]},
            "warnings": warnings, "steps": steps,
            "rollback": [{"when": "at any point", "possible": bool(undo), "loses": "what the setup created", "sql": undo}],
            "code": {"needs_patch": not same_query, "call_sites": [{
                "file": finding["site"]["file"], "line": finding["site"]["line"], "symbol": finding["site"].get("symbol") or "",
                "change": "none: the query is unchanged" if same_query else "the query changes too: see the patch"}],
                "other_readers": [], "reader_counts": {}, "writers": []}}


def plan_finding(findings: dict, finding: dict, variant: dict, *, catalog: dict | None, bench: dict | None, rank: dict | None,
                 inventory: dict | None, repo: Path | None) -> dict:
    engine, kind = findings["engine"], variant["kind"]
    entry = {
        "finding": finding["finding"], "id": finding["id"], "title": finding["title"], "dir": re.sub(r"[^A-Za-z0-9_-]", "_", finding["finding"]) or "finding",
        "variant": {"kind": kind, "change": variant.get("change") or kind, "verdict": variant.get("verdict"), "reason": variant.get("reason", ""),
                    "tradeoffs": variant.get("tradeoffs") or []},
        "same_results": variant.get("same_results", True), "status": "planned", "reason": "", "recipe": "patch", "delivery": "patch",
        "steps": [], "rollback": [], "warnings": [], "patch": None, "files": [],
    }
    sizes_of = lambda table: table_sizes(findings, catalog, table)           # noqa: E731
    setup_s = bench_setup_seconds(bench, rank, finding, variant)
    if kind in MIGRATION_KINDS:
        try:
            if engine == "clickhouse" and kind == "ordering_key":
                table = next((t for t in finding["tables"] if any(short(t) + "__codecop_variant" in s for s in variant.get("setup_sql") or [])),
                             finding["tables"][0])
                body = ch.rekey_plan(findings, finding, variant, sizes_of(table), setup_s, inventory)
            elif engine == "clickhouse" and kind in ("projection", "skip_index"):
                body = ch.alter_plan(findings, finding, variant, sizes_of, setup_s)
            elif engine == "postgres" and kind == "index":
                body = pg.index_plan(findings, finding, variant, sizes_of, setup_s)
            else:
                body = _generic(findings, finding, variant, sizes_of)
        except PlanError as e:
            entry.update(status="not_planned", reason=str(e), recipe=kind, delivery="migration")
            return entry
        entry.update(body)
        entry["steps"] = number(entry["steps"])
        entry["delivery"] = "migration + patch" if body["code"]["needs_patch"] else "migration"
    if kind == "rewrite" or (entry.get("code") or {}).get("needs_patch"):
        sql = variant.get("sql") or ""
        for t in finding["tables"]:
            sql = sql.replace(f"{short(t)}__codecop_variant", short(t))
        entry["patch"] = patch_mod.build(_repo_root(findings, repo, finding["site"]["file"]), finding, {**variant, "sql": sql})
        if kind == "rewrite":
            entry["code"] = {"needs_patch": True, "call_sites": [{
                "file": finding["site"]["file"], "line": finding["site"]["line"], "symbol": finding["site"].get("symbol") or "",
                "change": "the query changes: see the patch"}], "other_readers": [], "reader_counts": {}, "writers": []}
    return entry


ADVISOR_KIND = {"skip_index": "skip_index", "projection": "projection", "aggregating_projection": "projection", "ordering_key": "ordering_key"}
ADVISOR_LABEL = {"skip_index": "Skip index", "projection": "Projection", "aggregating_projection": "Aggregating projection", "ordering_key": "New sorting key"}


def _served_base(findings: dict, advisor: dict | None, s: dict) -> dict:
    """The runnable form of the heaviest measured statement a suggestion serves: its baseline, values and place, for the
    plan's confirm step."""
    runnable = {c["finding"]: c for c in (advisor or {}).get("runnable") or []}
    by_id = {f["finding"]: f for f in findings.get("findings") or []}
    for sv in sorted(s.get("serves") or [], key=lambda x: (x.get("claimed", True), -(x.get("weight") or 0))):
        c = by_id.get(sv.get("finding")) or runnable.get(sv.get("finding"))
        if c and c.get("baseline_sql"):
            return {"baseline_sql": c["baseline_sql"], "params": c.get("params") or {}, "site": c.get("site") or {"file": sv.get("file") or "", "line": sv.get("line") or 0}}
    sv = (s.get("serves") or [{}])[0]
    return {"baseline_sql": "", "params": {}, "site": {"file": sv.get("file") or "", "line": sv.get("line") or 0, "symbol": ""}}


def plan_suggestion(findings: dict, s: dict, advisor: dict | None, *, catalog: dict | None, inventory: dict | None, definition: dict | None) -> dict:
    """The migration plan of one verified table suggestion of the access-path advisor: ADD INDEX / ADD PROJECTION then
    MATERIALIZE partition by partition (alter_plan), or the re-key's copy, backfill and swap (rekey_plan), with the
    mutation's estimated disk and time and the measured insert side stated."""
    from ..scenario_sql import rename_table
    kind = ADVISOR_KIND[s["kind"]]
    table = s["table"]
    base = _served_base(findings, advisor, s)
    n = len(s.get("serves") or [])
    finding = {"finding": s["id"], "id": s["fingerprint"], "title": f"{ADVISOR_LABEL[s['kind']]} on {table} (access-path advisor, serves {n} statement{'s' if n != 1 else ''})",
               "tables": [table], "baseline_sql": base["baseline_sql"], "params": base["params"],
               "site": {"file": base["site"].get("file") or "", "line": base["site"].get("line") or 0, "symbol": base["site"].get("symbol") or ""}}
    ed = s.get("engine_detail") or {}
    sql = base["baseline_sql"]
    if kind == "ordering_key" and sql:
        sql = rename_table(sql, "clickhouse", table, ed.get("copy") or f"{table}__codecop_variant") or sql
    variant = {"kind": kind, "change": s["kind"], "verdict": "win", "reason": (s.get("outcome") or {}).get("words", ""), "setup_sql": s.get("ddl") or [],
               "sql": sql, "storage_delta_bytes": (s.get("size") or {}).get("bytes_sandbox") or 0, "new_order_by": ed.get("new_key") or [],
               "same_results": True, "tradeoffs": [], "scales": []}
    entry = {"finding": s["id"], "id": s["fingerprint"], "title": finding["title"], "dir": re.sub(r"[^A-Za-z0-9_-]", "_", s["id"]),
             "variant": {"kind": kind, "change": s["kind"], "verdict": "win", "reason": variant["reason"], "tradeoffs": []},
             "same_results": True, "status": "planned", "reason": "", "recipe": kind, "delivery": "migration", "steps": [], "rollback": [],
             "warnings": [], "patch": None, "files": [], "source": "access-path advisor", "table_suggestion": s["id"]}
    f2 = findings
    if definition and not any(d["name"] == table for d in findings.get("table_definitions") or []):
        f2 = {**findings, "table_definitions": list(findings.get("table_definitions") or []) + [definition]}
    sizes_of = lambda t: table_sizes(f2, catalog, t)           # noqa: E731
    try:
        if not sql:
            raise PlanError("no statement it serves has a runnable form here to confirm the plan with")
        if kind == "ordering_key":
            body = ch.rekey_plan(f2, finding, variant, sizes_of(table), ed.get("setup_s_sandbox"), inventory)
        else:
            body = ch.alter_plan(f2, finding, variant, sizes_of, ed.get("setup_s_sandbox"))
    except PlanError as e:
        entry.update(status="not_planned", reason=str(e))
        return entry
    entry.update(body)
    entry["code"]["needs_patch"] = False
    entry["steps"] = number(entry["steps"])
    w = s.get("write_cost") or {}
    if w.get("measured"):
        entry["warnings"].append({"code": "insert_cost", "detail": f"measured on the sandbox: inserts x{w.get('insert_time_ratio')} time, "
                                                                   f"storage x{w.get('storage_ratio')}, parts x{w.get('parts_ratio')}"})
    if ed.get("needs_setting"):
        entry["warnings"].append({"code": "table_setting", "detail": f"the table needs {ed['needs_setting']} before the projection is added"})
    return entry


def build(out_dir: Path, *, only: list[str] | None = None, variant: int | None = None, repo: Path | None = None) -> dict:
    """plan.json's content for an out dir. Reads the stage files; connects to nothing."""
    findings = json.loads((out_dir / "findings.json").read_text())
    from ..realdb import CATALOG_FILE
    catalog, bench, rank, inventory = (_optional(out_dir / n) for n in (CATALOG_FILE, "bench.json", "rank.json", "inventory.json"))
    doc = {
        "schema_version": 1, "tool_version": __version__, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "engine": findings["engine"], "engine_version": findings.get("engine_version", ""),
        "repo": {k: (findings.get("repo") or {}).get(k, "") for k in ("name", "commit")},
        "sizes_from": {"real_catalog": catalog is not None, "bench": bench is not None},
        "ran_against": "nothing: these files are written for review; `codecop apply --check` runs them on the local sandbox only",
        "plans": [], "skipped": [],
    }
    wanted = {w.upper() for w in only or []}
    for f in findings["findings"]:
        if (f.get("kind") or "query") != "query":
            continue        # another kind of finding (kinds/): its fix is a code change, handed off, never planned here
        if wanted and f["finding"].upper() not in wanted and f["id"].upper() not in wanted:
            continue
        chosen, why = choose(f, variant if wanted else None)
        if chosen is None:
            doc["skipped"].append({"finding": f["finding"], "title": f["title"], "reason": why})
            continue
        doc["plans"].append(plan_finding(findings, f, chosen, catalog=catalog, bench=bench, rank=rank, inventory=inventory, repo=repo))
    # the advisors' table suggestions, either engine (advisor.json): only a verified one gets a plan
    from .. import advisor as advisor_pg, advisors
    stage = advisors.load(out_dir)
    for engine, adv in advisors.docs(stage):
        if engine == "postgres":
            shared = {x["fingerprint"]: x for x in (advisor_pg.for_upload(adv) or {}).get("table_suggestions") or []}
        for s in adv.get("table_suggestions") or []:
            if wanted and s["id"].upper() not in wanted and str(s.get("fingerprint") or "").upper() not in wanted:
                continue
            if engine == "clickhouse":
                if s.get("kind") not in ADVISOR_KIND:
                    continue                    # a FINAL rewrite changes a statement: its rewritten text is in the suggestion
                verified, why = s.get("verdict") == "verified", (s.get("outcome") or {}).get("reason") or s.get("verdict")
            else:
                v = shared.get(s.get("fingerprint")) or advisor_pg.shared(s)
                verified, why = v["verdict"] == "verified" and (v.get("outcome") or {}).get("state") == "fixed", (v.get("outcome") or {}).get("reason")
            if not verified:
                if wanted:
                    doc["skipped"].append({"finding": s["id"], "title": f"{s['kind'].replace('_', ' ')} on {s['table']}",
                                           "reason": f"not verified on the sandbox ({why})"})
                continue
            if engine == "clickhouse":
                definition = None
                if catalog:
                    from ..realdb import facts as facts_mod
                    got = facts_mod.load(out_dir if (out_dir / CATALOG_FILE).exists() else out_dir.parent)
                    definition = got.definition("clickhouse", s["table"]) if got else None
                doc["plans"].append(plan_suggestion(findings, s, adv, catalog=catalog, inventory=inventory, definition=definition))
            else:
                doc["plans"].append(plan_index_suggestion(findings, s, adv, catalog=catalog))
    return doc


def plan_index_suggestion(findings: dict, s: dict, advisor: dict, *, catalog: dict | None) -> dict:
    """The migration plan for a verified advisor index (advisor.json): the same PostgreSQL index recipe, confirmed on the
    served statement that saved the most pages."""
    measured = [x for x in s.get("serves") or [] if x.get("role") == "measured" and (x.get("honest_verdict") or x.get("verdict")) == "win"]
    best = max(measured, key=lambda x: int((x.get("before") or {}).get("pages") or 0) - int((x.get("after") or {}).get("pages") or 0))
    rows = {r["statement"]: r for r in ((s.get("measured") or {}).get("statements") or [])}
    run = rows.get(best["statement"]) or {}
    sql = run.get("run_sql") or ""
    params = run.get("run_params") or {}
    finding = {"finding": s["id"], "id": s.get("fingerprint") or s["id"], "title": f"Index on {s['table']} serving {len(s.get('serves') or [])} statements",
               "tables": [s["table"]], "baseline_sql": sql, "params": params,
               "site": {"file": best.get("file") or "", "line": best.get("line") or 0, "symbol": ""}}
    b, a = best.get("before") or {}, best.get("after") or {}
    variant = {"kind": "index", "sql": sql, "setup_sql": s["ddl"], "verdict": "win", "reason": best.get("reason") or "",
               "storage_delta_bytes": int((s.get("size") or {}).get("index_bytes") or 0), "tradeoffs": [],
               "scales": [{"rows": 0, "baseline": {"ok": True, "read_rows": b.get("read_rows"), "read_bytes": b.get("read_bytes")},
                           "variant": {"ok": True, "read_rows": a.get("read_rows"), "read_bytes": a.get("read_bytes")}}]}
    entry = {
        "finding": s["id"], "id": s.get("fingerprint") or s["id"], "title": finding["title"], "dir": re.sub(r"[^A-Za-z0-9_-]", "_", s["id"]),
        "variant": {"kind": "index", "change": "index (advisor)", "verdict": "win", "reason": variant["reason"], "tradeoffs": []},
        "same_results": True, "status": "planned", "reason": "", "recipe": "index", "delivery": "migration",
        "steps": [], "rollback": [], "warnings": [], "patch": None, "files": [], "source": "advisor",
        "serves": [x["statement"] for x in s.get("serves") or []], "table_suggestion": s["id"],
    }
    if not sql:
        entry.update(status="not_planned", reason="no runnable statement recorded for the confirm step")
        return entry
    try:
        body = pg.index_plan(findings, finding, variant, lambda table: table_sizes(findings, catalog, table), None)
    except PlanError as e:
        entry.update(status="not_planned", reason=str(e))
        return entry
    entry.update(body)
    entry["steps"] = number(entry["steps"])
    entry["delivery"] = "migration"
    entry["code"] = {**(entry.get("code") or {}), "needs_patch": False}
    return entry


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def write(out_dir: Path, doc: dict) -> list[Path]:
    """Write plan.json and each plan's files under <out>/apply/. Returns the files written."""
    base = out_dir / APPLY_DIR
    base.mkdir(parents=True, exist_ok=True)
    written = []
    for plan in doc["plans"]:
        folder = base / plan["dir"]
        if folder.exists():
            shutil.rmtree(folder)           # ours: only this command writes under <out>/apply/<finding>/
        folder.mkdir(parents=True)
        plan["files"] = []
        total = len(plan["steps"])
        for s in plan["steps"]:
            (folder / s["file"]).write_text(sql_file(plan, s, total))
            plan["files"].append(f"{plan['dir']}/{s['file']}")
        for r in plan["rollback"]:
            if r["possible"] and r["sql"]:
                r["file"] = f"rollback_{_slug(r['when'])}.sql"
                (folder / r["file"]).write_text(f"-- codecop apply · {plan['finding']} · rollback · {r['when']}\n-- loses: {r['loses']}\n\n"
                                                + "".join(x + ";\n" for x in r["sql"]))
                plan["files"].append(f"{plan['dir']}/{r['file']}")
        p = plan.get("patch")
        if p:
            if p["diff"]:
                p["diff_file"] = "code.diff"
                (folder / "code.diff").write_text(p["diff"])
                plan["files"].append(f"{plan['dir']}/code.diff")
            elif p["new_sql"]:
                p["sql_file"] = "rewritten_query.sql"
                (folder / "rewritten_query.sql").write_text(f"-- codecop apply · {plan['finding']} · no diff: {p['reason']}\n"
                                                           f"-- call site: {p['site']['file']}:{p['site']['line']}\n\n{p['new_sql'].rstrip()}\n")
                plan["files"].append(f"{plan['dir']}/rewritten_query.sql")
        written += [base / f for f in plan["files"]]
    (base / PLAN_FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    return written + [base / PLAN_FILE]


def load(out_dir: Path) -> tuple[dict | None, dict | None]:
    """(plan.json, check.json) of an out dir, each None when it is not there."""
    return _optional(out_dir / APPLY_DIR / PLAN_FILE), _optional(out_dir / APPLY_DIR / CHECK_FILE)
