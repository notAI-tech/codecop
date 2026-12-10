"""The join scenario: a join that does more work than the page needs. Local only: no database, no agent.

Common join waste in dashboard-style queries: the joined table is read
without the bound the driving table has, a filter applies after the join, a big table is joined for one column or as a
filter, the big table is on the hash-build side, the join multiplies rows before an aggregate, or a LEFT JOIN is never
used. This module reads every join statement of the inventory (SQL written in code, translated from an ORM, or
observed in production) through the parser and computes, per JOIN clause, a small set of facts:

  sides     the driving side (FROM) and the joined side: their tables, sorting / partition key (ClickHouse) or
            indexes (PostgreSQL), rows (real catalog when pulled), and whether a side is a table, a subquery or a CTE
  filters   which side each filter reaches, as a dimension: `tenant` (a tenant-like column), `time` (a time column),
            `key` (a column of the side's key); where it comes from (`where`, `on`, `inner` inside the side's own
            subquery, `join_key` only through the join condition) and whether a run-time part could add more
  used      which columns of each side the statement reads after the join (select list, GROUP BY, ORDER BY, HAVING,
            later joins); the join type, strictness and order; whether aggregation follows the join

From the facts come typed signals, each with its evidence (SIGNALS below). The rules and every threshold are settings
under `[joins]` in codecop.toml (DEFAULTS). A signal is a trigger, not a finding: it says where to look and why, the
benchmark says whether a change reads less and returns the same rows.

Mechanical variants are generated only where sameness follows from the statement and the keys alone:
  push_bound              the driving side's tenant/time bound, copied to the joined side, where the join condition
                          equates the bounded column with the joined side's column (a = b and a = x imply b = x)
  push_filter             a filter on a subquery side's pass-through column moved inside the subquery, where nothing
                          between them (LIMIT, window, DISTINCT ON, a LEFT JOIN's null side) changes which rows it keeps
  drop_unused_left_join   a LEFT JOIN whose columns are never read, where the joined side is unique on the join key per
                          the schema (a unique index, ANY strictness, a GROUP BY or LIMIT 1 BY on exactly those columns)
  swap_sides              ClickHouse: an INNER JOIN of two sources whose right (hash-build) side is the bigger one
Every other signal goes to the ranking agent with its facts in the prompt (`codecop rank --focus join`). Every variant goes
through the existing benchmark: same rows (multiset), fewer bytes or rows read, on the typical and the heavy run.
"""

from __future__ import annotations

import copy
import re
from collections import Counter, defaultdict

from sqlglot import exp

from . import sqlinfo

SCHEMA_VERSION = 1
SIGNALS = ("joined_side_unbounded", "filter_after_join", "join_for_one_column", "big_table_on_build_side",
           "aggregate_after_join", "unused_left_join", "dimension_join_repeated")
VARIANT_KINDS = ("push_bound", "push_filter", "drop_unused_left_join", "swap_sides")
ENGINES = ("clickhouse", "postgres")

DEFAULTS = {
    # Per engine, the signals shown as findings (a mechanical variant is generated and benchmarked for them) and, on top,
    # the ones only handed to the ranking agent with their facts (`codecop rank --focus join`). A signal in neither list is
    # still computed and counted (`muted`). On ClickHouse a joined side without the driving side's tenant/time bound is a
    # reliable signal; a join for one column and an aggregate after a join are often right and often not, so they go to
    # the agent only; a filter after a join and every PostgreSQL signal read without a real catalog are mostly wrong, so
    # they are muted.
    "shown": {"clickhouse": ["joined_side_unbounded", "unused_left_join"], "postgres": []},
    "agent": {"clickhouse": ["joined_side_unbounded", "join_for_one_column", "aggregate_after_join", "unused_left_join",
                             "big_table_on_build_side"],
              "postgres": ["join_for_one_column", "aggregate_after_join"]},
    # engines that apply a bound the join condition implies by themselves (a WHERE or ON comparison carried to a table side
    # through `a.k = b.k`): such a joined_side_unbounded is muted there. Measured on ClickHouse 24.8 and 25.8.
    "engine_applies_implied": ["clickhouse"],
    # unused_left_join is shown only where the schema proves the joined side holds one row per key (it can then be
    # dropped and benchmarked); without that proof it goes to the agent
    "unused_left_join_needs_unique": True,
    # column names that hold the tenant (a row's owner), as one regular expression matched against the bare name
    "tenant_columns": r"^(tenant|team|project|org|organization|organisation|workspace|account|site|website|customer|company|"
                      r"subscriber|environment|env|space|app|application|instance|cluster)(_?id|_uuid|_key|_slug)?$",
    # column names that hold a time; a column whose type is a date or time counts too
    "time_columns": r"(^|_)(timestamp|ts|time|date|datetime|created|updated|started|ended|start|end|seen|reported|"
                    r"inserted|ingested|event_time|received)(_at|_ts|_time|_date|_unix|_nano)?$|_at$|_ts$|_time$|_date$",
    # join_for_one_column: the joined side gives at most this many columns to the rest of the statement
    "one_column_max": 1,
    # ... and is at least this many rows (real catalog), or, with no size known, is read with no bound of its own
    "big_table_rows": 1_000_000,
    # big_table_on_build_side (ClickHouse): the right side has at least this many times the rows of the left
    "build_side_ratio": 10.0,
    # dimension_join_repeated: a table joined (not driving) by at least this many distinct statements ...
    "dimension_min_statements": 5,
    # ... and at most this many rows (real catalog); with no size known, one joined on a unique key
    "dimension_max_rows": 1_000_000,
    # join_for_one_column and aggregate_after_join on PostgreSQL only when the catalog says the joined side is big or
    # production measured the statement: an ORM join for a filter on a small table is the norm there
    "postgres_needs_size": True,
    # a signal whose side has a run-time part (a filter the code adds) in the clause that would bound it is kept,
    # marked `uncertain`; false drops it
    "keep_uncertain": True,
    # time-typed columns that are not a time a row belongs to (a soft delete, an expiry): never a time bound
    "not_time_columns": r"(deleted|archived|removed|disabled|expires|expired|expiry|revoked|locked|banned|verified)_?(at|on|time|date)?$",
    # a lookup column: an equality on it pins the driving side to a few rows
    "id_columns": r"(^|_)(id|uuid|uid)(_\w+)?$",
    # joined_side_unbounded:time also when the driving side's only visible bound could be a run-time part of its WHERE
    # (marked uncertain)
    "hidden_driving_bound": False,
    # mechanical variants: generated for these kinds
    "variants": ["push_bound", "push_filter", "drop_unused_left_join", "swap_sides"],
    # join statements made candidates for the benchmark, heaviest measured first (0: every one with a variant)
    "max_candidates": 0,
}
AGENT_SIGNALS = ("joined_side_unbounded", "filter_after_join", "join_for_one_column", "big_table_on_build_side",
                 "aggregate_after_join", "unused_left_join")

TIME_TYPE = re.compile(r"date|time", re.I)
AGG_FUNCS = (exp.AggFunc,)


def settings_of(config: dict | None) -> dict:
    """The `[joins]` table of codecop.toml over the defaults. A value of the wrong kind is refused."""
    out = copy.deepcopy(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = (config or {}).get(key)
        if value is None:
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"joins.{key} must be true or false.")
        elif isinstance(default, dict):
            if not isinstance(value, dict) or any(e not in ENGINES or not isinstance(v, list) or any(s not in SIGNALS for s in v)
                                                  for e, v in value.items()):
                raise ValueError(f"joins.{key} must map an engine ({', '.join(ENGINES)}) to a list of: {', '.join(SIGNALS)}.")
            value = {**default, **value}
        elif isinstance(default, list):
            allowed = ENGINES if key == "engine_applies_implied" else VARIANT_KINDS
            if not isinstance(value, list) or any(v not in allowed for v in value):
                raise ValueError(f"joins.{key} must be a list of: {', '.join(allowed)}.")
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise ValueError(f"joins.{key} must be a regular expression.")
            try:
                re.compile(value)
            except re.error as e:
                raise ValueError(f"joins.{key} is not a regular expression: {e}") from None
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"joins.{key} must be a number of zero or more.")
        out[key] = value
    return out


# ---- what is known about each table ----------------------------------------------------------------------------------

def _short(name: str) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def _words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z_][\w]*", text or "")


class Book:
    """short table name -> {columns: {name: type}, key: [cols], partition: [cols], indexes: [[cols]], unique: [[cols]],
    rows, bytes, engine, source}. From the inventory's definitions; the real catalog's rows, key and columns win."""

    def __init__(self, inventory: dict | None, facts=None, engine: str = ""):
        self.tables: dict[str, dict] = {}
        for t in (inventory or {}).get("tables") or []:
            if t.get("test_only") or str(t.get("name", "")).startswith("?"):
                continue
            if engine == "clickhouse" and not t.get("engine") or engine == "postgres" and t.get("engine"):
                continue
            name = _short(t["name"])
            cols = {c["name"]: str(c.get("type") or "") for c in t.get("columns") or [] if c.get("name")}
            from .access import key_parts
            # ClickHouse: the sorting key is the primary key when ORDER BY is not written (or was not read)
            key = [w for part in key_parts(t.get("order_by") or "") for w in _words(part) if not cols or w in cols] or \
                ([w for w in _words(t.get("primary_key") or "") if w in cols] if t.get("engine") else [])
            part = [w for w in _words(t.get("partition_by") or "") if not cols or w in cols]
            indexes = [list(ix.get("columns") or []) for ix in t.get("indexes") or [] if ix.get("columns")]
            unique = [list(ix.get("columns") or []) for ix in t.get("indexes") or [] if ix.get("unique") or ix.get("primary")]
            if t.get("primary_key") and not t.get("engine"):
                pk = [w for w in _words(t["primary_key"]) if not cols or w in cols]
                if pk and pk not in unique:
                    unique.append(pk)
                if pk and pk not in indexes:
                    indexes.append(pk)
            entry = {"name": t["name"], "columns": cols, "key": key, "partition": part, "indexes": indexes, "unique": unique,
                     "rows": None, "bytes": None, "engine": t.get("engine") or "", "source": "repository"}
            if name not in self.tables or len(cols) > len(self.tables[name]["columns"]):
                self.tables[name] = entry
        if facts and engine:
            for name, t in (facts.tables(engine) or {}).items():
                short = _short(name)
                cols = {c["name"]: str(c.get("type") or "") for c in t.get("columns") or [] if c.get("name")}
                key = [w for w in _words(t.get("sorting_key") or "") if not cols or w in cols]
                part = [c["name"] for c in t.get("columns") or [] if c.get("in_partition_key")] or \
                    [w for w in _words(t.get("partition_key") or "") if not cols or w in cols]
                old = self.tables.get(short) or {}
                indexes = [list(ix.get("columns") or []) for ix in t.get("indexes") or [] if ix.get("columns")] or old.get("indexes") or []
                unique = [list(ix.get("columns") or []) for ix in t.get("indexes") or [] if ix.get("unique") or ix.get("primary")] \
                    or old.get("unique") or []
                self.tables[short] = {"name": name, "columns": cols or old.get("columns") or {}, "key": key or old.get("key") or [],
                                      "partition": part or old.get("partition") or [], "indexes": indexes, "unique": unique,
                                      "rows": int(t["rows"]) if t.get("rows") is not None else None,
                                      "bytes": int(t.get("bytes_on_disk") or 0) or None,
                                      "engine": t.get("engine") or old.get("engine") or "", "source": "real catalog"}

    def get(self, name: str) -> dict | None:
        return self.tables.get(_short(name))


# ---- the parsed statement ---------------------------------------------------------------------------------------------

def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    if isinstance(node, (exp.Where, exp.Having, exp.PreWhere)):
        node = node.this
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


