"""The repository's own statements, bound to generated rows, for the schedule (`statements = extracted`).

`named(sql)` rewrites every placeholder ($1, ?, %s, %(name)s, :name, @name) to `:pN` / `:name`, which both pg8000
and sqlite3 bind. `analyze(sql)` reads, with sqlglot, what each placeholder is compared with (`s.account_id = $1` ->
column account_id of the table aliased s), the LIMIT placeholder, the literal filters (`status IN ('a', 'b')`,
`x IS NULL`, `y <> 'deleted'`), the joins and anti-joins. `seed(...)` writes the tables' definitions and rows so that
every candidate row satisfies the statement's filters: all items of one queue share the filter values, the key is
unique, joined parent tables get one row each.

A statement that cannot be bound (an unknown placeholder, a table with no definition) makes the scenario fall back to
modelled statements on the same table names; the finding then says `statements: modelled`.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

PH = re.compile(r"\$(\d+)|%\((\w+)\)s|%s|(?<![:\w])\?(\d*)|(?<![:\w]):([A-Za-z_]\w*)|(?<![@\w])@([A-Za-z_]\w*)")
LITERAL_OR_COMMENT = re.compile(r"'(?:[^']|'')*'|--[^\n]*|\"(?:[^\"]|\"\")*\"")


class Unbound(Exception):
    """The statement cannot be replayed as written."""


def named(sql: str) -> tuple[str, list[str]]:
    """(the text with :pN placeholders, the placeholder names in order of first use)."""
    order: list[str] = []
    count = [0]
    spans = [(m.start(), m.end()) for m in LITERAL_OR_COMMENT.finditer(sql)]

    def inside(i: int) -> bool:
        return any(a <= i < b for a, b in spans)

    def repl(m: re.Match) -> str:
        if inside(m.start()):
            return m.group(0)
        if m.group(1):
            name = f"p{m.group(1)}"
        elif m.group(2):
            name = m.group(2)
        elif m.group(3) is not None and m.group(0).startswith("?"):
            if m.group(3):
                name = f"p{m.group(3)}"
            else:
                count[0] += 1
                name = f"p{count[0]}"
        elif m.group(4):
            name = m.group(4)
        elif m.group(5):
            name = m.group(5)
        else:                       # %s
            count[0] += 1
            name = f"p{count[0]}"
        if name not in order:
            order.append(name)
        return f":{name}"
    out = PH.sub(repl, sql)
    # `:p1::uuid` is fine for the drivers; sqlite has no `::` casts
    return out, order


def parse(sql: str, engine: str):
    try:
        return sqlglot.parse_one(sql, read="postgres" if engine == "postgres" else "sqlite")
    except Exception as e:      # noqa: BLE001
        raise Unbound(f"does not parse: {str(e)[:120]}") from None


def _table_of(col: exp.Column, aliases: dict[str, str], default: str) -> str:
    q = col.table
    return aliases.get(q, q) if q else default


def analyze(sql: str, engine: str) -> dict:
    """{tables, aliases, main, params{name: {table, column, op}}, limit, filters[{table, column, op, value}], joins[(t1, c1,
    t2, c2, kind)], anti[{table, column}], lock, kind, set_columns, returning}."""
    tree = parse(sql, engine)
    aliases: dict[str, str] = {}
    tables: list[str] = []
    for t in tree.find_all(exp.Table):
        name = ".".join(p for p in (t.db, t.name) if p)
        if name not in tables:
            tables.append(name)
        aliases[t.alias_or_name] = name
    main = ""
    if isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
        tgt = tree.this if not isinstance(tree.this, exp.Schema) else tree.this.this
        if isinstance(tgt, exp.Table):
            main = ".".join(p for p in (tgt.db, tgt.name) if p)
    elif isinstance(tree, exp.Select):
        f = tree.args.get("from") or tree.args.get("from_")
        if f is not None and isinstance(f.this, exp.Table):
            main = ".".join(p for p in (f.this.db, f.this.name) if p)
    params: dict[str, dict] = {}
    filters: list[dict] = []
    joins: list[tuple] = []
    anti: list[dict] = []
    for node in tree.find_all(exp.Placeholder):
        name = str(node.this)
        par = node.parent
        while isinstance(par, (exp.Cast, exp.Paren, exp.Anonymous)) and par.parent is not None:
            par = par.parent
        if isinstance(par, exp.Limit):
            params[name] = {"limit": True}
            continue
        if isinstance(par, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Any)) or isinstance(par, exp.ArrayContains):
            if isinstance(par, exp.Any):
                par = par.parent
            col = next((c for c in par.find_all(exp.Column)), None)
            if col is not None:
                params[name] = {"table": _table_of(col, aliases, main), "column": col.name, "op": type(par).__name__.lower()}
                continue
        if isinstance(par, exp.Tuple) or isinstance(par, exp.Values):
            params[name] = {"values": True}
            continue
        if isinstance(par, (exp.Select,)) and isinstance(tree, exp.Insert):
            params[name] = {"select_value": True}
            continue
        params.setdefault(name, {"unknown": True})
    where = tree.args.get("where")
    if where is not None:
        for node in where.find_all(exp.Is, exp.EQ, exp.NEQ, exp.In, exp.GT, exp.Not):
            if isinstance(node, exp.Is) and isinstance(node.this, exp.Column):
                null_check = isinstance(node.expression, exp.Null)
                negated = isinstance(node.parent, exp.Not) or bool(node.args.get("negate"))   # sqlglot 30: Is(negate=True)
                filters.append({"table": _table_of(node.this, aliases, main), "column": node.this.name,
                                "op": "is_not_null" if negated else "is_null" if null_check else "is"})
            elif isinstance(node, exp.Not) and isinstance(node.this, exp.Is):
                continue
            elif isinstance(node, (exp.EQ, exp.NEQ)) and isinstance(node.this, exp.Column) and isinstance(node.expression, (exp.Literal, exp.Boolean)):
                v = node.expression
                filters.append({"table": _table_of(node.this, aliases, main), "column": node.this.name,
                                "op": "eq" if isinstance(node, exp.EQ) else "neq",
                                "value": v.this if isinstance(v, exp.Literal) else bool(v.this), "string": isinstance(v, exp.Literal) and v.is_string})
            elif isinstance(node, exp.In) and isinstance(node.this, exp.Column):
                vals = [e.this for e in node.expressions if isinstance(e, exp.Literal)]
                if vals:
                    filters.append({"table": _table_of(node.this, aliases, main), "column": node.this.name, "op": "in", "value": vals[0],
                                    "string": True})
            elif isinstance(node, exp.GT) and isinstance(node.this, exp.Column) and "now" in node.expression.sql().lower() + node.expression.sql().lower().replace("current_timestamp", "now"):
                filters.append({"table": _table_of(node.this, aliases, main), "column": node.this.name, "op": "recent"})
    for j in tree.find_all(exp.Join):
        on = j.args.get("on")
        if on is None:
            continue
        for eq in on.find_all(exp.EQ):
            a, b = eq.this, eq.expression
            if isinstance(a, exp.Column) and isinstance(b, exp.Column):
                joins.append((_table_of(a, aliases, main), a.name, _table_of(b, aliases, main), b.name, (j.args.get("side") or "").lower()))
    # anti-join: LEFT JOIN m ON .. WHERE m.c IS NULL
    left = {jt for (t1, _, t2, _, side) in joins if side == "left" for jt in (t1, t2)}
    for flt in filters:
        if flt["op"] == "is_null" and flt["table"] in left and flt["table"] != main:
            anti.append({"table": flt["table"], "column": flt["column"]})
    for sub in tree.find_all(exp.Exists):
        if isinstance(sub.parent, exp.Not):
            t = next(sub.find_all(exp.Table), None)
            if t is not None:
                anti.append({"table": ".".join(p for p in (t.db, t.name) if p), "column": "", "not_exists": True})
    lock = ""
    for lk in tree.find_all(exp.Lock):
        lock = "skip_locked" if lk.args.get("wait") is False and "SKIP" in lk.sql().upper() else \
            "nowait" if lk.args.get("wait") is True else ("for_share" if not lk.args.get("update") else "for_update")
    if not lock:
        up = sql.upper()
        lock = "skip_locked" if "SKIP LOCKED" in up else "nowait" if "NOWAIT" in up else "for_update" if re.search(r"\bFOR\s+(NO\s+KEY\s+)?UPDATE\b", up) \
            else "for_share" if re.search(r"\bFOR\s+(KEY\s+)?SHARE\b", up) else ""
    set_cols = []
    if isinstance(tree, exp.Update):
        for e in tree.expressions:
            if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column):
                set_cols.append({"column": e.this.name, "expr": e.expression.sql(dialect="postgres"),
                                 "param": str(e.expression.this) if isinstance(e.expression, exp.Placeholder) else ""})
    insert_cols = []
    if isinstance(tree, exp.Insert) and isinstance(tree.this, exp.Schema):
        insert_cols = [c.name for c in tree.this.expressions if isinstance(c, exp.Identifier) or isinstance(c, exp.Column)]
    select_cols = []
    if isinstance(tree, exp.Select):
        for e in tree.expressions:
            c = e.this if isinstance(e, exp.Alias) else e
            if not isinstance(c, exp.Column):              # `id::text AS id`: the column under the cast
                inner = list(c.find_all(exp.Column)) if isinstance(c, (exp.Cast, exp.Paren)) else []
                c = inner[0] if len(inner) == 1 else c
            select_cols.append({"table": _table_of(c, aliases, main) if isinstance(c, exp.Column) else "", "column": c.name if isinstance(c, exp.Column) else ""})
    return {"sql": sql, "kind": tree.key, "tables": tables, "aliases": aliases, "main": main, "params": params, "filters": filters, "joins": joins,
            "anti": anti, "lock": lock, "set": set_cols, "insert_columns": insert_cols, "select_columns": select_cols,
            "returning": tree.args.get("returning") is not None, "on_conflict": tree.args.get("conflict") is not None}


# --- table definitions and rows --------------------------------------------------------------------------------------------

TYPE_FAMILY = [
    ("uuid", re.compile(r"\buuid\b", re.I)), ("bool", re.compile(r"\bbool", re.I)),
    ("time", re.compile(r"timestamp|\bdate\b|\btime\b|datetime", re.I)), ("json", re.compile(r"json", re.I)),
    ("int", re.compile(r"int|serial|numeric|decimal|real|double|float", re.I)), ("bytes", re.compile(r"bytea|blob", re.I)),
    ("array", re.compile(r"\[\]|array", re.I)),
]


def family(type_text: str) -> str:
    for name, pat in TYPE_FAMILY:
        if pat.search(type_text or ""):
            return name
    return "text"


def literal(value, fam: str, engine: str) -> str:
    """A constant of a column's family, as SQL."""
    if value is None:
        return "NULL"
    if fam == "uuid" and engine == "postgres":
        return f"'{value}'::uuid"
    if fam == "int":
        return str(int(value)) if str(value).lstrip("-").isdigit() else "1"
    if fam == "bool":
        return "true" if value in (True, "true", "t", 1, "1") else "false"
    return "'" + str(value).replace("'", "''") + "'"


