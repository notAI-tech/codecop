"""The two-tenant run: a new or changed query run on rows of two tenants, in CodeCop's sandbox, to see whether it stays
within the caller's rows.

    prepare(root, it, found, config, facts)  the request (data only, like a sizes request): the statement as the sandbox
                                             runs it ({name:Type} parameters), its tables' definitions, each table's
                                             scope (a column, or a way through a parent), the engine
    clean(req)                               the request checked field by field (a runner reads it as untrusted data)
    measure(req, sb=None)                    run it: in an open sandbox (a sizes run's), else a fresh one
    run_on(sb, req)                          the run itself on an open PostgreSQL sandbox

The tables are made from the repository's definitions in a schema of their own (`codecop_tenants`), each with a hidden
column `_cc_t` (A or B: which tenant made the row). Three rows per tenant per table: the scope column holds the tenant's
value, a column that leads to a parent holds that tenant's parent's key, every other key is the tenant's own, and a
column the statement compares with a literal holds that literal on every row. Two runs:

    normal   the tenant value (a parameter compared with a table's scope column) is A's; every other value is A's
    hostile  the tenant value stays A's; every other value is taken from B's rows (another tenant's id)

Each is judged by difference, never by reading a value: a read's result with all rows against the same read with B's
rows deleted (inside a transaction, rolled back); a write's effect on B's rows (each row and its version before and after,
rolled back). Outcomes:

    only        neither run reads or changes B's rows: "Returns only the caller's rows (ran with two tenants' data)"
    leak_own    the normal run already reads B's rows: nothing in the statement limits the table to the caller
    leak        the hostile run reads B's rows and the statement has a tenant value: it does not limit every table
    no_tenant   the hostile run reads B's rows and the statement has no tenant value: ownership must be checked before
                the call (settled by the call path, CodeCop's agent or an exception: tenant.py)

PostgreSQL only (its transactions make the difference cheap). Only SQL runs; nothing of the repository runs.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import rowvalues as RV

ENGINES = ("postgres",)
ROWS = 3
SCHEMA = "codecop_tenants"
MARK = "_cc_t"
TENANTS = ("A", "B")
REQUEST_VERSION = 1


class Cannot(Exception):
    pass


# ---- the request ------------------------------------------------------------------------------------------------------

def prepare(root: Path, it: dict, found: dict, config: dict, facts: dict) -> dict:
    """The run's request for one query row (data only). Raises Cannot with the reason in plain words."""
    from . import sandbox as SB, sizes as SZ
    ref = found["ctx"]["sites"].get(it["id"]) or (found["ctx"].get("tenant_sites") or {}).get(it["id"]) or {}
    site = ref.get("site") or {}
    engine = site.get("engine") or (it.get("detail") or {}).get("engine") or ""
    if engine == "sqlite" and SZ.postgres_too(root):
        engine = "postgres"
    if engine not in ENGINES:
        raise Cannot(f"not run on this engine ({engine or 'not known'})")
    inv = found["ctx"].get("inventory")
    if inv is None:
        raise Cannot("the statement was not read (discovery stopped)")
    kind = (it.get("detail") or {}).get("statement") or site.get("statement") or "select"
    sql, params, defs = "", {}, []
    if kind == "select":
        rank, _prof, cand, why = SB._candidate(inv, {**site, "engine": engine}, engine, config)
        if cand is None:
            raise Cannot(f"CodeCop cannot build its tables here: {why}")
        sql, params, defs = cand["baseline_sql"], dict(cand.get("params") or {}), list(rank.get("table_definitions") or [])
    else:
        sql, params, defs = _write_statement(inv, site, engine, config)
    tables = {d["name"].split(".")[-1].lower() for d in defs}
    scopes = {}
    for t in tables:
        f = facts.get(t) or {}
        if f.get("column"):
            scopes[t] = {"column": f["column"]}
        elif f.get("via"):
            scopes[t] = {"via": f["via"]}
    if not scopes:
        raise Cannot("none of its tables has a known tenant column")
    req = {"schema_version": REQUEST_VERSION, "engine": engine, "version": "", "kind": kind,
           "statement": {"sql": sql, "params": params}, "definitions": defs, "scopes": scopes}
    return json.loads(json.dumps(req, default=str))


