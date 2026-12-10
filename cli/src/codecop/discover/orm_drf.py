"""Django REST framework and model methods: the statements sent once per row of the rows a serializer or a loop walks.

A serializer handed many rows (`S(rows, many=True)`, `self.get_serializer(rows, many=True)`, the list action of a
generic view, a nested `S(many=True)` field) runs each of its fields once per row. A field reads the database per row
when it crosses a relation the rows were not loaded with: a dotted `source` through a foreign key,
`source="rel.count"`, a nested serializer on a relation, a related field, a method field (or a model property or method
named as a field) that reads the row's relations or queries. What the rows were loaded with is read from the queryset
handed over; select_related or prefetch_related on only some branches covers nothing on the others.

A model method or property called on the row of a loop in the source (`row.total_paid()`), on rows of a queryset
read in that function, is read the same way: what it sends, it sends once per row.

Each such statement is the site at the field (or at the statement inside the method) and carries the loop it runs in,
`orm.rows_loops`, which loops.py reads: the call that hands the rows over (in the view), the nested field (for the
rows a nested serializer walks), or the source loop. A serializer over values that are not rows of a queryset (dicts,
a list built in code) is nothing, and a single object is one row: only the many=True fields it nests are loops.
"""

from __future__ import annotations

import ast
import os
import re

from .orm_django import Inst, Mgr, PrefetchV, SelfV, Seq, Walker
from .orm_django_sql import CONF, LOW, MEDIUM, QS
from .orm_py import SETTINGS, Cls, Mod, const, dotted, kwarg, src, str_const

# the generic views and mixins that give a view a list action
LIST_BASES = re.compile(r"(?:^|\.)(?:ListModelMixin|ListAPIView|ListCreateAPIView|ModelViewSet|ReadOnlyModelViewSet)$")
# a dotted `source` may end with a queryset method: DRF calls a simple callable it reaches
QS_CALLS = {"count", "exists", "first", "last", "earliest", "latest"}
# related fields that read the related object itself (a primary key alone is read from the row's own column)
OBJECT_FIELDS = {"SlugRelatedField", "StringRelatedField"}
KEY_FIELDS = {"PrimaryKeyRelatedField", "HyperlinkedRelatedField", "ManyRelatedField"}
PAGINATOR = "django.core.paginator.Paginator"
_MARK = re.compile(r"«[A-Za-z_]\w*\.")


def run(dj) -> None:
    if not SETTINGS["orm_lazy_loads"]:
        return
    roots, seen = set(dj.seen_roots), dj.stats.seen
    p = _Pass(dj)
    try:
        p.run()
    except Exception:       # this pass must never stop discovery
        if os.environ.get("CODECOP_ORM_DEBUG"):
            raise
    for k in set(dj.seen_roots) - roots:        # what is read again here was counted by the first walk
        del dj.seen_roots[k]
    dj.stats.seen = seen
    if p.uses:
        dj.stats.extra["per_row_uses"] = p.uses
        dj.stats.extra["per_row_sites"] = p.attached


class _Pages:
    """A Paginator over a queryset: its pages hold the queryset's rows."""

    def __init__(self, qs: QS):
        self.qs = qs


