"""A rule-based PostgreSQL index advisor: one minimal set of indexes per table, for every statement that reads it.

No agent, no database. Read by rules from every statement text CodeCop knows (SQL in code, ORM-translated SQL, statements
production ran) and the tables' definitions (the real catalog when pulled; else rank.json's definitions, else the
inventory's tables with the indexes discovery found in ORM models, CREATE INDEX statements found by a text search of
the repository, and the primary and unique keys of the CREATE TABLE text).

  1. Shapes. Each statement is parsed (sqlglot, never a regex on its text) and, per table it reads, gives: equality
     columns (`= value`, `= ANY(...)` and IN apart), range columns, the ORDER BY when it is followed by LIMIT (with its
     directions), constant predicates (`deleted_at IS NULL`, `disabled IS FALSE`, `status = 'x'` as a literal), filters
     on an immutable function of a column (`lower(email) = $1`), join keys, GROUP BY columns and the columns it reads.
  2. Candidates. Per read of a table: equality columns, then the sort columns (ORDER BY ... LIMIT) or one range
     column. A join key when the table has no filter of its own there (it is the probed side). An index on the
     expression for a wrapped column. GROUP BY columns when nothing else is read (an index-only read). A constant
     predicate becomes a partial index's WHERE; a literal equality does so only when no statement of the table compares
     that column with anything else (else it stays a key column). IN columns are left out of the key in front of sort
     columns (they would break the order).
  3. Weights. A statement's measured load when a pull matched it (bytes read in the window: calls x blocks); else its
     code evidence: one per entry point that reaches it, times `static_loop_factor` in a loop. The whole weight of a
     statement counts towards each table it reads.
  4. Selection. Per table, greedily: the candidate that adds the most served weight over what the existing indexes
     already give (a score per statement: the share of its wanted key that an index's prefix serves, as
     access_postgres's prefix rule reads it), until `max_indexes_per_table` or no candidate adds more than
     `min_gain_share` of the table's weight. A candidate that is a duplicate or a left prefix of an existing index adds
     nothing and is never proposed. Column orders of the equality block are scored as alternatives; two orders with the
     same weight served are both kept and both measured (`alternatives`). A covering variant (INCLUDE) is a separate,
     labelled candidate: index-only reads are flattered right after VACUUM (advisor_bench.py measures it twice).
  5. Hand-off. A filter on a cast or date function of a column that an existing index would serve unwrapped is not an
     index to add: it goes to the key-not-usable scenario as evidence (`handoffs`).
  6. Hygiene, evidence only: exact duplicates and redundant left-prefix indexes from the definitions; with a pull,
     invalid indexes and indexes with no scan since statistics began (never "drop it": check before removing).

Thresholds are settings under `[advisor]` in codecop.toml (DEFAULTS). The sandbox proof is advisor_bench.py; the shared
table-level object (`table_suggestions[]`, also written by the ClickHouse advisor) is described in the console's API.
"""

from __future__ import annotations

import hashlib
import itertools
import os
import dataclasses
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

import sqlglot
from sqlglot import exp

from .engines.pg_ddl import Index, IndexColumn, PgTable, foreign_keys, parse_definition, parse_table, split_statements, statement_kind, unquote

SCHEMA_VERSION = 1
FILE = "advisor.json"
ENGINE = "postgres"
DEFAULTS = {
    "max_indexes_per_table": 5,         # indexes proposed per table, at most (covering variants not counted)
    "max_key_columns": 5,               # key columns of one proposed index
    "max_include_columns": 4,           # columns a covering variant may add (INCLUDE)
    "max_permuted_columns": 3,          # equality blocks up to this size are scored in every order
    "min_gain_share": 0.0,              # a candidate must add more than this share of the table's weight to be kept
    "static_loop_factor": 10.0,         # without a pull: a statement in a loop weighs this many times one that is not
    "vm_touch_share": 0.2,              # index-only claims: share of heap pages rewritten without VACUUM for the honest run
    "regression_ratio": 1.15,           # a statement the index does not serve that touches more than this x its pages got worse
    # a measured statement whose time with the index is more than this x its time without, and slower by more than
    # `regression_time_floor_ms` (timer noise on sub-millisecond runs), got slower: the index is a trade-off, never Fixed,
    # even when it reads the same rows and pages
    "regression_time_ratio": 1.5,
    "regression_time_floor_ms": 0.2,
    "max_measured_per_suggestion": 40,  # statements measured per suggestion (served first, then the table's others)
    "max_tables": 400,                  # tables looked at per run, heaviest first
    "min_table_rows": 10_000,           # a table with fewer rows (real catalog) gets no suggestion: a scan of it is cheap
    # seconds the bench spends building and measuring suggestions, at most (0: no limit); the rest are listed, marked
    # `advisor_time_budget`. The baseline pass sets it from `[baseline] advisor_seconds` so it never waits on the advisor
    "max_bench_seconds": 0,
    # a verified index whose best saving per run is under `growth_below_ms` at the advisor's size is measured again on the
    # table grown to `growth_factor` x its rows (at most `growth_max_rows`), before it is called low value
    # (advisor_growth.py); at most `growth_checks` suggestions per run (0: none)
    "growth_checks": 50,
    "growth_factor": 10,
    "growth_max_rows": 500_000,
    "growth_below_ms": 1.0,
}
BOOL_DEFAULTS = {"covering": True, "expressions": True, "join_keys": True, "partial_from_literals": True, "bind_code_statements": True,
                 "group_only_reads": True,
                 # a candidate that only adds equality columns to statements an existing index already pins by equality
                 "propose_eq_refinements": False,
                 # a key made of boolean columns only (by type) is not proposed
                 "skip_boolean_keys": True,
                 # a statement whose plan (EXPLAIN without running it) a suggested index leaves unchanged is not run again
                 # with the index: its baseline stands for that run (it reads the same pages); false runs every one again
                 "same_plan_reuse": True}
LIST_DEFAULTS = {
    # functions an expression index can be built on (IMMUTABLE in PostgreSQL); a filter on any other function of a
    # column is not given an expression index
    "immutable_functions": ["lower", "upper", "btrim", "ltrim", "rtrim", "trim", "md5", "abs", "length", "char_length",
                            "left", "right", "substr", "substring", "reverse", "jsonb_extract_path_text", "json_extract_path_text"],
    # wrappers a rewrite removes (a cast, a date of a timestamp): an existing index on the column serves the rewritten filter
    "rewrite_wrappers": ["cast", "date", "date_trunc", "to_char", "coalesce", "timezone"],
    # statements of these roles are not weighed (inventory role)
    "skip_roles": ["migration", "script", "tooling", "test"],
}
STATES = ("fixed", "blocked", "not_judged", "nothing_to_gain")
STATE_WORDS = {"fixed": "Fixed", "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain"}
REASONS = {
    "fixed": ("verified",),
    "blocked": ("no_variant_reads_less", "fix_results_differ", "fix_costs_inserts", "insert_cost_near_limit", "fix_slows_other_statements",
                "needs_partial_index_on_states"),
    "not_judged": ("bench_not_run", "statements_not_runnable", "sandbox_table_not_loaded", "sandbox_could_not_run", "sameness_not_shown",
                   "insert_cost_not_measured", "parameters_match_no_rows"),
    "nothing_to_gain": ("already_cheap_measured",
                        # verified, and not a fix of its own (advisor_worth.py): an alternative of a kept suggestion, or a
                        # negligible saving at the size measured
                        "same_as_another", "negligible_gain"),
}
KINDS = ("index", "partial_index", "covering_index", "expression_index")
WIDE_TYPE = re.compile(r"\b(?:json|jsonb|bytea|tsvector|xml)\b|\[\]", re.I)
FRAGMENT = re.compile(r"«[^»]*»|…|\{\{.*?\}\}|\{%.*?%\}", re.S)
CODECOP_PARAM = re.compile(r"\{(\w+)(?::([^{}]+))?\}")
# the scope of the relation a class method is called on (discover/ruby.py marks it at the method's own queries): no value an
# agent can fill in, so a runnable form of the statement would read another set of rows
RUNTIME_CONDITION = re.compile(r"«scope of the relation [^»]*»")


def settings_of(config: dict | None) -> dict:
    out = {**DEFAULTS, **BOOL_DEFAULTS, **{k: list(v) for k, v in LIST_DEFAULTS.items()}}
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = type(DEFAULTS[k])(v)
        elif k in BOOL_DEFAULTS and isinstance(v, bool):
            out[k] = v
        elif k in LIST_DEFAULTS and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = [x.lower() for x in v]
    return out


def short(name) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


# ---- statements as text the parser takes -------------------------------------------------------------------------

RUNTIME = "codecop_rt"


def prepare_sql(text: str) -> tuple[str, bool]:
    """(sql, has_runtime_parts). Each part known only at run time («expr», a template action) becomes a placeholder of
    its own (`:codecop_rt1`): a value the code supplies, never a literal, so `org_id = «org»` stays an equality and a
    WHERE that is entirely «...» narrows nothing. CodeCop's {name:type} parameters, `%(name)s` and `%s` become placeholders
    the parser knows."""
    runtime = bool(FRAGMENT.search(text or ""))
    n = iter(range(1, 10_000))
    sql = FRAGMENT.sub(lambda m: f" :{RUNTIME}{next(n)} ", text or "")
    sql = CODECOP_PARAM.sub(lambda m: f":{m.group(1)}", sql)
    # sqlc's own forms: @name, sqlc.arg('name'), sqlc.narg('name'), sqlc.slice('name'); sqlc.embed(t) selects t's columns
    sql = re.sub(r"\bsqlc\.(?:n?arg|slice)\(\s*'?(\w+)'?\s*\)", r":\1", sql)
    sql = re.sub(r"\bsqlc\.embed\(\s*(\w+)\s*\)", r"\1.*", sql)
    sql = re.sub(r"(?<![\w@'\"])@(\w+)", r":\1", sql)
    sql = re.sub(r"%\((\w+)\)s", r":\1", sql)
    sql = re.sub(r"(?<![%\w])%s\b", "?", sql)
    return sql, runtime


def parse(text: str):
    sql, runtime = prepare_sql(text)
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except Exception:       # a statement the parser does not take gives no shape (counted, never guessed)
        return None, runtime
    if tree is not None:
        for ident in tree.find_all(exp.Identifier):
            if not ident.quoted and isinstance(ident.this, str):
                ident.set("this", ident.this.lower())       # the server folds an unquoted name to lower case
    return tree, runtime


# ---- one read of one table --------------------------------------------------------------------------------------

@dataclass
class Read:
    """What one SELECT does with one table."""
    table: str
    eq: dict[str, str] = field(default_factory=dict)       # column (or "expr:<text>") -> "param" | "literal"
    in_: list[str] = field(default_factory=list)
    range: list[str] = field(default_factory=list)
    sort: list[dict] = field(default_factory=list)          # [{column, desc}], only when the select has a LIMIT
    consts: dict[str, str] = field(default_factory=dict)    # normalized predicate text -> column
    literal_eq: dict[str, str] = field(default_factory=dict)  # column -> its predicate text (`status = 'unread'`)
    joins: list[str] = field(default_factory=list)
    wrapped: list[dict] = field(default_factory=list)       # {expr, func, column, op, immutable}
    group: list[str] = field(default_factory=list)
    reads: set[str] | None = field(default_factory=set)     # columns read; None for a star
    params: dict[str, tuple] = field(default_factory=dict)  # placeholder -> (table, column, op)
    compared: set[str] = field(default_factory=set)         # columns compared with a parameter or another column
    runtime: bool = False
    runtime_where: bool = False                             # a filter of the select is known only at run time
    partners: dict[str, set] = field(default_factory=dict)  # join column -> the aliases it is compared with ("" outer, "?" subquery)

    @property
    def sortmode(self) -> bool:
        return bool(self.sort)

    @property
    def has_filter(self) -> bool:
        return bool(self.eq or self.in_ or self.range)


def _cls(*names):
    return tuple(c for c in (getattr(exp, n, None) for n in names) if c is not None)