def _hole(node: exp.Expression) -> bool:
    return any(re.fullmatch(r"__qp\d+__", c.name or "") for c in node.find_all(exp.Column, exp.Identifier) if isinstance(c, (exp.Column, exp.Identifier)))


def _own_select(node: exp.Expression) -> exp.Select | None:
    return node.find_ancestor(exp.Select)


OPS = ((exp.EQ, "eq"), (exp.NullSafeEQ, "eq"), (exp.In, "in"), (exp.Between, "range"), (exp.GT, "range"), (exp.GTE, "range"),
       (exp.LT, "range"), (exp.LTE, "range"), (exp.Like, "like"), (exp.ILike, "like"))


def _op(node: exp.Expression) -> str | None:
    return next((name for cls, name in OPS if isinstance(node, cls)), None)


class Side:
    """One source of a SELECT that joins: a table, a subquery or a CTE."""

    def __init__(self, node: exp.Expression, ctes: dict[str, exp.Expression], book: Book, holes: list[str]):
        self.node = node
        self.alias = ""
        self.kind = "table"
        self.final = False
        self.query: exp.Expression | None = None
        self.table = ""
        if isinstance(node, exp.Final):
            self.final = True
            node = node.this
        self.alias = (node.alias_or_name or "") if hasattr(node, "alias_or_name") else ""
        if isinstance(node, exp.Table):
            if isinstance(node.this, (exp.Anonymous, exp.Func)) and not isinstance(node.this, exp.Identifier):
                self.kind = "function"
                self.alias = node.alias or "?"
            elif node.name in ctes and not node.db:
                self.kind = "cte"
                self.query = ctes[node.name]
                self.alias = node.alias or node.name
            else:
                self.table = sqlinfo.restore(".".join(p for p in (node.db, node.name) if p), holes)
                self.alias = node.alias or node.name
        elif isinstance(node, exp.Subquery):
            self.kind = "subquery"
            self.query = node.this
            self.alias = node.alias or "?"
        else:
            self.kind = "other"
        self.base: list[str] = []          # tables read inside (a table side: itself)
        self.outputs: dict[str, dict] = {}  # derived side: output name -> {base: column or None, aggregate: bool}
        self.bodies: list[exp.Expression] = []      # the side's query and every CTE it reads, transitively
        if self.table:
            self.base = [self.table]
        elif self.query is not None:
            todo, names = [self.query], set()
            while todo:
                q = todo.pop()
                if any(q is b for b in self.bodies):
                    continue
                self.bodies.append(q)
                for t in q.find_all(exp.Table):
                    if t.name in ctes and not t.db and t.name not in names:
                        names.add(t.name)
                        todo.append(ctes[t.name])
            seen = []
            for q in self.bodies:
                for t in q.find_all(exp.Table):
                    if t.name and not (t.name in ctes and not t.db) and not isinstance(t.this, (exp.Anonymous, exp.Func)):
                        n = sqlinfo.restore(".".join(p for p in (t.db, t.name) if p), holes)
                        if n not in seen:
                            seen.append(n)
            self.base = seen
            first = self.query
            while isinstance(first, (exp.Union, exp.Subquery)):
                first = first.this if isinstance(first, exp.Subquery) else first.left
            if isinstance(first, exp.Select):
                aggregated = bool(first.args.get("group")) or any(p.find(*AGG_FUNCS) for p in first.expressions)
                for p in first.expressions:
                    inner = p.this if isinstance(p, exp.Alias) else p
                    name = p.alias_or_name
                    if isinstance(inner, exp.Star):
                        self.outputs["*"] = {"base": None, "aggregate": False}
                        continue
                    self.outputs[name] = {"base": inner.name if isinstance(inner, exp.Column) else None,
                                          "aggregate": bool(inner.find(*AGG_FUNCS)) or (aggregated and not isinstance(inner, exp.Column))}
        self.columns: dict[str, str] = {}
        for b in self.base:
            for c, t in ((book.get(b) or {}).get("columns") or {}).items():
                self.columns.setdefault(c, t)

    def has_column(self, name: str) -> bool | None:
        """True / False when known, None when this side's columns are not known."""
        if self.kind in ("subquery", "cte"):
            if "*" in self.outputs:
                return name in self.columns if self.columns else None
            return name in self.outputs if self.outputs else None
        if self.kind == "function":
            return None
        return name in self.columns if self.columns else None

    def base_column(self, name: str) -> str | None:
        """The table column an output name of this side stands for (itself for a table side)."""
        if self.kind == "table":
            return name
        o = self.outputs.get(name)
        if o is not None:
            return o["base"]
        return name if "*" in self.outputs else None

    def inner_selects(self) -> list[exp.Select]:
        return [s for q in self.bodies for s in q.find_all(exp.Select)]


class Scope:
    """A SELECT with at least one JOIN: its sides and which side each column belongs to."""

    def __init__(self, select: exp.Select, ctes: dict[str, exp.Expression], book: Book, holes: list[str], engine: str):
        self.select, self.engine, self.book = select, engine, book
        source = select.args.get("from") or select.args.get("from_")
        self.sides = [Side(source.this, ctes, book, holes)]
        self.joins: list[exp.Join] = []
        for j in select.args.get("joins") or []:
            if (j.args.get("kind") or "").upper() == "ARRAY" or isinstance(j.this, (exp.Column, exp.Unnest, exp.Lateral)):
                continue          # ARRAY JOIN, UNNEST, LATERAL: not a second source
            self.sides.append(Side(j.this, ctes, book, holes))
            self.joins.append(j)
        self.by_alias = {}
        for i, s in enumerate(self.sides):
            for name in {s.alias, s.alias.lower(), s.table, _short(s.table)} - {""}:
                self.by_alias.setdefault(name, i)
        aliases = [s.alias.lower() for s in self.sides]
        self.duplicate_alias = len(aliases) != len(set(aliases))
        self.holes = holes

    def hole_texts(self, node: exp.Expression | None) -> list[str]:
        """The run-time parts inside `node`, as the code wrote them."""
        if node is None:
            return []
        out = []
        for c in node.find_all(exp.Column, exp.Identifier):
            m = re.fullmatch(r"__qp(\d+)__", c.name or "")
            if m and int(m.group(1)) < len(self.holes):
                out.append(self.holes[int(m.group(1))])
        return out

    def mentions(self, k: int) -> bool:
        """A run-time part of this SELECT names side `k` (`«if(x): AND o.start_time >= …»`): it may read or bound it."""
        s = self.sides[k]
        names = {n for n in (s.alias, _short(s.table)) if n and n != "?"}
        texts = self.hole_texts(self.select)
        return any(re.search(rf"(?<![\w.]){re.escape(n)}\s*\.", t) for n in names for t in texts)

    def select_hidden(self) -> bool:
        return any(self.hole_texts(p) for p in self.select.expressions)

    def side_of(self, col: exp.Column) -> int | None:
        q = col.table
        if q:
            return self.by_alias.get(q, self.by_alias.get(q.lower()))
        has = [s.has_column(col.name) for s in self.sides]
        yes = [i for i, h in enumerate(has) if h]
        if len(yes) == 1:
            return yes[0]
        if len(yes) > 1:
            return yes[0] if self.engine == "clickhouse" else None     # ClickHouse reads an unqualified shared name from the left
        unknown = [i for i, h in enumerate(has) if h is None]
        return unknown[0] if len(unknown) == 1 else None

    def own_columns(self, node: exp.Expression) -> list[exp.Column]:
        """Columns of this scope inside `node`: those whose SELECT is this one, plus correlated references to its sides."""
        out = []
        for c in node.find_all(exp.Column):
            if re.fullmatch(r"__qp\d+__|__p_\w+__", c.name or ""):
                continue
            sel = _own_select(c)
            if sel is self.select or (c.table and c.table in self.by_alias and sel is not None and self.select in [a for a in _ancestors(sel)]):
                out.append(c)
        return out


def _ancestors(node: exp.Expression):
    p = node.parent
    while p is not None:
        yield p
        p = p.parent


def _dim(name: str, ctype: str, side_key: set[str], settings: dict) -> list[str]:
    out = []
    if re.search(settings["tenant_columns"], name or "", re.I):
        out.append("tenant")
    if (TIME_TYPE.search(ctype or "") or (not ctype and re.search(settings["time_columns"], name or "", re.I))) \
            and not re.search(settings["not_time_columns"], name or "", re.I):
        out.append("time")
    if name in side_key:
        out.append("key")
    return out


def _side_key(side: Side, book: Book, engine: str) -> tuple[list[str], list[str], list[list[str]]]:
    """(sorting key, partition key, index column lists) of the side's base tables, together."""
    key, part, idx = [], [], []
    for b in side.base:
        t = book.get(b) or {}
        key += [c for c in t.get("key") or [] if c not in key]
        part += [c for c in t.get("partition") or [] if c not in part]
        idx += [list(i) for i in t.get("indexes") or []]
    return key, part, idx


def _keyed_columns(side: Side, book: Book, engine: str) -> set[str]:
    """Columns a bound on which narrows what the engine reads of this side: the sorting key and partition key
    (ClickHouse), the leading column of an index and the partition key (PostgreSQL)."""
    key, part, idx = _side_key(side, book, engine)
    if engine == "clickhouse":
        return set(key) | set(part)
    return {i[0] for i in idx if i} | set(part)


def _constant(node: exp.Expression, scope: Scope) -> bool:
    """No column of this scope's sides in it: a literal, a parameter, a function of them, a subquery of its own."""
    if node is None:
        return False
    for c in scope.own_columns(node):
        if scope.side_of(c) is not None or not c.table:
            return False
    return True


def _filters_in(conj: exp.Expression, scope: Scope) -> list[tuple[int, str, str]]:
    """(side, column, op) for a conjunct that compares one side's column with something constant."""
    op = _op(conj)
    if op is None:
        if isinstance(conj, (exp.Not,)) or conj.find(exp.Or):
            return []
        if isinstance(conj, exp.Is) or isinstance(conj, exp.Anonymous) or isinstance(conj, exp.Func):
            op = "other"
        else:
            return []
    target = conj.this
    if op == "in":
        other_ok = True        # IN (list) or IN (subquery of its own)
        for q in conj.args.get("query") and [conj.args["query"]] or []:
            other_ok = other_ok and _constant(q, scope)
        for e in conj.expressions:
            other_ok = other_ok and _constant(e, scope)
    elif op == "range" and isinstance(conj, exp.Between):
        other_ok = _constant(conj.args.get("low"), scope) and _constant(conj.args.get("high"), scope)
    elif op == "other":
        cols = scope.own_columns(conj)
        sides = {scope.side_of(c) for c in cols}
        if len(sides) == 1 and None not in sides:
            return [(next(iter(sides)), c.name, "other") for c in cols]
        return []
    else:
        a, b = conj.this, conj.expression
        if _constant(b, scope):
            target, other_ok = a, True
        elif _constant(a, scope):
            target, other_ok = b, True
        else:
            other_ok = False
    if not other_ok or target is None:
        return []
    cols = scope.own_columns(target)
    sides = {scope.side_of(c) for c in cols}
    if len(sides) != 1 or None in sides:
        return []
    wrapped = not isinstance(target, exp.Column)
    return [(next(iter(sides)), c.name, op if not wrapped or op == "range" else "other") for c in cols]


def _pairs_in(conj: exp.Expression, scope: Scope) -> list[tuple[int, str, int, str]]:
    """(side, column, side, column) for an equality between two sides' bare columns."""
    if not isinstance(conj, (exp.EQ, exp.NullSafeEQ)):
        return []
    a, b = conj.this, conj.expression
    if isinstance(a, exp.Column) and isinstance(b, exp.Column):
        sa, sb = scope.side_of(a), scope.side_of(b)
        if sa is not None and sb is not None and sa != sb:
            return [(sa, a.name, sb, b.name)]
    return []




