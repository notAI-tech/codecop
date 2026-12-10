"""Count shapes (shapes/__init__.py has the outcome words).

  total      SELECT count(*) beside a page (the same function reads a page with LIMIT/OFFSET, or a caller hands the count
             on as a total): the count reads every matching row on every page view. The capped form
             SELECT count(*) FROM (SELECT 1 ... LIMIT cap + 1) stops at the cap. It gives the same number while the total
             is within the cap; above it the page would show "cap+": a trade-off, never fixed. The exact total and, on
             PostgreSQL, the planner's estimate (its error measured) are kept as evidence.
  distinct   PostgreSQL count(DISTINCT x) alone in the select list: SELECT count(*) FROM (SELECT DISTINCT x ...) WHERE x IS
             NOT NULL gives the same number and may hash instead of sort: fixed only when faster beyond the spread.
  uniq       ClickHouse count(distinct x) / uniqExact(x): uniq(x) is an estimate; its error and its memory and time are
             measured; a trade-off at best.
  length     rows fetched and only counted by the code (`len(rows)`, `rows.length`, result_use `length`): count(*) in the
             database, the same number, one row sent.
  sample     rows fetched and then sampled by the code (`random.sample(rows, k)`, result_use `sample`): the same-size
             uniform sample drawn in the database (row_number() OVER (ORDER BY random())), every row one of the
             statement's, only the sample sent.
  distinct / tally   rows the code only reduces to a distinct count or to counts and sums (result_use `distinct` /
             `tally`): the aggregate in the database (reduce.py).
"""

from __future__ import annotations

import re

from . import candidate_for, candidates_by_site, done, mongocount, reduce, site_plan, unbound
from .common import faster, find_top, less, number, reads, split_select

COUNT_ONLY = re.compile(r"^\s*count\s*\(\s*(?:\*|1)?\s*\)(?:\s*(?:::\s*\w+))?(?:\s+AS\s+[\w\"`]+)?\s*$", re.I)
COUNT_DISTINCT = re.compile(r"^\s*count\s*\(\s*DISTINCT\s+(.+?)\s*\)(?:\s+AS\s+[\w\"`]+)?\s*$", re.I | re.S)
CH_EXACT = re.compile(r"\bcount\s*\(\s*distinct\s+([^()]+?)\s*\)|\buniqExact\s*\(\s*([^()]+?)\s*\)", re.I)
TOTAL_WORDS = re.compile(r"\btotal|\bcount\b|paginat|pages?\b|\bhas_?more|\bnext", re.I)


def _page_beside(s: dict, sites: list[dict]) -> dict | None:
    for o in sites:
        if o is s or o.get("file") != s.get("file") or o.get("symbol") != s.get("symbol") or o.get("statement") != "select":
            continue
        sql = o.get("sql") or ""
        if "offset_paging" in (o.get("flags") or []) or re.search(r"\bLIMIT\b", sql, re.I):
            return {"site_id": o.get("id"), "line": o.get("line")}
    return None


def _total_use(s: dict) -> dict | None:
    for u in (s.get("result_use") or {}).get("callers") or []:
        if u.get("use") in ("returned_no_caller", "value", "unused") and TOTAL_WORDS.search(u.get("test") or ""):
            return {"file": u.get("file"), "line": u.get("line"), "test": (u.get("test") or "")[:120]}
    return None


def _code_use(s: dict) -> str | None:
    """`length` or `sample` when every caller that uses the rows only counts or samples them."""
    callers = (s.get("result_use") or {}).get("callers") or []
    uses = {u.get("use") for u in callers}
    if not callers or "value" in uses or "returned_no_caller" in uses:
        return None
    if "sample" in uses:
        return "sample"
    if "length" in uses:
        return "length"
    return None


