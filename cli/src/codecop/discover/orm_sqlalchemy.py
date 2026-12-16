"""SQLAlchemy (Core and ORM, 1.x and 2.0 styles) as SQL sites and table definitions.

Tables come from declarative models (`__tablename__`, `Column` / `mapped_column`, `Mapped[...]` annotations,
`__table_args__`, also under `@declared_attr` and through module-level names), from `Table(...)` objects, from SQLModel
classes, and from Alembic migrations (`op.create_table` / `add_column` / `create_index` / `create_unique_constraint`).
Statements are followed as values through a function: `select(...)`, `session.query(...)`, `insert/update/delete(...)`
and the calls chained on them. A site is emitted where the statement is sent (`session.execute/scalars/scalar`, a
Query's `all/first/one/count/...`, iteration), one more per eager-load relation (`selectinload`, `subqueryload`), and
for lazy relationship access on the rows of a loop. Anything decided at run time is a «run-time part»; what cannot be
decided is counted, not guessed.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from .orm_django_models import OrmTable
from .orm_django_sql import CONF, HIGH, LOW, MEDIUM, Op
from .orm_sa_bound import Bound
from .orm_sa_columns import column_factory, expand_columns
from .orm_sa_callbacks import predicates
from .orm_py import SETTINGS, Cls, Emitter, Mod, Project, Stats, const, dotted, kwarg, marker, sql_literal, src, str_const, unmark

COLUMN_CALLS = {"Column", "mapped_column", "Field", "column_property", "deferred"}
REL_CALLS = {"relationship", "Relationship", "relation"}
EXEC = {"execute", "exec_driver_sql", "scalars", "scalar", "exec", "stream", "stream_scalars", "run_sync"}
RESULT = {"all", "first", "one", "one_or_none", "scalar", "scalars", "scalar_one", "scalar_one_or_none", "fetchall", "fetchone",
          "fetchmany", "unique", "mappings", "partitions", "tuples", "yield_per"}
SEL_METHODS = {"where", "filter", "filter_by", "join", "outerjoin", "join_from", "outerjoin_from", "select_from", "order_by", "group_by",
               "having", "limit", "offset", "distinct", "options", "with_for_update", "execution_options", "with_only_columns",
               "add_columns", "correlate", "correlate_except", "slice", "params", "with_entities", "union", "union_all", "intersect",
               "except_", "prefix_with", "suffix_with", "with_hint", "enable_eagerloads", "populate_existing", "autoflush",
               "with_loader_criteria", "column", "reduce_columns", "set_label_style", "where_all", "returning", "values",
               "on_conflict_do_update", "on_conflict_do_nothing", "on_duplicate_key_update", "from_select", "with_session",
               "with_parent", "only_return_tuples", "with_labels", "apply_labels", "isouter", "filter_by_all"}
EAGER = {"joinedload", "selectinload", "subqueryload", "immediateload", "contains_eager"}
OTHER_LOADS = {"load_only", "defer", "undefer", "raiseload", "noload", "lazyload", "defaultload", "Load", "undefer_group",
               "with_expression", "selectin_polymorphic"}
TYPES = {"Integer": "INTEGER", "BigInteger": "BIGINT", "SmallInteger": "SMALLINT", "String": "VARCHAR", "Text": "TEXT",
         "Unicode": "VARCHAR", "Float": "FLOAT", "Numeric": "DECIMAL", "Date": "DATE", "DateTime": "TIMESTAMP", "Boolean": "BOOLEAN",
         "Time": "TIME", "JSON": "JSON", "JSONB": "JSONB", "Uuid": "UUID", "UUID": "UUID", "LargeBinary": "BYTEA"}


# notes of a Query the function hands on unevaluated: it runs where the caller or a template reads it (origins.py)
RETURNED = "Query returned to the caller, which may refine it before it runs"
HANDED_ON = "Query stored in a container: it runs where the container is read"

ANN_WRAPPERS = ("Mapped", "Optional", "Annotated", "WriteOnlyMapped", "DynamicMapped", "Required", "NotRequired", "Final")


def ann_type(node: ast.AST | None) -> str:
    """The Python type a column is annotated with, as the bench reads a column type when the column call names none
    (`id: Mapped[int] = mapped_column(primary_key=True)`, SQLModel `id: UUID = Field(...)`): the innermost name under
    Mapped / Optional / Annotated / `X | None`; `dict` for a mapping, `list` for a sequence; '' when none can be told."""
    for _ in range(6):
        if node is None:
            return ""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return ""
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [s for s in (node.left, node.right) if not (isinstance(s, ast.Constant) and s.value is None)]
            node = sides[0] if sides else None
            continue
        if isinstance(node, ast.Subscript):
            head = (dotted(node.value) or "").split(".")[-1]
            if head in ANN_WRAPPERS:
                inner = node.slice
                node = inner.elts[0] if isinstance(inner, ast.Tuple) and inner.elts else inner
                continue
            if head.lower() in ("dict", "mapping", "mutablemapping"):
                return "dict"
            if head.lower() in ("list", "sequence", "set", "frozenset", "tuple"):
                return "list"
            if head == "Literal":
                return "str"
            return head
        name = (dotted(node) or "").split(".")[-1]
        return name if name and name != "None" else ""
    return ""


def ann_target(node: ast.AST | None) -> str:
    """The class a relationship's annotation names when `relationship()` itself names none
    (`children: Mapped[list["Child"]] = relationship(back_populates="parent")`, SQLModel `team: Team | None = Relationship()`)."""
    for _ in range(8):
        if node is None:
            return ""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return ""
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [x for x in (node.left, node.right) if not (isinstance(x, ast.Constant) and x.value is None)]
            node = sides[0] if sides else None
            continue
        if isinstance(node, ast.Subscript):
            node = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) and node.slice.elts else node.slice
            continue
        return dotted(node) or ""
    return ""


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def _auto_tablename(fn: ast.AST, name: str) -> str | None:
    """The table name a base class derives from the class name (`@declared_attr def __tablename__(cls): return
    cls.__name__.lower()`): lower case, snake case when a regex or a *snake* helper is applied, with any constant
    prefix or suffix. None when the body is anything else."""
    rets = [st for st in ast.walk(fn) if isinstance(st, ast.Return)]
    if len(rets) != 1 or rets[0].value is None:
        return None

    def part(node) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            l, r = part(node.left), part(node.right)
            return l + r if l is not None and r is not None else None
        if isinstance(node, ast.JoinedStr):
            bits = [part(v.value if isinstance(v, ast.FormattedValue) else v) for v in node.values]
            return "".join(bits) if all(b is not None for b in bits) else None
        text = src(node)
        if "__name__" not in text:
            return None
        if isinstance(node, ast.Attribute) and node.attr == "__name__":
            return name
        if "snake" in text.lower() or "re.sub" in text:
            return _snake(name)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "lower" \
                and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "__name__":
            return name.lower()
        return None

    return part(rets[0].value)


# ---- metadata ---------------------------------------------------------------------------------------------------
class SACol:
    __slots__ = ("attr", "name", "pk", "fk", "index", "unique", "type")

    def __init__(self, attr: str, name: str, pk: bool = False, fk: str = "", index: bool = False, unique: bool = False, type: str = ""):
        self.attr, self.name, self.pk, self.fk, self.index, self.unique, self.type = attr, name, pk, fk, index, unique, type


class SARel:
    __slots__ = ("attr", "target", "secondary", "lazy", "uselist", "fk_hint", "owner", "line")

    def __init__(self, attr: str, target, secondary=None, lazy: str = "select", uselist=None, fk_hint: str = "", owner=None, line: int = 0):
        self.attr, self.target, self.secondary, self.lazy, self.uselist, self.fk_hint, self.owner, self.line = \
            attr, target, secondary, lazy, uselist, fk_hint, owner, line


class SATable:
    def __init__(self, name: str, where: str, cls: Cls | None = None):
        self.name, self.where, self.cls = name, where, cls
        self.cols: dict[str, SACol] = {}        # attribute name -> column
        self.rels: dict[str, SARel] = {}
        self.indexes: list[dict] = []
        self.synonyms: dict[str, str] = {}
        self.source = "model"
        self.complete_core = False

    def col(self, attr: str) -> SACol | None:
        c = self.cols.get(self.synonyms.get(attr, attr))
        if c is None:
            for x in self.cols.values():
                if x.name == attr:
                    return x
        return c

    def pks(self) -> list[SACol]:
        return [c for c in self.cols.values() if c.pk]

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other) -> bool:
        return self is other


def _model_priority(table: SATable) -> tuple:
    """A migration-local mapping may intentionally expose only the columns it backfills."""
    from .schema import _source_rank
    return (_source_rank(table.where), not _MIGRATION_PATH.search(table.where),
            table.cls is not None, len(table.cols))


class SAIndex:
    def __init__(self, project: Project):
        self.project = project
        self.by_cls: dict[int, SATable] = {}
        self.by_name: dict[str, SATable] = {}
        self.by_clsname: dict[str, list[SATable]] = {}
        self.table_vars: dict[tuple[str, str], SATable] = {}      # (module, variable) -> Table(...)
        self.core: dict[int, SATable] = {}     # declaration AST identity, including function-local tables
        self.alembic: dict[str, SATable] = {}
        self._column_refs = []
        self._build()

    # -- columns ----------------------------------------------------------------------------------------------
    @staticmethod
    def _call_name(node: ast.AST) -> str:
        return (dotted(node.func) or "").split(".")[-1] if isinstance(node, ast.Call) else ""

    def _column(self, attr: str, call: ast.Call | None, ann: ast.AST | None = None) -> SACol:
        name = attr
        c = SACol(attr, name)
        if call is None:
            c.type = ann_type(ann)
            return c
        inner = call
        if self._call_name(call) in ("deferred", "column_property") and call.args and isinstance(call.args[0], ast.Call):
            inner = call.args[0]
        if inner.args and str_const(inner.args[0]) and self._call_name(inner) != "Field":
            c.name = str_const(inner.args[0])
        if str_const(kwarg(inner, "name")):
            c.name = str_const(kwarg(inner, "name"))
        if str_const(kwarg(inner, "sa_column_kwargs")):
            pass
        for a in inner.args:
            nm = self._call_name(a)
            if nm == "ForeignKey" and a.args:
                c.fk = str_const(a.args[0]) or (dotted(a.args[0]) or "")
            elif not c.type:
                t = (dotted(a.func) if isinstance(a, ast.Call) else dotted(a)) or ""
                if t and t.split(".")[-1][:1].isupper() and not str_const(a):
                    c.type = t.split(".")[-1]
        if str_const(kwarg(inner, "foreign_key")):
            c.fk = str_const(kwarg(inner, "foreign_key"))
        sa_col = kwarg(inner, "sa_column")
        if isinstance(sa_col, ast.Call):
            sub = self._column(attr, sa_col)
            c.name, c.fk, c.type = sub.name, sub.fk or c.fk, sub.type or c.type
            c.pk, c.index, c.unique = sub.pk, sub.index, sub.unique
        for key in ("primary_key", "index", "unique"):
            ok, v = const(kwarg(inner, key))
            if ok and v:
                setattr(c, "pk" if key == "primary_key" else key, True)
        if not c.type:
            c.type = ann_type(ann)
        return c

    def _annotated(self, mod: Mod, node: ast.AST | None, depth: int = 0) -> tuple[list, ast.AST | None]:
        """The `mapped_column(...)` calls an annotation carries and the Python type under them:
        `Mapped[intpk]` with `intpk = Annotated[int, mapped_column(primary_key=True)]`, generic aliases
        (`PrimaryKey[UUID]`), nested ones and `X | None`."""
        if node is None or depth > 8:
            return [], node
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return [], None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [x for x in (node.left, node.right) if not (isinstance(x, ast.Constant) and x.value is None)]
            return self._annotated(mod, sides[0], depth + 1) if sides else ([], None)
        if isinstance(node, ast.Subscript):
            head = (dotted(node.value) or "").split(".")[-1]
            args = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
            if head == "Annotated" and args:
                calls, typ = self._annotated(mod, args[0], depth + 1)
                return calls + [a for a in args[1:] if isinstance(a, ast.Call) and self._call_name(a) in COLUMN_CALLS], typ
            if head in ANN_WRAPPERS:
                return self._annotated(mod, args[0], depth + 1)
            alias = self._alias(mod, dotted(node.value))
            if alias is not None:
                calls, typ = self._annotated(alias[0], alias[1], depth + 1)
                inner, inner_typ = self._annotated(mod, args[0], depth + 1)
                return inner + calls, inner_typ if inner_typ is not None else typ
            return [], node
        alias = self._alias(mod, dotted(node))
        if alias is not None:
            return self._annotated(alias[0], alias[1], depth + 1)
        return [], node

    def _alias(self, mod: Mod, name: str | None):
        got = self.project.resolve(mod, name) if name else None
        if got is not None and got[0] == "value" and isinstance(got[2], ast.Subscript) \
                and (dotted(got[2].value) or "").split(".")[-1] == "Annotated":
            return got[1], got[2]
        return None

    def _annotated_column(self, mod: Mod, attr: str, ann: ast.AST, base: SACol | None = None) -> SACol | None:
        """A column from what its annotation carries, merged over what `mapped_column()` on the line says."""
        if "Annotated" not in mod.text and not mod.imports:
            return base
        calls, typ = self._annotated(mod, ann)
        if not calls:
            return base
        out = base
        plain = ann_type(typ)       # the Python type: what a column has when no mapped_column() names an SQL type
        for call in reversed(calls):
            c = self._column(attr, call, typ)
            if out is None:
                out = c
                continue
            out.pk, out.index, out.unique = out.pk or c.pk, out.index or c.index, out.unique or c.unique
            out.fk = out.fk or c.fk
            if c.name != attr and out.name == attr:
                out.name = c.name
            if c.type and c.type != plain and (not out.type or out.type in (plain, ann_type(ann))):
                out.type = c.type
        return out

    def _relationship(self, attr: str, call: ast.Call, owner: SATable, cls: Cls | None, ann: ast.AST | None = None) -> SARel:
        target = kwarg(call, "argument") or (call.args[0] if call.args else None)
        if isinstance(target, ast.Lambda):
            target = target.body
        tname = str_const(target) or dotted(target) if target is not None else None
        if not tname and ann is not None:
            tname = ann_target(ann) or None
        sec = kwarg(call, "secondary") or kwarg(call, "link_model")
        fk = kwarg(call, "foreign_keys")
        hint = ""
        if fk is not None:
            el = fk.elts[0] if isinstance(fk, (ast.List, ast.Tuple)) and fk.elts else fk
            hint = (str_const(el) or dotted(el) or "").strip("[]").split(",")[0].split(".")[-1].strip()
        ok, ul = const(kwarg(call, "uselist"))
        lazy = str_const(kwarg(call, "lazy")) or "select"
        if ann is not None and re.search(r"\bWriteOnlyMapped\s*\[", ast.unparse(ann)):
            lazy = "write_only"
        if lazy == "write_only" and any(kwarg(call, k) is not None for k in ("primaryjoin", "order_by", "secondaryjoin")):
            # Such a collection needs more than the inferred foreign-key predicate.
            lazy = "write_only_custom"
        sk = kwarg(call, "sa_relationship_kwargs")
        if isinstance(sk, ast.Dict):
            for k, v in zip(sk.keys, sk.values):
                if str_const(k) == "lazy" and str_const(v):
                    lazy = str_const(v)
                elif str_const(k) == "foreign_keys" and not hint:
                    el = v.elts[0] if isinstance(v, (ast.List, ast.Tuple)) and v.elts else v
                    hint = (str_const(el) or dotted(el) or "").strip("[]").split(",")[0].split(".")[-1].strip()
        return SARel(attr, tname, str_const(sec) or dotted(sec) if sec is not None else None, lazy, ul if ok else None, hint, owner, call.lineno)

    def _from_class(self, cls: Cls) -> SATable | None:
        p = self.project
        if id(cls) in self.by_cls:
            return self.by_cls[id(cls)]
        mro = p.mro(cls)
        ext = [e.split(".")[-1] for e in p.external_bases(cls)]
        tname = None
        table_call = None
        for c in mro:
            if "__tablename__" in c.assigns:
                tname = str_const(c.assigns["__tablename__"])
                if tname is None:
                    d = dotted(c.assigns["__tablename__"])
                    got = p.resolve(c.mod, d) if d else None
                    tname = str_const(got[2]) if got is not None and got[0] == "value" else None
                break
            if "__table__" in c.assigns and isinstance(c.assigns["__table__"], ast.Call):
                table_call = c.assigns["__table__"]
                tname = str_const(table_call.args[0]) if table_call.args else None
                break
        is_sqlmodel = False
        auto = False
        if tname is None and table_call is None:
            for c in mro[1:]:
                if "__tablename__" in c.methods:
                    tname = _auto_tablename(c.methods["__tablename__"], cls.name)
                    auto = tname is not None
                    break
        if tname is None:
            # SQLModel `class Hero(SQLModel, table=True)`, Flask-SQLAlchemy `class User(db.Model)`: the class name
            for c in mro[:1]:
                ok, v = const(next((k.value for k in c.node.keywords if k.arg == "table"), None))
                if ok and v:
                    tname, is_sqlmodel = c.name.lower(), True
            if tname is None and "Model" in ext and any(dotted(b) in ("db.Model", "Model") for b in cls.base_exprs) \
                    and any("sqlalchemy" in (p.external(cls.mod, (dotted(b) or "").split(".")[0]) or "") or dotted(b) == "db.Model"
                            for b in cls.base_exprs) and "__abstract__" not in cls.assigns:
                tname = _snake(cls.name)
        if not tname:
            return None
        ok, abstract = const(cls.assigns.get("__abstract__"))
        if ok and abstract:
            return None
        existing = self.by_name.get(tname)
        if existing is not None and existing.cls is not None and existing.cls is not cls and cls in [x for x in p.mro(cls)] \
                and existing.cls in mro:
            # single-table inheritance: the subclass maps to the parent's table
            self.by_cls[id(cls)] = existing
            for c in mro:
                self._class_columns(existing, c, only_new=True)
            return existing
        t = SATable(tname, f"{cls.mod.rel}:{cls.node.lineno}", cls)
        self.by_cls[id(cls)] = t
        if table_call is not None:
            self._table_args(t, table_call.args[2:] if len(table_call.args) > 2 else table_call.args[1:], cls.mod)
        for c in reversed(mro):
            self._class_columns(t, c)
        if auto and not t.pks():
            del self.by_cls[id(cls)]        # a mixin or an intermediate base: no table of its own
            return None
        for c in mro:
            args = c.assigns.get("__table_args__")
            if args is not None:
                self._table_args(t, self._args_of(args, c.mod), c.mod, t)
                break
            fn = c.methods.get("__table_args__")       # `@declared_attr def __table_args__(cls): return (...)`
            if fn is not None:
                self._table_args(t, [a for r in ast.walk(fn) if isinstance(r, ast.Return) and r.value is not None
                                     for a in self._args_of(r.value, c.mod)], c.mod, t)
                break
        _ = is_sqlmodel
        return t

    def _class_columns(self, t: SATable, c: Cls, only_new: bool = False) -> None:
        for st in c.node.body:
            target = value = ann = None
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                target, value = st.targets[0].id, st.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                target, value, ann = st.target.id, st.value, st.annotation
            if target is None or target.startswith("__"):
                continue
            nm = self._call_name(value) if value is not None else ""
            if isinstance(value, ast.Call) and nm not in REL_CALLS and nm not in COLUMN_CALLS:
                factory = column_factory(self.project, c.mod, value)
                if factory is not None:
                    value, nm = factory, self._call_name(factory)
            if nm in REL_CALLS:
                t.rels[target] = self._relationship(target, value, t, c, ann)
            elif nm in COLUMN_CALLS:
                if only_new and target in t.cols:
                    continue
                col = self._column(target, value, ann)
                t.cols[target] = self._annotated_column(c.mod, target, ann, col) if ann is not None else col
                for arg in value.args:
                    if self._call_name(arg) == "ForeignKey" and arg.args and isinstance(arg.args[0], ast.Attribute):
                        self._column_refs.append((t.cols[target], c.mod, arg.args[0]))
            elif nm == "synonym" and value.args and str_const(value.args[0]):
                t.synonyms[target] = str_const(value.args[0])
            elif nm in ("association_proxy", "hybrid_property", "query_expression", "composite"):
                continue
            elif ann is not None and value is None or (ann is not None and nm == ""):
                a = src(ann)
                if a.startswith(("Mapped[", "orm.Mapped[", "so.Mapped[")):
                    inner = a[a.index("[") + 1:]
                    if inner.lstrip("'\"").startswith(("list[", "List[", "set[", "Set[")) or (
                            inner.split("[")[0].split("|")[0].strip(" '\"]")[:1].isupper()
                            and inner.split("[")[0].split("|")[0].strip(" '\"]") in self.by_clsname):
                        continue        # an annotated relationship without `relationship()`: no column
                    if target not in t.cols:
                        t.cols[target] = self._annotated_column(c.mod, target, ann) or SACol(target, target, type=ann_type(ann))
                elif c.node.keywords and any(k.arg == "table" for k in c.node.keywords) or (
                        "SQLModel" in [e.split(".")[-1] for e in self.project.external_bases(c)]):
                    if target not in t.cols and not a.startswith(("ClassVar", "list[", "List[", "Optional[\"", "Optional['")):
                        t.cols[target] = SACol(target, target, type=ann_type(ann))

    def _args_of(self, node: ast.AST, mod: Mod, depth: int = 0) -> list:
        """The items of a `__table_args__` value: a tuple or list, tuples joined by `+`, and names bound at module level
        (`uq = UniqueConstraint(...)`; `__table_args__ = (uq, {...})`) followed to their value."""
        if depth > 4:
            return []
        if isinstance(node, (ast.Tuple, ast.List)):
            return [a for e in node.elts for a in (self._args_of(e, mod, depth + 1) if isinstance(e, (ast.Name, ast.Attribute)) else [e])]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._args_of(node.left, mod, depth + 1) + self._args_of(node.right, mod, depth + 1)
        if isinstance(node, (ast.Name, ast.Attribute)):
            got = self.project.resolve(mod, dotted(node) or "")
            return self._args_of(got[2], got[1], depth + 1) if got is not None and got[0] == "value" else []
        return [node]

    def _table_args(self, t: SATable, args: list, mod: Mod, model: SATable | None = None) -> None:
        for a in args:
            nm = self._call_name(a)
            if nm == "Column" and a.args and str_const(a.args[0]):
                c = self._column(str_const(a.args[0]), a)
                t.cols[c.attr] = c
            elif nm in ("Index", "UniqueConstraint", "PrimaryKeyConstraint"):
                items = a.args[1:] if nm == "Index" else a.args
                cols = []
                for x in items:
                    s = str_const(x) or (dotted(x) or "").split(".")[-1]
                    col = t.col(s) if s else None
                    cols.append(col.name if col is not None else (s if str_const(x) else ""))
                cols = [c for c in cols if c]
                if not cols:
                    continue
                ok, uniq = const(kwarg(a, "unique"))
                name = (str_const(a.args[0]) if nm == "Index" and a.args else str_const(kwarg(a, "name"))) or ""
                entry = {"name": name, "columns": cols, "unique": nm != "Index" or bool(ok and uniq)}
                if nm == "PrimaryKeyConstraint":
                    entry["primary"] = True
                    for cn in cols:
                        col = t.col(cn)
                        if col is not None:
                            col.pk = True
                if any(k.arg and k.arg.endswith("_where") for k in a.keywords):
                    entry["partial"] = True
                t.indexes.append(entry)
            elif nm == "ForeignKeyConstraint" and len(a.args) >= 2:
                locs = a.args[0].elts if isinstance(a.args[0], (ast.Tuple, ast.List)) else [a.args[0]]
                rems = a.args[1].elts if isinstance(a.args[1], (ast.Tuple, ast.List)) else [a.args[1]]
                for l, r in zip(locs, rems):
                    ls = str_const(l) or (dotted(l) or "").split(".")[-1]
                    col = t.col(ls) if ls else None
                    rs = str_const(r) or ""
                    if col is not None and rs and not col.fk:
                        col.fk = rs

    def _build(self) -> None:
        p = self.project
        # A local Table belongs to its lexical scope. Index the declaration itself so a
        # returned table retains its columns without leaking a local binding to other functions.
        for mod in p.mods.values():
            if "Table" not in mod.text:
                continue
            for value in ast.walk(mod.tree):
                if not isinstance(value, ast.Call) or not value.args or not str_const(value.args[0]):
                    continue
                name = dotted(value.func) or ""
                ext = p.external(mod, name) or ""
                if not (ext.startswith(("sqlalchemy.", "sqlmodel.", "flask_sqlalchemy.")) and ext.endswith(".Table")
                        or (not ext and name in ("sa.Table", "db.Table", "sqlalchemy.Table"))):
                    continue
                t = SATable(str_const(value.args[0]), f"{mod.rel}:{value.lineno}")
                t.source = "table"
                declarations = expand_columns(p, mod, value.args[1:])
                self._table_args(t, declarations, mod)
                # Only fully explicit Core columns fix the arity of a compiled INSERT.
                t.complete_core = (bool(t.cols) and not value.keywords and bool(declarations)
                                   and not isinstance(declarations[0], ast.Starred)
                                   and len(t.cols) == len(declarations) - 1
                                   and all(self._call_name(a) == "Column" for a in declarations[1:]))
                self.core[id(value)] = t
            for var, value in mod.assigns.items():
                t = self.core.get(id(value))
                if t:
                    self.table_vars[(mod.rel, var)] = t
                    if t.name not in self.by_name or _model_priority(t) > _model_priority(self.by_name[t.name]):
                        self.by_name[t.name] = t
        for mod in p.mods.values():
            if "__tablename__" not in mod.text and "table=True" not in mod.text and "db.Model" not in mod.text and "__table__" not in mod.text:
                continue
            for cls in mod.classes.values():
                self.by_clsname.setdefault(cls.name, [])
        # two passes: classes by name first (annotated relationships look names up), then columns
        cands = []
        named = any("__tablename__" in c.methods for m in p.mods.values() if "__tablename__" in m.text for c in m.classes.values())
        for mod in p.mods.values():
            for cls in mod.classes.values():
                if cls.name in self.by_clsname or any(k.arg == "table" for k in cls.node.keywords) or "__tablename__" in cls.assigns:
                    cands.append(cls)
                elif named and any("__tablename__" in c.methods for c in p.mro(cls)[1:]):
                    self.by_clsname.setdefault(cls.name, [])
                    cands.append(cls)
        for cls in cands:
            t = self._from_class(cls)
            if t is not None:
                self.by_clsname.setdefault(cls.name, [])
                if t not in self.by_clsname[cls.name]:
                    self.by_clsname[cls.name].append(t)
                cur = self.by_name.get(t.name)
                if cur is None or _model_priority(t) > _model_priority(cur):
                    self.by_name[t.name] = t
        # classes that inherit a mapped class without a table of their own: same table
        for mod in p.mods.values():
            for cls in mod.classes.values():
                if id(cls) in self.by_cls:
                    continue
                for base in p.mro(cls)[1:]:
                    if id(base) in self.by_cls:
                        ok, abstract = const(cls.assigns.get("__abstract__"))
                        if not (ok and abstract):
                            self.by_cls[id(cls)] = self.by_cls[id(base)]
                            self.by_clsname.setdefault(cls.name, []).append(self.by_cls[id(base)])
                        break
        # ForeignKey(Model.attr) refers to Python names, unlike ForeignKey("table.column").
        for col, mod, ref in self._column_refs:
            owner = dotted(ref.value)
            target = self.entity(mod, owner) if owner else None
            key = target.col(ref.attr) if target else None
            if key:
                col.fk = f"{target.name}.{key.name}"
        # SQLAlchemy inherits an omitted type from the referenced column. Require
        # agreement across declarations rather than picking an arbitrary schema.
        types = {}
        tables = set(self.by_cls.values()) | set(self.core.values())
        for table in tables:
            for col in table.cols.values():
                if col.type:
                    types.setdefault(f"{table.name}.{col.name}", set()).add(col.type)
        for table in tables:
            for col in table.cols.values():
                if not col.type and col.fk and len(types.get(col.fk, ())) == 1:
                    col.type = next(iter(types[col.fk]))
        self._alembic()

    def entity(self, mod: Mod, name: str) -> SATable | None:
        cls = self.project.resolve_class(mod, name)
        if cls is not None:
            return self.by_cls.get(id(cls))
        got = self.project.resolve(mod, name)
        if got is not None and got[0] == "value":
            # Resolve by the declaration, not a potentially renamed import.
            return self.core.get(id(got[2]))
        return None

    def rel_target(self, rel: SARel) -> SATable | None:
        if not rel.target:
            return None
        name = rel.target.split(".")[-1]
        owner_cls = rel.owner.cls if rel.owner is not None else None
        if owner_cls is not None:
            cls = self.project.resolve_class(owner_cls.mod, rel.target)
            if cls is not None and id(cls) in self.by_cls:
                return self.by_cls[id(cls)]
        found = self.by_clsname.get(name, [])
        uniq = list(dict.fromkeys(found))
        if len(uniq) == 1:
            return uniq[0]
        apps = [t for t in uniq if t.cls is not None and not t.cls.mod.is_test]
        return apps[0] if len(apps) == 1 else None

    def rel_join(self, rel: SARel) -> tuple[SATable, list[tuple[str, str]], str] | None:
        """(target, [(owner column, target column)], direction) for a relationship, from the foreign keys."""
        owner, target = rel.owner, self.rel_target(rel)
        if owner is None or target is None or rel.secondary:
            return None
        def fks(a: SATable, b: SATable):
            out = []
            for c in a.cols.values():
                if c.fk and c.fk.split(".")[-2:-1] == [b.name]:
                    if rel.fk_hint and rel.fk_hint not in (c.attr, c.name):
                        continue
                    out.append((c.name, c.fk.split(".")[-1]))
            return out
        m2o = fks(owner, target)
        o2m = fks(target, owner)
        if owner is target and m2o:
            # self-referential: a list is the one-to-many side
            many = rel.uselist is not False and not rel.fk_hint and False
            return (target, [(b, a) for a, b in m2o], "o2m") if many else (target, m2o, "m2o")
        if m2o and (not o2m or rel.uselist is False or rel.fk_hint):
            return target, m2o, "m2o"
        if o2m:
            return target, [(b, a) for a, b in o2m], "o2m"
        return None

    def secondary_join(self, rel: SARel):
        """(target, association table, [(assoc column, owner column)], [(assoc column, target column)]) for a many-to-many."""
        owner, target = rel.owner, self.rel_target(rel)
        if owner is None or target is None or not rel.secondary:
            return None
        name = rel.secondary.split(".")[-1]
        sec = self.by_name.get(name) or next((t for (_, var), t in self.table_vars.items() if var == name), None)
        if sec is None:
            found = list(dict.fromkeys(self.by_clsname.get(name, [])))
            sec = found[0] if len(found) == 1 else None
        if sec is None:
            return None
        own = [(c.name, c.fk.split(".")[-1]) for c in sec.cols.values() if c.fk and c.fk.split(".")[-2:-1] == [owner.name]]
        tgt = [(c.name, c.fk.split(".")[-1]) for c in sec.cols.values() if c.fk and c.fk.split(".")[-2:-1] == [target.name]]
        if owner is target and len(own) >= 2:
            own, tgt = own[:1], own[1:2]
        return (target, sec, own, tgt) if own and tgt else None

    # -- Alembic ----------------------------------------------------------------------------------------------
    def _alembic(self) -> None:
        mods = [m for m in self.project.mods.values() if "op." in m.text and "upgrade" in m.funcs
                and ("alembic" in m.text or "/versions/" in m.rel or "migrations/" in m.rel)]
        tables: dict[str, SATable] = {}

        def name_of(node, mod):
            s = str_const(node)
            if s is None and isinstance(node, ast.Name) and node.id in mod.assigns:
                s = str_const(mod.assigns[node.id])
            return s

        for mod in sorted(mods, key=lambda m: m.rel):
            up = mod.funcs["upgrade"]
            batch: dict[str, str] = {}
            for node in ast.walk(up):
                if isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        ce = item.context_expr
                        if isinstance(ce, ast.Call) and (dotted(ce.func) or "").endswith("batch_alter_table") and ce.args \
                                and isinstance(item.optional_vars, ast.Name):
                            nm = name_of(ce.args[0], mod)
                            if nm:
                                batch[item.optional_vars.id] = nm
            for node in ast.walk(up):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                recv, meth = dotted(node.func.value) or "", node.func.attr
                bt = batch.get(recv)
                if recv != "op" and bt is None:
                    continue
                where = f"{mod.rel}:{node.lineno}"
                args = list(node.args)
                if meth == "create_table" and args:
                    nm = name_of(args[0], mod)
                    if nm:
                        t = SATable(nm, where)
                        t.source = "alembic"
                        self._table_args(t, args[1:], mod)
                        tables[nm] = t
                elif meth == "add_column":
                    nm = bt or (name_of(args[0], mod) if args else None)
                    col = args[0] if bt else (args[1] if len(args) > 1 else None)
                    if nm and isinstance(col, ast.Call) and col.args and str_const(col.args[0]):
                        t = tables.get(nm)
                        if t is None:
                            t = tables[nm] = SATable(nm, where)
                            t.source = "alembic-partial"
                        c = self._column(str_const(col.args[0]), col)
                        t.cols[c.attr] = c
                elif meth == "create_index" and args:
                    iname = name_of(args[0], mod) or ""
                    nm = bt or (name_of(args[1], mod) if len(args) > 1 else None) or name_of(kwarg(node, "table_name"), mod) if (bt or len(args) > 1 or kwarg(node, "table_name")) else None
                    cols_node = args[1] if bt and len(args) > 1 else (args[2] if len(args) > 2 else kwarg(node, "columns"))
                    ok, cols = const(cols_node)
                    if nm and ok and isinstance(cols, list) and all(isinstance(c, str) for c in cols):
                        t = tables.get(nm)
                        if t is None:
                            t = tables[nm] = SATable(nm, where)
                            t.source = "alembic-partial"
                        oku, uniq = const(kwarg(node, "unique"))
                        t.indexes = [i for i in t.indexes if i["name"] != iname or not iname]
                        t.indexes.append({"name": iname, "columns": cols, "unique": bool(oku and uniq)})
                elif meth == "create_unique_constraint" and args:
                    iname = name_of(args[0], mod) or name_of(kwarg(node, "constraint_name"), mod) or ""
                    nm = bt or name_of(args[1] if len(args) > 1 else kwarg(node, "table_name"), mod)
                    ok, cols = const(args[1] if bt and len(args) > 1 else args[2] if not bt and len(args) > 2 else kwarg(node, "columns"))
                    if nm and ok and isinstance(cols, list) and cols and all(isinstance(c, str) for c in cols):
                        t = tables.get(nm)
                        if t is None:
                            t = tables[nm] = SATable(nm, where)
                            t.source = "alembic-partial"
                        t.indexes = [i for i in t.indexes if i["name"] != iname or not iname]
                        t.indexes.append({"name": iname, "columns": cols, "unique": True})
                elif meth == "drop_constraint" and args:
                    iname = name_of(args[0], mod)
                    for t in tables.values():
                        t.indexes = [i for i in t.indexes if i["name"] != iname or not iname]
                elif meth == "drop_table" and args:
                    tables.pop(name_of(args[0], mod) or "", None)
                elif meth == "drop_column":
                    nm = bt or (name_of(args[0], mod) if args else None)
                    cn = name_of(args[0] if bt else (args[1] if len(args) > 1 else None), mod) if args else None
                    if nm in tables and cn:
                        tables[nm].cols.pop(cn, None)
                elif meth == "drop_index" and args:
                    iname = name_of(args[0], mod)
                    for t in tables.values():
                        t.indexes = [i for i in t.indexes if i["name"] != iname]
                elif meth == "rename_table" and len(args) >= 2:
                    a, b = name_of(args[0], mod), name_of(args[1], mod)
                    if a in tables and b:
                        tables[b] = tables.pop(a)
                        tables[b].name = b
        self.alembic = tables

    def tables(self) -> list:
        out = []
        seen: set[str] = set()
        models = {}
        for t in list(self.by_cls.values()) + list(self.table_vars.values()) + list(self.core.values()):
            if t.name not in models or _model_priority(t) > _model_priority(models[t.name]):
                models[t.name] = t
        core_indexes = {}
        for other in self.core.values():
            if other.indexes:
                key = (other.name, tuple((c.name, c.type) for c in other.cols.values()))
                group = core_indexes.setdefault(key, [])
                group.extend(i for i in other.indexes if i not in group)
        for name, t in models.items():
            mig = self.alembic.get(name)
            if mig and mig.source == "alembic" and mig.cols and _MIGRATION_PATH.search(t.where):
                # The upgrade chain is the only complete definition when the only
                # model in the repository is a helper inside a migration.
                continue
            idx = list(t.indexes)
            if t.source == "table":
                key = (name, tuple((c.name, c.type) for c in t.cols.values()))
                idx = list(core_indexes.get(key, []))
            for c in t.cols.values():
                if c.pk and not any(i.get("primary") for i in idx):
                    idx.insert(0, {"name": "", "columns": [x.name for x in t.pks()], "unique": True, "primary": True})
            for c in t.cols.values():
                if c.unique and not c.pk:
                    idx.append({"name": "", "columns": [c.name], "unique": True})
                elif c.index and not c.pk:
                    idx.append({"name": "", "columns": [c.name], "unique": False})
            if mig is not None:
                have = {(i["name"], tuple(i["columns"])) for i in idx}
                names = {i["name"] for i in idx if i["name"]}
                columns = {c.name for c in t.cols.values()}
                idx += [i for i in mig.indexes if (i["name"], tuple(i["columns"])) not in have and i["name"] not in names
                        and set(i["columns"]) <= columns]
            o = OrmTable(name=name, defined_at=[t.where] + ([mig.where] if mig is not None else []), name_basis="orm")
            o.columns = [{"name": c.name, "type": c.type} for c in t.cols.values()]
            o.indexes = idx
            o.primary_key = ", ".join(c.name for c in t.pks())
            o.orm = {"library": "sqlalchemy", "model": t.cls.qual if t.cls is not None else "Table()"}
            out.append(o)
            seen.add(name)
        for name, t in self.alembic.items():
            if name in seen or not t.cols:
                continue
            o = OrmTable(name=name, defined_at=[t.where], name_basis="orm")
            o.columns = [{"name": c.name, "type": c.type} for c in t.cols.values()]
            idx = list(t.indexes)
            if t.pks() and not any(i.get("primary") for i in idx):
                idx.insert(0, {"name": "", "columns": [x.name for x in t.pks()], "unique": True, "primary": True})
            o.indexes = idx
            o.primary_key = ", ".join(c.name for c in t.pks())
            o.orm = {"library": "sqlalchemy", "model": "Alembic migration" + (" (columns added only)" if t.source == "alembic-partial" else "")}
            out.append(o)
        return out


# ---- values -----------------------------------------------------------------------------------------------------
class Ent:
    """A mapped class or Table used in an expression, possibly aliased."""
    __slots__ = ("table", "alias")

    def __init__(self, table: SATable, alias: str = ""):
        self.table, self.alias = table, alias

    @property
    def ref(self) -> str:
        return self.alias or self.table.name

    @property
    def from_sql(self) -> str:
        text = getattr(self.table, "from_text", "")       # a subquery or CTE standing where a table would
        if text:
            return text
        return f"{self.table.name} {self.alias}" if self.alias else self.table.name


class Ex:
    """An SQL expression: its text, the tables it names, whether it aggregates."""
    __slots__ = ("sql", "froms", "agg", "label", "ent")

    def __init__(self, sql: str, froms: tuple = (), agg: bool = False, label: str = "", ent: Ent | None = None):
        self.sql, self.froms, self.agg, self.label, self.ent = sql, froms, agg, label, ent


class RelV:
    __slots__ = ("ent", "rel")

    def __init__(self, ent: Ent, rel: SARel):
        self.ent, self.rel = ent, rel


class Sel:
    """A SELECT under construction (2.0 `select()` or a 1.x `Query`)."""
    __slots__ = ("ops", "roots", "conf", "notes", "state", "query", "kind", "table")

    def __init__(self, ops: tuple = (), roots: frozenset = frozenset(), conf: int = HIGH, notes: tuple = (), query: bool = False,
                 kind: str = "select", table: SATable | None = None):
        self.ops, self.roots, self.conf, self.notes, self.query, self.kind, self.table = ops, roots, conf, notes, query, kind, table
        self.state = {"emitted": False}

    def add(self, op: Op, conf: int | None = None, note: str = "", roots: frozenset = frozenset()) -> "Sel":
        return Sel(self.ops + (op,), self.roots | roots, max(self.conf, conf if conf is not None else HIGH),
                   self.notes + ((note,) if note and note not in self.notes else ()), self.query, self.kind, self.table)


class Compiled:
    """An SQL string, whose statement has been compiled but has not run."""

    def __init__(self, statement: Sel):
        self.statement = statement


class AltV:
    """A name given a different statement on each branch (`if a: q = select(X)... else: q = select(Y)...`): what is
    chained on it later applies to each, and where it is sent each one is a statement of that site."""
    __slots__ = ("items",)

    def __init__(self, items: list):
        self.items = items


class Sub:
    """A subquery / CTE / alias of a statement: `sub.c.x` is a column of it."""
    __slots__ = ("sel", "name", "scalar", "cte", "pseudo")

    def __init__(self, sel: Sel, name: str, scalar: bool = False, cte: bool = False):
        self.sel, self.name, self.scalar, self.cte = sel, name, scalar, cte
        self.pseudo = None      # the subquery as a FROM source, made when one of its columns is used


class InstV:
    __slots__ = ("table", "origin", "per_iter", "name", "conf", "aw", "per_call")

    def __init__(self, table: SATable, origin: Sel | None = None, per_iter: int = 0, name: str = "", conf: int = HIGH):
        self.table, self.origin, self.per_iter, self.name, self.conf = table, origin, per_iter, name, conf
        self.aw = False         # reached through `awaitable_attrs`: an explicit load under asyncio
        # a helper's parameter that callers fill with the row of their loop: [(the caller's statement or None, "file:line")]
        self.per_call: list | None = None


class ResV:
    """The result of an execution: iterating it yields rows (instances when one entity was selected)."""
    __slots__ = ("elem", "sel")

    def __init__(self, elem, sel=None):
        self.elem, self.sel = elem, sel


class TupV:
    """A tuple with a statement in it: `(statement, total)` from a pagination helper."""
    __slots__ = ("items",)

    def __init__(self, items: list):
        self.items = items


class CondL:
    """A Python list of conditions built up before it is unpacked into `.where(*conds)` / `and_(*conds)`: each item is
    (Ex, optional); an item appended under an `if` (or in a loop) is optional, as a `.where()` added there would be."""
    __slots__ = ("items",)

    def __init__(self, items: tuple = ()):
        self.items = items

    def exs(self) -> list:
        return [Ex(marker("optional: " + unmark(e.sql)), e.froms, e.agg) if opt else e for e, opt in self.items]


class NS:
    """`func`, `sa`, `sqlalchemy`, `orm`: a namespace whose attributes are SQLAlchemy names."""
    __slots__ = ("kind",)

    def __init__(self, kind: str):
        self.kind = kind


class Ctx:
    def __init__(self, root: Path, project: Project):
        self.project = project
        self.index = SAIndex(project)
        self.bound = Bound(project, self.index)
        self.stats = Stats("sqlalchemy")
        self.out = Emitter(self.stats)
        self.seen_roots: dict[int, str] = {}
        self.done_roots: set[int] = set()
        self.root_reason: dict[int, str] = {}
        self.counted: set[int] = set()
        self.cache: dict = {}
        self.stack: list[int] = []
        self.lazy = 0
        # helpers called with the row of a loop: id(def) -> (mod, def, {parameter: (table, [(caller statement or None, "file:line")])})
        self.row_calls: dict[int, tuple] = {}
        self._async: bool | None = None
        self._ext: dict[tuple[str, str], str] = {}
        self.anon = 0

    def async_only(self) -> bool:
        """Every session of the project is an asyncio one: implicit lazy loading cannot happen."""
        if self._async is None:
            mods = [m for m in self.project.mods.values()
                    if not m.is_test and ("sqlalchemy" in m.text or "sqlmodel" in m.text) and not _MIGRATION_PATH.search(m.rel)]
            sync = any((self.project.external(m, "create_engine") or "").startswith(("sqlalchemy", "sqlmodel")) or _SYNC_ENGINE_ATTR.search(m.text)
                       for m in mods if _SYNC_SESSION.search(m.text))
            self._async = any(".ext.asyncio" in m.text for m in mods) and not sync
        return self._async

    def query_property(self) -> bool:
        """Models carry a `query` attribute: Flask-SQLAlchemy is used, or a base sets `query = session.query_property()`."""
        if self._qprop is None:
            self._qprop = any(not m.is_test and ("flask_sqlalchemy" in m.text or "query_property(" in m.text)
                              for m in self.project.mods.values())
        return self._qprop

    _qprop: bool | None = None

    def ext(self, mod: Mod, name: str) -> str:
        key = (mod.rel, name)
        got = self._ext.get(key)
        if got is None:
            got = self.project.external(mod, name) or ""
            self._ext[key] = got
        return got

    def run(self) -> None:
        for mod in self.project.mods.values():
            t = mod.text
            if not ("sqlalchemy" in t or "sqlmodel" in t or ".query(" in t or ".query." in t or "session" in t or "Session" in t
                    or (self.index.core and (".execute(" in t or ".exec_driver_sql(" in t))):
                continue
            self.callbacks = predicates(mod)
            self._scope(mod, None, mod.tree.body, "", None)
        self.per_call_pass()
        for nid, where in self.seen_roots.items():
            if nid in self.done_roots:
                self.stats.translated += 1
            else:
                self.stats.miss(self.root_reason.get(nid, "statement built here; no place where it is executed was found in the function"), where)
        self.stats.extra["lazy_load_sites"] = self.lazy
        self.stats.extra["models"] = len({id(t) for t in self.index.by_cls.values()})
        self.stats.extra["tables_from_alembic_only"] = len([n for n in self.index.alembic if n not in self.index.by_name])

    def per_call_pass(self) -> None:
        """Lazy loads one call away: a helper that reads a relationship on the row its caller's loop passes in runs one
        query per row. Each such helper is read again with that parameter known as a row; only its lazy loads are
        emitted (marked per call), and loops.py links them to the caller's loop."""
        for mod, fn_def, params in self.row_calls.values():
            preset = {}
            for name, (table, calls) in params.items():
                v = InstV(table, name=name, conf=MEDIUM)
                v.per_call = calls
                preset[name] = v
            w = SAWalker(self, mod, None, fn_def.name, func=fn_def, emit=False, preset=preset)
            try:
                w.run(fn_def.body)
            except Exception:       # one helper we cannot read must never stop discovery
                if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                    raise

    def _scope(self, mod: Mod, cls: Cls | None, body: list, symbol: str, func, outer_env: dict | None = None,
               bound: dict | None = None, preset: dict | None = None) -> None:
        if bound is None:
            for b in self.bound.sets(cls if func is not None else None):
                for variant in self.callbacks.get(id(func), [{}]):
                    self._scope(mod, cls, body, symbol, func, outer_env, b, variant)
            return
        w = SAWalker(self, mod, cls, symbol, func=func, env=dict(outer_env or {}), bound=bound, preset=preset)
        try:
            w.run(body)
        except RecursionError:
            if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                raise
            self.stats.miss("internal: expression too deep", f"{mod.rel}:{getattr(func, 'lineno', 1)}")
        except Exception as e:
            if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                raise
            self.stats.miss(f"internal error ({type(e).__name__})", f"{mod.rel}:{getattr(func, 'lineno', 1)}")
        for kind, node, owner in w.nested:
            sym = (symbol + "." if symbol else "") + node.name
            if kind == "func":
                self._scope(mod, owner, node.body, sym, node, w.env if func is not None else None,
                            bound if func is not None else None)
            else:
                self._scope(mod, owner, node.body, sym, None)