def unique_expr(fam: str, engine: str, salt: str = "") -> str:
    """A per-row unique value of a column family, from the series column x."""
    if fam == "uuid":
        return f"md5('{salt}' || x::text)::uuid" if engine == "postgres" else f"'{salt}' || x"
    if fam == "int":
        return "x"
    if fam == "time":
        return "now() - (x || ' seconds')::interval" if engine == "postgres" else "datetime('now', '-' || x || ' seconds')"
    if fam == "json":
        return "'{}'" if engine == "sqlite" else "'{}'::jsonb"
    if fam == "bool":
        return "false"
    if fam == "bytes":
        return "'x'" if engine == "sqlite" else "'\\x00'::bytea"
    if fam == "array":
        return "'{}'"
    return f"'{salt}' || x"


def default_value(fam: str, engine: str) -> str:
    return {"uuid": "'00000000-0000-0000-0000-0000000000aa'" + ("::uuid" if engine == "postgres" else ""), "int": "0",
            "time": "now()" if engine == "postgres" else "datetime('now')", "json": "'{}'", "bool": "false",
            "bytes": "'x'" if engine == "sqlite" else "'\\x00'::bytea", "array": "'{}'"}.get(fam, "'v'")


CONST_UUID = "00000000-0000-0000-0000-0000000000{:02d}"


