"""A verified index whose saving looks small at the advisor's size, measured again on a larger table (growth before "low
value").

The advisor measures each suggestion once, on the table as the pass loaded it. A lookup that scans the table without the
index and finds its rows through the index with it saves little there, and its saving grows with every row the table
gains. So before advisor_worth calls such a suggestion a low value fix, the bench measures it at a second size:

  which      a suggestion whose served statements it won with the same results (`results_match` true) and one of whose
             savings per run was under `growth_below_ms`; one per index and statement (the orderings of one key that
             serve one statement count once, the first in advisor_worth's order); at most `growth_checks` per run,
             hottest table first (the advisor's own order).
  how        the loaded table is grown in place to `growth_factor` x its rows (at most `growth_max_rows`): its own rows
             copied, one column of each unique index (and the primary key) made distinct in each copy, every other value
             kept, so the rows per key of a filter column grow with the table as a table that only gains rows does. Each
             statement is measured without the index and with it, on the run the first size judged (the no-match run
             when there was one), its results compared as at the first size. The added rows are deleted after it
             (VACUUM), and the table is marked to be loaded again by a later bench (testdata.preserve, as the
             visibility pass does).
  record     `growth` on the suggestion's bench record: {measured, rows: [first, larger], factor, statements: [{statement,
             before, after, results_match}]} or {measured: false, why}.

advisor_worth judges with it (two sizes: the saving's growth, from about how many rows it matters). Nothing here decides a
verdict. Settings under `[advisor]`: growth_checks (0: none), growth_factor, growth_max_rows, growth_below_ms.
"""

from __future__ import annotations

from . import advisor as A
from . import bench as bench_mod
from .engines.base import QueryError

# column types a copy can make distinct (a unique key of any other type: the table is not grown)
_TEXT = ("text", "character varying", "varchar", "character", "citext")
_INT = ("integer", "bigint", "smallint", "numeric")


def wanted(rec: dict, cfg: dict) -> list[str]:
    """The served statements the suggestion won with the same results, when its best saving is under the setting."""
    rows = [r for r in rec.get("statements") or [] if r.get("serves") and (r.get("honest_verdict") or r.get("verdict")) == "win"
            and r.get("results_match") is True
            and (r.get("before") or {}).get("ok") and (r.get("after") or {}).get("ok")]
    if not rows:
        return []
    # the smallest saving of the statements it won: one timer spike on another statement does not settle the size
    least = min(float(r["before"].get("duration_ms") or 0) - float(r["after"].get("duration_ms") or 0) for r in rows)
    return [r["statement"] for r in rows] if least < float(cfg.get("growth_below_ms") or 0) else []


def _distinct_expr(col: str, typ: str) -> str | None:
    c = '"' + col.replace('"', '""') + '"'
    t = typ.lower()
    if t.startswith(_TEXT):
        return f"{c} || '~g' || k"
    if t == "uuid":
        return f"md5({c}::text || '~g' || k)::uuid"
    if t.startswith(_INT):
        return f"{c} + k * codecop_span"
    return None


