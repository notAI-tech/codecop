"""The canonical contention scenarios: for each, the program CodeCop's sessions run before the fix and with it, the final
state it reads, and the invariant a serial execution keeps. Statements come from `bind.py` (the repository's own
statements, bound to generated rows: `statements = extracted`) or, when they cannot be bound, are modelled on the
shape's tables and columns (`statements = modelled`). Every scenario says what it compares.

Scenario codes (the finding's `scenario`): queue_claim, poll_then_mark, fk_without_index, call_in_transaction,
read_modify_write, lock_order, sqlite_deferred_begin, sqlite_no_wal_timeout, row_lock_order, check_then_insert.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .schedule import DbError, Program

CODES = ("queue_claim", "poll_then_mark", "fk_without_index", "call_in_transaction", "read_modify_write", "lock_order",
         "sqlite_deferred_begin", "sqlite_no_wal_timeout", "row_lock_order", "check_then_insert", "next_number", "next_number_cliff")
# the measure the verdict rests on, per scenario, and the harm the scenario can show
VERDICT = {"queue_claim": "throughput", "poll_then_mark": "duplicates", "fk_without_index": "delete_ms",
           "call_in_transaction": "lock_hold_ms", "read_modify_write": "lost_updates", "lock_order": "deadlocks",
           "sqlite_deferred_begin": "busy_errors", "sqlite_no_wal_timeout": "failed_writes", "row_lock_order": "deadlocks",
           "check_then_insert": "duplicates", "next_number": "failed_writes", "next_number_cliff": "failed_writes"}
HARM = {"queue_claim": "speed", "poll_then_mark": "correctness", "fk_without_index": "speed", "call_in_transaction": "speed",
        "read_modify_write": "correctness", "lock_order": "both", "sqlite_deferred_begin": "correctness",
        "sqlite_no_wal_timeout": "correctness", "row_lock_order": "both", "check_then_insert": "correctness",
        # the cliff: harm correctness, labelled "Fails at scale" by its rule (Transaction.rule_harm), never a correctness bug
        "next_number": "correctness", "next_number_cliff": "correctness"}
# a scenario whose wrong result needs two workers at once: measured at 1, 2 and k workers
WORKER_SENSITIVE = {"poll_then_mark", "read_modify_write", "lock_order", "queue_claim", "sqlite_deferred_begin",
                    "sqlite_no_wal_timeout", "call_in_transaction", "row_lock_order", "check_then_insert", "next_number"}
SKIP = re.compile(r"\bSKIP\s+LOCKED\b|\bNOWAIT\b", re.I)


@dataclass
class Scenario:
    code: str
    engine: str
    variants: dict                     # name -> Program ("before", "after", optionally "after_lock")
    invariant: str
    statements: str = "modelled"       # extracted | modelled
    sessions: int = 8
    operations: int = 20
    think_ms: float = 20.0
    hot_rows: int | None = None
    batch: int | None = None
    items: int | None = None
    db_settings: dict = field(default_factory=dict)   # variant -> SqliteDb settings (journal_mode, busy_timeout_ms)
    fix: dict = field(default_factory=dict)            # {change, before, after}
    tradeoff: str = ""
    compared: str = ""                  # what the final-state check compares, in a few words
    of: int | None = None               # the whole a count is out of (operations in all)

    @property
    def verdict(self) -> str:
        return VERDICT[self.code]

    @property
    def harm(self) -> str:
        return HARM[self.code]


def series(engine: str, n: int) -> str:
    """A FROM item with one column `x` = 1..n."""
    if engine == "postgres":
        return f"generate_series(1, {int(n)}) AS g(x)"
    return f"(WITH RECURSIVE g(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM g WHERE x < {int(n)}) SELECT x FROM g) AS g"


def _first(rows):
    """The first column of the first row; None when the key selects no row (a key the fixture did not write)."""
    return rows[0][0] if rows and rows[0] else None


def qi(name: str) -> str:
    """A quoted identifier (schema.table kept as two)."""
    return ".".join('"' + p.replace('"', '') + '"' for p in str(name).split("."))


def session_keys(s, f: dict, default: list) -> list:
    """The hot rows' keys: generated keys (a uuid, say) are read once per session from the seeded table."""
    if f.get("keys_sql"):
        if getattr(s, "_keys", None) is None:
            s._keys = [r[0] for r in s.conn.run(f["keys_sql"])]
        return s._keys
    return default