def _inner_filters(side: Side, settings: dict) -> tuple[list[dict], bool]:
    """Filters inside a subquery or CTE side, on its base tables' columns: [{column, op}], and whether a run-time part sits
    in a clause that could hold more."""
    out, hidden = [], False
    for sel in side.inner_selects():
        for clause in (sel.args.get("where"), sel.args.get("prewhere"), sel.args.get("having")):
            if clause is None:
                continue
            if _hole(clause):
                hidden = True
            for conj in _conjuncts(clause):
                op = _op(conj)
                if op is None:
                    continue
                if op == "in":
                    target = conj.this
                elif isinstance(conj, exp.Between):
                    target = conj.this
                else:
                    a, b = conj.this, conj.expression
                    target = a if not b.find(exp.Column) or _all_holes(b) else b if not a.find(exp.Column) else None
                    if target is None:
                        # col >= other.col (a correlated or cross-table range) still bounds nothing from constants
                        continue
                for c in target.find_all(exp.Column) if target is not None else []:
                    if not re.fullmatch(r"__qp\d+__", c.name or ""):
                        out.append({"column": c.name, "op": op if isinstance(target, exp.Column) or op == "range" else "other"})
    return out, hidden


def _all_holes(node: exp.Expression) -> bool:
    cols = list(node.find_all(exp.Column))
    return bool(cols) and all(re.fullmatch(r"__qp\d+__|__p_\w+__", c.name or "") for c in cols)


def _used_columns(scope: Scope, skip_join: int) -> tuple[dict[int, set[str]], bool]:
    """Columns of each side the statement reads outside the join condition of join `skip_join` (1-based side index):
    select list, WHERE, GROUP BY, ORDER BY, HAVING, QUALIFY and the other joins. `star`: a bare * reads every side."""
    used: dict[int, set[str]] = defaultdict(set)
    star = False
    sel = scope.select
    parts: list[exp.Expression] = list(sel.expressions)
    for key in ("where", "prewhere", "group", "having", "order", "qualify", "distinct", "limit"):
        if sel.args.get(key) is not None:
            parts.append(sel.args[key])
    for i, j in enumerate(scope.joins, start=1):
        if i != skip_join:
            for key in ("on", "using"):
                v = j.args.get(key)
                if isinstance(v, list):
                    parts.extend(v)
                elif v is not None:
                    parts.append(v)
    for p in sel.expressions:
        if isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star) and not p.table):
            star = True
        elif isinstance(p, exp.Column) and isinstance(p.this, exp.Star):
            s = scope.by_alias.get(p.table)
            if s is not None:
                used[s].add("*")
    for part in parts:
        if isinstance(part, exp.Identifier):     # USING (col) of another join: that column on both sides it joins
            for s in range(len(scope.sides)):
                if scope.sides[s].has_column(part.name):
                    used[s].add(part.name)
            continue
        for c in scope.own_columns(part):
            if not c.table and c.name in scope.by_alias and scope.sides[scope.by_alias[c.name]].alias == c.name:
                used[scope.by_alias[c.name]].add("*")      # the alias as a whole row (`fav IS DISTINCT FROM NULL`)
                continue
            s = scope.side_of(c)
            if s is not None:
                used[s].add(c.name)
            elif not c.table and c.name not in {p.alias_or_name for p in sel.expressions if isinstance(p, exp.Alias)}:
                used[-1].add(c.name)       # unqualified and not placed: any side whose columns are not known may own it
            if s is None and not c.table:
                for k, side in enumerate(scope.sides):       # an output alias of the select list, or a column nobody owns
                    if side.has_column(c.name) is not False and side.kind != "table":
                        used[k].add(c.name)
    return used, star


def _aggregated(sel: exp.Select) -> bool:
    return bool(sel.args.get("group")) or any(p.find(*AGG_FUNCS) for p in sel.expressions)


def _unique_on(side: Side, cols: set[str], book: Book, strictness: str) -> str | None:
    """How the side is known to hold at most one row per value of `cols` (the join columns), or None."""
    if not cols:
        return None
    if strictness == "ANY":
        return "ANY strictness: at most one row is joined"
    if side.kind == "table":
        t = book.get(side.table) or {}
        for u in t.get("unique") or []:
            if u and set(u) <= cols:
                return f"unique index on ({', '.join(u)})"
        return None
    first = side.query
    while isinstance(first, exp.Subquery):
        first = first.this
    if not isinstance(first, exp.Select):
        return None
    outs = {name: o["base"] or name for name, o in side.outputs.items()}
    group = first.args.get("group")
    if group is not None and group.expressions:
        keys = {g.name for g in group.expressions if isinstance(g, exp.Column)}
        if len(keys) == len(group.expressions):
            mapped = {name for name, base in outs.items() if base in keys and name in cols}
            if mapped and {outs.get(c, c) for c in cols} >= keys:
                return f"GROUP BY ({', '.join(sorted(keys))}) inside the subquery"
    sql = first.sql(dialect="clickhouse")
    m = re.search(r"\bLIMIT\s+1\s+BY\s+([\w\s,.]+?)(?:\s+LIMIT|\s+SETTINGS|$)", sql, re.I)
    if m:
        keys = {w.split(".")[-1].strip() for w in m.group(1).split(",")}
        if keys and {outs.get(c, c) for c in cols} >= keys:
            return f"LIMIT 1 BY ({', '.join(sorted(keys))}) inside the subquery"
    return None


def _rows(side: Side, book: Book) -> tuple[int | None, str]:
    if side.kind != "table":
        return None, ""
    t = book.get(side.table) or {}
    if t.get("rows") is not None:
        return t["rows"], t.get("source") or ""
    return None, ""


def analyze(sql: str, engine: str, book: Book, settings: dict | None = None) -> list[dict]:
    """The facts of every JOIN clause in a statement, each with its signals (before muting). Empty when it does not
    parse or does not join."""
    settings = settings or settings_of(None)
    tree, holes = sqlinfo.parse_tree(sql or "", engine)
    if tree is None:
        return []
    ctes = {c.alias_or_name: c.this for c in tree.find_all(exp.CTE)}
    out = []
    for n, sel in enumerate(s for s in tree.find_all(exp.Select)):
        if not sel.args.get("joins") or not (sel.args.get("from") or sel.args.get("from_")):
            continue
        scope = Scope(sel, ctes, book, holes, engine)
        if len(scope.sides) < 2:
            continue
        out.extend(_scope_facts(scope, n, tree, holes, settings))
    return out


def _side_facts(scope: Scope, i: int, filters: list[dict], used: set[str], book: Book, engine: str) -> dict:
    s = scope.sides[i]
    key, part, idx = _side_key(s, book, engine)
    rows, rows_from = _rows(s, book)
    return {"alias": s.alias, "kind": s.kind, "tables": s.base, "final": s.final, "rows": rows, "rows_from": rows_from,
            "key": key, "partition": part, **({"indexes": idx} if engine == "postgres" else {}),
            "filters": filters, "used": sorted(used)}


def _scope_facts(scope: Scope, n: int, tree: exp.Expression, holes: list[str], settings: dict) -> list[dict]:
    engine, book = scope.engine, scope.book
    sel = scope.select
    where = [*(_conjuncts(sel.args.get("where"))), *(_conjuncts(sel.args.get("prewhere")))]
    where_hidden = any(_hole(c) for c in where)
    # filters per side, from the WHERE, from each join's ON and from inside a derived side
    filt: dict[int, list[dict]] = defaultdict(list)
    pairs: list[tuple[int, str, int, str, int]] = []     # (side, col, side, col, join index or 0 for WHERE)
    for conj in where:
        for s, col, op in _filters_in(conj, scope):
            filt[s].append({"column": col, "op": op, "from": "where"})
        for p in _pairs_in(conj, scope):
            pairs.append((*p, 0))
    on_hidden: dict[int, bool] = {}
    for k, j in enumerate(scope.joins, start=1):
        on = j.args.get("on")
        on_hidden[k] = bool(on is not None and _hole(on))
        for conj in _conjuncts(on):
            for s, col, op in _filters_in(conj, scope):
                filt[s].append({"column": col, "op": op, "from": "on"})
            for p in _pairs_in(conj, scope):
                pairs.append((*p, k))
        for ident in j.args.get("using") or []:
            name = ident.name if hasattr(ident, "name") else str(ident)
            left = next((i for i in range(k) if scope.sides[i].has_column(name) is not False), 0)
            pairs.append((left, name, k, name, k))
    inner_hidden: dict[int, bool] = {}
    for i, s in enumerate(scope.sides):
        got, hidden = _inner_filters(s, settings)
        inner_hidden[i] = hidden
        for f in got:
            filt[i].append({**f, "from": "inner"})
    # each filter's dimensions on its side
    for i, s in enumerate(scope.sides):
        keyed = _keyed_columns(s, book, engine)
        for f in filt[i]:
            base = s.base_column(f["column"]) if f["from"] != "inner" else f["column"]
            f["dims"] = _dim(base or f["column"], s.columns.get(base or "", ""), keyed, settings)
    aggregate = _aggregated(sel)
    facts = []
    for k, j in enumerate(scope.joins, start=1):
        side = (j.args.get("side") or "").upper()
        kind = (j.args.get("kind") or "").upper()
        strict = kind if kind in ("ANY", "ALL", "ASOF", "SEMI", "ANTI") else ""
        jtype = side or ("CROSS" if kind == "CROSS" else "INNER" if kind in ("", "INNER", "ANY", "ALL", "ASOF") else kind)
        if kind in ("SEMI", "ANTI") and not side:
            jtype = kind
        if not j.args.get("on") and not j.args.get("using") and kind != "CROSS" and not side and not any(p[4] == 0 for p in pairs):
            jtype = "CROSS"
        keys = [{"left_side": p[0], "left": p[1], "right_side": p[2], "right": p[3]} for p in pairs
                if (p[4] == k) or (p[4] == 0 and k in (p[0], p[2]))]
        joined_cols = {p["right"] if p["right_side"] == k else p["left"] for p in keys if k in (p["left_side"], p["right_side"])}
        used, star = _used_columns(scope, k)
        others = list(range(k))        # the sides before it
        fact = {
            "scope": n, "position": k, "type": jtype, "strictness": strict, "global": bool(j.args.get("global_") or j.args.get("global")),
            "keys": [{"driving": p["left"] if p["right_side"] == k else p["right"], "joined": p["right"] if p["right_side"] == k else p["left"],
                      "driving_side": p["left_side"] if p["right_side"] == k else p["right_side"]} for p in keys],
            "aggregate_after": aggregate, "star": star,
            "driving": _side_facts(scope, 0, filt[0], used.get(0, set()) | (set() if not star else {"*"}), book, engine),
            "joined": _side_facts(scope, k, filt[k], used.get(k, set()) | (set() if not star else {"*"}), book, engine),
            "hidden": {"where": where_hidden, "on": on_hidden.get(k, False), "inner": inner_hidden.get(k, False),
                       "driving_inner": any(inner_hidden.get(i) for i in others),
                       "dropped": bool(tree.meta.get("dropped_holes")), "select": scope.select_hidden(), "names_joined": scope.mentions(k)},
            "sides": len(scope.sides),
        }
        fact["signals"] = _signals(fact, scope, k, others, filt, pairs, used, star, joined_cols, j, settings)
        facts.append(fact)
    return facts


# ---- signals ----------------------------------------------------------------------------------------------------------

