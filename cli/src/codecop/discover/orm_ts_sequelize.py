"""Sequelize model calls as SQL sites.

Models are read from their definitions: sequelize-typescript classes (`@Table({ tableName })`, `@Column`,
`@PrimaryKey`, `@DeletedAt`, `@BelongsTo` / `@HasMany` / `@HasOne` / `@BelongsToMany`, base classes followed),
`X.init({...}, { tableName })` and `sequelize.define("name", {...}, {...})`. A call is translated when its receiver
is a model: `User.findAll({...})`, `this.findOne(...)` in a static method of a model, `X.unscoped().findByPk(id)`,
`X.scope("s").count(...)`, and instance methods (`doc.save()`, `doc.destroy()`, `doc.reload()`, `doc.update({...})`)
on a variable whose model is visible (a type annotation, or a value from `X.findByPk(...)`, `X.create(...)`,
`X.build(...)`, `new X(...)`).

Options read: `where` (plain values, arrays as IN, `null` as IS NULL, `Op.*` and the legacy `$op` keys, `Op.or` /
`Op.and` / `Op.not`, `$assoc.column$` keys), `attributes` (lists, `[expr, alias]`, `include` / `exclude`), `order`,
`group`, `limit`, `offset`, `include` (one LEFT / INNER JOIN per association, `separate: true` as its own statement),
`paranoid`. A model with a `@DeletedAt` column (or `paranoid: true`) adds `deletedAt IS NULL` to reads and turns
`destroy` into an UPDATE unless `force: true`. Whatever is only known at run time is a «run-time part»; a default or
named scope is not applied and says so in the notes.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node, Parser

from . import orm_ts as o
from .orm_ts import as_object, mark, mark_node, txt, unwrap

NAME = "sequelize"
MECHANISM = "orm_api"
STATIC = {"findAll", "findOne", "findByPk", "findAndCountAll", "findOrCreate", "findOrBuild", "findCreateFind", "count",
          "sum", "max", "min", "create", "bulkCreate", "update", "destroy", "upsert", "increment", "decrement", "restore",
          "aggregate", "truncate"}
INSTANCE = {"save", "destroy", "reload", "update", "increment", "decrement", "restore"}
# names that only Sequelize uses: a call of one of these on an unknown receiver is counted as a Sequelize call not translated
OWN = {"findAll", "findByPk", "findAndCountAll", "findOrCreate", "findOrBuild", "findCreateFind", "bulkCreate"}
SCOPE_CALLS = {"scope", "unscoped", "schema", "withScope"}
PRE = re.compile(rb"\.\s*(?:" + "|".join(sorted(STATIC | INSTANCE)).encode() + rb")\s*\(")
MODEL_HINT = re.compile(rb"@(?:Table|Column|DeletedAt|PrimaryKey|CreatedAt|BelongsTo|HasMany|HasOne|BelongsToMany|DefaultScope)\b|\.init\s*\(|\.define\s*\(")
OPS = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "like": "LIKE", "notLike": "NOT LIKE",
       "iLike": "ILIKE", "notILike": "NOT ILIKE", "regexp": "~", "notRegexp": "!~", "iRegexp": "~*", "notIRegexp": "!~*",
       "overlap": "&&", "contains": "@>", "contained": "<@", "match": "@@", "adjacent": "-|-", "strictLeft": "<<",
       "strictRight": ">>"}
LIKE_WRAP = {"startsWith": ("", "%"), "endsWith": ("%", ""), "substring": ("%", "%")}
COLUMN_DECORATORS = {"Column", "PrimaryKey", "ForeignKey", "CreatedAt", "UpdatedAt", "DeletedAt", "AutoIncrement",
                     "AllowNull", "Default", "Unique", "Index"}
ASSOC_DECORATORS = {"BelongsTo": "belongsTo", "HasMany": "hasMany", "HasOne": "hasOne", "BelongsToMany": "belongsToMany"}


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _lower_first(name: str) -> str:
    return name[:1].lower() + name[1:]


def pluralize(word: str) -> str:
    """Sequelize's default table name for a model name (inflection's plural, for the regular cases)."""
    low = word.lower()
    if re.search(r"[^aeiou]y$", low):
        return word[:-1] + "ies"
    if re.search(r"(s|x|z|ch|sh)$", low):
        return word + "es"
    return word + "s"


class Model:
    def __init__(self, cls: str, rel: str, line: int):
        self.cls, self.rel, self.line = cls, rel, line
        self.table = ""
        self.table_basis = ""            # "" until known: "sql" when written, "plural" when derived
        self.model_name = ""
        self.is_model = False
        self.base = ""
        self.columns: dict[str, str] = {}         # attribute -> column
        self.types: dict[str, str] = {}
        self.pk: list[str] = []
        self.deleted_at = ""                      # attribute of the @DeletedAt / paranoid column
        self.paranoid: bool | None = None
        self.timestamps: bool | None = None
        self.underscored: bool | None = None
        self.created_at = "createdAt"
        self.updated_at = "updatedAt"
        self.assocs: dict[str, dict] = {}         # alias -> {kind, target, fk, through, other}
        self.default_scope = False

    def column(self, attr: str) -> str:
        if attr in self.columns:
            return self.columns[attr]
        return _snake(attr) if self.underscored else attr

    def pk_column(self) -> str:
        return self.column(self.pk[0]) if self.pk else "id"


# ---- model definitions ----------------------------------------------------------------------------------------

def _dec_parts(dec: Node) -> tuple[str, list[Node], dict[str, Node]]:
    inner = dec.named_children[0] if dec.named_children else None
    if inner is None:
        return "", [], {}
    if inner.type != "call_expression":
        return txt(inner), [], {}
    a = inner.child_by_field_name("arguments")
    args = [unwrap(x) for x in (a.named_children if a is not None else []) if x.type != "comment"]
    kw: dict[str, Node] = {}
    for x in args:
        if x is not None and x.type == "object":
            for c in x.named_children:
                if c.type == "pair":
                    k = c.child_by_field_name("key")
                    key = o.string_value(k)
                    kw[key if key is not None else txt(k)] = c.child_by_field_name("value")
    return txt(inner.child_by_field_name("function")), [x for x in args if x is not None], kw


def _member_decorators(node: Node) -> list[Node]:
    out = [c for c in node.children if c.type == "decorator"]
    prev = node.prev_named_sibling
    while prev is not None and prev.type in ("decorator", "comment"):
        if prev.type == "decorator":
            out.append(prev)
        prev = prev.prev_named_sibling
    return out


def _target(node: Node | None) -> str:
    """`() => User` / `User` / `"User"` -> User."""
    node = unwrap(node)
    if node is None:
        return ""
    s = o.string_value(node)
    if s is not None:
        return s
    body = o.callback_body(node)
    return txt(body if body is not None else node).split(".")[-1].strip()


def _bool(node: Node | None) -> bool | None:
    t = txt(unwrap(node)) if node is not None else ""
    return True if t == "true" else False if t == "false" else None


def _options(m: Model, kw: dict[str, Node]) -> None:
    t = o.string_value(kw.get("tableName"))
    if t:
        m.table, m.table_basis = t, "sql"
    mn = o.string_value(kw.get("modelName"))
    if mn:
        m.model_name = mn
    for key, attr in (("paranoid", "paranoid"), ("timestamps", "timestamps"), ("underscored", "underscored")):
        b = _bool(kw.get(key))
        if b is not None:
            setattr(m, attr, b)
    if _bool(kw.get("freezeTableName")) and not m.table:
        m.table, m.table_basis = m.model_name or m.cls, "sql"
    for key, attr in (("createdAt", "created_at"), ("updatedAt", "updated_at"), ("deletedAt", "deleted_at")):
        s = o.string_value(kw.get(key))
        if s:
            setattr(m, attr, s)
    if kw.get("defaultScope") is not None:
        m.default_scope = True


def _attributes(m: Model, obj: Node | None) -> None:
    """`{ name: DataTypes.STRING, email: { type: ..., field: "email_address", primaryKey: true } }`."""
    obj = unwrap(obj)
    if obj is None or obj.type != "object":
        return
    for c in obj.named_children:
        if c.type != "pair":
            continue
        k = c.child_by_field_name("key")
        key = o.string_value(k)
        attr = key if key is not None else txt(k)
        v = unwrap(c.child_by_field_name("value"))
        col = None
        if v is not None and v.type == "object":
            for p in v.named_children:
                if p.type != "pair":
                    continue
                pk_ = txt(p.child_by_field_name("key")).strip("'\"")
                pv = p.child_by_field_name("value")
                if pk_ == "field":
                    col = o.string_value(pv)
                elif pk_ == "primaryKey" and txt(pv) == "true":
                    m.pk.append(attr)
                elif pk_ == "type":
                    if "VIRTUAL" in txt(pv):
                        col = ""
                    m.types[attr] = txt(pv)[:40]
        elif v is not None and "VIRTUAL" in txt(v):
            col = ""
        if col == "":
            continue
        if col:
            m.columns[attr] = col
        else:
            m.columns.setdefault(attr, "")       # resolved after the options are known (underscored)


def read_models(rel: str, src: bytes) -> list[Model]:
    from .typescript import language_for
    tree = Parser(language_for(rel)).parse(src)
    out: list[Model] = []
    by_var: dict[str, Model] = {}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        t = node.type
        if t in ("class_declaration", "abstract_class_declaration", "class"):
            name = txt(node.child_by_field_name("name"))
            if not name and node.parent is not None and node.parent.type == "variable_declarator":
                name = txt(node.parent.child_by_field_name("name"))
            m = Model(name, rel, node.start_point[0] + 1)
            decs = [c for c in node.children if c.type == "decorator"]
            if node.parent is not None and node.parent.type == "export_statement":
                decs += [c for c in node.parent.children if c.type == "decorator"]
            for d in decs:
                dname, args, kw = _dec_parts(d)
                if dname == "Table":
                    m.is_model = True
                    _options(m, kw)
                elif dname == "DefaultScope":
                    m.default_scope = True
            for c in node.children:
                if c.type == "class_heritage":
                    mm = re.search(r"extends\s+([A-Za-z_][\w$]*)", txt(c))
                    m.base = mm.group(1) if mm else ""
            body = node.child_by_field_name("body")
            for member in (body.named_children if body is not None else ()):
                if member.type != "public_field_definition":
                    if member.type in ("class_declaration",):
                        stack.append(member)
                    continue
                prop = txt(member.child_by_field_name("name")).lstrip("!?").rstrip("!?")
                is_col, field_name = False, None
                for d in _member_decorators(member):
                    dname, dargs, dkw = _dec_parts(d)
                    if dname in COLUMN_DECORATORS:
                        is_col = True
                        if dname == "Column":
                            field_name = o.string_value(dkw.get("field")) or field_name
                            if "VIRTUAL" in txt(d):
                                is_col = False
                                break
                            if _bool(dkw.get("primaryKey")):
                                m.pk.append(prop)
                        if dname == "PrimaryKey":
                            m.pk.append(prop)
                        if dname == "DeletedAt":
                            m.deleted_at, m.paranoid = prop, True
                        if dname == "CreatedAt":
                            m.created_at = prop
                        if dname == "UpdatedAt":
                            m.updated_at = prop
                    elif dname in ASSOC_DECORATORS:
                        a = {"kind": ASSOC_DECORATORS[dname], "target": _target(dargs[0] if dargs else None),
                             "fk": "", "through": "", "other": "", "as": prop}
                        rest = dargs[1:]
                        if dname == "BelongsToMany" and rest:
                            a["through"] = _target(rest[0])
                            rest = rest[1:]
                            if len(rest) >= 2:
                                a["other"] = o.string_value(rest[1]) or ""
                        if rest:
                            s = o.string_value(rest[0])
                            if s:
                                a["fk"] = s
                            elif unwrap(rest[0]) is not None and unwrap(rest[0]).type == "object":
                                _n, _a, okw = _dec_parts_obj(rest[0])
                                fk = okw.get("foreignKey")
                                a["fk"] = o.string_value(fk) or (txt(_obj_get(fk, "name")).strip("'\"") if unwrap(fk) is not None and unwrap(fk).type == "object" else "")
                                a["other"] = o.string_value(okw.get("otherKey")) or a["other"]
                                a["as"] = o.string_value(okw.get("as")) or prop
                        m.assocs[prop] = a
                if is_col:
                    if field_name:
                        m.columns[prop] = field_name
                    else:
                        m.columns.setdefault(prop, "")
            if m.is_model or m.columns or m.assocs or m.base:
                out.append(m)
                by_var[m.cls] = m
            continue
        if t == "call_expression":
            fn = unwrap(node.child_by_field_name("function"))
            a = node.child_by_field_name("arguments")
            args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
            if fn is not None and fn.type == "member_expression":
                prop = txt(fn.child_by_field_name("property"))
                obj = txt(fn.child_by_field_name("object"))
                if prop == "init" and len(args) >= 2 and unwrap(args[0]) is not None and unwrap(args[0]).type == "object":
                    m = by_var.get(obj) or Model(obj, rel, node.start_point[0] + 1)
                    m.is_model = True
                    _attributes(m, args[0])
                    _n, _a, kw = _dec_parts_obj(args[1])
                    _options(m, kw)
                    if obj not in by_var:
                        out.append(m)
                        by_var[obj] = m
                elif prop == "define" and len(args) >= 2 and o.string_value(args[0]):
                    holder = node.parent
                    while holder is not None and holder.type in o.UNWRAP:
                        holder = holder.parent
                    var = txt(holder.child_by_field_name("name")) if holder is not None and holder.type == "variable_declarator" else ""
                    mname = o.string_value(args[0])
                    m = Model(var or mname, rel, node.start_point[0] + 1)
                    m.is_model, m.model_name = True, mname
                    _attributes(m, args[1])
                    if len(args) > 2:
                        _n, _a, kw = _dec_parts_obj(args[2])
                        _options(m, kw)
                    out.append(m)
                    if var:
                        by_var[var] = m
        stack.extend(node.children)
    return out


def _dec_parts_obj(node: Node | None) -> tuple[str, list, dict[str, Node]]:
    kw: dict[str, Node] = {}
    node = unwrap(node)
    if node is not None and node.type == "object":
        for c in node.named_children:
            if c.type == "pair":
                k = c.child_by_field_name("key")
                key = o.string_value(k)
                kw[key if key is not None else txt(k)] = c.child_by_field_name("value")
    return "", [], kw


def _obj_get(node: Node | None, key: str) -> Node | None:
    return _dec_parts_obj(node)[2].get(key)


# ---- the library ----------------------------------------------------------------------------------------------

class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True
        self.by_class: dict[str, list[Model]] = {}
        self.underscored = False            # `new Sequelize({ define: { underscored: true } })`

    def wants(self, rel: str, src: bytes, deps) -> bool:
        uses = "sequelize" in deps or "sequelize-typescript" in deps or b"sequelize" in src
        if not uses:
            return False
        if MODEL_HINT.search(src):
            try:
                for m in read_models(rel, src):
                    self.by_class.setdefault(m.cls, []).append(m)
            except Exception:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
        if b"underscored" in src and re.search(rb"define\s*:\s*\{[^}]*underscored\s*:\s*true", src):
            self.underscored = True
        return bool(PRE.search(src))

    def prepare(self, wanted) -> None:
        def fill(m: Model, seen: set) -> None:
            if not m.base or m.cls in seen:
                return
            seen.add(m.cls)
            for base in self.by_class.get(m.base, [])[:1]:
                fill(base, seen)
                m.columns = {**base.columns, **m.columns}
                m.types = {**base.types, **m.types}
                m.assocs = {**base.assocs, **m.assocs}
                m.pk = m.pk or list(base.pk)
                m.deleted_at = m.deleted_at or base.deleted_at
                m.default_scope = m.default_scope or base.default_scope
                for attr in ("paranoid", "timestamps", "underscored"):
                    if getattr(m, attr) is None:
                        setattr(m, attr, getattr(base, attr))
                if base.created_at != "createdAt":
                    m.created_at = base.created_at
                if base.updated_at != "updatedAt":
                    m.updated_at = base.updated_at
        for ms in self.by_class.values():
            for m in ms:
                fill(m, set())
        for ms in self.by_class.values():
            for m in ms:
                if m.underscored is None:
                    m.underscored = self.underscored
                if m.timestamps is None:
                    m.timestamps = True
                if m.timestamps:
                    for attr in (m.created_at, m.updated_at):
                        m.columns.setdefault(attr, "")
                if m.paranoid and not m.deleted_at:
                    m.deleted_at = "deletedAt"
                if m.deleted_at:
                    m.columns.setdefault(m.deleted_at, "")
                    m.paranoid = True if m.paranoid is None else m.paranoid
                if not m.pk and "id" not in m.columns and m.is_model:
                    m.columns = {"id": "", **m.columns}
                for k, v in list(m.columns.items()):
                    if not v:
                        m.columns[k] = _snake(k) if m.underscored else k
                if m.is_model and not m.table:
                    m.table, m.table_basis = pluralize(m.model_name or m.cls), "plural"
                for a in m.assocs.values():
                    if not a["fk"]:
                        if a["kind"] == "belongsTo":
                            a["fk"] = a["as"] + "Id"
                        elif a["kind"] in ("hasMany", "hasOne", "belongsToMany"):
                            a["fk"] = _lower_first(m.model_name or m.cls) + "Id"

    def model(self, name: str, rel: str) -> Model | None:
        cands = [m for m in self.by_class.get(name, []) if m.is_model]
        if len(cands) == 1:
            return cands[0]
        if cands:
            d = os.path.dirname(rel)
            near = [m for m in cands if os.path.dirname(m.rel) == d]
            return near[0] if len(near) == 1 else None
        return None

    def tables(self) -> list:
        from .schema_ts import TsTable
        out = []
        for ms in self.by_class.values():
            for m in ms:
                if not m.is_model or not m.table:
                    continue
                cols = [{"name": c, "type": m.types.get(a, "")} for a, c in m.columns.items()]
                out.append(TsTable(name=m.table, defined_at=[f"{m.rel}:{m.line}"], columns=cols,
                                   primary_key=", ".join(m.column(p) for p in m.pk) or ("id" if "id" in m.columns else ""),
                                   name_basis="sql" if m.table_basis == "sql" else "constant"))
        return out

    # -- receivers -----------------------------------------------------------------------------------------------
    def receiver_model(self, f, recv: Node | None, call: Node) -> tuple[Model | None, list[str], str]:
        """(model, notes, why not) for the receiver of a static call: `User`, `this` in a static method of a model,
        `User.unscoped()`, `User.scope("x")`."""
        notes: list[str] = []
        recv = unwrap(recv)
        while recv is not None and recv.type == "call_expression":
            fn = unwrap(recv.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression" or txt(fn.child_by_field_name("property")) not in SCOPE_CALLS:
                return None, notes, ""
            p = txt(fn.child_by_field_name("property"))
            if p == "unscoped":
                notes.append("unscoped")
            elif p in ("scope", "withScope"):
                notes.append(f"scope {o.norm_expr(txt(recv.child_by_field_name('arguments')))[:60]} not applied")
            elif p == "schema":
                notes.append("schema chosen at run time")
            recv = unwrap(fn.child_by_field_name("object"))
        if recv is None:
            return None, notes, ""
        if recv.type == "this":
            cls = f._enclosing(call, ("class_declaration", "class", "abstract_class_declaration"))
            meth = f._enclosing(call, ("method_definition",))
            if cls is None or meth is None or not any(c.type == "static" for c in meth.children):
                return None, notes, ""
            name = txt(cls.child_by_field_name("name"))
            m = self.model(name, f.rel)
            return m, notes, "" if m else "model class is not a static @Table model"
        if recv.type == "identifier":
            name = txt(recv)
            if name in self.by_class:
                m = self.model(name, f.rel)
                if m is None:
                    return None, notes, "model name is defined more than once"
                if m.default_scope and "unscoped" not in notes:
                    notes.append("default scope not applied")
                return m, notes, ""
        return None, notes, ""

    def instance_model(self, f, recv: Node | None, call: Node) -> Model | None:
        recv = unwrap(recv)
        if recv is None:
            return None
        if recv.type == "this":
            cls = f._enclosing(call, ("class_declaration", "class", "abstract_class_declaration"))
            meth = f._enclosing(call, ("method_definition",))
            if cls is None or meth is None or any(c.type == "static" for c in meth.children):
                return None
            return self.model(txt(cls.child_by_field_name("name")), f.rel)
        if recv.type != "identifier":
            return None
        name = txt(recv)
        for func in f._scopes(call):
            params = func.child_by_field_name("parameters")
            for p in (params.named_children if params is not None else ()):
                pat = p.child_by_field_name("pattern")
                if pat is not None and txt(pat) == name:
                    return self._typed(f, txt(p.child_by_field_name("type")))
        try:
            decl = f._decl(name, call)
        except Exception:
            decl = None
        if decl is None or decl[0].type != "variable_declarator":
            return None
        got = self._typed(f, txt(decl[0].child_by_field_name("type")))
        if got is not None:
            return got
        val = unwrap(decl[0].child_by_field_name("value"))
        if val is not None and val.type == "new_expression":
            return self.model(txt(val.child_by_field_name("constructor")), f.rel)
        if val is not None and val.type == "call_expression":
            fn = unwrap(val.child_by_field_name("function"))
            if fn is not None and fn.type == "member_expression" and txt(fn.child_by_field_name("property")) in (
                    "findByPk", "findOne", "create", "build", "findOrBuild"):
                m, _n, _w = self.receiver_model(f, fn.child_by_field_name("object"), val)
                return m
        return None

    def _typed(self, f, type_text: str) -> Model | None:
        t = type_text.lstrip(": ").strip()
        t = re.sub(r"\s*\|\s*(?:null|undefined)\b", "", t).strip()
        return self.model(t, f.rel) if re.fullmatch(r"[A-Za-z_][\w$]*", t or "-") else None

    def sites(self, f) -> list:
        out = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            method = txt(fn.child_by_field_name("property"))
            if method not in STATIC and method not in INSTANCE:
                continue
            args_node = call.child_by_field_name("arguments")
            if args_node is None or args_node.type != "arguments":
                continue
            args = [a for a in args_node.named_children if a.type != "comment"]
            recv = fn.child_by_field_name("object")
            line = call.start_point[0] + 1
            model, notes, why = (None, [], "")
            instance = False
            if method in STATIC:
                model, notes, why = self.receiver_model(f, recv, call)
            if model is None and method in INSTANCE and not why:
                model = self.instance_model(f, recv, call)
                instance = model is not None
            if model is None:
                if why or method in OWN:
                    self.stats.see(NAME, f.test)
                    self.stats.miss(NAME, f.test, why or "the receiver's model is not visible here", f.rel, line)
                continue
            self.stats.see(NAME, f.test)
            try:
                made = Call(self, f, call, model, method, args, txt(fn), instance, notes).run()
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            if not made:
                self.stats.miss(NAME, f.test, "arguments could not be read", f.rel, line)
                continue
            self.stats.ok(NAME, f.test, len(made))
            out.extend(made)
        return out


# ---- one call ---------------------------------------------------------------------------------------------------

class Call:
    def __init__(self, lib: Library, f, call: Node, model: Model, method: str, args: list[Node], sink: str,
                 instance: bool, notes: list[str]):
        self.lib, self.f, self.call, self.m, self.method, self.args, self.sink = lib, f, call, model, method, args, sink
        self.instance = instance
        self.engine = o.engine_of(f)
        self.notes = list(notes)
        self.level = 2
        self.joins: list[str] = []
        self.join_cols: list[str] = []
        self.separate: list[str] = []
        self.aliases: dict[str, Model] = {}
        if model.table_basis == "plural":
            self.lower(1, f"table name {model.table} derived from the model name")

    # -- names -----------------------------------------------------------------------------------------------------
    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        if note not in self.notes:
            self.notes.append(note)

    def col(self, m: Model, attr: str, ref: str | None) -> str:
        if attr not in m.columns and attr not in m.assocs:
            if "." in attr or "->" in attr:
                return mark(attr)
        c = self.q(m.column(attr))
        return f"{ref}.{c}" if ref else c

    def ref(self) -> str | None:
        return self.q(self.m.table) if self.joins else None

    # -- objects ---------------------------------------------------------------------------------------------------
    def read(self, node: Node | None, depth: int = 0):
        """An object argument as (entries [(key, node)], run-time parts [text]). `[Op.or]: ...` is the key `$or`.
        None when it is not an object that can be read here."""
        node = unwrap(node)
        if node is None or depth > o.SETTINGS["orm_max_object_depth"]:
            return None
        if node.type == "object":
            entries, extra = [], []
            for c in node.named_children:
                if c.type == "pair":
                    k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
                    if k is None or v is None:
                        continue
                    if k.type == "computed_property_name":
                        inner = txt(k.named_children[0]) if k.named_children else ""
                        m = re.fullmatch(r"(?:Sequelize\.|sequelize\.)?Op\.(\w+)", inner)
                        if m:
                            entries.append(("$" + m.group(1), v))
                        else:
                            extra.append(txt(c))
                    else:
                        key = o.string_value(k)
                        entries.append((key if key is not None else txt(k), v))
                elif c.type == "shorthand_property_identifier":
                    entries.append((txt(c), c))
                elif c.type == "spread_element":
                    inner = unwrap(c.named_children[0]) if c.named_children else None
                    sub = self.read(inner, depth + 1) if inner is not None and inner.type in ("object", "identifier") else None
                    if sub is not None:
                        entries += sub[0]
                        extra += sub[1]
                    else:
                        extra.append("..." + txt(inner))
                elif c.type == "method_definition":
                    extra.append(txt(c.child_by_field_name("name")) + "()")
            return entries, extra
        if node.type == "identifier":
            base = as_object(self.f, node, self.call)
            if base is None:
                return None
            try:
                decl = self.f._decl(txt(node), self.call)
            except Exception:
                return None
            if decl is None:
                return None
            val = unwrap(decl[0].child_by_field_name("value"))
            got = self.read(val, depth + 1)
            if got is None or val is None:
                return None
            entries, extra = list(got[0]), list(got[1])
            for k, v in base.entries:
                if not (val.start_byte <= v.start_byte < val.end_byte):
                    entries.append((k, v))
            extra += ["optional: " + t for _k, _v, t in base.maybe]
            name = txt(node)
            extra += [x for x in base.extra if x.startswith(name)]
            return entries, extra
        return None

    def get(self, obj, key: str) -> Node | None:
        hit = None
        for k, v in (obj[0] if obj else ()):
            if k == key:
                hit = v
        return hit

    # -- SQL expressions -----------------------------------------------------------------------------------------
    def expr(self, node: Node | None) -> str:
        """sequelize.fn / col / literal / where as SQL; a «run-time part» otherwise."""
        node = unwrap(node)
        if node is None:
            return "NULL"
        lit = o.literal(node)
        if node.type == "call_expression":
            fn = unwrap(node.child_by_field_name("function"))
            name = txt(fn.child_by_field_name("property")) if fn is not None and fn.type == "member_expression" else txt(fn)
            a = node.child_by_field_name("arguments")
            args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
            if name == "literal" and args and o.string_value(args[0]) is not None:
                return o.string_value(args[0])
            if name == "col" and args and o.string_value(args[0]) is not None:
                return ".".join(self.q(p) for p in o.string_value(args[0]).split("."))
            if name == "fn" and args and o.string_value(args[0]) is not None:
                return o.string_value(args[0]).upper() + "(" + ", ".join(self.expr(x) for x in args[1:]) + ")"
            if name == "cast" and len(args) == 2 and o.string_value(args[1]):
                return f"CAST({self.expr(args[0])} AS {o.string_value(args[1])})"
        if lit is not None:
            return lit
        return mark_node(node)

    def value(self, node: Node | None) -> str:
        node = unwrap(node)
        if node is not None and node.type == "call_expression" and re.match(r"^(?:S|s)equelize\.(?:fn|col|literal|cast)\(", txt(node)):
            return self.expr(node)
        return o.value(node)

    def is_list(self, node: Node | None) -> bool:
        """An array value: written as one, or a name declared as one (`ids: string[]`, `= [...]`, `= x.map(...)`)."""
        node = unwrap(node)
        if node is None:
            return False
        if node.type == "array":
            return True
        if node.type == "call_expression":
            fn = unwrap(node.child_by_field_name("function"))
            return fn is not None and fn.type == "member_expression" and txt(fn.child_by_field_name("property")) in (
                "map", "filter", "flatMap", "concat", "slice", "uniq", "compact", "flat")
        if node.type == "member_expression":
            return bool(re.search(r"(?:Ids|ids|IDs|List|list)$", txt(node.child_by_field_name("property"))))
        if node.type in ("identifier", "shorthand_property_identifier"):
            name = txt(node)
            for func in self.f._scopes(self.call):
                params = func.child_by_field_name("parameters")
                for p in (params.named_children if params is not None else ()):
                    pat = p.child_by_field_name("pattern")
                    if pat is not None and txt(pat) == name:
                        ty = txt(p.child_by_field_name("type"))
                        return "[]" in ty or "Array<" in ty
            try:
                decl = self.f._decl(name, self.call)
            except Exception:
                decl = None
            if decl is not None and decl[0].type == "variable_declarator":
                ty = txt(decl[0].child_by_field_name("type"))
                if "[]" in ty or "Array<" in ty:
                    return True
                if self.is_list(decl[0].child_by_field_name("value")):
                    return True
            return bool(re.search(r"(?:Ids|IDs)$", name))
        return False

    # -- where -----------------------------------------------------------------------------------------------------
    def where(self, node: Node | None, m: Model, ref: str | None) -> list[str]:
        node = unwrap(node)
        if node is None or o.is_undefined(node):
            return []
        if node.type == "call_expression" and re.match(r"^(?:S|s)equelize\.(?:where|literal|and|or)\(", txt(node)):
            if re.match(r"^(?:S|s)equelize\.literal\(", txt(node)):
                return [self.expr(node)]
            return [mark_node(node)]
        obj = self.read(node)
        if obj is None:
            self.lower(1, "where object built at run time")
            return [mark_node(node)]
        preds = []
        for k, v in obj[0]:
            p = self.pred(k, v, m, ref)
            if p:
                preds.append(p)
        for x in obj[1]:
            preds.append(mark(x))
        return preds

    def pred(self, key: str, v: Node, m: Model, ref: str | None) -> str:
        uv = unwrap(v)
        if uv is None or o.is_undefined(uv):
            return ""
        if key in ("$or", "$and"):
            items = o.array_items(uv)
            if items is None:
                obj = self.read(uv)
                if obj is None:
                    return mark_node(uv)
                parts = [p for p in (self.pred(k2, v2, m, ref) for k2, v2 in obj[0]) if p] + [mark(x) for x in obj[1]]
            else:
                parts = []
                for it in items:
                    sub = self.where(it, m, ref)
                    if sub:
                        parts.append(" AND ".join(sub) if len(sub) == 1 else "(" + " AND ".join(sub) + ")")
            if not parts:
                return ""
            return "(" + f" {key[1:].upper()} ".join(parts) + ")"
        if key == "$not":
            sub = self.where(uv, m, ref)
            return "NOT (" + " AND ".join(sub) + ")" if sub else ""
        if key.startswith("$") and key.endswith("$") and len(key) > 2:
            path = key[1:-1].split(".")
            colref = ".".join(self.q(p) for p in path[:-1]) + "." + self.q(self.aliased_column(path))
        else:
            if key.startswith("$"):
                return mark(f"{key}: {txt(uv)}")
            colref = self.col(m, key, ref)
        # an operator object: { [Op.gt]: 3, [Op.lt]: 9 }
        if uv.type in ("object", "identifier"):
            obj = self.read(uv) if uv.type == "object" or not self.is_list(uv) else None
            if obj is not None and obj[0] and all(k2.startswith("$") for k2, _ in obj[0]):
                parts = [self.op(colref, k2[1:], v2, m, ref) for k2, v2 in obj[0]] + [mark(x) for x in obj[1]]
                return " AND ".join(p for p in parts if p)
            if obj is not None and uv.type == "object" and obj[0]:
                return mark(f"{key}: {txt(uv)}")        # a JSON attribute's nested keys
        if uv.type == "array" or self.is_list(uv):
            return f"{colref} IN ({o.in_list(uv)})"
        lit = o.literal(uv)
        if lit == "NULL":
            return f"{colref} IS NULL"
        return f"{colref} = {self.value(uv)}"

    def aliased_column(self, path: list[str]) -> str:
        alias = path[-2] if len(path) > 1 else ""
        target = self.aliases.get(alias)
        return target.column(path[-1]) if target is not None else path[-1]

    def op(self, colref: str, op: str, v: Node, m: Model, ref: str | None) -> str:
        uv = unwrap(v)
        lit = o.literal(uv)
        if op in ("in", "notIn"):
            return f"{colref} {'NOT IN' if op == 'notIn' else 'IN'} ({o.in_list(uv)})"
        if op in ("is", "not"):
            if lit in ("NULL", "TRUE", "FALSE"):
                return f"{colref} IS {'NOT ' if op == 'not' else ''}{lit}"
            return f"{colref} {'<>' if op == 'not' else 'IS'} {self.value(uv)}"
        if op == "ne" and lit == "NULL":
            return f"{colref} IS NOT NULL"
        if op == "eq" and lit == "NULL":
            return f"{colref} IS NULL"
        if op in ("between", "notBetween"):
            items = o.array_items(uv)
            if items and len(items) == 2:
                return f"{colref} {'NOT ' if op == 'notBetween' else ''}BETWEEN {self.value(items[0])} AND {self.value(items[1])}"
            return f"{colref} {'NOT ' if op == 'notBetween' else ''}BETWEEN {mark_node(uv)} AND {mark_node(uv)}"
        if op in LIKE_WRAP:
            s = o.string_value(uv)
            pre, post = LIKE_WRAP[op]
            return f"{colref} LIKE " + (o.sql_string(pre + s + post) if s is not None else self.value(uv))
        if op in ("any", "all"):
            return f"{colref} = {op.upper()} ({self.value(uv)})"
        if op in ("or", "and"):
            items = o.array_items(uv)
            if items is not None:
                parts = [f"{colref} = {self.value(i)}" if o.literal(i) != "NULL" else f"{colref} IS NULL" for i in items]
                return "(" + f" {op.upper()} ".join(parts) + ")" if parts else ""
            obj = self.read(uv)
            if obj is not None:
                parts = [self.op(colref, k[1:], vv, m, ref) for k, vv in obj[0] if k.startswith("$")]
                return "(" + f" {op.upper()} ".join(parts) + ")" if parts else ""
            return mark(f"{colref} {op} {txt(uv)}")
        if op == "col":
            s = o.string_value(uv)
            return f"{colref} = " + (".".join(self.q(p) for p in s.split(".")) if s else mark_node(uv))
        sym = OPS.get(op)
        if sym is None:
            return mark(f"{colref} {op} {txt(uv)}")
        if sym in ("ILIKE", "NOT ILIKE") and self.engine == "mysql":
            sym = sym.replace("ILIKE", "LIKE")
        return f"{colref} {sym} {self.value(uv)}"

    # -- options ---------------------------------------------------------------------------------------------------
    def attributes(self, node: Node | None, m: Model, ref: str | None) -> list[str]:
        node = unwrap(node)
        every = [self.col(m, a, ref) for a in m.columns]
        if node is None:
            return every or ["*"]
        items = o.array_items(node)
        if items is not None:
            return [self.attribute(i, m, ref) for i in items] or every
        obj = self.read(node)
        if obj is not None:
            inc, exc = self.get(obj, "include"), self.get(obj, "exclude")
            cols = list(every)
            if exc is not None:
                drop = [o.string_value(i) for i in (o.array_items(exc) or [])]
                if o.array_items(exc) is None:
                    self.lower(1, "excluded attributes chosen at run time")
                cols = [self.col(m, a, ref) for a in m.columns if a not in drop]
            if inc is not None:
                cols += [self.attribute(i, m, ref) for i in (o.array_items(inc) or [])]
            return cols or ["*"]
        self.lower(1, "attribute list chosen at run time")
        return [mark_node(node)]

    def attribute(self, node: Node, m: Model, ref: str | None) -> str:
        s = o.string_value(node)
        if s is not None:
            return self.col(m, s, ref)
        items = o.array_items(node)
        if items and len(items) == 2 and o.string_value(items[1]):
            inner = o.string_value(items[0])
            e = self.col(m, inner, ref) if inner is not None else self.expr(items[0])
            return f"{e} AS {self.q(o.string_value(items[1]))}"
        return mark_node(node)

    def order(self, node: Node | None, m: Model, ref: str | None) -> list[str]:
        node = unwrap(node)
        if node is None:
            return []
        items = o.array_items(node)
        if items is None:
            if node.type == "call_expression":
                return [self.expr(node)]
            self.lower(1, "order chosen at run time")
            return [mark_node(node)]
        out = []
        for it in items:
            s = o.string_value(it)
            if s is not None:
                out.append(self.col(m, s, ref))
                continue
            parts = o.array_items(it)
            if parts is None:
                out.append(self.expr(it))
                continue
            direction = ""
            if parts and o.string_value(parts[-1]) and o.string_value(parts[-1]).upper().replace(" NULLS", "").split()[0] in ("ASC", "DESC"):
                direction = " " + o.string_value(parts[-1]).upper()
                parts = parts[:-1]
            if len(parts) == 1:
                s = o.string_value(parts[0])
                out.append((self.col(m, s, ref) if s is not None else self.expr(parts[0])) + direction)
            elif len(parts) >= 2 and o.string_value(parts[-1]) is not None:
                # [Assoc, "column"] / [{ model, as }, "column"] / ["assoc", "column"]
                alias = o.string_value(parts[-2])
                if alias is None:
                    t = unwrap(parts[-2])
                    alias = txt(t) if t is not None and t.type == "identifier" else ""
                    a = next((k for k, v in self.aliases.items() if v.cls == alias), "")
                    alias = a or alias
                target = self.aliases.get(alias)
                c = target.column(o.string_value(parts[-1])) if target else o.string_value(parts[-1])
                out.append(f"{self.q(alias)}.{self.q(c)}{direction}" if alias else mark_node(it))
            else:
                out.append(mark_node(it) + direction)
        return out

    def num(self, node: Node | None) -> str | None:
        node = unwrap(node)
        if node is None or o.is_undefined(node):
            return None
        return o.value(node)

    # -- include ---------------------------------------------------------------------------------------------------
    def includes(self, node: Node | None, m: Model, ref: str, depth: int = 0) -> None:
        node = unwrap(node)
        if node is None or depth > o.SETTINGS["orm_max_relation_depth"]:
            return
        items = o.array_items(node)
        if items is None:
            items = [node]
        for it in items:
            self.include(it, m, ref, depth)

    def include(self, it: Node, m: Model, ref: str, depth: int) -> None:
        it = unwrap(it)
        target, alias, opts = None, "", None
        if it is None:
            return
        if it.type == "identifier" and it.text.decode() in self.lib.by_class:
            target = self.lib.model(txt(it), self.f.rel)
        elif o.string_value(it) is not None:
            alias = o.string_value(it)
        else:
            opts = self.read(it)
            if opts is None:
                self.lower(1, f"include {o.norm_expr(txt(it))[:50]} not translated")
                return
            mnode = unwrap(self.get(opts, "model"))
            if mnode is not None and mnode.type == "call_expression":
                mt = txt(mnode)
                if ".scope(" in mt:
                    self.lower(1, f"include scope {o.norm_expr(mt)[:50]} not applied")
                mfn = unwrap(mnode.child_by_field_name("function"))
                mnode = unwrap(mfn.child_by_field_name("object")) if mfn is not None and mfn.type == "member_expression" else None
            if mnode is not None:
                target = self.lib.model(txt(mnode).split(".")[-1], self.f.rel)
            alias = o.string_value(self.get(opts, "as")) or o.string_value(self.get(opts, "association")) or ""
        assoc = m.assocs.get(alias) if alias else None
        if assoc is None and target is not None:
            cands = [a for a in m.assocs.values() if a["target"] == target.cls]
            assoc = cands[0] if len(cands) == 1 else None
        if assoc is not None and target is None:
            target = self.lib.model(assoc["target"], m.rel)
        if assoc is None or target is None:
            self.lower(1, f"include {o.norm_expr(txt(it))[:50]} not translated (association not visible)")
            return
        alias = alias or assoc["as"]
        self.aliases[alias] = target
        a = self.q(alias)
        where = self.where(self.get(opts, "where"), target, a) if opts else []
        required = _bool(self.get(opts, "required")) if opts else None
        if required is None:
            required = bool(where)
        paranoid = target.paranoid and (_bool(self.get(opts, "paranoid")) is not False if opts else True)
        if paranoid:
            where.append(f"{a}.{self.q(target.column(target.deleted_at))} IS NULL")
        separate = opts is not None and _bool(self.get(opts, "separate")) is True and assoc["kind"] == "hasMany"
        kind = "INNER JOIN" if required else "LEFT OUTER JOIN"
        fk = assoc["fk"]
        if assoc["kind"] == "belongsTo":
            on = f"{a}.{self.q(target.pk_column())} = {ref}.{self.q(m.column(fk))}"
        elif assoc["kind"] in ("hasMany", "hasOne"):
            if separate:
                cols = self.attributes(self.get(opts, "attributes"), target, None)
                w = [f"{self.q(target.column(fk))} IN ({mark(m.cls + '.' + m.pk_column() + ' list')})"] + \
                    [p.replace(a + ".", "") for p in where]
                order = self.order(self.get(opts, "order"), target, None)
                sql = f"SELECT {', '.join(cols)} FROM {self.q(target.table)} WHERE " + " AND ".join(w)
                if order:
                    sql += " ORDER BY " + ", ".join(order)
                self.separate.append(sql)
                return
            on = f"{a}.{self.q(target.column(fk))} = {ref}.{self.q(m.pk_column())}"
        else:
            through = self.lib.model(assoc["through"], m.rel)
            other = assoc["other"] or _lower_first(target.model_name or target.cls) + "Id"
            if through is None:
                self.lower(1, f"include {alias}: join model {assoc['through']} not visible")
                return
            j = self.q(alias + "->" + through.cls)
            self.joins.append(f"{kind} {self.q(through.table)} AS {j} ON {j}.{self.q(through.column(fk))} = {ref}.{self.q(m.pk_column())}")
            on = f"{a}.{self.q(target.pk_column())} = {j}.{self.q(through.column(other))}"
        self.joins.append(f"{kind} {self.q(target.table)} AS {a} ON " + " AND ".join([on] + where))
        attrs = self.attributes(self.get(opts, "attributes") if opts else None, target, a)
        self.join_cols += [f"{c} AS {self.q(alias + '.' + c.split('.')[-1].strip(chr(34)))}" if c.startswith(a + ".") else c
                           for c in attrs]
        if opts is not None and self.get(opts, "include") is not None:
            self.includes(self.get(opts, "include"), target, a, depth + 1)

    # -- statements -------------------------------------------------------------------------------------------------
    def soft(self, preds: list[str], opts, ref: str | None) -> list[str]:
        if self.m.paranoid and self.m.deleted_at and not (opts is not None and _bool(self.get(opts, "paranoid")) is False):
            return preds + [f"{self.col(self.m, self.m.deleted_at, ref)} IS NULL"]
        return preds

    def select(self, opts, *, limit1: bool = False, pk: Node | None = None, count: str | None = None) -> str:
        m = self.m
        table = self.q(m.table)
        if opts is not None:
            self.includes(self.get(opts, "include"), m, table)
        ref = table if self.joins else None
        preds = []
        if pk is not None:
            preds.append(f"{self.col(m, m.pk[0] if m.pk else 'id', ref)} = {self.value(pk)}")
        if opts is not None:
            preds += self.where(self.get(opts, "where"), m, ref)
            if opts[1]:
                self.lower(1, "options built at run time: " + ", ".join(opts[1])[:80])
        preds = self.soft(preds, opts, ref)
        if count is not None:
            cols = [count]
        else:
            cols = self.attributes(self.get(opts, "attributes") if opts else None, m, ref) + self.join_cols
        sql = f"SELECT {', '.join(cols)} FROM {table}"
        if self.joins:
            sql += " " + " ".join(self.joins)
        if preds:
            sql += " WHERE " + " AND ".join(preds)
        if opts is not None:
            group = unwrap(self.get(opts, "group"))
            if group is not None:
                items = o.array_items(group)
                g = [self.col(m, o.string_value(i), ref) if o.string_value(i) else self.expr(i) for i in items] if items is not None \
                    else ([self.col(m, o.string_value(group), ref)] if o.string_value(group) else [mark_node(group)])
                sql += " GROUP BY " + ", ".join(g)
            having = self.get(opts, "having")
            if having is not None:
                h = self.where(having, m, ref)
                if h:
                    sql += " HAVING " + " AND ".join(h)
            if count is None:
                order = self.order(self.get(opts, "order"), m, ref)
                if order:
                    sql += " ORDER BY " + ", ".join(order)
                lim = self.num(self.get(opts, "limit"))
                if lim is None and limit1:
                    lim = "1"
                if lim is not None:
                    sql += f" LIMIT {lim}"
                off = self.num(self.get(opts, "offset"))
                if off is not None:
                    sql += f" OFFSET {off}"
                lock = self.get(opts, "lock")
                if lock is not None and txt(unwrap(lock)) not in ("false", "undefined"):
                    sql += " FOR UPDATE"
        elif limit1:
            sql += " LIMIT 1"
        return sql

    def values(self, node: Node | None) -> tuple[list[str], list[str]]:
        obj = self.read(node)
        m = self.m
        if obj is None:
            self.lower(0, "values object built at run time: columns are every attribute of the model")
            cols = [a for a in m.columns if a not in (m.deleted_at,)]
            return [self.q(m.column(a)) for a in cols], [mark(f"{txt(node)}.{a}") for a in cols]
        cols, vals = [], []
        for k, v in obj[0]:
            if k.startswith("$") or o.is_undefined(v):
                continue
            if k in m.assocs and k not in m.columns:
                continue
            if k not in m.columns:
                self.lower(1, f"`{k}` is not a known attribute of {m.cls}")
            cols.append(self.q(m.column(k)))
            vals.append(self.value(v))
        for x in obj[1]:
            self.lower(1, "values set at run time: " + x[:60])
        return cols, vals

    def stamp(self, cols: list[str], vals: list[str], *, created: bool) -> None:
        m = self.m
        if not m.timestamps:
            return
        names = ([m.created_at] if created else []) + [m.updated_at]
        for n in names:
            c = self.q(m.column(n))
            if c not in cols:
                cols.append(c)
                vals.append(mark("now"))

    def insert(self, node: Node | None, *, many: bool = False, opts=None) -> str:
        m = self.m
        source = node
        if many:
            items = o.array_items(node)
            if items:
                source = items[0]
                if len(items) > 1:
                    self.notes.append(f"{len(items)} rows")
            else:
                self.notes.append("one row shown of a list built at run time")
                self.lower(1, "rows built at run time")
                source = None
        cols, vals = self.values(source) if source is not None else self.values_unknown(node)
        self.stamp(cols, vals, created=True)
        if m.pk and self.q(m.pk_column()) not in cols and m.pk_column() == "id":
            cols.insert(0, self.q("id"))
            vals.insert(0, mark("default id"))
        sql = f"INSERT INTO {self.q(m.table)} ({', '.join(cols)}) VALUES ({', '.join(vals)})"
        if opts is not None and _bool(self.get(opts, "ignoreDuplicates")):
            sql += " ON CONFLICT DO NOTHING"
        upd = unwrap(self.get(opts, "updateOnDuplicate")) if opts is not None else None
        if upd is not None:
            names = [o.string_value(i) for i in (o.array_items(upd) or [])]
            if names and all(names):
                sets = ", ".join(f"{self.q(m.column(n))} = EXCLUDED.{self.q(m.column(n))}" for n in names)
                sql += f" ON CONFLICT ({self.q(m.pk_column())}) DO UPDATE SET {sets}"
        if self.engine in ("postgres", ""):
            sql += " RETURNING *"
        return sql

    def values_unknown(self, node: Node | None) -> tuple[list[str], list[str]]:
        m = self.m
        cols = [a for a in m.columns if a not in (m.deleted_at,)]
        return [self.q(m.column(a)) for a in cols], [mark(f"{txt(node)}.{a}") for a in cols]

    def update(self, values: Node | None, opts) -> str:
        m = self.m
        cols, vals = self.values(values)
        self.stamp(cols, vals, created=False)
        sets = ", ".join(f"{c} = {v}" for c, v in zip(cols, vals))
        preds = self.where(self.get(opts, "where"), m, None) if opts is not None else []
        preds = self.soft(preds, opts, None)
        sql = f"UPDATE {self.q(m.table)} SET {sets}"
        if preds:
            sql += " WHERE " + " AND ".join(preds)
        return sql

    def destroy(self, opts, preds: list[str] | None = None) -> str:
        m = self.m
        if preds is None:
            preds = self.where(self.get(opts, "where"), m, None) if opts is not None else []
            if opts is None or self.get(opts, "where") is None:
                if not _bool(self.get(opts, "truncate") if opts else None):
                    self.lower(1, "destroy without a where")
        force = opts is not None and _bool(self.get(opts, "force"))
        if m.paranoid and m.deleted_at and not force:
            preds = preds + [f"{self.q(m.column(m.deleted_at))} IS NULL"]
            return f"UPDATE {self.q(m.table)} SET {self.q(m.column(m.deleted_at))} = {mark('now')}" + \
                (" WHERE " + " AND ".join(preds) if preds else "")
        return f"DELETE FROM {self.q(m.table)}" + (" WHERE " + " AND ".join(preds) if preds else "")

    def by_pk(self) -> str:
        m = self.m
        recv = unwrap(unwrap(self.call.child_by_field_name("function")).child_by_field_name("object"))
        who = "this" if recv is not None and recv.type == "this" else txt(recv)
        return f"{self.q(m.pk_column())} = {mark(who + '.' + (m.pk[0] if m.pk else 'id'))}"

    def run(self) -> list:
        args, m = self.args, self.m
        method = self.method
        out: list[str] = []
        if self.instance:
            opts = None
            if method == "save":
                opts = self.read(args[0]) if args else None
                fields = o.array_items(self.get(opts, "fields")) if opts is not None and self.get(opts, "fields") is not None else None
                assigned = self.assigned()
                names = [o.string_value(x) for x in fields] if fields else assigned
                names = [n for n in (names or []) if n]
                if names:
                    sets = [f"{self.q(m.column(n))} = {mark('value of ' + n)}" for n in dict.fromkeys(names)]
                    if not fields:
                        self.notes.append("columns assigned before the call")
                else:
                    sets = [f"{mark('changed attributes')} = {mark('values')}"]
                    self.lower(1, "changed attributes known only at run time (an INSERT when the instance is new)")
                if m.timestamps:
                    sets.append(f"{self.q(m.column(m.updated_at))} = {mark('now')}")
                out.append(f"UPDATE {self.q(m.table)} SET {', '.join(sets)} WHERE {self.by_pk()}")
            elif method == "update":
                cols, vals = self.values(args[0] if args else None)
                self.stamp(cols, vals, created=False)
                out.append(f"UPDATE {self.q(m.table)} SET {', '.join(f'{c} = {v}' for c, v in zip(cols, vals))} WHERE {self.by_pk()}")
            elif method == "destroy":
                opts = self.read(args[0]) if args else None
                out.append(self.destroy(opts, [self.by_pk()]))
            elif method == "reload":
                cols = [self.col(m, a, None) for a in m.columns] or ["*"]
                out.append(f"SELECT {', '.join(cols)} FROM {self.q(m.table)} WHERE {self.by_pk()} LIMIT 1")
            elif method in ("increment", "decrement"):
                out.append(self.incr(args[0] if args else None, args[1] if len(args) > 1 else None, [self.by_pk()]))
            elif method == "restore":
                if not m.paranoid:
                    return []
                out.append(f"UPDATE {self.q(m.table)} SET {self.q(m.column(m.deleted_at))} = NULL WHERE {self.by_pk()}")
            return self.sites(out)
        if method in ("findAll", "findOne", "findAndCountAll", "aggregate"):
            if method == "aggregate":
                return []
            opts = self.opts(args[0] if args else None)
            if opts is False:
                return []
            if method == "findAndCountAll":
                count_sql = Call(self.lib, self.f, self.call, m, "count", args, self.sink, False, self.notes).select(
                    opts, count="count(*) AS " + self.q("count"))
                out.append(count_sql)
            out.append(self.select(opts, limit1=method == "findOne"))
            out += self.separate
        elif method == "findByPk":
            if not args:
                return []
            opts = self.opts(args[1] if len(args) > 1 else None)
            if opts is False:
                return []
            out.append(self.select(opts, pk=args[0]))
            out += self.separate
        elif method in ("findOrCreate", "findOrBuild", "findCreateFind"):
            opts = self.opts(args[0] if args else None)
            if opts in (None, False):
                return []
            out.append(self.select(opts, limit1=True))
            if method != "findOrBuild":
                where = self.read(self.get(opts, "where"))
                defaults = self.read(self.get(opts, "defaults"))
                entries = (where[0] if where else []) + (defaults[0] if defaults else [])
                cols, vals = [], []
                for k, v in entries:
                    if k.startswith("$") or o.is_undefined(v):
                        continue
                    c = self.q(m.column(k))
                    if c not in cols:
                        cols.append(c)
                        vals.append(self.value(v))
                self.stamp(cols, vals, created=True)
                if cols:
                    out.append(f"INSERT INTO {self.q(m.table)} ({', '.join(cols)}) VALUES ({', '.join(vals)})" +
                               (" RETURNING *" if self.engine in ("postgres", "") else ""))
        elif method in ("count", "sum", "max", "min"):
            if method == "count":
                opts = self.opts(args[0] if args else None)
                if opts is False:
                    return []
                distinct = opts is not None and _bool(self.get(opts, "distinct"))
                colnode = self.get(opts, "col") if opts is not None else None
                target = self.col(m, o.string_value(colnode), None) if colnode is not None and o.string_value(colnode) else "*"
                if distinct and target == "*":
                    target = self.col(m, m.pk[0] if m.pk else "id", self.q(m.table))
                agg = f"count({'DISTINCT ' if distinct else ''}{target}) AS {self.q('count')}"
            else:
                if not args:
                    return []
                field = o.string_value(args[0])
                opts = self.opts(args[1] if len(args) > 1 else None)
                if opts is False:
                    return []
                agg = f"{method.upper()}({self.col(m, field, None) if field else mark_node(args[0])}) AS {self.q(method)}"
            out.append(self.select(opts, count=agg))
        elif method == "create":
            opts = self.opts(args[1] if len(args) > 1 else None)
            out.append(self.insert(args[0] if args else None, opts=opts or None))
        elif method == "bulkCreate":
            opts = self.opts(args[1] if len(args) > 1 else None)
            out.append(self.insert(args[0] if args else None, many=True, opts=opts or None))
        elif method == "upsert":
            if not args:
                return []
            cols, vals = self.values(args[0])
            self.stamp(cols, vals, created=True)
            sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != self.q(m.pk_column()))
            sql = f"INSERT INTO {self.q(m.table)} ({', '.join(cols)}) VALUES ({', '.join(vals)}) ON CONFLICT ({self.q(m.pk_column())}) "
            sql += f"DO UPDATE SET {sets}" if sets else "DO NOTHING"
            if self.engine in ("postgres", ""):
                sql += " RETURNING *"
            out.append(sql)
        elif method == "update":
            if len(args) < 2:
                return []
            opts = self.opts(args[1])
            if opts in (None, False):
                return []
            out.append(self.update(args[0], opts))
        elif method == "destroy":
            opts = self.opts(args[0] if args else None)
            if opts is False:
                return []
            out.append(self.destroy(opts))
        elif method in ("increment", "decrement"):
            opts = self.opts(args[1] if len(args) > 1 else None)
            if opts in (None, False):
                return []
            preds = self.where(self.get(opts, "where"), m, None)
            out.append(self.incr(args[0] if args else None, args[1], preds))
        elif method == "restore":
            if not m.paranoid:
                return []
            opts = self.opts(args[0] if args else None)
            if opts is False:
                return []
            preds = self.where(self.get(opts, "where"), m, None) if opts is not None else []
            out.append(f"UPDATE {self.q(m.table)} SET {self.q(m.column(m.deleted_at))} = NULL" + (" WHERE " + " AND ".join(preds) if preds else ""))
        elif method == "truncate":
            out.append(f"TRUNCATE {self.q(m.table)}")
        return self.sites(out)

    def opts(self, node: Node | None):
        """The options object; None when there is none, False when one is given but cannot be read."""
        node = unwrap(node)
        if node is None or o.is_undefined(node):
            return None
        got = self.read(node)
        if got is None:
            self.lower(0, "options object built at run time")
            return ([], [txt(node)])
        return got

    def incr(self, fields: Node | None, by_opts: Node | None, preds: list[str]) -> str:
        m = self.m
        sign = "+" if self.method == "increment" else "-"
        by = "1"
        opts = self.read(by_opts) if by_opts is not None else None
        if opts is not None and self.get(opts, "by") is not None:
            by = self.value(self.get(opts, "by"))
        sets = []
        s = o.string_value(fields)
        items = o.array_items(fields)
        obj = self.read(fields) if s is None and items is None else None
        if s is not None:
            sets = [f"{self.q(m.column(s))} = {self.q(m.column(s))} {sign} {by}"]
        elif items is not None:
            sets = [f"{self.q(m.column(o.string_value(i)))} = {self.q(m.column(o.string_value(i)))} {sign} {by}" for i in items if o.string_value(i)]
        elif obj is not None:
            sets = [f"{self.q(m.column(k))} = {self.q(m.column(k))} {sign} {self.value(v)}" for k, v in obj[0]]
        if not sets:
            sets = [f"{mark(txt(fields))} = {mark(txt(fields))} {sign} {by}"]
        if m.timestamps:
            sets.append(f"{self.q(m.column(m.updated_at))} = {mark('now')}")
        sql = f"UPDATE {self.q(m.table)} SET {', '.join(sets)}"
        if preds:
            sql += " WHERE " + " AND ".join(preds)
        return sql

    def assigned(self) -> list[str]:
        """`doc.title = x` before `doc.save()` in the same function: the attributes the save writes."""
        recv = unwrap(unwrap(self.call.child_by_field_name("function")).child_by_field_name("object"))
        name = "this" if recv is not None and recv.type == "this" else txt(recv)
        func = next(iter(self.f._scopes(self.call)), None)
        if func is None:
            return []
        out = []
        stack = [func]
        budget = o.SETTINGS["orm_max_chain_statements"] * 50
        while stack and budget > 0:
            n = stack.pop()
            budget -= 1
            if n.start_byte > self.call.start_byte:
                continue
            if n.type == "assignment_expression":
                left = n.child_by_field_name("left")
                if left is not None and left.type == "member_expression" and txt(left.child_by_field_name("object")) == name:
                    prop = txt(left.child_by_field_name("property"))
                    if prop in self.m.columns:
                        out.append((n.start_byte, prop))
            if n is not func and n.type in o.FUNC_TYPES:
                continue
            stack.extend(n.children)
        return [p for _b, p in sorted(out)]

    def sites(self, statements: list[str]) -> list:
        if self.method in ("findOne", "findAll") and any("hasMany" == a["kind"] for a in self.m.assocs.values()) and self.joins and \
                re.search(r" LIMIT ", statements[-1] if statements else ""):
            self.lower(1, "LIMIT with an included association: Sequelize moves the base table into a subquery")
        confidence = o.CONFIDENCE[self.level]
        out = []
        expr = self.args[0] if self.args else None
        for sql in statements:
            site = o.make_site(self.f, self.call, self.sink, self.engine, sql, expr, library=NAME, table=self.m.table,
                               operation=self.method, confidence=confidence, notes=self.notes)
            site.orm["mechanism"] = "orm_api_in_loop" if site.in_loop else MECHANISM
            out.append(site)
        return out