def unique_filter(sql: str, defs: dict) -> str:
    """The columns of a primary or unique key of its table that a statement compares, every one, for equality with a
    parameter or a literal ('' when none): the statement returns at most one row."""
    from ..writes import unique_keys
    if re.search(r"\bJOIN\b", sql, re.I):
        return ""
    for d in (defs or {}).values():
        for key in sorted(unique_keys(d), key=lambda k: (len(k), k)):
            if all(re.search(rf"(?<![\w$]){re.escape(col)}[\"`\]]?\s*=\s*(?:\{{|\$\d|\?|:\w|%s|'|\d)", sql, re.I) for col in key):
                return ", ".join(key)
    return ""


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    sites = [s for s in inventory.get("call_sites") or [] if not s.get("is_test") and s.get("statement") == "select"]
    by_site = candidates_by_site(rank)
    from .common import definitions
    defs = definitions(rank)
    out = []
    for s in sites:
        sql = s.get("sql") or ""
        head = sql[:find_top(sql, "FROM")] if find_top(sql, "FROM") > 0 else sql[:200]
        use = _code_use(s)
        red = reduce.code_use(s) if not use else None
        shape = None
        if use:
            shape = use
        elif red:
            shape = red[0]
        elif re.search(r"^\s*SELECT\s+count\s*\(\s*DISTINCT\b", sql, re.I) and (s.get("engine") or engine) == "postgres":
            shape = "distinct"
        elif (s.get("engine") or engine) == "clickhouse" and CH_EXACT.search(head):
            shape = "uniq"
        elif re.match(r"^\s*SELECT\s+count\s*\(\s*(?:\*|1)?\s*\)", sql, re.I) and not (s.get("result_use") or {}).get("exists_only"):
            page, told = _page_beside(s, sites), _total_use(s)
            if page or told:
                shape = "total"
        if shape is None:
            continue
        plan = site_plan(s, "count", shape=shape, tables=[t.split(".")[-1].lower() for t in s.get("tables") or []])
        if shape == "total":
            plan["beside"] = _page_beside(s, sites) or {}
            plan["told"] = _total_use(s) or {}
        if red:
            plan["library"] = (s.get("orm") or {}).get("library") or ""
        if shape in ("length", "sample") + tuple(reduce.SHAPES):
            plan["uses"] = [{k: u.get(k) for k in ("hop", "file", "line", "function", "use", "test")}
                            for u in (s.get("result_use") or {}).get("callers") or []][:6]
        if s.get("engine") and engine and s["engine"] != engine:
            plan["skip"] = "other_engine_run"
            out.append(plan)
            continue
        mongo = (s.get("engine") or engine) == "mongodb"
        cand, synth = (mongocount.candidate(s, rank), False) if mongo else candidate_for(s, rank, inventory, by_site)
        if cand is None:
            plan["skip"] = "statement_known_at_run_time" if s.get("obtained") == "partial" or "«" in sql else "no_candidate"
            out.append(plan)
            continue
        plan["cand"], plan["synthesized"] = cand, synth
        plan["tables"] = sorted({t.split(".")[-1].lower().replace('"', "") for t in cand.get("tables") or []}) or plan["tables"]
        plan["defs"] = {t: d for t, d in defs.items() if t in plan["tables"]}
        if red:
            from .keyset import _walk
            v, why = reduce.variant(cand["baseline_sql"], red[0], red[1], reduce.client_cap(s), bool(_walk(s)), s.get("engine") or engine)
        elif mongo:
            v, why = mongocount.count_variant(cand["baseline_sql"]) if shape == "length" else (None, f"no {shape} form written for mongodb")
        else:
            v, why = variant(cand["baseline_sql"], engine, shape, cfg)
        if mongo and v:
            v["model"] = str(s.get("sink") or "").rsplit(".", 1)[0] or (s.get("orm") or {}).get("model_or_table") or ""
        one = ((mongocount.unique_filter if mongo else unique_filter)(cand["baseline_sql"], plan["defs"])
               if shape in ("length",) + tuple(reduce.SHAPES) else "")
        if one:     # a filter on a unique column returns at most one row: nothing to count, and duplicates cannot be generated
            plan["skip"], plan["why"] = "no_candidate", f"filters on the unique column {one}: at most one row"
        elif v is None:
            plan["skip"], plan["why"] = "no_candidate", why
        elif not mongo and unbound(cand):       # a MongoDB command's run-time values are bound in the sandbox
            plan["skip"] = "statement_known_at_run_time"
        else:
            plan["variant"] = v
        out.append(plan)
    return out