LITERALS = _cls("Literal", "Boolean", "Null")
PLACEHOLDERS = _cls("Placeholder", "Parameter")
RANGE_OPS = _cls("GT", "GTE", "LT", "LTE")


def _strip(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_literal(node) -> bool:
    node = _strip(node)
    if isinstance(node, LITERALS):
        return True
    if isinstance(node, (exp.Cast, exp.Neg)) and node.this is not None:
        return _is_literal(node.this)
    return False


def _placeholder(node) -> str | None:
    node = _strip(node)
    if isinstance(node, exp.Cast):
        node = _strip(node.this)
    if isinstance(node, exp.Any):
        node = _strip(node.this)
        if isinstance(node, exp.Cast):
            node = _strip(node.this)
    if isinstance(node, exp.Parameter):
        return "$" + node.this.sql() if node.this is not None else None
    if isinstance(node, exp.Placeholder):
        return ":" + str(node.this) if node.this else "?"
    return None


def conjuncts(node) -> list:
    node = _strip(node)
    if node is None:
        return []
    if isinstance(node, exp.And):
        return conjuncts(node.this) + conjuncts(node.expression)
    return [node]


def _func_name(node) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.this or "").lower()
    if isinstance(node, exp.Cast):
        return "cast"
    if isinstance(node, (exp.JSONExtractScalar, exp.JSONBExtractScalar)):
        return "->>"
    if isinstance(node, (exp.JSONExtract, exp.JSONBExtract)):
        return "->"
    return type(node).__name__.lower() if isinstance(node, exp.Func) else ""


def _expr_key(node, mine: set[str]) -> str:
    """The normalized text of a wrapped column (`lower(email)`), qualifiers removed: the expression an index is built on."""
    n = node.copy()
    for c in n.find_all(exp.Column):
        if c.table and c.table.lower() in mine:
            c.set("table", None)
    return _expr_text(n)


def _expr_text(n) -> str:
    """An expression as the advisor compares it: casts and parentheses dropped, lower case (`lower((ap_id)::text)` and
    `LOWER(ap_id)` are one expression for an index on it)."""
    n = n.copy()
    while isinstance(n, (exp.Paren, exp.Cast)):
        n = n.this
    for c in list(n.find_all(exp.Cast)):
        c.replace(c.this)
    for p in list(n.find_all(exp.Paren)):
        if isinstance(p.this, (exp.Column, exp.Func, exp.Literal, exp.Paren)):
            p.replace(p.this)      # only around one term: parentheses that group an operation are kept
    return re.sub(r"\s+", " ", n.sql(dialect="postgres")).lower()


def norm_expr(text: str) -> str:
    try:
        return _expr_text(sqlglot.parse_one(text, read="postgres"))
    except Exception:
        return re.sub(r"\s+", " ", text.strip()).lower().strip("()")


def pred_text(node, mine: set[str] | None = None) -> str:
    n = _strip(node).copy()
    for c in n.find_all(exp.Column):
        if c.table and (mine is None or c.table.lower() in mine):
            c.set("table", None)
    return re.sub(r"\s+", " ", n.sql(dialect="postgres"))


def norm_where(text: str) -> list[str]:
    """A partial index's WHERE as its sorted conjuncts, each in the form pred_text writes."""
    if not (text or "").strip():
        return []
    try:
        tree = sqlglot.parse_one(f"SELECT 1 FROM t WHERE {text}", read="postgres")
    except Exception:
        return [re.sub(r"\s+", " ", text.strip())]
    return sorted(pred_text(c) for c in conjuncts(tree.args["where"].this))


def _sources(select) -> dict[str, str]:
    out = {}
    for t in select.find_all(exp.Table):
        if t.find_ancestor(exp.Select) is select and t.name:
            out[t.alias_or_name.lower()] = t.name.lower()
    return out


def _outputs(select, mine: set[str]) -> dict[str, str]:
    """Output name -> our column, for ORDER BY items that name a select-list column."""
    out = {}
    for e in select.expressions:
        body = e.this if isinstance(e, exp.Alias) else e
        if isinstance(body, exp.Column) and (not body.table or body.table.lower() in mine) and isinstance(body.this, exp.Identifier):
            out[(e.alias if isinstance(e, exp.Alias) else body.name).lower()] = body.name
    return out


def reads_of(tree, tables: dict[str, set[str]], cfg: dict | None = None, runtime: bool = False) -> list[Read]:
    """Every read of a known table in a parsed statement. `tables`: short name -> its columns (empty set: unknown)."""
    cfg = cfg or settings_of(None)
    immutable = set(cfg["immutable_functions"]) | {"->>", "->", "lower", "upper"}
    rewrite = set(cfg["rewrite_wrappers"])
    out: list[Read] = []
    here: list[tuple] = []
    if tree is None:
        return out
    for select in tree.find_all(exp.Select):
        sources = _sources(select)
        for short_name, columns in tables.items():
            mine = {a for a, n in sources.items() if n == short_name}
            if not mine:
                continue
            alone = len(sources) == 1
            r = Read(table=short_name, runtime=runtime)

            def ours(col) -> bool:
                if not isinstance(col, exp.Column) or not isinstance(col.this, exp.Identifier):
                    return False
                if col.table:
                    return col.table.lower() in mine
                return alone or (bool(columns) and col.name in columns)

            def our_cols(node) -> list:
                return [c for c in node.find_all(exp.Column) if ours(c) and c.find_ancestor(exp.Select) is select]

            clauses = [select.args.get("where")] + [j.args.get("on") for j in select.args.get("joins") or []]
            for clause in clauses:
                if clause is None:
                    continue
                if any(str(p.this or "").startswith(RUNTIME) for p in clause.find_all(exp.Placeholder)
                       if p.find_ancestor(exp.Select) is select and not isinstance(p.parent, (exp.EQ, exp.In) + RANGE_OPS)):
                    r.runtime_where = True      # a whole condition is assembled at run time: what it filters is not known
                for c in conjuncts(clause.this if isinstance(clause, exp.Where) else clause):
                    _conjunct(c, r, ours, our_cols, mine, immutable, rewrite)
            order = select.args.get("order")
            if order is not None and select.args.get("limit") is not None:
                outs = _outputs(select, mine)
                aliases = {e.alias.lower() for e in select.expressions if isinstance(e, exp.Alias) and e.alias}
                sort = []
                for o in order.expressions:
                    t = _strip(o.this)
                    name = None
                    if isinstance(t, exp.Column) and not t.table and t.name.lower() in outs:
                        name = outs[t.name.lower()]
                    elif isinstance(t, exp.Column) and not t.table and t.name.lower() in aliases:
                        name = None         # the output of an expression (ORDER BY total_spend, SUM(spend) AS total_spend)
                    elif ours(t):
                        name = t.name
                    if name is None:
                        sort = []
                        break
                    sort.append({"column": name, "desc": bool(o.args.get("desc"))})
                r.sort = sort
            group = select.args.get("group")
            if group is not None:
                r.group = [g.name for g in group.expressions if ours(_strip(g))]
            star = any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)
                                                   and (not e.table or e.table.lower() in mine)) for e in select.expressions)
            r.reads = None if star else {c.name for c in select.find_all(exp.Column) if ours(c) or
                                         (c.table and c.table.lower() in mine and isinstance(c.this, exp.Identifier))}
            r.partners = {k: {("" if a not in sources and a != "?" else a) for a in v} for k, v in r.partners.items()}
            here.append((r, mine, sources))
            out.append(_canon(r, columns))
        # a join key is a probe key only when the table is the probed side: its partner is an outer row (a correlated
        # subquery, a semi-join) or a table this select filters; joined to tables nothing filters, it is driven instead
        filtered = {a for r, mine, _ in here if r.has_filter for a in mine}
        for r, mine, sources in here:
            r.joins = [c for c in r.joins if any(a in ("", "?") or a in filtered for a in r.partners.get(c, {""}))]
            for c in r.joins:
                if "" in r.partners.get(c, set()):
                    r.eq.setdefault(c, "param")     # compared with an outer row (a correlated subquery): one value per run
        here.clear()
    return out


def _canon(r: Read, columns: set[str]) -> Read:
    """Column names as the table's definition writes them: an unquoted name is folded to lower case by the server, so
    `UserId` in a statement is the column `userid` (or `UserId` when the definition quotes it)."""
    if not columns:
        return r
    lower = {c.lower(): c for c in columns}

    def c(name: str) -> str:
        return name if name.startswith("expr:") else lower.get(name.lower(), name)
    r.eq = {c(k): v for k, v in r.eq.items()}
    r.in_ = [c(x) for x in r.in_]
    r.range = [c(x) for x in r.range]
    r.sort = [{**x, "column": c(x["column"])} for x in r.sort]
    r.consts = {k: c(v) for k, v in r.consts.items()}
    r.literal_eq = {c(k): v for k, v in r.literal_eq.items()}
    r.joins = [c(x) for x in r.joins]
    r.partners = {c(k): v for k, v in r.partners.items()}
    r.group = [c(x) for x in r.group]
    r.reads = None if r.reads is None else {c(x) for x in r.reads}
    r.params = {k: (t, c(col), op) for k, (t, col, op) in r.params.items()}
    r.compared = {c(x) for x in r.compared}
    for w in r.wrapped:
        w["column"] = c(w["column"])
    return r


def _conjunct(c, r: Read, ours, our_cols, mine, immutable, rewrite) -> None:
    c = _strip(c)
    if isinstance(c, (exp.Or,)):
        return              # one branch of an OR narrows nothing on its own (an optional filter `$1 IS NULL OR ...`)
    if isinstance(c, exp.Not):
        inner = _strip(c.this)
        if ours(inner):
            r.consts[pred_text(c, mine)] = inner.name
        elif isinstance(inner, exp.Is) and ours(_strip(inner.this)):
            r.consts[pred_text(c, mine)] = _strip(inner.this).name
        return
    if ours(c):             # a bare boolean column
        r.consts[pred_text(c, mine)] = c.name
        return
    if isinstance(c, exp.Is):
        col = _strip(c.this)
        if ours(col) and isinstance(_strip(c.expression), (exp.Null, exp.Boolean)):
            r.consts[pred_text(c, mine)] = col.name
        return
    if isinstance(c, exp.NEQ):
        col, other = _strip(c.this), c.expression
        if ours(col) and _is_literal(other):
            r.consts[pred_text(c, mine)] = col.name
        return
    if isinstance(c, exp.In):
        col = _strip(c.this)
        if ours(col) and c.args.get("query") is not None:
            if col.name not in r.joins:
                r.joins.append(col.name)        # IN (subquery): a semi-join on the column, a key probed per row like a join's
            r.partners.setdefault(col.name, set()).add("?")
            r.compared.add(col.name)
            return
        if ours(col) and not our_cols(exp.Tuple(expressions=list(c.expressions or [])) if c.expressions else c.args.get("query") or exp.Null()):
            if col.name not in r.in_:
                r.in_.append(col.name)
            for e in c.expressions or []:
                p = _placeholder(e)
                if p:
                    r.params[p] = (r.table, col.name, "in")
            r.compared.add(col.name)
        return
    if isinstance(c, exp.Between):
        col = _strip(c.this)
        if ours(col):
            _add_range(r, col.name)
            for side in (c.args.get("low"), c.args.get("high")):
                p = _placeholder(side)
                if p:
                    r.params[p] = (r.table, col.name, "range")
        return
    if isinstance(c, exp.EQ) and isinstance(_strip(c.this), exp.Tuple) and isinstance(_strip(c.expression), exp.Tuple):
        for a, b in zip(_strip(c.this).expressions, _strip(c.expression).expressions):
            _conjunct(exp.EQ(this=a, expression=b), r, ours, our_cols, mine, immutable, rewrite)
        return
    if not isinstance(c, (exp.EQ,) + RANGE_OPS):
        return
    op = "eq" if isinstance(c, exp.EQ) else "range"
    for target, other in ((c.this, c.expression), (c.expression, c.this)):
        t, o = _strip(target), _strip(other)
        if ours(t):
            if ours(o):
                return      # two columns of one table compared: not an index condition
            if isinstance(o, exp.Column):
                if op == "eq" and t.name not in r.joins:
                    r.joins.append(t.name)      # a join key
                if op == "eq":
                    r.partners.setdefault(t.name, set()).add((o.table or "").lower())
                r.compared.add(t.name)
                return
            if our_cols(o):
                return
            if op == "eq":
                if isinstance(o, exp.Any):
                    if t.name not in r.in_:
                        r.in_.append(t.name)
                    kind = "any"
                elif _is_literal(o):
                    r.eq.setdefault(t.name, "literal")
                    r.literal_eq[t.name] = pred_text(c, mine)
                    kind = "eq"
                else:
                    r.eq[t.name] = "param"
                    r.compared.add(t.name)
                    kind = "eq"
                p = _placeholder(o)
                if p:
                    r.params[p] = (r.table, t.name, kind)
            else:
                _add_range(r, t.name)
                r.compared.add(t.name)
                p = _placeholder(o)
                if p:
                    r.params[p] = (r.table, t.name, "range")
            return
        cols = our_cols(t) if t is not None else []
        if cols and len({x.name for x in cols}) == 1 and not our_cols(o) and not isinstance(t, exp.Column):
            name = _func_name(t)
            text = _expr_key(t, mine)
            r.wrapped.append({"expr": text, "func": name, "column": cols[0].name, "op": op,
                              "immutable": name in immutable and not t.find(exp.Cast), "rewrite": name in rewrite})
            if name in immutable and not t.find(exp.Cast):
                key = "expr:" + text
                if op == "eq":
                    r.eq[key] = "literal" if _is_literal(o) else "param"
                else:
                    _add_range(r, key)
                r.compared.add(key)
            return