def digest(rows) -> str:
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:12]


# --- 1. a queue claimed with FOR UPDATE: waits behind each other; SKIP LOCKED lets them pass ----------------------------

def queue_claim(f: dict) -> Scenario:
    """`f`: engine postgres; table, key, status column and its pending/done values; claim_sql (the repository's claim
    with :params bound) and done_sql (:id), or modelled ones; items, sessions, think_ms (the job's work inside the claim)."""
    t, key, st = f.get("table") or "codecop_jobs", f.get("key") or "id", f.get("status_col") or "status"
    pending, done = f.get("pending") or "pending", f.get("done") or "done"
    items = int(f.get("items") or 200)
    setup = f.get("setup") or [
        f"CREATE TABLE {qi(t)} ({qi(key)} bigint PRIMARY KEY, {qi(st)} text NOT NULL, codecop_worker int, codecop_attempts int NOT NULL DEFAULT 0)",
        f"INSERT INTO {qi(t)} ({qi(key)}, {qi(st)}) SELECT x, '{pending}' FROM {series('postgres', items)}",
        f"CREATE INDEX ON {qi(t)} ({qi(st)}, {qi(key)})"]
    claim = f.get("claim_sql") or f"SELECT {qi(key)} FROM {qi(t)} WHERE {qi(st)} = '{pending}' ORDER BY {qi(key)} LIMIT 1 FOR UPDATE"
    claim_params = f.get("claim_params") or {}
    done_sql = f.get("done_sql") or f"UPDATE {qi(t)} SET {qi(st)} = '{done}' WHERE {qi(key)} = :id"
    fixed = add_skip_locked(claim)
    think = float(f.get("think_ms") if f.get("think_ms") is not None else 5)
    kidx = int(f.get("key_index") or 0)
    done_params = dict(f.get("done_params") or {})
    count_done = f.get("count_done_sql") or f"SELECT count(*) FROM {qi(t)} WHERE {qi(st)} = '{done}'"

    def program(sql: str) -> Program:
        def step(s, i, k):
            s.begin()
            import time as _t
            a = _t.perf_counter()
            rows = s.q(sql, claim_params)
            s.waits_ms.append((_t.perf_counter() - a) * 1000)
            if not rows:
                s.rollback()
                return False
            item = rows[0][kidx]
            s.call(think, act=item)
            s.q(done_sql, {**done_params, "id": item})
            s.commit()
            return True

        def check(c, sessions):
            n = c.run(count_done)[0][0]
            acts = [a for s in sessions for a in s.acts]
            dups = len(acts) - len(set(acts))
            return {"done": n, "duplicates": dups, "items": items}, n, n == items and dups == 0
        return Program(setup=setup, step=step, check=check, until_empty=True)

    return Scenario("queue_claim", "postgres", {"before": program(claim), "after": program(fixed)},
                    invariant="every job done exactly once", statements="extracted" if f.get("claim_sql") else "modelled",
                    sessions=int(f.get("sessions") or 8), think_ms=think, items=items, of=items,
                    fix={"change": "skip_locked", "before": claim, "after": fixed},
                    tradeoff="Jobs are taken a little out of order: a row another worker holds is passed over, not waited for.",
                    compared="jobs done, and each job done once")