def _write_statement(inv: dict, site: dict, engine: str, config: dict) -> tuple[str, dict, list]:
    """(sql with {name:Type} parameters, made-up params, definitions) of an UPDATE or DELETE: its tables' definitions as a
    read of the same tables would get them, its bound values as parameters."""
    from . import sandbox as SB
    sql = str(site.get("sql") or "")
    if not sql.strip():
        raise Cannot("the statement is not read whole")
    tables = [str(t).split(".")[-1].strip('"`') for t in site.get("tables") or []]
    if not tables:
        raise Cannot("its tables are not named")
    probe = {**site, "sql": "SELECT * FROM " + ", ".join(tables[:4]) + " WHERE 1 = 1", "statement": "select", "engine": engine}
    rank, _prof, cand, why = SB._candidate(inv, probe, engine, config)
    if cand is None:
        raise Cannot(f"CodeCop cannot build its tables here: {why}")
    n = [0]
    params: dict = {}

    def one(m: re.Match) -> str:
        n[0] += 1
        name = f"w{n[0]}"
        params[name] = f"w{n[0]}"
        return "{" + name + ":text}"
    text = re.sub(r"«[^»]*»|%\(\w+\)s|%s|\$\d+|(?<![:\w])\?(?!\w)|(?<![:\w]):[A-Za-z_]\w*", one, sql)
    return text, params, list(rank.get("table_definitions") or [])


NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,126}(\.[A-Za-z_][A-Za-z0-9_$]{0,126}){0,2}$")
COL = re.compile(r"^[A-Za-z_]\w{0,126}$")
VIA = re.compile(r"^([A-Za-z_]\w{0,126}) -> ([A-Za-z_]\w{0,126})\.([A-Za-z_]\w{0,126})$")


def clean(req) -> dict:
    """The request checked (schemas/sizes.schema.json, `tenants`). Raises Cannot."""
    if not isinstance(req, dict) or req.get("schema_version") != REQUEST_VERSION:
        raise Cannot("the tenant request is not valid")
    if req.get("engine") not in ENGINES:
        raise Cannot(f"not run on this engine ({req.get('engine')})")
    st = req.get("statement")
    if not isinstance(st, dict) or not isinstance(st.get("sql"), str) or not st["sql"].strip() or len(st["sql"]) > 200_000:
        raise Cannot("the tenant request has no statement")
    params = st.get("params") if isinstance(st.get("params"), dict) else {}
    if len(params) > 200 or not all(re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(k)) for k in params):
        raise Cannot("the tenant request's parameters are not valid")
    defs = req.get("definitions")
    if not isinstance(defs, list) or not 1 <= len(defs) <= 200 or not all(
            isinstance(d, dict) and isinstance(d.get("name"), str) and NAME.match(d["name"]) and isinstance(d.get("create_sql"), str)
            and len(d["create_sql"]) <= 200_000 for d in defs):
        raise Cannot("the tenant request's definitions are not valid")
    scopes = {}
    for t, s in (req.get("scopes") or {}).items() if isinstance(req.get("scopes"), dict) else []:
        if not COL.match(str(t)) or not isinstance(s, dict):
            continue
        if isinstance(s.get("column"), str) and COL.match(s["column"]):
            scopes[str(t).lower()] = {"column": s["column"]}
        elif isinstance(s.get("via"), str) and VIA.match(s["via"]):
            scopes[str(t).lower()] = {"via": s["via"]}
    if not scopes:
        raise Cannot("the tenant request names no tenant column")
    kind = req.get("kind") if req.get("kind") in ("select", "update", "delete") else "select"
    return {"schema_version": REQUEST_VERSION, "engine": req["engine"], "version": str(req.get("version") or "")[:40], "kind": kind,
            "statement": {"sql": st["sql"], "params": params}, "definitions": defs, "scopes": scopes}