def _add_range(r: Read, col: str) -> None:
    if col not in r.range:
        r.range.append(col)


# ---- candidates and how well an index serves a read --------------------------------------------------------------

@dataclass(frozen=True)
class Key:
    """An index as the advisor reasons about it: btree key columns ((name, desc, sort?)), INCLUDE, partial WHERE."""
    cols: tuple                         # ((name, desc), ...) ; name "expr:<text>" for an expression
    include: tuple = ()
    where: tuple = ()                   # sorted normalized conjuncts
    method: str = "btree"
    unique: bool = False

    @property
    def names(self) -> list[str]:
        return [c[0] for c in self.cols]

    def ident(self) -> tuple:
        return (self.method, tuple(c[0] for c in self.cols), tuple(c[1] for c in self.cols), tuple(sorted(self.include)), self.where)


def key_of_index(ix: Index) -> Key:
    cols = tuple(((c.column if c.column else "expr:" + norm_expr(c.text)), c.desc) for c in ix.columns)
    return Key(cols=cols, include=tuple(ix.include), where=tuple(norm_where(ix.where)), method=ix.method, unique=ix.unique)


def _ideal_len(r: Read, satisfied: set[str]) -> tuple[list[str], list[dict]]:
    need = [c for c in r.eq if c not in satisfied]
    sort = [s for s in r.sort if s["column"] not in r.eq]
    return need, sort


def score(k: Key, r: Read, group_only: bool = False) -> float:
    """How much of what `r` wants from an index `k` gives, 0..1, by the prefix rule (access_postgres)."""
    if k.method != "btree" or not k.cols:
        return 0.0
    if not set(k.where) <= set(r.consts) | set(r.literal_eq.values()):
        return 0.0          # the read does not imply the partial index's predicate
    if group_only:
        g = set(r.group)
        reads = r.reads if r.reads is not None else None
        covered = set(k.names) | set(k.include)
        # only an index of the grouped columns alone is narrow enough to be read whole instead of the table
        return 1.0 if g and set(k.names) == g and reads is not None and reads <= covered else 0.0
    satisfied = {c for c, text in r.literal_eq.items() if text in k.where}
    need, sort = _ideal_len(r, satisfied)
    need_set = set(need) | (set(r.joins) if not r.has_filter else set())
    if not r.has_filter:
        need = list(need_set)
    total = len(need_set) + (len(sort) if sort else (1 if r.range else 0))
    if total == 0:
        return 0.0
    used, i, pinned_in = 0, 0, False
    names = k.names
    allowed = need_set | set(r.in_) | satisfied | set(r.eq) | set(r.joins)       # a join key is pinned at probe time
    while i < len(names) and names[i] in allowed:
        if names[i] in need_set:
            used += 1
        if names[i] in r.in_ and names[i] not in need_set:
            pinned_in = True
        i += 1
    all_eq = need_set <= set(names[:i])
    if sort:
        rest = k.cols[i:i + len(sort)]
        if all_eq and not pinned_in and len(rest) == len(sort) and all(c[0] == s["column"] for c, s in zip(rest, sort)) \
                and len({c[1] != s["desc"] for c, s in zip(rest, sort)}) == 1:
            used += len(sort)
        elif i < len(names) and names[i] in r.range:
            used += 0.5         # the range narrows, the sort is still done
    elif r.range and i < len(names) and names[i] in r.range:
        used += 1
    return min(used / total, 1.0)


def _norm_dir(cols: list[tuple]) -> tuple:
    """A key with every direction flipped is the same index read backwards: the canonical form starts ascending."""
    if cols and cols[0][1]:
        cols = [(n, not d) for n, d in cols]
    return tuple(cols)


def prefix_of(a: Key, b: Key) -> bool:
    """`a` is `b` or a left prefix of it, read in one direction, with the same partial predicate and INCLUDE covered."""
    if a.method != b.method or a.where != b.where or len(a.cols) > len(b.cols):
        return False
    if [c[0] for c in a.cols] != [c[0] for c in b.cols[:len(a.cols)]]:
        return False
    flips = {x[1] != y[1] for x, y in zip(a.cols, b.cols)}
    if len(flips) > 1 and any(x[1] or y[1] for x, y in zip(a.cols, b.cols)):
        # directions disagree on some columns and not on others: only equal-direction prefixes are the same order
        return False
    return set(a.include) <= set(b.names) | set(b.include)


def candidates_for(r: Read, cfg: dict, literal_only: set[str]) -> list[tuple[Key, str]]:
    """The ideal index (and its forms) for one read: [(key, kind)]."""
    out: list[tuple[Key, str]] = []
    where_all = tuple(sorted(set(r.consts)))
    eq = [c for c in r.eq if cfg["expressions"] or not c.startswith("expr:")]
    lit_where = tuple(sorted(set(where_all) | {r.literal_eq[c] for c in eq if c in literal_only and c in r.literal_eq}))
    eq_key = [c for c in eq if c not in literal_only or c not in r.literal_eq]
    for keep_lit in ((True, False) if cfg["partial_from_literals"] and len(eq_key) != len(eq) else (True,)):
        cols = eq if keep_lit else eq_key
        where = where_all if keep_lit else lit_where
        if r.has_filter:
            tail: list[tuple] = []
            if r.sort:
                tail = [(s["column"], s["desc"]) for s in r.sort if s["column"] not in cols]
                key = [(c, False) for c in cols] + tail
            else:
                key = [(c, False) for c in cols] + [(c, False) for c in r.in_ if c not in cols] + [(c, False) for c in r.range[:1] if c not in cols]
            key = key[:cfg["max_key_columns"]]
            if key:
                kind = "expression_index" if any(c[0].startswith("expr:") for c in key) else "partial_index" if where else "index"
                out.append((Key(cols=tuple(key), where=where), kind))
                if where and r.sort:
                    pass
        elif r.joins and cfg["join_keys"]:
            key = [(c, False) for c in r.joins][:cfg["max_key_columns"]]
            out.append((Key(cols=tuple(key), where=where), "partial_index" if where else "index"))
        elif r.sort and where:
            key = [(s["column"], s["desc"]) for s in r.sort][:cfg["max_key_columns"]]
            out.append((Key(cols=tuple(key), where=where), "partial_index"))
    if not r.has_filter and not r.joins and r.group and cfg["group_only_reads"] and r.reads is not None and set(r.reads) <= set(r.group):
        out.append((Key(cols=tuple((g, False) for g in r.group)[:cfg["max_key_columns"]], where=where_all), "covering_index"))
    return out


def permutations(k: Key, r_eq: set[str], cfg: dict) -> list[Key]:
    """`k` with its leading equality block in every order (when it is short enough)."""
    n = 0
    while n < len(k.cols) and k.cols[n][0] in r_eq and not k.cols[n][1]:
        n += 1
    if n < 2 or n > cfg["max_permuted_columns"]:
        return [k]
    head, tail = k.cols[:n], k.cols[n:]
    return [Key(cols=tuple(p) + tail, include=k.include, where=k.where) for p in itertools.permutations(head)]


# ---- definitions ---------------------------------------------------------------------------------------------------

@dataclass
class TableDef:
    name: str                           # as created (case kept)
    columns: dict[str, str]
    indexes: list[Index]
    source: str                         # real catalog | repository | assembled
    index_basis: list[str] = field(default_factory=list)
    foreign_keys: list[dict] = field(default_factory=list)
    catalog_indexes: list[dict] = field(default_factory=list)   # pulled: name, is_valid, scans, bytes, is_unique, is_primary
    rows: int | None = None
    create_sql: str = ""
    is_view: bool = False               # a view (CREATE VIEW found in the repository): an index can not be built on it


RESERVED = {"all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "both", "case", "cast", "check", "collate", "column",
            "constraint", "create", "current_catalog", "current_date", "current_role", "current_time", "current_timestamp", "current_user",
            "default", "deferrable", "desc", "distinct", "do", "else", "end", "except", "false", "fetch", "for", "foreign", "from", "grant",
            "group", "having", "in", "initially", "intersect", "into", "lateral", "leading", "limit", "localtime", "localtimestamp", "not",
            "null", "offset", "on", "only", "or", "order", "placing", "primary", "references", "returning", "select", "session_user", "some",
            "symmetric", "table", "then", "to", "trailing", "true", "union", "unique", "user", "using", "variadic", "when", "where", "window",
            "with", "authorization", "binary", "collation", "concurrently", "cross", "current_schema", "freeze", "full", "ilike", "inner",
            "is", "isnull", "join", "left", "like", "natural", "notnull", "outer", "overlaps", "right", "similar", "tablesample", "verbose"}


def _ident(name: str) -> str:
    """A name as DDL writes it: bare when the server folds it to itself and it is not a reserved word, else quoted."""
    return name if re.fullmatch(r"[a-z_][a-z0-9_$]*", name) and name not in RESERVED else '"' + name.replace('"', '""') + '"'


def qualified(name: str) -> str:
    return ".".join(_ident(p) for p in name.split("."))


def _table_text(root: str | None, defined_at: list[str]) -> list[str]:
    """CREATE TABLE statements at the places discovery recorded (file:line), read from the repository."""
    from .discover.schema import _balanced
    out = []
    for d in defined_at or []:
        f, _, ln = str(d).rpartition(":")
        if not root or not f or not ln.isdigit():
            continue
        try:
            text = open(os.path.join(root, f), errors="replace").read()
        except OSError:
            continue
        start = sum(len(x) + 1 for x in text.split("\n")[:max(int(ln) - 1, 0)])
        m = re.search(r"CREATE\s+(?:UNLOGGED\s+)?TABLE[^(;]*\(", text[start:start + 600], re.I)
        if not m:
            continue
        open_at = start + m.end() - 1
        end = _balanced(text, open_at)
        if end > 0:
            out.append(text[start + m.start():end])
    return out


