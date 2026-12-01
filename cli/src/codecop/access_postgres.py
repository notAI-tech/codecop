"""How a query's filters line up with each Postgres table's indexes.

The Postgres counterpart of access.py. A ClickHouse table has one sorting key; a
Postgres table has any number of indexes, so the output keeps the same `filters`
list and adds `indexes`: every index of the table, its columns in order, and
whether this query can use it.

Computed from the table definition (CREATE TABLE plus CREATE INDEX statements)
and the benchmarked SQL, without the agent and without a server.

Rules, per index:
  btree   walk the columns left to right. A column is usable while every column
          before it has an equality filter (=, IN, = ANY, IS NULL, or a join key).
          A range filter is usable too and ends the prefix. This is the prefix rule;
          the planner can still apply a later column as an in-index filter, which
          narrows nothing.
  hash    the single column, equality only.
  brin    any column with an equality or range filter (no prefix rule).
  gin, gist, spgist   any column with a containment, full-text or LIKE filter
          (LIKE only with a trigram operator class).
A partial index (`where`) is listed with its predicate; it is counted usable only
when the query filters every column the predicate names.

Per filter, `key` says what the best index can do with it:
  used       an index can narrow the scan with this filter
  skipped    the column is in an index, but behind a column the query does not pin
  partition  the column only prunes partitions
  none       no index contains the column (or it is wrapped in a function no index matches)
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from .engines.pg_ddl import Index, parse_definition, parse_index, split_statements, statement_kind

PARAM = re.compile(r"\{(\w+)(?::([^{}]+))?\}")
WORD = re.compile(r"[A-Za-z_]\w*")
OP_STRENGTH = {"eq": 0, "in": 1, "join": 2, "range": 3, "contains": 4, "fts": 5, "like": 6, "other": 7}
EQUALITY = ("eq", "in", "join")
KEY_RANK = {"used": 0, "partition": 1, "skipped": 2, "none": 3}


def _cls(*names):
    return tuple(c for c in (getattr(exp, n, None) for n in names) if c is not None)


OPS = (
    (_cls("EQ", "NullSafeEQ"), "eq"), (_cls("In"), "in"), (_cls("Is"), "eq"),
    (_cls("Between", "GT", "GTE", "LT", "LTE"), "range"),
    (_cls("Like", "ILike", "SimilarTo", "RegexpLike", "RegexpILike"), "like"),
    (_cls("ArrayContainsAll", "ArrayOverlaps", "JSONBContains", "JSONBExists", "ArrayContains", "JSONBContainsAnyTopKeys",
          "JSONBContainsAllTopKeys"), "contains"),
    (_cls("MatchAgainst"), "fts"),
    (_cls("NEQ"), "other"),
)


def plain_sql(sql: str) -> str:
    """Replace {name:type} parameters with a literal, so the text parses as ordinary SQL."""
    return PARAM.sub(lambda m: f"CAST('?' AS {m.group(2)})" if m.group(2) else "'?'", sql)


def _norm(text: str) -> str:
    return re.sub(r"[\s\"()]+", "", text).lower()


def _op_of(node) -> str | None:
    for classes, name in OPS:
        if classes and isinstance(node, classes):
            return name
    return None


def query_shape(sql: str, table: str, columns: set[str], expressions: dict[str, str] | None = None) -> tuple[dict[str, str], list[dict]]:
    """(filters, sort) for `table`: column or indexed expression -> strongest operator, and the ORDER BY columns.

    `expressions` maps a normalised index expression to its text, so `lower(email) = $1` matches an index on lower(email)."""
    try:
        tree = sqlglot.parse_one(plain_sql(sql), read="postgres")
    except Exception:
        return {}, []
    short = table.split(".")[-1].lower()
    expressions = expressions or {}
    found: dict[str, str] = {}
    sort: list[dict] = []

    def note(name: str, kind: str) -> None:
        if name not in found or OP_STRENGTH[kind] < OP_STRENGTH[found[name]]:
            found[name] = kind

    for select in tree.find_all(exp.Select):
        sources = {}
        for t in select.find_all(exp.Table):
            if t.find_ancestor(exp.Select) is select:
                sources[t.alias_or_name.lower()] = t.name.lower()
        mine = {alias for alias, name in sources.items() if name == short or name.startswith(short + "__")}
        if not mine:
            continue
        alone = len(sources) == 1

        def ours(col: exp.Column) -> bool:
            if col.table:
                return col.table.lower() in mine
            return alone or (not columns or col.name in columns)

        clauses = [select.args.get("where")] + [j.args.get("on") for j in select.args.get("joins") or []]
        for clause in clauses:
            if clause is None:
                continue
            for node in clause.walk():
                op = _op_of(node)
                if op is None or node.find_ancestor(exp.Select) is not select:
                    continue
                if node.find_ancestor(exp.Or, exp.Not) is not None:
                    op = "other"       # one branch of an OR, or a negation, cannot narrow an index range on its own
                left, right = node.this, node.args.get("expression")
                if isinstance(node, exp.Is) and not isinstance(right, exp.Null):
                    op = "other"
                sides = [(left, right)]
                if isinstance(node, _cls("EQ")) and isinstance(right, exp.Column) and isinstance(left, exp.Column):
                    sides.append((right, left))       # a = b joins both ways
                elif (isinstance(node, _cls("EQ")) and isinstance(left, exp.Tuple) and isinstance(right, exp.Tuple)
                      and len(left.expressions) == len(right.expressions)):
                    # (t.tenant_id, t.id, t.inserted_at) = (lt.tenant_id, dt.task_id, dt.task_inserted_at): the server
                    # reads a row comparison as one equality per position, and so does an index
                    sides = []
                    for a, b in zip(left.expressions, right.expressions):
                        sides.append((a, b))
                        if isinstance(a, exp.Column) and isinstance(b, exp.Column):
                            sides.append((b, a))
                for target, other in sides:
                    if target is None:
                        continue
                    kind = op
                    if isinstance(node, _cls("EQ")) and isinstance(other, exp.Any):
                        kind = "in" if op != "other" else op
                    cols = [c for c in target.find_all(exp.Column) if ours(c)]
                    if not cols:
                        continue
                    if isinstance(other, exp.Column) and not ours(other) and kind == "eq":
                        kind = "join"
                    elif isinstance(other, exp.Column) and ours(other) and isinstance(target, exp.Column):
                        kind = "other"            # two columns of the same table compared: not an index condition
                    wrapped = not isinstance(target, exp.Column)
                    if wrapped:
                        text = _norm(target.sql(dialect="postgres"))
                        text = re.sub(r"\b(" + "|".join(re.escape(a) for a in mine) + r")\.", "", text)
                        if text in expressions:
                            note(expressions[text], kind)
                            continue
                        # a cast or function around the column: a plain index on it cannot be used for this filter
                        kind = "other"
                    for c in cols:
                        if columns and c.name not in columns:
                            continue
                        note(c.name, kind)
        order = select.args.get("order")
        if order is not None and not sort:
            for o in order.expressions:
                target = o.this
                if isinstance(target, exp.Column) and ours(target) and (not columns or target.name in columns):
                    sort.append({"column": target.name, "desc": bool(o.args.get("desc"))})
                else:
                    sort = []
                    break
    return found, sort


def _index_use(ix: Index, filters: dict[str, str]) -> tuple[int, dict[str, str]]:
    """(usable column count, state per filter name) for one index."""
    state: dict[str, str] = {}
    names = [c.column or c.text for c in ix.columns]
    used = 0
    if ix.method == "btree":
        pinned = True
        for name in names:
            op = filters.get(name)
            if op is None:
                pinned = False
                continue
            if pinned and op in EQUALITY + ("range",):
                state[name] = "used"
                used += 1
            else:
                state[name] = "skipped"
            pinned = pinned and op in EQUALITY
    elif ix.method == "hash":
        if len(names) == 1 and filters.get(names[0]) in EQUALITY:
            state[names[0]], used = "used", 1
    elif ix.method == "brin":
        for name in names:
            if filters.get(name) in EQUALITY + ("range",):
                state[name] = "used"
                used += 1
    else:                                   # gin, gist, spgist, and anything an extension adds
        for c in ix.columns:
            name = c.column or c.text
            op = filters.get(name)
            trigram = "trgm" in c.opclass.lower()
            if op in ("contains", "fts") or (op == "like" and trigram) or (op in EQUALITY and ix.method == "gist"):
                state[name] = "used"
                used += 1
            elif op is not None:
                state[name] = "skipped"
    return used, state


def _serves_sort(ix: Index, filters: dict[str, str], sort: list[dict]) -> bool:
    """True when the index returns rows already in the query's ORDER BY: equality prefix, then the sort columns in order."""
    if ix.method != "btree" or not sort:
        return False
    cols = list(ix.columns)
    while cols and filters.get(cols[0].column or cols[0].text) in EQUALITY and (cols[0].column or cols[0].text) != sort[0]["column"]:
        cols.pop(0)
    if len(cols) < len(sort):
        return False
    pairs = list(zip(cols, sort))
    if any(c.column != s["column"] for c, s in pairs):
        return False
    flips = {c.desc != s["desc"] for c, s in pairs}
    return len(flips) == 1          # all the same direction, or all reversed (a backward scan)


