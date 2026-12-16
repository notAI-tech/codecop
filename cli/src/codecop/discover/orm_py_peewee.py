"""Peewee calls as SQL sites.

Models are the project's classes whose bases reach `peewee.Model` (or a playhouse model). Each function body is
walked once, in order, keeping what local names hold: a model class, a field of one, or a query (the model plus the
chained `select / where / join / order_by / limit / offset / ...`). A site is written where peewee sends a statement:

- a terminal call: `execute()`, `get()`, `get_or_none()`, `first()`, `scalar()`, `count()`, `exists()`;
- model shortcuts: `Model.get(...)`, `get_by_id`, `get_or_none`, `create`, `get_or_create`, `delete_by_id`,
  `bulk_create`, `raw("...")`;
- a select that is iterated, measured or listed (`for`, `list()`, `len()`, `.iterator()` then consumed), and a select
  handed to other code (returned, passed on, stored), once.

Peewee's operators (`==`, `<<` IN, `>>` IS, `%` LIKE, `**` ILIKE, `&`, `|`, `~`) and field methods (`in_`,
`not_in`, `is_null`, `contains`, `startswith`, `endswith`, `between`) are written as SQL; a value only known at run
time is a «run-time part»; a predicate, column list or clause that is built elsewhere (a list of clauses reduced at
run time, a clause added under an `if`) is a «run-time part» in its place, never a guess. Tables and columns come
from the model classes (`class Meta: table_name`, the legacy lower-case class name otherwise, `column_name=`,
`ForeignKeyField` as `<name>_id`), which are also returned as table definitions.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from .orm_py import SETTINGS, Cls, Emitter, Mod, Project, Stats, const, dotted, kwarg, marker, sql_literal, src, str_const

LIBRARY = "peewee"
PEEWEE_MODULES = ("peewee", "playhouse")
# Database classes and the engine they speak
DATABASES = {
    "SqliteDatabase": "sqlite", "SqliteExtDatabase": "sqlite", "SqliteQueueDatabase": "sqlite", "CSqliteExtDatabase": "sqlite",
    "APSWDatabase": "sqlite", "SqlCipherDatabase": "sqlite", "PooledSqliteDatabase": "sqlite", "PooledSqliteExtDatabase": "sqlite",
    "PostgresqlDatabase": "postgres", "PostgresqlExtDatabase": "postgres", "PooledPostgresqlDatabase": "postgres",
    "PooledPostgresqlExtDatabase": "postgres", "CockroachDatabase": "postgres", "Psycopg3Database": "postgres",
    "MySQLDatabase": "mysql", "PooledMySQLDatabase": "mysql", "MySQLConnectorDatabase": "mysql", "MariaDBConnectorDatabase": "mysql",
}
FIELD_TYPES = {
    "AutoField": "INTEGER", "BigAutoField": "BIGINT", "IdentityField": "INTEGER", "PrimaryKeyField": "INTEGER",
    "IntegerField": "INTEGER", "BigIntegerField": "BIGINT", "SmallIntegerField": "SMALLINT", "BitField": "BIGINT",
    "FloatField": "REAL", "DoubleField": "DOUBLE PRECISION", "DecimalField": "NUMERIC", "BooleanField": "BOOLEAN",
    "CharField": "VARCHAR", "FixedCharField": "CHAR", "TextField": "TEXT", "UUIDField": "UUID", "BinaryUUIDField": "BLOB",
    "DateTimeField": "TIMESTAMP", "DateField": "DATE", "TimeField": "TIME", "TimestampField": "INTEGER",
    "BlobField": "BLOB", "BareField": "TEXT", "IPField": "BIGINT", "JSONField": "JSON", "BinaryJSONField": "JSONB",
    "HStoreField": "HSTORE", "ArrayField": "TEXT", "TSVectorField": "TSVECTOR", "IntervalField": "INTERVAL",
    "DateTimeTZField": "TIMESTAMPTZ", "SearchField": "TEXT", "RowIDField": "INTEGER", "DocIDField": "INTEGER",
}
CONSUMERS = {"list", "tuple", "set", "frozenset", "sorted", "len", "sum", "any", "all", "dict", "next", "enumerate", "iter",
             "reversed", "max", "min"}
PASS = {"dicts", "tuples", "namedtuples", "objects", "naive", "iterator", "alias", "returning", "bind", "with_cte", "clone"}
OPS = {ast.Eq: "=", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
_SIMPLE = re.compile(r"[a-z_][a-z0-9_]*")


# names peewee would quote that a bare identifier cannot be in some engine
_RESERVED = {"user", "order", "group", "select", "from", "where", "table", "column", "index", "key", "check", "default",
             "limit", "offset", "end", "desc", "asc", "primary", "references", "role", "type", "values", "value", "case"}


def q(name: str) -> str:
    return name if _SIMPLE.fullmatch(name) and name not in _RESERVED else '"' + name.replace('"', '""') + '"'


# ---- models -----------------------------------------------------------------------------------------------------
class PField:
    __slots__ = ("name", "column", "kind", "target", "type", "pk", "line")

    def __init__(self, name, column, kind="col", target=None, type_="", pk=False, line=0):
        self.name, self.column, self.kind, self.target, self.type, self.pk, self.line = name, column, kind, target, type_, pk, line


class PModel:
    def __init__(self, cls: Cls):
        self.cls, self.name = cls, cls.name
        self.table = ""
        self.fields: dict[str, PField] = {}
        self.pk: list[str] = []
        self.temporary = False
        self.abstract_like = False

    @property
    def label(self) -> str:
        return self.name

    @property
    def where(self) -> str:
        return f"{self.cls.mod.rel}:{self.cls.node.lineno}"

    def col(self, name: str) -> str | None:
        f = self.fields.get(name)
        if f is not None:
            return f.column
        for f in self.fields.values():      # `Model.review_segment_id`: the id name of a foreign key
            if f.kind == "fk" and f.column == name:
                return f.column
        return None

    def columns(self) -> list[str]:
        return [f.column for f in self.fields.values()]


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])|(?<=[A-Z])([A-Z][a-z])", r"_\1\2", name).lower()


class Index:
    def __init__(self, project: Project):
        self.project = project
        self.models: dict[int, PModel] = {}         # id(Cls) -> model
        self.by_name: dict[str, list[PModel]] = {}
        self.engines: set[str] = set()
        self.files: set[str] = set()                # modules that import peewee or playhouse
        for mod in project.mods.values():
            if any((module or "").split(".")[0] in PEEWEE_MODULES for _, module, _ in mod.imports.values()):
                self.files.add(mod.rel)
                for node in ast.walk(mod.tree):
                    if isinstance(node, ast.Call):
                        last = (dotted(node.func) or "").split(".")[-1]
                        if last in DATABASES:
                            self.engines.add(DATABASES[last])
        if not self.files:
            return
        for mod in project.mods.values():
            for cls in _classes(mod):
                if self._is_model(cls):
                    self.models[id(cls)] = PModel(cls)
        for m in self.models.values():
            self._read(m)
        for m in self.models.values():
            self.by_name.setdefault(m.name, []).append(m)

    @property
    def engine(self) -> str:
        return next(iter(self.engines)) if len(self.engines) == 1 else ""

    def _is_model(self, cls: Cls) -> bool:
        for ext in self.project.external_bases(cls):
            if ext.split(".")[0] in PEEWEE_MODULES and ext.split(".")[-1].endswith("Model"):
                return True
        return False

    def model_of(self, cls: Cls | None) -> PModel | None:
        return self.models.get(id(cls)) if cls is not None else None

    def _meta(self, m: PModel, key: str, inherit: bool = True):
        for c in (self.project.mro(m.cls) if inherit else [m.cls]):
            meta = c.inner.get("Meta")
            if meta is not None and key in meta.assigns:
                return True, meta.assigns[key]
        return False, None

    def _read(self, m: PModel) -> None:
        ok, tn = self._meta(m, "table_name", inherit=False)
        if not ok:
            ok, tn = self._meta(m, "db_table", inherit=False)
        name = str_const(tn) if ok else None
        if name is None:
            ok2, legacy = self._meta(m, "legacy_table_names")
            if ok2 and const(legacy) == (True, False):
                name = _snake(m.name)
            else:
                name = re.sub(r"[^\w]+", "_", m.name.lower())
        m.table = name
        ok, tmp = self._meta(m, "temporary", inherit=False)
        m.temporary = ok and const(tmp) == (True, True)
        # fields: nearest class wins, bases first in column order
        chain = [c for c in reversed(self.project.mro(m.cls)) if id(c) in self.models or c is m.cls or self._has_fields(c)]
        pk_set = False
        for c in chain:
            for st in c.node.body:
                if not isinstance(st, ast.Assign) or len(st.targets) != 1 or not isinstance(st.targets[0], ast.Name):
                    continue
                call = st.value
                if not isinstance(call, ast.Call):
                    continue
                ftype = (dotted(call.func) or "").split(".")[-1]
                if not ftype.endswith("Field") and ftype not in ("CompositeKey",):
                    continue
                fname = st.targets[0].id
                column = str_const(kwarg(call, "column_name")) or str_const(kwarg(call, "db_column"))
                kind, target = "col", None
                if ftype in ("ForeignKeyField", "DeferredForeignKey"):
                    kind = "fk"
                    tnode = call.args[0] if call.args else kwarg(call, "model")
                    target = str_const(tnode) or dotted(tnode) or ""
                    if target == "self":
                        target = m.name
                    column = column or (fname if fname.endswith("_id") else fname + "_id")
                    ftype_sql = ""
                elif ftype == "ManyToManyField":
                    continue                      # a through table peewee writes itself
                else:
                    ftype_sql = FIELD_TYPES.get(ftype, "TEXT")
                    if ftype in ("CharField", "FixedCharField"):
                        ok_n, n = const(kwarg(call, "max_length"))
                        ftype_sql += f"({n if ok_n and isinstance(n, int) else 255})"
                is_pk = const(kwarg(call, "primary_key")) == (True, True) or ftype in ("AutoField", "BigAutoField", "PrimaryKeyField", "IdentityField")
                m.fields[fname] = PField(fname, column or fname, kind, target, ftype_sql, is_pk, st.lineno)
                if is_pk:
                    m.pk = [column or fname]
                    pk_set = True
        ok, pk = self._meta(m, "primary_key")
        if ok:
            if isinstance(pk, ast.Call) and (dotted(pk.func) or "").endswith("CompositeKey"):
                names = [str_const(a) for a in pk.args]
                m.pk = [m.col(n) or n for n in names if n]
                pk_set = True
            elif const(pk) == (True, False):
                m.pk, pk_set = [], True
        if not pk_set and "id" not in m.fields:
            # peewee adds an auto-incrementing `id` unless a field says primary_key=True
            m.fields = {"id": PField("id", "id", "col", None, "INTEGER", True), **m.fields}
            m.pk = ["id"]
        elif not pk_set and "id" in m.fields:
            m.pk = [m.fields["id"].column]

    @staticmethod
    def _has_fields(c: Cls) -> bool:
        return any(isinstance(v, ast.Call) and (dotted(v.func) or "").endswith("Field") for v in c.assigns.values())

    def target(self, m: PModel, f: PField) -> PModel | None:
        if f.target is None:
            return None
        name = f.target.split(".")[-1]
        cands = self.by_name.get(name) or []
        if len(cands) == 1:
            return cands[0]
        for c in cands:
            if c.cls.mod is m.cls.mod:
                return c
        return None

    def tables(self) -> list:
        from .orm_django_models import OrmTable
        out = []
        seen: set[str] = set()
        for m in self.models.values():
            if m.temporary or not m.table or m.table in seen or not m.fields:
                continue
            # a base class with no table of its own: no model of the project subclasses it as a base of nothing else,
            # but it is still a table peewee would create; keep it unless it has no field besides the implicit id
            if len(m.fields) == 1 and "id" in m.fields and any(id(c) != id(m.cls) and m.cls in self.project.mro(c)
                                                              for c in (x.cls for x in self.models.values())):
                continue
            seen.add(m.table)
            t = OrmTable(name=m.table, defined_at=[m.where], name_basis="orm")
            cols = []
            for f in m.fields.values():
                typ = f.type
                if f.kind == "fk":
                    tgt = self.target(m, f)
                    pkf = tgt.fields.get(tgt.pk[0]) if tgt is not None and len(tgt.pk) == 1 else None
                    if pkf is None and tgt is not None and len(tgt.pk) == 1:
                        pkf = next((x for x in tgt.fields.values() if x.column == tgt.pk[0]), None)
                    typ = (pkf.type if pkf is not None else "") or "INTEGER"
                cols.append({"name": f.column, "type": typ})
            t.columns = cols
            t.primary_key = ", ".join(m.pk)
            t.indexes = [{"name": "", "columns": list(m.pk), "unique": True, "primary": True}] if m.pk else []
            t.orm = {"library": LIBRARY, "model": m.label}
            out.append(t)
        return out


def _classes(mod: Mod):
    stack = list(mod.classes.values())
    while stack:
        c = stack.pop()
        yield c
        stack.extend(c.inner.values())


# ---- values -----------------------------------------------------------------------------------------------------
class MRef:
    __slots__ = ("model",)

    def __init__(self, model: PModel):
        self.model = model


class FRef:
    """A column expression: `Model.field`, `fn.COUNT(...)`, an arithmetic of those."""
    __slots__ = ("sql", "model")

    def __init__(self, sql: str, model: PModel | None = None):
        self.sql, self.model = sql, model


class Query:
    __slots__ = ("model", "kind", "cols", "where", "joins", "order", "limit", "offset", "group", "having", "distinct",
                 "sets", "ins_cols", "ins_vals", "conflict", "notes", "conf", "root", "ctx", "node")

    def __init__(self, model: PModel, kind: str, node: ast.AST):
        self.model, self.kind, self.node = model, kind, node
        self.cols: list[str] | None = None
        self.where: list[str] = []
        self.joins: list[str] = []
        self.order: list[str] = []
        self.limit: str | None = None
        self.offset: str | None = None
        self.group: list[str] = []
        self.having: list[str] = []
        self.distinct = False
        self.sets: list[tuple[str, str]] = []
        self.ins_cols: list[str] = []
        self.ins_vals: list[str] = []
        self.conflict = ""
        self.notes: list[str] = []
        self.conf = 0
        self.root = {"emitted": False, "node": node, "last": None}
        self.ctx = model

    def copy(self) -> "Query":
        n = Query.__new__(Query)
        for k in Query.__slots__:
            v = getattr(self, k)
            setattr(n, k, list(v) if isinstance(v, list) else v)
        n.root["last"] = n
        return n


CONF = ("high", "medium", "low")


# ---- the walker -------------------------------------------------------------------------------------------------
class Walker:
    def __init__(self, pw: "Peewee", mod: Mod, cls: Cls | None, symbol: str, env: dict | None = None):
        self.pw, self.mod, self.cls, self.symbol = pw, mod, cls, symbol
        self.env: dict = dict(env or {})
        self.loop = 0
        self.cond = 0
        self.roots: list[dict] = []
        self.nested: list[tuple] = []

    # statements
    def run(self, body: list) -> None:
        for st in body:
            self.stmt(st)

    def stmt(self, st: ast.stmt) -> None:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self.nested.append(st)
            return
        if isinstance(st, ast.Assign):
            v = self.ev(st.value)
            for t in st.targets:
                self.bind(t, v, st.value)
        elif isinstance(st, ast.AnnAssign):
            if st.value is not None:
                self.bind(st.target, self.ev(st.value), st.value)
        elif isinstance(st, ast.AugAssign):
            self.ev(st.value)
        elif isinstance(st, ast.Expr):
            self.ev(st.value)
        elif isinstance(st, ast.Return):
            if st.value is not None:
                self.handed(self.ev(st.value))
        elif isinstance(st, (ast.For, ast.AsyncFor)):
            it = self.ev(st.iter)
            self.consume(st.iter, it)
            self.loop += 1
            self.run(st.body)
            self.loop -= 1
            self.run(st.orelse)
        elif isinstance(st, ast.While):
            self.ev(st.test)
            self.loop += 1
            self.run(st.body)
            self.loop -= 1
            self.run(st.orelse)
        elif isinstance(st, ast.If):
            self.ev(st.test)
            self.cond += 1
            self.run(st.body)
            self.run(st.orelse)
            self.cond -= 1
        elif isinstance(st, (ast.With, ast.AsyncWith)):
            for item in st.items:
                self.ev(item.context_expr)
            self.run(st.body)
        elif isinstance(st, ast.Try) or type(st).__name__ == "TryStar":
            self.run(st.body)
            for h in st.handlers:
                self.run(h.body)
            self.run(st.orelse)
            self.run(st.finalbody)
        elif isinstance(st, ast.Match):
            self.ev(st.subject)
            self.cond += 1
            for c in st.cases:
                self.run(c.body)
            self.cond -= 1
        else:
            for node in ast.iter_child_nodes(st):
                if isinstance(node, ast.expr):
                    self.ev(node)

    def bind(self, target: ast.AST, v, value_node) -> None:
        if isinstance(target, ast.Name):
            old = self.env.get(target.id)
            if isinstance(v, Query) and self.cond and isinstance(old, Query) and old.root is v.root and v is not old:
                # `query = query.where(...)` under a condition: what it adds may or may not be there
                v = self._optional(old, v, value_node)
            self.env[target.id] = v
        elif isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:
                self.bind(t, None, None)
        else:
            self.handed(v)          # stored on an object or in a container: runs elsewhere

    def _optional(self, old: Query, new: Query, node) -> Query:
        out = new.copy()
        for key in ("where", "order", "joins", "group", "having"):
            a, b = getattr(old, key), getattr(new, key)
            if len(b) > len(a):
                added = b[len(a):]
                if key == "where":
                    setattr(out, key, a + [marker("optional: " + " AND ".join(added).replace("«", "").replace("»", ""))])
                else:
                    setattr(out, key, list(a))
                    out.notes.append(f"{key} added on some run-time condition: " + ", ".join(added))
        if new.limit != old.limit and new.limit is not None:
            out.notes.append("limit set on some run-time condition")
        out.conf = max(out.conf, 1)
        out.notes.append("part of the query is added only on some run-time condition")
        return out

    # values
    def ev(self, node: ast.AST | None):
        if node is None:
            return None
        if isinstance(node, ast.Name):
            if node.id in self.env:
                return self.env[node.id]
            if node.id == "cls" and self.cls is not None:
                m = self.pw.index.model_of(self.cls)
                if m is not None:
                    return MRef(m)
            return self.global_name(node.id)
        if isinstance(node, ast.Attribute):
            base = self.ev(node.value)
            if isinstance(base, MRef):
                col = base.model.col(node.attr)
                if col is not None:
                    return FRef(f"{q(base.model.table)}.{q(col)}", base.model)
                return None
            if base is None and isinstance(node.value, ast.Name) and node.value.id not in self.env:
                got = self.global_name(dotted(node) or "")
                if got is not None:
                    return got
            return None
        if isinstance(node, ast.Call):
            return self.ev_call(node)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            vals = [self.ev(e) for e in node.elts]
            for e, v in zip(node.elts, vals):
                if isinstance(v, Query):
                    self.handed(v)
            return None
        if isinstance(node, ast.Subscript):
            base = self.ev(node.value)
            self.ev(node.slice)
            if isinstance(base, Query) and base.kind == "select":
                ok, idx = const(node.slice)
                qq = base.copy()
                if ok and isinstance(idx, int):
                    qq.limit, qq.offset = "1", str(idx) if idx else qq.offset
                self.emit_query(node, qq, "select")
            if isinstance(base, MRef):            # Model[pk]
                self.by_pk(node, base.model, node.slice, "get")
            return None
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for g in node.generators:
                it = self.ev(g.iter)
                self.consume(g.iter, it)
            self.loop += 1
            for child in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                self.ev(child)
            self.loop -= 1
            return None
        if isinstance(node, ast.Await):
            return self.ev(node.value)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                v = self.ev(child)
                if isinstance(v, Query) and not isinstance(node, (ast.BoolOp, ast.IfExp)):
                    self.handed(v)
        return None

    def global_name(self, name: str):
        if not name:
            return None
        cls = self.pw.project.resolve_class(self.mod, name)
        m = self.pw.index.model_of(cls)
        return MRef(m) if m is not None else None

    def consume(self, node: ast.AST, v) -> None:
        if isinstance(v, Query) and v.kind == "select":
            self.emit_query(node, v, "select")

    def handed(self, v) -> None:
        if isinstance(v, Query) and not v.root["emitted"]:
            v.root["handed"] = v

    # calls
    def _filter_helper(self, call: ast.Call) -> Query | None:
        """Follow a local filter builder to the caller's terminal operation, never execute it."""
        if not call.args or not isinstance(call.args[0], ast.Name):
            return None
        query = self.env.get(call.args[0].id)
        if not isinstance(query, Query) or query.kind != "select":
            return None
        fn = call.func
        if isinstance(fn, ast.Name) and fn.id not in self.env:
            helper = self.mod.funcs.get(fn.id)
            index = 0
        elif isinstance(fn, ast.Attribute) and dotted(fn.value) == "self" and self.cls:
            helper = self.cls.methods.get(fn.attr)
            index = 1
        else:
            return None
        if not isinstance(helper, ast.FunctionDef) or helper.decorator_list:
            return None
        params = helper.args.posonlyargs + helper.args.args
        if len(params) <= index:
            return None
        name = params[index].arg
        last = helper.body[-1]
        if not isinstance(last, ast.Return) or not isinstance(last.value, ast.Name) or last.value.id != name:
            return None

        # Only replay direct rebindings of the same query. A helper can also normalize its
        # scalar inputs. Ignore those statements but reject any other use of the builder.
        steps = []
        for stmt in helper.body[:-1]:
            if any(isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) for n in ast.walk(stmt)):
                return None
            conditional = isinstance(stmt, ast.If)
            if conditional and (stmt.orelse or any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(stmt.test))):
                return None
            for st in stmt.body if conditional else [stmt]:
                refs = [n for n in ast.walk(st) if isinstance(n, ast.Name) and n.id == name]
                if not refs:
                    continue
                match st:
                    case ast.Assign(targets=[ast.Name(id=target)], value=ast.Call(func=ast.Attribute(
                            value=ast.Name(id=receiver), attr="where" | "filter")) as step
                    ) if len(refs) == 2 and target == receiver == name:
                        steps.append((step, conditional))
                    case _:
                        return None
        if not steps:
            return None
        child = Walker(self.pw, self.mod, self.cls, helper.name)
        for step, optional in steps:
            updated = child.query_call(step, query, step.func.attr)
            query = child._optional(query, updated, step) if optional else updated
        return query

    def ev_call(self, call: ast.Call):
        fn = call.func
        if isinstance(fn, ast.Name) and fn.id in CONSUMERS and call.args:
            v = self.ev(call.args[0])
            for a in call.args[1:]:
                self.ev(a)
            if fn.id == "next" and isinstance(v, Query):
                qq = v.copy()
                qq.limit = qq.limit or None
                self.emit_query(call, qq, "select")
            else:
                self.consume(call.args[0], v)
            return None
        if isinstance(fn, ast.Attribute):
            method = fn.attr
            recv = self.ev(fn.value)
            if isinstance(recv, MRef):
                return self.model_call(call, recv.model, method)
            if isinstance(recv, Query):
                return self.query_call(call, recv, method)
            if isinstance(recv, FRef):
                # a field method that makes another expression (JSONField.update, .concat, .bin_and ...): its SQL is
                # not written here; the caller shows the source as a run-time part
                self.args(call)
                return None
            if method == "execute_sql":
                self.args(call)
                return None
        else:
            self.ev(fn)
        filtered = self._filter_helper(call)
        if filtered is not None:
            self.args(call)
            return filtered
        self.args(call, hand=True)
        return None

    def args(self, call: ast.Call, hand: bool = False) -> None:
        for a in call.args:
            v = self.ev(a.value if isinstance(a, ast.Starred) else a)
            if hand:
                self.handed(v)
        for k in call.keywords:
            v = self.ev(k.value)
            if hand:
                self.handed(v)

    def seen(self, call: ast.Call, ok: bool, reason: str = "") -> None:
        st = self.pw.stats
        if id(call) in self.pw.counted:
            return
        self.pw.counted.add(id(call))
        st.seen += 1
        if ok:
            st.translated += 1
        else:
            st.miss(reason, f"{self.mod.rel}:{call.lineno}")

    def model_call(self, call: ast.Call, m: PModel, method: str):
        if method == "select":
            qq = Query(m, "select", call)
            qq.cols = self.columns(call.args, m) if call.args else None
            self.roots.append(qq.root)
            self.pw.track(self, call, qq)
            return qq
        if method in ("update",):
            qq = Query(m, "update", call)
            qq.sets = self.sets(call, m)
            self.roots.append(qq.root)
            self.pw.track(self, call, qq)
            return qq
        if method == "delete":
            qq = Query(m, "delete", call)
            self.roots.append(qq.root)
            self.pw.track(self, call, qq)
            return qq
        if method in ("insert", "replace", "insert_many", "replace_many", "insert_from"):
            qq = Query(m, "insert", call)
            self.insert_values(call, m, qq, many=method.endswith("_many"))
            if method.startswith("replace"):
                qq.conflict = "replace"
            self.roots.append(qq.root)
            self.pw.track(self, call, qq)
            return qq
        if method in ("get", "get_or_none"):
            qq = Query(m, "select", call)
            qq.where = [self.pred(a, m) for a in call.args] + [self.kw_pred(k, m) for k in call.keywords if k.arg]
            qq.limit = "1"
            self.emit_query(call, qq, "get", count=True)
            return None
        if method in ("get_by_id", "get_or_none_by_id"):
            self.by_pk(call, m, call.args[0] if call.args else None, "get")
            return None
        if method == "delete_by_id":
            self.by_pk(call, m, call.args[0] if call.args else None, "delete")
            return None
        if method == "set_by_id":
            qq = Query(m, "update", call)
            qq.sets = self.sets(ast.Call(func=call.func, args=call.args[1:2], keywords=[]), m)
            qq.where = [self.pk_pred(m, call.args[0] if call.args else None)]
            self.emit_query(call, qq, "update", count=True)
            return None
        if method == "create":
            qq = Query(m, "insert", call)
            self.insert_values(call, m, qq, many=False)
            self.emit_query(call, qq, "insert", count=True)
            return None
        if method == "get_or_create":
            look = [k for k in call.keywords if k.arg and k.arg != "defaults"]
            sel = Query(m, "select", call)
            sel.where = [self.kw_pred(k, m) for k in look]
            sel.limit = "1"
            self.emit_query(call, sel, "get", count=True)
            ins = Query(m, "insert", call)
            defaults = kwarg(call, "defaults")
            ins.ins_cols = [m.col(k.arg) or k.arg for k in look]
            ins.ins_vals = [self.value(k.value) for k in look]
            if defaults is not None:
                ins.notes.append("plus the columns of `defaults`: " + src(defaults))
                ins.conf = 1
            self.emit_query(call, ins, "insert")
            return None
        if method in ("bulk_create", "bulk_update"):
            self.args(call)
            if method == "bulk_create":
                qq = Query(m, "insert", call)
                cols = [f for f in m.fields.values() if not (f.pk and f.type in ("INTEGER", "BIGINT") and len(m.pk) == 1)]
                qq.ins_cols = [f.column for f in cols]
                qq.ins_vals = [marker(f"{src(call.args[0]) if call.args else 'objects'} .{f.name}") for f in cols]
                qq.notes.append("one multi-row INSERT per batch")
            else:
                qq = Query(m, "update", call)
                fields = kwarg(call, "fields") or (call.args[1] if len(call.args) > 1 else None)
                names = [x for x in (self.field_name(e, m) for e in getattr(fields, "elts", [])) if x]
                if not names:
                    self.seen(call, False, "bulk_update with fields not known here")
                    return None
                qq.sets = [(c, "CASE " + marker("id -> value of each object") + " END") for c in names]
                qq.where = [f"{q(m.table)}.{q(m.pk[0] if m.pk else 'id')} IN (" + marker(src(call.args[0]) if call.args else "objects") + ")"]
                qq.conf = 1
            self.emit_query(call, qq, qq.kind if qq.kind != "insert" else "insert", count=True)
            return None
        if method == "raw":
            sql = str_const(call.args[0]) if call.args else None
            self.args(call)
            if sql is None:
                self.seen(call, False, "raw() SQL text not a literal here")
                return None
            self.pw.emit_raw(self, call, m, sql)
            self.seen(call, True)
            return None
        if method in ("truncate_table",):
            self.pw.emit_raw(self, call, m, f"DELETE FROM {q(m.table)}", operation="delete")
            self.seen(call, True)
            return None
        if method in ("create_table", "drop_table", "bind", "bind_ctx", "alias", "table_exists", "add_index", "index"):
            self.args(call)
            return None
        self.args(call)
        return None

    def by_pk(self, node, m: PModel, key: ast.AST | None, op: str) -> None:
        qq = Query(m, "select" if op == "get" else "delete", node)
        qq.where = [self.pk_pred(m, key)]
        if op == "get":
            qq.limit = "1"
        self.emit_query(node, qq, op, count=True)

    def pk_pred(self, m: PModel, key: ast.AST | None) -> str:
        pk = m.pk[0] if len(m.pk) == 1 else None
        if pk is None:
            return marker("primary key = " + (src(key) if key is not None else "?"))
        return f"{q(m.table)}.{q(pk)} = {self.value(key) if key is not None else marker('id')}"

    def query_call(self, call: ast.Call, qq: Query, method: str):
        m = qq.model
        if method in ("where", "filter", "orwhere"):
            n = qq.copy()
            preds = [self.pred(a, n.ctx) for a in call.args]
            if method == "filter":
                preds += [self.kw_pred(k, n.ctx) for k in call.keywords if k.arg]
            if method == "orwhere" and n.where:
                n.where = ["(" + " AND ".join(n.where) + ") OR (" + " AND ".join(preds) + ")"]
            else:
                n.where.extend(preds)
            return n
        if method in ("join", "left_outer_join", "join_from"):
            n = qq.copy()
            args = call.args[1:] if method == "join_from" else call.args
            target = self.ev(args[0]) if args else None
            on = kwarg(call, "on") or (args[2] if len(args) > 2 else None)
            jt = kwarg(call, "join_type") or (args[1] if len(args) > 1 else None)
            kind = "LEFT OUTER JOIN" if method == "left_outer_join" or (jt is not None and "LEFT" in src(jt).upper()) else "INNER JOIN"
            if not isinstance(target, MRef):
                n.joins.append(f"{kind} {marker(src(args[0]) if args else 'join')} ON {marker('join condition')}")
                n.conf = max(n.conf, 1)
                return n
            t = target.model
            cond = self.pred(on, n.ctx) if on is not None else self.join_on(n.ctx, t)
            n.joins.append(f"{kind} {q(t.table)} ON {cond}")
            n.ctx = t
            return n
        if method == "switch":
            n = qq.copy()
            target = self.ev(call.args[0]) if call.args else None
            n.ctx = target.model if isinstance(target, MRef) else m
            return n
        if method in ("order_by", "order_by_extend"):
            n = qq.copy()
            items = [self.order_item(a, n.ctx) for a in call.args]
            n.order = (n.order if method == "order_by_extend" else []) + items
            return n
        if method == "limit":
            n = qq.copy()
            n.limit = self.value(call.args[0]) if call.args else None
            if n.limit == "NULL":
                n.limit = None
            return n
        if method == "offset":
            n = qq.copy()
            n.offset = self.value(call.args[0]) if call.args else None
            return n
        if method == "paginate":
            n = qq.copy()
            page = call.args[0] if call.args else None
            by = call.args[1] if len(call.args) > 1 else kwarg(call, "paginate_by")
            okp, pv = const(page)
            okb, bv = const(by) if by is not None else (True, 20)
            n.limit = str(bv) if okb else self.value(by)
            if okp and okb and isinstance(pv, int) and isinstance(bv, int):
                n.offset = str(max(pv - 1, 0) * bv)
            else:
                n.offset = marker(f"({src(page) if page is not None else 'page'} - 1) * {src(by) if by is not None else 20}")
            return n
        if method == "distinct":
            n = qq.copy()
            n.distinct = True
            return n
        if method == "group_by":
            n = qq.copy()
            n.group = [self.expr(a, n.ctx) for a in call.args]
            return n
        if method == "having":
            n = qq.copy()
            n.having.extend(self.pred(a, n.ctx) for a in call.args)
            return n
        if method in ("select", "select_extend", "columns"):
            n = qq.copy()
            cols = self.columns(call.args, n.model)
            n.cols = (n.cols or [] if method == "select_extend" else []) + cols
            return n
        if method in ("on_conflict_replace",):
            n = qq.copy()
            n.conflict = "replace"
            return n
        if method in ("on_conflict_ignore",):
            n = qq.copy()
            n.conflict = "ignore"
            return n
        if method == "on_conflict":
            n = qq.copy()
            action = str_const(kwarg(call, "action")) or (str_const(call.args[0]) if call.args else None)
            if action and action.upper() in ("REPLACE", "IGNORE"):
                n.conflict = action.lower()
                return n
            target = kwarg(call, "conflict_target")
            cols = [self.field_name(e, m) for e in getattr(target, "elts", [])]
            preserve = kwarg(call, "preserve")
            update = kwarg(call, "update")
            sets = []
            for e in getattr(preserve, "elts", []) if preserve is not None else []:
                c = self.field_name(e, m)
                sets.append(f"{q(c)} = EXCLUDED.{q(c)}" if c else marker(src(e)))
            if isinstance(update, ast.Dict):
                for k, v in zip(update.keys, update.values):
                    c = self.field_name(k, m) if k is not None else None
                    sets.append(f"{q(c)} = {self.expr(v, m)}" if c else marker(src(k) if k is not None else "**"))
            elif update is not None:
                sets.append(marker(src(update)))
            tgt = "(" + ", ".join(q(c) for c in cols if c) + ")" if cols and all(cols) else ""
            n.conflict = f"ON CONFLICT {tgt} " + ("DO UPDATE SET " + ", ".join(sets) if sets else "DO NOTHING")
            n.conflict = re.sub(r"\s+", " ", n.conflict)
            return n
        if method in PASS:
            self.args(call)
            return qq
        if method in ("execute",):
            self.args(call)
            self.emit_query(call, qq, {"select": "select", "update": "update", "delete": "delete", "insert": "insert"}[qq.kind])
            return None
        if method in ("get", "first", "peek", "scalar", "get_or_none"):
            n = qq.copy()
            if method in ("scalar", "peek"):
                pass            # peewee reads the first row of the result; it adds no LIMIT
            elif method == "first" and call.args:
                n.limit = self.value(call.args[0])
            else:
                n.limit = "1"
            self.emit_query(call, n, "get" if method in ("get", "get_or_none") else method)
            return None
        if method == "count":
            clear = call.args[0] if call.args else kwarg(call, "clear_limit")
            if isinstance(clear, ast.Constant) and clear.value is True:
                qq = qq.copy()
                qq.limit = qq.offset = None
            self.emit_query(call, qq, "count")
            return None
        if method == "exists":
            self.emit_query(call, qq, "exists")
            return None
        if method in ("__iter__", "iterator"):
            return qq
        self.args(call)
        return qq

    # SQL pieces
    def columns(self, args: list, m: PModel) -> list[str]:
        out = []
        for a in args:
            if isinstance(a, ast.Starred):
                items = self.local_list(a.value)
                if items is None:
                    out.append(marker("*" + src(a.value)))
                else:
                    out.extend(self.columns(items, m))
                continue
            v = self.ev(a)
            if isinstance(v, MRef):
                out.extend(f"{q(v.model.table)}.{q(c)}" for c in v.model.columns())
            else:
                out.append(self.expr(a, m))
        return out

    def local_list(self, node: ast.AST):
        """The elements of a list or tuple bound to a local name with a literal (no later appends followed)."""
        if isinstance(node, (ast.List, ast.Tuple)):
            return list(node.elts)
        if isinstance(node, ast.Name):
            v = self.pw.literal_lists.get((id(self), node.id))
            return v
        return None

    def field_name(self, node: ast.AST, m: PModel) -> str | None:
        s = str_const(node)
        if s is not None:
            return m.col(s) or s
        v = self.ev(node)
        if isinstance(v, FRef) and v.model is not None:
            return v.sql.rsplit(".", 1)[-1].strip('"')
        return None

    def sets(self, call: ast.Call, m: PModel) -> list[tuple[str, str]]:
        out = []
        for a in call.args:
            if isinstance(a, ast.Dict):
                for k, v in zip(a.keys, a.values):
                    c = self.field_name(k, m) if k is not None else None
                    out.append((c, self.expr(v, m)) if c else (marker(src(k) if k is not None else "**"), marker(src(v))))
            else:
                out.append((marker(src(a)), marker(src(a) + " values")))
        for k in call.keywords:
            if k.arg is None:
                out.append((marker("**" + src(k.value)), marker("**" + src(k.value) + " values")))
            else:
                out.append((m.col(k.arg) or k.arg, self.expr(k.value, m)))
        return out

    def insert_values(self, call: ast.Call, m: PModel, qq: Query, many: bool) -> None:
        rows = call.args[0] if call.args else kwarg(call, "rows") or kwarg(call, "__data")
        fields = kwarg(call, "fields") or (call.args[1] if many and len(call.args) > 1 else None)
        if not many:
            if isinstance(rows, ast.Dict):
                for k, v in zip(rows.keys, rows.values):
                    c = self.field_name(k, m) if k is not None else None
                    qq.ins_cols.append(c or marker(src(k) if k is not None else "**"))
                    qq.ins_vals.append(self.value(v))
            elif rows is not None:
                qq.ins_cols.append(marker("columns of " + src(rows)))
                qq.ins_vals.append(marker(src(rows)))
                qq.conf = 2
            for k in call.keywords:
                if k.arg is None:
                    qq.ins_cols.append(marker("columns of **" + src(k.value)))
                    qq.ins_vals.append(marker("**" + src(k.value)))
                    qq.conf = 2
                elif k.arg not in ("__data",):
                    qq.ins_cols.append(m.col(k.arg) or k.arg)
                    qq.ins_vals.append(self.value(k.value))
            return
        names = [self.field_name(e, m) for e in getattr(fields, "elts", [])] if fields is not None else []
        if names and all(names):
            qq.ins_cols = names
        elif isinstance(rows, (ast.List, ast.Tuple)) and rows.elts and isinstance(rows.elts[0], ast.Dict):
            qq.ins_cols = [self.field_name(k, m) or marker(src(k)) for k in rows.elts[0].keys if k is not None]
        else:
            qq.ins_cols = [f.column for f in m.fields.values() if not (f.pk and f.type in ("INTEGER", "BIGINT") and len(m.pk) == 1)]
            qq.notes.append("columns taken from the model: the rows may set fewer")
            qq.conf = max(qq.conf, 1)
        qq.ins_vals = [marker(f"{src(rows) if rows is not None else 'rows'} [{c}]") for c in qq.ins_cols]
        qq.notes.append("one multi-row INSERT for all the rows")
        self.ev(rows)

    def join_on(self, a: PModel, b: PModel) -> str:
        idx = self.pw.index
        for f in a.fields.values():
            if f.kind == "fk" and idx.target(a, f) is b and b.pk:
                return f"{q(a.table)}.{q(f.column)} = {q(b.table)}.{q(b.pk[0])}"
        for f in b.fields.values():
            if f.kind == "fk" and idx.target(b, f) is a and a.pk:
                return f"{q(b.table)}.{q(f.column)} = {q(a.table)}.{q(a.pk[0])}"
        return marker(f"join condition {a.name} -> {b.name}")

    def order_item(self, node: ast.AST, m: PModel) -> str:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("desc", "asc"):
            inner = self.expr(node.func.value, m)
            suffix = " DESC" if node.func.attr == "desc" else " ASC"
            ok, nulls = const(kwarg(node, "nulls"))
            if ok and isinstance(nulls, str):
                suffix += " NULLS " + nulls.upper()
            return inner + suffix
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return self.expr(node.operand, m) + " DESC"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
            return self.expr(node.operand, m) + " ASC"
        if isinstance(node, ast.Starred):
            return marker("*" + src(node.value))
        return self.expr(node, m)

    def kw_pred(self, k: ast.keyword, m: PModel) -> str:
        col = m.col(k.arg) if k.arg else None
        if col is None:
            return marker(f"{k.arg}={src(k.value)}")
        v = self.value(k.value)
        return f"{q(m.table)}.{q(col)} IS NULL" if v == "NULL" else f"{q(m.table)}.{q(col)} = {v}"

    def value(self, node: ast.AST | None) -> str:
        if node is None:
            return "NULL"
        ok, v = const(node)
        if ok and not isinstance(v, list):
            lit = sql_literal(v)
            if lit is not None:
                return lit
        got = self.ev(node)
        if isinstance(got, FRef):
            return got.sql
        if isinstance(got, Query):
            return "(" + self.render(got, "select") + ")"
        return marker(src(node))

    def in_list(self, node: ast.AST) -> str:
        ok, v = const(node)
        if ok and isinstance(v, list):
            lits = [sql_literal(x) for x in v]
            if all(x is not None for x in lits):
                return "(" + (", ".join(lits) or "NULL") + ")"
        got = self.ev(node)
        if isinstance(got, Query):
            return "(" + self.render(got, "select") + ")"
        return "(" + marker(src(node)) + ")"

    def expr(self, node: ast.AST | None, m: PModel) -> str:
        """A column-side expression (select list, SET value, order item, function argument)."""
        if node is None:
            return "NULL"
        ok, v = const(node)
        if ok and not isinstance(v, list):
            lit = sql_literal(v)
            if lit is not None:
                return lit
        if isinstance(node, ast.Call):
            fname = dotted(node.func) or ""
            if fname.startswith("fn.") or fname.startswith("peewee.fn."):
                name = fname.split(".")[-1]
                args = [self.expr(a, m) for a in node.args]
                return f"{name.upper()}({', '.join(args)})"
            if fname.split(".")[-1] in ("SQL",) and node.args and str_const(node.args[0]) is not None:
                return str_const(node.args[0])
            if fname.split(".")[-1] == "Case":
                return marker(src(node))
            if isinstance(node.func, ast.Attribute):
                meth = node.func.attr
                if meth == "alias" and node.args:
                    return f"{self.expr(node.func.value, m)} AS {q(str_const(node.args[0]) or 'x')}"
                if meth in ("desc", "asc"):
                    return self.order_item(node, m)
                if meth == "distinct":
                    return "DISTINCT " + self.expr(node.func.value, m)
                if meth == "cast" and node.args and str_const(node.args[0]):
                    return f"CAST({self.expr(node.func.value, m)} AS {str_const(node.args[0])})"
                if meth in ("in_", "not_in", "is_null", "contains", "startswith", "endswith", "between", "regexp", "iregexp",
                            "icontains", "istartswith", "iendswith"):
                    return self.pred(node, m)
                if meth == "over":
                    return marker(src(node))
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            sym = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}[type(node.op)]
            return f"({self.expr(node.left, m)} {sym} {self.expr(node.right, m)})"
        if isinstance(node, (ast.BinOp, ast.Compare, ast.UnaryOp)):
            return self.pred(node, m)
        if isinstance(node, ast.Subscript):
            base = self.ev(node.value)
            key = str_const(node.slice)
            if isinstance(base, FRef) and key is not None:
                path = "$." + key
                engine = self.pw.engine
                if engine == "sqlite":
                    return f"json_extract({base.sql}, '{path}')"
                if engine == "postgres":
                    return f"({base.sql} ->> '{key}')"
                if engine == "mysql":
                    return f"JSON_EXTRACT({base.sql}, '{path}')"
                return marker(src(node))
        got = self.ev(node)
        if isinstance(got, FRef):
            return got.sql
        if isinstance(got, MRef):
            return f"{q(got.model.table)}.*"
        if isinstance(got, Query):
            return "(" + self.render(got, "select") + ")"
        return marker(src(node))

    def pred(self, node: ast.AST | None, m: PModel) -> str:
        if node is None:
            return "TRUE"
        ok, v = const(node)
        if ok and isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left = self.expr(node.left, m)
            right = node.comparators[0]
            op = node.ops[0]
            if type(op) in OPS:
                rv = self.value(right)
                if rv == "NULL" and type(op) in (ast.Eq, ast.NotEq):
                    return f"{left} IS {'NOT ' if isinstance(op, ast.NotEq) else ''}NULL"
                return f"{left} {OPS[type(op)]} {rv}"
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.BitAnd):
                return f"({self.pred(node.left, m)} AND {self.pred(node.right, m)})"
            if isinstance(node.op, ast.BitOr):
                return f"({self.pred(node.left, m)} OR {self.pred(node.right, m)})"
            if isinstance(node.op, ast.LShift):
                return f"{self.expr(node.left, m)} IN {self.in_list(node.right)}"
            if isinstance(node.op, ast.RShift):
                rv = self.value(node.right)
                return f"{self.expr(node.left, m)} IS {rv}"
            if isinstance(node.op, ast.Mod):
                return f"{self.expr(node.left, m)} LIKE {self.value(node.right)}"
            if isinstance(node.op, ast.Pow):
                return f"{self.expr(node.left, m)} {'ILIKE' if self.pw.engine == 'postgres' else 'LIKE'} {self.value(node.right)}"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            return f"NOT ({self.pred(node.operand, m)})"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            meth = node.func.attr
            base = node.func.value
            arg = node.args[0] if node.args else None
            if meth in ("in_", "not_in"):
                return f"{self.expr(base, m)} {'NOT IN' if meth == 'not_in' else 'IN'} {self.in_list(arg)}"
            if meth == "is_null":
                okv, isnull = const(arg) if arg is not None else (True, True)
                if okv:
                    return f"{self.expr(base, m)} IS {'' if isnull else 'NOT '}NULL"
                return f"({self.expr(base, m)} IS NULL) = {self.value(arg)}"
            if meth in ("contains", "startswith", "endswith", "icontains", "istartswith", "iendswith"):
                s = str_const(arg)
                pat = {"contains": "%{}%", "startswith": "{}%", "endswith": "%{}"}[meth.lstrip("i") if meth.startswith("i") and meth != "in_" else meth]
                like = "ILIKE" if self.pw.engine == "postgres" and meth.startswith(("contains", "i")) else "LIKE"
                val = sql_literal(pat.format(s)) if s is not None else marker(pat.format(src(arg)))
                return f"{self.expr(base, m)} {like} {val}"
            if meth == "between" and len(node.args) == 2:
                return f"{self.expr(base, m)} BETWEEN {self.value(node.args[0])} AND {self.value(node.args[1])}"
            if meth in ("regexp", "iregexp"):
                return f"{self.expr(base, m)} REGEXP {self.value(arg)}"
        got = self.ev(node)
        if isinstance(got, FRef):
            return got.sql
        # a clause built elsewhere (a list reduced at run time, a helper's result): a run-time predicate
        return marker(src(node))

    # emission
    def render(self, qq: Query, op: str) -> str:
        m = qq.model
        t = q(m.table)
        where = (" WHERE " + " AND ".join(qq.where)) if qq.where else ""
        if qq.kind == "select":
            cols = qq.cols if qq.cols else [f"{t}.{q(c)}" for c in m.columns()]
            if op == "count" and not (qq.distinct or qq.group or qq.having):
                cols = ["1"]
            base = (f"SELECT {'DISTINCT ' if qq.distinct else ''}{', '.join(cols)} FROM {t}"
                    + ("".join(" " + j for j in qq.joins)) + where
                    + (" GROUP BY " + ", ".join(qq.group) if qq.group else "")
                    + (" HAVING " + " AND ".join(qq.having) if qq.having else ""))
            if op == "count":
                inner = base
                if qq.limit:
                    inner += f" LIMIT {qq.limit}" + (f" OFFSET {qq.offset}" if qq.offset else "")
                return f"SELECT COUNT(1) FROM ({inner}) AS _wrapped"
            if op == "exists":
                return (f"SELECT 1 FROM {t}" + "".join(" " + j for j in qq.joins) + where
                        + (" GROUP BY " + ", ".join(qq.group) if qq.group else "") + " LIMIT 1")
            return (base + (" ORDER BY " + ", ".join(qq.order) if qq.order else "")
                    + (f" LIMIT {qq.limit}" if qq.limit else "") + (f" OFFSET {qq.offset}" if qq.offset else ""))
        if qq.kind == "update":
            sets = ", ".join(f"{c if c.startswith('«') else q(c)} = {v}" for c, v in qq.sets) or marker("columns to set")
            return f"UPDATE {t} SET {sets}{where}"
        if qq.kind == "delete":
            return f"DELETE FROM {t}{where}"
        cols = ", ".join(c if c.startswith("«") else q(c) for c in qq.ins_cols)
        vals = ", ".join(qq.ins_vals)
        engine = self.pw.engine
        head = "INSERT"
        tail = ""
        if qq.conflict == "replace":
            head = "REPLACE" if engine == "mysql" else "INSERT OR REPLACE"
        elif qq.conflict == "ignore":
            if engine == "postgres":
                tail = " ON CONFLICT DO NOTHING"
            else:
                head = "INSERT IGNORE" if engine == "mysql" else "INSERT OR IGNORE"
        elif qq.conflict:
            tail = " " + qq.conflict
        if not qq.ins_cols:
            return f"{head} INTO {t} DEFAULT VALUES{tail}"
        return f"{head} INTO {t} ({cols}) VALUES ({vals}){tail}"

    def emit_query(self, node: ast.AST, qq: Query, op: str, count: bool = False) -> None:
        if qq.root.get("emitted") and op == "select" and not count and qq.root.get("emitted_select"):
            return
        qq.root["emitted"] = True
        if op == "select":
            qq.root["emitted_select"] = True
        sql = self.render(qq, op)
        notes = list(qq.notes)
        if self.cond:
            notes.append("runs on some run-time condition")
        self.pw.emit(self, node, qq.model, sql, op, qq.conf, notes)
        if count and isinstance(node, ast.Call):
            self.seen(node, True)
        elif qq.root["node"] is not None and isinstance(qq.root["node"], ast.Call):
            self.seen(qq.root["node"], True)

    def finish(self) -> None:
        for root in self.roots:
            if root.get("emitted"):
                continue
            last = root.get("handed") or root.get("last")
            if last is None or last.kind != "select" or root.get("handed") is None:
                if last is not None and isinstance(root["node"], ast.Call):
                    self.seen(root["node"], False, "query built here; no place where it runs was found in the function"
                              if last.kind == "select" else f"{last.kind} query built here; execute() not seen in the function")
                continue
            n = last.copy()
            n.notes.append("query handed to other code, which runs it")
            n.conf = max(n.conf, 1)
            self.emit_query(root["node"], n, "select")


