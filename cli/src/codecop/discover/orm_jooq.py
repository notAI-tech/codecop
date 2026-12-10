"""jOOQ DSL chains as SQL.

`dsl.select(A, B).from(T).where(A.eq(x)).and(cond).orderBy(B.desc()).limit(10).fetch()` becomes
`SELECT a, b FROM t WHERE a = ? AND «cond» ORDER BY b DESC LIMIT 10`. Tables and fields are read from
`DSL.table("...")` / `DSL.field("...")` / `DSL.name("...")` (also through constants and local variables) and from
generated classes (`AUTHOR.FIRST_NAME`: the constant names, lower-cased; stated in the notes). Bound values are
`?`. A condition, table or field that is built in a variable or a helper is a «run-time part» holding its source
text; so is a step added inside an `if` after the chain was assigned to a variable.

A chain whose table is only known at run time is still reported (the statement's shape is real) with the table
as a run-time part and confidence "low". What is not a jOOQ chain this reader knows is counted with the reason.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from .base import RawSite, is_test_path, part_text, trim

STARTERS = {"select", "selectDistinct", "selectFrom", "selectCount", "selectOne", "selectZero", "insertInto", "update",
            "deleteFrom", "delete", "mergeInto"}
TERMINALS = {"fetch", "fetchOne", "fetchAny", "fetchInto", "fetchOneInto", "fetchOptional", "fetchOptionalInto",
             "fetchSingle", "fetchSingleInto", "fetchMap", "fetchGroups", "fetchSet", "fetchArray", "fetchLazy",
             "fetchStream", "fetchStreamInto", "fetchSize", "stream", "iterator", "execute", "executeAsync", "fetchAsync",
             "fetchAnyInto", "fetchMaps", "fetchOneMap", "fetchResultSet", "fetchMany", "collect", "forEach", "getSQL",
             "getQuery", "asTable", "asField", "fetchValues", "fetchValue", "queryTimeout", "keepStatement", "maxRows",
             "fetchExists", "fetchCount"}
COMPARE = {"eq": "=", "equal": "=", "ne": "<>", "notEqual": "<>", "lt": "<", "lessThan": "<", "le": "<=",
           "lessOrEqual": "<=", "gt": ">", "greaterThan": ">", "ge": ">=", "greaterOrEqual": ">=",
           "isDistinctFrom": "IS DISTINCT FROM", "isNotDistinctFrom": "IS NOT DISTINCT FROM"}
FUNCS = {"count": "COUNT", "max": "MAX", "min": "MIN", "sum": "SUM", "avg": "AVG", "lower": "LOWER", "upper": "UPPER",
         "coalesce": "COALESCE", "nvl": "COALESCE", "concat": "CONCAT", "length": "LENGTH", "trim": "TRIM", "abs": "ABS",
         "round": "ROUND", "floor": "FLOOR", "ceil": "CEIL", "greatest": "GREATEST", "least": "LEAST", "nullif": "NULLIF",
         "ifnull": "COALESCE", "isnull": "COALESCE", "countDistinct": "COUNT(DISTINCT", "rowNumber": "ROW_NUMBER",
         "trunc": "TRUNC", "substring": "SUBSTRING", "replace": "REPLACE", "year": "YEAR", "month": "MONTH", "day": "DAY",
         "md5": "MD5", "position": "POSITION", "left": "LEFT", "right": "RIGHT", "sqrt": "SQRT", "power": "POWER",
         "any": "ANY", "all": "ALL", "exp": "EXP", "ln": "LN", "sign": "SIGN", "rank": "RANK", "denseRank": "DENSE_RANK",
         "lead": "LEAD", "lag": "LAG", "firstValue": "FIRST_VALUE", "lastValue": "LAST_VALUE", "arrayAgg": "ARRAY_AGG",
         "stringAgg": "STRING_AGG", "groupConcat": "GROUP_CONCAT", "jsonArrayAgg": "JSON_ARRAYAGG", "toChar": "TO_CHAR",
         "toDate": "TO_DATE", "dateDiff": "DATEDIFF", "bitAnd": "BIT_AND", "bitOr": "BIT_OR"}
NO_ARG = {"now": "CURRENT_TIMESTAMP", "currentTimestamp": "CURRENT_TIMESTAMP", "currentDate": "CURRENT_DATE",
          "currentTime": "CURRENT_TIME", "currentLocalDateTime": "CURRENT_TIMESTAMP", "currentOffsetDateTime": "CURRENT_TIMESTAMP",
          "currentLocalDate": "CURRENT_DATE", "asterisk": "*", "rand": "RANDOM()", "uuid": "UUID()", "one": "1", "zero": "0"}
JOINS = {"join": "JOIN", "innerJoin": "JOIN", "leftJoin": "LEFT JOIN", "leftOuterJoin": "LEFT JOIN",
         "rightJoin": "RIGHT JOIN", "rightOuterJoin": "RIGHT JOIN", "fullJoin": "FULL JOIN", "fullOuterJoin": "FULL JOIN",
         "crossJoin": "CROSS JOIN", "naturalJoin": "NATURAL JOIN", "straightJoin": "JOIN"}
UPPER = re.compile(r"^[A-Z][A-Z0-9_]*$")
GENERATED_HOLDERS = ("Tables", "references")      # where jOOQ's code generator puts the table constants (Java, Kotlin)
RECEIVER = re.compile(r"(dsl|ctx|context|create|jooq|db|database|sql|query|tx|trx|configuration|using)", re.I)
TEST_FILE = re.compile(r"(^|/)src/(test|it|integration-?test)/|(Test|Tests|IT|TestCase)\.java$")


class Skip(Exception):
    pass


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _args(node: Node | None) -> list[Node]:
    al = node.child_by_field_name("arguments") if node is not None else None
    return [c for c in al.named_children if c.type not in ("line_comment", "block_comment")] if al is not None else []


def _ph(node: Node | str) -> str:
    text = node if isinstance(node, str) else _txt(node)
    return "«" + part_text(text).replace("»", ">").replace("«", "<") + "»"


def _ident(name: str) -> str:
    name = name.strip()
    return name if re.fullmatch(r"[A-Za-z_][\w.$]*|\*", name) else '"' + name.replace('"', "") + '"' if name else name


class Chain:
    """One jOOQ statement being assembled from the steps of a call chain."""

    def __init__(self) -> None:
        self.kind = ""
        self.distinct = False
        self.select: list[str] = []
        self.table = ""
        self.tables: list[str] = []
        self.joins: list[str] = []
        self.where: list[str] = []
        self.group: list[str] = []
        self.having: list[str] = []
        self.order: list[str] = []
        self.limit = ""
        self.offset = ""
        self.tail: list[str] = []
        self.sets: list[str] = []
        self.columns: list[str] = []
        self.values: list[str] = []
        self.conflict = ""
        self.returning: list[str] = []
        self.pending_join = -1
        self.last = ""               # where | having | on: what a following and()/or() extends
        self.set_ops: list[str] = []
        self.runtime_table = False
        self.generated = False
        self.unknown_steps: list[str] = []
        self.hints: list[str] = []

    def sql(self) -> str:
        if self.kind == "select":
            cols = ", ".join(self.select) if self.select else "*"
            out = "SELECT " + ("DISTINCT " if self.distinct else "") + cols
            if self.tables:
                out += " FROM " + ", ".join(self.tables)
            out += "".join(" " + j for j in self.joins)
            if self.where:
                out += " WHERE " + " AND ".join(self.where)
            if self.group:
                out += " GROUP BY " + ", ".join(self.group)
            if self.having:
                out += " HAVING " + " AND ".join(self.having)
            out += "".join(" " + s for s in self.set_ops)
            if self.order:
                out += " ORDER BY " + ", ".join(self.order)
            if self.limit:
                out += " LIMIT " + self.limit
            if self.offset:
                out += " OFFSET " + self.offset
            return out + "".join(" " + t for t in self.tail)
        if self.kind == "insert":
            out = f"INSERT INTO {self.table}"
            if self.sets and not self.columns:
                self.columns = [s.split(" = ", 1)[0] for s in self.sets]
                self.values = [s.split(" = ", 1)[1] if " = " in s else "?" for s in self.sets]
            if self.columns:
                out += " (" + ", ".join(self.columns) + ")"
            if self.set_ops:
                out += " " + " ".join(self.set_ops)
            else:
                unknown = any("«" in c for c in self.columns)
                out += " VALUES (" + ", ".join(self.values or (["«values»"] if unknown else ["?" for _ in self.columns]) or ["«values»"]) + ")"
            if self.conflict:
                out += " " + self.conflict
            if self.returning:
                out += " RETURNING " + ", ".join(self.returning)
            return out
        if self.kind == "update":
            out = f"UPDATE {self.table} SET " + ", ".join(self.sets or ["«columns» = «values»"])
            if self.where:
                out += " WHERE " + " AND ".join(self.where)
            if self.returning:
                out += " RETURNING " + ", ".join(self.returning)
            return out
        if self.kind == "delete":
            out = f"DELETE FROM {self.table}"
            if self.where:
                out += " WHERE " + " AND ".join(self.where)
            if self.returning:
                out += " RETURNING " + ", ".join(self.returning)
            return out
        raise Skip("statement kind not handled")


class Jooq:
    def __init__(self, ctx, jf):
        self.ctx = ctx
        self.jf = jf
        self.depth = 0
        self.generated = False
        self.runtime = False

    # ---- definitions behind names -----------------------------------------------------------------
    def _definition(self, name: str, at: Node) -> Node | None:
        """The expression a constant or an unconditionally assigned local variable stands for."""
        jf = self.jf
        for func in jf._scopes(at):
            events = [e for e in jf.scope(func).events.get(name, ()) if e[0] == "set" and e[1].end_byte <= at.start_byte]
            if name in jf.scope(func).declared:
                return events[0][2] if len(events) == 1 else None
        value = jf.fields_flat.get(name)
        if value is not None:
            return value
        cls = jf.static_imports.get(name)
        if cls:
            for ojf, node in jf.repo.classes.get(cls, ()):
                v = ojf.class_fields.get(node.id, {}).get(name)
                if v is not None:
                    return v
        cur = jf._enclosing(at, ("class_declaration", "interface_declaration"))
        seen: set[str] = set()
        queue = list(jf.supers(cur)) if cur is not None else []
        while queue:
            sup = queue.pop(0)
            if sup in seen:
                continue
            seen.add(sup)
            for ojf, node in jf.repo.classes.get(sup, ()):
                v = ojf.class_fields.get(node.id, {}).get(name)
                if v is not None:
                    return v
                queue.extend(ojf.supers(node))
        return None

    def _elsewhere(self, name: str, table: bool) -> str | None:
        """A constant defined in another class (static import, wildcard import): its name, when every definition
        of that constant in the repository gives the same one."""
        if not UPPER.match(name):
            return None
        found: set[str] = set()
        for ojf, value in self.jf.repo.statics.get(name, ()):
            if value.type != "method_invocation":
                return None
            other = Jooq(self.ctx, ojf)
            other.depth = self.depth
            text = other.name(value, table)
            if "«" in text:
                return None
            found.add(text)
        return next(iter(found)) if len(found) == 1 else None

    def _class_const(self, cls: str, name: str) -> Node | None:
        for ojf, node in self.jf.repo.classes.get(cls, ()):
            v = ojf.class_fields.get(node.id, {}).get(name)
            if v is not None:
                return v
        return None

    def _string(self, node: Node) -> str | None:
        try:
            r = self.jf.resolve(node, node, 0)
        except Exception:
            return None
        return r.text if r is not None and not r.dynamic and "«" not in r.text else None

    # ---- names: tables and fields -----------------------------------------------------------------
    def name(self, node: Node, table: bool = False) -> str:
        """A table or a field as SQL text, or a «run-time part»."""
        self.depth += 1
        try:
            if self.depth > 12:
                return self._runtime(node, table)
            t = node.type
            if t == "string_literal":
                return _ident(self._string(node) or "") or self._runtime(node, table)
            if t == "identifier":
                d = self._definition(_txt(node), node)
                if d is not None and d.id != node.id:
                    return self.name(d, table)
                far = self._elsewhere(_txt(node), table)
                if far is None and table and UPPER.match(_txt(node)) and self.jf.static_imports.get(_txt(node)) in GENERATED_HOLDERS:
                    self.generated = True          # a generated table imported by name (Tables.X; Kotlin: tables.references.X)
                    return _txt(node).lower()
                return far if far is not None else self._runtime(node, table)
            if t == "field_access":
                obj, fld = node.child_by_field_name("object"), _txt(node.child_by_field_name("field"))
                otext = _txt(obj)
                d = self._class_const(otext.split(".")[-1], fld)
                if d is not None:
                    return self.name(d, table)
                parts = [p for p in (otext + "." + fld).split(".")]
                if all(UPPER.match(p) for p in parts[-2:]) or (UPPER.match(parts[-1]) and parts[0] in ("Tables", "Keys")):
                    self.generated = True          # generated jOOQ classes: TABLE.COLUMN
                    keep = [p.lower() for p in parts if UPPER.match(p)]
                    return ".".join(keep[-2:]) if not table else keep[-1]
                return self._runtime(node, table)
            if t == "method_invocation":
                nm = _txt(node.child_by_field_name("name"))
                obj = node.child_by_field_name("object")
                args = _args(node)
                if nm in ("field", "table", "name", "quotedName", "unquotedName", "keyword", "sql", "raw") and args and \
                        (obj is None or _txt(obj) in ("DSL", "org.jooq.impl.DSL")):
                    first = args[0]
                    if first.type == "method_invocation" and _txt(first.child_by_field_name("name")) in ("name", "quotedName", "unquotedName", "sql", "raw", "select", "selectFrom", "selectDistinct"):
                        if _txt(first.child_by_field_name("name")).startswith("select"):
                            return "(" + self.subquery(first) + ")"
                        return self.name(first, table)
                    parts = [self._string(a) for a in args if a.type != "class_literal" and not _txt(a).endswith(".class")]
                    if nm in ("name", "quotedName", "unquotedName") and parts and all(p is not None for p in parts):
                        return ".".join(_ident(p) for p in parts)
                    s = self._string(first)
                    if s is not None:
                        return s if re.search(r"[\s(]", s) else _ident(s)
                    return self._runtime(node, table)
                if nm == "as" and obj is not None and args:
                    alias = self._string(args[0])
                    base = self.name(obj, table) if table else self.expr(obj)
                    return f"{base} AS {_ident(alias)}" if alias else base
                if not table:
                    return self.expr(node)
                if nm.startswith("select"):
                    return "(" + self.subquery(node) + ")"
                return self._runtime(node, table)
            return self._runtime(node, table)
        finally:
            self.depth -= 1

    def _runtime(self, node: Node, table: bool) -> str:
        if table:
            self.runtime = True
        return _ph(node)

    def _is_fieldish(self, node: Node) -> bool:
        t = node.type
        if t == "field_access":
            return True
        if t == "identifier":
            d = self._definition(_txt(node), node)
            if d is None:
                return self._elsewhere(_txt(node), False) is not None
            return d.type == "method_invocation" and _txt(d.child_by_field_name("name")) in ("field", "name", "quotedName") \
                and (d.child_by_field_name("object") is None or _txt(d.child_by_field_name("object")) == "DSL")
        if t == "method_invocation":
            nm = _txt(node.child_by_field_name("name"))
            obj = node.child_by_field_name("object")
            dsl = obj is None or _txt(obj) in ("DSL", "org.jooq.impl.DSL")
            if dsl and (nm in ("field", "name", "quotedName", "val", "value", "inline", "sql", "raw") or nm in NO_ARG or nm.startswith("select")):
                return True
            if nm in FUNCS and (obj is None or _txt(obj) == "DSL"):
                return True
            if nm in ("as", "cast", "coerce", "plus", "minus", "add", "sub", "mul", "div", "times", "divide", "lower", "upper",
                      "trim", "max", "min", "sum", "count", "avg", "desc", "asc"):
                return obj is not None and self._is_fieldish(obj)
        return False

    def value(self, node: Node) -> str:
        t = node.type
        if t == "string_literal":
            s = self._string(node)
            return "'" + s.replace("'", "''") + "'" if s is not None else "?"
        if t in ("decimal_integer_literal", "decimal_floating_point_literal"):
            return re.sub(r"[LlFfDd]$", "", _txt(node))
        if t in ("true", "false"):
            return t.upper()
        if t == "null_literal":
            return "NULL"
        if self._is_fieldish(node):
            return self.expr(node)
        return "?"

    # ---- expressions ------------------------------------------------------------------------------
    def expr(self, node: Node) -> str:
        """A field expression, an order item or a condition."""
        self.depth += 1
        try:
            if self.depth > 14:
                return _ph(node)
            t = node.type
            if t == "parenthesized_expression":
                return self.expr(node.named_children[0]) if node.named_children else _ph(node)
            if t in ("string_literal", "decimal_integer_literal", "decimal_floating_point_literal", "true", "false", "null_literal"):
                return self.value(node)
            if t in ("identifier", "field_access"):
                if t == "identifier":
                    d = self._definition(_txt(node), node)
                    if d is not None and d.id != node.id:
                        if d.type == "method_invocation" and (self._is_fieldish(d) or self._is_condition(d)):
                            return self.expr(d)
                        return _ph(node)
                    far = self._elsewhere(_txt(node), False)
                    return far if far is not None else _ph(node)
                return self.name(node)
            if t != "method_invocation":
                return _ph(node)
            nm = _txt(node.child_by_field_name("name"))
            obj = node.child_by_field_name("object")
            args = _args(node)
            dsl = obj is None or _txt(obj) in ("DSL", "org.jooq.impl.DSL")
            if nm in ("field", "name", "quotedName", "unquotedName", "sql", "raw") and dsl:
                return self.name(node)
            if nm in ("val", "value", "inline", "param") and dsl:
                return self.value(args[0]) if args and nm == "inline" else "?"
            if nm in NO_ARG and not args:
                if nm == "asterisk" and obj is not None and not dsl:
                    return self.name(obj, True).split(" AS ")[-1] + ".*"
                return NO_ARG[nm]
            if nm in ("select", "selectDistinct", "selectFrom", "selectCount", "selectOne"):
                return "(" + self.subquery(node) + ")"
            if dsl:
                if nm in ("and", "or"):
                    parts = [self.expr(a) for a in args]
                    return "(" + f" {nm.upper()} ".join(parts) + ")" if parts else "1 = 1"
                if nm == "not" and args:
                    return "NOT (" + self.expr(args[0]) + ")"
                if nm in ("noCondition", "trueCondition"):
                    return "1 = 1"
                if nm == "falseCondition":
                    return "1 = 0"
                if nm == "condition" and args:
                    s = self._string(args[0])
                    return "(" + s + ")" if s is not None else _ph(node)
                if nm in ("exists", "notExists") and args:
                    return ("NOT " if nm == "notExists" else "") + "EXISTS (" + self.subquery(args[0]) + ")"
                if nm == "count" and not args:
                    return "COUNT(*)"
                if nm == "countDistinct":
                    return "COUNT(DISTINCT " + ", ".join(self.expr(a) for a in args) + ")"
                if nm in FUNCS:
                    return FUNCS[nm] + "(" + ", ".join(self.value(a) if not self._is_fieldish(a) else self.expr(a) for a in args) + ")"
                return _ph(node)
            # methods on a field or a condition
            left = self.expr(obj)
            if nm in COMPARE and len(args) == 1:
                return f"{left} {COMPARE[nm]} {self.operand(args[0])}"
            if nm in ("in", "notIn"):
                neg = "NOT " if nm == "notIn" else ""
                if len(args) == 1 and args[0].type == "method_invocation" and _txt(args[0].child_by_field_name("name")).startswith("select"):
                    return f"{left} {neg}IN ({self.subquery(args[0])})"
                if len(args) == 1 and self._chain_start(args[0]) is not None:
                    return f"{left} {neg}IN ({self.subquery(args[0])})"
                vals = [self.value(a) for a in args] if len(args) > 1 else ["?"]
                return f"{left} {neg}IN ({', '.join(vals)})"
            if nm in ("like", "notLike", "likeIgnoreCase", "notLikeIgnoreCase", "contains", "containsIgnoreCase", "startsWith",
                      "endsWith", "startsWithIgnoreCase", "endsWithIgnoreCase", "notContains", "likeRegex", "similarTo") and args:
                neg = "NOT " if nm.startswith("not") else ""
                op = "~" if nm == "likeRegex" else "SIMILAR TO" if nm == "similarTo" else "LIKE"
                if "IgnoreCase" in nm:
                    return f"LOWER({left}) {neg}LIKE LOWER({self.operand(args[0])})"
                return f"{left} {neg}{op} {self.operand(args[0])}"
            if nm in ("isNull", "isNotNull", "isTrue", "isFalse") and not args:
                return left + {"isNull": " IS NULL", "isNotNull": " IS NOT NULL", "isTrue": " = TRUE", "isFalse": " = FALSE"}[nm]
            if nm in ("between", "notBetween") and len(args) == 2:
                return f"{left} {'NOT ' if nm == 'notBetween' else ''}BETWEEN {self.operand(args[0])} AND {self.operand(args[1])}"
            if nm in ("and", "or", "andNot", "orNot") and len(args) == 1:
                if obj is not None and obj.type == "method_invocation" and _txt(obj.child_by_field_name("name")) == "between" and len(_args(obj)) == 1:
                    return f"{self.expr(obj.child_by_field_name('object'))} BETWEEN {self.operand(_args(obj)[0])} AND {self.operand(args[0])}"
                right = self.expr(args[0])
                if nm.endswith("Not"):
                    right = "NOT (" + right + ")"
                return f"({left} {'AND' if nm.startswith('and') else 'OR'} {right})"
            if nm == "not" and not args:
                return "NOT (" + left + ")"
            if nm in ("desc", "asc") and not args:
                return f"{left} {nm.upper()}"
            if nm in ("nullsFirst", "nullsLast") and not args:
                return f"{left} NULLS {'FIRST' if nm == 'nullsFirst' else 'LAST'}"
            if nm == "as" and args:
                alias = self._string(args[0])
                return f"{left} AS {_ident(alias)}" if alias else left
            if nm in ("cast", "coerce", "convertFrom", "convert", "getField", "getName"):
                return left
            if nm in ("plus", "add", "minus", "sub", "mul", "times", "div", "divide", "mod") and len(args) == 1:
                op = {"plus": "+", "add": "+", "minus": "-", "sub": "-", "mul": "*", "times": "*", "div": "/", "divide": "/", "mod": "%"}[nm]
                return f"({left} {op} {self.operand(args[0])})"
            if nm in ("max", "min", "sum", "avg", "count", "lower", "upper", "trim", "length", "abs") and not args:
                return f"{FUNCS[nm]}({left})"
            if nm == "countDistinct" and not args:
                return f"COUNT(DISTINCT {left})"
            if nm in ("coalesce", "nvl", "concat") and args:
                return f"{FUNCS[nm]}({left}, {', '.join(self.operand(a) for a in args)})"
            if nm == "field" and args:              # TABLE.field("name")
                s = self._string(args[0])
                return (left.split(" AS ")[-1] + "." + _ident(s)) if s else _ph(node)
            if nm == "over":
                return left + (" OVER (" + _ph(args[0]) + ")" if args else " OVER ()")
            return _ph(node)
        finally:
            self.depth -= 1

    def _is_condition(self, node: Node) -> bool:
        if node.type != "method_invocation":
            return False
        nm = _txt(node.child_by_field_name("name"))
        return nm in COMPARE or nm in ("in", "notIn", "like", "isNull", "isNotNull", "between", "and", "or", "not", "condition",
                                       "noCondition", "trueCondition", "falseCondition", "exists", "notExists", "contains",
                                       "startsWith", "endsWith", "likeIgnoreCase", "isTrue", "isFalse", "notLike")

    def operand(self, node: Node) -> str:
        return self.expr(node) if self._is_fieldish(node) else self.value(node)

    def cond(self, node: Node) -> str:
        if node.type == "string_literal":
            s = self._string(node)
            return "(" + s + ")" if s else _ph(node)
        if node.type == "method_invocation" or node.type == "parenthesized_expression":
            return self.expr(node)
        if node.type == "identifier":
            d = self._definition(_txt(node), node)
            if d is not None and self._is_condition(d):
                return self.expr(d)
        return _ph(node)

    # ---- chains -----------------------------------------------------------------------------------
    def _chain_start(self, node: Node) -> Node | None:
        """The starter call (`select`, `insertInto`, ...) at the bottom of a call chain, or None."""
        cur = node
        while cur is not None and cur.type == "method_invocation":
            if _txt(cur.child_by_field_name("name")) in STARTERS:
                return cur
            cur = cur.child_by_field_name("object")
        return None

    def links(self, top: Node) -> list[tuple[str, list[Node], Node]]:
        out = []
        cur = top
        while cur is not None and cur.type == "method_invocation":
            nm = _txt(cur.child_by_field_name("name"))
            out.append((nm, _args(cur), cur))
            if nm in STARTERS:
                break
            cur = cur.child_by_field_name("object")
        out.reverse()
        for k, (nm, _a, _n) in enumerate(out):
            if nm in TERMINALS:
                return out[:k]          # what follows processes the result
        return out

    def subquery(self, node: Node) -> str:
        if node.type == "identifier":
            d = self._definition(_txt(node), node)
            if d is None or self._chain_start(d) is None:
                return _ph(node)
            node = d
        if self._chain_start(node) is None:
            return _ph(node)
        c = Chain()
        for nm, args, n in self.links(node):
            self.step(c, nm, args, n, False)
        return c.sql()

    def step(self, c: Chain, nm: str, args: list[Node], node: Node, conditional: bool) -> None:
        if conditional:
            text = _ph(nm + "(" + ", ".join(_txt(a) for a in args) + ")")
            if nm in ("where", "and", "or", "andNot", "orNot", "having") or nm in JOINS or nm == "on":
                (c.having if c.last == "having" else c.where).append(text) if nm not in JOINS and nm != "on" else c.joins.append(text)
            elif nm in ("orderBy",):
                c.order.append(text)
            elif nm == "limit":
                c.limit = c.limit or text
            elif nm == "offset":
                c.offset = c.offset or text
            elif nm in ("set", "values", "columns"):
                c.sets.append(text + " = ?") if c.kind == "update" else c.tail.append(text)
            elif nm not in TERMINALS:
                c.tail.append(text)
            return
        if nm in ("select", "selectDistinct"):
            c.kind = "select"
            c.distinct = nm == "selectDistinct"
            for a in args:
                c.select.append(self.name(a) if a.type != "method_invocation" else self.expr(a))
        elif nm == "selectFrom":
            c.kind = "select"
            c.tables.append(self.name(args[0], True) if args else "«table»")
        elif nm in ("selectCount", "selectOne", "selectZero"):
            c.kind = "select"
            c.select.append({"selectCount": "COUNT(*)", "selectOne": "1", "selectZero": "0"}[nm])
        elif nm == "from":
            for a in args:
                c.tables.append(self.name(a, True))
        elif nm in JOINS and args:
            c.joins.append(f"{JOINS[nm]} {self.name(args[0], True)}")
            c.pending_join = len(c.joins) - 1
            c.last = "on"
        elif nm in ("on", "onKey", "using") and c.pending_join >= 0:
            if nm == "on" and args:
                c.joins[c.pending_join] += " ON " + " AND ".join(self.cond(a) for a in args)
            elif nm == "using" and args:
                c.joins[c.pending_join] += " USING (" + ", ".join(self.name(a) for a in args) + ")"
            c.last = "on"
        elif nm == "where":
            c.where.extend(self.cond(a) for a in args)
            c.last = "where"
        elif nm in ("and", "or", "andNot", "orNot", "andExists", "andNotExists") and args:
            target = c.having if c.last == "having" else c.where
            piece = self.cond(args[0]) if "Exists" not in nm else ("NOT " if "Not" in nm else "") + "EXISTS (" + self.subquery(args[0]) + ")"
            if nm.endswith("Not") and "Exists" not in nm:
                piece = "NOT (" + piece + ")"
            if c.last == "on" and c.pending_join >= 0:
                c.joins[c.pending_join] += (" AND " if nm.startswith("and") else " OR ") + piece
            elif nm.startswith("or") and target:
                target[:] = ["(" + " AND ".join(target) + " OR " + piece + ")"]
            else:
                target.append(piece)
        elif nm == "groupBy":
            c.group.extend(self.name(a) if a.type != "method_invocation" else self.expr(a) for a in args)
        elif nm == "having":
            c.having.extend(self.cond(a) for a in args)
            c.last = "having"
        elif nm == "orderBy":
            c.order.extend(self.expr(a) if a.type == "method_invocation" else self.name(a) for a in args)
        elif nm == "limit" and args:
            if len(args) == 2:
                c.offset, c.limit = self._num(args[0]), self._num(args[1])
            else:
                c.limit = self._num(args[0])
        elif nm == "offset" and args:
            c.offset = self._num(args[0])
        elif nm in ("seek", "seekAfter", "seekBefore"):
            c.where.append(_ph("seek(" + ", ".join(_txt(a) for a in args) + ")"))
        elif nm in ("forUpdate", "forShare", "forNoKeyUpdate", "forKeyShare"):
            c.tail.append({"forUpdate": "FOR UPDATE", "forShare": "FOR SHARE", "forNoKeyUpdate": "FOR NO KEY UPDATE", "forKeyShare": "FOR KEY SHARE"}[nm])
        elif nm in ("skipLocked", "noWait"):
            c.tail.append("SKIP LOCKED" if nm == "skipLocked" else "NOWAIT")
        elif nm in ("union", "unionAll", "except", "intersect", "exceptAll", "intersectAll") and args:
            op = re.sub(r"(All)$", " ALL", nm).upper()
            c.set_ops.append(f"{op} {self.subquery(args[0])}")
        elif nm == "insertInto":
            c.kind = "insert"
            c.table = self.name(args[0], True) if args else "«table»"
            c.columns = [self.name(a) for a in args[1:]]
        elif nm == "columns":
            c.columns = [self.name(a) for a in args]
        elif nm == "values":
            c.values = [self.value(a) for a in args] if len(args) > 1 or (args and args[0].type != "identifier") else ["«" + part_text(_txt(args[0])).replace("»", ">") + "»"]
        elif nm in ("update", "mergeInto"):
            c.kind = "update" if nm == "update" else "insert"
            c.table = self.name(args[0], True) if args else "«table»"
        elif nm in ("deleteFrom", "delete"):
            c.kind = "delete"
            c.table = self.name(args[0], True) if args else "«table»"
        elif nm == "set" and c.last == "conflict":
            piece = f"{self.name(args[0]).split('.')[-1]} = {self.operand(args[1])}" if len(args) == 2 else (_ph(args[0]) + " = ?" if args else "")
            if "DO UPDATE" not in c.conflict:
                c.conflict += " DO UPDATE"
            c.conflict += (", " if " SET " in c.conflict else " SET ") + piece
        elif nm == "set":
            if len(args) == 2:
                col = self.name(args[0]).split(".")[-1]
                c.sets.append(f"{col} = {self.operand(args[1])}")
            elif args:
                c.sets.append(_ph(args[0]) + " = ?")
        elif nm in ("onConflict", "onConflictDoNothing", "onDuplicateKeyUpdate", "onDuplicateKeyIgnore", "onConflictOnConstraint"):
            if nm == "onConflict":
                c.conflict = "ON CONFLICT (" + ", ".join(self.name(a).split(".")[-1] for a in args) + ")"
            elif nm == "onConflictDoNothing":
                c.conflict = "ON CONFLICT DO NOTHING"
            elif nm == "onDuplicateKeyIgnore":
                c.conflict = "ON CONFLICT DO NOTHING"
            else:
                c.conflict = "ON CONFLICT DO UPDATE" if nm == "onDuplicateKeyUpdate" else "ON CONFLICT ON CONSTRAINT " + _ph(args[0] if args else nm)
            c.last = "conflict"
        elif nm in ("doUpdate", "doNothing"):
            c.conflict += " DO NOTHING" if nm == "doNothing" else " DO UPDATE"
        elif nm in ("returning", "returningResult"):
            c.returning = [self.name(a) for a in args] or ["*"]
        elif nm == "select" or nm in TERMINALS or nm in ("hint", "option", "comment", "withTies", "percent", "distinct"):
            if nm == "distinct":
                c.distinct = True
            elif nm in ("hint", "option") and args:
                c.hints.append(f"{nm}: " + trim(_txt(args[0]), 120))
        else:
            c.unknown_steps.append(nm)

    def _num(self, node: Node) -> str:
        if node.type == "decimal_integer_literal":
            return _txt(node)
        return _ph(node)


def _conditional(jf, node: Node, anchor: Node) -> bool:
    """True when `node` runs only on some path after `anchor` (inside an if, loop, switch, try or lambda that
    does not also contain `anchor`)."""
    n = node.parent
    while n is not None and n.type not in ("method_declaration", "constructor_declaration", "class_declaration"):
        if n.type in ("if_statement", "for_statement", "enhanced_for_statement", "while_statement", "do_statement",
                      "switch_expression", "switch_statement", "catch_clause", "ternary_expression",
                      "switch_block_statement_group", "switch_rule"):
            if not (n.start_byte <= anchor.start_byte and anchor.end_byte <= n.end_byte):
                return True
        n = n.parent
    return False


def extend(ctx, sites: list[RawSite], stats) -> list[RawSite]:
    claimed: list[tuple[str, str, str, int, int]] = []
    for jf in ctx.repo.files:
        if not any(i.startswith("org.jooq") for i in jf.imports):
            continue
        test = is_test_path(jf.rel) or bool(TEST_FILE.search(jf.rel))
        starts = [c for c in jf.calls if _txt(c.child_by_field_name("name")) in STARTERS]
        for start in starts:
            obj = start.child_by_field_name("object")
            name = _txt(start.child_by_field_name("name"))
            args = _args(start)
            if name in ("update", "delete") and (len(args) != 1 or obj is None):
                continue
            if name in ("update", "delete") and obj is not None and obj.type != "method_invocation":
                # `repository.delete(entity)` is not the DSL: the receiver must be a DSLContext
                rtype = jf._type_of(_txt(obj).split(".")[-1], start) if obj.type in ("identifier", "field_access") else ""
                if not (rtype in ("DSLContext", "DSL", "Configuration") or re.fullmatch(r"(?i)(dsl|ctx|context|create|jooq|dslContext|DSL)", _txt(obj))):
                    continue
            if obj is None and name not in jf.static_imports and not any(w == "DSL" for w in jf.static_wildcards):
                continue
            if obj is not None:
                otext = _txt(obj)
                last = otext.split("(")[0].split(".")[-1] if obj.type != "method_invocation" else _txt(obj.child_by_field_name("name"))
                if not (otext.startswith("DSL") or RECEIVER.search(last) or obj.type == "method_invocation"):
                    continue
            # a chain used as an argument or operand of another jOOQ chain is a subquery of that statement
            top = start
            while top.parent is not None and top.parent.type == "method_invocation" and \
                    top.parent.child_by_field_name("object") is not None and top.parent.child_by_field_name("object").id == top.id:
                top = top.parent
            holder = top.parent
            nested = False
            while holder is not None and holder.type in ("argument_list", "parenthesized_expression"):
                call = holder.parent
                if call is not None and call.type == "method_invocation":
                    inner = call
                    while inner is not None and inner.type == "method_invocation":
                        if _txt(inner.child_by_field_name("name")) in STARTERS | {"exists", "notExists", "in", "notIn", "eq", "field", "table", "union", "unionAll", "with", "as", "fetchCount", "fetchExists"}:
                            nested = True
                            break
                        inner = inner.child_by_field_name("object")
                    if nested and _txt(call.child_by_field_name("name")) in ("fetchCount", "fetchExists", "fetch", "execute"):
                        nested = False
                break
            if nested:
                continue
            stats.seen("jooq", test)
            var = ""
            line = start.start_point[0] + 1
            j = Jooq(ctx, jf)
            c = Chain()
            try:
                for nm, a, n in j.links(top):
                    j.step(c, nm, a, n, False)
                # the chain kept in a variable and extended later in the same method
                decl = top.parent
                if decl is not None and decl.type == "variable_declarator":
                    var = _txt(decl.child_by_field_name("name"))
                elif decl is not None and decl.type == "assignment_expression" and decl.child_by_field_name("left") is not None \
                        and decl.child_by_field_name("left").type == "identifier":
                    var = _txt(decl.child_by_field_name("left"))
                func = jf._enclosing(start, ("method_declaration", "constructor_declaration", "lambda_expression"))
                if var and func is not None:
                    outer = jf._enclosing(start, ("method_declaration", "constructor_declaration")) or func
                    handled: set[int] = set()
                    for kind, node, payload in jf.scope(outer).events.get(var, ()):
                        if node.start_byte <= top.end_byte:
                            continue
                        later: Node | None = None
                        if kind == "chain":
                            later = node
                        elif kind == "set" and payload.type == "method_invocation":
                            base = payload
                            while base is not None and base.type == "method_invocation":
                                base = base.child_by_field_name("object")
                            if base is not None and base.type == "identifier" and _txt(base) == var:
                                later = payload
                            else:
                                break               # the variable now holds another statement
                        if later is None or later.id in handled:
                            continue
                        handled.add(later.id)
                        cond = _conditional(jf, later, top)
                        steps = []
                        cur = later
                        while cur is not None and cur.type == "method_invocation":
                            steps.append((_txt(cur.child_by_field_name("name")), _args(cur), cur))
                            cur = cur.child_by_field_name("object")
                        for nm, a, n in reversed(steps):
                            if nm in TERMINALS:
                                break               # what follows processes the result
                            j.step(c, nm, a, n, cond and nm not in ("forUpdate", "forShare", "skipLocked", "noWait"))
                parent_call = top.parent.parent if top.parent is not None and top.parent.type == "argument_list" else None
                if parent_call is not None and _txt(parent_call.child_by_field_name("name")) == "fetchCount":
                    sql = "SELECT COUNT(*) FROM (" + c.sql() + ") q"
                elif parent_call is not None and _txt(parent_call.child_by_field_name("name")) == "fetchExists":
                    sql = "SELECT EXISTS (" + c.sql() + ")"
                else:
                    sql = c.sql()
            except Skip as exc:
                stats.miss("jooq", str(exc), jf.rel, line, test)
                continue
            except RecursionError:
                stats.miss("jooq", "expression nested too deeply", jf.rel, line, test)
                continue
            if c.kind == "select" and not c.tables:
                stats.miss("jooq", "SELECT without FROM in this chain (the FROM is added elsewhere)", jf.rel, line, test)
                continue
            if c.unknown_steps:
                stats.miss("jooq", "chain step not known: " + c.unknown_steps[0], jf.rel, line, test)
                continue
            table = (c.tables[0] if c.tables else c.table)
            notes = []
            conf = "high"
            if j.generated:
                notes.append("table and column names are the generated jOOQ constants in lower case")
                conf = "medium"
            if "«" in sql:
                conf = "medium" if conf == "high" else conf
            if c.hints:
                notes.append("jOOQ " + "; ".join(c.hints) + " (not shown in the statement)")
            if j.runtime or "«" in table:
                notes.append("the table is decided at run time")
                conf = "low"
            s = RawSite(
                file=jf.rel, line=start.child_by_field_name("name").start_point[0] + 1, end_line=top.end_point[0] + 1,
                language="java", kind="call", sink=trim((_txt(obj) + "." if obj is not None else "") + name, 80),
                symbol=jf.symbol(start), sql=sql, resolution="orm", expr=trim(_txt(top)), in_loop=jf.in_loop(start),
                engine_hint="", is_test=test, known_sink=True)
            s.orm = {"library": "jooq", "model_or_table": table.split(" AS ")[0], "operation": c.kind, "confidence": conf}
            if notes:
                s.orm["notes"] = "; ".join(notes)
            ctx.out.append(s)
            stats.hit("jooq", 1, test)
            claimed.append((jf.rel, s.symbol, var, top.start_point[0] + 1, top.end_point[0] + 1))
    if not claimed:
        return sites
    # A call that only executes a chain reported above (`repository.fetch(select)`, or a sink name such as
    # `update` matched inside the chain) was an unresolved site: the statement is the chain's.
    kept = []
    for s in sites:
        if s.sql is None and s.language == "java":
            head = re.match(r"[A-Za-z_]\w*", s.expr or "")
            if any(rel == s.file and ((lo <= s.line <= hi) or (var and head and head.group(0) == var and sym == s.symbol))
                   for rel, sym, var, lo, hi in claimed):
                continue
        kept.append(s)
    return kept