def definitions(inventory: dict | None, rank: dict | None = None, facts=None, root: str | None = None,
                wanted: set[str] | None = None) -> dict[str, TableDef]:
    """Short name -> the table's definition with every index known, by the best source there is."""
    out: dict[str, TableDef] = {}
    inv_tables = {short(t.get("name")): t for t in (inventory or {}).get("tables") or [] if not t.get("test_only") and t.get("name")}
    names = set(wanted or inv_tables) | {short(d["name"]) for d in (rank or {}).get("table_definitions") or []}
    # 1. the real catalog
    if facts:
        try:
            real = facts.tables(ENGINE) or {}
        except Exception:
            real = {}
        for key, t in real.items():
            s = short(key)
            if s not in names or not t.get("create_sql"):
                continue
            pt = parse_definition(t["create_sql"], t.get("name") or key)
            out[s] = TableDef(name=pt.name.split(".")[-1] if pt.name else t.get("name"), columns=dict(pt.columns), indexes=list(pt.indexes),
                              source="real catalog", index_basis=["catalog"], foreign_keys=foreign_keys(t["create_sql"]),
                              catalog_indexes=[{k: i.get(k) for k in ("name", "is_valid", "scans", "bytes", "is_unique", "is_primary")}
                                               for i in t.get("indexes") or []], rows=t.get("rows"), create_sql=t["create_sql"])
    # 2. rank.json's definitions: what the sandbox builds
    for d in (rank or {}).get("table_definitions") or []:
        s = short(d["name"])
        if s in out or not d.get("create_sql"):
            continue
        pt = parse_definition(d["create_sql"], d["name"])
        out[s] = TableDef(name=pt.name or d["name"], columns=dict(pt.columns), indexes=list(pt.indexes),
                          source="assembled" if d.get("inferred") else "repository", index_basis=["rank.json definition"],
                          foreign_keys=foreign_keys(d["create_sql"]), rows=d.get("rows"), create_sql=d["create_sql"])
    # 3. the inventory: ORM indexes, CREATE INDEX found by text search, keys of the CREATE TABLE text
    rest = {n for n in names if n not in out and n in inv_tables}
    found: dict[str, list[dict]] = {}
    dropped: dict[str, tuple] = {}
    if rest and root:
        from .engines.pg_hints import index_statements
        views: set[str] = set()
        found, dropped = index_statements(root, rest, views=views)
        for v in views & rest:
            out[v] = TableDef(name=str(inv_tables[v]["name"]).split(".")[-1], columns={}, indexes=[], source="repository",
                              index_basis=["view"], is_view=True)
        rest -= views
    for s in sorted(rest):
        t = inv_tables[s]
        cols = {c["name"]: c.get("type") or "text" for c in t.get("columns") or [] if isinstance(c, dict) and c.get("name")}
        name = str(t["name"]).split(".")[-1]
        basis: list[str] = []
        indexes: list[Index] = []
        fks: list[dict] = []
        for text in _table_text(root, t.get("defined_at") or []):
            pt = parse_table(text)
            if pt is None:
                continue
            for ix in pt.indexes:
                if ix.name not in {i.name for i in indexes}:
                    indexes.append(ix)
            fks += foreign_keys(text)
            basis.append("create_table")
        for k, ix in enumerate(t.get("indexes") or []):
            cc = [c for c in ix.get("columns") or [] if isinstance(c, str) and c]
            if not cc:
                continue
            indexes.append(Index(name=ix.get("name") or f"{name}_orm_{k}", table=name, unique=bool(ix.get("unique")), primary=bool(ix.get("primary")),
                                 columns=[IndexColumn(text=c, column=c) for c in cc]))
            basis.append("orm") if "orm" not in basis else None
        for h in found.get(s, []):
            if h.get("test"):
                continue
            stmt = statement_kind(h["sql"])
            from .engines.pg_ddl import parse_index
            ix = parse_index(h["sql"]) if stmt in ("index", "unique_index") else None
            if ix is None:
                continue
            gone = dropped.get(ix.name.lower())
            if gone and gone > (h.get("file", ""), h.get("line", 0)):
                continue            # dropped by a later migration
            if ix.name not in {i.name for i in indexes}:
                indexes.append(ix)
                if "text_search" not in basis:
                    basis.append("text_search")
        pk = [c.strip().strip('"`') for c in str(t.get("primary_key") or "").split(",") if re.fullmatch(r"\s*[\"`]?\w+[\"`]?\s*", c)]
        if pk and not any(i.primary for i in indexes) and all(c in cols or not cols for c in pk):
            indexes.append(Index(name=f"{name}_pkey", table=name, unique=True, primary=True, columns=[IndexColumn(text=c, column=c) for c in pk]))
            basis.append("primary_key")
        elif not any(i.primary for i in indexes) and "id" in cols:
            indexes.append(Index(name=f"{name}_pkey", table=name, unique=True, primary=True, columns=[IndexColumn(text="id", column="id")]))
            basis.append("primary_key_assumed")
        out[s] = TableDef(name=name, columns=cols, indexes=_one_per_source(indexes, name), source="repository", index_basis=basis, foreign_keys=fks)
    return out


def _one_per_source(indexes: list[Index], table: str) -> list[Index]:
    """One index seen by two sources (an ORM model and the migration that creates it, a CREATE TABLE key and the
    inventory's primary key) is one index: kept once, with its real name when one source has it. Two indexes of the same
    key from one source stay two (a real duplicate, for hygiene)."""
    out: list[Index] = []
    seen: dict[tuple, Index] = {}
    for ix in indexes:
        k = key_of_index(ix)
        ident = (k.method, tuple(k.names), _norm_dir(list(k.cols)), k.where, tuple(sorted(k.include)))
        prev = seen.get(ident)
        synthetic = lambda i: not i.name or i.name.endswith("_pkey") and i.primary or f"{table}_orm_" in i.name   # noqa: E731
        if prev is not None and (synthetic(ix) or synthetic(prev)):
            if synthetic(prev) and not synthetic(ix):
                ix.unique, ix.primary = ix.unique or prev.unique, ix.primary or prev.primary
                out[out.index(prev)] = ix
                seen[ident] = ix
            else:
                prev.unique, prev.primary = prev.unique or ix.unique, prev.primary or ix.primary
            continue
        seen.setdefault(ident, ix)
        out.append(ix)
    return out


# ---- statements and their weights --------------------------------------------------------------------------------

def statements(inventory: dict | None, facts=None, cfg: dict | None = None) -> list[dict]:
    """Every SELECT text CodeCop knows, once, with its weight: measured (a pull matched it) or static (code evidence)."""
    from .scenarios import statements as all_statements
    cfg = cfg or settings_of(None)
    skip = set(cfg["skip_roles"])
    raw = all_statements(inventory, facts, ENGINE if facts else None)
    pulled = [s for s in raw if s["sql_from"] == "query_log"]
    by_site: dict[str, dict] = {}
    for q in pulled:
        if q.get("located") in ("exact", "template", "tag"):
            for sid in q.get("site_ids") or []:
                by_site.setdefault(sid, q)
    sites = {c.get("id"): c for c in (inventory or {}).get("call_sites") or [] if c.get("id")}
    out: dict[str, dict] = {}
    used_shapes: set[str] = set()
    from .advisors import owns
    for s in raw:
        if s["sql_from"] == "query_log" or not owns(s.get("engine"), ENGINE, inventory):
            continue
        from .rank import site_role
        if (s.get("role") or "") in skip or site_role(s) in skip:
            continue
        site = sites.get((s.get("site_ids") or [None])[0]) or {}
        key = "h:" + (site.get("sql_hash") or hashlib.sha1(s["text"].encode()).hexdigest()[:12])
        q = next((by_site[x] for x in s.get("site_ids") or [] if x in by_site), None)
        st = out.get(key)
        if st is None:
            st = out[key] = {"ref": s["ref"], "refs": [], "sql_from": s["sql_from"], "text": s["text"], "site_ids": [], "file": s.get("file"),
                             "line": s.get("line"), "symbol": s.get("symbol"), "hash": None, "static": 0.0, "measured": None}
        st["refs"].append(s["ref"])
        st["site_ids"] += [x for x in s.get("site_ids") or [] if x]
        origins = max(int(site.get("origin_count") or 0), 1)
        st["static"] += origins * (cfg["static_loop_factor"] if site.get("in_loop") else 1.0)
        if q is not None and q["hash"] not in used_shapes:
            used_shapes.add(q["hash"])
            st["hash"] = q["hash"]
            st["measured"] = (st["measured"] or 0) + int((q.get("measured") or {}).get("read_bytes") or 0)
            st["measured_text"] = q["text"]
    for q in pulled:
        if q["hash"] in used_shapes:
            continue
        out["q:" + q["hash"]] = {"ref": q["ref"], "refs": [q["ref"]], "sql_from": "query_log", "text": q["text"], "site_ids": q.get("site_ids") or [],
                                 "file": None, "line": None, "symbol": None, "hash": q["hash"], "static": 0.0,
                                 "measured": int((q.get("measured") or {}).get("read_bytes") or 0)}
    return list(out.values())


def update_columns(inventory: dict | None) -> dict[str, set[str]]:
    """Table -> columns some UPDATE statement in the code sets: an index on one of them costs those updates their HOT path."""
    from .advisors import owns
    out: dict[str, set[str]] = defaultdict(set)
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("is_test") or s.get("statement") != "update" or not s.get("sql") or not owns(s.get("engine"), ENGINE, inventory):
            continue
        tree, _ = parse(s["sql"])
        if not isinstance(tree, exp.Update):
            continue
        t = tree.this
        name = short(t.name if isinstance(t, exp.Table) else "")
        for e in tree.expressions or []:
            if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column):
                out[name].add(e.this.name)
    return out


# ---- the advisor ---------------------------------------------------------------------------------------------------

def index_name(table: str, k: Key) -> str:
    parts = [re.sub(r"\W+", "_", n.removeprefix("expr:")).strip("_") for n in k.names]
    base = f"codecop_{short(table)}_{'_'.join(parts)}"
    if k.include:
        base += "_cov"
    if k.where:
        base += "_part"
    base = re.sub(r"_+", "_", base).lower()
    if len(base) > 55:
        base = base[:46] + "_" + hashlib.sha1(repr(k.ident()).encode()).hexdigest()[:8]
    return base + "_idx" if not base.endswith("_idx") else base


def ddl_of(table: str, k: Key, name: str) -> str:
    cols = []
    for n, d in k.cols:
        text = f"({n.removeprefix('expr:')})" if n.startswith("expr:") else _ident(n)
        cols.append(text + (" DESC" if d else ""))
    inc = f" INCLUDE ({', '.join(_ident(c) for c in k.include)})" if k.include else ""
    where = f" WHERE {' AND '.join(k.where)}" if k.where else ""
    return f"CREATE INDEX {name} ON {qualified(table)} ({', '.join(cols)}){inc}{where}"


def _key_public(k: Key) -> dict:
    return {"columns": [{"column": n.removeprefix("expr:"), "expression": n.startswith("expr:"), "desc": d} for n, d in k.cols],
            "include": list(k.include), "where": " AND ".join(k.where), "method": k.method}


def _wanted(r: Read) -> dict:
    return {"eq": sorted(r.eq), "in": list(r.in_), "range": list(r.range[:1]), "sort": list(r.sort), "consts": sorted(r.consts),
            "joins": list(r.joins) if not r.has_filter else [], "group": list(r.group)}


