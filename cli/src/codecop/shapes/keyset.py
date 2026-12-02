"""Deep OFFSET paging and OFFSET walks -> the keyset form.

`ORDER BY k1, k2 ... LIMIT n OFFSET m` reads and throws away m rows before the page. When the ORDER BY is plain columns
of one table in one direction and ends with (or can be given) a unique tiebreaker, the page after a known row is
`WHERE (k1, ..., pk) > (its values) ORDER BY k1, ..., pk LIMIT n` (`<` for DESC), which starts at the row.

Proof (PostgreSQL): both forms ordered with the tiebreaker (so a page is one set of rows). Depths: the OFFSET at
`keyset_depths` shares of the filtered rows; the keyset form starts after the row just before that OFFSET. Each depth: the
same rows in the same order, and the pages read. A statement walked page by page in a loop of a caller (a chunk loop) is
measured as the whole walk, up to `walk_max_pages` pages: every page the same, the pages read summed.

An OFFSET the API takes from its caller on a request path (an HTTP or RPC entry point, no walking loop) is part of the
contract: page numbers stay, the outcome is "Needs another fix" (`keyset_page_number_api`) with the numbers measured.
Aggregated, DISTINCT or expression ORDER BYs and mixed directions have no rule. ClickHouse and SQLite are flagged.
"""

from __future__ import annotations

import json
import re

from . import candidate_for, candidates_by_site, done, site_plan, unbound
from .common import bare, columns_of, definitions, less, not_null, number, primary_key, split_list, split_select

ORDER_ITEM = re.compile(r'^(?P<col>[A-Za-z_"][\w."]*)\s*(?P<dir>ASC|DESC)?\s*(?:NULLS\s+(?:FIRST|LAST))?$', re.I)
FROM_TABLE = re.compile(r'^FROM\s+([\w."]+)(?:\s+(?:AS\s+)?(?!WHERE\b|JOIN\b|LEFT\b|INNER\b|RIGHT\b|ORDER\b|GROUP\b|LIMIT\b)(\w+))?', re.I)


def _walk(s: dict) -> dict | None:
    for lc in s.get("loop_context") or []:
        if lc.get("kind") == "chunk" or re.search(r"page|offset|batch|chunk", " ".join(lc.get("vars") or []), re.I):
            return {k: lc.get(k) for k in ("hop", "file", "line", "function", "vars", "kind")}
    return None


def _request_path(s: dict) -> bool:
    return any((o or {}).get("kind") in ("http", "rpc", "graphql", "api") for o in s.get("origins") or [])


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    by_site = candidates_by_site(rank)
    defs = definitions(rank)
    out = []
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("statement") != "select":
            continue
        sql = s.get("sql") or ""
        if "offset_paging" not in (s.get("flags") or []) and not re.search(r"\bOFFSET\b", sql[-200:], re.I):
            continue
        walk = _walk(s)
        plan = site_plan(s, "keyset", tables=[bare(t) for t in s.get("tables") or []], walk=walk,
                         api=bool(_request_path(s) and not walk))
        eng = s.get("engine") or engine
        if s.get("engine") and engine and s["engine"] != engine:
            plan["skip"] = "other_engine_run"
        elif eng != "postgres":
            plan["skip"] = "keyset_flag_only"
        if plan.get("skip"):
            out.append(plan)
            continue
        cand, synth = candidate_for(s, rank, inventory, by_site)
        if cand is None:
            plan["skip"] = "statement_known_at_run_time" if s.get("obtained") == "partial" or "«" in sql else "no_candidate"
            out.append(plan)
            continue
        plan["cand"], plan["synthesized"] = cand, synth
        plan["tables"] = sorted({bare(t) for t in cand.get("tables") or []}) or plan["tables"]
        k, why = keys(cand["baseline_sql"], defs)
        if k is None:
            plan["skip"], plan["why"] = ("keyset_no_unique_key" if why == "no unique key" else "keyset_no_rule"), why
        elif unbound(cand):
            plan["skip"] = "statement_known_at_run_time"
        else:
            plan["keys"] = k
            plan["defs"] = {t: d for t, d in defs.items() if t in plan["tables"]}
        out.append(plan)
    return out