class Peewee:
    def __init__(self, root: Path, project: Project):
        self.root, self.project = root, project
        self.index = Index(project)
        self.stats = Stats(LIBRARY)
        self.out = Emitter(self.stats)
        self.counted: set[int] = set()
        self.literal_lists: dict = {}
        self.engine = self.index.engine

    def track(self, w: Walker, call: ast.Call, qq: Query) -> None:
        qq.root["last"] = qq

    def emit(self, w: Walker, node: ast.AST, m: PModel, sql: str, op: str, conf: int, notes: list[str]) -> None:
        if self.out.emit(w.mod, node, w.symbol, sql, sink=_sink(node), in_loop=w.loop > 0, model=m.label, operation=op,
                         confidence=CONF[min(conf, 2)], notes="; ".join(dict.fromkeys(notes)), engine=self.engine):
            site = self.out.sites[-1]
            site.orm["mechanism"] = "orm_api_in_loop" if w.loop > 0 else "orm_api"

    def emit_raw(self, w: Walker, node: ast.AST, m: PModel, sql: str, operation: str = "") -> None:
        op = operation or (sql.strip().split(None, 1)[0].lower() if sql.strip() else "raw")
        if self.out.emit(w.mod, node, w.symbol, sql, sink=_sink(node), in_loop=w.loop > 0, model=m.label, operation=op,
                         confidence="high", notes="raw SQL of the model", engine=self.engine):
            self.out.sites[-1].orm["mechanism"] = "orm_raw_fragment"

    def run(self) -> None:
        if not self.index.models:
            return
        names = re.compile(r"\b(?:" + "|".join(sorted({re.escape(m.name) for m in self.index.models.values()})) + r"|cls)\b")
        for mod in self.project.mods.values():
            if not names.search(mod.text):
                continue
            self.scope(mod, None, mod.tree.body, "", None)

    def scope(self, mod: Mod, cls: Cls | None, body: list, symbol: str, env: dict | None) -> None:
        w = Walker(self, mod, cls, symbol, env)
        self._lists(w, body)
        try:
            w.run(body)
        except RecursionError:
            self.stats.miss("internal: expression too deep", f"{mod.rel}:{getattr(body[0], 'lineno', 1) if body else 1}")
        except Exception as e:      # one function we cannot read must never stop discovery
            if os.environ.get("CODECOP_ORM_DEBUG"):
                raise
            self.stats.miss(f"internal error ({type(e).__name__})", f"{mod.rel}:{getattr(body[0], 'lineno', 1) if body else 1}")
        for st in w.nested:
            sym = (symbol + "." if symbol else "") + st.name
            if isinstance(st, ast.ClassDef):
                inner = (cls.inner.get(st.name) if cls is not None else mod.classes.get(st.name))
                self.scope(mod, inner, st.body, sym, None)
            else:
                # a function sees the names of the scope it is defined in (closures: a query built outside, run inside)
                closure = {k: v for k, v in w.env.items() if isinstance(v, (MRef, Query))} if symbol else None
                self.scope(mod, cls, st.body, sym, closure)
        try:
            w.finish()
        except Exception:
            if os.environ.get("CODECOP_ORM_DEBUG"):
                raise

    def _lists(self, w: Walker, body: list) -> None:
        """Lists and tuples of column expressions bound once in the scope (`columns = [Event.id, Event.label]`)."""
        counts: dict[str, int] = {}
        values: dict[str, ast.AST] = {}
        for st in _flat(body):
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        counts[t.id] = counts.get(t.id, 0) + 1
                        values[t.id] = st.value
            elif isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name):
                counts[st.target.id] = counts.get(st.target.id, 0) + 2
            elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute) \
                    and isinstance(st.value.func.value, ast.Name) and st.value.func.attr in ("append", "extend", "insert"):
                counts[st.value.func.value.id] = counts.get(st.value.func.value.id, 0) + 2
        for name, n in counts.items():
            v = values.get(name)
            if n == 1 and isinstance(v, (ast.List, ast.Tuple)) and not any(isinstance(e, ast.Starred) for e in v.elts):
                self.literal_lists[(id(w), name)] = list(v.elts)


def _flat(body: list):
    stack = list(reversed(body))
    while stack:
        st = stack.pop()
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield st
        for name in ("body", "orelse", "finalbody"):
            sub = getattr(st, name, None)
            if isinstance(sub, list):
                stack.extend(reversed(sub))
        for h in getattr(st, "handlers", ()):
            stack.extend(reversed(h.body))


def _sink(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return " ".join(src(node.func).split())
    return src(node)


def run(root: Path, project: Project):
    pw = Peewee(root, project)
    if not pw.index.models:
        return [], pw.stats, []
    pw.run()
    pw.stats.extra["models"] = len(pw.index.models)
    if pw.engine:
        pw.stats.extra["engine"] = pw.engine
    return pw.out.sites, pw.stats, pw.index.tables()