def variant(sql: str, engine: str, shape: str, cfg: dict) -> tuple[dict | None, str]:
    p = split_select(sql)
    if p is None:
        return None, "not a plain SELECT"
    cap = int(cfg["count_cap"])
    if shape == "total":
        if not COUNT_ONLY.match(p["cols"]):
            return None, "a count with other columns"
        body = p["body"]
        sub = re.match(r"^FROM\s*\((.*)\)\s*(?:AS\s+)?[\w\"]*\s*$", body, re.I | re.S)
        if sub:                     # count over a subquery: the subquery's rows, capped
            inner = sub.group(1).strip()
            if re.search(r"\bLIMIT\b", inner[-80:], re.I):
                return None, "the subquery has its own LIMIT"
            rows_sql = inner
        else:
            if p["grouped"]:
                return None, "a grouped count"
            rows_sql = f"SELECT 1 {body}"
        return {"form": "capped", "sql": f"SELECT count(*) AS codecop_n FROM ({rows_sql} LIMIT {cap + 1}) codecop_c",
                "rows_sql": rows_sql, "cap": cap}, ""
    if shape == "distinct":
        m = COUNT_DISTINCT.match(p["cols"])
        if not m or p["grouped"]:
            return None, "count(DISTINCT) is not alone in the select list"
        x = m.group(1)
        return {"form": "distinct_subquery", "sql": f"SELECT count(*) AS codecop_n FROM (SELECT DISTINCT {x} AS codecop_v {p['body']}) codecop_d "
                f"WHERE codecop_v IS NOT NULL"}, ""
    if shape == "uniq":
        cols = CH_EXACT.sub(lambda m: f"uniq({m.group(1) or m.group(2)})", p["cols"])
        return {"form": "uniq", "sql": f"SELECT {cols} {p['body']} {p['tail']}".strip()}, ""
    if shape == "length":
        return {"form": "count_in_database", "sql": f"SELECT count(*) AS codecop_n FROM ({p['sql']}) codecop_t"}, ""
    if shape == "sample":
        share = float(cfg["sample_share"])
        return {"form": "sample_in_database", "share": share,
                "sql": (f"SELECT * FROM (SELECT codecop_s.*, row_number() OVER (ORDER BY random()) AS codecop_rn, count(*) OVER () AS codecop_total "
                        f"FROM ({p['sql']}) codecop_s) codecop_w WHERE codecop_rn <= GREATEST(1, floor(codecop_total * {share}))")}, ""
    return None, "no rule"