# ---- the run ----------------------------------------------------------------------------------------------------------

def measure(req: dict, sb=None) -> dict:
    """The run in `sb` (an open sandbox), else in a fresh one of its own. Raises Cannot."""
    req = clean(req)
    if sb is not None:
        return run_on(sb, req)
    from .. import engines
    from ..engines.base import SandboxError
    eng = engines.get(req["engine"])
    try:
        version = eng.resolve_version(req["version"] or None).get("version") or eng.default_version
    except Exception:       # noqa: BLE001
        version = getattr(eng, "default_version", "")
    try:
        with eng.sandbox(version) as box:
            return run_on(box, req)
    except SandboxError as e:
        raise Cannot(" ".join(str(e).split())[:240]) from e


def measure_many(reqs: list[dict], log=lambda s: None) -> list[dict]:
    """Several requests in ONE fresh sandbox (a change's queries): [{ok: result} | {cannot: why}] in order."""
    out: list[dict] = []
    if not reqs:
        return out
    from .. import engines
    from ..engines.base import SandboxError
    eng = engines.get("postgres")
    try:
        version = eng.resolve_version(None).get("version") or eng.default_version
    except Exception:       # noqa: BLE001
        version = getattr(eng, "default_version", "")
    try:
        with eng.sandbox(version) as box:
            for r in reqs:
                try:
                    out.append({"ok": run_on(box, clean(r))})
                except Cannot as e:
                    out.append({"cannot": str(e)})
                except Exception as e:      # noqa: BLE001 -- one statement that breaks does not stop the others
                    out.append({"cannot": f"the run stopped ({type(e).__name__}: {' '.join(str(e).split())[:160]})"})
    except SandboxError as e:
        why = " ".join(str(e).split())[:240]
        return [{"cannot": why} for _ in reqs]
    return out


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def _uuid(tenant: str, table: str, col: str, i: int) -> str:
    import hashlib
    h = hashlib.md5(f"{tenant}|{table}|{col}|{i}".encode()).hexdigest()
    return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-8{h[17:20]}-{h[20:32]}"


def _tenant_value(typ: str, tenant: str):
    """The tenant's own value of a scope column, the same in every table."""
    t = (typ or "").lower()
    if "uuid" in t:
        return _uuid(tenant, "tenant", "tenant", 0)
    if re.search(r"\b(int|integer|bigint|smallint|serial|numeric|decimal)", t):
        return TENANTS.index(tenant) + 1
    return f"tenant-{tenant}"


def _value(typ: str, enum: list | None, tenant: str, table: str, col: str, i: int):
    """A value of the column's type: a key (id, *_id) is the tenant's own, so another tenant's key matches only its rows;
    every other value is the same for both tenants, so a statement that does not limit the tenant reads both."""
    t = (typ or "").lower()
    k = TENANTS.index(tenant)
    if t.endswith("[]"):
        return "{}"
    if enum:
        return enum[i % len(enum)]
    if "uuid" in t:
        return _uuid(tenant if re.search(r"(^id$|_id$|Id$|_uuid$)", col) else "-", table, col, i)
    if re.search(r"\b(int|integer|bigint|smallint|serial|numeric|decimal|real|double)", t):
        return (k + 1) * 1000 + i + 1 if re.search(r"(^id$|_id$|id$)", col, re.I) else i + 1
    if "bool" in t:
        return i % 2 == 0
    if "timestamp" in t or t == "date" or t.startswith("time"):
        return f"now() - interval '{i + 1} minutes'"
    if "json" in t:
        return "{}"
    if "bytea" in t:
        return "\\x00"
    if re.search(r"(^id$|_id$|Id$|_uuid$|_key$)", col):
        return f"{tenant}-{table}-{col}-{i}"
    return f"v-{col}-{i}"