def const_for(fam: str, n: int):
    return {"uuid": CONST_UUID.format(n), "int": n, "bool": True, "time": None}.get(fam, f"c{n}")


def strip_fks(create_sql: str) -> str:
    """The definition without foreign keys (the generated rows keep the joins consistent themselves) and with
    IF NOT EXISTS on its table."""
    s = re.sub(r",\s*(?:CONSTRAINT\s+\"?\w+\"?\s+)?FOREIGN\s+KEY\s*\([^)]*\)\s*REFERENCES\s+[\w.\"]+\s*(?:\([^)]*\))?(?:\s+(?:ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)|DEFERRABLE|INITIALLY\s+\w+|MATCH\s+\w+|NOT\s+VALID))*",
               "", create_sql, flags=re.I)
    s = re.sub(r"\s+REFERENCES\s+[\w.\"]+\s*(?:\([^)]*\))?(?:\s+(?:ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)|DEFERRABLE|INITIALLY\s+\w+|MATCH\s+\w+))*",
               "", s, flags=re.I)
    return s


def columns_of(create_sql: str, name: str) -> list[dict]:
    """[{name, type, not_null, default, pk}] of the CREATE TABLE in `create_sql` (the first one for `name`)."""
    from ...rank import _columns
    got = _columns(create_sql or "", name)
    out = []
    pk_cols = set()
    m = re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", create_sql or "", re.I)
    if m:
        pk_cols = {c.strip().strip('"').lower() for c in m.group(1).split(",")}
    for col, text in (got[1] if got else {}).items():
        words = text.split()
        typ = " ".join(w for w in words[1:4] if not re.match(r"^(?:PRIMARY|NOT|NULL|DEFAULT|UNIQUE|REFERENCES|CHECK|COLLATE|GENERATED|CONSTRAINT)$", w, re.I))
        out.append({"name": col, "type": typ, "family": family(typ), "not_null": bool(re.search(r"\bNOT\s+NULL\b|\bPRIMARY\s+KEY\b", text, re.I)),
                    "default": bool(re.search(r"\bDEFAULT\b|\bserial\b|\bGENERATED\b|\bIDENTITY\b", text, re.I)),
                    "pk": bool(re.search(r"\bPRIMARY\s+KEY\b", text, re.I)) or col.lower() in pk_cols,
                    "generated": bool(re.search(r"\bGENERATED\s+ALWAYS\s+AS\s*\(", text, re.I))})
    return out


