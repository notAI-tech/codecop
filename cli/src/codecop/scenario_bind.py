"""Scenario candidates bound to a statement the benchmark can run, the variants rules write for them, and how those
variants reach `codecop bench` and `codecop report` (scenarios.py has the detection).

A candidate is bound to, in this order: the observed candidate of the same pulled statement (observed.json, O-001), the
ranked candidate of the call site it is matched to exactly or through its template (rank.json, Q-001), or a statement
built here from production's text by the observed stage's own steps (fill, gate, values: `SB-001`, `sql_from:
query_log`). Its rule variants are added first to that statement's variants, each tagged with the candidate's
fingerprint (`scenario`), rule and change; the bench record keeps the tags, so the report reads each record against the
variant it measured (`align`).
"""

from __future__ import annotations

import copy
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import engines as engines_mod
from . import scenario_sql as Q
from .scenarios import TABLE_LEVEL, _info, _short, _workload_texts, settings_of


def _candidate_maps(rank: dict | None, observed: dict | None) -> tuple[dict, dict, dict]:
    by_site = {c["id"]: c for c in (rank or {}).get("candidates") or [] if c.get("sql_from") != "query_log"}
    by_hash, by_place = {}, {}
    for c in (observed or {}).get("candidates") or []:
        o = c.get("observed") or {}
        if o.get("hash"):
            by_hash.setdefault(str(o["hash"]), c)
        for sid in o.get("places") or [c.get("id")]:
            by_place.setdefault(sid, c)
    return by_site, by_hash, by_place


def _bound(c: dict, by_site: dict, by_hash: dict, by_place: dict) -> dict | None:
    st = c["statement"]
    if st["sql_from"] == "query_log":
        if st.get("hash") and st["hash"] in by_hash:
            return by_hash[st["hash"]]
        if st["located"] in ("exact", "template"):
            return next((by_site[s] for s in st["site_ids"] if s in by_site), None)
        return None
    sid = (st.get("site_ids") or [None])[0]
    return by_site.get(sid) or by_place.get(sid)


def _definition(name: str, rank: dict | None, facts, engine: str) -> str:
    for d in (rank or {}).get("table_definitions") or []:
        if _short(d["name"]).lower() == name.lower():
            return d.get("create_sql") or ""
    d = facts.definition(engine, name) if facts else None
    return (d or {}).get("create_sql") or ""


def variants_for(c: dict, bound: dict, tables: dict, rank: dict | None, facts, cfg: dict) -> list[dict]:
    """The variants rules write for one candidate, from the baseline of the statement it is bound to."""
    eng = c["statement"].get("engine") or "clickhouse"
    sql = bound.get("baseline_sql") or ""
    out: list[dict] = []
    infos = [i for i in (_info(tables, n) for n in bound.get("tables") or []) if i is not None]
    safe = set(cfg["key_safe_functions"]) if eng == "clickhouse" else set()

    def add(kind: str, change: str, rule: str, new_sql: str | None, setup: list[str] | None, note: str, table_level: bool = False):
        if not new_sql or any(v["sql"] == new_sql and v.get("setup_sql") == (setup or []) for v in out):
            return
        out.append({"kind": kind, "sql": new_sql, "setup_sql": setup or [], "same_results": True, "change": change, "rule": rule,
                    "scenario": c["fingerprint"], "origin": "scenario", "rationale": note, "table_level": table_level, "tradeoffs": []})

    changes = {x["change"] for x in c["changes"] if x["proof"] == "sandbox"}
    if eng == "postgres":
        # empty reads on PostgreSQL: a cheap existence probe (query) and an index that serves the predicate (table-level)
        made = 0
        for info in sorted(infos, key=lambda i: -(i.rows or 0)):
            if "probe_before_wide_read" in changes:
                got = Q.pg_probe_first(sql, info)
                if got:
                    add("rewrite", "probe_before_wide_read", "empty_runs", got[0], [], got[1])
            if "index_for_filter" in changes and made < cfg["max_table_variants"]:
                name = next((d["name"] for d in (rank or {}).get("table_definitions") or [] if _short(d["name"]).lower() == info.name.lower()), info.name)
                create = _definition(info.name, rank, facts, eng)
                got = Q.pg_index_for_filter(sql, info, create, name) if create else None
                if got:
                    add("index", "index_for_filter", "empty_runs", sql, got[0], got[1], True)
                    made += 1
        return out
    for info in infos:
        if "filter_first_prewhere" in changes and eng == "clickhouse":
            got = Q.prewhere_keys(sql, eng, info)
            if got:
                add("rewrite", "filter_first_prewhere", "empty_runs", got[0], [], got[1])
        if "probe_before_wide_read" in changes and eng == "clickhouse":
            got = Q.probe_first(sql, eng, info)
            if got:
                add("rewrite", "probe_before_wide_read", "empty_runs", got[0], [], got[1])
        if "unwrap_key_column" in changes:
            got = Q.unwrap_identity(sql, eng, info, safe)
            if got:
                add("rewrite", "unwrap_key_column", "key_wrapped", got[0], [], got[1])
        if "late_materialization" in changes:
            got = Q.late_materialize(sql, eng, info)
            if got:
                add("rewrite", "late_materialization", "wide_before_limit", got[0], [], got[1])
    if "drop_inner_order" in changes:
        got = Q.count_without_inner_order(sql, eng)
        if got:
            add("rewrite", "drop_inner_order", "count_over_sorted_subquery", got[0], [], got[1])
    if changes & {"skip_index", "projection", "sorting_key"} and eng == "clickhouse":
        first = next((e.get("table") for e in c["evidence"] if e["rule"] == "reads_far_above_returns"), None)
        _table_variants(bound, infos, rank, facts, cfg, add, first)
    if "read_narrow_copy" in changes and eng == "clickhouse" and facts:
        for e in c["evidence"]:
            if e["rule"] == "narrow_copy" and not e.get("not_verified"):
                got = _copy_variant(e, sql, eng, facts)
                if got:
                    add("materialized_view", "read_narrow_copy", "narrow_copy", got[0], got[1], got[2])
    return out