def _pinned(sql: str) -> dict:
    """(table, column) -> literal the statement compares a column with: every generated row holds it."""
    import sqlglot
    from sqlglot import exp
    out: dict = {}
    try:
        tree = sqlglot.parse_one(RV.PH.sub(lambda m: RV.MARK + m.group(1), sql), read="postgres")
    except Exception:       # noqa: BLE001
        return out
    alias = {}
    for t in tree.find_all(exp.Table):
        alias[(t.alias_or_name or t.name).lower()] = t.name.lower()
        alias[t.name.lower()] = t.name.lower()
    names = {t.name.lower() for t in tree.find_all(exp.Table)}
    for n in tree.find_all(exp.Like, exp.ILike):        # `name LIKE 'A%'`: a value the pattern matches
        l, r = n.this, n.expression
        if isinstance(l, exp.Column) and isinstance(r, exp.Literal) and r.is_string:
            tab = alias.get((l.table or "").lower()) if l.table else (next(iter(names)) if len(names) == 1 else None)
            if tab:
                out.setdefault((tab, l.name.lower()), str(r.this).replace("%", "x").replace("_", "x"))
    for n in tree.find_all(exp.EQ, exp.Is):
        l, r = n.left, n.right
        if isinstance(r, exp.Column) and isinstance(l, (exp.Literal, exp.Boolean)):
            l, r = r, l
        if not isinstance(l, exp.Column) or l.name.startswith(RV.MARK) or not isinstance(r, (exp.Literal, exp.Boolean, exp.Null)):
            continue
        tab = alias.get((l.table or "").lower()) if l.table else (next(iter(names)) if len(names) == 1 else None)
        if tab:
            out[(tab, l.name.lower())] = None if isinstance(r, exp.Null) else (r.this if isinstance(r, exp.Literal) else r.sql().lower() == "true")
    return out


def compared(sql: str) -> dict:
    """{param: (table, column)} for each parameter the statement compares with a column (=, IN, = ANY), aliases read."""
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(RV.PH.sub(lambda m: RV.MARK + m.group(1), sql), read="postgres")
    except Exception:       # noqa: BLE001
        return {}
    alias = {}
    for t in tree.find_all(exp.Table):
        alias[(t.alias_or_name or t.name).lower()] = t.name.lower()
        alias[t.name.lower()] = t.name.lower()
    out: dict = {}

    def pname(n) -> list[str]:
        cs = [n] if isinstance(n, exp.Column) else list(n.find_all(exp.Column))
        return [c.name[len(RV.MARK):] for c in cs if c.name.startswith(RV.MARK)]
    for n in tree.find_all(exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):       # another comparison: a value of the column's type
        lhs, rhs = n.left, n.right
        if pname(lhs) and not pname(rhs):
            lhs, rhs = rhs, lhs
        if isinstance(lhs, exp.Column) and not lhs.name.startswith(RV.MARK):
            tab = alias.get((lhs.table or "").lower()) if lhs.table else None
            for nm in pname(rhs):
                out.setdefault("~" + nm, (tab, lhs.name.lower()))
    for u in tree.find_all(exp.Update):         # a value a write sets: NULL (the run looks at which rows change)
        for e in u.expressions or []:
            for nm in pname(e.expression if hasattr(e, "expression") and e.expression is not None else e):
                out.setdefault("=" + nm, (None, None))
    for n in tree.find_all(exp.EQ, exp.In):
        if isinstance(n, exp.In):
            lhs = n.this
            rhs = list(n.args.get("expressions") or []) + ([n.args["field"]] if n.args.get("field") else [])
            names = [x for r in rhs for x in pname(r)]
        else:
            lhs, rhs = n.left, n.right
            if pname(lhs) and not pname(rhs):
                lhs, rhs = rhs, lhs
            names = pname(rhs)
        if not names or not isinstance(lhs, exp.Column) or lhs.name.startswith(RV.MARK):
            continue
        sel = n.find_ancestor(exp.Select) or tree
        local = {t.name.lower() for t in sel.find_all(exp.Table)} or set(alias.values())
        tab = alias.get((lhs.table or "").lower()) if lhs.table else (next(iter(local)) if len(local) == 1 else None)
        for nm in names:
            out.setdefault(nm, (tab, lhs.name.lower()))
    return out


