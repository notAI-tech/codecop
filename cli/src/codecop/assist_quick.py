"""The quick level of an ask: measured on the warm sandbox (assist.py, assist_sandbox.py).

Runs inside the sandbox keeper, one ask at a time, on the tables the last scan loaded. For one statement:

  1. The statement: the scan's runnable form when the scan measured it (its typed parameters, the values its fixtures put
     on rows); otherwise the agent's text with every placeholder typed from the column it is compared with
     (typedparams.bind) and given a value the sandbox's rows hold, so an equality selects rows.
  2. Candidates, at most `[assist] max_candidates`, in this order: the caller's (each a statement, optionally with an
     index to create), the variants the last scan measured for the same statement (its agent's, the scenario rules',
     the joins'), the index advisor's indexes for this statement. A candidate's placeholders get the same values as the
     statement's for the same column, so "same rows" compares like with like.
  3. Each measured as the scan measures (bench.bench_candidate): rows and pages read, the result hash, the same-rows
     check (with its tie and LIMIT rules); an index that reads less gets its insert side measured (writecost), cached
     per table and index for the keeper's life.
  4. The verdict is the product's (blockers.candidate_outcome): Fixed only for a candidate that returns the same rows,
     reads less and, for an index, costs inserts inside the rule. A candidate that returns other rows, was not shown to
     return the same rows, or was not measured, is never better.
  5. Where the calling code only tests whether rows exist (caller linking, `result_use.exists_only`): the yes/no form
     (yesno.py), its answer compared with rows and with empty tables.

Every setup is undone after its candidate (PostgreSQL: the relations it created are dropped), so an ask leaves no trace.
"""

from __future__ import annotations

import hashlib
import re
import time

from . import assist
from .assist import short


def _bound(sql: str, engine: str, columns: dict, values, prefix: str):
    from . import typedparams as TP
    return TP.bind(sql, engine, columns, values=values, prefix=prefix)


def _value_map(sql: str, params: dict, engine: str, columns: dict) -> dict:
    """(table, column) -> the value the statement runs with, read from its own typed placeholders."""
    from . import typedparams as TP
    out: dict = {}
    try:
        b = TP.bind(sql, engine, columns)
    except Exception:       # noqa: BLE001
        return out
    # a named placeholder keeps its own name in bind ({project_id:uuid} -> project_id)
    for name, col in b.columns.items():
        if col and name in params:
            out[(col[0], col[1])] = params[name]
    return out


