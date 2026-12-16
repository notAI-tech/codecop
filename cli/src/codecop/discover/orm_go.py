"""Go ORMs and query builders: the SQL a call chain stands for.

xorm (sessions, `xorm.io/builder` conditions, model structs), GORM, squirrel, go-sqlbuilder. A chain such as
`db.GetEngine(ctx).Where("repo_id = ?", id).Find(&issues)` has no SQL string anywhere; this module follows the
chain, the variables it is assembled in, and the model struct behind it, and writes the statement the library
would send. ent reads are translated in orm_ent.py, bun chains in orm_go_bun.py; goqu is counted, not translated.

What is written follows the shared convention for ORM sites:

- a site is a RawSite with `resolution: "orm"` and an `orm` object {library, model_or_table, operation,
  confidence, notes};
- tables and columns are the real ones (TableName(), struct tags, the library's naming rule);
- a part that an `if` decides, or a value the source does not say, is a «run-time part». A conditional filter
  is written `AND («predicate»)` so the predicate stays readable;
- a call the library runs as several statements (FindAndCount, Preload) gives one site per statement;
- when the model, the table or the base of a builder cannot be determined nothing is written: the call is
  counted with its reason in `summary.orm`.

A function that runs a statement on a model its caller chooses (`func Find[T any](ctx, opts FindOptions)`,
`func Insert(ctx, beans ...any)`) is a wrapper: the site is written at each caller, with the caller's model and
conditions. A call inside a loop to a function that loads rows is reported at the loop, once per statement it
runs, as the N+1 it is.
"""

from __future__ import annotations

import copy
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from tree_sitter import Node

from .base import PLACEHOLDER, RawSite, trim
from .go import (CASE_TYPES, FUNC_DECL, STRING_TYPES, GoFile, _strip_parens, _txt, _within, call_args,
                 callee_name, decode_string, param_names, param_type)
from . import orm_go_types as T
from .orm_go_types import Model, TypeRef, Types
from . import orm_go_pop

# ---- settings (`[discover]` in codecop.toml) --------------------------------------------------------------------
# Longest source text kept inside one run-time part: `orm_marker_chars`.
DEFAULT_MARKER_CHARS = 2000
MARKER_CHARS = DEFAULT_MARKER_CHARS
# How many rounds wrappers of wrappers are followed: `orm_wrapper_rounds`.
DEFAULT_WRAPPER_ROUNDS = 4
WRAPPER_ROUNDS = DEFAULT_WRAPPER_ROUNDS
# How many calls down from a loop a row-loading function is looked for, and the most statements one call in a
# loop is reported with: `orm_loop_hops`, `orm_loop_statements`. 0 hops turns the loop sites off.
DEFAULT_LOOP_HOPS = 2
LOOP_HOPS = DEFAULT_LOOP_HOPS
DEFAULT_LOOP_STATEMENTS = 12
LOOP_STATEMENTS = DEFAULT_LOOP_STATEMENTS
# Whether test files are translated too: `orm_in_tests`. Off by default: a test's statements are never ranked, and
# test suites of ORM projects hold several times more calls than the application.
IN_TESTS = False

TRANSLATED = ("xorm", "gorm", "squirrel", "sqlbuilder", "xbuilder", "bun", "pop")
MUTABLE = ("xorm", "sqlbuilder", "bun", "pop")       # a method call changes the receiver; the others return a new value

TERMINALS = {
    "xorm": {"Find", "Get", "Count", "Exist", "Iterate", "Rows", "FindAndCount", "Insert", "InsertOne", "InsertMulti",
             "Update", "Delete", "Truncate", "Sum", "SumInt", "Sums", "SumsInt"},
    "gorm": {"First", "Take", "Last", "Find", "FindInBatches", "Count", "Pluck", "Scan", "Row", "Rows", "Create",
             "CreateInBatches", "Save", "Update", "Updates", "UpdateColumn", "UpdateColumns", "Delete", "FirstOrCreate",
             "FirstOrInit"},
    "squirrel": {"ToSql", "MustSql", "Query", "QueryRow", "Exec", "Scan", "QueryContext", "QueryRowContext", "ExecContext",
                 "ScanContext"},
    "sqlbuilder": {"Build", "BuildWithFlavor"},
    "xbuilder": {"ToSQL", "ToBoundSQL"},
    "bun": {"Scan", "Exec", "Count", "Exists", "ScanAndCount", "Rows"},
    "goqu": {"ToSQL", "Executor", "ScanStructs", "ScanStruct", "ScanVals", "ScanVal", "Exec", "Count", "Pluck"},
    "pop": orm_go_pop.TERMINALS,
}
RAW_TERMINALS = {"xorm": {"Exec", "Query", "QueryString", "QueryInterface", "QuerySliceString"}, "gorm": {"Exec", "Raw"}}
ALL_TERMINALS = set().union(*TERMINALS.values())
T.NOT_CHAINING.update(ALL_TERMINALS - {"Update", "Delete", "Insert"})      # squirrel and bun build with these names
ASSOC_TERMINALS = {"Find", "Append", "Replace", "Delete", "Clear", "Count"}
ENT_BUILD = {"Query", "Create", "CreateBulk", "Update", "UpdateOne", "UpdateOneID", "Delete", "DeleteOne", "DeleteOneID"}
ENT_TERMINALS = {"All", "AllX", "Only", "OnlyX", "First", "FirstX", "Count", "CountX", "Exist", "ExistX", "IDs", "IDsX", "Save",
                 "SaveX", "Exec", "ExecX", "OnlyID", "FirstID"}
EXECUTOR = re.compile(r"Builder|Sqlizer")
FLAVORS = {"ClickHouse": "clickhouse", "PostgreSQL": "postgres", "MySQL": "mysql", "SQLite": "sqlite", "SQLServer": "mssql",
           "Oracle": "oracle"}
TOK = "\x01"
TOKEN = re.compile(r"\x01([PM]):([^\x01]*)\x01")
DEFER_OPEN, DEFER_CLOSE, EMPTY = "\x03", "\x04", "\x05"


def marker(text: str) -> str:
    """A run-time part: one line, no nested markers, no closing mark inside."""
    text = PLACEHOLDER.sub("…", " ".join(text.split())).replace("«", "<").replace("»", ">").replace("{", "{ ").replace("*/", "* /")
    if len(text) > MARKER_CHARS:
        text = text[: MARKER_CHARS - 1] + "…"
    return "«" + text + "»"


def _is_marker(text: str) -> bool:
    return bool(re.fullmatch(r"«[^»]*»", text.strip()))


def _has_top_or(text: str) -> bool:
    depth = 0
    for m in re.finditer(r"[()]|\bOR\b", PLACEHOLDER.sub("x", text), re.I):
        if m.group(0) == "(":
            depth += 1
        elif m.group(0) == ")":
            depth -= 1
        elif depth == 0:
            return True
    return False


def _paren(text: str) -> str:
    return f"({text})" if _has_top_or(text) or _is_marker(text) else text


class Cond:
    """A predicate: SQL text, "" for the empty condition."""
    __slots__ = ("text",)

    def __init__(self, text: str = ""):
        self.text = text

    def clone(self) -> "Cond":
        return Cond(self.text)

    def and_(self, other: str) -> None:
        if other:
            self.text = f"{_paren(self.text)} AND {_paren(other)}" if self.text else other

    def or_(self, other: str) -> None:
        if other:
            self.text = f"({self.text}) OR ({other})" if self.text else other


class Q:
    """A statement under construction."""

    def __init__(self, lib: str, kind: str = ""):
        self.lib = lib
        self.kind = kind                 # select | insert | update | delete | "" (not decided yet)
        self.table = ""                  # as written after FROM / INTO / UPDATE
        self.alias = ""
        self.model: Model | None = None
        self.cols: list[str] = []
        self.omit: list[str] = []
        self.distinct = False
        self.joins: list[str] = []
        self.where = ""
        self.use_pk = False              # xorm .ID(x): the model's primary key = ?
        self.group: list[str] = []
        self.having: list[str] = []
        self.order: list[str] = []
        self.limit = ""
        self.offset = ""
        self.sets: list[str] = []
        self.ins_cols: list[str] | None = None
        self.ins_select = ""
        self.options: list[str] = []
        self.prefix: list[str] = []
        self.suffix: list[str] = []
        self.tail: list[str] = []        # run-time parts that are not predicates
        self.preloads: list[str] = []
        self.flags: set[str] = set()
        self.notes: list[str] = []
        self.opaque = ""                 # why the base of this builder is unknown ("" when it is known)
        self.cond_mode = False           # operations applied now are decided at run time
        self.engine = ""
        self.assoc = ""
        self.union = ""                  # a complete statement text (UNION of builders)
        self.dynamic = False             # something other than a conditional filter is a run-time part

    def clone(self) -> "Q":
        c = copy.copy(self)
        for k, v in self.__dict__.items():
            if isinstance(v, (list, set)):
                setattr(c, k, type(v)(v))
        return c

    TEXT_FIELDS = ("table", "alias", "where", "limit", "offset", "ins_select", "union")
    LIST_FIELDS = ("cols", "joins", "group", "having", "order", "sets", "prefix", "suffix", "tail")

    def map_text(self, fn) -> None:
        """Rewrite every piece of SQL text this statement holds."""
        for k in self.TEXT_FIELDS:
            setattr(self, k, fn(getattr(self, k)))
        for k in self.LIST_FIELDS:
            setattr(self, k, [fn(x) for x in getattr(self, k)])
        if self.ins_cols is not None:
            self.ins_cols = [fn(x) for x in self.ins_cols]

    def all_text(self) -> str:
        parts = [getattr(self, k) for k in self.TEXT_FIELDS]
        for k in self.LIST_FIELDS:
            parts.extend(getattr(self, k))
        return "\n".join(parts + (self.ins_cols or []))

    def and_(self, text: str) -> None:
        if text:
            self.where = f"{_paren(self.where)} AND {_paren(text)}" if self.where else _paren(text) if _is_marker(text) else text

    def or_(self, text: str) -> None:
        if text:
            self.where = f"({self.where}) OR ({text})" if self.where else text


@dataclass
class Stmt:
    sql: str
    operation: str
    target: str                       # model or table
    confidence: str = "high"
    notes: list[str] = field(default_factory=list)
    engine: str = ""


@dataclass
class OrmSite(RawSite):
    orm: dict | None = None


class Env:
    """Values that stand in for names while an expression is evaluated."""
    __slots__ = ("cur", "params")

    def __init__(self, cur: dict | None = None, params: dict | None = None):
        self.cur = cur or {}             # the variable being folded: its state so far
        self.params = params or {}       # arguments bound to the parameters of a function being read


@dataclass
class Template:
    """A statement inside a wrapper: its model or conditions come from the wrapper's caller."""
    gf: GoFile
    func: Node
    q: Q
    name: str
    args: list[Node]
    call: Node
    lib: str


@dataclass
class Stats:
    seen: Counter = field(default_factory=Counter)
    seen_tests: Counter = field(default_factory=Counter)
    emitted: Counter = field(default_factory=Counter)
    statements: Counter = field(default_factory=Counter)
    reasons: dict = field(default_factory=lambda: defaultdict(Counter))
    untranslated: list = field(default_factory=list)       # (library, file, line, reason, detail)
    raw: Counter = field(default_factory=Counter)          # raw SQL sent through the library: the string extractor's
    errors: int = 0
    loop_sites: int = 0
    wrapper_calls: int = 0


class Unresolved(Exception):
    """This call cannot be written as SQL; the message is the reason that is counted."""