def advise(inventory: dict | None, rank: dict | None = None, facts=None, root: str | None = None, settings: dict | None = None) -> dict:
    """advisor.json: per table, the existing indexes, the proposed ones with the statements each serves, and hygiene."""
    cfg = settings_of(settings)
    stmts = statements(inventory, facts, cfg)
    # the tables the statements read
    wanted: set[str] = set()
    parsed = []
    unparsed = 0
    # a text with parts known only at run time is read from the statement as it runs when there is one: the one production
    # ran (a pull), else the runnable form a ranked candidate carries (rank.json; its text was completed by the agent)
    runnable = {c["id"]: c["baseline_sql"] for c in (rank or {}).get("candidates") or []
                if c.get("sql_from") != "query_log" and c.get("id") and c.get("baseline_sql")}
    for st in stmts:
        text, st["text_from"] = st["text"], "code" if st["sql_from"] != "query_log" else "query_log"
        if FRAGMENT.search(st["text"] or ""):
            if st.get("measured_text"):
                text, st["text_from"] = st["measured_text"], "query_log"
            elif any(x in runnable for x in st.get("site_ids") or []) and not RUNTIME_CONDITION.search(st["text"] or ""):
                # (the caller's scope of a class method, `WHERE «scope of the relation x is called on» AND key = «key»`,
                # has no value an agent can fill in: a runnable form without it reads another set of rows; the code's
                # text stays, and the statement is scored, never measured)
                text, st["text_from"] = next(runnable[x] for x in st["site_ids"] if x in runnable), "rank"
        tree, runtime = parse(text)
        if tree is None:
            unparsed += 1
            continue
        names = {short(t.name) for t in tree.find_all(exp.Table) if t.name}
        wanted |= names
        parsed.append((st, tree, runtime, text))
    defs = definitions(inventory, rank, facts, root, wanted)
    cols = {s: set(d.columns) for s, d in defs.items()}
    updated = update_columns(inventory)
    per_table: dict[str, list[tuple[dict, Read]]] = defaultdict(list)
    measured_any = any(st.get("measured") for st in stmts)
    infos = []
    for st, tree, runtime, text in parsed:
        # with a pull, a statement no measured shape matched still counts, after every measured one
        st["weight"] = float(st["measured"] or 0) + (float(st["static"] or 1.0) * 1e-9 if measured_any else float(st["static"] or 1.0))
        st["basis"] = "measured" if st.get("measured") else "static"
        st["runtime_parts"] = runtime
        binds: dict[str, tuple] = {}
        names = {short(t.name) for t in tree.find_all(exp.Table) if t.name}
        for r in reads_of(tree, {n: cols[n] for n in names if n in cols}, cfg, runtime):
            per_table[r.table].append((st, r))
            binds.update(r.params)
        for node in list(tree.find_all(exp.Limit)) + list(tree.find_all(exp.Offset)):
            p = _placeholder(node.expression) if node.expression is not None else None
            if p:
                binds[p] = ("", "", "limit" if isinstance(node, exp.Limit) else "offset")
        every = {x for x in (_placeholder(n) for n in tree.find_all(exp.Placeholder, exp.Parameter)) if x}
        infos.append({"ref": st["ref"], "refs": st["refs"], "site_ids": st.get("site_ids") or [], "hash": st.get("hash"), "sql_from": st["sql_from"],
                      "text_from": st.get("text_from"), "text": text, "runtime_parts": runtime, "tables": sorted(names & set(cols)),
                      "binds": {p: list(v) for p, v in binds.items()}, "unbound": sorted(every - set(binds)),
                      "positional": len(re.findall(r"(?<![\w?])\?(?![\w?|&-])", prepare_sql(text)[0])), "weight": st["weight"], "basis": st["basis"],
                      "file": st.get("file"), "line": st.get("line")})
    tables_out, suggestions, handoffs = [], [], []
    order = sorted(per_table, key=lambda t: -sum(st["weight"] for st in {id(s): s for s, _ in per_table[t]}.values()))
    n = 0
    for t in order[: cfg["max_tables"]]:
        d = defs[t]
        got = _advise_table(t, d, per_table[t], cfg, updated.get(t, set()))
        tables_out.append(got["table"])
        handoffs += got["handoffs"]
        for s in got["suggestions"]:
            n += 1
            s["id"] = f"IX-{n:03d}"
            # identity across runs (the id is a place in this run): what bench records and plans are matched by
            s["fingerprint"] = hashlib.sha1("|".join([ENGINE, s["kind"], s["table"], *s["ddl"]]).encode()).hexdigest()[:12]
            suggestions.append(s)
        for s in got["suggestions"]:
            if s.get("covering_of_key"):
                s["covering_of"] = next((x["id"] for x in got["suggestions"] if x.get("_key") == s["covering_of_key"]), None)
            if s.get("alternative_of_key"):
                s["alternative_of"] = next((x["id"] for x in got["suggestions"] if x.get("_key") == s["alternative_of_key"]), None)
    for s in suggestions:
        s.pop("_key", None)
        s.pop("covering_of_key", None)
        s.pop("alternative_of_key", None)
    hygiene_rows = hygiene(defs, facts)
    doc = {
        "schema_version": SCHEMA_VERSION, "engine": ENGINE, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "settings": cfg,
        "basis": {"weights": "measured" if measured_any else "static",
                  "definitions_from": sorted({defs[t].source for t in per_table if t in defs}),
                  "statements_read": len(stmts), "statements_parsed": len(parsed), "statements_unparsed": unparsed},
        "tables": tables_out, "table_suggestions": suggestions, "handoffs": handoffs, "hygiene": hygiene_rows,
        # the statements as the advisor read them: local only (the bench runs them), never uploaded
        "statements": infos,
    }
    doc["summary"] = summarize(doc)
    return doc


def _canon_key(k: Key, columns: dict[str, str]) -> Key:
    lower = {c.lower(): c for c in columns}
    return Key(cols=tuple((n if n.startswith("expr:") else lower.get(n.lower(), n), dsc) for n, dsc in k.cols),
               include=tuple(lower.get(x.lower(), x) for x in k.include), where=k.where, method=k.method, unique=k.unique)


def _bool_only(k: Key, d: TableDef) -> bool:
    """Every key column is a boolean (by the definition's type): such an index selects half the table at best."""
    types = {c.lower(): (t or "") for c, t in d.columns.items()}
    return bool(k.cols) and all(re.match(r"\s*bool", types.get(n.lower(), ""), re.I) for n, _ in k.cols)


def _lead_bools(k: Key, d: TableDef) -> int:
    types = {c.lower(): (t or "") for c, t in d.columns.items()}
    n = 0
    for name, _ in k.cols:
        if not re.match(r"\s*bool", types.get(name.lower(), ""), re.I):
            break
        n += 1
    return n


def not_columns(k: Key, d: TableDef) -> list[str]:
    """The key and INCLUDE names that are not columns of the table's definition (`total_spend`, the alias of
    SUM(spend) a statement orders by). Empty when the definition lists no columns (nothing to check against)."""
    if not d.columns:
        return []
    have = {c.lower() for c in d.columns}
    return [n for n in list(k.names) + list(k.include) if not n.startswith("expr:") and n.lower() not in have]


def _advise_table(t: str, d: TableDef, rows: list[tuple[dict, Read]], cfg: dict, updated: set[str]) -> dict:
    existing = [(ix, _canon_key(key_of_index(ix), d.columns)) for ix in d.indexes]
    weight = {}
    for st, _ in rows:
        weight[st["ref"]] = st["weight"]
    total = sum(weight.values()) or 1.0
    # literal equality columns: a partial index's predicate only when no statement of the table compares the column otherwise
    compared = set().union(*[r.compared for _, r in rows]) if rows else set()
    literal_only = {c for _, r in rows for c in r.literal_eq if c not in compared}
    reads = [(st, r, bool(not r.has_filter and not r.joins and r.group)) for st, r in rows]
    # what the existing indexes already give each read
    best = {}
    served_by = {}
    for i, (st, r, g) in enumerate(reads):
        b, by = 0.0, None
        for ix, k in existing:
            s = score(k, r, g)
            if (ix.unique or ix.primary) and k.method == "btree" and k.cols and set(k.where) <= set(r.consts) | set(r.literal_eq.values()) \
                    and set(k.names) <= set(r.eq) | set(r.in_) | (set(r.joins) if not r.has_filter else set()):
                s = 1.0         # every column of a unique key is pinned: one row at most
            if s > b:
                b, by = s, ix.name
        best[i], served_by[i] = b, by
    initial = dict(best)
    pool: dict[tuple, tuple[Key, str]] = {}
    for st, r, g in reads:
        if r.runtime_where:
            continue            # its real filter is assembled at run time: it is scored, never the source of a candidate
        for k, kind in candidates_for(r, cfg, literal_only):
            if not_columns(Key(cols=k.cols), d):
                continue            # a name the table does not have (an output alias, an aggregate): the index can not be built
            if not_columns(k, d):
                k = dataclasses.replace(k, include=tuple(c for c in k.include if c not in not_columns(k, d)))
            for p in permutations(k, set(r.eq), cfg):
                if p.ident() not in pool or kind == "covering_index":
                    pool[p.ident()] = (p, kind)      # a narrow, read-whole form wins over the same key for a filter
    chosen: list[dict] = []
    handoffs = _handoffs(t, d, reads, existing, best)

    def gain_of(k: Key) -> tuple[float, dict[int, float]]:
        per = {}
        total_gain = 0.0
        for i, (st, r, g) in enumerate(reads):
            s = score(k, r, g)
            if s > best[i]:
                per[i] = s
                total_gain += weight[st["ref"]] * (s - best[i])
        return total_gain, per

    refinements: dict[tuple, dict] = {}
    cut: list[str] = []
    small =d.rows is not None and int(d.rows) < cfg["min_table_rows"]
    while len(chosen) < cfg["max_indexes_per_table"] and pool and not small:
        scored = []
        for ident, (k, kind) in pool.items():
            narrow = kind == "covering_index" and not k.include       # read whole: a wider index with it as prefix does not serve
            same = (lambda a, b: a.ident() == b.ident() or (a.names == b.names and a.where == b.where)) if narrow else prefix_of
            # an existing index that leads with its columns is already there (a wider one read whole costs more bytes, never
            # a problem to fix); among the new ones the narrow form stays apart
            if any(prefix_of(k, ek) for _, ek in existing) or any(same(k, c["key"]) for c in chosen):
                continue
            if d.is_view or (cfg["skip_boolean_keys"] and _bool_only(k, d)):
                continue            # no index on a view; a key of booleans alone is left to a partial index's predicate
            gsum, per = gain_of(k)
            # a key led by a filter column no existing index leads with is not a refinement: it is the only index that
            # can seek on that column (an equality an existing index pins, `status = 'x'`, may hold for most rows)
            new_lead = bool(k.names) and not any(ek.names and ek.names[0] == k.names[0] for _, ek in existing)
            if gsum > 0 and not cfg["propose_eq_refinements"] and not new_lead and per and all(
                    initial[i] > 0 and not reads[i][1].sort and not reads[i][1].range and not reads[i][2] for i in per):
                # every statement it improves already has an existing index pinning an equality column, and it adds only
                # equality columns: whether that pays depends on selectivity the static pass does not have
                refinements.setdefault(ident, {"key": _key_public(k), "statements": sorted({reads[i][0]["ref"] for i in per}),
                                               "existing": sorted({served_by[i] for i in per if served_by[i]})})
                continue
            if gsum > 0:
                scored.append((gsum, len(k.where), -len(k.cols), ident, k, kind, per))
        if not scored:
            break
        # first a slot per filter column no existing or chosen index leads with, hottest first; then by gain. Equal gain:
        # fewer leading boolean columns, then a partial predicate, then fewer columns
        led = {ek.names[0] for _, ek in existing if ek.names} | {c["key"].names[0] for c in chosen if c["key"].names}
        scored.sort(key=lambda x: (bool(x[4].names) and x[4].names[0] in led, -x[0], _lead_bools(x[4], d), -x[1], -x[2], x[3]))
        gsum, _, _, ident, k, kind, per = scored[0]
        if gsum <= cfg["min_gain_share"] * total:
            break
        alts = [x for x in scored[1:] if abs(x[0] - gsum) < 1e-9 and set(x[4].names) == set(k.names) and x[4].where == k.where
                and x[4].names != k.names]
        entry = {"key": k, "kind": kind, "gain": gsum, "per": per, "alternatives": [(a[4], a[6]) for a in alts[:2]]}
        chosen.append(entry)
        for i, s in per.items():
            best[i] = max(best[i], s)
        pool.pop(ident, None)
        for a in alts:
            pool.pop(a[3], None)
        if len(chosen) >= cfg["max_indexes_per_table"]:
            # the cap stopped it: the leading columns of the candidates left, said in the table's entry
            led = {c["key"].names[0] for c in chosen if c["key"].names}
            cut = sorted({x[4].names[0] for x in scored[1:] if x[4].names and x[4].names[0] not in led and x not in alts})
    out = []
    table_weight = total
    for c in chosen:
        out.append(_suggestion(t, d, c["key"], c["kind"], c["per"], reads, weight, table_weight, existing, updated, cfg, "rule"))
        for a, per in c["alternatives"]:
            s = _suggestion(t, d, a, c["kind"], per, reads, weight, table_weight, existing, updated, cfg, "alternative_order")
            s["alternative_of_key"] = c["key"].ident()
            s["measure_both"] = True
            out.append(s)
        if cfg["covering"]:
            cov = _covering(c["key"], c["per"], reads, d, cfg)
            if cov is not None:
                _, per = gain_of(cov)
                per = per or {i: 1.0 for i in c["per"]}
                s = _suggestion(t, d, cov, "covering_index", per, reads, weight, table_weight, existing, updated, cfg, "covering")
                s["covering_of_key"] = c["key"].ident()
                out.append(s)
    table = {
        "table": d.name, "definition": d.source, "index_basis": d.index_basis, "rows": d.rows,
        **({"small_table": True} if small else {}),
        "statements": len({st["ref"] for st, _ in rows}), "statement_refs": sorted({st["ref"] for st, _ in rows}), "weight": round(table_weight, 3),
        "existing_indexes": [{"name": ix.name, "columns": [c.text + (" DESC" if c.desc else "") for c in ix.columns], "include": ix.include,
                              "where": ix.where, "method": ix.method, "unique": ix.unique, "primary": ix.primary} for ix, _ in existing],
        "already_served": sorted({st["ref"] for i, (st, r, g) in enumerate(reads) if served_by[i] and initial[i] >= 1.0}),
        # equality-only refinements of an existing index, not proposed (`propose_eq_refinements`): evidence for the reader
        "refinements": list(refinements.values())[:10],
        # leading columns of candidates left out by `max_indexes_per_table` (a setting): raise it to measure them too
        **({"cut_by_cap": {"setting": "max_indexes_per_table", "limit": cfg["max_indexes_per_table"], "leading_columns": cut}} if cut else {}),
        "unserved_after": sorted({st["ref"] for i, (st, r, g) in enumerate(reads) if best[i] < 1.0 and (r.has_filter or r.joins or r.sort)}),
    }
    return {"table": table, "suggestions": out, "handoffs": handoffs}