def _order(defs: list[dict], scopes: dict) -> list[str]:
    """The tables, each parent (a way through it, or a table a `<x>_id` column names) before the tables that lead to it."""
    names = [d["name"].split(".")[-1].lower() for d in defs]
    cols = {d["name"].split(".")[-1].lower(): [c.lower() for c in re.findall(r'(?m)^\s*"?([A-Za-z_]\w*)"?\s+[A-Za-z]', d.get("create_sql") or "")]
            for d in defs}
    done: list[str] = []

    def visit(t: str, depth: int = 0) -> None:
        if t in done or t not in names or depth > 6:
            return
        via = VIA.match((scopes.get(t) or {}).get("via") or "")
        if via:
            visit(via.group(2).lower(), depth + 1)
        for c in cols.get(t) or []:
            par = _parent_key(t, c, {n: None for n in names}, scopes)
            if par and par != t and par not in done:
                visit(par, depth + 1)
        if t not in done:
            done.append(t)
    for t in names:
        visit(t)
    return done


def _psql(sb, script: str) -> str:
    return sb._psql(script)


def in_own_schema(sql: str, defs: list[dict]) -> str:
    """The statement with each table it names under a schema of the repository (`app.orders`, `"app"."orders"`) named in
    the run's own schema instead: every table is made there (as the sizes run makes a schema's tables in that schema), so a
    schema-qualified name would otherwise point at a schema the run never made."""
    for d in defs:
        parts = str(d.get("name") or "").replace('"', "").split(".")
        if len(parts) < 2:
            continue
        schema, table = parts[-2], parts[-1]
        sql = re.sub(r'(?i)(?<![\w."])"?' + re.escape(schema) + r'"?\s*\.\s*("?)' + re.escape(table) + r'\1(?![\w"])',
                     f'{SCHEMA}."{table}"', sql)
    return sql