class Ev:
    def __init__(self, ctx, types: Types):
        self.ctx = ctx
        self.types = types
        self.stats = Stats()
        self.sites: list[OrmSite] = []
        self.templates: dict[tuple[str, str, str], list[Template]] = defaultdict(list)
        self.template_names: set[str] = set()
        self._muts: dict[str, dict[tuple[int, str], list[Node]]] = {}
        self._inline_memo: dict[int, object] = {}
        self._inline_busy: set[int] = set()
        self._field_inits: dict[str, dict[str, list[tuple[GoFile, Node, Node]]]] = {}
        self.by_func: dict[tuple[str, int], list[OrmSite]] = defaultdict(list)     # (file, function node id) -> sites
        self.replaced: set[tuple[str, str, str]] = set()                         # (file, symbol, variable) a builder's SQL went to
        self.replaced_by: dict[tuple[str, str, str], object] = {}                # ... and the builder's site that stands for it
        self._depth = 0

    # ================================================================ evaluation
    def eval(self, gf: GoFile, node: Node | None, at: Node | None, env: Env | None = None, depth: int = 0):
        """A Q or a Cond for an expression, or None when it is neither."""
        node = _strip_parens(node)
        if node is None or depth > T.DEPTH:
            return None
        at = at if at is not None else node
        t = node.type
        if t == "identifier":
            return self._ident(gf, node, at, env, depth)
        if t == "call_expression":
            return self._call(gf, node, at, env, depth)
        if t == "composite_literal":
            return self._literal(gf, node, at, env, depth)
        if t == "selector_expression":
            return self._selector(gf, node, at, env, depth)
        if t == "unary_expression":
            return self.eval(gf, node.child_by_field_name("operand"), at, env, depth)
        return None

    def _typed_root(self, gf: GoFile, node: Node, at: Node, param: str = ""):
        ref = self.types.type_of(gf, node, at)
        hit = self.types.lib_of(ref)
        if hit is None:
            return None
        lib, kind = hit
        if kind == "cond":
            return Cond(f"{TOK}P:{param}{TOK}" if param else marker(_txt(node)))
        if kind == "assoc":
            return None
        q = Q(lib)
        if lib == "bun":
            key = self.types.named(ref)
            if key is not None and self.types.bun_shaped(key[0]):
                from .base import path_engine
                q.engine = path_engine(key[0] + "/x.go")      # a repository's own bun-shaped client: `pkg/clickhouse/ch`
        if kind in ("select", "insert", "update", "delete", "builder", "cte"):
            q.kind = kind if kind in ("select", "insert", "update", "delete") else ""
            # a new(sqlbuilder.SelectBuilder)-style value has no base to miss; a parameter or a field does
            q.opaque = f"the builder is {'a parameter' if param else 'built elsewhere'} ({trim(_txt(node), 40)})"
        return q

    def _ident(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int):
        name = _txt(node)
        if env is not None and name in env.cur:
            return env.cur[name]
        local = gf._local(name, at)
        if local is None:
            hit = self.ctx.pkg_decls.get(gf.dir, {}).get(name)
            if hit is not None:
                owner = hit[0]
                value = owner.decls.get(name, (None,))[0]
                if value is not None:
                    v = self.eval(owner, value, value, None, depth + 1)
                    if v is not None:
                        return v
            return self._typed_root(gf, node, at)
        top, decl, later = local
        state = None
        if decl.kind == "param":
            if env is not None and name in env.params:
                state = env.params[name].clone()
            else:
                state = self._typed_root(gf, node, at, param=name)
        elif decl.kind != "range":
            if decl.value is not None and decl.index <= 0:
                state = self.eval(gf, decl.value, decl.node, env, depth + 1)
            if state is None:
                state = self._typed_root(gf, node, at)
                if isinstance(state, Q) and state.opaque and decl.value is None:
                    state.flags.add("zero")          # declared without a value: whatever is assigned first is the statement
                if isinstance(state, Q) and state.opaque and decl.value is not None:
                    v = _strip_parens(decl.value)
                    if v is not None and v.type in ("composite_literal", "unary_expression") or (
                            v is not None and v.type == "call_expression" and callee_name(v.child_by_field_name("function"))[0] == "new"):
                        state.opaque = ""          # a zero value: an empty builder
        if state is None:
            return None
        events: list[tuple[int, str, object]] = [(e.node.start_byte, "assign", e) for e in later if e.kind == "assign" and e.value is not None]
        # a bun DB or Tx (a pop Connection) is not changed by its methods (tx.Rollback(), db.NewSelect()...): only a query is
        if isinstance(state, Q) and state.lib in MUTABLE and not (state.lib in ("bun", "pop") and not state.kind):
            lo = decl.node.end_byte if decl.kind != "param" else 0
            for m in self.muts(gf).get((top.id, name), ()):
                if lo <= m.start_byte and m.end_byte <= at.start_byte:
                    events.append((m.start_byte, "mut", m))
            for m in self.muts(gf).get((top.id, "\x00" + name), ()):
                if lo <= m.start_byte and m.end_byte <= at.start_byte:
                    events.append((m.start_byte, "passed", m))
        events.sort(key=lambda e: e[0])
        for _pos, kind, e in events:
            anchor = e.node if kind == "assign" else e
            if self._exclusive(anchor, at) or self._returns_before(anchor, at, top):
                continue
            cond = gf._conditional(anchor, at, top)
            if kind == "passed":
                if isinstance(state, Q):
                    state.tail.append(marker(_txt(e)))      # a helper that takes the builder: what it adds is not followed
                    state.dynamic = True
                continue
            if kind == "assign":
                state = self._assign(gf, name, state, e, cond, env, depth)
            elif isinstance(state, Q):
                state = self._mutate(gf, state, e, cond, env, depth)
            if state is None:
                return None
        return state

    def _assign(self, gf: GoFile, name: str, state, e, cond: bool, env: Env | None, depth: int):
        if isinstance(state, Q):
            state.cond_mode = cond
        probe = state.clone() if cond and isinstance(state, Cond) else state
        inner = Env({**(env.cur if env else {}), name: probe}, env.params if env else None)
        new = self.eval(gf, e.value, e.node, inner, depth + 1)
        if isinstance(state, Q):
            state.cond_mode = False
        if new is state and isinstance(state, Q):
            return state
        if isinstance(state, Cond) and new is probe:
            if cond:            # `if x { cond = cond.And(...) }`: what was added is the optional part
                added = _added(state.text, probe.text)
                state.and_("(" + marker(added) + ")")
            return state
        if cond and isinstance(state, Q) and "zero" in state.flags and isinstance(new, Q) and not new.opaque:
            new.notes.append("assigned in one branch of several: this is the first branch")
            new.dynamic = True
            return new
        if new is None:
            if cond:
                self._runtime_note(state, _txt(e.node))
                return state
            return None
        if cond:
            # replaced on one path only: the base stays, the replacement is a run-time part
            self._runtime_note(state, _txt(e.node))
            return state
        return new

    def _runtime_note(self, state, text: str) -> None:
        if isinstance(state, Q):
            state.tail.append(marker(text))
            state.dynamic = True
        elif isinstance(state, Cond):
            state.and_("(" + marker(text) + ")")

    def _mutate(self, gf: GoFile, state: Q, outer: Node, cond: bool, env: Env | None, depth: int) -> Q | None:
        _root, ops = chain_of(outer)
        if any(name in TERMINALS.get(state.lib, ()) or name in RAW_TERMINALS.get(state.lib, ()) for name, _a, _c in ops):
            # a chain that runs a statement: xorm clears the session afterwards, so nothing it added stays
            if state.lib == "xorm" and not cond:
                fresh = Q(state.lib)
                fresh.engine = state.engine
                return fresh
            return state
        for name, args, call in ops:
            if state.lib == "sqlbuilder" and name in self.SB_VALUES:
                break                           # sb.E(...), sb.Var(...): a value, not a change
            state.cond_mode = cond
            out = self.apply(state, name, args, call, gf, outer, env, depth + 1)
            state.cond_mode = False
            if not isinstance(out, Q):
                break                           # sb.E(...), sb.Var(...): a value, not a change
            state = out
        return state

    @staticmethod
    def _returns_before(a: Node, b: Node, top: Node) -> bool:
        """`a` sits in a block that ends in a return and does not hold `b`: control never gets from `a` to `b`."""
        n = a.parent
        while n is not None and n.id != top.id:
            if n.type == "block" and not _within(b, n):
                stmts = n.named_children[0].named_children if n.named_children and n.named_children[0].type == "statement_list" \
                    else n.named_children
                if stmts and stmts[-1].type == "return_statement" and stmts[-1].start_byte >= a.end_byte:
                    return True
            n = n.parent
        return False

    @staticmethod
    def _exclusive(a: Node, b: Node) -> bool:
        """`a` and `b` sit in different arms of one if or switch: `a` never runs before `b`."""
        anc = set()
        n = b
        while n is not None:
            anc.add(n.id)
            n = n.parent
        prev, n = a, a.parent
        while n is not None and n.id not in anc:
            prev, n = n, n.parent
        if n is None:
            return False
        if n.type == "if_statement":
            cons, alt = n.child_by_field_name("consequence"), n.child_by_field_name("alternative")
            if cons is None or alt is None:
                return False
            return (_within(a, cons) and _within(b, alt)) or (_within(a, alt) and _within(b, cons))
        return prev.type in CASE_TYPES and not _within(b, prev) and any(_within(b, c) for c in n.children if c.type in CASE_TYPES)

    def muts(self, gf: GoFile) -> dict[tuple[int, str], list[Node]]:
        """Per (function, variable): the method chains called on the variable as statements."""
        got = self._muts.get(gf.rel)
        if got is not None:
            return got
        got = defaultdict(list)
        for c in gf.calls:
            p = c.parent
            if p is not None and p.type == "selector_expression" and p.parent is not None and p.parent.type == "call_expression":
                continue                        # not the end of its chain
            root, ops = chain_of(c)
            if p is not None and p.type == "expression_statement":
                top = gf._top_func(c)
                for a in call_args(c):       # `applyFilters(sb, opts)` as a statement: the builder goes into a helper
                    if a.type == "identifier" and top is not None:
                        got[(top.id, "\x00" + _txt(a))].append(c)
            if not ops or root is None or root.type != "identifier":
                continue
            name = _txt(root)
            if p is not None and p.type == "expression_list" and p.parent is not None and \
                    p.parent.type in ("assignment_statement", "short_var_declaration"):
                left = p.parent.child_by_field_name("left")
                if left is not None and any(_txt(x) == name for x in left.named_children):
                    continue                    # `q = q.Where(...)`: an assignment, read as one
            top = gf._top_func(c)
            if top is not None:
                got[(top.id, name)].append(c)
        self._muts[gf.rel] = got
        return got

    # ---- selectors and fields ------------------------------------------------------------------
    def _selector(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int):
        operand, fld = node.child_by_field_name("operand"), node.child_by_field_name("field")
        if operand is None or fld is None:
            return None
        name = _txt(fld)
        if operand.type == "identifier" and _txt(operand) in gf.imports and gf._local(_txt(operand), at) is None:
            path = gf.imports[_txt(operand)]
            lib = T.import_lib(path)
            if lib == "squirrel" and name == "StatementBuilder":
                return Q("squirrel")
            if lib == "sqlbuilder" and (name in FLAVORS or name == "DefaultFlavor"):
                q = Q("sqlbuilder")
                q.engine = FLAVORS.get(name, "")
                q.flags.add("factory")
                return q
            if lib:
                return None
            target = self.ctx.import_dir(gf.dir, path)
            hit = self.ctx.pkg_decls.get(target, {}).get(name) if target is not None else None
            if hit is not None:
                value = hit[0].decls.get(name, (None,))[0]
                v = self.eval(hit[0], value, value, None, depth + 1) if value is not None else None
                if v is not None:
                    return v
            return self._typed_root(gf, node, at)
        ref = self.types.type_of(gf, node, at)
        hit = self.types.lib_of(ref)
        if hit is None:
            return None
        if hit[1] in ("select", "insert", "update", "delete", "builder", "cond"):
            v = self._field_value(gf, operand, name, at, depth)
            if v is not None:
                return v
        return self._typed_root(gf, node, at)

    def _field_value(self, gf: GoFile, operand: Node, name: str, at: Node, depth: int):
        """A builder kept in a struct field: the one value the package assigns to that field."""
        owner = self.types.named(self.types.type_of(gf, operand, at))
        inits = self.field_inits(gf.dir).get(name, [])
        if owner is not None and owner[0] != gf.dir:
            inits = self.field_inits(owner[0]).get(name, [])
        values = []
        for igf, value, stmt, target in inits:
            if owner is not None:
                if isinstance(target, str):
                    if target and target != owner[1]:
                        continue
                else:
                    holder = self.types.named(self.types.type_of(igf, target, stmt))
                    if holder is not None and holder != owner:
                        continue
            v = self.eval(igf, value, stmt, None, depth + 1)
            if v is not None:
                values.append(v)
        if not values:
            return None
        first = values[0]
        if len(values) > 1:
            texts = {render(v) if isinstance(v, Q) else v.text for v in values}
            if len(texts) != 1:
                return None
        return first

    def field_inits(self, dir_: str) -> dict[str, list[tuple]]:
        got = self._field_inits.get(dir_)
        if got is not None:
            return got
        got = defaultdict(list)
        for gf in self.ctx.dir_files.get(dir_, ()):
            if gf.test:
                continue
            stack = [gf.root]
            while stack:
                n = stack.pop()
                if n.type == "assignment_statement":
                    left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                    if left is not None and right is not None and len(left.named_children) == 1 == len(right.named_children):
                        target = left.named_children[0]
                        if target.type == "selector_expression" and target.child_by_field_name("field") is not None \
                                and target.child_by_field_name("operand") is not None:
                            got[_txt(target.child_by_field_name("field"))].append(
                                (gf, right.named_children[0], n, target.child_by_field_name("operand")))
                    continue
                if n.type == "keyed_element":
                    key, value = n.child_by_field_name("key"), n.child_by_field_name("value")
                    if key is not None and value is not None and key.named_children and value.named_children \
                            and key.named_children[0].type == "identifier":
                        v = value.named_children[0]
                        if v.type in ("call_expression", "selector_expression", "identifier"):
                            got[_txt(key.named_children[0])].append((gf, v, n, gf._literal_type(n)))
                stack.extend(n.children)
        self._field_inits[dir_] = got
        return got

    # ---- calls -------------------------------------------------------------------------------
    def _call(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int):
        fn = node.child_by_field_name("function")
        name, recv, _dotted = callee_name(fn)
        if not name:
            return None
        args = call_args(node)
        if recv is None:
            return self._user_call(gf, node, at, env, depth)
        if recv.type == "identifier" and _txt(recv) in gf.imports and gf._local(_txt(recv), at) is None \
                and not (env is not None and _txt(recv) in env.cur):
            lib = T.import_lib(gf.imports[_txt(recv)])
            if lib:
                return self._lib_func(lib, name, args, node, gf, at, env, depth)
            return self._user_call(gf, node, at, env, depth)
        base = self.eval(gf, recv, at, env, depth + 1)
        if base is None:
            return self._user_call(gf, node, at, env, depth)
        return self.apply(base, name, args, node, gf, at, env, depth)

    def _user_call(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int):
        hit = self.types.callee(gf, node, at)
        if hit is None:
            return self._typed_root(gf, node, at)
        cgf, func = hit
        rt = self.types.result_type(cgf, func)
        lib = self.types.lib_of(rt)
        if lib is None:
            return None
        name, recv, _dotted = callee_name(node.child_by_field_name("function"))
        if func.type not in FUNC_DECL or func.child_by_field_name("body") is None:
            if lib[1] == "cond":
                root = _strip_parens(recv)
                if root is not None and root.type == "identifier":
                    local = gf._local(_txt(root), at)
                    if local is not None and local[1].kind == "param":
                        return Cond(f"{TOK}M:{_txt(root)}.{name}{TOK}")
                return Cond(marker(_txt(node)))
            return self._typed_root(gf, node, at)
        bindings = {}
        names = param_names(func)
        passed = None
        for i, a in enumerate(call_args(node)):
            if i >= len(names) or not names[i]:
                continue
            pt = param_type(func, names[i])
            if not pt or self.types.lib_of(TypeRef(pt, cgf)) is None:
                continue
            v = self.eval(gf, a, at, env, depth + 1)
            if v is not None:
                bindings[names[i]] = v
                if passed is None and isinstance(v, Q) and self.types.lib_of(TypeRef(pt, cgf)) == lib:
                    passed = v
        if not bindings and lib[1] == "stmt":
            return self._typed_root(gf, node, at)        # a fresh statement builder
        v = self._inline(cgf, func, bindings, depth)
        if v is not None:
            return v
        if passed is not None:
            # `sess = paginate(sess, opts)`: the helper returns the builder it was given, changed in ways not followed
            passed.tail.append(marker(_txt(node)))
            passed.dynamic = True
            return passed
        out = self._typed_root(gf, node, at)
        if isinstance(out, Q) and out.opaque:
            out.opaque = f"the builder comes from {trim(_txt(node.child_by_field_name('function')), 50)}(), which was not followed"
        return out

    def _inline(self, cgf: GoFile, func: Node, bindings: dict, depth: int):
        """The value a function returns: its last return statement, read in its own file."""
        if not bindings and func.id in self._inline_memo:
            v = self._inline_memo[func.id]
            return v.clone() if v is not None else None
        if func.id in self._inline_busy or depth > T.DEPTH:
            return None
        self._inline_busy.add(func.id)
        try:
            body = func.child_by_field_name("body")
            returns = []
            stack = [body] if body is not None else []
            while stack:
                n = stack.pop()
                if n.type == "return_statement":
                    returns.append(n)
                elif n.type != "func_literal":
                    stack.extend(n.children)
            returns.sort(key=lambda n: n.start_byte)
            v = None
            if returns:
                last = returns[-1]
                exprs = last.named_children[0].named_children if last.named_children and last.named_children[0].type == "expression_list" else []
                if exprs:
                    v = self.eval(cgf, exprs[0], last, Env(None, bindings), depth + 1)
                    if isinstance(v, Q) and len(returns) > 1 and (v.where or v.table or v.joins or v.cols or v.model is not None):
                        v.notes.append("the builder function has several returns: the last one is shown")
        finally:
            self._inline_busy.discard(func.id)
        if not bindings:
            self._inline_memo[func.id] = v.clone() if v is not None else None
        return v

    # ---- text of arguments -------------------------------------------------------------------
    def text(self, gf: GoFile, node: Node | None, at: Node, env: Env | None = None, depth: int = 0) -> str:
        """A SQL fragment for an argument: the string it resolves to, a sub-statement, or a run-time part."""
        node = _strip_parens(node)
        if node is None:
            return ""
        t = node.type
        if t in STRING_TYPES:
            return decode_string(node)
        if t in ("int_literal", "float_literal"):
            return _txt(node)
        if t == "variadic_argument":
            return ", ".join(self.texts(gf, [node], at, env, depth))
        if t in ("identifier", "selector_expression", "binary_expression", "index_expression"):
            res = gf.resolve(node, at, 0)
            if res is not None and not (t in ("identifier", "selector_expression") and _is_marker(res.text)):
                return self._helpers(res.text)
        if t in ("identifier", "call_expression", "composite_literal", "selector_expression", "unary_expression"):
            v = self.eval(gf, node, at, env, depth + 1)
            if isinstance(v, Cond):
                return v.text
            if isinstance(v, Q):
                sub = render(v)
                return f"({sub})" if sub else marker(_txt(node))
        if t == "call_expression":
            res = gf.resolve(node, at, 0)
            if res is not None:
                return self._helpers(res.text)
            name, recv, _dotted = callee_name(node.child_by_field_name("function"))
            if recv is not None and recv.type == "identifier" and name and not call_args(node):
                local = gf._local(_txt(recv), at)
                if local is not None and local[1].kind == "param" and (env is None or _txt(recv) not in env.params):
                    return f"{TOK}M:{_txt(recv)}.{name}{TOK}"
        return marker(_txt(node))

    def _helpers(self, text: str) -> str:
        """Run-time parts that are a go-sqlbuilder helper call have a known text: `sb.Var(x)` is a bound value,
        `sb.E("col", x)` is `col = ?`."""
        if "sqlbuilder" not in self.types.libs or "«" not in text:
            return text

        def swap(m: re.Match) -> str:
            name, rest = m.group(1), m.group(2)
            if name == "Var":
                return "?"
            col = re.match(r'\s*"([^"]+)"\s*,', rest)
            if col and name in self.SB_COMPARE:
                return f"{col.group(1)} {self.SB_COMPARE[name]} ?"
            if col and name in ("In", "NotIn"):
                return f"{col.group(1)} {'IN' if name == 'In' else 'NOT IN'} (?)"
            return m.group(0)

        return re.sub(r"«\w+\.(\w+)\(([^»]*)\)»", swap, text)

    def texts(self, gf: GoFile, args: list[Node], at: Node, env: Env | None = None, depth: int = 0) -> list[str]:
        out: list[str] = []
        for a in args:
            if a.type == "variadic_argument":
                inner = a.named_children[0] if a.named_children else None
                items = gf._list(inner, at, 0) if inner is not None else None
                if items is None and inner is not None:
                    items = self._list_helper(gf, inner, at)
                if items is not None and not items[1]:
                    out.extend(self._helpers(r.text) for r in items[0])
                else:
                    out.append(marker(_txt(a)))
                continue
            s = _strip_parens(a)
            if s is not None and s.type == "composite_literal":
                items = gf._list(s, at, 0)
                if items is not None:
                    out.extend(self._helpers(r.text) for r in items[0])
                    continue
            out.append(self.text(gf, a, at, env, depth))
        return out

    def _list_helper(self, gf: GoFile, node: Node, at: Node):
        """`channelColumns()...`: the []string literal a helper of this repository returns."""
        node = _strip_parens(node)
        if node is None or node.type != "call_expression":
            return None
        hit = self.types.callee(gf, node, at)
        if hit is None or hit[1].type not in FUNC_DECL:
            return None
        body = hit[1].child_by_field_name("body")
        returns = []
        stack = [body] if body is not None else []
        while stack:
            n = stack.pop()
            if n.type == "return_statement":
                returns.append(n)
            elif n.type != "func_literal":
                stack.extend(n.children)
        if len(returns) != 1 or not returns[0].named_children or not returns[0].named_children[0].named_children:
            return None
        return hit[0]._list(returns[0].named_children[0].named_children[0], returns[0], 0)

    @staticmethod
    def num(node: Node | None) -> str:
        node = _strip_parens(node)
        if node is None:
            return ""
        return _txt(node) if node.type == "int_literal" else "?"

    def pred(self, gf: GoFile, args: list[Node], at: Node, env: Env | None, lib: str, q: Q | None = None, depth: int = 0) -> str:
        """The predicate a Where-like call adds: a string with bound values, a condition value, a struct or a map."""
        if not args:
            return ""
        a0 = _strip_parens(args[0])
        if a0 is None:
            return ""
        if a0.type not in STRING_TYPES:
            v = self.eval(gf, a0, at, env, depth + 1)
            if isinstance(v, Cond):
                return v.text
            if isinstance(v, Q):
                sub = render(v)
                return f"({sub})" if sub else marker(_txt(a0))
            if lib == "gorm":
                got = self._gorm_struct_cond(gf, a0, at)
                if got is not None:
                    return got
        s = self.text(gf, a0, at, env, depth)
        if lib == "gorm" and len(args) > 1 and re.fullmatch(r"[\w.\"`]+", s):
            return f"{s} = ?"
        if len(args) > 1 and lib in ("gorm", "xorm", "squirrel") and s.count("?") == len(args) - 1:
            subs = {}
            for i, a in enumerate(args[1:]):
                a = _strip_parens(a)
                if a is not None and a.type in ("identifier", "call_expression"):
                    v = self.eval(gf, a, at, env, depth + 1)
                    sub = self._subquery(v) if isinstance(v, Q) else ""
                    if sub:
                        subs[i] = sub
            if subs:
                parts = s.split("?")
                s = parts[0] + "".join((subs.get(i, "?")) + p for i, p in enumerate(parts[1:]))
                s = re.sub(r"\(\((SELECT\b[^()]*(?:\([^()]*\)[^()]*)*)\)\)", r"(\1)", s)
        return s

    def _subquery(self, q: Q) -> str:
        """A builder used as a value inside another statement."""
        if q.lib == "bun":
            from . import orm_go_bun
            out = orm_go_bun.select_text(q)
            return f"({out})" if out else ""
        if q.lib == "gorm":
            s = q.clone()
            s.kind = "select"
            if not s.table and s.model is None:
                return ""
            s.cols = s.cols or ["*"]
            deleted = s.model.role("deleted") if s.model is not None and not s.table and "unscoped" not in s.flags else ""
            if deleted:
                s.and_(f"{s.model.table}.{deleted} IS NULL")
            out = render(s)
        else:
            out = render(q)
        return f"({out})" if out else ""

    def _keyed(self, gf: GoFile, lit: Node, at: Node) -> list[tuple[str, Node, Node]] | None:
        """(key text, key node, value node) of a keyed literal; None when an element is not keyed."""
        body = lit.child_by_field_name("body")
        out = []
        for el in (body.named_children if body is not None else ()):
            if el.type != "keyed_element":
                return None
            k, v = el.child_by_field_name("key"), el.child_by_field_name("value")
            if k is None or v is None or not k.named_children or not v.named_children:
                return None
            kn = k.named_children[0]
            out.append((self.text(gf, kn, at) if kn.type != "identifier" or gf._local(_txt(kn), at) is not None
                        or gf.resolve(kn, at, 0) is not None else _txt(kn), kn, v.named_children[0]))
        return out

    def _gorm_struct_cond(self, gf: GoFile, node: Node, at: Node) -> str | None:
        lit = node
        if lit.type == "unary_expression":
            lit = _strip_parens(lit.child_by_field_name("operand"))
        if lit is None or lit.type != "composite_literal":
            return None
        typ = lit.child_by_field_name("type")
        if typ is None:
            return None
        keyed = self._keyed(gf, lit, at)
        if keyed is None:
            return None
        if typ.type == "map_type":
            return " AND ".join(f"{k} = ?" for k, _kn, _v in keyed)
        model = self.types.model(TypeRef(_txt(typ), gf), "gorm")
        if model is None:
            return None
        parts = []
        for _k, kn, _v in keyed:
            col = model.col(_txt(kn))
            parts.append(f"{T.ident(col.name)} = ?" if col is not None else marker(_txt(kn)) + " = ?")
        return " AND ".join(parts)

    # ---- literals: sq.Eq{...}, builder.Eq{...} ---------------------------------------------------
    def _literal(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int):
        typ = node.child_by_field_name("type")
        if typ is None or typ.type != "qualified_type":
            return None
        pkg, name = _txt(typ).split(".", 1)
        lib = T.import_lib(gf.imports.get(pkg, ""))
        if lib not in ("squirrel", "xbuilder"):
            return None
        return self._condition(gf, node, at, env, depth, lib, name)

    def _condition(self, gf: GoFile, node: Node, at: Node, env: Env | None, depth: int, lib: str, name: str):
        body = node.child_by_field_name("body")
        elems = [e for e in (body.named_children if body is not None else ()) if e.type in ("keyed_element", "literal_element")]
        ops = {"Eq": "=", "NotEq": "<>", "Neq": "<>", "Lt": "<", "Gt": ">", "LtOrEq": "<=", "GtOrEq": ">=", "Lte": "<=", "Gte": ">=",
               "Like": "LIKE", "NotLike": "NOT LIKE", "ILike": "ILIKE", "NotILike": "NOT ILIKE"}
        if name in ("And", "Or") and lib == "squirrel":
            parts = []
            for e in elems:
                inner = e.named_children[0] if e.type == "literal_element" and e.named_children else None
                p = self.pred(gf, [inner], at, env, lib, None, depth + 1) if inner is not None else ""
                if p:
                    parts.append(p)
            joiner = f" {name.upper()} "
            return Cond(joiner.join(f"({p})" if len(parts) > 1 and (_has_top_or(p) or name == "Or" and " AND " in p) else p for p in parts))
        if name == "Like" and lib == "xbuilder":
            vals = [e.named_children[0] for e in elems if e.type == "literal_element" and e.named_children]
            return Cond(f"{self.text(gf, vals[0], at, env)} LIKE ?") if vals else Cond(marker(_txt(node)))
        if name in ("IsNull", "NotNull") and lib == "xbuilder":
            vals = [e.named_children[0] for e in elems if e.type == "literal_element" and e.named_children]
            return Cond(f"{self.text(gf, vals[0], at, env)} IS {'NOT ' if name == 'NotNull' else ''}NULL") if vals else Cond(marker(_txt(node)))
        if name == "Not" and lib == "xbuilder":
            vals = [e.named_children[0] for e in elems if e.type == "literal_element" and e.named_children]
            return Cond(f"NOT ({self.pred(gf, vals[:1], at, env, lib)})") if vals else Cond(marker(_txt(node)))
        if name == "Between" and lib == "xbuilder":
            keyed = self._keyed(gf, node, at) or []
            col = next((self.text(gf, v, at, env) for k, _kn, v in keyed if k == "Col"), "")
            return Cond(f"{col} BETWEEN ? AND ?") if col else Cond(marker(_txt(node)))
        if name in ops:
            keyed = self._keyed(gf, node, at)
            if keyed is None:
                return Cond(marker(_txt(node)))
            parts = []
            for k, _kn, v in sorted(keyed, key=lambda kv: kv[0]):
                parts.append(self._compare(gf, k, ops[name], v, at, env, depth))
            return Cond(" AND ".join(parts))
        return None

    def _compare(self, gf: GoFile, col: str, op: str, value: Node, at: Node, env: Env | None, depth: int) -> str:
        value = _strip_parens(value)
        if value is not None and value.type == "nil":
            return f"{col} IS NULL" if op == "=" else f"{col} IS NOT NULL"
        if value is not None and value.type in ("call_expression", "identifier") and op in ("=", "<>"):
            v = self.eval(gf, value, at, env, depth + 1) if value.type == "call_expression" or \
                (gf._local(_txt(value), at) is not None) else None
            if isinstance(v, Q):
                sub = render(v)
                if sub:
                    return f"{col} {'IN' if op == '=' else 'NOT IN'} ({sub})"
            if isinstance(v, Cond) and v.text:
                return f"{col} {op} {v.text}"
        if op in ("=", "<>") and value is not None:
            many = value.type == "composite_literal" and (value.child_by_field_name("type") is not None
                                                          and value.child_by_field_name("type").type in ("slice_type", "array_type"))
            if not many and value.type in ("identifier", "selector_expression", "call_expression"):
                ref = self.types.type_of(gf, value, at)
                many = ref is not None and ref.text.lstrip("*").startswith("[]") and not ref.text.endswith("byte")
            if many:
                return f"{col} {'IN' if op == '=' else 'NOT IN'} (?)"
        return f"{col} {op} ?"

    # ---- library functions: sq.Select(...), builder.In(...), sqlbuilder.NewSelectBuilder() ------------
    def _lib_func(self, lib: str, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):  # noqa: C901
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if lib == "squirrel":
            if name in ("Select", "Insert", "Update", "Delete", "Replace"):
                return self.apply(Q("squirrel"), name, args, call, gf, at, env, depth)
            if name == "Expr":
                return Cond(tx(args[0])) if args else Cond()
            if name == "Alias" and len(args) == 2:
                return Cond(f"{_sub(tx(args[0]))} AS {tx(args[1])}")
            if name == "ConcatExpr":
                return Cond("".join(tx(a) for a in args))
            if name in ("Case", "Placeholders"):
                return Cond(marker(_txt(call)))
            return None
        if lib == "xbuilder":
            if name in ("Select", "Insert", "Update", "Delete", "Dialect"):
                q = Q("xbuilder")
                return q if name == "Dialect" else self.apply(q, name, args, call, gf, at, env, depth)
            if name == "NewCond":
                return Cond()
            if name in ("And", "Or"):
                parts = [p for p in (self.pred(gf, [a], at, env, lib, None, depth + 1) for a in args) if p]
                if any(a.type == "variadic_argument" for a in args):
                    return Cond(marker(_txt(call)))
                return Cond(f" {name.upper()} ".join(f"({p})" if len(parts) > 1 and (_has_top_or(p) or " AND " in p) else p for p in parts))
            if name in ("In", "NotIn") and args:
                col = tx(args[0])
                kw = "IN" if name == "In" else "NOT IN"
                if len(args) == 2:
                    v = self.eval(gf, args[1], at, env, depth + 1)
                    if isinstance(v, Q):
                        sub = render(v)
                        if sub:
                            return Cond(f"{col} {kw} ({sub})")
                return Cond(f"{col} {kw} (?)")
            if name == "Expr":
                return Cond(tx(args[0])) if args else Cond()
            if name in ("Exists", "NotExists") and args:
                v = self.eval(gf, args[0], at, env, depth + 1)
                sub = render(v) if isinstance(v, Q) else ""
                return Cond(f"{'NOT ' if name == 'NotExists' else ''}EXISTS ({sub or marker(_txt(args[0]))})")
            if name == "If":
                return Cond(marker(_txt(call)))
            return None
        if lib == "sqlbuilder":
            ctor = {"NewSelectBuilder": "select", "Select": "select", "NewInsertBuilder": "insert", "InsertInto": "insert",
                    "NewUpdateBuilder": "update", "Update": "update", "NewDeleteBuilder": "delete", "DeleteFrom": "delete"}
            if name in ctor:
                q = Q("sqlbuilder", ctor[name])
                if not name.startswith("New"):
                    return self.apply(q, name, args, call, gf, at, env, depth)
                return q
            if name in ("Escape", "Raw"):
                return Cond(tx(args[0])) if args else Cond()
            if name == "List":
                return Cond("?")
            if name in ("UnionAll", "Union"):
                q = Q("sqlbuilder", "select")
                parts = [self.text(gf, a, at, env, depth) for a in args]
                if any(_is_marker(p) or not p for p in parts) or not parts:
                    q.opaque = "the parts of the UNION are not known"
                else:
                    q.union = (" UNION ALL " if name == "UnionAll" else " UNION ").join(_unsub(p) for p in parts)
                return q
            if name == "With":
                q = Q("sqlbuilder")
                q.prefix.append("WITH " + ", ".join(self.text(gf, a, at, env, depth) for a in args))
                return q
            if name == "CTEQuery" or name == "CTETable":
                q = Q("sqlbuilder")
                q.flags.add("cte")
                q.alias = tx(args[0]) if args else ""
                return q
            if name == "NewWhereClause":
                return Cond()
            return None
        if lib in ("goqu", "bun", "ent", "pop"):
            return Q(lib)
        if (lib == "gorm" and name == "Open") or (lib == "xorm" and name.startswith("NewEngine")):
            return Q(lib)
        return None

    # ================================================================ operations
    def apply(self, base, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):
        if isinstance(base, Cond):
            if name in ("And", "Or"):
                if any(a.type == "variadic_argument" for a in args):
                    parts = [marker(_txt(call))]
                else:
                    parts = [p for p in (self.pred(gf, [a], at, env, "xbuilder", None, depth + 1) for a in args) if p]
                for p in parts:
                    (base.and_ if name == "And" else base.or_)(p)
                return base
            return None
        q: Q = base
        if q.lib == "gorm" and name == "Association":
            q.assoc = self.text(gf, args[0], at, env, depth) if args else ""
            return q
        if name in TERMINALS.get(q.lib, ()):
            # `q.QueryRow().Scan(&x)` is one statement, reported at the outer call; a GORM or xorm result is not a session
            return q if q.lib in ("squirrel", "bun", "goqu") else None
        if q.cond_mode and not (q.lib == "sqlbuilder" and name in self.SB_VALUES):
            return self._runtime(q, name, args, call, gf, at, env, depth)
        fn = {"xorm": self._xorm, "gorm": self._gorm, "squirrel": self._squirrel, "sqlbuilder": self._sqlbuilder, "bun": self._bun,
              "xbuilder": self._xbuilder, "pop": self._pop}.get(q.lib)
        if fn is None:
            return q
        return fn(q, name, args, call, gf, at, env, depth)

    WHERE_OPS = {"Where", "And", "Or", "In", "NotIn", "Not", "Having", "ID", "AddWhereClause"}

    def _runtime(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int) -> Q:
        """An operation inside an `if`: a run-time part. A filter keeps its predicate inside the marker."""
        fn = call.child_by_field_name("function")
        src = "." + name + _txt(call.child_by_field_name("arguments")) if fn is not None else _txt(call)
        if (name in self.WHERE_OPS or q.lib == "bun" and name in ("WhereOr", "WhereGroup", "WherePK")) and name != "Having":
            probe = Q(q.lib, q.kind)
            probe.model, probe.table = q.model, q.table
            handler = {"xorm": self._xorm, "gorm": self._gorm, "squirrel": self._squirrel, "sqlbuilder": self._sqlbuilder, "bun": self._bun,
                       "xbuilder": self._xbuilder, "pop": self._pop}.get(q.lib)
            text = ""
            try:
                out = handler(probe, name, args, call, gf, at, env, depth) if handler else None
                text = out.where if isinstance(out, Q) else ""
                if isinstance(out, Q) and out.use_pk:
                    text = "id = ?"
            except Unresolved:
                text = ""
            if text and TOKEN.search(text):
                q.and_("(" + DEFER_OPEN + text + DEFER_CLOSE + ")")      # a marker once the caller's conditions are filled in
            else:
                q.and_("(" + marker(text or src) + ")")
            return q
        if name in ("Join", "InnerJoin", "LeftJoin", "RightJoin", "CrossJoin", "FullJoin", "Joins", "JoinWithOption", "JoinClause",
                    "InnerJoins"):
            q.joins.append(f"/* {marker(src)} */")
        elif name in ("Select", "Columns", "Column", "Cols", "MustCols", "SelectMore") and q.kind in ("", "select"):
            q.cols.append(marker(src))
        else:
            q.tail.append(marker(src))
        q.dynamic = q.dynamic or name not in ("Limit", "Offset", "OrderBy", "Order", "Asc", "Desc", "Clauses")
        return q

    # ---- xorm ----------------------------------------------------------------------------------
    XORM_NOOP = {"Context", "NoCache", "NoCascade", "Cascade", "NoAutoTime", "UseBool", "Nullable", "AllCols", "Prepare",
                 "Charset", "StoreEngine", "BufferSize", "MustLogSQL", "Clone", "IndexHint", "NoVersionCheck",
                 "Begin", "NewSession", "Ping", "PingContext", "ShowSQL", "Close", "SetExpr_"}

    def _xorm(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):  # noqa: C901
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if name in ("Where", "And"):
            q.and_(self.pred(gf, args, at, env, "xorm", q, depth))
        elif name == "Or":
            q.or_(self.pred(gf, args, at, env, "xorm", q, depth))
        elif name in ("In", "NotIn") and args:
            col = tx(args[0])
            kw = "IN" if name == "In" else "NOT IN"
            sub = ""
            if len(args) == 2:
                v = self.eval(gf, args[1], at, env, depth + 1)
                sub = render(v) if isinstance(v, Q) else ""
            q.and_(f"{col} {kw} ({sub or '?'})")
        elif name == "ID":
            q.use_pk = True
        elif name == "Table" and args:
            self._set_table(q, gf, args[0], at, env, "xorm")
        elif name == "Alias" and args:
            q.alias = tx(args[0])
        elif name in ("Cols", "MustCols"):
            q.cols.extend(self.texts(gf, args, at, env))
        elif name == "Select" and args:
            q.cols = [tx(args[0])]
            q.flags.add("select")
        elif name == "Distinct":
            q.distinct = True
            q.cols.extend(self.texts(gf, args, at, env))
        elif name == "Omit":
            q.omit.extend(self.texts(gf, args, at, env))
        elif name == "Join" and len(args) >= 3:
            kind = tx(args[0]).strip().upper()
            if _is_marker(kind) or not re.fullmatch(r"[A-Z ]*", kind):
                kind = marker(_txt(args[0]))
            q.joins.append(f"{kind} JOIN {self._join_table(gf, args[1], at, env, 'xorm')} ON {self.pred(gf, args[2:], at, env, 'xorm', q, depth)}".strip())
        elif name == "OrderBy" and args:
            q.order.append(tx(args[0]))
        elif name in ("Asc", "Desc"):
            q.order.extend(f"{c} {name.upper()}" for c in self.texts(gf, args, at, env))
        elif name == "GroupBy" and args:
            q.group.append(tx(args[0]))
        elif name == "Having" and args:
            q.having.append(tx(args[0]))
        elif name == "Limit" and args:
            q.limit = self.num(args[0])
            if len(args) > 1:
                q.offset = self.num(args[1])
        elif name in ("Incr", "Decr") and args:
            col = tx(args[0])
            q.sets.append(f"{col} = {col} {'+' if name == 'Incr' else '-'} ?")
        elif name == "SetExpr" and len(args) >= 2:
            q.sets.append(f"{tx(args[0])} = {_sub(tx(args[1]))}")
        elif name == "NoAutoCondition":
            q.flags.add("noauto")
        elif name == "Unscoped":
            q.flags.add("unscoped")
        elif name == "ForUpdate":
            q.suffix.append("FOR UPDATE")
        elif name == "SQL":
            q.flags.add("raw")
        elif name not in self.XORM_NOOP:
            q.notes.append(f".{name}() is not shown")
        return q

    # ---- bun (orm_go_bun) -----------------------------------------------------------------------------
    def _bun(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):
        from . import orm_go_bun
        return orm_go_bun.apply(self, q, name, args, call, gf, at, env, depth)

    def _bun_final(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, bind: dict | None) -> list[Stmt]:
        from . import orm_go_bun
        return orm_go_bun.final(self, q, name, args, call, gf, bind)

    # ---- pop (orm_go_pop) -----------------------------------------------------------------------------
    def _pop(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):
        return orm_go_pop.apply(self, q, name, args, call, gf, at, env, depth)

    def _pop_final(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, bind: dict | None) -> list[Stmt]:
        return orm_go_pop.final(self, q, name, args, call, gf, bind)

    def _set_table(self, q: Q, gf: GoFile, arg: Node, at: Node, env: Env | None, lib: str) -> None:
        a = _strip_parens(arg)
        if a is not None and (a.type in STRING_TYPES or gf.resolve(a, at, 0) is not None):
            q.table = self.text(gf, a, at, env)
            return
        model = self.types.model(self.types.type_of(gf, arg, at), lib)
        if model is not None:
            q.model = model
            q.table = ""
        else:
            q.table = marker(_txt(arg))

    def _join_table(self, gf: GoFile, arg: Node, at: Node, env: Env | None, lib: str) -> str:
        a = _strip_parens(arg)
        if a is None:
            return ""
        if a.type == "composite_literal":           # []string{"repository", "r"}
            parts = self.texts(gf, [a], at, env)
            return " AS ".join(parts[:2]) if parts else marker(_txt(a))
        if a.type in STRING_TYPES or gf.resolve(a, at, 0) is not None:
            return self.text(gf, a, at, env)
        model = self.types.model(self.types.type_of(gf, a, at), lib)
        if model is not None:
            return model.table
        return self.text(gf, a, at, env)

    # ---- gorm ----------------------------------------------------------------------------------
    GORM_NOOP = {"WithContext", "Session", "Debug", "Begin", "Set", "InstanceSet", "Get", "InstanceGet", "Statement", "Callback",
                 "Use", "Assign", "Attrs", "Unscoped_", "Commit", "Rollback", "SavePoint", "RollbackTo", "Connection", "DB",
                 "Error", "AddError", "Migrator", "AutoMigrate", "MapColumns"}

    def _gorm(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):  # noqa: C901
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if name == "Where":
            q.and_(self.pred(gf, args, at, env, "gorm", q, depth))
        elif name == "Or":
            q.or_(self.pred(gf, args, at, env, "gorm", q, depth))
        elif name == "Not":
            p = self.pred(gf, args, at, env, "gorm", q, depth)
            if p:
                q.and_(f"NOT ({p})")
        elif name == "Model" and args:
            model = self.types.model(self.types.type_of(gf, args[0], at), "gorm")
            if model is not None:
                q.model = model
                if not _empty_value(gf, args[0], at):
                    q.flags.add("model_instance")
            else:
                q.flags.add("model_unknown")
                q.notes.append(f"Model({trim(_txt(args[0]), 40)}) is not a struct this scan can read")
        elif name == "Table" and args:
            q.table = tx(args[0])
        elif name == "Select" and args:
            q.cols = _split_cols(self.texts(gf, args[:1], at, env))
            q.flags.add("select")
        elif name == "Omit":
            q.omit.extend(self.texts(gf, args, at, env))
        elif name == "Distinct":
            q.distinct = True
            if args:
                q.cols = self.texts(gf, args, at, env)
        elif name in ("Joins", "InnerJoins") and args:
            s = tx(args[0])
            rel = q.model.relations.get(s) if q.model is not None else None
            if rel is not None:
                target = self.types.model(rel.target, "gorm")
                q.joins.append(f"{'INNER' if name == 'InnerJoins' else 'LEFT'} JOIN {target.table if target else marker(s)} "
                               f"ON {marker('the keys of relation ' + s)}")
            else:
                q.joins.append(s)
        elif name == "Preload" and args:
            a0 = _strip_parens(args[0])
            q.preloads.append("*" if a0 is not None and _txt(a0).endswith(".Associations") else tx(args[0]))
        elif name == "Order" and args:
            q.order.append(tx(args[0]))
        elif name == "Limit" and args:
            q.limit = self.num(args[0])
        elif name == "Offset" and args:
            q.offset = self.num(args[0])
        elif name == "Group" and args:
            q.group.append(tx(args[0]))
        elif name == "Having" and args:
            q.having.append(self.pred(gf, args, at, env, "gorm", q, depth))
        elif name == "Unscoped":
            q.flags.add("unscoped")
        elif name == "Clauses":
            for a in args:
                self._gorm_clause(q, gf, a, at, env)
        elif name == "Scopes":
            q.tail.append(marker("." + name + _txt(call.child_by_field_name("arguments"))))
            q.dynamic = True
        elif name in ("Raw", "Exec"):
            q.flags.add("raw")
        elif name not in self.GORM_NOOP:
            q.notes.append(f".{name}() is not shown")
        return q

    def _gorm_clause(self, q: Q, gf: GoFile, arg: Node, at: Node, env: Env | None) -> None:
        a = _strip_parens(arg)
        typ = a.child_by_field_name("type") if a is not None and a.type == "composite_literal" else None
        name = _txt(typ).split(".")[-1] if typ is not None else ""
        keyed = dict((k, v) for k, _kn, v in (self._keyed(gf, a, at) or [])) if typ is not None else {}
        if name == "Locking":
            strength = self.text(gf, keyed["Strength"], at, env) if "Strength" in keyed else "UPDATE"
            if _is_marker(strength) or "«" in strength:
                q.tail.append(marker("FOR " + _txt(keyed["Strength"])))
            else:
                q.suffix.append("FOR " + strength.upper())
        elif name == "OnConflict" and "DoNothing" in keyed and _txt(keyed["DoNothing"]) == "true":
            q.suffix.append("ON CONFLICT DO NOTHING")
        elif name == "Returning":
            q.suffix.append("RETURNING *")
        else:
            q.tail.append(marker(_txt(arg)))

    # ---- squirrel ------------------------------------------------------------------------------
    SQ_NOOP = {"PlaceholderFormat", "RunWith", "RemoveLimit_", "Prepare"}

    def _squirrel(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):  # noqa: C901
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if not q.kind and name in ("Select", "Insert", "Update", "Delete", "Replace"):
            q.kind = "insert" if name == "Replace" else name.lower()
            if name == "Select":
                q.cols = self.texts(gf, args, at, env)
            elif args:
                q.table = tx(args[0])
            if name == "Replace":
                q.flags.add("replace")
            return q
        if name in ("Where", "Having"):
            p = self.pred(gf, args, at, env, "squirrel", q, depth)
            if name == "Where":
                q.and_(p)
            elif p:
                q.having.append(p)
        elif name in ("Columns", "Column") and q.kind == "insert":
            q.ins_cols = (q.ins_cols or []) + self.texts(gf, args, at, env)
        elif name == "Columns":
            q.cols.extend(self.texts(gf, args, at, env))
        elif name == "Column" and args:
            q.cols.append(_unsub_alias(tx(args[0])))
        elif name == "Select" and q.kind == "insert" and args:
            q.ins_select = _unsub(tx(args[0]))
        elif name == "From" and q.kind == "update" and args:
            q.joins.append("FROM " + tx(args[0]))
        elif name in ("From", "Into", "Table") and args:
            q.table = tx(args[0])
        elif name == "FromSelect" and len(args) >= 2:
            q.table = f"{_sub(tx(args[0]))} AS {tx(args[1])}"
        elif name in ("Join", "InnerJoin", "LeftJoin", "RightJoin", "CrossJoin", "FullJoin") and args:
            kind = {"Join": "JOIN", "InnerJoin": "INNER JOIN", "LeftJoin": "LEFT JOIN", "RightJoin": "RIGHT JOIN",
                    "CrossJoin": "CROSS JOIN", "FullJoin": "FULL JOIN"}[name]
            q.joins.append(f"{kind} {tx(args[0])}")
        elif name == "JoinClause" and args:
            q.joins.append(tx(args[0]))
        elif name == "GroupBy":
            q.group.extend(self.texts(gf, args, at, env))
        elif name == "OrderBy":
            q.order.extend(self.texts(gf, args, at, env))
        elif name == "OrderByClause" and args:
            q.order.append(tx(args[0]))
        elif name == "Limit" and args:
            q.limit = self.num(args[0])
        elif name == "Offset" and args:
            q.offset = self.num(args[0])
        elif name == "Distinct":
            q.distinct = True
        elif name == "Options":
            q.options.extend(self.texts(gf, args, at, env))
        elif name in ("Prefix", "PrefixExpr") and args:
            q.prefix.append(tx(args[0]))
        elif name in ("Suffix", "SuffixExpr") and args:
            q.suffix.append(tx(args[0]))
        elif name == "Values":
            q.flags.add("values")
            if q.ins_cols is None:
                q.sets = ["?"] * len(args) if not any(a.type == "variadic_argument" for a in args) else [marker(_txt(args[0]))]
        elif name == "Set" and len(args) >= 2:
            v = self.eval(gf, args[1], at, env, depth + 1)
            rhs = _sub(render(v)) if isinstance(v, Q) and render(v) else v.text if isinstance(v, Cond) and v.text else "?"
            q.sets.append(f"{tx(args[0])} = {rhs}")
        elif name == "SetMap" and args:
            a0 = _strip_parens(args[0])
            keyed = self._keyed(gf, a0, at) if a0 is not None and a0.type == "composite_literal" else None
            if keyed is None:
                (q.sets if q.kind == "update" else q.tail).append(marker(_txt(args[0])) + (" = ?" if q.kind == "update" else ""))
                if q.kind == "insert":
                    q.ins_cols = [marker(_txt(args[0]))]
            elif q.kind == "insert":
                q.ins_cols = [k for k, _kn, _v in sorted(keyed, key=lambda kv: kv[0])]
            else:
                q.sets.extend(f"{k} = ?" for k, _kn, _v in sorted(keyed, key=lambda kv: kv[0]))
        elif name == "RemoveLimit":
            q.limit = ""
        elif name == "RemoveOffset":
            q.offset = ""
        elif name == "RemoveColumns":
            q.cols = []
        elif name not in self.SQ_NOOP:
            q.notes.append(f".{name}() is not shown")
        return q

    # ---- go-sqlbuilder ---------------------------------------------------------------------------
    SB_COMPARE = {"E": "=", "EQ": "=", "Equal": "=", "NE": "<>", "NEQ": "<>", "NotEqual": "<>", "G": ">", "GT": ">", "GreaterThan": ">",
                  "GE": ">=", "GTE": ">=", "GreaterEqualThan": ">=", "L": "<", "LT": "<", "LessThan": "<", "LE": "<=", "LTE": "<=",
                  "LessEqualThan": "<=", "Like": "LIKE", "ILike": "ILIKE", "NotLike": "NOT LIKE", "NotILike": "NOT ILIKE"}
    SB_VALUES = set(SB_COMPARE) | {"In", "NotIn", "IsNull", "IsNotNull", "Between", "NotBetween", "Or", "And", "Exists", "NotExists",
                                   "Var", "Args", "As", "BuilderAs", "Assign", "Incr", "Decr", "Add", "Sub", "Mul", "Div", "Any", "All",
                                   "Some", "Not"}
    SB_JOIN = {"InnerJoin": "INNER JOIN", "LeftJoin": "LEFT JOIN", "RightJoin": "RIGHT JOIN", "FullJoin": "FULL JOIN",
               "FullOuterJoin": "FULL OUTER JOIN", "LeftOuterJoin": "LEFT OUTER JOIN", "RightOuterJoin": "RIGHT OUTER JOIN"}

    def _sqlbuilder(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):  # noqa: C901
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if "factory" in q.flags:
            kinds = {"NewSelectBuilder": "select", "NewInsertBuilder": "insert", "NewUpdateBuilder": "update", "NewDeleteBuilder": "delete"}
            if name in kinds:
                out = Q("sqlbuilder", kinds[name])
                out.engine = q.engine
                return out
            return None
        if "cte" in q.flags:
            if name == "As" and args:
                return Cond(f"{q.alias} AS {_sub(tx(args[0]))}")
            return q
        # values: comparison helpers return SQL text
        if name in self.SB_COMPARE and args:
            return Cond(f"{tx(args[0])} {self.SB_COMPARE[name]} ?")
        if name in ("In", "NotIn") and args:
            return Cond(f"{tx(args[0])} {'IN' if name == 'In' else 'NOT IN'} (?)")
        if name in ("IsNull", "IsNotNull") and args:
            return Cond(f"{tx(args[0])} IS {'NOT ' if name == 'IsNotNull' else ''}NULL")
        if name in ("Between", "NotBetween") and args:
            return Cond(f"{tx(args[0])} {'NOT ' if name == 'NotBetween' else ''}BETWEEN ? AND ?")
        if name in ("Or", "And"):
            parts = self.texts(gf, args, at, env)
            return Cond("(" + f" {name.upper()} ".join(parts) + ")") if parts else Cond()
        if name in ("Exists", "NotExists") and args:
            return Cond(f"{'NOT ' if name == 'NotExists' else ''}EXISTS {_sub(tx(args[0]))}")
        if name == "Var" and args:
            v = self.eval(gf, args[0], at, env, depth + 1)
            sub = render(v) if isinstance(v, Q) else ""
            return Cond(f"({sub})" if sub else "?")
        if name in ("Args",):
            return None
        if name == "As" and len(args) == 2:
            return Cond(f"{tx(args[0])} AS {tx(args[1])}")
        if name == "BuilderAs" and len(args) == 2:
            return Cond(f"{_sub(tx(args[0]))} AS {tx(args[1])}")
        if name == "Assign" and args:
            return Cond(f"{tx(args[0])} = ?")
        if name in ("Incr", "Decr") and args:
            return Cond(f"{tx(args[0])} = {tx(args[0])} {'+' if name == 'Incr' else '-'} 1")
        if name in ("Add", "Sub", "Mul", "Div") and args:
            op = {"Add": "+", "Sub": "-", "Mul": "*", "Div": "/"}[name]
            return Cond(f"{tx(args[0])} = {tx(args[0])} {op} ?")
        # changes
        if name == "Select":
            q.kind, q.cols = "select", self.texts(gf, args, at, env)
        elif name == "SelectMore":
            q.cols.extend(self.texts(gf, args, at, env))
        elif name == "Distinct":
            q.distinct = True
        elif name == "From":
            q.table = ", ".join(self.texts(gf, args, at, env))
        elif name in ("InsertInto", "InsertIgnoreInto", "ReplaceInto", "Update", "DeleteFrom") and args:
            q.kind = {"InsertInto": "insert", "InsertIgnoreInto": "insert", "ReplaceInto": "insert", "Update": "update",
                      "DeleteFrom": "delete"}[name]
            q.table = tx(args[0])
        elif name == "Cols":
            q.ins_cols = self.texts(gf, args, at, env)
        elif name == "Values":
            q.flags.add("values")
        elif name in ("Set", "SetMore"):
            if name == "Set":
                q.sets = []
            q.sets.extend(self.texts(gf, args, at, env))
        elif name == "Where":
            for p in self.texts(gf, args, at, env):
                q.and_(p)
        elif name == "AddWhereClause" and args:
            q.and_("(" + marker(_txt(args[0])) + ")")
        elif name == "Join" and args:
            q.joins.append(f"JOIN {tx(args[0])}" + (" ON " + " AND ".join(self.texts(gf, args[1:], at, env)) if len(args) > 1 else ""))
        elif name == "JoinWithOption" and len(args) >= 2:
            kind = self.SB_JOIN.get(_txt(args[0]).split(".")[-1], "")
            kind = kind or marker(_txt(args[0])) + " JOIN"
            q.joins.append(f"{kind} {tx(args[1])}" + (" ON " + " AND ".join(self.texts(gf, args[2:], at, env)) if len(args) > 2 else ""))
        elif name == "GroupBy":
            q.group.extend(self.texts(gf, args, at, env))
        elif name == "Having":
            q.having.extend(self.texts(gf, args, at, env))
        elif name == "OrderBy":
            q.order.extend(self.texts(gf, args, at, env))
        elif name in ("OrderByAsc", "OrderByDesc") and args:
            q.order.append(f"{tx(args[0])} {'ASC' if name == 'OrderByAsc' else 'DESC'}")
        elif name in ("Asc", "Desc"):
            if q.order:
                q.order[-1] = f"{q.order[-1]} {name.upper()}"
        elif name == "Limit" and args:
            q.limit = self.num(args[0])
        elif name == "Offset" and args:
            q.offset = self.num(args[0])
        elif name == "SQL" and args:
            q.suffix.append(tx(args[0]))
        elif name == "With" and args:
            q.prefix.append("WITH " + ", ".join(self.texts(gf, args, at, env)))
        elif name in ("SetFlavor", "Clone", "TableNames", "NumCol", "WhereClause"):
            pass
        else:
            q.notes.append(f".{name}() is not shown")
        return q

    # ---- xorm.io/builder -------------------------------------------------------------------------
    def _xbuilder(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env: Env | None, depth: int):
        tx = lambda n: self.text(gf, n, at, env, depth)      # noqa: E731
        if name == "Select":
            q.kind, q.cols = "select", self.texts(gf, args, at, env)
        elif name in ("From", "Into") and args:
            q.table = _sub_from(tx(args[0]))
            if len(args) > 1:
                q.alias = tx(args[1])
        elif name in ("Where", "And"):
            q.and_(self.pred(gf, args, at, env, "xbuilder", q, depth))
        elif name == "Or":
            q.or_(self.pred(gf, args, at, env, "xbuilder", q, depth))
        elif name == "Join" and len(args) >= 3:
            q.joins.append(f"{tx(args[0]).upper()} JOIN {self._join_table(gf, args[1], at, env, 'xorm')} ON {self.pred(gf, args[2:], at, env, 'xbuilder', q, depth)}")
        elif name in ("InnerJoin", "LeftJoin", "RightJoin", "CrossJoin", "FullJoin") and len(args) >= 2:
            q.joins.append(f"{name[:-4].upper()} JOIN {self._join_table(gf, args[0], at, env, 'xorm')} ON {self.pred(gf, args[1:], at, env, 'xbuilder', q, depth)}")
        elif name == "GroupBy" and args:
            q.group.append(tx(args[0]))
        elif name == "Having" and args:
            q.having.append(tx(args[0]))
        elif name == "OrderBy" and args:
            q.order.append(tx(args[0]))
        elif name == "Limit" and args:
            q.limit = self.num(args[0])
            if len(args) > 1:
                q.offset = self.num(args[1])
        elif name == "Delete":
            q.kind = "delete"
            for a in args:
                q.and_(self.pred(gf, [a], at, env, "xbuilder", q, depth))
        elif name in ("Insert", "Update"):
            q.kind = name.lower()
            q.tail.append(marker(_txt(call.child_by_field_name("arguments")))) if args else None
        else:
            q.notes.append(f".{name}() is not shown")
        return q

    # ================================================================ statements
    def model_token(self, gf: GoFile, node: Node, at: Node) -> tuple[str, str] | None:
        """What a caller must supply for the model behind `node`: a type parameter, or a parameter of type any."""
        n = _strip_parens(node)
        while n is not None and n.type in ("unary_expression", "variadic_argument", "index_expression", "slice_expression"):
            n = _strip_parens(n.child_by_field_name("operand") or (n.named_children[0] if n.named_children else None))
        func = gf._enclosing(node, FUNC_DECL)
        if func is None:
            return None
        ref = self.types.type_of(gf, node, at)
        if ref is not None:
            base = T.base_type(ref.text)[0]
            if base in self.types.type_params(func):
                return ("typeparam", base)
        if n is not None and n.type == "identifier":
            local = gf._local(_txt(n), at)
            if local is not None and local[1].kind == "param" and local[1].node.id == func.id:
                base = T.base_type(param_type(func, _txt(n)))[0]
                if base in ("any", "interface{}"):
                    return ("param", _txt(n))
        return None

    def targets(self, gf: GoFile, node: Node, at: Node, lib: str, bind: dict | None):
        """(model, file, node, anchor) for a bean or destination argument: one per value a wrapper's caller passed.
        Raises Unresolved("wrapper") with the token when the caller is not known yet."""
        ref = self.types.type_of(gf, node, at)
        model = self.types.model(ref, lib)
        if model is not None or ref is not None and self.types.lib_of(ref) is None and T.base_type(ref.text)[0] in T._GO_SCALARS - {"any", "interface{}"}:
            return [(model, gf, node, at)]
        tok = self.model_token(gf, node, at)
        if tok is None:
            return [(None, gf, node, at)]
        if not bind or tok not in bind:
            err = Unresolved("wrapper")
            err.token = tok
            raise err
        out = []
        for b in bind[tok]:
            if isinstance(b, TypeRef):
                out.append((self.types.model(b, lib), None, None, None))
            else:
                bgf, bnode, bat = b
                out.append((self.types.model(self.types.type_of(bgf, bnode, bat), lib), bgf, bnode, bat))
        return out

    def bean_conds(self, gf: GoFile | None, node: Node | None, at: Node | None, model: Model | None) -> str:
        """Conditions xorm adds from the non-zero fields of a bean, as far as the source shows them."""
        if gf is None or node is None or model is None:
            return ""
        n = _strip_parens(node)
        if n is not None and n.type == "unary_expression":
            n = _strip_parens(n.child_by_field_name("operand"))
        if n is None:
            return ""
        fields: list[str] = []
        if n.type == "composite_literal":
            keyed = self._keyed(gf, n, at) or []
            fields = [_txt(kn) for _k, kn, _v in keyed]
        elif n.type == "call_expression":
            return "" if callee_name(n.child_by_field_name("function"))[0] == "new" else "(" + marker("non-zero fields of " + _txt(n)) + ")"
        elif n.type == "identifier":
            local = gf._local(_txt(n), at)
            if local is None or local[1].kind in ("param", "range"):
                return "(" + marker("non-zero fields of " + _txt(n)) + ")"
            _top, decl, _later = local
            v = _strip_parens(decl.value) if decl.value is not None else None
            if v is not None and v.type == "unary_expression":
                v = _strip_parens(v.child_by_field_name("operand"))
            if v is not None and v.type == "composite_literal":
                fields = [_txt(kn) for _k, kn, _v in (self._keyed(gf, v, decl.node) or [])]
            elif v is not None and not (v.type == "call_expression" and callee_name(v.child_by_field_name("function"))[0] == "new"):
                return "(" + marker("non-zero fields of " + _txt(n)) + ")"
            between = gf.src[decl.node.end_byte: at.start_byte].decode("utf-8", "replace")
            for m in re.finditer(rf"\b{re.escape(_txt(n))}\.(\w+)\s*=[^=]", between):
                if m.group(1) not in fields:
                    fields.append(m.group(1))
        else:
            return "(" + marker("non-zero fields of " + _txt(n)) + ")"
        parts = []
        for f in fields:
            col = model.col(f)
            parts.append(f"{T.ident(col.name)} = ?" if col is not None else "(" + marker("non-zero fields of " + f) + ")")
        return " AND ".join(parts)

    def statements(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, bind: dict | None = None) -> list[Stmt]:
        if q.opaque:
            raise Unresolved(q.opaque)
        if "raw" in q.flags:
            raise Unresolved("raw SQL in the chain: the string extractor reports it")
        fn = {"xorm": self._xorm_final, "gorm": self._gorm_final, "bun": self._bun_final, "pop": self._pop_final}.get(q.lib)
        if fn is not None:
            return fn(q, name, args, call, gf, bind)
        if q.lib in ("squirrel", "sqlbuilder", "xbuilder"):
            if name == "BuildWithFlavor" and args and not q.engine:
                q.engine = FLAVORS.get(_txt(args[0]).split(".")[-1], "")
            sql = render(q)
            if not sql:
                raise Unresolved(_why_not(q))
            if q.lib == "sqlbuilder":
                sql = sql.replace("$$", "$")      # go-sqlbuilder's escape for a literal dollar sign
            notes = list(q.notes)
            return [Stmt(sql, q.kind or "select", _table_word(q.table), "medium" if q.dynamic or notes else "high", notes, q.engine)]
        raise Unresolved("library not translated")

    def _xorm_final(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, bind: dict | None) -> list[Stmt]:  # noqa: C901
        out: list[Stmt] = []
        if name in ("Insert", "InsertOne", "InsertMulti"):
            beans = [t for a in args for t in self.targets(gf, a, call, "xorm", bind)]
            if not beans:
                raise Unresolved("no bean")
            for model, _g, node, _a in beans:
                if model is None and not q.table:
                    raise Unresolved("the inserted value is not a model this scan can read" + _what(node))
                cols = [T.ident(c.name) for c in model.cols if not c.autoincr] if model is not None else []
                table = q.table or T.ident(model.table)
                out.append(self._stmt(q, f"INSERT INTO {table} ({', '.join(cols) or marker('columns')}) VALUES ({', '.join('?' for _ in cols) or marker('values')})",
                                      "insert", model, table))
            return out
        bean = args[0] if args else None
        tlist = self.targets(gf, bean, call, "xorm", bind) if bean is not None else [(None, None, None, None)]
        cond_bean = args[1] if name in ("Find", "FindAndCount", "Update") and len(args) > 1 else None
        for model, bgf, bnode, bat in tlist:
            s = q.clone()
            use = s.model if s.model is not None else model      # the model whose table is read
            table = s.table or (T.ident(use.table) if use is not None else "")
            if not table:
                raise Unresolved("no table: the destination is not a model this scan can read" + _what(bnode or bean))
            if "«" in table and "(" not in table:
                raise Unresolved("the table name is decided at run time")
            s.table = table
            shape = model if model is not None else s.model      # the struct whose fields are the columns
            if s.use_pk:
                pk = (shape.pk if shape is not None else []) or ["id"]
                s.where = f"{T.ident(pk[0])} = ?" + (f" AND {_paren(s.where)}" if s.where else "")
            if "noauto" not in s.flags and name in ("Get", "Count", "Exist", "Delete", "Iterate", "Rows", "Sum", "SumInt", "Sums", "SumsInt") \
                    and bnode is not None and model is not None:
                s.and_(self.bean_conds(bgf, bnode, bat, model))
            if cond_bean is not None and "noauto" not in s.flags:
                cm = self.types.model(self.types.type_of(gf, cond_bean, call), "xorm") or shape
                s.and_(self.bean_conds(gf, cond_bean, call, cm))
            use = shape
            deleted = use.role("deleted") if use is not None and "unscoped" not in s.flags else ""
            if deleted and name not in ("Insert", "Truncate"):
                s.and_(f"{deleted} IS NULL")
            if name in ("Find", "Iterate", "Rows", "Get", "FindAndCount"):
                if not s.cols:
                    if s.joins and not s.group:
                        s.cols = ["*"]
                    elif use is not None:
                        s.cols = [T.ident(c.name) for c in use.cols if c.name not in s.omit]
                    else:
                        s.cols = ["*"]
                if name == "FindAndCount":
                    c = s.clone()
                    c.cols, c.order, c.limit, c.offset = ["count(*)"], [], "", ""
                    c.tail = [t for t in c.tail if not re.match(r"«\.(Limit|OrderBy|Asc|Desc)\b", t)]
                    c.kind = "select"
                    out.append(self._stmt(c, render(c), "count", use, table, ["FindAndCount: the count statement"]))
                if name == "Get":
                    s.limit = "1"
                s.kind = "select"
                out.append(self._stmt(s, render(s), "select", use, table, ["FindAndCount: the rows statement"] if name == "FindAndCount" else None))
            elif name in ("Count", "Exist"):
                s.kind = "select"
                s.order = []
                if name == "Count":
                    inner = ", ".join(s.cols)
                    s.cols = [f"count({('DISTINCT ' if s.distinct else '') + inner if inner else '*'})"]
                    s.distinct = False
                elif model is not None and bean is not None:
                    # Exist(&bean) with a struct: xorm runs the Get statement with LIMIT 1
                    s.limit = "1"
                    if not s.cols:
                        s.cols = ["*"] if s.joins else [T.ident(c.name) for c in model.cols if c.name not in s.omit]
                else:
                    s.cols, s.limit = ["1"], "1"
                out.append(self._stmt(s, render(s), name.lower(), use, table))
            elif name in ("Sum", "SumInt", "Sums", "SumsInt"):
                s.kind = "select"
                s.cols = [f"COALESCE(sum({c}), 0)" for c in self.texts(gf, args[1:], call)]
                out.append(self._stmt(s, render(s), "sum", use, table))
            elif name == "Update":
                s.kind = "update"
                lit = _strip_parens(bnode) if bnode is not None else None
                if lit is not None and lit.type == "unary_expression":
                    lit = _strip_parens(lit.child_by_field_name("operand"))
                ltype = lit.child_by_field_name("type") if lit is not None and lit.type == "composite_literal" else None
                if s.cols:
                    s.sets = [f"{c.strip()} = ?" for cs in s.cols for c in (cs.split(",") if "«" not in cs and "(" not in cs else [cs])] + s.sets
                elif ltype is not None and ltype.type == "map_type":
                    s.sets = [f"{k} = ?" for k, _kn, _v in (self._keyed(bgf, lit, bat) or [])] + s.sets
                elif bnode is not None and use is not None:
                    keyed = self._keyed(bgf, lit, bat) if lit is not None and lit.type == "composite_literal" else None
                    if keyed is not None:
                        s.sets = [f"{T.ident(use.col(_txt(kn)).name)} = ?" for _k, kn, _v in keyed if use.col(_txt(kn)) is not None] + s.sets
                    elif not s.sets:
                        s.sets = [marker("non-zero fields of " + _txt(bnode)) + " = ?"]
                updated = use.role("updated") if use is not None else ""
                if updated and not any(x.startswith(updated + " ") for x in s.sets):
                    s.sets.append(f"{updated} = ?")
                if not s.sets:
                    s.sets = [marker("columns") + " = ?"]
                out.append(self._stmt(s, render(s), "update", use, table))
            elif name == "Delete":
                s.kind = "delete"
                if deleted:
                    s.kind, s.sets = "update", [f"{deleted} = ?"]
                out.append(self._stmt(s, render(s), "delete", use, table, ["soft delete: the model has a deleted column"] if deleted else None))
            elif name == "Truncate":
                out.append(self._stmt(s, f"TRUNCATE TABLE {table}", "truncate", use, table))
        return out

    @staticmethod
    def _stmt(q: Q, sql: str, op: str, model: Model | None, table: str, notes: list[str] | None = None) -> Stmt:
        if not sql:
            raise Unresolved(_why_not(q))
        if model is not None:
            model.used = True
        all_notes = (notes or []) + q.notes
        conf = "medium" if q.dynamic or q.notes else "high"
        return Stmt(sql, op, model.name if model is not None else _table_word(table), conf, all_notes, q.engine)

    def _gorm_final(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile, bind: dict | None) -> list[Stmt]:  # noqa: C901
        if q.assoc:
            return self._gorm_assoc(q, name, args, call, gf)
        if "model_unknown" in q.flags and not q.table:
            raise Unresolved("the model is not a struct this scan can read")
        out: list[Stmt] = []
        dest = None
        if name in ("First", "Take", "Last", "Find", "FindInBatches", "Scan", "Create", "CreateInBatches", "Save", "Delete", "FirstOrCreate",
                    "FirstOrInit") and args:
            dest = args[0]
        elif name in ("Updates", "UpdateColumns") and args and q.model is None and not q.table:
            dest = args[0]
            q.flags.add("model_instance")
        elif name == "Pluck" and len(args) > 1:
            dest = None
        model = q.model
        dmodel = None
        if dest is not None:
            tl = self.targets(gf, dest, call, "gorm", bind)
            dmodel = tl[0][0]
            if model is None and not q.table:
                model = dmodel
        table = q.table or (T.ident(model.table) if model is not None else "")
        if not table:
            raise Unresolved("no table: the destination is not a model this scan can read" + _what(dest))
        if "«" in table and "(" not in table:
            raise Unresolved("the table name is decided at run time")
        s = q.clone()
        s.table = table
        tname = _table_word(table) if q.table else table
        deleted = model.role("deleted") if model is not None and not q.table else ""
        pk = (model.pk if model is not None else []) or ["id"]
        notes: list[str] = []

        def inline(conds: list[Node]) -> None:
            if not conds:
                return
            c0 = _strip_parens(conds[0])
            if c0 is None:
                return
            if c0.type in STRING_TYPES or (c0.type in ("identifier", "selector_expression", "binary_expression", "call_expression")
                                           and gf.resolve(c0, call, 0) is not None
                                           and not re.fullmatch(r"«[^»]*»|\d+", gf.resolve(c0, call, 0).text.strip())):
                s.and_(self.pred(gf, conds, call, None, "gorm", s))
                return
            got = self._gorm_struct_cond(gf, c0, call)
            if got is not None:
                s.and_(got)
                return
            ref = self.types.type_of(gf, c0, call)
            if ref is not None and ref.text.lstrip("*").startswith("[]"):
                s.and_(f"{tname}.{pk[0]} IN (?)")
            elif ref is not None and ref.text.strip() == "string" and len(conds) > 1:
                s.and_(marker(_txt(c0)))
            else:
                s.and_(f"{tname}.{pk[0]} = ?")

        soft = f"{tname}.{deleted} IS NULL" if deleted and "unscoped" not in s.flags else ""
        if name in ("First", "Take", "Last", "Find", "FindInBatches", "Scan", "Row", "Rows", "Pluck", "Count", "FirstOrCreate", "FirstOrInit"):
            s.kind = "select"
            if name in ("First", "Take", "Last", "Find", "FirstOrCreate", "FirstOrInit"):
                inline(args[1:])
            s.and_(soft)
            if name == "Count":
                s.cols = [f"count({'DISTINCT ' + ', '.join(s.cols) if s.distinct and s.cols else '*'})"]
                s.distinct, s.order, s.limit, s.offset = False, [], "", ""
                out.append(self._stmt(s, render(s), "count", model, table))
                return out
            if name == "Pluck" and args and len(s.cols) != 1:
                s.cols = [self.text(gf, args[0], call)]      # one Select() before Pluck is kept (`DISTINCT col`)
            if name == "FindInBatches":
                s.order = s.order or [f"{tname}.{pk[0]}"]
                s.limit = self.num(args[1]) if len(args) > 1 else "?"
                notes.append("FindInBatches: this statement repeats per batch, continuing after the last primary key")
            if not s.cols:
                if model is not None and not s.joins and not q.table and (dmodel is None or dmodel is model):
                    s.cols = [T.ident(c.name) for c in model.cols if c.name not in s.omit]
                elif dmodel is not None and dmodel is not model and dmodel.cols and name != "Scan":
                    s.cols = [T.ident(c.name) for c in dmodel.cols]       # a smaller struct: GORM selects its fields
                else:
                    s.cols = [f"{tname}.*" if s.joins else "*"]
            if name in ("First", "Last", "FirstOrCreate", "FirstOrInit") and not s.order:
                s.order = [f"{tname}.{pk[0]}" + (" DESC" if name == "Last" else "")]
            if name in ("First", "Take", "Last", "FirstOrCreate", "FirstOrInit"):
                s.limit = "1"
            out.append(self._stmt(s, render(s), "select", model, table, notes))
            if name == "FirstOrCreate" and model is not None:
                cols = [T.ident(c.name) for c in model.cols if not c.autoincr]
                out.append(self._stmt(Q("gorm"), f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", "insert",
                                      model, table, ["FirstOrCreate: the insert that runs when no row matched"]))
            out.extend(self._gorm_preloads(q, model, soft_ok="unscoped" not in s.flags))
            return out
        if name in ("Create", "CreateInBatches"):
            cols = [T.ident(c.name) for c in model.cols if not c.autoincr and c.name not in s.omit] if model is not None else []
            if s.cols and "select" in s.flags:
                cols = s.cols
            sql = f"INSERT INTO {table} ({', '.join(cols) or marker('columns')}) VALUES ({', '.join('?' for _ in cols) or marker('values')})"
            sql = " ".join([sql] + s.suffix + [f"/* {t} */" for t in s.tail])
            return [self._stmt(s, sql, "insert", model, table)]
        if name == "Save":
            cols = [T.ident(c.name) for c in model.cols if not c.pk and c.name not in s.omit] if model is not None else []
            s.kind, s.sets = "update", [f"{c} = ?" for c in cols] or [marker("columns") + " = ?"]
            if not s.where:
                s.and_(f"{pk[0]} = ?")
            return [self._stmt(s, render(s), "update", model, table,
                               ["Save: an UPDATE by primary key; GORM inserts instead when the key is zero or no row matched"])]
        if name in ("Update", "Updates", "UpdateColumn", "UpdateColumns"):
            s.kind = "update"
            if name in ("Update", "UpdateColumn") and args:
                v = self.eval(gf, args[1], call, None) if len(args) > 1 else None
                s.sets = [f"{self.text(gf, args[0], call)} = {v.text if isinstance(v, Cond) and v.text else '?'}"]
            elif args:
                a0 = _strip_parens(args[0])
                lit = a0
                if lit is not None and lit.type == "unary_expression":
                    lit = _strip_parens(lit.child_by_field_name("operand"))
                keyed = self._keyed(gf, lit, call) if lit is not None and lit.type == "composite_literal" else None
                if keyed is not None and lit.child_by_field_name("type") is not None and lit.child_by_field_name("type").type == "map_type":
                    s.sets = [f"{k} = ?" for k, _kn, _v in keyed]
                elif keyed is not None and model is not None:
                    um = self.types.model(TypeRef(_txt(lit.child_by_field_name("type")), gf), "gorm") or model
                    s.sets = [f"{T.ident(um.col(_txt(kn)).name)} = ?" for _k, kn, _v in keyed if um.col(_txt(kn)) is not None]
                if not s.sets:
                    if s.cols and "select" in s.flags and "*" not in s.cols:
                        s.sets = [f"{c} = ?" for c in s.cols]
                    else:
                        s.sets = [marker("non-zero fields of " + _txt(args[0])) + " = ?"]
            updated = model.role("updated") if model is not None else ""
            if updated and name in ("Update", "Updates") and not any(x.startswith(updated + " ") for x in s.sets):
                s.sets.append(f"{updated} = ?")
            if "model_instance" in s.flags and not s.where:
                s.and_(f"{pk[0]} = ?")
                notes.append("no Where: GORM uses the primary key of the value given to Model()")
            s.and_(soft)
            return [self._stmt(s, render(s), "update", model, table, notes)]
        if name == "Delete":
            inline(args[1:])
            if not s.where and dest is not None and not _empty_value(gf, dest, call):
                s.and_(f"{tname}.{pk[0]} = ?")
                notes.append("no Where: GORM uses the primary key of the value given to Delete()")
            if deleted and "unscoped" not in s.flags:
                s.kind, s.sets = "update", [f"{deleted} = ?"]
                s.and_(soft)
                notes.append("soft delete: the model has a DeletedAt column")
            else:
                s.kind = "delete"
            return [self._stmt(s, render(s), "delete", model, table, notes)]
        raise Unresolved(f".{name}() is not translated")

    def _gorm_preloads(self, q: Q, model: Model | None, soft_ok: bool) -> list[Stmt]:
        out: list[Stmt] = []
        if not q.preloads:
            return out
        names: list[str] = []
        for p in q.preloads:
            if p == "*":
                names.extend(model.relations if model is not None else [])
            else:
                names.append(p)
        for full in names:
            owner = model
            path = full.split(".")
            for i, part in enumerate(path):
                rel = owner.relations.get(part) if owner is not None else None
                target = self.types.model(rel.target, "gorm") if rel is not None else None
                if rel is None or target is None:
                    self.stats.reasons["gorm"]["Preload of a relation this scan cannot read"] += 1
                    break
                if i == len(path) - 1:
                    out.extend(self._preload_stmts(owner, rel, target, full, soft_ok))
                owner = target
        return out

    @staticmethod
    def _preload_stmts(owner: Model, rel, target: Model, full: str, soft_ok: bool) -> list[Stmt]:
        cols = ", ".join(T.ident(c.name) for c in target.cols) or "*"
        note = f"Preload({full}): one IN query per relation, after the main statement"
        soft = target.role("deleted")
        tail = f" AND {target.table}.{soft} IS NULL" if soft and soft_ok else ""
        target.used = True
        if rel.kind == "many2many":
            jt = rel.join_table
            okey = T.gonic_name(owner.name) + "_" + (owner.pk[0] if owner.pk else "id")
            tkey = T.gonic_name(target.name) + "_" + (target.pk[0] if target.pk else "id")
            return [Stmt(f"SELECT * FROM {jt} WHERE {jt}.{okey} IN (?)", "select", jt, "medium", [note + " (the join table)"]),
                    Stmt(f"SELECT {cols} FROM {target.table} WHERE {target.table}.{target.pk[0] if target.pk else 'id'} IN (?){tail}",
                         "select", target.name, "medium", [note, f"join table key assumed {tkey}"])]
        if rel.kind == "belongs_to":
            ref = rel.references and target.col(rel.references)
            key = ref.name if ref else (target.pk[0] if target.pk else "id")
            return [Stmt(f"SELECT {cols} FROM {target.table} WHERE {target.table}.{key} IN (?){tail}", "select", target.name, "high", [note])]
        fk_field = rel.foreign_key or owner.name + "ID"
        col = target.col(fk_field)
        key = col.name if col is not None else T.gonic_name(fk_field)
        conf = "high" if col is not None else "medium"
        notes = [note] if col is not None else [note, f"foreign key assumed {key}"]
        return [Stmt(f"SELECT {cols} FROM {target.table} WHERE {target.table}.{key} IN (?){tail}", "select", target.name, conf, notes)]

    def _gorm_assoc(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile) -> list[Stmt]:
        if name not in ("Find", "Count") or q.model is None:
            raise Unresolved("association call: only Find and Count on a known model are translated")
        rel = q.model.relations.get(q.assoc)
        target = self.types.model(rel.target, "gorm") if rel is not None else None
        if rel is None or target is None:
            raise Unresolved("association of a relation this scan cannot read")
        stmts = self._preload_stmts(q.model, rel, target, q.assoc, True)
        for s in stmts:
            s.sql = s.sql.replace(" IN (?)", " = ?")
            s.confidence = "low"
            s.notes = [f"Association({q.assoc}).{name}: rows of the relation for one owner; fires once per call"]
            if name == "Count":
                s.sql = re.sub(r"^SELECT .*? FROM", "SELECT count(*) FROM", s.sql)
        return stmts[-1:]