def add_skip_locked(sql: str) -> str:
    if SKIP.search(sql):
        return sql
    m = re.search(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE(?:\s+OF\s+[\w\".,\s]+?)?(?=\s*(?:;|$|\)))", sql, re.I)
    if not m:
        return sql.rstrip().rstrip(";") + " FOR UPDATE SKIP LOCKED"
    return sql[:m.end()] + " SKIP LOCKED" + sql[m.end():]


# --- 2. poll, act, then mark: two pollers act on the same item ----------------------------------------------------------

def poll_then_mark(f: dict) -> Scenario:
    """`f`: select_sql (:params) returning candidates, item_index (the column holding the item's key), mark_sql with
    :item, claim_sql (the mark as a claim: changes a row only when the item was not marked yet; INSERT .. ON CONFLICT DO
    NOTHING is one already), count_marked_sql, setup, items, batch, think_ms (the act: a post, a send)."""
    engine = f.get("engine") or "postgres"
    items = int(f.get("items") or 100)
    batch = int(f.get("batch") or 20)
    t = f.get("table") or "codecop_items"
    setup = f.get("setup") or [
        f"CREATE TABLE {qi(t)} (id integer PRIMARY KEY, delivered_at text)",
        f"INSERT INTO {qi(t)} (id) SELECT x FROM {series(engine, items)}"]
    select = f.get("select_sql") or f"SELECT id FROM {qi(t)} WHERE delivered_at IS NULL ORDER BY id LIMIT :batch"
    params = dict(f.get("select_params") or {"batch": batch})
    idx = int(f.get("item_index") or 0)
    mark = f.get("mark_sql") or f"UPDATE {qi(t)} SET delivered_at = 'x' WHERE id = :item"
    claim = f.get("claim_sql") or f"UPDATE {qi(t)} SET delivered_at = 'x' WHERE id = :item AND delivered_at IS NULL"
    mark_params = dict(f.get("mark_params") or {})
    counted = f.get("count_marked_sql") or f"SELECT count(*) FROM {qi(t)} WHERE delivered_at IS NOT NULL"
    think = float(f.get("think_ms") if f.get("think_ms") is not None else 20)
    idle_polls = int(f.get("idle_polls") or 2)

    def program(claim_first: bool) -> Program:
        def step(s, i, k):
            rows = s.q(select, params)
            if not rows:
                s.rng_idle = getattr(s, "rng_idle", 0) + 1
                if s.rng_idle >= idle_polls:
                    return False
                s.call(think / 2)
                return True
            s.rng_idle = 0
            for r in rows:
                item = r[idx]
                if claim_first:
                    s.q(claim, {**mark_params, "item": item})
                    if s.rowcount == 1:
                        s.call(think, act=item)
                else:
                    s.call(think, act=item)
                    s.q(mark, {**mark_params, "item": item})
            return True

        def check(c, sessions):
            marked = c.run(counted)[0][0]
            acts = [a for s in sessions for a in s.acts]
            dups = len(acts) - len(set(acts))
            return ({"acts": len(acts), "duplicates": dups, "marked": marked, "items": items},
                    (marked, len(set(acts))), dups == 0 and len(set(acts)) == items and marked == items)
        return Program(setup=setup, step=step, check=check, until_empty=True)

    return Scenario("poll_then_mark", engine, {"before": program(False), "after": program(True)},
                    invariant="every item acted on exactly once, and marked", statements="extracted" if f.get("select_sql") else "modelled",
                    sessions=int(f.get("sessions") or 2), think_ms=think, batch=batch, items=items, of=items,
                    fix={"change": "claim_first", "before": f"{select}\n-- act (post, send) on each row\n{mark}",
                         "after": f"{select}\n{claim}  -- claim first; act only when it changed a row"},
                    tradeoff="An item claimed and then failed is marked but not done: the act needs a retry or a lease "
                             "(at most once instead of at least once).",
                    compared="items acted on, items marked, acts per item")


# --- 3. foreign key without an index: a parent delete scans the child table ---------------------------------------------

def fk_without_index(f: dict) -> Scenario:
    """`f`: parent (table, key), child (table, fk column), parents, children, deleters, inserters, delete_sql (:id)."""
    p, pk = f.get("parent") or "codecop_parent", f.get("parent_key") or "id"
    c, fk = f.get("child") or "codecop_child", f.get("fk") or "parent_id"
    parents, children = int(f.get("parents") or 4000), int(f.get("children") or 60000)
    survivors = parents // 2
    on_delete = f.get("on_delete") or "CASCADE"
    setup = f.get("setup") or [
        f"CREATE TABLE {qi(p)} ({qi(pk)} bigint PRIMARY KEY, name text)",
        f"CREATE TABLE {qi(c)} (codecop_id bigserial PRIMARY KEY, {qi(fk)} bigint NOT NULL REFERENCES {qi(p)} ({qi(pk)}) ON DELETE {on_delete}, body text)",
        f"INSERT INTO {qi(p)} SELECT x, 'p' || x FROM generate_series(1, {parents}) AS g(x)",
        f"INSERT INTO {qi(c)} ({qi(fk)}, body) SELECT 1 + (x % {survivors}), md5(x::text) FROM generate_series(1, {children}) AS g(x)",
        f"ANALYZE {qi(p)}", f"ANALYZE {qi(c)}"]
    delete = f.get("delete_sql") or f"DELETE FROM {qi(p)} WHERE {qi(pk)} = :id"
    insert = f.get("insert_sql") or f"INSERT INTO {qi(c)} ({qi(fk)}, body) VALUES (:pid, 'new')"
    sessions = int(f.get("sessions") or 6)
    deleters = max(1, sessions // 3)
    ops = int(f.get("operations") or 30)
    index = f"CREATE INDEX ON {qi(c)} ({qi(fk)})"
    count = (f"SELECT (SELECT count(*) FROM {qi(p)}), (SELECT count(*) FROM {qi(c)}), "
             f"(SELECT md5(coalesce(string_agg({qi(fk)}::text || ':' || n::text, ',' ORDER BY {qi(fk)}), '')) FROM "
             f"(SELECT {qi(fk)}, count(*) n FROM {qi(c)} GROUP BY 1) s)")

    def program(with_index: bool) -> Program:
        def step(s, i, k):
            if i < deleters:
                pid = survivors + 1 + i * ops + k            # childless parents: the delete only scans the children
                if pid > parents:
                    return False
                import time as _t
                a = _t.perf_counter()
                s.q(delete, {"id": pid})
                s.waits_ms.append((_t.perf_counter() - a) * 1000)
            else:
                s.q(insert, {"pid": 1 + (i * 7919 + k * 104729) % survivors})
                s.call(2)
            return True

        def check(cn, sessions):
            r = cn.run(count)[0]
            return {"parents": r[0], "children": r[1]}, (r[0], r[1], r[2]), None

        return Program(setup=setup, step=step, check=check,
                       before_run=(lambda db: _admin_run(db, [index, f"ANALYZE {qi(c)}"])) if with_index else None)

    return Scenario("fk_without_index", "postgres", {"before": program(False), "after": program(True)},
                    invariant="parent and child rows equal to the run without the index", statements="extracted" if f.get("delete_sql") else "modelled",
                    sessions=sessions, operations=ops, think_ms=2,
                    fix={"change": "index_foreign_key", "before": f"-- {c}.{fk} references {p}.{pk}: no index starts with {fk}",
                         "after": index.replace("CREATE INDEX ON", "CREATE INDEX CONCURRENTLY ON")},
                    tradeoff="Every insert and update of the child writes one more index entry; the index takes disk.",
                    compared="parent rows, child rows, children per parent")


def _admin_run(db, statements: list[str]) -> None:
    c = db.connect()
    try:
        for s in statements:
            c.run(s)
    finally:
        c.close()


# --- 4. a transaction held open across an external call -----------------------------------------------------------------

def call_in_transaction(f: dict) -> Scenario:
    """`f`: write_sql (:k the hot row's key) and the table's setup with hot_rows rows; think_ms (the call)."""
    engine = f.get("engine") or "postgres"
    t, key, col = f.get("table") or "codecop_accounts", f.get("key") or "id", f.get("col") or "balance"
    hot = int(f.get("hot_rows") or 2)
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} ({qi(key)} integer PRIMARY KEY, {qi(col)} bigint NOT NULL DEFAULT 0)",
                               f"INSERT INTO {qi(t)} ({qi(key)}) SELECT x FROM {series(engine, hot)}"]
    write = f.get("write_sql") or f"UPDATE {qi(t)} SET {qi(col)} = {qi(col)} + 1 WHERE {qi(key)} = :k"
    keys = f.get("keys") or list(range(1, hot + 1))
    params = dict(f.get("write_params") or {})
    think = float(f.get("think_ms") if f.get("think_ms") is not None else 50)
    begin_mode = f.get("begin_mode") or ""
    final = f.get("final_sql") or f"SELECT * FROM {qi(t)} ORDER BY 1"
    time_cols = f.get("time_columns") or []

    def program(inside: bool) -> Program:
        def step(s, i, k):
            ks = session_keys(s, f, keys)
            row = ks[(i + k) % len(ks)]
            if not inside:
                s.call(think)
            s.begin(begin_mode)
            s.q(write, {**params, "k": row})
            if inside:
                s.call(think)
            s.commit()
            return True

        def check(c, sessions):
            rows = c.run(final)
            keep = _drop_columns(rows, f.get("final_columns") or [], time_cols)
            return {"rows": len(rows)}, digest(keep), None
        return Program(setup=setup, step=step, check=check, on_error=f.get("on_error") or "count")

    return Scenario("call_in_transaction", engine, {"before": program(True), "after": program(False)},
                    invariant="the same final rows as the run with the call inside", statements="extracted" if f.get("write_sql") else "modelled",
                    sessions=int(f.get("sessions") or 8), operations=int(f.get("operations") or 10), think_ms=think, hot_rows=hot,
                    fix={"change": "call_outside_transaction", "before": f.get("fix_before") or f"BEGIN\n{write}\n-- external call\nCOMMIT",
                         "after": f.get("fix_after") or f"-- external call\nBEGIN\n{write}\nCOMMIT"},
                    tradeoff="The call's effect no longer rolls back with the transaction; when both must happen or neither, "
                             "record the call in an outbox row instead.",
                    compared="final rows of the table (time columns left out)")


def _drop_columns(rows: list, names: list[str], drop: list[str]) -> list:
    if not names or not drop:
        return [tuple(r) for r in rows]
    keep = [i for i, n in enumerate(names) if n not in drop]
    return [tuple(r[i] for i in keep) for r in rows]


# --- 5. read, compute, write back -----------------------------------------------------------------------------------------

def read_modify_write(f: dict) -> Scenario:
    """`f`: read_sql (:k) returning the value, write_sql (:k, :v) writing it back, atomic_sql (:k, :delta), table setup
    with hot_rows rows whose value column starts at 0, sum_sql reading the values' sum."""
    engine = f.get("engine") or "postgres"
    t, key, col = f.get("table") or "codecop_wallets", f.get("key") or "id", f.get("col") or "balance"
    hot = int(f.get("hot_rows") or 2)
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} ({qi(key)} integer PRIMARY KEY, {qi(col)} bigint NOT NULL)",
                               f"INSERT INTO {qi(t)} ({qi(key)}, {qi(col)}) SELECT x, 0 FROM {series(engine, hot)}"]
    read = f.get("read_sql") or f"SELECT {qi(col)} FROM {qi(t)} WHERE {qi(key)} = :k"
    write = f.get("write_sql") or f"UPDATE {qi(t)} SET {qi(col)} = :v WHERE {qi(key)} = :k"
    atomic = f.get("atomic_sql") or f"UPDATE {qi(t)} SET {qi(col)} = {qi(col)} + :delta WHERE {qi(key)} = :k"
    total = f.get("sum_sql") or f"SELECT coalesce(sum({qi(col)}), 0) FROM {qi(t)}"
    keys = f.get("keys") or list(range(1, hot + 1))
    params = dict(f.get("params") or {})
    think = float(f.get("think_ms") if f.get("think_ms") is not None else 1)
    sessions, ops = int(f.get("sessions") or 8), int(f.get("operations") or 50)

    as_json = f.get("value") == "json"

    def changed(v):
        """The value computed from the one read: one more (a number), one more element (a JSON array)."""
        if as_json:
            got = json.loads(v) if isinstance(v, str) else v
            return json.dumps((got if isinstance(got, list) else []) + [1])
        return (v or 0) + 1

    def program(mode: str) -> Program:
        def step(s, i, k):
            ks = session_keys(s, f, keys)
            row = ks[(i + k) % len(ks)]
            if mode == "naive":
                v = _first(s.q(read, {**params, "k": row}))
                s.call(think)
                s.q(write, {**params, "k": row, "v": changed(v)})
            elif mode == "atomic":
                s.call(think)
                s.q(atomic, {**params, "k": row, "delta": 1})
            else:       # lock the row first: SELECT ... FOR UPDATE in a transaction
                s.begin()
                v = _first(s.q(read.rstrip().rstrip(";") + " FOR UPDATE", {**params, "k": row}))
                s.call(think)
                s.q(write, {**params, "k": row, "v": changed(v)})
                s.commit()
            return True

        def check(c, sessions_):
            got = int(c.run(total)[0][0] or 0)
            return {"sum": got}, got, None
        return Program(setup=setup, step=step, check=check, on_error="retry" if mode == "for_update" else "count")

    variants = {"before": program("naive"), "after": program("atomic")}
    if engine == "postgres":
        variants["after_lock"] = program("for_update")
    lock_fix = "BEGIN\n-- read with FOR UPDATE, compute, write\nCOMMIT"
    if as_json:         # no SQL form of what the application computes: the fix is the lock
        variants = {"before": program("naive"), "after": program("for_update")}
    return Scenario("read_modify_write", engine, variants,
                    invariant="the sum of the values equals the updates made", statements="extracted" if f.get("read_sql") else "modelled",
                    sessions=sessions, operations=ops, think_ms=think, hot_rows=hot, of=sessions * ops,
                    fix={"change": "select_for_update" if as_json else "atomic_update", "before": f"{read}\n-- compute in the application\n{write}",
                         "after": lock_fix if as_json else atomic},
                    tradeoff="The new value must be expressible in SQL (an increment, a capped sum); otherwise lock the row "
                             "(SELECT ... FOR UPDATE) or check a version column.",
                    compared="sum of the values against the number of updates")