class _Rec(Walker):
    """A walk that sends nothing: it records what it would send; with `drf` it also reports the serializer calls and
    the methods called on a loop's row."""

    def __init__(self, *a, drf: "_Pass | None" = None, follow=None, **kw):
        self.drf, self.follow = drf, follow
        self.sent: list[tuple] = []
        self.loops: list[int] = []
        self.guarded = 0
        super().__init__(*a, emit=False, **kw)

    def run(self, body: list) -> None:
        # after `if ...: return` the rest of the block runs only on some calls (a cached value, an annotation read
        # first): what it sends is not said to run for every row
        added = 0
        try:
            for st in body:
                self.stmt(st)
                if isinstance(st, ast.If) and (self._terminates(st.body) or self._terminates(st.orelse)):
                    self.guarded += 1
                    added += 1
        finally:
            self.guarded -= added

    def _record(self, node, model, sql, operation, conf, notes) -> None:
        if self.cond or self.maybe or self.guarded:
            conf = LOW
        self.sent.append((node, model, sql, operation, conf, list(notes)))

    def site(self, node, qs, sql, operation, conf, notes, b=None):
        if any(o.kind == "none" and not o.optional for o in qs.ops):
            return
        if qs.lazy is not None and isinstance(qs.lazy[0], Inst) and qs.lazy[0].per_call:
            inst, accessor, base_len = qs.lazy
            got = self._per_call(inst, inst.path + (accessor,))
            # prefetch_related's rows answer the relation's list, count and existence (first/last only when ordered)
            served = operation in ("select", "count", "exists") or (operation in ("first", "last") and bool(qs.model.ordering))
            if got is None and len(qs.ops) == base_len and served:
                return
            conf = max(conf, got[0] if got else MEDIUM)
            notes = list(notes) + [f"related manager `{accessor}` read for each row"]
        self._record(node, qs.model, sql, operation, conf, notes)

    def raw_site(self, node, model, sql, operation, conf, notes, *, in_loop=None, sink=""):
        if operation != "lazy_load":
            self._record(node, model, sql, operation, conf, notes)

    def _emit_per_call(self, node, model, sql, conf, why):
        self._record(node, model, sql, "lazy_load", conf, [why])

    def ev_call(self, call):
        fn = call.func
        if self.drf is not None:
            if isinstance(fn, ast.Attribute) and fn.attr in ("get_page", "page"):
                pages = self.ev(fn.value)
                if isinstance(pages, _Pages):
                    self.args_use(call)
                    return Seq(Inst(pages.qs.model, origin=pages.qs, conf=pages.qs.conf))
            nm = dotted(fn)
            if nm and call.args and (self.dj.project.external(self.mod, nm) or "") == PAGINATOR:
                v = self.ev(call.args[0])
                if isinstance(v, Mgr):
                    v = v.base
                for a in call.args[1:]:
                    self.use(a)
                return _Pages(v) if isinstance(v, QS) else None
            self.drf.seen_call(self, call)
        return super().ev_call(call)

    def call_function(self, call, mod, cls, fn_def, self_val=None, capture=None):
        if isinstance(self_val, Inst) and cls is not None:
            if self.follow is not None and self_val.per_call:
                if not (self.cond or self.maybe or self.guarded):
                    self.follow(cls, fn_def, self_val)      # `self.other()` inside a method read for the row
            elif self.drf is not None and self.loops and self_val.per_iter and self.loop >= self_val.per_iter \
                    and not self_val.new and not self_val.path and self_val.origin is not None:
                self.drf.row_method(self, call, cls, fn_def, self_val)
        return super().call_function(call, mod, cls, fn_def, self_val, capture)

    # the line of each loop the walk is in, one per level the walker counts (`loop`): the row's own loop is found by depth
    def comprehension(self, node):
        n = len(node.generators)
        self.loops.extend([node.lineno] * n)
        try:
            return super().comprehension(node)
        finally:
            del self.loops[len(self.loops) - n:]

    def stmt(self, st):
        if not isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
            return super().stmt(st)
        self.loops.append(st.lineno)
        try:
            return super().stmt(st)
        finally:
            self.loops.pop()


def _definite(qs: QS | None) -> QS | None:
    """The queryset without the select_related / prefetch_related applied on only some branches."""
    if qs is None:
        return None
    return QS(qs.model, tuple(o for o in qs.ops if not (o.optional and o.kind in ("sr", "pf"))), conf=qs.conf)


def _at(node: ast.AST, where: ast.AST) -> ast.AST:
    for n in ast.walk(node):
        for k in ("lineno", "col_offset", "end_lineno", "end_col_offset"):
            setattr(n, k, getattr(where, k, None) or 1)
    return node


def _attr(base: ast.AST, *names: str) -> ast.AST:
    for n in names:
        base = ast.Attribute(value=base, attr=n, ctx=ast.Load())
    return base


