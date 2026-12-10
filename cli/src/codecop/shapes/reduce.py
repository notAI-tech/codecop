"""Rows the code only reduces to numbers, moved into the database (the `count` rule's forms `distinct_in_database` and
`tally_in_database`; discover/reductions.py finds the reductions, result_use `distinct` / `tally` carries them).

  distinct  `new Set(rows.map(r => r.x)).size`, `len({r.x for r in rows})`, a Prisma `distinct: [x]` read only counted:
            SELECT count(*) FROM (SELECT DISTINCT x FROM (<statement>)) (a missing value counts once, as in the code)
  tally     a loop that adds 1 or a column per row to counters or to maps keyed by columns: one GROUP BY over the union of
            the keys with one count / sum per counter (FILTER-like CASE under an `if`); every counter is rebuilt from it

Same output: the statement's rows are reduced here the way the code does (JavaScript truthiness for a TypeScript `if`) and
compared with what the aggregate gives, map by map (integers exactly, any other number within REL_TOL, said). Measured:
rows and bytes sent, reads and server time of both. A walk over pages (the loop pages through the statement) is the whole
walk: the statement without its LIMIT/OFFSET. A read the client caps (Supabase's max_rows: `LIMIT 1000` in the text that
the code did not write) gives the code fewer rows than the table holds: measured above the cap too, it is a problem found
with both numbers (the aggregate as the fix), never fixed; when the statement filters on a key (one developer, one day)
and the rows above the cap were made to match it, how many rows one key has is the question, not a problem found.
"""

from __future__ import annotations

import json
import math
import re

from . import done
from .common import number, reads, split_select

FORMS = ("distinct_in_database", "tally_in_database")
SHAPES = {"distinct": "distinct_in_database", "tally": "tally_in_database"}
REL_TOL = 1e-9
CAP_NOTE = re.compile(r"capped at max_rows (\d+)")
ENGINES = ("postgres", "sqlite")


def code_use(s: dict) -> tuple[str, dict] | None:
    """(`distinct` | `tally`, {keys} | {tallies}) when every caller that uses the rows reduces them the same way, and none
    uses them for anything else (a test whether there are any is answered by the aggregate as well)."""
    callers = (s.get("result_use") or {}).get("callers") or []
    red = [u for u in callers if u.get("use") in SHAPES]
    if not red or any(u.get("use") not in tuple(SHAPES) + ("exists", "at_least", "control") for u in callers):
        return None
    specs = {json.dumps({k: u.get(k) for k in ("use", "keys", "tallies")}, sort_keys=True) for u in red}
    if len(specs) != 1:
        return None
    u = red[0]
    return u["use"], ({"keys": u["keys"]} if u["use"] == "distinct" else {"tallies": u["tallies"]})


def client_cap(s: dict) -> int | None:
    m = CAP_NOTE.search(str((s.get("orm") or {}).get("notes") or ""))
    return int(m.group(1)) if m else None


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(v) -> str:
    return str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"


def _cond(when: dict) -> str:
    c = _q(when["col"])
    if when.get("eq") is not None:
        return f"{c} = {_lit(when['eq'])}"
    return f"({c} IS NOT NULL AND CAST({c} AS text) NOT IN ('', '0', 'false'))"


def keys_of(spec: dict) -> list[str]:
    out: list[str] = []
    for t in spec.get("tallies") or []:
        out += [k for k in t["keys"] if k not in out]
    return out


