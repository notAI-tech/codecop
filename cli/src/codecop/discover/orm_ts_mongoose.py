"""Mongoose model calls as MongoDB command sites.

A site's `sql` is the database command the call sends, as one line of JSON: `find`, `aggregate` (also for
`countDocuments`), `distinct`, `update`, `findAndModify`, `delete`, `insert`. The command's own keys are sorted; the
objects inside keep their source order, because the order of a sort or an index key is its meaning. A value known only
at run time is the string `"«expr»"`; a filter part assigned under a condition sits under the key `"«optional»"` of
the object it belongs to. Engine `mongodb`. Models come from `schema_mongoose` (schemas, `mongoose.model`, exports);
a call is read when its receiver is a model: a name bound to `mongoose.model(...)` here or imported from the file that
exports it, `mongoose.model("Name")`, `mongoose.models.Name`, `this` in a schema static.

Chained `sort` / `limit` / `skip` / `select` / `lean` / `populate` and the `(filter, projection, options)` form are
read; `populate` is one more read per path on the referenced collection, run once per result set. `aggregate` is
written when its pipeline is an array literal. `doc.save()` and pipelines built at run time are counted, not written.

NestJS: a model injected with `@InjectModel(NAME)` (a constructor parameter or a field) is the model of that name;
`this.x` bound in the class to a model (`this.x = conn.model(NAME, schema)`) is that model.

The plain `mongodb` driver (library `mongodb`, the same commands): a receiver that is `<anything>.collection(NAME)`, or
a name or a class field bound to one, with NAME a literal or a constant followed across files. Its calls take options
in the driver's places (`find(filter, { sort, limit, skip, projection })`, `findOne(filter, { projection, sort })`), a
cursor's `sort` / `limit` / `skip` / `project`, `insertOne`; an update is sent as written (the driver adds no `$set`).
"""

from __future__ import annotations

import json
import os
import re

from tree_sitter import Node

from . import orm_ts as o
from .orm_ts import as_object, conditional_spread, mark, txt, unwrap
from .schema_mongoose import Registry, number, pluralize

NAME = "mongoose"
DRIVER = "mongodb"
ENGINE = "mongodb"
READS = {"find", "findOne", "findById", "countDocuments", "exists", "distinct", "aggregate"}
WRITES = {"updateOne", "updateMany", "replaceOne", "findOneAndUpdate", "findByIdAndUpdate", "findOneAndDelete",
          "findByIdAndDelete", "findOneAndRemove", "findByIdAndRemove", "findOneAndReplace", "deleteOne", "deleteMany",
          "create", "insertMany", "bulkWrite"}
METHODS = READS | WRITES
# names only Mongoose models answer to: on a receiver that is not a known model, counted as a call not read
OWN = {"findById", "countDocuments", "findOneAndUpdate", "findByIdAndUpdate", "findByIdAndDelete", "findOneAndDelete",
       "insertMany", "bulkWrite", "findByIdAndRemove", "findOneAndRemove"}
CHAIN = {"sort", "limit", "skip", "select", "lean", "populate", "exec", "session", "hint", "collation", "maxTimeMS",
         "allowDiskUse", "read", "comment", "batchSize", "projection", "setOptions", "orFail", "cursor", "option",
         "where", "equals", "gt", "gte", "lt", "lte", "in", "nin", "ne", "or", "and", "countDocuments", "count", "project"}
# the driver's collection methods that are sites (Mongoose-only names are not: `findById`, `exists`, `create`, ...)
DRIVER_METHODS = {"find", "findOne", "countDocuments", "distinct", "aggregate", "insertOne", "insertMany", "updateOne",
                  "updateMany", "replaceOne", "deleteOne", "deleteMany", "findOneAndUpdate", "findOneAndDelete",
                  "findOneAndReplace", "bulkWrite"}
PRE = re.compile(rb"\.\s*(?:" + "|".join(sorted(METHODS | DRIVER_METHODS)).encode() + rb"|save)\s*\(")
OPTIONAL = "«optional»"


class Collection:
    """A plain driver collection, standing where a model stands: no schema, its name as given."""

    def __init__(self, name: str):
        self.name = self.collection = name
        self.collection_basis = "argument"
        self.refs: dict[str, str] = {}
        self.schema = None


