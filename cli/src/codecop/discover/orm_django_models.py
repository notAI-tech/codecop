"""Django models read statically: tables, columns, relations, indexes, managers.

What Django derives at import time is derived here from the class bodies: `db_table` or `<app label>_<model>`,
`db_column` or the field name (`<name>_id` for a foreign key), the implicit `id` key, fields of abstract bases,
the parent link of multi-table inheritance, automatic many-to-many tables, reverse accessors and query names.
A model whose table name cannot be determined (a computed `db_table`) is kept out, and counted.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from .orm_py import Cls, Mod, Project, dotted, kwarg, const, sql_literal, str_const
from .schema import Table

FIELD_NAME = re.compile(r"(Field|Key|ManyToMany\w*|OneToOne\w*|ForeignObject)$")
NOT_FIELDS = {"GenericForeignKey", "GenericRelation", "GenericRel"}
DENY_PKGS = ("pydantic", "sqlalchemy", "sqlmodel", "flask_sqlalchemy", "marshmallow", "msgspec", "attrs", "attr",
             "typing", "peewee", "tortoise", "mongoengine", "pynamodb", "ormar", "piccolo", "beanie", "odmantic",
             "tensorflow", "torch", "keras", "sklearn", "transformers", "openai", "anthropic", "rest_framework", "graphene")
DJANGO_ROOTS = {"Model", "AbstractUser", "AbstractBaseUser", "PermissionsMixin", "AbstractBaseSession"}
OTHER_ROOTS = {"MPTTModel", "MP_Node", "NS_Node", "AL_Node", "TimeStampedModel", "PolymorphicModel", "SoftDeletableModel",
               "StatusModel", "TimeFramedModel", "UUIDModel", "SingletonModel", "TranslatableModel", "ClusterableModel",
               "SafeDeleteModel", "LifecycleModel", "DirtyFieldsMixin", "OrderedModel", "ParanoidModel"}
JSON_TYPES = {"JSONField", "HStoreField", "JSONBField", "NullableJSONField", "LegacyTextJSONField"}
ARRAY_TYPES = {"ArrayField"}


@dataclass
class Field:
    name: str
    column: str
    kind: str = "col"              # col | fk | o2o | m2m
    type_name: str = ""
    null: bool = False
    pk: bool = False
    unique: bool = False
    db_index: bool = False
    target_ref: object = None      # how the target was written, until resolved
    target: "Model | None" = None
    to_field: str = ""
    related_name: str | None = None
    related_query_name: str | None = None
    through_ref: object = None
    through: "Model | None" = None
    auto_through: "Model | None" = None    # the model Django makes for an automatic many-to-many table
    m2m_table: str = ""
    m2m_from: str = ""
    m2m_to: str = ""
    owner: "Model | None" = None   # the model whose table holds the column
    parent_link: bool = False
    line: int = 0

    @property
    def is_rel(self) -> bool:
        return self.kind in ("fk", "o2o", "m2m")

    @property
    def is_json(self) -> bool:
        return self.type_name in JSON_TYPES or self.type_name.endswith("JSONField")


@dataclass
class Rel:
    """A relation seen from the other side: `kind` is rev_fk | rev_o2o | rev_m2m."""
    kind: str
    model: "Model"          # the model on the far side (where the field is declared)
    field: Field


@dataclass
class Manager:
    name: str
    cls: Cls | None = None           # the manager class, when it is the project's
    qs_cls: Cls | None = None        # its queryset class, when one is attached


@dataclass
class Model:
    cls: Cls | None
    name: str
    app_label: str
    table: str = ""
    abstract: bool = False
    proxy: bool = False
    managed: bool = True
    fields: dict[str, Field] = field(default_factory=dict)
    pk: Field | None = None
    parents: list["Model"] = field(default_factory=list)        # concrete parents (multi-table inheritance)
    ordering: list = field(default_factory=list)
    indexes: list[dict] = field(default_factory=list)
    managers: dict[str, Manager] = field(default_factory=dict)
    reverse: dict[str, Rel] = field(default_factory=dict)       # accessor name -> relation
    reverse_query: dict[str, Rel] = field(default_factory=dict)  # name used in lookups -> relation
    where: str = ""        # file:line
    builtin: bool = False
    table_basis: str = "meta"

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other) -> bool:
        return self is other

    @property
    def label(self) -> str:
        return f"{self.app_label}.{self.name}"

    def field_by_attname(self, name: str) -> Field | None:
        f = self.fields.get(name)
        if f is not None:
            return f
        if name.endswith("_id"):
            f = self.fields.get(name[:-3])
            if f is not None and f.kind in ("fk", "o2o"):
                return f
        return None

    def columns(self) -> list[Field]:
        """Fields with a column in this model's own table."""
        return [f for f in self.fields.values() if f.kind != "m2m" and (f.owner is None or f.owner is self)]

    def all_columns(self) -> list[Field]:
        return [f for f in self.fields.values() if f.kind != "m2m"]