class SAWalker:
    def __init__(self, cx: Ctx, mod: Mod, cls: Cls | None, symbol: str, *, func=None, env: dict | None = None, emit: bool = True,
                 depth: int = 0, preset: dict | None = None, bound: dict | None = None):
        self.cx, self.mod, self.cls, self.symbol, self.func = cx, mod, cls, symbol, func
        self.bound = bound or {}
        self.local_funcs: dict = {}
        self.env: dict = env if env is not None else {}
        self.emit, self.depth = emit, depth
        self.loop = 0
        self.returns: list = []
        self.nested: list = []
        self.lazy_seen: set = set()
        self.class_level = func is None and cls is not None
        if func is not None:
            self._params(func, preset or {})

    # ---- parameters and annotations --------------------------------------------------------------------------
    def _params(self, func, preset: dict) -> None:
        args = func.args
        params = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
        own = self.cx.index.by_cls.get(id(self.cls)) if self.cls is not None else None
        for i, a in enumerate(params):
            v = None
            if i == 0 and own is not None and self.cls.methods.get(func.name) is func:
                decos = {(dotted(d) or "").split(".")[-1] for d in func.decorator_list}
                if a.arg == "cls" or "classmethod" in decos:
                    v = Ent(own)
                elif a.arg == "self":
                    v = InstV(own, name="self")
            if v is None and a.annotation is not None:
                v = self.ann(a.annotation)
            if isinstance(v, InstV):
                v.name = a.arg
            if v is not None:
                self.env[a.arg] = v
            else:
                self.env.pop(a.arg, None)
        for k, v in preset.items():
            if v is not None:
                self.env[k] = v

    def ann(self, node: ast.AST | None, depth: int = 0):
        if node is None or depth > 4:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self.ann(node.left, depth + 1) or self.ann(node.right, depth + 1)
        if isinstance(node, ast.Subscript):
            head = (dotted(node.value) or "").split(".")[-1]
            inner = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) and node.slice.elts else node.slice
            if head in ("Optional", "Annotated", "Final"):
                return self.ann(inner, depth + 1)
            if head in ("list", "List", "Sequence", "Iterable", "Collection", "Iterator", "set", "Set", "tuple", "Tuple", "ScalarResult"):
                v = self.ann(inner, depth + 1)
                return ResV(v) if isinstance(v, InstV) else None
            if head in ("type", "Type"):
                v = self.ann(inner, depth + 1)
                return Ent(v.table) if isinstance(v, InstV) else None
            return None
        nm = dotted(node)
        if not nm:
            return None
        t = self.cx.index.entity(self.mod, nm)
        if t is not None and t.cls is not None:
            return InstV(t, conf=MEDIUM)
        return None

    # ---- statements ---------------------------------------------------------------------------------------------
    def run(self, body: list) -> None:
        for st in body:
            self.stmt(st)

    def _branch(self, body: list) -> dict:
        saved = self.env
        self.env = dict(saved)
        try:
            self.run(body)
            return self.env
        finally:
            self.env = saved

    @staticmethod
    def _terminates(body: list) -> bool:
        return bool(body) and isinstance(body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))

    def _merge(self, a: dict, b: dict) -> dict:
        out = {}
        for name in set(a) | set(b):
            va, vb = a.get(name), b.get(name)
            if va is vb:
                if va is not None:
                    out[name] = va
                continue
            if isinstance(va, Sel) and isinstance(vb, Sel) and va.kind == vb.kind and va.table is vb.table:
                k = 0
                while k < len(va.ops) and k < len(vb.ops) and va.ops[k] is vb.ops[k]:
                    k += 1
                if k == 0:
                    if not va.query:
                        out[name] = AltV([va, vb])
                    continue
                ops = va.ops[:k] + tuple(o.opt() for o in va.ops[k:]) + tuple(o.opt() for o in vb.ops[k:])
                m = Sel(ops, va.roots | vb.roots, max(va.conf, vb.conf, MEDIUM), va.notes + tuple(n for n in vb.notes if n not in va.notes),
                        va.query, va.kind, va.table)
                if va.state["emitted"] and vb.state["emitted"]:
                    m.state["emitted"] = True
                out[name] = m
                continue
            if isinstance(va, InstV) and isinstance(vb, InstV) and va.table is vb.table:
                out[name] = va
                continue
            if isinstance(va, ResV) and isinstance(vb, ResV) and isinstance(va.elem, InstV) and isinstance(vb.elem, InstV) \
                    and va.elem.table is vb.elem.table:
                out[name] = va          # the same rows fetched again on one path (a second page): what they are does not change
                continue
            if isinstance(va, (Sel, AltV)) and isinstance(vb, (Sel, AltV)) and (isinstance(va, AltV) or isinstance(vb, AltV) or
                                                                             (va.kind == vb.kind == "select" and not va.query and not vb.query)):
                items = [x for v in (va, vb) for x in (v.items if isinstance(v, AltV) else [v])]
                out[name] = AltV([x for i, x in enumerate(items) if not any(x is y for y in items[:i])])
                continue
            if isinstance(va, CondL) and isinstance(vb, CondL):
                # what both paths appended stays; what only one path appended is optional
                k = 0
                while k < len(va.items) and k < len(vb.items) and va.items[k] is vb.items[k]:
                    k += 1
                rest = [(e, True) for e, _o in va.items[k:]] + [(e, True) for e, _o in vb.items[k:]
                                                                 if not any(e is x for x, _p in va.items[k:])]
                out[name] = CondL(va.items[:k] + tuple(rest))
                continue
            if va is None or vb is None:
                keep = va if va is not None else vb
                if isinstance(keep, (Ent, InstV, ResV, Sub, NS, RelV)):
                    out[name] = keep
                elif isinstance(keep, Sel):
                    out[name] = keep
        return out

    def stmt(self, st: ast.stmt) -> None:
        t = type(st)
        if t is ast.Expr:
            self.ev(st.value)
        elif t is ast.Assign:
            v = self.ev(st.value)
            for target in st.targets:
                self.bind(target, v, st.value)
        elif t is ast.AnnAssign:
            if st.value is not None:
                v = self.ev(st.value)
                self.bind(st.target, v if v is not None else self.ann(st.annotation), st.value)
        elif t is ast.AugAssign:
            self.use(st.value)
            if isinstance(st.target, ast.Name):
                self.env.pop(st.target.id, None)
        elif t is ast.Return:
            if st.value is not None:
                v = self.ev(st.value)
                self.returns.append(v)
                self.consume(st.value, v, "returned")
                for x in ([v] if isinstance(v, (Sel, Sub)) else (v.items if isinstance(v, TupV) else [])):
                    x = x.sel if isinstance(x, Sub) else x
                    if isinstance(x, Sel) and not x.query:
                        for r in x.roots:
                            self.cx.root_reason.setdefault(r, "statement returned to the caller: it is executed in a function we could not connect it to")
        elif t is ast.If:
            self.use(st.test)
            pre = self.env
            a = self._branch(st.body)
            b = self._branch(st.orelse) if st.orelse else pre
            if self._terminates(st.body):
                self.env = dict(b)
            elif st.orelse and self._terminates(st.orelse):
                self.env = dict(a)
            else:
                self.env = self._merge(a, b)
        elif t in (ast.For, ast.AsyncFor) and isinstance(st.iter, (ast.Tuple, ast.List)) and isinstance(st.target, ast.Name) \
                and st.iter.elts and all(isinstance(v, Ent) for v in (self.ev(e) for e in st.iter.elts)):
            # `for model in (Article, Opinion): model.query...`: the body once per model the literal names
            pre = self.env
            outs = []           # not a loop over rows: each turn is a different statement, run once
            for e in st.iter.elts:
                self.env = dict(pre)
                self.env[st.target.id] = self.ev(e)
                self.run(st.body)
                outs.append(self.env)
            merged = pre
            for env in outs:
                merged = self._merge(env, merged)
            self.env = merged
            self.run(st.orelse)
        elif t in (ast.For, ast.AsyncFor):
            it = self.ev(st.iter)
            elem = self.iterate(st.iter, it)
            pre = self.env
            self.env = dict(pre)
            self.loop += 1
            try:
                self.bind(st.target, elem, None)
                self.run(st.body)
            finally:
                self.loop -= 1
            self.env = self._merge(self.env, pre)
            self.run(st.orelse)
        elif t is ast.While:
            pre = self.env
            self.env = dict(pre)
            self.loop += 1
            try:
                self.use(st.test)
                self.run(st.body)
            finally:
                self.loop -= 1
            self.env = self._merge(self.env, pre)
        elif t in (ast.With, ast.AsyncWith):
            for item in st.items:
                self.ev(item.context_expr)
                if item.optional_vars is not None:
                    self.bind(item.optional_vars, None, None)
            self.run(st.body)
        elif t is ast.Try or t.__name__ == "TryStar":
            self.run(st.body)
            merged = self.env
            for h in st.handlers:
                if not self._terminates(h.body):
                    merged = self._merge(merged, self._branch(h.body))
            self.env = dict(merged)
            self.run(st.orelse)
            self.run(st.finalbody)
        elif t in (ast.FunctionDef, ast.AsyncFunctionDef):
            self.nested.append(("func", st, self.cls if self.class_level else None))
            if self.func is not None:
                self.local_funcs[st.name] = st
        elif t is ast.ClassDef:
            owner = (self.cls.inner.get(st.name) if self.class_level else None) or \
                (self.mod.classes.get(st.name) if self.func is None and self.cls is None else None)
            if owner is None or owner.node is not st:
                owner = Cls(self.mod, st)
            self.nested.append(("class", st, owner))
        elif t.__name__ == "Match":
            self.use(st.subject)
            merged = self.env
            for case in st.cases:
                merged = self._merge(merged, self._branch(case.body))
            self.env = merged
        elif t in (ast.Raise, ast.Assert, ast.Delete):
            for child in ast.iter_child_nodes(st):
                if isinstance(child, ast.expr):
                    self.use(child)

    def bind(self, target: ast.AST, v, value_node) -> None:
        if isinstance(target, ast.Name):
            if isinstance(v, (Sel, Ent, Ex, RelV, Sub, InstV, ResV, NS, TupV, CondL, Compiled)):
                if isinstance(v, InstV) and not v.name:
                    v.name = target.id
                self.env[target.id] = v
            else:
                self.env.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = v.items if isinstance(v, TupV) else None
            for i, el in enumerate(target.elts):
                self.bind(el.value if isinstance(el, ast.Starred) else el, items[i] if items is not None and i < len(items) else None, None)
        elif isinstance(target, (ast.Attribute, ast.Subscript)):
            self.ev(target.value)

    def use(self, node: ast.AST | None, how: str = ""):
        if node is None:
            return None
        v = self.ev(node)
        self.consume(node, v, how)
        return v

    def consume(self, node: ast.AST, v, how: str = "") -> None:
        """A 1.x Query that is iterated, returned or handed on runs; a 2.0 statement is only a value until executed."""
        if isinstance(v, AltV):
            for x in v.items:
                self.consume(node, x, how)
            return
        if isinstance(v, Sel) and v.query and v.kind == "select":
            note = ""
            conf = None
            if how == "returned":
                note, conf = RETURNED, MEDIUM
            elif how == "stored in a container":
                note = HANDED_ON
            elif how.startswith("passed"):
                note, conf = f"Query {how}, which may refine it before it runs", MEDIUM
            self.execute(node, v.add(Op("note"), conf, note) if note else v, share=v)
        elif isinstance(v, Sel) and how.startswith("passed") and v.kind == "select" and not v.state["emitted"]:
            # a statement handed to a helper that runs it (pagination, a repository `fetch(stmt)`)
            self.execute(node, v.add(Op("note"), MEDIUM, f"statement {how}, which runs it and may add filters, ordering or paging"), share=v)

    def iterate(self, node: ast.AST, v):
        if isinstance(v, Sel) and v.query:
            self.execute(node, v, share=v)
            ent = self.single_entity(v)
            return InstV(ent.table, origin=v, per_iter=self.loop + 1) if ent is not None else None
        if isinstance(v, ResV):
            e = v.elem
            if isinstance(e, InstV):
                return InstV(e.table, origin=e.origin, per_iter=self.loop + 1, conf=e.conf)
        return None

    # ---- expressions (Python level) ----------------------------------------------------------------------------
    def ev(self, node: ast.AST | None):
        if node is None:
            return None
        t = type(node)
        if t is ast.Name:
            if node.id in self.env:
                return self.env[node.id]
            return self.name_value(node.id)
        if t is ast.Attribute:
            return self.ev_attr(node)
        if t is ast.Call:
            return self.ev_call(node)
        if t is ast.Constant:
            return None
        if t is ast.Await:
            return self.ev(node.value)
        if t is ast.Compare or (t is ast.BinOp and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.Add, ast.Sub, ast.Mult, ast.Div))) \
                or (t is ast.UnaryOp and isinstance(node.op, (ast.Invert, ast.USub))):
            return self.sx(node)
        if t is ast.Subscript:
            base = self.ev(node.value)
            if isinstance(base, Sel) and base.query and isinstance(node.slice, ast.Slice):
                lo = self.pv(node.slice.lower) if node.slice.lower is not None else None
                hi = self.pv(node.slice.upper) if node.slice.upper is not None else None
                return base.add(Op("slice", (lo, hi)))
            if isinstance(base, Ex) and base.sql.endswith(".c") is False and isinstance(base, Ex):
                return None
            self.use(node.slice)
            if isinstance(base, ResV):
                return base if isinstance(node.slice, ast.Slice) else base.elem
            return None
        if t in (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp):
            saved = self.env
            self.env = dict(saved)
            n = 0
            try:
                for gen in node.generators:
                    elem = self.iterate(gen.iter, self.ev(gen.iter))
                    self.loop += 1
                    n += 1
                    self.bind(gen.target, elem, None)
                    for c in gen.ifs:
                        self.use(c)
                if t is ast.DictComp:
                    self.use(node.key)
                    self.use(node.value)
                else:
                    self.use(node.elt)
            finally:
                self.loop -= n
                self.env = saved
            return None
        if t is ast.IfExp:
            self.use(node.test)
            a, b = self.ev(node.body), self.ev(node.orelse)
            return a if a is not None else b
        if t is ast.NamedExpr:
            v = self.ev(node.value)
            self.bind(node.target, v, None)
            return v
        if t is ast.Starred:
            return self.ev(node.value)
        if t is ast.Lambda:
            self.use(node.body)
            return None
        if t is ast.List and all(isinstance(e, (ast.Compare, ast.BinOp, ast.UnaryOp, ast.Call)) for e in node.elts):
            # `conds = [M.a == x, ...]` (or `[]`): a list of conditions, unpacked later into .where(*conds)
            vals = [self.sxv(e) for e in node.elts]
            if all(isinstance(v, Ex) for v in vals):
                return CondL(tuple((v, False) for v in vals))
            for e, v in zip(node.elts, vals):
                self.consume(e, v)
            return None
        if t is ast.Tuple:
            vals = [self.ev(e) for e in node.elts]
            if any(isinstance(v, (Sel, Sub, Ent)) for v in vals):
                return TupV(vals)
            for e, v in zip(node.elts, vals):
                self.consume(e, v)
            return None
        if t is ast.Dict:
            for k in node.keys:
                self.use(k)
            for v in node.values:
                self.use(v, "stored in a container")
            return None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.use(child)
            elif isinstance(child, ast.keyword):
                self.use(child.value)
            elif isinstance(child, ast.FormattedValue):
                self.use(child.value)
        return None

    def name_value(self, name: str):
        cx = self.cx
        t = cx.index.entity(self.mod, name)
        if t is not None:
            return Ent(t)
        ext = cx.ext(self.mod, name)
        if ext.startswith(("sqlalchemy", "sqlmodel", "flask_sqlalchemy")):
            last = ext.split(".")[-1]
            if last == "func":
                return NS("func")
            if ext in ("sqlalchemy", "sqlalchemy.orm", "sqlalchemy.sql", "sqlmodel", "sqlalchemy.sql.expression",
                       "sqlalchemy.dialects.postgresql", "sqlalchemy.dialects.mysql", "sqlalchemy.dialects.sqlite", "sqlalchemy.sql.functions"):
                return NS("sa")
        return None

    def sa_name(self, node: ast.AST) -> str:
        """The SQLAlchemy function a callee names (`select`, `sa.select`, `orm.joinedload`), or ""."""
        if isinstance(node, ast.Name):
            if node.id in self.env:
                return ""
            ext = self.cx.ext(self.mod, node.id)
            return ext.split(".")[-1] if ext.startswith(("sqlalchemy", "sqlmodel")) else ""
        if isinstance(node, ast.Attribute):
            base = self.ev(node.value) if isinstance(node.value, ast.Name) else None
            if isinstance(base, NS) and base.kind == "sa":
                return node.attr
        return ""

    def ev_attr(self, node: ast.Attribute):
        attr = node.attr
        base = self.ev(node.value)
        if base is None and attr in self.bound and isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
            return Ent(self.bound[attr])
        if isinstance(base, Ent):
            t = base.table
            if attr in ("c", "columns", "__table__"):
                return base
            if attr in t.rels:
                return RelV(base, t.rels[attr])
            c = t.col(attr)
            if c is not None:
                return Ex(f"{base.ref}.{c.name}", ((t, base.alias),))
            if attr == "query" and t.cls is not None and isinstance(node.ctx, ast.Load) and self.cx.query_property():
                # Flask-SQLAlchemy `Model.query` (or a base's `query = session.query_property()`): `session.query(Model)`
                return Sel((Op("cols", self.cols_of(base)),), self.root(node), HIGH, (), True)
            return None
        if isinstance(base, Sub):
            if attr in ("c", "columns"):
                return base
            if base.pseudo is None:
                inner = self.build(base.sel)[0]
                t = SATable(base.name, "")
                t.from_text = base.name if base.cte else f"({inner}) AS {base.name}"
                t.cte_text = f"{base.name} AS ({inner})" if base.cte else ""
                base.pseudo = t
            return Ex(f"{base.name}.{attr}", ((base.pseudo, ""),))
        if isinstance(base, NS):
            if base.kind == "sa" and attr == "func":
                return NS("func")
            if base.kind == "sa" and attr in ("orm", "sql", "expression", "dialects", "postgresql", "mysql", "sqlite", "functions"):
                return NS("sa")
            return None
        if isinstance(base, ResV) and attr == "items" and base.sel is not None and base.sel.query:
            return base         # Flask-SQLAlchemy `query.paginate(...).items`: the rows of the page
        if isinstance(base, InstV):
            t = base.table
            if attr == "awaitable_attrs":
                got = InstV(t, base.origin, base.per_iter, base.name, base.conf)
                got.aw = True
                return got
            if attr in t.rels and isinstance(node.ctx, ast.Load):
                return self.lazy(node, base, t.rels[attr])
            return None
        if isinstance(base, Ex) and attr in ("c",):
            return base
        if base is None and (attr[:1].isupper() or isinstance(node.value, ast.Name) and node.value.id in self.mod.imports):
            full = dotted(node)
            if full and full.split(".")[0] not in self.env:
                t = self.cx.index.entity(self.mod, full)
                if t is not None:
                    return Ent(t)
        return None

    # ---- SQL expressions ----------------------------------------------------------------------------------------
    def pv(self, node: ast.AST | None) -> str:
        """A Python value used inside SQL: a literal, or a run-time part."""
        ok, v = const(node)
        if ok and not isinstance(v, list):
            s = sql_literal(v)
            if s is not None:
                return s
        return marker(src(node)) if node is not None else "NULL"

    def sx(self, node: ast.AST) -> Ex | None:
        """An AST expression as SQL when it is a SQLAlchemy expression; None when it is plain Python."""
        t = type(node)
        if t is ast.Compare and len(node.ops) == 1:
            l, r = self.sxv(node.left), self.sxv(node.comparators[0])
            if l is None and r is None:
                self.use(node.left)
                self.use(node.comparators[0])
                return None
            ls = l.sql if l is not None else self.pv(node.left)
            rs = r.sql if r is not None else self.pv(node.comparators[0])
            op = type(node.ops[0])
            froms = (l.froms if l else ()) + (r.froms if r else ())
            agg = bool((l and l.agg) or (r and r.agg))
            if op in (ast.Eq, ast.Is):
                return Ex(f"{ls} IS NULL" if rs == "NULL" else f"{ls} = {rs}", froms, agg)
            if op in (ast.NotEq, ast.IsNot):
                return Ex(f"{ls} IS NOT NULL" if rs == "NULL" else f"{ls} <> {rs}", froms, agg)
            sym = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}.get(op)
            if sym:
                return Ex(f"{ls} {sym} {rs}", froms, agg)
            return None
        if t is ast.BinOp:
            l, r = self.sxv(node.left), self.sxv(node.right)
            if l is None and r is None:
                return None
            ls = l.sql if l is not None else self.pv(node.left)
            rs = r.sql if r is not None else self.pv(node.right)
            froms = (l.froms if l else ()) + (r.froms if r else ())
            agg = bool((l and l.agg) or (r and r.agg))
            if isinstance(node.op, ast.BitAnd):
                return Ex(f"({ls} AND {rs})", froms, agg)
            if isinstance(node.op, ast.BitOr):
                return Ex(f"({ls} OR {rs})", froms, agg)
            sym = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}.get(type(node.op))
            return Ex(f"({ls} {sym} {rs})", froms, agg) if sym else None
        if t is ast.UnaryOp:
            v = self.sxv(node.operand)
            if v is None:
                return None
            return Ex(f"NOT ({v.sql})" if isinstance(node.op, ast.Invert) else f"-{v.sql}", v.froms, v.agg)
        if isinstance(node, (ast.Compare, ast.BinOp, ast.UnaryOp)):
            for child in ast.iter_child_nodes(node):       # `a < b < c`, `not x`: plain Python
                if isinstance(child, ast.expr):
                    self.use(child)
            return None
        return self.sxv(node)

    def sxv(self, node: ast.AST) -> Ex | None:
        """Like sx, but also evaluates names, attributes and calls to an expression."""
        if isinstance(node, (ast.Compare, ast.BinOp, ast.UnaryOp)):
            return self.sx(node)
        v = self.ev(node)
        return self.as_ex(v)

    def as_ex(self, v) -> Ex | None:
        if isinstance(v, Ex):
            return v
        if isinstance(v, Sub):
            if v.scalar:
                return Ex("(" + self.build(v.sel)[0] + ")", ())
            return Ex(v.name, ())
        if isinstance(v, Sel) and v.kind == "select":
            self.absorb(v)
            return Ex("(" + self.build(v)[0] + ")", ())
        if isinstance(v, Sel) and v.kind == "exists":
            self.absorb(v)
            inner = Sel(v.ops, v.roots, v.conf, v.notes, v.query, "select", v.table)
            return Ex("EXISTS (" + self.build(inner)[0] + ")", ())
        return None

    def arg_sql(self, node: ast.AST) -> tuple[str, tuple, bool]:
        """An argument of an SQL function or operator: an expression when it is one, else a literal or run-time part."""
        if isinstance(node, ast.Starred):
            self.use(node.value)
            return marker(src(node)), (), False
        v = self.sxv(node)
        if v is not None:
            return v.sql, v.froms, v.agg
        return self.pv(node), (), False

    def absorb(self, sel: Sel) -> None:
        for r in sel.roots:
            self.cx.done_roots.add(r) if self.emit and False else None
        self._absorbed = getattr(self, "_absorbed", frozenset()) | sel.roots

    _absorbed: frozenset = frozenset()

    # ---- calls -----------------------------------------------------------------------------------------------------
    def root(self, call: ast.Call) -> frozenset:
        nid = id(call)
        if nid not in self.cx.seen_roots:
            self.cx.seen_roots[nid] = f"{self.mod.rel}:{call.lineno}"
            self.cx.stats.seen += 1
        return frozenset([nid])

    def cols_of(self, v) -> list[Ex] | None:
        if isinstance(v, Ent):
            t = v.table
            if not t.cols:
                return [Ex(f"{v.ref}.*", ((t, v.alias),), ent=v)]
            return [Ex(f"{v.ref}.{c.name}", ((t, v.alias),), ent=v) for c in t.cols.values()]
        if isinstance(v, Sub):
            return [Ex(f"{v.name}.*", ())]
        e = self.as_ex(v)
        return [e] if e is not None else None

    def select_args(self, call: ast.Call) -> tuple[list, int, str]:
        cols, conf, note = [], HIGH, ""
        args = list(call.args)
        if len(args) == 1 and isinstance(args[0], (ast.List, ast.Tuple)):
            args = list(args[0].elts)       # 1.x `select([a, b])`
        for a in args:
            if isinstance(a, ast.Starred):
                self.use(a.value)
                cols.append(Ex(marker(src(a)), ()))
                conf = MEDIUM
                continue
            v = self.sxv(a) if isinstance(a, (ast.Compare, ast.BinOp, ast.UnaryOp)) else self.ev(a)
            got = self.cols_of(v)
            if got is None:
                cols.append(Ex(marker(src(a)), ()))
                conf, note = MEDIUM, "a selected column could not be resolved and is shown as a run-time part"
            else:
                cols.extend(got)
        return cols, conf, note

    def ev_call(self, call: ast.Call):
        fn = call.func
        cx = self.cx
        name = self.sa_name(fn)
        if name:
            return self.sa_call(call, name)
        if isinstance(fn, ast.Attribute):
            method = fn.attr
            # A write-only collection builds a scoped SELECT without fetching any rows yet.
            if (method == "select" and not call.args and not call.keywords and isinstance(fn.value, ast.Attribute)
                    and isinstance(fn.value.value, ast.Name)):
                owner = fn.value.value.id
                obj = self.env.get(owner)
                rel = obj.table.rels.get(fn.value.attr) if isinstance(obj, InstV) else None
                if rel and rel.lazy == "write_only":
                    join = cx.index.rel_join(rel)
                    if not join or join[2] != "o2m" or len(join[1]) != 1:
                        return None
                    target, ((key, fk),), _ = join
                    condition = Ex(f"{target.name}.{fk} = {marker(f'{owner}.{key}')}")
                    return Sel((Op("cols", self.cols_of(Ent(target))), Op("where", [condition])), self.root(call), MEDIUM)
            recv = self.ev(fn.value)
            if isinstance(recv, CondL) and isinstance(fn.value, ast.Name):
                return self.cond_list_call(call, fn.value.id, recv, method)
            if recv is None and method in self.bound and isinstance(self.ev_attr(fn), Ent):
                self.args_use(call)             # `self.model(**data)`: a new row of the bound model
                t = self.bound[method]
                return InstV(t, per_iter=self.loop) if t.cls is not None else None
            if recv is None and method[:1].isupper() and isinstance(fn.value, ast.Name) and fn.value.id not in self.env:
                table = cx.index.entity(self.mod, dotted(fn))
                if table is not None and table.cls is not None:
                    self.args_use(call)
                    return InstV(table, per_iter=self.loop)
            if recv is None and isinstance(fn.value, ast.Name) and fn.value.id in ("self", "cls") and self.cls is not None:
                # a method of this class that is handed a statement and returns it refined (`stmt = self._filters(stmt, ...)`):
                # read like a module-level helper, so the filters it adds under conditions stay as optional filters
                fn_def = self.cls.methods.get(method)
                if fn_def is not None and _runs_params(fn_def):
                    return self.run_by_helper(call, fn_def)
                if fn_def is not None and any(isinstance(a, ast.Name) and isinstance(self.env.get(a.id), Sel)
                                              for a in list(call.args) + [k.value for k in call.keywords]):
                    return self.call_function(call, self.cls.mod, fn_def, self.cls)
            if isinstance(recv, NS) and recv.kind == "func":
                return self.func_call(call, method)
            if isinstance(recv, NS):
                return self.sa_call(call, method)
            if isinstance(recv, Sel):
                return self.sel_call(call, recv, method)
            if isinstance(recv, tuple) and recv and recv[0] == "load" and (method in EAGER or method in OTHER_LOADS or method == "options"):
                # `selectinload(A.b).selectinload(B.c)`, `.options(...)` on a loader: every link is its own load
                more = [self.load_option(call, method)] if method != "options" else [self.ev(a) for a in call.args]
                return ("load", recv[1], recv[2], (recv[3] if len(recv) > 3 else []) + [m for m in more if isinstance(m, tuple) and m[:1] == ("load",)])
            if isinstance(recv, AltV):
                got = [self.sel_call(call, x, method) for x in recv.items]
                return AltV(got) if all(isinstance(x, Sel) for x in got) else next((x for x in got if x is not None), None)
            if isinstance(recv, Ex):
                return self.ex_call(call, recv, method)
            if isinstance(recv, RelV):
                return self.rel_call(call, recv, method)
            if isinstance(recv, Ent):
                return self.ent_call(call, recv, method)
            if isinstance(recv, Sub):
                if method in ("alias",):
                    return recv
                self.args_use(call)
                return None
            if isinstance(recv, ResV):
                self.args_use(call)
                if method in ("first", "one", "one_or_none", "scalar_one", "scalar_one_or_none", "scalar", "fetchone"):
                    e = recv.elem
                    return InstV(e.table, origin=e.origin, per_iter=self.loop, conf=e.conf) if isinstance(e, InstV) else None
                return recv if method in RESULT else None
            if isinstance(recv, InstV):
                self.args_use(call)
                return None
            # an untyped receiver: a session, a connection, a repository
            if method in EXEC and call.args:
                return self.exec_call(call, method)
            if method == "query" and (call.args or True):
                return self.query_call(call)
            if method in ("get", "get_one") and len(call.args) >= 2:
                ent = self.ev(call.args[0])
                if isinstance(ent, Ent) and ent.table.pks():
                    return self.session_get(call, ent)
            if method in ("add", "add_all", "merge", "delete", "refresh", "bulk_save_objects", "bulk_insert_mappings",
                          "bulk_update_mappings") and call.args:
                got = self.session_write(call, method)
                if got is not NotImplemented:
                    return got
            return self.args_use(call, f"passed to {method}()")
        if isinstance(fn, ast.Name):
            nm = fn.id
            v = self.env.get(nm)
            if isinstance(v, ast.Lambda):
                return self.predicate(call, v)
            if nm == "str" and len(call.args) == 1 and not call.keywords and isinstance(call.args[0], ast.Call):
                compiled = call.args[0].func
                if isinstance(compiled, ast.Attribute) and compiled.attr == "compile":
                    stmt = self.ev(compiled.value)
                    if isinstance(stmt, Sel) and not stmt.query and all(k.arg in ("dialect", "bind") for k in call.args[0].keywords):
                        return Compiled(stmt)
                    return None
            if isinstance(v, Ent) or (v is None and nm not in self.env and cx.index.entity(self.mod, nm) is not None):
                ent = v if isinstance(v, Ent) else Ent(cx.index.entity(self.mod, nm))
                self.args_use(call)
                return InstV(ent.table, per_iter=self.loop) if ent.table.cls is not None else None
            if nm == "getattr" and len(call.args) == 2 and nm not in self.env:
                ent = self.ev(call.args[0])
                if isinstance(ent, Ent):
                    name = str_const(call.args[1])
                    if name is not None:
                        return self.ev_attr(ast.copy_location(ast.Attribute(value=call.args[0], attr=name, ctx=ast.Load()), call))
                    self.use(call.args[1])      # a column chosen at run time
                    return Ex(f"{ent.ref}.{marker(src(call.args[1]))}", ((ent.table, ent.alias),))
            if nm in ("list", "tuple", "set", "sorted", "iter", "reversed") and call.args:
                first = self.ev(call.args[0])
                if isinstance(first, Sel) and first.query:
                    self.execute(call.args[0], first, share=first)
                    ent = self.single_entity(first)
                    return ResV(InstV(ent.table, origin=first) if ent is not None else None)
                return first if isinstance(first, ResV) else None
            if nm not in self.env and nm in self.local_funcs:
                return self.call_function(call, self.mod, self.local_funcs[nm], env=self.env)
            if nm not in self.env:
                got = cx.project.resolve(self.mod, nm)
                if got is not None and got[0] == "func":
                    if _runs_params(got[2]):
                        return self.run_by_helper(call, got[2], method=False)
                    return self.call_function(call, got[1], got[2])
            return self.args_use(call, f"passed to {nm}()")
        if isinstance(fn, ast.Call) and isinstance(fn.func, ast.Attribute) and fn.func.attr == "op" and len(fn.args) == len(call.args) == 1:
            operator = str_const(fn.args[0])
            if operator in {"||", "+", "-", "*", "/", "%", "&", "|", "=", "<>", "<", ">", "<=", ">="}:
                left = self.sxv(fn.func.value)
                right, sources, agg = self.arg_sql(call.args[0])
                if left is not None:
                    return Ex(f"({left.sql} {operator} {right})", left.froms + sources, left.agg or agg)
                return None
        self.use(fn)
        self.args_use(call)
        return None

    def predicate(self, call: ast.Call, fn: ast.Lambda):
        """Read a callback in a fresh scope. Only SQL expressions flow back to the query."""
        names = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        params = set(names) | {a.arg for a in fn.args.kwonlyargs}
        if len(call.args) > len(names) or any(isinstance(a, ast.Starred) for a in call.args):
            return None
        env = {k: self.ev(v) for k, v in zip(names, call.args)}
        for kw in call.keywords:
            if kw.arg not in params or kw.arg in env:
                return None
            env[kw.arg] = self.ev(kw.value)
        if env.keys() != params or not any(isinstance(x, (Ent, Ex)) for x in env.values()):
            return None
        reader = SAWalker(self.cx, self.mod, None, "", env=env, emit=False, depth=self.depth + 1)
        return reader.sxv(fn.body)

    def cond_list_call(self, call: ast.Call, name: str, lst: "CondL", method: str):
        """`conds.append(M.a == x)` / `conds.extend([...])`: the list with the condition added (rebound to its name).
        Anything else done to the list, or an item that is not a condition, makes it unknown."""
        items = None
        if method == "append" and len(call.args) == 1:
            items = [call.args[0]]
        elif method == "extend" and len(call.args) == 1 and isinstance(call.args[0], (ast.List, ast.Tuple)):
            items = list(call.args[0].elts)
        got = [self.sx(i) for i in items] if items is not None else None
        if got is not None and all(isinstance(e, Ex) for e in got):
            self.env[name] = CondL(lst.items + tuple((e, False) for e in got))
        else:
            self.args_use(call)
            self.env.pop(name, None)
        return None

    def args_use(self, call: ast.Call, how: str = ""):
        """Evaluate a call's arguments. A 2.0 statement handed to code we cannot read is either run there (a session
        or connection goes with it, or the receiver is one) or refined and handed back: then the result is the
        statement with what was added as a run-time part."""
        vals = [(a, self.ev(a)) for a in call.args] + [(k.value, self.ev(k.value)) for k in call.keywords]
        stmts = [(n, v) for n, v in vals if isinstance(v, Sel) and v.kind == "select" and not v.query]
        refined = None
        if how.startswith("passed") and len(stmts) == 1 and not _has_session(call):
            callee = how[len("passed to "):]
            refined = stmts[0][1].add(Op("where", [Ex(marker(f"what {callee} adds"), ())]), MEDIUM,
                                      f"refined by {callee}, which we could not read: what it adds is a run-time part")
            refined.state = stmts[0][1].state
        for n, v in vals:
            if refined is not None and v is stmts[0][1]:
                continue
            self.consume(n, v, how)
        return refined

    def run_by_helper(self, call: ast.Call, fn_def, method: bool = True):
        """A statement handed to a helper of the project that sends it (`self._fetch(stmt)`, `_execute_many(db, stmt,
        rows)`): the site is the call, with what the helper may add said."""
        names = [a.arg for a in list(fn_def.args.posonlyargs) + list(fn_def.args.args)][1 if method else 0:]
        runs = _runs_params(fn_def)
        given = [(names[i] if i < len(names) else "", a) for i, a in enumerate(call.args)] + [(k.arg or "", k.value) for k in call.keywords]
        for name, node in given:
            v = self.ev(node)
            if isinstance(v, Sub):
                v = v.sel
            if isinstance(v, (Sel, AltV)) and name in runs:
                for x in v.items if isinstance(v, AltV) else [v]:
                    if not x.query and not x.state["emitted"]:
                        note = f"statement passed to {fn_def.name}(), which runs it and may add options, filters or paging"
                        self.execute(call, x.add(Op("note"), MEDIUM, note) if x.kind == "select" else x, share=x)
            else:
                self.consume(node, v, f"passed to {fn_def.name}()")
        got = SAWalker(self.cx, self.mod, None, "", emit=False).ann(fn_def.returns) if fn_def.returns is not None else None
        if isinstance(got, InstV):
            got.per_iter = self.loop
        return got

    def call_function(self, call: ast.Call, mod: Mod, fn_def, cls: Cls | None = None, env: dict | None = None):
        """A helper of the project that builds and returns a statement: read once for what it returns."""
        cx = self.cx
        pos = [self.ev(a) for a in call.args]
        kws = {k.arg: self.ev(k.value) for k in call.keywords if k.arg}
        if self.emit and self.loop and cls is None and SETTINGS["orm_lazy_loads"]:
            self.note_row_call(call, mod, fn_def, pos, kws)
        typed = any(isinstance(v, (Sel, Ent, Sub)) for v in pos + list(kws.values()))
        if self.depth >= SETTINGS["orm_helper_depth"] or id(fn_def) in cx.stack:
            got = None
        else:
            key = id(fn_def)
            if not typed and key in cx.cache:
                got = cx.cache[key]
            else:
                names = [a.arg for a in list(fn_def.args.posonlyargs) + list(fn_def.args.args)]
                if cls is not None and names and names[0] in ("self", "cls"):
                    names = names[1:]
                preset = {names[i]: v for i, v in enumerate(pos) if i < len(names) and v is not None}
                preset.update({k: v for k, v in kws.items() if v is not None})
                cx.stack.append(id(fn_def))
                try:
                    w = SAWalker(cx, mod, cls, "", func=fn_def, env=dict(env) if env else None, emit=False, depth=self.depth + 1, preset=preset,
                                 bound=self.bound if cls is self.cls else None)
                    try:
                        w.run(fn_def.body)
                    except RecursionError:
                        pass
                    vals = [v for v in w.returns if v is not None]
                    got = vals[0] if len(vals) == 1 and len(w.returns) == 1 else None
                    if got is None and vals and all(isinstance(v, TupV) and not any(isinstance(x, Ent) for x in v.items) for v in vals):
                        got = vals[0]
                    if got is None and vals and all(isinstance(v, Sel) for v in vals):
                        first = vals[0]
                        got = Sel(first.ops, frozenset().union(*[v.roots for v in vals]), max(first.conf, MEDIUM),
                                  first.notes + ("built by a helper with several return paths: the first is shown",), first.query, first.kind, first.table)
                finally:
                    cx.stack.pop()
                if not typed:
                    cx.cache[key] = got
        absorbed = isinstance(got, (Sel, Sub, TupV))
        for node, v in list(zip(call.args, pos)) + [(k.value, kws.get(k.arg)) for k in call.keywords if k.arg]:
            if isinstance(v, Sel) and not absorbed:
                self.consume(node, v, f"passed to {fn_def.name}()")
        if isinstance(got, Sel):
            got = Sel(got.ops, got.roots, got.conf, got.notes, got.query, got.kind, got.table)
        elif isinstance(got, TupV):
            got = TupV([Sel(x.ops, x.roots, x.conf, x.notes, x.query, x.kind, x.table) if isinstance(x, Sel) else x for x in got.items])
        if got is None and not absorbed:
            passed = [v for v in pos + list(kws.values()) if isinstance(v, Sel) and v.kind == "select" and not v.query]
            if len(passed) == 1 and not _has_session(call):
                return passed[0]        # consumed above with the note that the helper may refine it
        if got is None and fn_def.returns is not None:
            got = SAWalker(cx, mod, None, "", emit=False).ann(fn_def.returns)
            if isinstance(got, InstV):
                got.per_iter = self.loop
        return got

    def note_row_call(self, call: ast.Call, mod: Mod, fn_def, pos: list, kws: dict) -> None:
        """Remember a call that hands a module-level function the row of this function's loop itself (not an object
        reached from it). One call is followed: the function's own calls are not."""
        params = list(fn_def.args.posonlyargs) + list(fn_def.args.args)
        names = [a.arg for a in params] + [a.arg for a in fn_def.args.kwonlyargs]
        pairs = [(params[i].arg, v) for i, v in enumerate(pos) if i < len(params)] + [(k, v) for k, v in kws.items() if k in names]
        for name, v in pairs:
            if not isinstance(v, InstV) or v.per_call or "." in v.name or not (v.per_iter and self.loop >= v.per_iter):
                continue
            got = self.cx.row_calls.setdefault(id(fn_def), (mod, fn_def, {}))[2]
            table, calls = got.setdefault(name, (v.table, []))
            calls.append((v.origin if table is v.table else False, f"{self.mod.rel}:{call.lineno}"))

    # -- constructs -------------------------------------------------------------------------------------------
    def sa_call(self, call: ast.Call, name: str):
        args = call.args
        if name == "select":
            cols, conf, note = self.select_args(call)
            return Sel((Op("cols", cols),), self.root(call) | self._take(), conf, (note,) if note else ())
        if name in ("insert", "update", "delete") and args:
            ent = self.ev(args[0])
            if isinstance(ent, Ent):
                return Sel((), self.root(call), HIGH, (), False, name, ent.table)
            if self.emit:
                self.root(call)
                self.cx.root_reason.setdefault(id(call), f"{name}() of a table that is not a model or Table() found in the repository")
            return None
        if name in ("and_", "or_"):
            parts = []
            for a in args:
                lst = self.ev(a.value) if isinstance(a, ast.Starred) and name == "and_" else None
                if isinstance(lst, CondL):
                    parts += [(e.sql, e.froms, e.agg) for e in lst.exs()]
                elif isinstance(a, ast.Starred) and name == "and_":
                    self.consume(a.value, lst)
                    parts.append((marker(src(a)), (), False))
                else:
                    parts.append(self.arg_sql(a))
            parts = [p for p in parts if p[0]]
            if not parts:
                return Ex("TRUE" if name == "and_" else "FALSE", ())
            joiner = " AND " if name == "and_" else " OR "
            return Ex("(" + joiner.join(p[0] for p in parts) + ")", sum((p[1] for p in parts), ()), any(p[2] for p in parts))
        if name == "not_" and args:
            s, f, a = self.arg_sql(args[0])
            return Ex(f"NOT ({s})", f, a)
        if name in ("desc", "asc", "nullslast", "nullsfirst", "nulls_last", "nulls_first") and args:
            s, f, a = self.arg_sql(args[0])
            suffix = {"desc": " DESC", "asc": " ASC", "nullslast": " NULLS LAST", "nulls_last": " NULLS LAST",
                      "nullsfirst": " NULLS FIRST", "nulls_first": " NULLS FIRST"}[name]
            return Ex(s + suffix, f, a)
        if name == "distinct" and args:
            s, f, a = self.arg_sql(args[0])
            return Ex(f"DISTINCT {s}", f, a)
        if name == "text" and args:
            s = str_const(args[0])
            return Ex(s if s is not None else marker(src(args[0])), ())
        if name in ("literal", "bindparam") and args:
            return Ex(self.pv(args[0]) if name == "literal" else marker(str_const(args[0]) or src(args[0])), ())
        if name in ("literal_column", "column") and args and str_const(args[0]):
            return Ex(str_const(args[0]), ())
        if name in ("null", "true", "false"):
            return Ex(name.upper(), ())
        if name == "tuple_":
            parts = [self.arg_sql(a) for a in args]
            return Ex("(" + ", ".join(p[0] for p in parts) + ")", sum((p[1] for p in parts), ()))
        if name == "exists":
            if args:
                v = self.ev(args[0])
                if isinstance(v, Sel):
                    self.absorb(v)
                    return Ex("EXISTS (" + self.build(v)[0] + ")", ())
                parts = [self.arg_sql(a) for a in args]
                sel = Sel((Op("cols", [Ex(p[0], p[1]) for p in parts]),), self.root(call), HIGH, ())
                sel.kind = "exists"
                return sel
            sel = Sel((Op("cols", [Ex("1", ())]),), self.root(call), HIGH, ())
            sel.kind = "exists"
            return sel
        if name == "between" and len(args) == 3 and not call.keywords:
            (x, xf, xa), (low, lf, la), (high, hf, ha) = [self.arg_sql(a) for a in args]
            return Ex(f"{x} BETWEEN {low} AND {high}", xf + lf + hf, xa or la or ha)
        if name == "cast" and len(args) >= 2:
            s, f, a = self.arg_sql(args[0])
            tn = TYPES.get(((dotted(args[1].func) if isinstance(args[1], ast.Call) else dotted(args[1])) or "").split(".")[-1])
            return Ex(f"CAST({s} AS {tn})" if tn else s, f, a)
        if name == "case":
            whens = []
            froms: tuple = ()
            for a in args:
                items = a.elts if isinstance(a, (ast.Tuple, ast.List)) else None
                if items and len(items) == 2 and not isinstance(items[0], (ast.Tuple, ast.List)):
                    c, v = self.arg_sql(items[0]), self.arg_sql(items[1])
                    whens.append(f"WHEN {c[0]} THEN {v[0]}")
                    froms += c[1] + v[1]
                elif items:
                    for pair in items:
                        if isinstance(pair, (ast.Tuple, ast.List)) and len(pair.elts) == 2:
                            c, v = self.arg_sql(pair.elts[0]), self.arg_sql(pair.elts[1])
                            whens.append(f"WHEN {c[0]} THEN {v[0]}")
                            froms += c[1] + v[1]
            if not whens:
                self.args_use(call)
                return Ex(marker(src(call)), ())
            el = kwarg(call, "else_")
            tail = f" ELSE {self.arg_sql(el)[0]}" if el is not None else ""
            return Ex("CASE " + " ".join(whens) + tail + " END", froms)
        if name == "aliased" and args:
            v = self.ev(args[0])
            if isinstance(v, Ent):
                nm = str_const(kwarg(call, "name")) or (str_const(args[1]) if len(args) > 1 else None)
                if not nm:
                    self.cx.anon += 1
                    nm = f"{v.table.name}_{1 + sum(1 for x in self.env.values() if isinstance(x, Ent) and x.table is v.table and x.alias)}"
                return Ent(v.table, nm)
            if isinstance(v, Sub):
                return v
            return None
        if name in EAGER or name in OTHER_LOADS:
            return self.load_option(call, name)
        if name == "extract" and len(args) >= 2 and str_const(args[0]):
            s, f, a = self.arg_sql(args[1])
            return Ex(f"EXTRACT({str_const(args[0]).upper()} FROM {s})", f, a)
        if name in ("union", "union_all", "intersect", "except_") and args:
            v = self.ev(args[0])
            for a in args[1:]:
                o = self.ev(a)
                if isinstance(o, Sel):
                    self.absorb(o)
            if isinstance(v, Sel):
                return v.add(Op("setop", name), MEDIUM, f"{name}(): only the first statement is shown", roots=self._take())
            return None
        if name == "Index" and len(args) > 1 and all(isinstance(a, ast.Attribute) for a in args[1:]):
            # A standalone Core Index is associated with the table through its column expressions.
            owners = [self.ev(a.value) for a in args[1:]]
            table = owners[0].table if isinstance(owners[0], Ent) else None
            if table and table.source == "table" and all(
                isinstance(owner, Ent) and owner.table is table and table.col(a.attr)
                for owner, a in zip(owners, args[1:])
            ):
                self.cx.index._table_args(table, [call], self.mod)
            return None
        if name == "Table" and id(call) in self.cx.index.core:
            return Ent(self.cx.index.core[id(call)])
        if name in ("table", "Table") and args and str_const(args[0]):
            # a lightweight table written in place (migrations: `sa.table("task_instance", sa.column("id"), ...)`)
            t = SATable(str_const(args[0]), f"{self.mod.rel}:{call.lineno}")
            for a in args[1:]:
                if isinstance(a, ast.Call) and (dotted(a.func) or "").split(".")[-1] in ("column", "Column") and a.args and str_const(a.args[0]):
                    t.cols[str_const(a.args[0])] = SACol(str_const(a.args[0]), str_const(a.args[0]))
            return Ent(t)
        if name in ("Session", "AsyncSession", "sessionmaker", "create_engine", "create_async_engine", "MetaData", "Table", "Column",
                    "Index", "ForeignKey", "relationship", "mapped_column", "inspect", "object_session", "event"):
            self.args_use(call)
            return None
        if name == "func":
            return NS("func")
        self.args_use(call)
        return None

    def _take(self) -> frozenset:
        got = self._absorbed
        self._absorbed = frozenset()
        return got

    def func_call(self, call: ast.Call, name: str) -> Ex:
        if name.lower() == "cast" and len(call.args) == 2:
            return self.sa_call(call, "cast")
        parts = [self.arg_sql(a) for a in call.args]
        froms = sum((p[1] for p in parts), ())
        agg = name.lower() in ("count", "sum", "avg", "min", "max", "array_agg", "string_agg", "group_concat", "json_agg", "jsonb_agg",
                               "bool_or", "bool_and", "every", "percentile_cont", "percentile_disc", "stddev", "variance")
        if name.lower() == "count" and not parts:
            return Ex("COUNT(*)", (), True)
        if name.lower() == "now":
            return Ex("CURRENT_TIMESTAMP", ())
        return Ex(f"{name.upper()}({', '.join(p[0] for p in parts)})", froms, agg or any(p[2] for p in parts))

    def ex_call(self, call: ast.Call, e: Ex, m: str):
        args = call.args
        one = (lambda: self.arg_sql(args[0])) if args else None
        if m == "label" and args:
            return Ex(e.sql, e.froms, e.agg, str_const(args[0]) or "", e.ent)
        if m in ("desc", "asc", "nulls_last", "nulls_first", "nullslast", "nullsfirst"):
            return Ex(e.sql + {"desc": " DESC", "asc": " ASC"}.get(m, " NULLS LAST" if "last" in m else " NULLS FIRST"), e.froms, e.agg)
        if m in ("in_", "not_in", "notin_") and args:
            neg = "NOT " if m != "in_" else ""
            a = args[0]
            ok, v = const(a)
            if ok and isinstance(v, list) and all(sql_literal(x) is not None for x in v):
                return Ex(f"{e.sql} {neg}IN ({', '.join(sql_literal(x) for x in v) or 'NULL'})", e.froms, e.agg)
            val = self.ev(a)
            if isinstance(val, Sub):
                return Ex(f"{e.sql} {neg}IN (SELECT * FROM {val.name})" if val.cte else f"{e.sql} {neg}IN ({self.build(val.sel)[0]})", e.froms, e.agg)
            if isinstance(val, Sel):
                self.absorb(val)
                return Ex(f"{e.sql} {neg}IN ({self.build(val)[0]})", e.froms, e.agg)
            return Ex(f"{e.sql} {neg}IN ({marker(src(a))})", e.froms, e.agg)
        if m in ("is_", "is_not", "isnot") and args:
            s = self.arg_sql(args[0])[0]
            return Ex(f"{e.sql} IS {'NOT ' if m != 'is_' else ''}{s}", e.froms, e.agg)
        if m in ("like", "not_like", "notlike") and args:
            return Ex(f"{e.sql} {'NOT ' if m != 'like' else ''}LIKE {one()[0]}", e.froms, e.agg)
        if m in ("ilike", "not_ilike", "notilike") and args:
            return Ex(f"LOWER({e.sql}) {'NOT ' if m != 'ilike' else ''}LIKE LOWER({one()[0]})", e.froms, e.agg)
        if m in ("contains", "startswith", "endswith", "icontains", "istartswith", "iendswith") and args:
            v = one()[0]
            auto = const(kwarg(call, "autoescape")) == (True, True)
            escape = str_const(kwarg(call, "escape")) or ("/" if auto else "")
            if escape and len(escape) != 1:
                return None
            if auto and (literal := str_const(args[0])) is not None:
                v = sql_literal("".join(escape + ch if ch in ("%", "_", escape) else ch for ch in literal))
            suffix = f" ESCAPE {sql_literal(escape)}" if escape else ""
            base = m.lstrip("i") if m[0] == "i" else m
            pat = {"contains": f"'%' || {v} || '%'", "startswith": f"{v} || '%'", "endswith": f"'%' || {v}"}[base]
            sql = f"LOWER({e.sql}) LIKE LOWER({pat})" if m[0] == "i" else f"{e.sql} LIKE {pat}"
            return Ex(sql + suffix, e.froms, e.agg)
        if m == "between" and len(args) >= 2:
            return Ex(f"{e.sql} BETWEEN {self.arg_sql(args[0])[0]} AND {self.arg_sql(args[1])[0]}", e.froms, e.agg)
        if m in ("is_distinct_from", "isnot_distinct_from", "is_not_distinct_from") and args:
            return Ex(f"{e.sql} IS {'NOT ' if 'not' in m else ''}DISTINCT FROM {one()[0]}", e.froms, e.agg)
        if m == "cast" and args:
            tn = TYPES.get(((dotted(args[0].func) if isinstance(args[0], ast.Call) else dotted(args[0])) or "").split(".")[-1])
            return Ex(f"CAST({e.sql} AS {tn})" if tn else e.sql, e.froms, e.agg)
        if m in ("distinct",):
            return Ex(f"DISTINCT {e.sql}", e.froms, e.agg)
        if m in ("self_group", "scalar_subquery", "as_scalar", "collate", "astext", "as_string", "as_integer", "as_boolean", "as_float",
                 "expression", "element", "prefix_with"):
            return e
        if m == "filter" and args:        # func.count(x).filter(cond)
            c = self.arg_sql(args[0])
            return Ex(f"{e.sql} FILTER (WHERE {c[0]})", e.froms + c[1], e.agg)
        if m == "over":
            self.args_use(call)
            parts = []
            pb, ob = kwarg(call, "partition_by"), kwarg(call, "order_by")
            for kw_, node in (("PARTITION BY", pb), ("ORDER BY", ob)):
                if node is not None:
                    items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
                    parts.append(kw_ + " " + ", ".join(self.arg_sql(i)[0] for i in items))
            return Ex(f"{e.sql} OVER ({' '.join(parts)})", e.froms, False)
        if m in ("op", "bool_op") and args and str_const(args[0]):
            return Ex(e.sql + " " + str_const(args[0]), e.froms, e.agg)     # the next call supplies the right side
        if m in ("overlap", "contained_by") and args:     # PostgreSQL ARRAY / range operators
            return Ex(f"{e.sql} {'&&' if m == 'overlap' else '<@'} {one()[0]}", e.froms, e.agg)
        if m in ("any_", "all_"):
            return Ex(f"{m[:-1].upper()}({e.sql})", e.froms, e.agg)
        if m in ("__eq__", "__ne__") and args:
            return Ex(f"{e.sql} {'=' if m == '__eq__' else '<>'} {one()[0]}", e.froms, e.agg)
        self.args_use(call)
        return Ex(marker(src(call)), e.froms, e.agg)

    def rel_call(self, call: ast.Call, rv: RelV, m: str):
        """`Parent.children.any(cond)` / `Child.parent.has(cond)`: an EXISTS on the related table."""
        if m in ("any", "has"):
            j = self.cx.index.rel_join(rv.rel)
            crit = [self.arg_sql(a)[0] for a in call.args]
            for k in call.keywords:
                if k.arg and j is not None and j[0].col(k.arg) is not None:
                    crit.append(f"{j[0].name}.{j[0].col(k.arg).name} = {self.pv(k.value)}")
            if j is None:
                return Ex("EXISTS (" + marker(src(call)) + ")", ((rv.ent.table, rv.ent.alias),))
            target, pairs, _ = j
            on = [f"{rv.ent.ref}.{a} = {target.name}.{b}" for a, b in pairs]
            return Ex(f"EXISTS (SELECT 1 FROM {target.name} WHERE {' AND '.join(on + crit)})", ((rv.ent.table, rv.ent.alias),))
        if m in ("of_type", "and_"):
            return rv
        self.args_use(call)
        return None

    def ent_call(self, call: ast.Call, ent: Ent, m: str):
        """Core `table.select() / insert() / update() / delete()`, `Model.query` style helpers, `alias()`."""
        if m == "select":
            sel = Sel((Op("cols", self.cols_of(ent)),), self.root(call))
            for a in call.args:
                c = self.arg_sql(a)
                sel = sel.add(Op("where", [Ex(c[0], c[1])]))
            return sel
        if m in ("insert", "update", "delete"):
            return Sel((), self.root(call), HIGH, (), False, m, ent.table)
        if m == "alias":
            return Ent(ent.table, str_const(call.args[0]) if call.args and str_const(call.args[0]) else f"{ent.table.name}_1")
        if m in ("join", "outerjoin") and call.args:
            self.args_use(call)
            return ent
        if ent.table.cls is not None:
            found = self.cx.project.find_method(ent.table.cls, m)
            if found is not None:
                return self.call_function(call, found[0].mod, found[1], found[0])
        self.args_use(call)
        return None

    def load_option(self, call: ast.Call, name: str):
        items = []
        for a in call.args:
            v = self.ev(a)
            if isinstance(v, RelV):
                items.append(v)
        for k in call.keywords:
            self.use(k.value)
        return ("load", name, items)

    # -- chained methods on a statement ------------------------------------------------------------------------
    def conds(self, call: ast.Call) -> list[Ex]:
        out = []
        for a in call.args:
            if isinstance(a, ast.Starred):
                lst = self.ev(a.value)
                if isinstance(lst, CondL):
                    out += lst.exs()
                    continue
                self.consume(a.value, lst)
                out.append(Ex(marker(src(a)), ()))
                continue
            s, f, agg = self.arg_sql(a)
            out.append(Ex(s, f, agg))
        return out

    def primary(self, sel: Sel) -> Ent | None:
        """The entity filter_by() and relationship joins refer to: the last joined entity, else the first selected."""
        last = None
        for op in sel.ops:
            if op.kind == "join" and isinstance(op.data[1], Ent):
                last = op.data[1]
        if last is not None:
            return last
        return self.first_entity(sel)

    def first_entity(self, sel: Sel) -> Ent | None:
        if sel.table is not None:
            return Ent(sel.table)
        for op in sel.ops:
            if op.kind == "cols":
                for c in op.data:
                    if c.ent is not None:
                        return c.ent
                for c in op.data:
                    if c.froms:
                        return Ent(c.froms[0][0], c.froms[0][1])
            if op.kind == "from" and isinstance(op.data, Ent):
                return op.data
        return None

    def single_entity(self, sel: Sel) -> Ent | None:
        ents = []
        for op in sel.ops:
            if op.kind == "cols":
                ents = []
                for c in op.data:
                    if c.ent is None:
                        return None
                    if c.ent.table not in [e.table for e in ents]:
                        ents.append(c.ent)
        return ents[0] if len(ents) == 1 and ents[0].table.cls is not None else None

    def sel_call(self, call: ast.Call, sel: Sel, m: str):
        args = call.args
        if sel.kind in ("insert", "update", "delete"):
            return self.dml_call(call, sel, m)
        if m in ("where", "filter", "having", "where_all"):
            c = self.conds(call)
            return sel.add(Op("having" if m == "having" else "where", c, line=call.lineno), roots=self._take()) if c else sel
        if m == "filter_by":
            ent = self.primary(sel)
            out = []
            conf = None
            for k in call.keywords:
                if k.arg is None:
                    out.append(Ex(marker("**" + src(k.value)), ()))
                    continue
                col = ent.table.col(k.arg) if ent is not None else None
                if col is None:
                    out.append(Ex(marker(f"{k.arg} = {src(k.value)}"), ()))
                    conf = MEDIUM
                else:
                    v = self.pv(k.value)
                    out.append(Ex(f"{ent.ref}.{col.name} IS NULL" if v == "NULL" else f"{ent.ref}.{col.name} = {v}", ((ent.table, ent.alias),)))
            return sel.add(Op("where", out), conf) if out else sel
        if m in ("join", "outerjoin", "join_from", "outerjoin_from"):
            jargs = list(args)
            left = None
            if m.endswith("_from") and jargs:
                left = self.ev(jargs.pop(0))
            if not jargs:
                return sel
            target = self.ev(jargs[0])
            on = None
            on_node = jargs[1] if len(jargs) > 1 else kwarg(call, "onclause")
            if on_node is not None:
                s = self.arg_sql(on_node)
                on = s[0]
                if isinstance(self.ev(on_node), RelV):
                    on = None
                    target_rel = self.ev(on_node)
                    return sel.add(Op("join", (self._outer(call, m), target if isinstance(target, Ent) else target_rel, None, target_rel)))
            ok, isouter = const(kwarg(call, "isouter"))
            ok2, full = const(kwarg(call, "full"))
            kind = "FULL OUTER JOIN" if ok2 and full else ("LEFT OUTER JOIN" if m.startswith("outer") or (ok and isouter) else "JOIN")
            if isinstance(target, (Ent, RelV, Sub)):
                _ = left
                return sel.add(Op("join", (kind, target, on, target if isinstance(target, RelV) else None), line=call.lineno), roots=self._take())
            return sel.add(Op("join", (kind, None, marker(src(jargs[0])), None)), MEDIUM, "a join target could not be resolved and is shown as a run-time part")
        if m == "select_from" and args:
            v = self.ev(args[0])
            if isinstance(v, (Ent, Sub)):
                return sel.add(Op("from", v))
            return sel.add(Op("from", marker(src(args[0]))), MEDIUM)
        if m in ("order_by", "group_by"):
            if m == "order_by" and len(args) == 1 and isinstance(args[0], ast.Constant) and args[0].value is None:
                return sel.add(Op("order", None))
            items = []
            for a in args:
                if isinstance(a, ast.Starred):
                    self.use(a.value)
                    items.append(marker(src(a)))
                    continue
                s = str_const(a)
                if s is not None:
                    ent = self.primary(sel)
                    col = ent.table.col(s.split()[0]) if ent is not None else None
                    items.append((f"{ent.ref}.{col.name}" + s[len(s.split()[0]):]) if col is not None else s)
                    continue
                v = self.ev(a) if not isinstance(a, (ast.Compare, ast.BinOp, ast.UnaryOp)) else self.sx(a)
                if isinstance(v, Ent):
                    items.extend(f"{v.ref}.{c.name}" for c in v.table.pks()) if m == "group_by" else items.append(marker(src(a)))
                    continue
                e = self.as_ex(v)
                items.append(e.sql if e is not None else marker(src(a)))
            return sel.add(Op("order" if m == "order_by" else "group", items, line=call.lineno))
        if m in ("limit", "offset") and args:
            return sel.add(Op(m, self.pv(args[0])))
        if m == "slice" and len(args) >= 2:
            return sel.add(Op("slice", (self.pv(args[0]), self.pv(args[1]))))
        if m == "distinct":
            on = [self.arg_sql(a)[0] for a in args]
            return sel.add(Op("distinct", on))
        if m == "options":
            loads = []
            for a in args:
                loads += _loads(self.ev(a))
            return sel.add(Op("options", loads)) if loads else sel
        if m in ("with_only_columns", "with_entities", "add_columns"):
            cols, conf, note = self.select_args(call)
            return sel.add(Op("addcols" if m == "add_columns" else "cols", cols), conf, note)
        if m == "with_for_update":
            ok, skip = const(kwarg(call, "skip_locked"))
            ok2, nowait = const(kwarg(call, "nowait"))
            return sel.add(Op("lock", " FOR UPDATE" + (" SKIP LOCKED" if ok and skip else "") + (" NOWAIT" if ok2 and nowait else "")))
        if m in ("subquery", "cte", "alias", "lateral"):
            nm = (str_const(args[0]) if args else None) or str_const(kwarg(call, "name"))
            if not nm:
                nm = "anon_1"
            self.absorb(sel)
            return Sub(sel, nm, cte=m == "cte")
        if m in ("scalar_subquery", "as_scalar", "label") and not (sel.query and m == "label" and False):
            self.absorb(sel)
            return Sub(sel, "anon_1", scalar=True)
        if m == "exists":
            if sel.query and not args:
                self.absorb(sel)
                return Ex("EXISTS (" + self.build(sel)[0] + ")", ())
            self.absorb(sel)
            return Ex("EXISTS (" + self.build(sel)[0] + ")", ())
        if m == "correlate" or m == "correlate_except":
            self.args_use(call)
            return sel
        if m in ("union", "union_all", "intersect", "except_"):
            for a in args:
                o = self.ev(a)
                if isinstance(o, Sel):
                    self.absorb(o)
            return sel.add(Op("setop", m), MEDIUM, f"{m}(): only the first statement is shown", roots=self._take())
        if sel.query:
            got = self.query_terminal(call, sel, m)
            if got is not NotImplemented:
                return got
        if m in SEL_METHODS:
            self.args_use(call)
            return sel
        self.args_use(call)
        for r in sel.roots:
            self.cx.root_reason.setdefault(r, "a method we do not know was called on the statement")
        return None

    @staticmethod
    def _outer(call: ast.Call, m: str) -> str:
        ok, isouter = const(kwarg(call, "isouter"))
        return "LEFT OUTER JOIN" if m.startswith("outer") or (ok and isouter) else "JOIN"

    def dml_call(self, call: ast.Call, sel: Sel, m: str):
        if m in ("where", "filter"):
            c = self.conds(call)
            return sel.add(Op("where", c), roots=self._take()) if c else sel
        if m == "filter_by":
            out = []
            for k in call.keywords:
                col = sel.table.col(k.arg) if k.arg else None
                out.append(Ex(f"{sel.table.name}.{col.name} = {self.pv(k.value)}" if col is not None else marker(f"{k.arg} = {src(k.value)}"), ()))
            return sel.add(Op("where", out))
        if m == "values":
            pairs = []
            conf = None
            for k in call.keywords:
                if k.arg is None:
                    pairs.append((marker("**" + src(k.value)), ""))
                    conf = MEDIUM
                    continue
                col = sel.table.col(k.arg)
                pairs.append((col.name if col is not None else k.arg, self.arg_sql(k.value)[0]))
            for a in call.args:
                if isinstance(a, ast.Dict):
                    for kk, vv in zip(a.keys, a.values):
                        nm = str_const(kk) if kk is not None else None
                        if nm is None and kk is not None:
                            e = self.as_ex(self.ev(kk))
                            nm = e.sql.split(".")[-1] if e is not None else None
                        if nm is None:
                            pairs.append((marker(src(kk) if kk is not None else "**"), ""))
                            conf = MEDIUM
                        else:
                            col = sel.table.col(nm)
                            pairs.append((col.name if col is not None else nm, self.arg_sql(vv)[0]))
                else:
                    self.use(a)
                    pairs.append((marker(src(a)), ""))
                    conf = MEDIUM
            return sel.add(Op("values", pairs), conf)
        if m == "returning":
            parts = [self.arg_sql(a)[0] if not isinstance(self.ev(a), Ent) else f"{sel.table.name}.*" for a in call.args]
            return sel.add(Op("returning", parts))
        if m in ("on_conflict_do_update", "on_conflict_do_nothing", "on_duplicate_key_update"):
            self.args_use(call)
            return sel.add(Op("conflict", m))
        if m == "from_select":
            self.args_use(call)
            return sel.add(Op("values", [(marker("columns of a SELECT"), "")]), MEDIUM)
        if m in SEL_METHODS:
            self.args_use(call)
            return sel
        self.args_use(call)
        return sel

    # -- executions -----------------------------------------------------------------------------------------------
    def exec_call(self, call: ast.Call, method: str):
        arg = call.args[0]
        v = self.ev(arg)
        for a in call.args[1:]:
            self.use(a)
        for k in call.keywords:
            self.use(k.value)
        if isinstance(v, Compiled):
            v = v.statement
            if v.kind == "insert" and not v.ops:
                if not v.table or not v.table.complete_core:
                    return None
                # A bare Core insert compiled to text before the driver sees parameters
                # has a bind per declared column. A normal execute() may use a subset.
                values = [(c.name, marker(c.name)) for c in v.table.cols.values()]
                v = v.add(Op("values", values))
        if isinstance(v, Sub):
            v = v.sel
        if isinstance(v, AltV):
            for x in v.items[:-1]:
                self.execute(call, x, share=x, params=len(call.args) > 1)
            v = v.items[-1]
        if isinstance(v, Sel):
            if v.kind == "exists":
                v = Sel(v.ops, v.roots, v.conf, v.notes, v.query, "select", v.table)
            self.execute(call, v, share=v, params=len(call.args) > 1)
            ent = self.single_entity(v) if v.kind == "select" else None
            elem = InstV(ent.table, origin=v) if ent is not None else None
            if method in ("scalar",):
                return InstV(ent.table, origin=v, per_iter=self.loop) if ent is not None else None
            return ResV(elem, v)
        if isinstance(v, Ex):
            return None
        cx = self.cx
        if not self.emit:
            return None
        looks_text = isinstance(arg, (ast.Constant, ast.JoinedStr)) or (isinstance(arg, ast.Call) and (dotted(arg.func) or "").split(".")[-1]
                                                                         in ("text", "format", "join", "DDL", "CreateTable", "DropTable"))
        if not looks_text and isinstance(arg, (ast.Name, ast.Call, ast.Attribute)) and ("sqlalchemy" in self.mod.text or "sqlmodel" in self.mod.text) \
                and id(call) not in cx.counted and not re.search(r"sql|query_str|text|raw|ddl", src(arg), re.I):
            cx.counted.add(id(call))
            cx.stats.seen += 1
            cx.stats.miss("execute() of a statement built outside the function (a parameter, an attribute or another module's helper)",
                          f"{self.mod.rel}:{call.lineno}")
        return None

    def query_call(self, call: ast.Call):
        """`session.query(...)`: only when its arguments are mapped things."""
        if not call.args:
            return None
        vals = []
        for a in call.args:
            v = self.sxv(a) if isinstance(a, (ast.Compare, ast.BinOp, ast.UnaryOp)) else self.ev(a)
            vals.append(v)
        if not any(isinstance(v, (Ent, Ex, Sub)) for v in vals):
            cx = self.cx
            if self.emit and ("sqlalchemy" in self.mod.text or "sqlmodel" in self.mod.text) and id(call) not in cx.counted \
                    and re.search(r"session|db\b|\bs\b", src(call.func), re.I):
                cx.counted.add(id(call))
                cx.stats.seen += 1
                cx.stats.miss("query() of something that is not a model or column found in the repository", f"{self.mod.rel}:{call.lineno}")
            return None
        cols = []
        conf = HIGH
        for a, v in zip(call.args, vals):
            got = self.cols_of(v)
            if got is None:
                cols.append(Ex(marker(src(a)), ()))
                conf = MEDIUM
            else:
                cols.extend(got)
        return Sel((Op("cols", cols),), self.root(call) | self._take(), conf, (), True)

    def query_terminal(self, call: ast.Call, sel: Sel, m: str):
        args = call.args
        ent = self.single_entity(sel)
        inst = (lambda: InstV(ent.table, origin=sel, per_iter=self.loop)) if ent is not None else (lambda: None)
        if m in ("all", "fetchall"):
            self.execute(call, sel, share=sel)
            return ResV(InstV(ent.table, origin=sel) if ent is not None else None, sel)
        if m in ("first", "one", "one_or_none", "scalar", "scalar_one", "scalar_one_or_none", "first_or_404", "one_or_404"):
            m = m.replace("_or_404", "")        # Flask-SQLAlchemy: the same statement, a 404 when it finds nothing
            q = sel.add(Op("limit", "1")) if m == "first" else sel
            self.execute(call, q, operation=m)
            return inst()
        if m == "count":
            sql, notes, conf = self.build(sel)
            self.site(call, sel, f"SELECT COUNT(*) AS count_1 FROM ({sql}) AS anon_1", "count", conf, notes)
            return None
        if m in ("get", "get_or_404") and args and ent is not None and ent.table.pks():
            pk = ent.table.pks()[0]
            q = sel.add(Op("where", [Ex(f"{ent.ref}.{pk.name} = {self.pv(args[0])}", ())]))
            self.execute(call, q, operation="get")
            return inst()
        if m in ("delete", "update") and ent is not None or (m in ("delete", "update") and self.first_entity(sel) is not None):
            e = ent or self.first_entity(sel)
            d = Sel(tuple(o for o in sel.ops if o.kind == "where"), sel.roots, sel.conf, sel.notes, False, m, e.table)
            if m == "update" and args:
                fake = ast.Call(func=call.func, args=[args[0]], keywords=[])
                ast.copy_location(fake, call)
                d = self.dml_call(fake, d, "values")
            self.execute(call, d)
            return None
        if m == "exists":
            return NotImplemented
        if m in ("yield_per", "populate_existing", "enable_eagerloads", "execution_options", "autoflush", "params"):
            self.args_use(call)
            return sel
        if m == "paginate":
            self.args_use(call)
            q = sel.add(Op("limit", marker("per_page"))).add(Op("offset", marker("(page - 1) * per_page")))
            self.execute(call, q, operation="select")
            return ResV(InstV(ent.table, origin=sel) if ent is not None else None, sel)
        return NotImplemented

    def session_get(self, call: ast.Call, ent: Ent):
        t = ent.table
        pks = t.pks()
        sel = Sel((Op("cols", self.cols_of(ent)),), self.root(call))
        ok, v = const(call.args[1])
        if len(pks) == 1:
            sel = sel.add(Op("where", [Ex(f"{ent.ref}.{pks[0].name} = {self.pv(call.args[1])}", ())]))
        else:
            items = call.args[1].elts if isinstance(call.args[1], (ast.Tuple, ast.List)) and len(call.args[1].elts) == len(pks) else None
            sel = sel.add(Op("where", [Ex(f"{ent.ref}.{p.name} = " + (self.pv(items[i]) if items else marker(f"{src(call.args[1])}[{i}]")), ())
                                       for i, p in enumerate(pks)]))
        for k in call.keywords:
            if k.arg == "options":
                loads = []
                for a in (k.value.elts if isinstance(k.value, (ast.List, ast.Tuple)) else []):
                    loads += _loads(self.ev(a))
                if loads:
                    sel = sel.add(Op("options", loads))
        self.execute(call, sel, operation="get", extra_notes=["session.get(): no statement is sent when the object is already in the session"])
        return InstV(t, origin=sel, per_iter=self.loop)

    def session_write(self, call: ast.Call, method: str):
        cx = self.cx
        arg = call.args[0]
        v = self.ev(arg)
        if method in ("bulk_insert_mappings", "bulk_update_mappings") and isinstance(v, Ent):
            t = v.table
            for a in call.args[1:]:
                self.use(a)
            if method == "bulk_insert_mappings":
                sql = f"INSERT INTO {t.name} ({marker('keys of each mapping')}) VALUES ({marker('one row per mapping')})"
            else:
                pk = " AND ".join(f"{t.name}.{p.name} = {marker(p.name)}" for p in t.pks()) or marker("primary key")
                sql = f"UPDATE {t.name} SET {marker('column')} = {marker('value')} WHERE {pk}"
            self.raw(call, t, sql, "insert" if "insert" in method else "update", MEDIUM, [f"{method}(): one statement per batch"])
            return None
        table = v.table if isinstance(v, InstV) else None
        if table is None and isinstance(v, ResV) and isinstance(v.elem, InstV):
            table = v.elem.table
        if table is None and isinstance(arg, (ast.List, ast.Tuple)) and arg.elts:
            first = self.ev(arg.elts[0])
            table = first.table if isinstance(first, InstV) else None
        if table is None:
            return NotImplemented
        who = unmark(v.name) if isinstance(v, InstV) and v.name else table.name
        if method in ("add", "add_all", "bulk_save_objects"):
            cols = [c.name for c in table.cols.values()]
            if not cols:
                return None
            sql = f"INSERT INTO {table.name} ({', '.join(cols)}) VALUES ({', '.join(marker(f'{who}.{c}') for c in cols)})"
            note = "INSERT sent at the next flush; an UPDATE instead when the object is already persistent"
            if isinstance(v, InstV) and v.origin is not None:
                return None          # an object loaded from the database: add() is a no-op until it changes
            self.raw(call, table, sql, "insert", MEDIUM, [f"session.{method}(): {note}"])
            return None
        pk = " AND ".join(f"{table.name}.{p.name} = {marker(f'{who}.{p.name}')}" for p in table.pks())
        if not pk:
            return None
        if method == "delete":
            self.raw(call, table, f"DELETE FROM {table.name} WHERE {pk}", "delete", MEDIUM, ["session.delete(): DELETE sent at the next flush"])
        elif method in ("refresh", "merge"):
            cols = ", ".join(f"{table.name}.{c.name}" for c in table.cols.values())
            note = "session.refresh()" if method == "refresh" else "session.merge(): the lookup by primary key; an INSERT or UPDATE follows at flush"
            self.raw(call, table, f"SELECT {cols} FROM {table.name} WHERE {pk}", "get", MEDIUM, [note])
        _ = cx
        return None

    # -- lazy loads -----------------------------------------------------------------------------------------------
    def _covered(self, inst: InstV, rel: SARel) -> bool:
        if rel.lazy in ("joined", "selectin", "subquery", "immediate", "raise", "raise_on_sql", "noload", "dynamic", "write_only", "write_only_custom") \
                or rel.lazy is False:
            return True
        o = inst.origin
        if o is None:
            return False
        for op in o.ops:
            if op.kind == "options":
                for _, name, items in op.data:
                    if name in EAGER and any(r.rel is rel or (r.rel.attr == rel.attr and r.ent.table is rel.owner) for r in items):
                        return True
        return False

    def lazy(self, node: ast.Attribute, inst: InstV, rel: SARel):
        cx = self.cx
        target = cx.index.rel_target(rel)
        covered = self._covered(inst, rel)
        child = InstV(target, origin=inst.origin if covered else None, per_iter=inst.per_iter, name=(inst.name + "." if inst.name else "") + rel.attr,
                      conf=max(inst.conf, MEDIUM)) if target is not None else None
        j = cx.index.rel_join(rel)
        many = j is not None and j[2] == "o2m"
        out = ResV(child) if many and child is not None else child
        if inst.per_call:
            self.lazy_per_call(node, inst, rel, j)
            return out
        if not SETTINGS["orm_lazy_loads"] or not self.emit or not (inst.per_iter and self.loop >= inst.per_iter):
            return out
        if covered or j is None or inst.name == "self":
            return out
        if cx.async_only() and not inst.aw:
            # an AsyncSession cannot load on attribute access (it raises): code that runs was handed loaded rows
            cx.stats.extra["lazy_loads_not_possible_async"] = cx.stats.extra.get("lazy_loads_not_possible_async", 0) + 1
            return out
        key = (inst.name.split(".")[0], rel.attr, id(inst.table))
        if key in self.lazy_seen:
            return out
        self.lazy_seen.add(key)
        tgt, pairs, direction = j
        who = unmark(inst.name or inst.table.name)
        cols = ", ".join(f"{tgt.name}.{c.name}" for c in tgt.cols.values()) or f"{tgt.name}.*"
        where = " AND ".join(f"{tgt.name}.{b} = {marker(f'{who}.{a}')}" for a, b in pairs)
        if inst.origin is not None:
            conf, why = MEDIUM, (f"lazy load of relationship `{rel.attr}` for each row: the statement iterated here has no "
                                 "joinedload/selectinload for it and the relationship is declared lazy")
        else:
            conf, why = LOW, (f"lazy load of relationship `{rel.attr}`; assumed: the instances were loaded without an eager option for it "
                              "(they were loaded outside this function)")
        if direction == "m2o":
            why += "; no statement is sent for a row whose related object is already in the session"
        self.raw(node, tgt, f"SELECT {cols} FROM {tgt.name} WHERE {where}", "lazy_load", conf, [why], in_loop=True)
        cx.lazy += 1
        return out

    def lazy_per_call(self, node: ast.Attribute, inst: InstV, rel: SARel, j) -> None:
        """A lazy relationship read on a parameter callers fill with their loop's row. Not a site when the relationship
        is eager, when a caller's statement loads it (joinedload / selectinload / ...), or under an asyncio-only project.
        A caller whose rows came from something not read is an assumption: low confidence (guessed, never proven)."""
        cx = self.cx
        calls = inst.per_call or []
        if not SETTINGS["orm_lazy_loads"] or j is None or any(o is False for o, _ in calls) or cx.async_only():
            return
        probe = InstV(inst.table)
        for origin, _ in calls:
            probe.origin = origin
            if self._covered(probe, rel):
                return
        key = (inst.name.split(".")[0], rel.attr, id(inst.table))
        if key in self.lazy_seen:
            return
        self.lazy_seen.add(key)
        tgt, pairs, direction = j
        who = unmark(inst.name or inst.table.name)
        cols = ", ".join(f"{tgt.name}.{c.name}" for c in tgt.cols.values()) or f"{tgt.name}.*"
        where = " AND ".join(f"{tgt.name}.{b} = {marker(f'{who}.{a}')}" for a, b in pairs)
        at = ", ".join(dict.fromkeys(w for _, w in calls))
        why = f"lazy load of relationship `{rel.attr}` on the row the caller passes in, once per call; the caller runs it for each row of a loop ({at})"
        if any(o is None for o, _ in calls):
            conf, why = LOW, why + "; assumed: the rows were loaded without an eager option for it"
        else:
            conf, why = MEDIUM, why + " and its statement has no joinedload/selectinload for it"
        if direction == "m2o":
            why += "; no statement is sent for a row whose related object is already in the session"
        cx.out.emit(self.mod, node, self.symbol, f"SELECT {cols} FROM {tgt.name} WHERE {where}", sink=_sink(node), in_loop=False,
                    model=tgt.name, operation="lazy_load", confidence=CONF[conf], notes=why)
        cx.lazy += 1

    # ---- building SQL ------------------------------------------------------------------------------------------
    def build(self, sel: Sel) -> tuple[str, list[str], int]:
        notes = [n for n in sel.notes if n]
        conf = sel.conf
        cx = self.cx
        if sel.kind in ("insert", "update", "delete"):
            return self.build_dml(sel, notes, conf)
        cols: list[Ex] = []
        froms: list = []          # Ent | Sub | str
        joins: list[tuple] = []
        where: list[str] = []
        having: list[str] = []
        order: list[str] | None = None
        group: list[str] = []
        limit = offset = None
        distinct = None
        lock = ""
        where_froms: list = []
        loads: list = []
        conditional: list[str] = []
        for op in sel.ops:
            k, d = op.kind, op.data
            if op.optional and k not in ("where", "having", "note"):
                conditional.append(k)
            if k == "cols":
                cols = list(d)
            elif k == "addcols":
                cols += list(d)
            elif k in ("where", "having"):
                for e in d:
                    text = marker("optional: " + unmark(e.sql)) if op.optional else e.sql
                    (having if k == "having" else where).append(text)
                    where_froms += list(e.froms)
                if op.optional:
                    conditional.append("filter")
            elif k == "from":
                froms.append(d)
            elif k == "join":
                kind, target, on, rel = d
                joins.append((kind, target, on, rel, op.optional))
            elif k == "order":
                order = list(d) if d is not None else None
                if op.optional and d:
                    order = [marker("optional: " + ", ".join(unmark(x) for x in d))]
            elif k == "group":
                group += list(d)
            elif k == "limit":
                limit = d
            elif k == "offset":
                offset = d
            elif k == "slice":
                lo, hi = d
                offset = lo if lo not in (None, "0") else offset
                limit = hi if lo in (None, "0") or hi is None else (str(int(hi) - int(lo)) if hi.isdigit() and lo.isdigit() else marker(f"{unmark(hi)} - {unmark(lo)}"))
            elif k == "distinct":
                distinct = d
            elif k == "lock":
                lock = d
            elif k == "options":
                loads += d
        # FROM: the explicit select_from, else the tables the selected columns name, minus join targets
        joined = set()
        join_sql = []
        base: list = list(froms)
        col_tables = []
        for c in cols:
            for f in c.froms:
                if f not in col_tables:
                    col_tables.append(f)
        left_ent = None
        if base:
            left_ent = base[0] if isinstance(base[0], Ent) else None
        elif col_tables:
            left_ent = Ent(col_tables[0][0], col_tables[0][1])
        prev: Ent | None = left_ent
        for kind, target, on, rel, optional in joins:
            tsql = None
            tent = None
            if isinstance(target, RelV):
                rel = target
                tt = cx.index.rel_target(target.rel)
                tent = Ent(tt) if tt is not None else None
            elif isinstance(target, Ent):
                tent = target
            elif isinstance(target, Sub):
                tsql = (target.name if target.cte else f"({self.build(target.sel)[0]}) AS {target.name}")
            if tent is not None:
                tsql = tent.from_sql
                joined.add((tent.table, tent.alias))
            if tsql is None:
                tsql = marker("join target")
                conf = max(conf, MEDIUM)
            if on is None:
                on = self.join_on(prev, left_ent, tent, rel, [Ent(t, a) for t, a in col_tables] + [x for x in base if isinstance(x, Ent)]
                                  + [Ent(t, a) for t, a in joined])
                if on is None:
                    on = marker("join condition")
                    conf = max(conf, MEDIUM)
                    notes.append("a join condition could not be derived from the foreign keys and is shown as a run-time part")
            join_sql.append(f" {kind} {tsql} ON {on}")
            if optional:
                notes.append("a join is applied only on some run-time condition")
                conf = max(conf, MEDIUM)
            if tent is not None:
                prev = tent
        from_parts = []
        if base:
            for b in base:
                from_parts.append(b.from_sql if isinstance(b, Ent) else (b if isinstance(b, str) else
                                  (b.name if b.cte else f"({self.build(b.sel)[0]}) AS {b.name}")))
        else:
            for t, a in col_tables:
                if (t, a) not in joined:
                    from_parts.append(Ent(t, a).from_sql)
        named = {(b.table, b.alias) for b in base if isinstance(b, Ent)} | joined | {f for f in col_tables}
        for f in where_froms:
            if f not in named and not base:
                named.add(f)
                from_parts.append(Ent(f[0], f[1]).from_sql)
        # eager loads in the same statement
        extra_cols: list[str] = []
        for _, name, items in loads:
            if name != "joinedload":
                continue
            for rv in items:
                j = cx.index.rel_join(rv.rel)
                if j is None:
                    notes.append(f"joinedload({rv.rel.attr}): the join could not be derived")
                    conf = max(conf, MEDIUM)
                    continue
                tgt, pairs, _ = j
                alias = f"{tgt.name}_1"
                join_sql.append(f" LEFT OUTER JOIN {tgt.name} {alias} ON " + " AND ".join(f"{rv.ent.ref}.{a} = {alias}.{b}" for a, b in pairs))
                extra_cols += [f"{alias}.{c.name}" for c in tgt.cols.values()]
        col_sql = []
        for c in cols:
            col_sql.append(f"{c.sql} AS {c.label}" if c.label else c.sql)
        col_sql += extra_cols
        head = "SELECT "
        if distinct is not None:
            head += "DISTINCT " + (f"ON ({', '.join(distinct)}) " if distinct else "")
        sql = head + (", ".join(col_sql) or "1")
        if from_parts:
            sql += " FROM " + ", ".join(from_parts)
        sql += "".join(join_sql)
        if where:
            sql += " WHERE " + " AND ".join(where)
        if group:
            sql += " GROUP BY " + ", ".join(group)
        if having:
            sql += " HAVING " + " AND ".join(having)
        if order:
            sql += " ORDER BY " + ", ".join(order)
        if limit is not None:
            sql += f" LIMIT {limit}"
        if offset is not None:
            sql += f" OFFSET {offset}"
        sql += lock
        if sel.kind == "exists":
            sql = f"SELECT EXISTS ({sql})"
        ctes = list(dict.fromkeys(t.cte_text for t, _ in named if getattr(t, "cte_text", "")))
        for _, target, _, _, _ in joins:
            if isinstance(target, Sub) and target.cte:
                text = f"{target.name} AS ({self.build(target.sel)[0]})"
                if text not in ctes:
                    ctes.append(text)
        if ctes:
            sql = "WITH " + ", ".join(ctes) + " " + sql
        if conditional:
            conf = max(conf, MEDIUM)
            notes.append("applied only on some run-time condition: " + ", ".join(dict.fromkeys(conditional)))
        return sql, notes, conf

    def join_on(self, prev: Ent | None, left: Ent | None, target: Ent | None, rel, known: list) -> str | None:
        cx = self.cx
        if isinstance(rel, RelV):
            j = cx.index.rel_join(rel.rel)
            if j is not None:
                tgt, pairs, _ = j
                ref = target.ref if target is not None else tgt.name
                return " AND ".join(f"{rel.ent.ref}.{a} = {ref}.{b}" for a, b in pairs)
            sec = rel.rel.secondary
            return None if not sec else None
        if target is None:
            return None
        cands = []
        for e in ([prev] if prev is not None else []) + ([left] if left is not None else []) + known:
            if e is not None and e not in cands and not (e.table is target.table and e.alias == target.alias):
                cands.append(e)
        for e in cands:
            for c in e.table.cols.values():
                if c.fk and c.fk.split(".")[-2:-1] == [target.table.name]:
                    return f"{e.ref}.{c.name} = {target.ref}.{c.fk.split('.')[-1]}"
            for c in target.table.cols.values():
                if c.fk and c.fk.split(".")[-2:-1] == [e.table.name]:
                    return f"{target.ref}.{c.name} = {e.ref}.{c.fk.split('.')[-1]}"
        return None

    def build_dml(self, sel: Sel, notes: list, conf: int) -> tuple[str, list[str], int]:
        t = sel.table
        where, values, returning, conflict = [], [], [], ""
        for op in sel.ops:
            if op.kind == "where":
                where += [marker("optional: " + unmark(e.sql)) if op.optional else e.sql for e in op.data]
            elif op.kind == "values":
                values += op.data
            elif op.kind == "returning":
                returning += op.data
            elif op.kind == "conflict":
                conflict = op.data
        if sel.kind == "insert":
            if values:
                cols = ", ".join(c for c, _ in values)
                vals = ", ".join(v if v else marker("value") for _, v in values)
            else:
                cols = ", ".join(c.name for c in t.cols.values()) or marker("columns")
                vals = marker("parameters passed to execute()")
                notes.append("insert() without values(): the columns come from the parameters at execution; the table's columns are shown")
                conf = max(conf, MEDIUM)
            sql = f"INSERT INTO {t.name} ({cols}) VALUES ({vals})"
            if conflict:
                sql += " ON CONFLICT " + marker(conflict) if "conflict" in conflict else " ON DUPLICATE KEY UPDATE " + marker("assignments")
        elif sel.kind == "update":
            sets = ", ".join(f"{c} = {v}" if v else f"{c} = {marker('value')}" for c, v in values) or \
                f"{marker('column')} = {marker('parameters passed to execute()')}"
            sql = f"UPDATE {t.name} SET {sets}"
            if where:
                sql += " WHERE " + " AND ".join(where)
        else:
            sql = f"DELETE FROM {t.name}"
            if where:
                sql += " WHERE " + " AND ".join(where)
        if returning:
            sql += " RETURNING " + ", ".join(returning)
        return sql, notes, conf

    # ---- emission --------------------------------------------------------------------------------------------------
    def execute(self, node: ast.AST, sel: Sel, share: Sel | None = None, operation: str = "", params: bool = False,
                extra_notes: list | None = None) -> None:
        holder = share or sel
        if holder.state["emitted"] and self.emit:
            return
        if self.emit:
            holder.state["emitted"] = True
        sql, notes, conf = self.build(sel)
        if sel.kind in ("select", "exists") and not _TABLE_NAMED.search(sql):
            # nothing in the statement names a table we know: not emitted
            for r in sel.roots:
                self.cx.root_reason.setdefault(r, "the selected entity is not a model or Table() found in the repository")
            return
        op = operation or {"select": "select", "exists": "exists"}.get(sel.kind, sel.kind)
        self.site(node, sel, sql, op, conf, notes + (extra_notes or []))
        if sel.kind != "select" or not self.emit:
            return
        # one more statement per selectinload / subqueryload relation; relationships declared eager too
        loads = []
        for o in sel.ops:
            if o.kind == "options":
                for _, name, items in o.data:
                    if name in ("selectinload", "subqueryload", "immediateload"):
                        loads += [(name, rv.rel, o.optional) for rv in items]
        ent = self.single_entity(sel)
        if ent is not None:
            named = {id(r) for _, r, _ in loads}
            for rel in ent.table.rels.values():
                if rel.lazy in ("selectin", "subquery", "immediate") and id(rel) not in named:
                    loads.append((rel.lazy + " (declared on the relationship)", rel, False))
        for name, rel, optional in loads:
            j = self.cx.index.rel_join(rel)
            if j is None:
                sj = self.cx.index.secondary_join(rel)
                if sj is None:
                    self.cx.stats.miss("eager-load relationship whose join could not be derived (no foreign key found)",
                                       f"{self.mod.rel}:{node.lineno}")
                    continue
                tgt, sec, own_pairs, tgt_pairs = sj
                cols = ", ".join(f"{tgt.name}.{c.name}" for c in tgt.cols.values()) or f"{tgt.name}.*"
                on = " AND ".join(f"{sec.name}.{a} = {tgt.name}.{b}" for a, b in tgt_pairs)
                cond = " AND ".join(f"{sec.name}.{a} IN ({marker(f'{rel.owner.name}.{b} of the rows above')})" for a, b in own_pairs)
                note = f"{name}({rel.attr}): one IN query per relationship through the association table, after the main statement"
                self.cx.out.emit(self.mod, node, self.symbol, f"SELECT {cols} FROM {tgt.name} JOIN {sec.name} ON {on} WHERE {cond}",
                                 sink=_sink(node), in_loop=self.loop > 0, model=tgt.name, operation="eager_load",
                                 confidence=CONF[max(conf, MEDIUM if optional else conf)], notes=note)
                continue
            tgt, pairs, direction = j
            cols = ", ".join(f"{tgt.name}.{c.name}" for c in tgt.cols.values()) or f"{tgt.name}.*"
            owner = rel.owner.name
            cond = " AND ".join(f"{tgt.name}.{b} IN ({marker(f'{owner}.{a} of the rows above')})" for a, b in pairs)
            note = f"{name}({rel.attr}): one IN query per relationship, after the main statement"
            if optional:
                note += "; applied only on some run-time condition"
            self.cx.out.emit(self.mod, node, self.symbol, f"SELECT {cols} FROM {tgt.name} WHERE {cond}", sink=_sink(node), in_loop=self.loop > 0,
                             model=tgt.name, operation="eager_load", confidence=CONF[max(conf, MEDIUM if optional else conf)], notes=note)

    def site(self, node: ast.AST, sel: Sel, sql: str, operation: str, conf: int, notes: list) -> None:
        cx = self.cx
        if not self.emit:
            return
        for r in sel.roots | self._take():
            cx.done_roots.add(r)
        ent = self.first_entity(sel)
        cx.out.emit(self.mod, node, self.symbol, sql, sink=_sink(node), in_loop=self.loop > 0, model=ent.table.name if ent is not None else "",
                    operation=operation, confidence=CONF[conf], notes="; ".join(dict.fromkeys(n for n in notes if n)))

    def raw(self, node: ast.AST, table: SATable, sql: str, operation: str, conf: int, notes: list, in_loop: bool | None = None) -> None:
        cx = self.cx
        if not self.emit:
            return
        if id(node) not in cx.counted:
            cx.counted.add(id(node))
            cx.stats.seen += 1
            cx.stats.translated += 1
        cx.out.emit(self.mod, node, self.symbol, sql, sink=_sink(node), in_loop=self.loop > 0 if in_loop is None else in_loop,
                    model=table.name, operation=operation, confidence=CONF[conf], notes="; ".join(notes))