def grow(sb, table: str, factor: int, max_rows: int) -> dict:
    """The table grown in place: {grown: True, rows: [before, after], xid} or {grown: False, why}."""
    q = sb._q(table)
    n = int((sb.rows(f"SELECT count(*) AS n FROM {q}") or [{"n": 0}])[0]["n"] or 0)
    if n <= 0:
        return {"grown": False, "why": "empty_table"}
    copies = min(int(factor), max(int(max_rows) // n, 1)) - 1
    if copies < 1:
        return {"grown": False, "why": "at_growth_max_rows"}
    cols = sb.rows(f"SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, a.attidentity AS ident, a.attnum AS num "
                   f"FROM pg_attribute a WHERE a.attrelid = '{q}'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
                   "ORDER BY a.attnum")
    by_num = {int(c["num"]): c for c in cols}
    uniques = sb.rows(f"SELECT array_to_string(i.indkey, ' ') AS keys FROM pg_index i WHERE i.indrelid = '{q}'::regclass AND i.indisunique")
    distinct: dict[str, str] = {}
    for u in uniques:
        keys = [int(x) for x in str(u.get("keys") or "").split() if x.strip()]
        if any(by_num.get(k, {}).get("name") in distinct for k in keys):
            continue
        pick = next(((by_num[k]["name"], e) for k in keys if k in by_num
                     for e in [_distinct_expr(by_num[k]["name"], by_num[k]["type"])] if e), None)
        if pick is None:
            return {"grown": False, "why": "unique_key_type_not_grown"}
        distinct[pick[0]] = pick[1]
    span = ""
    ints = [c for c in distinct if any(str(x["type"]).lower().startswith(_INT) for x in cols if x["name"] == c)]
    if ints:
        c = '"' + ints[0].replace('"', '""') + '"'
        span = f"(SELECT coalesce(max(abs({c})), 0) + 1 FROM {q})"
    names = [c["name"] for c in cols]
    exprs = []
    for c in cols:
        e = distinct.get(c["name"]) or '"' + c["name"].replace('"', '""') + '"'
        exprs.append(e.replace("codecop_span", span or "1"))
    over = " OVERRIDING SYSTEM VALUE" if any(c.get("ident") == "a" for c in cols) else ""
    col_list = ", ".join('"' + x.replace('"', '""') + '"' for x in names)
    try:
        sb.execute(f"INSERT INTO {q} ({col_list}){over} SELECT {', '.join(exprs)} FROM {q}, generate_series(1, {copies}) k")
        # the rows just added are the table's newest transaction: the one `shrink` deletes
        got = sb.rows(f"SELECT xmin::text AS xid, count(*) AS added FROM {q} GROUP BY xmin ORDER BY xmin::text::bigint DESC LIMIT 1")
    except QueryError as e:
        return {"grown": False, "why": "copy_failed", "error": str(e).splitlines()[0][:200]}
    if int(got[0]["added"] or 0) != n * copies:
        return {"grown": False, "why": "copy_not_found"}       # not the copy's rows: nothing is deleted (the table is reloaded)
    sb.execute(f"VACUUM (ANALYZE) {q}")
    return {"grown": True, "rows": [n, n + int(got[0]["added"] or 0)], "xid": str(got[0]["xid"]), "factor": copies + 1}


def shrink(sb, table: str, state: dict) -> None:
    """The rows `grow` added deleted, the table vacuumed."""
    if not state.get("grown"):
        return
    q = sb._q(table)
    try:
        sb.execute(f"DELETE FROM {q} WHERE xmin = '{int(state['xid'])}'::xid")
        sb.execute(f"VACUUM (ANALYZE) {q}")
    except QueryError:
        pass


def measure(sb, s: dict, refs: list[str], form, run_params: dict, runs: int) -> dict:
    """The statements without and with the suggestion's index on the grown table, results compared."""
    out = []
    for ref in refs:
        f, _ = form(ref)
        if f is None:
            continue
        params = run_params.get(ref) or f["params"]
        base = sb.measure(f["sql"], params, runs)
        cmp = bench_mod.Comparison(sb, {"baseline_sql": f["sql"]}, base, params)
        variant = {"sql": f["sql"], "setup_sql": s["ddl"], "same_results": True}
        try:
            sb.apply_setup(s["ddl"])
            m = sb.measure(f["sql"], params, runs)
            pending = cmp.with_setup(variant, m)
        finally:
            sb.undo_setup(s["ddl"])
        match, _ = cmp.settle(variant, m, pending) if base.ok else (None, "")
        from .advisor_bench import _numbers
        out.append({"statement": ref, "before": _numbers(base), "after": _numbers(m), "results_match": match if m.ok else None})
    return {"statements": out}


def run(sb, table: str, suggestions: list[dict], out: dict, form, runs: int, cfg: dict, left: list[int], log) -> None:
    """The growth record of each suggestion on `table` that wants one (`wanted`), within the run's `left` count."""
    from . import advisor_worth
    from .advisor_bench import _key
    todo, done_keys = [], []
    for s in suggestions:
        rec = out.get(_key(s)) or {}
        refs = wanted(rec, cfg) if not rec.get("skip") else []
        if not refs and not rec.get("skip") and getattr(sb, "engine", "") == "mongodb":
            # MongoDB's counts are exact at any size: every won index is measured at the second size as well
            refs = wanted(rec, {**cfg, "growth_below_ms": float("inf")})
        if not refs:
            continue
        k = advisor_worth._key(s)
        if any(advisor_worth.related(k, d) and set(refs) & r for d, r in done_keys):
            continue            # an ordering of an index measured already on the same statement: one per index
        if left[0] <= 0:
            rec["growth"] = {"measured": False, "why": "growth_checks_spent"}
            continue
        left[0] -= 1
        done_keys.append((k, set(refs)))
        todo.append((s, rec, refs))
    if not todo:
        return
    real = sb._name(table)
    for name in list((getattr(sb, "loaded", None) or {})):
        if A.short(name) == A.short(table):
            from . import testdata
            testdata.preserve(sb, name, sb.loaded)  # saved test data: the table as loaded is kept aside
            sb.loaded.pop(name, None)       # rows added and deleted: a later bench of the run loads it again
    grow_, shrink_ = grow, shrink
    if getattr(sb, "engine", "") == "sqlite":
        from . import advisor_sqlite
        grow_, shrink_ = advisor_sqlite.grow, advisor_sqlite.shrink
    elif getattr(sb, "engine", "") == "mongodb":
        from . import advisor_mongo
        grow_, shrink_ = advisor_mongo.grow, advisor_mongo.shrink
    state = grow_(sb, real, int(cfg.get("growth_factor") or 10), int(cfg.get("growth_max_rows") or 0) or 10**12)
    try:
        for s, rec, refs in todo:
            if not state.get("grown"):
                rec["growth"] = {"measured": False, "why": state.get("why"), **({"error": state["error"]} if state.get("error") else {})}
                continue
            run_params = {r["statement"]: r.get("run_params") for r in rec.get("statements") or [] if r.get("no_match_run")}
            try:
                got = measure(sb, s, refs, form, run_params, runs)
            except QueryError as e:
                rec["growth"] = {"measured": False, "why": "server_error", "error": str(e).splitlines()[0][:200]}
                continue
            rec["growth"] = {"measured": True, "rows": state["rows"], "factor": state["factor"], **got}
            saved = [float((x["before"] or {}).get("duration_ms") or 0) - float((x["after"] or {}).get("duration_ms") or 0)
                     for x in got["statements"]]
            log(f"{s['id']} {s.get('name')}: measured again at {state['rows'][1]:,} rows (x{state['factor']}): "
                f"saves {max(saved) if saved else 0:.2f} ms")
    finally:
        shrink_(sb, real, state)