def keys(sql: str, defs: dict) -> tuple[dict | None, str]:
    """{alias, table, order[(expr, col)], desc, added[], types{col: type}} or (None, why)."""
    p = split_select(sql)
    if p is None or not p["order"] or p["offset"] is None:
        return None, "no ORDER BY ... OFFSET"
    if p["grouped"] or p["distinct"]:
        return None, "an aggregated or DISTINCT page"
    m = FROM_TABLE.match(p["body"])
    if not m:
        return None, "the FROM is not a table"
    table = bare(m.group(1))
    alias = (m.group(2) or "").lower() or table
    d = defs.get(table)
    if d is None:
        return None, "its table is not loaded"
    cols = columns_of(d)
    items, dirs = [], set()
    for it in split_list(p["order"]):
        mm = ORDER_ITEM.match(it.strip())
        if not mm:
            return None, f"ORDER BY {it[:40]} is not a column"
        ref = mm.group("col").replace('"', "")
        qual, col = (ref.rsplit(".", 1) if "." in ref else ("", ref))
        if qual and qual.lower() not in (alias, table):
            return None, "ORDER BY a joined table's column"
        if col.lower() not in cols:
            return None, f"ORDER BY {col}: not a column of {table}"
        items.append(col.lower())
        dirs.add((mm.group("dir") or "ASC").upper())
    if len(dirs) != 1:
        return None, "mixed directions"
    pk = primary_key(d)
    if not pk:
        return None, "no unique key"
    added = [c for c in pk if c not in items]
    order = items + added
    nullable = [c for c in order if not not_null(d, c)]
    types = {c: (cols[c].split()[1].rstrip(",") if len(cols[c].split()) > 1 else "text") for c in order}
    return {"table": table, "table_name": d["name"], "alias": alias, "order": order,
            "desc": "DESC" in dirs, "added": added, "nullable": nullable, "types": types}, ""


def _forms(sql: str, k: dict, size: int) -> tuple[str, str]:
    """(the statement ordered with the tiebreaker, with OFFSET {codecop_off}), (the keyset form with {codecop_after})."""
    p = split_select(sql)
    a = k["alias"]
    q = lambda c: f'{a}."{c}"'
    direction = " DESC" if k["desc"] else ""
    order = ", ".join(q(c) + direction for c in k["order"])
    base = f"SELECT {p['cols']} {p['body']} ORDER BY {order}"
    offset_sql = base + f" LIMIT {size} OFFSET @@off@@"
    from .common import add_where
    cmp = "<" if k["desc"] else ">"
    cond = "(" + ", ".join(q(c) for c in k["order"]) + f") {cmp} (@@after@@)"
    keyset_sql = f"SELECT {p['cols']} {add_where(p['body'], cond)} ORDER BY {order} LIMIT {size}"
    return offset_sql, keyset_sql


def _lit(v, typ: str) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (dict, list)):
        v = json.dumps(v)
    return "CAST('" + str(v).replace("'", "''") + f"' AS {typ})"


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from ..engines.postgres import render_params
    from .common import params_for, share_setup
    if getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "keyset_flag_only"}
    cand, k = plan["cand"], plan["keys"]
    params = params_for(sb, cand, profile)
    if params is None:
        return {"skip": "sandbox_could_not_run", "error": "no value for a parameter in the sandbox's rows"}
    p = split_select(cand["baseline_sql"])
    lim = p["limit"] or ""
    pm = re.match(r"\{(\w+)", lim)
    size = int(params.get(pm.group(1)) or cfg["page_size"]) if pm else (int(lim) if lim.isdigit() else int(cfg["page_size"]))
    size = max(1, min(size, 1000))
    text = sb.frozen(render_params(cand["baseline_sql"], params))
    body = split_select(text)["body"]
    offset_t, keyset_t = _forms(text, k, size)
    a = k["alias"]
    # a large tenant: `bulk_share` of the table made to match the statement's equality filters (rolled back after)
    setup, forced = share_setup(sb, cand["baseline_sql"], params, plan.get("defs") or {}, float(cfg["bulk_share"]))
    # both forms measured on an index that serves the page's order inside its filter (the tenant's key, then the ORDER BY):
    # without one, both sort every matching row and the comparison says nothing about keyset paging itself
    scope = [c for c in (forced or {}).get("columns") or [] if re.search(r"(?:^|_)id$|id$", c, re.I) and c not in k["order"]][:2]
    idx_cols = ", ".join(f'"{c}"' for c in scope + k["order"])
    ddl = [f'CREATE INDEX codecop_ks_{k["table"][:30]}_{abs(hash(idx_cols)) % 10**8} ON {sb._q(k["table_name"])} ({idx_cols})']
    try:
        sb.apply_setup(ddl)
        return _measure_forms(sb, plan, cfg, k, a, body, offset_t, keyset_t, setup, forced, size, ddl[0])
    finally:
        sb.undo_setup(ddl)