def _signals(fact: dict, scope: Scope, k: int, others: list[int], filt: dict, pairs: list, used: dict, star: bool,
             joined_cols: set[str], j: exp.Join, settings: dict) -> list[dict]:
    engine, book = scope.engine, scope.book
    joined = scope.sides[k]
    out: list[dict] = []
    jtype, strict = fact["type"], fact["strictness"]
    jf = filt[k]
    hid = fact["hidden"]
    uncertain_join = hid["on"] or hid["inner"] or hid["dropped"] or hid["names_joined"] or (hid["where"] and jtype in ("INNER", "CROSS"))
    # what the statement reads of the joined side is not known: a run-time part names it, or builds the select list
    use_unknown = hid["select"] or hid["names_joined"] or scope.duplicate_alias

    # joined_side_unbounded: a tenant / time bound reaches the sides before it and not this one, whose key holds it; and,
    # for an INNER join, the other way round (the driving side read whole while the joined side has the bound)
    directions = [(k, others)] + ([(0, [k])] if jtype == "INNER" and k == 1 else [])
    for target, sources in directions:
        tside = scope.sides[target]
        tkeyed = _keyed_columns(tside, book, engine)
        tfilt = filt[target]
        tcols = {p["joined"] if target == k else p["driving"] for p in fact["keys"]}
        for dim in ("tenant", "time"):
            bound = [(i, f) for i in sources for f in filt[i] if dim in f["dims"] and f["op"] != "other"]
            hidden_bound = False
            if not bound and target == k and dim == "time" and settings["hidden_driving_bound"] and (hid["where"] or hid["driving_inner"]):
                hidden_bound = True        # the driving side's WHERE has a run-time part, which may be its time bound
            elif not bound:
                continue
            key_cols = sorted(c for c in tkeyed if dim in _dim(c, tside.columns.get(c, ""), set(), settings))
            if not key_cols or any(dim in f["dims"] for f in tfilt):
                continue
            if engine == "postgres":
                # an index that leads with the join columns serves the join row by row (nested loop): the bound is not needed
                _, _, idx = _side_key(tside, book, engine)
                if any(i and i[0] in tcols for i in idx):
                    continue
            implied = []
            for i, f in bound:
                for p in fact["keys"]:
                    src_col, dst_col = (p["driving"], p["joined"]) if target == k else (p["joined"], p["driving"])
                    if (target == k and p["driving_side"] != i) or (target != k and i != k):
                        continue
                    src = scope.sides[i]
                    if src.base_column(src_col) in (f["column"], src.base_column(f["column"])) and \
                            (tside.base_column(dst_col) or dst_col) in key_cols:
                        implied.append({"source_side": i, "source_column": f["column"], "target_side": target,
                                        "target_column": dst_col, "op": f["op"], "from": f["from"]})
            # the bound is a WHERE / ON comparison the join condition carries over to a table side: ClickHouse applies it to
            # that side by itself (measured on 24.8 and 25.8, INNER and LEFT JOIN: the same granules are read with and without)
            applies = bool(implied) and tside.kind == "table" and all(x["from"] in ("where", "on") for x in implied) and \
                {f["column"] for _, f in bound} <= {x["source_column"] for x in implied}
            out.append({"signal": "joined_side_unbounded", "dim": dim, "uncertain": bool(uncertain_join or hidden_bound),
                        "evidence": {"side": "joined" if target == k else "driving", "engine_applies": applies,
                                     "driving_filters": sorted({f["column"] for _, f in bound}) or ["(a run-time part)"],
                                     "joined_key_columns": key_cols, "joined_tables": tside.base, "implied_by_join_key": implied,
                                     "join_key_columns": sorted(tcols)}})
    if True:
        if engine == "clickhouse" and joined.kind == "table" and fact["keys"]:
            t = book.get(joined.table) or {}
            key = t.get("key") or []
            lead = [c for c in key[:max(len(joined_cols), 1)]]
            tenant_only = all("tenant" in _dim(c, joined.columns.get(c, ""), set(), settings) for c in lead)
            if lead and set(lead) <= joined_cols and not any(f["column"] in lead for f in jf) and not tenant_only:
                # the driving side is pinned to a few rows: an equality on a column of its own key that is not a tenant or a time
                pinned = [f for i in others for f in filt[i] if f["op"] in ("eq", "in")
                          and ("key" in f["dims"] or re.search(settings["id_columns"], f["column"], re.I))
                          and not {"tenant", "time"} & set(f["dims"])]
                # a pinned WHERE / ON column the condition equates with a key column: the engine carries that value over itself
                carried = {p["joined"] for p in fact["keys"] for f in pinned
                           if f["from"] in ("where", "on") and p["driving"] == f["column"]}
                if pinned:
                    out.append({"signal": "joined_side_unbounded", "dim": "join_key", "uncertain": bool(uncertain_join),
                                "evidence": {"side": "joined", "engine_applies": bool(carried) and set(lead) <= carried | {
                                                 c for c in lead if "tenant" in _dim(c, joined.columns.get(c, ""), set(), settings)},
                                             "driving_filters": sorted({f["column"] for f in pinned}), "joined_key_columns": lead,
                                             "joined_tables": joined.base, "implied_by_join_key": [],
                                             "join_key_columns": sorted(joined_cols),
                                             "note": "the joined table's sorting key is reached by the join condition only, and a hash join does not use it"}})

    # filter_after_join: a WHERE filter on a subquery side's column, applied after the join
    if joined.kind in ("subquery", "cte") or scope.sides[0].kind in ("subquery", "cte"):
        for i in (0, k):
            s = scope.sides[i]
            if s.kind not in ("subquery", "cte"):
                continue
            inner_cols = {f["column"] for f in filt[i] if f["from"] == "inner"}
            for f in filt[i]:
                if f["from"] != "where" or f["op"] == "other":
                    continue
                o = s.outputs.get(f["column"]) or ({"base": f["column"], "aggregate": False} if "*" in s.outputs else None)
                if o is None or o["aggregate"] or not o["base"] or o["base"] in inner_cols:
                    continue
                why = _push_blocked(s, i, k, jtype, scope)
                out.append({"signal": "filter_after_join", "uncertain": False,
                            "evidence": {"side": "driving" if i == 0 else "joined", "column": f["column"], "base_column": o["base"],
                                         "op": f["op"], "pushable": not why, "why_not": why or ""}})

    # join_for_one_column / unused_left_join
    # an INNER join's columns hold the driving side's values: reading them does not need the joined side (on a LEFT JOIN
    # they are NULL where nothing matched, so `j.id IS NULL` does read it)
    give = {c for c in used.get(k, set()) if c != "*" and not (jtype == "INNER" and c in joined_cols)}
    # a column nobody could be sure of (unqualified, and the side's columns are not known) may be this side's
    if any(joined.has_column(c) is not False for c in used.get(-1, set())):
        use_unknown = True
    if not star and not use_unknown and "*" not in used.get(k, set()) and jtype in ("INNER", "LEFT") and strict not in ("SEMI", "ANTI"):
        rows, _ = _rows(joined, book)
        own_bound = bool(jf)
        # with no size known, "big" is a table this statement leaves unbounded whose definition keys it by time (a fact
        # table): a side nothing describes (a CTE built elsewhere, a run-time name) is never called big
        known = bool(joined.base) and all(book.get(b) for b in joined.base)
        fact_like = known and any(
            "time" in _dim(c, joined.columns.get(c, ""), set(), settings) for c in _keyed_columns(joined, book, engine))
        # a subquery that aggregates a fact table makes one row per key over its whole window, bounded or not
        aggregating = joined.kind in ("subquery", "cte") and any(o["aggregate"] for o in joined.outputs.values())
        big = rows >= settings["big_table_rows"] if rows is not None else (fact_like and (not own_bound or aggregating))
        if jtype == "LEFT" and not give:
            unique = _unique_on(joined, joined_cols, book, strict)
            out.append({"signal": "unused_left_join", "uncertain": bool(hid["where"] or hid["dropped"]),
                        "evidence": {"joined_tables": joined.base, "join_key_columns": sorted(joined_cols),
                                     "unique_on_join_key": unique or "", "can_multiply_rows": not unique}})
        elif len(give) <= settings["one_column_max"] and big and not (engine == "postgres" and settings["postgres_needs_size"] and rows is None):
            in_where = {c for c in give if _only_in_where(c, k, scope)}
            out.append({"signal": "join_for_one_column", "uncertain": False,
                        "evidence": {"joined_tables": joined.base, "columns": sorted(give), "as_filter_only": bool(give) and give == in_where or not give,
                                     "rows": rows, "own_bound": own_bound, "join_key_columns": sorted(joined_cols)}})

    # big_table_on_build_side (ClickHouse: the right side of a hash join is the one held in memory)
    if engine == "clickhouse" and jtype in ("INNER", "LEFT", "CROSS") and strict != "ASOF":
        left, right = scope.sides[0], joined
        lr, _ = _rows(left, book)
        rr, _ = _rows(right, book)
        basis = ""
        # sizes from the real catalog only: the statement's shape alone (a small subquery on the left) is not enough
        if lr is not None and rr is not None and lr > 0 and rr >= lr * settings["build_side_ratio"]:
            basis = "catalog rows"
        if basis:
            out.append({"signal": "big_table_on_build_side", "uncertain": False,
                        "evidence": {"left_rows": lr, "right_rows": rr, "basis": basis, "right_tables": right.base, "left_kind": left.kind}})

    # aggregate_after_join: the aggregates read one side only; the other side gives only grouping keys
    if fact["aggregate_after"] and jtype in ("INNER", "LEFT"):
        agg_sides: set[int] = set()
        for p in scope.select.expressions:
            for a in p.find_all(*AGG_FUNCS):
                for c in scope.own_columns(a):
                    s = scope.side_of(c)
                    if s is not None:
                        agg_sides.add(s)
        driving = scope.sides[0]
        driving_grouped = driving.kind in ("subquery", "cte") and any(o["aggregate"] for o in driving.outputs.values())
        group = scope.select.args.get("group")
        group_cols = {c.name for c in scope.own_columns(group)} if group is not None else set()
        if agg_sides == {0} and not driving_grouped and give <= group_cols and not use_unknown:
            rows, _ = _rows(joined, book)
            if not (engine == "postgres" and settings["postgres_needs_size"] and rows is None):
                out.append({"signal": "aggregate_after_join", "uncertain": False,
                            "evidence": {"aggregated_side": "driving" if 0 in agg_sides else "other", "joined_gives": sorted(give),
                                         "joined_tables": joined.base}})
    if not settings["keep_uncertain"]:
        out = [s for s in out if not s.get("uncertain")]
    return out


def _only_in_where(col: str, k: int, scope: Scope) -> bool:
    sel = scope.select
    for p in sel.expressions:
        for c in scope.own_columns(p):
            if c.name == col and scope.side_of(c) == k:
                return False
    for key in ("group", "order", "having"):
        v = sel.args.get(key)
        if v is not None and any(c.name == col and scope.side_of(c) == k for c in scope.own_columns(v)):
            return False
    return True


def _push_blocked(side: Side, i: int, k: int, jtype: str, scope: Scope) -> str:
    """Why a WHERE filter on this subquery side can not be moved inside it with the same rows ("" when it can)."""
    if i == k and jtype in ("LEFT", "FULL"):
        return "the filtered side is the null side of an outer join"
    if i == 0 and jtype in ("RIGHT", "FULL"):
        return "the filtered side is the null side of an outer join"
    q = side.query
    while isinstance(q, exp.Subquery):
        q = q.this
    if not isinstance(q, exp.Select):
        return "the subquery is a UNION"
    if q.args.get("limit") is not None or q.args.get("offset") is not None:
        return "the subquery has a LIMIT"
    if re.search(r"\bLIMIT\s+\d+\s+BY\b", q.sql(dialect="clickhouse"), re.I):
        return "the subquery has LIMIT BY"
    if q.find(exp.Window):
        return "the subquery has a window function"
    if isinstance(q.args.get("distinct"), exp.Distinct) and q.args["distinct"].args.get("on"):
        return "the subquery has DISTINCT ON"
    if q.args.get("joins"):
        return "the subquery joins: which table the column belongs to is not decided here"
    if side.kind == "cte":
        refs = sum(1 for t in scope.select.root().find_all(exp.Table) if t.name == side.alias or t.name == (side.node.name if isinstance(side.node, exp.Table) else ""))
        if refs > 1:
            return "the CTE is read more than once"
    return ""