# --- 6. two transactions lock the same rows in opposite orders -----------------------------------------------------------

def lock_order(f: dict) -> Scenario:
    """`f`: steps_a and steps_b: lists of (sql with :k, which key: 'first' | 'second'), the table setup with `rows` rows."""
    t, key, col = f.get("table") or "codecop_inventory", f.get("key") or "id", f.get("col") or "qty"
    rows = int(f.get("rows") or 6)
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} ({qi(key)} integer PRIMARY KEY, {qi(col)} bigint NOT NULL DEFAULT 0)",
                               f"INSERT INTO {qi(t)} ({qi(key)}) SELECT x FROM generate_series(1, {rows}) AS g(x)"]
    upd = f.get("update_sql") or f"UPDATE {qi(t)} SET {qi(col)} = {qi(col)} + 1 WHERE {qi(key)} = :k"
    total = f.get("sum_sql") or f"SELECT coalesce(sum({qi(col)}), 0) FROM {qi(t)}"
    gap = float(f.get("think_ms") if f.get("think_ms") is not None else 2)
    sessions, ops = int(f.get("sessions") or 8), int(f.get("operations") or 40)
    keys = f.get("keys") or list(range(1, rows + 1))
    params = dict(f.get("params") or {})

    def program(ordered: bool) -> Program:
        def step(s, i, k):
            a, b = s.rng.sample(session_keys(s, f, keys), 2)
            if ordered:
                a, b = sorted((a, b))
            s.begin()
            s.q(upd, {**params, "k": a})
            s.call(gap)
            s.q(upd, {**params, "k": b})
            s.commit()
            return True

        def check(c, sessions_):
            got = int(c.run(total)[0][0] or 0)
            return {"sum": got}, got, (got == 2 * sessions * ops) if not f.get("update_sql") else None
        return Program(setup=setup, step=step, check=check, on_error="retry", max_retries=50)

    return Scenario("lock_order", "postgres", {"before": program(False), "after": program(True)},
                    invariant="every transfer applied once (after retries)", statements="extracted" if f.get("update_sql") else "modelled",
                    sessions=sessions, operations=ops, think_ms=gap, hot_rows=rows, of=sessions * ops,
                    fix={"change": "consistent_lock_order", "before": f.get("fix_before") or "-- rows locked in the order the request names them\n"
                         f"{upd}  -- k = a\n{upd}  -- k = b",
                         "after": f.get("fix_after") or f"-- lock in key order: (a, b) = sorted((a, b))\n{upd}  -- k = a\n{upd}  -- k = b"},
                    tradeoff="None in the result; the code must sort the keys (or the tables) before the first write.",
                    compared="sum of the rows against the transfers made")