def _table_variants(bound, infos, rank, facts, cfg, add, first_table) -> None:
    """A skip index on the first filter column the key does not serve (a range column first), a projection and a
    re-keyed copy whose key starts with the filters' wanted prefix (equality columns, then the first range column)."""
    from .access import table_access
    from .blockers import _wanted_prefix
    sql = bound.get("baseline_sql") or ""
    made = 0
    for info in sorted(infos, key=lambda i: (i.name != first_table, -(i.rows or 0))):
        create = _definition(info.name, rank, facts, "clickhouse")
        if not create:
            continue
        try:
            a = table_access(create, info.name, sql)
        except Exception:   # a definition the access analysis can not read: no variant, never a guess
            continue
        filters = [f for f in a.get("filters") or [] if f.get("op") in ("eq", "in", "range")]
        unserved = [f for f in filters if f.get("key") in ("none", "skipped", "partition")]
        if not unserved:
            continue
        f0 = next((f for f in unserved if f["op"] == "range"), unserved[0])
        setup, kind = Q.skip_index_setup(info.name, f0["column"], f0["op"], info.columns.get(f0["column"], ""))
        add("skip_index", "skip_index", "reads_far_above_returns", sql, setup,
            f"a {kind} skip index on {f0['column']}, which the sorting key does not serve", True)
        made += 1
        prefix = _wanted_prefix(filters)
        if prefix and prefix != info.sorting_key[:len(prefix)] and made < cfg["max_table_variants"]:
            add("projection", "projection", "reads_far_above_returns", sql, Q.projection_setup(info.name, prefix),
                f"a projection ordered by ({', '.join(prefix)})", True)
            made += 1
            rk = Q.rekey_setup(info, create, prefix)
            if rk and made < cfg["max_table_variants"]:
                add("ordering_key", "sorting_key", "reads_far_above_returns", Q.rename_table(sql, "clickhouse", info.name, rk[1]), rk[0],
                    f"a copy whose sorting key starts with ({', '.join(prefix)})", True)
                made += 1
        if made >= cfg["max_table_variants"]:
            break


