"""The parsed-statement side of the scenarios (scenarios.py): what a statement's filters do to each table it reads, and
the rewrites that rules can write mechanically. No text matching on SQL: every rule here reads the statement parsed by
sqlglot (text matching on SQL was not useful).

A statement is any text CodeCop knows: SQL in code (run-time parts « » become identifiers the parser accepts and are
remembered), ORM-translated SQL, and the server's normalized text of a pulled shape (every value already `?`).

`TableInfo` is what the rules need of a table: its columns and types, sorting key, partition key, time columns of either
key, rows, real bytes per row of each column, skip indexes, projections, and the materialized views fed from it. From
the real catalog when a pull exists, else from the inventory's table definitions (no sizes, no rows).
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .sqlinfo import to_parsable

TIME_TYPE = re.compile(r"\b(?:Date|DateTime|DateTime64|Date32|timestamp|timestamptz|date|datetime)\b", re.I)
HEAVY_NAME = re.compile(r"payload|body|content|message|json|html|input|output|propert|attribute|metadata|raw|response|request|"
                        r"argument|stacktrace|blob|document|prompt|completion|^events$|^data$", re.I)
ID_NAME = re.compile(r"(?:_?id|Id|_ids|_?hash|_at|_time|_ts|_type|_kind|_name|_key)$")      # an identifier or a label, never a payload
WORD = re.compile(r"[A-Za-z_]\w*")
COMPARE = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between, exp.Like, exp.ILike, exp.NullSafeEQ)
AGG_NAMES = {"count", "sum", "avg", "min", "max", "any", "anylast", "argmax", "argmin", "grouparray", "groupuniqarray", "uniq",
             "uniqexact", "uniqcombined", "quantile", "quantiles", "countif", "sumif", "avgif", "maxif", "minif", "topk", "median"}
HEAVY_AGG = {"argmax", "argmin", "any", "anylast", "grouparray", "groupuniqarray", "max", "min", "anyheavy", "argmaxif", "argminif"}


def dialect_of(engine: str) -> str:
    return {"clickhouse": "clickhouse", "postgres": "postgres", "mysql": "mysql", "sqlite": "sqlite"}.get(engine or "", "clickhouse")


@dataclass
class Parsed:
    tree: exp.Expression | None
    text: str
    holes: list[str] = field(default_factory=list)     # run-time parts, as `__qpN__` identifiers in the tree
    error: str = ""
    dropped: bool = False       # a run-time part that stood where a clause would was left out to parse the rest
    cut: list[str] = field(default_factory=list)       # the run-time parts left out, as discover wrote them

    @property
    def only_optional_cut(self) -> bool:
        """Every part left out is an optional clause («if(c): ...», «or: ...»): the statement as parsed is the one sent
        when none of them applies."""
        return bool(self.cut) and all(h.startswith(("«if(", "«or:")) for h in self.cut)

    @property
    def ok(self) -> bool:
        return self.tree is not None


OPERATOR_WORDS = {"AND", "OR", "ON", "WHERE", "PREWHERE", "HAVING", "BY", "IN", "NOT", "SELECT", "LIMIT", "OFFSET", "THEN", "ELSE",
                  "WHEN", "CASE", "BETWEEN", "LIKE", "ILIKE", "IS", "INTERVAL", "AS", "FROM", "JOIN", "WITH", "SETTINGS"}


def parse(sql: str, engine: str) -> Parsed:
    """The statement parsed for its engine. A run-time part («expr» from discover) becomes an identifier `__qpN__`; a
    normalized `?..` (a list the server collapsed) becomes one `?`."""
    text = re.sub(r"\?\s*\.\.", "?", sql or "")
    parsable, holes = to_parsable(text)
    # A run-time part that stands where a whole clause would (`FROM t «optional join» WHERE`) is not an identifier: the
    # second attempt drops the parts that stand alone between two words that are not operators. A part inside a
    # filter (`AND «filters»`) stays, so a rule still sees that the filter has a run-time part.
    attempts = [parsable]
    def drop(m: re.Match) -> str:
        before = re.search(r"(\S+)\s*$", parsable[:m.start()])
        word = (before.group(1) if before else "").upper()
        return m.group(0) if word in OPERATOR_WORDS or word[-1:] in ("=", "<", ">", "(", ",") else " "

    alone = re.sub(r"(?<=\s)__qp\d+__(?=\s|$)", drop, parsable)
    if alone != parsable:
        attempts.append(alone)
    # a conditional part («if(c): AND x = :x», «or: ...») is a whole optional clause: the statement stands without it
    optional = [i for i, h in enumerate(holes) if h.startswith(("«if(", "«or:"))]
    if optional:
        cut = re.sub(r"__qp(?:%s)__,?" % "|".join(map(str, optional)), " ", parsable)
        attempts += [cut, re.sub(r"(?<=\s)__qp\d+__(?=\s|$)", drop, cut)]
    error = ""
    for n, attempt in enumerate(attempts):
        try:
            trees = sqlglot.parse(attempt, read=dialect_of(engine))
        except Exception as e:      # any parser error: the statement is counted as unparsed, never matched by text instead
            error = str(e)[:200]
            continue
        tree = next((t for t in trees if t is not None), None)
        if tree is None or isinstance(tree, exp.Command):
            error = "not a statement the parser reads"
            continue
        cut = [h for i, h in enumerate(holes) if f"__qp{i}__" not in attempt] if n > 0 else []
        return Parsed(tree, sql, holes, dropped=n > 0, cut=cut)
    return Parsed(None, sql, holes, error)


def render(tree: exp.Expression, engine: str) -> str:
    return tree.sql(dialect=dialect_of(engine))


# ---- tables ------------------------------------------------------------------------------------------------------

@dataclass
class TableInfo:
    name: str
    engine: str = ""                  # the table engine (ReplacingMergeTree, ...)
    columns: dict[str, str] = field(default_factory=dict)       # name -> type
    sorting_key: list[str] = field(default_factory=list)        # bare columns of the ORDER BY, in order ([] for an expression key)
    sorting_expr: str = ""
    partition_expr: str = ""
    partition_cols: list[str] = field(default_factory=list)
    rows: int | None = None
    row_bytes: dict[str, float] = field(default_factory=dict)   # column -> real mean uncompressed bytes per row (catalog)
    skip_indexes: list[dict] = field(default_factory=list)
    projections: list[dict] = field(default_factory=list)
    feeds: list[str] = field(default_factory=list)              # materialized views that read this table
    create_sql: str = ""
    source: str = ""                  # real catalog | inventory

    @property
    def key_cols(self) -> set[str]:
        return {c for c in self.sorting_key} | {w for w in WORD.findall(self.sorting_expr) if w in self.columns}

    @property
    def time_cols(self) -> list[str]:
        """Date or time columns that are in the partition key or the sorting key: a read with no bound on them reads
        every partition (or the whole key range)."""
        out = []
        for c in list(self.partition_cols) + sorted(self.key_cols):
            if c in self.columns and TIME_TYPE.search(self.columns[c] or "") and c not in out:
                out.append(c)
        return out

    @property
    def deduplicating(self) -> bool:
        return bool(re.search(r"(Replacing|Collapsing|VersionedCollapsing|Coalescing|Aggregating|Summing)MergeTree", self.engine or "", re.I))

    table_row_bytes: float | None = None     # real uncompressed bytes per row of the whole table (catalog)

    def wide(self, column: str, min_bytes: float) -> tuple[bool, str]:
        """Whether a column is heavy: by its real bytes per row when the catalog has them; else, when the whole row is
        narrower than `min_bytes`, no column is; else by its type (JSON, Map, Object, an array of strings) or a String
        whose name says payload (body, content, payload, json, ...)."""
        if column in self.row_bytes and self.row_bytes[column] > 0:
            return self.row_bytes[column] >= min_bytes, "measured"
        if self.table_row_bytes is not None and self.table_row_bytes < min_bytes:
            return False, "measured"
        t = self.columns.get(column, "")
        if not t or re.search(r"LowCardinality|FixedString|UUID", t):
            return False, "by_type"
        if re.search(r"\b(?:JSON|Object|Map|jsonb?)\b|Array\((?:Nullable\()?String", t, re.I):
            return True, "by_type"
        return bool(re.search(r"\bString\b|\btext\b|bytea", t, re.I) and HEAVY_NAME.search(column) and not ID_NAME.search(column)), "by_type"


def _key_columns(expr: str, columns: dict[str, str]) -> list[str]:
    from .access import key_parts
    parts = key_parts(expr or "")
    out = []
    for p in parts:
        p = p.strip().strip("`\"")
        if re.fullmatch(r"\w+", p):
            out.append(p)
        else:
            return out          # an expression ends the usable bare prefix
    return out


def tables_from_catalog(facts, engine: str) -> dict[str, TableInfo]:
    out: dict[str, TableInfo] = {}
    for name, t in (facts.tables(engine) if facts else {}).items():
        cols = {c["name"]: c.get("type", "") for c in t.get("columns") or []}
        rows = int(t.get("rows") or 0)
        sizes = {c["name"]: int(c.get("uncompressed_bytes") or 0) / rows for c in t.get("columns") or [] if rows and c.get("uncompressed_bytes")}
        pk = t.get("partition_key") or ""
        out[name] = TableInfo(table_row_bytes=(int(t.get("uncompressed_bytes") or 0) / rows) if rows and t.get("uncompressed_bytes") else None,name=name, engine=t.get("engine", ""), columns=cols, sorting_key=_key_columns(t.get("sorting_key") or "", cols),
                              sorting_expr=t.get("sorting_key") or "", partition_expr=pk,
                              partition_cols=[w for w in WORD.findall(pk) if w in cols], rows=rows if t.get("rows") is not None else None,
                              row_bytes=sizes, skip_indexes=list(t.get("skip_indexes") or []), projections=list(t.get("projections") or []),
                              feeds=list(t.get("feeds") or []), create_sql=t.get("create_sql") or "", source="real catalog")
    return out


def tables_from_inventory(inventory: dict) -> dict[str, TableInfo]:
    out: dict[str, TableInfo] = {}
    for t in (inventory or {}).get("tables") or []:
        if t.get("test_only"):
            continue
        name = str(t.get("name") or "").split(".")[-1].strip("`\"")
        if not name:
            continue
        cols = {c["name"]: c.get("type", "") for c in t.get("columns") or [] if isinstance(c, dict) and c.get("name")}
        pk = t.get("partition_by") or ""
        info = TableInfo(name=name, engine=t.get("engine", ""), columns=cols, sorting_key=_key_columns(t.get("order_by") or "", cols),
                         sorting_expr=t.get("order_by") or t.get("primary_key") or "", partition_expr=pk,
                         partition_cols=[w for w in WORD.findall(pk) if w in cols], source="inventory")
        seen = out.get(name)
        if seen is None or (not seen.sorting_expr and info.sorting_expr) or len(info.columns) > len(seen.columns):
            out[name] = info
    return out


# ---- what a SELECT reads -------------------------------------------------------------------------------------------

@dataclass
class Read:
    """One table read by one SELECT: where it is, under which alias, with FINAL or not."""
    select: exp.Select
    table: str
    alias: str
    final: bool
    node: exp.Expression        # the Table node
    joined: bool                # read on the right side of a JOIN
    join: exp.Join | None = None


def _table_of(source) -> tuple[exp.Table | None, bool]:
    if isinstance(source, exp.Final):
        return (source.this if isinstance(source.this, exp.Table) else None), True
    if isinstance(source, exp.Table):
        return source, bool(source.args.get("final"))
    return None, False


def cte_reads(tree: exp.Expression) -> list[Read]:
    """Reads of a CTE that is itself a read of one table (`traces_final AS (SELECT ... FROM traces FINAL WHERE ...)`):
    as reads of that table, so a column carried through the CTE is the table's column."""
    base = {}
    for c in tree.find_all(exp.CTE):
        sel = c.this if isinstance(c.this, exp.Select) else None
        if sel is None or sel.args.get("joins"):
            continue
        src = sel.args.get("from") or sel.args.get("from_")
        t, final = _table_of(src.this) if src is not None else (None, False)
        if t is not None and t.name:
            base[c.alias_or_name.lower()] = (t.name, final)
    out = []
    for sel in tree.find_all(exp.Select):
        src = sel.args.get("from") or sel.args.get("from_")
        if src is None:
            continue
        t, _ = _table_of(src.this)
        if t is not None and t.name.lower() in base and not sel.args.get("joins"):
            name, final = base[t.name.lower()]
            out.append(Read(sel, name, t.alias_or_name, final, t, False))
    return out