def definition(name: str, inventory: dict, catalog: dict | None, engine: str) -> dict | None:
    """{name, create_sql, columns, source}: the catalog's definition when pulled, else the repository's."""
    bare = name.split(".")[-1].lower()
    for conn in ((catalog or {}).get("connections") or {}).values():
        if (conn.get("engine") or "") != engine:
            continue
        for t in conn.get("tables") or []:
            if str(t.get("name", "")).lower() == bare and t.get("create_sql"):
                sql = t["create_sql"]
                return {"name": t["name"], "create_sql": sql, "columns": columns_of(sql, t["name"]), "source": "catalog",
                        "indexes": [i.get("definition") for i in t.get("indexes") or [] if i.get("definition")]}
    from ...loopschema import definition as repo_definition
    d = repo_definition(inventory or {}, name, engine)
    if not d or not d.get("create_sql"):
        return None
    return {"name": d["name"], "create_sql": d["create_sql"], "columns": columns_of(d["create_sql"], d["name"]), "source": "repository",
            "indexes": []}


def create_statements(d: dict, engine: str) -> list[str]:
    """The definition's statements, foreign keys left out, CREATE SCHEMA when the name has one."""
    out = []
    if "." in d["name"] and engine == "postgres":
        out.append(f'CREATE SCHEMA IF NOT EXISTS "{d["name"].split(".")[0]}"')
    for stmt in re.split(r";\s*(?:\n|$)", strip_fks(d["create_sql"])):
        s = stmt.strip()
        if not s or s.startswith("--"):
            continue
        if re.match(r"^(CREATE\s+(UNIQUE\s+)?INDEX|CREATE\s+TABLE|ALTER\s+TABLE\s+\S+\s+ADD\s+(CONSTRAINT|PRIMARY|UNIQUE))", s, re.I):
            s = re.sub(r"\bCONCURRENTLY\s+", "", s, flags=re.I)
            if re.match(r"^ALTER", s, re.I) and re.search(r"FOREIGN\s+KEY|CHECK\s*\(", s, re.I):
                continue
            if engine == "postgres" and re.match(r"^CREATE\s+TABLE", s, re.I):
                s = re.sub(r"\bPARTITION\s+BY\s+\w+\s*\([^)]*\)\s*$", "", s, flags=re.I)
                s = _key_default(s, d)
            out.append(s)
    return out