def _copy_variant(e: dict, sql: str, eng: str, facts) -> tuple[str, list[str], str] | None:
    """Read the narrow copy instead. In the sandbox the copy is built from the generated source rows through the view's
    own SELECT, so the rewrite is proved on a copy known to be complete; production's completeness is what the catalog
    showed (`verified`)."""
    from .observed import _databases, strip_databases
    mv = facts.tables("clickhouse").get(e["view"]) or {}
    target = facts.definition("clickhouse", e["copy"])
    body = re.search(r"\bAS\s+(SELECT\b.*)$", mv.get("create_sql") or "", re.I | re.S)
    if not target or not body:
        return None
    twin = f"{e['copy']}__codecop_twin"
    create = re.sub(r"^(\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)[`\"\w.]+", lambda m: m.group(1) + twin, target["create_sql"], count=1, flags=re.I)
    new_sql = Q.rename_table(sql, eng, e["table"], twin)
    if not new_sql:
        return None
    return new_sql, [create, f"INSERT INTO {twin} {strip_databases(body.group(1), _databases(facts.catalog))}"], \
        f"reads {e['copy']}, the view {e['view']}'s target, instead of {e['table']}"


def runnable(st: dict, facts, inventory: dict | None, engine: str, finding: str, dyn: dict) -> tuple[dict | None, str]:
    """A benchmark candidate built from production's statement, for a scenario candidate no ranked or observed
    candidate covers. (candidate, '') or (None, the gate's reason)."""
    from . import observed as O
    from .realdb import match as match_mod
    m = facts.match(engine) or {}
    q = next((x for x in m.get("queries") or [] if str(x.get("hash")) == st["hash"]), None)
    w = _workload_texts(facts, engine).get(st["hash"]) or {}
    text = w.get("text") or ""
    if q is None or not text:
        return None, "no_text"
    if match_mod.TEMP_TABLE.search(text):
        return None, "external_data"
    if w.get("text_truncated") and len(text) >= int(w.get("text_max_chars") or O.TEXT_CUT_BEFORE_SETTING):
        return None, "text_cut_at_limit"
    tables = sorted(match_mod.short_tables(q.get("tables") or w.get("tables") or []))
    user = [t for t in tables if not (t.startswith("system") or t in ("one", "numbers"))]
    if not user or any(facts.definition(engine, t) is None for t in user):
        return None, "table_not_in_catalog"
    clean = O.strip_databases(text, O._databases(facts.catalog))
    columns = O._columns_of(facts, engine, user)
    sites = {c["id"]: c for c in (inventory or {}).get("call_sites") or [] if c.get("id")}
    places = [sites[s] for s in st["site_ids"] if s in sites]
    code = [p["sql"] for p in places if p.get("sql")] if st["located"] in ("exact", "template") else []
    built = O.runnable(clean, code or [""], columns, neutral_values=dyn["neutral_values"], least=1 if code else 3)
    g = O.gate(built["sql"], text, w.get("tables") or q.get("tables") or [])
    if not g["ok"]:
        return None, g["reason"]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    values, notes = O.choose_values(built["params"], columns, finding, now=now, window_hours=float(dyn["time_window_hours"]))
    site = places[0] if places else {}
    total = int((m.get("workload") or {}).get("read_bytes") or 0)
    place = f"{site['file'].split('/')[-1]}:{site.get('line', 0)}" if site else "a statement with no place in code"
    cand = {
        "finding": finding, "id": site.get("id") or f"shape-{st['hash']}", "title": f"Production statement of {place} (built for a scenario)",
        "severity": "medium", "confidence": "high" if st["located"] in O.PLACES else "medium",
        "baseline_sql": built["sql"], "params": values, "tables": user, "variants": [], "causes": [],
        "assumptions": ["the statement is the one production ran (query log); values are chosen, the log has none"] + built["notes"] + notes,
        "origin": {"role": site.get("role") or "unknown", "kind": ((site.get("origins") or [{}])[0]).get("kind", "unknown"),
                   "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in (site.get("origins") or [])[:3]],
                   "path": [], "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": bool(site.get("in_loop")),
                                             "cache_seconds": 0, "note": ""}, "verified": False},
        "site": {"file": site.get("file", ""), "line": site.get("line", 0), "symbol": site.get("symbol", ""), "sink": site.get("sink", ""),
                 "resolution": site.get("resolution", ""), "flags": site.get("flags") or [], "sql_hash": site.get("sql_hash", ""),
                 "same_sql_sites": 1, "score": 0.0, "role": site.get("role") or "unknown", "origins": site.get("origins") or [],
                 "origin_count": site.get("origin_count", 0)},
        "original_sql": site.get("sql") or "", "sql_from": "query_log", "located": st["located"] if st["located"] in O.LOCATED else "none",
        "observed": {"hash": st["hash"], "located": st["located"], "how": q.get("how") or "", "window_hours": m.get("window_hours"),
                     "executions": int(q.get("executions") or 0), "read_bytes": int(q.get("read_bytes") or 0),
                     "share_of_read_bytes": round(int(q.get("read_bytes") or 0) / total, 6) if total else 0.0,
                     "share_of_site_bytes": 1.0, "shapes_of_site": 1, "places": list(st["site_ids"]), "pieces": [], "joining_function": None,
                     "fixed_share": None, "fragments": [], "fragments_text": [], "filled": built["filled"],
                     "params": {k: {x: v[x] for x in ("type", "column", "op", "source", "clause") if v.get(x) is not None}
                                for k, v in built["params"].items()},
                     "text_chars": len(text),
                     "production": {**{k: q[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "read_bytes",
                                                         "executions", "aggregate", *match_mod.SPREAD_KEYS) if q.get(k) is not None},
                                    **({"max_bytes_read_per_run": int(w["max_read_bytes"])} if w.get("max_read_bytes") else {})},
                     "normalized_text": clean[:200_000]},
        "built_for": "scenario",
    }
    return cand, ""


