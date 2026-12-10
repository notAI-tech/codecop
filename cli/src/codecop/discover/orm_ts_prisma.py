"""Prisma client calls (`prisma.<model>.<operation>({...})`) as SQL sites.

The schema is read in full: models, `@map` / `@@map`, ids and compound uniques, relations with
`@relation(fields, references)`, and implicit many-to-many tables. A call is recognised by its shape and the
schema together: the method is a Prisma operation and the property before it is a model of the schema
(`prisma.user`, `tx.user` inside `$transaction`, `this.prisma.user`, `ctx.prisma.user`, a repository's client).

What Prisma runs is written as it would run it, simplified: one statement for the model; relations in `include` /
`select` are one more statement per relation level (`WHERE fk IN (parent ids)`) unless the schema enables
`relationJoins` (then LATERAL joins in the one statement) or the call says `relationLoadStrategy`.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node

from . import orm_ts as o
from .base import read_text
from .orm_ts import as_object, mark, mark_node, txt, unwrap

NAME = "prisma"
READS = {"findMany", "findFirst", "findFirstOrThrow", "findUnique", "findUniqueOrThrow"}
OPS = READS | {"create", "createMany", "createManyAndReturn", "update", "updateMany", "updateManyAndReturn", "upsert",
               "delete", "deleteMany", "count", "aggregate", "groupBy"}
SCALARS = {"String", "Int", "BigInt", "Float", "Decimal", "Boolean", "DateTime", "Json", "Bytes"}
# receivers that are known not to be a Prisma client although `x.<model>.<op>(` matches (tRPC callers and hooks)
NOT_CLIENT = re.compile(r"^(?:caller|trpc|api|utils|router|t|trpcClient|queryClient)\b")
SURE_CLIENT = re.compile(r"prisma|\btx\b|trx|transaction|\bdb\b|Db\b|client|\$extends|\$replica", re.I)
CMP = {"lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
AGGREGATES = {"_sum": "SUM", "_avg": "AVG", "_min": "MIN", "_max": "MAX"}
_BLOCK = re.compile(r"(?m)^[ \t]*(model|enum|type|view)\s+(\w+)\s*\{")
_FIELD = re.compile(r"^\s*(\w+)\s+(Unsupported\(\"[^\"]*\"\)|\w+)(\[\])?(\?)?(.*)$")


class Field:
    __slots__ = ("name", "type", "is_list", "column", "relation", "rel_name", "fk", "refs", "is_id", "unique", "generated")

    def __init__(self, name, type_, is_list):
        self.name, self.type, self.is_list = name, type_, is_list
        self.column = name
        self.relation = False
        self.rel_name = ""
        self.fk: list[str] = []         # this model's fields that hold the key (`fields: [...]`)
        self.refs: list[str] = []       # the other model's fields they point at
        self.is_id = self.unique = False
        self.generated = False          # the client makes the value and sends it: @default(cuid()), @updatedAt


class Model:
    def __init__(self, name: str):
        self.name = name
        self.table = name
        self.schema = ""
        self.fields: dict[str, Field] = {}
        self.pk: list[str] = []
        self.compound: dict[str, list[str]] = {}     # name of a compound unique / id -> its fields

    def scalars(self) -> list[Field]:
        return [f for f in self.fields.values() if not f.relation]


def _names(arg: str) -> list[str]:
    m = re.search(r"\[([^\]]*)\]", arg)
    return [n.group(1) for n in (re.match(r"\s*(\w+)", p) for p in m.group(1).split(",")) if n] if m else []


class Schema:
    """One Prisma schema (possibly several files)."""

    def __init__(self, base: str, texts: list[str]):
        self.base = base                # directory the schema serves (the package that holds `prisma/`)
        self.models: dict[str, Model] = {}
        self.by_accessor: dict[str, Model] = {}
        self.engine = ""
        self.relation_joins = False
        self.native_distinct = False
        blocks = []
        for text in texts:
            m = re.search(r"datasource\s+\w+\s*\{[^}]*?provider\s*=\s*\"(\w+)\"", text, re.S)
            if m:
                from .typescript import PRISMA_PROVIDERS
                self.engine = PRISMA_PROVIDERS.get(m.group(1), "")
            m = re.search(r"previewFeatures\s*=\s*\[([^\]]*)\]", text)
            if m:
                self.relation_joins = self.relation_joins or "relationJoins" in m.group(1)
                self.native_distinct = self.native_distinct or "nativeDistinct" in m.group(1)
            for b in _BLOCK.finditer(text):
                end = text.find("\n}", b.end())
                if end >= 0:
                    blocks.append((b.group(1), b.group(2), text[b.end(): end]))
        enums = {name for kind, name, _ in blocks if kind == "enum"}
        composites = {name for kind, name, _ in blocks if kind == "type"}
        for kind, name, body in blocks:
            if kind not in ("model", "view"):
                continue
            model = Model(name)
            for raw in body.split("\n"):
                line = raw.split("//")[0].strip()
                if not line:
                    continue
                if line.startswith("@@"):
                    head, _, arg = line.partition("(")
                    if head == "@@map":
                        mm = re.search(r"\"([^\"]+)\"", arg)
                        if mm:
                            model.table = mm.group(1)
                    elif head == "@@schema":
                        mm = re.search(r"\"([^\"]+)\"", arg)
                        model.schema = mm.group(1) if mm else ""
                    elif head in ("@@id", "@@unique"):
                        cols = _names(arg)
                        named = re.search(r"\bname\s*:\s*\"([^\"]+)\"", arg)
                        if cols:
                            model.compound[named.group(1) if named else "_".join(cols)] = cols
                            if head == "@@id":
                                model.pk = cols
                    continue
                fm = _FIELD.match(line)
                if not fm:
                    continue
                fname, ftype, is_list, _opt, rest = fm.groups()
                base = ftype.split("(")[0]
                field = Field(fname, base, bool(is_list))
                if base not in SCALARS and base not in enums and base != "Unsupported" and base not in composites:
                    field.relation = True
                    rm = re.search(r"@relation\(((?:[^()]|\([^()]*\))*)\)", rest)
                    if rm:
                        arg = rm.group(1)
                        nm = re.match(r"\s*(?:name\s*:\s*)?\"([^\"]+)\"", arg)
                        field.rel_name = nm.group(1) if nm else ""
                        fk = re.search(r"\bfields\s*:\s*(\[[^\]]*\])", arg)
                        rf = re.search(r"\breferences\s*:\s*(\[[^\]]*\])", arg)
                        field.fk = _names(fk.group(1)) if fk else []
                        field.refs = _names(rf.group(1)) if rf else []
                else:
                    mapped = re.search(r"@map\(\s*\"([^\"]+)\"", rest)
                    if mapped:
                        field.column = mapped.group(1)
                    field.is_id = bool(re.search(r"@id\b", rest))
                    field.unique = bool(re.search(r"@unique\b", rest))
                    field.generated = bool(re.search(r"@default\(\s*(?:cuid|uuid|nanoid|ulid)\(|@updatedAt\b", rest))
                    if field.is_id:
                        model.pk = [fname]
                model.fields[fname] = field
            if model.fields:
                self.models[name] = model
                self.by_accessor[name[0].lower() + name[1:]] = model
        for m in self.models.values():        # a relation to something that is not a model is not a relation
            for f in m.fields.values():
                if f.relation and f.type not in self.models:
                    f.relation = False

    # -- relations ------------------------------------------------------------------
    def opposite(self, model: Model, field: Field) -> Field | None:
        other = self.models.get(field.type)
        if other is None:
            return None
        cands = [f for f in other.fields.values() if f.relation and f.type == model.name and f.rel_name == field.rel_name
                 and not (other is model and f is field)]
        if other is model and len(cands) > 1:
            cands = [f for f in cands if bool(f.fk) != bool(field.fk)] or cands
        return cands[0] if cands else None

    def link(self, model: Model, field: Field):
        """How `model.field` joins its target: ("fk", [(own column, target column)]) when the key is on this side,
        ("back", [(own column, target column)]) when it is on the other, ("m2m", join table, own column, target
        column, own id column, target id column) for an implicit many-to-many. None when it cannot be told."""
        target = self.models.get(field.type)
        if target is None:
            return None
        if field.fk and len(field.fk) == len(field.refs):
            try:
                return ("fk", [(model.fields[a].column, target.fields[b].column) for a, b in zip(field.fk, field.refs)])
            except KeyError:
                return None
        opp = self.opposite(model, field)
        if opp is not None and opp.fk and len(opp.fk) == len(opp.refs):
            try:
                return ("back", [(model.fields[b].column, target.fields[a].column) for a, b in zip(opp.fk, opp.refs)])
            except KeyError:
                return None
        if field.is_list and (opp is None or opp.is_list) and len(model.pk) == 1 and len(target.pk) == 1:
            first, second = sorted([model.name, target.name])
            table = "_" + (field.rel_name or f"{first}To{second}")
            if model is target:
                own = "A" if opp is None or field.name < opp.name else "B"
            else:
                own = "A" if model.name == first else "B"
            return ("m2m", table, own, "B" if own == "A" else "A", model.fields[model.pk[0]].column,
                    target.fields[target.pk[0]].column)
        return None


def load_schemas(ctx, root, files) -> list[Schema]:
    groups: dict[str, list[str]] = {}
    for f in sorted(files):
        if not f.endswith(".prisma"):
            continue
        d = f.rpartition("/")[0]
        home = next((g for g in groups if d == g or d.startswith(g + "/") or g.startswith(d + "/") or (not g and not d)), None)
        groups.setdefault(home if home is not None else d, []).append(f)
    out = []
    for d, names in groups.items():
        texts = [t for t in (read_text(root / n) for n in names) if t is not None]
        parts = d.split("/") if d else []
        base = "/".join(parts[: len(parts) - 1 - parts[::-1].index("prisma")]) if "prisma" in parts else d
        try:
            schema = Schema(base, texts)
        except Exception:
            continue
        if schema.models:
            out.append(schema)
    return out


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        from . import list_files         # the .prisma files: the extractor is handed source files only
        self.schemas = load_schemas(ctx, root, [f for f in list_files(root) if f.endswith(".prisma")])
        self.active = bool(self.schemas)
        ctx.orm_prisma_schemas = self.schemas        # Kysely types are often generated from the Prisma schema
        accessors = sorted({a for s in self.schemas for a in s.by_accessor}, key=len, reverse=True)
        ops = "|".join(sorted(OPS, key=len, reverse=True))
        self.pre = re.compile(rb"\.\s*(?:" + "|".join(map(re.escape, accessors)).encode() + rb")\s*\.\s*(?:" + ops.encode()
                              + rb")\s*\(|\]\s*\.\s*(?:findMany|findFirst|findUnique|updateMany|deleteMany|upsert)\s*\(") \
            if accessors else None

    def wants(self, rel: str, src: bytes, deps) -> bool:
        return self.pre is not None and bool(self.pre.search(src))

    def prepare(self, wanted) -> None:
        pass

    def schema_for(self, rel: str, accessor: str) -> Schema | None:
        having = [s for s in self.schemas if accessor in s.by_accessor]
        if len(having) <= 1:
            return having[0] if having else None
        d = os.path.dirname(rel)
        near = [s for s in having if not s.base or d == s.base or d.startswith(s.base + "/")]
        if near:
            return max(near, key=lambda s: len(s.base))
        return max(having, key=lambda s: len(s.models))

    def sites(self, f) -> list:
        out = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            op = txt(fn.child_by_field_name("property"))
            if op not in OPS:
                continue
            args_node = call.child_by_field_name("arguments")
            if args_node is None or args_node.type != "arguments":
                continue
            holder = unwrap(fn.child_by_field_name("object"))
            if holder is None:
                continue
            line = call.start_point[0] + 1
            if holder.type == "subscript_expression":
                recv = txt(holder.child_by_field_name("object"))
                if SURE_CLIENT.search(recv) and not NOT_CLIENT.match(recv):
                    self.stats.see(NAME, f.test)
                    self.stats.miss(NAME, f.test, "model chosen at run time (client[model])", f.rel, line)
                continue
            if holder.type != "member_expression":
                continue
            accessor = txt(holder.child_by_field_name("property"))
            schema = self.schema_for(f.rel, accessor)
            if schema is None:
                continue
            recv = txt(holder.child_by_field_name("object"))
            if NOT_CLIENT.match(recv):
                continue
            self.stats.see(NAME, f.test)
            model = schema.by_accessor[accessor]
            args = [a for a in args_node.named_children if a.type != "comment"]
            try:
                made = Call(self, f, call, schema, model, op, args, recv).run()
            except Exception as e:      # an odd call is counted, never fatal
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


class Call:
    """One client call being translated."""

    def __init__(self, lib: Library, f, call: Node, schema: Schema, model: Model, op: str, args: list[Node], recv: str):
        self.lib, self.f, self.call, self.schema, self.model, self.op, self.args = lib, f, call, schema, model, op, args
        self.engine = schema.engine or f.ctx.prisma_provider(f.rel) or f.file_engine()
        self.notes: list[str] = []
        self.level = 2 if SURE_CLIENT.search(recv) else 1
        if self.level == 1:
            self.notes.append(f"receiver `{o.trim(recv, 40)}` taken to be a Prisma client because `{model.name}` is a model")
        self.sink = txt(call.child_by_field_name("function"))
        self.qualify = False
        self.aliases = 0
        self.extra_sites: list[tuple[str, str, str]] = []     # (sql, table, note)

    # -- small helpers -----------------------------------------------------------------
    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def table(self, model: Model) -> str:
        return (self.q(model.schema) + "." if model.schema and model.schema != "public" else "") + self.q(model.table)

    def col(self, ref: str | None, column: str) -> str:
        return f"{ref}.{self.q(column)}" if ref else self.q(column)

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        self.notes.append(note)

    def obj(self, node: Node | None):
        return as_object(self.f, node, self.call)

    def like(self, colref: str, pattern: str, insensitive: bool) -> str:
        if self.engine == "mysql":
            parts = [p.strip() for p in pattern.split("||")]
            return f"{colref} LIKE CONCAT({', '.join(parts)})" if len(parts) > 1 else f"{colref} LIKE {pattern}"
        return f"{colref} {'ILIKE' if insensitive else 'LIKE'} {pattern}"

    # -- where -------------------------------------------------------------------------
    def where(self, node: Node | None, model: Model, ref: str | None) -> str:
        """The predicate of a `where` object ("" when there is none)."""
        preds = self._preds(node, model, ref)
        if preds is None:
            return mark_node(unwrap(node))
        return " AND ".join(preds)

    @staticmethod
    def _optional(pred: str) -> str:
        """A predicate the code adds under a condition, as SQL inside one «optional: ...» (its values written bare)."""
        return mark("optional: " + pred.replace("«", "").replace("»", ""))

    def _preds(self, node: Node | None, model: Model, ref: str | None) -> list[str] | None:
        """The predicates of a `where` value; None when it is not an object (or a ternary of objects) read here."""
        node = unwrap(node)
        if node is None or o.is_undefined(node):
            return []
        if node.type == "ternary_expression":
            # `where: c ? {a, b, role} : {a, b}`: what both branches filter on stays, what one adds is an optional filter
            a = self._preds(node.child_by_field_name("consequence"), model, ref)
            b = self._preds(node.child_by_field_name("alternative"), model, ref)
            if a is None or b is None:
                return None
            common = [p for p in a if p in b]
            only_a, only_b = [p for p in a if p not in b], [p for p in b if p not in a]
            if only_a and only_b:
                self.notes.append("the where object is chosen at run time; the other branch adds " + " AND ".join(only_b)[:200])
            extra = only_a or only_b
            if extra:
                self.notes.append("filters chosen by a condition: " + txt(node.child_by_field_name("condition"))[:80])
            return common + ([self._optional(" AND ".join(extra))] if extra else [])
        obj = self.obj(node)
        if obj is None:
            return None
        preds = [p for p in (self.cond(k, v, model, ref) for k, v in obj.entries) if p]
        extra = list(obj.extra)
        for c in node.named_children if node.type == "object" else []:
            # `...(c ? { k: v } : {})`, `...(c && { k: v })`: filters added under a condition
            inner = unwrap(c.named_children[0]) if c.type == "spread_element" and c.named_children else None
            got = o.conditional_spread(self.f, inner, self.call) if inner is not None else None
            if got is None or "..." + txt(inner) not in extra:
                continue
            extra.remove("..." + txt(inner))
            for k, v in got:
                p = self.cond(k, v, model, ref)
                preds.append(self._optional(p) if p else mark("optional: " + txt(c)))
        preds += [mark(e) for e in extra]
        for k, v, text in obj.maybe:
            p = self.cond(k, v, model, ref) if k in model.fields or k in ("AND", "OR", "NOT") else ""
            preds.append(self._optional(p) if p else mark("optional: " + text))
        if obj.maybe:
            self.notes.append("filters added under a condition: " + ", ".join(dict.fromkeys(k for k, _v, _t in obj.maybe)))
        return preds

    def _each(self, node: Node, model: Model, ref: str | None) -> list[str] | None:
        """The predicates of `AND: [...]` / `OR: [...]`: one per element; None when the list is built at run time."""
        node = unwrap(node)
        items = o.array_items(node)
        if items is not None:
            out = []
            for it in items:
                p = self.where(it, model, ref)
                out.append(f"({p})" if p else "TRUE")
            return out
        if node is not None and node.type == "call_expression":       # xs.map((x) => ({ ... })): one predicate per element
            fn = unwrap(node.child_by_field_name("function"))
            cargs = [a for a in node.child_by_field_name("arguments").named_children] if node.child_by_field_name("arguments") else []
            if fn is not None and fn.type == "member_expression" and txt(fn.child_by_field_name("property")) in ("map", "flatMap") and cargs:
                body = o.callback_body(cargs[0])
                if body is not None and body.type == "object":
                    p = self.where(body, model, ref)
                    return [f"({p})" if p else "TRUE", mark("…for each of " + txt(fn.child_by_field_name("object")))]
        return None

    def cond(self, key: str, v: Node, model: Model, ref: str | None) -> str:
        if key in ("AND", "OR", "NOT"):
            uv = unwrap(v)
            if o.is_undefined(uv):
                return ""
            if uv is not None and uv.type in ("object", "identifier") and self.obj(uv) is not None:
                p = self.where(uv, model, ref)
                if not p:
                    return ""
                return f"NOT ({p})" if key == "NOT" else f"({p})"
            parts = self._each(uv, model, ref)
            if parts is None:
                return ("NOT " if key == "NOT" else "") + mark(f"{key}: {txt(uv)}")
            if not parts:
                return "FALSE" if key == "OR" else ""
            if key == "NOT":
                return " AND ".join(f"NOT {p}" for p in parts)
            joined = (" OR " if key == "OR" else " AND ").join(parts)
            return f"({joined})"
        field = model.fields.get(key)
        if field is None:
            cols = model.compound.get(key)
            sub = self.obj(v) if cols else None
            if sub is not None:           # `projectId_id: { projectId, id }`: a compound unique key
                return " AND ".join(p for p in (self.cond(k, x, model, ref) for k, x in sub.entries) if p)
            self.lower(1, f"`{key}` is not a field of {model.name}")
            return mark(f"{key}: {txt(v)}")
        if field.relation:
            return self.relation(field, v, model, ref)
        uv = unwrap(v)
        if field.is_list and uv is not None and uv.type in ("call_expression", "identifier", "member_expression") and self.obj(uv) is None:
            return mark(f"{key}: {txt(uv)}")       # a list filter object (has / hasSome / equals) built elsewhere
        return self.scalar(self.col(ref, field.column), v)

    def scalar(self, colref: str, v: Node) -> str:
        uv = unwrap(v)
        if uv is None or o.is_undefined(uv):
            return ""
        lit = o.literal(uv)
        if lit == "NULL":
            return f"{colref} IS NULL"
        if lit is not None:
            return f"{colref} = {lit}"
        obj = self.obj(uv) if uv.type in ("object", "identifier", "shorthand_property_identifier") else None
        if obj is None:
            return f"{colref} = {mark_node(uv)}"
        mode = obj.get("mode")
        insensitive = mode is not None and "insensitive" in txt(mode)
        preds = []
        for op, x in obj.entries:
            ux = unwrap(x)
            xl = o.literal(ux)
            val = o.value(ux)
            if op == "mode" or o.is_undefined(ux):
                continue
            if op == "equals":
                preds.append(f"{colref} IS NULL" if xl == "NULL" else self.like(colref, val, True) if insensitive else f"{colref} = {val}")
            elif op == "not":
                if xl == "NULL":
                    preds.append(f"{colref} IS NOT NULL")
                elif ux is not None and ux.type == "object":
                    inner = self.scalar(colref, ux)
                    preds.append(f"NOT ({inner})" if inner else "")
                else:
                    preds.append(f"{colref} <> {val}")
            elif op in ("in", "notIn"):
                preds.append(f"{colref} {'NOT IN' if op == 'notIn' else 'IN'} ({o.in_list(ux)})")
            elif op in ("lt", "lte", "gt", "gte"):
                preds.append(f"{colref} {CMP[op]} {val}")
            elif op == "contains":
                preds.append(self.like(colref, f"'%' || {val} || '%'", insensitive))
            elif op == "startsWith":
                preds.append(self.like(colref, f"{val} || '%'", insensitive))
            elif op == "endsWith":
                preds.append(self.like(colref, f"'%' || {val}", insensitive))
            elif op == "has":
                preds.append(f"{val} = ANY({colref})")
            elif op == "hasSome":
                preds.append(f"{colref} && {val}")
            elif op == "hasEvery":
                preds.append(f"{colref} @> {val}")
            elif op == "isEmpty":
                preds.append(f"{colref} = '{{}}'")
            elif op == "search":
                preds.append(f"to_tsvector({colref}) @@ to_tsquery({val})")
            else:           # Json filters (path, string_contains, array_contains ...) and anything newer
                preds.append(mark(f"{op}: {txt(ux)}"))
        preds += [mark(e) for e in obj.extra]
        preds = [p for p in preds if p]
        if not preds:
            return ""
        return " AND ".join(preds)

    def _alias(self, target: Model, ref: str | None) -> tuple[str, str]:
        """(FROM text, reference) for a related table inside a subquery; aliased so a self-relation stays distinct."""
        self.aliases += 1
        alias = self.q(f"j{self.aliases}")
        return f"{self.table(target)} AS {alias}", alias

    def _join_pred(self, link, ref: str, inner_ref: str) -> tuple[str, str]:
        """(extra FROM text, join predicate) between the outer reference and the related table's reference."""
        if link[0] in ("fk", "back"):
            return "", " AND ".join(f"{self.col(inner_ref, b)} = {self.col(ref, a)}" for a, b in link[1])
        _, jt, own, other, own_id, target_id = link
        jref = self.q(jt)
        return (f" INNER JOIN {jref} ON {self.col(jref, other)} = {self.col(inner_ref, target_id)}",
                f"{self.col(jref, own)} = {self.col(ref, own_id)}")

    def relation(self, field: Field, v: Node, model: Model, ref: str | None) -> str:
        uv = unwrap(v)
        if uv is None or o.is_undefined(uv):
            return ""
        self.qualify = True
        ref = ref or self.table(model)
        target = self.schema.models[field.type]
        link = self.schema.link(model, field)
        if link is None:
            self.lower(1, f"relation {model.name}.{field.name} could not be read from the schema")
            return mark(f"{field.name}: {txt(uv)}")

        def exists(inner: Node | None, negate: bool = False, negate_inner: bool = False) -> str:
            from_, iref = self._alias(target, ref)
            more, join = self._join_pred(link, ref, iref)
            p = self.where(inner, target, iref) if inner is not None else ""
            if negate_inner:
                p = f"NOT ({p})" if p else "FALSE"
            return f"{'NOT ' if negate else ''}EXISTS (SELECT 1 FROM {from_}{more} WHERE {join}{' AND ' + p if p else ''})"

        if o.literal(uv) == "NULL":
            if link[0] == "fk":
                return " AND ".join(f"{self.col(ref, a)} IS NULL" for a, _ in link[1])
            return exists(None, negate=True)
        obj = self.obj(uv)
        if obj is None:
            return mark(f"{field.name}: {txt(uv)}")
        keys = obj.keys()
        if keys and all(k in ("some", "every", "none", "is", "isNot") for k in keys) and not obj.extra:
            preds = []
            for k, inner in obj.entries:
                if o.is_undefined(inner):
                    continue
                if o.literal(inner) == "NULL":      # is: null / isNot: null
                    if link[0] == "fk":
                        preds.append(" AND ".join(f"{self.col(ref, a)} IS {'NOT ' if k == 'isNot' else ''}NULL" for a, _ in link[1]))
                    else:
                        preds.append(exists(None, negate=k == "is"))
                elif k in ("some", "is"):
                    preds.append(exists(inner))
                elif k in ("none", "isNot"):
                    preds.append(exists(inner, negate=True))
                else:
                    preds.append(exists(inner, negate=True, negate_inner=True))
            return " AND ".join(preds)
        return exists(uv)

    # -- columns and relations to load -----------------------------------------------------
    def columns(self, model: Model, ref: str | None, args, *, need: set[str] | None = None) -> tuple[list[str], list[tuple[Field, Node | None]], list[tuple[Field, Node | None]]]:
        """(select list, relations to load with their arguments, relations to count) for `select` / `include` /
        `omit`."""
        select = self.obj(args.get("select")) if args is not None and args.get("select") is not None else None
        include = self.obj(args.get("include")) if args is not None and args.get("include") is not None else None
        omit = self.obj(args.get("omit")) if args is not None and args.get("omit") is not None else None
        relations: list[tuple[Field, Node | None]] = []
        counts: list[tuple[Field, Node | None]] = []
        dynamic: list[str] = []

        def take_relations(obj) -> None:
            for k, v in obj.entries:
                fld = model.fields.get(k)
                if k == "_count":
                    sub = self.obj(v)
                    sel = self.obj(sub.get("select")) if sub is not None and sub.get("select") is not None else None
                    if sel is not None:
                        for ck, cv in sel.entries:
                            cf = model.fields.get(ck)
                            if cf is not None and cf.relation and txt(unwrap(cv)) != "false":
                                counts.append((cf, cv))
                    else:
                        counts.extend((cf, None) for cf in model.fields.values() if cf.relation and cf.is_list)
                elif fld is not None and fld.relation and txt(unwrap(v)) not in ("false", "undefined"):
                    relations.append((fld, v))

        if args is not None and args.get("select") is not None and select is None:
            dynamic.append(mark_node(args.get("select")))
            fields = []
        elif select is not None:
            fields = [model.fields[k] for k, v in select.entries
                      if k in model.fields and not model.fields[k].relation and txt(unwrap(v)) not in ("false", "undefined")]
            take_relations(select)
            dynamic += [mark(e) for e in select.extra]
        else:
            fields = model.scalars()
            if omit is not None:
                dropped = {k for k, v in omit.entries if txt(unwrap(v)) == "true"}
                fields = [f for f in fields if f.name not in dropped]
            if include is not None:
                take_relations(include)
                dynamic_inc = [mark(e) for e in include.extra]
                if dynamic_inc:
                    self.notes.append("include has parts decided at run time: " + ", ".join(dynamic_inc))
            elif args is not None and args.get("include") is not None:
                self.notes.append("include decided at run time: " + mark_node(args.get("include")))
        names = [f.column for f in fields]
        for extra in sorted(need or ()):           # key columns Prisma adds to tie the relation rows back
            if extra not in names:
                names.append(extra)
        if select is not None:
            for fld, _ in relations:
                link = self.schema.link(model, fld)
                if link is not None and link[0] in ("fk", "back"):
                    for a, _b in link[1]:
                        if a not in names:
                            names.append(a)
        cols = [self.col(ref, c) for c in names] + dynamic
        if not cols:
            cols = [self.col(ref, model.fields[p].column) for p in model.pk if p in model.fields] or ["1"]
        return cols, relations, counts

    def tail(self, args, model: Model, ref: str | None, *, first: bool = False, unique: bool = False) -> str:
        """ORDER BY / LIMIT / OFFSET of a read."""
        out = ""
        order = args.get("orderBy") if args is not None else None
        if order is not None and not o.is_undefined(order):
            parts = self.order(order, model, ref)
            if parts:
                out += " ORDER BY " + ", ".join(parts)
        take = args.get("take") if args is not None else None
        if take is not None and not o.is_undefined(take):
            out += f" LIMIT {o.value(take)}"
        elif first or unique:
            out += " LIMIT 1"
        skip = args.get("skip") if args is not None else None
        if skip is not None and not o.is_undefined(skip):
            out += f" OFFSET {o.value(skip)}"
        return out

    def order(self, node: Node, model: Model, ref: str | None) -> list[str]:
        node = unwrap(node)
        items = o.array_items(node)
        if items is None:
            items = [node]
        out = []
        for it in items:
            obj = self.obj(it)
            if obj is None:
                out.append(mark_node(it))
                continue
            for k, v in obj.entries:
                fld = model.fields.get(k)
                uv = unwrap(v)
                if fld is None or fld.relation:
                    out.append(mark(f"{k}: {txt(uv)}"))
                    if fld is not None:
                        self.notes.append(f"ordered by relation {model.name}.{k} (a join Prisma adds)")
                    continue
                direction, nulls = "", ""
                sub = self.obj(uv) if uv is not None and uv.type == "object" else None
                if sub is not None:
                    d = o.string_value(sub.get("sort"))
                    direction = d or ""
                    n = o.string_value(sub.get("nulls"))
                    nulls = f" NULLS {n.upper()}" if n in ("first", "last") else ""
                else:
                    d = o.string_value(uv)
                    if d is None:
                        self.notes.append(f"sort direction of {k} decided at run time: {mark_node(uv)}")
                    direction = d or ""
                out.append(self.col(ref, fld.column) + (" DESC" if direction == "desc" else "") + nulls)
            out += [mark(e) for e in obj.extra]
        return out

    # -- reads -----------------------------------------------------------------------------
    def strategy(self, args) -> str:
        s = o.string_value(args.get("relationLoadStrategy")) if args is not None and args.get("relationLoadStrategy") is not None else None
        if s in ("join", "query"):
            return s
        return "join" if self.schema.relation_joins and self.engine in ("postgres", "mysql") else "query"

    def lateral(self, model: Model, ref: str, relations, depth: int) -> str:
        """`relationJoins`: each relation is a LATERAL join inside the one statement."""
        out = ""
        for fld, v in relations:
            link = self.schema.link(model, fld)
            target = self.schema.models[fld.type]
            if link is None or depth > o.SETTINGS["orm_max_relation_depth"]:
                self.lower(1, f"relation {model.name}.{fld.name} not followed")
                continue
            sub = self.obj(v) if v is not None and unwrap(v) is not None and unwrap(v).type in ("object", "identifier") else None
            from_, iref = self._alias(target, ref)
            more, join = self._join_pred(link, ref, iref)
            cols, rels, _counts = self.columns(target, iref, sub)
            w = self.where(sub.get("where"), target, iref) if sub is not None and sub.get("where") is not None else ""
            inner = self.lateral(target, iref, rels, depth + 1) if rels else ""
            tail = self.tail(sub, target, iref) if sub is not None else ""
            out += (f" LEFT JOIN LATERAL (SELECT {', '.join(cols)} FROM {from_}{more}{inner} WHERE {join}"
                    f"{' AND ' + w if w else ''}{tail}) AS {self.q(fld.name)} ON TRUE")
        return out

    def load(self, model: Model, relations, depth: int, path: str) -> None:
        """Query strategy: one statement per relation, keyed by the parent rows' ids."""
        for fld, v in relations:
            if len(self.extra_sites) >= o.SETTINGS["orm_max_statements_per_call"] or depth > o.SETTINGS["orm_max_relation_depth"]:
                self.lower(1, "more relations than the settings follow")
                return
            link = self.schema.link(model, fld)
            target = self.schema.models[fld.type]
            where_path = f"{path}.{fld.name}"
            if link is None:
                self.lower(1, f"relation {model.name}.{fld.name} could not be read from the schema")
                continue
            sub = self.obj(v) if v is not None and unwrap(v) is not None and unwrap(v).type in ("object", "identifier") else None
            tref = self.table(target)
            if link[0] == "m2m":
                _, jt, own, other, _own_id, target_id = link
                jref = self.q(jt)
                cols, rels, counts = self.columns(target, tref, sub)
                from_ = f"{tref} INNER JOIN {jref} ON {self.col(jref, other)} = {self.col(tref, target_id)}"
                key = f"{self.col(jref, own)} IN ({mark('ids of the ' + model.name + ' rows')})"
                cols = [self.col(jref, own)] + cols
                ref = tref
            else:
                need = {b for _a, b in link[1]}
                outer, self.qualify = self.qualify, False        # does the nested where need qualified names?
                if sub is not None and sub.get("where") is not None:
                    self.where(sub.get("where"), target, None)
                ref = tref if self.qualify else None
                self.qualify = outer
                cols, rels, counts = self.columns(target, ref, sub, need=need)
                from_ = tref
                keys = [self.col(ref, b) for _a, b in link[1]]
                parent = ", ".join(f"{model.name}.{a}" for a, _b in link[1])
                lhs = keys[0] if len(keys) == 1 else "(" + ", ".join(keys) + ")"
                key = f"{lhs} IN ({mark(parent + ' of the parent rows')})"
            w = self.where(sub.get("where"), target, ref) if sub is not None and sub.get("where") is not None else ""
            tail = self.tail(sub, target, ref) if sub is not None else ""
            tail = re.sub(r" (?:LIMIT|OFFSET) (?:«[^»]*»|\S+)", "", tail)     # take / skip are per parent row, not on this statement
            count_joins = self.count_joins(target, ref or tref, counts) if counts else ""
            if count_joins and ref is None:
                self.lower(1, f"_count of {where_path} not shown")
                count_joins = ""
            sql = f"SELECT {', '.join(cols)} FROM {from_}{count_joins} WHERE {key}{' AND ' + w if w else ''}{tail}"
            note = f"include {where_path}: one IN query per relation level"
            if sub is not None and (sub.get("take") is not None or sub.get("skip") is not None):
                note += " (take / skip apply per parent row; Prisma narrows the rows after this statement or with a window)"
            self.extra_sites.append((sql, target.table, note))
            if rels:
                self.load(target, rels, depth + 1, where_path)

    def count_joins(self, model: Model, ref: str, counts) -> str:
        out = ""
        for fld, _v in counts:
            link = self.schema.link(model, fld)
            target = self.schema.models[fld.type]
            if link is None:
                continue
            alias = self.q(f"aggr_{fld.name}")
            if link[0] == "m2m":
                _, jt, own, _other, own_id, _tid = link
                out += (f" LEFT JOIN (SELECT {self.q(own)}, COUNT(*) AS {self.q('_count')} FROM {self.q(jt)} GROUP BY {self.q(own)}) AS {alias}"
                        f" ON {self.col(alias, own)} = {self.col(ref, own_id)}")
            else:
                keys = ", ".join(self.q(b) for _a, b in link[1])
                on = " AND ".join(f"{self.col(alias, b)} = {self.col(ref, a)}" for a, b in link[1])
                out += f" LEFT JOIN (SELECT {keys}, COUNT(*) AS {self.q('_count')} FROM {self.table(target)} GROUP BY {keys}) AS {alias} ON {on}"
        return out

    def read(self, args, first: bool, unique: bool) -> str:
        model = self.model
        strategy = self.strategy(args)

        def build(ref: str | None) -> str:
            cols, relations, counts = self.columns(model, ref, args)
            w = self.where(args.get("where"), model, ref) if args is not None and args.get("where") is not None else ""
            w = self.spread_args(args, w)
            cursor = args.get("cursor") if args is not None else None
            if cursor is not None and not o.is_undefined(cursor):
                cobj = self.obj(cursor)
                cfields = [k for k in (cobj.keys() if cobj else []) if k in model.fields and not model.fields[k].relation]
                if cfields:
                    w = (w + " AND " if w else "") + " AND ".join(
                        f"{self.col(ref, model.fields[k].column)} >= {o.value(cobj.get(k))}" for k in cfields)
                    self.notes.append("cursor pagination: the comparison follows the sort order")
                else:
                    w = (w + " AND " if w else "") + mark("cursor: " + txt(cursor))
            joins = ""
            if (counts or (relations and strategy == "join")) and ref is None:
                return ""       # needs qualified names: built again below
            if counts:
                joins += self.count_joins(model, ref, counts)
                cols = cols + [self.col(self.q(f"aggr_{fld.name}"), "_count") for fld, _ in counts]
            if relations and strategy == "join":
                joins += self.lateral(model, ref, relations, 1)
                cols = cols + [f"{self.q(fld.name)}.*" for fld, _ in relations]
                self.notes.append("relationJoins: relations are loaded by LATERAL joins in this statement")
            elif relations:
                self.load(model, relations, 1, model.name)
            distinct = args.get("distinct") if args is not None else None
            head = "SELECT "
            if distinct is not None and not o.is_undefined(distinct):
                names = [o.string_value(i) for i in (o.array_items(distinct) or [distinct])]
                dcols = [self.col(ref, model.fields[n].column) for n in names if n and n in model.fields]
                if self.schema.native_distinct and dcols and self.engine == "postgres":
                    head = f"SELECT DISTINCT ON ({', '.join(dcols)}) "
                else:
                    self.notes.append("distinct is applied by Prisma in memory after this statement (no nativeDistinct)")
            tail = self.tail(args, model, ref, first=first, unique=unique)
            return f"{head}{', '.join(cols)} FROM {self.table(model)}{joins}{' WHERE ' + w if w else ''}{tail}"

        return self._two_pass(build)

    def _two_pass(self, build) -> str:
        """Unqualified column names when the statement reads one table; qualified when it has subqueries or joins."""
        keep = (list(self.notes), self.level)
        self.qualify, self.aliases, self.extra_sites = False, 0, []
        sql = build(None)
        if sql and not self.qualify:
            return sql
        self.notes, self.level = keep[0], keep[1]
        self.aliases, self.extra_sites = 0, []
        return build(self.table(self.model))

    # -- writes ----------------------------------------------------------------------------
    def assignments(self, node: Node | None, model: Model) -> tuple[list[tuple[str, str]], bool] | None:
        """[(column, value SQL)] of a `data` object and whether every part of it was read; None when it is not an
        object literal here."""
        obj = self.obj(node)
        if obj is None:
            return None
        out: list[tuple[str, str]] = []
        whole = True
        if obj.maybe:
            self.notes.append("columns set under a condition: " + ", ".join(dict.fromkeys(k for k, _v, _t in obj.maybe)))
        for k, v in obj.entries + [(k, v) for k, v, _t in obj.maybe]:
            fld = model.fields.get(k)
            uv = unwrap(v)
            if o.is_undefined(uv):
                continue
            if fld is None:
                self.lower(1, f"`{k}` is not a field of {model.name}")
                out.append((mark(k), mark_node(uv)))
                continue
            if fld.relation:
                sub = self.obj(uv)
                link = self.schema.link(model, fld)
                conn = self.obj(sub.get("connect")) if sub is not None and sub.get("connect") is not None else None
                target = self.schema.models[fld.type]
                if conn is not None and link is not None and link[0] == "fk":
                    byref = {b: a for a, b in link[1]}
                    hit = [(byref[target.fields[ck].column], o.value(cv)) for ck, cv in conn.entries
                           if ck in target.fields and target.fields[ck].column in byref]
                    if len(hit) == len(link[1]):
                        out.extend(hit)
                        continue
                    for a, _b in link[1]:
                        out.append((a, mark(f"{fld.name} found by {', '.join(conn.keys())}")))
                    self.notes.append(f"connect {model.name}.{fld.name} by a non-key field: Prisma reads the {target.name} row first")
                    continue
                self.lower(1, f"nested write on {model.name}.{fld.name}: its statements are not shown")
                whole = False
                continue
            sub = self.obj(uv) if uv is not None and uv.type == "object" else None
            col = fld.column
            if sub is not None and len(sub.entries) == 1 and sub.entries[0][0] in ("increment", "decrement", "multiply", "divide", "set", "push"):
                op, x = sub.entries[0]
                qc = self.q(col)
                expr = {"increment": f"{qc} + {o.value(x)}", "decrement": f"{qc} - {o.value(x)}", "multiply": f"{qc} * {o.value(x)}",
                        "divide": f"{qc} / {o.value(x)}", "set": o.value(x), "push": f"array_append({qc}, {o.value(x)})"}[op]
                out.append((col, expr))
            else:
                out.append((col, o.value(uv)))
        for e in obj.extra:
            out.append((mark(e), mark(e)))
        return out, whole

    def returning(self, args, model: Model) -> str:
        if self.engine == "mysql":
            self.notes.append("MySQL has no RETURNING: Prisma reads the row back with a second statement")
            return ""
        cols, relations, counts = self.columns(model, None, args)
        if relations and self.strategy(args) == "join":
            ref = self.table(model)
            rcols, _r, _c = self.columns(model, ref, args)
            key = " AND ".join(f"{self.col(ref, model.fields[p].column)} = {mark('the written row')}" for p in model.pk if p in model.fields)
            sql = (f"SELECT {', '.join(rcols + [self.q(f.name) + '.*' for f, _ in relations])} FROM {ref}"
                   f"{self.lateral(model, ref, relations, 1)}{' WHERE ' + key if key else ''}")
            self.extra_sites.append((sql, model.table, "relationJoins: the written row is read back with its relations (LATERAL joins)"))
        elif relations:
            self.load(model, relations, 1, model.name)
        return " RETURNING " + ", ".join(cols)

    @staticmethod
    def with_generated(pairs: list[tuple[str, str]], model: Model) -> list[tuple[str, str]]:
        """The INSERT's columns with those whose value the client makes itself (a cuid / uuid key, @updatedAt): Prisma
        sends them in the statement though the code does not name them."""
        have = {c for c, _ in pairs}
        return pairs + [(f.column, mark("generated")) for f in model.scalars() if f.generated and f.column not in have]

    def insert(self, args, many: bool) -> str:
        model = self.model
        data = args.get("data") if args is not None else None
        ud = unwrap(data)
        rows = o.array_items(ud) if many else None
        first = rows[0] if rows else ud
        if many and rows is None and ud is not None and ud.type == "call_expression":       # xs.map((x) => ({...}))
            a = ud.child_by_field_name("arguments")
            body = o.callback_body(a.named_children[0]) if a is not None and a.named_children else None
            first = body if body is not None and body.type == "object" else None
        got = self.assignments(first, model) if first is not None else None
        if got is None or not got[0]:
            sql = f"INSERT INTO {self.table(model)} ({mark('columns of ' + txt(ud))}) VALUES ({mark_node(ud)})"
        else:
            pairs = self.with_generated(got[0], model)
            sql = (f"INSERT INTO {self.table(model)} ({', '.join(self.q(c) for c, _ in pairs)}) "
                   f"VALUES ({', '.join(v for _, v in pairs)})")
            if many:
                self.notes.append("one statement inserts every row of the list")
        skip = args.get("skipDuplicates") if args is not None else None
        if skip is not None and txt(unwrap(skip)) != "false":
            sql += " ON CONFLICT DO NOTHING" if self.engine != "mysql" else ""
        if not many or self.op == "createManyAndReturn":
            sql += self.returning(args, model)
        return sql

    def set_clause(self, node: Node | None) -> str:
        got = self.assignments(node, self.model)
        if got is None:
            m = mark_node(unwrap(node))
            return f"{mark('columns of ' + txt(unwrap(node)))} = {m}"
        if not got[0]:
            return ""
        return ", ".join(f"{self.q(c)} = {v}" for c, v in got[0])

    def write_where(self, args) -> str:
        def build(ref):
            return self.where(args.get("where"), self.model, ref) if args is not None and args.get("where") is not None else ""
        self.qualify = False
        w = build(None)
        if self.qualify:
            self.aliases = 0
            w = build(self.table(self.model))
        return self.spread_args(args, w)

    def spread_args(self, args, w: str) -> str:
        """`findMany({ take, ...(last ? { cursor, skip: 1 } : {}) })`: parts of the arguments only known at run time.
        They are kept, as run-time parts of the filter, so the statement does not look more fixed than it is."""
        extra = (list(args.extra) + [t for _k, _v, t in args.maybe]) if args is not None else []
        if not extra:
            return w
        self.notes.append("arguments spread in at run time may add filters, ordering or paging: " + ", ".join(mark(e) for e in extra))
        return " AND ".join(([w] if w else []) + [mark(e) for e in extra])

    # -- the call --------------------------------------------------------------------------
    def run(self) -> list:
        op, model = self.op, self.model
        arg = unwrap(self.args[0]) if self.args else None
        args = None
        tbl = self.table(model)
        if arg is not None:
            args = self.obj(arg)
            if args is None:
                # the whole argument object comes from somewhere else: the table and the operation are still known
                m = mark_node(arg)
                self.lower(1, "the arguments are built elsewhere: only the table and the operation are known")
                cols = ", ".join(self.q(f.column) for f in model.scalars())
                sql = {
                    "count": f"SELECT COUNT(*) FROM {tbl} {m}",
                    "aggregate": f"SELECT {mark('aggregates')} FROM {tbl} {m}",
                    "groupBy": f"SELECT {mark('by')} FROM {tbl} {m}",
                    "create": f"INSERT INTO {tbl} ({mark('columns')}) VALUES ({m})",
                    "createMany": f"INSERT INTO {tbl} ({mark('columns')}) VALUES ({m})",
                    "createManyAndReturn": f"INSERT INTO {tbl} ({mark('columns')}) VALUES ({m})",
                    "update": f"UPDATE {tbl} SET {mark('columns')} = {m} WHERE {mark('where')}",
                    "updateMany": f"UPDATE {tbl} SET {mark('columns')} = {m} WHERE {mark('where')}",
                    "updateManyAndReturn": f"UPDATE {tbl} SET {mark('columns')} = {m} WHERE {mark('where')}",
                    "upsert": f"INSERT INTO {tbl} ({mark('columns')}) VALUES ({m}) ON CONFLICT ({mark('unique key')}) DO UPDATE SET {mark('columns')} = {m}",
                    "delete": f"DELETE FROM {tbl} WHERE {m}",
                    "deleteMany": f"DELETE FROM {tbl} WHERE {m}",
                }.get(op, f"SELECT {cols} FROM {tbl} {m}")
                if self.engine == "mysql" and op == "upsert":
                    sql = f"INSERT INTO {tbl} ({mark('columns')}) VALUES ({m}) ON DUPLICATE KEY UPDATE {mark('columns')} = {m}"
                return [self.site(sql, model.table, arg)]
        if op in READS:
            sql = self.read(args, first=op.startswith("findFirst"), unique=op.startswith("findUnique"))
        elif op == "count":
            w = self.write_where(args)
            sql = f"SELECT COUNT(*) FROM {tbl}{' WHERE ' + w if w else ''}"
            if args is not None and (args.get("take") is not None or args.get("skip") is not None):
                inner = f"SELECT 1 FROM {tbl}{' WHERE ' + w if w else ''}{self.tail(args, model, None)}"
                sql = f"SELECT COUNT(*) FROM ({inner}) AS {self.q('sub')}"
        elif op == "aggregate":
            sql = f"SELECT {', '.join(self.aggregates(args) or ['COUNT(*)'])} FROM {tbl}"
            w = self.write_where(args)
            sql += (" WHERE " + w if w else "") + self.tail(args, model, None)
        elif op == "groupBy":
            by = args.get("by") if args is not None else None
            names = [o.string_value(i) for i in (o.array_items(by) or ([by] if by is not None else []))]
            bcols = [self.q(model.fields[n].column) if n and n in model.fields and not model.fields[n].relation else mark_node(by)
                     for n in names] or [mark("by")]
            bcols = list(dict.fromkeys(bcols))
            w = self.write_where(args)
            sql = f"SELECT {', '.join(bcols + self.aggregates(args))} FROM {tbl}{' WHERE ' + w if w else ''} GROUP BY {', '.join(bcols)}"
            having = args.get("having") if args is not None else None
            if having is not None and not o.is_undefined(having):
                sql += f" HAVING {mark('having: ' + txt(having))}"
            sql += self.tail(args, model, None)
        elif op in ("create", "createMany", "createManyAndReturn"):
            sql = self.insert(args, many=op != "create")
        elif op in ("update", "updateMany", "updateManyAndReturn"):
            sets = self.set_clause(args.get("data") if args is not None else None)
            w = self.write_where(args)
            if not sets:
                self.lower(1, "no column of the row is set here (nested writes only)")
                sets = f"{mark('nested writes only')} = {mark('nested writes only')}"
            sql = f"UPDATE {tbl} SET {sets}{' WHERE ' + w if w else ''}"
            if op != "updateMany":
                sql += self.returning(args, model)
        elif op == "upsert":
            w_obj = self.obj(args.get("where")) if args is not None and args.get("where") is not None else None
            keys: list[str] = []
            for k in (w_obj.keys() if w_obj else []):
                if k in model.compound:
                    keys += [model.fields[c].column for c in model.compound[k] if c in model.fields]
                elif k in model.fields and not model.fields[k].relation:
                    keys.append(model.fields[k].column)
            got = self.assignments(args.get("create") if args is not None else None, model)
            if got is None or not got[0]:
                ins = f"INSERT INTO {tbl} ({mark('columns of create')}) VALUES ({mark_node(args.get('create') if args is not None else None)})"
            else:
                rows = self.with_generated(got[0], model)
                ins = f"INSERT INTO {tbl} ({', '.join(self.q(c) for c, _ in rows)}) VALUES ({', '.join(v for _, v in rows)})"
            sets = self.set_clause(args.get("update") if args is not None else None)
            conflict = ", ".join(self.q(k) for k in keys) or mark("unique key of where")
            if self.engine == "mysql":
                sql = ins + (f" ON DUPLICATE KEY UPDATE {sets}" if sets else "")
            else:
                sql = ins + f" ON CONFLICT ({conflict}) " + (f"DO UPDATE SET {sets}" if sets else "DO NOTHING")
            self.lower(1, "written as a native upsert; when Prisma cannot use one it runs SELECT by the unique key, then INSERT or UPDATE")
            sql += self.returning(args, model)
        elif op in ("delete", "deleteMany"):
            w = self.write_where(args)
            sql = f"DELETE FROM {tbl}{' WHERE ' + w if w else ''}"
            if op == "delete":
                sql += self.returning(args, model)
        else:
            return []
        if not sql:
            return []
        sites = [self.site(sql, model.table, arg)]
        for extra_sql, table, note in self.extra_sites:
            sites.append(self.site(extra_sql, table, arg, extra=note))
        return sites

    def aggregates(self, args) -> list[str]:
        out = []
        if args is None:
            return out
        for k, v in args.entries:
            uv = unwrap(v)
            if k == "_count":
                sub = self.obj(uv)
                if sub is None:
                    out.append("COUNT(*)")
                else:
                    for ck, _cv in sub.entries:
                        fld = self.model.fields.get(ck)
                        out.append("COUNT(*)" if ck == "_all" or fld is None else f"COUNT({self.q(fld.column)})")
            elif k in AGGREGATES:
                sub = self.obj(uv)
                if sub is None:
                    out.append(f"{AGGREGATES[k]}({mark_node(uv)})")
                else:
                    for ck, _cv in sub.entries:
                        fld = self.model.fields.get(ck)
                        if fld is not None:
                            out.append(f"{AGGREGATES[k]}({self.q(fld.column)})")
        return out

    def site(self, sql: str, table: str, arg: Node | None, extra: str | None = None):
        notes = ([extra] if extra else []) + ([] if extra else self.notes)
        if extra and self.level < 2:
            notes += [n for n in self.notes if n.startswith("receiver")]
        return o.make_site(self.f, self.call, self.sink, self.engine, sql, arg, library=NAME, table=table,
                           operation=self.op, confidence=o.CONFIDENCE[self.level], notes=notes)