# --- 7. SQLite: a deferred BEGIN that reads, then writes ------------------------------------------------------------------

def sqlite_deferred_begin(f: dict) -> Scenario:
    """`f`: read_sql, write_sql (:v, :k) on a counter-like table (sqlite), journal_mode and busy_timeout_ms as the
    repository opens the database (WAL and 5 s when it sets them)."""
    t, key, col = f.get("table") or "codecop_counter", f.get("key") or "id", f.get("col") or "v"
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} ({qi(key)} integer PRIMARY KEY, {qi(col)} integer NOT NULL)",
                               f"INSERT INTO {qi(t)} VALUES (1, 0)"]
    read = f.get("read_sql") or f"SELECT {qi(col)} FROM {qi(t)} WHERE {qi(key)} = :k"
    write = f.get("write_sql") or f"UPDATE {qi(t)} SET {qi(col)} = :v WHERE {qi(key)} = :k"
    total = f.get("sum_sql") or f"SELECT coalesce(sum({qi(col)}), 0) FROM {qi(t)}"
    sessions, ops = int(f.get("sessions") or 4), int(f.get("operations") or 100)
    think = float(f.get("think_ms") if f.get("think_ms") is not None else 0.5)
    settings = {"journal_mode": f.get("journal_mode") or "wal", "busy_timeout_ms": int(f.get("busy_timeout_ms") if f.get("busy_timeout_ms") is not None else 5000)}

    def program(mode: str) -> Program:
        def step(s, i, k):
            s.begin(mode)
            try:
                v = s.q(read, {"k": 1})[0][0]
                s.call(think)
                s.q(write, {"k": 1, "v": (v or 0) + 1})
                s.commit()
            except DbError:
                s.rollback()
                raise
            return True

        def check(c, sessions_):
            got = int(c.run(total)[0][0] or 0)
            return {"sum": got}, got, got == sessions * ops
        return Program(setup=setup, step=step, check=check)

    return Scenario("sqlite_deferred_begin", "sqlite", {"before": program("DEFERRED"), "after": program("IMMEDIATE")},
                    invariant="every write landed (the counter equals the writes)", statements="extracted" if f.get("read_sql") else "modelled",
                    sessions=sessions, operations=ops, think_ms=think, of=sessions * ops,
                    db_settings={"before": settings, "after": settings},
                    fix={"change": "begin_immediate", "before": f"BEGIN\n{read}\n{write}\nCOMMIT", "after": f"BEGIN IMMEDIATE\n{read}\n{write}\nCOMMIT"},
                    tradeoff="The write lock is taken at BEGIN: writers queue for the busy timeout instead of failing; readers in WAL are not affected.",
                    compared="counter against the writes made")


