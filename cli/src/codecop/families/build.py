"""families.json: every source of a statement merged into the family of each run-time-built call site.

Sources, in order of evidence: production shapes placed on the site (any repository of the
organisation, tags, fragments; accumulated over pull snapshots), the static family (role-typed filling and arms), the
builder evaluated in isolation (pure slice, agent-written driver), and the statement the agent wrote when no driver was
possible. Same normalised text -> one variant, strongest basis. Then whether each variant plans (a plan gate's result,
when one ran) and its outcome (findings of a baseline pass, when one ran), and the roll-up to the site.

Stage files read from the out dir: inventory.json, db_workload.json (optional), families_snapshots.json (kept here),
families_evaluated.json (isolated runs), families_plan.json (plan gate), findings.json (outcomes).
Written: families.json.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import holes, model

FILE = "families.json"
SNAPSHOTS = "families_snapshots.json"
EVALUATED = "families_evaluated.json"
PLAN = "families_plan.json"
D_STATEMENTS = ("select", "insert", "update", "delete", "unknown", None)
PH = re.compile(r"«([^»]*)»")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def is_built(site: dict) -> bool:
    """A non-test query or write site whose SQL is only partly known before it runs (or not at all)."""
    if site.get("is_test") or site.get("role") == "test" or site.get("kind") == "sql_file" and "«" not in (site.get("sql") or ""):
        return False
    if site.get("statement") not in D_STATEMENTS:
        return False
    sql = site.get("sql") or ""
    return "«" in sql or not sql.strip() or site.get("resolution") in ("unresolved", "parameter") or bool(
        re.search(r"\{\{.*?\}\}|\{%.*?%\}|…", sql, re.S))


def mechanism(site: dict) -> str:
    """The mechanism class of a run-time-built site (mechanism.py owns the full classification)."""
    sql = site.get("sql") or ""
    if not sql.strip() or site.get("resolution") in ("unresolved", "parameter"):
        return "assembled_across_functions"
    roles = Counter(model.template_parts(sql) and [p["role"] for p in model.template_parts(sql)])
    if roles.get("table") or roles.get("column"):
        return "table_or_column_from_a_variable"
    if roles.get("list"):
        return "loop_built_lists"
    if roles.get("predicate") or roles.get("tail") or roles.get("order") or roles.get("cte") or any(
            p["expr"].startswith("or:") for p in model.template_parts(sql)):
        return "conditional_fragments"
    if set(roles) <= {"value"}:
        return "template_values_only"
    return "conditional_fragments"


# ---- production snapshots -------------------------------------------------------------------------------------

def accumulate(out_dir: Path, workload: dict | None) -> dict:
    """Fold this pull into families_snapshots.json and return the accumulated connections per engine.

    A pull of pg_stat_statements is cumulative since its `since`: a later pull with the same `since` replaces the
    earlier one. Pulls with a different `since` (a new reset, a ClickHouse window) add up, so a family keeps the
    variants an earlier window saw."""
    path = Path(out_dir) / SNAPSHOTS
    store = load(path, {}) or {}
    store.setdefault("schema_version", 1)
    engines = store.setdefault("engines", {})
    for engine, conn in ((workload or {}).get("connections") or {}).items():
        if not conn.get("queries"):
            continue
        e = engines.setdefault(engine, {"snapshots": {}})
        key = str(conn.get("since") or conn.get("window", {}).get("from") or (workload or {}).get("generated_at") or now())
        e["snapshots"][key] = {"pulled_at": (workload or {}).get("generated_at") or now(), "since": conn.get("since", ""),
                               "queries": [q for q in conn["queries"] if q.get("text")],
                               "meta": {k: conn.get(k) for k in ("engine", "source", "version", "window_hours", "top") if k in conn}}
    path.write_text(json.dumps(store))
    out = {}
    for engine, e in engines.items():
        merged: dict[str, dict] = {}
        for snap in e["snapshots"].values():
            for q in snap["queries"]:
                m = merged.get(q["hash"])
                if m is None:
                    merged[q["hash"]] = {**q, "snapshots": 1}
                else:
                    for k in ("executions", "read_bytes", "read_rows", "total_ms"):
                        m[k] = int(m.get(k) or 0) + int(q.get(k) or 0)
                    m["snapshots"] += 1
                    m["rank_by_bytes"] = min(int(m.get("rank_by_bytes") or 10**9), int(q.get("rank_by_bytes") or 10**9))
                    m["tags"] = (m.get("tags") or []) + [t for t in q.get("tags") or [] if t not in (m.get("tags") or [])]
        latest = max(e["snapshots"].values(), key=lambda s: s["pulled_at"])
        out[engine] = {**latest["meta"], "engine": engine, "since": min(s["since"] or "" for s in e["snapshots"].values()),
                       "snapshots": len(e["snapshots"]), "queries": list(merged.values())}
    return out


# ---- the build ----------------------------------------------------------------------------------------------

def build(out_dir: Path, *, root: Path | None = None, org: dict[str, dict] | None = None, settings: dict | None = None,
          fragments: bool = True, log=lambda msg: None) -> dict:
    """Write families.json for the scan in `out_dir`. `org`: {name: {"inventory": dict, "root": Path|None}} of the other
    repositories of the organisation (the scanned one is added as `own`)."""
    out_dir = Path(out_dir)
    cfg = settings or {}
    inv = load(out_dir / "inventory.json")
    if not inv:
        raise FileNotFoundError(f"no inventory.json in {out_dir}")
    root = Path(root or inv.get("repo", {}).get("root") or ".")
    own = inv.get("repo", {}).get("name") or "own"
    sites = [s for s in inv.get("call_sites") or [] if is_built(s)]
    log(f"{len(sites)} run-time-built call sites")
    fams: dict[str, dict] = {}
    src = holes.Source(root)
    for s in sites:
        f = model.family(s, mechanism=mechanism(s), parts=model.template_parts(s.get("sql")))
        if "«" in (s.get("sql") or ""):
            vs, fails = holes.fill(s, src, cfg.get("holes"))
            for v in vs:
                model.merge(f["variants"], v)
            for why in fails:
                model.add_unbuilt(f, "static filling", "run_time_part_not_resolved", why)
        elif not (s.get("sql") or "").strip():
            model.add_unbuilt(f, "any", "no_statement_text", s.get("expr") or "")
        fams[s["id"]] = f
    # production: every pulled statement of every engine placed on a site of any repository of the organisation
    production = {}
    workload = load(out_dir / "db_workload.json")
    conns = accumulate(out_dir, workload)
    if conns:
        from .locate import FragmentIndex, place
        inventories = {own: inv, **{n: o["inventory"] for n, o in (org or {}).items() if o.get("inventory")}}
        roots = {own: root, **{n: Path(o["root"]) for n, o in (org or {}).items() if o.get("root")}}
        index = FragmentIndex(roots, cfg.get("locate")) if fragments else None
        for engine, conn in conns.items():
            pl = place(engine, conn, inventories, index, own=own, settings=cfg.get("locate"))
            production[engine] = {"located": pl["located"], "snapshots": conn.get("snapshots", 1), "since": conn.get("since", ""),
                                  "builders": pl["builders"], "queries": pl["queries"]}
            by_id = {s["id"]: s for s in inv.get("call_sites") or []}
            for sid, rows in pl["by_site"].items():
                if sid not in fams:
                    continue        # a site with complete text: its statement is already the code's
                for r in rows:
                    v = model.variant(r["text"], "production", condition="seen in production", source=f"production:{r['grade']}",
                                      production={"hashes": [r["hash"]], "executions": r["executions"], "read_bytes": r["read_bytes"],
                                                  "how": r["grade"]})
                    model.merge(fams[sid]["variants"], v)
            for key, b in pl["builders"].items():
                fam = model.family({"id": "B:" + key, "file": b["file"], "line": 0, "symbol": b["fn"], "engine": engine},
                                   mechanism="builder", template="", kind="builder")
                qs = {q["hash"]: q for q in conn["queries"]}
                for h in b["hashes"]:
                    q = qs[h]
                    model.merge(fam["variants"], model.variant(q["text"], "production", condition="seen in production",
                                                               source="production:fragment",
                                                               production={"hashes": [h], "executions": int(q.get("executions") or 0),
                                                                           "read_bytes": int(q.get("read_bytes") or 0), "how": "fragment"}))
                fam["inherited_by"] = [s["id"] for s in by_id.values() if s.get("file") == b["file"] and not s.get("is_test")
                                       and re.split(r"[.:]+", s.get("symbol") or "")[-1] == b["fn"]]
                fams[fam["site"]["id"]] = fam
    # builders evaluated in isolation (slice, driver) and statements the agent wrote
    for row in (load(out_dir / EVALUATED, {}) or {}).get("sites", []):
        f = fams.get(row.get("site_id"))
        if f is None:
            continue
        for v in row.get("variants") or []:
            model.merge(f["variants"], model.variant(v["sql"], v["basis"], condition=v.get("condition", ""), source=v.get("source", "")))
        for u in row.get("unbuilt") or []:
            model.add_unbuilt(f, u.get("condition", ""), u.get("reason", ""), u.get("detail", ""))
    # plan gate and outcomes
    plan = (load(out_dir / PLAN, {}) or {}).get("variants", {})
    outcomes = outcomes_by_variant(load(out_dir / "findings.json", {}) or {})
    for sub in sorted(out_dir.glob("*/findings.json")):        # a multi-engine scan: each engine's findings
        outcomes.update({k: v for k, v in outcomes_by_variant(load(sub, {}) or {}).items() if k not in outcomes})
    small = SmallTables(load(out_dir / "db_catalog.json", {}) or {}, cfg.get("small_table_max_rows"))
    cap = int((cfg.get("model") or {}).get("max_variants", model.DEFAULTS["max_variants"]))
    for f in fams.values():
        f["variants"] = model.order(f["variants"])
        if len(f["variants"]) > cap:
            for v in f["variants"][cap:]:
                model.add_unbuilt(f, v.get("condition") or "", "over_cap", f"more than {cap} variants")
            f["variants"] = f["variants"][:cap]
        for v in f["variants"]:
            if v["id"] in plan:
                v["valid"] = plan[v["id"]]
            if v["id"] in outcomes:
                v["outcome"] = outcomes[v["id"]]
            elif (v.get("valid") or {}).get("planned"):
                o = small.outcome(v["sql"], f["site"].get("engine") or "")
                if o:
                    v["outcome"] = o
        model.rollup(f, cfg.get("model"))
    doc = {"schema_version": model.SCHEMA_VERSION, "generated_at": now(), "repo": {k: inv.get("repo", {}).get(k) for k in ("name", "commit", "branch")},
           "bases": [{"key": b, "label": model.BASIS_LABEL[b], "help": model.BASIS_HELP[b], "solid": b in model.SOLID} for b in model.BASES],
           "production": {e: {k: v for k, v in p.items() if k != "queries"} for e, p in production.items()},
           "summary": summary(list(fams.values())), "families": list(fams.values())}
    (out_dir / FILE).write_text(json.dumps(doc, indent=1))
    if production:
        (out_dir / "families_located.json").write_text(json.dumps({e: p["queries"] for e, p in production.items()}))
    return doc


class SmallTables:
    """"Nothing to gain" from the real catalog: a variant that plans and reads only tables the pulled catalog shows small
    (at most `small_table_max_rows`, blockers' confirm_small_table_max_rows by default). ClickHouse tables count only
    when the catalog has storage figures for them (parts or bytes), so an unknown size is never read as small."""

    def __init__(self, catalog: dict, max_rows: int | None = None):
        from ..blockers import DEFAULTS as B
        self.max_rows = int(max_rows if max_rows is not None else B["confirm_small_table_max_rows"])
        self.rows: dict[str, dict[str, int]] = {}
        for engine, conn in (catalog.get("connections") or {}).items():
            per = self.rows.setdefault(engine, {})
            for t in conn.get("tables") or []:
                if engine == "clickhouse" and not (t.get("parts") or t.get("bytes_on_disk")):
                    continue
                if t.get("rows") is None:
                    continue
                name = str(t.get("name") or "").lower()
                per[name] = max(per.get(name, 0), int(t["rows"]))

    def outcome(self, sql: str, engine: str) -> dict | None:
        per = self.rows.get(engine or "postgres")
        if not per:
            return None
        from ..sqlinfo import analyze
        info = analyze(sql, engine or "postgres", False)
        names = {t.split(".")[-1].strip('"`').lower() for t in info.tables}
        if not names or not all(n in per for n in names):
            return None
        rows = {n: per[n] for n in sorted(names)}
        if max(rows.values()) > self.max_rows:
            return None
        return {"state": "nothing_to_gain", "reason": "small_table", "from": "catalog",
                "evidence": {"basis": "catalog", "rows": rows, "max_rows": self.max_rows}}


def outcomes_by_variant(findings: dict) -> dict[str, dict]:
    """A finding benchmarked a statement: its outcome belongs to the variant with the same normalised text."""
    out = {}
    for x in findings.get("findings") or []:
        # the baseline pass writes the statement typed (`{p1:uuid}`); the variant's own text is its original_sql
        for sql in (x.get("baseline_sql"), x.get("original_sql")):
            if sql and x.get("outcome"):
                out.setdefault(model.variant_id(sql), x["outcome"])
    return out


def summary(fams: list[dict]) -> dict:
    sites = [f for f in fams if f["site"]["kind"] == "site"]
    with_stmt = [f for f in sites if f["variants"]]
    planned = [f for f in sites if model.valid_variants(f)]
    by_basis = Counter(v["basis"] for f in sites for v in f["variants"])
    best_basis = Counter(min((v["basis"] for v in f["variants"]), key=lambda b: model.RANK[b]) for f in with_stmt)
    exact = [f for f in with_stmt if any(v.get("exact") for v in f["variants"])]
    return {
        "sites": len(sites), "builders": len(fams) - len(sites),
        "with_statement": len(with_stmt), "with_exact_statement": len(exact), "with_planning_statement": len(planned),
        "variants": sum(len(f["variants"]) for f in sites), "unbuilt": sum(len(f["unbuilt"]) for f in sites),
        "variants_by_basis": dict(by_basis), "sites_by_best_basis": dict(best_basis),
        "rollup": dict(Counter(f["rollup"]["state"] for f in sites)),
        "reasons": dict(Counter(f["rollup"].get("reason") for f in sites if f["rollup"].get("reason"))),
        "by_mechanism": {m: {"sites": n, "with_statement": sum(1 for f in with_stmt if f["site"]["mechanism"] == m)}
                         for m, n in Counter(f["site"]["mechanism"] for f in sites).items()},
    }
