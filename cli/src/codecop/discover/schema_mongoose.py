"""Mongoose models as tables: one table per collection, its fields and the indexes the code declares.

Read: `new Schema({...}, options)` (also `new mongoose.Schema`, sub-schemas by name, inline sub-documents, arrays),
`mongoose.model("Name", schema, collection?)` / `model(...)` / `mongoose.models.Name || mongoose.model(...)`,
`schema.index(keys, options)`, the field options `index`, `unique`, `sparse`, `expires`, `text`, `ref`, `enum`,
`maxlength`, the schema options `collection` and `timestamps`, and how the model is exported.

NestJS: `@Schema(options)` classes with `@Prop(options)` fields (the option `type`, else the field's TypeScript type),
`SchemaFactory.createForClass(X)`, `MongooseModule.forFeature([{ name, schema, collection }])`, and a model built by a
function named for one (`connection.model(NAME, schema)`, `getModel(conn, NAME, schema)`). Names and collections given
as constants are followed (`collection: USERS_COLLECTION`, `name: User.name`), across files. A schema with a collection
option, or a decorated class, is a collection even when no model of it is visible. The plain driver's
`db.collection(name).createIndex(keys, options)` / `createIndexes([...])` declare indexes on that collection; a
collection known only from them is a table of its index fields (`schema_source` "code_indexes"), completed from its
statements later. Two schemas of one collection (an API's and a worker's) are one table: fields and indexes joined.

A column is `{name, type}` with Mongoose's type word; nested paths are dotted and arrays end in `[]` (`tags[]`,
`items[].sku`); `ref` (the referenced collection) and `enum` are kept when declared. An index is `{name, columns,
unique}` plus `desc` (descending columns), `method` (text / 2dsphere / 2d / hashed), `sparse`, `ttl_seconds` and
`where` (the partialFilterExpression as JSON text) when declared; its columns are MongoDB key paths (`items.sku`).
Collection name: the `collection` option, else the model's third argument, else Mongoose's plural of the model name.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node, Parser

HINT = re.compile(rb"\bSchema\b|\bmodel\s*[<(]|\.createIndex(?:es)?\s*\(|\bforFeature\s*\(")
MONGOOSE = re.compile(rb"""(?:from\s+|require\s*\(\s*)['"](?:mongoose|@nestjs/mongoose|mongodb)['"]""")
_TS_TYPES = {"string": "String", "number": "Number", "boolean": "Boolean", "Date": "Date", "bigint": "BigInt",
             "Buffer": "Buffer", "ObjectId": "ObjectId", "Decimal128": "Decimal128", "UUID": "UUID"}
TYPE_WORDS = {"String", "Number", "Date", "Boolean", "Buffer", "ObjectId", "Mixed", "Decimal128", "Map", "Array",
              "UUID", "BigInt", "Double", "Int32", "Object", "Subdocument"}
INDEX_METHODS = {"text", "2dsphere", "2d", "hashed", "geoHaystack"}

# mongoose-legacy-pluralize, which Mongoose applies to a model name when no collection is given
_PLURAL = [(re.compile(p, re.I), r) for p, r in (
    (r"(m)an$", r"\1en"), (r"(pe)rson$", r"\1ople"), (r"(child)$", r"\1ren"), (r"^(ox)$", r"\1en"),
    (r"(ax|test)is$", r"\1es"), (r"(octop|vir)us$", r"\1i"), (r"(alias|status)$", r"\1es"), (r"(bu)s$", r"\1ses"),
    (r"(buffal|tomat|potat)o$", r"\1oes"), (r"([ti])um$", r"\1a"), (r"sis$", "ses"),
    (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"), (r"(hive)$", r"\1s"), (r"([^aeiouy]|qu)y$", r"\1ies"),
    (r"(x|ch|ss|sh)$", r"\1es"), (r"(matr|vert|ind)ix|ex$", r"\1ices"), (r"([m|l])ouse$", r"\1ice"),
    (r"(kn|w|l)ife$", r"\1ives"), (r"(quiz)$", r"\1zes"), (r"s$", "s"), (r"([^a-z])$", r"\1"), (r"$", "s"))]
_UNCOUNTABLE = {"advice", "energy", "excretion", "digestion", "cooperation", "health", "justice", "labour", "machinery",
                "equipment", "information", "pollution", "sewage", "paper", "money", "species", "series", "rain",
                "rice", "fish", "sheep", "moose", "deer", "news", "expertise", "status", "media"}


def pluralize(name: str) -> str:
    low = name.lower()
    if low in _UNCOUNTABLE or low in ("system.profile", "system.indexes"):
        return low
    for rx, rep in _PLURAL:
        if rx.search(low):
            return rx.sub(rep, low)
    return low


def _txt(n: Node | None) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _unwrap(n: Node | None) -> Node | None:
    while n is not None and n.type in ("parenthesized_expression", "as_expression", "satisfies_expression",
                                       "non_null_expression", "await_expression", "type_assertion") and n.named_children:
        n = n.named_children[-1] if n.type == "type_assertion" else n.named_children[0]
    return n


def _str(n: Node | None) -> str | None:
    n = _unwrap(n)
    if n is None:
        return None
    if n.type == "string" or (n.type == "template_string" and not any(c.type == "template_substitution" for c in n.children)):
        from .typescript import decode_string
        return decode_string(n)
    return None


def _args(call: Node) -> list[Node]:
    a = call.child_by_field_name("arguments")
    return [c for c in a.named_children if c.type != "comment"] if a is not None else []


def _pairs_of_one(c: Node) -> list[tuple[str, Node]]:
    if c.type == "pair":
        k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
        if k is not None and v is not None and k.type != "computed_property_name":
            key = _str(k)
            return [(key if key is not None else _txt(k), v)]
    elif c.type == "shorthand_property_identifier":
        return [(_txt(c), c)]
    return []


def _pairs(obj: Node | None) -> list[tuple[str, Node]]:
    out = []
    for c in (obj.named_children if obj is not None and obj.type == "object" else ()):
        out.extend(_pairs_of_one(c))
    return out


def number(n: Node | None) -> float | None:
    """A number literal or arithmetic on literals (`60 * 60 * 24 * 90`)."""
    n = _unwrap(n)
    if n is None:
        return None
    if n.type == "number":
        try:
            return float(_txt(n).replace("_", ""))
        except ValueError:
            return None
    if n.type == "unary_expression" and _txt(n)[:1] == "-" and n.named_children:
        v = number(n.named_children[0])
        return -v if v is not None else None
    if n.type == "binary_expression":
        a, b = number(n.child_by_field_name("left")), number(n.child_by_field_name("right"))
        op = _txt(n.child_by_field_name("operator"))
        if a is None or b is None:
            return None
        return {"*": a * b, "+": a + b, "-": a - b, "/": a / b if b else None}.get(op)
    return None


def _num(v: float) -> int | float:
    return int(v) if float(v).is_integer() else v


_MS = {"ms": 0.001, "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "m": 60, "min": 60, "mins": 60,
       "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600, "d": 86400,
       "day": 86400, "days": 86400, "w": 604800, "week": 604800, "weeks": 604800, "y": 31557600, "year": 31557600,
       "years": 31557600}


def seconds(n: Node | None) -> int | None:
    """`expires` / `expireAfterSeconds`: a number of seconds, or a string in the `ms` package's form ("90d")."""
    v = number(n)
    if v is not None:
        return int(v)
    s = _str(n)
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*", s or "")
    if not m:
        return None
    unit = m.group(2).lower() or "ms"
    return int(float(m.group(1)) * _MS[unit]) if unit in _MS else None


def literal_json(n: Node | None, consts: dict[str, Node] | None = None, depth: int = 0):
    """A literal as JSON (objects, arrays, strings, numbers, booleans, null, regexes); a name or expression is a
    run-time part `«text»`."""
    n = _unwrap(n)
    if n is None or depth > 12:
        return None
    s = _str(n)
    if s is not None:
        return s
    v = number(n)
    if v is not None:
        return _num(v)
    if n.type in ("true", "false"):
        return n.type == "true"
    if n.type in ("null", "undefined"):
        return None
    if n.type == "object":
        return {k: literal_json(v, consts, depth + 1) for k, v in _pairs(n)}
    if n.type == "array":
        return [literal_json(c, consts, depth + 1) for c in n.named_children if c.type != "comment"]
    if n.type == "identifier" and consts and _txt(n) in consts:
        return literal_json(consts[_txt(n)], None, depth + 1)
    return "«" + " ".join(_txt(n).split())[:80] + "»"


def _type_word(n: Node | None) -> str:
    """`String`, `Schema.Types.ObjectId`, `mongoose.Types.Mixed`, `"string"` -> Mongoose's type word ("" if not one)."""
    n = _unwrap(n)
    if n is None:
        return ""
    s = _str(n)
    text = s if s is not None else _txt(n)
    last = text.rsplit(".", 1)[-1].strip()
    for w in TYPE_WORDS:
        if last.lower() == w.lower():
            return "Mixed" if w == "Object" else w
    if n.type == "object" and not n.named_children:
        return "Mixed"
    return ""


@dataclass
class MSchema:
    rel: str
    line: int
    var: str
    fields: list[dict] = field(default_factory=list)       # {name, type, ref?, enum?, maxlength?}
    indexes: list[dict] = field(default_factory=list)
    timestamps: tuple[str, str] = ("", "")
    collection: str = ""
    subs: list[tuple[str, str]] = field(default_factory=list)   # (path prefix, schema variable): expanded later
    collection_ref: str = ""                     # the collection option as a name to follow (a constant)
    cls: str = ""                                # the decorated class (NestJS `@Schema()`)


@dataclass
class MModel:
    name: str
    rel: str
    line: int
    var: str = ""
    schema: MSchema | None = None
    schema_ref: tuple[str, str] = ("", "")       # (file, variable) of a schema read by name
    collection: str = ""
    collection_basis: str = ""                   # option | argument | plural
    exports: set[str] = field(default_factory=set)
    refs: dict[str, str] = field(default_factory=dict)   # field path -> referenced model name
    name_ref: str = ""                           # the model name as a name to follow (`USER_MODEL`, `User.name`)
    collection_ref: str = ""


def _decorators(n: Node) -> list[tuple[str, list[Node]]]:
    """(name, arguments) of the decorators on a class, a field or a parameter (`@Prop({...})`, `@Schema()`)."""
    nodes = [c for c in n.children if c.type == "decorator"]
    if n.type in ("class_declaration", "abstract_class_declaration") and n.parent is not None and n.parent.type == "export_statement":
        nodes += [c for c in n.parent.children if c.type == "decorator"]
    out = []
    for d in nodes:
        e = next((c for c in d.named_children), None)
        if e is not None and e.type == "call_expression":
            out.append((_txt(e.child_by_field_name("function")).rsplit(".", 1)[-1], _args(e)))
        elif e is not None:
            out.append((_txt(e).rsplit(".", 1)[-1], []))
    return out


def _name_like(n: Node | None) -> bool:
    n = _unwrap(n)
    return n is not None and (_str(n) is not None or n.type == "identifier" or
                              (n.type == "member_expression" and _txt(n.child_by_field_name("property")) == "name"))


class FileModels:
    """What one source file declares: schemas and models by variable, exports and imports."""

    def __init__(self, rel: str, src: bytes):
        from .typescript import language_for
        self.rel = rel
        self.schemas: dict[str, MSchema] = {}
        self.models: list[MModel] = []
        self.consts: dict[str, Node] = {}
        self.exports: dict[str, str] = {}          # exported name -> local name
        self.imports: dict[str, tuple[str, str]] = {}
        self.statics: dict[int, str] = {}          # function start byte -> schema variable (statics: `this` is the model)
        self.driver_indexes: list[tuple[str, str, dict]] = []     # (collection, or "", the name to follow, index)
        self.reexports: dict[str, tuple[str, str]] = {}           # name -> (module specifier, its name there)
        self.star_exports: list[str] = []
        self.tree = Parser(language_for(rel)).parse(src)
        self._read(self.tree.root_node)

    # -- walking ---------------------------------------------------------------------------------------------
    def _read(self, root: Node) -> None:
        news, models, calls, classes, factories = [], [], [], [], []
        stack = [root]
        while stack:
            n = stack.pop()
            t = n.type
            if t == "variable_declarator":
                name, val = n.child_by_field_name("name"), _unwrap(n.child_by_field_name("value"))
                if name is not None and name.type == "identifier" and val is not None:
                    self.consts.setdefault(_txt(name), val)
                    if val.type == "call_expression" and _txt(val.child_by_field_name("function")) == "require":
                        a = _args(val)
                        if a and _str(a[0]) is not None:
                            self.imports[_txt(name)] = (_str(a[0]), "*")
                    if val.type == "call_expression" and _txt(val.child_by_field_name("function")).endswith("createForClass"):
                        a = _args(val)
                        if a and _unwrap(a[0]) is not None and _unwrap(a[0]).type == "identifier":
                            factories.append((_txt(name), _txt(_unwrap(a[0])), n))
            elif t in ("class_declaration", "abstract_class_declaration"):
                classes.append(n)
            elif t == "public_field_definition":
                name, val = n.child_by_field_name("name"), _unwrap(n.child_by_field_name("value"))
                if name is not None and val is not None:
                    self.consts.setdefault("this." + _txt(name), val)
            elif t == "import_statement":
                self._import(n)
            elif t == "export_statement":
                self._export(n)
            elif t == "assignment_expression":
                self._assign(n)
            elif t == "new_expression" and self._is_schema_ctor(n.child_by_field_name("constructor")):
                news.append(n)
            elif t == "call_expression":
                calls.append(n)
            stack.extend(reversed(n.children))
        for n in news:
            self._schema(n)
        for n in classes:
            self._class_schema(n)
        for var, cls, n in factories:
            s = self.schemas.get(cls)
            if s is not None and s.cls:
                s.var, s.line = var, n.start_point[0] + 1
                self.schemas[var] = s
        for c in calls:
            fn = _unwrap(c.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                if fn is not None and fn.type == "identifier" and _txt(fn) == "model":
                    models.append((c, 0))
                elif fn is not None and fn.type == "identifier" and "model" in _txt(fn).lower():
                    self._model_helper(c, models)
                continue
            prop, obj = _txt(fn.child_by_field_name("property")), _unwrap(fn.child_by_field_name("object"))
            if prop == "model":
                models.append((c, 0))
            elif prop == "index" and obj is not None and obj.type == "identifier" and _txt(obj) in self.schemas:
                self._index_call(self.schemas[_txt(obj)], c)
            elif prop in ("static", "statics") and obj is not None and _txt(obj) in self.schemas:
                for a in _args(c):
                    self._mark_statics(a, _txt(obj))
            elif prop in ("forFeature", "forFeatureAsync"):
                self._for_feature(c)
            elif prop in ("createIndex", "createIndexes"):
                self._driver_index(c, obj, prop)
            elif "model" in prop.lower():
                self._model_helper(c, models)
        for c, at in models:
            self._model(c, at)

    def _model_helper(self, call: Node, models: list) -> None:
        """`getModel(conn, NAME, schema)`: a function named for a model, given a name and then a schema. An imported
        argument is a schema only if it resolves to one (`finish`): each such pair is a candidate, the rest dropped."""
        args = _args(call)
        for i in range(1, len(args)):
            a = _unwrap(args[i])
            if a is not None and a.type == "identifier" and (_txt(a) in self.schemas or _txt(a) in self.imports) \
                    and _name_like(args[i - 1]):
                models.append((call, i - 1))
                if _txt(a) in self.schemas:
                    return

    def _for_feature(self, call: Node) -> None:
        """`MongooseModule.forFeature([{ name: User.name, schema: UserSchema, collection: "users" }])`."""
        args = _args(call)
        arr = _unwrap(args[0]) if args else None
        for item in (arr.named_children if arr is not None and arr.type == "array" else ()):
            got = dict(_pairs(_unwrap(item)))
            if "name" not in got or "schema" not in got:
                continue
            m = MModel("", self.rel, item.start_point[0] + 1, var=f"@{item.id}")
            self._name_into(m, got["name"])
            sch = _unwrap(got["schema"])
            if sch is not None and sch.type == "identifier":
                if _txt(sch) in self.schemas:
                    m.schema = self.schemas[_txt(sch)]
                else:
                    m.schema_ref = (self.rel, _txt(sch))
            elif sch is not None and sch.type == "call_expression":
                a = _args(sch)
                m.schema = self.schemas.get(_txt(_unwrap(a[0]))) if a else None
            if m.schema is None and not m.schema_ref[1]:
                continue
            if "collection" in got:
                c = _str(got["collection"])
                m.collection, m.collection_basis = (c, "argument") if c else ("", "")
                m.collection_ref = "" if c else _txt(_unwrap(got["collection"]))
            self.models.append(m)

    @staticmethod
    def _name_into(m: MModel, n: Node) -> None:
        s = _str(n)
        if s is not None:
            m.name = s
        else:
            m.name_ref = _txt(_unwrap(n))

    def _collection_of(self, recv: Node | None, depth: int = 0) -> tuple[str, str] | None:
        """(literal name, or "" and the name to follow) of a plain driver collection: `db.collection(N)`, a name or a
        field (`this.users`) bound to one."""
        recv = _unwrap(recv)
        if recv is None or depth > 3:
            return None
        if recv.type in ("identifier", "member_expression") and _txt(recv) in self.consts:
            return self._collection_of(self.consts[_txt(recv)], depth + 1)
        if recv.type == "call_expression":
            fn = _unwrap(recv.child_by_field_name("function"))
            a = _args(recv)
            if fn is not None and fn.type == "member_expression" and _txt(fn.child_by_field_name("property")) == "collection" and a:
                s = _str(a[0])
                return (s, "") if s else ("", _txt(_unwrap(a[0])))
        return None

    def _driver_index(self, call: Node, recv: Node | None, prop: str) -> None:
        coll = self._collection_of(recv)
        if coll is None:
            return
        args = _args(call)
        if prop == "createIndex":
            d = self._index_from(args)
            got = [d] if d else []
        else:
            arr = _unwrap(args[0]) if args else None
            got = []
            for item in (arr.named_children if arr is not None and arr.type == "array" else ()):
                spec = self._obj(item)
                key = dict(_pairs(spec)).get("key") if spec is not None else None
                d = self._index_from([key, spec]) if key is not None else None
                if d:
                    got.append(d)
        for d in got:
            d["at"] = f"{self.rel}:{call.start_point[0] + 1}"
            self.driver_indexes.append((coll[0], coll[1], d))

    def _class_schema(self, n: Node) -> None:
        """A NestJS `@Schema(options)` class: its `@Prop(options)` fields."""
        decs = dict(_decorators(n))
        if "Schema" not in decs:
            return
        cls = _txt(n.child_by_field_name("name"))
        s = MSchema(self.rel, n.start_point[0] + 1, cls, cls=cls)
        self.schemas[cls] = s
        self._schema_options(s, decs["Schema"][0] if decs["Schema"] else None)
        body = n.child_by_field_name("body")
        for f in (body.named_children if body is not None else ()):
            if f.type != "public_field_definition":
                continue
            props = dict(_decorators(f))
            if "Prop" not in props:
                continue
            name = _txt(f.child_by_field_name("name"))
            arg = _unwrap(props["Prop"][0]) if props["Prop"] else None
            raw = arg is not None and arg.type == "call_expression" and _txt(arg.child_by_field_name("function")) == "raw"
            if raw:
                arg = _unwrap(_args(arg)[0]) if _args(arg) else None      # `@Prop(raw({...}))`: a nested object
            pairs = dict(_pairs(arg)) if arg is not None and arg.type == "object" else {}
            if arg is not None and (raw or arg.type != "object" or "type" in pairs):
                self._field(s, name, name, arg)
                continue
            # options without a type: the field's TypeScript type
            typ = f.child_by_field_name("type")
            col = {"name": name, "type": "Mixed"}
            text = _txt(typ).lstrip(":").strip() if typ is not None else ""
            text = re.sub(r"\s*\|\s*(?:null|undefined)\b", "", text).strip()
            arr = re.fullmatch(r"(?:Array<(.+)>|(.+)\[\])", text)
            if arr:
                text = (arr.group(1) or arr.group(2)).strip()
                col["name"] = name + "[]"
            last = text.rsplit(".", 1)[-1]
            if last in _TS_TYPES:
                col["type"] = _TS_TYPES[last]
            elif text in self.schemas and self.schemas[text].cls:
                s.subs.append((col["name"] + ".", text))
                col = None
            if col is not None:
                self._extras(col, pairs)
                s.fields.append(col)
            self._field_index(s, name, pairs)

    def _schema_options(self, s: MSchema, opts_node: Node | None) -> None:
        opts = self._obj(opts_node)
        pairs = []
        for c in (opts.named_children if opts is not None else ()):
            if c.type == "spread_element" and c.named_children:
                pairs.extend(_pairs(self._obj(c.named_children[0])))
        pairs.extend(_pairs(opts))
        for k, v in pairs:
            if k == "collection":
                s.collection = _str(v) or ""
                s.collection_ref = "" if s.collection else _txt(_unwrap(v))
            elif k == "timestamps":
                v = _unwrap(v)
                if v is not None and v.type == "true":
                    s.timestamps = ("createdAt", "updatedAt")
                elif v is not None and v.type == "object":
                    got = dict(_pairs(v))
                    c, u = got.get("createdAt"), got.get("updatedAt")
                    s.timestamps = (_str(c) or ("" if c is not None and _txt(c) == "false" else "createdAt"),
                                    _str(u) or ("" if u is not None and _txt(u) == "false" else "updatedAt"))

    @staticmethod
    def _is_schema_ctor(n: Node | None) -> bool:
        t = _txt(_unwrap(n))
        return t == "Schema" or t.endswith(".Schema")

    def _import(self, n: Node) -> None:
        src = n.child_by_field_name("source")
        spec = _str(src)
        if spec is None:
            return
        for c in n.named_children:
            if c.type != "import_clause":
                continue
            for part in c.named_children:
                if part.type == "identifier":
                    self.imports[_txt(part)] = (spec, "default")
                elif part.type == "named_imports":
                    for s in part.named_children:
                        if s.type == "import_specifier":
                            nm, al = s.child_by_field_name("name"), s.child_by_field_name("alias")
                            self.imports[_txt(al or nm)] = (spec, _txt(nm))

    def _export(self, n: Node) -> None:
        decl = n.child_by_field_name("declaration")
        value = n.child_by_field_name("value")
        spec = _str(n.child_by_field_name("source"))
        if spec is not None:                # `export { X } from "./y"`, `export * from "./y"`
            clause = next((c for c in n.named_children if c.type == "export_clause"), None)
            if clause is None:
                self.star_exports.append(spec)
            for s in (clause.named_children if clause is not None else ()):
                if s.type == "export_specifier":
                    nm, al = s.child_by_field_name("name"), s.child_by_field_name("alias")
                    self.reexports[_txt(al or nm)] = (spec, _txt(nm))
            return
        if decl is not None:
            for d in decl.named_children:
                if d.type == "variable_declarator":
                    nm = _txt(d.child_by_field_name("name"))
                    self.exports[nm] = nm
        elif value is not None:
            v = _unwrap(value)
            self.exports["default"] = _txt(v) if v is not None and v.type == "identifier" else f"@{v.id if v else 0}"
            if v is not None and v.type != "identifier":
                self.consts[self.exports["default"]] = v
        for c in n.named_children:
            if c.type == "export_clause":
                for s in c.named_children:
                    if s.type == "export_specifier":
                        nm, al = s.child_by_field_name("name"), s.child_by_field_name("alias")
                        self.exports[_txt(al or nm)] = _txt(nm)

    def _assign(self, n: Node) -> None:
        left, right = n.child_by_field_name("left"), _unwrap(n.child_by_field_name("right"))
        lt = _txt(left)
        if right is None:
            return
        if lt == "module.exports":
            if right.type == "identifier":
                self.exports["default"] = _txt(right)
            elif right.type == "object":
                for k, v in _pairs(right):
                    if _unwrap(v) is not None and _unwrap(v).type == "identifier":
                        self.exports[k] = _txt(_unwrap(v))
            else:
                key = f"@{right.id}"
                self.exports["default"] = key
                self.consts[key] = right
        elif lt.startswith(("module.exports.", "exports.")) and lt.count(".") == lt.startswith("module.") + 1:
            nm = lt.rsplit(".", 1)[-1]
            if right.type == "identifier":
                self.exports[nm] = _txt(right)
            else:
                key = f"@{right.id}"
                self.exports[nm] = key
                self.consts[key] = right
        else:
            if lt.startswith("this.") and right.type == "call_expression":
                self.consts.setdefault(lt, right)       # `this.users = db.collection(USERS)` in a constructor
            m = re.fullmatch(r"([\w$]+)\.statics\.[\w$]+", lt)
            if m:
                self._mark_statics(right, m.group(1))
            m = re.fullmatch(r"([\w$]+)\.statics", lt)
            if m and right.type == "object":
                for _k, v in _pairs(right):
                    self._mark_statics(v, m.group(1))
            if right.type == "object" and lt.endswith(".statics"):
                for c in right.named_children:
                    if c.type == "method_definition":
                        self.statics[c.start_byte] = lt.split(".")[0]

    def _mark_statics(self, fn: Node | None, schema_var: str) -> None:
        fn = _unwrap(fn)
        if fn is not None and fn.type in ("function_expression", "function", "method_definition"):
            self.statics[fn.start_byte] = schema_var

    # -- schemas ---------------------------------------------------------------------------------------------
    def _schema(self, n: Node) -> MSchema:
        decl = n.parent
        while decl is not None and decl.type in ("parenthesized_expression", "as_expression", "satisfies_expression"):
            decl = decl.parent
        var = _txt(decl.child_by_field_name("name")) if decl is not None and decl.type == "variable_declarator" else ""
        if not var:
            var = f"@{n.id}"
        # the line of `const x =` when the declaration wraps: where the fix (`x.index(...)`) names the schema
        line = (decl if var[:1] != "@" else n).start_point[0] + 1
        if var in self.schemas and self.schemas[var].line == line:
            return self.schemas[var]
        s = MSchema(self.rel, line, var)
        self.schemas[var] = s
        args = _args(n)
        body = self._obj(args[0]) if args else None
        self._schema_options(s, args[1] if len(args) > 1 else None)
        if body is not None:
            self._fields(s, body, "", "")
        return s

    def _obj(self, n: Node | None) -> Node | None:
        n = _unwrap(n)
        if n is not None and n.type == "identifier" and _txt(n) in self.consts:
            n = _unwrap(self.consts[_txt(n)])
        return n if n is not None and n.type == "object" else None

    def _fields(self, s: MSchema, obj: Node, prefix: str, keyprefix: str) -> None:
        for k, v in _pairs(obj):
            self._field(s, prefix + k, keyprefix + k, v)
        for c in obj.named_children:
            if c.type == "spread_element" and c.named_children:
                inner = self._obj(c.named_children[0])
                if inner is not None:
                    self._fields(s, inner, prefix, keyprefix)

    def _field(self, s: MSchema, name: str, key: str, v: Node, array: bool = False) -> None:
        v = _unwrap(v)
        if v is None:
            return
        if v.type == "array":
            items = [c for c in v.named_children if c.type != "comment"]
            if not items:
                s.fields.append({"name": name + "[]", "type": "Mixed"})
                return
            self._field(s, name + "[]", key, items[0], array=True)
            return
        if v.type == "new_expression" and self._is_schema_ctor(v.child_by_field_name("constructor")):
            sub = self._schema(v)
            s.subs.append((name + ".", sub.var))
            return
        if v.type == "identifier" and _txt(v) in self.schemas:
            s.subs.append((name + ".", _txt(v)))
            return
        if v.type == "identifier" and _txt(v) in self.imports and not _type_word(v):
            s.subs.append((name + ".", "import:" + _txt(v)))
            return
        if v.type == "object":
            pairs = dict(_pairs(v))
            t = _unwrap(pairs.get("type"))
            declares = "type" in pairs and not (t is not None and t.type == "object" and "type" in dict(_pairs(t)))
            if not declares:
                if not pairs:
                    s.fields.append({"name": name, "type": "Mixed"})
                else:
                    self._fields(s, v, name + ".", key + ".")
                return
            if t is not None and t.type == "array":
                items = [c for c in t.named_children if c.type != "comment"]
                if items and not _type_word(items[0]):
                    self._field(s, name + "[]", key, items[0], array=True)
                    col = None
                else:
                    col = {"name": name + "[]", "type": _type_word(items[0]) if items else "Mixed"}
            elif t is not None and (t.type == "new_expression" or (t.type == "identifier" and _txt(t) in self.schemas)):
                self._field(s, name, key, t, array)
                col = None
            else:
                col = {"name": name, "type": _type_word(t) or (_str(t) or "unknown")}
            if col is not None:
                self._extras(col, pairs)
                s.fields.append(col)
            self._field_index(s, key, pairs)
            return
        word = _type_word(v)
        s.fields.append({"name": name, "type": word or "unknown"})

    def _extras(self, col: dict, pairs: dict[str, Node]) -> None:
        """`ref`, `enum` and `maxlength` of a field's options."""
        ref = _str(pairs.get("ref")) or (_txt(_unwrap(pairs.get("ref"))) if _unwrap(pairs.get("ref")) is not None
                                         and _unwrap(pairs.get("ref")).type == "identifier" else "")
        if ref:
            col["ref"] = ref
        enum = _unwrap(pairs.get("enum"))
        if enum is not None and enum.type == "object":
            enum = _unwrap(dict(_pairs(enum)).get("values"))
        if enum is not None and enum.type == "array":
            vals = [literal_json(c, self.consts) for c in enum.named_children if c.type != "comment"]
            if vals:
                col["enum"] = vals
        mx = number(pairs.get("maxlength") or pairs.get("maxLength"))
        if mx is not None:
            col["maxlength"] = _num(mx)

    def _field_index(self, s: MSchema, key: str, pairs: dict[str, Node]) -> None:
        idx = _unwrap(pairs.get("index"))
        unique = _txt(_unwrap(pairs.get("unique"))) == "true" or (
            _unwrap(pairs.get("unique")) is not None and _unwrap(pairs.get("unique")).type == "array"
            and _txt(_unwrap(pairs.get("unique")).named_children[0] if _unwrap(pairs.get("unique")).named_children else None) == "true")
        sparse = _txt(_unwrap(pairs.get("sparse"))) == "true"
        ttl = seconds(pairs.get("expires")) if "expires" in pairs else None
        method = ""
        on = unique or ttl is not None or (_txt(_unwrap(pairs.get("text"))) == "true")
        if _txt(_unwrap(pairs.get("text"))) == "true":
            method = "text"
        if idx is not None:
            if idx.type == "true" or (number(idx) is not None and number(idx) != 0):
                on = True
            elif _str(idx) in INDEX_METHODS:
                on, method = True, _str(idx)
            elif idx.type == "object":
                on = True
                ip = dict(_pairs(idx))
                unique = unique or _txt(_unwrap(ip.get("unique"))) == "true"
                sparse = sparse or _txt(_unwrap(ip.get("sparse"))) == "true"
                if "expires" in ip:
                    ttl = seconds(ip["expires"])
                if "expireAfterSeconds" in ip:
                    ttl = seconds(ip["expireAfterSeconds"])
        if not on:
            return
        direction = number(idx) if idx is not None else None
        d = {"name": f"{key}_{method or ('-1' if direction == -1 else '1')}", "columns": [key], "unique": unique}
        if direction == -1:
            d["desc"] = [key]
        if method:
            d["method"] = method
        if sparse:
            d["sparse"] = True
        if ttl is not None:
            d["ttl_seconds"] = ttl
        s.indexes.append(d)

    def _index_call(self, s: MSchema, call: Node) -> None:
        d = self._index_from(_args(call))
        if d:
            d["at"] = f"{self.rel}:{call.start_point[0] + 1}"
            s.indexes.append(d)

    def _key_pairs(self, obj: Node | None, depth: int = 0) -> list[tuple[str, Node]]:
        """An index key's fields in order, a spread constant's in its place (`{ ...TENANT_KEY, at: -1 }`)."""
        out = []
        for c in (obj.named_children if obj is not None and depth < 4 else ()):
            if c.type == "spread_element" and c.named_children:
                out.extend(self._key_pairs(self._obj(c.named_children[0]), depth + 1))
            elif c.type in ("pair", "shorthand_property_identifier"):
                out.extend(_pairs_of_one(c))
        return out

    def _index_from(self, args: list[Node]) -> dict | None:
        """`(keys, options)` of `schema.index(...)` or the driver's `createIndex(...)` as an index."""
        keys = self._obj(args[0]) if args else None
        if keys is None:
            return None
        cols, desc, method, parts = [], [], "", []
        for k, v in self._key_pairs(keys):
            cols.append(k)
            val = _str(v)
            n = number(v)
            if val in INDEX_METHODS:
                method = val
                parts.append(f"{k}_{val}")
            elif n == -1:
                desc.append(k)
                parts.append(f"{k}_-1")
            else:
                parts.append(f"{k}_1")
        if not cols:
            return
        opts = dict(_pairs(self._obj(args[1]) if len(args) > 1 else None))
        d = {"name": _str(opts.get("name")) or "_".join(parts), "columns": cols,
             "unique": _txt(_unwrap(opts.get("unique"))) == "true"}
        if desc:
            d["desc"] = desc
        if method:
            d["method"] = method
        if _txt(_unwrap(opts.get("sparse"))) == "true":
            d["sparse"] = True
        for key in ("expireAfterSeconds", "expires"):
            if key in opts and seconds(opts[key]) is not None:
                d["ttl_seconds"] = seconds(opts[key])
        if "partialFilterExpression" in opts:
            d["where"] = json.dumps(literal_json(opts["partialFilterExpression"], self.consts), ensure_ascii=False)
        return d

    # -- models ----------------------------------------------------------------------------------------------
    def _model(self, call: Node, at: int = 0) -> None:
        args = _args(call)[at:]
        if len(args) < 2 or not _name_like(args[0]):
            return
        sch = _unwrap(args[1])
        m = MModel("", self.rel, call.start_point[0] + 1)
        self._name_into(m, args[0])
        if sch is not None and sch.type == "new_expression" and self._is_schema_ctor(sch.child_by_field_name("constructor")):
            m.schema = self._schema(sch)
        elif sch is not None and sch.type == "identifier":
            if _txt(sch) in self.schemas:
                m.schema = self.schemas[_txt(sch)]
            else:
                m.schema_ref = (self.rel, _txt(sch))
        else:
            return
        if len(args) > 2 and _str(args[2]):
            m.collection, m.collection_basis = _str(args[2]), "argument"
        elif len(args) > 2 and _unwrap(args[2]) is not None and _unwrap(args[2]).type in ("identifier", "member_expression"):
            m.collection_ref = _txt(_unwrap(args[2]))
        # the name it is bound to: `const X = ...`, `const X = mongoose.models.X || mongoose.model(...)`, an export
        up = call.parent
        while up is not None and up.type in ("parenthesized_expression", "as_expression", "binary_expression",
                                             "ternary_expression", "satisfies_expression", "non_null_expression"):
            up = up.parent
        if up is not None and up.type == "variable_declarator":
            m.var = _txt(up.child_by_field_name("name"))
        elif up is not None and up.type == "export_statement":
            m.var = "@default"
            self.exports["default"] = "@default"
        elif up is not None and up.type == "assignment_expression":
            lt = _txt(up.child_by_field_name("left"))
            if lt == "module.exports":
                m.var, self.exports["default"] = "@default", "@default"
            elif lt.startswith(("module.exports.", "exports.")):
                m.var = lt.rsplit(".", 1)[-1]
                self.exports[m.var] = m.var
            else:
                m.var = lt
        else:
            m.var = f"@{call.id}"
            for k, v in list(self.exports.items()):
                if v.startswith("@") and self.consts.get(v) is not None and self.consts[v].start_byte <= call.start_byte \
                        and call.end_byte <= self.consts[v].end_byte:
                    self.exports[k] = m.var
        self.models.append(m)

    def model_exports(self) -> dict[str, MModel]:
        by_var = {m.var: m for m in self.models}
        out = {}
        for name, local in self.exports.items():
            if local in by_var:
                out[name] = by_var[local]
        return out


class Registry:
    """Every model of a repository, with schemas linked across files and collections named."""

    def __init__(self, root: Path | None, files: list[str]):
        self.root = root
        self.files: dict[str, FileModels] = {}
        self._resolver = None
        self._files = files
        self._known = set(files)
        self._extra: dict[str, FileModels | None] = {}      # files read only to follow a constant
        self.models: list[MModel] = []
        self.by_name: dict[str, MModel] = {}
        self.driver_indexes: dict[str, list[dict]] = {}

    @staticmethod
    def wants(src: bytes) -> bool:
        return bool(MONGOOSE.search(src) and HINT.search(src))

    def add(self, rel: str, src: bytes) -> None:
        if rel not in self.files:
            self.files[rel] = FileModels(rel, src)

    def _file(self, rel: str | None) -> FileModels | None:
        if not rel:
            return None
        if rel in self.files:
            return self.files[rel]
        if rel not in self._extra:
            self._extra[rel] = None
            if self.root is not None and rel in self._known:
                try:
                    self._extra[rel] = FileModels(rel, (Path(self.root) / rel).read_bytes())
                except Exception:
                    pass
        return self._extra[rel]

    def _const(self, fm: FileModels, name: str, depth: int = 0) -> tuple[FileModels, Node] | None:
        """The value a module-level name is bound to, here or in the file it is imported from (re-exports followed)."""
        if depth > 5:
            return None
        if name in fm.consts and not name.startswith("@"):
            return fm, fm.consts[name]
        imp = fm.imports.get(name)
        if imp is not None:
            other = self._file(self.resolve(fm.rel, imp[0]))
            if other is not None:
                local = other.exports.get(imp[1] if imp[1] != "*" else "default", imp[1])
                return self._const(other, local, depth + 1)
            return None
        if name in fm.reexports:
            spec, orig = fm.reexports[name]
            other = self._file(self.resolve(fm.rel, spec))
            return self._const(other, orig, depth + 1) if other is not None else None
        for spec in fm.star_exports:
            other = self._file(self.resolve(fm.rel, spec))
            got = self._const(other, name, depth + 1) if other is not None else None
            if got is not None:
                return got
        return None

    def name_of(self, fm: FileModels, text: str, depth: int = 0) -> str | None:
        """A model or collection name given as a constant (`USERS`, `NAMES.users`, `User.name`), else None."""
        text = " ".join(text.split())
        m = re.fullmatch(r"([\w$]+)(?:\.([\w$]+))?", text)
        if not m or depth > 4:
            return None
        got = self._const(fm, m.group(1))
        if got is None or (m.group(2) == "name" and _unwrap(got[1]) is not None and _unwrap(got[1]).type == "class"):
            # a class's own name (NestJS `@InjectModel(User.name)`, `forFeature([{ name: User.name, ... }])`)
            return m.group(1) if m.group(2) == "name" else None
        owner, node = got
        node = _unwrap(node)
        if m.group(2):
            if node is None or node.type != "object":
                return None
            node = _unwrap(dict(_pairs(node)).get(m.group(2)))
        s = _str(node)
        if s is not None:
            return s
        if node is not None and node.type in ("identifier", "member_expression"):
            return self.name_of(owner, _txt(node), depth + 1)
        return None

    def resolve(self, rel: str, spec: str) -> str | None:
        if self._resolver is None:
            from .tsresolve import Resolver
            self._resolver = Resolver(self.root or Path("."), self._files)
        try:
            return self._resolver.resolve(rel, spec)
        except Exception:
            return None

    def _imported_schema(self, fm: FileModels, name: str, depth: int = 0) -> MSchema | None:
        if name in fm.schemas:
            return fm.schemas[name]
        imp = fm.imports.get(name)
        if imp is None or depth > 4:
            return None
        target = self.resolve(fm.rel, imp[0])
        other = self.files.get(target or "")
        if other is None:
            return None
        local = other.exports.get(imp[1] if imp[1] not in ("*",) else "default", "")
        return self._imported_schema(other, local, depth + 1) if local else None

    def _schema_collection(self, s: MSchema) -> str:
        if s.collection_ref and not s.collection:
            fm = self.files.get(s.rel)
            s.collection = (self.name_of(fm, s.collection_ref) if fm is not None else None) or ""
            s.collection_ref = ""
        return s.collection

    def finish(self) -> list[MModel]:
        """Link schemas named from another file, expand sub-schemas, name collections, resolve refs."""
        models: list[MModel] = []
        for fm in self.files.values():
            for m in fm.models:
                if m.schema is None and m.schema_ref[1]:
                    m.schema = self._imported_schema(fm, m.schema_ref[1])
                if m.name_ref and not m.name:
                    m.name = self.name_of(fm, m.name_ref) or ""
                if m.schema is None or not m.name:
                    continue
                if m.collection_ref and not m.collection:
                    m.collection = self.name_of(fm, m.collection_ref) or ""
                    m.collection_basis = "argument" if m.collection else ""
                # Mongoose: the model's collection argument, else the schema's option, else the plural of the name
                if not m.collection and self._schema_collection(m.schema):
                    m.collection, m.collection_basis = m.schema.collection, "option"
                elif not m.collection:
                    m.collection, m.collection_basis = pluralize(m.name), "plural"
                models.append(m)
        # a schema with a collection option, or a decorated class, no visible model uses: its collection still exists
        # (the model is made where the code cannot be followed); a sub-document's schema is not one
        from .typescript import is_ts_test
        used = {id(m.schema) for m in models if not is_ts_test(m.rel)}      # a spec's model is not the application's
        subs = {v.removeprefix("import:") for fm in self.files.values() for s in fm.schemas.values() for _p, v in s.subs}
        for fm in self.files.values():
            for var, s in fm.schemas.items():
                if id(s) in used or s.var != var or var.startswith("@"):
                    continue
                if self._schema_collection(s) or (s.cls and s.cls not in subs and var not in subs):
                    used.add(id(s))
                    models.append(MModel(s.cls or var, s.rel, s.line, var=f"@schema:{var}", schema=s,
                                         collection=s.collection or pluralize(s.cls),
                                         collection_basis="option" if s.collection else "plural"))
        for fm in self.files.values():
            for lit, ref, d in fm.driver_indexes:
                name = lit or self.name_of(fm, ref)
                if name:
                    self.driver_indexes.setdefault(name, []).append(d)
        by_name: dict[str, MModel] = {}
        for m in models:
            by_name.setdefault(m.name, m)
        for m in models:
            for f in self.fields(m.schema):
                if f.get("ref"):
                    m.refs[f["name"].replace("[]", "")] = f["ref"]
        self.by_name = by_name
        self.models = models
        return models

    def fields(self, s: MSchema, depth: int = 0) -> list[dict]:
        out = list(s.fields)
        if depth > 6:
            return out
        fm = self.files.get(s.rel)
        for prefix, var in s.subs:
            sub = None
            if fm is not None:
                sub = self._imported_schema(fm, var[7:]) if var.startswith("import:") else fm.schemas.get(var)
            if sub is None:
                out.append({"name": prefix.rstrip("."), "type": "Mixed"})
                continue
            out.extend({**f, "name": prefix + f["name"]} for f in self.fields(sub, depth + 1))
        return out

    def sub_indexes(self, s: MSchema, depth: int = 0) -> list[dict]:
        """Indexes a sub-schema declares, on the parent's key paths."""
        out = []
        fm = self.files.get(s.rel)
        for prefix, var in s.subs:
            sub = (self._imported_schema(fm, var[7:]) if var.startswith("import:") else fm.schemas.get(var)) if fm else None
            if sub is None or depth > 6:
                continue
            key = prefix.replace("[]", "")
            for i in sub.indexes + self.sub_indexes(sub, depth + 1):
                cols = [key + c for c in i["columns"]]
                out.append({**i, "name": "_".join(f"{c}_{'-1' if c in [key + d for d in i.get('desc', [])] else '1'}" for c in cols),
                            "columns": cols, **({"desc": [key + d for d in i["desc"]]} if i.get("desc") else {})})
        return out

    def collection_of(self, model_name: str) -> str:
        m = self.by_name.get(model_name)
        return m.collection if m is not None else pluralize(model_name)

    @staticmethod
    def _add_index(indexes: list[dict], i: dict) -> None:
        i = {k: v for k, v in i.items() if k != "at"}
        if not any(j["columns"] == i["columns"] and j.get("desc") == i.get("desc") and j.get("where") == i.get("where")
                   and j.get("method") == i.get("method") for j in indexes):
            indexes.append(i)
        elif i.get("unique"):
            for j in indexes:
                if j["columns"] == i["columns"]:
                    j["unique"] = True

    def tables(self) -> list:
        """One table per collection: every schema of it (an API's and a worker's) joined, fields and indexes, with the
        indexes the plain driver creates on it."""
        from .schema_ts import TsTable
        from .typescript import is_ts_test
        out = []
        by_coll: dict[str, list[MModel]] = {}
        # the application's schemas and models before a test's (a spec registering the same schema, or a fixture)
        for m in sorted(self.models, key=lambda m: (is_ts_test(m.schema.rel), is_ts_test(m.rel))):
            by_coll.setdefault(m.collection, []).append(m)
        for coll, ms in by_coll.items():
            cols: list[dict] = []
            names: set[str] = set()
            indexes = [{"name": "_id_", "columns": ["_id"], "unique": True}]     # every collection has it
            at: list[str] = []
            done: set[int] = set()
            for m in ms:
                s = m.schema
                for loc in [f"{m.rel}:{m.line}", f"{s.rel}:{s.line}"]:
                    if loc not in at:
                        at.append(loc)
                if id(s) in done:
                    continue
                done.add(id(s))
                for f in self.fields(s):
                    if f["name"] in names:
                        continue
                    col = dict(f)
                    if col.get("ref"):
                        col["ref"] = self.collection_of(col["ref"])
                    cols.append(col)
                    names.add(col["name"])
                for stamp in s.timestamps:
                    if stamp and stamp not in names:
                        cols.append({"name": stamp, "type": "Date"})
                        names.add(stamp)
                for i in s.indexes + self.sub_indexes(s):
                    self._add_index(indexes, i)
            if "_id" not in names:
                cols.insert(0, {"name": "_id", "type": "ObjectId"})
            for i in self.driver_indexes.get(coll) or []:
                self._add_index(indexes, i)
                if i.get("at") and i["at"] not in at:
                    at.append(i["at"])
            out.append(TsTable(name=coll, defined_at=at, columns=cols, primary_key="_id",
                               name_basis="sql" if any(m.collection_basis in ("option", "argument") for m in ms) else "constant",
                               indexes=indexes))
        for coll, declared in self.driver_indexes.items():
            if coll in by_coll:
                continue
            # a collection known only from the indexes the driver creates: its index fields, completed later from its
            # statements (baseline_mongo), and labelled so
            indexes = [{"name": "_id_", "columns": ["_id"], "unique": True}]
            cols = [{"name": "_id", "type": "ObjectId"}]
            for i in declared:
                self._add_index(indexes, i)
                cols.extend({"name": c, "type": "unknown"} for c in i["columns"] if c not in {x["name"] for x in cols})
            out.append(TsTable(name=coll, defined_at=list(dict.fromkeys(i["at"] for i in declared if i.get("at"))), columns=cols,
                               primary_key="_id", name_basis="sql", indexes=indexes, schema_source="code_indexes"))
        return out


# ---- a collection no schema defines: its fields from the commands that use it -------------------------------------

_UPDATE_TYPES = {"$inc": "Number", "$mul": "Number", "$currentDate": "Date"}
_ARRAY_UPDATES = ("$push", "$addToSet", "$pull", "$pullAll", "$pop")
_NAME_TYPES = ((re.compile(r"(?:At|_at|Date|_date|Time|_time)$|^(?:date|time|timestamp)$"), "Date"),
               (re.compile(r"^_id$|[a-z](?:Id|_id)$"), "ObjectId"),
               (re.compile(r"^(?:is|has|can|should)[A-Z_]|^(?:confirmed|enabled|active|deleted|done)$"), "Boolean"))


def _value_type(v) -> str:
    if isinstance(v, bool):
        return "Boolean"
    if isinstance(v, (int, float)):
        return "Number"
    if isinstance(v, str) and not (v.startswith("«") and v.endswith("»")):
        return "String"
    return ""


def command_fields(cmd: dict) -> dict[str, str]:
    """field path -> the type its values show ("" when none does) over every part of a command that names a field:
    filters, sorts, projections, updates, inserted documents, a pipeline's `$match` / `$sort` / `$group` / `$project`."""
    out: dict[str, str] = {}

    def put(path: str, typ: str = "") -> None:
        if not path or "«" in path or path.startswith("$") or path in ("«optional»",):
            return
        if typ or path not in out:
            out[path] = typ or out.get(path, "")

    def filt(f, prefix: str = "") -> None:
        if not isinstance(f, dict):
            return
        for k, v in f.items():
            if k in ("$and", "$or", "$nor") and isinstance(v, list):
                for x in v:
                    filt(x, prefix)
            elif k == "«optional»":
                filt(v, prefix)
            elif k.startswith("$") or "«" in k:
                continue
            elif isinstance(v, dict) and v and all(isinstance(o, str) and o.startswith("$") for o in v):
                typ = ""
                for op, x in v.items():
                    if op == "$elemMatch":
                        put(prefix + k + "[]")
                        continue
                    for item in (x if isinstance(x, list) else [x]):
                        typ = typ or _value_type(item)
                put(prefix + k, typ)
            else:
                put(prefix + k, _value_type(v))

    def doc(d, prefix: str = "") -> None:
        if not isinstance(d, dict):
            return
        for k, v in d.items():
            if k.startswith("$") or "«" in k:
                continue
            if isinstance(v, dict) and v and not any(str(x).startswith("$") for x in v):
                doc(v, prefix + k + ".")
            elif isinstance(v, list):
                put(prefix + k + "[]", next((_value_type(x) for x in v if _value_type(x)), ""))
            else:
                put(prefix + k, _value_type(v))

    def update(u) -> None:
        if isinstance(u, list):             # an aggregation-pipeline update
            for st in u:
                if isinstance(st, dict):
                    for op in ("$set", "$addFields"):
                        doc(st.get(op))
            return
        if not isinstance(u, dict):
            return
        for op, body in u.items():
            if not op.startswith("$"):
                doc({op: body})
                continue
            if not isinstance(body, dict):
                continue
            for k, v in body.items():
                if op in _ARRAY_UPDATES:
                    put(k + "[]", _value_type(v))
                elif op == "$unset" or op == "$rename":
                    put(k)
                else:
                    put(k, _UPDATE_TYPES.get(op) or _value_type(v))

    def keys(d) -> None:
        for k in (d or {}) if isinstance(d, dict) else ():
            put(k)

    def refs(x) -> None:                    # "$field" in a pipeline expression
        if isinstance(x, str) and x.startswith("$") and not x.startswith("$$") and len(x) > 1:
            put(x[1:])
        elif isinstance(x, dict):
            for v in x.values():
                refs(v)
        elif isinstance(x, list):
            for v in x:
                refs(v)

    filt(cmd.get("filter"))
    filt(cmd.get("query"))
    keys(cmd.get("sort"))
    keys(cmd.get("projection"))
    keys(cmd.get("fields"))
    if isinstance(cmd.get("key"), str):
        put(cmd["key"])
    update(cmd.get("update") if isinstance(cmd.get("update"), (dict, list)) else None)
    for u in cmd.get("updates") or [] if isinstance(cmd.get("updates"), list) else []:
        if isinstance(u, dict):
            filt(u.get("q"))
            update(u.get("u"))
    for d in cmd.get("deletes") or [] if isinstance(cmd.get("deletes"), list) else []:
        if isinstance(d, dict):
            filt(d.get("q"))
    for d in cmd.get("documents") or [] if isinstance(cmd.get("documents"), list) else []:
        doc(d)
    for st in cmd.get("pipeline") or [] if isinstance(cmd.get("pipeline"), list) else []:
        if not isinstance(st, dict):
            continue
        filt(st.get("$match"))
        keys(st.get("$sort"))
        if isinstance(st.get("$group"), dict):
            refs(st["$group"])
            break                           # after a group the fields are the group's, not the collection's
        if isinstance(st.get("$project"), dict):
            refs(st["$project"])
            break
    return out


def inferred_table(name: str, commands: list[dict], base: dict | None = None) -> dict:
    """A collection no schema defines, as a table: the fields its commands use, typed from the values they are
    compared with or set to, else from the field's name (`...At` a date, `...Id` an id), else String. `base`: a table
    of the indexes the driver declares on it (its fields and indexes kept). The result says how many commands it was
    assembled from (`inferred_from`); it is never the repository's own definition."""
    found: dict[str, str] = {}
    for c in commands:
        for f, typ in command_fields(c).items():
            if typ or f not in found:
                found[f] = typ or found.get(f, "")
    cols = [dict(c) for c in (base or {}).get("columns") or [{"name": "_id", "type": "ObjectId"}]]
    have = {c["name"]: c for c in cols}
    # a path whose parent is also a field is a sub-document: the parent stays a field only when nothing is under it
    nested = {f.rsplit(".", 1)[0] for f in found if "." in f}
    added = 0
    for f in sorted(found, key=lambda x: (x.count("."), x)):
        if f in nested and not found[f]:
            continue
        leaf = f.replace("[]", "").rsplit(".", 1)[-1]
        typ = found[f] or next((t for rx, t in _NAME_TYPES if rx.search(leaf)), "") or "String"
        if f in have:
            if have[f].get("type") in ("unknown", "", None):
                have[f]["type"] = typ
            continue
        col = {"name": f, "type": typ}
        cols.append(col)
        have[f] = col
        added += 1
    for c in cols:
        if c.get("type") in ("unknown", "", None):
            c["type"] = "String"
    return {"name": name, "columns": cols, "indexes": list((base or {}).get("indexes") or [{"name": "_id_", "columns": ["_id"], "unique": True}]),
            "defined_at": list((base or {}).get("defined_at") or []), "inferred_from": len(commands), "usage_columns": added}


def find_tables(root: Path, files: list[str], read) -> list:
    """The tables of every Mongoose model in `files` (`read(path)` gives a file's bytes or None)."""
    reg = Registry(root, files)
    for f in files:
        if not f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")) or f.endswith(".d.ts"):
            continue
        src = read(root / f)
        if src is None or not Registry.wants(src):
            continue
        try:
            reg.add(f, src)
        except Exception:
            if os.environ.get("CODECOP_ORM_DEBUG"):
                raise
    reg.finish()
    return reg.tables()