def _canon(row: dict) -> str:
    return "|".join(str(v) for k, v in row.items() if not str(k).startswith("codecop_"))


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from .common import params_for
    if plan.get("variant") is None:
        return {"skip": plan.get("skip") or "no_candidate"}
    cand, v = plan["cand"], plan["variant"]
    params = params_for(sb, cand, profile, plan.get("defs"))
    if params is None:
        return {"skip": "sandbox_could_not_run", "error": "no value for a parameter in the sandbox's rows"}
    froz = getattr(sb, "frozen", lambda x: x)
    runs = max(int(cfg["runs"]), 1)
    pg = getattr(sb, "engine", "") == "postgres"
    if v["form"] in reduce.FORMS:
        return reduce.run(sb, plan, cfg, params, runs)
    if pg and hasattr(sb, "_psql"):
        return _run_pg(sb, plan, cfg, params, runs)
    out: dict = {}
    base_rows = sb.rows(froz(cand["baseline_sql"]), params)
    var_rows = sb.rows(froz(v["sql"]), params)
    if v["form"] in ("capped", "distinct_subquery"):
        out["statement_number"], out["variant_number"] = number(base_rows), number(var_rows)
        if v["form"] == "capped" and pg and hasattr(sb, "_psql"):
            from ..engines.postgres import render_params
            try:
                import json as _json
                text = sb._psql(sb.SESSION + f"EXPLAIN (FORMAT JSON) {froz(render_params(v['rows_sql'], params))};")
                out["estimate"] = int(_json.loads(text)[0]["Plan"]["Plan Rows"])
            except Exception:       # noqa: BLE001 -- the estimate is evidence only
                pass
    elif v["form"] == "uniq":
        out["compare"] = _uniq_error(base_rows, var_rows)
    elif v["form"] == "count_in_database":
        # (a MongoDB $group returns no document when nothing matches)
        out["statement_rows"], out["variant_number"] = len(base_rows), number(var_rows) if var_rows else 0
    elif v["form"] == "sample_in_database":
        bag = {}
        for r in base_rows:
            bag[_canon(r)] = bag.get(_canon(r), 0) + 1
        want = max(1, int(len(base_rows) * float(v["share"])))
        inside = all(bag.get(_canon(r), 0) > 0 for r in var_rows)
        out.update(statement_rows=len(base_rows), variant_rows=len(var_rows), code_k=want, subset=inside)
    b = sb.measure(cand["baseline_sql"], params, runs)
    a = sb.measure(v["sql"], params, runs)
    out["before"], out["after"] = reads(b), reads(a)
    if pg and v["form"] in ("count_in_database", "sample_in_database") and hasattr(sb, "_psql"):
        from ..engines.postgres import render_params
        try:
            q = "SELECT coalesce(sum(pg_column_size(codecop_r.*)), 0) AS b FROM ({}) codecop_r"
            out["bytes_sent"] = {"before": number(sb.rows(froz(q.format(render_params(cand["baseline_sql"], params))))),
                                 "after": number(sb.rows(froz(q.format(render_params(v["sql"], params)))))}
        except Exception:       # noqa: BLE001
            pass
    elif b.result_bytes is not None and a.result_bytes is not None:       # the bytes of the result, where the server counts them
        out["bytes_sent"] = {"before": int(b.result_bytes), "after": int(a.result_bytes)}
    out["pages"] = bool(getattr(sb, "pages_decide", pg))
    out["summary"] = _summary(v, out)
    return out


