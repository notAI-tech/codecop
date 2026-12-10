"""Django ORM calls as SQL sites.

Each function body is walked once, in order, keeping what every local name is known to be: a model class, a
manager, a queryset (model plus the chained operations), a model instance (and the queryset it came from), or
unknown. A site is emitted where Django sends a statement:

- a terminal call (`get`, `first`, `count`, `exists`, `aggregate`, `create`, `update`, `delete`, `bulk_create` ...),
- a queryset that is iterated, measured, returned, stored or handed to other code (the SELECT, once per queryset),
- one statement per `prefetch_related` relation, at the same place,
- lazy relation access on the rows of a loop (the N+1 shape), with the confidence it deserves.

Chains built over several statements are followed; an operation applied only on some branch becomes a
«run-time part». Whatever cannot be decided is not emitted and is counted with its reason.
"""

from __future__ import annotations

import ast
import builtins
import os
import re
from pathlib import Path

from . import dialect
from .orm_django_models import BUILTIN_PATHS, DjangoIndex, Manager, Model
from .orm_django_names import INSTANCE_SQL, Names, declares_attr, declares_method, related_write
from .orm_django_sql import CONF, HIGH, LOW, MEDIUM, QS, Build, Op, Unresolved, merge_qs
from .orm_py import SETTINGS, Cls, Emitter, Mod, Project, Stats, const, dotted, kwarg, marker, sql_literal, src, str_const, unmark

AGGREGATES = {"Count": "COUNT", "Sum": "SUM", "Avg": "AVG", "Min": "MIN", "Max": "MAX", "StdDev": "STDDEV", "Variance": "VARIANCE",
              "ArrayAgg": "ARRAY_AGG", "StringAgg": "STRING_AGG", "JSONBAgg": "JSONB_AGG", "BoolOr": "BOOL_OR",
              "BoolAnd": "BOOL_AND", "BitOr": "BIT_OR", "BitAnd": "BIT_AND"}
FUNCS = {"Coalesce": "COALESCE", "Greatest": "GREATEST", "Least": "LEAST", "Concat": "CONCAT", "Lower": "LOWER", "Upper": "UPPER",
         "Length": "LENGTH", "Abs": "ABS", "Round": "ROUND", "Trim": "TRIM", "LTrim": "LTRIM", "RTrim": "RTRIM", "Ceil": "CEIL",
         "Floor": "FLOOR", "Sqrt": "SQRT", "Substr": "SUBSTRING", "Replace": "REPLACE", "Left": "LEFT", "Right": "RIGHT",
         "NullIf": "NULLIF", "MD5": "MD5", "Reverse": "REVERSE", "StrIndex": "STRPOS", "Power": "POWER", "Mod": "MOD"}
TRUNCS = {"TruncYear": "year", "TruncQuarter": "quarter", "TruncMonth": "month", "TruncWeek": "week", "TruncDay": "day",
          "TruncDate": "day", "TruncHour": "hour", "TruncMinute": "minute", "TruncSecond": "second"}
EXTRACT_FUNCS = {"ExtractYear": "YEAR", "ExtractMonth": "MONTH", "ExtractDay": "DAY", "ExtractHour": "HOUR", "ExtractMinute": "MINUTE",
                 "ExtractSecond": "SECOND", "ExtractWeek": "WEEK", "ExtractWeekDay": "DOW", "ExtractQuarter": "QUARTER",
                 "ExtractIsoYear": "ISOYEAR"}
CAST_TYPES = {"IntegerField": "INTEGER", "BigIntegerField": "BIGINT", "SmallIntegerField": "SMALLINT", "FloatField": "DOUBLE PRECISION",
              "CharField": "VARCHAR", "TextField": "TEXT", "DateField": "DATE", "DateTimeField": "TIMESTAMP", "BooleanField": "BOOLEAN",
              "DecimalField": "DECIMAL", "UUIDField": "UUID", "JSONField": "JSONB"}
EXPR_NAMES = set(AGGREGATES) | set(FUNCS) | set(TRUNCS) | set(EXTRACT_FUNCS) | {
    "F", "Value", "OuterRef", "Subquery", "Exists", "Case", "When", "ExpressionWrapper", "RawSQL", "Func", "Cast", "Now", "Trunc",
    "Extract", "Window", "Q"}
QS_PASS = {"all", "_clone", "_chain", "using", "db_manager", "get_queryset", "select_for_update", "prefetch_related", "select_related",
           "filter", "exclude", "order_by", "distinct", "values", "values_list", "only", "defer", "annotate", "alias", "reverse", "none",
           "extra", "union", "intersection", "difference", "complex_filter", "dates", "datetimes", "iterator", "aiterator", "with_cte",
           "nocache", "no_cache", "cache", "with_tree_fields", "order_siblings_by"}
TERMINALS = {"get", "first", "last", "earliest", "latest", "count", "exists", "aggregate", "create", "get_or_create", "update_or_create",
             "update", "delete", "bulk_create", "bulk_update", "in_bulk", "contains", "explain"}
# methods that only a Django queryset has: a call on a receiver of unknown type is counted as a call we could not type
DISTINCT = {"select_related", "prefetch_related", "values_list", "get_or_create", "update_or_create", "bulk_create", "bulk_update",
            "select_for_update", "in_bulk"}
CONSUMERS = {"list", "tuple", "set", "frozenset", "sorted", "reversed", "iter", "tqdm", "enumerate", "deque", "chunked", "batched"}
# The form fields, filters and serializer fields that take a `queryset=` and run it to validate input
FIELD_CALLEE = re.compile(r"(?:Choice|Related|ContentType)(?:Field|Filter)$")
ROW_METHODS = ("get_","resolve_", "to_representation", "serialize", "transform")
# notes of a queryset the function hands on unevaluated: it runs where the caller or a template reads it, not here
# (origins.py does not count such a statement as run by a template context processor)
RETURNED = "queryset returned to the caller, which may refine it before it runs"
HANDED_ON = "queryset stored in a container: it runs where the container is read"


# ---- values a name can hold -------------------------------------------------------------------------------------
class ModelRef:
    __slots__ = ("model", "conf")

    def __init__(self, model: Model, conf: int = HIGH):
        self.model, self.conf = model, conf


class Mgr:
    __slots__ = ("model", "mgr", "base", "plain")

    def __init__(self, model: Model, mgr: Manager | None, base: QS, plain: bool = False):
        self.model, self.mgr, self.base, self.plain = model, mgr, base, plain


class Inst:
    __slots__ = ("model", "origin", "path", "per_iter", "row", "conf", "new", "name", "per_call")

    def __init__(self, model: Model, origin: QS | None = None, path: tuple = (), per_iter: int = 0, row: bool = False,
                 conf: int = HIGH, new: bool | None = None, name: str = "", per_call: list | None = None):
        self.model, self.origin, self.path, self.per_iter, self.row, self.conf, self.new, self.name = \
            model, origin, path, per_iter, row, conf, new, name
        # a helper's parameter that callers fill with the row of their loop: [(the caller's queryset or None, "file:line")]
        self.per_call = per_call


class Seq:
    __slots__ = ("elem",)

    def __init__(self, elem):
        self.elem = elem


class TupleV:
    __slots__ = ("items",)

    def __init__(self, items):
        self.items = items


class QObj:
    __slots__ = ("fn", "label", "roots")

    def __init__(self, fn, label: str, roots: frozenset = frozenset()):
        self.fn, self.label, self.roots = fn, label, roots


class XV:
    __slots__ = ("fn", "roots")

    def __init__(self, fn, roots: frozenset = frozenset()):
        self.fn, self.roots = fn, roots


class PrefetchV:
    __slots__ = ("path", "qs", "to_attr")

    def __init__(self, path, qs, to_attr):
        self.path, self.qs, self.to_attr = path, qs, to_attr


class SelfV:
    """`self` inside a class that is not a model, manager or queryset (a view, a serializer, a service)."""
    __slots__ = ("cls", "model")

    def __init__(self, cls: Cls, model: Model | None):
        self.cls, self.model = cls, model


class SuperV:
    __slots__ = ("of",)

    def __init__(self, of):
        self.of = of


class Unk:
    """A chain on a receiver of unknown type that was already counted."""
    __slots__ = ()


UNK = Unk()


_DB_ENGINE = re.compile(r"django(?:\.contrib\.gis)?\.db\.backends\.(postgresql\w*|postgis|mysql|sqlite3|oracle)|"
                        r"[\"'](postgres(?:ql)?|mysql|mariadb|sqlite)(?:\+\w+)?://")


class Django:
    def __init__(self, root: Path, project: Project):
        self.project = project
        self.index = DjangoIndex(project)
        self.stats = Stats("django")
        self.out = Emitter(self.stats)
        self.seen_roots: dict[int, str] = {}        # node id -> where
        self.names: Names | None = None             # models told by a receiver's name, built on first use
        self.done_roots: set[int] = set()
        self.root_reason: dict[int, str] = {}
        self.counted_nodes: set[int] = set()
        self._model_names: dict[tuple[str, str], ModelRef | None] = {}
        self._ctx: dict[int, object] = {}
        self._helper_cache: dict[tuple, object] = {}
        self._ann_cache: dict[int, object] = {}
        self._stack: list[int] = []
        self.lazy = 0
        self.prefetch_served = 0
        # helpers called with the row of a loop: id(def) -> (mod, def, {parameter: (model, [(caller queryset or None, "file:line")])})
        self.row_calls: dict[int, tuple] = {}
        self.engine = self._settings_engine()

    def _settings_engine(self) -> str:
        """The database engine the project's Django settings name (DATABASES ENGINE or a database URL), when they name
        one server engine. The ORM's statements go there, whatever other stores the same file talks to. SQLite in a
        settings module for tests, or as the fallback beside an environment database URL, names nothing: the project's
        engine (its drivers) decides those."""
        found: dict[str, int] = {}
        for mod in self.project.mods.values():
            if mod.is_test or not dialect.settings_module(mod.rel) or dialect.test_settings(mod.rel):
                continue
            fallback = dialect.sqlite_fallback(mod.text)
            for m in _DB_ENGINE.finditer(mod.text):
                word = (m.group(1) or m.group(2)).lower()
                if fallback and word.startswith("sqlite"):
                    continue
                eng = "postgres" if word.startswith(("postg", "psql", "psycopg")) else ("mysql" if word.startswith(("mysql", "maria")) else
                                                                                         ("sqlite" if word.startswith("sqlite") else "oracle"))
                found[eng] = found.get(eng, 0) + 1
        servers = {k: v for k, v in found.items() if k != "sqlite"} or found
        if len(servers) == 1:
            return next(iter(servers))
        return ""

    # ---- names -------------------------------------------------------------------------------------------------
    def model_ref(self, mod: Mod, name: str) -> ModelRef | None:
        key = (mod.rel, name)
        if key in self._model_names:
            return self._model_names[key]
        out = None
        p = self.project
        got = p.resolve(mod, name)
        hops = 0
        while got is not None and got[0] == "value" and hops < 4:
            v = got[2]
            if isinstance(v, ast.Call) and (dotted(v.func) or "").endswith("get_user_model") and self.index.auth_user is not None:
                out = ModelRef(self.index.auth_user)
                break
            inner = dotted(v)
            if inner and inner.endswith(".through") and inner.count(".") >= 2:
                owner = self.model_ref(got[1], inner.rsplit(".", 2)[0])
                f = owner.model.fields.get(inner.rsplit(".", 2)[1]) if owner is not None else None
                if f is None and owner is not None:
                    rel = owner.model.reverse.get(inner.rsplit(".", 2)[1])
                    f = rel.field if rel is not None and rel.kind == "rev_m2m" else None
                t = (f.through or f.auto_through) if f is not None and f.kind == "m2m" else None
                if t is not None and t.table:
                    out = ModelRef(t)
                break
            got = p.resolve(got[1], inner) if inner else None
            hops += 1
        if out is None and got is not None:
            if got[0] == "class":
                m = self.index.by_cls.get(id(got[1]))
                if m is not None and m.table and not m.abstract:
                    out = ModelRef(m)
            elif got[0] == "external" and got[1] in BUILTIN_PATHS:
                app, nm = BUILTIN_PATHS[got[1]]
                m = self.index.by_label.get((app, nm.lower()))
                if m is not None:
                    out = ModelRef(m)
        self._model_names[key] = out
        return out

    def guess_model(self, mod: Mod, name: str) -> tuple[ModelRef | None, str]:
        """For a name followed by a manager: the model, or why not."""
        ref = self.model_ref(mod, name)
        if ref is not None:
            return ref, ""
        got = self.project.resolve(mod, name)
        last = name.split(".")[-1]
        if got is not None and got[0] == "class":
            m = self.index.by_cls.get(id(got[1]))
            if m is not None and m.abstract:
                return None, "manager used on an abstract model"
            if m is not None and not m.table:
                return None, "model's table name is computed"
            return None, "receiver is a class that is not a Django model"
        if got is not None and got[0] == "external":
            return None, "model defined outside the repository (" + got[1].split(".")[0] + ")"
        if got is None and "." not in name and not last[:1].isupper():
            return None, "receiver is a variable holding a model class"
        cands = self.index.by_name.get(last, [])
        if got is None and len(cands) == 1:
            return ModelRef(cands[0], LOW), ""
        if len(cands) > 1:
            return None, "model name is ambiguous and its import could not be followed"
        return None, "receiver is not a model found in the repository"

    # ---- class context -----------------------------------------------------------------------------------------
    def class_ctx(self, cls: Cls):
        """What `self` is inside a class: ("model", Model) | ("manager", [Model], Manager) | ("queryset", [Model]) | ("other", Model|None)."""
        got = self._ctx.get(id(cls))
        if got is not None:
            return got
        ix, p = self.index, self.project
        m = ix.by_cls.get(id(cls))
        if m is not None:
            got = ("model", m)
        elif id(cls) in ix.manager_models:
            pairs = ix.manager_models[id(cls)]
            models = list(dict.fromkeys(mm for mm, _ in pairs))
            got = ("manager", models, pairs[0][1])
        elif id(cls) in ix.qs_models or any(e.split(".")[-1] in ("QuerySet", "Manager") for e in p.external_bases(cls)):
            models = list(dict.fromkeys(ix.qs_models.get(id(cls), [])))
            # `class OrderQueryset(models.QuerySet["Order"])` names its model
            for b in cls.base_exprs:
                if isinstance(b, ast.Subscript):
                    nm = str_const(b.slice) or dotted(b.slice)
                    ref = self.model_ref(cls.mod, nm) if nm else None
                    if ref is None and nm:
                        one = ix.unique(nm.split(".")[-1])
                        ref = ModelRef(one) if one is not None else None
                    if ref is not None:
                        models = [ref.model]
            kind = "manager" if any(e.split(".")[-1].endswith("Manager") for e in p.external_bases(cls)) and id(cls) not in ix.qs_models else "queryset"
            got = (kind, models, None) if kind == "manager" else ("queryset", models)
        else:
            model = None
            # `@register(Model) class ModelSerializer(Serializer)`: a class decorator that names the model it serves
            for d in cls.node.decorator_list:
                if isinstance(d, ast.Call) and d.args and model is None:
                    nm = dotted(d.args[0])
                    ref = self.model_ref(cls.mod, nm) if nm else None
                    model = ref.model if ref is not None else None
            for c in (p.mro(cls) if model is None else []):
                meta = c.inner.get("Meta")
                ref = None
                if meta is not None and "model" in meta.assigns:
                    nm = dotted(meta.assigns["model"])
                    ref = self.model_ref(c.mod, nm) if nm else None
                elif "model" in c.assigns:
                    nm = dotted(c.assigns["model"])
                    ref = self.model_ref(c.mod, nm) if nm else None
                if ref is not None:
                    model = ref.model
                    break
            got = ("other", model)
        self._ctx[id(cls)] = got
        return got

    def run(self) -> None:
        for mod in self.project.mods.values():
            self.walk_module(mod)
        self.per_call_pass()
        for nid, where in self.seen_roots.items():
            if nid in self.done_roots:
                self.stats.translated += 1
            else:
                self.stats.miss(self.root_reason.get(nid, "queryset built here; no place where it runs was found in the function"), where)
        self.stats.extra["lazy_load_sites"] = self.lazy
        self.stats.extra["related_reads_served_by_prefetch"] = self.prefetch_served
        self.stats.extra["models"] = len(self.index.models)
        if self.index.skipped:
            self.stats.extra["models_skipped"] = dict(self.index.skipped)

    def walk_module(self, mod: Mod) -> None:
        self._scope(mod, None, mod.tree.body, "", None)

    def per_call_pass(self) -> None:
        """Lazy loads one call away: a helper that reads a relation on the row its caller's loop passes in runs one query
        per row. Each such helper is read again with that parameter known as a row; only its lazy loads are emitted
        (marked per call), and loops.py links them to the caller's loop."""
        for mod, fn_def, params in self.row_calls.values():
            preset = {name: Inst(model, conf=MEDIUM, name=name, per_call=calls) for name, (model, calls) in params.items()}
            w = Walker(self, mod, None, fn_def.name, func=fn_def, emit=False, preset=preset)
            try:
                w.run(fn_def.body)
            except Exception:       # one helper we cannot read must never stop discovery
                if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                    raise
        # once per row without a call in the source: a serializer's fields over the rows it is handed, and a model
        # method called on a loop's row (orm_drf.py)
        from . import orm_drf
        orm_drf.run(self)

    def _scope(self, mod: Mod, cls: Cls | None, body: list, symbol: str, func, outer_env: dict | None = None) -> None:
        """Walk one scope (module, class body or function), then the functions and classes defined in it."""
        w = Walker(self, mod, cls, symbol, func=func, env=dict(outer_env or {}))
        try:
            w.run(body)
            if func is None and cls is not None:
                w.flush_class_level()
        except RecursionError:
            if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                raise
            self.stats.miss("internal: expression too deep", f"{mod.rel}:{getattr(func, 'lineno', 1)}")
        except Exception as e:      # one function we cannot read must never stop discovery
            if os.environ.get("CODECOP_ORM_DEBUG") and os.environ["CODECOP_ORM_DEBUG"] in mod.rel:
                raise
            self.stats.miss(f"internal error ({type(e).__name__})", f"{mod.rel}:{getattr(func, 'lineno', 1)}")
        for kind, node, owner in w.nested:
            if kind == "func":
                sym = (symbol + "." if symbol else "") + node.name
                self._scope(mod, owner, node.body, sym, node, w.env if func is not None else None)
            else:
                inner = owner
                self._scope(mod, inner, node.body, (symbol + "." if symbol else "") + node.name, None)