def _initial(reads, existing, i) -> float:
    st, r, g = reads[i]
    return max((score(k, r, g) for _, k in existing), default=0.0)


def _covering(k: Key, per: dict[int, float], reads, d: TableDef, cfg: dict) -> Key | None:
    """The same key with the other columns its fully served reads need (INCLUDE): an index-only read. None when those
    reads read every column, a wide one, or more than `max_include_columns`."""
    need: set[str] = set()
    for i, s in per.items():
        st, r, g = reads[i]
        if s < 1.0 or r.reads is None:
            continue            # a read of every column is made index-only by no INCLUDE: it is left out of the union
        extra = {c for c in r.reads if c not in k.names and (c in d.columns or not d.columns)}
        if any(WIDE_TYPE.search(d.columns.get(c, "")) for c in extra) or len(need | extra) > cfg["max_include_columns"]:
            continue
        need |= extra
    if not need:
        return None
    return Key(cols=k.cols, include=tuple(sorted(need)), where=k.where)


def _suggestion(t, d: TableDef, k: Key, kind: str, per: dict[int, float], reads, weight, table_weight, existing, updated, cfg, source) -> dict:
    name = index_name(d.name, k)
    serves: dict[str, dict] = {}
    for i, s in per.items():
        st, r, g = reads[i]
        cur = serves.get(st["ref"])
        if cur is None or s > cur["score"]:
            serves[st["ref"]] = {"statement": st["ref"], "site_ids": st.get("site_ids") or [], "sql_from": st["sql_from"],
                                 "file": st.get("file"), "line": st.get("line"), "weight": round(weight[st["ref"]], 3),
                                 "share": round(weight[st["ref"]] / table_weight, 4) if table_weight else None,
                                 "basis": st["basis"], "score": round(s, 3), "wanted": _wanted(r),
                                 "runtime_parts": bool(st.get("runtime_parts")), "text_from": st.get("text_from") or "code"}
    others = sorted({st["ref"] for st, _, _ in reads if st["ref"] not in serves})
    served_w = sum(x["weight"] for x in serves.values())
    extends = [ix.name for ix, ek in existing if ek.method == "btree" and not ek.unique and prefix_of(Key(cols=ek.cols, where=ek.where), Key(cols=k.cols, where=k.where))
               and len(ek.cols) < len(k.cols)]
    fk = {c for f in d.foreign_keys for c in f["columns"] if short(f["table"]) == short(d.name)}
    return {
        "engine": ENGINE, "kind": kind, "table": d.name, "name": name, "ddl": [ddl_of(d.name, k, name)], "key": _key_public(k), "_key": k.ident(),
        "source": source, "serves": sorted(serves.values(), key=lambda x: -x["weight"]), "other_statements": others,
        "read_load_share": round(served_w / table_weight, 4) if table_weight else None,
        "basis": {"weights": "measured" if any(x["basis"] == "measured" for x in serves.values()) else "static", "definition_from": d.source,
                  "index_basis": d.index_basis},
        "extends": extends, "makes_redundant": extends,
        "foreign_key_columns": sorted(fk & set(k.names)),
        "updated_columns": sorted(updated & set(k.names) | (updated & set(k.include))),
        "index_only_claim": kind == "covering_index",
        "read_gain": None, "write_cost": None, "size": None, "visibility": None,
        "verdict": {"state": "not_judged", "reason": "bench_not_run", "from": "run", "evidence": {}},
    }


def _handoffs(t: str, d: TableDef, reads, existing, best) -> list[dict]:
    """Filters on a cast or date function of a column that an existing index would serve if the filter named the column."""
    out = []
    for i, (st, r, g) in enumerate(reads):
        for w in r.wrapped:
            if not w["rewrite"] or w["immutable"]:
                continue
            plain = Read(table=r.table, eq=dict(r.eq), in_=list(r.in_), range=list(r.range), sort=list(r.sort), consts=dict(r.consts),
                         literal_eq=dict(r.literal_eq))
            if w["op"] == "eq" and w["func"] in ("cast", "coalesce", "lower", "upper"):
                plain.eq[w["column"]] = "param"
            else:
                _add_range(plain, w["column"])
            for ix, k in existing:
                if score(k, plain) > best[i] + 1e-9:
                    out.append({"table": d.name, "statement": st["ref"], "column": w["column"], "wrapper": w["func"], "index": ix.name,
                                "scenario": "key_unusable", "rule": "key_wrapped", "change": "unwrap_key_column",
                                "proof": "evidence_only"})
                    break
    seen, uniq = set(), []
    for h in out:
        key = (h["statement"], h["column"], h["index"])
        if key not in seen:
            seen.add(key)
            uniq.append(h)
    return uniq


# ---- hygiene: evidence only ----------------------------------------------------------------------------------------

ZERO_SCAN_CAVEAT = ("not used since statistics began: the time statistics were last reset is not known; check every "
                    "server (replicas too) and the jobs that run rarely before removing")


def hygiene(defs: dict[str, TableDef], facts=None) -> list[dict]:
    """Exact duplicates and redundant left-prefix indexes (from the definitions), and with a pull invalid indexes and
    indexes with no scan. Evidence only: never a fix, never a verdict."""
    out = []
    for s, d in sorted(defs.items()):
        keyed = [(ix, key_of_index(ix)) for ix in d.indexes]
        # an index known only from an ORM model's column list carries no predicate and no direction: no hygiene claim on it
        keyed = [(ix, k) for ix, k in keyed if f"{d.name}_orm_" not in ix.name]
        for (a, ka), (b, kb) in itertools.combinations(keyed, 2):
            same = ka.method == kb.method and ka.where == kb.where and ka.names == kb.names and _norm_dir(list(ka.cols)) == _norm_dir(list(kb.cols)) \
                and set(ka.include) == set(kb.include)
            if same:
                keep, drop = (a, b) if (a.primary or a.unique) and not (b.primary or b.unique) else (b, a) if (b.primary or b.unique) else (a, b)
                if drop.primary or (drop.unique and not keep.unique):
                    continue
                out.append({"code": "duplicate_index", "table": d.name, "index": drop.name, "same_as": keep.name, "definition_from": d.source,
                            "evidence": "same method, columns, directions and predicate", "trade_off": "every write updates both"})
                continue
            for x, kx, y, ky in ((a, ka, b, kb), (b, kb, a, ka)):
                if x.unique or x.primary or kx.method != "btree" or len(kx.cols) >= len(ky.cols):
                    continue
                if prefix_of(Key(cols=kx.cols, include=kx.include, where=kx.where), Key(cols=ky.cols, include=ky.include, where=ky.where)):
                    out.append({"code": "redundant_prefix_index", "table": d.name, "index": x.name, "covered_by": y.name, "definition_from": d.source,
                                "evidence": "its columns are a left prefix of the other index's, same predicate",
                                "caveat": "a smaller index can still be cheaper for some scans; measure before removing"})
        for ci in d.catalog_indexes:
            if ci.get("is_valid") is False:
                out.append({"code": "invalid_index", "table": d.name, "index": ci.get("name"), "definition_from": "real catalog",
                            "evidence": "is_valid is false: a failed CREATE INDEX CONCURRENTLY left it; it is kept up to date and never read",
                            "bytes": ci.get("bytes")})
            elif int(ci.get("scans") or 0) == 0 and not ci.get("is_unique") and not ci.get("is_primary"):
                out.append({"code": "unused_index", "table": d.name, "index": ci.get("name"), "definition_from": "real catalog",
                            "evidence": "idx_scan = 0", "caveat": ZERO_SCAN_CAVEAT, "bytes": ci.get("bytes")})
    return out


# ---- outcomes, after the sandbox ----------------------------------------------------------------------------------

def slower_in_time(rows: list[dict], settings: dict | None = None) -> list[dict]:
    """The measured statements (served or not) the index made clearly slower in time: after > regression_time_ratio x
    before and slower by more than regression_time_floor_ms. Rows and pages equal do not excuse it: the time is what the
    caller waits for. [{statement, before_ms, after_ms, ratio, serves}]."""
    cfg = {**DEFAULTS, **{k: v for k, v in (settings or {}).items() if k in DEFAULTS and isinstance(v, (int, float))}}
    ratio, floor = float(cfg["regression_time_ratio"]), float(cfg["regression_time_floor_ms"])
    out = []
    for x in rows or []:
        b, a = x.get("before") or {}, x.get("after") or {}
        if b.get("ok") is False or a.get("ok") is False:
            continue
        try:
            bm, am = float(b.get("duration_ms")), float(a.get("duration_ms"))
        except (TypeError, ValueError):
            continue
        if bm > 0 and am > ratio * bm and am - bm > floor:
            out.append({"statement": x.get("statement"), "before_ms": round(bm, 3), "after_ms": round(am, 3), "ratio": round(am / bm, 2),
                        "serves": bool(x.get("serves"))})
    return out