def _name(n: str) -> ast.Name:
    return ast.Name(id=n, ctx=ast.Load())


def _true(call: ast.Call | None, kw: str) -> bool:
    return call is not None and const(kwarg(call, kw)) == (True, True)


class _Pass:
    def __init__(self, dj):
        self.dj, self.p = dj, dj.project
        self._ser: dict[int, bool] = {}
        self._index: dict[tuple, list] | None = None
        self._row_methods = self._model_method_names()
        self.uses = 0
        self.attached = 0

    # ---- what a serializer is, and its fields -------------------------------------------------------------------
    def ser(self, mod: Mod, name: str | None) -> Cls | None:
        cls = self.p.resolve_class(mod, name) if name else None
        if cls is None:
            return None
        got = self._ser.get(id(cls))
        if got is None:
            ext = self.p.external_bases(cls)
            names = [c.name for c in self.p.mro(cls)] + [e.split(".")[-1] for e in ext]
            got = any(n.endswith("Serializer") for n in names) and (
                any(e.startswith("rest_framework") for e in ext) or any("rest_framework" in c.mod.text for c in self.p.mro(cls)))
            self._ser[id(cls)] = got
        return cls if got else None

    def model_of(self, S: Cls):
        ctx = self.dj.class_ctx(S)
        return ctx[1] if ctx and ctx[0] == "other" else None

    def fields(self, S: Cls) -> list[tuple[str, ast.Call | None, Cls]]:
        """(name, the declared field or None, the class declaring it) for each field the serializer outputs."""
        declared: dict[str, tuple] = {}
        for c in reversed(self.p.mro(S)):
            for name, v in c.assigns.items():
                if isinstance(v, ast.Call) and not name.startswith("_"):
                    last = (dotted(v.func) or "").split(".")[-1]
                    if last.endswith(("Field", "Serializer")) or self.ser(c.mod, dotted(v.func)) is not None:
                        declared[name] = (name, v, c)
        meta = next((c.inner["Meta"] for c in self.p.mro(S) if "Meta" in c.inner), None)
        listed, excluded = None, set()
        if meta is not None:
            if "fields" in meta.assigns:
                listed = self._names(meta.assigns["fields"], meta.mod)
            ok, v = const(meta.assigns.get("exclude"))
            if ok and isinstance(v, (list, tuple)):
                excluded = {x for x in v if isinstance(x, str)}
        out = [d for n, d in declared.items() if n not in excluded and (listed is None or n in listed)]
        # a ModelSerializer field named in Meta.fields and not declared: a column, a relation or a model property
        out += [(n, None, S) for n in listed or () if n not in declared]
        return [d for d in out if not _true(d[1], "write_only")]

    def _own_representation(self, S: Cls) -> bool:
        """to_representation overridden without handing the object itself to DRF's: the fields read something else."""
        found = self.p.find_method(S, "to_representation")
        if found is None:
            return False
        params = list(found[1].args.posonlyargs) + list(found[1].args.args)
        obj = params[1].arg if len(params) > 1 else None
        for n in ast.walk(found[1]):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "to_representation" \
                    and isinstance(n.func.value, ast.Call) and dotted(n.func.value.func) == "super":
                return not (n.args and isinstance(n.args[0], ast.Name) and n.args[0].id == obj)
        return True

    def _names(self, node: ast.AST, mod: Mod) -> list[str] | None:
        """Meta.fields written out, or `Parent.Meta.fields + [...]`."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            a, b = self._names(node.left, mod), self._names(node.right, mod)
            return a + b if a is not None and b is not None else None
        ok, v = const(node)
        if ok and isinstance(v, (list, tuple)):
            return [x for x in v if isinstance(x, str)]
        nm = dotted(node)
        if nm and nm.endswith(".Meta.fields"):
            owner = self.p.resolve_class(mod, nm[: -len(".Meta.fields")])
            meta = owner.inner.get("Meta") if owner is not None else None
            if meta is not None and "fields" in meta.assigns:
                return self._names(meta.assigns["fields"], meta.mod)
        return None

    def _model_method_names(self) -> set[str]:
        out: set[str] = set()
        for m in self.dj.index.models:
            if m.cls is not None:
                for c in self.p.mro(m.cls):
                    out.update(n for n in c.methods if not n.startswith("__"))
        return out

    # ---- where rows are handed over ------------------------------------------------------------------------------
    def run(self) -> None:
        for mod in list(self.p.mods.values()):
            if mod.is_test:
                continue
            for cls, fn, symbol in self._functions(mod):
                if not self._worth_walking(fn):
                    continue
                w = _Rec(self.dj, mod, cls, symbol, func=fn, drf=self)
                try:
                    w.run(fn.body)
                except Exception:
                    if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                        raise
            if "rest_framework" in mod.text or "Serializer" in mod.text:
                for cls in self._classes(mod):
                    try:
                        self.list_view(cls)
                    except Exception:
                        if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                            raise

    def _functions(self, mod: Mod):
        for name, fn in mod.funcs.items():
            yield None, fn, name
        for cls in self._classes(mod):
            for name, fn in cls.methods.items():
                yield cls, fn, f"{cls.qual}.{name}"

    @staticmethod
    def _classes(mod: Mod):
        todo = list(mod.classes.values())
        while todo:
            c = todo.pop()
            yield c
            todo.extend(c.inner.values())

    def _worth_walking(self, fn) -> bool:
        """A function that hands rows to a serializer, or calls a model's method name on a loop's variable."""
        loop_vars: set[str] = set()
        for n in ast.walk(fn):
            if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                loop_vars.update(t.id for t in ast.walk(n.target) if isinstance(t, ast.Name))
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                nm = dotted(n.func) or ""
                last = nm.split(".")[-1]
                if last == "get_serializer" or last.endswith("Serializer"):
                    return True
                if isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in loop_vars \
                        and n.func.attr in self._row_methods:
                    return True
        return False

    def seen_call(self, w: _Rec, call: ast.Call) -> None:
        fn = call.func
        S = None
        if isinstance(fn, ast.Attribute) and fn.attr == "get_serializer":
            sv = w.env.get(dotted(fn.value) or "")
            if isinstance(sv, SelfV):
                found = self.p.find_attr(sv.cls, "serializer_class")
                S = self.ser(found[0].mod, dotted(found[1])) if found is not None else None
        elif (dotted(fn) or "").split(".")[-1].endswith("Serializer"):
            S = self.ser(w.mod, dotted(fn))
        if S is None:
            return
        data = call.args[0] if call.args else kwarg(call, "instance")
        if data is None:
            return
        many = _true(call, "many")
        v = w.ev(data)
        if isinstance(v, Mgr):
            v = v.base
        origin = model = None
        if many and isinstance(v, QS):
            origin, model = v, v.model
        elif many and isinstance(v, Seq) and isinstance(v.elem, Inst) and v.elem.origin is not None:
            origin, model = v.elem.origin, v.elem.model
        elif not many and isinstance(v, Inst) and not v.new and not v.path:
            origin, model = v.origin, v.model
        if model is None or self.model_of(S) not in (None, model):
            return
        self.uses += 1
        here = f"{w.mod.rel}:{call.lineno}"
        if many:
            loop = {"file": w.mod.rel, "line": call.lineno, "function": w.symbol,
                    "basis": f"{S.name}(many=True) runs its fields once per row of the queryset handed to it",
                    "driver": [w.mod.rel, data.lineno] if isinstance(v, QS) else None}
            self.rows(S, model, origin, loop, f"{S.name}(many=True) at {here}")
        else:
            # one object is one row: only the many=True fields it nests run per row
            self.expand(S, None, Inst(model, origin=_definite(origin), conf=MEDIUM), {}, f"{S.name}() at {here}", 0, ())

    def list_view(self, cls: Cls) -> None:
        """The list action of a generic view: its serializer over the rows of get_queryset()."""
        if "list" in cls.methods or not any(LIST_BASES.search(e) for e in self.p.external_bases(cls)):
            return
        found = self.p.find_method(cls, "get_serializer_class")
        if found is not None:
            S, at = self._list_serializer(found[0], found[1])
        else:
            got = self.p.find_attr(cls, "serializer_class")
            S, at = (self.ser(got[0].mod, dotted(got[1])), got[1]) if got is not None else (None, None)
        if S is None:
            return
        ctx = self.dj.class_ctx(cls)
        sv = SelfV(cls, ctx[1] if ctx and ctx[0] == "other" else None)
        w = _Rec(self.dj, cls.mod, cls, cls.qual, self_val=sv)
        w.env["self"], w.self_name = sv, "self"
        v = w.ev(_at(ast.parse("self.filter_queryset(self.get_queryset())", mode="eval").body, at))
        if isinstance(v, Mgr):
            v = v.base
        if not isinstance(v, QS) or self.model_of(S) not in (None, v.model):
            return
        self.uses += 1
        loop = {"file": cls.mod.rel, "line": at.lineno, "function": cls.qual, "driver": None,
                "basis": f"the list action of {cls.name} runs {S.name} once per row of get_queryset()"}
        self.rows(S, v.model, v, loop, f"the list action of {cls.name} ({cls.mod.rel}:{at.lineno})")

    def _list_serializer(self, owner: Cls, fn) -> tuple[Cls | None, ast.AST | None]:
        """`if self.action == "list": return X` in get_serializer_class, or the one class it returns."""
        for n in ast.walk(fn):
            if isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and dotted(n.test.left) == "self.action":
                vals = [const(c)[1] for c in n.test.comparators]
                vals = [x for v in vals for x in (v if isinstance(v, (list, tuple, set)) else [v])]
                if "list" in vals and n.body and isinstance(n.body[0], ast.Return) and n.body[0].value is not None:
                    return self.ser(owner.mod, dotted(n.body[0].value)), n.body[0].value
        rets = [n for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
        if len(rets) == 1:
            return self.ser(owner.mod, dotted(rets[0].value)), rets[0].value
        return None, None

    def row_method(self, w: _Rec, call: ast.Call, cls: Cls, fn, inst: Inst) -> None:
        """`row.method()` in a loop of the source, on a row of a queryset read in this function."""
        if not any(self.dj.index.by_cls.get(id(c)) is not None for c in self.p.mro(cls)):
            return
        if len(w.loops) < inst.per_iter:
            return
        loop = {"file": w.mod.rel, "line": w.loops[inst.per_iter - 1], "function": w.symbol, "source_loop": True, "full": inst.origin}
        self.uses += 1
        row = Inst(inst.model, conf=MEDIUM, name="self", per_call=[(_definite(inst.origin), f"{w.mod.rel}:{call.lineno}")])
        self.method(cls, fn, row, loop, ())

    # ---- what is read per row ---------------------------------------------------------------------------------
    def rows(self, S: Cls, model, origin: QS | None, loop: dict, where: str) -> None:
        sure = _definite(origin)
        back = None
        if origin is not None and origin.lazy is not None and isinstance(origin.lazy[0], Inst):
            # rows of a parent's related manager (`order.lines.all()`): Django sets their key back to the parent
            rel = origin.lazy[0].model.reverse.get(origin.lazy[1])
            back = rel.field.name if rel is not None and rel.kind == "rev_fk" else None
        row = Inst(model, conf=MEDIUM, name=model.name.lower(), per_call=[(sure, where)])
        self.expand(S, row, Inst(model, origin=sure, conf=MEDIUM), dict(loop, full=origin, back=back), where, 0, ())

    def expand(self, S: Cls, row: Inst | None, shadow: Inst, loop: dict, where: str, depth: int, stack: tuple) -> None:
        """The fields of S over `row` (None: a single object, whose nested many=True fields only are loops). `shadow`
        holds the rows' queryset and the path from it, for the rows a nested many=True field walks."""
        if depth > SETTINGS["orm_helper_depth"] or id(S) in stack or self._own_representation(S):
            return
        stack = stack + (id(S),)
        for name, call, owner in self.fields(S):
            S2 = self.ser(owner.mod, dotted(call.func)) if call is not None else None
            source = str_const(kwarg(call, "source")) if call is not None else None
            kind = (dotted(call.func) or "").split(".")[-1] if call is not None else ""
            if source == "*":
                if S2 is not None:
                    self.expand(S2, row, shadow, loop, where, depth + 1, stack)
                continue
            attr = source or name
            if S2 is not None:
                if "." not in attr:
                    self.nested(S2, attr, call, _true(call, "many"), row, shadow, loop, where, depth, stack, owner)
            elif row is None:
                continue
            elif kind == "SerializerMethodField":
                mname = str_const(kwarg(call, "method_name")) or (str_const(call.args[0]) if call.args else None) or f"get_{name}"
                found = self.p.find_method(S, mname)
                params = list(found[1].args.posonlyargs) + list(found[1].args.args) if found else []
                if len(params) >= 2:
                    r = Inst(row.model, path=row.path, conf=row.conf, name=params[1].arg, per_call=row.per_call)
                    self.walk(found[0], found[1], {"preset": {params[1].arg: r}}, loop, r.name)
            elif kind in KEY_FIELDS and not _true(call, "many"):
                continue        # the related row's key, read from the row's own column
            elif kind in KEY_FIELDS or kind in OBJECT_FIELDS:
                self.read(owner, call, row, attr.split("."), loop, listed=_true(call, "many"))
            else:
                self.read(owner, call if call is not None else S.node, row, attr.split("."), loop, declared=call is not None)

    def nested(self, S2: Cls, attr: str, call: ast.Call, many: bool, row: Inst | None, shadow: Inst, loop: dict, where: str,
               depth: int, stack: tuple, owner: Cls) -> None:
        model = shadow.model
        f = model.fields.get(attr)
        rel = model.reverse.get(attr)
        if f is not None and f.kind in ("fk", "o2o") and f.target is not None:
            child = None
            if row is not None:
                w = self._walker(owner, row)
                child = w.ev(_at(_attr(_name(row.name), attr), call))
                self.put(owner, w.sent, loop, row.name)
            self.expand(S2, child if isinstance(child, Inst) else None,
                        Inst(f.target, origin=shadow.origin, path=shadow.path + (attr,), conf=MEDIUM), loop, where, depth + 1, stack)
            return
        if rel is not None and rel.kind == "rev_o2o":
            return
        far = rel.model if rel is not None else (f.target if f is not None and f.kind == "m2m" else None)
        if far is None or not many:
            return
        # the children are read once per parent row (unless prefetched); their own fields run once per child
        parent = row or Inst(model, conf=MEDIUM, name=model.name.lower(), per_call=[(shadow.origin, where)])
        w = self._walker(owner, parent)
        self._list(w, call, parent, attr)
        if row is not None:
            self.put(owner, w.sent, loop, row.name)
        else:
            for node, m, sql, operation, conf, notes in w.sent:
                self._find_or_emit(owner.mod, node, m, sql, operation, conf,
                                   [n for n in notes if "for each row" not in n] + [f"the rows of `{attr}` {S2.name} nests, read once per object"])
        child_where = f"`{attr}` of {where}"
        child_loop = {"file": owner.mod.rel, "line": call.lineno, "function": owner.qual, "driver": [owner.mod.rel, call.lineno],
                      "basis": f"{S2.name}(many=True) nested as `{attr}` runs its fields once per row of the relation"}
        given = self._prefetched(shadow, attr)
        if given is not None:
            # `Prefetch("rel", queryset=...)`: the children are that queryset's rows, with what it loads
            child = Inst(far, conf=MEDIUM, name=far.name.lower(), per_call=[(given, child_where)])
            child_loop["back"] = rel.field.name if rel is not None and rel.kind == "rev_fk" else None
            self.expand(S2, child, Inst(far, origin=given, conf=MEDIUM), child_loop, child_where, depth + 1, stack)
            return
        up = Inst(model, origin=shadow.origin, path=shadow.path, conf=MEDIUM)
        child = Inst(far, conf=MEDIUM, name=far.name.lower(), per_call=[((up, attr), child_where)])
        self.expand(S2, child, Inst(far, origin=shadow.origin, path=shadow.path + (attr,), conf=MEDIUM), child_loop, child_where, depth + 1, stack)

    @staticmethod
    def _prefetched(shadow: Inst, attr: str) -> QS | None:
        want = "__".join(shadow.path + (attr,))
        for op in shadow.origin.ops if shadow.origin is not None else ():
            if op.kind == "pf" and not op.optional:
                for spec in op.data or ():
                    if isinstance(spec, PrefetchV) and spec.path == want and isinstance(spec.qs, QS) and not spec.to_attr:
                        return _definite(spec.qs)
        return None

    def read(self, owner: Cls, at: ast.AST, row: Inst, attrs: list[str], loop: dict, declared: bool = True, listed: bool = False) -> None:
        """A field reading `row.a.b...` the way DRF does (a simple callable it reaches is called): what each step sends."""
        model = row.model
        first = attrs[0]
        if not first or first.startswith("_") or first == "pk":
            return
        if not declared and (first in model.fields or first in model.reverse or model.field_by_attname(first) is not None):
            # a ModelSerializer's own field: a column or a foreign key is read from the row; a reverse or many-to-many
            # relation is a list of keys, read per row
            f = model.fields.get(first)
            if not (model.reverse.get(first) or (f is not None and f.kind == "m2m")):
                return
            listed = True
        w = self._walker(owner, row)
        node: ast.AST = _name(row.name)
        v = row
        for i, a in enumerate(attrs):
            last = i == len(attrs) - 1
            if isinstance(v, (Mgr, QS)):
                if a in QS_CALLS:
                    w.ev(_at(ast.Call(func=_attr(node, a), args=[], keywords=[]), at))
                elif a == "all":
                    self._list(w, at, None, None, v)
                break
            if isinstance(v, Inst) and v.model.cls is not None and a not in v.model.fields and a not in v.model.reverse \
                    and v.model.field_by_attname(a) is None:
                found = self.p.find_method(v.model.cls, a)
                if found is not None:
                    self.method(found[0], found[1], Inst(v.model, path=v.path, conf=v.conf, name="self", per_call=v.per_call), loop, ())
                break
            node = _attr(node, a)
            v = w.ev(_at(node, at))
            if v is None:
                break
            if last and listed and isinstance(v, (Mgr, QS)):
                self._list(w, at, None, None, v)
        self.put(owner, w.sent, loop, row.name)

    def method(self, owner: Cls, fn, row: Inst, loop: dict, stack: tuple) -> None:
        """A model method or property reached on the row: what it sends, it sends once per row; the row's own methods
        it calls are followed."""
        if id(fn) in stack or len(stack) > SETTINGS["orm_helper_depth"]:
            return
        stack = stack + (id(fn),)
        self.walk(owner, fn, {"self_val": row}, loop, "self", stack)

    def walk(self, owner: Cls, fn, how: dict, loop: dict, var: str, stack: tuple = ()) -> None:
        def follow(cls, fd, inst):      # a method of the row called inside: what it sends is sent per row too
            self.method(cls, fd, Inst(inst.model, path=inst.path, conf=inst.conf, name="self", per_call=inst.per_call), loop, stack)
        w = _Rec(self.dj, owner.mod, owner, f"{owner.qual}.{fn.name}", func=fn, follow=follow, **how)
        try:
            w.run(fn.body)
        except RecursionError:
            return
        self.put(owner, w.sent, loop, var)

    # ---- helpers -------------------------------------------------------------------------------------------------
    def _walker(self, owner: Cls, row: Inst) -> _Rec:
        w = _Rec(self.dj, owner.mod, owner, owner.qual)
        w.env[row.name] = row
        return w

    @staticmethod
    def _list(w: _Rec, at: ast.AST, row: Inst | None, attr: str | None, v=None) -> None:
        """The rows of a relation read in full (a nested list, a list of keys)."""
        if v is None:
            v = w.ev(_at(_attr(_name(row.name), attr), at))
        if isinstance(v, Mgr):
            v = v.base
        if isinstance(v, QS):
            w.emit_select(at, v.with_())

    def put(self, owner: Cls, sent: list[tuple], loop: dict, var: str) -> None:
        """Each statement read per row: the site, carrying the loop."""
        for node, model, sql, operation, conf, notes in sent:
            if conf >= LOW:
                continue        # read only on some run-time condition, or from rows of unknown origin: not said per row
            got = re.search(r"(?:lazy load of|related manager) `([^`]+)`", " ".join(notes))
            if operation == "lazy_load" and got and loop.get("back") and got.group(1).split(".")[0] == loop["back"]:
                continue        # the key back to the parent whose related manager gave the rows: set, not loaded
            if loop.get("full") is not None and got and Walker._covered(None, Inst(model, origin=loop["full"]), tuple(got.group(1).split("."))):
                notes = notes + ["the queryset loads it with select_related/prefetch_related on some branches only, not on this one"]
            rs = self._find_or_emit(owner.mod, node, model, sql, operation, conf, notes, upgrade=True)
            if rs is None or not loop.get("file"):
                continue
            got = rs.orm.setdefault("rows_loops", [])
            entry = {k: loop[k] for k in ("file", "line", "function", "basis", "driver", "source_loop") if loop.get(k) is not None}
            entry["var"] = var
            entry["uses_row"] = bool(re.search(r"«" + re.escape(var) + r"[.»]", sql))
            if not any((g["file"], g["line"]) == (entry["file"], entry["line"]) for g in got):
                got.append(entry)
                self.attached += 1

    def _find_or_emit(self, mod: Mod, node: ast.AST, model, sql: str, operation: str, conf: int, notes: list[str], upgrade: bool = False):
        """The site the first walk wrote for this statement (made sure when it was a guess), or a new one."""
        line = getattr(node, "lineno", 1)
        norm = _MARK.sub("«", sql)
        if self._index is None:
            self._index = {}
            for rs in self.dj.out.sites:
                self._index.setdefault((rs.file, rs.line, (rs.orm or {}).get("operation")), []).append(rs)
        for rs in self._index.get((mod.rel, line, operation), ()):
            if _MARK.sub("«", rs.sql or "") == norm:
                if upgrade and (rs.orm or {}).get("confidence") == CONF[LOW]:
                    rs.orm["confidence"] = CONF[conf]
                    rs.orm["notes"] = "; ".join(dict.fromkeys(notes))
                return rs
        if not self.dj.out.emit(mod, node, self._symbol(mod, line), sql, sink=src(node), in_loop=False, model=model.label,
                                operation=operation, confidence=CONF[conf], notes="; ".join(dict.fromkeys(notes)), engine=self.dj.engine):
            return None
        rs = self.dj.out.sites[-1]
        self._index.setdefault((rs.file, rs.line, operation), []).append(rs)
        if operation == "lazy_load":
            self.dj.lazy += 1
        return rs

    def _symbol(self, mod: Mod, line: int) -> str:
        best = ""
        for cls in self._classes(mod):
            n = cls.node
            if n.lineno <= line <= (n.end_lineno or n.lineno) and len(cls.qual) >= len(best):
                best = cls.qual
                for name, fn in cls.methods.items():
                    if fn.lineno <= line <= (fn.end_lineno or fn.lineno):
                        return f"{cls.qual}.{name}"
        if best:
            return best
        for name, fn in mod.funcs.items():
            if fn.lineno <= line <= (fn.end_lineno or fn.lineno):
                return name
        return ""