# ==================================================================== rendering

def _sub(text: str) -> str:
    text = text.strip()
    return text if text.startswith("(") or _is_marker(text) or not re.match(r"(?i)\s*(select|with)\b", text) else f"({text})"


def _unsub(text: str) -> str:
    text = text.strip()
    if text.startswith("(") and text.endswith(")") and re.match(r"(?i)\(\s*(select|with)\b", text):
        return text[1:-1]
    return text


def _unsub_alias(text: str) -> str:
    return text


def _sub_from(text: str) -> str:
    return text


def _split_cols(parts: list[str]) -> list[str]:
    return [p.strip() for p in parts if p.strip()]


def _table_word(table: str) -> str:
    """`Users u` -> Users; `db.t AS x` -> db.t."""
    if (table or "").lstrip().startswith("("):
        return "(subquery)"
    m = re.match(r"\s*((?:[\w.\"`-]|«[^»]*»)+)", table or "")
    return m.group(1).strip("\"`") if m else table


def _what(node: Node | None) -> str:
    """Detail for the list of calls that were not translated; the counted reason is the text before it."""
    return f" | {trim(_txt(node), 60)}" if node is not None else ""


def _empty_value(gf: GoFile, node: Node, at: Node) -> bool:
    """`&User{}`, `new(User)`, `User{}`, a nil pointer of the type: a value that only names the model."""
    n = _strip_parens(node)
    if n is not None and n.type == "unary_expression":
        n = _strip_parens(n.child_by_field_name("operand"))
    if n is None:
        return True
    if n.type == "composite_literal":
        body = n.child_by_field_name("body")
        return body is None or not body.named_children
    if n.type == "call_expression":
        return callee_name(n.child_by_field_name("function"))[0] == "new"
    if n.type == "identifier":
        local = gf._local(_txt(n), at)
        if local is not None and local[1].kind == "decl":
            spec = local[1].node
            if local[1].value is None:
                return True
            return _empty_value(gf, local[1].value, spec) and not re.search(
                rf"\b{re.escape(_txt(n))}\.\w+\s*=[^=]", gf.src[spec.end_byte: at.start_byte].decode("utf-8", "replace"))
    return False


