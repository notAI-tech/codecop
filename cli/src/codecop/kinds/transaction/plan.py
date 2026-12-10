"""From a candidate (the rule's scenario and the statements linked to it) to the facts a scenario builder takes: the
repository's statements bound to generated rows when they bind (`statements: extracted`), else modelled statements
on the same table names (`statements: modelled`), with the reason it fell back."""

from __future__ import annotations

import re

from . import bind
from .bind import Unbound, analyze, named, quote

MARKER = re.compile(r"(?:_at|_on|ed|processed|delivered|sent|done|claimed|locked|handled|notified|published)$", re.I)


def facts_for(cand: dict, inventory: dict, catalog: dict | None, settings: dict) -> dict:
    """The builder's facts for one candidate; `statements` says extracted or modelled, `fallback` why."""
    code = cand["scenario"]
    engine = cand.get("engine") or "postgres"
    base = {"engine": engine, "sessions": settings.get("sessions"), "think_ms": settings.get("think_ms"),
            "operations": settings.get("operations"), "hot_rows": settings.get("hot_rows")}
    base = {k: v for k, v in base.items() if v is not None}
    if code == "poll_then_mark":
        base["sessions"] = int(settings.get("poll_sessions") or 2)
        base.pop("operations", None)
        for key in ("items", "batch"):
            if settings.get(key):
                base[key] = settings[key]
    if code == "act_without_claim":
        base = {"engine": engine}
    fn = {"poll_then_mark": _poll, "queue_claim": _queue, "read_modify_write": _rmw, "call_in_transaction": _call,
          "fk_without_index": _fk, "lock_order": _order, "sqlite_deferred_begin": _sqlite_begin,
          "sqlite_no_wal_timeout": _sqlite_open, "row_lock_order": _rows_order, "check_then_insert": _check_insert,
          "next_number": _next_number, "next_number_cliff": _next_number,
          "act_without_claim": _claim, "check_then_debit": _debit}[code]
    try:
        got = fn(cand, inventory, catalog, engine, settings)
        kind = "extracted" if got.get("_extracted") else "schema" if got.get("_schema") else "modelled"
        return {**base, **got, "statements": kind}
    except Unbound as e:
        modelled = _modelled(cand, engine)
        return {**base, **modelled, "statements": "modelled", "fallback": str(e)[:160]}


def _modelled(cand: dict, engine: str) -> dict:
    """Modelled statements on the shape's table names (the builder's defaults with the real names)."""
    t = (cand.get("tables") or [None])[0]
    out: dict = {}
    if t and re.fullmatch(r"[\w.]+", t):
        out["table"] = "codecop_" + t.split(".")[-1]
    if cand["scenario"] == "fk_without_index":
        fk = cand.get("fk") or {}
        for k_from, k_to in (("parent", "parent"), ("parent_key", "parent_key"), ("child", "child"), ("column", "fk")):
            if fk.get(k_from):
                out[k_to] = fk[k_from] if k_from in ("parent_key", "column") else fk[k_from].split(".")[-1]
        out.pop("table", None)
    return out


# --- shared seeding ---------------------------------------------------------------------------------------------------------

class Seeder:
    """Table definitions and one consistent set of constants across the statements of a scenario."""

    def __init__(self, inventory: dict, catalog: dict | None, engine: str):
        self.inventory, self.catalog, self.engine = inventory, catalog, engine
        self.defs: dict[str, dict] = {}
        self.consts: dict[tuple[str, str], object] = {}
        self.n = 0

    def d(self, table: str) -> dict:
        key = table.lower()
        if key not in self.defs:
            got = bind.definition(table, self.inventory, self.catalog, self.engine)
            if not got:
                raise Unbound(f"no definition of {table} in the repository or the catalog")
            self.defs[key] = got
        return self.defs[key]

    def col(self, table: str, column: str) -> dict:
        for c in self.d(table)["columns"]:
            if c["name"].lower() == column.lower():
                return c
        raise Unbound(f"{table}.{column} is not in its definition")

    def const(self, table: str, column: str):
        key = (table.lower(), column.lower())
        if key not in self.consts:
            self.n += 1
            self.consts[key] = bind.const_for(self.col(table, column)["family"], self.n)
        return self.consts[key]

    def setup(self, tables: list[str]) -> list[str]:
        out = []
        for t in tables:
            out += bind.create_statements(self.d(t), self.engine)
        return out


