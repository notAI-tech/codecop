"""The model a generic repository or service class is bound to (`self.model`, `self.model_class`).

A class that is not a model often keeps its model in an attribute and builds every statement from it:
`select(self.model).where(self.model.id == x)`. The attribute names one table when the class says which:
a class-level `model = User`, a generic base argument (`CrudRepository[User, ...]`), the default or the
`type[User]` annotation of the `__init__` parameter stored in it, what `super().__init__(User)` hands up, or what
the class is constructed with (`AggregateRepository(Rollup)`). A class bound to several models (the generic base
itself) is read once per model up to `orm_generic_models`; above that its statements stay counted, not guessed.
"""

from __future__ import annotations

import ast

from .orm_py import SETTINGS, Cls, Project, dotted


class Bound:
    def __init__(self, project: Project, index):
        self.project, self.index = project, index
        self._own: dict[int, dict] = {}
        self._sets: dict[int, list[dict]] | None = None
        self.too_many: dict[int, int] = {}

    # ---- one class, as written -------------------------------------------------------------------------------
    def _entity(self, cls: Cls, node: ast.AST | None):
        nm = dotted(node) if node is not None else None
        return self.index.entity(cls.mod, nm) if nm else None

    def _type_of(self, cls: Cls, ann: ast.AST | None):
        """`type[Model]` -> the model's table; `type[T]` -> "generic"; else None."""
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            return self._type_of(cls, ann.left) or self._type_of(cls, ann.right)
        if isinstance(ann, ast.Subscript) and (dotted(ann.value) or "").split(".")[-1] in ("type", "Type"):
            return self._entity(cls, ann.slice) or "generic"
        return None

    def _generic(self, mro: list[Cls]):
        """The one model among the type arguments a class gives its generic base."""
        for c in mro:
            found = []
            for b in c.base_exprs:
                if isinstance(b, ast.Subscript):
                    args = b.slice.elts if isinstance(b.slice, ast.Tuple) else [b.slice]
                    found += [t for t in (self._entity(c, a) for a in args) if t is not None]
            if len(found) == 1:
                return found[0]
            if found:
                return None
        return None

    def _init(self, mro: list[Cls], start: int, pos: list, kws: dict, generic, out: dict, open_: set) -> None:
        for j in range(start, len(mro)):
            fn = mro[j].methods.get("__init__")
            if fn is not None:
                break
        else:
            return
        c = mro[j]
        a = fn.args
        names = [x for x in list(a.posonlyargs) + list(a.args)][1:]
        defaults = dict(zip([x.arg for x in names][len(names) - len(a.defaults):], a.defaults)) if a.defaults else {}
        params = names + list(a.kwonlyargs)
        defaults.update({k.arg: d for k, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
        val: dict = {}
        for i, p in enumerate(params):
            v = pos[i] if i < len(names) and i < len(pos) else kws.get(p.arg)
            if v is None:
                v = self._entity(c, defaults.get(p.arg))
            if v is None:
                t = self._type_of(c, p.annotation)
                v = generic if t == "generic" else t
                if v is None and t == "generic":
                    val[p.arg] = "open"
                    continue
            if v is not None:
                val[p.arg] = v

        def value(node):
            if isinstance(node, ast.Name) and node.id in val:
                return val[node.id]
            return self._entity(c, node)

        for st in fn.body:
            if isinstance(st, ast.AnnAssign) and st.value is not None:
                targets, rhs = [st.target], st.value
            elif isinstance(st, ast.Assign):
                targets, rhs = st.targets, st.value
            elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                call = st.value
                f = call.func
                if isinstance(f, ast.Attribute) and f.attr == "__init__" and isinstance(f.value, ast.Call) \
                        and dotted(f.value.func) == "super":
                    up = [value(x) for x in call.args]
                    self._init(mro, j + 1, [None if x == "open" else x for x in up],
                               {k.arg: v for k in call.keywords if k.arg for v in [value(k.value)] if v is not None and v != "open"},
                               generic, out, open_)
                continue
            else:
                continue
            for t in targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                    v = value(rhs)
                    if v == "open":
                        open_.add(t.attr)
                    elif v is not None:
                        out.setdefault(t.attr, v)

    def own(self, cls: Cls, pos: list | None = None, kws: dict | None = None) -> tuple[dict, set]:
        """attribute -> table for one class (constructed with the given models, when a call site is read), and the
        attributes that hold a model only the constructor call names."""
        key = id(cls)
        if pos is None and kws is None and key in self._own:
            return self._own[key]
        mro = self.project.mro(cls)
        out: dict = {}
        open_: set = set()
        self._init(mro, 0, pos or [], kws or {}, self._generic(mro), out, open_)
        for c in mro:
            for name, node in c.assigns.items():
                t = self._entity(c, node)
                if t is not None and t.cls is not None:
                    out.setdefault(name, t)
        open_ -= set(out)
        if pos is None and kws is None:
            self._own[key] = (out, open_)
        return out, open_

    # ---- every class, with what it is constructed with ----------------------------------------------------------
    def _build(self) -> None:
        project = self.project
        classes = []
        for mod in project.mods.values():
            if "self." not in mod.text:
                continue
            stack = list(mod.classes.values())
            while stack:
                c = stack.pop()
                classes.append(c)
                stack.extend(c.inner.values())
        classes = [c for c in classes if id(c) not in self.index.by_cls]
        direct: dict[int, list[dict]] = {}
        opened: dict[str, list[Cls]] = {}
        for c in classes:
            out, open_ = self.own(c)
            if out:
                direct.setdefault(id(c), []).append(out)
            if open_:
                opened.setdefault(c.name, []).append(c)
        if opened:
            for mod in project.mods.values():
                if not any(n + "(" in mod.text for n in opened):
                    continue
                for node in ast.walk(mod.tree):
                    if not isinstance(node, ast.Call) or not (node.args or node.keywords):
                        continue
                    nm = dotted(node.func)
                    if not nm or nm.split(".")[-1] not in opened:
                        continue
                    c = project.resolve_class(mod, nm)
                    if c is None or not any(c is x for x in opened[c.name]):
                        continue
                    pos = [self.index.entity(mod, dotted(a) or "") if dotted(a) else None for a in node.args]
                    kws = {k.arg: t for k in node.keywords if k.arg for t in [self.index.entity(mod, dotted(k.value) or "")] if t is not None}
                    if not any(pos) and not kws:
                        continue
                    out, _ = self.own(c, pos, kws)
                    if out and out not in direct.setdefault(id(c), []):
                        direct[id(c)].append(out)
        # a method is read with the bindings of its own class, else of every class that inherits it
        sets: dict[int, list[dict]] = {}
        below: dict[int, list[dict]] = {}
        for c in classes:
            for d in direct.get(id(c), []):
                for base in project.mro(c)[1:]:
                    if d not in below.setdefault(id(base), []):
                        below[id(base)].append(d)
        limit = SETTINGS["orm_generic_models"]
        for c in classes:
            got = direct.get(id(c)) or below.get(id(c)) or []
            if len(got) > limit:
                self.too_many[id(c)] = len(got)
                got = []
            if got:
                sets[id(c)] = got
        self._sets = sets

    def sets(self, cls: Cls | None) -> list[dict]:
        if cls is None:
            return [{}]
        if self._sets is None:
            self._build()
        return self._sets.get(id(cls)) or [{}]