# ---- variants ---------------------------------------------------------------------------------------------------------

def _rebuild(tree: exp.Expression, holes: list[str], engine: str) -> str:
    return sqlinfo.restore(tree.sql(dialect=engine or None), holes)


def variants(sql: str, engine: str, book: Book, facts: list[dict], settings: dict) -> list[dict]:
    """Mechanical rewrites whose sameness follows from the statement and the keys: [{kind, rewrite, sql, setup_sql,
    same_results, change, tradeoffs, signal, position, scope}]. None for a statement with run-time parts."""
    tree0, holes = sqlinfo.parse_tree(sql or "", engine)
    if tree0 is None or holes or sqlinfo.to_parsable(sql)[0] != sql:
        return []          # a run-time part or driver placeholders: the benchmark could not run it as it is
    wanted = set(settings["variants"])
    out = []
    for f in facts:
        for sig in f["signals"]:
            got = None
            if sig["signal"] == "joined_side_unbounded" and sig["evidence"]["implied_by_join_key"] and "push_bound" in wanted:
                got = _push_bound(tree0, engine, book, f, sig, holes, settings, sql)
            elif sig["signal"] == "filter_after_join" and sig["evidence"]["pushable"] and "push_filter" in wanted:
                got = _push_filter(tree0, engine, book, f, sig, holes, settings, sql)
            elif sig["signal"] == "unused_left_join" and sig["evidence"]["unique_on_join_key"] and "drop_unused_left_join" in wanted:
                got = _drop_join(tree0, engine, book, f, holes, settings)
            elif sig["signal"] == "big_table_on_build_side" and f["type"] == "INNER" and f["sides"] == 2 and not f["star"] \
                    and not f["strictness"] and "swap_sides" in wanted:
                got = _swap(tree0, engine, book, f, holes, settings)
            if got and got["sql"] and not sqlinfo_same(got["sql"], sql) and all(not sqlinfo_same(got["sql"], v["sql"]) for v in out):
                out.append({**got, "signal": sig["signal"], "scope": f["scope"], "position": f["position"]})
    return out


def sqlinfo_same(a: str, b: str) -> bool:
    return " ".join((a or "").split()).rstrip(";") == " ".join((b or "").split()).rstrip(";")


def _scope_of(tree: exp.Expression, n: int, engine: str, book: Book, holes: list[str], settings: dict) -> Scope | None:
    ctes = {c.alias_or_name: c.this for c in tree.find_all(exp.CTE)}
    sel = next((s for i, s in enumerate(tree.find_all(exp.Select)) if i == n), None)
    if sel is None or not sel.args.get("joins"):
        return None
    return Scope(sel, ctes, book, holes, engine)


def _variant(kind: str, change: str, sql: str, tradeoffs: list[str]) -> dict:
    return {"kind": "rewrite", "rewrite": kind, "sql": sql, "setup_sql": [], "same_results": True, "change": change,
            "tradeoffs": tradeoffs, "source": "codecop"}   # read as the same: "qopt" (written before the rename)


# Text splices. A variant that only adds a predicate is written into the original text, so everything else stays as the
# code sends it; the parser's own printing of a whole statement can change functions and quoting.
STOP = {"AND", "OR", "WHERE", "PREWHERE", "ON", "HAVING", "GROUP_BY", "ORDER_BY", "LIMIT", "SETTINGS", "UNION", "QUALIFY", "WINDOW",
        "FORMAT", "SEMICOLON", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "USING", "EXCEPT", "INTERSECT", "OFFSET", "SELECT"}


def _tokens(sql: str, engine: str) -> list:
    import sqlglot
    return list(sqlglot.tokenize(sql, read=engine or None))


def _starts(node: exp.Expression) -> list[int]:
    return [i.meta["start"] for i in node.find_all(exp.Identifier) if isinstance(i.meta.get("start"), int)]


def _span(toks: list, conj: exp.Expression) -> tuple[int, int] | None:
    """Where a conjunct is in the text: from the boundary before its first identifier to the one after it."""
    starts = _starts(conj)
    if not starts:
        return None
    first = min(starts)
    i = next((n for n, t in enumerate(toks) if t.start >= first), None)
    if i is None:
        return None
    depth, b = 0, i - 1
    while b >= 0:
        name = toks[b].token_type.name
        if name == "R_PAREN":
            depth += 1
        elif name == "L_PAREN":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and name in STOP:
            break
        b -= 1
    begin = toks[b + 1].start
    depth, between, e = 0, False, i
    while e < len(toks):
        name = toks[e].token_type.name
        if name == "L_PAREN":
            depth += 1
        elif name == "R_PAREN":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and name == "BETWEEN":
            between = True
        elif depth == 0 and name == "AND" and between:
            between = False
        elif depth == 0 and name in STOP:
            break
        e += 1
    finish = toks[e - 1].end + 1
    return (begin, finish) if begin < finish else None


def _swap_columns(sql: str, span: tuple[int, int], conj: exp.Expression, swap) -> str | None:
    """The conjunct's text with each column `swap(column)` names replaced (None: left as it is)."""
    text = sql[span[0]:span[1]]
    edits = []
    for c in conj.find_all(exp.Column):
        new = swap(c)
        if new is None:
            continue
        ids = [x for x in (c.args.get("table"), c.this) if isinstance(x, exp.Identifier) and isinstance(x.meta.get("start"), int)]
        if not ids:
            return None
        a, b = min(x.meta["start"] for x in ids), max(x.meta["end"] for x in ids) + 1
        if c.this.quoted:
            b += 1
        if isinstance(c.args.get("table"), exp.Identifier) and c.args["table"].quoted:
            a -= 1
        edits.append((a - span[0], b - span[0], new))
    if not edits:
        return None
    for a, b, new in sorted(edits, reverse=True):
        text = text[:a] + new + text[b:]
    return text


def _insert_point(toks: list, clause: exp.Expression, kinds: tuple[str, ...]) -> int | None:
    """The offset right after the keyword (WHERE, ON) that opens `clause`."""
    starts = _starts(clause)
    if not starts:
        return None
    first = min(starts)
    kw = [t for t in toks if t.token_type.name in kinds and t.end < first]
    return kw[-1].end + 1 if kw else None


def _top_or(node: exp.Expression | None) -> bool:
    node = node.this if isinstance(node, (exp.Where, exp.Having, exp.PreWhere)) else node
    return isinstance(node, exp.Or)


def _splice(sql: str, at: int, pred: str) -> str:
    return sql[:at] + " " + pred + " AND" + sql[at:]


def _push_bound(tree0, engine, book, f, sig, holes, settings, sql="") -> dict | None:
    scope = _scope_of(tree0, f["scope"], engine, book, holes, settings)
    if scope is None or not sql:
        return None
    toks = _tokens(sql, engine)
    k = f["position"]
    join = scope.joins[k - 1]
    found: list[tuple[int, str]] = []
    for imp in sig["evidence"]["implied_by_join_key"]:
        s_i, t_i = imp["source_side"], imp["target_side"]
        src, tgt = scope.sides[s_i], scope.sides[t_i]
        if t_i == 0 and f["type"] != "INNER":
            continue            # the preserved side of an outer join keeps its rows whatever the other side holds
        # the bound as written: a WHERE conjunct on the source side, or one of the source subquery's own WHERE / PREWHERE
        drive, swap = None, None
        for conj in [*(_conjuncts(scope.select.args.get("where"))), *(_conjuncts(scope.select.args.get("prewhere")))]:
            fs = _filters_in(conj, scope)
            if fs and all(s == s_i for s, _, _ in fs) and any(c == imp["source_column"] for _, c, _ in fs):
                drive, swap = conj, (lambda c, col=imp["source_column"]: c.name == col and scope.side_of(c) == s_i)
                break
        if drive is None and src.kind in ("subquery", "cte"):
            q = src.query
            while isinstance(q, exp.Subquery):
                q = q.this
            base = src.base_column(imp["source_column"])
            # every row the subquery returns passed its WHERE / PREWHERE (a LIMIT or GROUP BY after it keeps that true)
            if isinstance(q, exp.Select) and base and not q.args.get("joins"):
                for clause in (q.args.get("prewhere"), q.args.get("where")):
                    if clause is None or _top_or(clause):
                        continue
                    for conj in _conjuncts(clause):
                        cols = [c for c in conj.find_all(exp.Column) if not re.fullmatch(r"__qp\d+__", c.name or "")]
                        if _op(conj) in ("eq", "in", "range") and cols and all(c.name == base for c in cols) and isinstance(conj.this, exp.Column):
                            drive, swap = conj, (lambda c, col=base: c.name == col)
                            break
                    if drive is not None:
                        break
        if drive is None:
            continue
        span = _span(toks, drive)
        if span is None:
            continue
        target = f"{tgt.alias}.{imp['target_column']}" if tgt.kind == "table" else (tgt.base_column(imp["target_column"]) or imp["target_column"])
        pred = _swap_columns(sql, span, drive, lambda c: target if swap(c) else None)
        if pred is None:
            continue
        if tgt.kind == "table" and (f["type"] == "INNER" or t_i == 0):
            clause, kinds = scope.select.args.get("where") or scope.select.args.get("prewhere"), ("WHERE", "PREWHERE")
        elif tgt.kind == "table" and f["type"] == "LEFT":
            clause, kinds = join.args.get("on"), ("ON",)
        elif tgt.kind in ("subquery", "cte"):
            q = tgt.query
            while isinstance(q, exp.Subquery):
                q = q.this
            if not isinstance(q, exp.Select) or _push_blocked_inner(q) or q.args.get("joins"):
                continue
            clause, kinds = q.args.get("where") or q.args.get("prewhere"), ("WHERE", "PREWHERE")
        else:
            continue
        if clause is None or _top_or(clause):
            continue
        at = _insert_point(toks, clause, kinds)
        if at is None:
            continue
        if pred not in [p for _, p in found]:
            found.append((at, pred))
    if not found:
        return None
    text = sql
    for at in sorted({a for a, _ in found}, reverse=True):      # right to left: an earlier offset does not move
        text = _splice(text, at, " AND ".join(p for a, p in found if a == at))
    side = "joined" if sig["evidence"].get("side", "joined") == "joined" else "driving"
    return _variant("push_bound", f"The {('driving' if side == 'joined' else 'joined')} side's bound also reaches the {side} side "
                    f"through the join key: {' AND '.join(p for _, p in found)}", text, ["code_change"])


def _push_blocked_inner(q: exp.Select) -> str:
    if q.args.get("limit") is not None or q.find(exp.Window) or re.search(r"\bLIMIT\s+\d+\s+BY\b", q.sql(dialect="clickhouse"), re.I):
        return "limited"
    return ""