def _run_pg(sb, plan: dict, cfg: dict, params: dict, runs: int) -> dict:
    """PostgreSQL: with `bulk_share` of the main table made to match the statement's equality filters (a large tenant),
    the answers of both forms and their reads, in one transaction that is rolled back."""
    import json as _json
    from ..engines.postgres import render_params
    from .common import share_setup, tx_run
    cand, v = plan["cand"], plan["variant"]
    base = render_params(cand["baseline_sql"], params)
    var = render_params(v["sql"], params)
    setup, forced = share_setup(sb, cand["baseline_sql"], params, plan.get("defs") or {}, float(cfg["bulk_share"]))
    items = [("rows", base), ("rows", var), ("explain", base), ("explain", var)]
    if v["form"] in ("count_in_database", "sample_in_database"):
        q = "SELECT coalesce(sum(pg_column_size(codecop_r.*)), 0) AS b FROM ({}) codecop_r"
        items += [("rows", q.format(base)), ("rows", q.format(var))]
    got = tx_run(sb, setup, items, runs)
    base_rows, var_rows, b, a = got[0], got[1], got[2], got[3]
    out: dict = {"forced": forced, "before": b, "after": a, "pages": True}
    if v["form"] in ("capped", "distinct_subquery"):
        out["statement_number"], out["variant_number"] = number(base_rows), number(var_rows)
        if v["form"] == "capped":
            try:
                text = sb._psql(sb.SESSION + "BEGIN;\n" + setup + f"EXPLAIN (FORMAT JSON) {sb.frozen(render_params(v['rows_sql'], params))};\nROLLBACK;\n")
                start = text.find("[")
                out["estimate"] = int(_json.loads(text[start:text.rfind("]") + 1])[0]["Plan"]["Plan Rows"])
            except Exception:       # noqa: BLE001 -- the estimate is evidence only
                pass
    elif v["form"] == "count_in_database":
        out["statement_rows"], out["variant_number"] = len(base_rows), number(var_rows)
    elif v["form"] == "sample_in_database":
        bag: dict = {}
        for r in base_rows:
            bag[_canon(r)] = bag.get(_canon(r), 0) + 1
        out.update(statement_rows=len(base_rows), variant_rows=len(var_rows), code_k=max(1, int(len(base_rows) * float(v["share"]))),
                   subset=all(bag.get(_canon(r), 0) > 0 for r in var_rows))
    if v["form"] in ("count_in_database", "sample_in_database"):
        out["bytes_sent"] = {"before": number(got[-2]), "after": number(got[-1])}
    out["summary"] = _summary(v, out) + (f"; {forced['rows']:,} of {forced['of']:,} rows made to match {', '.join(forced['columns'])}" if forced else "")
    return out


def _uniq_error(base: list[dict], var: list[dict]) -> dict:
    """Largest relative error of the estimate over the numeric cells of rows matched by position (same ORDER BY)."""
    worst, cells = 0.0, 0
    if len(base) != len(var):
        return {"rows_before": len(base), "rows_after": len(var), "max_rel_error": None}
    for r0, r1 in zip(base, var):
        for (k0, x0), (_k1, x1) in zip(r0.items(), r1.items()):
            try:
                f0, f1 = float(x0), float(x1)
            except (TypeError, ValueError):
                continue
            cells += 1
            if f0:
                worst = max(worst, abs(f1 - f0) / abs(f0))
    return {"rows": len(base), "cells": cells, "max_rel_error": round(worst, 6)}


def _summary(v: dict, r: dict) -> str:
    b, a = r.get("before") or {}, r.get("after") or {}
    if "keys_examined" in b:
        sent = r.get("bytes_sent") or {}
        return (f"{v['form']}: documents examined {b.get('read_rows', 0):,} -> {a.get('read_rows', 0):,}, index keys examined "
                f"{b['keys_examined']:,} -> {a.get('keys_examined', 0):,}, bytes sent {sent.get('before', 0):,} -> {sent.get('after', 0):,}, "
                f"{b.get('duration_ms', 0)} -> {a.get('duration_ms', 0)} ms")
    return (f"{v['form']}: read {b.get('read_bytes', 0):,} -> {a.get('read_bytes', 0):,} B, rows {b.get('read_rows', 0):,} -> "
            f"{a.get('read_rows', 0):,}, {b.get('duration_ms', 0)} -> {a.get('duration_ms', 0)} ms")


