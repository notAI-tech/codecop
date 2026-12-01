"""Scan-group and loop members made runnable by rule, before the benchmark builds its tables. Local: no database, no agent.

A scan group (groups.py) or a loop pattern (patterns.py) is benchmarked from its members' candidates: a ranked one
(rank.json), an observed one (observed.json). A member the agent never ranked had none, so the group or loop was not
judged (`group_member_not_runnable`, `loop_member_not_runnable`, "a table it reads is not loaded in the sandbox"). With a pulled catalog, two forms are
runnable by rule:

  code       the member's own SQL, fixed text in the code (resolution literal or constant, a SELECT with no run-time
             part), on tables of the pulled catalog: every `$n` typed from the column it is compared with (observed.runnable
             on the code's own text), values chosen as for an observed statement (observed.choose_values).
  query_log  the statement production ran for a member the pull holds with no place in code: built as an observed
             statement (fill from the catalog, the gate, values), whatever its share of the bytes read.

Each is a candidate of its own (`M-001`, `sql_from` code, or `OM-001`, `sql_from` query_log): catalog_profile.augment
adds its tables' real definitions and a profile from the catalog, and bench measures it like any other; the group and
loop benchmarks then find it by its call site or its shape. A member that is not built says why (`why`). PostgreSQL
only: ClickHouse members are built per scenario and advisor table (scenario_bind, advisor_ch). Settings under
`[members]` in codecop.toml: build (default true), max_candidates (default 300, heaviest measured first).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone

DEFAULTS = {"build": True, "max_candidates": 300}
ENGINES = ("postgres",)


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k == "build" and isinstance(v, bool):
            out[k] = v
        elif k == "max_candidates" and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    return out


def wanted(groups_doc: dict | None, patterns_doc: dict | None, engine: str, loop_settings: dict | None = None) -> list[dict]:
    """The members of this engine's groups and qualifying loops: [{key, site_id, hash, sql_from, located, measured, of}]."""
    from . import loopbench
    out: dict[str, dict] = {}
    for g in (groups_doc or {}).get("groups") or []:
        if (g.get("engine") or "") != engine:
            continue
        for m in g.get("members") or []:
            key = f"h:{m['hash']}" if m.get("sql_from") == "query_log" and m.get("hash") else f"s:{(m.get('site_ids') or [None])[0]}"
            out.setdefault(key, {"key": key, "site_id": (m.get("site_ids") or [None])[0], "hash": m.get("hash"), "sql_from": m.get("sql_from"),
                                 "located": m.get("located"), "measured": m.get("measured"), "of": set()})["of"].add(g["id"])
    cfg = loopbench.settings_of(loop_settings)
    for p in (patterns_doc or {}).get("patterns") or []:
        ok, _ = loopbench.qualify(p, cfg)
        if not ok:
            continue
        for m in loopbench.qualifying_members(p):
            if (m.get("engine") or engine) != engine:
                continue
            key = f"s:{m['site_id']}"
            out.setdefault(key, {"key": key, "site_id": m["site_id"], "hash": None, "sql_from": "code", "located": "site",
                                 "measured": m.get("measured"), "of": set()})["of"].add(p["id"])
    return sorted(out.values(), key=lambda m: (-int((m.get("measured") or {}).get("read_bytes") or 0), m["key"]))


def _covered(rank: dict | None) -> tuple[set[str], set[str]]:
    sites, hashes = set(), set()
    for c in (rank or {}).get("candidates") or []:
        if c.get("sql_from") != "query_log" and c.get("id") and c.get("baseline_sql"):
            sites.add(str(c["id"]))
        h = (c.get("observed") or {}).get("hash")
        if h and c.get("baseline_sql"):
            hashes.add(str(h))
        for sid in (c.get("observed") or {}).get("places") or []:
            sites.add(str(sid))
    return sites, hashes


def code_candidate(site: dict, facts, engine: str, finding: str, dyn: dict) -> tuple[dict | None, str]:
    """A member's own fixed SQL as a candidate, typed from the pulled catalog. (candidate, '') or (None, why not)."""
    from . import observed as O
    from .realdb import match as match_mod
    sql = site.get("sql") or ""
    if site.get("resolution") not in ("literal", "constant") or not sql.strip():
        return None, "the statement is not fixed text in the code"
    if site.get("statement") != "select" or not O.is_read(sql):
        return None, "not a read: candidates are reads only"
    if O.has_fragment(sql):
        return None, "the statement has run-time parts"
    tables = O.tables_of(sql, site.get("tables") or [], engine)
    user = [t for t in tables if not O.catalog_table(t, sql)]
    if not user:
        return None, "it reads no table of the pulled catalog (a server call such as pg_notify, not a read)"
    missing = [t for t in user if facts.definition(engine, t) is None]
    if missing:
        return None, f"no loadable definition for {', '.join(missing[:4])} in the pulled catalog"
    columns = O._columns_of(facts, engine, user)
    built = O.runnable(sql, [], columns, neutral_values=dyn["neutral_values"], engine=engine, window_hours=float(dyn["time_window_hours"]))
    g = O.gate(built["sql"], sql, [])
    if not g["ok"] and g["reason"] in ("value_type_open", "identifier_masked"):
        return None, f"a parameter could not be typed from the catalog ({g['reason'].replace('_', ' ')})"
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    values, notes = O.choose_values(built["params"], O.value_columns(columns, engine), finding, now=now, window_hours=float(dyn["time_window_hours"]))
    return {
        "finding": finding, "id": site.get("id"), "title": f"Statement of {str(site.get('file', '')).split('/')[-1]}:{site.get('line', 0)} (a group or loop member)",
        "severity": "medium", "confidence": "high", "baseline_sql": built["sql"], "params": values, "tables": user, "variants": [], "causes": [],
        "assumptions": ["the code's own SQL, made runnable by rule: every parameter typed from the column of the pulled catalog it is "
                        "compared with; values are chosen"] + built["notes"] + notes,
        "origin": {"role": site.get("role") or "unknown", "kind": ((site.get("origins") or [{}])[0]).get("kind", "unknown"),
                   "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in (site.get("origins") or [])[:3]],
                   "path": [], "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": bool(site.get("in_loop")),
                                             "cache_seconds": 0, "note": ""}, "verified": False},
        "site": {**{k: site.get(k) for k in ("file", "line", "symbol", "sink", "resolution", "flags", "sql_hash")},
                 "same_sql_sites": 1, "score": 0.0, "role": site.get("role") or "unknown", "origins": site.get("origins") or [],
                 "origin_count": site.get("origin_count", 0)},
        "original_sql": sql, "sql_from": "code", "located": "site", "built_for": "member",
        "observed": {"params": {k: {x: v[x] for x in ("type", "column", "op", "source", "clause", "time", "bound") if v.get(x) is not None}
                                for k, v in built["params"].items()}, "time_window_hours": float(dyn["time_window_hours"]),
                     "filled": built["filled"]},
    }, ""