def _push_filter(tree0, engine, book, f, sig, holes, settings, sql="") -> dict | None:
    scope = _scope_of(tree0, f["scope"], engine, book, holes, settings)
    if scope is None or not sql:
        return None
    toks = _tokens(sql, engine)
    ev = sig["evidence"]
    i = 0 if ev["side"] == "driving" else f["position"]
    q = scope.sides[i].query
    while isinstance(q, exp.Subquery):
        q = q.this
    if not isinstance(q, exp.Select) or q.args.get("where") is None or _top_or(q.args["where"]):
        return None
    group = q.args.get("group")
    if group is not None and ev["base_column"] not in {g.name for g in group.expressions if isinstance(g, exp.Column)}:
        return None
    conjs = [*(_conjuncts(scope.select.args.get("where"))), *(_conjuncts(scope.select.args.get("prewhere")))]
    for conj in conjs:
        fs = _filters_in(conj, scope)
        if not fs or not all(s == i and c == ev["column"] for s, c, _ in fs):
            continue
        span = _span(toks, conj)
        at = _insert_point(toks, q.args["where"], ("WHERE",))
        if span is None or at is None:
            return None
        pred = _swap_columns(sql, span, conj, lambda c: ev["base_column"] if c.name == ev["column"] and scope.side_of(c) == i else None)
        if pred is None:
            return None
        return _variant("push_filter", f"The filter {sql[span[0]:span[1]]} also applies inside the subquery, before the join",
                        _splice(sql, at, pred), ["code_change"])
    return None


def _drop_join(tree0, engine, book, f, holes, settings) -> dict | None:
    tree = tree0.copy()
    scope = _scope_of(tree, f["scope"], engine, book, holes, settings)
    if scope is None:
        return None
    join = scope.joins[f["position"] - 1]
    name = scope.sides[f["position"]].alias
    joins = [j for j in scope.select.args["joins"] if j is not join]
    scope.select.set("joins", joins or None)
    return _variant("drop_unused_left_join", f"The LEFT JOIN of {name} is removed: none of its columns is read, and it holds one row per join key",
                    _rebuild(tree, holes, engine), ["code_change"])


def _swap(tree0, engine, book, f, holes, settings) -> dict | None:
    tree = tree0.copy()
    scope = _scope_of(tree, f["scope"], engine, book, holes, settings)
    if scope is None or len(scope.sides) != 2:
        return None
    source = scope.select.args.get("from") or scope.select.args.get("from_")
    join = scope.joins[0]
    left, right = source.this.copy(), join.this.copy()
    source.set("this", right)
    join.set("this", left)
    return _variant("swap_sides", f"The two sides change places, so the smaller one ({scope.sides[0].alias}) is the hash table (the right side)",
                    _rebuild(tree, holes, engine), ["code_change"])


# ---- the whole inventory ----------------------------------------------------------------------------------------------

def tier_of(s: dict, engine: str, settings: dict) -> str:
    """`shown` (a finding; a mechanical variant is benchmarked), `agent` (in the rank prompt only) or `muted` (counted)."""
    name = s["signal"]
    shown = set(settings["shown"].get(engine) or [])
    agent = set(settings["agent"].get(engine) or [])
    if name == "joined_side_unbounded" and (s.get("evidence") or {}).get("engine_applies") and engine in settings["engine_applies_implied"]:
        return "muted"
    if name in shown and not (name == "unused_left_join" and settings["unused_left_join_needs_unique"]
                              and (not (s.get("evidence") or {}).get("unique_on_join_key") or s.get("uncertain"))):
        return "shown"
    return "agent" if name in agent or name in shown else "muted"


def _statements(inventory: dict, engine: str, observed: dict | None):
    """(id, sql, sql_from, located, site) for every SELECT that may join: call sites, and observed production statements."""
    from .observed import sql_from_of
    for c in inventory.get("call_sites") or []:
        if c.get("engine") != engine or c.get("statement") != "select" or not c.get("sql") or c.get("is_test"):
            continue
        if not re.search(r"\bJOIN\b", c["sql"], re.I) and not re.search(r"\bFROM\b[^()]*,", c["sql"], re.I):
            continue
        yield c["id"], c["sql"], sql_from_of({}, c), "site", c
    for cand in (observed or {}).get("candidates") or []:
        if (observed or {}).get("engine", engine) != engine or not re.search(r"\bJOIN\b", cand.get("baseline_sql") or "", re.I):
            continue
        yield cand["finding"], cand["baseline_sql"], "query_log", cand.get("located") or "none", None


def scan(inventory: dict, engine: str, *, facts=None, settings: dict | None = None, observed: dict | None = None,
         rank: dict | None = None) -> dict:
    """joins.json: every join statement of one engine with its facts and signals, the tables joined by many statements,
    the statements made candidates (with mechanical variants), and the ones that go to the agent."""
    settings = settings or settings_of(None)
    book = Book(inventory, facts, engine)
    load = facts.site_load(engine, located=True) if facts else {}
    shown = set(settings["shown"].get(engine) or [])
    agent = set(settings["agent"].get(engine) or [])

    def tier(s: dict) -> str:
        return tier_of(s, engine, settings)

    observed_load = {c["finding"]: {k: (c.get("observed") or {}).get(k) for k in ("executions", "read_bytes", "share_of_read_bytes")}
                     for c in (observed or {}).get("candidates") or [] if (c.get("observed") or {}).get("read_bytes") is not None}
    statements = []
    joined_by: dict[str, set[str]] = defaultdict(set)
    seen_sql: dict[str, str] = {}
    for sid, sql, sql_from, located, site in _statements(inventory, engine, observed):
        h = (site or {}).get("sql_hash") or sid
        try:
            facts_ = analyze(sql, engine, book, settings)
        except (RecursionError, ValueError, AttributeError, TypeError, KeyError, IndexError):
            continue          # a statement the analysis can not read is left out, never guessed
        if not facts_:
            continue
        for f in facts_:
            for t in f["joined"]["tables"]:
                joined_by[_short(t)].add(h)
        if h in seen_sql:
            continue          # the same SQL at another call site: counted once
        seen_sql[h] = sid
        # measured load: the call site's from the matched query log, or an observed statement's own shape
        row = load.get(sid) if site is not None else (observed_load.get(sid) or None)
        signals = []
        for f in facts_:
            for s in f["signals"]:
                t = tier(s)
                s["tier"] = t
                signals.append({**s, "position": f["position"], "scope": f["scope"], "tier": t, "shown": t == "shown"})
        statements.append({"id": sid, "sql_hash": h, "sql_from": sql_from, "located": located,
                           "file": (site or {}).get("file", ""), "line": (site or {}).get("line", 0),
                           "tables": (site or {}).get("tables") or [], "joins": facts_, "signals": signals,
                           **({"load": {k: row.get(k) for k in ("executions", "read_bytes", "share_of_read_bytes") if k in row}} if row else {}),
                           "_sql": sql})
    # dimension_join_repeated (evidence only): a table the real catalog says is small, joined by many statements. Without a
    # catalog nothing says a table is small: a table joined on its unique key is often a lookup by id, not a dimension
    dims = []
    for t, hashes in joined_by.items():
        info = book.get(t) or {}
        rows = info.get("rows")
        if len(hashes) >= settings["dimension_min_statements"] and rows is not None and rows <= settings["dimension_max_rows"]:
            d = {"signal": "dimension_join_repeated", "table": info.get("name") or t, "statements": len(hashes), "rows": rows,
                 "basis": "catalog rows"}
            d["tier"] = tier(d) if "dimension_join_repeated" in shown | agent else "muted"
            d["shown"] = d["tier"] == "shown"
            dims.append(d)
    dims.sort(key=lambda d: -d["statements"])
    for st in statements:
        mine = [{**f, "signals": [s for s in f["signals"] if s["tier"] == "shown"]} for f in st["joins"]]
        st["variants"] = variants(st["_sql"], engine, book, mine, settings) if any(s["shown"] for s in st["signals"]) else []
    rank_ids = {c["id"]: c["finding"] for c in (rank or {}).get("candidates") or []}
    statements.sort(key=lambda s: (-(s.get("load") or {}).get("read_bytes", 0) if s.get("load") else 0, s["file"], s["line"]))
    cands, agent_queue = [], []
    for st in statements:
        st["rank_finding"] = rank_ids.get(st["id"], "")
        if st["variants"]:
            cands.append(st)
        if any(s["tier"] in ("shown", "agent") and s["signal"] in AGENT_SIGNALS for s in st["signals"]):
            agent_queue.append(st["id"])
    if settings["max_candidates"]:
        cands = cands[:int(settings["max_candidates"])]
    counts = Counter(s["signal"] for st in statements for s in st["signals"])
    by_tier = Counter(f"{s['signal']}:{s['tier']}" for st in statements for s in st["signals"])
    by_dim = Counter(f"{s['signal']}:{s.get('dim')}" for st in statements for s in st["signals"] if s.get("dim"))
    for st in statements:
        st.pop("_sql", None)
    return {"schema_version": SCHEMA_VERSION, "engine": engine, "settings": settings,
            "summary": {"join_statements": len(statements),
                        "with_signal": sum(1 for s in statements if any(x["shown"] for x in s["signals"])),
                        "for_agent": len(agent_queue), "with_variants": len(cands),
                        "signals": dict(counts), "signal_tiers": dict(by_tier), "signal_dims": dict(by_dim),
                        "muted": sorted({s["signal"] for st in statements for s in st["signals"] if s["tier"] == "muted"}),
                        "dimension_tables": len(dims), "sizes_from": "real catalog" if facts else "none (schema only)"},
            "statements": statements, "dimension_tables": dims,
            "candidates": [s["id"] for s in cands], "agent": agent_queue}


# ---- what the agent is shown ------------------------------------------------------------------------------------------

SIGNAL_TEXT = {
    "joined_side_unbounded": "the joined side is read without the {dim} bound the driving side has ({filters}); its key holds {key}",
    "filter_after_join": "a filter on {column} applies after the join, outside the subquery that reads it"
                         " ({why})",
    "join_for_one_column": "the joined table ({tables}) gives {n} column(s) to the result ({columns}){filter}",
    "big_table_on_build_side": "the right (hash-build) side {tables} is the bigger one ({basis})",
    "aggregate_after_join": "the aggregates read one side only; the join to {tables} multiplies rows before they are aggregated",
    "unused_left_join": "LEFT JOIN of {tables} whose columns are never read ({unique})",
}


def signal_text(s: dict) -> str:
    ev = s.get("evidence") or {}
    name = s["signal"]
    if name == "joined_side_unbounded":
        side = ev.get("side") or "joined"
        other = "driving" if side == "joined" else "joined"
        text = (f"the {side} side ({', '.join(ev.get('joined_tables') or [])}) is read without the {s.get('dim')} bound the {other} side has "
                f"({', '.join(ev.get('driving_filters') or [])}); its key holds {', '.join(ev.get('joined_key_columns') or [])}")
        if s.get("dim") == "join_key":
            text = (f"the joined table's sorting key ({', '.join(ev.get('joined_key_columns') or [])}) is reached only through the join "
                    f"condition while the driving side is pinned ({', '.join(ev.get('driving_filters') or [])}); a hash join reads it whole")
        if ev.get("implied_by_join_key"):
            text += "; the join condition equates them, so copying the bound gives the same rows"
            if ev.get("engine_applies"):
                text += " (ClickHouse applies this one by itself)"
    elif name == "filter_after_join":
        text = SIGNAL_TEXT[name].format(column=ev.get("column"), why="it can move inside" if ev.get("pushable") else ev.get("why_not"))
    elif name == "join_for_one_column":
        text = SIGNAL_TEXT[name].format(tables=", ".join(ev.get("joined_tables") or []), n=len(ev.get("columns") or []),
                                        columns=", ".join(ev.get("columns") or []) or "none",
                                        filter="; used as a filter only (IN / EXISTS gives the same rows when the key is unique)"
                                        if ev.get("as_filter_only") else "")
    elif name == "big_table_on_build_side":
        text = SIGNAL_TEXT[name].format(tables=", ".join(ev.get("right_tables") or []), basis=ev.get("basis"))
    elif name == "aggregate_after_join":
        text = SIGNAL_TEXT[name].format(tables=", ".join(ev.get("joined_tables") or []))
    elif name == "unused_left_join":
        text = SIGNAL_TEXT[name].format(tables=", ".join(ev.get("joined_tables") or []),
                                        unique=ev.get("unique_on_join_key") or "nothing says it holds one row per key: dropping it may change the row count")
    else:
        text = name
    return text + (" (a run-time part may add the bound)" if s.get("uncertain") else "")