def _work_filters(sql: str, table: str) -> list[tuple[str, list[str], str]]:
    """The conjuncts of a statement's filter on `table` that pick the rows still needing work, whose share generated data
    cannot know: a status-like column compared with values (`status IN ('queued', 'running')`), and a column compared
    with another column of the same row (`synced_rev IS NULL OR synced_rev <> rev`, `a IS DISTINCT FROM b`: a "needs
    work" flag; independent generated columns make it true for nearly every row, while production's pending rows are
    few). [(kind 'state' | 'flag', its columns, the conjunct as SQL with its literals)]; [] when not understood."""
    from .knownvalues import status_like
    from .partialidx import _where_of
    if not sql:
        return []
    try:
        tree = sqlglot.parse_one(CODECOP_PARAM.sub("NULL", re.sub(r"(?m)^\s*--.*$", "", sql)), read="postgres")
    except Exception:       # noqa: BLE001 -- not understood: no claim either way
        return []
    out = []
    for c in _where_of(tree, str(table).replace('"', "").split(".")[-1].lower()):
        cols = sorted({x.name.lower() for x in c.find_all(exp.Column)})
        if any(isinstance(n, (exp.NEQ, exp.NullSafeNEQ)) and isinstance(n.this, exp.Column) and isinstance(n.expression, exp.Column)
               for n in c.find_all(exp.NEQ, exp.NullSafeNEQ)):
            out.append(("flag", cols, f"({c.sql(dialect='postgres')})" if isinstance(c, exp.Or) else c.sql(dialect="postgres")))
        elif len(cols) == 1 and status_like(cols[0]) and isinstance(c, (exp.EQ, exp.In)) and not c.find(exp.Null):
            out.append(("state", cols, c.sql(dialect="postgres")))
    return out


def _state_share_only(s: dict, x: dict) -> list[str]:
    """The columns picking the rows still needing work (status-like columns a statement filters by value, and the columns
    of a "needs work" flag, _work_filters) of a won statement the index serves by its order alone: the index neither keys
    nor predicates them and leads with no column the statement fixes by equality, so it finds those rows by walking an
    order (the statement sorts and stops early) and the gain depends on the share and age of the rows in those states.
    [] when the index keys the state or narrows by an equality first."""
    from .knownvalues import status_like
    serve = next((y for y in s.get("serves") or [] if y.get("statement") == x.get("statement")), None)
    wanted = (serve or {}).get("wanted") or {}
    if not wanted.get("sort"):
        return []
    key = s.get("key") or {}
    cols = [str(c.get("column") or "").lower() for c in key.get("columns") or []]
    where = str(key.get("where") or "").lower()
    if cols and cols[0] in [c.lower() for c in wanted.get("eq") or []]:
        return []
    sort = {str(c.get("column") or "").lower() for c in wanted["sort"] if isinstance(c, dict)}

    def held(c: str) -> bool:
        return c.lower() in cols or bool(re.search(r"\b" + re.escape(c.lower()) + r"\b", where))
    states = [c for c in list(wanted.get("eq") or []) + list(wanted.get("in") or []) if status_like(c)]
    if any(held(c) for c in states):
        return []
    # a flag's own columns may include the sort column (`rev <> updated_at ORDER BY updated_at`): the others decide
    flags = sorted({c for k, cs, _ in _work_filters(x.get("run_sql") or "", s.get("table") or "") if k == "flag"
                    for c in cs if c not in sort})
    if flags and any(held(c) for c in flags):
        return []
    return sorted(set(states) | set(flags))


def _partial_on_states(s: dict, xs: list[dict]) -> dict:
    """The partial index a statement that walks an order to find its in-flight rows wants instead: its equality columns
    and its order, kept only for the rows its state / flag filters pick (`CREATE INDEX ON jobs (created_at) WHERE status
    IN ('queued', 'running')`). Not measured: a suggestion with the problem, never a fix. {} when no filter is literal."""
    for x in xs:
        serve = next((y for y in s.get("serves") or [] if y.get("statement") == x.get("statement")), None)
        wanted = (serve or {}).get("wanted") or {}
        conds = [sql for _, _, sql in _work_filters(x.get("run_sql") or "", s.get("table") or "")]
        if not conds or not wanted.get("sort"):
            continue
        from .knownvalues import status_like
        lead = [c for c in wanted.get("eq") or [] if not status_like(c)]
        order = [f"{c['column']}{' DESC' if c.get('desc') else ''}" for c in wanted["sort"] if isinstance(c, dict) and c.get("column")]
        keyed = list(dict.fromkeys(lead + order))
        if keyed:
            return {"partial_index": f"CREATE INDEX ON {s.get('table')} ({', '.join(keyed)}) WHERE {' AND '.join(conds)}",
                    "partial_index_measured": False}
    return {}


def verdict_of(s: dict, measured: dict | None, insert_settings: dict | None = None, bench_ran: bool = False,
               settings: dict | None = None, write_class: dict | None = None, blocker_settings: dict | None = None) -> dict:
    """One of the four states for one suggestion, from what advisor_bench measured (`measured`: its record). `settings`:
    the advisor's (DEFAULTS), for the time-regression thresholds. `write_class`: how busy the suggestion's table is with
    inserts (worth.write_class): the insert limit is then weighed exactly as a statement finding's (worth.reweigh_insert),
    so one index on one table gets one verdict whichever path proposed it."""
    from . import blockers

    def done(state, reason, src="sandbox", **ev):
        return {"state": state, "reason": reason, "from": src, "evidence": ev}

    if measured is None:
        if not bench_ran:
            return done("not_judged", "bench_not_run", "run", claimed=len(s.get("serves") or []))
        return done("not_judged", "statements_not_runnable", "run", claimed=len(s.get("serves") or []))
    if measured.get("skip"):
        return done("not_judged", measured["skip"], error_class=measured.get("error_class") or "")
    serves = [x for x in measured.get("statements") or [] if x.get("serves")]
    others = [x for x in measured.get("statements") or [] if not x.get("serves")]
    ran = [x for x in serves if x.get("verdict") and x["verdict"] not in ("failed", "untested")]
    if not ran:
        return done("not_judged", "statements_not_runnable" if not serves or all(x.get("how") == "bound_here" for x in serves) else "sandbox_could_not_run",
                    claimed=len(s.get("serves") or []), measured=0)
    honest = [x.get("honest_verdict") or x["verdict"] for x in ran]
    if "rejected" in honest:
        return done("blocked", "fix_results_differ", statements=len(ran))
    regress = [x["statement"] for x in others if x.get("verdict") == "slower"]
    # a statement the index is meant to serve that got slower with it: never Fixed while one does
    regress += [x["statement"] for x, h in zip(ran, honest) if h == "slower" or x.get("verdict") == "slower"]
    slow = slower_in_time([x for x in measured.get("statements") or [] if x.get("verdict") not in ("failed", "untested")], settings) \
        if s.get("engine") != "mongodb" else []      # MongoDB: whole milliseconds, never deciding alone (examined counts decide)
    regress += [x["statement"] for x in slow if x["statement"] not in regress]
    wins = [x for x, h in zip(ran, honest) if h == "win"]
    ev = {"statements_measured": len(ran), "statements_won": len(wins), "claimed_not_measured": len(s.get("serves") or []) - len(ran)}
    if slow:
        ev["slower_in_time"] = slow
    bs = blockers.settings_of(blocker_settings)
    min_ms = float(bs["negligible_saved_ms"])
    floor = float(bs["read_per_returned_floor"])
    if wins and all(_state_share_only(s, x) for x in wins):
        # the index finds the rows in a few states by walking an order (`ORDER BY updated_at LIMIT n`), the state filter
        # outside its key: how far it walks is where those rows sit in the order, which generated data does not know. Never
        # a win; but the statement's own read (it reads far more than it returns) is still a problem, whose fix is a
        # partial index on the in-flight states: "Problem found, no fix yet", with that index named.
        states = sorted({c for x in wins for c in _state_share_only(s, x)})
        if any(not already_served(x.get("before") or {}, min_ms, floor) for x in wins):
            return done("blocked", "needs_partial_index_on_states", **ev, states=states, **_partial_on_states(s, wins))
        return done("not_judged", "depends_on_state_share", **ev, states=states)
    if wins:
        ic = s.get("write_cost")
        if ic and ic.get("measured"):
            # the limits as set now: a record measured earlier is judged again with them
            from .writecost import near_limit, settings_of as wc_settings, within
            wc = wc_settings(insert_settings)
            ic = s["write_cost"] = {**ic, "within": within(ic, wc), "near_limit": near_limit(ic, wc)}
            if write_class:
                from . import worth
                ic = s["write_cost"] = worth.reweigh_insert(ic, write_class, blockers.settings_of(blocker_settings),
                                                            float(wc["insert_cost_max_time_ratio"]), insert_settings)
        ok, costly, unmeasured = blockers.insert_cost_rule([{"kind": "index", "insert_cost": ic}], insert_settings or {})
        if regress:
            return done("blocked", "fix_slows_other_statements", **ev, slower=regress, trade_off=True)
        if costly:
            if (ic or {}).get("near_limit"):
                return done("blocked", "insert_cost_near_limit", **ev, trade_off=True, insert_time_ratio_range=ic.get("insert_time_ratio_range"))
            return done("blocked", "fix_costs_inserts", **ev, trade_off=True)
        if unmeasured:
            return done("not_judged", "insert_cost_not_measured", **ev)
        if ic is None:
            ev["insert_cost"] = {"measured": False, "reason": "not_measured"}
        return done("fixed", "verified", **ev)
    if any(h == "mixed" for h in honest):
        return done("not_judged", "sameness_not_shown", **ev)
    if all(x.get("reason", "").startswith(("the baseline already reads little", "the baseline already examines little")) for x in ran):
        return done("nothing_to_gain", "already_cheap_measured", **ev)
    # nothing read less, and nothing shows a problem to fix: every statement already reads only the rows it returns, or
    # already finds its rows through an index and takes under negligible_saved_ms. "Needs another fix" would claim a
    # problem the measurement does not show.
    served = [already_served(x.get("before") or {}, min_ms, floor) for x in ran]
    if all(served):
        return done("nothing_to_gain", "already_cheap_measured", **ev, already_served=served)
    walk = [x for x in ran if _state_share_only(s, x)]
    return done("blocked", "no_variant_reads_less", **ev, **_partial_on_states(s, walk))


FULL_SCAN_NODES = ("seq scan", "parallel seq scan", "collscan", "scan ")


def already_served(before: dict, min_ms: float, floor: float = 1.0) -> str:
    """Why a statement no index idea read less for has nothing to fix ("reads_what_it_returns", "index_and_fast"), or "".
    `floor`: blockers' read_per_returned_floor: a read of at most that many rows per row it returns (8,000 read for 4,000
    returned, a whole table read for most of its rows) is at its floor, no index returns those rows reading fewer. Its
    slack rows are not added: a sandbox table of a few dozen rows says nothing about one that grows."""
    if not before.get("ok"):
        return ""
    rows, returned = int(before.get("read_rows") or 0), int(before.get("result_rows") or 0)
    if rows <= max(returned, 1) or (returned > 0 and rows <= returned * max(float(floor), 1.0)):
        return "reads_what_it_returns"
    nodes = [str(n).lower() for n in before.get("node_types") or []]
    ms = before.get("duration_ms")
    if nodes and not any(n.startswith(FULL_SCAN_NODES) for n in nodes) and isinstance(ms, (int, float)) and ms < min_ms:
        return "index_and_fast"
    return ""


def summarize(doc: dict) -> dict:
    sugg = doc.get("table_suggestions") or []
    states = {s: 0 for s in STATES}
    reasons: dict[str, int] = defaultdict(int)
    for s in sugg:
        v = s.get("verdict") or {}
        if v.get("state") in states:
            states[v["state"]] += 1
            reasons[f"{v['state']}:{v.get('reason')}"] += 1
    return {"tables": len(doc.get("tables") or []), "tables_with_suggestions": len({s["table"] for s in sugg}),
            "suggestions": len(sugg), "by_kind": {k: sum(1 for s in sugg if s["kind"] == k) for k in KINDS},
            "statements_served": len({x["statement"] for s in sugg for x in s.get("serves") or []}),
            "handoffs": len(doc.get("handoffs") or []), "hygiene": {c: sum(1 for h in doc.get("hygiene") or [] if h["code"] == c)
                                                                     for c in ("duplicate_index", "redundant_prefix_index", "invalid_index", "unused_index")},
            "states": states, "reasons": dict(reasons)}


# ---- the shared shape: findings.json and the bundle ----------------------------------------------------------------