def run_on(sb, req: dict) -> dict:
    """The two runs on an open PostgreSQL sandbox. {verdict: only | leak_own | leak | no_tenant, normal, hostile, tenant_value,
    ids: [compared columns given another tenant's value], seconds, rows}. Raises Cannot."""
    t0 = time.monotonic()
    defs, scopes = req["definitions"], req["scopes"]
    sql, kind = req["statement"]["sql"], req["kind"]
    try:
        _psql(sb, f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA};")
    except Exception as e:      # noqa: BLE001
        raise Cannot(f"the sandbox did not take a schema ({' '.join(str(e).split())[:160]})") from e
    real: dict[str, str] = {}
    from ..engines.pg_ddl import split_statements, statement_kind, strip_constraints
    path = f"SET search_path TO {SCHEMA}, public;\n"
    for d in defs:
        made = False
        for stmt in split_statements(d["create_sql"]):
            k = statement_kind(stmt)
            if k == "table":
                stmt, _notes = strip_constraints(stmt)
                stmt = re.sub(r"(?i)^(\s*CREATE\s+)(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"?\w+\"?\.)?", r"\1TABLE IF NOT EXISTS ", stmt, count=1)
                err = sb._try(path + stmt)
                if err:
                    raise Cannot(f"the table {d['name']} could not be made from its definition ({' '.join(err.split())[:160]})")
                made = True
            elif k in ("type", "extension", "schema", "sequence", "function", "alter"):
                sb._try(path + stmt)            # what the table needs (an enum type, a sequence); a failure shows at the insert
        if not made:
            raise Cannot(f"no CREATE TABLE for {d['name']} in its definition")
        real[d["name"].split(".")[-1].lower()] = d["name"].split(".")[-1]
    sql = in_own_schema(sql, defs)
    have = _psql(sb, f"SELECT lower(table_name) FROM information_schema.tables WHERE table_schema = '{SCHEMA}';").split()
    tables = [t for t in _order(defs, scopes) if t in have]
    if not tables:
        raise Cannot("no table of the statement could be made in the sandbox")
    meta: dict[str, dict] = {}
    for t in tables:
        got = sb.rows(f"SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, a.attidentity <> '' AS identity, "
                      f"a.attgenerated <> '' AS generated, (SELECT json_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_enum e "
                      f"WHERE e.enumtypid = a.atttypid) AS enum FROM pg_attribute a WHERE a.attrelid = '{SCHEMA}.{_q(real[t])}'::regclass "
                      f"AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum")
        meta[t] = {c["name"]: c for c in got}
    # foreign keys, unique keys and checks would refuse rows made for two tenants: dropped (the statement reads the same)
    _psql(sb, f"""DO $$ DECLARE r record; BEGIN
FOR r IN SELECT c.conrelid::regclass AS t, c.conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
  WHERE n.nspname = '{SCHEMA}' AND c.contype IN ('f', 'c', 'u', 'x') LOOP
  EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.t, r.conname); END LOOP;
FOR r IN SELECT i.indexrelid::regclass AS ix FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = '{SCHEMA}' AND i.indisunique AND NOT i.indisprimary LOOP
  EXECUTE format('DROP INDEX %s', r.ix); END LOOP;
FOR r IN SELECT a.attrelid::regclass AS t, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = '{SCHEMA}' AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND a.attnotnull AND NOT a.attisdropped LOOP
  BEGIN EXECUTE format('ALTER TABLE %s ALTER COLUMN %I DROP NOT NULL', r.t, r.attname); EXCEPTION WHEN others THEN NULL; END; END LOOP;
END $$;""")
    pins = _pinned(sql)
    rows: dict[str, dict[str, list[dict]]] = {}
    script = [f"SET search_path TO {SCHEMA}, public;"]
    for t in tables:
        _psql(sb, f"ALTER TABLE {SCHEMA}.{_q(real[t])} ADD COLUMN IF NOT EXISTS {MARK} text;")
        s = scopes.get(t) or {}
        via = VIA.match(s.get("via") or "")
        rows[t] = {}
        cols = {n: c for n, c in meta[t].items() if not c.get("generated") and n != MARK}
        for x in TENANTS:
            made = []
            for i in range(ROWS):
                r: dict = {}
                for n, c in cols.items():
                    low = n.lower()
                    if s.get("column") and low == s["column"].lower():
                        r[n] = _tenant_value(c["type"], x)
                    elif via and low == via.group(1).lower() and via.group(2).lower() in rows:
                        par = rows[via.group(2).lower()][x]
                        r[n] = par[i % len(par)].get(_key_of(meta[via.group(2).lower()]) or "id")
                    elif (t, low) in pins:
                        r[n] = pins[(t, low)]
                    elif _parent_key(t, low, rows, scopes):
                        par = rows[_parent_key(t, low, rows, scopes)][x]
                        r[n] = par[i % len(par)].get(_key_of(meta[_parent_key(t, low, rows, scopes)]) or "id")
                    else:
                        r[n] = _value(c["type"], c.get("enum"), x, t, n, i)
                made.append(r)
                ident = any(c.get("identity") for c in cols.values())
                script.append(f"DO $$ BEGIN INSERT INTO {_q(real[t])} (" + ", ".join(_q(n) for n in r) + f", {MARK})"
                              + (" OVERRIDING SYSTEM VALUE" if ident else "") + " VALUES ("
                              + ", ".join(_sqlval(v, cols[n]["type"]) for n, v in r.items()) + f", '{x}'); EXCEPTION WHEN others THEN NULL; END $$;")
            rows[t][x] = made
    _psql(sb, "\n".join(script) + "\nRESET search_path;")
    counts = {r["tb"]: r for r in sb.rows(" UNION ALL ".join(
        f"SELECT '{t}' AS tb, count(*) FILTER (WHERE {MARK} = 'A') AS a, count(*) FILTER (WHERE {MARK} = 'B') AS b FROM {SCHEMA}.{_q(real[t])}"
        for t in tables))}
    if any(not (counts.get(t) or {}).get("a") or not (counts.get(t) or {}).get("b") for t in tables if t in scopes):
        empty = [t for t in tables if t in scopes and not ((counts.get(t) or {}).get("a") and (counts.get(t) or {}).get("b"))]
        raise Cannot(f"the rows made for two tenants did not load into {', '.join(empty[:3])}")
    cmp = compared(sql)
    types = {m.group(1): m.group(2).strip() for m in RV.PH.finditer(sql)}
    scope_cols = {(t, (s.get("column") or "").lower()) for t, s in scopes.items() if s.get("column")}
    scope_names = {c for _, c in scope_cols}
    roles: dict[str, str] = {}
    for p in types:
        tab, col = cmp.get(p, (None, None)) if p in cmp else (None, None)
        if col and ((tab, col) in scope_cols or (tab is None and col in scope_names)):
            roles[p] = "scope"
        elif col:
            roles[p] = "id"
        else:
            roles[p] = "other"

    def values(other: str) -> dict:
        out = dict(req["statement"]["params"])
        for p, typ in types.items():
            tab, col = cmp.get(p, (None, None))
            src = "A" if roles[p] == "scope" else other
            v = None
            if roles[p] == "scope":
                tt = tab if tab in rows else next((t for t, c in scope_cols if c == col and t in rows), None)
                if tt:
                    v = rows[tt]["A"][0].get(_col(meta[tt], col))
            elif col:
                tt = tab if tab in rows and _col(meta[tab], col) else next((t for t in tables if _col(meta[t], col)), None)
                if tt:
                    v = rows[tt][src][0].get(_col(meta[tt], col))
            if v is None and ("=" + p) in cmp:
                out[p] = None
                continue
            if v is None and ("~" + p) in cmp:
                ot, oc = cmp["~" + p]
                tt = ot if ot in meta and _col(meta[ot], oc) else next((t for t in tables if _col(meta[t], oc)), None)
                v = _other_value(meta[tt][_col(meta[tt], oc)]["type"]) if tt else None
            if v is None:
                out.setdefault(p, None if p not in out else out[p])
                continue
            if isinstance(v, str) and v.startswith("now() - interval"):
                v = "2000-01-01 00:00:00+00"
            out[p] = "{" + str(v) + "}" if typ.endswith("[]") or typ.lower().startswith("array") else v
        return out
    empty: list = []
    try:
        normal = _differs(sb, sql, kind, values("A"), tables, real, empty)
        hostile = _differs(sb, sql, kind, values("B"), tables, real)
    except Exception as e:      # noqa: BLE001 -- the server refused the statement on these rows
        raise Cannot(f"the sandbox's server refused the statement ({' '.join(str(e).split())[:200]})") from e
    finally:
        sb._try("RESET search_path")
    tenant_value = "scope" in roles.values()
    if empty and not normal and not hostile:
        raise Cannot("with the caller's own values it returned no row of those made for two tenants (a condition CodeCop "
                     "could not meet), so the run shows nothing")
    if normal:
        verdict = "leak_own"
    elif hostile:
        verdict = "leak" if tenant_value else "no_tenant"
    else:
        verdict = "only"
    ids = sorted({cmp[p][1] for p, r in roles.items() if r == "id" and p in cmp})
    return {"verdict": verdict, "normal": normal, "hostile": hostile, "tenant_value": tenant_value, "ids": ids,
            "seconds": round(time.monotonic() - t0, 2), "rows": {t: [int((counts.get(t) or {}).get("a") or 0), int((counts.get(t) or {}).get("b") or 0)]
                                                                for t in tables}}


