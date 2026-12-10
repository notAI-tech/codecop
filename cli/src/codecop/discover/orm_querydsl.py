"""QueryDSL queries (JPAQueryFactory, SQLQueryFactory, `new JPAQuery<>(em)`) as SQL, sited where they run.

A QueryDSL query is a mutable builder: `queryFactory.select(..).from(qUser).where(..)` is assembled, kept in a
variable, extended inside `if`s or returned by a helper (`baseQuery()`), and sent by a terminal call (`fetch`,
`fetchOne`, `fetchFirst`, `fetchCount`, `fetchResults`, `iterate`, `stream`, `execute`). So the reader starts from each
terminal call and walks back to the factory call: through the chain, local variables (with the steps added to them in
between; a step inside an `if` or a loop is a «run-time part») and helper methods of the same class that return the
query. The statement is sited at the terminal call, in the method that runs it.

Tables come from the generated Q-classes. `QOrderLine orderLine` (querydsl-sql, generated from the schema):
the table is the class name without the Q in snake case (`order_line`), a column the property in snake case
(`unitPrice` -> `unit_price`), the default naming strategy of the code generator; stated in the notes. `QUser.user`
(querydsl-jpa, generated from an entity): the query is written as JPQL over the entity and translated with the JPA
mapping (orm_jpa), like an `@Query`. `new QX("alias")` is an alias of the same table.

The expression reader is the jOOQ one (orm_jooq.Jooq) with QueryDSL's names: `loe`/`goe`, `Expressions.*Template`
with its `{0}` arguments substituted, `ExpressionUtils.and/or`, `SQLExpressions.select` / `JPAExpressions.select`
subqueries, `Wildcard.count`, projections (`Projections.constructor/bean/fields`, `new QDto(..)`, a MappingProjection
subclass whose constructor passes its columns to `super`). What it cannot read stays a «run-time part»; a query it
cannot follow is counted with the reason.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from .base import RawSite, is_test_path, part_text, trim
from .orm_jooq import JOINS, TEST_FILE, Chain, Jooq, Skip, _args, _conditional, _ph, _txt

STARTERS = {"select", "selectDistinct", "selectFrom", "selectOne", "selectZero", "from", "update", "delete", "insert",
            "merge", "query"}
TERMINALS = {"fetch", "fetchOne", "fetchFirst", "fetchCount", "fetchResults", "iterate", "stream", "execute",
             "executeWithKey", "executeWithKeys", "fetchResult", "fetchLong"}
IGNORED = {"setHint", "addFlag", "setLockMode", "setCacheable", "setComment", "clone", "fetchAll", "setUseLiterals",
           "setTimeout", "addJoinFlag", "setFlushMode", "setReadOnly", "setFetchSize", "setStatementOptions",
           "addListener", "addBatch", "fetchJoin", "setParameter", "set_param"}
STATIC_HOLDERS = {"Expressions", "ExpressionUtils", "SQLExpressions", "JPAExpressions", "Projections", "Wildcard",
                  "ConstantImpl", "QueryDSL", "Ops"}
SUB_HOLDERS = {"SQLExpressions", "JPAExpressions"}
QCLASS = re.compile(r"^Q[A-Z]\w*$")
QUERY_TYPE = re.compile(r"(?:JPA|SQL|Hibernate|JPASQL|PostgreSQL|MySQL|Oracle|SQLServer|H2|SQLite)\w*Query(?:Factory)?$|"
                        r"QueryFactory$|^(?:Abstract)?(?:SQL|JPA)?Query(?:Base)?$|^JPQLQuery$|^SQLQuery$")
FACTORY_NAME = re.compile(r"(?i)query_?factory|^qf$|^factory$|jpa_?query|sql_?query")
OPS = {"EQ": "=", "NE": "<>", "LT": "<", "GT": ">", "LOE": "<=", "GOE": ">=", "LIKE": "LIKE", "IN": "IN", "NOT_IN": "NOT IN",
       "IS_NULL": "IS NULL", "IS_NOT_NULL": "IS NOT NULL", "AND": "AND", "OR": "OR", "NOT": "NOT"}
# Q-class default instances are named after the entity (`QUser.user`, `QOrder.order`): as SQL aliases these are
# keywords, so the JPQL written for them takes an underscore.
RESERVED = {"user", "order", "group", "select", "from", "where", "table", "limit", "offset", "desc", "asc", "by", "end",
            "case", "when", "check", "default", "primary", "references", "column", "all", "and", "or", "not", "to", "as",
            "on", "in", "is", "like", "between", "union", "having", "key", "index", "value", "values", "role", "current",
            "session", "window", "range", "rows", "row", "both", "leading", "trailing", "constraint", "grant", "analyse",
            "analyze", "array", "collate", "do", "else", "except", "fetch", "for", "foreign", "into", "lateral", "new",
            "null", "only", "placing", "returning", "some", "symmetric", "then", "true", "false", "unique", "user_",
            "using", "variadic", "with", "count", "member", "object", "size", "type", "entry"}
_SNAKE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def snake(name: str) -> str:
    """The default naming strategy of the QueryDSL code generator, reversed: `OrderLine` -> `order_line`,
    `createdById` -> `created_by_id`."""
    return _SNAKE.sub("_", name).lower()


def _alias(name: str) -> str:
    return name + "_" if name.lower() in RESERVED else name


class NotQuery(Exception):
    """The terminal call is not a QueryDSL query (a list's `stream()`, a result processed further)."""


def _type_name(node: Node | None) -> str:
    return re.sub(r"<.*", "", _txt(node), flags=re.S).split(".")[-1].strip()


def _params(method: Node) -> list[Node]:
    ps = method.child_by_field_name("parameters")
    return [p for p in (ps.named_children if ps is not None else ()) if p.type in ("formal_parameter", "spread_parameter")]


class QD(Jooq):
    def __init__(self, ctx, jf, jpa: bool):
        super().__init__(ctx, jf)
        self.jpa = jpa
        self.entities: set[str] = set()
        self.derived = False            # a table or column name came from the naming strategy
        self.unknown_entity = ""
        self.bound: dict[str, tuple[QD, Node]] = {}    # constructor parameter -> (reader of the caller, argument)

    # ---- Q-class variables ------------------------------------------------------------------------
    def qvar(self, node: Node, depth: int = 0) -> tuple[str, str, bool] | None:
        """(Q-class, alias, is the generated default instance) of a Q-class variable, or None."""
        if depth > 6:
            return None
        t = node.type
        if t == "identifier" and _txt(node) in self.bound:
            owner, arg = self.bound[_txt(node)]
            return owner.qvar(arg, depth + 1)
        if t == "field_access" and _txt(node.child_by_field_name("object")) == "this":
            fld = _txt(node.child_by_field_name("field"))
            d = self.jf.fields_flat.get(fld)
            if d is not None and d.type in ("object_creation_expression", "field_access", "identifier"):
                return self._qvalue(d, fld, depth)
            typ = re.sub(r"<.*", "", self.jf.field_types.get(fld, ""), flags=re.S).split(".")[-1].strip()
            return (typ, fld, False) if QCLASS.match(typ) else None
        if t == "identifier":
            name = _txt(node)
            d = self._definition(name, node)
            if d is not None and d.id != node.id:
                return self._qvalue(d, name, depth)
            cls = self.jf.static_imports.get(name)
            if cls and QCLASS.match(cls):
                return cls, name, True
            for w in self.jf.static_wildcards:
                if QCLASS.match(w) and w[1:2].lower() + w[2:] == name:
                    return w, name, True
            typ = self.jf._type_of(name, node)
            if QCLASS.match(typ):
                return typ, name, False
            return None
        if t == "field_access":
            obj, fld = node.child_by_field_name("object"), _txt(node.child_by_field_name("field"))
            last = _txt(obj).split(".")[-1]
            if QCLASS.match(last) and not QCLASS.match(fld[:1].upper() + fld[1:] if fld else ""):
                return last, fld, True
        return None

    def _qvalue(self, d: Node, name: str, depth: int) -> tuple[str, str, bool] | None:
        if d.type == "object_creation_expression":
            ct = _type_name(d.child_by_field_name("type"))
            if QCLASS.match(ct):
                args = _args(d)
                alias = self._string(args[0]) if args else None
                return ct, alias or name, False
            return None
        if d.type in ("field_access", "identifier"):
            return self.qvar(d, depth + 1)
        return None

    def _entity(self, qcls: str):
        e = self.ctx.model.entities.get(qcls[1:])
        return e if e is not None and e.kind == "entity" else None

    def table_ref(self, node: Node) -> str | None:
        q = self.qvar(node)
        if q is None:
            return None
        qcls, alias, default = q
        if self.jpa:
            e = self._entity(qcls)
            if e is None:
                self.unknown_entity = qcls
                return _ph(node)
            self.entities.add(e.name)
            return f"{e.name} {_alias(alias)}"
        self.derived = True
        table = snake(qcls[1:])
        return table if default else f"{table} AS {alias}"

    def qualifier(self, q: tuple[str, str, bool]) -> str:
        qcls, alias, default = q
        if self.jpa:
            return _alias(alias)
        return snake(qcls[1:]) if default else alias

    def path(self, node: Node) -> str | None:
        """`orderLine.unitPrice` -> `order_line.unit_price` (SQL) or `user.address.city` (JPQL); None if `node` is
        not a path of a Q-class variable."""
        props: list[str] = []
        cur = node
        while cur is not None and cur.type == "field_access":
            q = self.qvar(cur)
            if q is not None:
                break
            props.append(_txt(cur.child_by_field_name("field")))
            cur = cur.child_by_field_name("object")
        if cur is None:
            return None
        q = self.qvar(cur)
        if q is None:
            return None
        props.reverse()
        base = self.qualifier(q)
        if not props:
            return base if self.jpa else base + ".*"
        if self.jpa:
            return base + "." + ".".join(props)
        self.derived = True
        if len(props) > 1:
            return _ph(node)
        return base + "." + snake(props[0])

    # ---- names, expressions -----------------------------------------------------------------------
    def name(self, node: Node, table: bool = False) -> str:
        if not table:
            return self.expr(node)
        ref = self.table_ref(node)
        if ref is not None:
            return ref
        if node.type == "method_invocation" and _txt(node.child_by_field_name("name")) == "as":
            obj, args = node.child_by_field_name("object"), _args(node)
            if obj is not None and self._root_of(obj) is not None and args:
                alias = self.qvar(args[0])
                return "(" + self.subquery(obj) + ") AS " + (alias[1] if alias else _ph(args[0]))
        self.runtime = True
        return _ph(node)

    def _static_holder(self, obj: Node | None) -> str:
        if obj is None:
            return ""
        last = _txt(obj).split(".")[-1]
        return last if last in STATIC_HOLDERS else ""

    def _is_fieldish(self, node: Node) -> bool:
        self.depth += 1
        try:
            if self.depth > 14:
                return False
            t = node.type
            if t == "parenthesized_expression":
                return bool(node.named_children) and self._is_fieldish(node.named_children[0])
            if t == "identifier" and _txt(node) in self.bound:
                owner, arg = self.bound[_txt(node)]
                return owner._is_fieldish(arg)
            if t == "identifier":
                if self.qvar(node) is not None:
                    return True
                d = self._definition(_txt(node), node)
                if d is None or d.id == node.id:
                    return False
                return self._root_of(d) is not None or (d.type in ("method_invocation", "field_access") and self._is_fieldish(d))
            if t == "field_access":
                if self.path(node) is not None:
                    return True
                obj = node.child_by_field_name("object")
                if self._static_holder(obj):
                    return True
                d = self._class_const(_txt(obj).split(".")[-1], _txt(node.child_by_field_name("field")))
                return d is not None and d.type in ("method_invocation", "field_access") and self._is_fieldish(d)
            if t == "method_invocation":
                obj = node.child_by_field_name("object")
                if self._static_holder(obj) or self._root_of(node) is not None:
                    return True
                return obj is not None and self._is_fieldish(obj)
            return False
        finally:
            self.depth -= 1

    def cond(self, node: Node) -> str:
        if node.type == "identifier":
            d = self._definition(_txt(node), node)
            if d is not None and d.id != node.id and d.type == "method_invocation":
                return self.expr(d)
            return _ph(node)
        if node.type in ("method_invocation", "parenthesized_expression", "field_access"):
            return self.expr(node)
        return _ph(node)

    def _template(self, args: list[Node]) -> str | None:
        args = [a for a in args if a.type != "class_literal"]
        if not args:
            return None
        fmt = self._string(args[0])
        if fmt is None:
            return None
        rest = args[1:]
        if len(rest) == 1 and rest[0].type == "array_creation_expression":
            init = next((c for c in rest[0].named_children if c.type == "array_initializer"), None)
            rest = list(init.named_children) if init is not None else rest

        def sub(m: re.Match) -> str:
            k = int(m.group(1))
            return self.operand(rest[k]) if k < len(rest) else m.group(0)
        return re.sub(r"\{(\d+)(?:\s*[a-z%]*)?\}", sub, fmt)

    def _static(self, holder: str, nm: str, args: list[Node], node: Node) -> str:
        if holder in SUB_HOLDERS and nm in STARTERS:
            return "(" + self.subquery(node) + ")"
        if nm in ("constant", "create", "asString", "asNumber", "asBoolean", "asDate", "asDateTime", "asTime", "asComparable",
                  "asEnum", "asSimple") and args:
            return self.operand(args[0])
        if nm.endswith("Template") or nm == "template":
            t = self._template(args)
            return "(" + t + ")" if t is not None and nm == "booleanTemplate" else t if t is not None else _ph(node)
        if nm.endswith("Operation") or nm in ("predicate", "operation"):
            rest = [a for a in args if a.type != "class_literal"]
            if rest:
                op = _txt(rest[0]).split(".")[-1]
                parts = [self.operand(a) for a in rest[1:]]
                sym = OPS.get(op)
                if sym in ("IS NULL", "IS NOT NULL") and parts:
                    return f"{parts[0]} {sym}"
                if sym == "NOT" and parts:
                    return f"NOT ({parts[0]})"
                if sym in ("IN", "NOT IN") and len(parts) == 2:
                    return f"{parts[0]} {sym} ({parts[1]})"
                if sym in ("AND", "OR") and parts:
                    return "(" + f" {sym} ".join(parts) + ")"
                if sym and len(parts) == 2:
                    return f"{parts[0]} {sym} {parts[1]}"
            return _ph(node)
        if holder == "ExpressionUtils" or (holder == "Expressions" and nm in ("allOf", "anyOf", "and", "or")):
            parts = [self.cond(a) for a in args if a.type != "null_literal"]
            if nm in ("and", "allOf") and parts:
                return "(" + " AND ".join(parts) + ")"
            if nm in ("or", "anyOf") and parts:
                return "(" + " OR ".join(parts) + ")"
            if nm == "eq" and len(args) == 2:
                return f"{self.operand(args[0])} = {self.operand(args[1])}"
            return _ph(node)
        if nm == "nullExpression":
            return "NULL"
        if nm in ("currentTimestamp", "currentDate", "currentTime"):
            return {"currentTimestamp": "CURRENT_TIMESTAMP", "currentDate": "CURRENT_DATE", "currentTime": "CURRENT_TIME"}[nm]
        if nm in ("count", "max", "min", "sum", "avg") and holder in ("Expressions", "SQLExpressions", "Wildcard"):
            return (FUNC_TEXT[nm] + "(" + ", ".join(self.operand(a) for a in args) + ")") if args else "COUNT(*)"
        return _ph(node)

    def expr(self, node: Node) -> str:
        self.depth += 1
        try:
            if self.depth > 14:
                return _ph(node)
            t = node.type
            if t == "identifier" and _txt(node) in self.bound:
                owner, arg = self.bound[_txt(node)]
                return owner.expr(arg)
            if t == "identifier":
                q = self.qvar(node)
                if q is not None:
                    return self.qualifier(q) if self.jpa else self.qualifier(q) + ".*"
                d = self._definition(_txt(node), node)
                if d is not None and d.id != node.id:
                    if self._root_of(d) is not None:
                        return "(" + self.subquery(d) + ")"
                    if d.type in ("method_invocation", "field_access") and self._is_fieldish(d):
                        return self.expr(d)
                return _ph(node)
            if t == "field_access":
                p = self.path(node)
                if p is not None:
                    return p
                obj = node.child_by_field_name("object")
                holder = self._static_holder(obj)
                fld = _txt(node.child_by_field_name("field"))
                if holder == "Wildcard":
                    return "COUNT(*)" if fld in ("count", "countAsInt") else "*"
                if holder == "Expressions" and fld in ("TRUE", "FALSE", "ONE", "TWO", "ZERO", "TEN", "FOUR", "THREE"):
                    return {"TRUE": "TRUE", "FALSE": "FALSE", "ZERO": "0", "ONE": "1", "TWO": "2", "THREE": "3",
                            "FOUR": "4", "TEN": "10"}[fld]
                d = self._class_const(_txt(obj).split(".")[-1], fld)
                if d is not None and d.type in ("method_invocation", "field_access") and self._is_fieldish(d):
                    return self.expr(d)
                return self.value(node) if not self._is_fieldish(node) else _ph(node)
            if t == "ternary_expression":
                return _ph(node)
            if t != "method_invocation":
                return super().expr(node)
            nm = _txt(node.child_by_field_name("name"))
            obj = node.child_by_field_name("object")
            args = _args(node)
            holder = self._static_holder(obj)
            if holder:
                return self._static(holder, nm, args, node)
            if obj is None:
                if nm in STARTERS and self._root_of(node) is not None:
                    return "(" + self.subquery(node) + ")"
                if nm in ("and", "or", "allOf", "anyOf") and args:
                    return self._static("ExpressionUtils", nm, args, node)
                return _ph(node)
            if self._root_of(node) is not None:
                if nm in ("exists", "notExists"):
                    return ("NOT " if nm == "notExists" else "") + "EXISTS (" + self.subquery(obj) + ")"
                return "(" + self.subquery(node) + ")"
            if nm in ("loe", "goe") and len(args) == 1:
                return f"{self.expr(obj)} {'<=' if nm == 'loe' else '>='} {self.operand(args[0])}"
            if nm in ("subtract", "multiply", "negate") and len(args) <= 1:
                if nm == "negate":
                    return f"-({self.expr(obj)})"
                return f"({self.expr(obj)} {'-' if nm == 'subtract' else '*'} {self.operand(args[0])})" if args else _ph(node)
            if nm == "substring" and args:
                return f"SUBSTRING({self.expr(obj)}, " + ", ".join(self.operand(a) for a in args) + ")"
            if nm in ("stringValue", "castToNum", "asc", "desc") and nm in ("stringValue", "castToNum"):
                return self.expr(obj)
            if nm in ("in", "notIn") and len(args) == 1 and args[0].type == "identifier":
                d = self._definition(_txt(args[0]), args[0])
                if d is not None and self._root_of(d) is not None:
                    return f"{self.expr(obj)} {'NOT ' if nm == 'notIn' else ''}IN ({self.subquery(d)})"
            if nm in ("eq", "ne") and len(args) == 1 and args[0].type == "null_literal":
                return f"{self.expr(obj)} IS {'NOT ' if nm == 'ne' else ''}NULL"
            return super().expr(node)
        finally:
            self.depth -= 1

    # ---- select lists and projections --------------------------------------------------------------
    def _array_items(self, node: Node, jf=None) -> list[Node] | None:
        if node.type == "array_creation_expression":
            init = next((c for c in node.named_children if c.type == "array_initializer"), None)
            return list(init.named_children) if init is not None else []
        if node.type == "array_initializer":
            return list(node.named_children)
        if node.type == "identifier":
            d = self._definition(_txt(node), node)
            if d is not None and d.id != node.id and d.type in ("array_initializer", "array_creation_expression"):
                return self._array_items(d)
        return None

    def columns(self, args: list[Node]) -> list[str]:
        out: list[str] = []
        for a in args:
            if a.type == "class_literal":
                continue
            items = self._array_items(a)
            if items is not None:
                out.extend(self.columns(items))
            elif a.type == "object_creation_expression":
                out.extend(self.projection(a))
            elif a.type == "method_invocation" and self._static_holder(a.child_by_field_name("object")) == "Projections":
                out.extend(self.columns(_args(a)))
            elif a.type == "ternary_expression":
                out.append(_ph(a))
            else:
                out.append(self.expr(a))
        return out

    def projection(self, node: Node) -> list[str]:
        """Columns of `new X(..)`: a generated `QDto` takes them as arguments; a MappingProjection / QBean
        subclass of the project passes them to `super(..)` in its constructor."""
        ct = _type_name(node.child_by_field_name("type"))
        args = _args(node)
        if QCLASS.match(ct) and not self.jf.repo.classes.get(ct):
            return self.columns(args)
        for ojf, cls in self.jf.repo.classes.get(ct, ()):
            cols = self._ctor_columns(ojf, cls, [(self, a) for a in args], 0)
            if cols:
                return cols
        return ["«" + ct + " columns»"]

    def _ctor_columns(self, ojf, cls: Node, given: list[tuple["QD", Node]], hops: int) -> list[str]:
        """Columns a constructor of `cls` passes to `super(..)`, following `this(..)`, with its parameters bound to
        the arguments given."""
        body = cls.child_by_field_name("body")
        ctors = [c for c in (body.named_children if body is not None else ()) if c.type == "constructor_declaration"]
        ctors = [c for c in ctors if len(_params(c)) == len(given)]
        for c in ctors:
            cbody = c.child_by_field_name("body")
            call = next((x for x in (cbody.named_children if cbody is not None else ()) if x.type == "explicit_constructor_invocation"), None)
            if call is None:
                continue
            al = call.child_by_field_name("arguments")
            cargs = [x for x in (al.named_children if al is not None else ()) if x.type not in ("line_comment", "block_comment")]
            other = QD(self.ctx, ojf, self.jpa)
            other.depth = self.depth
            for p, g in zip(_params(c), given):
                pn = p.child_by_field_name("name")
                if pn is not None:
                    other.bound[_txt(pn)] = g
            if _txt(call).lstrip().startswith("this"):
                if hops > 3:
                    continue
                cols = self._ctor_columns(ojf, cls, [(other, a) for a in cargs], hops + 1)
            elif _txt(call).lstrip().startswith("super"):
                cols = other.columns(cargs)
            else:
                continue
            self.derived = self.derived or other.derived
            self.entities |= other.entities
            if cols:
                return cols
        return []

    # ---- chains -------------------------------------------------------------------------------------
    def _root_of(self, node: Node) -> Node | None:
        """The factory call at the bottom of a chain (`queryFactory.select`, `SQLExpressions.select`,
        `new JPAQuery<>(em)`), or None."""
        cur = node
        while cur is not None and cur.type == "method_invocation":
            if self.is_root(cur):
                return cur
            cur = cur.child_by_field_name("object")
        if cur is not None and cur.type == "object_creation_expression" and QUERY_TYPE.search(_type_name(cur.child_by_field_name("type"))):
            return cur
        return None

    _chain_start = _root_of

    def is_root(self, call: Node) -> bool:
        nm = _txt(call.child_by_field_name("name"))
        if nm not in STARTERS:
            return False
        obj = call.child_by_field_name("object")
        if obj is None:
            return self.jf.static_imports.get(nm) in SUB_HOLDERS or any(w in SUB_HOLDERS for w in self.jf.static_wildcards)
        if obj.type == "object_creation_expression":
            return bool(QUERY_TYPE.search(_type_name(obj.child_by_field_name("type"))))
        last = _txt(obj).split(".")[-1]
        if last in SUB_HOLDERS:
            return True
        if obj.type == "method_invocation":
            mn = _txt(obj.child_by_field_name("name"))
            return bool(FACTORY_NAME.search(mn)) or (mn == "query" and nm != "query" and self.is_root(obj))
        if obj.type in ("identifier", "field_access"):
            typ = self.jf._type_of(last, call)
            if typ:
                return typ.endswith("QueryFactory")
            return bool(FACTORY_NAME.search(last))
        return False

    def links(self, top: Node) -> list[tuple[str, list[Node], Node]]:
        out = []
        cur = top
        while cur is not None and cur.type == "method_invocation":
            nm = _txt(cur.child_by_field_name("name"))
            out.append((nm, _args(cur), cur))
            if self.is_root(cur):
                break
            cur = cur.child_by_field_name("object")
        out.reverse()
        for k, (nm, _a, _n) in enumerate(out):
            if nm in TERMINALS:
                return out[:k]
        return out

    def seq(self, node: Node, depth: int = 0) -> list[tuple[str, list[Node], Node, bool]]:
        """The steps, in order, that build the query value `node`."""
        if depth > 10:
            raise Skip("query built through too many helpers and variables")
        t = node.type
        if t in ("parenthesized_expression", "cast_expression"):
            inner = node.child_by_field_name("value") or (node.named_children[-1] if node.named_children else None)
            if inner is None:
                raise NotQuery()
            return self.seq(inner, depth)
        if t == "object_creation_expression":
            if QUERY_TYPE.search(_type_name(node.child_by_field_name("type"))):
                return [("new", [], node, False)]
            raise NotQuery()
        if t == "identifier":
            return self._var_seq(node, depth)
        if t == "method_invocation":
            nm = _txt(node.child_by_field_name("name"))
            obj = node.child_by_field_name("object")
            if nm in TERMINALS:
                raise NotQuery()           # the result of an earlier fetch, processed further
            if self.is_root(node):
                return [(nm, _args(node), node, False)]
            if obj is None or obj.type == "this":
                cls = self.jf._enclosing(node, ("class_declaration", "enum_declaration", "record_declaration"))
                meth = self.jf.own_method(cls, nm, len(_args(node))) if cls is not None else None
                if meth is None:
                    raise NotQuery()
                return self.seq(self._returned(meth), depth + 1)
            return self.seq(obj, depth) + [(nm, _args(node), node, False)]
        if t == "field_access" and _txt(node.child_by_field_name("object")) == "this":
            raise Skip("query kept in a field")
        raise NotQuery()

    def _returned(self, meth: Node) -> Node:
        body = meth.child_by_field_name("body")
        rets = []
        stack = list(body.named_children) if body is not None else []
        while stack:
            n = stack.pop()
            if n.type in ("lambda_expression", "class_body", "local_class_declaration"):
                continue
            if n.type == "return_statement" and n.named_children and n.named_children[0].type != "null_literal":
                rets.append(n.named_children[0])
            stack.extend(n.named_children)
        if len(rets) != 1:
            raise NotQuery() if not rets else Skip("helper returns one of several queries")
        return rets[0]

    def _var_seq(self, ident: Node, depth: int) -> list[tuple[str, list[Node], Node, bool]]:
        name = _txt(ident)
        scopes = self.jf._scopes(ident)
        if not scopes:
            raise NotQuery()
        outer = scopes[-1] if scopes[-1].type != "lambda_expression" else scopes[0]
        for func in scopes:
            if name in self.jf.scope(func).declared or name in self.jf.scope(func).params:
                outer = func
                break
        sc = self.jf.scope(outer)
        events = sorted(sc.events.get(name, ()), key=lambda e: e[1].start_byte)
        sets = [e for e in events if e[0] == "set" and e[1].end_byte <= ident.start_byte]
        if not sets:
            if name in sc.params:
                typ = self.jf._type_of(name, ident)
                if QUERY_TYPE.search(typ):
                    raise Skip("query passed in by the caller")
            raise NotQuery()
        _kind, set_node, value = sets[-1]
        base = self.seq(value, depth + 1)
        later: list[tuple[str, list[Node], Node, bool]] = []
        for kind, node, _payload in events:
            if node.start_byte < set_node.end_byte or node.end_byte > ident.start_byte:
                continue
            if node.start_byte <= ident.start_byte < node.end_byte:
                continue
            if kind == "opaque":
                callee = node.child_by_field_name("name")
                later.append(("opaque", [], node, True))
                continue
            if kind != "chain":
                continue
            cond = _conditional(self.jf, node, set_node)
            steps = []
            cur = node
            while cur is not None and cur.type == "method_invocation":
                steps.append((_txt(cur.child_by_field_name("name")), _args(cur), cur))
                cur = cur.child_by_field_name("object")
            for nm, a, n in reversed(steps):
                if nm in TERMINALS:
                    break
                later.append((nm, a, n, cond))
        return base + later

    # ---- steps ---------------------------------------------------------------------------------------
    def step(self, c: Chain, nm: str, args: list[Node], node: Node, conditional: bool) -> None:
        if nm in IGNORED or nm == "new" or nm in ("query",) and not args:
            if nm == "addBatch":
                c.hints.append("batched")
            return
        if nm == "opaque":
            c.hints.append("the query is passed to " + trim(_txt(node.child_by_field_name("name")), 60) + ", which may add to it")
            return
        if conditional:
            if nm == "set" and c.kind == "select":
                return
            return super().step(c, nm, args, node, True)
        if nm == "from" and not c.kind:
            c.kind = "select"
        if nm == "from":
            for a in args:
                c.tables.append(self.name(a, True))
            return
        if nm in ("select", "selectDistinct") and c.kind == "insert":
            if args:
                c.set_ops.append(self.subquery(args[0]) if self._root_of(args[0]) is not None else _ph(args[0]))
            return
        if nm in ("select", "selectDistinct"):
            c.kind = "select"
            c.distinct = c.distinct or nm == "selectDistinct"
            c.select.extend(self.columns(args))
            return
        if nm == "insert":
            c.kind = "insert"
            c.table = self.name(args[0], True) if args else "«table»"
            return
        if nm == "merge":
            c.kind = "insert"
            c.table = self.name(args[0], True) if args else "«table»"
            c.conflict = "ON CONFLICT DO UPDATE"
            return
        if nm == "set" and c.kind == "select":
            return                      # a Param bound to its value, not a column
        if nm == "set" and len(args) == 2:
            col = self.expr(args[0]).split(".")[-1]
            c.sets.append(f"{col} = {self.operand(args[1]) if args[1].type != 'null_literal' else 'NULL'}")
            return
        if nm == "setNull" and args:
            c.sets.append(f"{self.expr(args[0]).split('.')[-1]} = NULL")
            return
        if nm == "populate":
            c.sets.append("«columns of " + (part_text(_txt(args[0])).replace("»", ">") if args else "?") + "» = ?")
            return
        if nm in ("columns", "values"):
            if nm == "columns":
                c.columns = [self.expr(a).split(".")[-1] for a in args]
            else:
                c.values = [self.operand(a) if a.type != "null_literal" else "NULL" for a in args]
            return
        if nm in JOINS and len(args) == 2:      # JPA: join(user.orders, order)
            target, alias = args
            q = self.qvar(alias)
            c.joins.append(f"{JOINS[nm]} {self.expr(target)} {_alias(q[1]) if q else _ph(alias)}")
            c.pending_join = len(c.joins) - 1
            c.last = "on"
            return
        if nm == "where":
            c.where.extend(self.cond(a) for a in args if a.type != "null_literal")
            c.last = "where"
            return
        if nm == "having":
            c.having.extend(self.cond(a) for a in args if a.type != "null_literal")
            c.last = "having"
            return
        if nm in ("orderBy", "groupBy"):
            (c.order if nm == "orderBy" else c.group).extend(self.expr(a) for a in args)
            return
        if nm == "restrict" and args:
            c.tail.append(_ph(args[0]))
            return
        if nm in ("limit", "offset") and args:
            v = _txt(args[0]) if args[0].type == "decimal_integer_literal" else "?"
            if nm == "limit":
                c.limit = v
            else:
                c.offset = v
            return
        super().step(c, nm, args, node, False)


FUNC_TEXT = {"count": "COUNT", "max": "MAX", "min": "MIN", "sum": "SUM", "avg": "AVG"}


def _jpa_file(jf, model) -> bool:
    if any(i.startswith("com.querydsl.jpa") for i in jf.imports):
        return True
    if any(i.startswith("com.querydsl.sql") for i in jf.imports):
        return False
    return bool(model.by_name)


def extend(ctx, sites: list[RawSite], stats) -> list[RawSite]:
    from .orm_jpa import Untranslatable, translate
    claimed: list[tuple[str, int, int]] = []
    for jf in ctx.repo.files:
        if not any(i.startswith("com.querydsl") for i in jf.imports):
            continue
        test = is_test_path(jf.rel) or bool(TEST_FILE.search(jf.rel))
        jpa = _jpa_file(jf, ctx.model)
        for term in jf.calls:
            tname = _txt(term.child_by_field_name("name"))
            if tname not in TERMINALS or _args(term):
                continue
            obj = term.child_by_field_name("object")
            if obj is None:
                continue
            q = QD(ctx, jf, jpa)
            line = term.start_point[0] + 1
            try:
                steps = q.seq(obj)
            except NotQuery:
                continue
            except Skip as exc:
                stats.seen("querydsl", test)
                stats.miss("querydsl", str(exc), jf.rel, line, test)
                continue
            except RecursionError:
                continue
            stats.seen("querydsl", test)
            c = Chain()
            try:
                for nm, a, n, cond in steps:
                    q.step(c, nm, a, n, cond)
                if c.unknown_steps:
                    raise Skip("chain step not known: " + c.unknown_steps[0])
                if c.kind == "select" and not c.tables:
                    raise Skip("SELECT without FROM in this chain (the FROM is added elsewhere)")
                if not c.kind:
                    raise Skip("query with no statement kind (no select, update, delete or insert step)")
                if jpa and c.kind == "select" and not c.select and c.tables:
                    c.select = [c.tables[0].split()[-1]]
                variants = []
                if tname == "fetchFirst" and c.kind == "select":
                    c.limit = "1"
                if tname in ("fetchCount", "fetchResults") and c.kind == "select":
                    counted = Chain()
                    counted.__dict__.update({k: (list(v) if isinstance(v, list) else v) for k, v in c.__dict__.items()})
                    counted.select, counted.order, counted.limit, counted.offset = ["COUNT(*)"], [], "", ""
                    counted.distinct = False
                    variants.append(("count", counted.sql()))
                if tname != "fetchCount":
                    variants.append((c.kind, c.sql()))
            except Skip as exc:
                stats.miss("querydsl", str(exc), jf.rel, line, test)
                continue
            except RecursionError:
                stats.miss("querydsl", "expression nested too deeply", jf.rel, line, test)
                continue
            if q.unknown_entity:
                stats.miss("querydsl", f"entity of {q.unknown_entity} not found in the mapping", jf.rel, line, test)
                continue
            table = (c.tables[0] if c.tables else c.table).split(" AS ")[0]
            notes, conf = [], "high"
            if jpa:
                try:
                    done = []
                    for kind, jpql in variants:
                        r = translate(jpql, ctx.model)
                        done.append((kind, r.sql))
                        notes.extend(n for n in r.notes if n not in notes)
                        conf = "medium" if r.assumed else conf
                    variants = done
                except Untranslatable as exc:
                    stats.miss("querydsl", "JPQL not translated: " + str(exc), jf.rel, line, test)
                    continue
                table = table.split()[0]
                e = ctx.model.by_name.get(table)
                table = ctx.model.table(e) if e is not None else table
            elif q.derived:
                notes.append("table and column names are the Q-class and property names in snake case "
                             "(the QueryDSL code generator's default naming)")
                conf = "medium"
            if any("«" in s for _k, s in variants):
                conf = "medium" if conf == "high" else conf
            if c.hints:
                notes.append("; ".join(c.hints))
            if q.runtime or "«" in table:
                notes.append("the table is decided at run time")
                conf = "low"
            if tname == "fetchResults":
                notes.append("fetchResults runs a count and the page")
            for kind, sql in variants:
                s = ctx.site(jf, term, sql, "querydsl", table, kind, conf, notes,
                             sink=trim(_txt(obj).split("(")[0].split(".")[-1] + "." + tname if obj.type != "method_invocation" else tname, 80),
                             line_node=term)
                s.is_test = test
            stats.hit("querydsl", len(variants), test)
            claimed.append((jf.rel, term.start_point[0] + 1, term.end_point[0] + 1))
    if not claimed:
        return sites
    kept = []
    for s in sites:
        if s.sql is None and s.language == "java" and any(rel == s.file and lo <= s.line <= hi for rel, lo, hi in claimed):
            continue
        kept.append(s)
    return kept