def _param_values(a: dict, seeder: Seeder, skip: set[str], batch: int) -> dict:
    out = {}
    for name, p in a["params"].items():
        if name in skip:
            continue
        if p.get("limit"):
            out[name] = batch
        elif p.get("table") and p.get("column"):
            out[name] = seeder.const(p["table"], p["column"])
            if p.get("op") in ("gt", "gte", "lt", "lte"):
                out[name] = _beyond(seeder.col(p["table"], p["column"])["family"], out[name], p["op"])
        else:
            got = _by_context(a.get("sql") or "", name)
            if got is _NONE:
                raise Unbound(f"placeholder :{name} is not compared with a column")
            out[name] = got
    return out


_NONE = object()


def _beyond(fam: str, v, op: str):
    """A bound for `column < :p` (or >, >=, <=) that the generated rows (the column's constant, a recent time) pass."""
    low = op in ("gt", "gte")
    if fam == "int" and isinstance(v, int):
        return v - 1_000_000 if low else v + 1_000_000
    if fam == "time":
        return "2000-01-01T00:00:00Z" if low else "2100-01-01T00:00:00Z"
    return v


def _by_context(sql: str, name: str):
    """A value for a placeholder no column decides, from where it stands: `CASE WHEN :p` (true), `make_interval(hours =>
    :p)` or `:p * interval` (a number of units that keeps generated recent rows inside the window), `:p IS NULL OR`
    (null: the optional filter off)."""
    ph = re.escape(f":{name}")
    if re.search(rf"\bWHEN\s+{ph}\b", sql, re.I):
        return True
    if re.search(rf"=>\s*{ph}\b|{ph}\s*\*\s*interval|interval\s*'[^']*'\s*\*\s*{ph}", sql, re.I):
        return 48
    if re.search(rf"{ph}(?:::\w+)?\s+IS\s+NULL\b", sql, re.I):
        return None
    return _NONE


def _seed_table(seeder: Seeder, table: str, rows: int, analyses: list[dict], *, unique: set[str], extra_consts: dict | None = None,
                nulls: set[str] | None = None) -> str:
    consts, nul, recent = {}, set(nulls or ()), set()
    for a in analyses:
        for f in a["filters"]:
            if f["table"].lower() != table.lower():
                continue
            c = f["column"].lower()
            if f["op"] in ("eq", "in"):
                consts[c] = f["value"]
            elif f["op"] == "neq":
                # "qopt_not_": kept from before the rename (formerly qopt) so the generated values stay the same
                consts.setdefault(c, f"qopt_not_{f['value']}" if f.get("string") else 0)
            elif f["op"] == "is_null":
                nul.add(c)
            elif f["op"] == "is_not_null":
                consts.setdefault(c, bind.const_for(seeder.col(table, f["column"])["family"], 99) or "x")
            elif f["op"] == "recent":
                recent.add(c)
    for (t, c), v in seeder.consts.items():
        if t == table.lower() and c not in unique:
            consts[c] = v
    consts.update(extra_consts or {})
    for c in list(consts):
        if c in unique:
            consts.pop(c)
    return bind.seed_rows(seeder.d(table), seeder.engine, rows, consts, unique=unique, nulls=nul - set(consts), recent=recent)


def _join_consts(seeder: Seeder, analyses: list[dict], skip_tables: set[str]) -> None:
    """Make both sides of every inner join equal (one shared constant per joined key)."""
    for a in analyses:
        for t1, c1, t2, c2, side in a["joins"]:
            if side == "left" or t1.lower() in skip_tables or t2.lower() in skip_tables:
                continue
            v = seeder.const(t2, c2) if (t2.lower(), c2.lower()) in seeder.consts or (t1.lower(), c1.lower()) not in seeder.consts else seeder.const(t1, c1)
            seeder.consts[(t1.lower(), c1.lower())] = v
            seeder.consts[(t2.lower(), c2.lower())] = v