def table_access(create_sql: str, name: str, baseline_sql: str, rows_estimate: int | None = None) -> dict:
    t = parse_definition(create_sql, name)
    columns = set(t.columns)
    expressions = {_norm(c.text): c.text for ix in t.indexes for c in ix.columns if not c.column}
    filters, sort = query_shape(baseline_sql, name, columns, expressions)
    partition_cols = {w for w in WORD.findall(t.partition_by.split("(", 1)[-1]) if w in columns} if t.partition_by else set()
    best: dict[str, str] = {}
    serving: dict[str, list[str]] = {}
    indexes = []
    for ix in t.indexes:
        used, state = _index_use(ix, filters)
        predicate_cols = {w for w in WORD.findall(ix.where) if w in columns}
        if ix.where and not predicate_cols <= set(filters):
            used, state = 0, {k: "skipped" for k in state}       # the query does not imply the partial index's predicate
        for col, s in state.items():
            if col not in best or KEY_RANK[s] < KEY_RANK[best[col]]:
                best[col] = s
            if s == "used":
                serving.setdefault(col, []).append(ix.name)
        sorted_by = _serves_sort(ix, filters, sort) and not (ix.where and not predicate_cols <= set(filters))
        indexes.append({
            "name": ix.name, "method": ix.method, "unique": ix.unique, "primary": ix.primary,
            "columns": [c.text + (" DESC" if c.desc else "") for c in ix.columns], "include": ix.include, "where": ix.where,
            "state": "used" if used else ("sort" if sorted_by else "unused"), "used_columns": used, "serves_sort": sorted_by,
        })
    out = []
    for column, op in sorted(filters.items(), key=lambda kv: OP_STRENGTH[kv[1]]):
        key = best.get(column) or "none"
        if key != "used" and column in partition_cols and op != "other":
            key = "partition"
        out.append({"column": column, "op": op, "key": key, "indexes": serving.get(column, [])})
    out.sort(key=lambda f: KEY_RANK[f["key"]])
    indexes.sort(key=lambda i: ({"used": 0, "sort": 1, "unused": 2}[i["state"]], -i["used_columns"]))
    return {
        "table": name, "engine": "postgres", "order_by": [], "partition_by": t.partition_by,
        "rows_estimate": rows_estimate, "filters": out, "indexes": indexes, "sort": sort,
    }


def new_index(setup_sql: list[str]) -> dict | None:
    """The first index a variant's setup creates: {name, table, method, unique, columns, include, where}."""
    for script in setup_sql or []:
        for stmt in split_statements(script):
            if statement_kind(stmt) in ("index", "unique_index"):
                ix = parse_index(stmt)
                if ix:
                    return {"name": ix.name, "table": ix.table, "method": ix.method, "unique": ix.unique,
                            "columns": [c.text + (" DESC" if c.desc else "") for c in ix.columns], "include": ix.include, "where": ix.where}
    return None


def new_partition_by(setup_sql: list[str]) -> str:
    for script in setup_sql or []:
        m = re.search(r"\bPARTITION\s+BY\s+(\w+\s*\([^)]*\))", script, re.I)
        if m:
            return re.sub(r"\s+", " ", m.group(1))
    return ""