def command(cmd: dict) -> str:
    """One line of JSON: the command's keys sorted, inner objects in their own order."""
    return json.dumps({k: cmd[k] for k in sorted(cmd)}, ensure_ascii=False)


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True
        self.reg = Registry(root, files)
        self.by_var: dict[tuple[str, str], object] = {}
        self.by_export: dict[tuple[str, str], object] = {}
        self.by_name: dict[str, list] = {}

    def wants(self, rel: str, src: bytes, deps) -> bool:
        if "mongoose" not in deps and "mongodb" not in deps and b"mongo" not in src:
            return False
        if Registry.wants(src):
            try:
                self.reg.add(rel, src)
            except Exception:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
        return bool(PRE.search(src))

    def prepare(self, wanted) -> None:
        for m in self.reg.finish():
            self.by_var[(m.rel, m.var)] = m
            self.by_name.setdefault(m.name, []).append(m)
            if m.var and not m.var.startswith("@"):
                self.by_name.setdefault(m.var, []).append(m)
        for rel, fm in self.reg.files.items():
            for name, m in fm.model_exports().items():
                if m.schema is not None:
                    self.by_export[(rel, name)] = m

    # -- receivers -----------------------------------------------------------------------------------------------
    def _named(self, name: str, rel: str = ""):
        """The model of that name; of several (two applications of one repository), the one whose file shares the
        longest directory with `rel`, when they name different collections."""
        got = list({id(m): m for m in self.by_name.get(name, [])}.values())
        if len({m.collection for m in got}) == 1:
            return got[0]
        if not got or not rel:
            return None
        share = lambda m: len(os.path.commonpath([os.path.dirname(rel) or ".", os.path.dirname(m.rel) or "."]))   # noqa: E731
        best = max(share(m) for m in got)
        near = [m for m in got if share(m) == best]
        return near[0] if len({m.collection for m in near}) == 1 else None

    def name_value(self, f, node: Node | None, at: Node) -> str | None:
        """A model or collection name: a literal, a constant (here or imported), `User.name`; None at run time."""
        node = unwrap(node)
        if node is None:
            return None
        s = o.string_value(node)
        if s is not None:
            return s
        try:
            r = f.resolve(node, at)
        except Exception:
            r = None
        if r is not None and r.text and not r.dynamic and "«" not in r.text:
            return r.text
        if node.type == "member_expression" and txt(node.child_by_field_name("property")) == "name":
            obj = unwrap(node.child_by_field_name("object"))
            if obj is not None and obj.type == "identifier":
                return txt(obj)             # a class's own name (NestJS `@InjectModel(User.name)`)
        return None

    def _this_value(self, f, node: Node, prop: str) -> Node | None:
        """What `this.<prop>` is bound to in the enclosing class: a field's value, else an assignment in its body."""
        from .typescript import CLASS_TYPES
        cls = f._enclosing(node, CLASS_TYPES)
        body = cls.child_by_field_name("body") if cls is not None else None
        if body is None:
            return None
        for member in body.named_children:
            if member.type == "public_field_definition" and txt(member.child_by_field_name("name")) == prop:
                return member.child_by_field_name("value")
        stack = list(body.named_children)
        while stack:
            n = stack.pop()
            if n.type == "assignment_expression" and txt(n.child_by_field_name("left")) == "this." + prop:
                return n.child_by_field_name("right")
            stack.extend(n.named_children)
        return None

    def _injected(self, f, node: Node, prop: str) -> Node | None:
        """The argument of `@InjectModel(NAME)` on the constructor parameter or field `prop` of the enclosing class."""
        from .typescript import CLASS_TYPES
        cls = f._enclosing(node, CLASS_TYPES)
        body = cls.child_by_field_name("body") if cls is not None else None
        for member in (body.named_children if body is not None else ()):
            cands = []
            if member.type == "public_field_definition" and txt(member.child_by_field_name("name")) == prop:
                cands.append(member)
            elif member.type == "method_definition" and txt(member.child_by_field_name("name")) == "constructor":
                params = member.child_by_field_name("parameters")
                for p in (params.named_children if params is not None else ()):
                    pat = p.child_by_field_name("pattern")
                    if pat is not None and txt(pat) == prop:
                        cands.append(p)
            for c in cands:
                for d in c.children:
                    call = next((x for x in d.named_children), None) if d.type == "decorator" else None
                    if call is not None and call.type == "call_expression" and \
                            txt(call.child_by_field_name("function")).endswith("InjectModel"):
                        a = call.child_by_field_name("arguments")
                        args = [x for x in a.named_children if x.type != "comment"] if a is not None else []
                        return args[0] if args else None
        return None

    def driver_collection(self, f, recv: Node | None, call: Node, depth: int = 0) -> tuple[bool, str | None]:
        """(a plain driver collection?, its name or None when known only at run time): `x.collection(NAME)`, or a name
        or `this.<field>` bound to one."""
        recv = unwrap(recv)
        if recv is None or depth > 3:
            return False, None
        if recv.type == "call_expression":
            fn = unwrap(recv.child_by_field_name("function"))
            if fn is not None and fn.type == "member_expression" and txt(fn.child_by_field_name("property")) == "collection":
                a = recv.child_by_field_name("arguments")
                args = [x for x in a.named_children if x.type != "comment"] if a is not None else []
                return (True, self.name_value(f, args[0], recv)) if args else (False, None)
            return False, None
        val = None
        if recv.type == "identifier":
            try:
                decl = f._decl(txt(recv), call)
            except Exception:
                decl = None
            if decl is not None and decl[0].type == "variable_declarator" and not decl[2]:
                val = decl[0].child_by_field_name("value")
        elif recv.type == "member_expression" and unwrap(recv.child_by_field_name("object")) is not None \
                and unwrap(recv.child_by_field_name("object")).type == "this":
            val = self._this_value(f, call, txt(recv.child_by_field_name("property")))
        return self.driver_collection(f, val, call, depth + 1) if val is not None else (False, None)

    def _exported(self, rel: str, name: str, depth: int = 0):
        m = self.by_export.get((rel, name))
        if m is not None or depth > 3:
            return m
        fm = self.reg.files.get(rel)
        f = self.ctx.file(rel) if fm is None else None
        imports = fm.imports if fm is not None else (f.imports if f is not None else {})
        exports = fm.exports if fm is not None else {}
        local = exports.get(name, name)
        imp = imports.get(local)
        if imp is not None:
            target = self.ctx.resolver.resolve(rel, imp[0])
            if target:
                return self._exported(target, "default" if imp[1] == "*" else imp[1], depth + 1)
        return None

    def model_of(self, f, recv: Node | None, call: Node, depth: int = 0):
        recv = unwrap(recv)
        if recv is None:
            return None
        if recv.type == "identifier":
            name = txt(recv)
            m = self.by_var.get((f.rel, name))
            if m is not None:
                return m
            imp = f.imports.get(name)
            if imp is not None:
                target = self.ctx.resolver.resolve(f.rel, imp[0])
                if target:
                    m = self._exported(target, "default" if imp[1] == "*" else imp[1])
                    if m is not None:
                        return m
                    fm = self.reg.files.get(target)
                    if fm is not None and imp[1] in ("*", "default") and len(fm.models) == 1 and fm.models[0].schema:
                        return fm.models[0]
            decl = f._decl(name, call) if imp is None else None
            if decl is not None:
                # `const Lead = mongoose.model("Lead")`, `const Lead = mongoose.models.Lead`
                val = unwrap(decl[0].child_by_field_name("value")) if decl[0].type == "variable_declarator" else None
                if val is not None and val.type in ("call_expression", "member_expression") and depth < 3:
                    return self.model_of(f, val, call, depth + 1)
                return None
            return self._named(name, f.rel)
        if recv.type == "member_expression":
            obj, prop = txt(recv.child_by_field_name("object")), txt(recv.child_by_field_name("property"))
            if obj.endswith("models") or obj == "this.models":
                return self._named(prop, f.rel)
            if obj == "this":
                m = self.by_var.get((f.rel, "this." + prop))
                if m is not None:
                    return m
                arg = self._injected(f, call, prop)
                if arg is not None:
                    name = self.name_value(f, arg, call)
                    return self._named(name, f.rel) if name else None
                val = self._this_value(f, call, prop)
                if val is not None and depth < 3 and unwrap(val) is not None and unwrap(val).type in ("call_expression", "member_expression"):
                    return self.model_of(f, val, call, depth + 1)
            return None
        if recv.type == "call_expression":
            fn = unwrap(recv.child_by_field_name("function"))
            args = [a for a in (recv.child_by_field_name("arguments").named_children
                                if recv.child_by_field_name("arguments") is not None else ()) if a.type != "comment"]
            if fn is not None and txt(fn).endswith("model") and len(args) == 1:
                name = self.name_value(f, args[0], call)
                return self._named(name, f.rel) if name else None
            return None
        if recv.type == "this":
            fm = self.reg.files.get(f.rel)
            func = f._enclosing(call, ("function_expression", "function", "method_definition", "function_declaration"))
            if fm is not None and func is not None and func.start_byte in fm.statics:
                var = fm.statics[func.start_byte]
                for m in fm.models:
                    if m.schema is not None and m.schema.var == var:
                        return m
        return None

    def sites(self, f) -> list:
        out = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            method = txt(fn.child_by_field_name("property"))
            if method == "save":
                if self.model_of(f, fn.child_by_field_name("object"), call) is None and self._doc_save(f, fn, call):
                    self.stats.see(NAME, f.test)
                    self.stats.miss(NAME, f.test, "doc.save(): read, change, save is counted, not written",
                                    f.rel, call.start_point[0] + 1)
                continue
            if method not in METHODS and method not in DRIVER_METHODS:
                continue
            recv = fn.child_by_field_name("object")
            model = self.model_of(f, recv, call) if method in METHODS else None
            line = call.start_point[0] + 1
            lib = NAME
            if model is None:
                driver, coll = self.driver_collection(f, recv, call) if method in DRIVER_METHODS else (False, None)
                if driver:
                    lib = DRIVER
                    self.stats.see(lib, f.test)
                    if not coll:
                        self.stats.miss(lib, f.test, "the collection's name is known only at run time", f.rel, line)
                        continue
                    model = Collection(coll)
                elif method in OWN:
                    self.stats.see(NAME, f.test)
                    self.stats.miss(NAME, f.test, "the receiver's model is not visible here", f.rel, line)
                    continue
                else:
                    continue
            else:
                self.stats.see(NAME, f.test)
            try:
                made, why = Call(self, f, call, fn, model, method, lib).run()
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                made, why = [], f"internal error ({type(e).__name__})"
            if not made:
                self.stats.miss(lib, f.test, why or "arguments could not be read", f.rel, line)
                continue
            self.stats.ok(lib, f.test, len(made))
            out.extend(made)
        return out

    def _doc_save(self, f, fn: Node, call: Node) -> bool:
        """`x.save()` on a document: a name whose value came from a model (`new Model(...)`, `Model.findOne(...)`)."""
        recv = unwrap(fn.child_by_field_name("object"))
        if recv is None or recv.type != "identifier":
            return False
        try:
            decl = f._decl(txt(recv), call)
        except Exception:
            decl = None
        if decl is None or decl[0].type != "variable_declarator":
            return False
        val = unwrap(decl[0].child_by_field_name("value"))
        while val is not None and val.type == "call_expression":
            inner = unwrap(val.child_by_field_name("function"))
            if inner is None or inner.type != "member_expression":
                return False
            if txt(inner.child_by_field_name("property")) in METHODS:
                return self.model_of(f, inner.child_by_field_name("object"), val) is not None
            val = unwrap(inner.child_by_field_name("object"))
        if val is not None and val.type == "new_expression":
            return self.model_of(f, val.child_by_field_name("constructor"), call) is not None
        return False