def variant(sql: str, use: str, spec: dict, cap: int | None, walk: bool, engine: str) -> tuple[dict | None, str]:
    if engine == "mongodb":         # the same forms as a $group command (no client caps rows on MongoDB)
        from .mongocount import reduce_variant
        return reduce_variant(sql, use, spec, walk, SHAPES[use])
    if engine not in ENGINES:
        return None, f"no aggregate form written for {engine or 'this engine'}"
    p = split_select(sql)
    if p is None:
        return None, "not a plain SELECT"
    if p["grouped"] or p["distinct"]:
        return None, "the statement is grouped or DISTINCT already"
    if walk:
        full = code = f"SELECT {p['cols']} {p['body']}"         # the whole walk: every page's rows
    elif cap:
        if p["limit"] != str(cap) or p["offset"]:
            return None, "the client's cap is not the statement's LIMIT"
        full, code = f"SELECT {p['cols']} {p['body']}", p["sql"]
    else:
        full = code = p["sql"]
    if use == "distinct":
        agg = f"SELECT count(*) AS codecop_n FROM (SELECT DISTINCT {', '.join(_q(k) for k in spec['keys'])} FROM ({full}) codecop_t) codecop_d"
    else:
        keys = keys_of(spec)
        cols = [f"{_q(k)} AS codecop_k{i}" for i, k in enumerate(keys)]
        for j, t in enumerate(spec["tallies"]):
            v = _q(t["value"]) if t["agg"] == "sum" else "1"
            if t.get("when"):
                cols.append(f"{'coalesce(sum' if t['agg'] == 'count' else 'sum'}(CASE WHEN {_cond(t['when'])} THEN {v} END)"
                            f"{', 0)' if t['agg'] == 'count' else ')'} AS codecop_a{j}")
                if t["keys"]:
                    cols.append(f"coalesce(sum(CASE WHEN {_cond(t['when'])} THEN 1 END), 0) AS codecop_w{j}")
            else:
                cols.append(f"{'count(*)' if t['agg'] == 'count' else f'sum({v})'} AS codecop_a{j}")
        agg = f"SELECT {', '.join(cols)} FROM ({full}) codecop_t" + (f" GROUP BY {', '.join(_q(k) for k in keys)}" if keys else "")
    return {"form": SHAPES[use], "sql": agg, "code_sql": code, "full_sql": full, "cap": cap, "walk": walk, "use": use, **spec}, ""


# --- the code's reduction, replayed on the statement's rows -------------------------------------------------------------

def _key(v) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def _truthy(v, js: bool) -> bool:
    if js and isinstance(v, (list, dict)):
        return True
    if isinstance(v, float) and math.isnan(v):
        return False
    return bool(v)


def _passes(row: dict, when: dict | None) -> bool:
    if not when:
        return True
    v = row.get(when["col"])
    return v == when["eq"] if when.get("eq") is not None else _truthy(v, when.get("js", True))


def code_answer(v: dict, rows: list[dict]):
    """What the code computes from `rows`: a number (distinct) or {counter: {key: number}}. None when a column the code
    reads is not in the rows, or a summed value is not a number."""
    need = v.get("keys") or keys_of(v) + [c for t in v.get("tallies") or [] for c in (t["value"], (t.get("when") or {}).get("col")) if c]
    if rows and any(k not in rows[0] for k in need):
        return None
    if v["use"] == "distinct":
        return len({tuple(_key(r.get(k)) for k in v["keys"]) for r in rows})
    out: dict = {}
    for j, t in enumerate(v["tallies"]):
        m: dict = {}
        for r in rows:
            if not _passes(r, t.get("when")):
                continue
            k = "|".join(_key(r.get(c)) for c in t["keys"])
            x = 1 if t["agg"] == "count" else r.get(t["value"])
            if x is None:
                x = 0
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                return None
            m[k] = m.get(k, 0) + x
        if not t["keys"]:
            m.setdefault("", 0)       # a counter the code set to zero before the loop
        out[str(j)] = m
    return out


def db_answer(v: dict, rows: list[dict]):
    if v["use"] == "distinct":
        return number(rows) if rows else 0
    keys = keys_of(v)
    out: dict = {}
    for j, t in enumerate(v["tallies"]):
        m: dict = {}
        for r in rows:
            if t.get("when") and t["keys"] and not r.get(f"codecop_w{j}"):
                continue          # no row passed the code's test for this key: the code made no entry for it
            k = "|".join(_key(r.get(f"codecop_k{keys.index(c)}")) for c in t["keys"])
            x = r.get(f"codecop_a{j}")
            x = 0 if x is None else x
            if isinstance(x, str):
                try:
                    x = float(x) if "." in x else int(x)
                except ValueError:
                    return None
            m[k] = m.get(k, 0) + x
        if not t["keys"]:
            m.setdefault("", 0)
        out[str(j)] = m
    return out


def same(a, b) -> tuple[bool, bool]:
    """(the same, a tolerance was needed): integers exactly, other numbers within REL_TOL."""
    if a is None or b is None:
        return False, False
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a) != set(b):
            return False, False
        tol = False
        for k in a:
            ok, t = same(a[k], b[k])
            if not ok:
                return False, False
            tol = tol or t
        return True, tol
    if isinstance(a, int) and isinstance(b, int):
        return a == b, False
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return False, False
    return math.isclose(fa, fb, rel_tol=REL_TOL, abs_tol=REL_TOL), True


