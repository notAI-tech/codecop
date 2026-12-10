"""Bulk and retention writes: one DELETE / UPDATE whose predicate is a range (`created_at < $1`, `expires_at < now() - ...`)
or an equality on a column that is not unique (every reading of a sensor, every score of a run). In the sandbox the
generated data gives such a statement a handful of rows per key, so its own benchmark measures a few rows; in production it
can be most of a table, and one statement holds every row it touched until it ends (a cascade's child rows too).

Measured here on a share of the table (`bulk_share` of its rows) made to match: equality columns of that many rows are
set to one row's values (in a transaction that is rolled back), range values are the column's percentile. Then, in one
transaction: the single statement under EXPLAIN (ANALYZE, BUFFERS, WAL), the table's state hash, back to a savepoint,
the same write in batches of `bulk_batch` rows by primary-key range, the state hash again. Fixed when the final state is
the same and the longest single batch holds its locks at most half as long as the single statement; a single statement
under `bulk_min_ms` at the measured share is nothing to gain. The WAL and total time of both are kept. PostgreSQL only;
SQLite (one writer for the whole database) and ClickHouse (a partition drop, a lightweight delete) are flagged.
"""

from __future__ import annotations

import json
import re

from . import candidates_by_site, done, site_plan
from .common import add_where, bare, definitions, number, primary_key
from ..sqlcut import for_display

RANGE_OPS = ("lt", "le", "lte", "gt", "ge", "gte", "<", "<=", ">", ">=", "range")
# a table that grows with time per parent (one row per event, check, score, span, ...): a parent's rows can be a large
# share of it. Link tables (monitor_tags, user_roles) hold a parent's handful of rows: a delete by parent there is small.
GROWING = re.compile(r"(?:^|_)(?:histor(?:y|ies)|logs?|events?|heartbeats?|stats?|statistics|metrics?|spans?|traces?|scores?|audits?|"
                     r"messages?|notifications?_sent|checks?|pings?|samples?|measurements?|results?|activit(?:y|ies)|deliver(?:y|ies)|"
                     r"attempts?|runs?|executions?|jobs?|outbox|changes?|snapshots?|readings?|observations?|visits?|sessions?|clicks?|"
                     r"pageviews?|occurrences?|alerts?|incidents?|reports?|uptimes?|latenc(?:y|ies)|downtimes?)(?:_|$)", re.I)


def _qualifies(w: dict, sql: str) -> str | None:
    """Why the write is a bulk write (`range`, `parent_key`), or None."""
    key = w.get("key") or {}
    if w.get("kind") not in ("delete", "update"):
        return None
    if re.search(r"\bLIMIT\b", sql, re.I) or key.get("in"):
        return None
    where = (w.get("where") or "") or (sql.split("WHERE", 1)[1] if "WHERE" in sql.upper() else "")
    if not where.strip() or re.fullmatch(r"\s*TRUE\s*", where, re.I):
        return None
    eq = {c.lower() for c in key.get("eq") or []}
    unique = {c.lower() for c in w.get("unique") or []}
    if eq & unique or any(set(u) <= eq for u in w.get("unique_sets") or []):
        return None         # one row: its key is in the predicate (a range beside it only narrows that row)
    if key.get("range") or re.search(r"[<>]", where):
        return "range"
    if eq and not (eq & unique) and not any(set(u) <= eq for u in w.get("unique_sets") or []):
        return "parent_key"
    return None


def unique_sets(defn: dict) -> list[list[str]]:
    """Every set of columns the table holds unique: its primary key, UNIQUE (...) clauses, unique indexes in its script."""
    sql = defn.get("create_sql") or ""
    out = [primary_key(defn)] if primary_key(defn) else []
    for m in re.finditer(r"\bUNIQUE\s*(?:INDEX\s+[\w\"]*\s*ON\s+[\w.\"]+\s*(?:USING\s+\w+\s*)?)?\(([^)]*)\)", sql, re.I):
        out.append([bare(c.strip().split()[0]) for c in m.group(1).split(",") if c.strip()])
    return [u for u in out if u]


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    by_site = candidates_by_site(rank, writes=True)
    defs = definitions(rank)
    out = []
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("statement") not in ("delete", "update") or s.get("role") == "migration":
            continue
        sql = s.get("sql") or ""
        eng = s.get("engine") or engine
        cand = by_site.get(str(s.get("id")))
        w = dict((cand or {}).get("write") or {})
        target = defs.get(bare(w.get("target") or ""))
        if target is not None:
            w["unique_sets"] = unique_sets(target)
        why = _qualifies(w, cand["baseline_sql"]) if cand else _text_qualifies(sql)
        if not why:
            continue
        scoped = why == "parent_key" or bool((w.get("key") or {}).get("eq"))       # a range inside one parent is that parent's rows
        if scoped and not any(GROWING.search(bare(t)) for t in [w.get("target") or ""] + list(s.get("tables") or [])):
            continue        # a parent's rows in a link or settings table: few, by the table's nature
        plan = site_plan(s, "bulkwrite", shape=why, tables=[bare(t) for t in s.get("tables") or []], statement=s.get("statement"))
        if s.get("engine") and engine and s["engine"] != engine:
            plan["skip"] = "other_engine_run" if s["engine"] in ("postgres", "clickhouse") else "bulk_flag_only"
        elif eng != "postgres":
            plan["skip"] = "bulk_flag_only"
        elif cand is None:
            plan["skip"] = "statement_known_at_run_time" if s.get("obtained") == "partial" or "«" in sql else "no_candidate"
        else:
            t = bare(w.get("target") or (cand.get("tables") or [""])[0])
            d = defs.get(t)
            if d is None:
                plan["skip"] = "sandbox_table_not_loaded"
            else:
                plan.update(cand=cand, tables=[t], table_name=d["name"], pk=primary_key(d), slots=w.get("slots") or {},
                            where=w.get("where") or "", kind=w.get("kind"), min_ms=float(cfg["bulk_min_ms"]))
        out.append(plan)
    return out