def _other_value(typ: str):
    """A value of the type no generated row holds (`id <> ?`, `created_at > ?`)."""
    t = (typ or "").lower()
    if "uuid" in t:
        return "00000000-0000-4000-8000-000000000000"
    if re.search(r"\b(int|integer|bigint|smallint|serial|numeric|decimal|real|double)", t):
        return -1
    if "timestamp" in t or t == "date":
        return "2000-01-01 00:00:00+00"
    if "bool" in t:
        return False
    return "none"


def _key_of(cols: dict) -> str | None:
    for n in cols:
        if n.lower() == "id":
            return n
    return next(iter(cols), None)


def _col(cols: dict, name: str | None) -> str | None:
    if not name:
        return None
    return next((n for n in cols if n.lower() == name.lower()), None)


def _parent_key(t: str, col: str, rows: dict, scopes: dict) -> str | None:
    """A `<x>_id` column of `t` that names a table made before it (not by a scope fact): its rows are that table's keys."""
    m = re.match(r"^(\w+?)_?id$", col)
    if not m or col == "id":
        return None
    base = m.group(1).lower()
    for cand in (base, base + "s", base + "es", base[:-1] + "ies" if base.endswith("y") else base):
        if cand in rows and cand != t:
            return cand
    return None


def _sqlval(v, typ: str) -> str:
    if isinstance(v, str) and v.startswith("now() - interval"):
        return v
    return _lit(v)


