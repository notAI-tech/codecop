"""row_lock_order: one write that locks many rows of a table, in the order the caller's list gives them.

Two shapes, PostgreSQL:
  list    `UPDATE / DELETE ... WHERE key IN (<list>)` or `= ANY(<array>)`. PostgreSQL locks the rows in the order its plan
          reaches them (an index scan sorts the array's keys; a sequential scan goes in heap order), not in the list's
          order: two such statements usually agree. Measured, not assumed.
  rows    an upsert (`INSERT ... ON CONFLICT`) of many rows in one transaction: a multi-row VALUES, `unnest(<arrays>)`, or
          one upsert per item of a loop inside a transaction. Rows are inserted, and their conflicts locked, in list order:
          two transactions with the same keys in other orders can wait on each other (a deadlock; one is rolled back).

The scenario: `sessions` sessions, each transaction takes `list_size` keys at random from `lock_rows` hot rows of the
table (seeded from its definition), in random order before the fix, sorted with the fix; the statement is the
repository's own text with the list bound to those keys (`statements: extracted`) when it binds. Deadlocks counted
before and after; every transaction must commit once (deadlocked ones are retried). Fixed when deadlocks happen before
and not after; none before is "the schedule ran; nothing collided" (the plan's own order already protects it).
"""

from __future__ import annotations

import re

from .bind import Unbound, analyze, named
from .schedule import Program

LIST = re.compile(r"(?P<col>[\w.\"]+)\s+IN\s*\(\s*(?P<p>«[^»]*»|\?|\$\d+|@\w+|:\w+|%s|%\(\w+\)s)\s*\)|"
                  r"(?P<col2>[\w.\"]+)\s*=\s*ANY\s*\(\s*(?P<p2>«[^»]*»|\?|\$\d+|@\w+|:\w+|%s|%\(\w+\)s)(?:::[\w\[\]]+)?\s*\)", re.I)
UPSERT = re.compile(r"^\s*INSERT\b.*\bON\s+CONFLICT\b", re.I | re.S)
ONE_OFF = re.compile(r"/(?:migrations?|alembic|scripts?|seeds?|fixtures|examples?|tests?)/", re.I)


def candidates(sites: list[dict], make) -> list[dict]:
    """Rule candidates over the query call sites (`make` is rules.candidate)."""
    out = []
    for q in sites:
        eng = q.get("engine") or ""
        if eng not in ("postgres", "") or q.get("is_test") or q.get("role") in ("migration", "test", "script") or ONE_OFF.search("/" + (q.get("file") or "")):
            continue
        if not q.get("origins") and not q.get("loop_context"):
            continue        # two writers at once need a path that runs it: a repository method nothing reaches is not scheduled
        sql = q.get("sql") or ""
        stmt = q.get("statement") or ""
        shape = None
        if stmt in ("update", "delete") and LIST.search(sql):
            shape = "list"
        elif stmt == "insert" and UPSERT.search(sql):
            multi = re.search(r"\bunnest\s*\(", sql, re.I) or len(re.findall(r"\)\s*,\s*\(", sql.split("VALUES", 1)[-1] if "VALUES" in sql.upper() else "")) > 0
            in_tx_loop = bool(q.get("in_loop") or q.get("loop_context"))
            if multi or in_tx_loop:
                shape = "rows"
        if not shape:
            continue
        t = (q.get("writes") or q.get("tables") or [""])[0]
        out.append(make("row_lock_order", file=q["file"], line=q["line"], symbol=q.get("symbol") or "", text=f"rows:{sql[:300]}",
                        engine=eng or "postgres", why=("locks the rows of a list" if shape == "list" else "upserts many rows in list order")
                        + f" in {str(t).split('.')[-1]}", site=q, write_sql=sql, shape=shape, tables=[t]))
    return out


def _placeholders(sql: str) -> str:
    """«name» parts (the ORM's values) as :names, so one binder reads every statement."""
    n = [0]

    def repl(m):
        n[0] += 1
        return f":codecop_v{n[0]}"
    return re.sub(r"«[^»]*»", repl, sql)


