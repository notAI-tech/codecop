"""The SQL PostgREST runs for a request, for the Supabase clients (supabase-js, supabase-py: orm_ts_supabase,
orm_py_supabase). Both clients build a PostgREST request (`/table?select=...&col=eq.v&order=...`, `Range`,
`Prefer: count=exact`); this module turns that request into the statement PostgREST sends, modelled on PostgREST's own
query builder (src/library/PostgREST/Query/QueryBuilder.hs and SqlFragment.hs, PostgREST 12/13, MIT):

  read      SELECT "public"."t"."a", ... FROM "public"."t" <embeds> WHERE <filters> ORDER BY ... LIMIT n OFFSET m
            an embedded resource `rel(cols)` is a correlated LEFT JOIN LATERAL (INNER for `rel!inner`):
              to-one  LEFT JOIN LATERAL ( SELECT "p_1"."c" FROM "public"."p" AS "p_1" WHERE "p_1"."id" = "public"."t"."p_id" )
                      AS "t_p_1" ON TRUE, selected as row_to_json("t_p_1".*)::jsonb AS "p"
              to-many LEFT JOIN LATERAL ( SELECT json_agg("t_c_1")::jsonb AS "t_c_1" FROM ( SELECT ... FROM "public"."c" AS
                      "c_1" WHERE "c_1"."t_id" = "public"."t"."id" ) AS "t_c_1" ) AS "t_c_1" ON TRUE,
                      selected as COALESCE( "t_c_1"."t_c_1", '[]') AS "c"
            aliases as PostgREST names them: the embedded table `<table>_<depth>`, the join `<parent>_<relation>_<depth>`.
  count     `count: 'exact'` beside a range: PostgREST adds `pgrst_source_count AS (SELECT 1 FROM t WHERE <filters>)` and
            reads `(SELECT pg_catalog.count(*) FROM pgrst_source_count)`; written here as its own statement
            SELECT count(*) FROM "public"."t" WHERE <filters> (the same plan: the CTE is inlined). `estimated` is the same
            count capped at db-max-rows + 1 (written with the note), `planned` is an EXPLAIN only (no statement).
  head      `head: true` sends HEAD: the body is not aggregated, the read still runs (the page count is taken).
  writes    INSERT INTO "public"."t" (cols) VALUES (...) [ON CONFLICT (cols) DO UPDATE SET c = EXCLUDED.c | DO NOTHING]
            RETURNING 1 (or the selected columns); UPDATE ... SET ... WHERE ... ; DELETE FROM ... WHERE ...
  rpc       SELECT * FROM "public"."fn"("a" := v) pgrst_call (a function returning a scalar:
            SELECT pgrst_call.pgrst_scalar FROM (SELECT "public"."fn"(...) pgrst_scalar) pgrst_call)

Where this is approximate (each site's `orm.notes` says which applies):
  - the outer wrapper PostgREST puts around every statement (WITH pgrst_source AS (...) SELECT count(_postgrest_t),
    json_agg(_postgrest_t) ...) is left out: it aggregates the rows the statement returns and reads no table, so pages
    and rows read are the statement's;
  - a write body is sent as JSON and read through json_populate_recordset; here one row of VALUES (the same table
    write, the same policies and checks);
  - values are written as the code gives them (PostgREST sends untyped literals the column's type resolves);
  - an embed whose foreign key is not in the repository's migrations is joined on a column named after the other table
    (`<table>_id` / `<singular>_id`) only when that column exists, and said; otherwise the call is not translated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

RUNTIME = re.compile(r"«[^»]*»")


def q(name: str) -> str:
    if name.startswith("«") or name == "*":
        return name
    return '"' + name.replace('"', '""') + '"'


def qi(name: str, schema: str = "public") -> str:
    """"schema"."table" as PostgREST writes it."""
    if "." in name:
        s, t = name.split(".", 1)
        return q(s) + "." + q(t)
    return q(schema) + "." + q(name)


class Untranslatable(Exception):
    """The request cannot be written as SQL from what the source says (the reason is the message)."""


# ---- filters ------------------------------------------------------------------------------------------------------

OPS = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "like": "like", "ilike": "ilike",
       "match": "~", "imatch": "~*", "cs": "@>", "cd": "<@", "ov": "&&", "sl": "<<", "sr": ">>", "nxr": "&<", "nxl": "&>",
       "adj": "-|-", "isdistinct": "IS DISTINCT FROM"}
FTS = {"fts": "to_tsquery", "plfts": "plainto_tsquery", "phfts": "phraseto_tsquery", "wfts": "websearch_to_tsquery"}


def field_sql(table_q: str, col: str) -> str:
    """A column, or a JSON path on one (`data->a->>b`), qualified as PostgREST does."""
    col = col.strip()
    if col.startswith("«"):
        return col
    m = re.match(r"^([\w$ ]+?)((?:->>?[\w$-]+)*)$", col)
    if not m:
        return q(col)
    base = f"{table_q}.{q(m.group(1).strip())}" if table_q else q(m.group(1).strip())
    path = ""
    for arrow, key in re.findall(r"(->>?)([\w$-]+)", m.group(2) or ""):
        path += arrow + (key if key.isdigit() else "'" + key.replace("'", "''") + "'")
    return base + path


@dataclass
class Cond:
    col: str
    op: str             # a PostgREST operator name: eq, in, is, fts, ... or "raw" (sql is the whole predicate)
    val: str            # SQL text of the value (a literal, a «run-time part», a list body for in)
    neg: bool = False
    lang: str = ""      # fts configuration
    quant: str = ""     # any | all (likeAnyOf ...)

    def sql(self, table_q: str) -> str:
        if self.op == "raw":
            return self.val
        f = field_sql(table_q, self.col)
        neg = "NOT " if self.neg else ""
        if self.op == "in":
            return f"{neg} {f} = ANY ({self.val}) ".strip()
        if self.op == "is":
            return f"{neg} {f} IS {self.val}".strip()
        if self.op in FTS:
            lang = (self.lang + ", ") if self.lang else ""
            return f"{neg} {f} @@ {FTS[self.op]}({lang}{self.val})".strip()
        sym = OPS.get(self.op)
        if sym is None:
            raise Untranslatable(f"operator {self.op}")
        val = self.val
        if self.op in ("like", "ilike") and val.startswith("'"):
            val = val.replace("*", "%")
        if self.quant:
            val = f"{self.quant.upper()}({val})"
        return f"{neg} {f} {sym} {val}".strip()


@dataclass
class Logic:
    op: str                         # AND | OR
    items: list = field(default_factory=list)
    neg: bool = False

    def sql(self, table_q: str) -> str:
        inner = f" {self.op} ".join(i.sql(table_q) for i in self.items)
        return ("NOT " if self.neg else "") + f"({inner})"


def split_top(text: str, sep: str = ",") -> list[str]:
    out, depth, cur, quote = [], 0, [], False
    for ch in text:
        if ch == '"':
            quote = not quote
        if not quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == sep and depth == 0:
                out.append("".join(cur))
                cur = []
                continue
        cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def text_value(raw: str) -> str:
    """A value written inside a PostgREST filter string, as an SQL literal (an unknown-typed literal, as PostgREST
    sends it); a «run-time part» stays."""
    raw = raw.strip()
    if RUNTIME.fullmatch(raw):
        return raw
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    if RUNTIME.search(raw):
        return "«" + RUNTIME.sub(lambda m: m.group(0)[1:-1], raw).replace("«", "") + "»"
    return "'" + raw.replace("'", "''") + "'"


def parse_logic(text: str, op: str = "OR", neg: bool = False) -> Logic:
    """`a.eq.1,b.gt.2,and(c.is.null,d.in.(1,2))` (the argument of `.or()`, PostgREST's `or=(...)`) as a tree."""
    out = Logic(op, [], neg)
    for part in split_top(text):
        m = re.match(r"^(not\.)?(and|or)\((.*)\)$", part, re.S)
        if m:
            out.items.append(parse_logic(m.group(3), m.group(2).upper(), bool(m.group(1))))
            continue
        out.items.append(parse_cond(part))
    if not out.items:
        raise Untranslatable("empty or() filter")
    return out


def parse_cond(part: str) -> Cond:
    """`col.op.value`, `col.not.op.value`, `col.fts(english).value`, `col.in.(a,b)`."""
    m = re.match(r"^([^.]+?(?:->>?[\w$-]+)*)\.(not\.)?(\w+)(?:\((\w+)\))?\.(.*)$", part, re.S)
    if not m:
        raise Untranslatable(f"filter text not read: {part[:40]}")
    col, neg, op, arg, val = m.group(1), bool(m.group(2)), m.group(3), m.group(4) or "", m.group(5)
    return make_cond(col, op, val, neg=neg, lang=arg)


def make_cond(col: str, op: str, val: str, *, neg: bool = False, lang: str = "", sql_value: str | None = None) -> Cond:
    """One filter from its PostgREST operator and the value as text (`val`) or already as SQL (`sql_value`)."""
    quant = ""
    m = re.match(r"^(like|ilike|eq|gt|gte|lt|lte|match|imatch)\((any|all)\)$", op)
    if m:
        op, quant = m.group(1), m.group(2)
    if op == "in":
        if sql_value is not None:
            return Cond(col, "in", sql_value, neg)
        v = val.strip()
        if RUNTIME.fullmatch(v):
            return Cond(col, "in", v, neg)
        items = split_top(v[1:-1] if v.startswith("(") and v.endswith(")") else v)
        if any(RUNTIME.search(i) for i in items):
            return Cond(col, "in", "«" + v.replace("«", "").replace("»", "") + "»", neg)
        body = ",".join(i.strip('"') for i in items)
        return Cond(col, "in", "'{" + body.replace("'", "''") + "}'", neg)
    if op == "is":
        v = (sql_value or val).strip().strip("'").lower()
        word = {"null": "NULL", "true": "TRUE", "false": "FALSE", "unknown": "UNKNOWN", "not_null": "NOT NULL"}.get(v)
        if word is None:
            raise Untranslatable("is() with a value only known at run time")
        return Cond(col, "is", word, neg)
    if op in FTS:
        return Cond(col, op, sql_value if sql_value is not None else text_value(val), neg, lang=("'" + lang + "'") if lang else "")
    if op not in OPS:
        raise Untranslatable(f"filter operator {op}")
    v = sql_value if sql_value is not None else text_value(val)
    if op in ("cs", "cd", "ov") and v.startswith("'(") is False and v.startswith("'[") is False:
        pass
    return Cond(col, op, v, neg, quant=quant)


# ---- select -------------------------------------------------------------------------------------------------------

@dataclass
class Item:
    """One entry of a `select` string: a column (`name`, `alias:name`, `name::text`, `data->a`) or an embedded
    resource (`rel(...)`, `alias:rel!hint!inner(...)`, `...rel(...)` spread)."""
    name: str
    alias: str = ""
    cast: str = ""
    agg: str = ""
    embed: list | None = None
    hint: str = ""
    inner: bool = False
    spread: bool = False


def parse_select(text: str) -> list[Item]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text or text == "*":
        return [Item("*")]
    out = []
    for part in split_top(text):
        spread = part.startswith("...")
        part = part[3:] if spread else part
        m = re.match(r"^(?:([\w$]+)\s*:\s*)?([^():!]+?)((?:\s*!\s*[\w$]+)*)\s*\((.*)\)\s*$", part, re.S)
        if m and not re.match(r"^(count|sum|avg|min|max)$", m.group(2).strip()):
            hints = [h.strip() for h in m.group(3).split("!") if h.strip()]
            inner = "inner" in hints
            hint = next((h for h in hints if h not in ("inner", "left")), "")
            out.append(Item(m.group(2).strip(), alias=m.group(1) or "", embed=parse_select(m.group(4)), hint=hint, inner=inner,
                            spread=spread))
            continue
        alias = ""
        am = re.match(r"^([\w$]+)\s*:\s*(.+)$", part)
        if am and "::" not in part[:part.find(":") + 2]:
            alias, part = am.group(1), am.group(2).strip()
        agg = ""
        gm = re.match(r"^(.+?)\.(count|sum|avg|min|max)\(\)$", part)
        if gm:
            part, agg = gm.group(1), gm.group(2)
        elif part in ("count()", "count"):
            out.append(Item("*", alias=alias or "count", agg="count"))
            continue
        cast = ""
        cm = re.match(r"^(.+?)::([\w ]+)$", part)
        if cm:
            part, cast = cm.group(1), cm.group(2).strip()
        out.append(Item(part.strip(), alias=alias, cast=cast, agg=agg))
    return out


# ---- the schema the builder needs ---------------------------------------------------------------------------------

class Schema:
    """What the translation reads from the repository's SQL: foreign keys, primary keys, columns and functions
    (supabase_sql.SqlProject gives it). Names are bare table names in lower case."""

    def __init__(self, fks: list[dict] | None = None, pks: dict[str, list[str]] | None = None,
                 columns: dict[str, list[str]] | None = None, functions: dict[str, dict] | None = None,
                 schemas: dict[str, str] | None = None, max_rows: int | None = 1000):
        # db-max-rows: PostgREST caps every read at it (a LIMIT) and, when set, counts in a separate statement. Supabase
        # sets it (`[api] max_rows` of supabase/config.toml, 1000 by default)
        self.max_rows = max_rows
        self.fks = fks or []
        self.pks = pks or {}
        self.columns = columns or {}
        self.functions = functions or {}
        self.schemas = schemas or {}

    @staticmethod
    def bare(name: str) -> str:
        return name.replace('"', "").split(".")[-1].lower()

    def qualified(self, table: str) -> str:
        b = self.bare(table)
        if "." in table:
            return table
        return f"{self.schemas.get(b, 'public')}.{table}"

    def resolve(self, parent: str, name: str, hint: str = "") -> tuple[str, str, list, str, tuple | None] | None:
        """(child table, cardinality, pairs, basis, junction) of an embed written `name(...)` under `parent`, the way
        PostgREST finds it: a foreign key between the two tables; a foreign-key column of `parent` (`team:team_id(*)`
        embeds the table the column references); a junction table with foreign keys to both (many-to-many: junction is
        (junction table, [(junction column, parent column)], [(junction column, child column)])); last, a column named
        after the other table (no declared key)."""
        rel = self.relation(parent, name, hint, guess=False)
        if rel:
            return name, *rel, None
        p, n = self.bare(parent), self.bare(name)
        for fk in self.fks:
            if self.bare(fk["table"]) == p and fk["columns"] == [n]:
                child = fk["parent"]
                pcols = fk.get("parent_columns") or self.pks.get(self.bare(child)) or ["id"]
                return child, "one", list(zip(pcols, fk["columns"])), "foreign key", None
        juncs = []
        for a in self.fks:
            j = self.bare(a["table"])
            if self.bare(a["parent"]) != p or j in (p, n):
                continue
            for b in self.fks:
                if b is not a and self.bare(b["table"]) == j and self.bare(b["parent"]) == n:
                    pa = a.get("parent_columns") or self.pks.get(p) or ["id"]
                    pb = b.get("parent_columns") or self.pks.get(n) or ["id"]
                    juncs.append((j, a["table"], list(zip(a["columns"], pa)), list(zip(b["columns"], pb))))
        if hint:
            juncs = [x for x in juncs if x[0] == self.bare(hint)] or juncs
        if juncs:
            _j, jt, up, down = juncs[0]
            basis = "foreign key" + (" (one of several junction tables: the first)" if len({x[0] for x in juncs}) > 1 else "")
            return name, "many", [], basis, (jt, up, down)
        rel = self.relation(parent, name, hint)
        return (name, *rel, None) if rel else None

    def relation(self, parent: str, child: str, hint: str = "", guess: bool = True) -> tuple[str, list[tuple[str, str]], str] | None:
        """(cardinality, [(child column, parent column)], basis) between the table being read (`parent`) and the
        embedded one (`child`): `one` when parent holds the key (many-to-one), `many` when child does."""
        p, c = self.bare(parent), self.bare(child)
        cands = []
        for fk in self.fks:
            t, ref = self.bare(fk["table"]), self.bare(fk["parent"])
            pcols = fk.get("parent_columns") or self.pks.get(ref) or ["id"]
            if t == p and ref == c:        # parent.x -> child.id: to-one
                cands.append(("one", list(zip(pcols, fk["columns"])), fk))
            elif t == c and ref == p:      # child.x -> parent.id: to-many
                cands.append(("many", list(zip(fk["columns"], pcols)), fk))
        if hint:
            def named(fk: dict) -> set[str]:
                # the constraint's own name when the DDL gives one, else the name PostgreSQL gives it: <table>_<cols>_fkey
                t = self.bare(fk["table"])
                return {fk.get("name") or "", f"{t}_{'_'.join(fk['columns'])}_fkey", *fk["columns"]} - {""}
            hit = [x for x in cands if hint in named(x[2])]
            cands = hit or cands
        if len(cands) >= 1:
            card, pairs, fk = cands[0]
            if card == "one":       # pairs are (child col, parent col)
                return "one", pairs, "foreign key" + (" (one of several: the first)" if len(cands) > 1 else "")
            return "many", pairs, "foreign key" + (" (one of several: the first)" if len(cands) > 1 else "")
        # no declared key: a column named after the other table, only when that column exists
        pc, cc = self.columns.get(p), self.columns.get(c)
        if pc is None or cc is None or not guess:
            return None
        for name in (f"{c}_id", f"{c.rstrip('s')}_id", f"{c[:-3]}y_id" if c.endswith("ies") else ""):
            if name and name in pc and "id" in cc:
                return "one", [("id", name)], f"no foreign key in the migrations: joined on {p}.{name}"
        for name in (f"{p}_id", f"{p.rstrip('s')}_id", f"{p[:-3]}y_id" if p.endswith("ies") else ""):
            if name and name in cc and "id" in pc:
                return "many", [(name, "id")], f"no foreign key in the migrations: joined on {c}.{name}"
        return None


# ---- the request --------------------------------------------------------------------------------------------------

@dataclass
class Request:
    table: str = ""
    method: str = "select"           # select | insert | upsert | update | delete | rpc
    select: str | None = None        # None: no .select() call
    filters: list = field(default_factory=list)       # (embed path, Cond | Logic)
    order: list = field(default_factory=list)         # (embed path, column, asc, nulls_first | None)
    limits: dict = field(default_factory=dict)        # embed path -> (limit sql, offset sql)
    count: str = ""                  # exact | planned | estimated
    head: bool = False
    columns: list = field(default_factory=list)       # write columns
    values: list = field(default_factory=list)        # rows of SQL values (insert) or one row (update)
    on_conflict: list = field(default_factory=list)
    ignore_duplicates: bool = False
    default_to_null: bool = True
    args: list = field(default_factory=list)          # rpc (name, sql value)
    args_runtime: str = ""           # rpc arguments only known at run time
    single: bool = False
    body: str = "«body»"             # the written value when its keys are not in the source
    one_row: bool = False            # that value is one object (its declared type is not a list): one row
    notes: list = field(default_factory=list)
    level: int = 2                   # 2 high, 1 medium, 0 low

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        if note and note not in self.notes:
            self.notes.append(note)


class Builder:
    def __init__(self, req: Request, schema: Schema):
        self.r, self.s = req, schema

    def statements(self) -> list[tuple[str, str]]:
        """[(operation, sql)] PostgREST runs for the request."""
        r = self.r
        if r.method == "rpc":
            return [("rpc", self.rpc())]
        if r.method in ("insert", "upsert"):
            return [(r.method, self.insert())]
        if r.method == "update":
            return [("update", self.update())]
        if r.method == "delete":
            return [("delete", self.delete())]
        out = [("select", self.read((), r.table, parse_select(r.select if r.select is not None else "*"), None, 0))]
        lim = r.limits.get(())
        if r.count in ("exact", "estimated") and (lim is not None or self.s.max_rows):
            out.append(("count", self.count()))
        elif r.count == "planned":
            r.lower(r.level, "count: 'planned' reads the planner's estimate (EXPLAIN): no counting statement")
        if r.count and lim is None and not self.s.max_rows:
            r.lower(r.level, "count without a range: PostgREST counts the page itself (no separate count)")
        if r.head:
            r.lower(r.level, "head: true sends HEAD: the body is not aggregated, the read still runs")
        return out

    # -- reads ---------------------------------------------------------------------------------------------------
    def read(self, path: tuple, table: str, items: list[Item], rel: tuple | None, depth: int, alias: str = "",
             also_from: str = "") -> str:
        r = self.r
        full = self.s.qualified(table)
        tq = q(alias) if alias else qi(full)
        sels, joins, wheres = [], [], []
        for it in items:
            if it.embed is not None:
                sel, join = self.embed(path, table, tq, it, depth + 1)
                if sel:
                    sels.append(sel)
                joins.append(join)
                continue
            sels.append(self.select_item(tq, it))
        if not sels:
            sels = [f"{tq}.*"]
        wheres = [c.sql(tq) for p, c in r.filters if p == path]
        if rel is not None:
            wheres += rel
        sql = f"SELECT {', '.join(sels)} FROM {qi(full)}" + (f" AS {q(alias)}" if alias else "") + (f", {also_from}" if also_from else "")
        if joins:
            sql += " " + " ".join(joins)
        if wheres:
            sql += " WHERE " + " AND ".join(wheres)
        group = self.group(tq, items)
        if group:
            sql += " GROUP BY " + group
        orders = [o for o in r.order if o[0] == path]
        if orders:
            terms = []
            for _p, col, asc, nulls in orders:
                t = f"{field_sql(tq, col)} {'ASC' if asc else 'DESC'}"
                if nulls is not None:
                    t += " NULLS FIRST" if nulls else " NULLS LAST"
                terms.append(t)
            sql += " ORDER BY " + ", ".join(terms)
        lim = r.limits.get(path)
        if not path and self.s.max_rows and r.method == "select":
            cap = str(self.s.max_rows)
            if lim is None or lim[0] is None:
                lim = (cap, lim[1] if lim else None)
                r.lower(r.level, f"capped at max_rows {cap} (PostgREST's db-max-rows, Supabase's [api] max_rows)")
            elif re.fullmatch(r"\d+", lim[0]) and int(lim[0]) > int(cap):
                r.lower(r.level, f"capped at max_rows {cap} (the code asks for {lim[0]}; PostgREST's db-max-rows, Supabase's [api] max_rows)")
                lim = (cap, lim[1])
        if lim is not None:
            limit, offset = lim
            if limit is not None:
                sql += f" LIMIT {limit}"
            if offset not in (None, "0"):
                sql += f" OFFSET {offset}"
        return sql

    def select_item(self, tq: str, it: Item) -> str:
        if it.name == "*" and not it.agg:
            return f"{tq}.*"
        f = "*" if it.name == "*" else field_sql(tq, it.name)
        if it.cast and not it.agg:
            f = f"CAST({f} AS {it.cast})"
        if it.agg:
            f = f"{it.agg}({f})" + (f"::{it.cast}" if it.cast else "")
        name = it.alias or ("" if it.agg or "->" not in it.name else re.split(r"->>?", it.name)[-1])
        if it.agg and not it.alias:
            name = it.agg
        return f + (f" AS {q(name)}" if name else "")

    def group(self, tq: str, items: list[Item]) -> str:
        if not any(i.agg for i in items):
            return ""
        return ", ".join(field_sql(tq, i.name) if not i.alias else q(i.alias) for i in items if i.embed is None and not i.agg and i.name != "*")

    def embed(self, path: tuple, parent: str, parent_q: str, it: Item, depth: int) -> tuple[str, str]:
        r = self.r
        rel = self.s.resolve(parent, it.name, it.hint)
        if rel is None:
            raise Untranslatable(f"embedded resource {it.name}: no foreign key or key column between {Schema.bare(parent)} and {Schema.bare(it.name)} in the migrations")
        child, card, pairs, basis, junction = rel
        if basis != "foreign key":
            r.lower(1, basis)
        child_alias = f"{Schema.bare(child)}_{depth}"
        agg_alias = f"{Schema.bare(parent)}_{it.alias or it.name}_{depth}"
        conds = [f"{q(child_alias)}.{q(c)} = {parent_q}.{q(p)}" for c, p in pairs]
        also = ""
        if junction:    # many-to-many: the junction table joins in the embed's FROM (PostgREST's QueryBuilder)
            jt, up, down = junction
            jq = qi(self.s.qualified(jt))
            also = jq
            conds = [f"{jq}.{q(jc)} = {parent_q}.{q(pc)}" for jc, pc in up] + [f"{q(child_alias)}.{q(cc)} = {jq}.{q(jc)}" for jc, cc in down]
        sub_path = path + (it.alias or it.name,)
        # a filter written on the embed's name (`.eq('rel.col', v)`) is under its path; keep the name the code used
        for key in {it.name, it.alias} - {""}:
            if path + (key,) != sub_path:
                r.filters = [((sub_path if p == path + (key,) else p), c) for p, c in r.filters]
        sub = self.read(sub_path, child, it.embed or [Item("*")], conds, depth, alias=child_alias, also_from=also)
        kind = "INNER" if it.inner else "LEFT"
        if card == "one":
            join = f"{kind} JOIN LATERAL ( {sub} ) AS {q(agg_alias)} ON TRUE"
            if it.spread:
                return ", ".join(f"{q(agg_alias)}.{q(i.alias or i.name)}" for i in (it.embed or []) if i.embed is None) or "", join
            return f"row_to_json({q(agg_alias)}.*)::jsonb AS {q(it.alias or it.name)}", join
        join = (f"{kind} JOIN LATERAL ( SELECT json_agg({q(agg_alias)})::jsonb AS {q(agg_alias)} FROM ( {sub} ) AS {q(agg_alias)} ) "
                f"AS {q(agg_alias)} ON " + (f"{q(agg_alias)} IS NOT NULL" if it.inner else "TRUE"))
        return f"COALESCE( {q(agg_alias)}.{q(agg_alias)}, '[]') AS {q(it.alias or it.name)}", join

    def count(self) -> str:
        r = self.r
        full = self.s.qualified(r.table)
        tq = qi(full)
        wheres = [c.sql(tq) for p, c in r.filters if p == ()]
        # an !inner embed limits the rows counted: PostgREST writes it as EXISTS (the embed's own count query)
        for it in parse_select(r.select or "*"):
            if it.embed is not None and it.inner:
                rel = self.s.resolve(r.table, it.name, it.hint)
                if rel:
                    child, _card, pairs, _basis, junction = rel
                    ca = f"{Schema.bare(child)}_1"
                    conds = [f"{q(ca)}.{q(c)} = {tq}.{q(p)}" for c, p in pairs]
                    also = ""
                    if junction:
                        jq = qi(self.s.qualified(junction[0]))
                        also = f", {jq}"
                        conds = [f"{jq}.{q(jc)} = {tq}.{q(pc)}" for jc, pc in junction[1]] + [f"{q(ca)}.{q(cc)} = {jq}.{q(jc)}" for jc, cc in junction[2]]
                    conds += [c.sql(q(ca)) for p, c in r.filters if p == ((it.alias or it.name),)]
                    wheres.append(f"EXISTS (SELECT 1 FROM {qi(self.s.qualified(child))} AS {q(ca)}{also} WHERE {' AND '.join(conds)} )")
        sql = f"SELECT count(*) FROM {tq}" + (" WHERE " + " AND ".join(wheres) if wheres else "")
        if r.count == "estimated":
            r.lower(r.level, "count: 'estimated' counts exactly up to db-max-rows, then reads the planner's estimate")
        return sql

    # -- writes --------------------------------------------------------------------------------------------------
    def returning(self) -> str:
        r = self.r
        if r.select is None:
            return "RETURNING 1"
        items = parse_select(r.select)
        if any(i.embed is not None for i in items):
            r.lower(1, "the embedded resources of a write's select are read after the write (not written here)")
        cols = [i for i in items if i.embed is None]
        if not cols or any(i.name == "*" for i in cols):
            return f"RETURNING {qi(self.s.qualified(r.table))}.*"
        return "RETURNING " + ", ".join(field_sql(qi(self.s.qualified(r.table)), i.name) for i in cols)

    def insert(self) -> str:
        r = self.r
        full = qi(self.s.qualified(r.table))
        if not r.columns:
            cols = self.s.columns.get(Schema.bare(r.table))
            if not cols:
                raise Untranslatable("insert values only known at run time and the table is not in the migrations")
            # the body's keys are not in the source: PostgREST's own form, every column of the table from the JSON body
            r.lower(1, "written columns only known at run time: every column read from the JSON body")
            sql = f"INSERT INTO {full} SELECT * FROM json_populate_record{'' if r.one_row else 'set'}(NULL::{full}, {r.body})"
            r.columns = cols if r.method == "upsert" else []
        else:
            rows = r.values or [[f"«{c}»" for c in r.columns]]
            vals = ", ".join("(" + ", ".join(row) + ")" for row in rows)
            sql = f"INSERT INTO {full} ({', '.join(q(c) for c in r.columns)}) VALUES {vals}"
        if r.method == "upsert":
            target = r.on_conflict or self.s.pks.get(Schema.bare(r.table)) or []
            if not target:
                r.lower(1, "upsert target: the table's primary key is not in the migrations")
                target = ["«primary key»"]
            if r.ignore_duplicates:
                sql += f" ON CONFLICT({', '.join(q(c) for c in target)}) DO NOTHING"
            else:
                sql += f" ON CONFLICT({', '.join(q(c) for c in target)}) DO UPDATE SET " + \
                       ", ".join(f"{q(c)} = EXCLUDED.{q(c)}" for c in r.columns)
        return sql + " " + self.returning()

    def update(self) -> str:
        r = self.r
        full = qi(self.s.qualified(r.table))
        if not r.columns:
            # the body's keys are not in the source: the rows it changes are known, the columns it sets are not
            r.lower(1, "written columns only known at run time")
            sets = "«columns of the body» = «body»"
        else:
            row = r.values[0] if r.values else [f"«{c}»" for c in r.columns]
            sets = ", ".join(f"{q(c)} = {v}" for c, v in zip(r.columns, row))
        wheres = [c.sql(full) for p, c in r.filters if p == ()]
        return f"UPDATE {full} SET {sets}" + (" WHERE " + " AND ".join(wheres) if wheres else "") + " " + self.returning()

    def delete(self) -> str:
        r = self.r
        full = qi(self.s.qualified(r.table))
        wheres = [c.sql(full) for p, c in r.filters if p == ()]
        return f"DELETE FROM {full}" + (" WHERE " + " AND ".join(wheres) if wheres else "") + " " + self.returning()

    # -- rpc -----------------------------------------------------------------------------------------------------
    def rpc(self) -> str:
        r = self.r
        fn = self.s.functions.get(Schema.bare(r.table))
        name = qi(fn["name"] if fn else r.table)
        if r.args_runtime:
            if fn and fn.get("args"):
                args = ", ".join(f"{q(a)} := «{a}»" for a, _t in fn["args"])
            else:
                raise Untranslatable("rpc arguments only known at run time and the function is not in the migrations")
        else:
            args = ", ".join(f"{q(a)} := {v}" for a, v in r.args)
        if fn is None:
            r.lower(1, "function not defined in the repository's SQL")
        scalar = bool(fn) and not fn.get("returns_table")
        if scalar:
            sql = f"SELECT pgrst_call.pgrst_scalar FROM (SELECT {name}({args}) pgrst_scalar) pgrst_call"
        else:
            tq = "pgrst_call"
            wheres = [c.sql(tq) for p, c in r.filters if p == ()]
            items = [i for i in parse_select(r.select or "*") if i.embed is None]
            cols = ", ".join(self.select_item(tq, i) for i in items) if items else "pgrst_call.*"
            sql = f"SELECT {cols} FROM {name}({args}) pgrst_call" + (" WHERE " + " AND ".join(wheres) if wheres else "")
            orders = [o for o in r.order if o[0] == ()]
            if orders:
                sql += " ORDER BY " + ", ".join(f"{field_sql(tq, c)} {'ASC' if a else 'DESC'}" for _p, c, a, _n in orders)
            lim = r.limits.get(())
            if lim and lim[0] is not None:
                sql += f" LIMIT {lim[0]}" + (f" OFFSET {lim[1]}" if lim[1] not in (None, "0") else "")
        return sql


def translate(req: Request, schema: Schema) -> list[tuple[str, str]]:
    return Builder(req, schema).statements()


def range_limit(lo: str, hi: str) -> tuple[str, str]:
    """`.range(from, to)` (inclusive) as (LIMIT, OFFSET)."""
    if re.fullmatch(r"-?\d+", lo) and re.fullmatch(r"-?\d+", hi):
        return str(int(hi) - int(lo) + 1), lo
    if lo == "0":
        return f"«{hi} + 1»", "0"
    off = lo if re.fullmatch(r"\d+", lo) else f"«{lo}»"
    return f"«{hi} - {lo} + 1»".replace("««", "«").replace("»»", "»"), off


def clean_marker(text: str) -> str:
    """A run-time part nested in another: one marker."""
    if text.count("«") <= 1:
        return text
    return "«" + text.replace("«", "").replace("»", "") + "»"