# --- 8. SQLite opened without WAL or a busy timeout: writers fail while readers read --------------------------------------

def sqlite_no_wal_timeout(f: dict) -> Scenario:
    """`f`: write statements (insert_sql, :k), a read (read_sql), the repository's journal_mode and busy_timeout_ms."""
    t = f.get("table") or "codecop_events"
    setup = f.get("setup") or [f"CREATE TABLE {qi(t)} (id integer PRIMARY KEY, k integer, body text)",
                               f"INSERT INTO {qi(t)} (k, body) SELECT x % 100, 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx' FROM {series('sqlite', 30000)}"]
    insert = f.get("insert_sql") or f"INSERT INTO {qi(t)} (k, body) VALUES (:k, 'w')"
    read = f.get("read_sql") or f"SELECT k, count(*), sum(length(body)) FROM {qi(t)} GROUP BY k"
    writers, readers = int(f.get("writers") or 4), int(f.get("readers") or 4)
    ops = int(f.get("operations") or 60)
    count = f.get("count_sql") or f"SELECT count(*) FROM {qi(t)} WHERE body = 'w'"
    before = {"journal_mode": f.get("journal_mode") or "delete", "busy_timeout_ms": int(f.get("busy_timeout_ms") or 0)}
    after = {"journal_mode": "wal", "busy_timeout_ms": int(f.get("fix_busy_timeout_ms") or 5000)}

    def program() -> Program:
        def step(s, i, k):
            if i < writers:
                s.q(insert, {"k": 1000 + i})
                s.call(1)
            else:
                s.q(read)
            return True

        def check(c, sessions_):
            got = int(c.run(count)[0][0] or 0)
            expected = sum(1 for s in sessions_ if s.idx < writers) * ops
            return {"landed": got, "expected": expected}, got, got == expected
        return Program(setup=setup, step=step, check=check)

    return Scenario("sqlite_no_wal_timeout", "sqlite", {"before": program(), "after": program()},
                    invariant="every write landed", statements="extracted" if f.get("insert_sql") else "modelled",
                    sessions=writers + readers, operations=ops, think_ms=1, of=writers * ops,
                    db_settings={"before": before, "after": after},
                    fix={"change": "wal_and_busy_timeout", "before": f"PRAGMA journal_mode={before['journal_mode']}; PRAGMA busy_timeout={before['busy_timeout_ms']}",
                         "after": f"PRAGMA journal_mode=WAL; PRAGMA busy_timeout={after['busy_timeout_ms']}"},
                    tradeoff="WAL keeps a -wal file beside the database and needs shared memory (not on a network file system).",
                    compared="rows written against the writes made")