# ---- one call ---------------------------------------------------------------------------------------------------

class Call:
    def __init__(self, lib: Library, f, call: Node, fn: Node, model, method: str, library: str = NAME):
        self.lib, self.f, self.call, self.fn, self.m, self.method = lib, f, call, fn, model, method
        self.library = library
        self.driver = library == DRIVER
        a = call.child_by_field_name("arguments")
        self.args = [c for c in a.named_children if c.type != "comment"] if a is not None else []
        self.coll = model.collection
        self.notes: list[str] = []
        self.lean = False
        self._chain: list | None = None
        if model.collection_basis == "plural":
            self.notes.append(f"collection name {self.coll} derived from the model name")

    # -- values ---------------------------------------------------------------------------------------------------
    def arg(self, i: int) -> Node | None:
        return self.args[i] if i < len(self.args) else None

    def value(self, node: Node | None, at: Node | None = None, depth: int = 0):
        node = unwrap(node)
        at = at or self.call
        if node is None:
            return None
        if depth > o.SETTINGS["orm_max_object_depth"] + 6:
            return mark(txt(node))
        s = o.string_value(node)
        if s is not None:
            return s
        n = number(node)
        if n is not None and node.type in ("number", "unary_expression", "binary_expression"):
            return int(n) if float(n).is_integer() else n
        t = node.type
        if t in ("true", "false"):
            return t == "true"
        if t == "null":
            return None
        if t == "regex":
            pat = node.child_by_field_name("pattern")
            flags = node.child_by_field_name("flags")
            out = {"$regex": txt(pat)}
            if flags is not None and txt(flags):
                out["$options"] = txt(flags)
            return out
        if t == "array":
            items = [c for c in node.named_children if c.type != "comment"]
            if any(c.type == "spread_element" for c in items):
                return mark(txt(node))
            return [self.value(c, at, depth + 1) for c in items]
        if t == "object":
            return self.obj(node, at, depth + 1)
        if t in ("identifier", "shorthand_property_identifier"):
            got = self._const(node, at, depth)
            if got is not None:
                return got
        return mark(txt(node))

    def _const(self, node: Node, at: Node, depth: int):
        """A `const` bound to a literal or an object (the object with its later assignments)."""
        name = txt(node)
        if name == "undefined":
            return None
        try:
            decl = self.f._decl(name, at)
        except Exception:
            decl = None
        if decl is None or decl[2] or decl[0].type != "variable_declarator":
            return None
        val = unwrap(decl[0].child_by_field_name("value"))
        if val is None or val.start_byte <= node.start_byte <= val.end_byte:
            return None
        if val.type == "object":
            return self.obj(node, at, depth + 1)
        kind = decl[0].parent.child(0) if decl[0].parent is not None else None
        if kind is not None and txt(kind) == "const" and (o.literal(val) is not None or val.type == "regex"):
            return self.value(val, decl[0], depth + 1)
        if kind is not None and txt(kind) == "const" and val.type == "array":
            got = self.value(val, decl[0], depth + 1)
            return got if not (isinstance(got, str) and got.startswith("«")) else None
        return None

    def obj(self, node: Node | None, at: Node | None = None, depth: int = 0):
        """An object argument as a dict; `«expr»` when it is not an object that can be read here."""
        node = unwrap(node)
        at = at or self.call
        if node is None:
            return None
        if node.type in ("identifier", "shorthand_property_identifier"):
            res = as_object(self.f, node, at)
            if res is None:
                got = self._const(node, at, depth) if node.type == "identifier" and depth == 0 else None
                return got if isinstance(got, dict) else mark(txt(node))
            decl = self.f._decl(txt(node), at)
            lit = unwrap(decl[0].child_by_field_name("value"))
            out = self.obj(lit, decl[0], depth + 1)
            if not isinstance(out, dict):
                return mark(txt(node))
            own = as_object(self.f, lit, decl[0])
            for k, v in res.entries[len(own.entries) if own else 0:]:
                out[k] = self.value(v, at, depth + 1)
            for k, v, _src in res.maybe:
                out.setdefault(OPTIONAL, {})[k] = self.value(v, at, depth + 1)
            for extra in res.extra[len(own.extra) if own else 0:]:
                out[mark(extra)] = mark(extra)
            return out
        if node.type != "object":
            return mark(txt(node))
        out: dict = {}
        for c in node.named_children:
            if c.type == "pair":
                k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
                if k is None or v is None:
                    continue
                if k.type == "computed_property_name":
                    out[mark(txt(k))] = self.value(v, at, depth + 1)
                    continue
                key = o.string_value(k)
                key = key if key is not None else txt(k)
                if o.is_undefined(v):
                    continue
                out[key] = self.value(v, at, depth + 1)
            elif c.type == "shorthand_property_identifier":
                out[txt(c)] = self.value(c, at, depth + 1)
            elif c.type == "spread_element" and c.named_children:
                inner = unwrap(c.named_children[0])
                sub = self.obj(inner, at, depth + 1) if inner is not None and inner.type in ("object", "identifier") else None
                if isinstance(sub, dict):
                    opt = sub.pop(OPTIONAL, None)
                    out.update(sub)
                    if opt:
                        out.setdefault(OPTIONAL, {}).update(opt)
                    continue
                cond = conditional_spread(self.f, inner, at) if inner is not None else None
                if cond is not None:
                    for k, v in cond:
                        out.setdefault(OPTIONAL, {})[k] = self.value(v, at, depth + 1)
                    continue
                out[mark("..." + txt(inner))] = mark("..." + txt(inner))
        if OPTIONAL in out:            # kept last: the parts every run has come first
            out[OPTIONAL] = out.pop(OPTIONAL)
        return out

    # -- shapes ---------------------------------------------------------------------------------------------------
    def sort(self, node: Node | None):
        node = unwrap(node)
        s = o.string_value(node)
        if s is not None:
            out = {}
            for part in s.split():
                out[part.lstrip("-+")] = -1 if part.startswith("-") else 1
            return out
        got = self.obj(node)
        if isinstance(got, dict):
            return {k: ({"asc": 1, "ascending": 1, "desc": -1, "descending": -1}.get(v.lower(), v) if isinstance(v, str) else v)
                    for k, v in got.items()}
        return got

    def projection(self, node: Node | None):
        node = unwrap(node)
        if node is None or node.type == "null":
            return None
        s = o.string_value(node)
        if s is not None:
            out = {}
            for part in s.split():
                if part.startswith("+"):
                    continue          # a field the schema hides, added back: the rest of the default projection stays
                out[part.lstrip("-")] = 0 if part.startswith("-") else 1
            return out or None
        if node.type == "array":
            items = [o.string_value(c) for c in node.named_children if c.type != "comment"]
            if all(items):
                return {i: 1 for i in items}
        return self.obj(node)

    def num(self, node: Node | None):
        node = unwrap(node)
        n = number(node)
        if n is not None:
            return int(n)
        return mark(txt(node)) if node is not None else None

    def options(self, node: Node | None) -> dict:
        got = self.obj(node) if node is not None else {}
        if not isinstance(got, dict):
            self.notes.append("options known only at run time")
            return {}
        res = {}
        for c in (unwrap(node).named_children if node is not None and unwrap(node) is not None and unwrap(node).type == "object" else ()):
            if c.type == "pair":
                res[txt(c.child_by_field_name("key"))] = c.child_by_field_name("value")
        got["__nodes"] = res
        return got

    def chain(self) -> list[tuple[str, list[Node], Node]]:
        """The methods chained on the call (`Model.find(q).sort(s).limit(n).lean()`), and on the variable it is kept
        in later in the same function (`let q = Model.find(f); q = q.sort(s); return q.lean()`)."""
        if self._chain is not None:
            return self._chain
        out = []
        cur = self.call
        while True:
            p = cur.parent
            while p is not None and p.type in ("parenthesized_expression", "non_null_expression"):
                cur, p = p, p.parent
            obj = p.child_by_field_name("object") if p is not None and p.type == "member_expression" else None
            if obj is None or (obj.start_byte, obj.end_byte) != (cur.start_byte, cur.end_byte):
                break
            g = p.parent
            if g is None or g.type != "call_expression":
                break
            name = txt(p.child_by_field_name("property"))
            if name not in CHAIN:
                break
            a = g.child_by_field_name("arguments")
            out.append((name, [c for c in a.named_children if c.type != "comment"] if a is not None else [], g))
            cur = g
        self._chain = out + self._continued(cur)
        return self._chain

    def _continued(self, top: Node) -> list[tuple[str, list[Node], Node]]:
        decl = top.parent
        while decl is not None and decl.type in o.UNWRAP:
            if decl.type == "await_expression":
                return []             # the documents, not the query
            decl = decl.parent
        if decl is None or decl.type != "variable_declarator":
            return []
        var = txt(decl.child_by_field_name("name"))
        scope = decl.parent
        while scope is not None and scope.type not in o.FUNC_TYPES and scope.type != "program":
            scope = scope.parent
        if scope is None or not re.fullmatch(r"[\w$]+", var):
            return []
        out = []
        budget = o.SETTINGS["orm_max_chain_statements"] * 50
        stack = [scope]
        while stack and budget > 0:
            n = stack.pop()
            budget -= 1
            if n.end_byte <= decl.end_byte or (n is not scope and n.type in o.FUNC_TYPES):
                continue
            if n.type == "call_expression" and n.start_byte > decl.end_byte:
                steps, root = [], n
                while root is not None and root.type == "call_expression":
                    fn = unwrap(root.child_by_field_name("function"))
                    if fn is None or fn.type != "member_expression":
                        break
                    a = root.child_by_field_name("arguments")
                    steps.append((txt(fn.child_by_field_name("property")),
                                  [c for c in a.named_children if c.type != "comment"] if a is not None else [], root))
                    root = unwrap(fn.child_by_field_name("object"))
                if root is not None and root.type == "identifier" and txt(root) == var and steps:
                    steps.reverse()
                    known = [st for st in steps if st[0] in CHAIN]
                    if o._conditional_between(n, scope):
                        self.notes.extend(f".{st[0]}() under a condition not applied" for st in known if st[0] != "populate")
                        known = [st for st in known if st[0] == "populate"]
                    out.extend(known)
                    continue
                args = n.child_by_field_name("arguments")
                if args is not None and any(txt(unwrap(a)) == var for a in args.named_children):
                    self.notes.append(f"query passed to {o.norm_expr(txt(n.child_by_field_name('function')))[:40]}(): "
                                      "what it adds is not read")
            stack.extend(reversed(n.children))
        return out

    # -- the command ----------------------------------------------------------------------------------------------
    def run(self) -> tuple[list, str]:
        m = self.method
        if m in ("find", "findOne", "findById", "exists"):
            return self.find(), ""
        if m == "countDocuments":
            return self.sites([self.count(self.obj(self.arg(0)) if self.arg(0) is not None else {})]), ""
        if m == "distinct":
            q = self.obj(self.arg(1)) if self.arg(1) is not None else None
            cmd = {"distinct": self.coll, "key": self.value(self.arg(0))}
            if q:
                cmd["query"] = q
            return self.sites([command(cmd)], statement_chain=True), ""
        if m == "aggregate":
            return self.aggregate()
        return self.write()

    def count(self, q) -> str:
        pipe = [{"$match": q if q is not None else {}}, {"$group": {"_id": None, "n": {"$sum": 1}}}]
        return command({"aggregate": self.coll, "pipeline": pipe, "cursor": {}})

    def find(self) -> list:
        m = self.method
        cmd: dict = {"find": self.coll}
        if m == "findById":
            q = {"_id": self.value(self.arg(0))}
        else:
            q = self.obj(self.arg(0)) if self.arg(0) is not None else {}
        if self.driver:         # the driver: find(filter, options), the projection inside the options
            proj = None
            opts = self.options(self.arg(1)) if self.arg(1) is not None else {}
        else:
            proj = self.projection(self.arg(1)) if m != "exists" else {"_id": 1}
            opts = self.options(self.arg(2)) if self.arg(2) is not None else {}
        nodes = opts.pop("__nodes", {})
        if "sort" in nodes:
            cmd["sort"] = self.sort(nodes["sort"])
        for key in ("limit", "skip"):
            if key in nodes:
                cmd[key] = self.num(nodes[key])
        if "projection" in nodes and proj is None:
            proj = self.projection(nodes["projection"])
        if "lean" in nodes:
            self.lean = True
        populate = list(nodes.get("populate") and [nodes["populate"]] or [])
        counted = False
        for name, args, _node in self.chain():
            a0 = args[0] if args else None
            if name == "sort":
                cmd["sort"] = self.sort(a0)
            elif name in ("limit", "skip"):
                cmd[name] = self.num(a0)
            elif name in ("select", "projection", "project"):
                proj = self.projection(a0)
            elif name == "lean":
                self.lean = not (a0 is not None and txt(unwrap(a0)) == "false")
            elif name == "populate":
                populate.append(args)
            elif name == "hint":
                cmd["hint"] = self.value(a0)
            elif name in ("countDocuments", "count"):
                counted = True
            elif name in ("where", "equals", "gt", "gte", "lt", "lte", "in", "nin", "ne", "or", "and"):
                self.notes.append(f".{name}() in the chain is not read")
                if isinstance(q, dict):
                    q[mark(f".{name}(...)")] = mark(f".{name}(...)")
            elif name == "collation":
                self.notes.append("collation not written")
        if q:
            cmd["filter"] = q
        if counted:
            return self.sites([self.count(q)])
        if m in ("findOne", "findById", "exists"):
            cmd["limit"] = 1
        if proj:
            cmd["projection"] = proj
        out = [command(cmd)]
        extra = []
        for p in populate:
            extra.extend(self.populate(p if isinstance(p, list) else [p]))
        return self.sites(out) + self.sites(extra, operation="populate")

    def populate(self, args: list[Node]) -> list[str]:
        """One read per path: `{_id: {$in: <the ids in that path>}}` on the referenced collection."""
        specs: list[tuple[str, object, object, str]] = []      # (path, select, match, model name)
        first = unwrap(args[0]) if args else None

        def take(node: Node | None, select_node: Node | None = None) -> None:
            node = unwrap(node)
            if node is None:
                return
            s = o.string_value(node)
            if s is not None:
                sel = self.projection(select_node) if select_node is not None else None
                for path in s.split():
                    specs.append((path, sel, None, ""))
                return
            if node.type == "array":
                for c in node.named_children:
                    if c.type != "comment":
                        take(c)
                return
            got = self.obj(node)
            if isinstance(got, dict) and isinstance(got.get("path"), str) and not got["path"].startswith("«"):
                nodes = {}
                for c in (node.named_children if node.type == "object" else ()):
                    if c.type == "pair":
                        nodes[txt(c.child_by_field_name("key"))] = c.child_by_field_name("value")
                sel = self.projection(nodes["select"]) if "select" in nodes else None
                model = got.get("model") if isinstance(got.get("model"), str) else ""
                for path in got["path"].split():
                    specs.append((path, sel, got.get("match"), model))
                return
            if node.type == "identifier":
                try:
                    decl = self.f._decl(txt(node), self.call)
                except Exception:
                    decl = None
                if decl is not None and decl[0].type == "variable_declarator" and not decl[2]:
                    val = unwrap(decl[0].child_by_field_name("value"))
                    if val is not None and val.type in ("array", "object", "string"):
                        take(val)
                        return
            self.notes.append(f"populate {o.norm_expr(txt(node))[:40]} known only at run time")

        take(first, args[1] if len(args) > 1 else None)
        out = []
        for path, sel, match, model_name in specs:
            ref = model_name or self.m.refs.get(path)
            if not ref:
                self.notes.append(f"populate {path}: no ref in the schema")
                continue
            coll = self.lib.reg.collection_of(ref)
            q: dict = {"_id": {"$in": f"«{path} of the results»"}}
            if isinstance(match, dict):
                q.update(match)
            cmd = {"find": coll, "filter": q}
            if sel:
                cmd["projection"] = sel
            out.append(command(cmd))
            self.notes.append(f"populate {path}: once per result set")
        return out

    def aggregate(self) -> tuple[list, str]:
        node = unwrap(self.arg(0))
        if node is None:
            return [], "pipeline built by chained stages"
        if node.type == "identifier":
            got = o.list_items(self.f, node, self.call)
            if got is None:
                return [], "pipeline built at run time"
            sure, maybe = got
            if maybe or len(sure) != len(o.array_items(unwrap(self.f._decl(txt(node), self.call)[0].child_by_field_name("value"))) or []):
                return [], "pipeline built by pushes"
            stages = [self.value(s) for s in sure]
        elif node.type == "array":
            if any(c.type == "spread_element" for c in node.named_children):
                return [], "pipeline built at run time"
            stages = [self.value(c) for c in node.named_children if c.type != "comment"]
        else:
            return [], "pipeline built at run time"
        if not stages or not all(isinstance(s, dict) for s in stages):
            return [], "pipeline built at run time"
        return self.sites([command({"aggregate": self.coll, "pipeline": stages, "cursor": {}})]), ""

    def update_doc(self, node: Node | None):
        """Mongoose wraps the fields of an update that are not operators into `$set`."""
        got = self.value(node)
        if isinstance(got, list):
            return got                      # an aggregation-pipeline update
        if not isinstance(got, dict):
            return got
        out: dict = {}
        for k, v in got.items():
            if k.startswith("$") or k == OPTIONAL:
                if isinstance(out.get(k), dict) and isinstance(v, dict):
                    out[k].update(v)
                else:
                    out[k] = v
            else:
                out.setdefault("$set", {})[k] = v
        return out

    def write(self) -> tuple[list, str]:
        m = self.method
        if m in ("create", "insertMany", "insertOne"):
            a0 = unwrap(self.arg(0))
            if a0 is None:
                return [], "no document"
            docs = self.value(a0)
            if m == "insertOne":
                docs = [docs]
            elif m == "create" and a0.type != "array":
                docs = [docs] + [self.value(a) for a in self.args[1:] if unwrap(a) is not None and unwrap(a).type == "object"]
            return self.sites([command({"insert": self.coll, "documents": docs})]), ""
        if m == "bulkWrite":
            self.notes.append("bulkWrite: one command per kind of operation")
            return self.sites([command({"bulkWrite": self.coll, "ops": self.value(self.arg(0))})]), ""
        by_id = m.startswith("findById")
        q = {"_id": self.value(self.arg(0))} if by_id else (self.obj(self.arg(0)) if self.arg(0) is not None else {})
        if m in ("deleteOne", "deleteMany"):
            return self.sites([command({"delete": self.coll, "deletes": [{"q": q, "limit": 1 if m == "deleteOne" else 0}]})]), ""
        if m in ("findOneAndDelete", "findByIdAndDelete", "findOneAndRemove", "findByIdAndRemove"):
            opts = self.options(self.arg(1))
            nodes = opts.pop("__nodes", {})
            cmd = {"findAndModify": self.coll, "query": q, "remove": True}
            if "sort" in nodes:
                cmd["sort"] = self.sort(nodes["sort"])
            return self.sites([command(cmd)]), ""
        replace = m in ("replaceOne", "findOneAndReplace")
        u = self.value(self.arg(1)) if replace or self.driver else self.update_doc(self.arg(1))
        opts = self.options(self.arg(2))
        nodes = opts.pop("__nodes", {})
        upsert = opts.get("upsert") if isinstance(opts.get("upsert"), bool) else (mark(txt(nodes["upsert"])) if "upsert" in nodes else False)
        if m in ("updateOne", "updateMany", "replaceOne"):
            cmd = {"update": self.coll, "updates": [{"q": q, "u": u, "upsert": upsert, "multi": m == "updateMany"}]}
            return self.sites([command(cmd)]), ""
        cmd = {"findAndModify": self.coll, "query": q, "update": u, "upsert": upsert,
               "new": opts.get("new") is True or opts.get("returnDocument") == "after" or opts.get("returnOriginal") is False}
        if "sort" in nodes:
            cmd["sort"] = self.sort(nodes["sort"])
        proj = self.projection(nodes.get("projection") or nodes.get("fields") or nodes.get("select"))
        if proj:
            cmd["fields"] = proj
        for name, args, _n in self.chain():
            if name == "lean":
                self.lean = True
            elif name in ("select", "projection", "project") and args:
                cmd["fields"] = self.projection(args[0])
        return self.sites([command(cmd)]), ""

    def sites(self, statements: list[str], operation: str = "", statement_chain: bool = False) -> list:
        if statement_chain:
            for name, _a, _n in self.chain():
                if name == "lean":
                    self.lean = True
        out = []
        expr = self.args[0] if self.args else None
        for sql in statements:
            table = json.loads(sql)
            coll = next((table[k] for k in ("find", "aggregate", "distinct", "findAndModify", "update", "delete",
                                            "insert", "bulkWrite") if isinstance(table.get(k), str)), self.coll)
            site = o.make_site(self.f, self.call, txt(self.fn), ENGINE, sql, expr, library=self.library, table=coll,
                               operation=operation or self.method, notes=self.notes)
            site.engine_evidence = {"basis": "package"}
            site.orm["mechanism"] = "orm_api_in_loop" if site.in_loop else "orm_api"
            if self.lean:
                site.orm["lean"] = True
            out.append(site)
        return out


__all__ = ["Library", "command", "pluralize"]