def _loads(v) -> list:
    """A loader option and the ones chained on it, flat: [("load", name, relationships), ...]."""
    if not (isinstance(v, tuple) and v and v[0] == "load"):
        return []
    out = [v[:3]]
    for more in (v[3] if len(v) > 3 else []):
        out += _loads(more)
    return out


_RUNS: dict = {}


def _runs_params(fn_def) -> frozenset:
    """The parameters of a function that it sends itself: named first in an execute()/scalars()/... call, bare
    or with calls chained on (`session.execute(stmt.limit(n))`)."""
    hit = _RUNS.get(id(fn_def))
    if hit is not None and hit[0] is fn_def:
        return hit[1]
    params = {a.arg for a in list(fn_def.args.posonlyargs) + list(fn_def.args.args) + list(fn_def.args.kwonlyargs)}
    out = set()
    for node in ast.walk(fn_def):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in EXEC and node.args:
            arg = node.args[0]
            while isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute):
                arg = arg.func.value
            if isinstance(arg, ast.Name) and arg.id in params:
                out.add(arg.id)
    _RUNS[id(fn_def)] = (fn_def, frozenset(out))
    return _RUNS[id(fn_def)][1]


def _sink(node: ast.AST) -> str:
    return src(node.func) if isinstance(node, ast.Call) else src(node)