def _size(ans) -> int | None:
    """A distinct count, or the entries of the largest map: what a summary shows."""
    if ans is None:
        return None
    return ans if isinstance(ans, (int, float)) else max((len(m) for m in ans.values()), default=0)


def _total(ans):
    """The number the code shows first: a distinct count, or the first counter's sum over its keys."""
    if ans is None or isinstance(ans, (int, float)):
        return ans
    first = next(iter(ans.values()), {})
    return sum(first.values())


# --- the run --------------------------------------------------------------------------------------------------------------

def run(sb, plan: dict, cfg: dict, params: dict, runs: int) -> dict:
    v = plan["variant"]
    froz = getattr(sb, "frozen", lambda x: x)
    pg = getattr(sb, "engine", "") == "postgres" and hasattr(sb, "_psql")
    capped = v["code_sql"] != v["full_sql"]
    out: dict = {"pages": True}
    if pg:
        from ..engines.postgres import render_params
        from .common import share_setup, tx_run
        code, full, agg = (render_params(v[k], params) for k in ("code_sql", "full_sql", "sql"))
        setup, forced = share_setup(sb, v["full_sql"], params, plan.get("defs") or {}, float(cfg["bulk_share"]))
        size = "SELECT coalesce(sum(pg_column_size(codecop_r.*)), 0) AS b FROM ({}) codecop_r"
        items = [("rows", code), ("rows", agg), ("explain", code), ("explain", agg), ("rows", size.format(code)), ("rows", size.format(agg))]
        if capped:
            items.append(("rows", full))
        got = tx_run(sb, setup, items, runs)
        code_rows, agg_rows, b, a = got[0], got[1], got[2], got[3]
        out["bytes_sent"] = {"before": number(got[4]), "after": number(got[5])}
        full_rows = got[6] if capped else code_rows
        out["forced"] = forced
    else:
        code_rows, agg_rows = sb.rows(froz(v["code_sql"]), params), sb.rows(froz(v["sql"]), params)
        full_rows = sb.rows(froz(v["full_sql"]), params) if capped else code_rows
        mb, ma = sb.measure(v["code_sql"], params, runs), sb.measure(v["sql"], params, runs)
        b, a = reads(mb), reads(ma)
        if mb.result_bytes is not None and ma.result_bytes is not None:       # where the server counts them (MongoDB)
            out["bytes_sent"] = {"before": int(mb.result_bytes), "after": int(ma.result_bytes)}
        forced = None
    c, f, d = code_answer(v, code_rows), code_answer(v, full_rows), db_answer(v, agg_rows)
    ok_full, tol = same(f, d)
    out.update(before=b, after=a, statement_rows=len(code_rows), full_rows=len(full_rows), variant_rows=len(agg_rows),
               replayed=c is not None and f is not None, same_full=ok_full, same_code=same(c, d)[0], tolerance=REL_TOL if tol else None,
               code_number=_total(c), full_number=_total(f), database_number=_total(d), code_size=_size(c), database_size=_size(d))
    what = "distinct values" if v["use"] == "distinct" else "a tally"
    read = (f"documents examined {b.get('read_rows', 0):,} -> {a.get('read_rows', 0):,}, index keys examined {b['keys_examined']:,} -> "
            f"{a.get('keys_examined', 0):,}, bytes sent {out['bytes_sent']['before']:,} -> {out['bytes_sent']['after']:,}"
            if "keys_examined" in b and out.get("bytes_sent") else f"read {b.get('read_bytes', 0):,} -> {a.get('read_bytes', 0):,} B")
    out["summary"] = (f"{v['form']}: {what}: rows sent {len(code_rows):,} -> {len(agg_rows):,}, {read}, "
                      f"{b.get('duration_ms', 0)} -> {a.get('duration_ms', 0)} ms"
                      + (f"; the code's number {_total(c)} from {len(code_rows):,} rows (capped at {v['cap']:,}), all {len(full_rows):,} rows give {_total(d)}"
                         if v.get("cap") else "")
                      + (f"; {forced['rows']:,} of {forced['of']:,} rows made to match {', '.join(forced['columns'])}" if forced else ""))
    return out