def _text_qualifies(sql: str) -> str | None:
    if not re.match(r"^\s*(DELETE|UPDATE)\b", sql, re.I) or re.search(r"\bLIMIT\b", sql, re.I) or " WHERE " not in sql.upper():
        return None
    where = sql.upper().split(" WHERE ", 1)[1]
    if re.search(r"[<>]", where):
        return "range"
    # an equality on a parent's key (`sensor_id =`), never on the row's own `id`
    if re.search(r"\b\w+_ID\b\s*=", where) and not re.search(r"(?<![\w.])(?:\w+\.)?ID\s*=|\bIN\s*\(", where):
        return "parent_key"
    return None


def _lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (dict, list)):
        v = json.dumps(v)
    return "'" + str(v).replace("'", "''") + "'"


def _bind(sql: str, values: dict) -> str:
    """`$n` / `%(codecop_pn)s` placeholders replaced by literals."""
    sql = re.sub(r"%\(codecop_(p\d+)\)s", lambda m: _lit(values.get(m.group(1))), sql)
    return re.sub(r"\$(\d+)\b", lambda m: _lit(values.get(f"p{m.group(1)}")), sql)


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from ..engines.postgres import MARK
    if getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "bulk_flag_only"}
    t = sb._q(plan["table_name"])
    n_rows = number(sb.rows(f"SELECT count(*) AS n FROM {t}")) or 0
    share = int(n_rows * float(cfg["bulk_share"]))
    if share < 2:
        return {"skip": "bulk_no_share", "error": f"{n_rows} rows"}
    slots = plan.get("slots") or {}
    eq = {name: s["column"] for name, s in slots.items() if s.get("role") == "where" and str(s.get("op") or "eq") in ("eq", "=")}
    rng = {name: s for name, s in slots.items() if s.get("role") == "where" and str(s.get("op") or "") in RANGE_OPS}
    other = {name: s["column"] for name, s in slots.items() if name not in eq and name not in rng and s.get("column")}
    values: dict = {}
    pick = sb.rows(f"SELECT * FROM {t} OFFSET {n_rows // 2} LIMIT 1") or sb.rows(f"SELECT * FROM {t} LIMIT 1")
    row = pick[0] if pick else {}
    for name, col in list(eq.items()) + list(other.items()):
        values[name] = row.get(col)
    for name, s in rng.items():
        op = str(s.get("op"))
        q = float(cfg["bulk_share"]) if op in ("lt", "le", "lte", "<", "<=", "range") else 1 - float(cfg["bulk_share"])
        got = sb.rows(f'SELECT percentile_disc({q}) WITHIN GROUP (ORDER BY "{s["column"]}") AS v FROM {t}')
        values[name] = got[0]["v"] if got else None
    force = ""
    if eq:
        sets = ", ".join(f'"{c}" = {_lit(values[n])}' for n, c in eq.items())
        order = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "ctid"
        force = f"UPDATE {t} SET {sets} WHERE ctid IN (SELECT ctid FROM {t} ORDER BY {order} LIMIT {share});\n"
    stmt = re.split(r"\bRETURNING\b", _bind(plan["cand"]["baseline_sql"], values), flags=re.I)[0].strip().rstrip(";")
    stmt = sb.frozen(stmt)
    where = _bind(plan.get("where") or "", values) or (stmt.split("WHERE", 1)[1] if "WHERE" in stmt else "TRUE")
    pk = plan.get("pk") or []
    if len(pk) != 1:
        return {"skip": "sandbox_could_not_run", "error": "no single-column primary key to batch by"}
    k = f'"{pk[0]}"'
    batch = max(1, int(cfg["bulk_batch"]))
    head = sb.SESSION + "BEGIN;\n" + force
    # the statement's own alias (`DELETE FROM t AS x WHERE x.a < ...`): the predicate names it
    am = re.match(r"^\s*(?:DELETE\s+FROM|UPDATE)\s+[\w.\"]+\s+(?:AS\s+)?(?!WHERE\b|SET\b|USING\b)(\w+)", stmt, re.I)
    src = f"{t} AS {am.group(1)}" if am else t
    kk = f"{am.group(1)}.{k}" if am else k
    try:
        text = sb._psql(head + f"\\echo {MARK}\nSELECT json_build_object('n', count(*)) FROM {src} WHERE {sb.frozen(where)};\n"
                        f"\\echo {MARK}\nSELECT coalesce(json_agg(json_build_array(lo, hi)), '[]'::json) FROM (SELECT ((array_agg(v ORDER BY v))[1])::text AS lo, "
                        f"((array_agg(v ORDER BY v DESC))[1])::text AS hi "
                        f"FROM (SELECT {kk} AS v, (row_number() OVER (ORDER BY {kk}) - 1) / {batch} AS b FROM {src} WHERE {sb.frozen(where)}) x GROUP BY b ORDER BY b) y;\n"
                        "ROLLBACK;\n")
    except Exception as e:      # noqa: BLE001 -- the share could not be made (a unique key on the column, a check)
        return {"skip": "bulk_no_share", "error": str(e)[:300]}
    parts = [json.loads(c) for c in [c.strip() for c in text.split(MARK)[1:]] if c]
    matched = int(parts[0]["n"]) if parts else 0
    bounds = parts[1] if len(parts) > 1 else []
    if matched < 2:
        return {"skip": "bulk_no_share", "error": f"{matched} rows match at the chosen values"}
    batches = [add_where(stmt, f"{kk} >= {_lit(lo)} AND {kk} <= {_lit(hi)}") for lo, hi in bounds]
    state = f"SELECT json_build_object('n', count(*), 'h', coalesce(sum(hashtextextended(codecop_s::text, 0)), 0)::text) FROM {t} codecop_s;\n"
    script = (head + "SAVEPOINT codecop_single;\n" + f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) {stmt};\n" + f"\\echo {MARK}\n" + state
              + "ROLLBACK TO SAVEPOINT codecop_single;\n"
              + "".join(f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) {b};\n" for b in batches)
              + f"\\echo {MARK}\n" + state + "ROLLBACK;\n")
    chunks = [json.loads(c) for c in [c.strip() for c in sb._psql(script).split(MARK)[1:]] if c]
    if len(chunks) != len(batches) + 3:
        return {"skip": "sandbox_could_not_run", "error": "the batched run did not complete"}
    single, s1 = chunks[0][0], chunks[1]
    per = [c[0] for c in chunks[2:-1]]
    s2 = chunks[-1]

    def nums(p):
        root = p["Plan"]
        return {"ms": round(float(p.get("Execution Time") or 0), 3), "wal_bytes": int(root.get("WAL Bytes") or 0),
                "pages": int(root.get("Shared Hit Blocks") or 0) + int(root.get("Shared Read Blocks") or 0) + int(root.get("Shared Dirtied Blocks") or 0),
                "triggers_ms": round(sum(float(tr.get("Time") or 0) for tr in p.get("Triggers") or []), 3)}
    one = nums(single)
    many = [nums(p) for p in per]
    out = {"table_rows": n_rows, "matched": matched, "share": float(cfg["bulk_share"]), "batches": len(batches), "batch_rows": batch,
           "single": one, "batched": {"ms_total": round(sum(x["ms"] for x in many), 3), "ms_longest": max(x["ms"] for x in many) if many else None,
                                      "wal_bytes": sum(x["wal_bytes"] for x in many)},
           "same_final_state": s1 == s2, "state": {"single": s1, "batched": s2}, "forced_columns": sorted(eq.values()),
           "batched_sql": for_display(batches[0] if batches else "", 1500)}
    out["summary"] = (f"{matched:,} of {n_rows:,} rows: one statement {one['ms']} ms (WAL {one['wal_bytes']:,} B); {len(batches)} batches, longest "
                      f"{out['batched']['ms_longest']} ms, total {out['batched']['ms_total']} ms")
    return out