# --- poll, act, mark -------------------------------------------------------------------------------------------------------

def _poll(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .check_insert import values_named
    names: dict[str, str] = {}          # an ORM's «value» parts: one name per text across the poll and the mark
    sel_sql, sel_names = named(values_named(cand["select_sql"], names))
    mark_sql, mark_names = named(values_named(cand["mark_sql"], names))
    sel, mark = analyze(sel_sql, engine), analyze(mark_sql, engine)
    T = sel["main"]
    if not T:
        raise Unbound("the poll's main table is not known")
    seeder = Seeder(inventory, catalog, engine)
    keycols = [c["name"] for c in seeder.d(T)["columns"] if c["pk"]]
    marker = (sel["anti"][0]["table"] if sel["anti"] else T)
    # the item: the mark's placeholder compared with a key of the polled table that the poll returns
    item_param, item_col = None, None
    assigned = {s["param"] for s in mark["set"] if s.get("param")}
    for name, p in mark["params"].items():
        if name not in assigned and p.get("table", "").lower() == T.lower() and p.get("column") and p["column"] in keycols:
            item_param, item_col = name, p["column"]
            break
    if item_param is None:
        for name, p in mark["params"].items():
            if name not in assigned and p.get("column") and \
                    p["column"].lower() in {k.lower() for k in keycols} | {"id", f"{T.split('.')[-1].rstrip('s')}_id"}:
                item_param, item_col = name, p["column"]
                break
    if item_param is None:
        returned = {c["column"].lower() for c in sel["select_columns"] if c["column"]}
        for name, p in mark["params"].items():         # a key the definition does not mark, which the poll returns
            if name not in assigned and p.get("column") and p["column"].lower() in returned and p.get("table", "").lower() == T.lower():
                item_param, item_col = name, p["column"]
                break
    if item_param is None:
        for name, p in mark["params"].items():         # INSERT .. VALUES ($1, ..): the first value is the item
            if p.get("values"):
                item_param, item_col = name, keycols[0] if keycols else "id"
                break
    if item_param is None or not item_col:
        raise Unbound("the mark's item placeholder could not be found")
    idx = next((i for i, c in enumerate(sel["select_columns"]) if c["column"].lower() == item_col.lower()
                and (not c["table"] or c["table"].lower() == T.lower())), None)
    if idx is None:
        idx = next((i for i, c in enumerate(sel["select_columns"]) if c["column"].lower() == item_col.lower()), None)
    if idx is None:
        raise Unbound(f"the poll does not return {item_col}")
    items = int(settings.get("items") or 100)
    batch = int(settings.get("batch") or 20)
    _join_consts(seeder, [sel, mark], {marker.lower()} if marker != T else set())
    sel_params = _param_values(sel, seeder, set(), batch)
    # what the mark writes from a value (`SET processed_at = «now»`): one after which the poll's condition no longer holds
    set_params = {s["param"]: s["column"] for s in mark["set"] if s.get("param") and s["param"] != item_param}
    mark_params = _param_values(mark, seeder, {item_param} | set(set_params), batch)
    for p, col in set_params.items():
        mark_params[p] = _marked_value(seeder, mark["main"] or T, col, sel)
    tables = [t for t in dict.fromkeys(sel["tables"] + mark["tables"])]
    setup = seeder.setup(tables)
    unique = {item_col.lower()} | {k.lower() for k in keycols}
    setup.append(_seed_table(seeder, T, items, [sel], unique=unique))
    for t in tables:
        if t.lower() in (T.lower(), marker.lower()):
            continue
        pk = {c["name"].lower() for c in seeder.d(t)["columns"] if c["pk"]}
        pinned = {c for (tt, c) in seeder.consts if tt == t.lower()}
        setup.append(_seed_table(seeder, t, 1, [sel, mark], unique=pk - pinned))
    if marker.lower() != T.lower():
        count = f"SELECT count(*) FROM {quote(marker)}"
    else:
        col = next((f["column"] for f in sel["filters"] if f["table"].lower() == T.lower() and f["op"] in ("is_null", "eq", "in")), None)
        if not col:
            raise Unbound("the poll's unmarked condition is not a simple filter")
        flt = next(f for f in sel["filters"] if f["column"] == col and f["table"].lower() == T.lower())
        count = (f"SELECT count(*) FROM {quote(T)} WHERE \"{col}\" IS NOT NULL" if flt["op"] == "is_null"
                 else f"SELECT count(*) FROM {quote(T)} WHERE \"{col}\" IS DISTINCT FROM {bind.literal(flt['value'], 'text', engine)}")
    claim = _claim_of(mark_sql, mark, sel, T, engine)
    return {"_extracted": True, "select_sql": sel_sql, "select_params": sel_params, "item_index": idx, "mark_sql": mark_sql.replace(f":{item_param}", ":item"),
            "claim_sql": claim.replace(f":{item_param}", ":item"), "mark_params": mark_params, "count_marked_sql": count, "setup": setup,
            "items": items, "batch": batch, "table": T, "sessions": int(settings.get("poll_sessions") or 2),
            "value_texts": {n: t for t, n in names.items()}}


def _marked_value(seeder: Seeder, table: str, column: str, sel: dict):
    """A value for a column the mark sets: not NULL where the poll asks for NULL, another value where it asks for one."""
    fam = seeder.col(table, column)["family"]
    flt = next((f for f in sel["filters"] if f["table"].lower() == table.lower() and f["column"].lower() == column.lower()), None)
    if flt and flt["op"] in ("eq", "in"):
        if fam == "bool":
            return str(flt["value"]).lower() not in ("true", "t", "1")
        if fam == "int":
            return int(flt["value"]) + 1 if str(flt["value"]).lstrip("-").isdigit() else 1
    return {"time": "2026-01-01T00:00:00Z", "int": 1, "bool": True, "uuid": bind.CONST_UUID.format(88), "json": "{}"}.get(fam, "codecop_done")


def _claim_of(mark_sql: str, mark: dict, sel: dict, T: str, engine: str) -> str:
    """The mark as a claim: it changes a row only when the item was not marked yet."""
    if mark["kind"] == "insert":
        if mark["on_conflict"]:
            return mark_sql
        return mark_sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    if mark["kind"] == "update":
        cond = []
        for f in sel["filters"]:
            if f["table"].lower() != T.lower():
                continue
            if f["op"] == "is_null":
                cond.append(f'"{f["column"]}" IS NULL')
            elif f["op"] in ("eq", "in"):
                cond.append(f'"{f["column"]}" = {bind.literal(f["value"], "text" if f.get("string") else "int", engine)}')
        if not cond:
            raise Unbound("no unmarked condition to guard the mark with")
        where = re.split(r"\bWHERE\b", mark_sql, flags=re.I)[-1]
        cols = [re.match(r'"(\w+)"', c).group(1) for c in cond]
        if all(re.search(rf"\b{re.escape(c)}\b", where) for c in cols):
            return mark_sql                       # already guarded: it changes a row only once
        body = re.sub(r"\s*;?\s*$", "", mark_sql)
        ret = re.search(r"\s+RETURNING\b.*$", body, re.I | re.S)
        head, tail = (body[:ret.start()], body[ret.start():]) if ret else (body, "")
        return head + " AND " + " AND ".join(cond) + tail
    raise Unbound("the mark is neither an INSERT nor an UPDATE")


# --- a queue claimed with FOR UPDATE ------------------------------------------------------------------------------------------

def _queue(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    sql, _ = named(cand["select_sql"])
    a = analyze(sql, engine)
    T = a["main"]
    seeder = Seeder(inventory, catalog, engine)
    keycols = [c["name"] for c in seeder.d(T)["columns"] if c["pk"]]
    if len(keycols) != 1:
        raise Unbound("the queue table has no single-column key")
    key = keycols[0]
    if not any(c["column"].lower() == key.lower() for c in a["select_columns"]) and not any(c["column"] == "*" or c["column"] == "" for c in a["select_columns"]):
        raise Unbound(f"the claim does not return the key {key}")
    idx = next((i for i, c in enumerate(a["select_columns"]) if c["column"].lower() == key.lower()), 0)
    items = int(settings.get("items") or 200)
    params = _param_values(a, seeder, set(), 1)
    done_sql = None
    if cand.get("done_sql"):
        dsql, _ = named(cand["done_sql"])
        d = analyze(dsql, engine)
        kp = next((n for n, p in d["params"].items() if p.get("column", "").lower() == key.lower()), None)
        if kp and d["kind"] == "update" and d["main"].lower() == T.lower():
            dparams = _param_values(d, seeder, {kp}, 1)
            done_sql = (dsql.replace(f":{kp}", ":id"), dparams)
    # without the repository's own "done" statement: mark the claimed row out of the queue on its pending filter
    flt = next((f for f in a["filters"] if f["table"].lower() == T.lower() and f["op"] in ("eq", "in", "is_null")), None)
    if done_sql is None:
        if flt is None:
            raise Unbound("the claim has no filter that takes a row out of the queue")
        c = seeder.col(T, flt["column"])
        newval = "'codecop_done'" if c["family"] == "text" else bind.default_value(c["family"], engine) if flt["op"] == "is_null" else "NULL"
        if flt["op"] == "is_null":
            newval = bind.unique_expr(c["family"], engine).replace("x", "1") if c["family"] in ("time",) else bind.default_value(c["family"], engine)
        done_sql = (f'UPDATE {quote(T)} SET "{flt["column"]}" = {newval} WHERE "{key}" = :id', {})
    setup = seeder.setup([t for t in a["tables"]])
    setup.append(_seed_table(seeder, T, items, [a], unique={key.lower()}))
    for t in a["tables"]:
        if t.lower() != T.lower():
            pk = {c["name"].lower() for c in seeder.d(t)["columns"] if c["pk"]}
            setup.append(_seed_table(seeder, t, 1, [a], unique=pk - {c for (tt, c) in seeder.consts if tt == t.lower()}))
    out_sql = sql
    if idx:
        out_sql = sql      # the key is read from column idx in the program
    claim = out_sql
    count_done = f'SELECT count(*) FROM {quote(T)} WHERE NOT ({_pending_sql(a, T, engine)})'
    return {"_extracted": True, "table": T, "key": key, "claim_sql": claim, "claim_params": params, "done_sql": done_sql[0],
            "done_params": done_sql[1], "count_done_sql": count_done, "setup": setup, "items": items, "key_index": idx,
            "think_ms": settings.get("work_ms", 5)}


def _pending_sql(a: dict, T: str, engine: str) -> str:
    conds = []
    for f in a["filters"]:
        if f["table"].lower() != T.lower():
            continue
        if f["op"] == "is_null":
            conds.append(f'"{f["column"]}" IS NULL')
        elif f["op"] in ("eq", "in"):
            conds.append(f'"{f["column"]}" IS NOT DISTINCT FROM {bind.literal(f["value"], "text" if f.get("string") else "int", engine)}')
    return " AND ".join(conds) or "false"


# --- read, compute, write back ------------------------------------------------------------------------------------------------

def _rmw(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    if not cand.get("read_sql") or not cand.get("write_sql"):
        raise Unbound("the read and the write are not both SQL the repository wrote")
    from .check_insert import values_named
    names: dict[str, str] = {}          # an ORM's «value» parts: one name per text across the read and the write
    rsql, _ = named(values_named(cand["read_sql"], names))
    wsql, _ = named(values_named(cand["write_sql"], names))
    r, w = analyze(rsql, engine), analyze(wsql, engine)
    T = w["main"]
    seeder = Seeder(inventory, catalog, engine)
    col = cand.get("column") or next((s["column"] for s in w["set"] if s["param"]), None)
    if not col:
        raise Unbound("the write does not set a column from a value")
    c = seeder.col(T, col)
    # a number counts updates by its sum; a JSON array (PostgreSQL) by its length, each update appending one element
    value = "int" if c["family"] == "int" else "json" if c["family"] == "json" and engine == "postgres" else ""
    if not value:
        raise Unbound(f"{T}.{col} is not a number or a JSON value: lost updates cannot be counted on it")
    setp = next(s["param"] for s in w["set"] if s["column"] == col)
    # the row's key: a placeholder of the WHERE, not one of the other columns the write sets (`updated_at = :p`)
    set_cols = {s["column"].lower() for s in w["set"]}
    kp = next((n for n, p in w["params"].items() if p.get("column") and n != setp and p["column"].lower() not in set_cols), None) \
        or next((n for n, p in w["params"].items() if p.get("column") and n != setp), None)
    rk = next((n for n, p in r["params"].items() if p.get("column")), None)
    if not kp or not rk:
        raise Unbound("the row's key placeholder was not found")
    key = w["params"][kp]["column"]
    if any(n != rk and n not in w["params"] for n in r["params"]):
        raise Unbound("the read finds the row by other columns than the write's key")
    idx = next((i for i, x in enumerate(r["select_columns"]) if x["column"].lower() == col.lower()), None)
    if idx is None:
        raise Unbound(f"the read does not return {col}")
    hot = int(settings.get("hot_rows") or 2)
    if value == "int":
        seeder.consts[(T.lower(), col.lower())] = 0
    others = {n: seeder.const(p["table"], p["column"]) for n, p in w["params"].items() if n not in (kp, setp) and p.get("column")}
    setup = seeder.setup([T]) + [_seed_table(seeder, T, hot, [], unique={key.lower()})]
    if value == "json":
        setup.append(f"UPDATE {quote(T)} SET \"{col}\" = '[]'")
    keys_sql = f'SELECT "{key}" FROM {quote(T)} ORDER BY 1'
    read = rsql.replace(f":{rk}", ":k")
    if idx:
        read = f'SELECT "{col}" FROM ({rsql.replace(f":{rk}", ":k")}) q'
    out = {"_extracted": True, "table": T, "key": key, "col": col, "value": value, "read_sql": read,
           "write_sql": wsql.replace(f":{kp}", ":k").replace(f":{setp}", ":v"), "setup": setup, "keys_sql": keys_sql, "params": others,
           "hot_rows": hot, "value_texts": {n: t for t, n in names.items()}}
    if value == "json":
        return {**out, "sum_sql": f'SELECT coalesce(sum(jsonb_array_length("{col}"::jsonb)), 0) FROM {quote(T)}'}
    return {**out, "sum_sql": f'SELECT coalesce(sum("{col}"), 0) FROM {quote(T)}',
            "atomic_sql": re.sub(rf'(\bSET\b.*?"?{re.escape(col)}"?\s*=\s*):{setp}\b', rf'\1"{col}" + :delta', wsql, flags=re.I | re.S).replace(f":{kp}", ":k")}


# --- a transaction held open across a call ----------------------------------------------------------------------------------

def _call(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    if not cand.get("write_sql"):
        raise Unbound("no write before the call")
    wsql, _ = named(cand["write_sql"])
    w = analyze(wsql, engine)
    T = w["main"]
    seeder = Seeder(inventory, catalog, engine)
    keycols = [c["name"] for c in seeder.d(T)["columns"] if c["pk"]]
    kp = next((n for n, p in w["params"].items() if p.get("column") and p["column"] in keycols), None)
    if not kp:
        raise Unbound("the write is not keyed by the table's key")
    hot = int(settings.get("hot_rows") or 2)
    params = {}
    for n, p in w["params"].items():
        if n == kp:
            continue
        if p.get("column"):
            params[n] = seeder.const(p["table"], p["column"])
        elif p.get("unknown") or True:
            col = next((s["column"] for s in w["set"] if s["param"] == n), None)
            if not col:
                raise Unbound(f"placeholder :{n} of the write is not bound")
            fam = seeder.col(T, col)["family"]
            params[n] = {"int": 1, "bool": True, "uuid": bind.CONST_UUID.format(77)}.get(fam, "v")
    key = w["params"][kp]["column"]
    setup = seeder.setup([T]) + [_seed_table(seeder, T, hot, [w], unique={key.lower()})]
    cols = [c["name"] for c in seeder.d(T)["columns"]]
    time_cols = [c["name"] for c in seeder.d(T)["columns"] if c["family"] == "time"]
    return {"_extracted": True, "table": T, "key": key, "write_sql": wsql.replace(f":{kp}", ":k"), "write_params": params, "setup": setup,
            "keys": None, "keys_sql": f'SELECT "{key}" FROM {quote(T)} ORDER BY 1', "final_sql": f"SELECT * FROM {quote(T)} ORDER BY 1",
            "final_columns": cols, "time_columns": time_cols, "hot_rows": hot,
            "think_ms": settings.get("call_ms", settings.get("think_ms", 50)), "begin_mode": cand.get("begin_mode") or ""}


def _fk(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    fk = cand.get("fk") or {}
    out = {"parent": fk.get("parent"), "parent_key": fk.get("parent_key") or "id", "child": fk.get("child"), "fk": fk.get("column"),
           "on_delete": fk.get("on_delete") or "NO ACTION", "parents": settings.get("parents"), "children": settings.get("children")}
    if isinstance(fk.get("child_rows"), int) and fk["child_rows"] > 0 and out.get("children"):
        out["children"] = max(1000, min(int(out["children"]), fk["child_rows"]))     # the catalog's size, capped by the setting
    out = {k: v for k, v in out.items() if v}
    if out.get("parent") and out.get("child") and out.get("fk"):
        out["_schema"] = True           # the repository's (or the catalog's) tables and key, with modelled columns
    if cand.get("delete_sql"):
        dsql, _ = named(cand["delete_sql"])
        d = analyze(dsql, engine)
        kp = next((n for n, p in d["params"].items() if p.get("column", "").lower() == out.get("parent_key", "id").lower()), None)
        if kp and len(d["params"]) == 1 and d["kind"] == "delete":
            out["delete_sql"] = re.sub(r'(?i)\bFROM\s+[\w."]+', f"FROM {quote(out['parent'])}", dsql, count=1).replace(f":{kp}", ":id")
            out["_extracted"] = True
    return out


def _order(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    if not cand.get("update_sql"):
        raise Unbound("no keyed update to replay")
    usql, _ = named(cand["update_sql"])
    u = analyze(usql, engine)
    T = u["main"]
    seeder = Seeder(inventory, catalog, engine)
    keycols = [c["name"] for c in seeder.d(T)["columns"] if c["pk"]]
    kp = next((n for n, p in u["params"].items() if p.get("column") in keycols), None)
    if not kp:
        raise Unbound("the update is not keyed by the table's key")
    key = u["params"][kp]["column"]
    params = {}
    for n, p in u["params"].items():
        if n == kp:
            continue
        col = p.get("column") or next((s["column"] for s in u["set"] if s["param"] == n), None)
        if not col:
            raise Unbound(f"placeholder :{n} is not bound")
        fam = seeder.col(T, col)["family"]
        params[n] = seeder.const(T, col) if p.get("column") else {"int": 1, "bool": True}.get(fam, "v")
    rows = int(settings.get("lock_rows") or 6)
    setup = seeder.setup([T]) + [_seed_table(seeder, T, rows, [u], unique={key.lower()})]
    return {"_extracted": True, "table": T, "key": key, "update_sql": usql.replace(f":{kp}", ":k"), "params": params, "setup": setup,
            "keys_sql": f'SELECT "{key}" FROM {quote(T)} ORDER BY 1', "rows": rows,
            "sum_sql": f"SELECT count(*) FROM {quote(T)}"}


def _rows_order(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .rows_order import facts
    return facts(cand, inventory, catalog, engine, settings)


def _check_insert(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .check_insert import facts
    return facts(cand, inventory, catalog, engine, settings)


def _debit(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .checked_debit import facts
    return facts(cand, inventory, catalog, engine, settings)


def _next_number(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .next_number import facts
    return facts(cand, inventory, catalog, engine, settings)


def _claim(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .claim import facts
    return facts(cand, inventory, catalog, engine, settings)


def _sqlite_begin(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    out = {"journal_mode": "wal" if cand.get("wal") else "delete" if cand.get("wal") is False else "delete",
           "busy_timeout_ms": cand.get("busy_timeout_ms") if cand.get("busy_timeout_ms") is not None else 0, "_schema": True}
    return out


def _sqlite_open(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    return {"journal_mode": "wal" if cand.get("wal") else "delete",
            "busy_timeout_ms": cand.get("busy_timeout_ms") if cand.get("busy_timeout_ms") is not None else 0, "_schema": True}