def reads(tree: exp.Expression) -> list[Read]:
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out = []
    for sel in tree.find_all(exp.Select):
        src = sel.args.get("from") or sel.args.get("from_")
        if src is not None:
            t, final = _table_of(src.this)
            if t is not None and t.name and t.name.lower() not in ctes:
                out.append(Read(sel, t.name, t.alias_or_name, final, t, False))
        for j in sel.args.get("joins") or []:
            t, final = _table_of(j.this)
            if t is not None and t.name and t.name.lower() not in ctes:
                out.append(Read(sel, t.name, t.alias_or_name, final, t, True, j))
    return out


def conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    if isinstance(node, (exp.Where, exp.PreWhere, exp.Having)):
        node = node.this
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return conjuncts(node.this) + conjuncts(node.expression)
    return [node]


def _own(node: exp.Expression, sel: exp.Select) -> bool:
    return node.find_ancestor(exp.Select) is sel


def column_of(col: exp.Column, rd: Read, info: TableInfo | None, single: bool) -> tuple[str | None, str | None]:
    """(column of `rd.table` this Column names, sub path) or (None, None). `a.b` is the column b of alias a, or (on
    ClickHouse) the JSON/tuple subcolumn b of column a; an unqualified name belongs to the table when it is a column of it
    (or when the SELECT reads one table and its columns are not known)."""
    q = col.table
    name = col.name
    cols = info.columns if info else {}
    if q:
        if q.lower() in (rd.alias.lower(), rd.table.lower()):
            return name, None
        if cols and q in cols and not single:
            return q, name
        if cols and q in cols:
            return q, name
        return None, None
    if not cols:
        return (name, None) if single else (None, None)
    return (name, None) if name in cols else (None, None)