BUILDERS = {"queue_claim": queue_claim, "poll_then_mark": poll_then_mark, "fk_without_index": fk_without_index,
            "call_in_transaction": call_in_transaction, "read_modify_write": read_modify_write, "lock_order": lock_order,
            "sqlite_deferred_begin": sqlite_deferred_begin, "sqlite_no_wal_timeout": sqlite_no_wal_timeout}


def _row_lock_order(facts: dict) -> Scenario:
    from .rows_order import build_scenario
    return build_scenario(facts)


BUILDERS["row_lock_order"] = _row_lock_order       # rows_order.py: many rows of one table locked in list order


def _check_then_insert(facts: dict) -> Scenario:
    from .check_insert import build_scenario
    return build_scenario(facts)


BUILDERS["check_then_insert"] = _check_then_insert  # check_insert.py: a keyed read, then an insert of the key, nothing unique


def _next_number(facts: dict) -> Scenario:
    from .next_number import build_scenario
    return build_scenario(facts)


def _next_number_cliff(facts: dict) -> Scenario:
    from .next_number import build_scenario
    return build_scenario(facts, cliff=True)


BUILDERS["next_number"] = _next_number              # next_number.py: last number + 1, two creates at once
BUILDERS["next_number_cliff"] = _next_number_cliff  # next_number.py: last number + 1 past the size where it breaks


def _act_without_claim(facts: dict) -> Scenario:
    from .claim import build_scenario
    return build_scenario(facts)


# claim.py: one row read by key, its status tested, acted on, the status set after (the one-row form of poll_then_mark)
CODES = CODES + ("act_without_claim",)
BUILDERS["act_without_claim"] = _act_without_claim
VERDICT["act_without_claim"] = "duplicates"
HARM["act_without_claim"] = "correctness"
WORKER_SENSITIVE.add("act_without_claim")


def _check_then_debit(facts: dict) -> Scenario:
    from .checked_debit import build_scenario
    return build_scenario(facts)


# checked_debit.py: a value read, checked in the application, then debited by a write that does not check it again
CODES = CODES + ("check_then_debit",)
BUILDERS["check_then_debit"] = _check_then_debit
VERDICT["check_then_debit"] = "over_limit"
HARM["check_then_debit"] = "correctness"
WORKER_SENSITIVE.add("check_then_debit")


def build(code: str, facts: dict) -> Scenario:
    scn = BUILDERS[code](facts)
    if facts.get("statements") in ("extracted", "schema", "modelled"):
        scn.statements = facts["statements"]       # what the planner bound: the repository's text, its schema, or a model
    return scn
