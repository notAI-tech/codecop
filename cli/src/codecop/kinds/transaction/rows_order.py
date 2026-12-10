"""row_lock_order: one write that locks many rows of a table, in the order the caller's list gives them.

Two shapes, PostgreSQL:
  list    `UPDATE / DELETE ... WHERE key IN (<list>)` or `= ANY(<array>)`. PostgreSQL locks the rows in the order its plan
          reaches them (an index scan sorts the array's keys; a sequential scan goes in heap order), not in the list's
          order: two such statements agree. No longer a candidate (its deadlocks in the sandbox came from small
          seq-scanned copies); the replay below is kept for saved candidates.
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


def _loop_in_transaction(q: dict, blocks: list[dict] | None) -> bool:
    """Whether a transaction block encloses a loop the upsert runs in: one transaction then writes many rows. Without
    one, each upsert commits on its own and holds one row's lock: no other order can wait on it. Without the kind's
    blocks (an older caller), the loop alone counts, as before."""
    if blocks is None:
        return True
    for lc in q.get("loop_context") or []:
        if not isinstance(lc, dict) or not lc.get("line"):
            continue
        for b in blocks:
            if b.get("file") == lc.get("file") and int(b.get("line") or 0) <= int(lc["line"]) <= int(b.get("end_line") or 0):
                return True
    return False


SORTS = re.compile(r"\bsort\.\w+\s*\(|\bslices\.Sort\w*\s*\(|\bsorted\s*\(|\.sort\s*\(|\.sorted\s*\(|\bCollections\.sort\s*\(|"
                   r"\.sort_by\w*\s*\(|\.sort_unstable\w*\s*\(", re.I)


def _sorted_before(src, q: dict) -> bool:
    """A value the statement is sent with was sorted before it: in the function (`sort.Strings(keys)`, `sorted(keys)`,
    `keys.sort()`), or it was returned by a function of the repository whose body sorts (`days := uniqueDays(..)`).
    Two transactions then lock their rows in the same order."""
    lines = src.lines(q["file"])
    start = src.start_of(q) - 1
    end = int(q.get("end_line") or q["line"])
    call = "\n".join(lines[int(q["line"]) - 1:end])
    call = re.sub(r'"""[\s\S]*?"""|`[^`]*`|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'', " ", call)
    names = set(re.findall(r"(?<![\w$.])([A-Za-z_]\w*)\b(?!\s*\()", call)) - {"ctx", "tx", "conn", "err", "nil", "None", "self", "s", "q"}
    before = lines[start:int(q["line"]) - 1]
    for n in names:
        e = re.escape(n)
        for ln in before:
            if SORTS.search(ln) and re.search(rf"(?<![\w$]){e}\b", ln) and not re.search(rf"(?<![\w$]){e}\s*(?::=|=(?!=))", ln.split("sort", 1)[-1]):
                return True             # sort.Strings(keys) / sorted(keys) / keys.sort()
            m = re.match(rf"\s*(?:\w+\s*,\s*)?(?:var\s+|const\s+|let\s+)?{e}\s*(?:,\s*\w+\s*)?(?::=|=(?!=))\s*(?:\w+\.)?(\w+)\s*\(", ln)
            if m and src.body_sorts(q, m.group(1)):
                return True             # keys := uniqueSorted(items)
    return False


def candidates(sites: list[dict], make, blocks: list[dict] | None = None, src=None, counts: dict | None = None) -> list[dict]:
    """Rule candidates over the query call sites (`make` is rules.candidate; `blocks` the kind's transaction blocks;
    `src` the repository's source, for the locks and sorts before the statement)."""
    out = []
    counts = counts if counts is not None else {}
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
            # one statement locks its rows in its plan's order (an index scan sorts the array's keys), not the list's:
            # two such statements agree. The sandbox showed deadlocks only on small seq-scanned copies whose updated
            # rows moved in the heap, a fact of the copy, not of production; not claimed
            counts["row_lock_order.one_statement_plan_order"] = counts.get("row_lock_order.one_statement_plan_order", 0) + 1
            continue
        if stmt == "insert" and UPSERT.search(sql):
            multi = re.search(r"\bunnest\s*\(", sql, re.I) or len(re.findall(r"\)\s*,\s*\(", sql.split("VALUES", 1)[-1] if "VALUES" in sql.upper() else "")) > 0
            in_tx_loop = bool(q.get("in_loop") or q.get("loop_context")) and _loop_in_transaction(q, blocks)
            if multi or in_tx_loop:
                shape = "rows"
        if not shape:
            continue
        if src is not None:
            if src.serialised(q, q["line"]):
                counts["already_safe.row_lock_order_locked_first"] = counts.get("already_safe.row_lock_order_locked_first", 0) + 1
                continue        # a lease row, a parent row or an advisory lock taken first: one writer of these rows at a time
            if _sorted_before(src, q):
                counts["already_safe.row_lock_order_sorted"] = counts.get("already_safe.row_lock_order_sorted", 0) + 1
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
        for n in re.findall(r"(?<!:):(\w+)", e):          # `:p`, and `CAST(:p AS ...)`: the value of its column
            if n != first:
                params.setdefault(n, seeder.const(T, c))
    # placeholders outside VALUES (`DO UPDATE SET col = :p`, `WHERE col = :p`): every one is bound, or the statement is
    # not replayed; one left unbound fails in the driver on every operation (CodeCop's error, not the database's)
    for n, p in a["params"].items():
        if n == first or n in params:
            continue
        if not p.get("column"):
            raise Unbound(f"placeholder :{n} is not bound")
        params[n] = seeder.const(T, p["column"])
    # the primary key keeps a value per seeded row even when the statement binds it (`id` in VALUES): the upserts all meet
    # their conflict on the seeded keys, so the bound value is never inserted; one value in every row fails the load
    pk = {c["name"].lower() for c in seeder.d(T)["columns"] if c.get("pk")} - {k.lower() for k in keys[1:]}
    setup = seeder.setup([T]) + [_seed_table(seeder, T, rows, [], unique={keys[0].lower()} | pk, extra_consts={k.lower(): params.get(by_col[k.lower()][1:])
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
            pool = session_keys(s, f, list(range(1, rows + 1)))      # the seeded keys (fewer when a unique index dropped some)
            keys = s.rng.sample(pool, min(size, len(pool)))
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