class Walker:
    def __init__(self, dj: Django, mod: Mod, cls: Cls | None, symbol: str, *, func=None, env: dict | None = None, emit: bool = True,
                 depth: int = 0, self_val=None, preset: dict | None = None):
        self.dj, self.mod, self.cls, self.symbol, self.func = dj, mod, cls, symbol, func
        self.env: dict = env if env is not None else {}
        self.emit, self.depth = emit, depth
        self.loop = 0
        self.returns: list = []
        self.nested: list = []
        self.lazy_seen: set = set()
        self.self_name = ""
        self.self_val = self_val
        self.captured: list | None = None     # in a custom manager/queryset method read for a caller: the statements it sends
        self.cond = 0         # depth of branches and loops the walk is inside
        self.maybe = 0        # depth of right-hand operands of `and` / `or`
        self.fwd = None       # (vararg name, kwarg name, the caller's extra positional nodes, extra keywords, the caller's walker)
        self.class_level = func is None and cls is not None
        if func is not None:
            self._params(func, preset or {})

    # ---- parameters --------------------------------------------------------------------------------------------
    def _params(self, func, preset: dict) -> None:
        args = func.args
        params = list(args.posonlyargs) + list(args.args)
        decos = {(dotted(d) or dotted(getattr(d, "func", None)) or "").split(".")[-1] for d in func.decorator_list}
        is_method = self.cls is not None and "staticmethod" not in decos and bool(params) and self.cls.methods.get(func.name) is func
        ctx = self.dj.class_ctx(self.cls) if self.cls is not None else None
        if is_method:
            first = params[0].arg
            self.self_name = first
            if self.self_val is None:
                self.self_val = self._self_value(ctx, "classmethod" in decos or first == "cls")
            if self.self_val is not None:
                self.env[first] = self.self_val
            else:
                self.env.pop(first, None)
            params = params[1:]
        cache = self.dj._ann_cache
        for i, a in enumerate(params + list(args.kwonlyargs)):
            v = None
            if a.annotation is not None:
                # what an annotation promises does not change: read it once, hand out a fresh value each time
                key = id(a.annotation)
                if key not in cache:
                    cache[key] = self.ann_value(a.annotation)
                t = cache[key]
                if isinstance(t, Inst):
                    v = Inst(t.model, conf=t.conf)
                elif isinstance(t, QS):
                    v = t.with_()
                else:
                    v = t
            if v is None and is_method and ctx is not None and ctx[0] == "other" and ctx[1] is not None and i == 0:
                # the row a serializer method, resolver or form works on
                if a.arg in ("obj", "instance", "root", "item") and (func.name.startswith(ROW_METHODS) or a.arg in ("obj", "instance")):
                    v = Inst(ctx[1], row=func.name.startswith(ROW_METHODS), conf=MEDIUM, name=a.arg)
                elif a.arg == "item_list" and func.name.startswith(ROW_METHODS):
                    v = Seq(Inst(ctx[1], conf=MEDIUM))
            if v is None and is_method and ctx is not None and ctx[0] == "other" and ctx[1] is not None and ctx[1].table \
                    and a.arg in ("queryset", "qs") and not func.name.startswith(("filter", "get_queryset", "search", "order")):
                # the rows a bulk mutation or admin action of a class with `Meta.model` was handed
                v = QS(ctx[1], (Op("mark", f"rows the caller selected ({a.arg})"),), conf=LOW)
            if isinstance(v, Inst):
                v.name = a.arg
                if is_method and func.name.startswith(ROW_METHODS) and self._serializer_like():
                    v.row = True        # called once per row when a list is serialized
            if v is not None:
                self.env[a.arg] = v
            else:
                self.env.pop(a.arg, None)
        for name, v in preset.items():
            if v is not None:
                self.env[name] = v
        for a in ([args.vararg] if args.vararg else []) + ([args.kwarg] if args.kwarg else []):
            self.env.pop(a.arg, None)

    def _serializer_like(self) -> bool:
        """A serializer, GraphQL type or resolver class: its row methods run once per row of a list."""
        if self.cls is None:
            return False
        names = [c.name for c in self.dj.project.mro(self.cls)] + [e.split(".")[-1] for e in self.dj.project.external_bases(self.cls)]
        return any(n.endswith(("Serializer", "ObjectType", "Resolver", "Schema")) for n in names)

    def _self_value(self, ctx, is_cls: bool):
        if ctx is None:
            return None
        if ctx[0] == "model":
            if ctx[1].abstract or not ctx[1].table:
                return None          # an abstract model has no table of its own: nothing is said about it
            return ModelRef(ctx[1]) if is_cls else Inst(ctx[1], name="self")
        if ctx[0] == "manager":
            models = ctx[1]
            if len(models) == 1:
                return Mgr(models[0], ctx[2], QS(models[0], qcls=ctx[2].qs_cls if ctx[2] else None), plain=True)
            return None
        if ctx[0] == "queryset":
            models = ctx[1]
            if len(models) == 1:
                return QS(models[0], (Op("mark", "filters of the queryset this method is called on"),), conf=MEDIUM, qcls=self.cls)
            return None
        return SelfV(self.cls, ctx[1])

    def ann_value(self, ann: ast.AST | None, depth: int = 0):
        """The value a type annotation promises: Model -> an instance, QuerySet[Model] -> a queryset, list[Model] -> a sequence."""
        if ann is None or depth > 4:
            return None
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            return self.ann_value(ann.left, depth + 1) or self.ann_value(ann.right, depth + 1)
        if isinstance(ann, ast.Subscript):
            head = (dotted(ann.value) or "").split(".")[-1]
            inner = ann.slice
            first = inner.elts[0] if isinstance(inner, ast.Tuple) and inner.elts else inner
            if head in ("Optional", "Annotated", "Final", "ClassVar", "Awaitable", "Coroutine"):
                return self.ann_value(first, depth + 1)
            if head in ("QuerySet", "Manager", "BaseManager", "RelatedManager", "ValuesQuerySet"):
                if head == "ValuesQuerySet":
                    return None
                v = self.ann_value(first, depth + 1)
                if isinstance(v, Inst):
                    return QS(v.model, (Op("mark", "filters applied by the caller"),), conf=MEDIUM)
                return None
            if head in ("list", "List", "Sequence", "Iterable", "Collection", "Iterator", "set", "Set", "frozenset", "tuple", "Tuple",
                        "Generator", "AbstractSet", "MutableSequence", "FrozenSet"):
                v = self.ann_value(first, depth + 1)
                return Seq(v) if isinstance(v, Inst) else None
            if head == "Union":
                for e in (inner.elts if isinstance(inner, ast.Tuple) else [inner]):
                    v = self.ann_value(e, depth + 1)
                    if v is not None:
                        return v
                return None
            if head == "type" or head == "Type":
                v = self.ann_value(first, depth + 1)
                return ModelRef(v.model) if isinstance(v, Inst) else None
            return None
        nm = dotted(ann)
        if not nm:
            return None
        ref = self.dj.model_ref(self.mod, nm)
        if ref is not None:
            return Inst(ref.model, conf=MEDIUM)
        # a queryset class of one model
        cls = self.dj.project.resolve_class(self.mod, nm)
        if cls is not None:
            ctx = self.dj.class_ctx(cls)
            if ctx[0] == "queryset" and len(ctx[1]) == 1:
                return QS(ctx[1][0], (Op("mark", "filters applied by the caller"),), conf=MEDIUM, qcls=cls)
        return None

    # ---- statements --------------------------------------------------------------------------------------------
    def run(self, body: list) -> None:
        for st in body:
            self.stmt(st)

    @staticmethod
    def _terminates(body: list) -> bool:
        return bool(body) and isinstance(body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))

    def _branch(self, body: list) -> dict:
        saved = self.env
        self.env = dict(saved)
        self.cond += 1
        try:
            self.run(body)
            return self.env
        finally:
            self.cond -= 1
            self.env = saved

    def _merge(self, a: dict, b: dict) -> dict:
        out = {}
        for name in set(a) | set(b):
            va, vb = a.get(name), b.get(name)
            if va is vb:
                if va is not None:
                    out[name] = va
                continue
            if isinstance(va, QS) and isinstance(vb, QS):
                m = merge_qs(va, vb)
                if m is not None:
                    if m is not va and m is not vb and (va.state["emitted"] and vb.state["emitted"]):
                        m.state["emitted"] = True
                    out[name] = m
                continue
            if isinstance(va, Inst) and isinstance(vb, Inst) and va.model is vb.model:
                out[name] = va if va.per_iter >= vb.per_iter else vb
                continue
            if isinstance(va, QObj) or isinstance(vb, QObj):
                keep = va if isinstance(va, QObj) else vb
                other = vb if keep is va else va
                if other is None or isinstance(other, QObj):
                    out[name] = QObj(lambda b, n=name: marker(n), name)
                continue
            if va is None or vb is None:
                keep = va if va is not None else vb
                if isinstance(keep, QS):
                    keep = keep.with_(conf=MEDIUM)
                    keep.state = (va or vb).state
                if isinstance(keep, (QS, Inst, ModelRef, Seq, Mgr)):
                    out[name] = keep
        return out

    def stmt(self, st: ast.stmt) -> None:
        t = type(st)
        if t is ast.Expr:
            v = self.ev(st.value)
            # a bare `qs` statement or `qs.filter(...)` alone runs nothing
            if isinstance(st.value, (ast.Await, ast.Yield, ast.YieldFrom)):
                pass
        elif t is ast.Assign:
            v = self.ev(st.value)
            for target in st.targets:
                self.bind(target, v, st.value)
        elif t is ast.AnnAssign:
            if st.value is not None:
                v = self.ev(st.value)
                if v is None:
                    v = self.ann_value(st.annotation)
                self.bind(st.target, v, st.value)
            elif isinstance(st.target, ast.Name):
                v = self.ann_value(st.annotation)
                if v is not None:
                    self.env[st.target.id] = v
        elif t is ast.AugAssign:
            cur = self.ev(st.target) if isinstance(st.target, ast.Name) else None
            if isinstance(cur, QObj) and isinstance(st.op, (ast.BitOr, ast.BitAnd)):
                other, roots = self._held(self.pfn, st.value)
                joiner = " OR " if isinstance(st.op, ast.BitOr) else " AND "
                self.env[st.target.id] = QObj(_combine([cur.fn, other], joiner), cur.label, cur.roots | roots)
            elif isinstance(cur, QS) and isinstance(st.op, (ast.BitOr, ast.BitAnd)):
                other = self.ev(st.value)
                self.env[st.target.id] = _union(cur, other, isinstance(st.op, ast.BitOr)) if isinstance(other, QS) else \
                    cur.add(_COMBINED, conf=MEDIUM)
            else:
                self.use(st.value)
                if isinstance(st.target, ast.Name):
                    self.env.pop(st.target.id, None)
        elif t is ast.Return:
            if st.value is not None:
                v = self.ev(st.value)
                self.returns.append(v)
                self.consume(st.value, v, "returned")
            else:
                self.returns.append(None)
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
            body_env = self.env
            self.env = self._merge(body_env, pre)
            if st.orelse:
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
            if st.orelse:
                self.run(st.orelse)
        elif t in (ast.With, ast.AsyncWith):
            for item in st.items:
                v = self.ev(item.context_expr)
                if item.optional_vars is not None:
                    self.bind(item.optional_vars, None, None)
            self.run(st.body)
        elif t is ast.Try or t.__name__ == "TryStar":
            self.run(st.body)
            after = self.env
            merged = after
            for h in st.handlers:
                got = self._branch(h.body)      # walked either way: a handler that returns still sends its statements
                merged = self._merge(merged, got) if not self._terminates(h.body) else merged
            self.env = dict(merged)
            self.run(st.orelse)
            self.run(st.finalbody)
        elif t in (ast.FunctionDef, ast.AsyncFunctionDef):
            for d in st.decorator_list:
                self.use(d)
            self.nested.append(("func", st, self.cls if self.class_level else None))
            self.env.pop(st.name, None)
        elif t is ast.ClassDef:
            owner = None
            if self.class_level:
                owner = self.cls.inner.get(st.name)
            elif self.func is None and self.cls is None:
                owner = self.mod.classes.get(st.name)
                if owner is not None and owner.node is not st:
                    owner = Cls(self.mod, st)
            if owner is None:
                owner = Cls(self.mod, st)
            self.nested.append(("class", st, owner))
        elif t is ast.Delete:
            for target in st.targets:
                if isinstance(target, ast.Name):
                    self.env.pop(target.id, None)
        elif t.__name__ == "Match":
            self.use(st.subject)
            pre = self.env
            merged = pre
            for case in st.cases:
                merged = self._merge(merged, self._branch(case.body))
            self.env = merged
        elif t in (ast.Raise, ast.Assert):
            for child in ast.iter_child_nodes(st):
                if isinstance(child, ast.expr):
                    self.use(child)
        # import, global, pass, break, continue: nothing to do

    def flush_class_level(self) -> None:
        """A class attribute that holds a queryset (`queryset = Model.objects.all()`) is run by the framework."""
        for name, v in list(self.env.items()):
            if isinstance(v, QS) and not v.state["emitted"] and name in self.cls.assigns:
                node = self.cls.assigns[name]
                self.emit_select(node, v.with_(conf=MEDIUM, note="class-level queryset: run by the framework, or refined first by the "
                                                                 "methods that use it"), share=v)

    def bind(self, target: ast.AST, v, value_node) -> None:
        if isinstance(target, ast.Name):
            if isinstance(v, (QS, Inst, ModelRef, Mgr, Seq, QObj, XV, TupleV, PrefetchV, SelfV)):
                if isinstance(v, Inst) and not v.name:
                    v.name = target.id
                if isinstance(v, QS):
                    v.state.setdefault("loop", self.loop)       # where the queryset object was made
                self.env[target.id] = v
            else:
                self.env.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = v.items if isinstance(v, TupleV) else None
            if items is None and isinstance(v, QS) and value_node is not None:
                self.consume(value_node, v, "unpacked")
            for i, el in enumerate(target.elts):
                self.bind(el.value if isinstance(el, ast.Starred) else el, items[i] if items is not None and i < len(items) else None, None)
        elif isinstance(target, ast.Attribute):
            self.ev(target.value)
            if value_node is not None:
                self.consume(value_node, v, "stored on an attribute")
        elif isinstance(target, ast.Subscript):
            self.use(target.value)
            self.use(target.slice)
            if value_node is not None:
                self.consume(value_node, v, "stored in a container")

    # ---- consumption -------------------------------------------------------------------------------------------
    def use(self, node: ast.AST | None, how: str = "") -> object:
        """Evaluate an expression whose value is used: a queryset used is a queryset run."""
        if node is None:
            return None
        v = self.ev(node)
        self.consume(node, v, how)
        return v

    def consume(self, node: ast.AST, v, how: str = "") -> None:
        if isinstance(v, QS):
            if how == "returned" and not self.emit:
                return
            if how == "returned":
                ctx = self.dj.class_ctx(self.cls) if self.cls is not None and not v.roots else None
                if ctx is not None and ctx[0] in ("manager", "queryset"):
                    return
                self.emit_select(node, v.with_(conf=MEDIUM, note=RETURNED), share=v)
            elif how.startswith("passed"):
                self.emit_select(node, v.with_(note=f"queryset {how}, which may refine it before it runs"), share=v)
            elif how == "stored in a container":
                self.emit_select(node, v.with_(note=HANDED_ON), share=v)
            else:
                self.emit_select(node, v, share=v)
        elif isinstance(v, TupleV):
            for item in v.items:
                if isinstance(item, QS):
                    self.consume(node, item, how)

    def iterate(self, node: ast.AST, v):
        """The element a loop over `v` binds, emitting the SELECT when `v` is a queryset."""
        if isinstance(v, QS):
            self.emit_select(node, v, share=v)
            if v.has("values"):
                return None
            return Inst(v.model, origin=v, per_iter=self.loop + 1, conf=v.conf)
        if isinstance(v, Seq):
            e = v.elem
            if isinstance(e, Inst):
                return Inst(e.model, origin=e.origin, path=e.path, per_iter=self.loop + 1, row=e.row, conf=e.conf)
            return e
        return None

    # ---- expressions -------------------------------------------------------------------------------------------
    def ev(self, node: ast.AST | None):
        if node is None:
            return None
        t = type(node)
        if t is ast.Name:
            if node.id in self.env:
                return self.env[node.id]
            return self.dj.model_ref(self.mod, node.id)
        if t is ast.Attribute:
            return self.ev_attr(node)
        if t is ast.Call:
            return self.ev_call(node)
        if t is ast.Constant:
            return None
        if t is ast.Await:
            return self.ev(node.value)
        if t is ast.Subscript:
            base = self.ev(node.value)
            if isinstance(base, QS):
                return self.subscript(node, base)
            self.use(node.slice)
            if isinstance(base, Seq):
                return base if isinstance(node.slice, ast.Slice) else base.elem
            if isinstance(base, TupleV):
                ok, i = const(node.slice)
                if ok and isinstance(i, int) and 0 <= i < len(base.items):
                    return base.items[i]
            self.consume(node.value, base)
            return None
        if t in (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp):
            return self.comprehension(node)
        if t is ast.IfExp:
            self.use(node.test)
            a, b = self.ev(node.body), self.ev(node.orelse)
            if a is b:
                return a
            if isinstance(a, QS) and isinstance(b, QS):
                m = merge_qs(a, b)
                if m is not None:
                    return m
                self.consume(node.body, a)
                self.consume(node.orelse, b)
                return None
            if isinstance(a, QS) or isinstance(b, QS):
                keep = a if isinstance(a, QS) else b
                return keep.with_(conf=MEDIUM)
            return a if a is not None else b
        if t is ast.BoolOp:
            vals = [self.ev(node.values[0])]
            self.maybe += 1         # `a or b`: b runs only on some values of a
            try:
                vals += [self.ev(v) for v in node.values[1:]]
            finally:
                self.maybe -= 1
            typed = [v for v in vals if isinstance(v, (QS, Inst, Seq))]
            for n, v in zip(node.values[:-1], vals[:-1]):
                self.consume(n, v)          # `qs or default` tests the queryset: it runs
            return typed[-1] if typed else None
        if t is ast.BinOp:
            if isinstance(node.op, (ast.BitOr, ast.BitAnd)):
                if _is_q(node):
                    return self._q(node)
                a, b = self.ev(node.left), self.ev(node.right)
                if isinstance(a, QObj) or isinstance(b, QObj):
                    return self._q(node)
                if isinstance(a, QS) and isinstance(b, QS):
                    return _union(a, b, isinstance(node.op, ast.BitOr))
                self.consume(node.left, a)
                self.consume(node.right, b)
                return None
            self.use(node.left)
            self.use(node.right)
            return None
        if t is ast.UnaryOp:
            if isinstance(node.op, ast.Invert) and _is_q(node):
                return self._q(node)
            v = self.use(node.operand)
            return None
        if t is ast.NamedExpr:
            v = self.ev(node.value)
            self.bind(node.target, v, None)
            return v
        if t is ast.Starred:
            return self.ev(node.value)
        if t is ast.Lambda:
            saved = self.env
            self.env = dict(saved)
            for a in node.args.args:
                self.env.pop(a.arg, None)
            try:
                self.use(node.body)
            finally:
                self.env = saved
            return None
        if t in (ast.Yield, ast.YieldFrom):
            if node.value is not None:
                self.use(node.value, "returned")
            return None
        if t in (ast.Tuple, ast.List, ast.Set):
            vals = [self.ev(e) for e in node.elts]
            if t is ast.Tuple and any(isinstance(v, (Inst, QS)) for v in vals):
                return TupleV(vals)
            for e, v in zip(node.elts, vals):
                self.consume(e, v, "stored in a container")
            insts = [v for v in vals if isinstance(v, Inst)]
            return Seq(insts[0]) if insts and len(insts) == len(vals) else None
        if t is ast.Dict:
            for k in node.keys:
                if k is not None:
                    self.use(k)
            for v in node.values:
                self.use(v, "stored in a container")
            return None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.use(child)
            elif isinstance(child, ast.keyword):
                self.use(child.value)
            elif isinstance(child, ast.comprehension):
                self.use(child.iter)
            elif isinstance(child, ast.FormattedValue):
                self.use(child.value)
        return None

    def comprehension(self, node):
        saved = self.env
        self.env = dict(saved)
        entered = 0
        try:
            for i, gen in enumerate(node.generators):
                it = self.ev(gen.iter)
                elem = self.iterate(gen.iter, it)
                self.loop += 1
                entered += 1
                self.bind(gen.target, elem, None)
                for cond in gen.ifs:
                    self.use(cond)
            if isinstance(node, ast.DictComp):
                self.use(node.key)
                self.use(node.value)
                return None
            v = self.ev(node.elt)
            self.consume(node.elt, v)
            if isinstance(v, Inst):
                return Seq(Inst(v.model, origin=v.origin, path=v.path, conf=v.conf))
            return None
        finally:
            self.loop -= entered
            self.env = saved

    def subscript(self, node: ast.Subscript, qs: QS):
        s = node.slice
        if isinstance(s, ast.Slice):
            if s.step is not None:
                self.consume(node.value, qs)
                return Seq(Inst(qs.model, origin=qs))
            lo = self.plain_value(s.lower) if s.lower is not None else None
            hi = self.plain_value(s.upper) if s.upper is not None else None
            return qs.add(Op("slice", (lo, hi)))
        idx = self.plain_value(s)
        one = qs.add(Op("slice", (idx, _plus_one(idx))))
        b, notes, conf = self.compile(one)
        self.site(node, one, b.select(force_pk=False), "select", conf, notes)
        return Inst(qs.model, origin=qs, per_iter=self.loop, conf=qs.conf)

    def plain_value(self, node: ast.AST) -> str:
        ok, v = const(node)
        if ok and not isinstance(v, list):
            s = sql_literal(v)
            if s is not None:
                return s
        self.use(node)
        return marker(src(node))

    # ---- attributes --------------------------------------------------------------------------------------------
    def ev_attr(self, node: ast.Attribute):
        attr = node.attr
        dj = self.dj
        if attr == "through" and isinstance(node.value, ast.Attribute):
            # `Model.m2m_field.through`: the model of the many-to-many table
            owner = self.ev(node.value.value)
            if isinstance(owner, ModelRef):
                f = owner.model.fields.get(node.value.attr)
                if f is None:
                    rel = owner.model.reverse.get(node.value.attr)
                    f = rel.field if rel is not None and rel.kind == "rev_m2m" else None
                t = (f.through or f.auto_through) if f is not None and f.kind == "m2m" else None
                return ModelRef(t, owner.conf) if t is not None and t.table else None
        base = self.ev(node.value)
        if isinstance(base, ModelRef):
            m = base.model
            if attr in m.managers:
                return self.manager(node, m, m.managers[attr], base.conf)
            if attr == "objects":
                return self.manager(node, m, Manager("objects"), base.conf)
            return None
        if isinstance(base, Inst):
            return self.inst_attr(node, base)
        if isinstance(base, Mgr):
            if attr == "model":
                return ModelRef(base.model)
            return None
        if isinstance(base, QS):
            if attr == "model":
                return ModelRef(base.model)
            if attr in ("query", "db", "ordered"):
                return None
            self.consume(node.value, base)
            return None
        if isinstance(base, SelfV):
            return self.self_attr(node, base)
        if isinstance(base, Seq) or isinstance(base, TupleV):
            return None
        if base is None:
            if attr[:1].isupper():
                # `models.Product`, `product_models.Product`: a model reached through a module
                full = dotted(node)
                if full and full.split(".")[0] not in self.env:
                    ref = dj.model_ref(self.mod, full)
                    if ref is not None:
                        return ref
            if attr in ("objects", "_default_manager", "_base_manager"):
                nm = dotted(node.value)
                if nm:
                    if nm.split(".")[0] in self.env and "." not in nm:
                        return None
                    ref, why = dj.guess_model(self.mod, nm)
                    if ref is not None:
                        return self.manager(node, ref.model, ref.model.managers.get(attr) or Manager(attr), ref.conf)
                    if nm.split(".")[-1] in ("self", "cls") or nm.endswith((".model", "__class__", "model_class", "Meta.model")) \
                            or nm.split(".")[-1].islower():
                        why = "receiver is a variable holding a model class"
                    if id(node) not in dj.counted_nodes:
                        dj.counted_nodes.add(id(node))
                        dj.stats.seen += 1
                        dj.stats.miss(why, f"{self.mod.rel}:{node.lineno}")
                    return UNK
                else:
                    inner = node.value
                    # apps.get_model("app", "Model").objects, get_user_model().objects, type(self).objects
                    ref = self.model_from_call(inner) if isinstance(inner, ast.Call) else None
                    if ref is not None:
                        return self.manager(node, ref.model, ref.model.managers.get(attr) or Manager(attr), ref.conf)
                    if id(node) not in dj.counted_nodes:
                        dj.counted_nodes.add(id(node))
                        dj.stats.seen += 1
                        dj.stats.miss("receiver is an expression holding a model class", f"{self.mod.rel}:{node.lineno}")
                    return UNK
            if attr == "user":
                nm = dotted(node.value) or ""
                if nm.split(".")[-1] in ("request", "context", "_request") and dj.index.auth_user is not None:
                    return Inst(dj.index.auth_user, conf=LOW, name=nm + ".user")
            # `voucher.codes`, `instance.page_type.attributepage`: a row told by its name and the relation it declares
            inst = self.by_name(node.value, lambda m: declares_attr(m, attr))
            if inst is not None:
                return self.inst_attr(node, inst)
        return None

    def by_name(self, recv: ast.AST, declares) -> Inst | None:
        """A receiver no assignment types, taken as a row of the model its name tells (orm_django_names)."""
        nm = dotted(recv)
        if not nm:
            return None
        head = nm.split(".")[0]
        if ("." not in nm and nm in self.env) or head in self.mod.imports or head in self.mod.classes:
            return None
        dj = self.dj
        if nm in ("instance", "obj", "node", "object", "root") and self.cls is not None:
            # the row a mutation, form or admin class with `Meta.model` works on, when that model declares what follows
            ctx = dj.class_ctx(self.cls)
            if ctx[0] == "other" and ctx[1] is not None and ctx[1].table and declares(ctx[1]):
                return Inst(ctx[1], conf=LOW, name=nm)
            return None
        if dj.names is None:
            dj.names = Names(dj.index)
        m = dj.names.model_for(nm, declares)
        return Inst(m, conf=LOW, name=nm) if m is not None else None

    def model_from_call(self, call: ast.Call) -> ModelRef | None:
        fn = dotted(call.func) or ""
        last = fn.split(".")[-1]
        ix = self.dj.index
        if last == "get_user_model" and ix.auth_user is not None:
            return ModelRef(ix.auth_user)
        if last == "get_model":
            parts = [str_const(a) for a in call.args]
            if len(parts) == 1 and parts[0] and "." in parts[0]:
                parts = parts[0].split(".")
            if len(parts) == 2 and all(parts):
                m = ix.by_label.get((parts[0].lower(), parts[1].lower()))
                return ModelRef(m, MEDIUM) if m is not None else None
        if last == "type" and len(call.args) == 1:
            v = self.ev(call.args[0])
            if isinstance(v, Inst):
                return ModelRef(v.model)
        return None

    def manager(self, node: ast.AST, model: Model, mgr: Manager, conf: int) -> Mgr:
        dj = self.dj
        nid = id(node)
        if nid not in dj.seen_roots:
            dj.seen_roots[nid] = f"{self.mod.rel}:{node.lineno}"
            dj.stats.seen += 1
        base = QS(model, roots=frozenset([nid]), conf=conf, qcls=mgr.qs_cls, sink=src(node))
        if mgr.cls is not None:
            key = ("mgr", id(model), id(mgr.cls))
            cached = dj._helper_cache.get(key)
            if cached is None:
                cached = ((), HIGH, ())
                found = dj.project.find_method(mgr.cls, "get_queryset")
                if found is not None:
                    got = self.call_def(found[0], found[1], Mgr(model, mgr, QS(model, qcls=mgr.qs_cls), plain=True), None, [], {})
                    if isinstance(got, QS) and got.model is model:
                        cached = (got.ops, got.conf, got.notes)
                    elif _refines(found[1]):
                        cached = ((Op("mark", f"filters of {found[0].name}.get_queryset()"),), MEDIUM, ())
                dj._helper_cache[key] = cached
            base = QS(model, cached[0], frozenset([nid]), max(conf, cached[1]), cached[2], None, src(node), mgr.qs_cls)
        return Mgr(model, mgr, base)

    def self_attr(self, node: ast.Attribute, sv: SelfV):
        attr = node.attr
        p = self.dj.project
        if attr in ("instance", "object") and sv.model is not None:
            return Inst(sv.model, conf=MEDIUM, name="self." + attr)
        if attr == "model":
            found = p.find_attr(sv.cls, "model")
            nm = dotted(found[1]) if found else None
            ref = self.dj.model_ref(found[0].mod, nm) if nm else None
            return ref or (ModelRef(sv.model) if sv.model is not None else None)
        if attr == "queryset":
            return self.class_queryset(sv)
        found = p.find_attr(sv.cls, attr)
        if found is not None and isinstance(found[1], (ast.Call, ast.Attribute, ast.Name)) and self.depth < SETTINGS["orm_helper_depth"]:
            nm = dotted(found[1])
            if nm:
                ref = self.dj.model_ref(found[0].mod, nm)
                if ref is not None:
                    return ref
        return None

    def class_queryset(self, sv: SelfV):
        p = self.dj.project
        found = p.find_attr(sv.cls, "queryset")
        if found is not None:
            w = Walker(self.dj, found[0].mod, found[0], found[0].qual, emit=False, depth=self.depth + 1)
            v = w.ev(found[1])
            if isinstance(v, Mgr):
                v = v.base
            if isinstance(v, QS):
                return v.with_()
        found = p.find_attr(sv.cls, "model")
        if found is not None:
            nm = dotted(found[1])
            ref = self.dj.model_ref(found[0].mod, nm) if nm else None
            if ref is not None:
                return QS(ref.model, conf=MEDIUM)
        return None

    def inst_attr(self, node: ast.Attribute, inst: Inst):
        attr = node.attr
        m = inst.model
        if attr in ("__class__", "_meta_model"):
            return ModelRef(m)
        if attr == "objects" or attr in m.managers and attr not in m.fields:
            return None
        f = m.fields.get(attr)
        if f is not None:
            if f.kind in ("fk", "o2o"):
                if f.target is None:
                    return None
                child = Inst(f.target, origin=inst.origin, path=inst.path + (attr,), per_iter=inst.per_iter, row=inst.row,
                             conf=max(inst.conf, MEDIUM if inst.origin is None else HIGH), name=(inst.name + "." if inst.name else "") + attr,
                             per_call=inst.per_call)
                if isinstance(node.ctx, ast.Load):
                    self.lazy_fk(node, inst, f, child)
                return child
            if f.kind == "m2m" and f.target is not None and f.m2m_table and f.m2m_from:
                t = f.target
                pk = t.pk.column if t.pk else "id"
                who = unmark(inst.name or m.name.lower())
                fn = (lambda b, f=f, pk=pk, who=who: f"{b.join(('<m2m>',), f.m2m_table, f'{b.root}.{pk}', f.m2m_to, left=False)}.{f.m2m_from} = "
                      + marker(f"{who}.pk"))
                base = QS(t, (Op("where", (fn, False, f"{attr} of {who}")),), conf=inst.conf)
                base.lazy = (inst, attr, 1)
                base.sink = src(node)
                return Mgr(t, t.managers.get("objects") or Manager("objects"), base)
            return None
        rel = m.reverse.get(attr)
        if rel is not None and rel.model.table:
            far = rel.model
            who = unmark(inst.name or m.name.lower())
            if rel.kind in ("rev_fk", "rev_o2o"):
                col = rel.field.column
                fn = lambda b, col=col, who=who: f"{b.root}.{col} = " + marker(f"{who}.pk")
                base = QS(far, (Op("where", (fn, False, f"{attr} of {who}")),), conf=inst.conf)
                base.lazy = (inst, attr, 1)
                base.sink = src(node)
                if rel.kind == "rev_o2o":
                    child = Inst(far, origin=inst.origin, path=inst.path + (attr,), per_iter=inst.per_iter, row=inst.row, conf=max(inst.conf, MEDIUM),
                                 name=(inst.name + "." if inst.name else "") + attr, per_call=inst.per_call)
                    if isinstance(node.ctx, ast.Load):
                        self.lazy_rel(node, inst, attr, base)
                    return child
                return Mgr(far, far.managers.get("_default_manager") or Manager("objects"), base)
            f2 = rel.field
            if f2.m2m_table and f2.m2m_from and far.pk is not None:
                fn = (lambda b, f2=f2, far=far, who=who: f"{b.join(('<m2m>',), f2.m2m_table, f'{b.root}.{far.pk.column}', f2.m2m_from, left=False)}.{f2.m2m_to} = "
                      + marker(f"{who}.pk"))
                base = QS(far, (Op("where", (fn, False, f"{attr} of {who}")),), conf=inst.conf)
                base.lazy = (inst, attr, 1)
                base.sink = src(node)
                return Mgr(far, far.managers.get("_default_manager") or Manager("objects"), base)
            return None
        if attr == "pk" or m.field_by_attname(attr) is not None:
            return None
        # a property or method of the model with a declared return type
        if m.cls is not None:
            found = self.dj.project.find_method(m.cls, attr)
            if found is not None and found[1].returns is not None and any(
                    (dotted(d) or "").split(".")[-1] in ("property", "cached_property") for d in found[1].decorator_list):
                w = Walker(self.dj, found[0].mod, found[0], found[0].qual, emit=False, depth=self.depth + 1)
                v = w.ann_value(found[1].returns)
                if isinstance(v, Inst):
                    v.per_iter, v.name = 0, (inst.name + "." if inst.name else "") + attr
                return v
        return None

    # ---- lazy loads (the N+1 shape) ---------------------------------------------------------------------------
    def _covered(self, inst: Inst, path: tuple) -> bool:
        o = inst.origin
        if o is None:
            return False
        want = "__".join(path)
        for op in o.ops:
            if op.kind == "sr":
                if op.data is None:
                    return True
                if any(p == want or p.startswith(want + "__") for p in op.data):
                    return True
            elif op.kind == "pf":
                for spec in op.data:
                    if spec.path and (spec.path == want or spec.path.startswith(want + "__")):
                        return True
            elif op.kind in ("values",):
                return True
        return False

    def _lazy_ok(self, inst: Inst) -> bool:
        if inst.per_call:       # rows of different models passed in the same place are not read as one
            return bool(SETTINGS["orm_lazy_loads"]) and all(o is not False for o, _ in inst.per_call)
        if not SETTINGS["orm_lazy_loads"] or not self.emit:
            return False
        return bool(inst.row or (inst.per_iter and self.loop >= inst.per_iter))

    def _per_call(self, inst: Inst, path: tuple) -> tuple[int, str] | None:
        """A lazy read on a parameter callers fill with their loop's row: None when a caller loaded the relation with the
        rows (select_related / prefetch_related), else the confidence and the reason, naming the callers. A caller whose
        rows came from something not read is an assumption: low confidence (guessed, never proven by rule)."""
        calls = inst.per_call or []
        unknown = False
        for origin, _ in calls:
            if isinstance(origin, tuple):
                # rows a parent's related manager returned (`post.children.all()`): Django sets the foreign key back to
                # the parent on each of them (one shared object, read once), and the parent may have prefetched the rest
                parent, accessor = origin
                rel = parent.model.reverse.get(accessor)
                if rel is not None and rel.kind == "rev_fk" and path[0] == rel.field.name:
                    return None
                if parent.origin is None:
                    unknown = True
                elif self._covered(parent, parent.path + (accessor,) + path):
                    return None
            elif origin is None:
                unknown = True
            elif self._covered(Inst(inst.model, origin=origin), path):
                return None
        where = ", ".join(dict.fromkeys(w for _, w in calls))
        head = f"lazy load of `{'.'.join(path)}` on the row the caller passes in, once per call; the caller runs it for each row of a loop ({where})"
        if self.cond or self.maybe:
            return LOW, head + "; read only on some run-time condition"
        if unknown:
            return LOW, head + "; assumed: the rows were loaded without select_related/prefetch_related for it"
        return MEDIUM, head + " and its queryset has no select_related/prefetch_related for it"

    def _emit_per_call(self, node: ast.AST, model: Model, sql: str, conf: int, why: str) -> None:
        self.dj.out.emit(self.mod, node, self.symbol, sql, sink=src(node), in_loop=False, model=model.label, operation="lazy_load",
                         confidence=CONF[conf], notes=why, engine=self.dj.engine)
        self.dj.lazy += 1

    def lazy_fk(self, node: ast.Attribute, inst: Inst, f, child: Inst) -> None:
        if not self._lazy_ok(inst) or inst.new:
            return
        path = inst.path + (f.name,)
        if inst.per_call:
            got = self._per_call(inst, path)
            key = (inst.name.split(".")[0], path, inst.model.table)
            t = f.target
            if got is None or key in self.lazy_seen or t is None or not t.table or t.pk is None:
                return
            self.lazy_seen.add(key)
            b = Build(t)
            tcol = t.fields[f.to_field].column if f.to_field and f.to_field in t.fields else t.pk.column
            who = unmark(inst.name or inst.model.name.lower())
            self._emit_per_call(node, t, b.select(extra_where=[f"{b.root}.{tcol} = " + marker(f"{who}.{f.column}")], limit="21", order=False),
                                *got)
            return
        if self._covered(inst, path):
            return
        key = (inst.name.split(".")[0], path, inst.model.table)
        if key in self.lazy_seen:
            return
        self.lazy_seen.add(key)
        t = f.target
        if t is None or not t.table or t.pk is None:
            return
        b = Build(t)
        tcol = t.fields[f.to_field].column if f.to_field and f.to_field in t.fields else t.pk.column
        who = unmark(inst.name or inst.model.name.lower())
        sql = b.select(extra_where=[f"{b.root}.{tcol} = " + marker(f"{who}.{f.column}")], limit="21", order=False)
        if inst.origin is not None:
            conf = MEDIUM
            why = (f"lazy load of `{'.'.join(path)}` for each row: the queryset the rows were loaded with in this function has no "
                   "select_related/prefetch_related for it")
        else:
            conf = LOW
            why = (f"lazy load of `{'.'.join(path)}`; assumed: the instance was loaded without select_related/prefetch_related for it "
                   "(it was loaded outside this function)")
        if inst.row and not (inst.per_iter and self.loop >= inst.per_iter):
            why += "; runs once per row the serializer or resolver handles"
        if not f.null:
            pass
        self.raw_site(node, t, sql, "lazy_load", max(conf, inst.conf if inst.origin is None else conf), [why],
                      in_loop=bool(inst.per_iter and self.loop >= inst.per_iter), sink=src(node))
        self.dj.lazy += 1

    def lazy_rel(self, node: ast.Attribute, inst: Inst, attr: str, base: QS) -> None:
        if not self._lazy_ok(inst):
            return
        if inst.per_call:
            got = self._per_call(inst, inst.path + (attr,))
            key = (inst.name.split(".")[0], inst.path + (attr,), inst.model.table)
            if got is None or key in self.lazy_seen:
                return
            self.lazy_seen.add(key)
            self._emit_per_call(node, base.model, Build(base.model).apply(base).select(limit="21", order=False), *got)
            return
        if self._covered(inst, inst.path + (attr,)):
            return
        key = (inst.name.split(".")[0], inst.path + (attr,), inst.model.table)
        if key in self.lazy_seen:
            return
        self.lazy_seen.add(key)
        b = Build(base.model).apply(base)
        conf = MEDIUM if inst.origin is not None else LOW
        why = f"lazy load of the reverse one-to-one `{attr}` for each row"
        self.raw_site(node, base.model, b.select(limit="21", order=False), "lazy_load", conf, [why],
                      in_loop=bool(inst.per_iter and self.loop >= inst.per_iter), sink=src(node))
        self.dj.lazy += 1

    # ---- calls -------------------------------------------------------------------------------------------------
    def args_use(self, call: ast.Call, how: str = "") -> None:
        for a in call.args:
            self.use(a, how)
        for k in call.keywords:
            if k.arg in ("queryset", "qs"):
                v = self.ev(k.value)          # a queryset handed over as an option is not run here
                if isinstance(v, Mgr):
                    v = v.base
                if isinstance(v, QS) and k.arg == "queryset" and self.field_validation(call, k.value, v):
                    continue
                if isinstance(v, QS):
                    for r in v.roots:
                        self.dj.root_reason.setdefault(r, "queryset handed to a framework option (`queryset=`), which runs it elsewhere")
            else:
                self.use(k.value, how)

    def field_validation(self, call: ast.Call, node: ast.AST, qs: QS) -> bool:
        """`queryset=X.objects...` handed to a model choice field or filter (Django forms ModelChoiceField /
        ModelMultipleChoiceField, django-filter ModelChoiceFilter / ModelMultipleChoiceFilter, DRF RelatedField and
        their subclasses): the field runs the queryset when it validates submitted values, `get(<key>=value)` for a
        single value and `filter(<key>__in=values)` for several, the key being `to_field_name` / `slug_field` or the
        primary key. That statement is the site. A field whose lookup is its own (content-type fields parse
        "app.model") gets a run-time predicate. False when the callee is not such a field."""
        name = (dotted(call.func) or "").split(".")[-1]
        if not FIELD_CALLEE.search(name):
            return False
        multiple = bool(re.search(r"Multiple", name))
        key = str_const(kwarg(call, "to_field_name")) or str_const(kwarg(call, "slug_field")) or "pk"
        notes = [f"queryset handed to {name}: run when the field validates submitted values"]
        if kwarg(call, "many") is not None and not multiple:
            # DRF `many=True`: a ManyRelatedField validates each value through the child field, one get() per value
            notes.append("many=True: one get() per submitted value")
        conf = MEDIUM
        if "ContentType" in name:
            label = f"lookup made by {name} from the submitted value"
            pred = (lambda b, label=label: marker(label))
            conf = LOW
        elif multiple:
            def pred(b, key=key):
                return b.lookup(key + "__in", lambda b2, op: "(" + marker("values submitted to the field") + ")")
        else:
            def pred(b, key=key):
                return b.lookup(key, lambda b2, op: marker("value submitted to the field"))
        q = qs.add(Op("where", (pred, False, f"{key} from {name}"), line=getattr(node, "lineno", 0)), conf=conf)
        b, notes0, conf0 = self.compile(q)
        if multiple:
            sql = b.select()
            op = "select"
        else:
            sql = b.select(limit="21" if b.hi is None else None, order=False)
            op = "get"
        notes, conf = self._finish(b, notes0 + notes, max(conf0, conf))
        self.site(node, q, sql, op, conf, notes)
        return True

    def ev_call(self, call: ast.Call):
        fn = call.func
        dj = self.dj
        if call.args:
            # `SomeQuerySet(self.model, using=self._db)` / `self._queryset_class(self.model, ...)`: a queryset of that model
            callee = dotted(fn) or ""
            last = callee.split(".")[-1]
            if last.endswith(("QuerySet", "Queryset")) or last == "_queryset_class":
                first = self.ev(call.args[0])
                if isinstance(first, ModelRef) and first.model.table:
                    sv = self.self_val
                    base = sv.base if isinstance(sv, Mgr) else None
                    qcls = dj.project.resolve_class(self.mod, callee) if last != "_queryset_class" else None
                    return QS(first.model, roots=base.roots if base is not None else frozenset(), conf=first.conf,
                              qcls=qcls or (base.qcls if base is not None else None), sink=base.sink if base is not None else "")
        if isinstance(fn, ast.Attribute):
            method = fn.attr
            # super().method(...)
            if isinstance(fn.value, ast.Call) and isinstance(fn.value.func, ast.Name) and fn.value.func.id == "super":
                return self.super_call(call, method)
            recv = self.ev(fn.value)
            if isinstance(recv, Mgr):
                return self.mgr_call(call, recv, method)
            if isinstance(recv, QS):
                return self.qs_call(call, recv, method)
            if isinstance(recv, Inst):
                return self.inst_call(call, recv, method)
            if isinstance(recv, ModelRef):
                return self.model_call(call, recv, method)
            if isinstance(recv, SelfV):
                return self.self_call(call, recv, method)
            if isinstance(recv, QObj):
                self.args_use(call)
                return recv
            if isinstance(recv, Seq):
                self.args_use(call)
                return recv.elem if method in ("pop", "popleft") else None
            if recv is UNK:
                self.args_use(call)
                return UNK
            # module.function(...)
            nm = dotted(fn)
            if nm and recv is None:
                last = nm.split(".")[-1]
                if last in ("get_object_or_404", "get_list_or_404", "aget_object_or_404", "aget_list_or_404"):
                    return self.shortcut(call, last)
                if last == "get_model" or last == "get_user_model":
                    ref = self.model_from_call(call)
                    if ref is not None:
                        return ref
                if last in EXPR_NAMES and last != "Q":
                    return self._x(call)
                if last == "Q":
                    return self._q(call)
                if last == "Prefetch":
                    return self.prefetch_obj(call)
                got = dj.project.resolve(self.mod, nm)
                if got is not None and got[0] == "func":
                    return self.call_function(call, got[1], None, got[2])
                if got is not None and got[0] == "class":
                    ref = dj.model_ref(self.mod, nm)
                    if ref is not None:
                        self.args_use(call)
                        return Inst(ref.model, new=True, per_iter=self.loop)
            if recv is None and (method in INSTANCE_SQL and not call.args or method not in INSTANCE_SQL and method[:1] != "_"):
                # `profile.save()`, `request.profile.save()`, `checkout.get_total()`: a row told by its name and a
                # method its model has
                inst = self.by_name(fn.value, lambda m: declares_method(dj.project, m, method))
                if inst is not None:
                    return self.inst_call(call, inst, method)
            # unknown receiver: a call only a queryset has is counted so the gap is measurable
            if recv is None and (method in DISTINCT or (method in ("filter", "exclude", "get") and any(
                    k.arg and "__" in k.arg for k in call.keywords))):
                if id(call) not in dj.counted_nodes:
                    dj.counted_nodes.add(id(call))
                    if not _inner_counted(fn.value, dj.counted_nodes):
                        dj.stats.seen += 1
                        dj.stats.miss("receiver type unknown (no model could be attached to the variable)", f"{self.mod.rel}:{call.lineno}")
                self.args_use(call)
                return UNK
            self.args_use(call, "passed to " + method + "()")
            return None
        if isinstance(fn, ast.Name):
            name = fn.id
            v = self.env.get(name)
            if isinstance(v, ModelRef) or (v is None and name not in self.env and dj.model_ref(self.mod, name) is not None):
                ref = v if isinstance(v, ModelRef) else dj.model_ref(self.mod, name)
                self.args_use(call)
                return Inst(ref.model, new=True, per_iter=self.loop)
            if name in ("get_object_or_404", "get_list_or_404", "aget_object_or_404", "aget_list_or_404"):
                return self.shortcut(call, name)
            if name == "Q":
                return self._q(call)
            if name in EXPR_NAMES:
                return self._x(call)
            if name == "Prefetch":
                return self.prefetch_obj(call)
            if name == "get_user_model" and dj.index.auth_user is not None:
                return ModelRef(dj.index.auth_user)
            if name == "super":
                return SuperV(self.self_val)
            if name in CONSUMERS and call.args:
                first = self.ev(call.args[0])
                elem = None
                if isinstance(first, QS):
                    self.emit_select(call.args[0], first, share=first)
                    elem = None if first.has("values") else Inst(first.model, origin=first, conf=first.conf)
                elif isinstance(first, Seq):
                    elem = first.elem
                for a in call.args[1:]:
                    self.use(a)
                for k in call.keywords:
                    self.use(k.value)
                if name == "enumerate":
                    return Seq(TupleV([None, elem]))
                return Seq(elem) if elem is not None else None
            if name in ("cast",) and len(call.args) == 2:
                v2 = self.ev(call.args[1])
                return v2 if v2 is not None else self.ann_value(call.args[0])
            if name in ("isinstance", "hasattr", "getattr", "id", "type", "repr", "str", "print") and call.args:
                first = self.ev(call.args[0])
                for a in call.args[1:]:
                    self.use(a)
                if name in ("str", "repr", "print"):
                    self.consume(call.args[0], first)
                if name == "getattr" and isinstance(first, Inst) and len(call.args) >= 2 and str_const(call.args[1]):
                    fake = ast.Attribute(value=call.args[0], attr=str_const(call.args[1]), ctx=ast.Load())
                    ast.copy_location(fake, call)
                    return self.inst_attr(fake, first)
                return None
            if name == "next" and call.args:
                first = self.ev(call.args[0])
                return first.elem if isinstance(first, Seq) else None
            if name not in self.env:
                got = dj.project.resolve(self.mod, name)
                if got is not None and got[0] == "func":
                    return self.call_function(call, got[1], None, got[2])
            self.args_use(call, "" if hasattr(builtins, name) else f"passed to {name}()")
            return None
        self.use(fn)
        self.args_use(call)
        return None

    def _held(self, build, node):
        """Build a predicate or expression function, keeping apart the querysets it embeds (subqueries)."""
        saved, self._absorbed = self._absorbed, frozenset()
        try:
            fn = build(node)
            for r in self._absorbed:
                self.dj.root_reason.setdefault(r, "used as a subquery of a queryset that was not seen to run in the function")
            return fn, self._absorbed
        finally:
            self._absorbed = saved

    def _q(self, node: ast.AST) -> QObj:
        fn, roots = self._held(self.pfn, node)
        return QObj(fn, src(node), roots)

    def _x(self, node: ast.AST) -> XV:
        fn, roots = self._held(self.xfn, node)
        return XV(fn, roots)

    def _took(self, v):
        """A held Q object or expression is used: the querysets it embeds go with the user."""
        self._absorbed = self._absorbed | v.roots
        return v.fn

    def shortcut(self, call: ast.Call, name: str):
        if not call.args:
            return None
        first = self.ev(call.args[0])
        qs = first.base if isinstance(first, Mgr) else first
        if isinstance(first, ModelRef):
            qs = self.manager(call.args[0], first.model, first.model.managers.get("_default_manager") or Manager("objects"), first.conf).base
        if not isinstance(qs, QS):
            for a in call.args[1:]:
                self.use(a)
            return None
        fake = ast.Call(func=call.func, args=call.args[1:], keywords=call.keywords)
        ast.copy_location(fake, call)
        qs = self.filter_op(qs, fake, False)
        if "list" in name:
            self.emit_select(call, qs)
            return Seq(Inst(qs.model, origin=qs))
        return self.terminal(call, qs, "get", fake, filtered=True)

    def prefetch_obj(self, call: ast.Call):
        path = str_const(call.args[0]) if call.args else str_const(kwarg(call, "lookup"))
        qn = kwarg(call, "queryset") or (call.args[1] if len(call.args) > 1 else None)
        qs = self.ev(qn) if qn is not None else None
        if isinstance(qs, Mgr):
            qs = qs.base
        to_attr = str_const(kwarg(call, "to_attr")) or (str_const(call.args[2]) if len(call.args) > 2 else None)
        return PrefetchV(path, qs if isinstance(qs, QS) else None, to_attr)

    # ---- helper functions ----------------------------------------------------------------------------------------
    def call_function(self, call: ast.Call, mod: Mod, cls: Cls | None, fn_def, self_val=None, capture: list | None = None):
        pos = [self.ev(a) for a in call.args]
        kws = {k.arg: self.ev(k.value) for k in call.keywords if k.arg}
        if self.emit and self.loop and cls is None and SETTINGS["orm_lazy_loads"]:
            self.note_row_call(call, mod, fn_def, pos, kws)
        for k in call.keywords:
            if not k.arg:
                self.use(k.value)
        typed = any(isinstance(v, (QS, Inst, ModelRef, Seq, QObj, Mgr)) for v in pos + list(kws.values()))
        got = self.call_def(cls, fn_def, self_val, mod, pos, kws, capture, call if capture is not None else None)
        # a queryset passed to a helper that hands a queryset back is refined there, not run here
        absorbed = isinstance(got, QS)
        for node, v in list(zip(call.args, pos)) + [(k.value, kws.get(k.arg)) for k in call.keywords if k.arg]:
            if isinstance(v, QS):
                if absorbed and (v.roots <= got.roots or not v.roots):
                    continue
                self.consume(node, v, f"passed to {fn_def.name}()")
        if got is None and fn_def.returns is not None:
            w = Walker(self.dj, mod, cls, "", emit=False, depth=self.depth + 1)
            got = w.ann_value(fn_def.returns)
            if isinstance(got, Inst):
                got.per_iter = self.loop
        _ = typed
        return got

    def note_row_call(self, call: ast.Call, mod: Mod, fn_def, pos: list, kws: dict) -> None:
        """Remember a call that hands a module-level function the row of this function's loop itself (not an object
        reached from it). One call is followed: the function's own calls are not."""
        params = list(fn_def.args.posonlyargs) + list(fn_def.args.args)
        names = [a.arg for a in params] + [a.arg for a in fn_def.args.kwonlyargs]
        pairs = [(params[i].arg, v) for i, v in enumerate(pos) if i < len(params)] + [(k, v) for k, v in kws.items() if k in names]
        for name, v in pairs:
            if not isinstance(v, Inst) or v.new or v.path or v.per_call or not (v.per_iter and self.loop >= v.per_iter):
                continue
            got = self.dj.row_calls.setdefault(id(fn_def), (mod, fn_def, {}))[2]
            model, calls = got.setdefault(name, (v.model, []))
            origin = v.origin
            if origin is not None and origin.lazy is not None:      # read through a parent row's related manager
                origin = (origin.lazy[0], origin.lazy[1])
            calls.append((origin if model is v.model else False, f"{self.mod.rel}:{call.lineno}"))

    def call_def(self, cls: Cls | None, fn_def, self_val, mod: Mod | None, pos: list, kws: dict, capture: list | None = None,
                 fwd_call: ast.Call | None = None):
        """Evaluate a function of the project for the value it returns (no sites are emitted for its body here: it is
        walked on its own)."""
        dj = self.dj
        mod = mod or (cls.mod if cls is not None else self.mod)
        if self.depth >= SETTINGS["orm_helper_depth"] or id(fn_def) in dj._stack:
            return None
        # the result depends on the function and on what kind of value each argument is, so it is read once per
        # such signature; querysets and Q objects passed in carry state of their own and are never shared
        sigs = [_sig(self_val)] + [_sig(v) for v in pos] + [_sig(v) for _, v in sorted(kws.items())]
        key = None
        if capture is None and False not in sigs:
            key = (id(fn_def), tuple(sigs), tuple(sorted(kws)))
            if key in dj._helper_cache:
                got = dj._helper_cache[key]
                if isinstance(got, Inst):
                    return Inst(got.model, origin=got.origin, path=got.path, per_iter=self.loop, conf=got.conf, new=got.new)
                return got.with_() if isinstance(got, QS) else got
        if isinstance(self_val, Inst):
            self_val = Inst(self_val.model, conf=self_val.conf, name="self")
        params = list(fn_def.args.posonlyargs) + list(fn_def.args.args)
        decos = {(dotted(d) or dotted(getattr(d, "func", None)) or "").split(".")[-1] for d in fn_def.decorator_list}
        is_method = cls is not None and "staticmethod" not in decos and cls.methods.get(fn_def.name) is fn_def
        names = [a.arg for a in (params[1:] if is_method and params else params)]
        preset = {}
        for i, v in enumerate(pos):
            if i < len(names) and v is not None:
                preset[names[i]] = _as_param(v, names[i])
        for k, v in kws.items():
            if v is not None:
                preset[k] = _as_param(v, k)
        dj._stack.append(id(fn_def))
        try:
            w = Walker(dj, mod, cls, "", func=fn_def, emit=False, depth=self.depth + 1, self_val=self_val, preset=preset)
            w.loop = 0
            w.captured = capture
            if fwd_call is not None and (fn_def.args.vararg or fn_def.args.kwarg):
                # `def filter(self, *args, **kwargs): ... return super().filter(*args, **kwargs)`: what the caller
                # passed is what gets forwarded
                w.fwd = (fn_def.args.vararg.arg if fn_def.args.vararg else None, fn_def.args.kwarg.arg if fn_def.args.kwarg else None,
                         [a for a in fwd_call.args[len(names):] if not isinstance(a, ast.Starred)],
                         [k for k in fwd_call.keywords if k.arg and k.arg not in names], self)
            try:
                w.run(fn_def.body)
            except RecursionError:
                return None
            got = _combine_returns(w.returns)
        finally:
            dj._stack.pop()
        if isinstance(got, Inst):
            got = Inst(got.model, origin=got.origin, path=got.path, per_iter=self.loop, conf=got.conf, new=got.new)
        if key is not None:
            dj._helper_cache[key] = got
            return got.with_() if isinstance(got, QS) else got
        return got

    def super_call(self, call: ast.Call, method: str):
        sv = self.self_val
        if isinstance(sv, Mgr) and method == "get_queryset":
            return QS(sv.model, sv.base.ops if not sv.plain else (), sv.base.roots, sv.base.conf, qcls=sv.base.qcls)
        if isinstance(sv, Mgr):
            return self.qs_call(call, sv.base, method, builtin_only=True)
        if isinstance(sv, QS):
            return self.qs_call(call, sv, method, builtin_only=True)
        if isinstance(sv, Inst) and method in INSTANCE_SQL:
            # `super().save(*args, **kwargs)` in a model's own save(): Django's save, delete or refresh of this row
            plain = ast.Call(func=call.func, args=[a for a in call.args if not isinstance(a, ast.Starred)], keywords=call.keywords)
            ast.copy_location(plain, call)
            got = self.inst_call(plain, sv, method)
            return got
        if isinstance(sv, SelfV) and self.cls is not None:
            # the parent's method when it is the project's, else the framework's default
            mro = self.dj.project.mro(sv.cls)
            here = False
            for c in mro:
                if c is self.cls:
                    here = True
                    continue
                if here and method in c.methods:
                    pos = [self.ev(a) for a in call.args]
                    return self.call_def(c, c.methods[method], sv, c.mod, pos, {})
            return self.framework_method(call, sv, method)
        if isinstance(sv, QS):
            return self.qs_call(call, sv, method) if method in QS_PASS else None
        self.args_use(call)
        return None

    def self_call(self, call: ast.Call, sv: SelfV, method: str):
        found = self.dj.project.find_method(sv.cls, method)
        if found is not None:
            return self.call_function(call, found[0].mod, found[0], found[1], sv)
        return self.framework_method(call, sv, method)

    def framework_method(self, call: ast.Call, sv: SelfV, method: str):
        """What Django / DRF generic views do when the class does not override the method."""
        if method == "get_queryset":
            self.args_use(call)
            return self.class_queryset(sv)
        if method == "filter_queryset" and call.args:
            v = self.ev(call.args[0])
            if isinstance(v, QS):
                return v.add(Op("mark", "filters of the view's filter backends"), conf=MEDIUM)
            return v
        if method == "get_object":
            self.args_use(call)
            found = self.dj.project.find_method(sv.cls, "get_queryset")
            qs = self.call_def(found[0], found[1], sv, found[0].mod, [], {}) if found else self.class_queryset(sv)
            if isinstance(qs, Mgr):
                qs = qs.base
            if isinstance(qs, QS) and qs.model.pk is not None:
                fn = lambda b: f"{b.pk_sql()} = " + marker("lookup value from the URL")
                one = qs.add(Op("where", (fn, False, "pk")), conf=MEDIUM, note="get_object(): the view's queryset narrowed to the URL's lookup field")
                b, notes, conf = self.compile(one)
                self.site(call, one, b.select(limit="21", order=False), "get", conf, notes)
                return Inst(qs.model, origin=qs, per_iter=self.loop, conf=MEDIUM)
            return None
        if method == "paginate_queryset" and call.args:
            v = self.ev(call.args[0])
            if isinstance(v, QS):
                paged = v.add(Op("slice", (marker("page offset"), marker("page offset + page size"))),
                              note="paginate_queryset(): the page is fetched with LIMIT/OFFSET (a COUNT of the same queryset runs first)")
                self.emit_select(call, paged)
                b, notes, conf = self.compile(v)
                self.site(call, v, b.count(), "count", conf, notes + ["paginate_queryset(): the paginator's count"])
                return Seq(Inst(v.model, origin=v))
            return None
        self.args_use(call, f"passed to {method}()")
        return None

    def model_call(self, call: ast.Call, ref: ModelRef, method: str):
        m = ref.model
        if m.cls is not None:
            found = self.dj.project.find_method(m.cls, method)
            if found is not None:
                return self.call_function(call, found[0].mod, found[0], found[1], ref)
        self.args_use(call)
        return None

    # ---- instances -----------------------------------------------------------------------------------------------
    def inst_call(self, call: ast.Call, inst: Inst, method: str):
        m = inst.model
        who = unmark(inst.name or m.name.lower())
        if method in ("save", "asave") and m.pk is not None and m.table:
            self.args_use(call)
            fields = kwarg(call, "update_fields")
            ok, names = const(fields)
            cols = None
            if fields is not None and ok and isinstance(names, list):
                cols = [m.field_by_attname(n).column for n in names if isinstance(n, str) and m.field_by_attname(n) is not None
                        and m.field_by_attname(n).kind != "m2m"]
            if inst.new and fields is None:
                for sql in self.insert_sql(m, None, who):
                    self.raw_site(call, m, sql, "insert", max(inst.conf, HIGH), ["save() of an object created in this function"])
                return None
            own = [f.column for f in m.columns() if not f.pk]
            computed = fields is not None and cols is None and not (isinstance(fields, ast.Constant) and fields.value is None)
            cols = cols if cols is not None else own
            if not cols:
                return None
            if computed:
                sets = marker(f"each column in {src(fields)}") + " = " + marker("its value")
                notes = ["save(update_fields=...) with a computed list: the columns set are a run-time part"]
            else:
                sets = ", ".join(f"{c} = " + marker(f"{who}.{c}") for c in cols)
                notes = [] if fields is not None else ["save(): Django sends this UPDATE, and an INSERT instead when the row does not exist yet"]
            sql = f"UPDATE {m.table} SET {sets} WHERE {m.table}.{m.pk.column} = " + marker(f"{who}.pk")
            self.raw_site(call, m, sql, "update", max(inst.conf, MEDIUM if fields is None or computed else inst.conf), notes)
            return None
        if method in ("delete", "adelete") and m.pk is not None and m.table and not call.args:
            sql = f"DELETE FROM {m.table} WHERE {m.table}.{m.pk.column} IN (" + marker(f"{who}.pk") + ")"
            self.raw_site(call, m, sql, "delete", max(inst.conf, MEDIUM),
                          ["delete() of one object: related rows are collected and deleted first when the model has cascades"])
            return None
        if method in ("refresh_from_db", "arefresh_from_db") and m.pk is not None and m.table:
            b = Build(m)
            ok, names = const(kwarg(call, "fields") or (call.args[1] if len(call.args) > 1 else None))
            cols = None
            if ok and isinstance(names, list):
                cols = [f"{b.root}.{m.field_by_attname(n).column}" for n in names if isinstance(n, str) and m.field_by_attname(n) is not None]
            sql = b.select(cols=cols or None, extra_where=[f"{b.pk_sql()} = " + marker(f"{who}.pk")], limit="21", order=False)
            self.raw_site(call, m, sql, "get", max(inst.conf, HIGH), ["refresh_from_db()"])
            return None
        if m.cls is not None:
            found = self.dj.project.find_method(m.cls, method)
            if found is not None:
                return self.call_function(call, found[0].mod, found[0], found[1], inst)
        self.args_use(call)
        return None

    def insert_sql(self, m: Model, given: dict | None, who: str = "") -> list[str]:
        """INSERT statements for one new object: the parent tables of multi-table inheritance first."""
        out = []
        chain = []
        cur = m
        while cur is not None:
            chain.append(cur)
            cur = cur.parents[0] if cur.parents and not cur.proxy else (cur.parents[0] if cur.proxy and cur.parents else None)
        seen_tables = set()
        for model in reversed(chain):
            if model.table in seen_tables or not model.table:
                continue
            seen_tables.add(model.table)
            cols, vals = [], []
            for f in model.columns():
                if f.pk and (f.type_name in ("AutoField", "BigAutoField", "SmallAutoField", "") or f.type_name.endswith("AutoField")) \
                        and not (given and (f.name in given or "pk" in given or f.column in given)):
                    continue
                cols.append(f.column)
                v = None
                if given is not None:
                    v = given.get(f.name) or given.get(f.column) or (given.get("pk") if f.pk else None)
                if v is None:
                    v = marker(f"{who}.{f.column}") if who else marker("default")
                vals.append(v)
            if cols:
                out.append(f"INSERT INTO {model.table} ({', '.join(cols)}) VALUES ({', '.join(vals)})")
        return out

    # ---- managers and querysets --------------------------------------------------------------------------------
    def mgr_call(self, call: ast.Call, mgr: Mgr, method: str):
        p = self.dj.project
        # the related manager's own methods
        if mgr.base.lazy is not None and method in ("add", "remove", "clear", "set", "aadd", "aremove", "aclear", "aset"):
            self.args_use(call)
            inst, attr = mgr.base.lazy[0], mgr.base.lazy[1]
            args = ", ".join(src(a) for a in call.args)
            for sql, op, note in related_write(inst.model, attr, method, unmark(inst.name or inst.model.name.lower()), args):
                self.raw_site(call, mgr.model, sql, op, max(inst.conf, MEDIUM), [f"{attr}.{method}()"] + ([note] if note else []))
            return None
        if method == "model":
            self.args_use(call)
            return Inst(mgr.model, new=True, per_iter=self.loop)
        if method == "get_current" and mgr.model.builtin and mgr.model.table == "django_site" and not call.args:
            # django.contrib.sites: the SITE_ID row (or the request's domain), cached in the process after the first read
            b = Build(mgr.model)
            self.raw_site(call, mgr.model, b.select(extra_where=[f"{b.pk_sql()} = " + marker("settings.SITE_ID")], limit="21", order=False),
                          "get", MEDIUM, ["Site.objects.get_current(): read once, then served from Django's site cache"])
            return Inst(mgr.model, conf=MEDIUM, name="site")
        if mgr.mgr is not None and mgr.mgr.cls is not None and method != "get_queryset":
            found = p.find_method(mgr.mgr.cls, method)
            if found is not None:
                cap: list = []
                got = self.call_function(call, found[0].mod, found[0], found[1], Mgr(mgr.model, mgr.mgr, mgr.base, plain=mgr.plain), cap)
                builtin = method in TERMINALS or method in QS_PASS or (method[:1] == "a" and method[1:] in TERMINALS)
                if cap or (not builtin) or (isinstance(got, QS) and method in QS_PASS):
                    self._replay(call, cap, method)
                    if got is None and not cap:
                        self._drop(mgr.base, "custom manager method whose result could not be followed")
                    return got
        return self.qs_call(call, mgr.base, method, from_manager=True)

    def _replay(self, call: ast.Call, captured: list, method: str) -> None:
        """Statements a custom manager/queryset method sends are reported where it is called, with the caller's
        queryset in place of the method's `self`."""
        for qs, model, sql, operation, conf, notes, conditional in captured:
            note = f"sent inside {method}()"
            if conditional:
                note += ", on one of its branches or in a loop there"
                conf = max(conf, MEDIUM)
            if qs is not None:
                self.site(call, qs, sql, operation, conf, list(notes) + [note])
            else:
                self.raw_site(call, model, sql, operation, conf, list(notes) + [note])

    def custom_qs_method(self, qs: QS, method: str):
        p = self.dj.project
        classes = [qs.qcls] if qs.qcls is not None else []
        for mg in qs.model.managers.values():
            if mg.qs_cls is not None and mg.qs_cls not in classes:
                classes.append(mg.qs_cls)
        for c in classes:
            found = p.find_method(c, method)
            if found is not None:
                return found
        return None

    def qs_call(self, call: ast.Call, qs: QS, method: str, from_manager: bool = False, builtin_only: bool = False):
        saved, self._absorbed = self._absorbed, frozenset()
        try:
            got = self._qs_call(call, qs, method, builtin_only)
            if isinstance(got, QS) and self._absorbed:
                for r in self._absorbed:
                    self.dj.root_reason.setdefault(r, "used as a subquery of a queryset that was not seen to run in the function")
                st = got.state
                got = got.with_(roots=self._absorbed)
                got.state = st
            return got
        finally:
            self._absorbed = saved

    def _qs_call(self, call: ast.Call, qs: QS, method: str, builtin_only: bool = False):
        name = method
        if name.startswith("a") and name[1:] in TERMINALS and name not in ("all", "aggregate", "alias", "annotate"):
            name = name[1:]
        if method == "model":
            self.args_use(call)
            return Inst(qs.model, new=True, per_iter=self.loop)
        found = self.custom_qs_method(qs, method) if not builtin_only else None
        if found is not None:
            cap: list = []
            got = self.call_function(call, found[0].mod, found[0], found[1], qs, cap)
            builtin = name in TERMINALS or name in QS_PASS
            if cap or (not builtin) or (isinstance(got, QS) and name in QS_PASS):
                self._replay(call, cap, method)
                if got is None and not cap:
                    self._drop(qs, "custom queryset method whose result could not be followed")
                return got
        if name == "_raw_delete":
            fake = ast.Call(func=call.func, args=[], keywords=[])
            ast.copy_location(fake, call)
            return self.terminal(call, qs, "delete", fake)
        if name in TERMINALS:
            return self.terminal(call, qs, name, call)
        if name == "raw":
            self.args_use(call)
            for r in qs.roots:
                self.dj.root_reason.setdefault(r, "raw SQL (`.raw()`): reported by the SQL-string extractor, not as an ORM site")
            return None
        if name not in QS_PASS:
            self.args_use(call)
            for r in qs.roots:
                self.dj.root_reason.setdefault(r, "method is not a queryset method we know and is not defined on the model's manager or queryset")
            return None
        if name in ("all", "_clone", "_chain", "using", "db_manager", "get_queryset", "nocache", "no_cache", "cache", "with_tree_fields"):
            self.args_use(call)
            return qs.with_()
        if name in ("filter", "exclude", "complex_filter"):
            return self.filter_op(qs, call, name == "exclude")
        if name == "order_by" or name == "order_siblings_by":
            fns = [self.order_fn(a) for a in call.args]
            return qs.add(Op("order", fns, line=call.lineno))
        if name == "distinct":
            return qs.add(Op("distinct", [s for s in (str_const(a) for a in call.args) if s]))
        if name in ("values", "values_list"):
            fields = []
            for a in call.args:
                s = str_const(a)
                if s is not None:
                    fields.append((None, self.path_fn(s), s))
                elif isinstance(a, ast.Starred):
                    fields.append((None, (lambda b, t=src(a): marker(t)), None))
                else:
                    fields.append((None, self.xfn(a), None))
            for k in call.keywords:
                if k.arg in ("flat", "named") and name == "values_list":
                    continue
                if k.arg is None:
                    fields.append((None, (lambda b, t="**" + src(k.value): marker(t)), None))
                else:
                    fields.append((k.arg, self.xfn(k.value), None))
            ok, flat = const(kwarg(call, "flat"))
            return qs.add(Op("values", (fields, bool(ok and flat))))
        if name in ("only", "defer"):
            names = [str_const(a) for a in call.args]
            if any(n is None for n in names):
                self.args_use(call)
                return qs.with_(conf=MEDIUM, note=f"{name}() with computed field names: all columns shown")
            return qs.add(Op(name, names))
        if name == "select_related":
            names = [str_const(a) for a in call.args]
            if call.args and all(isinstance(a, ast.Constant) and a.value is None for a in call.args):
                return qs.add(Op("sr", []))
            if any(n is None for n in names):
                self.args_use(call)
                return qs.add(Op("sr", [n for n in names if n]), conf=MEDIUM, note="select_related() with computed names: only the literal ones are joined")
            if not names:
                return qs.add(Op("sr", None), conf=MEDIUM, note="select_related() without arguments: the model's non-null foreign keys are joined (first level shown)")
            return qs.add(Op("sr", names))
        if name == "prefetch_related":
            specs = []
            note = ""
            for a in call.args:
                s = str_const(a)
                if s is not None:
                    specs.append(PrefetchV(s, None, None))
                    continue
                v = self.ev(a)
                if isinstance(v, PrefetchV) and v.path:
                    specs.append(v)
                else:
                    note = "prefetch_related() with computed lookups: those statements are not shown"
            return qs.add(Op("pf", specs), conf=MEDIUM if note else None, note=note)
        if name in ("annotate", "alias"):
            names = []
            for a in call.args:
                nm = _default_alias(a)
                names.append((nm or src(a), self.xfn(a)))
            conf = None
            note = ""
            for k in call.keywords:
                if k.arg is None:
                    conf, note = MEDIUM, "annotate(**computed): those expressions are not shown"
                    self.use(k.value)
                    continue
                names.append((k.arg, self.xfn(k.value)))
            return qs.add(Op("annot", (names, name == "annotate")), conf=conf, note=note)
        if name == "reverse":
            return qs.add(Op("reverse"))
        if name == "none":
            return qs.add(Op("none"))
        if name == "select_for_update":
            ok, nowait = const(kwarg(call, "nowait"))
            ok2, skip = const(kwarg(call, "skip_locked"))
            return qs.add(Op("lock", " FOR UPDATE" + (" NOWAIT" if ok and nowait else "") + (" SKIP LOCKED" if ok2 and skip else "")))
        if name in ("iterator", "aiterator"):
            self.args_use(call)
            self.emit_select(call, qs, share=qs)
            return Seq(None if qs.has("values") else Inst(qs.model, origin=qs, conf=qs.conf))
        if name in ("union", "intersection", "difference"):
            roots = frozenset()
            for a in call.args:
                v = self.ev(a)
                if isinstance(v, QS):
                    roots |= v.roots
            return qs.add(Op("mark", f"{name} with {', '.join(src(a) for a in call.args)}"), conf=MEDIUM, roots=roots,
                          note=f"{name}(): the other querysets are not shown")
        if name == "extra":
            self.args_use(call)
            return qs.add(Op("mark", "extra(" + ", ".join(k.arg or "**" for k in call.keywords) + ")"), conf=MEDIUM,
                          note="extra(): raw SQL fragments are shown as a run-time part")
        if name in ("dates", "datetimes") and call.args:
            path, kind = str_const(call.args[0]), (str_const(call.args[1]) if len(call.args) > 1 else None) or str_const(kwarg(call, "kind"))
            if path and kind:
                fn = lambda b, path=path, kind=kind: f"DATE_TRUNC('{kind}', {b.resolve(path, left=True).sql})"
                out = qs.add(Op("values", ([("datefield", fn, None)], True))).add(Op("distinct", []))
                return out.add(Op("order", [lambda b: "datefield ASC"]))
            return None
        self.args_use(call)
        return qs.with_(conf=MEDIUM)

    def filter_op(self, qs: QS, call: ast.Call, negate: bool) -> QS:
        fns = []
        labels = []
        roots = frozenset()
        fwd = self.fwd
        for a in call.args:
            if isinstance(a, ast.Starred):
                if fwd is not None and isinstance(a.value, ast.Name) and a.value.id == fwd[0]:
                    for node in fwd[2]:
                        fns.append(fwd[4].pfn(node))
                        labels.append(src(node))
                    self._absorbed = self._absorbed | fwd[4]._absorbed
                    fwd[4]._absorbed = frozenset()
                    continue
                fns.append(lambda b, t=src(a): marker(t))
            else:
                fns.append(self.pfn(a))
            labels.append(src(a))
        for k in call.keywords:
            if k.arg is None:
                if fwd is not None and isinstance(k.value, ast.Name) and k.value.id == fwd[1]:
                    for kk in fwd[3]:
                        fns.append(fwd[4].kwfn(kk.arg, kk.value))
                        labels.append(kk.arg + "=" + src(kk.value))
                    self._absorbed = self._absorbed | fwd[4]._absorbed
                    fwd[4]._absorbed = frozenset()
                    continue
                fns.append(lambda b, t="**" + src(k.value): marker(t))
                self.use(k.value)
            else:
                fns.append(self.kwfn(k.arg, k.value))
            labels.append((k.arg or "**") + "=" + src(k.value))
        if not fns:
            return qs.with_()
        fn = _combine(fns, " AND ")
        roots = self._absorbed
        self._absorbed = frozenset()
        for r in roots:
            self.dj.root_reason.setdefault(r, "used as a subquery of a queryset that was not seen to run in the function")
        return qs.add(Op("where", (fn, negate, ", ".join(labels)), line=call.lineno), roots=roots)

    _absorbed: frozenset = frozenset()

    # ---- values, expressions, predicates -----------------------------------------------------------------------
    def path_fn(self, path: str):
        def fn(b: Build, path=path):
            return b.resolve(path, left=True).sql
        return fn

    def order_fn(self, node: ast.AST):
        s = str_const(node)
        if s is not None:
            if s == "?":
                return lambda b: "RANDOM()"
            desc = s.startswith("-")
            path = s.lstrip("-+")

            def fn(b: Build, path=path, desc=desc):
                try:
                    return b.resolve(path, left=True).sql + (" DESC" if desc else " ASC")
                except Unresolved:
                    b.unresolved.append("order_by " + path)
                    return marker(("-" if desc else "") + path)
            return fn
        # F("x").desc(nulls_last=True), Lower("name").asc()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("desc", "asc"):
            inner = self.xfn(node.func.value)
            suffix = " DESC" if node.func.attr == "desc" else " ASC"
            ok, nl = const(kwarg(node, "nulls_last"))
            ok2, nf = const(kwarg(node, "nulls_first"))
            suffix += " NULLS LAST" if ok and nl else (" NULLS FIRST" if ok2 and nf else "")
            return lambda b: _safe(inner, b, src(node)) + suffix
        if isinstance(node, ast.Starred) or isinstance(node, ast.Name) and not isinstance(self.env.get(node.id), XV):
            self.use(node.value if isinstance(node, ast.Starred) else node)
            return lambda b, t=src(node): marker(t)
        inner = self.xfn(node)
        return lambda b: _safe(inner, b, src(node)) + " ASC"

    def valfn(self, node: ast.AST):
        """A lookup's right-hand side as a function (build, lookup name) -> SQL."""
        ok, v = const(node)
        if ok:
            if isinstance(v, list):
                lits = [sql_literal(x) for x in v]
                if all(x is not None for x in lits):
                    def fn(b, op, lits=lits, node=node):
                        if op == "in":
                            return "(" + ", ".join(lits) + ")" if lits else "(NULL)"
                        if op == "range" and len(lits) == 2:
                            return f"{lits[0]} AND {lits[1]}"
                        return marker(src(node))
                    return fn
            else:
                s = sql_literal(v)
                if s is not None:
                    return lambda b, op, s=s: s
        if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 2:
            parts = [self.valfn(e) for e in node.elts]

            def fn2(b, op, parts=parts, node=node):
                if op == "range":
                    return f"{parts[0](b, 'exact')} AND {parts[1](b, 'exact')}"
                if op == "in":
                    return "(" + ", ".join(p(b, "exact") for p in parts) + ")"
                return marker(src(node))
            return fn2
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for e in node.elts:
                self.use(e)
            return lambda b, op, t=src(node): ("(" + marker(t) + ")") if op == "in" else marker(t)
        if isinstance(node, ast.Call):
            last = (dotted(node.func) or "").split(".")[-1]
            if last in EXPR_NAMES and last != "Q":
                x = self.xfn(node)
                return lambda b, op, x=x, node=node: _safe(x, b, src(node))
        if isinstance(node, (ast.Call, ast.Attribute, ast.Name, ast.Subscript, ast.Await, ast.BinOp)):
            if isinstance(node, ast.BinOp) and _has_expr(node):
                x = self.xfn(node)
                return lambda b, op, x=x, node=node: _safe(x, b, src(node))
            v = self.ev(node)
            if isinstance(v, Mgr):
                v = v.base
            if isinstance(v, QS):
                self._absorbed = self._absorbed | v.roots
                return lambda b, op, v=v: self.subquery(b, v)
            if isinstance(v, XV):
                fn0 = self._took(v)
                return lambda b, op, fn0=fn0, node=node: _safe(fn0, b, src(node))
        else:
            self.use(node)
        text = src(node)

        def fn3(b, op, text=text):
            if op == "range":
                return marker(text + "[0]") + " AND " + marker(text + "[1]")
            return marker(text)
        return fn3

    def subquery(self, b: Build, qs: QS, cols: list[str] | None = None) -> str:
        prefix = chr(ord(b._prefix[0]) + 1) if b._prefix else "U"
        sub = Build(qs.model, outer=b, prefix=prefix).apply(qs)
        if cols is None:
            cols = [sql for _, sql in sub.values][:1] if sub.values else [sub.pk_sql()]
        return "(" + sub.select(cols=cols, order=sub.hi is not None, lock=False) + ")"

    def kwfn(self, key: str, valnode: ast.AST):
        val = self.valfn(valnode)
        label = f"{key}={src(valnode)}"

        def fn(b: Build, key=key, val=val, label=label):
            try:
                return b.lookup(key, val)
            except Unresolved:
                b.unresolved.append(key)
                return marker(label)
        return fn

    def pfn(self, node: ast.AST):
        """A positional argument of filter(): Q objects and their combinations, as a function build -> SQL."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitOr, ast.BitAnd)):
            return _combine([self.pfn(node.left), self.pfn(node.right)], " OR " if isinstance(node.op, ast.BitOr) else " AND ")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            inner = self.pfn(node.operand)

            def neg(b: Build, inner=inner):
                was = b._ctx_left
                b._ctx_left = True
                try:
                    s = inner(b)
                finally:
                    b._ctx_left = was
                return f"NOT ({s})" if s else ""
            return neg
        if isinstance(node, ast.Call):
            last = (dotted(node.func) or "").split(".")[-1]
            if last == "Q":
                fns = [self.pfn(a) if not isinstance(a, ast.Starred) else (lambda b, t=src(a): marker(t)) for a in node.args]
                joiner = " AND "
                negated = False
                for k in node.keywords:
                    if k.arg == "_connector":
                        joiner = " OR " if "OR" in src(k.value) else " AND "
                    elif k.arg == "_negated":
                        negated = True
                    elif k.arg is None:
                        fns.append(lambda b, t="**" + src(k.value): marker(t))
                    else:
                        fns.append(self.kwfn(k.arg, k.value))
                fn = _combine(fns, joiner)
                return (lambda b, fn=fn: (f"NOT ({fn(b)})" if fn(b) else "")) if negated else fn
            if last in EXPR_NAMES:
                x = self.xfn(node)
                return lambda b, x=x, node=node: _safe(x, b, src(node))
        if isinstance(node, ast.Name):
            v = self.env.get(node.id)
            if isinstance(v, QObj):
                return self._took(v)
            if isinstance(v, XV):
                fn0 = self._took(v)
                return lambda b, fn0=fn0, node=node: _safe(fn0, b, src(node))
        else:
            v = self.ev(node)
            if isinstance(v, QObj):
                return self._took(v)
        return lambda b, t=src(node): marker(t)

    def xarg(self, node: ast.AST):
        """An argument of an aggregate or function: a string names a field."""
        s = str_const(node)
        if s is not None:
            if s == "*":
                return lambda b: "*"
            return self.path_fn(s)
        return self.xfn(node)

    def xfn(self, node: ast.AST):
        """A query expression (F, aggregates, functions, Subquery ...) as a function build -> SQL."""
        ok, v = const(node)
        if ok and not isinstance(v, list):
            s = sql_literal(v)
            if s is not None:
                return lambda b, s=s: s
        if isinstance(node, ast.Name):
            v = self.env.get(node.id)
            if isinstance(v, XV):
                return self._took(v)
            if isinstance(v, QObj):
                return self._took(v)
            if isinstance(v, QS):
                self._absorbed = self._absorbed | v.roots
                return lambda b, v=v: self.subquery(b, v)
            return lambda b, t=src(node): marker(t)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)) and _has_expr(node):
            l, r = self.xfn(node.left), self.xfn(node.right)
            sym = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%"}[type(node.op)]
            return lambda b: f"({l(b)} {sym} {r(b)})"
        if isinstance(node, (ast.BinOp, ast.UnaryOp)) and _is_q(node):
            return self.pfn(node)
        if not isinstance(node, ast.Call):
            v = self.ev(node) if isinstance(node, (ast.Attribute, ast.Subscript)) else None
            if isinstance(v, Mgr):
                v = v.base
            if isinstance(v, QS):
                self._absorbed = self._absorbed | v.roots
                return lambda b, v=v: self.subquery(b, v)
            return lambda b, t=src(node): marker(t)
        last = (dotted(node.func) or "").split(".")[-1]
        args = node.args
        if last == "F" and args:
            s = str_const(args[0])
            return self.path_fn(s) if s else (lambda b, t=src(node): marker(t))
        if last == "OuterRef" and args:
            s = str_const(args[0])

            def outer(b: Build, s=s, node=node):
                if s and b.outer is not None:
                    return b.outer.pk_sql() if s == "pk" else b.outer.resolve(s, left=True).sql
                return marker(src(node))
            return outer
        if last == "Value" and args:
            return self.xfn(args[0])
        if last in AGGREGATES:
            arg = self.xarg(args[0]) if args else (lambda b: "*")
            ok, distinct = const(kwarg(node, "distinct"))
            flt = self.pfn(kwarg(node, "filter")) if kwarg(node, "filter") is not None else None
            delim = self.xfn(kwarg(node, "delimiter") or args[1]) if last == "StringAgg" and (kwarg(node, "delimiter") is not None or len(args) > 1) else None

            def agg(b: Build, last=last, arg=arg, distinct=bool(ok and distinct), flt=flt, delim=delim):
                was = b._ctx_left
                b._ctx_left = True
                try:
                    inner = arg(b)
                    cond = flt(b) if flt is not None else ""
                finally:
                    b._ctx_left = was
                b.agg = True
                sql = f"{AGGREGATES[last]}({'DISTINCT ' if distinct else ''}{inner}{', ' + delim(b) if delim else ''})"
                return sql + (f" FILTER (WHERE {cond})" if cond else "")
            return agg
        if last in FUNCS:
            fns = [self.xarg(a) for a in args]
            return lambda b, last=last, fns=fns: f"{FUNCS[last]}({', '.join(f(b) for f in fns)})"
        if last == "Now":
            return lambda b: "CURRENT_TIMESTAMP"
        if last in TRUNCS and args:
            arg = self.xarg(args[0])
            return lambda b, last=last, arg=arg: f"DATE_TRUNC('{TRUNCS[last]}', {arg(b)})"
        if last == "Trunc" and len(args) >= 2 and str_const(args[1]):
            arg = self.xarg(args[0])
            return lambda b, arg=arg, kind=str_const(args[1]): f"DATE_TRUNC('{kind}', {arg(b)})"
        if last in EXTRACT_FUNCS and args:
            arg = self.xarg(args[0])
            return lambda b, last=last, arg=arg: f"EXTRACT({EXTRACT_FUNCS[last]} FROM {arg(b)})"
        if last == "Extract" and len(args) >= 2 and str_const(args[1]):
            arg = self.xarg(args[0])
            return lambda b, arg=arg, kind=str_const(args[1]).upper(): f"EXTRACT({kind} FROM {arg(b)})"
        if last == "Cast" and args:
            arg = self.xarg(args[0])
            of = kwarg(node, "output_field") or (args[1] if len(args) > 1 else None)
            tname = (dotted(of.func) if isinstance(of, ast.Call) else dotted(of) or "").split(".")[-1] if of is not None else ""
            sqlt = CAST_TYPES.get(tname)
            return (lambda b, arg=arg, sqlt=sqlt: f"CAST({arg(b)} AS {sqlt})") if sqlt else (lambda b, t=src(node): marker(t))
        if last == "ExpressionWrapper" and args:
            return self.xfn(args[0])
        if last in ("Subquery", "Exists") and args:
            v = self.ev(args[0])
            if isinstance(v, Mgr):
                v = v.base
            if isinstance(v, QS):
                self._absorbed = self._absorbed | v.roots
                if last == "Exists":
                    return lambda b, v=v: "EXISTS" + self.subquery(b, v, ["1 AS a"])
                return lambda b, v=v: self.subquery(b, v)
            return lambda b, t=src(node): marker(t)
        if last == "Case":
            whens = []
            for a in args:
                if isinstance(a, ast.Call) and (dotted(a.func) or "").split(".")[-1] == "When":
                    conds = [self.pfn(x) for x in a.args[:1]] + [self.kwfn(k.arg, k.value) for k in a.keywords if k.arg and k.arg != "then"]
                    then = kwarg(a, "then") or (a.args[1] if len(a.args) > 1 else None)
                    whens.append((_combine(conds, " AND "), self.xfn(then) if then is not None else (lambda b: "NULL")))
                else:
                    whens.append((lambda b, t=src(a): marker(t), lambda b: marker("then")))
            default = self.xfn(kwarg(node, "default")) if kwarg(node, "default") is not None else None

            def case(b: Build, whens=whens, default=default):
                body = " ".join(f"WHEN {c(b) or 'TRUE'} THEN {t(b)}" for c, t in whens)
                return f"CASE {body}{' ELSE ' + default(b) if default else ''} END"
            return case if whens else (lambda b, t=src(node): marker(t))
        if last == "Q":
            return self.pfn(node)
        if last == "RawSQL" and args:
            s = str_const(args[0])
            return (lambda b, s=s: f"({s})") if s and "%" not in s else (lambda b, t=src(node): marker(t))
        if last == "Func" and str_const(kwarg(node, "function")):
            fns = [self.xarg(a) for a in args]
            return lambda b, name=str_const(kwarg(node, "function")), fns=fns: f"{name}({', '.join(f(b) for f in fns)})"
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("desc", "asc"):
            return self.xfn(node.func.value)
        if last in EXPR_NAMES:          # an expression we do not write out (Window, a Func without a name ...)
            return lambda b, t=src(node): marker(t)
        v = self.ev(node)
        if isinstance(v, Mgr):
            v = v.base
        if isinstance(v, QS):
            self._absorbed = self._absorbed | v.roots
            return lambda b, v=v: self.subquery(b, v)
        if isinstance(v, XV):
            return self._took(v)
        return lambda b, t=src(node): marker(t)

    # ---- emission ------------------------------------------------------------------------------------------------
    def compile(self, qs: QS) -> tuple[Build, list[str], int]:
        b = Build(qs.model).apply(qs)
        notes = list(qs.notes)
        conf = qs.conf
        return b, notes, conf

    def _finish(self, b: Build, notes: list[str], conf: int) -> tuple[list[str], int]:
        if b.unresolved:
            conf = max(conf, MEDIUM)
            notes.append("not resolved against the model, shown as run-time parts: " + ", ".join(dict.fromkeys(b.unresolved)))
        if b.conditional:
            conf = max(conf, MEDIUM)
            notes.append("applied only on some run-time condition: " + ", ".join(dict.fromkeys(b.conditional)))
        return notes, conf

    def site(self, node: ast.AST, qs: QS, sql: str, operation: str, conf: int, notes: list[str], b: Build | None = None) -> None:
        dj = self.dj
        if any(o.kind == "none" and not o.optional for o in qs.ops):
            # none(): Django knows the result is empty and sends no statement
            if self.emit:
                for r in qs.roots:
                    dj.root_reason.setdefault(r, "none(): Django sends no statement for an empty queryset")
            return
        if not self.emit:
            if self.captured is not None:
                self.captured.append((qs, qs.model, sql, operation, conf, notes, self.cond > 0 or self.loop > 0))
            return
        for r in qs.roots | self._absorbed:
            dj.done_roots.add(r)
        in_loop = self.loop > 0 if self._in_loop is None else self._in_loop
        if qs.lazy is not None:
            inst, accessor, _ = qs.lazy
            if inst.per_iter and self.loop >= inst.per_iter:
                notes = notes + [f"related manager `{accessor}` read for each row of a loop: one query per row"]
            elif inst.row:
                notes = notes + [f"related manager `{accessor}` of the row a serializer or resolver handles: one query per row"]
        if not qs.roots and id(node) not in dj.counted_nodes:
            dj.counted_nodes.add(id(node))
            dj.stats.seen += 1
            dj.stats.translated += 1
        dj.out.emit(self.mod, node, self.symbol, sql, sink=qs.sink or _sink(node), in_loop=in_loop, model=qs.model.label,
                    operation=operation, confidence=CONF[conf], notes="; ".join(dict.fromkeys(notes)), engine=dj.engine)

    def raw_site(self, node: ast.AST, model: Model, sql: str, operation: str, conf: int, notes: list[str], *, in_loop: bool | None = None,
                 sink: str = "") -> None:
        dj = self.dj
        if not self.emit:
            if self.captured is not None and operation != "lazy_load":
                self.captured.append((None, model, sql, operation, conf, notes, self.cond > 0 or self.loop > 0))
            return
        if id(node) not in dj.counted_nodes:
            dj.counted_nodes.add(id(node))
            dj.stats.seen += 1
            dj.stats.translated += 1
        dj.out.emit(self.mod, node, self.symbol, sql, sink=sink or _sink(node), in_loop=self.loop > 0 if in_loop is None else in_loop,
                    model=model.label, operation=operation, confidence=CONF[conf], notes="; ".join(dict.fromkeys(notes)), engine=dj.engine)

    def _served(self, qs: QS) -> bool:
        """A related manager read with nothing added, on an instance whose queryset prefetched it: no query."""
        if qs.lazy is None:
            return False
        inst, accessor, base_len = qs.lazy
        if len(qs.ops) != base_len:
            return False
        return self._covered(inst, inst.path + (accessor,))

    def emit_select(self, node: ast.AST, qs: QS, share: QS | None = None) -> None:
        holder = share or qs
        if holder.state["emitted"] and self.emit:
            return
        if self.emit:
            holder.state["emitted"] = True
        if self._served(qs):
            if self.emit:
                self.dj.prefetch_served += 1
            return
        b, notes, conf = self.compile(qs)
        sql = b.select()
        notes, conf = self._finish(b, notes, conf)
        # a queryset object made outside the loop and read inside it is run once: Django keeps its rows on the object
        made = holder.state.get("loop")
        self._in_loop = None if made is None else made > 0
        try:
            self.site(node, qs, sql, "select", conf, notes)
            self.prefetch_sites(node, qs)
        finally:
            self._in_loop = None

    _in_loop = None

    def prefetch_sites(self, node: ast.AST, qs: QS) -> None:
        if not self.emit:
            return
        for op in qs.ops:
            if op.kind != "pf":
                continue
            for spec in op.data:
                self._prefetch_path(node, qs, spec, op.optional)

    def _prefetch_path(self, node: ast.AST, qs: QS, spec: PrefetchV, optional: bool) -> None:
        model = qs.model
        parts = spec.path.split("__")
        dj = self.dj
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            f = model.fields.get(part)
            rel = model.reverse.get(part) if f is None else None
            inner = spec.qs if last and spec.qs is not None else None
            target = None
            where = None
            if f is not None and f.kind in ("fk", "o2o") and f.target is not None and f.target.pk is not None:
                target = f.target
                where = lambda b, f=f, model=model, target=target: f"{b.pk_sql()} IN (" + marker(f"{model.table}.{f.column} of the rows above") + ")"
            elif f is not None and f.kind == "m2m" and f.target is not None and f.m2m_table and f.m2m_from and f.target.pk is not None:
                target = f.target
                where = (lambda b, f=f, model=model, target=target:
                         f"{b.join(('<m2m>',), f.m2m_table, b.pk_sql(), f.m2m_to, left=False)}.{f.m2m_from} IN ("
                         + marker(f"{model.table}.{model.pk.column if model.pk else 'id'} of the rows above") + ")")
            elif rel is not None and rel.kind in ("rev_fk", "rev_o2o") and rel.model.table:
                target = rel.model
                where = lambda b, rel=rel, model=model: f"{b.root}.{rel.field.column} IN (" + marker(
                    f"{model.table}.{model.pk.column if model.pk else 'id'} of the rows above") + ")"
            elif rel is not None and rel.kind == "rev_m2m" and rel.field.m2m_table and rel.field.m2m_from and rel.model.pk is not None:
                target = rel.model
                where = (lambda b, rel=rel, model=model:
                         f"{b.join(('<m2m>',), rel.field.m2m_table, b.pk_sql(), rel.field.m2m_from, left=False)}.{rel.field.m2m_to} IN ("
                         + marker(f"{model.table}.{model.pk.column if model.pk else 'id'} of the rows above") + ")")
            if target is None or not target.table:
                dj.stats.miss("prefetch_related lookup is not a relation we could resolve (generic relation, to_attr of another Prefetch, "
                              "or a property)", f"{self.mod.rel}:{node.lineno}")
                return
            base = inner if inner is not None and inner.model is target else QS(target)
            pq = QS(target, (Op("where", (where, False, part)),) + base.ops, conf=max(qs.conf, base.conf))
            b, notes, conf = self.compile(pq)
            sql = b.select()
            notes, conf = self._finish(b, notes, conf)
            notes = [f"prefetch_related('{spec.path}'): one IN query per relation, after the main query"] + notes
            if optional:
                notes.append("applied only on some run-time condition")
                conf = max(conf, MEDIUM)
            dj.out.emit(self.mod, node, self.symbol, sql, sink=qs.sink or _sink(node),
                        in_loop=self.loop > 0 if self._in_loop is None else self._in_loop, model=target.label,
                        operation="prefetch", confidence=CONF[conf], notes="; ".join(notes), engine=dj.engine)
            model = target

    def terminal(self, call: ast.Call, qs: QS, name: str, argcall: ast.Call, filtered: bool = False):
        m = qs.model
        if self._served(qs) and name in ("count", "exists"):
            if self.emit:
                self.dj.prefetch_served += 1
            self.args_use(argcall)
            return None
        one = Inst(m, origin=qs, per_iter=self.loop, conf=qs.conf)
        if name == "get":
            q = qs if filtered else self.filter_op(qs, argcall, False)
            b, notes, conf = self.compile(q)
            sql = b.select(limit="21" if b.hi is None else None, order=False)
            notes, conf = self._finish(b, notes, conf)
            self.site(call, q, sql, "get", conf, notes)
            self.prefetch_sites(call, q)
            return Inst(m, origin=q, per_iter=self.loop, conf=qs.conf)
        if name in ("first", "last"):
            self.args_use(argcall)
            b, notes, conf = self.compile(qs)
            sql = b.select(limit="1", force_pk=True, flip=name == "last")
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, name, conf, notes)
            self.prefetch_sites(call, qs)
            return one
        if name in ("earliest", "latest"):
            fields = [str_const(a) for a in argcall.args] or [str_const(kwarg(argcall, "field_name"))]
            q = qs
            if all(fields) and fields:
                q = qs.add(Op("order", [self.order_fn(ast.Constant(value=("-" if (name == "latest") != f.startswith("-") else "") + f.lstrip("-")))
                                        for f in fields]))
                b, notes, conf = self.compile(q)
            else:
                b, notes, conf = self.compile(q)
                notes.append(f"{name}(): ordered by the model's get_latest_by")
                conf = max(conf, MEDIUM)
            sql = b.select(limit="1")
            notes, conf = self._finish(b, notes, conf)
            self.site(call, q, sql, name, conf, notes)
            return one
        if name == "count":
            self.args_use(argcall)
            b, notes, conf = self.compile(qs)
            sql = b.count()
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, "count", conf, notes)
            return None
        if name in ("exists", "contains"):
            self.args_use(argcall)
            b, notes, conf = self.compile(qs)
            sql = b.exists()
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, "exists", conf, notes)
            return None
        if name == "explain":
            self.args_use(argcall)
            return None
        if name == "aggregate":
            names = [(_default_alias(a) or src(a), self.xfn(a)) for a in argcall.args]
            names += [(k.arg, self.xfn(k.value)) for k in argcall.keywords if k.arg]
            b, notes, conf = self.compile(qs)
            cols = []
            for alias, fn in names:
                cols.append(f"{_safe(fn, b, alias)} AS {alias}")
            if not cols:
                return None
            if b.needs_subquery:
                sql = f"SELECT {', '.join(cols)} FROM ({b.select(order=False, lock=False)}) subquery"
                notes.append("aggregate over a grouped, distinct or sliced queryset: Django wraps it in a subquery")
                conf = max(conf, MEDIUM)
            else:
                sql = "SELECT " + ", ".join(cols) + " FROM " + b._from(m.table, b.root) + b.joins_sql() + b.where_sql()
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, "aggregate", conf, notes)
            return None
        if name == "in_bulk":
            b, notes, conf = self.compile(qs)
            fname = str_const(kwarg(argcall, "field_name")) or "pk"
            f = m.pk if fname == "pk" else m.fields.get(fname)
            col = f"{b.root}.{f.column}" if f is not None else b.pk_sql()
            extra = [f"{col} IN (" + marker(src(argcall.args[0])) + ")"] if argcall.args else []
            self.args_use(argcall)
            sql = b.select(extra_where=extra, order=False)
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, "in_bulk", conf, notes)
            return None
        if name in ("create", "get_or_create", "update_or_create", "bulk_create"):
            return self.create_like(call, qs, name, argcall)
        if name == "bulk_update":
            ok, names = const(argcall.args[1] if len(argcall.args) > 1 else kwarg(argcall, "fields"))
            self.args_use(argcall)
            objs = src(argcall.args[0]) if argcall.args else "objs"
            if m.pk is None:
                return None
            pk = m.pk.column
            note = []
            if ok and isinstance(names, list):
                cols = [m.field_by_attname(n).column for n in names if isinstance(n, str) and m.field_by_attname(n) is not None]
                sets = ", ".join(f"{c} = CASE WHEN {m.table}.{pk} = " + marker("pk of each object") + " THEN " + marker(f"its {c}") + " END" for c in cols)
            else:
                fields_src = src(argcall.args[1]) if len(argcall.args) > 1 else "fields"
                sets = marker(f"each column in {fields_src}") + " = " + marker("CASE per object")
                note = ["bulk_update() with computed field names: the columns set are a run-time part"]
            sql = f"UPDATE {m.table} SET {sets} WHERE {m.table}.{pk} IN (" + marker(f"pks of {objs}") + ")"
            self.site(call, qs, sql, "bulk_update", max(qs.conf, MEDIUM if note else HIGH), list(qs.notes) + ["bulk_update(): one UPDATE per batch"] + note)
            return None
        if name == "update":
            b, notes, conf = self.compile(qs)
            sets = []
            for k in argcall.keywords:
                if k.arg is None:
                    sets.append(marker("**" + src(k.value)))
                    self.use(k.value)
                    continue
                f = m.field_by_attname(k.arg)
                if f is None or f.kind == "m2m":
                    b.unresolved.append(k.arg)
                    sets.append(marker(f"{k.arg} = {src(k.value)}"))
                    continue
                sets.append(f"{f.column} = {self.valfn(k.value)(b, 'exact')}")
            if not sets:
                return None
            sql = b.filtered_write(f"UPDATE {m.table} SET {', '.join(sets)}")
            notes, conf = self._finish(b, notes, conf)
            self.site(call, qs, sql, "update", conf, notes)
            return None
        if name == "delete":
            self.args_use(argcall)
            b, notes, conf = self.compile(qs)
            sql = b.filtered_write(f"DELETE FROM {m.table}")
            notes, conf = self._finish(b, notes, conf)
            notes.append("delete(): when the model has cascading relations or signals Django first selects the rows and deletes related rows too")
            self.site(call, qs, sql, "delete", max(conf, MEDIUM), notes)
            return None
        return None

    def _drop(self, qs: QS, why: str) -> None:
        for r in qs.roots:
            self.dj.root_reason.setdefault(r, why)

    def create_like(self, call: ast.Call, qs: QS, name: str, argcall: ast.Call):
        m = qs.model
        notes = list(qs.notes)
        if name == "bulk_create":
            self.args_use(argcall)
            objs = src(argcall.args[0]) if argcall.args else "objs"
            for sql in self.insert_sql(m, None)[-1:]:
                cols = sql[sql.index("("): sql.index(")") + 1]
                stmt = f"INSERT INTO {m.table} {cols} VALUES (" + marker(f"one row per object in {objs}") + ")"
                if kwarg(argcall, "update_conflicts") is not None or kwarg(argcall, "ignore_conflicts") is not None:
                    stmt += " ON CONFLICT " + marker("conflict handling")
                self.site(call, qs, stmt, "bulk_create", qs.conf, notes + ["bulk_create(): one INSERT per batch"])
            return None
        given: dict[str, str] = {}
        lookups = []
        dyn = False
        b0 = Build(m)
        for k in argcall.keywords:
            if k.arg is None:
                dyn = True
                self.use(k.value)
                continue
            if k.arg in ("defaults", "create_defaults"):
                if isinstance(k.value, ast.Dict):
                    for kk, vv in zip(k.value.keys, k.value.values):
                        s = str_const(kk)
                        if s:
                            given[s] = self.valfn(vv)(b0, "exact")
                        else:
                            dyn = True
                else:
                    dyn = True
                    self.use(k.value)
                continue
            if "__" not in k.arg:
                given[k.arg] = self.valfn(k.value)(b0, "exact")
            lookups.append(k)
        if dyn:
            notes.append("some values come from a computed mapping (**kwargs / defaults): shown as defaults")
        conf = max(qs.conf, MEDIUM if dyn else HIGH)
        inst = Inst(m, origin=None if name == "create" else qs, per_iter=self.loop, conf=qs.conf, new=False)
        if name == "create":
            for sql in self.insert_sql(m, given):
                self.site(call, qs, sql, "insert", conf, notes)
            return inst
        fake = ast.Call(func=argcall.func, args=argcall.args, keywords=lookups)
        ast.copy_location(fake, argcall)
        q = self.filter_op(qs, fake, False)
        b, n2, c2 = self.compile(q)
        sel = b.select(limit="21", order=False, lock=False) + (" FOR UPDATE" if name == "update_or_create" else "")
        n2, c2 = self._finish(b, n2, c2)
        self.site(call, q, sel, "get", max(c2, conf), n2 + [f"{name}(): the lookup"])
        for sql in self.insert_sql(m, given):
            self.site(call, qs, sql, "insert", conf, notes + [f"{name}(): runs only when no row matched"])
        if name == "update_or_create" and m.pk is not None:
            cols = [m.field_by_attname(k) for k in given if k not in {x.arg for x in lookups}]
            cols = [f.column for f in cols if f is not None and f.kind != "m2m"] or [f.column for f in m.columns() if not f.pk]
            sets = ", ".join(f"{c} = " + (given.get(c) or given.get(c[:-3] if c.endswith('_id') else c) or marker(c)) for c in cols)
            sql = f"UPDATE {m.table} SET {sets} WHERE {m.table}.{m.pk.column} = " + marker("pk of the row found")
            self.site(call, qs, sql, "update", conf, notes + ["update_or_create(): runs only when a row matched"])
        return TupleV([inst, None])


# ---- helpers ----------------------------------------------------------------------------------------------------
_COMBINED = Op("mark", "combined (| or &) with another queryset")


def _union(a: QS, b: QS, is_or: bool) -> QS:
    """`a | b` / `a & b` of two querysets of one model: one statement whose WHERE joins both filters. Written as the
    left side with the right side's filter as a run-time part; `none() | b` is just b."""
    if is_or and a.has("none") and a.model is b.model:
        return b.with_(conf=MEDIUM, roots=a.roots)
    if is_or and b.has("none"):
        return a.with_(conf=MEDIUM, roots=b.roots)
    if _COMBINED in a.ops:
        return a.with_(roots=b.roots)
    return a.add(_COMBINED, conf=MEDIUM, roots=b.roots)