def outcome(plan: dict, r: dict) -> dict:
    v = plan["variant"]
    if v["form"] in reduce.FORMS:
        return reduce.outcome(plan, r)
    b, a = r.get("before") or {}, r.get("after") or {}
    if not b.get("ok") or not a.get("ok"):
        return done("sandbox_could_not_run", error=(b.get("error") or a.get("error") or "")[:200])
    gain = {"read_bytes": [b.get("read_bytes"), a.get("read_bytes")], "read_rows": [b.get("read_rows"), a.get("read_rows")],
            "duration_ms": [b.get("duration_ms"), a.get("duration_ms")],
            **({"keys_examined": [b["keys_examined"], a.get("keys_examined")]} if "keys_examined" in b else {})}
    if v["form"] == "capped":
        n = r.get("statement_number")
        ev = dict(total=n, cap=v["cap"], shown=r.get("variant_number"), **gain,
                  **({"estimate": r["estimate"], "estimate_error": round(abs(r["estimate"] - n) / n, 4) if n else None} if r.get("estimate") is not None else {}))
        if n is None:
            return done("sandbox_could_not_run")
        if n <= v["cap"]:
            if r.get("variant_number") != n:
                return done("count_answer_differs", **ev)
            return done("count_total_within_cap", **ev)
        if not less(b, a, r.get("pages", True)):
            return done("count_form_no_gain", **ev)
        return done("count_capped_tradeoff", **ev)
    if v["form"] == "distinct_subquery":
        ev = dict(statement=r.get("statement_number"), variant=r.get("variant_number"), runs_before=b.get("runs_ms"), runs_after=a.get("runs_ms"), **gain)
        if r.get("statement_number") != r.get("variant_number"):
            return done("count_answer_differs", **ev)
        if faster(b, a, 1.25, 1.0) or (b.get("temp_blocks") or 0) > (a.get("temp_blocks") or 0) * 2:
            return done("count_distinct_form_verified", **ev)
        return done("count_form_no_gain", **ev)
    if v["form"] == "uniq":
        c = r.get("compare") or {}
        ev = dict(max_rel_error=c.get("max_rel_error"), memory_bytes=[b.get("memory_bytes"), a.get("memory_bytes")], **gain)
        if c.get("max_rel_error") is None:
            return done("count_answer_differs", **ev)
        # cheaper beyond noise only: the time over repeated runs and above the floor (faster), the memory by a share and by
        # the least difference a memory trade-off counts anywhere (resources.memory_trade_off_min_bytes). A single run of a
        # few milliseconds or megabytes flipped this verdict between identical scans
        from ..resources import DEFAULTS as RES
        mb, ma = (b.get("memory_bytes") or 0), (a.get("memory_bytes") or 0)
        cheaper = (ma < mb * 0.8 and mb - ma >= RES["memory_trade_off_min_bytes"]) or \
            (bool(b.get("runs_ms")) and bool(a.get("runs_ms")) and faster(b, a, 1.25, 1.0))     # no spread: time does not decide
        return done("estimate_tradeoff", **ev) if cheaper else done("count_form_no_gain", **ev)
    if v["form"] == "count_in_database":
        ev = dict(rows_sent=[r.get("statement_rows"), 1], bytes_sent=list((r.get("bytes_sent") or {}).values()) or None, **gain)
        if r.get("statement_rows") != r.get("variant_number"):
            return done("count_answer_differs", statement=r.get("statement_rows"), variant=r.get("variant_number"))
        if (r.get("statement_rows") or 0) <= 1:
            return done("result_not_larger", **ev)
        return done("count_in_database_verified", **ev)
    if v["form"] == "sample_in_database":
        ev = dict(rows_sent=[r.get("statement_rows"), r.get("variant_rows")], code_k=r.get("code_k"), share=v.get("share"),
                  bytes_sent=list((r.get("bytes_sent") or {}).values()) or None, **gain)
        if not r.get("subset") or r.get("variant_rows") != r.get("code_k"):
            return done("count_answer_differs", **ev)
        if (r.get("statement_rows") or 0) <= (r.get("variant_rows") or 0):
            return done("result_not_larger", **ev)
        if (a.get("duration_ms") or 0) > (b.get("duration_ms") or 0) * 1.25 and (a.get("duration_ms") or 0) - (b.get("duration_ms") or 0) > 0.5:
            # ORDER BY random() sorts every row: fewer rows sent for more server time is a trade-off
            return done("sample_tradeoff", **ev)
        return done("sample_in_database_verified", **ev)
    return done("sandbox_could_not_run")