def bind(doc: dict, inventory: dict | None, facts=None, rank: dict | None = None, observed: dict | None = None,
         engine: str = "clickhouse", dynamic: dict | None = None, previous: dict | None = None) -> dict:
    """Bind every candidate and write its rule variants: candidates[].bench {finding, built, why_not}, variants[]; and
    `runnable`, the statements built here (SB-001...; a statement keeps its id across runs through `previous`)."""
    from .observed import settings_of as dyn_settings
    cfg = doc.get("settings") or settings_of(None)
    dyn = dyn_settings(dynamic)
    tables = Q.tables_from_inventory(inventory or {})
    if facts:
        tables.update(Q.tables_from_catalog(facts, engine))
    by_site, by_hash, by_place = _candidate_maps(rank, observed)
    asked = {c["fingerprint"]: c for c in (previous or {}).get("candidates") or [] if c.get("agent_asked")}
    ids = {str((r.get("observed") or {}).get("hash")): r["finding"] for r in (previous or {}).get("runnable") or []}
    used_ids = set(ids.values())
    want = []
    for c in doc["candidates"]:
        old = asked.get(c["fingerprint"])
        if old:
            c["agent_asked"], c["agent_variants"] = True, old.get("agent_variants") or []
        b = _bound(c, by_site, by_hash, by_place)
        provable = any(x["proof"] == "sandbox" for x in c["changes"]) or bool(c.get("agent_variants"))
        if b is None and provable and c["statement"]["sql_from"] == "query_log" and facts and cfg.get("build_runnable", True) \
                and c["statement"].get("engine") == engine:
            want.append(c)
        c["bench"] = {"finding": b["finding"] if b else None, "built": False,
                      "why_not": None if b else ("not_provable" if not provable else "not_a_candidate")}
        if not b and (c["statement"].get("engine") or "") not in ("", *engines_mod.supported()):
            c["bench"]["why_not"] = "engine_not_benchmarkable"      # an engine CodeCop has no sandbox for (MySQL, say)
    want.sort(key=lambda c: -int((c["measured"] or {}).get("read_bytes") or 0))
    built: dict[str, dict] = {}
    failed: dict[str, str] = {}
    limit = int(cfg.get("max_runnable", 40))
    n = 0
    for c in want:
        h = c["statement"]["hash"]
        if h in built:
            c["bench"].update(finding=built[h]["finding"], built=True, why_not=None)
            continue
        if h in failed:
            c["bench"]["why_not"] = failed[h]
            continue
        if len(built) >= limit:
            c["bench"]["why_not"] = "over_max_runnable"
            continue
        finding = ids.get(h)
        if finding is None:
            n += 1
            while f"SB-{n:03d}" in used_ids:
                n += 1
            finding = f"SB-{n:03d}"
        used_ids.add(finding)
        cand, why = runnable(c["statement"], facts, inventory, engine, finding, dyn)
        if cand is None:
            failed[h] = why
            c["bench"]["why_not"] = why
            continue
        built[h] = cand
        c["bench"].update(finding=cand["finding"], built=True, why_not=None)
    doc["runnable"] = list(built.values())
    by_finding = {**{x["finding"]: x for x in (rank or {}).get("candidates") or []},
                  **{x["finding"]: x for x in (observed or {}).get("candidates") or []}, **{x["finding"]: x for x in built.values()}}
    for c in doc["candidates"]:
        b = by_finding.get(c["bench"]["finding"]) if c["bench"]["finding"] else None
        c["variants"] = variants_for(c, b, tables, rank, facts, cfg) if b else []
        c["variants"] += [{**v, "scenario": c["fingerprint"], "origin": "scenario_agent", "change": v.get("change") or "agent_variant",
                           "table_level": v.get("kind") in TABLE_LEVEL} for v in c.get("agent_variants") or [] if v.get("sql")]
        if b and not c["variants"] and c["bench"]["why_not"] is None:
            c["bench"]["why_not"] = "no_rule_variant"
    s = doc.setdefault("summary", {})
    s["bound"] = sum(1 for c in doc["candidates"] if c["bench"]["finding"])
    s["with_variants"] = sum(1 for c in doc["candidates"] if c["variants"])
    s["runnable_built"] = len(built)
    s["not_bound"] = dict(sorted(((k, sum(1 for c in doc["candidates"] if c["bench"]["why_not"] == k))
                                  for k in {c["bench"]["why_not"] for c in doc["candidates"] if c["bench"]["why_not"]}), key=lambda kv: -kv[1]))
    return doc