def filter_nodes(rd: Read) -> list[tuple[str, exp.Expression]]:
    """The predicates that decide which rows of this read are kept: (clause, conjunct) of its SELECT's PREWHERE and
    WHERE, and the ON of its own JOIN."""
    out = []
    for clause in ("prewhere", "where"):
        for c in conjuncts(rd.select.args.get(clause)):
            out.append((clause, c))
    if rd.join is not None and rd.join.args.get("on") is not None:
        out += [("on", c) for c in conjuncts(rd.join.args["on"])]
    return out


def columns_in(node: exp.Expression, rd: Read, info: TableInfo | None, single: bool) -> set[str]:
    out = set()
    for col in node.find_all(exp.Column):
        name, _ = column_of(col, rd, info, single)
        if name:
            out.add(name)
    return out


def fname(node: exp.Expression, engine: str) -> str:
    """A function's name as the engine writes it, lower case: `tostring`, `cast`, `lower`, `jsonextractstring`."""
    if isinstance(node, exp.Anonymous):
        return str(node.this).lower()
    if isinstance(node, exp.Cast):
        return "cast"
    try:
        text = node.sql(dialect=dialect_of(engine))
    except Exception:
        return node.key.lower()
    m = re.match(r"\s*([A-Za-z_]\w*)\s*\(", text)
    return m.group(1).lower() if m else node.key.lower()