def _combine(fns: list, joiner: str):
    def fn(b: Build, fns=fns, joiner=joiner):
        if joiner == " OR ":
            was = b._ctx_left
            b._ctx_left = True
            try:
                parts = [f(b) for f in fns]
            finally:
                b._ctx_left = was
        else:
            parts = [f(b) for f in fns]
        parts = [p for p in parts if p]
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        if joiner == " OR ":
            return "(" + " OR ".join(parts) + ")"
        return " AND ".join(f"({p})" if " OR " in p and not p.startswith("(") else p for p in parts)
    return fn


def _safe(fn, b: Build, label: str) -> str:
    try:
        return fn(b)
    except Unresolved:
        b.unresolved.append(label)
        return marker(label)


def _is_q(node: ast.AST) -> bool:
    """True when an expression is built from Q(...) calls with | & ~."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitOr, ast.BitAnd)):
        return _is_q(node.left) or _is_q(node.right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
        return _is_q(node.operand)
    return isinstance(node, ast.Call) and (dotted(node.func) or "").split(".")[-1] in ("Q", "Exists")


def _has_expr(node: ast.AST) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and (dotted(n.func) or "").split(".")[-1] in EXPR_NAMES:
            return True
    return False


def _default_alias(node: ast.AST) -> str | None:
    """Django's default alias of an aggregate passed positionally: `Count("x")` -> `x__count`."""
    if isinstance(node, ast.Call) and node.args:
        last = (dotted(node.func) or "").split(".")[-1]
        s = str_const(node.args[0])
        if last in AGGREGATES and s:
            return f"{s}__{last.lower()}"
    return None


