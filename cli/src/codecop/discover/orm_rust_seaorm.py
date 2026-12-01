"""SeaORM (Rust): entity calls translated to SQL by rule.

Entities come from the repository's own entity modules: `#[sea_orm(table_name = "users")] pub struct Model { ... }`
gives the table, its columns (snake case of the field, or `column_name = "..."`) and primary key; the module's file
name is the module (`users::Entity`, `users::Column::Email`, `users::ActiveModel`), and `pub use
super::users::Entity as User;` re-exports (a prelude) add names.

    model::UserAttributes::find()
        .filter(model::UserAttributesColumn::UserId.eq(user_id))
        .order_by_asc(model::UserAttributesColumn::AttributeName)
        .all(&self.sql_pool)
    -> SELECT "user_attributes"."user_id", ... FROM "user_attributes" WHERE "user_attributes"."user_id" = «user_id»
       ORDER BY "user_attributes"."attribute_name" ASC

`Entity::insert / insert_many / update / update_many / delete_many / delete_by_id`, and `ActiveModel` `.insert /
.update / .save / .delete(db)` on a value built in the same function, likewise. A condition this reader cannot read
(a `Cond` built by a helper from a request filter) is a «run-time part» in the WHERE clause; a query kept in a
variable and extended under a condition gets that step as a run-time part. A chain whose entity cannot be told is
counted with the reason, no SQL.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from .base import RawSite, trim
from .orm_jpa import OrmTable

LIB = "sea-orm"
EXECUTORS = {"all", "one", "exec", "exec_with_returning", "exec_without_returning", "count", "stream", "paginate",
             "into_tuple_all", "exists"}
AM_EXECUTORS = {"insert", "update", "save", "delete"}
COMPARE = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "like": "LIKE", "not_like": "NOT LIKE"}
NOOP = {"into_model", "into_json", "into_tuple", "into_values", "select_only", "distinct", "into_partial_model",
        "lock_exclusive", "lock_shared", "do_nothing", "to_owned", "clone", "into_query"}


def _txt(n: Node | None) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _ph(text: str) -> str:
    return "«" + trim(" ".join(text.split()), 80).replace("»", ">").replace("«", "<") + "»"


def snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class Entity:
    def __init__(self, module: str, table: str, at: str):
        self.module, self.table, self.at = module, table, at
        self.columns: dict[str, str] = {}      # field (snake) -> column
        self.types: dict[str, str] = {}
        self.pk: list[str] = []
        self.relations: dict[str, tuple[str, str, str]] = {}    # Relation variant -> (other module, from col, to col)


MODEL_RX = re.compile(r'#\[sea_orm\(([^\]]*?)table_name\s*=\s*"([^"]+)"([^\]]*)\)\]\s*(?:#\[[^\]]*\]\s*)*pub\s+struct\s+Model\s*\{', re.S)
FIELD_RX = re.compile(r'((?:#\[[^\]]*\]\s*)*)pub\s+(\w+)\s*:\s*([^,\n]+)')
REEXPORT_RX = re.compile(r"\bpub\s+use\s+(?:(?:super|crate|self)::)*(?:[\w:]*::)?(\w+)::(Entity|Column|ActiveModel|Model)\s+as\s+(\w+)\s*;")
RELATION_RX = re.compile(r'#\[sea_orm\(\s*(?:belongs_to|has_one|has_many)\s*=\s*"(?:super|crate)::(?:[\w:]*::)?(\w+)::Entity"'
                         r'(?:\s*,\s*from\s*=\s*"Column::(\w+)"\s*,\s*to\s*=\s*"(?:super|crate)::(?:[\w:]*::)?\w+::Column::(\w+)")?[^\]]*\)\]\s*(\w+)', re.S)


class Model:
    def __init__(self):
        self.entities: dict[str, Entity] = {}       # module name -> entity
        self.names: dict[str, tuple[str, str]] = {}  # re-exported name -> (module, kind)

    def read(self, rel: str, text: str) -> None:
        for m in MODEL_RX.finditer(text):
            module = rel.rsplit("/", 1)[-1][:-3]
            if module in ("mod", "lib"):
                module = rel.rsplit("/", 2)[-2] if rel.count("/") else module
            ent = Entity(module, m.group(2), f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
            body_start = m.end()
            depth, i = 1, body_start
            while i < len(text) and depth:
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
            body = text[body_start:i - 1]
            for fm in FIELD_RX.finditer(body):
                attrs, field, ty = fm.group(1), fm.group(2), fm.group(3).strip()
                cn = re.search(r'column_name\s*=\s*"([^"]+)"', attrs)
                if re.search(r"\bignore\b", attrs):
                    continue
                ent.columns[field] = cn.group(1) if cn else field
                ent.types[field] = ty
                if "primary_key" in attrs:
                    ent.pk.append(field)
            for rm in RELATION_RX.finditer(text):
                ent.relations[rm.group(4)] = (rm.group(1), snake(rm.group(2) or ""), snake(rm.group(3) or ""))
            self.entities[module] = ent
        for m in REEXPORT_RX.finditer(text):
            self.names[m.group(3)] = (m.group(1), m.group(2))

    def resolve(self, path: str, here: str = "") -> tuple[Entity, str] | None:
        """`model::User` / `users::Entity` / `Entity` (inside users.rs) / `UserColumn` -> (entity, kind)."""
        parts = [p for p in re.sub(r"<[^>]*>", "", path).split("::") if p]
        if not parts:
            return None
        last = parts[-1]
        if last in self.names:
            mod, kind = self.names[last]
            if mod in self.entities:
                return self.entities[mod], kind
        if last in ("Entity", "Column", "ActiveModel", "Model"):
            mod = parts[-2] if len(parts) >= 2 else here
            if mod in ("Self", "self", "super", "crate") and len(parts) == 2:
                mod = here
            if mod in self.entities:
                return self.entities[mod], last
        return None

    def orm_tables(self) -> list[OrmTable]:
        out = []
        for e in self.entities.values():
            pk = [e.columns.get(k, k) for k in e.pk]
            out.append(OrmTable(name=e.table, columns=[{"name": c, "type": _sql_type(e.types.get(f, ""))} for f, c in e.columns.items()],
                                defined_at=[e.at], primary_key=", ".join(pk),
                                indexes=[{"name": "", "columns": pk, "unique": True, "primary": True}] if pk else [],
                                source="sea-orm"))
        return out


def _sql_type(rust: str) -> str:
    r = rust.replace("Option<", "").rstrip(">").strip()
    if re.search(r"\b(i64|u64)\b", r):
        return "bigint"
    if re.search(r"\b(i32|u32|i16|u16|i8|u8)\b", r):
        return "integer"
    if re.search(r"\bf(32|64)\b|Decimal", r):
        return "double precision"
    if r == "bool":
        return "boolean"
    if "Vec<u8>" in rust:
        return "bytea"
    if "DateTime" in r:
        return "timestamp"
    if "Date" in r:
        return "date"
    if "Uuid" in r:
        return "uuid"
    if "Json" in r:
        return "jsonb"
    return "text"


class Skip(Exception):
    pass


class Q:
    def __init__(self, ent: Entity, kind: str):
        self.ent, self.kind = ent, kind
        self.where: list[str] = []
        self.order: list[str] = []
        self.select: list[str] | None = None
        self.group: list[str] = []
        self.joins: list[str] = []
        self.join_cols: list[str] = []
        self.limit = self.offset = None
        self.set: list[str] = []
        self.values: list[str] | None = None
        self.count = False
        self.tail: list[str] = []
        self.notes: list[str] = []
        self.runtime = 0
        self.executor = ""


def strip(n: Node | None) -> Node | None:
    while n is not None and n.type in ("await_expression", "try_expression", "parenthesized_expression", "reference_expression"):
        kids = [c for c in n.named_children if c.type != "mutable_specifier"]
        if not kids:
            break
        n = kids[0]
    return n


def call_parts(n: Node) -> tuple[Node | None, str, list[Node], str] | None:
    """(receiver or None, method name, args, path text of a path call)."""
    if n is None or n.type != "call_expression":
        return None
    fn = n.child_by_field_name("function")
    args_n = n.child_by_field_name("arguments")
    args = [a for a in (args_n.named_children if args_n is not None else []) if a.type != "comment"]
    if fn is None:
        return None
    if fn.type == "generic_function":
        fn = fn.child_by_field_name("function") or fn
    if fn.type == "field_expression":
        return fn.child_by_field_name("value"), _txt(fn.child_by_field_name("field")), args, ""
    if fn.type in ("scoped_identifier", "identifier"):
        text = re.sub(r"\s+", "", _txt(fn))
        return None, text.split("::")[-1], args, text
    return None


def unroll(node: Node) -> tuple[Node | None, list[tuple[str, list[Node], Node]]]:
    steps = []
    cur = strip(node)
    while cur is not None and cur.type == "call_expression":
        parts = call_parts(cur)
        if parts is None or parts[0] is None:
            break
        steps.append((parts[1], parts[2], cur))
        cur = strip(parts[0])
    steps.reverse()
    return cur, steps


def outermost(node: Node) -> Node:
    cur = node
    while True:
        p = cur.parent
        while p is not None and p.type in ("await_expression", "try_expression", "parenthesized_expression"):
            cur, p = p, p.parent
        if p is not None and p.type == "field_expression" and p.child_by_field_name("value") is not None \
                and p.child_by_field_name("value").id == cur.id:
            call = p.parent
            if call is not None and call.type == "generic_function":
                call = call.parent
            if call is not None and call.type == "call_expression":
                cur = call
                continue
        return cur


def conditional(node: Node, anchor: Node) -> bool:
    n = node.parent
    while n is not None and n.type != "function_item":
        if n.type in ("if_expression", "match_expression", "match_arm", "for_expression", "while_expression", "loop_expression",
                      "closure_expression"):
            if not (n.start_byte <= anchor.start_byte and anchor.end_byte <= n.end_byte):
                return True
        n = n.parent
    return False


class SeaOrm:
    def __init__(self, ctx, model: Model, stats):
        self.ctx, self.m, self.stats = ctx, model, stats

    def here(self, rs) -> str:
        return rs.rel.rsplit("/", 1)[-1][:-3]

    # ---- expressions
    def column(self, rs, node: Node | None) -> tuple[Entity, str] | None:
        n = strip(node)
        if n is None:
            return None
        text = re.sub(r"\s+", "", _txt(n))
        if n.type == "scoped_identifier":
            base, _, variant = text.rpartition("::")
            got = self.m.resolve(base, self.here(rs))
            if got is not None and got[1] == "Column":
                ent = got[0]
                field = snake(variant)
                return ent, ent.columns.get(field, field)
        return None

    def colref(self, rs, node: Node | None, q: Q) -> str | None:
        got = self.column(rs, node)
        if got is None:
            return None
        ent, col = got
        return f"{qi(ent.table)}.{qi(col)}"

    def value(self, node: Node | None) -> str:
        n = strip(node)
        if n is None:
            return "NULL"
        if n.type in ("integer_literal", "float_literal"):
            return re.sub(r"_|[iuf](8|16|32|64|128|size)$", "", _txt(n))
        if n.type == "boolean_literal":
            return _txt(n).upper()
        if n.type == "string_literal":
            inner = "".join(_txt(c) for c in n.named_children if c.type == "string_content")
            return "'" + inner.replace("'", "''") + "'"
        return _ph(_txt(n))

    def cond(self, rs, node: Node | None, q: Q, depth: int = 0) -> str:
        n = strip(node)
        if n is None or depth > 30:
            return _ph(_txt(node))
        if n.type == "call_expression":
            parts = call_parts(n)
            if parts is not None:
                recv, name, args, path = parts
                if recv is not None:
                    left = self.colref(rs, recv, q)
                    if left is not None:
                        if name in COMPARE and args:
                            return f"{left} {COMPARE[name]} {self.value(args[0])}"
                        if name in ("is_in", "is_not_in") and args:
                            return f"{left} {'NOT IN' if name == 'is_not_in' else 'IN'} ({self.value(args[0])})"
                        if name in ("is_null", "is_not_null"):
                            return f"{left} IS {'NOT ' if name == 'is_not_null' else ''}NULL"
                        if name in ("contains", "starts_with", "ends_with") and args:
                            return f"{left} LIKE {self.value(args[0])}"
                        if name in ("between", "not_between") and len(args) == 2:
                            return f"{left} {'NOT ' if name == 'not_between' else ''}BETWEEN {self.value(args[0])} AND {self.value(args[1])}"
                        if name in ("in_subquery", "not_in_subquery") and args:
                            sub = self.subquery(rs, args[0])
                            return f"{left} {'NOT IN' if name == 'not_in_subquery' else 'IN'} ({sub})"
                    # Cond::all().add(a).add(b)
                    root, steps = unroll(n)
                    rp = call_parts(root) if root is not None else None
                    if rp is not None and rp[0] is None and rp[3] in ("Cond::all", "Condition::all", "Cond::any", "Condition::any"):
                        joiner = " AND " if rp[3].endswith("all") else " OR "
                        items = []
                        for nm, a, _n in steps:
                            if nm in ("add", "add_option") and a:
                                items.append("(" + self.cond(rs, a[0], q, depth + 1) + ")")
                            elif nm == "not":
                                items = ["NOT (" + joiner.join(items) + ")"] if items else items
                            else:
                                items.append(_ph(nm))
                                q.runtime += 1
                        return joiner.join(items) if items else "TRUE"
                    if name in ("and", "or") and args:
                        return f"({self.cond(rs, recv, q, depth + 1)}) {name.upper()} ({self.cond(rs, args[0], q, depth + 1)})"
                    if name == "not" and not args:
                        return f"NOT ({self.cond(rs, recv, q, depth + 1)})"
        q.runtime += 1
        return _ph(_txt(n))

    def subquery(self, rs, node: Node) -> str:
        root, steps = unroll(strip(node))
        q = self.start(rs, root)
        if q is None:
            return _ph(_txt(node))
        for nm, a, n in steps:
            self.step(rs, q, nm, a, n, False)
        return self.sql(q)

    # ---- chains
    def start(self, rs, root: Node | None) -> Q | None:
        parts = call_parts(root) if root is not None else None
        if parts is None or parts[0] is not None or "::" not in parts[3]:
            return None
        base, _, fn = parts[3].rpartition("::")
        got = self.m.resolve(base, self.here(rs))
        if got is None or got[1] != "Entity":
            return None
        ent = got[0]
        args = parts[2]
        if fn == "find":
            return Q(ent, "select")
        if fn == "find_by_id":
            q = Q(ent, "select")
            self._by_id(q, args)
            return q
        if fn in ("insert", "insert_many"):
            q = Q(ent, "insert")
            if args:
                q.values = self.am_fields(rs, args[0], root, many=fn == "insert_many")
            return q
        if fn == "update":
            q = Q(ent, "update")
            fields = self.am_fields(rs, args[0], root) if args else None
            q.set = [f"{qi(ent.columns.get(c, c))} = {_ph(c)}" for c in (fields or []) if c not in ent.pk]
            if not q.set:
                q.set = [f"{qi(c)} = {_ph(f)}" for f, c in ent.columns.items() if f not in ent.pk]
                q.notes.append("the columns set are decided at run time: every column of the model is listed")
            for k in ent.pk:
                q.where.append(f"{qi(ent.table)}.{qi(ent.columns.get(k, k))} = {_ph(k)}")
            return q
        if fn == "update_many":
            return Q(ent, "update")
        if fn in ("delete_many",):
            return Q(ent, "delete")
        if fn in ("delete_by_id",):
            q = Q(ent, "delete")
            self._by_id(q, args)
            return q
        if fn == "delete":
            q = Q(ent, "delete")
            for k in ent.pk:
                q.where.append(f"{qi(ent.table)}.{qi(ent.columns.get(k, k))} = {_ph(k)}")
            return q
        return None

    def _by_id(self, q: Q, args: list[Node]) -> None:
        ent = q.ent
        if not ent.pk:
            raise Skip("entity without a primary key")
        a = strip(args[0]) if args else None
        vals = [c for c in a.named_children] if a is not None and a.type == "tuple_expression" and len(ent.pk) > 1 else [a]
        for i, k in enumerate(ent.pk):
            v = vals[i] if i < len(vals) else None
            q.where.append(f"{qi(ent.table)}.{qi(ent.columns.get(k, k))} = {self.value(v) if v is not None else _ph(k)}")

    def am_fields(self, rs, node: Node, at: Node, many: bool = False) -> list[str] | None:
        """The fields an ActiveModel literal sets (`Set(..)` / `ActiveValue::Set(..)`), following a variable."""
        n = strip(node)
        depth = 0
        while n is not None and n.type == "identifier" and depth < 4:
            n = self.let_value(rs, _txt(n), at)
            depth += 1
        if n is None:
            return None
        lit = None
        for x in self._walk(n):
            if x.type == "struct_expression" and _txt(x.child_by_field_name("name")).endswith("ActiveModel"):
                lit = x
                break
        if lit is None:
            return None
        body = lit.child_by_field_name("body")
        out = []
        for c in (body.named_children if body is not None else []):
            if c.type == "field_initializer":
                name = _txt(c.child_by_field_name("field"))
                val = _txt(c.child_by_field_name("value"))
                if "NotSet" in val:
                    continue
                out.append(name)
            elif c.type == "shorthand_field_initializer":
                out.append(_txt(c))
        return out or None

    @staticmethod
    def _walk(n: Node):
        stack = [n]
        while stack:
            x = stack.pop()
            yield x
            stack.extend(reversed(x.children))

    def let_value(self, rs, name: str, at: Node) -> Node | None:
        fn = rs._enclosing(at, ("function_item",))
        if fn is None:
            return None
        best = None
        for x in self._walk(fn):
            if x.start_byte >= at.start_byte:
                break
            if x.type == "let_declaration":
                pat = x.child_by_field_name("pattern")
                if pat is not None and _txt(pat).replace("mut ", "").strip() == name:
                    best = x.child_by_field_name("value")
        return best

    def step(self, rs, q: Q, name: str, args: list[Node], node: Node, cond: bool) -> None:
        ent = q.ent
        if name in ("filter", "having"):
            c = self.cond(rs, args[0], q) if args else "TRUE"
            if cond:
                c = _ph(_txt(node)) if "«" not in c else c
                q.runtime += 1
                q.notes.append("a condition added under an if/match is a run-time part")
            q.where.append(c)
        elif name in ("order_by_asc", "order_by_desc", "order_by"):
            col = self.colref(rs, args[0], q) if args else None
            if col is None:
                col = _ph(_txt(args[0]) if args else "order")
                q.runtime += 1
            d = " DESC" if name == "order_by_desc" or (name == "order_by" and len(args) > 1 and "Desc" in _txt(args[1])) else " ASC"
            q.order.append(col + d)
        elif name in ("limit", "offset"):
            v = self.value(args[0]) if args else "NULL"
            setattr(q, name, v)
        elif name in ("column", "columns", "column_as", "expr", "expr_as"):
            q.select = q.select or []
            for a in args[:1]:
                cols = [a] if strip(a) is None or strip(a).type != "array_expression" else strip(a).named_children
                for c in cols:
                    cr = self.colref(rs, c, q)
                    q.select.append(cr if cr is not None else _ph(_txt(c)))
        elif name == "group_by":
            cr = self.colref(rs, args[0], q) if args else None
            q.group.append(cr or _ph(_txt(args[0]) if args else "group"))
        elif name in ("find_also_related", "find_with_related", "inner_join", "left_join", "reverse_join"):
            other = self.m.resolve(_txt(args[0]), self.here(rs)) if args else None
            if other is None:
                raise Skip("joined entity not known")
            oe = other[0]
            on = self.join_on(ent, oe)
            kind = "INNER JOIN" if name == "inner_join" else "LEFT JOIN"
            q.joins.append(f"{kind} {qi(oe.table)} ON {on}")
            if name in ("find_also_related", "find_with_related"):
                q.join_cols.extend(f"{qi(oe.table)}.{qi(c)}" for c in oe.columns.values())
        elif name in ("find_also_linked", "find_with_linked"):
            q.joins.append(f"LEFT JOIN {_ph(_txt(args[0]) if args else 'linked')} ON TRUE")
            q.runtime += 1
            q.notes.append("a Linked chain of joins is not written out")
        elif name in ("col_expr",) and len(args) >= 2:
            cr = self.column(rs, args[0])
            q.set.append(f"{qi(cr[1]) if cr else _ph(_txt(args[0]))} = {self.value(args[1])}")
        elif name == "set" and args:
            fields = self.am_fields(rs, args[0], node) or []
            q.set.extend(f"{qi(ent.columns.get(c, c))} = {_ph(c)}" for c in fields)
        elif name == "on_conflict" and args:
            q.tail.append("ON CONFLICT " + _ph(_txt(args[0])))
            q.notes.append("ON CONFLICT clause built by OnConflict")
        elif name == "paginate":
            q.executor = name
            q.limit = self.value(args[1]) if len(args) > 1 else _ph("page size")
            q.offset = _ph("page * page size")
        elif name == "count":
            q.count = True
            q.executor = name
        elif name in EXECUTORS:
            q.executor = name
        elif name in NOOP:
            pass
        elif name in ("filter_by_id",):
            self._by_id(q, args)
        else:
            q.notes.append(f".{name}(...) is not read")
            q.runtime += 1

    def join_on(self, a: Entity, b: Entity) -> str:
        for ra, rb, swap in ((a, b, False), (b, a, True)):
            for _v, (mod, frm, to) in ra.relations.items():
                if mod == rb.module and frm and to:
                    return f"{qi(ra.table)}.{qi(ra.columns.get(frm, frm))} = {qi(rb.table)}.{qi(rb.columns.get(to, to))}"
        return _ph(f"{a.module} to {b.module} relation")

    def sql(self, q: Q) -> str:
        e = q.ent
        t = qi(e.table)
        where = " WHERE " + " AND ".join(f"({w})" if " OR " in w else w for w in q.where) if q.where else ""
        if q.kind == "select":
            cols = ", ".join(q.select) if q.select else ", ".join(f"{t}.{qi(c)}" for c in e.columns.values())
            if q.join_cols and not q.select:
                cols += ", " + ", ".join(q.join_cols)
            if q.count:
                cols = "COUNT(*)"
            sql = f"SELECT {cols} FROM {t}" + "".join(" " + j for j in q.joins) + where
            if q.group:
                sql += " GROUP BY " + ", ".join(q.group)
            if q.order and not q.count:
                sql += " ORDER BY " + ", ".join(q.order)
            if q.limit and not q.count:
                sql += " LIMIT " + q.limit
            if q.offset and not q.count:
                sql += " OFFSET " + q.offset
            return sql
        if q.kind == "insert":
            fields = q.values
            if not fields:
                fields = list(e.columns)
                q.notes.append("the columns set are decided at run time: every column of the model is listed")
            cols = [e.columns.get(f, f) for f in fields]
            return (f"INSERT INTO {t} ({', '.join(qi(c) for c in cols)}) VALUES ({', '.join(_ph(f) for f in fields)})"
                    + "".join(" " + x for x in q.tail))
        if q.kind == "update":
            if not q.set:
                raise Skip("update with no columns set")
            return f"UPDATE {t} SET {', '.join(q.set)}" + where
        if q.kind == "delete":
            return f"DELETE FROM {t}" + where
        raise Skip("unknown statement kind")

    # ---- driver
    def sites(self, rs, test_file: bool) -> list[RawSite]:
        out = []
        seen: set[int] = set()
        stack = [rs.root]
        calls = []
        while stack:
            n = stack.pop()
            if n.type == "call_expression":
                calls.append(n)
            stack.extend(n.children)
        for call in calls:
            top = outermost(call)
            if top.id in seen:
                continue
            seen.add(top.id)
            root, steps = unroll(top)
            names = [s[0] for s in steps]
            if not steps:
                continue
            last = names[-1]
            test = test_file or rs.is_test_node(top)
            q = None
            later: list[tuple[str, list[Node], Node, bool]] = []
            try:
                q = self.start(rs, root)
                if q is None and root is not None and root.type in ("identifier", "field_expression", "call_expression"):
                    # an ActiveModel kept in a variable: `new_user.insert(db)`; or a query kept in a variable
                    exec_i = next((i for i, nm in enumerate(names) if nm in AM_EXECUTORS | EXECUTORS), None)
                    if exec_i is None:
                        continue
                    if root.type == "identifier":
                        val = self.let_value(rs, _txt(root), top)
                        if val is None:
                            continue
                        vroot, vsteps = unroll(strip(val))
                        q = self.start(rs, vroot)
                        if q is not None:
                            later = [(nm, a, n, False) for nm, a, n in vsteps]
                            # `q = q.filter(..)` reassignments between the let and the call
                            later.extend(self.reassigned(rs, _txt(root), val, top))
                        elif names[exec_i] in AM_EXECUTORS and exec_i == 0:
                            fields = self.am_fields(rs, root, top)
                            ent = self.am_entity(rs, val)
                            if ent is None:
                                continue
                            q = self.am_query(ent, names[exec_i], fields)
                            steps = steps[1:]
                        else:
                            continue
                    else:
                        continue
                if q is None:
                    continue
                if not any(nm in EXECUTORS or nm in AM_EXECUTORS for nm in names) and not any(nm in EXECUTORS for nm, *_ in later):
                    holder = top.parent
                    while holder is not None and holder.type in ("await_expression", "try_expression"):
                        holder = holder.parent
                    if holder is not None and holder.type == "let_declaration":
                        continue          # run later through the variable
                    if holder is not None and holder.type == "arguments":
                        continue          # a subquery of another statement
                    self.stats.seen(LIB, test)
                    self.stats.miss(LIB, "query built here and executed elsewhere (returned or passed on)", rs.rel, top.start_point[0] + 1, test)
                    continue
                self.stats.seen(LIB, test)
                for nm, a, n, c in later:
                    self.step(rs, q, nm, a, n, c)
                done = False
                for nm, a, n in steps:
                    if done:
                        break                 # what runs on the result (.into_iter(), .map(...)) is Rust, not SQL
                    if nm in EXECUTORS or (nm in AM_EXECUTORS and q.kind != "select"):
                        done = True
                    if nm in AM_EXECUTORS and q.kind in ("insert", "update", "delete") and not a:
                        continue
                    if nm in ("insert", "update", "delete", "save") and q.kind != "select" and a:
                        q.executor = nm
                        continue
                    self.step(rs, q, nm, a, n, False)
                sql = self.sql(q)
            except Skip as exc:
                self.stats.seen(LIB, test)
                self.stats.miss(LIB, str(exc), rs.rel, top.start_point[0] + 1, test)
                continue
            except RecursionError:
                continue
            conf = "high" if not q.runtime and not q.notes else "medium"
            orm = {"library": LIB, "model_or_table": q.ent.table, "operation": "count" if q.count else q.kind,
                   "confidence": conf, "mechanism": "orm_api_in_loop" if rs.in_loop(top) else "orm_api"}
            if q.notes:
                orm["notes"] = "; ".join(dict.fromkeys(q.notes))
            out.append(RawSite(
                file=rs.rel, line=top.start_point[0] + 1, end_line=top.end_point[0] + 1, language="rust", kind="call",
                sink="sea_orm." + (q.executor or last), symbol=rs.symbol(top), sql=sql, resolution="orm",
                expr=trim(_txt(top)), in_loop=rs.in_loop(top), engine_hint="", is_test=test, known_sink=True, orm=orm))
            self.stats.hit(LIB, 1, test)
        return out

    def reassigned(self, rs, name: str, decl_val: Node, at: Node) -> list[tuple[str, list[Node], Node, bool]]:
        fn = rs._enclosing(at, ("function_item",))
        out = []
        if fn is None:
            return out
        for x in self._walk(fn):
            if x.start_byte <= decl_val.end_byte or x.start_byte >= at.start_byte:
                continue
            if x.type == "assignment_expression" and _txt(x.child_by_field_name("left")) == name:
                r, st = unroll(strip(x.child_by_field_name("right")))
                if r is not None and _txt(r) == name:
                    cond = conditional(x, at)
                    out.extend((nm, a, n, cond) for nm, a, n in st)
        return out

    def am_entity(self, rs, val: Node) -> Entity | None:
        for x in self._walk(val):
            if x.type == "struct_expression":
                name = re.sub(r"\s+", "", _txt(x.child_by_field_name("name")))
                got = self.m.resolve(name, self.here(rs))
                if got is not None and got[1] == "ActiveModel":
                    return got[0]
            if x.type == "call_expression":
                parts = call_parts(x)
                if parts is not None and parts[1] in ("into_active_model", "from") and parts[3]:
                    got = self.m.resolve(parts[3].rpartition("::")[0], self.here(rs))
                    if got is not None:
                        return got[0]
        return None

    def am_query(self, ent: Entity, op: str, fields: list[str] | None) -> Q:
        if op in ("insert",):
            q = Q(ent, "insert")
            q.values = fields
            return q
        if op == "delete":
            q = Q(ent, "delete")
        else:
            q = Q(ent, "update")
            cols = [c for c in (fields or []) if c not in ent.pk]
            if not cols:
                cols = [f for f in ent.columns if f not in ent.pk]
                q.notes.append("the columns set are decided at run time: every column of the model is listed")
            q.set = [f"{qi(ent.columns.get(c, c))} = {_ph(c)}" for c in cols]
            if op == "save":
                q.notes.append("save(): an INSERT when the primary key is not set")
        for k in ent.pk:
            q.where.append(f"{qi(ent.table)}.{qi(ent.columns.get(k, k))} = {_ph(k)}")
        return q


def run(ctx, stats) -> tuple[list[RawSite], list[OrmTable]]:
    model = Model()
    for rs in ctx.files.values():
        if (b"sea_orm" in rs.src and b"table_name" in rs.src) or (b"pub use" in rs.src and b"::Entity as" in rs.src):
            try:
                model.read(rs.rel, rs.src.decode("utf-8", "replace"))
            except Exception:
                continue
    if not model.entities:
        return [], []
    s = SeaOrm(ctx, model, stats)
    out: list[RawSite] = []
    for rs in ctx.files.values():
        if b"sea_orm" not in rs.src and not any(name.encode() in rs.src for name in list(model.names)[:200]):
            continue
        try:
            out.extend(s.sites(rs, ctx.is_test_file(rs.rel)))
        except RecursionError:
            continue
    return out, model.orm_tables()