def _added(before: str, after: str) -> str:
    """What a conditional `.And(...)` added to a condition."""
    if before and after.startswith(before):
        return re.sub(r"^\s*AND\s*", "", after[len(before):]).strip() or after
    if before and after.startswith(f"({before})"):
        return re.sub(r"^\s*(?:AND|OR)\s*", "", after[len(before) + 2:]).strip() or after
    return after


def _why_not(q: Q) -> str:
    if q.opaque:
        return q.opaque
    if not q.table and q.model is None:
        return "no table named in the chain"
    return "the statement kind is not known"


def render(q) -> str:  # noqa: C901
    """The statement text, or "" when it has no table to name."""
    if not isinstance(q, Q) or q.opaque:
        return ""
    if q.union:
        return " ".join(q.prefix + [q.union] + (["ORDER BY " + ", ".join(q.order)] if q.order else []) +
                        ([f"LIMIT {q.limit}"] if q.limit else []) + ([f"OFFSET {q.offset}"] if q.offset else []))
    table = q.table or (T.ident(q.model.table) if q.model is not None else "")
    if not table:
        return ""
    if q.alias and q.lib in ("xorm", "xbuilder") and not re.search(r"\s", table.strip()):
        table = f"{table} AS {q.alias}"
    kind = q.kind or "select"
    parts: list[str] = list(q.prefix)
    where = f"WHERE {q.where}" if q.where else ""
    if kind == "select":
        cols = ", ".join(c for c in q.cols if c) or "*"
        head = "SELECT " + (" ".join(q.options) + " " if q.options else "") + ("DISTINCT " if q.distinct else "") + cols
        parts += [head, f"FROM {table}", *q.joins]
        if where:
            parts.append(where)
        if any(q.group):
            parts.append("GROUP BY " + ", ".join(x for x in q.group if x))
        if any(q.having):
            parts.append("HAVING " + " AND ".join(x for x in q.having if x))
        if any(q.order):
            parts.append("ORDER BY " + ", ".join(x for x in q.order if x))
        if q.limit:
            parts.append(f"LIMIT {q.limit}")
        if q.offset:
            parts.append(f"OFFSET {q.offset}")
    elif kind == "insert":
        cols = f" ({', '.join(q.ins_cols)})" if q.ins_cols else ""
        head = ("REPLACE" if "replace" in q.flags else "INSERT") + (" " + " ".join(q.options) if q.options else "") + f" INTO {table}{cols}"
        if q.ins_select:
            parts += [head, q.ins_select]
        else:
            n = len(q.ins_cols) if q.ins_cols and not any("«" in c for c in q.ins_cols) else 0
            values = ", ".join("?" for _ in range(n)) if n else (", ".join(q.sets) if q.sets else marker("values"))
            parts += [head, f"VALUES ({values})"]
    elif kind == "update":
        if not q.sets:
            return ""
        parts += [f"UPDATE {table}", "SET " + ", ".join(q.sets), *q.joins]
        if where:
            parts.append(where)
        if q.order:
            parts.append("ORDER BY " + ", ".join(q.order))
        if q.limit:
            parts.append(f"LIMIT {q.limit}")
    elif kind == "delete":
        parts += [f"DELETE FROM {table}", *q.joins]
        if where:
            parts.append(where)
        if q.order:
            parts.append("ORDER BY " + ", ".join(q.order))
        if q.limit:
            parts.append(f"LIMIT {q.limit}")
    parts += q.suffix
    # a run-time part that is not a predicate (a conditional ORDER BY, a scope function) rides in a comment: the
    # statement still parses, and the part is still in the text
    parts += [f"/* {t} */" for t in q.tail if t]
    return " ".join(p for p in parts if p)


def chain_of(call: Node) -> tuple[Node | None, list[tuple[str, list[Node], Node]]]:
    """(root expression, [(method, arguments, call node)] from the root outwards) of a method chain."""
    ops: list[tuple[str, list[Node], Node]] = []
    n: Node | None = call
    while n is not None and n.type == "call_expression":
        fn = n.child_by_field_name("function")
        if fn is None or fn.type != "selector_expression":
            break
        fld = fn.child_by_field_name("field")
        if fld is None:
            break
        ops.append((_txt(fld), call_args(n), n))
        n = _strip_parens(fn.child_by_field_name("operand"))
    ops.reverse()
    return n, ops