def prompt_note(st: dict) -> str:
    """The join facts of one statement, one line per signal shown or handed to the agent, for the rank prompt."""
    lines = [f"- join {s['position']}: {s['signal']}: {signal_text(s)}" for s in st.get("signals") or []
             if s.get("tier") in ("shown", "agent")]
    return ("join signals (computed by CodeCop from the parsed statement; judge them):\n" + "\n".join(lines)) if lines else ""


FOCUS_TEXT = """
## Focus: joins

Every query below joins, and CodeCop's static analysis flagged each join with the signals listed under it. For each one,
judge whether the join does more work than the result needs, and propose `rewrite` variants that return the same rows:
bound the joined side by the same tenant or time range as the driving side (only where the data guarantees it), move a
filter inside the subquery it applies to, replace a join used only for a filter or one column by `IN (subquery)` or a
dictionary lookup, aggregate before joining, put the smaller side on the right (ClickHouse builds the hash table from the
right side), or drop a join nothing reads. A rewrite that can multiply or drop rows is measured and rejected: say in
`assumptions` what makes it safe. Reject a query whose signals do not hold with the usual codes.
"""


def restrict(inventory: dict, doc: dict) -> dict:
    """The inventory with only the call sites whose join statement goes to the agent (doc["agent"]), each carrying its join
    note: what `codecop rank --focus join` ranks. A copy."""
    queued = set(doc.get("agent") or [])
    by_hash = {st["sql_hash"]: prompt_note(st) for st in doc.get("statements") or [] if st["id"] in queued}
    hashes = set(by_hash)
    out = dict(inventory)
    out["call_sites"] = [{**c, "join_note": by_hash.get(c.get("sql_hash"), "")} for c in inventory.get("call_sites") or []
                         if c.get("sql_hash") in hashes]
    return out


# ---- candidates for the benchmark -------------------------------------------------------------------------------------

def outcome_for(st: dict) -> dict:
    """The outcome of a join statement with signals that no candidate carries: what to do next."""
    from .blockers import JOIN_NEXT_STEP, outcome
    return outcome("not_judged", "join_not_asked", "run", {"next_step": JOIN_NEXT_STEP,
                                                           "signals": sorted({s["signal"] for s in st["signals"]
                                                                              if s.get("tier") in ("shown", "agent")})})


def finding_block(doc: dict, cand: dict, variants_: list[dict]) -> dict | None:
    """findings[].join: the signals of the finding's join statement (shown or for the agent) and its picture, with what
    CodeCop's own variant changes. None for a finding that is not a join statement CodeCop flagged."""
    st = next((s for s in doc.get("statements") or [] if s["id"] in (cand.get("id"), cand.get("finding"))), None)
    mine = [v for v in variants_ if v.get("join")]
    if st is None and not mine:
        return None
    best = next((v for v in mine if v.get("verdict") == "win"), None) or (mine[0] if mine else None)
    change = {**best, **best["join"]} if best else None
    sigs = [s for s in (st or {}).get("signals") or [] if s.get("tier") in ("shown", "agent")]
    if st is not None and not sigs and not mine:
        return None
    return {"signals": [{k: s.get(k) for k in ("signal", "dim", "tier", "uncertain", "position", "evidence")} for s in sigs]
            or [{"signal": v["join"]["signal"], "tier": "shown", "position": v["join"]["position"]} for v in mine],
            "drawing": drawing({"joins": [{**j, "signals": [s for s in j["signals"] if s.get("tier") in ("shown", "agent")]}
                                          for j in (st or {}).get("joins") or []]}, change) if st else [],
            "variants": [{"rewrite": v.get("rewrite"), "verdict": v.get("verdict"), "change": v.get("change")} for v in mine]}


def report_block(doc: dict, findings: list[dict], max_statements: int = 0) -> dict:
    """findings.json `joins`: the run's join statements with a shown or agent signal, each with its picture, the finding that
    carries it (if any) and its outcome; the counts per signal and tier; the dimension tables. `max_statements` (0: all)."""
    by_id = {}
    for f in findings:
        by_id.setdefault(f["id"], f)
        by_id.setdefault(f["finding"], f)
    rows = []
    for st in doc.get("statements") or []:
        sigs = [s for s in st["signals"] if s.get("tier") in ("shown", "agent")]
        if not sigs:
            continue
        f = by_id.get(st["id"])
        best = next((v for v in (f or {}).get("variants") or [] if v.get("join") and v.get("verdict") == "win"), None) or \
            next((v for v in (f or {}).get("variants") or [] if v.get("join")), None)
        change = {**(best or {}), **(best or {}).get("join", {})} if best else None
        rows.append({"id": st["id"], "finding": (f or {}).get("finding", ""), "file": st["file"], "line": st["line"],
                     "sql_from": st["sql_from"], "located": st["located"],
                     "signals": [{k: s.get(k) for k in ("signal", "dim", "tier", "uncertain", "position", "evidence")} for s in sigs],
                     "drawing": drawing({"joins": [{**j, "signals": [s for s in j["signals"] if s.get("tier") in ("shown", "agent")]}
                                                   for j in st["joins"]]}, change),
                     "outcome": (f or {}).get("outcome") or outcome_for(st),
                     **({"load": st["load"]} if st.get("load") else {})})
    if max_statements:
        rows = rows[:int(max_statements)]
    tiers = (doc.get("summary") or {}).get("signal_tiers") or {}
    return {"engine": doc.get("engine"), "summary": doc.get("summary") or {}, "statements": rows,
            "dimension_tables": [d for d in doc.get("dimension_tables") or [] if d.get("tier") in ("shown", "agent")],
            "tiers": {"shown": (doc.get("settings") or {}).get("shown", {}).get(doc.get("engine"), []),
                      "agent": (doc.get("settings") or {}).get("agent", {}).get(doc.get("engine"), [])},
            "counts": tiers}


def drawing(st_or_facts: dict | list, variant: dict | None = None) -> list[dict]:
    """The compact picture of each join: two sides, their sizes, which filters reach which side, what a variant changes."""
    facts = st_or_facts.get("joins") if isinstance(st_or_facts, dict) else st_or_facts
    out = []
    for f in facts or []:
        if not f.get("signals"):
            continue

        def side(s: dict) -> dict:
            return {"name": ", ".join(s["tables"]) if s["kind"] == "table" else f"{s['kind']} {s['alias']} ({', '.join(s['tables']) or '-'})",
                    "rows": s.get("rows"), "rows_from": s.get("rows_from") or "", "final": s.get("final", False),
                    "key": s.get("key") or [], "filters": [{"column": x["column"], "dims": x.get("dims") or [], "from": x["from"]}
                                                           for x in s.get("filters") or []],
                    "used": s.get("used") or []}
        out.append({"position": f["position"], "type": f["type"], "strictness": f.get("strictness") or "",
                    "keys": [[k["driving"], k["joined"]] for k in f.get("keys") or []],
                    "driving": side(f["driving"]), "joined": side(f["joined"]),
                    "signals": [s["signal"] for s in f["signals"]],
                    **({"change": {"rewrite": variant.get("rewrite"), "text": variant.get("change"),
                                   **({"verdict": variant["verdict"]} if variant.get("verdict") else {})}}
                       if variant and variant.get("position") == f["position"] and variant.get("scope") == f["scope"] else {})})
    return out


POSITIONAL = re.compile(r"\$\d+\b|(?<![\w?])\?(?![\w?])")


def _as_variants(found: list[dict]) -> list[dict]:
    return [{k: v for k, v in x.items() if k not in ("signal", "scope", "position")}
            | {"join": {"signal": x["signal"], "scope": x["scope"], "position": x["position"]}} for x in found]


def candidate_variants(cand: dict, book: Book, engine: str, settings: dict) -> tuple[list[dict], list[dict]]:
    """(join facts, mechanical variants) of a candidate's own baseline: a variant is always written from the statement the
    benchmark runs, never from another text of the same call site."""
    facts_ = analyze(cand.get("baseline_sql") or "", engine, book, settings)
    for f in facts_:
        f["signals"] = [s for s in f["signals"] if tier_of(s, engine, settings) == "shown"]
    return facts_, _as_variants(variants(cand.get("baseline_sql") or "", engine, book, facts_, settings))


def candidates(doc: dict, inventory: dict, rank: dict | None, engine: str) -> tuple[list[dict], dict[str, list[dict]]]:
    """(new candidates, finding -> extra variants for an existing candidate). A statement that is already a candidate (the
    agent's or production's) gets the mechanical variants of that candidate's own baseline; any other join statement with a
    variant gets a candidate of its own (`J-NNN`), from the SQL written at its call site."""
    from .rank import site_role
    settings = doc.get("settings") or settings_of(None)
    book = Book(inventory, None, engine) if not doc.get("_book") else doc["_book"]
    by_site = {c["id"]: c for c in inventory.get("call_sites") or []}
    existing = {c["id"] for c in (rank or {}).get("candidates") or []} | {c["finding"] for c in (rank or {}).get("candidates") or []}
    st_by = {st["id"]: st for st in doc.get("statements") or []}
    new, extra = [], defaultdict(list)
    for c in (rank or {}).get("candidates") or []:
        try:
            _, vs = candidate_variants(c, book, engine, settings)
        except (RecursionError, ValueError, AttributeError, TypeError, KeyError, IndexError):
            continue
        if vs:
            extra[c["finding"]].extend(vs)
    n = 0
    for sid in doc.get("candidates") or []:
        st = st_by.get(sid)
        if st is None or sid in existing:
            continue
        vs = _as_variants(st["variants"])
        site = by_site.get(sid)
        if site is None or POSITIONAL.search(sqlinfo._strip_text(site.get("sql") or "")):
            continue          # positional parameters: nothing says which value goes where, so the benchmark could not run it
        n += 1
        params = _params_for(site.get("sql") or "", engine)
        new.append({
            "finding": f"J-{n:03d}", "id": sid, "title": "Join: " + ", ".join(sorted({s["signal"].replace("_", " ") for s in st["signals"] if s.get("shown")})),
            "severity": "medium", "confidence": "medium", "baseline_sql": site["sql"], "original_sql": site["sql"],
            "params": params, "tables": [t for t in site.get("tables") or []], "variants": vs,
            "origin": {"role": site_role(site), "kind": ((site.get("origins") or [{}])[0]).get("kind", "unknown"),
                       "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in (site.get("origins") or [])[:3]],
                       "path": [], "verified": False},
            "causes": [], "assumptions": ["Variants generated by CodeCop from the statement and the keys; the benchmark checks the rows."],
            "site": {"file": site.get("file", ""), "line": site.get("line", 0), "symbol": site.get("symbol", "")},
            "sql_from": st["sql_from"], "located": "site", "join": {"signals": [s for s in st["signals"] if s.get("shown")]},
            "shortlist_note": "a join statement CodeCop flagged; its variants are mechanical (no agent)",
        })
    return new, dict(extra)


def _params_for(sql: str, engine: str) -> dict:
    """Values for the statement's named parameters ({name:Type}): a neutral value of the type. The data profile gives the
    compared columns those values (profile_for)."""
    out = {}
    for m in re.finditer(r"\{(\w+)\s*:\s*([^{}]+)\}", sql or ""):
        name, t = m.group(1), m.group(2).strip()
        if "DateTime" in t or t.startswith("Date"):
            out[name] = "2000-01-01 00:00:00"
        elif "UUID" in t:
            out[name] = ["00000000-0000-0000-0000-000000000007"] if t.startswith("Array(") else "00000000-0000-0000-0000-000000000007"
        elif re.match(r"(Nullable\()?U?Int|Float|Decimal", t):
            out[name] = 7
        elif t.startswith("Array("):
            out[name] = ["v"]
        else:
            out[name] = "v"
    return out