def outcome(plan: dict, r: dict) -> dict:
    one, many = r.get("single") or {}, r.get("batched") or {}
    ev = {"matched": r.get("matched"), "table_rows": r.get("table_rows"), "single_ms": one.get("ms"), "single_wal_bytes": one.get("wal_bytes"),
          "triggers_ms": one.get("triggers_ms"), "batches": r.get("batches"), "longest_batch_ms": many.get("ms_longest"),
          "batched_total_ms": many.get("ms_total"), "batched_wal_bytes": many.get("wal_bytes")}
    if not r.get("same_final_state"):
        return done("batched_write_state_differs", **ev)
    if (one.get("ms") or 0) < float(plan.get("min_ms") or 5.0):
        return done("bulk_write_short", **ev)
    if many.get("ms_longest") is None or many["ms_longest"] * 2 > one["ms"]:
        return done("batched_write_no_shorter", **ev)
    from ..precision import TIME_MOVED
    if many.get("ms_total") is not None and many["ms_total"] > TIME_MOVED * one["ms"]:
        # the longest statement alone is not the gain: slower in total is a trade-off, never a win. Each side is timed
        # once, so a total within a tenth of the single statement's time is not shown faster (it flips with machine load)
        return done("batched_write_slower_total", trade_off=True, **ev)
    return done("batched_write_verified", **ev)