def build(ctx: assist.Context, rec: dict, sb, settings: dict) -> tuple[dict | None, list[dict], list[str]]:
    """(the bench candidate, what each variant is for the agent, notes). None when nothing can be measured."""
    from . import typedparams as TP
    engine = ctx.engine
    notes: list[str] = []
    r = rec.get("resolved") or {}
    f = next((x for x in ctx.findings if x.get("finding") and x.get("finding") == r.get("finding")), None)
    columns = TP.columns_from_definitions(list(ctx.definitions.values()))
    cache: dict = {}
    one = TP.sandbox_values(sb, engine, cache)
    rows_of: dict = {}

    def look(table: str, column: str, typ: str):
        """A value of one generated row per table, so equalities on two columns of a table select that row together
        (each column's own middle row would match no row at once); the column's own lookup when that row holds NULL.
        Values stay in the keeper: they are generated, and never reach the agent."""
        if engine == "postgres" and hasattr(sb, "rows"):
            if table not in rows_of:
                try:
                    q = ".".join(f'"{p}"' for p in table.split("."))
                    n = int((sb.rows(f"SELECT count(*) AS n FROM {q}") or [{"n": 0}])[0]["n"])
                    got = sb.rows(f"SELECT * FROM {q} OFFSET {max(n // 2, 0)} LIMIT 1") if n else []
                    rows_of[table] = {str(k).lower(): v for k, v in (got[0] if got else {}).items()}
                except Exception:       # noqa: BLE001
                    rows_of[table] = {}
            v = rows_of[table].get(column.lower())
            if v is not None and not isinstance(v, (list, dict)):
                return v
        return one(table, column, typ)
    if f is not None and f.get("baseline_sql"):
        base_sql, params = f["baseline_sql"], dict(f.get("params") or {})
        tables = list(f.get("tables") or r.get("tables") or [])
        notes.append(f"the statement as the last scan ran it ({f.get('finding')}), with its parameter values")
    else:
        try:
            b = _bound(r.get("sql") or "", engine, columns, look, "p")
        except Exception as e:      # noqa: BLE001
            return None, [], [f"the statement's placeholders could not be typed: {e}"]
        base_sql, params = b.sql, dict(b.params)
        tables = list(r.get("tables") or [])
        if b.untyped:
            notes.append(f"placeholder(s) {', '.join(b.untyped)} not typed by any rule: a neutral value was used")
    known = _value_map(base_sql, params, engine, columns)

    def values(table: str, column: str, typ: str):
        if (table, column) in known:
            return known[(table, column)]
        return look(table, column, typ)

    names = []
    for t in tables:
        d = ctx.definitions.get(short(t))
        names.append(d["name"] if d else t)
    variants: list[dict] = []
    metas: list[dict] = []
    limit = int(settings["max_candidates"])
    seen: set = set()

    def add(v: dict, meta: dict) -> None:
        # the same statement with the same index under another name is one candidate
        key = (assist.norm_sql(v["sql"]), tuple(re.sub(r"^create (unique )?index (if not exists )?\S+ on ", r"create \1index on ",
                                                       assist.norm_sql(s)) for s in v.get("setup_sql") or []))
        if meta.get("sql") is not None and assist.norm_sql(meta["sql"]) == assist.norm_sql(base_sql):
            meta = {**meta, "sql": None}        # the statement as it is (with the candidate's index)
        if key in seen or len(variants) >= limit:
            if len(variants) >= limit:
                notes.append(f"candidate {meta.get('from')} not measured: [assist] max_candidates = {limit}")
            return
        seen.add(key)
        variants.append(v)
        metas.append(meta)

    for i, c in enumerate((rec.get("inputs") or {}).get("candidates") or []):
        try:
            b = _bound(c["sql"], engine, columns, values, f"c{i + 1}p")
        except Exception as e:      # noqa: BLE001
            notes.append(f"your candidate {i + 1} could not be typed: {e}")
            continue
        for k, v in b.params.items():
            params.setdefault(k, v)
        add({"kind": "index" if c.get("setup") else "rewrite", "sql": b.sql, "setup_sql": list(c.get("setup") or []), "same_results": True,
             "change": c.get("note") or "your candidate"},
            {"from": ("CodeCop's writer" if str(c.get("note") or "").startswith("written by CodeCop") else "your candidate") + (f" {i + 1}" if i else ""),
             "sql": c["sql"], "setup": list(c.get("setup") or []),
             "origin": "codecop" if str(c.get("note") or "").startswith("written by CodeCop") else "caller"})
    rules = bool(settings.get("rule_candidates", True))
    if not rules:
        notes.append("rule candidates not measured ([assist] rule_candidates = false): only the given candidates")
    if f is not None and rules:
        for v in f.get("variants") or []:
            if not v.get("sql"):
                continue
            add({"kind": v.get("kind") or "rewrite", "sql": v["sql"], "setup_sql": list(v.get("setup_sql") or []),
                 "same_results": v.get("same_results", True), "change": v.get("change") or v.get("kind")},
                {"from": f"last scan: {v.get('change') or v.get('kind')}", "sql": v["sql"], "setup": list(v.get("setup_sql") or []),
                 "origin": "scan"})
    for s in advisor_indexes(ctx, r.get("sql") or base_sql, tables, settings) if rules else []:
        add({"kind": "index", "sql": base_sql, "setup_sql": s["ddl"], "same_results": True, "change": f"advisor index {s.get('label') or ''}".strip()},
            {"from": f"rule: index advisor ({'; '.join(s['ddl'])[:120]})", "sql": None, "setup": s["ddl"], "origin": "rule"})
    cand = {"finding": rec["id"], "baseline_sql": base_sql, "params": params, "tables": names, "variants": variants}
    return cand, metas, notes