def outcome(plan: dict, r: dict) -> dict:
    v = plan["variant"]
    b, a = r.get("before") or {}, r.get("after") or {}
    if not b.get("ok") or not a.get("ok"):
        return done("sandbox_could_not_run", error=(b.get("error") or a.get("error") or "")[:200])
    ev = dict(rows_sent=[r.get("statement_rows"), r.get("variant_rows")], bytes_sent=list((r.get("bytes_sent") or {}).values()) or None,
              read_bytes=[b.get("read_bytes"), a.get("read_bytes")], read_rows=[b.get("read_rows"), a.get("read_rows")],
              duration_ms=[b.get("duration_ms"), a.get("duration_ms")], code_number=r.get("code_number"),
              database_number=r.get("database_number"), **({"tolerance": r["tolerance"]} if r.get("tolerance") else {}),
              **({"keys_examined": [b["keys_examined"], a.get("keys_examined")]} if "keys_examined" in b else {}))
    if not r.get("replayed"):
        return done("aggregate_not_replayed", **ev)
    if not r.get("same_full"):
        return done("count_answer_differs", **ev)
    if v.get("cap"):
        ev.update(cap=v["cap"], rows_in_table=r.get("full_rows"))
        if (r.get("full_rows") or 0) > v["cap"] and not r.get("same_code"):
            forced = r.get("forced") or {}
            if forced.get("columns"):
                # the rows were made to match the statement's equality filters: more than the cap for one value of them
                # is an assumption about production, said, not a problem found
                ev.update(rows_per_key_assumed=forced.get("rows"), key_columns=forced.get("columns"))
                return done("aggregate_cap_needs_rows_per_key", **ev)
            return done("aggregate_client_cap_cuts_answer", **ev)
        return done("aggregate_cap_not_reached", **ev)
    if (r.get("statement_rows") or 0) <= (r.get("variant_rows") or 0):
        return done("result_not_larger", **ev)
    return done("aggregate_in_database_verified", **ev)


# --- the words of the fix: what the client can write ------------------------------------------------------------------

def fix_words(v: dict, library: str) -> str:
    if v.get("engine") == "mongodb":
        from .mongocount import fix_words as mongo_words
        return mongo_words(v, v.get("model") or "")
    lib = (library or "").lower()
    if v["use"] == "distinct":
        cols = ", ".join(v["keys"])
        how = {"prisma": f"prisma.$queryRaw`SELECT count(DISTINCT {cols}) ...` (Prisma's count takes no distinct, and groupBy still sends one row per value)",
               "drizzle": f"db.select({{ n: countDistinct(t.{v['keys'][0]}) }}).from(t).where(...)",
               "supabase": f"a database function returning count(DISTINCT {cols}), called with .rpc() (the client cannot count distinct values itself)",
               "sqlalchemy": f"select(func.count(distinct(T.{v['keys'][0]}))).where(...)",
               "django": f".aggregate(n=Count('{v['keys'][0]}', distinct=True))"}.get(lib)
        return (how or f"SELECT count(DISTINCT {cols}) ...") + "; count(DISTINCT) leaves out a missing value, which the code counts once"
    keys = keys_of(v)
    aggs = sorted({"count(*)" if t["agg"] == "count" else f"sum({t['value']})" for t in v["tallies"]})
    by = ", ".join(keys)
    how = {"prisma": f"prisma.<model>.groupBy({{ by: [{', '.join(repr(k) for k in keys)}], _count: {{ _all: true }}{', _sum: {...}' if any('sum' in x for x in aggs) else ''} }})"
                     if keys else "prisma.<model>.aggregate({ _count: true, _sum: {...} })",
           "drizzle": f"db.select({{ ..., n: count(){', s: sum(...)' if any('sum' in x for x in aggs) else ''} }}).from(t).where(...)" + (f".groupBy({by})" if keys else ""),
           "supabase": (f"a database function with GROUP BY {by}, called with .rpc()" if keys else
                        "a database function returning the " + " and ".join(aggs) + ", called with .rpc() (a plain count: "
                        "select('*', { count: 'exact', head: true }) with the same filters)"),
           "sqlalchemy": f"select({by}, func.count(), ...).group_by({by})" if keys else "select(func.count(), func.sum(...))",
           "django": f".values({by}).annotate(n=Count('pk'), ...)" if keys else ".aggregate(n=Count('pk'), ...)"}.get(lib)
    words = how or (f"SELECT {by}, {', '.join(aggs)} ... GROUP BY {by}" if keys else f"SELECT {', '.join(aggs)} ...")
    if v.get("walk"):
        words += "; one statement instead of the walk over pages"
    return words + "; what the code then does with the totals (a sort, a top N) stays as it is"