def _measure_forms(sb, plan, cfg, k, a, body, offset_t, keyset_t, setup, forced, size, index_ddl):
    from .common import add_where, tx_run
    order = ", ".join(f'{a}."{c}"' + (" DESC" if k["desc"] else "") for c in k["order"])
    keys_sel = ", ".join(f'{a}."{c}" AS "codecop_k_{c}"' for c in k["order"])
    probe = [("rows", f"SELECT count(*) AS n FROM (SELECT 1 {body}) codecop_t")]
    if k["nullable"]:
        cond = "(" + " OR ".join(f'{a}."{c}" IS NULL' for c in k["nullable"]) + ")"
        probe.append(("rows", f"SELECT count(*) AS n FROM (SELECT 1 {add_where(body, cond)}) codecop_t"))
    got = tx_run(sb, setup, probe)
    total = number(got[0]) or 0
    if len(got) > 1 and number(got[1]):
        return {"skip": "sandbox_could_not_run", "error": f"an ORDER BY column holds NULL ({number(got[1])} rows): the row comparison skips them"}
    if total <= size:
        return {"total": total, "size": size, "forced": forced, "summary": f"{total} rows: one page", "pages": [],
                "before": {"ok": True}, "after": {"ok": True}}
    if plan.get("walk"):
        offsets = [i * size for i in range(min((total + size - 1) // size, int(cfg["walk_max_pages"])))]
    else:
        offsets = sorted({max(size, (int(total * float(f)) // size) * size) for f in cfg["keyset_depths"] if int(total * float(f)) > 0})
    # the row just before each OFFSET: the keyset form starts after it
    want = sorted({o for o in offsets if o > 0})
    cur_rows = tx_run(sb, setup, [("rows", f"SELECT * FROM (SELECT {keys_sel}, row_number() OVER (ORDER BY {order}) AS codecop_rn {body}) codecop_c "
                                           f"WHERE codecop_rn IN ({', '.join(str(o) for o in want) or '0'})")])[0]
    cursors = {int(r["codecop_rn"]): ", ".join(_lit(r[f"codecop_k_{c}"], k["types"][c]) for c in k["order"]) for r in cur_rows}
    pairs = []
    for off in offsets:
        if off == 0:
            pairs.append((off, offset_t.replace("@@off@@", "0"), offset_t.replace(" OFFSET @@off@@", "")))
        elif off in cursors:
            pairs.append((off, offset_t.replace("@@off@@", str(off)), keyset_t.replace("@@after@@", cursors[off])))
    if not pairs:
        return {"skip": "sandbox_could_not_run", "error": "no page at the depths measured"}
    items = []
    for _off, o_sql, k_sql in pairs:
        items += [("rows", o_sql), ("rows", k_sql), ("explain", o_sql), ("explain", k_sql)]
    res = tx_run(sb, setup, items, 1)
    same, depths = True, []
    for i, (off, _o, _k) in enumerate(pairs):
        r0, r1, m0, m1 = res[4 * i:4 * i + 4]
        same = same and r0 == r1
        depths.append({"offset": off, "before": m0, "after": m1})
    if plan.get("walk"):
        def tot(side):
            return {"ok": True, **{key: round(sum(d[side][key] for d in depths), 3) for key in ("read_rows", "read_bytes", "duration_ms", "result_rows")}}
        before, after = tot("before"), tot("after")
        depths_out = []
    else:
        before, after = depths[-1]["before"], depths[-1]["after"]
        depths_out = depths
    out = {"total": total, "size": size, "forced": forced, "offsets": offsets[:50], "pages_measured": len(pairs), "same_rows": same,
           "compared": len(pairs), "before": before, "after": after, "depths": depths_out,
           "walk_pages_capped": bool(plan.get("walk")) and (total + size - 1) // size > len(pairs),
           "keyset_sql": keyset_t.replace("@@after@@", "<last row's keys>")[:2000], "index_for_both": index_ddl}
    out["summary"] = (f"{'walk of ' + str(len(pairs)) + ' pages' if plan.get('walk') else 'depth ' + str(pairs[-1][0])} of {total:,} rows: "
                      f"read {before['read_bytes']:,} -> {after['read_bytes']:,} B, rows {before['read_rows']:,} -> {after['read_rows']:,}"
                      + (f"; {forced['rows']:,} of {forced['of']:,} rows made to match {', '.join(forced['columns'])}" if forced else ""))
    return out


def outcome(plan: dict, r: dict) -> dict:
    b, a = r.get("before") or {}, r.get("after") or {}
    ev = {"total": r.get("total"), "page_size": r.get("size"), "read_bytes": [b.get("read_bytes"), a.get("read_bytes")],
          "read_rows": [b.get("read_rows"), a.get("read_rows")], "duration_ms": [b.get("duration_ms"), a.get("duration_ms")],
          "walk": bool(plan.get("walk")), "pages": r.get("pages_measured"),
          "depths": [{"offset": d["offset"], "bytes": [d["before"]["read_bytes"], d["after"]["read_bytes"]]} for d in r.get("depths") or []],
          **({"tiebreaker_added": plan["keys"]["added"]} if (plan.get("keys") or {}).get("added") else {})}
    if r.get("pages") == [] and r.get("total") is not None:
        return done("keyset_reads_no_less", **ev)
    if not r.get("same_rows"):
        return done("keyset_rows_differ", **ev)
    if not less(b, a, True):
        return done("keyset_reads_no_less", **ev)
    if plan.get("api"):
        return done("keyset_page_number_api", **ev)
    return done("keyset_verified", **ev)