BUILTIN = {
    # the documented schema of Django's own apps: enough to translate queries that touch them
    ("auth", "User"): ("auth_user", ["id", "password", "last_login", "is_superuser", "username", "first_name", "last_name",
                                     "email", "is_staff", "is_active", "date_joined"]),
    ("auth", "Group"): ("auth_group", ["id", "name"]),
    ("auth", "Permission"): ("auth_permission", ["id", "name", "content_type_id", "codename"]),
    ("contenttypes", "ContentType"): ("django_content_type", ["id", "app_label", "model"]),
    ("sessions", "Session"): ("django_session", ["session_key", "session_data", "expire_date"]),
    ("sites", "Site"): ("django_site", ["id", "domain", "name"]),
    ("admin", "LogEntry"): ("django_admin_log", ["id", "action_time", "user_id", "content_type_id", "object_id", "object_repr",
                                                  "action_flag", "change_message"]),
}
BUILTIN_PATHS = {
    "django.contrib.auth.models.User": ("auth", "User"), "django.contrib.auth.models.Group": ("auth", "Group"),
    "django.contrib.auth.models.Permission": ("auth", "Permission"),
    "django.contrib.contenttypes.models.ContentType": ("contenttypes", "ContentType"),
    "django.contrib.sessions.models.Session": ("sessions", "Session"),
    "django.contrib.sites.models.Site": ("sites", "Site"), "django.contrib.admin.models.LogEntry": ("admin", "LogEntry"),
}
ABSTRACT_USER_FIELDS = ["password", "last_login", "is_superuser", "username", "first_name", "last_name", "email", "is_staff",
                        "is_active", "date_joined"]