def _strip(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def has_hole(node: exp.Expression | None) -> bool:
    if node is None:
        return False
    return any(re.fullmatch(r"__qp\d+__", i.name or "") for i in node.find_all(exp.Identifier)) or \
        any(re.fullmatch(r"__qp\d+__", c.name or "") for c in node.find_all(exp.Column))


# ---- rule checks on one read -------------------------------------------------------------------------------------

@dataclass
class Wrapped:
    column: str
    functions: list[str]        # outermost first
    clause: str
    unwrap: bool                # the rule can remove the wrapper with the same rows
    why: str


IDENTITY_ON = {"tostring": re.compile(r"^(?:LowCardinality\()?(?:Nullable\()?String\)?\)?$"),
               "assumenotnull": re.compile(r"^(?!Nullable)"), "identity": re.compile(r".*")}


def _side_parts(cmp: exp.Expression) -> list[exp.Expression]:
    if isinstance(cmp, exp.Between):
        return [cmp.this]
    if isinstance(cmp, exp.In):
        return [cmp.this]
    return [cmp.this, cmp.expression]


def _chain(node: exp.Expression, engine: str) -> tuple[list[str], exp.Column | None]:
    """f(g(col)): (['f', 'g'], col) when the expression is a chain of functions over exactly one column (other
    arguments being values), else ([], None)."""
    names: list[str] = []
    node = _strip(node)
    while not isinstance(node, exp.Column):
        cols = list(node.find_all(exp.Column))
        if len(cols) != 1 or isinstance(node, (exp.Select, exp.Subquery, exp.Bracket, exp.Dot)) or node.find(exp.Select):
            return [], None
        if not isinstance(node, (exp.Func, exp.Cast)):
            return [], None
        names.append(fname(node, engine))
        inner = next((a for a in node.iter_expressions() if a.find(exp.Column) is not None), None)
        if inner is None:
            return [], None
        node = _strip(inner)
    return names, node


CLOCK = {"now", "now64", "today", "yesterday", "current_timestamp", "current_date", "currentdate", "currenttimestamp"}


def is_supplied(node: exp.Expression) -> bool:
    """A value the caller supplies at run time: a parameter, a `?` of the server's normalized text, a run-time part, or
    the clock."""
    if node.find(exp.Placeholder, exp.Parameter) is not None:
        return True
    if any(re.fullmatch(r"__qp\d+__|__p_\w+__", i.name or "") for i in node.find_all(exp.Identifier)):
        return True
    for f in node.find_all(exp.Func):
        if fname(f, "clickhouse") in CLOCK or isinstance(f, (exp.CurrentTimestamp, exp.CurrentDate)):
            return True
    return False


def wrapped_key_filters(rd: Read, info: TableInfo, engine: str, safe: set[str], single: bool, needs_parameter: bool = True) -> list[Wrapped]:
    """Comparisons where a sorting-key or partition-key column of the table is inside a function the engine's key
    analysis does not see through, compared with something that is not a column of the table."""
    out = []
    keyed = info.key_cols | set(info.partition_cols)
    for clause, c in filter_nodes(rd):
        c = _strip(c)
        if not isinstance(c, COMPARE) or not _own(c, rd.select):
            continue
        sides = _side_parts(c)
        for side in sides:
            names, col = _chain(side, engine)
            if not names or col is None:
                continue
            name, sub = column_of(col, rd, info, single)
            if not name or sub or name not in keyed:
                continue
            others = [s for s in sides if s is not side] + list(c.args.get("expressions") or []) + \
                [x for x in (c.args.get("low"), c.args.get("high"), c.args.get("query")) if x is not None]
            if any(columns_in(o, rd, info, single) for o in others):
                continue        # a join condition between two columns: not a value comparison
            if all(n in safe for n in names):
                continue
            if needs_parameter and not any(is_supplied(o) for o in others):
                continue        # `length(key) = 64`: a constant check, not a lookup of a value the caller supplies
            ctype = info.columns.get(name, "")
            unwrap = len(names) == 1 and names[0] in IDENTITY_ON and bool(IDENTITY_ON[names[0]].search(ctype or ""))
            out.append(Wrapped(name, names, clause, unwrap, "identity on the column's type" if unwrap else "changes the value"))
    return out


@dataclass
class Lookup:
    path: str
    column: str             # the typed column of the same name
    in_key: bool
    clause: str


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def map_lookup_filters(rd: Read, info: TableInfo, engine: str, single: bool, require_key: bool) -> list[Lookup]:
    """A map, JSON or subcolumn lookup compared with a value where the table has a typed column of the same name."""
    out = []
    by_norm = {_norm(c): c for c in info.columns}
    keyed = info.key_cols | set(info.partition_cols) | {str(i.get("expr") or "") for i in info.skip_indexes}
    for clause, c in filter_nodes(rd):
        c = _strip(c)
        if not isinstance(c, COMPARE):
            continue
        for side in _side_parts(c):
            side = _strip(side)
            while isinstance(side, (exp.Cast, exp.TryCast)):
                side = _strip(side.this)
            key = None
            if isinstance(side, exp.Bracket) and isinstance(side.this, exp.Column) and side.expressions:
                lit = side.expressions[0]
                if isinstance(lit, exp.Literal) and lit.is_string:
                    key = lit.this
            elif isinstance(side, (exp.JSONExtract, exp.JSONExtractScalar)):
                path = side.expression
                if isinstance(path, exp.JSONPath):
                    keys = [p.this for p in path.expressions if isinstance(p, exp.JSONPathKey)]
                    key = keys[-1] if keys else None
                elif isinstance(path, exp.Literal):
                    key = str(path.this)
            elif isinstance(side, exp.Anonymous) and str(side.this).lower().startswith("jsonextract"):
                args = side.expressions
                if len(args) >= 2 and isinstance(args[-1], exp.Literal) and args[-1].is_string:
                    key = args[-1].this
            elif isinstance(side, exp.Column) and side.table and info.columns and side.table in info.columns:
                key = side.name         # a JSON subcolumn: payload.tenant_id
            if not key:
                continue
            hit = by_norm.get(_norm(key)) or by_norm.get(_norm(str(key).split(".")[-1]))
            if not hit:
                continue
            in_key = hit in keyed
            if require_key and not in_key:
                continue
            out.append(Lookup(str(key), hit, in_key, clause))
    return out


def _pinned(rd: Read, info: TableInfo, single: bool) -> set[str]:
    """Columns of the table this read compares with  or IN (outside OR and NOT)."""
    out = set()
    for _, c in filter_nodes(rd):
        c = _strip(c)
        if isinstance(c, (exp.EQ, exp.In)) and isinstance(_strip(c.this), exp.Column):
            name, sub = column_of(_strip(c.this), rd, info, single)
            if name and not sub:
                out.add(name)
    return out


SCOPE_TAILS = ("id", "ids", "name", "key", "uuid", "slug", "url", "baseurl", "code")


def _is_scope(column: str, scope: list[str]) -> bool:
    n = re.sub(r"[^a-z0-9]", "", column.lower())
    return any(n == w or (n.startswith(w) and n[len(w):] in SCOPE_TAILS) or n.endswith(w + "id") for w in scope)


def time_bound(rd: Read, info: TableInfo, single: bool, scope: list[str] = ()) -> tuple[bool, list[str]]:
    """(bounded, time columns): whether this read bounds the table's time where that matters: a time column of the
    partition key (no bound opens every partition), or a time column of the sorting key that comes right after the
    columns the read pins with equality (no bound reads the whole range under that prefix). A lookup whose equality
    prefix runs past the time column, or where the time column sits deeper in the key, is bounded by the key."""
    tcols = info.time_cols
    if not tcols:
        return True, []
    for _, c in filter_nodes(rd):
        if columns_in(c, rd, info, single) & set(tcols):
            return True, tcols
    part = [c for c in tcols if c in info.partition_cols]
    pinned = _pinned(rd, info, single)
    from .access import key_parts
    parts = [[w for w in WORD.findall(p) if w in info.columns] for p in key_parts(info.sorting_expr or "")]
    nxt = next((cols for cols in parts if cols and not set(cols) <= pinned), [])
    # the range under the pinned prefix is large only when the prefix is a scope (a tenant, a project), not one entity
    scoped = all(_is_scope(c, scope) for c in pinned & {c for cols in parts for c in cols})
    matters = part + ([c for c in nxt if c in tcols and c not in part] if scoped else [])
    return (not matters), matters


def dynamic_filter(rd: Read) -> bool:
    """A run-time part in this read's filters (or in the place of its WHERE): the bound may be in it."""
    for clause in ("where", "prewhere", "having"):
        if has_hole(rd.select.args.get(clause)):
            return True
    if rd.join is not None and has_hole(rd.join.args.get("on")):
        return True
    return False


def selected_columns(sel: exp.Select, rd: Read, info: TableInfo | None, single: bool) -> tuple[set[str], bool]:
    """Columns of the table the SELECT list names, and whether it selects `*`."""
    cols, star = set(), False
    for e_ in sel.expressions:
        if isinstance(e_, exp.Star) or (isinstance(e_, exp.Column) and isinstance(e_.this, exp.Star)):
            star = True
        cols |= columns_in(e_, rd, info, single)
    return cols, star


def is_aggregate(sel: exp.Select, engine: str) -> bool:
    if sel.args.get("group"):
        return True
    for e_ in sel.expressions:
        for f in e_.find_all(exp.AggFunc, exp.Anonymous):
            if f.find_ancestor(exp.Select) is sel and fname(f, engine) in AGG_NAMES and f.find_ancestor(exp.Window) is None:
                return True
    return False


def limit_of(sel: exp.Select) -> exp.Expression | None:
    lim = sel.args.get("limit")
    if lim is None or isinstance(lim, exp.Fetch):
        return lim
    return lim.expression if isinstance(lim, exp.Limit) else None


def real_limit(sel: exp.Select) -> bool:
    """A page: a LIMIT that is not the literal 1, or an OFFSET."""
    lim = limit_of(sel)
    if sel.args.get("offset") is not None:
        return True
    if lim is None:
        return False
    return not (isinstance(lim, exp.Literal) and str(lim.this) == "1")


def heavy_in_aggregate(sel: exp.Select, rd: Read, info: TableInfo, engine: str, min_bytes: float, single: bool) -> list[str]:
    out = []
    for e_ in sel.expressions:
        for f in e_.find_all(exp.AggFunc, exp.Anonymous, exp.Max, exp.Min):
            if fname(f, engine) not in HEAVY_AGG:
                continue
            for col in f.find_all(exp.Column):
                name, _ = column_of(col, rd, info, single)
                if name and info.wide(name, min_bytes)[0] and name not in out:
                    out.append(name)
    return out


def count_only(sel: exp.Select, engine: str) -> bool:
    """SELECT count(...) [AS x] and nothing else: one count, no GROUP BY (several counts are a statistics query, not
    the total of a page)."""
    if sel.args.get("group") or len(sel.expressions) != 1:
        return False
    for e_ in sel.expressions:
        e_ = e_.this if isinstance(e_, exp.Alias) else e_
        if not (isinstance(e_, exp.Count) or (isinstance(e_, exp.Anonymous) and str(e_.this).lower() in ("count", "countdistinct"))):
            return False
    return True


def where_columns(sel: exp.Select) -> set[str]:
    out = set()
    for clause in ("where", "prewhere"):
        node = sel.args.get(clause)
        if node is not None:
            out |= {c.name for c in node.find_all(exp.Column) if c.find_ancestor(exp.Select) is sel}
    return out


def outer_select(tree: exp.Expression) -> exp.Select | None:
    t = tree
    if isinstance(t, exp.Select):
        return t
    if isinstance(t, (exp.Union,)):
        return None
    return t.find(exp.Select)


# ---- mechanical rewrites -------------------------------------------------------------------------------------------

def _and(parts: list[exp.Expression]) -> exp.Expression | None:
    if not parts:
        return None
    out = parts[0]
    for p in parts[1:]:
        out = exp.And(this=out, expression=p)
    return out


def _key_conjuncts(rd: Read, info: TableInfo, single: bool, allowed: set[str]) -> tuple[list[exp.Expression], list[exp.Expression]]:
    """The WHERE conjuncts of a read that name only `allowed` columns of its table (and values), and the rest."""
    keys, rest = [], []
    for c in conjuncts(rd.select.args.get("where")):
        cols = columns_in(c, rd, info, single)
        others = {x.name for x in c.find_all(exp.Column)} - cols
        if cols and cols <= allowed and not others and c.find(exp.Select) is None and not has_hole(c):
            keys.append(c)
        else:
            rest.append(c)
    return keys, rest


def _locate(tree: exp.Expression, table: str) -> list[Read]:
    return [r for r in reads(tree) if r.table.lower() == table.lower() and not r.joined and not (r.select.args.get("joins"))]


def prewhere_keys(sql: str, engine: str, info: TableInfo) -> tuple[str, str] | None:
    """Move the WHERE conjuncts that name only sorting-key columns of a table read with FINAL into PREWHERE.

    With FINAL, ClickHouse does not move filters ahead of the column reads by itself (optimize_move_to_prewhere_if_final
    is off by default), so the payload columns of every granule the key selects are read before rows are dropped. A
    predicate on sorting-key columns only is the same for every version of a row, so filtering on it before FINAL keeps
    the same rows. Returns (sql, note) or None when nothing applies."""
    p = parse(sql, engine)
    if not p.ok or p.holes:
        return None
    tree = p.tree
    done = 0
    for rd in _locate(tree, info.name):
        if not rd.final or rd.select.args.get("prewhere") is not None:
            continue
        keys, rest = _key_conjuncts(rd, info, True, set(info.sorting_key))
        if not keys:
            continue
        rd.select.set("prewhere", exp.PreWhere(this=_and([k.copy() for k in keys])))
        rd.select.set("where", exp.Where(this=_and([r.copy() for r in rest])) if rest else None)
        done += 1
    if not done:
        return None
    return render(tree, engine), "sorting-key predicates in PREWHERE (the same for every version of a row, so FINAL keeps the same rows)"


def probe_first(sql: str, engine: str, info: TableInfo) -> tuple[str, str] | None:
    """Add a narrow existence probe in front of the wide read: `AND (SELECT count() FROM (SELECT 1 FROM t WHERE <the key
    predicates> LIMIT 1)) > 0`. The probe reads the table without FINAL, so it sees every row the main read can return:
    when it finds nothing, nothing would have been returned, and the main read is skipped. One statement, the same rows."""
    p = parse(sql, engine)
    if not p.ok or p.holes:
        return None
    tree = p.tree
    allowed = set(info.sorting_key) | set(info.partition_cols)
    done = 0
    for rd in _locate(tree, info.name):
        keys, _ = _key_conjuncts(rd, info, True, allowed)
        if not keys:
            continue
        table = exp.Table(this=exp.to_identifier(rd.table), alias=exp.TableAlias(this=exp.to_identifier(rd.alias))) \
            if rd.alias and rd.alias.lower() != rd.table.lower() else exp.Table(this=exp.to_identifier(rd.table))
        inner = exp.Select(expressions=[exp.Literal.number(1)]).from_(table).where(_and([k.copy() for k in keys])).limit(1)
        probe = exp.GT(this=exp.Subquery(this=exp.Select(expressions=[exp.Count(this=exp.Star())]).from_(exp.Subquery(this=inner))),
                       expression=exp.Literal.number(0))
        where = rd.select.args.get("where")
        rd.select.set("where", exp.Where(this=_and(conjuncts(where) + [probe]) if where is not None else probe))
        done += 1
        break
    if not done:
        return None
    return render(tree, engine), "a probe on the key predicates first: when it finds no row the wide read is skipped"


def late_materialize(sql: str, engine: str, info: TableInfo) -> tuple[str, str] | None:
    """Select the rows to keep on narrow columns first, then read the wide columns for those rows only:
    `... WHERE <filters> AND (key) IN (SELECT key FROM t WHERE <filters> ORDER BY <order> LIMIT n) ORDER BY <order> LIMIT n`.
    The rows whose key is among the top n's keys include the top n, so ordering and limiting them gives the same page
    (up to ties, which the benchmark's comparison handles)."""
    p = parse(sql, engine)
    if not p.ok or p.holes or not info.sorting_key:
        return None
    sel = outer_select(p.tree)
    if sel is None or sel.args.get("joins") or not sel.args.get("order") or limit_of(sel) is None or is_aggregate(sel, engine) \
            or sel.args.get("distinct") or sel.find(exp.Window):
        return None
    rds = [r for r in reads(p.tree) if r.select is sel]
    if len(rds) != 1 or rds[0].table.lower() != info.name.lower():
        return None
    rd = rds[0]
    keys = [exp.column(k, table=rd.alias if rd.alias.lower() != rd.table.lower() else None) for k in info.sorting_key]
    inner = sel.copy()
    inner.set("expressions", [k.copy() for k in keys])
    inner.set("with", None)
    member = exp.Tuple(expressions=[k.copy() for k in keys]) if len(keys) > 1 else keys[0].copy()
    cond = exp.In(this=member, query=exp.Subquery(this=inner))
    outer = sel
    where = outer.args.get("where")
    outer.set("where", exp.Where(this=_and(conjuncts(where) + [cond]) if where is not None else cond))
    outer.set("offset", None)
    return render(p.tree, engine), "the page picked on the sorting key first; wide columns read for those rows only"


def unwrap_identity(sql: str, engine: str, info: TableInfo, safe: set[str]) -> tuple[str, str] | None:
    """`toString(col) = toString(?)` on a String column: the function is the identity there, so the comparison is the
    same on the bare column, which the key can use. Only wrappers that are the identity on the column's type."""
    p = parse(sql, engine)
    if not p.ok or p.holes:
        return None
    done = []
    all_reads = reads(p.tree)
    for rd in [r for r in all_reads if r.table.lower() == info.name.lower()]:
        single = len([r for r in all_reads if r.select is rd.select]) == 1
        wanted = {(w.column, tuple(w.functions)) for w in wrapped_key_filters(rd, info, engine, safe, single) if w.unwrap}
        if not wanted:
            continue
        for _, c in filter_nodes(rd):
            c = _strip(c)
            if not isinstance(c, COMPARE):
                continue
            pairs = [("this", "expression")] if isinstance(c, (exp.In, exp.Between)) else [("this", "expression"), ("expression", "this")]
            for mine, theirs in pairs:
                side = c.args.get(mine)
                if side is None:
                    continue
                names, col = _chain(side, engine)
                if col is None or (column_of(col, rd, info, single)[0], tuple(names)) not in wanted:
                    continue
                c.set(mine, col.copy())
                done.append(f"{names[0]}({col.name})")
                other = c.args.get(theirs)
                o = _strip(other) if other is not None else None
                if o is not None and isinstance(o, (exp.Func, exp.Anonymous)) and fname(o, engine) == names[0] \
                        and not list(o.find_all(exp.Column)):
                    args = [a for a in o.iter_expressions()]
                    if len(args) == 1:
                        c.set(theirs, args[0].copy())
                break
    if not done:
        return None
    return render(p.tree, engine), "unwrapped " + ", ".join(sorted(set(done))) + ": the identity on the column's type"


def count_without_inner_order(sql: str, engine: str) -> tuple[str, str] | None:
    """`SELECT count() FROM (SELECT ... ORDER BY ...)`: an ORDER BY inside a counted subquery with no LIMIT changes
    nothing about the count; without it the rows are not sorted first."""
    p = parse(sql, engine)
    if not p.ok or p.holes:
        return None
    sel = outer_select(p.tree)
    if sel is None or not count_only(sel, engine):
        return None
    src = sel.args.get("from") or sel.args.get("from_")
    sub = src.this if src is not None else None
    if not isinstance(sub, exp.Subquery) or not isinstance(sub.this, exp.Select):
        return None
    inner = sub.this
    if not inner.args.get("order") or limit_of(inner) is not None or inner.args.get("offset") is not None or inner.args.get("limit_by"):
        return None
    inner.set("order", None)
    return render(p.tree, engine), "the ORDER BY inside the counted subquery removed (no LIMIT: the count is the same)"


def inner_is_runtime(tree: exp.Expression) -> bool:
    """`SELECT count(*) FROM («query») t`: the counted statement is a run-time part."""
    sel = outer_select(tree)
    src = (sel.args.get("from") or sel.args.get("from_")) if sel is not None else None
    return src is not None and isinstance(src.this, exp.Subquery) and has_hole(src.this) and src.this.find(exp.Select) is None


def wrapped_count(tree: exp.Expression, engine: str) -> bool:
    sel = outer_select(tree)
    if sel is None or not count_only(sel, engine):
        return False
    src = sel.args.get("from") or sel.args.get("from_")
    sub = src.this if src is not None else None
    if isinstance(sub, exp.Subquery) and isinstance(sub.this, (exp.Select, exp.Union)):
        return True
    return isinstance(sub, exp.Subquery) and has_hole(sub)


def inner_order_without_limit(tree: exp.Expression) -> bool:
    sel = outer_select(tree)
    src = (sel.args.get("from") or sel.args.get("from_")) if sel is not None else None
    sub = src.this if src is not None else None
    inner = sub.this if isinstance(sub, exp.Subquery) else None
    return isinstance(inner, exp.Select) and bool(inner.args.get("order")) and limit_of(inner) is None


# ---- table-level variants ------------------------------------------------------------------------------------------

def skip_index_setup(table: str, column: str, op: str, column_type: str) -> tuple[list[str], str]:
    kind = "minmax" if op == "range" or TIME_TYPE.search(column_type or "") or re.search(r"Int|Float|Decimal", column_type or "") \
        else "bloom_filter(0.01)"
    name = f"codecop_scn_{re.sub(r'[^A-Za-z0-9_]', '_', column)}"
    return [f"ALTER TABLE {table} ADD INDEX {name} {column} TYPE {kind} GRANULARITY 1",
            f"ALTER TABLE {table} MATERIALIZE INDEX {name}"], kind


def projection_setup(table: str, order: list[str]) -> list[str]:
    return [f"ALTER TABLE {table} ADD PROJECTION codecop_scn_p (SELECT * ORDER BY ({', '.join(order)}))",
            f"ALTER TABLE {table} MATERIALIZE PROJECTION codecop_scn_p"]


ENGINE_CLAUSE = re.compile(r"\bENGINE\s*=\s*(\w+(?:\s*\([^()]*\))?)", re.I)


def rekey_setup(info: TableInfo, create_sql: str, order: list[str]) -> tuple[list[str], str] | None:
    """A copy of the table with a sorting key that starts with `order` and keeps every other column of the old key (a
    deduplicating table keeps the same rows per key). Returns (setup, copy name)."""
    from .engines.clickhouse import plain_engine
    m = ENGINE_CLAUSE.search(plain_engine(create_sql or ""))     # the sandbox's engine: Shared/Replicated become plain
    if not m or not info.sorting_key:
        return None
    new = list(order) + [c for c in info.sorting_key if c not in order]
    if new == info.sorting_key:
        return None
    copy_name = f"{info.name}__codecop_rk"
    part = f" PARTITION BY {info.partition_expr}" if info.partition_expr else ""
    return ([f"CREATE TABLE {copy_name} AS {info.name} ENGINE = {m.group(1)}{part} ORDER BY ({', '.join(new)})",
             f"INSERT INTO {copy_name} SELECT * FROM {info.name}"], copy_name)


def rename_table(sql: str, engine: str, old: str, new: str) -> str | None:
    p = parse(sql, engine)
    if not p.ok or p.holes:
        return None
    n = 0
    for t in p.tree.find_all(exp.Table):
        if t.name.lower() == old.lower():
            t.set("this", exp.to_identifier(new))
            t.set("db", None)
            n += 1
    return render(p.tree, engine) if n else None


def copy_of(tree: exp.Expression) -> exp.Expression:
    return copy.deepcopy(tree)


# ---- PostgreSQL: empty reads ----------------------------------------------------------------------------------------
#
# A statement that returns nothing on most runs still reads the pages its plan visits. On PostgreSQL the rule-written
# variants are an index that serves the predicate (table-level: it costs every insert) and a cheap existence probe in
# front of the read; the third change, polling less or running on the event that writes the rows, is the application's
# and stays evidence only. `{name:type}` parameters are swapped for identifiers to parse and put back after.

PG_PARAM = re.compile(r"\{(\w+)\s*:\s*([^{}]+?)\}")


def _pg_swap(sql: str) -> tuple[str, dict[str, str]]:
    found: dict[str, str] = {}

    def one(m: re.Match) -> str:
        key = f"codecop_ph_{len(found)}"
        found[key] = m.group(0)
        return key
    return PG_PARAM.sub(one, sql or ""), found


def _pg_back(text: str, found: dict[str, str]) -> str:
    for key in sorted(found, key=len, reverse=True):
        text = re.sub(r'"?\b' + re.escape(key) + r'\b"?', lambda _m, v=found[key]: v, text)
    return text


def _own_conjuncts(rd: Read, info: TableInfo, single: bool, placeholders: set[str]) -> list[exp.Expression]:
    """The WHERE conjuncts of a read whose every column is a column of this read's table (a parameter is a value)."""
    return _own_conjuncts_of(conjuncts(rd.select.args.get("where")), rd, info, single, placeholders)


def _own_conjuncts_of(parts: list[exp.Expression], rd: Read, info: TableInfo, single: bool, placeholders: set[str]) -> list[exp.Expression]:
    out = []
    for c in parts:
        if c.find(exp.Select) is not None or has_hole(c):
            continue
        cols = [x for x in c.find_all(exp.Column) if x.name not in placeholders]
        if cols and all(column_of(x, rd, info, single)[0] for x in cols):
            out.append(c)
    return out


def pg_probe_first(sql: str, info: TableInfo) -> tuple[str, str] | None:
    """`... WHERE <filters> AND EXISTS (SELECT 1 FROM t WHERE <t's own filters> LIMIT 1)`: an uncorrelated probe the
    planner runs once (an InitPlan, a One-Time Filter); when it finds no row the read is skipped. A row the statement
    returns satisfies t's filters, so the probe finds it: the same rows on every run."""
    text, found = _pg_swap(sql)
    p = parse(text, "postgres")
    if not p.ok or p.holes:
        return None
    sel = outer_select(p.tree)
    if sel is None:
        return None
    own = [r for r in reads(p.tree) if r.select is sel]
    single = len(own) == 1
    # the table read in FROM or through an inner join (an outer join's side may be missing from a returned row)
    rd = next((r for r in own if r.table.lower() == info.name.lower()
               and (not r.joined or (r.join is not None and not r.join.args.get("side") and (r.join.args.get("kind") or "").upper() != "CROSS"))), None)
    if rd is None:
        return None
    keys = _own_conjuncts(rd, info, single, set(found))
    if rd.joined and rd.join is not None and rd.join.args.get("on") is not None:
        keys += [k for k in _own_conjuncts_of(conjuncts(rd.join.args["on"]), rd, info, single, set(found)) if k not in keys]
    if not keys or not any(x.name in found for k in keys for x in k.find_all(exp.Column)):
        return None             # a probe with no value the caller passes finds the same row on every run: it skips nothing
    table = exp.Table(this=exp.to_identifier(rd.table), db=rd.node.args.get("db"),
                      alias=exp.TableAlias(this=exp.to_identifier(rd.alias)) if rd.alias and rd.alias.lower() != rd.table.lower() else None)
    inner = exp.Select(expressions=[exp.Literal.number(1)]).from_(table).where(_and([k.copy() for k in keys])).limit(1)
    probe = exp.Exists(this=inner)
    where = sel.args.get("where")
    sel.set("where", exp.Where(this=_and(conjuncts(where) + [probe]) if where is not None else probe))
    return _pg_back(render(p.tree, "postgres"), found), \
        f"an existence probe on {rd.table}'s own filters first: when it finds no row, the read is skipped (same rows)"


def pg_index_for_filter(sql: str, info: TableInfo, create_sql: str, table_name: str) -> tuple[list[str], str] | None:
    """A btree index that serves the statement's filters on one table: its equality columns, then its first range
    column, when no index of the definition already narrows the scan on all of them. ([CREATE INDEX], note) or None."""
    from .access_postgres import table_access
    from .engines.postgres import quoted
    try:
        a = table_access(create_sql, table_name, sql)
    except Exception:       # a definition the access analysis can not read: no variant, never a guess
        return None
    filters = [f for f in a.get("filters") or [] if f.get("op") in ("eq", "in", "range")]
    eq = [f["column"] for f in filters if f["op"] in ("eq", "in")]
    rng = [f["column"] for f in filters if f["op"] == "range"][:1]
    cols = list(dict.fromkeys(eq + rng))
    if not cols:
        return None
    if all(f["key"] == "used" for f in filters if f["column"] in cols):
        return None             # an index of the definition already narrows the scan on every one of them
    name = re.sub(r"\W+", "_", f"codecop_scn_{info.name}_{'_'.join(cols)}")[:63]
    stmt = f"CREATE INDEX {quoted(name)} ON {quoted(table_name)} ({', '.join(quoted(c) for c in cols)})"
    return [stmt], f"a btree index on {info.name} ({', '.join(cols)}): the statement's equality columns, then its first range column"