def augment(rank: dict | None, profile: dict | None, doc: dict, inventory: dict, facts, engine: str) -> tuple[dict, dict, list[str]]:
    """rank.json and profile.json with the join candidates added (their tables' definitions, from the real catalog or from
    the repository's own, and a schema-only data profile for a table nothing describes) and mechanical variants appended
    to existing candidates. Copies; nothing on disk changes."""
    rank = copy.deepcopy(rank) if rank else {"engine": engine, "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    profile = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    notes: list[str] = []
    new, extra = candidates({**doc, "_book": Book(inventory, facts, engine)}, inventory, rank, engine)
    appended = 0
    for c in rank["candidates"]:
        if c["finding"] in extra:
            have = {" ".join((v.get("sql") or "").split()) for v in c["variants"]}
            more = [v for v in extra[c["finding"]] if " ".join(v["sql"].split()) not in have]
            c["variants"] = c["variants"] + more
            appended += len(more)
    if appended:
        notes.append(f"{appended} join variants CodeCop generated added to existing candidates")
    have = {d["name"] for d in rank.get("table_definitions") or []}
    described = {t["name"] for t in profile.get("tables") or []}
    added = 0
    for cand in new:
        ok = True
        for name in cand["tables"]:
            if name in have:
                continue
            d = facts.definition(engine, name) if facts else None
            d = d or repository_definition(inventory, name, engine)
            if d is None:
                ok = False
                break
            rank["table_definitions"].append(d)
            have.add(name)
        if not ok:
            notes.append(f"{cand['finding']}: a table it reads has no definition the sandbox can build; not benchmarked")
            continue
        rank["candidates"].append(cand)
        added += 1
        for name in cand["tables"]:
            if name not in described:
                profile["tables"].append(schema_profile(name, rank, cand, facts, engine))
                described.add(name)
        link_profile(cand, profile, Book(inventory, facts, engine), engine)
    if added:
        notes.append(f"{added} join statements added to the benchmark with variants CodeCop generated")
    return rank, profile, notes


def link_profile(cand: dict, profile: dict, book: Book, engine: str, settings: dict | None = None) -> None:
    """What the generated data must keep for the candidate's joins to match rows the application writes: a relation per join
    key (the side joined on a unique column or `id` is the parent; tenant columns the condition equates are shared with the
    parent), and the candidate's pinned values on every table the condition ties to a pinned column. Only tables that
    profile.json describes with no relations of the agent's are changed."""
    settings = settings or settings_of(None)
    tables = {_short(t["name"]): t for t in profile.get("tables") or []}
    try:
        facts_ = analyze(cand.get("baseline_sql") or "", engine, book, settings)
    except (RecursionError, ValueError, AttributeError, TypeError, KeyError, IndexError):
        return
    for f in facts_:
        d, j = f["driving"], f["joined"]
        if len(d["tables"]) != 1 or len(j["tables"]) != 1:
            continue
        a, b = _short(d["tables"][0]), _short(j["tables"][0])
        if a == b or a not in tables or b not in tables:
            continue
        tenant, other = [], []
        for k in f["keys"]:
            (tenant if re.search(settings["tenant_columns"], k["driving"], re.I) and re.search(settings["tenant_columns"], k["joined"], re.I)
             else other).append((k["driving"], k["joined"]))
        # pinned values cross a tenant equality: both tables hold the candidate's tenant
        for ta, tb, pairs in ((a, b, tenant), (b, a, [(y, x) for x, y in tenant])):
            for fx in tables[ta].get("fixtures") or []:
                if fx.get("id") != cand["finding"]:
                    continue
                vals = [{"column": cb, "value": v["value"]} for v in fx["values"] for ca, cb in pairs if v["column"] == ca]
                if vals and not any(x.get("id") == cand["finding"] for x in tables[tb].get("fixtures") or []):
                    tables[tb].setdefault("fixtures", []).append({**fx, "values": vals, "basis": fx.get("basis", "") + "; the join condition equates it"})
        if not other:
            continue
        unique_b = any(set(u) <= {y for _, y in other} for u in (book.get(b) or {}).get("unique") or []) or any(y == "id" for _, y in other)
        unique_a = any(set(u) <= {x for x, _ in other} for u in (book.get(a) or {}).get("unique") or []) or any(x == "id" for x, _ in other)
        child, parent, pairs = (a, b, other) if unique_b or not unique_a else (b, a, [(y, x) for x, y in other])
        col, pcol = pairs[0]
        t = tables[child]
        if any(r.get("column") == col for r in t.get("relations") or []):
            continue
        same = [{"column": x if child == a else y, "parent_column": y if child == a else x} for x, y in tenant]
        t.setdefault("relations", []).append({"column": col, "parent_table": tables[parent]["name"], "parent_column": pcol,
                                              "same_as_parent": same, "basis": "CodeCop: the statement's join condition"})


def repository_definition(inventory: dict, name: str, engine: str) -> dict | None:
    """A CREATE TABLE the sandbox can build, written from the repository's own definition (its columns, engine and keys)."""
    found = [x for x in inventory.get("tables") or [] if _short(x["name"]) == _short(name) and not x.get("test_only")
             and (bool(x.get("engine")) == (engine == "clickhouse")) and x.get("columns")]
    if not found:
        return None
    # several files define it (a migration, a test fixture, a doc): the one with a sort key first (a ReplacingMergeTree
    # built with ORDER BY tuple() keeps one row per partition), then the one outside test-looking paths, then the widest
    from .discover.base import is_test_path
    found.sort(key=lambda x: (not x.get("order_by"), any(is_test_path(f.split(":")[0]) for f in x.get("defined_at") or []),
                              -len(x.get("columns") or [])))
    t = found[0]
    if engine == "clickhouse" and not t.get("order_by"):
        keyed = next((x for x in found if x.get("order_by") and {c.strip("`\" ").lower() for c in re.split(r"[,()\s]+", x["order_by"]) if c.strip()}
                      <= {c["name"].lower() for c in t["columns"]} | {""}), None)
        if keyed is not None:
            t = {**t, "order_by": keyed["order_by"], "primary_key": keyed.get("primary_key") or ""}
        elif re.search(r"Replacing|Collapsing|Aggregating|Summing", t.get("engine") or ""):
            # no definition says its key: ORDER BY tuple() would keep one generated row per partition
            plain = [f"`{c['name']}`" for c in t["columns"] if c.get("type") and not re.match(r"(?:Nullable|JSON|Array|Map|Tuple|Object|Dynamic|Variant)", c["type"])]
            if plain:
                t = {**t, "order_by": "(" + ", ".join(plain[:4]) + ")"}
    if engine == "clickhouse":
        cols = ",\n  ".join(f"`{c['name']}` {c['type']}" for c in t["columns"] if c.get("type"))
        eng = t["engine"] if t["engine"] and "MergeTree" in t["engine"] else "MergeTree"
        args = t.get("engine_args") or ""
        if args and not args.startswith("("):
            args = f"({args})"
        if eng.startswith(("Replicated", "Shared")):
            eng, args = eng.replace("Replicated", "").replace("Shared", ""), ""
        sql = (f"CREATE TABLE {name} (\n  {cols}\n) ENGINE = {eng}{args or '()'}"
               + (f" PARTITION BY {t['partition_by']}" if t.get("partition_by") else "")
               + f" ORDER BY {t['order_by'] or 'tuple()'}"
               + (f" PRIMARY KEY {t['primary_key']}" if t.get("primary_key") else ""))
    else:
        types = {"bigautofield": "bigint", "autofield": "integer", "charfield": "text", "textfield": "text", "integerfield": "integer",
                 "booleanfield": "boolean", "datetimefield": "timestamptz", "datefield": "date", "foreignkey": "bigint",
                 "uuidfield": "uuid", "jsonfield": "jsonb", "floatfield": "double precision", "decimalfield": "numeric"}

        def pg_type(raw: str) -> str:
            low = raw.lower()
            for k, v in types.items():
                if low.endswith(k) or k in low:
                    return v
            return raw if re.fullmatch(r"[A-Za-z ]+(\(\d+(,\s*\d+)?\))?(\[\])?", raw) else "text"
        cols = ",\n  ".join(f'"{c["name"]}" {pg_type(c.get("type") or "text")}' for c in t["columns"])
        pk = t.get("primary_key") or ""
        sql = f'CREATE TABLE {name} (\n  {cols}' + (f",\n  PRIMARY KEY ({pk})" if pk else "") + "\n)"
        extra = [f"CREATE {'UNIQUE ' if ix.get('unique') and not ix.get('primary') else ''}INDEX ON {name} ({', '.join(ix['columns'])})"
                 + (f" WHERE {ix['where']}" if ix.get("where") else "")
                 for ix in t.get("indexes") or [] if ix.get("columns") and not ix.get("primary") and not (ix.get("partial") and not ix.get("where"))]
        sql = ";\n".join([sql] + extra)
    return {"name": name, "create_sql": sql, "inferred": True, "source": "repository",
            "basis": f"Written by CodeCop from the repository's definition at {(t.get('defined_at') or [''])[0]}."}


def schema_profile(name: str, rank: dict, cand: dict, facts, engine: str) -> dict:
    """A data profile for one table from its columns alone (no agent, no sample): the generator kind follows the type, the
    candidate's parameter values are put on a share of the rows, and the join's key columns are related to the other side."""
    from .catalog_profile import column_spec
    d = next((x for x in rank["table_definitions"] if x["name"] == name), {})
    from .relations import table_columns
    cols, _ = table_columns(d, engine) if d else ([], [])
    t = facts.tables(engine).get(_short(name)) if facts else None
    rows = int((t or {}).get("rows") or 0) or 100_000
    types = {}
    if engine == "clickhouse":
        from .rank import _columns
        got = _columns(d.get("create_sql") or "", d.get("name") or "")
        # name -> the column's whole line: its type is what follows the name, up to a default, codec or comment
        types = {n: re.split(r"\s+(?:DEFAULT|MATERIALIZED|ALIAS|EPHEMERAL|CODEC|COMMENT|TTL)\b", re.sub(r"^\s*[`\"]?[\w.]+[`\"]?\s+", "", text),
                             maxsplit=1, flags=re.I)[0].strip() for n, text in (got[1] if got else {}).items()}
    specs = []
    sql = cand.get("baseline_sql") or ""
    words = {w.lower() for w in re.findall(r"[A-Za-z_]\w*", sql)}
    sorting = [w for w in re.findall(r"[A-Za-z_]\w*", (re.search(r"ORDER BY\s*\(?([^)]*)", d.get("create_sql") or "") or [None, ""])[1] or "")]
    for c in cols:
        if c.lower() not in words and c not in sorting:
            continue
        spec = column_spec({"name": c, "type": types.get(c, "String")}, rows, sorting=sorting, days_back=30, literals=None)
        specs.append(spec)
    pinned = []
    for m in re.finditer(r"(\w+)\s*(=|==|IN\s*\(?)\s*\{(\w+)\s*:\s*([^{}]+)\}", sql, re.I):
        col, pname = m.group(1), m.group(3)
        if col in cols and pname in (cand.get("params") or {}) and not any(p["column"] == col for p in pinned):
            value = cand["params"][pname]
            pinned.append({"column": col, "value": value[0] if isinstance(value, list) and value else value})
    fixtures = [{"id": cand["finding"], "values": pinned, "share": 0.05, "min_rows": 10,
                 "basis": "schema only: the candidate's parameter values on 5% of the rows"}] if pinned else []
    return {"name": name, "rows": rows, "rows_basis": "real catalog" if t else "schema only: 100,000 rows", "rows_confidence": "low",
            "basis": "schema only, no agent", "columns": specs, "fixtures": fixtures, "relations": []}