PG_TYPE = re.compile(r"^(uuid|text|varchar|character varying|char|citext|bigint|int|int2|int4|int8|integer|smallint|numeric|decimal|real|"
                     r"double precision|float4|float8|boolean|bool|date|timestamp|timestamptz|timestamp with time zone|jsonb|json|bytea)"
                     r"(\(\d+(,\d+)?\))?(\[\])?$", re.I)


def _render(sql: str, params: dict) -> str:
    """{name:Type} written as a literal: cast to a PostgreSQL type, left untyped for another engine's type name (the
    server then reads it as the column's type), a list as an ARRAY of one value."""
    def one(m: re.Match) -> str:
        name, typ = m.group(1), m.group(2).strip()
        if name not in params:
            return m.group(0)
        v = params[name]
        lst = typ.endswith("[]") or typ.lower().startswith("array(")
        if lst:
            inner = str(v)[1:-1] if isinstance(v, str) and v.startswith("{") and v.endswith("}") else str(v)
            base = typ[:-2] if typ.endswith("[]") else ""
            return "ARRAY[" + _lit(inner) + "]" + (f"::{base}[]" if base and PG_TYPE.match(base) else "")
        if v is None:
            return "NULL"
        return f"CAST({_lit(v if not isinstance(v, bool) else str(v).lower())} AS {typ})" if PG_TYPE.match(typ) else _lit(v)
    return RV.PH.sub(one, sql).rstrip().rstrip(";")


def _differs(sb, sql: str, kind: str, params: dict, tables: list[str], real: dict, empty: list | None = None) -> bool:
    """Whether the statement, bound with `params`, reads or changes tenant B's rows. A read that returns nothing at all
    is said in `empty` (its run shows nothing either way)."""
    text = _render(sql, params)
    path = f"SET search_path TO {SCHEMA}, public;"
    if kind in ("update", "delete"):
        snap = " UNION ALL ".join(f"SELECT '{t}' AS t, md5(coalesce(string_agg(x::text || x.xmin::text, ',' ORDER BY x::text), '')) AS h "
                                  f"FROM {_q(real[t])} x WHERE {MARK} = 'B'" for t in tables)
        out = sb._psql(f"{path}\nBEGIN;\n\\echo ==BEFORE\n{snap};\n{text};\n\\echo ==AFTER\n{snap};\nROLLBACK;")
        before = out.split("==BEFORE", 1)[-1].split("==AFTER", 1)[0]
        after = out.split("==AFTER", 1)[-1]
        keep = lambda s: sorted(ln for ln in s.splitlines() if "|" in ln)       # noqa: E731
        return keep(before) != keep(after)
    dele = " ".join(f"DELETE FROM {_q(real[t])} WHERE {MARK} = 'B';" for t in reversed(tables))
    body = f"SELECT coalesce(json_agg(r ORDER BY r::text), '[]'::json) FROM ({text}) r"
    out = sb._psql(f"{path}\n\\echo ==FULL\n{body};\nBEGIN;\n{dele}\n\\echo ==AONLY\n{body};\nROLLBACK;")
    full = out.split("==FULL", 1)[-1].split("==AONLY", 1)[0].strip()
    aonly = out.split("==AONLY", 1)[-1].strip()
    if empty is not None and full in ("[]", ""):
        empty.append(True)
    return full != aonly