def facts(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .plan import Seeder, _seed_table
    sql = _placeholders(cand.get("write_sql") or "")
    if not sql:
        raise Unbound("no statement to replay")
    seeder = Seeder(inventory, catalog, engine)
    size = int(settings.get("list_size") or 10)
    rows = max(int(settings.get("lock_rows_many") or 10 * size), size + 2)
    if cand.get("shape") == "list":
        m = LIST.search(sql)
        if not m:
            raise Unbound("no list in the statement")
        col = (m.group("col") or m.group("col2")).replace('"', "").split(".")[-1]
        usql, _ = named(sql[:m.start()] + f"{m.group('col') or m.group('col2')} = ANY(:codecop_keys)" + sql[m.end():])
        a = analyze(usql.replace(":codecop_keys", "ARRAY[:codecop_keys]"), engine)
        T = a["main"]
        typ = re.sub(r"\s+(?:KEY|NULL|NOT|UNIQUE|REFERENCES)\b.*$", "", seeder.col(T, col).get("type") or "text", flags=re.I).strip() or "text"
        usql = usql.replace(":codecop_keys", f"CAST(:codecop_keys AS {typ}[])")
        params = {}
        for n, p in a["params"].items():
            if n == "codecop_keys":
                continue
            c = p.get("column") or next((s["column"] for s in a.get("set") or [] if s["param"] == n), None)
            if not c:
                raise Unbound(f"placeholder :{n} is not bound")
            params[n] = seeder.const(T, c)
        setup = seeder.setup([T]) + [_seed_table(seeder, T, rows, [a], unique={col.lower()})]
        return {"_extracted": True, "table": T, "key": col, "write_sql": usql, "params": params, "setup": setup, "rows": rows,
                "list_size": size, "shape": "list", "keys_sql": f'SELECT "{col}" FROM {_q(T)} ORDER BY 1', "count_sql": f"SELECT count(*) FROM {_q(T)}"}
    # rows: one upsert per key, in list order, in one transaction (a multi-row VALUES inserts in the same order)
    m = re.search(r"\bON\s+CONFLICT\s*\(\s*([^)]+)\)", sql, re.I)
    if not m:
        raise Unbound("the upsert names no conflict columns")
    keys = [c.strip().strip('"') for c in m.group(1).split(",")]
    usql, _ = named(sql)
    if re.search(r"\bunnest\s*\(", usql, re.I) or re.search(r"\)\s*,\s*\(", usql.split("VALUES", 1)[-1]):
        raise Unbound("a multi-row form: replayed one row per statement in list order (modelled)")
    a = analyze(usql, engine)
    T = a["main"]
    head = re.search(r"INSERT\s+INTO\s+[\w.\"]+\s*(?:AS\s+\w+\s*)?\(([^)]*)\)", usql, re.I)
    if not head:
        raise Unbound("the insert names no column list")
    cols = [c.strip().strip('"') for c in head.group(1).split(",")]
    vals = re.search(r"VALUES\s*\((.*?)\)\s*ON\s+CONFLICT", usql, re.I | re.S)
    if not vals:
        raise Unbound("no VALUES list")
    exprs = [v.strip() for v in vals.group(1).split(",")]
    if len(exprs) != len(cols):
        raise Unbound("VALUES does not match the column list")
    by_col = {c.lower(): e for c, e in zip(cols, exprs)}
    keyp = [by_col.get(k.lower(), "") for k in keys]
    if not all(re.fullmatch(r":\w+", p) for p in keyp):
        raise Unbound("a conflict column is not a plain parameter")
    first = keyp[0][1:]
    params = {}
    for c, e in zip(cols, exprs):
        if re.fullmatch(r":\w+", e) and e[1:] != first:
            params[e[1:]] = seeder.const(T, c)
    setup = seeder.setup([T]) + [_seed_table(seeder, T, rows, [], unique={keys[0].lower()}, extra_consts={k.lower(): params.get(by_col[k.lower()][1:])
                                                                                                        for k in keys[1:] if by_col[k.lower()][1:] in params})]
    return {"_extracted": True, "table": T, "key": keys[0], "write_sql": usql, "key_param": first, "params": params, "setup": setup, "rows": rows,
            "list_size": size, "shape": "rows", "keys_sql": f'SELECT "{keys[0]}" FROM {_q(T)} ORDER BY 1', "count_sql": f"SELECT count(*) FROM {_q(T)}"}


def _q(name: str) -> str:
    return ".".join('"' + p.replace('"', '') + '"' for p in str(name).split("."))


def build_scenario(f: dict):
    from .scenarios import Scenario, qi, session_keys
    t, key = f.get("table") or "codecop_items", f.get("key") or "id"
    size = int(f.get("list_size") or 10)
    rows = int(f.get("rows") or 10 * size)
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} ({qi(key)} integer PRIMARY KEY, n bigint NOT NULL DEFAULT 0)",
                               f"INSERT INTO {qi(t)} ({qi(key)}) SELECT x FROM generate_series(1, {rows}) AS g(x)"]
    shape = f.get("shape") or "rows"
    write = f.get("write_sql") or (f"INSERT INTO {qi(t)} ({qi(key)}, n) VALUES (:k, 1) ON CONFLICT ({qi(key)}) DO UPDATE SET n = {qi(t)}.n + 1"
                                   if shape == "rows" else f"UPDATE {qi(t)} SET n = n + 1 WHERE {qi(key)} = ANY(CAST(:codecop_keys AS integer[]))")
    kp = f.get("key_param") or "k"
    params = dict(f.get("params") or {})
    count = f.get("count_sql") or f"SELECT count(*) FROM {qi(t)}"
    sessions, ops = int(f.get("sessions") or 8), int(f.get("operations") or 40)

    def program(ordered: bool) -> Program:
        def step(s, i, k):
            keys = s.rng.sample(session_keys(s, f, list(range(1, rows + 1))), min(size, rows))
            if ordered:
                keys = sorted(keys)
            s.begin()
            if shape == "list":
                s.q(write, {**params, "codecop_keys": keys})
            else:
                for one in keys:
                    s.q(write, {**params, kp: one})
            s.commit()
            return True

        def check(c, sessions_):
            got = int(c.run(count)[0][0] or 0)
            return {"rows": got}, got, None
        return Program(setup=setup, step=step, check=check, on_error="retry", max_retries=50)

    before = (f"-- {size} keys in the order the caller gives them\n{write}" if shape == "list" else
              f"-- one transaction: for each of {size} keys, in the caller's order\n{write}")
    return Scenario("row_lock_order", "postgres", {"before": program(False), "after": program(True)},
                    invariant="every transaction committed once (after retries)", statements="extracted" if f.get("write_sql") else "modelled",
                    sessions=sessions, operations=ops, think_ms=0.0, hot_rows=rows, of=sessions * ops,
                    fix={"change": "consistent_lock_order", "before": before, "after": "-- the keys sorted before the write: keys = sorted(keys)\n" + write},
                    tradeoff="None in the result; the code sorts the list (by the conflict key) before it writes.",
                    compared="every transaction committed once")