def _alias_for(alias: str | None, path: str | None) -> str | None:
    return alias


def _plus_one(idx: str) -> str:
    return str(int(idx) + 1) if idx.isdigit() else marker(unmark(idx) + " + 1")


def _sink(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return src(node.func)
    return src(node)


def _inner_counted(node: ast.AST, counted: set) -> bool:
    while isinstance(node, (ast.Call, ast.Attribute, ast.Subscript)):
        if id(node) in counted:
            return True
        node = node.func if isinstance(node, ast.Call) else node.value
    return False


_REFINING = {"filter", "exclude", "annotate", "alias", "order_by", "select_related", "prefetch_related", "extra", "only", "defer",
             "distinct", "using", "complex_filter"}


def _refines(fn_def) -> bool:
    """True when a get_queryset() body calls something that changes the queryset (not just builds its class)."""
    for n in ast.walk(fn_def):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _REFINING:
            return True
    return False


def _sig(v):
    """What kind of value an argument is, for sharing a helper's result; False when the value carries its own state."""
    if v is None:
        return None
    if isinstance(v, Inst):
        return ("I", id(v.model))
    if isinstance(v, ModelRef):
        return ("M", id(v.model))
    if isinstance(v, SelfV):
        return ("C", id(v.cls))
    if isinstance(v, Seq) and isinstance(v.elem, Inst):
        return ("S", id(v.elem.model))
    if isinstance(v, (Seq, TupleV, SuperV, Unk)):
        return None
    return False


def _as_param(v, name: str):
    """An argument as the callee sees it: an instance is known there by the parameter's name."""
    if isinstance(v, Inst):
        return Inst(v.model, conf=v.conf, name=name, new=v.new)
    if isinstance(v, Seq) and isinstance(v.elem, Inst):
        return Seq(Inst(v.elem.model, conf=v.elem.conf))
    if isinstance(v, (Unk, SuperV)):
        return None
    return v


def _combine_returns(returns: list):
    vals = [v for v in returns if v is not None]
    if not vals:
        return None
    first = vals[0]
    if isinstance(first, Mgr):
        first = first.base
    if isinstance(first, QS):
        out = first
        for v in vals[1:]:
            v = v.base if isinstance(v, Mgr) else v
            if not isinstance(v, QS):
                return out.with_(conf=MEDIUM)
            m = merge_qs(out, v)
            if m is None:
                return None
            out = m
        if len(vals) < len(returns):
            out = out.with_(conf=MEDIUM)
        return out
    if isinstance(first, Inst):
        if all(isinstance(v, Inst) and v.model is first.model for v in vals):
            return first
        return None
    if isinstance(first, (Seq, ModelRef, TupleV, QObj, XV)) and len(vals) == 1:
        return first
    if isinstance(first, Seq) and all(isinstance(v, Seq) for v in vals):
        return first
    return None


def run(root: Path, project: Project):
    dj = Django(root, project)
    if not dj.index.models:
        return [], dj.stats, []
    dj.run()
    return dj.out.sites, dj.stats, dj.index.tables()