def _key_default(create_sql: str, d: dict) -> str:
    """A one-column primary key with no default gets one: a repository insert that leaves the key out relies on the
    database or the ORM to fill it (`serial` read back as integer, a client-side uuid or cuid). Generated rows keep
    filling it themselves; an identity starts past them."""
    pk = [c for c in d.get("columns") or [] if c.get("pk")]
    if len(pk) != 1 or pk[0].get("default") or pk[0].get("generated"):
        return create_sql
    name, typ = pk[0]["name"], ((pk[0].get("type") or "").split() or [""])[0].lower()
    if re.fullmatch(r"(?:small|big)?int(?:eger|[248])?", typ):
        add = "GENERATED BY DEFAULT AS IDENTITY (START WITH 1000000001)"
    elif pk[0]["family"] == "uuid":
        add = "DEFAULT gen_random_uuid()"
    elif pk[0]["family"] == "text":
        add = "DEFAULT gen_random_uuid()::text"
    else:
        return create_sql
    return re.sub(rf'([(,]\s*)("?{re.escape(name)}"?\s+[^,\n()]*?(?:\([^()]*\)[^,\n()]*?)?)(\s+PRIMARY\s+KEY\b|\s*(?=,|\n|\)\s*$))',
                  rf"\1\2 {add}\3", create_sql, count=1, flags=re.I | re.M)


def seed_rows(d: dict, engine: str, n: int, consts: dict[str, object], *, unique: set[str], nulls: set[str], recent: set[str],
              salt: str = "q") -> str:
    """INSERT .. SELECT of n rows: `consts` columns get that value in every row, `unique` columns a per-row value, `nulls`
    NULL, `recent` a recent time; other NOT NULL columns without a default get a constant of their type."""
    from .scenarios import series
    # a unique index none of whose columns varies per row would let one row in: its first column that holds no constant
    # of the statement gets a value per row (a column that holds one keeps it; then the index admits one such row)
    unique = set(unique)
    for m in re.finditer(r"CREATE\s+UNIQUE\s+INDEX\b[^(;]*\(([^)]*)\)", d.get("create_sql") or "", re.I):
        ucols = [c.strip().strip('"').lower() for c in m.group(1).split(",") if c.strip()]
        if ucols and not set(ucols) & unique:
            free = [c for c in ucols if c not in consts]
            if free:
                unique.add(free[0])
    cols, vals = [], []
    for c in d["columns"]:
        name, fam = c["name"], c["family"]
        if c.get("generated"):
            continue
        low = name.lower()
        if low in consts:
            cols.append(name)
            vals.append(literal(consts[low], fam, engine))
        elif low in unique or c["pk"] and not c["default"]:
            cols.append(name)
            vals.append(unique_expr(fam, engine, salt))
        elif low in nulls:
            continue
        elif low in recent:
            cols.append(name)
            vals.append(unique_expr("time", engine))
        elif c["not_null"] and not c["default"]:
            cols.append(name)
            vals.append(default_value(fam, engine))
    if not cols:
        raise Unbound(f"no columns to fill in {d['name']}")
    q = ", ".join('"' + c + '"' for c in cols)
    return f'INSERT INTO {quote(d["name"])} ({q}) SELECT {", ".join(vals)} FROM {series(engine, n)}'


def quote(name: str) -> str:
    return ".".join('"' + p.replace('"', "") + '"' for p in str(name).split("."))