class DjangoIndex:
    def __init__(self, project: Project):
        self.project = project
        self.by_cls: dict[int, Model] = {}
        self.models: list[Model] = []
        self.by_label: dict[tuple[str, str], Model] = {}
        self.by_name: dict[str, list[Model]] = {}
        self.auth_user: Model | None = None
        self.skipped: dict[str, int] = {}
        self.manager_models: dict[int, list[tuple[Model, Manager]]] = {}    # manager class id -> models using it
        self.qs_models: dict[int, list[Model]] = {}                         # queryset class id -> models using it
        self._is_model: dict[int, bool] = {}
        self._app_labels: dict[str, str] = {}
        self._building: set[int] = set()
        self._build()

    # ---- which classes are models ----------------------------------------------------------------------------
    def is_model_cls(self, cls: Cls) -> bool:
        got = self._is_model.get(id(cls))
        if got is None:
            got = False
            for ext in self.project.external_bases(cls):
                if self._model_root(ext):
                    # outside `django.` itself a base named ...Model proves nothing unless the project uses Django here
                    if ext.startswith("django.") or any(m.startswith("django") for _, m, _ in cls.mod.imports.values()) \
                            or any(any(m.startswith("django") for _, m, _ in c.mod.imports.values()) for c in self.project.mro(cls)[1:]):
                        got = True
                        break
            self._is_model[id(cls)] = got
        return got

    @staticmethod
    def _model_root(ext: str) -> bool:
        parts = ext.split(".")
        last = parts[-1]
        if parts[0] in DENY_PKGS:
            return False
        if parts[0] == "django":
            return last in DJANGO_ROOTS
        if last in OTHER_ROOTS:
            return True
        if ext in ("models.Model",):       # `models` not imported in a way we could follow
            return True
        return len(parts) > 1 and "models" in parts[:-1] and last.endswith("Model")

    # ---- build -----------------------------------------------------------------------------------------------
    def _build(self) -> None:
        p = self.project
        for (app, name), (table, cols) in BUILTIN.items():
            m = Model(cls=None, name=name, app_label=app, table=table, builtin=True, where="django")
            for c in cols:
                if c.endswith("_id") and c != "object_id":
                    m.fields[c[:-3]] = Field(c[:-3], c, kind="fk", owner=m)
                else:
                    m.fields[c] = Field(c, c, pk=c in ("id", "session_key"), owner=m)
            m.pk = m.fields.get("id") or m.fields.get("session_key")
            self.by_label[(app, name.lower())] = m
        self.by_label[("auth", "permission")].fields["content_type"].target = self.by_label[("contenttypes", "contenttype")]
        self.by_label[("admin", "logentry")].fields["content_type"].target = self.by_label[("contenttypes", "contenttype")]
        self.by_label[("admin", "logentry")].fields["user"].target_ref = "AUTH_USER"

        candidates = [c for mod in p.mods.values() for c in mod.classes.values() if self.is_model_cls(c)]
        for cls in candidates:
            self._model_for(cls)
        for m in list(self.models):
            self._resolve_relations(m)
        for m in list(self.models):
            self._reverse(m)
        for m in self.models:
            self._indexes(m)
        self._find_auth_user()
        for m in list(self.models) + [b for b in self.by_label.values() if b.builtin]:
            for f in m.fields.values():
                if f.target_ref == "AUTH_USER" and f.target is None:
                    f.target = self.auth_user

    def _app_label(self, mod: Mod) -> str:
        """The package that holds the `models` module (Django's default label), or the `label` of its AppConfig."""
        parts = mod.rel.split("/")
        key = "/".join(parts[:-1])
        got = self._app_labels.get(key)
        if got is not None:
            return got
        app_dir = parts[:-1]
        names = [x[:-3] if x.endswith(".py") else x for x in parts]
        if "models" in names:
            app_dir = parts[: names.index("models")]
        label = app_dir[-1] if app_dir else (parts[-1][:-3])
        # an AppConfig may rename it: `label = "x"` in apps.py (or __init__.py) of the app's package
        for depth in range(len(app_dir), max(len(app_dir) - 2, 0), -1):
            found = None
            for fname in ("apps.py", "__init__.py"):
                am = self.project.mods.get("/".join(app_dir[:depth] + [fname]))
                if am is None:
                    continue
                for c in am.classes.values():
                    if any((b or "").endswith("AppConfig") for b in c.bases):
                        lab = str_const(c.assigns.get("label"))
                        nm = str_const(c.assigns.get("name"))
                        found = lab or (nm.split(".")[-1] if nm else None)
                        if found:
                            break
                if found:
                    break
            if found:
                label = found
                break
        self._app_labels[key] = label
        return label

    def _meta(self, cls: Cls) -> dict[str, ast.AST]:
        meta = cls.inner.get("Meta")
        return dict(meta.assigns) if meta is not None else {}

    def _model_for(self, cls: Cls) -> Model | None:
        got = self.by_cls.get(id(cls))
        if got is not None or id(cls) in self._building:
            return got
        self._building.add(id(cls))
        p = self.project
        meta = self._meta(cls)
        ok, abstract = const(meta.get("abstract"))
        ok2, proxy = const(meta.get("proxy"))
        app = str_const(meta.get("app_label")) or self._app_label(cls.mod)
        m = Model(cls=cls, name=cls.name, app_label=app, abstract=bool(ok and abstract), proxy=bool(ok2 and proxy),
                  where=f"{cls.mod.rel}:{cls.node.lineno}")
        okm, managed = const(meta.get("managed"))
        m.managed = not (okm and managed is False)
        self.by_cls[id(cls)] = m
        is_abstract = m.abstract

        # bases, nearest last so that nearer definitions override
        direct = []
        for expr, name in zip(cls.base_exprs, cls.bases):
            base = p.resolve_class(cls.mod, name) if name else None
            if base is not None and self.is_model_cls(base):
                bm = self._model_for(base)
                if bm is not None:
                    direct.append(bm)
            elif base is not None:
                # a plain mixin class may still declare fields (they are collected by Django's metaclass only on
                # abstract models, so nothing to add)
                continue
            elif name:
                ext = p.external(cls.mod, name) or name
                last = ext.split(".")[-1]
                if last == "AbstractUser":
                    for c in ABSTRACT_USER_FIELDS:
                        m.fields.setdefault(c, Field(c, c, owner=m))
                    self._perm_fields(m)
                elif last == "AbstractBaseUser":
                    for c in ("password", "last_login"):
                        m.fields.setdefault(c, Field(c, c, owner=m))
                elif last == "PermissionsMixin":
                    m.fields.setdefault("is_superuser", Field("is_superuser", "is_superuser", owner=m))
                    self._perm_fields(m)
                elif last == "MPTTModel":
                    for c in ("lft", "rght", "tree_id", "level"):
                        m.fields.setdefault(c, Field(c, c, owner=m, db_index=True))
                elif last == "TimeStampedModel":
                    for c in ("created", "modified"):
                        m.fields.setdefault(c, Field(c, c, owner=m))
        concrete_parent = None
        for bm in reversed(direct):
            if bm.abstract:
                for f in bm.fields.values():
                    nf = Field(**{**f.__dict__})
                    nf.owner = m
                    nf.target = None           # resolved again for this model (related_name templates differ)
                    m.fields[f.name] = nf
                for k, v in bm.managers.items():
                    m.managers.setdefault(k, v)
                if not m.ordering and bm.ordering:
                    m.ordering = list(bm.ordering)
            else:
                concrete_parent = bm
        if concrete_parent is not None:
            m.parents.append(concrete_parent)
            for f in concrete_parent.fields.values():
                if f.name not in m.fields:
                    m.fields[f.name] = f          # same Field object: its owner is the parent table
            for k, v in concrete_parent.managers.items():
                m.managers.setdefault(k, v)
            if m.proxy:
                m.table = concrete_parent.table
            if not m.ordering:
                m.ordering = list(concrete_parent.ordering)

        # own fields, in source order
        for st in cls.node.body:
            target = value = None
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                target, value = st.targets[0].id, st.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                target, value = st.target.id, st.value
            if target is None or not isinstance(value, ast.Call):
                continue
            f = self._field(cls, m, target, value)
            if f is not None:
                m.fields[target] = f
            else:
                mg = self._manager(cls, target, value)
                if mg is not None:
                    m.managers[target] = mg

        # primary key
        pk = next((f for f in m.fields.values() if f.pk), None)
        if pk is None and concrete_parent is not None and not m.proxy:
            link = next((f for f in m.fields.values() if f.parent_link and f.owner is m), None)
            if link is None:
                nm = concrete_parent.name.lower() + "_ptr"
                link = Field(nm, nm + "_id", kind="o2o", pk=True, unique=True, target=concrete_parent, owner=m, parent_link=True)
                m.fields = {nm: link, **m.fields}
            link.pk = True
            pk = link
        if pk is None:
            pk = Field("id", "id", type_name="AutoField", pk=True, unique=True, owner=m)
            m.fields = {"id": pk, **m.fields}
        m.pk = pk

        # table name
        if not m.proxy or not m.table:
            if "db_table" in meta:
                name = str_const(meta["db_table"])
                if name is None:
                    inner = dotted(meta["db_table"])
                    got_v = p.resolve(cls.mod, inner) if inner else None
                    if got_v is not None and got_v[0] == "value":
                        name = str_const(got_v[2])
                if name is None:
                    self.skipped["db_table is computed"] = self.skipped.get("db_table is computed", 0) + 1
                    m.table = ""
                else:
                    m.table = name.strip('"')
            else:
                m.table = f"{app}_{cls.name.lower()}"
                m.table_basis = "default"
        if is_abstract:
            m.table = ""          # an abstract model has no table
        ordering = meta.get("ordering")
        oko, ov = const(ordering)
        if oko and isinstance(ov, list):
            m.ordering = [x for x in ov if isinstance(x, str)]
        elif oko and isinstance(ov, str):
            m.ordering = [ov]
        if "objects" not in m.managers and not any(True for _ in m.managers):
            m.managers["objects"] = Manager("objects")
        m.managers.setdefault("_default_manager", next(iter(m.managers.values())))
        m.managers.setdefault("_base_manager", Manager("_base_manager"))

        self._building.discard(id(cls))
        if not m.abstract and m.table:
            self.models.append(m)
            self.by_label[(m.app_label.lower(), m.name.lower())] = m
            self.by_name.setdefault(m.name, []).append(m)
        for mg in m.managers.values():
            if mg.cls is not None:
                self.manager_models.setdefault(id(mg.cls), []).append((m, mg))
                for c in p.mro(mg.cls):
                    if c is not mg.cls:
                        self.manager_models.setdefault(id(c), []).append((m, mg))
            if mg.qs_cls is not None:
                for c in p.mro(mg.qs_cls):
                    self.qs_models.setdefault(id(c), []).append(m)
        return m

    def _perm_fields(self, m: Model) -> None:
        for name, target in (("groups", ("auth", "group")), ("user_permissions", ("auth", "permission"))):
            if name not in m.fields:
                f = Field(name, "", kind="m2m", owner=m, target=self.by_label.get(target))
                f.related_name = "user_set"
                f.related_query_name = "user"
                m.fields[name] = f

    def _field_kind(self, cls: Cls, call: ast.Call) -> tuple[str, str] | None:
        name = dotted(call.func)
        if not name:
            return None
        last = name.split(".")[-1]
        if last in NOT_FIELDS or not FIELD_NAME.search(last):
            return None
        chain = [last]
        target = self.project.resolve_class(cls.mod, name)
        if target is not None:
            chain = [c.name for c in self.project.mro(target)] + [e.split(".")[-1] for e in self.project.external_bases(target)]
            if not any(FIELD_NAME.search(x) for x in chain[1:]) and len(chain) > 1:
                return None
        kind = "col"
        for x in chain:
            if "ManyToMany" in x:
                kind = "m2m"
                break
            if "OneToOne" in x:
                kind = "o2o"
                break
            if x.endswith("ForeignKey") or x in ("ParentalKey", "ForeignObject"):
                kind = "fk"
                break
        if kind != "col" and target is not None:
            # a project class named like a relation that is really a plain column (an integer id to another silo)
            ext = [e.split(".")[-1] for e in self.project.external_bases(target)]
            if ext and not any(("ForeignKey" in e or "OneToOne" in e or "ManyToMany" in e or e in ("ForeignObject", "ParentalKey"))
                               for e in ext + [c.name for c in self.project.mro(target)[1:]]):
                kind = "col"
        base_type = next((x for x in chain if x in JSON_TYPES or x in ARRAY_TYPES or x.endswith("JSONField")), last)
        return kind, base_type

    def _field(self, cls: Cls, m: Model, name: str, call: ast.Call) -> Field | None:
        fk = self._field_kind(cls, call)
        if fk is None:
            return None
        kind, type_name = fk

        def flag(key: str, default: bool = False) -> bool:
            ok, v = const(kwarg(call, key))
            return bool(v) if ok else default

        col = str_const(kwarg(call, "db_column"))
        f = Field(name, col or (name + "_id" if kind in ("fk", "o2o") else name), kind=kind, type_name=type_name,
                  null=flag("null"), pk=flag("primary_key"), unique=flag("unique") or flag("primary_key") or kind == "o2o",
                  db_index=flag("db_index", kind in ("fk", "o2o")), owner=m, line=call.lineno)
        if kind == "m2m":
            f.column = ""
            f.m2m_table = str_const(kwarg(call, "db_table")) or ""
            f.through_ref = (cls, kwarg(call, "through")) if kwarg(call, "through") is not None else None
        if kind != "col":
            ref = kwarg(call, "to") or (call.args[0] if call.args else None)
            f.target_ref = (cls, ref)
            f.related_name = str_const(kwarg(call, "related_name"))
            f.related_query_name = str_const(kwarg(call, "related_query_name"))
            f.to_field = str_const(kwarg(call, "to_field")) or ""
            f.parent_link = flag("parent_link")
        return f

    def _manager(self, cls: Cls, name: str, call: ast.Call) -> Manager | None:
        """`objects = Manager()`, `objects = SomeManager.from_queryset(QS)()`, `objects = QS.as_manager()`."""
        p = self.project
        fn = call.func
        seen = 0
        mod = cls.mod
        # an alias: `FooManager = BaseManager.from_queryset(FooQuerySet)` (here or in another module), then
        # `objects = FooManager()` / `objects = managers.FooManager()`
        while seen < 4:
            dn = dotted(fn)
            got = p.resolve(mod, dn) if dn else None
            if got is not None and got[0] == "value" and isinstance(got[2], ast.Call):
                inner = got[2]
                if isinstance(inner.func, ast.Attribute) and inner.func.attr == "from_queryset":
                    return self._from_queryset(got[1], name, inner)
                fn, mod = inner.func, got[1]
                seen += 1
                continue
            break
        if isinstance(fn, ast.Attribute) and fn.attr == "as_manager":
            qs = p.resolve_class(mod, dotted(fn.value))
            if qs is not None or (dotted(fn.value) or "").endswith("QuerySet"):
                return Manager(name, None, qs)
            return None
        if isinstance(fn, ast.Call) and isinstance(fn.func, ast.Attribute) and fn.func.attr == "from_queryset":
            return self._from_queryset(mod, name, fn)
        dn = dotted(fn)
        if not dn:
            return None
        target = p.resolve_class(mod, dn)
        if target is not None:
            names = [c.name for c in p.mro(target)] + p.external_bases(target)
            if any(n.split(".")[-1].endswith("Manager") for n in names):
                return Manager(name, target, self._qs_of_manager(target))
            return None
        return Manager(name) if dn.split(".")[-1].endswith("Manager") else None

    def _from_queryset(self, mod: Mod, name: str, call: ast.Call) -> Manager | None:
        p = self.project
        qs = p.resolve_class(mod, dotted(call.args[0])) if call.args else None
        base = p.resolve_class(mod, dotted(call.func.value))
        return Manager(name, base, qs or (self._qs_of_manager(base) if base else None))

    def _qs_of_manager(self, mgr: Cls) -> Cls | None:
        """The queryset class behind a manager class: a `from_queryset(...)` base, or what `get_queryset` builds."""
        p = self.project
        for c in p.mro(mgr):
            for expr in c.base_exprs:
                if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "from_queryset" and expr.args:
                    qs = p.resolve_class(c.mod, dotted(expr.args[0]))
                    if qs is not None:
                        return qs
            gq = c.methods.get("get_queryset")
            if gq is not None:
                for node in ast.walk(gq):
                    if isinstance(node, ast.Call):
                        dn = dotted(node.func)
                        if dn and dn.split(".")[-1].endswith(("QuerySet", "Queryset", "Query")) and node.keywords + node.args:
                            qs = p.resolve_class(c.mod, dn)
                            if qs is not None:
                                return qs
        return None

    # ---- relations -------------------------------------------------------------------------------------------
    def model_ref(self, cls: Cls | None, ref, owner: Model | None = None) -> Model | None | str:
        """A relation target as written: a class name, "app.Model", "Model", "self", settings.AUTH_USER_MODEL."""
        if ref is None:
            return None
        s = str_const(ref)
        if s is None:
            dn = dotted(ref)
            if isinstance(ref, ast.Call) and dotted(ref.func) in ("get_user_model",):
                return "AUTH_USER"
            if dn is None:
                return None
            if dn.endswith("AUTH_USER_MODEL"):
                return "AUTH_USER"
            if cls is not None:
                target = self.project.resolve_class(cls.mod, dn)
                if target is not None:
                    return self.by_cls.get(id(target)) or self._model_for(target)
                ext = self.project.external(cls.mod, dn)
                if ext in BUILTIN_PATHS:
                    return self.by_label.get((BUILTIN_PATHS[ext][0], BUILTIN_PATHS[ext][1].lower()))
                got = self.project.resolve(cls.mod, dn)
                if got is not None and got[0] == "value":
                    return self.model_ref(self.project_cls_stub(got[1]), got[2], owner)
            return self.unique(dn.split(".")[-1])
        if s == "self":
            return owner
        if "." in s:
            app, _, name = s.rpartition(".")
            return self.by_label.get((app.split(".")[-1].lower(), name.lower()))
        if owner is not None:
            same = self.by_label.get((owner.app_label.lower(), s.lower()))
            if same is not None:
                return same
        return self.unique(s)

    @staticmethod
    def project_cls_stub(mod: Mod):
        class _S:      # just enough of a Cls to resolve names in that module
            pass
        s = _S()
        s.mod = mod
        return s

    def unique(self, name: str) -> Model | None:
        found = [m for m in self.by_name.get(name, []) if not (m.cls and m.cls.mod.is_test)] or self.by_name.get(name, [])
        return found[0] if len(found) == 1 else None

    def _resolve_relations(self, m: Model) -> None:
        for f in m.fields.values():
            if not f.is_rel or f.target is not None or (f.owner is not None and f.owner is not m):
                continue
            if isinstance(f.target_ref, tuple):
                cls, ref = f.target_ref
                got = self.model_ref(cls, ref, m)
                if got == "AUTH_USER":
                    f.target_ref = "AUTH_USER"
                elif isinstance(got, Model):
                    f.target = got
            if f.kind == "m2m":
                if isinstance(f.through_ref, tuple):
                    cls, ref = f.through_ref
                    got = self.model_ref(cls, ref, m)
                    f.through = got if isinstance(got, Model) else None

    def _m2m_shape(self, m: Model, f: Field) -> None:
        """Table and the two columns of a many-to-many: the `through` model's, or Django's automatic table."""
        if f.m2m_from or f.target is None:
            return
        if f.through is not None:
            t = f.through
            f.m2m_table = t.table
            src = next((x for x in t.fields.values() if x.kind == "fk" and x.target is m), None)
            dst = next((x for x in t.fields.values() if x.kind == "fk" and x.target is f.target and x is not src), None)
            if src is None or dst is None:
                # the far side may be a parent of the declared target (or the reverse): fall back on names
                src = src or next((x for x in t.fields.values() if x.kind == "fk" and x.target in m.parents), None)
            f.m2m_from, f.m2m_to = (src.column if src else ""), (dst.column if dst else "")
            return
        if isinstance(f.through_ref, tuple):
            return          # an explicit through model we could not resolve: no guess
        if not f.m2m_table:
            f.m2m_table = f"{m.table}_{f.name}"
        a, b = m.name.lower(), f.target.name.lower()
        f.m2m_from, f.m2m_to = (f"from_{a}_id", f"to_{b}_id") if f.target is m else (f"{a}_id", f"{b}_id")
        t = Model(cls=None, name=f"{m.name}_{f.name}", app_label=m.app_label, table=f.m2m_table, where=m.where)
        t.fields["id"] = Field("id", "id", type_name="AutoField", pk=True, unique=True, owner=t)
        t.fields[f.m2m_from[:-3]] = Field(f.m2m_from[:-3], f.m2m_from, kind="fk", target=m, owner=t, db_index=True)
        t.fields[f.m2m_to[:-3]] = Field(f.m2m_to[:-3], f.m2m_to, kind="fk", target=f.target, owner=t, db_index=True)
        t.pk = t.fields["id"]
        t.managers["objects"] = Manager("objects")
        t.managers["_default_manager"] = t.managers["objects"]
        f.auto_through = t

    def _reverse(self, m: Model) -> None:
        for f in list(m.fields.values()):
            if not f.is_rel or (f.owner is not None and f.owner is not m):
                continue
            if f.target is None and f.target_ref == "AUTH_USER":
                continue         # filled in once the user model is known
            if f.target is None:
                continue
            if f.kind == "m2m":
                self._m2m_shape(m, f)
            self._add_reverse(m, f)

    def _add_reverse(self, m: Model, f: Field) -> None:
        target = f.target
        if target is None:
            return
        subst = {"class": m.name.lower(), "app_label": m.app_label.lower(), "model_name": m.name.lower()}
        rn = f.related_name
        if rn:
            try:
                rn = rn % subst
            except (KeyError, ValueError, TypeError):
                pass
        kind = {"fk": "rev_fk", "o2o": "rev_o2o", "m2m": "rev_m2m"}[f.kind]
        rel = Rel(kind, m, f)
        hidden = bool(rn) and rn.endswith("+")
        if not hidden:
            accessor = rn or (m.name.lower() if f.kind == "o2o" else m.name.lower() + "_set")
            target.reverse.setdefault(accessor, rel)
        qn = f.related_query_name
        if qn:
            try:
                qn = qn % subst
            except (KeyError, ValueError, TypeError):
                pass
        qn = qn or (rn if rn and not hidden else m.name.lower())
        target.reverse_query.setdefault(qn, rel)

    def _find_auth_user(self) -> None:
        """AUTH_USER_MODEL = "app.Model" in a settings module; else the one model built on AbstractBaseUser/AbstractUser."""
        label = None
        for mod in self.project.mods.values():
            if mod.is_test:
                continue
            v = mod.assigns.get("AUTH_USER_MODEL")
            s = str_const(v) if v is not None else None
            if s and "." in s:
                label = s
                break
        user = None
        if label:
            app, _, name = label.rpartition(".")
            user = self.by_label.get((app.lower(), name.lower()))
        if user is None:
            cands = [m for m in self.models if m.cls is not None and not m.cls.mod.is_test and any(
                e.split(".")[-1] in ("AbstractUser", "AbstractBaseUser") for e in self.project.external_bases(m.cls))]
            if len(cands) == 1:
                user = cands[0]
        if user is None and not label:
            user = self.by_label.get(("auth", "user"))
        self.auth_user = user
        if user is None:
            return
        for m in list(self.models) + [b for b in self.by_label.values() if b.builtin]:
            for f in m.fields.values():
                if f.target_ref == "AUTH_USER" and f.target is None and (f.owner is None or f.owner is m):
                    f.target = user
                    if f.kind == "m2m":
                        self._m2m_shape(m, f)
                    self._add_reverse(m, f)

    # ---- indexes and tables ----------------------------------------------------------------------------------
    def _cols(self, m: Model, names) -> list[str]:
        out = []
        for n in names or []:
            if not isinstance(n, str):
                return []
            f = m.field_by_attname(n.lstrip("-"))
            if f is None or f.kind == "m2m":
                return []
            out.append(f.column)
        return out

    _Q_OPS = {"exact": "=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}

    def _q_value(self, m: Model, node: ast.AST):
        """(True, SQL literal) for a constant or a project constant such as a choices member (`Status.VOIDED`)."""
        ok, v = const(node)
        if not ok and m.cls is not None and dotted(node):
            name = dotted(node)
            head, _, attr = name.rpartition(".")
            got = self.project.resolve(m.cls.mod, head) if head else self.project.resolve(m.cls.mod, name)
            if head and got is not None and got[0] == "class" and attr in got[1].assigns:
                ok, v = const(got[1].assigns[attr])
            elif not head and got is not None and got[0] == "value":
                ok, v = const(got[2])
            if ok and isinstance(v, list):          # `VOIDED = "voided", "Voided"`: the stored value is the first
                ok, v = (True, v[0]) if v else (False, None)
        if not ok:
            return False, ""
        if isinstance(v, list):
            lits = [sql_literal(x) for x in v]
            return (True, "(" + ", ".join(lits) + ")") if lits and None not in lits else (False, "")
        lit = sql_literal(v)
        return (lit is not None), lit or ""

    def _q_sql(self, m: Model, node: ast.AST) -> str:
        """A `condition=Q(..)` as a SQL predicate when it is plain column comparisons joined by `&`, `|`, `~`; else ""."""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            inner = self._q_sql(m, node.operand)
            return f"NOT ({inner})" if inner else ""
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr)):
            a, b = self._q_sql(m, node.left), self._q_sql(m, node.right)
            return f"({a}) {'AND' if isinstance(node.op, ast.BitAnd) else 'OR'} ({b})" if a and b else ""
        if not (isinstance(node, ast.Call) and (dotted(node.func) or "").split(".")[-1] == "Q") or node.args:
            return ""
        parts = []
        for k in node.keywords:
            if not k.arg:
                return ""
            name, _, op = k.arg.partition("__")
            op = op or "exact"
            cols = self._cols(m, [name])
            ok, lit = self._q_value(m, k.value)
            if not cols or "__" in op or not ok:
                return ""
            col = cols[0]
            if op == "isnull" and lit in ("TRUE", "FALSE"):
                parts.append(f"{col} IS {'NOT ' if lit == 'FALSE' else ''}NULL")
            elif op == "exact" and lit == "NULL":
                parts.append(f"{col} IS NULL")
            elif op == "in" and lit.startswith("("):
                parts.append(f"{col} IN {lit}")
            elif op in self._Q_OPS and not lit.startswith("("):
                parts.append(f"{col} {self._Q_OPS[op]} {lit}")
            else:
                return ""
        return " AND ".join(parts)

    def _indexes(self, m: Model) -> None:
        if m.cls is None or m.proxy:
            return
        idx: list[dict] = []
        for f in m.columns():
            if f.pk:
                idx.append({"name": "", "columns": [f.column], "unique": True, "primary": True})
            elif f.unique:
                idx.append({"name": "", "columns": [f.column], "unique": True})
            elif f.db_index:
                idx.append({"name": "", "columns": [f.column], "unique": False})
        metas = [self._meta(m.cls)]
        if not metas[0]:
            for c in self.project.mro(m.cls)[1:]:
                bm = self.by_cls.get(id(c))
                if bm is not None and bm.abstract and self._meta(c):
                    metas = [self._meta(c)]
                    break
        meta = metas[0]
        for key, unique in (("unique_together", True), ("index_together", False)):
            ok, v = const(meta.get(key))
            if ok and isinstance(v, list) and v:
                groups = v if isinstance(v[0], list) else [v]
                for g in groups:
                    cols = self._cols(m, g)
                    if cols:
                        idx.append({"name": "", "columns": cols, "unique": unique})
        for key in ("indexes", "constraints"):
            node = meta.get(key)
            if isinstance(node, ast.BinOp):      # `Parent.Meta.indexes + [...]`
                node = node.right
            if not isinstance(node, (ast.List, ast.Tuple)):
                continue
            for el in node.elts:
                if not isinstance(el, ast.Call):
                    continue
                kind = (dotted(el.func) or "").split(".")[-1]
                ok, fields = const(kwarg(el, "fields"))
                cols = self._cols(m, fields) if ok and isinstance(fields, list) else []
                if not cols:
                    continue
                if key == "constraints" and "Unique" not in kind:
                    continue
                entry = {"name": str_const(kwarg(el, "name")) or "", "columns": cols,
                         "unique": key == "constraints" or kind == "UniqueConstraint"}
                cond = kwarg(el, "condition")
                if cond is not None:
                    entry["partial"] = True
                    where = self._q_sql(m, cond)
                    if where:
                        entry["where"] = where
                if kind not in ("Index", "UniqueConstraint"):
                    entry["method"] = kind
                idx.append(entry)
        m.indexes = idx

    def tables(self) -> list:
        out = []
        seen: set[str] = set()
        for m in self.models:
            if m.cls is None or m.proxy or not m.table or m.table in seen:
                continue
            seen.add(m.table)
            t = OrmTable(name=m.table, defined_at=[m.where], name_basis="orm")
            t.columns = [{"name": f.column, "type": f.type_name or ("ForeignKey" if f.kind != "col" else "")} for f in m.columns()]
            t.indexes = list(m.indexes)
            t.primary_key = m.pk.column if m.pk is not None and (m.pk.owner is None or m.pk.owner is m) else ""
            t.orm = {"library": "django", "model": m.label}
            out.append(t)
        for m in self.models:
            if m.cls is None:
                continue
            for f in m.fields.values():
                if f.kind == "m2m" and f.through is None and f.m2m_table and f.m2m_from and f.m2m_table not in seen \
                        and (f.owner is None or f.owner is m) and not isinstance(f.through_ref, tuple):
                    seen.add(f.m2m_table)
                    t = OrmTable(name=f.m2m_table, defined_at=[f"{m.cls.mod.rel}:{f.line or m.cls.node.lineno}"], name_basis="orm")
                    t.columns = [{"name": "id", "type": "AutoField"}, {"name": f.m2m_from, "type": "ForeignKey"},
                                 {"name": f.m2m_to, "type": "ForeignKey"}]
                    t.indexes = [{"name": "", "columns": ["id"], "unique": True, "primary": True},
                                 {"name": "", "columns": [f.m2m_from, f.m2m_to], "unique": True},
                                 {"name": "", "columns": [f.m2m_from], "unique": False},
                                 {"name": "", "columns": [f.m2m_to], "unique": False}]
                    t.primary_key = "id"
                    t.orm = {"library": "django", "model": f"{m.label}.{f.name} (automatic many-to-many table)"}
                    out.append(t)
        return out


@dataclass
class OrmTable(Table):
    indexes: list[dict] = field(default_factory=list)
    orm: dict = field(default_factory=dict)