# a statement is emitted only when a table is named after FROM or JOIN (a run-time part there names nothing)
_TABLE_NAMED = re.compile(r"\b(?:FROM|JOIN)\s+\(?\s*(?!SELECT\b)[A-Za-z_][\w.]*")
_SYNC_SESSION = re.compile(r"\bcreate_engine\(")       # a synchronous engine: its sessions do load lazily
_SYNC_ENGINE_ATTR = re.compile(r"\b(?:sa|sqlalchemy|sqlmodel)\.create_engine\(")
_MIGRATION_PATH = re.compile(r"(?:^|/)(?:migrations?|alembic|versions)/")
_SESSIONISH = re.compile(r"session|conn|\bdb\b|engine|\bbind\b|cursor|\btx\b|transaction", re.I)


def _has_session(call: ast.Call) -> bool:
    """True when a call is given, or made on, something that can run a statement."""
    recv = src(call.func.value) if isinstance(call.func, ast.Attribute) else ""
    if _SESSIONISH.search(recv):
        return True
    return any(_SESSIONISH.search(src(a)) for a in call.args if isinstance(a, (ast.Name, ast.Attribute))) or \
        any(k.arg and _SESSIONISH.search(k.arg) for k in call.keywords)


def run(root: Path, project: Project):
    _RUNS.clear()
    cx = Ctx(root, project)
    if cx.index.by_cls or cx.index.core:
        cx.run()
    return cx.out.sites, cx.stats, cx.index.tables()