def advisor_indexes(ctx: assist.Context, sql: str, tables: list[str], settings: dict) -> list[dict]:
    """The PostgreSQL index advisor's indexes for this one statement, against the tables' existing indexes."""
    if ctx.engine != "postgres" or not sql:
        return []
    from . import advisor
    try:
        site = {"id": "assist", "sql": sql, "tables": tables, "engine": "postgres", "statement": "select", "file": "assist",
                "line": 1, "origin_count": 1}
        inv = {"call_sites": [site], "tables": list(ctx.inventory_tables.values())}
        rank = {"engine": "postgres", "table_definitions": list(ctx.definitions.values())}
        doc = advisor.advise(inv, rank)
    except Exception:       # noqa: BLE001 -- the advisor reads what it can; nothing proposed is no evidence either way
        return []
    out = []
    for s in doc.get("table_suggestions") or []:
        if s.get("kind") != "index" or s.get("covering_of") or not s.get("ddl"):
            continue
        out.append({"ddl": list(s["ddl"]), "label": s.get("id")})
    return out


def _insert_cost(sb, cand: dict, record: dict, settings: dict, cache: dict, log, engine: str) -> None:
    """writecost.measure_findings for one record, with each (table, index) measured once per keeper (cache)."""
    from . import writecost
    for rec in record.get("variants") or []:
        i = rec.get("index", 0)
        v = cand["variants"][i] if i < len(cand["variants"]) else {}
        if not writecost.table_level(v, engine) or rec.get("verdict") not in ("win", "mixed"):
            continue
        table = next((t for t in cand.get("tables") or [] if any(re.search(rf"\b{re.escape(writecost._bare(t))}\b", s)
                                                                    for s in v.get("setup_sql") or [])), None)
        if table is None:
            rec["insert_cost"] = {"measured": False, "reason": "table_not_found_in_setup"}
            continue
        key = hashlib.sha1(("|".join([table] + [assist.norm_sql(s) for s in v.get("setup_sql") or []])).encode()).hexdigest()
        if key not in cache:
            cache[key] = writecost.measure(sb, table, v.get("setup_sql") or [], settings, log)
        rec["insert_cost"] = dict(cache[key])
        rec["insert_table"] = short(table)


def _weigh_writes(ctx: assist.Context, cand: dict, record: dict, bset: dict, ins: dict) -> None:
    """Each measured insert side judged again with the limit for how the application writes its table (worth.write_class,
    worth.reweigh_insert), as the scan's report does: inserts the application never makes do not count at the flat limit."""
    from . import worth
    inventory = {"call_sites": list(ctx.sites_all.values())} if ctx.sites_all else None
    base = float(ins.get("insert_cost_max_time_ratio") or 1.5)
    for rec in record.get("variants") or []:
        ic, table = rec.get("insert_cost"), rec.get("insert_table")
        if not (isinstance(ic, dict) and ic.get("measured") and table and inventory is not None):
            continue
        # as the scan's index advisor weighs it (advisor_bench._write_class): the insert sites and a real catalog's rows,
        # never the profile's guess (stated sizes are not read here)
        d = ctx.definitions.get(table) or {}
        real = (int(d["rows"]), "real catalog") if d.get("source") == "real catalog" and d.get("rows") else None
        wc = worth.write_class(table, inventory, None, ctx.engine, real, bset)
        rec["insert_cost"] = worth.reweigh_insert(ic, wc, bset, base, ins)