# This advisor's outcome reasons in the codes both advisors send (run_bundle.schema.json $defs.table_suggestion)
SHARED_REASON = {"fix_slows_other_statements": "regresses_other_statements", "statements_not_runnable": "claimed_not_measured"}
VERDICT_OF = {"verified": "verified", "no_variant_reads_less": "no_change", "fix_results_differ": "results_differ",
              "fix_costs_inserts": "trade_off", "insert_cost_near_limit": "trade_off", "regresses_other_statements": "regresses",
              "bench_not_run": "claimed", "claimed_not_measured": "claimed", "sandbox_table_not_loaded": "failed",
              "sandbox_could_not_run": "failed", "sameness_not_shown": "evidence_only", "insert_cost_not_measured": "not_measured",
              "parameters_match_no_rows": "not_measured", "already_cheap_measured": "no_change", "same_as_another": "superseded",
              "negligible_gain": "no_change", "needs_production_fact": "evidence_only", "needs_partial_index_on_states": "no_change"}
WRITE_COST_KEYS = ("measured", "reason", "rows", "blocks", "rounds", "insert_time_ratio", "insert_time_ratios", "insert_time_ratio_range",
                   "written_bytes_ratio", "wal_bytes_ratio", "storage_ratio", "parts_ratio", "within", "near_limit", "thresholds",
                   "index_bytes", "wal_from")
DETAIL_KEYS = ("source", "covering_of", "alternative_of", "measure_both", "extends", "makes_redundant", "foreign_key_columns",
               "updated_columns", "index_only_claim")


def _scalar(v) -> bool:
    return v is None or isinstance(v, (int, float, bool, str))


def _plain(d: dict | None, keys=None) -> dict:
    """Scalars, lists of scalars and a `thresholds` dict of numbers: nothing nested, no error text."""
    out = {}
    for k, v in (d or {}).items():
        if (keys and k not in keys) or k in ("error", "basis", "rule"):
            continue
        if _scalar(v) or (isinstance(v, list) and all(_scalar(x) for x in v)):
            out[k] = v
        elif k == "thresholds" and isinstance(v, dict):
            out[k] = {a: b for a, b in v.items() if isinstance(b, (int, float))}
    return out


def _run(b: dict | None, a: dict | None, verdict, match) -> dict | None:
    if not isinstance(b, dict) or not isinstance(a, dict) or b.get("ok") is False or a.get("ok") is False:
        return None
    return {"before_bytes": b.get("read_bytes"), "after_bytes": a.get("read_bytes"), "before_rows": b.get("read_rows"),
            "after_rows": a.get("read_rows"), "before_pages": b.get("pages"), "after_pages": a.get("pages"), "verdict": verdict,
            "results_match": match}


def shared_serve(x: dict) -> dict:
    """One statement a suggestion serves, in the shared shape: the run the verdict uses is `measured.typical` (for an
    index-only read, the run with pages not all-visible); PostgreSQL facts under `engine_detail`."""
    measured_row = x.get("role") == "measured"
    verdict = (x.get("honest_verdict") or x.get("verdict")) if measured_row else None
    typical = _run(x.get("before_touched") or x.get("before"), x.get("after_touched") or x.get("after"), verdict,
                   x.get("results_match")) if measured_row else None
    ed = {k: x.get(k) for k in ("score", "role", "runtime_parts", "text_from", "index_only", "how", "why_not_measured") if x.get(k) is not None}
    if measured_row and x.get("before_touched"):
        fresh = _run(x.get("before"), x.get("after"), x.get("verdict"), x.get("results_match"))
        if fresh:
            ed["fresh_run"] = {k: fresh[k] for k in ("before_bytes", "after_bytes", "verdict")}
    return {"statement": x.get("statement"), "finding": x.get("finding"), "sql_from": x.get("sql_from"),
            "located": "site" if x.get("sql_from") in ("code", "orm") else None, "file": x.get("file"), "line": x.get("line"),
            "site_ids": list(x.get("site_ids") or []), "weight": x.get("weight"), "weight_share": x.get("share"),
            "weight_basis": x.get("basis"), "claimed": typical is None, "measured": {"typical": typical} if typical else None,
            "verdict": verdict, "engine_used": x.get("uses_index") if measured_row and isinstance(x.get("uses_index"), bool) else None,
            "engine_detail": ed}


def _weighted_ratio(serves: list[dict]) -> float | None:
    rows = [(float(x.get("weight") or 0), x["measured"]["typical"]) for x in serves if not x["claimed"]]
    rows = [(w, t) for w, t in rows if (t.get("before_bytes") or 0) > 0 and t.get("after_bytes") is not None]
    if not rows:
        return None
    ws = [w for w, _ in rows] if any(w for w, _ in rows) else [1.0] * len(rows)
    return round(sum(w * t["after_bytes"] / t["before_bytes"] for w, (_, t) in zip(ws, rows)) / sum(ws), 4)


def shared(s: dict, clean=lambda t: t) -> dict:
    """One suggestion in the shared shape both advisors send (run_bundle.schema.json $defs.table_suggestion): the
    common fields as the ClickHouse advisor names them; the index's key and the PostgreSQL facts under `engine_detail`.
    No statement text, no parameter values: the DDL is the proposed index, a literal replaced by ?."""
    v = s.get("verdict") or {}
    reason = SHARED_REASON.get(v.get("reason"), v.get("reason") or "bench_not_run")
    serves = [shared_serve(x) for x in s.get("serves") or []]
    measured = [x for x in serves if not x["claimed"]]
    basis = s.get("basis") or {}
    key = s.get("key") or {}
    rg = s.get("read_gain") or {}
    ed = {"method": key.get("method"),
          "columns": [(c.get("column") or "") + (" desc" if c.get("desc") else "") for c in key.get("columns") or [] if isinstance(c, dict)],
          "expressions": [c.get("column") for c in key.get("columns") or [] if isinstance(c, dict) and c.get("expression")],
          "include": list(key.get("include") or []), "where": clean(key.get("where") or ""),
          **{k: s.get(k) for k in DETAIL_KEYS if s.get(k) not in (None, [], "")},
          **{k: basis.get(k) for k in ("weights", "definition_from", "index_basis") if basis.get(k) is not None},
          **{k: rg.get(k) for k in ("pages_before", "pages_after", "weighted_share_saved", "statements_claimed") if rg.get(k) is not None}}
    if isinstance(s.get("visibility"), dict):
        ed["visibility"] = _plain(s["visibility"])
    ev = {k: x for k, x in (v.get("evidence") or {}).items() if _scalar(x) or (isinstance(x, list) and all(_scalar(y) for y in x))}
    if isinstance((v.get("evidence") or {}).get("index_suggestion"), dict):     # an index to add's numbers (indexadd.facts)
        ix = v["evidence"]["index_suggestion"]
        # the existing index it nearly repeats by its counts only: its name and columns may come from a real catalog
        ev["index_suggestion"] = {**_plain(ix), **({"near_index": _plain(ix["near_index"], ("shared", "of", "covers_key"))}
                                                   if isinstance(ix.get("near_index"), dict) else {})}
    slow = {x.get("statement"): x for x in (v.get("evidence") or {}).get("slower_in_time") or [] if isinstance(x, dict)}
    words = ""
    if v.get("reason") == "fix_slows_other_statements" and slow:
        top = max(float(x.get("ratio") or 0) for x in slow.values())
        words = (f"{len(slow)} measured statement(s) ran clearly slower with it (up to x{top:g} the time): a trade-off, "
                 "not a fix")
        ev["slower_in_time"] = len(slow)
        ev["slower_in_time_max_ratio"] = top
    elif v.get("reason") == "same_as_another" and (v.get("evidence") or {}).get("same_fix_of") == "statement_finding":
        words = f"verified, the same index as statement finding {(v.get('evidence') or {}).get('same_fix_as')} (a permutation, a covering twin or a prefix): counted there once"
    elif (v.get("evidence") or {}).get("partial_index"):
        words = (("measured on generated data only: it finds the rows in a few states by walking an order; "
                  if v.get("reason") == "needs_partial_index_on_states" else "")
                 + f"the statement walks an order to find its in-flight rows; the fix to try is a partial index on those states: "
                   f"{v['evidence']['partial_index']} (not measured)")
    grows = (v.get("evidence") or {}).get("grows")
    possible = (v.get("evidence") or {}).get("possible")
    if not words and isinstance(possible, dict) and possible.get("words"):
        words = str(possible["words"])          # a possible fix (advisor_sqlite.judge): its numbers and the size question
    if not words and isinstance(grows, dict) and grows.get("words"):
        # measured again on a larger table (advisor_growth.py, advisor_worth.grown)
        words = str(grows["words"])
        if (grows.get("matters_from") or {}).get("rows"):
            ev["matters_from_rows"] = int(grows["matters_from"]["rows"])
    wc = s.get("write_cost")
    size = s.get("size") or {}
    shares = [x["weight_share"] for x in measured if x.get("weight_share") is not None]
    return {
        "id": s["id"], "fingerprint": s.get("fingerprint") or hashlib.sha1("|".join([ENGINE, s["kind"], s["table"], *s["ddl"]]).encode()).hexdigest()[:12],
        "engine": s.get("engine") or ENGINE, "kind": s["kind"], "table": s["table"], "name": s.get("name"), "ddl": [clean(x) for x in s.get("ddl") or []],
        "serves": serves,
        "read_gain": {"basis": "measured" if measured else "claimed", "load_share": s.get("read_load_share"),
                      "load_share_basis": basis.get("weights") or "static", "statements": len(serves),
                      "statements_measured": len(measured), "read_ratio_typical": _weighted_ratio(serves), "read_ratio_heavy": None,
                      "measured_load_share": round(sum(shares), 6) if shares else (0.0 if not measured else None)},
        "write_cost": _plain(wc, WRITE_COST_KEYS) if isinstance(wc, dict) else None,
        "size": {"bytes_sandbox": size.get("index_bytes"), "table_bytes_sandbox": None, "basis": size.get("at") or "sandbox scale"}
        if size.get("index_bytes") is not None else None,
        "verdict": VERDICT_OF.get(reason, "claimed"),
        "outcome": {"state": v.get("state") or "not_judged", "reason": reason, "evidence": ev, **({"words": words} if words else {})},
        "basis": "rule",
        "others_measured": [{"statement": x.get("statement"), "finding": None,
                             "verdict": "slower" if x.get("statement") in slow else x.get("verdict"),
                             "read_ratio": round(((x.get("after") or {}).get("read_bytes") or 0) /(x.get("before") or {})["read_bytes"], 4)
                             if (x.get("before") or {}).get("read_bytes") else None}
                            for x in s.get("not_served_checked") or []],
        "engine_detail": ed,
    }


def for_upload(doc: dict, databases: set[str] | None = None) -> dict | None:
    """What findings.json and the bundle carry: {table_suggestions (the shared shape), index_hygiene, advice}. Shapes,
    codes and numbers: the DDL is the proposed index (names of the repository's tables and columns, never a value: a
    partial predicate's literal is replaced by ?), nothing from a real catalog's definitions and no database name."""
    if not doc or not isinstance(doc.get("table_suggestions"), list):
        return None
    from .observed import strip_databases

    def clean(text: str) -> str:
        text = re.sub(r"'(?:[^']|'')*'", "?", text or "")
        text = re.sub(r"(?<![\w$])-?\d+(?:\.\d+)?(?![\w])", "?", text)
        return strip_databases(text, databases or set()) if databases else text

    hyg = [{"engine": ENGINE, **{k: h.get(k) for k in ("code", "table", "index", "same_as", "covered_by", "caveat", "bytes") if h.get(k) is not None}}
           for h in doc.get("hygiene") or []]
    return {"table_suggestions": [shared(s, clean) for s in doc["table_suggestions"]], "index_hygiene": hyg,
            "advice": {"summary": doc.get("summary") or summarize(doc),
                       "basis": {k: v for k, v in (doc.get("basis") or {}).items() if k != "definitions_from"},
                       "handoffs": [{k: h.get(k) for k in ("table", "statement", "column", "wrapper", "index", "scenario", "rule", "proof")}
                                    for h in doc.get("handoffs") or []]}}