def build(inventory: dict | None, groups_doc: dict | None, patterns_doc: dict | None, rank: dict | None, facts, engine: str,
          settings: dict | None = None, dynamic: dict | None = None, loop_settings: dict | None = None) -> tuple[list[dict], dict]:
    """(candidates, report) for the members of groups and loops that no candidate covers. report: {wanted, covered,
    built: {code, query_log}, not_built: {why: n}, over_max}."""
    from . import observed as O
    cfg = settings_of(settings)
    dyn = O.settings_of(dynamic)
    report = {"wanted": 0, "covered": 0, "built": {"code": 0, "query_log": 0}, "not_built": {}, "over_max": 0, "why_by_site": {}}
    if not cfg["build"] or engine not in ENGINES or facts is None:
        return [], report
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or [] if s.get("id")}
    covered_sites, covered_hashes = _covered(rank)
    want = wanted(groups_doc, patterns_doc, engine, loop_settings)
    report["wanted"] = len(want)
    why: Counter = Counter()
    out: list[dict] = []
    shapes = []
    for m in want:
        if (m["hash"] and str(m["hash"]) in covered_hashes) or (m["sql_from"] != "query_log" and str(m["site_id"]) in covered_sites):
            report["covered"] += 1
            continue
        if len(out) + len(shapes) >= cfg["max_candidates"]:
            report["over_max"] += 1
            continue
        if m["sql_from"] == "query_log" and m.get("hash"):
            shapes.append(str(m["hash"]))
            continue
        cand, reason = code_candidate(sites.get(m["site_id"]) or {}, facts, engine, f"M-{len(out) + 1:03d}", dyn)
        if cand is None:
            # counted by kind: a table missing from the pulled catalog is one reason whatever the table
            kind = ("a table it reads is not in the pulled catalog (another database or service)" if reason.startswith("no loadable definition")
                    else reason)
            why[kind] += 1
            report["why_by_site"][str(m["site_id"])] = kind
            continue
        out.append(cand)
        report["built"]["code"] += 1
    if shapes:
        got, reasons = shape_candidates(shapes, facts, engine, dyn, inventory)
        out += got
        report["built"]["query_log"] = len(got)
        why.update(reasons)
    report["not_built"] = dict(why.most_common())
    return out, report


def shape_candidates(hashes: list[str], facts, engine: str, dyn: dict, inventory: dict | None) -> tuple[list[dict], Counter]:
    """Statements production ran, by shape, as observed candidates (OM-001...) whatever their share of the bytes read."""
    from . import observed as O
    m = facts.match(engine) or {}
    wanted_ = set(hashes)
    sub = {**m, "queries": [q for q in m.get("queries") or [] if str(q.get("hash")) in wanted_]}
    texts = {}
    from .scenarios import _workload_texts
    texts = _workload_texts(facts, engine)
    workload = next((w for w in (facts.workload.get("connections") or {}).values() if w.get("engine") == engine), None)
    sites = {c["id"]: c for c in (inventory or {}).get("call_sites") or [] if c.get("id")}
    settings = {**dyn, "unlocated_candidate_min_share": 0.0, "unlocated_candidates_max": len(hashes)}
    n = [0]

    def label(_key: str) -> str:
        n[0] += 1
        return f"OM-{n[0]:03d}"
    total = int((m.get("workload") or {}).get("read_bytes") or 0)
    user_names = {x.rsplit(".", 1)[-1].lower() for x in facts.tables(engine)}
    cands: list[dict] = []
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # members located nowhere are `none` or `likely` rows: the same steps as observed's unlocated candidates
    for q in sub["queries"]:
        q.setdefault("match", "none")
    rep = O._unlocated_candidates({**sub, "queries": [dict(q, match=q.get("match") if q.get("match") in ("none", "likely") else "none")
                                                      for q in sub["queries"]]},
                                  {}, texts, sites, facts, engine, settings, O._databases(facts.catalog), total, user_names, workload, now,
                                  label, {}, cands)
    for c in cands:
        c["built_for"] = "member"
    reasons = Counter({f"query_log: {k.replace('_', ' ')}": v for k, v in (rep.get("reasons") or {}).items()})
    return cands, reasons