def _shared_rule(ctx: assist.Context, rec: dict, record: dict, cand: dict, rows: list[dict], outcome: dict, bset: dict) -> None:
    """tradeoff.decide on the change the verdict is about, as the scan weighs it: a saving under `negligible_saved_ms` a run
    is Nothing to fix (too small to matter) whatever it costs, with that cost said; a trade-off names its cost."""
    from . import indexadd, tradeoff
    state = rec["verdict"]["state"]
    if state not in ("verified_better", "trade_off"):
        return

    def adds(j: int) -> bool:
        return j < len(cand["variants"]) and indexadd.adds_index(cand["variants"][j])
    variants = record.get("variants") or []
    if state == "trade_off":
        i = next((j for j, c in enumerate(rows) if c["state"].startswith("trade-off")), None)
    else:
        good = [j for j, c in enumerate(rows) if c["state"] == "verified better"]
        # a free fix (no index) that won is the fix, as on the scan (indexadd: Fixed holds free wins only)
        good = [j for j in good if not adds(j)] or good
        i = min(good, key=lambda j: min(x for x in (rows[j].get("pages_ratio"), rows[j].get("rows_read_ratio"), 1e9) if x is not None)) if good else None
    if i is None:
        i = next((j for j, v in enumerate(variants) if v.get("verdict") in ("win", "mixed")), None)
    if i is None or i >= len(variants):
        return
    v = variants[i]
    base = record.get("baseline") or {}
    m = v.get("measurement") or {}
    b, a = base.get("duration_ms"), m.get("duration_ms")
    saved = {"min_ms": float(bset.get("negligible_saved_ms", 1.0))}
    if isinstance(b, (int, float)) and isinstance(a, (int, float)) and b > 0:
        saved["saved_ms"] = round(max(b - a, 0.0), 3)
        saved["before_ms"], saved["after_ms"] = round(b, 3), round(a, 3)
    if isinstance(rows[i].get("rows_read_ratio"), (int, float)):
        saved["rows_read_ratio"] = round(rows[i]["rows_read_ratio"], 4)
    cost = tradeoff.cost_of_insert(v.get("insert_cost"), v.get("insert_table") or "", saved) or tradeoff.cost_of_outcome(outcome, "", saved)
    # the last scan's word on the same index, read rather than decided again: an index it kept (measured again on a larger
    # table, the saving grows past the threshold: advisor_worth "grows") matters, whatever this one size saves
    setup = {assist.norm_sql(x) for x in (cand["variants"][i].get("setup_sql") or [])} if i < len(cand["variants"]) else set()
    sugg = [x for x in (ctx.advisor or {}).get("table_suggestions") or [] if isinstance(x, dict)]
    same = next((x for x in sugg if setup and {assist.norm_sql(d) for d in x.get("ddl") or []} == setup), None)
    if same is not None and ((same.get("verdict") or {}).get("evidence") or {}).get("same_fix_as"):
        # one index of several orderings or a covering twin: the one the scan kept speaks for it
        to = same["verdict"]["evidence"]["same_fix_as"]
        same = next((x for x in sugg if x.get("id") == to), same)
    kept = same if same is not None and (same.get("verdict") or {}).get("state") == "fixed" else None
    if kept is not None:
        saved["matters_from_scan"] = kept.get("id") or True
    got = tradeoff.decide(None if kept is not None else saved.get("saved_ms"), saved["min_ms"],
                          cost if state == "trade_off" or (cost or {}).get("over") else None)
    index = adds(i) and (cost is None or cost.get("what") == "inserts")
    if got is None:
        if index and state == "verified_better":
            _index_to_add(rec, cost, saved)
        elif state == "trade_off" and cost:
            rec["verdict"].update(cost=cost, saved=saved, label=cost["label"])
        return
    if got["state"] == "nothing_to_gain":
        rec["verdict"] = {"state": "nothing_to_gain", "words": assist.STATE_WORDS["nothing_to_gain"], "reason": "negligible_gain", "level": "quick",
                          "label": "Nothing to fix · too small to matter", "saved": saved, **({"cost": cost} if cost else {})}
        note = tradeoff.side_note(cost)
        rec["verdict_detail"] = (f"saves {saved.get('saved_ms', 0):g} ms a run on the sandbox's rows, under the {saved['min_ms']:g} ms that "
                                 "matters" + (f"; {note}" if note else ""))
        rec.pop("use", None)
        return
    if index:
        # an index whose only price is its insert side: listed apart like the scan's (indexadd.promote), not a trade-off
        _index_to_add(rec, cost, saved, kept)
        return
    rec["verdict"] = {"state": "trade_off", "words": assist.STATE_WORDS["trade_off"],
                      "reason": rec["verdict"].get("reason") if state == "trade_off" else got["reason"], "level": "quick",
                      "label": cost["label"], "cost": cost, "saved": saved}
    rec["verdict_detail"] = cost["detail"] + (f" The last scan kept this index ({kept.get('id')}): measured again on a larger table, "
                                              f"the saving grows past the {saved['min_ms']:g} ms that matters." if kept is not None else "")
    rec.pop("use", None)