def _variant_key(v: dict) -> tuple:
    return (v.get("scenario"), v.get("change"), v.get("kind"))


def attach(rank: dict | None, doc: dict | None, scenarios_only: bool = False) -> dict | None:
    """rank.json (already with the observed candidates) with the scenario variants added, first, to the statements they
    are bound to, and the statements built for the scenarios added. `scenarios_only`: only the candidates that carry a
    scenario variant, with only those variants (a bench of the scenarios alone). A copy."""
    if rank is None and not (doc or {}).get("runnable"):
        return rank
    rank = copy.deepcopy(rank) if rank else {"engine": "clickhouse", "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    if not doc:
        return rank
    extra: dict[str, list[dict]] = defaultdict(list)
    for c in doc.get("candidates") or []:
        f = (c.get("bench") or {}).get("finding")
        for v in c.get("variants") or []:
            if f and _variant_key(v) not in {_variant_key(x) for x in extra[f]}:
                extra[f].append({k: x for k, x in v.items() if k != "table_level"})
    have = {c["finding"] for c in rank.get("candidates") or []}
    for r in doc.get("runnable") or []:
        if r["finding"] not in have:
            rank.setdefault("candidates", []).append(copy.deepcopy(r))
    out = []
    for c in rank.get("candidates") or []:
        mine = extra.get(c["finding"]) or []
        if scenarios_only:
            if not mine:
                continue
            c["variants"] = mine
        else:
            c["variants"] = mine + [v for v in c.get("variants") or [] if not v.get("scenario")]
        out.append(c)
    rank["candidates"] = out
    if scenarios_only:
        used = {_short(t).lower() for c in out for t in c.get("tables") or []}
        rank["table_definitions"] = [d for d in rank.get("table_definitions") or [] if _short(d["name"]).lower() in used]
    return rank


def align(rank: dict | None, doc: dict | None, bench: dict | None) -> dict | None:
    """rank.json with each candidate's variants in the order its bench record measured them: a record tagged with a
    scenario takes that scenario's variant, an untagged one the next variant the agent proposed; the variants not
    measured follow. The report then reads every bench record against the variant it measured."""
    scales = (bench or {}).get("scales") or []
    records = {f["finding"]: f for f in (scales[-1].get("findings") if scales else None) or []}
    if scales and doc:
        # a statement built for a scenario is a finding only when the bench measured it
        doc = {**doc, "runnable": [r for r in doc.get("runnable") or [] if r["finding"] in records]}
    attached = attach(rank, doc)
    if attached is None:
        return None
    for c in attached.get("candidates") or []:
        rec = records.get(c["finding"])
        if not rec:
            if scales:
                c["variants"] = [v for v in c["variants"] if not v.get("scenario")]     # not in this bench: not shown as untested
            continue
        scen = {_variant_key(v): v for v in c["variants"] if v.get("scenario")}
        agent = [v for v in c["variants"] if not v.get("scenario")]
        ordered, used = [], set()
        for r in rec.get("variants") or []:
            if r.get("scenario"):
                key = (r.get("scenario"), r.get("change"), r.get("kind"))
                v = scen.get(key) or {"kind": r.get("kind"), "sql": "", "setup_sql": [], "same_results": True, "scenario": r.get("scenario"),
                                       "change": r.get("change"), "rule": r.get("rule"), "origin": "scenario", "stale": True}
                used.add(key)
            else:
                v = agent.pop(0) if agent else {"kind": r.get("kind"), "sql": "", "setup_sql": [], "same_results": True, "stale": True}
            ordered.append(v)
        c["variants"] = ordered + agent       # a scenario variant this bench did not measure is left out
    return attached


def complete_nested(profile: dict | None, facts, engine: str) -> list[str]:
    """Every column of a Nested structure gets a generator once one of them has one: the arrays of one structure must
    have one length, and a profiled column (one element) beside a default one (none) is refused by the server
    (SIZES_OF_ARRAYS_DONT_MATCH). Changes `profile` in place; returns a note per table."""
    from .catalog_profile import _days_back, column_spec
    notes = []
    real = facts.tables(engine) if facts else {}
    for t in (profile or {}).get("tables") or []:
        cols = (real.get(t["name"]) or {}).get("columns") or []
        have = {c["name"] for c in t.get("columns") or []}
        groups = {n.split(".", 1)[0] for n in have if "." in n}
        missing = [c for c in cols if "." in c["name"] and c["name"].split(".", 1)[0] in groups and c["name"] not in have]
        if not missing:
            continue
        rows = int((real.get(t["name"]) or {}).get("rows") or 0)
        for c in missing:
            t.setdefault("columns", []).append(column_spec(c, rows, sorting=[], days_back=_days_back(real.get(t["name"]) or {}), literals=None))
        notes.append(f"{t['name']}: {len(missing)} columns of a Nested structure profiled too (their arrays must have one length)")
    return notes


GATE_REASONS = ("shape_differs", "value_type_open", "identifier_masked", "external_data", "text_cut_at_limit", "no_text",
                "ambiguous_template", "table_not_in_catalog")
AGENT_NEXT_STEP = "ask_agent_for_scenario_variants"


def outcomes(doc: dict, rank: dict | None, bench: dict | None, settings: dict | None = None) -> dict:
    """Each scenario candidate in one of the four states (blockers.py), from its own variants' bench records only; and
    what each of its variants measured. Changes `doc` in place (candidates[].outcome, candidates[].measured_variants,
    summary.states) and returns it.

      a variant was benchmarked      blockers.candidate_outcome over this candidate's variants alone: Fixed only on a
                                     verified win (a table-level one also within its measured insert cost)
      no variant, the agent could    Could not be judged, `variants_not_asked` (next step: the paid step)
      production's text not runnable Could not be judged, `assembled_shape_rejected` with the gate's reason
      no statement to run            Could not be judged, `not_a_candidate`
      evidence or trade-off only     Could not be judged, `evidence_only` (the change is to the application or a table
                                     whose equivalence the catalog can not show)"""
    from . import blockers as B
    from . import engines
    cfg = B.settings_of(settings)
    scales = (bench or {}).get("scales") or []
    largest = scales[-1] if scales else {}
    records = {f["finding"]: f for f in largest.get("findings") or []}
    cands = {c["finding"]: c for c in (rank or {}).get("candidates") or []}
    definitions = {B.short(d["name"]): d for d in (rank or {}).get("table_definitions") or []}
    rows = B.table_rows_of(largest)
    engine = (rank or {}).get("engine") or (bench or {}).get("engine") or "clickhouse"
    floors = B.engine_floors(engine, bench) if bench else (0, 0)
    for c in doc.get("candidates") or []:
        fp = c["fingerprint"]
        finding = (c.get("bench") or {}).get("finding")
        why = (c.get("bench") or {}).get("why_not")
        kinds = {x["proof"] for x in c["changes"]}
        c["measured_variants"] = []
        if not c.get("variants"):
            if not kinds & {"sandbox", "needs_agent"}:
                c["outcome"] = B.outcome("not_judged", "evidence_only", "run", {"proofs": sorted(kinds)})
            elif finding and "needs_agent" in kinds and not c.get("agent_asked"):
                c["outcome"] = B.outcome("not_judged", "variants_not_asked", "run", {"next_step": AGENT_NEXT_STEP})
            elif why == "engine_not_benchmarkable":
                c["outcome"] = B.outcome("not_judged", "engine_not_benchmarkable", "run", {"engine": c["statement"].get("engine")})
            elif why in GATE_REASONS:
                c["outcome"] = B.outcome("not_judged", "assembled_shape_rejected", "run", {"gate": {"reason": why}, "next_step": "none_codecop_side"})
            elif why in ("not_a_candidate", "over_max_runnable") or (why == "not_provable" and "needs_agent" in kinds):
                c["outcome"] = B.outcome("not_judged", "not_a_candidate", "run", {"why": why, **({"next_step": AGENT_NEXT_STEP} if "needs_agent" in kinds else {})})
            else:
                c["outcome"] = B.outcome("not_judged", "evidence_only", "run", {"proofs": sorted(kinds)})
            continue
        rec = records.get(finding)
        cand = cands.get(finding)
        if not scales or rec is None or cand is None:
            c["outcome"] = B.outcome("not_judged", "bench_not_run", "run")
            continue
        mine = [r for r in rec.get("variants") or [] if r.get("scenario") == fp]
        if not mine and rec.get("variants") is not None and not rec.get("not_benchmarked") and (rec.get("baseline") or {}).get("ok"):
            c["outcome"] = B.outcome("not_judged", "bench_not_run", "run", {"why": "variants_not_in_this_bench"})
            continue
        proposed = {(_variant_key(v)): v for v in cand.get("variants") or [] if v.get("scenario") == fp}
        normalized = []
        for r in mine:
            v = proposed.get((r.get("scenario"), r.get("change"), r.get("kind"))) or {}
            normalized.append({"kind": r.get("kind"), "verdict": r.get("verdict") or "untested", "same_results": v.get("same_results", True),
                               "results_match": r.get("results_match"), "compared": r.get("compared") or "", "sql": v.get("sql") or "",
                               "reason": r.get("reason") or "", "var": r.get("measurement"),
                               **({"insert_cost": r["insert_cost"]} if r.get("insert_cost") else {})})
            base = (rec.get("baseline") or {})
            m = r.get("measurement") or {}
            c["measured_variants"].append({
                "change": r.get("change"), "kind": r.get("kind"), "verdict": r.get("verdict"), "reason": (r.get("reason") or "")[:300],
                "rows_ratio": B._ratio(m.get("read_rows"), base.get("read_rows")) if m.get("ok") else None,
                "bytes_ratio": B._ratio(m.get("read_bytes"), base.get("read_bytes")) if m.get("ok") else None,
                "results_match": r.get("results_match"),
                **({run: {k: r[run].get(k) for k in ("verdict", "reason") if k in r[run]} for run in ("typical", "heavy") if isinstance(r.get(run), dict)}),
                **({"heavy_bytes_ratio": B._ratio((r["heavy"].get("measurement") or {}).get("read_bytes"),
                                                  ((rec.get("fidelity") or {}).get("heavy") or {}).get("measured", {}).get("read_bytes"))}
                   if isinstance(r.get("heavy"), dict) and r["heavy"].get("measurement") else {}),
                **({"insert_cost": r["insert_cost"]} if r.get("insert_cost") else {})})
        access = []
        for t in cand.get("tables") or []:
            d = definitions.get(B.short(t))
            if d and d.get("create_sql"):
                try:
                    access.append(engines.get(engine).table_access(d["create_sql"], d["name"], cand["baseline_sql"], None))
                except Exception:       # a definition the access analysis can not read is no evidence either way
                    continue
        filtered = {**rec, "variants": mine}
        c["outcome"] = B.candidate_outcome(engine, cand, filtered, normalized, access, rows, definitions, cfg, floors, benched=True)
        if rec.get("variants_on"):
            c["outcome"]["evidence"]["variants_on"] = rec["variants_on"]
    states = Counter(c["outcome"]["state"] for c in doc.get("candidates") or [] if c.get("outcome"))
    doc.setdefault("summary", {})["states"] = {s: states.get(s, 0) for s in B.STATES}
    doc["summary"]["reasons"] = dict(Counter(c["outcome"]["reason"] for c in doc.get("candidates") or [] if c.get("outcome")).most_common())
    return doc