def _index_to_add(rec: dict, cost: dict | None, saved: dict, kept: dict | None = None) -> None:
    """The verdict of a change that adds an index and costs only write time and storage: "Index to add", its price named."""
    from . import tradeoff
    rec["verdict"] = {"state": "index_to_add", "words": assist.STATE_WORDS["index_to_add"], "reason": "verified", "level": "quick",
                      "label": tradeoff.index_label(cost), "saved": saved, **({"cost": cost} if cost else {})}
    rec["verdict_detail"] = "; ".join(x for x in (
        (cost or {}).get("detail") or "", "an index is paid for in write time and storage: listed apart, never counted as a fix",
        f"the last scan kept this index ({kept.get('id')})" if kept is not None else "") if x)


TABLE_LEVEL = ("index", "projection", "ordering_key", "skip_index", "partitioning")
STATE_OF_VERDICT = {"rejected": "returns other rows", "slower": "reads more", "no_change": "reads no less", "failed": "failed",
                    "untested": "not run"}


def candidate_rows(record: dict, cand: dict, metas: list[dict], outcome_ev: dict, insert_settings: dict) -> list[dict]:
    """What each candidate did, for the agent: its state in the product's words, ratios, same rows, insert cost."""
    base = record.get("baseline") or {}
    out = []
    for i, rec in enumerate(record.get("variants") or []):
        meta = metas[i] if i < len(metas) else {}
        v = cand["variants"][i] if i < len(cand["variants"]) else {}
        m = rec.get("measurement") or {}
        verdict = rec.get("verdict") or "untested"
        ic = rec.get("insert_cost")
        if verdict == "win":
            if v.get("kind") in ("index", "projection", "ordering_key", "skip_index", "partitioning"):
                state = ("verified better" if (ic or {}).get("measured") and (ic or {}).get("within") is not False
                         else "trade-off (inserts cost more)" if (ic or {}).get("measured") else "reads less; insert cost not measured")
            else:
                state = "verified better"
        elif verdict == "mixed":
            state = ("changes the results by design" if not v.get("same_results", True)
                     else "reads less; same rows not shown" if rec.get("results_match") is None else "mixed: reads less on one measure, more on another")
        else:
            state = STATE_OF_VERDICT.get(verdict, verdict)
        row = {"key": chr(ord("A") + i), "from": meta.get("from") or "", "origin": meta.get("origin") or "", "kind": v.get("kind"),
               "sql": meta.get("sql") if meta.get("sql") is not None else None, "setup": list(meta.get("setup") or []),
               "verdict": verdict, "state": state, "same_rows": rec.get("results_match"), "compared": rec.get("compared") or "",
               "why": rec.get("reason") or ""}
        if m and base.get("read_rows") is not None:
            br, bb = base.get("read_rows") or 0, base.get("read_bytes") or 0
            row["rows_read_ratio"] = (m.get("read_rows", 0) / br) if br else None
            row["pages_ratio"] = (m.get("read_bytes", 0) / bb) if bb else None
            row["rows_read"] = m.get("read_rows")
            row["rows_returned"] = m.get("result_rows")
        if ic:
            row["insert_cost"] = {"measured": bool(ic.get("measured")), "time_ratio": ic.get("insert_time_ratio"),
                                  "storage_ratio": ic.get("storage_ratio"), "within": ic.get("within"),
                                  "near_limit": bool(ic.get("near_limit")), "time_range": ic.get("insert_time_ratio_range"),
                                  **({"reason": ic.get("reason")} if not ic.get("measured") else {})}
        out.append(row)
    return out


def run(ctx: assist.Context, sb, rec: dict, settings: dict, *, log=lambda msg: None, insert_cache: dict | None = None,
        blocker_settings: dict | None = None, loaded: dict | None = None) -> dict:
    """Measure one queued ask in place and return it (status done or failed)."""
    from . import bench, blockers, engines, writecost
    began = time.monotonic()
    insert_cache = {} if insert_cache is None else insert_cache
    engine = ctx.engine
    cand, metas, notes = build(ctx, rec, sb, settings)
    rec["notes"] = notes
    if cand is None:
        rec.update(status="done", verdict={**assist.verdict_of({"state": "not_judged", "reason": "sandbox_could_not_run"}, "quick")},
                   verdict_detail="; ".join(notes))
        rec["effort"]["reached"] = "quick"
        return rec
    missing = [t for t in cand["tables"] if loaded is not None and short(t) not in loaded]
    if missing:
        rec["verdict"] = assist.verdict_of({"state": "not_judged", "reason": "sandbox_table_not_loaded"}, "quick")
        rec["verdict_detail"] = f"the warm sandbox has no table {', '.join(missing)} (the last scan did not load it)"
        rec["next"] = "codecop scan builds the tables of the statements it finds"
        rec["effort"]["reached"] = "quick"
        rec["status"] = "done"
        return rec
    runs = int(settings["runs"] or ctx.bench.get("runs") or 1)
    sb.max_candidate_s = float(settings["call_seconds"])
    record = bench.bench_candidate(sb, cand, runs, log)
    ins = dict(writecost.settings_of(ctx.bench.get("insert_cost") or {}))
    if settings.get("insert_rows"):
        ins["insert_rows"] = int(settings["insert_rows"])
    if settings.get("insert_rounds"):
        ins["insert_rounds"] = int(settings["insert_rounds"])
    if not settings.get("insert_cost_reuse", True):
        insert_cache.clear()
        sb.insert_cost_cache = {}       # writecost's own cache of (table, index) on this sandbox
    _insert_cost(sb, cand, record, ins, insert_cache, log, engine)
    bset = blockers.settings_of(blocker_settings)
    _weigh_writes(ctx, cand, record, bset, ins)
    access = []
    for t in cand["tables"]:
        d = ctx.definitions.get(short(t))
        if d and d.get("create_sql"):
            try:
                access.append(engines.get(engine).table_access(d["create_sql"], d["name"], cand["baseline_sql"], None))
            except Exception:       # noqa: BLE001
                pass
    table_rows = {short(n): int((e or {}).get("rows") or 0) for n, e in (loaded or {}).items()}
    floors = (int(getattr(sb, "floor_bytes", 0) or 0), int(getattr(sb, "floor_rows", 0) or 0))
    outcome = blockers.candidate_outcome(engine, cand, record, blockers.variants_from_bench(record, cand["variants"]), access,
                                         table_rows, {short(k): v for k, v in ctx.definitions.items()},
                                         bset, floors)
    rec["outcome"] = {k: outcome.get(k) for k in ("state", "reason", "from")}
    rec["verdict"] = assist.verdict_of(outcome, "quick")
    rows = candidate_rows(record, cand, metas, outcome.get("evidence") or {}, ins)
    rec["candidates"] = rows
    base = record.get("baseline") or {}
    block = int(getattr(sb, "block_size", 8192) or 8192)
    rec["evidence"] = {"basis": "sandbox", "baseline": {"ok": bool(base.get("ok")), "rows_read": base.get("read_rows"),
                                                        "pages_read": (int(base.get("read_bytes") or 0) // block) if base.get("ok") else None,
                                                        "rows_returned": base.get("result_rows"),
                                                        "table_rows": sum(table_rows.get(short(t), 0) for t in cand["tables"])},
                       "runs": runs}
    matched = record.get("matched_run") or {}
    if (outcome.get("evidence") or {}).get("measured_on") == "matched_run" and matched:
        # judged on the run with values the rows hold (the typical one found nothing): its figures are the ones said
        rec["evidence"]["baseline"].update(rows_read=matched.get("read_rows"), rows_returned=matched.get("result_rows"),
                                           pages_read=int(matched.get("read_bytes") or 0) // block, values=matched.get("params_from"))
    if not base.get("ok"):
        rec["verdict_detail"] = str(base.get("error") or "")[:300]
    scan = next((x for x in ctx.findings if x.get("finding") and x.get("finding") == (rec.get("resolved") or {}).get("finding")), None)
    scan_reason = ((scan or {}).get("outcome") or {}).get("reason") or ""
    if rec["verdict"]["state"] == "verified_better" and scan_reason in assist.TRADE_OFF_REASONS \
            and not any(c["state"] == "verified better" and c.get("kind") not in TABLE_LEVEL for c in rows):
        # the last scan measured this statement's table change over (or near) the insert-cost limit and this run inside
        # it: insert sides near the limit move between runs, so the two disagreeing is a trade-off, never a win
        rec["verdict"] = {"state": "trade_off", "words": assist.STATE_WORDS["trade_off"], "reason": "insert_cost_disputed", "level": "quick"}
        rec["verdict_detail"] = (f"insert cost inside the rule in this run, but the last scan measured it {scan_reason.replace('_', ' ')}: "
                                 "the insert side is near the limit, so not a win")
    _shared_rule(ctx, rec, record, cand, rows, outcome, bset)
    if rec["verdict"]["state"] == "verified_better":
        good = [c for c in rows if c["state"] == "verified better"]
        best = min(good, key=lambda c: min(x for x in (c.get("pages_ratio"), c.get("rows_read_ratio"), 1e9) if x is not None)) if good else None
        if best is not None:
            rec["use"] = {"sql": best["sql"] or rec["resolved"].get("sql") or cand["baseline_sql"], "setup": best["setup"], "from": best["from"],
                          "key": best["key"]}
            if best["sql"] is None:
                rec["use"]["note"] = "the statement as it is, with the index above"
    elif rec["verdict"]["state"] == "trade_off" and not rec.get("verdict_detail"):
        best = next((c for c in rows if c["state"].startswith("trade-off")), None)
        if best is not None:
            rec["verdict_detail"] = f"{best['from']} reads less but costs inserts over the insert-cost rule: not a win"
    # where the calling code only tests whether there are rows: the yes/no form
    yn = _yes_no(ctx, sb, rec, cand, log) if settings.get("rule_candidates", True) else None
    if yn is not None:
        rec["candidates"].append(yn)
        if yn["state"] == "verified better" and rec["verdict"]["state"] != "verified_better":
            rec["verdict"] = {"state": "verified_better", "words": assist.STATE_WORDS["verified_better"], "reason": "yes_no_form_verified",
                              "level": "quick"}
            rec["use"] = {"sql": yn["sql"], "setup": [], "from": yn["from"], "key": yn["key"],
                          "note": "the calling code then tests this one value instead of the rows"}
    rec["effort"]["reached"] = "quick"
    rec["cost"]["sandbox_s"] = round(time.monotonic() - began, 2)
    rec["status"] = "done"
    return rec


def _yes_no(ctx: assist.Context, sb, rec: dict, cand: dict, log) -> dict | None:
    site = ctx.stage.sites.get((rec.get("resolved") or {}).get("site_id") or "") or ctx.sites_all.get((rec.get("resolved") or {}).get("site_id") or "")
    if not site or not (site.get("result_use") or {}).get("exists_only"):
        return None
    from . import yesno
    try:
        c = {**cand, "id": site.get("id"), "variants": []}
        plans = yesno.prepare({"call_sites": [site]}, {"engine": ctx.engine, "candidates": [c],
                                                         "table_definitions": list(ctx.definitions.values())})
        if not plans or plans[0].get("skip") or not plans[0].get("variant"):
            return None
        plan = plans[0]
        got = yesno.run_plan(sb, plan, yesno.settings_of(None), log=log)
        o = yesno.outcome(plan, got)
    except Exception as e:      # noqa: BLE001 -- the yes/no form is an extra: its failure is said, the ask stands
        return {"key": "Y", "from": "rule: yes/no form", "origin": "rule", "kind": "yes_no", "state": "failed", "why": str(e)[:200]}
    v = assist.verdict_of(o, "quick")
    before, after = got.get("before") or {}, got.get("after") or {}
    return {"key": "Y", "from": f"rule: yes/no form ({plan['variant'].get('rule')})", "origin": "rule", "kind": "yes_no",
            "sql": plan["variant"]["sql"], "setup": [], "state": v["words"].lower() if v["state"] != "verified_better" else "verified better",
            "same_rows": None, "compared": "the yes/no answer, with rows and with empty tables", "why": o.get("reason") or "",
            "rows_read_ratio": (after.get("read_rows", 0) / before["read_rows"]) if before.get("read_rows") else None,
            "pages_ratio": (after.get("read_bytes", 0) / before["read_bytes"]) if before.get("read_bytes") else None}
